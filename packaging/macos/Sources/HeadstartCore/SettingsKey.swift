import Foundation
import Security

/// The 256-bit settings key that seals the secrets in config.yaml (design section 6), kept as a
/// generic-password item in the person's login Keychain. The item's access list is the app that created it,
/// so only Headstart reads it without macOS asking first.
public struct SettingsKey {
    public let service: String
    public let account: String

    public init(service: String = "Headstart settings key", account: String = "v1") {
        self.service = service
        self.account = account
    }

    public enum Failure: Error, Equatable {
        case keychain(OSStatus)
        case malformed
        case randomness
    }

    /// The key as 64 lowercase hex characters, creating it on first use.
    public func loadOrCreate() -> Result<String, Failure> {
        switch read() {
        case .success(let hex): return .success(hex)
        case .failure(.keychain(errSecItemNotFound)): break
        case .failure(let e): return .failure(e)
        }
        guard let hex = Self.newKeyHex() else { return .failure(.randomness) }
        let add: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecAttrLabel as String: service,
            kSecAttrDescription as String: "Seals Headstart's saved API keys and passwords",
            kSecValueData as String: Data(hex.utf8),
            // Readable only after the person has unlocked the Mac once since it started, and never synced
            // or restored to another device.
            kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
        ]
        let status = SecItemAdd(add as CFDictionary, nil)
        if status == errSecDuplicateItem { return read() }       // another copy created it a moment ago
        guard status == errSecSuccess else { return .failure(.keychain(status)) }
        return .success(hex)
    }

    public func read() -> Result<String, Failure> {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecReturnData as String: true,
            kSecMatchLimit as String: kSecMatchLimitOne,
        ]
        var out: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &out)
        guard status == errSecSuccess else { return .failure(.keychain(status)) }
        guard let data = out as? Data, let hex = String(data: data, encoding: .utf8), Self.isKeyHex(hex) else {
            return .failure(.malformed)
        }
        return .success(hex)
    }

    /// Removes the item (Uninstall, when the person also deletes their data). Missing counts as removed.
    @discardableResult
    public func delete() -> Bool {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
        ]
        let status = SecItemDelete(query as CFDictionary)
        return status == errSecSuccess || status == errSecItemNotFound
    }

    public static func newKeyHex() -> String? {
        var bytes = [UInt8](repeating: 0, count: 32)
        guard SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes) == errSecSuccess else { return nil }
        defer { _ = bytes.withUnsafeMutableBytes { memset_s($0.baseAddress, 32, 0, 32) } }
        return bytes.map { String(format: "%02x", $0) }.joined()
    }

    public static func isKeyHex(_ s: String) -> Bool {
        s.utf8.count == 64 && s.utf8.allSatisfy { (48...57).contains($0) || (97...102).contains($0) }
    }

    public static func describe(_ f: Failure) -> String {
        switch f {
        case .keychain(let status):
            let text = (SecCopyErrorMessageString(status, nil) as String?) ?? "error \(status)"
            return "the Keychain said: \(text)"
        case .malformed: return "the Keychain item is not a Headstart key"
        case .randomness: return "macOS could not make a random key"
        }
    }
}
