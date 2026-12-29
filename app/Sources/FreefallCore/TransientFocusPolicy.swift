import Foundation

/// Classifies the frontmost macOS bundle identifier during Drive-mode focus checks.
///
/// - `.securityPrompt`: authentication, privilege, or TCC dialogs that must immediately
///   abort focus waiting and fail closed so keystrokes can never reach a protected prompt.
/// - `.benignHelper`: transient system input helpers (IME candidate windows, ViewBridge)
///   that may briefly take focus without indicating the user switched applications;
///   execution still requires the bound target app to regain frontmost status before posting.
/// - `.application`: any ordinary application.
public enum TransientFocusPolicy {
    public enum FocusOwnerKind: Equatable, Sendable {
        case securityPrompt
        case benignHelper
        case application
    }

    public static let securityPromptBundleIDs: Set<String> = [
        "com.apple.SecurityAgent",
        "com.apple.UserNotificationCenter",
        "com.apple.TCC.UserNotificationCenter",
        "com.apple.universalaccessAuthWarn",
        "com.apple.LocalAuthentication.UIAgent",
        "com.apple.authorizationhost",
        "com.apple.CoreServicesUIAgent",
    ]

    public static let benignHelperBundleIDs: Set<String> = [
        "com.apple.TextInputMenuAgent",
        "com.apple.TextInputSwitcher",
        "com.apple.ViewBridgeAuxiliary",
    ]

    public static func classify(bundleID: String?) -> FocusOwnerKind {
        guard let raw = bundleID?.trimmingCharacters(in: .whitespacesAndNewlines), !raw.isEmpty else {
            return .application
        }
        if securityPromptBundleIDs.contains(raw) {
            return .securityPrompt
        }
        if benignHelperBundleIDs.contains(raw) || raw.hasPrefix("com.apple.inputmethod.") {
            return .benignHelper
        }
        return .application
    }
}
