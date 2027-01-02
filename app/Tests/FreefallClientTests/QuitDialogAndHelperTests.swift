import Foundation
import Testing
import ApplicationServices
import FreefallCore
@testable import FreefallClient

struct QuitDialogAndHelperTests {
    private static let testTarget = ProcessIdentity(pid: 42, startSec: 100, startUsec: 0)

    private final class StepClock {
        private let lock = NSLock()
        private var nanos: UInt64 = 1_000_000_000

        var clock: SessionClock { SessionClock(uptimeNanos: { self.lock.withLock { self.nanos } }) }

        func now() -> Double {
            lock.withLock { Double(nanos) / 1_000_000_000.0 }
        }

        func advance(_ delta: Double) {
            lock.withLock { nanos += UInt64((delta * 1_000_000_000.0).rounded()) }
        }
    }

    private final class RecordingPoster: EventPoster {
        var log = [(OSEvent, PostTarget)]()
        func post(_ e: OSEvent, to target: PostTarget) throws {
            log.append((e, target))
        }
    }

    private static func standardWindow(_ pid: pid_t) -> Executor.QuitWindow {
        .standard(.init(pid: pid, element: AXUIElementCreateApplication(pid)))
    }

    @Test func quitDialogAfterFirstTapReturnsOkDialogShownImmediately() throws {
        let clock = StepClock()
        let poster = RecordingPoster()
        let ex = Executor(mode: .drive, poster: poster, clock: clock.clock)
        ex.frontmostPID = { 42 }
        ex.targetAlive = { $0 == Self.testTarget }
        ex.quitSettleTimeout = 4.0
        ex.hasExited = { _ in
            clock.advance(0.12)
            return false
        }
        ex.quitWindow = { pid in
            poster.log.count >= 3 ? .blocked : Self.standardWindow(pid)
        }

        let cmd = try #require(CommandParser.parse("press cmd+q")?.command)
        let out = ex.execute(cmd, mapping: nil, frameRecipient: Self.testTarget)

        #expect(out.ok)
        #expect(out.error == nil)
        #expect(out.via == "pid-events")
        #expect(out.observed["quit"] == "dialog_shown")
        #expect(out.observed["posted"] == nil)
        #expect(poster.log.compactMap { $0.0.key } == ["cmd", "q", "q", "cmd"])
        #expect(ex.held.isEmpty)
        #expect(clock.now() < 2.0, "must return immediately once dialog is confirmed instead of waiting 4s")
    }

    @Test func quitDialogAppearingDuringSettleAfterSecondTapReturnsOkDialogShown() throws {
        let clock = StepClock()
        let poster = RecordingPoster()
        let ex = Executor(mode: .drive, poster: poster, clock: clock.clock)
        ex.frontmostPID = { 42 }
        ex.targetAlive = { $0 == Self.testTarget }
        ex.quitSettleTimeout = 4.0
        var settleTicks = 0
        ex.hasExited = { _ in
            if poster.log.count >= 6 {
                settleTicks += 1
                clock.advance(0.10)
            } else {
                clock.advance(0.12)
            }
            return false
        }
        ex.quitWindow = { pid in
            settleTicks >= 2 ? .blocked : Self.standardWindow(pid)
        }

        let cmd = try #require(CommandParser.parse("press cmd+q")?.command)
        let out = ex.execute(cmd, mapping: nil, frameRecipient: Self.testTarget)

        #expect(out.ok)
        #expect(out.error == nil)
        #expect(out.via == "pid-events")
        #expect(out.observed["quit"] == "dialog_shown")
        #expect(out.observed["posted"] == nil)
        #expect(poster.log.filter { $0.0.key == "q" && $0.0.kind == .keyDown }.count == 2)
        #expect(clock.now() < 2.0, "must stop settling once confirmation modal appears")
    }

