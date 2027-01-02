import AppKit
import Foundation
@testable import FreefallClient
@testable import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

/// Automatic update checking is on by default so launching StarDive detects
/// newer signed releases, while respecting an explicit user opt-out.
@MainActor
@Test func autoUpdateCheckIsOnByDefaultAndRespectsExplicitOptOut() {
    let suite = "com.starixs.StarDive.update-default-tests"
    guard let store = UserDefaults(suiteName: suite) else { return }
    store.removePersistentDomain(forName: suite)
    defer { store.removePersistentDomain(forName: suite) }
    let state = AppState(store: store)
    #expect(state.updateDaily)

    state.updateDaily = false
    #expect(store.object(forKey: "updateDailyCheck") as? Bool == false)
    #expect(!AppState(store: store).updateDaily)

    let u = UpdateController(state: state, appURL: URL(fileURLWithPath: "/nonexistent/StarDive.app"), current: "0.2.0")
    u.launchTick()
    u.dailyTick()
    #expect(u.phase == .idle)
    #expect(store.object(forKey: "updateLastCheck") == nil)  // nothing was asked when opted out

    state.updateDaily = true
    #expect(store.bool(forKey: "updateDailyCheck"))
    #expect(AppState(store: store).updateDaily)
    // Checked within the last day: the daily tick still waits (while launchTick is gated by onboarding/phase).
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

private func sampleUpdateOffer(version: String = "0.3.0", current: String = "0.2.0", kind: String = "installer") -> UpdateCheck.Offer {
    UpdateCheck.Offer(
        current: current,
        version: version,
        tag: "v" + version,
        notesURL: URL(string: "https://github.com/starixs/StarDive/releases/tag/v\(version)"),
        releasesURL: URL(string: "https://github.com/starixs/StarDive/releases"),
        asset: UpdateCheck.Asset(name: "StarDive-macOS.dmg", size: 52_428_800, sha256: String(repeating: "a", count: 64), teamID: nil),
        path: nil,
        source: "starixs-oss",
        kind: kind
    )
}

@MainActor
@Test func launchAvailablePromptsPrimaryUpdateAndLaterSuppressesSameVersionUntilManualOrNewer() throws {
    let suite = "com.starixs.StarDive.update-launch-prompt-tests"
    let (state, u) = try #require(restingUpdate(suite))
    defer { UserDefaults(suiteName: suite)?.removePersistentDomain(forName: suite) }
    state.onboarded = true
    u.isOnboardingActive = { false }

    var prompts: [(title: String, buttons: [String], safeDefault: Int?)] = []
    u.alertRunner = { title, _, buttons, safeDefault in
        prompts.append((title, buttons, safeDefault))
        return .alertSecondButtonReturn  // Click "Later"
    }

    let offer = sampleUpdateOffer(version: "0.3.0", current: "0.2.0", kind: "installer")
    u.handle(.available(offer), trigger: .launch)
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.1))

    #expect(u.phase == .available(offer))
    #expect(prompts.count == 1)
    #expect(prompts[0].buttons == [tr("立即更新", "Update now"), tr("稍后", "Later"), tr("更新说明", "Release notes")])
    #expect(prompts[0].safeDefault == nil)
    #expect(u.dismissedPromptVersion == "0.3.0")
    #expect(state.updateNote != nil)

    // Same version on a later automatic tick must not re-pop during this app run.
    u.handle(.available(offer), trigger: .daily)
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.1))
    #expect(prompts.count == 1)

    // A strictly newer version arriving while running prompts again with "Update now" as primary blue button.
    let newer = sampleUpdateOffer(version: "0.3.1", current: "0.2.0", kind: "brain_patch")
    u.handle(.available(newer), trigger: .daily)
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.1))
    #expect(prompts.count == 2)
    #expect(prompts[1].safeDefault == nil)
    #expect(u.dismissedPromptVersion == "0.3.1")

    // Manual menu action always opens the prompt even after "Later".
    u.menuAction()
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.1))
    #expect(prompts.count == 3)
    #expect(prompts[2].safeDefault == nil)
}

