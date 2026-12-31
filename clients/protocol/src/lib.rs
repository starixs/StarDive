//! Client <-> brain wire contract, v1, shared by the Rust clients and the
//! Rust brain. The source of truth is `protocol/freefall-protocol.v1.json`;
//! `clients/core/tests/spec.rs` checks the client side of this file against
//! it and `clients/protocol/tests/spec.rs` the brain side ([`brain`]).
//!
//! The client payload types below are what the Windows and Linux clients
//! send (a subset of each schema). [`brain`] holds what the brain receives:
//! every field of every client-to-brain payload.

pub mod brain;
pub use brain::AxFocus;

use serde::{Deserialize, Serialize};
use serde_json::Value;

pub const SESSION_PATH: &str = "/v1/session";
pub const DEFAULT_BRAIN_URL: &str = "ws://127.0.0.1:8765/v1/session";

pub mod ev {
    // client -> brain
    pub const SESSION_CREATE: &str = "session.create";
    pub const INPUT_TEXT_APPEND: &str = "input.text.append";
    pub const INPUT_AUDIO_END: &str = "input.audio.end";
    pub const COMMAND_RESULTS: &str = "computer.command.results";
    pub const INPUT_NACK: &str = "computer.input.nack";
    pub const TASK_ACTIVATE: &str = "task.activate";
    pub const TASK_DISMISS: &str = "task.dismiss";
    pub const TASK_FINISH: &str = "task.finish";
    pub const TASK_STOP_REQUEST: &str = "task.stop_request";
    pub const CONFIRM_REPLY: &str = "confirm.reply";
    pub const CLIENT_STATE: &str = "client.state";
    pub const FRAME_META: &str = "media.frame.meta";
    pub const LIVE_START: &str = "live.start";
    pub const LIVE_STOP: &str = "live.stop";
    pub const AX_RESULT: &str = "ax.result";
    /// macOS app companion events; this skeleton does not send them yet.
    pub const MEMORY_SET: &str = "memory.set";
    pub const ROUTINES_SET: &str = "routines.set";
    pub const ANSWER_INSERT: &str = "answer.insert";
    /// TODO(draw): drawing feedback (docs/draw.md); sent only by clients with
    /// the `draw` capability, which this client does not have yet.
    pub const DRAW_EVENT: &str = "draw.event";
    /// Structured user interaction emitted from an active micro-surface.
    pub const UI_ACTION: &str = "ui.action";
    // brain -> client
    pub const SESSION_CREATED: &str = "session.created";
    pub const LABEL_UPDATED: &str = "computer.label.updated";
    pub const COMMANDS: &str = "computer.commands";
    pub const SAFETY_STARTED: &str = "computer.safety.started";
    pub const SAFETY_FINISHED: &str = "computer.safety.finished";
    pub const CONFIRM_REQUEST: &str = "confirm.request";
    pub const INK_DRAW: &str = "ink.draw";
    pub const SAY: &str = "say";
    pub const TASK_UPDATED: &str = "task.updated";
    pub const TASK_STOP_TARGET: &str = "task.stop_target";
    pub const CLOCK_REPORT: &str = "clock.report";
    pub const ERROR: &str = "error";
    pub const LIVE_STATE: &str = "live.state";
    pub const LIVE_TRANSCRIPT: &str = "live.transcript";
    pub const LIVE_ACTIVITY: &str = "live.activity";
    pub const AX_QUERY: &str = "ax.query";
    pub const FRAME_REQUEST: &str = "frame.request";
    pub const UI_SURFACE: &str = "ui.surface";
    pub const UI_SURFACE_CLOSE: &str = "ui.surface.close";
}

