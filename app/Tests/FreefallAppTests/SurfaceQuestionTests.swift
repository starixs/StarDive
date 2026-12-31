import Foundation
import FreefallCore
import Testing
@testable import FreefallApp

@MainActor
struct SurfaceQuestionTests {
    private struct Samples: Decodable {
        struct Sample: Decodable {
            let timer: UISurface
            let question: Question
            struct Question: Decodable {
                let text: String
                let options: [String]
            }
        }
        let cases: [Sample]
    }

    private func sample() throws -> Samples.Sample {
        let root = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().deletingLastPathComponent()
        let url = root.appendingPathComponent("protocol/client-contract/surface_question_cases.json")
        let samples = try JSONDecoder().decode(Samples.self, from: Data(contentsOf: url))
        return try #require(samples.cases.first)
    }

    private func setup() -> (AppState, IslandSession) {
        let state = onboardingState()
        state.onboarded = true
        state.status = .connected
        state.tasks = []
        state.live = true
        state.liveReady = true
        return (state, IslandSession(state: state))
    }

    private func patch(_ s: AppState) {
        s.surfaceStore.apply(UISurface(surfaceID: "days", op: "patch_data", placement: "island",
                                       lifecycle: "ephemeral", fallbackText: "", data: .object(["name": .string("B")])))
    }

    @Test(arguments: [false, true])
    func questionAndTimer(_ surfaceFirst: Bool) throws {
        let (state, island) = setup()
        let fixture = try sample()
        let text = surfaceFirst ? fixture.question.text : "Which day?"
        let options = surfaceFirst ? fixture.question.options : ["Saturday", "Sunday"]
        if surfaceFirst { state.surfaceStore.apply(fixture.timer) }
        state.showAnswer(text, question: true, options: options)
        if !surfaceFirst { state.surfaceStore.apply(fixture.timer) }
        island.refresh()
        let initial = try #require(state.surfaceStore.ephemeralSurface)
        #expect(island.corner?.content == .text(text))
        #expect(island.cornerSize.width == 380)
        #expect(state.questionOptions == options)
        patch(state)
        island.refresh()
        #expect(island.corner?.content == .text(text))
        island.closeCorner()
        island.refresh()
        let restored = try #require(state.surfaceStore.ephemeralSurface)
        #expect(restored.createdAt == initial.createdAt)
        #expect(restored.countdowns["timer"] == initial.countdowns["timer"])
        #expect(restored.surface.data == .object(["name": .string("B")]))
        #expect(island.corner?.content == .text(fixture.timer.fallback_text))
        island.closeCorner()
        island.refresh()
        #expect(state.surfaceStore.ephemeralSurface == nil)
        #expect(island.corner == nil)
    }

    @Test func ordinaryReplyAndLateUpdate() throws {
        let (state, island) = setup()
        let fixture = try sample()
        state.surfaceStore.apply(fixture.timer)
        state.showAnswer("Timer started")
        island.refresh()
        #expect(island.corner?.content == .text(fixture.timer.fallback_text))
        state.showAnswer("Which day?", question: true)
        island.refresh()
        #expect(island.corner?.content == .text("Which day?"))
        state.showAnswer("Saturday")
        patch(state)
        island.refresh()
        #expect(island.corner?.content == .text("Saturday"))
        state.surfaceStore.apply(fixture.timer)
        island.refresh()
        #expect(island.corner?.content == .text(fixture.timer.fallback_text))
    }

    @Test func approvalAndProblemKeepPriority() throws {
        let (state, island) = setup()
        let fixture = try sample()
        state.surfaceStore.apply(fixture.timer)
        state.showAnswer("请选择", question: true, options: ["甲", "乙"])
        island.refresh()
        state.overlay.model.requestConfirm(id: "one", summary: "Continue?", countdown: 10)
        patch(state)
        island.refresh()
        #expect(island.corner?.phase == .approval)
        state.overlay.model.answerConfirm(false)
        state.showProblem("Stopped")
        island.refresh()
        #expect(island.corner?.phase == .problem)
    }

    @Test func stoppedQuestionDoesNotReopen() throws {
        let (state, island) = setup()
        state.surfaceStore.apply(try sample().timer)
        state.showAnswer("Which day?", question: true, options: ["Saturday", "Sunday"])
        island.refresh()
        island.send(.stop)
        patch(state)
        island.refresh()
        #expect(island.corner == nil)
        #expect(state.questionOptions.isEmpty)
    }

    @Test func closingAnOldQuestionCannotDismissItsSameTextReplacement() throws {
        let (state, island) = setup()
        state.surfaceStore.apply(try sample().timer)
        state.showAnswer("Which day?", question: true, options: ["Saturday", "Sunday"])
        island.refresh()
        let prior = state.answerRevision
        state.showAnswer("Which day?", question: true, options: ["Saturday", "Sunday"])
        island.closeCorner()
        island.refresh()
        #expect(island.corner?.content == .text("Which day?"))
        #expect(island.corner?.revision != prior)
    }

    @Test func sameWordsInAnotherTaskRejectOldChoice() throws {
        let (state, island) = setup()
        state.surfaceStore.apply(try sample().timer)
        state.showAnswer("Which day?", question: true, options: ["Saturday", "Sunday"])
        island.refresh()
        let earlier = state.answerRevision
        #expect(island.canChooseQuestion(earlier))
        // The new task can retire the question before replacing its text.
        state.questionOptions = []
        state.progress(.thinking)
        island.refresh()
        patch(state)
        island.refresh()
        #expect(island.corner == nil)
        state.showAnswer("Which day?", question: true, options: ["Saturday", "Sunday"])
        island.refresh()
        #expect(!island.canChooseQuestion(earlier))
        #expect(island.canChooseQuestion(state.answerRevision))
        state.overlay.model.requestConfirm(id: "another", summary: "Continue?", countdown: 10)
        #expect(!island.canChooseQuestion(state.answerRevision))
        state.overlay.model.answerConfirm(false)
    }

    @Test(arguments: [false, true])
    func answeredCardCannotReturnAfterClosingAnotherQuestion(_ immediate: Bool) throws {
        let (state, island) = setup()
        let timer = try sample().timer
        state.surfaceStore.apply(timer)
        state.showAnswer("First?", question: true, options: ["One", "Two"])
        island.refresh()
        let prior = state.answerRevision
        // An answer clears question ownership. The two updates may share a display refresh.
        state.showAnswer("One")
        if !immediate { island.refresh() }
        state.showAnswer("Second?", question: true, options: ["Three", "Four"])
        island.refresh()
        #expect(!island.canChooseQuestion(prior))
        #expect(island.canChooseQuestion(state.answerRevision))
        island.closeCorner()
        island.refresh()
        #expect(island.corner == nil)
        patch(state)
        island.refresh()
        #expect(island.corner == nil)

        // A new card can reuse the same wire ID.
        state.surfaceStore.apply(timer)
        island.refresh()
        #expect(island.corner?.content == .text(timer.fallback_text))
    }

    @Test func replacingAnUnansweredQuestionKeepsTheTimer() throws {
        let (state, island) = setup()
        let timer = try sample().timer
        state.surfaceStore.apply(timer)
        state.showAnswer("First?", question: true, options: ["One", "Two"])
        island.refresh()
        state.showAnswer("Updated?", question: true, options: ["Three", "Four"])
        island.refresh()
        island.closeCorner()
        island.refresh()
        #expect(island.corner?.content == .text(timer.fallback_text))
    }
}