    @Test func quitAsyncTransientHudDismissedAfterCmdReleaseDoesNotReportDialogShown() throws {
        let clock = StepClock()
        let poster = RecordingPoster()
        let ex = Executor(mode: .drive, poster: poster, clock: clock.clock)
        ex.frontmostPID = { 42 }
        ex.targetAlive = { $0 == Self.testTarget }
        ex.quitSettleTimeout = 0.6
        ex.quitModalDebounce = 0.16
        var releaseAt: Double?
        ex.hasExited = { _ in
            if poster.log.count >= 4 {
                if releaseAt == nil { releaseAt = clock.now() }
                clock.advance(0.05)
            } else {
                clock.advance(0.12)
            }
            return false
        }
        // Transient HUD remains visible for 80 ms AFTER Cmd keyUp (async AppKit/Electron dismissal).
        ex.quitWindow = { pid in
            if poster.log.count == 3 { return .blocked }
            if let t0 = releaseAt, clock.now() - t0 < 0.08 { return .blocked }
            return Self.standardWindow(pid)
        }

        let cmd = try #require(CommandParser.parse("press cmd+q")?.command)
        let out = ex.execute(cmd, mapping: nil, frameRecipient: Self.testTarget)

        #expect(!out.ok)
        #expect(out.error == "effect_unknown")
        #expect(out.observed["quit"] == "unverified")
    }

    @Test func preExistingDialogBeforeQuitDoesNotFalsePositiveDialogShown() throws {
        let clock = StepClock()
        let poster = RecordingPoster()
        let ex = Executor(mode: .drive, poster: poster, clock: clock.clock)
        ex.frontmostPID = { 42 }
        ex.targetAlive = { $0 == Self.testTarget }
        ex.quitSettleTimeout = 0.0
        ex.hasExited = { _ in false }
        // Dialog was ALREADY open before Cmd+Q was pressed (secondTap == "initial_dialog").
        ex.quitWindow = { _ in .blocked }

        let cmd = try #require(CommandParser.parse("press cmd+q")?.command)
        let out = ex.execute(cmd, mapping: nil, frameRecipient: Self.testTarget)

        #expect(!out.ok)
        #expect(out.error == "effect_unknown")
        #expect(out.observed["quit"] == "unverified")
    }

    @Test func quitDialogThatExitsBeforeReceiptReportsExited() throws {
        let clock = StepClock()
        let poster = RecordingPoster()
        let ex = Executor(mode: .drive, poster: poster, clock: clock.clock)
        ex.frontmostPID = { 42 }
        ex.targetAlive = { $0 == Self.testTarget }
        ex.quitSettleTimeout = 1.0
        ex.hasExited = { _ in
            // Not exited during postQuitGesture (3 events), exited by the time quitReceipt runs (4 events).
            poster.log.count >= 4
        }
        ex.quitWindow = { pid in
            poster.log.count >= 3 ? .blocked : Self.standardWindow(pid)
        }

        let cmd = try #require(CommandParser.parse("press cmd+q")?.command)
        let out = ex.execute(cmd, mapping: nil, frameRecipient: Self.testTarget)

        #expect(out.ok)
        #expect(out.observed["quit"] == "exited")
    }

    @Test func quitDialogFocusShiftDuringAsyncExitWaitsAndReportsExited() throws {
        let clock = StepClock()
        let poster = RecordingPoster()
        let ex = Executor(mode: .drive, poster: poster, clock: clock.clock)
        var ticks = 0
        ex.frontmostPID = {
            // Frontmost shifts to another app right after Cmd+Q release while the app finishes terminating.
            poster.log.count >= 4 ? 99 : 42
        }
        ex.targetAlive = { $0 == Self.testTarget }
        ex.quitSettleTimeout = 1.0
        ex.hasExited = { _ in
            if poster.log.count >= 4 {
                ticks += 1
                clock.advance(0.05)
                return ticks >= 2
            }
            clock.advance(0.12)
            return false
        }
        ex.quitWindow = { pid in
            poster.log.count >= 3 ? .blocked : Self.standardWindow(pid)
        }

        let cmd = try #require(CommandParser.parse("press cmd+q")?.command)
        let out = ex.execute(cmd, mapping: nil, frameRecipient: Self.testTarget)

        #expect(out.ok)
        #expect(out.observed["quit"] == "exited")
    }

