import CoreGraphics
import Foundation
import FreefallCore
import Testing
@testable import FreefallClient

@Suite struct SingleScreenIsolationTests {
    let displayA = DisplayGeometry(id: 101, x: 0, y: 0, widthPt: 1440, heightPt: 900, scale: 2)
    let displayB = DisplayGeometry(id: 202, x: 1440, y: 0, widthPt: 1920, heightPt: 1080, scale: 1)

    @Test func sessionCreateResolvesExactlyOneDisplayForEitherChoice() {
        let displays = [displayA, displayB]

        // Choosing display A reports ONLY display A.
        let pickedA = ClientSession.resolveSharedDisplay(
            preferredID: displayA.id,
            available: displays,
            pointer: CGPoint(x: 2000, y: 400) // pointer is on B, explicit A must win
        )
        #expect(pickedA == displayA)

        // Choosing display B reports ONLY display B.
        let pickedB = ClientSession.resolveSharedDisplay(
            preferredID: displayB.id,
            available: displays,
            pointer: CGPoint(x: 200, y: 200) // pointer is on A, explicit B must win
        )
        #expect(pickedB == displayB)

        // Default ("pointer screen at start") picks whichever screen the pointer is on.
        let pointerOnA = ClientSession.resolveSharedDisplay(
            preferredID: nil,
            available: displays,
            pointer: CGPoint(x: 500, y: 300)
        )
        #expect(pointerOnA == displayA)

        let pointerOnB = ClientSession.resolveSharedDisplay(
            preferredID: nil,
            available: displays,
            pointer: CGPoint(x: 2200, y: 500)
        )
        #expect(pointerOnB == displayB)

        // Built session.create display list always has at most 1 display.
        #expect(ClientSession.sessionCreateDisplays(for: pickedA).map(\.id) == [displayA.id])
        #expect(ClientSession.sessionCreateDisplays(for: pickedB).map(\.id) == [displayB.id])
    }

    @Test func capabilitiesNeverAdvertiseMultiDisplayOrSingleApp() {
        for mode in [InputMode.drive, .background] {
            var config = SessionConfig()
            config.mode = mode
            config.captureEnabled = true
            config.inputTap = false
            let session = ClientSession(config: config, overlay: nil)
            let caps = Set(session.capabilities)
            for forbidden in [
                "live.shared-displays",
                "screen.segments.v1",
                "input.single_window",
                "input.private_click",
                "input.bound_type",
                "ax.elements",
            ] {
                #expect(!caps.contains(forbidden), "unexpected capability \(forbidden)")
            }
        }
    }

    @Test func executorStrictlyIsolatesUnsharedDisplayBothWays() {
        let pidA: pid_t = 1111
        let pidB: pid_t = 2222
        let exec = Executor(mode: .drive, poster: RecordingPoster())
        exec.activeDisplays = { [displayA, displayB] }
        exec.focusedBounds = { pid in
            switch pid {
            case pidA: return CGRect(x: 100, y: 80, width: 800, height: 600)
            case pidB: return CGRect(x: 1600, y: 120, width: 900, height: 700)
            default: return nil
            }
        }

        // Sharing A: A's window accepted, B's window rejected.
        exec.sharedDisplay = displayA
        #expect(exec.acceptsSharedDisplayKey(pidA))
        #expect(!exec.acceptsSharedDisplayKey(pidB))

        // Slightly overhanging maximized window centered on A is still accepted.
        exec.focusedBounds = { pid in
            pid == pidA ? CGRect(x: -2, y: 0, width: 1444, height: 900) : CGRect(x: 1500, y: 0, width: 1800, height: 1000)
        }
        #expect(exec.acceptsSharedDisplayKey(pidA))
        #expect(!exec.acceptsSharedDisplayKey(pidB))

        // Reversed — sharing B: B's window accepted, A's window rejected.
        exec.sharedDisplay = displayB
        #expect(exec.acceptsSharedDisplayKey(pidB))
        #expect(!exec.acceptsSharedDisplayKey(pidA))

        // Unplugging shared Display B fails closed immediately for keys, rects, and pointer actions.
        exec.activeDisplays = { [displayA] }
        #expect(!exec.acceptsSharedDisplayKey(pidB))
        #expect(!exec.acceptsSharedDisplayRect(CGRect(x: 1600, y: 120, width: 400, height: 300)))
        let mappingB = Mapping(shotW: 1920, shotH: 1080, display: displayB)
        for cmd in [Command.click(x: 100, y: 100, button: .left, count: 1), .move(x: 100, y: 100), .scroll(x: 100, y: 100, dx: 0, dy: -3), .drag(x1: 100, y1: 100, x2: 200, y2: 200)] {
            let out = exec.execute(cmd, mapping: mappingB)
            #expect(!out.ok && out.error == "off_target_window" && out.via == "none")
        }

        // Non-activating panel (systemFocusedPID != frontmostPID) cannot trigger scopedShortcut against underlying frontmostPID.
        let panelExec = Executor(mode: .drive, poster: RecordingPoster())
        panelExec.activeDisplays = { [displayA] }
        panelExec.sharedDisplay = displayA
        panelExec.frontmostPID = { pidA }
        panelExec.systemFocusedPID = { 3333 }
        panelExec.focusedBounds = { _ in CGRect(x: 100, y: 100, width: 500, height: 400) }
        let underlyingTarget = ProcessIdentity(pid: pidA, startSec: 1, startUsec: 0)
        panelExec.targetAlive = { $0 == underlyingTarget }
        let shortcutOut = panelExec.execute(.press(keys: ["cmd", "delete"]), mapping: nil, frameRecipient: underlyingTarget)
        #expect(!shortcutOut.ok && shortcutOut.error == "stale_target" && shortcutOut.via == "none")
    }

