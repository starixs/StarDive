import Foundation
import Testing
@testable import FreefallApp
@testable import FreefallClient
@testable import FreefallCore

@MainActor
@Suite("seed.jev Explicit Platform Opt-In & Handshake (CAP-PROTO-03)")
struct SeedJevOptInTests {
    private func handshakeCapabilities(for state: AppState) throws -> [String] {
        var cfg = SessionConfig()
        cfg.captureEnabled = false
        cfg.inputTap = false
        state.configureLiveCapabilities(&cfg)
        let session = ClientSession(config: cfg)
        defer { session.close() }
        var sent: [Envelope] = []
        session.connection.sentTap = { sent.append($0) }
        session.opened()

        let create = try #require(sent.first { $0.type == EventType.sessionCreate })
        guard case .object(let obj) = create.data,
              case .array(let rawCaps) = obj["capabilities"] else {
            Issue.record("session.create missing capabilities array")
            return []
        }
        let wireCaps = rawCaps.compactMap { item -> String? in
            if case .string(let s) = item { return s }
            return nil
        }
        #expect(wireCaps == session.capabilities)
        return wireCaps
    }

    @Test func seedJevIsDisabledByDefaultAcrossEditions() throws {
        for edition in [AppEdition.openSource, AppEdition.official] {
            let suite = "SeedJevOptInTests.default.\(edition.rawValue).\(UUID().uuidString)"
            let store = try #require(UserDefaults(suiteName: suite))
            defer { store.removePersistentDomain(forName: suite) }

            let state = AppState(store: store, edition: edition)
            state.keyIsSaved = { _ in false }
            #expect(!state.jevGatewayEnabled)
            #expect(!state.usesHostedJev)
            #expect(!state.usesJev)

            let caps = try handshakeCapabilities(for: state)
            #expect(!caps.contains("seed.jev"))
        }

        // Even with Doubao + Seed-Realtime enabled on open-source, no saved Jev key
        // and no test gateway means seed.jev is never advertised.
        let suite = "SeedJevOptInTests.arkDefault.\(UUID().uuidString)"
        let store = try #require(UserDefaults(suiteName: suite))
        defer { store.removePersistentDomain(forName: suite) }
        let state = AppState(store: store, edition: .openSource)
        state.provider = Doubao.name
        state.model = Doubao.model
        state.stardiveForArk = false
        state.doubaoLive = true
        state.seedRealtime = true
        state.keyIsSaved = { $0 == Doubao.key || $0 == Doubao.realtimeKey }

        #expect(state.usesSeedRealtime)
        #expect(!state.usesHostedJev)
        #expect(!state.usesJev)
        let caps = try handshakeCapabilities(for: state)
        #expect(caps.contains("seed.direct"))
        #expect(!caps.contains("seed.jev"))
    }

    @Test func seedJevAdvertisedWhenExplicitlyOptedInWithSavedJevKey() throws {
        let suite = "SeedJevOptInTests.savedKey.\(UUID().uuidString)"
        let store = try #require(UserDefaults(suiteName: suite))
        defer { store.removePersistentDomain(forName: suite) }

        let state = AppState(store: store, edition: .openSource)
        state.jevGatewayEnabled = false
        state.provider = Doubao.name
        state.model = Doubao.model
        state.stardiveForArk = false
        state.doubaoLive = true
        state.seedRealtime = true
        state.keyIsSaved = { $0 == BrainLaunch.jevKey }

        #expect(state.usesSeedRealtime)
        #expect(!state.usesHostedJev)
        #expect(state.usesJev)
        let optedInCaps = try handshakeCapabilities(for: state)
        #expect(optedInCaps.contains("seed.direct"))
        #expect(optedInCaps.contains("seed.jev"))

        // Disabling Seed-Realtime immediately stops advertising seed.jev even if the key stays saved.
        state.seedRealtime = false
        #expect(!state.usesJev)
        #expect(!(try handshakeCapabilities(for: state)).contains("seed.jev"))

        // Official edition never advertises seed.jev via local Jev key.
        let official = AppState(store: store, edition: .official)
        official.keyIsSaved = { _ in true }
        official.raixisStatus = .signedIn(RaixisAccount.Profile(
            email: "test@example.com",
            displayName: "Test",
            credits: 100,
            realtimeAvailable: true,
            stardiveAvailable: true
        ))
        #expect(!official.usesJev)
        #expect(!(try handshakeCapabilities(for: official)).contains("seed.jev"))
    }

    @Test func seedJevAdvertisedWhenExplicitlyOptedInViaTestGatewayPreference() throws {
        let suite = "SeedJevOptInTests.testGateway.\(UUID().uuidString)"
        let store = try #require(UserDefaults(suiteName: suite))
        defer { store.removePersistentDomain(forName: suite) }

        let state = AppState(store: store, edition: .openSource)
        state.provider = Doubao.name
        state.model = Doubao.model
        state.stardiveForArk = false
        state.doubaoLive = true
        state.seedRealtime = true
        state.autoStartBrain = true
        state.brainURL = StarDive.defaultBrainURL
        state.keyIsSaved = { _ in false }

        // Test gateway flag alone without user preference opt-in stays off.
        state.jevGatewayEnabled = true
        #expect(!state.usesHostedJev)
        #expect(!state.usesJev)
        #expect(!(try handshakeCapabilities(for: state)).contains("seed.jev"))

        // Explicit hosted Jev opt-in enables usesHostedJev, brain env, and session.create seed.jev.
        store.set(true, forKey: RaixisAccount.jevPreference)
        #expect(state.usesHostedJev)
        #expect(state.usesJev)
        #expect(state.brainEnvironment["FREEFALL_JEV_GATEWAY"] == "raixis")
        let caps = try handshakeCapabilities(for: state)
        #expect(caps.contains("seed.direct"))
        #expect(caps.contains("seed.jev"))

        // Turning preference back off removes seed.jev from handshake capabilities.
        store.set(false, forKey: RaixisAccount.jevPreference)
        #expect(!state.usesHostedJev)
        #expect(!state.usesJev)
        #expect(!(try handshakeCapabilities(for: state)).contains("seed.jev"))
    }
}
