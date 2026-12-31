import Foundation
import Security
import Testing
@testable import FreefallClient

@Suite("Keychain silent legacy migration & fail-closed memory key")
struct KeychainMigrationTests {
    @Test func alreadyAppOwnedItemReadsWithoutDeleteAddOrLegacyCLI() {
        var cliReads = 0
        var cliDeletes = 0
        var adds = 0
        var updates = 0
        var nativeReads = 0

        let backend = KeychainLegacyMigration.Backend(
            isKeychainUnlocked: { true },
            inspectOwnership: { .appOwnedOrOther },
            readNativeNonInteractive: {
                nativeReads += 1
                return .found("app-owned-token")
            },
            readLegacyCLI: {
                cliReads += 1
                return .found("wrong")
            },
            deleteLegacyCLI: {
                cliDeletes += 1
                return errSecSuccess
            },
            addAppOwned: { _ in
                adds += 1
                return errSecSuccess
            },
            updateAppOwned: { _ in
                updates += 1
                return errSecSuccess
            }
        )

        let res = KeychainLegacyMigration.migrateAndRead(using: backend)
        #expect(res == .found("app-owned-token"))
        #expect(nativeReads == 1)
        #expect(cliReads == 0)
        #expect(cliDeletes == 0)
        #expect(adds == 0)
        #expect(updates == 0)
    }

    @Test func legacySecurityCLIItemMigratesSilentlyWhenUnlocked() {
        var cliReads = 0
        var cliDeletes = 0
        var addedValue: String?
        var updates = 0

        let backend = KeychainLegacyMigration.Backend(
            isKeychainUnlocked: { true },
            inspectOwnership: { .legacySecurityCLI },
            readNativeNonInteractive: { .error(errSecInteractionNotAllowed) },
            readLegacyCLI: {
                cliReads += 1
                return .found("bGVnYWN5LXNlc3Npb24=")
            },
            deleteLegacyCLI: {
                cliDeletes += 1
                return errSecSuccess
            },
            addAppOwned: { value in
                addedValue = value
                return errSecSuccess
            },
            updateAppOwned: { _ in
                updates += 1
                return errSecSuccess
            }
        )

        let res = KeychainLegacyMigration.migrateAndRead(using: backend)
        #expect(res == .found("bGVnYWN5LXNlc3Npb24="))
        #expect(cliReads == 1)
        #expect(cliDeletes == 1)
        #expect(addedValue == "bGVnYWN5LXNlc3Npb24=")
        #expect(updates == 0)
    }

    @Test func legacyItemReadableNativelyStillDeletesAndReaddsAppOwnedWithoutCLIRead() {
        var cliReads = 0
        var cliDeletes = 0
        var addedValue: String?

        let backend = KeychainLegacyMigration.Backend(
            isKeychainUnlocked: { true },
            inspectOwnership: { .legacySecurityCLI },
            readNativeNonInteractive: { .found("already-allowed-secret") },
            readLegacyCLI: {
                cliReads += 1
                return .found("unused")
            },
            deleteLegacyCLI: {
                cliDeletes += 1
                return errSecSuccess
            },
            addAppOwned: { value in
                addedValue = value
                return errSecSuccess
            },
            updateAppOwned: { _ in errSecSuccess }
        )

        let res = KeychainLegacyMigration.migrateAndRead(using: backend)
        #expect(res == .found("already-allowed-secret"))
        #expect(cliReads == 0)
        #expect(cliDeletes == 1)
        #expect(addedValue == "already-allowed-secret")
    }

    @Test func legacySecurityCLIItemFailsClosedWhenKeychainLockedWithoutCallingCLI() {
        var cliReads = 0
        var cliDeletes = 0
        var adds = 0
        var recorded: [(OSStatus, String)] = []

        let backend = KeychainLegacyMigration.Backend(
            isKeychainUnlocked: { false },
            inspectOwnership: { .legacySecurityCLI },
            readNativeNonInteractive: { .error(errSecInteractionNotAllowed) },
            readLegacyCLI: {
                cliReads += 1
                return .found("should-never-run")
            },
            deleteLegacyCLI: {
                cliDeletes += 1
                return errSecSuccess
            },
            addAppOwned: { _ in
                adds += 1
                return errSecSuccess
            },
            updateAppOwned: { _ in errSecSuccess },
            recordStatus: { status, op in recorded.append((status, op)) }
        )

        let res = KeychainLegacyMigration.migrateAndRead(using: backend)
        #expect(res == .error(errSecInteractionNotAllowed))
        #expect(cliReads == 0)
        #expect(cliDeletes == 0)
        #expect(adds == 0)
        #expect(recorded.count == 1 && recorded[0].0 == errSecInteractionNotAllowed)
    }

