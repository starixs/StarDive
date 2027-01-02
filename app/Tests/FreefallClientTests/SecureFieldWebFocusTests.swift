import ApplicationServices
import CoreGraphics
import Foundation
import Testing

@testable import FreefallClient
import FreefallCore

/// F11 and F12 with stubbed Accessibility: whole-screen focus is asked of the
/// focused application (with the short timeout set first), and a web page's
/// focus is found through the page's own focus or its caret. Web pages fail
/// closed: an empty page, a failed read, or a page no complete scan walked
/// holds the frame.
@Suite struct SecureFieldWebFocusTests {
    typealias Read<T> = SecureFieldMask.AXRead<T>

    /// A fake AX tree: element ids with their answers, and a log of every read.
    final class Tree: @unchecked Sendable {
        var role: [Int: Read<String>] = [:]
        var subrole: [Int: Read<String>] = [:]
        var frame: [Int: Read<CGRect>] = [:]
        var focused: [Int: Read<Int>] = [:]
        var caret: [Int: Read<Int>] = [:]
        var parent: [Int: Read<Int>] = [:]
        var children: [Int: Read<Int>] = [:]  // unset: one child
        var loaded: [Int: Read<Bool>] = [:]
        var editable: [Int: Read<Bool>] = [:]
        var kids: [Int: Read<[Int]>] = [:]  // the page walk; unset: none
        var search: [Int: Read<[Int]>] = [:]  // unset: not supported
        var focusedApp: Read<Int> = .value(1)
        var topOwner: pid_t?  // the process whose window is on top (frontIsOnTop's answer)
        var secureInput = false
        var log: [String] = []
        var clock = 0.0
        var tick = 0.0  // added to the clock on each read of it

        var ops: SecureFieldMask.AXOps<Int> {
            SecureFieldMask.AXOps<Int>(
                focusedApp: { self.log.append("focusedApp"); return self.focusedApp },
                frontOnTop: { front in self.log.append("frontOnTop"); return self.topOwner == front },
                secureInput: { self.log.append("secureInput"); return self.secureInput },
                app: { pid in self.log.append("app \(pid)"); return Int(pid) },
                setTimeout: { self.log.append("timeout \($0)") },
                focused: { self.log.append("focused \($0)"); return self.focused[$0] ?? .absent },
                role: { self.role[$0] ?? .absent },
                subrole: { self.subrole[$0] ?? .absent },
                frame: { self.frame[$0] ?? .absent },
                caret: { self.log.append("caret \($0)"); return self.caret[$0] ?? .absent },
                parent: { self.parent[$0] ?? .absent },
                childCount: { self.children[$0] ?? .value(1) },
                loaded: { self.loaded[$0] ?? .absent },
                editable: { self.editable[$0] ?? .absent },
                same: { $0 == $1 },
                identity: { $0 },
                onPage: { self.log.append("page \($0)") },
                emptyPage: { self.log.append("emptyPage \($0)") },
                children: { self.log.append("children \($0)"); return self.kids[$0] ?? .value([]) },
                search: { self.log.append("search \($0)"); return self.search[$0] ?? .absent },
                now: { self.clock += self.tick; return self.clock })
        }

        func field(_ id: Int, secure: Bool, at f: CGRect = CGRect(x: 5, y: 6, width: 70, height: 20)) {
            role[id] = .value("AXTextField")
            subrole[id] = .value(secure ? "AXSecureTextField" : "")
            frame[id] = .value(f)
        }
    }

    static let box = CGRect(x: 5, y: 6, width: 70, height: 20)

    // MARK: F11

    @Test func wholeScreenAsksTheFocusedAppWithTheTimeoutSetFirst() {
        let t = Tree()
        t.focused[1] = .value(10)
        t.field(10, secure: true)
        #expect(SecureFieldMask.focusedField(.screen(front: nil), t.ops) == .secure(Self.box))
        #expect(Array(t.log.prefix(4)) == ["focusedApp", "timeout 1", "focused 1", "timeout 10"])
    }

    @Test func eachFocusedAppAnswerIsClassified() {
        let cases: [(Read<Int>, SecureFieldMask.FocusedField)] = [
            (.absent, .none), (.failed(.cannotComplete), .unknown), (.failed(.apiDisabled), .noAccess),
        ]
        for (answer, want) in cases {
            let t = Tree()
            t.focusedApp = answer
            #expect(SecureFieldMask.focusedField(.screen(front: 42), t.ops) == want)
            // Nothing else is asked; "cannot complete" only looks at the windows.
            #expect(t.log.filter { $0 != "frontOnTop" } == ["focusedApp"])
        }
    }

    // MARK: public #1217: the system-wide read fails, the front app answers

    /// The reported Mac: the system-wide focused-application read fails with
    /// kAXErrorCannotComplete, the frontmost app (42) owns the top window.
    func cannotComplete(top: pid_t? = 42) -> Tree {
        let t = Tree()
        t.focusedApp = .failed(.cannotComplete)
        t.topOwner = top
        return t
    }

    @Test func theFrontAppIsAskedWhenTheSystemWideReadCannotComplete() {
        let t = cannotComplete()
        t.focused[42] = .value(10)
        t.field(10, secure: true)
        #expect(SecureFieldMask.focusedField(.screen(front: 42), t.ops) == .secure(Self.box))
        #expect(Array(t.log.prefix(6)) == ["focusedApp", "frontOnTop", "app 42", "timeout 42", "focused 42", "timeout 10"])

        let plain = cannotComplete()
        plain.focused[42] = .value(10)
        plain.field(10, secure: false)
        #expect(SecureFieldMask.focusedField(.screen(front: 42), plain.ops) == SecureFieldMask.FocusedField.none)
    }

    @Test func theFallbackStillFindsAPasswordFieldInAWebPage() {
        let t = cannotComplete()
        t.focused[42] = .value(2)
        t.role[2] = .value("AXWebArea")
        t.focused[2] = .value(10)
        t.field(10, secure: true)
        #expect(SecureFieldMask.focusedField(.screen(front: 42), t.ops) == .secure(Self.box))
    }

    @Test func anotherAppsWindowOnTopKeepsTheFrameHeld() {
        // A password manager's panel (pid 7) can take focus without becoming
        // frontmost: the front app is not asked.
        for top in [pid_t(7), nil] {
            let t = cannotComplete(top: top)
            t.focused[42] = .value(10)
            t.field(10, secure: false)
            #expect(SecureFieldMask.focusedField(.screen(front: 42), t.ops) == .unknown)
            #expect(!t.log.contains("app 42"))
        }
        let noFront = cannotComplete()
        #expect(SecureFieldMask.focusedField(.screen(front: nil), noFront.ops) == .unknown)
    }

    @Test func theFallbackHoldsWhenTheFrontAppNamesNoFocusOrFails() {
        let absent = cannotComplete()  // no focused element: focus may be in another process
        #expect(SecureFieldMask.focusedField(.screen(front: 42), absent.ops) == .unknown)
        let failed = cannotComplete()
        failed.focused[42] = .failed(.cannotComplete)
        #expect(SecureFieldMask.focusedField(.screen(front: 42), failed.ops) == .unknown)
        let noRole = cannotComplete()
        noRole.focused[42] = .value(10)
        noRole.role[10] = .failed(.failure)
        #expect(SecureFieldMask.focusedField(.screen(front: 42), noRole.ops) == .unknown)
    }

