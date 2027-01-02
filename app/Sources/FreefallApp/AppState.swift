import AppKit
import AVFoundation
import Combine
import FreefallClient
import FreefallCore
import os
import Security

/// Observes macOS sleep, display sleep, fast-user-switch session resign, and
/// screen-lock notifications so active voice listening always pauses cleanly.
final class SystemSleepLockMonitor {
    static let screenLockedNotification = Notification.Name("com.apple.screenIsLocked")
    static let workspacePauseNotifications: [Notification.Name] = [
        NSWorkspace.willSleepNotification,
        NSWorkspace.screensDidSleepNotification,
        NSWorkspace.sessionDidResignActiveNotification,
    ]

    private let workspaceCenter: NotificationCenter
    private let distributedCenter: NotificationCenter
    private var workspaceTokens: [NSObjectProtocol] = []
    private var distributedTokens: [NSObjectProtocol] = []

    init(
        workspaceCenter: NotificationCenter = NSWorkspace.shared.notificationCenter,
        distributedCenter: NotificationCenter = DistributedNotificationCenter.default(),
        onPauseTrigger: @escaping @MainActor () -> Void
    ) {
        self.workspaceCenter = workspaceCenter
        self.distributedCenter = distributedCenter
        for name in Self.workspacePauseNotifications {
            let token = workspaceCenter.addObserver(forName: name, object: nil, queue: .main) { _ in
                MainActor.assumeIsolated { onPauseTrigger() }
            }
            workspaceTokens.append(token)
        }
        let lockToken = distributedCenter.addObserver(
            forName: Self.screenLockedNotification, object: nil, queue: .main
        ) { _ in
            MainActor.assumeIsolated { onPauseTrigger() }
        }
        distributedTokens.append(lockToken)
    }

    func stop() {
        for token in workspaceTokens { workspaceCenter.removeObserver(token) }
        for token in distributedTokens { distributedCenter.removeObserver(token) }
        workspaceTokens.removeAll()
        distributedTokens.removeAll()
    }

    deinit {
        stop()
    }
}

/// One executed line and its six clocks (ms), for the popover and History.
struct Step: Identifiable, Codable, Equatable {
    enum Status: String, Codable { case done, active, waiting, todo, failed }
    var id: String  // cmd_id
    var line: String
    var text: String  // localized action, without input values
    var status: Status
    var ok = true
    var via = ""
    var see: Double?, send: Double?, think: Double?, act: Double?, app: Double?, check: Double?
    var applicationName: String?
    var result: String?
    var waitedMs: Double?  // confirmation wait inside Act
    var totalMs: Double { [see, send, think, act, app, check].compactMap { $0 }.reduce(0, +) }
}

struct TaskRecord: Identifiable, Codable, Equatable {
    /// A UUID the app assigns when it first sees the task. Older history.json
    /// records kept the brain's task id here; they still load.
    var id: String
    /// "<brain session>/<task id>": the brain numbers tasks from 1 in every
    /// session, so the raw task id is not unique. Nil in older records.
    var run: String?
    var title: String
    var state: String  // active | queued | done | stopped | interrupted
    var started: Date
    var ended: Date?
    var mode: String
    var notes: [String] = []
    var steps: [Step] = []
    var approvals: [HistoryApproval]?
    var needsInput: Bool?
    /// Keep the decision and its immediate context on screen even when the
    /// remaining plan contains more steps than the small panel can show.
    var visibleActivitySteps: ArraySlice<Step> {
        let limit = 4
        guard state == "active",
              let center = steps.firstIndex(where: { $0.status == .waiting })
                ?? steps.firstIndex(where: { $0.status == .active }) else { return steps.suffix(limit) }
        let start = max(0, min(center - 2, steps.count - limit))
        return steps[start..<min(start + limit, steps.count)]
    }

    var duration: Double? {
        if let ended { return ended.timeIntervalSince(started) }
        return state == "active" ? Date().timeIntervalSince(started) : nil
    }
    var landed: Bool { state == "done" && needsInput != true }

    var historyStatus: (glyph: Step.Status, label: String) {
        switch state {
        case "active": return (.active, "In progress")
        case "queued": return (.todo, "Queued")
        case "done": return (.done, "Completed")
        case "stopped": return (.failed, "Stopped")
        case "interrupted": return (.failed, "Interrupted")
        default: return (.todo, "Unknown status")
        }
    }
}

/// A request waiting for the brain. A string literal is a typed request.
struct PendingText: Equatable, ExpressibleByStringLiteral {
    var text: String
    var replay = false
    var originalDraft: String?
    init(text: String, replay: Bool = false) {
        self.text = text
        self.replay = replay
    }
    init(stringLiteral value: String) { self.init(text: value) }
}

/// History bookkeeping: brain events land on the record of their own run.
enum TaskBook {
    static func run(session: String?, task: String) -> String { "\(session ?? "")/\(task)" }

    /// Applies a task update; a task first seen gets a new record (fresh
    /// UUID, start time and mode) even when an older run had the same task id.
    static func update(_ t: TaskUpdated, session: String?, mode: String, in tasks: inout [TaskRecord], now: Date = Date()) {
        let key = run(session: session, task: t.task_id)
        if let i = tasks.firstIndex(where: { $0.run == key }) {
            tasks[i].state = t.state
            tasks[i].needsInput = t.needs_input
            tasks[i].title = t.title
            if let n = t.notes { tasks[i].notes = n }
            if t.state == "done" || t.state == "stopped" { tasks[i].ended = tasks[i].ended ?? now }
        } else {
            let ended: Date? = t.state == "done" || t.state == "stopped" ? now : nil
            tasks.insert(TaskRecord(id: UUID().uuidString, run: key, title: t.title, state: t.state, started: now, ended: ended,
                                    mode: mode, notes: t.notes ?? [], needsInput: t.needs_input), at: 0)
        }
        tasks = retainingHistory(tasks, session: session)
    }

    /// Keep the newest 200 finished records and this session's unfinished
    /// runs. An unfinished record of an earlier session (the app or the brain
    /// quit mid-task) never finishes, so it counts toward the 200 like a
    /// finished one instead of staying forever.
    static func retainingHistory(_ tasks: [TaskRecord], session: String?) -> [TaskRecord] {
        let prefix = run(session: session, task: "")
        var kept = 0
        return tasks.filter { task in
            if task.state == "active" || task.state == "queued", task.run?.hasPrefix(prefix) ?? false { return true }
            kept += 1
            return kept <= 200
        }
    }

    /// A closed session cannot report its last task updates. Retire only
    /// its unfinished records. Task IDs are reused by the next connection.
    @discardableResult
    static func retire(session: String?, in tasks: inout [TaskRecord], now: Date = Date()) -> Bool {
        guard let session else { return false }
        let prefix = run(session: session, task: "")
        var changed = false
        for i in tasks.indices where tasks[i].run?.hasPrefix(prefix) == true
            && (tasks[i].state == "active" || tasks[i].state == "queued") {
            tasks[i].state = "stopped"
            tasks[i].ended = now
            changed = true
        }
        return changed
    }

    /// The active task of this session (never a stale record from history).
    static func activeIndex(session: String?, in tasks: [TaskRecord]) -> Int? {
        let prefix = run(session: session, task: "")
        return tasks.firstIndex { $0.state == "active" && ($0.run?.hasPrefix(prefix) ?? false) }
    }

    /// Stop, step updates and approvals belong to the connected session.
    /// Offline previews have neither a session ID nor a run key.
    static func current(status: ConnectionStatus, session: String?, in tasks: [TaskRecord]) -> TaskRecord? {
        guard status == .connected else { return nil }
        guard let session else { return tasks.first { $0.run == nil && $0.state == "active" } }
        return activeIndex(session: session, in: tasks).map { tasks[$0] }
    }

    /// Records a finished command as a step of the active task, matching
    /// command ids within that record only.
    static func record(_ step: Step, session: String?, in tasks: inout [TaskRecord]) {
        guard let i = activeIndex(session: session, in: tasks) else { return }
        if let j = tasks[i].steps.firstIndex(where: { $0.id == step.id }) { tasks[i].steps[j] = step } else { tasks[i].steps.append(step) }
    }

    /// The step a clock report belongs to: command ids restart with each
    /// brain session, so only this session's records are searched.
    static func stepIndex(cmd: String, session: String?, in tasks: [TaskRecord]) -> (Int, Int)? {
        let prefix = run(session: session, task: "")
        for i in tasks.indices where tasks[i].run?.hasPrefix(prefix) ?? false {
            if let j = tasks[i].steps.firstIndex(where: { $0.id == cmd }) { return (i, j) }
        }
        return nil
    }
}

enum ConnectionStatus: Equatable { case off, connecting, connected, unreachable(String) }

/// The brain uses Listening between tasks even when the client microphone is closed.
struct MenuBarActivity {
    let label: BuddyState
    let microphoneOpen: Bool

    var displayLabel: BuddyState {
        guard label == .idle || label == .listening else { return label }
        return microphoneOpen ? .listening : .idle
    }

    var isActive: Bool {
        microphoneOpen || label == .thinking || label == .working || label == .waiting
    }
}

/// App-wide state. Settings persist in UserDefaults, history in Application
/// Support, API keys in the Keychain (never in files).
final class AppState: ObservableObject {
    /// Where settings persist. `--self-test` swaps in a throwaway suite before
    /// `shared` is first touched, so a test never changes the user's settings.
    /// Only the app's entry points set it. Tests pass their own store to
    /// `init(store:)` instead: tests run in parallel, and one that swapped this
    /// global changed the settings another test's AppState read.
    static var store = UserDefaults.standard
    /// Where task memory lives; `--self-test` points it at its own folder.
    static var memoryDirectory = MemoryStore.defaultDirectory
    static let shared = AppState(memory: MemoryStore(directory: memoryDirectory))

    @Published var mode: InputMode {
        didSet {
            defaults.set(mode.rawValue, forKey: "mode")
            if mode != oldValue {
                if singlePlatform { cancelCaptureInput() }
                endDoubaoLive()
                lastFailedRequest = nil
            }
            if mode != oldValue, let active = session {
                retireCurrentSession()
                active.close()
                session = nil
                status = .off
                cancelFirstLook(tr("已停止：操作模式已切换。", "Stopped: the mode changed."))
                // Live sends no request that would reconnect: without a new
                // session its open mic would stream to nothing.
                if live || (usesSeedModel && onboarded && !quietSessions) { connect() }
            }
        }
    }
    @Published var brainURL: String {
        didSet {
            guard brainURL != oldValue else { return }
            endDoubaoLive()
            if edition == .openSource {
                persistEndpointSetting(.brainURL(brainURL))
            }
        }
    }
    // An account switch would hide the only settings control for a running
    // local test. Keep the recording and its current owner until manual stop.
    var provider: String {
        get { storedProviderName }
        set {
            guard testRun == nil || newValue != RaixisAccount.providerName else { return }
            storedProviderName = newValue
        }
    }
    @Published private var storedProviderName: String {
        willSet {
            guard provider != newValue else { return }
            // A pending browser sign-in may finish after the user has picked
            // their own model. Its callback must not change that choice.
            if usesRaixis { cancelRaixisSignIn() }
            endLiveForProviderChange()
        }
        didSet {
            guard edition == .openSource else { return }
            refreshTestScope()
            defaults.set(provider, forKey: "provider")
            if !pickingFirstModel { providerPickedForMe = false }  // the user chose: never picked again
        }
    }
    @Published var model: String {
        willSet { if model != newValue { endDoubaoLive(next: BrainLaunch.spec(provider: provider, model: newValue, edition: edition)) } }
        didSet {
            if edition == .official {
                if usesRaixis { defaults.set(model, forKey: "officialModel") }
                return
            }
            defaults.set(model, forKey: "model")
            if !pickingFirstModel { providerPickedForMe = false }  // a typed model is kept at the next launch too
        }
    }
    /// Custom base URL for local OpenAI-compatible servers (Ollama, llama-server, LM Studio, vLLM).
    /// Empty falls back to FREEFALL_OLLAMA_BASE_URL / ~/.config/stardive/config.toml / http://127.0.0.1:11434/v1.
    @Published var localModelBaseURL: String {
        didSet {
            guard localModelBaseURL != oldValue else { return }
            if edition == .openSource {
                persistEndpointSetting(.localModelBaseURL(localModelBaseURL))
            } else {
                defaults.set(localModelBaseURL, forKey: "localModelBaseURL")
            }
        }
    }
    /// Per-vendor custom base URL overrides configured in the open-source UI
    /// (keyed by brain vendor, e.g. "openai", "ark", "bailian", "deepseek", "openai-compatible").
    /// Official builds always ignore this dictionary.
    @Published var customBaseURLs: [String: String] {
        didSet {
            guard customBaseURLs != oldValue else { return }
            if edition == .openSource {
                persistEndpointSetting(.customBaseURLs(customBaseURLs))
            }
        }
    }
    /// The provider came from `ModelChoice.firstWorking`, not from the user,
    /// so a better one found later (a Codex sign-in, a pulled Ollama model)
    /// may replace it. Any choice the user makes clears it.
    var providerPickedForMe: Bool {
        get { edition == .openSource && defaults.bool(forKey: "providerPickedForMe") }
        set { if edition == .openSource { defaults.set(newValue, forKey: "providerPickedForMe") } }
    }
    var pickingFirstModel = false
    /// Ask before spending money or deleting in local Mac user tasks.
    @Published var confirmRisky: Bool { didSet { defaults.set(confirmRisky, forKey: "confirmRisky"); captureChanged(oldValue != confirmRisky) } }
    /// Opt-in local MCP / CLI external control channel for the app-managed brain (off by default).
    @Published var externalControlEnabled: Bool {
        didSet {
            defaults.set(externalControlEnabled, forKey: "externalControlEnabled")
            if oldValue != externalControlEnabled { brainSettingsChanged() }
        }
    }
    @Published var countdown: Int {
        didSet {
            let clamped = min(10, max(1, countdown))
            if clamped != countdown {
                countdown = clamped
                return
            }
            defaults.set(countdown, forKey: "countdown")
            session?.confirmCountdown = confirmationWait
        }
    }
    @Published var showBuddy: Bool { didSet { defaults.set(showBuddy, forKey: "showBuddy"); overlay.model.visible = showBuddy } }
    @Published var followCursor: Bool { didSet { defaults.set(followCursor, forKey: "followCursor"); overlay.model.followPointer = followCursor } }
    @Published var speed: Double { didSet { defaults.set(speed, forKey: "speed") } }
    static let floatingUIScreenRecordingKey = "floatingUIScreenRecordingVisible"
    /// Fires on `didSet` (after the backing value is updated) so floating panels that must
    /// recreate their backing NSWindow on macOS 15+/26+ always read the new value cleanly.
    let floatingUIScreenRecordingChanged = PassthroughSubject<Bool, Never>()
    /// Whether external screen recording, screenshots, and screen sharing may capture
    /// the floating Agent Island and top-right Corner Answer window. Defaults to `true`
    /// in both Official and Open-Source builds. Independent of StarDive's own
    /// ScreenCaptureKit vision capture, which excludes StarDive's own windows by default.
    @Published var floatingUIScreenRecordingVisible: Bool {
        didSet {
            defaults.set(floatingUIScreenRecordingVisible, forKey: Self.floatingUIScreenRecordingKey)
            if oldValue != floatingUIScreenRecordingVisible {
                floatingUIScreenRecordingChanged.send(floatingUIScreenRecordingVisible)
            }
        }
    }
    @Published var letModelSeeFreefall: Bool {
        didSet {
            if edition == .official {
                if letModelSeeFreefall { letModelSeeFreefall = false }
                return
            }
            defaults.set(letModelSeeFreefall, forKey: "seeFreefall")
            if oldValue != letModelSeeFreefall {
                if session == nil { refreshTestScope() }
                else { captureChanged(true) }
            }
        }
    }
    /// Drawings (Settings > General): the model may draw on screen and
    /// see its own drawings in the frames (on by default).
    @Published var drawingOn: Bool {
        didSet { defaults.set(drawingOn, forKey: "drawingOn"); overlay.drawing.store.setPaused(!drawingOn) }
    }
    @Published var drawingsVisible: Bool {
        didSet {
            if edition == .official {
                if drawingsVisible { drawingsVisible = false }
                return
            }
            defaults.set(drawingsVisible, forKey: "drawingsVisible")
            overlay.drawing.setVisibleToModel(drawingsVisible)
            captureChanged(oldValue != drawingsVisible)
        }
    }
    @Published var onboarded: Bool { didSet { if onboarded != oldValue { endDoubaoLive() }; defaults.set(onboarded, forKey: "onboarded") } }

    struct StarterTask: Identifiable, Equatable {
        let id: String
        let title: String
        let prompt: String
    }

    static let starterCardsDismissedKey = "stardiveStarterCardsDismissed"
    static let completedUserTaskCountKey = "stardiveCompletedUserTaskCount"

    static var starterTasks: [StarterTask] {
        [
            StarterTask(
                id: "summarize-screen",
                title: tr("看懂当前屏幕", "Summarize screen"),
                prompt: tr("帮我总结当前屏幕里的重点内容，并用三点列出", "Summarize the key points on my current screen in three bullets")
            ),
            StarterTask(
                id: "organize-todos",
                title: tr("整理待办", "Extract to-dos"),
                prompt: tr("帮我把当前窗口里的主要信息整理成待办清单，先给我看结果", "Extract the main items from the current window into a to-do list and show me first")
            ),
            StarterTask(
                id: "polish-text",
                title: tr("润色这段文字", "Polish text"),
                prompt: tr("帮我检查当前屏幕里这段文字，给出更清晰简练的改写建议", "Review the text currently on screen and suggest a clearer, more concise rewrite")
            ),
        ]
    }

    @Published var starterCardsDismissed: Bool {
        didSet { defaults.set(starterCardsDismissed, forKey: Self.starterCardsDismissedKey) }
    }
    @Published var completedUserTaskCount: Int {
        didSet { defaults.set(completedUserTaskCount, forKey: Self.completedUserTaskCountKey) }
    }
    private var countedCompletedTaskKeys = Set<String>()
    private var inFlightFunnelStages = Set<String>()

    var showsStarterCards: Bool {
        guard onboarded, !firstLook, usesRaixis, !starterCardsDismissed,
              completedUserTaskCount < 3,
              case .signedIn(let profile) = raixisStatus,
              profile.onboardingUnlock?.isActive == true || profile.timedCredits > 0,
              (profile.onboardingUnlock?.totalValidCalls ?? 0) < 3
        else { return false }
        return true
    }

    func dismissStarterCards() {
        starterCardsDismissed = true
    }
    // Quartz display IDs can change across restarts.
    @Published var sharedDisplayID: UInt32? {
        didSet {
            captureChanged(oldValue != sharedDisplayID)
        }
    }
    /// The companies the user accepted in the disclosure (what StarDive
    /// sends, and to whom). Stored as a set, so turning Live on or switching
    /// the model to a company not in it asks again before any frame or audio
    /// goes there.
    @Published var consent: Disclosure.Consent {
        didSet {
            if consent != oldValue {
                refreshTestScope()
                cancelLiveStart()
                if (live || session?.hasDrainingLive == true) && (usesSeedRealtime || usesStarDive) && !disclosureAccepted {
                    endLive(notify: true)
                }
            }
            defaults.set(consent.stored, forKey: "disclosureRecipients")
        }
    }
    /// Live was asked for, but its company is not accepted yet: the
    /// disclosure names it, and accepting turns Live on.
    @Published var wantsLive = false {
        didSet { flushPendingTaskTokenLimitApply() }
    }
    /// Who receives data right now (with the Live model while Live is on or asked for).
    var recipientNames: String {
        let recipients = shownRecipients
        let names = recipients.map { name in
            // The consent keys stay distinct for voice and desktop tasks.
            if name == Disclosure.raixisStarDiveRecipient && recipients.contains("Raixis") {
                return tr("阿里云千问", "Alibaba Cloud Qwen")
            }
            return SeedLanguage.chinese ? Self.recipientLabel(name) : name
        }
        return SeedLanguage.chinese ? names.joined(separator: "、") : Disclosure.list(names)
    }
    static func recipientLabel(_ name: String) -> String {
        if name == "Raixis" || name == "Raixis (Doubao Seed)" {
            return SeedLanguage.chinese ? "星图锐识" : "Raixis"
        }
        if name == Disclosure.raixisStarDiveRecipient {
            return SeedLanguage.chinese ? "锐识（阿里云千问）" : name
        }
        if name == Disclosure.raixisRealtimeRecipient {
            return SeedLanguage.chinese ? "星图锐识（实时音视频）" : "Raixis (Live A/V)"
        }
        guard SeedLanguage.chinese else { return name }
        if name == "Raixis (Jev)" { return "锐识网关（Jev）" }
        if name == Disclosure.seedRealtimeRecipient { return "豆包语音（Seed-Realtime）" }
        if name == "Volcengine Ark (Doubao)" { return "火山方舟（豆包）" }
        if name == "Alibaba Cloud" { return "阿里云（千问）" }
        if name.hasPrefix("Volcengine Ark (Doubao) ("), name.hasSuffix(")") {
            let host = name.dropFirst("Volcengine Ark (Doubao) (".count).dropLast()
            return "火山方舟（\(host)）"
        }
        if name.hasPrefix("Alibaba Cloud ("), name.hasSuffix(")") {
            let host = name.dropFirst("Alibaba Cloud (".count).dropLast()
            return "阿里云千问（\(host)）"
        }
        if name.hasPrefix("the OpenAI-compatible server at ") {
            let host = name.dropFirst("the OpenAI-compatible server at ".count)
            return "自定义兼容服务（\(host)）"
        }
        if name.hasPrefix("the Ollama server at ") {
            let host = name.dropFirst("the Ollama server at ".count)
            return "Ollama 服务（\(host)）"
        }
        return name
    }
    var shownRecipients: [String] {
        recipients(includeLive: live || wantsLive || reviewingReplay
            || (needsDisclosure && (automaticIslandVoice || textLiveProvider != nil)))
    }
    /// Accepted, and the acceptance covers everyone who would receive data now.
    /// No frame is sent before this (connect() waits for it).
    var disclosureAccepted: Bool { consent.covers(shownRecipients) }
    /// Set when something wanted to connect before the disclosure was accepted.
    @Published var needsDisclosure = false {
        didSet { if needsDisclosure { cancelLiveStart() } }
    }
    /// Shows the disclosure window (set by the app delegate).
    var showDisclosure: () -> Void = {}

    @Published var autoStartBrain: Bool {
        didSet {
            guard autoStartBrain != oldValue else { return }
            endDoubaoLive()
            if edition == .openSource {
                persistEndpointSetting(.autoStartBrain(autoStartBrain))
            }
        }
    }
    /// Settings > Startup: automatically check for signed newer releases on launch and daily.
    /// On by default (user can turn it off). Always prompts before downloading; never downloads on its own.
    @Published var updateDaily: Bool { didSet { defaults.set(updateDaily, forKey: "updateDailyCheck") } }
    /// Set by the update controller: one line in the popover when the daily check found a release.
    @Published var updateNote: String?
    /// Live update action state mirrored from UpdateController so Settings shows an explicit
    /// Check for Updates button with real-time progress and rollback support.
    @Published var updateMenuTitle: String?
    @Published var updateMenuEnabled = true
    @Published var updateRollbackVersion: String?
    var updateActionTitle: String { updateMenuTitle ?? tr("检查更新…", "Check for Updates…") }
    /// Told after each brain start (updates: two failures in a row offer the previous version).
    var brainHealth: (Bool) -> Void = { _ in }
    /// The popover's "Download…" on the update note (set by the app delegate).
    var openUpdate: () -> Void = {}
    /// Triggered by Settings' "Check for Updates…" button (keeps Settings open).
    var checkForUpdates: () -> Void = {}
    /// Triggered by Settings' rollback action when a previous version is stored.
    var rollbackUpdate: () -> Void = {}
    /// "Voice stays on this Mac": speech-to-text on a local Whisper server (README: Voice that stays on your Mac).
    @Published var voiceLocal: Bool {
        didSet {
            if edition == .official {
                if voiceLocal { voiceLocal = false }
                return
            }
            if voiceLocal != oldValue {
                endDoubaoLive()
                shortcutsChanged?()
            }
            defaults.set(voiceLocal, forKey: "voiceLocal")
        }
    }
    /// Spoken language, ISO 639-1 ("" = detect).
    @Published var voiceLanguage: String {
        didSet {
            if edition == .official {
                if !voiceLanguage.isEmpty { voiceLanguage = "" }
                return
            }
            defaults.set(voiceLanguage, forKey: "voiceLanguage")
        }
    }
    /// How much pointer motion counts as "you took control" in Drive and Dry-run.
    @Published var pointerTolerance: PointerTolerance {
        didSet {
            defaults.set(pointerTolerance.rawValue, forKey: "pointerTolerance")
            if pointerTolerance != oldValue, session != nil { connect() }  // the input tap reads it at session start
        }
    }

    // Spoken replies (Settings > Voice).
    @Published var voiceOn: Bool {
        didSet {
            if edition == .official {
                if voiceOn { voiceOn = false }
                return
            }
            defaults.set(voiceOn, forKey: "voiceOn")
            speechChanged(wasEnabled: oldValue)
        }
    }
    @Published var voiceEngine: SpeechSettings.Engine { didSet { defaults.set(voiceEngine.rawValue, forKey: "voiceEngine"); speechChanged() } }
    @Published var voiceName: String { didSet { defaults.set(voiceName, forKey: "voiceName"); speechChanged() } }
    @Published var voiceRate: Double { didSet { defaults.set(voiceRate, forKey: "voiceRate"); speechChanged() } }

    /// The Live model's voice plays only with Speak replies on (opt-in, off by
    /// default) and never in a quiet session.
    var liveVoice: Bool { voiceOn && !quietSessions }

    var speechSettings: SpeechSettings {
        let engine: SpeechSettings.Engine = (singlePlatform || !edition.supportsOpenAI) ? .system : voiceEngine
        return SpeechSettings(enabled: voiceOn, engine: engine, voice: voiceName.isEmpty ? nil : voiceName, rate: voiceRate)
    }

    /// Ark learns whether to filter playback echoes at Live startup.
    func speechChanged(wasEnabled: Bool? = nil) {
        let wasSpeaking = session?.speaksDoubaoReplies
        applySpeechSettings()
        guard usesDoubaoLive, live || awaitingLiveStart || wantsLive else { return }
        // No session yet while waiting for a connection. The Ark voice
        // always uses the local engine, so only the toggle affects it.
        let changed = session == nil ? (wasEnabled != nil && wasEnabled != voiceOn && !quietSessions)
                                     : wasSpeaking != session?.speaksDoubaoReplies
        guard changed else { return }
        endDoubaoLive()
        let note = tr("朗读设置已更改，连续语音已关闭。准备好后请重新开启。",
                      "Spoken replies changed. Turn Live back on when ready.")
        overlay.model.say(note)
        if answer == nil && !waitingForDecision { showProblem(note) }
    }

    /// The running session keeps its engine; swap it for the new settings.
    private func applySpeechSettings() {
        session?.speakLive = liveVoice
        // A local session may have been accepted without any cloud recipients.
        if session != nil, provider == "Local", voiceOn, speechSettings.engine == .openai,
           keyIsSaved("OPENAI_API_KEY"), !consent.covers(["OpenAI"]) {
            session?.setSpeech(nil, key: { nil })
            needsDisclosure = true
            showDisclosure()
            return
        }
        let allowOpenAI = edition.supportsOpenAI
        session?.setSpeech(speechSettings, key: { allowOpenAI ? KeychainStore.read(account: "OPENAI_API_KEY") : nil })
    }

    /// "Play a test reply" (onboarding and Settings > Voice): one fixed line in
    /// the picked voice. No microphone, no brain. The cloud voice sends only
    /// this line to OpenAI, and only with its key saved; otherwise it plays on this Mac.
    static let testReplyText = tr("你好，我是 StarDive。唤起小岛，告诉我你要做什么。", "Hi, I'm StarDive. Summon the island and tell me what to do.")
    var testVoice: SpeechEngine?

    func playTestReply(_ text: String = AppState.testReplyText) {
        testVoice?.stop()
        var s = speechSettings
        s.enabled = true
        let allowOpenAI = edition.supportsOpenAI
        testVoice = Speech.make(s, openAIKey: { allowOpenAI ? KeychainStore.read(account: "OPENAI_API_KEY") : nil })
        testVoice?.speak(text)
    }

    /// Opens onboarding again (Settings > General). Set by the app delegate.
    var runOnboarding: () -> Void = {}

