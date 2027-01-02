import AppKit
import Foundation
@testable import FreefallClient
import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

@MainActor
struct ContinuityTests {
    @Test func failedOrStoppedTaskSupportsOneClickRetryUntilCleared() {
        let state = onboardingState()
        state.quietSessions = true
        state.status = .connected
        let session = ClientSession(config: SessionConfig())
        state.session = session
        state.wire(session)
        state.brainSession = "s1"

        // Simulate an active user task that stops unexpectedly (timeout/error).
        state.taskUpdated(TaskUpdated(taskID: "1", state: "active", title: "导出 PDF", notes: nil, origin: "user"))
        state.taskUpdated(TaskUpdated(taskID: "1", state: "stopped", title: "导出 PDF", notes: ["Timed out"], origin: "user"))

        #expect(state.lastFailedRequest == "导出 PDF")
        #expect(state.canRetryLastRequest)

        // Explicit stop clears the retry target so it cannot be triggered accidentally.
        state.stop()
        #expect(state.lastFailedRequest == nil)
        #expect(!state.canRetryLastRequest)

        // failPending records the unsent user request for one-click retry once back online.
        state.pendingText = [PendingText(text: "整理会议纪要")]
        state.failPending("Connection dropped")
        #expect(state.lastFailedRequest == "整理会议纪要")
    }

    @Test func questionReplySuppressesIslandAutoDismissTimeout() {
        _ = NSApplication.shared
        let state = onboardingState()
        state.onboarded = true
        state.status = .connected
        state.brainSession = "s1"
        let island = IslandSession(state: state)

        // Active task ends with needs_input=true -> turnProgress == .question
        state.taskUpdated(TaskUpdated(taskID: "1", state: "active", title: "发送邮件", notes: nil, origin: "user"))
        state.taskUpdated(TaskUpdated(taskID: "1", state: "done", title: "发送邮件", notes: ["发给哪一位？"], origin: "user", needsInput: true))
        state.showAnswer("发给哪一位？")
        island.refresh()

        #expect(island.phase == .reply)
        #expect(state.turnProgress == .question)
        #expect(island.isTimeoutSuppressed)

        // Ordinary completed reply does not suppress timeout.
        state.taskUpdated(TaskUpdated(taskID: "2", state: "active", title: "查看日程", notes: nil, origin: "user"))
        state.taskUpdated(TaskUpdated(taskID: "2", state: "done", title: "查看日程", notes: ["今天有两场会"], origin: "user", needsInput: false))
        state.showAnswer("今天有两场会")
        island.refresh()

        #expect(island.phase == .reply)
        #expect(state.turnProgress == .done)
        #expect(!island.isTimeoutSuppressed)
    }

    @Test func appStateMemoryAddAndRemoveUpdatesContext() throws {
        let dir = FileManager.default.temporaryDirectory
            .appendingPathComponent("stardive-app-memory-\(UUID().uuidString)")
            .appendingPathComponent("mem")
        defer { try? FileManager.default.removeItem(at: dir.deletingLastPathComponent()) }
        let store = MemoryStore(directory: dir)
        let state = AppState(store: UserDefaults(suiteName: "com.starixs.StarDive.test.\(UUID().uuidString)")!, memory: store)
        state.companion.memoryEnabled = true

        #expect(state.addMemoryPreference("记住我用飞书"))
        #expect(state.memoryContext.contains("我用飞书"))

        let id = try #require(state.memory.contents.preferences.first?.id)
        state.removeMemoryPreference(id: id)
        #expect(state.memoryContext.isEmpty)
    }