@MainActor
@Test func automaticUpdatePromptSuppressedDuringOnboardingBusyOrOptOutAndSilentWhenUpToDate() throws {
    let suite = "com.starixs.StarDive.update-launch-guards-tests"
    let (state, u) = try #require(restingUpdate(suite))
    defer { UserDefaults(suiteName: suite)?.removePersistentDomain(forName: suite) }

    var presented = 0
    u.alertRunner = { _, _, _, _ in
        presented += 1
        return .alertSecondButtonReturn
    }

    let offer = sampleUpdateOffer(version: "0.3.0", current: "0.2.0")

    // 1) Active onboarding suppresses automatic popup while keeping menu/note discoverable.
    u.isOnboardingActive = { true }
    u.handle(.available(offer), trigger: .launch)
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.1))
    #expect(presented == 0)
    #expect(u.phase == .available(offer))
    #expect(state.updateNote != nil)

    // 2) Active task suppresses automatic popup so focus is never stolen mid-task.
    u.isOnboardingActive = { false }
    state.status = .connected
    state.label = .working
    #expect(u.taskRunning)
    u.handle(.available(offer), trigger: .launch)
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.1))
    #expect(presented == 0)

    // 3) Turning auto-check off before check returns suppresses automatic popup.
    state.label = .listening
    state.updateDaily = false
    u.handle(.available(offer), trigger: .launch)
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.1))
    #expect(presented == 0)

    // 4) Non-available outcomes stay completely silent on automatic triggers and upToDate clears stale note.
    state.updateDaily = true
    u.handle(.noKey("no key", releasesURL: nil), trigger: .launch)
    u.handle(.failed("offline", releases: nil), trigger: .launch)
    u.handle(.upToDate("up to date"), trigger: .launch)
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.1))
    #expect(presented == 0)
    #expect(state.updateNote == nil)
    #expect(u.dismissedPromptVersion == nil)
}

@MainActor
@Test func queuedDuplicateAlertCannotReenterDownloadOncePhaseLeavesAvailable() throws {
    let suite = "com.starixs.StarDive.update-reentry-alert-tests"
    let (state, u) = try #require(restingUpdate(suite))
    defer { UserDefaults(suiteName: suite)?.removePersistentDomain(forName: suite) }
    state.onboarded = true
    u.isOnboardingActive = { false }

    var presented = 0
    u.runnerFactory = { UpdateCheck.Runner(executable: "/bin/sh", prefix: ["-c", "sleep 0.5"]) }
    u.alertRunner = { _, _, _, _ in
        presented += 1
        return .alertFirstButtonReturn
    }

    let offer = sampleUpdateOffer(version: "0.3.0", current: "0.2.0", kind: "installer")
    u.handle(.available(offer), trigger: .launch)
    // Queue a second manual prompt on the same RunLoop turn before the first alert runs.
    u.menuAction()
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.05))
    // First alert started download (transitioning out of .available), so the queued duplicate was skipped.
    #expect(presented == 1)
    #expect(u.phase == .downloading(offer, percent: 0))

    // Calling download/applyHotfix directly while already downloading is a no-op.
    u.download(offer)
    u.applyHotfix(offer)
    #expect(u.phase == .downloading(offer, percent: 0))
}

@MainActor
@Test func failedDailyRecheckRestoresExistingAvailableOfferSilently() async throws {
    let suite = "com.starixs.StarDive.update-daily-restore-tests"
    let (state, u) = try #require(restingUpdate(suite))
    defer { UserDefaults(suiteName: suite)?.removePersistentDomain(forName: suite) }
    state.onboarded = true
    u.isOnboardingActive = { false }
    u.runnerFactory = { UpdateCheck.Runner(executable: "/usr/bin/false", prefix: []) }

    var alerts = 0
    u.alertRunner = { _, _, _, _ in
        alerts += 1
        return .alertSecondButtonReturn
    }

    let offer = sampleUpdateOffer(version: "0.3.0", current: "0.2.0", kind: "installer")
    u.handle(.available(offer), trigger: .user)
    try await Task.sleep(for: .milliseconds(80))
    #expect(u.phase == .available(offer))

    state.defaults.set(Date(timeIntervalSinceNow: -25 * 3600), forKey: "updateLastCheck")
    let restoredPhase = await withCheckedContinuation { (cont: CheckedContinuation<UpdateController.Phase, Never>) in
        var resumed = false
        u.changed = {
            if !resumed && u.phase != .checking {
                resumed = true
                cont.resume(returning: u.phase)
            }
        }
        u.dailyTick()
        #expect(u.phase == .checking)
    }
    #expect(restoredPhase == .available(offer))
    #expect(alerts <= 1)
}

