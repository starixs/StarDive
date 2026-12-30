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
}
