import ApplicationServices
import CoreVideo
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Exercise the wire receiver through the final OS boundary using synthetic frames and a recording poster.
@MainActor @Suite struct LaneBDispatchTests {
    private let display = PointerDispatchTests.display

    private func session(_ poster: EventPoster, mode: InputMode = .drive,
                         provider: String? = LiveProviders.raixisStarDive,
                         confirmations: Bool = true) -> ClientSession {
        var config = SessionConfig()
        config.mode = mode
        config.captureEnabled = false
        config.inputTap = false
        config.seedDirect = true
        config.confirmations = confirmations
        let s = ClientSession(config: config, overlay: OverlayController(), poster: poster)
        s.bindOverlay()
        if let provider {
            s.startLive(provider: provider)
            s.handle(Envelope(type: EventType.liveState, ts: 0, data: ["on": true, "provider": .string(provider)]))
        }
        let endpoint = ScreenEndpoint(id: display.id, rect: CGRect(x: 0, y: 0, width: display.widthPt,
                                                                    height: display.heightPt), scale: 1)
        s.inventory = { DisplayTopology([endpoint], main: endpoint.id) }
        s.executor.stubReviewRecipient()
        s.readClickOutcome = { _ in .empty }
        s.readFocusedOutcome = { .resolved(AXTargetSnapshot(role: "AXButton", title: "取消", defaultButton: "永久删除")) }
        s.recordFrame(CapturedFrame(jpeg: Data(), seq: 1, ts: s.clock.now(), width: 1280, height: 800,
                                   display: display, changedRect: nil, lumaGrid: grid()))
        return s
    }

    private func grid(_ x: Int? = nil, y: Int = 400) -> FrameLumaGrid {
        let cols = FrameGate.cols, rows = FrameGate.rows
        var samples = [UInt8](repeating: 40, count: cols * rows * 3)
        if let x {
            let index = y * rows / 800 * cols + x * cols / 1280
            for i in 0..<3 { samples[index + i] = 240 }
        }
        return FrameLumaGrid(cols: cols, rows: rows, width: 1280, height: 800, samples: samples)
    }

    private func send(_ line: String, to s: ClientSession, sensitive: Bool = false,
                      epoch: Int? = 0, batchReadonly: Bool = false, seq: Int = 1,
                      cmdID: String = "review") async throws -> ExecOutcome {
        var result: ExecOutcome?
        s.events.commandDone = { _, out in result = out }
        var item: [String: JSONValue] = [
            "line": .string(line), "mode": .string(s.config.mode.rawValue), "cmd_id": .string(cmdID),
            "frame_seq": .number(Double(seq)), "sensitive_intent": .bool(sensitive)
        ]
        if let epoch { item["epoch"] = .number(Double(epoch)) }
        if batchReadonly { item["readonly_mode"] = false }
        s.handle(Envelope(type: EventType.commands, ts: 0, data: [
            "cmds": [.object(item)], "readonly_mode": .bool(batchReadonly)
        ]))
        let deadline = ContinuousClock.now + .seconds(2)
        while result == nil && ContinuousClock.now < deadline { await Task.yield() }
        return try #require(result)
    }

    @Test(arguments: ["click 640 400", "press return", "press cmd+delete"])
    func pausedTypedTurnCannotFallBackToLocalApproval(_ line: String) async throws {
        let poster = RecordingPoster()
        let s = session(poster, provider: nil)
        s.sendText("删除所选项目", liveProvider: LiveProviders.raixisStarDive)
        var shown = 0
        s.events.confirmationShown = { _ in shown += 1 }
        let result = try await send(line, to: s, sensitive: true, epoch: 3)
        #expect(shown == 0)
        #expect(result.error == "local_ax_guard_cancelled")
        #expect(poster.log.isEmpty)
    }

    @Test(arguments: ["hold return", "hold space", "press return"])
    func highRiskKeyWhenFocusIsIncomplete(_ line: String) async throws {
        let poster = RecordingPoster()
        let s = session(poster)
        s.lastFocus = (role: "AXButton", title: "确定", context: "确认删除这个项目？")
        s.readFocusedOutcome = {
            line == "press return" ? .empty : .resolved(AXTargetSnapshot(role: "AXButton", title: "永久删除"))
        }
        let result = try await send(line, to: s)
        #expect(result.error == "local_ax_guard_cancelled")
        #expect(poster.log.isEmpty)
        _ = s.executor.releaseAll()
    }

    @Test(arguments: ["click 640 400", "move 640 400", "release all"])
    func batchReadOnlyCannotBeDowngradedByCommand(_ line: String) async throws {
        let poster = RecordingPoster()
        let s = session(poster)
        let result = try await send(line, to: s, batchReadonly: true)
        #expect(result.error == "readonly_mode")
        #expect(poster.log.isEmpty)
    }

