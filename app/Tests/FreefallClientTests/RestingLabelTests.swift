import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Public #1242: the brain's resting label is "Listening" whether or not the
/// microphone is open. The companion shows it only while the microphone is
/// capturing. Offline: an overlay that is never shown, no microphone.
@MainActor @Suite struct RestingLabelTests {
    func session() -> ClientSession {
        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.recordInputOnly = true
        cfg.inputTap = false
        cfg.captureEnabled = false
        return ClientSession(config: cfg, overlay: OverlayController())
    }

    func label(_ s: ClientSession, _ label: String, detail: String? = nil) {
        let data: JSONValue = detail.map { ["label": .string(label), "detail": .string($0)] } ?? ["label": .string(label)]
        s.handle(Envelope(type: EventType.labelUpdated, ts: 0, data: data))
    }

    func liveState(_ s: ClientSession, _ on: Bool) {
        s.handle(Envelope(type: EventType.liveState, ts: 0, data: ["on": .bool(on)]))
    }

    @Test(arguments: InputMode.allCases, ["user", "model"])
    func aQuestionDoesNotAnnounceTaskCompletion(mode: InputMode, origin: String) throws {
        var config = SessionConfig()
        config.mode = mode
        config.recordInputOnly = true
        config.inputTap = false
        config.captureEnabled = false
        let model = BuddyModel(initialPointer: .zero)
        var messages: [String] = []
        model.announceStatus = { text, _ in messages.append(text) }
        let s = ClientSession(config: config, overlay: OverlayController(model: model))
        var received: [TaskUpdated] = []
        s.events.task = { received.append($0) }
        func update(_ id: String, _ state: String, needsInput: Bool? = nil) throws {
            let task = TaskUpdated(taskID: id, state: state, title: "Fixture", origin: origin, needsInput: needsInput)
            s.handle(Envelope(type: EventType.taskUpdated, ts: 1, data: try JSONValue.from(task)))
            #expect(received.last == task)
        }

        model.state = .thinking
        try update("1", "active")
        try update("1", "done", needsInput: true)
        #expect(messages.isEmpty && model.burstStart == nil && model.state != .done)

        model.state = .working
        try update("2", "active")
        try update("1", "done", needsInput: true)
        #expect(messages.isEmpty && model.burstStart == nil && model.state == .working)
        try update("1", "done")
        #expect(messages.isEmpty && model.burstStart == nil && model.state == .working)
        try update("2", "done", needsInput: false)
        #expect(messages.count == 1 && model.burstStart != nil && model.state == .done)

        model.state = .error
        try update("3", "done")
        #expect(messages.count == 1 && model.state == .error)
        model.state = .thinking
        try update("4", "done")
        #expect(messages.count == 2 && model.state == .done && received.count == 8)

        // A previous task's note must leave the current confirmation alone.
        try update("5", "active")
        var decisions: [Bool] = []
        model.onConfirm = { _, approved in decisions.append(approved) }
        model.state = .waiting
        model.clock = { 1 }
        model.confirm = .init(id: "pending", summary: "Fixture", total: 5, start: 0)
        try update("1", "done")
        #expect(decisions.isEmpty && model.confirm?.id == "pending" && model.state == .waiting)
        try update("5", "done", needsInput: true)
        #expect(decisions == [false] && model.confirm == nil && model.state != .done)
        #expect(received.count == 11)
    }

