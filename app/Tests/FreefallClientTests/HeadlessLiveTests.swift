import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Public #1182: the command-line client starts Live but never opens the
/// microphone, yet its overlay showed Listening. Offline: brain events are
/// handed to the session directly, no socket, no microphone.
@MainActor @Suite struct HeadlessLiveTests {
    func session(sendsMicrophone: Bool) -> ClientSession {
        var cfg = SessionConfig()
        cfg.sendsMicrophone = sendsMicrophone
        return ClientSession(config: cfg, overlay: OverlayController())
    }

    func liveOn(_ s: ClientSession) {
        s.handle(Envelope(type: EventType.liveState, ts: 0, data: ["on": true, "provider": "fake:x"]))
    }

    func label(_ s: ClientSession, _ l: String) {
        s.handle(Envelope(type: EventType.labelUpdated, ts: 0, data: ["label": .string(l)]))
    }

    @Test func aClientWithoutAMicrophoneNeverShowsListening() {
        let s = session(sendsMicrophone: false)
        liveOn(s)
        #expect(s.live != nil)  // Live is on
        #expect(s.overlay?.model.state == .idle)
        label(s, "Listening")
        #expect(s.overlay?.model.state == .idle)
        label(s, "Working")  // every other label is shown as before
        #expect(s.overlay?.model.state == .working)
    }

    @Test func theAppWithItsMicrophoneStillShowsListening() {
        let s = session(sendsMicrophone: true)
        liveOn(s)
        #expect(s.overlay?.model.state == .listening)
        label(s, "Thinking")
        label(s, "Listening")
        #expect(s.overlay?.model.state == .listening)
    }

    @Test func userActivityOnlyShowsListeningWhileTheMicrophoneIsOpen() {
        let activity = Envelope(type: EventType.liveActivity, ts: 1, data: ["who": "user", "active": true])
        let cli = session(sendsMicrophone: false)
        var received = false
        cli.events.liveActivity = { received = $0.active }
        liveOn(cli)
        cli.handle(activity)
        #expect(received)
        #expect(cli.overlay?.model.state == .idle)
        label(cli, "Working")
        cli.handle(activity)
        #expect(cli.overlay?.model.state == .working)

        let app = session(sendsMicrophone: true)
        liveOn(app)
        app.microphoneOpen = { false }
        label(app, "Listening")
        app.handle(activity)
        #expect(app.overlay?.model.state == .idle)
        app.microphoneOpen = { true }
        app.handle(activity)
        #expect(app.overlay?.model.state == .listening)
    }

    @Test func onlyListeningIsReplaced() {
        #expect(ClientSession.shownLabel("Listening", microphoneOpen: false) == "Idle")
        #expect(ClientSession.shownLabel("Listening", microphoneOpen: true) == "Listening")
        for other in ["Thinking", "Working", "Paused", "Waiting for you", "Idle"] {
            #expect(ClientSession.shownLabel(other, microphoneOpen: false) == other)
            #expect(ClientSession.shownLabel(other, microphoneOpen: true) == other)
        }
        #expect(SessionConfig().sendsMicrophone)  // the app's default
    }

    /// Even if the app says its mic is open, a client that streams none
    /// never shows Listening.
    @Test func noMicrophoneWinsOverTheAppsAnswer() {
        let s = session(sendsMicrophone: false)
        s.microphoneOpen = { true }
        liveOn(s)
        label(s, "Listening")
        #expect(s.overlay?.model.state == .idle)
    }

