import Foundation
import Testing
import FreefallClient
import FreefallCore
@testable import FreefallApp

@MainActor
@Test func stalePendingTicketDoesNotClearANewRequest() {
    let state = onboardingState()
    state.provider = Doubao.name
    state.model = Doubao.model
    state.doubaoLive = true
    state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
    let s = ClientSession(config: SessionConfig())
    state.session = s
    state.wire(s)
    state.pendingText = ["旧请求"]
    let old = state.pendingTicket
    state.pendingText = []
    state.pendingText = ["新请求"]
    state.expirePending(old)
    #expect(state.pendingText == ["新请求"])
    state.expirePending(state.pendingTicket)
    #expect(state.pendingText.isEmpty && state.draft == "新请求")
    #expect(state.arkCaptureIssue != nil)
}

@MainActor
@Test func seedProfileUsesOneKeyAndKeepsLocalSpeechAndTwoModes() {
    let state = onboardingState()
    state.applyBrainSettings = {}
    state.defaults.removeObject(forKey: "doubaoLive")
    state.chooseModel(Doubao.name)
    #expect(state.providerSpec == LiveProviders.doubao && state.usesDoubaoLive && !state.live)
    #expect(state.keyAccountsForBrain == [Doubao.key])
    state.voiceLocal = true
    #expect(state.voiceKeptLocal && state.brainArguments.contains("--stt"))
    #expect(state.recipients(includeLive: true) == ["Volcengine Ark (Doubao)"])
    #expect(BrainLaunch.provider(named: "Doubao (Ark)").vendor == "ark")
    #expect(InputMode.allCases == [.drive, .background])
    #expect(InputMode.allCases.map(\.arkTitle) == [
        tr("前台", "Drive"), tr("后台", "Background")
    ])
    for mode in InputMode.allCases {
        #expect(!mode.arkHint.isEmpty)
    }
    #expect(state.mode == .drive)
    #expect(InputMode.fromPersisted("guide") == .drive)
    #expect(InputMode.fromPersisted("dry-run") == .drive)
    #expect(InputMode.fromPersisted(nil) == .drive)
    #expect(InputMode.fromPersisted("background") == .background)
}
