import Foundation
import Testing
@testable import FreefallApp
@testable import FreefallClient
import FreefallCore

private final class TaskTokenLimitTestMic: MicrophoneStreaming {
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
struct TaskTokenLimitTests {
    @Test(arguments: [AppEdition.official, .openSource])
    func taskTokenLimitDefaultsToUnlimitedPersistsFiniteBudgetsAndExportsEnv(edition: AppEdition) throws {
        let suite = "TaskTokenLimitTests.\(UUID().uuidString)"
        let store = try #require(UserDefaults(suiteName: suite))
        defer { store.removePersistentDomain(forName: suite) }

        let state = AppState(store: store, edition: edition)
        var settingsApplied = 0
        state.applyBrainSettings = { settingsApplied += 1 }

        // Default is Unlimited (0) and untouched brainEnvironment has no override key.
        #expect(state.taskTokenLimit == 0)
        #expect(state.brainEnvironment["FREEFALL_LIVE_MAX_TOKENS"] == nil)
        #expect(AppState.taskTokenLimitOptions.map(\.tokens) == [0, 1_000_000, 2_000_000, 5_000_000])

        // Adjustable to 1M, 2M, 5M, and back to Unlimited (0).
        state.taskTokenLimit = 1_000_000
        #expect(state.taskTokenLimit == 1_000_000)
        #expect(state.brainEnvironment["FREEFALL_LIVE_MAX_TOKENS"] == "1000000")
        #expect(settingsApplied == 1)

        state.taskTokenLimit = 2_000_000
        #expect(state.taskTokenLimit == 2_000_000)
        #expect(state.brainEnvironment["FREEFALL_LIVE_MAX_TOKENS"] == "2000000")
        #expect(settingsApplied == 2)

        state.taskTokenLimit = 5_000_000
        #expect(state.taskTokenLimit == 5_000_000)
        #expect(state.brainEnvironment["FREEFALL_LIVE_MAX_TOKENS"] == "5000000")
        #expect(settingsApplied == 3)

        // Passed through BrainLaunch.childEnvironment in both official and open-source editions.
        let childEnv = BrainLaunch.childEnvironment(
            base: [:],
            keys: [:],
            providerSpec: state.providerSpec,
            extraEnv: state.brainEnvironment,
            edition: edition
        )
        #expect(childEnv["FREEFALL_LIVE_MAX_TOKENS"] == "5000000")

        // Persisted across relaunch; invalid stored value falls back to default Unlimited (0).
        let reloaded = AppState(store: store, edition: edition)
        #expect(reloaded.taskTokenLimit == 5_000_000)
        #expect(reloaded.brainEnvironment["FREEFALL_LIVE_MAX_TOKENS"] == "5000000")

        store.set(-99, forKey: "taskTokenLimit")
        let normalized = AppState(store: store, edition: edition)
        #expect(normalized.taskTokenLimit == 0)

        // Changing taskTokenLimit while awaiting a checkpoint/confirmation reply (`turnProgress == .question`)
        // defers restarting the brain until the question/turn concludes so in-flight state is never wiped.
        var deferredApplies = 0
        normalized.applyBrainSettings = { deferredApplies += 1 }
        normalized.progress(.question)
        #expect(!normalized.canApplyTaskTokenLimitNow)
        normalized.taskTokenLimit = 1_000_000
        #expect(normalized.brainEnvironment["FREEFALL_LIVE_MAX_TOKENS"] == "1000000")
        #expect(deferredApplies == 0)

        normalized.progress(.idle)
        #expect(normalized.canApplyTaskTokenLimitNow)
        #expect(deferredApplies == 1)

        // Deferred apply also flushes cleanly after an active task finishes (`taskUpdated` + `label = .idle`),
        // even when `turnProgress` became `.idle` before `tasks` cleared `current`.
        normalized.status = .connected
        normalized.brainSession = "s-limit"
        normalized.label = .working
        normalized.taskUpdated(TaskUpdated(taskID: "1", state: "active", title: "长任务", notes: nil, origin: "user"))
        #expect(!normalized.canApplyTaskTokenLimitNow)

        normalized.taskTokenLimit = 2_000_000
        #expect(deferredApplies == 1)

        normalized.taskUpdated(TaskUpdated(taskID: "1", state: "stopped", title: "长任务", notes: nil, origin: "user"))
        #expect(deferredApplies == 1)  // `label` is still `.working`
        normalized.label = .idle
        #expect(normalized.canApplyTaskTokenLimitNow)
        #expect(deferredApplies == 2)
    }

