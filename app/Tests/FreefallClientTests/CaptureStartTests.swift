import Foundation
import Testing
@testable import FreefallClient
import FreefallCore

/// Synthetic discovery and failure callbacks. Never ask macOS to enumerate screen content.
@MainActor
@Suite struct CaptureStartTests {
    @Test func automaticCaptureCannotPromptBeforeDiscovery() async {
        var config = SessionConfig()
        config.sharedDisplayID = 7
        config.capture.preflight = { false }
        config.capture.discover = {
            Issue.record("ScreenCaptureKit discovery can prompt")
            throw ScreenCaptureInterruption.permission
        }
        let session = ClientSession(config: config)
        defer { session.close() }
        // A frame from the old stream cannot authorize its replacement.
        session.noteScreenFrame()
        session.captureRestarts = 1
        var errors: [ErrorEvent] = []
        session.events.error = { errors.append($0) }
        let reason: ScreenCaptureInterruption = await withCheckedContinuation { done in
            session.events.captureInterrupted = { done.resume(returning: $0) }
            session.startCapture()
        }
        #expect(reason == .permission)
        #expect(errors == [ErrorEvent(code: "capture_start", message: "Check Screen Recording permission")])
        #expect(!session.capturing && session.captureRestart == nil)
    }

    @Test func matchingServerTextCannotRaiseALocalPermissionEvent() {
        let session = ClientSession(config: SessionConfig())
        var errors: [ErrorEvent] = []
        session.events.error = { errors.append($0) }
        session.events.captureInterrupted = { _ in Issue.record("Remote error treated as local permission state") }
        let message = ScreenCapturer.needsScreenRecording
        let data: JSONValue = ["code": .string("capture_start"), "message": .string(message)]
        session.handle(Envelope(type: EventType.error, ts: 0, data: data))
        #expect(errors == [ErrorEvent(code: "capture_start", message: message)])
    }

    @Test func screenChoiceOverridesPointer() {
        var config = SessionConfig()
        config.captureEnabled = false
        config.sharedDisplayID = 123456
        #expect(ClientSession(config: config).configCapture().displayID == 123456)
    }

    @Test func reportsOneActionableErrorPerFailureAndAllowsRetry() {
        let config = SessionConfig()
        let session = ClientSession(config: config)
        let source = ScreenCapturer(options: session.configCapture(), clock: session.clock) { _ in }
        session.capturer = source
        session.capturing = true
        var errors: [ErrorEvent] = []
        session.events.error = { errors.append($0) }
        let refused = NSError(domain: "StarDive", code: 2)
        session.captureStartFailed(source, error: refused, permitted: false)
        session.captureStartFailed(source, error: refused, permitted: false)
        #expect(!session.capturing)
        #expect(errors == [ErrorEvent(code: "capture_start", message: "Check Screen Recording permission")])
        session.captureStartFailed(source, error: refused, permitted: true)
        #expect(errors.count == 1)
        let retry = session.newCapturer()
        session.capturer = retry
        session.captureStartFailed(retry, error: refused, permitted: true)
        #expect(errors.last?.message == "Screen capture failed. Try reconnecting.")
    }

    @Test func ignoresLateFailureAfterReplacementOrClose() {
        let session = ClientSession(config: SessionConfig())
        let old = ScreenCapturer(options: CaptureOptions(), clock: session.clock) { _ in }
        let current = ScreenCapturer(options: CaptureOptions(), clock: session.clock) { _ in }
        session.capturer = current
        session.capturing = true
        var errors: [ErrorEvent] = []
        session.events.error = { errors.append($0) }
        let failure = NSError(domain: "Test", code: 1)
        session.captureStartFailed(old, error: failure, permitted: false)
        #expect(session.capturing && errors.isEmpty)
        session.close()
        session.captureStartFailed(current, error: failure, permitted: true)
        #expect(session.capturing && errors.isEmpty)
    }
}

/// No capturer, permission query, window or run-loop timer.
@Suite struct PermissionFrameEvidenceTests {
    let date = Date(timeIntervalSince1970: 1_000)

    func recent(_ evidence: PermissionFrameEvidence, now: Double = 11, wallAge: Double = 1,
                connected: Bool = true, capturing: Bool = true, stopped: Bool = false, held: Bool = false,
                frameTime: Double = 10, seq: UInt32 = 7, display: UInt32? = 2) -> Bool {
        var history = FrameHistory()
        history.record(seq: 7, ts: frameTime, changedRect: [])
        return evidence.recent(now: now, date: date.addingTimeInterval(wallAge), connected: connected,
                               capturing: capturing, stopped: stopped, held: held,
                               frame: history.latest, seq: seq, display: display) != nil
    }

    @Test func aFrameNeedsBothClocksAndTheCurrentCapture() {
        var e = PermissionFrameEvidence()
        e.reset(at: 1)
        #expect(!recent(e))
        e.record(seq: 7, captured: 10, received: date)
        #expect(recent(e, now: 15, wallAge: 5))
        #expect(!recent(e, now: 15.01))
        #expect(!recent(e, wallAge: 600))  // asleep while uptime barely moved
        #expect(!recent(e, wallAge: -1))
        #expect(!recent(e, now: 9))
        #expect(!recent(e, connected: false))
        #expect(!recent(e, capturing: false))
        #expect(!recent(e, stopped: true))
        #expect(!recent(e, held: true))
        #expect(!recent(e, seq: 8))
        #expect(!recent(e, display: nil))
        e.record(seq: 7, captured: 3, received: date)
        #expect(!recent(e))  // an old frame delivered just now
    }

    @Test func retriesAndResumesDiscardEarlierFrames() {
        var e = PermissionFrameEvidence()
        for start in [1.0, 12.0, 23.0] {
            let sent = start + 1
            e.reset(at: start)
            #expect(!recent(e, now: sent, frameTime: sent))
            e.record(seq: 7, captured: start, received: date)
            #expect(!recent(e, now: sent, frameTime: sent))
            e.record(seq: 7, captured: sent, received: date)
            #expect(recent(e, now: sent, frameTime: sent))
        }
    }
}