pub const CLIENT_TO_BRAIN: [&str; 20] = [
    ev::SESSION_CREATE,
    ev::INPUT_TEXT_APPEND,
    ev::INPUT_AUDIO_END,
    ev::COMMAND_RESULTS,
    ev::INPUT_NACK,
    ev::TASK_ACTIVATE,
    ev::TASK_DISMISS,
    ev::TASK_FINISH,
    ev::TASK_STOP_REQUEST,
    ev::CONFIRM_REPLY,
    ev::CLIENT_STATE,
    ev::FRAME_META,
    ev::LIVE_START,
    ev::LIVE_STOP,
    ev::AX_RESULT,
    ev::MEMORY_SET,
    ev::ROUTINES_SET,
    ev::ANSWER_INSERT,
    ev::DRAW_EVENT,
    ev::UI_ACTION,
];
pub const BRAIN_TO_CLIENT: [&str; 19] = [
    ev::SESSION_CREATED,
    ev::LABEL_UPDATED,
    ev::COMMANDS,
    ev::SAFETY_STARTED,
    ev::SAFETY_FINISHED,
    ev::CONFIRM_REQUEST,
    ev::INK_DRAW,
    ev::SAY,
    ev::TASK_UPDATED,
    ev::TASK_STOP_TARGET,
    ev::CLOCK_REPORT,
    ev::ERROR,
    ev::LIVE_STATE,
    ev::LIVE_TRANSCRIPT,
    ev::LIVE_ACTIVITY,
    ev::AX_QUERY,
    ev::FRAME_REQUEST,
    ev::UI_SURFACE,
    ev::UI_SURFACE_CLOSE,
];

/// Capabilities supported by the Rust client core.
pub const CAPABILITIES: [&str; 3] = ["ax.query", "live", "voice.out"];

#[derive(Serialize, Deserialize, Debug, Clone, Copy, PartialEq, Eq, Default)]
#[serde(rename_all = "kebab-case")]
pub enum Mode {
    /// Post real foreground input with physical takeover (default).
    #[default]
    Drive,
    /// Act on the bound target app only, without moving the user's pointer.
    Background,
}

impl Mode {
    pub fn as_str(self) -> &'static str {
        match self {
            Mode::Drive => "drive",
            Mode::Background => "background",
        }
    }
    pub fn parse(s: &str) -> Option<Mode> {
        match s {
            "drive" => Some(Mode::Drive),
            "background" => Some(Mode::Background),
            _ => None,
        }
    }
}

/// `platform` in session.create: which keyboard the planner writes for
/// (ctrl shortcuts on Windows and Linux, cmd on macOS).
pub const PLATFORMS: [&str; 3] = ["macos", "windows", "linux"];

/// The platform a client binary declares, from its name: "stardive-windows/…"
/// is windows, "stardive-linux/…" linux. Other names (tests) declare none and
/// the brain assumes macOS.
pub fn platform_of(client_name: &str) -> Option<&'static str> {
    let base = client_name.split('/').next().unwrap_or_default();
    match base {
        "stardive-windows" | "freefall-windows" => Some("windows"),
        "stardive-linux" | "freefall-linux" => Some("linux"),
        _ => None,
    }
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct Envelope {
    #[serde(rename = "type")]
    pub kind: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub session: Option<String>,
    #[serde(default)]
    pub ts: f64,
    pub data: Value,
}

impl Envelope {
    fn parse(text: &str) -> Result<Self, String> {
        // Serde also accepts structs as positional arrays. The wire schema requires an object.
        if !text.trim_start().starts_with('{') {
            return Err("bad envelope: expected an object".into());
        }
        serde_json::from_str(text).map_err(|e| format!("bad envelope: {e}"))
    }
}

