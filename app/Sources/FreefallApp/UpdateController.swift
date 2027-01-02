import AppKit
import CoreServices
import FreefallClient
import FreefallCore

/// "Check for Updates..." and automatic launch / daily checks (design: src/freefall/update.py).
///
/// Flow: check (one GET, in the brain), then prompt "StarDive X is available
/// (you have Y)" with "Update now / Later / Release notes", download with live
/// progress (the brain verifies the signed manifest and SHA-256), stage and
/// verify the code signature, then tr("重启并安装更新？", "Ready. Restart and install?").
/// Never downloads without user click and never restarts during an active task.
final class UpdateController: NSObject {
    enum Phase: Equatable {
        case idle
        case checking
        case available(UpdateCheck.Offer)
        case downloading(UpdateCheck.Offer, percent: Int)
        case staging(UpdateCheck.Offer)
        case ready(UpdateCheck.Offer, UpdateInstaller.Staged)
        case installing
    }

    static let launchCheckDelay: TimeInterval = 2.5

    let state: AppState
    let installer: UpdateInstaller
    let appURL: URL
    let current: String
    private(set) var phase: Phase = .idle {
        didSet {
            let update = {
                self.syncState()
                self.syncProgressPanel()
                self.changed()
            }
            if Thread.isMainThread { update() } else { DispatchQueue.main.async(execute: update) }
        }
    }
    /// The menu item to keep current (title and action), set by the app delegate.
    var changed: () -> Void = {}
    /// Returns true while first-run or re-run onboarding is active so automatic update prompts do not interrupt setup.
    var isOnboardingActive: () -> Bool = { false }
    /// Version dismissed via "Later" during this app run; reset on next launch.
    private(set) var dismissedPromptVersion: String?
    /// Whether this process has already initiated its automatic launch update check.
    private(set) var hasAttemptedLaunchCheck = false
    /// Currently visible update alert window, if any; clicking the menu item brings it back to front.
    weak var activeAlertWindow: NSWindow?
    /// Injectable modal runner for tests; production builds run a floating NSAlert on the main RunLoop.
    var alertRunner: ((String, String, [String], Int?) -> NSApplication.ModalResponse)?
    /// Injectable update check runner factory for offline unit tests.
    var runnerFactory: (() -> UpdateCheck.Runner?)?
    /// Injectable browser launcher for release notes so unit tests never open an external browser.
    var urlOpener: (URL) -> Bool = { NSWorkspace.shared.open($0) }
    private var progressPanel: UpdateProgressPanel?
    private var progressPanelHiddenByUser = false
    private var queuedAlertCount = 0
    private var isPresentingAlert = false
    private var pendingOfferAfterNotes: (offer: UpdateCheck.Offer, automatic: Bool)?
    private var sawResignActiveAfterNotes = false
    private var notesResignObserver: NSObjectProtocol?
    private var notesActivateObserver: NSObjectProtocol?

    var hasPendingNotesReturn: Bool { pendingOfferAfterNotes != nil }
    var hasActiveOrPendingAlert: Bool {
        queuedAlertCount > 0 || isPresentingAlert || activeAlertWindow?.isVisible == true
    }

    static var isRunningUnderTests: Bool {
        let env = ProcessInfo.processInfo.environment
        let name = ProcessInfo.processInfo.processName.lowercased()
        return env["XCTestConfigurationFilePath"] != nil
            || env["XCTestBundlePath"] != nil
            || env[AppInstallGuard.skipEnvKey] == "1"
            || name == "swiftpm-testing-helper"
            || name.contains("xctest")
    }
    /// True only when running inside a real `.app` host outside XCTest / Swift Testing,
    /// so unit tests never leak throwaway bundle paths into the Mac's LaunchServices DB.
    static func shouldRegisterBundle(
        url: URL,
        hostBundleURL: URL = Bundle.main.bundleURL,
        processName: String = ProcessInfo.processInfo.processName,
        environment: [String: String] = ProcessInfo.processInfo.environment
    ) -> Bool {
        guard url.pathExtension.lowercased() == "app",
              hostBundleURL.pathExtension.lowercased() == "app",
              environment["XCTestConfigurationFilePath"] == nil,
              environment["XCTestBundlePath"] == nil,
              environment[AppInstallGuard.skipEnvKey] != "1",
              processName != "swiftpm-testing-helper",
              !processName.lowercased().contains("xctest")
        else { return false }
        return true
    }

    /// Injectable LaunchServices registration hook for tests; production builds
    /// refresh LaunchServices right after replacing the bundle so macOS binds
    /// updated metadata and TCC records to the installed app path.
    var bundleRegistrar: (URL) -> Void = { url in
        guard UpdateController.shouldRegisterBundle(url: url) else { return }
        LSRegisterURL(url as CFURL, true)
    }
    /// Injectable relaunch hook for tests; production builds spawn open + terminate.
    var relauncher: (() -> Void)?
    private var timer: Timer?
    private let work = DispatchQueue(label: "com.starixs.StarDive.update")

    /// The app's own folder; a dev or test run sets FREEFALL_UPDATE_PROFILE
    /// so it never touches the real one.
    static var profile: URL {
        if let p = ProcessInfo.processInfo.environment["FREEFALL_UPDATE_PROFILE"], p.hasPrefix("/") {
            return URL(fileURLWithPath: p)
        }
        return FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("StarDive")
    }

