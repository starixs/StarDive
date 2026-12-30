import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore
@testable import FreefallApp

@MainActor
@Suite("Self-Quit AppState Integration")
struct SelfQuitTests {
    @Test("app.quit clears Corner Answer and immediately invokes quitApp without delay or alerts")
    func appQuitClearsAnswerAndQuitsImmediately() {
        let state = onboardingState()
        state.onboarded = true
        state.status = .connected
        state.showAnswer("确定要退出 StarDive 吗？", question: true)

        var quitCount = 0
        state.quitApp = { quitCount += 1 }

        let client = ClientSession(config: SessionConfig())
        state.session = client
        state.wire(client)

        client.events.appQuit(AppQuitEvent(reason: "user_request"))

        #expect(quitCount == 1)
        #expect(state.answer == nil)
        #expect(state.questionOptions.isEmpty)
        #expect(!state.answerIsProblem)
    }

    @Test("Stale session, firstLook, and demo runs never trigger quitApp")
    func appQuitIgnoredDuringDemoFirstLookOrStaleSession() {
        let state = onboardingState()
        state.onboarded = true
        var quitCount = 0
        state.quitApp = { quitCount += 1 }

        let oldClient = ClientSession(config: SessionConfig())
        let activeClient = ClientSession(config: SessionConfig())
        state.session = oldClient
        state.wire(oldClient)
        state.session = activeClient
        state.wire(activeClient)

        // Stale session ignored
        oldClient.events.appQuit(AppQuitEvent(reason: "user_request"))
        #expect(quitCount == 0)

        // firstLook ignored
        state.firstLook = true
        activeClient.events.appQuit(AppQuitEvent(reason: "user_request"))
        #expect(quitCount == 0)
        state.firstLook = false

        // demo running ignored
        state.demo = .running
        activeClient.events.appQuit(AppQuitEvent(reason: "user_request"))
        #expect(quitCount == 0)
        state.demo = .idle

        // quietSessions (--self-test) ignored and withoutCapture disables allowsAppQuit
        state.quietSessions = true
        activeClient.events.appQuit(AppQuitEvent(reason: "user_request"))
        #expect(quitCount == 0)

        var base = SessionConfig()
        base.allowsAppQuit = true
        #expect(!AppState.withoutCapture(base, drawOnScreen: false).allowsAppQuit)
    }
}