    @Test func stardiveDisambiguationOptionsSupportVoiceFirstAndIdempotentClick() throws {
        _ = NSApplication.shared
        let state = onboardingState()
        state.onboarded = true
        state.quietSessions = true
        state.status = .connected
        state.provider = Doubao.name
        state.stardiveForArk = true
        state.consent.accept(state.recipients(includeLive: true))
        state.live = true
        state.liveReady = true
        let client = ClientSession(config: SessionConfig(), overlay: state.overlay)
        var sent: [Envelope] = []
        client.connection.sentTap = { sent.append($0) }
        state.session = client
        state.wire(client)
        let island = IslandSession(state: state)

        // Live StarDive question with options populates island choices and suppresses auto-dismiss.
        client.handle(Envelope(type: EventType.liveTranscript, ts: 1, data: [
            "role": "agent",
            "text": "要操作哪个页面？",
            "final": true,
            "kind": "question",
            "options": ["微信", "浏览器"],
        ]))
        island.refresh()

        #expect(state.answer == "要操作哪个页面？")
        #expect(state.questionOptions == ["微信", "浏览器"])
        #expect(state.turnProgress == .question)
        #expect(island.phase == .reply)
        #expect(island.isTimeoutSuppressed)
        let host = NSHostingView(rootView: AgentIsland(session: island))
        #expect(host.fittingSize == island.size)

        // Clicking an option sends input.text.append once (idempotent) and clears choices.
        state.chooseQuestionOption("微信")
        state.chooseQuestionOption("微信")
        let appended = sent.filter { $0.type == EventType.inputTextAppend }
        #expect(appended.count == 1)
        #expect(appended.first?.data["text"]?.string == "微信")
        #expect(state.questionOptions.isEmpty)
        #expect(state.answer == nil)
        #expect(state.turnProgress == .thinking)

        // Structured `say` question also populates choices, and user voice immediately supersedes them.
        client.handle(Envelope(type: EventType.say, ts: 2, data: [
            "text": "要发到哪个窗口？",
            "kind": "question",
            "options": ["飞书", "钉钉"],
        ]))
        #expect(state.questionOptions == ["飞书", "钉钉"])
        #expect(state.turnProgress == .question)

        client.handle(Envelope(type: EventType.liveTranscript, ts: 3, data: [
            "role": "user",
            "text": "飞书",
            "final": true,
        ]))
        #expect(state.questionOptions.isEmpty)
        #expect(state.answer == nil)
    }

    private func liveTranscriptSession() -> (AppState, ClientSession) {
        _ = NSApplication.shared
        let state = onboardingState()
        state.onboarded = true
        state.quietSessions = true
        state.status = .connected
        state.provider = Doubao.name
        state.stardiveForArk = true
        state.consent.accept(state.recipients(includeLive: true))
        state.live = true
        state.liveReady = true
        let client = ClientSession(config: SessionConfig(), overlay: state.overlay)
        state.session = client
        state.wire(client)
        return (state, client)
    }

    @Test func interruptedLongAnswerDoesNotCompleteOrBlockTheNextTurn() throws {
        let (state, client) = liveTranscriptSession()
        let root = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().deletingLastPathComponent()
        let data = try Data(contentsOf: root.appendingPathComponent("protocol/client-contract/live_longform_cases.json"))
        let cases = try JSONDecoder().decode(JSONValue.self, from: data)
        let draft = try #require(cases["draft"])
        let interruption = try #require(cases["interruption"])
        let nextDraft = try #require(cases["next_draft"])
        let next = try #require(cases["next_answer"])
        let completed = state.completedUserTaskCount
        let speech: JSONValue = ["who": "user", "active": false]

        client.handle(Envelope(type: EventType.liveActivity, ts: 1, data: speech))
        client.handle(Envelope(type: EventType.liveTranscript, ts: 2, data: draft))
        #expect(state.answer == draft["text"]?.string)
        client.handle(Envelope(type: EventType.liveTranscript, ts: 3, data: interruption))
        #expect(state.answer == interruption["text"]?.string)
        #expect(!state.answerIsProblem && state.questionOptions.isEmpty)
        #expect(state.completedUserTaskCount == completed && state.liveReady)

        client.handle(Envelope(type: EventType.liveActivity, ts: 4, data: speech))
        #expect(state.answer == nil)
        client.handle(Envelope(type: EventType.liveTranscript, ts: 5, data: nextDraft))
        #expect(state.answer == nextDraft["text"]?.string)
        #expect(state.completedUserTaskCount == completed && state.liveReady)
        client.handle(Envelope(type: EventType.liveTranscript, ts: 6, data: next))
        #expect(state.answer == next["text"]?.string)
        #expect(state.completedUserTaskCount == completed + 1)
    }

