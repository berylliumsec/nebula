import UIKit
import WebKit
import SafariServices
import UserNotifications

@main
final class AppDelegate: UIResponder, UIApplicationDelegate, UNUserNotificationCenterDelegate {
    func application(_ application: UIApplication, didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]? = nil) -> Bool {
        UNUserNotificationCenter.current().delegate = self
        ButlerPush.shared.start()
        return true
    }

    func application(_ application: UIApplication, configurationForConnecting session: UISceneSession, options: UIScene.ConnectionOptions) -> UISceneConfiguration {
        let configuration = UISceneConfiguration(name: "Nebula", sessionRole: session.role)
        configuration.delegateClass = SceneDelegate.self
        return configuration
    }

    func application(_ application: UIApplication, didRegisterForRemoteNotificationsWithDeviceToken deviceToken: Data) {
        ButlerPush.shared.registered(token: PushPolicy.hex(deviceToken))
    }

    func application(_ application: UIApplication, didFailToRegisterForRemoteNotificationsWithError error: Error) {
        ButlerPush.shared.registrationFailed()
    }

    /// Butler alerts show even while the app is open: they are the "needs you" signal.
    func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification, withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void) {
        completionHandler([.banner, .list, .sound, .badge])
    }

    /// A tapped alert opens its item in Butler mode.
    func userNotificationCenter(_ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse, withCompletionHandler completionHandler: @escaping () -> Void) {
        ButlerPush.shared.open(PushPolicy.butlerPath(response.notification.request.content.userInfo["nebula_path"]))
        completionHandler()
    }
}

/// Native half of Butler notifications: asks iOS for permission, gets the APNs
/// device token, and hands both to the page, which registers the phone with
/// Core. A tapped alert's Butler path is queued until the web view is ready.
final class ButlerPush {
    static let shared = ButlerPush()
    private(set) var token: String?
    private(set) var authorization = "notDetermined"
    let environment = PushPolicy.environment(provisioningProfile: Bundle.main.url(forResource: "embedded", withExtension: "mobileprovision").flatMap { try? Data(contentsOf: $0) })
    var onChange: (() -> Void)?
    var onOpen: ((String) -> Void)? { didSet { if let path = pendingPath, let onOpen { pendingPath = nil; onOpen(path) } } }
    private var pendingPath: String?

    var script: String {
        PushPolicy.pageScript(token: token, environment: environment, authorization: authorization, bundleId: Bundle.main.bundleIdentifier ?? "")
    }

    func start() {
        let center = UNUserNotificationCenter.current()
        center.requestAuthorization(options: [.alert, .sound, .badge]) { _, _ in self.refresh() }
    }

    /// Re-reads permission (the operator may change it in iOS Settings) and re-registers.
    func refresh() {
        UNUserNotificationCenter.current().getNotificationSettings { settings in
            DispatchQueue.main.async {
                switch settings.authorizationStatus {
                case .authorized: self.authorization = "authorized"
                case .provisional: self.authorization = "provisional"
                case .ephemeral: self.authorization = "ephemeral"
                case .denied: self.authorization = "denied"
                default: self.authorization = "notDetermined"
                }
                if ["authorized", "provisional", "ephemeral"].contains(self.authorization) {
                    UIApplication.shared.registerForRemoteNotifications()
                }
                self.onChange?()
            }
        }
    }

    func registered(token: String) {
        self.token = token
        onChange?()
    }

    func registrationFailed() {
        token = nil
        onChange?()
    }

    func open(_ path: String) {
        DispatchQueue.main.async {
            if let onOpen = self.onOpen { onOpen(path) } else { self.pendingPath = path }
        }
    }
}

final class SceneDelegate: UIResponder, UIWindowSceneDelegate {
    var window: UIWindow?
    private let browser = BrowserController()
    func scene(_ scene: UIScene, willConnectTo session: UISceneSession, options: UIScene.ConnectionOptions) {
        guard let windowScene = scene as? UIWindowScene else { return }
        let window = UIWindow(windowScene: windowScene)
        window.rootViewController = browser
        self.window = window
        window.makeKeyAndVisible()
        if let url = options.urlContexts.first?.url {
            DispatchQueue.main.async { self.browser.openLink(url) }
        }
    }
    func scene(_ scene: UIScene, openURLContexts contexts: Set<UIOpenURLContext>) {
        if let url = contexts.first?.url { browser.openLink(url) }
    }
    func sceneWillEnterForeground(_ scene: UIScene) {
        browser.resume()
        ButlerPush.shared.refresh()
    }
    /// Asks iOS for the usual short grace period, so a quick app switch keeps
    /// the page's Core stream open. iOS suspends the app when it runs out.
    func sceneDidEnterBackground(_ scene: UIScene) {
        browser.enteredBackground()
    }
}

/// Native colors for the few screens the shell draws itself (Nebula dark tokens).
enum Palette {
    static let canvas = UIColor(red: 0.047, green: 0.059, blue: 0.075, alpha: 1)
    static let surface = UIColor(red: 0.067, green: 0.082, blue: 0.102, alpha: 1)
    static let raised = UIColor(red: 0.102, green: 0.125, blue: 0.153, alpha: 1)
    static let text = UIColor(red: 0.875, green: 0.898, blue: 0.925, alpha: 1)
    static let muted = UIColor(red: 0.596, green: 0.635, blue: 0.678, alpha: 1)
    static let border = UIColor(red: 0.169, green: 0.2, blue: 0.239, alpha: 1)
    static let blue = UIColor(red: 0.416, green: 0.659, blue: 0.922, alpha: 1)
    static let orange = UIColor(red: 0.831, green: 0.604, blue: 0.357, alpha: 1)
    static let red = UIColor(red: 0.878, green: 0.431, blue: 0.447, alpha: 1)
    static let primary = UIColor(red: 0.282, green: 0.439, blue: 0.604, alpha: 1)
    static let primaryText = UIColor(red: 0.957, green: 0.973, blue: 0.988, alpha: 1)
}

