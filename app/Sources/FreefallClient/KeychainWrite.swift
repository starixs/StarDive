import Foundation
import FreefallCore
import LocalAuthentication
import Security

public enum KeychainWrite {
    public struct SaveResult: Equatable, Sendable {
        public let ok: Bool
        public let operation: String
        public let status: OSStatus

        public init(ok: Bool, operation: String, status: OSStatus) {
            self.ok = ok
            self.operation = operation
            self.status = status
        }
    }

    /// Error codes from `SecItemUpdate` where a legacy file-based login Keychain entry
    /// (e.g. different code-signing ACL or `kSecAttrAccessible` migration to
    /// `ThisDeviceOnly`) cannot be updated in place and must fall back to delete + add.
    public static let updateFallbackStatuses: Set<OSStatus> = [
        errSecItemNotFound,
        errSecAuthFailed,
        errSecInteractionNotAllowed,
        errSecParam,
    ]

    /// Prefers in-place `SecItemUpdate`. Falls back to `SecItemAdd` directly on
    /// `errSecItemNotFound`, or `SecItemDelete` + `SecItemAdd` (when `delete` is
    /// provided) on legacy ACL / accessibility-migration errors (`errSecAuthFailed`,
    /// `errSecInteractionNotAllowed`, `errSecParam`). Other errors fail without
    /// deleting the existing entry.
    public static func saveWithStatus(
        update: () -> OSStatus,
        delete: (() -> OSStatus)? = nil,
        insert: () -> OSStatus
    ) -> SaveResult {
        let status = update()
        if status == errSecSuccess {
            return SaveResult(ok: true, operation: "SecItemUpdate", status: status)
        }
        if status == errSecItemNotFound {
            let addStatus = insert()
            return SaveResult(ok: addStatus == errSecSuccess, operation: "SecItemAdd", status: addStatus)
        }
        if let delete, updateFallbackStatuses.contains(status) {
            let delStatus = delete()
            guard delStatus == errSecSuccess || delStatus == errSecItemNotFound else {
                return SaveResult(ok: false, operation: "SecItemDeleteFallback", status: delStatus)
            }
            let addStatus = insert()
            return SaveResult(ok: addStatus == errSecSuccess, operation: "SecItemAddFallback", status: addStatus)
        }
        return SaveResult(ok: false, operation: "SecItemUpdate", status: status)
    }

    public static func save(
        update: () -> OSStatus,
        delete: (() -> OSStatus)? = nil,
        insert: () -> OSStatus
    ) -> Bool {
        saveWithStatus(update: update, delete: delete, insert: insert).ok
    }

    /// Legacy helper retained for callers/tests checking delete-then-insert behavior.
    public static func replace(delete: () -> OSStatus, insert: () -> OSStatus) -> Bool {
        let removed = delete()
        guard removed == errSecSuccess || removed == errSecItemNotFound else { return false }
        return insert() == errSecSuccess
    }
}

/// API keys live in the login Keychain as generic passwords (service
/// `com.starixs.StarDive`, account = the env var name). They are never read back
/// into the UI, only "Saved in Keychain", and never written to files.
/// `FREEFALL_KEYCHAIN_SERVICE` points tests at a throwaway service.
public enum KeychainStore {
    public enum ReadResult: Equatable, Sendable {
        case found(String)
        case notFound
        case error(OSStatus)
    }

    public static var service = ProcessInfo.processInfo.environment["FREEFALL_KEYCHAIN_SERVICE"] ?? "com.starixs.StarDive"
    private static let statusLock = NSLock()
    /// Serializes Keychain read/save/replace/delete operations within the app process so
    /// concurrent `AppState`, `whoami`, and `RaixisSessionSyncServer` calls never race
    /// across legacy delete+add fallbacks.
    private static let ioLock = NSRecursiveLock()
    private static var _lastStatus: OSStatus = errSecSuccess
    public static var lastStatus: OSStatus { statusLock.withLock { _lastStatus } }
    static var logger: ClientLogStore = .shared

