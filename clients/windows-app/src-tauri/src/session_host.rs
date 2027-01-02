//! @contract: docs/design/client-contract.md (§1.2,§5-§6) & protocol/client-contract/budget_params.json,parity_matrix.json — keep Windows/macOS symmetric
//! Embedded Rust Core session host for Windows Tauri (`StarDiveDesktop.exe`).
//!
//! Runs `Client<PrioritizedWsTransport>` on a dedicated worker thread connected
//! directly to `BrainManager`'s resident local WebSocket endpoint
//! (`ws://127.0.0.1:<port>/v1/session`) so `task`, `live`, frames, 20 ms raw
//! WASAPI audio, native WASAPI voice playback, and `memory.set` all share one
//! persistent authenticated WebSocket connection:
//! - Zero probe EXE or external `stardive-windows.exe` cold spawns.
//! - Bidirectional `owner_nonce` / `owner_proof` HMAC-SHA256 handshake + recipient
//!   disclosure check on connect.
//! - Strict control-over-media backpressure isolation (`max_in_flight_video = 16`,
//!   `max_in_flight_audio = 64`), with explicit error propagation and reconnect.
//! - Uplink 20 ms (960 B) raw PCM16LE directly over WS binary kind 2 (`MediaKind::AudioIn`).
//! - Downlink agent voice directly over WS binary kind 3 (`MediaKind::VoiceOut`) into
//!   in-process `NativeVoicePlayer` (WASAPI render thread) — zero 500 ms Base64 chunks
//!   and zero WebView2 `AudioContext` playback.
//! - Native multi-turn context inside the resident Brain synced via `memory.set`
//!   (no legacy context-pipe process-to-process shuffling).

#![allow(dead_code)]

use std::collections::{BTreeMap, HashSet};
use std::fs;
use std::os::windows::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
use std::sync::{Arc, Condvar, Mutex, mpsc};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use freefall_client_core::backend::SampleResult;
use freefall_client_core::backpressure::{BackpressureConfig, PrioritizedSender, PrioritizedWsTransport};
use freefall_client_core::disclosure;
use freefall_client_core::final_gate::RunInterrupt;
use freefall_client_core::pacing::{Decision as PaceDecision, FramePacer, LOCAL_SAMPLE_INTERVAL};
use freefall_client_core::privacy::CaptureScope;
use freefall_client_core::protocol::brain::Speaker;
use freefall_client_core::protocol::{BrainEvent, CommandResult, ErrorEvent, Mode, SessionCreated};
use freefall_client_core::safety::PointerTolerance;
use freefall_client_core::session::{Client, ClientConfig};
use freefall_windows::win::audio::{NativeAudioService, NativeVoicePlayer, SharedVoiceOutput};
use freefall_windows::win::overlay::NativeOverlayService;
use freefall_windows::win::{interrupt::InputRun, monitor::Monitor};
use serde_json::{Value, json};
use tauri::{AppHandle, Emitter, Manager};
use windows::Win32::Foundation::{HLOCAL, LocalFree};
use windows::Win32::Security::Cryptography::{
    CRYPT_INTEGER_BLOB, CRYPTPROTECT_UI_FORBIDDEN, CryptProtectData, CryptUnprotectData,
};

use crate::brain_manager::{BrainFingerprint, BrainManager, BrainRuntimePaths};
use crate::confirmation::{self, Card};
use crate::live_mic::{LiveMic, MicUpdate, negotiate_playback};
use crate::{desktop_enum, island, journal, storage};

const RAIXIS_SEED: &str = "raixis:doubao-seed-2-2-turbo";
const RAIXIS_QWEN_LIVE: &str = "raixis-realtime:qwen3.8-omni-flash-realtime";
const RAIXIS_REALTIME_LIVE: &str = "raixis-realtime:1.3.0.0";

/// True when `live_provider` routes to StarDive Qwen fast-brain (aligned 1:1
/// with macOS `LiveProviders.isStarDive`).
pub(crate) fn is_stardive_live_provider(spec: Option<&str>) -> bool {
    let Some(raw) = spec.map(str::trim).filter(|s| !s.is_empty()) else {
        return false;
    };
    raw == "qwen-direct" || raw == RAIXIS_QWEN_LIVE || raw.starts_with("qwen-direct:")
}

/// True when the active session should emit `32x32`-aligned StarDive cruise
/// frames (`CAP-VISION-01`) so Brain hits `passthrough_jpeg` zero-reencode.
///
/// Gated to `Mode::Drive` because Windows `Mode::Background` does not advertise
/// `seed.direct` (`direct_ws_drive_client` requires Drive), so Brain's
/// `LiveStep.valid` / `stale()` enforces identical cruise & inspect dimensions
/// in Background mode.
pub(crate) fn should_align_cruise(mode: Mode, live_provider: Option<&str>) -> bool {
    mode == Mode::Drive && is_stardive_live_provider(live_provider)
}
const CONNECT_TIMEOUT: Duration = Duration::from_secs(5);
const LIVE_START_TIMEOUT: Duration = Duration::from_secs(15);
const LIVE_STOP_DRAIN_TIMEOUT: Duration = Duration::from_millis(500);
const LIVE_TURN_HANDOFF_WINDOW: Duration = Duration::from_secs(3);
const SHUTDOWN_JOIN_TIMEOUT: Duration = Duration::from_millis(1500);
const IDLE_UI_INITIAL_ACK_TIMEOUT: Duration = Duration::from_secs(5);
const IDLE_UI_QUIET_SETTLE: Duration = Duration::from_millis(600);
const ACTION_IDLE_CONFIRM: Duration = Duration::from_millis(80);
const HISTORY_LIMIT: usize = 200;
const MEMORY_ENTRY_LIMIT: usize = 12;
const GLOBAL_MEMORY_FILE: &str = "memory.bin";
const GLOBAL_MEMORY_TAG: &str = "stardive-memory-global-v1\0";
const GLOBAL_MEMORY_PENDING_TAG: &str = "stardive-memory-global-pending-v1\0";
const LEGACY_MEMORY_PROVIDERS: &[&str] = &[
    "raixis",
    "ark",
    "ollama",
    "openai-compatible",
    "deepseek",
    "bailian",
    "openai",
    "anthropic",
    "gemini",
    "openrouter",
    "chatgpt",
];
const LIVE_RECONNECT_BACKOFFS_MS: [u64; 3] = [300, 800, 1800];
const LIVE_RECONNECT_SLICE: Duration = Duration::from_millis(25);
const MAX_PROBLEM_CHARS: usize = 600;
const MAX_SPEAKER_PROFILE_BYTES: u64 = 64 * 1024;
const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x400;
const WINDOWS_SPEAKER_PROFILE_FILE: &str = "speaker-eres2netv2-v1.bin";
const PENDING_MEMORY_CLEAR_FILE: &str = "pending-memory-clear.flag";
pub const RAIXIS_PROFILE_TTL: Duration = Duration::from_secs(60);

fn normalize_speaker_mic_uid(raw: Option<&str>) -> Option<&str> {
    let trimmed = raw?.trim();
    if trimmed.is_empty() || trimmed == "default" {
        None
    } else {
        Some(trimmed)
    }
}

pub(crate) fn windows_speaker_profile_paths(service_home: &Path, mic_uid: Option<&str>) -> (PathBuf, Option<PathBuf>) {
    let dir = service_home.join(".stardive");
    let legacy = dir.join(WINDOWS_SPEAKER_PROFILE_FILE);
    match normalize_speaker_mic_uid(mic_uid) {
        Some(uid) => {
            let digest = freefall_client_core::owner::sha256_hex(uid.as_bytes());
            let scoped = dir.join(format!("speaker-eres2netv2-v1-{}.bin", &digest[..24]));
            (scoped, Some(legacy))
        }
        None => (legacy, None),
    }
}

const MAX_PENDING_MEMORY_CLEAR_BYTES: u64 = 4096;

fn pending_memory_clear_path(service_home: &Path) -> PathBuf {
    service_home.join(".stardive").join(PENDING_MEMORY_CLEAR_FILE)
}

pub(crate) fn mark_pending_memory_clear(service_home: &Path) {
    let dir = service_home.join(".stardive");
    if is_symlink_or_reparse(service_home) || is_symlink_or_reparse(&dir) {
        return;
    }
    let _ = fs::create_dir_all(&dir);
    let path = pending_memory_clear_path(service_home);
    if !is_symlink_or_reparse(&path) {
        let _ = fs::write(&path, b"1");
    }
}

pub(crate) fn has_pending_memory_clear(service_home: &Path) -> bool {
    let dir = service_home.join(".stardive");
    let path = pending_memory_clear_path(service_home);
    if is_symlink_or_reparse(service_home) || is_symlink_or_reparse(&dir) || is_symlink_or_reparse(&path) {
        return false;
    }
    fs::symlink_metadata(&path)
        .is_ok_and(|meta| meta.is_file() && meta.len() > 0 && meta.len() <= MAX_PENDING_MEMORY_CLEAR_BYTES)
}

pub(crate) fn clear_pending_memory_clear(service_home: &Path) {
    let dir = service_home.join(".stardive");
    if is_symlink_or_reparse(service_home) || is_symlink_or_reparse(&dir) {
        return;
    }
    let path = pending_memory_clear_path(service_home);
    if !is_symlink_or_reparse(&path) {
        let _ = fs::remove_file(&path);
    }
}

/// Only cloud Live is supported. On-device recognition is push-to-talk only.
pub(crate) fn validate_live_speech_mode(speech: &str) -> Result<(), String> {
    match speech.trim() {
        "raixis-live" => Ok(()),
        "local-live" => Err("本机转写不支持连续语音，请使用单次录音。".into()),
        _ => Err("StarDive 仅支持通过锐识网关使用连续语音。".into()),
    }
}

fn is_symlink_or_reparse(path: &Path) -> bool {
    fs::symlink_metadata(path)
        .is_ok_and(|m| m.file_type().is_symlink() || (m.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT) != 0)
}

/// Zero a byte slice using volatile stores + compiler fence so LTO / dead-store
/// elimination cannot optimize away scrubbing of decrypted secrets or memory payloads.
fn zeroize_bytes(buf: &mut [u8]) {
    for byte in buf.iter_mut() {
        // SAFETY: `byte` is a valid mutable reference to an element of `buf`.
        unsafe { std::ptr::write_volatile(byte, 0) };
    }
    std::sync::atomic::compiler_fence(Ordering::SeqCst);
}

/// Validate `req["speaker"]` (`"off"` / `"session"` / `"saved"`) consistently with `bridge.py`.
/// Python `session.py:_windows_speaker_encoder` dynamically reads `profile.enabled` from the
/// DPAPI profile on each `live.start`, so speaker changes never require restarting the resident Brain.
pub(crate) fn validate_speaker_mode(req: &Value, service_home: &Path) -> Result<String, String> {
    let speaker = match req.get("speaker") {
        None | Some(Value::Null) => "off",
        Some(Value::String(s)) => s.trim(),
        Some(_) => return Err("请重新选择说话人校验模式。".into()),
    };
    if !matches!(speaker, "off" | "session" | "saved") {
        return Err("请重新选择说话人校验模式。".into());
    }
    if speaker == "saved" {
        let dir = service_home.join(".stardive");
        if is_symlink_or_reparse(service_home) || is_symlink_or_reparse(&dir) {
            return Err("声纹文件目录异常，请重新录入声纹。".into());
        }
        let mic_uid = req.get("micProfile").and_then(Value::as_str);
        let (primary, fallback) = windows_speaker_profile_paths(service_home, mic_uid);
        let mut found_valid = false;
        for candidate in std::iter::once(&primary).chain(fallback.as_ref()) {
            if is_symlink_or_reparse(candidate) {
                return Err("声纹文件目录异常，请重新录入声纹。".into());
            }
            if let Ok(meta) = fs::symlink_metadata(candidate)
                && meta.is_file()
                && meta.len() > 0
                && meta.len() <= MAX_SPEAKER_PROFILE_BYTES
            {
                found_valid = true;
                break;
            }
        }
        if !found_valid {
            return Err("请先在语音设置里录入声纹，或改为仅本次通话。".into());
        }
    }
    Ok(speaker.to_string())
}

fn parse_amount(v: &Value) -> f64 {
    match v {
        Value::Number(n) => n.as_f64().filter(|x| x.is_finite()).unwrap_or(0.0),
        Value::String(s) => s.trim().parse::<f64>().ok().filter(|x| x.is_finite()).unwrap_or(0.0),
        _ => 0.0,
    }
}

fn contains_cjk(text: &str) -> bool {
    text.chars().any(|c| {
        let u = c as u32;
        (0x3400..=0x4DBF).contains(&u)
            || (0x4E00..=0x9FFF).contains(&u)
            || (0xF900..=0xFAFF).contains(&u)
            || (0x20000..=0x2CEAF).contains(&u)
    })
}

fn contains_ascii_token(haystack: &str, needle: &str) -> bool {
    let h = haystack.as_bytes();
    let n = needle.as_bytes();
    if n.is_empty() || h.len() < n.len() {
        return false;
    }
    let is_word = |b: u8| b.is_ascii_alphanumeric() || b == b'_';
    for start in 0..=(h.len() - n.len()) {
        if h[start..start + n.len()].eq_ignore_ascii_case(n) {
            let prev_ok = start == 0 || !is_word(h[start - 1]);
            let next_ok = start + n.len() == h.len() || !is_word(h[start + n.len()]);
            if prev_ok && next_ok {
                return true;
            }
        }
    }
    false
}

fn contains_http_status(haystack: &str, code: &str) -> bool {
    let lower = haystack.to_ascii_lowercase();
    let cleaned = lower.replace("upstream http 401", "");
    for prefix in ["http ", "http/1.1 ", "http/1.0 ", "http/2 "] {
        let pattern = format!("{prefix}{code}");
        let bytes = cleaned.as_bytes();
        let pat = pattern.as_bytes();
        if bytes.len() < pat.len() {
            continue;
        }
        for start in 0..=(bytes.len() - pat.len()) {
            if &bytes[start..start + pat.len()] == pat {
                let prev_ok = start == 0 || !bytes[start - 1].is_ascii_alphanumeric();
                let next_idx = start + pat.len();
                let next_ok = next_idx == bytes.len() || !bytes[next_idx].is_ascii_digit();
                if prev_ok && next_ok {
                    return true;
                }
            }
        }
    }
    false
}

fn has_structured_auth_code(text: &str) -> bool {
    contains_http_status(text, "401")
        || contains_ascii_token(text, "4401")
        || contains_ascii_token(text, "unauthorized")
        || contains_ascii_token(text, "auth_expired")
}

fn has_structured_credit_code(text: &str) -> bool {
    contains_http_status(text, "402")
        || contains_ascii_token(text, "4402")
        || contains_ascii_token(text, "insufficient_credits")
}

pub fn is_auth_or_billing_error(msg: &str) -> bool {
    let trimmed = msg.trim();
    has_structured_auth_code(trimmed)
        || has_structured_credit_code(trimmed)
        || trimmed.contains("积分不足")
        || trimmed.contains("积分或余额")
        || trimmed.contains("欠费")
        || trimmed.contains("登录已过期")
        || trimmed.contains("重新登录")
        || trimmed.contains("未登录")
}

fn mark_raixis_profile_stale(profile: &Arc<Mutex<AccountState>>) {
    if let Ok(mut state) = profile.lock() {
        state.invalidate();
    }
}

/// Cached Raixis account status synced from `whoami` / `login` / `logout`.
#[derive(Debug, Clone)]
pub struct RaixisProfile {
    pub signed: bool,
    pub funnel_key: String,
    pub expired: bool,
    pub realtime: bool,
    pub qwen_realtime: bool,
    pub credits: f64,
    pub debt: f64,
    pub fetched_at: Instant,
    pub stale: bool,
}

impl Default for RaixisProfile {
    fn default() -> Self {
        Self {
            signed: false,
            funnel_key: String::new(),
            expired: false,
            realtime: false,
            qwen_realtime: false,
            credits: 0.0,
            debt: 0.0,
            fetched_at: Instant::now(),
            stale: false,
        }
    }
}

impl RaixisProfile {
    pub fn from_bridge_value(v: &Value) -> Self {
        Self {
            signed: v["signed"].as_bool().unwrap_or(false),
            funnel_key: v["funnelKey"].as_str().unwrap_or_default().to_owned(),
            expired: v["expired"].as_bool().unwrap_or(false),
            realtime: v["realtime"].as_bool().unwrap_or(false),
            qwen_realtime: v["qwenRealtime"].as_bool().unwrap_or(false),
            credits: parse_amount(&v["credits"]),
            debt: parse_amount(&v["debt"]),
            fetched_at: Instant::now(),
            stale: false,
        }
    }

    pub fn is_stale(&self, ttl: Duration) -> bool {
        self.stale || self.fetched_at.elapsed() >= ttl
    }

    pub fn needs_refresh(&self, ttl: Duration) -> bool {
        !self.signed || self.debt > 0.0 || self.credits <= 0.0 || self.is_stale(ttl)
    }

    fn same_access(&self, other: &Self) -> bool {
        self.signed == other.signed
            && self.expired == other.expired
            && self.realtime == other.realtime
            && self.qwen_realtime == other.qwen_realtime
            && self.can_spend() == other.can_spend()
    }

    fn can_spend(&self) -> bool {
        self.credits > 0.0 && self.debt <= 0.0
    }

    pub fn validate_for_run_code(&self) -> Result<(), (&'static str, String)> {
        if !self.signed {
            return Err((
                "auth_expired",
                if self.expired {
                    "登录已过期，请重新登录锐识账号。".into()
                } else {
                    "请先登录锐识账号".into()
                },
            ));
        }
        if self.debt > 0.0 || self.credits <= 0.0 {
            return Err(("insufficient_credits", "锐识积分不足或存在欠费，请检查账号。".into()));
        }
        Ok(())
    }

    pub fn validate_for_run(&self) -> Result<(), String> {
        self.validate_for_run_code().map_err(|(_, msg)| msg)
    }
}

#[derive(Clone, Copy)]
pub(crate) struct AccountLookup {
    revision: u64,
    order: u64,
}

/// Login and logout invalidate old reads. Within a login, remember the newest successful request.
#[derive(Default)]
struct AccountState {
    revision: u64,
    issued: u64,
    accepted: u64,
    invalidated_through: u64,
    waiting_displays: std::collections::BTreeMap<u64, Option<Arc<Value>>>,
    profile: Option<RaixisProfile>,
}

impl AccountState {
    fn begin(&mut self) -> AccountLookup {
        self.issued += 1;
        AccountLookup {
            revision: self.revision,
            order: self.issued,
        }
    }

    fn lookup_for_recording(&mut self, expected: u64) -> Result<AccountLookup, String> {
        // A hosted single transcription always checks the current account, even with a fresh cache.
        self.check(expected)?;
        Ok(self.begin())
    }

    fn lookup_for_run(&mut self, expected: u64) -> Result<Option<AccountLookup>, String> {
        self.check(expected)?;
        if self
            .profile
            .as_ref()
            .is_some_and(|p| !p.needs_refresh(RAIXIS_PROFILE_TTL))
        {
            return Ok(None);
        }
        Ok(Some(self.begin()))
    }

    fn check(&self, expected: u64) -> Result<(), String> {
        if self.revision != expected {
            return Err("账号已更改，请重新开始。".into());
        }
        Ok(())
    }

    fn finish(&mut self, lookup: AccountLookup, profile: Option<RaixisProfile>) -> Result<(), String> {
        self.check(lookup.revision)?;
        let Some(incoming) = profile else {
            return Ok(());
        };
        if lookup.order <= self.invalidated_through {
            return Err("账号状态已更新，请重新检查。".into());
        }
        if lookup.order <= self.accepted {
            // A concurrent page refresh must not reject a usable task just because its balance changed.
            if self.profile.as_ref().is_some_and(|p| p.same_access(&incoming)) {
                return Ok(());
            }
            return Err("账号状态已更新，请重新检查。".into());
        }
        self.accepted = lookup.order;
        self.profile = Some(incoming);
        Ok(())
    }

    fn begin_display(&mut self) -> AccountLookup {
        let lookup = self.begin();
        self.waiting_displays.insert(lookup.order, None);
        lookup
    }

    // Only retain the balance breakdown for older settings reads still in flight.
    // No names, identifiers or complete bridge replies are held here.
    fn finish_response(
        &mut self,
        lookup: AccountLookup,
        result: &Result<Value, String>,
    ) -> Result<Option<Arc<Value>>, String> {
        let newer = self.waiting_displays.remove(&lookup.order).flatten();
        self.finish(lookup, result.as_ref().ok().map(RaixisProfile::from_bridge_value))?;
        if lookup.order == self.accepted
            && let Ok(value) = result
        {
            let mut waiting = self.waiting_displays.range_mut(..lookup.order).peekable();
            if waiting.peek().is_some() {
                let details = Arc::new(Self::display_details(value));
                for (_, pending) in waiting {
                    *pending = Some(Arc::clone(&details));
                }
            }
        }
        Ok(newer)
    }

    fn display_details(value: &Value) -> Value {
        let mut details = json!({});
        for key in ["timedCredits", "timedCreditsExpiresAt"] {
            if let Some(field) = value.get(key) {
                details[key] = field.clone();
            }
        }
        if let Some(unlock) = value.get("onboardingUnlock") {
            details["onboardingUnlock"] = if unlock.is_object() {
                let mut visible = json!({});
                for key in [
                    "status",
                    "remaining_credits",
                    "unlocked_credits",
                    "total_unlockable",
                    "total_valid_calls",
                    "next_stage",
                    "next_reward_credits",
                ] {
                    if let Some(field) = unlock.get(key) {
                        visible[key] = field.clone();
                    }
                }
                visible
            } else {
                Value::Null
            };
        }
        details
    }

    fn finish_display(&mut self, lookup: AccountLookup, result: Result<Value, String>) -> Result<Value, String> {
        let newer = self.finish_response(lookup, &result)?;
        let mut view = result?;
        if lookup.order < self.accepted
            && let Some(current) = self.profile.as_ref().filter(|p| p.signed)
        {
            let changed =
                parse_amount(&view["credits"]) != current.credits || parse_amount(&view["debt"]) != current.debt;
            let different_details = newer.as_deref().is_some_and(|d| *d != Self::display_details(&view));
            if current.funnel_key != view["funnelKey"].as_str().unwrap_or_default()
                || ((changed || different_details) && current.funnel_key.is_empty())
            {
                return Err("账号状态已更新，请重新检查。".into());
            }
            if !changed && !different_details {
                return Ok(view);
            }
            view["credits"] = json!(current.credits);
            view["debt"] = json!(current.debt);
            if let Some(fields) = view.as_object_mut() {
                for key in ["timedCredits", "timedCreditsExpiresAt", "onboardingUnlock"] {
                    if let Some(value) = newer.as_ref().and_then(|d| d.get(key)) {
                        fields.insert(key.to_owned(), value.clone());
                    } else {
                        fields.remove(key);
                    }
                }
            }
        }
        Ok(view)
    }

    fn invalidate(&mut self) {
        self.waiting_displays.clear();
        // A balance read begun before this event cannot make the cache fresh.
        // This does not change which login owns a reserved task.
        self.invalidated_through = self.issued;
        if let Some(p) = self.profile.as_mut() {
            p.stale = true;
        }
    }

    fn replace(&mut self, profile: Option<RaixisProfile>) {
        self.waiting_displays.clear();
        self.revision = self.revision.wrapping_add(1);
        self.profile = profile;
    }
}

/// Active direct 20 ms WS binary audio uplink handle used by the WASAPI capture thread.
/// Exact post-visibility non-zero audio sequences eligible to authorize or decline a confirmation card
/// (1:1 parity with macOS `ClientSession.decisionAudio: Set<UInt32>`).
struct DecisionAudio {
    allow_from: Instant,
    deadline: Instant,
    post_settle: HashSet<u32>,
    post_open: HashSet<u32>,
}

/// Uses a dedicated per-live-run bounded error channel (`SyncSender<String>`) instead of
/// cloning `HostCmd`'s `cmd_tx`, so dropping `SessionHost.cmd_tx` on shutdown always closes
/// the worker command channel cleanly without deadlocking.
struct LiveAudioBridge {
    run: RunInterrupt,
    stream_id: String,
    sender: Mutex<PrioritizedSender>,
    started: Instant,
    seq: AtomicU32,
    decision_audio: Mutex<Option<DecisionAudio>>,
    active: AtomicBool,
    can_play: bool,
    error_tx: mpsc::SyncSender<String>,
}

impl LiveAudioBridge {
    fn clear_pending_audio(&self) {
        let sender = self.sender.lock().ok().map(|g| g.clone());
        if let Some(tx) = sender {
            tx.clear_pending_audio();
        }
    }

    fn rebind_sender(&self, next: PrioritizedSender) {
        if let Ok(mut guard) = self.sender.lock() {
            *guard = next;
        }
    }

    fn arm_decision_audio(&self, allow_from: Instant, deadline: Instant) {
        if let Ok(mut guard) = self.decision_audio.lock() {
            *guard = Some(DecisionAudio {
                allow_from,
                deadline,
                post_settle: HashSet::new(),
                post_open: HashSet::new(),
            });
        }
    }

    fn clear_decision_audio(&self) {
        if let Ok(mut guard) = self.decision_audio.lock() {
            *guard = None;
        }
    }

    fn take_decision_audio(&self, seq: u32, approved: bool) -> bool {
        let Ok(mut guard) = self.decision_audio.lock() else {
            return false;
        };
        let Some(da) = guard.as_mut() else {
            return false;
        };
        if approved {
            da.post_settle.remove(&seq)
        } else {
            da.post_open.remove(&seq)
        }
    }

    fn send_20ms(&self, stream_id: &str, pcm: &[u8]) {
        if self.run.stopped()
            || stream_id != self.stream_id
            || !self.active.load(Ordering::Acquire)
            || pcm.len() != freefall_windows::audio::LIVE_PACKET_BYTES
        {
            return;
        }
        let seq = self.seq.fetch_add(1, Ordering::Relaxed).wrapping_add(1).max(1);
        let has_signal = pcm
            .as_chunks::<2>()
            .0
            .iter()
            .any(|b| i16::from_le_bytes(*b).unsigned_abs() > 32);
        if has_signal
            && let Ok(mut guard) = self.decision_audio.lock()
            && let Some(da) = guard.as_mut()
        {
            let now = Instant::now();
            if now < da.deadline {
                if da.post_open.len() >= 4096 {
                    da.post_open.clear();
                }
                da.post_open.insert(seq);
                if now >= da.allow_from {
                    if da.post_settle.len() >= 4096 {
                        da.post_settle.clear();
                    }
                    da.post_settle.insert(seq);
                }
            }
        }
        let Ok(sender) = self.sender.lock().map(|g| g.clone()) else {
            return;
        };
        let ts = self.started.elapsed().as_secs_f64();
        if let Err(err) = sender.send_audio_pcm16(ts, seq, pcm) {
            self.active.store(false, Ordering::Release);
            let _ = self.error_tx.try_send(err);
        }
    }
}

type Active = Arc<Mutex<Option<Arc<Run>>>>;

struct Run {
    desktop: std::sync::OnceLock<Arc<freefall_windows::win::desktop_guard::DesktopGuard>>,
    input: InputRun,
    monitor: Mutex<Option<Monitor>>,
    sender: Mutex<Option<PrioritizedSender>>,
    stop_reason: Mutex<Option<String>>,
    wake: mpsc::Sender<Instant>,
    is_idle_ui: bool,
}

fn format_cancel_notice(reason: &str) -> String {
    match reason {
        "display_off" => "已停止：显示器已关闭，已自动暂停聆听。".into(),
        "lock" | "screen_lock" | "session_disconnect" | "system_suspend" => {
            "已停止：系统锁屏或休眠，已自动停止聆听。".into()
        }
        other => other.to_string(),
    }
}

impl Run {
    fn interrupt(&self) {
        self.interrupt_with_reason(None);
    }

    fn interrupt_with_reason(&self, reason: Option<&str>) {
        if let Some(why) = reason
            && let Ok(mut slot) = self.stop_reason.lock()
            && slot.is_none()
        {
            *slot = Some(why.to_string());
        }
        // No window calls, socket writes or OS input on the low-level hook.
        if self.input.token.stop() {
            let _ = self.wake.send(Instant::now());
        }
    }

    fn desktop_reason(&self) -> Option<&'static str> {
        self.desktop.get()?.reason().map(|reason| reason.message())
    }

    fn cancel_notice(&self) -> Option<String> {
        if let Ok(slot) = self.stop_reason.lock()
            && let Some(why) = slot.as_deref()
        {
            return Some(format_cancel_notice(why));
        }
        self.desktop_reason().map(str::to_string)
    }

    fn check(&self) -> Result<(), String> {
        if let Some(guard) = self.desktop.get() {
            if let Err(reason) = guard.session_ok() {
                self.interrupt();
                return Err(reason.message().into());
            }
        } else if let Err(msg) = freefall_windows::win::desktop_guard::require_session() {
            self.interrupt();
            return Err(msg);
        }
        self.input.token.check().map_err(|_| {
            self.cancel_notice()
                .unwrap_or_else(|| "已停止。已派发的操作结果待核对。".into())
        })
    }

    fn finish(&self, slot: &mut Option<PersistentSession>, result: Result<Value, String>) -> Result<Value, String> {
        // The final probe itself can revoke the run. Dispose its session
        // in the same pass, before a later task can see the slot.
        let status = self.check();
        if status.is_err() || result.is_err() {
            self.input.scoped(|| {
                if self.input.token.stopped()
                    && let Some(s) = slot.as_mut()
                {
                    let _ = s.client.send_user_stop();
                }
                slot.take();
            });
        }
        status?;
        result
    }

    fn bind(self: &Arc<Self>, session: &mut PersistentSession) -> Result<(), String> {
        let interrupts_on_input = session.key.mode == Mode::Drive;
        let client = &mut session.client;
        client.final_gate().bind_run(self.input.token.clone());
        freefall_windows::win::monitor::attach_final_gate(
            client.final_gate(),
            client.started_at(),
            interrupts_on_input,
        );
        let weak = Arc::downgrade(self);
        client.set_user_monitor(Box::new(move || {
            weak.upgrade()
                .and_then(|r| r.monitor.lock().ok()?.as_ref().map(Monitor::drain))
                .unwrap_or_default()
        }));
        let mut sender = self.sender.lock().unwrap_or_else(|e| e.into_inner());
        self.check()?;
        session
            .sender
            .bind_emergency(self.input.token.clone(), client.emergency_notice())?;
        *sender = Some(session.sender.clone());
        Ok(())
    }
}
/// Both workers exist before the task can post input. Creating a thread
/// after revocation can delay key-up delivery, even with an idle session.
/// Neither a blocked native release nor a blocked notification stalls the other.
fn prepare_cleanup(
    rx: mpsc::Receiver<Instant>,
    token: RunInterrupt,
    release: impl FnOnce() -> bool + Send + 'static,
    cancel: impl FnOnce() + Send + 'static,
) -> Result<JoinHandle<()>, String> {
    let (notify, pending) = mpsc::channel();
    let notifications = thread::Builder::new()
        .name("stardive-stop-notify".into())
        .spawn(move || {
            if pending.recv().is_ok() {
                cancel();
            }
        })
        .map_err(|_| "无法启动停止通知线程")?;
    thread::Builder::new()
        .name("stardive-release".into())
        .spawn(move || {
            let Ok(start) = rx.recv() else { return };
            let stopped = token.stopped();
            if stopped {
                let _ = notify.send(());
            }
            drop(notify);
            // A normal return can also leave a partially posted chord.
            let released = release();
            if stopped {
                eprintln!(
                    "emergency release ok={released} elapsed_us={}",
                    start.elapsed().as_micros()
                );
            } else if !released {
                eprintln!("input release unverified");
            }
            let _ = notifications.join();
        })
        .map_err(|_| "无法启动安全释放线程".into())
}

/// Reserved at IPC entry, before account lookup or connecting to the brain.
/// Keep the next run out until the previous release thread has finished.
pub(super) struct Reservation {
    pub(super) account_revision: Option<u64>,
    active: Active,
    active_cleared: Arc<Condvar>,
    run: Arc<Run>,
    cleanup: Option<JoinHandle<()>>,
}

impl Reservation {
    pub(super) fn monitor(&self, background: bool) -> Result<(), String> {
        self.run.check()?;
        let weak = Arc::downgrade(&self.run);
        let monitor = Monitor::start_for_run(background, move || {
            if let Some(run) = weak.upgrade() {
                run.interrupt();
            }
        })
        .map_err(|_| freefall_windows::win::desktop_guard::Reason::Monitor.message())?;
        let _ = self.run.desktop.set(monitor.guard());
        *self.run.monitor.lock().unwrap_or_else(|e| e.into_inner()) = Some(monitor);
        self.run.check()
    }
}

impl Drop for Reservation {
    fn drop(&mut self) {
        self.run.monitor.lock().unwrap_or_else(|e| e.into_inner()).take();
        let _ = self.run.wake.send(Instant::now());
        if let Some(handle) = self.cleanup.take() {
            let _ = handle.join();
        }
        self.active.lock().unwrap_or_else(|e| e.into_inner()).take();
        self.active_cleared.notify_all();
    }
}

enum HostCmd {
    RunTask {
        run: Arc<Run>,
        app: AppHandle,
        req: Value,
        reply: mpsc::SyncSender<Result<Value, String>>,
    },
    RunLive {
        run: Arc<Run>,
        app: AppHandle,
        req: Value,
        reply: mpsc::SyncSender<Result<Value, String>>,
    },
    LiveAudio {
        stream_id: String,
        active: bool,
        by_idle_silence: bool,
    },
    StopTask,
    LiveText {
        stream_id: String,
        text: String,
    },
    DismissInk {
        latest: bool,
    },
    ConfirmDecision {
        confirm_id: String,
        approved: bool,
    },
    ConfirmText {
        confirm_id: String,
        text: String,
        reply: mpsc::SyncSender<Result<&'static str, String>>,
    },
    UiAction {
        app: AppHandle,
        action: freefall_client_core::protocol::UiAction,
    },
    AnswerInsert {
        app: AppHandle,
        text: String,
    },
    MemorySync {
        provider: String,
        text: String,
        enabled: Option<bool>,
        clear: Option<bool>,
    },
    Disconnect,
    Shutdown,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct SessionKey {
    brain_pid: u32,
    ws_url: String,
    mode: Mode,
    scope_tag: String,
    confirm_risky: bool,
    pointer_tolerance: String,
    drawing_on: bool,
    draw_visible: bool,
    seed_direct: bool,
    allows_app_quit: bool,
}

#[allow(clippy::too_many_arguments)]
fn build_session_key(
    brain_pid: u32,
    ws_url: &str,
    mode: Mode,
    scope_tag: &str,
    confirm_risky: bool,
    pointer_tolerance: &str,
    drawing_on: bool,
    draw_visible: bool,
    seed_direct: bool,
    allows_app_quit: bool,
) -> SessionKey {
    SessionKey {
        brain_pid,
        ws_url: ws_url.to_owned(),
        mode,
        scope_tag: scope_tag.to_owned(),
        confirm_risky,
        pointer_tolerance: pointer_tolerance.to_owned(),
        drawing_on,
        draw_visible,
        seed_direct,
        allows_app_quit,
    }
}

/// Interactive owner desktop opt-in for `app.quit` (`R-QUIT-01` / `CAP-QUIT-01`),
/// symmetric with macOS `AppState`: requires a non-blank `owner_token` and never
/// opts in for demo, first-look, quiet, self-test, or shutting-down sessions.
fn allows_app_quit_for_request(req: &Value, owner_token: Option<&str>) -> bool {
    owner_token.is_some_and(|t| !t.trim().is_empty())
        && req["demo"].as_bool() != Some(true)
        && req["firstLook"].as_bool() != Some(true)
        && req["quiet"].as_bool() != Some(true)
        && req["selfTest"].as_bool() != Some(true)
        && !crate::is_shutting_down()
}

fn is_app_quit_result(res: &Result<Value, String>) -> bool {
    res.as_ref().is_ok_and(|v| v["app_quit"] == true)
}

/// macOS `configureLiveCapabilities`: `seedDirect = !usesRaixis || hostedStarDive`.
fn seed_direct_for(provider: &str, qwen_realtime: bool) -> bool {
    provider != "raixis" || qwen_realtime
}

/// Windows retires its animated action-execution pointer VFX overlay (Direct2D glass cursor,
/// icy wake ribbon, and click-arrival ripple). macOS does not render animated action-execution
/// cursor/wake/ripple VFX (its `showBuddy` toggle only controls static `LandingPointer` target
/// previews on non-direct safety checks and `point` annotations), whereas Windows has no
/// `LandingPointer` preview and already gates screen annotations separately via `#drawingOn`.
/// Legacy `"pointer": true` / `"pointer_visual": true` payloads from upgraded profiles are ignored.
fn pointer_visual_for_request(_req: &Value) -> bool {
    false
}

fn prepare_reused_client<T: freefall_client_core::transport::Transport>(
    client: &mut Client<T>,
    mode: Mode,
    tolerance_str: &str,
    voice_output: Box<dyn freefall_client_core::session::VoiceOutput>,
) -> bool {
    client.stop_capture();
    client.flush_voice();
    if !drain_live_backlog(client) {
        return false;
    }
    client.reset_stopped_for_new_run();
    let _ = client.take_escape_pressed();
    let _ = client.take_action_posted_at();
    let _ = client.drain_dialogue_diagnostics();
    client.set_voice_output(voice_output);
    if mode == Mode::Drive {
        client.set_pointer_tolerance(match tolerance_str {
            "sensitive" => PointerTolerance::Sensitive,
            "assistive" => PointerTolerance::Assistive,
            _ => PointerTolerance::Standard,
        });
    }
    true
}

pub(crate) fn live_reconnect_delay(attempt: usize) -> Option<Duration> {
    LIVE_RECONNECT_BACKOFFS_MS
        .get(attempt)
        .copied()
        .map(Duration::from_millis)
}

pub(crate) fn is_terminal_live_rejection_code(code: &str) -> bool {
    matches!(
        code.trim(),
        "auth_expired"
            | "insufficient_credits"
            | "missing_key"
            | "invalid_model"
            | "content_filter"
            | "rate_limited"
            | "another_stardive"
            | "unauthorized"
            | "forbidden"
            | "owner_mismatch"
            | "raixis_signin"
    )
}

pub(crate) fn is_non_task_auxiliary_error_code(code: &str) -> bool {
    matches!(
        code.trim(),
        "audio" | "audio_busy" | "audio_empty" | "voice_task" | "insert" | "bad_event"
    )
}

fn wire_task_id_key(id: &freefall_client_core::protocol::brain::TaskId) -> Option<String> {
    match id {
        freefall_client_core::protocol::brain::TaskId::Int(n) => Some(n.to_string()),
        freefall_client_core::protocol::brain::TaskId::Str(s) => {
            let trimmed = s.trim();
            (!trimmed.is_empty()).then(|| trimmed.to_string())
        }
    }
}

fn json_task_id_key(id: &Value) -> Option<String> {
    match id {
        Value::Number(n) => Some(n.to_string()),
        Value::String(s) => {
            let trimmed = s.trim();
            (!trimmed.is_empty()).then(|| trimmed.to_string())
        }
        _ => None,
    }
}

fn error_matches_task(error_task_id: Option<&str>, active_task_id: Option<&str>) -> bool {
    match (error_task_id, active_task_id) {
        (Some(err_id), Some(active_id)) => err_id == active_id,
        _ => true,
    }
}

fn take_matching_task_error(
    slot: &mut Option<BrainErrorDecision>,
    task_id: Option<&str>,
) -> Option<BrainErrorDecision> {
    if slot
        .as_ref()
        .is_some_and(|d| d.task_id.is_none() || d.task_id.as_deref() == task_id)
    {
        slot.take()
    } else {
        None
    }
}

pub(crate) fn is_non_terminal_warning_code(code: &str) -> bool {
    matches!(
        code.trim(),
        "speech_fallback" | "voice_fallback" | "step_failed" | "command_failed" | "retry" | "warning"
    )
}

pub(crate) fn is_non_terminal_error_event(e: &ErrorEvent) -> bool {
    // Explicit wire `terminal` flag from the brain takes precedence over legacy heuristics.
    if let Some(terminal) = e.terminal {
        return !terminal;
    }
    // Windows has no local on-device speech fallback recognizer, so `audio` errors with
    // `speech_fallback: true` MUST surface as terminal `voice-settings` errors rather than
    // being swallowed silently (1:1 parity with macOS when `config.onDeviceSpeech == nil`).
    is_non_terminal_warning_code(&e.code)
}

pub(crate) fn is_always_terminal_error_code(code: &str) -> bool {
    is_terminal_live_rejection_code(code)
        || matches!(
            code.trim(),
            "live_error" | "capture_start" | "accessibility" | "screen_unavailable" | "needs_target" | "no_target"
        )
}

pub(crate) fn should_abort_task_immediately(code: &str, task_state_known: bool, live_text: bool) -> bool {
    is_always_terminal_error_code(code)
        || (!task_state_known && live_text && matches!(code.trim(), "task" | "live_error"))
}

pub(crate) fn should_abort_task_event(
    e: &ErrorEvent,
    our_task_id: Option<&str>,
    task_state: Option<&str>,
    live_text: bool,
) -> bool {
    if is_non_terminal_error_event(e) {
        return false;
    }
    let err_tid = e.task_id.as_ref().and_then(wire_task_id_key);
    if !error_matches_task(err_tid.as_deref(), our_task_id) {
        return false;
    }
    if should_abort_task_immediately(&e.code, task_state.is_some(), live_text) {
        return true;
    }
    if task_state == Some("active") {
        // Keep pumping while active so trailing TaskUpdated(stopped/failed) and
        // Label(Paused) frames drain cleanly on the kept-alive socket, and
        // unrelated auxiliary errors never kill an in-flight task.
        return false;
    }
    task_state.is_none() && e.terminal == Some(true) && !is_non_task_auxiliary_error_code(&e.code)
}

pub(crate) fn should_suppress_followup_live_error(code: &str, terminal_rejected: bool) -> bool {
    terminal_rejected || is_always_terminal_error_code(code)
}

fn is_stop_notice_message(msg: &str) -> bool {
    let trimmed = msg.trim();
    matches!(
        trimmed,
        "已停止。" | "已停止。已派发的操作结果待核对。" | "已连续按两次 Esc 停止。"
    ) || trimmed.starts_with("已停止：")
}

/// Pure structured routing metadata for terminal frontend errors (zero prose substring guessing).
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct BrainErrorDecision {
    pub code: String,
    pub text: String,
    pub terminal: bool,
    pub problem_kind: &'static str,
    pub settings_pane: &'static str,
    pub task_id: Option<String>,
}

pub(crate) fn problem_routing_for_code(code: &str, provider: &str) -> (&'static str, &'static str) {
    match code.trim() {
        "raixis_signin" => ("raixis_signin", "account-settings"),
        "auth_expired" | "unauthorized" | "forbidden" => {
            if provider == "raixis" {
                ("raixis_signin", "account-settings")
            } else {
                ("generic", "account-settings")
            }
        }
        "insufficient_credits" | "missing_key" => ("generic", "account-settings"),
        "needs_target" | "no_target" | "capture_start" | "accessibility" | "screen_unavailable" | "permission" => {
            ("needs_target", "privacy-settings")
        }
        "audio" | "audio_busy" | "audio_empty" | "voice_task" => ("generic", "voice-settings"),
        "live_error" | "disconnected" | "network" | "timeout" | "reconnect" | "transport" => ("reconnect", "settings"),
        "task" | "error" | "stopped" | "stuck" | "max_turns" | "unverified" | "instant" | "insert" => {
            ("retry", "settings")
        }
        _ => ("generic", "settings"),
    }
}

pub(crate) fn problem_routing_for_error(
    code: &str,
    category: Option<&str>,
    provider: &str,
) -> (&'static str, &'static str) {
    if let Some(cat) = category.map(str::trim).filter(|c| !c.is_empty()) {
        return match cat {
            "auth" => {
                if provider == "raixis" {
                    ("raixis_signin", "account-settings")
                } else {
                    ("generic", "account-settings")
                }
            }
            "credits" | "config" => ("generic", "account-settings"),
            "permission" => ("needs_target", "privacy-settings"),
            "voice" => ("generic", "voice-settings"),
            "network" => ("reconnect", "settings"),
            "safety" | "task" => ("retry", "settings"),
            _ => ("generic", "settings"),
        };
    }
    problem_routing_for_code(code, provider)
}

pub(crate) fn classify_brain_error_event(e: &ErrorEvent, provider: &str, task_active: bool) -> BrainErrorDecision {
    let norm_code = e.code.trim();
    let text = format_brain_error_with_category(Some(norm_code), e.category.as_deref(), &e.message, provider);
    let (problem_kind, settings_pane) = problem_routing_for_error(norm_code, e.category.as_deref(), provider);
    let terminal = if let Some(explicit) = e.terminal {
        explicit
    } else if is_non_terminal_warning_code(norm_code) {
        false
    } else if is_always_terminal_error_code(norm_code) {
        true
    } else {
        !task_active
    };
    BrainErrorDecision {
        code: norm_code.to_string(),
        text,
        terminal,
        problem_kind,
        settings_pane,
        task_id: e.task_id.as_ref().and_then(wire_task_id_key),
    }
}

pub(crate) fn classify_brain_error(code: &str, message: &str, provider: &str, task_active: bool) -> BrainErrorDecision {
    let ev = ErrorEvent {
        code: code.to_string(),
        message: message.to_string(),
        speech_fallback: None,
        audio_end_id: None,
        terminal: None,
        task_id: None,
        category: None,
    };
    classify_brain_error_event(&ev, provider, task_active)
}

fn live_error_event_payload(stream_id: &str, dec: &BrainErrorDecision, terminal: bool) -> Value {
    json!({
        "stream": stream_id,
        "kind": "turn_error",
        "terminal": terminal,
        "code": dec.code,
        "problemKind": dec.problem_kind,
        "settingsPane": dec.settings_pane,
        "text": dec.text,
    })
}

fn progress_error_event_payload(
    idle_ui: bool,
    journal_id: Option<&Value>,
    dec: &BrainErrorDecision,
    terminal: bool,
) -> Value {
    let mut payload = json!({
        "event": "error",
        "terminal": terminal,
        "code": dec.code,
        "problemKind": dec.problem_kind,
        "settingsPane": dec.settings_pane,
        "text": dec.text,
    });
    if idle_ui {
        payload["idleUi"] = json!(true);
    }
    if let Some(jid) = journal_id {
        payload["journalId"] = jid.clone();
    }
    payload
}

fn emit_task_terminal_error(app: &AppHandle, journal_id: Option<&Value>, code: &str, message: &str, provider: &str) {
    if is_stop_notice_message(message) {
        return;
    }
    let dec = classify_brain_error(code, message, provider, false);
    let _ = app.emit("progress", progress_error_event_payload(false, journal_id, &dec, true));
}

fn emit_live_terminal_error(app: &AppHandle, stream_id: &str, code: &str, message: &str, provider: &str) {
    if is_stop_notice_message(message) {
        return;
    }
    let dec = classify_brain_error(code, message, provider, false);
    let _ = app.emit_to("island", "live", live_error_event_payload(stream_id, &dec, true));
}

#[derive(Clone, Copy)]
struct LiveStateErrorInfo<'a> {
    message: Option<&'a str>,
    code: Option<&'a str>,
    category: Option<&'a str>,
    provider: &'a str,
}

fn take_live_state_terminal_error_coded(
    prev_task_active: bool,
    state_task_active: Option<bool>,
    ended: bool,
    state_error: LiveStateErrorInfo<'_>,
    resuming: bool,
    pending_turn_error: &mut Option<BrainErrorDecision>,
    has_emitted_error: bool,
) -> Option<BrainErrorDecision> {
    if prev_task_active
        && state_task_active == Some(false)
        && let Some(dec) = pending_turn_error.take()
    {
        return Some(dec);
    }
    if !ended {
        return None;
    }
    if let Some(dec) = pending_turn_error.take() {
        return Some(dec);
    }
    if has_emitted_error {
        return None;
    }
    if let Some(err) = state_error.message.filter(|e| !e.is_empty()) {
        let code = state_error.code.unwrap_or("live_error");
        let ev = ErrorEvent {
            code: code.to_string(),
            message: err.to_string(),
            speech_fallback: None,
            audio_end_id: None,
            terminal: Some(true),
            task_id: None,
            category: state_error.category.map(String::from),
        };
        return Some(classify_brain_error_event(&ev, state_error.provider, false));
    }
    if resuming {
        return Some(classify_brain_error(
            "live_error",
            "任务已结束，请重新开启麦克风。",
            state_error.provider,
            false,
        ));
    }
    None
}

#[cfg_attr(not(test), allow(dead_code))]
fn take_live_state_terminal_error(
    prev_task_active: bool,
    state_task_active: Option<bool>,
    ended: bool,
    state_error: Option<&str>,
    resuming: bool,
    pending_turn_error: &mut Option<BrainErrorDecision>,
    has_emitted_error: bool,
) -> Option<BrainErrorDecision> {
    take_live_state_terminal_error_coded(
        prev_task_active,
        state_task_active,
        ended,
        LiveStateErrorInfo {
            message: state_error,
            code: None,
            category: None,
            provider: "raixis",
        },
        resuming,
        pending_turn_error,
        has_emitted_error,
    )
}

pub(crate) fn is_non_retryable_live_error(err: &str) -> bool {
    let trimmed = err.trim();
    if trimmed.is_empty() {
        return false;
    }
    is_auth_or_billing_error(trimmed)
        || contains_ascii_token(trimmed, "another_stardive")
        || contains_ascii_token(trimmed, "1008")
        || trimmed.to_ascii_lowercase().contains("another_stardive")
        || trimmed.contains("only the app that started it")
        || trimmed.contains("未开通")
        || trimmed.contains("连接过多")
}

pub(crate) fn is_ws_transport_error(err: &str) -> bool {
    let lower = err.to_ascii_lowercase();
    [
        "closed",
        "websocket",
        "transport",
        "connection",
        "broken pipe",
        "reset",
        "eof",
        "send",
    ]
    .iter()
    .any(|pat| lower.contains(pat))
}

pub(crate) fn should_reconnect_live_disconnect(
    attempt: usize,
    run_stopped: bool,
    is_shutdown: bool,
    client_stopped: bool,
    terminal_rejected: bool,
    error: &str,
) -> Option<Duration> {
    if run_stopped || is_shutdown || client_stopped || terminal_rejected || is_non_retryable_live_error(error) {
        return None;
    }
    live_reconnect_delay(attempt)
}

pub(crate) fn sleep_for_live_reconnect(
    delay: Duration,
    slice: Duration,
    mut should_cancel: impl FnMut() -> bool,
) -> bool {
    let started = Instant::now();
    let step = if slice.is_zero() {
        Duration::from_millis(1)
    } else {
        slice
    };
    loop {
        if should_cancel() {
            return false;
        }
        let elapsed = started.elapsed();
        if elapsed >= delay {
            return true;
        }
        thread::sleep((delay - elapsed).min(step));
    }
}

pub(crate) fn should_reset_live_reconnect_attempts(user_muted: bool, first_ev: Option<&BrainEvent>) -> bool {
    let is_err = matches!(first_ev, Some(BrainEvent::Error(_)));
    let is_off = matches!(first_ev, Some(BrainEvent::LiveState(st)) if !st.on);
    (user_muted && !is_err && !is_off) || matches!(first_ev, Some(BrainEvent::LiveState(st)) if st.on)
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum PreReconnectAbort {
    Disconnect,
    Shutdown,
}

fn process_pre_reconnect_cmd(
    cmd: HostCmd,
    stream_id: &str,
    user_muted: &mut bool,
    deferred_cmds: &mut std::collections::VecDeque<HostCmd>,
    mut on_mute: impl FnMut(bool),
    mut on_stop_task: impl FnMut(),
    mut on_fastbrain_clear: impl FnMut(),
) -> Result<(), PreReconnectAbort> {
    match cmd {
        HostCmd::LiveAudio {
            stream_id: sid,
            active,
            by_idle_silence,
        } => {
            if sid == stream_id {
                *user_muted = !active;
                if !active {
                    on_mute(by_idle_silence);
                }
            }
            Ok(())
        }
        HostCmd::StopTask => {
            deferred_cmds.retain(|queued| !matches!(queued, HostCmd::LiveText { .. }));
            on_stop_task();
            Ok(())
        }
        HostCmd::LiveText { stream_id: sid, text } => {
            if sid == stream_id {
                deferred_cmds.push_back(HostCmd::LiveText { stream_id: sid, text });
            }
            Ok(())
        }
        HostCmd::MemorySync {
            provider,
            text,
            enabled,
            clear,
        } => {
            if clear == Some(true) && uses_managed_fastbrain_db(&provider) {
                on_fastbrain_clear();
            }
            deferred_cmds.push_back(HostCmd::MemorySync {
                provider,
                text,
                enabled,
                clear,
            });
            Ok(())
        }
        HostCmd::DismissInk { .. } | HostCmd::UiAction { .. } | HostCmd::AnswerInsert { .. } => {
            deferred_cmds.push_back(cmd);
            Ok(())
        }
        HostCmd::Disconnect => Err(PreReconnectAbort::Disconnect),
        HostCmd::Shutdown => Err(PreReconnectAbort::Shutdown),
        HostCmd::ConfirmText { reply, .. } => {
            let _ = reply.send(Err("当前没有待确认操作".into()));
            Ok(())
        }
        HostCmd::ConfirmDecision { .. } | HostCmd::RunTask { .. } | HostCmd::RunLive { .. } => Ok(()),
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct CompletedLiveTask {
    pub raw_title: String,
    pub status: &'static str,
    pub result: String,
    pub started_at: SystemTime,
    pub duration_ms: u64,
    pub record_to_memory: bool,
}

#[derive(Default)]
pub(crate) struct LiveTaskHistoryTracker {
    active_starts: std::collections::HashMap<String, (SystemTime, Instant)>,
    completed_ids: std::collections::VecDeque<String>,
}

fn live_task_key(task_id: &Value) -> Option<String> {
    match task_id {
        Value::Null => None,
        Value::String(s) => {
            let trimmed = s.trim();
            (!trimmed.is_empty()).then(|| format!("s:{trimmed}"))
        }
        other => Some(format!("j:{other}")),
    }
}

fn live_terminal_status(state: &str, needs_input: bool) -> Option<&'static str> {
    match state {
        "done" if needs_input => Some("needs_input"),
        "done" => Some("done"),
        "failed" => Some("error"),
        "stopped" | "cancelled" => Some("stopped"),
        _ => None,
    }
}

impl LiveTaskHistoryTracker {
    pub(crate) fn observe(
        &mut self,
        t: &freefall_client_core::protocol::TaskUpdated,
        now_sys: SystemTime,
        now_inst: Instant,
        turn_started: Option<(SystemTime, Instant)>,
        fallback_result: &str,
    ) -> Option<CompletedLiveTask> {
        if t.origin.as_deref().unwrap_or("user") != "user" {
            return None;
        }
        let raw_title = t.title.trim();
        if raw_title.is_empty() {
            return None;
        }
        let key = live_task_key(&t.task_id)?;
        if self.completed_ids.iter().any(|done| done == &key) {
            return None;
        }
        let initial_start = turn_started.unwrap_or((now_sys, now_inst));
        if !self.active_starts.contains_key(&key) {
            if self.active_starts.len() >= 256 {
                self.active_starts.clear();
            }
            self.active_starts.insert(key.clone(), initial_start);
        }
        let needs_input = t.needs_input == Some(true);
        let status = live_terminal_status(t.state.as_str(), needs_input)?;
        let (started_at, started_inst) = self.active_starts.remove(&key).unwrap_or(initial_start);
        let duration_ms = now_inst.saturating_duration_since(started_inst).as_millis() as u64;
        if self.completed_ids.len() >= 256 {
            self.completed_ids.pop_front();
        }
        self.completed_ids.push_back(key);
        let notes_text = t
            .notes
            .as_deref()
            .map(|items| {
                items
                    .iter()
                    .map(|s| s.trim())
                    .filter(|s| !s.is_empty())
                    .collect::<Vec<_>>()
                    .join("\n")
            })
            .filter(|s| !s.is_empty());
        let result = notes_text.unwrap_or_else(|| fallback_result.trim().to_owned());
        let record_to_memory = task_completed(Some(t.state.as_str()), needs_input);
        Some(CompletedLiveTask {
            raw_title: raw_title.to_owned(),
            status,
            result,
            started_at,
            duration_ms,
            record_to_memory,
        })
    }
}

struct PersistentSession {
    key: SessionKey,
    client: Client<PrioritizedWsTransport>,
    sender: PrioritizedSender,
    cruise_aligned: Arc<AtomicBool>,
    provider: String,
    provider_spec: String,
    scope_description: String,
    created: SessionCreated,
}

pub(crate) fn compute_live_idle(saw_state: bool, task_active: bool, busy_label: bool, has_confirm: bool) -> bool {
    saw_state && !task_active && !busy_label && !has_confirm
}

pub(crate) fn compute_task_executing(has_active: bool, live_idle: bool) -> bool {
    has_active && !live_idle
}

pub(crate) fn should_capture_live_frame(user_muted: bool, task_active: bool, busy_now: bool) -> bool {
    !user_muted || task_active || busy_now
}

pub(crate) fn arm_live_turn_handoff(now: Instant) -> Option<Instant> {
    Some(now + LIVE_TURN_HANDOFF_WINDOW)
}

pub(crate) fn live_turn_handoff_active(deadline: Option<Instant>, now: Instant) -> bool {
    deadline.is_some_and(|d| now < d)
}

pub(crate) fn event_clears_live_turn_handoff(event: &BrainEvent) -> bool {
    match event {
        BrainEvent::Label(_)
        | BrainEvent::TaskUpdated(_)
        | BrainEvent::Error(_)
        | BrainEvent::LiveState(_)
        | BrainEvent::Say(_)
        | BrainEvent::AppQuit(_) => true,
        BrainEvent::LiveTranscript(tr) => tr.role == Speaker::Agent && tr.is_final == Some(true),
        _ => false,
    }
}

struct LiveIdleReset<'a>(&'a AtomicBool);

impl Drop for LiveIdleReset<'_> {
    fn drop(&mut self) {
        self.0.store(false, Ordering::Release);
    }
}

/// Symmetric 4-flag OS screen/session availability gate (`CAP-LIFE-01`, mirroring
/// macOS `ClientSession` while separating `display_off` from `system_suspended` so
/// unattended Windows `PBT_APMRESUMEAUTOMATIC` wakes with the display still off do
/// not prematurely clear `unavailable`).
pub(crate) struct ScreenAvailabilityGate {
    state: Mutex<(bool, bool, bool, bool)>,
    unavailable: Arc<AtomicBool>,
}

impl Default for ScreenAvailabilityGate {
    fn default() -> Self {
        Self {
            state: Mutex::new((false, false, false, false)),
            unavailable: Arc::new(AtomicBool::new(false)),
        }
    }
}

impl ScreenAvailabilityGate {
    pub(crate) fn apply_event(&self, event: crate::session_lock::SystemAvailabilityEvent) -> bool {
        let mut s = self.state.lock().unwrap_or_else(|e| e.into_inner());
        match event {
            crate::session_lock::SystemAvailabilityEvent::Unavailable("display_off") => {
                s.0 = true;
            }
            crate::session_lock::SystemAvailabilityEvent::Available("display_on") => {
                s.0 = false;
            }
            crate::session_lock::SystemAvailabilityEvent::Unavailable("system_suspend") => {
                s.1 = true;
            }
            crate::session_lock::SystemAvailabilityEvent::Available("system_resume") => {
                s.1 = false;
            }
            crate::session_lock::SystemAvailabilityEvent::Unavailable("screen_lock") => {
                s.2 = true;
            }
            crate::session_lock::SystemAvailabilityEvent::Available("screen_unlock") => {
                s.2 = false;
            }
            crate::session_lock::SystemAvailabilityEvent::Unavailable("session_disconnect") => {
                s.3 = true;
            }
            crate::session_lock::SystemAvailabilityEvent::Available("session_connect") => {
                s.3 = false;
            }
            _ => {}
        }
        let unavailable = s.0 || s.1 || s.2 || s.3;
        self.unavailable.store(unavailable, Ordering::Release);
        unavailable
    }

    pub(crate) fn flag(&self) -> Arc<AtomicBool> {
        Arc::clone(&self.unavailable)
    }

    #[cfg(test)]
    pub(crate) fn is_unavailable(&self) -> bool {
        self.unavailable.load(Ordering::Acquire)
    }
}

/// Tauri Managed State hosting the persistent Rust Core WebSocket session.
pub struct SessionHost {
    official: bool,
    cmd_tx: Mutex<Option<mpsc::Sender<HostCmd>>>,
    worker: Mutex<Option<JoinHandle<()>>>,
    worker_done: Arc<(Mutex<bool>, Condvar)>,
    shutdown_flag: Arc<AtomicBool>,
    active: Active,
    active_cleared: Arc<Condvar>,
    live_idle: Arc<AtomicBool>,
    live_audio: Arc<Mutex<Option<Arc<LiveAudioBridge>>>>,
    voice_player: Arc<NativeVoicePlayer>,
    voice_enabled: Arc<AtomicBool>,
    raixis_profile: Arc<Mutex<AccountState>>,
    screen_gate: Arc<ScreenAvailabilityGate>,
}

impl SessionHost {
    pub fn new(official: bool, overlay: NativeOverlayService) -> Self {
        let shutdown_flag = Arc::new(AtomicBool::new(false));
        let worker_done = Arc::new((Mutex::new(false), Condvar::new()));
        let active = Active::default();
        let active_cleared = Arc::new(Condvar::new());
        let live_idle = Arc::new(AtomicBool::new(false));
        let live_audio = Arc::new(Mutex::new(None));
        let voice_player = Arc::new(NativeVoicePlayer::new());
        let voice_enabled = Arc::new(AtomicBool::new(false));
        let raixis_profile = Arc::new(Mutex::new(AccountState::default()));
        let screen_gate = Arc::new(ScreenAvailabilityGate::default());

        let (tx, rx) = mpsc::channel::<HostCmd>();
        let shutdown_w = Arc::clone(&shutdown_flag);
        let done_w = Arc::clone(&worker_done);
        let active_w = Arc::clone(&active);
        let cleared_w = Arc::clone(&active_cleared);
        let live_idle_w = Arc::clone(&live_idle);
        let live_w = Arc::clone(&live_audio);
        let vp_w = Arc::clone(&voice_player);
        let ve_w = Arc::clone(&voice_enabled);
        let prof_w = Arc::clone(&raixis_profile);

        let handle = thread::Builder::new()
            .name("stardive-session-host".into())
            .spawn(move || {
                run_session_worker(
                    official,
                    overlay,
                    rx,
                    shutdown_w,
                    active_w,
                    cleared_w,
                    live_idle_w,
                    live_w,
                    vp_w,
                    ve_w,
                    prof_w,
                );
                let (lock, cv) = &*done_w;
                if let Ok(mut done) = lock.lock() {
                    *done = true;
                    cv.notify_all();
                }
            })
            .expect("spawn stardive-session-host thread");

        Self {
            official,
            cmd_tx: Mutex::new(Some(tx)),
            worker: Mutex::new(Some(handle)),
            worker_done,
            shutdown_flag,
            active,
            active_cleared,
            live_idle,
            live_audio,
            voice_player,
            voice_enabled,
            raixis_profile,
            screen_gate,
        }
    }

    pub(crate) fn apply_system_availability(&self, event: crate::session_lock::SystemAvailabilityEvent) -> bool {
        self.screen_gate.apply_event(event)
    }

    pub(crate) fn screen_unavailable_flag(&self) -> Arc<AtomicBool> {
        self.screen_gate.flag()
    }

    pub fn is_busy(&self) -> bool {
        self.active.lock().map_or(true, |g| g.is_some())
    }

    pub fn is_task_executing(&self) -> bool {
        let has_active = self.active.lock().map_or(true, |g| g.is_some());
        compute_task_executing(has_active, self.live_idle.load(Ordering::Acquire))
    }

    pub fn replace_account(&self, profile: Option<RaixisProfile>) -> Result<(), String> {
        self.raixis_profile
            .lock()
            .map_err(|_| "账号状态暂时无法确认")?
            .replace(profile);
        Ok(())
    }

    pub fn invalidate_raixis_profile(&self) {
        mark_raixis_profile_stale(&self.raixis_profile);
    }

    pub fn cached_raixis_profile(&self) -> Option<RaixisProfile> {
        self.raixis_profile.lock().ok().and_then(|g| g.profile.clone())
    }

    pub fn begin_lookup(&self) -> Result<AccountLookup, String> {
        Ok(self
            .raixis_profile
            .lock()
            .map_err(|_| "账号状态暂时无法确认")?
            .begin_display())
    }

    pub fn finish_lookup(&self, lookup: AccountLookup, result: &Result<Value, String>) -> Result<(), String> {
        self.raixis_profile
            .lock()
            .map_err(|_| "账号状态暂时无法确认")?
            .finish_response(lookup, result)
            .map(|_| ())
    }

    pub fn finish_display_lookup(&self, lookup: AccountLookup, result: Result<Value, String>) -> Result<Value, String> {
        self.raixis_profile
            .lock()
            .map_err(|_| "账号状态暂时无法确认")?
            .finish_display(lookup, result)
    }

    pub fn lookup_for_run(&self, expected: u64, recording: bool) -> Result<Option<AccountLookup>, String> {
        let mut state = self.raixis_profile.lock().map_err(|_| "账号状态暂时无法确认")?;
        if recording {
            state.lookup_for_recording(expected).map(Some)
        } else {
            state.lookup_for_run(expected)
        }
    }

    pub fn check_account(&self, expected: u64) -> Result<(), String> {
        self.raixis_profile
            .lock()
            .map_err(|_| "账号状态暂时无法确认")?
            .check(expected)
    }

    pub(super) fn reserve(&self, app: AppHandle, raixis: bool) -> Result<Reservation, String> {
        let mut active = self.active.lock().map_err(|_| "会话状态异常")?;
        if self.shutdown_flag.load(Ordering::Acquire) {
            return Err("本机桌面会话已关闭。".into());
        }
        // A new explicit user task/live request seamlessly preempts an idle A2UI
        // turn and waits briefly for its OS monitor to tear down cleanly.
        if let Some(existing) = active.as_ref()
            && existing.is_idle_ui
        {
            existing.interrupt();
            let (guard, _) = self
                .active_cleared
                .wait_timeout_while(active, Duration::from_secs(2), |slot| {
                    slot.as_ref().is_some_and(|r| r.is_idle_ui)
                })
                .map_err(|_| "会话状态异常")?;
            active = guard;
        }
        if self.shutdown_flag.load(Ordering::Acquire) {
            return Err("本机桌面会话已关闭。".into());
        }
        if active.is_some() {
            return Err("请先停止当前任务".into());
        }
        // A login already in progress can finish before the blocking worker starts.
        let account_revision = if raixis {
            Some(self.raixis_profile.lock().map_err(|_| "账号状态暂时无法确认")?.revision)
        } else {
            None
        };
        let (wake, rx) = mpsc::channel();
        let run = Arc::new(Run {
            desktop: Default::default(),
            input: InputRun::default(),
            monitor: Mutex::new(None),
            sender: Mutex::new(None),
            stop_reason: Mutex::new(None),
            wake,
            is_idle_ui: false,
        });
        let r = run.clone();
        let voice = self.voice_player.clone();
        let input = run.input.clone();
        let cleanup = prepare_cleanup(
            rx,
            input.token.clone(),
            move || input.release(),
            move || {
                if let Some(sender) = r.sender.lock().unwrap_or_else(|e| e.into_inner()).take() {
                    sender.interrupt();
                }
                voice.flush();
                let notice = r.cancel_notice();
                super::cancel_local(&app, notice.as_deref());
            },
        )?;
        *active = Some(run.clone());
        Ok(Reservation {
            account_revision,
            active: self.active.clone(),
            active_cleared: self.active_cleared.clone(),
            run,
            cleanup: Some(cleanup),
        })
    }

    pub(super) fn run(&self, reservation: &Reservation, app: AppHandle, req: Value) -> Result<Value, String> {
        let run = reservation.run.clone();
        run.check()?;
        let (reply, rx) = mpsc::sync_channel(1);
        let cmd = if req["op"] == "task" || req["op"] == "voice" {
            HostCmd::RunTask { app, req, reply, run }
        } else {
            let speech = match req.get("speech") {
                None | Some(Value::Null) => "raixis-live",
                Some(Value::String(s)) => s.as_str(),
                Some(_) => "",
            };
            validate_live_speech_mode(speech)?;
            HostCmd::RunLive { app, req, reply, run }
        };
        self.send_cmd(cmd)?;
        let result = rx.recv().unwrap_or_else(|_| Err("本机桌面会话已中断。".into()));
        if is_app_quit_result(&result) {
            return result;
        }
        reservation.run.check()?;
        result
    }

    /// Forward one raw 20 ms (960 B) PCM16LE mic frame straight to the WS audio lane.
    /// Returns `true` if `stream_id` is currently owned by `SessionHost`.
    pub fn push_live_pcm20ms(&self, stream_id: &str, pcm: &[u8]) -> bool {
        // Serialize the final active check and the bounded enqueue with mute.
        // No network I/O occurs inside send_20ms.
        if let Ok(guard) = self.live_audio.lock()
            && let Some(b) = guard.as_ref()
            && b.stream_id == stream_id
        {
            b.send_20ms(stream_id, pcm);
            return true;
        }
        false
    }

    /// Revoke input and any pending confirmation before the worker can process replies.
    pub fn stop_active(&self) -> bool {
        self.stop_active_with_reason(None)
    }

    pub fn stop_active_with_reason(&self, reason: Option<&str>) -> bool {
        let active = self.active.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(run) = active.as_ref() {
            run.interrupt_with_reason(reason);
            true
        } else {
            false
        }
    }

    /// Stop only the currently executing task while leaving continuous voice listening intact
    /// (`LeftShift+X` decoupled task-stop shortcut). Falls back to `stop_active()` for single-shot tasks.
    pub fn stop_task_only(&self) -> bool {
        let in_live = self.live_audio.lock().ok().is_some_and(|guard| guard.is_some());
        if in_live {
            let _ = self.send_cmd(HostCmd::StopTask);
            true
        } else {
            self.stop_active()
        }
    }

    /// Mute or unmute the live microphone over the persistent WS control lane.
    /// Manual mute (`by_idle_silence = false`, `#664`) keeps queued tail PCM frames
    /// intact so the Brain flushes and submits the finished utterance cleanly.
    pub fn set_live_audio(&self, stream_id: String, active: bool, by_idle_silence: bool) -> Result<(), String> {
        if !active
            && let Ok(guard) = self.live_audio.lock()
            && let Some(b) = guard.as_ref()
            && b.stream_id == stream_id
        {
            b.active.store(false, Ordering::Release);
            self.voice_player.flush();
            if by_idle_silence {
                b.clear_pending_audio();
            }
        }
        self.send_cmd(HostCmd::LiveAudio {
            stream_id,
            active,
            by_idle_silence,
        })
    }

    /// Gate and pause any open Live microphone stream before an exclusive destructive
    /// operation (`login`/`logout`/`update_apply`/`*_save`/`*_remove`) starts, without
    /// emitting a global `"cancel"` event that would dismiss an open `raixis_signin` card.
    pub fn pause_live_audio_for_exclusive_op(&self) {
        let stream_id = if let Ok(guard) = self.live_audio.lock()
            && let Some(b) = guard.as_ref()
        {
            b.active.store(false, Ordering::Release);
            b.clear_decision_audio();
            b.clear_pending_audio();
            self.voice_player.flush();
            Some(b.stream_id.clone())
        } else {
            None
        };
        if let Some(sid) = stream_id {
            let _ = self.send_cmd(HostCmd::LiveAudio {
                stream_id: sid,
                active: false,
                by_idle_silence: true,
            });
        }
    }

    /// Playback is negotiated once per call. A stale WebView callback must never
    /// enable audio on a replacement stream or on a text-only route.
    pub fn set_live_playback(&self, stream: &str, enabled: bool) -> Result<(), String> {
        let guard = self.live_audio.lock().map_err(|_| "语音状态异常")?;
        let bridge = guard
            .as_ref()
            .filter(|b| b.stream_id == stream && !b.run.stopped())
            .ok_or("通话已结束")?;
        let play = enabled && bridge.can_play;
        self.voice_enabled.store(play, Ordering::Release);
        if !play {
            self.voice_player.flush();
        }
        Ok(())
    }

    /// Submit a live text reply (e.g. option chip click) over the persistent WS control lane.
    pub fn send_live_text(&self, stream_id: String, text: String) -> Result<(), String> {
        self.send_cmd(HostCmd::LiveText { stream_id, text })
    }

    pub fn dismiss_ink(&self, latest: bool) {
        let _ = self.send_cmd(HostCmd::DismissInk { latest });
    }

    /// Submit a user decline decision from the island overlay over the WS control lane.
    /// Dialogue Consent (macOS parity): UI click approval is disabled; only `approved == false`
    /// (e.g. Esc decline) is accepted here, while approvals come from live speech or typed dialogue text.
    pub fn reply_confirm(&self, confirm_id: String, approved: bool) -> Result<(), String> {
        if !accept_ui_confirm_decision(approved) {
            return Err("拒绝请求".into());
        }
        self.send_cmd(HostCmd::ConfirmDecision {
            confirm_id,
            approved: false,
        })
    }

    /// Resolve a user-typed confirmation dialogue reply in Rust (macOS `BuddyModel.answerConfirmText` parity).
    /// Returns `"approved"`, `"declined"`, `"unrecognized"`, or `"settling"`.
    pub fn reply_confirm_text(&self, confirm_id: String, text: String) -> Result<String, String> {
        let (tx, rx) = mpsc::sync_channel(1);
        self.send_cmd(HostCmd::ConfirmText {
            confirm_id,
            text,
            reply: tx,
        })?;
        match rx.recv_timeout(Duration::from_secs(3)) {
            Ok(Ok(status)) => Ok(status.to_owned()),
            Ok(Err(err)) => Err(err),
            Err(_) => Err("确认状态已过期".into()),
        }
    }

    /// Submit a structured `ui.action` emitted from an island or pinned micro-surface.
    pub fn send_ui_action(
        &self,
        app: AppHandle,
        action: freefall_client_core::protocol::UiAction,
    ) -> Result<(), String> {
        self.send_cmd(HostCmd::UiAction { app, action })
    }

    /// Submit an `answer.insert` request from a KeyValue micro-surface row.
    pub fn send_answer_insert(&self, app: AppHandle, text: String) -> Result<(), String> {
        self.send_cmd(HostCmd::AnswerInsert { app, text })
    }

    /// Synchronize memory state (`memory.set`) with the resident Brain immediately.
    /// When memory is turned off or cleared, passes `text = ""` (and `clear = Some(true)`
    /// for explicit clear) to trigger cascade clearing of short-term history,
    /// `VoiceContext`, and the StarDive 4-table cold/hot store.
    pub fn sync_memory(&self, provider: &str, text: String, enabled: bool, clear: bool) {
        let _ = self.send_cmd(HostCmd::MemorySync {
            provider: provider.trim().to_owned(),
            text: if enabled && !clear { text } else { String::new() },
            enabled: Some(enabled),
            clear: clear.then_some(true),
        });
    }

    /// Close the active persistent WS session (e.g. after logout, API key update, or hotfix).
    pub fn disconnect(&self) {
        self.stop_active();
        self.voice_player.flush();
        if let Ok(mut guard) = self.live_audio.lock() {
            *guard = None;
        }
        let _ = self.send_cmd(HostCmd::Disconnect);
    }

    /// Shut down the worker thread and native voice player cleanly on app exit.
    pub fn shutdown(&self) {
        self.shutdown_flag.store(true, Ordering::Release);
        self.stop_active();
        let _ = self.send_cmd(HostCmd::Shutdown);
        if let Ok(mut tx) = self.cmd_tx.lock() {
            *tx = None;
        }
        let finished = {
            let (lock, cv) = &*self.worker_done;
            let guard = lock.lock().unwrap_or_else(|e| e.into_inner());
            let (guard, _) = cv
                .wait_timeout_while(guard, SHUTDOWN_JOIN_TIMEOUT, |done| !*done)
                .unwrap_or_else(|e| e.into_inner());
            *guard
        };
        if finished
            && let Ok(mut w) = self.worker.lock()
            && let Some(handle) = w.take()
        {
            let _ = handle.join();
        }
        self.voice_player.shutdown();
    }

    fn send_cmd(&self, cmd: HostCmd) -> Result<(), String> {
        let guard = self.cmd_tx.lock().map_err(|_| "会话状态异常".to_string())?;
        guard
            .as_ref()
            .ok_or_else(|| "会话宿主已关闭".to_string())?
            .send(cmd)
            .map_err(|_| "会话宿主不可用".to_string())
    }
}

impl Drop for SessionHost {
    fn drop(&mut self) {
        self.shutdown();
    }
}

// ---------------------------------------------------------------------------
// Dedicated session worker thread
// ---------------------------------------------------------------------------

fn ui_surface_targets(op: &str, lifecycle: &str, placement: &str) -> &'static [&'static str] {
    if op == "patch_data" {
        &["island", "pinned"]
    } else if lifecycle == "pinned" || placement == "corner_pill" {
        &["pinned"]
    } else {
        &["island"]
    }
}

fn emit_ui_surface(app: &AppHandle, surface: &freefall_client_core::protocol::UiSurface) {
    for &target in ui_surface_targets(&surface.op, &surface.lifecycle, &surface.placement) {
        let _ = app.emit_to(target, "ui_surface", surface);
    }
}

enum IdleUiRequest {
    Action(freefall_client_core::protocol::UiAction),
    AnswerInsert(String),
}

struct IdleTurnTracker {
    started: Instant,
    last_activity: Instant,
    saw_activity: bool,
    busy_seen: bool,
    task_active: bool,
    active_task_id: Option<String>,
}

impl IdleTurnTracker {
    fn new(now: Instant) -> Self {
        Self {
            started: now,
            last_activity: now,
            saw_activity: false,
            busy_seen: false,
            task_active: false,
            active_task_id: None,
        }
    }

    fn note_activity(&mut self, now: Instant) {
        self.saw_activity = true;
        self.last_activity = now;
    }

    fn reset_for_followup(&mut self, now: Instant) {
        self.started = now;
        self.last_activity = now;
        self.saw_activity = false;
        self.busy_seen = false;
        self.task_active = false;
        self.active_task_id = None;
    }

    /// Update state from one incoming `BrainEvent`. Returns `true` when the turn is complete.
    fn on_event(&mut self, event: &BrainEvent, now: Instant) -> bool {
        match event {
            BrainEvent::TaskUpdated(t) => {
                self.note_activity(now);
                let tid = json_task_id_key(&t.task_id);
                match t.state.as_str() {
                    "active" => {
                        self.task_active = true;
                        self.active_task_id = tid;
                        self.busy_seen = true;
                        false
                    }
                    "done" | "stopped" | "failed" => {
                        if self.active_task_id.is_none() || self.active_task_id == tid {
                            self.task_active = false;
                            self.active_task_id = None;
                        }
                        !self.busy_seen && !self.task_active
                    }
                    _ => false,
                }
            }
            BrainEvent::Label(l) => {
                self.note_activity(now);
                if matches!(l.label.as_str(), "Listening" | "Paused") {
                    self.busy_seen && !self.task_active
                } else {
                    self.busy_seen = true;
                    false
                }
            }
            BrainEvent::Error(e) => {
                self.note_activity(now);
                let err_tid = e.task_id.as_ref().and_then(wire_task_id_key);
                if !error_matches_task(err_tid.as_deref(), self.active_task_id.as_deref()) {
                    return false;
                }
                if is_non_terminal_error_event(e) {
                    false
                } else if is_always_terminal_error_code(&e.code) {
                    true
                } else {
                    !self.task_active
                }
            }
            BrainEvent::AppQuit(_) => {
                self.note_activity(now);
                true
            }
            BrainEvent::Say(_)
            | BrainEvent::UiSurface(_)
            | BrainEvent::UiSurfaceClose(_)
            | BrainEvent::ConfirmRequest(_) => {
                self.note_activity(now);
                false
            }
            BrainEvent::LiveTranscript(tr) if tr.role == Speaker::Agent && tr.is_final == Some(true) => {
                self.note_activity(now);
                false
            }
            _ => false,
        }
    }

    fn timed_out(&self, now: Instant, has_pending_confirm: bool) -> bool {
        if has_pending_confirm {
            return false;
        }
        if !self.saw_activity {
            return now.saturating_duration_since(self.started) >= IDLE_UI_INITIAL_ACK_TIMEOUT;
        }
        if !self.busy_seen && !self.task_active {
            return now.saturating_duration_since(self.last_activity) >= IDLE_UI_QUIET_SETTLE;
        }
        false
    }
}

fn reserve_idle_ui(
    active: &Active,
    active_cleared: &Arc<Condvar>,
    shutdown_flag: &AtomicBool,
    voice_player: &Arc<NativeVoicePlayer>,
    app: &AppHandle,
    background: bool,
) -> Result<Reservation, String> {
    let mut slot = active.lock().map_err(|_| "会话状态异常".to_string())?;
    if shutdown_flag.load(Ordering::Acquire) {
        return Err("本机桌面会话已关闭。".into());
    }
    if slot.is_some() {
        return Err("已有正在执行的任务。".into());
    }
    let (wake, rx) = mpsc::channel();
    let run = Arc::new(Run {
        desktop: Default::default(),
        input: InputRun::default(),
        monitor: Mutex::new(None),
        sender: Mutex::new(None),
        stop_reason: Mutex::new(None),
        wake,
        is_idle_ui: true,
    });
    let r = run.clone();
    let voice = voice_player.clone();
    let input = run.input.clone();
    let app_cancel = app.clone();
    let cleanup = prepare_cleanup(
        rx,
        input.token.clone(),
        move || input.release(),
        move || {
            if let Some(sender) = r.sender.lock().unwrap_or_else(|e| e.into_inner()).take() {
                sender.interrupt();
            }
            voice.flush();
            let notice = r.cancel_notice();
            super::cancel_local(&app_cancel, notice.as_deref());
        },
    )?;
    *slot = Some(run.clone());
    drop(slot);
    let reservation = Reservation {
        account_revision: None,
        active: active.clone(),
        active_cleared: active_cleared.clone(),
        run,
        cleanup: Some(cleanup),
    };
    reservation.monitor(background)?;
    Ok(reservation)
}

#[allow(clippy::too_many_arguments)]
fn execute_idle_ui_turn(
    run: &Arc<Run>,
    slot: &mut Option<PersistentSession>,
    app: &AppHandle,
    request: IdleUiRequest,
    rx: &mpsc::Receiver<HostCmd>,
    shutdown_flag: &AtomicBool,
    pending_cmd: &mut Option<HostCmd>,
) -> Result<Value, String> {
    let Some(session) = slot.as_mut() else {
        return Err("当前没有活动会话。".into());
    };
    session.client.reset_stopped_for_new_run();
    // Idle UI turns route to the non-StarDive planner when `live` is inactive;
    // never inherit a stale `cruise_aligned = true` from a finished Qwen run.
    session.cruise_aligned.store(false, Ordering::Release);
    run.bind(session)?;
    if let Err(err) = session.client.capture_once() {
        *slot = None;
        return Err(format!("无法继续捕获所选范围：{err}"));
    }
    if session.client.stopped() {
        return Err("已连续按两次 Esc 停止。".into());
    }
    run.check()?;
    let send_res = match request {
        IdleUiRequest::Action(action) => session.client.send_ui_action(&action),
        IdleUiRequest::AnswerInsert(text) => session.client.send_answer_insert(&text),
    };
    if let Err(err) = send_res {
        *slot = None;
        return Err(format!("本机执行连接中断：{err}"));
    }

    let started = Instant::now();
    let mut tracker = IdleTurnTracker::new(started);
    let mut pacer = FramePacer::default();
    pacer.note_sent(started, session.client.last_frame_captured_at());
    let mut last_sample = started;
    let mut action_armed_at: Option<Instant> = None;
    let mut pending_confirm: Option<Card> = None;
    let mut pending_idle_error: Option<BrainErrorDecision> = None;
    let mut drop_session = false;
    let mut app_quit_requested = false;
    let scope_desc = session.scope_description.clone();
    let provider_name = session.provider.clone();

    let outcome: Result<(), String> = loop {
        run.check()?;
        if shutdown_flag.load(Ordering::Acquire) {
            fail_closed_confirm(app, &mut session.client, &mut pending_confirm, None);
            let _ = session.client.send_user_stop();
            drop_session = true;
            break Err("已停止。".into());
        }
        if tracker.timed_out(Instant::now(), pending_confirm.is_some()) {
            fail_closed_confirm(app, &mut session.client, &mut pending_confirm, None);
            break Ok(());
        }

        let mut decision = None;
        let mut stop_err: Option<String> = None;
        let mut preempted = false;
        loop {
            run.check()?;
            match rx.try_recv() {
                Ok(cmd @ (HostCmd::RunTask { .. } | HostCmd::RunLive { .. })) => {
                    *pending_cmd = Some(cmd);
                    fail_closed_confirm(app, &mut session.client, &mut pending_confirm, None);
                    let _ = session.client.send_user_stop();
                    preempted = true;
                    break;
                }
                Ok(HostCmd::DismissInk { latest }) => {
                    let _ = if latest {
                        session.client.dismiss_latest()
                    } else {
                        session.client.dismiss_ink()
                    };
                }
                Ok(HostCmd::ConfirmDecision { confirm_id, approved }) => {
                    if !approved && pending_confirm.as_ref().is_some_and(|c| c.id == confirm_id) {
                        decision = Some((confirm_id, false));
                    }
                }
                Ok(HostCmd::ConfirmText {
                    confirm_id,
                    text,
                    reply,
                }) => {
                    let (resolved, status) = resolve_confirm_text(&pending_confirm, &confirm_id, &text, Instant::now());
                    if let Some(dec) = resolved {
                        decision = Some(dec);
                    }
                    let _ = reply.send(status);
                }
                Ok(HostCmd::MemorySync {
                    provider,
                    text: m,
                    enabled,
                    clear,
                }) => {
                    let resident_provider = session.provider.clone();
                    if memory_sync_matches(&provider, Some(&resident_provider)) {
                        if !send_provider_memory_sync(
                            &mut session.client,
                            &session.sender,
                            &provider,
                            &resident_provider,
                            &m,
                            enabled,
                            clear,
                        ) {
                            drop_session = true;
                            stop_err = Some("本机执行连接中断：记忆状态同步失败。".into());
                            break;
                        }
                    } else if should_mark_deferred_fastbrain_clear(&provider, Some(&resident_provider), clear)
                        && let Ok(paths) = BrainRuntimePaths::discover_desktop()
                    {
                        mark_pending_memory_clear(&paths.service_home);
                    }
                }
                Ok(HostCmd::UiAction { action, .. }) => {
                    if let Err(err) = session.client.send_ui_action(&action) {
                        drop_session = true;
                        stop_err = Some(format!("本机执行连接中断：{err}"));
                        break;
                    }
                    pending_idle_error = None;
                    tracker.reset_for_followup(Instant::now());
                }
                Ok(HostCmd::AnswerInsert { text: insert_text, .. }) => {
                    if let Err(err) = session.client.send_answer_insert(&insert_text) {
                        drop_session = true;
                        stop_err = Some(format!("本机执行连接中断：{err}"));
                        break;
                    }
                    pending_idle_error = None;
                    tracker.reset_for_followup(Instant::now());
                }
                Ok(HostCmd::Disconnect) => {
                    fail_closed_confirm(app, &mut session.client, &mut pending_confirm, None);
                    let _ = session.client.send_user_stop();
                    drop_session = true;
                    stop_err = Some("已停止。".into());
                    break;
                }
                Ok(HostCmd::Shutdown) | Err(mpsc::TryRecvError::Disconnected) => {
                    shutdown_flag.store(true, Ordering::Release);
                    fail_closed_confirm(app, &mut session.client, &mut pending_confirm, None);
                    let _ = session.client.send_user_stop();
                    drop_session = true;
                    stop_err = Some("已停止。".into());
                    break;
                }
                Err(mpsc::TryRecvError::Empty) => break,
                Ok(_) => {}
            }
        }
        if preempted {
            break Ok(());
        }
        if let Some(err) = stop_err {
            break Err(err);
        }

        if let Err(err) = session.client.poll_user() {
            fail_closed_confirm(app, &mut session.client, &mut pending_confirm, None);
            drop_session = true;
            break Err(format!("键鼠安全监控异常：{err}"));
        }
        if session.client.take_escape_pressed() && pending_confirm.is_some() {
            fail_closed_confirm(app, &mut session.client, &mut pending_confirm, None);
        }
        if session.client.stopped() {
            fail_closed_confirm(app, &mut session.client, &mut pending_confirm, None);
            let _ = app.emit_to("island", "ui_surface_escape", json!({}));
            let _ = app.emit_to("pinned", "ui_surface_escape", json!({}));
            break Err("已连续按两次 Esc 停止。".into());
        }
        if let Err(err) = poll_confirmation(app, &mut session.client, &mut pending_confirm, decision, None) {
            drop_session = true;
            break Err(format!("确认回传失败：{err}"));
        }

        let now = Instant::now();
        let mut wait = LOCAL_SAMPLE_INTERVAL
            .saturating_sub(now.saturating_duration_since(last_sample))
            .min(Duration::from_millis(25));
        if let Some(due) = pacer.next_due_in(now) {
            wait = wait.min(due);
        }
        if let Some(card) = &pending_confirm {
            wait = wait.min(card.deadline.saturating_duration_since(now));
        }

        let prev_results = session.client.results_total();
        let ev = match session.client.pump(wait) {
            Ok(ev) => ev,
            Err(err) => {
                drop_session = true;
                break Err(format!("本机执行连接中断：{err}"));
            }
        };
        if session.client.stopped() {
            fail_closed_confirm(app, &mut session.client, &mut pending_confirm, None);
            let _ = app.emit_to("island", "ui_surface_escape", json!({}));
            let _ = app.emit_to("pinned", "ui_surface_escape", json!({}));
            break Err("已连续按两次 Esc 停止。".into());
        }
        if session.client.results_total() != prev_results {
            tracker.note_activity(Instant::now());
        }

        if let Some(ref event) = ev {
            if confirmation::invalidates_card(event) {
                fail_closed_confirm(app, &mut session.client, &mut pending_confirm, None);
            }
            match event {
                BrainEvent::UiSurface(surface) => {
                    emit_ui_surface(app, surface);
                }
                BrainEvent::UiSurfaceClose(close) => {
                    let _ = app.emit_to("island", "ui_surface_close", close);
                    let _ = app.emit_to("pinned", "ui_surface_close", close);
                }
                BrainEvent::AppQuit(_) => {
                    pending_confirm = None;
                    app.state::<NativeAudioService>().interrupt();
                    drop_session = true;
                    app_quit_requested = true;
                    break Ok(());
                }
                BrainEvent::Say(s) => {
                    let is_q = s.kind.as_deref() == Some("question");
                    let raw_opts = if is_q {
                        clean_options(s.options.as_deref())
                    } else {
                        Vec::new()
                    };
                    let (clean_text, options) = strip_legacy_confirmation(&s.text, is_q, raw_opts);
                    let _ = app.emit(
                        "progress",
                        json!({"idleUi": true, "event": "answer", "text": clean_text, "question": is_q, "options": options}),
                    );
                }
                BrainEvent::LiveTranscript(tr) if tr.role == Speaker::Agent => {
                    let is_final = tr.is_final == Some(true);
                    let is_q = tr.kind.as_deref() == Some("question");
                    let raw_opts = if is_q {
                        clean_options(tr.options.as_deref())
                    } else {
                        Vec::new()
                    };
                    let (clean_text, options) = strip_legacy_confirmation(&tr.text, is_q, raw_opts);
                    if !clean_text.trim().is_empty() {
                        let _ = app.emit(
                            "progress",
                            json!({"idleUi": true, "event": "answer", "text": clean_text, "final": is_final, "question": is_q, "options": options}),
                        );
                    }
                }
                BrainEvent::ConfirmRequest(r) => {
                    begin_island_confirm(
                        app,
                        &mut session.client,
                        &mut pending_confirm,
                        &Value::Null,
                        &scope_desc,
                        r,
                        confirmation::LIVE_LIMIT,
                        false,
                        None,
                    );
                }
                BrainEvent::TaskUpdated(t) => {
                    let tid = json_task_id_key(&t.task_id);
                    match t.state.as_str() {
                        "active" => {
                            pending_idle_error = None;
                        }
                        "done" => {
                            let _ = take_matching_task_error(&mut pending_idle_error, tid.as_deref());
                        }
                        "stopped" | "failed" => {
                            if let Some(dec) = take_matching_task_error(&mut pending_idle_error, tid.as_deref()) {
                                let _ = app.emit("progress", progress_error_event_payload(true, None, &dec, true));
                            }
                        }
                        _ => {}
                    }
                }
                BrainEvent::Error(e) => {
                    let err_tid = e.task_id.as_ref().and_then(wire_task_id_key);
                    if !error_matches_task(err_tid.as_deref(), tracker.active_task_id.as_deref()) {
                        crate::log_bridge_note("INFO", "idle_ui_ignored_other_task_error", Some(&e.code), None, None);
                    } else {
                        let dec = classify_brain_error_event(e, &provider_name, tracker.task_active);
                        if is_non_terminal_error_event(e) {
                            crate::log_bridge_note("INFO", "idle_ui_non_terminal_error", Some(&dec.code), None, None);
                        } else if dec.terminal {
                            pending_idle_error = None;
                            let _ = app.emit("progress", progress_error_event_payload(true, None, &dec, true));
                        } else {
                            crate::log_bridge_note("INFO", "idle_ui_buffered_task_error", Some(&dec.code), None, None);
                            pending_idle_error = Some(dec);
                        }
                    }
                }
                BrainEvent::Label(l) => {
                    let _ = app.emit(
                        "progress",
                        json!({"idleUi": true, "event": "status", "text": label_cn(&l.label)}),
                    );
                }
                _ => {}
            }
            if tracker.on_event(event, Instant::now()) {
                break Ok(());
            }
        }

        if let Err(err) = step_frame_pacer(
            &mut session.client,
            &mut pacer,
            &mut last_sample,
            &mut action_armed_at,
            prev_results,
            ev.as_ref(),
        ) {
            drop_session = true;
            break Err(format!("画面捕获中断：{err}"));
        }
    };

    if app_quit_requested {
        *slot = None;
        return Ok(json!({"ok": true, "app_quit": true}));
    }
    if let Some(ref mut s) = *slot {
        fail_closed_confirm(app, &mut s.client, &mut pending_confirm, None);
        let _ = s.client.release_input();
    } else if let Some(card) = pending_confirm.take() {
        dismiss_card(app, &card, false, false);
    }
    if drop_session {
        *slot = None;
    }
    outcome.map(|()| json!({"ok": true}))
}

#[allow(clippy::too_many_arguments)]
fn run_session_worker(
    official: bool,
    overlay: NativeOverlayService,
    rx: mpsc::Receiver<HostCmd>,
    shutdown_flag: Arc<AtomicBool>,
    active: Active,
    active_cleared: Arc<Condvar>,
    live_idle: Arc<AtomicBool>,
    live_audio: Arc<Mutex<Option<Arc<LiveAudioBridge>>>>,
    voice_player: Arc<NativeVoicePlayer>,
    voice_enabled: Arc<AtomicBool>,
    raixis_profile: Arc<Mutex<AccountState>>,
) {
    let _com = freefall_windows::win::init().ok();

    let mut session: Option<PersistentSession> = None;
    let mut pending_cmd: Option<HostCmd> = None;

    loop {
        if shutdown_flag.load(Ordering::Acquire) {
            if let Ok(mut g) = live_audio.lock() {
                *g = None;
            }
            session.take();
            break;
        }
        let next = match pending_cmd.take() {
            Some(cmd) => Ok(cmd),
            None => rx.recv_timeout(Duration::from_millis(120)),
        };
        match next {
            Ok(HostCmd::Shutdown) => {
                shutdown_flag.store(true, Ordering::Release);
                if let Ok(mut g) = live_audio.lock() {
                    *g = None;
                }
                session.take();
                break;
            }
            Ok(HostCmd::Disconnect) => {
                if let Some(ref mut s) = session {
                    s.client.stop_capture();
                }
                overlay.clear();
                if let Ok(mut g) = live_audio.lock() {
                    *g = None;
                }
                session.take();
            }
            Ok(HostCmd::DismissInk { latest }) => {
                if let Some(s) = &mut session {
                    let _ = if latest {
                        s.client.dismiss_latest()
                    } else {
                        s.client.dismiss_ink()
                    };
                }
            }
            Ok(HostCmd::MemorySync {
                provider,
                text,
                enabled,
                clear,
            }) => {
                let resident = session.as_ref().map(|s| s.provider.as_str());
                if memory_sync_matches(&provider, resident) {
                    handle_memory_sync(&mut session, &provider, &text, enabled, clear);
                } else if should_mark_deferred_fastbrain_clear(&provider, resident, clear)
                    && let Ok(paths) = BrainRuntimePaths::discover_desktop()
                {
                    mark_pending_memory_clear(&paths.service_home);
                }
            }
            Ok(HostCmd::UiAction { app, action }) => {
                let connected = session
                    .as_ref()
                    .filter(|s| !s.sender.is_closed() && s.sender.fatal_error().is_none())
                    .map(|s| s.key.mode == Mode::Background);
                let Some(background) = connected else {
                    session = None;
                    crate::log_bridge_note("WARNING", "idle_ui_action_no_session", None, None, None);
                    let _ = app.emit(
                        "progress",
                        json!({
                            "idleUi": true,
                            "event": "error",
                            "terminal": true,
                            "code": "disconnected",
                            "problemKind": "reconnect",
                            "settingsPane": "settings",
                            "text": "当前没有活动会话，请先发起一次任务。",
                        }),
                    );
                    continue;
                };
                match reserve_idle_ui(
                    &active,
                    &active_cleared,
                    &shutdown_flag,
                    &voice_player,
                    &app,
                    background,
                ) {
                    Ok(reservation) => {
                        let res = reservation.run.input.scoped(|| {
                            execute_idle_ui_turn(
                                &reservation.run,
                                &mut session,
                                &app,
                                IdleUiRequest::Action(action),
                                &rx,
                                &shutdown_flag,
                                &mut pending_cmd,
                            )
                        });
                        if is_app_quit_result(&res) {
                            session.take();
                            overlay.clear();
                            voice_enabled.store(false, Ordering::Release);
                            voice_player.flush();
                            drop(reservation);
                            crate::begin_silent_quit(&app);
                            shutdown_flag.store(true, Ordering::Release);
                            break;
                        }
                        let res = reservation.run.finish(&mut session, res);
                        if let Some(ref mut s) = session {
                            s.cruise_aligned.store(false, Ordering::Release);
                            s.client.stop_capture();
                        }
                        overlay.clear();
                        if let Err(err) = res {
                            crate::log_bridge_note("WARNING", "idle_ui_action_failed", None, None, None);
                            let _ = app.emit(
                                "progress",
                                json!({
                                    "idleUi": true,
                                    "event": "error",
                                    "terminal": true,
                                    "code": "task",
                                    "problemKind": "generic",
                                    "settingsPane": "settings",
                                    "text": err,
                                }),
                            );
                        }
                        drop(reservation);
                    }
                    Err(_) => {
                        crate::log_bridge_note("WARNING", "idle_ui_action_reserve_failed", None, None, None);
                    }
                }
            }
            Ok(HostCmd::AnswerInsert { app, text }) => {
                let connected = session
                    .as_ref()
                    .filter(|s| !s.sender.is_closed() && s.sender.fatal_error().is_none())
                    .map(|s| s.key.mode == Mode::Background);
                let Some(background) = connected else {
                    session = None;
                    crate::log_bridge_note("WARNING", "idle_answer_insert_no_session", None, None, None);
                    let _ = app.emit(
                        "progress",
                        json!({
                            "idleUi": true,
                            "event": "error",
                            "terminal": true,
                            "code": "disconnected",
                            "problemKind": "reconnect",
                            "settingsPane": "settings",
                            "text": "当前没有活动会话，请先发起一次任务。",
                        }),
                    );
                    continue;
                };
                match reserve_idle_ui(
                    &active,
                    &active_cleared,
                    &shutdown_flag,
                    &voice_player,
                    &app,
                    background,
                ) {
                    Ok(reservation) => {
                        let res = reservation.run.input.scoped(|| {
                            execute_idle_ui_turn(
                                &reservation.run,
                                &mut session,
                                &app,
                                IdleUiRequest::AnswerInsert(text),
                                &rx,
                                &shutdown_flag,
                                &mut pending_cmd,
                            )
                        });
                        if is_app_quit_result(&res) {
                            session.take();
                            overlay.clear();
                            voice_enabled.store(false, Ordering::Release);
                            voice_player.flush();
                            drop(reservation);
                            crate::begin_silent_quit(&app);
                            shutdown_flag.store(true, Ordering::Release);
                            break;
                        }
                        let res = reservation.run.finish(&mut session, res);
                        if let Some(ref mut s) = session {
                            s.cruise_aligned.store(false, Ordering::Release);
                            s.client.stop_capture();
                        }
                        overlay.clear();
                        if let Err(err) = res {
                            crate::log_bridge_note("WARNING", "idle_answer_insert_failed", None, None, None);
                            let _ = app.emit(
                                "progress",
                                json!({
                                    "idleUi": true,
                                    "event": "error",
                                    "terminal": true,
                                    "code": "insert",
                                    "problemKind": "generic",
                                    "settingsPane": "settings",
                                    "text": err,
                                }),
                            );
                        }
                        drop(reservation);
                    }
                    Err(_) => {
                        crate::log_bridge_note("WARNING", "idle_answer_insert_reserve_failed", None, None, None);
                    }
                }
            }
            Ok(HostCmd::ConfirmText { reply, .. }) => {
                let _ = reply.send(Err("当前没有待确认操作".into()));
            }
            Ok(HostCmd::LiveAudio { .. })
            | Ok(HostCmd::LiveText { .. })
            | Ok(HostCmd::StopTask)
            | Ok(HostCmd::ConfirmDecision { .. }) => {
                // Late control messages arriving after a run already exited are safely ignored.
            }
            Ok(HostCmd::RunTask { run, app, req, reply }) => {
                if req["op"] == "voice" {
                    let result = run.input.scoped(|| {
                        let model = recording_model(&req, official)?;
                        if model == "raixis" {
                            let p = raixis_profile.lock().map_err(|_| "账号状态异常")?;
                            p.profile.as_ref().ok_or("请先登录锐识账号。")?.validate_for_run()?;
                        }
                        let pcm = req["pcm"]
                            .as_str()
                            .and_then(crate::decode_pcm)
                            .ok_or("录音格式无效。")?;
                        let service = resolve_service(&req, official)?;
                        let qwen = raixis_profile
                            .lock()
                            .ok()
                            .and_then(|g| g.profile.as_ref().map(|p| p.qwen_realtime))
                            .unwrap_or(false);
                        let seed_direct = seed_direct_for(&service.provider, qwen);
                        let (s, _) = ensure_connected_session(
                            &run,
                            &mut session,
                            official,
                            &overlay,
                            &app,
                            &req,
                            &service,
                            &shutdown_flag,
                            &voice_player,
                            &voice_enabled,
                            seed_direct,
                        )?;
                        transcribe_recording(&run, s, model, &pcm)
                    });
                    let result = run.finish(&mut session, result);
                    if req["speech"] == "raixis" {
                        mark_raixis_profile_stale(&raixis_profile);
                    }
                    let _ = reply.send(result);
                    continue;
                }
                let started = SystemTime::now();
                let mut trace = TaskTrace::default();
                let res = run.input.scoped(|| {
                    execute_task(
                        &run,
                        &mut session,
                        official,
                        &overlay,
                        &app,
                        &req,
                        &rx,
                        &shutdown_flag,
                        &voice_player,
                        &voice_enabled,
                        &raixis_profile,
                        &mut trace,
                    )
                });
                if is_app_quit_result(&res) {
                    session.take();
                    overlay.clear();
                    voice_enabled.store(false, Ordering::Release);
                    voice_player.flush();
                    crate::begin_silent_quit(&app);
                    let _ = reply.send(res);
                    shutdown_flag.store(true, Ordering::Release);
                    break;
                }
                let res = run.finish(&mut session, res);
                if let Some(ref mut s) = session {
                    s.cruise_aligned.store(false, Ordering::Release);
                    s.client.stop_capture();
                }
                overlay.clear();
                let (status_str, result_str) = match &res {
                    Ok(val) => (
                        if val["stopped"] == true {
                            "stopped"
                        } else if val["needs_input"] == true {
                            "needs_input"
                        } else {
                            "done"
                        },
                        val["text"].as_str().unwrap_or("").to_string(),
                    ),
                    Err(err) => (
                        if err.starts_with("已停止") || err.starts_with("已取消") || err.starts_with("已连续")
                        {
                            "stopped"
                        } else {
                            "error"
                        },
                        err.clone(),
                    ),
                };
                if let Ok(paths) = BrainRuntimePaths::discover_desktop()
                    && let Err(message) = record_task_history(
                        &paths.service_home,
                        &req,
                        status_str,
                        &result_str,
                        started,
                        Some(&trace),
                    )
                {
                    let _ = app.emit_to("main", "storage-warning", message);
                }
                if req["provider"].as_str().unwrap_or("raixis") == "raixis"
                    || res.as_ref().is_err_and(|e| is_auth_or_billing_error(e))
                {
                    mark_raixis_profile_stale(&raixis_profile);
                }
                let _ = app.emit_to("main", "memory-changed", ());
                let _ = reply.send(res);
                if shutdown_flag.load(Ordering::Acquire) {
                    session.take();
                    break;
                }
            }
            Ok(HostCmd::RunLive { run, app, req, reply }) => {
                let res = run.input.scoped(|| {
                    execute_live(
                        &run,
                        &mut session,
                        official,
                        &overlay,
                        &app,
                        &req,
                        &rx,
                        &shutdown_flag,
                        &live_idle,
                        &live_audio,
                        &voice_player,
                        &voice_enabled,
                        &raixis_profile,
                    )
                });
                if is_app_quit_result(&res) {
                    session.take();
                    overlay.clear();
                    if let Ok(mut g) = live_audio.lock() {
                        *g = None;
                    }
                    app.state::<NativeAudioService>().interrupt();
                    voice_enabled.store(false, Ordering::Release);
                    voice_player.flush();
                    crate::begin_silent_quit(&app);
                    let _ = reply.send(res);
                    shutdown_flag.store(true, Ordering::Release);
                    break;
                }
                let res = run.finish(&mut session, res);
                if let Some(ref mut s) = session {
                    s.cruise_aligned.store(false, Ordering::Release);
                    s.client.stop_capture();
                }
                overlay.clear();
                if let Ok(mut g) = live_audio.lock() {
                    *g = None;
                }
                app.state::<NativeAudioService>().interrupt();
                voice_enabled.store(false, Ordering::Release);
                voice_player.flush();
                mark_raixis_profile_stale(&raixis_profile);
                let _ = app.emit_to("main", "memory-changed", ());
                let _ = reply.send(res);
                if shutdown_flag.load(Ordering::Acquire) {
                    session.take();
                    break;
                }
            }
            Err(mpsc::RecvTimeoutError::Timeout) => {
                // Idle keepalive: drain pings or detect disconnected resident Brain cleanly.
                if session.as_mut().is_some_and(|s| {
                    // There is no active generation. Never execute a late
                    // command or replay voice while keeping the socket warm.
                    freefall_windows::win::desktop_guard::require_session().is_err()
                        || s.sender.is_closed()
                        || s.sender.fatal_error().is_some()
                        || s.client.discard_idle().is_err()
                }) {
                    session = None;
                }
            }
            Err(mpsc::RecvTimeoutError::Disconnected) => {
                session.take();
                break;
            }
        }
    }
}

struct ResolvedService {
    provider: String,
    spec: String,
    base_url: Option<String>,
    keys: BTreeMap<String, String>,
}

struct ResolvedScope {
    description: String,
    scope_tag: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct TaskStepRecord {
    cmd_id: Option<String>,
    action: String,
    status: &'static str,
    ok: bool,
    error: Option<String>,
    via: Option<String>,
}

#[derive(Default)]
struct TaskTrace {
    steps: Vec<String>,
    step_records: Vec<TaskStepRecord>,
    approvals: Vec<Value>,
}

fn canonical_wire_error_code(raw: &str) -> String {
    let head = raw.trim().split(':').next().unwrap_or("").trim();
    let token = head.split_whitespace().next().unwrap_or("");
    let cleaned: String = token
        .chars()
        .take(64)
        .filter(|c| c.is_ascii_alphanumeric() || *c == '_' || *c == '-')
        .collect();
    cleaned.to_ascii_lowercase()
}

/// Map a raw wire command line to a closed, redacted action category
/// (matches macOS `HistoryAction`, never persisting typed text or coordinates).
fn closed_history_action(line: &str) -> &'static str {
    match line
        .split_whitespace()
        .next()
        .unwrap_or("")
        .to_ascii_lowercase()
        .as_str()
    {
        "click" => "点击",
        "double" => "双击",
        "drag" => "拖拽",
        "scroll" => "滚动",
        "move" => "移动指针",
        "type" => "输入文本",
        "press" => "按键",
        "hold" => "按住按键",
        "release" => "释放按键",
        "open" => "打开应用",
        "wait" => "等待",
        "copy" => "复制",
        "point" | "mark" | "circle" | "rect" | "arrow" | "line" => "屏幕标注",
        _ => "执行操作",
    }
}

// Global DPAPI memory (`~/.stardive/memory.bin`) is shared across all memory-enabled
// providers, so any valid memory provider syncs to any warm resident memory-provider
// session; only `raixis` resident sessions purge `stardive-memory.sqlite` directly.
fn memory_sync_matches(provider: &str, resident: Option<&str>) -> bool {
    is_memory_provider(provider.trim()) && resident.is_some_and(|r| is_memory_provider(r.trim()))
}

fn uses_managed_fastbrain_db(provider: &str) -> bool {
    provider.trim() == "raixis"
}

fn should_mark_deferred_fastbrain_clear(
    requested_provider: &str,
    resident_provider: Option<&str>,
    clear: Option<bool>,
) -> bool {
    clear == Some(true)
        && uses_managed_fastbrain_db(requested_provider)
        && !resident_provider.is_some_and(uses_managed_fastbrain_db)
}

fn sender_can_deliver_control(sender: &freefall_client_core::backpressure::PrioritizedSender) -> bool {
    !sender.is_closed() && sender.fatal_error().is_none()
}

type MemorySetFrame = (String, Option<bool>, Option<bool>);

fn memory_set_frames_for_sync(
    provider: &str,
    text: &str,
    enabled: Option<bool>,
    clear: Option<bool>,
) -> (bool, Vec<MemorySetFrame>) {
    if clear == Some(true) {
        if uses_managed_fastbrain_db(provider) {
            return (true, vec![(text.to_owned(), enabled, Some(true))]);
        }
        // Non-raixis providers never own `stardive-memory.sqlite`: revoke in-RAM session layers
        // via `enabled = false` (`purge = False`) without touching `raixis`'s on-disk SQLite DB,
        // then restore `enabled = true` with empty text if the provider's switch remains on.
        let mut frames = vec![(String::new(), Some(false), None)];
        if enabled == Some(true) {
            frames.push((String::new(), Some(true), None));
        }
        return (false, frames);
    }
    (false, vec![(text.to_owned(), enabled, None)])
}

fn send_provider_memory_sync(
    client: &mut Client<PrioritizedWsTransport>,
    sender: &freefall_client_core::backpressure::PrioritizedSender,
    requested_provider: &str,
    resident_provider: &str,
    text: &str,
    enabled: Option<bool>,
    clear: Option<bool>,
) -> bool {
    if should_mark_deferred_fastbrain_clear(requested_provider, Some(resident_provider), clear)
        && let Ok(paths) = BrainRuntimePaths::discover_desktop()
    {
        mark_pending_memory_clear(&paths.service_home);
    }
    let (purge_disk_db, frames) = memory_set_frames_for_sync(resident_provider, text, enabled, clear);
    if purge_disk_db && let Ok(paths) = BrainRuntimePaths::discover_desktop() {
        mark_pending_memory_clear(&paths.service_home);
    }
    if !sender_can_deliver_control(sender) {
        return false;
    }
    for (frame_text, frame_enabled, frame_clear) in frames {
        if client.send_memory_set(&frame_text, frame_enabled, frame_clear).is_err()
            || !sender_can_deliver_control(sender)
        {
            return false;
        }
    }
    if purge_disk_db && let Ok(paths) = BrainRuntimePaths::discover_desktop() {
        clear_pending_memory_clear(&paths.service_home);
    }
    true
}

fn handle_memory_sync(
    session: &mut Option<PersistentSession>,
    provider: &str,
    text: &str,
    enabled: Option<bool>,
    clear: Option<bool>,
) {
    if let Some(s) = session.as_mut() {
        let resident_provider = s.provider.clone();
        if !send_provider_memory_sync(
            &mut s.client,
            &s.sender,
            provider,
            &resident_provider,
            text,
            enabled,
            clear,
        ) {
            *session = None;
        }
    } else if should_mark_deferred_fastbrain_clear(provider, None, clear)
        && let Ok(paths) = BrainRuntimePaths::discover_desktop()
    {
        mark_pending_memory_clear(&paths.service_home);
    }
}

/// Map a confirmation summary to a closed, redacted action category matching macOS
/// `HistoryAction(line:)` so raw typed text, AX element values, hotkeys, and coordinates
/// are never persisted to `task-history.json`.
fn closed_approval_action(summary: &str) -> &'static str {
    let trimmed = summary.trim();
    if trimmed.starts_with("press #") || trimmed.starts_with("click #") {
        return match trimmed.rsplit(" (").next() {
            Some("button \"Send\")" | "button \"发送\")") => "点击「发送」",
            Some("button \"Delete\")" | "button \"删除\")") => "点击「删除」",
            Some("button \"Submit\")" | "button \"提交\")") => "点击「提交」",
            _ => "按下控件",
        };
    }
    let verb = trimmed
        .split(|c: char| c.is_whitespace() || c == '(')
        .next()
        .unwrap_or("");
    match verb.to_ascii_lowercase().as_str() {
        "click" => "点击",
        "double" => "双击",
        "drag" => "拖拽",
        "scroll" => "滚动",
        "move" => "移动指针",
        "type" => "输入文本",
        "press" => "按键",
        "hold" => "按住按键",
        "release" => "释放按键",
        "focus" => "聚焦控件",
        "open" => "打开应用",
        "wait" => "等待",
        "copy" => "复制",
        "inspect" => "查看画面",
        "point" | "mark" | "circle" | "rect" | "arrow" | "line" | "draw" => "屏幕标注",
        _ => {
            if summary_mentions_payment(trimmed) {
                "确认支付"
            } else if summary_mentions_delete(trimmed) {
                "确认删除"
            } else {
                "高风险操作"
            }
        }
    }
}

fn token_end(s: &str) -> usize {
    s.find(|c: char| c.is_whitespace() || matches!(c, '"' | '\'' | ',' | ';' | ')' | '}' | '&' | '<' | '>'))
        .unwrap_or(s.len())
}

fn is_ascii_word_char(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_'
}

fn redact_prefix_tokens(out: &mut String, prefix: &str, min_tail_len: usize, ascii_boundary: bool) {
    let mut cursor = 0usize;
    while cursor < out.len() {
        let Some(rel) = out[cursor..].find(prefix) else {
            break;
        };
        let pos = cursor + rel;
        let boundary_ok = !ascii_boundary || pos == 0 || !is_ascii_word_char(out.as_bytes()[pos - 1]);
        let val_start = pos + prefix.len();
        let tail = &out[val_start..];
        let tok_len = token_end(tail);
        if boundary_ok && tok_len >= min_tail_len {
            let replacement = "[已脱敏]";
            out.replace_range(pos..val_start + tok_len, replacement);
            cursor = pos + replacement.len();
        } else {
            cursor = val_start;
        }
    }
}

fn redact_auth_schemes(out: &mut String) {
    for scheme in ["bearer", "basic"] {
        let mut cursor = 0usize;
        while cursor < out.len() {
            let lower = out[cursor..].to_ascii_lowercase();
            let Some(rel) = lower.find(scheme) else {
                break;
            };
            let pos = cursor + rel;
            let end_scheme = pos + scheme.len();
            let left_ok = pos == 0 || !is_ascii_word_char(out.as_bytes()[pos - 1]);
            if !left_ok || end_scheme >= out.len() {
                cursor = end_scheme;
                continue;
            }
            let after = &out[end_scheme..];
            let ws_len = after.find(|c: char| !c.is_whitespace()).unwrap_or(after.len());
            if ws_len == 0 {
                cursor = end_scheme;
                continue;
            }
            let val_start = end_scheme + ws_len;
            let tok_len = token_end(&out[val_start..]);
            if tok_len >= 6 {
                let replacement = "[已脱敏]";
                out.replace_range(val_start..val_start + tok_len, replacement);
                cursor = val_start + replacement.len();
            } else {
                cursor = val_start + tok_len;
            }
        }
    }
}

fn redact_jwts(out: &mut String) {
    let mut cursor = 0usize;
    while cursor < out.len() {
        let Some(rel) = out[cursor..].find("eyJ") else {
            break;
        };
        let pos = cursor + rel;
        let left_ok = pos == 0 || !is_ascii_word_char(out.as_bytes()[pos - 1]);
        let tok_len = token_end(&out[pos..]);
        let tok = &out[pos..pos + tok_len];
        let parts: Vec<&str> = tok.split('.').collect();
        let is_jwt = left_ok
            && parts.len() == 3
            && parts[0].len() >= 11
            && parts[1].len() >= 4
            && parts[2].len() >= 4
            && parts
                .iter()
                .all(|p| p.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_'));
        if is_jwt {
            let replacement = "[已脱敏]";
            out.replace_range(pos..pos + tok_len, replacement);
            cursor = pos + replacement.len();
        } else {
            cursor = pos + 3;
        }
    }
}

fn redact_url_userinfo(out: &mut String) {
    let mut cursor = 0usize;
    while cursor < out.len() {
        let Some(rel) = out[cursor..].find("://") else {
            break;
        };
        let auth_start = cursor + rel + 3;
        let rest = &out[auth_start..];
        let token_len = rest
            .find(|c: char| c.is_whitespace() || matches!(c, '"' | '\'' | '<' | '>' | ')' | '}'))
            .unwrap_or(rest.len());
        let segment = &rest[..token_len];
        let host_end = segment.find('/').unwrap_or(segment.len());
        if let Some(at) = segment[..host_end].rfind('@')
            && segment[..at].contains(':')
        {
            let replacement = "[已脱敏]";
            out.replace_range(auth_start..auth_start + at, replacement);
            cursor = auth_start + replacement.len() + 1;
        } else {
            cursor = auth_start;
        }
    }
}

fn redact_en_credential_pairs(out: &mut String) {
    const EN_KEYS: &[&str] = &[
        "api_key",
        "api-key",
        "api key",
        "apikey",
        "access_token",
        "access-token",
        "refresh_token",
        "refresh-token",
        "id_token",
        "owner_token",
        "client_secret",
        "set-cookie",
        "authorization",
        "password",
        "passcode",
        "passwd",
        "cookie",
        "secret",
        "token",
    ];
    for key in EN_KEYS {
        let mut cursor = 0usize;
        while cursor < out.len() {
            let lower = out[cursor..].to_ascii_lowercase();
            let Some(rel) = lower.find(key) else {
                break;
            };
            let pos = cursor + rel;
            let after_key = pos + key.len();
            let left_ok = pos == 0 || !is_ascii_word_char(out.as_bytes()[pos - 1]);
            if !left_ok || after_key >= out.len() {
                cursor = after_key;
                continue;
            }
            let first_after = out[after_key..].chars().next().unwrap_or(' ');
            if first_after.is_ascii_alphanumeric() || first_after == '_' {
                cursor = after_key;
                continue;
            }
            let rest = &out[after_key..];
            let mut sep_len = 0usize;
            let mut has_delim = false;
            for ch in rest.chars() {
                if ch.is_whitespace() || matches!(ch, ':' | '：' | '=' | '是' | '"' | '\'') {
                    has_delim = true;
                    sep_len += ch.len_utf8();
                } else {
                    break;
                }
            }
            let val_start = after_key + sep_len;
            if !has_delim || val_start >= out.len() || out[val_start..].starts_with("[已脱敏]") {
                cursor = val_start.max(after_key);
                continue;
            }
            let tok_len = token_end(&out[val_start..]);
            if tok_len > 0 {
                let replacement = " [已脱敏]";
                out.replace_range(after_key..val_start + tok_len, replacement);
                cursor = after_key + replacement.len();
            } else {
                cursor = after_key;
            }
        }
    }
}

fn redact_credential_pairs(out: &mut String) {
    const CN_KEYS: &[&str] = &["密码", "密钥", "验证码", "口令"];
    for key in CN_KEYS {
        let mut cursor = 0usize;
        while cursor < out.len() {
            let Some(rel) = out[cursor..].find(key) else {
                break;
            };
            let pos = cursor + rel;
            let after_key = pos + key.len();
            let rest = &out[after_key..];
            let mut sep_len = 0usize;
            for ch in rest.chars() {
                if ch.is_whitespace() || matches!(ch, ':' | '：' | '=' | '是' | '"' | '\'') {
                    sep_len += ch.len_utf8();
                } else {
                    break;
                }
            }
            let val_start = after_key + sep_len;
            if val_start >= out.len() || out[val_start..].starts_with("[已脱敏]") {
                cursor = val_start.max(after_key);
                continue;
            }
            let tok_len = token_end(&out[val_start..]);
            if tok_len > 0 {
                let replacement = " [已脱敏]";
                out.replace_range(after_key..val_start + tok_len, replacement);
                cursor = after_key + replacement.len();
            } else {
                cursor = after_key;
            }
        }
    }
    redact_en_credential_pairs(out);
}

const SECRET_PREFIXES: &[(&str, usize)] = &[
    ("github_pat_", 20),
    ("sk-", 8),
    ("gsk_", 16),
    ("xai-", 16),
    ("vck_", 16),
    ("xoxb-", 8),
    ("xoxp-", 8),
    ("xoxa-", 8),
    ("xoxo-", 8),
    ("xoxs-", 8),
    ("xoxr-", 8),
    ("ghp_", 20),
    ("gho_", 20),
    ("ghu_", 20),
    ("ghs_", 20),
    ("ghr_", 20),
    ("AIza", 30),
    ("AKIA", 16),
    ("ASIA", 16),
];

fn redact_problem_secrets(raw: &str) -> String {
    let mut out = raw.trim().to_string();
    redact_url_userinfo(&mut out);
    redact_auth_schemes(&mut out);
    redact_jwts(&mut out);
    for &(prefix, min_len) in SECRET_PREFIXES {
        redact_prefix_tokens(&mut out, prefix, min_len, true);
    }
    redact_en_credential_pairs(&mut out);
    out
}

/// Redact secrets (API keys, bearer/basic tokens, JWTs, AWS keys, URL credentials,
/// and Chinese/English password/secret pairs) before persisting task history.
fn redact_history_text(raw: &str, max_chars: usize) -> String {
    let mut out = raw.trim().to_string();
    redact_url_userinfo(&mut out);
    redact_auth_schemes(&mut out);
    redact_jwts(&mut out);
    for &(prefix, min_len) in SECRET_PREFIXES {
        redact_prefix_tokens(&mut out, prefix, min_len, true);
    }
    redact_credential_pairs(&mut out);
    out.chars().take(max_chars).collect()
}

impl TaskTrace {
    fn push_step(&mut self, text: &str) {
        self.push_command("", text);
    }

    fn push_command(&mut self, cmd_id: &str, line: &str) {
        let action = closed_history_action(line).to_string();
        let norm_id = (!cmd_id.trim().is_empty()).then(|| cmd_id.trim().to_string());
        if self.steps.len() < 32 {
            self.steps.push(action.clone());
            self.step_records.push(TaskStepRecord {
                cmd_id: norm_id,
                action,
                status: "done",
                ok: true,
                error: None,
                via: None,
            });
        }
    }

    fn record_command_result(&mut self, res: &CommandResult) {
        let via = res
            .observed
            .get("via")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_owned);
        let err_code = if res.ok {
            None
        } else {
            res.error
                .as_deref()
                .map(canonical_wire_error_code)
                .filter(|s| !s.is_empty())
        };
        let status = if res.ok { "done" } else { "failed" };

        if !res.cmd_id.is_empty()
            && let Some(idx) = self
                .step_records
                .iter()
                .rposition(|r| r.cmd_id.as_deref() == Some(res.cmd_id.as_str()))
        {
            let rec = &mut self.step_records[idx];
            rec.ok = res.ok;
            rec.status = status;
            rec.error = err_code;
            if via.is_some() {
                rec.via = via;
            }
            self.steps[idx] = if res.ok {
                rec.action.clone()
            } else {
                format!("失败 · {}", rec.action)
            };
            return;
        }

        if self.steps.len() < 32 {
            let action = "执行操作".to_string();
            let display = if res.ok {
                action.clone()
            } else {
                format!("失败 · {action}")
            };
            self.steps.push(display);
            self.step_records.push(TaskStepRecord {
                cmd_id: (!res.cmd_id.is_empty()).then(|| res.cmd_id.clone()),
                action,
                status,
                ok: res.ok,
                error: err_code,
                via,
            });
        }
    }

    fn push_approval(&mut self, summary: &str, approved: bool) {
        if self.approvals.len() < 16 {
            self.approvals.push(json!({
                "summary": closed_approval_action(summary),
                "approved": approved,
            }));
        }
    }
}

fn sync_trace_command_results<T: freefall_client_core::transport::Transport>(
    client: &Client<T>,
    recorded_total: &mut usize,
    trace: &mut TaskTrace,
) {
    let total = client.results_total();
    let delta = total.saturating_sub(*recorded_total);
    if delta == 0 {
        return;
    }
    let len = client.results.len();
    let start = len.saturating_sub(delta);
    for res in &client.results[start..] {
        trace.record_command_result(res);
    }
    *recorded_total = total;
}

/// Register any `BrainEvent::Commands` entries before draining newly completed `CommandResult`s
/// produced synchronously inside `Client::pump`, so early loop exits never leave failed steps
/// recorded as false successes in `task-history.json`.
fn record_pump_commands_and_results<T: freefall_client_core::transport::Transport>(
    client: &Client<T>,
    ev: Option<&BrainEvent>,
    recorded_total: &mut usize,
    trace: &mut TaskTrace,
) {
    if let Some(BrainEvent::Commands(cmds)) = ev {
        for cmd in &cmds.cmds {
            trace.push_command(&cmd.cmd_id, &cmd.line);
        }
    }
    sync_trace_command_results(client, recorded_total, trace);
}

fn resolve_live_mic_uid(req_mic: Option<&str>) -> Result<String, String> {
    if let Some(uid) = req_mic.map(str::trim).filter(|s| !s.is_empty()) {
        let valid_hex = uid.len() == 64 && uid.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b));
        if uid != "default" && !valid_hex {
            return Err("麦克风标识无效，请重新选择设备。".into());
        }
        return Ok(uid.to_owned());
    }
    Ok("default".into())
}

fn allowed_speech_language(raw: Option<&str>) -> Option<&'static str> {
    match raw.map(str::trim) {
        Some("zh") => Some("zh"),
        Some("yue") => Some("yue"),
        Some("en") => Some("en"),
        Some("ja") => Some("ja"),
        Some("ko") => Some("ko"),
        Some("es") => Some("es"),
        Some("fr") => Some("fr"),
        Some("de") => Some("de"),
        Some("pt") => Some("pt"),
        Some("ar") => Some("ar"),
        Some("hi") => Some("hi"),
        Some("ru") => Some("ru"),
        _ => None,
    }
}

#[allow(clippy::too_many_arguments)]
fn ensure_connected_session<'a>(
    run: &Arc<Run>,
    slot: &'a mut Option<PersistentSession>,
    official: bool,
    overlay: &NativeOverlayService,
    app: &AppHandle,
    req: &Value,
    service: &ResolvedService,
    shutdown_flag: &AtomicBool,
    voice_player: &Arc<NativeVoicePlayer>,
    voice_enabled: &Arc<AtomicBool>,
    seed_direct: bool,
) -> Result<(&'a mut PersistentSession, ResolvedScope), String> {
    ensure_connected_session_coded(
        run,
        slot,
        official,
        overlay,
        app,
        req,
        service,
        shutdown_flag,
        voice_player,
        voice_enabled,
        seed_direct,
    )
    .map_err(|(_, msg)| msg)
}

#[allow(clippy::too_many_arguments)]
fn ensure_connected_session_coded<'a>(
    run: &Arc<Run>,
    slot: &'a mut Option<PersistentSession>,
    official: bool,
    overlay: &NativeOverlayService,
    app: &AppHandle,
    req: &Value,
    service: &ResolvedService,
    shutdown_flag: &AtomicBool,
    voice_player: &Arc<NativeVoicePlayer>,
    voice_enabled: &Arc<AtomicBool>,
    seed_direct: bool,
) -> Result<(&'a mut PersistentSession, ResolvedScope), (&'static str, String)> {
    run.check().map_err(|e| ("stopped", e))?;
    if shutdown_flag.load(Ordering::Acquire) {
        return Err(("stopped", "已停止。".into()));
    }
    let mode_str = req["mode"].as_str().unwrap_or("drive");
    let mode = Mode::parse(mode_str).ok_or_else(|| ("task", "请检查操作模式。".to_string()))?;
    let confirm_risky = confirmation::enabled(req);
    let tolerance_str = req["tolerance"].as_str().unwrap_or("standard").to_string();
    let pointer_visual = pointer_visual_for_request(req);

    let scope = resolve_scope(req).map_err(|e| ("needs_target", e))?;
    run.check().map_err(|e| ("stopped", e))?;
    if mode == Mode::Drive {
        // Dispatch window style update onto the UI thread instead of calling
        // synchronous cross-thread `SetWindowPos` from the worker thread (avoids AB-BA deadlock).
        let app_ui = app.clone();
        let _ = app.run_on_main_thread(move || {
            if let Some(island_win) = app_ui.get_webview_window("island") {
                island::set_no_activate(&island_win, true);
            }
        });
        if let Some(required_pid) = island::restore_target_pid(req) {
            run.check().map_err(|e| ("stopped", e))?;
            app.state::<island::FocusTracker>().restore_external_focus(required_pid);
        }
    }

    let mut fp = BrainFingerprint::new(service.spec.clone(), official);
    fp.base_url = service.base_url.clone();
    fp.extra_args = vec!["--stt".into(), "off".into()];
    populate_external_control_arg(&mut fp, req);
    // Populate mic env on both `live` and single-shot `voice` turns so per-mic calibration
    // and per-mic DPAPI speaker verification work in OSS/single-shot mode too, while typed
    // turns (`op == "task"`) omit them and `BrainFingerprint::can_serve()` reuses the Brain.
    populate_turn_mic_env(&mut fp, req).map_err(|e| ("audio", e))?;
    populate_task_token_limit_env(&mut fp, req);
    if !official && let Some(lang) = allowed_speech_language(req["speechLanguage"].as_str()) {
        fp.extra_env.insert("STARDIVE_SPEECH_LANGUAGE".into(), lang.to_string());
    }
    let _ = app.emit(
        "progress",
        json!({"journalId": req["journalId"], "event": "status", "text": "正在连接本机服务"}),
    );
    let endpoint = app
        .state::<BrainManager>()
        .ensure_running_with_keys(fp, &service.keys)
        .map_err(|e| ("disconnected", e))?;
    crate::log_bridge_note(
        "INFO",
        "session_brain_ready",
        None,
        None,
        Some(i64::from(endpoint.port)),
    );

    if shutdown_flag.load(Ordering::Acquire) {
        return Err(("stopped", "已停止。".into()));
    }

    run.check().map_err(|e| ("stopped", e))?;
    voice_enabled.store(false, Ordering::Release);
    voice_player.flush();
    let drawing_on = req["drawingOn"].as_bool().unwrap_or(true);
    let draw_visible = !official
        && drawing_on
        && app
            .try_state::<crate::OverlayVisibility>()
            .is_some_and(|v| v.0.load(Ordering::Acquire));
    let allows_app_quit = allows_app_quit_for_request(req, Some(endpoint.owner_token.as_str()));
    let desired_key = build_session_key(
        endpoint.pid,
        &endpoint.ws_url,
        mode,
        &scope.scope_tag,
        confirm_risky,
        &tolerance_str,
        drawing_on,
        draw_visible,
        seed_direct,
        allows_app_quit,
    );

    let mut reusable = slot
        .as_ref()
        .is_some_and(|s| s.key == desired_key && !s.sender.is_closed() && s.sender.fatal_error().is_none());
    if reusable && let Some(existing) = slot.as_mut() {
        let fresh_voice = Box::new(SharedVoiceOutput::new(
            Arc::clone(voice_player),
            Arc::clone(voice_enabled),
        ));
        if !prepare_reused_client(&mut existing.client, mode, &tolerance_str, fresh_voice) {
            reusable = false;
        }
    }

    // Pass the selected display explicitly to WinCapture/WinInput instead of
    // mutating process-wide `STARDIVE_DISPLAY` (avoids UB and child env pollution).
    let display_key = scope.scope_tag.strip_prefix("screen:");

    if !reusable {
        *slot = None;

        let cruise_aligned = Arc::new(AtomicBool::new(false));
        let mut backends = freefall_windows::win::backends_with_overlay_and_cruise(
            mode == Mode::Background,
            drawing_on.then(|| overlay.clone()),
            display_key,
            Arc::clone(&cruise_aligned),
        )
        .map_err(|e| ("disconnected", e))?;

        if mode == Mode::Drive {
            backends.input = Box::new(freefall_windows::win::input::WinInput::desktop_with_display(
                display_key.map(str::to_owned),
            ));
            freefall_windows::win::catalog::prewarm_async();
        }

        run.check().map_err(|e| ("stopped", e))?;
        let mut transport =
            PrioritizedWsTransport::connect(&endpoint.ws_url, CONNECT_TIMEOUT, BackpressureConfig::default())
                .map_err(|e| ("disconnected", e))?;
        run.check().map_err(|e| ("stopped", e))?;
        transport.set_media_guard_verdict(freefall_windows::win::desktop_guard::media_verdict);
        let sender = transport.sender();

        let mut cfg = ClientConfig::new(freefall_windows::CLIENT_NAME);
        cfg.mode = mode;
        cfg.scope = scope
            .capture_scope(backends.capture.selected_display())
            .map_err(|e| ("needs_target", e))?;
        confirmation::configure(&mut cfg, confirm_risky);
        cfg.advertise_live = true;
        cfg.advertise_seed_direct = seed_direct;
        cfg.advertise_ui_surface = true;
        cfg.advertise_ui_pinned = true;
        cfg.pointer_visual = pointer_visual;
        cfg.draw_visible = draw_visible;
        cfg.takeover_cooldown_secs = 0.45;
        cfg.owner_token = Some(endpoint.owner_token.clone());
        cfg.allows_app_quit = allows_app_quit;

        let mut client = Client::new(cfg, transport, backends);
        client.final_gate().bind_run(run.input.token.clone());
        client.bind_screen_unavailable(app.state::<SessionHost>().screen_unavailable_flag());
        client.set_voice_output(Box::new(SharedVoiceOutput::new(
            Arc::clone(voice_player),
            Arc::clone(voice_enabled),
        )));
        if mode == Mode::Drive {
            client.set_pointer_tolerance(match tolerance_str.as_str() {
                "sensitive" => PointerTolerance::Sensitive,
                "assistive" => PointerTolerance::Assistive,
                _ => PointerTolerance::Standard,
            });
        }

        // Bidirectional owner_nonce / owner_proof HMAC-SHA256 handshake (cancels probe EXE).
        crate::log_bridge_note("INFO", "session_ws_connected", None, None, None);
        let created = client.start(CONNECT_TIMEOUT).map_err(|e| ("disconnected", e))?;
        run.check().map_err(|e| ("stopped", e))?;
        crate::log_bridge_note("INFO", "session_created", None, None, None);
        verify_disclosure(&created, service).map_err(|e| ("disconnected", e))?;

        *slot = Some(PersistentSession {
            key: desired_key,
            client,
            sender,
            cruise_aligned,
            provider: service.provider.clone(),
            provider_spec: service.spec.clone(),
            scope_description: scope.description.clone(),
            created,
        });
    }

    {
        let session = slot.as_mut().expect("session just initialized");
        session.client.reset_stopped_for_new_run();
        run.bind(session).map_err(|e| ("stopped", e))?;
    }
    // Bind the current run before queuing any post-handshake user data.
    if !reusable && let Ok(paths) = BrainRuntimePaths::discover_desktop() {
        let pending_clear =
            uses_managed_fastbrain_db(&service.provider) && has_pending_memory_clear(&paths.service_home);
        if is_memory_provider(&service.provider)
            && let Ok(mem) = load_dpapi_memory(&paths.service_home, &service.provider)
        {
            run.check().map_err(|e| ("stopped", e))?;
            let ok = {
                let session = slot.as_mut().expect("session just initialized");
                sender_can_deliver_control(&session.sender) && {
                    let clear_arg = pending_clear.then_some(true);
                    let res = if mem.enabled {
                        session
                            .client
                            .send_memory_set(&mem.format_context(), Some(true), clear_arg)
                    } else {
                        session.client.send_memory_set("", Some(false), clear_arg)
                    };
                    res.is_ok() && sender_can_deliver_control(&session.sender)
                }
            };
            if !ok {
                *slot = None;
                return Err(("disconnected", "本机执行连接中断：记忆状态同步失败。".into()));
            }
            if pending_clear {
                clear_pending_memory_clear(&paths.service_home);
            }
        } else if pending_clear {
            run.check().map_err(|e| ("stopped", e))?;
            let ok = {
                let session = slot.as_mut().expect("session just initialized");
                sender_can_deliver_control(&session.sender)
                    && session.client.send_memory_set("", Some(false), Some(true)).is_ok()
                    && sender_can_deliver_control(&session.sender)
            };
            if !ok {
                *slot = None;
                return Err(("disconnected", "本机执行连接中断：记忆状态同步失败。".into()));
            }
            clear_pending_memory_clear(&paths.service_home);
        }
    }
    Ok((slot.as_mut().expect("session just initialized"), scope))
}

// A Listening label can also follow a question or an unverified dispatch.
// Only a completed task can be saved as a successful interaction.
fn task_completed(state: Option<&str>, needs_input: bool) -> bool {
    state == Some("done") && !needs_input
}

/// Settles `execute_task` cleanly on `Label("Listening")` after `Label("Working")`
/// when Brain answered without creating a tracked task (e.g. `live_text` turns or
/// typed self-quit question/cancel/unavailable replies bracketed with `Working`/`Listening`).
fn should_settle_on_listening(live_text: bool, has_answers: bool, task_state: Option<&str>) -> bool {
    (live_text || has_answers) && task_state.is_none()
}

const ALLOWED_TASK_TOKEN_LIMITS: [u64; 4] = [0, 1_000_000, 2_000_000, 5_000_000];

fn normalized_task_token_limit(raw: Option<&Value>) -> Option<u64> {
    let value = raw?;
    if value.is_null() {
        return None;
    }
    let parsed = value.as_u64()?;
    ALLOWED_TASK_TOKEN_LIMITS.contains(&parsed).then_some(parsed)
}

fn populate_external_control_arg(fp: &mut BrainFingerprint, req: &Value) {
    if req["externalControl"].as_bool().unwrap_or(false) {
        fp.extra_args.push("--external-control".into());
    }
}

fn populate_task_token_limit_env(fp: &mut BrainFingerprint, req: &Value) {
    let Some(limit) = normalized_task_token_limit(req.get("taskTokenLimit")) else {
        return;
    };
    // Leave FREEFALL_LIVE_MAX_TOKENS unset for the untouched Unlimited (0) default
    // so user config.toml `live_max_tokens` is preserved (macOS AppState.swift parity);
    // export "0" only when the user explicitly chose Unlimited in Settings.
    let explicit = req["taskTokenLimitExplicit"].as_bool().unwrap_or(false);
    if limit > 0 || explicit {
        fp.extra_env
            .insert("FREEFALL_LIVE_MAX_TOKENS".into(), limit.to_string());
    }
}

fn populate_turn_mic_env(fp: &mut BrainFingerprint, req: &Value) -> Result<(), String> {
    if matches!(req["op"].as_str(), Some("live" | "voice")) {
        let uid = resolve_live_mic_uid(req["micProfile"].as_str())?;
        fp.extra_env.insert("STARDIVE_WINDOWS_MIC".into(), uid);
        if req["op"] == "live" {
            fp.extra_env.insert(
                "STARDIVE_SPEAKER".into(),
                req["speaker"].as_str().unwrap_or("off").trim().to_owned(),
            );
        }
    }
    Ok(())
}

#[allow(clippy::too_many_arguments)]
fn execute_task(
    run: &Arc<Run>,
    slot: &mut Option<PersistentSession>,
    official: bool,
    overlay: &NativeOverlayService,
    app: &AppHandle,
    req: &Value,
    rx: &mpsc::Receiver<HostCmd>,
    shutdown_flag: &AtomicBool,
    voice_player: &Arc<NativeVoicePlayer>,
    voice_enabled: &Arc<AtomicBool>,
    raixis_profile: &Arc<Mutex<AccountState>>,
    trace: &mut TaskTrace,
) -> Result<Value, String> {
    let text = req["text"]
        .as_str()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .ok_or_else(|| "请输入指令。".to_string())?
        .to_string();
    let journal_id = req["journalId"].as_str().unwrap_or("").to_string();
    journal::append(&journal_id, json!({"event": "embedded_task_start"}));

    let req_provider = req["provider"].as_str().unwrap_or(if official { "raixis" } else { "" });
    let service = match resolve_service_coded(req, official) {
        Ok(s) => s,
        Err((code, msg)) => {
            emit_task_terminal_error(app, Some(&req["journalId"]), code, &msg, req_provider);
            return Err(msg);
        }
    };
    let profile = if service.provider == "raixis" {
        let prof = raixis_profile.lock().ok().and_then(|g| g.profile.clone());
        if let Some(ref p) = prof
            && let Err((code, msg)) = p.validate_for_run_code()
        {
            emit_task_terminal_error(app, Some(&req["journalId"]), code, &msg, &service.provider);
            return Err(msg);
        }
        prof
    } else {
        None
    };

    let seed_direct = seed_direct_for(&service.provider, profile.as_ref().is_some_and(|p| p.qwen_realtime));
    let (session, scope) = match ensure_connected_session_coded(
        run,
        slot,
        official,
        overlay,
        app,
        req,
        &service,
        shutdown_flag,
        voice_player,
        voice_enabled,
        seed_direct,
    ) {
        Ok(pair) => pair,
        Err((code, msg)) => {
            emit_task_terminal_error(app, Some(&req["journalId"]), code, &msg, &service.provider);
            return Err(msg);
        }
    };

    let _ = app.emit(
        "progress",
        json!({"journalId": req["journalId"], "event": "status", "text": format!("正在处理 · {}", scope.description)}),
    );

    let report = |stage| {
        crate::funnel::report(
            app,
            profile.as_ref(),
            &service.provider,
            stage,
            req["mode"].as_str().unwrap_or("drive"),
        );
    };
    report(crate::funnel::Stage::Share);
    // A held first attempt is normal. Observe the first actual successful frame,
    // including later paced captures. Never infer access from the scope picker.
    let mut on_frame = crate::funnel::once_captured(|| {
        report(crate::funnel::Stage::Permissions);
    });
    let live_provider = if service.provider == "raixis" && profile.as_ref().is_some_and(|p| p.qwen_realtime) {
        Some(RAIXIS_QWEN_LIVE)
    } else {
        None
    };
    let live_text = live_provider.is_some();
    session
        .cruise_aligned
        .store(should_align_cruise(session.key.mode, live_provider), Ordering::Release);

    let first_sent = match session.client.capture_once() {
        Ok(sent) => sent,
        Err(err) => {
            *slot = None;
            let msg = format!("无法继续捕获所选范围：{err}");
            emit_task_terminal_error(app, Some(&req["journalId"]), "capture_start", &msg, &service.provider);
            return Err(msg);
        }
    };
    on_frame(first_sent);
    if session.client.stopped() {
        return Ok(json!({"stopped": true, "reason": "escape", "text": "", "needs_input": false}));
    }

    run.check()?;
    if let Err(err) = session.client.send_text_with_live_provider(&text, live_provider) {
        *slot = None;
        let msg = format!("本机执行连接中断：{err}");
        emit_task_terminal_error(app, Some(&req["journalId"]), "disconnected", &msg, &service.provider);
        return Err(msg);
    }
    report(crate::funnel::Stage::Command);

    let started = Instant::now();
    let mut pacer = FramePacer::default();
    if first_sent {
        pacer.note_sent(started, session.client.last_frame_captured_at());
    } else {
        pacer.note_attempt(started);
    }
    let mut last_sample = started;
    let mut action_armed_at: Option<Instant> = None;

    let mut answers: Vec<String> = Vec::new();
    let mut needs_input = false;
    let mut question_options: Vec<String> = Vec::new();
    let mut our_task_id: Option<Value> = None;
    let mut task_state: Option<String> = None;
    let mut busy_seen = false;
    let mut last_error: Option<BrainErrorDecision> = None;
    let mut recorded_results_total = session.client.results_total();
    let mut drop_session = false;
    let mut pending_confirm: Option<Card> = None;

    let mut escaped_stop = false;
    let mut app_quit_requested = false;
    let outcome: Result<(), String> = loop {
        run.check()?;
        if shutdown_flag.load(Ordering::Acquire) {
            fail_closed_confirm(app, &mut session.client, &mut pending_confirm, Some(trace));
            let _ = session.client.send_user_stop();
            drop_session = true;
            break Err("已停止。".into());
        }

        let mut decision = None;
        // Drain urgent host commands without blocking.
        let mut stop_err: Option<String> = None;
        loop {
            run.check()?;
            match rx.try_recv() {
                Ok(HostCmd::DismissInk { latest }) => {
                    let _ = if latest {
                        session.client.dismiss_latest()
                    } else {
                        session.client.dismiss_ink()
                    };
                }
                Ok(HostCmd::ConfirmDecision { confirm_id, approved }) => {
                    if !approved && pending_confirm.as_ref().is_some_and(|c| c.id == confirm_id) {
                        decision = Some((confirm_id, false));
                    }
                }
                Ok(HostCmd::ConfirmText {
                    confirm_id,
                    text,
                    reply,
                }) => {
                    let (resolved, status) = resolve_confirm_text(&pending_confirm, &confirm_id, &text, Instant::now());
                    if let Some(dec) = resolved {
                        decision = Some(dec);
                    }
                    let _ = reply.send(status);
                }
                Ok(HostCmd::MemorySync {
                    provider,
                    text: m,
                    enabled,
                    clear,
                }) => {
                    let resident_provider = session.provider.clone();
                    if memory_sync_matches(&provider, Some(&resident_provider)) {
                        if !send_provider_memory_sync(
                            &mut session.client,
                            &session.sender,
                            &provider,
                            &resident_provider,
                            &m,
                            enabled,
                            clear,
                        ) {
                            fail_closed_confirm(app, &mut session.client, &mut pending_confirm, Some(trace));
                            drop_session = true;
                            let msg = "本机执行连接中断：记忆状态同步失败。".to_string();
                            emit_task_terminal_error(
                                app,
                                Some(&req["journalId"]),
                                "disconnected",
                                &msg,
                                &service.provider,
                            );
                            stop_err = Some(msg);
                            break;
                        }
                    } else if should_mark_deferred_fastbrain_clear(&provider, Some(&resident_provider), clear)
                        && let Ok(paths) = BrainRuntimePaths::discover_desktop()
                    {
                        mark_pending_memory_clear(&paths.service_home);
                    }
                }
                Ok(HostCmd::UiAction { action, .. }) => {
                    let _ = session.client.send_ui_action(&action);
                }
                Ok(HostCmd::AnswerInsert { text: insert_text, .. }) => {
                    let _ = session.client.send_answer_insert(&insert_text);
                }
                Ok(HostCmd::Disconnect) => {
                    fail_closed_confirm(app, &mut session.client, &mut pending_confirm, Some(trace));
                    let _ = session.client.send_user_stop();
                    drop_session = true;
                    stop_err = Some("已停止。".into());
                    break;
                }
                Ok(HostCmd::Shutdown) | Err(mpsc::TryRecvError::Disconnected) => {
                    // Propagate shutdown via `shutdown_flag` so outer `run_session_worker` exits immediately.
                    shutdown_flag.store(true, Ordering::Release);
                    fail_closed_confirm(app, &mut session.client, &mut pending_confirm, Some(trace));
                    let _ = session.client.send_user_stop();
                    drop_session = true;
                    stop_err = Some("已停止。".into());
                    break;
                }
                Err(mpsc::TryRecvError::Empty) => break,
                Ok(_) => {}
            }
        }
        if let Some(err) = stop_err {
            break Err(err);
        }

        if let Err(err) = session.client.poll_user() {
            fail_closed_confirm(app, &mut session.client, &mut pending_confirm, Some(trace));
            drop_session = true;
            let msg = format!("键鼠安全监控异常：{err}");
            emit_task_terminal_error(app, Some(&req["journalId"]), "disconnected", &msg, &service.provider);
            break Err(msg);
        }
        if session.client.take_escape_pressed() && pending_confirm.is_some() {
            fail_closed_confirm(app, &mut session.client, &mut pending_confirm, Some(trace));
            voice_player.flush();
        }
        if session.client.stopped() {
            fail_closed_confirm(app, &mut session.client, &mut pending_confirm, Some(trace));
            let _ = app.emit_to("island", "ui_surface_escape", json!({}));
            let _ = app.emit_to("pinned", "ui_surface_escape", json!({}));
            escaped_stop = true;
            break Ok(());
        }

        // Process Stop and physical takeover before acting on a queued click.
        let confirm_res = poll_confirmation(app, &mut session.client, &mut pending_confirm, decision, Some(trace));
        sync_trace_command_results(&session.client, &mut recorded_results_total, trace);
        if let Err(err) = confirm_res {
            drop_session = true;
            let msg = format!("确认回传失败：{err}");
            emit_task_terminal_error(app, Some(&req["journalId"]), "disconnected", &msg, &service.provider);
            break Err(msg);
        }
        let now = Instant::now();
        let mut wait = if session.client.has_pending_inspect() {
            Duration::ZERO
        } else {
            LOCAL_SAMPLE_INTERVAL
                .saturating_sub(now.saturating_duration_since(last_sample))
                .min(Duration::from_millis(25))
        };
        if let Some(due) = pacer.next_due_in(now) {
            wait = wait.min(due);
        }

        if let Some(card) = &pending_confirm {
            wait = wait.min(card.deadline.saturating_duration_since(now));
        }
        let prev_results = session.client.results_total();
        let ev = match session.client.pump(wait) {
            Ok(ev) => ev,
            Err(err) => {
                sync_trace_command_results(&session.client, &mut recorded_results_total, trace);
                drop_session = true;
                let msg = format!("本机执行连接中断：{err}");
                emit_task_terminal_error(app, Some(&req["journalId"]), "disconnected", &msg, &service.provider);
                break Err(msg);
            }
        };
        record_pump_commands_and_results(&session.client, ev.as_ref(), &mut recorded_results_total, trace);
        if session.client.stopped() {
            fail_closed_confirm(app, &mut session.client, &mut pending_confirm, Some(trace));
            let _ = app.emit_to("island", "ui_surface_escape", json!({}));
            let _ = app.emit_to("pinned", "ui_surface_escape", json!({}));
            escaped_stop = true;
            break Ok(());
        }

        if let Some(ref event) = ev {
            if confirmation::invalidates_card(event) {
                fail_closed_confirm(app, &mut session.client, &mut pending_confirm, Some(trace));
            }
            match event {
                BrainEvent::UiSurface(surface) => {
                    emit_ui_surface(app, surface);
                }
                BrainEvent::UiSurfaceClose(close) => {
                    let _ = app.emit_to("island", "ui_surface_close", close);
                    let _ = app.emit_to("pinned", "ui_surface_close", close);
                }
                BrainEvent::AppQuit(_) => {
                    pending_confirm = None;
                    voice_enabled.store(false, Ordering::Release);
                    voice_player.flush();
                    app.state::<NativeAudioService>().interrupt();
                    drop_session = true;
                    app_quit_requested = true;
                    break Ok(());
                }
                BrainEvent::Say(s) => {
                    let is_q = s.kind.as_deref() == Some("question");
                    let raw_opts = if is_q {
                        clean_options(s.options.as_deref())
                    } else {
                        Vec::new()
                    };
                    let (clean_text, options) = strip_legacy_confirmation(&s.text, is_q, raw_opts);
                    if is_q {
                        needs_input = true;
                        question_options = options.clone();
                    } else {
                        question_options.clear();
                    }
                    answers.push(clean_text.clone());
                    crate::log_bridge_note(
                        "INFO",
                        "task_say_emit",
                        None,
                        None,
                        Some(clean_text.chars().count() as i64),
                    );
                    let _ = app.emit(
                        "progress",
                        json!({"journalId": req["journalId"], "event": "answer", "text": clean_text, "question": is_q, "options": options}),
                    );
                }
                BrainEvent::LiveTranscript(tr) if tr.role == Speaker::Agent => {
                    let is_final = tr.is_final == Some(true);
                    let is_q = tr.kind.as_deref() == Some("question");
                    let raw_opts = if is_q {
                        clean_options(tr.options.as_deref())
                    } else {
                        Vec::new()
                    };
                    let (clean_text, options) = strip_legacy_confirmation(&tr.text, is_q, raw_opts);
                    if is_q && is_final {
                        needs_input = true;
                        question_options = options.clone();
                    }
                    if !clean_text.trim().is_empty() {
                        if is_final {
                            answers.push(clean_text.clone());
                            crate::log_bridge_note(
                                "INFO",
                                "task_transcript_emit",
                                None,
                                None,
                                Some(clean_text.chars().count() as i64),
                            );
                        }
                        let _ = app.emit(
                            "progress",
                            json!({"journalId": req["journalId"], "event": "answer", "text": clean_text, "final": is_final, "question": is_q, "options": options}),
                        );
                    }
                }
                BrainEvent::ConfirmRequest(r) => {
                    begin_island_confirm(
                        app,
                        &mut session.client,
                        &mut pending_confirm,
                        &req["journalId"],
                        &scope.description,
                        r,
                        confirmation::task_limit(req).max(confirmation::LIVE_LIMIT),
                        false,
                        Some(trace),
                    );
                }
                BrainEvent::Commands(cmds) => {
                    if let Some(first) = cmds.cmds.first() {
                        let verb = first.line.split_whitespace().next().unwrap_or("do");
                        let _ = app.emit(
                            "progress",
                            json!({"journalId": req["journalId"], "event": "step", "verb": verb}),
                        );
                    }
                }
                BrainEvent::Error(e) => {
                    let err_tid = e.task_id.as_ref().and_then(wire_task_id_key);
                    let our_id_key = our_task_id.as_ref().and_then(json_task_id_key);
                    if !error_matches_task(err_tid.as_deref(), our_id_key.as_deref()) {
                        crate::log_bridge_note("INFO", "task_ignored_other_task_error", Some(&e.code), None, None);
                    } else if is_non_terminal_error_event(e) {
                        crate::log_bridge_note("INFO", "task_non_terminal_error", Some(&e.code), None, None);
                    } else if task_state.as_deref() == Some("active")
                        && err_tid.is_none()
                        && is_non_task_auxiliary_error_code(&e.code)
                    {
                        crate::log_bridge_note("INFO", "task_ignored_auxiliary_error", Some(&e.code), None, None);
                    } else {
                        if matches!(e.category.as_deref(), Some("auth" | "credits"))
                            || matches!(e.code.as_str(), "insufficient_credits" | "auth_expired")
                            || (e.category.is_none() && is_auth_or_billing_error(&e.message))
                        {
                            mark_raixis_profile_stale(raixis_profile);
                        }
                        let dec =
                            classify_brain_error_event(e, &service.provider, task_state.as_deref() == Some("active"));
                        last_error = Some(dec.clone());
                        if should_abort_task_event(e, our_id_key.as_deref(), task_state.as_deref(), live_text) {
                            let _ = app.emit(
                                "progress",
                                progress_error_event_payload(false, Some(&req["journalId"]), &dec, true),
                            );
                            break Err(dec.text);
                        }
                    }
                }
                BrainEvent::Label(l) => {
                    let _ = app.emit(
                        "progress",
                        json!({"journalId": req["journalId"], "event": "status", "text": label_cn(&l.label)}),
                    );
                    if l.label == "Paused" {
                        let was_busy = std::mem::take(&mut busy_seen);
                        if live_text && task_state.is_none() {
                            if let Some(dec) = last_error.take() {
                                let _ = app.emit(
                                    "progress",
                                    progress_error_event_payload(false, Some(&req["journalId"]), &dec, true),
                                );
                                break Err(dec.text);
                            }
                            break Err("任务已停止。".into());
                        }
                        if was_busy {
                            match task_state.as_deref() {
                                Some("done") => break Ok(()),
                                Some("stopped") | Some("failed") => {
                                    if let Some(dec) = last_error.take() {
                                        let _ = app.emit(
                                            "progress",
                                            progress_error_event_payload(false, Some(&req["journalId"]), &dec, true),
                                        );
                                        break Err(dec.text);
                                    }
                                    break Err("任务已停止。".into());
                                }
                                _ => {}
                            }
                        }
                    } else if l.label == "Listening" {
                        if std::mem::take(&mut busy_seen) {
                            if should_settle_on_listening(live_text, !answers.is_empty(), task_state.as_deref()) {
                                break Ok(());
                            }
                            match task_state.as_deref() {
                                Some("done") => break Ok(()),
                                Some("stopped") | Some("failed") => {
                                    if let Some(dec) = last_error.take() {
                                        let _ = app.emit(
                                            "progress",
                                            progress_error_event_payload(false, Some(&req["journalId"]), &dec, true),
                                        );
                                        break Err(dec.text);
                                    }
                                    break Err("任务已停止。".into());
                                }
                                _ => {}
                            }
                        }
                    } else {
                        busy_seen = true;
                    }
                }
                BrainEvent::TaskUpdated(t) => {
                    if our_task_id.is_none() && t.origin.as_deref() == Some("model") {
                        // Ignore unrelated model tasks.
                    } else {
                        if our_task_id.is_none() && t.state == "active" && t.title == text {
                            our_task_id = Some(t.task_id.clone());
                        }
                        let mine = match &our_task_id {
                            Some(id) => *id == t.task_id,
                            None => t.title == text,
                        };
                        if mine && (our_task_id.is_some() || matches!(t.state.as_str(), "done" | "stopped" | "failed"))
                        {
                            needs_input |= t.needs_input == Some(true);
                            task_state = Some(t.state.clone());
                            if t.needs_input == Some(true) {
                                needs_input = true;
                            }
                        }
                        if mine && !busy_seen {
                            match task_state.as_deref() {
                                Some("done") => break Ok(()),
                                Some("stopped") | Some("failed") => {
                                    if let Some(dec) = last_error.take() {
                                        let _ = app.emit(
                                            "progress",
                                            progress_error_event_payload(false, Some(&req["journalId"]), &dec, true),
                                        );
                                        break Err(dec.text);
                                    }
                                    break Err("任务已停止。".into());
                                }
                                _ => {}
                            }
                        }
                    }
                }
                _ => {}
            }
        }
        // Frame pacing refresh while task executes.
        match step_frame_pacer(
            &mut session.client,
            &mut pacer,
            &mut last_sample,
            &mut action_armed_at,
            prev_results,
            ev.as_ref(),
        ) {
            Ok(sent) => on_frame(sent),
            Err(err) => {
                drop_session = true;
                let msg = format!("画面捕获中断：{err}");
                emit_task_terminal_error(app, Some(&req["journalId"]), "capture_start", &msg, &service.provider);
                break Err(msg);
            }
        }
    };

    if app_quit_requested {
        *slot = None;
        return Ok(json!({
            "text": "",
            "needs_input": false,
            "completed": false,
            "app_quit": true,
        }));
    }
    if let Some(ref mut s) = *slot {
        sync_trace_command_results(&s.client, &mut recorded_results_total, trace);
        fail_closed_confirm(app, &mut s.client, &mut pending_confirm, Some(trace));
        let _ = s.client.release_input();
    } else if let Some(card) = pending_confirm.take() {
        trace.push_approval(&card.summary, false);
        dismiss_card(app, &card, false, false);
    }
    if drop_session {
        *slot = None;
    }
    journal::append(
        &journal_id,
        json!({"event": "embedded_task_exit", "ok": outcome.is_ok()}),
    );

    outcome?;
    if escaped_stop {
        return Ok(json!({
            "stopped": true,
            "reason": "escape",
            "text": "",
            "needs_input": false,
        }));
    }

    // Record completed user task into local DPAPI memory so Settings UI stays in sync.
    let completed = task_completed(task_state.as_deref(), needs_input);
    if completed
        && let Ok(paths) = BrainRuntimePaths::discover_desktop()
        && is_memory_provider(&service.provider)
    {
        match record_memory(&paths.service_home, &service.provider, &text) {
            Ok(Some(mem)) => {
                if let Some(ref mut s) = *slot {
                    let _ = s.client.send_memory_set(&mem.format_context(), Some(mem.enabled), None);
                }
            }
            Err(message) => {
                let _ = app.emit_to("main", "storage-warning", message);
            }
            Ok(None) => {}
        }
    }

    let mut out = json!({
        "text": answers.join("\n"),
        "needs_input": needs_input,
        "completed": completed,
    });
    if !question_options.is_empty() {
        out["options"] = json!(question_options);
    }
    Ok(out)
}

#[allow(clippy::too_many_arguments)]
fn execute_live(
    run: &Arc<Run>,
    slot: &mut Option<PersistentSession>,
    official: bool,
    overlay: &NativeOverlayService,
    app: &AppHandle,
    req: &Value,
    rx: &mpsc::Receiver<HostCmd>,
    shutdown_flag: &AtomicBool,
    live_idle: &AtomicBool,
    live_audio: &Arc<Mutex<Option<Arc<LiveAudioBridge>>>>,
    voice_player: &Arc<NativeVoicePlayer>,
    voice_enabled: &Arc<AtomicBool>,
    raixis_profile: &Arc<Mutex<AccountState>>,
) -> Result<Value, String> {
    let _live_idle_guard = LiveIdleReset(live_idle);
    let stream_id = req["stream"]
        .as_str()
        .filter(|s| s.len() == 36)
        .ok_or_else(|| "实时语音会话标识无效。".to_string())?
        .to_string();
    let provider_name = req["provider"].as_str().unwrap_or(if official { "raixis" } else { "" });
    if !official {
        return Err("开源自编译版不提供锐识连续语音，请使用本机单次语音或打字。".into());
    }
    if provider_name != "raixis" {
        return Err("StarDive 仅支持通过锐识网关使用连续语音，请从小岛使用前台或后台模式。".into());
    }
    let speech = match req.get("speech") {
        None | Some(Value::Null) => "raixis-live",
        Some(Value::String(s)) => s.as_str(),
        Some(_) => "",
    };
    // Never reinterpret a stale on-device preference as permission for cloud audio.
    if let Err(msg) = validate_live_speech_mode(speech) {
        emit_live_terminal_error(app, &stream_id, "audio", &msg, "raixis");
        return Err(msg);
    }

    let paths = BrainRuntimePaths::discover_desktop()?;
    let _speaker = match validate_speaker_mode(req, &paths.service_home) {
        Ok(s) => s,
        Err(msg) => {
            emit_live_terminal_error(app, &stream_id, "audio", &msg, "raixis");
            return Err(msg);
        }
    };

    let profile = raixis_profile.lock().ok().and_then(|g| g.profile.clone());
    if let Some(ref p) = profile
        && let Err((code, msg)) = p.validate_for_run_code()
    {
        emit_live_terminal_error(app, &stream_id, code, &msg, "raixis");
        return Err(msg);
    }

    let (live_provider, supports_voice, hosted) =
        if speech == "raixis-live" && profile.as_ref().is_some_and(|p| p.signed && p.realtime) {
            if profile.as_ref().is_some_and(|p| p.qwen_realtime) {
                // Fast-brain (ADR 0002): Audio In Only (`speak: false`).
                (RAIXIS_QWEN_LIVE, false, true)
            } else {
                // Seed-Realtime: native WASAPI streaming downlink voice (`speak: true`).
                (RAIXIS_REALTIME_LIVE, true, true)
            }
        } else {
            (RAIXIS_SEED, false, false)
        };

    let speak_voice = negotiate_playback(official, supports_voice, req["read"].as_bool());
    // Stay silent until the island rechecks the current preference on live.state.
    voice_enabled.store(false, Ordering::Release);
    let _ = app.emit_to(
        "island",
        "live",
        json!({"stream": stream_id, "kind": "route", "hosted": hosted, "nativePlayback": speak_voice}),
    );

    let service = match resolve_service_coded(req, official) {
        Ok(s) => s,
        Err((code, msg)) => {
            emit_live_terminal_error(app, &stream_id, code, &msg, provider_name);
            return Err(msg);
        }
    };
    let mut scope = {
        let seed_direct = seed_direct_for(&service.provider, profile.as_ref().is_some_and(|p| p.qwen_realtime));
        let (session, initial_scope) = match ensure_connected_session_coded(
            run,
            slot,
            official,
            overlay,
            app,
            req,
            &service,
            shutdown_flag,
            voice_player,
            voice_enabled,
            seed_direct,
        ) {
            Ok(pair) => pair,
            Err((code, msg)) => {
                emit_live_terminal_error(app, &stream_id, code, &msg, &service.provider);
                return Err(msg);
            }
        };
        if session.created.voice_local == Some(true) {
            let msg = "本机服务已启用本地转写，无法开启连续语音。".to_string();
            emit_live_terminal_error(app, &stream_id, "audio", &msg, &service.provider);
            return Err(msg);
        }
        initial_scope
    };

    let report = |stage| {
        crate::funnel::report(
            app,
            profile.as_ref(),
            &service.provider,
            stage,
            req["mode"].as_str().unwrap_or("drive"),
        );
    };
    report(crate::funnel::Stage::Share);
    // A held first attempt is normal. Observe the first actual successful frame,
    // including later paced captures. Never infer access from the scope picker.
    let mut on_frame = crate::funnel::once_captured(|| {
        report(crate::funnel::Stage::Permissions);
        crate::log_bridge_note("INFO", "live_capture_ok", Some("live"), None, None);
    });
    let (first_sent, bridge, audio_err_rx, first_captured_at) = {
        let session = slot.as_mut().expect("live session connected");
        session.cruise_aligned.store(
            should_align_cruise(session.key.mode, Some(live_provider)),
            Ordering::Release,
        );
        let sent = match session.client.capture_once() {
            Ok(sent) => sent,
            Err(err) => {
                *slot = None;
                let msg = format!("无法继续捕获所选范围：{err}");
                emit_live_terminal_error(app, &stream_id, "capture_start", &msg, &service.provider);
                return Err(msg);
            }
        };
        on_frame(sent);
        if session.client.stopped() {
            return Ok(json!({"stopped": true, "reason": "escape", "text": ""}));
        }

        // Bind 20 ms raw WASAPI capture directly to `PrioritizedSender` (kind 2 binary frames)
        // with a dedicated per-run error channel decoupled from `HostCmd`.
        let (audio_err_tx, err_rx) = mpsc::sync_channel::<String>(1);
        let br = Arc::new(LiveAudioBridge {
            run: run.input.token.clone(),
            stream_id: stream_id.clone(),
            can_play: speak_voice,
            sender: Mutex::new(session.sender.clone()),
            started: session.client.started_at(),
            seq: AtomicU32::new(0),
            decision_audio: Mutex::new(None),
            active: AtomicBool::new(false),
            error_tx: audio_err_tx,
        });
        if let Ok(mut g) = live_audio.lock() {
            *g = Some(Arc::clone(&br));
        }

        // Drain any stray idle events before starting a new live turn.
        if !drain_live_backlog(&mut session.client) {
            *slot = None;
            let msg = "旧语音会话未清空，请重新提交。".to_string();
            emit_live_terminal_error(app, &stream_id, "live_error", &msg, &service.provider);
            return Err(msg);
        }
        run.check()?;
        let _ = app.emit(
            "progress",
            json!({"journalId": req["journalId"], "event": "status", "text": "正在启动语音"}),
        );
        if let Err(err) = session.client.start_live(Some(live_provider), speak_voice) {
            *slot = None;
            let msg = format!("实时语音启动失败：{err}");
            emit_live_terminal_error(app, &stream_id, "live_error", &msg, &service.provider);
            return Err(msg);
        }
        crate::log_bridge_note("INFO", "live_start_sent", Some("live"), None, None);
        (sent, br, err_rx, session.client.last_frame_captured_at())
    };

    let started = Instant::now();
    let mut live_state_started = started;
    let mut saw_live_state = false;
    let mut audio = LiveMic::Listening;
    let mut user_muted = false;
    let mut need_stop_drain = false;
    let mut pacer = FramePacer::default();
    if first_sent {
        pacer.note_sent(started, first_captured_at);
    } else {
        pacer.note_attempt(started);
    }
    let mut last_sample = started;
    let mut action_armed_at: Option<Instant> = None;
    let mut task_active = false;
    let mut active_task_id: Option<String> = None;
    let mut busy_label = false;
    let mut turn_starting_until: Option<Instant> = None;
    let mut last_answers: Vec<String> = Vec::new();
    let mut end_error: Option<String> = None;
    let mut ended_muted = false;
    let mut app_quit_requested = false;
    let live_max = freefall_client_core::runner::live_max_duration();
    let mut hit_limit = false;
    let mut pending_confirm: Option<Card> = None;
    let mut spoken_answer: Option<(String, bool)> = None;
    let mut reconnect_attempts: usize = 0;
    let mut terminal_rejected = false;
    let mut queued_event: Option<BrainEvent> = None;
    let mut deferred_cmds: std::collections::VecDeque<HostCmd> = std::collections::VecDeque::new();
    let mut live_history = LiveTaskHistoryTracker::default();
    let mut turn_started_at: Option<(SystemTime, Instant)> = None;
    let mut turn_trace = TaskTrace::default();
    let mut turn_answers: Vec<String> = Vec::new();
    let mut turn_error: Option<String> = None;
    let mut pending_turn_error: Option<BrainErrorDecision> = None;
    let mut last_live_emitted_error: Option<BrainErrorDecision> = None;
    let mut recorded_results_total = slot.as_ref().map_or(0, |s| s.client.results_total());
    let mut last_muted_state_sync = Instant::now();

    loop {
        let now_idle = Instant::now();
        let busy_now = busy_label || live_turn_handoff_active(turn_starting_until, now_idle);
        let is_idle = compute_live_idle(saw_live_state, task_active, busy_now, pending_confirm.is_some());
        live_idle.store(is_idle, Ordering::Release);
        run.check()?;
        if shutdown_flag.load(Ordering::Acquire) {
            bridge.active.store(false, Ordering::Release);
            bridge.clear_decision_audio();
            if let Some(ref mut s) = *slot {
                fail_closed_confirm(app, &mut s.client, &mut pending_confirm, Some(&mut turn_trace));
                let _ = s.client.stop_live(false);
                let _ = s.client.release_input();
            }
            *slot = None;
            return Err("已停止。".into());
        }

        let mut disconnect_failure: Option<(&'static str, String)> = None;
        if let Ok(error) = audio_err_rx.try_recv() {
            disconnect_failure = Some(("实时音频通道已断开", error));
        }

        if disconnect_failure.is_none() {
            let session = slot.as_mut().expect("live session connected");
            if audio.timed_out(Instant::now(), LIVE_START_TIMEOUT) {
                bridge.active.store(false, Ordering::Release);
                bridge.clear_decision_audio();
                fail_closed_confirm(app, &mut session.client, &mut pending_confirm, Some(&mut turn_trace));
                let _ = session.client.stop_live(false);
                let _ = session.client.release_input();
                *slot = None;
                let msg = "等待收音状态超时，通话已停止。请核对最后一步。".to_string();
                if last_live_emitted_error.is_none() {
                    emit_live_terminal_error(app, &stream_id, "live_error", &msg, &service.provider);
                }
                return Err(msg);
            }
            if !saw_live_state && live_state_started.elapsed() >= LIVE_START_TIMEOUT {
                crate::log_bridge_note("WARNING", "live_start_timeout", Some("live"), None, None);
                bridge.active.store(false, Ordering::Release);
                bridge.clear_decision_audio();
                fail_closed_confirm(app, &mut session.client, &mut pending_confirm, Some(&mut turn_trace));
                let _ = session.client.stop_live(false);
                let _ = session.client.release_input();
                *slot = None;
                let msg = "实时语音启动超时，请重试。".to_string();
                if last_live_emitted_error.is_none() {
                    emit_live_terminal_error(app, &stream_id, "live_error", &msg, &service.provider);
                }
                return Err(msg);
            }
            if live_max.is_some_and(|limit| started.elapsed() >= limit) {
                hit_limit = true;
                bridge.clear_decision_audio();
                fail_closed_confirm(app, &mut session.client, &mut pending_confirm, Some(&mut turn_trace));
                let _ = session.client.stop_live(false);
                need_stop_drain = true;
                break;
            }

            // Never buffer a pre-settle spoken approval across loop ticks (matches macOS BuddyModel).
            let mut decision = spoken_answer.take().filter(|(id, approved)| {
                pending_confirm
                    .as_ref()
                    .is_some_and(|c| c.id == *id && (!*approved || c.is_allow_ready(Instant::now())))
            });
            // Process urgent host commands (`LiveAudio`, `LiveText`, `StopTask`, `ConfirmDecision`, `MemorySync`).
            loop {
                run.check()?;
                let next_cmd = match deferred_cmds.pop_front() {
                    Some(cmd) => Ok(cmd),
                    None => rx.try_recv(),
                };
                match next_cmd {
                    Ok(HostCmd::LiveAudio {
                        stream_id: sid,
                        active,
                        by_idle_silence,
                    }) if sid == stream_id => {
                        user_muted = !active;
                        if !active {
                            bridge.active.store(false, Ordering::Release);
                            if by_idle_silence {
                                bridge.clear_pending_audio();
                            }
                            bridge.clear_decision_audio();
                            spoken_answer = None;
                            decision = None;
                            voice_player.flush();
                            // Without an active microphone, no voice approval can arrive.
                            fail_closed_confirm(app, &mut session.client, &mut pending_confirm, Some(&mut turn_trace));
                        }
                        if let Err(err) =
                            audio.request(&mut session.client, active, by_idle_silence, live_provider, speak_voice)
                        {
                            fail_closed_confirm(app, &mut session.client, &mut pending_confirm, Some(&mut turn_trace));
                            let _ = session.client.release_input();
                            *slot = None;
                            let msg = format!("实时语音控制失败：{err}");
                            if last_live_emitted_error.is_none() {
                                emit_live_terminal_error(app, &stream_id, "live_error", &msg, &service.provider);
                            }
                            return Err(msg);
                        }
                    }
                    Ok(HostCmd::StopTask) => {
                        let handoff = live_turn_handoff_active(turn_starting_until, Instant::now());
                        turn_starting_until = None;
                        turn_started_at = None;
                        turn_trace = TaskTrace::default();
                        turn_answers.clear();
                        turn_error = None;
                        pending_turn_error = None;
                        last_live_emitted_error = None;
                        if task_active || pending_confirm.is_some() || busy_label || handoff {
                            bridge.clear_decision_audio();
                            spoken_answer = None;
                            decision = None;
                            fail_closed_confirm(app, &mut session.client, &mut pending_confirm, Some(&mut turn_trace));
                            voice_player.flush();
                            let _ = session.client.stop_live_task();
                            task_active = false;
                            busy_label = false;
                            let _ = app.emit_to(
                                "island",
                                "live",
                                json!({"stream": stream_id, "kind": "task", "state": "stopped"}),
                            );
                        }
                    }
                    Ok(HostCmd::LiveText { stream_id: sid, text }) if sid == stream_id => {
                        bridge.clear_decision_audio();
                        spoken_answer = None;
                        decision = None;
                        fail_closed_confirm(app, &mut session.client, &mut pending_confirm, Some(&mut turn_trace));
                        if user_muted && !task_active {
                            let cap_at = Instant::now();
                            match session.client.capture_once() {
                                Ok(true) => {
                                    on_frame(true);
                                    pacer.note_sent(cap_at, session.client.last_frame_captured_at());
                                }
                                Ok(false) => pacer.note_attempt(cap_at),
                                Err(_) => {}
                            }
                        }
                        if let Err(err) = session.client.send_text_with_live_provider(&text, Some(live_provider)) {
                            let _ = session.client.release_input();
                            *slot = None;
                            let msg = format!("实时文本发送失败：{err}");
                            if last_live_emitted_error.is_none() {
                                emit_live_terminal_error(app, &stream_id, "live_error", &msg, &service.provider);
                            }
                            return Err(msg);
                        }
                        let now_inst = Instant::now();
                        if !task_active {
                            turn_trace = TaskTrace::default();
                            turn_answers.clear();
                            turn_error = None;
                            pending_turn_error = None;
                            last_live_emitted_error = None;
                        }
                        turn_started_at = Some((SystemTime::now(), now_inst));
                        turn_starting_until = arm_live_turn_handoff(now_inst);
                        live_idle.store(false, Ordering::Release);
                        report(crate::funnel::Stage::Command);
                    }
                    Ok(HostCmd::DismissInk { latest }) => {
                        let _ = if latest {
                            session.client.dismiss_latest()
                        } else {
                            session.client.dismiss_ink()
                        };
                    }
                    Ok(HostCmd::ConfirmDecision { confirm_id, approved }) => {
                        if !approved && pending_confirm.as_ref().is_some_and(|c| c.id == confirm_id) {
                            bridge.clear_decision_audio();
                            decision = Some((confirm_id, false));
                        }
                    }
                    Ok(HostCmd::ConfirmText {
                        confirm_id,
                        text,
                        reply,
                    }) => {
                        let (resolved, status) =
                            resolve_confirm_text(&pending_confirm, &confirm_id, &text, Instant::now());
                        if let Some(dec) = resolved {
                            bridge.clear_decision_audio();
                            decision = Some(dec);
                        }
                        let _ = reply.send(status);
                    }
                    Ok(HostCmd::MemorySync {
                        provider,
                        text: m,
                        enabled,
                        clear,
                    }) => {
                        let resident_provider = session.provider.clone();
                        if memory_sync_matches(&provider, Some(&resident_provider)) {
                            if !send_provider_memory_sync(
                                &mut session.client,
                                &session.sender,
                                &provider,
                                &resident_provider,
                                &m,
                                enabled,
                                clear,
                            ) {
                                bridge.active.store(false, Ordering::Release);
                                bridge.clear_decision_audio();
                                fail_closed_confirm(
                                    app,
                                    &mut session.client,
                                    &mut pending_confirm,
                                    Some(&mut turn_trace),
                                );
                                let _ = session.client.release_input();
                                *slot = None;
                                return Err("本机执行连接中断：记忆状态同步失败。".into());
                            }
                        } else if should_mark_deferred_fastbrain_clear(&provider, Some(&resident_provider), clear)
                            && let Ok(p) = BrainRuntimePaths::discover_desktop()
                        {
                            mark_pending_memory_clear(&p.service_home);
                        }
                    }
                    Ok(HostCmd::UiAction { action, .. }) => {
                        let _ = session.client.send_ui_action(&action);
                    }
                    Ok(HostCmd::AnswerInsert { text: insert_text, .. }) => {
                        let _ = session.client.send_answer_insert(&insert_text);
                    }
                    Ok(HostCmd::Disconnect) => {
                        bridge.active.store(false, Ordering::Release);
                        fail_closed_confirm(app, &mut session.client, &mut pending_confirm, Some(&mut turn_trace));
                        let _ = session.client.stop_live(false);
                        let _ = session.client.release_input();
                        *slot = None;
                        return Err("已停止。".into());
                    }
                    Ok(HostCmd::Shutdown) | Err(mpsc::TryRecvError::Disconnected) => {
                        // Propagate shutdown via `shutdown_flag` so outer `run_session_worker` exits immediately.
                        shutdown_flag.store(true, Ordering::Release);
                        bridge.active.store(false, Ordering::Release);
                        fail_closed_confirm(app, &mut session.client, &mut pending_confirm, Some(&mut turn_trace));
                        let _ = session.client.stop_live(false);
                        let _ = session.client.release_input();
                        *slot = None;
                        return Err("已停止。".into());
                    }
                    Err(mpsc::TryRecvError::Empty) => break,
                    Ok(_) => {}
                }
            }

            if let Err(err) = session.client.poll_user() {
                fail_closed_confirm(app, &mut session.client, &mut pending_confirm, Some(&mut turn_trace));
                let _ = session.client.release_input();
                *slot = None;
                let msg = format!("键鼠安全监控异常：{err}");
                if last_live_emitted_error.is_none() {
                    emit_live_terminal_error(app, &stream_id, "live_error", &msg, &service.provider);
                }
                return Err(msg);
            }
            if session.client.take_escape_pressed() && pending_confirm.is_some() {
                bridge.clear_decision_audio();
                spoken_answer = None;
                decision = None;
                fail_closed_confirm(app, &mut session.client, &mut pending_confirm, Some(&mut turn_trace));
                voice_player.flush();
            }
            if session.client.stopped() {
                bridge.clear_decision_audio();
                fail_closed_confirm(app, &mut session.client, &mut pending_confirm, Some(&mut turn_trace));
                let _ = app.emit_to("island", "ui_surface_escape", json!({}));
                let _ = app.emit_to("pinned", "ui_surface_escape", json!({}));
                let _ = session.client.stop_live(false);
                let _ = session.client.release_input();
                if !drain_live_stop_ack(&mut session.client, LIVE_STOP_DRAIN_TIMEOUT) {
                    *slot = None;
                }
                return Ok(json!({"stopped": true, "reason": "escape", "text": ""}));
            }

            // Process Stop and physical takeover before acting on a queued click.
            let had_confirm = pending_confirm.is_some();
            let confirm_res = poll_confirmation(
                app,
                &mut session.client,
                &mut pending_confirm,
                decision,
                Some(&mut turn_trace),
            );
            sync_trace_command_results(&session.client, &mut recorded_results_total, &mut turn_trace);
            if let Err(err) = confirm_res {
                if !sender_can_deliver_control(&session.sender) || is_ws_transport_error(&err) {
                    disconnect_failure = Some(("确认回传失败", err));
                } else {
                    bridge.clear_decision_audio();
                    let _ = session.client.release_input();
                    *slot = None;
                    let msg = format!("确认回传失败：{err}");
                    if last_live_emitted_error.is_none() {
                        emit_live_terminal_error(app, &stream_id, "live_error", &msg, &service.provider);
                    }
                    return Err(msg);
                }
            }
            if had_confirm && pending_confirm.is_none() {
                bridge.clear_decision_audio();
                spoken_answer = None;
            }
        }

        if disconnect_failure.is_none() {
            let session = slot.as_mut().expect("live session connected");
            let now = Instant::now();
            let mut wait = if session.client.has_pending_inspect() {
                Duration::ZERO
            } else {
                LOCAL_SAMPLE_INTERVAL
                    .saturating_sub(now.saturating_duration_since(last_sample))
                    .min(Duration::from_millis(20))
            };
            if let Some(due) = pacer.next_due_in(now) {
                wait = wait.min(due);
            }
            if let Some(card) = &pending_confirm {
                wait = wait.min(card.deadline.saturating_duration_since(now));
            }
            let prev_results = session.client.results_total();
            let ev = if let Some(ready_ev) = queued_event.take() {
                Some(ready_ev)
            } else {
                match session.client.pump(wait) {
                    Ok(ev) => ev,
                    Err(err) => {
                        sync_trace_command_results(&session.client, &mut recorded_results_total, &mut turn_trace);
                        disconnect_failure = Some(("实时连接已断开", err));
                        None
                    }
                }
            };

            if disconnect_failure.is_none() {
                record_pump_commands_and_results(
                    &session.client,
                    ev.as_ref(),
                    &mut recorded_results_total,
                    &mut turn_trace,
                );
                for (diag_ev, diag_op, diag_code) in session.client.drain_dialogue_diagnostics() {
                    let level = if diag_ev == "dialogue_retry_reject" {
                        "WARNING"
                    } else {
                        "INFO"
                    };
                    crate::log_bridge_note(level, diag_ev, diag_op, None, diag_code);
                }
                if session.client.stopped() {
                    fail_closed_confirm(app, &mut session.client, &mut pending_confirm, Some(&mut turn_trace));
                    let _ = app.emit_to("island", "ui_surface_escape", json!({}));
                    let _ = app.emit_to("pinned", "ui_surface_escape", json!({}));
                    let _ = session.client.stop_live(false);
                    let _ = session.client.release_input();
                    if !drain_live_stop_ack(&mut session.client, LIVE_STOP_DRAIN_TIMEOUT) {
                        *slot = None;
                    }
                    return Ok(json!({"stopped": true, "reason": "escape", "text": ""}));
                }

                let mut broke_live = false;
                if let Some(ref event) = ev {
                    if event_clears_live_turn_handoff(event) {
                        turn_starting_until = None;
                    }
                    if confirmation::invalidates_card(event) {
                        bridge.clear_decision_audio();
                        spoken_answer = None;
                        fail_closed_confirm(app, &mut session.client, &mut pending_confirm, Some(&mut turn_trace));
                    }
                    match event {
                        BrainEvent::UiSurface(surface) => {
                            emit_ui_surface(app, surface);
                        }
                        BrainEvent::UiSurfaceClose(close) => {
                            let _ = app.emit_to("island", "ui_surface_close", close);
                            let _ = app.emit_to("pinned", "ui_surface_close", close);
                        }
                        BrainEvent::AppQuit(_) => {
                            bridge.active.store(false, Ordering::Release);
                            bridge.clear_decision_audio();
                            bridge.clear_pending_audio();
                            voice_enabled.store(false, Ordering::Release);
                            voice_player.flush();
                            app.state::<NativeAudioService>().interrupt();
                            pending_confirm = None;
                            need_stop_drain = false;
                            app_quit_requested = true;
                            break;
                        }
                        BrainEvent::LiveState(st) => {
                            saw_live_state = true;
                            let has_error = st.error.as_deref().is_some_and(|e| !e.is_empty());
                            let prev_task_active = task_active;
                            crate::log_bridge_note(
                                "INFO",
                                if st.on { "live_state_on" } else { "live_state_off" },
                                Some("live"),
                                None,
                                None,
                            );
                            if let Some(active) = st.task_active {
                                task_active = active;
                                if !active {
                                    active_task_id = None;
                                    busy_label = false;
                                }
                            }
                            let mic_update = audio.observe(st.on, st.task_active.filter(|_| !has_error));
                            let (ended, resuming_ended) = match mic_update {
                                MicUpdate::Ended { resuming, .. } => (true, resuming),
                                _ => (false, false),
                            };
                            match mic_update {
                                MicUpdate::Ignored => {}
                                MicUpdate::Paused => {
                                    task_active = true;
                                    bridge.active.store(false, Ordering::Release);
                                    bridge.clear_decision_audio();
                                    let _ = app.emit_to(
                                        "island",
                                        "live",
                                        json!({
                                            "stream": stream_id,
                                            "kind": "audio_paused",
                                            "paused": true,
                                            "taskActive": true,
                                        }),
                                    );
                                }
                                MicUpdate::Listening => {
                                    reconnect_attempts = 0;
                                    bridge.active.store(true, Ordering::Release);
                                    let _ = app.emit_to(
                                        "island",
                                        "live",
                                        json!({"stream": stream_id, "kind": "state", "on": true}),
                                    );
                                }
                                MicUpdate::Ended { muted, resuming } => {
                                    bridge.active.store(false, Ordering::Release);
                                    bridge.clear_decision_audio();
                                    let _ = app.emit_to(
                                        "island",
                                        "live",
                                        json!({"stream": stream_id, "kind": "state", "on": false}),
                                    );
                                    if let Some(err) = st.error.as_deref().filter(|e| !e.is_empty()) {
                                        if matches!(
                                            st.error_category.as_deref(),
                                            Some("auth" | "credits" | "config" | "safety" | "permission" | "voice")
                                        ) || st.error_code.as_deref().is_some_and(is_terminal_live_rejection_code)
                                            || (st.error_category.is_none() && is_non_retryable_live_error(err))
                                        {
                                            terminal_rejected = true;
                                        }
                                        if matches!(st.error_category.as_deref(), Some("auth" | "credits"))
                                            || matches!(
                                                st.error_code.as_deref(),
                                                Some("insufficient_credits" | "auth_expired")
                                            )
                                            || (st.error_category.is_none() && is_auth_or_billing_error(err))
                                        {
                                            mark_raixis_profile_stale(raixis_profile);
                                        }
                                        end_error = Some(format_brain_error_with_category(
                                            st.error_code.as_deref(),
                                            st.error_category.as_deref(),
                                            err,
                                            &service.provider,
                                        ));
                                    } else if resuming {
                                        // The kept job retired before the resume reached the server.
                                        // Do not reuse a socket that may already have a new live.start.
                                        end_error = Some("任务已结束，请重新开启麦克风。".into());
                                    } else {
                                        ended_muted = muted;
                                    }
                                    active_task_id = None;
                                    broke_live = true;
                                }
                            }
                            if let Some(dec) = take_live_state_terminal_error_coded(
                                prev_task_active,
                                st.task_active,
                                ended,
                                LiveStateErrorInfo {
                                    message: st.error.as_deref(),
                                    code: st.error_code.as_deref(),
                                    category: st.error_category.as_deref(),
                                    provider: &service.provider,
                                },
                                resuming_ended,
                                &mut pending_turn_error,
                                last_live_emitted_error.is_some(),
                            ) {
                                if should_suppress_followup_live_error(&dec.code, terminal_rejected) {
                                    last_live_emitted_error = Some(dec.clone());
                                }
                                let _ = app.emit_to("island", "live", live_error_event_payload(&stream_id, &dec, true));
                            }
                        }
                        BrainEvent::LiveTranscript(tr) if tr.confirm_id.is_some() => {
                            let now = Instant::now();
                            if let Some(card) = &pending_confirm
                                && now < card.deadline
                                && bridge.active.load(Ordering::Acquire)
                                && let Some(approved) = spoken_decision(tr, &card.wire_id, &card.summary, |seq, ok| {
                                    bridge.take_decision_audio(seq, ok)
                                })
                            {
                                // Discard pre-settle approvals immediately (never buffer across ticks).
                                if !approved || card.is_allow_ready(now) {
                                    // Drain Stop, disconnect and physical takeover before acting.
                                    spoken_answer = Some((card.id.clone(), approved));
                                }
                            }
                        }
                        BrainEvent::LiveTranscript(tr) => {
                            let role = match tr.role {
                                Speaker::User => "user",
                                Speaker::Agent => "agent",
                            };
                            let is_final = tr.is_final == Some(true);
                            if crate::funnel::final_voice(
                                bridge.active.load(Ordering::Acquire),
                                role,
                                is_final,
                                tr.after_reply,
                            ) {
                                report(crate::funnel::Stage::Command);
                            }
                            let is_question = role == "agent" && tr.kind.as_deref() == Some("question");
                            let raw_opts = if is_question {
                                clean_options(tr.options.as_deref())
                            } else {
                                Vec::new()
                            };
                            let (clean_text, options) = if role == "agent" {
                                strip_legacy_confirmation(&tr.text, is_question, raw_opts)
                            } else {
                                (tr.text.clone(), Vec::new())
                            };
                            if role == "agent" && is_final && !clean_text.trim().is_empty() {
                                last_answers.push(clean_text.clone());
                                turn_answers.push(clean_text.clone());
                                crate::log_bridge_note(
                                    "INFO",
                                    "live_agent_transcript",
                                    None,
                                    None,
                                    Some(clean_text.chars().count() as i64),
                                );
                            }
                            let mut payload = json!({
                                "stream": stream_id,
                                "kind": "transcript",
                                "role": role,
                                "final": is_final,
                                "text": clean_text.chars().take(16000).collect::<String>(),
                            });
                            if is_question {
                                payload["question"] = json!(true);
                                if !options.is_empty() {
                                    payload["options"] = json!(options);
                                }
                            }
                            if tr.after_reply == Some(true) {
                                payload["after_reply"] = json!(true);
                            }
                            if tr.acting == Some(true) {
                                payload["acting"] = json!(true);
                            }
                            let _ = app.emit_to("island", "live", payload);
                        }
                        BrainEvent::LiveActivity(act) => {
                            let now_inst = Instant::now();
                            if act.who.as_deref() == Some("user")
                                && act.active == Some(true)
                                && act.manual_input != Some(true)
                            {
                                if !task_active {
                                    turn_trace = TaskTrace::default();
                                    turn_answers.clear();
                                    turn_error = None;
                                    pending_turn_error = None;
                                    last_live_emitted_error = None;
                                }
                                turn_started_at = Some((SystemTime::now(), now_inst));
                            }
                            if crate::funnel::voice_end(act.who.as_deref(), act.active, act.manual_input) {
                                if turn_started_at.is_none() {
                                    turn_started_at = Some((SystemTime::now(), now_inst));
                                }
                                turn_starting_until = arm_live_turn_handoff(now_inst);
                                report(crate::funnel::Stage::Command);
                            }
                            if act.interrupted == Some(true) && act.cancel_actions != Some(false) {
                                let _ =
                                    app.emit_to("island", "live", json!({"stream": stream_id, "kind": "interrupted"}));
                            } else if act.who.as_deref() == Some("user") && act.manual_input != Some(true) {
                                let _ = app.emit_to(
                                    "island",
                                    "live",
                                    json!({
                                        "stream": stream_id,
                                        "kind": "user_turn",
                                        "active": act.active == Some(true),
                                    }),
                                );
                            }
                        }
                        BrainEvent::TaskUpdated(t) => {
                            sync_trace_command_results(&session.client, &mut recorded_results_total, &mut turn_trace);
                            if let Some(stage) = crate::funnel::Stage::user_task(&t.state, t.origin.as_deref()) {
                                report(stage);
                            }
                            let tid = json_task_id_key(&t.task_id);
                            if t.state == "active" {
                                active_task_id = tid.clone();
                                pending_turn_error = None;
                                last_live_emitted_error = None;
                            } else if t.state == "done" {
                                if active_task_id == tid {
                                    active_task_id = None;
                                }
                                let _ = take_matching_task_error(&mut pending_turn_error, tid.as_deref());
                                last_live_emitted_error = None;
                            } else if matches!(t.state.as_str(), "failed" | "stopped") {
                                if active_task_id == tid {
                                    active_task_id = None;
                                }
                                if let Some(dec) = take_matching_task_error(&mut pending_turn_error, tid.as_deref()) {
                                    if should_suppress_followup_live_error(&dec.code, terminal_rejected) {
                                        last_live_emitted_error = Some(dec.clone());
                                    }
                                    let _ =
                                        app.emit_to("island", "live", live_error_event_payload(&stream_id, &dec, true));
                                }
                            }
                            let fallback_res = if !turn_answers.is_empty() {
                                turn_answers.join("\n")
                            } else if matches!(t.state.as_str(), "failed" | "stopped" | "cancelled") {
                                turn_error.clone().unwrap_or_default()
                            } else {
                                String::new()
                            };
                            if let Some(done_task) = live_history.observe(
                                t,
                                SystemTime::now(),
                                Instant::now(),
                                turn_started_at,
                                &fallback_res,
                            ) {
                                let started_ms = done_task
                                    .started_at
                                    .duration_since(UNIX_EPOCH)
                                    .unwrap_or_default()
                                    .as_millis() as u64;
                                let scope_label = req["label"]
                                    .as_str()
                                    .or_else(|| req["scope"].as_str())
                                    .unwrap_or(&scope.description);
                                if let Err(message) = persist_task_history_entry(
                                    &paths.service_home,
                                    &done_task.raw_title,
                                    req["mode"].as_str().unwrap_or("drive"),
                                    &service.provider,
                                    scope_label,
                                    done_task.status,
                                    &done_task.result,
                                    started_ms,
                                    done_task.duration_ms,
                                    Some(&turn_trace),
                                ) {
                                    let _ = app.emit_to("main", "storage-warning", message);
                                }
                                if done_task.record_to_memory && is_memory_provider(&service.provider) {
                                    match record_memory(&paths.service_home, &service.provider, &done_task.raw_title) {
                                        Ok(Some(mem)) => {
                                            let _ = session.client.send_memory_set(
                                                &mem.format_context(),
                                                Some(mem.enabled),
                                                None,
                                            );
                                        }
                                        Err(message) => {
                                            let _ = app.emit_to("main", "storage-warning", message);
                                        }
                                        Ok(None) => {}
                                    }
                                }
                                let _ = app.emit_to("main", "memory-changed", ());
                                turn_started_at = None;
                                turn_trace = TaskTrace::default();
                                turn_answers.clear();
                                turn_error = None;
                                let _ = take_matching_task_error(&mut pending_turn_error, tid.as_deref());
                            }
                            task_active = t.state == "active";
                            if !task_active {
                                busy_label = false;
                            }
                            let _ = app.emit_to(
                                "island",
                                "live",
                                json!({
                                    "stream": stream_id,
                                    "kind": "task",
                                    "state": t.state,
                                    "taskId": t.task_id,
                                    "needs_input": t.needs_input == Some(true)
                                }),
                            );
                        }
                        BrainEvent::Label(l) => {
                            let next_busy = matches!(l.label.as_str(), "Thinking" | "Working" | "Waiting for you");
                            if matches!(l.label.as_str(), "Thinking" | "Working")
                                && !busy_label
                                && !task_active
                                && turn_started_at.is_none()
                            {
                                turn_started_at = Some((SystemTime::now(), Instant::now()));
                            } else if l.label == "Listening" && !task_active {
                                turn_started_at = None;
                                turn_trace = TaskTrace::default();
                                turn_answers.clear();
                                turn_error = None;
                                pending_turn_error = None;
                            }
                            busy_label = next_busy;
                            if matches!(
                                l.label.as_str(),
                                "Listening" | "Thinking" | "Working" | "Waiting for you"
                            ) {
                                let _ = app.emit_to(
                                    "island",
                                    "live",
                                    json!({"stream": stream_id, "kind": "status", "label": l.label}),
                                );
                            }
                        }
                        BrainEvent::Commands(cmds) => {
                            if let Some(first) = cmds.cmds.first() {
                                let verb = first.line.split_whitespace().next().unwrap_or("do");
                                let _ = app.emit(
                                    "progress",
                                    json!({"journalId": req["journalId"], "event": "step", "verb": verb}),
                                );
                            }
                        }
                        BrainEvent::Say(s) => {
                            if !s.text.trim().is_empty() {
                                let is_q = s.kind.as_deref() == Some("question");
                                let raw_opts = if is_q {
                                    clean_options(s.options.as_deref())
                                } else {
                                    Vec::new()
                                };
                                let (clean_text, options) = strip_legacy_confirmation(&s.text, is_q, raw_opts);
                                last_answers.push(clean_text.clone());
                                turn_answers.push(clean_text.clone());
                                crate::log_bridge_note(
                                    "INFO",
                                    "live_say_emit",
                                    None,
                                    None,
                                    Some(clean_text.chars().count() as i64),
                                );
                                let mut payload = json!({
                                    "stream": stream_id,
                                    "kind": "transcript",
                                    "role": "agent",
                                    "final": true,
                                    "text": clean_text.chars().take(16000).collect::<String>(),
                                });
                                if is_q {
                                    payload["question"] = json!(true);
                                    if !options.is_empty() {
                                        payload["options"] = json!(options);
                                    }
                                }
                                let _ = app.emit_to("island", "live", payload);
                            }
                        }
                        BrainEvent::ConfirmRequest(r) => {
                            // Ignore duplicate ConfirmRequest before flushing playback or resetting decision_audio.
                            if pending_confirm.as_ref().is_some_and(|c| c.wire_id == r.confirm_id) {
                                continue;
                            }
                            spoken_answer = None;
                            bridge.clear_decision_audio();
                            let can_hear = bridge.active.load(Ordering::Acquire) && matches!(audio, LiveMic::Listening);
                            voice_player.flush();
                            begin_island_confirm(
                                app,
                                &mut session.client,
                                &mut pending_confirm,
                                &req["journalId"],
                                &scope.description,
                                r,
                                confirmation::LIVE_LIMIT,
                                can_hear,
                                Some(&mut turn_trace),
                            );
                            // Arm exact post-visibility non-zero audio set only after the island is visible.
                            if let Some(card) = &pending_confirm {
                                bridge.arm_decision_audio(card.allow_from(), card.deadline);
                            }
                        }
                        BrainEvent::Error(e) => {
                            let err_tid = e.task_id.as_ref().and_then(wire_task_id_key);
                            if !error_matches_task(err_tid.as_deref(), active_task_id.as_deref()) {
                                crate::log_bridge_note(
                                    "INFO",
                                    "live_ignored_other_task_error",
                                    Some(&e.code),
                                    None,
                                    None,
                                );
                            } else if is_non_terminal_error_event(e) {
                                crate::log_bridge_note("INFO", "live_non_terminal_error", Some(&e.code), None, None);
                            } else {
                                if is_terminal_live_rejection_code(&e.code)
                                    || matches!(e.category.as_deref(), Some("auth" | "credits" | "config" | "safety"))
                                    || (e.category.is_none() && is_non_retryable_live_error(&e.message))
                                {
                                    terminal_rejected = true;
                                }
                                if matches!(e.category.as_deref(), Some("auth" | "credits"))
                                    || matches!(e.code.as_str(), "insufficient_credits" | "auth_expired")
                                    || (e.category.is_none() && is_auth_or_billing_error(&e.message))
                                {
                                    mark_raixis_profile_stale(raixis_profile);
                                }
                                let dec = classify_brain_error_event(e, &service.provider, task_active);
                                if !dec.terminal {
                                    // Task is still active; buffer until TaskUpdated confirms stopped/failed.
                                    turn_error = Some(dec.text.clone());
                                    pending_turn_error = Some(dec);
                                    crate::log_bridge_note(
                                        "INFO",
                                        "live_buffered_task_error",
                                        Some(&e.code),
                                        None,
                                        None,
                                    );
                                } else {
                                    if !task_active {
                                        busy_label = false;
                                    }
                                    turn_error = Some(dec.text.clone());
                                    pending_turn_error = None;
                                    if should_suppress_followup_live_error(&dec.code, terminal_rejected) {
                                        last_live_emitted_error = Some(dec.clone());
                                    }
                                    let _ =
                                        app.emit_to("island", "live", live_error_event_payload(&stream_id, &dec, true));
                                }
                            }
                        }
                        _ => {}
                    }
                }
                if broke_live {
                    break;
                }

                let now_idle = Instant::now();
                let busy_now = busy_label || live_turn_handoff_active(turn_starting_until, now_idle);
                let is_idle = compute_live_idle(saw_live_state, task_active, busy_now, pending_confirm.is_some());
                live_idle.store(is_idle, Ordering::Release);

                if should_capture_live_frame(user_muted, task_active, busy_now) {
                    match step_frame_pacer(
                        &mut session.client,
                        &mut pacer,
                        &mut last_sample,
                        &mut action_armed_at,
                        prev_results,
                        ev.as_ref(),
                    ) {
                        Ok(sent) => on_frame(sent),
                        Err(err) => {
                            if !sender_can_deliver_control(&session.sender) || is_ws_transport_error(&err) {
                                disconnect_failure = Some(("画面捕获中断", err));
                            } else {
                                bridge.active.store(false, Ordering::Release);
                                fail_closed_confirm(
                                    app,
                                    &mut session.client,
                                    &mut pending_confirm,
                                    Some(&mut turn_trace),
                                );
                                let _ = session.client.release_input();
                                *slot = None;
                                let msg = format!("画面捕获中断：{err}");
                                emit_live_terminal_error(app, &stream_id, "capture_start", &msg, &service.provider);
                                return Err(msg);
                            }
                        }
                    }
                } else if now_idle.saturating_duration_since(last_muted_state_sync)
                    >= freefall_client_core::runner::STATE_SYNC_INTERVAL
                {
                    last_muted_state_sync = now_idle;
                    let _ = session.client.sync_state();
                }
            }
        }

        if let Some((err_prefix, raw_err)) = disconnect_failure {
            let client_stopped = slot.as_ref().is_some_and(|s| s.client.stopped());
            let run_stopped = run.input.token.stopped() || run.check().is_err();
            let is_shutdown = shutdown_flag.load(Ordering::Acquire);
            bridge.active.store(false, Ordering::Release);
            bridge.clear_decision_audio();
            bridge.clear_pending_audio();
            spoken_answer = None;
            voice_enabled.store(false, Ordering::Release);
            voice_player.flush();
            if let Some(card) = pending_confirm.take() {
                turn_trace.push_approval(&card.summary, false);
                dismiss_card(app, &card, false, false);
            }
            if let Some(ref mut s) = *slot {
                let _ = s.client.release_input();
            }
            *slot = None;

            if should_reconnect_live_disconnect(
                reconnect_attempts,
                run_stopped,
                is_shutdown,
                client_stopped,
                terminal_rejected,
                &raw_err,
            )
            .is_none()
            {
                let msg = format!("{err_prefix}：{raw_err}");
                if last_live_emitted_error.is_none() {
                    emit_live_terminal_error(app, &stream_id, "live_error", &msg, &service.provider);
                }
                return Err(msg);
            }

            if task_active || busy_label {
                let _ = app.emit_to(
                    "island",
                    "live",
                    json!({"stream": stream_id, "kind": "task", "state": "stopped"}),
                );
            }
            task_active = false;
            active_task_id = None;
            busy_label = false;
            turn_starting_until = None;
            turn_started_at = None;
            turn_trace = TaskTrace::default();
            turn_answers.clear();
            turn_error = None;
            pending_turn_error = None;
            last_live_emitted_error = None;
            recorded_results_total = 0;
            let mut last_reconnect_err = raw_err;
            let reconnected = loop {
                let now_run_stopped = run.input.token.stopped() || run.check().is_err();
                let now_shutdown = shutdown_flag.load(Ordering::Acquire);
                let Some(delay) = should_reconnect_live_disconnect(
                    reconnect_attempts,
                    now_run_stopped,
                    now_shutdown,
                    false,
                    terminal_rejected,
                    &last_reconnect_err,
                ) else {
                    break false;
                };
                reconnect_attempts += 1;
                crate::log_bridge_note(
                    "WARNING",
                    "live_ws_reconnecting",
                    Some("live"),
                    None,
                    Some(reconnect_attempts as i64),
                );
                if !sleep_for_live_reconnect(delay, LIVE_RECONNECT_SLICE, || {
                    let shutting_down = shutdown_flag.load(Ordering::Acquire);
                    shutting_down || run.input.token.stopped() || run.check().is_err()
                }) {
                    run.check()?;
                    return Err("已停止。".into());
                }

                loop {
                    run.check()?;
                    match rx.try_recv() {
                        Ok(cmd) => {
                            let step = process_pre_reconnect_cmd(
                                cmd,
                                &stream_id,
                                &mut user_muted,
                                &mut deferred_cmds,
                                |by_idle_silence| {
                                    bridge.active.store(false, Ordering::Release);
                                    if by_idle_silence {
                                        bridge.clear_pending_audio();
                                    }
                                    bridge.clear_decision_audio();
                                    spoken_answer = None;
                                    voice_player.flush();
                                },
                                || {
                                    turn_starting_until = None;
                                    turn_started_at = None;
                                    turn_trace = TaskTrace::default();
                                    turn_answers.clear();
                                    turn_error = None;
                                    pending_turn_error = None;
                                    voice_player.flush();
                                },
                                || {
                                    if let Ok(p) = BrainRuntimePaths::discover_desktop() {
                                        mark_pending_memory_clear(&p.service_home);
                                    }
                                },
                            );
                            if let Err(abort) = step {
                                if abort == PreReconnectAbort::Shutdown {
                                    shutdown_flag.store(true, Ordering::Release);
                                }
                                bridge.active.store(false, Ordering::Release);
                                bridge.clear_pending_audio();
                                *slot = None;
                                return Err("已停止。".into());
                            }
                        }
                        Err(mpsc::TryRecvError::Disconnected) => {
                            shutdown_flag.store(true, Ordering::Release);
                            bridge.active.store(false, Ordering::Release);
                            bridge.clear_pending_audio();
                            *slot = None;
                            return Err("已停止。".into());
                        }
                        Err(mpsc::TryRecvError::Empty) => break,
                    }
                }

                let attempt_res: Result<Option<BrainEvent>, String> = (|| {
                    let seed_direct =
                        seed_direct_for(&service.provider, profile.as_ref().is_some_and(|p| p.qwen_realtime));
                    let (re_session, new_scope) = ensure_connected_session(
                        run,
                        slot,
                        official,
                        overlay,
                        app,
                        req,
                        &service,
                        shutdown_flag,
                        voice_player,
                        voice_enabled,
                        seed_direct,
                    )?;
                    scope = new_scope;
                    if re_session.created.voice_local == Some(true) {
                        return Err("本机服务已启用本地转写，无法开启连续语音。".into());
                    }
                    re_session.client.set_voice_output(Box::new(SharedVoiceOutput::new(
                        Arc::clone(voice_player),
                        Arc::clone(voice_enabled),
                    )));
                    bridge.active.store(false, Ordering::Release);
                    bridge.rebind_sender(re_session.sender.clone());
                    bridge.clear_pending_audio();
                    while audio_err_rx.try_recv().is_ok() {}

                    re_session.cruise_aligned.store(
                        should_align_cruise(re_session.key.mode, Some(live_provider)),
                        Ordering::Release,
                    );
                    let now_re = Instant::now();
                    pacer = FramePacer::default();
                    last_sample = now_re;
                    action_armed_at = None;
                    if user_muted {
                        // Preserve muted state without leaking screen or microphone frames.
                        audio = LiveMic::Paused;
                        saw_live_state = true;
                        re_session.client.pump(Duration::from_millis(20))
                    } else {
                        let sent = re_session.client.capture_once()?;
                        on_frame(sent);
                        if sent {
                            pacer.note_sent(now_re, re_session.client.last_frame_captured_at());
                        } else {
                            pacer.note_attempt(now_re);
                        }
                        audio = LiveMic::Listening;
                        saw_live_state = false;
                        live_state_started = Instant::now();
                        re_session.client.start_live(Some(live_provider), speak_voice)?;
                        re_session.client.pump(Duration::from_millis(50))
                    }
                })();

                match attempt_res {
                    Ok(first_ev) => {
                        if matches!(first_ev, Some(BrainEvent::AppQuit(_))) {
                            pending_confirm = None;
                            voice_enabled.store(false, Ordering::Release);
                            voice_player.flush();
                            app.state::<NativeAudioService>().interrupt();
                            app_quit_requested = true;
                            break true;
                        }
                        if should_reset_live_reconnect_attempts(user_muted, first_ev.as_ref()) {
                            reconnect_attempts = 0;
                            if user_muted {
                                let _ = app.emit_to(
                                    "island",
                                    "live",
                                    json!({
                                        "stream": stream_id,
                                        "kind": "audio_paused",
                                        "paused": true,
                                        "taskActive": false,
                                    }),
                                );
                            }
                        }
                        queued_event = first_ev;
                        last_live_emitted_error = None;
                        recorded_results_total = slot.as_ref().map_or(0, |s| s.client.results_total());
                        crate::log_bridge_note("INFO", "live_ws_reconnected", Some("live"), None, None);
                        break true;
                    }
                    Err(err) => {
                        *slot = None;
                        last_reconnect_err = err;
                    }
                }
            };

            if app_quit_requested {
                break;
            }
            if !reconnected {
                let msg = format!("{err_prefix}：{last_reconnect_err}");
                if last_live_emitted_error.is_none() {
                    emit_live_terminal_error(app, &stream_id, "live_error", &msg, &service.provider);
                }
                return Err(msg);
            }
        }
    }

    bridge.active.store(false, Ordering::Release);
    if app_quit_requested {
        *slot = None;
        return Ok(json!({
            "text": "",
            "app_quit": true,
        }));
    }
    if let Some(ref mut s) = *slot {
        sync_trace_command_results(&s.client, &mut recorded_results_total, &mut turn_trace);
        fail_closed_confirm(app, &mut s.client, &mut pending_confirm, Some(&mut turn_trace));
        let _ = s.client.release_input();
        if need_stop_drain && !drain_live_stop_ack(&mut s.client, LIVE_STOP_DRAIN_TIMEOUT) {
            *slot = None;
        }
    } else if let Some(card) = pending_confirm.take() {
        turn_trace.push_approval(&card.summary, false);
        dismiss_card(app, &card, false, false);
    }

    if let Some(err) = end_error {
        return Err(err);
    }
    if hit_limit {
        return Ok(json!({
            "text": "本次通话已达到设定时限，已停止共享。请核对最后一步。",
            "limit": true,
        }));
    }
    if ended_muted {
        return Ok(json!({
            "text": last_answers.join("\n"),
            "muted": true,
        }));
    }
    Ok(json!({
        "text": last_answers.join("\n"),
    }))
}

fn step_frame_pacer(
    client: &mut Client<PrioritizedWsTransport>,
    pacer: &mut FramePacer,
    last_sample: &mut Instant,
    action_armed_at: &mut Option<Instant>,
    prev_results: usize,
    ev: Option<&BrainEvent>,
) -> Result<bool, String> {
    let now = Instant::now();
    // Keep live cursor / frontmost client.state fresh for the brain's 6 s pointer trail.
    let _ = client.sync_state();
    let mut flush_now = false;
    if matches!(ev, Some(BrainEvent::Commands(c)) if !c.cmds.is_empty()) {
        pacer.end_verification();
    }
    if let Some(posted) = client.take_action_posted_at() {
        *action_armed_at = Some(posted);
        if pacer.note_boundary_with_verification(Some(posted), true, true) {
            flush_now = true;
        }
    } else if prev_results != client.results_total() {
        *action_armed_at = Some(now);
        if pacer.note_boundary(Some(now), true) {
            flush_now = true;
        }
    }
    if matches!(ev, Some(BrainEvent::Label(l)) if matches!(l.label.as_str(), "Listening" | "Thinking"))
        && pacer.note_boundary(None, false)
    {
        flush_now = true;
    }
    if matches!(
        ev,
        Some(BrainEvent::Label(l)) if matches!(l.label.as_str(), "Idle" | "Paused" | "Listening")
    ) || matches!(
        ev,
        Some(BrainEvent::TaskUpdated(t))
            if matches!(t.state.as_str(), "done" | "stopped" | "failed" | "cancelled")
    ) {
        pacer.end_verification();
    }

    if let Some(max_edge) = client.take_pending_inspect() {
        pacer.note_attempt(now);
        if client.capture_inspect(max_edge)? {
            if !client.last_inspect_was_roi() {
                let done = Instant::now();
                pacer.note_sent(done, client.last_frame_captured_at());
                if !pacer.has_action_boundary() {
                    *action_armed_at = None;
                }
                *last_sample = done;
            }
            return Ok(true);
        }
    }

    if flush_now {
        pacer.note_attempt(now);
        if !client.capture_once()? {
            return Ok(false);
        }
        let done = Instant::now();
        pacer.note_sent(done, client.last_frame_captured_at());
        if !pacer.has_action_boundary() {
            *action_armed_at = None;
        }
        *last_sample = done;
        return Ok(true);
    }

    if now.saturating_duration_since(*last_sample) >= LOCAL_SAMPLE_INTERVAL
        || pacer.next_due_in(now).is_some_and(|d| d.is_zero())
    {
        *last_sample = now;
        let mut confirmed_idle = None;
        let mut sample_changed = false;
        let send = match client.sample_for_pacing()? {
            SampleResult::Unsupported => pacer.next_due_in(now).is_some_and(|d| d.is_zero()),
            SampleResult::Sampled {
                changed, captured_at, ..
            } => {
                sample_changed = changed;
                pacer.on_sample(changed, now, captured_at, false) == PaceDecision::SendNow
            }
            SampleResult::Idle { captured_at } => {
                confirmed_idle = action_armed_at
                    .filter(|&posted| now.saturating_duration_since(posted) >= ACTION_IDLE_CONFIRM)
                    .map(|_| now);
                pacer.on_idle(now, confirmed_idle.or(captured_at)) == PaceDecision::SendNow
            }
        };
        if send {
            pacer.note_attempt(now);
            let prev_cap = client.last_frame_captured_at();
            let sent = if confirmed_idle.is_some() {
                client.capture_idle_confirm()?
            } else {
                client.capture_once()?
            };
            if sent {
                let done = Instant::now();
                let sent_cap = client.last_frame_captured_at();
                pacer.note_sent_changed(done, sent_cap, sample_changed.then_some(done));
                if !pacer.has_action_boundary() || (confirmed_idle.is_some() && sent_cap == prev_cap) {
                    *action_armed_at = None;
                }
            }
            return Ok(sent);
        }
    }
    Ok(false)
}

// ---------------------------------------------------------------------------
// Service / Scope / Disclosure / DPAPI / Memory / Confirm helpers
// ---------------------------------------------------------------------------

fn resolve_service(req: &Value, official: bool) -> Result<ResolvedService, String> {
    resolve_service_coded(req, official).map_err(|(_, msg)| msg)
}

fn resolve_service_coded(req: &Value, official: bool) -> Result<ResolvedService, (&'static str, String)> {
    let provider = req["provider"]
        .as_str()
        .unwrap_or(if official { "raixis" } else { "" })
        .trim();
    if provider == "raixis" {
        if !official {
            return Err((
                "missing_key",
                "开源自编译版仅支持自有密钥或本地模型，不提供锐识账号接入。".into(),
            ));
        }
        return Ok(ResolvedService {
            provider: "raixis".into(),
            spec: RAIXIS_SEED.into(),
            base_url: None,
            keys: BTreeMap::new(),
        });
    }
    if official {
        return Err(("auth_expired", "官方版仅支持锐识账号接入，请先登录锐识账号。".into()));
    }
    let paths = BrainRuntimePaths::discover_desktop().map_err(|e| ("disconnected", e))?;
    resolve_oss_service(provider, req, &paths.service_home).map_err(|e| ("missing_key", e))
}

fn resolve_oss_service(provider: &str, req: &Value, service_home: &Path) -> Result<ResolvedService, String> {
    let raw_base_url = req["baseUrl"].as_str().map(str::trim).filter(|s| !s.is_empty());
    if let Some(raw_url) = raw_base_url {
        // Verify DPAPI-HMAC seal against the exact trimmed Settings value BEFORE
        // `validate_base_url` strips trailing slashes so legitimate `.../v1/` URLs pass.
        crate::endpoint_integrity::verify_runtime_base_url(service_home, provider, raw_url)?;
    }
    let base_url = raw_base_url.map(validate_base_url).transpose()?;

    if provider == "ollama" {
        let raw_model = req["model"]
            .as_str()
            .filter(|s| !s.trim().is_empty())
            .or_else(|| req["ollamaModel"].as_str())
            .unwrap_or("");
        let model = validate_model_id("ollama", raw_model)?;
        return Ok(ResolvedService {
            provider: "ollama".into(),
            spec: format!("ollama:{model}"),
            base_url,
            keys: BTreeMap::new(),
        });
    }

    if provider == "chatgpt" {
        return Err("Windows 版本暂不支持 ChatGPT 订阅（Codex CLI），请改选其他模型服务。".into());
    }

    if provider == "fake" {
        return Ok(ResolvedService {
            provider: "fake".into(),
            spec: "fake".into(),
            base_url: None,
            keys: BTreeMap::new(),
        });
    }

    let (label, default_model, key_env, key_optional) = match provider {
        "ark" => ("火山方舟北京区", "coze-2-2-turbo-261215", "ARK_API_KEY", false),
        "deepseek" => ("DeepSeek", "deepseek-flash", "DEEPSEEK_API_KEY", false),
        "bailian" => ("千问", "qwen3-vl-plus", "DASHSCOPE_API_KEY", false),
        "openai" => ("OpenAI", "gpt-6-luna", "OPENAI_API_KEY", false),
        "anthropic" => ("Anthropic", "claude-haiku-5-5", "ANTHROPIC_API_KEY", false),
        "gemini" => ("Gemini", "gemini-3.1-flash-lite", "GEMINI_API_KEY", false),
        "openrouter" => ("OpenRouter", "anthropic/claude-haiku-5.5", "OPENROUTER_API_KEY", false),
        "openai-compatible" => ("自定义（OpenAI 兼容）", "", "OPENAI_COMPATIBLE_API_KEY", true),
        _ => return Err("请重新选择模型服务。".into()),
    };

    if provider == "openai-compatible" && base_url.is_none() {
        return Err("请填写自定义（OpenAI 兼容）服务的接口地址（Base URL）。".into());
    }
    let raw_model = req["model"].as_str().unwrap_or("").trim();
    let model = if raw_model.is_empty() {
        if default_model.is_empty() {
            return Err(format!("请填写{label}的模型 ID，例如 gpt-4o-mini。"));
        }
        default_model.to_string()
    } else {
        validate_model_id(provider, raw_model)?
    };

    let key = read_dpapi_api_key(service_home, provider)?;
    if key.is_none() && !key_optional {
        return Err(format!("请先在「模型与语音」保存 {label} API Key。"));
    }
    let mut keys = BTreeMap::new();
    if let Some(k) = key {
        keys.insert(key_env.to_string(), k);
    }

    Ok(ResolvedService {
        provider: provider.to_string(),
        spec: format!("{provider}:{model}"),
        base_url,
        keys,
    })
}

fn validate_model_id(provider: &str, raw: &str) -> Result<String, String> {
    let model = raw.trim();
    if model.is_empty() || model.len() > 128 {
        return Err(if provider == "ollama" {
            "请填写本机 Ollama 的视觉模型名称，例如 qwen3-vl:4b-instruct。".into()
        } else {
            "模型 ID 格式无效。".into()
        });
    }
    let valid = if provider == "ollama" {
        !model.to_ascii_lowercase().ends_with("-cloud")
            && !model.to_ascii_lowercase().ends_with(":cloud")
            && model
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-' | b'/' | b':'))
    } else {
        model
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b':' | b'@' | b'/' | b'+' | b'-'))
    };
    if !valid {
        return Err("模型 ID 仅支持字母、数字及 . _ : @ / + -，且不能包含空格或换行。".into());
    }
    Ok(model.to_string())
}

fn recording_model(req: &Value, official: bool) -> Result<String, String> {
    match req["speech"].as_str() {
        Some("raixis") if !official => Err("开源自编译版不提供锐识云端语音，请使用本机转写或本机 Whisper。".into()),
        Some("raixis") if req["provider"] == "raixis" => Ok("raixis".into()),
        Some("whisper-local") if !official => Ok("whisper-local".into()),
        Some("local") if !official => resolve_windows_asr_model(req),
        _ => Err("请重新选择可用的转写方式。".into()),
    }
}

// A transcription does not authorize input execution. Read the reply without
// pumping desktop commands or starting screen capture. The UI rechecks scope.
fn transcribe_recording(
    run: &Run,
    session: &mut PersistentSession,
    model: String,
    pcm: &[u8],
) -> Result<Value, String> {
    use freefall_client_core::transport::{Incoming, Transport};
    if session.created.stt.as_deref() != Some("off") || (model == "raixis" && session.created.voice_local == Some(true))
    {
        return Err("当前会话的转写设置已变化，请重新录音。".into());
    }
    if !(9600..=1_440_000).contains(&pcm.len()) || pcm.len() & 1 != 0 {
        return Err("录音长度无效，请重试。".into());
    }
    run.check()?;
    let seq = session.sender.send_recording(session.client.now(), pcm)?;
    run.check()?;
    session.client.request_transcript(model)?;
    let deadline = Instant::now() + Duration::from_secs(45);
    while Instant::now() < deadline {
        run.check()?;
        match session.client.transport_mut().recv(Duration::from_millis(50))? {
            Some(Incoming::Closed) => return Err("本机转写连接已关闭。".into()),
            Some(Incoming::Text(line)) => match BrainEvent::parse(&line)? {
                BrainEvent::LiveTranscript(t)
                    if t.role == Speaker::User
                        && t.is_final == Some(true)
                        && t.acting == Some(false)
                        && t.recording_seq == Some(seq)
                        && t.audio_seq.is_none()
                        && t.confirm_id.is_none() =>
                {
                    return Ok(json!({"text": t.text}));
                }
                BrainEvent::Error(e) => {
                    let msg = format_brain_error_with_category(
                        Some(e.code.as_str()),
                        e.category.as_deref(),
                        &e.message,
                        &session.provider,
                    );
                    return Err(msg);
                }
                _ => {}
            },
            _ => {}
        }
    }
    Err("转写超时，请重新录音。".into())
}

fn resolve_windows_asr_model(req: &Value) -> Result<String, String> {
    let raw = req["asrModel"].as_str().map(str::trim).unwrap_or("");
    let spec = if raw.is_empty() { "sensevoice:small" } else { raw };
    if matches!(spec, "sensevoice:small" | "qwen3-asr:0.6b" | "qwen3-asr:1.7b") {
        Ok(spec.to_string())
    } else {
        Err("请选择支持的本机语音模型。".into())
    }
}

// Outside an active turn, pump() could execute a stale computer.commands
// packet, play audio, or send a confirmation. Only consume wire frames.
fn drain_live_backlog<T: freefall_client_core::transport::Transport>(client: &mut Client<T>) -> bool {
    use freefall_client_core::transport::Incoming;
    let deadline = Instant::now() + LIVE_STOP_DRAIN_TIMEOUT;
    while Instant::now() < deadline {
        match client.transport_mut().recv(Duration::ZERO) {
            Ok(None) => return true,
            Ok(Some(Incoming::Closed)) | Err(_) => return false,
            Ok(Some(_)) => {}
        }
    }
    false
}

/// Briefly drain incoming WS events after sending `live.stop(false)` so the
/// matching `live.state(on=False)` acknowledgement is consumed before the
/// persistent session is reused for the next live run. Returns `true` if the
/// stop ack arrived cleanly, or `false` if the caller should drop and reconnect
/// the session to avoid stale state leaking into a subsequent run.
fn drain_live_stop_ack<T: freefall_client_core::transport::Transport>(
    client: &mut Client<T>,
    timeout: Duration,
) -> bool {
    let deadline = Instant::now() + timeout;
    loop {
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return false;
        }
        use freefall_client_core::transport::Incoming;
        match client.transport_mut().recv(left.min(Duration::from_millis(50))) {
            Ok(Some(Incoming::Closed)) | Err(_) => return false,
            Ok(Some(Incoming::Text(text))) => match BrainEvent::parse(&text) {
                Ok(BrainEvent::LiveState(st)) if !st.on => return true,
                Err(_) => return false,
                _ => {}
            },
            Ok(_) => {}
        }
    }
}

fn validate_base_url(raw: &str) -> Result<String, String> {
    let url = raw.trim();
    if url.len() > 2048 || url.bytes().any(|b| b <= 32 || b == 127) {
        return Err("接口地址包含无效字符或长度超限。".into());
    }
    let lower = url.to_ascii_lowercase();
    if !(lower.starts_with("https://") || lower.starts_with("http://")) {
        return Err("接口地址无效：请使用 https://（本机地址可用 http://）。".into());
    }
    let rest = url.split_once("://").map(|(_, r)| r).unwrap_or("");
    let authority = rest.split(['/', '?', '#']).next().unwrap_or("");
    if authority.is_empty() || authority.contains('@') {
        return Err("接口地址无效：不能包含用户名或密码。".into());
    }
    if lower.starts_with("http://") {
        let host = if authority.starts_with('[') {
            authority.split(']').next().unwrap_or("").trim_start_matches('[')
        } else {
            authority.split(':').next().unwrap_or("")
        };
        let is_loopback =
            host.eq_ignore_ascii_case("localhost") || host.parse::<std::net::IpAddr>().is_ok_and(|ip| ip.is_loopback());
        if !is_loopback {
            return Err("接口地址无效：非本机地址必须使用 https://。".into());
        }
    }
    Ok(url.trim_end_matches('/').to_string())
}

impl ResolvedScope {
    fn capture_scope(&self, selected_display: Option<u32>) -> Result<CaptureScope, String> {
        // A Windows HMONITOR is not the one-based display index used by capture.
        let display = selected_display.ok_or("请重新选择共享范围。")?;
        Ok(CaptureScope::FullScreen { display })
    }
}

fn resolve_scope(req: &Value) -> Result<ResolvedScope, String> {
    let kind = req["scope"].as_str().unwrap_or("screen");
    let target = req["target"].as_str().unwrap_or("pointer");
    if kind != "screen" {
        return Err("仅支持共享一个屏幕，请重新选择共享范围。".into());
    }
    let screens = desktop_enum::screens()?;
    let chosen = if target == "pointer" {
        screens.iter().find(|s| s.pointer).or_else(|| screens.first())
    } else {
        screens.iter().find(|s| s.key == target)
    }
    .ok_or_else(|| "请重新选择共享范围。".to_string())?;
    Ok(ResolvedScope {
        description: format!("共享一个屏幕（{}）", chosen.label),
        scope_tag: format!("screen:{}", chosen.key),
    })
}

fn verify_disclosure(created: &SessionCreated, service: &ResolvedService) -> Result<(), String> {
    let provider_on_wire = created.provider.as_deref().map(str::trim).unwrap_or("");
    if provider_on_wire != service.spec {
        return Err("本机服务模型配置不符，已取消共享。".into());
    }
    let env_lookup = |name: &str| -> Option<String> {
        let expected_env = format!(
            "FREEFALL_{}_BASE_URL",
            service.provider.to_ascii_uppercase().replace('-', "_")
        );
        if name == expected_env {
            service.base_url.clone()
        } else {
            None
        }
    };
    let line = disclosure::line(created, &env_lookup);
    if !line.starts_with("hosted services") {
        return Err("本机服务接收方声明无效，已取消共享。".into());
    }
    Ok(())
}

// ---------------------------------------------------------------------------
// DPAPI decryption / encryption (compatible with raixis_auth._windows_session_bytes)
// ---------------------------------------------------------------------------

pub(crate) fn dpapi_unprotect(encrypted: &[u8]) -> Result<Vec<u8>, String> {
    if encrypted.is_empty() {
        return Err("DPAPI 密文为空".into());
    }
    let in_blob = CRYPT_INTEGER_BLOB {
        cbData: u32::try_from(encrypted.len()).map_err(|_| "DPAPI 数据过大".to_string())?,
        pbData: encrypted.as_ptr() as *mut u8,
    };
    let mut out_blob = CRYPT_INTEGER_BLOB::default();
    // SAFETY: valid input buffer and out-blob; Windows allocates `out_blob.pbData` freed via `LocalFree`.
    unsafe {
        CryptUnprotectData(
            &in_blob,
            None,
            None,
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN,
            &mut out_blob,
        )
        .map_err(|_| "无法解密本机 DPAPI 数据".to_string())?;
        let result = if out_blob.cbData > 0 && !out_blob.pbData.is_null() {
            let len = out_blob.cbData as usize;
            let copied = std::slice::from_raw_parts(out_blob.pbData, len).to_vec();
            for idx in 0..len {
                std::ptr::write_volatile(out_blob.pbData.add(idx), 0);
            }
            std::sync::atomic::compiler_fence(Ordering::SeqCst);
            copied
        } else {
            Vec::new()
        };
        if !out_blob.pbData.is_null() {
            let _ = LocalFree(Some(HLOCAL(out_blob.pbData.cast())));
        }
        Ok(result)
    }
}

pub(crate) fn dpapi_protect(plain: &[u8]) -> Result<Vec<u8>, String> {
    // DPAPI requires a valid input pointer even when cbData is zero.
    let mut empty = 0u8;
    let in_blob = CRYPT_INTEGER_BLOB {
        cbData: u32::try_from(plain.len()).map_err(|_| "DPAPI 数据过大".to_string())?,
        pbData: if plain.is_empty() {
            &raw mut empty
        } else {
            plain.as_ptr() as *mut u8
        },
    };
    let mut out_blob = CRYPT_INTEGER_BLOB::default();
    // SAFETY: valid input buffer and out-blob; Windows allocates `out_blob.pbData` freed via `LocalFree`.
    unsafe {
        CryptProtectData(
            &in_blob,
            None,
            None,
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN,
            &mut out_blob,
        )
        .map_err(|_| "无法加密本机 DPAPI 数据".to_string())?;
        let result = if out_blob.cbData > 0 && !out_blob.pbData.is_null() {
            let len = out_blob.cbData as usize;
            std::slice::from_raw_parts(out_blob.pbData, len).to_vec()
        } else {
            Vec::new()
        };
        if !out_blob.pbData.is_null() {
            let _ = LocalFree(Some(HLOCAL(out_blob.pbData.cast())));
        }
        if result.is_empty() {
            return Err("DPAPI 加密输出为空".into());
        }
        Ok(result)
    }
}

fn read_dpapi_api_key(service_home: &Path, provider: &str) -> Result<Option<String>, String> {
    let dir = service_home.join(".stardive");
    let path = dir.join(format!("{provider}_key.bin"));
    if is_symlink_or_reparse(service_home) || is_symlink_or_reparse(&dir) || is_symlink_or_reparse(&path) {
        return Err("密钥目录异常。".into());
    }
    let Ok(meta) = fs::symlink_metadata(&path) else {
        return Ok(None);
    };
    if !meta.is_file() || meta.len() == 0 || meta.len() > 8192 {
        return Ok(None);
    }
    let bytes = fs::read(&path).map_err(|_| "无法读取密钥文件".to_string())?;
    let Ok(mut raw) = dpapi_unprotect(&bytes) else {
        return Ok(None);
    };
    let prefix = format!("stardive-{provider}-v1\0");
    let parsed = raw
        .strip_prefix(prefix.as_bytes())
        .and_then(|rest| std::str::from_utf8(rest).ok())
        .filter(|key| !key.is_empty() && key.len() <= 4096 && key.bytes().all(|b| (0x21..=0x7E).contains(&b)))
        .map(str::to_string);
    zeroize_bytes(&mut raw);
    Ok(parsed)
}

// ---------------------------------------------------------------------------
// Local DPAPI Memory store (exact format parity with windows_memory.py)
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct LocalMemory {
    pub enabled: bool,
    pub tasks: Vec<String>,
    pub preferences: Vec<String>,
}

impl Default for LocalMemory {
    fn default() -> Self {
        Self {
            enabled: true,
            tasks: Vec::new(),
            preferences: Vec::new(),
        }
    }
}

impl LocalMemory {
    /// Format memory context identically to `windows_memory.py::Memory.context()`.
    pub fn format_context(&self) -> String {
        if !self.enabled {
            return String::new();
        }
        let mut lines = Vec::new();
        if !self.preferences.is_empty() {
            lines.push(format!("Stated preferences: {}", self.preferences.join(" | ")));
        }
        if !self.tasks.is_empty() {
            lines.push(format!("Recent tasks (newest first): {}", self.tasks.join(" | ")));
        }
        lines.join("\n").chars().take(1500).collect()
    }

    /// Format memory context directly from a `bridge.py` `op == "memory"` JSON snapshot.
    pub fn format_from_snapshot(val: &Value) -> (String, bool) {
        let enabled = val["enabled"].as_bool().unwrap_or(false);
        let to_vec = |arr: &Value| -> Vec<String> {
            arr.as_array()
                .map(|a| a.iter().filter_map(|v| v.as_str().map(str::to_string)).collect())
                .unwrap_or_default()
        };
        let mem = LocalMemory {
            enabled,
            tasks: to_vec(&val["tasks"]),
            preferences: to_vec(&val["preferences"]),
        };
        (mem.format_context(), enabled)
    }

    pub fn record_task(&mut self, title: &str) -> bool {
        if !self.enabled {
            return false;
        }
        let cleaned = clean_memory_text(title, 200);
        if cleaned.is_empty() {
            return false;
        }
        push_recent(&mut self.tasks, cleaned);
        true
    }
}

fn push_recent(items: &mut Vec<String>, text: String) {
    let key = text.to_lowercase();
    items.retain(|existing| existing.to_lowercase() != key);
    items.insert(0, text);
    items.truncate(MEMORY_ENTRY_LIMIT);
}

fn clean_memory_text(text: &str, limit: usize) -> String {
    let lower = text.to_lowercase();
    for bad in [
        "password",
        "passwd",
        "passcode",
        "api key",
        "api_key",
        "api-key",
        "secret",
        "token",
        "private key",
        "private_key",
        "credential",
        "密码",
        "口令",
        "验证码",
        "密钥",
        "令牌",
        "私钥",
        "助记词",
        "银行卡号",
        "身份证号",
        "sk-",
        "ghp_",
        "gho_",
        "github_pat_",
        "akia",
        "eyj",
    ] {
        if lower.contains(bad) {
            return String::new();
        }
    }
    let words: Vec<&str> = text
        .split_whitespace()
        .filter(|w| {
            let core = w.trim_matches(|c: char| ".,:;()[]{}'\"<>，。；：！“”".contains(c));
            !(core.len() >= 20
                && core.chars().all(|c| c.is_ascii_alphanumeric() || "_./+=-".contains(c))
                && core.chars().any(|c| c.is_ascii_alphabetic())
                && core.chars().any(|c| c.is_ascii_digit()))
        })
        .collect();
    words.join(" ").chars().take(limit).collect()
}

pub(crate) fn is_memory_provider(provider: &str) -> bool {
    matches!(
        provider,
        "raixis"
            | "ark"
            | "ollama"
            | "openai-compatible"
            | "deepseek"
            | "bailian"
            | "openai"
            | "anthropic"
            | "gemini"
            | "openrouter"
            | "chatgpt"
    )
}

fn memory_path(home: &Path) -> PathBuf {
    home.join(".stardive").join(GLOBAL_MEMORY_FILE)
}

fn legacy_memory_path(home: &Path, provider: &str) -> PathBuf {
    home.join(".stardive").join(format!("memory-{provider}.bin"))
}

fn decode_memory(bytes: &[u8], tag: &str) -> Result<Value, String> {
    let mut raw = dpapi_unprotect(bytes)?;
    let parsed = raw
        .strip_prefix(tag.as_bytes())
        .ok_or_else(|| "记忆校验标记不符".to_string())
        .and_then(|body| serde_json::from_slice::<Value>(body).map_err(|_| "记忆格式异常".to_string()));
    zeroize_bytes(&mut raw);
    parsed
}

fn encode_memory(data: &Value, tag: &str) -> Result<Vec<u8>, String> {
    let mut payload = tag.as_bytes().to_vec();
    let result = serde_json::to_writer(&mut payload, data)
        .map_err(|_| "无法序列化记忆".to_string())
        .and_then(|_| dpapi_protect(&payload));
    zeroize_bytes(&mut payload);
    result
}

fn memory_entries(value: &Value) -> Result<Vec<String>, String> {
    value
        .as_array()
        .filter(|a| a.len() <= MEMORY_ENTRY_LIMIT)
        .ok_or("记忆列表异常")?
        .iter()
        .map(|v| {
            v.as_str()
                .filter(|t| !t.is_empty() && t.chars().count() <= 200)
                .map(str::to_owned)
                .ok_or_else(|| "记忆内容异常".to_owned())
        })
        .collect()
}

fn append_unique_memory_entries(dst: &mut Vec<String>, entries: Vec<String>) {
    for item in entries {
        if dst.len() >= MEMORY_ENTRY_LIMIT {
            break;
        }
        let lower = item.to_lowercase();
        if !dst.iter().any(|existing| existing.to_lowercase() == lower) {
            dst.push(item);
        }
    }
}

fn migrate_legacy_memory(home: &Path, provider: &str) -> (Value, bool) {
    let mut first_obj: Option<serde_json::Map<String, Value>> = None;
    let mut requested_enabled: Option<bool> = None;
    let mut any_disabled = false;
    let mut merged_tasks = Vec::new();
    let mut merged_prefs = Vec::new();
    let scan_order = std::iter::once(provider).chain(
        LEGACY_MEMORY_PROVIDERS
            .iter()
            .copied()
            .filter(|&candidate| candidate != provider),
    );
    for candidate in scan_order {
        let legacy = legacy_memory_path(home, candidate);
        let Ok(Some(bytes)) = storage::read(&legacy) else {
            continue;
        };
        let legacy_tag = format!("stardive-memory-{candidate}-v1\0");
        let Ok(val) = decode_memory(&bytes, &legacy_tag) else {
            continue;
        };
        let Some(obj) = val.as_object() else {
            continue;
        };
        let Some(enabled) = val["enabled"].as_bool() else {
            continue;
        };
        let Ok(tasks) = memory_entries(&val["tasks"]) else {
            continue;
        };
        let Ok(prefs) = memory_entries(&val["preferences"]) else {
            continue;
        };
        if first_obj.is_none() {
            first_obj = Some(obj.clone());
        }
        if candidate == provider {
            requested_enabled = Some(enabled);
        }
        if !enabled {
            any_disabled = true;
        }
        append_unique_memory_entries(&mut merged_tasks, tasks);
        append_unique_memory_entries(&mut merged_prefs, prefs);
    }
    if let Some(mut base) = first_obj {
        let enabled = requested_enabled.unwrap_or(!any_disabled);
        base.insert("enabled".into(), json!(enabled));
        base.insert("tasks".into(), json!(merged_tasks));
        base.insert("preferences".into(), json!(merged_prefs));
        (Value::Object(base), true)
    } else {
        (json!({"enabled": true, "tasks": [], "preferences": []}), false)
    }
}

fn load_dpapi_memory(home: &Path, provider: &str) -> Result<LocalMemory, String> {
    memory_transaction(home, provider, None).map(|(mem, _)| mem)
}

fn record_memory(home: &Path, provider: &str, text: &str) -> Result<Option<LocalMemory>, String> {
    memory_transaction(home, provider, Some(text)).map(|(mem, changed)| changed.then_some(mem))
}

// Use the same global encrypted delta, privacy epoch and committed retry id
// as windows_memory.py. Never replay an old snapshot over settings.
fn memory_transaction(home: &Path, provider: &str, text: Option<&str>) -> Result<(LocalMemory, bool), String> {
    if !is_memory_provider(provider) {
        return Err("不支持的记忆服务类型".into());
    }
    let path = memory_path(home);
    let (_guard, raw) = storage::lock(&path).map_err(|_| "无法锁定本机记忆")?;
    let (mut data, migrated) = match &raw {
        None => migrate_legacy_memory(home, provider),
        Some(bytes) => (decode_memory(bytes, GLOBAL_MEMORY_TAG)?, false),
    };
    let mut mem = LocalMemory {
        enabled: data["enabled"].as_bool().ok_or("记忆开关异常")?,
        tasks: memory_entries(&data["tasks"])?,
        preferences: memory_entries(&data["preferences"])?,
    };
    if !mem.enabled {
        if migrated && let Ok(encrypted) = encode_memory(&data, GLOBAL_MEMORY_TAG) {
            let _ = storage::replace(&path, &encrypted, raw.as_deref());
        }
        return Ok((mem, false));
    }
    let pending = path.with_extension("pending.bin");
    let previous = storage::read(&pending).map_err(|_| "无法读取暂存记忆")?;
    let mut retry_tasks = Vec::new();
    let mut retry_prefs = Vec::new();
    let mut replay = false;
    if let Some(bytes) = &previous {
        let delta = decode_memory(bytes, GLOBAL_MEMORY_PENDING_TAG)?;
        let id = delta["id"].as_str().ok_or("暂存记忆标记异常")?;
        if delta["epoch"] == data["_storageEpoch"] && data["_appliedRetry"] != id {
            retry_tasks = memory_entries(&delta["tasks"])?;
            retry_prefs = memory_entries(&delta["preferences"])?;
            for task in retry_tasks.iter().rev() {
                push_recent(&mut mem.tasks, task.clone());
            }
            for pref in retry_prefs.iter().rev() {
                push_recent(&mut mem.preferences, pref.clone());
            }
            data["_appliedRetry"] = json!(id);
            replay = true;
        }
    }
    let added = text.is_some_and(|title| mem.record_task(title));
    if added || replay {
        data["tasks"] = json!(mem.tasks);
        data["preferences"] = json!(mem.preferences);
        let encrypted = encode_memory(&data, GLOBAL_MEMORY_TAG)?;
        if storage::replace(&path, &encrypted, raw.as_deref()).is_err() {
            if added {
                push_recent(&mut retry_tasks, mem.tasks[0].clone());
                let id = windows::core::GUID::new().map_err(|_| "无法生成暂存编号")?;
                let delta = json!({
                    "id": format!("{id:?}"),
                    "tasks": retry_tasks,
                    "preferences": retry_prefs,
                    "epoch": data["_storageEpoch"],
                });
                let bytes = encode_memory(&delta, GLOBAL_MEMORY_PENDING_TAG)?;
                storage::replace(&pending, &bytes, previous.as_deref())
                    .map_err(|_| "本机记忆未保存，请检查存储权限。")?;
            }
            return Err("本机记忆已加密暂存，恢复访问后将重试。".into());
        }
    } else if migrated && let Ok(encrypted) = encode_memory(&data, GLOBAL_MEMORY_TAG) {
        let _ = storage::replace(&path, &encrypted, raw.as_deref());
    }
    if previous.is_some() && storage::read(&pending).is_ok_and(|current| current == previous) {
        let _ = fs::remove_file(pending);
    }
    Ok((mem, added || replay))
}

// ---------------------------------------------------------------------------
// Island overlay confirmation (non-blocking, fail-closed) + history + errors
// ---------------------------------------------------------------------------

fn wait_for_island(rx: &mpsc::Receiver<bool>, deadline: Instant, run: &RunInterrupt) -> bool {
    while !run.stopped() {
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return false;
        }
        match rx.recv_timeout(remaining.min(LOCAL_SAMPLE_INTERVAL)) {
            Ok(visible) => return visible && Instant::now() < deadline && !run.stopped(),
            Err(mpsc::RecvTimeoutError::Disconnected) => return false,
            Err(mpsc::RecvTimeoutError::Timeout) => continue,
        }
    }
    false
}

/// Dialogue Consent (macOS parity): raw boolean UI approval is forbidden;
/// UI buttons may only decline (`approved == false`).
pub(crate) fn accept_ui_confirm_decision(approved: bool) -> bool {
    !approved
}

/// Mirror macOS `ClientSession.confirm`: voice confirmation is only available when
/// the Brain explicitly authorized voice on the request AND the live microphone is open.
pub(crate) fn can_hear_voice_confirm(request_voice: Option<bool>, mic_live_and_unmuted: bool) -> bool {
    request_voice == Some(true) && mic_live_and_unmuted
}

fn summary_mentions_delete(summary: &str) -> bool {
    let lower = summary.to_ascii_lowercase();
    ["删除", "删掉", "废纸篓", "回收站", "delete", "trash"]
        .iter()
        .any(|kw| lower.contains(kw))
}

fn summary_mentions_payment(summary: &str) -> bool {
    let lower = summary.to_ascii_lowercase();
    ["支付", "付款", "pay"].iter().any(|kw| lower.contains(kw))
}

/// Shared strict dialogue confirmation parser (1:1 with Python `spoken_decision.decide_confirmation`
/// and macOS `BuddyModel.Confirm.parseDialogueReply`). Strips at most one trailing sentence mark;
/// never strips question marks or negations.
pub(crate) fn dialogue_confirm_decision(text: &str, summary: &str) -> Option<bool> {
    let trimmed = text.trim();
    let without_punct = trimmed
        .strip_suffix('。')
        .or_else(|| trimmed.strip_suffix('！'))
        .or_else(|| trimmed.strip_suffix('.'))
        .or_else(|| trimmed.strip_suffix('!'))
        .unwrap_or(trimmed)
        .trim()
        .to_ascii_lowercase();
    match without_punct.as_str() {
        "允许" | "允许本次" | "同意" | "确认" | "确定" | "可以" | "好的" | "继续" | "继续吧" | "确定执行"
        | "确认执行" | "allow" | "allow once" | "approve" | "yes" | "confirm" | "ok" | "go ahead" => Some(true),
        "删掉吧" | "删除吧" | "确认删除" | "确定删除" | "确定，删掉吧" | "确定,删掉吧" | "确定删掉吧" | "delete it" => {
            summary_mentions_delete(summary).then_some(true)
        }
        "确认支付" | "确定支付" | "支付吧" | "付款吧" | "pay now" => {
            summary_mentions_payment(summary).then_some(true)
        }
        "取消" | "拒绝" | "不同意" | "不允许" | "不要" | "不用" | "不用了" | "算了" | "停止" | "拒绝执行" | "别删"
        | "别删了" | "不要删" | "不要删了" | "别付" | "别付了" | "不支付" | "no" | "cancel" | "reject" | "deny"
        | "decline" | "stop" => Some(false),
        _ => None,
    }
}

/// Evaluate a typed dialogue confirmation reply against the active `Card`, enforcing
/// `confirm_id` match and the 500 ms post-visibility `allow_from` settle floor.
pub(crate) fn resolve_confirm_text(
    pending_confirm: &Option<Card>,
    confirm_id: &str,
    text: &str,
    now: Instant,
) -> (Option<(String, bool)>, Result<&'static str, String>) {
    let Some(card) = pending_confirm.as_ref().filter(|c| c.id == confirm_id) else {
        return (None, Err("当前没有待确认操作".into()));
    };
    match dialogue_confirm_decision(text, &card.summary) {
        None => (None, Ok("unrecognized")),
        Some(false) => (Some((confirm_id.to_owned(), false)), Ok("declined")),
        Some(true) => {
            if now >= card.deadline {
                (Some((confirm_id.to_owned(), false)), Ok("declined"))
            } else if !card.is_allow_ready(now) {
                (None, Ok("settling"))
            } else {
                (Some((confirm_id.to_owned(), true)), Ok("approved"))
            }
        }
    }
}

/// Mirror macOS `ClientSession.agrees(_:with:)` + explicit spoken declines,
/// verifying exact post-settle non-zero audio packet membership (`consume_audio`).
fn spoken_decision(
    tr: &freefall_client_core::protocol::brain::LiveTranscript,
    id: &str,
    summary: &str,
    mut consume_audio: impl FnMut(u32, bool) -> bool,
) -> Option<bool> {
    if tr.role != Speaker::User || tr.is_final != Some(true) || tr.confirm_id.as_deref() != Some(id) {
        return None;
    }
    let decision = dialogue_confirm_decision(&tr.text, summary)?;
    tr.audio_seq
        .is_some_and(|seq| consume_audio(seq, decision))
        .then_some(decision)
}

#[allow(clippy::too_many_arguments)]
fn begin_island_confirm(
    app: &AppHandle,
    client: &mut Client<PrioritizedWsTransport>,
    pending: &mut Option<Card>,
    journal_id: &Value,
    scope_note: &str,
    request: &freefall_client_core::protocol::ConfirmRequest,
    limit: Duration,
    can_hear_decision: bool,
    mut trace: Option<&mut TaskTrace>,
) {
    let Some(run) = client.final_gate().run() else { return };
    if run.stopped() {
        return;
    }
    let now = Instant::now();
    if pending.as_ref().is_some_and(|c| c.wire_id == request.confirm_id) {
        return; // A duplicate cannot extend the original deadline.
    }
    fail_closed_confirm(app, client, pending, trace.as_deref_mut());
    // Retired legacy `local-` confirmation cards always fail closed immediately.
    if request.confirm_id.starts_with("local-") {
        if let Some(tr) = trace {
            tr.push_approval(&request.summary, false);
        }
        let _ = client.send_confirm_reply(&request.confirm_id, false);
        return;
    }
    let voice_confirm = can_hear_voice_confirm(request.voice, can_hear_decision);
    let interrupt_ts = client.final_gate().last_interrupt_ts();
    let Some(mut card) = Card::new(&request.confirm_id, request.countdown_s, limit, now)
        .map(|c| c.with_summary(&request.summary).with_interrupt_ts(interrupt_ts))
    else {
        if let Some(tr) = trace {
            tr.push_approval(&request.summary, false);
        }
        let _ = client.send_confirm_reply(&request.confirm_id, false);
        return;
    };
    // Window operations belong to the UI thread. Only the session worker waits
    // for visibility, and dispatch latency counts against the original deadline.
    let deadline = card.deadline;
    let app_ui = app.clone();
    let (tx, rx) = mpsc::sync_channel(1);
    let ui_run = run.clone();
    let shown = app
        .run_on_main_thread(move || {
            let visible = Instant::now() < deadline
                && !ui_run.stopped()
                && app_ui.get_webview_window("island").is_some_and(|win| {
                    crate::wake_island_no_activate(&app_ui, true);
                    crate::island::is_hwnd_visible(&win)
                });
            let _ = tx.send(visible);
        })
        .is_ok()
        && wait_for_island(&rx, deadline, &run);
    if shown {
        card.arm_settle(Instant::now());
    }
    let remaining = card.deadline.saturating_duration_since(Instant::now()).as_millis();
    let expires = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis()
        + remaining;
    if !shown
        || remaining == 0
        || request.summary.trim().is_empty()
        || run.stopped()
        || app
            .emit_to(
                "island",
                "confirm_request",
                json!({
                    "journalId": journal_id, "confirmId": card.id, "scope": scope_note, "summary": request.summary,
                    "expiresAtMs": expires, "remainingMs": remaining,
                    "voice": voice_confirm, "dialogue": true,
                }),
            )
            .is_err()
    {
        if let Some(tr) = trace {
            tr.push_approval(&card.summary, false);
        }
        let _ = client.send_confirm_reply(&card.wire_id, false);
        return;
    }
    *pending = Some(card);
    if run.stopped() {
        fail_closed_confirm(app, client, pending, trace);
    }
}

fn poll_confirmation(
    app: &AppHandle,
    client: &mut Client<PrioritizedWsTransport>,
    pending: &mut Option<Card>,
    decision: Option<(String, bool)>,
    trace: Option<&mut TaskTrace>,
) -> Result<(), String> {
    let Some(card) = pending.as_ref() else {
        return Ok(());
    };
    let visible = app
        .get_webview_window("island")
        .is_some_and(|w| crate::island::is_hwnd_visible(&w));
    let cancelled = !visible || client.stopped() || client.final_gate().last_interrupt_ts() > card.interrupt_ts;
    let answer = decision.as_ref().map(|(id, ok)| (id.as_str(), *ok));
    let now = Instant::now();
    if let Some((card, approved)) = Card::decide(pending, answer, now, cancelled) {
        if let Some(tr) = trace {
            tr.push_approval(&card.summary, approved);
        }
        dismiss_card(app, &card, now >= card.deadline, approved);
        client.send_confirm_reply(&card.wire_id, approved)?;
    }
    Ok(())
}

fn dismiss_card(app: &AppHandle, card: &Card, expired: bool, approved: bool) {
    let _ = app.emit_to(
        "island",
        "confirm_dismiss",
        json!({"confirmId": card.id, "expired": expired, "approved": approved}),
    );
}

fn fail_closed_confirm(
    app: &AppHandle,
    client: &mut Client<PrioritizedWsTransport>,
    pending: &mut Option<Card>,
    trace: Option<&mut TaskTrace>,
) {
    if let Some(card) = pending.take() {
        if let Some(tr) = trace {
            tr.push_approval(&card.summary, false);
        }
        dismiss_card(app, &card, false, false);
        let _ = client.send_confirm_reply(&card.wire_id, false);
    }
}

fn record_task_history(
    service_home: &Path,
    req: &Value,
    status: &str,
    result: &str,
    started: SystemTime,
    trace: Option<&TaskTrace>,
) -> Result<(), String> {
    let title = req["text"].as_str().unwrap_or("").trim();
    if title.is_empty() {
        return Ok(());
    }
    let started_ms = started.duration_since(UNIX_EPOCH).unwrap_or_default().as_millis() as u64;
    let duration_ms = started.elapsed().unwrap_or_default().as_millis() as u64;
    persist_task_history_entry(
        service_home,
        title,
        req["mode"].as_str().unwrap_or("drive"),
        req["provider"].as_str().unwrap_or("raixis"),
        req["label"].as_str().or_else(|| req["scope"].as_str()).unwrap_or(""),
        status,
        result,
        started_ms,
        duration_ms,
        trace,
    )
}

#[allow(clippy::too_many_arguments)]
fn persist_task_history_entry(
    service_home: &Path,
    title: &str,
    mode: &str,
    provider: &str,
    scope: &str,
    status: &str,
    result: &str,
    started_ms: u64,
    duration_ms: u64,
    trace: Option<&TaskTrace>,
) -> Result<(), String> {
    let clean_title = redact_history_text(title, 200);
    if clean_title.is_empty() {
        return Ok(());
    }
    let id = format!("{:?}", windows::core::GUID::new().map_err(|_| "无法生成任务记录编号")?);
    let mut entry = json!({
        "id": id,
        "title": clean_title,
        "status": status,
        "mode": mode,
        "provider": provider,
        "scope": scope,
        "result": redact_history_text(result, 600),
        "startedAt": started_ms,
        "durationMs": duration_ms,
    });
    if let Some(tr) = trace {
        if !tr.steps.is_empty() {
            entry["steps"] = json!(tr.steps);
        }
        if !tr.step_records.is_empty() {
            let details: Vec<Value> = tr
                .step_records
                .iter()
                .map(|r| {
                    let mut obj = json!({
                        "action": r.action,
                        "status": r.status,
                        "ok": r.ok,
                    });
                    if let Some(err) = &r.error {
                        obj["error"] = json!(err);
                    }
                    if let Some(via) = &r.via {
                        obj["via"] = json!(via);
                    }
                    obj
                })
                .collect();
            entry["stepDetails"] = json!(details);
        }
        if !tr.approvals.is_empty() {
            entry["approvals"] = json!(tr.approvals);
        }
    }
    let dir = service_home.join(".stardive");
    if append_history(&dir, &entry).is_err() {
        let files = pending_history(&dir).map_err(|_| "无法读取暂存目录")?;
        let seq = files
            .last()
            .and_then(|name| name.strip_prefix(".task-pending-v2-"))
            .and_then(|rest| rest.split('-').next()?.parse::<u64>().ok())
            .unwrap_or(0)
            .saturating_add(1);
        let pending = dir.join(format!(".task-pending-v2-{seq:020}-{id}.json"));
        storage::replace(
            &pending,
            &serde_json::to_vec(&entry).map_err(|_| "无法编码任务记录")?,
            None,
        )
        .map_err(|_| "任务记录未保存，请检查存储权限。")?;
        return Err("任务记录已暂存，恢复访问后刷新任务记录即可合并。".into());
    }
    Ok(())
}

fn pending_history(dir: &Path) -> std::io::Result<Vec<String>> {
    let mut files = Vec::new();
    for file in fs::read_dir(dir)? {
        let name = file?.file_name();
        let Some(name) = name.to_str() else { continue };
        if name.starts_with(".task-pending-") && name.ends_with(".json") {
            files.push(name.to_owned());
        }
    }
    files.sort_by(|a, b| {
        a.starts_with(".task-pending-v2-")
            .cmp(&b.starts_with(".task-pending-v2-"))
            .then(a.cmp(b))
    });
    Ok(files)
}

fn append_history(dir: &Path, entry: &Value) -> std::io::Result<()> {
    use std::io::ErrorKind::InvalidData;
    let path = dir.join("task-history.json");
    let (_guard, snapshot) = storage::lock(&path)?;
    let mut items: Vec<Value> = match &snapshot {
        None => Vec::new(),
        Some(bytes) => serde_json::from_slice(bytes)?,
    };
    let valid = |item: &Value| {
        item["id"].is_string()
            && item["title"].is_string()
            && (item.get("startedAt").is_none() || item["startedAt"].is_u64())
    };
    if !items.iter().all(valid) {
        return Err(InvalidData.into());
    }
    let mut pending = Vec::new();
    for name in pending_history(dir)? {
        let file = dir.join(&name);
        let raw = storage::read(&file)?.ok_or(InvalidData)?;
        let mut item: Value = serde_json::from_slice(&raw)?;
        if !valid(&item) {
            return Err(InvalidData.into());
        }
        let alternate = format!(
            "{}~{}",
            item["id"].as_str().ok_or(InvalidData)?,
            name.trim_end_matches(".json")
        );
        if items
            .iter()
            .any(|old| old["id"] == alternate || (old["id"] == item["id"] && old != &item))
        {
            item["id"] = json!(alternate);
        }
        match items.iter().find(|old| old["id"] == item["id"]) {
            None => items.insert(0, item),
            Some(old) if old == &item => {}
            Some(_) => return Err(InvalidData.into()),
        }
        pending.push((file, raw));
    }
    // Newest first in commit order. System time can move backwards.
    items.insert(0, entry.clone());
    items.truncate(HISTORY_LIMIT);
    storage::replace(&path, &serde_json::to_vec_pretty(&items)?, snapshot.as_deref())?;
    for (file, raw) in pending {
        if storage::read(&file).is_ok_and(|current| current.as_ref() == Some(&raw)) {
            let _ = fs::remove_file(file);
        }
    }
    Ok(())
}

/// Matches macOS AppState.swift:4047-4058: strip legacy clickable authorization
/// choices `["允许本次", "取消"]` and the companion button hint so Dialogue Consent
/// remains strictly voice-driven without clickable approval buttons.
fn strip_legacy_confirmation(text: &str, question: bool, options: Vec<String>) -> (String, Vec<String>) {
    let legacy = question && options.len() == 2 && options[0] == "允许本次" && options[1] == "取消";
    let mut cleaned = text.trim().to_string();
    const LEGACY_HINT: &str = "可直接说「允许」或点击下方按钮确认。";
    if legacy && let Some(prefix) = cleaned.strip_suffix(LEGACY_HINT) {
        cleaned = prefix.trim().to_string();
    }
    if legacy {
        (cleaned, Vec::new())
    } else {
        (cleaned, options)
    }
}

fn clean_options(raw: Option<&[String]>) -> Vec<String> {
    let mut out = Vec::new();
    let mut seen = HashSet::new();
    for item in raw.unwrap_or(&[]) {
        let cleaned: String = item.split_whitespace().collect::<Vec<_>>().join(" ");
        if cleaned.is_empty() || cleaned.chars().count() > 64 {
            continue;
        }
        let key = cleaned.to_lowercase();
        if seen.insert(key) {
            out.push(cleaned);
            if out.len() >= 4 {
                break;
            }
        }
    }
    out
}

fn label_cn(label: &str) -> String {
    match label {
        "Listening" => "已就绪".into(),
        "Thinking" => "正在思考".into(),
        "Working" => "正在执行".into(),
        "Paused" => "已暂停".into(),
        other => other.to_string(),
    }
}

fn auth_problem_for_provider(provider: &str) -> String {
    if provider == "raixis" {
        "锐识账号未登录或登录已过期，请重新登录锐识账号。".into()
    } else {
        "模型服务鉴权失败（401），请在「模型与语音」核对 API Key。".into()
    }
}

/// Pass Brain error copy through cleanly with secret redaction and length bounding
/// (zero client-side substring rewriting). Only formats from structured `code`/`category`
/// when the Brain message is empty or equals the bare error code.
fn format_brain_error_with_category(
    code: Option<&str>,
    category: Option<&str>,
    message: &str,
    provider: &str,
) -> String {
    let trimmed = message.trim();
    let norm_code = code.map(str::trim).filter(|c| !c.is_empty());
    let norm_cat = category.map(str::trim).filter(|c| !c.is_empty());
    let is_empty_or_bare_code = trimmed.is_empty() || norm_code.is_some_and(|c| trimmed.eq_ignore_ascii_case(c));
    if is_empty_or_bare_code {
        return match norm_code {
            Some("auth_expired" | "unauthorized" | "raixis_signin") => auth_problem_for_provider(provider),
            Some("forbidden") => {
                if provider == "raixis" {
                    "当前锐识账号暂无该服务权限，请核对账号开通状态。".into()
                } else {
                    "当前 API Key 无权访问所选模型，请检查模型权限。".into()
                }
            }
            Some("insufficient_credits") => "请检查账号积分或余额。".into(),
            Some("missing_key") => "模型密钥未配置，请在「模型与语音」核对 API Key。".into(),
            Some("invalid_model") => "所选模型不可用或参数无效，请在「模型与语音」核对模型配置。".into(),
            Some("content_filter" | "data_inspection_failed") => "当前画面或内容未通过安全审核，请调整后重试。".into(),
            Some("rate_limited") => "请求过于频繁，请稍后重试。".into(),
            Some("capture_start" | "screen_unavailable" | "needs_target" | "no_target") => {
                "屏幕采集已停止，请检查共享范围与系统权限。".into()
            }
            Some("accessibility" | "permission") => "缺少辅助功能权限，请检查系统权限设置。".into(),
            Some("audio" | "audio_busy" | "audio_empty" | "voice_task" | "voice_local") => {
                "未识别到语音，请检查麦克风后重试。".into()
            }
            Some("live_error" | "live_connect_failed" | "realtime_timeout" | "timeout") => {
                "实时语音连接中断或超时，请稍后重试。".into()
            }
            _ => match norm_cat {
                Some("auth") => auth_problem_for_provider(provider),
                Some("credits") => "请检查账号积分或余额。".into(),
                Some("config") => "模型或密钥配置无效，请在「模型与语音」核对设置。".into(),
                Some("permission") => "缺少系统权限或共享范围不可用，请检查权限设置。".into(),
                Some("voice") => "语音服务暂时不可用，请检查麦克风设置后重试。".into(),
                Some("safety") => "当前内容未通过安全审核，请调整后重试。".into(),
                Some("network") => "网络连接中断或服务暂不可用，请稍后重试。".into(),
                _ => "模型请求未完成，请检查网络和服务状态。".into(),
            },
        };
    }
    let scrubbed = redact_problem_secrets(trimmed);
    let char_count = scrubbed.chars().count();
    if char_count <= MAX_PROBLEM_CHARS {
        scrubbed
    } else {
        let mut out: String = scrubbed.chars().take(MAX_PROBLEM_CHARS - 1).collect();
        out.push('…');
        out
    }
}

#[cfg_attr(not(test), allow(dead_code))]
fn format_brain_error(code: Option<&str>, message: &str, provider: &str) -> String {
    format_brain_error_with_category(code, None, message, provider)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn memory_sync_matches_global_memory_providers_and_protects_raixis_fastbrain_sqlite() {
        let resident = Some("ollama");
        assert!(memory_sync_matches("ollama", resident));
        assert!(memory_sync_matches(" ollama ", resident));
        assert!(memory_sync_matches("chatgpt", resident));
        assert!(memory_sync_matches("raixis", resident));
        assert!(memory_sync_matches("openai-compatible", resident));
        assert!(!memory_sync_matches("fake", resident));
        assert!(!memory_sync_matches("ollama", Some("fake")));
        assert!(!memory_sync_matches("ollama", None));
        assert!(!memory_sync_matches("chatgpt", None));

        assert!(uses_managed_fastbrain_db("raixis"));
        assert!(uses_managed_fastbrain_db(" raixis "));
        assert!(!uses_managed_fastbrain_db("chatgpt"));
        assert!(!uses_managed_fastbrain_db("ollama"));
        assert!(!uses_managed_fastbrain_db("qwen"));

        // Deferred fast-brain SQLite clear flag is armed when requested provider is raixis
        // and the resident session does not manage fastbrain SQLite (or no session is resident).
        assert!(should_mark_deferred_fastbrain_clear("raixis", Some("ark"), Some(true)));
        assert!(should_mark_deferred_fastbrain_clear("raixis", None, Some(true)));
        assert!(!should_mark_deferred_fastbrain_clear(
            "raixis",
            Some("raixis"),
            Some(true)
        ));
        assert!(!should_mark_deferred_fastbrain_clear("ark", Some("ollama"), Some(true)));
        assert!(!should_mark_deferred_fastbrain_clear("raixis", Some("ark"), None));

        // Raixis resident explicit clear sets clear=Some(true) and arms on-disk SQLite purge flag.
        let (purge_raixis, frames_raixis) = memory_set_frames_for_sync("raixis", "", Some(true), Some(true));
        assert!(purge_raixis);
        assert_eq!(frames_raixis, vec![(String::new(), Some(true), Some(true))]);

        // Non-raixis resident explicit clear revokes RAM layers without `clear: true` so `raixis`'s
        // shared `stardive-memory.sqlite` is never wiped by a non-raixis Brain.
        let (purge_on, frames_on) = memory_set_frames_for_sync("chatgpt", "", Some(true), Some(true));
        assert!(!purge_on);
        assert_eq!(
            frames_on,
            vec![(String::new(), Some(false), None), (String::new(), Some(true), None)]
        );

        let (purge_off, frames_off) = memory_set_frames_for_sync("chatgpt", "", Some(false), Some(true));
        assert!(!purge_off);
        assert_eq!(frames_off, vec![(String::new(), Some(false), None)]);

        // Normal global update sends a single non-clear frame to any warm memory-provider session.
        let (purge_upd, frames_upd) = memory_set_frames_for_sync("ollama", "pref", Some(true), None);
        assert!(!purge_upd);
        assert_eq!(frames_upd, vec![("pref".to_owned(), Some(true), None)]);
    }

    #[test]
    fn strip_legacy_confirmation_removes_allow_cancel_choices_and_hint() {
        let (text, opts) = strip_legacy_confirmation(
            "准备删除 test.txt。确定要继续吗？\n可直接说「允许」或点击下方按钮确认。",
            true,
            vec!["允许本次".into(), "取消".into()],
        );
        assert_eq!(text, "准备删除 test.txt。确定要继续吗？");
        assert!(opts.is_empty());

        let (q_text, q_opts) = strip_legacy_confirmation("你想查看哪一天？", true, vec!["今天".into(), "明天".into()]);
        assert_eq!(q_text, "你想查看哪一天？");
        assert_eq!(q_opts, vec!["今天", "明天"]);
    }

    fn fake_run() -> (Arc<Run>, mpsc::Receiver<Instant>) {
        let (wake, rx) = mpsc::channel();
        (
            Arc::new(Run {
                desktop: Default::default(),
                input: InputRun::default(),
                monitor: Mutex::new(None),
                sender: Mutex::new(None),
                stop_reason: Mutex::new(None),
                wake,
                is_idle_ui: false,
            }),
            rx,
        )
    }

    #[test]
    fn release_uses_the_prepared_thread_and_does_not_wait_for_notification() {
        for stopped in [false, true] {
            let token = RunInterrupt::default();
            let (wake, rx) = mpsc::channel();
            let (released, posted) = mpsc::channel();
            let (notify, notified) = mpsc::channel();
            let (resume, blocked) = mpsc::channel();
            let timeout = Duration::from_secs(3);
            let worker = prepare_cleanup(
                rx,
                token.clone(),
                move || {
                    released.send(thread::current().id()).unwrap();
                    true
                },
                move || {
                    notify.send(()).unwrap();
                    blocked.recv_timeout(timeout).unwrap();
                },
            )
            .unwrap();
            let expected = worker.thread().id();
            if stopped {
                token.stop();
            }
            wake.send(Instant::now()).unwrap();
            assert_eq!(posted.recv_timeout(timeout).unwrap(), expected);
            if stopped {
                notified.recv_timeout(timeout).unwrap();
                resume.send(()).unwrap();
            }
            worker.join().unwrap();
            assert!(notified.try_recv().is_err());
        }
    }

    #[test]
    fn stop_while_worker_is_typing() {
        use freefall_client_core::plan::{Held, PlannedEvent};
        use freefall_windows::keys;
        let host = SessionHost {
            official: false,
            cmd_tx: Mutex::new(None),
            worker: Mutex::new(None),
            worker_done: Default::default(),
            shutdown_flag: Default::default(),
            active: Active::default(),
            active_cleared: Arc::new(Condvar::new()),
            live_idle: Default::default(),
            live_audio: Default::default(),
            voice_player: Arc::new(NativeVoicePlayer::new()),
            voice_enabled: Default::default(),
            raixis_profile: Default::default(),
            screen_gate: Default::default(),
        };
        let mut samples = Vec::new();
        thread::scope(|scope| {
            let (entered, wait) = mpsc::sync_channel(0);
            let (resume, resumed) = mpsc::sync_channel(0);
            let host = &host;
            scope.spawn(move || {
                while wait.recv().is_ok() {
                    let start = Instant::now();
                    assert!(host.stop_active());
                    resume.send(start).unwrap();
                }
            });
            for _ in 0..100 {
                let (run, wake) = fake_run();
                *host.active.lock().unwrap() = Some(run.clone());
                let mut count = 0;
                let mut start = None;
                let result = keys::drive_checked(
                    &[PlannedEvent::Unicode {
                        text: "字".repeat(1000),
                    }],
                    [0, 0, 1920, 1080],
                    &|_| None,
                    &mut Held::default(),
                    &mut |records| {
                        count += 1;
                        if count == 10 {
                            entered.send(()).unwrap();
                            start = Some(resumed.recv_timeout(Duration::from_secs(3)).unwrap());
                            assert!(run.input.token.stopped());
                        }
                        records.len()
                    },
                    &mut |_| {},
                    &mut |_, _| Ok(()),
                    &|| run.input.token.check(),
                );
                assert_eq!(count, 10, "new business input after stop");
                assert!(result.is_err());
                samples.push(start.unwrap().elapsed());
                host.stop_active();
                wake.try_recv().unwrap();
                assert!(wake.try_recv().is_err());
            }
        });
        samples.sort();
        eprintln!("100 synthetic stops: P95={:?} max={:?}", samples[94], samples[99]);
        assert!(samples[94] <= Duration::from_millis(100));
    }

    #[test]
    fn interrupted_approval_cannot_cross_runs_even_if_wire_ids_repeat() {
        let (old, _) = fake_run();
        let (next, _) = fake_run();
        let now = Instant::now();
        let limit = Duration::from_secs(10);
        let mut first = Card::new("id", 10.0, limit, now);
        let old_id = first.as_ref().unwrap().id.clone();
        let mut second = Card::new("id", 10.0, limit, now);
        let decision = Some((old_id.as_str(), true));
        let later = now + Duration::from_secs(1);
        old.interrupt();
        assert!(
            !Card::decide(&mut first, decision, later, old.input.token.stopped())
                .unwrap()
                .1
        );
        assert!(Card::decide(&mut second, decision, later, next.input.token.stopped()).is_none());
        assert!(second.is_some());
        assert!(old.input.token.stopped());
        assert!(next.input.token.check().is_ok());
    }

    #[test]
    fn island_visibility_cannot_override_cancellation_or_expiry() {
        let cancelled = RunInterrupt::default();
        let (tx, rx) = mpsc::sync_channel(1);
        let deadline = Instant::now() + Duration::from_secs(3);
        tx.send(true).unwrap();
        assert!(wait_for_island(&rx, deadline, &cancelled));
        tx.send(false).unwrap();
        assert!(!wait_for_island(&rx, deadline, &cancelled));
        tx.send(true).unwrap();
        assert!(!wait_for_island(&rx, Instant::now(), &cancelled));
        cancelled.stop();
        assert!(!wait_for_island(&rx, deadline, &cancelled));
        drop(rx);
        let (tx, rx) = mpsc::channel();
        drop(tx);
        assert!(!wait_for_island(&rx, deadline, &RunInterrupt::default()));
    }

    #[test]
    fn idle_session_never_dispatches_late_desktop_commands() {
        use freefall_client_core::transport::{Transport, mem_pair};
        let (backends, _) = freefall_client_core::fakes::backends();
        let (end, mut peer) = mem_pair();
        let mut client = Client::new(ClientConfig::new("stardive-windows/0.1"), end, backends);
        peer.send_text(r#"{"type":"computer.commands","data":{"cmds":[{"cmd_id":"stale","line":"say 1","mode":"drive","frame_seq":1}]}}"#.into())
            .unwrap();
        client.discard_idle().unwrap();
        assert!(client.pump(Duration::ZERO).unwrap().is_none());
        assert!(client.results.is_empty());
        assert!(peer.recv(Duration::ZERO).unwrap().is_none());
    }

    #[test]
    fn desktop_revocation_blocks_even_an_active_microphone() {
        use freefall_client_core::transport::{Transport, mem_pair};
        let (client, mut peer) = mem_pair();
        let mut transport = PrioritizedWsTransport::from_transport(client, BackpressureConfig::default());
        let (checked, checks) = mpsc::channel();
        transport.set_media_guard(move || {
            checked.send(()).unwrap();
            false
        });
        let bridge = LiveAudioBridge {
            run: RunInterrupt::default(),
            stream_id: "current".into(),
            can_play: false,
            sender: Mutex::new(transport.sender()),
            started: Instant::now(),
            seq: AtomicU32::new(0),
            decision_audio: Mutex::new(None),
            active: AtomicBool::new(true),
            error_tx: mpsc::sync_channel(1).0,
        };
        bridge.send_20ms("current", &[0x55; freefall_windows::audio::LIVE_PACKET_BYTES]);
        checks.recv_timeout(Duration::from_secs(2)).unwrap();
        assert!(peer.recv(Duration::from_millis(50)).unwrap().is_none());
    }

    #[test]
    fn full_screen_requires_the_display_pinned_by_capture() {
        let scope = ResolvedScope {
            description: String::new(),
            scope_tag: "screen:65539,-1280,0,0,720".into(),
        };
        assert!(matches!(
            scope.capture_scope(Some(2)),
            Ok(CaptureScope::FullScreen { display: 2 })
        ));
        assert!(scope.capture_scope(None).is_err());
    }

    #[test]
    fn resolve_scope_rejects_app_scope() {
        let err = resolve_scope(&json!({"scope": "app", "target": "123,456"})).err();
        assert!(err.is_some(), "single-app scope must be rejected");
        assert!(err.unwrap().contains("共享一个屏幕"));
    }

    #[test]
    fn voice_turn_populates_per_mic_uid_and_stays_reusable_for_typed_tasks() {
        let mic_uid = "a".repeat(64);
        let mut fp_voice = BrainFingerprint::new("ollama:qwen3-vl:4b", false);
        populate_turn_mic_env(
            &mut fp_voice,
            &json!({"op": "voice", "micProfile": mic_uid, "speaker": "saved"}),
        )
        .unwrap();
        assert_eq!(
            fp_voice.extra_env.get("STARDIVE_WINDOWS_MIC").map(String::as_str),
            Some(mic_uid.as_str())
        );
        assert!(!fp_voice.extra_env.contains_key("STARDIVE_SPEAKER"));

        let fp_task = BrainFingerprint::new("ollama:qwen3-vl:4b", false);
        assert!(
            fp_voice.can_serve(&fp_task),
            "resident Brain started for single-shot voice must be reusable by follow-up typed task"
        );
    }

    #[test]
    fn task_token_limit_normalizes_allowlist_and_restarts_brain_when_changed() {
        assert_eq!(normalized_task_token_limit(None), None);
        assert_eq!(normalized_task_token_limit(Some(&Value::Null)), None);
        assert_eq!(normalized_task_token_limit(Some(&json!(0))), Some(0));
        assert_eq!(normalized_task_token_limit(Some(&json!(1_000_000))), Some(1_000_000));
        assert_eq!(normalized_task_token_limit(Some(&json!(2_000_000))), Some(2_000_000));
        assert_eq!(normalized_task_token_limit(Some(&json!(5_000_000))), Some(5_000_000));
        assert_eq!(normalized_task_token_limit(Some(&json!(-99))), None);
        assert_eq!(normalized_task_token_limit(Some(&json!(250_000))), None);
        assert_eq!(normalized_task_token_limit(Some(&json!("1000000"))), None);

        // Untouched default (omitted or taskTokenLimit: 0 without explicit flag) must NOT
        // export FREEFALL_LIVE_MAX_TOKENS=0 so user config.toml is preserved.
        let mut fp_live_default = BrainFingerprint::new(RAIXIS_SEED, true);
        populate_turn_mic_env(
            &mut fp_live_default,
            &json!({"op": "live", "micProfile": "default", "speaker": "off"}),
        )
        .unwrap();
        populate_task_token_limit_env(&mut fp_live_default, &json!({"taskTokenLimit": 0}));
        assert_eq!(fp_live_default.extra_env.get("FREEFALL_LIVE_MAX_TOKENS"), None);

        let mut fp_invalid = BrainFingerprint::new(RAIXIS_SEED, true);
        populate_task_token_limit_env(
            &mut fp_invalid,
            &json!({"taskTokenLimit": -99, "taskTokenLimitExplicit": true}),
        );
        assert_eq!(fp_invalid.extra_env.get("FREEFALL_LIVE_MAX_TOKENS"), None);

        // Matching typed task reuses the warm live Brain.
        let mut fp_task_default = BrainFingerprint::new(RAIXIS_SEED, true);
        populate_task_token_limit_env(&mut fp_task_default, &json!({}));
        assert!(fp_live_default.can_serve(&fp_task_default));

        // Setting a finite budget invalidates the Brain fingerprint so the resident
        // Python Brain restarts cleanly with the updated FREEFALL_LIVE_MAX_TOKENS value.
        let mut fp_task_capped = BrainFingerprint::new(RAIXIS_SEED, true);
        populate_task_token_limit_env(&mut fp_task_capped, &json!({"taskTokenLimit": 2_000_000}));
        assert_eq!(
            fp_task_capped
                .extra_env
                .get("FREEFALL_LIVE_MAX_TOKENS")
                .map(String::as_str),
            Some("2000000")
        );
        assert!(!fp_live_default.can_serve(&fp_task_capped));

        // Explicitly choosing Unlimited (0) in UI exports "0" and restarts away from a finite cap.
        let mut fp_task_explicit_zero = BrainFingerprint::new(RAIXIS_SEED, true);
        populate_task_token_limit_env(
            &mut fp_task_explicit_zero,
            &json!({"taskTokenLimit": 0, "taskTokenLimitExplicit": true}),
        );
        assert_eq!(
            fp_task_explicit_zero
                .extra_env
                .get("FREEFALL_LIVE_MAX_TOKENS")
                .map(String::as_str),
            Some("0")
        );
        assert!(!fp_task_capped.can_serve(&fp_task_explicit_zero));
        assert!(!fp_live_default.can_serve(&fp_task_explicit_zero));
    }

    #[test]
    fn external_control_defaults_off_and_restarts_brain_when_toggled() {
        let mut fp_default = BrainFingerprint::new(RAIXIS_SEED, true);
        fp_default.extra_args = vec!["--stt".into(), "off".into()];
        populate_external_control_arg(&mut fp_default, &json!({}));
        assert!(!fp_default.extra_args.iter().any(|a| a == "--external-control"));

        let mut fp_non_bool = BrainFingerprint::new(RAIXIS_SEED, true);
        fp_non_bool.extra_args = vec!["--stt".into(), "off".into()];
        populate_external_control_arg(&mut fp_non_bool, &json!({"externalControl": "true"}));
        assert!(!fp_non_bool.extra_args.iter().any(|a| a == "--external-control"));
        assert!(fp_default.can_serve(&fp_non_bool));

        let mut fp_enabled = BrainFingerprint::new(RAIXIS_SEED, true);
        fp_enabled.extra_args = vec!["--stt".into(), "off".into()];
        populate_external_control_arg(&mut fp_enabled, &json!({"externalControl": true}));
        assert!(fp_enabled.extra_args.iter().any(|a| a == "--external-control"));
        assert!(!fp_default.can_serve(&fp_enabled));
        assert!(!fp_enabled.can_serve(&fp_default));
    }

    #[test]
    fn recorded_audio_precedes_end_without_realtime_drops() {
        use freefall_client_core::media::{self, MediaKind};
        use freefall_client_core::transport::{Incoming, Transport, mem_pair};
        let (client, mut peer) = mem_pair();
        let transport = PrioritizedWsTransport::from_transport(client, BackpressureConfig::default());
        let tx = transport.sender();
        assert!(tx.send_recording(0.0, &[0; 3]).is_err());
        assert!(tx.send_recording(0.0, &vec![0; 1_440_002]).is_err());
        let pcm: Vec<u8> = (0..30).flat_map(|n| vec![n; 48_000]).collect();
        let last = tx.send_recording(0.0, &pcm).unwrap();
        tx.send_control_text("end".into()).unwrap();
        for (index, chunk) in pcm.chunks(48_000).enumerate() {
            let Some(Incoming::Binary(frame)) = peer.recv(Duration::from_secs(2)).unwrap() else {
                panic!("missing recording frame");
            };
            let (kind, _, seq, bytes) = media::decode(&frame).unwrap();
            assert_eq!(kind, MediaKind::AudioIn);
            assert_eq!(seq, last - 29 + index as u32);
            assert_eq!(bytes, chunk);
        }
        assert!(matches!(peer.recv(Duration::from_secs(2)).unwrap(), Some(Incoming::Text(t)) if t == "end"));
    }

    #[test]
    fn one_shot_transcription_rechecks_a_fresh_account_but_cannot_follow_a_login_change() {
        let mut account = AccountState::default();
        account.replace(Some(RaixisProfile {
            signed: true,
            credits: 7.0,
            ..Default::default()
        }));
        let reserved = account.revision;
        assert!(account.lookup_for_run(reserved).unwrap().is_none());
        let recording = account.lookup_for_recording(reserved).unwrap();
        assert_eq!(recording.revision, reserved);
        assert!(account.waiting_displays.is_empty());
        account.replace(None);
        assert!(account.lookup_for_recording(reserved).is_err());
        assert!(account.finish(recording, Some(RaixisProfile::default())).is_err());
        assert!(account.profile.is_none());
    }

    #[test]
    fn a_reserved_run_must_not_follow_a_login_while_waiting_for_the_worker() {
        let mut account = AccountState::default();
        let reserved = account.revision;
        account.replace(Some(RaixisProfile {
            signed: true,
            credits: 7.0,
            ..Default::default()
        }));
        assert!(account.lookup_for_run(reserved).is_err());
        assert!(account.lookup_for_run(account.revision).unwrap().is_none());
        let signed_in = account.revision;
        account.replace(None);
        assert!(account.lookup_for_run(signed_in).is_err());
        assert!(account.lookup_for_run(account.revision).unwrap().is_some());
    }

    #[test]
    fn an_old_account_reply_cannot_replace_a_login_or_restore_a_logout() {
        for signed_in in [false, true] {
            let mut account = AccountState::default();
            let first = account.begin();
            let old = account.begin();
            let previous = RaixisProfile {
                signed: true,
                credits: 0.0,
                ..Default::default()
            };
            account.finish(first, Some(previous.clone())).unwrap();
            let next = signed_in.then(|| RaixisProfile {
                signed: true,
                credits: 1.0,
                ..Default::default()
            });
            account.replace(next);
            assert!(account.finish(old, Some(previous)).is_err());
            assert!(account.check(old.revision).is_err());
            assert_eq!(account.profile.as_ref().map(|p| p.credits), signed_in.then_some(1.0));

            let current = account.begin();
            account.finish(current, Some(RaixisProfile::default())).unwrap();
            assert!(!account.profile.unwrap().signed);
        }
    }

    #[test]
    fn newer_failed_queries_do_not_cancel_a_pending_account_check() {
        let mut account = AccountState::default();
        let first = account.begin();
        let second = account.begin();
        account.finish(second, None).unwrap();
        assert!(account.profile.is_none());
        let ready = RaixisProfile {
            signed: true,
            credits: 8.0,
            ..Default::default()
        };
        account.finish(first, Some(ready)).unwrap();
        let third = account.begin();
        account.finish(third, None).unwrap();
        assert_eq!(account.profile.unwrap().credits, 8.0);
    }

    #[test]
    fn a_late_lookup_can_agree_with_but_never_replace_a_newer_balance() {
        let mut account = AccountState::default();
        let old_denial = account.begin();
        let old_balance = account.begin();
        let newest = account.begin();
        let profile = |credits| RaixisProfile {
            signed: true,
            credits,
            ..Default::default()
        };
        account.finish(newest, Some(profile(7.0))).unwrap();
        account.finish(old_balance, Some(profile(8.0))).unwrap();
        assert!(account.finish(old_denial, Some(profile(0.0))).is_err());
        assert_eq!(account.profile.as_ref().unwrap().credits, 7.0);

        let old_success = account.begin();
        let signed_out = account.begin();
        account.finish(signed_out, Some(RaixisProfile::default())).unwrap();
        assert!(account.finish(old_success, Some(profile(8.0))).is_err());
        assert!(!account.profile.unwrap().signed);
    }

    #[test]
    fn same_total_can_have_a_new_breakdown_while_the_screen_is_loading() {
        for new_amount in [0.0, 2.75] {
            let mut account = AccountState::default();
            let display = account.begin_display();
            let task = account.lookup_for_run(display.revision).unwrap().unwrap();
            let old = json!({"signed":true,"funnelKey":"fixture","credits":18.0,"debt":0.0,"timedCredits":8});
            let new = json!({"signed":true,"funnelKey":"fixture","credits":18.0,"debt":0.0,"timedCredits":new_amount});
            account.finish_response(task, &Ok(new.clone())).unwrap();
            assert_eq!(account.finish_display(display, Ok(old)).unwrap(), new);
            assert!(account.waiting_displays.is_empty());
        }
    }

    #[test]
    fn settings_use_the_newer_preflight_balance_without_stale_details() {
        for (before, after) in [(0.0, 0.0), (1.0, 0.25)] {
            let mut account = AccountState::default();
            let ui = account.begin_display();
            let task = account.lookup_for_run(ui.revision).unwrap().unwrap();
            let newer = json!({"signed":true,"funnelKey":"fixture","credits":5.25,"debt":after});
            account.finish_response(task, &Ok(newer.clone())).unwrap();
            let old = json!({"signed":true,"funnelKey":"fixture","credits":18,"debt":before,"timedCredits":8,
                "timedCreditsExpiresAt":"old","onboardingUnlock":{"status":"active"}});
            let shown = account.finish_display(ui, Ok(old)).unwrap();
            assert_eq!(shown, newer);
            assert_eq!(account.profile.unwrap().credits, 5.25);
        }
    }

    #[test]
    fn a_changed_balance_needs_a_known_matching_account() {
        let mut account = AccountState::default();
        let old = account.begin_display();
        let other = account.begin();
        let newer = json!({"signed":true,"name":"B","credits":5.25});
        account
            .finish(other, Some(RaixisProfile::from_bridge_value(&newer)))
            .unwrap();
        let previous = json!({"signed":true,"name":"A","credits":18});
        assert!(account.finish_display(old, Ok(previous)).is_err());
        assert_eq!(account.profile.unwrap().credits, 5.25);
    }

    #[test]
    fn an_unchanged_balance_keeps_the_original_details() {
        let mut account = AccountState::default();
        let old = account.begin_display();
        let other = account.begin();
        let status = json!({"signed":true,"credits":18,"timedCredits":4});
        account
            .finish(other, Some(RaixisProfile::from_bridge_value(&status)))
            .unwrap();
        assert_eq!(account.finish_display(old, Ok(status.clone())).unwrap(), status);
    }

    #[test]
    fn settings_keep_current_details_and_reject_outdated_logins() {
        let mut account = AccountState::default();
        let ui = account.begin_display();
        let fresh = json!({"signed":true,"funnelKey":"fixture","credits":5.25,"debt":0,"timedCredits":1.25});
        assert_eq!(account.finish_display(ui, Ok(fresh.clone())).unwrap(), fresh);
        let late = account.begin_display();
        account.replace(None);
        assert!(account.finish_display(late, Ok(fresh)).is_err());
        assert!(account.profile.is_none());
    }

    #[test]
    fn late_display_keeps_the_onboarding_call_count_even_when_credits_match() {
        let mut account = AccountState::default();
        let display = account.begin_display();
        let task = account.lookup_for_run(display.revision).unwrap().unwrap();
        let old = json!({"signed":true,"funnelKey":"fixture","credits":18.0,"debt":0.0,
            "onboardingUnlock":{"status":"active","total_valid_calls":2}});
        let mut newer = old.clone();
        newer["onboardingUnlock"]["total_valid_calls"] = json!(3);
        account.finish_response(task, &Ok(newer.clone())).unwrap();
        assert_eq!(account.finish_display(display, Ok(old)).unwrap(), newer);
    }

    #[test]
    fn late_display_keeps_the_next_reward_hint_for_the_current_stage() {
        let mut account = AccountState::default();
        let display = account.begin_display();
        let task = account.lookup_for_run(display.revision).unwrap().unwrap();
        let old = json!({"signed":true,"funnelKey":"fixture","credits":18.0,"debt":0.0,
            "onboardingUnlock":{"status":"active","total_unlockable":8,"next_stage":1,"next_reward_credits":2}});
        let mut newer = old.clone();
        newer["onboardingUnlock"]["next_stage"] = json!(2);
        newer["onboardingUnlock"]["next_reward_credits"] = json!(4);
        account.finish_response(task, &Ok(newer.clone())).unwrap();
        assert_eq!(account.finish_display(display, Ok(old)).unwrap(), newer);
    }

    #[test]
    fn overlapping_settings_reads_keep_the_latest_details_until_the_last_reply() {
        for fail_last in [false, true] {
            let mut account = AccountState::default();
            let first = account.begin_display();
            let second = account.begin_display();
            let task = account.lookup_for_run(first.revision).unwrap().unwrap();
            let old = json!({"signed":true,"funnelKey":"fixture","credits":18.0,"debt":0.0,
                "timedCredits":2.75,"timedCreditsExpiresAt":"2026-12-01","onboardingUnlock":{"status":"active",
                "remaining_credits":4,"unlocked_credits":2,"total_unlockable":6}});
            let mut newer = old.clone();
            newer["timedCreditsExpiresAt"] = json!("2026-12-02");
            newer["onboardingUnlock"]["remaining_credits"] = json!(2);
            newer["onboardingUnlock"]["unlocked_credits"] = json!(4);
            account.finish_response(task, &Ok(newer.clone())).unwrap();
            let held = Arc::downgrade(account.waiting_displays[&first.order].as_ref().unwrap());
            assert_eq!(account.finish_display(first, Ok(old.clone())).unwrap(), newer);
            assert_eq!(account.waiting_displays.len(), 1);
            assert!(held.upgrade().is_some());
            if fail_last {
                assert!(account.finish_display(second, Err("offline".into())).is_err());
            } else {
                assert_eq!(account.finish_display(second, Ok(old)).unwrap(), newer);
            }
            assert!(account.waiting_displays.is_empty());
            assert!(held.upgrade().is_none());
        }
    }

    #[test]
    fn invalidation_and_sign_out_drop_pending_balance_details_before_late_replies() {
        for sign_out in [false, true] {
            let mut account = AccountState::default();
            let old = account.begin_display();
            let task = account.lookup_for_run(old.revision).unwrap().unwrap();
            let view = json!({"signed":true,"funnelKey":"fixture","credits":18.0,"timedCredits":2.75});
            account.finish_response(task, &Ok(view.clone())).unwrap();
            let held = Arc::downgrade(account.waiting_displays[&old.order].as_ref().unwrap());
            if sign_out {
                account.replace(None);
            } else {
                account.invalidate();
            }
            assert!(account.waiting_displays.is_empty());
            assert!(held.upgrade().is_none());
            let next = account.begin_display();
            assert!(account.finish_display(old, Ok(view)).is_err());
            let fresh = json!({"signed":true,"funnelKey":"fixture","credits":18.0,"timedCredits":0.0});
            assert_eq!(account.finish_display(next, Ok(fresh.clone())).unwrap(), fresh);
            assert!(account.waiting_displays.is_empty());
        }
    }

    #[test]
    fn invalidation_cannot_be_undone_by_an_older_balance_read() {
        for cached in [false, true] {
            let current = RaixisProfile {
                signed: true,
                credits: 1.25,
                ..Default::default()
            };
            let mut account = AccountState {
                profile: cached.then(|| current.clone()),
                ..Default::default()
            };
            let login = account.revision;
            let before = account.begin();
            let later = account.begin();
            account.invalidate();
            assert!(account.finish(before, Some(current.clone())).is_err());
            let fresh = account.lookup_for_run(login).unwrap().unwrap();
            account.finish(fresh, Some(current.clone())).unwrap();
            assert!(account.finish(later, Some(current)).is_err());
            assert!(account.lookup_for_run(login).unwrap().is_none());
        }
    }

    #[test]
    fn cached_balance_refreshes_after_the_ttl_even_while_signed_in() {
        let mut account = AccountState::default();
        account.replace(Some(RaixisProfile {
            signed: true,
            credits: 1.25,
            fetched_at: Instant::now() - RAIXIS_PROFILE_TTL,
            ..Default::default()
        }));
        let login = account.revision;
        assert!(account.lookup_for_run(login).unwrap().is_some());
    }

    #[test]
    fn ws_uplink_rejects_muted_stale_and_partial_audio_without_advancing_sequence() {
        use freefall_client_core::media::{self, MediaKind};
        use freefall_client_core::transport::{Incoming, Transport, mem_pair};
        let (client, mut peer) = mem_pair();
        let transport = PrioritizedWsTransport::from_transport(client, BackpressureConfig::default());
        let (error_tx, errors) = mpsc::sync_channel(1);
        let bridge = LiveAudioBridge {
            run: RunInterrupt::default(),
            stream_id: "current".into(),
            can_play: false,
            sender: Mutex::new(transport.sender()),
            started: Instant::now(),
            seq: AtomicU32::new(0),
            decision_audio: Mutex::new(None),
            active: AtomicBool::new(false),
            error_tx,
        };
        let pcm = [0x55; freefall_windows::audio::LIVE_PACKET_BYTES];
        bridge.send_20ms("current", &pcm);
        bridge.active.store(true, Ordering::Release);
        bridge.send_20ms("previous", &pcm);
        bridge.send_20ms("current", &pcm[..pcm.len() - 2]);
        bridge.send_20ms("current", &pcm);
        let Some(Incoming::Binary(frame)) = peer.recv(Duration::from_secs(2)).unwrap() else {
            panic!("missing audio frame");
        };
        let (kind, _, seq, bytes) = media::decode(&frame).unwrap();
        assert_eq!(kind, MediaKind::AudioIn);
        assert_eq!(seq, 1);
        assert_eq!(bytes, pcm);
        assert_eq!(bridge.seq.load(Ordering::Relaxed), 1);
        assert!(errors.try_recv().is_err());
        bridge.run.stop();
        bridge.send_20ms("current", &pcm);
        assert_eq!(bridge.seq.load(Ordering::Relaxed), 1);
    }

    #[test]
    fn local_live_is_explicitly_rejected_fail_closed_by_session_host() {
        assert!(validate_live_speech_mode("raixis-live").is_ok());
        let err = validate_live_speech_mode("local-live").unwrap_err();
        assert!(err.contains("不支持连续语音"), "unexpected error: {err}");
        assert!(validate_live_speech_mode("whisper-local").is_err());
        assert!(validate_live_speech_mode("").is_err());
    }

    #[test]
    fn live_and_text_fingerprints_reuse_resident_brain_without_stale_mic() {
        assert_eq!(resolve_live_mic_uid(None).unwrap(), "default");
        let mic_hash = "a".repeat(64);
        assert_eq!(resolve_live_mic_uid(Some(&mic_hash)).unwrap(), mic_hash);
        // Switching back to omitted micProfile on a live turn must resolve strictly to "default".
        assert_eq!(resolve_live_mic_uid(None).unwrap(), "default");
        assert_eq!(resolve_live_mic_uid(Some("")).unwrap(), "default");
        assert!(resolve_live_mic_uid(Some("bad-mic")).is_err());
    }

    #[test]
    fn speaker_mode_validation_matches_bridge_contract() {
        let temp = std::env::temp_dir().join(format!("stardive-sh-spk-{}", std::process::id()));
        let _ = fs::remove_dir_all(&temp);
        fs::create_dir_all(temp.join(".stardive")).unwrap();

        assert_eq!(validate_speaker_mode(&json!({}), &temp).unwrap(), "off");
        assert_eq!(validate_speaker_mode(&json!({"speaker": "off"}), &temp).unwrap(), "off");
        assert_eq!(
            validate_speaker_mode(&json!({"speaker": "session"}), &temp).unwrap(),
            "session"
        );
        assert!(validate_speaker_mode(&json!({"speaker": "invalid"}), &temp).is_err());
        assert!(validate_speaker_mode(&json!({"speaker": 123}), &temp).is_err());

        // `saved` fails closed until the profile file exists and is non-empty.
        assert!(validate_speaker_mode(&json!({"speaker": "saved"}), &temp).is_err());
        fs::write(temp.join(".stardive").join(WINDOWS_SPEAKER_PROFILE_FILE), b"profile").unwrap();
        assert_eq!(
            validate_speaker_mode(&json!({"speaker": "saved"}), &temp).unwrap(),
            "saved"
        );
        let _ = fs::remove_dir_all(&temp);
    }

    #[test]
    fn shutdown_signal_propagates_out_of_nested_drain_without_deadlock() {
        let shutdown_flag = Arc::new(AtomicBool::new(false));
        let (tx, rx) = mpsc::channel::<HostCmd>();
        let flag_w = Arc::clone(&shutdown_flag);
        let worker = thread::spawn(move || {
            // Simulate an active inner run loop consuming HostCmd::Shutdown, then returning
            // to the outer worker loop which checks `shutdown_flag` instead of blocking on `rx`.
            let inner_stopped = loop {
                match rx.try_recv() {
                    Ok(HostCmd::Shutdown) | Err(mpsc::TryRecvError::Disconnected) => {
                        flag_w.store(true, Ordering::Release);
                        break true;
                    }
                    Err(mpsc::TryRecvError::Empty) => thread::sleep(Duration::from_millis(5)),
                    Ok(_) => {}
                }
            };
            assert!(inner_stopped);
            assert!(flag_w.load(Ordering::Acquire));
        });
        tx.send(HostCmd::Shutdown).unwrap();
        drop(tx);
        worker.join().unwrap();
        assert!(shutdown_flag.load(Ordering::Acquire));
    }

    #[test]
    fn official_edition_blocks_non_raixis_providers_and_oss_allows_custom_models() {
        let req_ark = json!({"provider": "ark", "model": "coze-2-2-turbo-261215"});
        assert!(resolve_service(&req_ark, true).is_err());

        let req_raixis = json!({"provider": "raixis"});
        let resolved = resolve_service(&req_raixis, true).unwrap();
        assert_eq!(resolved.spec, RAIXIS_SEED);
        assert!(resolve_service(&req_raixis, false).is_err());
        assert!(resolved.base_url.is_none());
        assert!(resolved.keys.is_empty());

        let temp = std::env::temp_dir().join(format!("stardive-sh-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&temp);
        let _ = fs::create_dir_all(&temp);
        // Unsealed custom baseUrl must fail closed before Settings sealing (`CAP-SEC-02`).
        assert!(
            resolve_oss_service(
                "ollama",
                &json!({"model": "qwen3-vl:4b-instruct", "baseUrl": "http://127.0.0.1:11434/v1"}),
                &temp,
            )
            .is_err()
        );
        crate::endpoint_integrity::seal_from_settings(&temp, &json!({"ollama": "http://127.0.0.1:11434/v1/"})).unwrap();
        let ollama = resolve_oss_service(
            "ollama",
            &json!({"model": "qwen3-vl:4b-instruct", "baseUrl": "http://127.0.0.1:11434/v1/"}),
            &temp,
        )
        .unwrap();
        assert_eq!(ollama.spec, "ollama:qwen3-vl:4b-instruct");
        assert_eq!(ollama.base_url.as_deref(), Some("http://127.0.0.1:11434/v1"));
        // Tampered baseUrl that differs from the sealed value must fail closed.
        assert!(
            resolve_oss_service(
                "ollama",
                &json!({"model": "qwen3-vl:4b-instruct", "baseUrl": "http://127.0.0.1:19999/v1"}),
                &temp,
            )
            .is_err()
        );
        let Err(chatgpt_err) = resolve_oss_service("chatgpt", &json!({}), &temp) else {
            panic!("Windows unexpectedly accepted ChatGPT");
        };
        assert!(
            chatgpt_err.contains("Windows") && chatgpt_err.contains("ChatGPT"),
            "{chatgpt_err}"
        );
        let Err(chatgpt_custom_err) = resolve_oss_service("chatgpt", &json!({"model": "gpt-5.4"}), &temp) else {
            panic!("Windows unexpectedly accepted ChatGPT with a custom model");
        };
        assert!(chatgpt_custom_err.contains("ChatGPT"), "{chatgpt_custom_err}");
        let fake = resolve_oss_service("fake", &json!({}), &temp).unwrap();
        assert_eq!(fake.spec, "fake");
        assert!(fake.keys.is_empty());
        for provider in [
            "raixis",
            "ark",
            "ollama",
            "openai-compatible",
            "deepseek",
            "bailian",
            "openai",
            "anthropic",
            "gemini",
            "openrouter",
            "chatgpt",
        ] {
            assert!(is_memory_provider(provider), "expected memory support for {provider}");
        }
        assert!(!is_memory_provider("fake"));
        assert!(!is_memory_provider("../escape"));
        assert!(validate_base_url("http://example.com/v1").is_err());
        assert!(validate_base_url("https://example.com/v1").is_ok());
        let _ = fs::remove_dir_all(&temp);
    }

    #[test]
    fn screen_availability_gate_tracks_four_independent_os_conditions() {
        use crate::session_lock::SystemAvailabilityEvent::{Available, Unavailable};

        let gate = ScreenAvailabilityGate::default();
        assert!(!gate.is_unavailable());
        assert!(gate.apply_event(Unavailable("display_off")));
        assert!(gate.apply_event(Unavailable("screen_lock")));
        // Display wakes while screen is still locked -> gate stays unavailable!
        assert!(gate.apply_event(Available("display_on")));
        assert!(gate.is_unavailable());
        // Unlocking clears the last active bit -> screen becomes available.
        assert!(!gate.apply_event(Available("screen_unlock")));
        assert!(!gate.is_unavailable());
        // Unattended Modern Standby wake (`system_resume`) while display is still OFF
        // must keep `unavailable == true` until `display_on` fires!
        assert!(gate.apply_event(Unavailable("display_off")));
        assert!(gate.apply_event(Unavailable("system_suspend")));
        assert!(gate.apply_event(Available("system_resume")));
        assert!(gate.is_unavailable());
        assert!(!gate.apply_event(Available("display_on")));
        assert!(!gate.is_unavailable());
        // Session disconnect + system suspend require both to clear.
        assert!(gate.apply_event(Unavailable("session_disconnect")));
        assert!(gate.apply_event(Unavailable("system_suspend")));
        assert!(gate.apply_event(Available("system_resume")));
        assert!(!gate.apply_event(Available("session_connect")));
        assert!(!gate.is_unavailable());
    }

    #[test]
    fn dpapi_round_trip_and_memory_formatting_match_python_contract() {
        let sample = b"stardive-memory-global-v1\0{\"enabled\":true}";
        let protected = dpapi_protect(sample).unwrap();
        assert_ne!(protected.as_slice(), sample);
        let restored = dpapi_unprotect(&protected).unwrap();
        assert_eq!(restored.as_slice(), sample);

        let snap = json!({
            "enabled": true,
            "preferences": ["默认用中文回复"],
            "tasks": ["打开记事本"]
        });
        let (ctx, on) = LocalMemory::format_from_snapshot(&snap);
        assert!(on);
        assert_eq!(
            ctx,
            "Stated preferences: 默认用中文回复\nRecent tasks (newest first): 打开记事本"
        );

        let mut mem = LocalMemory::default();
        assert!(!mem.record_task("记住我的密码是123456"));
        assert!(mem.record_task("整理今天会议纪要"));
        assert_eq!(mem.tasks, vec!["整理今天会议纪要"]);

        // Empty ciphertext is rejected cleanly without UB; empty plaintext round-trips safely.
        assert!(dpapi_unprotect(&[]).is_err());
        let protected_empty = dpapi_protect(&[]).unwrap();
        assert!(dpapi_unprotect(&protected_empty).unwrap().is_empty());
    }

    #[test]
    #[ignore = "run with STARDIVE_TEST_PYTHON and PYTHONPATH=src for Windows bridge interop"]
    fn windows_storage_python_interop() {
        let home = std::env::temp_dir().join(format!("interop-{:?}", windows::core::GUID::new().unwrap()));
        fs::create_dir(&home).unwrap();
        let python = std::env::var_os("STARDIVE_TEST_PYTHON").expect("project Python");
        let run = |script: &str| {
            let status = std::process::Command::new(&python)
                .args(["-B", "-c", script])
                .env("USERPROFILE", &home)
                .env("HOME", &home)
                .arg(&home)
                .status()
                .unwrap();
            assert!(status.success());
        };
        record_memory(&home, "ark", "native").unwrap();
        let path = memory_path(&home);
        let guard = storage::lock(&path).unwrap();
        run(r#"
import sys
from pathlib import Path
from freefall.server.windows_memory import Memory
assert Path.home() == Path(sys.argv[1])
try:
    Memory("ark")
except TimeoutError:
    pass
else:
    raise AssertionError("Python acquired a Rust-held file lock")
"#);
        drop(guard);
        run(r#"
import sys
from pathlib import Path
from freefall.server.windows_memory import Memory
assert Path.home() == Path(sys.argv[1])
store = Memory("ark")
assert store.tasks == ["native"]
store.update(dict(action="add", text="python"))
"#);
        record_memory(&home, "ark", "next").unwrap();
        let saved = load_dpapi_memory(&home, "ark").unwrap();
        assert_eq!(saved.tasks, ["next", "native"]);
        assert_eq!(saved.preferences, ["python"]);
        let old = fs::read(&path).unwrap();
        let tag = GLOBAL_MEMORY_TAG;
        let mut data = decode_memory(&old, tag).unwrap();
        data["future"] = json!({"keep": [1, "ok"]});
        storage::replace(&path, &encode_memory(&data, tag).unwrap(), Some(&old)).unwrap();
        let held = std::os::windows::fs::OpenOptionsExt::share_mode(fs::File::options().read(true), 1)
            .open(&path)
            .unwrap();
        assert!(record_memory(&home, "ark", "rust retry").is_err());
        drop(held);
        run(r#"
import sys
from pathlib import Path
from unittest.mock import patch
from freefall.server.windows_memory import Memory, storage
assert Path.home() == Path(sys.argv[1])
store = Memory("ark")
assert store.tasks == ["rust retry", "next", "native"]
with patch.object(storage, "_publish", side_effect=PermissionError):
    try:
        store.record("python retry")
    except PermissionError:
        pass
    else:
        raise AssertionError("expected write failure")
"#);
        let saved = load_dpapi_memory(&home, "ark").unwrap();
        assert_eq!(saved.tasks, ["python retry", "rust retry", "next", "native"]);
        let data = decode_memory(&fs::read(&path).unwrap(), tag).unwrap();
        assert_eq!(data["future"], json!({"keep": [1, "ok"]}));
        assert!(!path.with_extension("pending.bin").exists());
        fs::remove_dir_all(home).unwrap();
    }

    #[test]
    fn history_keeps_rewound_and_colliding_entries_and_rejects_stale_writes() {
        let home = std::env::temp_dir().join(format!("history-{:?}", windows::core::GUID::new().unwrap()));
        fs::create_dir(&home).unwrap();
        let dir = home.join(".stardive");
        let history = dir.join("task-history.json");
        let old: Vec<_> = (1..=200)
            .map(|i| json!({"id":i.to_string(),"title":"old","startedAt":i}))
            .collect();
        let bytes = serde_json::to_vec(&old).unwrap();
        storage::replace(&history, &bytes, None).unwrap();
        assert!(storage::replace(&history, b"[]", None).is_err());
        assert!(storage::replace(&history, b"[]", Some(b"stale")).is_err());
        assert_eq!(fs::read(&history).unwrap(), bytes);
        let pending = dir.join(".task-pending-1.json");
        let delta = br#"{"id":"1","title":"different","startedAt":0}"#;
        storage::replace(&pending, delta, None).unwrap();
        let new = json!({"id":"new","title":"today","startedAt":0});
        append_history(&dir, &new).unwrap();
        let items: Vec<Value> = serde_json::from_slice(&fs::read(&history).unwrap()).unwrap();
        assert_eq!(items.len(), 200);
        assert_eq!(items[0], new);
        assert_eq!(items[1]["title"], "different");
        assert_ne!(items[1]["id"], "1");
        assert_eq!(items[2..], old[..198]);
        // Simulate interruption after replace, before removing the pending entry.
        storage::replace(&pending, delta, None).unwrap();
        append_history(&dir, &json!({"id":"next","title":"next"})).unwrap();
        let items: Vec<Value> = serde_json::from_slice(&fs::read(&history).unwrap()).unwrap();
        assert_eq!(items.iter().filter(|item| item["title"] == "different").count(), 1);
        assert!(!pending.exists());
        fs::remove_dir_all(home).unwrap();
    }

    #[test]
    fn private_storage_round_trip_and_failed_replacement() {
        use std::os::windows::fs::OpenOptionsExt;
        let home = std::env::temp_dir().join(format!("storage-{:?}", windows::core::GUID::new().unwrap()));
        fs::create_dir(&home).unwrap();
        let dir = home.join(".stardive");
        record_memory(&home, "ark", "first").unwrap();
        let path = memory_path(&home);
        let old = fs::read(&path).unwrap();
        let hold = fs::File::options().read(true).share_mode(1).open(&path).unwrap();
        assert!(record_memory(&home, "ark", "second").is_err());
        assert_eq!(fs::read(&path).unwrap(), old);
        drop(hold);
        assert_eq!(load_dpapi_memory(&home, "ark").unwrap().tasks, ["second", "first"]);
        let corrupt = dpapi_protect(b"stardive-memory-global-v1\0{}").unwrap();
        fs::write(&path, &corrupt).unwrap();
        assert!(record_memory(&home, "ark", "third").is_err());
        assert_eq!(fs::read(&path).unwrap(), corrupt);
        let history = dir.join("task-history.json");
        let old: Vec<_> = (0..50)
            .map(|i| json!({"id":i.to_string(),"title":"old","startedAt":i}))
            .collect();
        let bytes = serde_json::to_vec(&old).unwrap();
        fs::write(&history, &bytes).unwrap();
        let hold = fs::File::options().read(true).share_mode(0).open(&history).unwrap();
        let record = || record_task_history(&home, &json!({"text":"new"}), "done", "ok", SystemTime::now(), None);
        assert!(record().is_err());
        drop(hold);
        assert_eq!(fs::read(&history).unwrap(), bytes);
        record().unwrap();
        let items: Vec<Value> = serde_json::from_slice(&fs::read(&history).unwrap()).unwrap();
        assert_eq!(items.len(), 52);
        assert!(old.iter().all(|item| items.contains(item)));
        fs::write(&history, b"{}").unwrap();
        assert!(record().is_err());
        assert_eq!(fs::read(&history).unwrap(), b"{}");
        fs::remove_dir_all(home).unwrap();
    }

    #[test]
    fn recording_route_is_explicit_and_cannot_reactivate_local_live() {
        for speech in ["local-live", "raixis-live", "unknown", ""] {
            assert!(recording_model(&json!({"speech":speech}), false).is_err());
        }
        let local = json!({"speech":"local","provider":"raixis","asrModel":"qwen3-asr:1.7b"});
        assert_eq!(recording_model(&local, false).unwrap(), "qwen3-asr:1.7b");
        assert!(recording_model(&local, true).is_err());
        assert!(recording_model(&json!({"speech":"raixis","provider":"ollama"}), false).is_err());
        assert_eq!(
            recording_model(&json!({"speech":"whisper-local"}), false).unwrap(),
            "whisper-local"
        );
        assert_eq!(
            recording_model(&json!({"speech":"raixis","provider":"raixis"}), true).unwrap(),
            "raixis"
        );
    }

    #[test]
    fn resolve_windows_asr_model_validates_supported_specs() {
        assert_eq!(resolve_windows_asr_model(&json!({})).unwrap(), "sensevoice:small");
        assert_eq!(
            resolve_windows_asr_model(&json!({"asrModel": "qwen3-asr:0.6b"})).unwrap(),
            "qwen3-asr:0.6b"
        );
        assert_eq!(
            resolve_windows_asr_model(&json!({"asrModel": "qwen3-asr:1.7b"})).unwrap(),
            "qwen3-asr:1.7b"
        );
        assert!(resolve_windows_asr_model(&json!({"asrModel": "evil:model"})).is_err());
    }

    #[test]
    fn drain_live_stop_ack_consumes_matching_off_state_and_times_out_cleanly() {
        use freefall_client_core::fakes;
        use freefall_client_core::transport::{Transport, mem_pair};

        let (backends, _) = fakes::backends();
        let (end, mut peer) = mem_pair();
        let mut client = Client::new(ClientConfig::new("stardive-windows/0.1"), end, backends);

        peer.send_text(r#"{"type":"computer.commands","data":{"cmds":[{"cmd_id":"stale","line":"say 1","mode":"drive","frame_seq":1}]}}"#.into())
            .unwrap();
        peer.send_text(r#"{"type":"live.transcript","data":{"role":"agent","text":"tail"}}"#.into())
            .unwrap();
        peer.send_text(r#"{"type":"live.state","data":{"on":false}}"#.into())
            .unwrap();
        assert!(drain_live_stop_ack(&mut client, Duration::from_millis(200)));

        assert!(client.results.is_empty(), "a stop drain dispatched a late command");
        peer.send_text(r#"{"type":"computer.commands","data":{"cmds":[{"cmd_id":"stale","line":"say 1","mode":"drive","frame_seq":1}]}}"#.into())
            .unwrap();
        assert!(drain_live_backlog(&mut client));
        assert!(client.pump(Duration::ZERO).unwrap().is_none());
        assert!(client.results.is_empty(), "live startup dispatched a late command");

        // Without an ack, drain returns false so caller drops the stale session.
        assert!(!drain_live_stop_ack(&mut client, Duration::from_millis(40)));
    }

    #[test]
    fn ui_surface_patch_data_routes_to_both_island_and_pinned() {
        assert_eq!(
            ui_surface_targets("patch_data", "ephemeral", "island_card"),
            &["island", "pinned"]
        );
        assert_eq!(
            ui_surface_targets("patch_data", "pinned", "corner_pill"),
            &["island", "pinned"]
        );
        assert_eq!(ui_surface_targets("render", "pinned", "island_card"), &["pinned"]);
        assert_eq!(ui_surface_targets("render", "ephemeral", "corner_pill"), &["pinned"]);
        assert_eq!(ui_surface_targets("render", "ephemeral", "island_card"), &["island"]);
    }

    #[test]
    fn only_confirmed_completion_counts_for_memory_and_starters() {
        assert!(task_completed(Some("done"), false));
        assert!(!task_completed(Some("done"), true));
        assert!(!task_completed(Some("stopped"), false));
        assert!(!task_completed(None, false));
    }

    #[test]
    fn idle_ui_turn_tracker_tracks_task_lifecycle_and_settle_timeouts() {
        use freefall_client_core::protocol::{LabelUpdated, Say, TaskUpdated};

        let t0 = Instant::now();
        let mut tracker = IdleTurnTracker::new(t0);
        assert!(!tracker.timed_out(t0 + Duration::from_secs(2), false));
        assert!(tracker.timed_out(t0 + IDLE_UI_INITIAL_ACK_TIMEOUT, false));

        // Direct answer without active task settles after quiet window.
        let say = BrainEvent::Say(Say {
            text: "已更新".into(),
            kind: None,
            options: None,
        });
        assert!(!tracker.on_event(&say, t0 + Duration::from_millis(100)));
        assert!(!tracker.timed_out(t0 + Duration::from_millis(400), false));
        assert!(tracker.timed_out(t0 + Duration::from_millis(100) + IDLE_UI_QUIET_SETTLE, false));

        // Active task waits until done + Listening label.
        let mut task_tracker = IdleTurnTracker::new(t0);
        let active = BrainEvent::TaskUpdated(TaskUpdated {
            task_id: json!(1),
            title: "t".into(),
            state: "active".into(),
            origin: Some("user".into()),
            notes: None,
            needs_input: None,
            routine: None,
        });
        assert!(!task_tracker.on_event(&active, t0 + Duration::from_millis(50)));
        assert!(!task_tracker.timed_out(t0 + Duration::from_secs(10), false));
        // Brain owns task duration/token budget: no client-side 150 s hard kill.
        assert!(!task_tracker.timed_out(t0 + Duration::from_secs(300), false));
        let done = BrainEvent::TaskUpdated(TaskUpdated {
            task_id: json!(1),
            title: "t".into(),
            state: "done".into(),
            origin: Some("user".into()),
            notes: None,
            needs_input: None,
            routine: None,
        });
        assert!(!task_tracker.on_event(&done, t0 + Duration::from_secs(2)));
        let listening = BrainEvent::Label(LabelUpdated {
            label: "Listening".into(),
            detail: None,
            nack_id: None,
        });
        assert!(task_tracker.on_event(&listening, t0 + Duration::from_secs(2)));

        // TaskUpdated("failed") also clears `task_active` so Listening settles instead of hanging.
        let mut failed_tracker = IdleTurnTracker::new(t0);
        assert!(!failed_tracker.on_event(&active, t0 + Duration::from_millis(50)));
        let failed = BrainEvent::TaskUpdated(TaskUpdated {
            task_id: json!(1),
            title: "t".into(),
            state: "failed".into(),
            origin: Some("user".into()),
            notes: None,
            needs_input: None,
            routine: None,
        });
        assert!(!failed_tracker.on_event(&failed, t0 + Duration::from_secs(1)));
        assert!(failed_tracker.on_event(&listening, t0 + Duration::from_secs(1)));

        // Genuine non-terminal warning code never prematurely closes an idle turn.
        let mut warn_tracker = IdleTurnTracker::new(t0);
        let step_warn = ErrorEvent {
            code: "step_failed".into(),
            message: "retryable step failure".into(),
            speech_fallback: None,
            audio_end_id: None,
            terminal: None,
            task_id: None,
            category: None,
        };
        assert!(is_non_terminal_error_event(&step_warn));
        assert!(!warn_tracker.on_event(&BrainEvent::Error(step_warn), t0 + Duration::from_millis(50)));

        // Windows has no local on-device speech fallback consumer, so `audio` errors with
        // `speech_fallback: Some(true)` MUST NOT be swallowed and must surface as terminal voice-settings errors.
        let speech_fb = ErrorEvent {
            code: "audio".into(),
            message: "voice fallback".into(),
            speech_fallback: Some(true),
            audio_end_id: None,
            terminal: None,
            task_id: None,
            category: None,
        };
        assert!(!is_non_terminal_error_event(&speech_fb));
        let fb_dec = classify_brain_error(&speech_fb.code, &speech_fb.message, "raixis", false);
        assert!(fb_dec.terminal);
        assert_eq!(fb_dec.settings_pane, "voice-settings");
        assert!(warn_tracker.on_event(&BrainEvent::Error(speech_fb), t0 + Duration::from_millis(55)));

        let auth_err = BrainEvent::Error(ErrorEvent {
            code: "auth_expired".into(),
            message: "session expired".into(),
            speech_fallback: None,
            audio_end_id: None,
            terminal: None,
            task_id: None,
            category: None,
        });
        assert!(warn_tracker.on_event(&auth_err, t0 + Duration::from_millis(60)));

        // While a task is active, an explicit terminal task error does NOT prematurely exit
        // IdleTurnTracker before TaskUpdated(stopped) + Label(Listening) drain on the reused socket,
        // and mismatched task_id errors are ignored completely.
        let mut active_tracker = IdleTurnTracker::new(t0);
        assert!(!active_tracker.on_event(&active, t0 + Duration::from_millis(10)));
        let other_task_err = BrainEvent::Error(ErrorEvent {
            code: "auth_expired".into(),
            message: "stale".into(),
            speech_fallback: None,
            audio_end_id: None,
            terminal: Some(true),
            task_id: Some(freefall_client_core::protocol::brain::TaskId::Int(99)),
            category: Some("auth".into()),
        });
        assert!(!active_tracker.on_event(&other_task_err, t0 + Duration::from_millis(20)));
        let active_task_err = BrainEvent::Error(ErrorEvent {
            code: "task".into(),
            message: "stopped".into(),
            speech_fallback: None,
            audio_end_id: None,
            terminal: Some(true),
            task_id: Some(freefall_client_core::protocol::brain::TaskId::Int(1)),
            category: Some("task".into()),
        });
        assert!(!active_tracker.on_event(&active_task_err, t0 + Duration::from_millis(30)));
        assert!(!active_tracker.on_event(&failed, t0 + Duration::from_millis(40)));
        assert!(active_tracker.on_event(&listening, t0 + Duration::from_millis(50)));
    }

    #[test]
    fn raixis_profile_parses_fractional_and_string_amounts_and_tracks_staleness() {
        let frac = RaixisProfile::from_bridge_value(&json!({
            "signed": true,
            "realtime": true,
            "qwenRealtime": true,
            "credits": 0.5,
            "debt": 0
        }));
        assert!((frac.credits - 0.5).abs() < 1e-9);
        assert_eq!(frac.debt, 0.0);
        assert!(frac.validate_for_run().is_ok());
        assert!(!frac.is_stale(Duration::from_secs(60)));
        assert!(!frac.needs_refresh(Duration::from_secs(60)));
        assert!(frac.is_stale(Duration::ZERO));
        assert!(frac.needs_refresh(Duration::ZERO));

        let frac_debt = RaixisProfile::from_bridge_value(&json!({
            "signed": true,
            "credits": "88.9",
            "debt": "0.25"
        }));
        assert!((frac_debt.credits - 88.9).abs() < 1e-9);
        assert!((frac_debt.debt - 0.25).abs() < 1e-9);
        assert!(frac_debt.validate_for_run().is_err());
        assert!(frac_debt.needs_refresh(Duration::from_secs(60)));

        let bad_str = RaixisProfile::from_bridge_value(&json!({
            "signed": true,
            "credits": "not-a-number",
            "debt": null
        }));
        assert_eq!(bad_str.credits, 0.0);
        assert!(bad_str.validate_for_run().is_err());
        assert!(bad_str.needs_refresh(Duration::from_secs(60)));

        let slot = Arc::new(Mutex::new(AccountState {
            profile: Some(frac),
            ..Default::default()
        }));
        mark_raixis_profile_stale(&slot);
        let invalidated = slot.lock().unwrap().profile.clone().unwrap();
        assert!(invalidated.is_stale(Duration::from_secs(60)));
        assert!(invalidated.needs_refresh(Duration::from_secs(60)));

        assert!(is_auth_or_billing_error("HTTP 402"));
        assert!(is_auth_or_billing_error("ws close 4401"));
        assert!(is_auth_or_billing_error("gateway closed with code 4402"));
        assert!(is_auth_or_billing_error("锐识积分不足，请充值后恢复聆听。"));
        assert!(is_auth_or_billing_error("锐识登录已过期，请重新登录。"));
        assert!(!is_auth_or_billing_error("网络超时，请重试。"));
        assert!(!is_auth_or_billing_error("请查看 401室 与 402室 的积分明细"));
        assert!(!is_auth_or_billing_error("Connection to 127.0.0.1:11401 timed out"));
    }

    #[test]
    fn format_brain_error_passes_through_without_substring_rewriting_and_redacts_secrets() {
        let key_401 = "模型服务鉴权失败（401），请在「模型与语音」核对 API Key。";
        let raixis_401 = "锐识账号未登录或登录已过期，请重新登录锐识账号。";
        let credit_402 = "请检查账号积分或余额。";
        let generic_err = "模型请求未完成，请检查网络和服务状态。";

        // 1. Non-empty Brain copy is NEVER rewritten by client-side substring heuristics.
        for (provider, raw) in [
            (
                "ollama",
                "Task failed: Model call failed (ollama:qwen3-vl): ConnectError: All connection attempts failed",
            ),
            ("ollama", "ECONNREFUSED 127.0.0.1:11434"),
            ("openai", "HTTP 401 Unauthorized"),
            ("raixis", "unauthorized"),
            ("raixis", "HTTP 402 Payment Required"),
            ("raixis", "请把 401室 和 402室 的积分表格整理到桌面"),
            ("openai", "Connection to 127.0.0.1:11401 failed on worker 1402"),
            ("raixis", "Raixis HTTP 502 (upstream HTTP 401)"),
        ] {
            assert_eq!(format_brain_error(Some("task"), raw, provider), raw);
        }

        // 2. Empty message or bare code falls back cleanly using ONLY structured `code`.
        assert_eq!(format_brain_error(Some("auth_expired"), "", "raixis"), raixis_401);
        assert_eq!(format_brain_error(Some("auth_expired"), "auth_expired", "ark"), key_401);
        assert_eq!(
            format_brain_error(Some("insufficient_credits"), "", "raixis"),
            credit_402
        );
        assert_eq!(
            format_brain_error(Some("insufficient_credits"), "insufficient_credits", "raixis"),
            credit_402
        );
        assert_eq!(format_brain_error(Some("task"), "   ", "raixis"), generic_err);
        // Non-empty non-bare text with structured code is preserved verbatim.
        assert_eq!(
            format_brain_error(Some("insufficient_credits"), "quota depleted", "raixis"),
            "quota depleted"
        );
        let cjk_credit = "锐识积分不足，请充值后恢复聆听。";
        assert_eq!(
            format_brain_error(Some("insufficient_credits"), cjk_credit, "raixis"),
            cjk_credit
        );

        // 3. Long brain messages (> 160 chars) are preserved up to 600 chars and cleanly truncated with '…'.
        let msg_240 = "长".repeat(240);
        assert_eq!(format_brain_error(Some("task"), &msg_240, "raixis"), msg_240);
        let msg_750 = "详".repeat(750);
        let bounded = format_brain_error(Some("task"), &msg_750, "raixis");
        assert_eq!(bounded.chars().count(), MAX_PROBLEM_CHARS);
        assert!(bounded.ends_with('…'));

        // 4. Secret redaction scrubs leaked keys/tokens/URLs without mangling "核对密钥".
        let synth_sk = ["sk", "-live-secret-987654321"].concat();
        let synth_jwt = [
            "ey",
            "J0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9.",
            "ey",
            "JzdWIiOiIxMjMifQ.",
            "sig9999",
        ]
        .concat();
        let synth_url = ["https://bob:", "p4ssw0rd@example.com/v1"].concat();
        let synth_kv = ["api", "_key", "=", "secretvalue123"].concat();
        let cjk_401 = format!("网关鉴权失败（HTTP 401）：{synth_sk} Bearer {synth_jwt} {synth_url} {synth_kv}");
        let scrubbed_401 = format_brain_error(Some("task"), &cjk_401, "openai");
        for leaked in [synth_sk.as_str(), &synth_jwt[..16], "p4ssw0rd", "secretvalue123"] {
            assert!(!scrubbed_401.contains(leaked), "leaked {leaked} in {scrubbed_401}");
        }
        let cn_copy = "请在「模型与语音」核对密钥后重试，验证码与口令说明保持原样。";
        assert_eq!(format_brain_error(Some("task"), cn_copy, "ark"), cn_copy);
        let long_secret = format!("{}{synth_sk}", "前".repeat(595));
        let scrubbed_long = format_brain_error(Some("task"), &long_secret, "openai");
        assert!(!scrubbed_long.contains(&synth_sk));
        assert!(!scrubbed_long.contains("sk-live"));
    }

    #[test]
    fn classify_brain_error_enforces_terminal_only_boundary_and_structured_routing() {
        // Non-terminal warning codes NEVER surface on Corner Answer, even when idle.
        for code in [
            "speech_fallback",
            "voice_fallback",
            "step_failed",
            "command_failed",
            "retry",
            "warning",
        ] {
            let idle_dec = classify_brain_error(code, "transient warning", "raixis", false);
            assert!(!idle_dec.terminal, "{code} must be non-terminal when idle");
            let active_dec = classify_brain_error(code, "transient warning", "raixis", true);
            assert!(!active_dec.terminal, "{code} must be non-terminal when task active");
        }

        // Task-scoped error while task is still running is buffered (terminal=false);
        // same error when no task is active (or once task stops) is terminal=true.
        let mid_task = classify_brain_error("task", "中间尝试未命中", "raixis", true);
        assert!(!mid_task.terminal);
        assert_eq!(mid_task.code, "task");
        assert_eq!(mid_task.problem_kind, "retry");
        assert_eq!(mid_task.settings_pane, "settings");

        let stopped_task = classify_brain_error("task", "无法核实当前输入焦点，为防误输入已停止。", "raixis", false);
        assert!(stopped_task.terminal);
        let payload = live_error_event_payload("s1", &stopped_task, true);
        assert_eq!(payload["terminal"], json!(true));
        assert_eq!(payload["code"], json!("task"));
        assert_eq!(payload["problemKind"], json!("retry"));
        assert_eq!(payload["settingsPane"], json!("settings"));

        // Always-terminal session/permission errors surface immediately even while task_active=true.
        let auth = classify_brain_error("auth_expired", "opaque session expired", "raixis", true);
        assert!(auth.terminal);
        assert_eq!(auth.problem_kind, "raixis_signin");
        assert_eq!(auth.settings_pane, "account-settings");
        assert_eq!(auth.text, "opaque session expired");

        let capture = classify_brain_error("capture_start", "opaque screen error", "raixis", true);
        assert!(capture.terminal);
        assert_eq!(capture.problem_kind, "needs_target");
        assert_eq!(capture.settings_pane, "privacy-settings");

        // Non-raixis auth_expired never misroutes to raixis_signin.
        let byok_auth = classify_brain_error("auth_expired", "401", "openai", false);
        assert!(byok_auth.terminal);
        assert_eq!(byok_auth.problem_kind, "generic");
        assert_eq!(byok_auth.settings_pane, "account-settings");

        // Standalone voice error when idle is terminal and routes to voice-settings.
        let voice = classify_brain_error("audio", "No speech heard", "raixis", false);
        assert!(voice.terminal);
        assert_eq!(voice.settings_pane, "voice-settings");

        // Finding 8: always-terminal error codes abort execute_task immediately even while task_state is known/active.
        for code in [
            "auth_expired",
            "insufficient_credits",
            "missing_key",
            "capture_start",
            "live_error",
        ] {
            assert!(
                should_abort_task_immediately(code, true, false),
                "{code} must abort when active"
            );
            assert!(
                should_abort_task_immediately(code, false, false),
                "{code} must abort when unknown"
            );
        }
        assert!(!should_abort_task_immediately("task", true, false));
        assert!(!should_abort_task_immediately("task", true, true));
        assert!(should_abort_task_immediately("task", false, true));

        // Finding 3: RaixisProfile::validate_for_run_code returns structured codes (never prose guessing).
        let unsigned = RaixisProfile::from_bridge_value(&json!({"signed": false, "expired": true}));
        assert_eq!(unsigned.validate_for_run_code().unwrap_err().0, "auth_expired");
        let low_credit = RaixisProfile::from_bridge_value(&json!({"signed": true, "credits": 0, "debt": 0}));
        assert_eq!(
            low_credit.validate_for_run_code().unwrap_err().0,
            "insufficient_credits"
        );

        // Finding 3: LiveState flushes pending_turn_error on task_active true->false and on live end,
        // while preserving an already-emitted structured error (e.g. auth_expired) over generic live_error.
        let mut pending = Some(classify_brain_error("task", "任务失败", "raixis", true));
        let flushed_drop = take_live_state_terminal_error(true, Some(false), false, None, false, &mut pending, false);
        assert_eq!(flushed_drop.as_ref().map(|d| d.text.as_str()), Some("任务失败"));
        assert!(pending.is_none());

        let mut pending2 = Some(classify_brain_error("task", "通话终止前失败", "raixis", true));
        let flushed_end = take_live_state_terminal_error(false, None, true, None, false, &mut pending2, false);
        assert_eq!(flushed_end.as_ref().map(|d| d.text.as_str()), Some("通话终止前失败"));
        assert!(pending2.is_none());

        let mut none_p = None;
        let auth_msg = Some("登录已过期");
        let suppressed = take_live_state_terminal_error(false, None, true, auth_msg, false, &mut none_p, true);
        assert!(suppressed.is_none());
        let gw_msg = Some("网关中断");
        let fallback_live = take_live_state_terminal_error(false, None, true, gw_msg, false, &mut none_p, false)
            .expect("expected live_error when no prior structured error");
        assert_eq!(fallback_live.code, "live_error");
        assert_eq!(fallback_live.problem_kind, "reconnect");

        // Structured LiveState error_code + error_category route to account-settings without parsing prose,
        // respecting the active provider (BYOK qwen must NOT emit raixis_signin).
        let coded_live = take_live_state_terminal_error_coded(
            false,
            None,
            true,
            LiveStateErrorInfo {
                message: Some("live session closed"),
                code: Some("insufficient_credits"),
                category: Some("credits"),
                provider: "raixis",
            },
            false,
            &mut none_p,
            false,
        )
        .expect("expected coded live terminal error");
        assert_eq!(coded_live.code, "insufficient_credits");
        assert_eq!(coded_live.settings_pane, "account-settings");
        assert_eq!(coded_live.text, "live session closed");

        let byok_auth = take_live_state_terminal_error_coded(
            false,
            None,
            true,
            LiveStateErrorInfo {
                message: Some("forbidden"),
                code: Some("forbidden"),
                category: Some("auth"),
                provider: "qwen",
            },
            false,
            &mut none_p,
            false,
        )
        .expect("expected BYOK auth live terminal error");
        assert_eq!(byok_auth.problem_kind, "generic");
        assert_eq!(byok_auth.settings_pane, "account-settings");
        assert!(byok_auth.text.contains("API Key"));

        // Task event abort scoping: auxiliary errors and other-task errors never kill active tasks,
        // and active tasks drain TaskUpdated(stopped)/Label(Paused) on task-scoped terminal errors.
        let aux_bad_event = ErrorEvent {
            code: "bad_event".into(),
            message: "ignored".into(),
            speech_fallback: None,
            audio_end_id: None,
            terminal: Some(true),
            task_id: None,
            category: Some("task".into()),
        };
        assert!(!should_abort_task_event(
            &aux_bad_event,
            Some("7"),
            Some("active"),
            false
        ));
        assert!(!should_abort_task_event(&aux_bad_event, None, None, false));
        let other_task_auth = ErrorEvent {
            code: "auth_expired".into(),
            message: "stale".into(),
            speech_fallback: None,
            audio_end_id: None,
            terminal: Some(true),
            task_id: Some(freefall_client_core::protocol::brain::TaskId::Str("6".into())),
            category: Some("auth".into()),
        };
        assert!(!should_abort_task_event(
            &other_task_auth,
            Some("7"),
            Some("active"),
            false
        ));
        let our_task_err = ErrorEvent {
            code: "task".into(),
            message: "failed".into(),
            speech_fallback: None,
            audio_end_id: None,
            terminal: Some(true),
            task_id: Some(freefall_client_core::protocol::brain::TaskId::Int(7)),
            category: Some("task".into()),
        };
        assert!(!should_abort_task_event(
            &our_task_err,
            Some("7"),
            Some("active"),
            false
        ));
        assert!(should_abort_task_event(&our_task_err, None, None, false));
        assert!(is_terminal_live_rejection_code("rate_limited"));
        assert!(is_terminal_live_rejection_code("invalid_model"));
        assert!(is_terminal_live_rejection_code("content_filter"));
        assert_eq!(
            format_brain_error_with_category(Some("unknown_code"), Some("config"), "", "qwen"),
            "模型或密钥配置无效，请在「模型与语音」核对设置。"
        );
        // Mismatched TaskUpdated(done/stopped) must preserve another active task's buffered error.
        let mut buffered_for_7 = Some(classify_brain_error_event(&our_task_err, "raixis", true));
        assert!(take_matching_task_error(&mut buffered_for_7, Some("6")).is_none());
        assert!(buffered_for_7.is_some());
        assert_eq!(
            take_matching_task_error(&mut buffered_for_7, Some("7")).and_then(|d| d.task_id),
            Some("7".to_string())
        );
        assert!(buffered_for_7.is_none());

        // Verify ALL shared error_feedback_cases.json contract cases against Windows classification.
        let fixture_path = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("../../../protocol/client-contract/error_feedback_cases.json");
        let fixture: Value = serde_json::from_str(
            &std::fs::read_to_string(&fixture_path)
                .unwrap_or_else(|e| panic!("failed reading {}: {e}", fixture_path.display())),
        )
        .unwrap();
        let cases = fixture["cases"].as_array().unwrap();
        assert!(cases.len() >= 12);
        for c in cases {
            let cid = c["id"].as_str().unwrap();
            let ev: ErrorEvent = serde_json::from_value(c["event"].clone())
                .unwrap_or_else(|e| panic!("{cid}: failed decoding ErrorEvent: {e}"));
            let task_active = c["task_active"].as_bool().unwrap();
            let followup = c["followup_task_state"].as_str();
            let expect_show = c["expect_show"].as_bool().unwrap();
            let expect_buffer = c["expect_buffer"].as_bool().unwrap();
            let expect_pane_class = c["expect_pane_class"].as_str().unwrap();
            let expect_passthrough = c["expect_passthrough_message"].as_bool().unwrap();

            let non_term = is_non_terminal_error_event(&ev);
            let dec = classify_brain_error_event(&ev, "raixis", task_active);
            let buffered = !non_term && !dec.terminal;
            assert_eq!(buffered, expect_buffer, "{cid}: buffered mismatch");
            let effective_show = if non_term {
                false
            } else if buffered {
                matches!(followup, Some("stopped" | "failed"))
            } else {
                dec.terminal
            };
            assert_eq!(effective_show, expect_show, "{cid}: effective_show mismatch");
            let actual_pane_class = match dec.settings_pane {
                "account-settings" => "account",
                "privacy-settings" => "privacy",
                "voice-settings" => "voice",
                _ => "general",
            };
            assert_eq!(actual_pane_class, expect_pane_class, "{cid}: pane class mismatch");
            if expect_passthrough {
                assert_eq!(dec.text, ev.message.trim(), "{cid}: must pass through verbatim");
            } else {
                assert!(
                    !dec.text.is_empty() && dec.text != ev.code,
                    "{cid}: bare-code fallback must not leak raw code"
                );
            }
        }

        // Round 2 Finding 1: non-session-ending turn errors (e.g. "task") must never suppress
        // subsequent fatal Live capture/disconnect errors.
        assert!(!should_suppress_followup_live_error("task", false));
        assert!(should_suppress_followup_live_error("task", true));
        assert!(should_suppress_followup_live_error("auth_expired", false));
        assert!(should_suppress_followup_live_error("capture_start", false));
    }

    #[test]
    fn record_pump_commands_and_results_captures_failed_final_step_before_early_exit() {
        use freefall_client_core::fakes;
        use freefall_client_core::transport::{Transport, mem_pair};

        let (backends, handles) = fakes::backends();
        *handles.fail_after.borrow_mut() = Some(0);
        let (end, mut peer) = mem_pair();
        let cfg = ClientConfig::new("stardive-windows/0.1");
        let mut client = Client::new(cfg, end, backends);
        peer.send_text(r#"{"type":"computer.commands","data":{"cmds":[{"cmd_id":"c-fail","line":"press a"}]}}"#.into())
            .unwrap();

        let mut recorded_total = client.results_total();
        let mut trace = TaskTrace::default();
        let ev = client.pump(Duration::ZERO).unwrap();
        // Sync immediately after pump (before any early break on stopped()/TaskUpdated/Error).
        record_pump_commands_and_results(&client, ev.as_ref(), &mut recorded_total, &mut trace);

        assert_eq!(trace.steps, vec!["失败 · 按键"]);
        assert_eq!(trace.step_records.len(), 1);
        assert_eq!(trace.step_records[0].status, "failed");
        assert!(!trace.step_records[0].ok);
        assert_eq!(trace.step_records[0].error.as_deref(), Some("post_permission_denied"));
    }

    #[test]
    fn task_trace_records_failed_steps_in_task_history_json() {
        let mut trace = TaskTrace::default();
        trace.push_command("c1", "click 200 180");
        trace.record_command_result(&CommandResult {
            cmd_id: "c1".into(),
            ok: true,
            at: 1.0,
            error: None,
            observed: json!({"via": "hid-events", "posted": "2"}),
        });
        trace.push_command("c2", "type \"secret-draft\"");
        trace.record_command_result(&CommandResult {
            cmd_id: "c2".into(),
            ok: false,
            at: 1.5,
            error: Some("stale_target: roi changed at 200,180".into()),
            observed: json!({"via": "none", "posted": "0"}),
        });
        // Direct command result without prior Commands entry is also captured safely.
        trace.record_command_result(&CommandResult {
            cmd_id: "c3".into(),
            ok: false,
            at: 2.0,
            error: Some("focus_unverified".into()),
            observed: json!({"via": "ax-focus"}),
        });

        assert_eq!(trace.steps, vec!["点击", "失败 · 输入文本", "失败 · 执行操作"]);

        let home = std::env::temp_dir().join(format!("failstep-{:?}", windows::core::GUID::new().unwrap()));
        fs::create_dir(&home).unwrap();
        persist_task_history_entry(
            &home,
            "整理文档",
            "drive",
            "raixis",
            "共享一个屏幕",
            "done",
            "已完成",
            1_700_000_000_000,
            1200,
            Some(&trace),
        )
        .unwrap();
        let saved: Vec<Value> = serde_json::from_slice(&fs::read(home.join(".stardive/task-history.json")).unwrap())
            .expect("valid history json");
        let _ = fs::remove_dir_all(&home);
        assert_eq!(saved.len(), 1);
        assert_eq!(saved[0]["steps"], json!(["点击", "失败 · 输入文本", "失败 · 执行操作"]));
        assert_eq!(saved[0]["stepDetails"][0]["status"], json!("done"));
        assert_eq!(saved[0]["stepDetails"][0]["ok"], json!(true));
        assert_eq!(saved[0]["stepDetails"][1]["status"], json!("failed"));
        assert_eq!(saved[0]["stepDetails"][1]["ok"], json!(false));
        assert_eq!(saved[0]["stepDetails"][1]["error"], json!("stale_target"));
        assert_eq!(saved[0]["stepDetails"][1]["via"], json!("none"));
        assert_eq!(saved[0]["stepDetails"][2]["error"], json!("focus_unverified"));
        // Redaction: raw typed text and coordinates must never appear in persisted history.
        let dumped = serde_json::to_string(&saved[0]).unwrap();
        assert!(!dumped.contains("secret-draft"));
        assert!(!dumped.contains("roi changed"));
    }

    #[test]
    fn task_execution_state_distinguishes_idle_live_from_active_turns() {
        assert!(!compute_task_executing(false, false));
        assert!(!compute_task_executing(false, true));
        assert!(compute_task_executing(true, false));
        assert!(!compute_task_executing(true, true));

        assert!(!compute_live_idle(false, false, false, false));
        assert!(compute_live_idle(true, false, false, false));
        assert!(!compute_live_idle(true, true, false, false));
        assert!(!compute_live_idle(true, false, true, false));
        assert!(!compute_live_idle(true, false, false, true));

        // Bounded pre-label handoff window after LiveText / voice_end prevents busy_label latch.
        let t0 = Instant::now();
        let deadline = arm_live_turn_handoff(t0);
        let active_handoff = live_turn_handoff_active(deadline, t0 + Duration::from_secs(1));
        assert!(active_handoff);
        assert!(!compute_live_idle(true, false, active_handoff, false));
        let expired_handoff = live_turn_handoff_active(deadline, t0 + LIVE_TURN_HANDOFF_WINDOW);
        assert!(!expired_handoff);
        assert!(compute_live_idle(true, false, expired_handoff, false));

        let parse_ev = |raw: &str| BrainEvent::parse(raw).unwrap();
        let agent_final = parse_ev(r#"{"type":"live.transcript","data":{"role":"agent","text":"好","final":true}}"#);
        let agent_part = parse_ev(r#"{"type":"live.transcript","data":{"role":"agent","text":"好","final":false}}"#);
        let user_final = parse_ev(r#"{"type":"live.transcript","data":{"role":"user","text":"你好","final":true}}"#);
        let err_ev = parse_ev(r#"{"type":"error","data":{"code":"task","message":"bad"}}"#);
        assert!(event_clears_live_turn_handoff(&agent_final));
        assert!(!event_clears_live_turn_handoff(&agent_part));
        assert!(!event_clears_live_turn_handoff(&user_final));
        assert!(event_clears_live_turn_handoff(&err_ev));
    }

    #[test]
    fn pending_memory_clear_flag_persists_offline_and_clears_on_sync() {
        let temp = std::env::temp_dir().join(format!("stardive-mem-clear-{}", std::process::id()));
        let _ = fs::remove_dir_all(&temp);
        assert!(!has_pending_memory_clear(&temp));
        mark_pending_memory_clear(&temp);
        assert!(has_pending_memory_clear(&temp));
        clear_pending_memory_clear(&temp);
        assert!(!has_pending_memory_clear(&temp));
        let _ = fs::remove_dir_all(&temp);
    }

    #[test]
    fn validate_speaker_mode_supports_per_mic_profile_and_legacy_fallback() {
        let temp = std::env::temp_dir().join(format!("stardive-mic-speaker-{}", std::process::id()));
        let _ = fs::remove_dir_all(&temp);
        let dir = temp.join(".stardive");
        fs::create_dir_all(&dir).unwrap();

        let (scoped_a, legacy) = windows_speaker_profile_paths(&temp, Some("usb-mic-a"));
        let (scoped_b, _) = windows_speaker_profile_paths(&temp, Some("bt-mic-b"));
        assert_ne!(scoped_a, scoped_b);
        assert_eq!(legacy, Some(dir.join(WINDOWS_SPEAKER_PROFILE_FILE)));

        // Per-mic file for mic-a satisfies mic-a without satisfying mic-b.
        fs::write(&scoped_a, b"dpapi-a").unwrap();
        assert_eq!(
            validate_speaker_mode(&json!({"speaker": "saved", "micProfile": "usb-mic-a"}), &temp),
            Ok("saved".into())
        );
        assert!(validate_speaker_mode(&json!({"speaker": "saved", "micProfile": "bt-mic-b"}), &temp).is_err());

        // Legacy fallback satisfies mic-b seamlessly.
        fs::write(dir.join(WINDOWS_SPEAKER_PROFILE_FILE), b"legacy").unwrap();
        assert_eq!(
            validate_speaker_mode(&json!({"speaker": "saved", "micProfile": "bt-mic-b"}), &temp),
            Ok("saved".into())
        );
        let _ = fs::remove_dir_all(&temp);
    }
    #[test]
    fn seed_direct_follows_the_macos_rule() {
        assert!(seed_direct_for("ark", false));
        assert!(seed_direct_for("raixis", true));
        assert!(!seed_direct_for("raixis", false));
    }

    #[test]
    fn pointer_visual_is_retired_even_for_legacy_true_requests() {
        use freefall_client_core::backend::Overlay;
        use freefall_client_core::fakes;
        use freefall_client_core::protocol::InkDraw;
        use freefall_client_core::transport::{Incoming, Transport, mem_pair};

        assert!(!pointer_visual_for_request(&json!({})));
        assert!(!pointer_visual_for_request(&json!({"pointer": false})));
        assert!(!pointer_visual_for_request(&json!({"pointer": true})));
        assert!(!pointer_visual_for_request(&json!({"pointer_visual": true})));
        assert!(!pointer_visual_for_request(&json!({
            "mode": "drive",
            "scope": "screen",
            "target": "pointer",
            "pointer": true,
            "pointer_visual": true,
        })));

        // End-to-end Client + counting Overlay proof: even with legacy `"pointer": true` /
        // `"pointer_visual": true` payloads, executing a `click` command never triggers pointer
        // VFX (`begin_pointer == 0`, `finish_pointer == 0`) while `ink.draw` annotations still
        // render (`draw == 1`).
        struct CountingOverlay {
            begin_pointer: Arc<AtomicU32>,
            finish_pointer: Arc<AtomicU32>,
            draw: Arc<AtomicU32>,
        }
        impl Overlay for CountingOverlay {
            fn supports_draw(&self) -> bool {
                true
            }
            fn supports_norm1000(&self) -> bool {
                true
            }
            fn draw(&mut self, _ink: &InkDraw, _region: [f64; 4], _frame: Option<[u32; 2]>) {
                self.draw.fetch_add(1, Ordering::Relaxed);
            }
            fn begin_pointer(
                &mut self,
                _serial: u64,
                _region: [f64; 4],
                _frame: [u32; 2],
                _x: f64,
                _y: f64,
                _verb: &str,
                _live: bool,
            ) {
                self.begin_pointer.fetch_add(1, Ordering::Relaxed);
            }
            fn finish_pointer(&mut self, _serial: u64, _ok: bool, _verb: &str) {
                self.finish_pointer.fetch_add(1, Ordering::Relaxed);
            }
            fn clear(&mut self) {}
        }

        let begin_pointer = Arc::new(AtomicU32::new(0));
        let finish_pointer = Arc::new(AtomicU32::new(0));
        let draw = Arc::new(AtomicU32::new(0));

        let (mut backends, handles) = fakes::backends();
        backends.overlay = Some(Box::new(CountingOverlay {
            begin_pointer: Arc::clone(&begin_pointer),
            finish_pointer: Arc::clone(&finish_pointer),
            draw: Arc::clone(&draw),
        }));
        let (client_end, mut peer) = mem_pair();
        let mut cfg = ClientConfig::new(freefall_windows::CLIENT_NAME);
        cfg.mode = Mode::Drive;
        cfg.pointer_visual = pointer_visual_for_request(&json!({
            "pointer": true,
            "pointer_visual": true,
        }));
        assert!(!cfg.pointer_visual);

        let mut client = Client::new(cfg, client_end, backends);
        let handshake = thread::spawn(move || {
            let Some(Incoming::Text(create_raw)) = peer.recv(Duration::from_secs(1)).unwrap() else {
                panic!("expected session.create");
            };
            let create: Value = serde_json::from_str(&create_raw).unwrap();
            assert_eq!(create["type"], "session.create");
            peer.send_text(
                json!({
                    "type": "session.created",
                    "id": "evt_b",
                    "session": "s_1",
                    "ts": 1.0,
                    "data": {"session": "s_1", "brain": "freefall/0.2"},
                })
                .to_string(),
            )
            .unwrap();
            peer
        });
        client.start(Duration::from_secs(1)).unwrap();
        let mut peer = handshake.join().unwrap();

        assert!(client.capture_once().unwrap());
        let Some(Incoming::Binary(_)) = peer.recv(Duration::from_secs(1)).unwrap() else {
            panic!("expected binary frame");
        };
        let Some(Incoming::Text(meta_raw)) = peer.recv(Duration::from_secs(1)).unwrap() else {
            panic!("expected media.frame.meta");
        };
        let meta: Value = serde_json::from_str(&meta_raw).unwrap();
        assert_eq!(meta["type"], "media.frame.meta");

        peer.send_text(
            json!({
                "type": "computer.commands",
                "id": "evt_cmd",
                "session": "s_1",
                "ts": 2.0,
                "data": {
                    "cmds": [{
                        "cmd_id": "click_1",
                        "line": "click 100 100",
                        "frame_seq": 1,
                        "mode": "drive",
                    }]
                }
            })
            .to_string(),
        )
        .unwrap();
        client.pump(Duration::from_millis(200)).unwrap();
        let Some(Incoming::Text(res_raw)) = peer.recv(Duration::from_secs(1)).unwrap() else {
            panic!("expected computer.command.results");
        };
        let res: Value = serde_json::from_str(&res_raw).unwrap();
        assert_eq!(res["type"], "computer.command.results");
        assert_eq!(res["data"]["results"][0]["ok"], json!(true));
        assert!(!handles.posted.borrow().is_empty());

        peer.send_text(
            json!({
                "type": "ink.draw",
                "id": "evt_ink",
                "session": "s_1",
                "ts": 3.0,
                "data": {
                    "shape": "rect",
                    "params": {"x": 100, "y": 100, "w": 200, "h": 100},
                    "coord_space": "norm_1000",
                }
            })
            .to_string(),
        )
        .unwrap();
        client.pump(Duration::from_millis(200)).unwrap();

        assert_eq!(begin_pointer.load(Ordering::Relaxed), 0);
        assert_eq!(finish_pointer.load(Ordering::Relaxed), 0);
        assert_eq!(draw.load(Ordering::Relaxed), 1);
    }

    #[test]
    fn session_key_reuses_persistent_ws_across_text_and_live_runs_cleanly() {
        use freefall_client_core::fakes;
        use freefall_client_core::session::VoiceOutput;
        use freefall_client_core::transport::{Transport, mem_pair};

        let text_key = build_session_key(
            4242,
            "ws://127.0.0.1:8765/v1/session",
            Mode::Drive,
            "screen:65537,0,0,1920,1080",
            true,
            "standard",
            true,
            false,
            false,
            true,
        );
        let live_key = build_session_key(
            4242,
            "ws://127.0.0.1:8765/v1/session",
            Mode::Drive,
            "screen:65537,0,0,1920,1080",
            true,
            "standard",
            true,
            false,
            false,
            true,
        );
        assert_eq!(text_key, live_key);

        struct ProbeVoice {
            flushed: Arc<AtomicBool>,
            played: Arc<AtomicU32>,
        }
        impl VoiceOutput for ProbeVoice {
            fn push_pcm16(&mut self, _ts: f64, _seq: u32, _pcm: &[u8]) {
                self.played.fetch_add(1, Ordering::Relaxed);
            }
            fn flush(&mut self) {
                self.flushed.store(true, Ordering::Release);
            }
        }

        let (backends, _) = fakes::backends();
        let (end, mut peer) = mem_pair();
        let mut cfg = ClientConfig::new("stardive-windows/0.1");
        cfg.advertise_live = true;
        let mut client = Client::new(cfg, end, backends);
        let old_flushed = Arc::new(AtomicBool::new(false));
        let old_played = Arc::new(AtomicU32::new(0));
        client.set_voice_output(Box::new(ProbeVoice {
            flushed: Arc::clone(&old_flushed),
            played: Arc::clone(&old_played),
        }));
        let stale = r#"{"type":"live.transcript","data":{"role":"agent","text":"stale"}}"#;
        peer.send_text(stale.into()).unwrap();

        let next_flushed = Arc::new(AtomicBool::new(false));
        let next_played = Arc::new(AtomicU32::new(0));
        let ok = prepare_reused_client(
            &mut client,
            Mode::Drive,
            "standard",
            Box::new(ProbeVoice {
                flushed: Arc::clone(&next_flushed),
                played: Arc::clone(&next_played),
            }),
        );
        assert!(ok);
        assert!(old_flushed.load(Ordering::Acquire));
        assert!(!client.stopped());
        assert!(client.pump(Duration::ZERO).unwrap().is_none());

        drop(peer);
        let closed_ok = prepare_reused_client(
            &mut client,
            Mode::Drive,
            "standard",
            Box::new(ProbeVoice {
                flushed: next_flushed,
                played: next_played,
            }),
        );
        assert!(!closed_ok);
    }

    #[test]
    fn global_dpapi_memory_shares_across_providers_and_migrates_legacy_files() {
        assert_eq!(
            LEGACY_MEMORY_PROVIDERS,
            &[
                "raixis",
                "ark",
                "ollama",
                "openai-compatible",
                "deepseek",
                "bailian",
                "openai",
                "anthropic",
                "gemini",
                "openrouter",
                "chatgpt",
            ]
        );
        let home = std::env::temp_dir().join(format!("gmem-{:?}", windows::core::GUID::new().unwrap()));
        fs::create_dir(&home).unwrap();

        assert_eq!(memory_path(&home), home.join(".stardive").join("memory.bin"));
        assert!(record_memory(&home, "invalid-provider", "task").is_err());

        record_memory(&home, "ark", "整理周报").unwrap();
        let raw = fs::read(memory_path(&home)).unwrap();
        let decoded = decode_memory(&raw, GLOBAL_MEMORY_TAG).unwrap();
        assert_eq!(decoded["tasks"], json!(["整理周报"]));
        let shared = load_dpapi_memory(&home, "raixis").unwrap();
        assert_eq!(shared.tasks, vec!["整理周报"]);
        let _ = fs::remove_dir_all(&home);

        // Legacy one-way migration: requested provider first, exact 11-provider order
        // (`raixis`, `ark`, `ollama`, `openai-compatible`, ...), case-insensitive dedup,
        // enabled from requested provider, and unknown top-level fields from first found file.
        let mig = std::env::temp_dir().join(format!("lmig-{:?}", windows::core::GUID::new().unwrap()));
        fs::create_dir(&mig).unwrap();
        drop(storage::lock(&legacy_memory_path(&mig, "ark")).unwrap());
        let ark_snap = json!({
            "enabled": true,
            "tasks": ["ark-1", "Shared Task"],
            "preferences": ["用中文", "Concise"],
            "future": {"schema": 2}
        });
        let raixis_snap = json!({
            "enabled": true,
            "tasks": ["raixis-1", "shared task", "raixis-2"],
            "preferences": ["concise", "深色主题"],
            "ignoredExtra": true
        });
        let ollama_snap = json!({
            "enabled": false,
            "tasks": ["ollama-1"],
            "preferences": []
        });
        let compat_snap = json!({
            "enabled": true,
            "tasks": ["compat-1"],
            "preferences": []
        });
        storage::replace(
            &legacy_memory_path(&mig, "ark"),
            &encode_memory(&ark_snap, "stardive-memory-ark-v1\0").unwrap(),
            None,
        )
        .unwrap();
        storage::replace(
            &legacy_memory_path(&mig, "raixis"),
            &encode_memory(&raixis_snap, "stardive-memory-raixis-v1\0").unwrap(),
            None,
        )
        .unwrap();
        storage::replace(
            &legacy_memory_path(&mig, "ollama"),
            &encode_memory(&ollama_snap, "stardive-memory-ollama-v1\0").unwrap(),
            None,
        )
        .unwrap();
        storage::replace(
            &legacy_memory_path(&mig, "openai-compatible"),
            &encode_memory(&compat_snap, "stardive-memory-openai-compatible-v1\0").unwrap(),
            None,
        )
        .unwrap();

        let migrated = load_dpapi_memory(&mig, "ark").unwrap();
        assert!(migrated.enabled);
        assert_eq!(
            migrated.tasks,
            vec!["ark-1", "Shared Task", "raixis-1", "raixis-2", "ollama-1", "compat-1"]
        );
        assert_eq!(migrated.preferences, vec!["用中文", "Concise", "深色主题"]);
        let persisted = decode_memory(&fs::read(memory_path(&mig)).unwrap(), GLOBAL_MEMORY_TAG).unwrap();
        assert_eq!(persisted["future"], json!({"schema": 2}));
        assert!(persisted.get("ignoredExtra").is_none());
        let _ = fs::remove_dir_all(&mig);

        // When requested provider has no legacy file, any disabled legacy file disables global memory,
        // and merged entries cap at MEMORY_ENTRY_LIMIT (12).
        let mig2 = std::env::temp_dir().join(format!("lmig2-{:?}", windows::core::GUID::new().unwrap()));
        fs::create_dir(&mig2).unwrap();
        drop(storage::lock(&legacy_memory_path(&mig2, "ark")).unwrap());
        let tasks_a: Vec<String> = (1..=8).map(|i| format!("a-{i}")).collect();
        let tasks_b: Vec<String> = (1..=8).map(|i| format!("b-{i}")).collect();
        storage::replace(
            &legacy_memory_path(&mig2, "ark"),
            &encode_memory(
                &json!({"enabled": true, "tasks": tasks_a, "preferences": []}),
                "stardive-memory-ark-v1\0",
            )
            .unwrap(),
            None,
        )
        .unwrap();
        storage::replace(
            &legacy_memory_path(&mig2, "ollama"),
            &encode_memory(
                &json!({"enabled": false, "tasks": tasks_b, "preferences": []}),
                "stardive-memory-ollama-v1\0",
            )
            .unwrap(),
            None,
        )
        .unwrap();
        let migrated2 = load_dpapi_memory(&mig2, "raixis").unwrap();
        assert!(!migrated2.enabled);
        assert_eq!(migrated2.tasks.len(), MEMORY_ENTRY_LIMIT);
        let _ = fs::remove_dir_all(&mig2);
    }

    #[test]
    fn live_task_history_tracker_filters_non_user_and_deduplicates_terminal_updates() {
        use freefall_client_core::protocol::TaskUpdated;

        let mut tracker = LiveTaskHistoryTracker::default();
        let t0_sys = UNIX_EPOCH + Duration::from_secs(1_700_000_000);
        let t0_inst = Instant::now();

        let mk_event = |id: &str, state: &str, title: &str, origin: Option<&str>| -> TaskUpdated {
            serde_json::from_value(json!({
                "task_id": id,
                "state": state,
                "title": title,
                "origin": origin,
            }))
            .unwrap()
        };

        // Ignore model-originated or blank-title tasks.
        let model_ev = mk_event("m1", "done", "后台子任务", Some("model"));
        assert!(tracker.observe(&model_ev, t0_sys, t0_inst, None, "ok").is_none());
        let blank_ev = mk_event("u0", "done", "   ", Some("user"));
        assert!(tracker.observe(&blank_ev, t0_sys, t0_inst, None, "ok").is_none());

        // Fast-brain synthetic `fb_1` sequence: turn starts earlier (`turn_started_at`),
        // steps & answers are collected during execution, then back-to-back synthetic
        // `TaskUpdated("fb_1", "active")` + `TaskUpdated("fb_1", "done")` arrive at turn end.
        let turn_start = Some((t0_sys, t0_inst));
        let mut turn_trace = TaskTrace::default();
        turn_trace.push_step("open calculator");
        turn_trace.push_approval("press #4 (button \"Send\")", true);
        let turn_answers = ["已打开计算器".to_string()];

        let end_inst = t0_inst + Duration::from_millis(640);
        let end_sys = t0_sys + Duration::from_millis(640);
        let active_ev = mk_event("fb_1", "active", "打开计算器", Some("user"));
        assert!(tracker.observe(&active_ev, end_sys, end_inst, turn_start, "").is_none());

        let done_inst = end_inst + Duration::from_millis(1);
        let done_sys = end_sys + Duration::from_millis(1);
        let done_ev = mk_event("fb_1", "done", "打开计算器", None);
        let fallback_answer = turn_answers.join("\n");
        let completed = tracker
            .observe(&done_ev, done_sys, done_inst, turn_start, &fallback_answer)
            .expect("expected terminal completion");
        assert_eq!(completed.raw_title, "打开计算器");
        assert_eq!(completed.status, "done");
        assert_eq!(completed.result, "已打开计算器");
        assert_eq!(completed.started_at, t0_sys);
        assert_eq!(completed.duration_ms, 641);
        assert!(completed.record_to_memory);
        assert_eq!(turn_trace.steps, vec!["打开应用"]);
        assert_eq!(turn_trace.approvals.len(), 1);

        // End-to-end history persistence preserves steps, approvals, answer, and durationMs.
        let home = std::env::temp_dir().join(format!("lhist-{:?}", windows::core::GUID::new().unwrap()));
        fs::create_dir(&home).unwrap();
        persist_task_history_entry(
            &home,
            &completed.raw_title,
            "drive",
            "raixis",
            "共享一个屏幕（主显示器）",
            completed.status,
            &completed.result,
            completed.started_at.duration_since(UNIX_EPOCH).unwrap().as_millis() as u64,
            completed.duration_ms,
            Some(&turn_trace),
        )
        .unwrap();
        let saved: Vec<Value> = serde_json::from_slice(&fs::read(home.join(".stardive/task-history.json")).unwrap())
            .expect("valid history json");
        assert_eq!(saved.len(), 1);
        assert_eq!(saved[0]["title"], "打开计算器");
        assert_eq!(saved[0]["result"], "已打开计算器");
        assert_eq!(saved[0]["durationMs"], 641);
        assert_eq!(saved[0]["steps"], json!(["打开应用"]));
        assert_eq!(saved[0]["approvals"][0]["summary"], "点击「发送」");
        let _ = fs::remove_dir_all(&home);

        let dup_routine: TaskUpdated = serde_json::from_value(json!({
            "task_id": "fb_1",
            "state": "done",
            "title": "打开计算器",
            "origin": "user",
            "routine": {"name": "calc"}
        }))
        .unwrap();
        let later_inst = done_inst + Duration::from_millis(30);
        let dup = tracker.observe(&dup_routine, done_sys, later_inst, turn_start, "dup");
        assert!(dup.is_none());

        // Failed / cancelled tasks map to history statuses without recording to memory.
        let fail_ev = mk_event("fb_2", "failed", "导出报表", Some("user"));
        let failed = tracker
            .observe(&fail_ev, done_sys, done_inst, None, "连接超时")
            .expect("expected failed completion");
        assert_eq!(failed.status, "error");
        assert!(!failed.record_to_memory);

        let cancel_ev = mk_event("fb_3", "cancelled", "搜索文档", Some("user"));
        let cancelled = tracker
            .observe(&cancel_ev, done_sys, done_inst, None, "")
            .expect("expected cancelled completion");
        assert_eq!(cancelled.status, "stopped");
        assert!(!cancelled.record_to_memory);
    }

    #[test]
    fn live_ws_reconnect_policy_enforces_backoff_stop_cancellation_and_rebind() {
        use freefall_client_core::media::{self, MediaKind};
        use freefall_client_core::transport::{Incoming, Transport, mem_pair};

        assert_eq!(live_reconnect_delay(0), Some(Duration::from_millis(300)));
        assert_eq!(live_reconnect_delay(1), Some(Duration::from_millis(800)));
        assert_eq!(live_reconnect_delay(2), Some(Duration::from_millis(1800)));
        assert_eq!(live_reconnect_delay(3), None);

        // Transient drop retries up to 3 attempts.
        assert_eq!(
            should_reconnect_live_disconnect(0, false, false, false, false, "connection closed"),
            Some(Duration::from_millis(300))
        );
        assert_eq!(
            should_reconnect_live_disconnect(2, false, false, false, false, "websocket reset"),
            Some(Duration::from_millis(1800))
        );
        assert_eq!(
            should_reconnect_live_disconnect(3, false, false, false, false, "websocket reset"),
            None
        );

        // Stop, shutdown, client double-Esc, and terminal auth/quota/another_stardive never retry.
        for (rs, sh, cs, tr) in [
            (true, false, false, false),
            (false, true, false, false),
            (false, false, true, false),
            (false, false, false, true),
        ] {
            let res = should_reconnect_live_disconnect(0, rs, sh, cs, tr, "connection closed");
            assert!(res.is_none());
        }
        for fatal in [
            "ws close 4401",
            "ws close 4402",
            "another_stardive",
            "close 1008: this brain serves only the app that started it",
            "锐识积分不足，请充值后恢复聆听",
        ] {
            let res = should_reconnect_live_disconnect(0, false, false, false, false, fatal);
            assert!(res.is_none(), "expected non-retryable for {fatal}");
        }

        // Interruptible backoff cancels immediately when stop triggers mid-sleep.
        let mut polls = 0usize;
        let finished = sleep_for_live_reconnect(Duration::from_millis(800), Duration::from_millis(10), || {
            polls += 1;
            polls >= 2
        });
        assert!(!finished);
        assert_eq!(polls, 2);
        let slept = sleep_for_live_reconnect(Duration::from_millis(20), Duration::from_millis(10), || false);
        assert!(slept);

        // Unmuted reconnect only resets attempt counter once `LiveState(on=true)` arrives,
        // while muted reconnect resets immediately unless an error or `on=false` arrived.
        let state_on = BrainEvent::parse(r#"{"type":"live.state","data":{"on":true}}"#).unwrap();
        let state_off = BrainEvent::parse(r#"{"type":"live.state","data":{"on":false}}"#).unwrap();
        let err_ev = BrainEvent::parse(r#"{"type":"error","data":{"code":"live_error","message":"boom"}}"#).unwrap();
        assert!(!should_reset_live_reconnect_attempts(false, None));
        assert!(!should_reset_live_reconnect_attempts(false, Some(&state_off)));
        assert!(!should_reset_live_reconnect_attempts(false, Some(&err_ev)));
        assert!(should_reset_live_reconnect_attempts(false, Some(&state_on)));
        assert!(should_reset_live_reconnect_attempts(true, None));
        assert!(!should_reset_live_reconnect_attempts(true, Some(&err_ev)));

        // Pre-reconnect command drain applies mute immediately, preserves MemorySync/LiveText,
        // drops queued LiveText on StopTask, and aborts immediately on Disconnect/Shutdown.
        let mut muted = false;
        let mut mute_calls = Vec::new();
        let mut stopped_turns = 0usize;
        let mut fastbrain_clears = 0usize;
        let mut deferred = std::collections::VecDeque::new();
        process_pre_reconnect_cmd(
            HostCmd::LiveAudio {
                stream_id: "live-1".into(),
                active: false,
                by_idle_silence: true,
            },
            "live-1",
            &mut muted,
            &mut deferred,
            |idle| mute_calls.push(idle),
            || stopped_turns += 1,
            || fastbrain_clears += 1,
        )
        .unwrap();
        assert!(muted);
        assert_eq!(mute_calls, vec![true]);
        process_pre_reconnect_cmd(
            HostCmd::LiveText {
                stream_id: "live-1".into(),
                text: "打开设置".into(),
            },
            "live-1",
            &mut muted,
            &mut deferred,
            |_| {},
            || {},
            || {},
        )
        .unwrap();
        process_pre_reconnect_cmd(
            HostCmd::MemorySync {
                provider: "raixis".into(),
                text: String::new(),
                enabled: Some(true),
                clear: Some(true),
            },
            "live-1",
            &mut muted,
            &mut deferred,
            |_| {},
            || {},
            || fastbrain_clears += 1,
        )
        .unwrap();
        assert_eq!(fastbrain_clears, 1);
        assert_eq!(deferred.len(), 2);
        process_pre_reconnect_cmd(
            HostCmd::StopTask,
            "live-1",
            &mut muted,
            &mut deferred,
            |_| {},
            || stopped_turns += 1,
            || {},
        )
        .unwrap();
        assert_eq!(stopped_turns, 1);
        assert_eq!(deferred.len(), 1);
        assert!(matches!(deferred.front(), Some(HostCmd::MemorySync { .. })));
        let disc = process_pre_reconnect_cmd(
            HostCmd::Disconnect,
            "live-1",
            &mut muted,
            &mut deferred,
            |_| {},
            || {},
            || {},
        );
        assert_eq!(disc, Err(PreReconnectAbort::Disconnect));
        let shut = process_pre_reconnect_cmd(
            HostCmd::Shutdown,
            "live-1",
            &mut muted,
            &mut deferred,
            |_| {},
            || {},
            || {},
        );
        assert_eq!(shut, Err(PreReconnectAbort::Shutdown));

        // LiveAudioBridge::rebind_sender routes ongoing WASAPI frames to the new socket seamlessly.
        let (c1, mut peer1) = mem_pair();
        let t1 = PrioritizedWsTransport::from_transport(c1, BackpressureConfig::default());
        let bridge = LiveAudioBridge {
            run: RunInterrupt::default(),
            stream_id: "live-1".into(),
            can_play: false,
            sender: Mutex::new(t1.sender()),
            started: Instant::now(),
            seq: AtomicU32::new(0),
            decision_audio: Mutex::new(None),
            active: AtomicBool::new(true),
            error_tx: mpsc::sync_channel(1).0,
        };
        let pcm = [0x33u8; freefall_windows::audio::LIVE_PACKET_BYTES];
        bridge.send_20ms("live-1", &pcm);
        let Some(Incoming::Binary(f1)) = peer1.recv(Duration::from_secs(1)).unwrap() else {
            panic!("expected frame on socket 1");
        };
        let (k1, _, seq1, _) = media::decode(&f1).unwrap();
        assert_eq!(k1, MediaKind::AudioIn);
        assert_eq!(seq1, 1);

        let (c2, mut peer2) = mem_pair();
        let t2 = PrioritizedWsTransport::from_transport(c2, BackpressureConfig::default());
        bridge.rebind_sender(t2.sender());
        bridge.send_20ms("live-1", &pcm);
        assert!(peer1.recv(Duration::from_millis(20)).unwrap().is_none());
        let Some(Incoming::Binary(f2)) = peer2.recv(Duration::from_secs(1)).unwrap() else {
            panic!("expected frame on rebound socket 2");
        };
        let (k2, _, seq2, _) = media::decode(&f2).unwrap();
        assert_eq!(k2, MediaKind::AudioIn);
        assert_eq!(seq2, 2);
    }
}

#[test]
fn spoken_authority_is_final_exact_and_bound_to_fresh_microphone_audio() {
    let mut tr: freefall_client_core::protocol::brain::LiveTranscript = serde_json::from_value(
        json!({"role":"user","text":"确认","final":true,"confirm_id":"confirm-c1","audio_seq":50}),
    )
    .unwrap();
    let decide = |t: &freefall_client_core::protocol::brain::LiveTranscript, summary: &str| {
        let mut allowed = HashSet::from([50u32]);
        spoken_decision(t, "confirm-c1", summary, |seq, _ok| allowed.remove(&seq))
    };
    assert_eq!(decide(&tr, "发送邮件"), Some(true));
    for yes in ["允许本次", "同意", "确定", "可以", "继续吧", "Yes", "Go Ahead"] {
        tr.text = yes.into();
        assert_eq!(decide(&tr, "发送邮件"), Some(true), "expected approval for {yes}");
    }
    tr.text = "删掉吧".into();
    assert_eq!(decide(&tr, "删除桌面临时文件"), Some(true));
    assert_eq!(decide(&tr, "发送邮件"), None);
    tr.text = "确认支付".into();
    assert_eq!(decide(&tr, "完成订单付款"), Some(true));
    assert_eq!(decide(&tr, "删除桌面临时文件"), None);
    for no in ["取消", "拒绝", "Cancel", "decline"] {
        tr.text = no.into();
        assert_eq!(decide(&tr, "发送邮件"), Some(false), "expected decline for {no}");
    }
    for rejected in ["不确认", "确认？", "不要删除", "确定吗"] {
        tr.text = rejected.into();
        assert_eq!(decide(&tr, "删除文件"), None, "expected None for {rejected}");
    }
    tr.text = "确认".into();
    for seq in [None, Some(30), Some(71)] {
        tr.audio_seq = seq;
        assert_eq!(decide(&tr, "发送邮件"), None);
    }
    tr.audio_seq = Some(50);
    tr.role = Speaker::Agent;
    assert_eq!(decide(&tr, "发送邮件"), None);
    tr.role = Speaker::User;
    tr.is_final = Some(false);
    assert_eq!(decide(&tr, "发送邮件"), None);
    tr.is_final = Some(true);
    tr.confirm_id = Some("old".into());
    assert_eq!(decide(&tr, "发送邮件"), None);

    // Exact decision_audio set rejects silent packets even if a later packet has signal,
    // and consumes each valid post-settle seq exactly once.
    use freefall_client_core::transport::mem_pair;
    let (client, _peer) = mem_pair();
    let transport = PrioritizedWsTransport::from_transport(client, BackpressureConfig::default());
    let bridge = LiveAudioBridge {
        run: RunInterrupt::default(),
        stream_id: "s1".into(),
        can_play: false,
        sender: Mutex::new(transport.sender()),
        started: Instant::now(),
        seq: AtomicU32::new(0),
        decision_audio: Mutex::new(None),
        active: AtomicBool::new(true),
        error_tx: mpsc::sync_channel(1).0,
    };
    let silent = [0u8; freefall_windows::audio::LIVE_PACKET_BYTES];
    let loud = [0x55u8; freefall_windows::audio::LIVE_PACKET_BYTES];
    let now = Instant::now();
    // Pre-settle loud packet (seq 1) must NOT authorize approval, but can authorize decline.
    bridge.arm_decision_audio(now + Duration::from_secs(60), now + Duration::from_secs(120));
    bridge.send_20ms("s1", &loud);
    assert!(!bridge.take_decision_audio(1, true));
    assert!(bridge.take_decision_audio(1, false));
    // Post-settle silent packet (seq 2) followed by loud packet (seq 3): seq 2 rejected, seq 3 accepted once.
    bridge.arm_decision_audio(now - Duration::from_millis(10), now + Duration::from_secs(30));
    bridge.send_20ms("s1", &silent);
    bridge.send_20ms("s1", &loud);
    assert!(!bridge.take_decision_audio(2, true));
    assert!(bridge.take_decision_audio(3, true));
    assert!(!bridge.take_decision_audio(3, true));
}

#[test]
fn format_cancel_notice_maps_all_session_lock_reasons() {
    assert_eq!(
        format_cancel_notice("display_off"),
        "已停止：显示器已关闭，已自动暂停聆听。"
    );
    for reason in ["lock", "screen_lock", "session_disconnect", "system_suspend"] {
        assert_eq!(
            format_cancel_notice(reason),
            "已停止：系统锁屏或休眠，已自动停止聆听。",
            "reason={reason}"
        );
    }
}

#[test]
fn redact_history_text_handles_multiple_secrets_credentials_and_closed_approvals() {
    // Assemble synthetic fixtures at runtime so static secret scanners never flag test inputs.
    let synth_sk = ["sk", "-real-secret-12345678"].concat();
    let synth_jwt = [
        "ey",
        "J0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9.",
        "ey",
        "JzdWIiOiIxMjMifQ.",
        "sig1234",
    ]
    .concat();
    let multi_input = format!("sk-abc then {synth_sk} and Bearer x Bearer {synth_jwt}");
    let multi = redact_history_text(&multi_input, 400);
    assert!(!multi.contains(&synth_sk), "leaked sk: {multi}");
    assert!(!multi.contains(&synth_jwt[..16]), "leaked jwt: {multi}");

    let synth_aws = ["AK", "IAIOSFODNN7EXAMPLE"].concat();
    let synth_gh = ["github_", "pat_1234567890abcdefghij"].concat();
    let synth_api = ["api", "_key", "=", "abc", "1234567"].concat();
    let synth_url = ["https://alice:", "s3cr3t@example.com/v1"].concat();
    let creds_input =
        format!("密码：MyP@ss99 验证码: 839201 password=topsecret {synth_api} {synth_aws} {synth_gh} {synth_url}");
    let creds = redact_history_text(&creds_input, 500);
    for secret in [
        "MyP@ss99",
        "839201",
        "topsecret",
        "abc1234567",
        synth_aws.as_str(),
        synth_gh.as_str(),
        "s3cr3t",
    ] {
        assert!(!creds.contains(secret), "leaked {secret} in: {creds}");
    }

    // TaskTrace::push_approval stores only closed vocabulary labels, never raw confirmation summaries.
    let mut trace = TaskTrace::default();
    trace.push_approval("press #12 (button \"Delete\")", true);
    trace.push_approval("type secret-password-123 into box (120, 340)", false);
    trace.push_approval("确认支付 998 元给私有账号 622202123456", true);
    assert_eq!(trace.approvals[0]["summary"], "点击「删除」");
    assert_eq!(trace.approvals[1]["summary"], "输入文本");
    assert_eq!(trace.approvals[2]["summary"], "确认支付");
    let dumped = serde_json::to_string(&trace.approvals).unwrap();
    assert!(!dumped.contains("secret-password-123"));
    assert!(!dumped.contains("622202123456"));
}

#[test]
fn resolve_live_mic_uid_and_speech_language_are_strictly_validated() {
    assert_eq!(resolve_live_mic_uid(None).unwrap(), "default");
    assert_eq!(resolve_live_mic_uid(Some("")).unwrap(), "default");
    assert_eq!(resolve_live_mic_uid(Some("default")).unwrap(), "default");
    let lower64 = "a".repeat(64);
    assert_eq!(resolve_live_mic_uid(Some(&lower64)).unwrap(), lower64);
    let upper64 = "A".repeat(64);
    assert!(resolve_live_mic_uid(Some(&upper64)).is_err());
    assert!(resolve_live_mic_uid(Some("bad-uid")).is_err());

    assert_eq!(allowed_speech_language(Some("zh")), Some("zh"));
    assert_eq!(allowed_speech_language(Some("yue")), Some("yue"));
    assert_eq!(allowed_speech_language(Some("ru")), Some("ru"));
    assert_eq!(allowed_speech_language(Some("zz")), None);
    assert_eq!(allowed_speech_language(Some("zh;rm -rf")), None);
}

#[test]
fn dialogue_consent_requires_voice_request_and_live_mic_and_forbids_ui_approval() {
    assert!(can_hear_voice_confirm(Some(true), true));
    assert!(!can_hear_voice_confirm(Some(true), false));
    assert!(!can_hear_voice_confirm(Some(false), true));
    assert!(!can_hear_voice_confirm(None, true));
    assert!(!can_hear_voice_confirm(None, false));

    assert!(accept_ui_confirm_decision(false));
    assert!(!accept_ui_confirm_decision(true));

    assert_eq!(
        dialogue_confirm_decision("同意", "确认在终端执行命令：npm install？"),
        Some(true)
    );
    assert_eq!(
        dialogue_confirm_decision("允许！", "确认在终端执行命令：npm install？"),
        Some(true)
    );
    assert_eq!(
        dialogue_confirm_decision("取消", "确认在终端执行命令：npm install？"),
        Some(false)
    );
    assert_eq!(
        dialogue_confirm_decision("确认吗？", "确认在终端执行命令：npm install？"),
        None
    );
    assert_eq!(dialogue_confirm_decision("删掉吧", "确认支付 100 元？"), None);
    assert_eq!(dialogue_confirm_decision("删掉吧", "确认删除该文件？"), Some(true));

    let start = Instant::now();
    let card = Card::new("c1", 30.0, confirmation::LIVE_LIMIT, start)
        .unwrap()
        .with_summary("确认在终端执行命令：npm install？");
    let cid = card.id.clone();
    let pending = Some(card);
    // Settling floor (500 ms) blocks early approvals while allowing declines.
    let (early_dec, early_status) = resolve_confirm_text(&pending, &cid, "同意", start + Duration::from_millis(100));
    assert_eq!(early_dec, None);
    assert_eq!(early_status.unwrap(), "settling");
    let (ok_dec, ok_status) = resolve_confirm_text(&pending, &cid, "同意", start + Duration::from_millis(600));
    assert_eq!(ok_dec, Some((cid.clone(), true)));
    assert_eq!(ok_status.unwrap(), "approved");
    let (bad_dec, bad_status) = resolve_confirm_text(&pending, &cid, "再想想", start + Duration::from_millis(600));
    assert_eq!(bad_dec, None);
    assert_eq!(bad_status.unwrap(), "unrecognized");
    let (no_dec, no_status) = resolve_confirm_text(&pending, &cid, "取消", start + Duration::from_millis(100));
    assert_eq!(no_dec, Some((cid, false)));
    assert_eq!(no_status.unwrap(), "declined");
}

#[test]
fn stardive_live_provider_gating_matches_macos_for_aligned_cruise_capture() {
    assert!(is_stardive_live_provider(Some(RAIXIS_QWEN_LIVE)));
    assert!(is_stardive_live_provider(Some("qwen-direct")));
    assert!(is_stardive_live_provider(Some(
        "qwen-direct:qwen3.8-omni-flash-realtime"
    )));
    assert!(is_stardive_live_provider(Some("  qwen-direct  ")));

    assert!(!is_stardive_live_provider(None));
    assert!(!is_stardive_live_provider(Some("")));
    assert!(!is_stardive_live_provider(Some("   ")));
    assert!(!is_stardive_live_provider(Some(RAIXIS_REALTIME_LIVE)));
    assert!(!is_stardive_live_provider(Some(RAIXIS_SEED)));
    assert!(!is_stardive_live_provider(Some("seed-realtime:1.3.0.0")));
    assert!(!is_stardive_live_provider(Some("openai:gpt-5")));

    // Drive + StarDive Qwen enables 32x32-aligned cruise; Background stays proportional
    // because Windows Background does not advertise `seed.direct`.
    assert!(should_align_cruise(Mode::Drive, Some(RAIXIS_QWEN_LIVE)));
    assert!(should_align_cruise(Mode::Drive, Some("qwen-direct")));
    assert!(should_align_cruise(
        Mode::Drive,
        Some("qwen-direct:qwen3.8-omni-flash-realtime")
    ));
    assert!(!should_align_cruise(Mode::Background, Some(RAIXIS_QWEN_LIVE)));
    assert!(!should_align_cruise(Mode::Background, Some("qwen-direct")));
    assert!(!should_align_cruise(Mode::Drive, None));
    assert!(!should_align_cruise(Mode::Drive, Some(RAIXIS_REALTIME_LIVE)));
    assert!(!should_align_cruise(Mode::Drive, Some(RAIXIS_SEED)));
    assert!(!should_align_cruise(Mode::Drive, Some("openai:gpt-5")));

    // Lifecycle transitions on the shared AtomicBool flag:
    // StarDive Drive live -> turn exit reset -> idle UI turn -> StarDive Drive text ->
    // non-StarDive classic text -> reconnect while muted (Drive vs Background).
    let flag = Arc::new(AtomicBool::new(false));
    flag.store(
        should_align_cruise(Mode::Drive, Some(RAIXIS_QWEN_LIVE)),
        Ordering::Release,
    );
    assert!(flag.load(Ordering::Acquire));
    // RunLive exit resets flag so subsequent idle UI turns stay proportional.
    flag.store(false, Ordering::Release);
    assert!(!flag.load(Ordering::Acquire));
    // StarDive Drive text re-enables alignment; classic BYOK text clears it cleanly.
    flag.store(
        should_align_cruise(Mode::Drive, Some(RAIXIS_QWEN_LIVE)),
        Ordering::Release,
    );
    assert!(flag.load(Ordering::Acquire));
    flag.store(should_align_cruise(Mode::Drive, None), Ordering::Release);
    assert!(!flag.load(Ordering::Acquire));
    // Reconnect while muted sets Drive=true, Background=false before unmute capture.
    flag.store(
        should_align_cruise(Mode::Drive, Some(RAIXIS_QWEN_LIVE)),
        Ordering::Release,
    );
    assert!(flag.load(Ordering::Acquire));
    flag.store(
        should_align_cruise(Mode::Background, Some(RAIXIS_QWEN_LIVE)),
        Ordering::Release,
    );
    assert!(!flag.load(Ordering::Acquire));
}

#[test]
fn app_quit_host_gating_handoff_and_idle_tracker_parity() {
    use freefall_client_core::protocol::brain::{AppQuit, AppQuitReason};

    // Owner token + normal interactive request opts in to app.quit.
    assert!(allows_app_quit_for_request(
        &json!({"mode": "drive"}),
        Some("owner-tok")
    ));
    // Missing or whitespace-only owner token fails closed.
    assert!(!allows_app_quit_for_request(&json!({"mode": "drive"}), None));
    assert!(!allows_app_quit_for_request(&json!({"mode": "drive"}), Some("")));
    assert!(!allows_app_quit_for_request(&json!({"mode": "drive"}), Some("   ")));
    // Demo, first-look, quiet, and self-test requests never opt in to app.quit.
    assert!(!allows_app_quit_for_request(
        &json!({"mode": "drive", "demo": true}),
        Some("owner-tok")
    ));
    assert!(!allows_app_quit_for_request(
        &json!({"mode": "drive", "firstLook": true}),
        Some("owner-tok")
    ));
    assert!(!allows_app_quit_for_request(
        &json!({"mode": "drive", "quiet": true}),
        Some("owner-tok")
    ));
    assert!(!allows_app_quit_for_request(
        &json!({"mode": "drive", "selfTest": true}),
        Some("owner-tok")
    ));

    // SessionKey distinguishes allows_app_quit so a non-quit session is never reused as quit-capable.
    let k_yes = build_session_key(
        1,
        "ws://127.0.0.1:8765",
        Mode::Drive,
        "screen:1",
        true,
        "standard",
        true,
        false,
        true,
        true,
    );
    let k_no = build_session_key(
        1,
        "ws://127.0.0.1:8765",
        Mode::Drive,
        "screen:1",
        true,
        "standard",
        true,
        false,
        true,
        false,
    );
    assert_ne!(k_yes, k_no);

    // BrainEvent::AppQuit clears live turn handoff and immediately completes IdleTurnTracker.
    let quit_ev = BrainEvent::AppQuit(AppQuit {
        reason: Some(AppQuitReason::UserRequest),
    });
    assert!(event_clears_live_turn_handoff(&quit_ev));
    let t0 = Instant::now();
    let mut tracker = IdleTurnTracker::new(t0);
    assert!(tracker.on_event(&quit_ev, t0 + Duration::from_millis(5)));

    // Result helper detects silent self-quit return values cleanly.
    assert!(is_app_quit_result(&Ok(json!({"text": "", "app_quit": true}))));
    assert!(!is_app_quit_result(&Ok(json!({"text": "done"}))));
    assert!(!is_app_quit_result(&Err("stopped".into())));

    // Working -> Say -> Listening settles cleanly for both live_text and non-live_text
    // when no tracked task is active, without prematurely aborting startup on an async Say
    // (such as a pinned countdown finishing before Working arrives).
    assert!(should_settle_on_listening(true, false, None));
    assert!(should_settle_on_listening(true, true, None));
    assert!(should_settle_on_listening(false, true, None));
    assert!(!should_settle_on_listening(false, false, None));
    assert!(!should_settle_on_listening(true, true, Some("active")));
    assert!(!should_settle_on_listening(false, true, Some("active")));
    assert!(!should_settle_on_listening(false, true, Some("stopped")));
}

#[test]
fn muted_live_text_handoff_enables_frame_capture_while_muted_idle_stays_paused() {
    // Muted + completely idle stays 0-capture (privacy + battery preserved).
    assert!(!should_capture_live_frame(true, false, false));
    // Muted + LiveText handoff armed (`busy_now = true`) immediately allows capture so Brain gets fresh frame.
    assert!(should_capture_live_frame(true, false, true));
    // Unmuted or active task continues capturing normally.
    assert!(should_capture_live_frame(false, false, false));
    assert!(should_capture_live_frame(true, true, false));
}