    @Test(arguments: [LiveProviders.doubao, LiveProviders.raixisRealtime])
    func spokenPermissionBelongsToOneVisibleRequest(provider: String) throws {
        let s = session(sendsMicrophone: true)
        let model = try #require(s.overlay?.model)
        s.overlay?.islandMode = true
        var now = 100.0
        model.clock = { now }
        model.injectedReason = { nil }
        var decisions: [String] = []
        var log: [String] = []
        model.onConfirm = { id, yes in if yes { decisions.append(id) } }
        model.onLog = { log.append($0) }
        let speech = FakeSpeech()
        s.speaker = speech
        s.microphoneOpen = { true }
        s.startLive(provider: provider)
        s.handle(Envelope(type: EventType.liveState, ts: 0, data: ["on": true, "provider": .string(provider)]))
        func request(_ id: String, voice: Bool = true) {
            s.handle(Envelope(type: EventType.confirmRequest, ts: 1, data: [
                "confirm_id": .string(id), "summary": "Send?", "countdown_s": 60, "voice": .bool(voice),
            ]))
        }
        func hear(_ id: String, _ seq: UInt32, text: String = "允许本次", final: Bool = true, role: String = "user") {
            s.handle(Envelope(type: EventType.liveTranscript, ts: 2, data: [
                "confirm_id": .string(id), "audio_seq": .number(Double(seq)), "role": .string(role),
                "text": .string(text), "final": .bool(final),
            ]))
        }
        let spoken = Data(repeating: 32, count: 1920)
        request("one")
        #expect(model.confirm?.voice == true && speech.stops == 1)
        now += 1
        s.speakLive = true
        s.say("允许本次")
        #expect(speech.spoken.isEmpty)
        s.sendLiveMicrophone(spoken, seq: 7, capturedAt: 100.2)
        s.sendLiveMicrophone(Data(count: 1920), seq: 8, capturedAt: now)
        hear("one", 7)
        hear("one", 8)
        s.sendAudio(spoken, seq: 9)  // push-to-talk has no live capture provenance
        hear("one", 9)
        s.sendLiveMicrophone(spoken, seq: 1, capturedAt: now)
        hear("one", 1, text: "不允许本次")
        hear("one", 1, text: "确定吗？")
        hear("one", 1, text: "确定，删掉吧")
        hear("one", 1, final: false)
        hear("one", 1, role: "agent")
        hear("other", 1)
        s.handle(Envelope(type: EventType.liveTranscript, ts: 2, data: [
            "role": "user", "text": "允许本次", "final": true,
        ]))
        #expect(decisions.isEmpty && model.confirm?.id == "one")
        hear("one", 1)
        #expect(decisions == ["one"] && model.confirm == nil)
        #expect(log.contains("confirmation one approved (voice)"))
        hear("one", 1)
        request("two")
        now += 1
        hear("two", 1)
        hear("one", 1)
        s.sendLiveMicrophone(spoken, seq: 2, capturedAt: now)
        model.injectedReason = { "busy" }
        hear("two", 2)
        model.injectedReason = { nil }
        hear("two", 2)
        s.sendLiveMicrophone(spoken, seq: 3, capturedAt: now)
        now += 10
        hear("two", 3)
        #expect(decisions == ["one"] && model.confirm?.id == "two")
        model.answerConfirm(false)
        var unavailable = false
        s.events.confirmationUnavailable = { unavailable = true }
        request("manual", voice: false)
        // Non-voice requests (typing tasks, Qwen mode, MCP) stay open for dialogue text confirmation
        // instead of auto-declining, while still blocking voice/click/key/program approval.
        #expect(!unavailable)
        #expect(model.confirm?.id == "manual" && model.confirm?.voice == false)
        now += 1
        s.sendLiveMicrophone(spoken, seq: 4, capturedAt: now)
        hear("manual", 4)
        #expect(decisions == ["one"] && model.confirm?.id == "manual")
        for source in [BuddyModel.ConfirmSource.click, .key, .accessibility, .program, .voice] {
            model.answerConfirm(true, source: source)
        }
        #expect(decisions == ["one"] && model.confirm?.id == "manual")
        #expect(model.answerConfirmText("确认吗？") == .unrecognized)
        #expect(decisions == ["one"] && model.confirm?.id == "manual")
        #expect(model.answerConfirmText("同意") == .approved)
        #expect(decisions == ["one", "manual"] && model.confirm == nil)
        request("stopped")
        now += 1
        s.sendLiveMicrophone(spoken, seq: 5, capturedAt: now)
        s.stopLive()
        hear("stopped", 5)
        #expect(decisions == ["one", "manual"])
    }
}

