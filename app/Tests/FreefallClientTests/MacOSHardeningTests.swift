import ApplicationServices
import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

@Suite("macOS Client Hardening (#12, #13, #14)")
struct MacOSHardeningTests {
    // MARK: - #12 Multi-window SecureFieldMask

    @Test func multiVisibleWindowScanMergesAndRetainsBackgroundPasswordFields() {
        let display = CGRect(x: 0, y: 0, width: 1440, height: 900)
        let rectA = CGRect(x: 100, y: 120, width: 180, height: 24)
        let rectB = CGRect(x: 800, y: 240, width: 200, height: 24)
        let mask = SecureFieldMask()
        var now = 0.0
        var queued: [() -> Void] = []
        var scanned: [pid_t] = []
        mask.now = { now }
        mask.trusted = { true }
        mask.focused = { _ in .none }
        mask.pidOnDisplay = { pid, _ in pid == 101 || pid == 202 }
        mask.visibleWindowPIDs = { _ in [101, 202] }
        mask.background = { queued.append($0) }
        mask.scan = { pid in
            scanned.append(pid)
            if pid == 101 { return .init(rects: [rectA]) }
            if pid == 202 { return .init(rects: [rectB]) }
            return .init(rects: [])
        }

        // First frame enqueues scans for both visible apps on the shared display.
        #expect(mask.verdict(.screen(front: 101, display: display)) == .mask([]))
        #expect(queued.count == 2)
        while !queued.isEmpty { queued.removeFirst()() }
        #expect(scanned == [101, 202])

        // Second frame merges both front and background window password fields.
        now = 0.2
        #expect(mask.verdict(.screen(front: 101, display: display)) == .mask([rectA, rectB]))

        // Switching focus to app 202 preserves app 101's cached mask immediately without re-scanning.
        now = 0.3
        #expect(mask.verdict(.screen(front: 202, display: display)) == .mask([rectB, rectA]))
        #expect(queued.isEmpty)
    }

    @Test func visibleWindowsOnDisplayFiltersSystemOtherDisplayAndCapsCount() {
        let displayA = CGRect(x: 0, y: 0, width: 1440, height: 900)
        let ownPID: pid_t = 9000
        let dockPID: pid_t = 50
        let windows: [[String: Any]] = [
            // Own window -> skipped
            [
                kCGWindowOwnerPID as String: ownPID,
                kCGWindowOwnerName as String: "StarDive",
                kCGWindowLayer as String: 0,
                kCGWindowAlpha as String: 1.0,
                kCGWindowBounds as String: ["X": CGFloat(10), "Y": CGFloat(10), "Width": CGFloat(400), "Height": CGFloat(300)],
            ],
            // Dock -> skipped
            [
                kCGWindowOwnerPID as String: dockPID,
                kCGWindowOwnerName as String: "Dock",
                kCGWindowLayer as String: 20,
                kCGWindowAlpha as String: 1.0,
                kCGWindowBounds as String: ["X": CGFloat(0), "Y": CGFloat(840), "Width": CGFloat(1440), "Height": CGFloat(60)],
            ],
            // Invisible alpha -> skipped
            [
                kCGWindowOwnerPID as String: pid_t(10),
                kCGWindowOwnerName as String: "HiddenApp",
                kCGWindowLayer as String: 0,
                kCGWindowAlpha as String: 0.0,
                kCGWindowBounds as String: ["X": CGFloat(50), "Y": CGFloat(50), "Width": CGFloat(400), "Height": CGFloat(300)],
            ],
            // Window on Display B -> skipped
            [
                kCGWindowOwnerPID as String: pid_t(11),
                kCGWindowOwnerName as String: "OtherDisplay",
                kCGWindowLayer as String: 0,
                kCGWindowAlpha as String: 1.0,
                kCGWindowBounds as String: ["X": CGFloat(2000), "Y": CGFloat(50), "Width": CGFloat(400), "Height": CGFloat(300)],
            ],
            // Valid visible apps (with duplicate PID 101)
            [
                kCGWindowOwnerPID as String: pid_t(101),
                kCGWindowOwnerName as String: "Safari",
                kCGWindowLayer as String: 0,
                kCGWindowAlpha as String: 1.0,
                kCGWindowBounds as String: ["X": CGFloat(0), "Y": CGFloat(0), "Width": CGFloat(700), "Height": CGFloat(800)],
            ],
            [
                kCGWindowOwnerPID as String: pid_t(101),
                kCGWindowOwnerName as String: "Safari",
                kCGWindowLayer as String: 0,
                kCGWindowAlpha as String: 1.0,
                kCGWindowBounds as String: ["X": CGFloat(100), "Y": CGFloat(100), "Width": CGFloat(400), "Height": CGFloat(400)],
            ],
            [
                kCGWindowOwnerPID as String: pid_t(202),
                kCGWindowOwnerName as String: "1Password",
                kCGWindowLayer as String: 0,
                kCGWindowAlpha as String: 1.0,
                kCGWindowBounds as String: ["X": CGFloat(720), "Y": CGFloat(40), "Width": CGFloat(600), "Height": CGFloat(700)],
            ],
            [
                kCGWindowOwnerPID as String: pid_t(303),
                kCGWindowOwnerName as String: "Terminal",
                kCGWindowLayer as String: 0,
                kCGWindowAlpha as String: 1.0,
                kCGWindowBounds as String: ["X": CGFloat(80), "Y": CGFloat(80), "Width": CGFloat(600), "Height": CGFloat(500)],
            ],
        ]
        let paths: (pid_t) -> String? = { pid in
            pid == dockPID ? "/System/Library/CoreServices/Dock.app/Contents/MacOS/Dock" : "/Applications/App.app/Contents/MacOS/App"
        }

        let all = SecureFieldMask.visibleWindowsOnDisplay(
            windows, display: displayA, maxCount: 6, excludingPID: ownPID, menuBars: [], path: paths
        )
        #expect(all == [101, 202, 303])

        let capped = SecureFieldMask.visibleWindowsOnDisplay(
            windows, display: displayA, maxCount: 2, excludingPID: ownPID, menuBars: [], path: paths
        )
        #expect(capped == [101, 202])
    }

