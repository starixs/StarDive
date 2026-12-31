import AppKit
@testable import FreefallClient
import FreefallCore
import Testing
@testable import FreefallApp

@MainActor
@Test func aReplyBecomesAnEditableDraftOnlyWhenTheFieldIsEmpty() {
    let state = onboardingState()
    state.answer = "修改前\n第二行"
    state.useReplyAsDraft()
    #expect(state.draft == "修改前\n第二行")
    state.answer = "另一个回答"
    state.useReplyAsDraft()
    #expect(state.draft == "修改前\n第二行")
    state.draft = ""
    state.answerIsProblem = true
    state.useReplyAsDraft()
    #expect(state.draft.isEmpty && state.pendingText.isEmpty && state.session == nil)
}

@MainActor
@Test func takingBackControlDropsPendingInputButPreservesTheDraftAndHistory() {
    let state = onboardingState()
    state.quietSessions = true
    state.mode = .background
    state.draft = "继续写"
    state.live = true
    state.wantsLive = true
    state.pendingText = ["不要继续"]
    var earlier = TaskRecord(id: "1", title: "完成", state: "done", started: Date(), mode: "background")
    earlier.steps = [Step(id: "1", line: "old", text: "历史步骤", status: .waiting)]
    state.tasks = [earlier]
    #expect(state.canStop)
    #expect(!state.waitingForDecision)
    state.takeBackControl()
    #expect(!state.live && !state.wantsLive && state.pendingText.isEmpty)
    #expect(state.mode == .background)
    #expect(state.draft == "继续写" && state.tasks == [earlier])
}

@MainActor
@Test func declineOnlyAppliesToTheDisplayedRequestAndKeepsTheDraft() throws {
    let state = onboardingState()
    let model = state.overlay.model
    var declined: [String] = []
    model.onConfirm = { id, approved in
        #expect(!approved)
        declined.append(id)
    }
    state.draft = "待修改"
    model.requestConfirm(id: "first", summary: "First", countdown: 10)
    let stale = try #require(state.pendingDecision)
    #expect(state.waitingForDecision && state.pendingDecision == stale)
    model.requestConfirm(id: "second", summary: "Second", countdown: 10)
    let current = try #require(state.pendingDecision)
    state.decline(stale)
    #expect(declined.isEmpty && model.confirm == current)
    state.decline(current)
    state.decline(current)
    #expect(declined == ["second"] && state.pendingDecision == nil)
    #expect(state.draft == "待修改" && state.pendingText.isEmpty)
}

@Test func activityShowsThePendingDecisionEvenWhenThePlanIsLong() {
    var task = TaskRecord(id: "id", title: "", state: "active", started: Date(), mode: "background")
    task.steps = (0..<15).map { Step(id: String($0), line: "", text: "", status: .todo) }
    for index in [0, 1, 7, 14] {
        task.steps[index].status = .waiting
        #expect(task.visibleActivitySteps.count == 4)
        #expect(task.visibleActivitySteps.contains(task.steps[index]))
        task.steps[index].status = .done
    }
    task.state = "done"
    #expect(task.visibleActivitySteps == task.steps.suffix(4))
    task.steps = []
    #expect(task.visibleActivitySteps.isEmpty)
}