    @Test func qwenLiveAfterReplyUserTranscriptPreservesAgentReplyAndQuestionOptions() {
        let (state, client) = liveTranscriptSession()

        // 1. Single-step voice `done` reply arrives BEFORE the delayed final user ASR transcript (`after_reply: true`).
        client.handle(Envelope(type: EventType.liveTranscript, ts: 10, data: [
            "role": "agent",
            "text": "当前是网页游戏列表，无法自动通关实时操作类游戏。",
            "final": true,
        ]))
        #expect(state.answer == "当前是网页游戏列表，无法自动通关实时操作类游戏。")
        #expect(state.overlay.model.bubble?.text == "当前是网页游戏列表，无法自动通关实时操作类游戏。")

        client.handle(Envelope(type: EventType.liveTranscript, ts: 10.01, data: [
            "role": "user",
            "text": "去玩黄金矿工，并且把它通关。",
            "final": true,
            "after_reply": true,
        ]))
        // Same-turn delayed user transcript MUST NOT wipe the agent reply or overwrite the overlay bubble!
        #expect(state.answer == "当前是网页游戏列表，无法自动通关实时操作类游戏。")
        #expect(state.overlay.model.bubble?.text == "当前是网页游戏列表，无法自动通关实时操作类游戏。")

        // 2. Single-step `ask` disambiguation card also survives same-turn `after_reply: true`.
        client.handle(Envelope(type: EventType.liveTranscript, ts: 11, data: [
            "role": "agent",
            "text": "要打开哪个页面？",
            "final": true,
            "kind": "question",
            "options": ["黄金矿工", "双人版"],
        ]))
        client.handle(Envelope(type: EventType.liveTranscript, ts: 11.01, data: [
            "role": "user",
            "text": "打开黄金矿工",
            "final": true,
            "after_reply": true,
        ]))
        #expect(state.answer == "要打开哪个页面？")
        #expect(state.overlay.model.bubble?.text == "要打开哪个页面？")
        #expect(state.questionOptions == ["黄金矿工", "双人版"])
        #expect(state.turnProgress == .question)

        // 3. A manual-input acknowledgement is not a new voice turn. A retry must
        // leave the existing question intact and stay silent on both surfaces.
        client.handle(Envelope(type: EventType.liveActivity, ts: 11.1, data: [
            "who": "user", "active": false, "manual_input": true,
        ]))
        #expect(state.answer == "要打开哪个页面？")
        #expect(state.questionOptions == ["黄金矿工", "双人版"])
        #expect(state.barDetail.isEmpty)
        client.handle(Envelope(type: EventType.error, ts: 11.5, data: [
            "code": "voice_task",
            "message": "目标按钮暂不可点，正在核对窗口。",
            "terminal": false,
            "category": "voice",
        ]))
        #expect(!state.answerIsProblem && state.answer == "要打开哪个页面？")
        #expect(state.overlay.model.bubble?.text == "要打开哪个页面？")
        #expect(state.questionOptions == ["黄金矿工", "双人版"])
        #expect(state.turnProgress == .question)
        #expect(state.overlay.model.state != .error && state.barDetail.isEmpty)

        // 4. A delayed transcript during dispatch can retire the previous question.
        client.handle(Envelope(type: EventType.liveTranscript, ts: 11.51, data: [
            "role": "user",
            "text": "点第一个",
            "final": true,
            "acting": true,
        ]))
        #expect(state.answer == nil)
        #expect(state.questionOptions.isEmpty)
        #expect(state.barDetail.isEmpty && !state.answerIsProblem)
        #expect(state.turnProgress == .thinking)

        // 5. Start from a fresh question so an ordinary final transcript must
        // actually clear something even if the previous assertion succeeded.
        client.handle(Envelope(type: EventType.liveTranscript, ts: 11.8, data: [
            "role": "agent", "text": "选哪个窗口？", "final": true,
            "kind": "question", "options": ["窗口一", "窗口二"],
        ]))
        #expect(state.answer == "选哪个窗口？")
        #expect(state.questionOptions == ["窗口一", "窗口二"])
        client.handle(Envelope(type: EventType.liveTranscript, ts: 12, data: [
            "role": "user",
            "text": "算了看别的",
            "final": true,
        ]))
        #expect(state.answer == nil)
        #expect(state.questionOptions.isEmpty)
        #expect(state.barDetail.isEmpty)
    }

    @Test(arguments: [false, true])
    func voiceSubmissionFailureSurvivesDelayedTranscript(legacy: Bool) throws {
        let (state, client) = liveTranscriptSession()
        #expect(state.current == nil)
        let message = "本次请求未提交，请核对当前任务。"
        let failure = ErrorEvent(code: "voice_task", message: message, terminal: legacy ? nil : true,
                                 category: legacy ? nil : "voice")
        client.handle(try Envelope(type: EventType.error, ts: 1, data: JSONValue.from(failure)))
        #expect(state.answerIsProblem && state.answer == message)
        #expect(state.problemSettingsPane == .voice)
        #expect(state.overlay.model.state == .error && state.barDetail == message)
        client.handle(Envelope(type: EventType.liveTranscript, ts: 1.1, data: [
            "role": "user", "text": "点第一个", "final": true, "acting": true,
        ]))
        #expect(state.answerIsProblem && state.answer == message)
        #expect(state.barDetail == message && state.questionOptions.isEmpty)
        state.dismissProblemNotice()
        #expect(!state.answerIsProblem && state.answer == nil && state.barDetail.isEmpty)
    }