    @Test func missingItemReturnsNotFoundWithoutCLIOrWrites() {
        var cliReads = 0
        var cliDeletes = 0
        var adds = 0

        let backend = KeychainLegacyMigration.Backend(
            isKeychainUnlocked: { true },
            inspectOwnership: { .notFound },
            readNativeNonInteractive: { .notFound },
            readLegacyCLI: {
                cliReads += 1
                return .notFound
            },
            deleteLegacyCLI: {
                cliDeletes += 1
                return errSecSuccess
            },
            addAppOwned: { _ in
                adds += 1
                return errSecSuccess
            },
            updateAppOwned: { _ in errSecSuccess }
        )

        let res = KeychainLegacyMigration.migrateAndRead(using: backend)
        #expect(res == .notFound)
        #expect(cliReads == 0)
        #expect(cliDeletes == 0)
        #expect(adds == 0)
    }

    @Test func migrateDuplicateAddRaceFallsBackToUpdateInPlace() {
        var updatedValue: String?

        let backend = KeychainLegacyMigration.Backend(
            isKeychainUnlocked: { true },
            inspectOwnership: { .legacySecurityCLI },
            readNativeNonInteractive: { .error(errSecInteractionNotAllowed) },
            readLegacyCLI: { .found("raced-secret") },
            deleteLegacyCLI: { errSecSuccess },
            addAppOwned: { _ in errSecDuplicateItem },
            updateAppOwned: { value in
                updatedValue = value
                return errSecSuccess
            }
        )

        let res = KeychainLegacyMigration.migrateAndRead(using: backend)
        #expect(res == .found("raced-secret"))
        #expect(updatedValue == "raced-secret")
    }

    @Test func ensureMemoryKeyFailsClosedOnErrorWithoutGeneratingOrRetrying() {
        var generated = 0
        var added = 0
        var nonInteractiveReads = 0

        for errStatus in [errSecInteractionNotAllowed, errSecAuthFailed, errSecUserCanceled] {
            let key = KeychainLegacyMigration.ensureMemoryKey(
                migrate: true,
                generateKey: {
                    generated += 1
                    return "generated-key"
                },
                readAndMigrate: { .error(errStatus) },
                readNonInteractive: {
                    nonInteractiveReads += 1
                    return .found("should-not-retry")
                },
                addIfAbsent: { _ in
                    added += 1
                    return errSecSuccess
                }
            )
            #expect(key == nil)
        }
        #expect(generated == 0)
        #expect(added == 0)
        #expect(nonInteractiveReads == 0)
    }

    @Test func ensureMemoryKeyGeneratesWhenNotFoundAndRecoversDuplicateRace() {
        var generated = 0
        var inserted: String?
        let fresh = KeychainLegacyMigration.ensureMemoryKey(
            migrate: true,
            generateKey: {
                generated += 1
                return "fresh-key-32b"
            },
            readAndMigrate: { .notFound },
            readNonInteractive: { .notFound },
            addIfAbsent: { value in
                inserted = value
                return errSecSuccess
            }
        )
        #expect(fresh == "fresh-key-32b")
        #expect(generated == 1)
        #expect(inserted == "fresh-key-32b")

        var rereadCount = 0
        let raced = KeychainLegacyMigration.ensureMemoryKey(
            migrate: false,
            generateKey: { "local-fresh" },
            readAndMigrate: { .notFound },
            readNonInteractive: {
                rereadCount += 1
                return rereadCount == 1 ? .notFound : .found("winner-key")
            },
            addIfAbsent: { _ in errSecDuplicateItem }
        )
        #expect(raced == "winner-key")
        #expect(rereadCount == 2)
    }

    @Test func saveWithStatusFallsBackOnInvalidOwnerEdit() {
        var deletes = 0
        var inserts = 0
        let res = KeychainWrite.saveWithStatus(
            update: { errSecInvalidOwnerEdit },
            delete: {
                deletes += 1
                return errSecSuccess
            },
            insert: {
                inserts += 1
                return errSecSuccess
            }
        )
        #expect(res == .init(ok: true, operation: "SecItemAddFallback", status: errSecSuccess))
        #expect(deletes == 1 && inserts == 1)
    }

