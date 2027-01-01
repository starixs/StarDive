import AppKit
import Foundation
@testable import FreefallClient
@testable import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

/// A default install makes no update request: the daily check is off until
/// turned on, and with it off the daily tick never starts a check.
@MainActor
@Test func dailyUpdateCheckIsOffByDefaultAndTickDoesNothing() {
    let suite = "com.starixs.StarDive.update-default-tests"
    guard let store = UserDefaults(suiteName: suite) else { return }
    store.removePersistentDomain(forName: suite)
    defer { store.removePersistentDomain(forName: suite) }
    let state = AppState(store: store)
    #expect(!state.updateDaily)
    let u = UpdateController(state: state, appURL: URL(fileURLWithPath: "/nonexistent/StarDive.app"), current: "0.2.0")
    u.dailyTick()
    #expect(u.phase == .idle)
    #expect(store.object(forKey: "updateLastCheck") == nil)  // nothing was asked

    state.updateDaily = true
    #expect(store.bool(forKey: "updateDailyCheck"))
    #expect(AppState(store: store).updateDaily)
    // Checked within the last day: the tick still waits.
    store.set(Date(), forKey: "updateLastCheck")
    u.dailyTick()
    #expect(u.phase == .idle)
}

@MainActor
@Test func updateMenuFollowsThePhase() {
    let suite = "com.starixs.StarDive.update-menu-tests"
    guard let store = UserDefaults(suiteName: suite) else { return }
    store.removePersistentDomain(forName: suite)
    defer { store.removePersistentDomain(forName: suite) }
    let u = UpdateController(state: AppState(store: store), appURL: URL(fileURLWithPath: "/nonexistent/StarDive.app"),
                             current: "0.2.0")
    #expect(u.menuTitle == tr("检查更新…", "Check for Updates…") && u.menuEnabled)
}

@MainActor
@Test func installGateAllowsRestingAndPausedConnectedSessions() {
    let suite = "com.starixs.StarDive.update-gate-resting-tests"
    guard let store = UserDefaults(suiteName: suite) else { return }
    store.removePersistentDomain(forName: suite)
    defer { store.removePersistentDomain(forName: suite) }
    let state = AppState(store: store)
    state.tasks = []  // never the history.json of the Mac running the tests
    let u = UpdateController(state: state, appURL: URL(fileURLWithPath: "/nonexistent/StarDive.app"), current: "0.2.0")

    state.status = .connected
    for resting in [BuddyState.idle, .listening, .paused, .done, .error] {
        state.label = resting
        #expect(!u.taskRunning)
        #expect(UpdateCheck.installGate(taskRunning: u.taskRunning) == .ready)
    }

    // Disconnected after a brain failure (e.g. rollback): a stale active label must not block.
    state.status = .unreachable("brain exited")
    state.label = .working
    #expect(!u.taskRunning)
    #expect(UpdateCheck.installGate(taskRunning: u.taskRunning) == .ready)
}

@MainActor
@Test func installGateWaitsForActiveTasksAndOpenMicrophone() {
    let suite = "com.starixs.StarDive.update-gate-active-tests"
    guard let store = UserDefaults(suiteName: suite) else { return }
    store.removePersistentDomain(forName: suite)
    defer { store.removePersistentDomain(forName: suite) }
    let state = AppState(store: store)
    state.tasks = []  // never the history.json of the Mac running the tests
    let u = UpdateController(state: state, appURL: URL(fileURLWithPath: "/nonexistent/StarDive.app"), current: "0.2.0")

    state.status = .connected
    for busy in [BuddyState.thinking, .working, .waiting] {
        state.label = busy
        #expect(u.taskRunning)
        #expect(UpdateCheck.installGate(taskRunning: u.taskRunning) == .waitForTask(UpdateCheck.stopTaskFirst))
    }

    state.label = .listening
    state.listening = true
    #expect(u.taskRunning)
    state.listening = false

    state.live = true
    #expect(u.taskRunning)
    state.live = false

    state.brainSession = "s_now"
    state.tasks = [TaskRecord(id: "t1", run: "s_now/1", title: "Open mail", state: "active", started: Date(), mode: "background")]
    #expect(u.taskRunning)
}