    @Test func unverifiedFileNoticeDoesNotCompleteARequestOrBlockTheNextAnswer() throws {
        let root = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().deletingLastPathComponent()
        let data = try Data(contentsOf: root.appendingPathComponent("protocol/client-contract/file_fallback_cases.json"))
        let fixture = try JSONDecoder().decode(JSONValue.self, from: data)
        let failure = try #require(fixture["text"]?["data"])
        let notice = try #require(fixture["live"]?["data"])
        let next = try #require(fixture["next_answer"])

        let (standalone, textClient) = liveTranscriptSession()
        standalone.live = false
        standalone.liveReady = false
        let previous = standalone.completedUserTaskCount
        textClient.handle(Envelope(type: EventType.error, ts: 1, data: failure))
        #expect(standalone.answerIsProblem && standalone.answer == failure["message"]?.string)
        #expect(standalone.completedUserTaskCount == previous)

        let (state, client) = liveTranscriptSession()
        let completed = state.completedUserTaskCount
        let speech: JSONValue = ["who": "user", "active": false]
        client.handle(Envelope(type: EventType.liveActivity, ts: 2, data: speech))
        client.handle(Envelope(type: EventType.liveTranscript, ts: 3, data: notice))
        client.handle(Envelope(type: EventType.labelUpdated, ts: 4, data: ["label": "Listening"]))
        #expect(state.answer == notice["text"]?.string && !state.answerIsProblem)
        #expect(state.completedUserTaskCount == completed && state.liveReady)
        client.handle(Envelope(type: EventType.liveActivity, ts: 5, data: speech))
        #expect(state.answer == nil)
        client.handle(Envelope(type: EventType.liveTranscript, ts: 6, data: next))
        #expect(state.answer == next["text"]?.string)
        #expect(state.completedUserTaskCount == completed + 1)
    }

    @Test func allPipelinesSuppressUserTranscriptAndTaskTitleEchoOnIsland() {
        _ = NSApplication.shared
        let state = onboardingState()
        state.onboarded = true
        state.quietSessions = true
        state.status = .connected
        state.brainSession = "s1"
        state.provider = Bailian.name
        state.consent.accept(state.recipients(includeLive: true))
        state.live = true
        state.liveReady = true
        let client = ClientSession(config: SessionConfig(), overlay: state.overlay)
        state.session = client
        state.wire(client)
        let island = IslandSession(state: state)

        // 1. Native Qwen Live voice turn notifies via live.activity(who="user", active=false)
        // with no user transcript, retiring prior question options cleanly.
        client.handle(Envelope(type: EventType.liveTranscript, ts: 1, data: [
            "role": "agent", "text": "要操作哪个窗口？", "final": true,
            "kind": "question", "options": ["飞书", "浏览器"],
        ]))
        island.refresh()
        #expect(state.answer == "要操作哪个窗口？" && state.questionOptions == ["飞书", "浏览器"])

        client.handle(Envelope(type: EventType.liveActivity, ts: 2, data: ["who": "user", "active": false]))
        client.handle(Envelope(type: EventType.labelUpdated, ts: 2.01, data: ["label": "Working"]))
        island.refresh()
        #expect(state.answer == nil && state.questionOptions.isEmpty)
        #expect(state.barDetail.isEmpty)
        #expect(island.phase == .working && island.content == nil)

        // 2. Even if a legacy backend emits live.transcript(role="user") or a voice task.updated,
        // the overlay and island never echo the spoken sentence onto screen during processing/working.
        state.overlay.model.bubble = nil
        client.handle(Envelope(type: EventType.labelUpdated, ts: 2.5, data: ["label": "Listening"]))
        client.handle(Envelope(type: EventType.liveTranscript, ts: 3, data: [
            "role": "user", "text": "打开设置里的蓝牙", "final": true,
        ]))
        state.taskUpdated(TaskUpdated(taskID: "9", state: "active", title: "打开设置里的蓝牙", notes: nil, origin: "user"))
        island.refresh()
        #expect(state.overlay.model.bubble == nil)
        #expect(island.phase == .processing)
        #expect(island.content == nil)

        // 3. Finishing a push-to-talk task in non-unified mode never leaks task.title into .finished pill.
        state.live = false
        state.provider = "Local"
        state.liveProvider = LiveProviders.appDefault
        state.taskUpdated(TaskUpdated(taskID: "9", state: "done", title: "打开设置里的蓝牙", notes: nil, origin: "user"))
        island.refresh()
        #expect(island.phase == .finished)
        #expect(!island.completion.contains("打开设置里的蓝牙"))
    }
}
