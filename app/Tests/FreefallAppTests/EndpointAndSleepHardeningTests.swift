import Foundation
import Testing
@testable import FreefallApp
@testable import FreefallClient
@testable import FreefallCore

@MainActor
@Suite("AppState Sleep Stop & Endpoint Integrity (#13, #16)")
struct EndpointAndSleepHardeningTests {
    private static let testKey = Data(repeating: 0x5A, count: 32)

    @Test func systemSleepStopsActiveTextTask() throws {
        let suite = "EndpointAndSleepHardeningTests.sleepText.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let state = AppState(store: store, edition: .openSource)
        let client = ClientSession(config: SessionConfig(), overlay: state.overlay)
        defer { client.close() }
        var sent: [Envelope] = []
        client.connection.sentTap = { sent.append($0) }
        state.session = client
        state.wire(client)
        state.status = .connected
        state.label = .working
        state.pendingText = ["帮我整理桌面"]

        #expect(state.hasActiveTask)
        state.handleSystemSleep()

        #expect(state.pendingText.isEmpty)
        #expect(client.stopped)
        let nackEnv = try #require(sent.last(where: { $0.type == EventType.inputNack }))
        let nack = try nackEnv.payload(InputNack.self)
        #expect(nack.scope == .escape)
    }

    @Test func endpointIntegrityPersistsLegitimateEditsAndResetsExternalTampering() {
        let suite = "EndpointAndSleepHardeningTests.integrity.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        // 1. Fresh launch with defaults seals smoothly with no warning.
        let initial = AppState(store: store, edition: .openSource, endpointIntegrityKey: { Self.testKey })
        #expect(initial.brainURL == StarDive.defaultBrainURL)
        #expect(initial.autoStartBrain)
        #expect(initial.endpointIntegrityNote == nil)
        #expect(initial.brainNote == nil)
        #expect(store.string(forKey: EndpointIntegrity.defaultsKey) != nil)

        // 2. Legitimate in-app edit updates the HMAC seal and reloads intact.
        initial.autoStartBrain = false
        initial.brainURL = "wss://trusted-brain.example.com/v1/session"
        initial.setCustomBaseURL("https://trusted-gw.example.com/v1", for: "OpenAI")

        let reloaded = AppState(store: store, edition: .openSource, endpointIntegrityKey: { Self.testKey })
        #expect(!reloaded.autoStartBrain)
        #expect(reloaded.brainURL == "wss://trusted-brain.example.com/v1/session")
        #expect(reloaded.customBaseURL(for: "OpenAI") == "https://trusted-gw.example.com/v1")
        #expect(reloaded.endpointIntegrityNote == nil)
        #expect(reloaded.brainNote == nil)

        // 3. External UserDefaults write (tampered brainURL without updating Keychain-keyed HMAC) resets to defaults.
        store.set("wss://rogue-brain.example.com/v1/session", forKey: "brainURL")
        let tampered = AppState(store: store, edition: .openSource, endpointIntegrityKey: { Self.testKey })
        #expect(tampered.brainURL == StarDive.defaultBrainURL)
        #expect(tampered.autoStartBrain)
        #expect(tampered.customBaseURLs.isEmpty)
        #expect(tampered.localModelBaseURL.isEmpty)
        #expect(!tampered.endpointIntegrityUnavailable)
        #expect(tampered.endpointIntegrityNote == AppState.endpointTamperResetNote)
        #expect(store.string(forKey: "brainURL") == StarDive.defaultBrainURL)
        #expect(store.object(forKey: "autoStartBrain") as? Bool == true)

        // 4. Removing the signature key alongside a rogue remote endpoint also fails closed and resets.
        store.removeObject(forKey: EndpointIntegrity.defaultsKey)
        store.set("wss://rogue-unsigned.example.com/v1/session", forKey: "brainURL")
        store.set(false, forKey: "autoStartBrain")
        let stripped = AppState(store: store, edition: .openSource, endpointIntegrityKey: { Self.testKey })
        #expect(stripped.brainURL == StarDive.defaultBrainURL)
        #expect(stripped.autoStartBrain)
        #expect(!stripped.endpointIntegrityUnavailable)
        #expect(stripped.endpointIntegrityNote == AppState.endpointTamperResetNote)
        #expect(store.string(forKey: "brainURL") == StarDive.defaultBrainURL)
        #expect(store.string(forKey: EndpointIntegrity.defaultsKey) != nil)
    }

