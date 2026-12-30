import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Synthetic workspace and clock. Never open apps or query system focus.
@Suite struct DriveActivationTests {
    private let path = "/Applications/Canvas.app"
    private let pid: pid_t = 7321

    private func executor() -> Executor {
        let e = Executor(mode: .drive, poster: RecordingPoster())
        e.resolveOpen = { _ in .app(path: path) }
        e.frontmostPID = { nil }
        e.frontmostBundleID = { nil }
        e.frontmostWait = 0
        return e
    }

    @Test(arguments: ["effect_unknown", "open_timeout"])
    func receiptWithoutActivationIsNotSuccess(_ failure: String) {
        let e = executor()
        var attempts = 0
        e.taskOpens = .init()
        e.performOpen = { _, _ in
            attempts += 1
            return failure
        }
        let result = e.execute(.open(target: "Canvas"), mapping: nil)
        #expect(!result.ok && result.error == "effect_unknown")
        #expect(result.via == "workspace" && result.postedAt != nil)
        #expect(e.taskOpens?.lastApp == nil && attempts == 1)
    }

    @Test func successfulDriveOpenReportsActivationEvenWithoutAName() {
        let e = executor()
        e.performOpen = { _, activate in activate ? nil : "open_failed" }
        e.runningPID = { _ in nil }
        let result = e.execute(.open(target: "Canvas"), mapping: nil)
        #expect(result.ok && result.observed["front"] == "1")
        #expect(result.observed["opened_app"] == nil)
    }

    @Test func waitsForTheLaunchedInstanceWithoutReopening() {
        let e = executor()
        var now = Date()
        var front: pid_t = 27
        var waits = 0
        e.frontmostWait = 0.2
        e.frontmostPID = { front }
        e.waitNow = { now }
        e.waitSleep = { interval in
            waits += 1
            now.addTimeInterval(Double(interval) / 1_000_000)
            front = pid
        }
        let url = URL(fileURLWithPath: path)
        #expect(e.confirmActivation(path: path, url: url, pid: pid, terminated: false))
        #expect(waits == 1)
        #expect(e.confirmActivation(path: path, url: url, pid: pid, terminated: false))
        #expect(waits == 1)
        #expect(!e.confirmActivation(path: path, url: url, pid: pid, terminated: true))
        #expect(!e.confirmActivation(path: path, url: nil, pid: pid, terminated: false))
        #expect(!e.confirmActivation(path: path, url: URL(fileURLWithPath: "/Else/Canvas.app"), pid: pid, terminated: false))
    }

    @Test func missingActivationOrInterruptionDoesNotConfirm() {
        let e = executor()
        let url = URL(fileURLWithPath: path)
        e.frontmostPID = { 27 }
        #expect(!e.confirmActivation(path: path, url: url, pid: pid, terminated: false))
        e.frontmostWait = 0.2
        e.waitSleep = { [weak e] _ in e?.cancelled = true }
        #expect(!e.confirmActivation(path: path, url: url, pid: pid, terminated: false))
        #expect(e.cancelled)
    }
}