@MainActor
@Test func islandRequiresTheLiveDecisionEvenWhenTextLooksLikeAButton() throws {
    _ = NSApplication.shared
    let state = onboardingState()
    state.tasks = []
    state.onboarded = true
    state.status = .connected
    let island = IslandSession(state: state)
    let model = state.overlay.model
    state.showAnswer("允许本次")
    island.refresh()
    #expect(island.phase == .reply && island.content?.canDecide == false)
    state.draft = "继续写"
    island.send(.edit)
    model.requestConfirm(id: "a", summary: "First", countdown: 5)
    island.refresh()
    #expect(island.phase == .approval && island.content?.canDecide == true)
    let first = try #require(state.pendingDecision)
    island.send(.dismiss)
    #expect(island.phase == .approval)
    island.send(.beginSpeech)
    #expect(!state.listening && model.confirm != nil)
    #expect(model.confirm != nil)
    model.requestConfirm(id: "b", summary: "Second", countdown: 5)
    state.decline(first)
    #expect(model.confirm?.id == "b")
    state.decline(try #require(model.confirm))
    island.refresh()
    #expect(island.phase == .typing && state.draft == "继续写")
}

@MainActor
@Test func nonContinuousInvocationRestoresTheUnsentDraft() {
    _ = NSApplication.shared
    let state = onboardingState()
    state.status = .connected
    state.tasks = []
    state.onboarded = true
    state.mode = .background
    let client = ClientSession(config: SessionConfig())
    state.session = client
    state.wire(client)
    let before = state.consent
    let island = IslandSession(state: state)
    #expect(island.phase == .hidden)
    island.invite()
    #expect(island.phase == .invitation)
    island.send(.invoke)
    island.send(.edit)
    state.draft = "未发"
    island.send(.dismiss)
    #expect(island.phase == .hidden)
    island.send(.invoke)
    #expect(island.phase == .typing && state.draft == "未发")
    #expect(client.connection.sentEvents == 0 && state.mode == .background && state.consent == before)
    island.send(.dismiss)
    client.events.overlayMark(OverlayMark(kind: "answer", label: "可选中的正文"))
    island.refresh()
    #expect(island.phase == .reply && island.content == .text("可选中的正文"))
    state.session = nil
    client.events.overlayMark(OverlayMark(kind: "answer", label: "过期回复"))
    #expect(state.answer == "可选中的正文")
}

@MainActor
@Test func liveIslandKeepsReadingOnScreenAndConfirmationInPlace() throws {
    _ = NSApplication.shared
    let state = onboardingState()
    state.status = .connected
    state.tasks = []
    state.onboarded = true
    state.overlay.islandMode = true
    let client = ClientSession(config: SessionConfig(), overlay: state.overlay)
    state.session = client
    state.wire(client)
    state.countdown = 4
    #expect(client.confirmCountdown == 4)
    state.live = true
    state.liveReady = true
    state.micBars = 1
    let island = IslandSession(state: state)
    let store = state.overlay.drawing.store
    client.events.say("先看左上角")
    island.refresh()
    #expect(store.items.last?.spec.text == "先看左上角" && island.phase == .listening)
    state.tasks = [TaskRecord(id: "outline", title: "总结", state: "active", started: Date(), mode: "drive")]
    let written = "## 概要\n1. 重点"
    let card = DrawItem(spec: DrawSpec(shape: .answer, text: written),
                        place: DrawPlacement(rect: .zero), start: BuddyModel.now)
    try store.add(card)
    client.events.overlayMark(OverlayMark(kind: "answer", label: written))
    client.events.say("已经总结好了")
    #expect(store.items.last?.id == card.id && store.items.last?.spec.text == written)
    state.tasks = []
    island.refresh()
    #expect(state.answer == nil && island.phase == .listening && store.items.count == 1)
    state.overlay.model.requestConfirm(id: "review", summary: "Delete?", countdown: client.confirmCountdown, voice: true)
    island.refresh()
    let c = try #require(state.pendingDecision)
    #expect(island.phase == .approval && c.total == 30)
    state.overlay.model.advance(pointer: .zero, now: c.start + 4.1)
    #expect(state.pendingDecision != nil && store.items.last?.id == card.id)
    state.overlay.model.advance(pointer: .zero, now: c.start + 30.1)
    #expect(state.pendingDecision == nil && store.items.last?.id == card.id)
    state.tasks = [TaskRecord(id: "next", title: "下一问", state: "active", started: Date(), mode: "drive")]
    client.events.say("第二个问题的回答")
    #expect(store.items.count == 1 && store.items.last?.spec.text == "第二个问题的回答")
    state.live = false
    #expect(client.confirmCountdown == 4 && state.countdown == 4)
    store.setPaused(true)
    client.events.say("后备回答")
    #expect(state.answer == "后备回答")
}

@MainActor
@Test func anIdleStartupAndStaleWaitingRecordDoNotOpenTheIsland() {
    let state = onboardingState()
    state.onboarded = true
    state.status = .connected
    let island = IslandSession(state: state)
    var past = TaskRecord(id: "old", title: "past", state: "interrupted", started: Date(), mode: "drive")
    past.steps = [Step(id: "1", line: "", text: "", status: .waiting)]
    state.tasks = [past]
    island.refresh()
    #expect(island.phase == .hidden && island.content == nil)
    state.label = .waiting
    island.refresh()
    #expect(island.phase == .working && island.content?.canDecide != true)
    state.label = .idle
    state.live = true
    island.refresh()
    island.send(.dismiss)
    #expect(island.phase == .listening && !state.listening)
    island.send(.stop)
    #expect(state.live && island.phase == .listening)
    island.toggleLive()
    #expect(!state.live)
}


@MainActor
@Test func stopDeclinesThePendingActionAndIgnoresAStaleAllow() throws {
    let state = onboardingState()
    state.onboarded = true
    state.status = .connected
    let model = state.overlay.model
    var responses: [Bool] = []
    state.overlay.islandMode = true
    var time = BuddyModel.now - 1
    model.clock = { time }
    model.injectedReason = { nil }
    model.onConfirm = { _, approved in responses.append(approved) }
    let scene = IslandSession(state: state)
    state.draft = "还没有发的内容"
    model.requestConfirm(id: "a", summary: "First", countdown: 10)
    scene.refresh()
    let first = try #require(state.pendingDecision)
    scene.send(.stop)
    scene.refresh()
    #expect(responses == [false] && scene.phase == .hidden)
    #expect(state.draft == "还没有发的内容" && state.pendingDecision == nil)
    time += 0.1
    model.requestConfirm(id: "a", summary: "Replacement", countdown: 10)
    time += BuddyModel.approveSettle + 0.01
    state.decline(first)
    for source in [BuddyModel.ConfirmSource.accessibility, .key, .click, .program] {
        model.answerConfirm(true, source: source)
    }
    #expect(responses == [false] && state.pendingDecision != nil)
    scene.send(.stop)
    #expect(responses == [false, false])
}

@MainActor
@Test func deniedMicrophoneStillOffersKeyboardWithoutSendingAnything() {
    let state = onboardingState()
    state.onboarded = true
    state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .denied) }
    state.recordReadiness = { _ in }
    let scene = IslandSession(state: state)
    scene.send(.beginSpeech)
    #expect(scene.phase == .problem && !state.listening)
    scene.send(.edit)
    #expect(scene.phase == .typing && state.pendingText.isEmpty && state.session == nil)
}

