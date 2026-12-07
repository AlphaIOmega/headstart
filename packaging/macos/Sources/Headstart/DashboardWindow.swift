import AppKit
import HeadstartCore
import UniformTypeIdentifiers
import WebKit

/// The app window: a WKWebView that loads only the engine's dashboard (design section 3). Other links open
/// in the default browser; downloads and uploads go only through Save and Open panels the person uses. There
/// is no JavaScript bridge into the app.
final class DashboardWindow: NSObject, NSWindowDelegate, WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate {
    let window: NSWindow
    let web: WKWebView
    var port: Int?
    var onHide: () -> Void = {}
    private var externalOpens: [Date] = []
    private var showingMessage = true

    override init() {
        let config = WKWebViewConfiguration()
        // The build machine's test runs leave nothing behind; a real install keeps its sign-in cookie in the
        // app's own WebKit storage, apart from Safari and the person's other browsers.
        config.websiteDataStore = AppPaths.testMode ? .nonPersistent() : .default()
        config.preferences.javaScriptCanOpenWindowsAutomatically = false
        config.preferences.isFraudulentWebsiteWarningEnabled = true
        config.suppressesIncrementalRendering = false
        web = WKWebView(frame: .zero, configuration: config)
        web.allowsBackForwardNavigationGestures = true
        web.allowsMagnification = true
        web.underPageBackgroundColor = NSColor(calibratedRed: 0.07, green: 0.06, blue: 0.16, alpha: 1)

        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1280, height: 860),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        window.title = "Headstart"
        window.minSize = NSSize(width: 420, height: 480)
        window.isReleasedWhenClosed = false
        window.contentView = web
        window.backgroundColor = NSColor(calibratedRed: 0.07, green: 0.06, blue: 0.16, alpha: 1)
        super.init()
        window.delegate = self
        web.navigationDelegate = self
        web.uiDelegate = self
        window.center()
        if !AppPaths.testMode { window.setFrameAutosaveName("HeadstartMain") }   // test copies leave no trace
        message("Starting Headstart…", detail: "This takes a few seconds.")
    }

    // ---- showing -----------------------------------------------------------------------------------

    func show() {
        NSApp.setActivationPolicy(.regular)
        NSApp.activate(ignoringOtherApps: true)
        window.makeKeyAndOrderFront(nil)
    }

    var isVisible: Bool { window.isVisible }

    func hide() {
        window.orderOut(nil)
        NSApp.setActivationPolicy(.accessory)
        onHide()
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        hide()                                         // closing keeps Headstart running in the menu bar
        return false
    }

    func load(_ url: URL, port p: Int) {
        port = p
        showingMessage = false
        web.load(URLRequest(url: url))
    }

    var showsDashboard: Bool { !showingMessage && port != nil }

    /// A plain status page (no scripts, no network) while the engine starts, restarts or has failed.
    func message(_ title: String, detail: String = "") {
        showingMessage = true
        port = nil
        func esc(_ s: String) -> String {
            s.replacingOccurrences(of: "&", with: "&amp;").replacingOccurrences(of: "<", with: "&lt;")
                .replacingOccurrences(of: ">", with: "&gt;")
        }
        let html = """
        <!doctype html><html><head><meta charset="utf-8">
        <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
        <style>
        html,body{height:100%;margin:0}
        body{display:flex;align-items:center;justify-content:center;font:16px -apple-system,system-ui,sans-serif;
             color:#eef;background:radial-gradient(circle at 30% 20%,#3b2f8f 0,#14112b 55%,#0b0a18 100%)}
        .card{padding:2.2rem 2.6rem;border-radius:22px;background:rgba(255,255,255,.08);
              border:1px solid rgba(255,255,255,.16);backdrop-filter:blur(18px);max-width:30rem;text-align:center}
        h1{font-size:1.35rem;margin:0 0 .6rem;font-weight:650}p{margin:0;color:#c9c8ef;line-height:1.5}
        @media (prefers-color-scheme: light){body{color:#1b1640;background:radial-gradient(circle at 30% 20%,#cfc8ff 0,#eef0ff 60%)}
        .card{background:rgba(255,255,255,.7);border-color:rgba(60,40,160,.18)}p{color:#3d3a66}}
        </style></head><body><div class="card" role="status"><h1>\(esc(title))</h1><p>\(esc(detail))</p></div></body></html>
        """
        web.loadHTMLString(html, baseURL: nil)
    }

    // ---- navigation policy -------------------------------------------------------------------------

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url else { return decisionHandler(.cancel) }
        let mainFrame = action.targetFrame?.isMainFrame ?? true
        switch LinkPolicy.decide(url, dashboardPort: port) {
        case .allow:                                   // about:blank, or this engine's dashboard
            decisionHandler(action.shouldPerformDownload ? .download : .allow)
        case .external(let target):
            if mainFrame { openExternally(target) }
            decisionHandler(.cancel)
        case .refuse:
            Log.warn("refused to load a \(url.scheme ?? "schemeless") link")
            decisionHandler(.cancel)
        }
    }

    func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse,
                 decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        if let http = response.response as? HTTPURLResponse,
           let cd = http.value(forHTTPHeaderField: "Content-Disposition")?.lowercased(), cd.hasPrefix("attachment") {
            return decisionHandler(.download)
        }
        decisionHandler(response.canShowMIMEType ? .allow : .download)
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        Log.warn("the window's web content process ended; reloading")
        if showsDashboard { webView.reload() }
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        let code = (error as NSError).code
        if code == NSURLErrorCancelled || code == 102 /* frame load interrupted: became a download */ { return }
        if showsDashboard {
            message("Headstart is not answering", detail: "It may be restarting. Use the menu-bar icon: Restart engine, or Open log.")
        }
    }

    /// Opens an http(s) or mailto link in the default app. At most 3 every 5 seconds, so nothing on a page
    /// can flood the browser with tabs.
    private func openExternally(_ url: URL) {
        let now = Date()
        externalOpens = externalOpens.filter { now.timeIntervalSince($0) < 5 }
        guard externalOpens.count < 3 else {
            Log.warn("held back an external link: too many in a short time")
            return
        }
        externalOpens.append(now)
        NSWorkspace.shared.open(url)
    }

    // ---- new windows, file uploads, script dialogs -------------------------------------------------

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = action.request.url {
            switch LinkPolicy.decide(url, dashboardPort: port) {
            case .allow: webView.load(action.request)           // a dashboard link with target=_blank
            case .external(let target): openExternally(target)
            case .refuse: break
            }
        }
        return nil                                               // never a second web view
    }

    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void) {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        panel.canChooseDirectories = false
        panel.canChooseFiles = true
        panel.resolvesAliases = true
        panel.message = "Choose a file for Headstart"
        panel.beginSheetModal(for: window) { r in
            completionHandler(r == .OK ? panel.urls : nil)
        }
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let a = alert(message)
        a.addButton(withTitle: "OK")
        a.beginSheetModal(for: window) { _ in completionHandler() }
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let a = alert(message)
        a.addButton(withTitle: "OK")
        a.addButton(withTitle: "Cancel")
        a.beginSheetModal(for: window) { r in completionHandler(r == .alertFirstButtonReturn) }
    }

    func webView(_ webView: WKWebView, runJavaScriptTextInputPanelWithPrompt prompt: String, defaultText: String?,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (String?) -> Void) {
        let a = alert(prompt)
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 300, height: 24))
        field.stringValue = defaultText ?? ""
        a.accessoryView = field
        a.addButton(withTitle: "OK")
        a.addButton(withTitle: "Cancel")
        a.window.initialFirstResponder = field
        a.beginSheetModal(for: window) { r in completionHandler(r == .alertFirstButtonReturn ? field.stringValue : nil) }
    }

    private func alert(_ text: String) -> NSAlert {
        let a = NSAlert()
        a.messageText = "Headstart"
        a.informativeText = String(text.prefix(2000))
        return a
    }

    // ---- downloads --------------------------------------------------------------------------------

    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse, suggestedFilename: String,
                  completionHandler: @escaping (URL?) -> Void) {
        let panel = NSSavePanel()
        panel.nameFieldStringValue = Self.safeFilename(suggestedFilename)
        panel.canCreateDirectories = true
        panel.directoryURL = FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask).first
        panel.beginSheetModal(for: window) { r in
            guard r == .OK, let url = panel.url else { return completionHandler(nil) }
            try? FileManager.default.removeItem(at: url)         // the panel already asked about replacing
            completionHandler(url)
        }
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        Log.warn("a download failed: \(error.localizedDescription)")
        let a = alert("The file could not be saved: \(error.localizedDescription)")
        a.addButton(withTitle: "OK")
        a.beginSheetModal(for: window) { _ in }
    }

    static func safeFilename(_ name: String) -> String {
        var s = name.replacingOccurrences(of: "/", with: "-").replacingOccurrences(of: ":", with: "-")
        s = s.trimmingCharacters(in: CharacterSet(charactersIn: ". ").union(.controlCharacters))
        return s.isEmpty ? "Headstart download" : String(s.prefix(200))
    }

    // ---- view menu actions --------------------------------------------------------------------------

    @objc func reloadPage(_ sender: Any?) { if showsDashboard { web.reload() } }
    @objc func zoomIn(_ sender: Any?) { web.pageZoom = min(3, web.pageZoom + 0.1) }
    @objc func zoomOut(_ sender: Any?) { web.pageZoom = max(0.5, web.pageZoom - 0.1) }
    @objc func actualSize(_ sender: Any?) { web.pageZoom = 1 }
}
