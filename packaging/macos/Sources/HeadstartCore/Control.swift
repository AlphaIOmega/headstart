import Foundation

/// The app's side of the control pipes (see headstart/desktop/control.py for the engine's side).
public enum Control {
    public static let maxLine = 64 * 1024

    /// The first line the engine reads: the Keychain settings key, or null when the Keychain refused.
    public static func keyLine(_ hexKey: String?) -> Data {
        let obj: [String: Any] = ["key": hexKey.map { $0 as Any } ?? NSNull()]
        return line(obj)
    }

    public static func commandLine(_ cmd: String, id: Int? = nil, fields: [String: Any] = [:]) -> Data {
        var obj = fields
        obj["cmd"] = cmd
        if let id { obj["id"] = id }
        return line(obj)
    }

    static func line(_ obj: [String: Any]) -> Data {
        var d = (try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys])) ?? Data("{}".utf8)
        d.append(0x0A)
        return d
    }
}

/// An event from the engine.
public enum EngineEvent: Equatable {
    case listening(port: Int, instance: String, version: String, phone: Bool, publicURL: String)
    case reply(id: Int, ok: Bool, fields: [String: String])
    case stopping
    case unknown(String)

    /// nil for a line that is not a JSON object with a string "event" (it is dropped and logged).
    public static func parse(_ line: Data) -> EngineEvent? {
        guard line.count <= Control.maxLine,
              let obj = (try? JSONSerialization.jsonObject(with: line)) as? [String: Any],
              let event = obj["event"] as? String else { return nil }
        switch event {
        case "listening":
            guard let port = intValue(obj["port"]), (1...65535).contains(port),
                  let instance = obj["instance"] as? String, !instance.isEmpty else { return nil }
            return .listening(port: port, instance: instance, version: obj["version"] as? String ?? "",
                              phone: obj["phone"] as? Bool ?? false, publicURL: obj["public_url"] as? String ?? "")
        case "reply":
            guard let id = intValue(obj["id"]) else { return nil }
            var fields: [String: String] = [:]
            for (k, v) in obj where !["event", "id", "ok"].contains(k) {
                fields[k] = flatten(v)
            }
            return .reply(id: id, ok: obj["ok"] as? Bool ?? false, fields: fields)
        case "stopping":
            return .stopping
        default:
            return .unknown(String(event.prefix(40)))
        }
    }

    /// JSON numbers arrive as NSNumber; a Bool is an NSNumber too and must not count as an int.
    static func intValue(_ v: Any?) -> Int? {
        guard let n = v as? NSNumber, CFGetTypeID(n) != CFBooleanGetTypeID() else { return nil }
        let d = n.doubleValue
        guard d == d.rounded(), abs(d) < 1e15 else { return nil }
        return n.intValue
    }

    /// Reply fields as strings: nested objects (an update's {"version", "url"}) become "key=value" pairs
    /// joined by newlines, which the caller reads with `nested`.
    static func flatten(_ v: Any) -> String {
        switch v {
        case let s as String: return s
        case is NSNull: return ""
        case let n as NSNumber: return CFGetTypeID(n) == CFBooleanGetTypeID() ? (n.boolValue ? "true" : "false") : n.stringValue
        case let d as [String: Any]:
            return d.keys.sorted().map { "\($0)=\(flatten(d[$0]!).replacingOccurrences(of: "\n", with: " "))" }
                .joined(separator: "\n")
        default: return ""
        }
    }

    public static func nested(_ flat: String) -> [String: String] {
        var out: [String: String] = [:]
        for line in flat.split(separator: "\n") {
            guard let eq = line.firstIndex(of: "=") else { continue }
            out[String(line[..<eq])] = String(line[line.index(after: eq)...])
        }
        return out
    }
}

/// Splits bytes from a pipe into lines. A line longer than Control.maxLine is dropped whole (reported as
/// one `oversized` count) without being buffered beyond the limit.
public struct LineBuffer {
    private var buf = Data()
    private var discarding = false
    public private(set) var oversized = 0

    public init() {}

    public mutating func feed(_ chunk: Data) -> [Data] {
        var lines: [Data] = []
        var rest = chunk[...]
        while let nl = rest.firstIndex(of: 0x0A) {
            let piece = rest[rest.startIndex..<nl]
            rest = rest[rest.index(after: nl)...]
            if discarding {
                discarding = false
                continue
            }
            if buf.count + piece.count > Control.maxLine {
                buf.removeAll()
                oversized += 1
                continue
            }
            buf.append(contentsOf: piece)
            lines.append(buf)
            buf = Data()
        }
        if discarding { return lines }
        if buf.count + rest.count > Control.maxLine {
            buf.removeAll()
            discarding = true
            oversized += 1
        } else {
            buf.append(contentsOf: rest)
        }
        return lines
    }
}
