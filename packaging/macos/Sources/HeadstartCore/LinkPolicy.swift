import Foundation

/// What the window does with a URL it is asked to load (design section 3).
public enum LinkDecision: Equatable {
    /// Load it in the window: the engine's own dashboard, or the blank start page.
    case allow
    /// Open it in the person's default browser (or mail app) instead.
    case external(URL)
    /// Refuse it: any other scheme, credentials in the URL, or something unparsable.
    case refuse
}

public enum LinkPolicy {
    /// - Parameters:
    ///   - url: the URL a link, redirect, form or script wants to load.
    ///   - dashboardPort: the port of the engine this app started, or nil before it is running.
    public static func decide(_ url: URL, dashboardPort: Int?) -> LinkDecision {
        guard let parts = URLComponents(url: url, resolvingAgainstBaseURL: false),
              let scheme = parts.scheme?.lowercased() else { return .refuse }
        if scheme == "about" {
            return url.absoluteString == "about:blank" ? .allow : .refuse
        }
        if scheme == "mailto" {
            return parts.path.isEmpty ? .refuse : .external(url)
        }
        guard scheme == "http" || scheme == "https" else { return .refuse }
        // user:password@host is how look-alike links hide their real host; nothing legitimate here uses it.
        if parts.user != nil || parts.password != nil { return .refuse }
        guard let host = parts.host?.lowercased(), !host.isEmpty else { return .refuse }
        if scheme == "http", host == "127.0.0.1", let port = dashboardPort, parts.port == port {
            return .allow
        }
        return .external(url)
    }

    /// The dashboard's base URL for a port.
    public static func dashboardURL(port: Int, path: String = "/") -> URL? {
        URL(string: "http://127.0.0.1:\(port)\(path)")
    }
}

/// Decides whether a release page may be opened from the menu (mirrors headstart/desktop/updates.py).
public enum Releases {
    public static func parseVersion(_ text: String) -> (Int, Int, Int)? {
        var t = text.trimmingCharacters(in: .whitespaces)
        if t.hasPrefix("v") { t.removeFirst() }
        let parts = t.split(separator: ".", omittingEmptySubsequences: false)
        guard parts.count == 3 else { return nil }
        var nums: [Int] = []
        for p in parts {
            guard !p.isEmpty, p.allSatisfy({ $0.isASCII && $0.isNumber }), let n = Int(p) else { return nil }
            nums.append(n)
        }
        return (nums[0], nums[1], nums[2])
    }

    public static func isNewer(_ candidate: String, than current: String) -> Bool {
        guard let a = parseVersion(candidate), let b = parseVersion(current) else { return false }
        return a > b
    }

    /// Only a page under this repository's Releases on github.com.
    public static func pageOK(_ url: String, repo: String) -> Bool {
        guard !repo.isEmpty, url.hasPrefix("https://github.com/\(repo)/releases/") else { return false }
        let forbidden = CharacterSet(charactersIn: "\r\n\t \\\"'<>")
        return url.rangeOfCharacter(from: forbidden) == nil && URL(string: url) != nil
    }
}

/// Where the app is running from (design section 1, step 5).
public enum AppLocation: Equatable {
    case applications
    case translocated      // macOS runs a quarantined app from a hidden read-only copy
    case diskImage         // straight from the mounted .dmg
    case elsewhere

    public static func classify(bundlePath: String, home: String) -> AppLocation {
        if bundlePath.contains("/AppTranslocation/") { return .translocated }
        if bundlePath.hasPrefix("/Volumes/") { return .diskImage }
        if bundlePath.hasPrefix("/Applications/") || bundlePath.hasPrefix(home + "/Applications/") {
            return .applications
        }
        return .elsewhere
    }
}

/// Delays between engine restarts: base, 2x, 4x … up to cap. `maxCrashes` inside `window` seconds means give
/// up (nil) until reset(). Same rule as headstart/desktop/supervisor.py's Backoff.
public final class Backoff {
    public let base: Double, cap: Double, window: Double, maxCrashes: Int
    private var crashes: [Double] = []
    private let clock: () -> Double

    public init(base: Double = 2, cap: Double = 300, window: Double = 600, maxCrashes: Int = 5,
                clock: @escaping () -> Double = { ProcessInfo.processInfo.systemUptime }) {
        self.base = base; self.cap = cap; self.window = window; self.maxCrashes = maxCrashes; self.clock = clock
    }

    public func recordCrash() -> Double? {
        let now = clock()
        crashes.append(now)
        crashes.removeAll { now - $0 > window }
        if crashes.count >= maxCrashes { return nil }
        return min(cap, base * pow(2, Double(crashes.count - 1)))
    }

    public func reset() { crashes.removeAll() }
}