// ------------------------------------------------------------------ client -> brain

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct DisplayInfo {
    pub id: u32,
    pub width_pt: f64,
    pub height_pt: f64,
    pub scale: f64,
    pub origin: [f64; 2],
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct SessionCreate {
    pub client: String,
    pub displays: Vec<DisplayInfo>,
    pub modes: Vec<Mode>,
    pub mode: Mode,
    pub input_backend: String,
    pub capabilities: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub confirmations: Option<bool>,
    /// macos, windows or linux; absent: the brain assumes its own OS.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub platform: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub app_notes: Option<bool>,
    /// The owner proof of a client whose launcher started the brain: a
    /// fresh nonce and HMAC-SHA256(token, "freefall owner app\n" + nonce).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub owner_nonce: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub owner_proof: Option<String>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct FrameMeta {
    pub seq: u32,
    pub width: u32,
    pub height: u32,
    pub display: u32,
    pub scale: f64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub changed_rect: Option<Vec<i64>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub region: Option<[f64; 4]>,
    /// When the pixels were captured (session clock, never after the frame's
    /// ts). The brain counts a frame captured after a command's `at` as
    /// showing it, even when the frame arrives before the acknowledgement.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub captured: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mapping_floor: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tile_grid: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tile_diff_ratio: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tile_rgb_diff_ratio: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub diff_tiles: Option<Vec<[u32; 5]>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub diff_tile_overflow: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub crop_region: Option<[f64; 4]>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub inspect_id: Option<std::num::NonZeroU32>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct CommandResult {
    pub cmd_id: String,
    pub ok: bool,
    pub at: f64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
    pub observed: Value,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct CommandResults {
    pub results: Vec<CommandResult>,
}

#[derive(Serialize, Deserialize, Debug, Clone, Copy, PartialEq, Eq)]
#[serde(rename_all = "kebab-case")]
pub enum NackScope {
    UserInput,
    Escape,
    Permission,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct InputNack {
    pub scope: NackScope,
    pub cmd_ids: Vec<String>,
    pub released: Vec<String>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct ConfirmReply {
    pub confirm_id: String,
    pub approved: bool,
}

#[derive(Serialize, Deserialize, Debug, Clone, Copy, PartialEq)]
pub struct Point {
    pub x: f64,
    pub y: f64,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct ClientState {
    pub held: Vec<String>,
    /// Always null on single-screen Rust clients: never leak off-screen app names.
    pub frontmost_app: Option<String>,
    /// The bundle/executable identifier of `frontmost_app` on the shared display.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub frontmost_bundle: Option<String>,
    /// Pointer in global coordinates while inside the shared display; omitted when off-display.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub pointer: Option<Point>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ax_focus: Option<AxFocus>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub frames_held: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub frames_held_since: Option<f64>,
}

/// The client's identity for a control's nearest enclosing row. Only
/// equality matters. A row outside the frame may have a private ID.
#[derive(Clone, PartialEq, Eq)]
pub struct LocalRowId(std::sync::Arc<str>);

impl From<&str> for LocalRowId {
    fn from(id: &str) -> Self {
        Self(id.into())
    }
}

impl std::fmt::Debug for LocalRowId {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("LocalRowId")
    }
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Default)]
pub struct AxElement {
    /// Local comparison only. Never send this ID or accept one from the wire.
    #[serde(skip)]
    pub local_row: Option<LocalRowId>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub n: Option<u32>,
    pub role: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub title: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub label: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub placeholder: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub value: Option<String>,
    /// `Some(false)` for a disabled element; omitted when enabled.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub enabled: Option<bool>,
    /// False when the client cannot insert text with `type #N`.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub can_type: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub help: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ancestor: Option<String>,
    /// Title and text of the dialog, sheet or alert the element sits in
    /// (`Delete "Report 12"? This cannot be undone.`), for the brain's
    /// safety gate; omitted outside a dialog.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub dialog: Option<String>,
    /// The open menu, popover, sheet or dialog the element sits in ("menu",
    /// "popover", "sheet" or "dialog").
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub layer: Option<String>,
    /// The top-level window the element was read from, when the backend knows
    /// it. For the client's own check before it acts: never on the wire.
    #[serde(skip)]
    pub window: Option<i64>,
    pub x: i64,
    pub y: i64,
    pub w: i64,
    pub h: i64,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct AxResult {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub controls_table: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub directory_options: Option<Vec<String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub directory_status: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub directory_token: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub open_state: Option<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub windows: Vec<[i64; 4]>,
    pub query_id: String,
    pub app: Option<String>,
    pub elements: Vec<AxElement>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub frame: Option<[u32; 2]>,
}

// ------------------------------------------------------------------ brain -> client

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct SessionCreated {
    pub session: String,
    pub brain: String,
    /// Brain accepts `input.audio.end { discard: true }` to drop partial buffered audio on mute.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub discard_audio: Option<bool>,
    /// Echo the push-to-talk end event ID on a speech fallback request.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub speech_fallback_id: Option<bool>,
    /// Brain supports saved routines (`routine_only`).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub routines: Option<bool>,
    #[serde(default)]
    pub provider: Option<String>,
    #[serde(default)]
    pub decider: Option<String>,
    /// The brain's speech-to-text spec. Absent from older brains.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stt: Option<String>,
    /// Speech-to-text runs on this computer. Absent from older brains.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub voice_local: Option<bool>,
    /// The brain's answer to the owner proof: HMAC-SHA256(token,
    /// "freefall owner brain\n" + nonce). Absent when no proof was asked or
    /// the brain holds no token.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub owner_proof: Option<String>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct LabelUpdated {
    pub label: String,
    #[serde(default)]
    pub detail: Option<String>,
    /// Malformed optional acknowledgement must not prevent handling a pause.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub nack_id: Option<Value>,
}

#[derive(Serialize, Deserialize, Debug, Clone, Copy, PartialEq)]
pub struct Target {
    pub x: f64,
    pub y: f64,
    #[serde(default)]
    pub display: Option<u32>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct ElementRef {
    pub table: String,
    pub n: u32,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct WireCommand {
    pub cmd_id: String,
    pub line: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub after_click: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub open_folder: Option<ElementRef>,
    #[serde(default)]
    pub seq: Option<u32>,
    #[serde(default)]
    pub frame_seq: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub frame_ts: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub epoch: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub elapsed_credit_ms: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub readonly_mode: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub sensitive_intent: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub confirm_handoff: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub confirm_token: Option<String>,
    #[serde(default)]
    pub mode: Option<Mode>,
    #[serde(default)]
    pub target: Option<Target>,
    #[serde(default)]
    pub element: Option<ElementRef>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ax_only: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub image: Option<CommandImage>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq)]
pub struct CommandImage {
    pub png: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub width: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub height: Option<u32>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct Commands {
    pub cmds: Vec<WireCommand>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub turn: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub frame_seq: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub frame_ts: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub epoch: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub readonly_mode: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub sensitive_intent: Option<bool>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct ConfirmRequest {
    pub confirm_id: String,
    #[serde(default)]
    pub cmd_id: Option<String>,
    pub summary: String,
    pub countdown_s: f64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub voice: Option<bool>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct Say {
    pub text: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub kind: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub options: Option<Vec<String>>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct ErrorEvent {
    pub code: String,
    pub message: String,
    /// Push to talk only: the brain could not transcribe the recording, so a
    /// client may transcribe its own copy on device (the Mac app does).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub speech_fallback: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub audio_end_id: Option<String>,
    /// True when the error stopped or prevented the task/request and must surface;
    /// false when the task continues/retries so clients keep it silent in UI.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub terminal: Option<bool>,
    /// Optional task identifier (integer or string) matching `task.updated.task_id`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub task_id: Option<brain::TaskId>,
    /// Optional structured category (auth|credits|config|permission|voice|network|safety|task).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub category: Option<String>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct AxQuery {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub controls_frame: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub directory_choice: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub directory_frame: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub directory_names: Option<Vec<String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub directory_side: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub directory_app: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub directory_token: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub directory_gesture: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub open_cmd_id: Option<String>,
    pub query_id: String,
    #[serde(default)]
    pub app: Option<String>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct RoutineStep {
    pub action: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub role: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub label: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub word: Option<i64>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct RoutinePlan {
    pub request: String,
    pub target: String,
    #[serde(default)]
    pub steps: Vec<RoutineStep>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
#[serde(untagged)]
pub enum TaskRoutine {
    Plan(RoutinePlan),
    Name(String),
}

fn deserialize_notes<'de, D: serde::Deserializer<'de>>(d: D) -> Result<Option<Vec<String>>, D::Error> {
    let opt = Option::<Value>::deserialize(d)?;
    Ok(match opt {
        Some(Value::Array(items)) => Some(
            items
                .into_iter()
                .filter_map(|v| v.as_str().map(str::to_string))
                .collect(),
        ),
        Some(Value::String(one)) => Some(vec![one]),
        _ => None,
    })
}

fn deserialize_routine<'de, D: serde::Deserializer<'de>>(d: D) -> Result<Option<TaskRoutine>, D::Error> {
    let opt = Option::<Value>::deserialize(d)?;
    Ok(opt.and_then(|v| serde_json::from_value(v).ok()))
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct TaskUpdated {
    pub task_id: Value,
    pub state: String,
    #[serde(default)]
    pub title: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub origin: Option<String>,
    #[serde(
        default,
        deserialize_with = "deserialize_notes",
        skip_serializing_if = "Option::is_none"
    )]
    pub notes: Option<Vec<String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub needs_input: Option<bool>,
    #[serde(
        default,
        deserialize_with = "deserialize_routine",
        skip_serializing_if = "Option::is_none"
    )]
    pub routine: Option<TaskRoutine>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct InkDraw {
    pub shape: String,
    #[serde(default)]
    pub params: Value,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub frame_seq: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub coord_space: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub frame_ts: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub epoch: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub color: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ttl_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub id: Option<String>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Default)]
pub struct LiveActivity {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub who: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub active: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub interrupted: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub cancel_actions: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub manual_input: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub epoch: Option<u64>,
}

#[derive(Serialize, Deserialize, Debug, Clone, Copy, PartialEq, Eq)]
pub struct FrameRequest {
    pub max_edge: u32,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub region: Option<[u32; 4]>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub inspect_id: Option<std::num::NonZeroU32>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct UiAction {
    pub surface_id: String,
    pub action: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub epoch: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub context: Option<serde_json::Map<String, Value>>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct UiSurface {
    pub surface_id: String,
    pub op: String,
    pub placement: String,
    pub lifecycle: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub epoch: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ttl_ms: Option<u64>,
    pub fallback_text: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub components: Option<Vec<serde_json::Map<String, Value>>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub data: Option<serde_json::Map<String, Value>>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct UiSurfaceClose {
    pub surface_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub include_pinned: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
}

/// Client-side permissive view of `computer.safety.started` / `finished`
/// (ignores unknown telemetry fields from newer brains, matching macOS `Protocol.swift`).
#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct SafetyTarget {
    pub x: f64,
    pub y: f64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub display: Option<u32>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct SafetyEvent {
    pub cmd_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub risk: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub outcome: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub target: Option<SafetyTarget>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub frame_seq: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub withdrawn: Option<bool>,
}

/// Client-side permissive view of `clock.report` (ignores unknown fields).
#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct ClockReport {
    pub cmd_id: String,
    #[serde(default)]
    pub obs: Option<f64>,
    #[serde(default)]
    pub net: Option<f64>,
    #[serde(default)]
    pub inf: Option<f64>,
    #[serde(default)]
    pub line: Option<f64>,
    #[serde(default)]
    pub disp: Option<f64>,
    #[serde(default)]
    pub app: Option<f64>,
    #[serde(default)]
    pub fb: Option<f64>,
}

/// Opaque identity of one activation. Never put its wire value in diagnostics.
#[derive(Serialize, Deserialize, Clone, PartialEq, Eq)]
#[serde(try_from = "String")]
pub struct TaskStopRef(String);

impl TryFrom<String> for TaskStopRef {
    type Error = &'static str;

    fn try_from(value: String) -> Result<Self, Self::Error> {
        if value.len() != 32 || !value.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)) {
            return Err("invalid typed stop reference");
        }
        Ok(Self(value))
    }
}

impl std::fmt::Debug for TaskStopRef {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("TaskStopRef(..)")
    }
}

fn stop_task_id<'de, D: serde::Deserializer<'de>>(d: D) -> Result<Option<u64>, D::Error> {
    let id = i64::deserialize(d)?;
    if id <= 0 {
        return Err(serde::de::Error::custom("expected a positive task id"));
    }
    Ok(Some(id as u64))
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct TaskStopTarget {
    pub stop_ref: TaskStopRef,
    #[serde(default, deserialize_with = "stop_task_id", skip_serializing_if = "Option::is_none")]
    pub task_id: Option<u64>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct TaskStopRequest {
    pub stop_ref: TaskStopRef,
}

/// A decoded brain event. Events this skeleton does not act on stay `Other`.
#[derive(Debug, Clone, PartialEq)]
pub enum BrainEvent {
    SessionCreated(SessionCreated),
    Label(LabelUpdated),
    Commands(Commands),
    SafetyStarted(SafetyEvent),
    SafetyFinished(SafetyEvent),
    ConfirmRequest(ConfirmRequest),
    InkDraw(InkDraw),
    Say(Say),
    Error(ErrorEvent),
    AxQuery(AxQuery),
    FrameRequest(FrameRequest),
    TaskUpdated(TaskUpdated),
    TaskStopTarget(TaskStopTarget),
    ClockReport(ClockReport),
    LiveState(brain::LiveState),
    LiveTranscript(brain::LiveTranscript),
    LiveActivity(LiveActivity),
    UiSurface(UiSurface),
    UiSurfaceClose(UiSurfaceClose),
    Other(String),
}

impl BrainEvent {
    pub fn parse(text: &str) -> Result<BrainEvent, String> {
        let env = Envelope::parse(text)?;
        // Known events include Other. Leave unknown event names to the match below.
        if !env.data.is_object() && BRAIN_TO_CLIENT.contains(&env.kind.as_str()) {
            return Err(format!("bad {} data: expected an object", env.kind));
        }
        fn data<T: serde::de::DeserializeOwned>(env: &Envelope) -> Result<T, String> {
            serde_json::from_value(env.data.clone()).map_err(|e| format!("bad {} data: {e}", env.kind))
        }
        Ok(match env.kind.as_str() {
            ev::SESSION_CREATED => BrainEvent::SessionCreated(data(&env)?),
            ev::LABEL_UPDATED => BrainEvent::Label(data(&env)?),
            ev::COMMANDS => {
                let mut batch: Commands = data(&env)?;
                for (i, cmd) in batch.cmds.iter_mut().enumerate() {
                    let raw = env.data["cmds"][i].as_object();
                    if cmd.after_click.is_some() || raw.is_some_and(|m| m.contains_key("after_click")) {
                        const FIELDS: [&str; 6] = ["cmd_id", "line", "mode", "seq", "frame_seq", "after_click"];
                        if !raw.is_some_and(|m| {
                            m.len() == FIELDS.len()
                                && FIELDS.iter().all(|field| m.contains_key(*field))
                                && m["after_click"].as_str().is_some_and(|s| !s.is_empty())
                                && m["mode"].as_str() == Some("background")
                                && m["seq"].is_u64()
                                && m["frame_seq"].is_u64()
                        }) {
                            // Keep after_click present so explicit null or extra keys are refused.
                            cmd.after_click = Some(String::new());
                        }
                    } else {
                        if let Some(seq) = batch.frame_seq {
                            cmd.frame_seq.get_or_insert(seq);
                        }
                        if let Some(ts) = batch.frame_ts {
                            cmd.frame_ts.get_or_insert(ts);
                        }
                        if let Some(epoch) = batch.epoch {
                            cmd.epoch.get_or_insert(epoch);
                        }
                        if let Some(ro) = batch.readonly_mode {
                            cmd.readonly_mode.get_or_insert(ro);
                        }
                        if let Some(si) = batch.sensitive_intent {
                            cmd.sensitive_intent.get_or_insert(si);
                        }
                    }
                    // Batch-level safety locks are strictly monotonic (ADR 0001): once set to
                    // true on the batch, they apply to every command (including guarded
                    // after_click commands) and cannot be relaxed by a per-command `false`.
                    if batch.readonly_mode == Some(true) {
                        cmd.readonly_mode = Some(true);
                    }
                    if batch.sensitive_intent == Some(true) {
                        cmd.sensitive_intent = Some(true);
                    }
                }
                BrainEvent::Commands(batch)
            }
            ev::SAFETY_STARTED => BrainEvent::SafetyStarted(data(&env)?),
            ev::SAFETY_FINISHED => BrainEvent::SafetyFinished(data(&env)?),
            ev::CONFIRM_REQUEST => BrainEvent::ConfirmRequest(data(&env)?),
            ev::INK_DRAW => BrainEvent::InkDraw(data(&env)?),
            ev::SAY => BrainEvent::Say(data(&env)?),
            ev::ERROR => BrainEvent::Error(data(&env)?),
            ev::AX_QUERY => BrainEvent::AxQuery(data(&env)?),
            ev::FRAME_REQUEST => {
                let request: FrameRequest = data(&env)?;
                if env.data.get("inspect_id").is_some() && (request.inspect_id.is_none() || request.region.is_none()) {
                    return Err("frame.request: inspect_id requires region".into());
                }
                BrainEvent::FrameRequest(request)
            }
            ev::TASK_UPDATED => BrainEvent::TaskUpdated(data(&env)?),
            ev::TASK_STOP_TARGET => {
                BrainEvent::TaskStopTarget(data(&env).map_err(|_| "invalid task.stop_target payload")?)
            }
            ev::CLOCK_REPORT => BrainEvent::ClockReport(data(&env)?),
            ev::LIVE_STATE => BrainEvent::LiveState(data(&env)?),
            ev::LIVE_TRANSCRIPT => BrainEvent::LiveTranscript(data(&env)?),
            ev::LIVE_ACTIVITY => BrainEvent::LiveActivity(data(&env)?),
            ev::UI_SURFACE => BrainEvent::UiSurface(data(&env)?),
            ev::UI_SURFACE_CLOSE => BrainEvent::UiSurfaceClose(data(&env)?),
            other if BRAIN_TO_CLIENT.contains(&other) => BrainEvent::Other(other.to_string()),
            other => return Err(format!("unknown event {other}")),
        })
    }
}

/// One client envelope as JSON text.
pub fn encode(kind: &str, session: Option<&str>, ts: f64, id: u64, data: &impl Serialize) -> String {
    let env = Envelope {
        kind: kind.to_string(),
        id: Some(format!("evt_{id:016x}")),
        session: session.map(str::to_string),
        ts,
        data: serde_json::to_value(data).expect("payload serializes"),
    };
    serde_json::to_string(&env).expect("envelope serializes")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn modes_use_wire_names() {
        assert_eq!(serde_json::to_string(&Mode::Drive).unwrap(), "\"drive\"");
        assert_eq!(serde_json::to_string(&Mode::Background).unwrap(), "\"background\"");
        assert_eq!(Mode::parse("drive"), Some(Mode::Drive));
        assert_eq!(Mode::parse("background"), Some(Mode::Background));
        assert_eq!(Mode::parse("dry-run"), None);
        assert_eq!(Mode::parse("guide"), None);
        assert_eq!(Mode::default(), Mode::Drive);
    }

    #[test]
    fn platform_comes_from_the_client_binary() {
        assert_eq!(platform_of("freefall-windows/0.1"), Some("windows"));
        assert_eq!(platform_of("freefall-linux/0.1"), Some("linux"));
        assert_eq!(platform_of("stardive-windows/0.1"), Some("windows"));
        assert_eq!(platform_of("stardive-linux/0.1"), Some("linux"));
        assert_eq!(platform_of("freefall-test/0.1"), None);
        assert_eq!(platform_of("stardive-windows-evil/0.1"), None);
        assert!(PLATFORMS.contains(&"windows"));
    }

    #[test]
    fn after_click_needs_its_six_fields_and_rejects_explicit_null() {
        use serde_json::json;
        let typed = json!({"cmd_id":"t", "line":"type \"hi\"", "mode":"background",
            "seq":3, "frame_seq":3, "after_click":"c1"});
        let parse_one = |cmd: Value| {
            let packet = json!({"type":"computer.commands", "id":"e", "session":"s", "ts":1,
                "data":{"frame_seq":3, "cmds":[cmd, {"cmd_id":"w","line":"wait 1"}]}});
            let BrainEvent::Commands(mut commands) = BrainEvent::parse(&packet.to_string()).unwrap() else {
                panic!("expected commands")
            };
            assert_eq!(commands.cmds[1].frame_seq, Some(3));
            commands.cmds.remove(0)
        };
        assert_eq!(parse_one(typed.clone()).after_click.as_deref(), Some("c1"));
        let mut missing = typed.clone();
        missing.as_object_mut().unwrap().remove("frame_seq");
        let parsed = parse_one(missing);
        assert_eq!((parsed.after_click.as_deref(), parsed.frame_seq), (Some(""), None));
        for (key, value) in [
            ("after_click", Value::Null),
            ("after_click", json!("")),
            ("mode", json!("drive")),
            ("seq", Value::Null),
            ("ax_only", json!(true)),
            ("image", json!({"png":""})),
            ("target", Value::Null),
        ] {
            let mut mixed = typed.clone();
            mixed[key] = value;
            assert_eq!(parse_one(mixed).after_click.as_deref(), Some(""), "{key}");
        }
    }

    #[test]
    fn parses_commands_and_rejects_unknown_events() {
        let text = r#"{"type":"computer.commands","id":"e","session":"s","ts":1,
            "data":{"cmds":[{"cmd_id":"c1","line":"click 10 20","seq":3,"frame_seq":3,"mode":"drive",
            "target":{"x":10,"y":20,"display":1}}]}}"#;
        match BrainEvent::parse(text).unwrap() {
            BrainEvent::Commands(c) => {
                assert_eq!(c.cmds[0].mode, Some(Mode::Drive));
                assert_eq!(c.cmds[0].target.unwrap().display, Some(1));
            }
            other => panic!("{other:?}"),
        }
        assert!(BrainEvent::parse(r#"{"type":"nope","data":{}}"#).is_err());
        assert!(matches!(
            BrainEvent::parse(r#"{"type":"clock.report","data":{"cmd_id":"c"}}"#).unwrap(),
            BrainEvent::ClockReport(r) if r.cmd_id == "c"
        ));
    }

    #[test]
    fn batch_readonly_and_sensitive_tighten_monotonically_across_all_command_kinds() {
        use serde_json::json;
        let packet = json!({
            "type": "computer.commands",
            "id": "e",
            "session": "s",
            "ts": 1.0,
            "data": {
                "frame_seq": 4,
                "readonly_mode": true,
                "sensitive_intent": true,
                "cmds": [
                    {"cmd_id": "reg", "line": "click 10 20", "readonly_mode": false, "sensitive_intent": false},
                    {"cmd_id": "ac", "line": "type \"hi\"", "mode": "background", "seq": 4, "frame_seq": 4, "after_click": "c1"}
                ]
            }
        });
        let BrainEvent::Commands(batch) = BrainEvent::parse(&packet.to_string()).unwrap() else {
            panic!("expected commands")
        };
        for cmd in &batch.cmds {
            assert_eq!(cmd.readonly_mode, Some(true), "cmd {}", cmd.cmd_id);
            assert_eq!(cmd.sensitive_intent, Some(true), "cmd {}", cmd.cmd_id);
        }
        // Strict raw-JSON whitelist for guarded after_click commands remains intact.
        assert_eq!(batch.cmds[1].after_click.as_deref(), Some("c1"));

        // Batch false never relaxes per-command true.
        let relaxed = json!({
            "type": "computer.commands",
            "id": "e2",
            "session": "s",
            "ts": 1.0,
            "data": {
                "readonly_mode": false,
                "sensitive_intent": false,
                "cmds": [
                    {"cmd_id": "keep", "line": "click 10 20", "readonly_mode": true, "sensitive_intent": true}
                ]
            }
        });
        let BrainEvent::Commands(kept) = BrainEvent::parse(&relaxed.to_string()).unwrap() else {
            panic!("expected commands")
        };
        assert_eq!(kept.cmds[0].readonly_mode, Some(true));
        assert_eq!(kept.cmds[0].sensitive_intent, Some(true));
    }

    #[test]
    fn live_activity_decodes_full_and_partial_payloads() {
        let full = r#"{"type":"live.activity","id":"e1","session":"s","ts":1.0,"data":{"who":"agent","active":false,"interrupted":true,"cancel_actions":true,"epoch":7}}"#;
        match BrainEvent::parse(full).unwrap() {
            BrainEvent::LiveActivity(a) => {
                assert_eq!(a.who.as_deref(), Some("agent"));
                assert_eq!(a.active, Some(false));
                assert_eq!(a.interrupted, Some(true));
                assert_eq!(a.cancel_actions, Some(true));
                assert_eq!(a.epoch, Some(7));
            }
            other => panic!("unexpected {other:?}"),
        }
        let minimal = r#"{"type":"live.activity","data":{"interrupted":true}}"#;
        match BrainEvent::parse(minimal).unwrap() {
            BrainEvent::LiveActivity(a) => {
                assert_eq!(a.who, None);
                assert_eq!(a.active, None);
                assert_eq!(a.interrupted, Some(true));
                assert_eq!(a.cancel_actions, None);
                assert_eq!(a.epoch, None);
            }
            other => panic!("unexpected {other:?}"),
        }
    }

    #[test]
    fn safety_and_clock_events_ignore_unknown_forward_fields() {
        let safety = r#"{"type":"computer.safety.finished","data":{"cmd_id":"c1","outcome":"future_verdict","extra_metric":42}}"#;
        match BrainEvent::parse(safety).unwrap() {
            BrainEvent::SafetyFinished(ev) => {
                assert_eq!(ev.cmd_id, "c1");
                assert_eq!(ev.outcome.as_deref(), Some("future_verdict"));
            }
            other => panic!("unexpected {other:?}"),
        }
        let clock = r#"{"type":"clock.report","data":{"cmd_id":"c2","obs":12.5,"future_stage":9.0}}"#;
        match BrainEvent::parse(clock).unwrap() {
            BrainEvent::ClockReport(r) => {
                assert_eq!(r.cmd_id, "c2");
                assert_eq!(r.obs, Some(12.5));
            }
            other => panic!("unexpected {other:?}"),
        }
    }
}
