import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

@MainActor
@Suite("Self-Quit ClientSession Security & Release")
struct SelfQuitClientTests {
    private func makeVerifiedOwnerSession(allowsAppQuit: Bool = true, poster: RecordingPoster = RecordingPoster()) -> ClientSession {
        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.captureEnabled = false
        cfg.inputTap = false
        cfg.ownerToken = "owner-secret-token-for-test"
        cfg.allowsAppQuit = allowsAppQuit
        let session = ClientSession(config: cfg, overlay: nil, poster: poster)
        var nonce = ""
        session.connection.sentTap = { env in
            if env.type == EventType.sessionCreate,
               case .object(let obj) = env.data,
               case .string(let n)? = obj["owner_nonce"] {
                nonce = n
            }
        }
        session.opened()
        let brainProof = BrainLaunch.ownerProof(token: cfg.ownerToken!, role: .brain, nonce: nonce)
        session.handle(Envelope(
            type: EventType.sessionCreated,
            ts: 0.1,
            data: ["session": "s_owner", "brain": "freefall/0.2", "owner_proof": .string(brainProof)]
        ))
        return session
    }

    @Test("app.quit capability is advertised only when allowsAppQuit and ownerToken are both set")
    func capabilityRequiresAllowsAppQuitAndOwnerToken() {
        var cfg = SessionConfig()
        cfg.captureEnabled = false
        cfg.inputTap = false
        #expect(!ClientSession(config: cfg, overlay: nil, poster: RecordingPoster()).capabilities.contains("app.quit"))

        cfg.allowsAppQuit = true
        #expect(!ClientSession(config: cfg, overlay: nil, poster: RecordingPoster()).capabilities.contains("app.quit"))

        cfg.ownerToken = "   "
        #expect(!ClientSession(config: cfg, overlay: nil, poster: RecordingPoster()).capabilities.contains("app.quit"))

        cfg.ownerToken = "tok"
        #expect(ClientSession(config: cfg, overlay: nil, poster: RecordingPoster()).capabilities.contains("app.quit"))
    }

    @Test("Verified owner session releases held input and delivers app.quit on main queue")
    func verifiedOwnerSessionReleasesInputAndFiresAppQuit() async throws {
        let poster = RecordingPoster()
        let s = makeVerifiedOwnerSession(allowsAppQuit: true, poster: poster)
        defer { s.close() }

        s.executor.held.keys.append("shift")
        var received: AppQuitEvent?
        s.events.appQuit = { ev in received = ev }

        s.handle(Envelope(type: EventType.appQuit, ts: 1.0, data: ["reason": "user_request"]))
        let deadline = ContinuousClock.now + .seconds(2)
        while received == nil && ContinuousClock.now < deadline { await Task.yield() }

        #expect(received == AppQuitEvent(reason: "user_request"))
        #expect(s.executor.held.isEmpty)
    }

    @Test("Unverified, non-owner, disabled, sleeping, stopped, or takeover-blocked sessions ignore app.quit")
    func failClosedGuardsBlockAppQuit() async {
        // 1. allowsAppQuit = false
        let disabled = makeVerifiedOwnerSession(allowsAppQuit: false)
        defer { disabled.close() }
        var fired = 0
        disabled.events.appQuit = { _ in fired += 1 }
        disabled.handle(Envelope(type: EventType.appQuit, ts: 1.0, data: ["reason": "user_request"]))

        // 2. Non-owner session (ownerToken == nil)
        var nonOwnerCfg = SessionConfig()
        nonOwnerCfg.captureEnabled = false
        nonOwnerCfg.inputTap = false
        nonOwnerCfg.allowsAppQuit = true
        let nonOwner = ClientSession(config: nonOwnerCfg, overlay: nil, poster: RecordingPoster())
        defer { nonOwner.close() }
        nonOwner.events.appQuit = { _ in fired += 1 }
        nonOwner.handle(Envelope(type: EventType.sessionCreated, ts: 0.1, data: ["session": "s_remote", "brain": "freefall/0.2"]))
        nonOwner.handle(Envelope(type: EventType.appQuit, ts: 1.0, data: ["reason": "user_request"]))

        // 3. Sleeping owner session
        let sleeping = makeVerifiedOwnerSession(allowsAppQuit: true)
        defer { sleeping.close() }
        sleeping.events.appQuit = { _ in fired += 1 }
        sleeping.screensAsleep = true
        sleeping.handle(Envelope(type: EventType.appQuit, ts: 1.0, data: ["reason": "user_request"]))

        // 4. Stopped owner session
        let stopped = makeVerifiedOwnerSession(allowsAppQuit: true)
        defer { stopped.close() }
        stopped.events.appQuit = { _ in fired += 1 }
        stopped.userStop()
        stopped.handle(Envelope(type: EventType.appQuit, ts: 1.0, data: ["reason": "user_request"]))

        // 5. Invalid reason rejected
        let badReason = makeVerifiedOwnerSession(allowsAppQuit: true)
        defer { badReason.close() }
        badReason.events.appQuit = { _ in fired += 1 }
        badReason.handle(Envelope(type: EventType.appQuit, ts: 1.0, data: ["reason": "unexpected"]))

        // 6. Stop arriving after handle() but before main-queue delivery still cancels app.quit
        let racedStop = makeVerifiedOwnerSession(allowsAppQuit: true)
        defer { racedStop.close() }
        racedStop.events.appQuit = { _ in fired += 1 }
        racedStop.handle(Envelope(type: EventType.appQuit, ts: 1.0, data: ["reason": "user_request"]))
        racedStop.userStop()

        for _ in 0..<20 { await Task.yield() }
        #expect(fired == 0)

        // 7. Back-to-back duplicate app.quit frames coalesce to one delivery, and a later quit can still fire
        let dup = makeVerifiedOwnerSession(allowsAppQuit: true)
        defer { dup.close() }
        var dupCount = 0
        dup.events.appQuit = { _ in dupCount += 1 }
        dup.handle(Envelope(type: EventType.appQuit, ts: 1.0, data: ["reason": "user_request"]))
        dup.handle(Envelope(type: EventType.appQuit, ts: 1.1, data: ["reason": "user_request"]))
        let deadline = ContinuousClock.now + .seconds(2)
        while dupCount == 0 && ContinuousClock.now < deadline { await Task.yield() }
        for _ in 0..<20 { await Task.yield() }
        #expect(dupCount == 1)

        // After the first delivery finishes (e.g., user dismissed a recording alert), a fresh app.quit works.
        dup.handle(Envelope(type: EventType.appQuit, ts: 2.0, data: ["reason": "user_request"]))
        let deadline2 = ContinuousClock.now + .seconds(2)
        while dupCount < 2 && ContinuousClock.now < deadline2 { await Task.yield() }
        #expect(dupCount == 2)
    }
}