    // MARK: - #13 Screen lock / sleep halts planning tasks & blocks pump

    @Test func screenLockHaltsPlanningTaskAndRejectsLateCommandsWhileAsleep() throws {
        var cfg = SessionConfig()
        cfg.captureEnabled = false
        cfg.inputTap = false
        let session = ClientSession(config: cfg)
        defer { session.close() }
        var sent: [Envelope] = []
        session.connection.sentTap = { sent.append($0) }
        let workspace = NotificationCenter()
        let distributed = NotificationCenter()
        session.watchScreens(center: workspace, distributedCenter: distributed)

        // Task is actively planning on the brain with empty local queue / no in-flight command.
        session.handle(Envelope(type: EventType.labelUpdated, ts: 1, data: ["label": "Thinking"]))
        sent.removeAll()

        // Screen locks: must emit input.nack even when inFlight == nil && queue.isEmpty.
        distributed.post(name: ClientSession.screenLockedNotification, object: nil)
        #expect(session.screensAsleep)
        let nackEnv = try #require(sent.last(where: { $0.type == EventType.inputNack }))
        let nack = try nackEnv.payload(InputNack.self)
        #expect(nack.scope == .userInput)

        // Late commands arriving while screen is locked must be rejected immediately, never queued.
        sent.removeAll()
        session.handle(Envelope(type: EventType.commands, ts: 2, data: [
            "cmds": [["cmd_id": "cmd_locked", "line": "wait 100", "mode": "drive"]]
        ]))
        let resultsEnv = try #require(sent.last(where: { $0.type == EventType.commandResults }))
        let results = try resultsEnv.payload(CommandResults.self)
        #expect(results.results.count == 1)
        #expect(results.results[0].cmd_id == "cmd_locked")
        #expect(!results.results[0].ok)
        #expect(results.results[0].error == "screen_unavailable")
        #expect(!session.inputUnfinished)
    }