extension HeadlessLiveTests {
    @Test func seedMicrophonePreservesSilenceAndBargeInButCancelsDelayedPlayback() {
        final class Output: LiveVoiceOutput {
            func play(_ pcm: Data) {}
            func flush() {}
        }
        let s = session(sendsMicrophone: true)
        s.voice = Output()
        s.speakLive = true
        s.startLive(provider: LiveProviders.seedRealtime)
        s.handle(Envelope(type: EventType.liveState, ts: 1, data: ["on": true, "provider": .string(LiveProviders.seedRealtime)]))
        var sentPCM = Data()
        s.connection.mediaTap = { sentPCM.append($0.payload) }
        let playback = (0..<1920).map { Int16(3000 * sin(Double($0 * $0) * 0.0002)) * 4 }
        let echo = playback[317..<1277].map { $0 / 4 }
        let user = (0..<960).map { Int16(8000 * sin(Double($0) * 0.09)) }
        let silence = Data(count: 1920)
        let pcm = PCMChunker.littleEndian
        for part in [Array(playback.prefix(960)), Array(playback.suffix(960))] {
            s.receiveMedia(MediaFrame(kind: .voice, ts: 1, seq: 1, payload: pcm(part)))
        }
        let now = BuddyModel.now
        s.sendLiveMicrophone(silence, seq: 1, capturedAt: now + 0.04)
        s.sendLiveMicrophone(pcm(echo), seq: 2, capturedAt: now + 0.10)
        s.sendLiveMicrophone(pcm(zip(user, echo).map(+)), seq: 3, capturedAt: now + 0.14)
        s.sendLiveMicrophone(pcm(user), seq: 4, capturedAt: now + 0.18)
        s.sendLiveMicrophone(pcm(echo), seq: 5, capturedAt: now + 2)
        #expect(sentPCM == silence + silence + pcm(zip(user, echo).map(+)) + pcm(user) + pcm(echo))
    }

    @Test func quietBargeInSurvivesDominantEcho() {
        var filter = PlaybackEcho()
        let echo = (0..<960).map { Int16(6000 * sin(Double($0) * 0.1)) }
        let quiet = (0..<960).map { Int16(500 * sin(Double($0) * 0.23)) }
        filter.append(PCMChunker.littleEndian(echo), at: 1)
        let mixed = PCMChunker.littleEndian(zip(echo, quiet).map(+))
        let result = filter.subtract(from: mixed, capturedAt: 1.12)
        let residual = result.withUnsafeBytes { Array($0.bindMemory(to: Int16.self)) }
        #expect(residual.count == quiet.count)
        #expect(zip(residual, quiet).allSatisfy { abs(Int($0) - Int($1)) < 20 })
    }

    @Test func seedPlaybackCancelFlushesWithoutBlockingThePendingBatch() {
        final class Output: LiveVoiceOutput {
            var queued: [Data] = []
            func play(_ pcm: Data) { queued.append(pcm) }
            func flush() { queued.removeAll() }
        }
        var cfg = SessionConfig()
        cfg.seedDirect = true
        cfg.mode = .drive
        cfg.recordInputOnly = true
        cfg.sendsMicrophone = true
        let s = ClientSession(config: cfg, overlay: OverlayController())
        let output = Output()
        s.voice = output
        s.speakLive = true
        s.microphoneOpen = { true }
        s.startLive(provider: LiveProviders.seedRealtime)
        s.handle(Envelope(type: EventType.liveState, ts: 1, data: ["on": true, "provider": .string(LiveProviders.seedRealtime)]))
        let frame = MediaFrame(kind: .voice, ts: 1, seq: 1, payload: Data(count: 960))
        s.receiveMedia(frame)
        #expect(output.queued.count == 1)
        s.handle(Envelope(type: EventType.commands, ts: 1, data: [
            "cmds": [["cmd_id": "pending", "line": "wait 500", "mode": "drive"]]
        ]))
        #expect(s.inputUnfinished)
        s.handle(Envelope(type: EventType.liveActivity, ts: 2, data: [
            "who": "agent", "active": false, "interrupted": true, "cancel_actions": false
        ]))
        #expect(output.queued.isEmpty)
        s.receiveMedia(frame)
        #expect(output.queued.isEmpty)
        #expect(s.inputUnfinished)
        s.handle(Envelope(type: EventType.liveActivity, ts: 3, data: [
            "who": "agent", "active": false, "interrupted": true
        ]))
        #expect(!s.inputUnfinished)
        s.receiveMedia(frame)
        #expect(output.queued.isEmpty)
        s.stopLive()
    }