/// A task an earlier brain session left "active" (the app or the brain quit
/// mid-task) never finishes: it must not block Restart for good.
@MainActor
@Test func installGateIgnoresAnUnfinishedTaskOfAnEarlierSession() throws {
    let suite = "com.starixs.StarDive.update-gate-stale-tests"
    let (state, u) = try #require(restingUpdate(suite))
    defer { UserDefaults(suiteName: suite)?.removePersistentDomain(forName: suite) }
    state.status = .connected
    state.label = .listening
    state.brainSession = "s_now"
    state.tasks = [
        TaskRecord(id: "old", run: "s_before/3", title: "Open mail", state: "active", started: Date(), mode: "background"),
        TaskRecord(id: "older", run: nil, title: "Open notes", state: "active", started: Date(), mode: "background"),
    ]
    #expect(!u.taskRunning)
    // This session's task still counts, while connected.
    state.tasks.append(TaskRecord(id: "t1", run: "s_now/1", title: "Find a file", state: "active", started: Date(), mode: "background"))
    #expect(u.taskRunning)
    // A brain that exited runs no task: rollback goes through.
    state.status = .unreachable("brain exited")
    state.label = .working
    #expect(!u.taskRunning)
}

/// An idle label is not enough: a restart cuts short a confirmation still on
/// screen, a batch still queued or running and a key still held, whatever the
/// brain's label says or whether the brain is still connected.
@MainActor
private func restingUpdate(_ suite: String) -> (AppState, UpdateController)? {
    guard let store = UserDefaults(suiteName: suite) else { return nil }
    store.removePersistentDomain(forName: suite)
    let state = AppState(store: store)
    state.tasks = []  // never the history.json of the Mac running the tests
    let u = UpdateController(state: state, appURL: URL(fileURLWithPath: "/nonexistent/StarDive.app"), current: "0.2.0")
    return (state, u)
}

/// Every resting state #1179 lets Restart through: connected and Listening
/// or Paused, and disconnected.
private let restingStates: [(ConnectionStatus, BuddyState)] = [
    (.connected, .listening), (.connected, .paused), (.unreachable("brain exited"), .working),
]

@MainActor
@Test func installGateWaitsForAConfirmationOnScreen() throws {
    let suite = "com.starixs.StarDive.update-gate-confirm-tests"
    let (state, u) = try #require(restingUpdate(suite))
    defer { UserDefaults(suiteName: suite)?.removePersistentDomain(forName: suite) }
    // Stop (Paused) or a dropped brain leaves the pill up until it is answered or times out.
    state.overlay.model.requestConfirm(id: "k1", summary: "Send the email", countdown: 60)
    for (status, label) in restingStates {
        state.status = status
        state.label = label
        #expect(u.taskRunning)
        #expect(UpdateCheck.installGate(taskRunning: u.taskRunning) == .waitForTask(UpdateCheck.stopTaskFirst))
    }
    state.overlay.model.answerConfirm(false)
    state.status = .connected
    state.label = .listening
    #expect(!u.taskRunning)
}

@MainActor
@Test func installGateWaitsForAQueuedOrRunningBatch() throws {
    let suite = "com.starixs.StarDive.update-gate-batch-tests"
    let (state, u) = try #require(restingUpdate(suite))
    defer { UserDefaults(suiteName: suite)?.removePersistentDomain(forName: suite) }
    var cfg = SessionConfig()
    cfg.mode = .drive
    cfg.recordInputOnly = true  // nothing can reach the OS
    let s = ClientSession(config: cfg)
    state.session = s
    let cmd = WireCommand(cmdID: "c1", line: "click 900 500", frameSeq: 1, mode: "drive")
    for (status, label) in restingStates {
        state.status = status
        state.label = label
        s.queue = [cmd]  // queued
        #expect(u.taskRunning)
        s.queue = []
        s.inFlight = cmd  // running
        #expect(u.taskRunning)
        #expect(UpdateCheck.installGate(taskRunning: u.taskRunning) == .waitForTask(UpdateCheck.stopTaskFirst))
        s.inFlight = nil
        #expect(!u.taskRunning)
    }
    // A request typed while the brain (re)connects is sent once it is up.
    state.status = .connecting
    state.pendingText = [PendingText(text: "Open mail")]
    #expect(u.taskRunning)
    state.stop()  // Stop drops it, and Restart goes through
    #expect(!u.taskRunning)
}