    static func recordStatus(_ status: OSStatus, operation: String, ignoreNotFound: Bool = false) {
        statusLock.withLock { _lastStatus = status }
        guard status != errSecSuccess else { return }
        if ignoreNotFound && status == errSecItemNotFound { return }
        // Log ONLY operation name and numeric OSStatus — never keys, values, or account secrets.
        logger.log(.keychain, level: .error, "keychain op=\(operation) status=\(status)")
    }

    @discardableResult
    public static func saveWithStatus(_ value: String, account: String, replaceExisting: Bool = true) -> OSStatus {
        ioLock.withLock {
            let query: [String: Any] = [kSecClass as String: kSecClassGenericPassword,
                                        kSecAttrService as String: service, kSecAttrAccount as String: account]
            let attributes: [String: Any] = [kSecValueData as String: Data(value.utf8),
                                             kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlockedThisDeviceOnly]
            if !replaceExisting {
                // Atomic insert. Even a concurrent GUI save cannot be overwritten.
                let status = SecItemAdd(query.merging(attributes) { _, new in new } as CFDictionary, nil)
                recordStatus(status, operation: "SecItemAdd")
                return status
            }
            let result = KeychainWrite.saveWithStatus(
                update: {
                    let s = SecItemUpdate(query as CFDictionary, attributes as CFDictionary)
                    if s != errSecSuccess && s != errSecItemNotFound && KeychainWrite.updateFallbackStatuses.contains(s) {
                        recordStatus(s, operation: "SecItemUpdateFallbackTrigger")
                    }
                    return s
                },
                delete: { SecItemDelete(query as CFDictionary) },
                insert: { SecItemAdd(query.merging(attributes) { _, new in new } as CFDictionary, nil) }
            )
            recordStatus(result.status, operation: result.operation)
            return result.status
        }
    }

    @discardableResult
    public static func save(_ value: String, account: String, replaceExisting: Bool = true) -> Bool {
        saveWithStatus(value, account: account, replaceExisting: replaceExisting) == errSecSuccess
    }

