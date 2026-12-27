//! Activation events are observations only. They never reserve the task/stop pipe.
use crate::{AppHandle, execute, session_host::RaixisProfile};
use serde_json::{Value, json};
use std::{collections::HashSet, sync::Mutex};
use tauri::Manager;

#[derive(Clone, Copy, Debug, Eq, Hash, PartialEq)]
pub(crate) enum Stage {
    Permissions,
    Share,
    Command,
}

impl Stage {
    fn name(self) -> &'static str {
        match self {
            Self::Permissions => "permissions_granted",
            Self::Share => "share_selected",
            Self::Command => "first_command_sent",
        }
    }

    pub(crate) fn user_task(state: &str, origin: Option<&str>) -> Option<Self> {
        (state == "active" && origin == Some("user")).then_some(Self::Command)
    }

    // The local transcription runner refuses to start live without a first frame.
    // Session.emit forwards only origin=user task events to its desktop pipe.
    pub(crate) fn local_live(msg: &Value, listening: bool) -> Option<Self> {
        match msg["kind"].as_str()? {
            "state" if msg["on"] == true => Some(Self::Permissions),
            "task" if msg["state"] == "active" => Some(Self::Command),
            "transcript"
                if final_voice(
                    listening,
                    msg["role"].as_str()?,
                    msg["final"] == true,
                    msg["after_reply"].as_bool(),
                ) =>
            {
                Some(Self::Command)
            }
            "user_turn" if msg["manual_input"] != true => Some(Self::Command),
            _ => None,
        }
    }
}

pub(crate) fn final_voice(listening: bool, role: &str, is_final: bool, after_reply: Option<bool>) -> bool {
    listening && role == "user" && is_final && after_reply != Some(true)
}

pub(crate) fn voice_end(who: Option<&str>, active: Option<bool>, manual: Option<bool>) -> bool {
    who == Some("user") && active == Some(false) && manual != Some(true)
}

// No webview may claim a permission or a command on behalf of the session host.
pub(crate) fn share_mode<'a>(window: &str, req: &'a Value) -> Option<&'a str> {
    if window == "main" && req["stage"] == "share_selected" && req["provider"] == "raixis" {
        req["mode"]
            .as_str()
            .filter(|mode| matches!(*mode, "drive" | "background"))
    } else {
        None
    }
}

// Includes in-flight and successful steps. The bridge persists successes across launches.
#[derive(Default)]
pub(crate) struct Funnel(Mutex<HashSet<(String, Stage)>>);

impl Funnel {
    fn begin(&self, key: &str, stage: Stage) -> bool {
        self.0.lock().is_ok_and(|mut seen| seen.insert((key.to_owned(), stage)))
    }

    fn retry(&self, key: String, stage: Stage) {
        if let Ok(mut seen) = self.0.lock() {
            seen.remove(&(key, stage));
        }
    }
}

fn payload(profile: Option<&RaixisProfile>, provider: &str, stage: Stage, mode: &str) -> Option<Value> {
    let account = profile.filter(|p| p.signed && !p.expired && !p.funnel_key.is_empty())?;
    if provider != "raixis" || !matches!(mode, "drive" | "background") {
        return None;
    }
    let mut request = json!({"op":"funnel","stage":stage.name(),"accountKey":account.funnel_key});
    if stage != Stage::Permissions {
        request["mode"] = json!(mode);
    }
    Some(request)
}

fn already_reported(home: &std::path::Path, key: &str, stage: Stage) -> bool {
    home.join(".stardive")
        .join("funnel")
        .join(key)
        .join(stage.name())
        .is_file()
}