/// The whole app: one edge-to-edge web view. Native UI appears only to connect,
/// to recover from a failed load, or when the page opens `nebula://settings`.
/// The page itself (Butler and Projects) ships inside the app and is served from
/// a loopback origin; only Core's API goes to the selected server.
final class BrowserController: UIViewController, WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate {
    private var webView: WKWebView!
    private var server: URL?
    private let progress = UIProgressView(progressViewStyle: .bar)
    private let offline = OfflineView()
    private var observations: [NSKeyValueObservation] = []
    private var statusStyle: UIStatusBarStyle = .lightContent
    private let defaults = UserDefaults.standard
    private let localUI = LocalUIServer()
    private var localReady = false
    private var connecting = false
    /// Counts connects; a callback of an older one is ignored.
    private var attempt = 0
    /// Whether iOS may have suspended the app since the listener was bound.
    private var wasInBackground = false
    /// The last server recorded as reached, and when.
    private var recorded: (server: URL, at: Date)?
    /// A tapped notification's Butler path, held while the first page load is pending.
    private var pendingButlerPath: String?
    /// A pairing link opened while the app is still connecting to its server.
    /// It holds a one-time secret, so it stays in memory only.
    private var pendingPairing: URL?
    /// Where each running download is written, in a folder of its own.
    private var downloads: [ObjectIdentifier: URL] = [:]

    /// Where the page is loaded from: the bundled UI, or the server itself when the
    /// bundle is missing or the loopback port could not be opened.
    private var pageOrigin: URL? { localReady ? LocalUIServer.origin : server }

    override var preferredStatusBarStyle: UIStatusBarStyle { statusStyle }

    /// Saved servers, most recent first. Seeds from the single address older builds stored.
    private var history: [String] {
        get { defaults.stringArray(forKey: "nebula.servers") ?? [defaults.string(forKey: "nebula.server")].compactMap { $0 } }
        set { defaults.set(newValue, forKey: "nebula.servers") }
    }

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = Palette.canvas
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .default()
        // Lets the page offer shell-only rows (App connection) without any script bridge.
        config.applicationNameForUserAgent = "Mobile/15E148 NebulaShell/1.0"
        // One-way: native tells the page this phone's push token; the page
        // registers it with Core. Pages get no message handler into native code.
        config.userContentController.addUserScript(pushScript())
        webView = WKWebView(frame: .zero, configuration: config)
        webView.navigationDelegate = self
        webView.uiDelegate = self
        webView.allowsBackForwardNavigationGestures = true
        webView.isOpaque = false
        webView.backgroundColor = Palette.canvas
        webView.scrollView.backgroundColor = Palette.canvas
        // The page lays itself out with env(safe-area-inset-*); don't inset it twice.
        webView.scrollView.contentInsetAdjustmentBehavior = .never
        webView.inputAssistantItem.leadingBarButtonGroups = []
        webView.inputAssistantItem.trailingBarButtonGroups = []
        webView.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(webView)

        progress.progressTintColor = Palette.blue
        progress.trackTintColor = .clear
        progress.isHidden = true
        progress.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(progress)

        offline.isHidden = true
        offline.translatesAutoresizingMaskIntoConstraints = false
        offline.onRetry = { [weak self] in self?.reloadPage() }
        offline.onAlternate = { [weak self] url in self?.connect(url) }
        offline.onChangeServer = { [weak self] in self?.showConnect(firstRun: false) }
        view.addSubview(offline)