    @Test func pumpRefusesToDispatchWhileScreensAsleep() {
        var cfg = SessionConfig()
        cfg.captureEnabled = false
        cfg.inputTap = false
        let session = ClientSession(config: cfg)
        defer { session.close() }
        var began: [String] = []
        session.events.commandBegan = { began.append($0.cmd_id) }

        session.screensAsleep = true
        session.queue = [WireCommand(cmdID: "c_asleep", line: "wait 100", mode: "drive")]
        session.pump()

        #expect(began.isEmpty)
        #expect(session.inFlight == nil)
        #expect(session.queue.count == 1)
    }

    // MARK: - #14 LocalAXGuard help / identifier / high-risk window title

    @Test func axGuardDetectsHelpIdentifierAndHighRiskWindowTitleWithoutRegressingSafeControls() {
        // Icon-only button exposing risk via AXHelp or AXIdentifier.
        let helpButton = AXTargetSnapshot(role: "AXButton", help: "永久删除此项目")
        #expect(LocalAXGuard.matchRiskKeyword(in: helpButton) == "删除")

        let idButton = AXTargetSnapshot(role: "AXButton", identifier: "btn_confirm_payment")
        #expect(LocalAXGuard.matchRiskKeyword(in: idButton) == "confirm payment")

        let exactPayHelp = AXTargetSnapshot(role: "AXButton", help: "Pay")
        #expect(LocalAXGuard.matchRiskKeyword(in: exactPayHelp) == "pay")

        // Back-out button ("取消") stays safe even if its identifier mentions delete.
        let cancelBtn = AXTargetSnapshot(role: "AXButton", title: "取消", identifier: "delete_modal_cancel")
        #expect(LocalAXGuard.isBacksOut(cancelBtn))
        #expect(LocalAXGuard.matchRiskKeyword(in: cancelBtn) == nil)

        // Safe send navigation ("已发送") stays safe even with an identifier.
        let sentNav = AXTargetSnapshot(role: "AXButton", title: "已发送", identifier: "nav_send_box")
        #expect(LocalAXGuard.matchRiskKeyword(in: sentNav) == nil)

        // Generic "确定" button inside a non-sheet AXWindow titled "确认删除" gets promoted context.
        let genericOK = AXTargetSnapshot(role: "AXButton", title: "确定")
        let promotedDialog = LocalAXGuard.highRiskWindowContext(for: genericOK, windowTitle: "确认删除项目")
        #expect(promotedDialog == "确认删除项目")
        let promotedSnap = AXTargetSnapshot(role: "AXButton", title: "确定", dialog: promotedDialog)
        #expect(LocalAXGuard.matchRiskKeyword(in: promotedSnap) == "删除")

        // Non-generic safe button, editable text area, or benign settings window must NOT promote.
        let specificBtn = AXTargetSnapshot(role: "AXButton", title: "查看详情")
        #expect(LocalAXGuard.highRiskWindowContext(for: specificBtn, windowTitle: "确认删除项目").isEmpty)

        let editor = AXTargetSnapshot(role: "AXTextArea", title: "")
        #expect(LocalAXGuard.highRiskWindowContext(for: editor, windowTitle: "确认删除项目").isEmpty)

        #expect(LocalAXGuard.highRiskWindowContext(for: genericOK, windowTitle: "支付设置").isEmpty)

        // ADR 0001 invariant: ordinary non-sensitive AX timeout still proceeds without blocking.
        let guardCheck = LocalAXGuard(prompt: { _ in .cancelled("unexpected_prompt") })
        #expect(guardCheck.reviewOutcome(.timedOut, point: .zero, verb: "click") == .proceed)
        #expect(guardCheck.reviewOutcome(.timedOut, point: .zero, verb: "click", sensitiveIntent: true) == .cancelled("unexpected_prompt"))
    }

    @Test func executorLocalAXGuardUsesStructuredOutcomeAndFailsClosedOnSensitiveTimeout() {
        let poster = RecordingPoster()
        let ex = Executor(mode: .drive, poster: poster)
        let mapping = Mapping(
            shotW: 1000, shotH: 1000,
            display: DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1000, heightPt: 1000, scale: 1)
        )
        var prompted = 0
        ex.localAXGuard = LocalAXGuard(
            outcomeReader: { _ in .timedOut },
            prompt: { _ in
                prompted += 1
                return .cancelled("timeout_guard")
            }
        )