    /// Shortcuts, microphone and memory (one JSON value in UserDefaults).
    @Published var companion: CompanionSettings {
        didSet {
            if companion.microphoneUID != oldValue.microphoneUID {
                endDoubaoLive()
                DispatchQueue.main.async { [weak self] in self?.selectMicrophoneProfile() }
            }
            companion.save(to: defaults)
            if companion.talk != oldValue.talk || companion.stop != oldValue.stop
                || companion.open != oldValue.open || companion.voiceToggle != oldValue.voiceToggle
                || companion.taskToggle != oldValue.taskToggle {
                shortcutsChanged?()
            }
            if companion.memoryEnabled != oldValue.memoryEnabled { sendMemory() }
        }
    }
    /// Set by the app delegate: re-register the global shortcuts.
    var shortcutsChanged: (() -> Void)?
    /// A shortcut another app or macOS already holds, in plain words.
    @Published var shortcutNote: String?
    /// Why the open shortcut does not work on this Mac (set when shortcuts
    /// are registered); nil when it works. Settings and onboarding show it.
    @Published var openShortcutNote: String?
    /// The open shortcut, only when it works on this Mac.
    var workingOpenShortcut: Shortcut? { openShortcutNote == nil ? companion.open : nil }
    /// Why the voice toggle shortcut (default Left Shift + Z) does not work on this Mac; nil when active.
    @Published var voiceShortcutNote: String? {
        didSet { session?.exemptShortcuts = workingExemptShortcuts }
    }
    /// The voice toggle shortcut (default Left Shift + Z), only when active on this Mac.
    var workingVoiceToggleShortcut: Shortcut? { voiceShortcutNote == nil ? companion.voiceToggle : nil }
    /// Why the task toggle shortcut (default Left Shift + X) does not work on this Mac; nil when active.
    @Published var taskShortcutNote: String? {
        didSet { session?.exemptShortcuts = workingExemptShortcuts }
    }
    /// The task toggle shortcut (default Left Shift + X), only when active on this Mac.
    var workingTaskToggleShortcut: Shortcut? { taskShortcutNote == nil ? companion.taskToggle : nil }
    /// Primary wake / voice shortcut shown in UI hints (Left Shift + Z in unified mode, else ⇧⌘Space).
    var workingPrimaryVoiceShortcut: Shortcut? {
        usesPushToTalkShortcut ? workingOpenShortcut : workingVoiceToggleShortcut
    }
    /// All active global shortcuts exempted from foreground (`drive`) takeover.
    var workingExemptShortcuts: [Shortcut] {
        [workingVoiceToggleShortcut, workingTaskToggleShortcut].compactMap { $0 }
    }
    /// Set by `AppDelegate` so Drive-mode own-window exemption matches only the
    /// floating Agent Island (never Settings, History, or Feedback windows).
    var islandWindowNumber: () -> Int? = { nil }
    /// Set on the launch where a saved ⌃Space was changed to ⌃⇧Space.
    @Published var talkMovedNote: String?
    /// The latest answer StarDive gave in words (Copy / Insert).
    private(set) var answerRevision: UInt64 = 0
    private(set) var screenFailureNotice = false
    @Published var answer: String? {
        didSet {
            answerRevision &+= 1
            screenFailureNotice = false
            if answer == nil && !questionOptions.isEmpty { questionOptions = [] }
        }
    }
    @Published var answerNote: String?
    @Published var questionOptions: [String] = []
    /// Declarative A2UI-style micro-surfaces (ephemeral island card + top-right pinned widgets).
    let surfaceStore = SurfaceStore()
    var onSurfaceActionForTesting: ((UIAction) -> Void)?
    var onSurfaceInsertForTesting: ((String) -> Void)?
    /// The card holds what went wrong (an error, a lost connection), not an
    /// answer: it says so and offers no Insert.
    @Published var answerIsProblem = false
    private(set) var inputProblem: InputReadiness.Problem?
    private(set) var problemPane: SettingsView.Pane?
    var problemSettingsPane: SettingsView.Pane {
        if arkCaptureIssue != nil { return .privacy }
        if answerIsProblem, let problem = inputProblem, problem.full == answer { return .privacy }
        if let problemPane { return problemPane }
        if inputProblem != nil { return .privacy }
        if menuBarMicWarning != nil { return .voice }
        return .general
    }
    private var showingAccessibilityHold: Bool {
        answerIsProblem && problemPane == .privacy && answer == ScreenCapturer.needsAccessibility
    }

    static func isAccessibilityHoldOverlayLabel(_ text: String) -> Bool {
        let candidates: Set<String> = [
            CompanionNotice.fit(CompanionNotice.screenHold(SecureFieldMask.Hold.noAccess.rawValue).short),
            CompanionNotice.fit(SecureFieldMask.Hold.noAccess.overlayText),
            CompanionNotice.fit("辅助功能不可用，已暂停共享"),
            CompanionNotice.fit("Sharing needs Accessibility access."),
        ]
        return candidates.contains(text)
    }

    static func isCaptureIssueOverlayLabel(_ text: String, issue: String) -> Bool {
        let notice = CompanionNotice.error(code: "capture_start", message: issue)
        let candidates: Set<String> = [
            CompanionNotice.fit(issue),
            CompanionNotice.fit(notice.short),
            CompanionNotice.fit(tr("屏幕采集已停止", "Screen capture stopped")),
        ]
        return candidates.contains(text)
    }

    private func clearRecoveredCaptureIssue(_ issue: String) {
        arkCaptureIssue = nil
        let trimmed = issue.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        let notice = CompanionNotice.error(code: "capture_start", message: trimmed)
        if answerIsProblem,
           answer?.hasPrefix(trimmed) == true || answer == notice.full {
            answer = nil
            answerIsProblem = false
            if problemPane == .privacy { problemPane = nil }
        }
        if barDetail == issue || barDetail == trimmed || barDetail == notice.short {
            barDetail = ""
        }
        let model = overlay.model
        if model.state == .error, model.confirm == nil,
           Self.isCaptureIssueOverlayLabel(model.labelText, issue: trimmed) {
            model.set(state: live ? .listening : .idle)
        }
    }

    var problemDescription: String? {
        if showingAccessibilityHold {
            let access = ControlPermission.displayName()
            return tr("画面已暂停，暂时无法检查密码框。请在「隐私与安全 → \(access)」允许 StarDive。若已允许，请退出并重新打开 StarDive。",
                      "Sharing paused while StarDive cannot check password fields. Allow StarDive in Privacy & Security → \(access). If already allowed, quit and reopen StarDive.")
        }
        guard answerIsProblem, let problem = inputProblem, problem.full == answer else { return answer }
        let message: String
        switch problem.id {
        case "screen-recording": return Self.screenPermissionMessage
        case "accessibility": message = "请在「系统设置 → 隐私与安全 → \(ControlPermission.chineseName())」中允许 StarDive。指令未发送。"
        case "microphone": message = "麦克风不可用。可以直接打字，或在「系统设置 → 隐私与安全」中检查麦克风权限。"
        default: return answer
        }
        return tr(message, problem.full)
    }
    /// Tries the brain again by itself after the connection drops.
    let reconnectPolicy = ReconnectPolicy()
    /// The try in progress after a drop; 0 when connected or not recovering.
    private(set) var reconnectAttempt = 0
    private var reconnectWork: DispatchWorkItem?
    let memory: MemoryStore
    let loginItem: LaunchAtLogin
    let microphones: AudioInputListing
    var pasteboard: PasteboardWriting = SystemPasteboard()

    @Published var status: ConnectionStatus = .off {
        didSet {
            if status != .connecting && status != .connected {
                cancelLiveStart()
                replay.disconnected()
            }
            flushPendingTaskTokenLimitApply()
        }
    }
    @Published var label: BuddyState = .idle {
        didSet {
            if menuBarActivity.isActive { cancelLiveStart() }
            refreshIdleSilenceTimer()
            flushPendingTaskTokenLimitApply()
        }
    }
    @Published var tasks: [TaskRecord] = [] {
        didSet {
            if awaitingLiveStart && current != nil { cancelLiveStart() }
            refreshIdleSilenceTimer()
            flushPendingTaskTokenLimitApply()
        }
    }
    private var editedWhilePending = false
    @Published var draft = "" {
        didSet {
            if !draft.isEmpty { cancelLiveStart() }
            if !pendingText.isEmpty && draft != oldValue { editedWhilePending = true }
        }
    }
    @Published var listening = false {
        didSet { flushPendingTaskTokenLimitApply() }
    }
    private var answerOwnedQuestion = false
    @Published var turnProgress: TurnProgress = .idle {
        didSet {
            if turnProgress != .question { answerOwnedQuestion = false }
            refreshIdleSilenceTimer()
            flushPendingTaskTokenLimitApply()
        }
    }
    var progressTimer: DispatchWorkItem?
    static let liveConfirmationSeconds = 30
    var confirmationWait: Double { Double(live ? Self.liveConfirmationSeconds : countdown) }
    @Published var live = false {
        didSet {
            audioWatchLock.withLock { audioLiveActive = live }
            session?.confirmCountdown = confirmationWait
            if live { pausedByIdleSilence = false }
            refreshIdleSilenceTimer()
            flushPendingTaskTokenLimitApply()
        }
    }
    @Published var liveDetail: String?
    @Published var reviewingReplay = false
    @Published private(set) var replay = StarDiveReplay.idle {
        didSet { testRun?.changed(from: oldValue, to: replay) }
    }
    @Published private(set) var testRun: LocalTestRun? {
        didSet { refreshIdleSilenceTimer() }
    }
    @Published private(set) var testSave: Task<Void, Never>?
    var recordingOrSaving: Bool { testRun != nil || testSave != nil }
    var installingUpdate: () -> Bool = { false }

    /// Moving the bundle, recording a pending permission repair and spawning
    /// the relaunch helper all have side effects before macOS asks us to quit.
    @MainActor func performRelaunch(_ action: () -> Void) {
        guard !recordingOrSaving else { return }
        action()
    }
    @Published private(set) var savedTest: URL?
    @Published private(set) var testIssue: String?
    var testRoot = StarDiveReplay.root
    var makeTestCapture: @MainActor (LocalTestArchive, @escaping @Sendable (String) -> Void) -> any TestCaptureSource = { archive, issue in
        LocalTestCapture(onPCM: { archive.recordAudio($0) }, onFrame: { archive.recordFrame($0) }, onIssue: issue)
    }
    var canAccessStarDiveReplay: Bool { edition == .openSource && !usesRaixis }
    var localStarDive: Bool { canChooseStarDive && usesStarDive && autoStartBrain && BrainLaunch.localEndpoint(brainURL) != nil }

    @MainActor func recordStarDive() {
        guard localStarDive, onboarded, !firstLook, !canStop, !recordingOrSaving,
              !AppInstallLifecycle.isMoving, !installingUpdate() else { return }
        guard consent.covers(recipients(includeLive: true)) else {
            reviewingReplay = true
            return
        }
        guard testScope != nil else {
            testIssue = tr("请先确认要录制的一个屏幕。", "Select one screen to record first.")
            return
        }
        if let problem = checkReadiness(for: .spoken) {
            testIssue = problem.full
            return
        }
        let run: LocalTestRun
        do {
            let id = UUID()
            let archive = try LocalTestArchive(root: testRoot, page: LocalTestPage.html) { [weak self] message in
                Task { @MainActor in
                    guard let self, self.testRun?.id == id else { return }
                    self.stopTestRecording(archiveFailure: message)
                }
            }
            let source = makeTestCapture(archive) { [weak self] message in
                Task { @MainActor in
                    guard let self, self.testRun?.id == id else { return }
                    self.testIssue = message
                    archive.event("issue", detail: message)
                }
            }
            run = LocalTestRun(id: id, archive: archive, capture: source)
        } catch {
            testIssue = tr("无法创建本机回放，请检查磁盘空间和写入权限。", "Could not create the replay. Check disk space and write access.")
            return
        }
        testIssue = nil
        savedTest = nil
        replay = .idle
        run.lastScope = testScope
        testRun = run
        run.preparation = Task { @MainActor [weak self] in
            guard let self, self.testRun === run else { return }
            var config = SessionConfig()
            self.configureShare(&config)
            config.captureEnabled = self.testScope != nil
            do {
                try await run.capture.start(config: config, deviceID: self.chosenMicrophone)
            } catch {
                guard self.testRun === run else { return }
                self.testIssue = tr("无法开始本机录制。", "Could not start local recording. ") + error.localizedDescription
                run.archive.event("issue", detail: self.testIssue ?? "")
                self.stopTestRecording()
                return
            }
            guard self.testRun === run, run.wantsFirstStream, self.localStarDive, self.testScope != nil else { return }
            run.wantsFirstStream = false
            if self.setLive(true, silentWhenNoMicrophone: false) == .failed {
                run.archive.event("issue", detail: "未能开始聆听，本机仍在录制")
            }
        }
    }

    @MainActor func stopTestRecording(archiveFailure: String? = nil) {
        guard let run = testRun else { return }
        run.preparation?.cancel()
        run.capture.stop()
        testRun = nil
        // Stop the active input even when settings have changed since start.
        // Detach the archive first so a final stop isn't logged as a pause.
        cancelLiveStart()
        wantsLive = false
        pauseListening(keepTask: false)
        testSave = Task { @MainActor [weak self] in
            do {
                let index = try await run.archive.finish()
                self?.savedTest = index
            } catch {
                self?.testIssue = archiveFailure ?? tr("回放写入不完整，请检查已保存的分段。", "Replay incomplete. Check the saved parts.")
            }
            self?.testSave = nil
        }
    }

    // Only the sheet opened by the recording button continues this request.
    @MainActor func finishReplayDisclosure() {
        guard reviewingReplay else { return }
        reviewingReplay = false
        recordStarDive()
    }

    private func startStream(_ client: ClientSession) {
        let recordReplay = testRun != nil && localStarDive
        if recordReplay {
            guard disclosureAccepted, client.canRecordStarDive else {
                endLive(notify: false)
                replay = .unconfirmed
                testIssue = tr("未能确认本机服务，已停止聆听。本机录制继续。", "Could not verify the service. Listening stopped. Local recording continues.")
                return
            }
            replay = .requested
        }
        client.startLive(provider: selectedLiveProvider, recordReplay: recordReplay)
    }
    @Published private(set) var listeningPaused = false
    @Published private(set) var pausedByIdleSilence = false
    static let defaultIdlePauseMinutes = 5
    static let idleVoiceActivityLevelThreshold: Double = 0.16
    static var idlePauseOptions: [(minutes: Int, title: String)] {
        [
            (0, tr("关闭", "Off")),
            (1, tr("1 分钟", "1 min")),
            (3, tr("3 分钟", "3 min")),
            (5, tr("5 分钟", "5 min")),
            (10, tr("10 分钟", "10 min")),
        ]
    }

    static func normalizedIdlePauseMinutes(_ raw: Int) -> Int {
        [0, 1, 3, 5, 10].contains(raw) ? raw : defaultIdlePauseMinutes
    }

    static let defaultTaskTokenLimit = 0
    static let validTaskTokenLimits: [Int] = [0, 1_000_000, 2_000_000, 5_000_000]
    static var taskTokenLimitOptions: [(tokens: Int, title: String)] {
        [
            (0, tr("无限制（默认）", "Unlimited (default)")),
            (1_000_000, tr("100 万 Token", "1M tokens")),
            (2_000_000, tr("200 万 Token", "2M tokens")),
            (5_000_000, tr("500 万 Token", "5M tokens")),
        ]
    }

    static func isValidTaskTokenLimit(_ raw: Int) -> Bool {
        validTaskTokenLimits.contains(raw)
    }

    static func normalizedTaskTokenLimit(_ raw: Int) -> Int {
        isValidTaskTokenLimit(raw) ? raw : defaultTaskTokenLimit
    }

    private var pendingTaskTokenLimitApply = false
    private var taskTokenLimitFlushSuppressionDepth = 0
    private var lastCommittedTaskTokenLimit: Int

    var showsTaskTokenLimitSetting: Bool {
        edition == .official || usesStarDive
    }

    private var isPendingLiveConfirmation: Bool {
        if case .pending = liveConfirmation { return true }
        return false
    }

    var canApplyTaskTokenLimitNow: Bool {
        !hasActiveTask
            && turnProgress != .question
            && !listening
            && !live
            && !wantsLive
            && !awaitingLiveStart
            && !isPendingLiveConfirmation
            && !hasDrainingLiveSession
            && session?.hasDrainingLive != true
    }

    func flushPendingTaskTokenLimitApply() {
        guard taskTokenLimitFlushSuppressionDepth == 0, pendingTaskTokenLimitApply, canApplyTaskTokenLimitNow else { return }
        pendingTaskTokenLimitApply = false
        applyBrainSettings()
    }

    @Published var taskTokenLimit: Int {
        didSet {
            let normalized = Self.normalizedTaskTokenLimit(taskTokenLimit)
            if taskTokenLimit != normalized {
                taskTokenLimit = normalized
                return
            }
            guard taskTokenLimit != lastCommittedTaskTokenLimit else { return }
            lastCommittedTaskTokenLimit = taskTokenLimit
            defaults.set(taskTokenLimit, forKey: "taskTokenLimit")
            if canApplyTaskTokenLimitNow {
                pendingTaskTokenLimitApply = false
                applyBrainSettings()
            } else {
                pendingTaskTokenLimitApply = true
            }
        }
    }

    @Published var idlePauseMinutes: Int {
        didSet {
            let normalized = Self.normalizedIdlePauseMinutes(idlePauseMinutes)
            if idlePauseMinutes != normalized {
                idlePauseMinutes = normalized
                return
            }
            defaults.set(idlePauseMinutes, forKey: "idlePauseMinutes")
            refreshIdleSilenceTimer(forceReset: true)
        }
    }