        NSLayoutConstraint.activate([
            webView.topAnchor.constraint(equalTo: view.topAnchor),
            webView.bottomAnchor.constraint(equalTo: view.bottomAnchor),
            webView.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            webView.trailingAnchor.constraint(equalTo: view.trailingAnchor),
            progress.topAnchor.constraint(equalTo: view.safeAreaLayoutGuide.topAnchor),
            progress.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            progress.trailingAnchor.constraint(equalTo: view.trailingAnchor),
            offline.topAnchor.constraint(equalTo: view.topAnchor),
            offline.bottomAnchor.constraint(equalTo: view.bottomAnchor),
            offline.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            offline.trailingAnchor.constraint(equalTo: view.trailingAnchor),
        ])
        observations = [
            webView.observe(\.estimatedProgress, options: [.new]) { [weak self] web, _ in
                self?.progress.setProgress(Float(web.estimatedProgress), animated: true)
            },
            webView.observe(\.themeColor, options: [.initial, .new]) { [weak self] web, _ in
                self?.applyTheme(web.themeColor)
            },
        ]
        removeOldDownloads()
        localUI?.onReached = { [weak self] url in self?.reached(url) }
        let selected = defaults.string(forKey: "nebula.server").flatMap(ServerAddress.parse)
        if let saved = selected ?? history.first.flatMap(ServerAddress.parse) { connect(saved) }
        ButlerPush.shared.onChange = { [weak self] in self?.publishPush() }
        ButlerPush.shared.onOpen = { [weak self] path in self?.openButler(path) }
    }

    private func pushScript() -> WKUserScript {
        WKUserScript(source: ButlerPush.shared.script, injectionTime: .atDocumentStart, forMainFrameOnly: true)
    }

    /// Updates the page now and every page loaded later with the current push state.
    private func publishPush() {
        let controller = webView.configuration.userContentController
        controller.removeAllUserScripts()
        controller.addUserScript(pushScript())
        guard let current = webView.url, let origin = pageOrigin, ServerAddress.sameOrigin(current, origin) else { return }
        webView.evaluateJavaScript(ButlerPush.shared.script, completionHandler: nil)
    }

    /// Opens a tapped notification's item. Only paths inside Butler mode reach here.
    private func openButler(_ path: String) {
        loadViewIfNeeded()
        pendingButlerPath = path
        // Still connecting (or never connected): the first page load picks it up.
        guard !connecting, let origin = pageOrigin else { return }
        if presentedViewController != nil, server != nil { dismiss(animated: false) }
        offline.isHidden = true
        load(landing(origin))
    }

    override func viewDidAppear(_ animated: Bool) {
        super.viewDidAppear(animated)
        if server == nil && presentedViewController == nil { showConnect(firstRun: true) }
    }

    /// Matches the status bar and overscroll background to the page's theme-color.
    private func applyTheme(_ color: UIColor?) {
        guard let color else { return }
        view.backgroundColor = color
        webView.backgroundColor = color
        webView.scrollView.backgroundColor = color
        var red: CGFloat = 0, green: CGFloat = 0, blue: CGFloat = 0, alpha: CGFloat = 0
        guard color.getRed(&red, green: &green, blue: &blue, alpha: &alpha) else { return }
        statusStyle = 0.299 * red + 0.587 * green + 0.114 * blue > 0.6 ? .darkContent : .lightContent
        setNeedsStatusBarAppearanceUpdate()
    }

    func showConnect(firstRun: Bool) {
        loadViewIfNeeded()
        guard presentedViewController == nil else { return }
        let connect = ConnectController(current: server, saved: ServerHistory.alternates(to: nil, in: history), firstRun: firstRun)
        connect.onConnect = { [weak self] url in self?.connect(url) }
        connect.onPair = { [weak self] url in self?.openLink(url) }
        connect.onReload = { [weak self] in self?.reloadPage() }
        if firstRun {
            connect.modalPresentationStyle = .fullScreen
            connect.isModalInPresentation = true
        } else if let sheet = connect.sheetPresentationController {
            sheet.detents = [.large()]
            sheet.prefersGrabberVisible = true
        }
        present(connect, animated: !firstRun)
    }

    /// Handles `nebula://pair?url=…`, `nebula://settings`, and pasted pairing links.
    func openLink(_ input: URL) {
        loadViewIfNeeded()
        if ServerAddress.isSettingsLink(input) {
            showConnect(firstRun: server == nil)
            return
        }
        guard let server, let url = ServerAddress.pairingURL(input, server: server) else {
            let alert = UIAlertController(title: "Pairing link doesn’t match", message: "Use a pairing link created by the Nebula server this app is connected to. Check the server address, then try again.", preferredStyle: .alert)
            alert.addAction(UIAlertAction(title: "OK", style: .cancel))
            (presentedViewController ?? self).present(alert, animated: true)
            return
        }
        // The one-time secret is never written to native preferences.
        pendingPairing = url
        offline.isHidden = true
        // Still connecting: the first page load picks it up.
        guard !connecting else { return }
        webView.stopLoading()
        load(landing(pageOrigin ?? url))
    }

    private func connect(_ url: URL) {
        webView.stopLoading()
        if let link = pendingPairing, !ServerAddress.sameOrigin(link, url) { pendingPairing = nil }
        server = url
        // Keep the operator's choice through a relaunch, even while the page is
        // still loading or the server is temporarily unreachable. The history
        // and last-connected time only record a server that answered.
        defaults.set(url.absoluteString, forKey: "nebula.server")
        offline.isHidden = true
        guard let localUI else { load(landing(url)); return }
        localUI.upstream = url
        connecting = true
        attempt += 1
        let current = attempt
        localUI.start(restart: true) { [weak self] ready in
            guard let self, self.attempt == current else { return }
            self.localReady = ready
            guard ready else { self.connecting = false; self.load(self.landing(url)); return }
            self.copyPairing(from: url) {
                // A newer server choice is still connecting and loads the page itself.
                guard self.attempt == current else { return }
                self.connecting = false
                self.load(self.landing(self.pageOrigin ?? url))
            }
        }
    }

    /// The page's root, a waiting pairing link, or the Butler item a tapped
    /// notification asked for. Pairing comes first: Butler needs it.
    private func landing(_ origin: URL) -> URL {
        if let link = pendingPairing {
            pendingPairing = nil
            pendingButlerPath = nil
            return ServerAddress.pairingPage(link, on: origin, attempt: UUID().uuidString) ?? origin
        }
        guard let path = pendingButlerPath, var target = URLComponents(url: origin, resolvingAgainstBaseURL: false) else { return origin }
        pendingButlerPath = nil
        let parts = URLComponents(string: path)
        target.path = parts?.path ?? "/"
        target.percentEncodedQuery = parts?.percentEncodedQuery
        return target.url ?? origin
    }

    private func load(_ url: URL) {
        webView.load(URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 20))
    }

    private var backgroundTask: UIBackgroundTaskIdentifier = .invalid

    func enteredBackground() {
        wasInBackground = true
        guard backgroundTask == .invalid else { return }
        backgroundTask = UIApplication.shared.beginBackgroundTask(withName: "Nebula Core stream") { [weak self] in
            self?.endBackgroundTask()
        }
    }

    private func endBackgroundTask() {
        guard backgroundTask != .invalid else { return }
        UIApplication.shared.endBackgroundTask(backgroundTask)
        backgroundTask = .invalid
    }

    /// iOS reclaims the loopback listener while the app is suspended, and its
    /// state can still read ready when the app returns, so it is always rebound.
    /// The page is not reloaded: its connection monitor sees Core answer again
    /// and re-reads saved state, keeping the operator's view and unsent input.
    func resume() {
        endBackgroundTask()
        // iOS also reports the foreground at launch, when nothing was suspended.
        guard wasInBackground, let localUI, localReady || connecting else { return }
        wasInBackground = false
        localUI.start(restart: true) { [weak self] ready in
            guard let self, !ready, self.localReady, let server = self.server else { return }
            self.localReady = false
            // A connect under way loads the page, or a pairing link, by itself.
            if !self.connecting { self.load(server) }
        }
    }

    /// A phone paired against the server's own origin keeps that pairing: its two
    /// Nebula cookies are copied once to the loopback origin, where the page now runs.
    private func copyPairing(from server: URL, then done: @escaping () -> Void) {
        let store = webView.configuration.websiteDataStore.httpCookieStore
        store.getAllCookies { cookies in
            let host = server.host?.lowercased() ?? ""
            let names: Set<String> = ["nebula_device", "nebula_csrf"]
            let local = Set(cookies.filter { $0.domain == "127.0.0.1" }.map(\.name))
            let missing = cookies.filter {
                names.contains($0.name) && !local.contains($0.name)
                    && $0.domain.lowercased().trimmingCharacters(in: CharacterSet(charactersIn: ".")) == host
            }
            let group = DispatchGroup()
            for cookie in missing {
                var properties: [HTTPCookiePropertyKey: Any] = [.domain: "127.0.0.1", .path: "/", .name: cookie.name, .value: cookie.value, .sameSitePolicy: HTTPCookieStringPolicy.sameSiteStrict]
                if let expires = cookie.expiresDate { properties[.expires] = expires }
                if cookie.isHTTPOnly { properties[HTTPCookiePropertyKey("HttpOnly")] = "TRUE" }
                guard let copy = HTTPCookie(properties: properties) else { continue }
                group.enter()
                store.setCookie(copy) { group.leave() }
            }
            group.notify(queue: .main, execute: done)
        }
    }

    private func reloadPage() {
        guard let server else { showConnect(firstRun: true); return }
        offline.isHidden = true
        guard let current = webView.url, let origin = pageOrigin, ServerAddress.sameOrigin(current, origin) else {
            connect(server)
            return
        }
        // The loopback listener may be the part that failed: bind it again first.
        guard let localUI, localReady else { webView.reloadFromOrigin(); return }
        localUI.start(restart: true) { [weak self] ready in
            guard let self, self.server == server else { return }
            if ready { self.webView.reloadFromOrigin() } else { self.connect(server) }
        }
    }

    func webView(_ webView: WKWebView, didStartProvisionalNavigation navigation: WKNavigation!) {
        progress.setProgress(0.05, animated: false)
        progress.isHidden = false
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        progress.isHidden = true
        offline.isHidden = true
        // The bundled page loads without the server, which reports for itself.
        if !localReady, let server { reached(server) }
    }

    /// Records a server that answered, for the saved list and "last connected".
    private func reached(_ url: URL) {
        guard let server, url == server else { return }
        // Every answer of the server arrives here; one record a minute is enough.
        if let recorded, recorded.server == url, Date().timeIntervalSince(recorded.at) < 60 { return }
        recorded = (url, Date())
        history = ServerHistory.remember(server, in: history)
        defaults.set(server.absoluteString, forKey: "nebula.server")
        defaults.set(Date(), forKey: "nebula.lastConnected")
    }

    private func failed(_ error: Error) {
        let failure = error as NSError
        // Cancelled, or stopped by WebKit because the link became a download.
        guard failure.code != NSURLErrorCancelled, !(failure.domain == "WebKitErrorDomain" && failure.code == 102) else { return }
        progress.isHidden = true
        offline.show(
            server: server,
            error: error.localizedDescription,
            lastConnected: defaults.object(forKey: "nebula.lastConnected") as? Date,
            alternate: ServerHistory.alternates(to: server, in: history).first
        )
    }
    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) { failed(error) }
    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) { failed(error) }
    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) { reloadPage() }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction, decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url else { decisionHandler(.cancel); return }
        if url.scheme == "nebula" {
            decisionHandler(.cancel)
            openLink(url)
            return
        }
        guard let origin = pageOrigin else { decisionHandler(.cancel); return }
        let ownBlob = ServerAddress.isPageBlob(url, origin: origin)
        if action.shouldPerformDownload, ownBlob || ServerAddress.sameOrigin(url, origin) {
            decisionHandler(.download)
            return
        }
        // Previews inside the page: a file it built, or inline sandboxed HTML.
        if let frame = action.targetFrame, !frame.isMainFrame, ownBlob || url.absoluteString == "about:srcdoc" {
            decisionHandler(.allow)
            return
        }
        if ServerAddress.sameOrigin(url, origin) {
            if action.targetFrame == nil { decisionHandler(.cancel); webView.load(action.request) }
            else { decisionHandler(.allow) }
            return
        }
        decisionHandler(.cancel)
        guard action.navigationType == .linkActivated, ["http", "https"].contains(url.scheme ?? ""), presentedViewController == nil else { return }
        let alert = UIAlertController(title: "Open external link?", message: url.host, preferredStyle: .alert)
        alert.addAction(UIAlertAction(title: "Cancel", style: .cancel))
        alert.addAction(UIAlertAction(title: "Open", style: .default) { [weak self] _ in self?.present(SFSafariViewController(url: url), animated: true) })
        present(alert, animated: true)
    }

    // MARK: Downloads

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse, suggestedFilename: String, completionHandler: @escaping (URL?) -> Void) {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent("download-\(UUID().uuidString)", isDirectory: true)
        do {
            try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        } catch {
            completionHandler(nil)
            downloadFailed(error.localizedDescription)
            return
        }
        let file = folder.appendingPathComponent(ServerAddress.downloadName(suggestedFilename))
        downloads[ObjectIdentifier(download)] = file
        completionHandler(file)
    }

    /// Hands the file to the operator, who saves or shares it. The app keeps no copy.
    func downloadDidFinish(_ download: WKDownload) {
        guard let file = downloads.removeValue(forKey: ObjectIdentifier(download)) else { return }
        let share = UIActivityViewController(activityItems: [file], applicationActivities: nil)
        share.completionWithItemsHandler = { activity, completed, _, _ in
            // Backing out of one choice can return to the sheet, which needs the file.
            guard completed || activity == nil else { return }
            try? FileManager.default.removeItem(at: file.deletingLastPathComponent())
        }
        share.popoverPresentationController?.sourceView = view
        presentOnTop(share)
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        if let file = downloads.removeValue(forKey: ObjectIdentifier(download)) {
            try? FileManager.default.removeItem(at: file.deletingLastPathComponent())
        }
        guard (error as NSError).code != NSURLErrorCancelled else { return }
        downloadFailed(error.localizedDescription)
    }

    /// Presents above whatever is open. UIKit drops a presentation made during
    /// another one's transition, so that is waited out.
    private func presentOnTop(_ controller: UIViewController) {
        var top: UIViewController = self
        while let next = top.presentedViewController, !next.isBeingDismissed { top = next }
        guard top.presentedViewController == nil, !top.isBeingPresented else {
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) { [weak self] in self?.presentOnTop(controller) }
            return
        }
        top.present(controller, animated: true)
    }

    /// Files left by an app that ended while its share sheet was open.
    private func removeOldDownloads() {
        let folder = FileManager.default.temporaryDirectory
        let left = (try? FileManager.default.contentsOfDirectory(at: folder, includingPropertiesForKeys: nil)) ?? []
        for item in left where item.lastPathComponent.hasPrefix("download-") { try? FileManager.default.removeItem(at: item) }
    }

    private func downloadFailed(_ message: String) {
        let alert = UIAlertController(title: "Download failed", message: message, preferredStyle: .alert)
        alert.addAction(UIAlertAction(title: "OK", style: .cancel))
        presentOnTop(alert)
    }
}