    init(state: AppState, appURL: URL = Bundle.main.bundleURL,
         current: String = Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? "0.0.0",
         installer: UpdateInstaller? = nil) {
        self.state = state
        self.appURL = appURL
        self.current = current
        self.installer = installer ?? UpdateInstaller(profile: Self.profile)
        super.init()
        if self.installer.backupPruner == nil {
            let workQueue = self.work
            self.installer.backupPruner = { action in workQueue.async(execute: action) }
        }
        syncState()
    }

    deinit {
        clearPendingNotesReturn()
    }

    private func clearPendingNotesReturn() {
        pendingOfferAfterNotes = nil
        sawResignActiveAfterNotes = false
        if let obs = notesResignObserver {
            NotificationCenter.default.removeObserver(obs)
            notesResignObserver = nil
        }
        if let obs = notesActivateObserver {
            NotificationCenter.default.removeObserver(obs)
            notesActivateObserver = nil
        }
    }

    private func openReleaseNotesAndAwaitReturn(for offer: UpdateCheck.Offer, automatic: Bool) {
        clearPendingNotesReturn()
        guard let u = offer.notesURL.flatMap({ UpdateCheck.validatedURL($0.absoluteString) }) else {
            return
        }
        pendingOfferAfterNotes = (offer, automatic)
        sawResignActiveAfterNotes = false
        notesResignObserver = NotificationCenter.default.addObserver(
            forName: NSApplication.didResignActiveNotification, object: nil, queue: .main
        ) { [weak self] _ in
            self?.noteAppResignedActive()
        }
        notesActivateObserver = NotificationCenter.default.addObserver(
            forName: NSApplication.didBecomeActiveNotification, object: nil, queue: .main
        ) { [weak self] _ in
            self?.noteAppBecameActive()
        }
        if !urlOpener(u) {
            clearPendingNotesReturn()
        }
    }

    func noteAppResignedActive() {
        guard pendingOfferAfterNotes != nil else { return }
        sawResignActiveAfterNotes = true
    }

    func noteAppBecameActive() {
        guard sawResignActiveAfterNotes else { return }
        _ = returnFromReleaseNotes()
    }

    @discardableResult
    func returnFromReleaseNotes() -> Bool {
        guard let pending = pendingOfferAfterNotes else { return false }
        guard case .available(let current) = phase, current.version == pending.offer.version else {
            clearPendingNotesReturn()
            return false
        }
        if pending.automatic && (!state.updateDaily || dismissedPromptVersion == current.version) {
            clearPendingNotesReturn()
            return false
        }
        guard !isOnboardingActive(), !promptBusy, !hasActiveOrPendingAlert else { return false }
        clearPendingNotesReturn()
        askToDownload(current, automatic: pending.automatic)
        return true
    }

    /// Mirror current update action label, enabled state and rollback target into AppState
    /// so Settings buttons stay in lockstep with the menu bar item.
    func syncState() {
        let apply = {
            self.state.updateMenuTitle = self.menuTitle
            self.state.updateMenuEnabled = self.menuEnabled
            self.state.updateRollbackVersion = self.installer.rollbackVersion
        }
        if Thread.isMainThread { apply() } else { DispatchQueue.main.async(execute: apply) }
    }

    /// On launch: count the launch of a just-installed build, watch its brain,
    /// run a launch update check after a short settle delay, and keep the hourly
    /// timer for 24-hour background checks while the app stays open.
    func start() {
        installer.recordLaunch(version: current)
        syncState()
        state.brainHealth = { [weak self] ok in self?.brainResult(ok: ok) }
        timer = Timer.scheduledTimer(withTimeInterval: 3600, repeats: true) { [weak self] _ in self?.dailyTick() }
        DispatchQueue.main.asyncAfter(deadline: .now() + Self.launchCheckDelay) { [weak self] in self?.launchTick() }
    }

    var lastCheck: Date? { state.defaults.object(forKey: "updateLastCheck") as? Date }

    func launchTick() {
        guard !hasAttemptedLaunchCheck,
              phase == .idle,
              !isOnboardingActive(),
              UpdateCheck.shouldCheck(.launch, dailyOptIn: state.updateDaily, lastCheck: lastCheck) else { return }
        hasAttemptedLaunchCheck = true
        check(.launch)
    }

    func dailyTick() {
        let canRecheck: Bool
        switch phase {
        case .idle, .available: canRecheck = true
        default: canRecheck = false
        }
        guard canRecheck,
              !hasActiveOrPendingAlert,
              !isOnboardingActive(),
              UpdateCheck.shouldCheck(.daily, dailyOptIn: state.updateDaily, lastCheck: lastCheck) else { return }
        check(.daily)
    }

    /// Called when Agent Island opens from hidden/invitation or the app is reopened.
    /// Surfaces an already-detected un-dismissed update immediately (even during idle hands-free listening),
    /// or initiates the skipped launch check / overdue daily check without needing Settings.
    func islandOpened() {
        if returnFromReleaseNotes() { return }
        guard state.updateDaily,
              !isOnboardingActive(),
              !promptBusy,
              !hasActiveOrPendingAlert else { return }
        switch phase {
        case .available(let offer):
            if canPresentAutomaticPrompt(for: offer) {
                askToDownload(offer, automatic: true)
            } else if dismissedPromptVersion == offer.version,
                      lastCheck != nil,
                      UpdateCheck.shouldCheck(.daily, dailyOptIn: state.updateDaily, lastCheck: lastCheck) {
                check(.daily)
            }
        case .idle:
            if !hasAttemptedLaunchCheck {
                guard UpdateCheck.shouldCheck(.launch, dailyOptIn: state.updateDaily, lastCheck: lastCheck) else { return }
                hasAttemptedLaunchCheck = true
                check(.launch)
            } else if UpdateCheck.shouldCheck(.daily, dailyOptIn: state.updateDaily, lastCheck: lastCheck) {
                check(.daily)
            }
        default:
            break
        }
    }