@MainActor
@Test func updateProgressPanelAnimatesIndeterminateHotfixAndFitsTwoLineDetail() {
    _ = NSApplication.shared
    let panel = UpdateProgressPanel {}
    #expect(!panel.indicator.isIndeterminate)
    #expect(!panel.animatingIndeterminate)
    #expect(panel.detailLabel.frame.height >= 34)

    panel.update(
        title: "Updating StarDive 0.3.1…",
        detail: "Supports resuming; StarDive will prompt to restart once verified.",
        percent: 0,
        indeterminate: true
    )
    #expect(panel.indicator.isIndeterminate)
    #expect(panel.animatingIndeterminate)

    panel.update(
        title: "Downloading StarDive 0.3.1… 45%",
        detail: "Supports resuming; StarDive will prompt to restart once verified.",
        percent: 45,
        indeterminate: false
    )
    #expect(!panel.indicator.isIndeterminate)
    #expect(!panel.animatingIndeterminate)
    #expect(panel.indicator.doubleValue == 45)
}

@MainActor
@Test func idleHandsFreeListeningAllowsAutomaticUpdatePromptWhileBlockingInstall() throws {
    let suite = "com.starixs.StarDive.update-idle-live-prompt-tests"
    let (state, u) = try #require(restingUpdate(suite))
    defer { UserDefaults(suiteName: suite)?.removePersistentDomain(forName: suite) }
    state.onboarded = true
    u.isOnboardingActive = { false }

    var prompts: [(title: String, safeDefault: Int?)] = []
    u.alertRunner = { title, _, _, safeDefault in
        prompts.append((title, safeDefault))
        return .alertSecondButtonReturn
    }

    // Idle hands-free listening (Agent Island open in live standby, no active task):
    // install/restart gate still treats the open call as busy, but automatic update prompt IS allowed.
    state.status = .connected
    state.label = .listening
    state.live = true
    #expect(u.taskRunning)
    #expect(!u.promptBusy)

    let offer = sampleUpdateOffer(version: "0.3.0", current: "0.2.0")
    u.handle(.available(offer), trigger: .launch)
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.1))
    #expect(prompts.count == 1)
    #expect(prompts[0].safeDefault == nil)

    // Real active work (single-shot recording, working task, confirmation) MUST still block promptBusy.
    state.listening = true
    #expect(u.promptBusy)
    state.listening = false

    state.label = .working
    #expect(u.promptBusy)
    state.label = .listening

    state.overlay.model.requestConfirm(id: "c1", summary: "Delete file", countdown: 30)
    #expect(u.promptBusy)
    state.overlay.model.answerConfirm(false)
    #expect(!u.promptBusy)
}