    /// Reads an item while distinguishing not-found (`errSecItemNotFound`) from transient
    /// Keychain lock/authorization errors so callers never treat locked Keychain as logout.
    public static func readWithStatus(account: String) -> ReadResult {
        ioLock.withLock {
            let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
                                    kSecAttrAccount as String: account, kSecReturnData as String: true,
                                    kSecMatchLimit as String: kSecMatchLimitOne]
            var out: CFTypeRef?
            let status = SecItemCopyMatching(q as CFDictionary, &out)
            recordStatus(status, operation: "SecItemCopyMatching", ignoreNotFound: true)
            if status == errSecItemNotFound { return .notFound }
            guard status == errSecSuccess else { return .error(status) }
            guard let d = out as? Data, let value = String(data: d, encoding: .utf8) else {
                return .error(errSecDecode)
            }
            return .found(value)
        }
    }

    /// Only for handing the key to the brain process the app starts; never shown in the UI.
    public static func read(account: String) -> String? {
        if case .found(let value) = readWithStatus(account: account) { return value }
        return nil
    }

    public static func has(account: String) -> Bool {
        ioLock.withLock {
            let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
                                    kSecAttrAccount as String: account, kSecReturnAttributes as String: true]
            let status = SecItemCopyMatching(q as CFDictionary, nil)
            recordStatus(status, operation: "SecItemCopyMatching", ignoreNotFound: true)
            return status == errSecSuccess
        }
    }

    @discardableResult
    public static func delete(account: String) -> Bool {
        ioLock.withLock {
            let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
                                    kSecAttrAccount as String: account]
            let status = SecItemDelete(q as CFDictionary)
            recordStatus(status, operation: "SecItemDelete", ignoreNotFound: true)
            return status == errSecSuccess
        }
    }

    /// Idempotent delete treating both `errSecSuccess` and `errSecItemNotFound` as success.
    @discardableResult
    public static func deleteIdempotent(account: String) -> Bool {
        ioLock.withLock {
            let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
                                    kSecAttrAccount as String: account]
            let status = SecItemDelete(q as CFDictionary)
            recordStatus(status, operation: "SecItemDelete", ignoreNotFound: true)
            return status == errSecSuccess || status == errSecItemNotFound
        }
    }

    /// Atomic-first app-owned save: prefers in-place `SecItemUpdate` (no delete+add gap for
    /// already app-owned items), falling back to delete+add only on `errSecItemNotFound` or
    /// legacy ACL / accessibility migration errors, all serialized under `ioLock`.
    @discardableResult
    public static func saveAppOwned(_ value: String, account: String) -> Bool {
        saveWithStatus(value, account: account, replaceExisting: true) == errSecSuccess
    }

    /// Replaces any existing Keychain item via delete + `SecItemAdd` so items
    /// originally created by `/usr/bin/security` lose the `/usr/bin/security`
    /// ACL and are owned strictly by this signed app bundle.
    @discardableResult
    public static func replaceWithAppOwnedACL(_ value: String, account: String) -> Bool {
        ioLock.withLock {
            let query: [String: Any] = [kSecClass as String: kSecClassGenericPassword,
                                        kSecAttrService as String: service, kSecAttrAccount as String: account]
            let attributes: [String: Any] = [kSecValueData as String: Data(value.utf8),
                                             kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlockedThisDeviceOnly]
            let ok = KeychainWrite.replace(
                delete: { SecItemDelete(query as CFDictionary) },
                insert: { SecItemAdd(query.merging(attributes) { _, new in new } as CFDictionary, nil) }
            )
            recordStatus(ok ? errSecSuccess : errSecAuthFailed, operation: "SecItemReplaceAppOwned")
            return ok
        }
    }

    /// Migrates a legacy item (e.g. written by `/usr/bin/security`) to an
    /// app-owned ACL on first access and returns its value.
    public static func migrateToAppOwnedACL(account: String) -> String? {
        ioLock.withLock {
            guard let value = read(account: account), !value.isEmpty else { return nil }
            _ = replaceWithAppOwnedACL(value, account: account)
            return value
        }
    }

    public static let memoryKeyAccount = "STARDIVE_MEMORY_KEY"
    public static let endpointIntegrityKeyAccount = "ENDPOINT_INTEGRITY_KEY"

    /// Returns the 32-byte base64 memory encryption key owned by this app,
    /// migrating any legacy entry or generating a fresh CSPRNG key if absent.
    public static func ensureMemoryKey(migrate: Bool = false) -> String? {
        ioLock.withLock {
            if let existing = migrate ? migrateToAppOwnedACL(account: memoryKeyAccount) : read(account: memoryKeyAccount),
               !existing.isEmpty {
                return existing
            }
            var bytes = [UInt8](repeating: 0, count: 32)
            guard SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes) == errSecSuccess else {
                return nil
            }
            let encoded = Data(bytes).base64EncodedString()
            guard save(encoded, account: memoryKeyAccount, replaceExisting: false) else {
                return read(account: memoryKeyAccount)
            }
            return encoded
        }
    }

    /// Non-interactive Keychain read that fails immediately instead of showing
    /// an authorization prompt (used during early launch checks).
    public static func readNonInteractive(account: String) -> String? {
        let context = LAContext()
        context.interactionNotAllowed = true
        let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
                                kSecAttrAccount as String: account, kSecReturnData as String: true,
                                kSecMatchLimit as String: kSecMatchLimitOne,
                                kSecUseAuthenticationContext as String: context]
        var out: CFTypeRef?
        let status = SecItemCopyMatching(q as CFDictionary, &out)
        recordStatus(status, operation: "SecItemCopyMatchingNonInteractive", ignoreNotFound: true)
        guard status == errSecSuccess, let d = out as? Data else { return nil }
        return String(data: d, encoding: .utf8)
    }

    public struct EndpointIntegrityKeyResult: Sendable {
        public let key: Data
        /// True only when the integrity key did not previously exist in Keychain and was
        /// freshly generated on this launch (e.g. first upgrade from a pre-HMAC release).
        public let createdFresh: Bool

        public init(key: Data, createdFresh: Bool) {
            self.key = key
            self.createdFresh = createdFresh
        }
    }

    /// Returns the 32-byte HMAC key used to sign sensitive endpoint settings
    /// persisted in `UserDefaults`, along with whether the key was freshly created
    /// on this launch (distinguishing a pre-HMAC upgrade from post-seal tampering).
    public static func ensureEndpointIntegrityKeyWithOrigin() -> EndpointIntegrityKeyResult? {
        if let existing = readNonInteractive(account: endpointIntegrityKeyAccount),
           let decoded = Data(base64Encoded: existing),
           decoded.count == 32 {
            return EndpointIntegrityKeyResult(key: decoded, createdFresh: false)
        }
        var bytes = [UInt8](repeating: 0, count: 32)
        guard SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes) == errSecSuccess else {
            return nil
        }
        let keyData = Data(bytes)
        let encoded = keyData.base64EncodedString()
        if save(encoded, account: endpointIntegrityKeyAccount, replaceExisting: false) {
            return EndpointIntegrityKeyResult(key: keyData, createdFresh: true)
        }
        if let existing = readNonInteractive(account: endpointIntegrityKeyAccount),
           let decoded = Data(base64Encoded: existing),
           decoded.count == 32 {
            return EndpointIntegrityKeyResult(key: decoded, createdFresh: false)
        }
        return nil
    }

    /// Returns the 32-byte HMAC key used to sign sensitive endpoint settings
    /// persisted in `UserDefaults`, generating a fresh CSPRNG key on first use.
    public static func ensureEndpointIntegrityKey() -> Data? {
        ensureEndpointIntegrityKeyWithOrigin()?.key
    }

    /// The account names saved under this app's service (never the values).
    public static func accounts() -> [String] {
        let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
                                kSecReturnAttributes as String: true, kSecMatchLimit as String: kSecMatchLimitAll]
        var out: CFTypeRef?
        let status = SecItemCopyMatching(q as CFDictionary, &out)
        recordStatus(status, operation: "SecItemCopyMatching", ignoreNotFound: true)
        guard status == errSecSuccess, let items = out as? [[String: Any]] else { return [] }
        return items.compactMap { $0[kSecAttrAccount as String] as? String }.sorted()
    }

    /// The keys for `accounts` that are saved, as env var name -> value.
    public static func keys(for accounts: [String], read: (String) -> String? = KeychainStore.read) -> [String: String] {
        var out: [String: String] = [:]
        for a in accounts { if let v = read(a), !v.isEmpty { out[a] = v } }
        return out
    }
}