    private var isIslandTyping = false
    private var idlePauseWork: DispatchWorkItem?
    private var lastIdleResetAt: TimeInterval = -.infinity
    lazy var scheduleIdlePause: (TimeInterval, DispatchWorkItem) -> Void = { delay, work in
        DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: work)
    }

    var hasActiveTask: Bool {
        current != nil || pendingDecision != nil || waitingForDecision || !pendingText.isEmpty
            || drainingLiveTask
            || label == .thinking || label == .working || label == .waiting
            || turnProgress == .thinking || turnProgress == .working || turnProgress == .waiting
    }

    var canArmIdleSilencePause: Bool {
        idlePauseMinutes > 0
            && live
            && liveReady
            && !listening
            && pendingDecision == nil
            && pendingText.isEmpty
            && !waitingForDecision
            && !isIslandTyping
            && testRun == nil
    }

    func setIslandTyping(_ active: Bool) {
        guard isIslandTyping != active else { return }
        isIslandTyping = active
        refreshIdleSilenceTimer(forceReset: !active)
    }

    private func cancelIdleSilenceTimer() {
        idlePauseWork?.cancel()
        idlePauseWork = nil
    }

    func refreshIdleSilenceTimer(forceReset: Bool = false) {
        guard canArmIdleSilencePause else {
            cancelIdleSilenceTimer()
            return
        }
        if !forceReset && idlePauseWork != nil { return }
        cancelIdleSilenceTimer()
        lastIdleResetAt = audioClock()
        let delay = TimeInterval(idlePauseMinutes * 60)
        let work = DispatchWorkItem { [weak self] in
            guard let self, self.canArmIdleSilencePause else { return }
            self.pauseListening(byIdleSilence: true)
        }
        idlePauseWork = work
        scheduleIdlePause(delay, work)
    }

    func noteIdleVoiceActivity(force: Bool = false) {
        guard canArmIdleSilencePause else { return }
        let now = audioClock()
        if !force && now - lastIdleResetAt < 1.0 { return }
        refreshIdleSilenceTimer(forceReset: true)
    }

    func pauseListening(byIdleSilence: Bool = false, keepTask: Bool = true) {
        testRun?.wantsFirstStream = false
        cancelIdleSilenceTimer()
        let stopDraining = !keepTask && session?.hasDrainingLive == true
        guard live || awaitingLiveStart || wantsLive || stopDraining else {
            pausedByIdleSilence = false
            return
        }
        cancelLiveStart()
        wantsLive = false
        listeningPaused = true
        pausedByIdleSilence = byIdleSilence
        if live || stopDraining {
            // Manual idle mute in StarDive omits discard so the brain can flush and
            // gate-verify a just-spoken utterance before retiring the muted stream;
            // silence timeout, hard stops, and non-StarDive streams still discard first.
            let discardBeforeStop = live && (!keepTask || byIdleSilence || (!hasActiveTask && !usesStarDive))
            endLive(notify: true, keepTask: keepTask, discardAudioFirst: discardBeforeStop)
        }
    }

    /// Mac is entering sleep, display sleep, screen lock, or fast-user-switch:
    /// pause any active or pending listening session and stop any active task
    /// immediately so no mic, realtime connection, or automation keeps running
    /// while unattended, and require explicit user resume after wake/unlock.
    func handleSystemSleep() {
        if listening { discardListening() }
        let hadLive = live || awaitingLiveStart || wantsLive || session?.hasDrainingLive == true
        if hadLive {
            pauseListening(keepTask: false)
            if let decision = pendingDecision { decline(decision) }
            pendingText.removeAll()
        } else if hasActiveTask || firstLook || demo == .running {
            stop()
        }
    }

    // Ephemeral feedback for Live actions without a task in Recent. Never retain the prompt text.
    private enum LiveConfirmation: Equatable { case pending(String), unconfirmed }
    @Published private var liveConfirmation: LiveConfirmation? {
        didSet { flushPendingTaskTokenLimitApply() }
    }

    var liveConfirmationNote: String? {
        guard live, status == .connected, current == nil, !answerIsProblem,
              label == .idle || label == .listening, liveConfirmation == .unconfirmed else { return nil }
        return tr("上一步未获确认", "Step not confirmed")
    }
    let speechModels = SpeechModels()
    let micCalibration = MicCalibrationController()
    let speakerProfile = SpeakerProfileController()
    /// The model that transcribes on this Mac (LocalSpeechModel id); "" = in the cloud.
    @Published var speechModel: String {
        didSet {
            guard speechModel != oldValue else { return }
            if edition == .official {
                if !speechModel.isEmpty { speechModel = "" }
                return
            }
            defaults.set(speechModel, forKey: "speechModel")
            if !speechModel.isEmpty && (live || session?.hasDrainingLive == true) { endLive(notify: true) }
            shortcutsChanged?()
            brainSettingsChanged()
        }
    }

    func installSpeechModel(_ id: String) {
        guard edition != .official else { return }
        speechModels.install(id) { [weak self] in
            self?.speechModel = id
        }
    }
    @Published var liveProvider: String {
        willSet { if liveProvider != newValue { endLiveForProviderChange() } }
        didSet {
            defaults.set(liveProvider, forKey: "liveProvider")
            if liveProvider != oldValue { shortcutsChanged?() }
        }
    }
    // Ark used to ignore the saved realtime engine. Give it an explicit opt-in
    // so an old selection from another planner cannot change an existing mic.
    @Published var stardiveForArk: Bool {
        willSet { if stardiveForArk != newValue && usesArk { endLiveForProviderChange() } }
        didSet {
            defaults.set(stardiveForArk, forKey: "stardiveForArk")
            if stardiveForArk != oldValue { shortcutsChanged?() }
        }
    }
    var canChooseStarDive: Bool { edition == .openSource && !usesRaixis && provider != "Demo" }
    var hostedStarDive: Bool { usesRaixis && raixisStatus.realtimeProvider == LiveProviders.raixisStarDive }
    var usesStarDive: Bool {
        if usesRaixis { return hostedStarDive }
        if edition == .openSource && provider == Bailian.name && !voiceKeptLocal && !voiceStaysLocal { return true }
        return canChooseStarDive && (usesArk ? stardiveForArk : liveProvider == LiveProviders.qwenDirect)
    }
    /// Official edition and Qwen Multi-step mode rely on hands-free listening
    /// and typing; retire the legacy push-to-talk global shortcut there, while
    /// preserving push-to-talk when an open-source user enables local transcription.
    var usesPushToTalkShortcut: Bool {
        edition == .openSource && (!usesStarDive || voiceKeptLocal || voiceStaysLocal)
    }

    /// A realtime stream needs its own opt-in. Never inherit it from the clip provider.
    @Published var realtimeOnWake: String? {
        didSet {
            if realtimeOnWake != oldValue { cancelLiveStart() }
            defaults.set(realtimeOnWake, forKey: "realtimeOnWake")
        }
    }
    /// Keep the previous realtime choice when leaving the Doubao planner.
    @Published var doubaoLive: Bool {
        willSet { if newValue != doubaoLive { endDoubaoLive(next: providerSpec) } }
        didSet { defaults.set(doubaoLive, forKey: "doubaoLive") }
    }
    @Published var seedRealtime: Bool {
        willSet { if newValue != seedRealtime { endDoubaoLive() } }
        didSet { defaults.set(seedRealtime, forKey: "seedRealtime") }
    }
    var hostedVoice: Bool {
        usesRaixis && usesDoubaoLive && raixisStatus.realtimeProvider == LiveProviders.raixisRealtime
    }
    var usesSeedRealtime: Bool { hostedVoice || (usesArk && usesDoubaoLive && seedRealtime) }
    var directRealtimeActions: Bool { usesSeedRealtime && !hostedVoice }
    var usesDoubaoLive: Bool { !usesStarDive && (usesRaixis || doubaoLive) && LiveProviders.isDoubao(providerSpec) }
    /// A pasted Live name in the desktop field disables Ark speech. Keep
    /// custom endpoints intact and require an explicit switch to streaming.
    var seedPlannerIssue: CompanionNotice? {
        guard usesArk else { return nil }
        let id = model.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard ["seedrealtime", "seed-realtime", "seed realtime", LiveProviders.seedRealtime].contains(id) else { return nil }
        return CompanionNotice(short: tr("Seed-Realtime 应在语音中选择", "Choose Seed-Realtime under Voice"),
            full: tr("Seed-Realtime 用于实时音视频。请在「模型与语音」恢复默认桌面模型，再选择「豆包实时音视频」。",
                     "Seed-Realtime is a voice service. In Models & Voice, restore the default desktop model and choose Doubao Live A/V."))
    }

    var missingSeedVoiceKey: Bool {
        // An external service owns its credentials. A local service may
        // still be waiting on the Keychain lock while it starts.
        usesArk && usesSeedRealtime && autoStartBrain && BrainLaunch.localEndpoint(brainURL) != nil
            && !startingLocalService && !keyIsSaved(Doubao.realtimeKey)
    }

    func restoreSeedPlannerForLive() {
        guard let issue = seedPlannerIssue else { return }
        if answerIsProblem, answer == issue.full { answer = nil; answerIsProblem = false }
        model = Doubao.model
        seedRealtime = true
        doubaoLive = true
        if session == nil && !brainIsRunning() && onboarded {
            connect()
        } else {
            applyBrainSettings()
        }
    }

    var selectedLiveProvider: String {
        if hostedStarDive { return LiveProviders.raixisStarDive }
        if usesStarDive { return LiveProviders.qwenDirect }
        if hostedVoice { return LiveProviders.raixisRealtime }
        if usesRaixis { return providerSpec }
        if usesSeedRealtime { return LiveProviders.seedRealtime }
        if usesDoubaoLive { return providerSpec }
        let standard = liveProvider == LiveProviders.qwenDirect ? LiveProviders.appDefault : liveProvider
        return LiveProviders.forApp(standard, edition: edition)
    }
    /// Realtime engine spec used for typed commands when Qwen Live / Multi-step
    var textLiveProvider: String? {
        guard !firstLook, demo != .running, usesStarDive else { return nil }
        return selectedLiveProvider
    }
    var usesRaixis: Bool { edition == .official && provider == RaixisAccount.providerName }
    var usesArk: Bool { provider == Doubao.name }
    var usesSeedModel: Bool { usesArk || usesRaixis }
    var singlePlatform: Bool { usesSeedModel || provider == Bailian.name }
    var needsRaixisSignIn: Bool {
        guard usesRaixis else { return false }
        switch raixisStatus {
        case .signedOut, .signingIn, .failed: return true
        case .unchecked, .signedIn: return false
        }
    }
    @Published var arkFrameReady = false
    @Published var arkCaptureIssue: String? { didSet { if arkCaptureIssue != nil { cancelLiveStart() } } }
    @Published var liveReady = false {
        didSet { refreshIdleSilenceTimer(forceReset: liveReady) }
    }
    @Published private(set) var drainingLiveTask = false {
        didSet { flushPendingTaskTokenLimitApply() }
    }
    @Published private(set) var hasDrainingLiveSession = false {
        didSet { flushPendingTaskTokenLimitApply() }
    }
    @Published var micBars: Int?
    @Published var barDetail = ""
    @Published var settingsPane: SettingsView.Pane? = .general
    var showSettings: (SettingsView.Pane) -> Void = { _ in }
    var showHistory: () -> Void = {}
    var showGuide: () -> Void = {}
    var showFeedback: (UserFeedback.Context) -> Void = { _ in }
    @Published var feedbackContext = UserFeedback.Context(source: .menuBar)
    @Published var feedbackSubmitting = false
    var feedbackOpToken = UUID()
    var feedbackCancel: (() -> Void)?
    var openExternalURL: (URL) -> Bool = { NSWorkspace.shared.open($0) }
    var showPermissionGuide: @MainActor (PermissionKind?, Bool) -> Void = { _, _ in }
    var dismissPermissionGuide: @MainActor () -> Void = {}
    /// Set once on relaunch when recovering from macOS "Quit & Reopen" during permission setup.
    @Published var resumedPermissionFlow: PermissionFlowResume?
    var quitApp: () -> Void = {}
    var releaseCommandFocus: () -> Void = {}
    var dismissIsland: () -> Void = {}
    var onEscapePause: () -> Void = {}
    var arkPermissionNote: String? { disclosureAccepted ? nil : tr("请先确认画面和语音的数据去向。", "Confirm who receives your screen and voice first.") }
    var offersReconnect: Bool {
        if case .unreachable = status { return true }
        return status == .off || arkCaptureIssue != nil || screenFailureNotice
    }

    func retryArkAccess() {
        if needsScreenPermissionHelp {
            showSettings(.privacy)
            return
        }
        barDetail = ""
        connect()
    }
    @Published private(set) var pendingDecision: BuddyModel.Confirm? {
        didSet {
            if oldValue?.id != pendingDecision?.id || oldValue?.start != pendingDecision?.start {
                confirmDraft = ""
                confirmInputHint = nil
            }
            flushPendingTaskTokenLimitApply()
        }
    }
    @Published var confirmDraft = ""
    @Published var confirmInputHint: String? = nil
    private var confirmObservation: AnyCancellable?

    func decline(_ displayed: BuddyModel.Confirm) {
        guard let current = overlay.model.confirm, current.id == displayed.id,
              current.start == displayed.start else { return }
        overlay.model.answerConfirm(false)
    }

    @discardableResult
    func submitConfirmReply(_ text: String) -> BuddyModel.ConfirmTextOutcome {
        let outcome = overlay.model.answerConfirmText(text)
        switch outcome {
        case .approved, .declined:
            confirmDraft = ""
            confirmInputHint = nil
        case .unrecognized:
            confirmDraft = ""
            confirmInputHint = tr("请输入「同意」确认，或「取消」拒绝", "Type \"yes\" to approve or \"cancel\" to decline")
        case .settling:
            break
        }
        return outcome
    }

    var canStop: Bool {
        current != nil || pendingDecision != nil || menuBarActivity.isActive || awaitingLiveStart || live || listening || wantsLive || !pendingText.isEmpty
    }

    var waitingForDecision: Bool {
        pendingDecision != nil || (status == .connected &&
            (label == .waiting || current?.steps.contains { $0.ok && $0.status == .waiting } == true))
    }

    // A task label alone never authorizes an action.
    var decisionHint: String {
        if pendingDecision?.voice == true {
            return tr("请说「同意」或点键盘输入回复", "Say \"yes\" or type a reply")
        }
        return tr("请输入「同意」确认，或「取消」拒绝", "Type \"yes\" to approve or \"cancel\" to decline")
    }

    func useReplyAsDraft() {
        guard draft.isEmpty, !answerIsProblem, let answer, !answer.isEmpty else { return }
        draft = answer
    }

    func takeBackControl() {
        if live || session?.hasDrainingLive == true { endLive(notify: true) }
        stop()
    }


    func retireCurrentSession() {
        if TaskBook.retire(session: brainSession, in: &tasks) {
            HistoryStore.shared.save(tasks, session: brainSession)
        }
        brainSession = nil
        brainReportsTranscriptionOff = false
        surfaceStore.handleScopeChange()
    }

    private var canRestoreDraft: Bool {
        // An empty binding can also mean the user cleared the field or is composing text.
        draft.isEmpty && !editedWhilePending && (NSApp?.keyWindow?.firstResponder as? NSTextView)?.hasMarkedText() != true
    }

    /// Most recent failed or unsent user request in the current scope, for one-click retry.
    @Published var lastFailedRequest: String?
    private var userInitiatedStop = false

    var canRetryLastRequest: Bool {
        guard let req = lastFailedRequest, !req.isEmpty else { return false }
        return status == .connected && !needsRaixisSignIn && !canStop
    }

    func retryLastFailedRequest() {
        guard let req = lastFailedRequest, !req.isEmpty else { return }
        lastFailedRequest = nil
        ask(req)
    }

    /// A pending request belongs to one sharing scope. An invisible or stalled
    /// window must never cause it to run much later when that window returns.
    func expirePending(_ ticket: UUID) {
        guard pendingTicket == ticket, !pendingText.isEmpty, usesSeedModel, !firstLook else { return }
        if let first = pendingText.first, !first.replay {
            lastFailedRequest = first.text
            if canRestoreDraft {
                draft = first.originalDraft ?? first.text
            }
        }
        pendingText.removeAll()
        arkCaptureIssue = tr("等待画面超时，指令未发送。请检查共享屏幕后重试。",
                             "Timed out waiting for a screen frame. Check the shared screen and try again.")
    }

    func cancelCaptureInput(keepingLive: Bool = false) {
        if !keepingLive { testRun?.wantsFirstStream = false }
        questionOptions = []
        progress(.idle)
        cancelLiveStart()
        if let decision = pendingDecision { decline(decision) }
        pendingText.removeAll()
        reviewingReplay = false
        wantsLive = false
        if (live || session?.hasDrainingLive == true) && !keepingLive {
            endLive(notify: usesSeedRealtime || usesStarDive, discardAudioFirst: true)
        }
        if listening {
            listening = false
            mic.stop()
            endAudioCapture()
            overlay.model.setMicLevel(0)
        }
    }

    /// Double-Esc pause/stop shortcut: cancels any active task, approval, or
    /// capture input and—when continuous voice was active or starting—marks
    /// listening paused so the island stays on the unified paused pill instead
    /// of falling back to any legacy resting view.
    func handleEscapePause() {
        let wasVoiceActive = live || awaitingLiveStart || wantsLive
        cancelCaptureInput()
        surfaceStore.handleEscapeStop()
        if label == .thinking || label == .working { label = .paused }
        if usesUnifiedIsland && wasVoiceActive {
            listeningPaused = true
        }
        onEscapePause()
    }

    func sendSurfaceAction(_ action: UIAction) {
        if let hook = onSurfaceActionForTesting {
            hook(action)
            return
        }
        session?.sendUIAction(action)
    }

    func sendSurfaceInsert(_ text: String) {
        if let hook = onSurfaceInsertForTesting {
            hook(text)
            return
        }
        _ = session?.insertAnswer(text)
    }
    /// One line about the brain: who runs it, or what went wrong, in plain words.
    @Published var brainNote: String?
    /// "Use my ChatGPT plan": is the user's Codex CLI there and signed in (category only).
    @Published var chatgptSignIn: ChatGPTPlan.SignIn = .unchecked
    /// Raixis account status (`stardive whoami --json` / `login --json` / `logout --json`).
    @Published var raixisStatus: RaixisAccount.Status = .unchecked {
        willSet {
            guard usesRaixis else { return }
            if newValue.realtimeProvider != raixisStatus.realtimeProvider || (raixisStatus.isSignedIn && !newValue.isSignedIn) {
                endLiveForProviderChange()
            }
        }
        didSet {
            guard case .signedIn(let old) = oldValue, case .signedIn(let current) = raixisStatus,
                  old.email == current.email, !old.email.isEmpty || old.label == current.label else {
                creditPageOpened = false
                creditRefreshAfter = nil
                return
            }
            if lowCreditProfile == nil { creditPageOpened = false }
        }
    }
    @Published var raixisSigningOut = false
    private var raixisSignInCancel: (() -> Void)?
    @Published private var raixisRefreshCancel: (() -> Void)?
    @Published private var raixisRechargeCancel: (() -> Void)?
    @Published private(set) var creditRefreshFailed = false
    private var creditPageOpened = false
    private var creditRefreshAfter: (token: UUID, evenIfRecovered: Bool)?
    var refreshingRaixisAccount: Bool { raixisRefreshCancel != nil }
    var openingRaixisRecharge: Bool { raixisRechargeCancel != nil }
    var lowCreditProfile: RaixisAccount.Profile? {
        guard case .signedIn(let profile) = raixisStatus,
              profile.hasLowCredits else { return nil }
        return profile
    }
    static let maxVoiceRetries = 5
    static let taskCreditRefreshInterval: TimeInterval = 15
    var creditRefreshClock: () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }
    private var lastTaskCreditRefreshAt: TimeInterval?
    private var raixisSignOutCancel: (() -> Void)?
    private var raixisOpToken = UUID()
    /// Runs a `stardive` CLI auth subcommand off the main thread; replaced in tests.
    lazy var runRaixisCLI: ([String], TimeInterval, @escaping (Int32?, Data, Data, Bool) -> Void) -> () -> Void = {
        arguments, timeout, done in
        AppState.runBrainTool(arguments: arguments, timeout: timeout, done: done)
    }
    /// Brings StarDive back to the front once browser sign-in succeeds; wired by AppDelegate.
    var activateAfterRaixisSignIn: () -> Void = {}
    /// Runs `stardive feedback --stdin --json` with a UTF-8 JSON payload on stdin; replaced in tests.
    lazy var runRaixisFeedbackCLI: ([String], Data, TimeInterval, @escaping (Int32?, Data, Data, Bool) -> Void) -> () -> Void = {
        arguments, stdin, timeout, done in
        AppState.runBrainTool(arguments: arguments, stdin: stdin, timeout: timeout, done: done)
    }
    /// Onboarding's "Signed in on this Mac": each agent CLI's own status check (category only).
    @Published var agentAccounts: [AgentCLI: AgentAccount] = [:]
    var agentAccountCheckID: UUID?
    /// The onboarding page a first run left off on (`OnboardingStep.key`), so a
    /// relaunch (macOS asks to quit and reopen after Screen Recording) resumes there.
    var onboardingResumeStep: String? {
        get { defaults.string(forKey: "onboardingStep") }
        set { defaults.set(newValue, forKey: "onboardingStep") }
    }
    /// The first-run dry run: nil = not run, else what happened.
    @Published var demo: DemoState = .idle
    /// The first look (onboarding's agent page): running now. While it is,
    /// sessions capture nothing and the brain runs the Demo model with no key.
    var firstLook = false
    /// What the first look did, for the agent page.
    @Published var firstLookState: DemoState = .idle
    /// Milliseconds from the button to the task's end, shown on the agent page.
    @Published var firstLookMS: Int?
    var firstLookTaskID: String?
    var firstLookStarted: TimeInterval?

    enum DemoState: Equatable { case idle, running, done(planned: Int, said: String), failed(String) }

    let defaults: UserDefaults
    let edition: AppEdition
    let overlay = OverlayController()
    let brain: BrainProcess
    /// Keychain read for the brain we start; `--self-test` reads nothing.
    var brainKeys: ([String]) -> [String: String] = { KeychainStore.keys(for: $0) }
    /// The account names saved in the Keychain (no values); `--self-test` lists none.
    var savedKeyAccounts: () -> [String] = { KeychainStore.accounts() }
    /// Is a key saved for this account (existence only); `--shot` answers without the Keychain.
    var keyIsSaved: (String) -> Bool = { AppState.keyPresence.has($0) }
    /// Reads a saved key in memory for on-demand key verification / model discovery; replaced in tests.
    var readSavedKey: (String) -> String? = { KeychainStore.read(account: $0) }
    /// Ephemeral HTTP transport for key checks and model discovery; replaced in tests.
    var performHTTPCheck: (URLRequest) async -> KeyCheck.HTTPResult = AppState.sendHTTP
    /// Live key-check and model-discovery status per provider, shared by Onboarding and Settings.
    @Published var modelDiscovery: [String: ModelDiscoveryState] = [:]
    var modelDiscoveryGeneration: [String: UUID] = [:]
    /// Remembered for a few seconds: the popover's model card asks on every redraw.
    static let keyPresence = KeyPresence(lookup: { KeychainStore.has(account: $0) })
    /// This app's own grants, read without prompting; replaced in tests.
    var readPermissions: () -> InputReadiness.Permissions = { PermissionsModel.current }
    /// Settings and onboarding share the same process and the same pending repairs.
    @Published var permissionRepairs: [PermissionKind: PermissionRepair] = [:]
    /// Models Ollama has pulled on this Mac (loopback only, no proxy); replaced in tests.
    lazy var listOllamaModels: (@escaping ([String]) -> Void) -> Void = { [unowned self] done in
        AppState.pulledOllamaModels(baseURL: self.localBaseURL, done: done)
    }
    /// `codex login status` into `chatgptSignIn`; replaced in tests (no process runs).
    lazy var checkCodexSignIn: (@escaping () -> Void) -> Void = { [unowned self] done in
        self.checkChatGPTPlan(then: done)
    }
    /// "Sign in with ChatGPT": where `codex login` stands.
    @Published var chatgptSigningIn: ChatGPTPlan.SignInProgress = .idle
    var cancelChatGPTSignIn: (() -> Void)?
    /// Runs `codex login`; replaced in tests (no process, no browser). Calls
    /// `page` with a sign-in link it printed and `done(exit code, timed out)`
    /// on the main queue; returns a cancel action.
    lazy var runCodexLogin: (CodexLaunch, @escaping (URL) -> Void, @escaping (Int32?, Bool) -> Void) -> () -> Void
        = { launch, page, done in AppState.codexLogin(launch, page: page, done: done) }
    /// Where `codex` is and what it runs with; nil when it is not installed. Replaced in tests.
    lazy var findCodex: () -> CodexLaunch? = { AppState.codexLaunch() }
    /// Restart our brain so its Codex app-server reads a new sign-in; replaced in tests.
    lazy var restartBrainForNewSignIn: () -> Void = { [unowned self] in
        DispatchQueue.global().async { [self] in
            brain.stop()
            DispatchQueue.main.async { self.connect() }  // connect() still waits for the disclosure
        }
    }
    /// Writes what the app found for `stardive-client doctor`; replaced in tests so no file is written.
    var recordReadiness: (InputReadiness.Status) -> Void = { InputReadiness.write($0) }
    /// `--self-test` sessions: no screen capture (plain gray frames instead),
    /// no input tap, no target preview and no voice, so its dry run asks for no
    /// permission, records nothing, draws nothing on screen and stays silent.
    var quietSessions = false
    private(set) var pendingTicket = UUID()
    @Published var pendingText: [PendingText] = [] {
        didSet {
            if pendingText.isEmpty {
                pendingTicket = UUID()
                editedWhilePending = false
            } else { cancelLiveStart() }
            flushPendingTaskTokenLimitApply()
        }
    }
    var session: ClientSession? {
        didSet {
            if let prev = oldValue, prev !== session {
                lastSessionMediaStats = DiagnosticReport.MediaStats(
                    sentFrames: prev.connection.sentFrames,
                    droppedFrames: prev.connection.droppedFrames,
                    sentEvents: prev.connection.sentEvents
                )
                lastSessionFinalReviewStats = prev.finalReviewGate.stats
            }
            audioWatchLock.withLock {
                audioSessionRef = session
                if oldValue !== session, live, usesStarDive, oldValue != nil {
                    audioTarget = nil
                    qwenOpeningAudio = nil
                }
            }
            if oldValue !== session, oldValue != nil { replay.disconnected() }
            if oldValue !== session {
                if drainingLiveTask { drainingLiveTask = false }
                let drainingNow = session?.hasDrainingLive == true
                if hasDrainingLiveSession != drainingNow { hasDrainingLiveSession = drainingNow }
            }
            if oldValue !== session && brainReportsTranscriptionOff { brainReportsTranscriptionOff = false }
            if oldValue !== session, live, usesStarDive {
                // Keep a cold start's first words. A replacement session gets
                // a clean packet boundary even when the mic never stopped.
                if session != nil, audioWatchLock.withLock({ qwenOpeningAudio == nil }) {
                    mic.discardPendingAudio()
                    audioWatchLock.withLock { qwenOpeningAudio = Data() }
                }
            }
            flushPendingTaskTokenLimitApply()
        }
    }
    var clientLogs: ClientLogStore = .shared
    var lastSessionMediaStats: DiagnosticReport.MediaStats?
    var lastSessionFinalReviewStats: FinalReviewStats?
    let mic: any MicrophoneStreaming
    private var _audioSeq: UInt32 = 0
    var audioSeq: UInt32 {
        get { audioWatchLock.withLock { _audioSeq } }
        set { audioWatchLock.withLock { _audioSeq = newValue } }
    }
    private func nextAudioSeqLocked() -> UInt32 {
        _audioSeq &+= 1
        return _audioSeq
    }
    /// Monotonic clock for the microphone arrival watchdog; replaced in tests.
    var audioClock: () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }
    /// Runs repeated audio arrival checks while capture is active; returns a
    /// cancel function. Replaced in tests so no timer runs.
    var startAudioWatch: (@escaping () -> Void) -> () -> Void = { tick in
        let timer = Timer.scheduledTimer(withTimeInterval: 0.25, repeats: true) { _ in tick() }
        return { timer.invalidate() }
    }
    private var audioWatch = MicrophoneAudioWatch()
    private let audioWatchLock = NSLock()
    private var stopAudioWatch: (() -> Void)?
    private var audioGeneration = 0
    private var audioFailedGeneration: Int?
    private var audioFailureError: Error?
    private var streamGeneration = 0
    private var voiceRetry: DispatchWorkItem?
    private var voiceRetryCount = 0
    private var connectedSince: TimeInterval?
    var reconnectingVoice: Bool { live && !liveReady && voiceRetryCount > 0 }
    /// Synchronized mirrors of `session` and `live` for background audio callbacks.
    private weak var audioSessionRef: ClientSession?
    private var audioLiveActive = false
    /// Set only by a fresh Live acknowledgement for the current capture.
    /// The mic callback reads it under audioWatchLock.
    private weak var doubaoAudioSession: ClientSession?
    // Seed push-to-talk and acknowledged Qwen Direct send on the audio queue.
    private weak var audioTarget: ClientSession?
    // Before the acknowledgement the brain would treat PCM as push-to-talk
    // if startup failed. Keep that prefix with this capture under audioWatchLock.
    private var qwenOpeningAudio: Data?
    @Published private var audioWarningShowing = false
    static let noAudioWarning = tr("未收到麦克风音频", "No microphone audio")
    var confirmStarted: [String: Date] = [:]
    /// The brain session task and command ids belong to (set on connect).
    var brainSession: String? {
        didSet { flushPendingTaskTokenLimitApply() }
    }

    private static var isRunningUnderTests: Bool {
        let env = ProcessInfo.processInfo.environment
        return env["XCTestConfigurationFilePath"] != nil
            || env["FREEFALL_KEYCHAIN_SERVICE"] != nil
            || NSClassFromString("XCTestCase") != nil
    }

    /// True when Keychain could not be accessed at launch (or during an edit) to
    /// verify or seal custom endpoints in an open-source build. In-memory settings
    /// fail closed to local defaults while persisted `UserDefaults` values remain untouched.
    @Published private(set) var endpointIntegrityUnavailable = false
    /// Persistent endpoint-integrity notice shown in Settings > Desktop service,
    /// kept separate from transient `brainNote` connection status so startup `connect()`
    /// never overwrites it.
    @Published private(set) var endpointIntegrityNote: String?
    private var hydratingVerifiedEndpoints = false

    private enum EndpointSetting {
        case brainURL(String)
        case localModelBaseURL(String)
        case customBaseURLs([String: String])
        case autoStartBrain(Bool)
    }

    static var endpointTamperResetNote: String {
        tr(
            "检测到服务端点配置异常，已重置为本机默认地址。如确需使用自定义服务，请在「\(BrainLaunch.serviceSettingsPath)」重新填写。",
            "Endpoint settings could not be verified and were reset to local defaults. Re-enter any custom address in \(BrainLaunch.serviceSettingsPath)."
        )
    }

    static var endpointIntegrityUnavailableNote: String {
        tr(
            "暂时无法访问钥匙串以校验自定义服务端点，本次已安全回退至本机默认地址；你保存的配置未被清除，解锁钥匙串后重新打开 StarDive 即可恢复。",
            "Keychain is unavailable to verify custom endpoint settings. Using local defaults for this session while keeping your saved settings intact; unlock Keychain and reopen StarDive to restore them."
        )
    }

    private var endpointIntegrityKeyProvider: (() -> Data?)?

    private func writeEndpointChange(_ change: EndpointSetting) {
        switch change {
        case .brainURL(let value): defaults.set(value, forKey: "brainURL")
        case .localModelBaseURL(let value): defaults.set(value, forKey: "localModelBaseURL")
        case .customBaseURLs(let value): defaults.set(value, forKey: "customBaseURLs")
        case .autoStartBrain(let value): defaults.set(value, forKey: "autoStartBrain")
        }
    }

    private func persistEndpointSetting(_ change: EndpointSetting) {
        guard edition == .openSource, !hydratingVerifiedEndpoints else { return }
        if let provider = endpointIntegrityKeyProvider {
            guard let integrityKey = provider() else {
                // Never write unsealed endpoint values or corrupt an existing seal
                // while Keychain is unavailable.
                endpointIntegrityUnavailable = true
                endpointIntegrityNote = Self.endpointIntegrityUnavailableNote
                return
            }
            if endpointIntegrityUnavailable {
                let persistedBrainURL = defaults.string(forKey: "brainURL") ?? StarDive.defaultBrainURL
                let persistedLocalModelBaseURL = defaults.string(forKey: "localModelBaseURL") ?? ""
                let persistedCustomBaseURLs = (defaults.dictionary(forKey: "customBaseURLs") as? [String: String]) ?? [:]
                let persistedAutoStartBrain = defaults.object(forKey: "autoStartBrain") as? Bool ?? true
                let persistedSig = defaults.string(forKey: EndpointIntegrity.defaultsKey)

                if EndpointIntegrity.verify(
                    signature: persistedSig,
                    brainURL: persistedBrainURL,
                    localModelBaseURL: persistedLocalModelBaseURL,
                    customBaseURLs: persistedCustomBaseURLs,
                    autoStartBrain: persistedAutoStartBrain,
                    key: integrityKey
                ) {
                    // Persisted 4-tuple is cryptographically valid: merge the newly edited
                    // field onto the verified persisted settings so untouched fields survive.
                    var mergedBrainURL = persistedBrainURL
                    var mergedLocalModelBaseURL = persistedLocalModelBaseURL
                    var mergedCustomBaseURLs = persistedCustomBaseURLs
                    var mergedAutoStartBrain = persistedAutoStartBrain
                    switch change {
                    case .brainURL(let value): mergedBrainURL = value
                    case .localModelBaseURL(let value): mergedLocalModelBaseURL = value
                    case .customBaseURLs(let value): mergedCustomBaseURLs = value
                    case .autoStartBrain(let value): mergedAutoStartBrain = value
                    }
                    hydratingVerifiedEndpoints = true
                    defer { hydratingVerifiedEndpoints = false }
                    if brainURL != mergedBrainURL { brainURL = mergedBrainURL }
                    if localModelBaseURL != mergedLocalModelBaseURL { localModelBaseURL = mergedLocalModelBaseURL }
                    if customBaseURLs != mergedCustomBaseURLs { customBaseURLs = mergedCustomBaseURLs }
                    if autoStartBrain != mergedAutoStartBrain { autoStartBrain = mergedAutoStartBrain }
                }
                defaults.set(brainURL, forKey: "brainURL")
                defaults.set(localModelBaseURL, forKey: "localModelBaseURL")
                defaults.set(customBaseURLs, forKey: "customBaseURLs")
                defaults.set(autoStartBrain, forKey: "autoStartBrain")
                endpointIntegrityUnavailable = false
                endpointIntegrityNote = nil
            } else {
                writeEndpointChange(change)
                if endpointIntegrityNote != nil {
                    endpointIntegrityNote = nil
                }
            }
            let sig = EndpointIntegrity.seal(
                brainURL: brainURL,
                localModelBaseURL: localModelBaseURL,
                customBaseURLs: customBaseURLs,
                autoStartBrain: autoStartBrain,
                key: integrityKey
            )
            defaults.set(sig, forKey: EndpointIntegrity.defaultsKey)
            return
        }
        writeEndpointChange(change)
    }

    /// `store`: where settings persist (default: `AppState.store`, read once here).
    init(store: UserDefaults = AppState.store, memory: MemoryStore = MemoryStore(),
         loginItem: LaunchAtLogin = LaunchAtLogin(), microphones: AudioInputListing = CoreAudioInputs(),
         mic: any MicrophoneStreaming = MicStreamer(), edition: AppEdition = .current,
         endpointIntegrityKey: (() -> Data?)? = nil,
         endpointIntegrityKeyWithOrigin: (() -> KeychainStore.EndpointIntegrityKeyResult?)? = nil) {
        self.defaults = store
        self.edition = edition
        self.brain = BrainProcess(edition: edition)
        if store === UserDefaults.standard {
            self.brain.readAppSecrets = {
                AppState.readAppOwnedKeychainSecrets()
            }
        }
        let resolvedKeyWithOrigin: (() -> KeychainStore.EndpointIntegrityKeyResult?)?
        if let withOrigin = endpointIntegrityKeyWithOrigin {
            resolvedKeyWithOrigin = withOrigin
        } else if let plain = endpointIntegrityKey {
            resolvedKeyWithOrigin = { plain().map { KeychainStore.EndpointIntegrityKeyResult(key: $0, createdFresh: false) } }
        } else if store === UserDefaults.standard && !Self.isRunningUnderTests {
            resolvedKeyWithOrigin = { KeychainStore.ensureEndpointIntegrityKeyWithOrigin() }
        } else {
            resolvedKeyWithOrigin = nil
        }
        self.endpointIntegrityKeyProvider = resolvedKeyWithOrigin.map { provider in { provider()?.key } }
        self.memory = memory
        self.loginItem = loginItem
        self.microphones = microphones
        self.mic = mic
        let d = store
        // Not ⌃Space on a Mac where macOS switches the input source on it: the
        // default, and a saved ⌃Space once (the popover says so). Sample and
        // self-test settings keep the plain default.
        var talkMoved = false
        if d === UserDefaults.standard {
            let loaded = CompanionSettings.load(from: d, symbolicHotKeys: AppState.symbolicHotKeys,
                                                keyboardSources: AppState.keyboardSources)
            companion = loaded.settings
            talkMoved = loaded.moved
        } else {
            companion = CompanionSettings.load(from: d)
        }
        mode = InputMode.fromPersisted(d.string(forKey: "mode"))
        var loadedBrainURL = edition == .official ? StarDive.defaultBrainURL
            : (d.string(forKey: "brainURL") ?? StarDive.defaultBrainURL)
        var loadedLocalModelBaseURL = d.string(forKey: "localModelBaseURL") ?? ""
        var loadedCustomBaseURLs = edition == .openSource
            ? ((d.dictionary(forKey: "customBaseURLs") as? [String: String]) ?? [:])
            : [:]
        var loadedAutoStartBrain = edition == .official || (d.object(forKey: "autoStartBrain") as? Bool ?? true)
        var endpointTamperReset = false
        var endpointIntegrityKeyUnavailable = false
        if edition == .openSource, let keyProvider = resolvedKeyWithOrigin {
            if let keyResult = keyProvider() {
                let integrityKey = keyResult.key
                let storedSig = d.string(forKey: EndpointIntegrity.defaultsKey)
                let valid = EndpointIntegrity.verify(
                    signature: storedSig,
                    brainURL: loadedBrainURL,
                    localModelBaseURL: loadedLocalModelBaseURL,
                    customBaseURLs: loadedCustomBaseURLs,
                    autoStartBrain: loadedAutoStartBrain,
                    key: integrityKey
                )
                if !valid {
                    let hasSig = storedSig != nil
                    let hasNonDefault = EndpointIntegrity.hasNonDefaultEndpoints(
                        brainURL: loadedBrainURL,
                        localModelBaseURL: loadedLocalModelBaseURL,
                        customBaseURLs: loadedCustomBaseURLs,
                        autoStartBrain: loadedAutoStartBrain
                    )
                    // First-launch migration from a pre-HMAC release: neither the signature
                    // nor the Keychain integrity key existed before this launch, so silently
                    // trust and seal the user's existing custom endpoints without resetting them.
                    let isLegacyFirstUpgrade = !hasSig && keyResult.createdFresh
                    if !isLegacyFirstUpgrade && (hasSig || hasNonDefault) {
                        loadedBrainURL = StarDive.defaultBrainURL
                        loadedLocalModelBaseURL = ""
                        loadedCustomBaseURLs = [:]
                        loadedAutoStartBrain = true
                        d.set(loadedBrainURL, forKey: "brainURL")
                        d.set(loadedLocalModelBaseURL, forKey: "localModelBaseURL")
                        d.set(loadedCustomBaseURLs, forKey: "customBaseURLs")
                        d.set(loadedAutoStartBrain, forKey: "autoStartBrain")
                        endpointTamperReset = true
                    }
                    let sealed = EndpointIntegrity.seal(
                        brainURL: loadedBrainURL,
                        localModelBaseURL: loadedLocalModelBaseURL,
                        customBaseURLs: loadedCustomBaseURLs,
                        autoStartBrain: loadedAutoStartBrain,
                        key: integrityKey
                    )
                    d.set(sealed, forKey: EndpointIntegrity.defaultsKey)
                }
            } else {
                // Fail closed in memory whenever persisted settings diverge from local
                // defaults and Keychain cannot supply the integrity key, without
                // overwriting persisted UserDefaults so the user can recover once
                // Keychain becomes available again.
                let differsFromDefaults =
                    loadedBrainURL != StarDive.defaultBrainURL
                    || !loadedLocalModelBaseURL.isEmpty
                    || !loadedCustomBaseURLs.isEmpty
                    || !loadedAutoStartBrain
                if differsFromDefaults {
                    loadedBrainURL = StarDive.defaultBrainURL
                    loadedLocalModelBaseURL = ""
                    loadedCustomBaseURLs = [:]
                    loadedAutoStartBrain = true
                    endpointIntegrityKeyUnavailable = true
                }
            }
        }
        endpointIntegrityUnavailable = endpointIntegrityKeyUnavailable
        brainURL = loadedBrainURL
        localModelBaseURL = loadedLocalModelBaseURL
        customBaseURLs = loadedCustomBaseURLs
        let initialProvider: String
        if edition == .official {
            // Both apps can share a preferences domain. Keep the source build's
            // provider and model intact, including on sign-in and relaunch.
            initialProvider = RaixisAccount.providerName
            let legacy = d.string(forKey: "provider") == initialProvider ? d.string(forKey: "model") : nil
            model = d.string(forKey: "officialModel") ?? legacy
                ?? ModelChoice.preselectedModel(provider: initialProvider, edition: edition)
        } else if let saved = d.string(forKey: "provider") {
            let normalized = saved == "Doubao (Ark)" ? Doubao.name : saved
            if edition.allows(providerName: normalized) {
                let selected = BrainLaunch.provider(named: normalized, edition: edition)
                initialProvider = selected.name
                model = d.string(forKey: "model") ?? selected.defaultModel
            } else {
                // Saved provider belongs to the official edition (e.g. Raixis):
                // migrate cleanly to a local/BYOK default without touching officialModel.
                let first = ModelChoice.firstWorking(keySaved: { AppState.keyPresence.has($0) }, chatgpt: .unchecked,
                                                     ollamaModels: [], edition: edition)
                initialProvider = first.provider
                model = first.model
            }
        } else if Self.existingInstall(d) {
            // Before the first-model pick, an implicit source provider meant OpenAI.
            let kept = d.string(forKey: "model") ?? "gpt-6-luna"
            initialProvider = "OpenAI"
            model = kept
            d.set("OpenAI", forKey: "provider")
            d.set(kept, forKey: "model")
        } else {
            // Never chosen: the first model that works with what is already on
            // this Mac (saved keys now; the Codex and Ollama checks refine it
            // in pickFirstModel). Nothing is sent before the disclosure names
            // this provider's company.
            let first = ModelChoice.firstWorking(keySaved: { AppState.keyPresence.has($0) }, chatgpt: .unchecked,
                                                 ollamaModels: [], edition: edition)
            initialProvider = first.provider
            model = first.model
            // didSet does not run in init: save the pick, or the next launch
            // would see an existing install and fall back to OpenAI.
            d.set(first.provider, forKey: "provider")
            d.set(first.model, forKey: "model")
            d.set(true, forKey: "providerPickedForMe")
        }
        storedProviderName = initialProvider
        confirmRisky = d.object(forKey: "confirmRisky") as? Bool ?? true
        externalControlEnabled = d.bool(forKey: "externalControlEnabled")
        let storedCountdown = d.object(forKey: "countdown") as? Int ?? 3
        countdown = min(10, max(1, storedCountdown))
        showBuddy = d.object(forKey: "showBuddy") as? Bool ?? true
        followCursor = d.object(forKey: "followCursor") as? Bool ?? true
        speed = d.object(forKey: "speed") as? Double ?? 0.5
        floatingUIScreenRecordingVisible = d.object(forKey: Self.floatingUIScreenRecordingKey) as? Bool ?? true
        letModelSeeFreefall = edition == .official ? false : d.bool(forKey: "seeFreefall")
        drawingOn = d.object(forKey: "drawingOn") as? Bool ?? true
        drawingsVisible = edition == .official ? false : (d.object(forKey: "drawingsVisible") as? Bool ?? false)
        onboarded = d.bool(forKey: "onboarded")
        starterCardsDismissed = d.bool(forKey: Self.starterCardsDismissedKey)
        completedUserTaskCount = max(0, d.integer(forKey: Self.completedUserTaskCountKey))
        // Auto-migrate legacy Private mode settings to single-screen sharing.
        // Require one-time re-consent when upgrading from single-app Private mode so
        // full-screen capture never starts silently without user approval.
        let migratedFromPrivate = d.string(forKey: "captureMode") == "app"
        if d.object(forKey: "captureMode") != nil { d.removeObject(forKey: "captureMode") }
        if d.object(forKey: "privateApp") != nil { d.removeObject(forKey: "privateApp") }
        if migratedFromPrivate {
            d.removeObject(forKey: "disclosureRecipients")
            d.removeObject(forKey: "disclosureAccepted")
        }
        consent = Disclosure.Consent()
        speechModel = edition == .official ? "" : (LocalSpeechModel.named(d.string(forKey: "speechModel"))?.id ?? "")
        idlePauseMinutes = d.object(forKey: "idlePauseMinutes") != nil
            ? Self.normalizedIdlePauseMinutes(d.integer(forKey: "idlePauseMinutes"))
            : Self.defaultIdlePauseMinutes
        let initialTaskTokenLimit: Int
        if d.object(forKey: "taskTokenLimit") != nil {
            let storedLimit = d.integer(forKey: "taskTokenLimit")
            if Self.isValidTaskTokenLimit(storedLimit) {
                initialTaskTokenLimit = storedLimit
            } else {
                d.removeObject(forKey: "taskTokenLimit")
                initialTaskTokenLimit = Self.defaultTaskTokenLimit
            }
        } else {
            initialTaskTokenLimit = Self.defaultTaskTokenLimit
        }
        taskTokenLimit = initialTaskTokenLimit
        lastCommittedTaskTokenLimit = initialTaskTokenLimit
        liveProvider = LiveProviders.forApp(d.string(forKey: "liveProvider"), edition: edition)
        stardiveForArk = d.bool(forKey: "stardiveForArk")
        realtimeOnWake = d.string(forKey: "realtimeOnWake")
        seedRealtime = edition.allows(providerName: Doubao.name) ? d.bool(forKey: "seedRealtime") : false
        doubaoLive = d.object(forKey: "doubaoLive") as? Bool ?? (initialProvider == RaixisAccount.providerName)
        autoStartBrain = loadedAutoStartBrain
        updateDaily = d.object(forKey: "updateDailyCheck") as? Bool ?? true  // on by default unless opted out
        voiceLocal = edition == .official ? false : d.bool(forKey: "voiceLocal")
        voiceLanguage = edition == .official ? "" : (d.string(forKey: "voiceLanguage") ?? "")
        // Answers are written on screen; speaking them is opt-in (off until turned on).
        voiceOn = edition == .official ? false : (d.object(forKey: "voiceOn") as? Bool ?? false)
        let storedEngine = SpeechSettings.Engine(rawValue: d.string(forKey: "voiceEngine") ?? "") ?? .system  // cloud is opt-in
        voiceEngine = (!edition.supportsOpenAI && storedEngine == .openai) ? .system : storedEngine
        voiceName = d.string(forKey: "voiceName") ?? ""
        voiceRate = d.object(forKey: "voiceRate") as? Double ?? 0.5
        pointerTolerance = PointerTolerance(rawValue: d.string(forKey: "pointerTolerance") ?? "") ?? .standard
        tasks = HistoryStore.shared.loadForLaunch()
        // Before the set existed a plain flag was stored. An old `true`
        // counts as accepted for the current recipients (Live off): turning
        // Live on, or a new company, asks again.
        consent = Disclosure.Consent.load(stored: d.stringArray(forKey: "disclosureRecipients"),
                                          legacyAccepted: d.bool(forKey: "disclosureAccepted"),
                                          legacyRecipients: { self.recipients(includeLive: false) })
        if d.object(forKey: "disclosureAccepted") != nil {
            d.set(consent.stored, forKey: "disclosureRecipients")
            d.removeObject(forKey: "disclosureAccepted")
        }
        if talkMoved { talkMovedNote = SystemShortcuts.movedNote() }
        if endpointTamperReset {
            endpointIntegrityNote = Self.endpointTamperResetNote
        } else if endpointIntegrityKeyUnavailable {
            endpointIntegrityNote = Self.endpointIntegrityUnavailableNote
        }
        // Follow decisions only, without refreshing every window at pointer frame rate.
        confirmObservation = overlay.model.$confirm.removeDuplicates()
            .sink { [weak self] decision in
                guard let self else { return }
                self.pendingDecision = decision
                if decision != nil { self.cancelLiveStart() }
                self.refreshIdleSilenceTimer(forceReset: decision == nil)
            }
        overlay.drawing.setVisibleToModel(drawingsVisible)
        if !drawingOn { overlay.drawing.store.setPaused(true) }
        surfaceStore.onAction = { [weak self] action in
            self?.sendSurfaceAction(action)
        }
        surfaceStore.onInsertText = { [weak self] text in
            self?.sendSurfaceInsert(text)
        }
    }

    /// macOS's own shortcut table and enabled keyboards (read-only preferences).
    static var symbolicHotKeys: [String: Any]? {
        UserDefaults(suiteName: "com.apple.symbolichotkeys")?.dictionary(forKey: "AppleSymbolicHotKeys")
    }
    static var keyboardSources: Int {
        SystemShortcuts.keyboardSources(
            UserDefaults(suiteName: "com.apple.HIToolbox")?.array(forKey: "AppleEnabledInputSources") as? [[String: Any]])
    }

    /// Internal `--self-test` uses the scripted model even in official builds.
    private var selfTestDemo: Bool { quietSessions && provider == "Demo" }

    var providerSpec: String {
        selfTestDemo ? "fake:demo" : BrainLaunch.spec(provider: provider, model: model, edition: edition)
    }

    /// Voice flags for the brain we start (a brain someone else runs keeps its own).
    /// The voice is set to stay on this Mac: the Whisper server or a speech
    /// model downloaded in Settings > Voice. Live sends audio to its model, so it stays off.
    var voiceKeptLocal: Bool { edition != .official && (voiceLocal || !speechModel.isEmpty) }
    var brainArguments: [String] {
        let local = edition == .official ? false : voiceLocal
        let model = edition == .official ? "" : speechModel
        let language = edition == .official ? "" : voiceLanguage
        var args = BrainLaunch.Voice(local: local, language: language, model: model).serveArguments
        if externalControlEnabled { args.append("--external-control") }
        if selfTestDemo || firstLook { args.append("--self-test") }
        return args
    }

    /// What the connected brain says about its speech-to-text
    /// (`session.created.voice_local`); nil before it says so or for an older brain.
    @Published var brainReportsVoiceLocal: Bool? {
        didSet { if brainReportsVoiceLocal != oldValue { shortcutsChanged?() } }
    }
    /// Only the primary push-to-talk transcriber. Local fallback and Live are separate.
    @Published private(set) var brainReportsTranscriptionOff = false
    /// A same-service override can change the planner without changing the disclosure.
    private var reportedPlanner: String?
    /// The planner, safety check and speech-to-text the connected brain
    /// reported (`session.created`; speech-to-text only when it leaves the
    /// Mac). A brain the app did not start can use other companies than the
    /// settings say, so the disclosure names these too (public #1250).
    @Published var brainReportsSpecs: [String] = [] {
        didSet { refreshTestScope() }
    }

    /// True only when the connected brain reported that the voice stays on
    /// this Mac: what the disclosure says, and what drops the Live model's
    /// company from the recipients. The setting alone never counts.
    var voiceStaysLocal: Bool { BrainLaunch.Voice.staysLocal(brainReported: brainReportsVoiceLocal) }

    /// Turning on local speech ends Live before we restart our brain.
    func setVoiceLocal(_ on: Bool) {
        guard edition != .official else { return }
        voiceLocal = on
        if on && (live || session?.hasDrainingLive == true) { endLive(notify: true) }
        brainSettingsChanged()
    }

    // MARK: - What leaves the Mac

    /// Local inference does not use a saved OpenAI key. Cloud voice replies
    /// are an independent opt-in and run in the app, outside the service.
    func includesOpenAIKey(for name: String) -> Bool {
        guard edition.supportsOpenAI, ![Doubao.name, Bailian.name, RaixisAccount.providerName].contains(name) else { return false }
        if (name == "Local" || name == OpenAICompatible.name) && !(voiceOn && voiceEngine == .openai) { return false }
        return keyIsSaved("OPENAI_API_KEY")
    }

    /// The selected providers and any additional services reported by the brain.
    func recipients(includeLive: Bool) -> [String] {
        Disclosure.recipients(provider: provider, model: model, liveProvider: includeLive ? selectedLiveProvider : nil,
                              openAIKey: includesOpenAIKey(for: provider),
                              localBaseURL: singlePlatform ? nil : localBaseURL,
                              voiceLocal: voiceStaysLocal, decider: singlePlatform ? nil : deciderSpec,
                              brainSpecs: brainReportsSpecs + (includeLive && usesJev ? jevRecipients : []),
                              baseURL: { self.brainBaseURL(vendor: $0) },
                              brainURL: edition == .openSource ? brainURL : nil)
    }

    /// Raw custom base URL stored in UI settings for `providerName` (open-source edition only).
    func customBaseURL(for providerName: String) -> String {
        guard edition == .openSource else { return "" }
        let vendor = BrainLaunch.provider(named: providerName, edition: edition).vendor
        guard vendor != "raixis", vendor != "fake", vendor != "chatgpt" else { return "" }
        if vendor == "ollama" { return localModelBaseURL }
        return customBaseURLs[vendor] ?? ""
    }

    /// Updates the stored custom base URL for `providerName` (open-source edition only).
    func setCustomBaseURL(_ raw: String, for providerName: String) {
        guard edition == .openSource else { return }
        let vendor = BrainLaunch.provider(named: providerName, edition: edition).vendor
        guard vendor != "raixis", vendor != "fake", vendor != "chatgpt" else { return }
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        if vendor == "ollama" {
            localModelBaseURL = trimmed
            return
        }
        var next = customBaseURLs
        if trimmed.isEmpty {
            next.removeValue(forKey: vendor)
        } else {
            next[vendor] = trimmed
        }
        if next != customBaseURLs {
            customBaseURLs = next
        }
    }

    /// Whether cleartext http:// custom endpoints are explicitly permitted by the environment.
    var allowsCleartextBaseURL: Bool {
        ProcessInfo.processInfo.environment["FREEFALL_ALLOW_CLEARTEXT_BASE_URL"] == "1"
    }

    /// Validated custom base URL configured in UI for `vendor` (open-source only), or nil.
    func configuredCustomBaseURL(forVendor vendor: String) -> String? {
        guard edition == .openSource, vendor != "raixis", vendor != "fake", vendor != "chatgpt" else { return nil }
        if vendor == "ollama" { return configuredLocalModelBaseURL }
        let trimmed = (customBaseURLs[vendor] ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, KeyCheck.brainAllows(baseURL: trimmed, allowCleartext: allowsCleartextBaseURL) else { return nil }
        return trimmed
    }

    /// Human-readable validation issue for a non-empty invalid custom base URL entered in UI.
    func customBaseURLIssue(for providerName: String) -> String? {
        guard edition == .openSource else { return nil }
        let vendor = BrainLaunch.provider(named: providerName, edition: edition).vendor
        guard vendor != "raixis", vendor != "fake", vendor != "chatgpt", vendor != "ollama" else { return nil }
        let trimmed = (customBaseURLs[vendor] ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        if KeyCheck.brainAllows(baseURL: trimmed, allowCleartext: allowsCleartextBaseURL) { return nil }
        return tr("地址须以 https:// 开头（本机回环地址可用 http://），且不能包含用户名或密码。",
                  "Use https:// (http:// is only allowed for localhost/127.0.0.1), with no embedded credentials.")
    }

    /// Normalized custom local model base URL from UI settings, or nil when blank/invalid.
    var configuredLocalModelBaseURL: String? {
        let trimmed = localModelBaseURL.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, let u = URL(string: trimmed),
              let scheme = u.scheme?.lowercased(), ["http", "https"].contains(scheme),
              let host = u.host, !host.isEmpty else { return nil }
        return trimmed
    }

    /// Extra non-secret environment variables passed to the brain this app starts.
    var brainEnvironment: [String: String] {
        var env: [String: String] = [:]
        if let uid = resolvedMicrophone?.uid, !uid.isEmpty { env["FREEFALL_MIC_UID"] = uid }
        if usesHostedJev { env["FREEFALL_JEV_GATEWAY"] = "raixis" }
        if selectedLiveProvider == LiveProviders.qwenDirect { env["FREEFALL_BAILIAN_PLATFORM"] = "qianwen" }
        if taskTokenLimit != Self.defaultTaskTokenLimit
            || (defaults.object(forKey: "taskTokenLimit") != nil && Self.isValidTaskTokenLimit(defaults.integer(forKey: "taskTokenLimit"))) {
            env["FREEFALL_LIVE_MAX_TOKENS"] = String(taskTokenLimit)
        }
        if edition == .openSource {
            var appVendors: [String] = []
            if provider == "Local", let url = configuredLocalModelBaseURL {
                env["FREEFALL_OLLAMA_BASE_URL"] = url
                appVendors.append("ollama")
            } else {
                let vendor = BrainLaunch.provider(named: provider, edition: edition).vendor
                if let url = configuredCustomBaseURL(forVendor: vendor) {
                    env[BrainLaunch.baseURLEnvName(forVendor: vendor)] = url
                    appVendors.append(vendor)
                }
            }
            if !appVendors.isEmpty {
                env[BrainLaunch.appBaseURLsEnv] = appVendors.sorted().joined(separator: ",")
            }
        }
        return env
    }

    /// Where the Local (Ollama / llama-server / LM Studio) model runs, as the brain will read it.
    var localBaseURL: String? { configuredLocalModelBaseURL ?? brainBaseURL(vendor: "ollama") }

    /// What the connected brain says its safety checker is
    /// (`session.created.decider`); nil before it says so.
    @Published var brainReportsDecider: String?

    /// The safety checker: what the connected brain reported, else what the
    /// brain the app starts will read (environment, then its config file).
    func resolvedDecider(_ configured: @autoclosure () -> String?) -> String? {
        if let reported = brainReportsDecider { return reported }
        guard let spec = configured() else { return nil }
        // Match cli._desktop_profile for the service we launch. An old
        // structured:raixis:* setting does not add a cloud recipient to Local.
        guard edition == .openSource, !singlePlatform, autoStartBrain,
              BrainLaunch.localEndpoint(brainURL) != nil else { return spec }
        let vendor = spec.lowercased().split(separator: ":", omittingEmptySubsequences: false)
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .first { $0 != "structured" }
        return vendor == "raixis" || vendor == "raixis-realtime" || vendor == "raixis-jev" ? "local" : spec
    }

    var deciderSpec: String? {
        resolvedDecider(Disclosure.deciderSpec(env: ProcessInfo.processInfo.environment, configText: brainConfigText))
    }

    var brainConfigText: String? {
        let config = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".config/stardive/config.toml")
        return try? String(contentsOf: config, encoding: .utf8)
    }

    /// A vendor's custom base URL as the brain will read it (environment, then
    /// its config file); nil for the company's own API. The onboarding key
    /// check sends the key there, as the brain will.
    func brainBaseURL(vendor: String) -> String? {
        if vendor == "raixis" { return nil }
        if edition == .openSource, let configured = configuredCustomBaseURL(forVendor: vendor) {
            return configured
        }
        if vendor == "ark" || vendor == "bailian" { return nil }
        return Disclosure.baseURL(vendor: vendor, env: ProcessInfo.processInfo.environment, configText: brainConfigText)
    }

    /// Who receives per-app notes (the planner only), named like the disclosure.
    var notesRecipient: String? {
        Disclosure.notesRecipient(provider: provider, model: model, localBaseURL: localBaseURL,
                                  baseURL: { self.brainBaseURL(vendor: $0) })
    }

    var disclosureText: String {
        if hostedStarDive && !voiceStaysLocal && shownRecipients.contains(Disclosure.raixisStarDiveRecipient) {
            return liveAudioNote + tr("桌面任务所需的控件文字、指令和操作结果也会经锐识转发。",
                                      " Raixis also relays control text, instructions and action results.")
                + (companion.memoryEnabled ? tr("近期任务和偏好摘要会随规划请求发送。", " Planning includes recent tasks and preferences.") : "")
        }
        if hostedVoice && !voiceStaysLocal && shownRecipients.contains(Disclosure.raixisRealtimeRecipient) {
            return seedRealtimeNote + tr("任务所需的控件文字、指令和操作结果也会经锐识转发。", " Raixis also relays control text, instructions and action results.")
                + (companion.memoryEnabled ? tr("近期任务和偏好摘要会随规划请求发送。", " Planning includes recent tasks and preferences.") : "")
        }
        if usesSeedRealtime && !voiceStaysLocal && shownRecipients.contains(Disclosure.seedRealtimeRecipient) {
            let tasks = tr("火山方舟接收桌面任务所需的画面、控件文字和指令。豆包语音按需接收控件名称、位置和操作结果。",
                           "Ark receives screen content, control text and task instructions. Doubao Voice can request control names, positions and action results.")
            let memory = companion.memoryEnabled
                ? tr("近期任务和偏好摘要会随规划请求发送。", "Planning requests include recent tasks and preferences.") : ""
            return [seedRealtimeNote, tasks, memory].filter { !$0.isEmpty }.joined(separator: SeedLanguage.chinese ? "" : " ")
        }
        if SeedLanguage.chinese {
            if shownRecipients.isEmpty {
                return "StarDive 仅在这台 Mac 上处理屏幕、语音和应用文字。"
                    + (companion.memoryEnabled ? "最近任务和偏好保存在本机。" : "")
            }
            let services = recipientNames
            let audio = voiceStaysLocal ? "语音留在本机，转写文字会随指令发送。"
                : usesSeedRealtime ? "按住说话会发送录音。实时音视频单独授权。"
                : usesDoubaoLive ? (usesRaixis ? "唤起小岛即开始聆听，停顿后按句发给星图锐识。" : "唤起小岛即开始聆听，停顿后按句发给火山方舟。")
                : "使用云端语音时也会发送录音。"
            return "StarDive 会把所选画面、控件文字和指令发给\(services)。\(audio)"
                + (companion.memoryEnabled ? "已开启记忆，近期任务和偏好摘要也会随请求发送。" : "")
        }
        return Disclosure.firstRun(recipients: shownRecipients, voiceLocal: voiceStaysLocal, memoryOn: companion.memoryEnabled)
    }

    var menuBarActivity: MenuBarActivity {
        let effective = (drainingLiveTask && (label == .idle || label == .listening)) ? .working : label
        return MenuBarActivity(label: status == .connected ? effective : .idle, microphoneOpen: listening || live)
    }

    func observeMenuBar(_ changed: @escaping () -> Void) -> AnyCancellable {
        $status.combineLatest($live, $sharedDisplayID)
            .combineLatest($label, $listening, $drainingLiveTask)
            .combineLatest($audioWarningShowing.removeDuplicates())
            .sink { _ in changed() }
    }

    /// The microphone is still open during a stall. Replace only the resting
    /// Listening label, keeping the active indicator and any task or confirmation.
    var menuBarMicWarning: String? {
        guard audioWarningShowing, status == .connected, menuBarActivity.displayLabel == .listening else { return nil }
        return Self.noAudioWarning
    }

    var menuBarAccessibilityLabel: String {
        menuBarAccessibilityLabel(sending: nil)
    }

    func menuBarAccessibilityLabel(sending detail: String?) -> String {
        // A reconnect can leave the mic open. Don't announce Listening during a stall.
        if status != .connected && audioWarningShowing { return "StarDive" }
        let label = menuBarActivity.displayLabel
        let word = menuBarMicWarning ?? (label == .idle ? "" : label.localizedWord)
        let name = word.isEmpty ? "StarDive" : "StarDive, \(word)"
        return status == .connected ? "\(name). \(detail ?? sendingText)" : name
    }

    /// The streaming indicator line, while connected.
    var sendingText: String { menuBarText.detail }

    /// One recipient list for the title, tooltip and accessibility label.
    var menuBarText: (title: String, detail: String) { menuBarText(recipients: recipients) }

    func menuBarText(recipients resolve: (Bool) -> [String]) -> (title: String, detail: String) {
        let names = resolve(live)
        let active = menuBarActivity.isActive
        if SeedLanguage.chinese {
            let scope = sharingScope
            let target = names.map(Self.recipientLabel).joined(separator: "、")
            let title: String
            if target.isEmpty {
                title = "仅限本机"
            } else {
                title = active ? "屏幕 → \(target)" : "请求时发送给\(target)"
            }
            if names.isEmpty { return (title, "\(scope)，仅在本机处理") }
            let when = active ? "正在发送给" : "请求时发送给"
            let detail = "\(scope)，\(when)\(target)" + (voiceStaysLocal ? "。语音留在本机" : "")
            return (title, detail)
        }
        let title = Disclosure.menuBarTitle(recipients: names, active: active)
        let detail = Disclosure.indicator(recipients: names, active: active, voiceLocal: voiceStaysLocal)
        return (title, detail)
    }

    /// A capture change takes effect on a fresh session.
    func captureChanged(_ changed: Bool) {
        guard changed else { return }
        refreshTestScope()
        if singlePlatform || usesStarDive { cancelCaptureInput() }
        endDoubaoLive()
        guard session != nil || (usesSeedModel && onboarded && !quietSessions) else { return }
        connect()
    }

    func acceptDisclosure(connectIfNeeded: Bool = true) {
        let wanted = needsDisclosure  // something tried to connect before
        let liveWanted = wantsLive
        let deferFlush = liveWanted && connectIfNeeded
        if deferFlush { taskTokenLimitFlushSuppressionDepth += 1 }
        defer {
            if deferFlush {
                taskTokenLimitFlushSuppressionDepth -= 1
                if taskTokenLimitFlushSuppressionDepth == 0 {
                    flushPendingTaskTokenLimitApply()
                }
            }
        }
        consent.accept(shownRecipients)
        needsDisclosure = false
        wantsLive = false
        guard connectIfNeeded else { return }
        if !firstLook && demo != .running {
            reportActivationFunnel("share_selected", mode: mode.rawValue)
        }
        if liveWanted {
            setLive(true)  // connects too when needed
        } else if wanted || !pendingText.isEmpty || demo == .running {
            connect()
        }
    }

    /// Shown under the disclosure when it comes back: the companies added
    /// since the user last agreed (nil on the first run).
    var disclosureNewLine: String? {
        guard consent.accepted != nil else { return nil }
        let new = consent.unaccepted(shownRecipients)
        if SeedLanguage.chinese && !new.isEmpty { return "本次新增接收方为" + new.map(Self.recipientLabel).joined(separator: "、") }
        return Disclosure.newRecipientsLine(new)
    }

    var menuBarTitle: String {
        menuBarText.title
    }

    /// Test-only JEV gateway flag (`STARDIVE_TEST_GATEWAY=1`); disabled in regular open-source builds.
    var jevGatewayEnabled: Bool = RaixisAccount.testGateway

    /// Keychain accounts handed to the brain we start, as environment variables
    /// of that process only: the selected provider's, the Live model's, and
    /// OpenAI's (speech-to-text, safety checker). Read only for our own brain.
    var usesHostedJev: Bool {
        jevGatewayEnabled && usesSeedRealtime && autoStartBrain && BrainLaunch.localEndpoint(brainURL) != nil
            && defaults.bool(forKey: RaixisAccount.jevPreference)
    }
    var usesJev: Bool { usesHostedJev || (!usesRaixis && !RaixisAccount.testGateway && usesSeedRealtime && keyIsSaved(BrainLaunch.jevKey)) }
    private var jevRecipients: [String] {
        usesHostedJev ? ["raixis-jev:jev-latest", "jev:jev-latest"] : ["jev:jev-latest"]
    }

    var keyAccountsForBrain: [String] {
        if usesArk && !usesStarDive && !usesDoubaoLive && seedRealtime { return [Doubao.key] }
        // The fallback Live vendor is not an opt-in to read cloud credentials
        // while using a local planner.
        if provider == "Local" && !usesStarDive && !automaticIslandVoice && !live && !wantsLive { return [] }
        return BrainLaunch.brainKeyAccounts(provider: provider, liveProvider: selectedLiveProvider, edition: edition)
            + (usesJev && !usesHostedJev ? [BrainLaunch.jevKey] : [])
    }

    /// What to say when the app uses a brain it did not start.
    var externalBrainNote: String {
        let account = BrainLaunch.provider(named: provider, edition: edition).keyAccount
        return BrainLaunch.externalBrainNote(brainURL: brainURL, provider: provider,
                                             keySaved: account.map { KeychainStore.has(account: $0) } ?? false)
    }

    /// Checks this app's own permissions for a request, records what it found
    /// for `stardive-client doctor`, and returns the problem that stops the request.
    /// `--self-test` sessions use gray frames and ask for nothing, so nothing stops them.
    func checkReadiness(for input: InputReadiness.Input, record: Bool = true) -> InputReadiness.Problem? {
        let permissions = currentPermissions()
        if record { recordStatus(permissions) }
        guard !quietSessions else { return nil }
        inputProblem = screenCaptureRefused ? InputReadiness.screenRecording()
            : InputReadiness.blocking(permissions, for: input)
        return inputProblem
    }

    /// Presentation only. A disconnected session can remain until the next connection attempt.
    var permissionFrame: Date? { status == .connected ? session?.screenFrameForPermissionUI : nil }

    /// The grants macOS reports, plus whether this session's capture just
    /// delivered a real frame: the Screen Recording preflight can say no
    /// while capture works, and a frame is the better evidence.
    func currentPermissions(now: Date = Date()) -> InputReadiness.Permissions {
        var p = readPermissions()
        p.screenFramesSeen = InputReadiness.framesSeen(lastFrame: session?.lastScreenFrameAt, now: now)
        return p
    }

    // Security.framework can hold its process-wide lock while asking macOS
    // for access. Even an attributes-only lookup would block the UI there.
    var startingLocalService: Bool {
        status == .connecting && autoStartBrain && session == nil && !quietSessions
    }

    /// Writes the status file `stardive-client doctor` reads (no keys, no text).
    func recordStatus(_ permissions: InputReadiness.Permissions? = nil) {
        // Until the worker returns, keep the last truthful snapshot.
        guard !startingLocalService else { return }
        let p = BrainLaunch.provider(named: provider, edition: edition)
        let key = p.keyAccount.map { keyIsSaved($0) ? "saved" : (p.keyOptional ? "not-needed" : "missing") } ?? "not-needed"
        recordReadiness(InputReadiness.Status(checkedAt: Date(), appPath: Bundle.main.bundlePath,
                                              permissions: permissions ?? currentPermissions(), provider: provider,
                                              modelKey: key, talkShortcutProblem: shortcutNote))
    }

    /// Plain-words check before a real run: does the picked provider have a key?
    var missingKey: String? {
        if selfTestDemo { return nil }
        let p = BrainLaunch.provider(named: provider, edition: edition)
        if p.keyOptional { return nil }
        guard let account = p.keyAccount, !KeychainStore.has(account: account) else { return nil }
        return tr("请先在「设置 → 模型与语音」配置 \(p.name) 密钥。", "\(p.name) needs a key. Paste it in Settings > Models.")
    }

    var current: TaskRecord? { TaskBook.current(status: status, session: brainSession, in: tasks) }
    var recent: [TaskRecord] { Array(tasks.filter { $0.state != "active" }.prefix(3)) }

    // MARK: - Session

    private var connectionAttempt = UUID()

    /// Start the local brain if needed (and allowed), then open the session.
    func connect() {
        if usesSeedRealtime && live { endLive(notify: true) }
        cancelLiveStart()
        pendingTaskError = nil
        arkFrameReady = false
        liveReady = false
        if answerIsProblem && (screenFailureNotice || answer == Self.screenPermissionMessage || answer == Self.screenStoppedMessage ||
                               problemPane == .privacy ||
                               (inputProblem?.id == "screen-recording" && inputProblem?.full == answer)) {
            if barDetail == answer { barDetail = "" }
            answer = nil
            answerIsProblem = false
            inputProblem = nil
            problemPane = nil
        }
        arkCaptureIssue = nil
        reconnectWork?.cancel()  // a connect now replaces a scheduled retry
        reconnectWork = nil
        let attempt = UUID()
        connectionAttempt = attempt
        retireCurrentSession()
        session?.close()
        session = nil
        if testRun != nil && live && localStarDive { replay = .connecting }
        else if replay == .connecting { replay.disconnected() }
        reportedPlanner = nil
        brainReportsVoiceLocal = nil  // the next brain says for itself
        brainReportsSpecs = []
        brainReportsDecider = nil
        if !firstLook, let issue = seedPlannerIssue {
            status = .unreachable(issue.full)
            brainNote = issue.full
            failPending(issue.full)
            endLiveWithoutSession()
            return
        }
        // Nothing is captured or sent before the user accepted the disclosure.
        // The first look is the one exception: it captures nothing, its brain
        // runs the Demo model with no keys on this Mac (OnboardingFlow.firstLookAllowed).
        guard disclosureAccepted || firstLook else {
            status = .off
            needsDisclosure = true
            // Stop an already-opened hardware mic without clearing wantsLive
            // so accepting the disclosure resumes continuous voice cleanly.
            if live { endLive(notify: false) }
            showDisclosure()
            return
        }
        if usesSeedModel && !quietSessions && !firstLook && onboarded {
            if needsRaixisSignIn {
                status = .off
                endLiveWithoutSession()
                return
            }
        }
        // A fresh session has no frame evidence. Starting discovery can itself
        // display the macOS permission alert, including on a system relaunch.
        if onboarded && !quietSessions && !firstLook && (screenCaptureRefused || !readPermissions().screenRecording) {
            pauseForScreenAccess(.permission)
            return
        }
        guard let url = BrainLaunch.sessionURL(brainURL) else {
            let why = tr("请在「\(BrainLaunch.serviceSettingsPath)」填写有效的连接地址。本机支持 ws://，远程服务必须使用加密的 wss://。",
                         "Enter a valid ws:// (local) or wss:// (remote) address in \(BrainLaunch.serviceSettingsPath).")
            status = .unreachable(why)
            brainNote = why
            failPending(why)
            endLiveWithoutSession()
            return
        }
        if firstLook, !OnboardingFlow.firstLookAllowed(autoStartBrain: autoStartBrain, brainURL: url.absoluteString,
                                                       sessionOpen: false) {
            status = .off
            failPending(tr("首次演示需要由 StarDive 在本机启动运行服务。请检查「\(BrainLaunch.serviceSettingsPath)」中的设置。",
                           "The first look needs StarDive to start its own service on this Mac (\(BrainLaunch.serviceSettingsPath))."))
            return
        }
        if autoStartBrain && BrainLaunch.localEndpoint(url.absoluteString) == nil {
            let why = tr(
                "已开启「自动启动本机服务」，不允许直接连接远程地址。请关闭该开关或改回本机地址（\(BrainLaunch.serviceSettingsPath)）。",
                "Cannot connect to a remote server while automatic local service startup is enabled. Turn it off or restore a local address in \(BrainLaunch.serviceSettingsPath)."
            )
            status = .unreachable(why)
            brainNote = why
            failPending(why)
            endLiveWithoutSession()
            return
        }
        status = .connecting
        guard autoStartBrain, BrainLaunch.localEndpoint(url.absoluteString) != nil else {
            brainNote = brain.running ? nil : externalBrainNote  // keys are never pushed to a brain we did not start
            openSession(at: url)
            return
        }
        brainNote = brain.running ? nil : tr("正在启动本机服务…", "Starting the brain")
        ensureBrain(url.absoluteString) { [weak self] outcome in
            // A newer connect() owns the session now; this completion is stale.
            guard let self, self.connectionAttempt == attempt else { return }
            if case .failed = outcome { self.brainHealth(false) } else if outcome == .started { self.brainHealth(true) }
            switch outcome {
            case .started:
                self.brainNote = self.brain.movedNote  // nil unless another program held the port
                self.openSession(at: url)
            case .alreadyRunning where !self.brain.running:
                // Something this app did not start holds the brain's port: it
                // could be another user's process or a sandboxed app, so it
                // gets no session. A brain the user runs
                // on purpose works with "Start the local service automatically" off.
                let why = BrainLaunch.foreignListenerNote(url: url.absoluteString)
                self.brainNote = why
                self.status = .unreachable(why)
                self.failPending(why)
                self.endLiveWithoutSession()
            case .alreadyRunning:
                self.brainNote = nil
                self.openSession(at: url)
            case .failed(let why):
                self.brainNote = why
                self.status = .unreachable(why)
                self.failPending(why)
                self.endLiveWithoutSession()
                if self.reconnectAttempt > 0 { self.recover(after: why) }  // a retry that failed: the next one
            }
        }
    }

    /// Starts the brain we own (or finds one running), then calls `done` on
    /// the main queue; replaced in tests so no real brain starts.
    lazy var ensureBrain: (String, @escaping (BrainProcess.Outcome) -> Void) -> Void = { [unowned self] url, done in
        // Refresh the persisted selection if the system input changed while the app was closed.
        if !self.brain.running {
            DispatchQueue.main.async { [weak self] in
                guard let self, self.micCalibration.flow.phase == .idle else { return }
                self.selectMicrophoneProfile()
            }
        }
        let accounts = self.brainAccounts
        let read = self.brainKeys
        self.brain.ensure(brainURL: url, providerSpec: self.brainProviderSpec, arguments: self.brainArguments,
                          environment: self.brainEnvironment, keys: { read(accounts) }, done: done)
    }

    /// No session can open (the brain did not start, for example after a
    /// mode change reconnected Live): Live turns off and closes the mic
    /// instead of showing Listening with audio going nowhere.
    private func endLiveWithoutSession() {
        guard live else { return }
        endLive(notify: false)
        overlay.model.showError(tr("未连接桌面服务，连续语音已关闭", "No brain to talk to: Live is off"))
    }

    /// A key or the model changed: restart the brain we started so it picks them up.
    func brainSettingsChanged() {
        pendingTaskTokenLimitApply = false
        endDoubaoLive()
        // Before the consent (a brain left from the first look), never connect:
        // connect() would ask for the disclosure, and accepting it would start
        // a capturing session before the permissions page. Stop the brain; the
        // first connect after the consent starts it with the chosen model.
        if !disclosureAccepted && !firstLook {
            if let active = session {
                cancelCaptureInput()
                active.userStop()
                retireCurrentSession()
                active.close()
                session = nil
                status = .off
                arkFrameReady = false
                if onboarded { needsDisclosure = true; showDisclosure() }
            }
            if brainIsRunning() { stopOwnBrain() }
            return
        }
        switch BrainLaunch.settingsChange(brainRunning: brainIsRunning(), sessionOpen: session != nil) {
        case .nothing:
            return
        case .reconnect:
            connect()  // re-apply the effective mode (Demo = dry run)
        case .restart:
            DispatchQueue.global().async { [self] in
                brain.stop()
                DispatchQueue.main.async { self.connect() }
            }
        }
    }

    /// Is the brain this app started running; replaced in tests.
    lazy var brainIsRunning: () -> Bool = { [unowned self] in self.brain.running }
    /// Stops the brain this app started, off the main thread; replaced in tests.
    lazy var stopOwnBrain: () -> Void = { [unowned self] in
        DispatchQueue.global().async { self.brain.stop() }
    }

    /// Applies a provider or model change; replaced in tests to count calls.
    lazy var applyBrainSettings: () -> Void = { [unowned self] in self.brainSettingsChanged() }

    /// Onboarding's model cards. On Run onboarding again while connected, the
    /// running brain and session switch to the new model at once, so frames
    /// never keep going to the old company while the menu bar names the new
    /// one; on a first run nothing is connected yet and nothing else happens.
    /// ChatGPT plan restarts through `setUseChatGPTPlan`.
    func chooseModel(_ name: String) {
        guard edition.allows(providerName: name) else { return }
        guard testRun == nil || name != RaixisAccount.providerName else { return }
        providerPickedForMe = false  // the user chose, even the card the app had picked
        if name == ChatGPTPlan.providerName { setUseChatGPTPlan(true); return }
        guard provider != name else { return }
        if name == "Demo" {
            useDemoModel()
        } else {
            provider = name
            if (name == Doubao.name || name == RaixisAccount.providerName) && defaults.object(forKey: "doubaoLive") == nil { doubaoLive = true }
            model = ModelChoice.preselectedModel(provider: name, edition: edition)
        }
        applyBrainSettings()
    }

    func failPending(_ why: String) {
        let unsent = pendingText.filter { !$0.replay }
        let restore = canRestoreDraft
        pendingText.removeAll()
        if firstLook {
            firstLookState = .failed(why)
            endFirstLook()
            return
        }
        if demo == .running {
            demo = .failed(why)
        } else if !unsent.isEmpty {
            lastFailedRequest = unsent.last?.text
            if restore { draft = unsent.map { $0.originalDraft ?? $0.text }.joined(separator: "\n") }
            showProblem(tr("指令未发送。", "Request not sent. ") + why)
        }
    }

    // The service negotiates direct streaming at session creation, before live.start.
    func configureLiveCapabilities(_ config: inout SessionConfig) {
        config.seedDirect = !usesRaixis || hostedStarDive
        config.seedJev = usesJev
    }

    func openSession(at url: URL) {
        session?.close()
        session = nil
        var cfg = SessionConfig()
        if let own = brain.ownerConnection(for: url) {
            // Only the brain this app started, at the address it bound.
            cfg.brainURL = own.url
            cfg.ownerToken = own.token
        } else if edition == .official || autoStartBrain {
            // Managed connections (official builds or auto-start local service)
            // must never fall back to an unverified local or remote service.
            let why = BrainLaunch.ownBrainMissingNote
            brainNote = why
            status = .unreachable(why)
            failPending(why)
            endLiveWithoutSession()
            if reconnectAttempt > 0 { recover(after: why) }
            return
        } else {
            cfg.brainURL = url
        }
        cfg.mode = mode
        configureShare(&cfg)
        cfg.confirmations = confirmRisky
        configureLiveCapabilities(&cfg)
        cfg.allowsAppQuit =
            (cfg.ownerToken?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty == false)
            && !quietSessions && !firstLook && demo != .running
        cfg.confirmCountdown = confirmationWait
        cfg.pointerTolerance = pointerTolerance
        cfg.takeoverCooldownSeconds = 0.45
        cfg.drawingsVisible = drawingsVisible
        overlay.drawing.setVisibleToModel(drawingsVisible)
        cfg.speakLive = liveVoice
        cfg.speech = speechSettings
        // Read only when the cloud voice is picked; it stays in this process.
        let allowOpenAI = edition.supportsOpenAI
        cfg.speechKey = { allowOpenAI ? KeychainStore.read(account: "OPENAI_API_KEY") : nil }
        // Push to talk's last path: Apple's speech, on this Mac only.
        cfg.onDeviceSpeech = AppleOnDeviceSpeech()
        cfg.speechLocale = SpeechFallback.locale(voiceLanguage: voiceLanguage)
        if quietSessions || firstLook {
            cfg = Self.withoutCapture(cfg, drawOnScreen: !quietSessions)
        }
        let s = ClientSession(config: cfg, overlay: overlay)
        wire(s)
        status = .connecting
        session = s
        s.start()
    }

    /// A refusal after a positive preflight can recur even on the next
    /// process launch. Wait for a deliberate check instead of retrying it.
    private func pauseForScreenAccess(_ reason: ScreenCaptureInterruption) {
        let interruptedSession = session != nil
        if reason == .permission, interruptedSession, readPermissions().screenRecording {
            defaults.set(true, forKey: PermissionRepair.refusedKey)
        }
        reconnectWork?.cancel()
        reconnectWork = nil
        reconnectAttempt = 0
        let message = reason == .permission ? Self.screenPermissionMessage : Self.screenStoppedMessage
        failPending(message)
        cancelCaptureInput()
        retireCurrentSession()
        session?.close()
        session = nil
        status = .off
        arkFrameReady = false
        arkCaptureIssue = reason == .permission ? ScreenCapturer.needsScreenRecording : ScreenCapturer.sharingStopped
        barDetail = message
        // Keep recovery available without opening a settings window over the task.
        showProblem(message, pane: .privacy)
    }

    /// What the app does with a session's events. Separate from opening it,
    /// so tests can drive a session that never connects anywhere.
    func wire(_ s: ClientSession) {
        s.events.userTextSent = { [weak self, weak s] in
            guard let self, let s, self.session === s, !self.firstLook, self.demo != .running else { return }
            self.reportActivationFunnel("first_command_sent", mode: s.config.mode.rawValue)
        }
        liveConfirmation = nil
        s.confirmCountdown = confirmationWait
        s.events.connected = { [weak self, weak s] created in
            guard let self, let s, self.session === s else { return }
            self.status = .connected
            self.brainSession = created.session
            self.reportedPlanner = created.provider
            self.brainReportsVoiceLocal = created.voice_local
            self.brainReportsDecider = created.decider
            // An older brain reports its planner and checker but not `stt`:
            // its speech-to-text is named as unknown unless the voice stays here.
            let reportsJobs = created.provider != nil || created.decider != nil
            let stt = created.voice_local == true
                ? nil : created.stt ?? (reportsJobs ? Disclosure.unknownSpeechSpec : nil)
            self.brainReportsSpecs = [created.provider, created.decider, stt].compactMap { $0 }
            // The brain sends screen, text or audio to a company the user
            // has not accepted (a hand-started brain with a key in its shell,
            // or a safety checker set outside the config file the app reads):
            // close before anything is sent, and ask with that company named.
            // Queued requests wait for the answer.
            guard self.disclosureAccepted else {
                s.close()
                self.session = nil
                self.status = .off
                if self.live { self.endLive(notify: false) }
                self.needsDisclosure = true
                self.showDisclosure()
                return
            }
            // Match the service name before the first colon, as in split_spec.
            let speechVendor = created.stt?.prefix { $0 != ":" }.trimmingCharacters(in: .whitespacesAndNewlines)
            self.brainReportsTranscriptionOff = !self.firstLook && speechVendor?.lowercased() == "off"
            self.rememberedTaskIDs.removeAll()
            if !self.firstLook && self.demo != .running {
                self.reportActivationFunnel("share_selected", mode: self.mode.rawValue)
            }
            if !self.firstLook { self.sendMemory() }  // before any queued request, so its plan gets it
            if !self.usesSeedModel || self.quietSessions || self.firstLook {
                let queued = self.pendingText
                self.pendingText.removeAll()
                queued.forEach { self.session?.sendText($0.text, replay: $0.replay,
                                                        liveProvider: $0.replay ? nil : self.textLiveProvider) }
            }
            if self.reconnectAttempt > 0 {  // back after a drop: say so
                self.reconnectAttempt = 0
                self.notify(.reconnected, state: .done)
            }
            // Recheck the model and speech settings reported by a replacement brain.
            if self.live, let refusal = self.doubaoLiveRefusal {
                self.endLive(notify: false)
                self.notify(refusal, state: .error)
            } else if self.live && !self.voiceKeptLocal && !self.voiceStaysLocal {
                self.startStream(s)
            } else if self.live {
                self.endLive(notify: false)
            }
            self.resumeLiveStart()
        }
        s.events.disconnected = { [weak self, weak s] why in
            // A session we closed on purpose (reconnect, demo) reports late; ignore it.
            guard let self, let s, self.session === s else { return }
            // Only a connection that was up, or a retry, recovers by itself:
            // a session refused before it opened (Drive without Input
            // Monitoring) would only fail again.
            let lost = self.status == .connected || self.reconnectAttempt > 0
            self.retireCurrentSession()
            self.arkFrameReady = false
            self.status = .unreachable(why)
            self.failPending(why)
            self.cancelCaptureInput()
            if s.inputMonitoringFailed {
                // Do not let automatic reconnect restart a session without its kill switch.
                self.reconnectWork?.cancel()
                self.reconnectAttempt = 0
                self.session = nil
                self.status = .off
                let control = ControlPermission.displayName()
                self.notify(CompanionNotice(
                    short: tr("输入监控中断，已停止操作", "Input monitoring lost. Task stopped."),
                    full: tr("已停止操作和收音。请在系统设置中检查 StarDive 的「输入监控」和「\(control)」权限，然后重新连接并发出指令。",
                             "Control and listening stopped. Check Input Monitoring and \(control) for StarDive in System Settings, then reconnect and send your request again.")
                ), state: .error, pane: .privacy)
            } else if lost {
                self.recover(after: why)
            }
        }
        s.events.frame = { [weak self, weak s] _ in
            guard let self, let s, self.session === s else { return }
            // A grant can precede working AX reads. Wait for an actual frame
            // from this session, even after the first frame or outside Ark.
            if s.config.captureEnabled, s.lastScreenFrameAt != nil {
                if self.showingAccessibilityHold {
                    self.answer = nil
                    self.answerIsProblem = false
                    self.problemPane = nil
                    if self.inputProblem?.id == "accessibility" { self.inputProblem = nil }
                }
                let model = self.overlay.model
                if model.state == .error, model.confirm == nil,
                   Self.isAccessibilityHoldOverlayLabel(model.labelText) {
                    model.set(state: self.live ? .listening : .idle)
                }
                if self.arkFrameReady, let issue = self.arkCaptureIssue, !self.screenCaptureRefused {
                    self.clearRecoveredCaptureIssue(issue)
                }
            }
            guard self.usesSeedModel, !self.arkFrameReady else { return }
            self.arkFrameReady = true
            if self.barDetail == "画面就绪后，请再次开启麦克风。" || self.barDetail == "画面尚未就绪，请稍后再按住说话。" {
                if self.answerIsProblem && self.answer == self.barDetail {
                    self.answer = nil
                    self.answerIsProblem = false
                }
                self.barDetail = ""
            }
            if let issue = self.arkCaptureIssue, !self.screenCaptureRefused {
                self.clearRecoveredCaptureIssue(issue)
            }
            guard self.disclosureAccepted else { return }
            self.resumeLiveStart()
            let requests = self.pendingText
            self.pendingText.removeAll()
            requests.forEach { s.sendText($0.text, replay: $0.replay,
                                          liveProvider: $0.replay ? nil : self.textLiveProvider) }
        }
        s.events.captureInterrupted = { [weak self, weak s] reason in
            guard let self, let s, self.session === s else { return }
            self.pauseForScreenAccess(reason)
        }
        s.events.sharingEnded = { [weak self, weak s] reason in
            guard let self, let s, self.session === s else { return }
            // Keep unsent text editable without replaying it into a new scope.
            if self.canRestoreDraft, let unsent = self.pendingText.first(where: { !$0.replay }) {
                self.draft = unsent.originalDraft ?? unsent.text
            }
            self.refreshTestScope()
            if reason == "screen_recording" || reason == "sharing_stopped" {
                self.pauseForScreenAccess(reason == "screen_recording" ? .permission : .stopped)
                return
            }
            self.retireCurrentSession()
            self.session = nil
            self.cancelCaptureInput()
            self.arkFrameReady = false
            self.status = .off
            self.barDetail = tr("显示器布局已变化或采集已中断。请在隐私设置中重新确认要共享的屏幕。",
                                "The display layout changed or capture stopped. Choose a screen to share in Privacy.")
            self.showProblem(self.barDetail, pane: .privacy)
        }
        s.events.stopTaskRequested = { [weak self, weak s] in
            guard let self, let s, self.session === s else { return }
            self.stop()
        }
        s.exemptShortcuts = workingExemptShortcuts
        s.islandWindowNumber = islandWindowNumber
        s.events.stoppedInput = { [weak self, weak s] in
            guard let self, let s, self.session === s else { return }
            self.handleEscapePause()
        }
        s.events.stardiveStopped = { [weak self, weak s] in
            guard let self, let s, self.session === s, case .closing = self.replay else { return }
            self.replay.stop(waitForReply: false)
        }
        let drainingLiveNow = s.hasDrainingLive
        if hasDrainingLiveSession != drainingLiveNow {
            hasDrainingLiveSession = drainingLiveNow
        }
        s.events.drainingLiveChanged = { [weak self, weak s] active in
            guard let self, let s, self.session === s else { return }
            if self.hasDrainingLiveSession != active {
                self.hasDrainingLiveSession = active
            }
        }
        s.events.drainingTaskChanged = { [weak self, weak s] active in
            guard let self, let s, self.session === s else { return }
            if self.drainingLiveTask != active {
                self.drainingLiveTask = active
            }
            if !active && !self.live && self.current == nil {
                if self.label == .working || self.label == .thinking { self.label = .idle }
                if self.turnProgress == .working || self.turnProgress == .thinking || self.turnProgress == .waiting {
                    self.progress(.idle)
                }
            }
        }
        s.events.liveState = { [weak self, weak s] l in
            guard let self, let s, self.session === s else { return }
            let wasReady = self.liveReady
            let matched = l.on && self.live && (!(self.usesDoubaoLive || self.usesStarDive) || l.provider == self.selectedLiveProvider)
            self.liveReady = matched
            if self.live && self.usesStarDive {
                self.audioWatchLock.withLock {
                    self.streamGeneration &+= 1
                    if matched {
                        self.audioTarget = s
                        if let start = self.qwenOpeningAudio, !start.isEmpty {
                            let seq = self.nextAudioSeqLocked()
                            s.sendAudio(start, seq: seq)
                        }
                    } else {
                        self.audioTarget = nil
                    }
                    self.qwenOpeningAudio = nil
                }
            }
            if matched {
                self.voiceRetry?.cancel()
                self.voiceRetry = nil
                self.connectedSince = self.audioClock()
            }
            if self.live && self.usesDoubaoLive {
                self.audioWatchLock.lock()
                self.streamGeneration &+= 1
                self.doubaoAudioSession = matched ? s : nil
                self.audioWatchLock.unlock()
            }
            if matched && self.usesStarDive {
                if self.localStarDive, self.replay == .requested {
                    self.replay.acknowledge(l.replay_id)
                    if self.replay == .unconfirmed {
                        self.testIssue = tr("本机服务未确认模型记录，原音与画面仍在本机录制。", "No model trace confirmed. Local audio and screen recording continues.")
                    }
                }
                self.liveDetail = tr("千问实时语音", "Qwen Live")
            } else if matched && self.usesSeedRealtime {
                self.liveDetail = self.hostedVoice
                    ? tr("本地聆听中，说话时自动连接锐识", "Listening locally. Speech connects to Raixis.")
                    : tr("豆包实时音视频传输中", "Streaming screen and audio to Doubao Voice")
            } else if l.on && LiveProviders.isDoubao(l.provider) {
                self.liveDetail = self.usesRaixis
                    ? tr("星图锐识正在按句听写", "Raixis: speak, then pause")
                    : tr("火山方舟正在按句听写", "Volcengine Ark: speak, then pause")
            } else {
                self.liveDetail = l.error ?? l.provider.map { "\($0.split(separator: ":").last ?? "")，\(Int((l.fps ?? 1).rounded())) fps" }
            }
            if !l.on,
               let reason = l.error?.trimmingCharacters(in: .whitespacesAndNewlines),
               !reason.isEmpty,
               self.usesRaixis,
               self.raixisStatus.isSignedIn,
               self.testRun == nil,
               Self.isAuthOrCreditError(code: l.error_code ?? "", category: l.error_category) {
                self.lastTaskCreditRefreshAt = self.creditRefreshClock()
                self.refreshRaixisAccount(showError: false)
            }
            if !l.on && self.live {
                let exhausted = self.voiceRetryCount >= Self.maxVoiceRetries
                if self.retryLiveStream(l, client: s, wasReady: wasReady) { return }
                let startup = (!wasReady || exhausted) && !self.usesDoubaoLive && !self.hostedStarDive && l.provider == self.selectedLiveProvider
                self.endLive(
                    notify: false,
                    startupError: startup ? l.error : nil,
                    startupErrorCode: startup ? l.error_code : nil,
                    startupErrorCategory: startup ? l.error_category : nil
                )
                // Account streams and Doubao clips report refusals under Voice.
                if self.usesDoubaoLive || self.hostedStarDive, let reason = l.error, !reason.isEmpty {
                    let short = self.usesRaixis ? tr("连续语音已关闭", "Hands-free voice is off") : "Doubao Live is off"
                    let full = Self.liveErrorText(reason: reason, code: l.error_code, category: l.error_category)
                    let pane = Self.settingsPane(for: CompanionNotice.paneClass(code: l.error_code ?? "voice_task", category: l.error_category ?? "voice")) ?? .voice
                    self.notify(CompanionNotice(short: short, full: full), state: .error, pane: pane)
                }
            } else if !l.on && !self.live, let reason = l.error?.trimmingCharacters(in: .whitespacesAndNewlines), !reason.isEmpty {
                // Unexpected disconnect while draining an audio-paused live task:
                // clear stuck working state and surface the error.
                if self.label == .working || self.label == .thinking { self.label = .idle }
                self.progress(.idle)
                let full = Self.liveErrorText(reason: reason, code: l.error_code, category: l.error_category)
                let pane = Self.settingsPane(for: CompanionNotice.paneClass(code: l.error_code ?? "live_error", category: l.error_category)) ?? .models
                if self.answer == nil { self.showProblem(full, pane: pane) }
            }
            self.flushPendingTaskTokenLimitApply()
        }
        var writtenTask: String?
        s.events.overlayMark = { [weak self, weak s] mark in
            guard let self, let s, self.session === s else { return }
            guard mark.kind == "answer", let text = mark.label else { return }
            if s.overlay?.drawing.store.items.contains(where: { $0.spec.shape == .answer && $0.spec.text == text }) == true {
                writtenTask = self.current?.id
                self.answer = nil
                self.answerIsProblem = false
            } else { self.showAnswer(text) }
        }
        s.events.directoryClarification = { [weak self, weak s] hint in
            guard let self, let s, self.session === s else { return }
            self.showAnswer(hint)
        }
        s.events.sayQuestion = { [weak self, weak s] text, options in
            guard let self, let s, self.session === s else { return }
            self.demoSaid = text
            if self.usesSeedModel { self.barDetail = text }
            self.showAnswer(text, question: true, options: options)
        }
        s.events.say = { [weak self, weak s] text in
            guard let self, let s, self.session === s else { return }
            self.demoSaid = text
            if self.usesSeedModel { self.barDetail = text }
            // Keep the full written answer when a short spoken summary follows.
            if let writtenTask, writtenTask == self.current?.id { return }
            if s.presentSpokenAnswer(text) {
                self.answer = nil
                self.answerIsProblem = false
            } else { self.showAnswer(text) }
        }
        s.events.uiSurface = { [weak self, weak s] surface in
            guard let self, let s, self.session === s else { return }
            self.surfaceStore.apply(surface)
        }
        s.events.uiSurfaceClose = { [weak self, weak s] close in
            guard let self, let s, self.session === s else { return }
            self.surfaceStore.close(close)
        }
        s.events.appQuit = { [weak self, weak s] _ in
            guard let self, let s, self.session === s else { return }
            guard !self.quietSessions, !self.firstLook, self.demo != .running else { return }
            self.answer = nil
            self.questionOptions = []
            self.answerIsProblem = false
            self.quitApp()
        }
        // Live text is cumulative. Keep it visible in the answer card even when
        // playback is disabled or the mic was paused while a task finishes,
        // without starting a second system voice.
        var partialReply: String?
        var pendingLiveVoiceTurn = false
        s.events.liveTranscript = { [weak self, weak s] line in
            guard let self, let s, self.session === s else { return }
            let listeningReady = self.live && self.liveReady
            if listeningReady { self.noteIdleVoiceActivity(force: true) }
            if line.role == "user", listeningReady, line.final == true, line.after_reply != true,
               !self.firstLook, self.demo != .running {
                self.reportActivationFunnel("first_command_sent", mode: self.mode.rawValue)
                if self.usesStarDive { pendingLiveVoiceTurn = true }
            }
            guard (self.usesSeedRealtime || self.usesStarDive), !self.answerIsProblem else { return }
            if line.role == "user" {
                guard listeningReady else { return }
                if (self.hostedVoice || self.usesStarDive), line.final == true, line.after_reply != true {
                    partialReply = nil
                    self.answer = nil
                    self.questionOptions = []
                    self.surfaceStore.dismissEphemeral()
                    if self.turnProgress == .question { self.progress(.thinking) }
                }
                return
            }
            guard line.role == "agent", listeningReady || self.hasActiveTask || s.hasDrainingLive else { return }
            let isQuestion = line.kind == "question"
            self.showAnswer(line.text, question: isQuestion, options: line.options ?? [])
            partialReply = line.final == true ? nil : self.answer
            if line.final == true, !isQuestion, self.usesStarDive, pendingLiveVoiceTurn,
               !self.firstLook, self.demo != .running {
                pendingLiveVoiceTurn = false
                self.recordCompletedUserInteraction()
            }
        }
        s.events.liveActivity = { [weak self, weak s] activity in
            guard let self, let s, self.session === s, self.live else { return }
            if self.liveReady { self.noteIdleVoiceActivity(force: true) }
            if activity.who == "user" {
                if !activity.active, activity.manual_input != true, !self.firstLook, self.demo != .running {
                    self.reportActivationFunnel("first_command_sent", mode: self.mode.rawValue)
                    if self.usesStarDive { pendingLiveVoiceTurn = true }
                }
                if activity.active || self.usesStarDive {
                    if self.liveConfirmation == .unconfirmed { self.liveConfirmation = nil }
                    if !self.questionOptions.isEmpty { self.questionOptions = [] }
                    if self.usesStarDive && !self.answerIsProblem {
                        partialReply = nil
                        self.answer = nil
                        if self.turnProgress == .question {
                            self.progress(activity.active ? .idle : .thinking)
                        }
                    }
                }
            }
            guard self.usesSeedModel && !self.usesStarDive else { return }
            if self.usesSeedRealtime && activity.who == "agent" {
                if activity.interrupted == true, let partialReply, self.answer == partialReply, !self.answerIsProblem {
                    self.answer = nil
                }
                partialReply = nil
                return
            }
            guard activity.who == "user" else { return }
            if activity.active { self.answer = nil; self.progress(.idle) }
            self.barDetail = activity.active ? "正在听你说…" : "正在理解语音和当前画面…"
        }
        s.events.label = { [weak self, weak s] l in
            guard let self, let s, self.session === s else { return }
            self.label = BuddyState(label: l.label)
            switch self.label {
            case .paused: self.progress(.idle)
            case .thinking: self.progress(.thinking)
            case .working: self.progress(.working)
            case .listening, .idle:
                if !self.drainingLiveTask && (self.turnProgress == .working || self.turnProgress == .thinking || self.turnProgress == .waiting) {
                    self.progress(.idle)
                }
            default: break
            }
            if self.label == .listening && ["正在听你说…", "正在理解语音和当前画面…"].contains(self.barDetail) {
                self.barDetail = ""
            }
        }
        // The companion shows the brain's resting Listening only while the
        // mic is open; the stall stop (`checkMicrophoneAudio`) closes it too.
        s.microphoneOpen = { [weak self] in self.map { $0.listening || $0.live } ?? false }
        s.events.task = { [weak self, weak s] t in
            guard let self, let s, self.session === s else { return }
            self.taskUpdated(t)
        }
        s.events.confirmationUnavailable = { [weak self, weak s] in
            guard let self, let s, self.session === s else { return }
            self.showAnswer(tr("当前无法通过语音确认，这一步没有执行。请在原应用中手动完成。",
                               "Voice confirmation is unavailable. This step was skipped. Please complete it in the app."))
        }
        var pending: HistoryDecision?
        s.events.confirmationShown = { [weak self, weak s] request in
            guard let self, let s, self.session === s else { return }
            let direct = self.live && self.status == .connected && self.current == nil
            self.liveConfirmation = direct ? .pending(request.confirm_id) : nil
            pending = HistoryDecision(request, session: self.brainSession, tasks: self.tasks)
        }
        s.events.confirmationAnswered = { [weak self, weak s] id, approved in
            guard let self, let s, self.session === s else { return }
            if self.liveConfirmation == .pending(id) {
                self.liveConfirmation = !approved && self.live && self.current == nil ? .unconfirmed : nil
            }
            guard pending?.id == id else { return }
            defer { pending = nil }
            if pending?.resolve(approved, session: self.brainSession, tasks: &self.tasks) == true {
                HistoryStore.shared.save(self.tasks, session: self.brainSession)
            }
        }
        s.events.commandBegan = { [weak self, weak s] _ in
            guard let self, let s, self.session === s else { return }
            self.progress(.working)
        }
        s.events.commandDone = { [weak self, weak s] c, out in
            guard let s, self?.session === s else { return }
            if c.line.hasPrefix("type ") { self?.insertFinished(ok: out.ok) }
            self?.commandDone(c, out)
        }
        s.events.error = { [weak self, weak s] e in
            guard let self, let s, self.session === s else { return }
            if CompanionNotice.isNonTerminal(e) {
                NSLog("StarDive: non-terminal error (%@)", e.code)
                return
            }
            if e.code == "accessibility", e.message == ScreenCapturer.needsAccessibility {
                self.showProblem(e.message, pane: .privacy)
                return
            }
            if e.code == "capture_start" && (e.message == ScreenCapturer.needsScreenRecording || e.message == ScreenCapturer.sharingStopped) {
                // The local captureInterrupted callback owns permission state.
                // A server error with the same text must not change it.
                return
            }
            if let notice = CompanionNotice.screenFailure(code: e.code, message: e.message) {
                // A service notice cannot replace a pending approval or local permission card.
                guard self.overlay.model.confirm == nil, !self.waitingForDecision, !self.answerIsProblem else { return }
                if self.usesSeedModel { self.barDetail = notice.short }
                self.showProblem(notice.full, pane: .privacy)
                self.screenFailureNotice = true
                return
            }
            self.onSessionError(e)
        }
        s.events.clock = { [weak self, weak s] c in
            guard let s, self?.session === s else { return }
            self?.clock(c)
        }
        s.events.log = { NSLog("StarDive: %@", $0) }
    }

    static func settingsPane(for paneClass: CompanionNotice.ErrorPaneClass) -> SettingsView.Pane? {
        switch paneClass {
        case .account: return .models
        case .privacy: return .privacy
        case .voice: return .voice
        case .general: return nil
        }
    }

    private var pendingTaskError: CompanionNotice.ErrorDecision?

    static func isAuthOrCreditError(code: String, category: String? = nil) -> Bool {
        if let cat = category?.trimmingCharacters(in: .whitespacesAndNewlines),
           cat == "auth" || cat == "credits" {
            return true
        }
        switch code.trimmingCharacters(in: .whitespacesAndNewlines) {
        case "insufficient_credits", "auth_expired", "unauthorized", "forbidden", "raixis_signin":
            return true
        default:
            return false
        }
    }

    private func presentTerminalError(_ decision: CompanionNotice.ErrorDecision) {
        let pane = Self.settingsPane(for: decision.paneClass)
        if usesSeedModel { barDetail = decision.notice.short }
        if overlay.model.confirm == nil {
            overlay.model.showError(decision.notice.short)
        }
        showProblem(decision.notice.full, pane: pane)
    }

    private func onSessionError(_ e: ErrorEvent) {
        if e.code == "insert" || e.code == "bad_event" { self.insertFinished(ok: false) }
        if let errTaskID = e.task_id, let activeRun = current?.run,
           TaskBook.run(session: brainSession, task: errTaskID) != activeRun {
            return
        }
        let decision = CompanionNotice.classify(e, taskActive: current != nil)
        if !decision.showNow && !decision.shouldBuffer {
            return
        }
        if usesRaixis && raixisStatus.isSignedIn && testRun == nil && Self.isAuthOrCreditError(code: e.code, category: e.category) {
            lastTaskCreditRefreshAt = creditRefreshClock()
            refreshAfterCreditEvent()
        }
        if usesSeedModel && e.code == "capture_start" {
            arkCaptureIssue = decision.notice.full
        }
        if decision.shouldBuffer {
            pendingTaskError = decision
            return
        }
        pendingTaskError = nil
        presentTerminalError(decision)
    }

    /// `replay`: History replay. The title may have been written by the model
    /// or Live model, so the brain starts it as a model task (origin "model")
    /// and it never becomes a remembered task or preference.
    func ask(_ text: String, replay: Bool = false) {
        cancelLiveStart()
        userInitiatedStop = false
        let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !t.isEmpty else { return }
        lastFailedRequest = nil
        // Name a missing permission now, instead of sending a request no frame can follow.
        if let problem = checkReadiness(for: .typed) {
            notify(CompanionNotice(short: problem.short, full: problem.full), state: .error)
            return  // the draft stays, so the request can be sent again once it is fixed
        }
        if !replay, textLiveProvider != nil, !consent.covers(recipients(includeLive: true)) {
            needsDisclosure = true
            showDisclosure()
            return
        }
        if usesSeedModel {
            barDetail = ""
            releaseCommandFocus()
        }
        if let session, status == .connected, disclosureAccepted, !usesSeedModel || arkFrameReady || quietSessions {
            session.sendText(t, replay: replay, liveProvider: replay ? nil : textLiveProvider)
            if !replay { draft = "" }
        } else {
            // Sent once the session is up (the brain may take a few seconds to start).
            if usesSeedModel && !quietSessions && !firstLook {
                guard pendingText.isEmpty else {
                    barDetail = "上一条指令仍在等待画面。要改口请先停止。"
                    return
                }
                let ticket = pendingTicket
                DispatchQueue.main.asyncAfter(deadline: .now() + 15) { [weak self] in self?.expirePending(ticket) }
            }
            // Connection may fail synchronously. Clear before connecting so
            // failPending can restore an unsent request without losing new edits.
            var request = PendingText(text: t, replay: replay)
            if !replay {
                if text == draft && text != t { request.originalDraft = text }
                draft = ""
                editedWhilePending = false
            }
            pendingText.append(request)
            if status != .connecting && (status != .connected || !disclosureAccepted) { connect() }
        }
    }

    // MARK: - First-run dry run

    var demoSaid = ""
    var demoTaskID: String?

    /// The scripted model is available in source builds and internal self-tests.
    func useDemoModel() {
        guard quietSessions || edition.allows(providerName: "Demo") else { return }
        provider = "Demo"
        model = BrainLaunch.provider(named: "Demo", edition: .openSource).defaultModel
    }

    /// Offline self-test / demo run using a non-OS recording poster.
    func runDemo() {
        if let missing = missingKey {
            demo = .failed(missing + " Or go back and pick the Demo model.")
            return
        }
        demo = .running
        demoInstant = false
        demoSaid = ""
        demoTaskID = nil
        pendingText = ["Find the most obvious button on screen and say what it does."]
        connect()
    }

    var demoInstant = false
    static let instantDemoText = "scroll down"

    func runInstantDemo() {
        demo = .running
        demoInstant = true
        demoSaid = ""
        demoTaskID = nil
        pendingText = [PendingText(text: Self.instantDemoText)]
        connect()
    }

    // MARK: - First look (agent page, before the disclosure)

    /// Offered when the app can start its own brain on this Mac and nothing is connected.
    var firstLookAvailable: Bool {
        !RaixisAccount.isRaixisOnly(edition: edition)
            && OnboardingFlow.firstLookAllowed(autoStartBrain: autoStartBrain, brainURL: brainURL, sessionOpen: session != nil)
    }

    /// Keychain accounts read for the brain we start: none during the first look.
    var brainAccounts: [String] { firstLook ? [] : keyAccountsForBrain }

    /// The model spec the brain we start gets: the Demo model during the first look.
    var brainProviderSpec: String {
        firstLook ? BrainLaunch.spec(provider: OnboardingFlow.firstLookProvider, model: "", edition: .openSource) : providerSpec
    }

    /// A session that captures nothing: plain gray frames, no input tap,
    /// recording poster only, no voice and no Keychain read.
    static func withoutCapture(_ base: SessionConfig, drawOnScreen: Bool) -> SessionConfig {
        var cfg = base
        cfg.captureEnabled = false
        cfg.blankFrames = true
        cfg.recordInputOnly = true
        cfg.inputTap = false
        cfg.confirmations = false  // recording-only demo never posts OS input and has no focused AX element
        cfg.previewTargets = drawOnScreen && base.previewTargets
        cfg.speakLive = false
        cfg.speech = nil  // silent: no spoken `say`, no Keychain read for a cloud voice
        cfg.speechKey = { nil }
        cfg.onDeviceSpeech = nil
        cfg.allowsAppQuit = false
        return cfg
    }

    func runFirstLook() {
        guard firstLookAvailable, !firstLook else { return }
        firstLook = true
        firstLookState = .running
        firstLookMS = nil
        firstLookTaskID = nil
        firstLookStarted = audioClock()
        pendingText = [PendingText(text: Self.instantDemoText)]
        connect()
    }

    func endFirstLook() {
        firstLook = false
        pendingText.removeAll()
        session?.close()
        session = nil
        status = .off
        if !disclosureAccepted && brainIsRunning() { stopOwnBrain() }
    }

    func demoProgress(_ t: TaskUpdated) {
        if firstLook {
            if firstLookTaskID == nil { firstLookTaskID = t.task_id }
            guard t.task_id == firstLookTaskID, t.state == "done" || t.state == "stopped" else { return }
            firstLookMS = firstLookStarted.map { Int(((audioClock() - $0) * 1000).rounded()) }
            firstLookState = t.state == "done" ? .done(planned: 0, said: "")
                : .failed(t.notes?.last ?? tr("首次体验在完成前已停止。", "The first look stopped before it finished."))
            endFirstLook()
            return
        }
        guard demo == .running else { return }
        if demoTaskID == nil { demoTaskID = t.task_id }
        guard t.task_id == demoTaskID, t.state == "done" || t.state == "stopped" else { return }
        let key = TaskBook.run(session: brainSession, task: t.task_id)
        let planned = tasks.first { $0.run == key }?.steps.count ?? 0
        demo = t.state == "done" ? .done(planned: planned, said: demoSaid)
            : .failed(t.notes?.last ?? tr("演示在完成前已停止。", "The demo stopped before it finished."))
        connect()
    }

    func stop() {
        userInitiatedStop = true
        lastFailedRequest = nil
        cancelCaptureInput(keepingLive: true)
        if live || session?.hasDrainingLive == true {
            session?.stopLiveTask()
            if !answerIsProblem { answer = nil }
        } else {
            session?.userStop()
        }
        cancelFirstLook(tr("任务在完成前已停止。", "Stopped before it finished."))
    }

    /// Ends a first look that did not finish (Stop, a mode change).
    func cancelFirstLook(_ why: String) {
        guard firstLook else { return }
        firstLookState = .failed(why)
        endFirstLook()
    }

    // MARK: - Microphone audio arrival

    private static let audioLog = Logger(subsystem: "com.starixs.StarDive", category: "Audio")

    /// Starts the watchdog for one capture run and wires the mic callbacks to
    /// that run's generation, so a late callback from an earlier run is ignored.
    private func beginAudioCapture(requiresLive: Bool) {
        let waitForDoubao = requiresLive && usesDoubaoLive
        let waitForQwen = requiresLive && usesStarDive
        let isSeedPTT = usesSeedModel && !requiresLive
        audioWarningShowing = false
        audioWatchLock.lock()
        audioGeneration &+= 1
        let gen = audioGeneration
        audioFailedGeneration = nil
        audioFailureError = nil
        audioSessionRef = session
        audioLiveActive = live
        doubaoAudioSession = nil
        audioTarget = isSeedPTT ? session : nil
        qwenOpeningAudio = waitForQwen ? Data() : nil
        audioWatch.start(now: audioClock())
        audioWatchLock.unlock()
        mic.onLevel = { [weak self] lv in
            let apply = {
                guard let self, self.audioWatchLock.withLock({ self.audioGeneration == gen }) else { return }
                self.overlay.model.setMicLevel(lv)
                let bars = min(5, max(0, Int(ceil((lv.isFinite ? min(1, max(0, lv)) : 0) * 7))))
                if self.micBars != bars { self.micBars = bars }
                if lv.isFinite && lv >= Self.idleVoiceActivityLevelThreshold {
                    self.noteIdleVoiceActivity()
                }
            }
            if Thread.isMainThread { apply() } else { DispatchQueue.main.async(execute: apply) }
        }
        mic.onChunk = { [weak self] c in
            guard let self else { return }
            self.audioWatchLock.lock()
            let current = self.audioGeneration
            let accepted = self.doubaoAudioSession
            let stream = self.streamGeneration
            self.audioWatchLock.unlock()
            guard current == gen else { return }
            if waitForDoubao {
                // Local PCM proves the mic is working even before Live is ready.
                // Never queue pre-ack audio for a later run or for push to talk.
                let capturedAt = BuddyModel.now
                self.noteAudio(gen, at: self.audioClock())
                guard let accepted else { return }
                DispatchQueue.main.async { [weak self, weak accepted] in
                    guard let self, let accepted else { return }
                    let seq: UInt32? = self.audioWatchLock.withLock {
                        guard self.audioLiveActive,
                              self.audioGeneration == gen,
                              self.streamGeneration == stream,
                              self.audioSessionRef === accepted,
                              self.doubaoAudioSession === accepted else { return nil }
                        return self.nextAudioSeqLocked()
                    }
                    guard let seq, self.live, self.session === accepted else { return }
                    accepted.sendLiveMicrophone(c, seq: seq, capturedAt: capturedAt)
                }
                return
            }
            if isSeedPTT || waitForQwen {
                // Finish a packet before endAudio even if the main thread is busy.
                self.audioWatchLock.withLock {
                    guard self.audioGeneration == gen else { return }
                    if let target = self.audioTarget {
                        let seq = self.nextAudioSeqLocked()
                        target.sendAudio(c, seq: seq)
                    } else if let count = self.qwenOpeningAudio?.count {
                        if count + c.count <= SpeechFallback.maxBytes {
                            self.qwenOpeningAudio?.append(c)
                        } else {
                            self.qwenOpeningAudio = nil
                            DispatchQueue.main.async { [weak self] in
                                guard let self, self.audioWatchLock.withLock({ self.audioGeneration == gen }), self.live else { return }
                                self.endLive(notify: true)
                                self.overlay.model.showError(tr("语音连接超时，请重试", "Voice connection timed out. Try again."))
                            }
                        }
                    }
                }
            } else {
                self.audioWatchLock.withLock {
                    guard self.audioGeneration == gen else { return }
                    if requiresLive && !self.audioLiveActive { return }
                    guard let target = self.audioTarget ?? self.audioSessionRef else { return }
                    let seq = self.nextAudioSeqLocked()
                    target.sendAudio(c, seq: seq)
                }
            }
            self.noteAudio(gen, at: self.audioClock())
        }
        mic.onFailure = { [weak self] error in
            guard let self else { return }
            let recorded: Bool = self.audioWatchLock.withLock {
                guard self.audioGeneration == gen else { return false }
                self.audioFailedGeneration = gen
                self.audioFailureError = error
                return true
            }
            guard recorded else { return }
            DispatchQueue.main.async {
                let current = self.audioWatchLock.withLock { self.audioGeneration }
                guard current == gen else { return }
                Self.audioLog.error("microphone stream failed: \(String(describing: error), privacy: .public)")
                let message = self.microphoneFailureMessage(error)
                self.problemPane = Self.microphoneFailurePane(error)
                if self.live {
                    self.endLive(notify: true)
                    self.overlay.model.showError(message)
                } else if self.listening {
                    self.discardListening()
                    self.overlay.model.showError(message)
                }
            }
        }
        stopAudioWatch?()
        stopAudioWatch = startAudioWatch { [weak self] in self?.checkMicrophoneAudio() }
    }

    private func endAudioCapture() {
        micBars = nil
        liveReady = false
        stopAudioWatch?()
        stopAudioWatch = nil
        audioWarningShowing = false
        mic.onFailure = nil
        audioWatchLock.lock()
        audioGeneration &+= 1
        audioFailedGeneration = nil
        audioFailureError = nil
        doubaoAudioSession = nil
        audioTarget = nil
        qwenOpeningAudio = nil
        audioWatch.stop()
        audioWatchLock.unlock()
    }

    private func noteAudio(_ gen: Int, at t: TimeInterval) {
        audioWatchLock.lock()
        let recovered = gen == audioGeneration ? audioWatch.pcm(now: t) : false
        audioWatchLock.unlock()
        guard recovered else { return }
        if Thread.isMainThread {
            clearAudioWarning()
        } else {
            DispatchQueue.main.async { [weak self] in self?.clearAudioWarning() }
        }
    }

    /// The pill may show the warning, or Idle once the overlay's 4 s error
    /// reset ran, or Listening: in any of these the mic is the news.
    /// Never over a pending confirmation (leaving Waiting answers it no) or
    /// the agent's own Thinking or Working.
    private var pillShowsMicState: Bool {
        let m = overlay.model
        return m.state == .idle || m.state == .listening || (m.state == .error && m.labelText == Self.noAudioWarning)
    }

    private func clearAudioWarning() {
        guard audioWarningShowing else { return }
        audioWarningShowing = false
        if listening || live, pillShowsMicState {
            overlay.model.set(state: .listening)
        }
    }

    /// No PCM for this long (the warning came at `MicrophoneAudioWatch`'s
    /// 2 s, then 10 s more): the capture is stopped, with a clear message.
    static let micStopAfter: TimeInterval = MicrophoneAudioWatch.defaultTimeout + 10
    static let liveMicStopped = tr("麦克风已停止：连续语音已关闭", "Microphone stopped: Live is off")
    static let talkMicStopped = tr("麦克风已停止：未检测到声音", "Microphone stopped: no sound")

    /// Called while capture is active: warns once no PCM arrived for the
    /// watchdog's timeout, keeps the warning on the pill while the stall goes
    /// on (the overlay clears errors after 4 s), and after `micStopAfter`
    /// without PCM stops: Live ends, push to talk stops listening. Quiet
    /// audio still delivers PCM, so it stays healthy.
    func checkMicrophoneAudio() {
        guard listening || live else { return }
        let now = audioClock()
        audioWatchLock.lock()
        let stalled = audioWatch.check(now: now)
        let stalledFor = audioWatch.stalledFor(now: now)
        audioWatchLock.unlock()
        if let stalledFor, stalledFor >= Self.micStopAfter {
            Self.audioLog.error("microphone audio stalled for \(stalledFor, format: .fixed(precision: 1))s; stopping capture (live=\(self.live))")
            if live {
                endLive(notify: true)
                overlay.model.showError(Self.liveMicStopped)
            } else {
                stopListening()
                overlay.model.showError(Self.talkMicStopped)
            }
            return
        }
        // The first warning too waits for a free pill: over Waiting it would
        // answer the pending confirmation no. Once the pill is free, the next
        // check shows it (audioWarningShowing is set either way).
        if stalled {
            Self.audioLog.warning("no microphone audio received within watchdog timeout (live=\(self.live))")
            audioWarningShowing = true
        }
        if audioWarningShowing, stalledFor != nil, pillShowsMicState, overlay.model.labelText != Self.noAudioWarning {
            overlay.model.showError(Self.noAudioWarning)
        }
    }

    // MARK: - Live

    var seedRealtimeNote: String {
        let extra = usesJev ? tr("TypeSafe Jev 会按需接收插话转写、目标描述、控件或所选画面，用于判断插话、定位和核对结果。", "TypeSafe Jev may receive interruption transcripts, target descriptions, controls or the shared view to identify requests, locate targets and verify results. ") : ""
        let relay = usesHostedJev ? tr("锐识网关转发以下判断请求。", "Raixis relays Jev requests. ") : ""
        if hostedVoice {
            return relay + extra + tr("本机检测到说话后，锐识会向豆包转发声音和所选画面，包括开口前最多半秒的声音。通话按时长计费，语音回复结束后静默约 5 秒自动断开语音连接，进行中的任务继续执行。点击小岛右侧暂停按钮即可暂停聆听并关麦；不说话时建议暂停，避免持续消耗积分与 Token（连按两次 Esc 也可关麦，点麦克风随时恢复）。停止任务仍会保持聆听。",
                                      "Speech detected locally starts a timed call via Raixis to Doubao with your shared view and up to half a second of preceding audio. Voice calls end after about 5 quiet seconds following a reply. Running tasks continue. Click Pause on the island to pause listening and mute; pause when silent to avoid ongoing credit and token usage (or press Esc twice, and click the mic to resume). Stopping a task keeps listening on.")
        }
        return relay + extra + tr("唤起小岛后，即使不说话，也会持续向豆包语音发送所选画面和麦克风声音。点暂停按钮或连按两次 Esc 结束传输。停止任务后仍会保持聆听。",
           "Summoning the island streams your selected screen and microphone audio to Doubao Voice even while silent. Click Pause or press Esc twice to end streaming. Stopping a task keeps the microphone on.")
    }

    var liveAudioNote: String {
        if hostedStarDive {
            return tr("唤起小岛后，锐识会向阿里云千问实时转发麦克风声音和共享画面。点「暂停聆听」或连按两次 Esc 关麦。停止任务后仍会保持聆听。",
                      "Summoning the island streams microphone audio and the shared view through Raixis to Alibaba Cloud Qwen. Choose Pause listening or press Esc twice to mute. Stopping a task keeps listening on.")
        }
        if usesSeedRealtime { return seedRealtimeNote }
        return usesDoubaoLive
            ? (usesRaixis
               ? tr("连续语音会在停顿后向星图锐识发送录音片段。", "Hands-free voice sends a voice clip to Raixis after you pause.")
               : tr("豆包连续语音会在停顿后向火山方舟发送录音片段。", "Doubao Live would send a voice clip to Volcengine Ark after you pause."))
            : tr("连续语音会向模型实时传输音频。", "Live would stream your voice to its model.")
    }

    /// Check the connected brain too. It may use a different Ark endpoint
    /// or keep speech local even when both app settings are off.
    var doubaoLiveRefusal: CompanionNotice? {
        if let issue = seedPlannerIssue { return issue }
        if usesStarDive && !hostedStarDive { return nil }
        if usesArk && doubaoLive && seedRealtime,
           !LiveProviders.isDoubao(providerSpec) || (status == .connected && reportedPlanner != providerSpec) {
            return CompanionNotice(short: tr("豆包实时音视频已关闭", "Doubao Live is off"),
                full: tr("豆包实时音视频需要服务确认使用所选方舟桌面模型。",
                         "Doubao Voice requires the service to confirm the selected Ark planner."))
        }
        guard usesDoubaoLive || hostedStarDive else { return nil }
        if status == .connected, let reportedPlanner, reportedPlanner != providerSpec {
            if usesRaixis {
                return CompanionNotice(short: tr("连续语音已关闭", "Hands-free voice is off"),
                                       full: tr("本机服务当前使用了其他模型，请重启服务或重新登录后再开启连续语音。",
                                                "The local service is using a different model. Restart the service or sign in to Raixis again to use hands-free voice."))
            }
            return CompanionNotice(short: tr("豆包连续语音已关闭", "Doubao Live is off"),
                                   full: tr("服务当前使用了其他模型。豆包连续语音要求规划和语音使用同一方舟模型或推理接入点。请检查 config.toml 或 FREEFALL_PROVIDER。",
                                            "The connected service uses another model. Doubao Live needs the same Ark model or endpoint for both planning and voice. Check config.toml or FREEFALL_PROVIDER."))
        }
        if status == .connected, usesSeedRealtime, brainIsRunning(), missingSeedVoiceKey {
            return CompanionNotice(short: tr("缺少 Seed-Realtime 密钥", "Missing Seed-Realtime key"),
                full: tr("请在「模型与服务 → API 密钥 → 密钥归属」选择「豆包语音（Seed-Realtime）」并保存语音密钥。方舟密钥用于桌面规划。",
                         "In Models → API keys → Key for, choose Doubao Voice (Seed-Realtime) and save the voice key. The Ark key is for desktop planning."))
        }
        guard voiceKeptLocal || voiceStaysLocal else { return nil }
        let short: String
        let action: String
        if SeedLanguage.chinese {
            if voiceKeptLocal {
                let modelName = LocalSpeechModel.named(speechModel)?.name ?? "本机转写"
                short = "\(modelName) 已启用，连续语音关闭"
                var changes: [String] = []
                if !speechModel.isEmpty { changes.append("把转写模型改为云端") }
                if voiceLocal { changes.append("关闭本机 Whisper 服务") }
                action = "若要使用连续语音，请在语音设置中\(changes.joined(separator: "，并"))。"
            } else {
                short = "服务仅允许本机转写，连续语音关闭"
                action = "若要使用连续语音，请通过 --stt 或 config.toml 启用云端转写。"
            }
            return CompanionNotice(short: short, full: action + liveAudioNote)
        }
        if voiceKeptLocal {
            let name = LocalSpeechModel.named(speechModel)?.name
            short = name.map { "\($0) keeps Live off" } ?? "Voice stays on this Mac. Live is off"
            var changes: [String] = []
            if !speechModel.isEmpty { changes.append("choose Cloud for Speech recognition") }
            if voiceLocal { changes.append("turn off Voice stays on this Mac") }
            action = "To use Live, \(changes.joined(separator: " and ")) in Settings > Voice."
        } else {
            short = "The brain keeps voice local. Live is off"
            action = "To use Live, select cloud speech with --stt or set stt in the brain's config.toml."
        }
        return CompanionNotice(short: short, full: "\(action) \(liveAudioNote)")
    }

    // The desktop provider can also select a different voice engine. Neither
    // an open mic nor a pending request to start it can follow that switch.
    private func endLiveForProviderChange() {
        reviewingReplay = false
        cancelLiveStart()
        wantsLive = false
        endLive(notify: true)
    }

    private func endDoubaoLive(next: String? = nil) {
        cancelLiveStart()
        // Never switch an open mic into or out of the clip route on a settings change.
        let nextIsRaixisLive = next?.lowercased().hasPrefix("raixis:") == true && LiveProviders.isDoubao(next)
        guard usesDoubaoLive || hostedStarDive || ((doubaoLive || nextIsRaixisLive) && LiveProviders.isDoubao(next)) else { return }
        wantsLive = false
        if live || session?.hasDrainingLive == true { endLive(notify: true) }
    }

    // Only an explicit island invocation can arm this. A new connection,
    // disclosure or user action must never inherit permission to start audio.
    @Published private var liveStartDeadline: TimeInterval? {
        didSet { flushPendingTaskTokenLimitApply() }
    }
    var awaitingLiveStart: Bool { liveStartDeadline != nil }
    private var liveStartTimeout: DispatchWorkItem?

    func cancelLiveStart() {
        guard awaitingLiveStart else { return }
        liveStartTimeout?.cancel()
        liveStartTimeout = nil
        liveStartDeadline = nil
    }

    /// Set by `IslandSession`: when an automatic-voice wake cannot open a
    /// microphone because none is attached, open the typing box instead.
    var fallbackToTypingForMissingMicrophone: (() -> Void)?

    func hasAvailableMicrophone() -> Bool {
        mic.deviceID = chosenMicrophone
        return mic.hasInputDevice
    }

    func microphoneFailureMessage(_ error: Error) -> String {
        guard let startError = error as? MicStreamer.StartError else {
            return "Microphone unavailable"
        }
        switch startError {
        case .requested:
            return tr("请先允许麦克风权限后再试。", startError.message)
        case .permission:
            return tr("请在系统设置中检查麦克风权限。", startError.message)
        case .noInputDevice:
            return tr("未检测到麦克风，可直接打字。", "No microphone found. Type instead.")
        case .unavailable:
            return tr("麦克风暂不可用，可直接打字。", "Microphone unavailable. Type instead.")
        }
    }

    var canResumeFromInvoke: Bool {
        onboarded && !firstLook && automaticIslandVoice && !canStop && !waitingForDecision
            && !needsRaixisSignIn && !needsScreenPermissionHelp && arkCaptureIssue != ScreenCapturer.sharingStopped
    }

    var canInvokeLive: Bool {
        canResumeFromInvoke && !listeningPaused
    }

    /// Explicit user invoke (such as the global summon shortcut) lifts a prior
    /// pause so the island immediately resumes listening.
    func clearListeningPause() {
        listeningPaused = false
        pausedByIdleSilence = false
    }

    /// Returns false when automatic voice wake could not start because no
    /// microphone is available and the caller asked to fall back to typing.
    @discardableResult
    func invokeLive(fallbackWhenNoMicrophone: Bool = false) -> Bool {
        guard canInvokeLive else { return true }
        if fallbackWhenNoMicrophone, !hasAvailableMicrophone() {
            return false
        }
        if let refusal = doubaoLiveRefusal { notify(refusal, state: .error, pane: .voice); return true }
        guard consent.covers(recipients(includeLive: true)) else {
            needsDisclosure = true
            showDisclosure()
            return true
        }
        if status == .connected, session != nil, !usesSeedModel || arkFrameReady, arkCaptureIssue == nil {
            return setLive(true, silentWhenNoMicrophone: fallbackWhenNoMicrophone) != .noInputDevice
        }
        // The local service may be holding the Keychain lock. Leave the
        // doctor snapshot to setLive's final check after connection.
        if let problem = checkReadiness(for: .spoken, record: false) {
            notify(CompanionNotice(short: problem.short, full: problem.full), state: .error)
            return true
        }
        if status != .connected && status != .connecting { connect() }
        guard status == .connected || status == .connecting, arkCaptureIssue == nil else { return true }
        let delay: TimeInterval = 8
        liveStartDeadline = audioClock() + delay
        let timeout = DispatchWorkItem { [weak self] in self?.expireLiveStart() }
        liveStartTimeout = timeout
        DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: timeout)
        return true
    }

    private func expireLiveStart() {
        guard awaitingLiveStart else { return }
        cancelLiveStart()
        showProblem(tr("等待连接或画面超时，请重新唤起。", "Connection or screen timed out. Invoke again."))
    }

    private func resumeLiveStart() {
        guard let deadline = liveStartDeadline else { return }
        guard audioClock() < deadline else { expireLiveStart(); return }
        guard status == .connected, !usesSeedModel || arkFrameReady else { return }
        cancelLiveStart()
        guard canInvokeLive, arkCaptureIssue == nil,
              consent.covers(recipients(includeLive: true)) else { return }
        if setLive(true, silentWhenNoMicrophone: true) == .noInputDevice {
            fallbackToTypingForMissingMicrophone?()
        }
    }

    private enum LiveStartResult { case unchanged, started, failed, noInputDevice }

    /// Live on: the mic streams continuously to the brain, which watches
    /// the screen and acts through the same safety gate and modes.
    func setLive(_ on: Bool) {
        _ = setLive(on, silentWhenNoMicrophone: false)
    }

    @discardableResult
    private func setLive(_ on: Bool, silentWhenNoMicrophone: Bool) -> LiveStartResult {
        testRun?.wantsFirstStream = false
        cancelLiveStart()
        reviewingReplay = false
        if on == live { return .unchanged }
        if !on { wantsLive = false; endLive(notify: true); return .unchanged }
        // Both streams and clips send audio off this Mac. Refuse before consent.
        if let refusal = doubaoLiveRefusal {
            wantsLive = false
            notify(refusal, state: .error, pane: .voice)
            return .failed
        }
        if voiceKeptLocal || voiceStaysLocal {
            wantsLive = false
            notify(.liveRefused(model: LocalSpeechModel.named(speechModel), whisperServer: voiceLocal), state: .error, pane: .voice)
            return .failed
        }
        // The Live model's company must be in what the user accepted; if it
        // is new, ask first (accepting turns Live on). No audio or frame before.
        guard consent.covers(recipients(includeLive: true)) else {
            wantsLive = true
            needsDisclosure = true
            showDisclosure()
            return .failed
        }
        if (usesStarDive || usesDoubaoLive || automaticIslandVoice) && onboarded, let problem = checkReadiness(for: .spoken) {
            notify(CompanionNotice(short: problem.short, full: problem.full), state: .error)
            return .failed
        }
        if usesSeedModel && !usesStarDive && onboarded && !quietSessions && (status != .connected || !arkFrameReady) {
            if status != .connecting && status != .connected { connect() }
            barDetail = "画面就绪后，请再次开启麦克风。"
            showProblem(barDetail)
            return .failed
        }
        if listening { stopListening() }
        mic.deviceID = chosenMicrophone
        beginAudioCapture(requiresLive: true)
        do { try mic.start() } catch {
            endAudioCapture()
            if silentWhenNoMicrophone, (error as? MicStreamer.StartError) == .noInputDevice {
                return .noInputDevice
            }
            problemPane = Self.microphoneFailurePane(error)
            overlay.model.showError(microphoneFailureMessage(error))
            return .failed
        }
        listeningPaused = false
        live = true
        liveDetail = tr("正在启动…", "Starting")
        replay = .idle
        if let session, status == .connected {
            startStream(session)
        } else if status != .connecting {
            connect()
        } else if testRun != nil && localStarDive {
            replay = .connecting
        }
        if !live { return .failed }
        if !hasActiveTask {
            overlay.model.set(state: .listening)
        }
        return .started
    }

    /// Classify whether a live stream disconnect is a transient transport/gateway
    /// fault safe for exponential-backoff retry. Auth, billing, quota, key, and
    /// permission refusals must never auto-retry.
    static func isTransientLiveError(_ reason: String) -> Bool {
        let trimmed = reason.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return false }
        let transientExact: Set<String> = [
            "锐识实时服务暂不可用，请稍后重试。",
            "锐识实时连接失败，请检查网络和登录状态。",
            "锐识实时语音连接超时，请稍后重试。",
            "千问实时语音连接超时，请稍后重试。",
            "千问实时服务暂不可用，请稍后重试。",
            "千问实时连接已断开，请重试。",
            "千问实时响应超时，请稍后重试。",
        ]
        if transientExact.contains(trimmed) {
            return true
        }
        let lower = trimmed.lowercased()
        let nonRetryable = [
            "登录", "积分", "未开通", "已开通", "连接过多", "拒绝了请求", "缺少锐识语音会话",
            "请求无效", "参数无效", "欠费", "额度不足", "密钥无效", "无权访问", "安全审核",
            "模型不可用", "模型不存在", "请求过于频繁", "并发超限",
            "api_key", "api key", "invalidapikey", "invalid_api_key", "unauthorized", "forbidden",
            "not signed in", "insufficient", "arrearage", "throttling", "rate_limit", "ratelimit",
            "data_inspection", "datainspection", "content_filter", "modelnotfound", "invalid_model", "invalidparameter",
            "4400", "4401", "4402", "4403", "4422", "4429", "4510",
        ]
        if nonRetryable.contains(where: { lower.contains($0) }) { return false }
        if let code = CompanionNotice.extractHTTPStatus(from: trimmed) {
            return ["500", "502", "503", "504"].contains(code)
        }
        if ["4500", "4502", "4503", "4504"].contains(where: { lower.contains($0) }) {
            return true
        }
        let transient = [
            "live session closed", "timed out", "timeout", "could not connect",
            "connection closed", "connection reset", "temporarily unavailable",
        ]
        return transient.contains(where: { lower.contains($0) })
    }

    /// Recover only transient transport failures of an already authorized
    /// realtime stream (Qwen Live or Seed-Realtime). A retry reuses the desktop
    /// session and never replays audio captured while disconnected.
    private func retryLiveStream(_ state: LiveState, client: ClientSession, wasReady: Bool) -> Bool {
        if let cat = state.error_category,
           ["auth", "credits", "config", "safety", "permission", "voice"].contains(cat) {
            return false
        }
        if let code = state.error_code,
           ["rate_limited", "another_stardive", "auth_expired", "insufficient_credits",
            "missing_key", "invalid_model", "forbidden", "unauthorized", "content_filter"].contains(code) {
            return false
        }
        guard usesSeedRealtime || usesStarDive, state.provider == selectedLiveProvider,
              let reason = state.error, wasReady || voiceRetryCount > 0,
              Self.isTransientLiveError(reason) else { return false }
        if let connectedSince, audioClock() - connectedSince >= 30 { voiceRetryCount = 0 }
        connectedSince = nil
        guard voiceRetryCount < Self.maxVoiceRetries else { return false }
        voiceRetry?.cancel()
        voiceRetryCount += 1
        let delay = Double(1 << (voiceRetryCount - 1))
        liveDetail = tr("语音连接中断，正在重连", "Reconnecting voice")
        overlay.model.set(state: .idle)
        let ticket = audioWatchLock.withLock { streamGeneration }
        let work = DispatchWorkItem { [weak self, weak client] in
            guard let self, let client, self.session === client, self.live,
                  !self.liveReady, self.audioWatchLock.withLock({ self.streamGeneration == ticket }) else { return }
            self.voiceRetry = nil
            guard self.status == .connected, self.usesSeedRealtime || self.usesStarDive,
                  self.disclosureAccepted, self.doubaoLiveRefusal == nil,
                  !self.needsRaixisSignIn, self.readPermissions().microphone == .allowed else {
                self.endLive(notify: false)
                return
            }
            self.mic.discardPendingAudio()
            self.startStream(client)
        }
        voiceRetry = work
        scheduleReconnect(delay, work)
        return true
    }

    func endLive(notify: Bool, startupError: String? = nil, startupErrorCode: String? = nil,
                 startupErrorCategory: String? = nil, keepTask: Bool = false, discardAudioFirst: Bool = false) {
        let draining = !keepTask && session?.hasDrainingLive == true
        guard live || draining else { return }
        if !live && draining {
            replay.stop(waitForReply: notify)
            if notify { session?.stopLive(keepTask: false) }
            if label == .working || label == .thinking { label = .paused }
            progress(.idle)
            flushPendingTaskTokenLimitApply()
            return
        }
        let preserveTask = keepTask && hasActiveTask
        taskTokenLimitFlushSuppressionDepth += 1
        defer {
            taskTokenLimitFlushSuppressionDepth -= 1
            if taskTokenLimitFlushSuppressionDepth == 0 {
                flushPendingTaskTokenLimitApply()
            }
        }
        voiceRetry?.cancel()
        voiceRetry = nil
        voiceRetryCount = 0
        connectedSince = nil
        replay.stop(waitForReply: notify)
        live = false
        liveDetail = nil
        liveConfirmation = nil
        mic.stop()
        endAudioCapture()
        if notify {
            if discardAudioFirst { session?.discardLiveAudio() }
            session?.stopLive(keepTask: keepTask)
        }
        overlay.model.setMicLevel(0)
        // ClientSession already showed the short error. Keep it while closing the
        // mic and offer the full reason without replacing a previous answer.
        if let reason = startupError?.trimmingCharacters(in: .whitespacesAndNewlines), !reason.isEmpty {
            let full = Self.liveErrorText(reason: reason, code: startupErrorCode, category: startupErrorCategory)
            let pane = Self.settingsPane(for: CompanionNotice.paneClass(code: startupErrorCode ?? "live_error", category: startupErrorCategory)) ?? .models
            if answer == nil { showProblem(full, pane: pane) }
        } else if !preserveTask {
            overlay.model.set(state: .idle)
        }
    }

    /// Pass non-empty brain live errors through verbatim without prose-substring rewriting
    /// (1:1 with Windows `format_brain_error`); fall back only by structured code/category.
    static func liveErrorText(reason: String, code: String? = nil, category: String? = nil) -> String {
        CompanionNotice.error(code: code ?? "live_error", message: reason, category: category).full
    }

    /// Push to talk: hold ⌃Space (open-source non-Qwen-Live modes only).
    func startListening() {
        cancelLiveStart()
        session?.stopSpeaking()  // the talk shortcut silences StarDive at once
        guard usesPushToTalkShortcut, !listening, !live else { return }
        if let issue = seedPlannerIssue { notify(issue, state: .error); return }
        guard disclosureAccepted else { needsDisclosure = true; showDisclosure(); return }
        // A denied microphone records silence: say so instead of showing Listening.
        if let problem = checkReadiness(for: .spoken) {
            notify(CompanionNotice(short: problem.short, full: problem.full), state: .error)
            return
        }
        if usesSeedModel && !quietSessions && (status != .connected || session == nil || !arkFrameReady) {
            if status != .connecting && status != .connected { connect() }
            barDetail = "画面尚未就绪，请稍后再按住说话。"
            return
        }
        if session == nil || status != .connected { connect() }
        session?.resumeInput()
        mic.deviceID = chosenMicrophone
        session?.beginTalk()
        beginAudioCapture(requiresLive: false)
        do {
            try mic.start()
            listening = true
            overlay.model.set(state: .listening)
        } catch {
            endAudioCapture()
            problemPane = Self.microphoneFailurePane(error)
            overlay.model.showError(microphoneFailureMessage(error))
        }
    }

    func discardListening() {
        guard listening, !live else { return }
        mic.stop()
        endAudioCapture()
        overlay.model.setMicLevel(0)
        listening = false
        session?.discardAudio()
    }

    func stopListening() {
        guard listening, !live else { return }
        mic.stop()
        // Query MicStreamer's authoritative terminal failure after mic.stop()
        // joins the lifecycle lock, eliminating any race with in-flight failure
        // teardown or delayed onFailure delivery.
        let failure: Error? = mic.lastFailure ?? audioWatchLock.withLock {
            guard audioFailedGeneration == audioGeneration else { return nil }
            return audioFailureError ?? MicStreamer.StartError.unavailable
        }
        endAudioCapture()
        overlay.model.setMicLevel(0)
        listening = false
        if let failure {
            Self.audioLog.error("push-to-talk released after microphone failure; discarding audio: \(String(describing: failure), privacy: .public)")
            session?.discardAudio()
            problemPane = Self.microphoneFailurePane(failure)
            overlay.model.showError(microphoneFailureMessage(failure))
            return
        }
        guard session?.endAudio() == true else {
            let message = tr("语音传输不完整，请重新按住说话。", "Incomplete audio. Hold to speak again.")
            overlay.model.showError(message)
            showProblem(message)
            return
        }
        overlay.model.set(state: .thinking)
    }

    // MARK: - Companion: microphone, answer, memory

    var resolvedMicrophone: AudioInputDevice? {
        let inputs = microphones.inputDevices()
        if let uid = companion.microphoneUID, let device = MicrophoneChoice.resolve(uid: uid, in: inputs) {
            return device
        }
        guard let id = microphones.defaultInputDeviceID() else { return nil }
        return inputs.first { $0.id == id }
    }

    @MainActor func selectMicrophoneProfile() {
        let device = resolvedMicrophone
        let uid = device?.uid ?? "default"
        let name = device?.name ?? ""
        micCalibration.select(micUid: uid, deviceName: name)
        speakerProfile.select(micUid: uid, deviceName: name)
    }

    /// The saved microphone when it is connected; nil = system default.
    var chosenMicrophone: UInt32? {
        guard companion.microphoneUID != nil else { return nil }
        return MicrophoneChoice.resolve(uid: companion.microphoneUID, in: microphones.inputDevices())?.id
    }

    private static func microphoneFailurePane(_ error: Error) -> SettingsView.Pane {
        switch error as? MicStreamer.StartError {
        case .requested, .permission: return .privacy
        default: return .voice
        }
    }

    func showAnswer(_ text: String, question: Bool = false, options: [String] = []) {
        // Older local brains sent authorization as a pair of clickable choices.
        let legacyConfirmation = question && options == ["允许本次", "取消"]
        var t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        let legacyHint = "可直接说「允许」或点击下方按钮确认。"
        if legacyConfirmation && t.hasSuffix(legacyHint) {
            t = t.dropLast(legacyHint.count).trimmingCharacters(in: .whitespacesAndNewlines)
        }
        guard !t.isEmpty, demo != .running, !firstLook else { return }
        let cleanedOptions: [String] = question && !legacyConfirmation
            ? Array(options.map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }.filter { !$0.isEmpty }.prefix(4))
            : []
        let wasAnswerQuestion = answerOwnedQuestion || !questionOptions.isEmpty
        inputProblem = nil
        problemPane = nil
        answer = t
        answerNote = nil
        answerIsProblem = false
        questionOptions = cleanedOptions
        if question {
            progress(.question)
            answerOwnedQuestion = true
        } else if wasAnswerQuestion && turnProgress == .question {
            answerOwnedQuestion = false
            progress(.idle)
        }
    }

    /// Clickable disambiguation option selected in the answer card (voice-first fallback).
    /// Clears immediately so duplicate clicks cannot send the choice twice.
    func chooseQuestionOption(_ option: String) {
        let chosen = option.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !chosen.isEmpty, questionOptions.contains(chosen) else { return }
        questionOptions = []
        answer = nil
        answerNote = nil
        answerIsProblem = false
        progress(.thinking)
        if live, usesStarDive, let session, status == .connected, disclosureAccepted {
            _ = session.sendText(chosen, replay: false, liveProvider: nil)
        } else {
            ask(chosen)
        }
    }

    // Dismissing a notification must not clear permission, sharing or approval state.
    func dismissProblemNotice() {
        guard answerIsProblem else { return }
        if barDetail == answer { barDetail = "" }
        answerIsProblem = false
        answer = nil
        problemPane = nil
    }

    /// What went wrong, in full, in the answer card ("What happened").
    func showProblem(_ text: String, pane: SettingsView.Pane? = nil) {
        let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !t.isEmpty else { return }
        problemPane = pane
        answer = t
        answerNote = nil
        answerIsProblem = true
        questionOptions = []
    }

    /// The companion says it in a few words (40 characters at most), the
    /// bubble next to it and the card say it in full.
    func notify(_ n: CompanionNotice, state: BuddyState, pane: SettingsView.Pane? = nil) {
        overlay.model.set(state: state, text: n.short)
        overlay.model.say(n.full)
        showProblem(n.full, pane: pane)
    }

    /// The connection dropped: say so, and try again by itself on the
    /// policy's schedule. After the last try it says it gave up, and the
    /// next request (or Settings) tries again.
    func recover(after why: String) {
        guard disclosureAccepted else {
            reconnectAttempt = 0
            return
        }
        reconnectAttempt += 1
        guard let delay = reconnectPolicy.delay(before: reconnectAttempt) else {
            reconnectAttempt = 0
            notify(.gaveUp(reason: why, tries: reconnectPolicy.tries), state: .error)
            return
        }
        notify(.reconnecting(reason: why, attempt: reconnectAttempt, of: reconnectPolicy.tries), state: .error)
        let work = DispatchWorkItem { [weak self] in
            guard let self, self.reconnectAttempt > 0 else { return }
            self.connect()
        }
        reconnectWork = work
        scheduleReconnect(delay, work)
    }

    /// Runs a retry after its delay; replaced in tests so it runs at once.
    lazy var scheduleReconnect: (Double, DispatchWorkItem) -> Void = { delay, work in
        DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: work)
    }

    @discardableResult
    func copyAnswer() -> Bool {
        guard let answer else { return false }
        let copied = AnswerActions.copy(answer, to: pasteboard)
        answerNote = copied ? tr("已复制", "Copied") : tr("复制失败", "Could not copy")
        return copied
    }

    /// Type the answer into the focused field of the app the user was in.
    /// The brain runs it as a `type` command through the safety gate, in the
    /// current mode (Dry run only shows it). The popover closes first so
    /// focus goes back to that app.
    func insertAnswer(after delay: TimeInterval = 0.35) {
        guard let answer else { return }
        guard let session, status == .connected else {
            answerNote = tr("未连接到桌面服务。", "Not connected to the brain.")
            return
        }
        NSApp.deactivate()
        DispatchQueue.main.asyncAfter(deadline: .now() + delay) { [weak self] in
            guard let self, self.session === session else { return }
            self.insertPending = session.insertAnswer(answer)
            self.answerNote = self.insertPending ? tr("正在插入…", "Inserting") : tr("没有可插入的内容", "Nothing to insert")
        }
    }

    /// An Insert waits for its `type` command or for the brain's error.
    var insertPending = false

    func insertFinished(ok: Bool) {
        guard insertPending else { return }
        insertPending = false
        answerNote = !ok ? tr("插入未执行", "Insert did not run") : tr("已插入", "Inserted")
    }

    /// Task ids of this session already in memory (ids restart per brain session).
    var rememberedTaskIDs = Set<String>()

    func remember(task: String) {
        memory.record(task: task)
        sendMemory()
    }

    /// Tracks an offline Clear Memory request so the brain purges stardive-memory.sqlite on next connect.
    var pendingMemoryClear = false

    /// The planner context for the brain: the memory when on, else "".
    var memoryContext: String { companion.memoryEnabled ? memory.context() : "" }

    func sendMemory() {
        guard status == .connected else { return }
        let clear = pendingMemoryClear ? true : nil
        pendingMemoryClear = false
        session?.setMemory(memoryContext, enabled: companion.memoryEnabled, clear: clear)
    }

    func clearMemory() {
        try? memory.clear()
        if status == .connected {
            pendingMemoryClear = false
            session?.setMemory("", enabled: companion.memoryEnabled, clear: true)
        } else {
            pendingMemoryClear = true
        }
        objectWillChange.send()
    }

    @discardableResult
    func addMemoryPreference(_ text: String) -> Bool {
        guard memory.addPreference(text) else { return false }
        sendMemory()
        objectWillChange.send()
        return true
    }

    @discardableResult
    func updateMemoryPreference(id: String, text: String) -> Bool {
        guard memory.updatePreference(id: id, text: text) else { return false }
        sendMemory()
        objectWillChange.send()
        return true
    }

    func removeMemoryPreference(id: String) {
        guard memory.removePreference(id: id) else { return }
        sendMemory()
        objectWillChange.send()
    }

    func removeMemoryTask(id: String) {
        guard memory.removeTask(id: id) else { return }
        sendMemory()
        objectWillChange.send()
    }

    // MARK: - Task bookkeeping

    func taskUpdated(_ t: TaskUpdated) {
        if t.state == "active", liveConfirmation != nil { liveConfirmation = nil }
        let key = TaskBook.run(session: brainSession, task: t.task_id)
        let wasCurrent = current?.run == key
        if t.state == "active" && !wasCurrent {
            pendingTaskError = nil
            questionOptions = []
            if (hostedVoice || usesStarDive) && t.startedByUser && !answerIsProblem { answer = nil }
            userInitiatedStop = false
            if turnProgress != .working { progress(.thinking) }
        } else if t.state == "done" && wasCurrent {
            pendingTaskError = nil
            lastFailedRequest = nil
            progress(t.needs_input == true ? .question : .done)
        } else if t.state == "stopped" && wasCurrent {
            let buffered = pendingTaskError
            pendingTaskError = nil
            if !userInitiatedStop && t.startedByUser && !t.title.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                lastFailedRequest = t.title
            }
            let wasUserStop = userInitiatedStop
            userInitiatedStop = false
            progress(.idle)
            if !wasUserStop, let buffered,
               buffered.taskID == nil || buffered.taskID == t.task_id {
                presentTerminalError(buffered)
            }
        } else if t.state == "queued" && current == nil {
            progress(.waiting)
        }
        var history = t
        history.title = HistoryText.clean(t.title)
        history.notes = t.notes?.map(HistoryText.clean)
        TaskBook.update(history, session: brainSession, mode: mode.rawValue, in: &tasks)
        // Task ids restart with each brain session; this set is cleared on connect.
        if MemoryPolicy.remembers(t, memoryOn: companion.memoryEnabled, firstRun: firstLook || demo == .running),
           rememberedTaskIDs.insert(t.task_id).inserted {
            remember(task: t.title)
        }
        if t.startedByUser && !firstLook && demo != .running {
            if t.state == "active" {
                reportActivationFunnel("first_command_sent", mode: mode.rawValue)
            } else if t.state == "done" && t.needs_input != true && countedCompletedTaskKeys.insert(key).inserted {
                recordCompletedUserInteraction()
            }
        }
        HistoryStore.shared.save(tasks, session: brainSession)
        demoProgress(t)
    }

    private func recordCompletedUserInteraction() {
        completedUserTaskCount += 1
        guard usesRaixis && raixisStatus.isSignedIn && testRun == nil else { return }
        let now = creditRefreshClock()
        if completedUserTaskCount <= 3
            || (lastTaskCreditRefreshAt.map({ now - $0 >= Self.taskCreditRefreshInterval }) ?? true) {
            lastTaskCreditRefreshAt = now
            refreshAfterCreditEvent()
        }
    }

    func commandDone(_ c: WireCommand, _ out: ExecOutcome) {
        if let run = testRun, localStarDive {
            // Never copy typing contents or free-form error messages here.
            let verb = String(c.line.prefix { $0.isLetter || $0 == "_" })
            let label = ["click": "点击", "type": "输入", "open": "打开应用", "scroll": "滚动",
                         "key": "按键", "drag": "拖动", "move": "移动"][verb] ?? "操作"
            let result = !out.ok ? "执行失败" : "客户端已回执"
            run.archive.event("action", detail: "\(label) · \(result)")
        }
        if turnProgress == .working {
            progress(current == nil ? .idle : .thinking)
        }
        var s = Step.executed(c, out)
        if let w = confirmStarted.removeValue(forKey: c.cmd_id) { s.waitedMs = Date().timeIntervalSince(w) * 1000 }
        TaskBook.record(s, session: brainSession, in: &tasks)
        HistoryStore.shared.save(tasks, session: brainSession, coalesceClocks: true)
    }

    func clock(_ c: ClockReport) {
        guard let (i, j) = TaskBook.stepIndex(cmd: c.cmd_id, session: brainSession, in: tasks) else { return }
        tasks[i].steps[j].see = c.obs
        tasks[i].steps[j].send = c.net
        tasks[i].steps[j].think = c.inf
        tasks[i].steps[j].act = c.disp
        tasks[i].steps[j].app = c.app
        tasks[i].steps[j].check = c.fb
        HistoryStore.shared.save(tasks, session: brainSession, coalesceClocks: true)
    }

    // MARK: - Raixis account

    /// Best-effort, locally deduplicated privacy-safe activation funnel report.
    /// Sends only the allowlisted stage name (`permissions_granted`,
    /// `share_selected`, `first_command_sent`) and optional coarse mode.
    func reportActivationFunnel(_ stage: String, mode: String? = nil) {
        guard usesRaixis,
              case .signedIn(let profile) = raixisStatus,
              testRun == nil,
              demo != .running
        else { return }
        let accountKey = (profile.email.isEmpty ? profile.label : profile.email).lowercased()
        let dedupeKey = "raixisFunnel.\(accountKey).\(stage)"
        guard !defaults.bool(forKey: dedupeKey),
              inFlightFunnelStages.insert(dedupeKey).inserted
        else { return }
        var args = ["funnel", stage]
        if let mode, mode == "drive" || mode == "background" {
            args.append(contentsOf: ["--mode", mode])
        }
        args.append("--json")
        _ = runRaixisCLI(args, 15) { [weak self] code, _, _, timedOut in
            guard let self else { return }
            self.inFlightFunnelStages.remove(dedupeKey)
            if !timedOut && code == 0 {
                self.defaults.set(true, forKey: dedupeKey)
            }
        }
    }

    private func clearJevGateway() {
        let wasHosted = usesHostedJev
        defaults.removeObject(forKey: RaixisAccount.jevPreference)
        if wasHosted { applyBrainSettings() }
    }

    private func refreshAfterCreditEvent() {
        // The in-flight lookup may have sampled the balance before this task or error.
        if refreshingRaixisAccount {
            creditRefreshAfter = (raixisOpToken, true)
        } else {
            refreshRaixisAccount()
        }
    }

    func creditPageDidOpen() {
        if lowCreditProfile != nil && !raixisSigningOut { creditPageOpened = true }
    }

    func refreshLowCreditBalance(onActivation: Bool = false) {
        guard lowCreditProfile != nil, !raixisSigningOut else { return }
        if onActivation && creditPageOpened {
            creditPageOpened = false
            // An in-flight lookup may have sampled the balance before the browser visit.
            if refreshingRaixisAccount && creditRefreshAfter == nil {
                creditRefreshAfter = (raixisOpToken, false)
            }
        }
        refreshRaixisAccount()
    }

    /// Checks saved Raixis credentials via `stardive whoami --json`.
    func refreshRaixisAccount(showError: Bool = false) {
        guard edition == .official || jevGatewayEnabled else { return }
        guard raixisStatus != .signingIn, !raixisSigningOut, raixisSignOutCancel == nil else { return }
        if !showError && raixisRefreshCancel != nil { return }
        creditRefreshAfter = nil
        creditRefreshFailed = false
        raixisRefreshCancel?()
        raixisRefreshCancel = nil
        let token = UUID()
        raixisOpToken = token
        var finished = false
        let cancel = runRaixisCLI(["whoami", "--json"], 25) { [weak self] code, stdout, stderr, timedOut in
            finished = true
            guard let self, self.raixisOpToken == token else { return }
            self.raixisRefreshCancel = nil
            defer {
                if let pending = self.creditRefreshAfter, pending.token == token, self.raixisOpToken == token {
                    self.creditRefreshAfter = nil
                    // Only a return from the credit page depends on the warning still being visible.
                    if pending.evenIfRecovered {
                        if self.usesRaixis && self.testRun == nil { self.refreshRaixisAccount() }
                    } else {
                        self.refreshLowCreditBalance()
                    }
                }
            }
            if let profile = RaixisAccount.Profile.parse(stdout) {
                let previous = (self.hostedStarDive, self.usesHostedJev)
                self.raixisStatus = .signedIn(profile)
                self.defaults.set(profile.jevAvailable, forKey: RaixisAccount.jevPreference)
                if previous != (self.hostedStarDive, self.usesHostedJev) { self.applyBrainSettings() }
                return
            }
            let err = RaixisAccount.parseError(stdout) ?? RaixisAccount.parseError(stderr)
            if self.lowCreditProfile != nil && (timedOut || !RaixisAccount.isNotSignedInError(err)) {
                // A failed balance lookup does not establish a sign-out or a successful top-up.
                self.creditRefreshFailed = true
                return
            }
            if timedOut {
                if showError {
                    self.raixisStatus = .failed(tr("查询锐识账号超时，请重试。", "Checking Raixis account timed out. Please try again."))
                } else if !self.raixisStatus.isSignedIn {
                    self.raixisStatus = .signedOut
                }
                return
            }
            if RaixisAccount.isNotSignedInError(err) || (code == 3 && !showError && err == nil) {
                self.raixisStatus = .signedOut
                self.clearJevGateway()
                return
            }
            if showError {
                self.raixisStatus = .failed(err ?? tr("无法获取锐识账号信息，请重试。", "Could not load Raixis account status. Please try again."))
            } else if !self.raixisStatus.isSignedIn {
                self.raixisStatus = .signedOut
            }
        }
        if !finished && raixisOpToken == token {
            raixisRefreshCancel = cancel
        }
    }

    /// Starts browser PKCE login via `stardive login --json`.
    func signInRaixis(forJev: Bool = false) {
        guard (forJev ? jevGatewayEnabled : edition == .official) else { return }
        guard forJev || testRun == nil, raixisStatus != .signingIn, !raixisSigningOut else { return }
        raixisRefreshCancel?()
        raixisRefreshCancel = nil
        let token = UUID()
        raixisOpToken = token
        creditRefreshFailed = false
        raixisStatus = .signingIn
        var finished = false
        let cancel = runRaixisCLI(["login", "--json"], 310) { [weak self] _, stdout, stderr, timedOut in
            finished = true
            guard let self, self.raixisOpToken == token else { return }
            self.raixisSignInCancel = nil
            if let profile = RaixisAccount.Profile.parse(stdout) {
                self.raixisStatus = .signedIn(profile)
                self.defaults.set(profile.jevAvailable, forKey: RaixisAccount.jevPreference)
                if !forJev && self.testRun == nil {
                    self.providerPickedForMe = false
                    self.provider = RaixisAccount.providerName
                    self.model = RaixisAccount.defaultModel
                    if self.defaults.object(forKey: "doubaoLive") == nil { self.doubaoLive = true }
                }
                self.applyBrainSettings()
                if self.onboarded && self.disclosureAccepted && !self.quietSessions
                    && self.session == nil && !self.brainIsRunning() {
                    self.connect()
                }
                if self.testRun == nil {
                    self.activateAfterRaixisSignIn()
                }
                return
            }
            if timedOut {
                self.raixisStatus = .failed(tr("登录超时，请重试。", "Sign-in timed out. Please try again."))
                return
            }
            let err = RaixisAccount.parseError(stdout) ?? RaixisAccount.parseError(stderr)
                ?? tr("登录未完成，请重试。", "Sign-in did not finish. Please try again.")
            self.raixisStatus = .failed(err)
        }
        if !finished && raixisOpToken == token {
            raixisSignInCancel = cancel
        }
    }

    /// Cancels an in-flight `stardive login --json` process without disrupting an active refresh or logout.
    func cancelRaixisSignIn() {
        let wasSigningIn = (raixisStatus == .signingIn)
        guard wasSigningIn || raixisSignInCancel != nil else { return }
        raixisOpToken = UUID()
        raixisSignInCancel?()
        raixisSignInCancel = nil
        if wasSigningIn { raixisStatus = .signedOut }
    }

    /// Cancels an in-flight background `stardive whoami --json` check on app termination.
    func cancelRaixisRefresh() {
        creditPageOpened = false
        creditRefreshAfter = nil
        guard raixisRefreshCancel != nil else { return }
        raixisOpToken = UUID()
        raixisRefreshCancel?()
        raixisRefreshCancel = nil
    }

    /// Requests a short-lived one-time web handoff URL via `stardive recharge-url --json`
    /// so the user lands directly on the StarDive recharge page already signed in; falls
    /// back silently to `fallback` on any error or timeout.
    func openRaixisRecharge(fallback: URL) {
        guard edition == .official else { return }
        guard !raixisSigningOut, raixisRechargeCancel == nil else { return }
        let safeFallback = RaixisAccount.validatedRechargeURL(fallback.absoluteString)
        var finished = false
        let cancel = runRaixisCLI(
            ["recharge-url", "--json", "--fallback-url", safeFallback.absoluteString],
            5
        ) { [weak self] code, stdout, _, timedOut in
            finished = true
            guard let self else { return }
            self.raixisRechargeCancel = nil
            guard !self.raixisSigningOut else { return }
            let target = (!timedOut && code == 0)
                ? RaixisAccount.parseRechargeURL(stdout, fallback: safeFallback)
                : safeFallback
            if self.openExternalURL(target) { self.creditPageDidOpen() }
        }
        if !finished {
            raixisRechargeCancel = cancel
        }
    }

    /// Signs out via `stardive logout --json` and stops any active Raixis brain/session/reconnect.
    func signOutRaixis() {
        guard edition == .official || jevGatewayEnabled else { return }
        guard !raixisSigningOut else { return }
        raixisSignInCancel?()
        raixisSignInCancel = nil
        raixisRefreshCancel?()
        raixisRefreshCancel = nil
        raixisRechargeCancel?()
        raixisRechargeCancel = nil
        let token = UUID()
        raixisOpToken = token
        raixisSigningOut = true
        var finished = false
        let cancel = runRaixisCLI(["logout", "--json"], 35) { [weak self] code, stdout, stderr, timedOut in
            finished = true
            guard let self, self.raixisOpToken == token else { return }
            self.raixisSignOutCancel = nil
            self.raixisSigningOut = false
            let err = RaixisAccount.parseError(stdout) ?? RaixisAccount.parseError(stderr)
            let succeeded = !timedOut && code == 0 && RaixisAccount.parseLogoutSucceeded(stdout)
            let alreadySignedOut = !timedOut && RaixisAccount.isNotSignedInError(err)
            guard succeeded || alreadySignedOut else {
                let why = timedOut
                    ? tr("退出锐识账号超时，请重试。", "Signing out of Raixis timed out. Please try again.")
                    : (err ?? tr("退出锐识账号失败，请重试。", "Could not sign out of Raixis. Please try again."))
                self.raixisStatus = .failed(why)
                return
            }
            self.raixisStatus = .signedOut
            self.clearJevGateway()
            if self.usesRaixis {
                self.reconnectWork?.cancel()
                self.reconnectWork = nil
                self.reconnectAttempt = 0
                self.connectionAttempt = UUID()
                self.cancelCaptureInput()
                if let active = self.session {
                    active.userStop()
                    self.retireCurrentSession()
                    active.close()
                    self.session = nil
                }
                self.status = .off
                self.arkFrameReady = false
                self.dismissIsland()
                if self.brainIsRunning() { self.stopOwnBrain() }
            }
        }
        if !finished && raixisOpToken == token {
            raixisSignOutCancel = cancel
        }
    }

    private final class ProcessIOState: @unchecked Sendable {
        var outData = Data()
        var errData = Data()
        var outClosed = false
        var errClosed = false
        var outDone = false
        var errDone = false
        var exited = false
        var exitCode: Int32?
        var timedOut = false
        var delivered = false
        var outSource: DispatchSourceRead?
        var errSource: DispatchSourceRead?
        var timer: DispatchWorkItem?
    }

    private static func drainNonBlocking(fd: Int32, into data: inout Data, limit: Int) -> Bool {
        var buf = [UInt8](repeating: 0, count: 4096)
        while true {
            let n = Darwin.read(fd, &buf, buf.count)
            if n > 0 {
                let room = max(0, limit - data.count)
                if room > 0 { data.append(buf, count: min(n, room)) }
            } else if n == 0 {
                return true
            } else {
                let err = errno
                if err == EINTR { continue }
                if err == EAGAIN || err == EWOULDBLOCK { return false }
                return true
            }
        }
    }

    /// Runs a `stardive` CLI subcommand asynchronously using the bundled or installed brain Python.
    /// Returns a cancel closure that terminates the subprocess cleanly.
    private static let keychainMigrationLock = NSLock()
    private static var migratedKeychainAccounts: Set<String> = []

    static var raixisSessionAccount: String {
        RaixisAccount.testGateway ? "RAIXIS_TEST_SESSION" : "RAIXIS_SESSION"
    }

    static func readMigratedKeychainAccount(_ account: String) -> String? {
        let alreadyMigrated = keychainMigrationLock.withLock {
            migratedKeychainAccounts.contains(account)
        }
        if alreadyMigrated {
            return KeychainStore.read(account: account)
        }
        let result = KeychainStore.migrateToAppOwnedACLWithStatus(account: account)
        switch result {
        case .found(let value):
            if !KeychainStore.isLegacySecurityOwned(account: account) {
                keychainMigrationLock.withLock { _ = migratedKeychainAccounts.insert(account) }
            }
            return value
        case .notFound:
            keychainMigrationLock.withLock { _ = migratedKeychainAccounts.insert(account) }
            return nil
        case .error:
            return nil
        }
    }

    static func readAppOwnedKeychainSecrets() -> (raixisSession: String?, memoryKey: String?) {
        let session = readMigratedKeychainAccount(raixisSessionAccount)
        let alreadyMigratedMem = keychainMigrationLock.withLock {
            migratedKeychainAccounts.contains(KeychainStore.memoryKeyAccount)
        }
        let memoryKey = KeychainStore.ensureMemoryKey(migrate: !alreadyMigratedMem)
        if memoryKey != nil && !KeychainStore.isLegacySecurityOwned(account: KeychainStore.memoryKeyAccount) {
            keychainMigrationLock.withLock { _ = migratedKeychainAccounts.insert(KeychainStore.memoryKeyAccount) }
        }
        return (session, memoryKey)
    }

    static func consumeAppOwnedSession(from stdout: Data, save: (String) -> Void) -> Data {
        guard !stdout.isEmpty,
              var obj = (try? JSONSerialization.jsonObject(with: stdout)) as? [String: Any],
              let encoded = obj.removeValue(forKey: "_raixis_session") as? String
        else { return stdout }
        let clean = encoded.trimmingCharacters(in: .whitespacesAndNewlines)
        if !clean.isEmpty {
            save(clean)
        }
        return (try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys])) ?? stdout
    }

    static func runBrainTool(arguments: [String], stdin: Data? = nil, timeout: TimeInterval,
                             done: @escaping (Int32?, Data, Data, Bool) -> Void) -> () -> Void {
        let cmd: BrainLaunch.Command
        do {
            cmd = try BrainProcess.tool(arguments)
        } catch {
            DispatchQueue.main.async { done(nil, Data(), Data(BrainLaunch.notInstalledMessage.utf8), false) }
            return {}
        }
        var env = RaixisAccount.cliEnvironment(base: ProcessInfo.processInfo.environment)
        var effectiveStdin = stdin
        let subcommand = arguments.first ?? ""
        let isAuthTool = ["whoami", "login", "logout", "recharge-url"].contains(subcommand)
        let sessionAccount = raixisSessionAccount
        if isAuthTool && effectiveStdin == nil {
            let currentSession = readMigratedKeychainAccount(sessionAccount)
            env[BrainLaunch.keychainOwnerEnv] = "app"
            env[BrainLaunch.secretsStdinEnv] = "1"
            effectiveStdin = BrainLaunch.secretsPayload(
                ownerToken: nil,
                keys: [:],
                raixisSession: currentSession,
                memoryKey: nil
            )
        }
        return runProcess(
            executable: cmd.executable,
            arguments: cmd.arguments,
            environment: env,
            stdin: effectiveStdin,
            timeout: timeout,
            done: { code, stdout, stderr, timedOut in
                var cleanStdout = stdout
                if isAuthTool {
                    cleanStdout = consumeAppOwnedSession(from: stdout) { encoded in
                        _ = KeychainStore.saveAppOwned(encoded, account: sessionAccount)
                    }
                    if subcommand == "logout" && code == 0 {
                        _ = KeychainStore.delete(account: sessionAccount)
                    }
                }
                done(code, cleanStdout, stderr, timedOut)
            }
        )
    }

    /// Race-free subprocess runner using serial `DispatchSourceRead`s on one `ioQueue`:
    /// drains stdout/stderr non-blockingly without EOF spin, caps buffered memory while
    /// keeping pipes drained, closes each `FileHandle` exactly once in its cancel handler,
    /// and delivers `(exitCode, stdout, stderr, timedOut)` on the main queue.
    static func runProcess(executable: String, arguments: [String], environment: [String: String]?,
                           stdin: Data? = nil, timeout: TimeInterval, byteLimit: Int = 64 * 1024,
                           done: @escaping (Int32?, Data, Data, Bool) -> Void) -> () -> Void {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: executable)
        p.arguments = arguments
        if let environment { p.environment = environment }
        let inPipe: Pipe? = stdin == nil ? nil : Pipe()
        p.standardInput = inPipe ?? FileHandle.nullDevice
        let out = Pipe()
        let err = Pipe()
        p.standardOutput = out
        p.standardError = err

        let outFH = out.fileHandleForReading
        let errFH = err.fileHandleForReading
        let outFD = outFH.fileDescriptor
        let errFD = errFH.fileDescriptor
        for fd in [outFD, errFD] {
            let flags = fcntl(fd, F_GETFL)
            if flags >= 0 { _ = fcntl(fd, F_SETFL, flags | O_NONBLOCK) }
        }

        let ioQueue = DispatchQueue(label: "com.starixs.StarDive.tool-io")
        let state = ProcessIOState()

        func maybeFinish() {
            guard !state.delivered, state.exited, state.outDone, state.errDone else { return }
            state.delivered = true
            let code = state.exitCode
            let stdout = state.outData
            let stderr = state.errData
            let timedOut = state.timedOut
            state.outSource = nil
            state.errSource = nil
            state.timer = nil
            DispatchQueue.main.async { done(code, stdout, stderr, timedOut) }
        }

        let outSource = DispatchSource.makeReadSource(fileDescriptor: outFD, queue: ioQueue)
        outSource.setEventHandler {
            guard !state.outClosed else { return }
            if Self.drainNonBlocking(fd: outFD, into: &state.outData, limit: byteLimit) {
                state.outClosed = true
                outSource.cancel()
            }
        }
        outSource.setCancelHandler {
            try? outFH.close()
            state.outDone = true
            maybeFinish()
        }

        let errSource = DispatchSource.makeReadSource(fileDescriptor: errFD, queue: ioQueue)
        errSource.setEventHandler {
            guard !state.errClosed else { return }
            if Self.drainNonBlocking(fd: errFD, into: &state.errData, limit: byteLimit) {
                state.errClosed = true
                errSource.cancel()
            }
        }
        errSource.setCancelHandler {
            try? errFH.close()
            state.errDone = true
            maybeFinish()
        }

        state.outSource = outSource
        state.errSource = errSource
        outSource.resume()
        errSource.resume()

        p.terminationHandler = { proc in
            let code = proc.terminationStatus
            ioQueue.async {
                state.timer?.cancel()
                state.timer = nil
                state.exited = true
                state.exitCode = code
                if !state.outClosed {
                    _ = Self.drainNonBlocking(fd: outFD, into: &state.outData, limit: byteLimit)
                    state.outClosed = true
                    outSource.cancel()
                }
                if !state.errClosed {
                    _ = Self.drainNonBlocking(fd: errFD, into: &state.errData, limit: byteLimit)
                    state.errClosed = true
                    errSource.cancel()
                }
                maybeFinish()
            }
        }

        do {
            try p.run()
        } catch {
            try? inPipe?.fileHandleForReading.close()
            try? inPipe?.fileHandleForWriting.close()
            try? out.fileHandleForWriting.close()
            try? err.fileHandleForWriting.close()
            ioQueue.async {
                state.delivered = true
                if !state.outClosed { state.outClosed = true; outSource.cancel() }
                if !state.errClosed { state.errClosed = true; errSource.cancel() }
            }
            DispatchQueue.main.async { done(nil, Data(), Data(error.localizedDescription.utf8), false) }
            return {}
        }

        try? inPipe?.fileHandleForReading.close()
        if let inPipe, let stdin {
            ioQueue.async {
                let writer = inPipe.fileHandleForWriting
                _ = fcntl(writer.fileDescriptor, F_SETNOSIGPIPE, 1)
                try? writer.write(contentsOf: stdin)
                try? writer.close()
            }
        }
        try? out.fileHandleForWriting.close()
        try? err.fileHandleForWriting.close()

        let timer = DispatchWorkItem { [weak p] in
            guard !state.exited, let p, p.isRunning else { return }
            state.timedOut = true
            AppState.stop(p)
        }
        ioQueue.async {
            guard !state.exited else { return }
            state.timer = timer
            ioQueue.asyncAfter(deadline: .now() + timeout, execute: timer)
        }
        return { AppState.stop(p) }
    }
}

