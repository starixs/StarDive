import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Unit tests for macOS Drive-mode `open` window restoration (unhide, unminimize,
/// raise, and foreground activation reinforcement) plus multi-display isolation.
@Suite struct OpenWindowRestoreTests {
    private func makeExecutor(_ mode: InputMode) -> Executor {
        let e = Executor(mode: mode, poster: RecordingPoster())
        e.resolveOpen = { name in
            switch name.lowercased() {
            case "calculator": return .app(path: "/System/Applications/Calculator.app")
            case "stardive": return .app(path: "/Applications/StarDive.app")
            case "downloads":
                let path = FileManager.default.temporaryDirectory.appendingPathComponent("Downloads", isDirectory: true)
                return .folder(path: path.path)
            default: return nil
            }
        }
        e.performOpen = { _, _ in nil }
        return e
    }

    @Test func driveOpenInvokesRestoreHookForRunningApp() {
        let e = makeExecutor(.drive)
        let calcPID = ProcessInfo.processInfo.processIdentifier + 101
        var restored: [pid_t] = []
        e.runningPID = { $0 == "/System/Applications/Calculator.app" ? calcPID : nil }
        e.restoreOpenedApp = { restored.append($0) }

        let result = e.execute(.open(target: "Calculator"), mapping: nil)
        #expect(result.ok)
        #expect(result.via == "workspace")
        #expect(restored == [calcPID])
    }

    @Test func backgroundOpenNeverInvokesRestoreHook() {
        let e = makeExecutor(.background)
        let calcPID = ProcessInfo.processInfo.processIdentifier + 102
        var restored: [pid_t] = []
        e.runningPID = { $0 == "/System/Applications/Calculator.app" ? calcPID : nil }
        e.restoreOpenedApp = { restored.append($0) }

        let result = e.execute(.open(target: "Calculator"), mapping: nil)
        #expect(result.ok)
        #expect(restored.isEmpty)
    }

    @Test func driveOpenSkipsRestoreForOwnPIDNonAppFailedOpenOrCancelled() {
        let own = ProcessInfo.processInfo.processIdentifier
        let calcPID = own + 103

        // Own process PID must never be restored/activated.
        let ownExec = makeExecutor(.drive)
        var ownRestored: [pid_t] = []
        ownExec.runningPID = { _ in own }
        ownExec.restoreOpenedApp = { ownRestored.append($0) }
        #expect(ownExec.execute(.open(target: "StarDive"), mapping: nil).ok)
        #expect(ownRestored.isEmpty)

        // Links and folders must not invoke app restore.
        let nonAppExec = makeExecutor(.drive)
        var nonAppRestored: [pid_t] = []
        nonAppExec.runningPID = { _ in calcPID }
        nonAppExec.restoreOpenedApp = { nonAppRestored.append($0) }
        #expect(nonAppExec.execute(.open(target: "https://example.com"), mapping: nil).ok)
        #expect(nonAppExec.execute(.open(target: "Downloads"), mapping: nil).ok)
        #expect(nonAppRestored.isEmpty)

        // Failed performOpen must not invoke restore.
        let failExec = makeExecutor(.drive)
        var failRestored: [pid_t] = []
        failExec.performOpen = { _, _ in "open_failed" }
        failExec.runningPID = { _ in calcPID }
        failExec.restoreOpenedApp = { failRestored.append($0) }
        #expect(!failExec.execute(.open(target: "Calculator"), mapping: nil).ok)
        #expect(failRestored.isEmpty)

        // Mid-open cancellation skips post-open window mutations while preserving open ok receipt.
        let cancelExec = makeExecutor(.drive)
        var cancelRestored: [pid_t] = []
        cancelExec.runningPID = { _ in calcPID }
        cancelExec.restoreOpenedApp = { cancelRestored.append($0) }
        cancelExec.performOpen = { _, _ in
            cancelExec.cancel()
            return nil
        }
        #expect(cancelExec.execute(.open(target: "Calculator"), mapping: nil).ok)
        #expect(cancelRestored.isEmpty)

        // Pre-dispatch veto becoming active during performOpen also skips post-open restore.
        let vetoExec = makeExecutor(.drive)
        var vetoRestored: [pid_t] = []
        var shouldVeto = false
        vetoExec.runningPID = { _ in calcPID }
        vetoExec.restoreOpenedApp = { vetoRestored.append($0) }
        vetoExec.performOpen = { _, _ in
            shouldVeto = true
            return nil
        }
        let vetoOutcome = vetoExec.execute(.open(target: "Calculator"), mapping: nil, preDispatchCheck: {
            shouldVeto ? "stale_context" : nil
        })
        #expect(vetoOutcome.ok)
        #expect(vetoRestored.isEmpty)
    }

    @Test func restoreUnminimizesDockWindowEvenWhenAppAlreadyActive() {
        var events: [String] = []
        let win = Executor.RestorableWindow(
            minimized: true,
            standard: true,
            frame: CGRect(x: 256, y: 381, width: 230, height: 408),
            unminimize: { events.append("unminimize"); return true },
            raise: { events.append("raise") }
        )

        Executor.restoreRunningAppWindow(
            isHidden: false,
            isActive: true,
            onScreenWindows: [],
            sharedArea: nil,
            axWindows: { [win] },
            unhide: { events.append("unhide") },
            activate: { events.append("activate") }
        )

        #expect(events == ["unminimize", "raise", "activate"])
    }

    @Test func restorePrefersStandardMinimizedAndUnminimizesOnlyOne() {
        var events: [String] = []
        let auxMin = Executor.RestorableWindow(
            minimized: true,
            standard: false,
            frame: CGRect(x: 50, y: 50, width: 200, height: 100),
            unminimize: { events.append("unmin:aux"); return true },
            raise: { events.append("raise:aux") }
        )
        let std1 = Executor.RestorableWindow(
            minimized: true,
            standard: true,
            frame: CGRect(x: 100, y: 100, width: 300, height: 400),
            unminimize: { events.append("unmin:std1"); return true },
            raise: { events.append("raise:std1") }
        )
        let std2 = Executor.RestorableWindow(
            minimized: true,
            standard: true,
            frame: CGRect(x: 200, y: 200, width: 300, height: 400),
            unminimize: { events.append("unmin:std2"); return true },
            raise: { events.append("raise:std2") }
        )

        Executor.restoreRunningAppWindow(
            isHidden: false,
            isActive: false,
            onScreenWindows: [],
            sharedArea: nil,
            axWindows: { [auxMin, std1, std2] },
            unhide: { events.append("unhide") },
            activate: { events.append("activate") }
        )

        #expect(events == ["unmin:std1", "raise:std1", "activate"])
    }

    @Test func restoreFallsBackToNextMinimizedWhenFirstFails() {
        var events: [String] = []
        let first = Executor.RestorableWindow(
            minimized: true,
            standard: true,
            frame: CGRect(x: 100, y: 100, width: 300, height: 400),
            unminimize: { events.append("unmin:1"); return false },
            raise: { events.append("raise:1") }
        )
        let second = Executor.RestorableWindow(
            minimized: true,
            standard: true,
            frame: CGRect(x: 120, y: 120, width: 300, height: 400),
            unminimize: { events.append("unmin:2"); return true },
            raise: { events.append("raise:2") }
        )

        Executor.restoreRunningAppWindow(
            isHidden: false,
            isActive: false,
            onScreenWindows: [],
            sharedArea: nil,
            axWindows: { [first, second] },
            unhide: { events.append("unhide") },
            activate: { events.append("activate") }
        )

        #expect(events == ["unmin:1", "unmin:2", "raise:2", "activate"])
    }

    @Test func restoreRaisesOtherSpaceWindowWithoutUnminimizingSeparateMinimizedWindow() {
        var events: [String] = []
        let minWin = Executor.RestorableWindow(
            minimized: true,
            standard: true,
            frame: CGRect(x: 100, y: 100, width: 300, height: 400),
            unminimize: { events.append("unmin"); return true },
            raise: { events.append("raise:min") }
        )
        let otherSpaceWin = Executor.RestorableWindow(
            minimized: false,
            standard: true,
            frame: CGRect(x: 200, y: 200, width: 300, height: 400),
            unminimize: { events.append("unmin:other"); return true },
            raise: { events.append("raise:other") }
        )

        Executor.restoreRunningAppWindow(
            isHidden: false,
            isActive: false,
            onScreenWindows: [],
            sharedArea: nil,
            axWindows: { [minWin, otherSpaceWin] },
            unhide: { events.append("unhide") },
            activate: { events.append("activate") }
        )

        #expect(events == ["raise:other", "activate"])
    }

    @Test func restoreUnhidesHiddenAppAndHandlesBothNonMinimizedAndMinimizedWindows() {
        // Hidden app with normal window
        var events1: [String] = []
        Executor.restoreRunningAppWindow(
            isHidden: true,
            isActive: false,
            onScreenWindows: [],
            sharedArea: nil,
            axWindows: {
                [Executor.RestorableWindow(
                    minimized: false,
                    standard: true,
                    frame: CGRect(x: 100, y: 100, width: 300, height: 400),
                    unminimize: { events1.append("unmin"); return true },
                    raise: { events1.append("raise") }
                )]
            },
            unhide: { events1.append("unhide") },
            activate: { events1.append("activate") }
        )
        #expect(events1 == ["unhide", "raise", "activate"])

        // Hidden app whose only window is also minimized
        var events2: [String] = []
        Executor.restoreRunningAppWindow(
            isHidden: true,
            isActive: false,
            onScreenWindows: [],
            sharedArea: nil,
            axWindows: {
                [Executor.RestorableWindow(
                    minimized: true,
                    standard: true,
                    frame: CGRect(x: 100, y: 100, width: 300, height: 400),
                    unminimize: { events2.append("unmin"); return true },
                    raise: { events2.append("raise") }
                )]
            },
            unhide: { events2.append("unhide") },
            activate: { events2.append("activate") }
        )
        #expect(events2 == ["unhide", "unmin", "raise", "activate"])

        // Hidden app with empty AX list on single display still unhides and activates
        var events3: [String] = []
        Executor.restoreRunningAppWindow(
            isHidden: true,
            isActive: false,
            onScreenWindows: [],
            sharedArea: nil,
            axWindows: { [] },
            unhide: { events3.append("unhide") },
            activate: { events3.append("activate") }
        )
        #expect(events3 == ["unhide", "activate"])
    }

    @Test func restoreIsNoopWhenAlreadyVisibleOnSharedAndActive() {
        var events: [String] = []
        var queriedAX = false
        Executor.restoreRunningAppWindow(
            isHidden: false,
            isActive: true,
            onScreenWindows: [CGRect(x: 100, y: 100, width: 230, height: 408)],
            sharedArea: nil,
            axWindows: { queriedAX = true; return [] },
            unhide: { events.append("unhide") },
            activate: { events.append("activate") }
        )

        #expect(!queriedAX)
        #expect(events.isEmpty)
    }

    @Test func restoreActivatesAndRaisesWithoutUnminimizingWhenVisibleButInactive() {
        var events: [String] = []
        let minWin = Executor.RestorableWindow(
            minimized: true,
            standard: true,
            frame: CGRect(x: 100, y: 100, width: 230, height: 408),
            unminimize: { events.append("unmin"); return true },
            raise: { events.append("raise:min") }
        )
        let visibleWin = Executor.RestorableWindow(
            minimized: false,
            standard: true,
            frame: CGRect(x: 200, y: 200, width: 230, height: 408),
            unminimize: { events.append("unmin:vis"); return true },
            raise: { events.append("raise:vis") }
        )

        Executor.restoreRunningAppWindow(
            isHidden: false,
            isActive: false,
            onScreenWindows: [CGRect(x: 200, y: 200, width: 230, height: 408)],
            sharedArea: nil,
            axWindows: { [minWin, visibleWin] },
            unhide: { events.append("unhide") },
            activate: { events.append("activate") }
        )

        #expect(events == ["raise:vis", "activate"])
    }

    @Test func restoreReinforcesActivationOnSingleDisplayWhenAXEmptyAndInactive() {
        var events: [String] = []
        Executor.restoreRunningAppWindow(
            isHidden: false,
            isActive: false,
            onScreenWindows: [],
            sharedArea: nil,
            axWindows: { [] },
            unhide: { events.append("unhide") },
            activate: { events.append("activate") }
        )

        #expect(events == ["activate"])
    }

    @Test func restoreEnforcesMultiDisplayIsolation() {
        let sharedArea = CGRect(x: 0, y: 0, width: 1440, height: 900)
        let unsharedRect = CGRect(x: 1600, y: 100, width: 400, height: 400)
        let sharedRect = CGRect(x: 200, y: 200, width: 230, height: 408)

        // 1. Visible only on unshared display -> no-op
        var e1: [String] = []
        Executor.restoreRunningAppWindow(
            isHidden: false,
            isActive: false,
            onScreenWindows: [unsharedRect],
            sharedArea: sharedArea,
            axWindows: {
                [Executor.RestorableWindow(
                    minimized: false, standard: true, frame: unsharedRect,
                    unminimize: { e1.append("unmin"); return true },
                    raise: { e1.append("raise") }
                )]
            },
            unhide: { e1.append("unhide") },
            activate: { e1.append("activate") }
        )
        #expect(e1.isEmpty)

        // 2. Minimized only on unshared display -> no-op
        var e2: [String] = []
        Executor.restoreRunningAppWindow(
            isHidden: false,
            isActive: false,
            onScreenWindows: [],
            sharedArea: sharedArea,
            axWindows: {
                [Executor.RestorableWindow(
                    minimized: true, standard: true, frame: unsharedRect,
                    unminimize: { e2.append("unmin"); return true },
                    raise: { e2.append("raise") }
                )]
            },
            unhide: { e2.append("unhide") },
            activate: { e2.append("activate") }
        )
        #expect(e2.isEmpty)

        // 3. Minimized with unknown/nil frame on multi-display -> fail closed (no-op)
        var e3: [String] = []
        Executor.restoreRunningAppWindow(
            isHidden: false,
            isActive: false,
            onScreenWindows: [],
            sharedArea: sharedArea,
            axWindows: {
                [Executor.RestorableWindow(
                    minimized: true, standard: true, frame: nil,
                    unminimize: { e3.append("unmin"); return true },
                    raise: { e3.append("raise") }
                )]
            },
            unhide: { e3.append("unhide") },
            activate: { e3.append("activate") }
        )
        #expect(e3.isEmpty)

        // 4. Hidden app whose known windows are only on unshared display -> no-op
        var e4: [String] = []
        Executor.restoreRunningAppWindow(
            isHidden: true,
            isActive: false,
            onScreenWindows: [],
            sharedArea: sharedArea,
            axWindows: {
                [Executor.RestorableWindow(
                    minimized: false, standard: true, frame: unsharedRect,
                    unminimize: { e4.append("unmin"); return true },
                    raise: { e4.append("raise") }
                )]
            },
            unhide: { e4.append("unhide") },
            activate: { e4.append("activate") }
        )
        #expect(e4.isEmpty)

        // 5. Visible on unshared + minimized on shared -> restores ONLY the shared-display window
        var e5: [String] = []
        Executor.restoreRunningAppWindow(
            isHidden: false,
            isActive: false,
            onScreenWindows: [unsharedRect],
            sharedArea: sharedArea,
            axWindows: {
                [
                    Executor.RestorableWindow(
                        minimized: false, standard: true, frame: unsharedRect,
                        unminimize: { e5.append("unmin:unshared"); return true },
                        raise: { e5.append("raise:unshared") }
                    ),
                    Executor.RestorableWindow(
                        minimized: true, standard: true, frame: sharedRect,
                        unminimize: { e5.append("unmin:shared"); return true },
                        raise: { e5.append("raise:shared") }
                    ),
                ]
            },
            unhide: { e5.append("unhide") },
            activate: { e5.append("activate") }
        )
        #expect(e5 == ["unmin:shared", "raise:shared", "activate"])

        // 6. Hidden app with window on shared display -> unhides, raises shared window, activates
        var e6: [String] = []
        Executor.restoreRunningAppWindow(
            isHidden: true,
            isActive: false,
            onScreenWindows: [],
            sharedArea: sharedArea,
            axWindows: {
                [Executor.RestorableWindow(
                    minimized: false, standard: true, frame: sharedRect,
                    unminimize: { e6.append("unmin:shared"); return true },
                    raise: { e6.append("raise:shared") }
                )]
            },
            unhide: { e6.append("unhide") },
            activate: { e6.append("activate") }
        )
        #expect(e6 == ["unhide", "raise:shared", "activate"])
    }

    @Test func sharedAreaPolicyRespectsSingleAndMultiDisplayAndMissingSharedDisplay() {
        let d1 = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1440, heightPt: 900, scale: 2)
        let d2 = DisplayGeometry(id: 2, x: 1440, y: 0, widthPt: 1920, heightPt: 1080, scale: 1)

        // Missing required shared display -> denied
        let r1 = Executor.sharedAreaForRestore(
            sharedDisplay: nil, requireSharedDisplay: true, allDisplays: [d1], isSharedDisplayActive: true
        )
        #expect(!r1.allowed)

        // Disconnected/stale shared display -> denied
        let r2 = Executor.sharedAreaForRestore(
            sharedDisplay: d1, requireSharedDisplay: true, allDisplays: [d2], isSharedDisplayActive: false
        )
        #expect(!r2.allowed)

        // Single display -> allowed with nil sharedArea (no rect restriction)
        let r3 = Executor.sharedAreaForRestore(
            sharedDisplay: d1, requireSharedDisplay: true, allDisplays: [d1], isSharedDisplayActive: true
        )
        #expect(r3.allowed && r3.sharedArea == nil)

        // Multi display -> allowed with exact shared display rect
        let r4 = Executor.sharedAreaForRestore(
            sharedDisplay: d1, requireSharedDisplay: true, allDisplays: [d1, d2], isSharedDisplayActive: true
        )
        #expect(r4.allowed && r4.sharedArea == CGRect(x: 0, y: 0, width: 1440, height: 900))

        // Empty allDisplays with explicit sharedDisplay preserves rect isolation (never drops to nil)
        let r5 = Executor.sharedAreaForRestore(
            sharedDisplay: d1, requireSharedDisplay: true, allDisplays: [], isSharedDisplayActive: true
        )
        #expect(r5.allowed && r5.sharedArea == CGRect(x: 0, y: 0, width: 1440, height: 900))

        // Single display in allDisplays that does not match sharedDisplay -> fail closed
        let r6 = Executor.sharedAreaForRestore(
            sharedDisplay: d1, requireSharedDisplay: true, allDisplays: [d2], isSharedDisplayActive: true
        )
        #expect(!r6.allowed)
    }

    @Test func canonicalAppPathMatchesSymlinkAndDirectoryURLTrailingSlash() throws {
        let dir = FileManager.default.temporaryDirectory
            .appendingPathComponent("stardive-open-restore-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }

        let realBundle = dir.appendingPathComponent("Real.app", isDirectory: true)
        try FileManager.default.createDirectory(at: realBundle, withIntermediateDirectories: true)
        let symlink = dir.appendingPathComponent("Alias.app", isDirectory: false)
        try FileManager.default.createSymbolicLink(at: symlink, withDestinationURL: realBundle)

        // Non-directory URL from path vs directory URL (like NSRunningApplication.bundleURL)
        let fromSymlinkPath = Executor.canonicalAppPath(symlink.path)
        let fromRealDirURL = Executor.canonicalAppPath(URL(fileURLWithPath: realBundle.path, isDirectory: true))
        let fromRealNonDirURL = Executor.canonicalAppPath(URL(fileURLWithPath: realBundle.path, isDirectory: false))
        #expect(fromSymlinkPath == fromRealDirURL)
        #expect(fromRealDirURL == fromRealNonDirURL)
        #expect(!fromRealDirURL.hasSuffix("/"))
    }

    @Test func multiDisplayFailedUnminimizeNeverUnhidesOrActivatesUnsharedWindow() {
        let sharedArea = CGRect(x: 0, y: 0, width: 1440, height: 900)
        let unsharedRect = CGRect(x: 1600, y: 100, width: 400, height: 400)
        let sharedRect = CGRect(x: 200, y: 200, width: 230, height: 408)

        // Visible on unshared + minimized on shared whose unminimize fails -> must NOT activate
        var e1: [String] = []
        Executor.restoreRunningAppWindow(
            isHidden: false,
            isActive: false,
            onScreenWindows: [unsharedRect],
            sharedArea: sharedArea,
            axWindows: {
                [
                    Executor.RestorableWindow(
                        minimized: false, standard: true, frame: unsharedRect,
                        unminimize: { e1.append("unmin:unshared"); return true },
                        raise: { e1.append("raise:unshared") }
                    ),
                    Executor.RestorableWindow(
                        minimized: true, standard: true, frame: sharedRect,
                        unminimize: { e1.append("unmin:shared"); return false },
                        raise: { e1.append("raise:shared") }
                    ),
                ]
            },
            unhide: { e1.append("unhide") },
            activate: { e1.append("activate") }
        )
        #expect(e1 == ["unmin:shared"])

        // Hidden app on multi-display with only minimized shared window whose unminimize fails ->
        // must NOT unhide or activate (would expose/focus unshared windows)
        var e2: [String] = []
        Executor.restoreRunningAppWindow(
            isHidden: true,
            isActive: false,
            onScreenWindows: [],
            sharedArea: sharedArea,
            axWindows: {
                [Executor.RestorableWindow(
                    minimized: true, standard: true, frame: sharedRect,
                    unminimize: { e2.append("unmin:shared"); return false },
                    raise: { e2.append("raise:shared") }
                )]
            },
            unhide: { e2.append("unhide") },
            activate: { e2.append("activate") }
        )
        #expect(e2 == ["unmin:shared"])

        // Hidden app on multi-display with minimized shared window whose unminimize succeeds ->
        // unminimizes first, then unhides, raises, activates
        var e3: [String] = []
        Executor.restoreRunningAppWindow(
            isHidden: true,
            isActive: false,
            onScreenWindows: [],
            sharedArea: sharedArea,
            axWindows: {
                [Executor.RestorableWindow(
                    minimized: true, standard: true, frame: sharedRect,
                    unminimize: { e3.append("unmin:shared"); return true },
                    raise: { e3.append("raise:shared") }
                )]
            },
            unhide: { e3.append("unhide") },
            activate: { e3.append("activate") }
        )
        #expect(e3 == ["unmin:shared", "unhide", "raise:shared", "activate"])
    }

    @Test func classifyRestorableWindowRejectsEmptyOrNonWindowRolesAndDistinguishesStandard() {
        let validRect = CGRect(x: 100, y: 100, width: 300, height: 400)
        // Failed / empty AX attribute read must NOT be treated as a window
        #expect(Executor.classifyRestorableWindow(role: "", subrole: "", minimized: false, frame: nil) == nil)
        #expect(Executor.classifyRestorableWindow(role: "AXButton", subrole: "", minimized: false, frame: validRect) == nil)

        // AXWindow with empty subrole is accepted as fallback, NOT promoted to standard
        let untyped = Executor.classifyRestorableWindow(role: "AXWindow", subrole: "", minimized: false, frame: validRect)
        #expect(untyped != nil && untyped?.standard == false && untyped?.minimized == false && untyped?.frame == validRect)

        // AXStandardWindow is marked standard; invalid bounds become nil
        let std = Executor.classifyRestorableWindow(
            role: "AXWindow", subrole: "AXStandardWindow", minimized: true, frame: .zero
        )
        #expect(std != nil && std?.standard == true && std?.minimized == true && std?.frame == nil)
    }

    @Test func restoreIgnoresInvalidOnScreenRectsAndAbortsWhenCanProceedTurnsFalse() {
        // Invalid on-screen rects (.zero, .null, NaN) must not falsely count as visible windows
        var events: [String] = []
        Executor.restoreRunningAppWindow(
            isHidden: false,
            isActive: true,
            onScreenWindows: [.zero, .null, CGRect(x: CGFloat.nan, y: 0, width: 100, height: 100)],
            sharedArea: nil,
            axWindows: {
                [Executor.RestorableWindow(
                    minimized: true, standard: true, frame: CGRect(x: 100, y: 100, width: 200, height: 300),
                    unminimize: { events.append("unmin"); return true },
                    raise: { events.append("raise") }
                )]
            },
            unhide: { events.append("unhide") },
            activate: { events.append("activate") }
        )
        #expect(events == ["unmin", "raise", "activate"])

        // Mid-restore cancellation (canProceed becomes false after axWindows read) stops all mutations
        var allow = true
        var cancelEvents: [String] = []
        Executor.restoreRunningAppWindow(
            isHidden: false,
            isActive: false,
            onScreenWindows: [],
            sharedArea: nil,
            canProceed: { allow },
            axWindows: {
                allow = false
                return [Executor.RestorableWindow(
                    minimized: true, standard: true, frame: CGRect(x: 100, y: 100, width: 200, height: 300),
                    unminimize: { cancelEvents.append("unmin"); return true },
                    raise: { cancelEvents.append("raise") }
                )]
            },
            unhide: { cancelEvents.append("unhide") },
            activate: { cancelEvents.append("activate") }
        )
        #expect(cancelEvents.isEmpty)
    }

    @Test func driveOpenSkipsInvalidPIDAndIsolatesCustomPerformOpenOnLivePoster() {
        // pid <= 0 must never invoke restore hook
        for invalidPID: pid_t in [0, -1] {
            let e = makeExecutor(.drive)
            var called = false
            e.runningPID = { _ in invalidPID }
            e.restoreOpenedApp = { _ in called = true }
            #expect(e.execute(.open(target: "Calculator"), mapping: nil).ok)
            #expect(!called)
        }

        // Overriding performOpen on a default CGEventPoster executor must never invoke live OS restore
        let livePosterExec = Executor(mode: .drive)
        livePosterExec.resolveOpen = { _ in .app(path: "/System/Applications/Calculator.app") }
        livePosterExec.performOpen = { _, _ in nil }
        var probedDisplays = false
        livePosterExec.activeDisplays = {
            probedDisplays = true
            return []
        }
        livePosterExec.runningPID = { _ in ProcessInfo.processInfo.processIdentifier + 200 }
        #expect(livePosterExec.execute(.open(target: "Calculator"), mapping: nil).ok)
        #expect(!probedDisplays)
    }

    @Test func multiDisplayPreOpenRefusesUnsharedRunningAppBeforePerformOpen() {
        let d1 = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1440, heightPt: 900, scale: 2)
        let d2 = DisplayGeometry(id: 2, x: 1440, y: 0, widthPt: 1440, heightPt: 900, scale: 2)
        let calcPID = ProcessInfo.processInfo.processIdentifier + 301

        let e = makeExecutor(.drive)
        e.sharedDisplay = d1
        e.requireSharedDisplay = true
        e.activeDisplays = { [d1, d2] }
        e.runningPID = { $0 == "/System/Applications/Calculator.app" ? calcPID : nil }
        e.windowBoundsForPID = { _ in [CGRect(x: 1600, y: 120, width: 300, height: 400)] }
        var performCalled = false
        e.performOpen = { _, _ in
            performCalled = true
            return nil
        }

        let out = e.execute(.open(target: "Calculator"), mapping: nil)
        #expect(!out.ok)
        #expect(out.error == "off_target_window")
        #expect(out.via == "none")
        #expect(!performCalled, "must fail closed before performOpen activates an unshared-display app")

        // When a window exists on the shared display, open proceeds normally.
        e.windowBoundsForPID = { _ in
            [CGRect(x: 1600, y: 120, width: 300, height: 400), CGRect(x: 120, y: 120, width: 300, height: 400)]
        }
        let okOut = e.execute(.open(target: "Calculator"), mapping: nil)
        #expect(okOut.ok)
        #expect(performCalled)
    }

    @Test func securityPromptActiveSkipsDrivePostOpenWindowRestore() {
        let e = makeExecutor(.drive)
        let calcPID = ProcessInfo.processInfo.processIdentifier + 302
        var restored = false
        e.runningPID = { _ in calcPID }
        e.isSecurityPromptActive = { true }
        e.restoreOpenedApp = { _ in restored = true }

        let out = e.execute(.open(target: "Calculator"), mapping: nil)
        #expect(out.ok)
        #expect(!restored, "must yield to active SecurityAgent / Secure Event Input")
    }

    @Test func sameAppPathMatchesCaseInsensitively() {
        #expect(Executor.sameAppPath("/System/Applications/Calculator.app", "/system/applications/calculator.app"))
        #expect(!Executor.sameAppPath("/System/Applications/Calculator.app", "/System/Applications/Notes.app"))
    }
}
