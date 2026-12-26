use std::{
    collections::{BTreeMap, HashMap},
    fs::{self, OpenOptions},
    future::Future,
    io,
    io::Write,
    net::IpAddr,
    path::{Path, PathBuf},
    pin::Pin,
    sync::atomic::{AtomicU64, Ordering},
    sync::{Arc, Mutex, RwLock},
    task::{Context, Poll},
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

#[cfg(unix)]
use std::os::fd::AsRawFd;
#[cfg(not(unix))]
use std::thread;

use base64::Engine as _;
use getrandom::fill as random_fill;
use http_body_util::{BodyExt, combinators::BoxBody};
use hudsucker::hyper_util::client::legacy::connect::{
    Connected, Connection, HttpConnector, proxy::Tunnel,
};
use hudsucker::{
    Body, HttpContext, HttpHandler, Proxy, RequestOrResponse,
    certificate_authority::{CertificateAuthority, RcgenAuthority},
    futures::{Sink, SinkExt, Stream, StreamExt},
    hyper::{
        Request, Response,
        body::{Body as _, Bytes, Frame, SizeHint},
        header::{self, HeaderValue},
        http::uri::Authority,
        upgrade::{OnUpgrade, Upgraded},
    },
    hyper_util::rt::TokioIo,
    rcgen::{BasicConstraints, CertificateParams, DnType, IsCa, Issuer, KeyPair, KeyUsagePurpose},
    rustls::crypto::aws_lc_rs,
    tokio_tungstenite::{
        WebSocketStream,
        tungstenite::{
            self, Message,
            protocol::{CloseFrame, Role, WebSocketConfig, frame::coding::CloseCode},
        },
    },
};
use hyper_rustls::{HttpsConnector, HttpsConnectorBuilder};
use ipnet::IpNet;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use tauri::{AppHandle, Emitter, Manager};
use tauri_plugin_opener::OpenerExt;
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{TcpListener, TcpStream},
    sync::{oneshot, watch},
    time::{sleep, timeout},
};
use tower_service::Service;

use crate::diagnostics::{DiagnosticLevel, DiagnosticsState};

const CA_CERTIFICATE: &str = "nebula-browser-ca.pem";
const CA_PRIVATE_KEY: &str = "nebula-browser-ca-key.pem";
const CA_METADATA: &str = "nebula-browser-ca.json";

pub(crate) struct BrowserProxyHandle {
    pub(crate) url: tauri::Url,
    /// Names this run of the proxy. A restarted proxy has none of the rules
    /// that were applied to the previous one, and a different instance.
    pub(crate) instance: Arc<str>,
    shutdown: Arc<Mutex<Option<oneshot::Sender<()>>>>,
    running: Arc<std::sync::atomic::AtomicBool>,
    rules: Arc<Mutex<Vec<NativeProxyRule>>>,
    scope: Arc<Mutex<Option<NativeProxyScope>>>,
    connector: DynamicConnector,
    capture_bodies: Arc<std::sync::atomic::AtomicBool>,
    interception_enabled: Arc<std::sync::atomic::AtomicBool>,
    pending_intercepts: Arc<Mutex<HashMap<String, oneshot::Sender<NativeInterceptDecision>>>>,
    #[cfg(test)]
    reentry: Arc<ConnectReentry>,
}

impl Clone for BrowserProxyHandle {
    fn clone(&self) -> Self {
        Self {
            url: self.url.clone(),
            instance: self.instance.clone(),
            shutdown: self.shutdown.clone(),
            running: self.running.clone(),
            rules: self.rules.clone(),
            scope: self.scope.clone(),
            connector: self.connector.clone(),
            capture_bodies: self.capture_bodies.clone(),
            interception_enabled: self.interception_enabled.clone(),
            pending_intercepts: self.pending_intercepts.clone(),
            #[cfg(test)]
            reentry: self.reentry.clone(),
        }
    }
}

const MAX_PROXY_MUTATION_BYTES: usize = 1_048_576;
const MAX_CAPTURE_BODY_BYTES: usize = 1_048_576;
const MAX_WEBSOCKET_MESSAGE_BYTES: usize = 64 << 20;
/// How long one side of a WebSocket may take to finish after the other ended.
const WEBSOCKET_CLOSE_WAIT: Duration = Duration::from_secs(5);
/// Marks a CONNECT that this proxy sends to itself after reading its first bytes.
const CONNECT_TOKEN_HEADER: &str = "x-nebula-connect-token";

#[derive(Clone, Debug, PartialEq)]
pub(crate) struct NativeUpstreamProxyConfig {
    pub(crate) url: String,
    pub(crate) credential: Option<String>,
}

type DirectConnector = HttpsConnector<HttpConnector>;
type HttpTunnelConnector = HttpsConnector<Tunnel<HttpConnector>>;
type HttpsTunnelConnector = HttpsConnector<Tunnel<DirectConnector>>;
type SocksConnector = HttpsConnector<Socks5>;
type BoxConnectorError = Box<dyn std::error::Error + Send + Sync>;
type BoxConnectorFuture =
    Pin<Box<dyn Future<Output = Result<RoutedTransport, BoxConnectorError>> + Send>>;
type RetiredFuture = Pin<Box<dyn Future<Output = ()> + Send>>;

#[derive(Clone)]
enum NativeConnector {
    Direct(DirectConnector),
    HttpTunnel(HttpTunnelConnector),
    HttpsTunnel(HttpsTunnelConnector),
    Socks5(SocksConnector),
}

#[allow(clippy::large_enum_variant)]
enum NativeTransport {
    Direct(<DirectConnector as Service<hudsucker::hyper::Uri>>::Response),
    HttpTunnel(<HttpTunnelConnector as Service<hudsucker::hyper::Uri>>::Response),
    HttpsTunnel(<HttpsTunnelConnector as Service<hudsucker::hyper::Uri>>::Response),
    Socks5(<SocksConnector as Service<hudsucker::hyper::Uri>>::Response),
}

/// The active way to the network. Every connection made over it ends when it
/// is replaced, so nothing keeps using the previous upstream.
struct Route {
    config: Option<NativeUpstreamProxyConfig>,
    http: NativeConnector,
    /// The same way without HTTP/2, which cannot carry a WebSocket upgrade.
    http1: NativeConnector,
    retired: watch::Sender<bool>,
}

impl Route {
    fn new(config: Option<NativeUpstreamProxyConfig>) -> Result<Self, String> {
        Ok(Self {
            http: build_native_connector(config.as_ref(), true)?,
            http1: build_native_connector(config.as_ref(), false)?,
            config,
            retired: watch::Sender::new(false),
        })
    }
}

#[derive(Clone)]
struct DynamicConnector {
    route: Arc<RwLock<Route>>,
    http1_only: bool,
    stopped: Arc<watch::Sender<bool>>,
}

async fn signalled(mut signal: watch::Receiver<bool>) {
    let _ = signal.wait_for(|value| *value).await; // diagnostic-expected: a dropped sender also means the route is gone
}

impl DynamicConnector {
    fn new(config: Option<NativeUpstreamProxyConfig>) -> Result<Self, String> {
        Ok(Self {
            route: Arc::new(RwLock::new(Route::new(config)?)),
            http1_only: false,
            stopped: Arc::new(watch::Sender::new(false)),
        })
    }

    fn http1_only(&self) -> Self {
        Self {
            http1_only: true,
            ..self.clone()
        }
    }

    /// Use `config` for every connection from now on and end those of the
    /// previous route. An unchanged configuration leaves connections alone.
    fn configure(&self, config: Option<NativeUpstreamProxyConfig>) -> Result<(), String> {
        let unavailable = || "The native upstream connector registry is unavailable.".to_string();
        if self.route.read().map_err(|_| unavailable())?.config == config {
            return Ok(());
        }
        let next = Route::new(config)?;
        let previous = {
            let mut route = self.route.write().map_err(|_| unavailable())?;
            // Checked under the lock that `stop` takes last: a stopped proxy
            // must not get a working route again.
            if *self.stopped.borrow() {
                return Err("The session capture proxy was stopped.".to_string());
            }
            std::mem::replace(&mut *route, next)
        };
        previous.retired.send_replace(true);
        Ok(())
    }

    /// End every connection for good; the stopped proxy opens no new ones.
    fn stop(&self) {
        self.stopped.send_replace(true);
        if let Ok(route) = self.route.write() {
            route.retired.send_replace(true);
        }
    }

    async fn stopped(&self) {
        signalled(self.stopped.subscribe()).await;
    }
}

impl Service<hudsucker::hyper::Uri> for DynamicConnector {
    type Response = RoutedTransport;
    type Error = BoxConnectorError;
    type Future = BoxConnectorFuture;

    fn poll_ready(&mut self, _cx: &mut Context<'_>) -> Poll<Result<(), Self::Error>> {
        Poll::Ready(Ok(()))
    }

    fn call(&mut self, destination: hudsucker::hyper::Uri) -> Self::Future {
        let (connector, retired) = match self.route.read() {
            Ok(route) => (
                if self.http1_only {
                    route.http1.clone()
                } else {
                    route.http.clone()
                },
                route.retired.subscribe(),
            ),
            Err(_) => {
                return Box::pin(async {
                    Err::<RoutedTransport, BoxConnectorError>(
                        "the native upstream connector registry is unavailable".into(),
                    )
                });
            }
        };
        Box::pin(async move {
            tokio::select! {
                biased;
                () = signalled(retired.clone()) => Err(route_replaced().into()),
                connected = connector.connect(destination) => Ok(RoutedTransport {
                    inner: connected?,
                    read_retired: Some(Box::pin(signalled(retired.clone()))),
                    write_retired: Some(Box::pin(signalled(retired))),
                }),
            }
        })
    }
}

impl NativeConnector {
    async fn connect(
        self,
        destination: hudsucker::hyper::Uri,
    ) -> Result<NativeTransport, BoxConnectorError> {
        let http_destination = with_default_http_port(destination.clone());
        match self {
            Self::Direct(mut value) => value.call(destination).await.map(NativeTransport::Direct),
            Self::HttpTunnel(mut value) => value
                .call(http_destination)
                .await
                .map(NativeTransport::HttpTunnel),
            Self::HttpsTunnel(mut value) => value
                .call(http_destination)
                .await
                .map(NativeTransport::HttpsTunnel),
            Self::Socks5(mut value) => value
                .call(http_destination)
                .await
                .map(NativeTransport::Socks5),
        }
    }
}

fn route_replaced() -> io::Error {
    io::Error::new(
        io::ErrorKind::ConnectionAborted,
        "the upstream route of this connection was replaced",
    )
}

/// A connection that ends together with the route it was made over.
struct RoutedTransport {
    inner: NativeTransport,
    read_retired: Option<RetiredFuture>,
    write_retired: Option<RetiredFuture>,
}

fn poll_retired(retired: &mut Option<RetiredFuture>, cx: &mut Context<'_>) -> bool {
    if retired
        .as_mut()
        .is_some_and(|signal| signal.as_mut().poll(cx).is_ready())
    {
        *retired = None;
    }
    retired.is_none()
}

impl Connection for RoutedTransport {
    fn connected(&self) -> Connected {
        self.inner.connected()
    }
}

impl hudsucker::hyper::rt::Read for RoutedTransport {
    fn poll_read(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: hudsucker::hyper::rt::ReadBufCursor<'_>,
    ) -> Poll<Result<(), io::Error>> {
        if poll_retired(&mut self.read_retired, cx) {
            return Poll::Ready(Err(route_replaced()));
        }
        Pin::new(&mut self.inner).poll_read(cx, buf)
    }
}

impl hudsucker::hyper::rt::Write for RoutedTransport {
    fn poll_write(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &[u8],
    ) -> Poll<Result<usize, io::Error>> {
        if poll_retired(&mut self.write_retired, cx) {
            return Poll::Ready(Err(route_replaced()));
        }
        Pin::new(&mut self.inner).poll_write(cx, buf)
    }