@MainActor
@Test func islandOpenedSurfacesPendingUpdateAndRunsSkippedLaunchCheck() throws {
    let suite = "com.starixs.StarDive.update-island-open-tests"
    let (state, u) = try #require(restingUpdate(suite))
    defer { UserDefaults(suiteName: suite)?.removePersistentDomain(forName: suite) }
    state.onboarded = true
    u.isOnboardingActive = { false }

    var prompts = 0
    u.alertRunner = { _, _, _, _ in
        prompts += 1
        return .alertSecondButtonReturn
    }

    // 1) Launch check finds an offer while a task is actively working -> suppressed.
    state.status = .connected
    state.label = .working
    let offer = sampleUpdateOffer(version: "0.3.2", current: "0.2.0")
    u.handle(.available(offer), trigger: .launch)
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.1))
    #expect(prompts == 0)
    #expect(u.dismissedPromptVersion == nil)

    // Once task finishes and user opens Agent Island (even in idle live listening), the cached offer pops up.
    state.label = .listening
    state.live = true
    u.islandOpened()
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.1))
    #expect(prompts == 1)
    #expect(u.dismissedPromptVersion == "0.3.2")

    // Re-opening Agent Island does not nag again for the same dismissed version during this run.
    u.islandOpened()
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.1))
    #expect(prompts == 1)

    // 2) If launchTick was skipped during onboarding, opening Agent Island after onboarding initiates launch check.
    let suite2 = "com.starixs.StarDive.update-island-open-launch-tests"
    let (state2, u2) = try #require(restingUpdate(suite2))
    defer { UserDefaults(suiteName: suite2)?.removePersistentDomain(forName: suite2) }
    state2.onboarded = true
    u2.isOnboardingActive = { true }
    u2.runnerFactory = { UpdateCheck.Runner(executable: "/bin/sh", prefix: ["-c", "sleep 0.5"]) }
    u2.launchTick()
    #expect(!u2.hasAttemptedLaunchCheck)
    #expect(u2.phase == .idle)

    u2.isOnboardingActive = { false }
    u2.islandOpened()
    #expect(u2.hasAttemptedLaunchCheck)
    #expect(u2.phase == .checking)

    // 3) Explicit opt-out keeps islandOpened completely quiet.
    let suite3 = "com.starixs.StarDive.update-island-open-optout-tests"
    let (state3, u3) = try #require(restingUpdate(suite3))
    defer { UserDefaults(suiteName: suite3)?.removePersistentDomain(forName: suite3) }
    state3.onboarded = true
    state3.updateDaily = false
    u3.isOnboardingActive = { false }
    u3.runnerFactory = { UpdateCheck.Runner(executable: "/bin/sh", prefix: ["-c", "sleep 0.5"]) }
    u3.islandOpened()
    #expect(!u3.hasAttemptedLaunchCheck)
    #expect(u3.phase == .idle)
}

@MainActor
@Test func nativeUpdateAlertMakesUpdateNowPrimaryBlueAndLaterEscape() {
    _ = NSApplication.shared

    // 1) "Update available" prompt (safeDefault == nil, cancelButton == 1):
    //    button 0 ("立即更新") gets "\r" (native macOS blue primary button),
    //    button 1 ("稍后") gets Escape and never turns blue,
    //    button 2 ("更新说明") stays plain.
    let offerAlert = NSAlert()
    offerAlert.addButton(withTitle: "立即更新")
    offerAlert.addButton(withTitle: "稍后")
    offerAlert.addButton(withTitle: "更新说明")
    UpdateController.configureAlertButtons(offerAlert, safeDefault: nil, cancelButton: 1)
    #expect(offerAlert.buttons[0].keyEquivalent == "\r")
    #expect(offerAlert.buttons[1].keyEquivalent == "\u{1b}")
    #expect(offerAlert.buttons[2].keyEquivalent == "")

    // 2) Destructive restart / rollback prompt (safeDefault == 1):
    //    retains safeDefault focus and Return on "稍后" / "保留".
    let restartAlert = NSAlert()
    restartAlert.addButton(withTitle: "重启")
    restartAlert.addButton(withTitle: "稍后")
    UpdateController.configureAlertButtons(restartAlert, safeDefault: 1, cancelButton: nil)
    #expect(restartAlert.buttons[0].keyEquivalent == "")
    #expect(restartAlert.buttons[1].keyEquivalent == "\r")
    #expect(restartAlert.window.initialFirstResponder === restartAlert.buttons[1])

    // 3) 2-button error/info dialog ("好", "查看发布记录", cancelButton == nil):
    //    button 0 ("好") gets "\r", button 1 ("查看发布记录") must NOT bind Escape.
    let failAlert = NSAlert()
    failAlert.addButton(withTitle: "好")
    failAlert.addButton(withTitle: "查看发布记录")
    UpdateController.configureAlertButtons(failAlert, safeDefault: nil, cancelButton: nil)
    #expect(failAlert.buttons[0].keyEquivalent == "\r")
    #expect(failAlert.buttons[1].keyEquivalent == "")
}