final class HistoryStore: Sendable {
    static let shared = HistoryStore(url: URL.applicationSupportDirectory.appending(path: "StarDive/history.json"))
    /// Off for `--self-test` and screenshots, before AppState is constructed.
    static var enabled: Bool {
        get { shared.isEnabled }
        set { shared.isEnabled = newValue }
    }

    private struct State {
        var enabled = true
        var pending: (tasks: [TaskRecord], session: String?)?
        var deadline: DispatchTime?
    }

    // Only exchange snapshots under the lock. Even with a slow disk there is
    // at most one in-flight write and one newer snapshot, never a queue of copies.
    private let state = OSAllocatedUnfairLock(initialState: State())
    private let writer = DispatchQueue(label: "com.starixs.StarDive.history", qos: .utility)
    private let timer: DispatchSourceTimer
    private let window: DispatchTimeInterval
    private let url: URL
    private let write: @Sendable (Data, URL) throws -> Void

    init(url: URL, window: DispatchTimeInterval = .milliseconds(250),
         write: @escaping @Sendable (Data, URL) throws -> Void = { try HistoryStore.writeFile($0, to: $1) }) {
        self.url = url
        self.window = window
        self.write = write
        timer = DispatchSource.makeTimerSource(queue: writer)
        timer.setEventHandler { [weak self] in _ = self?.writePending(flushing: false) }
        timer.activate()
    }