    func canPresentAutomaticPrompt(for offer: UpdateCheck.Offer, includeQueued: Bool = true) -> Bool {
        let alertBusy = includeQueued ? hasActiveOrPendingAlert : (isPresentingAlert || activeAlertWindow?.isVisible == true)
        guard case .available(let current) = phase, current.version == offer.version,
              state.updateDaily,
              !isOnboardingActive(),
              !promptBusy,
              dismissedPromptVersion != offer.version,
              !alertBusy else { return false }
        return true
    }

    /// True while a real task, single-shot dictation, confirmation or queued input is active.
    /// Idle hands-free listening (`state.live == true` with `label == .listening` and no active task)
    /// does NOT suppress automatic update prompts so opening Agent Island can surface a pending update.
    var promptBusy: Bool {
        let activeTask = state.status == .connected && state.brainSession != nil
            && TaskBook.activeIndex(session: state.brainSession, in: state.tasks) != nil
        let activity = state.menuBarActivity
        let activeLabel = activity.label == .thinking || activity.label == .working || activity.label == .waiting
        return state.recordingOrSaving
            || state.listening
            || activeTask
            || activeLabel
            || state.overlay.model.confirm != nil
            || !state.pendingText.isEmpty
            || state.session?.inputUnfinished == true
    }

    /// Restart (an update or a rollback) waits while anything is under way.
    /// The brain says Listening between tasks and Paused after Stop, so the
    /// label counts only Thinking, Working, Waiting for you and an open mic.
    /// Whatever the label says, and with the brain gone too: a confirmation
    /// still on screen, a request waiting for the brain, a command batch
    /// queued or running, a key or button held down. A task counts only while
    /// connected and only in this brain session: an earlier session that quit
    /// mid-task leaves its record "active" in history for good.
    var taskRunning: Bool {
        let activeTask = state.status == .connected && state.brainSession != nil
            && TaskBook.activeIndex(session: state.brainSession, in: state.tasks) != nil
        return state.recordingOrSaving || activeTask || state.menuBarActivity.isActive || state.overlay.model.confirm != nil
            || !state.pendingText.isEmpty || state.session?.inputUnfinished == true
    }

    var patchRoot: String {
        installer.profile.appendingPathComponent("brain-patches").path
    }

    func runner() -> UpdateCheck.Runner? {
        if let runnerFactory { return runnerFactory() }
        guard let cmd = try? BrainLaunch.pythonCommand(
            UpdateCheck.module, install: BrainProcess.readInstall(), bundlePath: appURL.path,
            uvCandidates: BrainProcess.uvCandidates, useBoot: false,
            exists: { FileManager.default.fileExists(atPath: $0) })
        else { return nil }
        return UpdateCheck.Runner(command: cmd)
    }

    // MARK: - Menu

    var menuTitle: String {
        switch phase {
        case .idle: return tr("检查更新…", "Check for Updates…")
        case .checking: return tr("正在检查更新…", "Checking for Updates…")
        case .available(let o):
            if o.isHotfix {
                return tr("快速更新到 StarDive \(o.version)…", "Quick Update to StarDive \(o.version)…")
            }
            return tr("下载 StarDive \(o.version)…", "Download StarDive \(o.version)…")
        case .downloading(let o, let pct): return tr("正在下载 StarDive \(o.version)… \(pct)%", "Downloading StarDive \(o.version)… \(pct)%")
        case .staging(let o): return tr("正在验证 StarDive \(o.version)…", "Verifying StarDive \(o.version)…")
        case .ready(let o, _): return tr("重启并安装 StarDive \(o.version)…", "Restart to Install StarDive \(o.version)…")
        case .installing: return tr("正在安装…", "Installing…")
        }
    }

    var menuEnabled: Bool {
        switch phase {
        case .checking, .downloading, .staging, .installing: return false
        default: return true
        }
    }

    /// The menu item's action: what the next step is depends on the phase.
    @objc func menuAction() {
        if focusActiveAlert() { return }
        clearPendingNotesReturn()
        switch phase {
        case .idle: check(.user)
        case .available(let o): askToDownload(o)
        case .ready(let o, let s): askToRestart(o, s)
        default: break
        }
    }

    @discardableResult
    func focusActiveAlert() -> Bool {
        guard let window = activeAlertWindow, window.isVisible else { return false }
        Self.activateAlertWindow(window)
        return true
    }

    @objc func rollbackAction() { askToRollback() }

    // MARK: - Steps