private final class TestIslandInput: IslandInputSource {
    var receive: ((IslandInput) -> Void)?
    var stopped = false
    func start(deliver: @escaping (IslandInput) -> Void) { receive = deliver }
    func stop() { stopped = true }
}

@MainActor
@Test func detachedInputCannotWakeTheIsland() async throws {
    let state = onboardingState()
    state.onboarded = true
    let scene = IslandSession(state: state)
    let device = TestIslandInput()
    scene.attach(device)
    device.receive?(.invoke)
    scene.attach(nil)
    try await Task.sleep(for: .milliseconds(20))
    #expect(device.stopped && scene.phase == .hidden)
    scene.attach(device)
    device.receive?(.edit)
    try await Task.sleep(for: .milliseconds(20))
    #expect(scene.phase == .typing)
}

@MainActor
@Test(arguments: [false, true])
func aFailedRequestRespectsEditsEvenWhenTheUserClearedTheField(timeout: Bool) {
    let state = onboardingState()
    state.quietSessions = true
    state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .denied) }
    state.recordReadiness = { _ in }
    if timeout { state.provider = Doubao.name }
    state.status = .connecting
    func fail() {
        if timeout { state.expirePending(state.pendingTicket) }
        else { state.failPending("unavailable") }
    }

    state.draft = "first"
    state.ask(state.draft)
    #expect(state.pendingText == ["first"])
    state.draft = "another request"
    state.draft = ""
    fail()
    #expect(state.draft.isEmpty && state.pendingText.isEmpty)

    let original = "  新请求\n"
    state.draft = original
    state.ask(state.draft)
    #expect(state.pendingText.first?.text == "新请求")
    fail()
    #expect(state.draft == original && state.pendingText.isEmpty)

    state.draft = ""
    state.ask("history title", replay: true)
    fail()
    #expect(state.draft.isEmpty && state.pendingText.isEmpty)
}