    @Test func questionOwnershipFollowsTaskUpdates() throws {
        struct Fixture: Decodable {
            struct Event: Decodable {
                let active: JSONValue?
                let done: JSONValue?
                let ask: Bool?
            }

            struct Case: Decodable {
                let id: String
                let events: [Event]
                let done: Bool
            }

            let schema: Int
            let cases: [Case]
        }

        let root = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().deletingLastPathComponent()
        let path = root.appendingPathComponent("protocol/client-contract/task_reply_cases.json")
        let fixture = try JSONDecoder().decode(Fixture.self, from: Data(contentsOf: path))
        #expect(fixture.schema == 1 && !fixture.cases.isEmpty)
        for c in fixture.cases {
            var config = SessionConfig()
            config.mode = .drive
            config.recordInputOnly = true
            config.inputTap = false
            config.captureEnabled = false
            let model = BuddyModel(initialPointer: .zero)
            var announcements = 0
            model.announceStatus = { _, _ in announcements += 1 }
            let s = ClientSession(config: config, overlay: OverlayController(model: model))
            var received = 0
            s.events.task = { _ in received += 1 }
            var sent = 0
            for event in c.events {
                guard let id = event.active ?? event.done else { continue }
                if event.active != nil { model.state = .working }
                var payload: [String: JSONValue] = [
                    "task_id": id, "title": .string("Test"), "origin": .string("user"),
                    "state": .string(event.active != nil ? "active" : "done"),
                ]
                if event.ask == true { payload["needs_input"] = .bool(true) }
                let frame = Envelope(type: EventType.taskUpdated, ts: 1, data: .object(payload))
                let update = try frame.payload(TaskUpdated.self)
                let completed = update.state == "done" && update.needs_input != true && update.task_id == s.activeTaskID
                let expected = announcements + (completed ? 1 : 0)
                s.handle(frame)
                #expect(announcements == expected, "Unexpected status feedback in \(c.id)")
                sent += 1
            }
            #expect(received == sent)
            #expect((model.state == .done) == c.done, "Wrong task feedback in \(c.id)")
        }
    }

    /// Esc twice stops input locally. The brain may send Paused later or already be paused.
    @Test func escapeTwiceShowsHowToStartANewRequest() throws {
        let s = session()
        let model = try #require(s.overlay?.model)
        let hint = SeedLanguage.chinese ? "已停止。请说出或输入新请求。" : "Stopped. Talk or type a new request."
        var labels: [String] = []
        s.events.label = { labels.append($0.label) }
        label(s, "Working")

        s.userInput(.killAll)
        #expect(s.stopped && model.state == .paused)
        #expect(model.labelText == hint)

        label(s, "Paused")
        #expect(s.stopped && model.state == .paused)
        #expect(model.labelText == hint)
        #expect(labels == ["Working", "Paused"])
    }

    @Test(arguments: ["Working", "Paused"])
    func aLocalStopAnnouncesTheHintOnceEvenIfAlreadyPaused(_ initial: String) throws {
        let s = session()
        defer { s.close() }
        let model = try #require(s.overlay?.model)
        let hint = SeedLanguage.chinese ? "已停止。请说出或输入新请求。" : "Stopped. Talk or type a new request."
        var messages: [String] = []
        var priorities: [Bool] = []
        model.announceStatus = { text, high in
            messages.append(text)
            priorities.append(high)
        }

        label(s, initial)
        #expect(priorities == [false])
        messages.removeAll()
        priorities.removeAll()

        s.userInput(.killAll)
        #expect(model.labelText == hint)
        #expect(messages == [hint])
        #expect(priorities == [true]) // A recent status must not throttle the stop.
        label(s, "Paused")
        s.userInput(.killAll)
        #expect(messages == [hint])

        // A late status can replace the pill before the acknowledgement arrives.
        label(s, "Working")
        #expect(priorities == [true, false])
        label(s, "Paused")
        #expect(model.labelText == hint)
        #expect(priorities == [true, false])

        // A new request may be stopped before the next label arrives.
        messages.removeAll()
        priorities.removeAll()
        s.sendText("What changed?")
        s.userInput(.killAll)
        #expect(messages == [hint])
        #expect(priorities == [true])
    }