        // Sensitive intent + AX timeout fails closed before posting any OS event.
        let blocked = ex.execute(.click(x: 200, y: 200, button: .left, count: 1),
                                 mapping: mapping, sensitiveIntent: true)
        #expect(!blocked.ok)
        #expect(blocked.error == "local_ax_guard_cancelled:timeout_guard")
        #expect(prompted == 1)
        #expect(poster.log.isEmpty)

        // High-risk dialog context + AX timeout also fails closed.
        let blockedDialog = ex.execute(.click(x: 200, y: 200, button: .left, count: 1),
                                       mapping: mapping, hasHighRiskDialog: true)
        #expect(!blockedDialog.ok)
        #expect(blockedDialog.error == "local_ax_guard_cancelled:timeout_guard")
        #expect(prompted == 2)
        #expect(poster.log.isEmpty)

        // Ordinary non-sensitive click still proceeds on AX timeout (ADR 0001).
        let allowed = ex.execute(.click(x: 200, y: 200, button: .left, count: 1),
                                 mapping: mapping, sensitiveIntent: false, hasHighRiskDialog: false)
        #expect(allowed.ok)
        #expect(prompted == 2)
        #expect(!poster.log.isEmpty)
    }

    @Test func newVisibleWindowIsMaskedOnFirstFrameOrHeldUntilInitialScanCompletes() {
        let display = CGRect(x: 0, y: 0, width: 1440, height: 900)
        let rectNew = CGRect(x: 640, y: 300, width: 220, height: 26)

        // 1) Fast initial scan completes within initialScanWait -> frame #1 is already masked.
        let fast = SecureFieldMask()
        fast.trusted = { true }
        fast.focused = { _ in .none }
        fast.pidOnDisplay = { pid, _ in pid == 303 }
        fast.visibleWindowPIDs = { _ in [303] }
        fast.waitForUnseen = true
        fast.initialScanWait = 0.2
        fast.scan = { pid in .init(rects: pid == 303 ? [rectNew] : []) }
        #expect(fast.verdict(.screen(front: 303, display: display)) == .mask([rectNew]))

        // 2) Slow initial scan exceeds initialScanWait -> frame #1 is held, next frame after scan is masked.
        let slow = SecureFieldMask()
        var now = 0.0
        var queued: [() -> Void] = []
        slow.now = { now }
        slow.trusted = { true }
        slow.focused = { _ in .none }
        slow.pidOnDisplay = { pid, _ in pid == 404 }
        slow.visibleWindowPIDs = { _ in [404] }
        slow.background = { queued.append($0) }
        slow.waitForUnseen = true
        slow.initialScanWait = 0.01
        slow.initialScanGrace = 0.35
        slow.scan = { pid in .init(rects: pid == 404 ? [rectNew] : []) }

        #expect(slow.verdict(.screen(front: 404, display: display)) == .hold(.windowScanPending))
        #expect(queued.count == 1)
        queued.removeFirst()()
        now = 0.1
        #expect(slow.verdict(.screen(front: 404, display: display)) == .mask([rectNew]))

        // 3) Hung initial scan past initialScanGrace stops holding so capture never deadlocks.
        let hung = SecureFieldMask()
        var hungNow = 0.0
        var hungQueued: [() -> Void] = []
        hung.now = { hungNow }
        hung.trusted = { true }
        hung.focused = { _ in .none }
        hung.pidOnDisplay = { pid, _ in pid == 505 }
        hung.visibleWindowPIDs = { _ in [505] }
        hung.background = { hungQueued.append($0) }
        hung.waitForUnseen = true
        hung.initialScanWait = 0.005
        hung.initialScanGrace = 0.35
        hung.scan = { _ in .init(rects: []) }

        #expect(hung.verdict(.screen(front: 505, display: display)) == .hold(.windowScanPending))
        hungNow = 0.4
        #expect(hung.verdict(.screen(front: 505, display: display)) == .mask([]))
    }
}