    @Test func quitTransientBlockedLayerClearedOnCmdReleaseDoesNotReportDialogShown() throws {
        let clock = StepClock()
        let poster = RecordingPoster()
        let ex = Executor(mode: .drive, poster: poster, clock: clock.clock)
        ex.frontmostPID = { 42 }
        ex.targetAlive = { $0 == Self.testTarget }
        ex.quitSettleTimeout = 0.0
        ex.hasExited = { _ in
            clock.advance(0.12)
            return false
        }
        // Only `.blocked` while Cmd is still held (3 events); once Cmd is released (4 events), back to `.standard`.
        ex.quitWindow = { pid in
            poster.log.count == 3 ? .blocked : Self.standardWindow(pid)
        }

        let cmd = try #require(CommandParser.parse("press cmd+q")?.command)
        let out = ex.execute(cmd, mapping: nil, frameRecipient: Self.testTarget)

        #expect(!out.ok)
        #expect(out.error == "effect_unknown")
        #expect(out.observed["quit"] == "unverified")
    }

    @Test func quitWindowUnavailableAtFirstTapStillDetectsModalDuringSettle() throws {
        let clock = StepClock()
        let poster = RecordingPoster()
        let ex = Executor(mode: .drive, poster: poster, clock: clock.clock)
        ex.frontmostPID = { 42 }
        ex.targetAlive = { $0 == Self.testTarget }
        ex.quitSettleTimeout = 4.0
        var settleChecks = 0
        ex.hasExited = { _ in
            if poster.log.count >= 4 {
                settleChecks += 1
                clock.advance(0.10)
            } else {
                clock.advance(0.12)
            }
            return false
        }
        ex.quitWindow = { pid in
            if poster.log.count < 3 { return Self.standardWindow(pid) }
            // At +120ms during postQuitGesture AX times out -> .unavailable; during settle modal is visible.
            return settleChecks >= 2 ? .blocked : .unavailable
        }

        let cmd = try #require(CommandParser.parse("press cmd+q")?.command)
        let out = ex.execute(cmd, mapping: nil, frameRecipient: Self.testTarget)

        #expect(out.ok)
        #expect(out.observed["quit"] == "dialog_shown")
        #expect(clock.now() < 2.0)
    }

    @MainActor
    @Test func clientSessionFinishFlushesQueuedCommandsOnQuitDialogShown() {
        var cfg = SessionConfig()
        cfg.captureEnabled = false
        cfg.inputTap = false
        let session = ClientSession(config: cfg)
        defer { session.close() }
        var sent: [Envelope] = []
        session.connection.sentTap = { sent.append($0) }

        let quitCmd = WireCommand(cmdID: "c_quit_1", line: "press cmd+q", frameSeq: 1, mode: "drive", epoch: 10)
        let nextCmd = WireCommand(cmdID: "c_next_2", line: "click 10 20", frameSeq: 1, mode: "drive", epoch: 10)
        let newerEpochCmd = WireCommand(cmdID: "c_newer_3", line: "click 30 40", frameSeq: 2, mode: "drive", epoch: 11)
        session.inFlight = quitCmd
        session.queue = [nextCmd, newerEpochCmd]

        let out = ExecOutcome(
            ok: true,
            via: "pid-events",
            postedAt: 0.42,
            observed: ["quit": "dialog_shown"]
        )
        session.finish(quitCmd, out)

        #expect(session.queue.map(\.cmd_id) == ["c_newer_3"], "newer-epoch commands must not be flushed")
        #expect(session.busy)
        let resultEnvelopes = sent.filter { $0.type == EventType.commandResults }
        #expect(resultEnvelopes.count == 2)
        let allResults = resultEnvelopes.flatMap { env -> [[String: JSONValue]] in
            guard case .array(let items)? = env.data["results"] else { return [] }
            return items.compactMap { $0.object }
        }
        // Quit result must be emitted BEFORE flushed stale_target results (matching Windows order).
        #expect(allResults.first?["cmd_id"] == .string("c_quit_1"))
        #expect(allResults.last?["cmd_id"] == .string("c_next_2"))
        let quitResult = allResults.first { $0["cmd_id"] == .string("c_quit_1") }
        let flushedResult = allResults.first { $0["cmd_id"] == .string("c_next_2") }
        #expect(quitResult?["ok"] == .bool(true))
        #expect(quitResult?["observed"]?.object?["quit"] == .string("dialog_shown"))
        #expect(flushedResult?["ok"] == .bool(false))
        #expect(flushedResult?["error"] == .string("stale_target"))
        #expect(flushedResult?["observed"]?.object?["via"] == .string("none"))
    }