pub(crate) fn report(app: &AppHandle, profile: Option<&RaixisProfile>, provider: &str, stage: Stage, mode: &str) {
    let Some(request) = payload(profile, provider, stage, mode) else {
        return;
    };
    let key = request["accountKey"].as_str().unwrap_or_default().to_owned();
    if !app.state::<Funnel>().begin(&key, stage) {
        return;
    }
    let app = app.clone();
    tauri::async_runtime::spawn_blocking(move || {
        // Keep the native fast path across restarts, off the session worker.
        if crate::service_home_dir().is_some_and(|home| already_reported(&home, &key, stage)) {
            return;
        }
        if !execute(app.clone(), request, None).is_ok_and(|v| v["ok"] == true) {
            app.state::<Funnel>().retry(key, stage);
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn webview_can_only_confirm_a_share_from_settings() {
        let mut req = json!({"stage":"share_selected","provider":"raixis","mode":"drive"});
        assert_eq!(share_mode("main", &req), Some("drive"));
        assert_eq!(share_mode("island", &req), None);
        for stage in ["permissions_granted", "first_command_sent", "unknown"] {
            req["stage"] = json!(stage);
            assert_eq!(share_mode("main", &req), None);
        }
    }

    #[test]
    fn only_signed_in_raixis_and_known_modes() {
        let mut p = RaixisProfile {
            signed: true,
            funnel_key: "opaque".into(),
            ..Default::default()
        };
        let build = |p, provider: &str, mode: &str| payload(p, provider, Stage::Share, mode);
        assert_eq!(
            build(Some(&p), "raixis", "background"),
            Some(json!({"op":"funnel","stage":"share_selected","mode":"background","accountKey":"opaque"}))
        );
        assert_eq!(
            payload(Some(&p), "raixis", Stage::Permissions, "drive"),
            Some(json!({"op":"funnel","stage":"permissions_granted","accountKey":"opaque"}))
        );
        assert!(build(None, "raixis", "drive").is_none());
        assert!(build(Some(&p), "ollama", "drive").is_none());
        assert!(build(Some(&p), "raixis", "unknown").is_none());
        p.signed = false;
        assert!(payload(Some(&p), "raixis", Stage::Command, "drive").is_none());
    }

    #[test]
    fn no_command_for_connect_partial_model_or_done() {
        assert_eq!(Stage::user_task("active", Some("user")), Some(Stage::Command));
        assert_eq!(Stage::user_task("active", Some("model")), None);
        assert_eq!(Stage::user_task("active", None), None);
        assert_eq!(Stage::user_task("done", Some("user")), None);
        assert_eq!(
            Stage::local_live(&json!({"kind":"state","on":true}), true),
            Some(Stage::Permissions)
        );
        assert_eq!(Stage::local_live(&json!({"kind":"state","on":false}), true), None);
        assert_eq!(
            Stage::local_live(&json!({"kind":"transcript","role":"user"}), true),
            None
        );
        assert_eq!(
            Stage::local_live(&json!({"kind":"task","state":"active"}), true),
            Some(Stage::Command)
        );
    }

    #[test]
    fn voice_only_needs_a_final_user_line_or_end_of_speech() {
        let line = json!({"kind":"transcript","role":"user","final":true});
        assert_eq!(Stage::local_live(&line, true), Some(Stage::Command));
        assert_eq!(Stage::local_live(&line, false), None);
        assert!(!final_voice(true, "agent", true, None));
        assert!(!final_voice(true, "user", true, Some(true)));
        assert!(voice_end(Some("user"), Some(false), None));
        assert!(!voice_end(Some("user"), Some(false), Some(true)));
        assert!(!voice_end(Some("user"), Some(true), None));
        assert!(!voice_end(Some("agent"), Some(false), None));
        assert_eq!(
            Stage::local_live(&json!({"kind":"user_turn","manual_input":true}), true),
            None
        );
        assert_eq!(
            Stage::local_live(&json!({"kind":"user_turn"}), true),
            Some(Stage::Command)
        );
    }

    #[test]
    fn funnel_state_deduplicates_reported_stages() {
        let dir = std::env::temp_dir().join(format!("stardive-funnel-dedup-{}", std::process::id()));
        let sd = dir.join(".stardive");
        std::fs::create_dir_all(sd.join("funnel/a")).unwrap();
        // Unscoped state from older versions cannot establish who sent the event.
        std::fs::write(sd.join("funnel-state.json"), r#"["first_command_sent"]"#).unwrap();
        assert!(!already_reported(&dir, "a", Stage::Command));
        std::fs::write(sd.join("funnel/a/first_command_sent"), b"").unwrap();
        assert!(already_reported(&dir, "a", Stage::Command));
        assert!(!already_reported(&dir, "a", Stage::Share));
        assert!(!already_reported(&dir, "b", Stage::Command));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn dedupe_by_account_and_stage_and_retry_on_failure() {
        let f = Funnel::default();
        assert!(f.begin("a", Stage::Command));
        assert!(!f.begin("a", Stage::Command));
        assert!(f.begin("a", Stage::Permissions));
        assert!(f.begin("b", Stage::Command));
        f.retry("a".into(), Stage::Command);
        assert!(f.begin("a", Stage::Command));
        assert!(!f.begin("b", Stage::Command));
    }
}
