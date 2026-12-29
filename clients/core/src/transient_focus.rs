//! Classifies the frontmost window owner during Drive-mode focus checks.
//!
//! 1:1 Rust port of macOS `app/Sources/FreefallCore/TransientFocusPolicy.swift` (PR #699):
//! - [`FocusOwnerKind::SecurityPrompt`]: authentication, privilege, or UAC/TCC dialogs
//!   that must immediately abort focus waiting and fail closed so keystrokes can never
//!   reach a protected prompt.
//! - [`FocusOwnerKind::BenignHelper`]: transient system input helpers (IME candidate
//!   windows, text-input host) that may briefly take focus without indicating the user
//!   switched applications; execution still requires the bound target app to regain
//!   frontmost status before posting.
//! - [`FocusOwnerKind::Application`]: any ordinary application.

use std::time::Duration;

/// Maximum bounded grace extension granted once when a benign helper holds focus
/// during a Drive-mode foreground wait (`min(frontmostWait, 0.25)` on macOS).
pub const BENIGN_HELPER_MAX_EXTENSION: Duration = Duration::from_millis(250);

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FocusOwnerKind {
    SecurityPrompt,
    BenignHelper,
    Application,
}

const WINDOWS_SECURITY_PROMPT_PROCESSES: &[&str] = &[
    "consent.exe",
    "credentialuibroker.exe",
    "lsass.exe",
    "logonui.exe",
    "winlogon.exe",
    "useraccountcontrolsettings.exe",
];

const WINDOWS_SECURITY_PROMPT_CLASSES: &[&str] = &["Credential Dialog Xaml Host"];

const WINDOWS_BENIGN_HELPER_PROCESSES: &[&str] = &[
    "textinputhost.exe",
    "ctfmon.exe",
    "chsime.exe",
    "chtime.exe",
    "imjpuexc.exe",
    "imkrmig.exe",
    "msctfmonitor.exe",
];

const WINDOWS_BENIGN_HELPER_CLASSES: &[&str] = &[
    "IME",
    "MSCTFIME UI",
    "CiceroUIWndFrame",
    "TouchKeyboard",
    "IPTip_Main_Window",
];

fn basename_lower(raw: &str) -> String {
    let trimmed = raw.trim();
    trimmed
        .rsplit(['\\', '/'])
        .next()
        .unwrap_or(trimmed)
        .to_ascii_lowercase()
}

/// Classify a Windows foreground window by its process image/name and window class.
/// Security prompts always take precedence over benign helpers.
pub fn classify_windows(process_name: Option<&str>, class_name: Option<&str>) -> FocusOwnerKind {
    if let Some(proc_raw) = process_name.map(str::trim).filter(|s| !s.is_empty()) {
        let exe = basename_lower(proc_raw);
        if WINDOWS_SECURITY_PROMPT_PROCESSES.contains(&exe.as_str()) {
            return FocusOwnerKind::SecurityPrompt;
        }
    }
    if let Some(cls) = class_name.map(str::trim).filter(|s| !s.is_empty())
        && WINDOWS_SECURITY_PROMPT_CLASSES
            .iter()
            .any(|want| want.eq_ignore_ascii_case(cls))
    {
        return FocusOwnerKind::SecurityPrompt;
    }
    if let Some(proc_raw) = process_name.map(str::trim).filter(|s| !s.is_empty()) {
        let exe = basename_lower(proc_raw);
        if WINDOWS_BENIGN_HELPER_PROCESSES.contains(&exe.as_str()) {
            return FocusOwnerKind::BenignHelper;
        }
    }
    if let Some(cls) = class_name.map(str::trim).filter(|s| !s.is_empty())
        && WINDOWS_BENIGN_HELPER_CLASSES
            .iter()
            .any(|want| want.eq_ignore_ascii_case(cls))
    {
        return FocusOwnerKind::BenignHelper;
    }
    FocusOwnerKind::Application
}

/// Compute the bounded helper extension (`min(base_wait, 250ms)`), matching macOS
/// `Executor.waitFrontmost`.
pub fn benign_helper_extension(base_wait: Duration) -> Duration {
    base_wait.min(BENIGN_HELPER_MAX_EXTENSION)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn security_and_auth_prompts_are_classified_distinctly_from_helpers_and_apps() {
        assert_eq!(
            classify_windows(Some(r"C:\Windows\System32\consent.exe"), None),
            FocusOwnerKind::SecurityPrompt
        );
        assert_eq!(
            classify_windows(Some("CredentialUIBroker.exe"), None),
            FocusOwnerKind::SecurityPrompt
        );
        assert_eq!(
            classify_windows(None, Some("Credential Dialog Xaml Host")),
            FocusOwnerKind::SecurityPrompt
        );
        // Security prompt overrides benign helper if both somehow appear.
        assert_eq!(
            classify_windows(Some("consent.exe"), Some("IME")),
            FocusOwnerKind::SecurityPrompt
        );

        assert_eq!(
            classify_windows(Some(r"C:\Windows\SystemApps\TextInputHost.exe"), None),
            FocusOwnerKind::BenignHelper
        );
        assert_eq!(classify_windows(Some("ctfmon.exe"), None), FocusOwnerKind::BenignHelper);
        assert_eq!(classify_windows(Some("ChsIME.exe"), None), FocusOwnerKind::BenignHelper);
        assert_eq!(
            classify_windows(None, Some("MSCTFIME UI")),
            FocusOwnerKind::BenignHelper
        );
        assert_eq!(
            classify_windows(None, Some("CiceroUIWndFrame")),
            FocusOwnerKind::BenignHelper
        );

        assert_eq!(
            classify_windows(Some(r"C:\Program Files\Notepad\notepad.exe"), Some("Notepad")),
            FocusOwnerKind::Application
        );
        assert_eq!(classify_windows(None, None), FocusOwnerKind::Application);
        assert_eq!(classify_windows(Some("   "), Some("   ")), FocusOwnerKind::Application);
    }

    #[test]
    fn benign_helper_extension_caps_at_250ms() {
        assert_eq!(
            benign_helper_extension(Duration::from_millis(50)),
            Duration::from_millis(50)
        );
        assert_eq!(
            benign_helper_extension(Duration::from_millis(250)),
            Duration::from_millis(250)
        );
        assert_eq!(
            benign_helper_extension(Duration::from_secs(3)),
            Duration::from_millis(250)
        );
    }
}