@MainActor
@Test func installGateWaitsForAHeldKey() throws {
    let suite = "com.starixs.StarDive.update-gate-held-tests"
    let (state, u) = try #require(restingUpdate(suite))
    defer { UserDefaults(suiteName: suite)?.removePersistentDomain(forName: suite) }
    var cfg = SessionConfig()
    cfg.mode = .drive
    cfg.recordInputOnly = true  // a recording poster: the key goes down nowhere
    let s = ClientSession(config: cfg)
    state.session = s
    #expect(s.executor.execute(.hold(key: "shift"), mapping: nil).ok)
    for (status, label) in restingStates {
        state.status = status
        state.label = label
        #expect(u.taskRunning)
        #expect(UpdateCheck.installGate(taskRunning: u.taskRunning) == .waitForTask(UpdateCheck.stopTaskFirst))
    }
    state.stop()  // Stop releases it, and Restart goes through
    #expect(s.executor.held.isEmpty)
    #expect(!u.taskRunning)
}

@MainActor
@Test func updateAlertWindowFloatsOnActiveSpace() {
    _ = NSApplication.shared
    let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 320, height: 140),
                          styleMask: [.titled], backing: .buffered, defer: false)
    window.isReleasedWhenClosed = false
    UpdateController.configureAlertWindow(window)
    #expect(window.level == .floating)
    #expect(window.collectionBehavior.contains(.moveToActiveSpace))
    #expect(window.collectionBehavior.contains(.fullScreenAuxiliary))
}

@MainActor
@Test func menuActionFocusesActiveAlertWithoutStartingAnotherCheck() throws {
    let suite = "com.starixs.StarDive.update-focus-alert-tests"
    let (state, u) = try #require(restingUpdate(suite))
    defer { UserDefaults(suiteName: suite)?.removePersistentDomain(forName: suite) }
    _ = NSApplication.shared
    let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 320, height: 140),
                          styleMask: [.titled], backing: .buffered, defer: false)
    window.isReleasedWhenClosed = false
    window.orderFront(nil)
    defer { window.orderOut(nil) }
    u.activeAlertWindow = window
    #expect(u.focusActiveAlert())
    u.menuAction()
    #expect(u.phase == .idle)
    #expect(state.defaults.object(forKey: "updateLastCheck") == nil)
}

@MainActor
@Test(arguments: ["recovered", "removed", "replaced", "unchanged", "beforeShow", "twice", "newerShell",
                  "targetBeforeShow", "differentTarget"])
