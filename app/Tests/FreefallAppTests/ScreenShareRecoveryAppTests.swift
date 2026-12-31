import Foundation
import Testing
@testable import FreefallApp
@testable import FreefallClient
@testable import FreefallCore

private final class ScreenRecoveryStubMic: MicrophoneStreaming {
    var deviceID: UInt32?
    var onChunk: ((Data) -> Void)?
    var onLevel: ((Double) -> Void)?
    var hasInputDevice = true
    func start() throws {}
    func stop() {}
}

private func deliverCapturedFrame(_ client: ClientSession) {
    client.events.frame(CapturedFrame(
        jpeg: Data(),
        seq: 1,
        ts: 1,
        width: 64,
        height: 40,
        display: DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 64, heightPt: 40, scale: 1)
    ))
}

@MainActor
@Suite struct ScreenShareRecoveryAppTests {
    @Test func midSessionCaptureStartErrorClearsWhenRealFramesResumeAfterArkFrameReady() {
        let suite = "ScreenShareRecoveryAppTests.mid-session.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let state = AppState(store: store, mic: ScreenRecoveryStubMic(), edition: .openSource)
        state.provider = Doubao.name
        state.model = Doubao.model
        state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
        state.recordReadiness = { _ in }
        state.startAudioWatch = { _ in { } }
        #expect(state.usesSeedModel)

        let client = ClientSession(config: SessionConfig(), overlay: state.overlay)
        defer { client.close() }
        state.session = client
        state.status = .connected
        state.arkFrameReady = true
        state.wire(client)

        let message = "Screen capture failed. Try reconnecting."
        client.events.error(ErrorEvent(code: "capture_start", message: message))

        #expect(state.arkCaptureIssue == message)
        #expect(state.answerIsProblem && state.answer == message && state.problemPane == .privacy)
        #expect(state.overlay.model.state == .error)
        #expect(state.overlay.model.labelText == CompanionNotice.fit(message))

        // 1) A frame without `noteScreenFrame()` (`lastScreenFrameAt == nil`) must NOT clear the issue.
        deliverCapturedFrame(client)
        #expect(state.arkCaptureIssue == message)
        #expect(state.answerIsProblem && state.overlay.model.state == .error)

        // 2) While `screenCaptureRefused` is latched, resumed frames must NOT clear `arkCaptureIssue`.
        store.set(true, forKey: PermissionRepair.refusedKey)
        client.noteScreenFrame()
        deliverCapturedFrame(client)
        #expect(state.arkCaptureIssue == message)
        #expect(state.answerIsProblem && state.overlay.model.state == .error)
        store.removeObject(forKey: PermissionRepair.refusedKey)

        // 3) Once a real resumed frame arrives without refusal, all matching UI error state clears.
        client.noteScreenFrame()
        deliverCapturedFrame(client)
        #expect(state.arkCaptureIssue == nil)
        #expect(state.answer == nil && !state.answerIsProblem && state.problemPane == nil)
        #expect(state.barDetail.isEmpty)
        #expect(state.overlay.model.state == .idle)

        // 4) When Live is active, clearing the capture error restores `.listening` instead of `.idle`.
        let longMessage = "Screen capture failed after display reconfiguration. Please wait or reconnect."
        state.live = true
        client.events.error(ErrorEvent(code: "capture_start", message: longMessage))
        #expect(state.arkCaptureIssue == longMessage)
        #expect(state.overlay.model.state == .error)

        client.noteScreenFrame()
        deliverCapturedFrame(client)
        #expect(state.arkCaptureIssue == nil)
        #expect(state.answer == nil && !state.answerIsProblem)
        #expect(state.overlay.model.state == .listening)

        // 5) Unrelated answer/overlay errors and active confirmations are NOT cleared by resumed frames.
        state.live = false
        client.events.error(ErrorEvent(code: "capture_start", message: message))
        state.showProblem("Blocked for safety", pane: .general)
        state.overlay.model.showError("Blocked for safety")
        client.noteScreenFrame()
        deliverCapturedFrame(client)
        #expect(state.arkCaptureIssue == nil)
        #expect(state.answerIsProblem && state.answer == "Blocked for safety")
        #expect(state.overlay.model.state == .error)
        #expect(state.overlay.model.labelText == CompanionNotice.fit("Blocked for safety"))

        client.events.error(ErrorEvent(code: "capture_start", message: message))
        state.overlay.model.confirm = BuddyModel.Confirm(id: "c1", summary: "Check action", total: 10, start: 0)
        client.noteScreenFrame()
        deliverCapturedFrame(client)
        #expect(state.arkCaptureIssue == nil)
        #expect(state.overlay.model.confirm != nil)
        #expect(state.overlay.model.state == .error)
        state.overlay.model.answerConfirm(false)
    }
}