    func check(_ trigger: UpdateCheck.Trigger) {
        let priorOffer: UpdateCheck.Offer?
        switch phase {
        case .idle:
            priorOffer = nil
        case .available(let existing) where trigger == .daily:
            priorOffer = existing
        default:
            return
        }
        guard UpdateCheck.shouldCheck(trigger, dailyOptIn: state.updateDaily, lastCheck: lastCheck) else { return }
        guard let r = runner() else {
            if trigger == .user { fail(BrainLaunch.notInstalledMessage, releases: nil) }
            return
        }
        phase = .checking
        let shellVersion = self.current
        let patchRoot = self.patchRoot
        work.async { [weak self] in
            let status = r.hotfixStatus(patchRoot: patchRoot)
            let effectiveCurrent: String
            if let v = status?.effective_version, !v.isEmpty, UpdateCheck.PatchVersion(v) != nil {
                effectiveCurrent = v
            } else {
                effectiveCurrent = shellVersion
            }
            let outcome = r.checkWithHotfix(current: effectiveCurrent, shellVersion: shellVersion, patchRoot: patchRoot)
            DispatchQueue.main.async {
                guard let self, self.phase == .checking else { return }
                self.state.defaults.set(Date(), forKey: "updateLastCheck")
                if trigger != .user, case .failed = outcome, let prior = priorOffer {
                    self.phase = .available(prior)
                    return
                }
                self.phase = .idle
                self.handle(outcome, trigger: trigger)
            }
        }
    }

    func handle(_ outcome: UpdateCheck.Outcome, trigger: UpdateCheck.Trigger) {
        if case .upToDate = outcome {
            state.updateNote = nil
            dismissedPromptVersion = nil
            clearPendingNotesReturn()
        }
        switch UpdateCheck.next(after: outcome, trigger: trigger) {
        case .askToDownload:
            if case .available(let o) = outcome {
                phase = .available(o)
                state.updateNote = tr("发现 StarDive \(o.version)，当前版本为 \(o.current)。", "StarDive \(o.version) is available (you have \(o.current)).")
                askToDownload(o, automatic: false)
            }
        case .promptUpdate:
            if case .available(let o) = outcome {
                phase = .available(o)
                state.updateNote = tr("发现 StarDive \(o.version)，当前版本为 \(o.current)。", "StarDive \(o.version) is available (you have \(o.current)).")
                guard canPresentAutomaticPrompt(for: o) else { return }
                askToDownload(o, automatic: true)
            }
        case .tellUser(let words):
            switch outcome {
            case .noKey(_, let u): tell(words, releases: u)
            case .failed(_, let u): fail(words, releases: u)
            default: tell(words, releases: nil)
            }
        case .stayQuiet:
            break
        }
    }

    func askToDownload(_ o: UpdateCheck.Offer, automatic: Bool = false) {
        let sizeText = ByteCountFormatter.string(fromByteCount: o.asset.size, countStyle: .file)
        let sourceText: String
        switch o.source {
        case "starixs-oss", "starixs":
            sourceText = tr("将从国内官方镜像下载 \(sizeText)。", "\(sizeText) from Starixs mirror. ")
        case "github":
            sourceText = tr("将从 GitHub 下载 \(sizeText)。", "\(sizeText) from GitHub. ")
        default:
            sourceText = tr("将下载 \(sizeText)。", "\(sizeText) download. ")
        }
        // Keep "Update now" (button 0) as the native macOS blue primary button and bind
        // "Later" (button 1) to Escape; destructive restart/rollback prompts still use safeDefault=1.
        let safeDefault: Int? = nil
        let shouldPresent: () -> Bool = { [weak self] in
            guard let self else { return false }
            guard case .available(let current) = self.phase, current.version == o.version else { return false }
            return !automatic || self.canPresentAutomaticPrompt(for: o, includeQueued: false)
        }
        if o.isHotfix {
            presentConditionalAlert(
                tr("发现新版本 StarDive \(o.version)（当前 \(o.current)）", "StarDive \(o.version) is available (you have \(o.current))"),
                sourceText
                + tr("仅更新本机核心服务，无需重装应用或重新授权，几秒即可生效。", "Updates the local service only — no reinstall or permission re-prompt needed."),
                buttons: [tr("立即更新", "Update now"), tr("稍后", "Later"), tr("更新说明", "Release notes")],
                safeDefault: safeDefault,
                cancelButton: 1,
                shouldPresent: shouldPresent
            ) { [weak self] a in
                guard let self else { return }
                switch a {
                case .alertFirstButtonReturn:
                    self.clearPendingNotesReturn()
                    if case .waitForTask(let why) = UpdateCheck.installGate(taskRunning: self.taskRunning) {
                        self.tell(why, releases: nil)
                        return
                    }
                    self.state.updateNote = nil
                    self.dismissedPromptVersion = nil
                    self.progressPanelHiddenByUser = false
                    self.applyHotfix(o)
                case .alertThirdButtonReturn:
                    self.openReleaseNotesAndAwaitReturn(for: o, automatic: automatic)
                default:
                    self.clearPendingNotesReturn()
                    self.dismissedPromptVersion = o.version
                }
            }
            return
        }
        let editionNote = state.edition == .openSource
            ? tr("安装后将切换到需要锐识账号的官方版。要继续使用自有密钥或本地模型，请从源码重新构建。",
                 "The official release requires Raixis sign-in. Rebuild from source to keep using your own keys or local models.")
            : ""
        presentConditionalAlert(
            tr("发现新版本 StarDive \(o.version)（当前 \(o.current)）", "StarDive \(o.version) is available (you have \(o.current))"),
            sourceText
            + tr("支持断点续传，下载并验证签名后将提示重启安装。", "Supports resuming. StarDive verifies the signature and prompts to restart when ready. ")
            + editionNote,
            buttons: [tr("立即更新", "Update now"), tr("稍后", "Later"), tr("更新说明", "Release notes")],
            safeDefault: safeDefault,
            cancelButton: 1,
            shouldPresent: shouldPresent
        ) { [weak self] a in
            guard let self else { return }
            switch a {
            case .alertFirstButtonReturn:
                self.clearPendingNotesReturn()
                self.state.updateNote = nil
                self.dismissedPromptVersion = nil
                self.progressPanelHiddenByUser = false
                self.download(o)
            case .alertThirdButtonReturn:
                self.openReleaseNotesAndAwaitReturn(for: o, automatic: automatic)
            default:
                self.clearPendingNotesReturn()
                self.dismissedPromptVersion = o.version  // Later: stays in the menu as "Download StarDive X…"
            }
        }
    }