    @Test func seedRealtimeInterruptFlushesVoiceAndRequiresManualConfirmation() {
        final class Output: LiveVoiceOutput {
            var queued: [Data] = []
            func play(_ pcm: Data) { queued.append(pcm) }
            func flush() { queued.removeAll() }
        }
        let s = session(sendsMicrophone: true)
        let output = Output()
        s.voice = output
        s.speakLive = true
        s.overlay?.islandMode = true
        s.microphoneOpen = { true }
        let frame = MediaFrame(kind: .voice, ts: 1, seq: 1, payload: PCMChunker.littleEndian(Array(0..<960)))
        s.startLive(provider: LiveProviders.seedRealtime)
        s.receiveMedia(frame)
        #expect(output.queued.isEmpty)
        s.handle(Envelope(type: EventType.liveState, ts: 1, data: ["on": true, "provider": .string(LiveProviders.seedRealtime)]))
        s.receiveMedia(frame)
        #expect(output.queued == [frame.payload])
        let capture = BuddyModel.now + 0.1
        s.handle(Envelope(type: EventType.liveActivity, ts: 2, data: ["who": "agent", "active": false, "interrupted": true]))
        #expect(output.queued.isEmpty)
        var sentPCM = Data()
        s.connection.mediaTap = { sentPCM.append($0.payload) }
        s.sendLiveMicrophone(frame.payload, seq: 1, capturedAt: capture)
        #expect(sentPCM == frame.payload)
        s.handle(Envelope(type: EventType.confirmRequest, ts: 3, data: [
            "confirm_id": "manual", "summary": "Send?", "countdown_s": 60, "voice": true
        ]))
        // Voice confirmation stays disabled (`voice == false`), requiring manual dialogue text reply.
        #expect(s.overlay?.model.confirm?.id == "manual" && s.overlay?.model.confirm?.voice == false)
        s.overlay?.model.answerConfirm(false)
        s.stopLive()
        s.receiveMedia(frame)
        #expect(output.queued.isEmpty)
    }

