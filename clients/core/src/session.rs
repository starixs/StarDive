//! @contract: docs/design/client-contract.md (§2,§4-§6) & protocol/client-contract/error_codes.json,parity_matrix.json — keep Windows/macOS symmetric
//! One client session with the brain: send single-screen frames, run the
//! brain's commands through the mode gate, answer confirmations and queries.
//!
//! Defaults: drive (foreground) mode, single selected screen capture,
//! confirmations denied by a client without UI, Esc twice stops everything.

mod annotations;
mod clarification;
#[cfg(test)]
mod feature_tests;
use std::collections::{HashSet, VecDeque};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

/// High-risk dialog hint lifetime used to fail closed on Gate 4 AX timeouts
/// (aligned 1:1 with macOS `ClientSession.focusHintLifetime = 0.75`).
pub const DIALOG_HINT_TTL: Duration = Duration::from_millis(750);

use serde::Serialize;
use serde_json::{Value, json};

use crate::ax_guard::{self, LocalRiskDecision};
use crate::backend::{Backends, FrameCaptureTime, SampleResult};
use crate::final_gate::{ActionReviewContext, FinalReviewGate, FinalReviewVetoGate};
use crate::lines::{self, Line};
use crate::media::{self, MediaKind};
use crate::owner;
use crate::plan::{self, Mapping};
use crate::privacy::{self, CaptureScope, TargetBinding};
use crate::protocol::*;
use crate::safety::{self, ConfirmPolicy, Decision, InputArbiter, UserEvent};
use crate::transport::{Incoming, Transport};

#[derive(Debug, Clone)]
pub struct ClientConfig {
    /// `client` in session.create, e.g. "stardive-windows/0.2".
    pub client_name: String,
    pub mode: Mode,
    pub scope: CaptureScope,
    pub confirm: ConfirmPolicy,
    /// Aligned with macOS `SessionConfig.confirmations`: enables Gate 4 local
    /// 50 ms UIA high-risk review and destructive key-chord interception.
    pub confirm_risky: bool,
    /// Optional `confirmations` flag sent in `session.create` (only honored by
    /// the brain when `owner_token` proves ownership).
    pub confirmations: Option<bool>,
    /// Advertise `"live"` and `"voice.out"` capabilities in `session.create`.
    pub advertise_live: bool,
    /// Advertise `"seed.jev"` (TypeSafe Jev grounding). Only when the user opted
    /// in and saw the Jev disclosure, matching macOS `SessionConfig.seedJev`.
    pub advertise_jev: bool,
    /// Advertise `"seed.direct"`. The host sets it with the macOS rule
    /// (`!usesRaixis || hostedStarDive`): off for routes not validated as direct.
    pub advertise_seed_direct: bool,
    /// Advertise `"ui.surface.v1"` (ephemeral island micro-surfaces) in `session.create`.
    pub advertise_ui_surface: bool,
    /// Advertise `"ui.pinned.v1"` (top-right pinned desktop widgets) in `session.create`.
    pub advertise_ui_pinned: bool,
    /// Render native overlay pointer/glass-cursor/ripple feedback for pointer actions.
    pub pointer_visual: bool,
    /// Advertise `"draw.visible"` in full-screen scope when drawings are visible to the model.
    pub draw_visible: bool,
    /// `platform` in session.create (macos, windows, linux): the brain plans
    /// ctrl shortcuts on Windows and Linux. From the client name by default.
    pub platform: Option<String>,
    /// Quiescent cooldown (seconds) after physical user takeover during which
    /// mutating commands are vetoed as `stale_context`. 0 disables the window.
    /// 1:1 with macOS `SessionConfig.takeoverCooldownSeconds` (PR #699).
    pub takeover_cooldown_secs: f64,
    /// The token the launcher started the brain with. Set: `start` sends
    /// the owner proof and fails unless the brain proves the same token, so
    /// nothing is captured for a program that only holds the port.
    pub owner_token: Option<String>,
    /// Local owner desktop app opt-in to `"app.quit"` (`R-QUIT-01` / `CAP-QUIT-01`).
    /// Always `false` by default for CLI, headless, test, and untrusted clients.
    pub allows_app_quit: bool,
}

impl ClientConfig {
    pub fn new(client_name: &str) -> Self {
        ClientConfig {
            client_name: client_name.to_string(),
            mode: Mode::Drive,
            scope: CaptureScope::FullScreen { display: 1 },
            confirm: ConfirmPolicy::Deny,
            confirm_risky: true,
            confirmations: None,
            advertise_live: false,
            advertise_jev: false,
            advertise_seed_direct: false,
            advertise_ui_surface: false,
            advertise_ui_pinned: false,
            pointer_visual: false,
            draw_visible: false,
            platform: platform_of(client_name).map(str::to_string),
            takeover_cooldown_secs: 0.0,
            owner_token: None,
            allows_app_quit: false,
        }
    }
}

/// Streaming downlink audio sink for `MediaKind::VoiceOut` (kind 3, 24 kHz mono PCM16LE).
pub trait VoiceOutput: Send {
    fn push_pcm16(&mut self, ts: f64, seq: u32, pcm: &[u8]);
    fn flush(&mut self);
}

/// Maximum Unicode scalar count accepted by `memory.set` in the wire schema.
const MAX_MEMORY_CHARS: usize = 2000;

/// `start` with an owner token, when the brain did not prove it holds it.
pub const NOT_OURS: &str = "brain not verified: the program at the brain's address did not prove it is the brain \
     this launch started, so nothing was sent. Another program may hold the port; close StarDive and start it again";

/// The brain's close reason when it serves only the app that started it
/// (in the brain's server/__init__.py).
const OWNER_ONLY_REASON: &str = "serves only the app that started it";

/// Said instead of a bare close when another StarDive's brain holds the port.
pub const ANOTHER_FREEFALL: &str = "another StarDive is running, and its brain serves only the StarDive that started it, \
     so this run sent nothing. Close that StarDive first (on Windows, the \"StarDive brain\" window on the taskbar), \
     then start StarDive again";

fn closed(reason: Option<String>) -> String {
    match reason {
        Some(r) => format!("brain closed the session: {r}"),
        None => "brain closed the session".into(),
    }
}

/// A session refused because another StarDive started the brain gets the
/// plain words; any other error stays as it is.
fn another_freefall(error: String) -> String {
    if error.contains(OWNER_ONLY_REASON) {
        ANOTHER_FREEFALL.into()
    } else {
        error
    }
}

/// Drains the user's input since the last call (the OS monitor).
pub type UserMonitor = Box<dyn FnMut() -> Vec<UserEvent>>;

// Retain enough lightweight (seq, Mapping) entries (~48 B each) to cover slow
// HTTP planner turns (10-30 s) and multi-click batches without evicting the
// source frame's coordinate mapping mid-turn.
const KEEP_FRAMES: usize = 128;
/// Upper bound on retained client diagnostic/session histories (`log`, `said`,
/// `labels`, `results`, `refusals`) so long-lived sessions never grow unbounded.
pub const MAX_HISTORY: usize = 512;

fn push_bounded<V>(vec: &mut Vec<V>, item: V) {
    if vec.len() >= MAX_HISTORY {
        let excess = vec.len() + 1 - MAX_HISTORY;
        vec.drain(..excess);
    }
    vec.push(item);
}

fn url_scheme_prefix(raw: &str) -> Option<String> {
    let text = raw.trim();
    let b = text.as_bytes();
    if b.is_empty() || !b[0].is_ascii_alphabetic() {
        return None;
    }
    let colon = 1 + b[1..]
        .iter()
        .take_while(|c| c.is_ascii_alphanumeric() || matches!(c, b'+' | b'.' | b'-'))
        .count();
    if b.get(colon) != Some(&b':') {
        return None;
    }
    // Single-letter Windows drive paths (`C:\...` / `C:/...`) are folders/paths, not URL schemes.
    if colon == 1 && b.get(2).is_some_and(|&c| c == b'\\' || c == b'/') {
        return None;
    }
    Some(text[..colon].to_ascii_lowercase())
}

fn is_folder_open_query(raw: &str) -> bool {
    let text = raw.trim();
    if text.is_empty() {
        return false;
    }
    let low = text.to_lowercase();
    if matches!(
        low.as_str(),
        "home"
            | "home folder"
            | "主目录"
            | "用户目录"
            | "desktop"
            | "桌面"
            | "documents"
            | "文档"
            | "downloads"
            | "下载"
            | "pictures"
            | "图片"
            | "music"
            | "音乐"
            | "movies"
            | "videos"
            | "视频"
            | "public"
            | "公共"
    ) {
        return true;
    }
    let b = text.as_bytes();
    text == "~"
        || text.starts_with("~/")
        || text.starts_with("~\\")
        || text.starts_with('/')
        || (b.len() >= 3 && b[0].is_ascii_alphabetic() && b[1] == b':' && matches!(b[2], b'\\' | b'/'))
}

fn open_receipt_kind(raw: &str) -> &'static str {
    if let Some(scheme) = url_scheme_prefix(raw) {
        return match scheme.as_str() {
            "mailto" => "draft",
            "http" | "https" => "url",
            _ => "app",
        };
    }
    if is_folder_open_query(raw) {
        return "folder";
    }
    "app"
}

fn open_diag_query_kind(raw: &str) -> &'static str {
    if url_scheme_prefix(raw).is_some() {
        return "url";
    }
    if is_folder_open_query(raw) {
        return "folder";
    }
    if matches!(
        raw.trim().to_lowercase().as_str(),
        "浏览器" | "browser" | "默认浏览器" | "系统默认浏览器" | "default browser"
    ) {
        return "default_browser";
    }
    "app"
}

const POINTER_REFUSAL_HINT: &str =
    "Background pointer input refused. Check that the requested point is inside the target window and unobstructed.";
const KEYBOARD_REFUSAL_HINT: &str = "Background keyboard/text input refused. Check that the target window is still open and the intended field is selected.";

struct InputRefusal {
    cmd_id: String,
    hint: &'static str,
}

/// Only attribute refusals when the plan identifies exactly one input family.
fn refusal_hint(events: &[plan::PlannedEvent]) -> Option<&'static str> {
    let (mut pointer, mut keys) = (false, false);
    for e in events {
        match e {
            plan::PlannedEvent::MouseMove { .. }
            | plan::PlannedEvent::MouseDown { .. }
            | plan::PlannedEvent::MouseUp { .. }
            | plan::PlannedEvent::Scroll { .. } => pointer = true,
            plan::PlannedEvent::KeyDown { .. }
            | plan::PlannedEvent::KeyUp { .. }
            | plan::PlannedEvent::Unicode { .. } => keys = true,
            plan::PlannedEvent::Sleep { .. } => {}
        }
    }
    match (pointer, keys) {
        (true, false) => Some(POINTER_REFUSAL_HINT),
        (false, true) => Some(KEYBOARD_REFUSAL_HINT),
        _ => None,
    }
}

fn frame_captured_at(started: Instant, grab_started: Instant, post_grab: Instant, reported: FrameCaptureTime) -> f64 {
    let pre_grab = grab_started.saturating_duration_since(started).as_secs_f64();
    match reported {
        FrameCaptureTime::Unsupported => pre_grab,
        FrameCaptureTime::Unavailable => 0.0,
        FrameCaptureTime::Known(at) if at > post_grab => 0.0,
        FrameCaptureTime::Known(at) => at.min(grab_started).saturating_duration_since(started).as_secs_f64(),
    }
}

type StateWireKey = (
    Vec<String>,
    Option<String>,
    Option<(i64, i64)>,
    Option<String>,
    Option<(String, String, Option<String>, Option<String>)>,
    Option<bool>,
);

struct CapturedPost {
    at: Option<Instant>,
    via: Option<&'static str>,
}

/// Per-session `cmd_id` deduplicator (symmetric with macOS `SeenCommands.swift`).
///
/// Canonical brain IDs (`c_{:012}` for `n >= 1`, exact round-trip equality so
/// `"c_1"` and `"c_000000000001"` never collide) are stored in sorted disjoint
/// inclusive intervals `[(lo, hi)]` and never evicted during a session.
/// Non-canonical / arbitrary string IDs are stored in a `HashSet` with a
/// generous defensive FIFO cap (`65_536`).
#[derive(Debug)]
pub(crate) struct SeenCommands {
    intervals: Vec<(u64, u64)>,
    other_ids: HashSet<String>,
    other_order: VecDeque<String>,
    other_capacity: usize,
}

impl SeenCommands {
    pub(crate) const DEFAULT_OTHER_CAPACITY: usize = 65_536;

    pub(crate) fn new() -> Self {
        Self::with_other_capacity(Self::DEFAULT_OTHER_CAPACITY)
    }

    pub(crate) fn with_other_capacity(other_capacity: usize) -> Self {
        Self {
            intervals: Vec::new(),
            other_ids: HashSet::new(),
            other_order: VecDeque::new(),
            other_capacity: other_capacity.max(1),
        }
    }

    pub(crate) fn parse_canonical(id: &str) -> Option<u64> {
        let rest = id.strip_prefix("c_")?;
        if rest.len() < 12 {
            return None;
        }
        let bytes = rest.as_bytes();
        if bytes.len() > 12 && bytes[0] == b'0' {
            return None;
        }
        let mut value: u64 = 0;
        for &b in bytes {
            if !b.is_ascii_digit() {
                return None;
            }
            value = value.checked_mul(10)?.checked_add(u64::from(b - b'0'))?;
        }
        (value >= 1).then_some(value)
    }

    /// Returns `true` the first time `id` is seen in this session, `false` on replay.
    pub(crate) fn take(&mut self, id: &str) -> bool {
        if let Some(n) = Self::parse_canonical(id) {
            return self.take_canonical(n);
        }
        if self.other_ids.contains(id) {
            return false;
        }
        let owned = id.to_string();
        self.other_ids.insert(owned.clone());
        self.other_order.push_back(owned);
        if self.other_order.len() > self.other_capacity
            && let Some(evicted) = self.other_order.pop_front()
        {
            self.other_ids.remove(&evicted);
        }
        true
    }

    fn take_canonical(&mut self, n: u64) -> bool {
        if let Some(last) = self.intervals.last_mut() {
            if n >= last.0 && n <= last.1 {
                return false;
            }
            if last.1 < u64::MAX && n == last.1 + 1 {
                last.1 = n;
                return true;
            }
            if n > last.1 {
                self.intervals.push((n, n));
                return true;
            }
        }
        let idx = self.intervals.partition_point(|&(lo, _)| lo <= n);
        let merge_left = if idx > 0 {
            let (_, l_hi) = self.intervals[idx - 1];
            if n <= l_hi {
                return false;
            }
            l_hi < u64::MAX && n == l_hi + 1
        } else {
            false
        };
        let merge_right = if idx < self.intervals.len() {
            let (r_lo, _) = self.intervals[idx];
            n < u64::MAX && n + 1 == r_lo
        } else {
            false
        };
        match (merge_left, merge_right) {
            (true, true) => {
                self.intervals[idx - 1].1 = self.intervals[idx].1;
                self.intervals.remove(idx);
            }
            (true, false) => {
                self.intervals[idx - 1].1 = n;
            }
            (false, true) => {
                self.intervals[idx].0 = n;
            }
            (false, false) => {
                self.intervals.insert(idx, (n, n));
            }
        }
        true
    }

    pub(crate) fn clear(&mut self) {
        self.intervals.clear();
        self.other_ids.clear();
        self.other_order.clear();
    }
}

/// One outstanding Qwen Live Dialogue Consent challenge (1:1 with macOS
/// `ClientSession.PendingConfirmApproval`). Validated on retry by single-use
/// token, 300 s TTL, physical command match (<= 2.5 px for pointer actions),
/// target process identity `(pid, start_time)`, and local AX snapshot without
/// hashing blinking-caret pixels across the spoken wait.
struct PendingDialogueConfirm {
    token: String,
    summary: String,
    verb: &'static str,
    line: String,
    mode: Mode,
    display: u32,
    point: Option<(f64, f64)>,
    drop_point: Option<(f64, f64)>,
    waypoints: Vec<(f64, f64)>,
    is_click: bool,
    is_focus_key: bool,
    is_return_submit: bool,
    is_send_chord: bool,
    recipient: Option<TargetBinding>,
    recipient_supported: bool,
    snapshot: Option<ax_guard::AxTargetSnapshot>,
    min_epoch: Option<u64>,
    physical_takeover_ts: Option<f64>,
    deadline: Instant,
}

fn dialogue_verb_tag(line: &Line) -> &'static str {
    match line {
        Line::Click { .. } => "click",
        Line::Double { .. } => "double",
        Line::Drag { .. } => "drag",
        Line::Press { .. } => "press",
        Line::Hold { .. } => "hold",
        Line::TimedKeys { .. } => "timed_keys",
        Line::Type { .. } => "type",
        _ => "other",
    }
}

/// True for non-acting commands (`wait`, `say`/`done`/`note`/`task`/`inspect`/`point`,
/// `release <key>`/`release all`, and overlay draw/clear/copy annotations) that must NOT wipe
/// an issued Dialogue Consent token (`dialogue_confirm`), matching macOS `ClientSession.pump()`.
fn preserves_dialogue_confirm(line: &str) -> bool {
    if matches!(
        lines::parse(line),
        Ok(Line::Wait { .. } | Line::NoInput { .. } | Line::Release { .. })
    ) {
        return true;
    }
    let trimmed = line.trim();
    if trimmed.eq_ignore_ascii_case("clear") {
        return true;
    }
    let verb = trimmed
        .split(|c: char| !(c.is_ascii_alphabetic() || c == '_'))
        .next()
        .unwrap_or("")
        .to_ascii_lowercase();
    verb == "copy" || freefall_lines::draw::is_draw_verb(&freefall_lines::draw::alias(&verb))
}

fn normalize_focus_role(role: &str) -> String {
    match role.trim() {
        "Edit" => "field".into(),
        "Document" => "document".into(),
        "ComboBox" => "combobox".into(),
        "Button" => "button".into(),
        "Window" => "window".into(),
        other => other.to_ascii_lowercase(),
    }
}

fn points_within_px(a: Option<(f64, f64)>, b: Option<(f64, f64)>, max_px: f64) -> bool {
    match (a, b) {
        (Some((ax, ay)), Some((bx, by))) => (ax - bx).hypot(ay - by) <= max_px,
        (None, None) => true,
        _ => false,
    }
}

fn waypoints_within_px(a: &[(f64, f64)], b: &[(f64, f64)], max_px: f64) -> bool {
    a.len() == b.len()
        && a.iter()
            .zip(b.iter())
            .all(|(&(ax, ay), &(bx, by))| (ax - bx).hypot(ay - by) <= max_px)
}