    @Test func settingVisibilityRespectsOfficialAndStarDiveModes() throws {
        let officialSuite = "TaskTokenLimitTests.vis.official.\(UUID().uuidString)"
        let officialStore = try #require(UserDefaults(suiteName: officialSuite))
        defer { officialStore.removePersistentDomain(forName: officialSuite) }
        let official = AppState(store: officialStore, edition: .official)
        // Official edition always runs StarDive and must expose the setting even before sign-in.
        #expect(official.showsTaskTokenLimitSetting)

        let ossSuite = "TaskTokenLimitTests.vis.oss.\(UUID().uuidString)"
        let ossStore = try #require(UserDefaults(suiteName: ossSuite))
        defer { ossStore.removePersistentDomain(forName: ossSuite) }
        let oss = AppState(store: ossStore, edition: .openSource)
        oss.applyBrainSettings = {}

        oss.provider = "Demo"
        #expect(!oss.usesStarDive)
        #expect(!oss.showsTaskTokenLimitSetting)

        oss.provider = "OpenAI"
        oss.liveProvider = LiveProviders.appDefault
        #expect(!oss.usesStarDive)
        #expect(!oss.showsTaskTokenLimitSetting)

        oss.liveProvider = LiveProviders.qwenDirect
        #expect(oss.usesStarDive)
        #expect(oss.showsTaskTokenLimitSetting)
    }

    @Test func invalidWriteOnDefaultDoesNotRestartAndVoiceBusyDefersApply() throws {
        let suite = "TaskTokenLimitTests.guard.\(UUID().uuidString)"
        let store = try #require(UserDefaults(suiteName: suite))
        defer { store.removePersistentDomain(forName: suite) }

        let state = AppState(store: store, edition: .official)
        var applies = 0
        state.applyBrainSettings = { applies += 1 }

        // Assigning an invalid value while already at the default must not persist or restart the brain.
        state.taskTokenLimit = -99
        #expect(state.taskTokenLimit == AppState.defaultTaskTokenLimit)
        #expect(store.object(forKey: "taskTokenLimit") == nil)
        #expect(applies == 0)

        // Active push-to-talk listening defers restarting the brain until listening stops.
        state.listening = true
        #expect(!state.canApplyTaskTokenLimitNow)
        state.taskTokenLimit = 1_000_000
        #expect(applies == 0)

        state.listening = false
        #expect(state.canApplyTaskTokenLimitNow)
        #expect(applies == 1)

        // Pending voice-only high-risk confirmation during continuous Live defers brain restart
        // both while confirmation is pending AND while continuous Live remains open.
        let client = ClientSession(config: SessionConfig(), overlay: state.overlay)
        state.status = .connected
        state.brainSession = "s-confirm"
        state.live = true
        state.session = client
        state.wire(client)
        client.events.confirmationShown(ConfirmRequest(
            confirmID: "cf-1", cmdID: "c1", summary: "删除文件", countdown: 30
        ))
        #expect(!state.canApplyTaskTokenLimitNow)
        state.taskTokenLimit = 2_000_000
        #expect(applies == 1)

        client.events.confirmationAnswered("cf-1", false)
        // Continuous Live is still active, so brain must NOT restart yet.
        #expect(!state.canApplyTaskTokenLimitNow)
        #expect(applies == 1)

        // Ending continuous Live clears the last blocker and flushes the deferred apply once.
        state.endLive(notify: false)
        #expect(state.canApplyTaskTokenLimitNow)
        #expect(applies == 2)
    }

    @Test func continuousLiveAndWantsLiveDeferApplyUntilFullyIdle() throws {
        let suite = "TaskTokenLimitTests.live.\(UUID().uuidString)"
        let store = try #require(UserDefaults(suiteName: suite))
        defer { store.removePersistentDomain(forName: suite) }

        let state = AppState(store: store, edition: .official)
        var applies = 0
        var liveAtApply: [Bool] = []
        state.applyBrainSettings = {
            applies += 1
            liveAtApply.append(state.live)
        }

        // 1) Active idle continuous Live must block immediate brain restart and flush when Live ends.
        state.live = true
        #expect(!state.canApplyTaskTokenLimitNow)
        state.taskTokenLimit = 1_000_000
        #expect(state.brainEnvironment["FREEFALL_LIVE_MAX_TOKENS"] == "1000000")
        #expect(applies == 0)

        state.endLive(notify: false)
        #expect(state.canApplyTaskTokenLimitNow)
        #expect(applies == 1)
        #expect(liveAtApply == [false])

        // 2) Pending wantsLive (awaiting disclosure consent before opening Live) also defers.
        state.wantsLive = true
        #expect(!state.canApplyTaskTokenLimitNow)
        state.taskTokenLimit = 2_000_000
        #expect(applies == 1)

        state.wantsLive = false
        #expect(state.canApplyTaskTokenLimitNow)
        #expect(applies == 2)

        // 3) Pausing mic with keepTask: true while a Live task is draining stays deferred until task finishes.
        let client = ClientSession(config: SessionConfig(), overlay: state.overlay)
        state.status = .connected
        state.brainSession = "s-drain"
        state.session = client
        state.wire(client)
        state.live = true
        state.label = .working
        state.taskUpdated(TaskUpdated(taskID: "t-drain", state: "active", title: "长任务", notes: nil, origin: "user"))
        state.taskTokenLimit = 5_000_000
        #expect(applies == 2)

        state.pauseListening(keepTask: true)
        #expect(!state.live)
        #expect(!state.canApplyTaskTokenLimitNow)
        #expect(applies == 2)

        state.taskUpdated(TaskUpdated(taskID: "t-drain", state: "done", title: "长任务", notes: nil, origin: "user"))
        state.label = .idle
        #expect(state.canApplyTaskTokenLimitNow)
        #expect(applies == 3)
    }