    @Test func enclosingHostAppURLResolvesNestedHelperBundlesOnlyInsideContents() {
        let larkHelper = URL(fileURLWithPath: "/Applications/Lark.app/Contents/Frameworks/Lark Helper.app")
        #expect(Apps.enclosingHostAppURL(for: larkHelper)?.path == "/Applications/Lark.app")

        let larkRenderer = URL(fileURLWithPath: "/Applications/Lark.app/Contents/Frameworks/Lark Helper (Renderer).app")
        #expect(Apps.enclosingHostAppURL(for: larkRenderer)?.path == "/Applications/Lark.app")

        let deepHelper = URL(fileURLWithPath: "/Applications/Outer.app/Contents/Frameworks/Inner.app/Contents/Helpers/Deep.app")
        #expect(Apps.enclosingHostAppURL(for: deepHelper)?.path == "/Applications/Outer.app")

        let calc = URL(fileURLWithPath: "/Applications/Calculator.app")
        #expect(Apps.enclosingHostAppURL(for: calc) == nil)

        // LoginItems, PlugIns, plain binaries under MacOS, and non-.app libraries must NOT be attributed.
        #expect(Apps.enclosingHostAppURL(for: URL(fileURLWithPath: "/Applications/Lark.app/Contents/Library/LoginItems/Updater.app")) == nil)
        #expect(Apps.enclosingHostAppURL(for: URL(fileURLWithPath: "/Applications/Lark.app/Contents/MacOS/Lark")) == nil)
        #expect(Apps.enclosingHostAppURL(for: URL(fileURLWithPath: "/Applications/Lark.app/Contents/Frameworks/Electron.framework")) == nil)

        // A folder merely ending in .app without Contents/ underneath must not be treated as a host bundle.
        let fakeDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("folder.app", isDirectory: true)
            .appendingPathComponent("Other.app", isDirectory: true)
        #expect(Apps.enclosingHostAppURL(for: fakeDir) == nil)

        // Standalone bundled apps under Contents/Developer or Contents/Applications must NOT be misattributed.
        let simulator = URL(fileURLWithPath: "/Applications/Xcode.app/Contents/Developer/Applications/Simulator.app")
        #expect(Apps.enclosingHostAppURL(for: simulator) == nil)

        let instruments = URL(fileURLWithPath: "/Applications/Xcode.app/Contents/Applications/Instruments.app")
        #expect(Apps.enclosingHostAppURL(for: instruments) == nil)

        let accInspector = URL(fileURLWithPath: "/Applications/Xcode.app/Contents/Applications/Accessibility Inspector.app")
        #expect(Apps.enclosingHostAppURL(for: accInspector) == nil)

        // Bare `.app` directory name or non-file URL must return nil.
        let bareDotApp = URL(fileURLWithPath: "/.app/Contents/Frameworks/Helper.app")
        #expect(Apps.enclosingHostAppURL(for: bareDotApp) == nil)
        #expect(Apps.enclosingHostAppURL(for: URL(string: "https://example.com/Lark.app/Contents/Frameworks/Helper.app")!) == nil)
    }