@MainActor
@Test func clickingReleaseNotesReopensNativeUpdateAlertOnReturnWithoutDismissing() throws {
    let suite = "com.starixs.StarDive.update-notes-return-tests"
    let (state, u) = try #require(restingUpdate(suite))
    defer { UserDefaults(suiteName: suite)?.removePersistentDomain(forName: suite) }
    state.onboarded = true
    u.isOnboardingActive = { false }

    var openedURLs: [URL] = []
    u.urlOpener = { openedURLs.append($0); return true }

    // 1st prompt: user clicks "更新说明" (.alertThirdButtonReturn)
    // 2nd prompt (after returning from browser): user clicks "更新说明" again
    // 3rd prompt: user clicks "稍后" (.alertSecondButtonReturn)
    var responses: [NSApplication.ModalResponse] = [
        .alertThirdButtonReturn,
        .alertThirdButtonReturn,
        .alertSecondButtonReturn,
    ]
    var presented = 0
    u.alertRunner = { _, _, _, _ in
        presented += 1
        return responses.isEmpty ? .alertSecondButtonReturn : responses.removeFirst()
    }

    let offer = sampleUpdateOffer(version: "0.3.5", current: "0.3.4", kind: "installer")
    u.handle(.available(offer), trigger: .launch)
    #expect(u.hasActiveOrPendingAlert)
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.1))

    #expect(presented == 1)
    #expect(openedURLs.count == 1)
    #expect(u.dismissedPromptVersion == nil)
    #expect(u.hasPendingNotesReturn)
    #expect(!u.hasActiveOrPendingAlert)

    // Spurious didBecomeActive before resigning active must not immediately re-pop over the browser launch.
    u.noteAppBecameActive()
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.05))
    #expect(presented == 1)
    #expect(u.hasPendingNotesReturn)

    // Browser activates (app resigns active), then user clicks Dock icon:
    // didBecomeActive queues the return alert before applicationShouldHandleReopen/islandOpened runs.
    // hasActiveOrPendingAlert must immediately be true so reopen/islandOpened cannot yield focus or queue a duplicate.
    u.noteAppResignedActive()
    u.noteAppBecameActive()
    #expect(!u.hasPendingNotesReturn)
    #expect(u.hasActiveOrPendingAlert)
    #expect(!u.returnFromReleaseNotes())
    u.islandOpened()
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.1))
    // Response #2 was also "更新说明"; must NOT have queued a duplicate prompt over the browser!
    #expect(presented == 2)
    #expect(openedURLs.count == 2)
    #expect(u.hasPendingNotesReturn)
    #expect(!u.hasActiveOrPendingAlert)

    // Return a second time -> response #3 clicks "稍后".
    u.noteAppResignedActive()
    u.noteAppBecameActive()
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.1))
    #expect(presented == 3)
    #expect(!u.hasPendingNotesReturn)
    #expect(u.dismissedPromptVersion == "0.3.5")

    // Once user clicks "稍后", returning to app or reopening Island stays quiet.
    u.noteAppResignedActive()
    u.noteAppBecameActive()
    u.islandOpened()
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.1))
    #expect(presented == 3)

    // Manual check with auto-update OFF: clicking "更新说明" then reopening Island/Dock still restores the alert.
    let suite2 = "com.starixs.StarDive.update-notes-return-manual-tests"
    let (state2, u2) = try #require(restingUpdate(suite2))
    defer { UserDefaults(suiteName: suite2)?.removePersistentDomain(forName: suite2) }
    state2.onboarded = true
    state2.updateDaily = false
    u2.isOnboardingActive = { false }
    u2.urlOpener = { _ in true }
    var manualResponses: [NSApplication.ModalResponse] = [.alertThirdButtonReturn, .alertSecondButtonReturn]
    var manualPresented = 0
    u2.alertRunner = { _, _, _, _ in
        manualPresented += 1
        return manualResponses.isEmpty ? .alertSecondButtonReturn : manualResponses.removeFirst()
    }
    let hotfix = sampleUpdateOffer(version: "0.3.5.1", current: "0.3.5", kind: "brain_patch")
    u2.handle(.available(hotfix), trigger: .user)
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.1))
    #expect(manualPresented == 1)
    #expect(u2.hasPendingNotesReturn)
    #expect(u2.returnFromReleaseNotes())
    #expect(u2.hasActiveOrPendingAlert)
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.1))
    #expect(manualPresented == 2)
    #expect(!u2.hasPendingNotesReturn)
    #expect(!u2.hasActiveOrPendingAlert)
}

