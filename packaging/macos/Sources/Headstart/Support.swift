import AppKit
import Foundation

/// Where the app keeps things, and the overrides the build machine's tests use.
enum AppPaths {
    static let bundleID = Bundle.main.bundleIdentifier ?? "io.github.alphaiomega.headstart"

    /// True when HEADSTART_HOME points the app at a scratch folder (the build machine's end-to-end test).
    static var testMode: Bool { ProcessInfo.processInfo.environment["HEADSTART_HOME"]?.isEmpty == false }

    /// ~/Library/Application Support/Headstart, or HEADSTART_HOME.
    static let home: URL = {
        if let h = ProcessInfo.processInfo.environment["HEADSTART_HOME"], !h.isEmpty {
            return URL(fileURLWithPath: h, isDirectory: true)
        }
        let base = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first
            ?? URL(fileURLWithPath: NSHomeDirectory() + "/Library/Application Support", isDirectory: true)
        return base.appendingPathComponent("Headstart", isDirectory: true)
    }()

    static var data: URL { home.appendingPathComponent("data", isDirectory: true) }
    static var engineLog: URL { data.appendingPathComponent("headstart.log") }
    static var appLog: URL { data.appendingPathComponent("app.log") }
    static var engineStderr: URL { data.appendingPathComponent("engine-output.log") }
    static var lockFile: URL { data.appendingPathComponent("app.lock") }

    static var keychainService: String {
        let env = ProcessInfo.processInfo.environment["HEADSTART_KEYCHAIN_SERVICE"] ?? ""
        return env.isEmpty ? "Headstart settings key" : env
    }

    static var engineExecutable: URL {
        #if DEBUG
        if let p = ProcessInfo.processInfo.environment["HEADSTART_ENGINE"], !p.isEmpty {
            return URL(fileURLWithPath: p)
        }
        #endif
        return Bundle.main.resourceURL!.appendingPathComponent("engine/headstart-engine")
    }

    static func prepare() throws {
        let fm = FileManager.default
        try fm.createDirectory(at: data, withIntermediateDirectories: true,
                               attributes: [.posixPermissions: 0o700])
        try? fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: home.path)
    }

    static var defaults: UserDefaults {
        testMode ? (UserDefaults(suiteName: bundleID + ".test") ?? .standard) : .standard
    }
}

enum BuildInfo {
    static var version: String { Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "0.0.0" }
    static var repo: String { Bundle.main.object(forInfoDictionaryKey: "HSRepository") as? String ?? "" }
    static var commit: String { Bundle.main.object(forInfoDictionaryKey: "HSCommit") as? String ?? "" }
}

/// The app's own log (data/app.log), kept under about 1 MB. Never given secret values.
enum Log {
    private static let queue = DispatchQueue(label: "headstart.log")
    private static let formatter: DateFormatter = {
        let f = DateFormatter()
        f.dateFormat = "MM-dd HH:mm:ss"
        f.locale = Locale(identifier: "en_US_POSIX")
        return f
    }()

    static func info(_ message: String) { write("INFO   ", message) }
    static func warn(_ message: String) { write("WARNING", message) }
    static func error(_ message: String) { write("ERROR  ", message) }

    private static func write(_ level: String, _ message: String) {
        let line = "\(formatter.string(from: Date())) \(level) app  \(message)\n"
        queue.async {
            let url = AppPaths.appLog
            let fm = FileManager.default
            if let size = (try? fm.attributesOfItem(atPath: url.path))?[.size] as? Int, size > 1_000_000 {
                let old = url.deletingLastPathComponent().appendingPathComponent("app.log.1")
                try? fm.removeItem(at: old)
                try? fm.moveItem(at: url, to: old)
            }
            if !fm.fileExists(atPath: url.path) {
                fm.createFile(atPath: url.path, contents: nil, attributes: [.posixPermissions: 0o600])
            }
            guard let h = try? FileHandle(forWritingTo: url) else { return }
            defer { try? h.close() }
            _ = try? h.seekToEnd()
            try? h.write(contentsOf: Data(line.utf8))
        }
    }
}

/// Small helpers for alerts.
enum Alerts {
    @discardableResult
    static func show(_ title: String, _ text: String, buttons: [String] = ["OK"], style: NSAlert.Style = .informational,
                     accessory: NSView? = nil) -> Int {
        let a = NSAlert()
        a.messageText = title
        a.informativeText = text
        a.alertStyle = style
        for b in buttons { a.addButton(withTitle: b) }
        a.accessoryView = accessory
        NSApp.activate(ignoringOtherApps: true)
        let r = a.runModal()
        return r.rawValue - NSApplication.ModalResponse.alertFirstButtonReturn.rawValue
    }

    /// A selectable, copyable block of text for an alert (phone address and password).
    static func selectable(_ text: String, width: CGFloat = 320) -> NSView {
        let f = NSTextField(wrappingLabelWithString: text)
        f.isSelectable = true
        f.font = .monospacedSystemFont(ofSize: NSFont.systemFontSize, weight: .regular)
        f.frame = NSRect(x: 0, y: 0, width: width, height: 60)
        f.sizeToFit()
        f.frame.size.width = max(width, f.frame.width)
        return f
    }
}