    func applyHotfix(_ o: UpdateCheck.Offer) {
        guard case .available(let current) = phase, current.version == o.version else { return }
        guard let r = runner() else { return fail(BrainLaunch.notInstalledMessage, releases: nil) }
        phase = .downloading(o, percent: 0)
        let shellVersion = self.current
        let patchRoot = self.patchRoot
        work.async { [weak self] in
            let outcome = r.applyHotfix(current: o.current, shellVersion: shellVersion, patchRoot: patchRoot) { done, total in
                let pct = Int(done * 100 / max(total, 1))
                DispatchQueue.main.async {
                    guard let self, case .downloading(let o2, let old) = self.phase, old != pct else { return }
                    self.phase = .downloading(o2, percent: pct)
                }
            }
            DispatchQueue.main.async {
                guard let self else { return }
                guard case .applied(let got) = outcome else {
                    self.phase = .idle
                    if case .failed(let why, let u) = outcome { self.fail(why, releases: u ?? o.releasesURL) }
                    else { self.fail(UpdateCheck.unreadable, releases: o.releasesURL) }
                    return
                }
                if case .waitForTask = UpdateCheck.installGate(taskRunning: self.taskRunning) {
                    self.phase = .idle
                    self.state.updateNote = tr("StarDive \(got.version) 核心更新已验证，将在当前任务结束后生效。",
                                               "StarDive \(got.version) quick update is verified and will activate after the current task.")
                    self.tell(self.state.updateNote ?? "", releases: nil)
                    return
                }
                self.phase = .installing
                self.detachSessionForRestart()
                let brain = self.state.brain
                self.work.async { [weak self] in
                    brain.stop()
                    DispatchQueue.main.async {
                        guard let self else { return }
                        self.phase = .idle
                        self.state.updateNote = tr("已更新到 StarDive \(got.version)。", "Updated to StarDive \(got.version).")
                        self.state.connect()
                    }
                }
            }
        }
    }

    func download(_ o: UpdateCheck.Offer) {
        guard case .available(let pending) = phase, pending.version == o.version else { return }
        guard let r = runner() else { return fail(BrainLaunch.notInstalledMessage, releases: nil) }
        phase = .downloading(o, percent: 0)
        let dir = installer.updatesDir.path, current = self.current, app = appURL, installer = self.installer
        work.async { [weak self] in
            let outcome = r.download(current: current, to: dir) { done, total in
                let pct = Int(done * 100 / max(total, 1))
                DispatchQueue.main.async {
                    guard let self, case .downloading(let o2, let old) = self.phase, old != pct else { return }
                    self.phase = .downloading(o2, percent: pct)
                }
            }
            guard case .downloaded(let got) = outcome, let path = got.path else {
                DispatchQueue.main.async {
                    self?.phase = .idle
                    if case .failed(let why, let u) = outcome { self?.fail(why, releases: u ?? o.releasesURL) }
                    else { self?.fail(UpdateCheck.unreadable, releases: o.releasesURL) }
                }
                return
            }
            DispatchQueue.main.async { [weak self] in
                self?.phase = .staging(got)
            }
            let staged: Result<UpdateInstaller.Staged, Error> = Result {
                try installer.stage(dmg: URL(fileURLWithPath: path), runningApp: app, expectedVersion: got.version,
                                    manifestTeamID: got.asset.teamID)
            }
            try? FileManager.default.removeItem(atPath: path)  // the DMG is not needed once staged
            DispatchQueue.main.async {
                guard let self else { return }
                switch staged {
                case .success(let s):
                    self.phase = .ready(got, s)
                    self.askToRestart(got, s)
                case .failure(let e):
                    self.phase = .idle
                    self.fail((e as? UpdateInstall.Failure)?.message ?? e.localizedDescription, releases: got.releasesURL)
                }
            }
        }
    }

    func askToRestart(_ o: UpdateCheck.Offer, _ s: UpdateInstaller.Staged) {
        var info = tr("StarDive \(o.version) 已下载并验证。应用将退出并重新打开。", "StarDive \(o.version) is downloaded and verified. StarDive quits and opens again.")
        if let note = s.note { info += "\n\n" + note }
        presentAlert(tr("重启并安装更新？", "Ready. Restart and install?"), info, buttons: [tr("重启", "Restart"), tr("稍后", "Later")], safeDefault: 1) { [weak self] a in
            guard let self, a == .alertFirstButtonReturn else { return }
            if case .waitForTask(let why) = UpdateCheck.installGate(taskRunning: self.taskRunning) {
                self.tell(why, releases: nil)
                return
            }
            self.install(s)
        }
    }