/// Symmetric Gate 3 continuous-animation re-observation window (`15 s`, `48 px`,
/// strictly newer `frame_seq`, identical non-risky non-generic native AX/UIA control
/// or verified harmless browser/canvas surface with unchanged process & top-level
/// window identity/title/geometry; matches macOS `ClientSession.Gate3AnimatedTargetMemo`).
const ANIMATED_GATE3_TTL: Duration = Duration::from_secs(15);
const ANIMATED_GATE3_MAX_DISTANCE_PX: f64 = 48.0;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Gate3AnimatedKind {
    NamedControl,
    WebCanvasSurface,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct Gate3WindowStamp {
    front_hwnd: u64,
    hit_hwnd: u64,
    owner: TargetBinding,
    bundle: Option<String>,
    title: String,
    bounds: [i32; 4],
}

#[derive(Debug, Clone)]
struct Gate3AnimatedTargetMemo {
    kind: Gate3AnimatedKind,
    point: (f64, f64),
    frame_seq: u32,
    surface_epoch: u64,
    recipient_supported: bool,
    recipient: Option<TargetBinding>,
    window_stamp: Option<Gate3WindowStamp>,
    snapshot: ax_guard::AxTargetSnapshot,
    recorded_at: Instant,
}

fn is_eligible_animated_gate3_target(snap: &ax_guard::AxTargetSnapshot) -> bool {
    if matches!(
        snap.role.as_str(),
        "AXWebArea" | "AXScrollArea" | "AXWindow" | "AXApplication" | "Document" | "Pane" | "Window"
    ) {
        return false;
    }
    if ax_guard::is_generic_or_empty(Some(snap), false) {
        return false;
    }
    if ax_guard::match_risk_keyword(snap, false).is_some() {
        return false;
    }
    if ax_guard::is_high_risk_dialog_text(&snap.dialog) {
        return false;
    }
    true
}

fn is_completely_unlabeled_gate3(snap: &ax_guard::AxTargetSnapshot) -> bool {
    let val = if snap.is_text_role() { "" } else { snap.value.as_str() };
    [snap.title.as_str(), snap.label.as_str(), val, snap.help.as_str()]
        .iter()
        .all(|f| f.trim().is_empty())
}

fn is_web_canvas_gate3_role(role: &str) -> bool {
    matches!(
        role,
        "Document" | "Pane" | "Group" | "Image" | "Custom" | "Control" | "Unknown" | "Text"
    )
}

fn is_unlabeled_control_gate3_role(role: &str) -> bool {
    matches!(role, "Button" | "Hyperlink" | "CheckBox" | "Slider" | "MenuItem")
}

fn named_control_snapshot_matches(lhs: &ax_guard::AxTargetSnapshot, rhs: &ax_guard::AxTargetSnapshot) -> bool {
    if lhs.role != rhs.role
        || lhs.title != rhs.title
        || lhs.label != rhs.label
        || lhs.identifier != rhs.identifier
        || lhs.dialog != rhs.dialog
        || lhs.help != rhs.help
    {
        return false;
    }
    if lhs.title.is_empty() && lhs.label.is_empty() {
        return lhs.value == rhs.value;
    }
    true
}

fn web_canvas_snapshot_matches(lhs: &ax_guard::AxTargetSnapshot, rhs: &ax_guard::AxTargetSnapshot) -> bool {
    lhs.dialog.is_empty() && rhs.dialog.is_empty() && lhs.title == rhs.title && lhs.label == rhs.label
}

fn animated_gate3_kind(snap: &ax_guard::AxTargetSnapshot) -> Option<Gate3AnimatedKind> {
    if ax_guard::match_risk_keyword(snap, false).is_some() {
        return None;
    }
    if ax_guard::is_high_risk_dialog_text(&snap.dialog) {
        return None;
    }
    if is_eligible_animated_gate3_target(snap) {
        return Some(Gate3AnimatedKind::NamedControl);
    }
    if !snap.dialog.trim().is_empty() {
        return None;
    }
    if is_web_canvas_gate3_role(snap.role.as_str()) {
        let has_generic_confirmation_caption =
            ax_guard::is_generic_or_empty(Some(snap), false) && !is_completely_unlabeled_gate3(snap);
        return if has_generic_confirmation_caption {
            None
        } else {
            Some(Gate3AnimatedKind::WebCanvasSurface)
        };
    }
    if is_unlabeled_control_gate3_role(snap.role.as_str()) && is_completely_unlabeled_gate3(snap) {
        return Some(Gate3AnimatedKind::WebCanvasSurface);
    }
    None
}

/// Extract `(front_hwnd, hit_hwnd, front_window_bounds)` from the fixed binary prefix
/// emitted by Windows `review::focus` (`review_stamp`), ignoring the animating element
/// bounds and trailing 64x64 pixel patch. Verifies `front_pid`, `hit_pid`, and process
/// `start_time` all match `expected`.
fn parse_gate3_window_header(raw: &[u8], expected: TargetBinding) -> Option<(u64, u64, [i32; 4])> {
    let w = std::mem::size_of::<usize>();
    let header_len = 5 * w + 8 + 16;
    if raw.len() < header_len {
        return None;
    }
    let read_usize = |slot: usize| -> Option<usize> {
        let start = slot * w;
        let bytes: [u8; std::mem::size_of::<usize>()] = raw.get(start..start + w)?.try_into().ok()?;
        Some(usize::from_le_bytes(bytes))
    };
    let front_hwnd = read_usize(0)? as u64;
    let hit_hwnd = read_usize(2)? as u64;
    let front_pid = read_usize(3)? as u32;
    let hit_pid = read_usize(4)? as u32;
    let start_off = 5 * w;
    let start_time = u64::from_le_bytes(raw.get(start_off..start_off + 8)?.try_into().ok()?);
    let rect_off = start_off + 8;
    let read_i32 = |i: usize| -> Option<i32> {
        let off = rect_off + i * 4;
        Some(i32::from_le_bytes(raw.get(off..off + 4)?.try_into().ok()?))
    };
    let bounds = [read_i32(0)?, read_i32(1)?, read_i32(2)?, read_i32(3)?];
    if front_hwnd == 0
        || hit_hwnd == 0
        || front_pid != expected.pid
        || hit_pid != expected.pid
        || start_time != expected.start_time
        || bounds[2] <= bounds[0]
        || bounds[3] <= bounds[1]
    {
        return None;
    }
    Some((front_hwnd, hit_hwnd, bounds))
}

pub struct Client<T: Transport> {
    dialogue_confirm: Option<PendingDialogueConfirm>,
    dialogue_diagnostics: Vec<(&'static str, Option<&'static str>, Option<i64>)>,
    pub cfg: ClientConfig,
    t: T,
    /// Brain messages read for keepalive, in wire order, until consent is granted.
    pending: VecDeque<String>,
    b: Backends,
    /// Successful button holds when the backend does not identify the button.
    unreported_buttons: plan::Held,
    started: Instant,
    ids: u64,
    pub session: Option<String>,
    seq: u32,
    frames: VecDeque<(u32, Mapping)>,
    frame_times: VecDeque<(u32, f64)>,
    final_gate: Arc<FinalReviewGate>,
    last_open_id: Option<String>,
    last_state_wire: Option<StateWireKey>,
    last_state_sent_at: Option<Instant>,
    arbiter: InputArbiter,
    /// Commands not finished yet, the running one first.
    queue: VecDeque<WireCommand>,
    /// When the `wait` at the front of the queue is over.
    wake: Option<Instant>,
    /// Results not sent yet.
    finished: Vec<CommandResult>,
    stopped: bool,
    interrupted: bool,
    seed_live: bool,
    hosted_qwen_text: bool,
    /// The OS user-input monitor (low-level hooks on Windows), polled between
    /// brain messages and before every command, so takeover and Esc twice
    /// fire while a batch runs.
    monitor: Option<UserMonitor>,
    /// Local-only notes (never sent to the brain or a model).
    pub log: Vec<String>,
    pub said: Vec<String>,
    pub labels: Vec<String>,
    pub results: Vec<CommandResult>,
    /// Monotonic count of command results recorded over the session lifetime
    /// (never shrinks when `results` evicts old entries past `MAX_HISTORY`).
    results_total: usize,
    /// Conservative timestamp of the last real mutating action dispatch, for
    /// post-action FramePacer VIP boundary bypass.
    last_action_posted_at: Option<Instant>,
    /// Conservative capture instant of the last sent frame.
    last_frame_captured_at: Option<Instant>,
    /// Last validated `(display, CapturePlan)` used for cheap 30 FPS local
    /// sampling; `capture_once()` always recomputes live layout & windows
    /// before encoding or sending any frame.
    last_capture_plan: Option<(u32, privacy::CapturePlan)>,
    /// Local Windows diagnostics, kept separate from the session log and wire results.
    refusals: Vec<InputRefusal>,
    /// Optional in-process streaming audio sink for kind 3 (`VoiceOut`) frames.
    voice_output: Option<Box<dyn VoiceOutput>>,
    /// Total kind 3 (`VoiceOut`) binary frames dispatched to `voice_output`.
    voice_frames_received: u64,
    /// Monotonic serial for native overlay pointer animations.
    pointer_serial: u64,
    /// Keep the ID and region together when capture is queued, replaced, or interrupted.
    pending_inspect: Option<FrameRequest>,
    active_inspect: Option<FrameRequest>,
    /// True when the most recent `capture_inspect` call emitted a cropped native ROI frame
    /// (read-only evidence that must not clear full-surface pacer pending state).
    last_inspect_was_roi: bool,
    /// Active frame-hold reason and session-clock start time (reported after 2.0 s sustained hold).
    frames_held: Option<(String, f64)>,
    /// Session-clock timestamp when uninterrupted `CAPTURE_FRAME_HELD` began (0 ms pixel suppression,
    /// 2.0 s wire report debounce matching macOS `Capture.swift:holdReportAfter`).
    frames_held_pending_since: Option<f64>,
    /// Active task ID tracked from `task.updated` (1:1 with macOS `ClientSession.activeTaskID`)
    /// so backend task-scoped state (e.g. last opened browser for follow-up URLs) resets strictly
    /// at task boundaries rather than on recoverable mid-task `let_go()` calls.
    active_task_id: Option<String>,
    /// Set on single physical Esc keydown so the host can fail-close any active confirmation card.
    escape_pressed: bool,
    /// Session-clock timestamp of the most recent `halt()` boundary.
    last_halt_at: Option<f64>,
    /// True when `session.created` confirmed `discard_audio == true`.
    brain_discard_audio: bool,
    /// True only after `start()` verified the brain's HMAC `owner_proof` against a non-blank `owner_token`.
    brain_verified: bool,
    /// True while a physical user takeover or explicit Stop Task is pending a new turn/listening boundary.
    /// Separate from sticky `interrupted` (which `runner.rs` inspects at task exit).
    takeover_pending: bool,
    /// Coalesces duplicate back-to-back `app.quit` frames on the same session.
    app_quit_dispatched: bool,
    /// Unlimited per-session canonical monotonic `cmd_id` deduplicator with
    /// compressed interval storage (matching macOS `SeenCommands.swift`).
    seen_cmd_ids: SeenCommands,
    /// Most recent finished command ID (updated only after a command finishes).
    last_finished_cmd_id: Option<String>,
    /// `last_finished_cmd_id` at the time `last_ax_focus` was refreshed.
    last_ax_focus_cmd_id: Option<String>,
    /// Local display/window/control proof only while awaiting a choice.
    question_focus: Option<clarification::QuestionFocus>,
    /// Most recent non-password keyboard focus metadata, the probe frontmost state
    /// observed when it was read, and its timestamp (5 s TTL, never password).
    last_ax_focus: Option<(crate::protocol::AxFocus, Option<Option<TargetBinding>>, Instant)>,
    /// Most recent `(owner, timestamp)` a high-risk dialog was observed (`DIALOG_HINT_TTL` = 750 ms)
    /// so Gate 4 AX timeouts fail closed on that process even on non-sensitive turns.
    last_high_risk_dialog: Option<(Option<TargetBinding>, Instant)>,
    /// Last simple click vetoed by Gate 3 pixel mutation on an identified non-risky control
    /// or verified harmless web/canvas surface so a strictly newer re-observed click on
    /// continuous animation does not deadlock `replan_loop`.
    gate3_animated_memo: Option<Gate3AnimatedTargetMemo>,
    /// Monotonic surface epoch bumped whenever display geometry, capture scope, or
    /// sleep/lock state resets (matches macOS `ClientSession.surfaceEpoch`).
    surface_epoch: u64,
    /// Displays asleep, screen locked, or user session inactive (`CAP-LIFE-01`, symmetric
    /// with macOS `ClientSession.displayAsleep`/`screenLocked`/`sessionInactive`).
    display_asleep: bool,
    screen_locked: bool,
    session_inactive: bool,
    /// Optional cross-thread host signal (e.g. Windows `session_lock.rs`) OR'd into `screens_asleep()`.
    external_screen_unavailable: Option<Arc<AtomicBool>>,
}

impl<T: Transport> Client<T> {
    pub fn new(cfg: ClientConfig, t: T, mut b: Backends) -> Self {
        let started = Instant::now();
        let final_gate = Arc::new(FinalReviewGate::with_takeover_cooldown(cfg.takeover_cooldown_secs));
        if let Some(overlay) = b.overlay.as_mut() {
            overlay.attach_final_gate(Arc::clone(&final_gate), started, cfg.mode == Mode::Drive);
        }
        Client {
            cfg,
            t,
            pending: VecDeque::new(),
            b,
            unreported_buttons: plan::Held::default(),
            started,
            ids: 0,
            session: None,
            seq: 0,
            frames: VecDeque::new(),
            dialogue_confirm: None,
            dialogue_diagnostics: Vec::new(),
            frame_times: VecDeque::new(),
            final_gate,
            last_open_id: None,
            last_state_wire: None,
            last_state_sent_at: None,
            arbiter: InputArbiter::new(),
            queue: VecDeque::new(),
            wake: None,
            finished: Vec::new(),
            stopped: false,
            interrupted: false,
            seed_live: false,
            hosted_qwen_text: false,
            monitor: None,
            log: Vec::new(),
            said: Vec::new(),
            labels: Vec::new(),
            results: Vec::new(),
            results_total: 0,
            last_action_posted_at: None,
            last_frame_captured_at: None,
            last_capture_plan: None,
            refusals: Vec::new(),
            voice_output: None,
            voice_frames_received: 0,
            pointer_serial: 0,
            pending_inspect: None,
            active_inspect: None,
            last_inspect_was_roi: false,
            frames_held: None,
            frames_held_pending_since: None,
            active_task_id: None,
            escape_pressed: false,
            last_halt_at: None,
            brain_discard_audio: false,
            brain_verified: false,
            takeover_pending: false,
            app_quit_dispatched: false,
            seen_cmd_ids: SeenCommands::new(),
            last_finished_cmd_id: None,
            last_ax_focus_cmd_id: None,
            last_ax_focus: None,
            question_focus: None,
            last_high_risk_dialog: None,
            gate3_animated_memo: None,
            surface_epoch: 0,
            display_asleep: false,
            screen_locked: false,
            session_inactive: false,
            external_screen_unavailable: None,
        }
    }

    pub fn now(&self) -> f64 {
        self.started.elapsed().as_secs_f64()
    }

    pub fn started_at(&self) -> Instant {
        self.started
    }

    pub fn final_gate(&self) -> Arc<FinalReviewGate> {
        Arc::clone(&self.final_gate)
    }

    pub fn set_final_gate(&mut self, gate: Arc<FinalReviewGate>) {
        if let Some(overlay) = self.b.overlay.as_mut() {
            overlay.attach_final_gate(Arc::clone(&gate), self.started, self.cfg.mode == Mode::Drive);
        }
        self.final_gate = gate;
        self.sync_agent_busy(false);
    }

    fn sync_agent_busy(&self, executing: bool) {
        let busy = self.cfg.mode == Mode::Drive
            && (executing
                || !self.queue.is_empty()
                || !self.b.input.held().is_empty()
                || !self.unreported_buttons.is_empty());
        self.final_gate.set_agent_busy(busy);
    }

    fn captured_ts_for(&self, seq: Option<u32>) -> Option<f64> {
        let seq = seq?;
        self.frame_times
            .iter()
            .rev()
            .find(|(s, _)| *s == seq)
            .map(|(_, ts)| *ts)
    }

    pub fn stopped(&self) -> bool {
        self.stopped || self.final_gate.stopped()
    }

    pub fn interrupted(&self) -> bool {
        self.interrupted
    }

    /// Attach a shared cross-thread flag driven by OS power/lock listeners so late
    /// commands are rejected immediately with canonical zero-delivery `screen_unavailable`.
    pub fn bind_screen_unavailable(&mut self, flag: Arc<AtomicBool>) {
        self.external_screen_unavailable = Some(flag);
    }

    /// True when the display is asleep, the screen is locked, or the OS user session is inactive
    /// (symmetric with macOS `ClientSession.screensAsleep`).
    pub fn screens_asleep(&self) -> bool {
        self.display_asleep
            || self.screen_locked
            || self.session_inactive
            || self
                .external_screen_unavailable
                .as_ref()
                .is_some_and(|flag| flag.load(Ordering::Acquire))
    }

    fn on_screen_unavailable_transition(&mut self) {
        self.wake = None;
        self.clear_pending_inspect();
        self.dialogue_confirm = None;
        self.last_ax_focus = None;
        self.question_focus = None;
        self.last_high_risk_dialog = None;
        self.gate3_animated_memo = None;
        if !self.queue.is_empty() {
            let at = self.now();
            while let Some(skipped) = self.queue.pop_front() {
                self.finished.push(CommandResult {
                    cmd_id: skipped.cmd_id,
                    ok: false,
                    at,
                    error: Some("screen_unavailable".into()),
                    observed: json!({ "via": "none", "posted": "0" }),
                });
            }
        }
        if !self.b.input.held().is_empty() || !self.unreported_buttons.is_empty() {
            self.release_input();
        }
        self.sync_agent_busy(false);
        if let Some(overlay) = self.b.overlay.as_mut() {
            overlay.clear();
        }
    }

    fn reject_commands_screen_unavailable(&mut self, cmds: &[WireCommand]) -> Result<(), String> {
        self.on_screen_unavailable_transition();
        let at = self.now();
        for cmd in cmds {
            if !cmd.cmd_id.is_empty() && !self.seen_cmd_ids.take(&cmd.cmd_id) {
                continue;
            }
            self.finished.push(CommandResult {
                cmd_id: cmd.cmd_id.clone(),
                ok: false,
                at,
                error: Some("screen_unavailable".into()),
                observed: json!({ "via": "none", "posted": "0" }),
            });
        }
        self.send_results()
    }

    /// Convenience setter matching macOS `ClientSession.screensAsleep`: setting `true` marks
    /// the display asleep; setting `false` clears all local screen-availability gates.
    pub fn set_screens_asleep(&mut self, asleep: bool) {
        let was_asleep = self.screens_asleep();
        if asleep {
            self.display_asleep = true;
        } else {
            self.display_asleep = false;
            self.screen_locked = false;
            self.session_inactive = false;
        }
        if !was_asleep && self.screens_asleep() {
            self.on_screen_unavailable_transition();
        }
    }

    pub fn set_display_asleep(&mut self, asleep: bool) {
        let was_asleep = self.screens_asleep();
        self.display_asleep = asleep;
        if !was_asleep && self.screens_asleep() {
            self.on_screen_unavailable_transition();
        }
    }

    pub fn set_screen_locked(&mut self, locked: bool) {
        let was_asleep = self.screens_asleep();
        self.screen_locked = locked;
        if !was_asleep && self.screens_asleep() {
            self.on_screen_unavailable_transition();
        }
    }

    pub fn set_session_inactive(&mut self, inactive: bool) {
        let was_asleep = self.screens_asleep();
        self.session_inactive = inactive;
        if !was_asleep && self.screens_asleep() {
            self.on_screen_unavailable_transition();
        }
    }

    pub fn brain_discard_audio(&self) -> bool {
        self.brain_discard_audio
    }

    pub fn take_escape_pressed(&mut self) -> bool {
        std::mem::take(&mut self.escape_pressed)
    }

    pub fn take_post_interrupt_boundary(&mut self) -> Option<f64> {
        self.last_halt_at.take()
    }

    pub fn has_pending_frame(&mut self) -> bool {
        self.b.capture.has_pending_frame()
    }

    fn shared_display_pointer(&mut self) -> Option<Point> {
        let ptr = self.b.probe.pointer()?;
        let rounded = Point {
            x: ptr.x.round(),
            y: ptr.y.round(),
        };
        let inside = self.b.capture.verify_display().is_ok()
            && self
                .b
                .capture
                .display_bounds(self.cfg.scope.display())
                .is_some_and(|bounds| {
                    privacy::point_in_bounds(ptr, bounds) && privacy::point_in_bounds(rounded, bounds)
                });
        inside.then_some(rounded)
    }

    fn active_ax_focus(&self, probe_front: Option<Option<TargetBinding>>) -> Option<crate::protocol::AxFocus> {
        if self.frames_held.is_some() || self.stopped || probe_front == Some(None) {
            return None;
        }
        self.last_ax_focus
            .as_ref()
            .filter(|(_, recorded_front, at)| *recorded_front == probe_front && at.elapsed() < clarification::FOCUS_TTL)
            .map(|(f, _, _)| f.clone())
    }

    /// Publish `client.state` with live cursor position, held keys, and scoped
    /// frontmost app on the single shared display (matching macOS `ClientSession.publishState`).
    pub fn sync_state(&mut self) -> Result<(), String> {
        self.sync_question_state(false)
    }

    fn sync_question_state(&mut self, submitting: bool) -> Result<(), String> {
        if self.screens_asleep() {
            self.question_focus = None;
            self.last_ax_focus = None;
            return Ok(());
        }
        let held = self.b.input.held();
        let held_reason = self.frames_held.as_ref().map(|(why, _)| why.clone());
        let prev_had_state = self
            .last_state_wire
            .as_ref()
            .is_some_and(|k| k.1.is_some() || k.2.is_some() || k.3.is_some() || k.4.is_some());
        let mut probe_front = self.b.probe.frontmost();
        let mut editing_reply = None;
        if self.question_focus.is_some() {
            editing_reply = self.refresh_question_focus(probe_front, submitting);
            // A bounded read can still race a foreground change.
            let after = self.b.probe.frontmost();
            if after != probe_front {
                self.question_focus = None;
                self.last_ax_focus = None;
                editing_reply = None;
                probe_front = after;
            }
        }
        let frontmost = probe_front.flatten();
        // Ordinary focus is read once after a finished command. When the frontmost window
        // is on an unshared display (`Some(None)`), never query UIA focus and drop any
        // cached focus immediately.
        if probe_front == Some(None) {
            self.last_ax_focus = None;
            if self.last_finished_cmd_id != self.last_ax_focus_cmd_id {
                self.last_ax_focus_cmd_id = self.last_finished_cmd_id.clone();
            }
        } else if self.frames_held.is_none()
            && !self.stopped
            && self.last_finished_cmd_id.is_some()
            && self.last_finished_cmd_id != self.last_ax_focus_cmd_id
        {
            self.last_ax_focus_cmd_id = self.last_finished_cmd_id.clone();
            let focus_out = self.b.ax.review_focused(None);
            if let Some(snap) = focus_out.snapshot() {
                if ax_guard::is_high_risk_dialog_text(&snap.dialog) {
                    self.last_high_risk_dialog = Some((frontmost, Instant::now()));
                } else if (snap.dialog.is_empty() || ax_guard::is_backs_out(snap))
                    && self
                        .last_high_risk_dialog
                        .as_ref()
                        .is_some_and(|(o, _)| *o == frontmost)
                {
                    self.last_high_risk_dialog = None;
                }
                self.last_ax_focus = clarification::wire_focus(snap, self.last_finished_cmd_id.clone())
                    .map(|focus| (focus, probe_front, Instant::now()));
            } else {
                self.last_ax_focus = None;
            }
        }
        let ax_focus_key = self
            .active_ax_focus(probe_front)
            .map(|f| (f.role, f.title, f.context, f.after_cmd));
        let wire_bundle = self.resolve_frontmost_bundle(frontmost);
        let inside_ptr = self.shared_display_pointer();

        let Some(rounded) = inside_ptr else {
            if !prev_had_state && held_reason.is_none() && wire_bundle.is_none() && ax_focus_key.is_none() {
                return Ok(());
            }
            let key = (
                held.clone(),
                wire_bundle,
                None,
                held_reason,
                ax_focus_key,
                editing_reply,
            );
            if self.last_state_wire.as_ref() == Some(&key) {
                return Ok(());
            }
            self.last_state_wire = Some(key);
            self.last_state_sent_at = Some(Instant::now());
            return self.send_state_wire(held, None, probe_front, editing_reply);
        };
        let key = (
            held.clone(),
            wire_bundle,
            Some((rounded.x as i64, rounded.y as i64)),
            held_reason,
            ax_focus_key,
            editing_reply,
        );
        let stale = self
            .last_state_sent_at
            .is_none_or(|t| t.elapsed() >= Duration::from_secs(1));
        if !stale && self.last_state_wire.as_ref() == Some(&key) {
            return Ok(());
        }
        self.last_state_wire = Some(key);
        self.last_state_sent_at = Some(Instant::now());
        self.send_state_wire(held, Some(rounded), probe_front, editing_reply)
    }

    /// Force-publish `client.state` bypassing unchanged-state deduplication
    /// (1:1 with macOS `ClientSession.publishState(force: true)` after `open` app).
    pub fn sync_state_force(&mut self) -> Result<(), String> {
        self.last_state_wire = None;
        self.last_state_sent_at = None;
        self.sync_state()
    }

    fn resolve_frontmost_bundle(&self, frontmost: Option<TargetBinding>) -> Option<String> {
        if self.cfg.mode != Mode::Drive || self.frames_held.is_some() || self.stopped {
            return None;
        }
        frontmost
            .and_then(|b| self.b.probe.frontmost_bundle(b))
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty() && s.len() <= 255)
    }
    fn send(&mut self, kind: &str, data: &impl Serialize) -> Result<(), String> {
        self.ids += 1;
        let text = encode(kind, self.session.as_deref(), self.now(), self.ids, data);
        self.t.send_text(text)
    }

    fn send_frame_meta(&mut self, data: &FrameMeta) -> Result<(), String> {
        self.ids += 1;
        let text = encode(ev::FRAME_META, self.session.as_deref(), self.now(), self.ids, data);
        self.t.send_frame_meta(text)
    }

    pub fn transport(&self) -> &T {
        &self.t
    }

    pub fn transport_mut(&mut self) -> &mut T {
        &mut self.t
    }

    pub fn set_voice_output(&mut self, output: Box<dyn VoiceOutput>) {
        self.voice_output = Some(output);
    }

    pub fn flush_voice(&mut self) {
        if let Some(voice) = self.voice_output.as_mut() {
            voice.flush();
        }
    }

    pub fn voice_frames_received(&self) -> u64 {
        self.voice_frames_received
    }

    /// Monotonic total of command results recorded by this client, safe for
    /// incremental change detection even after `results` hits `MAX_HISTORY`.
    pub fn results_total(&self) -> usize {
        self.results_total
    }

    /// Drain closed-vocabulary zero-PII Dialogue Consent diagnostic events
    /// (`(event, op, code)`) recorded since the previous call.
    pub fn drain_dialogue_diagnostics(&mut self) -> Vec<(&'static str, Option<&'static str>, Option<i64>)> {
        std::mem::take(&mut self.dialogue_diagnostics)
    }

    fn push_dialogue_diag(&mut self, event: &'static str, op: Option<&'static str>, code: Option<i64>) {
        if self.dialogue_diagnostics.len() >= 32 {
            self.dialogue_diagnostics.remove(0);
        }
        self.dialogue_diagnostics.push((event, op, code));
    }

    /// Clear stopped/interrupted state before starting a fresh task or live call
    /// on a persistent WebSocket session.
    pub fn reset_stopped_for_new_run(&mut self) {
        self.stopped = false;
        self.interrupted = false;
        self.takeover_pending = false;
        self.last_state_wire = None;
        self.last_state_sent_at = None;
        self.clear_observations();
        self.arbiter.reset();
        self.queue.clear();
        self.wake = None;
        self.finished.clear();
        self.clear_pending_inspect();
        self.sync_active_task(None);
        self.sync_agent_busy(false);
    }

    fn sync_active_task(&mut self, next: Option<String>) {
        if self.active_task_id != next {
            self.active_task_id = next;
            self.b.input.set_task_id(self.active_task_id.as_deref());
        }
    }

    fn clear_pending_inspect(&mut self) {
        self.pending_inspect = None;
        self.active_inspect = None;
    }

    /// True when the last `capture_inspect` call emitted a cropped ROI frame rather
    /// than a full-surface frame.
    pub fn last_inspect_was_roi(&self) -> bool {
        self.last_inspect_was_roi
    }

    /// Take any coalesced `frame.request(max_edge[, region])` waiting for immediate capture.
    pub fn take_pending_inspect(&mut self) -> Option<u32> {
        self.active_inspect = self.pending_inspect.take();
        self.active_inspect.map(|req| req.max_edge)
    }

    /// True when a `frame.request` is queued and should bypass pacing cooldown.
    pub fn has_pending_inspect(&self) -> bool {
        self.pending_inspect.is_some()
    }

    pub fn set_pointer_tolerance(&mut self, value: safety::PointerTolerance) {
        self.arbiter.set_tolerance(value);
    }

    /// Send `session.create` and wait for `session.created`.
    pub fn start(&mut self, timeout: Duration) -> Result<SessionCreated, String> {
        self.dialogue_confirm = None;
        self.frames_held = None;
        self.frames_held_pending_since = None;
        self.seen_cmd_ids.clear();
        self.last_finished_cmd_id = None;
        self.last_ax_focus_cmd_id = None;
        self.last_ax_focus = None;
        self.question_focus = None;
        self.last_high_risk_dialog = None;
        self.gate3_animated_memo = None;
        self.interrupted = false;
        self.takeover_pending = false;
        self.brain_verified = false;
        self.app_quit_dispatched = false;
        let modes = vec![self.cfg.mode];
        let mut capabilities = vec![CAPABILITIES[0].to_string()];
        if self.b.capture.supports_tile_grid() {
            capabilities.push("vision.tile_grid".into());
        }
        if self.b.capture.supports_frame_inspect() {
            capabilities.push("frame.inspect".into());
            if self.b.capture.supports_frame_inspect_region() {
                capabilities.push("frame.inspect.region".into());
                capabilities.push("frame.inspect.id".into());
            }
        }
        if self.cfg.mode == Mode::Drive && self.b.input.supports_timed_keys() {
            capabilities.push("input.timed_keys.v1".into());
        }
        if self.cfg.platform.as_deref() == Some("windows")
            && self.cfg.mode == Mode::Drive
            && self.cfg.owner_token.is_some()
            && self.b.input.supports_open_app()
        {
            capabilities.push("input.open_app".into());
        }
        if self.local_review_enabled() {
            capabilities.push("input.local_confirm".into());
        }
        if self.b.overlay.as_ref().is_some_and(|o| o.supports_norm1000()) {
            capabilities.push("ink.norm1000".into());
        }
        if self.cfg.platform.as_deref() == Some("windows") && self.b.overlay.as_ref().is_some_and(|o| o.supports_draw())
        {
            capabilities.push("draw".into());
        }
        if self.cfg.draw_visible && self.b.overlay.as_ref().is_some_and(|o| o.supports_draw()) {
            capabilities.push("draw.visible".into());
        }
        if self.cfg.advertise_live {
            capabilities.push(CAPABILITIES[1].to_string()); // "live"
            capabilities.push(CAPABILITIES[2].to_string()); // "voice.out"
            if self.cfg.advertise_seed_direct && self.cfg.owner_token.is_some() && self.cfg.mode == Mode::Drive {
                capabilities.push("seed.direct".into());
                if self.cfg.advertise_jev {
                    capabilities.push("seed.jev".into());
                }
            }
        }
        if self.cfg.advertise_ui_surface {
            capabilities.push("ui.surface.v1".into());
            if self.cfg.advertise_ui_pinned {
                capabilities.push("ui.pinned.v1".into());
            }
        }
        if self.cfg.allows_app_quit && self.cfg.owner_token.as_deref().is_some_and(|t| !t.trim().is_empty()) {
            capabilities.push(ev::APP_QUIT.into());
        }
        // Strict single-screen isolation: announce ONLY the selected display.
        // Never fall back to another (unshared) display if the selected one is missing.
        let selected = self.cfg.scope.display();
        let all_displays = self.b.capture.displays();
        let displays = match all_displays.iter().find(|d| d.id == selected).cloned() {
            Some(d) => vec![d],
            None => Vec::new(),
        };
        let mut create = SessionCreate {
            client: self.cfg.client_name.clone(),
            displays,
            modes,
            mode: self.cfg.mode,
            input_backend: self.b.input.name().into(),
            capabilities,
            confirmations: self.cfg.confirmations,
            platform: self.cfg.platform.clone(),
            app_notes: None,
            owner_nonce: None,
            owner_proof: None,
        };
        let mut expected = None;
        if let Some(token) = &self.cfg.owner_token {
            let nonce = owner::random_hex()?;
            create.owner_proof = Some(owner::proof(token, owner::Role::App, &nonce));
            expected = Some(owner::proof(token, owner::Role::Brain, &nonce));
            create.owner_nonce = Some(nonce);
        }
        self.send(ev::SESSION_CREATE, &create)?;
        let deadline = Instant::now() + timeout;
        let Some(expected) = expected else {
            while Instant::now() < deadline {
                let event = self.pump(deadline - Instant::now()).map_err(another_freefall)?;
                if let Some(BrainEvent::SessionCreated(c)) = event {
                    return Ok(c);
                }
            }
            return Err("no session.created from the brain".into());
        };
        // Until the brain proves the token, nothing it sends is acted on:
        // only session.created is read and every other event is dropped (no
        // command runs, no element table or confirmation reply goes out), as
        // in the Mac app. A brain started with token closes a session that
        // does not prove it; one that does not answer is no more ours.
        while Instant::now() < deadline {
            if self.final_gate.stopped() {
                return Err("mode_unavailable: stopped".into());
            }
            let remaining = deadline.saturating_duration_since(Instant::now());
            let wait = if self.final_gate.run().is_some() {
                remaining.min(Duration::from_millis(25))
            } else {
                remaining
            };
            let text = match self.t.recv(wait) {
                Ok(None) | Ok(Some(Incoming::Binary(_))) => continue,
                Ok(Some(Incoming::Text(t))) => t,
                Ok(Some(Incoming::Closed)) => {
                    let why = closed(self.t.close_reason());
                    return Err(another_freefall(format!("{NOT_OURS} ({why})")));
                }
                Err(e) => return Err(format!("{NOT_OURS} ({e})")),
            };
            let Ok(BrainEvent::SessionCreated(c)) = BrainEvent::parse(&text) else {
                continue;
            };
            if !c.owner_proof.as_deref().is_some_and(|p| owner::matches(p, &expected)) {
                return Err(NOT_OURS.into());
            }
            if self.cfg.owner_token.as_deref().is_some_and(|t| !t.trim().is_empty()) {
                self.brain_verified = true;
            }
            self.handle(&BrainEvent::SessionCreated(c.clone()))?;
            return Ok(c);
        }
        Err(format!("{NOT_OURS} (no session.created from the brain)"))
    }

    pub fn send_text(&mut self, text: &str) -> Result<(), String> {
        self.send_text_with_live_provider(text, None)
    }

    pub fn send_text_with_live_provider(&mut self, text: &str, live_provider: Option<&str>) -> Result<(), String> {
        if self.question_focus.is_some() {
            // Publish handback (or loss of focus) in wire order before the answer.
            self.sync_question_state(true)?;
        }
        let mut payload = json!({ "text": text });
        if let Some(ptr) = self.shared_display_pointer() {
            payload["pointer"] = json!(brain::Point { x: ptr.x, y: ptr.y });
        }
        let provider = live_provider.map(str::trim).filter(|p| !p.is_empty());
        if let Some(provider) = provider {
            payload["live_provider"] = json!(provider);
        }
        self.send(ev::INPUT_TEXT_APPEND, &payload)?;
        self.takeover_pending = false;
        self.hosted_qwen_text = provider == Some("raixis-realtime:qwen3.8-omni-flash-realtime");
        Ok(())
    }

    /// Send one raw 24 kHz mono PCM16LE microphone frame (`MediaKind::AudioIn`, kind 2).
    pub fn send_audio_pcm16(&mut self, seq: u32, pcm: &[u8]) -> Result<(), String> {
        self.t
            .send_binary(media::encode(MediaKind::AudioIn, self.now(), seq, pcm))
    }

    /// Finish a task-dispatching recording (`input.audio.end`), attaching the
    /// shared-display-filtered live pointer unless `discard` is true.
    pub fn end_audio(&mut self, discard: bool) -> Result<(), String> {
        let pointer = if discard {
            None
        } else {
            self.shared_display_pointer().map(|p| brain::Point { x: p.x, y: p.y })
        };
        self.send(
            ev::INPUT_AUDIO_END,
            &brain::InputAudioEnd {
                pointer,
                discard: discard.then_some(true),
                transcribe_only: None,
            },
        )
    }

    /// Finish a recording without authorizing a task (`maxProperties: 1` when `transcribe_only` is set).
    pub fn request_transcript(&mut self, model: String) -> Result<(), String> {
        self.send(
            ev::INPUT_AUDIO_END,
            &brain::InputAudioEnd {
                pointer: None,
                discard: None,
                transcribe_only: Some(model),
            },
        )
    }

    /// Send `memory.set` to synchronize or revoke user memory in the resident brain.
    ///
    /// Mirrors macOS `ClientSession.setMemory(_:enabled:clear:)`:
    /// - Sending `text = ""` with `enabled = None, clear = None` disables memory and
    ///   cascade-clears short-term history, `VoiceContext`, and the StarDive 4-table store.
    /// - Passing `clear = Some(true)` wipes session and managed fast-brain memory immediately
    ///   while honoring `enabled`.
    pub fn send_memory_set(&mut self, text: &str, enabled: Option<bool>, clear: Option<bool>) -> Result<(), String> {
        self.question_focus = None;
        let capped: String = text.chars().take(MAX_MEMORY_CHARS).collect();
        let payload = brain::MemorySet {
            text: capped,
            enabled,
            clear,
        };
        self.send(ev::MEMORY_SET, &payload)
    }

    fn local_review_enabled(&self) -> bool {
        self.cfg.platform.as_deref() == Some("windows")
            && self.cfg.owner_token.is_some()
            && self.cfg.confirm == ConfirmPolicy::Defer
            && self.cfg.confirm_risky
            && self.cfg.mode == Mode::Drive
    }

    /// Answer a pending `confirm.request` (used when `ConfirmPolicy::Defer` is active).
    pub fn send_confirm_reply(&mut self, confirm_id: &str, approved: bool) -> Result<(), String> {
        if approved && self.stopped() {
            return Err("mode_unavailable: stopped".into());
        }
        self.send(
            ev::CONFIRM_REPLY,
            &ConfirmReply {
                confirm_id: confirm_id.to_string(),
                approved,
            },
        )
    }

    /// Forward a structured `ui.action` emitted from a declarative micro-surface.
    pub fn send_ui_action(&mut self, action: &UiAction) -> Result<(), String> {
        self.send(ev::UI_ACTION, action)
    }

    /// Ask the brain to insert `text` into the focused field through the safety gate (`answer.insert`).
    pub fn send_answer_insert(&mut self, text: &str) -> Result<(), String> {
        let trimmed: String = text.trim().chars().take(2000).collect();
        if trimmed.is_empty() {
            return Err("empty answer insert".into());
        }
        self.send(ev::ANSWER_INSERT, &brain::AnswerInsert { text: trimmed })
    }

    /// Start live voice mode over the persistent WebSocket connection.
    pub fn start_live(&mut self, provider: Option<&str>, speak: bool) -> Result<(), String> {
        self.start_live_inner(provider, speak, true)
    }

    /// Resume live voice listening during an active task without resetting
    /// the epoch floor.
    pub fn resume_live(&mut self, provider: Option<&str>, speak: bool) -> Result<(), String> {
        self.start_live_inner(provider, speak, false)
    }

    fn start_live_inner(&mut self, provider: Option<&str>, speak: bool, reset_epoch: bool) -> Result<(), String> {
        let payload = brain::LiveStart {
            provider: provider.map(str::to_string),
            speak: Some(speak),
            record_replay: None,
        };
        if reset_epoch {
            self.final_gate.reset_epoch_for_new_live_run();
        }
        self.hosted_qwen_text = false;
        if let Err(err) = self.send(ev::LIVE_START, &payload) {
            self.seed_live = false;
            return Err(err);
        }
        self.seed_live = true;
        Ok(())
    }

    /// Discard any partial audio buffered in the brain on mute/idle-silence
    /// when `session.created.discard_audio == true` (1:1 macOS `discardAudio`).
    pub fn discard_live_audio(&mut self) -> Result<(), String> {
        if !self.brain_discard_audio {
            return Ok(());
        }
        self.send(
            ev::INPUT_AUDIO_END,
            &brain::InputAudioEnd {
                pointer: None,
                discard: Some(true),
                transcribe_only: None,
            },
        )
    }

    /// Stop live voice listening. Pass `keep_task = true` to pause audio capture/upload
    /// while letting an in-flight task run to completion.
    pub fn stop_live(&mut self, keep_task: bool) -> Result<(), String> {
        self.flush_voice();
        if !keep_task {
            self.question_focus = None;
            self.seed_live = false;
            self.hosted_qwen_text = false;
            self.clear_pending_inspect();
            self.sync_active_task(None);
        }
        let payload = brain::LiveStop {
            keep_task: keep_task.then_some(true),
        };
        self.send(ev::LIVE_STOP, &payload)
    }

    /// Reserve a unique envelope for the desktop's independent stop path.
    /// No command or release is claimed before its outcome is known.
    pub fn emergency_notice(&mut self) -> impl FnOnce() -> String + Send + use<T> {
        self.ids += 1;
        let (id, session, start) = (self.ids, self.session.clone(), self.started);
        move || {
            encode(
                ev::INPUT_NACK,
                session.as_deref(),
                start.elapsed().as_secs_f64(),
                id,
                &InputNack {
                    scope: NackScope::Escape,
                    reason: Some(NackReason::Escape),
                    cmd_ids: vec![],
                    released: vec![],
                },
            )
        }
    }

    /// Trigger an immediate user-initiated hard stop (same wire path as Esc twice):
    /// releases held input, flushes downlink audio, clears queued commands, and
    /// sends `computer.input.nack(escape)`.
    pub fn send_user_stop(&mut self) -> Result<(), String> {
        if self.stopped {
            return Ok(());
        }
        self.stopped = true;
        self.hosted_qwen_text = false;
        self.clear_observations();
        self.pending.clear();
        self.halt(NackScope::Escape, Some(NackReason::Escape))
    }

    /// A deliberate task-only interruption keeps the microphone state and frame ring intact.
    pub fn stop_live_task(&mut self) -> Result<(), String> {
        if self.stopped() {
            return Ok(());
        }
        self.interrupted = true;
        self.takeover_pending = true;
        self.clear_transient_observations();
        self.sync_active_task(None);
        self.halt(NackScope::UserInput, Some(NackReason::ExplicitStop))
    }

    /// Display sleep or lock halts active work with `reason = "sleep"` so the brain never auto-resumes.
    pub fn on_display_sleep(&mut self) -> Result<(), String> {
        let has_active = !self.queue.is_empty() || self.active_task_id.is_some() || self.dialogue_confirm.is_some();
        if !has_active || self.stopped() {
            return Ok(());
        }
        self.interrupted = true;
        self.takeover_pending = true;
        self.clear_transient_observations();
        self.sync_active_task(None);
        self.halt(NackScope::UserInput, Some(NackReason::Sleep))
    }

    fn clear_transient_observations(&mut self) {
        self.dialogue_confirm = None;
        self.last_ax_focus = None;
        self.question_focus = None;
        self.last_ax_focus_cmd_id = None;
        self.last_high_risk_dialog = None;
        self.gate3_animated_memo = None;
        self.clear_pending_inspect();
        self.last_open_id = None;
        self.last_action_posted_at = None;
    }

    fn clear_observations(&mut self) {
        self.clear_transient_observations();
        self.surface_epoch = self.surface_epoch.wrapping_add(1);
        self.frames.clear();
        self.frame_times.clear();
        self.last_capture_plan = None;
        self.last_frame_captured_at = None;
        self.last_state_wire = None;
        self.last_state_sent_at = None;
    }

    fn halt_silent(&mut self) {
        self.flush_voice();
        let _ = self.release_input();
        self.wake = None;
        self.queue.clear();
        self.clear_pending_inspect();
        self.sync_active_task(None);
        self.sync_agent_busy(false);
        if let Some(overlay) = self.b.overlay.as_mut() {
            overlay.clear();
        }
        if self.seed_live || self.final_gate.has_observed_epoch() {
            self.final_gate.advance_epoch_floor();
        }
    }

    fn accept_app_quit(&mut self, quit: &crate::protocol::brain::AppQuit) -> bool {
        if !self.cfg.allows_app_quit
            || !self.brain_verified
            || !self.cfg.owner_token.as_deref().is_some_and(|t| !t.trim().is_empty())
            || self.stopped()
            || self.screens_asleep()
            || self.takeover_pending
            || self.final_gate.in_takeover_cooldown(self.now())
            || self.app_quit_dispatched
            || !matches!(
                quit.reason,
                None | Some(crate::protocol::brain::AppQuitReason::UserRequest)
            )
        {
            return false;
        }
        self.app_quit_dispatched = true;
        self.halt_silent();
        true
    }

    fn halt(&mut self, scope: NackScope, reason: Option<NackReason>) -> Result<(), String> {
        self.question_focus = None;
        if scope == NackScope::UserInput {
            self.takeover_pending = true;
        }
        self.flush_voice();
        let released = self.release_input();
        self.wake = None;
        let cmd_ids: Vec<String> = self.queue.drain(..).map(|c| c.cmd_id).collect();
        self.sync_agent_busy(false);
        let at = self.now();
        self.last_halt_at = Some(at);
        let is_physical = matches!(scope, NackScope::UserInput | NackScope::Escape);
        self.final_gate.record_interrupt_with_takeover(at, false, is_physical);
        if let Some(overlay) = self.b.overlay.as_mut() {
            overlay.clear();
        }
        // Unexecuted `cmd_ids` report exclusively via `computer.input.nack` (R-RCPT-01, 1:1 with macOS);
        // flush any already-completed command receipts right after the NACK.
        let nack = InputNack {
            scope,
            reason,
            cmd_ids,
            released,
        };
        self.send(ev::INPUT_NACK, &nack)?;
        self.send_results()?;
        if self.seed_live || self.final_gate.has_observed_epoch() {
            self.final_gate.advance_epoch_floor();
        }
        Ok(())
    }

    pub fn start_seed_live(&mut self, route: &str) -> Result<(), String> {
        // Only explicit desktop-owned routes. Never fall back to direct service.
        let payload = match route {
            "Raixis-Qwen" => json!({"provider":"raixis-realtime:qwen3.8-omni-flash-realtime","speak":false}),
            "Raixis-Realtime" => json!({"provider":"raixis-realtime:1.3.0.0","speak":true}),
            "Raixis-Live" => json!({"provider":"raixis:doubao-seed-2-2-turbo","speak":false}),
            "Seed-Realtime" => json!({"provider":"seed-realtime:1.3.0.0","speak":true}),
            _ => return Err("invalid desktop voice route".into()),
        };
        self.final_gate.reset_epoch_for_new_live_run();
        self.hosted_qwen_text = false;
        if let Err(err) = self.send(ev::LIVE_START, &payload) {
            self.seed_live = false;
            return Err(err);
        }
        self.seed_live = true;
        Ok(())
    }

    pub fn stop_seed_live(&mut self) -> Result<(), String> {
        self.seed_live = false;
        self.hosted_qwen_text = false;
        self.send(ev::LIVE_STOP, &json!({}))
    }

    // A stop can arrive while the socket, capture or accessibility backend is
    // busy. Process it through the usual release and NACK path before sharing.
    pub(crate) fn sharing_stopped(&mut self) -> Result<bool, String> {
        Ok(self.stopped() || self.poll_user()? == Decision::KillAll)
    }

    pub fn take_action_posted_at(&mut self) -> Option<Instant> {
        self.last_action_posted_at.take()
    }

    pub fn last_frame_captured_at(&self) -> Option<Instant> {
        self.last_frame_captured_at
    }

    /// Cheap zero-JPEG-encode local sample against the last committed frame
    /// baseline. Returns `SampleResult::Unsupported` on backends that do not
    /// implement local high-frequency sampling.
    pub fn sample_for_pacing(&mut self) -> Result<SampleResult, String> {
        if !self.b.capture.supports_local_sampling() {
            return Ok(SampleResult::Unsupported);
        }
        if self.screens_asleep() || self.sharing_stopped()? {
            return Ok(SampleResult::Idle { captured_at: None });
        }
        // Reuse the last validated plan so 30 FPS local sampling does not
        // re-query display layout 30 times/sec; `capture_once()` always
        // refreshes layout before sending.
        let Some((display, plan)) = self.last_capture_plan.as_ref() else {
            return Ok(SampleResult::Sampled {
                changed: true,
                changed_rect: None,
                captured_at: Some(Instant::now()),
            });
        };
        self.b.capture.sample_change(*display, plan)
    }

    /// Capture and send one frame of the selected display. Returns whether a frame was sent.
    pub fn capture_once(&mut self) -> Result<bool, String> {
        self.capture_once_with(None, false)
    }

    /// Capture and send one confirmed-unchanged post-action fallback frame
    /// after the idle confirmation window elapsed with zero new OS frames.
    pub fn capture_idle_confirm(&mut self) -> Result<bool, String> {
        self.capture_once_with(None, true)
    }

    /// Capture and send one on-demand high-resolution inspect frame capped at up
    /// to `max_edge` (`1280..=4096`) on its long edge (or native ROI sub-region
    /// queued by `take_pending_inspect`). Never posts input and never widens
    /// the sharing scope.
    pub fn capture_inspect(&mut self, max_edge: u32) -> Result<bool, String> {
        let request = self.active_inspect.take().unwrap_or(FrameRequest {
            max_edge,
            region: None,
            inspect_id: None,
        });
        self.capture_once_with(Some(request), false)
    }

    /// Capture and send one on-demand native ROI sub-region inspect frame.
    pub fn capture_inspect_region(&mut self, max_edge: u32, region: [u32; 4]) -> Result<bool, String> {
        self.active_inspect = None;
        self.capture_once_with(
            Some(FrameRequest {
                max_edge,
                region: Some(region),
                inspect_id: None,
            }),
            false,
        )
    }

    fn capture_once_with(&mut self, inspect: Option<FrameRequest>, idle_confirm: bool) -> Result<bool, String> {
        let inspect_max_edge = inspect.map(|req| req.max_edge.clamp(1280, 4096));
        let inspect_region = inspect.and_then(|req| req.region);
        self.last_inspect_was_roi = false;
        if self.screens_asleep() || self.sharing_stopped()? {
            return Ok(false);
        }
        // Live layout first (#748): bounds and input must agree
        // with the OS right now, not with startup coordinates.
        self.b.capture.refresh();
        self.b.capture.verify_display()?;
        let display = self.cfg.scope.display();
        let display_scale = self
            .b
            .capture
            .displays()
            .into_iter()
            .find(|d| d.id == display)
            .map(|d| d.scale)
            .filter(|s| s.is_finite() && *s > 0.0)
            .unwrap_or(1.0);
        let Some(bounds) = self.b.capture.display_bounds(display) else {
            return Err("unknown display".into());
        };
        let plan = privacy::plan_capture(&self.cfg.scope, bounds);
        // Commands run in this same loop, so every input acknowledged so far
        // was posted before this instant and none during the grab.
        let grab_started = Instant::now();
        let next_seq = self
            .seq
            .checked_add(1)
            .ok_or_else(|| "frame sequence overflow".to_string())?;
        let result = self.b.capture.grab_with_options(
            display,
            &plan,
            crate::backend::GrabOptions {
                timed: false,
                inspect_max_edge,
                inspect_region,
                idle_confirm,
            },
        );
        let crop_region = self.b.capture.take_last_crop_region();
        let (frame, reported) = match result {
            Ok(frame) => {
                self.frames_held_pending_since = None;
                if self.frames_held.take().is_some() {
                    let _ = self.sync_state();
                }
                frame
            }
            Err(err) if err == crate::backend::CAPTURE_FRAME_HELD => {
                // Suppress pixels immediately at 0 ms, but debounce reporting `frames_held`
                // and clearing pending Dialogue Consent for 2.0 s (1:1 with macOS `holdReportAfter`).
                self.clear_pending_inspect();
                let now = self.now();
                if self.question_focus.take().is_some() {
                    self.last_ax_focus = None;
                }
                let since = *self.frames_held_pending_since.get_or_insert(now);
                if now - since >= 2.0 {
                    self.dialogue_confirm = None;
                    self.gate3_animated_memo = None;
                    self.last_ax_focus = None;
                    if self.frames_held.is_none() {
                        self.frames_held = Some(("password".into(), since));
                    }
                    let _ = self.sync_state();
                }
                push_bounded(&mut self.log, "no frame: held".into());
                return Ok(false);
            }
            Err(err) => return Err(err),
        };
        let post_grab = Instant::now();
        let captured = frame_captured_at(self.started, grab_started, post_grab, reported);
        if self.sharing_stopped()? {
            return Ok(false);
        }
        self.seq = next_seq;
        let seq = self.seq;
        let size = [frame.width, frame.height];
        self.t
            .send_binary(media::encode(MediaKind::ScreenFrame, self.now(), seq, &frame.jpeg))?;
        if crop_region.is_some() {
            self.last_inspect_was_roi = true;
            // On-demand native ROI capture is read-only visual evidence: emit
            // authoritative `crop_region` without overwriting full-surface input
            // mappings, tile-diff baselines, or post-action causal timestamps.
            let meta = FrameMeta {
                seq,
                width: frame.width,
                height: frame.height,
                display,
                scale: display_scale,
                changed_rect: None,
                region: None,
                captured: Some(captured),
                mapping_floor: None,
                tile_grid: None,
                tile_diff_ratio: None,
                tile_rgb_diff_ratio: None,
                diff_tiles: None,
                diff_tile_overflow: None,
                crop_region,
                inspect_id: inspect.and_then(|req| req.inspect_id),
            };
            self.send_frame_meta(&meta)?;
            return Ok(true);
        }
        self.b.capture.record_sent_frame(seq);
        let tile = self.b.capture.last_tile_diff();
        let meta = FrameMeta {
            seq,
            width: frame.width,
            height: frame.height,
            display,
            // Display backing scale (aligned with macOS `Capture.swift`): stays
            // constant across cruise and `frame.inspect` resolutions so the brain's
            // `same_surface_geometry` and `_inspect_at_limit` stay accurate.
            scale: display_scale,
            changed_rect: tile.as_ref().and_then(|t| t.changed_rect.map(|r| r.to_vec())),
            region: None,
            captured: Some(captured),
            mapping_floor: (self.seed_live || self.hosted_qwen_text)
                .then(|| seq.saturating_sub(KEEP_FRAMES as u32 - 1)),
            tile_grid: tile.as_ref().map(|t| t.base64_rgb()),
            tile_diff_ratio: tile.as_ref().map(|t| t.luma_change_ratio),
            tile_rgb_diff_ratio: tile.as_ref().map(|t| t.rgb_change_ratio),
            diff_tiles: tile.as_ref().map(|t| t.diff_tiles.clone()),
            diff_tile_overflow: tile.as_ref().map(|t| t.diff_tile_overflow),
            crop_region: None,
            inspect_id: None,
        };
        self.send_frame_meta(&meta)?;
        self.b.capture.commit_sent_frame();
        if self
            .last_capture_plan
            .as_ref()
            .is_some_and(|(prev_d, prev_p)| *prev_d != display || prev_p.region != plan.region)
        {
            self.surface_epoch = self.surface_epoch.wrapping_add(1);
            self.gate3_animated_memo = None;
        }
        self.last_capture_plan = Some((display, plan.clone()));
        self.last_frame_captured_at = match reported {
            FrameCaptureTime::Known(at) if at <= post_grab => Some(at.min(grab_started)),
            FrameCaptureTime::Unsupported => Some(grab_started),
            FrameCaptureTime::Unavailable | FrameCaptureTime::Known(_) => None,
        };
        self.frames.push_back((
            seq,
            Mapping {
                region: plan.region,
                frame: size,
            },
        ));
        self.frame_times.push_back((seq, captured));
        while self.frames.len() > KEEP_FRAMES {
            self.frames.pop_front();
        }
        while self.frame_times.len() > KEEP_FRAMES {
            self.frame_times.pop_front();
        }
        if !self.sharing_stopped()? {
            self.sync_state()?;
        }
        Ok(true)
    }
    /// Reading the WebSocket answers pings. Borrow just the transport while
    /// the terminal blocks, never the OS backends or the command dispatcher.
    pub(crate) fn during_consent(&mut self, ask: impl FnOnce(&dyn Fn()) -> Result<(), String>) -> Result<(), String>
    where
        T: Send,
    {
        let (transport, pending) = (&mut self.t, &mut self.pending);
        std::thread::scope(|scope| {
            // Send once when the question opens. Dropping the sender ends
            // the wait even when no question was needed or it unwinds.
            let (prompt, waiting) = std::sync::mpsc::channel::<()>();
            let reader = std::thread::Builder::new()
                .spawn_scoped(scope, move || {
                    // Even without a prompt, check for an already buffered
                    // close before the first frame, without an idle poll.
                    let mut timeout = if waiting.recv().is_ok() {
                        Duration::from_millis(50)
                    } else {
                        Duration::ZERO
                    };
                    // Normally just the initial label. Bound both bytes and
                    // message count even if the question stays open indefinitely.
                    let mut remaining = 1024 * 1024;
                    let mut ignored = 0;
                    loop {
                        match transport.recv(timeout)? {
                            Some(Incoming::Closed) => return Err(closed(transport.close_reason())),
                            Some(Incoming::Text(text)) => {
                                if pending.len() >= 64 || text.len() > remaining {
                                    return Err("too much data while waiting for consent".into());
                                }
                                remaining -= text.len();
                                pending.push_back(text);
                            }
                            // Only buffered data remains after the decision. A label
                            // can precede a close. Bound unused audio during this drain.
                            Some(Incoming::Binary(_)) if timeout.is_zero() => {
                                ignored += 1;
                                if ignored > 64 {
                                    return Err("too much data while waiting for consent".into());
                                }
                            }
                            None if timeout.is_zero() => return Ok(()),
                            Some(Incoming::Binary(_)) | None => {}
                        }
                        if !timeout.is_zero()
                            && matches!(waiting.try_recv(), Err(std::sync::mpsc::TryRecvError::Disconnected))
                        {
                            timeout = Duration::ZERO;
                        }
                    }
                })
                .map_err(|e| format!("cannot start consent reader: {e}"))?;
            let decision = ask(&|| {
                let _ = prompt.send(());
            });
            drop(prompt);
            decision.and(reader.join().expect("consent reader panicked"))
        })
    }

    /// Idle persistent sessions have no authority to execute commands.
    pub fn discard_idle(&mut self) -> Result<(), String> {
        match self.t.recv(Duration::ZERO)? {
            None => Ok(()),
            Some(Incoming::Closed) => Err(closed(self.t.close_reason())),
            Some(_) => Ok(()),
        }
    }

    /// Receive and handle at most one message, and carry on after a `wait`
    /// that is over. Returns early when a `wait` ends before `timeout`.
    pub fn pump(&mut self, timeout: Duration) -> Result<Option<BrainEvent>, String> {
        let left = |t: Instant| t.saturating_duration_since(Instant::now());
        let timeout = self.wake.map_or(timeout, |t| timeout.min(left(t)));
        let incoming = match self.pending.pop_front() {
            Some(text) => Some(Incoming::Text(text)),
            None => self.t.recv(timeout)?,
        };
        if self.screens_asleep() {
            self.on_screen_unavailable_transition();
            if let Some(Incoming::Text(ref t)) = incoming
                && let Ok(BrainEvent::Commands(ref c)) = BrainEvent::parse(t)
            {
                let event = BrainEvent::Commands(c.clone());
                self.reject_commands_screen_unavailable(&c.cmds)?;
                if self.final_gate.stopped() {
                    self.send_user_stop()?;
                }
                return Ok(Some(event));
            }
        }
        if !self.finished.is_empty() {
            self.send_results()?;
        }
        if self.final_gate.stopped() {
            self.send_user_stop()?;
            return Ok(None);
        }
        let text = match incoming {
            // Only when nothing has arrived: a stop already sent comes first.
            None => {
                if self.app_quit_dispatched {
                    return Ok(None);
                }
                return self.run_queue().map(|_| None);
            }
            Some(Incoming::Binary(bytes)) => {
                if let Ok((MediaKind::VoiceOut, ts, seq, payload)) = media::decode(&bytes)
                    && !payload.is_empty()
                    && !self.stopped()
                    && !self.screens_asleep()
                    && !self.app_quit_dispatched
                {
                    self.voice_frames_received = self.voice_frames_received.saturating_add(1);
                    if let Some(voice) = self.voice_output.as_mut() {
                        voice.push_pcm16(ts, seq, payload);
                    }
                }
                return Ok(None);
            }
            Some(Incoming::Closed) => return Err(closed(self.t.close_reason())),
            Some(Incoming::Text(t)) => t,
        };
        let event = BrainEvent::parse(&text)?;
        if let BrainEvent::AppQuit(ref quit) = event {
            if !self.accept_app_quit(quit) {
                return Ok(None);
            }
            return Ok(Some(event));
        }
        self.handle(&event)?;
        Ok(Some(event))
    }

    fn handle(&mut self, event: &BrainEvent) -> Result<(), String> {
        match event {
            BrainEvent::SessionCreated(c) => {
                self.session = Some(c.session.clone());
                self.brain_discard_audio = c.discard_audio == Some(true);
                self.seen_cmd_ids.clear();
            }
            BrainEvent::Label(l) => {
                if l.label == "Paused" {
                    self.question_focus = None;
                    self.flush_voice();
                }
                if matches!(l.label.as_str(), "Paused" | "Listening") {
                    // The task ended. As on macOS (`halt(nack: nil, preservePendingConfirm: l.label == "Listening")`),
                    // what is left never runs and nothing stays held, while returning to "Listening"
                    // keeps an issued Dialogue Consent token alive for the user's spoken confirmation.
                    self.takeover_pending = false;
                    self.queue.clear();
                    self.wake = None;
                    self.clear_pending_inspect();
                    self.release_input_inner(l.label == "Listening");
                    self.sync_agent_busy(false);
                    if let Some(overlay) = self.b.overlay.as_mut() {
                        overlay.clear();
                    }
                }
                push_bounded(&mut self.labels, l.label.clone());
            }
            BrainEvent::InkDraw(ink) => {
                if self.stopped() || self.screens_asleep() || self.app_quit_dispatched {
                    return Ok(());
                }
                if ink.shape == "clear" {
                    if let Some(overlay) = self.b.overlay.as_mut() {
                        overlay.clear();
                    }
                    return Ok(());
                }
                if self.frames_held.is_some() {
                    return Ok(());
                }
                let captured_ts = self.captured_ts_for(ink.frame_seq);
                let prior_epoch = self.final_gate.min_accepted_epoch();
                if !self
                    .final_gate
                    .evaluate_annotation(ink.frame_ts, captured_ts, ink.epoch)
                    .is_allowed()
                {
                    return Ok(());
                }
                if let Some(ep) = ink.epoch {
                    self.preempt_stale_queue_for_epoch(ep, prior_epoch);
                    self.send_results()?;
                }
                if self.b.capture.verify_display().is_err() {
                    return Ok(());
                }
                let selected_bounds = self.b.capture.display_bounds(self.cfg.scope.display());
                let mapped = ink
                    .frame_seq
                    .and_then(|s| self.frames.iter().rev().find(|(seq, _)| *seq == s).map(|(_, m)| *m))
                    .or_else(|| self.frames.back().map(|(_, m)| *m));
                if let Some(m) = mapped
                    && selected_bounds != Some(m.region)
                {
                    return Ok(());
                }
                let region = mapped.map(|m| m.region).or(selected_bounds);
                if let (Some(overlay), Some(region)) = (self.b.overlay.as_mut(), region) {
                    overlay.draw(ink, region, mapped.map(|m| m.frame));
                }
            }
            BrainEvent::Say(s) => {
                self.observe_question(s.kind.as_deref(), s.options.as_deref());
                push_bounded(&mut self.said, s.text.clone());
            }
            BrainEvent::LiveTranscript(t) if t.role == brain::Speaker::Agent && t.is_final == Some(true) => {
                self.observe_question(t.kind.as_deref(), t.options.as_deref());
            }
            BrainEvent::Error(e) => push_bounded(&mut self.log, format!("brain error {}: {}", e.code, e.message)),
            BrainEvent::Commands(c) => {
                if self.app_quit_dispatched {
                    return Ok(());
                }
                if self.screens_asleep() {
                    return self.reject_commands_screen_unavailable(&c.cmds);
                }
                let mut fresh: Vec<WireCommand> = Vec::with_capacity(c.cmds.len());
                for cmd in &c.cmds {
                    if !cmd.cmd_id.is_empty() && !self.seen_cmd_ids.take(&cmd.cmd_id) {
                        continue;
                    }
                    fresh.push(cmd.clone());
                }
                if fresh.is_empty() {
                    return Ok(());
                }
                self.question_focus = None;
                if let Some(incoming_epoch) = fresh.iter().filter_map(|cmd| cmd.epoch).max() {
                    let prior_epoch = self.final_gate.min_accepted_epoch();
                    self.preempt_stale_queue_for_epoch(incoming_epoch, prior_epoch);
                }
                self.queue.extend(fresh);
                self.sync_agent_busy(false);
                self.run_queue()?;
            }
            BrainEvent::ConfirmRequest(r) => {
                self.question_focus = None;
                if self.app_quit_dispatched {
                    return Ok(());
                }
                // Match macOS ClientSession.confirm(_:): a new explicit confirmation request
                // supersedes any previously issued Dialogue Consent token.
                self.dialogue_confirm = None;
                self.gate3_animated_memo = None;
                if self.cfg.confirm == ConfirmPolicy::Defer {
                    push_bounded(&mut self.log, format!("confirm deferred: {}", r.summary));
                } else {
                    let approved = self.cfg.confirm == ConfirmPolicy::Approve && !self.stopped;
                    push_bounded(&mut self.log, format!("confirm {:?}: {}", approved, r.summary));
                    self.send(
                        ev::CONFIRM_REPLY,
                        &ConfirmReply {
                            confirm_id: r.confirm_id.clone(),
                            approved,
                        },
                    )?;
                }
            }
            BrainEvent::AxQuery(_) if self.screens_asleep() || self.sharing_stopped()? => return Ok(()),
            BrainEvent::AxQuery(q) => {
                // A directory query cannot be satisfied by a general AX tree.
                let directory = q.directory_frame.is_some()
                    || q.directory_names.is_some()
                    || q.directory_side.is_some()
                    || q.directory_app.is_some()
                    || q.directory_token.is_some()
                    || q.directory_gesture.is_some();
                if let Some(id) = &q.open_cmd_id {
                    // Never fall through to a control-tree read on a missing or stale receipt.
                    let state = if self.last_open_id.as_ref() == Some(id)
                        && !directory
                        && !self.stopped
                        && self.cfg.platform.as_deref() == Some("windows")
                        && self.cfg.owner_token.is_some()
                        && self.cfg.mode == Mode::Drive
                        && matches!(self.cfg.scope, CaptureScope::FullScreen { .. })
                        && self.b.capture.verify_display().is_ok()
                    {
                        self.b.input.open_state()
                    } else {
                        "unknown"
                    };
                    return self.send(
                        ev::AX_RESULT,
                        &AxResult {
                            query_id: q.query_id.clone(),
                            open_state: Some(state.into()),
                            controls_table: None,
                            directory_options: None,
                            directory_status: None,
                            directory_token: None,
                            app: None,
                            elements: vec![],
                            windows: vec![],
                            frame: None,
                        },
                    );
                }
                let mapping = if directory {
                    None
                } else {
                    self.frames.back().map(|(_, m)| *m)
                };
                let frame = mapping.map(|m| m.frame);
                let inspection = if let Some(m) = mapping
                    && self.cfg.platform.as_deref() == Some("windows")
                    && self.cfg.owner_token.is_some()
                    && self.cfg.mode == Mode::Drive
                {
                    self.b.capture.verify_display()?;
                    self.b.ax.inspect(None, m.region, m.frame).unwrap_or_default()
                } else {
                    Default::default()
                };
                if inspection
                    .elements
                    .iter()
                    .any(|e| e.dialog.as_deref().is_some_and(ax_guard::is_high_risk_dialog_text))
                {
                    let owner = self.b.probe.frontmost().flatten();
                    self.last_high_risk_dialog = Some((owner, Instant::now()));
                }
                if self.sharing_stopped()? {
                    return Ok(());
                }
                self.send(
                    ev::AX_RESULT,
                    &AxResult {
                        controls_table: None,
                        directory_options: None,
                        directory_status: None,
                        directory_token: None,
                        open_state: None,
                        query_id: q.query_id.clone(),
                        app: None,
                        elements: inspection.elements,
                        windows: inspection.windows,
                        frame,
                    },
                )?;
            }
            BrainEvent::FrameRequest(req) => {
                if !self.stopped
                    && !self.screens_asleep()
                    && self.frames_held.is_none()
                    && self.b.capture.supports_frame_inspect()
                    && (1280..=4096).contains(&req.max_edge)
                {
                    let valid_region = match req.region {
                        None => Some(None),
                        Some([rx, ry, rw, rh])
                            if self.b.capture.supports_frame_inspect_region()
                                && rx < 1000
                                && ry < 1000
                                && (1..=1000).contains(&rw)
                                && (1..=1000).contains(&rh) =>
                        {
                            Some(Some([rx, ry, rw, rh]))
                        }
                        Some(_) => None,
                    };
                    if let Some(region) = valid_region {
                        // Coalesce only full-surface requests. A newer ROI owns its own ID.
                        let mut next = *req;
                        if region.is_none()
                            && let Some(prev) = self.pending_inspect
                            && prev.region.is_none()
                        {
                            next.max_edge = prev.max_edge.max(req.max_edge);
                        }
                        self.pending_inspect = Some(next);
                    }
                }
            }
            BrainEvent::LiveActivity(activity) => {
                if activity.interrupted == Some(true) {
                    self.flush_voice();
                }
                if activity.manual_input == Some(true) {
                    return Ok(());
                }
                if activity.who.as_deref() == Some("agent")
                    && activity.active == Some(true)
                    && activity.interrupted != Some(true)
                    && activity.cancel_actions != Some(true)
                {
                    self.takeover_pending = false;
                }
                // ADR 0001: playback-only interruption (interrupted=true, cancel_actions=false)
                // must only clear audio playback without fencing pending desktop actions.
                let cancels_actions = activity.cancel_actions == Some(true)
                    || (activity.interrupted == Some(true) && activity.cancel_actions != Some(false));
                if cancels_actions {
                    self.question_focus = None;
                    let at = self.now();
                    self.dialogue_confirm = None;
                    self.gate3_animated_memo = None;
                    self.final_gate.record_interrupt(at, false);
                    if let Some(ep) = activity.epoch.filter(|&e| e < u64::MAX) {
                        let _ = self.final_gate.check_temporal_and_epoch(None, None, Some(ep), true);
                    }
                    let _ = self.queue.drain(..);
                    self.wake = None;
                    self.clear_pending_inspect();
                    self.release_input();
                    self.sync_agent_busy(false);
                    if let Some(overlay) = self.b.overlay.as_mut() {
                        overlay.clear();
                    }
                }
            }
            BrainEvent::LiveState(st) => {
                if !st.on && st.task_active != Some(true) {
                    self.question_focus = None;
                    self.flush_voice();
                    self.seed_live = false;
                    self.queue.clear();
                    self.wake = None;
                    self.clear_pending_inspect();
                    self.release_input();
                    self.sync_active_task(None);
                    self.sync_agent_busy(false);
                    if let Some(overlay) = self.b.overlay.as_mut() {
                        overlay.clear();
                    }
                }
            }
            BrainEvent::TaskUpdated(t) => {
                let tid = match &t.task_id {
                    serde_json::Value::String(s) if !s.trim().is_empty() => Some(s.clone()),
                    serde_json::Value::Number(n) => Some(n.to_string()),
                    _ => None,
                };
                if t.state == "active" {
                    self.takeover_pending = false;
                    self.sync_active_task(tid);
                } else if tid.is_some() && self.active_task_id == tid {
                    self.sync_active_task(None);
                }
            }
            BrainEvent::AppQuit(quit) => {
                let _ = self.accept_app_quit(quit);
            }
            BrainEvent::LiveTranscript(_)
            | BrainEvent::SafetyStarted(_)
            | BrainEvent::SafetyFinished(_)
            | BrainEvent::ClockReport(_)
            | BrainEvent::UiSurface(_)
            | BrainEvent::UiSurfaceClose(_)
            | BrainEvent::Other(_) => {}
        }
        Ok(())
    }

    /// Run queued commands up to a `wait` that is not over, and send their
    /// results. It never sleeps: frames, queries and stop go on meanwhile.
    fn run_queue(&mut self) -> Result<(), String> {
        if self.app_quit_dispatched {
            return Ok(());
        }
        let mut had_finished = !self.finished.is_empty();
        let mut had_open_app = false;
        while let Some(c) = self.queue.front().cloned() {
            if self.screens_asleep() {
                self.on_screen_unavailable_transition();
                had_finished = !self.finished.is_empty();
                break;
            }
            // The user moves first: a takeover or Esc twice since the last
            // command NACKs the rest, which then never run.
            if self.poll_user()? != Decision::Ignore {
                break;
            }
            if c.after_click.is_none()
                && let Ok(Line::Wait { ms }) = lines::parse(&c.line)
                && !self.stopped
            {
                let captured_ts = (c.frame_ts.is_some() || c.epoch.is_some() || self.seed_live)
                    .then(|| self.captured_ts_for(c.frame_seq.or(c.seq)))
                    .flatten();
                let gate1_ok = self
                    .final_gate
                    .check_temporal_and_epoch(c.frame_ts, captured_ts, c.epoch, false)
                    .is_allowed();
                if gate1_ok {
                    let effective_ms = FinalReviewGate::deduct_wait_credit(ms, c.elapsed_credit_ms);
                    if effective_ms > 0 {
                        let now = Instant::now();
                        if now < *self.wake.get_or_insert(now + Duration::from_millis(effective_ms)) {
                            break;
                        }
                    }
                }
                self.wake = None;
            }
            let is_close_cmd = lines::parse(&c.line)
                .ok()
                .and_then(|l| lines::close_chord(&l, &self.b.input.held(), self.cfg.platform.as_deref()))
                .is_some();
            let is_direct_review = (self.seed_live
                || c.epoch.is_some()
                || c.sensitive_intent == Some(true)
                || c.confirm_handoff == Some(true))
                && c.after_click.is_none();
            let result = self.execute(&c);
            if self.final_gate.stopped() {
                return self.send_user_stop();
            }
            if !c.cmd_id.is_empty() {
                self.last_finished_cmd_id = Some(c.cmd_id.clone());
            }
            let failed_flush =
                !result.ok && (is_direct_review || result.error.as_deref() == Some("effect_unknown") || is_close_cmd);
            let failed_is_confirm = result.error.as_deref() == Some("local_ax_guard_confirm");
            let failed_not_ok = !result.ok;
            if result.ok && result.observed.get("open").and_then(Value::as_str) == Some("app") {
                had_open_app = true;
            }
            if !self.queue.is_empty() {
                self.finished.push(result);
                self.queue.pop_front();
                had_finished = true;
            }
            // Release held modifiers/keys on ANY failed non-confirm command (including when the
            // queue is now empty) without clearing pending Dialogue Consent (`confirm_token`).
            if failed_not_ok
                && !failed_is_confirm
                && (!self.b.input.held().is_empty() || !self.unreported_buttons.is_empty())
            {
                self.release_input_inner(true);
            }
            // A failed close or unresolved `effect_unknown` invalidates every
            // queued action that assumes the next window is now active (#632).
            if failed_flush && !self.queue.is_empty() {
                self.wake = None;
                let at = self.now();
                while let Some(skipped) = self.queue.pop_front() {
                    self.finished.push(CommandResult {
                        cmd_id: skipped.cmd_id,
                        ok: false,
                        at,
                        error: Some("stale_target".into()),
                        observed: json!({ "via": "none", "posted": "0" }),
                    });
                    had_finished = true;
                }
            }
            self.sync_agent_busy(false);
        }
        self.sync_agent_busy(false);
        self.send_results()?;
        if had_finished && !self.sharing_stopped()? {
            if had_open_app {
                self.sync_state_force()?;
            } else {
                self.sync_state()?;
            }
        }
        Ok(())
    }

    /// When a newer turn/epoch arrives (either via `computer.commands` or `ink.draw`),
    /// preempt any queued commands belonging to older epochs, cancel any active `wait`
    /// belonging to an older epoch, and unconditionally release held keys/buttons so
    /// a vetoed `release` can never leave a stuck modifier (e.g. `Shift`).
    fn preempt_stale_queue_for_epoch(&mut self, incoming_epoch: u64, prior_min_epoch: u64) {
        if incoming_epoch == u64::MAX {
            return;
        }
        let has_stale_queued = self
            .queue
            .iter()
            .any(|cmd| cmd.epoch.is_some_and(|e| e < incoming_epoch));
        let epoch_advanced = incoming_epoch > prior_min_epoch && prior_min_epoch > 0;
        if !has_stale_queued && !epoch_advanced {
            return;
        }
        if has_stale_queued {
            self.wake = None;
        }
        if !self.b.input.held().is_empty() || !self.unreported_buttons.is_empty() {
            // Preserve Dialogue Consent across an epoch bump into the approved retry command;
            // any non-token command still consumes and clears `dialogue_confirm` in `execute()`.
            self.release_input_inner(true);
        }
        if !has_stale_queued {
            return;
        }
        let at = self.now();
        let mut kept = VecDeque::with_capacity(self.queue.len());
        while let Some(cmd) = self.queue.pop_front() {
            if cmd.epoch.is_some_and(|e| e < incoming_epoch) {
                self.final_gate.record_veto(FinalReviewVetoGate::Gate1TemporalEpoch);
                self.finished.push(CommandResult {
                    cmd_id: cmd.cmd_id,
                    ok: false,
                    at,
                    error: Some("stale_context".into()),
                    observed: json!({ "via": "none", "posted": "0" }),
                });
            } else {
                kept.push_back(cmd);
            }
        }
        self.queue = kept;
        self.sync_agent_busy(false);
    }

    fn send_results(&mut self) -> Result<(), String> {
        if self.finished.is_empty() {
            return Ok(());
        }
        let results = std::mem::take(&mut self.finished);
        // Keep the single-use proof out of the resident client's result history.
        for mut result in results.iter().cloned() {
            if let Value::Object(fields) = &mut result.observed {
                fields.remove("confirm_token");
            }
            push_bounded(&mut self.results, result);
            self.results_total = self.results_total.saturating_add(1);
        }
        self.send(ev::COMMAND_RESULTS, &CommandResults { results })
    }

    fn execute(&mut self, c: &WireCommand) -> CommandResult {
        self.sync_agent_busy(true);
        let _ = self.b.input.take_posted_at();
        let _ = self.b.input.take_posted_via();
        let _ = self.b.input.take_drive_type_verified();
        let _ = self.b.ax.take_posted_at();
        let mut pointer_anim: Option<(u64, &'static str)> = None;
        let mut captured_post: Option<CapturedPost> = None;
        let pre_run = Instant::now();
        let dialogue_pending = if c.confirm_token.is_some() || !preserves_dialogue_confirm(&c.line) {
            self.dialogue_confirm.take()
        } else {
            None
        };
        // Take any pending challenge before validation so failed, mismatched, and tokenless retries
        // cannot reuse an earlier single-use token.
        let outcome = if self.screens_asleep() {
            self.on_screen_unavailable_transition();
            Err("screen_unavailable".into())
        } else if let Some(incoming_token) = c.confirm_token.as_ref() {
            if let Some(d) = dialogue_pending {
                if d.token != *incoming_token {
                    self.push_dialogue_diag("dialogue_retry_reject", Some("token_mismatch"), None);
                    self.final_gate.record_veto(FinalReviewVetoGate::Gate2ReadOnlyOrTarget);
                    Err("stale_target".into())
                } else {
                    let pre_reject: Option<&'static str> = if self.stopped || self.final_gate.stopped() {
                        Some("pre_stopped")
                    } else if Instant::now() > d.deadline {
                        Some("pre_deadline")
                    } else if c.readonly_mode == Some(true) {
                        Some("pre_readonly")
                    } else if c.after_click.is_some() || c.element.is_some() || c.open_folder.is_some() {
                        Some("pre_extra_field")
                    } else if c.mode.unwrap_or(self.cfg.mode) != d.mode {
                        Some("pre_mode")
                    } else if self.cfg.scope.display() != d.display {
                        Some("pre_display")
                    } else if !d.min_epoch.is_none_or(|min| c.epoch.is_some_and(|e| e >= min)) {
                        Some("pre_epoch")
                    } else if self.final_gate.last_physical_takeover_ts() != d.physical_takeover_ts {
                        Some("pre_takeover")
                    } else {
                        None
                    };
                    if let Some(reason) = pre_reject {
                        self.push_dialogue_diag("dialogue_retry_reject", Some(reason), None);
                        self.final_gate.record_veto(FinalReviewVetoGate::Gate2ReadOnlyOrTarget);
                        Err("stale_target".into())
                    } else {
                        self.run(c, Some(d), &mut pointer_anim, &mut captured_post)
                    }
                }
            } else {
                if incoming_token.starts_with("cfm_") {
                    self.push_dialogue_diag("dialogue_retry_reject", Some("no_pending"), None);
                }
                self.final_gate.record_veto(FinalReviewVetoGate::Gate2ReadOnlyOrTarget);
                Err("stale_target".into())
            }
        } else {
            self.run(c, None, &mut pointer_anim, &mut captured_post)
        };
        let post_run = Instant::now();
        self.sync_agent_busy(false);
        if let Some((serial, verb)) = pointer_anim {
            if let Some(overlay) = self.b.overlay.as_mut() {
                overlay.finish_pointer(serial, outcome.is_ok(), verb);
            }
        }
        let (input_posted, input_via) = match captured_post {
            Some(captured) => {
                // Drain any residual fields in case let_go() touched them.
                let _ = self.b.input.take_posted_at();
                let _ = self.b.input.take_posted_via();
                (captured.at, captured.via)
            }
            None => (self.b.input.take_posted_at(), self.b.input.take_posted_via()),
        };
        let ax_posted = self.b.ax.take_posted_at();
        let at_instant = input_posted
            .or(ax_posted)
            .filter(|&t| t >= self.started && t <= post_run)
            .unwrap_or(post_run);
        let at = at_instant.saturating_duration_since(self.started).as_secs_f64();
        match outcome {
            Ok(observed) => {
                let real_action = observed
                    .get("via")
                    .and_then(|v| v.as_str())
                    .is_some_and(|via| !matches!(via, "noop" | "overlay" | "none"));
                if real_action {
                    let posted = match (input_posted, ax_posted) {
                        (Some(t), None) | (None, Some(t)) if t >= pre_run && t <= post_run => t,
                        _ => post_run,
                    };
                    self.last_action_posted_at = Some(posted);
                }
                CommandResult {
                    cmd_id: c.cmd_id.clone(),
                    ok: true,
                    at,
                    error: None,
                    observed,
                }
            }
            Err(error) => {
                // Even when a posted command fails (e.g. `effect_unknown` after
                // Alt+F4 left a Save dialog open), arm post-action verification
                // so the brain immediately sees the resulting screen state.
                if let Some(posted) = match (input_posted, ax_posted) {
                    (Some(t), None) | (None, Some(t)) if t >= pre_run && t <= post_run => Some(t),
                    (Some(_), _) | (_, Some(_)) => Some(post_run),
                    (None, None) => None,
                } {
                    self.last_action_posted_at = Some(posted);
                }
                // Report explicit zero-delivery receipt on ALL pre-dispatch refusals
                // (`input_posted.is_none() && ax_posted.is_none()`) so the brain never mistakes
                // a client-side zero-delivery veto for an executed action in the replay lock.
                let zero_delivery = input_posted.is_none() && ax_posted.is_none();
                let observed = if zero_delivery {
                    if error == "local_ax_guard_confirm" {
                        if let Some(d) = &self.dialogue_confirm {
                            json!({"via":"none","posted":"0","confirm_token":d.token,"confirm_summary":d.summary})
                        } else {
                            json!({"via":"none","posted":"0"})
                        }
                    } else {
                        json!({"via":"none","posted":"0"})
                    }
                } else if error == "effect_unknown" {
                    let via = input_via.unwrap_or("hid-events");
                    json!({ "via": via, "posted": "unknown", "quit": "unverified" })
                } else {
                    let mode = c.mode.unwrap_or(self.cfg.mode);
                    let via = input_via.unwrap_or(if ax_posted.is_some() {
                        "ax-press"
                    } else if mode == Mode::Background {
                        "pid-events"
                    } else {
                        "hid-events"
                    });
                    json!({ "via": via, "posted": "unknown" })
                };
                CommandResult {
                    cmd_id: c.cmd_id.clone(),
                    ok: false,
                    at,
                    error: Some(error),
                    observed,
                }
            }
        }
    }

    fn begin_pointer_overlay(&mut self, c: &WireCommand) -> Option<(u64, &'static str)> {
        if c.readonly_mode == Some(true)
            || self.final_gate.in_takeover_cooldown(self.now())
            || !self.cfg.pointer_visual
            || self.stopped
            || self.b.overlay.is_none()
        {
            return None;
        }
        let mode = c.mode.unwrap_or(self.cfg.mode);
        if !matches!(mode, Mode::Drive | Mode::Background) {
            return None;
        }
        let parsed = lines::parse(&c.line).ok()?;
        let (x, y, verb): (f64, f64, &'static str) = match parsed {
            Line::Click { x, y, count, .. } => (x as f64, y as f64, if count >= 2 { "double" } else { "click" }),
            Line::Double { x, y } => (x as f64, y as f64, "double"),
            Line::Move { x, y } => (x as f64, y as f64, "move"),
            Line::Drag { x2, y2, .. } => (x2 as f64, y2 as f64, "drag"),
            Line::Scroll { x, y, .. } => (x as f64, y as f64, "scroll"),
            _ => return None,
        };
        if c.target
            .as_ref()
            .and_then(|t| t.display)
            .is_some_and(|d| d != self.cfg.scope.display())
        {
            return None;
        }
        self.b.capture.verify_display().ok()?;
        let mapping = c
            .frame_seq
            .and_then(|s| self.frames.iter().rev().find(|(seq, _)| *seq == s).map(|(_, m)| *m))
            .or_else(|| self.frames.back().map(|(_, m)| *m))?;
        if self.b.capture.display_bounds(self.cfg.scope.display()) != Some(mapping.region) {
            return None;
        }
        self.pointer_serial = self.pointer_serial.saturating_add(1);
        let serial = self.pointer_serial;
        let live = mode == Mode::Drive;
        if let Some(overlay) = self.b.overlay.as_mut() {
            overlay.begin_pointer(serial, mapping.region, mapping.frame, x, y, verb, live);
        }
        Some((serial, verb))
    }

    fn finish_post(
        &mut self,
        c: &WireCommand,
        events: &[plan::PlannedEvent],
        outcome: Result<&'static str, String>,
        captured_post: &mut Option<CapturedPost>,
    ) -> Result<Value, String> {
        // Capture delivery timestamps BEFORE `release_input()` -> `let_go()` runs,
        // so no backend `let_go()` can wipe or overwrite a failed command's receipt.
        *captured_post = Some(CapturedPost {
            at: self.b.input.take_posted_at(),
            via: self.b.input.take_posted_via(),
        });
        match outcome {
            Ok(via) => Ok(json!({ "via": via })),
            Err(e) => {
                // Part of the events may have gone out: let go of anything
                // the agent still holds before reporting the failure.
                let released = self.release_input();
                if !released.is_empty() {
                    push_bounded(&mut self.log, format!("released after a failed post: {released:?}"));
                }
                if self.cfg.platform.as_deref() == Some("windows")
                    && self.cfg.mode == Mode::Background
                    && e == "off_target_window"
                    && let Some(hint) = refusal_hint(events)
                {
                    push_bounded(
                        &mut self.refusals,
                        InputRefusal {
                            cmd_id: c.cmd_id.clone(),
                            hint,
                        },
                    );
                }
                Err(e)
            }
        }
    }

    fn resolve_gate3_window_stamp(
        &mut self,
        pt: (f64, f64),
        recipient: TargetBinding,
        snap: &ax_guard::AxTargetSnapshot,
    ) -> Option<Gate3WindowStamp> {
        if let Some(front) = self.b.probe.frontmost()
            && front != Some(recipient)
        {
            return None;
        }
        let raw = self.b.capture.review_stamp(
            self.cfg.scope.display(),
            Some((pt.0.round() as i32, pt.1.round() as i32)),
        )?;
        let (front_hwnd, hit_hwnd, bounds) = parse_gate3_window_header(&raw, recipient)?;
        let bundle = self.b.probe.frontmost_bundle(recipient);
        Some(Gate3WindowStamp {
            front_hwnd,
            hit_hwnd,
            owner: recipient,
            bundle,
            title: snap.title.clone(),
            bounds,
        })
    }

    #[cfg(test)]
    pub(crate) fn bump_surface_epoch_for_test(&mut self) {
        self.surface_epoch = self.surface_epoch.wrapping_add(1);
    }

    fn resolve_review_recipient(&self, point: Option<(f64, f64)>) -> (bool, Option<TargetBinding>) {
        if let Some((x, y)) = point {
            match self.b.probe.process_at(x.round() as i32, y.round() as i32) {
                Some(binding) => (true, binding),
                None => (false, None),
            }
        } else {
            match self.b.probe.frontmost() {
                Some(binding) => (true, binding),
                None => (false, None),
            }
        }
    }

    fn inspect_pointer_outcome(
        &mut self,
        point: (f64, f64),
        drop_point: Option<(f64, f64)>,
        waypoints: &[(f64, f64)],
        budget_ms: u64,
    ) -> ax_guard::AxReadOutcome {
        let is_risky = |out: &ax_guard::AxReadOutcome| {
            out.is_failure()
                || out
                    .snapshot()
                    .is_some_and(|s| ax_guard::match_risk_keyword(s, false).is_some())
        };
        let primary = self.b.ax.review_point_with_budget(point.0, point.1, None, budget_ms);
        if is_risky(&primary) {
            return primary;
        }
        let mut extras: Vec<(f64, f64)> = Vec::new();
        if let Some(dp) = drop_point {
            extras.push(dp);
        }
        if waypoints.len() <= 8 {
            extras.extend_from_slice(waypoints);
        } else {
            let n = waypoints.len();
            for i in 0..8 {
                let idx = (i * (n - 1)) / 7;
                extras.push(waypoints[idx]);
            }
        }
        for (wx, wy) in extras {
            let extra_out = self.b.ax.review_point_with_budget(wx, wy, None, budget_ms);
            if is_risky(&extra_out) {
                return extra_out;
            }
        }
        primary
    }

    fn run(
        &mut self,
        c: &WireCommand,
        approved: Option<PendingDialogueConfirm>,
        pointer_anim: &mut Option<(u64, &'static str)>,
        captured_post: &mut Option<CapturedPost>,
    ) -> Result<Value, String> {
        if c.after_click.is_some() || c.open_folder.is_some() {
            return Err("stale_target".into());
        }
        if self.stopped {
            return Err("mode_unavailable".into());
        }
        // Gate 1: temporal & epoch fence (<0.1 ms, blocks stale commands from interrupted/superseded turns).
        let captured_ts = (c.frame_ts.is_some() || c.epoch.is_some() || self.seed_live)
            .then(|| self.captured_ts_for(c.frame_seq.or(c.seq)))
            .flatten();
        let gate1 = self
            .final_gate
            .check_temporal_and_epoch(c.frame_ts, captured_ts, c.epoch, true);
        if let Some(err) = gate1.error_code() {
            self.final_gate.record_veto(FinalReviewVetoGate::Gate1TemporalEpoch);
            // Never leave a held modifier or mouse button stuck if a stale release
            // or superseded turn command is vetoed by Gate 1.
            if !self.b.input.held().is_empty() || !self.unreported_buttons.is_empty() {
                self.release_input();
            }
            return Err(err.into());
        }
        let line = match lines::parse(&c.line) {
            Ok(line) => line,
            Err(e) => {
                if approved.is_some() {
                    self.push_dialogue_diag("dialogue_retry_reject", Some("cmd_mismatch"), None);
                    self.final_gate.record_veto(FinalReviewVetoGate::Gate2ReadOnlyOrTarget);
                    return Err("stale_target".into());
                }
                return self.annotation(c, format!("bad_command: {e}"));
            }
        };
        // Validate Dialogue Consent command binding BEFORE any early return
        // (`wait`/`say`/`release all`/`open`) so a token minted for `click` can
        // never execute an unrelated `open "App"` or noop command (Mac parity).
        if let Some(ref d) = approved {
            let matches_line = if d.is_click {
                ax_guard::needs_pointer_review(&line) && dialogue_verb_tag(&line) == d.verb
            } else {
                c.line == d.line
            };
            if !matches_line {
                self.push_dialogue_diag("dialogue_retry_reject", Some("cmd_mismatch"), None);
                self.final_gate.record_veto(FinalReviewVetoGate::Gate2ReadOnlyOrTarget);
                return Err("stale_target".into());
            }
        }
        if line.posts_input() && self.final_gate.in_takeover_cooldown(self.now()) {
            self.final_gate.record_veto(FinalReviewVetoGate::Gate1TemporalEpoch);
            if !self.b.input.held().is_empty() || !self.unreported_buttons.is_empty() {
                self.release_input();
            }
            return Err("stale_context".into());
        }
        if c.readonly_mode == Some(true)
            && (line.posts_input() || matches!(line, Line::Move { .. } | Line::Release { .. }))
        {
            self.final_gate.record_veto(FinalReviewVetoGate::Gate2ReadOnlyOrTarget);
            return Err("readonly_mode".into());
        }
        if !line.posts_input() {
            if let Line::Wait { ms } = line {
                let _ = self.final_gate.evaluate_action(&ActionReviewContext {
                    is_mutating: false,
                    wait_ms: Some(ms),
                    elapsed_credit_ms: c.elapsed_credit_ms,
                    ..Default::default()
                });
            }
            return Ok(json!({ "via": "noop" }));
        }
        self.b.capture.verify_display()?;
        let can_bind = self.cfg.owner_token.is_some() && self.b.input.screen_background();
        safety::check_mode(self.cfg.mode, c.mode, can_bind)?;
        if line.is_element() || c.element.is_some() {
            return Err("no_target_app".into());
        }
        if matches!(&line, Line::Release { key } if key == "all") {
            // The brain's own `release all` ends a drag where the pointer is.
            let released = self.release(false);
            return Ok(json!({ "via": "hid-events", "released": released }));
        }
        if self.frames_held.is_some() {
            return Err("stale_target".into());
        }
        if let Line::Open { target } = &line {
            self.last_open_id = None;
            let receipt = self.open(target)?;
            if receipt.get("via").and_then(Value::as_str) == Some("workspace")
                && receipt.get("open").and_then(Value::as_str) == Some("app")
            {
                self.last_open_id = Some(c.cmd_id.clone());
            }
            return Ok(receipt);
        }
        if c.target
            .as_ref()
            .and_then(|t| t.display)
            .is_some_and(|d| d != self.cfg.scope.display())
        {
            return Err("stale_target".into());
        }
        // Windows OS-critical chord refusals and held-modifier type guard.
        // Note: `lines::parse` canonicalizes `backspace`/`bksp` -> `delete` and `del` ->
        // `forwarddelete` before commands reach here; defensively block both `ctrl+alt+del`
        // (`forwarddelete`) and `ctrl+alt+delete` (`delete`), matching `background.rs`.
        if self.cfg.platform.as_deref() == Some("windows") {
            let held_now = self.b.input.held();
            let norm_mod = |k: &str| -> String {
                let lower = k.trim().to_lowercase();
                match plan::canonical_plan_key(&lower).as_str() {
                    "cmd" | "rightcmd" => "cmd".into(),
                    "control" | "rightcontrol" => "control".into(),
                    "option" | "rightoption" => "option".into(),
                    "shift" | "rightshift" => "shift".into(),
                    "delete" | "forwarddelete" => "delete".into(),
                    "escape" => "escape".into(),
                    other => other.to_string(),
                }
            };
            if matches!(line, Line::Type { .. })
                && held_now
                    .iter()
                    .any(|h| matches!(norm_mod(h).as_str(), "control" | "option" | "cmd"))
            {
                return Err("bad_command: cannot type while a shortcut modifier is held".into());
            }
            if matches!(line, Line::Press { .. } | Line::Hold { .. }) {
                let slice: Vec<&str> = match &line {
                    Line::Press { keys } => keys.iter().map(String::as_str).collect(),
                    Line::Hold { key } => vec![key.as_str()],
                    _ => Vec::new(),
                };
                let all: Vec<String> = slice
                    .iter()
                    .copied()
                    .chain(held_now.iter().map(String::as_str))
                    .map(norm_mod)
                    .collect();
                let has = |k: &str| all.iter().any(|x| x == k);
                if (has("control") && has("option") && has("delete"))
                    || (has("cmd") && has("l"))
                    || (has("control") && has("shift") && has("escape"))
                {
                    return Err("bad_command: system shortcut refused".into());
                }
            }
        }
        let is_pure_keyboard = matches!(&line, Line::Type { .. } | Line::Press { .. } | Line::TimedKeys { .. })
            || matches!(&line, Line::Hold { key } | Line::Release { key } if plan::mouse_button(key).is_none());
        if let Line::TimedKeys { segments } = &line {
            if self.cfg.mode != Mode::Drive || !self.b.input.supports_timed_keys() {
                return Err("mode_unavailable".into());
            }
            if self.frames_held.is_some() || self.frames_held_pending_since.is_some() {
                return Err("post_permission_denied: timed_keys refused while secure field is active".into());
            }
            if !self.b.input.held().is_empty() || !self.unreported_buttons.is_empty() {
                return Err("bad_command: timed_keys refused while keys or mouse are held".into());
            }
            let frontmost = self.b.probe.frontmost().flatten();
            if let Some(bundle) = self.resolve_frontmost_bundle(frontmost) {
                let norm = bundle
                    .trim()
                    .to_ascii_lowercase()
                    .rsplit(['\\', '/'])
                    .next()
                    .unwrap_or("")
                    .trim_end_matches(".exe")
                    .trim_end_matches(".app")
                    .to_string();
                let is_term = matches!(
                    bundle.trim().to_ascii_lowercase().as_str(),
                    "com.apple.terminal"
                        | "com.apple.spotlight"
                        | "com.googlecode.iterm2"
                        | "dev.warp.warp-stable"
                        | "dev.warp.warp"
                        | "net.kovidgoyal.kitty"
                        | "org.alacritty"
                        | "io.alacritty"
                        | "com.github.wez.wezterm"
                        | "com.mitchellh.ghostty"
                        | "co.zeit.hyper"
                        | "org.tabby"
                        | "com.raphaelamorim.rio"
                        | "com.termius-dmg.mac"
                ) || matches!(
                    norm.as_str(),
                    "terminal"
                        | "windowsterminal"
                        | "wt"
                        | "cmd"
                        | "powershell"
                        | "powershell_ise"
                        | "pwsh"
                        | "conhost"
                        | "openconsole"
                        | "mintty"
                        | "git-bash"
                        | "git-cmd"
                        | "bash"
                        | "sh"
                        | "zsh"
                        | "fish"
                        | "wsl"
                        | "wslhost"
                        | "putty"
                        | "termius"
                        | "searchhost"
                        | "startmenuexperiencehost"
                        | "searchapp"
                        | "searchui"
                        | "spotlight"
                        | "iterm"
                        | "iterm2"
                        | "warp"
                        | "kitty"
                        | "alacritty"
                        | "wezterm"
                        | "wezterm-gui"
                        | "ghostty"
                        | "hyper"
                        | "tabby"
                        | "rio"
                        | "konsole"
                        | "gnome-terminal"
                        | "xterm"
                ) || bundle
                    .trim()
                    .to_ascii_lowercase()
                    .starts_with("microsoft.windowsterminal")
                    || bundle.trim().to_ascii_lowercase().starts_with("microsoft.powershell")
                    || bundle
                        .trim()
                        .to_ascii_lowercase()
                        .starts_with("microsoft.windows.search")
                    || bundle
                        .trim()
                        .to_ascii_lowercase()
                        .starts_with("microsoft.windows.startmenuexperiencehost");
                if is_term {
                    return Err("bad_command: timed_keys refused in terminal or launcher".into());
                }
            }
            if let ax_guard::AxReadOutcome::Resolved(snap) =
                self.b.ax.review_focused_with_budget(None, ax_guard::QUERY_BUDGET_MS)
            {
                let role_low = snap.role.trim().to_ascii_lowercase();
                let norm_role = normalize_focus_role(&snap.role);
                let is_editable = matches!(
                    role_low.as_str(),
                    "edit"
                        | "document"
                        | "combobox"
                        | "field"
                        | "password"
                        | "axtextfield"
                        | "axtextarea"
                        | "axsearchfield"
                        | "axcombobox"
                        | "axsecuretextfield"
                ) || matches!(norm_role.as_str(), "field" | "document" | "combobox");
                if is_editable {
                    return Err("bad_command: timed_keys refused in editable text field".into());
                }
                let has_space = segments.iter().any(|s| s.key == "space");
                let is_clickable = matches!(
                    role_low.as_str(),
                    "button"
                        | "hyperlink"
                        | "link"
                        | "checkbox"
                        | "radiobutton"
                        | "menuitem"
                        | "splitbutton"
                        | "axbutton"
                        | "axcheckbox"
                        | "axradiobutton"
                        | "axlink"
                        | "axmenuitem"
                        | "axmenubutton"
                        | "axpopupbutton"
                        | "axdisclosuretriangle"
                ) || norm_role == "button";
                if has_space && is_clickable {
                    return Err("bad_command: timed_keys space refused on clickable control".into());
                }
            }
        }
        let fallback_keyboard_mapping = || {
            let region = self
                .b
                .capture
                .display_bounds(self.cfg.scope.display())
                .unwrap_or([0.0, 0.0, 1280.0, 800.0]);
            Mapping {
                region,
                frame: [region[2].max(1.0) as u32, region[3].max(1.0) as u32],
            }
        };
        let (seq_opt, mapping, has_real_mapping) = match c.frame_seq.or(c.seq) {
            Some(req_seq) => match self.frames.iter().find(|(s, _)| *s == req_seq) {
                Some((_, m)) => (Some(req_seq), *m, true),
                None => return Err("stale_target".into()),
            },
            None if is_pure_keyboard => match self.frames.back() {
                Some((s, m)) => (Some(*s), *m, true),
                None => (None, fallback_keyboard_mapping(), false),
            },
            None => return Err("no_frame_mapping".into()),
        };
        if has_real_mapping && self.b.capture.display_bounds(self.cfg.scope.display()) != Some(mapping.region) {
            return Err("stale_target".into());
        }
        let display_scale = self.b.capture.display_scale_factor(self.cfg.scope.display());
        let events = plan::plan_with(
            &line,
            &mapping,
            None,
            plan::PlanOptions {
                background: self.cfg.mode == Mode::Background,
                scale: display_scale,
            },
        )?;
        let mut cursor = self.b.probe.pointer();
        for ev in &events {
            match ev {
                plan::PlannedEvent::MouseMove { x, y } => {
                    let pt = Point { x: *x, y: *y };
                    if !privacy::point_in_bounds(pt, mapping.region) {
                        return Err("off_target_window".into());
                    }
                    cursor = Some(pt);
                }
                plan::PlannedEvent::MouseDown { .. } | plan::PlannedEvent::Scroll { .. } => {
                    if let Some(pt) = cursor
                        && !privacy::point_in_bounds(pt, mapping.region)
                    {
                        return Err("off_target_window".into());
                    }
                }
                _ => {}
            }
        }
        let direct_review =
            self.seed_live || c.epoch.is_some() || c.sensitive_intent == Some(true) || c.confirm_handoff == Some(true);
        // Gate 3 (<0.5 ms): 64x64 local ROI mutation check before pointer actions
        // (ADR 0001: check start, all polyline waypoints, and drop target for drags,
        // plus scroll and move; gated on `direct_review`, matching macOS).
        if direct_review {
            let mut roi_points: Vec<(i64, i64)> = Vec::new();
            match &line {
                Line::Click { x, y, .. } | Line::Double { x, y } | Line::Scroll { x, y, .. } | Line::Move { x, y } => {
                    roi_points.push((*x, *y));
                }
                Line::Drag {
                    x1,
                    y1,
                    x2,
                    y2,
                    waypoints,
                } => {
                    roi_points.push((*x1, *y1));
                    roi_points.extend(waypoints.iter().copied());
                    roi_points.push((*x2, *y2));
                }
                _ => {}
            }
            if let Some(seq) = seq_opt {
                let is_simple_click = matches!(
                    &line,
                    Line::Click {
                        button: lines::Button::Left,
                        ..
                    } | Line::Double { .. }
                );
                let mut mutated = false;
                for (fx, fy) in roi_points {
                    if self.b.capture.check_roi_mutated(
                        seq,
                        fx.clamp(i32::MIN as i64, i32::MAX as i64) as i32,
                        fy.clamp(i32::MIN as i64, i32::MAX as i64) as i32,
                        FinalReviewGate::DEFAULT_ROI_PATCH_RADIUS,
                    ) {
                        mutated = true;
                        break;
                    }
                }
                if mutated {
                    let mut animated_reobserved_ok = false;
                    let click_global = if is_simple_click {
                        events.iter().find_map(|e| match e {
                            plan::PlannedEvent::MouseMove { x, y } => Some((*x, *y)),
                            _ => None,
                        })
                    } else {
                        None
                    };
                    if is_simple_click
                        && approved.is_none()
                        && c.sensitive_intent != Some(true)
                        && let Some(pt) = click_global
                    {
                        let (rec_supported, cur_recipient) = self.resolve_review_recipient(Some(pt));
                        let has_recent_risk_dialog = self.last_high_risk_dialog.as_ref().is_some_and(|(owner, t)| {
                            t.elapsed() < DIALOG_HINT_TTL && (*owner == cur_recipient || owner.is_none())
                        });
                        if !has_recent_risk_dialog
                            && let ax_guard::AxReadOutcome::Resolved(snap) =
                                self.b
                                    .ax
                                    .review_point_with_budget(pt.0, pt.1, None, ax_guard::QUERY_BUDGET_MS)
                            && let Some(kind) = animated_gate3_kind(&snap)
                        {
                            let candidate_window_stamp = match kind {
                                Gate3AnimatedKind::NamedControl => Some(None),
                                Gate3AnimatedKind::WebCanvasSurface => {
                                    if rec_supported
                                        && let Some(binding) = cur_recipient
                                        && let Some(win_stamp) = self.resolve_gate3_window_stamp(pt, binding, &snap)
                                    {
                                        Some(Some(win_stamp))
                                    } else {
                                        None
                                    }
                                }
                            };
                            if let Some(window_stamp) = candidate_window_stamp {
                                let matches_memo = self.gate3_animated_memo.as_ref().is_some_and(|memo| {
                                    memo.kind == kind
                                        && memo.surface_epoch == self.surface_epoch
                                        && seq > memo.frame_seq
                                        && memo.recorded_at.elapsed() <= ANIMATED_GATE3_TTL
                                        && points_within_px(Some(pt), Some(memo.point), ANIMATED_GATE3_MAX_DISTANCE_PX)
                                        && match kind {
                                            Gate3AnimatedKind::NamedControl => {
                                                named_control_snapshot_matches(&memo.snapshot, &snap)
                                                    && (!memo.recipient_supported
                                                        || (rec_supported
                                                            && cur_recipient.is_some()
                                                            && cur_recipient == memo.recipient))
                                            }
                                            Gate3AnimatedKind::WebCanvasSurface => {
                                                web_canvas_snapshot_matches(&memo.snapshot, &snap)
                                                    && rec_supported
                                                    && cur_recipient.is_some()
                                                    && cur_recipient == memo.recipient
                                                    && memo.window_stamp.is_some()
                                                    && memo.window_stamp == window_stamp
                                            }
                                        }
                                });
                                if matches_memo {
                                    self.gate3_animated_memo = None;
                                    animated_reobserved_ok = true;
                                } else {
                                    self.gate3_animated_memo = Some(Gate3AnimatedTargetMemo {
                                        kind,
                                        point: pt,
                                        frame_seq: seq,
                                        surface_epoch: self.surface_epoch,
                                        recipient_supported: rec_supported,
                                        recipient: cur_recipient,
                                        window_stamp,
                                        snapshot: snap,
                                        recorded_at: Instant::now(),
                                    });
                                }
                            } else {
                                self.gate3_animated_memo = None;
                            }
                        } else {
                            self.gate3_animated_memo = None;
                        }
                    } else {
                        self.gate3_animated_memo = None;
                    }
                    if !animated_reobserved_ok {
                        if approved.is_some() {
                            self.push_dialogue_diag("dialogue_retry_reject", Some("gate3_roi"), None);
                        }
                        self.final_gate.record_veto(FinalReviewVetoGate::Gate3SurfaceMutation);
                        return Err("stale_target".into());
                    }
                } else {
                    self.gate3_animated_memo = None;
                }
            }
        }
        // Gate 4 (50 ms local single-point UIA/AX high-risk review, strictly aligned
        // with macOS `reviewAct = acting && config.confirmations`).
        if self.cfg.confirm_risky && direct_review || approved.is_some() {
            let held = self.b.input.held();
            let chord = match &line {
                Line::Press { keys } => ax_guard::match_risk_key_chord(keys, &held),
                Line::Hold { key } => ax_guard::match_risk_key_chord(std::slice::from_ref(key), &held),
                Line::TimedKeys { segments } => {
                    let ks: Vec<String> = segments.iter().map(|s| s.key.clone()).collect();
                    ax_guard::match_risk_key_chord(&ks, &held)
                }
                _ => None,
            };
            let send_chord = match &line {
                Line::Press { keys } => ax_guard::match_send_key_chord(keys, &held),
                Line::Hold { key } => ax_guard::match_send_key_chord(std::slice::from_ref(key), &held),
                Line::TimedKeys { segments } => {
                    let ks: Vec<String> = segments.iter().map(|s| s.key.clone()).collect();
                    ax_guard::match_send_key_chord(&ks, &held)
                }
                _ => None,
            };
            let pointer_review = ax_guard::needs_pointer_review(&line);
            let point_f = if pointer_review {
                events
                    .iter()
                    .find_map(|e| match e {
                        plan::PlannedEvent::MouseMove { x, y } => Some((*x, *y)),
                        _ => None,
                    })
                    .or_else(|| {
                        self.b
                            .probe
                            .pointer()
                            .filter(|p| privacy::point_in_bounds(*p, mapping.region))
                            .map(|p| (p.x, p.y))
                    })
            } else {
                None
            };
            let drop_point_f = if matches!(&line, Line::Drag { .. }) {
                events.iter().rev().find_map(|e| match e {
                    plan::PlannedEvent::MouseMove { x, y } => Some((*x, *y)),
                    _ => None,
                })
            } else {
                None
            };
            let drag_waypoints_f: Vec<(f64, f64)> = match &line {
                Line::Drag { waypoints, .. } => waypoints
                    .iter()
                    .filter_map(|&(wx, wy)| mapping.to_global(wx, wy).ok())
                    .collect(),
                _ => Vec::new(),
            };
            if let Some(d) = approved {
                let cmd_matches = if d.is_click {
                    dialogue_verb_tag(&line) == d.verb
                        && points_within_px(point_f, d.point, 2.5)
                        && points_within_px(drop_point_f, d.drop_point, 2.5)
                        && waypoints_within_px(&drag_waypoints_f, &d.waypoints, 2.5)
                } else {
                    c.line == d.line
                };
                if !cmd_matches {
                    self.push_dialogue_diag("dialogue_retry_reject", Some("cmd_mismatch"), None);
                    self.final_gate.record_veto(FinalReviewVetoGate::Gate2ReadOnlyOrTarget);
                    return Err("stale_target".into());
                }
                let (rec_supported, current_recipient) = self.resolve_review_recipient(point_f);
                if d.recipient_supported {
                    if d.recipient.is_none() || !rec_supported || current_recipient.is_none() {
                        self.push_dialogue_diag("dialogue_retry_reject", Some("recipient_none"), None);
                        self.final_gate.record_veto(FinalReviewVetoGate::Gate2ReadOnlyOrTarget);
                        return Err("stale_target".into());
                    }
                    if current_recipient != d.recipient {
                        self.push_dialogue_diag("dialogue_retry_reject", Some("recipient_changed"), None);
                        self.final_gate.record_veto(FinalReviewVetoGate::Gate2ReadOnlyOrTarget);
                        return Err("stale_target".into());
                    }
                }
                if d.is_click || d.is_focus_key {
                    let budget = ax_guard::APPROVED_QUERY_BUDGET_MS;
                    let current_ax = if let Some(pt) = point_f {
                        self.inspect_pointer_outcome(pt, drop_point_f, &drag_waypoints_f, budget)
                    } else {
                        self.b.ax.review_focused_with_budget(None, budget)
                    };
                    let ax_reject: Option<&'static str> = if let Some(ref orig) = d.snapshot {
                        match &current_ax {
                            ax_guard::AxReadOutcome::Resolved(snap) if snap == orig => None,
                            ax_guard::AxReadOutcome::Resolved(_) => Some("ax_changed"),
                            ax_guard::AxReadOutcome::TimedOut => Some("ax_timeout"),
                            ax_guard::AxReadOutcome::Empty => Some("ax_empty"),
                            ax_guard::AxReadOutcome::Unavailable(_) => Some("ax_unavail"),
                        }
                    } else if !d.is_send_chord
                        && current_ax
                            .snapshot()
                            .is_some_and(|s| ax_guard::match_risk_keyword(s, d.is_return_submit).is_some())
                    {
                        Some("ax_unseen_risk")
                    } else {
                        None
                    };
                    if let Some(reason) = ax_reject {
                        self.push_dialogue_diag("dialogue_retry_reject", Some(reason), None);
                        self.final_gate.record_veto(FinalReviewVetoGate::Gate2ReadOnlyOrTarget);
                        return Err("stale_target".into());
                    }
                }
                self.push_dialogue_diag(
                    "dialogue_retry_ok",
                    Some(if d.is_click { "click" } else { "key" }),
                    None,
                );
            } else {
                let sensitive = c.sensitive_intent == Some(true);
                let is_return_submit = ax_guard::is_return_submit(&line, &held);
                let is_focus_key =
                    chord.is_none() && (send_chord.is_some() || ax_guard::needs_focus_review(&line, &held));
                let ax_budget = if sensitive {
                    ax_guard::APPROVED_QUERY_BUDGET_MS
                } else {
                    ax_guard::QUERY_BUDGET_MS
                };
                let outcome = if let Some(pt) = point_f {
                    Some(self.inspect_pointer_outcome(pt, drop_point_f, &drag_waypoints_f, ax_budget))
                } else if pointer_review {
                    // Pointer press without readable coordinates (e.g. `hold mouse` with no probe):
                    // fail closed on sensitive turns rather than skipping Gate 4.
                    Some(ax_guard::AxReadOutcome::Empty)
                } else if is_focus_key {
                    Some(self.b.ax.review_focused_with_budget(None, ax_budget))
                } else {
                    None
                };
                let (_, current_recipient) = self.resolve_review_recipient(point_f);
                if let Some(snap) = outcome.as_ref().and_then(|v| v.snapshot()) {
                    if ax_guard::is_high_risk_dialog_text(&snap.dialog) {
                        self.last_high_risk_dialog = Some((current_recipient, Instant::now()));
                    } else if (snap.dialog.is_empty() || ax_guard::is_backs_out(snap))
                        && self
                            .last_high_risk_dialog
                            .as_ref()
                            .is_some_and(|(owner, _)| *owner == current_recipient)
                    {
                        self.last_high_risk_dialog = None;
                    }
                }
                let has_high_risk_dialog = self.last_high_risk_dialog.as_ref().is_some_and(|(owner, t)| {
                    t.elapsed() < DIALOG_HINT_TTL && (*owner == current_recipient || owner.is_none())
                });
                let veto: Option<(&'static str, String)> = if let Some(label) = chord {
                    Some((
                        "local_ax_guard_cancelled",
                        format!("即将执行高风险快捷键「{label}」，确认仅执行本次操作？"),
                    ))
                } else if let Some(label) = send_chord {
                    // Match macOS ClientSession (`sendChordRisk`): Ctrl/Cmd+Return
                    // unconditionally requires review regardless of focused sub-control.
                    Some((
                        "local_ax_guard_cancelled",
                        format!("快捷键「{label}」可能直接发送消息或提交表单，确认执行？"),
                    ))
                } else {
                    outcome.as_ref().and_then(|v| {
                        match ax_guard::evaluate_outcome(
                            v,
                            pointer_review,
                            is_return_submit,
                            sensitive || has_high_risk_dialog,
                        ) {
                            LocalRiskDecision::RequireReview {
                                refusal_error, summary, ..
                            } => Some((refusal_error, summary)),
                            LocalRiskDecision::Allow => None,
                        }
                    })
                };
                if let Some((error, summary)) = veto {
                    self.final_gate.record_veto(FinalReviewVetoGate::Gate4HighRiskSemantic);
                    let dialogue_handoff = c.confirm_handoff == Some(true)
                        && c.confirm_token.is_none()
                        && (self.seed_live || c.epoch.is_some())
                        && self.cfg.confirm == ConfirmPolicy::Defer;
                    if dialogue_handoff {
                        let (recipient_supported, recipient) = self.resolve_review_recipient(point_f);
                        let snapshot = outcome.as_ref().and_then(|v| v.snapshot()).cloned();
                        let diag_code = (i64::from(recipient.is_some()) * 10) + i64::from(snapshot.is_some());
                        self.push_dialogue_diag(
                            "dialogue_confirm_issued",
                            Some(if pointer_review { "click" } else { "key" }),
                            Some(diag_code),
                        );
                        let now = Instant::now();
                        self.dialogue_confirm = Some(PendingDialogueConfirm {
                            token: format!("cfm_{}", owner::random_hex()?),
                            summary,
                            verb: dialogue_verb_tag(&line),
                            line: c.line.clone(),
                            mode: c.mode.unwrap_or(self.cfg.mode),
                            display: self.cfg.scope.display(),
                            point: point_f,
                            drop_point: drop_point_f,
                            waypoints: drag_waypoints_f,
                            is_click: pointer_review,
                            is_focus_key,
                            is_return_submit,
                            is_send_chord: send_chord.is_some(),
                            recipient,
                            recipient_supported,
                            snapshot,
                            min_epoch: c.epoch,
                            physical_takeover_ts: self.final_gate.last_physical_takeover_ts(),
                            deadline: now + Duration::from_secs(300),
                        });
                        return Err("local_ax_guard_confirm".into());
                    }
                    return Err(error.into());
                }
            }
        }
        // Final sub-microsecond Gate 1 re-check right before OS dispatch in case
        // an interrupt fired during the <= 50 ms Gate 4 UIA read.
        if let Some(err) = self
            .final_gate
            .check_temporal_and_epoch(c.frame_ts, captured_ts, c.epoch, false)
            .error_code()
        {
            self.final_gate.record_veto(FinalReviewVetoGate::Gate1TemporalEpoch);
            return Err(err.into());
        }
        // Begin pointer animation ONLY after Gates 1-4 pass so vetoed commands never flash a click ripple.
        if c.readonly_mode != Some(true) {
            *pointer_anim = self.begin_pointer_overlay(c);
        }
        // Resolve standalone releases only. A complete click or drag owns its paired up event.
        let events = if let [plan::PlannedEvent::MouseUp { button }] = events.as_slice() {
            let bare = lines::bare_mouse_release(&c.line);
            match self.cfg.mode {
                Mode::Drive => {
                    let Some(button) = self.held_button((!bare).then_some(*button))? else {
                        return Ok(json!({ "via": "noop" }));
                    };
                    vec![plan::PlannedEvent::MouseUp { button }]
                }
                Mode::Background if bare => return Err("bad_command: release mouse needs a held button".into()),
                Mode::Background => events,
            }
        } else {
            events
        };
        // Idempotent hold/release (`R-PLAN-10`): suppress duplicate hold on an already-held
        // key/button or release on an unheld key.
        match events.as_slice() {
            [plan::PlannedEvent::KeyDown { key }] => {
                let canon = plan::canonical_plan_key(key);
                if self.b.input.held().iter().any(|h| plan::canonical_plan_key(h) == canon) {
                    return Ok(json!({ "via": "noop" }));
                }
            }
            [plan::PlannedEvent::KeyUp { key }] => {
                let canon = plan::canonical_plan_key(key);
                if !self.b.input.held().iter().any(|h| plan::canonical_plan_key(h) == canon) {
                    return Ok(json!({ "via": "noop" }));
                }
            }
            [plan::PlannedEvent::MouseDown { button }] => {
                let held_names = self.button_report().unwrap_or_else(|| self.unreported_buttons.names());
                if held_names.iter().any(|h| plan::mouse_button(h) == Some(*button)) {
                    return Ok(json!({ "via": "noop" }));
                }
            }
            _ => {}
        }
        if let Some((x, y)) = events.iter().rev().find_map(|event| match event {
            plan::PlannedEvent::MouseMove { x, y } => Some((*x, *y)),
            _ => None,
        }) {
            self.show_pointer(x, y);
        }
        let no_held_before = self.b.input.held().is_empty() && self.unreported_buttons.is_empty();
        let outcome = self.b.input.post(&events, self.cfg.mode, None);
        let mut receipt = self
            .finish_post(c, &events, outcome, captured_post)
            .inspect(|_| self.note_posted_buttons(&events))?;
        if matches!(&line, Line::Click { .. } | Line::Double { .. })
            && let Some((sx, sy)) = events.iter().find_map(|e| match e {
                // Windows targets the pixel containing the mapped point, including on displays left of zero.
                plan::PlannedEvent::MouseMove { x, y } if self.cfg.platform.as_deref() == Some("windows") => {
                    Some((x.floor() as i64, y.floor() as i64))
                }
                plan::PlannedEvent::MouseMove { x, y } => Some((x.round() as i64, y.round() as i64)),
                _ => None,
            })
            && let Some(obj) = receipt.as_object_mut()
        {
            obj.insert("screen_x".into(), Value::String(sx.to_string()));
            obj.insert("screen_y".into(), Value::String(sy.to_string()));
        }
        if matches!(&line, Line::TimedKeys { .. })
            && let Some(obj) = receipt.as_object_mut()
        {
            let completed_instant = captured_post.as_ref().and_then(|cp| cp.at).unwrap_or_else(Instant::now);
            let completed_s = completed_instant.saturating_duration_since(self.started).as_secs_f64();
            obj.insert("completed_at".into(), Value::String(format!("{completed_s:.6}")));
        }
        if self.cfg.mode == Mode::Drive
            && no_held_before
            && matches!(&line, Line::Type { text } if !text.is_empty())
            && self.b.input.take_drive_type_verified()
            && let Some(obj) = receipt.as_object_mut()
        {
            obj.insert("ax_result".into(), Value::String("insertion_verified".into()));
        }
        if self.cfg.mode == Mode::Background
            && let Some((bundle, app)) = self.b.input.last_background_target()
            && let Some(obj) = receipt.as_object_mut()
            && obj.get("ax_result").and_then(Value::as_str) != Some("insertion_verified")
        {
            if !bundle.is_empty() {
                obj.insert("target_bundle".into(), Value::String(bundle));
            }
            if !app.is_empty() {
                obj.insert("target_app".into(), Value::String(app));
            }
        }
        Ok(receipt)
    }

    /// Some backends report nothing or only "mouse". Only use local evidence
    /// for those. A specific report supersedes any earlier fallback.
    fn button_report(&mut self) -> Option<Vec<String>> {
        let names = self.b.input.held();
        if names.is_empty()
            || (names.iter().any(|key| key == "mouse") && !names.iter().any(|key| plan::mouse_button(key).is_some()))
        {
            return None;
        }
        self.unreported_buttons.clear();
        Some(names)
    }

    fn held_button(&mut self, requested: Option<lines::Button>) -> Result<Option<lines::Button>, String> {
        let held = self.button_report().unwrap_or_else(|| self.unreported_buttons.names());
        let mut buttons = held
            .iter()
            .filter_map(|key| plan::mouse_button(key))
            .filter(|b| requested.is_none_or(|r| *b == r));
        let first = buttons.next();
        if buttons.next().is_some() {
            return Err("bad_command: multiple mouse buttons held, specify which to release".into());
        }
        Ok(first)
    }

    fn note_posted_buttons(&mut self, events: &[plan::PlannedEvent]) {
        if self.cfg.mode != Mode::Drive {
            return;
        }
        if let [down @ plan::PlannedEvent::MouseDown { .. }] = events
            && self.button_report().is_none()
        {
            self.unreported_buttons.apply(down);
        }
        if !self.unreported_buttons.is_empty() {
            for event in events {
                if matches!(event, plan::PlannedEvent::MouseUp { .. }) {
                    self.unreported_buttons.apply(event);
                }
            }
        }
    }

    /// Let go of every key and button the agent holds (drive mode), as a stop
    /// does: a held mouse button goes back to where it went down first.
    /// Returns the names released; a failure is logged, never fatal.
    pub fn release_input(&mut self) -> Vec<String> {
        self.release_input_inner(false)
    }

    fn release_input_inner(&mut self, preserve_dialogue_confirm: bool) -> Vec<String> {
        if !preserve_dialogue_confirm {
            self.dialogue_confirm = None;
        }
        self.gate3_animated_memo = None;
        let released = self.release(true);
        self.sync_agent_busy(false);
        released
    }

    /// Release active OS screen-capture streams (so system indicators like the
    /// Windows WGC yellow border disappear when a run finishes or stops) while
    /// keeping the session connection reusable.
    pub fn stop_capture(&mut self) {
        self.dialogue_confirm = None;
        self.gate3_animated_memo = None;
        self.surface_epoch = self.surface_epoch.wrapping_add(1);
        self.last_frame_captured_at = None;
        self.frames_held = None;
        self.frames_held_pending_since = None;
        self.b.capture.stop_capture();
    }

    fn release(&mut self, back: bool) -> Vec<String> {
        self.unreported_buttons.clear();
        let res = if back {
            self.b.input.let_go()
        } else {
            self.b.input.release_all()
        };
        match res {
            Ok(names) => names,
            Err(e) => {
                push_bounded(&mut self.log, format!("release failed: {e}"));
                Vec::new()
            }
        }
    }

    /// The OS user-input monitor, polled between brain messages and before
    /// every command.
    pub fn set_user_monitor(&mut self, monitor: UserMonitor) {
        self.monitor = Some(monitor);
    }

    /// Feed everything the user did since the last poll to the session.
    /// Returns the strongest decision (KillAll over Interrupt over Ignore).
    pub fn poll_user(&mut self) -> Result<Decision, String> {
        if self.final_gate.stopped() {
            self.send_user_stop()?;
            return Ok(Decision::KillAll);
        }
        let events = match self.monitor.as_mut() {
            Some(m) => m(),
            None => return Ok(Decision::Ignore),
        };
        let mut strongest = Decision::Ignore;
        for e in events {
            match self.on_user_event(e)? {
                Decision::KillAll => strongest = Decision::KillAll,
                Decision::Interrupt if strongest == Decision::Ignore => strongest = Decision::Interrupt,
                _ => {}
            }
        }
        Ok(strongest)
    }

    fn show_pointer(&self, _x: f64, _y: f64) {}

    /// `open "name"`: native app / URL / folder launch in owner-authorized Windows Drive mode (`CAP-OPEN-01`).
    fn open(&mut self, name: &str) -> Result<Value, String> {
        if self.cfg.mode == Mode::Drive
            && self.cfg.platform.as_deref() == Some("windows")
            && self.cfg.owner_token.is_some()
            && self.b.input.held().is_empty()
        {
            if let Err(err) = self.b.input.open_app(name) {
                let code = err.split(':').next().unwrap_or(&err).trim();
                if matches!(
                    code,
                    "open_not_found"
                        | "ambiguous_app"
                        | "open_scheme_refused"
                        | "open_invalid_url"
                        | "open_unavailable"
                ) {
                    push_bounded(
                        &mut self.log,
                        format!("open_diag code={code} query_kind={}", open_diag_query_kind(name)),
                    );
                }
                return Err(err);
            }
            let reported_via = self.b.input.take_posted_via();
            let opened_bundle = self
                .b
                .input
                .take_opened_bundle()
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty() && s.len() <= 255);
            let kind = match reported_via {
                Some("workspace:app") => "app",
                Some("workspace:url") => "url",
                Some("workspace:draft") => "draft",
                Some("workspace:folder") => "folder",
                _ => open_receipt_kind(name),
            };
            return if kind == "app" {
                let mut obs = json!({"via": "workspace", "open": "app", "opened_app": name});
                if let Some(bundle) = opened_bundle {
                    obs["opened_bundle"] = json!(bundle);
                }
                Ok(obs)
            } else {
                Ok(json!({"via": "workspace", "open": kind}))
            };
        }
        Err("bad_command: this client cannot open apps or folders yet".into())
    }

    /// Feed one user input event from the OS monitor. Esc twice stops the
    /// session for good; other user input NACKs what is in flight.
    ///
    /// Takeover follows the macOS client: it applies while commands are in
    /// flight or the agent holds a key or button, and not in background mode
    /// (the user keeps working elsewhere there). Esc twice applies in every
    /// mode. Both let go of whatever the agent holds.
    pub fn on_user_event(&mut self, e: UserEvent) -> Result<Decision, String> {
        if e.tag != safety::EVENT_TAG && matches!(e.kind, safety::UserEventKind::KeyDown { escape: true }) {
            self.escape_pressed = true;
            // A failed feedback write must not suppress the second-Esc kill switch.
            let _ = self.dismiss_ink();
        }
        if e.tag != safety::EVENT_TAG
            && matches!(
                e.kind,
                safety::UserEventKind::KeyDown { .. }
                    | safety::UserEventKind::MouseDown
                    | safety::UserEventKind::Scroll
            )
        {
            let now = self.now();
            if self.final_gate.in_takeover_cooldown(now) {
                self.final_gate.record_physical_activity(now);
            }
        }
        let interrupts = self.cfg.mode == Mode::Drive;
        let busy = interrupts
            && (!self.queue.is_empty() || !self.b.input.held().is_empty() || !self.unreported_buttons.is_empty());
        let d = self.arbiter.observe(e, busy);
        match d {
            Decision::Ignore => {}
            Decision::Interrupt => {
                // Physical takeover cancels this batch without ending live
                // capture or wiping the frame ring (so stale post-takeover commands
                // receive recoverable `stale_context`, not terminal `no_frame_mapping`).
                self.interrupted = true;
                self.takeover_pending = true;
                if self.final_gate.run().is_some() {
                    self.clear_transient_observations();
                }
                self.halt(NackScope::UserInput, Some(NackReason::UserTakeover))?;
            }
            Decision::KillAll => self.send_user_stop()?,
        }
        Ok(d)
    }

    /// `client.state` with held keys and pointer strictly filtered to the shared display.
    /// Off-display pointer coordinates are suppressed (`None`); `frontmost_app` is never leaked.
    pub fn send_state(
        &mut self,
        held: Vec<String>,
        pointer: Point,
        frontmost: Option<TargetBinding>,
    ) -> Result<(), String> {
        self.b.capture.refresh();
        let inside = self.b.capture.verify_display().is_ok()
            && self
                .b
                .capture
                .display_bounds(self.cfg.scope.display())
                .is_some_and(|bounds| privacy::point_in_bounds(pointer, bounds));
        let probe_front = frontmost.map(Some).or_else(|| self.b.probe.frontmost());
        self.send_state_wire(held, inside.then_some(pointer), probe_front, None)
    }

    fn send_state_wire(
        &mut self,
        held: Vec<String>,
        pointer: Option<Point>,
        probe_front: Option<Option<TargetBinding>>,
        editing_reply: Option<bool>,
    ) -> Result<(), String> {
        let (frames_held, frames_held_since) = match &self.frames_held {
            Some((why, since)) => (Some(why.clone()), Some(*since)),
            None => (None, None),
        };
        let frontmost = probe_front.flatten();
        let frontmost_app = privacy::frontmost_for_wire(frontmost, &self.cfg.scope);
        let frontmost_bundle = self.resolve_frontmost_bundle(frontmost);
        let ax_focus = self.active_ax_focus(probe_front);
        let state = ClientState {
            held,
            frontmost_app,
            frontmost_bundle,
            pointer,
            editing_reply,
            ax_focus,
            frames_held,
            frames_held_since,
        };
        self.send(ev::CLIENT_STATE, &state)
    }

    /// The CLI prints these once at exit, after releasing input.
    pub fn refusal_hints(&self) -> impl Iterator<Item = String> + '_ {
        self.refusals.iter().map(|r| format!("{}: {}", r.cmd_id, r.hint))
    }
}

