import AppKit
import CoreServices
import FreefallClient
import FreefallCore
import SwiftUI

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
    /// Version dismissed via "Later" / "Release notes" during this app run; reset on next launch.
    private(set) var dismissedPromptVersion: String?
    /// Whether this process has already initiated its automatic launch update check.
    private(set) var hasAttemptedLaunchCheck = false
    /// Currently visible update alert window, if any; clicking the menu item brings it back to front.
    weak var activeAlertWindow: NSWindow?
    /// Injectable modal runner for tests; production builds run a floating NSAlert on the main RunLoop.
    var alertRunner: ((String, String, [String], Int?) -> NSApplication.ModalResponse)?
    /// Injectable update check runner factory for offline unit tests.
    var runnerFactory: (() -> UpdateCheck.Runner?)?
    private var progressPanel: UpdateProgressPanel?
    private var progressPanelHiddenByUser = false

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
              activeAlertWindow?.isVisible != true,
              !isOnboardingActive(),
              UpdateCheck.shouldCheck(.daily, dailyOptIn: state.updateDaily, lastCheck: lastCheck) else { return }
        check(.daily)
    }

    /// Called when Agent Island opens from hidden/invitation or the app is reopened.
    /// Surfaces an already-detected un-dismissed update immediately (even during idle hands-free listening),
    /// or initiates the skipped launch check / overdue daily check without needing Settings.
    func islandOpened() {
        guard state.updateDaily,
              !isOnboardingActive(),
              !promptBusy,
              activeAlertWindow?.isVisible != true else { return }
        switch phase {
        case .available(let offer):
            guard canPresentAutomaticPrompt(for: offer) else { return }
            askToDownload(offer, automatic: true)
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

    func canPresentAutomaticPrompt(for offer: UpdateCheck.Offer) -> Bool {
        guard case .available(let current) = phase, current.version == offer.version,
              state.updateDaily,
              !isOnboardingActive(),
              !promptBusy,
              dismissedPromptVersion != offer.version,
              activeAlertWindow?.isVisible != true else { return false }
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
        NSApp.activate(ignoringOtherApps: true)
        window.orderFrontRegardless()
        window.makeKeyAndOrderFront(nil)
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
        let safeDefault: Int? = automatic ? 1 : nil
        let shouldPresent: () -> Bool = { [weak self] in
            guard let self else { return false }
            guard case .available(let current) = self.phase, current.version == o.version else { return false }
            return !automatic || self.canPresentAutomaticPrompt(for: o)
        }
        if o.isHotfix {
            presentConditionalAlert(
                tr("发现新版本 StarDive \(o.version)（当前 \(o.current)）", "StarDive \(o.version) is available (you have \(o.current))"),
                sourceText
                + tr("仅更新本机核心服务，无需重装应用或重新授权，几秒即可生效。", "Updates the local service only — no reinstall or permission re-prompt needed."),
                buttons: [tr("立即更新", "Update now"), tr("稍后", "Later"), tr("更新说明", "Release notes")],
                safeDefault: safeDefault,
                shouldPresent: shouldPresent
            ) { [weak self] a in
                guard let self else { return }
                switch a {
                case .alertFirstButtonReturn:
                    if case .waitForTask(let why) = UpdateCheck.installGate(taskRunning: self.taskRunning) {
                        self.tell(why, releases: nil)
                        return
                    }
                    self.state.updateNote = nil
                    self.dismissedPromptVersion = nil
                    self.progressPanelHiddenByUser = false
                    self.applyHotfix(o)
                case .alertThirdButtonReturn:
                    self.dismissedPromptVersion = o.version
                    if let u = o.notesURL.flatMap({ UpdateCheck.validatedURL($0.absoluteString) }) {
                        NSWorkspace.shared.open(u)
                    }
                default:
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
            shouldPresent: shouldPresent
        ) { [weak self] a in
            guard let self else { return }
            switch a {
            case .alertFirstButtonReturn:
                self.state.updateNote = nil
                self.dismissedPromptVersion = nil
                self.progressPanelHiddenByUser = false
                self.download(o)
            case .alertThirdButtonReturn:
                self.dismissedPromptVersion = o.version
                if let u = o.notesURL.flatMap({ UpdateCheck.validatedURL($0.absoluteString) }) {
                    NSWorkspace.shared.open(u)
                }
            default:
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
                      completion: @escaping (NSApplication.ModalResponse) -> Void = { _ in }) {
        presentConditionalAlert(title, info, buttons: buttons, safeDefault: safeDefault, shouldPresent: nil, completion: completion)
    }

    private func presentConditionalAlert(_ title: String, _ info: String, buttons: [String], safeDefault: Int? = nil,
                                         shouldPresent: (() -> Bool)?,
                                         completion: @escaping (NSApplication.ModalResponse) -> Void) {
        CFRunLoopPerformBlock(CFRunLoopGetMain(), CFRunLoopMode.defaultMode.rawValue) { [weak self] in
            guard let self else { return }
            if let shouldPresent, !shouldPresent() { return }
            if self.focusActiveAlert() { return }
            let response = self.alertRunner?(title, info, buttons, safeDefault)
                ?? self.runFloatingAlert(title, info, buttons: buttons, safeDefault: safeDefault)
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

    @discardableResult
    /// `safeDefault`: the index of the button that Return/Space presses on automatic
    /// prompts (e.g. Later / Keep), preventing stray keystrokes from triggering an
    /// update or restart while keeping button 0 ("Update now" / "Restart") visually
    /// highlighted in StarDive brand blue in both active and inactive states.
    func runFloatingAlert(_ title: String, _ info: String, buttons: [String], safeDefault: Int? = nil) -> NSApplication.ModalResponse {
        MainActor.assumeIsolated {
            NSApp.activate(ignoringOtherApps: true)
            let panel = UpdateAlertPanel(title: title, info: info, buttons: buttons, safeDefault: safeDefault)
            panel.center()
            activeAlertWindow = panel
            defer {
                panel.orderOut(nil)
                activeAlertWindow = nil
            }
            panel.makeKeyAndOrderFront(nil)
            return NSApp.runModal(for: panel)
        }
    }
}

/// StarDive-branded standalone floating update dialog matching Windows `update.html`.
/// Keeps button 0 ("立即更新" / "Update now") consistently rendered in StarDive brand blue
/// whether active or inactive (avoiding macOS NSAlert inactive-window graying and `safeDefault`
/// turning "稍后" blue), while routing Return/Space/Escape safely according to `safeDefault`.
final class UpdateAlertPanel: NSPanel, NSWindowDelegate {
    static let primaryButtonIndex = 0
    static let dialogWidth: CGFloat = 444
    static let minDialogHeight: CGFloat = 120
    static let maxDialogHeight: CGFloat = 420

    let buttonCount: Int
    let safeDefault: Int?
    private(set) var scrollsInfo = false
    private var finished = false

    var dismissResponse: NSApplication.ModalResponse {
        Self.dismissResponse
    }

    static var dismissResponse: NSApplication.ModalResponse {
        .cancel
    }

    static func modalResponse(forButtonIndex index: Int) -> NSApplication.ModalResponse {
        switch index {
        case 0: return .alertFirstButtonReturn
        case 1: return .alertSecondButtonReturn
        case 2: return .alertThirdButtonReturn
        default: return NSApplication.ModalResponse(rawValue: NSApplication.ModalResponse.alertFirstButtonReturn.rawValue + index)
        }
    }

    static func keyResponse(keyCode: UInt16, buttonCount: Int, safeDefault: Int?) -> NSApplication.ModalResponse? {
        guard buttonCount > 0 else { return nil }
        switch keyCode {
        case 53:  // Escape
            return dismissResponse
        case 36, 76:  // Return / Numpad Enter
            if let safe = safeDefault, safe >= 0, safe < buttonCount {
                return modalResponse(forButtonIndex: safe)
            }
            return modalResponse(forButtonIndex: 0)
        case 49:  // Space
            if let safe = safeDefault, safe >= 0, safe < buttonCount {
                return modalResponse(forButtonIndex: safe)
            }
            return nil
        default:
            return nil
        }
    }

    init(title: String, info: String, buttons: [String], safeDefault: Int?) {
        self.buttonCount = buttons.count
        self.safeDefault = safeDefault
        super.init(
            contentRect: NSRect(x: 0, y: 0, width: Self.dialogWidth, height: 220),
            styleMask: [.titled, .closable],
            backing: .buffered,
            defer: false
        )
        self.title = tr("StarDive 更新", "StarDive Update")
        isFloatingPanel = true
        hidesOnDeactivate = false
        isReleasedWhenClosed = false
        isMovableByWindowBackground = true
        backgroundColor = NSColor(Theme.Palette.surface)
        delegate = self
        UpdateController.configureAlertWindow(self)

        let choose: (Int) -> Void = { [weak self] index in
            self?.finish(with: Self.modalResponse(forButtonIndex: index))
        }
        let measureHost = NSHostingView(rootView: UpdateAlertView(
            title: title,
            info: info,
            buttons: buttons,
            safeDefault: safeDefault,
            scrollInfo: false,
            onChoose: choose
        ))
        measureHost.frame = NSRect(x: 0, y: 0, width: Self.dialogWidth, height: 220)
        measureHost.layoutSubtreeIfNeeded()
        let naturalHeight = ceil(measureHost.fittingSize.height)
        let needsScroll = naturalHeight > Self.maxDialogHeight
        scrollsInfo = needsScroll
        let height = max(Self.minDialogHeight, min(Self.maxDialogHeight, naturalHeight))

        let finalHost: NSHostingView<UpdateAlertView>
        if needsScroll {
            finalHost = NSHostingView(rootView: UpdateAlertView(
                title: title,
                info: info,
                buttons: buttons,
                safeDefault: safeDefault,
                scrollInfo: true,
                onChoose: choose
            ))
        } else {
            finalHost = measureHost
        }
        finalHost.frame = NSRect(x: 0, y: 0, width: Self.dialogWidth, height: height)
        contentView = finalHost
        setContentSize(NSSize(width: Self.dialogWidth, height: height))
    }

    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }

    override func sendEvent(_ event: NSEvent) {
        switch event.type {
        case .keyDown, .keyUp, .flagsChanged, .scrollWheel,
             .leftMouseDown, .leftMouseUp, .leftMouseDragged,
             .rightMouseDown, .rightMouseUp, .rightMouseDragged:
            if InjectedInput.isOurs(event.cgEvent) { return }
        default: break
        }
        super.sendEvent(event)
    }

    override func keyDown(with event: NSEvent) {
        let disallowed: NSEvent.ModifierFlags = [.command, .control, .option]
        if event.modifierFlags.intersection(disallowed).isEmpty,
           let response = Self.keyResponse(keyCode: event.keyCode, buttonCount: buttonCount, safeDefault: safeDefault) {
            finish(with: response)
            return
        }
        super.keyDown(with: event)
    }

    override func cancelOperation(_ sender: Any?) {
        finish(with: dismissResponse)
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        finish(with: dismissResponse)
        return false
    }

    private func finish(with response: NSApplication.ModalResponse) {
        guard !finished else { return }
        finished = true
        if NSApp.modalWindow === self {
            NSApp.stopModal(withCode: response)
        } else {
            orderOut(nil)
        }
    }
}

private struct UpdateAlertView: View {
    let title: String
    let info: String
    let buttons: [String]
    let safeDefault: Int?
    let scrollInfo: Bool
    let onChoose: (Int) -> Void
    @FocusState private var focusedButton: Int?

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 10) {
                Image(nsImage: NSApp.applicationIconImage)
                    .resizable()
                    .interpolation(.high)
                    .frame(width: 28, height: 28)
                    .clipShape(RoundedRectangle(cornerRadius: 6, style: .continuous))
                Text(title)
                    .font(.system(size: 15, weight: .semibold))
                    .foregroundStyle(Theme.Palette.ink)
                    .fixedSize(horizontal: false, vertical: true)
                Spacer(minLength: 0)
            }
            .padding(.horizontal, 20)
            .padding(.top, 18)
            .padding(.bottom, 13)

            Rectangle()
                .fill(Theme.Palette.hairline)
                .frame(height: 1)

            if !info.isEmpty {
                if scrollInfo {
                    ScrollView(.vertical) {
                        Text(info)
                            .font(.system(size: 13))
                            .foregroundStyle(Theme.Palette.ink2)
                            .lineSpacing(4.5)
                            .fixedSize(horizontal: false, vertical: true)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(.horizontal, 20)
                            .padding(.vertical, 15)
                    }
                    .frame(maxHeight: .infinity)
                } else {
                    Text(info)
                        .font(.system(size: 13))
                        .foregroundStyle(Theme.Palette.ink2)
                        .lineSpacing(4.5)
                        .fixedSize(horizontal: false, vertical: true)
                        .padding(.horizontal, 20)
                        .padding(.vertical, 15)
                }

                Rectangle()
                    .fill(Theme.Palette.hairline)
                    .frame(height: 1)
            }

            HStack(spacing: 8) {
                if buttons.count >= 3 {
                    UpdateAlertLinkButton(title: buttons[2]) { onChoose(2) }
                        .focused($focusedButton, equals: 2)
                }
                Spacer(minLength: 8)
                if buttons.count >= 2 {
                    UpdateAlertSecondaryButton(title: buttons[1]) { onChoose(1) }
                        .focused($focusedButton, equals: 1)
                }
                if !buttons.isEmpty {
                    UpdateAlertPrimaryButton(title: buttons[0]) { onChoose(0) }
                        .focused($focusedButton, equals: 0)
                }
            }
            .padding(.horizontal, 20)
            .padding(.top, 12)
            .padding(.bottom, 16)
        }
        .frame(width: UpdateAlertPanel.dialogWidth, alignment: .leading)
        .background(Theme.Palette.surface)
        .onAppear {
            if let safe = safeDefault, buttons.indices.contains(safe) {
                focusedButton = safe
            }
        }
    }
}

private struct UpdateAlertPrimaryButton: View {
    let title: String
    let action: () -> Void
    @State private var hovering = false

    var body: some View {
        Button(action: action) {
            Text(title)
                .font(.system(size: 13, weight: .semibold))
                .foregroundStyle(Color.white)
                .padding(.horizontal, 16)
                .padding(.vertical, 7)
                .background(
                    RoundedRectangle(cornerRadius: Theme.Radius.button, style: .continuous)
                        .fill(Theme.Palette.brand.opacity(hovering ? 0.9 : 1.0))
                )
        }
        .buttonStyle(.plain)
        .onHover { hovering = $0 }
    }
}

private struct UpdateAlertSecondaryButton: View {
    let title: String
    let action: () -> Void
    @State private var hovering = false

    var body: some View {
        Button(action: action) {
            Text(title)
                .font(.system(size: 13, weight: .medium))
                .foregroundStyle(Theme.Palette.ink)
                .padding(.horizontal, 14)
                .padding(.vertical, 7)
                .background(
                    RoundedRectangle(cornerRadius: Theme.Radius.button, style: .continuous)
                        .fill(hovering ? Theme.Palette.quiet : Theme.Palette.elevated)
                )
                .overlay(
                    RoundedRectangle(cornerRadius: Theme.Radius.button, style: .continuous)
                        .stroke(Theme.Palette.hairlineStrong, lineWidth: 1)
                )
        }
        .buttonStyle(.plain)
        .onHover { hovering = $0 }
    }
}

private struct UpdateAlertLinkButton: View {
    let title: String
    let action: () -> Void
    @State private var hovering = false

    var body: some View {
        Button(action: action) {
            Text(title)
                .font(.system(size: 13, weight: .medium))
                .foregroundStyle(Theme.Palette.accent)
                .underline(hovering)
                .padding(.horizontal, 4)
                .padding(.vertical, 4)
        }
        .buttonStyle(.plain)
        .onHover { hovering = $0 }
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