    /// Stop active audio/capture and detach the session before swapping the bundle
    /// off the main thread so `applicationWillTerminate` does not close it twice.
    private func detachSessionForRestart() {
        state.cancelLiveStart()
        if state.live { state.endLive(notify: false) }
        if state.listening { state.discardListening() }
        let session = state.session
        state.session = nil
        session?.close()
    }

    func install(_ s: UpdateInstaller.Staged) {
        guard phase != .installing, !state.recordingOrSaving else { return }
        guard !appURL.path.contains("/AppTranslocation/") else {
            return fail(tr("当前使用系统临时副本。请将 StarDive 移到应用程序文件夹，从那里打开后重试。", "Move StarDive to Applications, open it there and try again."), releases: nil)
        }
        phase = .installing
        detachSessionForRestart()
        let brain = state.brain
        let installer = self.installer
        let app = appURL
        work.async { [weak self] in
            brain.stop()
            let outcome: Result<Void, Error> = Result {
                _ = try installer.install(s, runningApp: app)
            }
            if case .failure = outcome {
                installer.cleanDownloads(runningApp: app)
            }
            DispatchQueue.main.async {
                guard let self else { return }
                switch outcome {
                case .success:
                    self.relaunch()
                case .failure(let error):
                    self.phase = .idle
                    self.state.connect()  // nothing changed: bring the session back
                    self.fail((error as? UpdateInstall.Failure)?.message ?? error.localizedDescription, releases: nil)
                }
            }
        }
    }

    static func relaunchArguments(pid: Int32, appPath: String) -> [String] {
        [
            "-c",
            "while kill -0 \"$1\" 2>/dev/null; do sleep 0.2; done; /usr/bin/open -n \"$2\"",
            "sh",
            String(pid),
            appPath,
        ]
    }

    /// Refresh LaunchServices and cold-open the replaced app once this process
    /// has exited, so the new build never meets this one's brain or shortcuts,
    /// then quit.
    func relaunch() {
        bundleRegistrar(appURL)
        if let relauncher { relauncher(); return }
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/sh")
        p.arguments = Self.relaunchArguments(pid: ProcessInfo.processInfo.processIdentifier, appPath: appURL.path)
        try? p.run()
        NSApp.terminate(nil)
    }

    // MARK: - Rollback

    func brainResult(ok: Bool) {
        let health = installer.recordBrain(ok: ok, version: current)
        syncState()
        if case .offerRollback = health {
            changed()
            DispatchQueue.main.async { self.askToRollback() }
        }
        guard let r = runner() else { return }
        let patchRoot = self.patchRoot
        let bundled = self.current
        work.async { [weak self] in
            guard let health = r.recordHotfixHealth(ok: ok, patchRoot: patchRoot),
                  health.status == "rolled_back" else { return }
            DispatchQueue.main.async {
                guard let self else { return }
                self.state.updateNote = tr("小版本更新未能正常启动，已自动回退到内置版本 \(bundled)。",
                                           "The quick update could not start and was reverted to \(bundled).")
                // When ok == true, boot.py already fell back and started the bundled brain cleanly;
                // only restart when the brain itself failed to start.
                if !ok && !self.taskRunning {
                    self.detachSessionForRestart()
                    let brain = self.state.brain
                    self.work.async { [weak self] in
                        brain.stop()
                        DispatchQueue.main.async { self?.state.connect() }
                    }
                }
            }
        }
    }

    func askToRollback() {
        guard let old = installer.rollbackVersion else { return }
        presentAlert(tr("返回 StarDive \(old)？", "Go back to StarDive \(old)?"),
                     tr("StarDive \(current) 的本机服务已连续两次无法启动。回退会恢复上个版本。", "The local service failed to start twice. Going back restores your previous version."),
                     buttons: [tr("返回 \(old)", "Go back to \(old)"), tr("保留 \(current)", "Keep \(current)")], safeDefault: 1) { [weak self] a in
            guard let self, a == .alertFirstButtonReturn else { return }
            if case .waitForTask(let why) = UpdateCheck.installGate(taskRunning: self.taskRunning) { return self.tell(why, releases: nil) }
            self.rollback()
        }
    }

    func rollback() {
        guard phase != .installing, !state.recordingOrSaving else { return }
        guard !appURL.path.contains("/AppTranslocation/") else {
            return fail(tr("当前使用系统临时副本。请将 StarDive 移到应用程序文件夹，从那里打开后重试。", "Move StarDive to Applications, open it there and try again."), releases: nil)
        }
        phase = .installing
        detachSessionForRestart()
        let brain = state.brain
        let installer = self.installer
        let app = appURL
        work.async { [weak self] in
            brain.stop()
            let outcome: Result<Void, Error> = Result {
                try installer.rollback(runningApp: app)
            }
            DispatchQueue.main.async {
                guard let self else { return }
                switch outcome {
                case .success:
                    self.relaunch()
                case .failure(let error):
                    self.phase = .idle
                    self.state.connect()
                    self.fail((error as? UpdateInstall.Failure)?.message ?? error.localizedDescription, releases: nil)
                }
            }
        }
    }

    // MARK: - Words