func rollbackRechecksTheOfferedVersionWhenTheUserAnswers(_ change: String) throws {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("rollback-\(UUID())")
    defer { try? FileManager.default.removeItem(at: root) }
    let suite = "com.starixs.StarDive.rollback.\(UUID())"
    let store = try #require(UserDefaults(suiteName: suite))
    defer { store.removePersistentDomain(forName: suite) }
    let state = AppState(store: store)
    state.tasks = []
    let installer = UpdateInstaller(profile: root)
    try FileManager.default.createDirectory(at: installer.previousApp, withIntermediateDirectories: true)
    // A stale acceptance must not even reach the install-location check.
    // This fixture cannot replace an application or launch the installer.
    let app = root.appendingPathComponent("AppTranslocation/StarDive.app")
    var pending = UpdateInstall.State(fromVersion: "0.1.0", toVersion: "0.2.0",
                                      appPath: app.path, previousPath: installer.previousApp.path)
    pending.brainFailures = UpdateInstall.failuresBeforeRollback
    try installer.save(pending)
    let current = change == "newerShell" ? "0.3.0" : "0.2.0"
    let controller = UpdateController(state: state, appURL: app, current: current, installer: installer)
    #expect(installer.rollbackVersion == "0.1.0")
    #expect(state.updateRollbackVersion == (change == "newerShell" ? nil : "0.1.0"))
    var prompts = 0
    controller.alertRunner = { _, _, _, safeDefault in
        prompts += 1
        if prompts == 1 {
            #expect(safeDefault == 1)
            switch change {
            case "recovered":
                #expect(installer.recordBrain(ok: true, version: "0.2.0") == .confirmed)
            case "removed":
                try? FileManager.default.removeItem(at: installer.previousApp)
            case "differentTarget":
                var other = pending
                other.toVersion = "0.3.0"
                try? installer.save(other)
            case "replaced":
                var other = pending
                other.fromVersion = "0.0.9"
                try? installer.save(other)
            default:
                break
            }
            return .alertFirstButtonReturn
        }
        return .alertSecondButtonReturn
    }
    controller.rollbackAction()
    if change == "beforeShow" {
        #expect(installer.recordBrain(ok: true, version: "0.2.0") == .confirmed)
    } else if change == "targetBeforeShow" {
        pending.toVersion = "0.3.0"
        try installer.save(pending)
    } else if change == "twice" {
        controller.rollbackAction()
    }
    // Drain the question and any follow-up error without depending on a wall-clock sleep.
    var drained = false
    CFRunLoopPerformBlock(CFRunLoopGetMain(), CFRunLoopMode.defaultMode.rawValue) {
        CFRunLoopPerformBlock(CFRunLoopGetMain(), CFRunLoopMode.defaultMode.rawValue) { drained = true }
        CFRunLoopWakeUp(CFRunLoopGetMain())
    }
    let limit = Date(timeIntervalSinceNow: 2)
    while !drained && Date() < limit {
        RunLoop.main.run(mode: .default, before: limit)
    }
    let unchanged = change == "unchanged" || change == "twice"
    let wrongShell = ["newerShell", "targetBeforeShow", "differentTarget"].contains(change)
    let expected = unchanged || wrongShell ? "0.1.0" : (change == "replaced" ? "0.0.9" : nil)
    #expect(installer.rollbackVersion == expected)
    if wrongShell {
        controller.syncState()
        #expect(state.updateRollbackVersion == nil)
    }
    // Only an unchanged offer reaches the translocation error.
    let skipped = ["beforeShow", "newerShell", "targetBeforeShow"].contains(change)
    let expectedPrompts = skipped ? 0 : (unchanged ? 2 : 1)
    #expect(drained)
    #expect(prompts == expectedPrompts)
    #expect(controller.phase == .idle)
}

@MainActor
@Test func tellAlertSchedulesOutsideMainQueueWithoutBlocking() throws {
    let suite = "com.starixs.StarDive.update-tell-tests"
    let (_, u) = try #require(restingUpdate(suite))
    defer { UserDefaults(suiteName: suite)?.removePersistentDomain(forName: suite) }
    var presented: [(String, [String])] = []
    u.alertRunner = { title, _, buttons, _ in
        presented.append((title, buttons))
        return .alertFirstButtonReturn
    }
    u.tell("StarDive 0.0.2 is up to date.", releases: nil)
    #expect(presented.isEmpty)
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.1))
    #expect(presented.count == 1)
    #expect(presented[0].0 == "StarDive 0.0.2 is up to date.")
    #expect(presented[0].1 == [tr("好", "OK")])
}

