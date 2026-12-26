//! Desktop-local Core selection. Remote credentials never enter the config file.

use std::{
    fs,
    io::Write,
    path::{Path, PathBuf},
    sync::Mutex,
    time::Duration,
};

use base64::{Engine as _, engine::general_purpose::URL_SAFE_NO_PAD};
use serde::{Deserialize, Serialize};
use tauri::{AppHandle, Manager};

use crate::sidecar::{BackendSession, connect_local_backend};

const CONFIG_NAME: &str = "core-connection.json";
const TOKEN_SERVICE: &str = "io.berylliumsec.nebula.remote-core";
const TOKEN_ACCOUNT: &str = "bearer-token";

/// Commands run concurrently at launch; one at a time may create or change the settings.
static SETTINGS: Mutex<()> = Mutex::new(());

#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
struct StoredConnection {
    #[serde(default = "local_mode")]
    mode: String,
    endpoint: Option<String>,
    device_id: String,
}

fn local_mode() -> String {
    "local".into()
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct CoreConnectionStatus {
    pub(crate) mode: String,
    pub(crate) endpoint: Option<String>,
    pub(crate) token_available: bool,
    pub(crate) device_id: String,
}

fn config_path(app: &AppHandle) -> Result<PathBuf, String> {
    Ok(app
        .path()
        .app_data_dir()
        .map_err(|error| format!("cannot resolve application data: {error}"))?
        .join(CONFIG_NAME))
}

fn random_device_id() -> Result<String, String> {
    let mut bytes = [0_u8; 18];
    getrandom::fill(&mut bytes)
        .map_err(|error| format!("cannot create desktop identity: {error}"))?;
    Ok(format!("desktop-{}", URL_SAFE_NO_PAD.encode(bytes)))
}

fn new_connection(device_id: String) -> StoredConnection {
    StoredConnection {
        mode: local_mode(),
        endpoint: None,
        device_id,
    }
}

/// `None` means nothing has been saved yet.
fn read(path: &Path) -> Result<Option<StoredConnection>, String> {
    match fs::read(path) {
        Ok(raw) => serde_json::from_slice(&raw).map(Some).map_err(|_| {
            "The saved Core connection on this desktop cannot be read. Choose Use local Core or connect to a remote Core again; the unreadable file is kept."
                .to_string()
        }),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(None),
        Err(error) => Err(format!(
            "cannot read desktop Core connection settings: {error}"
        )),
    }
}

/// Reads the settings, saving a new desktop identity the first time so that
/// every later launch is still the same device.
fn load(path: &Path) -> Result<StoredConnection, String> {
    let _guard = SETTINGS.lock().unwrap_or_else(|error| error.into_inner());
    if let Some(stored) = read(path)? {
        return Ok(stored);
    }
    let stored = new_connection(random_device_id()?);
    save(path, &stored)?;
    Ok(stored)
}

/// Selects a Core. This is also the repair for settings that cannot be read:
/// that file is set aside and the desktop identity in it is kept when legible.
fn select(path: &Path, mode: &str, endpoint: Option<String>) -> Result<(), String> {
    let _guard = SETTINGS.lock().unwrap_or_else(|error| error.into_inner());
    let (mut stored, unreadable) = match read(path) {
        Ok(Some(stored)) => (stored, false),
        Ok(None) => (new_connection(random_device_id()?), false),
        Err(_) => {
            let device_id = legible_device_id(path).map_or_else(random_device_id, Ok)?;
            (new_connection(device_id), true)
        }
    };
    stored.mode = mode.to_string();
    stored.endpoint = endpoint;
    if unreadable {
        set_aside(path)?;
    }
    save(path, &stored)
}

fn legible_device_id(path: &Path) -> Option<String> {
    let value: serde_json::Value = serde_json::from_slice(&fs::read(path).ok()?).ok()?;
    let device_id = value.get("deviceId")?.as_str()?;
    (!device_id.is_empty()).then(|| device_id.to_string())
}

fn set_aside(path: &Path) -> Result<(), String> {
    let kept = (1_u32..)
        .map(|number| path.with_extension(format!("unreadable-{number}.json")))
        .find(|candidate| fs::symlink_metadata(candidate).is_err())
        .ok_or_else(|| "cannot name the unreadable desktop Core settings".to_string())?;
    fs::rename(path, kept)
        .map_err(|error| format!("cannot set aside unreadable desktop Core settings: {error}"))
}

pub(crate) fn configured_core_is_local(app: &AppHandle) -> Result<bool, String> {
    Ok(read(&config_path(app)?)?.is_none_or(|stored| stored.mode != "remote"))
}

fn save(path: &Path, value: &StoredConnection) -> Result<(), String> {
    let parent = path
        .parent()
        .ok_or_else(|| "desktop Core settings path is invalid".to_string())?;
    fs::create_dir_all(parent)
        .map_err(|error| format!("cannot create desktop Core settings directory: {error}"))?;
    let temporary = path.with_extension("json.tmp");
    let mut file = fs::File::create(&temporary)
        .map_err(|error| format!("cannot save desktop Core settings: {error}"))?;
    file.write_all(&serde_json::to_vec(value).map_err(|error| error.to_string())?)
        .map_err(|error| format!("cannot save desktop Core settings: {error}"))?;
    file.sync_all()
        .map_err(|error| format!("cannot save desktop Core settings: {error}"))?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(&temporary, fs::Permissions::from_mode(0o600))
            .map_err(|error| format!("cannot protect desktop Core settings: {error}"))?;
    }
    fs::rename(temporary, path)
        .map_err(|error| format!("cannot activate desktop Core settings: {error}"))
}