@MainActor
@Test func refusedConnectionRestoresTheDraftEvenWhenFailureIsSynchronous() {
    let state = onboardingState()
    state.onboarded = true
    state.quietSessions = true
    state.recordReadiness = { _ in }
    state.brainURL = "not a web socket"
    let island = IslandSession(state: state)
    island.send(.edit)
    state.draft = "请保留这条指令"
    island.submit()
    #expect(state.pendingText.isEmpty && state.session == nil)
    #expect(state.draft == "请保留这条指令")
    #expect(island.phase == .problem && state.answerIsProblem)
    island.send(.dismiss)
    island.send(.invoke)
    #expect(island.phase == .problem)
    island.send(.edit)
    #expect(island.phase == .typing)
    state.pendingText = ["older"]
    state.failPending("connection lost")
    #expect(state.draft == "请保留这条指令")
}

@MainActor
@Test func keyboardInvocationDoesNotApproveOrReplaceThePendingQuestion() {
    let state = onboardingState()
    state.onboarded = true
    let island = IslandSession(state: state)
    state.overlay.model.requestConfirm(id: "focus", summary: "Decide", countdown: 10)
    island.refresh()
    #expect(island.phase == .approval)
    island.send(.edit)
    #expect(island.phase == .approval && state.pendingDecision != nil)
    island.send(.stop)
    state.showAnswer("A result")
    island.refresh()
    island.send(.dismiss)
    island.send(.invoke)
    #expect(island.phase == .ready)
}

@Test func readingRevisionsNeverCrossTasksOrGoBackwards() {
    let last = IslandRevision(taskID: "A", revision: 4, document: "v4")
    #expect(!last.supersedes(nil, for: "B"))
    #expect(!last.supersedes(last, for: "A"))
    #expect(!IslandRevision(taskID: "A", revision: 2, document: "late").supersedes(last, for: "A"))
    #expect(IslandRevision(taskID: "A", revision: 5, document: "new").supersedes(last, for: "A"))
}

@MainActor
@Test func nonQuestionAnswerClearsQuestionPhaseAndOptions() {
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

    state.showAnswer("确定删除这个文件吗？可直接说「允许」或点击下方按钮确认。", question: true, options: ["允许本次", "取消"])
    island.refresh()
    #expect(island.phase == .reply && state.turnProgress == .question)
    #expect(state.questionOptions.isEmpty && state.answer == "确定删除这个文件吗？")

    state.showAnswer("已取消该操作。")
    island.refresh()
    #expect(island.phase == .reply && state.turnProgress == .idle)
    #expect(state.questionOptions.isEmpty)

    state.chooseQuestionOption("允许本次")
    #expect(sent.filter { $0.type == EventType.inputTextAppend }.isEmpty)
}