@MainActor
@Test func installRunsOffMainThreadDetachesSessionAndRelaunchesOnMain() async throws {
    final class ThreadCheckingSigner: UpdateInstall.SignatureChecking, @unchecked Sendable {
        var sawBackgroundThread = false
        var calls = 0
        func runningSignature(of bundle: URL) -> UpdateInstall.Signature {
            calls += 1
            if !Thread.isMainThread { sawBackgroundThread = true }
            return UpdateInstall.Signature(valid: true, teamID: nil, adhoc: true)
        }
        func signature(of bundle: URL, team: String?) -> UpdateInstall.Signature {
            calls += 1
            if !Thread.isMainThread { sawBackgroundThread = true }
            return UpdateInstall.Signature(valid: true, teamID: nil, adhoc: true)
        }
    }

    let root = FileManager.default.temporaryDirectory.appendingPathComponent("ff-update-ctrl-\(UUID().uuidString.prefix(8))")
    defer { try? FileManager.default.removeItem(at: root) }
    let apps = root.appendingPathComponent("Applications")
    let profile = root.appendingPathComponent("profile")
    let running = apps.appendingPathComponent("StarDive.app")
    let stagedURL = UpdateInstaller.stagedApp(next: running)

    func makeBundle(at url: URL, version: String) throws {
        try FileManager.default.createDirectory(at: url.appendingPathComponent("Contents/MacOS"), withIntermediateDirectories: true)
        let plist: [String: Any] = ["CFBundleIdentifier": "com.starixs.StarDive",
                                    "CFBundleShortVersionString": version,
                                    "CFBundleExecutable": "StarDive",
                                    "CFBundlePackageType": "APPL"]
        try PropertyListSerialization.data(fromPropertyList: plist, format: .xml, options: 0)
            .write(to: url.appendingPathComponent("Contents/Info.plist"))
    }
    try makeBundle(at: running, version: "0.2.0")
    try makeBundle(at: stagedURL, version: "0.3.0")

    let suite = "com.starixs.StarDive.update-install-async-tests"
    guard let store = UserDefaults(suiteName: suite) else { return }
    store.removePersistentDomain(forName: suite)
    defer { store.removePersistentDomain(forName: suite) }

    let state = AppState(store: store)
    var cfg = SessionConfig()
    cfg.mode = .drive
    cfg.recordInputOnly = true
    state.session = ClientSession(config: cfg)

    let signer = ThreadCheckingSigner()
    let installer = UpdateInstaller(profile: profile, signatures: signer)
    let u = UpdateController(state: state, appURL: running, current: "0.2.0", installer: installer)
    u.bundleRegistrar = { _ in }

    let relaunchedOnMain = await withCheckedContinuation { (cont: CheckedContinuation<Bool, Never>) in
        u.relauncher = { cont.resume(returning: Thread.isMainThread) }
        let staged = UpdateInstaller.Staged(app: stagedURL, version: "0.3.0", note: nil, manifestTeamID: nil)
        u.install(staged)
        // Immediately transitions to .installing and detaches session without waiting on the main thread.
        #expect(u.phase == .installing)
        #expect(!u.menuEnabled)
        #expect(!state.updateMenuEnabled)
        #expect(state.updateActionTitle == tr("正在安装…", "Installing…"))
        #expect(state.session == nil)
    }

    #expect(relaunchedOnMain)
    #expect(signer.sawBackgroundThread)
    #expect(signer.calls == 2)
    #expect(UpdateInstaller.bundleInfo(running).version == "0.3.0")
}

@MainActor
@Test func settingsUpdateStateSyncsWithUpdateControllerAndTriggersCheck() throws {
    let suite = "com.starixs.StarDive.update-settings-state-tests"
    guard let store = UserDefaults(suiteName: suite) else { return }
    store.removePersistentDomain(forName: suite)
    defer { store.removePersistentDomain(forName: suite) }

    let state = AppState(store: store)
    #expect(state.updateActionTitle == tr("检查更新…", "Check for Updates…"))
    #expect(state.updateMenuEnabled)
    #expect(state.updateRollbackVersion == nil)

    let root = FileManager.default.temporaryDirectory.appendingPathComponent("ff-update-settings-\(UUID().uuidString.prefix(8))")
    defer { try? FileManager.default.removeItem(at: root) }
    let profile = root.appendingPathComponent("profile")
    let prev = profile.appendingPathComponent("StarDive-previous.app")
    try FileManager.default.createDirectory(at: prev.appendingPathComponent("Contents/MacOS"), withIntermediateDirectories: true)
    let plist: [String: Any] = ["CFBundleIdentifier": "com.starixs.StarDive",
                                "CFBundleShortVersionString": "0.0.18",
                                "CFBundleExecutable": "StarDive",
                                "CFBundlePackageType": "APPL"]
    try PropertyListSerialization.data(fromPropertyList: plist, format: .xml, options: 0)
        .write(to: prev.appendingPathComponent("Contents/Info.plist"))
    var updateState = UpdateInstall.State(fromVersion: "0.0.18", toVersion: "0.0.19",
                                          appPath: root.appendingPathComponent("StarDive.app").path,
                                          previousPath: prev.path)
    updateState.brainFailures = UpdateInstall.failuresBeforeRollback
    try JSONEncoder().encode(updateState).write(to: profile.appendingPathComponent("update-state.json"))

    let installer = UpdateInstaller(profile: profile)
    let u = UpdateController(state: state, appURL: root.appendingPathComponent("StarDive.app"),
                             current: "0.0.19", installer: installer)
    #expect(state.updateActionTitle == tr("检查更新…", "Check for Updates…"))
    #expect(state.updateMenuEnabled)
    #expect(state.updateRollbackVersion == "0.0.18")

    var presented = false
    u.alertRunner = { _, _, _, _ in
        presented = true
        return .alertFirstButtonReturn
    }
    state.checkForUpdates = { [weak u] in u?.menuAction() }
    state.settingsPane = .general
    state.checkForUpdates()
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.1))
    #expect(presented)
    #expect(state.settingsPane == .general)
}