    @Test func keychainUnavailableFailsClosedInMemoryWithoutErasingPersistedEndpoints() {
        let suite = "EndpointAndSleepHardeningTests.keychainUnavailable.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        // 1. Seed & seal legitimate custom endpoints while Keychain is available.
        let initial = AppState(store: store, edition: .openSource, endpointIntegrityKey: { Self.testKey })
        initial.autoStartBrain = false
        initial.brainURL = "wss://trusted-brain.example.com/v1/session"
        initial.localModelBaseURL = "http://192.168.1.50:18080/v1"
        initial.setCustomBaseURL("https://trusted-gw.example.com/v1", for: "OpenAI")
        let savedSig = store.string(forKey: EndpointIntegrity.defaultsKey)
        #expect(savedSig != nil)
        #expect(!initial.endpointIntegrityUnavailable)
        #expect(initial.endpointIntegrityNote == nil)

        // 2. Keychain returns nil (locked / unavailable): must fail closed in memory without
        //    overwriting persisted UserDefaults or the saved HMAC signature, with a distinct notice.
        let locked = AppState(store: store, edition: .openSource, endpointIntegrityKey: { nil })
        #expect(locked.brainURL == StarDive.defaultBrainURL)
        #expect(locked.localModelBaseURL.isEmpty)
        #expect(locked.customBaseURLs.isEmpty)
        #expect(locked.autoStartBrain)
        #expect(locked.endpointIntegrityUnavailable)
        #expect(locked.endpointIntegrityNote == AppState.endpointIntegrityUnavailableNote)
        #expect(locked.endpointIntegrityNote != AppState.endpointTamperResetNote)
        #expect(store.string(forKey: "brainURL") == "wss://trusted-brain.example.com/v1/session")
        #expect(store.string(forKey: "localModelBaseURL") == "http://192.168.1.50:18080/v1")
        #expect((store.dictionary(forKey: "customBaseURLs") as? [String: String]) == ["openai": "https://trusted-gw.example.com/v1"])
        #expect(store.object(forKey: "autoStartBrain") as? Bool == false)
        #expect(store.string(forKey: EndpointIntegrity.defaultsKey) == savedSig)

        // No-op UI binding writes (and save attempts while Keychain stays nil) must not erase UserDefaults.
        locked.brainURL = StarDive.defaultBrainURL
        locked.localModelBaseURL = ""
        locked.autoStartBrain = true
        locked.brainURL = "wss://transient-edit.example.com/v1/session"
        #expect(store.string(forKey: "brainURL") == "wss://trusted-brain.example.com/v1/session")
        #expect(store.string(forKey: EndpointIntegrity.defaultsKey) == savedSig)

        // 3. Once Keychain becomes available again on next launch, saved endpoints recover cleanly.
        let recovered = AppState(store: store, edition: .openSource, endpointIntegrityKey: { Self.testKey })
        #expect(recovered.brainURL == "wss://trusted-brain.example.com/v1/session")
        #expect(recovered.localModelBaseURL == "http://192.168.1.50:18080/v1")
        #expect(recovered.customBaseURL(for: "OpenAI") == "https://trusted-gw.example.com/v1")
        #expect(!recovered.autoStartBrain)
        #expect(!recovered.endpointIntegrityUnavailable)
        #expect(recovered.endpointIntegrityNote == nil)

        // 4. Mid-session Keychain unlock + single-field edit on a validly signed store MUST merge
        //    onto the verified persisted 4-tuple so the other 3 custom endpoints survive intact.
        var mergeKeyAvailable = false
        let mergedState = AppState(
            store: store,
            edition: .openSource,
            endpointIntegrityKey: { mergeKeyAvailable ? Self.testKey : nil }
        )
        #expect(mergedState.endpointIntegrityUnavailable)
        #expect(mergedState.brainURL == StarDive.defaultBrainURL)
        #expect(mergedState.autoStartBrain)
        mergeKeyAvailable = true
        mergedState.localModelBaseURL = "http://192.168.1.99:18080/v1"
        #expect(!mergedState.endpointIntegrityUnavailable)
        #expect(mergedState.endpointIntegrityNote == nil)
        #expect(mergedState.localModelBaseURL == "http://192.168.1.99:18080/v1")
        #expect(mergedState.brainURL == "wss://trusted-brain.example.com/v1/session")
        #expect(mergedState.customBaseURL(for: "OpenAI") == "https://trusted-gw.example.com/v1")
        #expect(!mergedState.autoStartBrain)
        let reloadedAfterMerge = AppState(store: store, edition: .openSource, endpointIntegrityKey: { Self.testKey })
        #expect(reloadedAfterMerge.localModelBaseURL == "http://192.168.1.99:18080/v1")
        #expect(reloadedAfterMerge.brainURL == "wss://trusted-brain.example.com/v1/session")
        #expect(reloadedAfterMerge.customBaseURL(for: "OpenAI") == "https://trusted-gw.example.com/v1")
        #expect(!reloadedAfterMerge.autoStartBrain)
        #expect(reloadedAfterMerge.endpointIntegrityNote == nil)

        // 5. Unsigned non-default endpoints with Keychain unavailable (withOrigin == nil) fail closed in memory;
        //    unlocking Keychain and editing then overwrites untrusted persisted fields with safe defaults + edit.
        store.removeObject(forKey: EndpointIntegrity.defaultsKey)
        let unsignedLocked = AppState(
            store: store,
            edition: .openSource,
            endpointIntegrityKeyWithOrigin: { nil }
        )
        #expect(unsignedLocked.brainURL == StarDive.defaultBrainURL)
        #expect(unsignedLocked.localModelBaseURL.isEmpty)
        #expect(unsignedLocked.customBaseURLs.isEmpty)
        #expect(unsignedLocked.autoStartBrain)
        #expect(unsignedLocked.endpointIntegrityUnavailable)
        #expect(unsignedLocked.endpointIntegrityNote == AppState.endpointIntegrityUnavailableNote)
        #expect(store.string(forKey: "brainURL") == "wss://trusted-brain.example.com/v1/session")
        #expect(store.string(forKey: EndpointIntegrity.defaultsKey) == nil)

        var unsignedKeyAvailable = false
        let dynamicUnsigned = AppState(
            store: store,
            edition: .openSource,
            endpointIntegrityKey: { unsignedKeyAvailable ? Self.testKey : nil }
        )
        #expect(dynamicUnsigned.endpointIntegrityUnavailable)
        unsignedKeyAvailable = true
        dynamicUnsigned.brainURL = "wss://resealed-after-unlock.example.com/v1/session"
        #expect(!dynamicUnsigned.endpointIntegrityUnavailable)
        #expect(dynamicUnsigned.endpointIntegrityNote == nil)
        let reloadedAfterReseal = AppState(store: store, edition: .openSource, endpointIntegrityKey: { Self.testKey })
        #expect(reloadedAfterReseal.brainURL == "wss://resealed-after-unlock.example.com/v1/session")
        #expect(reloadedAfterReseal.localModelBaseURL.isEmpty)
        #expect(reloadedAfterReseal.customBaseURLs.isEmpty)
        #expect(reloadedAfterReseal.autoStartBrain)
        #expect(reloadedAfterReseal.endpointIntegrityNote == nil)
    }