@MainActor
@Test func nonVoiceConfirmationOpensDialogueInputAndPreservesDraft() throws {
    let state = onboardingState()
    state.onboarded = true
    state.status = .connected
    state.overlay.islandMode = true
    let model = state.overlay.model
    var now = BuddyModel.now - 1
    model.clock = { now }
    model.injectedReason = { nil }
    var replies: [(String, Bool)] = []
    model.onConfirm = { id, ok in replies.append((id, ok)) }
    state.draft = "未发送的草稿"
    let island = IslandSession(state: state)

    model.requestConfirm(id: "term-1", summary: "确认在终端执行命令：npm install？", countdown: 30, voice: false)
    island.refresh()
    #expect(island.phase == .approval)
    #expect(island.pillPhase == .typing)
    #expect(island.corner?.phase == .approval)
    #expect(state.draft == "未发送的草稿")

    // Unrecognized reply keeps the confirmation open and shows a guidance hint.
    now += BuddyModel.approveSettle + 0.1
    state.confirmDraft = "确认吗？"
    island.submit()
    #expect(replies.isEmpty && state.pendingDecision?.id == "term-1")
    #expect(state.confirmInputHint != nil)
    #expect(island.pillPhase == .typing)

    // Strict affirmative text resolves the confirmation cleanly without touching `state.draft`.
    state.confirmDraft = "同意"
    island.submit()
    #expect(replies.count == 1 && replies[0].0 == "term-1" && replies[0].1 == true)
    #expect(state.pendingDecision == nil)
    #expect(state.draft == "未发送的草稿")
    #expect(state.confirmDraft.isEmpty)
}

@Test func aTypedStopAcceptsOnlyTheEnglishWordWithSpacesOrTabs() {
    for text in ["stop", "StOp", "STOP", " \tstop \t"] {
        #expect(IslandSession.StopEditor.matches(text))
    }
    for text in ["", "停止", "please stop", "stop now", "'stop'", "\"stop\"", "stop!", "\nstop",
                 "stop\r\n", "s top", "ſtop", "ＳＴＯＰ", "stop\u{a0}"] {
        #expect(!IslandSession.StopEditor.matches(text))
    }
}