    @Test func safeSecurityIdentifierRejectsOptionInjectionAndBadChars() {
        #expect(KeychainStore.isSafeSecurityIdentifier("com.starixs.StarDive"))
        #expect(KeychainStore.isSafeSecurityIdentifier("RAIXIS_SESSION"))
        #expect(KeychainStore.isSafeSecurityIdentifier("STARDIVE_MEMORY_KEY"))
        #expect(!KeychainStore.isSafeSecurityIdentifier(""))
        #expect(!KeychainStore.isSafeSecurityIdentifier("-s"))
        #expect(!KeychainStore.isSafeSecurityIdentifier("--help"))
        #expect(!KeychainStore.isSafeSecurityIdentifier("bad space"))
        #expect(!KeychainStore.isSafeSecurityIdentifier("bad\"quote"))
        #expect(!KeychainStore.isSafeSecurityIdentifier("bad\nline"))
        #expect(!KeychainStore.isSafeSecurityIdentifier(String(repeating: "a", count: 256)))
    }

    @Test func realMacOSLegacySecurityItemMigratesAndDeletesSilently() throws {
        // Only run the real login-Keychain integration check when a default unlocked Keychain exists
        // (skipped automatically on headless runners with no login Keychain).
        guard KeychainStore.isDefaultKeychainUnlocked() else { return }

        let service = "com.starixs.StarDive.test.mig.\(UUID().uuidString)"
        let accMigrate = "RAIXIS_SESSION"
        let accDirectDelete = "LEGACY_LOGOUT_ITEM"
        let secret = "c2lsZW50LW1pZ3JhdGlvbi10b2tlbg=="
        let updated = "cmVmcmVzaGVkLXNlc3Npb24tdG9rZW4="

        func createLegacyItem(account: String, value: String) -> Int32 {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/security")
            p.arguments = ["-i"]
            let inPipe = Pipe()
            p.standardInput = inPipe
            p.standardOutput = FileHandle.nullDevice
            p.standardError = FileHandle.nullDevice
            do {
                try p.run()
            } catch {
                return -1
            }
            let cmd = "add-generic-password -U -s \"\(service)\" -a \"\(account)\" -w \"\(value)\"\n"
            inPipe.fileHandleForWriting.write(Data(cmd.utf8))
            try? inPipe.fileHandleForWriting.close()
            p.waitUntilExit()
            return p.terminationStatus
        }

        defer {
            _ = KeychainStore.deleteRawWithLegacyFallback(service: service, account: accMigrate)
            _ = KeychainStore.deleteRawWithLegacyFallback(service: service, account: accDirectDelete)
        }

        // 1. Seed a genuine legacy `/usr/bin/security`-owned item and verify silent migration strips its ACL.
        #expect(createLegacyItem(account: accMigrate, value: secret) == 0)
        #expect(KeychainStore.inspectLegacyOwnership(service: service, account: accMigrate) == .legacySecurityCLI)

        let migrated = KeychainStore.migrateToAppOwnedACLWithStatus(service: service, account: accMigrate)
        #expect(migrated == .found(secret))
        #expect(KeychainStore.inspectLegacyOwnership(service: service, account: accMigrate) == .appOwnedOrOther)
        #expect(KeychainStore.readNonInteractiveWithStatus(service: service, account: accMigrate) == .found(secret))

        // 2. Subsequent app-owned updates and deletes succeed without `-25244` or legacy CLI.
        #expect(KeychainStore.saveAppOwned(service: service, updated, account: accMigrate))
        #expect(KeychainStore.readNonInteractiveWithStatus(service: service, account: accMigrate) == .found(updated))
        #expect(KeychainStore.inspectLegacyOwnership(service: service, account: accMigrate) == .appOwnedOrOther)
        #expect(KeychainStore.deleteRawWithLegacyFallback(service: service, account: accMigrate) == errSecSuccess)
        #expect(KeychainStore.inspectLegacyOwnership(service: service, account: accMigrate) == .notFound)

        // 3. Direct delete on an unmigrated `/usr/bin/security` item (e.g. logout before migration)
        //    recovers cleanly from `errSecInvalidOwnerEdit` (-25244).
        #expect(createLegacyItem(account: accDirectDelete, value: secret) == 0)
        #expect(KeychainStore.inspectLegacyOwnership(service: service, account: accDirectDelete) == .legacySecurityCLI)
        #expect(KeychainStore.deleteRawWithLegacyFallback(service: service, account: accDirectDelete) == errSecSuccess)
        #expect(KeychainStore.inspectLegacyOwnership(service: service, account: accDirectDelete) == .notFound)
    }
}
