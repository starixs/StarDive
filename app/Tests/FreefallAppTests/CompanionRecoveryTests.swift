import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore
@testable import FreefallApp

/// After a lost connection the companion recovers by itself: it says so in a
/// few words (40 characters at most), the card has the whole reason, it
/// retries on its own and says when it is back or when it gave up. No socket
/// opens here: sessions are never started and the brain never runs.
@MainActor
struct CompanionRecoveryTests {
    /// An app whose brain "fails to start" on every retry, with retries run
    /// at once instead of after their delay.
    func app() -> (AppState, () -> Int, () -> [Double]) {
        let state = onboardingState()
        state.autoStartBrain = true
        state.brainURL = "ws://127.0.0.1:8765/v1/session"
        var starts = 0
        var delays: [Double] = []
        state.ensureBrain = { _, done in
            starts += 1
            done(.failed("The brain could not start."))
        }
        state.scheduleReconnect = { delay, work in
            delays.append(delay)
            work.perform()
        }
        return (state, { starts }, { delays })
    }

    /// A session that is wired like a real one (including overlay) but never started.
    func session(_ state: AppState) -> ClientSession {
        let s = ClientSession(config: SessionConfig(), overlay: state.overlay)
        state.session = s
        state.wire(s)
        return s
    }

    @Test func aLostConnectionRetriesByItselfThenSaysItGaveUp() {
        let (state, starts, delays) = app()
        let s = session(state)
        state.status = .connected
        state.overlay.model.set(state: .working, text: "Working")

        s.events.disconnected("The network connection was lost.")

        // Every try ran on its own, backing off, and then it stopped.
        #expect(starts() == 5)
        #expect(delays() == [0.5, 1, 2, 4, 8])
        #expect(state.reconnectAttempt == 0)
        // The companion says it plainly and within its limit; the card has the reason.
        #expect(state.overlay.model.state == .error)
        #expect(state.overlay.model.labelText == tr("无法连接运行服务", "Can't reach the desktop service"))
        #expect(state.answerIsProblem)
        #expect(state.answer?.contains(tr("尝试 5 次后", "after 5 tries")) == true)
        if !SeedLanguage.chinese {
            #expect(state.answer?.contains("The brain could not start.") == true)
        }
    }

    @Test func comingBackSaysSo() {
        let (state, _, _) = app()
        state.ensureBrain = { _, _ in }  // the retry is still connecting
        let s = session(state)
        state.status = .connected
        s.events.disconnected("The network connection was lost.")
        #expect(state.reconnectAttempt == 1)
        #expect(state.overlay.model.labelText == tr("连接已断开，正在重连", "Lost the brain. Reconnecting"))
        #expect(state.answer?.contains(tr("正在自动重连", "The network connection was lost.")) == true)

        let back = session(state)  // the retry's session opens
        back.events.connected(SessionCreated(session: "s2"))
        #expect(state.status == .connected && state.reconnectAttempt == 0)
        #expect(state.overlay.model.state == .done && state.overlay.model.labelText == tr("已重新连接", "Back online"))
        #expect(state.answerIsProblem && state.answer?.contains(tr("已重新连接到桌面服务", "connected to the brain again")) == true)
    }

    @Test func aSessionRefusedBeforeItOpenedDoesNotLoop() {
        let (state, starts, _) = app()
        let s = session(state)
        state.status = .connecting  // never connected
        s.events.disconnected("Drive requires Input Monitoring")
        #expect(starts() == 0 && state.reconnectAttempt == 0)
        #expect(state.status == .unreachable("Drive requires Input Monitoring"))
    }

    @Test func aSessionClosedOnPurposeDoesNotRecover() {
        let (state, starts, _) = app()
        let old = session(state)
        state.status = .connected
        _ = session(state)  // replaced (a reconnect for a mode change)
        old.events.disconnected("closed (1000)")
        #expect(starts() == 0 && state.reconnectAttempt == 0 && state.status == .connected)
    }

    @Test func aLongErrorFitsTheCompanionAndTheCardHasItAll() throws {
        let (state, _, _) = app()
        let s = session(state)
        state.showAnswer("The invoice total is 120 EUR.")
        #expect(!state.answerIsProblem)
        let message = "Task failed: ProviderError: HTTP 429 from api.example.com: rate limit reached for requests per minute"
        s.handle(try Envelope(type: EventType.error, ts: 0, data: JSONValue.from(ErrorEvent(code: "task", message: message, terminal: true, category: "network"))))
        #expect(state.answerIsProblem)
        #expect(state.answer == message)
        // A short terminal error also surfaces in Corner Answer without length-based suppression (CAP-UX-02).
        state.showAnswer("The invoice total is 120 EUR.")
        s.handle(try Envelope(type: EventType.error, ts: 0, data: JSONValue.from(ErrorEvent(code: "audio_empty", message: "No audio: hold the talk keys", terminal: true, category: "voice"))))
        #expect(state.answer == "No audio: hold the talk keys" && state.answerIsProblem)
        #expect(state.problemSettingsPane == .voice)
    }
}