    @Test func resumingAudioKeepsEpochUntilTheTaskReallyRetires() {
        let s = session(RecordingPoster())
        let provider = LiveProviders.raixisStarDive
        let gate = s.finalReviewGate
        #expect(gate.checkTemporalAndEpoch(frameTs: 0, epoch: 3).isAllowed)
        s.stopLive(keepTask: true)
        s.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": false, "audio_on": false, "task_active": true, "provider": .string(provider)
        ]))
        #expect(s.hasExplicitDrainingTask)
        s.startLive(provider: provider)
        s.handle(Envelope(type: EventType.liveState, ts: 2, data: [
            "on": true, "audio_on": true, "task_active": true, "provider": .string(provider)
        ]))
        #expect(!s.hasDrainingLive)
        #expect(gate.minAcceptedEpoch == 3)
        #expect(gate.evaluateAnnotation(frameTs: 2, epoch: 2).errorCode == "stale_context")
        s.stopLive()
        s.handle(Envelope(type: EventType.liveState, ts: 3, data: ["on": false, "provider": .string(provider)]))
        s.startLive(provider: provider)
        s.handle(Envelope(type: EventType.liveState, ts: 4, data: ["on": true, "provider": .string(provider)]))
        #expect(gate.minAcceptedEpoch == 0)
    }

    @Test func serverActivityFencesOldFramesWithoutGuessingANewEpoch() async throws {
        let poster = RecordingPoster()
        let s = session(poster)
        let gate = s.finalReviewGate
        #expect(gate.checkTemporalAndEpoch(frameTs: 0, epoch: 3).isAllowed)
        s.handle(Envelope(type: EventType.liveActivity, ts: 0, data: [
            "who": "agent", "active": false, "interrupted": true, "cancel_actions": true
        ]))
        #expect(gate.minAcceptedEpoch == 3)
        #expect(gate.checkTemporalAndEpoch(frameTs: 0, epoch: 3).errorCode == "stale_context")
        s.history.record(seq: 2, ts: s.clock.now(), changedRect: [])
        #expect(gate.evaluateAnnotation(frameTs: s.clock.now(), epoch: 3).isAllowed)
        #expect(gate.checkTemporalAndEpoch(frameTs: s.clock.now(), epoch: 4).isAllowed)
        #expect(gate.evaluateAnnotation(frameTs: s.clock.now(), epoch: 3).errorCode == "stale_context")
        #expect(poster.log.isEmpty)
    }

    @Test(arguments: ["fresh", "expired", "differentDisplay", "priorCommand"])
    func onlyFreshFocusFromThisSurfaceCanEscalateTimeout(_ kind: String) async throws {
        let poster = RecordingPoster()
        let s = session(poster)
        s.lastFocus = (role: "AXButton", title: "确定", context: "确认删除项目？")
        if kind == "expired" { s.lastFocusReadAt = s.clock.now() - 2 }
        if kind == "priorCommand" { s.lastFocusAfter = "old" }
        if kind == "differentDisplay" {
            let next = DisplayGeometry(id: 9, x: 0, y: 0, widthPt: 800, heightPt: 600, scale: 1)
            s.recordFrame(CapturedFrame(jpeg: Data(), seq: 2, ts: s.clock.now(), width: 800,
                                        height: 600, display: next, changedRect: nil))
            #expect(s.lastFocus == nil)
        }
        s.readFocusedOutcome = { .timedOut }
        let out = try await send("press return", to: s, seq: kind == "differentDisplay" ? 2 : 1)
        #expect(out.ok == (kind != "fresh"))
        #expect(poster.log.isEmpty == (kind == "fresh"))
    }

    @Test(arguments: ["timeout", "empty", "shortcut"])
    func approvalCannotTransferToAnotherProcess(_ kind: String) async throws {
        let poster = RecordingPoster()
        let s = session(poster, mode: .background)
        var current = ProcessIdentity(pid: 2111111111, startSec: 10, startUsec: 0)
        s.executor.screenClickProcess = { _ in current }
        s.executor.lastPID = current.pid
        s.executor.processIdentity = { _ in current }
        s.executor.targetAlive = { $0 == current }
        s.executor.preferAX = false
        s.readAppClickOutcome = { _, _ in kind == "timeout" ? .timedOut : .empty }
        let item: [String: JSONValue] = [
            "cmd_id": "first", "line": kind == "shortcut" ? "press cmd+delete" : "click 640 400",
            "mode": "background", "frame_seq": 1, "epoch": 0, "sensitive_intent": true, "confirm_handoff": true
        ]
        let first = try await sendReviewCommand(item, to: s)
        let token = try #require(first.observed["confirm_token"])
        current = ProcessIdentity(pid: current.pid, startSec: 11, startUsec: 0)
        let result = try await sendReviewCommand(item, to: s, token: token)
        #expect(result.error == "stale_target")
        #expect(poster.log.isEmpty)
    }

    nonisolated private static func inspectFrames(_ change: String) async throws -> [CapturedFrame] {
        let area = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1512, heightPt: 982, scale: 2)
        var frames = [CapturedFrame]()
        var options = CaptureOptions()
        options.emitTileGrid = false
        let capture = ScreenCapturer(options: options, clock: SessionClock()) { frames.append($0) }
        defer { capture.stop() }
        capture.display = area
        capture.fullDisplay = area
        capture.secureFields = { _ in .mask([]) }
        capture.setStarDiveSampling(true)
        #expect(!capture.configuration(for: area).showsCursor)
        #expect(!capture.configuration(for: area, maxEdge: 2048).showsCursor)

        func picture(_ width: Int, _ height: Int, _ content: String) throws -> CVPixelBuffer {
            var buffer: CVPixelBuffer?
            try #require(CVPixelBufferCreate(nil, width, height, kCVPixelFormatType_32BGRA, nil, &buffer) == kCVReturnSuccess)
            let pb = try #require(buffer)
            CVPixelBufferLockBaseAddress(pb, [])
            defer { CVPixelBufferUnlockBaseAddress(pb, []) }
            let base = try #require(CVPixelBufferGetBaseAddress(pb))
            for y in 0..<height {
                let row = base.advanced(by: y * CVPixelBufferGetBytesPerRow(pb)).assumingMemoryBound(to: UInt32.self)
                row.update(repeating: content == "page" ? 0xff333333 : 0xffeeeeee, count: width)
                let dy = abs(y - height / 2 - (content == "scroll" ? 18 : 0))
                if content == "corners" && (y < 20 || y >= height - 20) {
                    row.advanced(by: y < 20 ? 0 : width - 20).update(repeating: 0xff000000, count: 20)
                }
                if content == "popup", dy < width / 20 {
                    row.advanced(by: width / 3).update(repeating: 0xff303030, count: width / 3)
                } else if dy < width / 100 {
                    // A subpixel edge crosses the two different point-sampling phases.
                    let edge = width / 2 + (content == "button" ? width / 90 : width / 500)
                    row.advanced(by: width / 2 - width / 50).update(
                        repeating: 0xff222222, count: edge - (width / 2 - width / 50))
                    if content != "button" { row[edge] = width == 1280 ? 0xff888888 : 0xffeeeeee }
                    if content == "icon" && dy < 5 {
                        row.advanced(by: width / 2 - 12).update(repeating: 0xffeeeeee, count: 8)
                    }
                }
            }
            return pb
        }

        let cruise = try picture(1280, 831, "static")
        let inspect = try picture(2048, 1330, ["dismissed", "revert"].contains(change) ? "popup" : "static")
        let after = try picture(1280, 831, change == "revert" ? "popup" : change)
        capture.queue.sync {
            capture.now = { 0 }
            capture.process(cruise, status: .complete, displayTime: nil, captured: 0)
            capture.now = { 0.1 }
            capture.process(inspect, status: .complete, displayTime: nil, captured: 0.1, fromSnapshot: true, maxEdge: 2048)
            capture.now = { 0.4 }
            capture.process(after, status: .complete, displayTime: nil, captured: 0.4)
        }
        if change == "static" {
            #expect(frames.count == 2)
            capture.queue.sync {
                capture.now = { 1.2 }
                capture.process(after, status: .idle, displayTime: nil, captured: 1.2)
            }
            #expect(frames.last?.lumaGrid?.width == 1280)
            // Two distant edits produce a real full-screen diff around an unchanged target.
            let corners = try picture(1280, 831, "corners")
            capture.queue.sync {
                capture.now = { 1.5 }
                capture.process(corners, status: .complete, displayTime: nil, captured: 1.5)
            }
            #expect(frames.last?.changedRect == [0, 0, 1280, 831])
        } else if change == "revert" {
            capture.queue.sync {
                capture.now = { 0.7 }
                capture.process(cruise, status: .complete, displayTime: nil, captured: 0.7)
            }
        }
        try #require(frames.count == (["static", "revert"].contains(change) ? 4 : 3))
        #expect(frames[1].width == 2048 && frames[1].height == 1330)
        #expect(frames[2].width == 1280 && frames[2].height == 831)
        return frames
    }

    @Test(.serialized, arguments: ["static", "button", "icon", "popup", "dismissed", "scroll", "page", "revert"])
    func inspectToCruiseClick(_ change: String) async throws {
        let frames = try await Self.inspectFrames(change)
        let poster = RecordingPoster()
        let s = session(poster)
        s.history = FrameHistory()
        for frame in frames { s.recordFrame(frame) }
        let out = try await send("click 1024 665", to: s, seq: 2)
        #expect(out.ok == (change == "static"))
        #expect(out.error == (change == "static" ? nil : "stale_target"))
        #expect(poster.log.filter { $0.0.kind == .mouseDown }.count == (change == "static" ? 1 : 0))
    }

    @Test(arguments: [1, 4]) func distinguishCaretFromStatusLight(rows: Int) async throws {
        let poster = RecordingPoster()
        let s = session(poster)
        var samples = grid().samples
        for row in 78..<(78 + rows) { samples[row * FrameGate.cols + 128] = 255 }
        let caret = FrameLumaGrid(cols: FrameGate.cols, rows: FrameGate.rows, width: 1280, height: 800, samples: samples)
        s.history.record(seq: 2, ts: s.clock.now(), changedRect: [640, 390, 1, 20], grid: caret, display: display)
        let result = try await send("click 640 400", to: s)
        #expect(result.ok == (rows == 4))
        #expect(poster.log.filter { $0.0.kind == .mouseDown }.count == (rows == 4 ? 1 : 0))
    }

    @Test(.serialized, arguments: ["click 640 400", "drag 640 400 900 400", "drag 900 400 640 400"], [false, true])
    func hoverMutationIsCheckedAgainBeforeButtonDown(line: String, weakHover: Bool) async throws {
        final class HoverPoster: EventPoster {
            var sent: [OSEvent.Kind] = []
            var onMove: () -> Void = {}
            func post(_ event: OSEvent, to target: PostTarget) {
                sent.append(event.kind)
                if event.kind == .mouseMove { onMove() }
            }
        }
        let poster = HoverPoster()
        let s = session(poster)
        let next = weakHover ? FrameLumaGrid(cols: FrameGate.cols, rows: FrameGate.rows, width: 1280, height: 800,
                                             samples: grid(640).samples.map { $0 == 240 ? 52 : $0 }) : grid(640)
        let area = display
        poster.onMove = { [weak s] in
            guard let s else { return }
            s.history.record(seq: 2, ts: s.clock.now(), changedRect: [640, 400, 15, 5], grid: next, display: area)
        }
        let result = try await send(line, to: s)
        let hoveringSource = line != "drag 900 400 640 400"
        if weakHover && hoveringSource {
            #expect(result.ok)
            let buttons = poster.sent.filter { $0 != .mouseDrag && $0 != .sleep }
            #expect(buttons == [.mouseMove, .mouseDown, .mouseUp])
            #expect(poster.sent.contains(.mouseDrag) == line.hasPrefix("drag"))
            return
        }
        #expect(result.error == "stale_target")
        #expect(result.via == "hid-events" && result.observed["posted"] == "1")
        #expect(poster.sent == [.mouseMove])
    }

    @Test("Moderate post-move hover highlight passes standard clicks while high-risk and popup hijacks still veto")
    func moderateHoverHighlightAllowsStandardClickButHighRiskRemainsStrict() async throws {
        final class HoverPoster: EventPoster {
            var sent: [OSEvent.Kind] = []
            var onMove: () -> Void = {}
            func post(_ event: OSEvent, to target: PostTarget) {
                sent.append(event.kind)
                if event.kind == .mouseMove { onMove() }
            }
        }
        func runHover(line: String, hoveredLuma: UInt8, sensitive: Bool,
                      postMoveTitle: String = "保存") async throws -> (ExecOutcome, [OSEvent.Kind]) {
            let poster = HoverPoster()
            let s = session(poster)
            var currentTitle = "保存"
            s.readClickOutcome = { _ in .resolved(AXTargetSnapshot(role: "AXButton", title: currentTitle)) }
            let next = FrameLumaGrid(cols: FrameGate.cols, rows: FrameGate.rows, width: 1280, height: 800,
                                     samples: grid(640).samples.map { $0 == 240 ? hoveredLuma : $0 })
            let area = display
            poster.onMove = { [weak s] in
                guard let s else { return }
                currentTitle = postMoveTitle
                s.history.record(seq: 2, ts: s.clock.now(), changedRect: [640, 400, 15, 5], grid: next, display: area)
            }
            let out = try await send(line, to: s, sensitive: sensitive)
            return (out, poster.sent)
        }

        // Standard click with realistic UI hover tint (40 -> 76, delta 36 <= 48) and unchanged AX target succeeds.
        let (standardHover, standardEvents) = try await runHover(line: "click 640 400", hoveredLuma: 76, sensitive: false)
        #expect(standardHover.ok)
        #expect(standardEvents == [.mouseMove, .mouseDown, .mouseUp])

        // Same-process low-contrast target swap (delta 36 <= 48, AX title "保存" -> "取消") vetoes before mouseDown.
        let (swappedHover, swappedEvents) = try await runHover(
            line: "click 640 400", hoveredLuma: 76, sensitive: false, postMoveTitle: "取消"
        )
        #expect(swappedHover.error == "stale_target")
        #expect(swappedEvents == [.mouseMove])

        // Sensitive click stays strict (delta 36 > 16) and vetoes before mouseDown.
        let (sensitiveHover, sensitiveEvents) = try await runHover(line: "click 640 400", hoveredLuma: 76, sensitive: true)
        #expect(sensitiveHover.error == "stale_target")
        #expect(sensitiveEvents == [.mouseMove])

        // High-contrast hover hijack (40 -> 140, delta 100 > 48) still vetoes standard clicks.
        let (hijackHover, hijackEvents) = try await runHover(line: "click 640 400", hoveredLuma: 140, sensitive: false)
        #expect(hijackHover.error == "stale_target")
        #expect(hijackEvents == [.mouseMove])

        // Non-hovered drag destination (changed at 640,400 while cursor moved to 900,400) stays strict.
        let (dropChanged, dropEvents) = try await runHover(line: "drag 900 400 640 400", hoveredLuma: 76, sensitive: false)
        #expect(dropChanged.error == "stale_target")
        #expect(dropEvents == [.mouseMove])

        // Closed-curve polyline drag (start == end at 640,400) must NOT relax the drop endpoint.
        let (closedCurve, closedEvents) = try await runHover(
            line: "drag 640 400 900 400 640 400", hoveredLuma: 76, sensitive: false
        )
        #expect(closedCurve.error == "stale_target")
        #expect(closedEvents == [.mouseMove])

        // Empty AX snapshots before and after move provide no control identity evidence -> fail closed.
        let emptyPoster = HoverPoster()
        let emptySession = session(emptyPoster)
        emptySession.readClickOutcome = { _ in .empty }
        let modGrid = FrameLumaGrid(cols: FrameGate.cols, rows: FrameGate.rows, width: 1280, height: 800,
                                    samples: grid(640).samples.map { $0 == 240 ? 76 : $0 })
        let area = display
        emptyPoster.onMove = { [weak emptySession] in
            guard let emptySession else { return }
            emptySession.history.record(seq: 2, ts: emptySession.clock.now(), changedRect: [640, 400, 15, 5], grid: modGrid, display: area)
        }
        let emptyOut = try await send("click 640 400", to: emptySession)
        #expect(emptyOut.error == "stale_target")
        #expect(emptyPoster.sent == [.mouseMove])

        // Frame 3 high-contrast hijack arriving DURING the post-hover AX recheck must still veto before mouseDown.
        let racePoster = HoverPoster()
        let raceSession = session(racePoster)
        let hijackGrid = FrameLumaGrid(cols: FrameGate.cols, rows: FrameGate.rows, width: 1280, height: 800,
                                       samples: grid(640).samples.map { $0 == 240 ? 140 : $0 })
        var axReadCount = 0
        raceSession.readClickOutcome = { [weak raceSession] _ in
            axReadCount += 1
            if axReadCount == 2, let raceSession {
                raceSession.history.record(seq: 3, ts: raceSession.clock.now(), changedRect: [640, 400, 15, 5], grid: hijackGrid, display: area)
            }
            return .resolved(AXTargetSnapshot(role: "AXButton", title: "保存"))
        }
        racePoster.onMove = { [weak raceSession] in
            guard let raceSession else { return }
            raceSession.history.record(seq: 2, ts: raceSession.clock.now(), changedRect: [640, 400, 15, 5], grid: modGrid, display: area)
        }
        let raceOut = try await send("click 640 400", to: raceSession)
        #expect(raceOut.error == "stale_target")
        #expect(racePoster.sent == [.mouseMove])
    }

    @Test("Gate 3 allows a re-observed non-risky click on continuous animation while keeping drags, sensitive, risky, and changed targets strict")
    func gate3ContinuousAnimationReobservationAllowsIdenticalNonRiskyClick() async throws {
        let poster = RecordingPoster()
        let s = session(poster)
        var currentSnap = AXTargetSnapshot(role: "AXButton", title: "播放")
        s.readClickOutcome = { _ in .resolved(currentSnap) }
        let area = display
        let frame2 = FrameLumaGrid(cols: FrameGate.cols, rows: FrameGate.rows, width: 1280, height: 800,
                                   samples: grid(640).samples.map { $0 == 240 ? 100 : $0 })
        let frame3 = FrameLumaGrid(cols: FrameGate.cols, rows: FrameGate.rows, width: 1280, height: 800,
                                   samples: grid(640).samples.map { $0 == 240 ? 180 : $0 })
        let frame4 = FrameLumaGrid(cols: FrameGate.cols, rows: FrameGate.rows, width: 1280, height: 800,
                                   samples: grid(640).samples.map { $0 == 240 ? 60 : $0 })

        // Frame 2 mutates pixels under (640, 400) before Click #1 (against seq=1): MUST veto first hit!
        s.history.record(seq: 2, ts: s.clock.now(), changedRect: [620, 380, 40, 40], grid: frame2, display: area)
        s.frames[2] = s.frames[1]
        let first = try await send("click 640 400", to: s, seq: 1, cmdID: "c1")
        #expect(!first.ok && first.error == "stale_target" && first.via == "none")
        #expect(s.finalReviewGate.stats.vetoedGate3SurfaceMutation == 1)

        // Replaying the SAME seq=1 without observing a newer frame MUST still veto!
        let sameSeqReplay = try await send("click 640 400", to: s, seq: 1, cmdID: "c2")
        #expect(!sameSeqReplay.ok && sameSeqReplay.error == "stale_target")

        // Frame 3 mutates again during inference for Click #2 (against strictly newer seq=2) on identical "播放" button:
        // Gate 3 recognizes continuous animation on the exact same non-risky control and allows the click!
        s.history.record(seq: 3, ts: s.clock.now(), changedRect: [620, 380, 40, 40], grid: frame3, display: area)
        s.frames[3] = s.frames[1]
        let second = try await send("click 640 400", to: s, seq: 2, cmdID: "c3")
        #expect(second.ok)

        // Security invariants stay strictly fail-closed on animated targets:
        // 1) Risky button ("删除") never qualifies for animated Gate 3 bypass.
        currentSnap = AXTargetSnapshot(role: "AXButton", title: "删除")
        s.history.record(seq: 4, ts: s.clock.now(), changedRect: [620, 380, 40, 40], grid: frame4, display: area)
        s.frames[4] = s.frames[1]
        let risky1 = try await send("click 640 400", to: s, seq: 2, cmdID: "c4")
        #expect(!risky1.ok && risky1.error == "stale_target")
        let risky2 = try await send("click 640 400", to: s, seq: 3, cmdID: "c5")
        #expect(!risky2.ok && risky2.error == "stale_target")

        // 2) Control swap between veto #1 ("播放") and click #2 ("取消") still vetoes!
        currentSnap = AXTargetSnapshot(role: "AXButton", title: "播放")
        let swap1 = try await send("click 640 400", to: s, seq: 2, cmdID: "c6")
        #expect(!swap1.ok && swap1.error == "stale_target")
        currentSnap = AXTargetSnapshot(role: "AXButton", title: "取消")
        let swap2 = try await send("click 640 400", to: s, seq: 3, cmdID: "c7")
        #expect(!swap2.ok && swap2.error == "stale_target")

        // 3) Sensitive intent stays strictly fail-closed even on identical non-risky button!
        currentSnap = AXTargetSnapshot(role: "AXButton", title: "播放")
        let sens1 = try await send("click 640 400", to: s, seq: 2, cmdID: "c8")
        #expect(!sens1.ok && sens1.error == "stale_target")
        let sens2 = try await send("click 640 400", to: s, sensitive: true, seq: 3, cmdID: "c9")
        #expect(!sens2.ok && sens2.error == "stale_target")

        // 4) Generic container (`AXWebArea`) stays fail-closed!
        currentSnap = AXTargetSnapshot(role: "AXWebArea", title: "Video Page")
        let web1 = try await send("click 640 400", to: s, seq: 2, cmdID: "c10")
        #expect(!web1.ok && web1.error == "stale_target")
        let web2 = try await send("click 640 400", to: s, seq: 3, cmdID: "c11")
        #expect(!web2.ok && web2.error == "stale_target")
    }

    @Test("Drive click hitting StarDive own floating window reports off_target_window with own_floating_window observed reason")
    func ownFloatingWindowRefusalIncludesStructuralReason() async throws {
        let poster = RecordingPoster()
        let s = session(poster)
        let mapped = try #require(s.frames[1]).toGlobal(640, 400)
        s.executor.hitsOwnFloatingWindow = { pt in abs(pt.x - mapped.x) <= 20 && abs(pt.y - mapped.y) <= 20 }
        let out = try await send("click 640 400", to: s, seq: 1, cmdID: "own1")
        #expect(!out.ok)
        #expect(out.error == "off_target_window")
        #expect(out.via == "none")
        #expect(out.observed["posted"] == "0")
        #expect(out.observed["reason"] == "own_floating_window")
    }

    @Test func sensitiveReturnWithGenericDefaultAndCancelFocusRequiresReview() async throws {
        let poster = RecordingPoster()
        let s = session(poster)
        s.readFocusedOutcome = { .resolved(AXTargetSnapshot(role: "AXButton", title: "取消", defaultButton: "确定")) }
        let result = try await send("press return", to: s, sensitive: true)
        #expect(result.error == "local_ax_guard_cancelled")
        #expect(poster.log.isEmpty)
    }

    @Test func changingTheKeyboardRecipientDuringAXReadRefusesTheKey() async throws {
        let poster = RecordingPoster()
        let s = session(poster)
        var pid: pid_t = 42
        s.executor.frontmostPID = { pid }
        s.executor.processIdentity = { ProcessIdentity(pid: $0, startSec: 10, startUsec: 0) }
        s.readFocusedOutcome = {
            pid = 43
            return .resolved(AXTargetSnapshot(role: "AXTextField", title: "搜索"))
        }
        let result = try await send("press return", to: s)
        #expect(result.error == "stale_target")
        #expect(poster.log.isEmpty)
    }

    @Test(arguments: ["drag", "move", "offset", "no-prompts", "late"])
    func rejectChangedPatchBeforeDispatch(_ kind: String) async throws {
        let poster = RecordingPoster()
        let s = session(poster, mode: kind == "late" ? .background : .drive,
                        provider: kind == "drag" ? LiveProviders.seedRealtime : LiveProviders.raixisStarDive,
                        confirmations: kind != "no-prompts")
        let x = kind == "offset" ? 655 : 640
        let next = grid(x)
        var gate = FrameGate()
        gate.commit(grid().samples)
        let changed = try #require(gate.diff(next.samples, width: 1280, height: 800))
        let update = {
            s.history.record(seq: 2, ts: s.clock.now(), changedRect: changed, grid: next, display: self.display)
        }
        if kind == "late" {
            let target = ProcessIdentity(pid: 2111111111, startSec: 10, startUsec: 0)
            s.executor.screenClickProcess = { _ in target }
            s.executor.targetAlive = { _ in true }
            s.readAppClickOutcome = { _, _ in .empty }
            s.executor.pixelHit = { _, _ in update(); return nil }
        } else {
            update()
        }
        let line = kind == "move" ? "move 640 400" : "click 640 400"
        let result = try await send(kind == "drag" ? "drag 100 100 640 400" : line,
                                    to: s, epoch: kind == "drag" ? nil : 0)
        #expect(result.error == "stale_target")
        #expect(poster.log.isEmpty)
    }
}

