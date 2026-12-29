import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

@MainActor
struct SessionRecoveryTests {
    @Test func failedTapRecoveryStopsAndRetiresOnlyThatSession() async throws {
        var config = SessionConfig()
        config.captureEnabled = false
        let poster = RecordingPoster()
        let s = ClientSession(config: config, overlay: nil, poster: poster)
        defer { s.close() }
        var disconnected = 0
        s.events.disconnected = { _ in disconnected += 1 }
        s.start(installTap: { _ in true }, ready: {})
        let tap = try #require(s.tap)
        #expect(tap.handleTapDisabled(type: .tapDisabledByTimeout, reenable: { true }))
        #expect(!s.stopped)
        try #require(s.executor.execute(.hold(key: "shift"), mapping: nil).ok)
        s.queue = [WireCommand(cmdID: "delayed", line: "hold control", mode: "drive")]
        var nacks = 0
        s.connection.sentTap = { if $0.type == EventType.inputNack { nacks += 1 } }
        #expect(!tap.handleTapDisabled(type: .tapDisabledByUserInput, reenable: { false }))
        s.resumeInput()
        #expect(s.stopped)
        #expect(s.executor.cancelled)
        s.pump()
        #expect(s.inFlight == nil)
        await withCheckedContinuation { continuation in
            DispatchQueue.main.async { continuation.resume() }
        }
        #expect(disconnected == 1 && nacks == 1)
        #expect(!s.inputUnfinished)
        #expect(poster.log.map { $0.0.kind } == [.keyDown, .keyUp])
        #expect(!s.sendText("synthetic"))
        s.resumeInput()
        #expect(s.stopped)
    }

    @Test func releaseReceiptOmitsFailedKeysButAttemptsTheRest() {
        final class PartialPoster: EventPoster {
            var attempted: [String] = []
            func post(_ event: OSEvent, to target: PostTarget) throws {
                guard event.kind == .keyUp, let key = event.key else { return }
                attempted.append(key)
                if key == "control" { throw PostError.createFailed("key_up") }
            }
        }
        let poster = PartialPoster()
        let executor = Executor(mode: .drive, poster: poster)
        executor.held.keys = ["shift", "control"]
        #expect(executor.releaseAll() == ["shift"])
        #expect(poster.attempted == ["control", "shift"])
        #expect(executor.held.isEmpty)
    }

    @Test func droppedCruiseFrameInvalidatesOldMappingAndRebasesHeartbeat() {
        let s = ClientSession(config: SessionConfig(), overlay: nil, poster: RecordingPoster())
        let transport = URLSession(configuration: .ephemeral)
        defer { s.close(); transport.invalidateAndCancel() }
        let socket = transport.webSocketTask(with: s.connection.url)
        s.connection.task = socket
        s.connection.urlSession(transport, webSocketTask: socket, didOpenWithProtocol: nil)
        s.connection.task = nil
        s.connection.maxInFlightVideo = 1
        var complete: ((Error?) -> Void)?
        s.connection.mediaSender = { _, done in complete = done }
        var delivered: [CapturedFrame] = []
        s.events.frame = { delivered.append($0) }
        let display = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 300, heightPt: 200, scale: 1)
        func frame(_ seq: UInt32, _ changed: [Int]) -> CapturedFrame {
            CapturedFrame(jpeg: Data([0xff, 0xd8]), seq: seq, ts: Double(seq), width: 300, height: 200,
                          display: display, changedRect: changed, tileDiffRatio: 0, diffTiles: [])
        }
        s.sendFrame(frame(1, [0, 0, 300, 200]))
        s.sendFrame(frame(2, [10, 10, 32, 32]))
        #expect(s.connection.droppedFrames == 1)
        #expect(s.frames.isEmpty && s.history.latest == nil)
        complete?(nil)
        var inspect = frame(3, [])
        inspect.cropRegion = [100, 100, 100, 100]
        s.sendFrame(inspect)
        #expect(s.frames.isEmpty && s.history.latest == nil)
        complete?(nil)
        s.sendFrame(frame(4, []))
        #expect(delivered.map(\.seq) == [1, 4])
        #expect(delivered.last?.changedRect == [0, 0, 300, 200])
        #expect(delivered.last?.diffTiles == nil && delivered.last?.tileDiffRatio == nil)
        #expect(s.frames[1] == nil && s.frames[4] != nil)
        complete?(nil)
        s.sendFrame(frame(5, []))
        #expect(delivered.last?.changedRect == [])
    }

    @Test func textReceiptRequiresTransportAndExcludesHistoryReplay() {
        let s = ClientSession(config: SessionConfig(), overlay: nil, poster: RecordingPoster())
        defer { s.close() }
        var receipts = 0
        s.events.userTextSent = { receipts += 1 }
        s.sendText("not connected")
        #expect(receipts == 0)
        s.connection.sentTap = { _ in }
        s.sendText("history", replay: true)
        #expect(receipts == 0)
        s.sendText("synthetic")
        #expect(receipts == 1)
    }

    @Test func droppedTalkAudioDiscardsOnlyTheDamagedUtterance() {
        var config = SessionConfig()
        config.captureEnabled = false
        let s = ClientSession(config: config, overlay: nil, poster: RecordingPoster())
        defer { s.close() }
        s.handle(Envelope(type: EventType.sessionCreated, ts: 0, data: ["session": "test", "discard_audio": true]))
        var ends: [Envelope] = []
        s.connection.sentTap = { if $0.type == EventType.inputAudioEnd { ends.append($0) } }
        s.connection.maxInFlightAudio = 1
        var complete: ((Error?) -> Void)?
        s.connection.mediaSender = { _, done in complete = done }
        s.beginTalk()
        s.sendAudio(Data([0, 0]), seq: 1)
        s.sendAudio(Data([0, 0]), seq: 2)
        complete?(nil)
        #expect(!s.endAudio())
        #expect(ends.count == 1 && ends.first?.data["discard"] == .bool(true))
        s.beginTalk()
        s.sendAudio(Data([0, 0]), seq: 3)
        complete?(nil)
        #expect(s.endAudio())
        #expect(ends.count == 2 && ends.last?.data["discard"] == nil)
    }
}