@MainActor
@Test func settingsStartupAndAboutRenderExplicitCheckForUpdatesControls() throws {
    _ = NSApplication.shared
    let suite = "com.starixs.StarDive.update-settings-render-tests"
    guard let store = UserDefaults(suiteName: suite) else { return }
    store.removePersistentDomain(forName: suite)
    defer { store.removePersistentDomain(forName: suite) }

    let state = AppState(store: store)
    state.updateNote = tr("发现新版本 0.0.22", "StarDive 0.0.22 is available")
    state.updateRollbackVersion = "0.0.18"
    let settings = SettingsView(state: state)

    let startupRenderer = ImageRenderer(content: settings.startupSection.frame(width: 560).environment(\.onboardingStatic, true))
    #expect(startupRenderer.cgImage != nil)

    let aboutRenderer = ImageRenderer(content: settings.about.frame(width: 560).environment(\.onboardingStatic, true))
    #expect(aboutRenderer.cgImage != nil)

    // Verify busy state renders cleanly when checking/downloading.
    state.updateMenuTitle = tr("正在检查更新…", "Checking for Updates…")
    state.updateMenuEnabled = false
    let busyStartup = ImageRenderer(content: settings.startupSection.frame(width: 560).environment(\.onboardingStatic, true))
    #expect(busyStartup.cgImage != nil)
    let busyAbout = ImageRenderer(content: settings.about.frame(width: 560).environment(\.onboardingStatic, true))
    #expect(busyAbout.cgImage != nil)
}

@MainActor
@Test func updateRelaunchRegistersBundleAndColdOpensNewInstance() throws {
    let args = UpdateController.relaunchArguments(pid: 4242, appPath: "/Applications/StarDive.app")
    #expect(args.count == 5)
    #expect(args[0] == "-c")
    #expect(args[1].contains("/usr/bin/open -n \"$2\""))
    #expect(args[3] == "4242")
    #expect(args[4] == "/Applications/StarDive.app")

    let appURL = URL(fileURLWithPath: "/Applications/StarDive.app")
    #expect(UpdateController.shouldRegisterBundle(
        url: appURL,
        hostBundleURL: appURL,
        processName: "StarDive",
        environment: [:]
    ))
    // Never register from Swift Testing / XCTest / CLI hosts or skip-guarded runs.
    #expect(!UpdateController.shouldRegisterBundle(
        url: appURL,
        hostBundleURL: URL(fileURLWithPath: "/Library/Developer/CommandLineTools/usr/bin"),
        processName: "swiftpm-testing-helper",
        environment: [:]
    ))
    #expect(!UpdateController.shouldRegisterBundle(
        url: appURL,
        hostBundleURL: appURL,
        processName: "swiftpm-testing-helper",
        environment: [:]
    ))
    #expect(!UpdateController.shouldRegisterBundle(
        url: appURL,
        hostBundleURL: appURL,
        processName: "StarDive",
        environment: ["XCTestConfigurationFilePath": "/tmp/test.xctestconfiguration"]
    ))
    #expect(!UpdateController.shouldRegisterBundle(
        url: appURL,
        hostBundleURL: appURL,
        processName: "StarDive",
        environment: ["XCTestBundlePath": "/tmp/Tests.xctest"]
    ))
    #expect(!UpdateController.shouldRegisterBundle(
        url: appURL,
        hostBundleURL: appURL,
        processName: "StarDive",
        environment: [AppInstallGuard.skipEnvKey: "1"]
    ))
    #expect(!UpdateController.shouldRegisterBundle(
        url: URL(fileURLWithPath: "/usr/local/bin/StarDive"),
        hostBundleURL: appURL,
        processName: "StarDive",
        environment: [:]
    ))

    let suite = "com.starixs.StarDive.update-relaunch-register-tests"
    guard let store = UserDefaults(suiteName: suite) else { return }
    store.removePersistentDomain(forName: suite)
    defer { store.removePersistentDomain(forName: suite) }

    let u = UpdateController(state: AppState(store: store), appURL: appURL, current: "0.0.27")
    var events: [String] = []
    u.bundleRegistrar = { url in events.append("register:\(url.path)") }
    u.relauncher = { events.append("relaunch") }
    u.relaunch()
    #expect(events == ["register:/Applications/StarDive.app", "relaunch"])
}

