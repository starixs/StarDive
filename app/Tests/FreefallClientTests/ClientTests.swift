import ApplicationServices
import AVFoundation
import CoreGraphics
import Foundation
import os
import Security
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Everything here is offline: no screen capture, no microphone, no posted events.
@Suite struct ClientTests {
    @Test func seedDrivePostsEdgeClicksAndReportsTheirExactPoints() throws {
        let map = Mapping(shotW: 500, shotH: 300,
                          display: DisplayGeometry(id: 2, x: -1000, y: -600, widthPt: 1000, heightPt: 600, scale: 2))
        let session = ClientSession(config: SessionConfig())
        let wire = WireCommand(cmdID: "c1", line: "click 0 299", frameSeq: 1, mode: "drive")
        for cmd: Command in [.click(x: 0, y: 299, button: .left, count: 1), .double(x: 0, y: 299)] {
            let poster = RecordingPoster()
            let ex = Executor(mode: .drive, poster: poster)
            let result = ex.execute(cmd, mapping: map, directPixels: true, commandID: wire.cmd_id)
            let data = try JSONEncoder().encode(session.commandResult(wire, result))
            let sent = try JSONDecoder().decode(CommandResult.self, from: data)
            #expect(sent.ok)
            #expect(sent.observed == .object(["via": .string("hid-events"),
                                           "screen_x": .string("-999.0"), "screen_y": .string("-1.0")]))
            #expect(poster.log.allSatisfy { $0.1 == .system && $0.0.x == -999 && $0.0.y == -1 })
            #expect(poster.log.filter { $0.0.kind == .mouseDown }.count == (cmd.verb == "double" ? 2 : 1))
        }
    }

    // MARK: Self-test session switches

    @Test func sessionsCaptureAndTapByDefaultAndBlankFramesHoldNoPixels() throws {
        let cfg = SessionConfig()
        #expect(cfg.captureEnabled && cfg.inputTap && !cfg.blankFrames && cfg.previewTargets)
        #expect(!cfg.speakLive && cfg.speech == nil)  // spoken replies are opt-in
        #expect(!ClientSession(config: cfg).speakLive)
        let jpeg = try #require(ClientSession.grayJPEG(width: 64, height: 40))
        #expect(jpeg.prefix(2) == Data([0xFF, 0xD8]))
        #expect(ClientSession.grayJPEG(width: 0, height: 40) == nil)
    }

    @Test func frameMetaSaysWhenThePixelsWereCapturedNeverAfterTs() throws {
        let display = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 64, heightPt: 40, scale: 1)
        func meta(_ captured: Double?) throws -> [String: Any] {
            let f = CapturedFrame(jpeg: Data(), seq: 3, ts: 2.0, width: 64, height: 40, display: display, changedRect: [],
                                  captured: captured)
            return try #require(JSONSerialization.jsonObject(with: JSONEncoder().encode(f.meta)) as? [String: Any])
        }
        #expect(try meta(1.75)["captured"] as? Double == 1.75)
        #expect(try meta(2.5)["captured"] as? Double == 2.0)  // clamped to ts
        #expect(try meta(nil)["captured"] == nil)  // older brains see the same meta as before
    }

    // MARK: Executor mode matching

    @Test func wireModeMustMatchSessionMode() {
        var config = SessionConfig()
        config.mode = .drive
        config.recordInputOnly = true
        let drive = ClientSession(config: config)
        func driveBackend(_ mode: String?) -> InputMode? {
            drive.backend(for: WireCommand(cmdID: "c", line: "press a", frameSeq: nil, mode: mode))?.mode
        }
        #expect(driveBackend("drive") == .drive)
        #expect(driveBackend("background") == nil)
        #expect(driveBackend("guide") == nil)
        #expect(driveBackend("dry-run") == nil)
        #expect(driveBackend(nil) == nil)
        drive.userStop()
        #expect(driveBackend("drive") == nil)

        config.mode = .background
        let bg = ClientSession(config: config)
        #expect(bg.backend(for: WireCommand(cmdID: "c", line: "press a", frameSeq: nil, mode: "background"))?.mode == .background)
        #expect(bg.backend(for: WireCommand(cmdID: "c", line: "press a", frameSeq: nil, mode: "drive")) == nil)
        #expect(bg.backend(for: WireCommand(cmdID: "c", line: "press a", frameSeq: nil, mode: "guide")) == nil)
        #expect(bg.backend(for: WireCommand(cmdID: "c", line: "press a", frameSeq: nil, mode: "dry-run")) == nil)
    }

    @Test func elementCommandsAreRefusedOutsideTheFrontmostApp() {
        let node = AXNode.application(pid: 1)  // launchd: never acted on, only its pid is read
        let snap = ElementSnapshot(role: "AXButton", name: "Send", frame: [0, 0, 10, 10], enabled: true, pid: 1)
        // The element belongs to another process than the frontmost app: refused before any AX action.
        for mode in InputMode.allCases {
            let out = Executor(mode: mode, poster: RecordingPoster()).executeElement(.pressElement(n: 1), node: node, expected: snap, mapping: nil)
            #expect(!out.ok && (out.error == "off_target_element" || out.error == "no_target_app") && out.planned.isEmpty)
        }
        // Element lines never run through the pixel path.
        let out = Executor(mode: .drive, poster: RecordingPoster()).execute(.pressElement(n: 1), mapping: nil)
        #expect(!out.ok && out.error?.hasPrefix("bad_command") == true)
    }

    @Test func driveTypeIntoElementNeverSendsKeysToAnotherApp() {
        // A field that takes AX focus but rejects AX text (web views, Electron),
        // while another app (pid 999) stays frontmost: no key event may be posted.
        let poster = RecordingPoster()
        let e = Executor(mode: .drive, poster: poster)
        e.frontmostPID = { 999 }
        e.frontmostWait = 0.05
        e.targetAlive = { _ in true }
        var clicks = 0
        let out = e.typeIntoElement("Jev", pid: 42, mapping: nil, focus: { true }, axInsert: { nil },
                                    clickCenter: { clicks += 1; return ExecOutcome(ok: true, via: "stub-click") })
        #expect(!out.ok && out.error == "off_target_element")
        #expect(clicks == 1)  // it tried to bring the target forward first
        #expect(poster.log.isEmpty && e.postedCount == 0)
        // A refused click (e.g. another window covers the field) also posts no keys.
        let blocked = e.typeIntoElement("Jev", pid: 42, mapping: nil, focus: { false }, axInsert: { nil },
                                        clickCenter: { ExecOutcome(ok: false, error: "off_target_window: blocked", via: "none") })
        #expect(blocked.error == "off_target_window: blocked" && poster.log.isEmpty)
        // Once the target is frontmost the key fallback runs (recorded here, not posted).
        e.frontmostPID = { 42 }
        let typed = e.typeIntoElement("Jev", pid: 42, mapping: nil, focus: { true }, axInsert: { nil },
                                      clickCenter: { Issue.record("no click needed"); return ExecOutcome(ok: true, via: "x") })
        #expect(typed.ok && poster.log.contains { $0.0.kind == .unicode && $0.0.text == "Jev" })
    }

    /// A line as the model writes it, through the parser: a chord only counts
    /// if its key names can be written at all.
    func line(_ text: String) -> Command {
        guard case .command(let c)? = CommandParser.parse(text)?.result else {
            Issue.record("did not parse: \(text)")
            return .wait(ms: 0)
        }
        return c
    }

    static let testTarget = ProcessIdentity(pid: 42, startSec: 1, startUsec: 0)

    func executor(_ mode: InputMode, clock: SessionClock = SessionClock()) -> (Executor, RecordingPoster) {
        let poster = RecordingPoster()
        let e = Executor(mode: mode, poster: poster, clock: clock)
        e.frontmostPID = { 42 }
        e.frontmostWait = 0
        e.lastPID = 42
        e.processIdentity = { $0 == 42 ? Self.testTarget : nil }
        e.targetAlive = { _ in true }
        return (e, poster)
    }

    /// Lock, log out and Force Quit chords reach loginwindow even when posted
    /// to one process (control+cmd+q to a single pid locked a Mac): refused
    /// before anything is posted, in every acting mode.
    @Test(arguments: ["press ctrl+cmd+q", "press cmd+option+escape", "press cmd+shift+q", "press cmd+option+shift+q",
                      "press rightcmd+ctrl+q", "press command+control+Q", "press cmd+opt+esc", "press fn+ctrl+cmd+q",
                      "press cmd+option+shift+escape"])
    func sessionChordsAreNeverPosted(text: String) {
        for mode in [InputMode.drive, .background] {
            let (e, poster) = executor(mode)
            let out = e.execute(line(text), mapping: nil)
            #expect(!out.ok && out.error == Executor.sessionChordRefused, "\(mode) \(text)")
            #expect(poster.log.isEmpty)
        }
    }

    /// Background keys stay in one app and refuse system shortcuts; Drive on
    /// the shared screen still sends them.
    @Test(arguments: ["press cmd+space", "press cmd+option+space", "press cmd+tab", "press cmd+shift+tab",
                      "press cmd+shift+3", "press cmd+shift+4", "press cmd+shift+5", "press cmd+ctrl+shift+3",
                      "press ctrl+shift+cmd+5", "press cmd+option+d", "press cmd+f5", "press option+cmd+f5",
                      "press ctrl+f2", "press ctrl+f3", "press ctrl+f8", "press fn+ctrl+f2", "press rightcmd+space"])
    func systemShortcutsStayOutOfBackgroundAppKeys(text: String) {
        let (bg, bgPoster) = executor(.background)
        let out = bg.execute(line(text), mapping: nil)
        #expect(!out.ok && out.error == Executor.appOnlyChordRefused, "background \(text)")
        #expect(bgPoster.log.isEmpty)

        let (whole, poster) = executor(.drive)
        #expect(whole.execute(line(text), mapping: nil).ok, "\(text)")
        #expect(poster.log.contains { $0.0.kind == .keyDown })
    }

    @Test func aSessionChordBuiltFromHeldKeysIsStoppedBeforeItsLastKey() {
        let (e, poster) = executor(.drive)
        #expect(e.execute(.hold(key: "control"), mapping: nil).ok)
        #expect(e.execute(.hold(key: "cmd"), mapping: nil).ok)
        let out = e.execute(.press(keys: ["q"]), mapping: nil)
        #expect(!out.ok && out.error == Executor.sessionChordRefused)
        #expect(!poster.log.contains { $0.0.kind == .keyDown && $0.0.key == "q" })
        // Holding the last key instead of pressing it is stopped at posting time.
        let held = e.execute(.hold(key: "q"), mapping: nil)
        #expect(!held.ok && held.error == Executor.sessionChordRefused)
        #expect(!poster.log.contains { $0.0.kind == .keyDown && $0.0.key == "q" })
    }

    /// Text typed while cmd or control is held goes out with their flags, so
    /// `type "q"` after `hold control` and `hold cmd` would lock the Mac.
    @Test func textIsNotTypedWhileCmdOrControlIsHeld() {
        for mods in [["control", "cmd"], ["cmd"], ["rightcontrol"]] {
            let (e, poster) = executor(.drive)
            for m in mods { #expect(e.execute(.hold(key: m), mapping: nil).ok) }
            let out = e.execute(line("type \"q\""), mapping: nil)
            #expect(!out.ok && out.error == Executor.modifiedTypeRefused, "drive \(mods)")
            #expect(!poster.log.contains { $0.0.kind == .unicode })
        }
        // Shift is only capitals: typing goes on.
        let (e, poster) = executor(.drive)
        #expect(e.execute(.hold(key: "shift"), mapping: nil).ok)
        #expect(e.execute(.type(text: "q"), mapping: nil).ok)
        #expect(poster.log.contains { $0.0.kind == .unicode })
    }

    @Test func aTypedChunkWithShortcutFlagsIsNeverPosted() throws {
        for mode in [InputMode.drive, .background] {
            let (e, poster) = executor(mode)
            for mods in [["control", "cmd"], ["cmd"], ["control"]] {
                #expect(throws: Executor.RefusedKeys.self) {
                    try e.postAll([OSEvent(.unicode, flags: Keys.flags(for: mods), text: "q")], to: .process(42))
                }
            }
            #expect(poster.log.isEmpty)
            try e.postAll([OSEvent(.unicode, flags: Keys.flags(for: ["shift"]), text: "Q")], to: .process(42))
            #expect(poster.log.count == 1)
        }
    }

    @Test func ordinaryChordsStillRun() {
        let (e, _) = executor(.drive)
        for keys in [["cmd", "w"], ["control", "q"], ["cmd", "shift", "t"], ["escape"], ["cmd", "v"],
                     ["cmd", "shift", "6"], ["control", "space"], ["f5"]] {
            #expect(e.execute(.press(keys: keys), mapping: nil, frameRecipient: Self.testTarget).ok, "\(keys)")
        }
    }

    @Test func wholeScreenDriveKeepsTypingIntoWhateverIsInFront() {
        let (e, poster) = executor(.drive)
        e.frontmostPID = { 999 }
        #expect(e.execute(.type(text: "hello"), mapping: nil).ok)
        #expect(poster.log.contains { $0.0.kind == .unicode })
    }

    @Test func fastPathLineNeverFallsBackToAClickAtTheCentre() {
        // `ax_only` (the brain's fast safety path): a field that refuses AX
        // focus is refused, with nothing clicked or typed, in every mode.
        for mode in [InputMode.background, .drive] {
            let poster = RecordingPoster()
            let e = Executor(mode: mode, poster: poster)
            e.frontmostPID = { 42 }
            let out = e.typeIntoElement("Jev", pid: 42, mapping: nil, focus: { false }, axOnly: true, axInsert: { nil },
                                        clickCenter: { Issue.record("no click on a fast line"); return ExecOutcome(ok: true, via: "x") })
            #expect(!out.ok && out.error == "ax_focus_failed")
            #expect(poster.log.isEmpty && e.postedCount == 0)
        }
        // Drive mode with the target not frontmost would need a click to bring it forward: refused too.
        let poster = RecordingPoster()
        let e = Executor(mode: .drive, poster: poster)
        e.frontmostPID = { 999 }
        let out = e.typeIntoElement("Jev", pid: 42, mapping: nil, focus: { true }, axOnly: true, axInsert: { nil },
                                    clickCenter: { Issue.record("no click on a fast line"); return ExecOutcome(ok: true, via: "x") })
        #expect(!out.ok && out.error == "ax_focus_failed" && poster.log.isEmpty)
        // Without the flag (the normal path) the click fallback is unchanged.
        var clicks = 0
        let normal = Executor(mode: .background, poster: RecordingPoster())
        _ = normal.typeIntoElement("Jev", pid: 42, mapping: nil, focus: { false }, axInsert: { nil },
                                   clickCenter: { clicks += 1; return ExecOutcome(ok: false, error: "stub", via: "none") })
        #expect(clicks == 1)
        // The wire field decodes.
        let wire = try? JSONDecoder().decode(WireCommand.self, from: Data(#"{"cmd_id":"c","line":"press #1","ax_only":true}"#.utf8))
        #expect(wire?.ax_only == true)
    }

    @Test func backgroundTypeIntoElementKeepsItsKeyFallback() {
        // Background mode posts keys to the target's pid, so frontmost does not matter.
        let poster = RecordingPoster()
        let e = Executor(mode: .background, poster: poster)
        e.frontmostPID = { 999 }
        let out = e.typeIntoElement("Jev", pid: 42, mapping: nil, focus: { true }, axInsert: { nil },
                                    clickCenter: { Issue.record("no click in background"); return ExecOutcome(ok: true, via: "x") })
        // Not refused for frontmost; whatever it posts goes to one process, never the system stream.
        #expect(out.error != "off_target_element")
        #expect(poster.log.allSatisfy { $0.1 != .system })
    }

    @Test func failedChordReleasesPostedModifier() {
        final class FailingPoster: EventPoster {
            var sent = [OSEvent]()
            func post(_ e: OSEvent, to target: PostTarget) throws {
                if e.key == "a" { throw PostError.noPostAccess }
                sent.append(e)
            }
        }
        let poster = FailingPoster()
        let ex = Executor(mode: .drive, poster: poster)
        #expect(!ex.execute(.press(keys: ["cmd", "a"]), mapping: nil).ok)
        #expect(poster.sent.map(\.kind) == [.keyDown, .keyUp])
        #expect(ex.held.isEmpty)
    }

    /// Defaults: Drive (foreground acting), single screen, confirmations on.
    @Test func sessionDefaultsAreDriveScreenAndConfirm() {
        let c = SessionConfig()
        #expect(c.mode == .drive && c.confirmations)
        #expect(c.interruptsOnInput)  // Drive stops when you touch the mouse
        var background = c
        background.mode = .background
        #expect(!background.interruptsOnInput)  // your own input does not stop Background
    }

    /// The session logs the local note and never puts it in the result it
    /// sends: the result carries only `error` and `observed`.
    @MainActor @Test func localNoteIsLoggedNotSent() {
        let s = ClientSession(config: SessionConfig())
        var logged = [String]()
        s.events.log = { logged.append($0) }
        let cmd = WireCommand(cmdID: "c1", line: "click 1 1", frameSeq: nil, mode: "drive")
        var out = ExecOutcome(ok: false, error: "off_target_window: blocked by another app's window", via: "none")
        out.localNote = "Blocked by Slack"
        let wire = String(decoding: try! JSONEncoder().encode(s.commandResult(cmd, out)), as: UTF8.self)
        #expect(wire.contains("blocked by another app") && !wire.contains("Slack"))
        s.inFlight = cmd
        s.finish(cmd, out)
        #expect(logged.contains("cmd c1: Blocked by Slack"))

        var config = SessionConfig()
        config.capture.includeOwnWindows = true
        let overlay = OverlayController()
        let shared = ClientSession(config: config, overlay: overlay)
        shared.inFlight = cmd
        shared.finish(cmd, out)
        #expect(overlay.model.labelText == "Blocked by another app")
    }

    @Test func keychainInsertOnlyWhenMissing() {
        var inserts = 0
        func insert() -> OSStatus { inserts += 1; return errSecSuccess }
        #expect(!KeychainWrite.save(update: { errSecAuthFailed }, insert: insert))
        #expect(KeychainWrite.save(update: { errSecSuccess }, insert: insert))
        #expect(inserts == 0)
        #expect(KeychainWrite.save(update: { errSecItemNotFound }, insert: insert))
        #expect(inserts == 1)
    }

    @MainActor @Test func stopCancelsWaitAndQueue() async throws {
        var cfg = SessionConfig()
        cfg.recordInputOnly = true
        let s = ClientSession(config: cfg)
        var results = [String]()
        s.events.commandDone = { cmd, _ in results.append(cmd.cmd_id) }
        s.queue = [
            WireCommand(cmdID: "before", line: "wait 10", frameSeq: nil, mode: "drive"),
            WireCommand(cmdID: "after", line: "press a", frameSeq: nil, mode: "drive")
        ]
        s.pump()
        #expect(s.busy)
        s.userStop()
        try await Task.sleep(nanoseconds: 30_000_000)
        #expect(results.isEmpty)
        #expect(!s.busy && s.queue.isEmpty && s.inFlight == nil)
    }

    @Test func recordingPosterPlansAndRecordsWithoutOS() {
        let rec = RecordingPoster()
        let ex = Executor(mode: .drive, poster: rec)
        let m = Mapping(shotW: 1280, shotH: 831, display: DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1512, heightPt: 982, scale: 2))
        let out = ex.execute(.click(x: 640, y: 415, button: .left, count: 1), mapping: m)
        #expect(out.ok)
        #expect(out.via == "hid-events")
        #expect(out.planned.map(\.kind) == [.mouseMove, .mouseDown, .mouseUp])
        #expect(out.cursor != nil)
        // the recorder saw the plan, nothing went to the OS
        #expect(rec.log.count == 3)
    }

    @Test func executorTracksAndReleasesHeldInput() {
        let ex = Executor(mode: .drive, poster: RecordingPoster())
        _ = ex.execute(.hold(key: "shift"), mapping: nil)
        _ = ex.execute(.holdMouse(button: .left), mapping: nil)
        #expect(ex.held.names == ["shift", "mouse_left"])
        let released = ex.releaseAll()
        #expect(released == ["shift", "mouse_left"])
        #expect(ex.held.isEmpty)
        #expect(ex.releaseAll().isEmpty)
    }

    @Test func aStopLetsGoWhereTheButtonWentDown() {
        // Esc twice, a takeover or a closed connection mid-drag: letting go
        // over whatever the pointer was dragged onto would fire it.
        let rec = RecordingPoster()
        let ex = Executor(mode: .drive, poster: rec)
        let m = Mapping(shotW: 100, shotH: 100, display: DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 100, heightPt: 100, scale: 1))
        #expect(ex.execute(.move(x: 10, y: 72), mapping: m).ok)
        let down = rec.log.last!.0  // where the pointer was when the button went down
        #expect(ex.execute(.holdMouse(button: .left), mapping: m).ok)
        #expect(ex.execute(.move(x: 70, y: 74), mapping: m).ok)
        #expect(rec.log.last!.0.x != down.x)  // dragged away from it
        #expect(ex.releaseAll() == ["mouse_left"])
        let tail = rec.log.suffix(2).map(\.0)
        #expect(tail.map(\.kind) == [.mouseDrag, .mouseUp])
        #expect(tail.allSatisfy { $0.x == down.x && $0.y == down.y })
        #expect(ex.held.isEmpty && ex.pressedAt == nil)
    }

    @Test func aReleaseLineStillLetsGoWhereThePointerIs() {
        // `release mouse` and `release all` from the brain end a drag where
        // it was taken: only a stop goes back.
        let rec = RecordingPoster()
        let ex = Executor(mode: .drive, poster: rec)
        let m = Mapping(shotW: 100, shotH: 100, display: DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 100, heightPt: 100, scale: 1))
        _ = ex.execute(.move(x: 10, y: 72), mapping: m)
        _ = ex.execute(.holdMouse(button: .left), mapping: m)
        _ = ex.execute(.move(x: 70, y: 74), mapping: m)
        #expect(ex.execute(.release(key: "all"), mapping: m).ok)
        let last = rec.log.last?.0
        #expect(last?.kind == .mouseUp && last?.x == nil)
        #expect(ex.held.isEmpty && ex.pressedAt == nil)
        #expect(ex.releaseAll().isEmpty)
    }

    @Test func pointerCommandWithoutFrameFails() {
        let ex = Executor(mode: .drive, poster: RecordingPoster())
        let out = ex.execute(.click(x: 1, y: 1, button: .left, count: 1), mapping: nil)
        #expect(!out.ok)
        #expect(out.error == "no_frame_mapping")
    }

    @Test func nonInputCommandsAreAcknowledgedAsNoop() {
        let ex = Executor(mode: .drive, poster: RecordingPoster())
        #expect(ex.execute(.say(text: "hi"), mapping: nil).via == "noop")
        #expect(ex.execute(.note(text: "x"), mapping: nil).ok)
    }

    // MARK: Input tap with synthetic events

    func event(_ type: CGEventType, key: UInt16? = nil, tag: Int64 = 0) -> CGEvent {
        let ev: CGEvent
        if let key {
            ev = CGEvent(keyboardEventSource: nil, virtualKey: key, keyDown: type == .keyDown)!
        } else {
            ev = CGEvent(mouseEventSource: nil, mouseType: type, mouseCursorPosition: CGPoint(x: 10, y: 10), mouseButton: .left)!
        }
        ev.setIntegerValueField(.eventSourceUserData, value: tag)
        return ev
    }

    @Test func tapReducesSyntheticEvents() {
        let k = UserInputTap.observe(.keyDown, event(.keyDown, key: 53), time: 1)
        #expect(k?.kind == .keyDown)
        #expect(k?.keyCode == 53)
        let m = UserInputTap.observe(.leftMouseDown, event(.leftMouseDown), time: 2)
        #expect(m?.kind == .mouseDown)
        #expect(m?.isOurs == false)
        let ours = UserInputTap.observe(.leftMouseDown, event(.leftMouseDown, tag: StarDive.eventTag), time: 3)
        #expect(ours?.isOurs == true)
        #expect(UserInputTap.observe(.tapDisabledByTimeout, event(.leftMouseDown), time: 4) == nil)
    }

    @Test func tapInterruptsWhileBusyAndEscTwiceKills() {
        let tap = UserInputTap(clock: SessionClock())
        var busy = true
        tap.agentBusy = { busy }
        var seen: [InputArbiter.Decision] = []
        tap.onDecision = { d, _ in seen.append(d) }
        // our own click: ignored
        tap.handle(UserInputTap.observe(.leftMouseDown, event(.leftMouseDown, tag: StarDive.eventTag), time: 1)!)
        // user's click while busy: interrupt
        tap.handle(UserInputTap.observe(.leftMouseDown, event(.leftMouseDown), time: 1.1)!)
        busy = false
        // Esc twice within 1 s while idle: kill
        tap.handle(UserInputTap.observe(.keyDown, event(.keyDown, key: 53), time: 2.0)!)
        tap.handle(UserInputTap.observe(.keyDown, event(.keyDown, key: 53), time: 2.5)!)
        #expect(seen == [.interrupt, .killAll])
    }

    func flagsEvent(_ flags: CGEventFlags) -> CGEvent {
        let ev = CGEvent(keyboardEventSource: nil, virtualKey: 56, keyDown: true)!
        ev.type = .flagsChanged
        ev.flags = flags
        return ev
    }

    @Test func tapIgnoresRepeatedModifierStateButNotARealPress() {
        let tap = UserInputTap(clock: SessionClock())
        tap.agentBusy = { true }
        var seen: [InputArbiter.Decision] = []
        tap.onDecision = { d, _ in seen.append(d) }
        // Karabiner-style sync with nothing held (#371), side and
        // non-coalesced bits set: not a change.
        let noise = flagsEvent(CGEventFlags(rawValue: CGEventFlags.maskNonCoalesced.rawValue | 0x2))
        #expect(UserInputTap.observe(.flagsChanged, noise, time: 1)?.flags == 0)
        tap.handle(UserInputTap.observe(.flagsChanged, noise, time: 1)!)
        #expect(seen.isEmpty)
        // The user presses shift during the run: takes over.
        tap.handle(UserInputTap.observe(.flagsChanged, flagsEvent(.maskShift), time: 2)!)
        #expect(seen == [.interrupt])
    }

    @Test @MainActor func firstMicrophoneClickRequestsAccessAndUpdatesStatus() async {
        for answer in [AVAuthorizationStatus.authorized, .denied] {
            var current = AVAuthorizationStatus.notDetermined
            var prompts = 0
            let mic = MicrophonePermission(readStatus: { current }, request: {
                prompts += 1
                current = answer
                return answer == .authorized
            })
            #expect(prompts == 0)
            await mic.resolve { Issue.record("Settings opened before the first request") }
            #expect(prompts == 1)
            #expect(mic.status == answer)
            #expect(!mic.requesting)
        }
    }

    @Test @MainActor func existingMicrophoneDecisionOpensSettingsAndRefreshes() async {
        for initial in [AVAuthorizationStatus.denied, .restricted, .authorized] {
            var current = initial
            var opened = false
            let mic = MicrophonePermission(readStatus: { current }, request: {
                Issue.record("macOS already has a microphone decision")
                return false
            })
            await mic.resolve { opened = true }
            #expect(opened)
            current = .authorized
            mic.refresh()
            #expect(mic.status == .authorized)
        }
    }

    // MARK: Audio with generated buffers

    func sine(_ freq: Double, rate: Double, seconds: Double, amp: Float) -> AVAudioPCMBuffer {
        let fmt = AVAudioFormat(standardFormatWithSampleRate: rate, channels: 2)!
        let n = AVAudioFrameCount(rate * seconds)
        let b = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: n)!
        b.frameLength = n
        for ch in 0..<2 {
            let p = b.floatChannelData![ch]
            for i in 0..<Int(n) { p[i] = amp * Float(sin(2 * .pi * freq * Double(i) / rate)) }
        }
        return b
    }

    @Test func convertsTo24kMonoPCM16() {
        let buf = sine(440, rate: 48_000, seconds: 0.5, amp: 0.5)
        let conv = PCMConverter(from: buf.format)!
        let out = conv.convert(buf)
        // 0.5 s at 24 kHz; the resampler keeps a short tail (< 80 ms) for the next buffer
        #expect(out.count > 12_000 - 1_920 && out.count <= 12_000)
        let next = conv.convert(buf)
        #expect(abs(out.count + next.count - 24_000) < 1_920)
        let peak = out.map { abs(Int($0)) }.max() ?? 0
        #expect(peak > 14_000 && peak < 18_000)  // 0.5 full scale ~ 16384
    }

    @Test func defaultChunksAre20msLittleEndianAndMediaFrameHeaderRoundTrips() throws {
        var c = PCMChunker()
        #expect(PCMChunker.defaultChunkMs == 20)
        #expect(c.samplesPerChunk == 480)
        let chunks = c.push([Int16](repeating: 0x0102, count: 2000))
        #expect(chunks.count == 4)
        #expect(chunks.allSatisfy { $0.count == 960 })
        #expect(chunks[0][0] == 0x02 && chunks[0][1] == 0x01)
        #expect(c.flush()?.count == 160)
        #expect(c.flush() == nil)

        let frame = MediaFrame(kind: .pcm16, ts: 42.25, seq: 7, payload: chunks[0])
        let wire = frame.encoded()
        #expect(wire.count == MediaFrame.headerSize + 960)
        #expect(wire[0] == MediaFrame.Kind.pcm16.rawValue)
        let decoded = try MediaFrame.decode(wire)
        #expect(decoded == frame)
    }

    @Test func chunksAre40msLittleEndian() {
        var c = PCMChunker(chunkMs: 40)
        #expect(c.samplesPerChunk == 960)
        let chunks = c.push([Int16](repeating: 0x0102, count: 2000))
        #expect(chunks.count == 2)
        #expect(chunks[0].count == 1920)
        #expect(chunks[0][0] == 0x02 && chunks[0][1] == 0x01)
        #expect(c.flush()?.count == 160)
        #expect(c.flush() == nil)
    }

    @Test func levelFollowsLoudness() {
        #expect(AudioLevel.level([Int16](repeating: 0, count: 100)) == 0)
        let loud = (0..<480).map { Int16(16000 * sin(Double($0) / 3)) }
        let quiet = loud.map { $0 / 100 }
        #expect(AudioLevel.level(loud) > 0.8)
        #expect(AudioLevel.level(quiet) < AudioLevel.level(loud))
    }

    @Test func micStreamerHandlesGeneratedBuffersWithoutTheMic() {
        let mic = MicStreamer()
        var sizes: [Int] = []
        var level = 0.0
        mic.onChunk = { sizes.append($0.count) }
        mic.onLevel = { level = $0 }
        mic.handle(sine(220, rate: 44_100, seconds: 0.2, amp: 0.3))
        #expect((8...10).contains(sizes.count))  // 200 ms / 20 ms minus resampler tail
        #expect(sizes.allSatisfy { $0 == 960 })
        #expect(level > 0.5)
        #expect(!mic.running)
    }

    @Test func micStreamerEmitsSilentBuffersAsAudio() {
        let fmt = AVAudioFormat(standardFormatWithSampleRate: 48_000, channels: 2)!
        let n = AVAudioFrameCount(48_000 * 0.2)
        let buf = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: n)!
        buf.frameLength = n
        for ch in 0..<2 { for i in 0..<Int(n) { buf.floatChannelData![ch][i] = 0 } }
        let mic = MicStreamer()
        var sizes: [Int] = []
        var level = -1.0
        mic.onChunk = { sizes.append($0.count) }
        mic.onLevel = { level = $0 }
        mic.handle(buf)
        // Silence still arrives as PCM: only missing callbacks mean a dead mic.
        #expect((8...10).contains(sizes.count))
        #expect(sizes.allSatisfy { $0 == 960 })
        #expect(level == 0)
    }

    // MARK: Frame gate

    @Test func frameGateFindsChangedRegion() {
        var gate = FrameGate()
        let w = 64, h = 40
        var pixels = [UInt8](repeating: 128, count: w * h * 4)
        func grid() -> [UInt8] { pixels.withUnsafeBytes { FrameGate.grid(bytes: $0.baseAddress!, width: w, height: h, bytesPerRow: w * 4) } }
        #expect(gate.feed(grid(), width: 1280, height: 800) == [0, 0, 1280, 800])  // first frame: all
        #expect(gate.feed(grid(), width: 1280, height: 800) == nil)  // unchanged
        // paint the bottom-right quarter white
        for y in 20..<40 { for x in 32..<64 { let o = (y * w + x) * 4; pixels[o] = 255; pixels[o + 1] = 255; pixels[o + 2] = 255 } }
        let r = gate.feed(grid(), width: 1280, height: 800)
        #expect(r != nil)
        #expect(r![0] >= 600 && r![1] >= 380)
    }

    @Test func frameGateSeesAFewTypedCharacters() {
        // An 872 x 576 crop; three dark 2 px strokes (about one typed word in
        // a field) must register, and only near where they were drawn.
        let w = 872, h = 576
        var gate = FrameGate()
        var pixels = [UInt8](repeating: 240, count: w * h * 4)
        func grid() -> [UInt8] { pixels.withUnsafeBytes { FrameGate.grid(bytes: $0.baseAddress!, width: w, height: h, bytesPerRow: w * 4) } }
        _ = gate.feed(grid(), width: w, height: h)
        #expect(gate.feed(grid(), width: w, height: h) == nil)
        for stroke in 0..<3 {
            for y in 130..<150 { for x in (60 + stroke * 8)..<(62 + stroke * 8) { let o = (y * w + x) * 4; pixels[o] = 20; pixels[o + 1] = 20; pixels[o + 2] = 20 } }
        }
        let r = gate.feed(grid(), width: w, height: h)
        #expect(r != nil)
        // Overlaps the strokes (some 2 px strokes fall between sample points) and stays small.
        if let r { #expect(r[0] <= 78 && r[0] + r[2] >= 60 && r[1] <= 150 && r[1] + r[3] >= 130 && r[2] < 60 && r[3] < 40) }
    }

    @Test func cropRegionMapsCommandsBackToTheScreen() {
        // A frame cropped to an app window at (1044, 662) pt, 436 x 288 pt, 2x.
        let region = DisplayGeometry(id: 1, x: 1044, y: 662, widthPt: 436, heightPt: 288, scale: 2)
        let m = Mapping(shotW: 872, shotH: 576, display: region)
        let g = m.toGlobal(361, 220)
        #expect(abs(g.x - 1224.75) < 0.2 && abs(g.y - 772.25) < 0.2)
        let s = m.toShot(1224.75, 772.25)
        #expect(s?.x == 361 && s?.y == 220)
        #expect(m.toShot(10, 10) == nil)  // outside the crop
    }

    // MARK: Overlay math

    @Test func labelsMapToBuddyStates() {
        #expect(BuddyState(label: "Listening") == .listening)
        #expect(BuddyState(label: "Waiting for you") == .waiting)
        #expect(BuddyState(label: "Paused") == .paused)
        #expect(BuddyState(label: "whatever") == .idle)
    }

    @Test func confirmationCountsDownPausesOnHoverAndTimesOutToNo() {
        let m = BuddyModel()
        var answer: Bool?
        m.onConfirm = { _, ok in answer = ok }
        m.requestConfirm(id: "c1", summary: "Press Search", countdown: 3)
        let start = m.confirm!.start
        #expect(abs(m.confirm!.remaining(at: start + 1) - 2) < 0.01)
        var c = m.confirm!
        c.hoverStart = start + 1
        #expect(abs(c.remaining(at: start + 2.5) - 2) < 0.01)  // paused while hovered
        m.advance(pointer: .zero, now: start + 3.5)
        #expect(answer == false)  // time-out means no
        #expect(m.confirm == nil)
    }

    @Test func confirmWaitUsesTheShorterOfBrainAndSettings() {
        #expect(ClientSession.confirmWait(requested: 60, limit: 3) == 3)
        #expect(ClientSession.confirmWait(requested: 60, limit: 10) == 10)
        #expect(ClientSession.confirmWait(requested: 5, limit: 10) == 5)
        #expect(ClientSession.confirmWait(requested: .nan, limit: 3) == 3)
        #expect(ClientSession.confirmWait(requested: 60, limit: 0) == 10)
        var cfg = SessionConfig()
        cfg.confirmCountdown = 3
        #expect(ClientSession(config: cfg).confirmCountdown == 3)
    }

    @Test func leavingTheWaitingStateAnswersNoOnce() {
        let m = BuddyModel()
        var t = 100.0
        m.clock = { t }
        m.injectedReason = { nil }  // no input from StarDive in this test
        var answers: [(String, Bool)] = []
        m.onConfirm = { id, ok in answers.append((id, ok)) }
        m.requestConfirm(id: "c1", summary: "Press Send", countdown: 10)
        m.showError("Brain disconnected")
        #expect(m.confirm == nil)
        #expect(answers.count == 1 && answers[0].0 == "c1" && answers[0].1 == false)
        // A user answer is sent once, not followed by a second "no".
        m.requestConfirm(id: "c2", summary: "Press Send", countdown: 10)
        t += 1  // past the first half second
        m.answerConfirm(true, source: .click)
        #expect(answers.count == 2 && answers[1].0 == "c2" && answers[1].1 == true)
    }

    @Test func bubbleTypesOnThenFades() {
        let b = BuddyModel.Bubble(text: "Found Jev. One result.", style: .say, start: 10)
        #expect(b.visible(at: 0) == 0)
        #expect(b.visible(at: 9.98) == 0)
        #expect(b.visible(at: 10.1) < b.text.count)
        #expect(b.visible(at: 11.0) == b.text.count)
        #expect(b.opacity(at: 11.0) == 1)
        #expect(b.expired(at: 20))
    }

    @Test func keyboardLayoutResolvesNamedKeysToFixedCodes() {
        #expect(KeyboardLayout.shared.resolve("return") == 36)
        #expect(KeyboardLayout.shared.resolve("escape") == 53)
        // character keys resolve through the live layout to some code that types them
        if let a = KeyboardLayout.shared.resolve("a") { #expect(a < 128) }
    }

    @Test func keyboardLayoutResolvesShiftedAndOptionPunctuationOverKeypad() async {
        let shiftMod = UInt32((0x0200 >> 8) & 0xff)
        let optionMod = UInt32((0x0800 >> 8) & 0xff)
        let shiftFlag = Keys.modifierFlags["shift"]!
        let optionFlag = Keys.modifierFlags["option"]!
        let table = KeyboardLayout.buildTable { code, ucMod in
            switch (code, ucMod) {
            case (0, 0): return "a"
            case (10, 0): return "\\"
            case (29, 0): return "0"
            case (30, 0): return "+"
            case (26, shiftMod): return "/"
            case (29, shiftMod): return "="
            case (43, shiftMod): return ";"
            case (10, optionMod): return "`"
            case (30, optionMod): return "]"
            case (33, optionMod): return "["
            case (75, 0): return "/"
            case (81, 0): return "="
            default: return nil
            }
        }
        #expect(table["\\"] == KeyStroke(code: 10, flags: 0))
        #expect(table["+"] == KeyStroke(code: 30, flags: 0))
        #expect(table["="] == KeyStroke(code: 29, flags: shiftFlag))
        #expect(table["/"] == KeyStroke(code: 26, flags: shiftFlag))
        #expect(table[";"] == KeyStroke(code: 43, flags: shiftFlag))
        #expect(table["["] == KeyStroke(code: 33, flags: optionFlag))
        #expect(table["]"] == KeyStroke(code: 30, flags: optionFlag))
        #expect(table["`"] == KeyStroke(code: 10, flags: optionFlag))

        // The live table is built on the main thread (TIS asserts that).
        await MainActor.run { KeyboardLayout.shared.warmUp() }
        for ch in ["=", "+", "-", "[", "]", ";", "\\", "/", "`", "'", ",", "."] {
            let stroke = KeyboardLayout.shared.resolveStroke(ch)
            #expect(stroke != nil)
            if let stroke { #expect(stroke.code <= 50) }
        }
    }

    @Test func asciiFallbackReplacesKeypadButKeepsLocalizedMainKeys() {
        let shifted = KeyStroke(code: 29, flags: Keys.modifierFlags["shift"]!)
        let active = [".": KeyStroke(code: 65), "=": KeyStroke(code: 81), "a": KeyStroke(code: 12),
                      "_": KeyStroke(code: 94), "¥": KeyStroke(code: 95), "+": KeyStroke(code: 69)]
        let fallback = [".": KeyStroke(code: 47), "=": shifted, "a": KeyStroke(code: 0),
                        "_": KeyStroke(code: 27), "¥": KeyStroke(code: 4), "b": KeyStroke(code: 11)]
        let table = KeyboardLayout.mergingASCII(active, fallback: fallback)
        #expect(table["."] == fallback["."])
        #expect(table["="] == shifted)
        #expect(table["b"] == fallback["b"])
        for key in ["a", "_", "¥", "+"] {
            #expect(table[key] == active[key])
        }
    }

    @Test func keyboardLayoutResolvesFromBackgroundQueueWithoutCrash() async {
        await MainActor.run { KeyboardLayout.shared.warmUp() }
        let code: UInt16? = await withCheckedContinuation { c in
            DispatchQueue(label: "test.freefall.exec").async {
                c.resume(returning: KeyboardLayout.shared.resolve("a"))
            }
        }
        #expect(code != nil && code! < 128)
    }

    // MARK: Regression tests for axType duplicate insertion

    @Test func onlyUnavailableTextInputFallsBackToProcessKeys() {
        for writable in [false, true] {
            let poster = RecordingPoster()
            let ex = Executor(mode: .background, poster: poster)
            ex.lastPID = 2147483647
            ex.axTypeSettleTimeout = 0
            var attempts = 0
            let field = Executor.AXTextField(readValue: { "" }, isSettable: { _ in writable },
                                            set: { _, _ in attempts += 1; return true })
            let out = ex.typeIntoElement("苹果", pid: 2147483647, mapping: nil, focus: { true },
                                         axInsert: { ex.axType("苹果", field: field, planned: []) },
                                         clickCenter: { Issue.record("unexpected click"); return Executor.axFocusFailed })
            if writable {
                #expect(out.error == "insertion_unverified" && attempts == 1 && poster.log.isEmpty)
            } else {
                #expect(out.ok && out.via == "pid-events" && attempts == 0)
                #expect(poster.log.compactMap { $0.0.text } == ["苹果"])
                #expect(poster.log.allSatisfy { $0.1 == .process(2147483647) })
            }
        }
    }

    @Test func axTypeNeedsAnInitialValueToConfirmASelectionInsert() {
        // A field can accept the setter without changing "10". Its existing "0" proves nothing.
        let samples: [(before: String?, after: String)] = [(nil, "10"), (nil, "0"), ("", "0")]
        for (before, after) in samples {
            let poster = RecordingPoster()
            let ex = Executor(mode: .background, poster: poster)
            ex.lastPID = 2147483647
            ex.axTypeSettleTimeout = 0
            var writes: [String] = []
            let field = Executor.AXTextField(
                readValue: { writes.isEmpty ? before : after },
                isSettable: { $0 == kAXSelectedTextAttribute || $0 == kAXValueAttribute },
                set: { attribute, _ in writes.append(attribute); return true }
            )
            let out = ex.typeIntoElement("0", pid: 2147483647, mapping: nil, focus: { true },
                                         axInsert: { ex.axType("0", field: field, planned: []) },
                                         clickCenter: { Issue.record("unexpected click"); return Executor.axFocusFailed })
            #expect(writes == [kAXSelectedTextAttribute])
            #expect(poster.log.isEmpty && out.via == "ax-insert")
            if before == nil {
                #expect(!out.ok && out.error == "insertion_unverified")
                #expect(out.observed["value"] == nil)
            } else {
                #expect(out.ok && out.observed["value"] == "0")
            }
        }
    }

    @Test func valueOnlyEditorKeepsTheCaretAndSelectionForKeyFallback() {
        let ex = Executor(mode: .background, poster: RecordingPoster())
        var field = Executor.AXTextField(readValue: { "前后" }, isSettable: { $0 == kAXValueAttribute },
                                         set: { _, _ in Issue.record("unexpected append"); return false })
        for range in [NSRange(location: 1, length: 0), NSRange(location: 1, length: 1)] {
            field.readRange = { range }
            #expect(ex.axType("中", field: field, planned: []) == nil)
        }
    }

    @Test func axTypeWaitsForAsyncChromiumSelectedTextInsteadOfDuplicating() {
        // Electron/Chromium `contenteditable` starts with `"\n"` and applies
        // `kAXSelectedTextAttribute` asynchronously across renderer IPC.
        // Without settling, `axType` saw stale `"\n"`, called `kAXValueAttribute`,
        // returned nil, and fell back to `pid-events`, inserting the text twice.
        let ex = Executor(mode: .background, poster: RecordingPoster())
        ex.axTypeSettleTimeout = 0.05
        var sleeps = 0
        ex.axTypeSleep = { _ in sleeps += 1 }

        var readsAfterSet = 0
        var setCalls: [(String, String)] = []
        let phrase = "Push-to-talk is working now."
        let field = Executor.AXTextField(
            readValue: {
                if setCalls.isEmpty { return "\n" }
                readsAfterSet += 1
                // Stale for the first 2 reads, then updated by renderer IPC.
                return readsAfterSet >= 3 ? "\(phrase)\n" : "\n"
            },
            isSettable: { $0 == kAXSelectedTextAttribute || $0 == kAXValueAttribute },
            set: { attr, value in
                setCalls.append((attr, value))
                return true
            }
        )

        let out = ex.axType(phrase, field: field, planned: [])
        #expect(out?.ok == true)
        #expect(out?.via == "ax-insert")
        #expect(setCalls.count == 1 && setCalls[0].0 == kAXSelectedTextAttribute)
        #expect(sleeps == 2)
    }

    @Test func axTypeAcceptsNormalizedContentEditableAXValue() {
        // When `AXSelectedText` is unsupported and `before` is the empty-block
        // sentinel `"\n"`, drop the sentinel instead of writing `"\n" + text`,
        // and accept normalized `text + "\n"` after settling instead of falling
        // through to `pid-events` and duplicating the text.
        let ex = Executor(mode: .background, poster: RecordingPoster())
        ex.axTypeSettleTimeout = 0.05
        ex.axTypeSleep = { _ in }

        var readsAfterSet = 0
        var setCalls: [(String, String)] = []
        let phrase = "Hello from dictation."
        let field = Executor.AXTextField(
            readValue: {
                if setCalls.isEmpty { return "\n" }
                readsAfterSet += 1
                return readsAfterSet >= 2 ? "\(phrase)\n" : "\n"
            },
            isSettable: { $0 == kAXValueAttribute },
            set: { attr, value in
                setCalls.append((attr, value))
                return true
            }
        )

        let out = ex.axType(phrase, field: field, planned: [])
        #expect(out?.ok == true)
        #expect(out?.via == "ax-value")
        #expect(setCalls.count == 1 && setCalls[0].0 == kAXValueAttribute)
        #expect(setCalls[0].1 == phrase)

        // Preserve real multi-line prefixes (non-empty draft ending in newline).
        var multiWritten: String?
        let multiField = Executor.AXTextField(
            readValue: { multiWritten ?? "line 1\n" },
            isSettable: { $0 == kAXValueAttribute },
            set: { _, value in multiWritten = value; return true }
        )
        let multiOut = ex.axType("line 2", field: multiField, planned: [])
        #expect(multiOut?.ok == true && multiOut?.via == "ax-value")
        #expect(multiWritten == "line 1\nline 2")
    }

    @Test func axTypeAcceptsNBSPNormalizationAndSecureFieldsWithoutFallback() {
        let ex = Executor(mode: .background, poster: RecordingPoster())
        ex.axTypeSettleTimeout = 0.03
        ex.axTypeSleep = { _ in }

        // Contenteditable normalizing spaces to NBSP (U+00A0).
        var wrote = false
        let nbspField = Executor.AXTextField(
            readValue: { wrote ? "hello\u{00A0}world\n" : "\n" },
            isSettable: { $0 == kAXSelectedTextAttribute },
            set: { _, _ in wrote = true; return true }
        )
        let nbspOut = ex.axType("hello world", field: nbspField, planned: [])
        #expect(nbspOut?.ok == true && nbspOut?.via == "ax-insert")

        // Secure field never returns plaintext in AXValue; must not fall back and double-type.
        var secureSets = 0
        let secureField = Executor.AXTextField(
            isSecure: true,
            readValue: { "" },
            isSettable: { $0 == kAXSelectedTextAttribute || $0 == kAXValueAttribute },
            set: { _, _ in secureSets += 1; return true }
        )
        let secureOut = ex.axType("secret", field: secureField, planned: [])
        #expect(secureOut?.ok == true && secureOut?.via == "ax-insert")
        #expect(secureOut?.observed["value"] == nil)
        #expect(secureSets == 1)

        // A delayed success and an ignored write look identical at the deadline.
        var noopSets = 0
        let noopField = Executor.AXTextField(
            readValue: { "" },
            isSettable: { $0 == kAXSelectedTextAttribute || $0 == kAXValueAttribute },
            set: { _, _ in noopSets += 1; return true }
        )
        #expect(ex.axType("hello", field: noopField, planned: [])?.error == "insertion_unverified")
        #expect(noopSets == 1)
    }

    @Test func axTypeChecksTheWholeDraftButReportsOnlyItsSummary() {
        let ex = Executor(mode: .background, poster: RecordingPoster())
        ex.axTypeSettleTimeout = 0
        let draft = String(repeating: "文", count: 220)
        for attribute in [kAXSelectedTextAttribute, kAXValueAttribute] {
            var stored = draft
            let field = Executor.AXTextField(
                readValue: { stored },
                isSettable: { $0 == attribute },
                set: { name, value in
                    stored = name == kAXSelectedTextAttribute ? stored + value : value
                    return true
                }
            )
            let out = ex.axType("追加", field: field, planned: [])
            #expect(out?.ok == true && stored == draft + "追加")
            #expect(out?.observed["value"] == String(draft.prefix(200)))
        }
    }

    @Test func axTypeRequiresCountIncreaseWhenAppendingDuplicateTextViaAXValue() {
        let ex = Executor(mode: .background, poster: RecordingPoster())
        ex.axTypeSettleTimeout = 0.02
        ex.axTypeSleep = { _ in }

        // Field already contains "hello"; if AXValue stays "hello!" without adding a second "hello", do not falsely accept.
        var changed = false
        let field = Executor.AXTextField(
            readValue: { changed ? "hello!" : "hello" },
            isSettable: { $0 == kAXValueAttribute },
            set: { _, _ in changed = true; return true }
        )
        #expect(ex.axType("hello", field: field, planned: [])?.error == "insertion_unverified")

        // When it truly appends a second "hello", accept it.
        var appended = false
        let okField = Executor.AXTextField(
            readValue: { appended ? "hellohello" : "hello" },
            isSettable: { $0 == kAXValueAttribute },
            set: { _, _ in appended = true; return true }
        )
        let out = ex.axType("hello", field: okField, planned: [])
        #expect(out?.ok == true && out?.via == "ax-value")
    }
}

extension ClientTests {
    @Test func wholeScreenCloseNeedsObservedRecipient() {
        for chord in ["press cmd+q", "press rightcmd+w", "press cmd+shift+w"] {
            for pid in [getpid(), 42] {
                let poster = RecordingPoster()
                let e = Executor(mode: .drive, poster: poster)
                e.frontmostPID = { pid }
                let out = e.execute(line(chord), mapping: nil)
                #expect(!out.ok)
                #expect(poster.log.isEmpty)
            }
        }
    }

    static func quitWindow(_ pid: pid_t) -> Executor.QuitWindow {
        .standard(.init(pid: pid, element: AXUIElementCreateApplication(pid)))
    }

    // The first exit check follows the inter-tap wait. Model that instant
    // independently of how long the test runner was descheduled.
    private struct QuitTestClock {
        private let nanos = OSAllocatedUnfairLock(initialState: UInt64(0))
        var clock: SessionClock { SessionClock(uptimeNanos: { nanos.withLock { $0 } }) }
        func afterFirstTap(milliseconds: UInt64 = 120) {
            nanos.withLock { $0 = milliseconds * 1_000_000 }
        }
    }

    @Test(arguments: ["cmd", "rightcmd"])
    func quitDoubleTapStaysOnTheSameProcess(_ modifier: String) {
        let time = QuitTestClock()
        let (e, poster) = executor(.drive, clock: time.clock)
        e.quitWindow = Self.quitWindow
        let target = Self.testTarget
        e.hasExited = { process in
            time.afterFirstTap()
            return process == target && poster.log.count == 6
        }
        e.quitSettleTimeout = 0
        let out = e.execute(line("press \(modifier)+q"), mapping: nil,
                            frameRecipient: target)
        #expect(out.ok && out.observed["quit"] == "exited")
        #expect(poster.log.compactMap { $0.0.key } == [modifier, "q", "q", "q", "q", modifier])
        #expect(poster.log.map { $0.0.kind } == [.keyDown, .keyDown, .keyUp, .keyDown, .keyUp, .keyUp])
        #expect(poster.log.filter { $0.0.key == "q" }.allSatisfy { $0.0.flags == Keys.flags(for: ["cmd"]) })
        #expect(poster.log.filter { $0.0.kind == .keyDown && $0.0.key == "q" }.count == 2)
        #expect(poster.log.allSatisfy { $0.1 == .process(42) } && e.held.isEmpty)
    }

    @Test(arguments: [120, 599])
    func quitOnStableWindowWithoutExitProofStopsAfterTwoTaps(_ elapsedMs: UInt64) {
        let time = QuitTestClock()
        let (e, poster) = executor(.drive, clock: time.clock)
        e.quitWindow = Self.quitWindow
        e.quitSettleTimeout = 0
        e.hasExited = { _ in
            time.afterFirstTap(milliseconds: elapsedMs)
            return false
        }
        let out = e.execute(line("press cmd+q"), mapping: nil, frameRecipient: Self.testTarget)
        #expect(out.error == "effect_unknown" && out.observed["posted"] == "6")
        #expect(poster.log.filter { $0.0.key == "q" && $0.0.kind == .keyDown }.count == 2)
        #expect(e.held.isEmpty)
    }

    @Test(arguments: ["exit", "dialog", "timeout", "expired", "window", "cancel", "reused", "focus", "veto", "betweenKeys"])
    func quitStopsBeforeSecondQ(_ reason: String) {
        let time = QuitTestClock()
        let (e, poster) = executor(.drive, clock: time.clock)
        e.quitSettleTimeout = 0
        e.hasExited = { _ in
            time.afterFirstTap(milliseconds: reason == "expired" ? 600 : 120)
            return reason == "exit" && poster.log.count >= 3
        }
        e.targetAlive = { _ in reason != "reused" || poster.log.count < 3 }
        var front: pid_t = 42
        e.frontmostPID = { reason == "focus" && poster.log.count >= 3 ? 43 : front }
        e.quitWindow = { [unowned e] pid in
            if poster.log.count >= 3 {
                if poster.log.count == 3 {
                    #expect(e.held.keys == ["cmd"])
                }
                if reason == "timeout" { return .unavailable }
                if reason == "window" {
                    return .standard(.init(pid: pid, element: AXUIElementCreateSystemWide()))
                }
                if reason == "cancel" { e.cancel() }
                if reason == "dialog" { return .blocked }
                if reason == "betweenKeys" { front = 43 }
            }
            return Self.quitWindow(pid)
        }
        let out = e.execute(line("press cmd+q"), mapping: nil, frameRecipient: Self.testTarget, preDispatchCheck: {
            reason == "veto" && poster.log.count >= 3 ? "stale_target" : nil
        })
        #expect(out.ok == (reason == "exit" || reason == "dialog"))
        if reason == "dialog" {
            #expect(out.observed["quit"] == "dialog_shown")
        } else if reason == "exit" {
            #expect(out.observed["quit"] == "exited")
        } else {
            #expect(out.error == "effect_unknown")
        }
        #expect(poster.log.compactMap { $0.0.key } == ["cmd", "q", "q", "cmd"])
        #expect(poster.log.last?.0.kind == .keyUp)
        #expect(e.held.isEmpty && poster.log.allSatisfy { $0.1 == .process(42) })
    }

    @Test func quitSecondPressFailureReleasesOnlyTheOriginalModifier() {
        final class Intercepted: EventPoster {
            var sent = [OSEvent]()
            var attempts = 0
            func post(_ e: OSEvent, to target: PostTarget) throws {
                #expect(target == .process(42))
                if e.key == "q", e.kind == .keyDown {
                    attempts += 1
                    if attempts == 2 { throw PostError.noPostAccess }
                }
                sent.append(e)
            }
        }
        let poster = Intercepted()
        let time = QuitTestClock()
        let e = Executor(mode: .drive, poster: poster, clock: time.clock)
        let target = ProcessIdentity(pid: 42, startSec: 1, startUsec: 0)
        e.frontmostPID = { 42 }
        e.targetAlive = { $0 == target }
        e.hasExited = { _ in
            time.afterFirstTap()
            return false
        }
        e.quitSettleTimeout = 0
        e.quitWindow = Self.quitWindow
        let out = e.execute(line("press cmd+q"), mapping: nil, frameRecipient: target)
        #expect(!out.ok && out.error == "effect_unknown" && out.via == "pid-events")
        #expect(poster.attempts == 2 && e.held.isEmpty)
        #expect(poster.sent.compactMap { $0.key } == ["cmd", "q", "q", "cmd"])
        #expect(poster.sent.last?.kind == .keyUp && poster.sent.last?.flags == 0)
    }

    @Test func quitNeverDoublesOtherShortcutsOrBackgroundInput() {
        for (mode, chord) in [(InputMode.background, "press cmd+q"), (.drive, "press cmd+w"),
                              (.drive, "press cmd+option+q")] {
            let (e, poster) = executor(mode)
            e.lastPID = 42
            e.quitWindow = { _ in Issue.record("Unexpected quit gesture"); return .unavailable }
            e.quitSettleTimeout = 0
            e.hasExited = { _ in false }
            _ = e.execute(line(chord), mapping: nil, frameRecipient: Self.testTarget)
            #expect(poster.log.filter { $0.0.kind == .keyDown && $0.0.key == "cmd" }.count == 1)
        }
    }

    @Test func quitWithoutExitProofIsUnknown() {
        let (e, poster) = executor(.drive)
        e.quitWindow = { _ in .unavailable }
        e.hasExited = { _ in false }
        e.quitSettleTimeout = 0
        let out = e.execute(line("press cmd+q"), mapping: nil, frameRecipient: Self.testTarget)
        #expect(!out.ok && out.error == "effect_unknown")
        #expect(poster.log.filter { $0.0.kind == .keyDown && $0.0.key == "q" }.count == 1)
    }

    @Test func closeRejectsSelfDriftAndReusedPID() {
        let (e, poster) = executor(.drive)
        let own = ProcessIdentity(pid: getpid(), startSec: 1, startUsec: 0)
        let target = ProcessIdentity(pid: 42, startSec: 1, startUsec: 0)
        for (frame, front, alive) in [(own, own.pid, true), (target, 43, true), (target, 42, false)] {
            e.frontmostPID = { front }
            e.targetAlive = { _ in alive }
            let out = e.execute(line("press cmd+q"), mapping: nil, frameRecipient: frame)
            #expect(!out.ok && out.via == "none")
        }
        #expect(poster.log.isEmpty)
    }

    @Test func closeStopsBetweenModifierAndMainKey() {
        let (e, poster) = executor(.drive)
        e.frontmostPID = { poster.log.isEmpty ? 42 : 43 }
        let out = e.execute(line("press cmd+w"), mapping: nil, frameRecipient: Self.testTarget)
        #expect(!out.ok && e.held.isEmpty)
        #expect(poster.log.map { $0.0.kind } == [.keyDown, .keyUp])
        #expect(poster.log.allSatisfy { $0.0.key == "cmd" && $0.1 == .process(42) })
    }

    @Test func quitChecksExactInstanceWithoutReplaying() {
        for mode in [InputMode.drive, .background] {
            let (e, poster) = executor(mode)
            e.quitWindow = { _ in .unavailable }
            let target = Self.testTarget
            e.lastPID = 42
            var reads = 0
            e.hasExited = { instance in
                #expect(instance == target)
                reads += 1
                return reads == 2
            }
            let out = e.execute(line("press rightcmd+q"), mapping: nil, frameRecipient: target)
            #expect(out.ok && out.observed["quit"] == "exited")
            #expect(poster.log.count == 4 && poster.log.allSatisfy { $0.1 == .process(42) })
        }
    }
}

extension ClientTests {
    @Test func appShortcutCannotLandOnAssistant() {
        let (e, poster) = executor(.drive)
        e.frontmostPID = { getpid() }
        let out = e.execute(line("press cmd+v"), mapping: nil, frameRecipient: Self.testTarget)
        #expect(!out.ok)
        #expect(poster.log.isEmpty)
    }
}