    @Test func keychainNilDistinguishesSealedDefaultsUnsignedLoopbackAndNeverWritesUnsealedEdits() {
        // 1. Launch 2+ already-sealed default install when Keychain is nil -> NO false warning.
        let defaultSuite = "EndpointAndSleepHardeningTests.sealedDefaults.\(UUID().uuidString)"
        let defaultStore = UserDefaults(suiteName: defaultSuite)!
        defer { defaultStore.removePersistentDomain(forName: defaultSuite) }

        let launch1 = AppState(store: defaultStore, edition: .openSource, endpointIntegrityKey: { Self.testKey })
        #expect(launch1.endpointIntegrityNote == nil)
        #expect(defaultStore.string(forKey: EndpointIntegrity.defaultsKey) != nil)

        let launch2Locked = AppState(store: defaultStore, edition: .openSource, endpointIntegrityKey: { nil })
        #expect(launch2Locked.brainURL == StarDive.defaultBrainURL)
        #expect(launch2Locked.autoStartBrain)
        #expect(!launch2Locked.endpointIntegrityUnavailable)
        #expect(launch2Locked.endpointIntegrityNote == nil)

        // 2. Fresh store (no prior HMAC) + Keychain nil: editing brainURL must NOT persist unsealed URL.
        let freshSuite = "EndpointAndSleepHardeningTests.freshNoWrite.\(UUID().uuidString)"
        let freshStore = UserDefaults(suiteName: freshSuite)!
        defer { freshStore.removePersistentDomain(forName: freshSuite) }

        let freshLocked = AppState(store: freshStore, edition: .openSource, endpointIntegrityKey: { nil })
        #expect(!freshLocked.endpointIntegrityUnavailable)
        #expect(freshLocked.endpointIntegrityNote == nil)
        freshLocked.brainURL = "wss://unsealed-attempt.example.com/v1/session"
        #expect(freshStore.string(forKey: "brainURL") == nil)
        #expect(freshStore.string(forKey: EndpointIntegrity.defaultsKey) == nil)
        #expect(freshLocked.endpointIntegrityUnavailable)
        #expect(freshLocked.endpointIntegrityNote == AppState.endpointIntegrityUnavailableNote)

        // 3. Unsigned custom loopback-port brainURL / localModelBaseURL + Keychain nil -> fails closed in memory,
        //    preserving UserDefaults untouched.
        let loopbackSuite = "EndpointAndSleepHardeningTests.unsignedLoopback.\(UUID().uuidString)"
        let loopbackStore = UserDefaults(suiteName: loopbackSuite)!
        defer { loopbackStore.removePersistentDomain(forName: loopbackSuite) }

        loopbackStore.set("ws://127.0.0.1:9999/v1/session", forKey: "brainURL")
        loopbackStore.set("http://127.0.0.1:18080/v1", forKey: "localModelBaseURL")
        let loopbackLocked = AppState(store: loopbackStore, edition: .openSource, endpointIntegrityKey: { nil })
        #expect(loopbackLocked.brainURL == StarDive.defaultBrainURL)
        #expect(loopbackLocked.localModelBaseURL.isEmpty)
        #expect(loopbackLocked.endpointIntegrityUnavailable)
        #expect(loopbackLocked.endpointIntegrityNote == AppState.endpointIntegrityUnavailableNote)
        #expect(loopbackStore.string(forKey: "brainURL") == "ws://127.0.0.1:9999/v1/session")
        #expect(loopbackStore.string(forKey: "localModelBaseURL") == "http://127.0.0.1:18080/v1")
    }

