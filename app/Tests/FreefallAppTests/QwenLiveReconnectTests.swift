import Foundation
import Testing
@testable import FreefallApp
@testable import FreefallClient
import FreefallCore

private final class StubMic: MicrophoneStreaming {
    var deviceID: UInt32?
    var onChunk: ((Data) -> Void)?
    var onLevel: ((Double) -> Void)?
    var hasInputDevice = true
    var starts = 0
    var stops = 0
    func start() throws { starts += 1 }
    func stop() { stops += 1 }
}

@MainActor
struct QwenLiveReconnectTests {
    @Test func transientClassificationDistinguishesDropsFromRefusals() {
        // Retryable transient transport errors
        #expect(AppState.isTransientLiveError("live session closed"))
        #expect(AppState.isTransientLiveError("锐识实时服务暂不可用，请稍后重试。"))
        #expect(AppState.isTransientLiveError("锐识实时连接失败，请检查网络和登录状态。"))
        #expect(AppState.isTransientLiveError("ProviderError: Qwen realtime connection timed out"))
        #expect(AppState.isTransientLiveError("WebSocket connection refused (HTTP 503)"))

        // Non-retryable auth / billing / permission / limit errors
        #expect(!AppState.isTransientLiveError("锐识登录已过期，请重新登录。"))
        #expect(!AppState.isTransientLiveError("锐识积分不足，请充值后恢复监听。"))
        #expect(!AppState.isTransientLiveError("请确认锐识账号已开通千问实时语音。"))
        #expect(!AppState.isTransientLiveError("锐识实时连接过多，请关闭其他监听后重试。"))
        #expect(!AppState.isTransientLiveError("锐识实时服务拒绝了请求，请检查模型权限。"))
        #expect(!AppState.isTransientLiveError("no Qwen API key (set DASHSCOPE_API_KEY or QWEN_API_KEY)"))
        #expect(!AppState.isTransientLiveError("HTTP 401 Unauthorized"))
        #expect(!AppState.isTransientLiveError("HTTP 403 Forbidden"))
    }

