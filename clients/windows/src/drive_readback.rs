//! Pure OS-neutral helpers for Wave 2 Windows foreground Drive verification:
//! - `#721`: Content-free foreground `drive` `type` UIA value readback matching
//!   macOS `Executor.swift` (`normalizeAXText`, `occurrenceCount`, 32K char cap,
//!   60 ms readback window). Never logs or returns field text.
//! - `#632`: Foreground close/quit chord detection (`Alt+F4` -> `Quit`,
//!   `Ctrl+W` / `Ctrl+F4` -> `Window`) and quit settle timing constants.

use std::time::Duration;

use freefall_client_core::lines::CloseChord;
use freefall_client_core::plan::PlannedEvent;

/// Character ceiling for foreground `drive` UIA text readback to avoid
/// large-document IPC/copy stalls (1:1 with macOS `driveTypeMaxAXChars`).
pub const DRIVE_TYPE_MAX_AX_CHARS: usize = 32_768;
/// Additional character headroom permitted after insertion when reading post-value.
pub const DRIVE_TYPE_AFTER_EXTRA_CHARS: usize = 4_096;
/// Bounded post-type readback window (1:1 with macOS `driveTypeReadbackTimeout = 0.06`).
pub const DRIVE_TYPE_READBACK_TIMEOUT: Duration = Duration::from_millis(60);
/// Poll interval inside the post-type readback window (1:1 with macOS `15 ms`).
pub const DRIVE_TYPE_READBACK_STEP: Duration = Duration::from_millis(15);
/// Bounded settle window for foreground `Alt+F4` quit/close verification
/// (1:1 with macOS `quitSettleTimeout = 4.0`).
pub const QUIT_SETTLE_TIMEOUT: Duration = Duration::from_secs(4);
/// Poll interval while waiting for a foreground window/process to close after `Alt+F4`.
pub const QUIT_POLL_STEP: Duration = Duration::from_millis(40);
/// Minimum elapsed time before treating a newly shown same-PID modal popup
/// (e.g. "Save changes?") in front of a still-open window as `dialog_shown`.
pub const QUIT_MODAL_EARLY_DETECT: Duration = Duration::from_millis(250);

/// Normalize line endings and non-breaking spaces before comparing UIA field
/// readback text (1:1 with macOS `Executor.normalizeAXText`).
pub fn normalize_ax_text(text: &str) -> String {
    text.replace("\r\n", "\n").replace('\r', "\n").replace('\u{00A0}', " ")
}

/// Count non-overlapping occurrences of `needle` in `haystack`
/// (1:1 with macOS `Executor.occurrenceCount`).
pub fn occurrence_count(needle: &str, haystack: &str) -> usize {
    if needle.is_empty() {
        return 0;
    }
    haystack.matches(needle).count()
}

/// Return `true` only when `after` proves `typed` was inserted relative to `before`
/// without leaking or retaining text (1:1 with macOS `Executor.verifyDriveTypeReadback`).
pub fn text_insertion_verified(typed: &str, before: &str, after: &str) -> bool {
    if before.encode_utf16().count() > DRIVE_TYPE_MAX_AX_CHARS {
        return false;
    }
    let max_after = DRIVE_TYPE_MAX_AX_CHARS + typed.encode_utf16().count() + 256;
    if after.encode_utf16().count() > max_after {
        return false;
    }
    let norm_text = normalize_ax_text(typed);
    if norm_text.is_empty() {
        return false;
    }
    let norm_before = normalize_ax_text(before);
    let norm_after = normalize_ax_text(after);
    if norm_after == norm_before || !norm_after.contains(&norm_text) {
        return false;
    }
    if norm_before.contains(&norm_text) {
        occurrence_count(&norm_text, &norm_after) > occurrence_count(&norm_text, &norm_before)
    } else {
        true
    }
}

/// Extract the full typed string if `events` represents a pure `type` batch
/// (non-empty sequence of `PlannedEvent::Text` / `Sleep` with no pointer or key chords).
pub fn typed_text_from_events(events: &[PlannedEvent]) -> Option<String> {
    let mut out = String::new();
    for ev in events {
        match ev {
            PlannedEvent::Unicode { text } => out.push_str(text),
            PlannedEvent::Sleep { .. } => {}
            _ => return None,
        }
    }
    (!out.is_empty()).then_some(out)
}

fn canonical_key(raw: &str) -> Option<&'static str> {
    let lower = raw.trim().to_ascii_lowercase();
    let stripped = if lower != "right" && lower.starts_with("right") {
        lower.trim_start_matches("right").trim_start_matches(['_', '-'])
    } else if lower != "left" && lower.starts_with("left") {
        lower.trim_start_matches("left").trim_start_matches(['_', '-'])
    } else {
        lower.as_str()
    };
    match stripped {
        "alt" | "option" | "opt" | "menu" | "lalt" | "ralt" | "lmenu" | "rmenu" => Some("alt"),
        "ctrl" | "control" | "lctrl" | "rctrl" | "lcontrol" | "rcontrol" => Some("ctrl"),
        "f4" => Some("f4"),
        "w" => Some("w"),
        _ => None,
    }
}