// MARK: - Shared native building blocks

private func label(_ text: String, size: CGFloat, weight: UIFont.Weight = .regular, color: UIColor = Palette.text, style: UIFont.TextStyle = .body) -> UILabel {
    let label = UILabel()
    label.text = text
    label.font = UIFontMetrics(forTextStyle: style).scaledFont(for: .systemFont(ofSize: size, weight: weight))
    label.adjustsFontForContentSizeCategory = true
    label.textColor = color
    label.numberOfLines = 0
    return label
}

private func filledButton(_ title: String, primary: Bool) -> UIButton {
    var config = primary ? UIButton.Configuration.filled() : UIButton.Configuration.gray()
    config.title = title
    config.baseBackgroundColor = primary ? Palette.primary : Palette.surface
    config.baseForegroundColor = primary ? Palette.primaryText : Palette.text
    config.cornerStyle = .fixed
    config.background.cornerRadius = 14
    if !primary {
        config.background.strokeColor = Palette.border
        config.background.strokeWidth = 1
    }
    config.titleTextAttributesTransformer = UIConfigurationTextAttributesTransformer { attributes in
        var next = attributes
        next.font = UIFontMetrics(forTextStyle: .headline).scaledFont(for: .systemFont(ofSize: 16, weight: primary ? .semibold : .medium))
        return next
    }
    let button = UIButton(configuration: config)
    button.heightAnchor.constraint(greaterThanOrEqualToConstant: 52).isActive = true
    return button
}

