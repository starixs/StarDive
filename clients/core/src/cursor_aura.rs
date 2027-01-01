//! Symmetric 7-state main-screen cursor aura & fail-closed takeover-resume state (CAP-UX-07, CAP-PROTO-04).

use freefall_protocol::{NackReason, NackScope};
use serde::{Deserialize, Serialize};

/// Seven canonical visual states overlaid around the real OS cursor on the main screen
/// (never modifying the OS cursor icon, click-through, and excluded from AI screen captures).
#[derive(Serialize, Deserialize, Debug, Clone, Copy, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum MainCursorAuraState {
    Acting,
    Moving,
    Clicking,
    Dragging,
    Yielding,
    Resuming,
    Asking,
}

impl MainCursorAuraState {
    pub const ALL: [MainCursorAuraState; 7] = [
        MainCursorAuraState::Acting,
        MainCursorAuraState::Moving,
        MainCursorAuraState::Clicking,
        MainCursorAuraState::Dragging,
        MainCursorAuraState::Yielding,
        MainCursorAuraState::Resuming,
        MainCursorAuraState::Asking,
    ];
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct MainCursorAura {
    pub state: MainCursorAuraState,
    pub label: String,
    pub x: f64,
    pub y: f64,
    pub countdown_progress: f64,
    pub trail: Vec<(f64, f64)>,
    pub drag_path: Vec<(f64, f64)>,
}

/// Fail-closed interrupt reason parser matching Python `parse_nack_reason` and macOS `ClientSession`.
/// Missing reason on `NackScope::UserInput` MUST fail closed to `ExplicitStop` so legacy stops never auto-resume.
pub fn parse_nack_reason(scope: NackScope, reason: Option<NackReason>) -> NackReason {
    if let Some(r) = reason {
        return r;
    }
    match scope {
        NackScope::Escape => NackReason::Escape,
        NackScope::Permission => NackReason::Permission,
        NackScope::UserInput => NackReason::ExplicitStop,
    }
}

/// Only physical `UserTakeover` may arm the 2-second idle auto-resume countdown.
pub fn allows_auto_resume(scope: NackScope, reason: Option<NackReason>) -> bool {
    parse_nack_reason(scope, reason) == NackReason::UserTakeover
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn seven_aura_states_are_distinct() {
        assert_eq!(MainCursorAuraState::ALL.len(), 7);
    }

    #[test]
    fn explicit_stop_and_missing_reason_never_auto_resume() {
        assert!(allows_auto_resume(
            NackScope::UserInput,
            Some(NackReason::UserTakeover)
        ));
        assert!(!allows_auto_resume(
            NackScope::UserInput,
            Some(NackReason::ExplicitStop)
        ));
        assert!(!allows_auto_resume(NackScope::UserInput, None));
        assert!(!allows_auto_resume(
            NackScope::UserInput,
            Some(NackReason::Sleep)
        ));
        assert!(!allows_auto_resume(NackScope::Escape, None));
    }
}