/// Classify whether a planned Windows keyboard batch (combined with currently
/// `held` keys) executes a foreground close/quit chord (`#632`).
pub fn windows_close_chord(events: &[PlannedEvent], held: &[String]) -> Option<CloseChord> {
    let mut has_alt = false;
    let mut has_ctrl = false;
    let mut has_f4 = false;
    let mut has_w = false;
    let mut saw_key_down = false;

    for key in held.iter().filter_map(|k| canonical_key(k)) {
        match key {
            "alt" => has_alt = true,
            "ctrl" => has_ctrl = true,
            "f4" => has_f4 = true,
            "w" => has_w = true,
            _ => {}
        }
    }
    for ev in events {
        match ev {
            PlannedEvent::KeyDown { key } => {
                saw_key_down = true;
                if let Some(k) = canonical_key(key) {
                    match k {
                        "alt" => has_alt = true,
                        "ctrl" => has_ctrl = true,
                        "f4" => has_f4 = true,
                        "w" => has_w = true,
                        _ => {}
                    }
                }
            }
            PlannedEvent::KeyUp { .. } | PlannedEvent::Sleep { .. } => {}
            _ => return None,
        }
    }
    if !saw_key_down {
        return None;
    }
    if has_alt && has_f4 {
        Some(CloseChord::Quit)
    } else if has_ctrl && (has_w || has_f4) {
        Some(CloseChord::Window)
    } else {
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normalize_and_verify_handles_crlf_nbsp_duplicates_and_32k_cap() {
        // Basic insertion + NBSP & CRLF normalization (Electron / rich editors).
        assert!(text_insertion_verified("hello world", "", "hello\u{00A0}world\r\n"));
        assert!(text_insertion_verified(
            "line1\nline2",
            "intro\r\n",
            "intro\nline1\r\nline2"
        ));

        // Unchanged text never verifies even if needle was already present!
        assert!(!text_insertion_verified("foo", "foo", "foo"));
        // Inserting a second occurrence verifies via count increase.
        assert!(text_insertion_verified("foo", "foo ", "foo foo"));
        // Mutating unrelated text when needle already existed does NOT verify.
        assert!(!text_insertion_verified("foo", "foo a", "foo b"));

        // Empty text never verifies.
        assert!(!text_insertion_verified("", "", "anything"));

        // Over 32K UTF-16 code units fails closed.
        let huge = "a".repeat(DRIVE_TYPE_MAX_AX_CHARS + 1);
        assert!(!text_insertion_verified("x", &huge, &(huge.clone() + "x")));
    }

    #[test]
    fn typed_text_and_windows_close_chord_classify_batches_cleanly() {
        assert_eq!(
            typed_text_from_events(&[PlannedEvent::Unicode {
                text: "早上好".into()
            }]),
            Some("早上好".into())
        );
        assert_eq!(
            typed_text_from_events(&[
                PlannedEvent::KeyDown { key: "alt".into() },
                PlannedEvent::KeyDown { key: "f4".into() },
            ]),
            None
        );

        let alt_f4 = [
            PlannedEvent::KeyDown { key: "alt".into() },
            PlannedEvent::KeyDown { key: "f4".into() },
            PlannedEvent::KeyUp { key: "f4".into() },
            PlannedEvent::KeyUp { key: "alt".into() },
        ];
        assert_eq!(windows_close_chord(&alt_f4, &[]), Some(CloseChord::Quit));

        let ctrl_w = [
            PlannedEvent::KeyDown { key: "ctrl".into() },
            PlannedEvent::KeyDown { key: "w".into() },
            PlannedEvent::KeyUp { key: "w".into() },
            PlannedEvent::KeyUp { key: "ctrl".into() },
        ];
        assert_eq!(windows_close_chord(&ctrl_w, &[]), Some(CloseChord::Window));

        // Held Alt + press F4 also counts as Quit.
        assert_eq!(
            windows_close_chord(
                &[
                    PlannedEvent::KeyDown { key: "f4".into() },
                    PlannedEvent::KeyUp { key: "f4".into() }
                ],
                &["left_alt".into()]
            ),
            Some(CloseChord::Quit)
        );

        // Regular typing or Ctrl+C is not a close chord.
        assert_eq!(
            windows_close_chord(
                &[
                    PlannedEvent::KeyDown { key: "ctrl".into() },
                    PlannedEvent::KeyDown { key: "c".into() },
                ],
                &[]
            ),
            None
        );
    }
}