private func linkButton(_ title: String, symbol: String? = nil) -> UIButton {
    var config = UIButton.Configuration.plain()
    config.title = title
    config.baseForegroundColor = Palette.blue
    if let symbol { config.image = UIImage(systemName: symbol); config.imagePadding = 6 }
    config.preferredSymbolConfigurationForImage = UIImage.SymbolConfiguration(pointSize: 14, weight: .medium)
    let button = UIButton(configuration: config)
    button.heightAnchor.constraint(greaterThanOrEqualToConstant: 44).isActive = true
    return button
}

// MARK: - Connect (first launch and nebula://settings)

final class ConnectController: UIViewController, UITextFieldDelegate {
    var onConnect: ((URL) -> Void)?
    var onPair: ((URL) -> Void)?
    var onReload: (() -> Void)?
    private let current: URL?
    private let saved: [URL]
    private let firstRun: Bool
    private let field = UITextField()
    private let fieldBox = UIView()
    private let notice = UIStackView()
    private let problem = label("", size: 13, color: Palette.red, style: .footnote)

    init(current: URL?, saved: [URL], firstRun: Bool) {
        self.current = current
        self.saved = saved
        self.firstRun = firstRun
        super.init(nibName: nil, bundle: nil)
        overrideUserInterfaceStyle = .dark
    }
    required init?(coder: NSCoder) { fatalError("init(coder:) is not supported") }