    func fail(_ words: String, releases: URL?) {
        let safeReleases = releases.flatMap { UpdateCheck.validatedURL($0.absoluteString) }
        presentAlert(tr("StarDive 更新失败", "StarDive could not update"), words, buttons: safeReleases == nil ? [tr("好", "OK")] : [tr("好", "OK"), tr("查看发布记录", "View releases")]) { response in
            if response == .alertSecondButtonReturn, let safeReleases {
                NSWorkspace.shared.open(safeReleases)
            }
        }
    }

    func tell(_ words: String, releases: URL?) {
        let safeReleases = releases.flatMap { UpdateCheck.validatedURL($0.absoluteString) }
        presentAlert(words, "", buttons: safeReleases == nil ? [tr("好", "OK")] : [tr("好", "OK"), tr("查看发布记录", "View releases")]) { response in
            if response == .alertSecondButtonReturn, let safeReleases {
                NSWorkspace.shared.open(safeReleases)
            }
        }
    }

    /// Configures an update dialog so an accessory menu-bar app's alert cannot be buried behind normal windows
    /// or stranded on another Space.
    static func configureAlertWindow(_ window: NSWindow) {
        window.level = .floating
        window.collectionBehavior.insert([.moveToActiveSpace, .fullScreenAuxiliary])
    }

    /// Schedules the modal alert on the main RunLoop outside `DispatchQueue.main` draining.
    /// Running `NSAlert.runModal()` synchronously inside `DispatchQueue.main.async` locks the serial main GCD queue
    /// for the lifetime of the modal loop, stalling every subsequent `DispatchQueue.main.async` callback (such as
    /// later update checks) if the dialog sits behind another window.
    func presentAlert(_ title: String, _ info: String, buttons: [String], safeDefault: Int? = nil,
                      cancelButton: Int? = nil,
                      completion: @escaping (NSApplication.ModalResponse) -> Void = { _ in }) {
        presentConditionalAlert(title, info, buttons: buttons, safeDefault: safeDefault, cancelButton: cancelButton, shouldPresent: nil, completion: completion)
    }

    private func presentConditionalAlert(_ title: String, _ info: String, buttons: [String], safeDefault: Int? = nil,
                                         cancelButton: Int? = nil,
                                         shouldPresent: (() -> Bool)?,
                                         completion: @escaping (NSApplication.ModalResponse) -> Void) {
        queuedAlertCount += 1
        CFRunLoopPerformBlock(CFRunLoopGetMain(), CFRunLoopMode.defaultMode.rawValue) { [weak self] in
            guard let self else { return }
            self.queuedAlertCount = max(0, self.queuedAlertCount - 1)
            if let shouldPresent, !shouldPresent() { return }
            if self.focusActiveAlert() { return }
            guard !self.isPresentingAlert else { return }
            self.isPresentingAlert = true
            let response: NSApplication.ModalResponse
            do {
                defer { self.isPresentingAlert = false }
                response = self.alertRunner?(title, info, buttons, safeDefault)
                    ?? self.runFloatingAlert(title, info, buttons: buttons, safeDefault: safeDefault, cancelButton: cancelButton)
            }
            completion(response)
        }
        CFRunLoopWakeUp(CFRunLoopGetMain())
    }

    private func syncProgressPanel() {
        guard alertRunner == nil, !Self.isRunningUnderTests else { return }
        switch phase {
        case .downloading(let offer, let percent):
            guard !progressPanelHiddenByUser else { return }
            let panel = ensureProgressPanel()
            let title = offer.isHotfix
                ? tr("正在快速更新 StarDive \(offer.version)…", "Updating StarDive \(offer.version)…")
                : tr("正在下载 StarDive \(offer.version)… \(percent)%", "Downloading StarDive \(offer.version)… \(percent)%")
            let detail = offer.isHotfix
                ? tr("正在下载并校验本机核心更新…", "Downloading and verifying the local update…")
                : tr("支持断点续传，下载并验证签名后将提示重启安装。", "Supports resuming; StarDive will prompt to restart once verified.")
            panel.update(title: title, detail: detail, percent: Double(percent), indeterminate: offer.isHotfix && percent == 0)
            if !panel.isVisible {
                panel.center()
                panel.orderFrontRegardless()
            }
        case .staging(let offer):
            guard !progressPanelHiddenByUser else { return }
            let panel = ensureProgressPanel()
            panel.update(
                title: tr("正在验证 StarDive \(offer.version)…", "Verifying StarDive \(offer.version)…"),
                detail: tr("正在校验安装包完整性与签名，请稍候。", "Verifying package integrity and code signature…"),
                percent: 100,
                indeterminate: true
            )
            if !panel.isVisible {
                panel.center()
                panel.orderFrontRegardless()
            }
        default:
            progressPanelHiddenByUser = false
            progressPanel?.orderOut(nil)
            progressPanel = nil
        }
    }

    private func ensureProgressPanel() -> UpdateProgressPanel {
        if let existing = progressPanel { return existing }
        let panel = UpdateProgressPanel { [weak self] in
            self?.progressPanelHiddenByUser = true
            self?.progressPanel?.orderOut(nil)
        }
        UpdateController.configureAlertWindow(panel)
        progressPanel = panel
        return panel
    }