    @Test func aPauseWithoutALocalStopKeepsItsLabel() throws {
        let s = session()
        let model = try #require(s.overlay?.model)
        label(s, "Paused")
        #expect(!s.stopped && model.labelText == "Paused")

        s.userInput(.killAll)
        #expect(model.labelText == (SeedLanguage.chinese ? "已停止。请说出或输入新请求。" : "Stopped. Talk or type a new request."))
        s.sendText("What changed?")
        label(s, "Paused")
        #expect(!s.stopped && model.labelText == "Paused")
    }

    @Test func restingLabelWithTheMicrophoneClosedShowsIdleNotListening() throws {
        let s = session()
        let model = try #require(s.overlay?.model)
        label(s, "Listening")  // what the brain sends on connect and after each task
        #expect(model.state == .idle && model.labelText.isEmpty)
        label(s, "Working", detail: "Typing in Search")
        #expect(model.state == .working && model.labelText == "Typing in Search")
        label(s, "Listening")
        #expect(model.state == .idle && model.labelText.isEmpty)
    }

    @Test func restingLabelWhilePushToTalkIsHeldKeepsListening() throws {
        let s = session()
        let model = try #require(s.overlay?.model)
        var held = true
        s.microphoneOpen = { held }
        model.set(state: .listening)  // the app, when the talk shortcut goes down
        label(s, "Listening")
        #expect(model.state == .listening && model.labelText == "Listening")
        held = false
        label(s, "Thinking")
        label(s, "Listening")  // nothing was heard: back to rest
        #expect(model.state == .idle && model.labelText.isEmpty)
    }

    @Test(arguments: [0.03, 0.35])
    func microphoneMeterSettlesAfterSilenceAndCanRestart(_ level: Double) {
        let model = BuddyModel(initialPointer: .zero)
        model.islandMode = true
        model.setMicLevel(level)
        model.advance(pointer: .zero, now: 1)
        let peak = model.micLevel
        model.setMicLevel(0)
        model.advance(pointer: .zero, now: 1 + 1.0 / 60)
        #expect(model.micLevel > 0 && model.micLevel < peak)
        for step in 2...120 {
            model.advance(pointer: .zero, now: 1 + Double(step) / 60)
        }
        #expect(model.micLevel == 0 && model.isIdleStatic)

        let settled = model.pose
        model.setMicLevel(0.001)
        model.advance(pointer: .zero, now: 4)
        #expect(model.micLevel == 0 && model.pose == settled)
        model.setMicLevel(level)
        model.advance(pointer: .zero, now: 5)
        #expect(model.micLevel > 0 && !model.isIdleStatic)
    }

    @Test func restingLabelInLiveModeShowsListening() throws {
        let s = session()
        let model = try #require(s.overlay?.model)
        liveState(s, true)
        label(s, "Listening")
        #expect(model.state == .listening && model.labelText == "Listening")
        liveState(s, false)
        #expect(model.state == .idle)
        label(s, "Thinking")
        label(s, "Listening")
        #expect(model.state == .idle && model.labelText.isEmpty)
    }

    /// The app's stall stop closes the mic before the brain says Live is
    /// off: the app's answer wins, so the pill does not claim it still hears.
    @Test func theAppsClosedMicrophoneWinsOverLiveStillOn() throws {
        let s = session()
        let model = try #require(s.overlay?.model)
        var open = true
        s.microphoneOpen = { open }
        liveState(s, true)
        label(s, "Listening")
        #expect(model.state == .listening)
        open = false  // Live ended on the app side, brain not told yet
        label(s, "Thinking")
        label(s, "Listening")
        #expect(s.live != nil)
        #expect(model.state == .idle && model.labelText.isEmpty)
    }

    /// The label still ends the task on the client, whatever the companion shows.
    @Test func restingLabelStillEndsPlanningWithTheMicrophoneClosed() {
        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.recordInputOnly = true
        let s = ClientSession(config: cfg, overlay: OverlayController())
        label(s, "Thinking")
        #expect(s.acceptsTakeover)
        label(s, "Listening")
        #expect(!s.acceptsTakeover)
    }
}