    @Test func resolvedFrontmostIdentityAttributesHelperToHostBundle() {
        var lookupPaths: [String] = []
        let helperURL = URL(fileURLWithPath: "/Applications/Lark.app/Contents/Frameworks/Lark Helper.app")
        let resolved = ClientSession.resolvedFrontmostIdentity(
            appName: "Lark Helper",
            bundleID: "com.electron.lark.helper",
            bundleURL: helperURL,
            hostLookup: { url in
                lookupPaths.append(url.path)
                return (name: "飞书", bundleID: "com.electron.lark")
            }
        )
        #expect(resolved.name == "飞书")
        #expect(resolved.bundleID == "com.electron.lark")
        #expect(lookupPaths == ["/Applications/Lark.app"])

        // Standalone top-level app must bypass host lookup.
        let calc = ClientSession.resolvedFrontmostIdentity(
            appName: "计算器",
            bundleID: "com.apple.calculator",
            bundleURL: URL(fileURLWithPath: "/System/Applications/Calculator.app"),
            hostLookup: { _ in
                Issue.record("Unexpected hostLookup for top-level app")
                return nil
            }
        )
        #expect(calc.name == "计算器")
        #expect(calc.bundleID == "com.apple.calculator")

        // Missing host metadata gracefully falls back to helper identity.
        let fallback = ClientSession.resolvedFrontmostIdentity(
            appName: "Lark Helper",
            bundleID: "com.electron.lark.helper",
            bundleURL: helperURL,
            hostLookup: { _ in nil }
        )
        #expect(fallback.name == "Lark Helper")
        #expect(fallback.bundleID == "com.electron.lark.helper")

        // Empty/whitespace strings from host bundle metadata must not short-circuit fallback.
        let emptyHost = ClientSession.resolvedFrontmostIdentity(
            appName: "Lark Helper",
            bundleID: "com.electron.lark.helper",
            bundleURL: helperURL,
            hostLookup: { _ in (name: "   ", bundleID: "") }
        )
        #expect(emptyHost.name == "Lark Helper")
        #expect(emptyHost.bundleID == "com.electron.lark.helper")

        // Background metadata uses the exact same host attribution helper.
        let bgMeta = Executor.resolvedBackgroundMetadata(
            appName: "Lark Helper",
            bundleID: "com.electron.lark.helper",
            bundleURL: helperURL,
            hostLookup: { _ in (name: "飞书", bundleID: "com.electron.lark") }
        )
        #expect(bgMeta["target_app"] == "飞书")
        #expect(bgMeta["target_bundle"] == "com.electron.lark")
    }

    @Test func liveOpenBindingAcceptsElectronHelperOfSameHostInstanceOnly() throws {
        let poster = RecordingPoster()
        let ex = Executor(mode: .background, poster: poster)
        let hostID = ProcessIdentity(pid: 100, startSec: 50, startUsec: 0)
        let helperID = ProcessIdentity(pid: 200, startSec: 51, startUsec: 0)
        let unrelatedHelperID = ProcessIdentity(pid: 250, startSec: 51, startUsec: 0)
        let otherID = ProcessIdentity(pid: 300, startSec: 52, startUsec: 0)
        var currentHostID = hostID
        ex.resolveOpen = { _ in .app(path: "/Applications/Lark.app") }
        ex.performOpen = { _, _ in nil }
        ex.runningPID = { path in
            URL(fileURLWithPath: path).standardizedFileURL.path == "/Applications/Lark.app" ? 100 : nil
        }
        ex.processIdentity = { pid in
            switch pid {
            case 100: return currentHostID
            case 200: return helperID
            case 250: return unrelatedHelperID
            case 300: return otherID
            default: return nil
            }
        }
        ex.parentPID = { pid in
            switch pid {
            case 200: return 100
            case 250: return 999 // Another instance / non-descendant process.
            default: return 1
            }
        }
        ex.bundleURLForPID = { pid in
            switch pid {
            case 100: return URL(fileURLWithPath: "/Applications/Lark.app")
            case 200, 250: return URL(fileURLWithPath: "/Applications/Lark.app/Contents/Frameworks/Lark Helper.app")
            case 300: return URL(fileURLWithPath: "/Applications/Calculator.app")
            default: return nil
            }
        }
        ex.preferAX = false

        let openOutcome = ex.open("飞书", bindLive: true)
        #expect(openOutcome.ok)

        let mapping = Mapping(
            shotW: 1000, shotH: 1000,
            display: DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1000, heightPt: 1000, scale: 1)
        )
        let clickCmd = try #require(CommandParser.parse("click 100 100")?.command)

