import CoreVideo
import Foundation
import ScreenCaptureKit
import Testing
@testable import FreefallClient
@testable import FreefallCore

private func makeRecoveryLogStore(_ prefix: String) throws -> (URL, ClientLogStore) {
    let dir = FileManager.default.temporaryDirectory.appendingPathComponent("\(prefix)-\(UUID().uuidString)")
    try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    let store = ClientLogStore(logURL: dir.appendingPathComponent("client.log"), mirrorToOSLog: false)
    return (dir, store)
}

@Suite struct ScreenShareRecoveryClientTests {
    @Test func snapshotErrorStreakTriggersRestartAfterThreeAndResetsOnHealthyFrame() throws {
        let (dir, logStore) = try makeRecoveryLogStore("snap-streak")
        defer { try? FileManager.default.removeItem(at: dir) }

        let area = SecureFieldMaskTests.area
        let cap = ScreenCapturer(options: CaptureOptions(), clock: SessionClock()) { _ in }
        cap.display = area
        cap.fullDisplay = area
        cap.secureFields = { _ in .mask([]) }
        cap.captureLogger = logStore

        var stopErrors: [NSError] = []
        cap.onStop = { err in stopErrors.append(err as NSError) }

        let transient = NSError(domain: SCStreamErrorDomain, code: -3821, userInfo: nil)
        cap.handleSnapshotError(transient)
        cap.handleSnapshotError(transient)
        #expect(cap.snapshotFailureStreak == 2)
        #expect(stopErrors.isEmpty)

        // A blank frame is NOT healthy and must not reset the failure streak.
        let pb = try SecureFieldMaskTests.white()
        cap.process(pb, status: .blank, displayTime: nil, captured: 1.0)
        #expect(cap.snapshotFailureStreak == 2)

        // A healthy complete frame resets the streak back to 0.
        cap.process(pb, status: .complete, displayTime: nil, captured: 2.0)
        #expect(cap.snapshotFailureStreak == 0)

        // Two errors after a healthy frame still do not trigger restart; an idle frame also resets.
        cap.handleSnapshotError(transient)
        cap.handleSnapshotError(transient)
        #expect(cap.snapshotFailureStreak == 2 && stopErrors.isEmpty)
        cap.process(pb, status: .idle, displayTime: nil, captured: 3.0)
        #expect(cap.snapshotFailureStreak == 0)

        // Three consecutive non-interruption errors trigger streamStopped and reset streak.
        cap.handleSnapshotError(transient)
        cap.handleSnapshotError(transient)
        #expect(stopErrors.isEmpty)
        cap.handleSnapshotError(transient)
        #expect(cap.snapshotFailureStreak == 0)
        #expect(stopErrors.count == 1)
        #expect(stopErrors.first?.domain == SCStreamErrorDomain && stopErrors.first?.code == -3821)

        // Once stopped, further snapshot errors neither increment streak nor fire onStop.
        cap.stop()
        cap.handleSnapshotError(transient)
        cap.handleSnapshotError(transient)
        cap.handleSnapshotError(transient)
        #expect(cap.snapshotFailureStreak == 0 && stopErrors.count == 1)

        let logs = logStore.readTail()
        #expect(logs.contains("screenshot capture failed domain=\(SCStreamErrorDomain) code=-3821 streak=3"))
        #expect(logs.contains("screenshot failure streak reached 3; restarting capture stream"))
    }

    @Test func snapshotSignalsPermissionInterruptionWhenPreflightTurnsFalse() throws {
        let (dir, logStore) = try makeRecoveryLogStore("snap-preflight")
        defer { try? FileManager.default.removeItem(at: dir) }

        var opts = CaptureOptions()
        opts.preflight = { false }
        let cap = ScreenCapturer(options: opts, clock: SessionClock()) { _ in }
        cap.captureLogger = logStore
        cap.snapshotFilter = SCContentFilter()

        var stopReasons: [ScreenCaptureInterruption] = []
        cap.onStop = { err in
            if let reason = ScreenCaptureInterruption.reason(for: err) {
                stopReasons.append(reason)
            }
        }

        var gotBuffer: CVPixelBuffer? = try SecureFieldMaskTests.white()
        var called = false
        cap.snapshot(SCStreamConfiguration()) { pb in
            called = true
            gotBuffer = pb
        }

        #expect(called && gotBuffer == nil)
        #expect(stopReasons == [.permission])
        #expect(logStore.readTail().contains("Screen Recording preflight false"))
    }

    @Test @MainActor func endDisplaySharingAndHeldFramesLogSanitizedReasonCodes() throws {
        let (dir, logStore) = try makeRecoveryLogStore("session-diag")
        defer { try? FileManager.default.removeItem(at: dir) }

        let session = ClientSession(config: SessionConfig())
        defer { session.close() }
        session.logger = logStore

        session.heldFrames(.webPageHidden, since: session.clock.now() - 3)
        session.heldFrames(nil, since: 0)
        session.endDisplaySharing("display_changed")

        let logs = logStore.readTail()
        #expect(logs.contains("[WARNING] [capture] frames held reason=webPageHidden"))
        #expect(logs.contains("[INFO] [capture] frames hold cleared"))
        #expect(logs.contains("[WARNING] [capture] display sharing ended reason=display_changed"))
        // Only the concise enum case name is written, never verbose prose or screen content.
        #expect(!logs.contains(SecureFieldMask.Hold.webPageHidden.rawValue))
    }

    @Test @MainActor func initialTransientCaptureStartFailureSchedulesRetryWhileReportingError() {
        let session = ClientSession(config: SessionConfig())
        defer { session.close() }
        let source = session.newCapturer()
        session.capturer = source
        session.capturing = true

        var errors: [ErrorEvent] = []
        session.events.error = { errors.append($0) }

        let transient = NSError(domain: SCStreamErrorDomain, code: -3815, userInfo: nil)
        session.captureStartFailed(source, error: transient, permitted: true)

        #expect(!session.capturing)
        #expect(session.captureRestart != nil && session.captureRestarts == 1)
        #expect(errors == [ErrorEvent(code: "capture_start", message: "Screen capture failed. Try reconnecting.")])

        // If displays are asleep on initial start, defer restart until wake without firing a timer yet.
        let sleeping = ClientSession(config: SessionConfig())
        defer { sleeping.close() }
        let sleepSource = sleeping.newCapturer()
        sleeping.capturer = sleepSource
        sleeping.screensAsleep = true
        sleeping.captureStartFailed(sleepSource, error: transient, permitted: true)
        #expect(sleeping.captureRestart == nil && sleeping.captureRestarts == 1)
        sleeping.screensWoke()
        #expect(sleeping.captureRestart != nil && sleeping.captureRestarts == 2)
    }
}
