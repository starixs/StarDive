import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

@MainActor
@Suite("Phase 2 Primitives, Polyline Gates, LiveActivity Epoch, and Own-Island Safety")
struct Phase2PrimitivesAndSafetyTests {
    private let display = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1280, heightPt: 800, scale: 1)

    private func makeStarDiveSession(poster: RecordingPoster, confirmations: Bool = true) -> ClientSession {
        var config = SessionConfig()
        config.mode = .drive
        config.captureEnabled = false
        config.inputTap = false
        config.seedDirect = true
        config.confirmations = confirmations
        let s = ClientSession(config: config, overlay: OverlayController(), poster: poster)
        s.bindOverlay()
        s.startLive(provider: LiveProviders.raixisStarDive)
        s.handle(Envelope(type: EventType.liveState, ts: 0,
                          data: ["on": true, "provider": .string(LiveProviders.raixisStarDive)]))
        let endpoint = ScreenEndpoint(id: display.id, rect: CGRect(x: 0, y: 0, width: display.widthPt, height: display.heightPt), scale: 1)
        s.inventory = { DisplayTopology([endpoint], main: endpoint.id) }
        s.executor.stubReviewRecipient()
        s.cachedIslandRect = { nil }
        s.recordFrame(CapturedFrame(jpeg: Data(), seq: 1, ts: s.clock.now(), width: 1280, height: 800,
                                    display: display, changedRect: nil))
        return s
    }

    private func send(_ item: [String: JSONValue], to s: ClientSession) async throws -> ExecOutcome {
        var result: ExecOutcome?
        s.events.commandDone = { _, out in result = out }
        s.handle(Envelope(type: EventType.commands, ts: 0, data: ["cmds": [.object(item)]]))
        let deadline = ContinuousClock.now + .seconds(2)
        while result == nil && ContinuousClock.now < deadline { await Task.yield() }
        return try #require(result)
    }

    private func makeGrid(width: Int, height: Int, cols: Int = 64, rows: Int = 40,
                          fill: UInt8 = 200, patch: (colRange: ClosedRange<Int>, rowRange: ClosedRange<Int>, value: UInt8)? = nil) -> FrameLumaGrid {
        var samples = [UInt8](repeating: fill, count: cols * rows)
        if let patch {
            for r in patch.rowRange {
                for c in patch.colRange {
                    samples[r * cols + c] = patch.value
                }
            }
        }
        return FrameLumaGrid(cols: cols, rows: rows, width: width, height: height, samples: samples)
    }

    @Test("CAP-SAFE-01: LiveActivity with epoch advances FinalReviewGate epoch floor and rejects stale epochs")
    func liveActivityEpochAdvancesGateFloor() async throws {
        let poster = RecordingPoster()
        let s = makeStarDiveSession(poster: poster, confirmations: false)
        defer { s.close() }

        // Playback-only interruption (cancel_actions == false) must NOT advance epoch floor (ADR 0001).
        s.handle(Envelope(type: EventType.liveActivity, ts: 1.0, data: [
            "who": "agent", "active": false, "interrupted": true, "cancel_actions": false, "epoch": 12,
        ]))
        #expect(s.finalReviewGate.minAcceptedEpoch == 0)

        // Action-cancelling LiveActivity carrying epoch=7 advances floor to 7.
        s.handle(Envelope(type: EventType.liveActivity, ts: 1.1, data: [
            "who": "agent", "active": false, "interrupted": true, "cancel_actions": true, "epoch": 7,
        ]))
        #expect(s.finalReviewGate.minAcceptedEpoch == 7)

        let stale = try await send([
            "cmd_id": "stale_ep", "line": "press a", "mode": "drive", "epoch": 6,
        ], to: s)
        #expect(!stale.ok && stale.error == "stale_context" && stale.via == "none")
        #expect(poster.log.isEmpty)

        let fresh = try await send([
            "cmd_id": "fresh_ep", "line": "press a", "mode": "drive", "epoch": 7,
        ], to: s)
        #expect(fresh.ok)
        #expect(!poster.log.isEmpty)
    }

    @Test("CAP-UX-04: Dragging own island in Drive mode does not trigger physical takeover, even across island edge")
    func ownIslandDragExemptAndOutsideDragTriggersTakeover() throws {
        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.captureEnabled = false
        cfg.inputTap = false
        let s = ClientSession(config: cfg, overlay: nil, poster: RecordingPoster())
        defer { s.close() }

        let island = CGRect(x: 400, y: 20, width: 320, height: 60)
        s.cachedIslandRect = { island }
        s.handle(Envelope(type: EventType.labelUpdated, ts: 1, data: ["label": "Working"]))
        try #require(s.acceptsTakeover)

        var nacks = 0
        s.connection.sentTap = { env in if env.type == EventType.inputNack { nacks += 1 } }

        // Start drag inside island -> exempt.
        s.handleTakeoverDecision(.interrupt, ObservedInput(kind: .mouseDown, time: 2.0, x: 520, y: 40), dispatchAsync: false)
        // Drag inside island -> exempt (.mouseDrag must not trigger takeover!).
        s.handleTakeoverDecision(.interrupt, ObservedInput(kind: .mouseDrag, time: 2.02, x: 560, y: 50), dispatchAsync: false)
        // Fast drag momentarily outrunning old island frame -> still exempt because drag began on island!
        s.handleTakeoverDecision(.interrupt, ObservedInput(kind: .mouseDrag, time: 2.04, x: 820, y: 240), dispatchAsync: false)
        #expect(nacks == 0)

        // Subsequent plain pointer move outside island (after drag ended) triggers takeover!
        s.handleTakeoverDecision(.interrupt, ObservedInput(kind: .mouseMove, time: 2.2, x: 150, y: 500), dispatchAsync: false)
        #expect(nacks == 1)

        // Outside drag started while idle, then task becomes busy: dragging across island MUST still trigger takeover!
        let s2 = ClientSession(config: cfg, overlay: nil, poster: RecordingPoster())
        defer { s2.close() }
        s2.cachedIslandRect = { island }
        var nacks2 = 0
        s2.connection.sentTap = { env in if env.type == EventType.inputNack { nacks2 += 1 } }
        s2.handlePhysicalActivity(ObservedInput(kind: .mouseDown, time: 3.0, x: 100, y: 500))
        s2.handle(Envelope(type: EventType.labelUpdated, ts: 3.1, data: ["label": "Working"]))
        try #require(s2.acceptsTakeover)
        s2.handleTakeoverDecision(.interrupt, ObservedInput(kind: .mouseDrag, time: 3.2, x: 520, y: 40), dispatchAsync: false)
        #expect(nacks2 == 1)
    }

    @Test("CAP-UX-04: Drive pointer commands targeting StarDive own dragged island refuse with off_target_window")
    func drivePointerCommandsOverOwnIslandReturnOffTargetWindow() async throws {
        let poster = RecordingPoster()
        let s = makeStarDiveSession(poster: poster, confirmations: true)
        defer { s.close() }

        let draggedIsland = CGRect(x: 700, y: 400, width: 320, height: 60)
        s.cachedIslandRect = { draggedIsland }
        var axQueried = false
        s.readClickOutcome = { _ in
            axQueried = true
            return .resolved(AXTargetSnapshot(role: "AXButton", title: "Safe"))
        }

        // Click landing on the dragged island -> off_target_window, via == "none", zero events posted, no AX query!
        let clickOut = try await send([
            "cmd_id": "island_click", "line": "click 800 430", "mode": "drive", "frame_seq": 1,
        ], to: s)
        #expect(!clickOut.ok && clickOut.error == "off_target_window" && clickOut.via == "none")
        #expect(poster.log.isEmpty)
        #expect(!axQueried)

        // Double click, scroll, and drag touching the dragged island -> all refused with off_target_window!
        for (cid, line) in [
            ("island_dbl", "double 800 430"),
            ("island_scroll", "scroll 800 430 0 120"),
            ("island_drag_end", "drag 100 100 800 430"),
            ("island_drag_wp", "drag 100 100 800 430 200 200"),
        ] {
            let out = try await send([
                "cmd_id": .string(cid), "line": .string(line), "mode": "drive", "frame_seq": 1,
            ], to: s)
            #expect(!out.ok && out.error == "off_target_window" && out.via == "none", "\(line): got \(out)")
            #expect(poster.log.isEmpty, "\(line) posted events unexpectedly")
        }

        // Direct Executor.execute check without ClientSession Gate 4 as well:
        let directExec = Executor(mode: .drive, poster: RecordingPoster())
        directExec.hitsOwnFloatingWindow = { draggedIsland.contains($0) }
        let map = Mapping(shotW: 1280, shotH: 800, display: display)
        let exOut = directExec.execute(.click(x: 800, y: 430, button: .left, count: 1), mapping: map)
        #expect(!exOut.ok && exOut.error == "off_target_window" && exOut.via == "none")

        // Click outside the dragged island still executes cleanly.
        let safeOut = try await send([
            "cmd_id": "outside_click", "line": "click 200 200", "mode": "drive", "frame_seq": 1,
        ], to: s)
        #expect(safeOut.ok && !poster.log.isEmpty)
    }

    @Test("CAP-PRIM-01: Gate 3 ROI detects mutation at intermediate polyline drag waypoint for sensitive drag")
    func gate3DetectsIntermediatePolylineWaypointMutation() async throws {
        let poster = RecordingPoster()
        let s = makeStarDiveSession(poster: poster, confirmations: false)
        defer { s.close() }

        let baseGrid = makeGrid(width: 1280, height: 800, fill: 200)
        // Waypoint (640, 400) maps to grid cell (32, 20); mutate cells around (32, 20) only.
        let mutatedGrid = makeGrid(width: 1280, height: 800, fill: 200, patch: (30...34, 18...22, 40))

        let map = Mapping(shotW: 1280, shotH: 800, display: display)
        s.latest = map
        s.frames[1] = map
        s.frames[2] = map
        s.history = FrameHistory()
        s.history.record(seq: 1, ts: 1.0, changedRect: [], grid: baseGrid, captured: 0.99, display: display)
        s.history.record(seq: 2, ts: 1.1, changedRect: [600, 360, 80, 80], grid: mutatedGrid, captured: 1.09, display: display)

        let out = try await send([
            "cmd_id": "poly_roi", "line": "drag 100 100 640 400 100 200", "mode": "drive",
            "frame_seq": 1, "sensitive_intent": true,
        ], to: s)
        #expect(!out.ok && out.error == "stale_target" && out.via == "none")
        #expect(poster.log.isEmpty)
    }

    @Test("CAP-PRIM-01: Gate 4 inspects intermediate polyline waypoints and validates waypoints on confirm_token retry")
    func gate4PolylineWaypointsRiskAndTokenMatch() async throws {
        let poster = RecordingPoster()
        let s = makeStarDiveSession(poster: poster, confirmations: true)
        defer { s.close() }

        let riskySnap = AXTargetSnapshot(role: "AXButton", title: "永久删除")
        let safeSnap = AXTargetSnapshot(role: "AXButton", title: "Safe")
        s.readClickOutcome = { pt in
            // Only intermediate waypoint near (640, 400) is risky; start (100, 100) and end (100, 200) are safe.
            if hypot(pt.x - 640.5, pt.y - 400.5) <= 5.0 {
                return .resolved(riskySnap)
            }
            return .resolved(safeSnap)
        }

        // 1. First polyline drag hits risky intermediate waypoint -> local_ax_guard_confirm.
        let ask = try await send([
            "cmd_id": "poly_g4_1", "line": "drag 100 100 640 400 100 200",
            "mode": "drive", "frame_seq": 1, "confirm_handoff": true,
        ], to: s)
        #expect(!ask.ok && ask.error == "local_ax_guard_confirm" && ask.via == "none")
        #expect(ask.observed["posted"] == "0")
        let tok1 = try #require(ask.observed["confirm_token"])
        #expect(poster.log.isEmpty)

        // 2. Retrying with shifted intermediate waypoint (>2.5 px) MUST fail with stale_target!
        let shifted = try await send([
            "cmd_id": "poly_g4_2", "line": "drag 100 100 700 400 100 200",
            "mode": "drive", "frame_seq": 1, "confirm_token": .string(tok1),
        ], to: s)
        #expect(!shifted.ok && shifted.error == "stale_target" && shifted.via == "none")
        #expect(poster.log.isEmpty)

        // 3. Re-mint token and retry with matching polyline waypoints -> executes cleanly!
        let ask2 = try await send([
            "cmd_id": "poly_g4_3", "line": "drag 100 100 640 400 100 200",
            "mode": "drive", "frame_seq": 1, "confirm_handoff": true,
        ], to: s)
        let tok2 = try #require(ask2.observed["confirm_token"])
        let ok = try await send([
            "cmd_id": "poly_g4_4", "line": "drag 100 100 640 400 100 200",
            "mode": "drive", "frame_seq": 1, "confirm_token": .string(tok2),
        ], to: s)
        #expect(ok.ok && !poster.log.isEmpty)
    }

    @Test("CAP-PRIM-02: release <key> preserves pending Gate 4 confirm_token")
    func releaseKeyPreservesPendingConfirmToken() async throws {
        let poster = RecordingPoster()
        let s = makeStarDiveSession(poster: poster, confirmations: true)
        defer { s.close() }

        s.readClickOutcome = { _ in .resolved(AXTargetSnapshot(role: "AXButton", title: "永久删除")) }

        // Hold shift, then hit Gate 4 confirmation handoff.
        let held = try await send([
            "cmd_id": "h1", "line": "hold shift", "mode": "drive", "frame_seq": 1,
        ], to: s)
        #expect(held.ok)

        let ask = try await send([
            "cmd_id": "c1", "line": "click 500 300", "mode": "drive", "frame_seq": 1, "confirm_handoff": true,
        ], to: s)
        #expect(!ask.ok && ask.error == "local_ax_guard_confirm")
        let token = try #require(ask.observed["confirm_token"])

        // Turn-end modifier cleanup dispatches `release shift`.
        let rel = try await send([
            "cmd_id": "r1", "line": "release shift", "mode": "drive", "frame_seq": 1,
        ], to: s)
        #expect(rel.ok)

        // Approved retry with the earlier confirm_token MUST still succeed!
        let retry = try await send([
            "cmd_id": "c2", "line": "click 500 300", "mode": "drive", "frame_seq": 1, "confirm_token": .string(token),
        ], to: s)
        #expect(retry.ok)
    }

    @Test("CAP-UX-04: Real UserInputTap forwards mouseUp to clear own-island drag state without extending takeover cooldown")
    func userInputTapForwardsMouseUpToResetOwnIslandDragOrigin() throws {
        // Verify tap mask includes right/other mouseUp and otherMouseDragged.
        let requiredTypes: [CGEventType] = [.leftMouseUp, .rightMouseUp, .otherMouseUp, .otherMouseDragged]
        for type in requiredTypes {
            #expect((UserInputTap.mask & (CGEventMask(1) << type.rawValue)) != 0, "mask missing \(type)")
        }

        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.captureEnabled = false
        cfg.inputTap = false
        cfg.takeoverCooldownSeconds = 2.0
        let s = ClientSession(config: cfg, overlay: nil, poster: RecordingPoster())
        defer { s.close() }

        let island = CGRect(x: 400, y: 20, width: 320, height: 60)
        s.cachedIslandRect = { island }
        s.handle(Envelope(type: EventType.labelUpdated, ts: 1, data: ["label": "Working"]))
        try #require(s.acceptsTakeover)

        var nacks = 0
        s.connection.sentTap = { env in if env.type == EventType.inputNack { nacks += 1 } }

        let tap = UserInputTap(clock: s.clock)
        tap.agentBusy = { s.acceptsTakeover }
        tap.onDecision = { d, input in
            s.handleTakeoverDecision(d, input, dispatchAsync: false)
        }
        tap.onPhysicalActivity = { input in
            s.handlePhysicalActivity(input)
        }

        // 1. Start drag on island -> drag outside island edge -> release outside island.
        tap.handle(ObservedInput(kind: .mouseDown, time: 10.0, x: 520, y: 40))
        tap.handle(ObservedInput(kind: .mouseDrag, time: 10.02, x: 850, y: 260))
        #expect(nacks == 0)

        // mouseUp outside island MUST flow through UserInputTap -> handlePhysicalActivity and reset origin to .none.
        tap.handle(ObservedInput(kind: .mouseUp, time: 10.05, x: 850, y: 260))
        #expect(nacks == 0)

        // 2. Next drag outside island (without any mouseMove in between) MUST trigger takeover immediately!
        tap.handle(ObservedInput(kind: .mouseDrag, time: 10.10, x: 120, y: 500))
        #expect(nacks == 1)

        // 3. Releasing a drag outside while already in takeover cooldown MUST NOT extend the cooldown window.
        s.finalReviewGate.setTakeoverCooldown(2.0)
        s.finalReviewGate.recordInterrupt(at: 20.0, physicalTakeover: true)
        #expect(s.finalReviewGate.inTakeoverCooldown(at: 21.5))
        tap.handle(ObservedInput(kind: .mouseUp, time: 21.5, x: 150, y: 500))
        #expect(!s.finalReviewGate.inTakeoverCooldown(at: 22.1), "mouseUp must not extend takeover cooldown")
    }

    @Test("CAP-UX-04: executor.hitsOwnFloatingWindow uses lock-protected OwnWindows/cachedIslandRect, not main-thread pillRect")
    func hitsOwnFloatingWindowDoesNotReadUnsynchronizedPillRect() throws {
        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.captureEnabled = false
        cfg.inputTap = false
        let overlay = OverlayController()
        let s = ClientSession(config: cfg, overlay: overlay, poster: RecordingPoster())
        defer { s.close() }

        let pillOnlyRect = CGRect(x: 900, y: 600, width: 120, height: 40)
        overlay.model.pillRect = pillOnlyRect
        s.cachedIslandRect = { nil }
        OwnWindows.setTakingClicks([], source: "test-pill-sync")
        defer { OwnWindows.setTakingClicks([], source: "test-pill-sync") }

        // Reading directly from an unpublished main-thread pillRect must NOT occur:
        #expect(!s.executor.hitsOwnFloatingWindow(CGPoint(x: 960, y: 620)))

        // Once published through lock-protected OwnWindows, hitsOwnFloatingWindow sees it cleanly:
        OwnWindows.setTakingClicks([pillOnlyRect], source: "test-pill-sync")
        #expect(s.executor.hitsOwnFloatingWindow(CGPoint(x: 960, y: 620)))
    }
}