@MainActor
@Test func releaseNotesReturnGuardsInvalidURLFailedLaunchAndAutoCheckOptOut() throws {
    // 1) Missing or invalid notesURL must NOT arm observers or leave pending return state.
    let suite1 = "com.starixs.StarDive.update-notes-invalid-url-tests"
    let (state1, u1) = try #require(restingUpdate(suite1))
    defer { UserDefaults(suiteName: suite1)?.removePersistentDomain(forName: suite1) }
    state1.onboarded = true
    u1.isOnboardingActive = { false }
    var opened1 = 0
    u1.urlOpener = { _ in opened1 += 1; return true }
    var presented1 = 0
    u1.alertRunner = { _, _, _, _ in
        presented1 += 1
        return .alertThirdButtonReturn
    }
    var noNotes = sampleUpdateOffer(version: "0.3.6", current: "0.3.5", kind: "installer")
    noNotes.notesURL = nil
    u1.handle(.available(noNotes), trigger: .launch)
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.1))
    #expect(presented1 == 1)
    #expect(opened1 == 0)
    #expect(!u1.hasPendingNotesReturn)
    u1.noteAppResignedActive()
    u1.noteAppBecameActive()
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.05))
    #expect(presented1 == 1)

    var badNotes = sampleUpdateOffer(version: "0.3.7", current: "0.3.5", kind: "installer")
    badNotes.notesURL = URL(string: "javascript:alert(1)")
    u1.handle(.available(badNotes), trigger: .launch)
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.1))
    #expect(presented1 == 2)
    #expect(opened1 == 0)
    #expect(!u1.hasPendingNotesReturn)

    // 2) Failed browser launch (urlOpener returns false) clears pending observers cleanly.
    var failOpen = 0
    u1.urlOpener = { _ in failOpen += 1; return false }
    let validOffer = sampleUpdateOffer(version: "0.3.8", current: "0.3.5", kind: "installer")
    u1.handle(.available(validOffer), trigger: .launch)
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.1))
    #expect(presented1 == 3)
    #expect(failOpen == 1)
    #expect(!u1.hasPendingNotesReturn)

    // 3) Turning updateDaily off mid-browse after an automatic prompt makes returnFromReleaseNotes()
    //    return false and clear pending state so Dock reopen still invites Agent Island cleanly.
    let suite2 = "com.starixs.StarDive.update-notes-optout-midbrowse-tests"
    let (state2, u2) = try #require(restingUpdate(suite2))
    defer { UserDefaults(suiteName: suite2)?.removePersistentDomain(forName: suite2) }
    state2.onboarded = true
    state2.updateDaily = true
    u2.isOnboardingActive = { false }
    u2.urlOpener = { _ in true }
    var presented2 = 0
    u2.alertRunner = { _, _, _, _ in
        presented2 += 1
        return .alertThirdButtonReturn
    }
    let autoOffer = sampleUpdateOffer(version: "0.3.9", current: "0.3.5", kind: "installer")
    u2.handle(.available(autoOffer), trigger: .launch)
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.1))
    #expect(presented2 == 1)
    #expect(u2.hasPendingNotesReturn)

    state2.updateDaily = false
    #expect(!u2.returnFromReleaseNotes())
    #expect(!u2.hasPendingNotesReturn)
    #expect(!u2.hasActiveOrPendingAlert)
    RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.05))
    #expect(presented2 == 1)
}