    @Test func onlyCannotCompleteFallsBack() {
        for error in [AXError.failure, .notImplemented, .attributeUnsupported, .invalidUIElement] {
            let t = Tree()
            t.focusedApp = .failed(error)
            t.topOwner = 42
            t.focused[42] = .value(10)
            t.field(10, secure: false)
            #expect(SecureFieldMask.focusedField(.screen(front: 42), t.ops) == .unknown)
            #expect(!t.log.contains("app 42"))
        }
        let off = Tree()
        off.focusedApp = .failed(.apiDisabled)
        off.topOwner = 42
        #expect(SecureFieldMask.focusedField(.screen(front: 42), off.ops) == .noAccess)
    }

    @Test func onlyTheFrontAppsOwnWindowOnTopAllowsTheFallback() {
        func w(_ pid: pid_t, _ name: String = "App", layer: Int = 0, alpha: Double = 1, size: CGFloat = 300) -> [String: Any] {
            [kCGWindowOwnerPID as String: pid, kCGWindowOwnerName as String: name, kCGWindowLayer as String: layer,
             kCGWindowAlpha as String: alpha,
             kCGWindowBounds as String: ["X": CGFloat(0), "Y": CGFloat(0), "Width": size, "Height": size]]
        }
        func onTop(_ windows: [[String: Any]]) -> Bool {
            SecureFieldMask.frontIsOnTop(windows, front: 42, excluding: 1, path: Self.path)
        }
        #expect(onTop([w(42)]))
        #expect(onTop([w(1, layer: 101), w(42)]))  // our own overlay
        #expect(onTop([w(9, alpha: 0), w(8, size: 1), w(42)]))  // invisible, empty
        // The Dock, the menu bar and the system's menu bar items never take focus.
        #expect(onTop([w(30, "Window Server", layer: 24), w(31, "Control Center", layer: 25),
                       w(32, "SystemUIServer", layer: 25), w(33, "Dock", layer: 20), w(42)]))
        // Any other process above the front app's top window, at any level: hold.
        for layer in [0, 3, 8, 20, 25, 101, 1000] {
            #expect(!onTop([w(7, "Passwords", layer: layer), w(42)]), "layer \(layer)")
        }
        #expect(!onTop([w(7, "loginwindow", layer: 2002), w(42)]))  // an authentication or lock window
        #expect(!onTop([]))  // the front app has no window on screen
        #expect(!onTop([w(30, "Window Server", layer: 24)]))
        #expect(!onTop([w(42, alpha: 0)]))
    }

    /// Stub executables: 30 to 33 are the real system processes; 40 names
    /// itself "Dock" from an app bundle; 41 cannot be read.
    static let paths: [pid_t: String] = [
        30: "/System/Library/PrivateFrameworks/SkyLight.framework/Versions/A/Resources/WindowServer",
        31: "/System/Library/CoreServices/ControlCenter.app/Contents/MacOS/ControlCenter",
        32: "/System/Library/CoreServices/SystemUIServer.app/Contents/MacOS/SystemUIServer",
        33: "/System/Library/CoreServices/Dock.app/Contents/MacOS/Dock",
        40: "/Applications/Dock.app/Contents/MacOS/Dock",
        // The writable data volume. Split so the public export does not read
        // it as a machine path and drop this file (#393).
        43: "/System/Volumes/Data/Users/" + "x/Dock",
        44: "/System/Library/CoreServices/Dock.app/Contents/MacOS/Dock2",
        45: "/System/Library/PrivateFrameworks/SkyLight.framework/Resources/WindowServer",
    ]
    static func path(_ pid: pid_t) -> String? { paths[pid] }

    @Test func aSystemNameCountsOnlyFromABinaryUnderSystem() {
        func w(_ pid: pid_t, _ name: String, layer: Int) -> [String: Any] {
            [kCGWindowOwnerPID as String: pid, kCGWindowOwnerName as String: name, kCGWindowLayer as String: layer,
             kCGWindowAlpha as String: 1.0,
             kCGWindowBounds as String: ["X": CGFloat(0), "Y": CGFloat(0), "Width": CGFloat(300), "Height": CGFloat(300)]]
        }
        let front = w(42, "App", layer: 0)
        func onTop(_ above: [String: Any]) -> Bool {
            SecureFieldMask.frontIsOnTop([above, front], front: 42, excluding: 1, path: Self.path)
        }
        #expect(onTop(w(33, "Dock", layer: 20)))  // the real Dock
        #expect(!onTop(w(40, "Dock", layer: 20)))  // an app calling itself Dock
        #expect(!onTop(w(41, "Control Center", layer: 25)))  // path unreadable
        #expect(!onTop(w(43, "Dock", layer: 20)))  // under /System/Volumes/, not the system volume
        #expect(!onTop(w(44, "Dock", layer: 20)))  // under /System/, but not Dock's exact binary
        #expect(!onTop(w(33, "Control Center", layer: 25)))  // Dock's binary under another listed name
        #expect(onTop(w(45, "WindowServer", layer: 24)))  // WindowServer's other exact path
        #expect(onTop(w(30, "Window Server", layer: 24)) && onTop(w(31, "Control Center", layer: 25)))
        #expect(onTop(w(32, "SystemUIServer", layer: 25)))
        #expect(!onTop(w(33, "Passwords", layer: 3)))  // a /System/ binary with another name is not listed
        #expect(!SecureFieldMask.isSystemNonFocusOwner(name: nil, pid: 33, path: Self.path))
        // The live reader finds this process's own executable.
        #expect(SecureFieldMask.processPath(ProcessInfo.processInfo.processIdentifier) != nil)
    }

    /// Menu bars of two screens, Quartz global points: 1512 wide with a 37-pt
    /// bar at the top, and a second screen to its right with a 24-pt bar.
    static let bars = [CGRect(x: 0, y: 0, width: 1512, height: 37), CGRect(x: 1512, y: 0, width: 1920, height: 24)]

    func at(_ pid: pid_t, _ name: String, layer: Int, _ r: CGRect) -> [String: Any] {
        [kCGWindowOwnerPID as String: pid, kCGWindowOwnerName as String: name, kCGWindowLayer as String: layer,
         kCGWindowAlpha as String: 1.0,
         kCGWindowBounds as String: ["X": r.minX, "Y": r.minY, "Width": r.width, "Height": r.height]]
    }

    func onTop(_ above: [String: Any]) -> Bool {
        let front = at(42, "App", layer: 0, CGRect(x: 100, y: 60, width: 800, height: 600))
        return SecureFieldMask.frontIsOnTop([above, front], front: 42, excluding: 1, menuBars: Self.bars, path: Self.path)
    }

    @Test func anotherAppsMenuBarItemDoesNotStopTheFallback() {
        // A third-party menu bar icon: its own process, level 25, inside the bar.
        #expect(onTop(at(7, "Dropbox", layer: 25, CGRect(x: 1200, y: 0, width: 30, height: 37))))
        #expect(onTop(at(7, "Dropbox", layer: 25, CGRect(x: 1600, y: 0, width: 28, height: 24))))  // second screen
    }

    @Test func aPanelAtTheStatusLevelBelowTheMenuBarHolds() {
        // A password manager's quick panel at level 25, below the menu bar.
        #expect(!onTop(at(7, "Passwords", layer: 25, CGRect(x: 1100, y: 37, width: 360, height: 420))))
        // Taller than the bar, though it starts at the top.
        #expect(!onTop(at(7, "Passwords", layer: 25, CGRect(x: 1100, y: 0, width: 360, height: 420))))
        // Bar-sized on the second screen's taller first-screen bar height: too tall for its own bar.
        #expect(!onTop(at(7, "Item", layer: 25, CGRect(x: 1600, y: 0, width: 28, height: 37))))
        // Bar-sized but not at the status level (a dropdown is at 101).
        #expect(!onTop(at(7, "Menu", layer: 101, CGRect(x: 1200, y: 0, width: 30, height: 37))))
        #expect(!onTop(at(7, "Item", layer: 24, CGRect(x: 1200, y: 0, width: 30, height: 37))))
        // No menu bar known (hidden): no exception.
        let item = at(7, "Dropbox", layer: 25, CGRect(x: 1200, y: 0, width: 30, height: 37))
        let front = at(42, "App", layer: 0, CGRect(x: 100, y: 60, width: 800, height: 600))
        #expect(!SecureFieldMask.frontIsOnTop([item, front], front: 42, excluding: 1, menuBars: [], path: Self.path))
    }

    @Test func underSecureInputTheFallbackHoldsUnlessItFoundThePasswordField() {
        // Plain field, web page: some process is taking a secret, maybe not this app.
        let plain = cannotComplete()
        plain.secureInput = true
        plain.focused[42] = .value(10)
        plain.field(10, secure: false)
        #expect(SecureFieldMask.focusedField(.screen(front: 42), plain.ops) == .unknown)

        let page = cannotComplete()
        page.secureInput = true
        page.focused[42] = .value(2)
        page.role[2] = .value("AXWebArea")
        #expect(SecureFieldMask.focusedField(.screen(front: 42), page.ops) == .unknown)

        // The password field itself: masked as before.
        let secure = cannotComplete()
        secure.secureInput = true
        secure.focused[42] = .value(10)
        secure.field(10, secure: true)
        #expect(SecureFieldMask.focusedField(.screen(front: 42), secure.ops) == .secure(Self.box))

        // Without Secure Input the plain field passes.
        let off = cannotComplete()
        off.focused[42] = .value(10)
        off.field(10, secure: false)
        #expect(SecureFieldMask.focusedField(.screen(front: 42), off.ops) == SecureFieldMask.FocusedField.none)
    }

    @Test func secureInputDoesNotChangeTheNormalPath() {
        // The system-wide read answered: Secure Input is not consulted.
        let t = Tree()
        t.secureInput = true
        t.focused[1] = .value(10)
        t.field(10, secure: false)
        #expect(SecureFieldMask.focusedField(.screen(front: 1), t.ops) == SecureFieldMask.FocusedField.none)
        #expect(!t.log.contains("secureInput") && !t.log.contains("frontOnTop"))
    }

    // MARK: F12

    func page() -> Tree {
        let t = Tree()
        t.focusedApp = .value(42)
        t.focused[42] = .value(2)
        t.role[2] = .value("AXWebArea")
        return t
    }

    @Test func aPagesOwnFocusIsThePasswordField() {
        let t = page()
        t.focused[2] = .value(10)
        t.field(10, secure: true)
        #expect(SecureFieldMask.focusedField(.screen(front: 42), t.ops) == .secure(Self.box))
        #expect(!t.log.contains("caret 2"))  // its focus answered
    }

    @Test func theCaretFindsThePasswordFieldWhenThePageSaysItselfIsFocused() {
        let t = page()
        t.focused[2] = .value(2)
        t.caret[2] = .value(10)
        t.field(10, secure: true)
        #expect(SecureFieldMask.focusedField(.screen(front: 42), t.ops) == .secure(Self.box))
    }

    @Test func aCaretInsideAPasswordFieldCountsAsTheField() {
        let t = page()
        t.focused[2] = .absent
        t.caret[2] = .value(11)
        t.role[11] = .value("AXStaticText")
        t.parent[11] = .value(12)
        t.role[12] = .value("AXGroup")
        t.parent[12] = .value(10)
        t.field(10, secure: true)
        #expect(SecureFieldMask.focusedField(.screen(front: 42), t.ops) == .secure(Self.box))
    }

    @Test func aCaretInAnOrdinaryFieldIsNotMasked() {
        let t = page()
        t.caret[2] = .value(11)
        t.role[11] = .value("AXStaticText")
        t.parent[11] = .value(10)
        t.field(10, secure: false)
        t.parent[10] = .value(2)  // the walk stops at the page
        #expect(SecureFieldMask.focusedField(.screen(front: 42), t.ops) == .none)
    }

    @Test func aFramesPageIsAskedInTurn() {
        let t = page()
        t.focused[2] = .value(3)
        t.role[3] = .value("AXWebArea")
        t.focused[3] = .value(10)
        t.field(10, secure: true)
        #expect(SecureFieldMask.focusedField(.screen(front: 42), t.ops) == .secure(Self.box))
    }

    @Test func aPageThatAnswersButNeverSaysWhereIsReportedWithItsIdentity() {
        for (focus, caret) in [(Read<Int>.absent, Read<Int>.absent), (.value(2), .absent), (.absent, .value(2))] {
            let t = page()
            t.focused[2] = focus
            t.caret[2] = caret
            #expect(SecureFieldMask.focusedField(.screen(front: 42), t.ops) == .webArea(page: 2))
            #expect(t.log.contains("page 2") && !t.log.contains { $0.hasPrefix("emptyPage") })
        }
        // In a frame: the innermost page that answered.
        let t = page()
        t.focused[2] = .value(3)
        t.role[3] = .value("AXWebArea")
        #expect(SecureFieldMask.focusedField(.screen(front: 42), t.ops) == .webArea(page: 3))
    }

    /// N2: non-degradable reads on the web path that fail stay fail-closed (`.unknown` / `.noAccess`);
    /// canvas/WebGL/cross-origin iframe reads on `focused(area)` / `caret(area)` degrade to `.webArea`
    /// for whole-page `checkPage` verification ONLY when `!secureInput`, and stay `.unknown` under `secureInput`.
    @Test func anyFailedReadOnTheWebPathIsUnknown() {
        let hardFailures: [(String, (Tree) -> Void)] = [
            ("caret cannotComplete", { $0.caret[2] = .failed(.cannotComplete) }),
            ("children", { $0.children[2] = .failed(.cannotComplete) }),
            ("focused element's role", { t in t.focused[2] = .value(10); t.role[10] = .failed(.cannotComplete) }),
            ("caret element's parent", { t in t.caret[2] = .value(11); t.role[11] = .value("AXStaticText")
                t.parent[11] = .failed(.cannotComplete) }),
            ("parent's subrole", { t in t.caret[2] = .value(11); t.role[11] = .value("AXStaticText")
                t.parent[11] = .value(12); t.role[12] = .value("AXGroup"); t.subrole[12] = .failed(.cannotComplete) }),
        ]
        for (what, broken) in hardFailures {
            let t = page()
            broken(t)
            #expect(SecureFieldMask.focusedField(.screen(front: 42), t.ops) == .unknown, "\(what)")
        }
        let t = page()
        t.focused[2] = .failed(.apiDisabled)
        #expect(SecureFieldMask.focusedField(.screen(front: 42), t.ops) == .noAccess)

        // Degradable canvas/WebGL/cross-origin iframe errors degrade to .webArea(page: 2) when !secureInput,
        // and stay strictly .unknown when secureInput == true.
        let degradableFocusErrors: [AXError] = [.notImplemented, .cannotComplete, .invalidUIElement]
        for err in degradableFocusErrors {
            let open = page()
            open.focused[2] = .failed(err)
            #expect(SecureFieldMask.focusedField(.screen(front: 42), open.ops) == .webArea(page: 2), "focus \(err.rawValue)")

            let secured = page()
            secured.secureInput = true
            secured.focused[2] = .failed(err)
            #expect(SecureFieldMask.focusedField(.screen(front: 42), secured.ops) == .unknown, "secure focus \(err.rawValue)")
        }

        let degradableCaretErrors: [AXError] = [
            .parameterizedAttributeUnsupported, .attributeUnsupported, .notImplemented, .noValue, .illegalArgument,
        ]
        for err in degradableCaretErrors {
            let open = page()
            open.caret[2] = .failed(err)
            #expect(SecureFieldMask.focusedField(.screen(front: 42), open.ops) == .webArea(page: 2), "caret \(err.rawValue)")

            let secured = page()
            secured.secureInput = true
            secured.caret[2] = .failed(err)
            #expect(SecureFieldMask.focusedField(.screen(front: 42), secured.ops) == .unknown, "secure caret \(err.rawValue)")
        }
    }

    /// A page with no children: its web content is not exposed (the
    /// browser's tree is off) or not built yet. Held, never sent unmasked.
    @Test func aPageThatShowsNoContentIsHeldAsHidden() {
        for empty in [Read<Int>.value(0), .absent] {
            let t = page()
            t.children[2] = empty
            #expect(SecureFieldMask.focusedField(.screen(front: 42), t.ops) == .hiddenPage)
            #expect(!t.log.contains("focused 2"))  // nothing more is asked of it
            #expect(t.log.contains("emptyPage 42"))  // S3: its app is asked for its tree
        }
        // The same inside a frame.
        let t = page()
        t.focused[2] = .value(3)
        t.role[3] = .value("AXWebArea")
        t.children[3] = .value(0)
        #expect(SecureFieldMask.focusedField(.screen(front: 42), t.ops) == .hiddenPage)
        // Holds as .webPageHidden when Secure Event Input is active, fails open without freezing when inactive.
        let (m, _) = mask()
        m.focused = { _ in .hiddenPage }
        m.isSecureInput = { false }
        #expect(m.verdict(.screen(front: 42)) == .mask([]))
        m.isSecureInput = { true }
        #expect(m.verdict(.screen(front: 42)) == .hold(.webPageHidden))
        #expect(m.verdict(.screen(front: nil)) == .hold(.webPageHidden))
        let text = SecureFieldMask.Hold.webPageHidden.overlayText
        #expect(text.contains("can't see this page's content") && !text.contains("Click into"))
    }

    @Test func emptyEditableLoadedWebAreaDoesNotFalseHold() {
        // Blank Mail / Webmail compose body: childCount == 0, loaded == true, editable == true, secureInput == false.
        let t = page()
        t.children[2] = .value(0)
        t.loaded[2] = .value(true)
        t.editable[2] = .value(true)
        t.secureInput = false
        #expect(SecureFieldMask.focusedField(.screen(front: 42), t.ops) == .none)
        #expect(!t.log.contains("emptyPage 42"))

        // Nested <iframe contenteditable> compose body also resolves to .none.
        let nested = page()
        nested.focused[2] = .value(3)
        nested.role[3] = .value("AXWebArea")
        nested.children[3] = .value(0)
        nested.loaded[3] = .value(true)
        nested.editable[3] = .value(true)
        #expect(SecureFieldMask.focusedField(.screen(front: 42), nested.ops) == .none)
        #expect(!nested.log.contains("emptyPage 42"))

        // End-to-end verdict still flows and keeps background window password scan active.
        let (m, c) = mask()
        m.focused = { SecureFieldMask.focusedField($0, t.ops) }
        #expect(m.verdict(.screen(front: 42)) == .mask([]))
        #expect(c.queued.count == 1)
        runAll(c)
        #expect(m.verdict(.screen(front: 42)) == .mask([CGRect(x: 1, y: 2, width: 30, height: 10)]))
    }

    @Test func emptyWebAreaStaysFailClosedUnlessAllFourGuardsHold() {
        func readyEmpty() -> Tree {
            let t = page()
            t.children[2] = .value(0)
            t.loaded[2] = .value(true)
            t.editable[2] = .value(true)
            t.secureInput = false
            return t
        }
        // Baseline passes when all four guards hold.
        #expect(SecureFieldMask.focusedField(.screen(front: 42), readyEmpty().ops) == .none)

        // Breaking any of the four guards with false/absent keeps returning .hiddenPage (.webPageHidden).
        let hiddenCases: [(String, (Tree) -> Void)] = [
            ("childCount absent", { $0.children[2] = .absent }),
            ("childCount negative", { $0.children[2] = .value(-1) }),
            ("loaded false", { $0.loaded[2] = .value(false) }),
            ("loaded absent", { $0.loaded[2] = .absent }),
            ("editable false", { $0.editable[2] = .value(false) }),
            ("editable absent", { $0.editable[2] = .absent }),
            ("secureInput active", { $0.secureInput = true }),
        ]
        for (label, mutate) in hiddenCases {
            let t = readyEmpty()
            mutate(t)
            #expect(SecureFieldMask.focusedField(.screen(front: 42), t.ops) == .hiddenPage, "\(label)")
            #expect(t.log.contains("emptyPage 42"), "\(label) should still request manual AX")
        }

        // Any AX read failure stays fail-closed via WebReadFailed (.unknown or .noAccess).
        let failedCases: [(String, (Tree) -> Void, SecureFieldMask.FocusedField)] = [
            ("childCount failed", { $0.children[2] = .failed(.cannotComplete) }, .unknown),
            ("loaded failed", { $0.loaded[2] = .failed(.cannotComplete) }, .unknown),
            ("editable failed", { $0.editable[2] = .failed(.cannotComplete) }, .unknown),
            ("loaded apiDisabled", { $0.loaded[2] = .failed(.apiDisabled) }, .noAccess),
            ("editable apiDisabled", { $0.editable[2] = .failed(.apiDisabled) }, .noAccess),
        ]
        for (label, mutate, want) in failedCases {
            let t = readyEmpty()
            mutate(t)
            #expect(SecureFieldMask.focusedField(.screen(front: 42), t.ops) == want, "\(label)")
        }
    }

    @Test func perElementApiDisabledWhileTrustedHoldsAsFocusedUnknownWithoutNoAccess() {
        // When AXIsProcessTrusted() is still true, a per-element kAXErrorAPIDisabled must NOT
        // falsely claim global .noAccess; with Secure Input it holds .focusedUnknown, without Secure Input it fails open.
        let (m, c) = mask()
        var trustChecks = 0
        m.trusted = {
            trustChecks += 1
            return true
        }
        m.isSecureInput = { true }
        m.focused = { _ in .noAccess }
        #expect(m.verdict(.screen(front: 42)) == .hold(.focusedUnknown))
        #expect(trustChecks == 2)  // initial guard + fresh re-check bypassing the 1s cache
        #expect(c.queued.isEmpty)  // 0 ms hold under Secure Input; no background scan launched

        m.isSecureInput = { false }
        #expect(m.verdict(.screen(front: 42)) == .mask([]))
        #expect(!c.queued.isEmpty)  // non-secure app continues background scan without freezing screen

        // When global Accessibility permission truly drops mid-cache (< 1s), fresh re-check catches it.
        let (revoked, rc) = mask()
        var revokedChecks = 0
        var trustedNow = true
        revoked.trusted = {
            revokedChecks += 1
            return trustedNow
        }
        revoked.focused = { _ in .none }
        #expect(revoked.verdict(.screen(front: 42)) == .mask([]))
        #expect(revokedChecks == 1)

        rc.t = 0.2  // still inside the 1s trust cache window
        trustedNow = false
        var focusedCalls = 0
        revoked.focused = { _ in focusedCalls += 1; return .noAccess }
        #expect(revoked.verdict(.screen(front: 42)) == .hold(.noAccess))
        #expect(revokedChecks == 2 && focusedCalls == 1)

        // Updated false cache immediately holds subsequent frames as .noAccess without probing.
        rc.t = 0.3
        #expect(revoked.verdict(.screen(front: 42)) == .hold(.noAccess))
        #expect(revokedChecks == 2 && focusedCalls == 1)
    }

    @Test func caretParameterizedAttributeUnsupportedFallsBackToPageCheck() {
        // caretRead maps .parameterizedAttributeUnsupported to .absent while keeping real failures fail-closed.
        if case .absent = SecureFieldMask.caretRead(.parameterizedAttributeUnsupported, nil as Int?) {
            // expected
        } else {
            Issue.record("expected .parameterizedAttributeUnsupported to map to .absent")
        }
        for err in [AXError.cannotComplete, .illegalArgument, .apiDisabled, .failure] {
            if case .failed(let got) = SecureFieldMask.caretRead(err, nil as Int?) {
                #expect(got == err)
            } else {
                Issue.record("expected \(err.rawValue) to remain .failed")
            }
        }

        // In webFocus, a WebView rejecting AXUIElementForTextMarker falls back cleanly to .page(area) -> checkPage.
        let t = page()
        t.focused[2] = .absent
        t.caret[2] = SecureFieldMask.caretRead(.parameterizedAttributeUnsupported, nil)
        #expect(SecureFieldMask.focusedField(.screen(front: 42), t.ops) == .webArea(page: 2))
        #expect(t.log.contains("page 2"))

        let (m, c) = mask()
        m.focused = { SecureFieldMask.focusedField($0, t.ops) }
        // Non-freezing async page check: frame 1 flows while checkPage runs in background.
        #expect(m.verdict(.screen(front: 42)) == .mask([]))
        runAll(c)
        #expect(c.checked == [2])
        #expect(m.verdict(.screen(front: 42)) == .mask([CGRect(x: 1, y: 2, width: 30, height: 10)]))
    }

    @Test func framesNestedPastTheLimitDegradeToPageCheckUnlessSecureInput() {
        let t = page()
        for id in 2..<8 {
            t.role[id] = .value("AXWebArea")
            t.focused[id] = .value(id + 1)
        }
        #expect(SecureFieldMask.focusedField(.screen(front: 42), t.ops) == .webArea(page: 6))

        let secured = page()
        secured.secureInput = true
        for id in 2..<8 {
            secured.role[id] = .value("AXWebArea")
            secured.focused[id] = .value(id + 1)
        }
        #expect(SecureFieldMask.focusedField(.screen(front: 42), secured.ops) == .unknown)
    }

    @Test func singleDisplaySkipsCrossDisplayWindowFrameIPCsAndBatchesRoleSubrole() {
        let t = Tree()
        t.focused[1] = .value(10)
        t.field(10, secure: false)
        var windowFrameCalls = 0
        var frameCalls = 0
        var batchCalls = 0
        var ops = t.ops
        ops.displayCount = { 1 }
        ops.windowFrame = { _ in windowFrameCalls += 1; return .value(CGRect(x: 0, y: 0, width: 1440, height: 900)) }
        ops.frame = { _ in frameCalls += 1; return .value(Self.box) }
        ops.roleAndSubrole = { id in
            batchCalls += 1
            return (t.role[id] ?? .absent, t.subrole[id] ?? .absent)
        }
        let display = CGRect(x: 0, y: 0, width: 1440, height: 900)
        #expect(SecureFieldMask.focusedField(.screen(front: 1, display: display), ops) == .none)
        #expect(windowFrameCalls == 0 && frameCalls == 0 && batchCalls == 1)

        // Multi-display keeps cross-display isolation intact.
        ops.displayCount = { 2 }
        ops.windowFrame = { _ in windowFrameCalls += 1; return .value(CGRect(x: 2000, y: 0, width: 1440, height: 900)) }
        #expect(SecureFieldMask.focusedField(.screen(front: 1, display: display), ops) == .none)
        #expect(windowFrameCalls == 1)
    }

    @Test func checkPageSkipsTransientInvalidUIElementChildrenButFailsClosedOnRootOrTimeout() {
        // 1) Tree-walk path: transient destroyed child (.invalidUIElement) is skipped cleanly.
        let t = page()
        t.kids[2] = .value([3, 4, 5])
        t.role[3] = .failed(.invalidUIElement)
        t.role[4] = .value("AXGroup")
        t.kids[4] = .failed(.invalidUIElement)
        t.role[5] = .value("AXGroup")
        t.kids[5] = .value([])
        #expect(SecureFieldMask.checkPage(2, t.ops) == .clean)

        // A sibling password field is still detected even if another child was destroyed.
        t.kids[5] = .value([10])
        t.field(10, secure: true)
        #expect(SecureFieldMask.checkPage(2, t.ops) == .found)

        // Root invalidation, timeout (.cannotComplete), or apiDisabled ALWAYS stays .failed.
        let rootInvalid = page()
        rootInvalid.role[2] = .failed(.invalidUIElement)
        #expect(SecureFieldMask.checkPage(2, rootInvalid.ops) == .failed)

        let childTimeout = page()
        childTimeout.kids[2] = .value([3])
        childTimeout.role[3] = .failed(.cannotComplete)
        #expect(SecureFieldMask.checkPage(2, childTimeout.ops) == .failed)

        let childApiOff = page()
        childApiOff.kids[2] = .value([3])
        childApiOff.role[3] = .failed(.apiDisabled)
        #expect(SecureFieldMask.checkPage(2, childApiOff.ops) == .failed)

        // 2) Search predicate path: transient destroyed match (.invalidUIElement) is skipped, timeout fails.
        let searchTree = page()
        searchTree.search[2] = .value([10, 11])
        searchTree.role[10] = .failed(.invalidUIElement)
        searchTree.field(11, secure: false)
        #expect(SecureFieldMask.checkPage(2, searchTree.ops) == .clean)
        searchTree.role[10] = .failed(.cannotComplete)
        #expect(SecureFieldMask.checkPage(2, searchTree.ops) == .failed)
    }

    @Test func aNonWebFocusIsNeverAskedForACaret() {
        let t = Tree()
        t.focusedApp = .value(42)
        t.focused[42] = .value(10)
        t.field(10, secure: false)
        #expect(SecureFieldMask.focusedField(.screen(front: 42), t.ops) == .none)
        #expect(!t.log.contains { $0.hasPrefix("caret") })
    }

    // MARK: Verdicts for a page that would not say where its focus is (S1)

    final class Clock: @unchecked Sendable {
        var t = 0.0
        var queued: [() -> Void] = []
        var result = SecureFieldMask.PageCheck.clean
        var checked: [Int] = []
    }

    func mask(page: Int = 2) -> (SecureFieldMask, Clock) {
        let m = SecureFieldMask()
        let c = Clock()
        m.now = { c.t }
        m.trusted = { true }
        m.isSecureInput = { false }
        m.background = { c.queued.append($0) }
        m.focused = { _ in .webArea(page: page) }
        m.scan = { _ in .init(rects: [CGRect(x: 1, y: 2, width: 30, height: 10)]) }  // another field of the app
        m.checkPage = { c.checked.append($0); return c.result }
        return (m, c)
    }

    func runAll(_ c: Clock) { while !c.queued.isEmpty { c.queued.removeFirst()() } }

    @Test func aPageFlowsOnlyOnceACheckOfThatPageFoundItClean() {
        let (m, c) = mask()
        // First frame flows without freezing while background checkPage runs asynchronously.
        #expect(m.verdict(.screen(front: 42)) == .mask([]))
        runAll(c)
        #expect(c.checked == [2])
        // Clean: sent, with the app's other password fields masked.
        #expect(m.verdict(.screen(front: 42)) == .mask([CGRect(x: 1, y: 2, width: 30, height: 10)]))
        #expect(m.verdict(.screen(front: nil)) == .mask([]))
    }

    @Test func aCleanPageKeepsFlowingWhileItIsCheckedAgain() {
        let (m, c) = mask()
        _ = m.verdict(.screen(front: 42))
        runAll(c)
        c.t = 3.5
        _ = m.verdict(.screen(front: 42))
        runAll(c)
        #expect(c.checked == [2])  // fresh (< pageRefresh 4.0s): not checked again
        c.t = 4.1
        guard case .mask = m.verdict(.screen(front: 42)) else { Issue.record("held while re-checked"); return }
        #expect(c.checked == [2])
        runAll(c)
        #expect(c.checked == [2, 2])  // checked again in the background
        // Even past pageTTL (12.0s), without Secure Input or `.found` it never freezes the entire display.
        let (late, lc) = mask()
        _ = late.verdict(.screen(front: 42))
        runAll(lc)
        lc.t = 4.1
        _ = late.verdict(.screen(front: 42))
        lc.queued.removeAll()
        lc.t = 12.1
        guard case .mask = late.verdict(.screen(front: 42)) else { Issue.record("unexpected freeze on expired page check"); return }
    }

    @Test func transientProberTimeoutPreservesActiveWebPageAndInFlightCleanCheckUnlessSecureInput() {
        let (m, c) = mask()
        var currentFocus: SecureFieldMask.FocusedField = .webArea(page: 2)
        var simulatedDetail: SecureFieldMask.HoldDetail?
        var secureNow = false
        m.isSecureInput = { secureNow }
        m.focused = { _ in
            if let d = simulatedDetail {
                SecureFieldMask.recordProbedHoldDetail(d)
            }
            return currentFocus
        }

        // 1) Initial `.webArea(page: 2)` kicks off background `checkPage(2)` without freezing frame 1.
        #expect(m.verdict(.screen(front: 42)) == .mask([]))
        #expect(c.checked.isEmpty && !c.queued.isEmpty)

        // 2) Transient prober timeouts without Secure Input never freeze the screen AND preserve in-flight checkPage!
        for transient in [
            SecureFieldMask.HoldDetail.proberTimeout,
            .proberBusy,
            .proberCooldown,
            .proberAdmissionTimeout,
        ] {
            currentFocus = .unknown
            simulatedDetail = transient
            #expect(m.verdict(.screen(front: 42)) == .mask([]))
        }

        // In-flight `checkPage(2)` finishes `.clean` and stays cached.
        runAll(c)
        #expect(c.checked == [2])

        currentFocus = .webArea(page: 2)
        simulatedDetail = nil
        guard case .mask = m.verdict(.screen(front: 42)) else {
            Issue.record("in-flight clean check should keep flowing")
            return
        }

        // 3) `isSecureInput() == true` during `.unknown` MUST hold fail-closed and invalidate web cache!
        secureNow = true
        currentFocus = .unknown
        simulatedDetail = .proberTimeout
        #expect(m.verdict(.screen(front: 42)) == .hold(.focusedUnknown))
        #expect(m.lastHoldDetail == .secureInput)
        secureNow = false
        currentFocus = .webArea(page: 2)
        simulatedDetail = nil
        #expect(m.verdict(.screen(front: 42)) == .mask([]))
    }

    @Test func transientFailedBackgroundRefreshKeepsUnexpiredCleanUntilTTLWhileFoundAndCappedFailClosed() {
        let (m, c) = mask()
        #expect(m.verdict(.screen(front: 42)) == .mask([]))
        runAll(c)
        guard case .mask = m.verdict(.screen(front: 42)) else { Issue.record("expected clean"); return }

        // Background refresh returning `.failed` or `.capped` (too-large DOM) never freezes the screen,
        // while `.found` (confirmed password field on page) ALWAYS fails closed immediately!
        c.result = .failed
        c.t = 4.1
        guard case .mask = m.verdict(.screen(front: 42)) else { Issue.record("expected clean while refresh queued"); return }
        runAll(c)
        #expect(c.checked == [2, 2])
        c.t = 12.1
        guard case .mask = m.verdict(.screen(front: 42)) else { Issue.record("failed refresh must not freeze screen"); return }

        // `.found` ALWAYS overwrites an unexpired `.clean` entry immediately (fail-closed!).
        let (hm, hc) = mask()
        hc.result = .clean
        _ = hm.verdict(.screen(front: 42))
        runAll(hc)
        guard case .mask = hm.verdict(.screen(front: 42)) else { Issue.record("expected clean"); return }

        hc.result = .found
        hc.t = 4.2
        _ = hm.verdict(.screen(front: 42))
        runAll(hc)
        #expect(hm.verdict(.screen(front: 42)) == .hold(.webFieldUnknown))

        // `.capped` (large web DOM without confirmed password field) keeps flowing without freezing!
        let (cm, cc) = mask()
        cc.result = .capped
        _ = cm.verdict(.screen(front: 42))
        runAll(cc)
        guard case .mask = cm.verdict(.screen(front: 42)) else { Issue.record("capped DOM must not freeze screen"); return }
    }

    @Test func backgroundScanIsDeferredDuringActiveCheckPageAndProberBackoff() {
        let (m, c) = mask()
        var scanCount = 0
        m.scan = { _ in
            scanCount += 1
            return .init(rects: [CGRect(x: 1, y: 2, width: 30, height: 10)])
        }

        // Frame 1 on unseen browser PID 42 starts `checkPage(2)` ALONE without freezing frame 1.
        #expect(m.verdict(.screen(front: 42)) == .mask([]))
        #expect(c.queued.count == 1)  // only `checkPage(2)`, zero concurrent `scan(42)`!
        c.queued.removeFirst()()
        #expect(c.checked == [2] && scanCount == 0 && c.queued.count == 1)
        runAll(c)
        #expect(scanCount == 1)

        // At t = 4.1, `checkPage(2)` starts a background refresh; redundant `scan(42)` MUST NOT pile on concurrently!
        c.t = 4.1
        guard case .mask = m.verdict(.screen(front: 42)) else { Issue.record("expected clean"); return }
        #expect(c.queued.count == 1)
        runAll(c)
        #expect(scanCount == 1)

        // After a transient `prober_timeout` at t = 5.0 (without Secure Input), cached rects stay masked
        // and redundant `scan(42)` backs off for `proberScanBackoff` (2.0s).
        var focusedNow: SecureFieldMask.FocusedField = .unknown
        m.focused = { _ in
            if focusedNow == .unknown { SecureFieldMask.recordProbedHoldDetail(.proberTimeout) }
            return focusedNow
        }
        c.t = 5.0
        #expect(m.verdict(.screen(front: 42)) == .mask([CGRect(x: 1, y: 2, width: 30, height: 10)]))

        focusedNow = .webArea(page: 2)
        c.t = 6.0  // within 2.0s backoff -> scan skipped while cached rects remain masked
        guard case .mask(let rects) = m.verdict(.screen(front: 42)) else { Issue.record("expected clean"); return }
        #expect(rects == [CGRect(x: 1, y: 2, width: 30, height: 10)])
        #expect(c.queued.isEmpty)

        c.t = 7.1  // past 2.0s backoff -> background scan resumes cleanly
        guard case .mask = m.verdict(.screen(front: 42)) else { Issue.record("expected clean"); return }
        #expect(c.queued.count == 1)
        runAll(c)
        #expect(scanCount == 2)
    }

    @Test func cleanPageCacheInvalidatesImmediatelyOnSecureInputOrFocusLeave() {
        var currentFocus: SecureFieldMask.FocusedField = .webArea(page: 2)
        var secureNow = false
        let (m, c) = mask()
        m.focused = { _ in currentFocus }
        m.isSecureInput = { secureNow }

        // Establish a fresh clean cache for page 2.
        #expect(m.verdict(.screen(front: 42)) == .mask([]))
        runAll(c)
        guard case .mask = m.verdict(.screen(front: 42)) else { Issue.record("expected clean page"); return }

        // 1) Turning on Secure Input immediately invalidates cache and holds at 0 ms.
        secureNow = true
        #expect(m.verdict(.screen(front: 42)) == .hold(.webFieldUnknown))
        #expect(m.lastHoldDetail == .secureInput)
        secureNow = false
        // Cache was invalidated -> schedules fresh checkPage asynchronously without freezing.
        #expect(m.verdict(.screen(front: 42)) == .mask([CGRect(x: 1, y: 2, width: 30, height: 10)]))
        runAll(c)
        #expect(c.checked == [2, 2])

        // 2) Focus leaving the page (.none) immediately invalidates the page's clean cache.
        currentFocus = .none
        guard case .mask = m.verdict(.screen(front: 42)) else { Issue.record("expected plain focus to flow"); return }
        currentFocus = .webArea(page: 2)
        #expect(m.verdict(.screen(front: 42)) == .mask([CGRect(x: 1, y: 2, width: 30, height: 10)]))
        runAll(c)
        #expect(c.checked == [2, 2, 2])
    }

    @MainActor @Test func heldFramesLogsSanitizedDetailSubreason() {
        var cfg = SessionConfig()
        cfg.captureEnabled = false
        cfg.inputTap = false
        let session = ClientSession(config: cfg)
        defer { session.close() }
        let logDir = FileManager.default.temporaryDirectory.appendingPathComponent("hold-detail-\(UUID().uuidString)")
        defer { try? FileManager.default.removeItem(at: logDir) }
        let store = ClientLogStore(logURL: logDir.appendingPathComponent("client.log"), maxFileBytes: 64 * 1024, keepRotations: 2, mirrorToOSLog: false)
        session.logger = store
        session.heldFrames(.focusedUnknown, since: 1.0, detail: .proberTimeout)
        session.heldFrames(.webFieldUnknown, since: 2.0, detail: .secureInput)
        let joined = store.logsForReport().map(\.text).joined(separator: "\n")
        #expect(joined.contains("frames held reason=focusedUnknown detail=prober_timeout"))
        #expect(joined.contains("frames held reason=webFieldUnknown detail=secure_input"))
    }

    @Test func eachPageCheckOutcomeHolds() {
        // Confirmed password field on page (`.found`) holds fail-closed; `.failed` and `.capped`
        // do not freeze the entire display when Secure Event Input is inactive.
        let (mf, cf) = mask()
        cf.result = .found
        _ = mf.verdict(.screen(front: 42))
        runAll(cf)
        #expect(mf.verdict(.screen(front: 42)) == .hold(.webFieldUnknown))
        #expect(mf.verdict(.screen(front: nil)) == .hold(.webFieldUnknown))

        for nonFreezing in [SecureFieldMask.PageCheck.failed, .capped] {
            let (m, c) = mask()
            c.result = nonFreezing
            _ = m.verdict(.screen(front: 42))
            runAll(c)
            guard case .mask = m.verdict(.screen(front: 42)) else {
                Issue.record("\(nonFreezing) should not freeze the screen")
                return
            }
        }
    }

    /// N3 and S1: another page still triggers its own background check independently.
    @Test func eachPageIsCheckedOnItsOwn() {
        var page = 2
        let (m, c) = mask()
        m.focused = { _ in .webArea(page: page) }
        _ = m.verdict(.screen(front: 42))
        runAll(c)
        guard case .mask = m.verdict(.screen(front: 42)) else { Issue.record("held"); return }
        page = 9
        guard case .mask = m.verdict(.screen(front: 42)) else { Issue.record("held on page switch"); return }
        runAll(c)
        #expect(c.checked == [2, 9])
        guard case .mask = m.verdict(.screen(front: 42)) else { Issue.record("held"); return }
    }

    @Test func theHoldReasonsFitTheBrainsLimit() {
        for reason in [SecureFieldMask.Hold.webFieldUnknown, .webPageTooLarge] {
            #expect(reason.rawValue.count <= 200 && reason.rawValue.hasPrefix("frame held:"))
        }
    }

    // MARK: Checking one page (S1)

    @Test func theSearchFindsAPasswordFieldOrACleanPage() {
        let t = page()
        t.field(10, secure: false)
        t.field(11, secure: true)
        t.search[2] = .value([10, 11])
        #expect(SecureFieldMask.checkPage(2, t.ops) == .found)
        t.search[2] = .value([10])
        #expect(SecureFieldMask.checkPage(2, t.ops) == .clean)
        t.search[2] = .value([])
        #expect(SecureFieldMask.checkPage(2, t.ops) == .clean)
        #expect(!t.log.contains { $0.hasPrefix("children") })  // the search answered: no walk
    }

    @Test func aSearchThatFailsOrTimesOutNeverLetsFramesThrough() {
        let t = page()
        t.search[2] = .failed(.cannotComplete)
        #expect(SecureFieldMask.checkPage(2, t.ops) == .failed)
        #expect(!t.log.contains { $0.hasPrefix("children") })
        t.search[2] = .value([10])
        t.role[10] = .value("AXTextField")
        t.subrole[10] = .failed(.cannotComplete)
        #expect(SecureFieldMask.checkPage(2, t.ops) == .failed)
        t.search[2] = .value(Array(100..<(100 + SecureFieldMask.searchLimit)))
        #expect(SecureFieldMask.checkPage(2, t.ops) == .capped)
    }

    @Test func withoutTheSearchOnlyThatPageIsWalked() {
        let t = page()
        t.kids[2] = .value([3, 4])
        t.role[3] = .value("AXGroup")
        t.kids[3] = .value([10])
        t.field(10, secure: false)
        t.role[4] = .value("AXGroup")
        #expect(SecureFieldMask.checkPage(2, t.ops) == .clean)
        #expect(t.log.contains("search 2"))
        t.kids[4] = .value([11])
        t.field(11, secure: true)
        #expect(SecureFieldMask.checkPage(2, t.ops) == .found)
        t.kids[4] = .value([])
        t.kids[3] = .failed(.cannotComplete)  // a read that fails anywhere in the page
        #expect(SecureFieldMask.checkPage(2, t.ops) == .failed)
    }

    @Test func theWalkStopsAtItsOwnBudget() {
        let t = page()
        t.kids[2] = .value(Array(3..<50))
        for id in 3..<50 { t.role[id] = .value("AXGroup") }
        #expect(SecureFieldMask.checkPage(2, t.ops, maxNodes: 10) == .capped)
        t.tick = 0.1
        #expect(SecureFieldMask.checkPage(2, t.ops, deadline: 0.3) == .capped)
        t.tick = 0
        #expect(SecureFieldMask.checkPage(2, t.ops) == .clean)
    }

    // MARK: AXManualAccessibility capability probing

    @Test func theFlagIsSetOnlyWhenOffAndUnsupportedIsDistinguishedFromTransientFailure() {
        var sets = 0
        let succeed: (Int) -> AXError = { _ in sets += 1; return .success }
        #expect(SecureFieldMask.turnOn(1, read: { _ in .value(true) }, set: succeed) == .alreadyOn)  // not ours
        #expect(sets == 0)
        for current in [Read<Bool>.value(false), .absent, .failed(.cannotComplete)] {
            #expect(SecureFieldMask.turnOn(1, read: { _ in current }, set: succeed) == .flipped)
        }
        #expect(sets == 3)
        for err in [AXError.attributeUnsupported, .notImplemented, .actionUnsupported] {
            #expect(SecureFieldMask.turnOn(1, read: { _ in .absent }, set: { _ in err }) == .unsupported)
        }
        for err in [AXError.cannotComplete, .apiDisabled, .failure] {
            #expect(SecureFieldMask.turnOn(1, read: { _ in .value(false) }, set: { _ in err }) == .failed)
        }
    }

    /// A transient failure is asked again later; an unsupported native app is
    /// cached on routine scans and allows at most one forced re-probe; an
    /// enabled answer (turned on or already on) is final for that process.
    @Test func ledgerCachesUnsupportedAndRetriesTransientFailures() {
        var l = SecureFieldMask.ManualLedger()
        let id = ProcessIdentity(pid: 600, startSec: 1, startUsec: 0)
        #expect(l.due(id, now: 0))
        let failed = l.record(id, .failed, now: 0)
        #expect(!failed)
        #expect(!l.due(id, now: 1))  // not on every frame
        #expect(l.due(id, now: SecureFieldMask.ManualLedger.retryAfter))
        let flipped = l.record(id, .flipped, now: 2)
        #expect(flipped)  // the flipped list changed
        #expect(l.flipped == [id] && !l.due(id, now: 100) && !l.due(id, now: 100, force: true))

        let other = ProcessIdentity(pid: 601, startSec: 1, startUsec: 0)
        let alreadyOn = l.record(other, .alreadyOn, now: 3)
        #expect(!alreadyOn)
        #expect(!l.due(other, now: 100) && l.flipped == [id])  // not ours to set back

        // A native process that reports unsupported is not re-probed on routine scans,
        // allows one forced retry (e.g. lazy web view), and then stays cached permanently.
        let native = ProcessIdentity(pid: 602, startSec: 1, startUsec: 0)
        let nativeInitial = l.record(native, .unsupported, now: 4)
        #expect(!nativeInitial)
        #expect(!l.due(native, now: 100))
        #expect(l.due(native, now: 100, force: true))
        let nativeForced = l.record(native, .unsupported, now: 100, force: true)
        #expect(!nativeForced)
        #expect(!l.due(native, now: 200, force: true))
        #expect(l.flipped == [id])

        // A lazy embedded web engine that later accepts AXManualAccessibility on force retry is recorded.
        let lazyWeb = ProcessIdentity(pid: 603, startSec: 1, startUsec: 0)
        let lazyInitial = l.record(lazyWeb, .unsupported, now: 5)
        #expect(!lazyInitial)
        #expect(!l.due(lazyWeb, now: 10))
        #expect(l.due(lazyWeb, now: 10, force: true))
        let lazyForced = l.record(lazyWeb, .flipped, now: 10, force: true)
        #expect(lazyForced)
        #expect(l.flipped == [id, lazyWeb] && !l.due(lazyWeb, now: 20, force: true))

        // The same pid, another process instance: asked on its own.
        #expect(l.due(ProcessIdentity(pid: 600, startSec: 9, startUsec: 0), now: 100))
    }

    // MARK: Overlay text (S2)

    @Test func eachHoldSaysWhyAndOnlyAFocusedPasswordFieldIsNamedAsOne() {
        let all: [SecureFieldMask.Hold] = [.focusedUnknown, .noBounds, .noAccess, .webFieldUnknown, .webPageTooLarge,
                                           .webPageHidden]
        #expect(Set(all.map(\.overlayText)).count == all.count)
        for hold in all {
            #expect(hold.overlayText.contains("a password field") == (hold == .noBounds), "\(hold)")
        }
        #expect(SecureFieldMask.Hold.webFieldUnknown.overlayText.contains("Click into the page"))
    }

    // MARK: The flipped list survives a crash (S5)

    @Test func theFlippedListIsSetBackAtTheNextLaunch() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("ff-manual-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let file = dir.appendingPathComponent("manual-accessibility.json")
        let alive = ProcessIdentity(pid: 501, startSec: 10, startUsec: 1)
        let restarted = ProcessIdentity(pid: 502, startSec: 10, startUsec: 1)
        let gone = ProcessIdentity(pid: 503, startSec: 10, startUsec: 1)
        SecureFieldMask.saveFlipped([alive, restarted, gone], to: file)
        #expect(SecureFieldMask.loadFlipped(from: file) == [alive, restarted, gone])
        var setOff: [pid_t] = []
        SecureFieldMask.restoreAfterCrash(file: file, current: { pid in
            switch pid {
            case 501: return alive
            case 502: return ProcessIdentity(pid: 502, startSec: 99, startUsec: 0)  // another process on the pid
            default: return nil
            }
        }, setOff: { setOff.append($0) })
        #expect(setOff == [501])  // only the same process instance
        #expect(!FileManager.default.fileExists(atPath: file.path))  // forgotten once restored
        // At most the newest maxSavedRows rows are kept.
        let many = (0..<100).map { ProcessIdentity(pid: Int32(700 + $0), startSec: 1, startUsec: 0) }
        SecureFieldMask.saveFlipped(many, to: file)
        let kept = SecureFieldMask.loadFlipped(from: file)
        #expect(kept.count == SecureFieldMask.maxSavedRows && kept == Array(many.suffix(SecureFieldMask.maxSavedRows)))
        // An empty list leaves no file; a damaged file restores nothing.
        SecureFieldMask.saveFlipped([], to: file)
        #expect(!FileManager.default.fileExists(atPath: file.path))
        try Data("not json".utf8).write(to: file)
        #expect(SecureFieldMask.loadFlipped(from: file).isEmpty)
    }
}