    var isEnabled: Bool {
        get { state.withLock { $0.enabled } }
        set {
            state.withLock {
                $0.enabled = newValue
                if !newValue {
                    $0.pending = nil
                    $0.deadline = nil
                    timer.schedule(deadline: .distantFuture)
                }
            }
            if !newValue { writer.sync {} } // Drain any write already in flight.
        }
    }

    /// An old process cannot finish these records. Leave the end time unknown.
    func loadForLaunch() -> [TaskRecord] {
        var tasks = load()
        for i in tasks.indices {
            if tasks[i].state == "active" || tasks[i].state == "queued" { tasks[i].state = "interrupted" }
            tasks[i].title = HistoryText.clean(tasks[i].title)
            tasks[i].notes = tasks[i].notes.map(HistoryText.clean)
            // Old steps duplicated typed values in both line and display text.
            // Leave their clocks and status intact when the history is saved again.
            for j in tasks[i].steps.indices {
                let action = HistoryAction(line: tasks[i].steps[j].line)
                if action == .type {
                    tasks[i].steps[j].line = action.rawValue
                    tasks[i].steps[j].text = action.title
                }
            }
        }
        return tasks
    }

    func load() -> [TaskRecord] {
        writer.sync {
            guard isEnabled, let data = try? Data(contentsOf: url) else { return [] }
            return (try? JSONDecoder().decode([TaskRecord].self, from: data)) ?? []
        }
    }