extension CompanionRecoveryTests {
    @Test func terminalErrorsSurfaceConsistentlyRegardlessOfWordingAndNonTerminalStaysSilent() throws {
        let (state, _, _) = app()
        let s = session(state)

        // 1. Non-terminal step/retry error stays completely silent in Corner Answer and Island.
        s.handle(try Envelope(
            type: EventType.error,
            ts: 1,
            data: JSONValue.from(ErrorEvent(code: "task", message: "Step 1 failed, retrying folder", terminal: false, task_id: "1", category: "task"))
        ))
        #expect(!state.answerIsProblem && state.answer == nil)
        #expect(state.overlay.model.state != .error)

        // 2. Legacy unflagged error during an active task is buffered without flashing Island `.error`
        //    or poisoning `barDetail`, and clears silently if the task succeeds.
        state.status = .connected
        state.brainSession = "s1"
        state.barDetail = "Working smoothly"
        s.handle(try Envelope(
            type: EventType.taskUpdated,
            ts: 1.5,
            data: JSONValue.from(TaskUpdated(taskID: "2", state: "active", title: "Open app", origin: "user"))
        ))
        s.handle(try Envelope(
            type: EventType.error,
            ts: 2,
            data: JSONValue.from(ErrorEvent(code: "task", message: "Transient step hiccup"))
        ))
        #expect(!state.answerIsProblem && state.answer == nil)
        #expect(state.overlay.model.state != .error)
        #expect(state.barDetail == "Working smoothly")
        s.handle(try Envelope(
            type: EventType.taskUpdated,
            ts: 2.5,
            data: JSONValue.from(TaskUpdated(taskID: "2", state: "done", title: "Open app", origin: "user"))
        ))
        #expect(!state.answerIsProblem && state.answer == nil)
        #expect(state.overlay.model.state == .done)
        #expect(state.barDetail == "Working smoothly")

        // 3. Legacy unflagged error during an active task flushes to Corner Answer when task stops,
        //    while mismatched task_id errors from an older task are ignored completely.
        s.handle(try Envelope(
            type: EventType.taskUpdated,
            ts: 2.8,
            data: JSONValue.from(TaskUpdated(taskID: "3", state: "active", title: "Delete file", origin: "user"))
        ))
        s.handle(try Envelope(
            type: EventType.error,
            ts: 2.9,
            data: JSONValue.from(ErrorEvent(code: "task", message: "Stale error from task 2", terminal: true, task_id: "2", category: "task"))
        ))
        #expect(!state.answerIsProblem && state.answer == nil)
        #expect(state.overlay.model.state != .error)
        s.handle(try Envelope(
            type: EventType.error,
            ts: 3,
            data: JSONValue.from(ErrorEvent(code: "task", message: "Target vanished", task_id: "3"))
        ))
        #expect(!state.answerIsProblem)
        #expect(state.overlay.model.state != .error)
        s.handle(try Envelope(
            type: EventType.taskUpdated,
            ts: 3.5,
            data: JSONValue.from(TaskUpdated(taskID: "3", state: "stopped", title: "Delete file", origin: "user"))
        ))
        #expect(state.answerIsProblem && state.answer == "Target vanished")
        #expect(state.overlay.model.state == .error)

        // 4. Same error code with folder/command/widget wording yields identical Corner Answer display (no prose hijacking).
        for (code, message) in [
            ("unverified", "Task ended without verification: Could not verify the folder transition after the gesture."),
            ("unverified", "Widget transition could not be confirmed."),
            ("stopped", "Task stopped: command failed or denied"),
            ("stopped", "当前任务已停止。"),
            ("voice_task", "本次请求未提交，请核对当前任务。"),
        ] {
            state.answer = nil
            state.answerIsProblem = false
            try s.handle(Envelope(
                type: EventType.error,
                ts: 4,
                data: JSONValue.from(ErrorEvent(code: code, message: message, terminal: true))
            ))
            #expect(state.answerIsProblem, "\(code): terminal error must surface in Corner Answer")
            #expect(state.answer == message, "\(code): non-empty brain message must pass through verbatim")
        }

        // 5. Structured category drives Settings pane routing regardless of prose wording or language.
        state.answer = nil
        state.answerIsProblem = false
        try s.handle(Envelope(
            type: EventType.error,
            ts: 5,
            data: JSONValue.from(ErrorEvent(code: "task", message: "Opaque failure XYZ", terminal: true, category: "permission"))
        ))
        #expect(state.answerIsProblem && state.answer == "Opaque failure XYZ")
        #expect(state.problemSettingsPane == .privacy)
    }
}