    @Test func pointerOnUnsharedDisplayIsSuppressedBothWays() {
        let onA = CGPoint(x: 700, y: 400)
        let onB = CGPoint(x: 2100, y: 500)

        // Sharing A: pointer on A reported, pointer on B suppressed (nil).
        #expect(ClientSession.filteredPointer(onA, sharedDisplay: displayA) == ClientState.Point(x: 700, y: 400))
        #expect(ClientSession.filteredPointer(onB, sharedDisplay: displayA) == nil)

        // Sharing B: pointer on B reported, pointer on A suppressed (nil).
        #expect(ClientSession.filteredPointer(onB, sharedDisplay: displayB) == ClientState.Point(x: 2100, y: 500))
        #expect(ClientSession.filteredPointer(onA, sharedDisplay: displayB) == nil)
        #expect(ClientSession.filteredPointer(onA, sharedDisplay: nil, requireSharedDisplay: true) == nil)
    }

    @Test func executorWindowFallbackHandlesSingleDisplayMultiDisplayAndNonActivatingPanel() {
        // Single-display Mac never over-blocks when AX has no focused element.
        #expect(Executor.resolveWindowOnSharedDisplay(
            pid: 999_999,
            sharedDisplay: displayA,
            allDisplays: [displayA],
            windowBoundsForPID: { _ in [] }
        ))
        // Multi-display Mac: CGWindowList fallback allows app unambiguously on shared screen,
        // rejects app on unshared screen, and rejects app spanning both screens when AX cannot disambiguate.
        #expect(Executor.resolveWindowOnSharedDisplay(
            pid: 999_999,
            sharedDisplay: displayA,
            allDisplays: [displayA, displayB],
            windowBoundsForPID: { _ in [CGRect(x: 100, y: 100, width: 600, height: 500)] }
        ))
        #expect(!Executor.resolveWindowOnSharedDisplay(
            pid: 999_999,
            sharedDisplay: displayA,
            allDisplays: [displayA, displayB],
            windowBoundsForPID: { _ in [CGRect(x: 1600, y: 100, width: 600, height: 500)] }
        ))
        #expect(!Executor.resolveWindowOnSharedDisplay(
            pid: 999_999,
            sharedDisplay: displayA,
            allDisplays: [displayA, displayB],
            windowBoundsForPID: { _ in [
                CGRect(x: 100, y: 100, width: 600, height: 500),
                CGRect(x: 1600, y: 100, width: 600, height: 500),
            ] }
        ))

        // Drive HID keys check systemFocusedPID to block non-activating panels (Spotlight/Raycast) on unshared display.
        let exec = Executor(mode: .drive, poster: RecordingPoster())
        exec.sharedDisplay = displayA
        exec.frontmostPID = { 1111 }
        exec.systemFocusedPID = { 2222 }
        exec.focusedBounds = { pid in
            pid == 1111 ? CGRect(x: 100, y: 100, width: 600, height: 500) : CGRect(x: 1600, y: 100, width: 500, height: 300)
        }
        #expect(!exec.acceptsSharedDisplayHIDKey())

        // Fail closed when requireSharedDisplay is true and chosen display is disconnected (sharedDisplay == nil).
        exec.sharedDisplay = nil
        exec.requireSharedDisplay = true
        #expect(!exec.acceptsSharedDisplayKey(1111))
        #expect(!exec.acceptsSharedDisplayHIDKey())
        let holdOut = exec.execute(.holdMouse(button: .left), mapping: nil, directPixels: true)
        #expect(!holdOut.ok && holdOut.error == "off_target_window" && holdOut.via == "none")

        // Single-display fast path MUST match exact display ID & geometry (fails closed on unplug or equal-size promotion).
        let sameBoundsDifferentID = DisplayGeometry(id: 999, x: displayA.x, y: displayA.y, widthPt: displayA.widthPt, heightPt: displayA.heightPt, scale: displayA.scale)
        #expect(!Executor.resolveWindowOnSharedDisplay(
            pid: 999_999,
            sharedDisplay: displayB,
            allDisplays: [displayA],
            windowBoundsForPID: { _ in [] }
        ))
        #expect(!Executor.resolveWindowOnSharedDisplay(
            pid: 999_999,
            sharedDisplay: sameBoundsDifferentID,
            allDisplays: [displayA],
            windowBoundsForPID: { _ in [] }
        ))
        #expect(!Executor.resolveWindowOnSharedDisplay(
            pid: 999_999,
            sharedDisplay: displayA,
            allDisplays: [],
            windowBoundsForPID: { _ in [] }
        ))

        // Menu-bar status icons (layer 25) are excluded on BOTH primary and secondary displays omitted from menuBars.
        let statusLayer = Int(CGWindowLevelForKey(.statusWindow))
        let secondaryDisplay = DisplayGeometry(id: 20, x: -2560, y: -484, widthPt: 2560, heightPt: 1440, scale: 1)
        let primaryMenuBarOnly = [CGRect(x: 0, y: 0, width: 1440, height: 33)]
        #expect(SecureFieldMask.isMenuBarStatusItem(layer: statusLayer, rect: CGRect(x: 1200, y: 0, width: 28, height: 24), menuBars: primaryMenuBarOnly, displays: [displayA, secondaryDisplay]))
        #expect(SecureFieldMask.isMenuBarStatusItem(layer: statusLayer, rect: CGRect(x: -400, y: -484, width: 28, height: 30), menuBars: primaryMenuBarOnly, displays: [displayA, secondaryDisplay]))
        #expect(!SecureFieldMask.isMenuBarStatusItem(layer: statusLayer, rect: CGRect(x: -400, y: -454, width: 320, height: 400), menuBars: primaryMenuBarOnly, displays: [displayA, secondaryDisplay]))
    }

    @Test func secureFieldMaskIsolatesUnsharedDisplayActivityBothWays() {
        let areaA = CGRect(x: displayA.x, y: displayA.y, width: displayA.widthPt, height: displayA.heightPt)
        let boxOnB = CGRect(x: 1600, y: 200, width: 200, height: 30)
        let winOnB = CGRect(x: 1500, y: 100, width: 800, height: 600)
        let popoverBoxOnA = CGRect(x: 200, y: 120, width: 180, height: 28)
        let popoverWinOnA = CGRect(x: 160, y: 80, width: 320, height: 240)

        // Focusing a password field on unshared Display B must NOT hold or mask Display A.
        let ops = SecureFieldMask.AXOps<Int>(
            focusedApp: { .value(2) },
            app: { Int($0) },
            setTimeout: { _ in },
            focused: { _ in .value(20) },
            role: { _ in .value("AXTextField") },
            subrole: { _ in .value("AXSecureTextField") },
            frame: { _ in .value(boxOnB) },
            windowFrame: { _ in .value(winOnB) },
            pidHasWindowOnDisplay: { pid, _ in pid == 1 },
            caret: { _ in .absent },
            parent: { _ in .absent },
            childCount: { _ in .value(1) },
            same: { $0 == $1 },
            identity: { $0 },
            onPage: { _ in },
            emptyPage: { _ in },
            children: { _ in .value([]) },
            search: { _ in .absent },
            now: { 0 }
        )
        #expect(SecureFieldMask.focusedField(.screen(front: 2, display: areaA), ops) == .none)

        // Zero-size proxy rect (0,0,0,0) on Display A must NOT mask out app windowFrame on Display B.
        let zeroProxyOps = SecureFieldMask.AXOps<Int>(
            focusedApp: { .value(2) },
            app: { Int($0) },
            setTimeout: { _ in },
            focused: { _ in .value(22) },
            role: { _ in .value("AXTextField") },
            subrole: { _ in .value("AXSecureTextField") },
            frame: { _ in .value(.zero) },
            windowFrame: { el in el == 22 ? .value(.zero) : .value(winOnB) },
            appPID: { _ in 2 },
            pidHasWindowOnDisplay: { _, _ in true },
            caret: { _ in .absent },
            parent: { _ in .absent },
            childCount: { _ in .value(1) },
            same: { $0 == $1 },
            identity: { $0 },
            onPage: { _ in },
            emptyPage: { _ in },
            children: { _ in .value([]) },
            search: { _ in .absent },
            now: { 0 }
        )
        #expect(SecureFieldMask.focusedField(.screen(front: 2, display: areaA), zeroProxyOps) == .none)

        // #1217 cannotComplete fallback MUST NOT return .none when Secure Input is active (even when frontOnTop && appPID != nil && off-display).
        var cannotCompleteOps = ops
        cannotCompleteOps.focusedApp = { .failed(.cannotComplete) }
        cannotCompleteOps.frontOnTop = { _ in true }
        cannotCompleteOps.secureInput = { true }
        cannotCompleteOps.appPID = { pid_t($0) }
        cannotCompleteOps.pidHasWindowOnDisplay = { _, _ in false }
        #expect(SecureFieldMask.focusedField(.screen(front: 2, display: areaA), cannotCompleteOps) == .unknown)
        cannotCompleteOps.frontOnTop = { _ in false }
        #expect(SecureFieldMask.focusedField(.screen(front: 2, display: areaA), cannotCompleteOps) == .unknown)

        // Focusing a password field inside a popover on shared Display A whose parent app's main window is on Display B MUST remain masked.
        let popoverOps = SecureFieldMask.AXOps<Int>(
            focusedApp: { .value(2) },
            app: { Int($0) },
            setTimeout: { _ in },
            focused: { _ in .value(21) },
            role: { _ in .value("AXTextField") },
            subrole: { _ in .value("AXSecureTextField") },
            frame: { _ in .value(popoverBoxOnA) },
            windowFrame: { el in el == 21 ? .value(popoverWinOnA) : .value(winOnB) },
            appPID: { _ in 2 },
            pidHasWindowOnDisplay: { _, _ in true },
            caret: { _ in .absent },
            parent: { _ in .absent },
            childCount: { _ in .value(1) },
            same: { $0 == $1 },
            identity: { $0 },
            onPage: { _ in },
            emptyPage: { _ in },
            children: { _ in .value([]) },
            search: { _ in .absent },
            now: { 0 }
        )
        #expect(SecureFieldMask.focusedField(.screen(front: 2, display: areaA), popoverOps) == .secure(popoverBoxOnA))

        // Clicking an app on unshared Display B keeps background password scanning anchored to Display A's top window.
        let mask = SecureFieldMask()
        var scanned: [pid_t] = []
        mask.trusted = { true }
        mask.focused = { _ in .none }
        mask.pidOnDisplay = { pid, _ in pid == 1 }
        mask.topWindowPID = { _ in 1 }
        mask.background = { $0() }
        mask.scan = { pid in
            scanned.append(pid)
            return .init(rects: [CGRect(x: 200, y: 200, width: 120, height: 24)])
        }
        _ = mask.verdict(.screen(front: 2, display: areaA))
        #expect(scanned == [1])
        #expect(mask.verdict(.screen(front: 2, display: areaA)) == .mask([CGRect(x: 200, y: 200, width: 120, height: 24)]))
    }

    @Test func highLayerOverlaysAndSecurityAgentStayIsolatedAndMasked() {
        let areaA = CGRect(x: 0, y: 0, width: 1440, height: 900)
        let ownPID: pid_t = 9999
        let secPID: pid_t = 5001
        let overlayPID: pid_t = 5002
        let dockPID: pid_t = 5003
        let screenSaverLayer = Int(CGWindowLevelForKey(.screenSaverWindow))
        let windows: [[String: Any]] = [
            // SecurityAgent password prompt on Display A at screen-saver level (layer 1000)
            [
                kCGWindowOwnerPID as String: secPID,
                kCGWindowOwnerName as String: "SecurityAgent",
                kCGWindowLayer as String: screenSaverLayer,
                kCGWindowAlpha as String: 1.0,
                kCGWindowBounds as String: ["X": CGFloat(400), "Y": CGFloat(300), "Width": CGFloat(420), "Height": CGFloat(240)],
            ],
            // Overlay launcher on Display B at layer 102 (above popUpMenuWindow=101)
            [
                kCGWindowOwnerPID as String: overlayPID,
                kCGWindowOwnerName as String: "uTools",
                kCGWindowLayer as String: Int(CGWindowLevelForKey(.overlayWindow)),
                kCGWindowAlpha as String: 1.0,
                kCGWindowBounds as String: ["X": CGFloat(1700), "Y": CGFloat(200), "Width": CGFloat(600), "Height": CGFloat(360)],
            ],
            // Normal window of overlayPID on Display A
            [
                kCGWindowOwnerPID as String: overlayPID,
                kCGWindowOwnerName as String: "uTools",
                kCGWindowLayer as String: 0,
                kCGWindowAlpha as String: 1.0,
                kCGWindowBounds as String: ["X": CGFloat(100), "Y": CGFloat(100), "Width": CGFloat(500), "Height": CGFloat(400)],
            ],
            // StarDive's own DrawPanel on Display A (must NOT count as StarDive focus window)
            [
                kCGWindowOwnerPID as String: ownPID,
                kCGWindowOwnerName as String: "StarDive",
                kCGWindowLayer as String: screenSaverLayer - 1,
                kCGWindowAlpha as String: 1.0,
                kCGWindowBounds as String: ["X": CGFloat(0), "Y": CGFloat(0), "Width": CGFloat(1440), "Height": CGFloat(900)],
            ],
            // System non-focus owner (Dock) on Display A
            [
                kCGWindowOwnerPID as String: dockPID,
                kCGWindowOwnerName as String: "Dock",
                kCGWindowLayer as String: screenSaverLayer,
                kCGWindowAlpha as String: 1.0,
                kCGWindowBounds as String: ["X": CGFloat(0), "Y": CGFloat(820), "Width": CGFloat(1440), "Height": CGFloat(80)],
            ],
        ]
        let paths: (pid_t) -> String? = { pid in
            pid == dockPID ? "/System/Library/CoreServices/Dock.app/Contents/MacOS/Dock" : "/usr/bin/app"
        }
        // SecurityAgent on Display A MUST be recognized (never fail-open to .none)
        #expect(SecureFieldMask.pidHasWindowOnDisplay(windows, pid: secPID, display: areaA, ownPID: ownPID, menuBars: [], path: paths))
        // StarDive's own overlay panel and system Dock MUST be ignored
        #expect(!SecureFieldMask.pidHasWindowOnDisplay(windows, pid: ownPID, display: areaA, ownPID: ownPID, menuBars: [], path: paths))
        #expect(!SecureFieldMask.pidHasWindowOnDisplay(windows, pid: dockPID, display: areaA, ownPID: ownPID, menuBars: [], path: paths))
        // Executor.onScreenWindows MUST include layer=102 on Display B so dual-display app fails closed
        let rects = Executor.onScreenWindows(from: windows, for: overlayPID, ownPID: ownPID, menuBars: [], path: paths)
        #expect(rects.count == 2)
        #expect(!Executor.resolveWindowOnSharedDisplay(
            pid: overlayPID,
            sharedDisplay: displayA,
            allDisplays: [displayA, displayB],
            windowBoundsForPID: { _ in rects }
        ))
    }

    @Test func drivePreDispatchGuardsAndPopoverFocusPrecedence() {
        let pidA: pid_t = 4001
        let pidB: pid_t = 4002
        let poster = RecordingPoster()
        let exec = Executor(mode: .drive, poster: poster)
        exec.activeDisplays = { [displayA, displayB] }
        exec.sharedDisplay = displayA
        exec.frontmostPID = { pidB }
        exec.focusedBounds = { pid in
            pid == pidA ? CGRect(x: 100, y: 100, width: 500, height: 400)
                : CGRect(x: 1600, y: 120, width: 500, height: 400)
        }

        // Drive `.type` MUST NOT read AX focused text on an unshared display before rejecting.
        var readTextCalled = false
        exec.readDriveFocusedText = { _ in
            readTextCalled = true
            return nil
        }
        let typeOut = exec.execute(.type(text: "secret"), mapping: nil)
        #expect(!typeOut.ok && typeOut.error == "off_target_window" && typeOut.via == "none")
        #expect(!readTextCalled)
        #expect(poster.log.isEmpty)

        // Drive `cmd+q` scopedShortcut MUST reject off-display recipient before quit gesture / posting.
        let targetB = ProcessIdentity(pid: pidB, startSec: 1, startUsec: 0)
        exec.targetAlive = { $0 == targetB }
        let quitOut = exec.execute(.press(keys: ["cmd", "q"]), mapping: nil, frameRecipient: targetB)
        #expect(!quitOut.ok && quitOut.error == "off_target_window" && quitOut.via == "none")
        #expect(poster.log.isEmpty)

        // Popover focus precedence: focused element frame overrides app focused/main window when AXWindow is nil.
        let areaA = CGRect(x: 0, y: 0, width: 1440, height: 900)
        let winOnA = CGRect(x: 100, y: 100, width: 600, height: 400)
        let winOnB = CGRect(x: 1600, y: 120, width: 600, height: 400)
        let popoverOnB = CGRect(x: 1700, y: 80, width: 240, height: 32)
        let popoverOnA = CGRect(x: 300, y: 80, width: 240, height: 32)
        // Focused element in popover on Display B while main window is on Display A -> MUST block (false)
        #expect(Executor.resolveFocusedBoundsOnSharedDisplay(
            sharedArea: areaA,
            focusedWindow: { nil },
            focusedRole: { "AXTextField" },
            focusedElement: { popoverOnB },
            appFocusedWindow: { winOnA },
            appMainWindow: { winOnA }
        ) == false)
        // Focused element in popover on Display A while main window is on Display B -> MUST allow (true)
        #expect(Executor.resolveFocusedBoundsOnSharedDisplay(
            sharedArea: areaA,
            focusedWindow: { nil },
            focusedRole: { "AXTextField" },
            focusedElement: { popoverOnA },
            appFocusedWindow: { winOnB },
            appMainWindow: { winOnB }
        ) == true)
    }

    @Test func backgroundIsolationRejectsOffDisplayInspectAndNeverPoisonsLastPID() {
        let pidA: pid_t = 4101
        let pidB: pid_t = 4102
        let poster = RecordingPoster()
        let exec = Executor(mode: .background, poster: poster)
        exec.activeDisplays = { [displayA, displayB] }
        exec.sharedDisplay = displayA
        exec.focusedBounds = { pid in
            pid == pidA ? CGRect(x: 100, y: 100, width: 500, height: 400)
                : CGRect(x: 1600, y: 120, width: 500, height: 400)
        }
        exec.preferAX = false

        // Off-display `.inspect` MUST fail closed with `off_target_window`.
        let mappingB = Mapping(shotW: 1920, shotH: 1080, display: displayB)
        let inspectOut = exec.execute(.inspect(x: 100, y: 100, w: 40, h: 40), mapping: mappingB)
        #expect(!inspectOut.ok && inspectOut.error == "off_target_window" && inspectOut.via == "none")

        // Empty-desktop click on Display A (`pidAtPoint == nil`) MUST NOT fall back to Display B's frontmost app.
        let mappingA = Mapping(shotW: 1440, shotH: 900, display: displayA)
        exec.pidAtPoint = { _ in nil }
        exec.frontmostPID = { pidB }
        let emptyClick = exec.execute(.click(x: 50, y: 50, button: .left, count: 1), mapping: mappingA)
        #expect(!emptyClick.ok && emptyClick.error == "no_target_app" && emptyClick.via == "none")
        #expect(exec.lastPID == nil)

        // Rejected off-display `.type` MUST NOT poison `lastPID`; switching focus to Display A then succeeds.
        let blockedType = exec.execute(.type(text: "hi"), mapping: nil)
        #expect(!blockedType.ok && blockedType.error == "off_target_window" && blockedType.via == "none")
        #expect(exec.lastPID == nil)

        exec.frontmostPID = { pidA }
        let allowedType = exec.execute(.type(text: "hi"), mapping: nil)
        #expect(allowedType.ok)
        #expect(exec.lastPID == pidA)
    }

    @MainActor @Test func recordFrameUsesCaptureTimeFocusedPIDWithoutMainThreadAXProbe() {
        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.captureEnabled = false
        cfg.inputTap = false
        let session = ClientSession(config: cfg)
        var systemProbeCalls = 0
        session.executor.systemFocusedPID = {
            systemProbeCalls += 1
            return 9999
        }
        var recordedPIDs: [pid_t] = []
        session.executor.processIdentity = { pid in
            recordedPIDs.append(pid)
            return ProcessIdentity(pid: pid, startSec: 1, startUsec: 0)
        }
        let frame = CapturedFrame(
            jpeg: Data([0xFF, 0xD8, 0xFF, 0xD9]),
            seq: 7,
            ts: 1.0,
            width: 1440,
            height: 900,
            display: displayA,
            changedRect: nil,
            captured: 1.0,
            focusedPID: 3333
        )
        session.recordFrame(frame)
        #expect(systemProbeCalls == 0)
        #expect(recordedPIDs == [3333])
    }

    @Test func driveDirectoryDoubleClickAndShortcutSelectionWorkOnSharedDisplay() {
        let finderPID: pid_t = 4201
        let safariPID: pid_t = 4202
        let finderTarget = ProcessIdentity(pid: finderPID, startSec: 1, startUsec: 0)
        let mappingA = Mapping(shotW: 1440, shotH: 900, display: displayA)
        let folderInfo = AXElementInfo(role: "AXRow", value: "Docs", x: 100, y: 100, w: 1, h: 1, n: 1)
        let snap = ElementSnapshot(
            role: "AXRow", name: "Docs", frame: [90, 90, 120, 24], enabled: true, pid: finderPID
        )
        let folderEntry = ElementEntry(info: folderInfo, actionable: true, snapshot: snap, ref: AXNode.application(pid: finderPID))

        // 1. Drive-mode `folder` double-click MUST execute (not unconditionally fail `stale_target`).
        let drivePoster = RecordingPoster()
        let driveExec = Executor(mode: .drive, poster: drivePoster)
        driveExec.activeDisplays = { [displayA, displayB] }
        driveExec.sharedDisplay = displayA
        driveExec.frontmostPID = { finderPID }
        driveExec.processIdentity = { pid in pid == finderPID ? finderTarget : nil }
        driveExec.targetAlive = { $0 == finderTarget }
        driveExec.focusedBounds = { _ in CGRect(x: 50, y: 50, width: 600, height: 400) }
        let rowMatches = true
        driveExec.resolveBoundFolderHit = { _, pid, _ in
            Executor.FileRowHit(
                pid: pid, frame: CGRect(x: 90, y: 90, width: 120, height: 24),
                enabled: true, stillMatches: { rowMatches }, select: { true },
                readyForKeys: { true }, listFocused: { true }
            )
        }
        driveExec.resolveFolderReceiver = { _, _ in 77 }
        driveExec.areFolderModifiersClear = { true }

        let openOut = driveExec.execute(.double(x: 100, y: 100), mapping: mappingA, folder: folderEntry)
        #expect(openOut.ok)
        #expect(openOut.observed["front"] == "1")
        #expect(openOut.observed["posted"] == String(drivePoster.log.count))
        #expect(drivePoster.log.contains { $0.0.kind == .mouseDown && $0.0.clickState == 2 })

        // Mid-double-click receiver change MUST report `press_unverified` + `ax_result: "receiver_changed"`.
        drivePoster.clear()
        var receiverChecks = 0
        driveExec.resolveFolderReceiver = { _, _ in
            receiverChecks += 1
            // Check 1 (pre-post) and Check 2 (first mouseDown) succeed; Check 3 (second mouseDown) changes window.
            return receiverChecks < 3 ? 77 : 88
        }
        let interruptedOpen = driveExec.execute(.double(x: 100, y: 100), mapping: mappingA, folder: folderEntry)
        #expect(!interruptedOpen.ok)
        #expect(interruptedOpen.error == "press_unverified")
        #expect(interruptedOpen.observed["ax_result"] == "receiver_changed")
        #expect(interruptedOpen.observed["posted"] == String(drivePoster.log.count))
        #expect(!drivePoster.log.contains { $0.0.kind == .mouseDown && $0.0.clickState == 2 })
        driveExec.resolveFolderReceiver = { _, _ in 77 }

        // Off-display Finder MUST still be refused for Drive folder double-click.
        driveExec.focusedBounds = { _ in CGRect(x: 1600, y: 120, width: 600, height: 400) }
        let offDisplayOpen = driveExec.execute(.double(x: 100, y: 100), mapping: mappingA, folder: folderEntry)
        #expect(!offDisplayOpen.ok && offDisplayOpen.error == "off_target_window")

        // 2. Drive-mode `gesture: "shortcut"` (`selectFileRow` + `press cmd+o` with `frameRecipient`)
        // posts pid-events to `finderTarget` and enforces `directory.valid(target)`.
        driveExec.focusedBounds = { _ in CGRect(x: 50, y: 50, width: 600, height: 400) }
        var readyForKeys = true
        let rowHit = Executor.FileRowHit(
            pid: finderPID, frame: CGRect(x: 90, y: 90, width: 120, height: 24),
            enabled: true, stillMatches: { rowMatches }, select: { true },
            readyForKeys: { readyForKeys }, listFocused: { true }
        )
        drivePoster.clear()
        let selDrive = driveExec.selectFileRow(rowHit, at: CGPoint(x: 100, y: 100), target: finderTarget, planned: [])
        #expect(selDrive.ok)
        let cmdODrive = driveExec.execute(.press(keys: ["cmd", "o"]), mapping: mappingA, frameRecipient: finderTarget)
        #expect(cmdODrive.ok && cmdODrive.via == "pid-events")
        #expect(drivePoster.log.allSatisfy { if case .process(let p) = $0.1 { return p == finderPID } else { return false } })

        // Invalidated selection MUST fail closed with `selection_unverified` without posting.
        drivePoster.clear()
        #expect(driveExec.selectFileRow(rowHit, at: CGPoint(x: 100, y: 100), target: finderTarget, planned: []).ok)
        readyForKeys = false
        let badCmdO = driveExec.execute(.press(keys: ["cmd", "o"]), mapping: mappingA, frameRecipient: finderTarget)
        #expect(!badCmdO.ok && badCmdO.error == "selection_unverified" && drivePoster.log.isEmpty)

        // 3. Background-mode `selectFileRow` + `press cmd+o` MUST succeed to Finder even when Safari is frontmost on Display B.
        readyForKeys = true
        let bgPoster = RecordingPoster()
        let bgExec = Executor(mode: .background, poster: bgPoster)
        bgExec.activeDisplays = { [displayA, displayB] }
        bgExec.sharedDisplay = displayA
        bgExec.frontmostPID = { safariPID }
        bgExec.processIdentity = { pid in pid == finderPID ? finderTarget : ProcessIdentity(pid: pid, startSec: 2, startUsec: 0) }
        bgExec.targetAlive = { $0 == finderTarget }
        bgExec.focusedBounds = { pid in
            pid == finderPID ? CGRect(x: 50, y: 50, width: 600, height: 400)
                : CGRect(x: 1600, y: 120, width: 600, height: 400)
        }
        let selBg = bgExec.selectFileRow(rowHit, at: CGPoint(x: 100, y: 100), target: finderTarget, planned: [])
        #expect(selBg.ok && bgExec.lastPID == finderPID)
        let cmdOBg = bgExec.execute(.press(keys: ["cmd", "o"]), mapping: mappingA)
        #expect(cmdOBg.ok && cmdOBg.via == "pid-events")
        #expect(bgPoster.log.allSatisfy { if case .process(let p) = $0.1 { return p == finderPID } else { return false } })
    }

    @MainActor @Test func pumpAllowsScopedDirectoryShortcutWhenFrameRecipientsWereCleared() async {
        let finderPID: pid_t = 4301
        let finderTarget = ProcessIdentity(pid: finderPID, startSec: 1, startUsec: 0)
        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.captureEnabled = true
        cfg.inputTap = false
        let session = ClientSession(config: cfg)
        let endpointA = ScreenEndpoint(
            id: displayA.id, parent: nil, active: true, sleeping: false,
            rect: CGRect(x: displayA.x, y: displayA.y, width: displayA.widthPt, height: displayA.heightPt),
            scale: displayA.scale
        )
        session.inventory = { DisplayTopology([endpointA], main: endpointA.id) }
        let mappingA = Mapping(shotW: 1440, shotH: 900, display: displayA)
        session.executor.frontmostPID = { nil }
        session.executor.systemFocusedPID = { nil }
        session.recordFrame(CapturedFrame(
            jpeg: Data([0xFF, 0xD8, 0xFF, 0xD9]),
            seq: 14,
            ts: 3.0,
            width: 1440,
            height: 900,
            display: displayA,
            changedRect: nil,
            captured: 3.0
        ))
        // frames[14] exists, while frameRecipients[14] is nil (as after focusForDrive() activates Finder).
        let scopedBackend = Executor(mode: .drive, poster: RecordingPoster())
        scopedBackend.sharedDisplay = displayA
        let folderInfo = AXElementInfo(role: "AXRow", value: "Docs", x: 100, y: 100, w: 1, h: 1, n: 1)
        let snap = ElementSnapshot(role: "AXRow", name: "Docs", frame: [90, 90, 120, 24], enabled: true, pid: finderPID)
        let entry = ElementEntry(info: folderInfo, actionable: true, snapshot: snap, ref: AXNode.application(pid: finderPID))
        let dir = ScreenDirectory(
            target: finderTarget,
            window: AXNode.application(pid: finderPID),
            number: 1,
            row: entry,
            url: URL(fileURLWithPath: "/tmp/Docs"),
            mapping: mappingA,
            gesture: "shortcut",
            point: CGPoint(x: 100, y: 100),
            backend: scopedBackend,
            allowLocal: false,
            isTargetValid: { true }
        )
        session.activeTaskID = "task-1"
        session.screenDirectory = dir
        var preDispatchReached = false
        let prevOnFinish = session.events.commandDone
        var finishedOutcome: ExecOutcome?
        session.events.commandDone = { (cmd: WireCommand, out: ExecOutcome) in
            finishedOutcome = out
            prevOnFinish(cmd, out)
        }
        // `perform` checks `positionValid()`, which lets us prove pump() reached `scoped.perform`
        // rather than failing synchronously on the `frameRecipient == nil` guard at ClientSession.swift:2978.
        dir.positionValid = {
            preDispatchReached = true
            return false
        }
        var wire = WireCommand(
            cmdID: "c-dir-shortcut",
            line: "press cmd+o",
            frameSeq: 14,
            mode: "drive"
        )
        wire.open_folder = WireCommand.ElementRef(table: dir.token, n: 1)
        session.queue.append(wire)
        session.pump()
        // Wait briefly for `work.async` -> `scoped.perform` -> `DispatchQueue.main` finish.
        for _ in 0..<50 where finishedOutcome == nil {
            try? await Task.sleep(nanoseconds: 10_000_000)
        }
        #expect(preDispatchReached)
        #expect(finishedOutcome != nil)
    }
}