    @Test func drainingLiveClearThroughPendingAudioPausesNotifiesAppStateAndFlushes() throws {
        let suite = "TaskTokenLimitTests.drainingLive.\(UUID().uuidString)"
        let store = try #require(UserDefaults(suiteName: suite))
        defer { store.removePersistentDomain(forName: suite) }

        let mic = TaskTokenLimitTestMic()
        let state = AppState(store: store, mic: mic, edition: .official)
        state.quietSessions = true
        state.onboarded = true
        state.raixisStatus = .signedIn(RaixisAccount.Profile(
            email: "u@example.com", displayName: "User", credits: 100,
            realtimeAvailable: true, stardiveAvailable: true
        ))
        state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
        state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
        state.recordReadiness = { _ in }
        state.startAudioWatch = { _ in {} }

        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.inputTap = false
        cfg.captureEnabled = false
        let client = ClientSession(config: cfg, overlay: state.overlay)
        defer { client.close() }
        state.session = client
        state.wire(client)
        state.status = .connected
        state.arkFrameReady = true
        client.handle(Envelope(type: EventType.sessionCreated, ts: 0, data: [
            "session": "s-drain-live",
            "discard_audio": true,
        ]))

        var applies = 0
        state.applyBrainSettings = { applies += 1 }

        // Start real continuous Live and put a task in flight so pauseListening(keepTask: true)
        // enters drainingLiveProvider with drainingExplicit == false and records pendingAudioPauses.
        state.setLive(true)
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisStarDive),
        ]))
        client.handle(Envelope(type: EventType.labelUpdated, ts: 2, data: ["label": "Working"]))

        state.taskTokenLimit = 2_000_000
        #expect(!state.canApplyTaskTokenLimitNow)
        #expect(applies == 0)

        state.pauseListening(keepTask: true)
        #expect(!state.live)
        #expect(client.hasDrainingLive)
        #expect(!state.canApplyTaskTokenLimitNow)
        #expect(applies == 0)

        // Even once label returns to idle, drainingLiveProvider still blocks restart until the
        // server acknowledges live.state(on: false, task_active: false) through pendingAudioPauses.
        state.label = .idle
        state.progress(.idle)
        #expect(!state.canApplyTaskTokenLimitNow)
        #expect(applies == 0)

        // Incoming audio-pause acknowledgement takes the pendingAudioPauses early-return branch
        // in ClientSession; AppState must observe drainingLiveChanged(false) and flush immediately.
        client.handle(Envelope(type: EventType.liveState, ts: 3, data: [
            "on": false,
            "provider": .string(LiveProviders.raixisStarDive),
            "task_active": false,
        ]))
        #expect(!client.hasDrainingLive)
        #expect(state.canApplyTaskTokenLimitNow)
        #expect(applies == 1)
    }

    @Test func nestedAcceptDisclosureIntoEndLiveDoesNotFlushPrematurely() throws {
        let suite = "TaskTokenLimitTests.nestedSuppress.\(UUID().uuidString)"
        let store = try #require(UserDefaults(suiteName: suite))
        defer { store.removePersistentDomain(forName: suite) }

        let mic = TaskTokenLimitTestMic()
        let state = AppState(store: store, mic: mic, edition: .official)
        state.quietSessions = true
        state.onboarded = true
        state.autoStartBrain = true
        state.brainURL = "not-a-url"
        state.raixisStatus = .signedIn(RaixisAccount.Profile(
            email: "u@example.com", displayName: "User", credits: 100,
            realtimeAvailable: true, stardiveAvailable: true
        ))
        state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
        state.recordReadiness = { _ in }
        state.startAudioWatch = { _ in {} }
        state.brainIsRunning = { false }

        // Request Live before consent is accepted -> wantsLive == true, deferring token limit apply.
        state.setLive(true)
        #expect(state.wantsLive)
        #expect(state.needsDisclosure)

        var applies = 0
        var overlayStateAtApply: [BuddyState] = []
        state.applyBrainSettings = {
            applies += 1
            overlayStateAtApply.append(state.overlay.model.state)
        }

        state.taskTokenLimit = 1_000_000
        #expect(applies == 0)

        // acceptDisclosure() enters suppression depth=1, calls setLive(true) -> connect() ->
        // openSession() -> endLiveWithoutSession() -> nested endLive(notify: false) (depth=2 -> 1).
        // Flush must wait until acceptDisclosure() finishes unwinding, AFTER endLiveWithoutSession()
        // sets overlay.model.state = .error.
        state.acceptDisclosure(connectIfNeeded: true)
        #expect(!state.live)
        #expect(applies == 1)
        #expect(overlayStateAtApply == [.error])
    }
}
