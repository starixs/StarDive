import AppKit
import ApplicationServices
import Foundation
import FreefallCore
import Testing
@testable import FreefallClient

@Suite("Drive Mode AX-First & Mouse-Fallback")
struct DriveAXFirstTests {
    private static let display = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1280, heightPt: 800, scale: 1)
    private static let map = Mapping(shotW: 1280, shotH: 800, display: display)

    @Test("Foreground drive left-click invokes native AXPress without moving physical mouse")
    func driveClickUsesAXPressWithoutMovingMouse() {
        let poster = RecordingPoster()
        let ex = Executor(mode: .drive, poster: poster)
        let target = ProcessIdentity(pid: 42, startSec: 1, startUsec: 0)
        ex.frontmostPID = { 42 }
        ex.processIdentity = { $0 == 42 ? target : nil }
        ex.targetAlive = { $0 == target }
        ex.screenClickProcess = { _ in target }

        var pressCalls = 0
        ex.pixelHit = { pid, pt in
            #expect(pid == 42)
            #expect(abs(pt.x - 640.5) < 1 && abs(pt.y - 400.5) < 1)
            return Executor.PixelHit(
                pid: pid,
                frame: CGRect(x: 600, y: 380, width: 80, height: 40),
                enabled: true,
                press: {
                    pressCalls += 1
                    return .success
                }
            )
        }

        let out = ex.execute(.click(x: 640, y: 400, button: .left, count: 1), mapping: Self.map, commandID: "c_1")
        #expect(out.ok)
        #expect(out.via == "ax-press")
        #expect(pressCalls == 1)
        #expect(poster.log.isEmpty, "Physical mouse must not move or click when native AXPress succeeds")
        #expect(out.observed["screen_x"] != nil && out.observed["screen_y"] != nil)
    }

    @Test("Foreground drive click on non-frontmost window activates target app first, then invokes AXPress without mouse move")
    func driveClickActivatesNonFrontmostWindowBeforeAXPress() {
        let poster = RecordingPoster()
        let ex = Executor(mode: .drive, poster: poster)
        let target = ProcessIdentity(pid: 55, startSec: 2, startUsec: 0)
        var currentFront: pid_t = 42
        ex.frontmostPID = { currentFront }
        ex.processIdentity = { $0 == 55 ? target : nil }
        ex.targetAlive = { $0 == target }
        ex.screenClickProcess = { _ in target }

        var activated: [pid_t] = []
        ex.activateProcess = { pid in
            activated.append(pid)
            currentFront = pid
            return true
        }

        var pressCalls = 0
        ex.pixelHit = { pid, _ in
            Executor.PixelHit(
                pid: pid,
                frame: CGRect(x: 100, y: 100, width: 120, height: 40),
                enabled: true,
                press: {
                    #expect(currentFront == 55, "Window must be activated before AXPress")
                    pressCalls += 1
                    return .success
                }
            )
        }

        let out = ex.execute(.click(x: 140, y: 120, button: .left, count: 1), mapping: Self.map, commandID: "c_2")
        #expect(out.ok)
        #expect(out.via == "ax-press")
        #expect(activated == [55])
        #expect(pressCalls == 1)
        #expect(poster.log.isEmpty)
    }

    @Test("Foreground drive click obeys R-ERR-05: falls back to physical mouse on canvas, disabled AX control, or unsupported AXPress; stops on ambiguous failure")
    func driveClickFallbackAndAmbiguousFailureContract() {
        let poster = RecordingPoster()
        let ex = Executor(mode: .drive, poster: poster)
        let target = ProcessIdentity(pid: 42, startSec: 1, startUsec: 0)
        ex.frontmostPID = { 42 }
        ex.processIdentity = { $0 == 42 ? target : nil }
        ex.targetAlive = { $0 == target }
        ex.screenClickProcess = { _ in target }

        // 1. No native AX control (canvas / custom Web area) -> physical mouse fallback
        ex.pixelHit = { _, _ in nil }
        let canvasOut = ex.execute(.click(x: 300, y: 200, button: .left, count: 1), mapping: Self.map)
        #expect(canvasOut.ok && canvasOut.via == "hid-events")
        #expect(poster.log.filter { $0.0.kind == .mouseDown }.count == 1)

        // 2. Disabled AX control in Drive mode -> R-ERR-05 forbids element_disabled refusal; falls back to mouse
        poster.clear()
        var disabledPressed = 0
        ex.pixelHit = { pid, _ in
            Executor.PixelHit(
                pid: pid,
                frame: CGRect(x: 280, y: 180, width: 60, height: 40),
                enabled: false,
                press: {
                    disabledPressed += 1
                    return .success
                }
            )
        }
        let disabledOut = ex.execute(.click(x: 300, y: 200, button: .left, count: 1), mapping: Self.map)
        #expect(disabledOut.ok && disabledOut.via == "hid-events")
        #expect(disabledPressed == 0)
        #expect(poster.log.filter { $0.0.kind == .mouseDown }.count == 1)

        // 3. AXPress returns .actionUnsupported -> zero side effect, falls back to mouse
        poster.clear()
        ex.pixelHit = { pid, _ in
            Executor.PixelHit(
                pid: pid,
                frame: CGRect(x: 280, y: 180, width: 60, height: 40),
                enabled: true,
                press: { .actionUnsupported }
            )
        }
        let unsupportedOut = ex.execute(.click(x: 300, y: 200, button: .left, count: 1), mapping: Self.map)
        #expect(unsupportedOut.ok && unsupportedOut.via == "hid-events")
        #expect(poster.log.filter { $0.0.kind == .mouseDown }.count == 1)

        // 4. AXPress returns ambiguous .failure -> never double-clicks with mouse; reports press_unverified
        poster.clear()
        ex.pixelHit = { pid, _ in
            Executor.PixelHit(
                pid: pid,
                frame: CGRect(x: 280, y: 180, width: 60, height: 40),
                enabled: true,
                press: { .failure }
            )
        }
        let failedOut = ex.execute(.click(x: 300, y: 200, button: .left, count: 1), mapping: Self.map)
        #expect(!failedOut.ok && failedOut.error == "press_unverified" && failedOut.via == "ax-press")
        #expect(failedOut.observed["posted"] == "1")
        #expect(poster.log.isEmpty, "Must never double-click after an ambiguous AXPress attempt")
    }

    @Test("Foreground drive type writes via native AX first (zero raw value leaked) and falls back to HID keyboard when unsupported")
    func driveTypeNativeAXFirstWithKeyboardFallback() {
        let poster = RecordingPoster()
        let ex = Executor(mode: .drive, poster: poster)
        ex.axTypeSettleTimeout = 0.02
        ex.frontmostPID = { 42 }

        // 1. Native settable text field -> writes via AXSelectedText without simulated keystrokes
        var buffer = "旧文本"
        ex.driveFocusedTextField = { pid in
            #expect(pid == 42)
            var field = Executor.AXTextField(
                isSecure: false,
                readValue: { buffer },
                isSettable: { $0 == kAXSelectedTextAttribute },
                set: { attr, val in
                    guard attr == kAXSelectedTextAttribute else { return false }
                    buffer += val
                    return true
                }
            )
            field.readRange = { NSRange(location: (buffer as NSString).length, length: 0) }
            return field
        }

        let axOut = ex.execute(.type(text: "新内容"), mapping: Self.map)
        #expect(axOut.ok)
        #expect(axOut.via == "ax-insert")
        #expect(axOut.observed == ["ax_result": "insertion_verified"], "Must report structural verification without leaking raw value (R-RCPT-06)")
        #expect(buffer == "旧文本新内容")
        #expect(poster.log.isEmpty, "Must not send simulated HID unicode events when native AX insert succeeds")

        // 2. Non-settable / rich web editor -> falls back to HID unicode events cleanly
        ex.driveFocusedTextField = { _ in
            Executor.AXTextField(
                isSecure: false,
                readValue: { "" },
                isSettable: { _ in false },
                set: { _, _ in false }
            )
        }
        let hidOut = ex.execute(.type(text: "回退键入"), mapping: Self.map)
        #expect(hidOut.ok)
        #expect(hidOut.via == "hid-events")
        #expect(!poster.log.isEmpty)
    }

    @Test("VisibleControls and AXNode.pressRoles cover macOS switches, checkboxes, radios, comboboxes, and menu items")
    func visibleControlsIncludeSwitchesCheckboxesAndCombos() {
        #expect(AXNode.pressRoles.contains("AXSwitch"))
        for role in ["AXSwitch", "AXCheckBox", "AXRadioButton", "AXComboBox", "AXMenuItem"] {
            let info = AXElementInfo(role: role, title: "自动登录", id: "internal", value: "1", x: 20, y: 30, w: 80, h: 24)
            let labeled = VisibleControls.label(info)
            #expect(labeled != nil, "Expected VisibleControls.label to accept \(role)")
            #expect(labeled?.title == "自动登录" && labeled?.value == nil && labeled?.id == nil)
        }
        var menuLayerItem = AXElementInfo(role: "AXMenuItem", title: "粘贴", id: "paste", value: nil, x: 20, y: 30, w: 80, h: 24)
        menuLayerItem.layer = "menu"
        #expect(VisibleControls.label(menuLayerItem) == nil)
    }

    @Test("Drive AX click enforces own-window/shared-display isolation and aborts cleanly on post-activation swap or security prompt")
    func driveAXClickSafetyIsolationAndPostActivationGuards() {
        let poster = RecordingPoster()
        let ex = Executor(mode: .drive, poster: poster)
        let target = ProcessIdentity(pid: 55, startSec: 2, startUsec: 0)
        ex.processIdentity = { $0 == 55 ? target : nil }
        ex.targetAlive = { $0 == target }
        ex.screenClickProcess = { _ in target }

        // 1. StarDive's own non-floating interactive window (e.g. Settings) refuses with zero-delivery off_target_window
        var pixelHitCalled = 0
        ex.pixelHit = { pid, _ in
            pixelHitCalled += 1
            return Executor.PixelHit(pid: pid, frame: CGRect(x: 100, y: 100, width: 80, height: 30), enabled: true, press: { .success })
        }
        ex.clickReceivingWindowOwnerPID = { _ in ProcessInfo.processInfo.processIdentifier }
        let ownWinOut = ex.execute(.click(x: 120, y: 110, button: .left, count: 1), mapping: Self.map)
        #expect(!ownWinOut.ok && ownWinOut.error == "off_target_window" && ownWinOut.via == "none")
        #expect(pixelHitCalled == 0 && poster.log.isEmpty)
        ex.clickReceivingWindowOwnerPID = { _ in nil }

        // 2. Unshared display point refused before pixelHit/activateProcess
        let shared = Self.display
        let unshared = DisplayGeometry(id: 2, x: 1280, y: 0, widthPt: 1280, heightPt: 800, scale: 1)
        ex.activeDisplays = { [shared, unshared] }
        ex.sharedDisplay = shared
        ex.requireSharedDisplay = true
        let unsharedMap = Mapping(shotW: 1280, shotH: 800, display: unshared)
        let offDisplayOut = ex.execute(.click(x: 120, y: 110, button: .left, count: 1), mapping: unsharedMap)
        #expect(!offDisplayOut.ok && offDisplayOut.error == "off_target_window" && offDisplayOut.via == "none")
        #expect(pixelHitCalled == 0 && poster.log.isEmpty)
        ex.sharedDisplay = nil
        ex.requireSharedDisplay = false

        // 3. Post-activation element swap under cursor refuses with stale_target (never presses swapped button or falls back to mouse)
        var currentFront: pid_t = 42
        ex.frontmostPID = { currentFront }
        ex.activateProcess = { pid in
            currentFront = pid
            return true
        }
        var pressCount = 0
        var hitCall = 0
        ex.pixelHit = { pid, _ in
            hitCall += 1
            let rect = hitCall == 1
                ? CGRect(x: 100, y: 100, width: 80, height: 30)
                : CGRect(x: 90, y: 95, width: 100, height: 40)  // different control appeared on activate
            return Executor.PixelHit(
                pid: pid,
                frame: rect,
                enabled: true,
                press: {
                    pressCount += 1
                    return .success
                }
            )
        }
        let swappedOut = ex.execute(.click(x: 120, y: 110, button: .left, count: 1), mapping: Self.map)
        #expect(!swappedOut.ok && swappedOut.error == "stale_target" && swappedOut.via == "none")
        #expect(pressCount == 0 && poster.log.isEmpty)

        // 4. SecurityAgent prompt appearing during activation refuses with stale_target and zero mouse click
        currentFront = 42
        ex.frontmostBundleID = { "com.apple.SecurityAgent" }
        ex.activateProcess = { _ in true }
        ex.pixelHit = { pid, _ in
            Executor.PixelHit(pid: pid, frame: CGRect(x: 100, y: 100, width: 80, height: 30), enabled: true, press: { .success })
        }
        let secOut = ex.execute(.click(x: 120, y: 110, button: .left, count: 1), mapping: Self.map)
        #expect(!secOut.ok && secOut.error == "stale_target" && secOut.via == "none")
        #expect(poster.log.isEmpty)
    }

    @Test("Drive AX type handles selection replacement, falls back to HID on newlines or missing range, and respects Secure Event Input")
    func driveAXTypeSelectionNewlineAndSecureInputGuards() {
        let poster = RecordingPoster()
        let ex = Executor(mode: .drive, poster: poster)
        ex.axTypeSettleTimeout = 0.02
        ex.frontmostPID = { 42 }

        // 1. Replacing an all-selected identical value ("foo" -> "foo") succeeds without false insertion_unverified
        var buf = "foo"
        var sel = NSRange(location: 0, length: 3)
        ex.driveFocusedTextField = { _ in
            var f = Executor.AXTextField(
                isSecure: false,
                readValue: { buf },
                isSettable: { $0 == kAXSelectedTextAttribute },
                set: { attr, val in
                    guard attr == kAXSelectedTextAttribute else { return false }
                    buf = val
                    sel = NSRange(location: (val as NSString).length, length: 0)
                    return true
                }
            )
            f.readRange = { sel }
            return f
        }
        let sameReplace = ex.execute(.type(text: "foo"), mapping: Self.map)
        #expect(sameReplace.ok && sameReplace.via == "ax-insert" && sameReplace.observed == ["ax_result": "insertion_verified"])
        #expect(poster.log.isEmpty)

        // 2. Text with newline/tab or missing readRange falls back to HID keyboard
        let newlineOut = ex.execute(.type(text: "line1\n"), mapping: Self.map)
        #expect(newlineOut.ok && newlineOut.via == "hid-events" && !poster.log.isEmpty)
        poster.clear()

        ex.driveFocusedTextField = { _ in
            Executor.AXTextField(
                isSecure: false,
                readValue: { "abc" },
                isSettable: { $0 == kAXValueAttribute },
                set: { _, _ in
                    Issue.record("Must not append via kAXValueAttribute when readRange() is nil")
                    return false
                }
            )
        }
        let noRangeOut = ex.execute(.type(text: "def"), mapping: Self.map)
        #expect(noRangeOut.ok && noRangeOut.via == "hid-events" && !poster.log.isEmpty)
        poster.clear()

        // 3. Secure Event Input active refuses keyboard typing without calling AX setter
        var secureSetCalled = false
        ex.isSecureInputEnabled = { true }
        ex.driveFocusedTextField = { _ in
            var f = Executor.AXTextField(
                isSecure: false,
                readValue: { "" },
                isSettable: { _ in true },
                set: { _, _ in
                    secureSetCalled = true
                    return true
                }
            )
            f.readRange = { NSRange(location: 0, length: 0) }
            return f
        }
        let secureOut = ex.execute(.type(text: "secret"), mapping: Self.map)
        #expect(!secureOut.ok && secureOut.error == "stale_target" && !secureSetCalled && poster.log.isEmpty)

        // 4. executeElement pre-dispatch fence does not clear `cancelled` when vetoed
        ex.cancelled = true
        let dummyNode = AXNode.application(pid: 42)
        let dummySnap = ElementSnapshot(role: "AXTextField", name: "搜索", frame: [10, 10, 100, 28], enabled: true, pid: 42)
        let vetoedEl = ex.executeElement(.typeElement(n: 1, text: "abc"), node: dummyNode, expected: dummySnap,
                                         mapping: Self.map, isCurrent: { false })
        #expect(!vetoedEl.ok && vetoedEl.error == "stale_target" && ex.cancelled)
    }

    @MainActor
    @Test("ClientSession visible controls support verified owner Live sessions, enforce Gates 2-4, and consume single-use ui_ tokens")
    func clientSessionVisibleControlsOwnerLiveAndSafetyGates() async throws {
        let display = Self.display
        let endpoint = ScreenEndpoint(
            id: display.id,
            rect: CGRect(x: 0, y: 0, width: display.widthPt, height: display.heightPt),
            scale: 1
        )
        func makeGrid(lumaAtCenter: UInt8 = 40) -> FrameLumaGrid {
            let cols = FrameGate.cols, rows = FrameGate.rows
            var samples = [UInt8](repeating: 40, count: cols * rows * 3)
            let idx = (115 * rows / 800) * cols + (140 * cols / 1280)
            for i in 0..<3 { samples[idx + i] = lumaAtCenter }
            return FrameLumaGrid(cols: cols, rows: rows, width: 1280, height: 800, samples: samples)
        }
        func makeRow(n: Int = 1) -> VisibleControls.Entry {
            let info = AXElementInfo(role: "AXButton", title: "设置", id: "u1|settings", x: 100, y: 100, w: 80, h: 30, n: n)
            let snap = ElementSnapshot(role: "AXButton", name: "设置", frame: [100, 100, 80, 30], enabled: true, pid: 42)
            return ElementEntry(info: info, actionable: true, snapshot: snap, ref: AXNode.application(pid: 42))
        }

        // 1. Taskless session WITHOUT verified owner proof refuses controls_frame query
        var unownedCfg = SessionConfig()
        unownedCfg.captureEnabled = true
        unownedCfg.inputTap = false
        let unowned = ClientSession(config: unownedCfg, overlay: nil, poster: RecordingPoster())
        unowned.inventory = { DisplayTopology([endpoint], main: endpoint.id) }
        unowned.readVisibleControls = { _, _ in VisibleControls(entries: [makeRow()]) }
        unowned.recordFrame(CapturedFrame(jpeg: Data(), seq: 1, ts: unowned.clock.now(), width: 1280, height: 800,
                                          display: display, changedRect: nil, lumaGrid: makeGrid()))
        var sentEnvelopes: [Envelope] = []
        unowned.onSendEnvelope = { sentEnvelopes.append($0) }
        unowned.handle(Envelope(type: EventType.axQuery, ts: 0, data: ["query_id": "q_unowned", "controls_frame": 1]))
        let deadline1 = ContinuousClock.now + .seconds(1)
        while sentEnvelopes.isEmpty && ContinuousClock.now < deadline1 { await Task.yield() }
        let firstEnv = try #require(sentEnvelopes.first)
        let unownedAns = try firstEnv.payload(AXResult.self)
        #expect(unownedAns.controls_table == nil && unownedAns.elements.isEmpty)

        // 2. Verified owner StarDive Live session answers controls_frame and enforces MCP task isolation + Gates 3-4
        var cfg = SessionConfig()
        cfg.captureEnabled = true
        cfg.inputTap = false
        cfg.confirmations = true
        cfg.ownerToken = "owner-secret-token"
        let poster = RecordingPoster()
        let s = ClientSession(config: cfg, overlay: OverlayController(), poster: poster)
        s.bindOverlay()
        s.inventory = { DisplayTopology([endpoint], main: endpoint.id) }
        s.executor.stubReviewRecipient()
        s.opened()
        #expect(s.expectedBrainProof != nil)
        s.brainVerified = true
        s.startLive(provider: LiveProviders.raixisStarDive)
        s.handle(Envelope(type: EventType.liveState, ts: 0, data: [
            "on": true, "provider": .string(LiveProviders.raixisStarDive)
        ]))
        s.readVisibleControls = { _, _ in VisibleControls(entries: [makeRow()]) }
        s.readClickOutcome = { _ in .resolved(AXTargetSnapshot(role: "AXButton", title: "设置")) }
        s.recordFrame(CapturedFrame(jpeg: Data(), seq: 1, ts: s.clock.now(), width: 1280, height: 800,
                                    display: display, changedRect: nil, lumaGrid: makeGrid()))

        // 2a. Active model-origin (MCP) task blocks visible controls even on owner session
        s.handle(Envelope(type: EventType.taskUpdated, ts: 0, data: [
            "task_id": "mcp_1", "state": "active", "title": "mcp", "origin": "model"
        ]))
        var replies: [AXResult] = []
        s.onSendEnvelope = { env in
            if env.type == EventType.axResult, let r = try? env.payload(AXResult.self) { replies.append(r) }
        }
        s.handle(Envelope(type: EventType.axQuery, ts: 0, data: ["query_id": "q_mcp", "controls_frame": 1]))
        let dMcp = ContinuousClock.now + .seconds(1)
        while replies.isEmpty && ContinuousClock.now < dMcp { await Task.yield() }
        #expect(replies.last?.controls_table == nil)

        // End model task -> back to taskless owner Live session
        s.handle(Envelope(type: EventType.taskUpdated, ts: 0, data: [
            "task_id": "mcp_1", "state": "done", "title": "mcp", "origin": "model"
        ]))
        replies.removeAll()
        s.handle(Envelope(type: EventType.axQuery, ts: 0, data: ["query_id": "q_live_1", "controls_frame": 1]))
        let dLive1 = ContinuousClock.now + .seconds(1)
        while replies.isEmpty && ContinuousClock.now < dLive1 { await Task.yield() }
        let tbl1 = try #require(replies.last?.controls_table)
        #expect(tbl1.hasPrefix("ui_") && replies.last?.elements.count == 1)

        // 2b. Gate 4 high-risk keyword at element center vetoes ui_ dispatch with zero delivery
        var executedCalls: [(Command, Bool)] = []
        s.executeVisibleElement = { cmd, _, _, _, axOnly, _ in
            executedCalls.append((cmd, axOnly))
            return ExecOutcome(ok: true, via: "ax-press", postedAt: s.clock.now(), observed: ["role": "AXButton"])
        }
        s.readClickOutcome = { _ in .resolved(AXTargetSnapshot(role: "AXButton", title: "设置", help: "确认支付")) }
        var cmdOut: ExecOutcome?
        s.events.commandDone = { _, out in cmdOut = out }
        s.handle(Envelope(type: EventType.commands, ts: 0, data: [
            "cmds": [[
                "cmd_id": "c_000000000001",
                "line": "press #1",
                "mode": "drive",
                "frame_seq": 1,
                "epoch": 1,
                "element": ["table": .string(tbl1), "n": 1]
            ]]
        ]))
        let dCmd1 = ContinuousClock.now + .seconds(1)
        while cmdOut == nil && ContinuousClock.now < dCmd1 { await Task.yield() }
        let riskyOut = try #require(cmdOut)
        #expect(!riskyOut.ok && riskyOut.error == "local_ax_guard_cancelled" && riskyOut.via == "none")
        #expect(riskyOut.observed["posted"] == "0" && executedCalls.isEmpty)

        // 2c. Replaying the consumed single-use ui_ token is rejected as stale_target
        s.readClickOutcome = { _ in .resolved(AXTargetSnapshot(role: "AXButton", title: "设置")) }
        cmdOut = nil
        s.handle(Envelope(type: EventType.commands, ts: 0, data: [
            "cmds": [[
                "cmd_id": "c_000000000002",
                "line": "press #1",
                "mode": "drive",
                "frame_seq": 1,
                "epoch": 1,
                "element": ["table": .string(tbl1), "n": 1]
            ]]
        ]))
        let dCmd2 = ContinuousClock.now + .seconds(1)
        while cmdOut == nil && ContinuousClock.now < dCmd2 { await Task.yield() }
        #expect(cmdOut?.error == "stale_target" && executedCalls.isEmpty)

        // 2d. Gate 3 ROI patch mutation around element center vetoes ui_ dispatch
        replies.removeAll()
        s.handle(Envelope(type: EventType.axQuery, ts: 0, data: ["query_id": "q_live_2", "controls_frame": 1]))
        let dLive2 = ContinuousClock.now + .seconds(1)
        while replies.isEmpty && ContinuousClock.now < dLive2 { await Task.yield() }
        let tbl2 = try #require(replies.last?.controls_table)
        s.recordFrame(CapturedFrame(jpeg: Data(), seq: 2, ts: s.clock.now(), width: 1280, height: 800,
                                    display: display, changedRect: [100, 100, 80, 30], lumaGrid: makeGrid(lumaAtCenter: 220)))
        cmdOut = nil
        s.handle(Envelope(type: EventType.commands, ts: 0, data: [
            "cmds": [[
                "cmd_id": "c_000000000003",
                "line": "press #1",
                "mode": "drive",
                "frame_seq": 1,
                "epoch": 1,
                "element": ["table": .string(tbl2), "n": 1]
            ]]
        ]))
        let dCmd3 = ContinuousClock.now + .seconds(1)
        while cmdOut == nil && ContinuousClock.now < dCmd3 { await Task.yield() }
        #expect(cmdOut?.error == "stale_target" && executedCalls.isEmpty)

        // 2e. Valid ui_ query on latest frame 2 dispatches with axOnly=(cmd.ax_only ?? true) and rejects confirm_token
        replies.removeAll()
        s.handle(Envelope(type: EventType.axQuery, ts: 0, data: ["query_id": "q_live_3", "controls_frame": 2]))
        let dLive3 = ContinuousClock.now + .seconds(1)
        while replies.isEmpty && ContinuousClock.now < dLive3 { await Task.yield() }
        let tbl3 = try #require(replies.last?.controls_table)

        cmdOut = nil
        s.handle(Envelope(type: EventType.commands, ts: 0, data: [
            "cmds": [[
                "cmd_id": "c_000000000004",
                "line": "press #1",
                "mode": "drive",
                "frame_seq": 2,
                "epoch": 2,
                "ax_only": false,
                "element": ["table": .string(tbl3), "n": 1]
            ]]
        ]))
        let dCmd4 = ContinuousClock.now + .seconds(1)
        while cmdOut == nil && ContinuousClock.now < dCmd4 { await Task.yield() }
        let okOut = try #require(cmdOut)
        #expect(okOut.ok && okOut.via == "ax-press" && executedCalls.count == 1 && executedCalls[0].1 == false)

        // 2f. Attaching confirm_token to a ui_ element command is always rejected as stale_target
        replies.removeAll()
        s.handle(Envelope(type: EventType.axQuery, ts: 0, data: ["query_id": "q_live_4", "controls_frame": 2]))
        let dLive4 = ContinuousClock.now + .seconds(1)
        while replies.isEmpty && ContinuousClock.now < dLive4 { await Task.yield() }
        let tbl4 = try #require(replies.last?.controls_table)
        cmdOut = nil
        s.handle(Envelope(type: EventType.commands, ts: 0, data: [
            "cmds": [[
                "cmd_id": "c_000000000005",
                "line": "press #1",
                "mode": "drive",
                "frame_seq": 2,
                "epoch": 2,
                "confirm_token": "cfm_fake",
                "element": ["table": .string(tbl4), "n": 1]
            ]]
        ]))
        let dCmd5 = ContinuousClock.now + .seconds(1)
        while cmdOut == nil && ContinuousClock.now < dCmd5 { await Task.yield() }
        #expect(cmdOut?.error == "stale_target" && executedCalls.count == 1)

        // 2g. Mismatched frame_seq (token minted on seq 2, command passes frame_seq 1) is rejected as stale_target
        replies.removeAll()
        s.handle(Envelope(type: EventType.axQuery, ts: 0, data: ["query_id": "q_live_5", "controls_frame": 2]))
        let dLive5 = ContinuousClock.now + .seconds(1)
        while replies.isEmpty && ContinuousClock.now < dLive5 { await Task.yield() }
        let tbl5 = try #require(replies.last?.controls_table)
        cmdOut = nil
        s.handle(Envelope(type: EventType.commands, ts: 0, data: [
            "cmds": [[
                "cmd_id": "c_000000000006",
                "line": "press #1",
                "mode": "drive",
                "frame_seq": 1,
                "epoch": 2,
                "element": ["table": .string(tbl5), "n": 1]
            ]]
        ]))
        let dCmd6 = ContinuousClock.now + .seconds(1)
        while cmdOut == nil && ContinuousClock.now < dCmd6 { await Task.yield() }
        #expect(cmdOut?.error == "stale_target" && executedCalls.count == 1)

        // 2h. `type #1 "hello\n"` on an outbound composer ("发送消息") triggers Gate 4 return-submit veto
        s.readVisibleControls = { _, _ in
            let info = AXElementInfo(role: "AXTextArea", title: "发送消息", id: "u2|composer", x: 100, y: 100, w: 200, h: 40, n: 1)
            let snap = ElementSnapshot(role: "AXTextArea", name: "发送消息", frame: [100, 100, 200, 40], enabled: true, pid: 42)
            return VisibleControls(entries: [ElementEntry(info: info, actionable: true, snapshot: snap, ref: AXNode.application(pid: 42))])
        }
        s.readClickOutcome = { _ in .empty }
        replies.removeAll()
        s.handle(Envelope(type: EventType.axQuery, ts: 0, data: ["query_id": "q_live_6", "controls_frame": 2]))
        let dLive6 = ContinuousClock.now + .seconds(1)
        while replies.isEmpty && ContinuousClock.now < dLive6 { await Task.yield() }
        let tbl6 = try #require(replies.last?.controls_table)
        cmdOut = nil
        s.handle(Envelope(type: EventType.commands, ts: 0, data: [
            "cmds": [[
                "cmd_id": "c_000000000007",
                "line": "type #1 \"hello\\n\"",
                "mode": "drive",
                "frame_seq": 2,
                "epoch": 2,
                "ax_only": false,
                "element": ["table": .string(tbl6), "n": 1]
            ]]
        ]))
        let dCmd7 = ContinuousClock.now + .seconds(1)
        while cmdOut == nil && ContinuousClock.now < dCmd7 { await Task.yield() }
        #expect(cmdOut?.error == "local_ax_guard_cancelled" && cmdOut?.observed["posted"] == "0" && executedCalls.count == 1)

        // 2i. Own non-floating StarDive window (`clickReceivingWindowOwnerPID == ownPID`) vetoes with off_target_window
        s.readVisibleControls = { _, _ in VisibleControls(entries: [makeRow()]) }
        s.executor.clickReceivingWindowOwnerPID = { _ in s.executor.ownPID }
        replies.removeAll()
        s.handle(Envelope(type: EventType.axQuery, ts: 0, data: ["query_id": "q_live_7", "controls_frame": 2]))
        let dLive7 = ContinuousClock.now + .seconds(1)
        while replies.isEmpty && ContinuousClock.now < dLive7 { await Task.yield() }
        let tbl7 = try #require(replies.last?.controls_table)
        cmdOut = nil
        s.handle(Envelope(type: EventType.commands, ts: 0, data: [
            "cmds": [[
                "cmd_id": "c_000000000008",
                "line": "press #1",
                "mode": "drive",
                "frame_seq": 2,
                "epoch": 2,
                "element": ["table": .string(tbl7), "n": 1]
            ]]
        ]))
        let dCmd8 = ContinuousClock.now + .seconds(1)
        while cmdOut == nil && ContinuousClock.now < dCmd8 { await Task.yield() }
        #expect(
            cmdOut?.error == "off_target_window"
                && cmdOut?.observed["posted"] == "0"
                && cmdOut?.observed["reason"] == "own_floating_window"
                && executedCalls.count == 1
        )

        // 2j. Coordinate click on own non-floating StarDive window refuses pre-Gate-4 without showing a confirmation prompt
        var gate4Queried = false
        s.readClickOutcome = { _ in
            gate4Queried = true
            return .resolved(AXTargetSnapshot(role: "AXButton", title: "永久删除"))
        }
        cmdOut = nil
        s.handle(Envelope(type: EventType.commands, ts: 0, data: [
            "cmds": [[
                "cmd_id": "c_000000000009",
                "line": "click 150 120",
                "mode": "drive",
                "frame_seq": 2,
                "epoch": 2,
                "confirm_handoff": true
            ]]
        ]))
        let dCmd9 = ContinuousClock.now + .seconds(1)
        while cmdOut == nil && ContinuousClock.now < dCmd9 { await Task.yield() }
        #expect(
            cmdOut?.error == "off_target_window"
                && cmdOut?.observed["posted"] == "0"
                && cmdOut?.observed["reason"] == "own_floating_window"
                && !gate4Queried
        )
    }

    @Test("Element typing (type #N) skips AX setter on Web DOM / multiline / zero-change and falls back to HID keys")
    func elementTypeSkipsWebDOMAndMultilineAndZeroChangeSetter() {
        // 1. Web DOM role chain helper recognizes AXDOMClassList and AXWebArea ancestors, stopping at AXWindow
        #expect(Executor.isWebDOMRoleChain(hasDOMClassList: true, ancestorRoles: []))
        #expect(Executor.isWebDOMRoleChain(hasDOMClassList: false, ancestorRoles: ["AXGroup", "AXWebArea", "AXWindow"]))
        #expect(!Executor.isWebDOMRoleChain(hasDOMClassList: false, ancestorRoles: ["AXGroup", "AXWindow", "AXWebArea"]))

        let poster = RecordingPoster()
        let ex = Executor(mode: .drive, poster: poster)
        ex.frontmostPID = { 42 }

        // 2. Web DOM input on `type #N` skips `axInsert` and types via HID unicode events
        #expect(!ex.shouldAllowElementAXInsert(text: "StarDive", axOnly: false, isWebDOM: true))
        #expect(!ex.shouldAllowElementAXInsert(text: "line1\nline2", axOnly: false, isWebDOM: false))
        #expect(!ex.shouldAllowElementAXInsert(text: "col1\tcol2", axOnly: false, isWebDOM: false))
        #expect(ex.shouldAllowElementAXInsert(text: "StarDive", axOnly: false, isWebDOM: false))

        var axSetterCalled = false
        let webOut = ex.typeIntoElement(
            "StarDive",
            pid: 42,
            mapping: Self.map,
            focus: { true },
            axOnly: false,
            axInsert: {
                guard ex.shouldAllowElementAXInsert(text: "StarDive", axOnly: false, isWebDOM: true) else { return nil }
                axSetterCalled = true
                return ExecOutcome(ok: true, via: "ax-insert", observed: ["ax_result": "insertion_verified"])
            },
            clickCenter: {
                Issue.record("Should not click center when AX focus succeeded on frontmost window")
                return ExecOutcome(ok: false, error: "unexpected_click", via: "none")
            }
        )
        #expect(webOut.ok && webOut.via == "hid-events")
        #expect(!axSetterCalled)
        #expect(!poster.log.isEmpty)

        // 3. Zero-change AX setter failure (`set` returns false, `readValue` unchanged) returns nil -> HID fallback
        let field = Executor.AXTextField(
            isSecure: false,
            readValue: { "已有" },
            isSettable: { $0 == kAXSelectedTextAttribute },
            set: { _, _ in false }
        )
        let zeroChange = ex.axType(
            "新增",
            field: field,
            planned: [],
            bound: true,
            contentFreeObserved: true,
            allowZeroChangeFallback: true
        )
        #expect(zeroChange == nil)
    }

    @Test("SwiftUI nested AXGroup wrappers inside AXButton resolve up to 3 hops without hijacking interactive groups, secure nodes, or empty windows")
    func swiftUINestedAXGroupWrappersResolveToEnclosingButton() {
        let pt = CGPoint(x: 120, y: 120)
        let btnFrame = CGRect(x: 100, y: 100, width: 60, height: 40)
        var pressed = 0
        func cand(_ role: String, canPress: Bool = false, frame: CGRect = btnFrame, isSecure: Bool = false) -> Executor.AXClickCandidate {
            Executor.AXClickCandidate(
                pid: 42,
                role: role,
                isSecure: isSecure,
                frame: { frame },
                enabled: { true },
                canPress: { canPress },
                summary: { ["role": role] },
                press: {
                    pressed += 1
                    return .success
                }
            )
        }

        // 1. AXButton -> AXGroup -> AXGroup -> AXStaticText (3 hops) resolves to AXButton
        let deepHit = Executor.resolvePixelHitChain(
            pid: 42,
            point: pt,
            chain: [cand("AXStaticText"), cand("AXGroup"), cand("AXGroup"), cand("AXButton", canPress: true)]
        )
        #expect(deepHit?.press?() == .success && pressed == 1)

        // 2. Direct hit on inner passive AXGroup inside AXButton resolves to AXButton
        let groupHit = Executor.resolvePixelHitChain(
            pid: 42,
            point: pt,
            chain: [cand("AXGroup"), cand("AXButton", canPress: true)]
        )
        #expect(groupHit?.press?() == .success && pressed == 2)

        // 3. Interactive AXGroup (canPress == true) inside an outer AXButton does NOT hijack the outer button
        let interactiveGroup = Executor.resolvePixelHitChain(
            pid: 42,
            point: pt,
            chain: [cand("AXGroup", canPress: true), cand("AXButton", canPress: true)]
        )
        #expect(interactiveGroup == nil && pressed == 2)

        // 4. Secure node never walks up to an enclosing button
        let secureNode = Executor.resolvePixelHitChain(
            pid: 42,
            point: pt,
            chain: [cand("AXGroup", isSecure: true), cand("AXButton", canPress: true)]
        )
        #expect(secureNode == nil && pressed == 2)

        // 5. Empty window container AXGroup -> AXWindow returns nil (falls back to physical mouse)
        let emptyPanel = Executor.resolvePixelHitChain(
            pid: 42,
            point: pt,
            chain: [cand("AXGroup"), cand("AXWindow")]
        )
        #expect(emptyPanel == nil)

        // 6. Background resolveAXClick also traverses AXButton -> AXGroup -> AXStaticText
        let ex = Executor(mode: .background, poster: RecordingPoster())
        ex.lastPID = 42
        let bgOut = ex.resolveAXClick(
            [cand("AXStaticText"), cand("AXGroup"), cand("AXButton", canPress: true)],
            planned: [],
            cursor: pt
        )
        #expect(bgOut?.ok == true && bgOut?.via == "ax-press" && pressed == 3)

        // 7. Web DOM AXGroup (AXDOMClassList != nil) and off-bounds AXGroup never climb to an outer button
        let webGroupCand = Executor.AXClickCandidate(
            pid: 42,
            role: "AXGroup",
            isSecure: false,
            isWebDOM: true,
            frame: { btnFrame },
            enabled: { true },
            canPress: { false },
            summary: { ["role": "AXGroup"] },
            press: { pressed += 1; return .success }
        )
        #expect(Executor.resolvePixelHitChain(pid: 42, point: pt, chain: [webGroupCand, cand("AXButton", canPress: true)]) == nil)
        #expect(ex.resolveAXClick([webGroupCand, cand("AXButton", canPress: true)], planned: [], cursor: pt) == nil)
        let offBoundsGroup = cand("AXGroup", frame: CGRect(x: 400, y: 400, width: 40, height: 20))
        #expect(Executor.resolvePixelHitChain(pid: 42, point: pt, chain: [cand("AXStaticText"), offBoundsGroup, cand("AXButton", canPress: true)]) == nil)
        #expect(ex.resolveAXClick([cand("AXStaticText"), offBoundsGroup, cand("AXButton", canPress: true)], planned: [], cursor: pt) == nil)
        #expect(pressed == 3)
    }

    @Test("AXNode refinedHit helpers block piercing open menus/popovers and attached modal AXSheets")
    func refinedHitBlocksMenusPopoversAndModalSheets() {
        let mainWin = CGRect(x: 100, y: 100, width: 800, height: 600)
        let popoverBounds = CGRect(x: 200, y: 150, width: 240, height: 180)
        #expect(AXNode.windowFrameMatchesTopWindow(mainWin, topWindowBounds: mainWin))
        #expect(AXNode.windowFrameMatchesTopWindow(mainWin, topWindowBounds: CGRect(x: 101, y: 100, width: 799, height: 600)))
        #expect(!AXNode.windowFrameMatchesTopWindow(mainWin, topWindowBounds: popoverBounds))
        #expect(AXNode.windowFrameMatchesTopWindow(mainWin, topWindowBounds: nil))

        let sheetRect = CGRect(x: 200, y: 150, width: 300, height: 200)
        let parentBtnRect = CGRect(x: 120, y: 500, width: 80, height: 30)
        let children: [(node: String, role: String, subrole: String, frame: CGRect?, isModal: Bool)] = [
            ("sheet", "AXSheet", "", sheetRect, true),
            ("parentBtn", "AXButton", "", parentBtnRect, false),
        ]
        // Point inside modal sheet restricts descent to the sheet
        #expect(AXNode.filterWindowChildren(children, at: CGPoint(x: 250, y: 200)) == ["sheet"])
        // Point on blocked parent window OUTSIDE modal sheet returns [] so AXPress never fires behind the sheet
        #expect(AXNode.filterWindowChildren(children, at: CGPoint(x: 140, y: 510)).isEmpty)
        // Normal window without modal/overlay children returns all children
        let normalChildren: [(node: String, role: String, subrole: String, frame: CGRect?, isModal: Bool)] = [
            ("keypad", "AXGroup", "", mainWin, false),
        ]
        #expect(AXNode.filterWindowChildren(normalChildren, at: CGPoint(x: 140, y: 510)) == ["keypad"])
    }

    @Test("Expanded refineHit budget handles 64-button Scientific Calculator keypads and 8-level SwiftUI stacks under AXApplication")
    func refineHitHandlesWideKeypadsAndDeepSwiftUIStacks() {
        let winFrame = CGRect(x: 0, y: 0, width: 600, height: 500)
        let targetBtnFrame = CGRect(x: 300, y: 200, width: 40, height: 30)
        let point = CGPoint(x: 315, y: 215)

        // 1. 64-button keypad inside AXWindow -> AXGroup (0=AXApplication, 1=AXWindow, 2=AXGroup, 100..163=AXButton)
        let hitWide = LocalAXGuard.refineHit(
            0,
            at: point,
            timeLeft: { true },
            limit: 160,
            maxDepth: 10,
            inspect: { idx in
                switch idx {
                case 0: return ("AXApplication", nil)
                case 1: return ("AXWindow", winFrame)
                case 2: return ("AXGroup", winFrame)
                case 155: return ("AXButton", targetBtnFrame)
                default: return ("AXButton", CGRect(x: 10, y: 10, width: 20, height: 20))
                }
            },
            children: { idx, _, _ in
                if idx == 0 { return [1] }
                if idx == 1 { return [2] }
                if idx == 2 { return Array(100..<164) }
                return []
            }
        )
        #expect(hitWide == 155)

        // 2. 8-level deep SwiftUI AXGroup stack ending at AXButton (depth 8)
        let hitDeep = LocalAXGuard.refineHit(
            0,
            at: point,
            timeLeft: { true },
            limit: 160,
            maxDepth: 10,
            inspect: { idx in
                if idx == 0 { return ("AXApplication", nil) }
                if idx == 1 { return ("AXWindow", winFrame) }
                if idx == 8 { return ("AXButton", targetBtnFrame) }
                return ("AXGroup", winFrame)
            },
            children: { idx, _, _ in idx < 8 ? [idx + 1] : [] }
        )
        #expect(hitDeep == 8)
    }

    @MainActor
    @Test("Verified owner session allows ax.controls during active seedLive stream and logs content-free cmd via= in client.log")
    func verifiedOwnerAllowsVisibleControlsUnderSeedLiveAndLogsVia() async throws {
        let display = Self.display
        let endpoint = ScreenEndpoint(
            id: display.id,
            rect: CGRect(x: 0, y: 0, width: display.widthPt, height: display.heightPt),
            scale: 1
        )
        var cfg = SessionConfig()
        cfg.captureEnabled = true
        cfg.inputTap = false
        cfg.ownerToken = "owner-secret-token"
        let tmpLog = FileManager.default.temporaryDirectory.appendingPathComponent("stardive-via-\(UUID().uuidString).log")
        defer { try? FileManager.default.removeItem(at: tmpLog) }
        let s = ClientSession(config: cfg, overlay: nil, poster: RecordingPoster())
        s.logger = ClientLogStore(logURL: tmpLog, mirrorToOSLog: false)
        s.inventory = { DisplayTopology([endpoint], main: endpoint.id) }
        s.executor.stubReviewRecipient()
        s.opened()
        s.brainVerified = true
        s.startLive(provider: LiveProviders.seedRealtime)
        s.handle(Envelope(type: EventType.liveState, ts: 0, data: [
            "on": true, "provider": .string(LiveProviders.seedRealtime)
        ]))
        let info = AXElementInfo(role: "AXButton", title: "7", id: "u1|btn7", x: 100, y: 100, w: 40, h: 40, n: 1)
        let snap = ElementSnapshot(role: "AXButton", name: "7", frame: [100, 100, 40, 40], enabled: true, pid: 42)
        s.readVisibleControls = { _, _ in VisibleControls(entries: [ElementEntry(info: info, actionable: true, snapshot: snap, ref: AXNode.application(pid: 42))]) }
        s.recordFrame(CapturedFrame(jpeg: Data(), seq: 1, ts: s.clock.now(), width: 1280, height: 800,
                                    display: display, changedRect: nil))
        var replies: [AXResult] = []
        s.onSendEnvelope = { env in
            if env.type == EventType.axResult, let r = try? env.payload(AXResult.self) { replies.append(r) }
        }
        s.handle(Envelope(type: EventType.axQuery, ts: 0, data: ["query_id": "q_seed_live", "controls_frame": 1]))
        let deadline = ContinuousClock.now + .seconds(1)
        while replies.isEmpty && ContinuousClock.now < deadline { await Task.yield() }
        #expect(replies.last?.controls_table?.hasPrefix("ui_") == true)

        // Dispatch a typed command containing secret text and verify client.log records via= WITHOUT leaking typed text
        s.handle(Envelope(type: EventType.commands, ts: 0, data: [
            "cmds": [[
                "cmd_id": "c_000000000099",
                "line": "type \"top-secret-phrase\"",
                "mode": "drive",
                "frame_seq": 1,
                "epoch": 1,
            ]]
        ]))
        let d2 = ContinuousClock.now + .seconds(1)
        while s.busy && ContinuousClock.now < d2 { await Task.yield() }
        // Flush log queue by reading after brief yield
        try await Task.sleep(for: .milliseconds(50))
        let logContent = (try? String(contentsOf: tmpLog, encoding: .utf8)) ?? ""
        #expect(logContent.contains("cmd c_000000000099 verb=type"))
        #expect(logContent.contains("via="))
        #expect(!logContent.contains("top-secret-phrase"))
    }

    @Test("AX fallback diagnostics stay strictly content-free and record exact fallback reason")
    func axFallbackDiagnosticsAreContentFreeAndRecordReason() {
        #expect(AXNode.sanitizedDiagnosticToken("AXButton") == "AXButton")
        #expect(AXNode.sanitizedDiagnosticToken("My Secret Title") == "other")
        #expect(AXNode.sanitizedDiagnosticToken("计算器") == "other")
        #expect(AXNode.sanitizedDiagnosticToken("") == "-")
        #expect(AXNode.sanitizedAXActionNames(["AXPress", "Custom Secret Action", "AXShowMenu"]) == "AXPress,AXShowMenu")
        #expect(AXNode.sanitizedAXActionNames(["Name:Custom Label"]) == "nonstd:1")
        #expect(AXNode.sanitizedAXActionNames([]) == "-")

        let poster = RecordingPoster()
        let exec = Executor(mode: .drive, poster: poster)
        let pid: pid_t = 4242
        let target = ProcessIdentity(pid: pid, startSec: 100, startUsec: 0)
        exec.screenClickProcess = { _ in target }
        exec.targetAlive = { $0 == target }
        exec.frontmostPID = { pid }
        var logs: [String] = []
        exec.onAXFallback = { logs.append($0) }
        exec.pixelHit = { _, _ in
            Executor.PixelHit(pid: pid, frame: CGRect(x: 0, y: 0, width: 100, height: 100),
                              enabled: false, press: { .success }, diagnostic: "chain=AXButton[en=0,in=1,acts=AXPress]")
        }
        let m = Mapping(shotW: 1000, shotH: 1000, display: Self.display)
        let out = exec.execute(.click(x: 50, y: 50, button: .left, count: 1), mapping: m, commandID: "c_000000000077")
        #expect(out.ok && out.via == "hid-events")
        #expect(logs.count == 1)
        #expect(logs[0].contains("ax_fb cmd=c_000000000077 disabled"))
        #expect(logs[0].contains("chain=AXButton"))
    }

    @Test("Apps.resolveClickReceivingPID prefers WindowServer hit-testing, skips excluded/high-layer windows, and blocks layer<0 fallback")
    func resolveClickReceivingPIDHandlesOverlaysAndDesktop() {
        let rect = CGRect(x: 0, y: 0, width: 500, height: 500)
        // 1. Steps past ownPID (100) and above-popup layer (1000) to hit real app (200)
        let pid1 = Apps.resolveClickReceivingPID(
            excluding: [100],
            maxLayer: 101,
            windowAt: { below in
                switch below {
                case 0: return 10
                case 10: return 20
                case 20: return 30
                default: return 0
                }
            },
            windowInfo: { wn in
                switch wn {
                case 10: return Apps.WindowHitInfo(pid: 999, layer: 1000, alpha: 1.0, bounds: rect)
                case 20: return Apps.WindowHitInfo(pid: 100, layer: 25, alpha: 1.0, bounds: rect)
                case 30: return Apps.WindowHitInfo(pid: 200, layer: 0, alpha: 1.0, bounds: rect)
                default: return nil
                }
            },
            fallbackCG: { 777 }
        )
        #expect(pid1 == 200)

        // 2. Hitting layer < 0 (Desktop/Wallpaper) stops and does NOT fall back to CGWindowList click-through overlay
        let pid2 = Apps.resolveClickReceivingPID(
            excluding: [100],
            maxLayer: 101,
            windowAt: { $0 == 0 ? 40 : 0 },
            windowInfo: { _ in Apps.WindowHitInfo(pid: 644, layer: -2147483624, alpha: 1.0, bounds: rect) },
            fallbackCG: { 732 }
        )
        #expect(pid2 == nil)

        // 3. Headless windowAt(0) == 0 falls back cleanly to CGWindowList
        let pid3 = Apps.resolveClickReceivingPID(
            excluding: [100],
            maxLayer: 101,
            windowAt: { _ in 0 },
            windowInfo: { _ in nil },
            fallbackCG: { 300 }
        )
        #expect(pid3 == 300)

        // 4. Transient closed window (windowInfo == nil) steps onward instead of returning nil early
        let pid4 = Apps.resolveClickReceivingPID(
            excluding: [100],
            maxLayer: 101,
            windowAt: { $0 == 0 ? 50 : ($0 == 50 ? 60 : 0) },
            windowInfo: { wn in wn == 60 ? Apps.WindowHitInfo(pid: 400, layer: 0, alpha: 1.0, bounds: rect) : nil },
            fallbackCG: { 777 }
        )
        #expect(pid4 == 400)

        // 5. Exhausting all 16 skipped windows falls back to CGWindowList
        let pid5 = Apps.resolveClickReceivingPID(
            excluding: [100],
            maxLayer: 101,
            windowAt: { $0 + 1 },
            windowInfo: { _ in Apps.WindowHitInfo(pid: 100, layer: 25, alpha: 1.0, bounds: rect) },
            fallbackCG: { 555 }
        )
        #expect(pid5 == 555)
    }

    @Test("Apps.resolveTopWindowBounds steps past foreign foreground windows, returns nil on layer<0, and falls back only when headless/exhausted")
    func resolveTopWindowBoundsHandlesBackgroundAndDesktop() {
        let pt = CGPoint(x: 100, y: 100)
        let ownRect = CGRect(x: 0, y: 0, width: 300, height: 300)
        let targetRect = CGRect(x: 50, y: 50, width: 200, height: 200)
        let cgFallbackRect = CGRect(x: 10, y: 10, width: 400, height: 400)

        // 1. Background target covered by StarDive island (100) and foreground app (200) -> advances and finds target (300)
        let b1 = Apps.resolveTopWindowBounds(
            for: 300,
            at: pt,
            maxLayer: 101,
            windowAt: { $0 == 0 ? 1 : ($0 == 1 ? 2 : ($0 == 2 ? 3 : 0)) },
            windowInfo: { wn in
                switch wn {
                case 1: return Apps.WindowHitInfo(pid: 100, layer: 25, alpha: 1.0, bounds: ownRect)
                case 2: return Apps.WindowHitInfo(pid: 200, layer: 0, alpha: 1.0, bounds: ownRect)
                case 3: return Apps.WindowHitInfo(pid: 300, layer: 0, alpha: 1.0, bounds: targetRect)
                default: return nil
                }
            },
            fallbackCG: { cgFallbackRect }
        )
        #expect(b1 == targetRect)

        // 2. Reaching layer < 0 (Desktop/Wallpaper) returns nil without falling through to CGWindowList
        let b2 = Apps.resolveTopWindowBounds(
            for: 300,
            at: pt,
            maxLayer: 101,
            windowAt: { $0 == 0 ? 1 : ($0 == 1 ? 2 : 0) },
            windowInfo: { wn in
                wn == 1
                    ? Apps.WindowHitInfo(pid: 200, layer: 0, alpha: 1.0, bounds: ownRect)
                    : Apps.WindowHitInfo(pid: 644, layer: -2147483624, alpha: 1.0, bounds: ownRect)
            },
            fallbackCG: { cgFallbackRect }
        )
        #expect(b2 == nil)

        // 3. Headless windowAt(0) == 0 falls back cleanly to CGWindowList
        let b3 = Apps.resolveTopWindowBounds(
            for: 300,
            at: pt,
            maxLayer: 101,
            windowAt: { _ in 0 },
            windowInfo: { _ in nil },
            fallbackCG: { cgFallbackRect }
        )
        #expect(b3 == cgFallbackRect)
    }

    @Test("SystemWide hit classification ignores StarDive own overlay and fails closed on foreign PID")
    func systemWideHitClassificationHandlesOwnAndForeignPIDs() {
        #expect(Executor.classifySystemWideHit(sysPID: 200, targetPID: 200, ownPID: 100) == .useNode)
        #expect(Executor.classifySystemWideHit(sysPID: 100, targetPID: 200, ownPID: 100) == .ignoreOwnOverlay)
        #expect(Executor.classifySystemWideHit(sysPID: 300, targetPID: 200, ownPID: 100) == .failClosedOtherPID(300))
        #expect(Executor.classifySystemWideHit(sysPID: 0, targetPID: 200, ownPID: 100) == .ignoreUnknown)
    }

    @Test("LocalAXGuard climbs passive SwiftUI wrappers to enclosing destructive AXButton and skips bare window fallback")
    func localAXGuardClimbsPassiveWrappersForGate4Parity() {
        let pt = CGPoint(x: 120, y: 120)
        let btnRect = CGRect(x: 100, y: 100, width: 80, height: 40)
        // Tree: 0 (AXImage leaf) -> 1 (passive AXGroup) -> 2 (AXButton with AXPress)
        let climbed = LocalAXGuard.resolvePressableAncestor(
            from: 0,
            at: pt,
            pid: 42,
            inspect: { id in
                switch id {
                case 0: return LocalAXGuard.PassiveAncestorInspect(pid: 42, role: "AXImage", isSecure: false, isWebDOM: false, frame: btnRect, canPress: false)
                case 1: return LocalAXGuard.PassiveAncestorInspect(pid: 42, role: "AXGroup", isSecure: false, isWebDOM: false, frame: btnRect, canPress: false)
                case 2: return LocalAXGuard.PassiveAncestorInspect(pid: 42, role: "AXButton", isSecure: false, isWebDOM: false, frame: btnRect, canPress: true)
                default: return nil
                }
            },
            parent: { id in id < 2 ? id + 1 : nil }
        )
        #expect(climbed == 2)

        // Web DOM AXGroup stops climbing (parity with Executor.isPassivePressWrapper)
        let webBlocked = LocalAXGuard.resolvePressableAncestor(
            from: 0,
            at: pt,
            pid: 42,
            inspect: { id in
                switch id {
                case 0: return LocalAXGuard.PassiveAncestorInspect(pid: 42, role: "AXGroup", isSecure: false, isWebDOM: true, frame: btnRect, canPress: false)
                case 1: return LocalAXGuard.PassiveAncestorInspect(pid: 42, role: "AXButton", isSecure: false, isWebDOM: false, frame: btnRect, canPress: true)
                default: return nil
                }
            },
            parent: { id in id == 0 ? 1 : nil }
        )
        #expect(webBlocked == nil)

        // Leaf text merges into untitled AXButton snapshot so nested AXStaticText("Delete") still triggers Gate 4
        let untitledBtn = AXReadOutcome.resolved(AXTargetSnapshot(role: "AXButton"))
        let merged = LocalAXGuard.mergeLeafText(into: untitledBtn, leafText: "Delete")
        #expect(merged.snapshot?.label == "Delete")
        #expect(LocalAXGuard.matchRiskKeyword(in: merged.snapshot!, forReturnSubmit: false) == "delete")

        // Bare window/app roles are recognized so background/canvas fallback never false-triggers on window titles
        #expect(LocalAXGuard.isBareWindowOrAppRole("AXWindow"))
        #expect(LocalAXGuard.isBareWindowOrAppRole("AXApplication"))
        #expect(!LocalAXGuard.isBareWindowOrAppRole("AXButton"))
    }
}