/// Exit, an error or a panic: never leave a key or button down.
impl<T: Transport> Drop for Client<T> {
    fn drop(&mut self) {
        let _ = self.release_input();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::fakes::{self, FakeHandles};
    use crate::transport::{MemTransport, mem_pair};

    fn single_screen() -> (Client<MemTransport>, MemTransport, FakeHandles) {
        let (end, brain) = mem_pair();
        let (backends, h) = fakes::backends();
        let cfg = ClientConfig::new("stardive-windows/0.1");
        (Client::new(cfg, end, backends), brain, h)
    }

    fn drain(peer: &mut MemTransport) -> Vec<Value> {
        let mut out = Vec::new();
        while let Some(msg) = peer.recv(Duration::ZERO).unwrap() {
            if let Incoming::Text(text) = msg {
                out.push(serde_json::from_str(&text).unwrap());
            }
        }
        out
    }

    fn send_cmd(client: &mut Client<MemTransport>, peer: &mut MemTransport, cmds: Value) -> Vec<Value> {
        peer.send_text(encode(ev::COMMANDS, Some("s1"), 1.0, 99, &json!({"cmds": cmds})))
            .unwrap();
        client.pump(Duration::from_millis(200)).unwrap();
        drain(peer)
            .into_iter()
            .filter(|m| m["type"] == ev::COMMAND_RESULTS)
            .flat_map(|m| m["data"]["results"].as_array().cloned().unwrap_or_default())
            .collect()
    }

    fn last_frame_meta(peer: &mut MemTransport) -> Value {
        drain(peer)
            .into_iter()
            .rfind(|m| m["type"] == ev::FRAME_META)
            .expect("missing media.frame.meta")["data"]
            .clone()
    }

    #[test]
    fn desktop_live_routes_send_exact_start_and_stop() {
        let (mut client, mut peer, _) = single_screen();
        assert!(client.start_seed_live("qwen-direct").is_err());
        for (route, provider, speak) in [
            ("Raixis-Qwen", "raixis-realtime:qwen3.8-omni-flash-realtime", false),
            ("Raixis-Realtime", "raixis-realtime:1.3.0.0", true),
            ("Raixis-Live", "raixis:doubao-seed-2-2-turbo", false),
            ("Seed-Realtime", "seed-realtime:1.3.0.0", true),
        ] {
            client.start_seed_live(route).unwrap();
            client.stop_seed_live().unwrap();
            for (event, data) in [
                ("live.start", json!({"provider":provider,"speak":speak})),
                ("live.stop", json!({})),
            ] {
                let Some(Incoming::Text(line)) = peer.recv(Duration::ZERO).unwrap() else {
                    panic!("missing {event}");
                };
                let message: Value = serde_json::from_str(&line).unwrap();
                assert_eq!(message["type"], event);
                assert_eq!(message["data"], data);
            }
        }
        assert!(peer.recv(Duration::ZERO).unwrap().is_none());
    }

    #[test]
    fn a_close_behind_a_queued_label_still_prevents_capture() {
        for ask in [true, false] {
            let (wire, mut peer) = crate::transport::mem_pair();
            let (backends, handles) = crate::fakes::backends();
            let mut client = Client::new(ClientConfig::new("fixture"), wire, backends);
            peer.send_text(encode(
                ev::LABEL_UPDATED,
                Some("s"),
                0.0,
                1,
                &json!({"label":"Listening"}),
            ))
            .unwrap();
            drop(peer);
            let outcome = client.during_consent(|prompt| {
                if ask {
                    prompt();
                }
                Ok(())
            });
            assert_eq!(outcome.unwrap_err(), "brain closed the session");
            assert!(client.labels.is_empty());
            assert_eq!(*handles.grabs.borrow(), 0);
        }
    }

    #[test]
    fn a_refusal_hint_needs_one_unambiguous_input_family() {
        use crate::lines::parse;
        use crate::plan::plan;
        let m = Mapping {
            region: [0.0, 0.0, 10.0, 10.0],
            frame: [10, 10],
        };
        let planned = |l: &str| plan(&parse(l).unwrap(), &m).unwrap();
        assert_eq!(refusal_hint(&planned("click 1 1")), Some(POINTER_REFUSAL_HINT));
        assert_eq!(refusal_hint(&planned(r#"type "x""#)), Some(KEYBOARD_REFUSAL_HINT));
        assert_eq!(refusal_hint(&planned("press a")), Some(KEYBOARD_REFUSAL_HINT));
        assert_eq!(refusal_hint(&planned("wait 10")), None, "sleeps only");
        assert_eq!(refusal_hint(&[]), None, "nothing to post");
        let mixed = [planned("click 1 1"), planned("press a")].concat();
        assert_eq!(refusal_hint(&mixed), None, "both families: no guess");
    }

    #[test]
    fn frame_captured_at_bounds_conservative_time_and_rejects_invalid() {
        let started = Instant::now();
        let grab_started = started + Duration::from_millis(200);
        let post_grab = started + Duration::from_millis(210);

        assert_eq!(
            frame_captured_at(
                started,
                grab_started,
                post_grab,
                FrameCaptureTime::Known(started + Duration::from_millis(100)),
            ),
            0.1
        );
        assert_eq!(
            frame_captured_at(
                started,
                grab_started,
                post_grab,
                FrameCaptureTime::Known(started + Duration::from_millis(205)),
            ),
            0.2
        );
        assert_eq!(
            frame_captured_at(started, grab_started, post_grab, FrameCaptureTime::Unsupported),
            0.2
        );
        assert_eq!(
            frame_captured_at(started, grab_started, post_grab, FrameCaptureTime::Unavailable),
            0.0
        );
        assert_eq!(
            frame_captured_at(
                started,
                grab_started,
                post_grab,
                FrameCaptureTime::Known(post_grab + Duration::from_millis(1)),
            ),
            0.0
        );
        if let Some(before_session) = started.checked_sub(Duration::from_millis(50)) {
            assert_eq!(
                frame_captured_at(
                    started,
                    grab_started,
                    post_grab,
                    FrameCaptureTime::Known(before_session)
                ),
                0.0
            );
        }
    }

    #[test]
    fn send_text_with_live_provider_attaches_field_only_when_present() {
        let (mut c, mut peer, _) = single_screen();
        drain(&mut peer);

        c.send_text("plain command").unwrap();
        c.send_text_with_live_provider("qwen command", Some("raixis-realtime:qwen3.8-omni-flash-realtime"))
            .unwrap();
        c.send_text_with_live_provider("blank spec", Some("   ")).unwrap();

        let frames = drain(&mut peer);
        assert_eq!(frames.len(), 3);
        assert_eq!(frames[0]["type"], ev::INPUT_TEXT_APPEND);
        assert_eq!(frames[0]["data"]["text"], "plain command");
        assert!(frames[0]["data"].get("live_provider").is_none());

        assert_eq!(frames[1]["type"], ev::INPUT_TEXT_APPEND);
        assert_eq!(frames[1]["data"]["text"], "qwen command");
        assert_eq!(
            frames[1]["data"]["live_provider"],
            "raixis-realtime:qwen3.8-omni-flash-realtime"
        );

        assert_eq!(frames[2]["type"], ev::INPUT_TEXT_APPEND);
        assert_eq!(frames[2]["data"]["text"], "blank spec");
        assert!(frames[2]["data"].get("live_provider").is_none());
    }

    type RecordedChunks = Arc<std::sync::Mutex<Vec<(u32, Vec<u8>)>>>;

    struct RecordingVoice {
        chunks: RecordedChunks,
        flushes: Arc<std::sync::atomic::AtomicUsize>,
    }

    impl VoiceOutput for RecordingVoice {
        fn push_pcm16(&mut self, _ts: f64, seq: u32, pcm: &[u8]) {
            self.chunks.lock().unwrap().push((seq, pcm.to_vec()));
        }
        fn flush(&mut self) {
            self.flushes.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        }
    }

    #[test]
    fn session_declares_live_and_voice_out_and_handles_binary_audio_and_memory_set() {
        let (backends, _) = fakes::backends();
        let (client_t, mut peer) = mem_pair();
        let mut cfg = ClientConfig::new("stardive-windows/0.2");
        assert!(
            !cfg.advertise_live,
            "CLI default must not advertise live unless opted in"
        );
        cfg.advertise_live = true;
        let mut c = Client::new(cfg, client_t, backends);
        let chunks = Arc::new(std::sync::Mutex::new(Vec::new()));
        let flushes = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        c.set_voice_output(Box::new(RecordingVoice {
            chunks: Arc::clone(&chunks),
            flushes: Arc::clone(&flushes),
        }));

        // Drive session.create / session.created handshake.
        let created = json!({
            "session": "s_live_audio",
            "brain": "freefall/0.2",
            "provider": "raixis:doubao-seed-2-2-turbo",
        });
        peer.send_text(encode(ev::SESSION_CREATED, Some("s_live_audio"), 0.0, 1, &created))
            .unwrap();
        let got = c.start(Duration::from_secs(1)).unwrap();
        assert_eq!(got.session, "s_live_audio");

        let create_msg = match peer.recv(Duration::ZERO).unwrap().unwrap() {
            Incoming::Text(t) => serde_json::from_str::<Value>(&t).unwrap(),
            other => panic!("expected session.create, got {other:?}"),
        };
        let caps = create_msg["data"]["capabilities"].as_array().unwrap();
        assert!(caps.contains(&json!("live")));
        assert!(caps.contains(&json!("voice.out")));

        // Uplink 20 ms AudioIn (kind 2, 960 B) encodes 13-byte header + payload.
        let pcm_up = vec![0x2Au8; 960];
        c.send_audio_pcm16(11, &pcm_up).unwrap();
        let up_bin = match peer.recv(Duration::ZERO).unwrap().unwrap() {
            Incoming::Binary(b) => b,
            other => panic!("expected binary audio_in, got {other:?}"),
        };
        let (kind, _ts, seq, payload) = media::decode(&up_bin).unwrap();
        assert_eq!(kind, MediaKind::AudioIn);
        assert_eq!(seq, 11);
        assert_eq!(payload, pcm_up.as_slice());

        // Downlink VoiceOut (kind 3) streams into VoiceOutput instead of being dropped.
        let pcm_down = vec![0x55u8; 960];
        peer.send_binary(media::encode(MediaKind::VoiceOut, 0.5, 3, &pcm_down))
            .unwrap();
        assert_eq!(c.pump(Duration::ZERO).unwrap(), None);
        assert_eq!(c.voice_frames_received(), 1);
        assert_eq!(chunks.lock().unwrap().as_slice(), &[(3, pcm_down)]);

        // LiveActivity interrupted=true flushes downlink playback immediately.
        peer.send_text(encode(
            ev::LIVE_ACTIVITY,
            Some("s_live_audio"),
            0.6,
            2,
            &json!({"who": "user", "active": true, "interrupted": true}),
        ))
        .unwrap();
        let ev = c.pump(Duration::ZERO).unwrap();
        assert!(matches!(ev, Some(BrainEvent::LiveActivity(a)) if a.interrupted == Some(true)));
        assert_eq!(flushes.load(std::sync::atomic::Ordering::Relaxed), 1);

        // memory.set sync and cascade clear ("").
        c.send_memory_set("Stated preferences: 默认中文", Some(true), None)
            .unwrap();
        c.send_memory_set("", None, None).unwrap();
        c.send_memory_set("", Some(true), Some(true)).unwrap();
        let frames = drain(&mut peer);
        assert_eq!(frames.len(), 3);
        assert_eq!(frames[0]["type"], ev::MEMORY_SET);
        assert_eq!(
            frames[0]["data"],
            json!({"text": "Stated preferences: 默认中文", "enabled": true})
        );
        assert_eq!(frames[1]["type"], ev::MEMORY_SET);
        assert_eq!(frames[1]["data"], json!({"text": ""}));
        assert_eq!(frames[2]["type"], ev::MEMORY_SET);
        assert_eq!(frames[2]["data"], json!({"text": "", "enabled": true, "clear": true}));
    }

    #[test]
    fn hosted_qwen_live_text_enables_mapping_floor_without_flipping_seed_live() {
        let (wire, mut peer) = crate::transport::mem_pair();
        let (backends, _) = crate::fakes::backends();
        let mut cfg = ClientConfig::new("stardive-windows/test");
        cfg.mode = Mode::Drive;
        cfg.scope = CaptureScope::FullScreen { display: 1 };
        let mut c = Client::new(cfg, wire, backends);
        c.session = Some("s".into());

        // Plain text task does not advertise mapping_floor.
        c.send_text("plain").unwrap();
        assert!(c.capture_once().unwrap());
        assert!(last_frame_meta(&mut peer).get("mapping_floor").is_none());
        assert!(!c.seed_live);

        // Hosted Raixis Qwen live text task advertises mapping_floor so server click_history activates,
        // without misrepresenting voice live session state (`seed_live`).
        c.send_text_with_live_provider("open calc", Some("raixis-realtime:qwen3.8-omni-flash-realtime"))
            .unwrap();
        assert!(!c.seed_live);
        assert!(c.capture_once().unwrap());
        assert_eq!(last_frame_meta(&mut peer)["mapping_floor"], 0);

        // Switching back to a plain text task clears hosted_qwen_text cleanly.
        c.send_text("plain again").unwrap();
        assert!(c.capture_once().unwrap());
        assert!(last_frame_meta(&mut peer).get("mapping_floor").is_none());
    }

    #[test]
    fn slow_planner_turn_retains_frame_mapping_beyond_old_16_frame_window() {
        let (wire, mut peer) = crate::transport::mem_pair();
        let (backends, _) = crate::fakes::backends();
        let mut cfg = ClientConfig::new("stardive-windows/test");
        cfg.mode = Mode::Drive;
        cfg.scope = CaptureScope::FullScreen { display: 1 };
        let mut c = Client::new(cfg, wire, backends);
        c.session = Some("s".into());

        assert!(c.capture_once().unwrap()); // seq 1
        // Simulate a slow ~18 s HTTP planner turn at ~3.3 FPS (60 intervening frames).
        for _ in 0..60 {
            assert!(c.capture_once().unwrap());
        }
        drain(&mut peer);
        let results = send_cmd(
            &mut c,
            &mut peer,
            json!([{"cmd_id": "slow_click", "line": "click 640 360", "frame_seq": 1, "mode": "drive"}]),
        );
        assert_eq!(results[0]["ok"], true, "{results:?}");
    }

    #[test]
    fn live_activity_interrupt_clears_queue_releases_held_and_fences_gate() {
        let (end, mut peer) = mem_pair();
        let (backends, h) = fakes::backends();
        let mut cfg = ClientConfig::new("stardive-windows/0.1");
        cfg.mode = Mode::Drive;
        let mut c = Client::new(cfg, end, backends);
        assert!(c.capture_once().unwrap());
        drain(&mut peer);

        // Hold shift, then queue wait 5000 + click so queue is non-empty and shift is held.
        peer.send_text(encode(
            ev::COMMANDS,
            Some("s1"),
            1.0,
            10,
            &json!({"cmds": [
                {"cmd_id": "h1", "line": "hold shift", "mode": "drive", "seq": 1, "frame_seq": 1},
                {"cmd_id": "w1", "line": "wait 5000", "mode": "drive", "seq": 1, "frame_seq": 1},
                {"cmd_id": "c1", "line": "click 10 20", "mode": "drive", "seq": 1, "frame_seq": 1}
            ]}),
        ))
        .unwrap();
        c.pump(Duration::from_millis(200)).unwrap();
        assert_eq!(h.held.borrow().names(), vec!["shift"]);
        assert_eq!(c.queue.len(), 2);

        // Playback-only interruption (interrupted=true, cancel_actions=false) must NOT clear queue,
        // release held keys, or fence FinalReviewGate.
        peer.send_text(encode(
            ev::LIVE_ACTIVITY,
            Some("s1"),
            1.1,
            11,
            &json!({"who": "agent", "active": false, "interrupted": true, "cancel_actions": false}),
        ))
        .unwrap();
        c.pump(Duration::from_millis(100)).unwrap();
        assert_eq!(h.held.borrow().names(), vec!["shift"]);
        assert_eq!(c.queue.len(), 2);
        assert_eq!(c.final_gate().last_interrupt_ts(), 0.0);

        // manual_input acknowledgement must NOT fence or cancel queued actions either.
        peer.send_text(encode(
            ev::LIVE_ACTIVITY,
            Some("s1"),
            1.15,
            12,
            &json!({"who": "user", "active": false, "manual_input": true, "cancel_actions": true}),
        ))
        .unwrap();
        c.pump(Duration::from_millis(100)).unwrap();
        assert_eq!(h.held.borrow().names(), vec!["shift"]);
        assert_eq!(c.queue.len(), 2);
        assert_eq!(c.final_gate().last_interrupt_ts(), 0.0);

        // Full interrupt (interrupted=true, cancel_actions=true + epoch) clears queue, releases shift,
        // and advances FinalReviewGate interrupt watermark and epoch floor.
        peer.send_text(encode(
            ev::LIVE_ACTIVITY,
            Some("s1"),
            1.2,
            13,
            &json!({"who": "agent", "active": false, "interrupted": true, "cancel_actions": true, "epoch": 4}),
        ))
        .unwrap();
        c.pump(Duration::from_millis(100)).unwrap();
        assert!(
            h.held.borrow().is_empty(),
            "held modifier must be released on live.activity interrupt"
        );
        assert!(
            c.queue.is_empty(),
            "queued commands must be cleared on live.activity interrupt"
        );
        assert!(c.wake.is_none());
        let fence_ts = c.final_gate().last_interrupt_ts();
        assert!(fence_ts > 0.0);
        assert_eq!(c.final_gate().min_accepted_epoch(), 4);

        // A stale command referencing pre-interrupt frame_ts or older epoch is vetoed with zero delivery.
        drain(&mut peer);
        let posted_before = h.posted.borrow().len();
        let res_ts = send_cmd(
            &mut c,
            &mut peer,
            json!([
                {"cmd_id": "stale_ts", "line": "click 10 20", "mode": "drive", "seq": 1, "frame_seq": 1, "frame_ts": (fence_ts - 0.001).max(0.0), "epoch": 4}
            ]),
        );
        assert_eq!(res_ts[0]["ok"], false);
        assert_eq!(res_ts[0]["error"], "stale_context");
        assert_eq!(res_ts[0]["observed"]["posted"], "0");
        let res_ep = send_cmd(
            &mut c,
            &mut peer,
            json!([
                {"cmd_id": "stale_ep", "line": "click 10 20", "mode": "drive", "seq": 1, "frame_seq": 1, "frame_ts": fence_ts + 1.0, "epoch": 3}
            ]),
        );
        assert_eq!(res_ep[0]["ok"], false);
        assert_eq!(res_ep[0]["error"], "stale_context");
        assert_eq!(res_ep[0]["observed"]["posted"], "0");
        assert_eq!(h.posted.borrow().len(), posted_before);

        // Capture a fresh post-interrupt frame, then hold ctrl; default cancel_actions (omitted)
        // with interrupted=true also cancels actions & releases held keys.
        assert!(c.capture_once().unwrap());
        drain(&mut peer);
        let r_hold = send_cmd(
            &mut c,
            &mut peer,
            json!([{"cmd_id": "h2", "line": "hold ctrl", "mode": "drive", "seq": 2, "frame_seq": 2, "frame_ts": fence_ts + 1.0, "epoch": 4}]),
        );
        assert_eq!(r_hold[0]["ok"], true);
        assert_eq!(h.held.borrow().names(), vec!["control"]);
        peer.send_text(encode(
            ev::LIVE_ACTIVITY,
            Some("s1"),
            1.3,
            14,
            &json!({"who": "agent", "active": false, "interrupted": true}),
        ))
        .unwrap();
        c.pump(Duration::from_millis(100)).unwrap();
        assert!(h.held.borrow().is_empty());
    }

    #[test]
    fn batch_readonly_blocks_regular_override() {
        let (end, mut peer) = mem_pair();
        let (backends, h) = fakes::backends();
        let mut cfg = ClientConfig::new("stardive-windows/0.1");
        cfg.mode = Mode::Drive;
        let mut c = Client::new(cfg, end, backends);
        assert!(c.capture_once().unwrap());
        drain(&mut peer);
        peer.send_text(encode(
            ev::COMMANDS,
            Some("s1"),
            1.0,
            1,
            &json!({
                "readonly_mode": true,
                "cmds": [
                    {"cmd_id": "override_try", "line": "click 10 20", "mode": "drive", "seq": 1, "frame_seq": 1, "readonly_mode": false}
                ]
            }),
        ))
        .unwrap();
        c.pump(Duration::from_millis(200)).unwrap();
        let results = drain(&mut peer);
        let r = &results[0]["data"]["results"][0];
        assert_eq!(r["ok"], false);
        assert_eq!(r["error"], "readonly_mode");
        assert_eq!(r["observed"]["posted"], "0");
        assert!(h.posted.borrow().is_empty());
    }

    #[test]
    fn readonly_mode_skips_pointer_overlay_animation() {
        struct CountingOverlay {
            begins: std::rc::Rc<std::cell::Cell<usize>>,
            finishes: std::rc::Rc<std::cell::Cell<usize>>,
        }
        impl crate::backend::Overlay for CountingOverlay {
            fn draw(&mut self, _ink: &InkDraw, _region: [f64; 4], _frame: Option<[u32; 2]>) {}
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
                self.begins.set(self.begins.get() + 1);
            }
            fn finish_pointer(&mut self, _serial: u64, _ok: bool, _verb: &str) {
                self.finishes.set(self.finishes.get() + 1);
            }
            fn clear(&mut self) {}
        }

        let begins = std::rc::Rc::new(std::cell::Cell::new(0usize));
        let finishes = std::rc::Rc::new(std::cell::Cell::new(0usize));
        let (end, mut peer) = mem_pair();
        let (mut backends, h) = fakes::backends();
        backends.overlay = Some(Box::new(CountingOverlay {
            begins: begins.clone(),
            finishes: finishes.clone(),
        }));
        let mut cfg = ClientConfig::new("stardive-windows/0.1");
        cfg.mode = Mode::Drive;
        cfg.pointer_visual = true;
        let mut c = Client::new(cfg, end, backends);
        assert!(c.capture_once().unwrap());
        drain(&mut peer);

        // Read-only command must be rejected and must NEVER trigger pointer overlay animations.
        peer.send_text(encode(
            ev::COMMANDS,
            Some("s1"),
            1.0,
            1,
            &json!({
                "readonly_mode": true,
                "cmds": [
                    {"cmd_id": "ro_click", "line": "click 10 20", "mode": "drive", "seq": 1, "frame_seq": 1}
                ]
            }),
        ))
        .unwrap();
        c.pump(Duration::from_millis(200)).unwrap();
        let results = drain(&mut peer);
        let r = &results[0]["data"]["results"][0];
        assert_eq!(r["ok"], false);
        assert_eq!(r["error"], "readonly_mode");
        assert!(h.posted.borrow().is_empty());
        assert_eq!(begins.get(), 0);
        assert_eq!(finishes.get(), 0);

        // Normal (non-readonly) command still starts & finishes the pointer overlay.
        peer.send_text(encode(
            ev::COMMANDS,
            Some("s1"),
            2.0,
            2,
            &json!({
                "cmds": [
                    {"cmd_id": "ok_click", "line": "click 10 20", "mode": "drive", "seq": 1, "frame_seq": 1}
                ]
            }),
        ))
        .unwrap();
        c.pump(Duration::from_millis(200)).unwrap();
        let results = drain(&mut peer);
        let r = &results[0]["data"]["results"][0];
        assert_eq!(r["ok"], true);
        assert_eq!(begins.get(), 1);
        assert_eq!(finishes.get(), 1);
    }

    #[test]
    fn stop_capture_releases_os_streams_and_allows_reusing_session() {
        let (backends, handles) = fakes::backends();
        let cfg = ClientConfig::new("stardive-windows/0.1");
        let (end, mut peer) = mem_pair();
        let mut c = Client::new(cfg, end, backends);
        assert!(c.capture_once().unwrap());
        assert_eq!(*handles.grabs.borrow(), 1);
        assert!(c.last_frame_captured_at().is_some());
        drain(&mut peer);

        c.stop_capture();
        assert_eq!(*handles.stops.borrow(), 1);
        assert!(c.last_frame_captured_at().is_none());

        assert!(c.capture_once().unwrap());
        assert_eq!(*handles.grabs.borrow(), 2);
        assert!(c.last_frame_captured_at().is_some());
    }

    #[test]
    fn client_history_vectors_are_fifo_bounded_and_results_total_stays_monotonic() {
        let (backends, _) = fakes::backends();
        let cfg = ClientConfig::new("stardive-windows/0.1");
        let (end, mut peer) = mem_pair();
        let mut c = Client::new(cfg, end, backends);
        let total = MAX_HISTORY + 25;

        for i in 0..total {
            peer.send_text(encode(
                ev::LABEL_UPDATED,
                Some("s1"),
                i as f64,
                i as u64 + 1,
                &json!({"label": format!("L{i}")}),
            ))
            .unwrap();
            c.pump(Duration::from_millis(50)).unwrap();
        }
        assert_eq!(c.labels.len(), MAX_HISTORY);
        assert_eq!(c.labels.first().map(String::as_str), Some("L25"));
        assert_eq!(
            c.labels.last().map(String::as_str),
            Some(format!("L{}", total - 1).as_str())
        );

        for i in 0..total {
            peer.send_text(encode(
                ev::SAY,
                Some("s1"),
                i as f64,
                i as u64 + 1,
                &json!({"text": format!("S{i}")}),
            ))
            .unwrap();
            c.pump(Duration::from_millis(50)).unwrap();
        }
        assert_eq!(c.said.len(), MAX_HISTORY);
        assert_eq!(c.said.first().map(String::as_str), Some("S25"));

        for i in 0..total {
            peer.send_text(encode(
                ev::ERROR,
                Some("s1"),
                i as f64,
                i as u64 + 1,
                &json!({"code": "e", "message": format!("E{i}")}),
            ))
            .unwrap();
            c.pump(Duration::from_millis(50)).unwrap();
        }
        assert_eq!(c.log.len(), MAX_HISTORY);
        assert!(c.log.first().unwrap().ends_with("E25"));

        for i in 0..total {
            peer.send_text(encode(
                ev::COMMANDS,
                Some("s1"),
                i as f64,
                i as u64 + 1,
                &json!({"cmds": [{"cmd_id": format!("c{i}"), "line": "say ok", "mode": "drive"}]}),
            ))
            .unwrap();
            c.pump(Duration::from_millis(50)).unwrap();
            drain(&mut peer);
        }
        assert_eq!(c.results.len(), MAX_HISTORY);
        assert_eq!(c.results_total(), total);
        assert_eq!(c.results.first().unwrap().cmd_id, "c25");
        assert_eq!(c.results.last().unwrap().cmd_id, format!("c{}", total - 1));
    }

    #[test]
    fn drive_type_attaches_insertion_verified_only_when_input_backend_confirms() {
        struct ReadbackInput {
            verified: std::rc::Rc<std::cell::Cell<bool>>,
            last_verified: bool,
        }
        impl crate::backend::Input for ReadbackInput {
            fn name(&self) -> &'static str {
                "fake-win32"
            }
            fn post(
                &mut self,
                _events: &[plan::PlannedEvent],
                _mode: Mode,
                _target: Option<TargetBinding>,
            ) -> Result<&'static str, String> {
                self.last_verified = self.verified.get();
                Ok("hid-events")
            }
            fn take_drive_type_verified(&mut self) -> bool {
                std::mem::take(&mut self.last_verified)
            }
        }

        let verified = std::rc::Rc::new(std::cell::Cell::new(true));
        let (mut backends, _) = fakes::backends();
        backends.input = Box::new(ReadbackInput {
            verified: verified.clone(),
            last_verified: false,
        });
        let cfg = ClientConfig::new("stardive-windows/0.1");
        let (end, mut peer) = mem_pair();
        let mut c = Client::new(cfg, end, backends);
        assert!(c.capture_once().unwrap());
        drain(&mut peer);

        // Verified drive type -> observed includes ax_result = insertion_verified.
        peer.send_text(encode(
            ev::COMMANDS,
            Some("s1"),
            1.0,
            1,
            &json!({"cmds": [{"cmd_id": "t1", "line": "type hello", "mode": "drive", "seq": 1, "frame_seq": 1}]}),
        ))
        .unwrap();
        c.pump(Duration::from_millis(100)).unwrap();
        let msgs = drain(&mut peer);
        let r1 = &msgs[0]["data"]["results"][0];
        assert_eq!(r1["ok"], true);
        assert_eq!(r1["observed"]["via"], "hid-events");
        assert_eq!(r1["observed"]["ax_result"], "insertion_verified");

        // Unverified drive type -> ax_result omitted cleanly.
        verified.set(false);
        peer.send_text(encode(
            ev::COMMANDS,
            Some("s1"),
            2.0,
            2,
            &json!({"cmds": [{"cmd_id": "t2", "line": "type world", "mode": "drive", "seq": 1, "frame_seq": 1}]}),
        ))
        .unwrap();
        c.pump(Duration::from_millis(100)).unwrap();
        let msgs = drain(&mut peer);
        let r2 = &msgs[0]["data"]["results"][0];
        assert_eq!(r2["ok"], true);
        assert_eq!(r2["observed"]["via"], "hid-events");
        assert!(r2["observed"].get("ax_result").is_none());
    }

    #[test]
    fn effect_unknown_and_failed_close_chord_flush_queue_and_arm_post_action_boundary() {
        struct CloseFailingInput {
            posted_at: Option<Instant>,
            posted_via: Option<&'static str>,
            err: &'static str,
        }
        impl crate::backend::Input for CloseFailingInput {
            fn name(&self) -> &'static str {
                "fake-win32"
            }
            fn post(
                &mut self,
                _events: &[plan::PlannedEvent],
                _mode: Mode,
                _target: Option<TargetBinding>,
            ) -> Result<&'static str, String> {
                self.posted_at = Some(Instant::now());
                self.posted_via = Some("hid-events");
                std::thread::sleep(Duration::from_millis(35));
                Err(self.err.into())
            }
            fn let_go(&mut self) -> Result<Vec<String>, String> {
                // Mirror WinInput::release_with wiping state on cleanup; session must preserve pre-let_go facts.
                self.posted_at = None;
                self.posted_via = None;
                Ok(Vec::new())
            }
            fn take_posted_at(&mut self) -> Option<Instant> {
                self.posted_at.take()
            }
            fn take_posted_via(&mut self) -> Option<&'static str> {
                self.posted_via.take()
            }
        }

        let (mut backends, _) = fakes::backends();
        backends.input = Box::new(CloseFailingInput {
            posted_at: None,
            posted_via: None,
            err: "effect_unknown",
        });
        let mut cfg = ClientConfig::new("stardive-windows/0.1");
        cfg.platform = Some("windows".into());
        let (end, mut peer) = mem_pair();
        let mut c = Client::new(cfg, end, backends);
        assert!(c.capture_once().unwrap());
        drain(&mut peer);

        peer.send_text(encode(
            ev::COMMANDS,
            Some("s1"),
            1.0,
            1,
            &json!({
                "cmds": [
                    {"cmd_id": "close1", "line": "press alt+f4", "mode": "drive", "seq": 1, "frame_seq": 1},
                    {"cmd_id": "after1", "line": "click 10 20", "mode": "drive", "seq": 1, "frame_seq": 1},
                    {"cmd_id": "after2", "line": "type next", "mode": "drive", "seq": 1, "frame_seq": 1}
                ]
            }),
        ))
        .unwrap();
        c.pump(Duration::from_millis(100)).unwrap();
        let msgs = drain(&mut peer);
        let results = msgs[0]["data"]["results"].as_array().unwrap();
        assert_eq!(results.len(), 3);
        assert_eq!(results[0]["cmd_id"], "close1");
        assert_eq!(results[0]["ok"], false);
        assert_eq!(results[0]["error"], "effect_unknown");
        assert_eq!(results[0]["observed"]["via"], "hid-events");
        assert_eq!(results[0]["observed"]["posted"], "unknown");
        assert_eq!(results[0]["observed"]["quit"], "unverified");
        let close_at = results[0]["at"].as_f64().unwrap();
        let flushed_at = results[1]["at"].as_f64().unwrap();
        assert!(
            flushed_at - close_at >= 0.025,
            "close receipt `at` ({close_at}) must reflect posted timestamp before delayed flush ({flushed_at})"
        );
        assert_eq!(results[1]["cmd_id"], "after1");
        assert_eq!(results[1]["ok"], false);
        assert_eq!(results[1]["error"], "stale_target");
        assert_eq!(results[1]["observed"], json!({ "via": "none", "posted": "0" }));
        assert_eq!(results[2]["cmd_id"], "after2");
        assert_eq!(results[2]["ok"], false);
        assert_eq!(results[2]["error"], "stale_target");
        assert_eq!(results[2]["observed"], json!({ "via": "none", "posted": "0" }));
        // Posted error must still arm post-action verification boundary.
        assert!(c.take_action_posted_at().is_some());
    }

    #[test]
    fn client_state_suppresses_ax_focus_off_display_on_app_switch_and_bundle_during_frames_held() {
        use crate::ax_guard::{AxReadOutcome, AxTargetSnapshot};
        use crate::backend::{Accessibility, CAPTURE_FRAME_HELD};
        use crate::privacy::ProcessProbe;
        use std::cell::RefCell;
        use std::rc::Rc;

        struct FocusBundleProbe {
            front: Rc<RefCell<Option<Option<TargetBinding>>>>,
            ptr: Rc<RefCell<Option<Point>>>,
        }
        impl ProcessProbe for FocusBundleProbe {
            fn start_time(&self, pid: u32) -> Option<u64> {
                Some(pid as u64 * 10)
            }
            fn frontmost(&self) -> Option<Option<TargetBinding>> {
                *self.front.borrow()
            }
            fn pointer(&self) -> Option<Point> {
                *self.ptr.borrow()
            }
            fn frontmost_bundle(&self, binding: TargetBinding) -> Option<String> {
                Some(format!("app-{}.exe", binding.pid))
            }
        }

        struct CountingFocusAx {
            calls: Rc<RefCell<u32>>,
        }
        impl Accessibility for CountingFocusAx {
            fn tree(&mut self, _t: TargetBinding, _r: [f64; 4], _f: [u32; 2]) -> Result<Vec<privacy::AxNode>, String> {
                Ok(Vec::new())
            }
            fn act(
                &mut self,
                _t: TargetBinding,
                _e: &crate::protocol::AxElement,
                _a: &crate::backend::AxAction,
            ) -> Result<&'static str, String> {
                Ok("ax")
            }
            fn open_folder(
                &mut self,
                _t: TargetBinding,
                _e: &crate::protocol::AxElement,
            ) -> Result<&'static str, String> {
                Ok("ax")
            }
            fn review_focused(&mut self, _target: Option<TargetBinding>) -> AxReadOutcome {
                *self.calls.borrow_mut() += 1;
                AxReadOutcome::Resolved(AxTargetSnapshot {
                    role: "button".into(),
                    title: "Save".into(),
                    ..Default::default()
                })
            }
        }

        struct HoldableCapture {
            inner: fakes::FakeCapture,
            hold: Rc<RefCell<bool>>,
        }
        impl crate::backend::Capture for HoldableCapture {
            fn displays(&self) -> Vec<crate::protocol::DisplayInfo> {
                self.inner.displays()
            }
            fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
                self.inner.display_bounds(display)
            }
            fn grab(&mut self, d: u32, p: &privacy::CapturePlan) -> Result<crate::backend::Frame, String> {
                if *self.hold.borrow() {
                    return Err(CAPTURE_FRAME_HELD.into());
                }
                self.inner.grab(d, p)
            }
        }

        let app_a = TargetBinding {
            pid: 10,
            start_time: 100,
        };
        let app_b = TargetBinding {
            pid: 20,
            start_time: 200,
        };
        let front = Rc::new(RefCell::new(Some(Some(app_a))));
        // Cursor sits on unshared Display 2 the entire time to verify off-display
        // state clearing still transmits when `frontmost_bundle` / `ax_focus` clear!
        let ptr = Rc::new(RefCell::new(Some(Point { x: 2200.0, y: 300.0 })));
        let calls = Rc::new(RefCell::new(0u32));
        let hold = Rc::new(RefCell::new(false));

        let (mut backends, _) = fakes::backends();
        backends.probe = Box::new(FocusBundleProbe {
            front: front.clone(),
            ptr: ptr.clone(),
        });
        backends.ax = Box::new(CountingFocusAx { calls: calls.clone() });
        backends.capture = Box::new(HoldableCapture {
            inner: fakes::FakeCapture::new(),
            hold: hold.clone(),
        });

        let mut cfg = ClientConfig::new("stardive-windows/0.1");
        cfg.platform = Some("windows".into());
        cfg.mode = Mode::Drive;
        let (end, mut peer) = mem_pair();
        let mut c = Client::new(cfg, end, backends);
        assert!(c.capture_once().unwrap());
        drain(&mut peer);

        // Run a command while app_a is frontmost on the shared display (`pump` calls `sync_state`).
        peer.send_text(encode(
            ev::COMMANDS,
            Some("s1"),
            1.0,
            1,
            &json!({"cmds": [{"cmd_id": "cmd1", "line": "move 10 10", "mode": "drive", "seq": 1, "frame_seq": 1}]}),
        ))
        .unwrap();
        c.pump(Duration::from_millis(50)).unwrap();
        let st1_msgs = drain(&mut peer);
        let st1 = st1_msgs
            .iter()
            .rev()
            .find(|m| m["type"] == ev::CLIENT_STATE)
            .expect("expected client.state after cmd1");
        assert_eq!(st1["data"]["frontmost_bundle"], "app-10.exe");
        assert_eq!(st1["data"]["ax_focus"]["title"], "Save");
        assert_eq!(*calls.borrow(), 1);

        // 1. Focus moves to an unshared display (`Some(None)`) within 5 s:
        //    must immediately emit a clearing `client.state` with no `ax_focus` or `frontmost_bundle`.
        *front.borrow_mut() = Some(None);
        c.sync_state().unwrap();
        let st_off = drain(&mut peer);
        assert_eq!(
            st_off.len(),
            1,
            "must transmit clearing client.state when focus leaves shared display"
        );
        assert!(st_off[0]["data"].get("frontmost_bundle").is_none());
        assert!(st_off[0]["data"].get("ax_focus").is_none());

        // Finishing another command while focus is on the unshared display must NOT query `review_focused`.
        peer.send_text(encode(
            ev::COMMANDS,
            Some("s1"),
            2.0,
            2,
            &json!({"cmds": [{"cmd_id": "cmd2", "line": "move 20 20", "mode": "drive", "seq": 1, "frame_seq": 1}]}),
        ))
        .unwrap();
        c.pump(Duration::from_millis(50)).unwrap();
        drain(&mut peer);
        c.sync_state().unwrap();
        assert_eq!(
            *calls.borrow(),
            1,
            "must not query UIA focus when frontmost is on unshared display"
        );

        // 2. Focus returns to app_a, refreshes ax_focus, then switches to app_b within 5 s:
        //    stale `ax_focus` from app_a must not be emitted under app_b.
        *front.borrow_mut() = Some(Some(app_a));
        peer.send_text(encode(
            ev::COMMANDS,
            Some("s1"),
            3.0,
            3,
            &json!({"cmds": [{"cmd_id": "cmd3", "line": "move 30 30", "mode": "drive", "seq": 1, "frame_seq": 1}]}),
        ))
        .unwrap();
        c.pump(Duration::from_millis(50)).unwrap();
        let st_a_msgs = drain(&mut peer);
        let st_a = st_a_msgs
            .iter()
            .rev()
            .find(|m| m["type"] == ev::CLIENT_STATE)
            .expect("expected client.state after cmd3");
        assert_eq!(st_a["data"]["ax_focus"]["title"], "Save");

        *front.borrow_mut() = Some(Some(app_b));
        c.sync_state().unwrap();
        let st_b = drain(&mut peer);
        assert_eq!(st_b.len(), 1);
        assert_eq!(st_b[0]["data"]["frontmost_bundle"], "app-20.exe");
        assert!(st_b[0]["data"].get("ax_focus").is_none());

        // 3. Transient (<2.0s) `CAPTURE_FRAME_HELD` holds pixels immediately at 0 ms without
        // prematurely reporting `frames_held` on the wire, then reports `frames_held` once >= 2.0 s.
        *front.borrow_mut() = Some(Some(app_a));
        *hold.borrow_mut() = true;
        assert!(!c.capture_once().unwrap());
        let st_transient = drain(&mut peer);
        assert!(
            !st_transient
                .iter()
                .any(|m| m["type"] == ev::CLIENT_STATE && m["data"].get("frames_held").is_some()),
            "transient <2.0s hold must not report frames_held on wire: {st_transient:?}"
        );
        c.started -= Duration::from_millis(2050);
        assert!(!c.capture_once().unwrap());
        let st_held = drain(&mut peer);
        let held_state = st_held
            .iter()
            .rev()
            .find(|m| m["type"] == ev::CLIENT_STATE)
            .expect("expected client.state for sustained >=2.0s frames_held");
        assert_eq!(held_state["data"]["frames_held"], "password");
        assert!(held_state["data"].get("frontmost_bundle").is_none());
        assert!(held_state["data"].get("ax_focus").is_none());
    }

    #[test]
    fn pointerless_hold_mouse_on_unshared_display_refuses_off_target_window_before_gate4() {
        let (mut backends, handles) = fakes::backends();
        *handles.pointer.borrow_mut() = Some(Point { x: 2400.0, y: 400.0 });
        struct RiskyPointAx;
        impl crate::backend::Accessibility for RiskyPointAx {
            fn tree(&mut self, _t: TargetBinding, _r: [f64; 4], _f: [u32; 2]) -> Result<Vec<privacy::AxNode>, String> {
                Ok(Vec::new())
            }
            fn act(
                &mut self,
                _t: TargetBinding,
                _e: &crate::protocol::AxElement,
                _a: &crate::backend::AxAction,
            ) -> Result<&'static str, String> {
                Ok("ax")
            }
            fn open_folder(
                &mut self,
                _t: TargetBinding,
                _e: &crate::protocol::AxElement,
            ) -> Result<&'static str, String> {
                Ok("ax")
            }
            fn review_point(&mut self, _x: f64, _y: f64, _t: Option<TargetBinding>) -> crate::ax_guard::AxReadOutcome {
                panic!("Gate 4 review_point must never run for an off-display pointerless hold mouse");
            }
        }
        backends.ax = Box::new(RiskyPointAx);
        let mut cfg = ClientConfig::new("stardive-windows/0.1");
        cfg.platform = Some("windows".into());
        cfg.confirm_risky = true;
        let (end, mut peer) = mem_pair();
        let mut c = Client::new(cfg, end, backends);
        assert!(c.capture_once().unwrap());
        drain(&mut peer);

        peer.send_text(encode(
            ev::COMMANDS,
            Some("s1"),
            1.0,
            1,
            &json!({
                "cmds": [{
                    "cmd_id": "hm1",
                    "line": "hold mouse left",
                    "mode": "drive",
                    "seq": 1,
                    "frame_seq": 1,
                    "epoch": 1,
                    "sensitive_intent": true,
                    "confirm_handoff": true
                }]
            }),
        ))
        .unwrap();
        c.pump(Duration::from_millis(50)).unwrap();
        let msgs = drain(&mut peer);
        let r = &msgs[0]["data"]["results"][0];
        assert_eq!(r["ok"], false);
        assert_eq!(r["error"], "off_target_window");
        assert!(handles.posted.borrow().is_empty());
    }

    #[test]
    fn release_key_preserves_dialogue_confirm_and_idempotent_hold_release_are_noop() {
        assert!(preserves_dialogue_confirm("release shift"));
        assert!(preserves_dialogue_confirm("release control"));
        assert!(preserves_dialogue_confirm("release all"));
        assert!(preserves_dialogue_confirm("release mouse"));

        let (mut backends, handles) = fakes::backends();
        struct RiskyClickAx;
        impl crate::backend::Accessibility for RiskyClickAx {
            fn tree(&mut self, _t: TargetBinding, _r: [f64; 4], _f: [u32; 2]) -> Result<Vec<privacy::AxNode>, String> {
                Ok(Vec::new())
            }
            fn act(
                &mut self,
                _t: TargetBinding,
                _e: &crate::protocol::AxElement,
                _a: &crate::backend::AxAction,
            ) -> Result<&'static str, String> {
                Ok("ax")
            }
            fn review_point(&mut self, _x: f64, _y: f64, _t: Option<TargetBinding>) -> crate::ax_guard::AxReadOutcome {
                crate::ax_guard::AxReadOutcome::Resolved(crate::ax_guard::AxTargetSnapshot {
                    role: "Button".into(),
                    title: "永久删除".into(),
                    ..Default::default()
                })
            }
        }
        backends.ax = Box::new(RiskyClickAx);
        let mut cfg = ClientConfig::new("stardive-windows/0.1");
        cfg.platform = Some("windows".into());
        cfg.confirm_risky = true;
        cfg.confirm = ConfirmPolicy::Defer;
        let (end, mut peer) = mem_pair();
        let mut c = Client::new(cfg, end, backends);
        assert!(c.capture_once().unwrap());
        drain(&mut peer);

        // Idempotent hold / duplicate hold / release / duplicate release.
        peer.send_text(encode(
            ev::COMMANDS,
            Some("s1"),
            1.0,
            1,
            &json!({
                "cmds": [
                    {"cmd_id": "h1", "line": "hold shift", "mode": "drive", "seq": 1, "frame_seq": 1},
                    {"cmd_id": "h2", "line": "hold shift", "mode": "drive", "seq": 1, "frame_seq": 1}
                ]
            }),
        ))
        .unwrap();
        c.pump(Duration::from_millis(50)).unwrap();
        let msgs = drain(&mut peer);
        assert_eq!(msgs[0]["data"]["results"][0]["observed"]["via"], "hid-events");
        assert_eq!(msgs[0]["data"]["results"][1]["observed"]["via"], "noop");
        assert_eq!(handles.posted.borrow().len(), 1);

        // Trigger Gate 4 confirmation handoff while shift is held.
        peer.send_text(encode(
            ev::COMMANDS,
            Some("s1"),
            1.1,
            2,
            &json!({
                "cmds": [{
                    "cmd_id": "c1",
                    "line": "click 500 300",
                    "mode": "drive",
                    "seq": 1,
                    "frame_seq": 1,
                    "epoch": 1,
                    "confirm_handoff": true
                }]
            }),
        ))
        .unwrap();
        c.pump(Duration::from_millis(50)).unwrap();
        let ask_msgs = drain(&mut peer);
        let ask = &ask_msgs[0]["data"]["results"][0];
        assert_eq!(ask["ok"], false);
        assert_eq!(ask["error"], "local_ax_guard_confirm");
        let token = ask["observed"]["confirm_token"].as_str().unwrap().to_string();

        // Turn-end `release shift` + duplicate `release shift` must preserve confirm_token!
        peer.send_text(encode(
            ev::COMMANDS,
            Some("s1"),
            1.2,
            3,
            &json!({
                "cmds": [
                    {"cmd_id": "r1", "line": "release shift", "mode": "drive", "seq": 1, "frame_seq": 1, "epoch": 1},
                    {"cmd_id": "r2", "line": "release shift", "mode": "drive", "seq": 1, "frame_seq": 1, "epoch": 1}
                ]
            }),
        ))
        .unwrap();
        c.pump(Duration::from_millis(50)).unwrap();
        let rels = drain(&mut peer);
        assert_eq!(rels[0]["data"]["results"][0]["observed"]["via"], "hid-events");
        assert_eq!(rels[0]["data"]["results"][1]["observed"]["via"], "noop");

        // Retry with confirm_token still succeeds cleanly.
        peer.send_text(encode(
            ev::COMMANDS,
            Some("s1"),
            1.3,
            4,
            &json!({
                "cmds": [{
                    "cmd_id": "c2",
                    "line": "click 500 300",
                    "mode": "drive",
                    "seq": 1,
                    "frame_seq": 1,
                    "epoch": 1,
                    "confirm_token": token
                }]
            }),
        ))
        .unwrap();
        c.pump(Duration::from_millis(50)).unwrap();
        let ok_msgs = drain(&mut peer);
        let ok = &ok_msgs[0]["data"]["results"][0];
        assert_eq!(ok["ok"], true, "confirm_token must survive release <key>: {ok:?}");
    }

    #[test]
    fn polyline_drag_checks_intermediate_waypoints_in_gate3_and_gate4() {
        struct WaypointRoiCapture {
            inner: fakes::FakeCapture,
            mutated_at: (i32, i32),
        }
        impl crate::backend::Capture for WaypointRoiCapture {
            fn displays(&self) -> Vec<crate::protocol::DisplayInfo> {
                self.inner.displays()
            }
            fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
                self.inner.display_bounds(display)
            }
            fn grab(&mut self, display: u32, plan: &privacy::CapturePlan) -> Result<crate::backend::Frame, String> {
                self.inner.grab(display, plan)
            }
            fn check_roi_mutated(&mut self, _source_seq: u32, x: i32, y: i32, _radius: u32) -> bool {
                (x, y) == self.mutated_at
            }
        }
        struct WaypointRiskAx;
        impl crate::backend::Accessibility for WaypointRiskAx {
            fn tree(&mut self, _t: TargetBinding, _r: [f64; 4], _f: [u32; 2]) -> Result<Vec<privacy::AxNode>, String> {
                Ok(Vec::new())
            }
            fn act(
                &mut self,
                _t: TargetBinding,
                _e: &crate::protocol::AxElement,
                _a: &crate::backend::AxAction,
            ) -> Result<&'static str, String> {
                Ok("ax")
            }
            fn review_point(&mut self, x: f64, y: f64, _t: Option<TargetBinding>) -> crate::ax_guard::AxReadOutcome {
                if (x - 640.5).abs() <= 5.0 && (y - 400.5).abs() <= 5.0 {
                    crate::ax_guard::AxReadOutcome::Resolved(crate::ax_guard::AxTargetSnapshot {
                        role: "Button".into(),
                        title: "永久删除".into(),
                        ..Default::default()
                    })
                } else {
                    crate::ax_guard::AxReadOutcome::Resolved(crate::ax_guard::AxTargetSnapshot {
                        role: "Button".into(),
                        title: "Safe".into(),
                        ..Default::default()
                    })
                }
            }
        }

        // 1. Gate 3 ROI vetoes when only intermediate waypoint (300, 300) mutated.
        let (mut backends, handles) = fakes::backends();
        backends.capture = Box::new(WaypointRoiCapture {
            inner: fakes::FakeCapture::new(),
            mutated_at: (300, 300),
        });
        let mut cfg = ClientConfig::new("stardive-windows/0.1");
        cfg.platform = Some("windows".into());
        cfg.confirm_risky = false;
        let (end, mut peer) = mem_pair();
        let mut c = Client::new(cfg, end, backends);
        assert!(c.capture_once().unwrap());
        drain(&mut peer);
        peer.send_text(encode(
            ev::COMMANDS,
            Some("s1"),
            1.0,
            1,
            &json!({
                "cmds": [{
                    "cmd_id": "g3wp",
                    "line": "drag 100 100 300 300 100 200",
                    "mode": "drive",
                    "seq": 1,
                    "frame_seq": 1,
                    "epoch": 1
                }]
            }),
        ))
        .unwrap();
        c.pump(Duration::from_millis(50)).unwrap();
        let r_msgs = drain(&mut peer);
        let r = &r_msgs[0]["data"]["results"][0];
        assert_eq!(r["ok"], false);
        assert_eq!(r["error"], "stale_target");
        assert!(handles.posted.borrow().is_empty());

        // 2. Gate 4 inspects intermediate waypoint (640, 400) and rejects shifted waypoint on retry.
        let (mut backends2, handles2) = fakes::backends();
        backends2.ax = Box::new(WaypointRiskAx);
        let mut cfg2 = ClientConfig::new("stardive-windows/0.1");
        cfg2.platform = Some("windows".into());
        cfg2.confirm_risky = true;
        cfg2.confirm = ConfirmPolicy::Defer;
        let (end2, mut peer2) = mem_pair();
        let mut c2 = Client::new(cfg2, end2, backends2);
        assert!(c2.capture_once().unwrap());
        drain(&mut peer2);
        peer2
            .send_text(encode(
                ev::COMMANDS,
                Some("s1"),
                1.0,
                1,
                &json!({
                    "cmds": [{
                        "cmd_id": "g4wp1",
                        "line": "drag 100 100 640 400 100 200",
                        "mode": "drive",
                        "seq": 1,
                        "frame_seq": 1,
                        "epoch": 1,
                        "confirm_handoff": true
                    }]
                }),
            ))
            .unwrap();
        c2.pump(Duration::from_millis(50)).unwrap();
        let ask_msgs = drain(&mut peer2);
        let ask = &ask_msgs[0]["data"]["results"][0];
        assert_eq!(ask["ok"], false);
        assert_eq!(ask["error"], "local_ax_guard_confirm");
        let token = ask["observed"]["confirm_token"].as_str().unwrap().to_string();

        // Retry with shifted intermediate waypoint -> stale_target!
        peer2
            .send_text(encode(
                ev::COMMANDS,
                Some("s1"),
                1.1,
                2,
                &json!({
                    "cmds": [{
                        "cmd_id": "g4wp2",
                        "line": "drag 100 100 700 400 100 200",
                        "mode": "drive",
                        "seq": 1,
                        "frame_seq": 1,
                        "epoch": 1,
                        "confirm_token": token
                    }]
                }),
            ))
            .unwrap();
        c2.pump(Duration::from_millis(50)).unwrap();
        let shifted_msgs = drain(&mut peer2);
        let shifted = &shifted_msgs[0]["data"]["results"][0];
        assert_eq!(shifted["ok"], false);
        assert_eq!(shifted["error"], "stale_target");
        assert!(handles2.posted.borrow().is_empty());
    }

    #[test]
    fn hidpi_display_scale_factor_scales_drag_steps_even_when_displays_reports_1x() {
        struct HiDpiCapture;
        impl crate::backend::Capture for HiDpiCapture {
            fn displays(&self) -> Vec<crate::protocol::DisplayInfo> {
                // Mirror WinCapture::displays(): per-monitor DPI aware reports physical pixels with scale=1.0.
                vec![crate::protocol::DisplayInfo {
                    id: 1,
                    width_pt: 2000.0,
                    height_pt: 2000.0,
                    scale: 1.0,
                    origin: [0.0, 0.0],
                }]
            }
            fn display_scale_factor(&self, _display: u32) -> f64 {
                2.0
            }
            fn display_bounds(&self, _display: u32) -> Option<[f64; 4]> {
                Some([0.0, 0.0, 2000.0, 2000.0])
            }
            fn grab(
                &mut self,
                _display: u32,
                _plan: &crate::privacy::CapturePlan,
            ) -> Result<crate::backend::Frame, String> {
                Ok(crate::backend::Frame {
                    jpeg: fakes::FIXTURE_JPEG.to_vec(),
                    width: 2000,
                    height: 2000,
                })
            }
        }

        let (mut backends, handles) = fakes::backends();
        backends.capture = Box::new(HiDpiCapture);
        let mut cfg = ClientConfig::new("stardive-windows/0.1");
        cfg.platform = Some("windows".into());
        cfg.mode = Mode::Drive;
        let (end, mut peer) = mem_pair();
        let mut c = Client::new(cfg, end, backends);
        assert!(c.capture_once().unwrap());
        drain(&mut peer);

        // 960 physical px drag at 2x DPI = 480 logical pt -> 480 / 24 = 20 steps (21 MouseMoves total), not 32!
        let r = send_cmd(
            &mut c,
            &mut peer,
            json!([{
                "cmd_id": "hidpi_drag",
                "line": "drag 20 40 980 40",
                "mode": "drive",
                "seq": 1,
                "frame_seq": 1,
                "epoch": 1
            }]),
        );
        assert_eq!(r[0]["ok"], true, "{r:?}");
        let move_count = handles
            .posted
            .borrow()
            .iter()
            .filter(|(_, e)| matches!(e, plan::PlannedEvent::MouseMove { .. }))
            .count();
        assert_eq!(move_count, 21, "expected 1 start move + 20 logical-point drag steps");
    }

    #[test]
    fn windows_ctrl_alt_del_and_ctrl_alt_delete_are_both_refused() {
        let (backends, handles) = fakes::backends();
        let mut cfg = ClientConfig::new("stardive-windows/0.1");
        cfg.platform = Some("windows".into());
        cfg.mode = Mode::Drive;
        let (end, mut peer) = mem_pair();
        let mut c = Client::new(cfg, end, backends);
        assert!(c.capture_once().unwrap());
        drain(&mut peer);

        for (cid, line) in [
            ("cad1", "press ctrl+alt+del"),
            ("cad2", "press ctrl+alt+delete"),
            ("cad3", "press ctrl+alt+backspace"),
        ] {
            let r = send_cmd(
                &mut c,
                &mut peer,
                json!([{
                    "cmd_id": cid,
                    "line": line,
                    "mode": "drive",
                    "seq": 1,
                    "frame_seq": 1,
                    "epoch": 1
                }]),
            );
            assert_eq!(r[0]["ok"], false, "{line} must be refused: {r:?}");
            assert_eq!(r[0]["error"], "bad_command: system shortcut refused", "{line}: {r:?}");
        }
        assert!(handles.posted.borrow().is_empty());
    }
}