fn token_entry() -> Result<keyring::Entry, String> {
    keyring::Entry::new(TOKEN_SERVICE, TOKEN_ACCOUNT)
        .map_err(|_| "the operating-system credential vault is unavailable".to_string())
}

fn normalize_endpoint(value: &str, insecure_acknowledged: bool) -> Result<String, String> {
    let mut endpoint = value.trim().trim_end_matches('/').to_string();
    if endpoint.ends_with("/api/v1") {
        endpoint.truncate(endpoint.len() - "/api/v1".len());
    }
    if endpoint.is_empty()
        || endpoint.contains(char::is_whitespace)
        || endpoint.contains('@')
        || endpoint.contains('?')
        || endpoint.contains('#')
    {
        return Err(
            "Enter an HTTP(S) Core origin without credentials, query, or fragment.".to_string(),
        );
    }
    let secure = endpoint.starts_with("https://");
    let insecure = endpoint.starts_with("http://");
    let host = endpoint
        .strip_prefix("https://")
        .or_else(|| endpoint.strip_prefix("http://"))
        .unwrap_or("");
    if host.is_empty() || host.contains('/') || host.contains('\\') {
        return Err("Enter a valid Core origin.".to_string());
    }
    if insecure && !insecure_acknowledged {
        return Err(
            "HTTPS is required unless you explicitly acknowledge insecure bearer-token transport."
                .to_string(),
        );
    }
    if !secure && !insecure {
        return Err("Core endpoints must use HTTP or HTTPS.".to_string());
    }
    Ok(format!("{endpoint}/api/v1"))
}

async fn validate_remote_core(endpoint: &str, token: &str) -> Result<(), String> {
    let client = reqwest::Client::builder()
        .connect_timeout(Duration::from_secs(8))
        .timeout(Duration::from_secs(12))
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .map_err(|error| format!("cannot initialize the secure remote Core connection: {error}"))?;
    let response = client
        .get(format!("{endpoint}/health"))
        .header(reqwest::header::ACCEPT, "application/json")
        .bearer_auth(token)
        .send()
        .await
        .map_err(|error| {
            if error.is_timeout() {
                "the remote Core health check timed out; verify the LAN address and port"
                    .to_string()
            } else if endpoint.starts_with("https://") {
                "the remote Core could not be reached or its TLS certificate could not be validated"
                    .to_string()
            } else {
                "the remote Core could not be reached; verify the LAN address, port, and local firewall"
                    .to_string()
            }
        })?;
    remote_health_status_error(response.status().as_u16()).map_or(Ok(()), Err)
}