        // Helper window belonging to /Applications/Lark.app is accepted when host instance is unchanged.
        ex.screenClickProcess = { _ in helperID }
        ex.targetAlive = { $0 == helperID }
        let helperOut = ex.execute(clickCmd, mapping: mapping, commandID: "cmd_helper")
        #expect(helperOut.ok)

        // Same helper bundle path from an unrelated process tree must be rejected.
        ex.screenClickProcess = { _ in unrelatedHelperID }
        ex.targetAlive = { $0 == unrelatedHelperID }
        let unrelatedHelperOut = ex.execute(clickCmd, mapping: mapping, commandID: "cmd_unrelated_helper")
        #expect(!unrelatedHelperOut.ok && unrelatedHelperOut.error == "opened_app_not_at_target")

        // Unrelated app (Calculator) is rejected.
        ex.screenClickProcess = { _ in otherID }
        ex.targetAlive = { $0 == otherID }
        let otherOut = ex.execute(clickCmd, mapping: mapping, commandID: "cmd_other")
        #expect(!otherOut.ok && otherOut.error == "opened_app_not_at_target")

        // If host process restarted (different startSec), old helper must no longer match.
        currentHostID = ProcessIdentity(pid: 100, startSec: 999, startUsec: 0)
        ex.screenClickProcess = { _ in helperID }
        ex.targetAlive = { $0 == helperID }
        let restartedOut = ex.execute(clickCmd, mapping: mapping, commandID: "cmd_restarted")
        #expect(!restartedOut.ok && restartedOut.error == "opened_app_not_at_target")
    }

    @Test func liveOpenColdLaunchBindsHostInstanceWhenHelperAppearsFirst() throws {
        let poster = RecordingPoster()
        let ex = Executor(mode: .background, poster: poster)
        let hostID = ProcessIdentity(pid: 101, startSec: 60, startUsec: 0)
        let helperID = ProcessIdentity(pid: 201, startSec: 61, startUsec: 0)
        var launched = false
        var currentHostID = hostID
        ex.resolveOpen = { _ in .app(path: "/Applications/Lark.app") }
        ex.performOpen = { _, _ in nil }
        ex.runningPID = { path in
            launched && URL(fileURLWithPath: path).standardizedFileURL.path == "/Applications/Lark.app" ? 101 : nil
        }
        ex.processIdentity = { pid in
            switch pid {
            case 101: return launched ? currentHostID : nil
            case 201: return launched ? helperID : nil
            default: return nil
            }
        }
        ex.parentPID = { pid in pid == 201 ? 101 : 1 }
        ex.bundleURLForPID = { pid in
            pid == 201 ? URL(fileURLWithPath: "/Applications/Lark.app/Contents/Frameworks/Lark Helper.app") : nil
        }
        ex.preferAX = false

        // Cold launch: app is not yet running when `open` returns (`openedLive.instance == nil`).
        #expect(ex.open("飞书", bindLive: true).ok)

        // Now host + helper finish starting and first click lands on helper window.
        launched = true
        let mapping = Mapping(
            shotW: 1000, shotH: 1000,
            display: DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1000, heightPt: 1000, scale: 1)
        )
        let clickCmd = try #require(CommandParser.parse("click 100 100")?.command)
        ex.screenClickProcess = { _ in helperID }
        ex.targetAlive = { $0 == helperID }
        #expect(ex.execute(clickCmd, mapping: mapping, commandID: "cmd_cold_helper").ok)

        // After cold-launch binding recorded hostID, a restarted host must be rejected.
        currentHostID = ProcessIdentity(pid: 101, startSec: 888, startUsec: 0)
        let afterRestart = ex.execute(clickCmd, mapping: mapping, commandID: "cmd_after_restart")
        #expect(!afterRestart.ok && afterRestart.error == "opened_app_not_at_target")
    }
}
