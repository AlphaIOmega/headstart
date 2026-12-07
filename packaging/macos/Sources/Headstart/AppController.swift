import AppKit
import HeadstartCore

/// The menu-bar app: owns the status item, the window, the engine supervisor and the switches.
final class AppController: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private var statusItem: NSStatusItem!
    private var window: DashboardWindow!
    private var engine: EngineSupervisor!
    private let awake = KeepAwake()
    private let notifier = Notifier()
    private var wantWindow = true
    private var loadedPort: Int?
    private var quitting = false
    private var updateTimer: Timer?
    private var latest: (version: String, url: String)?
    private var keyProblem: String?
    private let defaults = AppPaths.defaults
    private var termSource: DispatchSourceSignal?

    // Preference keys (the app's own switches; engine settings stay in config.yaml)
    private enum Pref {
        static let keepAwake = "keepAwake", updateCheck = "updateCheck", toldAboutMenuBar = "toldAboutMenuBar"
        static let quitWithoutAsking = "quitWithoutAsking", loginItemOffered = "loginItemOffered"
        static let rosettaWarned = "rosettaWarned"
    }

    // ---- start-up ----------------------------------------------------------------------------------

    func applicationWillFinishLaunching(_ notification: Notification) {
        signal(SIGPIPE, SIG_IGN)                       // a write to an engine that just exited must not kill us
        NSWindow.allowsAutomaticWindowTabbing = false  // one window: no "Show Tab Bar" items in the View menu
        defaults.register(defaults: [Pref.keepAwake: true, Pref.updateCheck: true])
        let args = ProcessInfo.processInfo.arguments
        wantWindow = !(args.contains("--background") || launchedAtLogin())
        NSApp.setActivationPolicy(.accessory)
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        do {
            try AppPaths.prepare()
        } catch {
            Alerts.show("Headstart cannot start", "It could not create its folder at \(AppPaths.home.path): "
                        + error.localizedDescription, style: .critical)
            exit(1)
        }
        guard SingleInstance.acquire() else {
            SingleInstance.handOff()
            exit(0)
        }
        // SIGTERM (kill, launchd, a test) quits the same careful way as the menu: the engine stops first.
        signal(SIGTERM, SIG_IGN)
        let term = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
        term.setEventHandler {
            Log.info("SIGTERM received: quitting")
            onRunLoop { NSApp.terminate(nil) }
        }
        term.resume()
        termSource = term
        Log.info("Headstart \(BuildInfo.version) starting (\(BuildInfo.commit.prefix(12))) at \(Bundle.main.bundlePath)")
        guard checkLocation() else { exit(0) }

        DistributedNotificationCenter.default().addObserver(self, selector: #selector(openWindow(_:)),
                                                            name: SingleInstance.showNotice, object: nil)
        buildMainMenu()
        buildStatusItem()
        window = DashboardWindow()
        window.onHide = { [weak self] in self?.toldAboutMenuBar() }
        notifier.onClick = { [weak self] in self?.openWindow(nil) }

        let key = SettingsKey(service: AppPaths.keychainService)
        var keyHex: String?
        switch key.loadOrCreate() {
        case .success(let hex): keyHex = hex
        case .failure(let f):
            keyProblem = SettingsKey.describe(f)
            Log.error("settings key unavailable: \(keyProblem!)")
        }
        engine = EngineSupervisor(keyHex: keyHex)
        engine.onState = { [weak self] s in self?.engineStateChanged(s) }
        engine.start()

        if wantWindow { window.show() }
        if let keyProblem {
            Alerts.show("Headstart could not open its Keychain key",
                        "Saved API keys and passwords read as blank until it can (\(keyProblem)). Nothing is written in "
                        + "plain text. If you clicked Deny, quit and open Headstart again, then click Always Allow.",
                        style: .warning)
        }
        offerLoginItemOnce()
        warnAboutRosettaOnce()
        scheduleUpdateChecks()
    }

    /// Opened from the disk image or a quarantined Downloads copy: macOS runs a hidden read-only copy, and start
    /// at login and updates break. Ask the person to move it first. Returns false to quit.
    private func checkLocation() -> Bool {
        let loc = AppLocation.classify(bundlePath: Bundle.main.bundlePath, home: NSHomeDirectory())
        guard loc == .translocated || loc == .diskImage, !AppPaths.testMode else { return true }
        let r = Alerts.show("Move Headstart to Applications first",
                            "Headstart is running from the disk image or a temporary copy that macOS made. Drag "
                            + "Headstart into your Applications folder, then open it from there, so it can start at "
                            + "login and keep its place.",
                            buttons: ["Open Applications Folder", "Quit", "Run This Once"], style: .warning)
        if r == 0 { NSWorkspace.shared.open(URL(fileURLWithPath: "/Applications")) }
        return r == 2
    }

    private func offerLoginItemOnce() {
        guard !defaults.bool(forKey: Pref.loginItemOffered), !AppPaths.testMode,
              ProcessInfo.processInfo.environment["HEADSTART_NO_LOGIN_ITEM"] != "1" else { return }
        defaults.set(true, forKey: Pref.loginItemOffered)
        let loc = AppLocation.classify(bundlePath: Bundle.main.bundlePath, home: NSHomeDirectory())
        guard loc == .applications else { return }
        // On by default, as the Windows installer's ticked box: macOS tells the person it was added, and the
        // menu's "Start at login" turns it off.
        if let problem = LoginItem.set(true) { Log.info("start at login not on yet: \(problem)") }
    }

    private func warnAboutRosettaOnce() {
        guard runningUnderRosetta(), !defaults.bool(forKey: Pref.rosettaWarned) else { return }
        defaults.set(true, forKey: Pref.rosettaWarned)
        Alerts.show("This is the Intel version of Headstart",
                    "Your Mac has Apple silicon. Headstart works, but the Apple silicon download is faster and uses "
                    + "less battery. You can replace it any time from the project's Releases page.")
    }

    // ---- engine state ------------------------------------------------------------------------------

    private func engineStateChanged(_ s: EngineSupervisor.State) {
        updateIcon()
        updateAwake()
        switch s {
        case .running:
            if wantWindow || window.isVisible || loadedPort != engine.port { loadDashboard() }
        case .restarting:
            loadedPort = nil
            window.message("Restarting Headstart…", detail: "This takes a few seconds.")
        case .failed:
            loadedPort = nil
            window.message("Headstart could not start",
                           detail: "Use the menu-bar icon: Open log, or Restart engine. (\(engine.lastProblem))")
            notifier.post("Headstart has stopped", "It failed to start several times. Use the menu-bar icon: Open log, or Restart engine.")
        case .starting, .stopped:
            break
        }
    }

    /// Ask the engine for a one-time sign-in key and load the dashboard with it, so nobody types a password.
    private func loadDashboard() {
        guard let port = engine.port else { return }
        engine.request("entry_key") { [weak self] reply in
            guard let self, self.engine.port == port else { return }
            var path = "/"
            if case let .reply(_, true, fields)? = reply, let k = fields["key"], !k.isEmpty,
               let q = k.addingPercentEncoding(withAllowedCharacters: .urlQueryValueAllowed) {
                path = "/setup/enter?key=\(q)&next=/"
            } else {
                Log.warn("no sign-in key from the engine; the window shows the sign-in page")
            }
            guard let url = LinkPolicy.dashboardURL(port: port, path: path) else { return }
            self.window.load(url, port: port)
            self.loadedPort = port
            if self.wantWindow { self.window.show() }
            self.wantWindow = false
        }
    }

    @objc func openWindow(_ sender: Any?) {
        guard engine != nil else { return }
        if engine.state == .running, loadedPort != engine.port || !window.showsDashboard {
            wantWindow = true
            loadDashboard()
        } else if engine.state != .running {
            wantWindow = true
        }
        window.show()
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        openWindow(nil)
        return false
    }

    private func toldAboutMenuBar() {
        guard !defaults.bool(forKey: Pref.toldAboutMenuBar) else { return }
        defaults.set(true, forKey: Pref.toldAboutMenuBar)
        notifier.post("Headstart is still running", "It keeps watching job boards from the menu bar. Click its icon for options, or to quit.")
    }

    // ---- status item -------------------------------------------------------------------------------

    private func buildStatusItem() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        let menu = NSMenu()
        menu.delegate = self
        menu.autoenablesItems = false
        statusItem.menu = menu
        updateIcon()
    }

    private func updateIcon() {
        guard let button = statusItem?.button else { return }
        let state = engine?.state ?? .starting
        let symbol: String
        switch state {
        case .running: symbol = latest == nil ? "binoculars.fill" : "binoculars.circle.fill"
        case .failed: symbol = "exclamationmark.triangle.fill"
        default: symbol = "binoculars"
        }
        let img = NSImage(systemSymbolName: symbol, accessibilityDescription: "Headstart: \(statusText())")
        img?.isTemplate = true
        button.image = img
        button.toolTip = "Headstart: \(statusText())"
    }

    private func statusText() -> String {
        guard let engine else { return "starting" }
        switch engine.state {
        case .running: return engine.phoneOn ? "watching job boards · phone access on" : "watching job boards"
        case .starting: return "starting…"
        case .restarting: return "restarting…"
        case .stopped: return "stopped"
        case .failed: return "stopped: open the log"
        }
    }

    func menuNeedsUpdate(_ menu: NSMenu) {
        menu.removeAllItems()
        @discardableResult
        func item(_ title: String, _ action: Selector?, key: String = "", on: Bool? = nil, enabled: Bool = true) -> NSMenuItem {
            let i = NSMenuItem(title: title, action: action, keyEquivalent: key)
            i.target = self
            i.isEnabled = enabled
            if let on { i.state = on ? .on : .off }
            menu.addItem(i)
            return i
        }
        item("Open Headstart", #selector(openWindow(_:)))
        item(statusText().prefix(1).uppercased() + statusText().dropFirst(), nil, enabled: false)
        if let latest {
            item("Update available: \(latest.version)…", #selector(openUpdate(_:)))
        }
        menu.addItem(.separator())
        item("Phone access", #selector(togglePhone(_:)), on: engine.phoneOn, enabled: engine.state == .running)
        item("Keep awake while plugged in", #selector(toggleAwake(_:)), on: defaults.bool(forKey: Pref.keepAwake))
        item("Start at login", #selector(toggleLogin(_:)), on: LoginItem.isOn)
        item("Check for updates", #selector(toggleUpdates(_:)), on: defaults.bool(forKey: Pref.updateCheck))
        menu.addItem(.separator())
        item("Restart engine", #selector(restartEngine(_:)))
        item("Open data folder", #selector(openDataFolder(_:)))
        item("Open log", #selector(openLog(_:)))
        menu.addItem(.separator())
        item("About Headstart", #selector(about(_:)))
        item("Uninstall Headstart…", #selector(uninstall(_:)))
        item("Quit Headstart", #selector(confirmQuit(_:)))
    }

    // ---- switches ----------------------------------------------------------------------------------

    @objc private func togglePhone(_ sender: Any?) {
        let turningOn = !engine.phoneOn
        if turningOn {
            let r = Alerts.show("Turn on phone access?",
                                "Phone access lets your phone open Headstart's dashboard over your home Wi-Fi.\n\n"
                                + "• Your phone signs in with the dashboard password.\n"
                                + "• If the macOS firewall is on, macOS asks once whether headstart-engine may accept "
                                + "incoming connections: click Allow.\n"
                                + "• Traffic on your home network is not encrypted. Do not use it on café or hotel "
                                + "Wi-Fi. For use away from home, Tailscale is the safer choice (see the guide).",
                                buttons: ["Turn On", "Cancel"])
            guard r == 0 else { return }
        }
        engine.request("set_phone", fields: ["on": turningOn]) { [weak self] reply in
            guard let self else { return }
            guard case let .reply(_, true, fields)? = reply else {
                onRunLoop {
                    Alerts.show("Phone access did not change", "Headstart did not answer. Try again after it has started.",
                                style: .warning)
                }
                return
            }
            self.engine.restart()
            if turningOn {
                let details = "\(fields["url"] ?? "")\n\nPassword: \(fields["password"] ?? "(see Settings)")"
                onRunLoop {
                    Alerts.show("Phone access is on",
                                "On your phone, on the same Wi-Fi, open this address and sign in with the dashboard password:",
                                accessory: Alerts.selectable(details))
                }
            }
        }
    }

    @objc private func toggleAwake(_ sender: Any?) {
        defaults.set(!defaults.bool(forKey: Pref.keepAwake), forKey: Pref.keepAwake)
        updateAwake()
    }

    private func updateAwake() {
        let on = defaults.bool(forKey: Pref.keepAwake) && !quitting
            && [.running, .starting, .restarting].contains(engine?.state ?? .stopped)
        awake.set(on)
    }

    @objc private func toggleLogin(_ sender: Any?) {
        if let problem = LoginItem.set(!LoginItem.isOn) {
            let r = Alerts.show("Start at login", problem, buttons: ["Open Login Items", "OK"])
            if r == 0 { LoginItem.openSettings() }
        }
    }

    @objc private func toggleUpdates(_ sender: Any?) {
        defaults.set(!defaults.bool(forKey: Pref.updateCheck), forKey: Pref.updateCheck)
        if !defaults.bool(forKey: Pref.updateCheck) {
            latest = nil
            updateIcon()
        }
    }

    // ---- updates (inform only: nothing is downloaded or run) -----------------------------------------

    private func scheduleUpdateChecks() {
        guard !AppPaths.testMode else { return }
        DispatchQueue.main.asyncAfter(deadline: .now() + 90) { [weak self] in self?.checkForUpdate() }
        updateTimer = Timer.scheduledTimer(withTimeInterval: 24 * 3600, repeats: true) { [weak self] _ in
            self?.checkForUpdate()
        }
    }

    private func checkForUpdate() {
        guard defaults.bool(forKey: Pref.updateCheck), !BuildInfo.repo.isEmpty, engine.state == .running else { return }
        engine.request("check_updates", timeout: 60) { [weak self] reply in
            guard let self, case let .reply(_, true, fields)? = reply else { return }
            let found = EngineEvent.nested(fields["found"] ?? "")
            guard let v = found["version"], let url = found["url"], Releases.isNewer(v, than: BuildInfo.version),
                  Releases.pageOK(url, repo: BuildInfo.repo) else { return }
            let isNew = self.latest?.version != v
            self.latest = (v, url)
            self.updateIcon()
            if isNew { self.notifier.post("Headstart update available", "Version \(v) is out. Open it from the menu-bar icon.") }
        }
    }

    @objc private func openUpdate(_ sender: Any?) {
        guard let latest, Releases.pageOK(latest.url, repo: BuildInfo.repo), let url = URL(string: latest.url) else { return }
        NSWorkspace.shared.open(url)
    }

    // ---- other menu items --------------------------------------------------------------------------

    @objc private func restartEngine(_ sender: Any?) {
        Log.info("restart requested from the menu")
        engine.restart()
    }

    @objc private func openDataFolder(_ sender: Any?) { NSWorkspace.shared.open(AppPaths.home) }

    @objc private func openLog(_ sender: Any?) {
        let log = AppPaths.engineLog
        if FileManager.default.fileExists(atPath: log.path) {
            NSWorkspace.shared.open([log], withApplicationAt: URL(fileURLWithPath: "/System/Applications/TextEdit.app"),
                                    configuration: NSWorkspace.OpenConfiguration())
        } else {
            NSWorkspace.shared.open(AppPaths.data)
        }
    }

    @objc func about(_ sender: Any?) {
        let repo = BuildInfo.repo.isEmpty ? "" : "\nhttps://github.com/\(BuildInfo.repo)"
        let text = """
        Your data: \(AppPaths.home.path)
        Log: \(AppPaths.engineLog.path)\(repo)

        Headstart never submits an application, never signs in anywhere for you, and sends your documents only to the AI you connected.
        """
        NSApp.activate(ignoringOtherApps: true)
        NSApp.orderFrontStandardAboutPanel(options: [
            .credits: NSAttributedString(string: text, attributes: [.font: NSFont.systemFont(ofSize: 11),
                                                                   .foregroundColor: NSColor.labelColor]),
            .applicationVersion: BuildInfo.version,
            .version: BuildInfo.commit.isEmpty ? "" : String(BuildInfo.commit.prefix(12)),
        ])
    }

    // ---- quitting and uninstalling -------------------------------------------------------------------

    @objc func confirmQuit(_ sender: Any?) {
        if !defaults.bool(forKey: Pref.quitWithoutAsking) {
            let a = NSAlert()
            a.messageText = "Quit Headstart?"
            a.informativeText = "Job watching stops until you open Headstart again. To keep watching, close the "
                + "window instead (⌘W): Headstart stays in the menu bar."
            a.addButton(withTitle: "Quit")
            a.addButton(withTitle: "Cancel")
            a.showsSuppressionButton = true
            a.suppressionButton?.title = "Don't ask again"
            NSApp.activate(ignoringOtherApps: true)
            guard a.runModal() == .alertFirstButtonReturn else { return }
            if a.suppressionButton?.state == .on { defaults.set(true, forKey: Pref.quitWithoutAsking) }
        }
        NSApp.terminate(nil)
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard let engine, !quitting else { return quitting ? .terminateLater : .terminateNow }
        quitting = true
        updateAwake()
        Log.info("quitting")
        engine.stop {
            NSApp.reply(toApplicationShouldTerminate: true)
        }
        return .terminateLater
    }

    func applicationWillTerminate(_ notification: Notification) {
        awake.set(false)
    }

    @objc private func uninstall(_ sender: Any?) {
        let a = NSAlert()
        a.messageText = "Uninstall Headstart?"
        a.informativeText = "This stops Headstart, removes it from Login Items and moves the app to the Trash."
        a.alertStyle = .warning
        let box = NSButton(checkboxWithTitle: "Also delete my Headstart data (settings, career bank, applications, "
                           + "database). It goes to the Trash; saved keys and passwords cannot be recovered.",
                           target: nil, action: nil)
        box.state = .off
        box.frame = NSRect(x: 0, y: 0, width: 360, height: 48)
        (box.cell as? NSButtonCell)?.wraps = true
        a.accessoryView = box
        a.addButton(withTitle: "Uninstall")
        a.addButton(withTitle: "Cancel")
        NSApp.activate(ignoringOtherApps: true)
        guard a.runModal() == .alertFirstButtonReturn else { return }
        let deleteData = box.state == .on
        Log.info("uninstalling (delete data: \(deleteData))")
        quitting = true
        updateAwake()
        engine.stop { [weak self] in
            onRunLoop { self?.finishUninstall(deleteData: deleteData) }
        }
    }

    private func finishUninstall(deleteData: Bool) {
        _ = LoginItem.set(false)
        let fm = FileManager.default
        var problems: [String] = []
        if deleteData {
            var targets = [AppPaths.home]
            let lib = fm.urls(for: .libraryDirectory, in: .userDomainMask).first!
            for sub in ["WebKit/\(AppPaths.bundleID)", "Caches/\(AppPaths.bundleID)", "HTTPStorages/\(AppPaths.bundleID)",
                        "Preferences/\(AppPaths.bundleID).plist", "Saved Application State/\(AppPaths.bundleID).savedState"] {
                targets.append(lib.appendingPathComponent(sub))
            }
            for t in targets where fm.fileExists(atPath: t.path) {
                do { try fm.trashItem(at: t, resultingItemURL: nil) } catch { problems.append(t.path) }
            }
            if !SettingsKey(service: AppPaths.keychainService).delete() { problems.append("the Keychain item") }
        }
        let app = Bundle.main.bundleURL
        do {
            try fm.trashItem(at: app, resultingItemURL: nil)
        } catch {
            problems.append(app.path)
        }
        if !problems.isEmpty {
            Alerts.show("Headstart is mostly uninstalled",
                        "These could not be moved to the Trash; you can remove them yourself:\n" + problems.joined(separator: "\n"),
                        style: .warning)
        }
        exit(0)
    }

    // ---- main menu (shown while the window is open) ---------------------------------------------------

    private func buildMainMenu() {
        let main = NSMenu()
        func sub(_ title: String, _ items: [NSMenuItem]) {
            let holder = NSMenuItem(title: title, action: nil, keyEquivalent: "")
            let m = NSMenu(title: title)
            items.forEach { m.addItem($0) }
            holder.submenu = m
            main.addItem(holder)
        }
        func mi(_ t: String, _ a: Selector?, _ k: String = "", mods: NSEvent.ModifierFlags = .command, target: AnyObject? = nil) -> NSMenuItem {
            let i = NSMenuItem(title: t, action: a, keyEquivalent: k)
            i.keyEquivalentModifierMask = mods
            i.target = target
            return i
        }
        sub("Headstart", [
            mi("About Headstart", #selector(about(_:)), target: self),
            .separator(),
            mi("Hide Headstart", #selector(NSApplication.hide(_:)), "h"),
            mi("Hide Others", #selector(NSApplication.hideOtherApplications(_:)), "h", mods: [.command, .option]),
            mi("Show All", #selector(NSApplication.unhideAllApplications(_:))),
            .separator(),
            mi("Quit Headstart", #selector(confirmQuit(_:)), "q", target: self),
        ])
        sub("Edit", [
            mi("Undo", Selector(("undo:")), "z"),
            mi("Redo", Selector(("redo:")), "z", mods: [.command, .shift]),
            .separator(),
            mi("Cut", #selector(NSText.cut(_:)), "x"),
            mi("Copy", #selector(NSText.copy(_:)), "c"),
            mi("Paste", #selector(NSText.paste(_:)), "v"),
            mi("Select All", #selector(NSText.selectAll(_:)), "a"),
        ])
        sub("View", [
            mi("Reload Page", #selector(DashboardWindow.reloadPage(_:)), "r"),
            .separator(),
            mi("Actual Size", #selector(DashboardWindow.actualSize(_:)), "0"),
            mi("Zoom In", #selector(DashboardWindow.zoomIn(_:)), "+"),
            mi("Zoom Out", #selector(DashboardWindow.zoomOut(_:)), "-"),
            .separator(),
            mi("Enter Full Screen", #selector(NSWindow.toggleFullScreen(_:)), "f", mods: [.command, .control]),
        ])
        sub("Window", [
            mi("Minimize", #selector(NSWindow.performMiniaturize(_:)), "m"),
            mi("Close", #selector(NSWindow.performClose(_:)), "w"),
        ])
        NSApp.mainMenu = main
        // The view items act on the window object, which is not in the responder chain: point them at it once
        // it exists.
        DispatchQueue.main.async { [weak self] in
            guard let self, let view = main.item(withTitle: "View")?.submenu else { return }
            for i in view.items where i.action != #selector(NSWindow.toggleFullScreen(_:)) { i.target = self.window }
        }
    }
}

/// Runs `body` from the main run loop rather than inside a main-queue callback. AppKit's nested loops
/// (alerts, "wait for the engine to stop" while quitting) cannot service the main dispatch queue while it is
/// already running a block, so anything that opens one must start here, or the engine supervisor (whose
/// events arrive on the main queue) would stall until it closed.
func onRunLoop(_ body: @escaping () -> Void) {
    RunLoop.main.perform(inModes: [.default, .modalPanel, .eventTracking], block: body)
}

private extension CharacterSet {
    static let urlQueryValueAllowed: CharacterSet = {
        var s = CharacterSet.alphanumerics
        s.insert(charactersIn: "-._~")
        return s
    }()
}