fn remote_health_status_error(status: u16) -> Option<String> {
    match status {
        200..=299 => None,
        401 | 403 => Some("the remote Core rejected the bearer token".to_string()),
        _ => Some(format!(
            "the remote Core health check returned HTTP {status}"
        )),
    }
}

/// A token that is already gone is cleared; any other vault failure is reported.
fn token_cleared(result: Result<(), keyring::Error>) -> Result<(), String> {
    match result {
        Ok(()) | Err(keyring::Error::NoEntry) => Ok(()),
        Err(error) => Err(format!("cannot clear remote Core credential: {error}")),
    }
}

#[tauri::command]
pub(crate) fn desktop_core_connection(app: AppHandle) -> Result<CoreConnectionStatus, String> {
    let stored = load(&config_path(&app)?)?;
    let token_available = stored.mode == "remote"
        && token_entry()
            .and_then(|entry| {
                entry
                    .get_password()
                    .map_err(|_| "credential unavailable".to_string())
            })
            .map(|value| !value.is_empty())
            .unwrap_or(false);
    Ok(CoreConnectionStatus {
        mode: stored.mode,
        endpoint: stored.endpoint,
        token_available,
        device_id: stored.device_id,
    })
}

#[tauri::command]
pub(crate) async fn configure_remote_backend(
    app: AppHandle,
    endpoint: String,
    token: String,
    acknowledge_insecure_transport: bool,
) -> Result<CoreConnectionStatus, String> {
    let endpoint = normalize_endpoint(&endpoint, acknowledge_insecure_transport)?;
    if token.trim().len() < 24 {
        return Err("Enter the remote Core bearer token.".to_string());
    }
    validate_remote_core(&endpoint, token.trim()).await?;
    token_entry()?.set_password(token.trim()).map_err(|_| {
        "cannot save the remote Core token in the operating-system credential vault".to_string()
    })?;
    select(&config_path(&app)?, "remote", Some(endpoint))?;
    desktop_core_connection(app)
}

#[tauri::command]
pub(crate) fn use_local_backend(app: AppHandle) -> Result<CoreConnectionStatus, String> {
    select(&config_path(&app)?, "local", None)?;
    desktop_core_connection(app)
}

#[tauri::command]
pub(crate) fn clear_remote_backend(app: AppHandle) -> Result<CoreConnectionStatus, String> {
    token_cleared(token_entry()?.delete_credential())?;
    use_local_backend(app)
}

#[tauri::command]
pub(crate) fn desktop_device_id(app: AppHandle) -> Result<String, String> {
    Ok(load(&config_path(&app)?)?.device_id)
}

#[tauri::command]
pub(crate) async fn resolve_backend_connection(app: AppHandle) -> Result<BackendSession, String> {
    tauri::async_runtime::spawn_blocking(move || resolve_connection(&app))
        .await
        .map_err(|error| error.to_string())?
}

/// Blocks on the credential vault or a starting Core.
fn resolve_connection(app: &AppHandle) -> Result<BackendSession, String> {
    let stored = read(&config_path(app)?)?;
    if let Some(stored) = stored.filter(|stored| stored.mode == "remote") {
        let endpoint = stored.endpoint.ok_or_else(|| {
            "remote Core endpoint is missing; choose Local Core or configure a remote endpoint"
                .to_string()
        })?;
        let token = token_entry()?
            .get_password()
            .map_err(|_| "remote Core token is unavailable; reconnect in Settings".to_string())?;
        if token.is_empty() {
            return Err("remote Core token is unavailable; reconnect in Settings".to_string());
        }
        return Ok(BackendSession {
            endpoint,
            token,
            protocol: "nebula-remote-core-v1",
            source: "remote",
        });
    }
    connect_local_backend(app)
}