    func save(_ tasks: [TaskRecord], session: String?, coalesceClocks: Bool = false) {
        state.withLock {
            guard $0.enabled else { return }
            $0.pending = (tasks, session)
            guard !tasks.isEmpty else { return } // Cleared synchronously below.
            // Task updates can advance the first clock's deadline, never postpone it.
            let deadline = coalesceClocks ? DispatchTime.now() + window : .now()
            if let scheduled = $0.deadline, scheduled <= deadline { return }
            $0.deadline = deadline
            timer.schedule(deadline: deadline)
        }
        if tasks.isEmpty { flush() } // Clear is a barrier, including for an older in-flight write.
    }

    /// AppKit won't wait for an asynchronous termination callback.
    @discardableResult func flush() -> Bool { writer.sync { writePending(flushing: true) } }

    private func writePending(flushing: Bool) -> Bool {
        let snapshot = state.withLock { state in
            if flushing && state.deadline != nil { timer.schedule(deadline: .distantFuture) }
            defer { state.pending = nil; state.deadline = nil }
            return state.pending
        }
        guard let snapshot else { return true }
        do {
            let retained = TaskBook.retainingHistory(snapshot.tasks, session: snapshot.session)
            try write(JSONEncoder().encode(retained), url)
            return true
        } catch {
            // Retry on the next flush unless a newer save or disable superseded it.
            state.withLock { if $0.enabled && $0.pending == nil { $0.pending = snapshot } }
            NSLog("StarDive: could not save history") // Never log the path, task or encoding error.
            return false
        }
    }