    @Test func hostedQwenLiveRetriesTransientDropWithBackoffAndCancelsOnPause() throws {
        let suite = "QwenLiveReconnectTests.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let mic = StubMic()
        let state = AppState(store: store, mic: mic, edition: .official)
        state.onboarded = true
        state.raixisStatus = .signedIn(RaixisAccount.Profile(
            email: "u@example.com", displayName: "User", credits: 100,
            realtimeAvailable: true, stardiveAvailable: true
        ))
        state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
        state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
        state.recordReadiness = { _ in }
        state.startAudioWatch = { _ in { } }

        let clock: TimeInterval = 10
        state.audioClock = { clock }
        var scheduled: [(TimeInterval, DispatchWorkItem)] = []
        state.scheduleReconnect = { delay, work in scheduled.append((delay, work)) }

        let client = ClientSession(config: SessionConfig(), overlay: state.overlay)
        var sent: [Envelope] = []
        client.connection.sentTap = { sent.append($0) }
        client.connection.mediaTap = { _ in }
        state.session = client
        state.wire(client)
        state.status = .connected
        state.arkFrameReady = true

        state.setLive(true)
        #expect(state.live && sent.last?.type == EventType.liveStart)

        // Acknowledge live session ready
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisStarDive)
        ]))
        #expect(state.liveReady)

        // Simulate transient gateway drop (4503 / network drop)
        client.handle(Envelope(type: EventType.liveState, ts: 2, data: [
            "on": false,
            "provider": .string(LiveProviders.raixisStarDive),
            "error": .string("锐识实时服务暂不可用，请稍后重试。"),
        ]))
        #expect(state.live && !state.liveReady)
        #expect(scheduled.count == 1 && scheduled[0].0 == 1)
        #expect(mic.stops == 0)

        // Audio captured while disconnected must NOT be sent or buffered for replay
        let beforeRecoveryFrames = client.connection.sentFrames
        mic.onChunk?(Data(repeating: 1, count: 640))
        #expect(client.connection.sentFrames == beforeRecoveryFrames)

        // Fire first retry -> sends live.start again, and once acknowledged fresh audio flows without replaying downtime audio
        scheduled[0].1.perform()
        #expect(sent.filter { $0.type == EventType.liveStart }.count == 2)
        client.handle(Envelope(type: EventType.liveState, ts: 2.5, data: [
            "on": true, "provider": .string(LiveProviders.raixisStarDive)
        ]))
        #expect(state.liveReady)
        #expect(client.connection.sentFrames == beforeRecoveryFrames)
        mic.onChunk?(Data(repeating: 2, count: 640))
        #expect(client.connection.sentFrames == beforeRecoveryFrames + 1)

        // Second transient drop backs off to 2s
        client.handle(Envelope(type: EventType.liveState, ts: 3, data: [
            "on": false,
            "provider": .string(LiveProviders.raixisStarDive),
            "error": .string("live session closed"),
        ]))
        #expect(scheduled.count == 2 && scheduled[1].0 == 2)

        // User pauses while backoff timer is pending -> cancels retry cleanly
        state.pauseListening()
        #expect(!state.live && state.listeningPaused)
        #expect(scheduled[1].1.isCancelled)
        #expect(mic.stops == 1)
    }

    @Test func hostedQwenLiveDoesNotRetryBillingOrAuthRefusal() {
        let suite = "QwenLiveReconnectTests.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let mic = StubMic()
        let state = AppState(store: store, mic: mic, edition: .official)
        state.onboarded = true
        state.raixisStatus = .signedIn(RaixisAccount.Profile(
            email: "u@example.com", displayName: "User", credits: 100,
            realtimeAvailable: true, stardiveAvailable: true
        ))
        state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
        state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
        state.recordReadiness = { _ in }
        state.startAudioWatch = { _ in { } }

        var scheduled = 0
        state.scheduleReconnect = { _, _ in scheduled += 1 }

        let client = ClientSession(config: SessionConfig(), overlay: state.overlay)
        state.session = client
        state.wire(client)
        state.status = .connected
        state.arkFrameReady = true

        state.setLive(true)
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisStarDive)
        ]))
        client.handle(Envelope(type: EventType.liveState, ts: 2, data: [
            "on": false,
            "provider": .string(LiveProviders.raixisStarDive),
            "error": .string("锐识积分不足，请充值后恢复监听。"),
        ]))
        #expect(scheduled == 0)
        #expect(!state.live)
        #expect(state.answerIsProblem && state.answer?.contains("积分不足") == true)
    }

    @Test func liveErrorTextPassesThroughBrainCopyAndFallsBackByStructuredCode() {
        let samples = [
            ("missing_key", "config", "请先配置千问 API 密钥（DASHSCOPE_API_KEY）。"),
            ("realtime_timeout", "network", "ProviderError: Qwen realtime connection timed out"),
            ("live_connect_failed", "network", "Qwen realtime connection refused (HTTP 503)"),
            ("insufficient_credits", "credits", "锐识积分不足，请充值后恢复监听。"),
        ]
        for (code, cat, message) in samples {
            #expect(AppState.liveErrorText(reason: message, code: code, category: cat) == message)
        }
        // Empty or bare-code live error falls back cleanly by structured code/category without leaking bare code.
        let bareCredits = AppState.liveErrorText(reason: "insufficient_credits", code: "insufficient_credits", category: "credits")
        #expect(!bareCredits.isEmpty && bareCredits != "insufficient_credits")
        #expect(bareCredits.contains(tr("积分", "credits")))

        let bareAuth = AppState.liveErrorText(reason: "", code: "auth_expired", category: "auth")
        #expect(!bareAuth.isEmpty && bareAuth.contains(tr("登录", "expired")))
    }

    @Test func transientClassificationHandlesGranularQwenErrorCodes() {
        #expect(AppState.isTransientLiveError("锐识实时语音连接超时，请稍后重试。"))
        #expect(AppState.isTransientLiveError("千问实时语音连接超时，请稍后重试。"))
        #expect(AppState.isTransientLiveError("千问实时服务暂不可用，请稍后重试。"))
        #expect(AppState.isTransientLiveError("千问实时连接已断开，请重试。"))
        #expect(AppState.isTransientLiveError("千问实时响应超时，请稍后重试。"))
        #expect(AppState.isTransientLiveError("WebSocket close 4503"))

        #expect(!AppState.isTransientLiveError("锐识实时语音请求无效，请更新客户端或稍后重试。"))
        #expect(!AppState.isTransientLiveError("锐识实时请求过于频繁，请稍后重试。"))
        #expect(!AppState.isTransientLiveError("千问 API 密钥无效或已过期，请检查密钥设置。"))
        #expect(!AppState.isTransientLiveError("千问账户欠费或额度不足，请充值后再试。"))
        #expect(!AppState.isTransientLiveError("当前千问 API 密钥无权访问所选实时模型，请检查模型权限。"))
        #expect(!AppState.isTransientLiveError("所选千问实时模型不存在或未开通，请检查模型名称。"))
        #expect(!AppState.isTransientLiveError("当前内容未通过安全审核，请换一种说法重试。"))
        #expect(!AppState.isTransientLiveError("千问实时请求参数无效，请检查模型配置。"))
        #expect(!AppState.isTransientLiveError("HTTP 402 Payment Required"))
        #expect(!AppState.isTransientLiveError("HTTP 429 Too Many Requests"))
        #expect(!AppState.isTransientLiveError("InvalidApiKey"))
        #expect(!AppState.isTransientLiveError("Arrearage"))
        #expect(!AppState.isTransientLiveError("DataInspectionFailed"))
        #expect(!AppState.isTransientLiveError("data_inspection_failed"))
        #expect(!AppState.isTransientLiveError("WebSocket close 4422"))
        #expect(!AppState.isTransientLiveError("当前画面或内容未通过安全审核，请切换窗口或换一种说法重试。"))
    }

    @Test func voiceRetriesStopAtMaxVoiceRetriesAndResetAfterStableConnection() {
        let suite = "QwenLiveReconnectTests.maxRetries.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let mic = StubMic()
        let state = AppState(store: store, mic: mic, edition: .official)
        state.onboarded = true
        state.raixisStatus = .signedIn(RaixisAccount.Profile(
            email: "u@example.com", displayName: "User", credits: 100,
            realtimeAvailable: true, stardiveAvailable: true
        ))
        state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
        state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
        state.recordReadiness = { _ in }
        state.startAudioWatch = { _ in { } }

        var now: TimeInterval = 10
        state.audioClock = { now }
        var scheduled: [(TimeInterval, DispatchWorkItem)] = []
        state.scheduleReconnect = { delay, work in scheduled.append((delay, work)) }

        let client = ClientSession(config: SessionConfig(), overlay: state.overlay)
        client.connection.sentTap = { _ in }
        client.connection.mediaTap = { _ in }
        state.session = client
        state.wire(client)
        state.status = .connected
        state.arkFrameReady = true

        state.setLive(true)
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisStarDive)
        ]))
        #expect(state.liveReady)

        // First 5 drops schedule backoff retries (1, 2, 4, 8, 16s).
        for attempt in 1...AppState.maxVoiceRetries {
            client.handle(Envelope(type: EventType.liveState, ts: Double(attempt + 1), data: [
                "on": false,
                "provider": .string(LiveProviders.raixisStarDive),
                "error": .string("live session closed"),
            ]))
            #expect(state.live)
            #expect(scheduled.count == attempt)
            scheduled.last?.1.perform()
        }

        // Next drop exceeds maxVoiceRetries -> stops retrying, ends live, and surfaces error.
        client.handle(Envelope(type: EventType.liveState, ts: 10, data: [
            "on": false,
            "provider": .string(LiveProviders.raixisStarDive),
            "error": .string("live session closed"),
        ]))
        #expect(scheduled.count == AppState.maxVoiceRetries)
        #expect(!state.live)
        #expect(mic.stops == 1)
        #expect(state.answerIsProblem)

        // Stable connection (>= 30s) resets retry count back to 1s backoff.
        scheduled.removeAll()
        state.answer = nil
        state.answerIsProblem = false
        state.setLive(true)
        client.handle(Envelope(type: EventType.liveState, ts: 20, data: [
            "on": true, "provider": .string(LiveProviders.raixisStarDive)
        ]))
        now += 35
        client.handle(Envelope(type: EventType.liveState, ts: 55, data: [
            "on": false,
            "provider": .string(LiveProviders.raixisStarDive),
            "error": .string("live session closed"),
        ]))
        #expect(scheduled.count == 1 && scheduled[0].0 == 1)
    }

    @Test func structuredLiveStateErrorCategoryBlocksTransientRetriesRegardlessOfProse() {
        let suite = "QwenLiveReconnectTests.structuredCategory.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let mic = StubMic()
        let state = AppState(store: store, mic: mic, edition: .official)
        state.onboarded = true
        state.raixisStatus = .signedIn(RaixisAccount.Profile(
            email: "u@example.com", displayName: "User", credits: 100,
            realtimeAvailable: true, stardiveAvailable: true
        ))
        state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
        state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
        state.recordReadiness = { _ in }
        state.startAudioWatch = { _ in { } }
        var scheduled = 0
        state.scheduleReconnect = { _, _ in scheduled += 1 }

        let client = ClientSession(config: SessionConfig(), overlay: state.overlay)
        client.connection.sentTap = { _ in }
        client.connection.mediaTap = { _ in }
        state.session = client
        state.wire(client)
        state.status = .connected
        state.arkFrameReady = true

        state.setLive(true)
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisStarDive)
        ]))
        // Even with generic "live session closed" prose, structured error_category="credits" must stop retrying!
        client.handle(Envelope(type: EventType.liveState, ts: 2, data: [
            "on": false,
            "provider": .string(LiveProviders.raixisStarDive),
            "error": .string("live session closed"),
            "error_code": .string("insufficient_credits"),
            "error_category": .string("credits"),
        ]))
        #expect(scheduled == 0)
        #expect(!state.live)
        #expect(state.answerIsProblem && state.answer == "live session closed")
        #expect(state.problemSettingsPane == .models)
    }
}