    override var preferredStatusBarStyle: UIStatusBarStyle { .lightContent }

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = Palette.canvas

        let mark = UIView()
        mark.backgroundColor = Palette.primary
        mark.layer.cornerRadius = 20
        mark.layer.cornerCurve = .continuous
        let ring = UIView()
        ring.layer.borderColor = Palette.primaryText.cgColor
        ring.layer.borderWidth = 3
        ring.layer.cornerRadius = 17
        ring.translatesAutoresizingMaskIntoConstraints = false
        mark.addSubview(ring)
        mark.translatesAutoresizingMaskIntoConstraints = false
        mark.isAccessibilityElement = false
        NSLayoutConstraint.activate([
            mark.widthAnchor.constraint(equalToConstant: 76), mark.heightAnchor.constraint(equalToConstant: 76),
            ring.widthAnchor.constraint(equalToConstant: 34), ring.heightAnchor.constraint(equalToConstant: 34),
            ring.centerXAnchor.constraint(equalTo: mark.centerXAnchor), ring.centerYAnchor.constraint(equalTo: mark.centerYAnchor),
        ])

        let title = label(firstRun ? "Connect to Nebula" : "Nebula connection", size: 26, weight: .semibold, style: .title1)
        title.textAlignment = .center
        title.accessibilityTraits = .header
        let subtitle = label("Only the server address is saved on this phone. Chats and sessions stay on your Core.", size: 15, color: Palette.muted, style: .subheadline)
        subtitle.textAlignment = .center
        let hero = UIStackView(arrangedSubviews: [mark, title, subtitle])
        hero.axis = .vertical
        hero.alignment = .center
        hero.spacing = 14
        hero.setCustomSpacing(18, after: mark)