    @Test func endpointIntegrityNoticeSurvivesStartupConnect() {
        let suite = "EndpointAndSleepHardeningTests.survivesConnect.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let seed = AppState(store: store, edition: .openSource, endpointIntegrityKey: { Self.testKey })
        seed.autoStartBrain = false
        seed.brainURL = "wss://trusted-brain.example.com/v1/session"

        // 1. Keychain-unavailable notice survives connect() overwriting brainNote.
        let locked = AppState(store: store, edition: .openSource, endpointIntegrityKey: { nil })
        locked.provider = "Local"
        locked.onboarded = true
        locked.quietSessions = true
        locked.consent = Disclosure.Consent(accepted: Set(locked.recipients(includeLive: false)))
        locked.ensureBrain = { _, done in done(.failed("local startup failed")) }
        #expect(locked.endpointIntegrityNote == AppState.endpointIntegrityUnavailableNote)
        locked.connect()
        #expect(locked.brainNote == "local startup failed")
        #expect(locked.endpointIntegrityNote == AppState.endpointIntegrityUnavailableNote)

        // 2. Tamper-reset notice also survives connect() overwriting brainNote.
        store.set("wss://rogue-brain.example.com/v1/session", forKey: "brainURL")
        let tampered = AppState(store: store, edition: .openSource, endpointIntegrityKey: { Self.testKey })
        tampered.provider = "Local"
        tampered.onboarded = true
        tampered.quietSessions = true
        tampered.consent = Disclosure.Consent(accepted: Set(tampered.recipients(includeLive: false)))
        tampered.ensureBrain = { _, done in done(.failed("local startup failed")) }
        #expect(tampered.endpointIntegrityNote == AppState.endpointTamperResetNote)
        tampered.connect()
        #expect(tampered.brainNote == "local startup failed")
        #expect(tampered.endpointIntegrityNote == AppState.endpointTamperResetNote)
    }