    fn poll_flush(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Result<(), io::Error>> {
        if poll_retired(&mut self.write_retired, cx) {
            return Poll::Ready(Err(route_replaced()));
        }
        Pin::new(&mut self.inner).poll_flush(cx)
    }

    fn poll_shutdown(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Result<(), io::Error>> {
        Pin::new(&mut self.inner).poll_shutdown(cx)
    }
}

fn with_default_http_port(destination: hudsucker::hyper::Uri) -> hudsucker::hyper::Uri {
    if destination.scheme_str() != Some("http") || destination.port().is_some() {
        return destination;
    }
    let mut parts = destination.into_parts();
    let Some(authority) = parts.authority.take() else {
        return hudsucker::hyper::Uri::from_parts(parts).unwrap_or_default();
    };
    let authority_value = if authority.host().starts_with('[') {
        format!("{}:80", authority.host())
    } else if authority.host().contains(':') {
        format!("[{}]:80", authority.host())
    } else {
        format!("{}:80", authority.host())
    };
    let Ok(next_authority) = authority_value.parse() else {
        return hudsucker::hyper::Uri::from_parts(parts).unwrap_or_default();
    };
    parts.authority = Some(next_authority);
    hudsucker::hyper::Uri::from_parts(parts).unwrap_or_default()
}

impl Connection for NativeTransport {
    fn connected(&self) -> Connected {
        match self {
            Self::Direct(value) => value.connected(),
            Self::HttpTunnel(value) => value.connected(),
            Self::HttpsTunnel(value) => value.connected(),
            Self::Socks5(value) => value.connected(),
        }
    }
}

impl hudsucker::hyper::rt::Read for NativeTransport {
    fn poll_read(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: hudsucker::hyper::rt::ReadBufCursor<'_>,
    ) -> Poll<Result<(), io::Error>> {
        match Pin::get_mut(self) {
            Self::Direct(value) => Pin::new(value).poll_read(cx, buf),
            Self::HttpTunnel(value) => Pin::new(value).poll_read(cx, buf),
            Self::HttpsTunnel(value) => Pin::new(value).poll_read(cx, buf),
            Self::Socks5(value) => Pin::new(value).poll_read(cx, buf),
        }
    }
}

impl hudsucker::hyper::rt::Write for NativeTransport {
    fn poll_write(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &[u8],
    ) -> Poll<Result<usize, io::Error>> {
        match Pin::get_mut(self) {
            Self::Direct(value) => Pin::new(value).poll_write(cx, buf),
            Self::HttpTunnel(value) => Pin::new(value).poll_write(cx, buf),
            Self::HttpsTunnel(value) => Pin::new(value).poll_write(cx, buf),
            Self::Socks5(value) => Pin::new(value).poll_write(cx, buf),
        }
    }

    fn poll_flush(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Result<(), io::Error>> {
        match Pin::get_mut(self) {
            Self::Direct(value) => Pin::new(value).poll_flush(cx),
            Self::HttpTunnel(value) => Pin::new(value).poll_flush(cx),
            Self::HttpsTunnel(value) => Pin::new(value).poll_flush(cx),
            Self::Socks5(value) => Pin::new(value).poll_flush(cx),
        }
    }

    fn poll_shutdown(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Result<(), io::Error>> {
        match Pin::get_mut(self) {
            Self::Direct(value) => Pin::new(value).poll_shutdown(cx),
            Self::HttpTunnel(value) => Pin::new(value).poll_shutdown(cx),
            Self::HttpsTunnel(value) => Pin::new(value).poll_shutdown(cx),
            Self::Socks5(value) => Pin::new(value).poll_shutdown(cx),
        }
    }
}

fn upstream_uri(value: &str) -> Result<hudsucker::hyper::Uri, String> {
    let uri = value
        .parse::<hudsucker::hyper::Uri>()
        .map_err(|_| "the upstream proxy URL is invalid".to_string())?;
    let scheme = uri
        .scheme_str()
        .map(str::to_ascii_lowercase)
        .ok_or_else(|| "the upstream proxy URL requires a scheme".to_string())?;
    if !matches!(scheme.as_str(), "http" | "https" | "socks5") {
        return Err("upstream proxy must use http, https, or socks5".to_string());
    }
    let authority = uri
        .authority()
        .ok_or_else(|| "the upstream proxy URL requires a host and port".to_string())?;
    if authority.as_str().contains('@')
        || (!uri.path().is_empty() && uri.path() != "/")
        || uri.query().is_some()
    {
        return Err(
            "upstream proxy URLs cannot contain credentials, paths, or queries".to_string(),
        );
    }
    if uri.host().is_none() || uri.port_u16().is_none() {
        return Err("upstream proxy URLs must include an explicit port".to_string());
    }
    Ok(uri)
}

fn credential_pair(value: Option<&str>) -> Result<Option<(String, String)>, String> {
    let Some(value) = value else {
        return Ok(None);
    };
    let (username, password) = value.split_once(':').ok_or_else(|| {
        "the upstream credential must contain username:password in protected storage".to_string()
    })?;
    if username.is_empty() || password.is_empty() || username.len() > 255 || password.len() > 255 {
        return Err(
            "the upstream credential has an invalid username or password length".to_string(),
        );
    }
    Ok(Some((username.to_string(), password.to_string())))
}

/// Reaches a destination through a SOCKS5 proxy, which resolves its name.
#[derive(Clone)]
struct Socks5 {
    proxy: hudsucker::hyper::Uri,
    credentials: Option<(String, String)>,
    http: HttpConnector,
}

impl Service<hudsucker::hyper::Uri> for Socks5 {
    type Response = TokioIo<TcpStream>;
    type Error = BoxConnectorError;
    type Future = Pin<Box<dyn Future<Output = Result<Self::Response, Self::Error>> + Send>>;

    fn poll_ready(&mut self, cx: &mut Context<'_>) -> Poll<Result<(), Self::Error>> {
        self.http.poll_ready(cx).map_err(Into::into)
    }

    fn call(&mut self, destination: hudsucker::hyper::Uri) -> Self::Future {
        let connecting = self.http.call(self.proxy.clone());
        let credentials = self.credentials.clone();
        Box::pin(async move {
            let request = socks5_request(&destination)?;
            let mut stream = connecting.await?.into_inner();
            socks5_handshake(&mut stream, credentials, &request).await?;
            Ok(TokioIo::new(stream))
        })
    }
}

/// The SOCKS5 command that opens a connection to `destination` (RFC 1928).
fn socks5_request(destination: &hudsucker::hyper::Uri) -> Result<Vec<u8>, BoxConnectorError> {
    let host = destination.host().ok_or("the destination has no host")?;
    let https = destination.scheme_str() == Some("https");
    let port = destination
        .port_u16()
        .unwrap_or(if https { 443 } else { 80 });
    let mut request = vec![5, 1, 0];
    match bare_host(host).parse::<IpAddr>() {
        Ok(IpAddr::V4(address)) => {
            request.push(1);
            request.extend_from_slice(&address.octets());
        }
        Ok(IpAddr::V6(address)) => {
            request.push(4);
            request.extend_from_slice(&address.octets());
        }
        Err(_) => {
            let length = u8::try_from(host.len())
                .map_err(|_| "the destination name is too long for a SOCKS5 proxy")?;
            request.extend_from_slice(&[3, length]);
            request.extend_from_slice(host.as_bytes());
        }
    }
    request.extend_from_slice(&port.to_be_bytes());
    Ok(request)
}

async fn socks5_handshake(
    stream: &mut TcpStream,
    credentials: Option<(String, String)>,
    request: &[u8],
) -> Result<(), BoxConnectorError> {
    let method = if credentials.is_some() { 2 } else { 0 };
    stream.write_all(&[5, 1, method]).await?;
    let mut answer = [0_u8; 2];
    stream.read_exact(&mut answer).await?;
    if answer != [5, method] {
        return Err("the SOCKS5 proxy refused the sign-in method".into());
    }
    if let Some((username, password)) = credentials {
        let mut login = vec![1];
        for value in [username, password] {
            login.push(u8::try_from(value.len()).map_err(|_| "the SOCKS5 credential is too long")?);
            login.extend_from_slice(value.as_bytes());
        }
        stream.write_all(&login).await?;
        stream.read_exact(&mut answer).await?;
        if answer[1] != 0 {
            return Err("the SOCKS5 proxy refused the credential".into());
        }
    }
    stream.write_all(request).await?;
    let mut head = [0_u8; 4];
    stream.read_exact(&mut head).await?;
    if head[..2] != [5, 0] {
        return Err(format!("the SOCKS5 proxy answered with code {}", head[1]).into());
    }
    // The address the proxy uses on its side follows, and is not needed.
    let length = match head[3] {
        1 => 4,
        4 => 16,
        3 => usize::from(stream.read_u8().await?),
        _ => return Err("the SOCKS5 proxy sent an unknown address type".into()),
    };
    stream.read_exact(&mut vec![0_u8; length + 2]).await?;
    Ok(())
}

/// TLS for `https` destinations over `lower`, with HTTP/2 offered only on request.
fn tls_over<H>(lower: H, http2: bool) -> Result<HttpsConnector<H>, String> {
    #[cfg(not(test))]
    let builder = HttpsConnectorBuilder::new()
        .with_provider_and_webpki_roots(aws_lc_rs::default_provider())
        .map_err(|error| format!("cannot initialize upstream TLS roots: {error}"))?;
    #[cfg(test)]
    let builder = HttpsConnectorBuilder::new().with_tls_config(tests::trusting(&tests::ORIGIN.ca));
    let builder = builder.https_or_http().enable_http1();
    Ok(if http2 {
        builder.enable_http2().wrap_connector(lower)
    } else {
        builder.wrap_connector(lower)
    })
}

fn direct_connector(http2: bool) -> Result<DirectConnector, String> {
    let mut http = HttpConnector::new();
    // The TLS layer above handles https destinations.
    http.enforce_http(false);
    tls_over(http, http2)
}

fn basic_auth_header(
    value: Option<&str>,
) -> Result<Option<hudsucker::hyper::header::HeaderValue>, String> {
    let Some((username, password)) = credential_pair(value)? else {
        return Ok(None);
    };
    let encoded =
        base64::engine::general_purpose::STANDARD.encode(format!("{username}:{password}"));
    hudsucker::hyper::header::HeaderValue::from_str(&format!("Basic {encoded}"))
        .map(Some)
        .map_err(|_| "the upstream credential could not be encoded safely".to_string())
}

fn build_native_connector(
    config: Option<&NativeUpstreamProxyConfig>,
    http2: bool,
) -> Result<NativeConnector, String> {
    let Some(config) = config else {
        return direct_connector(http2).map(NativeConnector::Direct);
    };
    let uri = upstream_uri(&config.url)?;
    let scheme = uri.scheme_str().unwrap_or_default();
    let credentials = config.credential.as_deref();
    match scheme {
        "http" => {
            let mut tunnel = Tunnel::new(uri, HttpConnector::new());
            if let Some(auth) = basic_auth_header(credentials)? {
                tunnel = tunnel.with_auth(auth);
            }
            tls_over(tunnel, http2).map(NativeConnector::HttpTunnel)
        }
        "https" => {
            // The tunnel is opened with an HTTP/1.1 CONNECT, so the proxy itself
            // must never be offered HTTP/2.
            let mut tunnel = Tunnel::new(uri, direct_connector(false)?);
            if let Some(auth) = basic_auth_header(credentials)? {
                tunnel = tunnel.with_auth(auth);
            }
            tls_over(tunnel, http2).map(NativeConnector::HttpsTunnel)
        }
        "socks5" => {
            let proxy_tcp_uri = format!(
                "http://{}:{}",
                uri.host()
                    .ok_or_else(|| "upstream SOCKS5 proxy host is missing".to_string())?,
                uri.port_u16()
                    .ok_or_else(|| "upstream SOCKS5 proxy port is missing".to_string())?,
            )
            .parse::<hudsucker::hyper::Uri>()
            .map_err(|_| "upstream SOCKS5 proxy address is invalid".to_string())?;
            let socks = Socks5 {
                proxy: proxy_tcp_uri,
                credentials: credential_pair(credentials)?,
                http: HttpConnector::new(),
            };
            tls_over(socks, http2).map(NativeConnector::Socks5)
        }
        _ => Err("unsupported upstream proxy scheme".to_string()),
    }
}

#[derive(Clone, Debug)]
pub(crate) struct NativeProxyRule {
    pub(crate) id: String,
    pub(crate) match_criteria: serde_json::Map<String, serde_json::Value>,
    pub(crate) action: serde_json::Map<String, serde_json::Value>,
    pub(crate) priority: i32,
    expires_at: Option<time::OffsetDateTime>,
}

#[derive(Clone, Debug)]
struct NativeProxyUrl {
    scheme: String,
    host: String,
    port: u16,
    path: String,
}

#[derive(Clone, Debug)]
struct NativeProxyScope {
    revision: u64,
    allowed_cidrs: Vec<IpNet>,
    allowed_domains: Vec<String>,
    allowed_urls: Vec<NativeProxyUrl>,
    allowed_ports: Vec<u16>,
    allow_all_targets: bool,
    bypass_permissions: bool,
    not_before: Option<time::OffsetDateTime>,
    not_after: Option<time::OffsetDateTime>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct NativeProxyScopeInput {
    pub(crate) revision: u64,
    pub(crate) allowed_cidrs: Vec<String>,
    pub(crate) allowed_domains: Vec<String>,
    pub(crate) allowed_urls: Vec<String>,
    pub(crate) allowed_ports: Vec<u16>,
    pub(crate) allow_all_targets: bool,
    #[serde(default)]
    pub(crate) bypass_permissions: bool,
    pub(crate) not_before: Option<String>,
    pub(crate) not_after: Option<String>,
}

impl BrowserProxyHandle {
    pub(crate) fn configure_rule(
        &self,
        id: String,
        match_criteria: serde_json::Map<String, serde_json::Value>,
        action: serde_json::Map<String, serde_json::Value>,
        priority: i32,
        expires_at: Option<String>,
        enabled: bool,
    ) -> Result<(), String> {
        validate_native_rule(&match_criteria, &action)?;
        let expires_at = expires_at
            .map(|value| {
                time::OffsetDateTime::parse(&value, &time::format_description::well_known::Rfc3339)
                    .map_err(|error| format!("invalid proxy rule expiry: {error}"))
            })
            .transpose()?;
        let mut rules = self
            .rules
            .lock()
            .map_err(|_| "The browser proxy rule registry is unavailable.".to_string())?;
        rules.retain(|rule| rule.id != id);
        if enabled {
            rules.push(NativeProxyRule {
                id,
                match_criteria,
                action,
                priority,
                expires_at,
            });
            rules.sort_by_key(|rule| rule.priority);
        }
        Ok(())
    }

    pub(crate) fn configure_scope(&self, input: NativeProxyScopeInput) -> Result<(), String> {
        let compiled = match compile_scope(input) {
            Ok(scope) => scope,
            Err(error) => {
                if let Ok(mut scope) = self.scope.lock() {
                    // A malformed or stale scope must not leave the last scope
                    // active while the caller believes this update failed.
                    *scope = None;
                }
                return Err(error);
            }
        };
        self.scope
            .lock()
            .map_err(|_| "The browser proxy scope registry is unavailable.".to_string())?
            .replace(compiled);
        Ok(())
    }

    pub(crate) fn clear_scope(&self) -> Result<(), String> {
        self.scope
            .lock()
            .map_err(|_| "The browser proxy scope registry is unavailable.".to_string())?
            .take();
        Ok(())
    }

    pub(crate) fn configure_upstream(
        &self,
        config: Option<NativeUpstreamProxyConfig>,
        capture_bodies: bool,
        interception_enabled: bool,
    ) -> Result<Vec<String>, String> {
        self.configure_route(config)?;
        self.capture_bodies.store(capture_bodies, Ordering::Relaxed);
        self.interception_enabled
            .store(interception_enabled, Ordering::Relaxed);
        if interception_enabled {
            Ok(Vec::new())
        } else {
            forward_pending_intercepts(&self.pending_intercepts)
        }
    }

    /// Send the traffic of this proxy through `config` from now on.
    pub(crate) fn configure_route(
        &self,
        config: Option<NativeUpstreamProxyConfig>,
    ) -> Result<(), String> {
        ensure_proxy_running(self.is_running())?;
        self.connector.configure(config)
    }

    pub(crate) fn is_running(&self) -> bool {
        self.running.load(Ordering::Acquire)
    }

    pub(crate) fn decide_intercept(
        &self,
        transaction_id: &str,
        decision: NativeInterceptDecision,
    ) -> Result<(), String> {
        resolve_pending_intercept(&self.pending_intercepts, transaction_id, decision)
    }
}

fn ensure_proxy_running(running: bool) -> Result<(), String> {
    if running {
        return Ok(());
    }
    Err(
        "The session capture proxy stopped unexpectedly; reopen the browser tab before enabling interception."
            .to_string(),
    )
}

#[derive(Clone, Debug)]
pub(crate) enum NativeInterceptDecision {
    Forward(NativeInterceptEdits),
    Drop,
}

#[derive(Clone, Debug, Default)]
pub(crate) struct NativeInterceptEdits {
    pub(crate) method: Option<String>,
    pub(crate) url: Option<String>,
    pub(crate) headers: Vec<(String, String)>,
}

fn apply_intercept_edits(
    request: &mut Request<Body>,
    edits: NativeInterceptEdits,
) -> Result<(), String> {
    if let Some(method) = edits.method {
        *request.method_mut() = method
            .parse()
            .map_err(|_| "The edited method is invalid.".to_string())?;
    }
    if let Some(url) = edits.url {
        *request.uri_mut() = url
            .parse()
            .map_err(|_| "The edited request URL is invalid.".to_string())?;
    }
    for (name, value) in edits.headers {
        let lower_name = name.to_ascii_lowercase();
        if lower_name.contains("authorization")
            || lower_name.contains("cookie")
            || lower_name.contains("csrf")
            || lower_name.contains("xsrf")
            || lower_name.contains("token")
            || lower_name.contains("api-key")
            || lower_name.contains("api_key")
            || value.starts_with("<redacted:")
        {
            continue;
        }
        let name = name
            .parse::<hudsucker::hyper::header::HeaderName>()
            .map_err(|_| "An edited header name is invalid.".to_string())?;
        let value = value
            .parse::<hudsucker::hyper::header::HeaderValue>()
            .map_err(|_| "An edited header value is invalid.".to_string())?;
        request.headers_mut().insert(name, value);
    }
    Ok(())
}

fn resolve_pending_intercept(
    pending: &Arc<Mutex<HashMap<String, oneshot::Sender<NativeInterceptDecision>>>>,
    transaction_id: &str,
    decision: NativeInterceptDecision,
) -> Result<(), String> {
    let sender = pending
        .lock()
        .map_err(|_| "The native intercept registry is unavailable.".to_string())?
        .remove(transaction_id)
        .ok_or_else(|| "The native transaction is no longer paused.".to_string())?;
    sender
        .send(decision)
        .map_err(|_| "The native transaction expired before the decision arrived.".to_string())
}

fn forward_pending_intercepts(
    pending: &Arc<Mutex<HashMap<String, oneshot::Sender<NativeInterceptDecision>>>>,
) -> Result<Vec<String>, String> {
    let waiters = {
        let mut registry = pending
            .lock()
            .map_err(|_| "The native intercept registry is unavailable.".to_string())?;
        std::mem::take(&mut *registry)
    };
    let mut transaction_ids = Vec::with_capacity(waiters.len());
    for (transaction_id, sender) in waiters {
        // A waiter may have expired between draining the registry and delivery.
        // It is already gone from authoritative live state, so no retry is needed.
        drop(sender.send(NativeInterceptDecision::Forward(
            NativeInterceptEdits::default(),
        )));
        transaction_ids.push(transaction_id);
    }
    transaction_ids.sort();
    Ok(transaction_ids)
}

impl BrowserProxyHandle {
    pub(crate) fn shutdown_now(&self) {
        self.running.store(false, Ordering::Release);
        self.connector.stop();
        if let Some(shutdown) = self.shutdown.lock().ok().and_then(|mut value| value.take()) {
            let _ = shutdown.send(()); // diagnostic-expected: the proxy task may already have stopped
        }
    }
}

impl Drop for BrowserProxyHandle {
    fn drop(&mut self) {
        if Arc::strong_count(&self.shutdown) > 1 {
            return;
        }
        self.shutdown_now();
    }
}

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct BrowserCaStatus {
    pub(crate) certificate_path: String,
    pub(crate) fingerprint: String,
    pub(crate) generated_at: Option<String>,
    pub(crate) expires_at: Option<String>,
    pub(crate) state: &'static str,
    pub(crate) trust_instructions: String,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
struct CaMetadata {
    generated_at: String,
    expires_at: String,
    fingerprint: String,
}

struct PendingRequest {
    request_id: u64,
    method: String,
    url: String,
    protocol: &'static str,
    request_headers: BTreeMap<String, String>,
    request_bytes: Option<u64>,
    started: Instant,
    rules: Vec<NativeProxyRule>,
    request_body: Option<BodyCapture>,
}

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct CapturedBody {
    base64: String,
    media_type: Option<String>,
    bytes: usize,
    truncated: bool,
}

/// What has passed so far of a body that is being delivered.
#[derive(Default)]
struct BodySeen {
    kept: Vec<u8>,
    bytes: u64,
    finished: bool,
}

#[derive(Clone)]
struct BodyCapture {
    media_type: String,
    seen: Arc<Mutex<BodySeen>>,
}

impl BodyCapture {
    fn new(media_type: String) -> Self {
        Self {
            media_type,
            seen: Arc::default(),
        }
    }

    /// The copy as it stands; truncated unless the whole body is in it.
    fn snapshot(&self) -> Option<CapturedBody> {
        let seen = self.seen.lock().ok()?;
        (!seen.kept.is_empty()).then(|| CapturedBody {
            base64: base64::engine::general_purpose::STANDARD.encode(&seen.kept),
            media_type: Some(self.media_type.clone()),
            bytes: seen.kept.len(),
            truncated: !seen.finished || seen.bytes > seen.kept.len() as u64,
        })
    }

    fn complete_size(&self) -> Option<u64> {
        let seen = self.seen.lock().ok()?;
        seen.finished.then_some(seen.bytes)
    }
}

/// Passes a body on unchanged and keeps a bounded copy of its beginning.
struct CapturingBody {
    inner: Body,
    capture: BodyCapture,
    expected: Option<u64>,
    /// Called once: at the end of the body, when the copy is full, or when the
    /// body is given up.
    report: Option<Box<dyn FnOnce() + Send + Sync>>,
}

impl CapturingBody {
    fn wrap(
        inner: Body,
        capture: BodyCapture,
        report: Option<Box<dyn FnOnce() + Send + Sync>>,
    ) -> Body {
        let expected = inner.size_hint().exact();
        Body::from(BoxBody::new(Self {
            inner,
            capture,
            expected,
            report,
        }))
    }

    fn report(&mut self) {
        if let Some(report) = self.report.take() {
            report();
        }
    }

    /// Note a frame, or the end of the body, and say whether the copy is settled.
    fn observe(&self, data: Option<&Bytes>, ended: bool) -> bool {
        let Ok(mut seen) = self.capture.seen.lock() else {
            return ended;
        };
        if let Some(data) = data {
            let room = MAX_CAPTURE_BODY_BYTES - seen.kept.len();
            seen.kept.extend_from_slice(&data[..data.len().min(room)]);
            seen.bytes += data.len() as u64;
        }
        seen.finished |= ended || self.expected.is_some_and(|expected| seen.bytes >= expected);
        seen.finished || seen.bytes > MAX_CAPTURE_BODY_BYTES as u64
    }
}

impl hudsucker::hyper::body::Body for CapturingBody {
    type Data = Bytes;
    type Error = hudsucker::Error;

    fn poll_frame(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, Self::Error>>> {
        let frame = std::task::ready!(Pin::new(&mut self.inner).poll_frame(cx));
        let settled = match &frame {
            Some(Ok(frame)) => self.observe(frame.data_ref(), self.inner.is_end_stream()),
            Some(Err(_)) => true,
            None => self.observe(None, true),
        };
        if settled {
            self.report();
        }
        Poll::Ready(frame)
    }

    fn is_end_stream(&self) -> bool {
        self.inner.is_end_stream()
    }

    fn size_hint(&self) -> SizeHint {
        self.inner.size_hint()
    }
}

impl Drop for CapturingBody {
    fn drop(&mut self) {
        self.report();
    }
}

/// Where the proxy reports what it saw; the interface in the desktop shell.
trait ProxyEvents: Send + Sync {
    fn emit(&self, name: &'static str, payload: serde_json::Value) -> Result<(), String>;
    fn record_failure(&self, event_code: &str, message: &str, stage: &str);
}

impl ProxyEvents for AppHandle {
    fn emit(&self, name: &'static str, payload: serde_json::Value) -> Result<(), String> {
        Emitter::emit(self, name, payload).map_err(|error| error.to_string())
    }

    fn record_failure(&self, event_code: &str, message: &str, stage: &str) {
        drop(self.state::<DiagnosticsState>().record_desktop(
            DiagnosticLevel::Error,
            event_code,
            message,
            Some("failure"),
            Some(stage),
            Some(true),
            serde_json::Map::new(),
        ));
    }
}

fn deliver(
    events: &dyn ProxyEvents,
    name: &'static str,
    payload: impl Serialize,
) -> Result<(), String> {
    events.emit(
        name,
        serde_json::to_value(payload).map_err(|error| error.to_string())?,
    )
}

fn deliver_traffic(events: &dyn ProxyEvents, event: TrafficEvent) {
    let blocked = event.blocked;
    if deliver(events, "nebula-browser-traffic", event).is_ok() {
        return;
    }
    if blocked {
        events.record_failure(
            "desktop.browser.proxy_block_delivery_failed",
            "A blocked browser request could not be delivered to the interface.",
            "scope-enforcement",
        );
    } else {
        events.record_failure(
            "desktop.browser.proxy_traffic_delivery_failed",
            "Captured browser traffic could not be delivered to the interface.",
            "event-delivery",
        );
    }
}

/// Hudsucker dials the authority of a CONNECT itself, past the upstream proxy,
/// whenever the first bytes of the tunnel are not those of a web request, which
/// includes a tunnel that was cut off. It therefore only ever sees this stand-in:
/// it has no port, so dialling it fails before any lookup.
const CONNECT_STAND_IN: &str = "nebula-connect.";

fn stand_in_for(authority: &Authority) -> Option<Authority> {
    let encoded: String = authority
        .as_str()
        .bytes()
        .map(|byte| format!("{byte:02x}"))
        .collect();
    format!("{CONNECT_STAND_IN}{encoded}").parse().ok() // diagnostic-expected: the caller refuses the tunnel
}

/// The authority a stand-in was made for; `None` for any other authority.
fn stood_in_for(authority: &Authority) -> Option<Authority> {
    let encoded = authority.as_str().strip_prefix(CONNECT_STAND_IN)?;
    let bytes = (0..encoded.len())
        .step_by(2)
        .map(|index| u8::from_str_radix(encoded.get(index..index + 2)?, 16).ok())
        .collect::<Option<Vec<u8>>>()?;
    Authority::try_from(bytes.as_slice()).ok() // diagnostic-expected: only stand-ins made above decode
}

/// Issues the certificate for the site that a stand-in was made for.
struct SiteAuthority(RcgenAuthority);

impl CertificateAuthority for SiteAuthority {
    async fn gen_server_config(
        &self,
        authority: &Authority,
    ) -> Arc<hudsucker::rustls::ServerConfig> {
        let site = stood_in_for(authority);
        self.0
            .gen_server_config(site.as_ref().unwrap_or(authority))
            .await
    }
}

fn with_authority(
    uri: &hudsucker::hyper::Uri,
    authority: Authority,
) -> Option<hudsucker::hyper::Uri> {
    let mut parts = uri.clone().into_parts();
    parts.authority = Some(authority);
    hudsucker::hyper::Uri::from_parts(parts).ok() // diagnostic-expected: only the authority of a valid URI changed
}

/// How the proxy hands a CONNECT, whose first bytes it has read, back to itself.
struct ConnectReentry {
    address: std::net::SocketAddr,
    token: String,
}

struct CaptureHandler {
    events: Arc<dyn ProxyEvents>,
    project_id: String,
    session_id: String,
    tab_id: String,
    connector: DynamicConnector,
    reentry: Arc<ConnectReentry>,
    pending: Mutex<HashMap<u64, PendingRequest>>,
    next_request_id: Arc<AtomicU64>,
    rules: Arc<Mutex<Vec<NativeProxyRule>>>,
    scope: Arc<Mutex<Option<NativeProxyScope>>>,
    capture_bodies: Arc<std::sync::atomic::AtomicBool>,
    interception_enabled: Arc<std::sync::atomic::AtomicBool>,
    pending_intercepts: Arc<Mutex<HashMap<String, oneshot::Sender<NativeInterceptDecision>>>>,
}

impl Clone for CaptureHandler {
    fn clone(&self) -> Self {
        Self {
            events: self.events.clone(),
            project_id: self.project_id.clone(),
            session_id: self.session_id.clone(),
            tab_id: self.tab_id.clone(),
            connector: self.connector.clone(),
            reentry: self.reentry.clone(),
            // Hudsucker clones a handler for each proxied request. Keep the
            // correlation state per request handler while sharing only session
            // rules, so concurrent HTTP/2 streams never share a response slot.
            pending: Mutex::new(HashMap::new()),
            next_request_id: self.next_request_id.clone(),
            rules: self.rules.clone(),
            scope: self.scope.clone(),
            capture_bodies: self.capture_bodies.clone(),
            interception_enabled: self.interception_enabled.clone(),
            pending_intercepts: self.pending_intercepts.clone(),
        }
    }
}

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct TrafficEvent {
    session_id: String,
    tab_id: String,
    method: String,
    url: String,
    protocol: &'static str,
    status_code: Option<u16>,
    request_headers: BTreeMap<String, String>,
    response_headers: BTreeMap<String, String>,
    request_bytes: Option<u64>,
    response_bytes: Option<u64>,
    duration_ms: u64,
    error: Option<String>,
    request_id: u64,
    blocked: bool,
    request_body: Option<CapturedBody>,
    response_body: Option<CapturedBody>,
}

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct InterceptEvent {
    project_id: String,
    session_id: String,
    tab_id: String,
    transaction_id: String,
    phase: &'static str,
    method: String,
    url: String,
    headers: Vec<(String, String)>,
    status_code: Option<u16>,
    timeout_seconds: u64,
}

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct WebSocketFrameEvent {
    session_id: String,
    tab_id: String,
    url: String,
    direction: &'static str,
    opcode: &'static str,
    payload_preview: String,
    payload_sha256: String,
    payload_bytes: usize,
    truncated: bool,
}

fn protocol(version: hudsucker::hyper::Version) -> &'static str {
    use hudsucker::hyper::Version;
    match version {
        Version::HTTP_10 => "http/1.0",
        Version::HTTP_11 => "http/1.1",
        Version::HTTP_2 => "h2",
        Version::HTTP_3 => "h3",
        _ => "unknown",
    }
}

fn sensitive_header(name: &str) -> bool {
    let normalized = name.to_ascii_lowercase();
    [
        "authorization",
        "cookie",
        "csrf",
        "xsrf",
        "api-key",
        "apikey",
        "token",
        // Clients without another place for it put a bearer token here.
        "sec-websocket-protocol",
    ]
    .iter()
    .any(|fragment| normalized.contains(fragment))
}

fn redacted_headers(headers: &hudsucker::hyper::HeaderMap) -> BTreeMap<String, String> {
    let mut values = BTreeMap::new();
    for (name, value) in headers {
        let visible = if sensitive_header(name.as_str()) {
            format!("<redacted:sha256:{:x}>", Sha256::digest(value.as_bytes()))
        } else {
            value
                .to_str()
                .map(|item| item.chars().take(8_192).collect())
                .unwrap_or_else(|_| "<non-utf8>".to_string())
        };
        values.insert(name.to_string(), visible);
        if values.len() == 200 {
            break;
        }
    }
    values
}

fn secret_header(name: &str) -> bool {
    let normalized = name.to_ascii_lowercase();
    [
        "authorization",
        "cookie",
        "set-cookie",
        "csrf",
        "xsrf",
        "api-key",
        "apikey",
        "token",
    ]
    .iter()
    .any(|fragment| normalized.contains(fragment))
}

fn validate_native_rule(
    match_criteria: &serde_json::Map<String, serde_json::Value>,
    action: &serde_json::Map<String, serde_json::Value>,
) -> Result<(), String> {
    let action_type = action
        .get("type")
        .and_then(serde_json::Value::as_str)
        .ok_or_else(|| "proxy rules require a declarative action type".to_string())?;
    if !matches!(
        action_type,
        "pass"
            | "block"
            | "redirect"
            | "delay"
            | "set_header"
            | "remove_header"
            | "replace_body"
            | "ws_drop"
            | "ws_replace"
    ) {
        return Err("proxy rules use an unsupported declarative action".to_string());
    }
    let encoded = serde_json::to_vec(&serde_json::json!({
        "match": match_criteria,
        "action": action,
    }))
    .map_err(|error| format!("cannot encode proxy rule: {error}"))?;
    if encoded.len() > 32_000 {
        return Err("proxy rule payload is too large".to_string());
    }
    if encoded
        .windows("javascript".len())
        .any(|window| window.eq_ignore_ascii_case(b"javascript"))
    {
        return Err("proxy rules cannot contain executable scripts".to_string());
    }
    if matches!(action_type, "set_header" | "remove_header") {
        let name = action
            .get("name")
            .and_then(serde_json::Value::as_str)
            .ok_or_else(|| "header rules require a header name".to_string())?;
        if secret_header(name) {
            return Err("proxy rules cannot set or remove secret-bearing headers".to_string());
        }
    }
    if matches!(action_type, "replace_body" | "ws_replace") {
        let replacement = action
            .get("body")
            .or_else(|| action.get("value"))
            .and_then(serde_json::Value::as_str)
            .ok_or_else(|| "body replacement rules require a bounded string body".to_string())?;
        if replacement.len() > MAX_PROXY_MUTATION_BYTES {
            return Err("proxy body replacement exceeds the 1 MiB limit".to_string());
        }
    }
    Ok(())
}

fn rule_matches(rule: &NativeProxyRule, uri: &hudsucker::hyper::Uri, method: &str) -> bool {
    let criteria = &rule.match_criteria;
    let string = |key: &str| criteria.get(key).and_then(serde_json::Value::as_str);
    if let Some(expected) = string("method") {
        if !method.eq_ignore_ascii_case(expected) {
            return false;
        }
    }
    if let Some(expected) = string("host") {
        if uri.host().map(normalized_host) != Some(normalized_host(expected)) {
            return false;
        }
    }
    if let Some(expected) = string("path") {
        let base = expected.trim_end_matches('/');
        // "/app" and "/app/" both cover what is below; only the first is also
        // the page "/app" itself.
        if !base.is_empty()
            && uri.path() != expected
            && !uri
                .path()
                .strip_prefix(base)
                .is_some_and(|rest| rest.starts_with('/'))
        {
            return false;
        }
    }
    // A WebSocket belongs to the http or https origin it was opened on.
    let origin_scheme = normalized_request_scheme(uri);
    if let Some(expected) = string("url_prefix") {
        let url = uri.to_string();
        let origin_url = match (&origin_scheme, url.split_once("://")) {
            (Some(scheme), Some((_, rest))) => format!("{scheme}://{rest}"),
            _ => url.clone(),
        };
        if !url.starts_with(expected) && !origin_url.starts_with(expected) {
            return false;
        }
    }
    if let Some(expected) = string("protocol") {
        if ![uri.scheme_str(), origin_scheme.as_deref()]
            .into_iter()
            .flatten()
            .any(|actual| actual.eq_ignore_ascii_case(expected))
        {
            return false;
        }
    }
    true
}

/// Whether a rule blocks a tunnel whose content cannot be read. A rule for a
/// part of a host blocks it whole, since nothing shows that it stays outside.
fn blocks_tunnel(rule: &NativeProxyRule, authority: &Authority) -> bool {
    if rule.action.get("type").and_then(serde_json::Value::as_str) != Some("block") {
        return false;
    }
    let text = |key: &str| {
        rule.match_criteria
            .get(key)
            .and_then(serde_json::Value::as_str)
    };
    let host = normalized_host(authority.host());
    let named = text("host").map(|expected| normalized_host(expected) == host);
    let prefixed = text("url_prefix")
        .and_then(|prefix| prefix.parse::<hudsucker::hyper::Uri>().ok())
        .and_then(|prefix| {
            let scheme = normalized_request_scheme(&prefix)?;
            Some(
                normalized_host(prefix.host()?) == host
                    && Some(request_port(&prefix, &scheme)) == authority.port_u16(),
            )
        });
    match (named, prefixed) {
        (None, None) => ["http", "https"].iter().any(|scheme| {
            format!("{scheme}://{authority}/")
                .parse()
                .is_ok_and(|uri| rule_matches(rule, &uri, "CONNECT"))
        }),
        (named, prefixed) => named.unwrap_or(true) && prefixed.unwrap_or(true),
    }
}

fn snapshot_rules(rules: &Arc<Mutex<Vec<NativeProxyRule>>>) -> Vec<NativeProxyRule> {
    let now = time::OffsetDateTime::now_utc();
    rules
        .lock()
        .map(|value| {
            value
                .iter()
                .filter(|rule| rule.expires_at.is_none_or(|expires_at| expires_at > now))
                .cloned()
                .collect()
        })
        .unwrap_or_default()
}

fn parse_scope_time(
    value: Option<String>,
    field: &str,
) -> Result<Option<time::OffsetDateTime>, String> {
    value
        .map(|value| {
            time::OffsetDateTime::parse(&value, &time::format_description::well_known::Rfc3339)
                .map_err(|error| format!("invalid Project scope {field}: {error}"))
        })
        .transpose()
}

fn normalize_scope_domain(value: &str) -> Result<String, String> {
    let domain = value.trim().trim_end_matches('.').to_ascii_lowercase();
    let suffix = domain.strip_prefix("*.").unwrap_or(&domain);
    if domain.is_empty()
        || suffix.is_empty()
        || suffix.contains('*')
        || suffix.contains('/')
        || suffix.contains(':')
        || suffix.chars().any(char::is_whitespace)
    {
        return Err("Project scope contains an invalid domain pattern".to_string());
    }
    Ok(domain)
}

/// A host without the brackets that a URL puts around an IPv6 address.
fn bare_host(host: &str) -> &str {
    host.strip_prefix('[')
        .and_then(|value| value.strip_suffix(']'))
        .unwrap_or(host)
}

/// A host in the one form it is compared in: lower case, an IPv6 address
/// without brackets in its canonical spelling, a name without its final dot.
fn normalized_host(host: &str) -> String {
    let bare = bare_host(host);
    if let Ok(address) = bare.parse::<IpAddr>() {
        return address.to_string();
    }
    let name = bare.strip_suffix('.').unwrap_or(bare);
    // "10.0.0.1." is looked up as a name, which may lead to any address, so it
    // must not pass for the address.
    if name.is_empty() || name.ends_with('.') || name.parse::<IpAddr>().is_ok() {
        return bare.to_ascii_lowercase();
    }
    name.to_ascii_lowercase()
}

fn compile_scope_url(value: &str) -> Result<NativeProxyUrl, String> {
    let uri = value
        .parse::<hudsucker::hyper::Uri>()
        .map_err(|_| "Project scope contains an invalid URL".to_string())?;
    let scheme = uri
        .scheme_str()
        .map(str::to_ascii_lowercase)
        .ok_or_else(|| "Project scope URLs require an HTTP or HTTPS scheme".to_string())?;
    if !matches!(scheme.as_str(), "http" | "https") {
        return Err("Project scope URLs require an HTTP or HTTPS scheme".to_string());
    }
    let authority = uri
        .authority()
        .ok_or_else(|| "Project scope URLs require a host".to_string())?;
    if authority.as_str().contains('@') {
        return Err("Project scope URLs cannot contain credentials".to_string());
    }
    let host = uri
        .host()
        .map(normalized_host)
        .filter(|value| !value.is_empty())
        .ok_or_else(|| "Project scope URLs require a host".to_string())?;
    let port = uri
        .port_u16()
        .unwrap_or(if scheme == "https" { 443 } else { 80 });
    Ok(NativeProxyUrl {
        scheme,
        host,
        port,
        path: if uri.path().is_empty() {
            "/".to_string()
        } else {
            uri.path().to_string()
        },
    })
}

fn compile_scope(input: NativeProxyScopeInput) -> Result<NativeProxyScope, String> {
    if input.revision == 0 {
        return Err("Project scope revision must be positive".to_string());
    }
    let allowed_cidrs = input
        .allowed_cidrs
        .iter()
        .map(|value| {
            value
                .parse::<IpNet>()
                .map_err(|_| "Project scope contains an invalid CIDR".to_string())
        })
        .collect::<Result<Vec<_>, _>>()?;
    let allowed_domains = input
        .allowed_domains
        .iter()
        .map(|value| normalize_scope_domain(value))
        .collect::<Result<Vec<_>, _>>()?;
    let allowed_urls = input
        .allowed_urls
        .iter()
        .map(|value| compile_scope_url(value))
        .collect::<Result<Vec<_>, _>>()?;
    let mut allowed_ports = input.allowed_ports;
    allowed_ports.sort_unstable();
    allowed_ports.dedup();
    let not_before = parse_scope_time(input.not_before, "start time")?;
    let not_after = parse_scope_time(input.not_after, "expiry time")?;
    if let (Some(start), Some(end)) = (not_before, not_after) {
        if end <= start {
            return Err("Project scope expiry must be after its start time".to_string());
        }
    }
    Ok(NativeProxyScope {
        revision: input.revision,
        allowed_cidrs,
        allowed_domains,
        allowed_urls,
        allowed_ports,
        allow_all_targets: input.allow_all_targets,
        bypass_permissions: input.bypass_permissions,
        not_before,
        not_after,
    })
}

fn normalized_request_scheme(uri: &hudsucker::hyper::Uri) -> Option<String> {
    match uri.scheme_str()?.to_ascii_lowercase().as_str() {
        "http" | "ws" => Some("http".to_string()),
        "https" | "wss" => Some("https".to_string()),
        _ => None,
    }
}

fn request_port(uri: &hudsucker::hyper::Uri, scheme: &str) -> u16 {
    uri.port_u16()
        .unwrap_or(if scheme == "https" { 443 } else { 80 })
}

fn domain_matches(host: &str, pattern: &str) -> bool {
    let host = host.trim_end_matches('.').to_ascii_lowercase();
    let pattern = pattern.trim_end_matches('.').to_ascii_lowercase();
    if let Some(suffix) = pattern.strip_prefix("*.") {
        host.ends_with(&format!(".{suffix}")) && host != suffix
    } else {
        host == pattern
    }
}

/// Whether a request path stays under an authorized path prefix. Mirrors
/// `url_path_within` in `src/nebula/v3/policy.py`: the path begins with the
/// prefix as written, never steps above it, and has no form that a server
/// could resolve to somewhere else.
fn url_path_within(candidate: &str, prefix: &str) -> bool {
    let base = prefix.trim_end_matches('/');
    if base.is_empty() {
        return true;
    }
    let path = if candidate.is_empty() { "/" } else { candidate };
    let Some(remainder) = path.strip_prefix(base) else {
        return false;
    };
    if remainder.is_empty() {
        return true;
    }
    if !remainder.starts_with('/') || remainder.contains('\\') || remainder.contains("//") {
        return false;
    }
    let mut depth = 0_i32;
    for segment in remainder[1..].split('/') {
        if segment == ".." {
            depth -= 1;
            if depth < 0 {
                return false;
            }
        } else if !matches!(segment, "" | ".") {
            let Some(decoded) = decode_unambiguous_segment(segment) else {
                return false;
            };
            // Some servers drop path parameters and padding, which turns
            // "..;x" or "..%00" into a parent segment.
            let name = decoded.split(|byte| *byte == b';').next().unwrap_or(&[]);
            let padding = |byte: &u8| *byte <= b' ' || *byte == 0x7f;
            let start = name.iter().position(|byte| !padding(byte)).unwrap_or(0);
            let end = name
                .iter()
                .rposition(|byte| !padding(byte))
                .map_or(start, |index| index + 1);
            if matches!(&name[start..end], b"." | b"..") {
                return false;
            }
            depth += 1;
        }
    }
    true
}

/// Decode one path segment, or `None` for a malformed escape, a doubly encoded
/// byte, or an encoded dot, slash, backslash or overlong UTF-8 lead byte.
fn decode_unambiguous_segment(segment: &str) -> Option<Vec<u8>> {
    let bytes = segment.as_bytes();
    let escaped = |index: usize| -> Option<u8> {
        let high = char::from(*bytes.get(index)?).to_digit(16)?;
        let low = char::from(*bytes.get(index + 1)?).to_digit(16)?;
        u8::try_from(high * 16 + low).ok()
    };
    let mut decoded = Vec::with_capacity(bytes.len());
    let mut index = 0;
    while index < bytes.len() {
        if bytes[index] != b'%' {
            decoded.push(bytes[index]);
            index += 1;
            continue;
        }
        let value = escaped(index + 1)?;
        if matches!(value, b'.' | b'/' | b'\\' | 0xc0 | 0xc1)
            || (value == b'%' && escaped(index + 3).is_some())
        {
            return None;
        }
        decoded.push(value);
        index += 3;
    }
    Some(decoded)
}

fn scope_allows_uri(scope: &NativeProxyScope, uri: &hudsucker::hyper::Uri) -> bool {
    scope_allows_uri_for_request(scope, uri, false)
}

fn scope_allows_uri_for_request(
    scope: &NativeProxyScope,
    uri: &hudsucker::hyper::Uri,
    is_connect: bool,
) -> bool {
    let Some(scheme) = normalized_request_scheme(uri) else {
        return false;
    };
    let Some(host) = uri.host().map(normalized_host) else {
        return false;
    };
    if scope.bypass_permissions {
        return true;
    }
    let port = request_port(uri, &scheme);
    let now = time::OffsetDateTime::now_utc();
    if scope.not_before.is_some_and(|value| now < value)
        || scope.not_after.is_some_and(|value| now >= value)
    {
        return false;
    }
    if scope.allow_all_targets {
        return true;
    }
    if !scope.allowed_ports.is_empty() && scope.allowed_ports.binary_search(&port).is_err() {
        return false;
    }
    let host_allowed = host
        .parse::<IpAddr>()
        .map(|address| {
            scope
                .allowed_cidrs
                .iter()
                .any(|network| network.contains(&address))
        })
        .unwrap_or_else(|_| {
            scope
                .allowed_domains
                .iter()
                .any(|pattern| domain_matches(&host, pattern))
        });
    if host_allowed {
        return true;
    }
    scope.allowed_urls.iter().any(|allowed| {
        // A CONNECT names only a host and port. The requests inside it are
        // checked again with their scheme and path.
        allowed.host == host
            && allowed.port == port
            && (is_connect
                || (allowed.scheme == scheme && url_path_within(uri.path(), &allowed.path)))
    })
}

fn snapshot_scope(scope: &Arc<Mutex<Option<NativeProxyScope>>>) -> Option<NativeProxyScope> {
    scope.lock().ok().and_then(|value| value.clone())
}

fn scope_uri_for_request(request: &Request<Body>) -> Option<hudsucker::hyper::Uri> {
    if request.method() == hudsucker::hyper::Method::CONNECT && request.uri().scheme().is_none() {
        let authority = request.uri().authority()?.as_str();
        return format!("https://{authority}/").parse().ok(); // diagnostic-expected: malformed CONNECT authorities fail closed
    }
    Some(request.uri().clone())
}

fn local_response(status: hudsucker::hyper::StatusCode, detail: &str) -> Response<Body> {
    Response::builder()
        .status(status)
        .header("content-type", "text/plain; charset=utf-8")
        .header("cache-control", "no-store")
        .body(Body::from(detail.chars().take(2_000).collect::<String>()))
        .unwrap_or_else(|_| Response::new(Body::empty()))
}

/// Make the headers describe the replacement instead of the original body.
fn describe_replaced_body(headers: &mut hudsucker::hyper::HeaderMap, length: usize) {
    for name in [
        header::CONTENT_ENCODING,
        header::TRANSFER_ENCODING,
        header::TRAILER,
    ] {
        headers.remove(name);
    }
    headers.insert(header::CONTENT_LENGTH, HeaderValue::from(length));
}

/// Whether a message carries no body at all, as opposed to one not read yet.
fn has_no_body(body: &Body) -> bool {
    body.is_end_stream() || body.size_hint().exact() == Some(0)
}

/// Let the sender finish a body that is not passed on.
fn discard_body(mut body: Body) {
    tokio::spawn(async move { while let Some(Ok(_)) = body.frame().await {} });
}

fn replacement_value(
    action: &serde_json::Map<String, serde_json::Value>,
) -> Result<Vec<u8>, String> {
    let value = action
        .get("body")
        .or_else(|| action.get("value"))
        .and_then(serde_json::Value::as_str)
        .ok_or_else(|| "body replacement rules require a bounded string body".to_string())?;
    if value.len() > MAX_PROXY_MUTATION_BYTES {
        return Err("proxy body replacement exceeds the 1 MiB limit".to_string());
    }
    Ok(value.as_bytes().to_vec())
}

fn capturable_media_type(headers: &hudsucker::hyper::HeaderMap) -> Option<String> {
    let media_type = headers
        .get(hudsucker::hyper::header::CONTENT_TYPE)
        .and_then(|value| value.to_str().ok())
        .map(|value| {
            value
                .split_once(';')
                .map_or(value, |(head, _)| head)
                .trim()
                .to_ascii_lowercase()
        })
        .filter(|value| {
            // An event stream has no end to wait for.
            (value.starts_with("text/") && value != "text/event-stream")
                || value.contains("json")
                || value == "application/x-www-form-urlencoded"
                || value == "application/graphql"
                || value == "application/xml"
        })?;
    if headers
        .get(hudsucker::hyper::header::CONTENT_ENCODING)
        .and_then(|value| value.to_str().ok())
        .is_some_and(|value| !value.eq_ignore_ascii_case("identity"))
    {
        return None;
    }
    Some(media_type)
}

#[allow(clippy::result_large_err)]
async fn mutate_request(
    mut request: Request<Body>,
    rules: &[NativeProxyRule],
) -> Result<(Request<Body>, Vec<NativeProxyRule>), Response<Body>> {
    let mut matched_rules = Vec::new();
    for rule in rules {
        if !rule_matches(rule, request.uri(), request.method().as_str()) {
            continue;
        }
        let action_type = rule
            .action
            .get("type")
            .and_then(serde_json::Value::as_str)
            .unwrap_or("pass");
        match action_type {
            "pass" => {}
            "block" => {
                return Err(local_response(
                    hudsucker::hyper::StatusCode::FORBIDDEN,
                    "Nebula blocked this request by an active Project proxy rule.",
                ));
            }
            "delay" => {
                let millis = rule
                    .action
                    .get("milliseconds")
                    .or_else(|| rule.action.get("ms"))
                    .and_then(serde_json::Value::as_u64)
                    .unwrap_or(0)
                    .min(30_000);
                sleep(Duration::from_millis(millis)).await;
            }
            "redirect" => {
                let target = rule
                    .action
                    .get("url")
                    .or_else(|| rule.action.get("target"))
                    .and_then(serde_json::Value::as_str)
                    .ok_or_else(|| {
                        local_response(
                            hudsucker::hyper::StatusCode::BAD_GATEWAY,
                            "Nebula rejected an invalid proxy redirect rule.",
                        )
                    })?;
                let parsed = target.parse::<hudsucker::hyper::Uri>().map_err(|_| {
                    local_response(
                        hudsucker::hyper::StatusCode::BAD_GATEWAY,
                        "Nebula rejected an invalid proxy redirect rule.",
                    )
                })?;
                if !matches!(parsed.scheme_str(), Some("http") | Some("https"))
                    || parsed.authority().is_none()
                    || parsed
                        .authority()
                        .is_some_and(|authority| authority.as_str().contains('@'))
                    || target.contains('#')
                {
                    return Err(local_response(
                        hudsucker::hyper::StatusCode::BAD_GATEWAY,
                        "Nebula rejected an invalid proxy redirect rule.",
                    ));
                }
                *request.uri_mut() = parsed;
            }
            "set_header" => {
                let name = rule
                    .action
                    .get("name")
                    .and_then(serde_json::Value::as_str)
                    .ok_or_else(|| {
                        local_response(
                            hudsucker::hyper::StatusCode::BAD_GATEWAY,
                            "Nebula rejected an invalid header rule.",
                        )
                    })?;
                let value = rule
                    .action
                    .get("value")
                    .and_then(serde_json::Value::as_str)
                    .ok_or_else(|| {
                        local_response(
                            hudsucker::hyper::StatusCode::BAD_GATEWAY,
                            "Nebula rejected an invalid header rule.",
                        )
                    })?;
                let name = hudsucker::hyper::header::HeaderName::from_bytes(name.as_bytes())
                    .map_err(|_| {
                        local_response(
                            hudsucker::hyper::StatusCode::BAD_GATEWAY,
                            "Nebula rejected an invalid header name.",
                        )
                    })?;
                let value =
                    hudsucker::hyper::header::HeaderValue::from_str(value).map_err(|_| {
                        local_response(
                            hudsucker::hyper::StatusCode::BAD_GATEWAY,
                            "Nebula rejected an invalid header value.",
                        )
                    })?;
                request.headers_mut().insert(name, value);
            }
            "remove_header" => {
                let name = rule
                    .action
                    .get("name")
                    .and_then(serde_json::Value::as_str)
                    .ok_or_else(|| {
                        local_response(
                            hudsucker::hyper::StatusCode::BAD_GATEWAY,
                            "Nebula rejected an invalid header rule.",
                        )
                    })?;
                let name = hudsucker::hyper::header::HeaderName::from_bytes(name.as_bytes())
                    .map_err(|_| {
                        local_response(
                            hudsucker::hyper::StatusCode::BAD_GATEWAY,
                            "Nebula rejected an invalid header name.",
                        )
                    })?;
                request.headers_mut().remove(name);
            }
            "replace_body" => {
                let replacement = replacement_value(&rule.action).map_err(|_| {
                    local_response(
                        hudsucker::hyper::StatusCode::BAD_GATEWAY,
                        "Nebula rejected an invalid body replacement rule.",
                    )
                })?;
                if has_no_body(request.body()) {
                    matched_rules.push(rule.clone());
                    continue;
                }
                let (mut parts, original) = request.into_parts();
                discard_body(original);
                describe_replaced_body(&mut parts.headers, replacement.len());
                request = Request::from_parts(parts, Body::from(replacement));
            }
            "ws_drop" | "ws_replace" => {}
            _ => {
                return Err(local_response(
                    hudsucker::hyper::StatusCode::BAD_GATEWAY,
                    "Nebula rejected a proxy rule error.",
                ));
            }
        }
        matched_rules.push(rule.clone());
    }
    Ok((request, matched_rules))
}

impl CaptureHandler {
    fn blocked_request(
        &self,
        request_id: u64,
        request: &Request<Body>,
        detail: String,
    ) -> Response<Body> {
        let response = local_response(
            hudsucker::hyper::StatusCode::FORBIDDEN,
            "Nebula blocked this browser request because it is outside the active Project scope or proxy policy.",
        );
        let event = TrafficEvent {
            session_id: self.session_id.clone(),
            tab_id: self.tab_id.clone(),
            method: request.method().to_string(),
            url: scope_uri_for_request(request)
                .unwrap_or_else(|| request.uri().clone())
                .to_string(),
            protocol: protocol(request.version()),
            status_code: Some(response.status().as_u16()),
            request_headers: redacted_headers(request.headers()),
            response_headers: redacted_headers(response.headers()),
            request_bytes: request.body().size_hint().exact(),
            response_bytes: response.body().size_hint().exact(),
            duration_ms: 0,
            error: Some(detail),
            request_id,
            blocked: true,
            request_body: None,
            response_body: None,
        };
        deliver_traffic(&*self.events, event);
        response
    }

    /// Give the browser the answer of the server, after the operator and the
    /// rules had their say, and report the exchange.
    async fn deliver_response(
        &self,
        request: PendingRequest,
        response: Response<Body>,
    ) -> Response<Body> {
        let request_id = request.request_id;
        if self.interception_enabled.load(Ordering::Relaxed) {
            let transaction_id =
                format!("{}-{}-{request_id}-response", self.session_id, self.tab_id);
            let (sender, receiver) = oneshot::channel();
            if let Ok(mut pending) = self.pending_intercepts.lock() {
                pending.insert(transaction_id.clone(), sender);
            } else {
                return local_response(
                    hudsucker::hyper::StatusCode::BAD_GATEWAY,
                    "Nebula failed closed because the response intercept registry is unavailable.",
                );
            }
            let event = InterceptEvent {
                project_id: self.project_id.clone(),
                session_id: self.session_id.clone(),
                tab_id: self.tab_id.clone(),
                transaction_id: transaction_id.clone(),
                phase: "response",
                method: request.method.clone(),
                url: request.url.clone(),
                headers: redacted_headers(response.headers()).into_iter().collect(),
                status_code: Some(response.status().as_u16()),
                timeout_seconds: 60,
            };
            if deliver(&*self.events, "nebula-browser-intercept", event).is_err() {
                if let Ok(mut pending) = self.pending_intercepts.lock() {
                    pending.remove(&transaction_id);
                }
                return local_response(
                    hudsucker::hyper::StatusCode::BAD_GATEWAY,
                    "Nebula failed closed because the paused response could not be persisted.",
                );
            }
            match timeout(Duration::from_secs(60), receiver).await {
                Ok(Ok(NativeInterceptDecision::Forward(_))) => {}
                Ok(Ok(NativeInterceptDecision::Drop)) => {
                    return local_response(
                        hudsucker::hyper::StatusCode::FORBIDDEN,
                        "Nebula dropped this intercepted browser response.",
                    );
                }
                _ => {
                    if let Ok(mut pending) = self.pending_intercepts.lock() {
                        pending.remove(&transaction_id);
                    }
                    return local_response(
                        hudsucker::hyper::StatusCode::GATEWAY_TIMEOUT,
                        "Nebula failed closed because the paused response expired.",
                    );
                }
            }
        }
        let response = match mutate_response(response, &request.method, &request.rules) {
            Ok(value) => value,
            Err(value) => value,
        };
        let capture = if self.capture_bodies.load(Ordering::Relaxed)
            && may_have_body(&request.method, response.status())
            && !has_no_body(response.body())
        {
            capturable_media_type(response.headers()).map(BodyCapture::new)
        } else {
            None
        };
        let status = response.status();
        let headers = redacted_headers(response.headers());
        let bytes = response.body().size_hint().exact();
        let Some(capture) = capture else {
            deliver_traffic(
                &*self.events,
                self.exchange(request, status, headers, bytes, None),
            );
            return response;
        };
        // The exchange is complete once its body has passed.
        let handler = self.clone();
        let copy = capture.clone();
        let report = move || {
            let mut event = handler.exchange(
                request,
                status,
                headers,
                bytes.or_else(|| copy.complete_size()),
                None,
            );
            event.response_body = copy.snapshot();
            deliver_traffic(&*handler.events, event);
        };
        response.map(|body| CapturingBody::wrap(body, capture, Some(Box::new(report))))
    }

    /// Answer a request whose server could not be reached.
    fn deliver_failure(&self, request: Option<PendingRequest>) -> Response<Body> {
        let response = local_response(
            hudsucker::hyper::StatusCode::BAD_GATEWAY,
            "Nebula could not reach the in-scope upstream browser target.",
        );
        if let Some(request) = request {
            deliver_traffic(
                &*self.events,
                self.exchange(
                    request,
                    response.status(),
                    redacted_headers(response.headers()),
                    response.body().size_hint().exact(),
                    Some("upstream request failed".to_string()),
                ),
            );
        }
        response
    }

    fn exchange(
        &self,
        request: PendingRequest,
        status: hudsucker::hyper::StatusCode,
        response_headers: BTreeMap<String, String>,
        response_bytes: Option<u64>,
        error: Option<String>,
    ) -> TrafficEvent {
        TrafficEvent {
            session_id: self.session_id.clone(),
            tab_id: self.tab_id.clone(),
            method: request.method,
            url: request.url,
            protocol: request.protocol,
            status_code: Some(status.as_u16()),
            request_headers: request.request_headers,
            response_headers,
            request_bytes: request.request_bytes.or_else(|| {
                request
                    .request_body
                    .as_ref()
                    .and_then(BodyCapture::complete_size)
            }),
            response_bytes,
            duration_ms: request
                .started
                .elapsed()
                .as_millis()
                .min(u128::from(u64::MAX)) as u64,
            error,
            request_id: request.request_id,
            blocked: false,
            request_body: request
                .request_body
                .as_ref()
                .and_then(BodyCapture::snapshot),
            response_body: None,
        }
    }

    /// Report traffic that is no HTTP exchange and did not get through.
    fn report_unopened(&self, method: &str, url: String, blocked: bool, error: &str) {
        deliver_traffic(
            &*self.events,
            TrafficEvent {
                session_id: self.session_id.clone(),
                tab_id: self.tab_id.clone(),
                method: method.to_string(),
                url,
                protocol: "unknown",
                status_code: Some(if blocked { 403 } else { 502 }),
                request_headers: BTreeMap::new(),
                response_headers: BTreeMap::new(),
                request_bytes: None,
                response_bytes: None,
                duration_ms: 0,
                error: Some(error.to_string()),
                request_id: self.next_request_id.fetch_add(1, Ordering::Relaxed),
                blocked,
                request_body: None,
                response_body: None,
            },
        );
    }

    /// Open the tunnel of a CONNECT and decide by its first bytes who serves it.
    fn accept_connect(&self, mut request: Request<Body>) -> Response<Body> {
        // Without a port it is open which one the scope was asked about.
        let Some(authority) = request
            .uri()
            .authority()
            .filter(|authority| authority.port_u16().is_some())
            .cloned()
        else {
            return local_response(
                hudsucker::hyper::StatusCode::BAD_REQUEST,
                "Nebula rejected a CONNECT without a host and port.",
            );
        };
        let upgrade = hudsucker::hyper::upgrade::on(&mut request);
        let handler = self.clone();
        tokio::spawn(async move {
            let Ok(client) = upgrade.await else {
                return; // diagnostic-expected: the browser left before the tunnel was open
            };
            tokio::select! {
                () = handler.connector.stopped() => {}
                // diagnostic-expected: either end of a tunnel may close at any time
                _ = handler.serve_connect(TokioIo::new(client), &authority) => {}
            }
        });
        Response::new(Body::empty())
    }

    async fn serve_connect(
        &self,
        mut client: TokioIo<Upgraded>,
        authority: &Authority,
    ) -> io::Result<()> {
        let mut preface = Vec::with_capacity(4);
        let web = loop {
            if let Some(web) = opens_web_request(&preface) {
                break web;
            }
            let mut chunk = [0_u8; 4];
            let room = chunk.len() - preface.len();
            let read = client.read(&mut chunk[..room]).await?;
            if read == 0 {
                return Ok(());
            }
            preface.extend_from_slice(&chunk[..read]);
        };
        if web {
            let mut intercepted = TcpStream::connect(self.reentry.address).await?;
            let mut opening = format!(
                "CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n{CONNECT_TOKEN_HEADER}: {}\r\n\r\n",
                self.reentry.token
            )
            .into_bytes();
            opening.extend_from_slice(&preface);
            intercepted.write_all(&opening).await?;
            // Neither TLS nor HTTP lets the server speak before the browser is done.
            let mut answer = Vec::new();
            while !answer.ends_with(b"\r\n\r\n") {
                if answer.len() > 16_384 || intercepted.read_buf(&mut answer).await? == 0 {
                    return Ok(());
                }
            }
            if !answer.starts_with(b"HTTP/1.1 200") {
                return Ok(());
            }
            tokio::io::copy_bidirectional(&mut client, &mut intercepted).await?;
            return Ok(());
        }
        // Requests in this tunnel cannot be read, so the scope must allow the
        // whole host and port, not only some paths of it.
        let destination = format!("http://{authority}/");
        let Ok(uri) = destination.parse::<hudsucker::hyper::Uri>() else {
            return Ok(());
        };
        let secure = format!("https://{authority}/").parse().ok(); // diagnostic-expected: the same authority parsed above
        if !snapshot_scope(&self.scope).is_some_and(|scope| {
            scope_allows_uri(&scope, &uri)
                || secure
                    .as_ref()
                    .is_some_and(|secure| scope_allows_uri(&scope, secure))
        }) {
            self.report_unopened(
                "CONNECT",
                destination,
                true,
                "a tunnel that is not HTTP needs the whole host and port in the Project scope",
            );
            return Ok(());
        }
        if snapshot_rules(&self.rules)
            .iter()
            .any(|rule| blocks_tunnel(rule, authority))
        {
            self.report_unopened(
                "CONNECT",
                destination,
                true,
                "a Project proxy rule blocks this host",
            );
            return Ok(());
        }
        match self.connector.clone().call(uri).await {
            Ok(server) => {
                let mut server = TokioIo::new(server);
                server.write_all(&preface).await?;
                server.flush().await?;
                tokio::io::copy_bidirectional(&mut client, &mut server).await?;
            }
            Err(_) => {
                self.report_unopened("CONNECT", destination, false, "upstream tunnel failed");
            }
        }
        Ok(())
    }

    /// Open a WebSocket over the active route. The handshake is the browser's
    /// own, except for extensions, whose frames could not be read here.
    async fn open_websocket(
        &self,
        mut request: Request<Body>,
        pending: PendingRequest,
    ) -> Response<Body> {
        let browser = hudsucker::hyper::upgrade::on(&mut request);
        let target = websocket_uri(request.uri());
        let mut answer = match self.websocket_handshake(request).await {
            Ok(value) => value,
            Err(_) => return self.deliver_failure(Some(pending)),
        };
        if answer.status() != hudsucker::hyper::StatusCode::SWITCHING_PROTOCOLS {
            return self.deliver_response(pending, answer.map(Body::from)).await;
        }
        let server = hudsucker::hyper::upgrade::on(&mut answer);
        let (mut parts, _) = answer.into_parts();
        parts.headers.remove(header::SEC_WEBSOCKET_EXTENSIONS);
        let handler = self.clone();
        tokio::spawn(async move { handler.relay_websocket(target, browser, server).await });
        Response::from_parts(parts, Body::empty())
    }

    async fn websocket_handshake(
        &self,
        request: Request<Body>,
    ) -> Result<Response<hudsucker::hyper::body::Incoming>, BoxConnectorError> {
        let (parts, _) = request.into_parts();
        let transport = self.connector.http1_only().call(parts.uri.clone()).await?;
        let (mut sender, connection) = hudsucker::hyper::client::conn::http1::Builder::new()
            .title_case_headers(true)
            .preserve_header_case(true)
            .handshake::<_, Body>(transport)
            .await?;
        tokio::spawn(async move {
            // diagnostic-expected: the request below reports a failed connection
            let _ = connection.with_upgrades().await;
        });
        let mut upstream = Request::builder()
            .method(parts.method)
            .uri(
                parts
                    .uri
                    .path_and_query()
                    .map_or("/", |value| value.as_str()),
            )
            .body(Body::empty())?;
        *upstream.headers_mut() = parts.headers;
        let headers = upstream.headers_mut();
        for name in [
            header::CONTENT_LENGTH,
            header::PROXY_AUTHORIZATION,
            header::SEC_WEBSOCKET_EXTENSIONS,
            header::TRANSFER_ENCODING,
        ] {
            headers.remove(name);
        }
        headers.remove("proxy-connection");
        // A rule or the operator may have moved the request to another host.
        headers.insert(header::HOST, host_header(&parts.uri)?);
        Ok(sender.send_request(upstream).await?)
    }

    async fn relay_websocket(
        &self,
        target: hudsucker::hyper::Uri,
        browser: OnUpgrade,
        server: OnUpgrade,
    ) {
        let Ok((browser, server)) = tokio::try_join!(browser, server) else {
            return; // diagnostic-expected: one side left before the socket was open
        };
        let config = WebSocketConfig::default()
            .max_message_size(Some(MAX_WEBSOCKET_MESSAGE_BYTES))
            .max_frame_size(Some(MAX_WEBSOCKET_MESSAGE_BYTES));
        let browser =
            WebSocketStream::from_raw_socket(TokioIo::new(browser), Role::Server, Some(config))
                .await;
        let server =
            WebSocketStream::from_raw_socket(TokioIo::new(server), Role::Client, Some(config))
                .await;
        let (to_browser, from_browser) = browser.split();
        let (to_server, from_server) = server.split();
        let outgoing = self.pump_messages("client", &target, from_browser, to_server);
        let incoming = self.pump_messages("server", &target, from_server, to_browser);
        tokio::pin!(outgoing, incoming);
        // Each side is told why the other one ended. Then the rest of its
        // closing handshake has a moment before both connections are dropped.
        let rest = tokio::select! {
            () = &mut outgoing => timeout(WEBSOCKET_CLOSE_WAIT, incoming).await,
            () = &mut incoming => timeout(WEBSOCKET_CLOSE_WAIT, outgoing).await,
        };
        drop(rest); // diagnostic-expected: a peer that never answers a close is cut off
    }

    async fn pump_messages(
        &self,
        direction: &'static str,
        target: &hudsucker::hyper::Uri,
        mut from: impl Stream<Item = tungstenite::Result<Message>> + Unpin,
        mut to: impl Sink<Message, Error = tungstenite::Error> + Unpin,
    ) {
        let ending = loop {
            match from.next().await {
                Some(Ok(message)) => match self.relay_message(direction, target, message) {
                    RelayedMessage::Forward(message) => {
                        if to.send(message).await.is_err() {
                            return; // diagnostic-expected: the other direction reports the closed side
                        }
                    }
                    RelayedMessage::Dropped => {}
                    RelayedMessage::OutOfScope => {
                        break (CloseCode::Policy, "outside the active Project scope");
                    }
                },
                Some(Err(tungstenite::Error::Capacity(_))) => {
                    break (CloseCode::Size, "message larger than the proxy relays");
                }
                Some(Err(tungstenite::Error::Protocol(
                    tungstenite::error::ProtocolError::ResetWithoutClosingHandshake,
                )))
                | None => break (CloseCode::Away, ""),
                Some(Err(tungstenite::Error::Protocol(_) | tungstenite::Error::Utf8(_))) => {
                    break (CloseCode::Protocol, "invalid WebSocket data");
                }
                Some(Err(_)) => break (CloseCode::Away, ""),
            }
        };
        // diagnostic-expected: after a normal closing handshake this side is closed already
        let _ = to
            .send(Message::Close(Some(CloseFrame {
                code: ending.0,
                reason: ending.1.into(),
            })))
            .await;
    }

    /// Report one message and apply the scope and the rules to it.
    fn relay_message(
        &self,
        direction: &'static str,
        target: &hudsucker::hyper::Uri,
        message: Message,
    ) -> RelayedMessage {
        if snapshot_scope(&self.scope).is_none_or(|scope| !scope_allows_uri(&scope, target)) {
            self.report_unopened(
                "WEBSOCKET",
                target.to_string(),
                true,
                "WebSocket rejected by Project scope",
            );
            return RelayedMessage::OutOfScope;
        }
        let (opcode, bytes): (&'static str, &[u8]) = match &message {
            Message::Text(text) => ("text", text.as_bytes()),
            Message::Binary(value) => ("binary", value.as_ref()),
            Message::Ping(value) => ("ping", value.as_ref()),
            Message::Pong(value) => ("pong", value.as_ref()),
            Message::Close(_) => ("close", &[]),
            Message::Frame(_) => ("binary", &[]),
        };
        let event = WebSocketFrameEvent {
            session_id: self.session_id.clone(),
            tab_id: self.tab_id.clone(),
            url: target.to_string(),
            direction,
            opcode,
            // WebSocket frames are untrusted message data.  Keep only a digest
            // and bounded length in the default headers/metadata capture mode;
            // the native runtime has no body-artifact path to hold a preview.
            payload_preview: String::new(),
            payload_sha256: format!("{:x}", Sha256::digest(bytes)),
            payload_bytes: bytes.len(),
            truncated: true,
        };
        if deliver(&*self.events, "nebula-browser-websocket-frame", event).is_err() {
            self.events.record_failure(
                "desktop.browser.proxy_websocket_delivery_failed",
                "A captured browser WebSocket frame could not be delivered to the interface.",
                "event-delivery",
            );
        }
        // The proxy has answered a ping itself. Passing it on would bring a
        // second answer from the other side.
        if message.is_ping() {
            return RelayedMessage::Dropped;
        }
        // Pongs and closes keep the connection itself correct; rules are about data.
        if !matches!(message, Message::Text(_) | Message::Binary(_)) {
            return RelayedMessage::Forward(message);
        }
        let rules = snapshot_rules(&self.rules);
        let action = rules
            .iter()
            .filter(|rule| rule_matches(rule, target, "WEBSOCKET"))
            .find_map(
                |rule| match rule.action.get("type").and_then(serde_json::Value::as_str) {
                    Some("ws_drop") => Some(None),
                    Some("ws_replace") => Some(replacement_value(&rule.action).ok()),
                    _ => None,
                },
            );
        match (action, message) {
            (None, message) => RelayedMessage::Forward(message),
            (Some(None), _) => RelayedMessage::Dropped,
            (Some(Some(value)), Message::Binary(_)) => {
                RelayedMessage::Forward(Message::Binary(value.into()))
            }
            (Some(Some(value)), _) => RelayedMessage::Forward(Message::Text(
                String::from_utf8_lossy(&value).to_string().into(),
            )),
        }
    }
}

enum RelayedMessage {
    Forward(Message),
    Dropped,
    OutOfScope,
}

/// Whether the first bytes of a tunnel open TLS or plain HTTP; `None` until
/// there are enough of them.
fn opens_web_request(preface: &[u8]) -> Option<bool> {
    const TLS: &[u8] = b"\x16\x03";
    const HTTP: &[u8] = b"GET ";
    if preface.starts_with(TLS) || preface.starts_with(HTTP) {
        Some(true)
    } else if TLS.starts_with(preface) || HTTP.starts_with(preface) {
        None
    } else {
        Some(false)
    }
}

/// The same test hudsucker makes, which must never see such a request.
fn is_websocket_upgrade(headers: &hudsucker::hyper::HeaderMap) -> bool {
    let lists = |name: header::HeaderName, token: &str| {
        headers.get_all(name).iter().any(|value| {
            value
                .as_bytes()
                .split(|byte| *byte == b',')
                .any(|item| item.trim_ascii().eq_ignore_ascii_case(token.as_bytes()))
        })
    };
    lists(header::CONNECTION, "upgrade") && lists(header::UPGRADE, "websocket")
}

fn websocket_uri(uri: &hudsucker::hyper::Uri) -> hudsucker::hyper::Uri {
    let mut parts = uri.clone().into_parts();
    let scheme = if uri.scheme_str() == Some("https") {
        "wss"
    } else {
        "ws"
    };
    parts.scheme = scheme.parse().ok(); // diagnostic-expected: both schemes are valid
    hudsucker::hyper::Uri::from_parts(parts).unwrap_or_else(|_| uri.clone())
}

fn host_header(uri: &hudsucker::hyper::Uri) -> Result<HeaderValue, BoxConnectorError> {
    let host = uri.host().ok_or("the WebSocket target has no host")?;
    let default_port = if uri.scheme_str() == Some("https") {
        443
    } else {
        80
    };
    Ok(match uri.port_u16() {
        Some(port) if port != default_port => format!("{host}:{port}"),
        _ => host.to_string(),
    }
    .parse()?)
}

/// Whether HTTP allows a body in the answer to this request.
fn may_have_body(method: &str, status: hudsucker::hyper::StatusCode) -> bool {
    use hudsucker::hyper::StatusCode;
    method != "HEAD"
        && !status.is_informational()
        && !matches!(status, StatusCode::NO_CONTENT | StatusCode::NOT_MODIFIED)
}

impl HttpHandler for CaptureHandler {
    async fn handle_request(
        &mut self,
        _context: &HttpContext,
        mut request: Request<Body>,
    ) -> RequestOrResponse {
        let reentered = request
            .headers_mut()
            .remove(CONNECT_TOKEN_HEADER)
            .is_some_and(|value| value.as_bytes() == self.reentry.token.as_bytes());
        if let Some(uri) = request
            .uri()
            .authority()
            .and_then(stood_in_for)
            .and_then(|authority| with_authority(request.uri(), authority))
        {
            *request.uri_mut() = uri;
        }
        let request_id = self.next_request_id.fetch_add(1, Ordering::Relaxed);
        let original_method = request.method().to_string();
        let original_url = request.uri().to_string();
        let original_protocol = protocol(request.version());
        let original_headers = redacted_headers(request.headers());
        let original_bytes = request.body().size_hint().exact();
        let scope = snapshot_scope(&self.scope);
        let scope_uri = scope_uri_for_request(&request);
        if let Some(scope) = scope.as_ref() {
            if scope_uri.as_ref().is_none_or(|uri| {
                !scope_allows_uri_for_request(
                    scope,
                    uri,
                    request.method() == hudsucker::hyper::Method::CONNECT,
                )
            }) {
                return self
                    .blocked_request(
                        request_id,
                        &request,
                        format!(
                            "request rejected by Project scope revision {}",
                            scope.revision
                        ),
                    )
                    .into();
            }
        } else {
            return self
                .blocked_request(
                    request_id,
                    &request,
                    "no compiled Project scope is active for this browser session".to_string(),
                )
                .into();
        }
        if request.method() == hudsucker::hyper::Method::CONNECT {
            // Hudsucker performs the TLS interception itself; the inner HTTPS
            // requests are checked and captured by their own handler clones.
            // It dials anything that is not a web request directly, past the
            // upstream proxy, so it only gets a CONNECT known to carry one.
            if !reentered {
                return self.accept_connect(request).into();
            }
            let stand_in = request
                .uri()
                .authority()
                .and_then(stand_in_for)
                .and_then(|authority| with_authority(request.uri(), authority));
            return match stand_in {
                Some(uri) => {
                    *request.uri_mut() = uri;
                    request.into()
                }
                None => local_response(
                    hudsucker::hyper::StatusCode::BAD_REQUEST,
                    "Nebula rejected an invalid CONNECT.",
                )
                .into(),
            };
        }
        if self.interception_enabled.load(Ordering::Relaxed) {
            let transaction_id = format!("{}-{}-{request_id}", self.session_id, self.tab_id);
            let (sender, receiver) = oneshot::channel();
            let registered = match self.pending_intercepts.lock() {
                Ok(mut pending) => {
                    pending.insert(transaction_id.clone(), sender);
                    true
                }
                Err(_) => false,
            };
            if !registered {
                return self
                    .blocked_request(
                        request_id,
                        &request,
                        "the native intercept registry is unavailable".to_string(),
                    )
                    .into();
            }
            let event = InterceptEvent {
                project_id: self.project_id.clone(),
                session_id: self.session_id.clone(),
                tab_id: self.tab_id.clone(),
                transaction_id: transaction_id.clone(),
                phase: "request",
                method: original_method.clone(),
                url: scope_uri.as_ref().unwrap_or(request.uri()).to_string(),
                headers: original_headers
                    .iter()
                    .map(|(name, value)| (name.clone(), value.clone()))
                    .collect(),
                status_code: None,
                timeout_seconds: 60,
            };
            if deliver(&*self.events, "nebula-browser-intercept", event).is_err() {
                if let Ok(mut pending) = self.pending_intercepts.lock() {
                    pending.remove(&transaction_id);
                }
                return self
                    .blocked_request(
                        request_id,
                        &request,
                        "the paused transaction could not be delivered to Core".to_string(),
                    )
                    .into();
            }
            match timeout(Duration::from_secs(60), receiver).await {
                Ok(Ok(NativeInterceptDecision::Forward(edits))) => {
                    if let Err(error) = apply_intercept_edits(&mut request, edits) {
                        return self.blocked_request(request_id, &request, error).into();
                    }
                }
                Ok(Ok(NativeInterceptDecision::Drop)) => {
                    return local_response(
                        hudsucker::hyper::StatusCode::FORBIDDEN,
                        "Nebula dropped this intercepted browser request.",
                    )
                    .into();
                }
                _ => {
                    if let Ok(mut pending) = self.pending_intercepts.lock() {
                        pending.remove(&transaction_id);
                    }
                    return self
                        .blocked_request(
                            request_id,
                            &request,
                            "the paused browser transaction expired without a decision".to_string(),
                        )
                        .into();
                }
            }
        }
        let rules = snapshot_rules(&self.rules);
        let (mut request, matched_rules) = match mutate_request(request, &rules).await {
            Ok(value) => value,
            Err(response) => {
                deliver_traffic(
                    &*self.events,
                    TrafficEvent {
                        session_id: self.session_id.clone(),
                        tab_id: self.tab_id.clone(),
                        method: original_method,
                        url: original_url,
                        protocol: original_protocol,
                        status_code: Some(response.status().as_u16()),
                        request_headers: original_headers,
                        response_headers: redacted_headers(response.headers()),
                        request_bytes: original_bytes,
                        response_bytes: response.body().size_hint().exact(),
                        duration_ms: 0,
                        error: Some("request blocked or rejected by proxy rule".to_string()),
                        request_id,
                        blocked: true,
                        request_body: None,
                        response_body: None,
                    },
                );
                return response.into();
            }
        };
        let mut request_body = None;
        if self.capture_bodies.load(Ordering::Relaxed)
            && !has_no_body(request.body())
            && let Some(media_type) = capturable_media_type(request.headers())
        {
            let capture = BodyCapture::new(media_type);
            request_body = Some(capture.clone());
            request = request.map(|body| CapturingBody::wrap(body, capture, None));
        }
        if let Some(scope) = scope.as_ref() {
            if scope_uri_for_request(&request)
                .as_ref()
                .is_none_or(|uri| !scope_allows_uri(scope, uri))
            {
                return self
                    .blocked_request(
                        request_id,
                        &request,
                        format!(
                            "proxy mutation moved the request outside Project scope revision {}",
                            scope.revision
                        ),
                    )
                    .into();
            }
        }
        let pending = PendingRequest {
            request_id,
            method: request.method().to_string(),
            url: request.uri().to_string(),
            protocol: protocol(request.version()),
            request_headers: redacted_headers(request.headers()),
            request_bytes: request.body().size_hint().exact(),
            started: Instant::now(),
            rules: matched_rules,
            request_body,
        };
        if is_websocket_upgrade(request.headers()) {
            // Hudsucker would dial a WebSocket itself, past the upstream proxy.
            return self.open_websocket(request, pending).await.into();
        }
        match self.pending.get_mut() {
            Ok(map) => {
                map.insert(request_id, pending);
                if map.len() > 4_096 {
                    if let Some(oldest) = map.keys().min().copied() {
                        map.remove(&oldest);
                    }
                }
            }
            Err(_) => self.events.record_failure(
                "desktop.browser.proxy_request_state_failed",
                "The browser capture proxy could not retain request state.",
                "request-capture",
            ),
        }
        request.into()
    }

    async fn handle_response(
        &mut self,
        _context: &HttpContext,
        response: Response<Body>,
    ) -> Response<Body> {
        let pending = match self.pending.get_mut() {
            Ok(map) => map.keys().min().copied().and_then(|id| map.remove(&id)),
            Err(_) => {
                self.events.record_failure(
                    "desktop.browser.proxy_response_state_failed",
                    "The browser capture proxy could not recover request state for a response.",
                    "response-capture",
                );
                None
            }
        };
        match pending {
            Some(request) => self.deliver_response(request, response).await,
            None => response,
        }
    }

    async fn handle_error(
        &mut self,
        _context: &HttpContext,
        _error: hudsucker::hyper_util::client::legacy::Error,
    ) -> Response<Body> {
        let pending = self
            .pending
            .get_mut()
            .ok()
            .and_then(|map| map.keys().min().copied().and_then(|id| map.remove(&id)));
        self.deliver_failure(pending)
    }
}

#[allow(clippy::result_large_err)]
fn mutate_response(
    response: Response<Body>,
    method: &str,
    rules: &[NativeProxyRule],
) -> Result<Response<Body>, Response<Body>> {
    let mut response = response;
    if !may_have_body(method, response.status()) {
        return Ok(response);
    }
    for rule in rules {
        if rule.action.get("type").and_then(serde_json::Value::as_str) != Some("replace_body") {
            continue;
        }
        let replacement = match replacement_value(&rule.action) {
            Ok(value) => value,
            Err(_) => {
                return Err(local_response(
                    hudsucker::hyper::StatusCode::BAD_GATEWAY,
                    "Nebula rejected an invalid response body replacement rule.",
                ));
            }
        };
        let (mut parts, _) = response.into_parts();
        describe_replaced_body(&mut parts.headers, replacement.len());
        response = Response::from_parts(parts, Body::from(replacement));
    }
    Ok(response)
}

fn ca_directory(app: &AppHandle, project_key: &str) -> Result<PathBuf, String> {
    Ok(app
        .path()
        .app_data_dir()
        .map_err(|error| format!("cannot locate browser CA storage: {error}"))?
        .join("browser-ca")
        .join(project_key))
}

fn atomic_write(path: &Path, value: &str, private: bool) -> Result<(), String> {
    let suffix = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos();
    let temporary = path.with_file_name(format!(
        "{}.tmp-{}-{}",
        path.file_name()
            .and_then(|value| value.to_str())
            .unwrap_or("nebula-ca"),
        std::process::id(),
        suffix
    ));
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&temporary)
        .map_err(|error| format!("cannot create atomic browser CA file: {error}"))?;
    if let Err(error) = file
        .write_all(value.as_bytes())
        .and_then(|_| file.sync_all())
    {
        let _ = fs::remove_file(&temporary); // diagnostic-expected: the primary write error is returned below
        return Err(format!("cannot write browser CA file: {error}"));
    }
    if private {
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(&temporary, fs::Permissions::from_mode(0o600))
                .map_err(|error| format!("cannot protect browser CA key: {error}"))?;
        }
    }
    fs::rename(&temporary, path)
        .map_err(|error| format!("cannot publish browser CA file: {error}"))?;
    Ok(())
}

fn write_private(path: &Path, value: &str) -> Result<(), String> {
    atomic_write(path, value, true)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(path, fs::Permissions::from_mode(0o600))
            .map_err(|error| format!("cannot protect browser CA key: {error}"))?;
    }
    Ok(())
}

fn ca_fingerprint(certificate: &str) -> String {
    let encoded = certificate
        .lines()
        .filter(|line| !line.starts_with("---"))
        .collect::<String>();
    let bytes = base64::engine::general_purpose::STANDARD
        .decode(encoded)
        .unwrap_or_else(|_| certificate.as_bytes().to_vec());
    format!("{:x}", Sha256::digest(bytes))
}

fn ca_lock_path(directory: &Path) -> PathBuf {
    directory.join("nebula-browser-ca.lock")
}

fn with_ca_lock<T>(
    directory: &Path,
    operation: impl FnOnce() -> Result<T, String>,
) -> Result<T, String> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};

        let lock_path = ca_lock_path(directory);
        let lock = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .custom_flags(libc::O_CLOEXEC | libc::O_NOFOLLOW)
            .open(&lock_path)
            .map_err(|error| format!("cannot open browser CA lock: {error}"))?;
        fs::set_permissions(&lock_path, fs::Permissions::from_mode(0o600))
            .map_err(|error| format!("cannot protect browser CA lock: {error}"))?;
        if unsafe { libc::flock(lock.as_raw_fd(), libc::LOCK_EX) } != 0 {
            return Err(format!(
                "cannot acquire browser CA lock: {}",
                std::io::Error::last_os_error()
            ));
        }
        let result = operation();
        let unlock_result = unsafe { libc::flock(lock.as_raw_fd(), libc::LOCK_UN) };
        if unlock_result != 0 && result.is_ok() {
            return Err(format!(
                "cannot release browser CA lock: {}",
                std::io::Error::last_os_error()
            ));
        }
        result
    }

    #[cfg(not(unix))]
    {
        let lock_path = ca_lock_path(directory);
        let mut lock = None;
        for _ in 0..200 {
            match OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(&lock_path)
            {
                Ok(file) => {
                    lock = Some(file);
                    break;
                }
                Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => {
                    if fs::metadata(&lock_path)
                        .and_then(|metadata| metadata.modified())
                        .ok()
                        .and_then(|modified| modified.elapsed().ok())
                        .is_some_and(|age| age > Duration::from_secs(30))
                    {
                        // A crashed creator must not permanently prevent a later
                        // desktop startup from recovering the Project CA.
                        let _ = fs::remove_file(&lock_path); // diagnostic-expected: a raced stale lock is retried
                    }
                    thread::sleep(Duration::from_millis(10));
                }
                Err(error) => return Err(format!("cannot lock browser CA storage: {error}")),
            }
        }
        if lock.is_none() {
            return Err("timed out waiting for browser CA storage lock".to_string());
        }
        let result = operation();
        drop(lock);
        let _ = fs::remove_file(lock_path); // diagnostic-expected: dropping the lock is authoritative
        result
    }
}

#[cfg(unix)]
fn private_key_is_protected(path: &Path) -> bool {
    use std::os::unix::fs::PermissionsExt;

    fs::metadata(path)
        .map(|metadata| metadata.permissions().mode() & 0o077 == 0)
        .unwrap_or(false)
}

#[cfg(not(unix))]
fn private_key_is_protected(_path: &Path) -> bool {
    // The platform key store/ACL is not represented by Unix mode bits.  The
    // file is still created with the platform's private default permissions.
    true
}

fn valid_ca_pair(certificate: &str, key: &str) -> bool {
    let Ok(key) = KeyPair::from_pem(key) else {
        return false;
    };
    Issuer::from_ca_cert_pem(certificate, key).is_ok()
}

fn valid_ca_metadata(path: &Path, certificate: &str) -> bool {
    let Ok(value) = fs::read_to_string(path) else {
        return false;
    };
    let Ok(metadata) = serde_json::from_str::<CaMetadata>(&value) else {
        return false;
    };
    let Ok(expires_at) = time::OffsetDateTime::parse(
        &metadata.expires_at,
        &time::format_description::well_known::Rfc3339,
    ) else {
        return false;
    };
    let Ok(generated_at) = time::OffsetDateTime::parse(
        &metadata.generated_at,
        &time::format_description::well_known::Rfc3339,
    ) else {
        return false;
    };
    metadata.fingerprint == ca_fingerprint(certificate)
        && generated_at <= time::OffsetDateTime::now_utc()
        && expires_at > time::OffsetDateTime::now_utc()
}

fn ensure_ca(app: &AppHandle, project_key: &str) -> Result<(String, String, PathBuf), String> {
    let directory = ca_directory(app, project_key)?;
    fs::create_dir_all(&directory)
        .map_err(|error| format!("cannot prepare browser CA storage: {error}"))?;
    with_ca_lock(&directory, || {
        let certificate_path = directory.join(CA_CERTIFICATE);
        let key_path = directory.join(CA_PRIVATE_KEY);
        let metadata_path = directory.join(CA_METADATA);
        let existing = fs::read_to_string(&certificate_path).ok(); // diagnostic-expected: absence triggers atomic CA creation
        let existing_key = fs::read_to_string(&key_path).ok(); // diagnostic-expected: absence triggers atomic CA creation
        if !matches!((&existing, &existing_key), (Some(certificate), Some(key)) if valid_ca_pair(certificate, key) && valid_ca_metadata(&metadata_path, certificate) && private_key_is_protected(&key_path))
        {
            let mut parameters = CertificateParams::new(Vec::<String>::new())
                .map_err(|error| format!("cannot create browser CA parameters: {error}"))?;
            parameters.is_ca = IsCa::Ca(BasicConstraints::Unconstrained);
            parameters
                .distinguished_name
                .push(DnType::CommonName, "Nebula Project Browser CA");
            parameters.key_usages = vec![
                KeyUsagePurpose::DigitalSignature,
                KeyUsagePurpose::KeyCertSign,
                KeyUsagePurpose::CrlSign,
            ];
            let now = time::OffsetDateTime::now_utc();
            parameters.not_before = now - time::Duration::minutes(5);
            parameters.not_after = now + time::Duration::days(365);
            let key = KeyPair::generate()
                .map_err(|error| format!("cannot generate browser CA key: {error}"))?;
            let certificate = parameters
                .self_signed(&key)
                .map_err(|error| format!("cannot sign browser CA certificate: {error}"))?;
            let certificate_pem = certificate.pem();
            let fingerprint = ca_fingerprint(&certificate_pem);
            let metadata = CaMetadata {
                generated_at: now
                    .format(&time::format_description::well_known::Rfc3339)
                    .map_err(|error| format!("cannot format browser CA creation time: {error}"))?,
                expires_at: parameters
                    .not_after
                    .format(&time::format_description::well_known::Rfc3339)
                    .map_err(|error| format!("cannot format browser CA expiry: {error}"))?,
                fingerprint,
            };
            atomic_write(&certificate_path, &certificate_pem, false)?;
            write_private(&key_path, &key.serialize_pem())?;
            atomic_write(
                &metadata_path,
                &serde_json::to_string_pretty(&metadata)
                    .map_err(|error| format!("cannot encode browser CA metadata: {error}"))?,
                false,
            )?;
        }
        let certificate = fs::read_to_string(&certificate_path)
            .map_err(|error| format!("cannot read browser CA certificate: {error}"))?;
        let key = fs::read_to_string(&key_path)
            .map_err(|error| format!("cannot read browser CA key: {error}"))?;
        if !valid_ca_pair(&certificate, &key) {
            return Err("the Project browser CA certificate and key do not match".to_string());
        }
        Ok((certificate, key, certificate_path))
    })
}

// Keep the security-relevant proxy inputs explicit at the native construction boundary.
#[allow(clippy::too_many_arguments)]
pub(crate) fn start(
    app: &AppHandle,
    project_key: &str,
    project_id: &str,
    session_id: &str,
    tab_id: &str,
    upstream: Option<NativeUpstreamProxyConfig>,
    capture_bodies: bool,
    interception_enabled: bool,
) -> Result<BrowserProxyHandle, String> {
    let (certificate, key, _) = ensure_ca(app, project_key)?;
    let key =
        KeyPair::from_pem(&key).map_err(|error| format!("cannot parse browser CA key: {error}"))?;
    let issuer = Issuer::from_ca_cert_pem(&certificate, key)
        .map_err(|error| format!("cannot parse browser CA certificate: {error}"))?;
    let authority = RcgenAuthority::new(issuer, 1_000, aws_lc_rs::default_provider());
    let listener = tauri::async_runtime::block_on(TcpListener::bind(("127.0.0.1", 0)))
        .map_err(|error| format!("cannot bind the local browser proxy: {error}"))?;
    let events: Arc<dyn ProxyEvents> = Arc::new(app.clone());
    let (handle, run) = prepare(
        events.clone(),
        authority,
        listener,
        ProxyOwner {
            project_id: project_id.to_string(),
            session_id: session_id.to_string(),
            tab_id: tab_id.to_string(),
        },
        upstream,
        capture_bodies,
        interception_enabled,
    )?;
    let running = handle.running.clone();
    tauri::async_runtime::spawn(async move {
        let result = run.await;
        running.store(false, Ordering::Release);
        if result.is_err() {
            events.record_failure(
                "desktop.browser.proxy_runtime_failed",
                "The browser capture proxy stopped unexpectedly.",
                "proxy-runtime",
            );
        }
    });
    Ok(handle)
}

struct ProxyOwner {
    project_id: String,
    session_id: String,
    tab_id: String,
}

fn random_token() -> Result<String, String> {
    let mut bytes = [0_u8; 16];
    random_fill(&mut bytes)
        .map_err(|error| format!("cannot create a browser proxy identifier: {error}"))?;
    Ok(bytes.iter().map(|byte| format!("{byte:02x}")).collect())
}

/// Build the proxy on `listener`; it serves while the returned future runs.
fn prepare(
    events: Arc<dyn ProxyEvents>,
    authority: RcgenAuthority,
    listener: TcpListener,
    owner: ProxyOwner,
    upstream: Option<NativeUpstreamProxyConfig>,
    capture_bodies: bool,
    interception_enabled: bool,
) -> Result<
    (
        BrowserProxyHandle,
        impl Future<Output = Result<(), hudsucker::Error>> + Send + 'static,
    ),
    String,
> {
    let connector = DynamicConnector::new(upstream)?;
    let capture_bodies = Arc::new(std::sync::atomic::AtomicBool::new(capture_bodies));
    let interception_enabled = Arc::new(std::sync::atomic::AtomicBool::new(interception_enabled));
    let pending_intercepts = Arc::new(Mutex::new(HashMap::new()));
    let address = listener
        .local_addr()
        .map_err(|error| format!("cannot read the local browser proxy address: {error}"))?;
    let handler = CaptureHandler {
        events,
        project_id: owner.project_id,
        session_id: owner.session_id,
        tab_id: owner.tab_id,
        connector: connector.clone(),
        reentry: Arc::new(ConnectReentry {
            address,
            token: random_token()?,
        }),
        pending: Mutex::new(HashMap::new()),
        next_request_id: Arc::new(AtomicU64::new(1)),
        rules: Arc::new(Mutex::new(Vec::new())),
        scope: Arc::new(Mutex::new(None)),
        capture_bodies: capture_bodies.clone(),
        interception_enabled: interception_enabled.clone(),
        pending_intercepts: pending_intercepts.clone(),
    };
    let rules = handler.rules.clone();
    let scope = handler.scope.clone();
    #[cfg(test)]
    let reentry = handler.reentry.clone();
    let (shutdown_tx, shutdown_rx) = oneshot::channel();
    let running = Arc::new(std::sync::atomic::AtomicBool::new(true));
    let proxy = Proxy::builder()
        .with_listener(listener)
        .with_ca(SiteAuthority(authority))
        .with_http_connector(connector.clone())
        .with_http_handler(handler)
        .with_graceful_shutdown(async move {
            let _ = shutdown_rx.await; // diagnostic-expected: dropping the handle also ends the proxy
        })
        .build()
        .map_err(|error| format!("cannot configure the local browser proxy: {error}"))?;
    let handle = BrowserProxyHandle {
        url: tauri::Url::parse(&format!("http://{address}"))
            .map_err(|error| format!("cannot prepare browser proxy URL: {error}"))?,
        instance: random_token()?.into(),
        shutdown: Arc::new(Mutex::new(Some(shutdown_tx))),
        running,
        rules,
        scope,
        connector,
        capture_bodies,
        interception_enabled,
        pending_intercepts,
        #[cfg(test)]
        reentry,
    };
    Ok((handle, proxy.start()))
}

pub(crate) fn reveal_ca(app: &AppHandle, project_key: &str) -> Result<PathBuf, String> {
    let (_, _, path) = ensure_ca(app, project_key)?;
    app.opener()
        .reveal_item_in_dir(&path)
        .map_err(|error| format!("cannot reveal the browser CA certificate: {error}"))?;
    Ok(path)
}

pub(crate) fn ca_status(app: &AppHandle, project_key: &str) -> Result<BrowserCaStatus, String> {
    let (_, _, certificate_path) = ensure_ca(app, project_key)?;
    let metadata_path = certificate_path
        .parent()
        .ok_or_else(|| "browser CA storage has no parent directory".to_string())?
        .join(CA_METADATA);
    let certificate = fs::read_to_string(&certificate_path)
        .map_err(|error| format!("cannot read browser CA certificate: {error}"))?;
    let metadata = fs::read_to_string(metadata_path)
        .ok()
        .and_then(|value| serde_json::from_str::<CaMetadata>(&value).ok());
    Ok(BrowserCaStatus {
        certificate_path: certificate_path.to_string_lossy().to_string(),
        fingerprint: metadata
            .as_ref()
            .map(|value| value.fingerprint.clone())
            .unwrap_or_else(|| ca_fingerprint(&certificate)),
        generated_at: metadata.as_ref().map(|value| value.generated_at.clone()),
        expires_at: metadata.as_ref().map(|value| value.expires_at.clone()),
        state: "generated",
        trust_instructions: if cfg!(target_os = "macos") {
            "Open the certificate in Keychain Access, add it to the login keychain, and explicitly set trust for SSL before enabling capture.".to_string()
        } else if cfg!(target_os = "windows") {
            "Import the certificate into Current User → Trusted Root Certification Authorities, then explicitly confirm trust before enabling capture.".to_string()
        } else {
            "Import the certificate into the desktop/browser trusted CA store (for example, the system CA manager or Chromium Authorities), then explicitly confirm trust before enabling capture.".to_string()
        },
    })
}

pub(crate) fn rotate_ca(app: &AppHandle, project_key: &str) -> Result<BrowserCaStatus, String> {
    let directory = ca_directory(app, project_key)?;
    fs::create_dir_all(&directory)
        .map_err(|error| format!("cannot prepare browser CA storage: {error}"))?;
    with_ca_lock(&directory, || {
        for name in [CA_CERTIFICATE, CA_PRIVATE_KEY, CA_METADATA] {
            let path = directory.join(name);
            if path.exists() {
                fs::remove_file(path)
                    .map_err(|error| format!("cannot rotate browser CA material: {error}"))?;
            }
        }
        Ok(())
    })?;
    ca_status(app, project_key)
}

pub(crate) fn revoke_ca(app: &AppHandle, project_key: &str) -> Result<(), String> {
    let directory = ca_directory(app, project_key)?;
    if !directory.exists() {
        return Ok(());
    }
    with_ca_lock(&directory, || {
        for name in [CA_CERTIFICATE, CA_PRIVATE_KEY, CA_METADATA] {
            let path = directory.join(name);
            if path.exists() {
                fs::remove_file(path)
                    .map_err(|error| format!("cannot revoke browser CA material: {error}"))?;
            }
        }
        Ok(())
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use http_body_util::Full;
    use hudsucker::hyper::{HeaderMap, Version};
    use hudsucker::hyper_util::{client::legacy::Client, rt::TokioExecutor};

    async fn read_headers(stream: &mut TcpStream) -> Vec<u8> {
        let mut request = Vec::new();
        let mut byte = [0_u8; 1];
        while request.len() < 16_384 && !request.ends_with(b"\r\n\r\n") {
            stream.read_exact(&mut byte).await.expect("proxy request");
            request.push(byte[0]);
        }
        request
    }

    async fn target_server() -> (std::net::SocketAddr, tokio::task::JoinHandle<()>) {
        let listener = TcpListener::bind(("127.0.0.1", 0))
            .await
            .expect("target listener");
        let address = listener.local_addr().expect("target address");
        let task = tokio::spawn(async move {
            let (mut stream, _) = listener.accept().await.expect("target connection");
            let _ = read_headers(&mut stream).await; // diagnostic-expected: the test server only drains the bounded request preface
            stream
                .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
                .await
                .expect("target response");
        });
        (address, task)
    }

    async fn http_connect_proxy() -> (std::net::SocketAddr, tokio::task::JoinHandle<()>) {
        let listener = TcpListener::bind(("127.0.0.1", 0))
            .await
            .expect("HTTP proxy listener");
        let address = listener.local_addr().expect("HTTP proxy address");
        let task = tokio::spawn(async move {
            let (mut client, _) = listener.accept().await.expect("HTTP proxy connection");
            let request = read_headers(&mut client).await;
            let first_line = request
                .split(|byte| *byte == b'\n')
                .next()
                .and_then(|line| std::str::from_utf8(line).ok())
                .unwrap_or_default()
                .trim();
            let authority = first_line
                .strip_prefix("CONNECT ")
                .and_then(|value| value.strip_suffix(" HTTP/1.1"))
                .expect("CONNECT authority");
            let mut target = TcpStream::connect(authority)
                .await
                .expect("HTTP proxy target");
            client
                .write_all(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                .await
                .expect("HTTP proxy response");
            tokio::io::copy_bidirectional(&mut client, &mut target)
                .await
                .expect("HTTP proxy tunnel");
        });
        (address, task)
    }

    async fn socks5_proxy() -> (std::net::SocketAddr, tokio::task::JoinHandle<()>) {
        let listener = TcpListener::bind(("127.0.0.1", 0))
            .await
            .expect("SOCKS5 listener");
        let address = listener.local_addr().expect("SOCKS5 address");
        let task = tokio::spawn(async move {
            let (mut client, _) = listener.accept().await.expect("SOCKS5 connection");
            let mut greeting = [0_u8; 2];
            client
                .read_exact(&mut greeting)
                .await
                .expect("SOCKS5 greeting");
            let mut methods = vec![0_u8; usize::from(greeting[1])];
            client
                .read_exact(&mut methods)
                .await
                .expect("SOCKS5 methods");
            assert!(methods.contains(&0));
            client
                .write_all(&[5, 0])
                .await
                .expect("SOCKS5 method response");

            let mut header = [0_u8; 4];
            client
                .read_exact(&mut header)
                .await
                .expect("SOCKS5 request");
            assert_eq!(header, [5, 1, 0, 1]);
            let mut host = [0_u8; 4];
            client
                .read_exact(&mut host)
                .await
                .expect("SOCKS5 IPv4 host");
            let mut port = [0_u8; 2];
            client.read_exact(&mut port).await.expect("SOCKS5 port");
            let target_address = std::net::SocketAddr::from((host, u16::from_be_bytes(port)));
            let mut target = TcpStream::connect(target_address)
                .await
                .expect("SOCKS5 target");
            client
                .write_all(&[5, 0, 0, 1, 0, 0, 0, 0, 0, 0])
                .await
                .expect("SOCKS5 response");
            tokio::io::copy_bidirectional(&mut client, &mut target)
                .await
                .expect("SOCKS5 tunnel");
        });
        (address, task)
    }

    async fn request_through(
        proxy_url: String,
        target: std::net::SocketAddr,
    ) -> hudsucker::hyper::Response<hudsucker::hyper::body::Incoming> {
        let connector = DynamicConnector::new(Some(NativeUpstreamProxyConfig {
            url: proxy_url,
            credential: None,
        }))
        .expect("native upstream connector");
        let client: Client<DynamicConnector, Full<Bytes>> =
            Client::builder(TokioExecutor::new()).build(connector);
        client
            .request(
                Request::builder()
                    .uri(format!("http://{target}/"))
                    .body(Full::new(Bytes::new()))
                    .expect("request"),
            )
            .await
            .expect("proxied request")
    }

    #[test]
    fn browser_proxy_redacts_reusable_secrets_but_keeps_comparable_hashes() {
        let mut headers = HeaderMap::new();
        headers.insert("authorization", HeaderValue::from_static("Bearer secret"));
        headers.insert("set-cookie", HeaderValue::from_static("sid=secret"));
        headers.insert("content-type", HeaderValue::from_static("application/json"));
        let redacted = redacted_headers(&headers);
        assert!(redacted["authorization"].starts_with("<redacted:sha256:"));
        assert!(redacted["set-cookie"].starts_with("<redacted:sha256:"));
        assert_eq!(redacted["content-type"], "application/json");
        assert!(!format!("{redacted:?}").contains("Bearer secret"));
        assert!(!format!("{redacted:?}").contains("sid=secret"));
    }

    #[test]
    fn intercepted_request_edits_replace_visible_fields_without_clearing_identity_headers() {
        let mut request = Request::builder()
            .method("GET")
            .uri("https://example.test/original")
            .header("authorization", "Bearer native-secret")
            .header("accept", "application/json")
            .body(Body::empty())
            .expect("request");
        apply_intercept_edits(
            &mut request,
            NativeInterceptEdits {
                method: Some("POST".to_string()),
                url: Some("https://example.test/edited".to_string()),
                headers: vec![("accept".to_string(), "text/plain".to_string())],
            },
        )
        .expect("valid edits");
        assert_eq!(request.method(), "POST");
        assert_eq!(request.uri(), "https://example.test/edited");
        assert_eq!(request.headers()["accept"], "text/plain");
        assert_eq!(request.headers()["authorization"], "Bearer native-secret");
    }

    #[test]
    fn browser_proxy_reports_http2_without_flattening_it_to_http1() {
        assert_eq!(protocol(Version::HTTP_2), "h2");
        assert_eq!(protocol(Version::HTTP_11), "http/1.1");
    }

    #[test]
    fn stopped_proxy_rejects_configuration_instead_of_accepting_stale_state() {
        assert!(ensure_proxy_running(true).is_ok());
        assert_eq!(
            ensure_proxy_running(false).unwrap_err(),
            "The session capture proxy stopped unexpectedly; reopen the browser tab before enabling interception."
        );
    }

    #[tokio::test]
    async fn native_intercepts_are_single_use_and_deliver_the_operator_decision() {
        let pending = Arc::new(Mutex::new(HashMap::new()));
        let (sender, receiver) = oneshot::channel();
        pending
            .lock()
            .unwrap()
            .insert("transaction-1".to_string(), sender);

        resolve_pending_intercept(&pending, "transaction-1", NativeInterceptDecision::Drop)
            .expect("decision resolves");
        assert!(matches!(receiver.await, Ok(NativeInterceptDecision::Drop)));
        assert!(
            resolve_pending_intercept(
                &pending,
                "transaction-1",
                NativeInterceptDecision::Forward(NativeInterceptEdits::default()),
            )
            .is_err()
        );
    }

    #[tokio::test]
    async fn resuming_requests_forwards_every_pending_native_intercept() {
        let pending = Arc::new(Mutex::new(HashMap::new()));
        let mut receivers = Vec::new();
        for transaction_id in ["request-1", "response-1"] {
            let (sender, receiver) = oneshot::channel();
            pending
                .lock()
                .unwrap()
                .insert(transaction_id.to_string(), sender);
            receivers.push(receiver);
        }

        assert_eq!(
            forward_pending_intercepts(&pending).unwrap(),
            vec!["request-1".to_string(), "response-1".to_string()]
        );
        assert!(pending.lock().unwrap().is_empty());
        for receiver in receivers {
            assert!(matches!(
                receiver.await,
                Ok(NativeInterceptDecision::Forward(NativeInterceptEdits {
                    method: None,
                    url: None,
                    headers,
                })) if headers.is_empty()
            ));
        }
        assert!(forward_pending_intercepts(&pending).unwrap().is_empty());
    }

    #[test]
    fn native_scope_matches_domains_cidrs_paths_and_ports_fail_closed() {
        let scope = compile_scope(NativeProxyScopeInput {
            revision: 7,
            allowed_cidrs: vec!["192.0.2.0/24".to_string()],
            allowed_domains: vec!["*.example.test".to_string()],
            allowed_urls: vec!["https://specific.test/app".to_string()],
            allowed_ports: vec![443],
            allow_all_targets: false,
            bypass_permissions: false,
            not_before: None,
            not_after: None,
        })
        .expect("scope compiles");
        assert!(scope_allows_uri(
            &scope,
            &"https://api.example.test/v1".parse().unwrap()
        ));
        assert!(scope_allows_uri(
            &scope,
            &"https://192.0.2.42/login".parse().unwrap()
        ));
        assert!(scope_allows_uri(
            &scope,
            &"https://specific.test/app/health".parse().unwrap()
        ));
        assert!(!scope_allows_uri(
            &scope,
            &"https://example.test/v1".parse().unwrap()
        ));
        assert!(!scope_allows_uri(
            &scope,
            &"https://api.example.test:8443/v1".parse().unwrap()
        ));
    }

    #[test]
    fn native_url_scope_refuses_paths_that_leave_the_authorized_prefix() {
        for path in [
            "/app",
            "/app/",
            "/app/v1/./users",
            "/app/v1/../v2",
            "/app/v1.2/a%20b",
            "/app/a;v=1",
        ] {
            assert!(url_path_within(path, "/app"), "{path}");
        }
        for path in [
            "/admin",
            "/application",
            "/app/../admin",
            "/app/x/../../admin",
            "/app/%2e%2e/admin",
            "/app/.%2E/admin",
            "/app/..%2fadmin",
            "/app/..%5cadmin",
            "/app/..\\admin",
            "/app/%252e%252e/admin",
            "/app/..;/admin",
            "/app/..%3b/admin",
            "/app/..%00/admin",
            "/app/%c0%ae%c0%ae/admin",
            "/app/%u002e/admin",
            "/app//../admin",
        ] {
            assert!(!url_path_within(path, "/app"), "{path}");
        }
        assert!(url_path_within("/a/../b%2f", "/"));
        assert!(url_path_within("/p/a%2Fb/c", "/p/a%2Fb"));
    }

    #[test]
    fn native_scope_accepts_large_saved_allowlists_without_widening_bounded_requests() {
        let large_input = |allow_all_targets| NativeProxyScopeInput {
            revision: 8,
            allowed_cidrs: (0..513)
                .map(|index| format!("198.51.{}.{}/32", index / 256, index % 256))
                .collect(),
            allowed_domains: (0..513)
                .map(|index| format!("host{index}.example.test"))
                .collect(),
            allowed_urls: (0..513)
                .map(|index| format!("https://path{index}.example.test/reviewed"))
                .collect(),
            allowed_ports: (0..=10_000).rev().collect(),
            allow_all_targets,
            bypass_permissions: false,
            not_before: None,
            not_after: None,
        };

        let bounded = compile_scope(large_input(false)).expect("large bounded scope compiles");
        assert_eq!(bounded.allowed_cidrs.len(), 513);
        assert_eq!(bounded.allowed_domains.len(), 513);
        assert_eq!(bounded.allowed_urls.len(), 513);
        assert_eq!(bounded.allowed_ports.len(), 10_001);
        assert_eq!(bounded.allowed_ports[0], 0);
        assert_eq!(bounded.allowed_ports[10_000], 10_000);
        assert!(scope_allows_uri(
            &bounded,
            &"https://host512.example.test:10000/".parse().unwrap()
        ));
        assert!(!scope_allows_uri(
            &bounded,
            &"https://host512.example.test:10001/".parse().unwrap()
        ));

        let all = compile_scope(large_input(true)).expect("large all-target scope compiles");
        assert!(scope_allows_uri(
            &all,
            &"https://outside.example.test:10001/".parse().unwrap()
        ));
    }

    #[test]
    fn native_scope_all_destinations_and_bypass_override_their_policy_gates() {
        let all = compile_scope(NativeProxyScopeInput {
            revision: 1,
            allowed_cidrs: vec![],
            allowed_domains: vec![],
            allowed_urls: vec![],
            allowed_ports: vec![443],
            allow_all_targets: true,
            bypass_permissions: false,
            not_before: None,
            not_after: None,
        })
        .unwrap();
        assert!(scope_allows_uri(
            &all,
            &"https://example.test:8443/".parse().unwrap()
        ));

        let bypass = compile_scope(NativeProxyScopeInput {
            revision: 2,
            allowed_cidrs: vec![],
            allowed_domains: vec![],
            allowed_urls: vec![],
            allowed_ports: vec![443],
            allow_all_targets: false,
            bypass_permissions: true,
            not_before: None,
            not_after: Some("2020-01-01T00:00:00Z".to_string()),
        })
        .unwrap();
        assert!(scope_allows_uri(
            &bypass,
            &"https://example.test:8443/".parse().unwrap()
        ));
    }

    #[test]
    fn native_scope_allows_https_connect_for_a_path_only_entry() {
        let scope = compile_scope(NativeProxyScopeInput {
            revision: 1,
            allowed_cidrs: vec![],
            allowed_domains: vec![],
            allowed_urls: vec!["https://specific.test/app".to_string()],
            allowed_ports: vec![],
            allow_all_targets: false,
            bypass_permissions: false,
            not_before: None,
            not_after: None,
        })
        .unwrap();
        let connect_uri = "https://specific.test/".parse().unwrap();
        assert!(scope_allows_uri_for_request(&scope, &connect_uri, true));
        assert!(!scope_allows_uri(&scope, &connect_uri));
        assert!(scope_allows_uri(
            &scope,
            &"https://specific.test/app/page".parse().unwrap()
        ));
        assert!(!scope_allows_uri(
            &scope,
            &"https://specific.test/other".parse().unwrap()
        ));
    }

    #[test]
    fn native_scope_rejects_credential_bearing_urls() {
        assert!(compile_scope_url("https://user:pass@example.test/").is_err());
        assert!(
            compile_scope(NativeProxyScopeInput {
                revision: 1,
                allowed_cidrs: vec![],
                allowed_domains: vec!["*.example.test".to_string()],
                allowed_urls: vec![],
                allowed_ports: vec![],
                allow_all_targets: false,
                bypass_permissions: false,
                not_before: None,
                not_after: None,
            })
            .is_ok()
        );
    }

    #[test]
    fn upstream_connectors_require_safe_explicit_proxy_endpoints() {
        assert!(upstream_uri("http://proxy.example.test:8080/").is_ok());
        assert!(upstream_uri("socks5://proxy.example.test:1080").is_ok());
        assert!(upstream_uri("http://user:pass@proxy.example.test:8080").is_err());
        assert!(upstream_uri("http://proxy.example.test:8080/path").is_err());
        assert!(credential_pair(Some("operator:secret")).is_ok());
        assert!(credential_pair(Some("operator")).is_err());
    }

    #[test]
    fn proxy_connector_adds_http_default_port_for_connect_tunnels() {
        let uri = with_default_http_port("http://target.example.test/path".parse().unwrap());
        assert_eq!(uri.port_u16(), Some(80));
        assert_eq!(uri.path(), "/path");
        let secure = with_default_http_port("https://target.example.test/path".parse().unwrap());
        assert_eq!(secure.port_u16(), None);
        let ipv6 = with_default_http_port("http://[::1]/path".parse().unwrap());
        assert_eq!(ipv6.port_u16(), Some(80));
    }

    #[tokio::test]
    async fn http_connect_upstream_forwards_a_real_request() {
        let (target, target_task) = target_server().await;
        let (proxy, proxy_task) = http_connect_proxy().await;
        let response = request_through(format!("http://{proxy}"), target).await;
        assert_eq!(response.status(), hudsucker::hyper::StatusCode::OK);
        assert_eq!(
            response
                .into_body()
                .collect()
                .await
                .expect("body")
                .to_bytes(),
            "ok"
        );
        target_task.await.expect("target task");
        proxy_task.await.expect("proxy task");
    }

    #[tokio::test]
    async fn socks5_upstream_forwards_a_real_request_without_local_dns() {
        let (target, target_task) = target_server().await;
        let (proxy, proxy_task) = socks5_proxy().await;
        let response = request_through(format!("socks5://{proxy}"), target).await;
        assert_eq!(response.status(), hudsucker::hyper::StatusCode::OK);
        assert_eq!(
            response
                .into_body()
                .collect()
                .await
                .expect("body")
                .to_bytes(),
            "ok"
        );
        target_task.await.expect("target task");
        proxy_task.await.expect("proxy task");
    }
    #[derive(Default)]
    struct RecordedEvents(Mutex<Vec<(&'static str, serde_json::Value)>>);

    impl ProxyEvents for RecordedEvents {
        fn emit(&self, name: &'static str, payload: serde_json::Value) -> Result<(), String> {
            self.0.lock().unwrap().push((name, payload));
            Ok(())
        }

        fn record_failure(&self, event_code: &str, _message: &str, _stage: &str) {
            panic!("unexpected proxy failure {event_code}");
        }
    }

    impl RecordedEvents {
        fn named(&self, name: &str) -> Vec<serde_json::Value> {
            let events = self.0.lock().unwrap();
            events
                .iter()
                .filter(|(event, _)| *event == name)
                .map(|(_, payload)| payload.clone())
                .collect()
        }

        /// The only traffic event, once it was delivered.
        async fn exchange(&self) -> serde_json::Value {
            for _ in 0..200 {
                let mut events = self.named("nebula-browser-traffic");
                if !events.is_empty() {
                    assert_eq!(events.len(), 1, "{events:?}");
                    return events.remove(0);
                }
                sleep(Duration::from_millis(10)).await;
            }
            panic!("no traffic event");
        }
    }

    struct RunningProxy {
        handle: BrowserProxyHandle,
        address: std::net::SocketAddr,
        events: Arc<RecordedEvents>,
        ca: String,
    }

    fn upstream(url: String) -> Option<NativeUpstreamProxyConfig> {
        Some(NativeUpstreamProxyConfig {
            url,
            credential: None,
        })
    }

    fn json_map(value: serde_json::Value) -> serde_json::Map<String, serde_json::Value> {
        value.as_object().expect("object").clone()
    }

    fn scope_for(urls: &[&str], cidrs: &[&str]) -> NativeProxyScopeInput {
        NativeProxyScopeInput {
            revision: 1,
            allowed_cidrs: cidrs.iter().map(ToString::to_string).collect(),
            allowed_domains: vec![],
            allowed_urls: urls.iter().map(ToString::to_string).collect(),
            allowed_ports: vec![],
            allow_all_targets: false,
            bypass_permissions: false,
            not_before: None,
            not_after: None,
        }
    }

    impl RunningProxy {
        /// A proxy on a loopback port that may reach every loopback address.
        async fn start(route: Option<NativeUpstreamProxyConfig>, capture_bodies: bool) -> Self {
            let key = KeyPair::generate().expect("CA key");
            let mut parameters = CertificateParams::new(Vec::<String>::new()).expect("CA");
            parameters.is_ca = IsCa::Ca(BasicConstraints::Unconstrained);
            let ca = parameters.self_signed(&key).expect("CA certificate").pem();
            let issuer = Issuer::from_ca_cert_pem(&ca, key).expect("issuer");
            let listener = TcpListener::bind(("127.0.0.1", 0)).await.expect("proxy");
            let address = listener.local_addr().expect("proxy address");
            let events = Arc::new(RecordedEvents::default());
            let (handle, run) = prepare(
                events.clone(),
                RcgenAuthority::new(issuer, 10, aws_lc_rs::default_provider()),
                listener,
                ProxyOwner {
                    project_id: "project".into(),
                    session_id: "session".into(),
                    tab_id: "tab".into(),
                },
                route,
                capture_bodies,
                false,
            )
            .expect("capture proxy");
            handle
                .configure_scope(scope_for(&[], &["127.0.0.0/8"]))
                .expect("scope");
            tokio::spawn(run);
            Self {
                handle,
                address,
                events,
                ca,
            }
        }

        fn rule(&self, criteria: serde_json::Value, action: serde_json::Value) {
            self.handle
                .configure_rule(
                    "rule".into(),
                    json_map(criteria),
                    json_map(action),
                    1,
                    None,
                    true,
                )
                .expect("rule");
        }

        async fn send(&self, request: impl AsRef<[u8]>) -> TcpStream {
            let mut browser = TcpStream::connect(self.address).await.expect("browser");
            browser.write_all(request.as_ref()).await.expect("request");
            browser
        }

        /// Send one request on its own connection and read the whole answer.
        async fn fetch(&self, request: impl AsRef<[u8]>) -> (String, Vec<u8>) {
            let mut answer = Vec::new();
            let mut browser = self.send(request).await;
            within(browser.read_to_end(&mut answer))
                .await
                .expect("answer");
            let end = answer
                .windows(4)
                .position(|part| part == b"\r\n\r\n")
                .expect("head")
                + 4;
            let body = answer.split_off(end);
            (
                String::from_utf8(answer)
                    .expect("head")
                    .to_ascii_lowercase(),
                body,
            )
        }

        async fn connect(&self, target: impl std::fmt::Display) -> TcpStream {
            let mut browser = self
                .send(format!(
                    "CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n"
                ))
                .await;
            let answer = within(read_headers(&mut browser)).await;
            assert!(answer.starts_with(b"HTTP/1.1 200"));
            browser
        }

        async fn websocket(
            &self,
            target: std::net::SocketAddr,
        ) -> tungstenite::Result<(WebSocketStream<TcpStream>, Response<Option<Vec<u8>>>)> {
            use tungstenite::client::IntoClientRequest;
            let mut request = format!("ws://{target}/chat").into_client_request()?;
            let headers = request.headers_mut();
            headers.insert("sec-websocket-protocol", HeaderValue::from_static("a, b"));
            headers.insert(
                "sec-websocket-extensions",
                HeaderValue::from_static("permessage-deflate"),
            );
            let tunnel = self.connect(target).await;
            within(hudsucker::tokio_tungstenite::client_async_with_config(
                request,
                tunnel,
                Some(large_messages()),
            ))
            .await
        }
    }

    fn large_messages() -> WebSocketConfig {
        WebSocketConfig::default().max_frame_size(None)
    }

    async fn within<T>(work: impl Future<Output = T>) -> T {
        timeout(Duration::from_secs(10), work)
            .await
            .expect("in time")
    }

    /// Answer every request on every connection with `answer`, and keep what
    /// was received with the number of the connection it came on.
    async fn web_server(
        answer: impl Into<Vec<u8>>,
    ) -> (std::net::SocketAddr, Arc<Mutex<Vec<(usize, Vec<u8>)>>>) {
        let answer: Vec<u8> = answer.into();
        let listener = TcpListener::bind(("127.0.0.1", 0)).await.expect("server");
        let address = listener.local_addr().expect("server address");
        let requests = Arc::new(Mutex::new(Vec::new()));
        let seen = requests.clone();
        tokio::spawn(async move {
            for connection in 0.. {
                let (mut stream, _) = listener.accept().await.expect("connection");
                let (seen, answer) = (seen.clone(), answer.clone());
                tokio::spawn(async move {
                    loop {
                        let mut request = Vec::new();
                        while !request.ends_with(b"\r\n\r\n") {
                            match stream.read_u8().await {
                                Ok(byte) => request.push(byte),
                                Err(_) => return,
                            }
                        }
                        let head = String::from_utf8_lossy(&request).to_ascii_lowercase();
                        let length = head
                            .split_once("content-length: ")
                            .and_then(|(_, rest)| rest.split_once("\r\n"))
                            .map_or(0, |(value, _)| value.parse::<usize>().expect("length"));
                        let start = request.len();
                        request.resize(start + length, 0);
                        stream
                            .read_exact(&mut request[start..])
                            .await
                            .expect("body");
                        seen.lock().unwrap().push((connection, request));
                        if stream.write_all(&answer).await.is_err() {
                            return;
                        }
                    }
                });
            }
        });
        (address, requests)
    }

    /// An upstream proxy that notes the destination of every tunnel.
    async fn noting_proxy() -> (String, Arc<Mutex<Vec<String>>>) {
        let listener = TcpListener::bind(("127.0.0.1", 0)).await.expect("upstream");
        let url = format!("http://{}", listener.local_addr().expect("address"));
        let tunnels = Arc::new(Mutex::new(Vec::new()));
        let seen = tunnels.clone();
        tokio::spawn(async move {
            loop {
                let (mut client, _) = listener.accept().await.expect("tunnel");
                let seen = seen.clone();
                tokio::spawn(async move {
                    let head = read_headers(&mut client).await;
                    let head = String::from_utf8(head).expect("CONNECT");
                    let authority = head.split(' ').nth(1).expect("authority").to_string();
                    seen.lock().unwrap().push(authority.clone());
                    let mut target = TcpStream::connect(authority).await.expect("target");
                    client
                        .write_all(b"HTTP/1.1 200 OK\r\n\r\n")
                        .await
                        .expect("answer");
                    let _ = tokio::io::copy_bidirectional(&mut client, &mut target).await; // diagnostic-expected: tests cut tunnels
                });
            }
        });
        (url, tunnels)
    }

    /// Echo every message and keep the head of every handshake.
    #[allow(clippy::result_large_err)]
    async fn echo_server() -> (std::net::SocketAddr, Arc<Mutex<Vec<HeaderMap>>>) {
        let listener = TcpListener::bind(("127.0.0.1", 0)).await.expect("server");
        let address = listener.local_addr().expect("server address");
        let handshakes = Arc::new(Mutex::new(Vec::new()));
        let seen = handshakes.clone();
        tokio::spawn(async move {
            loop {
                let (stream, _) = listener.accept().await.expect("connection");
                let seen = seen.clone();
                tokio::spawn(async move {
                    let note = |request: &Request<()>, mut response: Response<()>| {
                        seen.lock().unwrap().push(request.headers().clone());
                        response
                            .headers_mut()
                            .insert("sec-websocket-protocol", HeaderValue::from_static("b"));
                        Ok(response)
                    };
                    let mut socket = hudsucker::tokio_tungstenite::accept_hdr_async_with_config(
                        stream,
                        note,
                        Some(large_messages()),
                    )
                    .await
                    .expect("handshake");
                    while let Some(Ok(message)) = socket.next().await {
                        if message.is_text() || message.is_binary() {
                            socket.send(message).await.expect("echo");
                        }
                    }
                });
            }
        });
        (address, handshakes)
    }

    #[tokio::test]
    async fn websocket_uses_the_upstream_proxy_and_keeps_the_browser_handshake() {
        let (target, handshakes) = echo_server().await;
        let (route, tunnels) = noting_proxy().await;
        let proxy = RunningProxy::start(upstream(route), false).await;
        // The tunnel is allowed by host and port; the handshake by its path.
        proxy
            .handle
            .configure_scope(scope_for(&[&format!("http://{target}/chat")], &[]))
            .expect("scope");
        let (mut socket, answer) = proxy.websocket(target).await.expect("WebSocket");
        assert_eq!(answer.headers()["sec-websocket-protocol"], "b");
        assert_eq!(*tunnels.lock().unwrap(), [target.to_string()]);
        {
            let handshakes = handshakes.lock().unwrap();
            assert_eq!(handshakes[0]["host"], target.to_string());
            assert_eq!(handshakes[0]["sec-websocket-protocol"], "a, b");
            assert!(!handshakes[0].contains_key("sec-websocket-extensions"));
        }
        for message in [
            Message::text("hello"),
            // Larger than any body the proxy keeps or replaces.
            Message::binary(vec![7_u8; 2 << 20]),
        ] {
            socket.send(message.clone()).await.expect("message");
            assert_eq!(within(socket.next()).await.unwrap().unwrap(), message);
        }
        let frames = proxy.events.named("nebula-browser-websocket-frame");
        assert_eq!(frames.len(), 4);
        assert_eq!(frames[0]["url"], format!("ws://{target}/chat"));
        assert_eq!(frames[0]["direction"], "client");
        assert_eq!(frames[3]["payloadBytes"], 2 << 20);
        socket.close(None).await.expect("close");
        while let Some(message) = within(socket.next()).await {
            assert!(message.expect("clean close").is_close());
        }
        assert!(proxy.events.named("nebula-browser-traffic").is_empty());
    }

    #[tokio::test]
    async fn websocket_refusals_and_failed_dials_reach_the_browser_and_the_log() {
        let (target, _) =
            web_server("HTTP/1.1 401 Unauthorized\r\nContent-Length: 6\r\n\r\nsignin").await;
        let proxy = RunningProxy::start(None, false).await;
        let Err(tungstenite::Error::Http(answer)) = proxy.websocket(target).await else {
            panic!("the server refused this WebSocket");
        };
        assert_eq!(answer.status(), 401);
        assert_eq!(answer.body().as_deref(), Some(&b"signin"[..]));
        let exchange = proxy.events.exchange().await;
        assert_eq!(exchange["statusCode"], 401);
        assert_eq!(exchange["url"], format!("http://{target}/chat"));

        let closed = TcpListener::bind(("127.0.0.1", 0)).await.expect("port");
        let nobody = closed.local_addr().expect("address");
        drop(closed);
        let proxy = RunningProxy::start(None, false).await;
        let Err(tungstenite::Error::Http(answer)) = proxy.websocket(nobody).await else {
            panic!("nobody listens there");
        };
        assert_eq!(answer.status(), 502);
        let exchange = proxy.events.exchange().await;
        assert_eq!(exchange["error"], "upstream request failed");
    }

    #[tokio::test]
    async fn websocket_rules_change_data_but_not_pings_and_scope_loss_closes_the_socket() {
        let (target, _) = echo_server().await;
        let proxy = RunningProxy::start(None, false).await;
        proxy.rule(
            serde_json::json!({"protocol": "http", "url_prefix": format!("http://{target}/")}),
            serde_json::json!({"type": "ws_drop"}),
        );
        let (mut socket, _) = proxy.websocket(target).await.expect("WebSocket");
        socket.send(Message::text("dropped")).await.expect("text");
        socket
            .send(Message::Ping("still here".into()))
            .await
            .expect("ping");
        assert_eq!(
            within(socket.next()).await.unwrap().unwrap(),
            Message::Pong("still here".into())
        );
        proxy.handle.clear_scope().expect("scope");
        socket.send(Message::text("outside")).await.expect("text");
        let closed = loop {
            match within(socket.next()).await.unwrap().unwrap() {
                Message::Close(frame) => break frame.expect("reason"),
                other => assert!(other.is_pong(), "{other:?}"),
            }
        };
        assert_eq!(closed.code, CloseCode::Policy);
    }

    #[tokio::test]
    async fn tunnel_that_is_not_http_uses_the_upstream_and_needs_the_whole_host() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).await.expect("server");
        let target = listener.local_addr().expect("address");
        tokio::spawn(async move {
            loop {
                let (mut stream, _) = listener.accept().await.expect("connection");
                let mut hello = [0_u8; 6];
                stream.read_exact(&mut hello).await.expect("hello");
                stream.write_all(&hello).await.expect("echo");
            }
        });
        let (route, tunnels) = noting_proxy().await;
        let proxy = RunningProxy::start(upstream(route), false).await;
        let mut tunnel = proxy.connect(target).await;
        tunnel.write_all(b"\x00\x01stun").await.expect("bytes");
        let mut answer = Vec::new();
        within(tunnel.read_to_end(&mut answer)).await.expect("echo");
        assert_eq!(answer, b"\x00\x01stun");
        assert_eq!(*tunnels.lock().unwrap(), [target.to_string()]);

        proxy
            .handle
            .configure_scope(scope_for(&[&format!("http://{target}/app")], &[]))
            .expect("scope");
        let mut tunnel = proxy.connect(target).await;
        tunnel.write_all(b"\x00\x01stun").await.expect("bytes");
        let mut answer = Vec::new();
        let _ = within(tunnel.read_to_end(&mut answer)).await; // diagnostic-expected: a reset is as good as an end
        assert!(answer.is_empty());
        assert_eq!(tunnels.lock().unwrap().len(), 1);
        assert_eq!(proxy.events.exchange().await["blocked"], true);
    }

    /// A certificate authority for origin servers, trusted only by the tests,
    /// and a certificate it issued for localhost.
    pub(super) struct Origin {
        pub(super) ca: String,
        certificate: Vec<u8>,
        key: Vec<u8>,
    }

    pub(super) static ORIGIN: std::sync::LazyLock<Origin> = std::sync::LazyLock::new(|| {
        let key = KeyPair::generate().expect("CA key");
        let mut parameters = CertificateParams::new(Vec::<String>::new()).expect("CA");
        parameters.is_ca = IsCa::Ca(BasicConstraints::Unconstrained);
        let ca = parameters.self_signed(&key).expect("CA certificate").pem();
        let issuer = Issuer::from_ca_cert_pem(&ca, key).expect("issuer");
        let key = KeyPair::generate().expect("server key");
        let certificate = CertificateParams::new(vec!["localhost".to_string()])
            .expect("server")
            .signed_by(&key, &issuer)
            .expect("server certificate");
        Origin {
            ca,
            certificate: certificate.der().to_vec(),
            key: key.serialize_der(),
        }
    });

    /// TLS settings of a client that trusts only this certificate authority.
    pub(super) fn trusting(ca: &str) -> hudsucker::rustls::ClientConfig {
        let encoded: String = ca.lines().filter(|line| !line.starts_with("---")).collect();
        let certificate = base64::engine::general_purpose::STANDARD
            .decode(encoded)
            .expect("CA");
        let mut roots = hudsucker::rustls::RootCertStore::empty();
        roots.add(certificate.into()).expect("root");
        hudsucker::rustls::ClientConfig::builder_with_provider(Arc::new(
            aws_lc_rs::default_provider(),
        ))
        .with_safe_default_protocol_versions()
        .expect("TLS")
        .with_root_certificates(roots)
        .with_no_client_auth()
    }

    /// An HTTPS site on localhost that answers with the HTTP version it was asked in.
    async fn https_server(http2: bool) -> String {
        let mut tls = hudsucker::rustls::ServerConfig::builder_with_provider(Arc::new(
            aws_lc_rs::default_provider(),
        ))
        .with_safe_default_protocol_versions()
        .expect("TLS")
        .with_no_client_auth()
        .with_single_cert(
            vec![ORIGIN.certificate.clone().into()],
            ORIGIN.key.clone().try_into().expect("key"),
        )
        .expect("certificate");
        tls.alpn_protocols = vec![if http2 {
            b"h2".to_vec()
        } else {
            b"http/1.1".to_vec()
        }];
        let acceptor = tokio_rustls::TlsAcceptor::from(Arc::new(tls));
        let listener = TcpListener::bind(("127.0.0.1", 0)).await.expect("server");
        let name = format!(
            "localhost:{}",
            listener.local_addr().expect("address").port()
        );
        tokio::spawn(async move {
            loop {
                let (stream, _) = listener.accept().await.expect("connection");
                let acceptor = acceptor.clone();
                tokio::spawn(async move {
                    let stream = acceptor.accept(stream).await.expect("TLS");
                    let page = hudsucker::hyper::service::service_fn(
                        |request: Request<hudsucker::hyper::body::Incoming>| async move {
                            Ok::<_, std::convert::Infallible>(Response::new(Full::new(
                                Bytes::from(format!("page over {:?}", request.version())),
                            )))
                        },
                    );
                    let _ = hudsucker::hyper_util::server::conn::auto::Builder::new(
                        TokioExecutor::new(),
                    )
                    .serve_connection(TokioIo::new(stream), page)
                    .await; // diagnostic-expected: the proxy closes its connections at the end
                });
            }
        });
        name
    }

    impl RunningProxy {
        /// Load an https page the way a browser does that trusts the Project CA.
        async fn https_page(&self, url: String, http2: bool) -> (u16, String) {
            let builder = HttpsConnectorBuilder::new()
                .with_tls_config(trusting(&self.ca))
                .https_only()
                .enable_http1();
            let tunnel = Tunnel::new(
                self.handle.url.as_str().parse().expect("proxy URL"),
                HttpConnector::new(),
            );
            let connector = if http2 {
                builder.enable_http2().wrap_connector(tunnel)
            } else {
                builder.wrap_connector(tunnel)
            };
            let client: Client<_, Full<Bytes>> =
                Client::builder(TokioExecutor::new()).build(connector);
            let answer = within(client.get(url.parse().expect("URL")))
                .await
                .expect("an answer inside the intercepted tunnel");
            assert_eq!(answer.version() == Version::HTTP_2, http2);
            let status = answer.status().as_u16();
            let body = within(answer.into_body().collect()).await.expect("page");
            (
                status,
                String::from_utf8(body.to_bytes().to_vec()).expect("text"),
            )
        }

        fn allow(&self, url: &str) {
            self.handle
                .configure_scope(scope_for(&[url], &[]))
                .expect("scope");
        }
    }

    #[tokio::test]
    async fn https_pages_load_through_the_upstream_over_http1_and_http2() {
        for http2 in [false, true] {
            let site = https_server(http2).await;
            let (route, tunnels) = noting_proxy().await;
            let proxy = RunningProxy::start(upstream(route), false).await;
            proxy.allow(&format!("https://{site}/page"));
            let version = if http2 { "HTTP/2.0" } else { "HTTP/1.1" };
            assert_eq!(
                proxy
                    .https_page(format!("https://{site}/page"), http2)
                    .await,
                (200, format!("page over {version}"))
            );
            assert_eq!(*tunnels.lock().unwrap(), std::slice::from_ref(&site));
            let exchange = proxy.events.exchange().await;
            assert_eq!(exchange["url"], format!("https://{site}/page"));
            assert_eq!(exchange["protocol"], if http2 { "h2" } else { "http/1.1" });
            assert_eq!(exchange["statusCode"], 200);
        }
    }

    #[tokio::test]
    async fn an_unreachable_https_site_is_answered_inside_the_intercepted_tunnel() {
        let proxy = RunningProxy::start(None, false).await;
        let nobody = format!("localhost:{}", unused_port().await);
        proxy.allow(&format!("https://{nobody}/"));
        let (status, _) = proxy
            .https_page(format!("https://{nobody}/page"), false)
            .await;
        assert_eq!(status, 502);
        assert_eq!(
            proxy.events.exchange().await["url"],
            format!("https://{nobody}/page")
        );
    }

    async fn unused_port() -> u16 {
        let closed = TcpListener::bind(("127.0.0.1", 0)).await.expect("port");
        closed.local_addr().expect("address").port()
    }

    /// A target that counts who connects to it.
    async fn counting_server() -> (std::net::SocketAddr, Arc<AtomicU64>) {
        let listener = TcpListener::bind(("127.0.0.1", 0)).await.expect("server");
        let address = listener.local_addr().expect("address");
        let count = Arc::new(AtomicU64::new(0));
        let seen = count.clone();
        tokio::spawn(async move {
            while listener.accept().await.is_ok() {
                seen.fetch_add(1, Ordering::Relaxed);
            }
        });
        (address, count)
    }

    #[tokio::test]
    async fn an_intercepted_tunnel_is_never_dialled_directly_whatever_arrives_in_it() {
        let (target, direct) = counting_server().await;
        let nobody = format!("http://127.0.0.1:{}", unused_port().await);
        let proxy = RunningProxy::start(upstream(nobody), false).await;
        // What hudsucker may be left with when the hand-over is cut off.
        for preface in [&b""[..], b"\x16", b"G", b"GET", b"\x00\x01xy"] {
            let mut tunnel = proxy
                .send(format!(
                    "CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n{CONNECT_TOKEN_HEADER}: {}\r\n\r\n",
                    proxy.handle.reentry.token
                ))
                .await;
            within(read_headers(&mut tunnel)).await;
            tunnel.write_all(preface).await.expect("preface");
            tunnel.shutdown().await.expect("end");
            let mut rest = Vec::new();
            let _ = timeout(Duration::from_millis(200), tunnel.read_to_end(&mut rest)).await; // diagnostic-expected: only the dial matters
        }
        assert_eq!(direct.load(Ordering::Relaxed), 0);
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 4)]
    async fn stopping_while_a_tunnel_opens_never_dials_the_target_directly() {
        let (target, direct) = counting_server().await;
        for round in 0..400_u64 {
            let nobody = "http://127.0.0.1:1".to_string();
            let proxy = RunningProxy::start(upstream(nobody), false).await;
            let mut tunnel = proxy.connect(target).await;
            tunnel
                .write_all(b"\x16\x03\x01\x02")
                .await
                .expect("preface");
            let moment = Instant::now() + Duration::from_micros(round % 300);
            while Instant::now() < moment {
                std::hint::spin_loop();
            }
            proxy.handle.shutdown_now();
            drop(tunnel);
        }
        sleep(Duration::from_millis(300)).await;
        assert_eq!(direct.load(Ordering::Relaxed), 0);
    }

    #[tokio::test]
    async fn a_connect_without_a_port_is_refused() {
        let proxy = RunningProxy::start(None, false).await;
        let mut scope = scope_for(&[], &["127.0.0.0/8"]);
        scope.allowed_ports = vec![443];
        proxy.handle.configure_scope(scope).expect("scope");
        let mut browser = proxy
            .send("CONNECT 127.0.0.1 HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            .await;
        let answer = within(read_headers(&mut browser)).await;
        assert!(answer.starts_with(b"HTTP/1.1 400"));
    }

    #[tokio::test]
    async fn a_block_rule_for_a_host_also_blocks_its_other_tunnels() {
        let (target, direct) = counting_server().await;
        for (criteria, blocked) in [
            (
                serde_json::json!({"host": "127.0.0.1", "path": "/app"}),
                true,
            ),
            (
                serde_json::json!({"url_prefix": format!("https://{target}/app")}),
                true,
            ),
            (serde_json::json!({}), true),
            (serde_json::json!({"host": "other.test"}), false),
            (
                serde_json::json!({"url_prefix": "https://127.0.0.1:1/"}),
                false,
            ),
        ] {
            let proxy = RunningProxy::start(None, false).await;
            proxy.rule(criteria.clone(), serde_json::json!({"type": "block"}));
            let before = direct.load(Ordering::Relaxed);
            let mut tunnel = proxy.connect(target).await;
            tunnel.write_all(b"\x00\x01stun").await.expect("bytes");
            if blocked {
                let exchange = proxy.events.exchange().await;
                assert_eq!(exchange["blocked"], true, "{criteria}");
                assert_eq!(exchange["method"], "CONNECT", "{criteria}");
            } else {
                let mut rest = Vec::new();
                let _ = within(tunnel.read_to_end(&mut rest)).await; // diagnostic-expected: the target hangs up at once
            }
            assert_eq!(
                direct.load(Ordering::Relaxed) - before,
                u64::from(!blocked),
                "{criteria}"
            );
        }
    }

    #[tokio::test]
    async fn socks5_names_an_ipv6_target_by_address_and_signs_in() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).await.expect("SOCKS5");
        let address = listener.local_addr().expect("address");
        let mut connector = DynamicConnector::new(Some(NativeUpstreamProxyConfig {
            url: format!("socks5://{address}"),
            credential: Some("me:pass".to_string()),
        }))
        .expect("connector");
        let dial = tokio::spawn(connector.call("http://[2001:db8::7]:8080/".parse().unwrap()));
        let (mut stream, _) = listener.accept().await.expect("connection");
        let mut hello = [0_u8; 3];
        stream.read_exact(&mut hello).await.expect("greeting");
        assert_eq!(hello, [5, 1, 2]);
        stream.write_all(&[5, 2]).await.expect("method");
        let mut login = [0_u8; 9];
        stream.read_exact(&mut login).await.expect("login");
        assert_eq!(&login, b"\x01\x02me\x04pass");
        stream.write_all(&[1, 0]).await.expect("welcome");
        let mut request = [0_u8; 22];
        within(stream.read_exact(&mut request))
            .await
            .expect("request");
        let ip: std::net::Ipv6Addr = "2001:db8::7".parse().unwrap();
        assert_eq!(request[..4], [5, 1, 0, 4]);
        assert_eq!(request[4..20], ip.octets());
        assert_eq!(request[20..], 8080_u16.to_be_bytes());
        // A proxy may name its own side by any address type.
        stream
            .write_all(b"\x05\x00\x00\x03\x02me\x00\x01hi")
            .await
            .expect("answer");
        let mut transport = TokioIo::new(within(dial).await.unwrap().expect("tunnel"));
        let mut greeting = [0_u8; 2];
        within(transport.read_exact(&mut greeting))
            .await
            .expect("data");
        assert_eq!(&greeting, b"hi");
    }

    #[tokio::test]
    async fn a_ping_is_answered_once() {
        let (target, _) = echo_server().await;
        let proxy = RunningProxy::start(None, false).await;
        let (mut socket, _) = proxy.websocket(target).await.expect("WebSocket");
        let mut pongs = 0;
        socket
            .send(Message::Ping("alive".into()))
            .await
            .expect("ping");
        for text in ["one", "two", "three"] {
            socket.send(Message::text(text)).await.expect("text");
            loop {
                match within(socket.next()).await.unwrap().unwrap() {
                    Message::Pong(_) => pongs += 1,
                    message => break assert_eq!(message, Message::text(text)),
                }
            }
        }
        assert_eq!(pongs, 1);
    }

    #[tokio::test]
    async fn a_stopped_route_cannot_be_configured_again() {
        let connector = DynamicConnector::new(None).expect("connector");
        connector.stop();
        assert!(
            connector
                .configure(upstream("http://127.0.0.1:1".into()))
                .is_err()
        );
        let (target, direct) = counting_server().await;
        let dial = connector
            .clone()
            .call(format!("http://{target}/").parse().unwrap());
        assert!(dial.await.is_err());
        assert_eq!(direct.load(Ordering::Relaxed), 0);
    }

    #[test]
    fn a_trailing_dot_names_the_same_host_but_never_an_address() {
        let scope = compile_scope(scope_for(&["https://a.test./app"], &["10.0.0.0/8"])).unwrap();
        let allows = |uri: &str| scope_allows_uri(&scope, &uri.parse().unwrap());
        assert!(allows("https://a.test/app"));
        assert!(allows("https://a.test./app"));
        assert!(!allows("https://a.test../app"));
        assert!(!allows("https://b.a.test./app"));
        assert!(allows("https://10.0.0.1/"));
        // A resolver may treat this as a name and answer with any address.
        assert!(!allows("https://10.0.0.1./"));
        assert_eq!(normalized_host("A.test."), "a.test");
        assert_eq!(normalized_host("."), ".");
    }

    #[test]
    fn websocket_protocols_are_redacted_because_they_can_carry_tokens() {
        let mut headers = HeaderMap::new();
        headers.insert(
            "sec-websocket-protocol",
            HeaderValue::from_static("bearer, s3cret"),
        );
        assert!(redacted_headers(&headers)["sec-websocket-protocol"].starts_with("<redacted:"));
    }

    #[tokio::test]
    async fn changing_the_upstream_ends_connections_and_repeating_it_does_not() {
        let (page, requests) = web_server("HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok").await;
        let (chat, _) = echo_server().await;
        let (route, tunnels) = noting_proxy().await;
        let proxy = RunningProxy::start(None, false).await;
        let get =
            format!("GET http://{page}/ HTTP/1.1\r\nHost: {page}\r\nConnection: close\r\n\r\n");
        let (mut socket, _) = proxy.websocket(chat).await.expect("WebSocket");

        proxy.fetch(&get).await;
        proxy
            .handle
            .configure_upstream(None, true, false)
            .expect("same route");
        proxy.fetch(&get).await;
        let connections = |requests: &Mutex<Vec<(usize, Vec<u8>)>>| -> Vec<usize> {
            requests
                .lock()
                .unwrap()
                .iter()
                .map(|(connection, _)| *connection)
                .collect()
        };
        assert_eq!(connections(&requests), [0, 0]);
        socket.send(Message::text("open")).await.expect("text");
        assert_eq!(
            within(socket.next()).await.unwrap().unwrap(),
            Message::text("open")
        );

        proxy
            .handle
            .configure_upstream(upstream(route), true, false)
            .expect("new route");
        assert!(within(socket.next()).await.unwrap().unwrap().is_close());
        assert_eq!(proxy.fetch(&get).await.1, b"ok");
        assert_eq!(connections(&requests), [0, 0, 1]);
        assert_eq!(*tunnels.lock().unwrap(), [page.to_string()]);
    }

    #[tokio::test]
    async fn stopping_the_proxy_ends_its_websockets() {
        let (chat, _) = echo_server().await;
        let proxy = RunningProxy::start(None, false).await;
        let (mut socket, _) = proxy.websocket(chat).await.expect("WebSocket");
        proxy.handle.shutdown_now();
        let ended = within(socket.next()).await;
        assert!(!matches!(ended, Some(Ok(message)) if !message.is_close()));
    }

    #[tokio::test]
    async fn proxies_and_websockets_are_never_offered_http2() {
        for websocket in [false, true] {
            let listener = TcpListener::bind(("127.0.0.1", 0)).await.expect("server");
            let address = listener.local_addr().expect("address");
            let mut connector = if websocket {
                DynamicConnector::new(None).expect("connector").http1_only()
            } else {
                DynamicConnector::new(upstream(format!("https://{address}"))).expect("connector")
            };
            let dial = tokio::spawn(connector.call(format!("https://{address}/").parse().unwrap()));
            let (mut stream, _) = listener.accept().await.expect("connection");
            let mut hello = vec![0_u8; 16_384];
            let length = within(stream.read(&mut hello)).await.expect("ClientHello");
            assert!(hello.starts_with(b"\x16\x03"));
            assert!(!hello[..length].windows(3).any(|part| part == b"\x02h2"));
            dial.abort();
        }
    }

    #[tokio::test]
    async fn bodies_larger_than_the_capture_pass_whole_and_are_marked_truncated() {
        let body = "x".repeat(3 << 20);
        let (target, requests) = web_server(format!(
            "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: {}\r\n\r\n{body}",
            body.len()
        ))
        .await;
        let proxy = RunningProxy::start(None, true).await;
        let upload = "y".repeat(2 << 20);
        let (head, answer) = proxy
            .fetch(format!(
                "POST http://{target}/ HTTP/1.1\r\nHost: {target}\r\nConnection: close\r\nContent-Type: text/plain\r\nContent-Length: {}\r\n\r\n{upload}",
                upload.len()
            ))
            .await;
        assert!(head.starts_with("http/1.1 200"), "{head}");
        assert!(answer == body.as_bytes());
        assert!(requests.lock().unwrap()[0].1.ends_with(upload.as_bytes()));
        let exchange = proxy.events.exchange().await;
        assert_eq!(exchange["requestBytes"], upload.len());
        assert_eq!(exchange["responseBytes"], body.len());
        for name in ["requestBody", "responseBody"] {
            let captured = &exchange[name];
            assert_eq!(captured["truncated"], true, "{name}");
            assert_eq!(captured["bytes"], MAX_CAPTURE_BODY_BYTES, "{name}");
            assert_eq!(
                captured["base64"].as_str().unwrap().len(),
                MAX_CAPTURE_BODY_BYTES.div_ceil(3) * 4
            );
        }
    }

    #[tokio::test]
    async fn chunked_bodies_are_captured_whole_with_their_size() {
        let (target, _) = web_server(
            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n3\r\n{\"a\r\n4\r\n\":1}\r\n0\r\n\r\n",
        )
        .await;
        let proxy = RunningProxy::start(None, true).await;
        let (_, body) = proxy
            .fetch(format!(
                "GET http://{target}/ HTTP/1.1\r\nHost: {target}\r\nConnection: close\r\n\r\n"
            ))
            .await;
        assert!(body.windows(4).any(|part| part == b"\":1}"));
        let exchange = proxy.events.exchange().await;
        assert_eq!(exchange["responseBytes"], 7);
        assert_eq!(exchange["responseBody"]["truncated"], false);
        assert_eq!(exchange["responseBody"]["base64"], "eyJhIjoxfQ==");
    }

    #[tokio::test]
    async fn event_streams_arrive_and_are_reported_while_they_are_open() {
        let (target, _) =
            web_server("HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\ndata: first\n\n")
                .await;
        let proxy = RunningProxy::start(None, true).await;
        let mut browser = proxy
            .send(format!(
                "GET http://{target}/ HTTP/1.1\r\nHost: {target}\r\n\r\n"
            ))
            .await;
        let mut answer = Vec::new();
        while !answer.windows(11).any(|part| part == b"data: first") {
            assert!(within(browser.read_buf(&mut answer)).await.expect("event") > 0);
        }
        let exchange = proxy.events.exchange().await;
        assert_eq!(exchange["statusCode"], 200);
        assert_eq!(exchange["responseBody"], serde_json::Value::Null);
    }

    #[tokio::test]
    async fn body_replacement_handles_compressed_bodies_and_messages_without_one() {
        let rule = (
            serde_json::json!({"path": "/app/"}),
            serde_json::json!({"type": "replace_body", "body": "new"}),
        );
        let (target, requests) = web_server(
            "HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\nTransfer-Encoding: chunked\r\n\r\n4\r\n\x1f\x08\x01\x02\r\n0\r\n\r\n",
        )
        .await;
        let proxy = RunningProxy::start(None, false).await;
        proxy.rule(rule.0.clone(), rule.1.clone());
        let (head, body) = proxy
            .fetch(format!(
                "GET http://{target}/app/page HTTP/1.1\r\nHost: {target}\r\nConnection: close\r\n\r\n"
            ))
            .await;
        assert!(head.starts_with("http/1.1 200"), "{head}");
        assert!(!head.contains("encoding"), "{head}");
        assert_eq!(body, b"new");
        let (_, body) = proxy
            .fetch(format!(
                "POST http://{target}/app/page HTTP/1.1\r\nHost: {target}\r\nConnection: close\r\nContent-Encoding: gzip\r\nContent-Length: 4\r\n\r\nxxxx"
            ))
            .await;
        assert_eq!(body, b"new");
        {
            let requests = requests.lock().unwrap();
            let sent: Vec<_> = requests
                .iter()
                .map(|(_, request)| String::from_utf8_lossy(request).to_ascii_lowercase())
                .collect();
            assert!(!sent[0].contains("content-length"), "{}", sent[0]);
            assert!(sent[0].ends_with("\r\n\r\n"), "{}", sent[0]);
            assert!(sent[1].ends_with("\r\n\r\nnew"), "{}", sent[1]);
            assert!(!sent[1].contains("content-encoding"), "{}", sent[1]);
        }

        let (target, _) = web_server("HTTP/1.1 204 No Content\r\n\r\n").await;
        let proxy = RunningProxy::start(None, false).await;
        proxy.rule(rule.0, rule.1);
        let (head, body) = proxy
            .fetch(format!(
                "GET http://{target}/app/page HTTP/1.1\r\nHost: {target}\r\nConnection: close\r\n\r\n"
            ))
            .await;
        assert!(head.starts_with("http/1.1 204"), "{head}");
        assert!(!head.contains("content-length"), "{head}");
        assert!(body.is_empty());
    }

    #[test]
    fn rules_match_below_a_trailing_slash_and_websockets_by_their_origin() {
        let matches = |criteria: serde_json::Value, uri: &str| {
            let rule = NativeProxyRule {
                id: "rule".into(),
                match_criteria: json_map(criteria),
                action: serde_json::Map::new(),
                priority: 1,
                expires_at: None,
            };
            rule_matches(&rule, &uri.parse().unwrap(), "GET")
        };
        let path = |value: &str, uri: &str| matches(serde_json::json!({"path": value}), uri);
        assert!(path("/app/", "https://a.test/app/page"));
        assert!(path("/app/", "https://a.test/app/"));
        assert!(!path("/app/", "https://a.test/application"));
        assert!(path("/app", "https://a.test/app"));
        assert!(path("/app", "https://a.test/app/page"));
        assert!(path("/", "https://a.test/anything"));
        let protocol =
            |value: &str, uri: &str| matches(serde_json::json!({"protocol": value}), uri);
        assert!(protocol("https", "wss://a.test/"));
        assert!(protocol("wss", "wss://a.test/"));
        assert!(protocol("http", "ws://a.test/"));
        assert!(!protocol("http", "wss://a.test/"));
        assert!(!protocol("wss", "https://a.test/"));
        assert!(matches(
            serde_json::json!({"url_prefix": "https://a.test/chat", "host": "a.test"}),
            "wss://a.test/chat/1"
        ));
        assert!(matches(
            serde_json::json!({"host": "::1"}),
            "http://[::1]:80/"
        ));
    }

    #[test]
    fn scope_reads_ipv6_hosts_and_checks_a_connect_by_host_and_port_only() {
        let scope = compile_scope(scope_for(
            &["http://plain.test/app", "https://[2001:db8:1:0::1]/"],
            &["2001:db8:2::/48"],
        ))
        .expect("scope");
        let allows = |uri: &str| scope_allows_uri(&scope, &uri.parse().unwrap());
        assert!(allows("https://[2001:db8:2::7]/"));
        assert!(!allows("https://[2001:db8:3::7]/"));
        assert!(allows("https://[2001:db8:1::1]/"));
        let connect = |uri: &str| scope_allows_uri_for_request(&scope, &uri.parse().unwrap(), true);
        assert!(connect("https://plain.test:80/"));
        assert!(!connect("https://plain.test:443/"));
        assert!(allows("ws://plain.test/app/socket"));
        assert!(!allows("wss://plain.test:80/app/socket"));
        assert!(!allows("ws://plain.test/other"));
    }
}