/// First install only. No UI, no provider switch and no disclosure acceptance.
public enum BailianKeyImport {
    public static let flag = "--import-bailian-key"
    public static func run(arguments: [String], interactive: Bool, read: () -> String?,
                           exists: () -> Bool = { KeychainStore.has(account: Bailian.key) },
                           insert: (String) -> Bool = { KeychainStore.save($0, account: Bailian.key, replaceExisting: false) }) -> Bool {
        guard arguments == [flag], !interactive, !exists(), let line = read() else { return false }
        let value = line.trimmingCharacters(in: .whitespacesAndNewlines)
        guard (1...4096).contains(value.utf8.count), value.utf8.allSatisfy({ (33...126).contains($0) }) else { return false }
        return insert(value)
    }
}

/// Read only from a pipe on first setup. An existing entry can be replaced
/// only from the app's explicit Replace flow.
public enum ArkKeyImport {
    public static let flag = "--import-ark-key"
    public static func run(arguments: [String], interactive: Bool, read: () -> String?,
                           exists: () -> Bool = { KeychainStore.has(account: Doubao.key) },
                           insert: (String) -> Bool = { KeychainStore.save($0, account: Doubao.key, replaceExisting: false) }) -> Bool {
        guard arguments == [flag] else { return false }
        return BailianKeyImport.run(arguments: [BailianKeyImport.flag], interactive: interactive,
                                    read: read, exists: exists, insert: insert)
    }
}