    static func writeFile(_ data: Data, to url: URL) throws {
        let dir = url.deletingLastPathComponent()
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        // Commands can contain typed text. Keep even the staging file private
        // and replace the previous JSON only after a successful write and close.
        let temp = dir.appendingPathComponent(".history-\(UUID().uuidString)").path
        let fd = open(temp, O_CREAT | O_EXCL | O_WRONLY | O_CLOEXEC, 0o600)
        guard fd >= 0 else { throw CocoaError(.fileWriteUnknown) }
        defer { unlink(temp) }
        let file = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        try file.write(contentsOf: data)
        try file.close()
        guard rename(temp, url.path) == 0 else { throw CocoaError(.fileWriteUnknown) }
    }
}

/// Permission checks; none of these prompt.
final class PermissionsModel: ObservableObject {
    static let didChangeNotification = Notification.Name("com.starixs.StarDive.permissionsDidChange")
    private static let accessibilityChangedNotification = Notification.Name("com.apple.accessibility.api")

    @Published private(set) var grants: InputReadiness.Permissions?
    private weak var state: AppState?
    private var timer: Timer?
    private var localObserver: NSObjectProtocol?
    private var distributedObserver: NSObjectProtocol?
    private var napActivity: NSObjectProtocol?
    private var accessibilityFollowUp: DispatchWorkItem?

