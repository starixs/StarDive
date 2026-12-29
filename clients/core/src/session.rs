//! One client session with the brain: send single-screen frames, run the
//! brain's commands through the mode gate, answer confirmations and queries.
//!
//! Defaults: drive (foreground) mode, single selected screen capture,
//! confirmations denied by a client without UI, Esc twice stops everything.

mod annotations;
#[cfg(test)]
mod feature_tests;
use std::collections::VecDeque;
use std::sync::Arc;
use std::time::{Duration, Instant};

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
    /// Advertise `"ui.surface.v1"` (ephemeral island micro-surfaces) in `session.create`.
    pub advertise_ui_surface: bool,
    /// Advertise `"ui.pinned.v1"` (top-right pinned desktop widgets) in `session.create`.
    pub advertise_ui_pinned: bool,
    /// Render native overlay pointer/glass-cursor/ripple feedback for pointer actions.
    pub pointer_visual: bool,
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
            advertise_ui_surface: false,
            advertise_ui_pinned: false,
            pointer_visual: false,
            platform: platform_of(client_name).map(str::to_string),
            takeover_cooldown_secs: 0.0,
            owner_token: None,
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

fn frame_captured_at(
    started: Instant,
    grab_started: Instant,
    post_grab: Instant,
    reported: FrameCaptureTime,
) -> f64 {
    let pre_grab = grab_started.saturating_duration_since(started).as_secs_f64();
    match reported {
        FrameCaptureTime::Unsupported => pre_grab,
        FrameCaptureTime::Unavailable => 0.0,
        FrameCaptureTime::Known(at) if at > post_grab => 0.0,
        FrameCaptureTime::Known(at) => at.min(grab_started).saturating_duration_since(started).as_secs_f64(),
    }
}

// One outstanding authorization per connection. No UIA text or draft leaves the device.
struct LocalReview {
    id: String,
    token: String,
    summary: &'static str,
    line: String,
    epoch: Option<u64>,
    held: Vec<String>,
    mapping: Mapping,
    point: Option<(i32, i32)>,
    stamp: Vec<u8>,
    last_interrupt: f64,
    deadline: Instant,
    checked: Instant,
    shown: bool,
    approved: bool,
}

pub struct Client<T: Transport> {
    review: Option<LocalReview>,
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
            review: None,
            frame_times: VecDeque::new(),
            final_gate,
            last_open_id: None,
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