extension Executor {
    /// No real app lookup in tests that approve a drive-mode prompt.
    func stubReviewRecipient() {
        let process = ProcessIdentity(pid: 2111111111, startSec: 1, startUsec: 0)
        screenClickProcess = { _ in process }
        targetAlive = { $0 == process }
        frontmostPID = { process.pid }
        processIdentity = { $0 == process.pid ? process : nil }
    }
}

@Suite struct LaneBNativeBoundaryTests {
    @Test func interruptionDuringKeyTargetCheckPreventsKeyDown() {
        let poster = RecordingPoster()
        let ex = Executor(mode: .drive, poster: poster)
        var interrupted = false
        ex.activePreDispatchCheck = { interrupted ? "stale_context" : nil }
        #expect(throws: Executor.FinalReviewVetoed.self) {
            try ex.postAll([OSEvent(.keyDown, key: "return")], to: .system, beforeKey: {
                interrupted = true
                return true
            })
        }
        #expect(poster.log.isEmpty)
    }

    @Test func backgroundCancellationAfterFirstKeyReportsPartialDelivery() {
        final class StopAfterKey: EventPoster {
            weak var executor: Executor?
            var keys: [OSEvent.Kind] = []
            func post(_ e: OSEvent, to target: PostTarget) {
                keys.append(e.kind)
                if e.kind == .keyDown { executor?.cancel() }
            }
        }
        let recorder = StopAfterKey()
        let ex = Executor(mode: .background, poster: recorder)
        recorder.executor = ex
        ex.preferAX = false
        ex.lastPID = 2111111111
        let out = ex.execute(.press(keys: ["cmd", "s"]), mapping: nil)
        #expect(!out.ok)
        #expect(out.via == "pid-events")
        #expect(out.postedAt != nil)
        #expect(out.observed["posted"] == "1")
        #expect(recorder.keys == [.keyDown, .keyUp])
        #expect(ex.held.isEmpty)
    }

    @Test(arguments: ["select", "replace"])
    func interruptedAXSelectionMakesNoFurtherWrite(_ step: String) throws {
        let input = BackgroundSelectAllTests.Field()
        let ex = Executor(mode: .background, poster: RecordingPoster())
        let field = input.field()
        if step == "replace" {
            try #require(ex.selectAll(field: field, pid: 42, planned: []) { _ in true }.ok)
        }
        ex.activePreDispatchCheck = { "stale_context" }
        let before = input.range
        let out: ExecOutcome
        if step == "select" {
            out = ex.selectAll(field: field, pid: 42, planned: []) { _ in true }
        } else {
            let selection = try #require(ex.selectedAll)
            out = ex.replaceSelection(selection, text: "replacement", pid: 42, requested: nil, planned: [])
        }
        #expect(out.error == "stale_context")
        #expect(input.range == before)
        #expect(input.writes.isEmpty)
    }

    @Test(arguments: ["beforeSelection", "finalAXRead"])
    func directoryVetoBeforeEachNativeWrite(_ phase: String) {
        let ex = Executor(mode: .background, poster: RecordingPoster())
        let target = ProcessIdentity(pid: 2111111111, startSec: 2, startUsec: 3)
        ex.targetAlive = { $0 == target }
        ex.frontmostPID = { nil }
        var selected = 0, pressed = 0
        var finalRead = false, interrupted = phase == "beforeSelection"
        ex.activePreDispatchCheck = { interrupted ? "stale_context" : nil }
        let hit = Executor.FileRowHit(
            pid: target.pid, frame: CGRect(x: 0, y: 0, width: 100, height: 30), enabled: true,
            stillMatches: { true }, select: { selected += 1; return true },
            readyForKeys: { if finalRead { interrupted = true }; return true },
            listFocused: { true }, isDirectoryTarget: true
        )
        let out = ex.openFolder(hit, at: CGPoint(x: 10, y: 10), target: target) {
            .available(recheck: { finalRead = true; return true }, press: { pressed += 1; return .success })
        }
        #expect(out.error == "stale_context")
        #expect(selected == (phase == "beforeSelection" ? 0 : 1))
        #expect(pressed == 0)
    }
}