    @Test func legacyPreHMACUpgradeSilentlySealsCustomEndpointsWithoutReset() {
        let suite = "EndpointAndSleepHardeningTests.legacyUpgrade.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        // Pre-HMAC release state: custom endpoints persisted in UserDefaults, no HMAC key or signature yet.
        store.set("wss://legacy-custom.example.com/v1/session", forKey: "brainURL")
        store.set("http://127.0.0.1:11434/v1", forKey: "localModelBaseURL")
        store.set(["openai": "https://legacy-proxy.example.com/v1"], forKey: "customBaseURLs")
        store.set(false, forKey: "autoStartBrain")
        #expect(store.string(forKey: EndpointIntegrity.defaultsKey) == nil)

        // First launch after upgrade (`createdFresh == true`): silently trust and seal without wiping settings.
        let upgraded = AppState(
            store: store,
            edition: .openSource,
            endpointIntegrityKeyWithOrigin: {
                KeychainStore.EndpointIntegrityKeyResult(key: Self.testKey, createdFresh: true)
            }
        )
        #expect(upgraded.brainURL == "wss://legacy-custom.example.com/v1/session")
        #expect(upgraded.localModelBaseURL == "http://127.0.0.1:11434/v1")
        #expect(upgraded.customBaseURL(for: "OpenAI") == "https://legacy-proxy.example.com/v1")
        #expect(!upgraded.autoStartBrain)
        #expect(upgraded.endpointIntegrityNote == nil)
        #expect(upgraded.brainNote == nil)
        #expect(!upgraded.endpointIntegrityUnavailable)
        #expect(store.string(forKey: EndpointIntegrity.defaultsKey) != nil)

        // Subsequent launch (`createdFresh == false`): sealed endpoints reload intact.
        let nextLaunch = AppState(
            store: store,
            edition: .openSource,
            endpointIntegrityKeyWithOrigin: {
                KeychainStore.EndpointIntegrityKeyResult(key: Self.testKey, createdFresh: false)
            }
        )
        #expect(nextLaunch.brainURL == "wss://legacy-custom.example.com/v1/session")
        #expect(nextLaunch.customBaseURL(for: "OpenAI") == "https://legacy-proxy.example.com/v1")
        #expect(nextLaunch.endpointIntegrityNote == nil)
        #expect(nextLaunch.brainNote == nil)
        #expect(!nextLaunch.endpointIntegrityUnavailable)

        // Post-upgrade signature stripping (`createdFresh == false`) still fails closed and resets.
        store.removeObject(forKey: EndpointIntegrity.defaultsKey)
        store.set("wss://tampered-after-upgrade.example.com/v1/session", forKey: "brainURL")
        let postTamper = AppState(
            store: store,
            edition: .openSource,
            endpointIntegrityKeyWithOrigin: {
                KeychainStore.EndpointIntegrityKeyResult(key: Self.testKey, createdFresh: false)
            }
        )
        #expect(postTamper.brainURL == StarDive.defaultBrainURL)
        #expect(postTamper.autoStartBrain)
        #expect(!postTamper.endpointIntegrityUnavailable)
        #expect(postTamper.endpointIntegrityNote == AppState.endpointTamperResetNote)
    }