    static func configureAlertButtons(_ alert: NSAlert, safeDefault: Int?, cancelButton: Int? = nil) {
        if let i = safeDefault, alert.buttons.indices.contains(i) {
            for b in alert.buttons { b.keyEquivalent = "" }
            alert.buttons[i].keyEquivalent = "\r"
            alert.window.initialFirstResponder = alert.buttons[i]
        } else if let first = alert.buttons.first {
            for b in alert.buttons { b.keyEquivalent = "" }
            first.keyEquivalent = "\r"
            if let c = cancelButton, c != 0, alert.buttons.indices.contains(c) {
                alert.buttons[c].keyEquivalent = "\u{1b}"
            }
        }
    }

    static func activateApp() {
        // On macOS 14+/26, a background app launched with `.prohibited` -> `.regular` must
        // explicitly force-activate so the native blue primary button renders active on the
        // very first frame instead of appearing gray until clicked.
        _ = NSRunningApplication.current.activate(
            options: [.activateAllWindows, NSApplication.ActivationOptions(rawValue: 1 << 1)]
        )
        NSApp.activate(ignoringOtherApps: true)
    }

    static func activateAlertWindow(_ window: NSWindow) {
        activateApp()
        window.orderFrontRegardless()
        window.makeKeyAndOrderFront(nil)
    }

    @discardableResult
    /// Runs a native floating `NSAlert`.
    /// - `safeDefault`: when set (e.g. destructive Restart / Go back dialogs), binds Return
    ///   and initial focus to that button so a stray keypress never restarts the app.
    /// - When `safeDefault` is `nil` (e.g. "Update available"), button 0 ("Update now")
    ///   remains the native macOS blue primary button and optional `cancelButton` binds Escape.
    func runFloatingAlert(_ title: String, _ info: String, buttons: [String], safeDefault: Int? = nil,
                          cancelButton: Int? = nil) -> NSApplication.ModalResponse {
        let a = NSAlert()
        a.icon = NSApp.applicationIconImage
        a.messageText = title
        a.informativeText = info
        for b in buttons { a.addButton(withTitle: b) }
        Self.configureAlertButtons(a, safeDefault: safeDefault, cancelButton: cancelButton)
        a.layout()
        Self.configureAlertWindow(a.window)
        activeAlertWindow = a.window
        defer { activeAlertWindow = nil }
        Self.activateApp()
        let alertWindow = a.window
        CFRunLoopPerformBlock(CFRunLoopGetMain(), CFRunLoopMode.commonModes.rawValue) { [weak alertWindow] in
            guard let alertWindow, alertWindow.isVisible else { return }
            Self.activateAlertWindow(alertWindow)
        }
        CFRunLoopWakeUp(CFRunLoopGetMain())
        return a.runModal()
    }
}

/// Compact floating progress window shown while an installer/hotfix downloads and verifies
/// so clicking "Update now" gives immediate visual feedback without blocking background work.
final class UpdateProgressPanel: NSPanel {
    let titleLabel = NSTextField(labelWithString: "")
    let detailLabel = NSTextField(wrappingLabelWithString: "")
    let indicator = NSProgressIndicator()
    private(set) var animatingIndeterminate = false
    private let onHide: () -> Void

    init(onHide: @escaping () -> Void) {
        self.onHide = onHide
        super.init(
            contentRect: NSRect(x: 0, y: 0, width: 380, height: 146),
            styleMask: [.titled, .utilityWindow],
            backing: .buffered,
            defer: false
        )
        title = tr("StarDive 更新", "StarDive Update")
        isFloatingPanel = true
        hidesOnDeactivate = false
        isReleasedWhenClosed = false

        let content = NSView(frame: NSRect(x: 0, y: 0, width: 380, height: 146))
        titleLabel.font = .systemFont(ofSize: 13.5, weight: .semibold)
        titleLabel.frame = NSRect(x: 20, y: 108, width: 340, height: 20)

        indicator.style = .bar
        indicator.isIndeterminate = false
        indicator.minValue = 0
        indicator.maxValue = 100
        indicator.frame = NSRect(x: 20, y: 82, width: 340, height: 16)

        detailLabel.font = .systemFont(ofSize: 11.5)
        detailLabel.textColor = .secondaryLabelColor
        detailLabel.maximumNumberOfLines = 2
        detailLabel.frame = NSRect(x: 20, y: 42, width: 340, height: 34)

        let hideButton = NSButton(title: tr("后台继续", "Hide"), target: self, action: #selector(hideClicked))
        hideButton.bezelStyle = .rounded
        hideButton.sizeToFit()
        hideButton.frame = NSRect(x: 360 - hideButton.frame.width, y: 10, width: hideButton.frame.width, height: 26)

        content.addSubview(titleLabel)
        content.addSubview(indicator)
        content.addSubview(detailLabel)
        content.addSubview(hideButton)
        contentView = content
    }

    @objc private func hideClicked() {
        onHide()
    }

    func update(title: String, detail: String, percent: Double, indeterminate: Bool) {
        titleLabel.stringValue = title
        detailLabel.stringValue = detail
        indicator.isIndeterminate = indeterminate
        if indeterminate {
            if !animatingIndeterminate {
                indicator.startAnimation(nil)
                animatingIndeterminate = true
            }
        } else {
            if animatingIndeterminate {
                indicator.stopAnimation(nil)
                animatingIndeterminate = false
            }
            indicator.doubleValue = max(0, min(100, percent))
        }
    }
}