@MainActor
@Test func typedStopStaysOnOneVerifiedBackgroundTaskWithoutSendingText() throws {
    let state = onboardingState()
    state.quietSessions = true
    state.onboarded = true
    state.mode = .background
    state.status = .connected
    state.brainSession = "local"
    state.tasks = []
    state.draft = "unsent draft"
    var config = SessionConfig()
    config.mode = .background
    config.captureEnabled = false
    config.inputTap = false
    config.ownerToken = "synthetic"
    let client = ClientSession(config: config, overlay: nil, poster: RecordingPoster())
    let transport = URLSession(configuration: .ephemeral)
    defer { client.close(); transport.invalidateAndCancel() }
    // Simulate the open callback without starting the socket or any capture.
    let socket = transport.webSocketTask(with: client.connection.url)
    client.connection.task = socket
    client.connection.urlSession(transport, webSocketTask: socket, didOpenWithProtocol: nil)
    client.connection.task = nil
    client.expectedBrainProof = "synthetic"
    client.handle(Envelope(type: EventType.sessionCreated, ts: 0, data: [
        "session": "local", "owner_proof": "synthetic"
    ]))
    state.session = client
    let island = IslandSession(state: state)
    var sent: [Envelope] = []
    client.connection.sentTap = { sent.append($0) }
    #expect(client.capabilities.contains("task.typed_stop"))
    var stamp = 10.0
    func update(_ id: String, _ status: String, origin: String? = "user") {
        stamp += 1
        var data: [String: JSONValue] = ["task_id": .string(id), "state": .string(status), "title": "example"]
        if let origin { data["origin"] = .string(origin) }
        client.handle(Envelope(type: EventType.taskUpdated, session: "local", ts: stamp, data: .object(data)))
        TaskBook.update(TaskUpdated(taskID: id, state: status, title: "example", origin: origin),
                        session: "local", mode: "background", in: &state.tasks)
    }
    func target(_ ref: String, id: JSONValue? = 1, session: String? = "local", at: Double? = nil, extra: Bool = false) {
        var data: [String: JSONValue] = ["stop_ref": .string(ref)]
        data["task_id"] = id
        if extra { data["unknown"] = true }
        client.handle(Envelope(type: EventType.taskStopTarget, session: session, ts: at ?? stamp, data: .object(data)))
    }
    let firstRef = String(repeating: "a", count: 32)
    let secondRef = String(repeating: "b", count: 32)
    let thirdRef = String(repeating: "c", count: 32)
    var changes = 0
    client.events.typedStopChanged = { changes += 1 }
    target(firstRef)
    #expect(island.typedStopTask == nil)
    for origin in ["model", "unknown", nil] {
        update("3", "active", origin: origin)
        target(firstRef, id: 3)
        #expect(island.typedStopTask == nil)
        update("3", "done", origin: origin)
    }
    for id in ["fb_1", "", "0", "000", "-1", "+1", "1.0", "１", "1 ", "1\n", "9223372036854775808",
               String(repeating: "9", count: 256)] {
        update(id, "active")
        target(firstRef)
        #expect(island.typedStopTask == nil)
        update(id, "done")
    }
    // WebSocket JSONValue represents 2^53 and 2^53+1 identically.
    update("9007199254740992", "active")
    target(firstRef, id: 9007199254740992)
    #expect(island.typedStopTask == nil)
    update("9007199254740992", "done")
    update("9007199254740991", "active")
    target(String(repeating: "7", count: 32), id: 9007199254740991)
    #expect(island.typedStopTask != nil)
    update("9007199254740991", "done")
    changes = 0
    update("0001", "active")
    #expect(island.typedStopTask == nil)  // Older service, no target.
    for ref in ["", "z" + String(firstRef.dropFirst()), firstRef.uppercased(), firstRef + "0", String(firstRef.dropLast())] {
        target(ref)
    }
    target(firstRef, id: nil)
    target(firstRef, id: 2)
    target(firstRef, id: "1")
    target(firstRef, id: 1.5)
    target(firstRef, id: true)
    target(firstRef, session: nil)
    target(firstRef, session: "older")
    target(firstRef, at: stamp - 1)
    target(firstRef, extra: true)
    client.expectedBrainProof = nil
    target(firstRef)
    #expect(island.typedStopTask == nil && changes == 0)
    client.expectedBrainProof = "synthetic"
    target(firstRef)
    target(firstRef)
    #expect(changes == 1)
    #expect(client.typedStopTarget?.id == "0001")
    state.questionOptions = ["stop"]
    #expect(island.typedStopTask == nil)
    state.questionOptions = []
    var lookups = 0
    state.keyIsSaved = { _ in lookups += 1; return false }
    for _ in 0..<20 { _ = island.typedStopTask }
    #expect(lookups == 0)
    // A delayed ordinary Return cannot send the draft or stop the newly active task.
    state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .denied) }
    state.recordReadiness = { _ in }
    state.draft = "stop"
    island.submit(for: nil)
    #expect(state.draft == "stop" && state.pendingText.isEmpty && sent.isEmpty)
    state.draft = "unsent draft"
    island.send(.edit)
    let first = try #require(island.stopEditor)
    #expect(island.phase == .typing && !island.showsStarterRow)
    island.submit()
    island.submitStop("\nSTOP", in: first)
    #expect(island.stopEditor == first && sent.isEmpty)
    island.cancelStop(first)
    #expect(island.phase == .working && state.draft == "unsent draft")
    island.send(.edit)
    let second = try #require(island.stopEditor)
    island.submitStop("stop", in: first)
    #expect(island.stopEditor == second && sent.isEmpty)
    update("0001", "queued")
    update("0001", "active")
    target(firstRef)
    #expect(island.typedStopTask == nil)
    target(secondRef)
    island.submitStop("stop", in: second)
    #expect(island.stopEditor == nil && sent.isEmpty)
    island.send(.edit)
    let third = try #require(island.stopEditor)
    update("0001", "done")
    island.refresh()
    island.openStopEditor(for: third.task)
    #expect(island.phase != .typing && island.stopEditor == nil)
    update("2", "active")
    target(thirdRef, id: 2)
    island.openStopEditor(for: third.task)
    island.submitStop("stop", in: third)
    #expect(island.stopEditor == nil && sent.isEmpty)
    island.openStopEditor(for: try #require(island.typedStopTask))
    let current = try #require(island.stopEditor)
    update("2", "active")
    island.submitStop("\tStOP ", in: current)
    island.submitStop("stop", in: current)
    target(thirdRef, id: 2)
    #expect(island.typedStopTask == nil && !client.stopped)
    try #require(sent.count == 1)
    #expect(sent[0].type == EventType.taskStopRequest && sent[0].session == "local")
    #expect(sent[0].data == ["stop_ref": .string(thirdRef)])
    #expect(island.stopEditor == nil && state.draft == "unsent draft" && state.pendingText.isEmpty)

    // A confirmation can arrive while the dedicated stop editor still owns Return.
    update("2", "done")
    update("4", "active")
    target(String(repeating: "d", count: 32), id: 4)
    island.openStopEditor(for: try #require(island.typedStopTask))
    let retired = try #require(island.stopEditor)
    let model = state.overlay.model
    var decisions: [(String, Bool)] = []
    model.onConfirm = { id, allowed in decisions.append((id, allowed)) }
    model.requestConfirm(id: "review", summary: "Example", countdown: 30, voice: false)
    #expect(island.typedStopTask == nil)
    island.submitStop("stop", in: retired)
    island.refresh()
    #expect(island.phase == .approval && island.pillPhase == .typing && island.stopEditor == nil)
    #expect(state.pendingDecision?.id == "review" && decisions.isEmpty && state.confirmDraft.isEmpty)
    island.submitStop("stop", in: retired)
    #expect(sent.count == 1 && decisions.isEmpty && state.pendingText.isEmpty)
    // In the actual confirmation field the same word is still an explicit decline.
    let review = try #require(island.decisionID)
    island.updateDraft("stop", for: review)
    island.submit(for: review)
    #expect(decisions.count == 1 && decisions[0].0 == "review" && !decisions[0].1)
    #expect(sent.count == 1 && state.draft == "unsent draft" && state.pendingText.isEmpty)
    #expect(island.typedStopTask == nil && state.pendingDecision == nil)
}

@MainActor
@Test func delayedIslandEditsAndReturnStayWithTheirDisplayedConfirmation() throws {
    let state = onboardingState()
    state.onboarded = true
    state.quietSessions = true
    state.status = .connected
    state.overlay.islandMode = true
    state.draft = "unsent draft"
    let model = state.overlay.model
    var now = BuddyModel.now - 1
    model.clock = { now }
    model.injectedReason = { nil }
    var decisions: [(String, Bool)] = []
    model.onConfirm = { id, allowed in decisions.append((id, allowed)) }
    let island = IslandSession(state: state)
    model.requestConfirm(id: "a", summary: "First", countdown: 30)
    island.refresh()
    let first = try #require(island.decisionID)
    model.requestConfirm(id: "b", summary: "Second", countdown: 30)
    island.refresh()
    let second = try #require(island.decisionID)
    #expect(second != first)
    now += 1
    model.requestConfirm(id: "b", summary: "Replacement", countdown: 30)
    island.refresh()
    let current = try #require(island.decisionID)
    #expect(current != second)
    now += BuddyModel.approveSettle + 0.1
    island.updateDraft("yes", for: first)
    island.updateDraft("yes", for: second)
    #expect(state.confirmDraft.isEmpty)
    island.updateDraft("yes", for: current)
    island.submit(for: nil)
    island.submit(for: first)
    island.submit(for: second)
    #expect(decisions.isEmpty && island.decisionID == current && state.confirmDraft == "yes")
    island.updateDraft("cancel", for: current)
    island.submit(for: current)
    island.submit(for: current)
    #expect(decisions.count == 1 && decisions[0].0 == "b" && !decisions[0].1)
    #expect(state.pendingDecision == nil && state.confirmDraft.isEmpty)
    #expect(state.draft == "unsent draft" && state.pendingText.isEmpty && state.session == nil)
}
