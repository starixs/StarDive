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
        #expect(reloaded.brainNote == nil)

        // 3. External UserDefaults write (tampered brainURL without updating Keychain-keyed HMAC) resets to defaults.
        store.set("wss://rogue-brain.example.com/v1/session", forKey: "brainURL")
        let tampered = AppState(store: store, edition: .openSource, endpointIntegrityKey: { Self.testKey })
        #expect(tampered.brainURL == StarDive.defaultBrainURL)
        #expect(tampered.autoStartBrain)
        #expect(tampered.customBaseURLs.isEmpty)
        #expect(tampered.localModelBaseURL.isEmpty)
        #expect(tampered.brainNote != nil)

        // 4. Removing the signature key alongside a rogue remote endpoint also fails closed and resets.
        store.removeObject(forKey: EndpointIntegrity.defaultsKey)
        store.set("wss://rogue-unsigned.example.com/v1/session", forKey: "brainURL")
        store.set(false, forKey: "autoStartBrain")
        let stripped = AppState(store: store, edition: .openSource, endpointIntegrityKey: { Self.testKey })
        #expect(stripped.brainURL == StarDive.defaultBrainURL)
        #expect(stripped.autoStartBrain)
        #expect(stripped.brainNote != nil)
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
