import AppKit
import AVFoundation
import CoreServices
import Foundation
import FreefallClient
import FreefallCore

/// Opens macOS System Settings reliably to the requested privacy pane, registers the current app bundle,
/// resets stale TCC entries for StarDive alone, and reveals the active bundle in Finder when needed.
enum PermissionActions {
    private static let workQueue = DispatchQueue(label: "com.starixs.StarDive.permission-recovery", qos: .userInitiated)
    @MainActor private static var prompts = PromptHistory()

    /// Process-local requests, never evidence that a permission was granted.
    struct PromptHistory {
        enum ControlRequest { case ax, postEvent }
        private var requestedAX = false
        private var requestedPostEvent = false
        private var requestedScreen = false

        // Both control requests open the same pane. Wait for AX trust before
        // checking event access on a subsequent user action.
        mutating func nextControl(axTrusted: Bool, canPost: @autoclosure () -> Bool) -> ControlRequest? {
            if !axTrusted {
                guard !requestedAX else { return nil }
                requestedAX = true
                return .ax
            }
            guard !requestedPostEvent, !canPost() else { return nil }
            requestedPostEvent = true
            return .postEvent
        }

        mutating func takeScreenRequest(ifNeeded needed: @autoclosure () -> Bool) -> Bool {
            guard !requestedScreen, needed() else { return false }
            requestedScreen = true
            return true
        }

        mutating func finishReset(_ kind: PermissionKind, outcome: PermissionRecovery.ResetOutcome) {
            guard case .succeeded = outcome else { return }
            switch kind {
            case .accessibility:
                requestedAX = false
                requestedPostEvent = false
            case .screenRecording:
                requestedScreen = false
            case .microphone:
                break
            }
        }
    }

    /// Registers the running `.app` with LaunchServices so macOS and `tccutil` recognize this path.
    static func registerCurrentBundle() {
        let url = Bundle.main.bundleURL
        guard url.path.hasSuffix(".app") else { return }
        LSRegisterURL(url as CFURL, true)
    }

    @MainActor
    static func openSettings(for pane: String, lastScreenFrame: Date? = nil,
                             requestScreenRecording: Bool = false) {
        registerCurrentBundle()
        switch PermissionKind(settingsPane: pane) {
        case .microphone:
            if AVCaptureDevice.authorizationStatus(for: .audio) == .notDetermined {
                AVCaptureDevice.requestAccess(for: .audio) { _ in }
                return
            }
        case .screenRecording:
            if requestScreenRecording, prompts.takeScreenRequest(ifNeeded: PermissionsModel.shouldRequestScreenRecording(
                preflight: CGPreflightScreenCaptureAccess(), lastFrame: lastScreenFrame
            )) {
                _ = CGRequestScreenCaptureAccess()
            }
        case .accessibility:
            switch prompts.nextControl(axTrusted: AXPermission.trusted, canPost: CGEventPoster.canPost) {
            case .ax:
                _ = AXPermission.check(prompt: true)
            case .postEvent:
                _ = CGRequestPostEventAccess()
            case nil:
                break
            }
        case nil:
            break
        }
        openSystemSettingsPane(pane)
    }

    /// Navigation only. Never request access while restoring a drag target.
    @MainActor
    static func openSystemSettingsPane(_ pane: String) {
        let urls = PermissionRecovery.settingsURLs(for: pane)
        openFirstReachableURL(urls, index: 0)
    }

    private static func openFirstReachableURL(_ urls: [URL], index: Int) {
        guard index < urls.count else { return }
        let url = urls[index]
        let config = NSWorkspace.OpenConfiguration()
        config.activates = true
        NSWorkspace.shared.open(url, configuration: config) { _, error in
            if error != nil {
                DispatchQueue.main.async {
                    openFirstReachableURL(urls, index: index + 1)
                }
            } else {
                DispatchQueue.main.async {
                    activateSystemSettings()
                }
            }
        }
    }

    private static func activateSystemSettings() {
        for app in NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.systempreferences") {
            app.activate()
        }
    }

    /// Highlights the currently running StarDive.app in Finder so the user can verify its location or drag it into Settings.
    static func revealAppInFinder() {
        NSWorkspace.shared.activateFileViewerSelecting([Bundle.main.bundleURL])
    }

    /// One explicit repair is scoped to one service of this running app. The
    /// caller decides when to request it again, after checking the live grants.
    static func resetPermission(
        _ kind: PermissionKind,
        completion: @escaping @MainActor (PermissionRecovery.ResetOutcome) -> Void
    ) {
        guard kind != .microphone, let id = Bundle.main.bundleIdentifier,
              let args = PermissionRecovery.tccutilArguments(for: kind, bundleID: id),
              let script = PermissionRecovery.adminResetAppleScript(for: kind, bundleID: id) else {
            Task { @MainActor in completion(.invalidBundleID) }
            return
        }

        workQueue.async {
            registerCurrentBundle()
            let result = runProcess(executable: "/usr/bin/tccutil", arguments: args)
            let outcome: PermissionRecovery.ResetOutcome
            if result.exitCode == 0 {
                outcome = .succeeded(usedAdminPrompt: false)
            } else {
                let admin = runProcess(executable: "/usr/bin/osascript", arguments: ["-e", script])
                if admin.exitCode == 0 {
                    outcome = .succeeded(usedAdminPrompt: true)
                } else if PermissionRecovery.isUserCancelled(exitCode: admin.exitCode, stderr: admin.stderr) {
                    outcome = .cancelled
                } else {
                    outcome = .failed(admin.stderr.isEmpty ? result.stderr : admin.stderr)
                }
            }
            Task { @MainActor in
                // The caller may find access already granted and skip reopening.
                prompts.finishReset(kind, outcome: outcome)
                completion(outcome)
            }
        }
    }

    private static func runProcess(executable: String, arguments: [String]) -> (exitCode: Int32, stderr: String) {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: executable)
        p.arguments = arguments
        p.standardOutput = FileHandle.nullDevice
        let err = Pipe()
        p.standardError = err
        do {
            try p.run()
        } catch {
            return (-1, error.localizedDescription)
        }
        let data = err.fileHandleForReading.readDataToEndOfFile()
        p.waitUntilExit()
        return (p.terminationStatus, String(data: data, encoding: .utf8) ?? "")
    }
}