        let caption = label("Server address", size: 13, weight: .medium, color: Palette.muted, style: .footnote)
        field.text = current?.absoluteString ?? saved.first?.absoluteString ?? "http://10.10.0.2:8000"
        field.placeholder = "http://server:8000"
        field.font = UIFontMetrics(forTextStyle: .body).scaledFont(for: .monospacedSystemFont(ofSize: 16, weight: .regular))
        field.adjustsFontForContentSizeCategory = true
        field.textColor = Palette.text
        field.keyboardType = .URL
        field.returnKeyType = .go
        field.autocapitalizationType = .none
        field.autocorrectionType = .no
        field.clearButtonMode = .whileEditing
        field.accessibilityLabel = "Server address"
        field.delegate = self
        field.addTarget(self, action: #selector(fieldChanged), for: .editingChanged)
        field.translatesAutoresizingMaskIntoConstraints = false
        fieldBox.backgroundColor = Palette.surface
        fieldBox.layer.cornerRadius = 14
        fieldBox.layer.cornerCurve = .continuous
        fieldBox.layer.borderWidth = 1
        fieldBox.layer.borderColor = Palette.border.cgColor
        fieldBox.addSubview(field)
        NSLayoutConstraint.activate([
            fieldBox.heightAnchor.constraint(greaterThanOrEqualToConstant: 52),
            field.leadingAnchor.constraint(equalTo: fieldBox.leadingAnchor, constant: 16),
            field.trailingAnchor.constraint(equalTo: fieldBox.trailingAnchor, constant: -10),
            field.topAnchor.constraint(equalTo: fieldBox.topAnchor, constant: 4),
            field.bottomAnchor.constraint(equalTo: fieldBox.bottomAnchor, constant: -4),
        ])

        let chips = UIStackView()
        chips.axis = .horizontal
        chips.spacing = 8
        chips.alignment = .leading
        for url in saved.prefix(ServerHistory.limit) {
            var config = UIButton.Configuration.gray()
            config.title = ServerAddress.label(url)
            config.baseBackgroundColor = Palette.raised
            config.baseForegroundColor = Palette.text
            config.cornerStyle = .capsule
            config.titleTextAttributesTransformer = UIConfigurationTextAttributesTransformer { attributes in
                var next = attributes
                next.font = UIFontMetrics(forTextStyle: .footnote).scaledFont(for: .systemFont(ofSize: 13, weight: .medium))
                return next
            }
            let chip = UIButton(configuration: config, primaryAction: UIAction { [weak self] _ in
                self?.field.text = url.absoluteString
                self?.fieldChanged()
            })
            chip.accessibilityLabel = "Use \(ServerAddress.label(url))"
            chip.heightAnchor.constraint(greaterThanOrEqualToConstant: 36).isActive = true
            chips.addArrangedSubview(chip)
        }
        let chipScroll = UIScrollView()
        chipScroll.showsHorizontalScrollIndicator = false
        chipScroll.addSubview(chips)
        chips.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([
            chips.leadingAnchor.constraint(equalTo: chipScroll.contentLayoutGuide.leadingAnchor),
            chips.trailingAnchor.constraint(equalTo: chipScroll.contentLayoutGuide.trailingAnchor),
            chips.topAnchor.constraint(equalTo: chipScroll.contentLayoutGuide.topAnchor),
            chips.bottomAnchor.constraint(equalTo: chipScroll.contentLayoutGuide.bottomAnchor),
            chips.heightAnchor.constraint(equalTo: chipScroll.frameLayoutGuide.heightAnchor),
        ])
        chipScroll.isHidden = saved.isEmpty

        let shield = UIImageView(image: UIImage(systemName: "lock.open"))
        shield.tintColor = Palette.orange
        shield.preferredSymbolConfiguration = UIImage.SymbolConfiguration(pointSize: 13, weight: .medium)
        shield.setContentHuggingPriority(.required, for: .horizontal)
        notice.addArrangedSubview(shield)
        notice.addArrangedSubview(label("HTTP isn’t encrypted — use it only on your LAN or VPN.", size: 13, color: Palette.muted, style: .footnote))
        notice.spacing = 8
        notice.alignment = .center
        problem.isHidden = true

        let form = UIStackView(arrangedSubviews: [caption, fieldBox, chipScroll, notice, problem])
        form.axis = .vertical
        form.spacing = 10

        let connect = filledButton(firstRun ? "Connect" : "Connect", primary: true)
        connect.addAction(UIAction { [weak self] _ in self?.submit() }, for: .primaryActionTriggered)
        let pair = linkButton("I have a pairing link", symbol: "link")
        pair.addAction(UIAction { [weak self] _ in self?.pastePairing() }, for: .primaryActionTriggered)
        let actions = UIStackView(arrangedSubviews: [connect, pair])
        actions.axis = .vertical
        actions.spacing = 6
        if !firstRun {
            let reload = filledButton("Reload page", primary: false)
            reload.addAction(UIAction { [weak self] _ in
                self?.dismiss(animated: true) { self?.onReload?() }
            }, for: .primaryActionTriggered)
            actions.insertArrangedSubview(reload, at: 1)
            actions.setCustomSpacing(10, after: connect)
        }

        let content = UIStackView(arrangedSubviews: [hero, form])
        content.axis = .vertical
        content.spacing = 28
        let scroll = UIScrollView()
        scroll.alwaysBounceVertical = true
        scroll.keyboardDismissMode = .interactive
        scroll.addSubview(content)
        [scroll, content, actions].forEach { $0.translatesAutoresizingMaskIntoConstraints = false }
        view.addSubview(scroll)
        view.addSubview(actions)
        let margins = view.layoutMarginsGuide
        view.directionalLayoutMargins = NSDirectionalEdgeInsets(top: 0, leading: 24, bottom: 0, trailing: 24)
        NSLayoutConstraint.activate([
            scroll.topAnchor.constraint(equalTo: view.safeAreaLayoutGuide.topAnchor),
            scroll.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            scroll.trailingAnchor.constraint(equalTo: view.trailingAnchor),
            scroll.bottomAnchor.constraint(equalTo: actions.topAnchor, constant: -12),
            content.topAnchor.constraint(equalTo: scroll.contentLayoutGuide.topAnchor, constant: firstRun ? 56 : 32),
            content.bottomAnchor.constraint(equalTo: scroll.contentLayoutGuide.bottomAnchor, constant: -12),
            content.leadingAnchor.constraint(equalTo: margins.leadingAnchor),
            content.trailingAnchor.constraint(equalTo: margins.trailingAnchor),
            actions.leadingAnchor.constraint(equalTo: margins.leadingAnchor),
            actions.trailingAnchor.constraint(equalTo: margins.trailingAnchor),
            actions.bottomAnchor.constraint(equalTo: view.keyboardLayoutGuide.topAnchor, constant: -8),
        ])
        if !firstRun {
            let close = UIButton(type: .close, primaryAction: UIAction { [weak self] _ in self?.dismiss(animated: true) })
            close.translatesAutoresizingMaskIntoConstraints = false
            view.addSubview(close)
            NSLayoutConstraint.activate([
                close.topAnchor.constraint(equalTo: view.safeAreaLayoutGuide.topAnchor, constant: 12),
                close.trailingAnchor.constraint(equalTo: view.trailingAnchor, constant: -16),
                close.widthAnchor.constraint(equalToConstant: 44), close.heightAnchor.constraint(equalToConstant: 44),
            ])
        }
        fieldChanged()
    }

    func textFieldDidBeginEditing(_ textField: UITextField) { fieldBox.layer.borderColor = Palette.blue.cgColor }
    func textFieldDidEndEditing(_ textField: UITextField) { fieldBox.layer.borderColor = Palette.border.cgColor }
    func textFieldShouldReturn(_ textField: UITextField) -> Bool { submit(); return false }

    @objc private func fieldChanged() {
        problem.isHidden = true
        let text = field.text?.trimmingCharacters(in: .whitespaces).lowercased() ?? ""
        notice.isHidden = text.hasPrefix("https://")
    }

    private func submit() {
        guard let url = ServerAddress.parse(field.text ?? "") else {
            problem.text = "Enter an HTTP or HTTPS address with an optional port, like http://10.10.0.2:8000 — no path, password or query."
            problem.isHidden = false
            UIAccessibility.post(notification: .announcement, argument: problem.text)
            return
        }
        field.resignFirstResponder()
        dismiss(animated: true) { [onConnect] in onConnect?(url) }
    }

