import CryptoKit
import Foundation

/// HMAC-SHA256 integrity seal for sensitive user-configured network endpoints
/// persisted in `UserDefaults`. Prevents external `defaults write` tampering
/// from silently redirecting traffic to an unauthorized brain or API gateway.
public enum EndpointIntegrity {
    public static let defaultsKey = "endpointIntegrityHMAC"
    /// Independent one-time marker set once this installation has sealed endpoints with HMAC.
    /// Prevents a local attacker from deleting the Keychain key and signature to re-enter
    /// pre-HMAC legacy migration.
    public static let sealedMarkerKey = "endpointIntegritySealed"

    public static func writeSealedMarker(to url: URL) {
        let fm = FileManager.default
        let dir = url.deletingLastPathComponent()
        try? fm.createDirectory(at: dir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        if let _ = try? Data("v1\n".utf8).write(to: url, options: .atomic) {
            try? fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
        }
    }

    public static func canonicalData(
        brainURL: String,
        localModelBaseURL: String,
        customBaseURLs: [String: String],
        autoStartBrain: Bool
    ) -> Data {
        var lines: [String] = [
            "v1",
            "autoStartBrain=\(autoStartBrain ? "1" : "0")",
            "brainURL=\(brainURL)",
            "localModelBaseURL=\(localModelBaseURL)",
        ]
        for key in customBaseURLs.keys.sorted() {
            lines.append("custom.\(key)=\(customBaseURLs[key] ?? "")")
        }
        return Data(lines.joined(separator: "\n").utf8)
    }

    public static func seal(
        brainURL: String,
        localModelBaseURL: String,
        customBaseURLs: [String: String],
        autoStartBrain: Bool,
        key: Data
    ) -> String {
        let payload = canonicalData(
            brainURL: brainURL,
            localModelBaseURL: localModelBaseURL,
            customBaseURLs: customBaseURLs,
            autoStartBrain: autoStartBrain
        )
        let mac = HMAC<SHA256>.authenticationCode(for: payload, using: SymmetricKey(data: key))
        return mac.map { String(format: "%02x", $0) }.joined()
    }

    public static func verify(
        signature: String?,
        brainURL: String,
        localModelBaseURL: String,
        customBaseURLs: [String: String],
        autoStartBrain: Bool,
        key: Data
    ) -> Bool {
        guard let signature, let macBytes = hexData(signature), macBytes.count == 32 else {
            return false
        }
        let payload = canonicalData(
            brainURL: brainURL,
            localModelBaseURL: localModelBaseURL,
            customBaseURLs: customBaseURLs,
            autoStartBrain: autoStartBrain
        )
        return HMAC<SHA256>.isValidAuthenticationCode(
            macBytes,
            authenticating: payload,
            using: SymmetricKey(data: key)
        )
    }

    /// True when any endpoint setting diverges from local loopback defaults.
    public static func hasNonDefaultEndpoints(
        brainURL: String,
        localModelBaseURL: String,
        customBaseURLs: [String: String],
        autoStartBrain: Bool
    ) -> Bool {
        if !autoStartBrain { return true }
        let trimmedBrain = brainURL.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmedBrain.isEmpty,
           trimmedBrain != StarDive.defaultBrainURL,
           BrainLaunch.localEndpoint(trimmedBrain) == nil {
            return true
        }
        if Disclosure.localServer(baseURL: localModelBaseURL) != nil {
            return true
        }
        if customBaseURLs.values.contains(where: { !$0.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }) {
            return true
        }
        return false
    }

    private static func hexData(_ hex: String) -> Data? {
        let chars = Array(hex.utf8)
        guard chars.count % 2 == 0 else { return nil }
        var bytes = Data(capacity: chars.count / 2)
        var i = 0
        while i < chars.count {
            guard let hi = hexNibble(chars[i]), let lo = hexNibble(chars[i + 1]) else { return nil }
            bytes.append((hi << 4) | lo)
            i += 2
        }
        return bytes
    }

    private static func hexNibble(_ byte: UInt8) -> UInt8? {
        switch byte {
        case 48...57: return byte - 48
        case 65...70: return byte - 55
        case 97...102: return byte - 87
        default: return nil
        }
    }
}