    pub fn has_pending_frame(&mut self) -> bool {
        self.b.capture.has_pending_frame()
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

    /// Clear stopped/interrupted state before starting a fresh task or live call
    /// on a persistent WebSocket session.
    pub fn reset_stopped_for_new_run(&mut self) {
        self.stopped = false;
        self.interrupted = false;
        self.clear_observations();
        self.arbiter.reset();
        self.queue.clear();
        self.wake = None;
        self.finished.clear();
        self.clear_pending_inspect();
        self.sync_agent_busy(false);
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
        self.review = None;
        self.interrupted = false;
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
        if self.cfg.advertise_live {
            capabilities.push(CAPABILITIES[1].to_string()); // "live"
            capabilities.push(CAPABILITIES[2].to_string()); // "voice.out"
        }
        if self.cfg.advertise_ui_surface {
            capabilities.push("ui.surface.v1".into());
            if self.cfg.advertise_ui_pinned {
                capabilities.push("ui.pinned.v1".into());
            }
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
        // in the Mac app. A brain started with a token closes a session that
        // does not prove it; one that does not answer is no more ours.
        while Instant::now() < deadline {
            if self.final_gate.stopped() {
                return Err("input: stopped".into());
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
            self.handle(&BrainEvent::SessionCreated(c.clone()))?;
            return Ok(c);
        }
        Err(format!("{NOT_OURS} (no session.created from the brain)"))
    }

    pub fn send_text(&mut self, text: &str) -> Result<(), String> {
        self.send_text_with_live_provider(text, None)
    }

    pub fn send_text_with_live_provider(&mut self, text: &str, live_provider: Option<&str>) -> Result<(), String> {
        let mut payload = json!({ "text": text });
        let provider = live_provider.map(str::trim).filter(|p| !p.is_empty());
        if let Some(provider) = provider {
            payload["live_provider"] = json!(provider);
        }
        self.send(ev::INPUT_TEXT_APPEND, &payload)?;
        self.hosted_qwen_text = provider == Some("raixis-realtime:qwen3.8-omni-flash-realtime");
        Ok(())
    }

    /// Send one raw 24 kHz mono PCM16LE microphone frame (`MediaKind::AudioIn`, kind 2).
    pub fn send_audio_pcm16(&mut self, seq: u32, pcm: &[u8]) -> Result<(), String> {
        self.t
            .send_binary(media::encode(MediaKind::AudioIn, self.now(), seq, pcm))
    }

    /// Finish a recording without authorizing a task. The user can change scope during ASR.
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

    fn unchanged(&mut self, r: &LocalReview) -> bool {
        self.local_review_enabled()
            && !self.stopped
            && r.held == self.b.input.held()
            && self.final_gate.last_interrupt_ts() == r.last_interrupt
            && self.frames.back().is_some_and(|(_, m)| *m == r.mapping)
            && Instant::now() < r.deadline
            && self.b.capture.review_stamp(self.cfg.scope.display(), r.point).as_ref() == Some(&r.stamp)
            && self.final_gate.last_interrupt_ts() == r.last_interrupt
            && Instant::now() < r.deadline
    }

    pub fn review_active(&self, id: &str) -> bool {
        !self.stopped()
            && self
                .review
                .as_ref()
                .is_some_and(|r| r.id == id && r.shown && Instant::now() < r.deadline)
    }

    fn check_waiting_review(&mut self) {
        if let Some(mut r) = self.review.take() {
            if r.checked.elapsed() >= Duration::from_millis(80) {
                if !self.unchanged(&r) {
                    return;
                }
                r.checked = Instant::now();
            }
            self.review = Some(r);
        }
    }

    /// Answer a pending `confirm.request` (used when `ConfirmPolicy::Defer` is active).
    pub fn send_confirm_reply(&mut self, confirm_id: &str, approved: bool) -> Result<(), String> {
        if approved && self.stopped() {
            return Err("input: stopped".into());
        }
        let mut approved = approved;
        if confirm_id.starts_with("local-") {
            approved &= self.review_active(confirm_id);
            if self.review.as_ref().is_some_and(|r| r.id == confirm_id) {
                if approved {
                    if let Some(r) = &mut self.review {
                        r.approved = true;
                    }
                } else {
                    self.review = None;
                }
            }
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
        self.final_gate.reset_epoch_for_new_live_run();
        self.hosted_qwen_text = false;
        if let Err(err) = self.send_live_start(provider, speak) {
            self.seed_live = false;
            return Err(err);
        }
        self.seed_live = true;
        Ok(())
    }

    fn send_live_start(&mut self, provider: Option<&str>, speak: bool) -> Result<(), String> {
        let payload = brain::LiveStart {
            provider: provider.map(str::to_string),
            speak: Some(speak),
            record_replay: None,
        };
        self.send(ev::LIVE_START, &payload)
    }

    /// Restore audio on a draining live turn without resetting its input epoch or target.
    pub fn resume_live(&mut self, provider: Option<&str>, speak: bool) -> Result<(), String> {
        self.send_live_start(provider, speak)
    }

    /// Retire a partial utterance before an automatic idle pause.
    pub fn discard_live_audio(&mut self) -> Result<(), String> {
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
            self.seed_live = false;
            self.hosted_qwen_text = false;
            self.clear_pending_inspect();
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
                    cmd_ids: vec![],
                    released: vec![],
                },
            )
        }
    }

    /// Trigger an immediate user-initiated hard stop (same wire path as Esc twice):
    /// releases held input, flushes downlink audio, clears queued commands, and
    /// sends `computer.input.nack(escape)` + cancelled command results.
    pub fn send_user_stop(&mut self) -> Result<(), String> {
        if self.stopped {
            return Ok(());
        }
        self.stopped = true;
        self.hosted_qwen_text = false;
        self.clear_observations();
        self.pending.clear();
        self.halt(NackScope::Escape)
    }

    /// A deliberate task-only interruption keeps the microphone state intact.
    pub fn stop_live_task(&mut self) -> Result<(), String> {
        if self.stopped() {
            return Ok(());
        }
        self.interrupted = true;
        self.clear_observations();
        self.halt(NackScope::UserInput)
    }

    fn clear_observations(&mut self) {
        self.review = None;
        self.clear_pending_inspect();
        self.frames.clear();
        self.frame_times.clear();
        self.last_open_id = None;
        self.last_capture_plan = None;
        self.last_frame_captured_at = None;
        self.last_action_posted_at = None;
    }

    fn halt(&mut self, scope: NackScope) -> Result<(), String> {
        self.flush_voice();
        let released = self.release_input();
        self.wake = None;
        let cmd_ids: Vec<String> = self.queue.drain(..).map(|c| c.cmd_id).collect();
        self.sync_agent_busy(false);
        let at = self.now();
        let is_physical = matches!(scope, NackScope::UserInput | NackScope::Escape);
        self.final_gate.record_interrupt_with_takeover(at, false, is_physical);
        if let Some(overlay) = self.b.overlay.as_mut() {
            overlay.clear();
        }
        self.finished.extend(cmd_ids.iter().map(|id| CommandResult {
            cmd_id: id.clone(),
            ok: false,
            at,
            error: Some("bad_command: interrupted by the user".into()),
            observed: None,
        }));
        let nack = InputNack {
            scope,
            cmd_ids,
            released,
        };
        self.send(ev::INPUT_NACK, &nack)?;
        if self.seed_live || self.final_gate.has_observed_epoch() {
            self.final_gate.advance_epoch_floor();
        }
        self.send_results()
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

    pub(crate) fn stop_seed_live(&mut self) -> Result<(), String> {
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
        if self.sharing_stopped()? {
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
        if self.sharing_stopped()? {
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
            Ok(frame) => frame,
            Err(err) if err == crate::backend::CAPTURE_FRAME_HELD => {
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
        if self.final_gate.stopped() {
            self.send_user_stop()?;
            return Ok(None);
        }
        let text = match incoming {
            // Only when nothing has arrived: a stop already sent comes first.
            None => return self.run_queue().map(|_| None),
            Some(Incoming::Binary(bytes)) => {
                if let Ok((MediaKind::VoiceOut, ts, seq, payload)) = media::decode(&bytes)
                    && !payload.is_empty()
                    && !self.stopped()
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
        self.handle(&event)?;
        Ok(Some(event))
    }

    fn handle(&mut self, event: &BrainEvent) -> Result<(), String> {
        match event {
            BrainEvent::SessionCreated(c) => self.session = Some(c.session.clone()),
            BrainEvent::Label(l) => {
                if l.label == "Working" && self.review.as_ref().is_some_and(|r| r.shown && !r.approved) {
                    self.review = None;
                }
                if l.label == "Paused" {
                    self.flush_voice();
                }
                if matches!(l.label.as_str(), "Paused" | "Listening") {
                    // The task ended. As on macOS, what is left never runs and
                    // nothing stays held; the brain forgets its holds here too.
                    self.queue.clear();
                    self.wake = None;
                    self.clear_pending_inspect();
                    self.release_input();
                    self.sync_agent_busy(false);
                    if let Some(overlay) = self.b.overlay.as_mut() {
                        overlay.clear();
                    }
                }
                push_bounded(&mut self.labels, l.label.clone());
            }
            BrainEvent::InkDraw(ink) => {
                if self.stopped() {
                    return Ok(());
                }
                if ink.shape == "clear" {
                    if let Some(overlay) = self.b.overlay.as_mut() {
                        overlay.clear();
                    }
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
            BrainEvent::Say(s) => push_bounded(&mut self.said, s.text.clone()),
            BrainEvent::Error(e) => push_bounded(&mut self.log, format!("brain error {}: {}", e.code, e.message)),
            BrainEvent::Commands(c) => {
                if let Some(incoming_epoch) = c.cmds.iter().filter_map(|cmd| cmd.epoch).max() {
                    let prior_epoch = self.final_gate.min_accepted_epoch();
                    self.preempt_stale_queue_for_epoch(incoming_epoch, prior_epoch);
                }
                self.queue.extend(c.cmds.iter().cloned());
                self.sync_agent_busy(false);
                self.run_queue()?;
            }
            BrainEvent::ConfirmRequest(r) => {
                if let Some(local) = &mut self.review {
                    if !local.shown
                        && r.confirm_id == local.id
                        && r.summary == local.summary
                        && r.cmd_id.as_deref() == local.id.strip_prefix("local-")
                    {
                        local.shown = true;
                    } else {
                        self.review = None;
                    }
                }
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
            BrainEvent::AxQuery(_) if self.sharing_stopped()? => return Ok(()),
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
                // ADR 0001: playback-only interruption (interrupted=true, cancel_actions=false)
                // must only clear audio playback without fencing pending desktop actions.
                let cancels_actions = activity.cancel_actions == Some(true)
                    || (activity.interrupted == Some(true) && activity.cancel_actions != Some(false));
                if cancels_actions {
                    let at = self.now();
                    self.final_gate.record_interrupt(at, false);
                    if let Some(ep) = activity.epoch.filter(|&e| e < u64::MAX) {
                        let _ = self.final_gate.check_temporal_and_epoch(None, None, Some(ep), true);
                    }
                    self.queue.clear();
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
                    self.flush_voice();
                }
            }
            BrainEvent::LiveTranscript(_)
            | BrainEvent::TaskUpdated(_)
            | BrainEvent::UiSurface(_)
            | BrainEvent::UiSurfaceClose(_)
            | BrainEvent::Other(_) => {}
        }
        Ok(())
    }

    /// Run queued commands up to a `wait` that is not over, and send their
    /// results. It never sleeps: frames, queries and stop go on meanwhile.
    fn run_queue(&mut self) -> Result<(), String> {
        while let Some(c) = self.queue.front().cloned() {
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
            let result = self.execute(&c);
            if self.final_gate.stopped() {
                return self.send_user_stop();
            }
            if !self.queue.is_empty() {
                self.finished.push(result);
                self.queue.pop_front();
            }
            self.sync_agent_busy(false);
        }
        self.sync_agent_busy(false);
        self.send_results()?;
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
            self.release_input();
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
                    observed: Some(json!({ "via": "none", "posted": "0" })),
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
            if let Some(Value::Object(fields)) = &mut result.observed {
                fields.remove("confirm_token");
            }
            push_bounded(&mut self.results, result);
            self.results_total = self.results_total.saturating_add(1);
        }
        self.send(ev::COMMAND_RESULTS, &CommandResults { results })
    }

    fn execute(&mut self, c: &WireCommand) -> CommandResult {
        #[cfg(windows)]
        let trace = crate::timing::begin(&c.cmd_id);
        self.sync_agent_busy(true);
        let _ = self.b.input.take_posted_at();
        let _ = self.b.ax.take_posted_at();
        let pointer_anim = if c.readonly_mode == Some(true) {
            None
        } else {
            self.begin_pointer_overlay(c)
        };
        let pre_run = Instant::now();
        let pending = self.review.take();
        // Take the challenge before validation, including failed and tokenless retries.
        let outcome = if (c.confirm_token.is_some() || (pending.is_some() && c.line != "release all"))
            && !pending.as_ref().is_some_and(|r| {
                r.approved
                    && Some(&r.token) == c.confirm_token.as_ref()
                    && r.id.strip_prefix("local-") == Some(&c.cmd_id)
                    && c.line == r.line
                    && c.epoch == r.epoch
                    && c.mode == Some(Mode::Drive)
                    && c.confirm_handoff.is_none()
                    && c.after_click.is_none()
                    && c.element.is_none()
                    && c.open_folder.is_none()
            }) {
            Err("stale_target".into())
        } else {
            self.run(c, pending.filter(|_| c.confirm_token.is_some()))
        };
        let post_run = Instant::now();
        self.sync_agent_busy(false);
        if let Some((serial, verb)) = pointer_anim {
            if let Some(overlay) = self.b.overlay.as_mut() {
                overlay.finish_pointer(serial, outcome.is_ok(), verb);
            }
        }
        let input_posted = self.b.input.take_posted_at();
        let ax_posted = self.b.ax.take_posted_at();
        let at = post_run.saturating_duration_since(self.started).as_secs_f64();
        #[cfg(windows)]
        if let Some(start) = trace {
            crate::timing::finish(&c.cmd_id, start, outcome.is_ok());
        }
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
                    observed: Some(observed),
                }
            }
            Err(error) => {
                // Report explicit zero-delivery receipt on pre-dispatch FinalReviewGate vetoes
                // (including Gate 3 `stale_target`) so the brain distinguishes guaranteed
                // non-delivery from unknown outcomes and can replan on a fresh frame.
                let zero_delivery = input_posted.is_none()
                    && ax_posted.is_none()
                    && matches!(
                        error.as_str(),
                        "stale_target"
                            | "readonly_mode"
                            | "stale_context"
                            | "local_ax_guard_confirm"
                            | "local_ax_guard_cancelled"
                            | "local_ax_guard_timeout"
                    );
                CommandResult {
                    cmd_id: c.cmd_id.clone(),
                    ok: false,
                    at,
                    error: Some(error),
                    observed: zero_delivery.then(|| match &self.review {
                        Some(r) => {
                            json!({"via":"none","posted":"0","confirm_token":r.token,"confirm_summary":r.summary})
                        }
                        None => json!({"via":"none","posted":"0"}),
                    }),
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
    ) -> Result<Value, String> {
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

    fn run(&mut self, c: &WireCommand, approved: Option<LocalReview>) -> Result<Value, String> {
        if c.after_click.is_some() || c.open_folder.is_some() {
            return Err("stale_target".into());
        }
        if self.stopped {
            return Err("bad_command: stopped by the user".into());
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
            Err(e) => return self.annotation(c, format!("bad_command: {e}")),
        };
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
        if line.is_element() {
            return Err("no_target_app".into());
        }
        if matches!(&line, Line::Release { key } if key == "all") {
            // The brain's own `release all` ends a drag where the pointer is.
            let released = self.release(false);
            return Ok(json!({ "via": "hid-events", "released": released }));
        }
        if let Line::Open { target } = &line {
            self.last_open_id = None;
            let receipt = self.open(target)?;
            if receipt.get("via").and_then(Value::as_str) == Some("windows-app") {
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
        let seq = c.frame_seq.or(c.seq).ok_or("no_frame_mapping")?;
        let mapping = self
            .frames
            .iter()
            .find(|(s, _)| *s == seq)
            .map(|(_, m)| *m)
            .ok_or("no_frame_mapping")?;
        if self.b.capture.display_bounds(self.cfg.scope.display()) != Some(mapping.region) {
            return Err("stale_target".into());
        }
        let events = plan::plan(&line, &mapping)?;
        if events.iter().any(|ev| match ev {
            plan::PlannedEvent::MouseMove { x, y } => !privacy::point_in_bounds(Point { x: *x, y: *y }, mapping.region),
            _ => false,
        }) {
            return Err("off_target_window".into());
        }
        // Gate 3 (<0.5 ms): 64x64 local ROI mutation check before pointer actions
        // (ADR 0001: check both start and drop target for drags, plus scroll and move).
        let (roi_first, roi_second) = match &line {
            Line::Click { x, y, .. } | Line::Double { x, y } | Line::Scroll { x, y, .. } | Line::Move { x, y } => {
                (Some((*x, *y)), None)
            }
            Line::Drag { x1, y1, x2, y2 } => (Some((*x1, *y1)), Some((*x2, *y2))),
            _ => (None, None),
        };
        for (fx, fy) in [roi_first, roi_second].into_iter().flatten() {
            if self.b.capture.check_roi_mutated(
                seq,
                fx.clamp(i32::MIN as i64, i32::MAX as i64) as i32,
                fy.clamp(i32::MIN as i64, i32::MAX as i64) as i32,
                FinalReviewGate::DEFAULT_ROI_PATCH_RADIUS,
            ) {
                self.final_gate.record_veto(FinalReviewVetoGate::Gate3SurfaceMutation);
                return Err("stale_target".into());
            }
        }
        // Gate 4 (50 ms local single-point UIA/AX high-risk review, strictly aligned
        // with macOS `reviewAct = acting && config.confirmations`).
        let direct_review =
            self.seed_live || c.epoch.is_some() || c.sensitive_intent == Some(true) || c.confirm_handoff == Some(true);
        if self.cfg.confirm_risky && direct_review || approved.is_some() {
            let held = self.b.input.held();
            let chord = match &line {
                Line::Press { keys } => ax_guard::match_risk_key_chord(keys, &held),
                Line::Hold { key } => ax_guard::match_risk_key_chord(std::slice::from_ref(key), &held),
                _ => None,
            };
            let click = matches!(line, Line::Click { .. } | Line::Double { .. });
            let point = events.iter().find_map(|e| match e {
                plan::PlannedEvent::MouseMove { x, y } if click => Some((x.round() as i32, y.round() as i32)),
                _ => None,
            });
            if let Some(r) = approved {
                if point != r.point || mapping != r.mapping || !self.unchanged(&r) {
                    return Err("stale_target".into());
                }
            } else {
                let sensitive = c.sensitive_intent == Some(true);
                let outcome = if let Some((x, y)) = point {
                    Some(self.b.ax.review_point(x as f64, y as f64, None))
                } else if chord.is_none() && ax_guard::needs_focus_review(&line, &held) {
                    Some(self.b.ax.review_focused(None))
                } else {
                    None
                };
                let veto = if chord.is_some() {
                    Some("local_ax_guard_cancelled")
                } else {
                    outcome.and_then(|v| {
                        match ax_guard::evaluate_outcome(&v, click, ax_guard::is_return_submit(&line, &held), sensitive)
                        {
                            LocalRiskDecision::RequireReview { refusal_error, .. } => Some(refusal_error),
                            _ => None,
                        }
                    })
                };
                if let Some(error) = veto {
                    self.final_gate.record_veto(FinalReviewVetoGate::Gate4HighRiskSemantic);
                    if c.confirm_handoff != Some(true) || !self.local_review_enabled() || self.queue.len() > 1 {
                        return Err(error.into());
                    }
                    let last_interrupt = self.final_gate.last_interrupt_ts();
                    let stamp = self
                        .b
                        .capture
                        .review_stamp(self.cfg.scope.display(), point)
                        .ok_or("stale_target")?;
                    let summary = if error == "local_ax_guard_timeout" {
                        "敏感目标核验超时，确认仅执行本次操作？"
                    } else if click {
                        "点击可能触发支付、删除或外发，确认仅点击一次？"
                    } else {
                        "高风险按键可能提交或删除内容，确认仅执行本次操作？"
                    };
                    let now = Instant::now();
                    self.review = Some(LocalReview {
                        id: format!("local-{}", c.cmd_id),
                        token: owner::random_hex()?,
                        line: c.line.clone(),
                        epoch: c.epoch,
                        held,
                        summary,
                        mapping,
                        point,
                        stamp,
                        last_interrupt,
                        deadline: now + Duration::from_secs(30),
                        checked: now,
                        shown: false,
                        approved: false,
                    });
                    return Err("local_ax_guard_confirm".into());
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
        if let Some((x, y)) = events.iter().rev().find_map(|event| match event {
            plan::PlannedEvent::MouseMove { x, y } => Some((*x, *y)),
            _ => None,
        }) {
            self.show_pointer(x, y);
        }
        let outcome = self.b.input.post(&events, self.cfg.mode, None);
        self.finish_post(c, &events, outcome)
            .inspect(|_| self.note_posted_buttons(&events))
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
        self.review = None;
        let released = self.release(true);
        self.sync_agent_busy(false);
        released
    }

    /// Release active OS screen-capture streams (so system indicators like the
    /// Windows WGC yellow border disappear when a run finishes or stops) while
    /// keeping the session connection reusable.
    pub fn stop_capture(&mut self) {
        self.review = None;
        self.last_frame_captured_at = None;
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
        self.check_waiting_review();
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

    fn show_pointer(&self, x: f64, y: f64) {
        if self.cfg.owner_token.is_some() && std::env::var("STARDIVE_SHOW_POINTER").as_deref() == Ok("1") {
            eprintln!("SDPOINT {}", json!({"x": x, "y": y}));
        }
    }

    /// `open "name"`: native app launch in owner-authorized Windows Drive mode.
    fn open(&mut self, name: &str) -> Result<Value, String> {
        if self.cfg.mode == Mode::Drive
            && self.cfg.platform.as_deref() == Some("windows")
            && self.cfg.owner_token.is_some()
            && self.b.input.held().is_empty()
        {
            self.b.input.open_app(name)?;
            return Ok(json!({"via":"windows-app","open":"app","opened_app":name}));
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
            self.review = None;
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
                // capture. Legacy clients may still reference the same frame.
                self.interrupted = true;
                if self.final_gate.run().is_some() {
                    self.clear_observations();
                }
                self.halt(NackScope::UserInput)?;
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
        _frontmost: Option<TargetBinding>,
    ) -> Result<(), String> {
        self.b.capture.refresh();
        let inside = self.b.capture.verify_display().is_ok()
            && self
                .b
                .capture
                .display_bounds(self.cfg.scope.display())
                .is_some_and(|bounds| privacy::point_in_bounds(pointer, bounds));
        let state = ClientState {
            held,
            frontmost_app: None,
            pointer: inside.then_some(pointer),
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
        let res = send_cmd(
            &mut c,
            &mut peer,
            json!([
                {"cmd_id": "stale_ts", "line": "click 10 20", "mode": "drive", "seq": 1, "frame_seq": 1, "frame_ts": (fence_ts - 0.001).max(0.0), "epoch": 4},
                {"cmd_id": "stale_ep", "line": "click 10 20", "mode": "drive", "seq": 1, "frame_seq": 1, "frame_ts": fence_ts + 1.0, "epoch": 3}
            ]),
        );
        assert_eq!(res[0]["ok"], false);
        assert_eq!(res[0]["error"], "stale_context");
        assert_eq!(res[0]["observed"]["posted"], "0");
        assert_eq!(res[1]["ok"], false);
        assert_eq!(res[1]["error"], "stale_context");
        assert_eq!(res[1]["observed"]["posted"], "0");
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
        assert_eq!(h.held.borrow().names(), vec!["ctrl"]);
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
}