    private func pastePairing() {
        guard let server = ServerAddress.parse(field.text ?? "") else { submit(); return }
        let alert = UIAlertController(title: "Pair this app", message: "On the Nebula host, open Settings → Paired devices and create a pairing link. Paste it here, then confirm its code.", preferredStyle: .alert)
        alert.addTextField { field in
            field.placeholder = "Pairing link"
            field.text = UIPasteboard.general.hasURLs ? UIPasteboard.general.url?.absoluteString : nil
            field.autocapitalizationType = .none
            field.autocorrectionType = .no
            field.accessibilityLabel = "Pairing link"
        }
        alert.addAction(UIAlertAction(title: "Cancel", style: .cancel))
        alert.addAction(UIAlertAction(title: "Continue", style: .default) { [weak self, weak alert] _ in
            guard let self, let value = alert?.textFields?.first?.text, let link = URL(string: value.trimmingCharacters(in: .whitespaces)) else { return }
            guard ServerAddress.pairingURL(link, server: server) != nil else {
                self.problem.text = "That pairing link belongs to a different server or is incomplete. Check the address above, then paste the link again."
                self.problem.isHidden = false
                return
            }
            self.dismiss(animated: true) { [onConnect = self.onConnect, onPair = self.onPair] in
                onConnect?(server)
                onPair?(link)
            }
        })
        present(alert, animated: true)
    }
}

// MARK: - Offline recovery

final class OfflineView: UIView {
    var onRetry: (() -> Void)?
    var onAlternate: ((URL) -> Void)?
    var onChangeServer: (() -> Void)?
    private let body = label("", size: 15, color: Palette.muted, style: .subheadline)
    private let detail = label("", size: 12, color: Palette.muted, style: .caption1)
    private let lastSeen = label("", size: 12, color: Palette.muted, style: .caption1)
    private let alternate = filledButton("", primary: false)
    private var alternateURL: URL?

    override init(frame: CGRect) {
        super.init(frame: frame)
        backgroundColor = Palette.canvas
        overrideUserInterfaceStyle = .dark

        let icon = UIImageView(image: UIImage(systemName: "wifi.slash"))
        icon.tintColor = Palette.muted
        icon.preferredSymbolConfiguration = UIImage.SymbolConfiguration(pointSize: 26, weight: .regular)
        icon.contentMode = .center
        let badge = UIView()
        badge.backgroundColor = Palette.surface
        badge.layer.cornerRadius = 36
        badge.layer.borderWidth = 1
        badge.layer.borderColor = Palette.border.cgColor
        badge.addSubview(icon)
        [icon, badge].forEach { $0.translatesAutoresizingMaskIntoConstraints = false }
        NSLayoutConstraint.activate([
            badge.widthAnchor.constraint(equalToConstant: 72), badge.heightAnchor.constraint(equalToConstant: 72),
            icon.centerXAnchor.constraint(equalTo: badge.centerXAnchor), icon.centerYAnchor.constraint(equalTo: badge.centerYAnchor),
        ])
        let title = label("Can’t reach Nebula", size: 24, weight: .semibold, style: .title2)
        title.accessibilityTraits = .header
        [title, body, detail, lastSeen].forEach { $0.textAlignment = .center }
        let message = UIStackView(arrangedSubviews: [badge, title, body, lastSeen, detail])
        message.axis = .vertical
        message.alignment = .center
        message.spacing = 12
        message.setCustomSpacing(18, after: badge)

        let retry = filledButton("Try again", primary: true)
        retry.addAction(UIAction { [weak self] _ in self?.onRetry?() }, for: .primaryActionTriggered)
        alternate.addAction(UIAction { [weak self] _ in
            if let url = self?.alternateURL { self?.onAlternate?(url) }
        }, for: .primaryActionTriggered)
        let change = linkButton("Change server")
        change.addAction(UIAction { [weak self] _ in self?.onChangeServer?() }, for: .primaryActionTriggered)
        let actions = UIStackView(arrangedSubviews: [retry, alternate, change])
        actions.axis = .vertical
        actions.spacing = 10

        [message, actions].forEach {
            $0.translatesAutoresizingMaskIntoConstraints = false
            addSubview($0)
        }
        let margins = layoutMarginsGuide
        directionalLayoutMargins = NSDirectionalEdgeInsets(top: 0, leading: 24, bottom: 0, trailing: 24)
        NSLayoutConstraint.activate([
            message.centerYAnchor.constraint(equalTo: centerYAnchor, constant: -60),
            message.leadingAnchor.constraint(equalTo: margins.leadingAnchor),
            message.trailingAnchor.constraint(equalTo: margins.trailingAnchor),
            actions.leadingAnchor.constraint(equalTo: margins.leadingAnchor),
            actions.trailingAnchor.constraint(equalTo: margins.trailingAnchor),
            actions.bottomAnchor.constraint(equalTo: safeAreaLayoutGuide.bottomAnchor, constant: -12),
            actions.topAnchor.constraint(greaterThanOrEqualTo: message.bottomAnchor, constant: 24),
        ])
    }
    required init?(coder: NSCoder) { fatalError("init(coder:) is not supported") }

    func show(server: URL?, error: String, lastConnected: Date?, alternate url: URL?) {
        let host = server.map(ServerAddress.label) ?? "The server"
        body.text = "\(host) didn’t answer. Check that this phone is on your home network or VPN, then try again."
        detail.text = error
        if let lastConnected {
            let formatter = RelativeDateTimeFormatter()
            formatter.unitsStyle = .full
            lastSeen.text = "Last connected \(formatter.localizedString(for: lastConnected, relativeTo: Date()))"
            lastSeen.isHidden = false
        } else { lastSeen.isHidden = true }
        alternateURL = url
        alternate.configuration?.title = url.map { "Try \(ServerAddress.label($0))" }
        alternate.isHidden = url == nil
        isHidden = false
        UIAccessibility.post(notification: .screenChanged, argument: self)
    }
}