#[cfg(test)]
mod tests {
    use std::{fs, path::PathBuf};

    use super::{
        CONFIG_NAME, load, normalize_endpoint, random_device_id, remote_health_status_error,
        select, token_cleared,
    };

    struct Settings(PathBuf);

    impl Settings {
        fn new() -> Self {
            let directory = std::env::temp_dir().join(random_device_id().unwrap());
            fs::create_dir_all(&directory).unwrap();
            Self(directory)
        }

        fn path(&self) -> PathBuf {
            self.0.join(CONFIG_NAME)
        }

        fn set_aside(&self) -> Vec<String> {
            let mut contents: Vec<String> = fs::read_dir(&self.0)
                .unwrap()
                .map(|entry| entry.unwrap().path())
                .filter(|path| path != &self.path())
                .map(|path| fs::read_to_string(path).unwrap())
                .collect();
            contents.sort();
            contents
        }
    }

    impl Drop for Settings {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn local_desktop_keeps_one_identity_across_launches() {
        let settings = Settings::new();
        let first = load(&settings.path()).unwrap();
        assert_eq!(first.mode, "local");
        assert_eq!(load(&settings.path()).unwrap().device_id, first.device_id);
        select(
            &settings.path(),
            "remote",
            Some("https://core.example".into()),
        )
        .unwrap();
        select(&settings.path(), "local", None).unwrap();
        assert_eq!(load(&settings.path()).unwrap().device_id, first.device_id);
        assert!(settings.set_aside().is_empty());
    }

    #[test]
    fn choosing_a_core_repairs_unreadable_settings_and_keeps_the_files() {
        let settings = Settings::new();
        fs::write(settings.path(), "{ torn").unwrap();
        assert!(load(&settings.path()).is_err());
        assert!(settings.set_aside().is_empty());
        select(&settings.path(), "local", None).unwrap();
        assert_eq!(load(&settings.path()).unwrap().mode, "local");

        let damaged = r#"{"mode":7,"deviceId":"desktop-kept"}"#;
        fs::write(settings.path(), damaged).unwrap();
        select(
            &settings.path(),
            "remote",
            Some("https://core.example".into()),
        )
        .unwrap();
        let repaired = load(&settings.path()).unwrap();
        assert_eq!(repaired.mode, "remote");
        assert_eq!(repaired.device_id, "desktop-kept");
        assert_eq!(settings.set_aside(), ["{ torn", damaged]);
    }

    #[test]
    fn a_missing_token_counts_as_cleared_but_a_locked_vault_does_not() {
        assert_eq!(token_cleared(Ok(())), Ok(()));
        assert_eq!(token_cleared(Err(keyring::Error::NoEntry)), Ok(()));
        assert!(token_cleared(Err(keyring::Error::NoStorageAccess("locked".into()))).is_err());
    }

    #[test]
    fn normalizes_remote_api_origin_without_userinfo() {
        assert_eq!(
            normalize_endpoint("https://core.example/api/v1/", false).unwrap(),
            "https://core.example/api/v1"
        );
        assert!(normalize_endpoint("https://token@core.example", false).is_err());
        assert!(normalize_endpoint("https://core.example/path", false).is_err());
    }

    #[test]
    fn http_requires_explicit_acknowledgement() {
        assert!(normalize_endpoint("http://192.0.2.10:8000", false).is_err());
        assert_eq!(
            normalize_endpoint("http://192.0.2.10:8000", true).unwrap(),
            "http://192.0.2.10:8000/api/v1"
        );
    }

    #[test]
    fn remote_health_errors_do_not_hide_token_rejection() {
        assert_eq!(remote_health_status_error(204), None);
        assert_eq!(
            remote_health_status_error(401).as_deref(),
            Some("the remote Core rejected the bearer token")
        );
        assert_eq!(
            remote_health_status_error(503).as_deref(),
            Some("the remote Core health check returned HTTP 503")
        );
    }
}