extension LaneBNativeBoundaryTests {
    @Test(arguments: ["focus", "fallback", "insert"])
    func elementFallbackRetainsVeto(_ stage: String) {
        let poster = RecordingPoster()
        let ex = Executor(mode: .drive, poster: poster)
        ex.frontmostPID = { 42 }
        var revoked = stage == "focus"
        var writes = 0
        ex.activePreDispatchCheck = { revoked ? "stale_context" : nil }
        let out = ex.typeIntoElement("abc", pid: 42, mapping: nil, focus: {
            if revoked { Issue.record("Focus after veto") }
            if stage == "fallback" { revoked = true; return false }
            return true
        }, axInsert: {
            revoked = true
            return nil
        }, clickCenter: {
            writes += 1
            return ExecOutcome(ok: true, via: "test")
        })
        #expect(out.error == "stale_context")
        #expect(poster.log.isEmpty)
        #expect(writes == 0)
    }

    @Test func nestedExecuteRestoresOuterCheck() {
        let poster = RecordingPoster()
        let ex = Executor(mode: .drive, poster: poster)
        var blocked = false
        ex.activePreDispatchCheck = { blocked ? "stale_context" : nil }
        #expect(ex.execute(.say(text: "ready"), mapping: nil).ok)
        blocked = true
        let out = ex.execute(.press(keys: ["return"]), mapping: nil)
        #expect(out.error == "stale_context" && out.via == "none")
        #expect(poster.log.isEmpty)
    }

    @MainActor @Test func idleDoubleEscapeRecordsOneStopAndTapFailureRefusesDrive() throws {
        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.captureEnabled = false
        let session = ClientSession(config: cfg, overlay: nil, poster: RecordingPoster())
        session.start(installTap: { _ in false }, ready: { Issue.record("Connected without takeover tap") })
        #expect(session.tap == nil)
        session.start(installTap: { _ in true }, ready: {})
        let tap = try #require(session.tap)
        for t in [1.0, 1.15] {
            tap.handle(ObservedInput(kind: .keyDown, keyCode: Keys.escapeKeyCode, userData: 0, time: t))
        }
        #expect(session.finalReviewGate.stats.interruptsRecorded == 1)
        #expect(session.finalReviewGate.lastInterruptTs == 1.15)
    }
}