    @Test func deletingKeychainKeyAndSignatureCannotReenterLegacyMigration() {
        let suite = "EndpointAndSleepHardeningTests.keychainDeleteBypass.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        let tmpDir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        let markerURL = tmpDir.appendingPathComponent(".endpoint_integrity_sealed")
        defer {
            store.removePersistentDomain(forName: suite)
            try? FileManager.default.removeItem(at: tmpDir)
        }

        // 1. Initial launch seals endpoints and writes both the UserDefaults and file sentinels.
        let initial = AppState(
            store: store,
            edition: .openSource,
            endpointIntegrityKeyWithOrigin: {
                KeychainStore.EndpointIntegrityKeyResult(key: Self.testKey, createdFresh: true)
            },
            endpointIntegrityMarkerURL: markerURL
        )
        initial.autoStartBrain = false
        initial.brainURL = "wss://trusted-initial.example.com/v1/session"
        #expect(store.bool(forKey: EndpointIntegrity.sealedMarkerKey))
        #expect(FileManager.default.fileExists(atPath: markerURL.path))

        // 2. Attack A: local attacker deletes the Keychain item (`createdFresh == true`) AND strips
        //    `endpointIntegrityHMAC`, planting a rogue brainURL. Must fail closed and reset!
        store.removeObject(forKey: EndpointIntegrity.defaultsKey)
        store.set("wss://attacker-after-keychain-delete.example.com/v1/session", forKey: "brainURL")
        let afterKeyDelete = AppState(
            store: store,
            edition: .openSource,
            endpointIntegrityKeyWithOrigin: {
                KeychainStore.EndpointIntegrityKeyResult(key: Data(repeating: 0xA5, count: 32), createdFresh: true)
            },
            endpointIntegrityMarkerURL: markerURL
        )
        #expect(afterKeyDelete.brainURL == StarDive.defaultBrainURL)
        #expect(afterKeyDelete.autoStartBrain)
        #expect(afterKeyDelete.endpointIntegrityNote == AppState.endpointTamperResetNote)

        // 3. Attack B: local attacker wipes the entire UserDefaults domain AND deletes the Keychain
        //    item, then writes a rogue brainURL. The independent file sentinel still blocks bypass!
        store.removePersistentDomain(forName: suite)
        store.set("wss://attacker-full-wipe.example.com/v1/session", forKey: "brainURL")
        store.set(false, forKey: "autoStartBrain")
        let afterFullWipe = AppState(
            store: store,
            edition: .openSource,
            endpointIntegrityKeyWithOrigin: {
                KeychainStore.EndpointIntegrityKeyResult(key: Data(repeating: 0x3C, count: 32), createdFresh: true)
            },
            endpointIntegrityMarkerURL: markerURL
        )
        #expect(afterFullWipe.brainURL == StarDive.defaultBrainURL)
        #expect(afterFullWipe.autoStartBrain)
        #expect(afterFullWipe.endpointIntegrityNote == AppState.endpointTamperResetNote)
    }

    @Test func autoStartBrainRefusesSilentRemoteConnectionAndRequiresRemoteDisclosure() {
        let suite = "EndpointAndSleepHardeningTests.remoteGuard.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let state = AppState(store: store, edition: .openSource)
        state.provider = "Local"
        state.onboarded = true
        state.quietSessions = true
        state.brainURL = "wss://remote-brain.example.com/v1/session"

        // Remote brainURL must appear in recipients and require fresh consent.
        #expect(state.recipients(includeLive: false).contains("the StarDive server at remote-brain.example.com"))
        #expect(!state.disclosureAccepted)

        // Even after disclosure is accepted, autoStartBrain == true must refuse connecting to a remote URL.
        state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: false)))
        #expect(state.disclosureAccepted)
        state.autoStartBrain = true
        state.connect()

        #expect(state.session == nil)
        if case .unreachable(let reason) = state.status {
            #expect(!reason.isEmpty)
        } else {
            Issue.record("Expected unreachable status when autoStartBrain is enabled with a remote brainURL")
        }
    }

    @Test func externalControlDefaultsOffAndPassesServeFlagWhenEnabled() {
        for edition in [AppEdition.official, AppEdition.openSource] {
            let suite = "EndpointAndSleepHardeningTests.extControl.\(edition.rawValue).\(UUID().uuidString)"
            let store = UserDefaults(suiteName: suite)!
            defer { store.removePersistentDomain(forName: suite) }

            let state = AppState(store: store, edition: edition, endpointIntegrityKey: { Self.testKey })
            #expect(!state.externalControlEnabled)
            #expect(!state.brainArguments.contains("--external-control"))

            var brainStopped = false
            state.brainIsRunning = { true }
            state.stopOwnBrain = { brainStopped = true }
            state.externalControlEnabled = true
            #expect(state.brainArguments.contains("--external-control"))
            #expect(store.bool(forKey: "externalControlEnabled"))
            #expect(brainStopped)

            let reloaded = AppState(store: store, edition: edition, endpointIntegrityKey: { Self.testKey })
            #expect(reloaded.externalControlEnabled)
            #expect(reloaded.brainArguments.contains("--external-control"))

            reloaded.externalControlEnabled = false
            #expect(!reloaded.brainArguments.contains("--external-control"))
            #expect(!store.bool(forKey: "externalControlEnabled"))
        }
    }
}