    @Test(arguments: [LiveProviders.qwenDirect, LiveProviders.raixisStarDive, "qwen-direct:custom-fast"])
    func fastBrainDefaultsAudioInOnlyAndSupportsOptInDualChannelVoice(provider: String) throws {
        final class Output: LiveVoiceOutput {
            var queued: [Data] = []
            func play(_ pcm: Data) { queued.append(pcm) }
            func flush() { queued.removeAll() }
        }
        // 1) Default (speakLive == false): sends speak: false, drops .voice frames, keeps local TTS silent.
        let sOff = session(sendsMicrophone: true)
        let outputOff = Output()
        let speechOff = FakeSpeech()
        sOff.voice = outputOff
        sOff.speaker = speechOff
        var sentOff: [Envelope] = []
        sOff.connection.sentTap = { sentOff.append($0) }

        sOff.startLive(provider: provider)
        let startOff = try #require(sentOff.first { $0.type == EventType.liveStart }).payload(LiveStart.self)
        #expect(startOff.provider == provider)
        #expect(startOff.speak == false)

        sOff.handle(Envelope(type: EventType.liveState, ts: 1, data: ["on": true, "provider": .string(provider)]))
        let frame = MediaFrame(kind: .voice, ts: 1, seq: 1, payload: PCMChunker.littleEndian(Array(0..<480)))
        sOff.receiveMedia(frame)
        #expect(outputOff.queued.isEmpty)
        sOff.say("fast-brain subtitle only")
        #expect(speechOff.spoken.isEmpty)
        sOff.stopLive()

        // 2) Opt-in (speakLive == true): sends speak: true, plays native .voice PCM, keeps local TTS silent.
        let sOn = session(sendsMicrophone: true)
        let outputOn = Output()
        let speechOn = FakeSpeech()
        sOn.voice = outputOn
        sOn.speaker = speechOn
        sOn.speakLive = true
        var sentOn: [Envelope] = []
        sOn.connection.sentTap = { sentOn.append($0) }

        sOn.startLive(provider: provider)
        let startOn = try #require(sentOn.first { $0.type == EventType.liveStart }).payload(LiveStart.self)
        #expect(startOn.provider == provider)
        #expect(startOn.speak == true)

        sOn.handle(Envelope(type: EventType.liveState, ts: 1, data: ["on": true, "provider": .string(provider)]))
        sOn.receiveMedia(frame)
        #expect(outputOn.queued == [frame.payload])
        // Mid-call mute flushes local playback and notifies Brain via `live.playback` to stop server synthesis.
        sOn.speakLive = false
        #expect(outputOn.queued.isEmpty)
        let pbOff = try #require(sentOn.last { $0.type == EventType.livePlayback }).payload(LivePlayback.self)
        #expect(pbOff.speak == false)
        sOn.speakLive = true
        let pbOn = try #require(sentOn.last { $0.type == EventType.livePlayback }).payload(LivePlayback.self)
        #expect(pbOn.speak == true)
        sOn.say("fast-brain subtitle only")
        #expect(speechOn.spoken.isEmpty)
        sOn.stopLive()
    }

    @Test func playbackEchoSubtracts20msPackets() {
        var filter = PlaybackEcho()
        let echo = (0..<480).map { Int16(6000 * sin(Double($0) * 0.1)) }
        let quiet = (0..<480).map { Int16(500 * sin(Double($0) * 0.23)) }
        filter.append(PCMChunker.littleEndian(echo), at: 1)
        let mixed = PCMChunker.littleEndian(zip(echo, quiet).map(+))
        let result = filter.subtract(from: mixed, capturedAt: 1.08)
        let residual = result.withUnsafeBytes { Array($0.bindMemory(to: Int16.self)) }
        #expect(residual.count == quiet.count)
        #expect(zip(residual, quiet).allSatisfy { abs(Int($0) - Int($1)) < 20 })
    }

