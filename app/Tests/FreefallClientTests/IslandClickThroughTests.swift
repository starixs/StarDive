import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

@MainActor
@Suite(.serialized)
struct IslandClickThroughTests {
    private let ox: Double = 50_000
    private let oy: Double = 50_000
    private var display: DisplayGeometry {
        DisplayGeometry(id: 1, x: ox, y: oy, widthPt: 1280, heightPt: 800, scale: 1)
    }

    private func rect(_ x: Double, _ y: Double, _ w: Double, _ h: Double) -> CGRect {
        CGRect(x: ox + x, y: oy + y, width: w, height: h)
    }

    private func makeSession(poster: RecordingPoster, confirmations: Bool = true) -> ClientSession {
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
        let endpoint = ScreenEndpoint(id: display.id, rect: CGRect(x: display.x, y: display.y, width: display.widthPt, height: display.heightPt), scale: 1)
        s.inventory = { DisplayTopology([endpoint], main: endpoint.id) }
        s.executor.stubReviewRecipient()
        s.executor.pointerLocation = { (self.ox + 100, self.oy + 100) }
        s.executor.floatingPassThroughRestoreDelayMs = 0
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

    @Test("Drive clicks, double-clicks, scrolls, moves, and drags pass straight through Island and Corner Answer")
    func drivePointersPassThroughIslandAndCornerAnswer() async throws {
        let poster = RecordingPoster()
        let s = makeSession(poster: poster, confirmations: true)
        let islandKey = "test_island_\(UUID().uuidString)"
        let answerKey = "test_answer_\(UUID().uuidString)"
        defer {
            OwnWindows.setIslandFrame(nil, owner: 9001)
            OwnWindows.setTakingClicks([], source: answerKey)
            OwnWindows.unregisterPassThrough(key: islandKey, owner: 9001)
            OwnWindows.unregisterPassThrough(key: answerKey, owner: 9002)
            s.close()
        }

        struct ToggleEvent: Equatable, Sendable {
            let key: String
            let enabled: Bool
        }
        final class Recorder: @unchecked Sendable {
            private let lock = NSLock()
            private var items: [ToggleEvent] = []
            func append(_ key: String, _ enabled: Bool) {
                lock.withLock { items.append(ToggleEvent(key: key, enabled: enabled)) }
            }
            func snapshot() -> [ToggleEvent] { lock.withLock { items } }
            func clear() { lock.withLock { items.removeAll() } }
        }
        let islandRect = rect(430, 10, 412, 58)
        let answerRect = rect(880, 14, 380, 180)
        let recorder = Recorder()

        OwnWindows.setIslandFrame(islandRect, owner: 9001)
        OwnWindows.setTakingClicks([answerRect], source: answerKey)
        OwnWindows.registerPassThrough(key: islandKey, owner: 9001, windowNumber: 901, frame: islandRect) { on, _ in
            recorder.append("island", on)
            return true
        }
        OwnWindows.registerPassThrough(key: answerKey, owner: 9002, windowNumber: 902, frame: answerRect) { on, _ in
            recorder.append("corner_answer", on)
            return true
        }
        s.readClickOutcome = { _ in .resolved(AXTargetSnapshot(role: "AXButton", title: "Save")) }

        // 1. Click under Dynamic Island passes through and toggles island only.
        let islandClick = try await send([
            "cmd_id": "pt_island_click", "line": "click 600 40", "mode": "drive", "frame_seq": 1,
        ], to: s)
        #expect(islandClick.ok && islandClick.via == "hid-events")
        #expect(!poster.log.isEmpty)
        await Task.yield()
        #expect(recorder.snapshot() == [ToggleEvent(key: "island", enabled: true), ToggleEvent(key: "island", enabled: false)])

        // 2. Double-click and scroll under Corner Answer pass through and toggle corner_answer only.
        recorder.clear()
        poster.clear()
        let answerDouble = try await send([
            "cmd_id": "pt_answer_double", "line": "double 1000 80", "mode": "drive", "frame_seq": 1,
        ], to: s)
        #expect(answerDouble.ok && answerDouble.via == "hid-events")
        await Task.yield()
        #expect(recorder.snapshot() == [ToggleEvent(key: "corner_answer", enabled: true), ToggleEvent(key: "corner_answer", enabled: false)])

        recorder.clear()
        let answerScroll = try await send([
            "cmd_id": "pt_answer_scroll", "line": "scroll 1000 80 0 -120", "mode": "drive", "frame_seq": 1,
        ], to: s)
        #expect(answerScroll.ok && answerScroll.via == "hid-events")
        await Task.yield()
        #expect(recorder.snapshot() == [ToggleEvent(key: "corner_answer", enabled: true), ToggleEvent(key: "corner_answer", enabled: false)])

        // 3. 2-point drag whose endpoints are outside the island, but path crosses through both panels!
        recorder.clear()
        let crossDrag = try await send([
            "cmd_id": "pt_cross_drag", "line": "drag 200 40 900 40", "mode": "drive", "frame_seq": 1,
        ], to: s)
        #expect(crossDrag.ok && crossDrag.via == "hid-events")
        await Task.yield()
        let dragEvents = recorder.snapshot()
        #expect(Set(dragEvents.map(\.key)) == Set(["island", "corner_answer"]))
        #expect(dragEvents.filter(\.enabled).count == dragEvents.filter { !$0.enabled }.count)

        // 4. Click completely outside both panels does zero pass-through toggling.
        recorder.clear()
        let outside = try await send([
            "cmd_id": "pt_outside", "line": "click 200 500", "mode": "drive", "frame_seq": 1,
        ], to: s)
        #expect(outside.ok && recorder.snapshot().isEmpty)
    }

    @Test("Gate 4 AX safety still protects risky underlying controls occluded by Dynamic Island or Corner Answer")
    func gate4StillProtectsRiskyControlUnderIsland() async throws {
        let poster = RecordingPoster()
        let s = makeSession(poster: poster, confirmations: true)
        let islandKey = "test_risky_\(UUID().uuidString)"
        defer {
            OwnWindows.setIslandFrame(nil, owner: 9003)
            OwnWindows.unregisterPassThrough(key: islandKey, owner: 9003)
            s.close()
        }
        let islandRect = rect(430, 10, 412, 58)
        OwnWindows.setIslandFrame(islandRect, owner: 9003)
        OwnWindows.registerPassThrough(key: islandKey, owner: 9003, windowNumber: 903, frame: islandRect) { _, _ in true }

        s.readClickOutcome = { _ in .resolved(AXTargetSnapshot(role: "AXButton", title: "永久删除")) }
        let out = try await send([
            "cmd_id": "risky_under_island",
            "line": "click 600 40",
            "mode": "drive",
            "frame_seq": 1,
            "confirm_handoff": true,
        ], to: s)
        #expect(!out.ok && out.error == "local_ax_guard_confirm" && out.via == "none")
        #expect(out.observed["posted"] == "0")
        #expect(poster.log.isEmpty)
    }

    @Test("Active user drag of the Dynamic Island temporarily blocks agent click on the island, then passes through once released")
    func activeUserDragBlocksOnlyWhileDragging() async throws {
        let poster = RecordingPoster()
        let s = makeSession(poster: poster, confirmations: true)
        let islandKey = "test_drag_\(UUID().uuidString)"
        defer {
            OwnWindows.setIslandFrame(nil, owner: 9004)
            OwnWindows.unregisterPassThrough(key: islandKey, owner: 9004)
            s.close()
        }
        let islandRect = rect(430, 10, 412, 58)
        OwnWindows.setIslandFrame(islandRect, owner: 9004)
        OwnWindows.registerPassThrough(key: islandKey, owner: 9004, windowNumber: 904, frame: islandRect, isDragging: true) { _, _ in true }
        s.readClickOutcome = { _ in .resolved(AXTargetSnapshot(role: "AXButton", title: "OK")) }

        let whileDragging = try await send([
            "cmd_id": "drag_blocked", "line": "click 600 40", "mode": "drive", "frame_seq": 1,
        ], to: s)
        #expect(!whileDragging.ok && whileDragging.error == "off_target_window" && whileDragging.via == "none")
        #expect(poster.log.isEmpty)

        OwnWindows.updatePassThroughDragging(key: islandKey, owner: 9004, isDragging: false)
        let afterDrag = try await send([
            "cmd_id": "after_drag", "line": "click 600 40", "mode": "drive", "frame_seq": 1,
        ], to: s)
        #expect(afterDrag.ok && afterDrag.via == "hid-events")
        #expect(!poster.log.isEmpty)
    }

    @Test("Non-pass-through StarDive window (e.g. Settings) still refuses Drive clicks with off_target_window")
    func nonPassThroughOwnWindowStillRefuses() async throws {
        let poster = RecordingPoster()
        let s = makeSession(poster: poster, confirmations: true)
        defer { s.close() }
        let settingsRect = rect(200, 200, 400, 300)
        s.executor.nonPassThroughOwnWindowAtPoint = { settingsRect.contains($0) }

        let out = try await send([
            "cmd_id": "settings_hit", "line": "click 300 300", "mode": "drive", "frame_seq": 1,
        ], to: s)
        #expect(!out.ok && out.error == "off_target_window" && out.via == "none")
        #expect(poster.log.isEmpty)
    }

    @Test("LocalAXGuard never falls back to reading StarDive own PID when no external window sits under point")
    func localAXGuardSkipsOwnPIDFallback() {
        let ownPID = ProcessInfo.processInfo.processIdentifier
        var appReadPIDs: [pid_t] = []
        let outcome = LocalAXGuard.systemAXReadOutcome(
            at: CGPoint(x: 600, y: 40),
            deadline: DispatchTime.now().uptimeNanoseconds &+ 50_000_000,
            isTrusted: { true },
            pidAtPoint: { _ in nil },
            appRead: { pid, _ in
                appReadPIDs.append(pid)
                return .resolved(AXTargetSnapshot(role: "AXButton", title: "ShouldNotRead"))
            },
            fallbackSystemRead: { _, _ in .empty }
        )
        #expect(appReadPIDs.isEmpty)
        #expect(!appReadPIDs.contains(ownPID))
        #expect(outcome == .empty)
    }

    @Test("Segment-rect intersection catches diagonal and axis-aligned drags crossing floating panels")
    func segmentIntersectsRectGeometry() {
        let rect = CGRect(x: 400, y: 10, width: 400, height: 60)
        #expect(OwnWindows.segmentIntersectsRect(CGPoint(x: 100, y: 40), CGPoint(x: 1000, y: 40), rect))
        #expect(OwnWindows.segmentIntersectsRect(CGPoint(x: 350, y: 0), CGPoint(x: 450, y: 80), rect))
        #expect(!OwnWindows.segmentIntersectsRect(CGPoint(x: 100, y: 120), CGPoint(x: 1000, y: 120), rect))
        #expect(!OwnWindows.segmentIntersectsRect(CGPoint(x: 100, y: 0), CGPoint(x: 350, y: 100), rect))
    }

    @Test("Split drag (hold mouse + move crossing Island) acquires pass-through for the crossing segment")
    func splitDragHoldMouseThenMovePassesThroughIsland() async throws {
        let poster = RecordingPoster()
        let s = makeSession(poster: poster, confirmations: false)
        let islandKey = "test_split_drag_\(UUID().uuidString)"
        defer {
            OwnWindows.setIslandFrame(nil, owner: 9010)
            OwnWindows.unregisterPassThrough(key: islandKey, owner: 9010)
            s.close()
        }
        final class Counter: @unchecked Sendable {
            private let lock = NSLock()
            var on = 0
            var off = 0
            func record(_ enabled: Bool) { lock.withLock { if enabled { on += 1 } else { off += 1 } } }
        }
        let counter = Counter()
        let islandRect = rect(430, 10, 412, 58)
        OwnWindows.setIslandFrame(islandRect, owner: 9010)
        OwnWindows.registerPassThrough(key: islandKey, owner: 9010, windowNumber: 910, frame: islandRect) { enabled, _ in
            counter.record(enabled)
            return true
        }
        s.executor.pointerLocation = { (self.ox + 200, self.oy + 40) }
        let holdOut = try await send([
            "cmd_id": "split_hold", "line": "hold mouse left", "mode": "drive", "frame_seq": 1,
        ], to: s)
        #expect(holdOut.ok)

        let moveOut = try await send([
            "cmd_id": "split_move", "line": "move 950 40", "mode": "drive", "frame_seq": 1,
        ], to: s)
        #expect(moveOut.ok && moveOut.via == "hid-events")
        await Task.yield()
        #expect(counter.on == 1 && counter.off == 1)

        let relOut = try await send([
            "cmd_id": "split_rel", "line": "release mouse", "mode": "drive", "frame_seq": 1,
        ], to: s)
        #expect(relOut.ok)
    }

    @Test("PassThroughLease fails closed with off_target_window if WindowServer never commits ignoresMouseEvents")
    func passThroughLeaseFailsClosedWhenCommitTimesOut() async throws {
        let poster = RecordingPoster()
        let s = makeSession(poster: poster, confirmations: false)
        let islandKey = "test_commit_fail_\(UUID().uuidString)"
        defer {
            OwnWindows.setIslandFrame(nil, owner: 9011)
            OwnWindows.unregisterPassThrough(key: islandKey, owner: 9011)
            s.close()
        }
        final class Counter: @unchecked Sendable {
            private let lock = NSLock()
            var on = 0
            var off = 0
            func record(_ enabled: Bool) { lock.withLock { if enabled { on += 1 } else { off += 1 } } }
        }
        let counter = Counter()
        let islandRect = rect(430, 10, 412, 58)
        OwnWindows.setIslandFrame(islandRect, owner: 9011)
        OwnWindows.registerPassThrough(
            key: islandKey,
            owner: 9011,
            windowNumber: 911,
            frame: islandRect,
            isCommitted: { _ in false }
        ) { enabled, _ in
            counter.record(enabled)
            return true
        }
        let out = try await send([
            "cmd_id": "commit_timeout", "line": "click 600 40", "mode": "drive", "frame_seq": 1,
        ], to: s)
        #expect(!out.ok && out.error == "off_target_window" && out.via == "none")
        #expect(poster.log.isEmpty)
        #expect(counter.on == 1 && counter.off == 1)
    }

    @Test("nonPassThroughTakingClicksSnapshot excludes registered pass-through corner_answer but keeps non-pass-through sources")
    func nonPassThroughTakingClicksExcludesRegisteredPassThroughSources() {
        let answerKey = "test_npt_answer_\(UUID().uuidString)"
        let drawKey = "test_npt_draw_\(UUID().uuidString)"
        let r1 = CGRect(x: 880, y: 14, width: 380, height: 180)
        let r2 = CGRect(x: 100, y: 100, width: 80, height: 80)
        defer {
            OwnWindows.setTakingClicks([], source: answerKey)
            OwnWindows.setTakingClicks([], source: drawKey)
            OwnWindows.unregisterPassThrough(key: answerKey, owner: 9012)
        }
        OwnWindows.setTakingClicks([r1], source: answerKey)
        OwnWindows.setTakingClicks([r2], source: drawKey)
        OwnWindows.registerPassThrough(key: answerKey, owner: 9012, windowNumber: 912, frame: r1) { _, _ in true }
        let snap = OwnWindows.nonPassThroughTakingClicksSnapshot()
        #expect(!snap.contains(r1))
        #expect(snap.contains(r2))
    }

    @Test("Release-only mouse commands (release mouse / release all) never abort and leave OS input stuck when Island is dragging or pass-through fails")
    func releaseOnlyMouseCommandsNeverAbortOnPassThroughFailureOrDrag() async throws {
        let poster = RecordingPoster()
        let s = makeSession(poster: poster, confirmations: false)
        let islandKey = "test_release_never_stuck_\(UUID().uuidString)"
        defer {
            OwnWindows.setIslandFrame(nil, owner: 9013)
            OwnWindows.unregisterPassThrough(key: islandKey, owner: 9013)
            s.close()
        }
        let islandRect = rect(430, 10, 412, 58)
        OwnWindows.setIslandFrame(islandRect, owner: 9013)
        // Start with commit succeeding so `hold mouse` works outside island, then move pointer under island.
        OwnWindows.registerPassThrough(
            key: islandKey,
            owner: 9013,
            windowNumber: 913,
            frame: islandRect,
            isDragging: true,
            isCommitted: { _ in false }
        ) { _, _ in true }

        s.executor.pointerLocation = { (self.ox + 200, self.oy + 40) }
        let hold1 = try await send(["cmd_id": "rel_hold1", "line": "hold mouse left", "mode": "drive", "frame_seq": 1], to: s)
        #expect(hold1.ok)

        // Move physical pointer over actively-dragged island, then issue `release mouse` — must succeed!
        poster.clear()
        s.executor.pointerLocation = { (self.ox + 600, self.oy + 40) }
        let rel1 = try await send(["cmd_id": "rel_up1", "line": "release mouse", "mode": "drive", "frame_seq": 1], to: s)
        #expect(rel1.ok && rel1.via == "hid-events")
        #expect(!poster.log.isEmpty)

        // Also test `release all` when not dragging but WindowServer commit fails (`isCommitted == false`).
        OwnWindows.updatePassThroughDragging(key: islandKey, owner: 9013, isDragging: false)
        s.executor.pointerLocation = { (self.ox + 200, self.oy + 40) }
        let hold2 = try await send(["cmd_id": "rel_hold2", "line": "hold mouse left", "mode": "drive", "frame_seq": 1], to: s)
        #expect(hold2.ok)
        poster.clear()
        s.executor.pointerLocation = { (self.ox + 600, self.oy + 40) }
        let relAll = try await send(["cmd_id": "rel_all", "line": "release all", "mode": "drive", "frame_seq": 1], to: s)
        #expect(relAll.ok && relAll.via == "hid-events")
        #expect(!poster.log.isEmpty)
    }
}
