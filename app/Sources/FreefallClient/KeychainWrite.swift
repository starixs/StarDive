import Foundation
import FreefallCore
import FreefallObjCBridge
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
    /// (e.g. different code-signing ACL, cross-partition `/usr/bin/security` owner, or
    /// `kSecAttrAccessible` migration to `ThisDeviceOnly`) cannot be updated in place
    /// and must fall back to delete + add.
    public static let updateFallbackStatuses: Set<OSStatus> = [
        errSecItemNotFound,
        errSecAuthFailed,
        errSecInteractionNotAllowed,
        errSecParam,
        errSecInvalidOwnerEdit,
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

/// Classification of an existing macOS Login Keychain item's ACL.
public enum LegacyKeychainOwnership: Equatable, Sendable {
    case notFound
    /// Created by `/usr/bin/security -i` (trusts `/usr/bin/security` and has `apple-tool:` partition).
    case legacySecurityCLI
    /// Already strictly app-owned or owned by another non-`/usr/bin/security` application.
    case appOwnedOrOther
    case error
}

/// Pure, injectable coordinator for zero-prompt migration of legacy `/usr/bin/security`
/// Keychain items (`v0.0.30` and earlier) to strict app-owned ACLs, and fail-closed
/// memory-key initialization.
public enum KeychainLegacyMigration {
    public struct Backend {
        public let isKeychainUnlocked: () -> Bool
        public let inspectOwnership: () -> LegacyKeychainOwnership
        public let readNativeNonInteractive: () -> KeychainStore.ReadResult
        public let readLegacyCLI: () -> KeychainStore.ReadResult
        public let deleteLegacyCLI: () -> OSStatus
        public let addAppOwned: (String) -> OSStatus
        public let updateAppOwned: (String) -> OSStatus
        public let recordStatus: (OSStatus, String) -> Void

        public init(
            isKeychainUnlocked: @escaping () -> Bool,
            inspectOwnership: @escaping () -> LegacyKeychainOwnership,
            readNativeNonInteractive: @escaping () -> KeychainStore.ReadResult,
            readLegacyCLI: @escaping () -> KeychainStore.ReadResult,
            deleteLegacyCLI: @escaping () -> OSStatus,
            addAppOwned: @escaping (String) -> OSStatus,
            updateAppOwned: @escaping (String) -> OSStatus,
            recordStatus: @escaping (OSStatus, String) -> Void = { _, _ in }
        ) {
            self.isKeychainUnlocked = isKeychainUnlocked
            self.inspectOwnership = inspectOwnership
            self.readNativeNonInteractive = readNativeNonInteractive
            self.readLegacyCLI = readLegacyCLI
            self.deleteLegacyCLI = deleteLegacyCLI
            self.addAppOwned = addAppOwned
            self.updateAppOwned = updateAppOwned
            self.recordStatus = recordStatus
        }
    }

    /// Reads an item non-interactively and, ONLY when its ACL still belongs to legacy
    /// `/usr/bin/security` (`apple-tool:`) while the default Keychain is unlocked,
    /// silently migrates it to a strictly app-owned item without prompting the user.
    public static func migrateAndRead(using backend: Backend) -> KeychainStore.ReadResult {
        switch backend.inspectOwnership() {
        case .notFound:
            return .notFound

        case .appOwnedOrOther, .error:
            // Already app-owned (or uninspectable): read non-interactively with zero
            // delete+add churn and never invoke `/usr/bin/security`.
            return backend.readNativeNonInteractive()

        case .legacySecurityCLI:
            // Never invoke `/usr/bin/security` while the default Keychain is locked or absent
            // (which would pop a blocking SecurityAgent unlock dialog).
            guard backend.isKeychainUnlocked() else {
                backend.recordStatus(errSecInteractionNotAllowed, "LegacyMigrationKeychainLocked")
                return .error(errSecInteractionNotAllowed)
            }

            // If this process can already read the item non-interactively (e.g. user previously
            // clicked Always Allow on v0.0.32/v0.0.33), reuse that value; otherwise read via
            // `/usr/bin/security` which owns the legacy ACL and succeeds without prompting.
            let value: String
            if case .found(let nativeValue) = backend.readNativeNonInteractive(), !nativeValue.isEmpty {
                value = nativeValue
            } else {
                switch backend.readLegacyCLI() {
                case .found(let cliValue) where !cliValue.isEmpty:
                    value = cliValue
                case .found:
                    backend.recordStatus(errSecDecode, "LegacySecurityCLIReadEmpty")
                    return .error(errSecDecode)
                case .notFound:
                    return .notFound
                case .error(let status):
                    backend.recordStatus(status, "LegacySecurityCLIRead")
                    return .error(status)
                }
            }

            // `SecItemDelete` returns `errSecInvalidOwnerEdit` (-25244) on cross-partition
            // `/usr/bin/security` items; delete via `/usr/bin/security` (the item's owner),
            // then immediately recreate as a strictly app-owned item via `SecItemAdd`.
            let delStatus = backend.deleteLegacyCLI()
            if delStatus == errSecSuccess || delStatus == errSecItemNotFound {
                let addStatus = backend.addAppOwned(value)
                if addStatus == errSecDuplicateItem {
                    let updStatus = backend.updateAppOwned(value)
                    if updStatus != errSecSuccess {
                        backend.recordStatus(updStatus, "LegacyMigrationUpdateAfterDup")
                    }
                } else if addStatus != errSecSuccess {
                    backend.recordStatus(addStatus, "LegacyMigrationAddAppOwned")
                }
            } else {
                backend.recordStatus(delStatus, "LegacySecurityCLIDelete")
            }
            return .found(value)
        }
    }

    /// Fail-closed memory-key resolution:
    /// - `.found(nonEmpty)` -> returns existing key.
    /// - `.error(_)` -> returns `nil` without overwriting or prompting interactively.
    /// - `.notFound` (or empty) -> generates a fresh 32-byte key and inserts atomically;
    ///   on `errSecDuplicateItem` race, re-reads non-interactively once.
    public static func ensureMemoryKey(
        migrate: Bool,
        generateKey: () -> String?,
        readAndMigrate: () -> KeychainStore.ReadResult,
        readNonInteractive: () -> KeychainStore.ReadResult,
        addIfAbsent: (String) -> OSStatus
    ) -> String? {
        let existing = migrate ? readAndMigrate() : readNonInteractive()
        switch existing {
        case .found(let value) where !value.isEmpty:
            return value
        case .error:
            return nil
        case .notFound, .found:
            break
        }
        guard let encoded = generateKey(), !encoded.isEmpty else {
            return nil
        }
        let addStatus = addIfAbsent(encoded)
        if addStatus == errSecSuccess {
            return encoded
        }
        if addStatus == errSecDuplicateItem {
            if case .found(let raced) = readNonInteractive(), !raced.isEmpty {
                return raced
            }
        }
        return nil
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

    private static let securityCLITimeoutSeconds: TimeInterval = 5.0
    private static let securityCLIMaxOutputBytes = 128 * 1024

    private static func nonInteractiveContext() -> LAContext {
        let context = LAContext()
        context.interactionNotAllowed = true
        return context
    }

    static func isSafeSecurityIdentifier(_ token: String) -> Bool {
        let bytes = Array(token.utf8)
        guard (1...255).contains(bytes.count), let first = bytes.first else { return false }
        let isAlnum: (UInt8) -> Bool = { b in
            (48...57).contains(b) || (65...90).contains(b) || (97...122).contains(b)
        }
        guard isAlnum(first) else { return false }
        return bytes.allSatisfy { b in
            isAlnum(b) || b == 46 || b == 95 || b == 58 || b == 64 || b == 47 || b == 45
        }
    }

    public static func isDefaultKeychainUnlocked() -> Bool {
        var hasDefault: ObjCBool = false
        return FreefallIsDefaultKeychainUnlocked(&hasDefault) && hasDefault.boolValue
    }

    public static func inspectLegacyOwnership(account: String) -> LegacyKeychainOwnership {
        inspectLegacyOwnership(service: service, account: account)
    }

    static func inspectLegacyOwnership(service: String, account: String) -> LegacyKeychainOwnership {
        switch FreefallInspectLegacyKeychainOwnership(service, account) {
        case .notFound:
            return .notFound
        case .legacySecurityCLI:
            return .legacySecurityCLI
        case .appOwnedOrOther:
            return .appOwnedOrOther
        case .error:
            return .error
        @unknown default:
            return .error
        }
    }

    public static func isLegacySecurityOwned(account: String) -> Bool {
        inspectLegacyOwnership(account: account) == .legacySecurityCLI
    }

    private static func runSecurityCLI(arguments: [String], captureStdout: Bool) -> (exitCode: Int32, stdout: Data)? {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/security")
        process.arguments = arguments
        process.standardInput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice

        let outPipe: Pipe? = captureStdout ? Pipe() : nil
        process.standardOutput = outPipe ?? FileHandle.nullDevice

        let doneSem = DispatchSemaphore(value: 0)
        process.terminationHandler = { _ in doneSem.signal() }

        let readGroup = DispatchGroup()
        let dataLock = NSLock()
        var captured = Data()

        do {
            try process.run()
        } catch {
            return nil
        }

        if let outPipe {
            let handle = outPipe.fileHandleForReading
            readGroup.enter()
            DispatchQueue.global(qos: .userInitiated).async {
                defer {
                    try? handle.close()
                    readGroup.leave()
                }
                while true {
                    let chunk = handle.availableData
                    if chunk.isEmpty { break }
                    dataLock.withLock {
                        let room = max(0, securityCLIMaxOutputBytes - captured.count)
                        if room > 0 {
                            captured.append(chunk.prefix(room))
                        }
                    }
                }
            }
        }

        let waitResult = doneSem.wait(timeout: .now() + securityCLITimeoutSeconds)
        if waitResult == .timedOut {
            if process.isRunning { process.terminate() }
            if doneSem.wait(timeout: .now() + 1.0) == .timedOut && process.isRunning {
                kill(process.processIdentifier, SIGKILL)
                _ = doneSem.wait(timeout: .now() + 1.0)
            }
            readGroup.wait()
            return nil
        }

        readGroup.wait()
        let finalData = dataLock.withLock { captured }
        return (process.terminationStatus, finalData)
    }

    private static func readViaLegacySecurityCLI(service: String, account: String) -> ReadResult {
        guard isSafeSecurityIdentifier(service), isSafeSecurityIdentifier(account) else {
            return .error(errSecParam)
        }
        guard let result = runSecurityCLI(
            arguments: ["find-generic-password", "-s", service, "-a", account, "-w"],
            captureStdout: true
        ) else {
            return .error(errSecIO)
        }
        if result.exitCode == 44 {
            return .notFound
        }
        guard result.exitCode == 0 else {
            return .error(errSecAuthFailed)
        }
        guard let raw = String(data: result.stdout, encoding: .utf8) else {
            return .error(errSecDecode)
        }
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            return .error(errSecDecode)
        }
        return .found(trimmed)
    }

    private static func deleteViaLegacySecurityCLI(service: String, account: String) -> OSStatus {
        guard isSafeSecurityIdentifier(service), isSafeSecurityIdentifier(account) else {
            return errSecParam
        }
        guard let result = runSecurityCLI(
            arguments: ["delete-generic-password", "-s", service, "-a", account],
            captureStdout: false
        ) else {
            return errSecIO
        }
        if result.exitCode == 0 {
            return errSecSuccess
        }
        if result.exitCode == 44 {
            return errSecItemNotFound
        }
        return errSecAuthFailed
    }

    static func recordStatus(_ status: OSStatus, operation: String, ignoreNotFound: Bool = false) {
        statusLock.withLock { _lastStatus = status }
        guard status != errSecSuccess else { return }
        if ignoreNotFound && status == errSecItemNotFound { return }
        // Log ONLY operation name and numeric OSStatus — never keys, values, or account secrets.
        logger.log(.keychain, level: .error, "keychain op=\(operation) status=\(status)")
    }

    static func deleteRawWithLegacyFallback(service: String, account: String) -> OSStatus {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecUseAuthenticationContext as String: nonInteractiveContext(),
        ]
        let status = SecItemDelete(query as CFDictionary)
        if status == errSecSuccess || status == errSecItemNotFound {
            return status
        }
        if (status == errSecInvalidOwnerEdit || status == errSecAuthFailed || status == errSecInteractionNotAllowed),
           isDefaultKeychainUnlocked(),
           inspectLegacyOwnership(service: service, account: account) == .legacySecurityCLI {
            let cliStatus = deleteViaLegacySecurityCLI(service: service, account: account)
            if cliStatus != errSecSuccess && cliStatus != errSecItemNotFound {
                recordStatus(cliStatus, operation: "LegacySecurityCLIDeleteFallback")
            }
            return cliStatus
        }
        return status
    }

    static func saveWithStatus(service: String, _ value: String, account: String, replaceExisting: Bool = true) -> OSStatus {
        ioLock.withLock {
            let baseQuery: [String: Any] = [
                kSecClass as String: kSecClassGenericPassword,
                kSecAttrService as String: service,
                kSecAttrAccount as String: account,
            ]
            let updateQuery: [String: Any] = baseQuery.merging(
                [kSecUseAuthenticationContext as String: nonInteractiveContext()]
            ) { _, new in new }
            let attributes: [String: Any] = [
                kSecValueData as String: Data(value.utf8),
                kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlockedThisDeviceOnly,
            ]
            if !replaceExisting {
                // Atomic insert. Even a concurrent GUI save cannot be overwritten.
                let status = SecItemAdd(baseQuery.merging(attributes) { _, new in new } as CFDictionary, nil)
                recordStatus(status, operation: "SecItemAdd")
                return status
            }
            let result = KeychainWrite.saveWithStatus(
                update: {
                    let s = SecItemUpdate(updateQuery as CFDictionary, attributes as CFDictionary)
                    if s != errSecSuccess && s != errSecItemNotFound && KeychainWrite.updateFallbackStatuses.contains(s) {
                        recordStatus(s, operation: "SecItemUpdateFallbackTrigger")
                    }
                    return s
                },
                delete: { deleteRawWithLegacyFallback(service: service, account: account) },
                insert: { SecItemAdd(baseQuery.merging(attributes) { _, new in new } as CFDictionary, nil) }
            )
            recordStatus(result.status, operation: result.operation)
            return result.status
        }
    }

    @discardableResult
    public static func saveWithStatus(_ value: String, account: String, replaceExisting: Bool = true) -> OSStatus {
        saveWithStatus(service: service, value, account: account, replaceExisting: replaceExisting)
    }

    @discardableResult
    public static func save(_ value: String, account: String, replaceExisting: Bool = true) -> Bool {
        saveWithStatus(value, account: account, replaceExisting: replaceExisting) == errSecSuccess
    }

    static func readNonInteractiveWithStatus(service: String, account: String) -> ReadResult {
        ioLock.withLock {
            let q: [String: Any] = [
                kSecClass as String: kSecClassGenericPassword,
                kSecAttrService as String: service,
                kSecAttrAccount as String: account,
                kSecReturnData as String: true,
                kSecMatchLimit as String: kSecMatchLimitOne,
                kSecUseAuthenticationContext as String: nonInteractiveContext(),
            ]
            var out: CFTypeRef?
            let status = SecItemCopyMatching(q as CFDictionary, &out)
            recordStatus(status, operation: "SecItemCopyMatchingNonInteractive", ignoreNotFound: true)
            if status == errSecItemNotFound { return .notFound }
            guard status == errSecSuccess else { return .error(status) }
            guard let d = out as? Data, let value = String(data: d, encoding: .utf8) else {
                return .error(errSecDecode)
            }
            return .found(value)
        }
    }

    /// Non-interactive Keychain read distinguishing `.notFound` from authorization/lock errors.
    public static func readNonInteractiveWithStatus(account: String) -> ReadResult {
        readNonInteractiveWithStatus(service: service, account: account)
    }

    /// Reads an item non-interactively while distinguishing not-found (`errSecItemNotFound`)
    /// from transient Keychain lock/authorization errors so callers never treat locked Keychain
    /// as logout. If a legacy `/usr/bin/security`-owned item causes `errSecInteractionNotAllowed`
    /// or `errSecAuthFailed`, silently migrates it to app-owned ACL with zero prompt.
    public static func readWithStatus(account: String) -> ReadResult {
        ioLock.withLock {
            let result = readNonInteractiveWithStatus(service: service, account: account)
            if case .error(let status) = result,
               (status == errSecInteractionNotAllowed || status == errSecAuthFailed),
               inspectLegacyOwnership(service: service, account: account) == .legacySecurityCLI {
                return migrateToAppOwnedACLWithStatus(service: service, account: account)
            }
            return result
        }
    }

    /// Only for handing the key to the brain process the app starts; never shown in the UI.
    public static func read(account: String) -> String? {
        if case .found(let value) = readWithStatus(account: account) { return value }
        return nil
    }

    public static func has(account: String) -> Bool {
        ioLock.withLock {
            let q: [String: Any] = [
                kSecClass as String: kSecClassGenericPassword,
                kSecAttrService as String: service,
                kSecAttrAccount as String: account,
                kSecReturnAttributes as String: true,
                kSecUseAuthenticationContext as String: nonInteractiveContext(),
            ]
            let status = SecItemCopyMatching(q as CFDictionary, nil)
            recordStatus(status, operation: "SecItemCopyMatching", ignoreNotFound: true)
            return status == errSecSuccess
        }
    }

    @discardableResult
    public static func delete(account: String) -> Bool {
        ioLock.withLock {
            let status = deleteRawWithLegacyFallback(service: service, account: account)
            recordStatus(status, operation: "SecItemDelete", ignoreNotFound: true)
            return status == errSecSuccess
        }
    }

    /// Idempotent delete treating both `errSecSuccess` and `errSecItemNotFound` as success.
    @discardableResult
    public static func deleteIdempotent(account: String) -> Bool {
        ioLock.withLock {
            let status = deleteRawWithLegacyFallback(service: service, account: account)
            recordStatus(status, operation: "SecItemDelete", ignoreNotFound: true)
            return status == errSecSuccess || status == errSecItemNotFound
        }
    }

    static func saveAppOwned(service: String, _ value: String, account: String) -> Bool {
        ioLock.withLock {
            if inspectLegacyOwnership(service: service, account: account) == .legacySecurityCLI {
                return replaceWithAppOwnedACL(service: service, value, account: account)
            }
            return saveWithStatus(service: service, value, account: account, replaceExisting: true) == errSecSuccess
        }
    }

    /// Atomic-first app-owned save: if the existing item still carries a legacy
    /// `/usr/bin/security` ACL, replaces it cleanly so `/usr/bin/security` loses access;
    /// otherwise prefers in-place `SecItemUpdate` (no delete+add gap for already app-owned
    /// items), falling back to delete+add only on `errSecItemNotFound` or legacy ACL errors,
    /// all serialized under `ioLock`.
    @discardableResult
    public static func saveAppOwned(_ value: String, account: String) -> Bool {
        saveAppOwned(service: service, value, account: account)
    }

    static func replaceWithAppOwnedACL(service: String, _ value: String, account: String) -> Bool {
        ioLock.withLock {
            let query: [String: Any] = [
                kSecClass as String: kSecClassGenericPassword,
                kSecAttrService as String: service,
                kSecAttrAccount as String: account,
            ]
            let attributes: [String: Any] = [
                kSecValueData as String: Data(value.utf8),
                kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlockedThisDeviceOnly,
            ]
            let ok = KeychainWrite.replace(
                delete: { deleteRawWithLegacyFallback(service: service, account: account) },
                insert: { SecItemAdd(query.merging(attributes) { _, new in new } as CFDictionary, nil) }
            )
            recordStatus(ok ? errSecSuccess : errSecAuthFailed, operation: "SecItemReplaceAppOwned")
            return ok
        }
    }

    /// Replaces any existing Keychain item via delete (handling legacy `-25244`
    /// `/usr/bin/security` owner deletes) + `SecItemAdd` so items originally created
    /// by `/usr/bin/security` lose the `/usr/bin/security` ACL and are owned strictly
    /// by this signed app bundle.
    @discardableResult
    public static func replaceWithAppOwnedACL(_ value: String, account: String) -> Bool {
        replaceWithAppOwnedACL(service: service, value, account: account)
    }

    static func migrateToAppOwnedACLWithStatus(service: String, account: String) -> ReadResult {
        ioLock.withLock {
            let baseQuery: [String: Any] = [
                kSecClass as String: kSecClassGenericPassword,
                kSecAttrService as String: service,
                kSecAttrAccount as String: account,
            ]
            let backend = KeychainLegacyMigration.Backend(
                isKeychainUnlocked: { isDefaultKeychainUnlocked() },
                inspectOwnership: { inspectLegacyOwnership(service: service, account: account) },
                readNativeNonInteractive: { readNonInteractiveWithStatus(service: service, account: account) },
                readLegacyCLI: { readViaLegacySecurityCLI(service: service, account: account) },
                deleteLegacyCLI: { deleteViaLegacySecurityCLI(service: service, account: account) },
                addAppOwned: { value in
                    let attrs: [String: Any] = [
                        kSecValueData as String: Data(value.utf8),
                        kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlockedThisDeviceOnly,
                    ]
                    return SecItemAdd(baseQuery.merging(attrs) { _, new in new } as CFDictionary, nil)
                },
                updateAppOwned: { value in
                    let updQuery: [String: Any] = baseQuery.merging(
                        [kSecUseAuthenticationContext as String: nonInteractiveContext()]
                    ) { _, new in new }
                    let attrs: [String: Any] = [
                        kSecValueData as String: Data(value.utf8),
                        kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlockedThisDeviceOnly,
                    ]
                    return SecItemUpdate(updQuery as CFDictionary, attrs as CFDictionary)
                },
                recordStatus: { status, op in
                    recordStatus(status, operation: op)
                }
            )
            return KeychainLegacyMigration.migrateAndRead(using: backend)
        }
    }

    /// Silently migrates a legacy `/usr/bin/security` item to a strictly app-owned ACL
    /// without prompting the user, and returns the item's `ReadResult`. Already app-owned
    /// items are read directly non-interactively with zero delete+add churn.
    public static func migrateToAppOwnedACLWithStatus(account: String) -> ReadResult {
        migrateToAppOwnedACLWithStatus(service: service, account: account)
    }

    /// Migrates a legacy item (e.g. written by `/usr/bin/security`) to an
    /// app-owned ACL on first access without prompting and returns its value.
    public static func migrateToAppOwnedACL(account: String) -> String? {
        if case .found(let value) = migrateToAppOwnedACLWithStatus(account: account) {
            return value
        }
        return nil
    }

    public static let memoryKeyAccount = "STARDIVE_MEMORY_KEY"
    public static let endpointIntegrityKeyAccount = "ENDPOINT_INTEGRITY_KEY"

    /// Returns the 32-byte base64 memory encryption key owned by this app,
    /// silently migrating any legacy `/usr/bin/security` entry or generating a
    /// fresh CSPRNG key only when truly absent (`.notFound`). Fails closed on
    /// Keychain lock/authorization errors without prompting or overwriting.
    public static func ensureMemoryKey(migrate: Bool = false) -> String? {
        ioLock.withLock {
            KeychainLegacyMigration.ensureMemoryKey(
                migrate: migrate,
                generateKey: {
                    var bytes = [UInt8](repeating: 0, count: 32)
                    guard SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes) == errSecSuccess else {
                        return nil
                    }
                    return Data(bytes).base64EncodedString()
                },
                readAndMigrate: { migrateToAppOwnedACLWithStatus(account: memoryKeyAccount) },
                readNonInteractive: { readWithStatus(account: memoryKeyAccount) },
                addIfAbsent: { encoded in
                    saveWithStatus(encoded, account: memoryKeyAccount, replaceExisting: false)
                }
            )
        }
    }

    /// Non-interactive Keychain read that fails immediately instead of showing
    /// an authorization prompt (used during early launch checks).
    public static func readNonInteractive(account: String) -> String? {
        if case .found(let value) = readNonInteractiveWithStatus(account: account) {
            return value
        }
        return nil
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
        ioLock.withLock {
            let q: [String: Any] = [
                kSecClass as String: kSecClassGenericPassword,
                kSecAttrService as String: service,
                kSecReturnAttributes as String: true,
                kSecMatchLimit as String: kSecMatchLimitAll,
                kSecUseAuthenticationContext as String: nonInteractiveContext(),
            ]
            var out: CFTypeRef?
            let status = SecItemCopyMatching(q as CFDictionary, &out)
            recordStatus(status, operation: "SecItemCopyMatching", ignoreNotFound: true)
            guard status == errSecSuccess, let items = out as? [[String: Any]] else { return [] }
            return items.compactMap { $0[kSecAttrAccount as String] as? String }.sorted()
        }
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