extension CompanionRecoveryTests {
    @Test func directoryChoicesReachOnlyTheLocalIslandOnce() {
        let (state, _, _) = app()
        state.onboarded = true
        state.status = .connected
        let s = session(state)
        let island = IslandSession(state: state)
        let hint = "可以说「打开北区里的归档文件夹」或「打开南区里的归档文件夹」。"
        let generic = "找到多个匹配项，请指出要操作的窗口或文件夹。"
        var ordinary = [String]()
        s.events.say = { ordinary.append($0) }
        state.brainSession = "fixture"
        state.taskUpdated(TaskUpdated(taskID: "1", state: "active", title: "打开归档文件夹", origin: "user"))
        s.directoryHint = hint
        s.say(generic)
        state.taskUpdated(TaskUpdated(taskID: "1", state: "done", title: "打开归档文件夹", origin: "user", needsInput: true))
        island.refresh()
        #expect(state.answer == hint)
        #expect(island.phase == .reply)
        #expect(ordinary.isEmpty)
        s.say(generic)
        #expect(ordinary == [generic])
        s.directoryHint = hint
        s.say("其他回答")
        s.say(generic)
        #expect(ordinary == [generic, "其他回答", generic])
        let near = "有读音相近的文件夹「归档」，请确认名称。"
        s.directoryHint = near
        s.say("没有找到匹配的可见文件夹，请确认名称并显示目录列表。")
        #expect(state.answer == near)
        #expect(!ordinary.contains(near))
        _ = session(state)
        s.directoryHint = hint
        s.say(generic)
        #expect(state.answer == near)
    }
}

extension CompanionRecoveryTests {
    @Test(arguments: ["stopped", "unverified"])
    func terminalProblemSurvivesRestAndDismissalClearsItsDetail(_ code: String) throws {
        let (state, _, _) = app()
        state.onboarded = true
        state.quietSessions = true
        state.tasks = []
        state.brainSession = "fixture"
        state.status = .connected
        state.provider = Doubao.name
        state.stardiveForArk = true
        state.overlay.model.announceStatus = { _, _ in }
        let client = session(state)
        // Only explicit terminal events in this test. Keep task state in memory.
        // Legacy error buffering needs the real task callback in the existing recovery suite.
        client.events.task = { [weak state] update in
            guard let state else { return }
            TaskBook.update(update, session: "fixture", mode: "drive", in: &state.tasks)
            state.progress(update.state == "active" ? .thinking : .idle)
        }
        let island = IslandSession(state: state)
        func task(_ id: String, _ status: String, at time: Double) throws {
            let update = TaskUpdated(taskID: id, state: status, title: "Fixture", origin: "user")
            client.handle(Envelope(type: EventType.taskUpdated, ts: time, data: try JSONValue.from(update)))
        }
        func resting(_ ts: Double) {
            client.handle(Envelope(type: EventType.labelUpdated, ts: ts, data: ["label": "Listening"]))
        }
        try task("1", "active", at: 1)
        client.handle(Envelope(type: EventType.labelUpdated, ts: 2, data: ["label": "Thinking"]))
        island.refresh()
        #expect(island.phase == .processing)
        let message = code == "stopped" ? "Task stopped: command failed or denied"
            : "Task ended without verification: No new screen frame after the input."
        let failure = ErrorEvent(code: code, message: message, terminal: true, task_id: "1", category: "task")
        client.handle(Envelope(type: EventType.error, ts: 3, data: try JSONValue.from(failure)))
        let revision = state.answerRevision
        #expect(!state.barDetail.isEmpty && state.answerIsProblem)
        try task("1", "stopped", at: 4)
        resting(5)
        island.refresh()
        let card = try #require(island.corner)
        #expect(card.phase == .problem && card.content == .text(message))
        #expect(card.revision == revision && state.answer == message)
        #expect(island.armedTimeout == nil)
        #expect(!state.live && !state.listening && state.pendingText.isEmpty)
        island.closeCorner()
        resting(6)
        island.refresh()
        #expect(island.corner == nil && !state.answerIsProblem && state.answer == nil)
        try task("2", "active", at: 7)
        client.handle(Envelope(type: EventType.labelUpdated, ts: 8, data: ["label": "Thinking"]))
        island.refresh()
        #expect(island.phase == .processing && island.content == nil)
        #expect(state.barDetail.isEmpty)
    }

    @Test(arguments: ["short", "long", "different"])
    func dismissingATerminalProblemKeepsAnyLaterDetail(_ replacement: String) {
        let (state, _, _) = app()
        state.onboarded = true
        state.quietSessions = true
        state.provider = Doubao.name
        state.overlay.model.announceStatus = { _, _ in }
        let client = session(state)
        let body = replacement == "short" ? "Request rejected."
            : "Task ended without verification: No new screen frame after the input."
        client.events.error(ErrorEvent(code: "unverified", message: body, terminal: true, category: "task"))
        #expect(state.answerIsProblem && state.answer == body && !state.barDetail.isEmpty)
        #expect((state.barDetail == body) == (replacement == "short"))
        let later = replacement == "different" ? "Current task state" : state.barDetail
        state.barDetail = later
        state.dismissProblemNotice()
        #expect(state.barDetail == later && state.answer == nil && !state.answerIsProblem)
    }
}