    deinit {
        stopPolling()
    }

    func poll(_ state: AppState) {
        stopPolling()
        self.state = state
        // Keep live permission checks responsive while System Settings is frontmost.
        napActivity = ProcessInfo.processInfo.beginActivity(
            options: [.userInitiatedAllowingIdleSystemSleep, .latencyCritical],
            reason: "Monitor macOS privacy permissions while setup is open"
        )
        refresh()
        let nextTimer = Timer(timeInterval: 0.35, repeats: true) { [weak self] _ in
            self?.refresh()
        }
        RunLoop.main.add(nextTimer, forMode: .common)
        timer = nextTimer

        localObserver = NotificationCenter.default.addObserver(
            forName: Self.didChangeNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            self?.refresh()
        }
        distributedObserver = DistributedNotificationCenter.default().addObserver(
            forName: Self.accessibilityChangedNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            guard let self else { return }
            self.refresh()
            self.accessibilityFollowUp?.cancel()
            let followUp = DispatchWorkItem { [weak self] in self?.refresh() }
            self.accessibilityFollowUp = followUp
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.2, execute: followUp)
        }
    }

    func stopPolling() {
        timer?.invalidate()
        timer = nil
        accessibilityFollowUp?.cancel()
        accessibilityFollowUp = nil
        if let localObserver {
            NotificationCenter.default.removeObserver(localObserver)
            self.localObserver = nil
        }
        if let distributedObserver {
            DistributedNotificationCenter.default().removeObserver(distributedObserver)
            self.distributedObserver = nil
        }
        if let napActivity {
            ProcessInfo.processInfo.endActivity(napActivity)
            self.napActivity = nil
        }
        state = nil
    }

    func refresh() {
        guard let state else { return }
        let current = state.currentPermissions()
        state.clearScreenCaptureRefusalIfPreflightCleared(current)
        // Only a system grant retires the pending repair. A recent frame
        // suppresses repeat requests but never confirms a saved switch.
        if current.screenRecording && !state.screenCaptureRefused { state.finishPermissionRepair(.screenRecording) }
        if current.accessibility { state.finishPermissionRepair(.accessibility) }
        if grants != current {
            grants = current
        }
    }
    static func evaluate(
        screenRecording: Bool,
        axTrusted: Bool,
        canPostEvents: Bool,
        microphone: AVAuthorizationStatus
    ) -> InputReadiness.Permissions {
        let mic: InputReadiness.Microphone = switch microphone {
        case .authorized: .allowed
        case .denied: .denied
        case .restricted: .restricted
        default: .notAsked
        }
        return InputReadiness.Permissions(
            screenRecording: screenRecording,
            accessibility: axTrusted && canPostEvents,
            microphone: mic
        )
    }

    static func isAllGranted(_ permissions: InputReadiness.Permissions) -> Bool {
        permissions.accessibility && permissions.screenRecording && permissions.microphone == .allowed
    }

    /// This app's grants as `InputReadiness` reads them (no prompt).
    static var current: InputReadiness.Permissions {
        evaluate(
            screenRecording: CGPreflightScreenCaptureAccess(),
            axTrusted: AXIsProcessTrusted(),
            canPostEvents: CGEventPoster.canPost,
            microphone: AVCaptureDevice.authorizationStatus(for: .audio)
        )
    }
    /// Accessibility, Screen Recording and Microphone are all allowed (no prompt).
    static var allGranted: Bool {
        isAllGranted(current)
    }
    /// A recent frame can spare a repeat prompt. It never changes the reported grant.
    static func shouldRequestScreenRecording(preflight: Bool, lastFrame: Date?, now: Date = Date()) -> Bool {
        !preflight && !InputReadiness.framesSeen(lastFrame: lastFrame, now: now)
    }

    @MainActor static func open(_ pane: String, lastScreenFrame: Date? = nil) {
        PermissionActions.openSettings(for: pane, lastScreenFrame: lastScreenFrame)
    }
}
