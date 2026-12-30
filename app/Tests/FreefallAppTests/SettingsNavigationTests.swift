@testable import FreefallClient
import FreefallCore
import Testing
@testable import FreefallApp

@Test func SettingsNavigationKeepsLegacyDestinationsInFourSections() {
    typealias Pane = SettingsView.Pane
    #expect(Pane.sections == [.general, .models, .privacy, .about])
    #expect(Pane.allCases.allSatisfy { Pane.sections.contains($0.section) })
    #expect(Pane.shortcuts.section == .general)
    #expect(Pane.voice.section == .models)
    #expect(Pane.safety.section == .privacy)
    #expect(Pane.sections.allSatisfy { $0.section == $0 })
    #expect(Pane.sections.flatMap(\.destinations).map(\.rawValue) ==
            ["General", "Shortcuts", "Models", "Voice", "Privacy", "Safety", "About"])
    for pane in Pane.allCases {
        #expect(pane.destinations == pane.section.destinations)
    }
}

@MainActor
@Test func SettingsNavigationShowsOnlyTheSelectedSharingScope() {
    let state = onboardingState()
    state.sharedDisplayID = nil
    #expect(state.sharingScope == tr("共享一个屏幕（开始共享时鼠标所在屏幕）", "Share one screen (pointer screen at start)"))
    state.sharedDisplayID = 777_777
    #expect(state.sharingScope == tr("共享一个屏幕（显示器 777777）", "Share one screen (Display 777777)"))
}

@MainActor
@Test func noSpeechHeardLocalizesAndOpensVoiceSettings() throws {
    let state = onboardingState()

    state.speechModel = "sensevoice:small"
    state.voiceLanguage = ""
    let audioDecision = CompanionNotice.classify(
        ErrorEvent(code: "audio", message: "No speech heard", terminal: true, category: "voice"),
        taskActive: false
    )
    #expect(audioDecision.paneClass == .voice)
    #expect(audioDecision.notice.short == "No speech heard")
    #expect(audioDecision.notice.full == "No speech heard")

    let bareAudio = CompanionNotice.error(code: "audio", message: "", category: "voice")
    #expect(bareAudio.short == tr("未能识别语音", "I could not hear that"))

    // Receiving the brain's audio error routes Settings to Voice and updates overlay + card regardless of prose wording.
    let session = ClientSession(config: SessionConfig(), overlay: state.overlay)
    state.session = session
    state.wire(session)
    session.handle(try Envelope(type: EventType.error, ts: 0,
                                data: JSONValue.from(ErrorEvent(code: "audio", message: "No speech heard", terminal: true, category: "voice"))))
    #expect(state.answerIsProblem)
    #expect(state.problemSettingsPane == .voice)
    #expect(state.overlay.model.labelText == "No speech heard")

    // Non-voice task error routes back to General; privacy/capture issues route to Privacy.
    session.handle(try Envelope(type: EventType.error, ts: 0,
                                data: JSONValue.from(ErrorEvent(code: "task", message: "HTTP 429 rate limit", terminal: true, category: "network"))))
    #expect(state.problemSettingsPane == .general)
    state.arkCaptureIssue = "screen recording denied"
    #expect(state.problemSettingsPane == .privacy)
}

@MainActor
@Test func disablingModelVisibilityRetiresTheOldDisplaySession() {
    let state = onboardingState()
    state.quietSessions = true
    state.letModelSeeFreefall = true
    state.consent = Disclosure.Consent()
    var config = SessionConfig()
    config.capture.includeOwnWindows = true
    let old = ClientSession(config: config)
    state.session = old
    state.letModelSeeFreefall = true
    #expect(state.session === old)
    state.letModelSeeFreefall = false
    #expect(state.session == nil)
    #expect(state.needsDisclosure)
}