@MainActor
@Test func moveToApplicationsReplacesExistingBundleDirectlyWithoutExtraCopies() throws {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("ff-install-replace-\(UUID().uuidString.prefix(8))")
    defer { try? FileManager.default.removeItem(at: root) }
    let apps = root.appendingPathComponent("Applications")
    let dmgV1 = root.appendingPathComponent("v1/StarDive.app")
    let dmgV2 = root.appendingPathComponent("v2/StarDive.app")
    let target = apps.appendingPathComponent("StarDive.app")

    func makeBundle(at url: URL, version: String) throws {
        try FileManager.default.createDirectory(at: url.appendingPathComponent("Contents/MacOS"), withIntermediateDirectories: true)
        let plist: [String: Any] = ["CFBundleIdentifier": "com.starixs.StarDive",
                                    "CFBundleShortVersionString": version,
                                    "CFBundleExecutable": "StarDive",
                                    "CFBundlePackageType": "APPL"]
        try PropertyListSerialization.data(fromPropertyList: plist, format: .xml, options: 0)
            .write(to: url.appendingPathComponent("Contents/Info.plist"))
    }
    func setQuarantine(_ path: String) throws {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/xattr")
        p.arguments = ["-w", "com.apple.quarantine", "0081;00000000;Safari;", path]
        try p.run()
        p.waitUntilExit()
        try #require(p.terminationStatus == 0)
    }
    func hasQuarantine(_ path: String) -> Bool {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/xattr")
        p.arguments = ["-p", "com.apple.quarantine", path]
        p.standardOutput = FileHandle.nullDevice
        p.standardError = FileHandle.nullDevice
        try? p.run()
        p.waitUntilExit()
        return p.terminationStatus == 0
    }
    try makeBundle(at: dmgV1, version: "0.0.26")
    try makeBundle(at: dmgV2, version: "0.0.27")

    // Fresh install
    try AppInstallLifecycle.installStagedBundle(from: dmgV1, to: target)
    #expect(UpdateInstaller.bundleInfo(target).version == "0.0.26")
    #expect(try FileManager.default.contentsOfDirectory(atPath: apps.path) == ["StarDive.app"])

    // Replace existing quarantined bundle directly without restoring old quarantine or leaving copies
    try setQuarantine(target.path)
    #expect(hasQuarantine(target.path))
    try AppInstallLifecycle.installStagedBundle(from: dmgV2, to: target)
    #expect(UpdateInstaller.bundleInfo(target).version == "0.0.27")
    #expect(!hasQuarantine(target.path))
    #expect(try FileManager.default.contentsOfDirectory(atPath: apps.path) == ["StarDive.app"])

    // Copy failure preserves existing installed bundle and leaves no staging directory
    #expect(throws: Error.self) {
        try AppInstallLifecycle.installStagedBundle(from: root.appendingPathComponent("missing/StarDive.app"), to: target)
    }
    #expect(UpdateInstaller.bundleInfo(target).version == "0.0.27")
    #expect(try FileManager.default.contentsOfDirectory(atPath: apps.path) == ["StarDive.app"])

    // Replace a dangling/broken symlink cleanly at target
    try FileManager.default.removeItem(at: target)
    try FileManager.default.createSymbolicLink(at: target, withDestinationURL: root.appendingPathComponent("nonexistent/Old.app"))
    try AppInstallLifecycle.installStagedBundle(from: dmgV2, to: target)
    #expect(UpdateInstaller.bundleInfo(target).version == "0.0.27")
    #expect(try FileManager.default.contentsOfDirectory(atPath: apps.path) == ["StarDive.app"])
}