    @Test func playbackEchoConvergesOnMultiTapReverbAndResetsAfterLongGap() {
        var filter = PlaybackEcho()
        let packetLen = 480
        let totalPackets = 25
        let totalSamples = packetLen * totalPackets
        // Broadband pseudo-noise far-end signal so multi-tap reverb enters the 35%–80% NLMS branch.
        var state: UInt64 = 0x1234_5678_9ABC_DEF0
        let far: [Double] = (0..<totalSamples).map { _ in
            state = state &* 6364136223846793005 &+ 1442695040888963407
            let u = Double((state >> 33) & 0x7FFF_FFFF) / Double(0x7FFF_FFFF)
            return (u * 2.0 - 1.0) * 10_000.0
        }
        let lag = 600 // 25 ms acoustic delay
        var earlyErrEnergy = 0.0
        var lateErrEnergy = 0.0
        var lateRawEnergy = 0.0
        for p in 0..<totalPackets {
            let start = p * packetLen
            let t = 1.0 + Double(start) / 24_000.0
            let farChunk = (start..<(start + packetLen)).map { Int16(clamping: Int(far[$0].rounded())) }
            filter.append(PCMChunker.littleEndian(farChunk), at: t)
            guard start >= lag + 120 else { continue }
            var micChunk = [Int16](repeating: 0, count: packetLen)
            var rawEnergy = 0.0
            for k in 0..<packetLen {
                let idx = start + k - lag
                let e = 0.55 * far[idx] + 0.30 * far[idx - 42] + 0.18 * far[idx - 96]
                rawEnergy += e * e
                micChunk[k] = Int16(clamping: Int(e.rounded()))
            }
            let res = filter.subtract(from: PCMChunker.littleEndian(micChunk), capturedAt: t + Double(packetLen) / 24_000.0)
            let residual = res.withUnsafeBytes { Array($0.bindMemory(to: Int16.self)) }
            let errEnergy = residual.reduce(0.0) { $0 + Double($1) * Double($1) }
            if p < 7 {
                earlyErrEnergy += errEnergy
            } else if p >= totalPackets - 5 {
                lateErrEnergy += errEnergy
                lateRawEnergy += rawEnergy
            }
        }
        #expect(lateRawEnergy > 0)
        #expect(lateErrEnergy < lateRawEnergy * 0.25)
        #expect(lateErrEnergy < earlyErrEnergy)

        // After a gap >= 0.5 s, history and envelopes reset cleanly without corrupting fresh playback.
        let echo = (0..<480).map { Int16(6000 * sin(Double($0) * 0.1)) }
        let quiet = (0..<480).map { Int16(500 * sin(Double($0) * 0.23)) }
        filter.append(PCMChunker.littleEndian(echo), at: 10.0)
        let mixed = PCMChunker.littleEndian(zip(echo, quiet).map(+))
        let resAfterGap = filter.subtract(from: mixed, capturedAt: 10.08)
        let residualAfterGap = resAfterGap.withUnsafeBytes { Array($0.bindMemory(to: Int16.self)) }
        #expect(zip(residualAfterGap, quiet).allSatisfy { abs(Int($0) - Int($1)) < 20 })
    }

    @Test func wireCommandRespectsReadonlyModeAndElapsedCreditMs() throws {
        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.recordInputOnly = true
        cfg.captureEnabled = false
        let s = ClientSession(config: cfg, overlay: OverlayController())
        let display = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 640, heightPt: 400, scale: 2)
        s.recordFrame(CapturedFrame(jpeg: Data(), seq: 1, ts: 10.0, width: 640, height: 400, display: display))
        s.handle(Envelope(type: EventType.liveState, ts: 10, data: ["on": true, "provider": .string(LiveProviders.qwenDirect)]))
        var results: [CommandResult] = []
        s.connection.sentTap = { env in
            if env.type == EventType.commandResults, let batch = try? env.payload(CommandResults.self) {
                results.append(contentsOf: batch.results)
            }
        }
        s.handle(Envelope(type: EventType.commands, ts: 11, data: [
            "frame_seq": 1,
            "frame_ts": 10.0,
            "epoch": 2,
            "readonly_mode": true,
            "cmds": [
                ["cmd_id": "ro_click", "line": "click 100 100", "mode": "drive"],
                ["cmd_id": "ro_skipped", "line": "wait 10", "mode": "drive"],
            ],
        ]))
        let clickResult = try #require(results.first { $0.cmd_id == "ro_click" })
        #expect(!clickResult.ok && clickResult.error == "readonly_mode")
        let skippedResult = try #require(results.first { $0.cmd_id == "ro_skipped" })
        #expect(!skippedResult.ok && skippedResult.error == "stale_target")

        s.handle(Envelope(type: EventType.commands, ts: 12, data: [
            "frame_seq": 1,
            "frame_ts": 10.0,
            "epoch": 3,
            "cmds": [
                ["cmd_id": "credited_wait", "line": "wait 300", "mode": "drive", "elapsed_credit_ms": 350.0],
            ],
        ]))
        let waitResult = try #require(results.first { $0.cmd_id == "credited_wait" })
        #expect(waitResult.ok && waitResult.observed["via"]?.string == "noop")
    }
}
