"""Cross-platform Brain<->Client contract fixture, static guard & parity tests.

Validates:
- JSON structure & schemas of all `protocol/client-contract/*.json` files;
- bidirectional macOS <-> Windows `parity_matrix.json` integrity and disk path checks;
- AI discoverability entrypoints (`AGENTS.md`, `CLAUDE.md`, PR template, READMEs)
  and `@contract:` header anchors across core boundary source files;
- 100% live-constant assertions against `platform_params.json` and `budget_params.json`
  across Python, Swift, and Rust sources;
- strict wire schema parity (`x-observed-via == seed_trace.CHANNELS`, complete
  `x-client-errors`, `LiveActivity` cross-language field parity) plus static Swift/Rust
  wire error-code scanning and `WireSink` zero-delivery receipt classification;
- `platform_forks_allowlist.json` ceiling preventing new platform policy forks in
  `src/freefall/{server,live,safety,brain}/`;
- `freefall.act.keys`, `freefall.commands.parse_line`, `freefall.act.events.plan_events`,
  real-wire `client_state_cases.json` (`WireGate._in_terminal_context`), and README
  naming/default-mode guards via bidirectional `PendingTracker`;
- referential integrity and path/hygiene checks across all contract docs & pending files.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator

from freefall.act import keys as act_keys
from freefall.act.events import SCROLL_PX_PER_LINE, TYPE_CHUNK, HeldState, Mapping, plan_events
from freefall.commands import (
    MAX_STROKE_POINTS,
    MAX_TYPE_CHARS,
    MAX_WAIT_MS,
    TIMED_KEYS_MAX_CONCURRENT,
    TIMED_KEYS_MAX_KEY_MS,
    TIMED_KEYS_MAX_SEGMENTS,
    TIMED_KEYS_MAX_TOTAL_MS,
    TIMED_KEYS_MIN_MS,
    TIMED_KEYS_WHITELIST,
    Command,
    parse_line,
)
from freefall.stardive.dsl import COMBO_MAX_ACTIONS, COMBO_MAX_CLICKS, COMBO_MAX_WAIT_MS
from freefall.config import (
    CWD_CONFIG_UNTRUSTED,
    LIVE_DEFAULT_CHECKPOINT_SECONDS,
    LIVE_DEFAULT_CHECKPOINT_TOKENS,
    LIVE_DEFAULT_MAX_SECONDS,
    LIVE_DEFAULT_MAX_STEPS,
    LIVE_DEFAULT_MAX_TOKENS,
    Config,
)
from freefall.live import seed_trace
from freefall.server.dispatch import FOCUS_REPORT_LAG_S, WINDOWS_DRIVE_TYPE_CHARS, LiveStep, WireGate, WireSink
from freefall.stardive.action_barrier import command_ack_timeout_s
from freefall.types import DisplayGeometry, Frame

CONTRACT_REL = Path("protocol/client-contract")
SPEC_REL = Path("protocol/freefall-protocol.v1.json")
DOC_REL = Path("docs/design/client-contract.md")
SNAKE_CASE_RE = re.compile(r"^[a-z][a-z0-9_]*$")
WIN_USER_PATH_RE = re.compile(r"[A-Za-z]:\\Users\\", re.IGNORECASE)
DECISIONS_JSON_RE = re.compile(r"decisions/[^\s)`\"']*\.json", re.IGNORECASE)
MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
BANNED_LEGACY_NAME = "sky" + "dive"
SWIFT_WIRE_ERR_RE = re.compile(r'(?:\b(?:fail|refuse)\(\s*|error:\s*)"([a-z][a-z0-9_]*)(?::|"|\s[^"]*")')
RUST_WIRE_ERR_RE = re.compile(
    r'(?:error:\s*Some\(\s*|Err\(\s*(?:format!\(\s*)?|\.ok_or(?:_else)?\(\s*(?:\|\|\s*)?|refusal_error:\s*|target_refusal_error:\s*|uia_act_err\(\s*|\.map_err\(\s*\|[^|]*\|\s*(?:format!\(\s*)?)"([a-z][a-z0-9_]*)(?::|")'
    r'|(?:error:\s*Some\(\s*|Err\(\s*(?:format!\(\s*)?|\.ok_or(?:_else)?\(\s*(?:\|\|\s*)?|refusal_error:\s*|target_refusal_error:\s*)"([a-z][a-z0-9_]*_[a-z0-9_]+)\s'
    r'|move\s*\|[^|]+\|\s*format!\(\s*"([a-z][a-z0-9_]*):',
    re.S,
)
RUST_WIRE_ERR_FILES = (
    "clients/core/src/session.rs",
    "clients/core/src/session/annotations.rs",
    "clients/core/src/backend.rs",
    "clients/core/src/safety.rs",
    "clients/core/src/ax_guard.rs",
    "clients/core/src/final_gate.rs",
    "clients/core/src/plan.rs",
    "clients/windows/src/win/input.rs",
    "clients/windows/src/win/ax.rs",
    "clients/windows/src/win/ax_guard.rs",
    "clients/windows/src/win/clipboard.rs",
    "clients/windows/src/win/launch.rs",
    "clients/windows/src/win/overlay.rs",
    "clients/windows/src/win/review.rs",
    "clients/windows/src/background.rs",
    "clients/windows/src/uia.rs",
    "clients/windows/src/keys.rs",
)

CORE_CONTRACT_ANCHOR_FILES = (
    "src/freefall/commands.py",
    "src/freefall/act/events.py",
    "src/freefall/config.py",
    "src/freefall/safety/gate.py",
    "src/freefall/server/dispatch.py",
    "src/freefall/live/qwen_direct.py",
    "app/Sources/FreefallCore/Commands.swift",
    "app/Sources/FreefallCore/EventPlan.swift",
    "app/Sources/FreefallClient/ClientSession.swift",
    "app/Sources/FreefallClient/LocalAXGuard.swift",
    "app/Sources/FreefallClient/SecureFieldMask.swift",
    "clients/core/src/lines.rs",
    "clients/core/src/plan.rs",
    "clients/core/src/session.rs",
    "clients/core/src/ax_guard.rs",
    "clients/core/src/final_gate.rs",
    "clients/windows/src/win/review.rs",
    "clients/windows/src/win/ax_guard.rs",
    "clients/windows/src/win/input.rs",
    "clients/windows-app/src-tauri/src/session_host.rs",
)

AI_DISCOVERABILITY_DOCS = (
    "AGENTS.md",
    "CLAUDE.md",
    "CONTRIBUTING.md",
    ".github/pull_request_template.md",
    "protocol/README.md",
    "docs/design/README.md",
    "clients/MONOREPO.md",
    "clients/README.md",
)


def _repo_root() -> Path:
    for p in Path(__file__).resolve().parents:
        if (p / SPEC_REL).is_file():
            return p
    raise AssertionError(f"{SPEC_REL} not found above {__file__}")


ROOT = _repo_root()
CONTRACT_DIR = ROOT / CONTRACT_REL
SPEC = json.loads((ROOT / SPEC_REL).read_text(encoding="utf-8"))
WIRE_CMD_VALIDATOR = Draft202012Validator({"$defs": SPEC["$defs"], "$ref": "#/$defs/WireCommand"})
CLIENT_STATE_VALIDATOR = Draft202012Validator({"$defs": SPEC["$defs"], "$ref": "#/$defs/ClientState"})


def _load_json(name: str) -> dict:
    path = CONTRACT_DIR / name
    assert path.is_file(), f"missing contract fixture {path}"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{name} root must be a JSON object"
    assert data.get("schema") == 1, f"{name} must declare schema=1"
    return data


_UNEXPECTED_EXCEPTION_RE = re.compile(
    r"(?:^|\b)(?:KeyError|TypeError|AttributeError|NameError|ValueError|RuntimeError|SyntaxError|IndexError|ZeroDivisionError|Traceback)\b"
)


class PendingTracker:
    """Bidirectional pending-divergence tracker mirroring Swift and Rust runners.

    Binds each pending entry to a non-empty structured divergence diagnostic and
    rejects blank diagnostics, unrelated Python runtime exceptions, or drift from
    optional `expected_error` / `expected_actual` fields on pending entries.
    """

    def __init__(self, pending_doc: dict, allowed_suites: set[str], source_name: str = "pending_python.json") -> None:
        assert pending_doc.get("schema") == 1
        assert isinstance(pending_doc.get("about"), list) and pending_doc["about"]
        self._source_name = source_name
        self._entries: dict[tuple[str, str], dict] = {}
        self._seen: set[tuple[str, str]] = set()
        self.unlisted_divergences: list[str] = []
        self.stale_pending: list[str] = []
        self.mismatched_pending: list[str] = []
        self.recorded_divergences: dict[tuple[str, str], str] = {}
        for entry in pending_doc["cases"]:
            suite, cid = entry["suite"], entry["id"]
            if suite not in allowed_suites:
                continue
            assert entry.get("rule") and entry.get("reason")
            key = (suite, cid)
            assert key not in self._entries, f"{source_name}: duplicate entry {key}"
            self._entries[key] = entry

    def record(self, suite: str, cid: str, mismatch: str | None) -> None:
        key = (suite, cid)
        self._seen.add(key)
        if key in self._entries:
            entry = self._entries[key]
            if mismatch is None:
                self.stale_pending.append(f"{suite}::{cid} now matches contract; remove it from {self._source_name}")
                return
            if not isinstance(mismatch, str) or not mismatch.strip():
                self.mismatched_pending.append(
                    f"{suite}::{cid}: pending divergence must include a non-empty diagnostic string"
                )
                return
            self.recorded_divergences[key] = mismatch
            expected_error = entry.get("expected_error")
            expected_actual = entry.get("expected_actual")
            if expected_error is not None and expected_error not in mismatch:
                self.mismatched_pending.append(
                    f"{suite}::{cid}: divergence drifted from expected_error={expected_error!r} (got {mismatch!r})"
                )
            if expected_actual is not None and str(expected_actual) not in mismatch:
                self.mismatched_pending.append(
                    f"{suite}::{cid}: divergence drifted from expected_actual={expected_actual!r} (got {mismatch!r})"
                )
            allows_exception = expected_error is not None and bool(_UNEXPECTED_EXCEPTION_RE.search(expected_error))
            if not allows_exception and _UNEXPECTED_EXCEPTION_RE.search(mismatch):
                self.mismatched_pending.append(
                    f"{suite}::{cid}: unexpected runtime exception must not be masked by {self._source_name}: {mismatch!r}"
                )
        elif mismatch is not None:
            self.unlisted_divergences.append(f"{suite}::{cid}: {mismatch}")

    def unknown_keys(self) -> list[tuple[str, str]]:
        return sorted(k for k in self._entries if k not in self._seen)

    def assert_clean(self) -> None:
        unknown = self.unknown_keys()
        assert not unknown, f"{self._source_name} references unknown fixture cases: {unknown}"
        assert not self.stale_pending, f"stale {self._source_name} entries:\n" + "\n".join(self.stale_pending)
        assert not self.mismatched_pending, f"pending divergence mismatch in {self._source_name}:\n" + "\n".join(
            self.mismatched_pending
        )
        assert not self.unlisted_divergences, "unlisted contract divergences:\n" + "\n".join(self.unlisted_divergences)


class _FakeClock:
    def __init__(self, now: float) -> None:
        self._now = now

    def now(self) -> float:
        return self._now


class _FakeRing:
    def __init__(self, frame: Frame) -> None:
        self._frame = frame
        self.seq = frame.seq

    def newest(self) -> Frame:
        return self._frame


class _FakeSession:
    def __init__(self, frame: Frame, now: float, reply: dict) -> None:
        self.local = False
        self.owner = False
        self.stopping = False
        self.job = None
        self.capabilities = ()
        self.mode = "drive"
        self.platform = "windows"
        self.direct_live_client = False
        self.clock = _FakeClock(now)
        self.ring = _FakeRing(frame)
        self.desktop = None
        self.elements = SimpleNamespace(for_frame=lambda *a, **kw: None)
        self.serial = 0
        self.cmd_id = ""
        self.sent_cmd_id = ""
        self.live = None
        self.cfg = SimpleNamespace(frames_per_turn=1)
        self._reply = reply

    def validate_mode(self, mode: str) -> None:
        assert mode in ("drive", "background")

    def frame_hold(self, _frame: Frame):
        return None

    async def label(self, _text: str) -> None:
        return None

    async def request(self, _cmd_id: str, _ev: str, _timeout: float, *, cmds: list[dict]):
        assert cmds
        return self._reply


def test_all_contract_json_files_parse_and_have_valid_schemas():
    expected_files = {
        "error_codes.json",
        "error_feedback_cases.json",
        "file_fallback_cases.json",
        "gate1_cases.json",
        "arbiter_cases.json",
        "keys_cases.json",
        "platform_params.json",
        "budget_params.json",
        "realtime_connection_cases.json",
        "parity_matrix.json",
        "open_resolution.json",
        "plan_cases.json",
        "timed_input_cases.json",
        "ax_guard_cases.json",
        "client_state_cases.json",
        "platform_forks_allowlist.json",
        "pending_python.json",
        "pending_swift.json",
        "pending_rust.json",
    }
    present_files = {p.name for p in CONTRACT_DIR.glob("*.json")}
    assert expected_files <= present_files, f"missing JSON files: {expected_files - present_files}"

    for path in sorted(CONTRACT_DIR.rglob("*")):
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            assert BANNED_LEGACY_NAME not in text.lower(), f"legacy identifier found in {path}"
            if path.suffix == ".json":
                obj = json.loads(text)
                assert obj.get("schema") == 1, f"{path.name} missing schema=1"

    doc_path = ROOT / DOC_REL
    assert doc_path.is_file(), "docs/design/client-contract.md must exist"
    assert BANNED_LEGACY_NAME not in doc_path.read_text(encoding="utf-8").lower()

    gate1 = _load_json("gate1_cases.json")
    assert len(gate1["cases"]) >= 12
    gate1_ids = set()
    valid_ops = {
        "action",
        "annotation",
        "check_gate1",
        "interrupt",
        "physical_activity",
        "advance_epoch_floor",
        "reset_live",
        "set_cooldown",
    }
    for case in gate1["cases"]:
        cid = case["id"]
        assert cid not in gate1_ids, f"duplicate gate1 case id {cid}"
        gate1_ids.add(cid)
        assert isinstance(case["rule"], str) and case["rule"]
        assert isinstance(case["cooldown_s"], (int, float))
        assert case["steps"], f"{cid} has no steps"
        for step in case["steps"]:
            assert step["op"] in valid_ops, f"{cid}: invalid op {step['op']}"
            if "expect" in step:
                assert step["expect"]["verdict"] in ("allow", "veto")
        assert set(case["expect_stats"]) == {
            "total_actions_evaluated",
            "actions_allowed",
            "vetoed_gate1_temporal_epoch",
            "vetoed_gate2_readonly_or_target",
            "vetoed_gate3_surface_mutation",
            "vetoed_gate4_high_risk",
            "annotations_evaluated",
            "annotations_vetoed",
            "wait_credits_applied",
            "interrupts_recorded",
        }

    arbiter = _load_json("arbiter_cases.json")
    assert len(arbiter["cases"]) >= 10
    arbiter_ids = set()
    valid_tolerances = {"sensitive", "standard", "assistive"}
    valid_events = {"escape", "key_down", "key_up", "mouse_down", "mouse_up", "scroll", "mouse_move"}
    valid_decisions = {"ignore", "interrupt", "kill_all"}
    for case in arbiter["cases"]:
        cid = case["id"]
        assert cid not in arbiter_ids, f"duplicate arbiter case id {cid}"
        arbiter_ids.add(cid)
        assert case["tolerance"] in valid_tolerances
        assert len(case["events"]) == len(case["expect_decisions"]) > 0
        assert isinstance(case["expect_stopped"], bool)
        for ev, dec in zip(case["events"], case["expect_decisions"], strict=True):
            assert ev["kind"] in valid_events
            assert isinstance(ev["t"], (int, float))
            assert isinstance(ev["busy"], bool) and isinstance(ev["ours"], bool)
            assert dec in valid_decisions

    ax_cases = _load_json("ax_guard_cases.json")
    assert len(ax_cases["cases"]) >= 10
    ax_ids = set()
    for case in ax_cases["cases"]:
        cid = case["id"]
        assert cid not in ax_ids, f"duplicate ax_guard_cases id {cid}"
        ax_ids.add(cid)
        kind = case["kind"]
        assert kind in ("target", "chord", "send_chord", "outcome")
        if kind == "target":
            assert isinstance(case.get("snapshot"), dict), f"{cid}: target case missing snapshot dict"
            assert isinstance(case.get("expect_risk"), bool), f"{cid}: target case missing bool expect_risk"
        elif kind == "chord":
            assert isinstance(case.get("keys"), list) and case["keys"], f"{cid}: chord case missing keys list"
            assert isinstance(case.get("expect_risk"), bool), f"{cid}: chord case missing bool expect_risk"
        elif kind == "send_chord":
            assert isinstance(case.get("keys"), list) and case["keys"], f"{cid}: send_chord case missing keys list"
            assert isinstance(case.get("expect_send_chord"), bool), (
                f"{cid}: send_chord case missing bool expect_send_chord"
            )
        elif kind == "outcome":
            assert case.get("outcome") in ("timed_out", "unavailable"), f"{cid}: outcome case invalid outcome"
            assert isinstance(case.get("expect_review"), bool), f"{cid}: outcome case missing bool expect_review"


class _TrackedParams:
    """Lightweight dict wrapper that records every accessed dot-separated leaf path."""

    def __init__(self, data: dict, accessed: set[str], prefix: str = "") -> None:
        self._data = data
        self._accessed = accessed
        self._prefix = prefix

    def __getitem__(self, key: str):
        val = self._data[key]
        path = f"{self._prefix}.{key}" if self._prefix else key
        if isinstance(val, dict):
            return _TrackedParams(val, self._accessed, path)
        self._accessed.add(path)
        return val


def _collect_leaf_paths(obj: dict, prefix: str = "", *, skip_top_keys: frozenset[str] = frozenset()) -> set[str]:
    leaves: set[str] = set()
    for k, v in obj.items():
        if not prefix and k in skip_top_keys:
            continue
        path = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            leaves.update(_collect_leaf_paths(v, path))
        else:
            leaves.add(path)
    return leaves


def _mutate_leaf_path(params: dict, dot_path: str) -> dict:
    clone = json.loads(json.dumps(params))
    parts = dot_path.split(".")
    node = clone
    for part in parts[:-1]:
        node = node[part]
    leaf_key = parts[-1]
    val = node[leaf_key]
    if isinstance(val, bool):
        node[leaf_key] = not val
    elif isinstance(val, int):
        node[leaf_key] = val + 1
    elif isinstance(val, float):
        node[leaf_key] = val + 1.5
    elif isinstance(val, str):
        node[leaf_key] = f"{val}_mutated"
    elif isinstance(val, list):
        node[leaf_key] = list(val) + ["__mutated__"]
    else:
        raise AssertionError(f"unsupported platform_params leaf type at {dot_path}: {type(val)}")
    return clone


def _load_platform_param_sources() -> dict[str, str]:
    files = {
        "py_events": "src/freefall/act/events.py",
        "swift_commands": "app/Sources/FreefallCore/Commands.swift",
        "swift_safety": "app/Sources/FreefallCore/Safety.swift",
        "swift_final_gate": "app/Sources/FreefallCore/FinalReviewGate.swift",
        "swift_event_plan": "app/Sources/FreefallCore/EventPlan.swift",
        "swift_client_session": "app/Sources/FreefallClient/ClientSession.swift",
        "swift_capture": "app/Sources/FreefallClient/Capture.swift",
        "swift_secure_mask": "app/Sources/FreefallClient/SecureFieldMask.swift",
        "swift_executor": "app/Sources/FreefallClient/Executor.swift",
        "swift_ax_guard": "app/Sources/FreefallClient/LocalAXGuard.swift",
        "swift_app_state": "app/Sources/FreefallApp/AppState.swift",
        "rust_final_gate": "clients/core/src/final_gate.rs",
        "rust_ax_guard": "clients/core/src/ax_guard.rs",
        "rust_lines": "clients/core/src/lines.rs",
        "rust_plan": "clients/core/src/plan.rs",
        "rust_session": "clients/core/src/session.rs",
        "win_keys": "clients/windows/src/keys.rs",
        "win_review": "clients/windows/src/win/review.rs",
        "win_session_host": "clients/windows-app/src-tauri/src/session_host.rs",
    }
    return {k: (ROOT / rel).read_text(encoding="utf-8") for k, rel in files.items()}


def _assert_platform_params_live_bound(params: dict, sources: dict[str, str]) -> set[str]:
    accessed: set[str] = set()
    tracked = _TrackedParams(params, accessed)
    inv = tracked["shared_invariants"]
    adapt = tracked["platform_adaptations"]

    # Python runtime constant bindings
    assert inv["max_type_chars"] == MAX_TYPE_CHARS
    assert inv["max_wait_ms"] == MAX_WAIT_MS
    assert inv["scroll_px_per_line"] == SCROLL_PX_PER_LINE
    assert inv["focus_report_lag_s"] == FOCUS_REPORT_LAG_S
    assert inv["drag_polyline_max_points"] == MAX_STROKE_POINTS
    assert inv["combo_max_actions"] == COMBO_MAX_ACTIONS
    assert inv["combo_max_clicks"] == COMBO_MAX_CLICKS
    assert inv["combo_max_wait_ms"] == COMBO_MAX_WAIT_MS
    assert inv["timed_keys_min_ms"] == TIMED_KEYS_MIN_MS
    assert inv["timed_keys_max_key_ms"] == TIMED_KEYS_MAX_KEY_MS
    assert inv["timed_keys_max_total_ms"] == TIMED_KEYS_MAX_TOTAL_MS
    assert inv["timed_keys_max_concurrent"] == TIMED_KEYS_MAX_CONCURRENT
    assert inv["timed_keys_max_segments"] == TIMED_KEYS_MAX_SEGMENTS
    assert list(inv["timed_keys_whitelist"]) == list(TIMED_KEYS_WHITELIST)
    assert adapt["typing"]["macos"]["chunk_size"] == TYPE_CHUNK
    assert adapt["typing"]["windows"]["brain_drive_max_chars"] == WINDOWS_DRIVE_TYPE_CHARS
    win_type = adapt["typing"]["windows"]
    planned_ms = (WINDOWS_DRIVE_TYPE_CHARS - 1) * win_type["inter_chunk_gap_ms"]
    assert round(command_ack_timeout_s("type", paced_type_chars=WINDOWS_DRIVE_TYPE_CHARS) * 1000) == (
        planned_ms + win_type["brain_drive_ack_slack_ms"]
    )

    py_events = sources["py_events"]
    swift_commands = sources["swift_commands"]
    swift_safety = sources["swift_safety"]
    swift_final_gate = sources["swift_final_gate"]
    swift_event_plan = sources["swift_event_plan"]
    swift_client_session = sources["swift_client_session"]
    swift_capture = sources["swift_capture"]
    swift_secure_mask = sources["swift_secure_mask"]
    swift_executor = sources["swift_executor"]
    swift_ax_guard = sources["swift_ax_guard"]
    swift_app_state = sources["swift_app_state"]
    rust_final_gate = sources["rust_final_gate"]
    rust_ax_guard = sources["rust_ax_guard"]
    rust_lines = sources["rust_lines"]
    rust_plan = sources["rust_plan"]
    rust_session = sources["rust_session"]
    win_keys = sources["win_keys"]
    win_review = sources["win_review"]
    win_session_host = sources["win_session_host"]

    # Shared invariants live-bound on BOTH macOS (Swift) and Windows (Rust)
    assert f"window: Double = {inv['double_esc_window_s']}" in swift_safety
    assert (
        f"staleMs: Double = {int(inv['frame_stale_ms'])}, capacity: Int = {inv['min_frame_ring_capacity']}"
        in swift_safety
    )
    assert f"radius: Int = {inv['frame_stale_radius_px']}" in swift_safety
    assert f"defaultROIPatchRadius: Int = {inv['roi_patch_radius_px']}" in swift_final_gate
    assert f"DEFAULT_ROI_PATCH_RADIUS: u32 = {inv['roi_patch_radius_px']}" in rust_final_gate
    assert f"lead <= {inv['drag_polyline_max_points'] * 2}" in swift_commands
    assert f"vals.len() > {inv['drag_polyline_max_points'] * 2}" in rust_lines
    assert f"public static let typeChunk = {adapt['typing']['macos']['chunk_size']}" in swift_event_plan
    assert (
        f"min({inv['drag_max_steps']}, max({inv['drag_min_steps']}, Int(dist / {float(inv['drag_px_per_step'])})))"
        in swift_event_plan
    )
    assert f"backgroundPixels ? {inv['drag_background_settle_ms']} : {inv['drag_drive_settle_ms']}" in swift_event_plan
    assert (
        f"let stepMs = backgroundPixels ? {inv['drag_background_step_ms']} : "
        f"(steps > {inv['drag_min_steps']} ? {inv['drag_drive_long_step_ms']} : {inv['drag_drive_step_ms']})"
        in swift_event_plan
    )
    assert f"let substeps = {inv['drag_polyline_substeps']}" in swift_event_plan
    assert f"evs.append(OSEvent(.sleep, ms: {inv['drag_polyline_background_step_ms']}))" in swift_event_plan
    assert inv["drag_polyline_background_step_ms"] == inv["drag_polyline_drive_step_ms"]
    assert f"cfg.takeoverCooldownSeconds = {inv['takeover_cooldown_s']}" in swift_app_state
    assert f"cfg.takeover_cooldown_secs = {inv['takeover_cooldown_s']}" in win_session_host
    assert f"var holdReportAfter = {inv['secure_hold_report_debounce_s']}" in swift_capture
    assert f"now - since >= {inv['secure_hold_report_debounce_s']}" in rust_session
    assert f"<= {float(inv['confirm_token_ttl_s'])}" in swift_client_session
    assert f"Duration::from_secs({inv['confirm_token_ttl_s']})" in rust_session
    assert f"<= {inv['confirm_point_tolerance_px']}" in swift_client_session
    assert f"points_within_px(point_f, d.point, {inv['confirm_point_tolerance_px']})" in rust_session
    assert f"MAX_OPEN_CHARS: usize = {inv['max_open_chars']}" in rust_lines
    assert f"public static let timedKeysMinMs = {inv['timed_keys_min_ms']}" in swift_commands
    assert f"public static let timedKeysMaxKeyMs = {inv['timed_keys_max_key_ms']:,}".replace(",", "_") in swift_commands
    assert (
        f"public static let timedKeysMaxTotalMs = {inv['timed_keys_max_total_ms']:,}".replace(",", "_")
        in swift_commands
    )
    assert f"public static let timedKeysMaxConcurrent = {inv['timed_keys_max_concurrent']}" in swift_commands
    assert f"public static let timedKeysMaxSegments = {inv['timed_keys_max_segments']}" in swift_commands
    assert f"TIMED_KEYS_MIN_MS: u64 = {inv['timed_keys_min_ms']}" in rust_lines
    assert f"TIMED_KEYS_MAX_KEY_MS: u64 = {inv['timed_keys_max_key_ms']:,}".replace(",", "_") in rust_lines
    assert f"TIMED_KEYS_MAX_TOTAL_MS: u64 = {inv['timed_keys_max_total_ms']:,}".replace(",", "_") in rust_lines
    assert f"TIMED_KEYS_MAX_CONCURRENT: usize = {inv['timed_keys_max_concurrent']}" in rust_lines
    assert f"TIMED_KEYS_MAX_SEGMENTS: usize = {inv['timed_keys_max_segments']}" in rust_lines
    for wl_key in inv["timed_keys_whitelist"]:
        assert f'"{wl_key}"' in swift_commands and f'"{wl_key}"' in rust_lines
    assert f"SCROLL_PX_PER_LINE: i64 = {inv['scroll_px_per_line']}" in rust_plan
    assert f"LINES_PER_NOTCH: i64 = {inv['lines_per_notch']}" in rust_plan
    assert f".clamp({inv['drag_min_steps']}, {inv['drag_max_steps']})" in rust_plan
    assert f"/ {float(inv['drag_px_per_step'])}" in rust_plan
    assert f"Sleep {{ ms: {inv['drag_background_settle_ms']} }}" in rust_plan
    assert f"Sleep {{ ms: {inv['drag_drive_settle_ms']} }}" in rust_plan
    assert (
        f"if steps > {inv['drag_min_steps']} {{ {inv['drag_drive_long_step_ms']} }} else {{ {inv['drag_drive_step_ms']} }}"
        in rust_plan
    )
    assert (
        f"let step_ms = if opts.background {{ {inv['drag_background_step_ms']} }} else {{ drive_step_ms }};"
        in rust_plan
    )
    assert f"let substeps = {inv['drag_polyline_substeps']};" in rust_plan
    assert f"Sleep {{ ms: {inv['drag_polyline_drive_step_ms']} }}" in rust_plan
    assert f"Sleep {{ ms: {inv['drag_polyline_background_step_ms']} }}" in rust_plan

    # Live Python planner binding for background 2-point & polyline drag step timings
    drag_map = Mapping(1000, 1000, 0.0, 0.0, 1000.0, 1000.0)
    bg_2pt_evs = plan_events(parse_line("drag 10 10 50 10"), drag_map, HeldState(), background=True)
    bg_2pt_sleeps = [e.ms for e in bg_2pt_evs if e.kind == "sleep"]
    assert bg_2pt_sleeps[0] == inv["drag_background_settle_ms"]
    assert bg_2pt_sleeps[1:] and all(ms == inv["drag_background_step_ms"] for ms in bg_2pt_sleeps[1:])
    bg_poly_evs = plan_events(parse_line("drag 10 10 50 10 90 10"), drag_map, HeldState(), background=True)
    bg_poly_sleeps = [e.ms for e in bg_poly_evs if e.kind == "sleep"]
    assert bg_poly_sleeps[0] == inv["drag_background_settle_ms"]
    assert bg_poly_sleeps[1:] and all(ms == inv["drag_polyline_background_step_ms"] for ms in bg_poly_sleeps[1:])
    drive_poly_evs = plan_events(parse_line("drag 10 10 50 10 90 10"), drag_map, HeldState(), background=False)
    drive_poly_sleeps = [e.ms for e in drive_poly_evs if e.kind == "sleep"]
    assert drive_poly_sleeps[0] == inv["drag_drive_settle_ms"]
    assert drive_poly_sleeps[1:] and all(ms == inv["drag_polyline_drive_step_ms"] for ms in drive_poly_sleeps[1:])

    assert inv["secure_hold_pixel_delay_ms"] == 0
    assert "SecureFieldMask.shared.verdict" in swift_capture and "pub(super) fn safe_area" in win_review
    assert f"static let focusWait = {inv['secure_mask_focus_wait_ms'] / 1000.0}" in swift_secure_mask
    assert f"CAPTURE_MASK_FOCUS_WAIT_MS: u64 = {inv['secure_mask_focus_wait_ms']};" in win_review
    assert (
        f"static let messagingTimeout: Float = {inv['secure_mask_messaging_timeout_ms'] / 1000.0}" in swift_secure_mask
    )
    assert f"CAPTURE_MASK_UIA_TIMEOUT_MS: u32 = {inv['secure_mask_messaging_timeout_ms']};" in win_review
    assert f"maxNodes: Int = {inv['secure_mask_scan_max_nodes']}" in swift_secure_mask
    assert f"CAPTURE_MASK_SCAN_MAX_NODES: usize = {inv['secure_mask_scan_max_nodes']};" in win_review
    assert f"deadline: Double = {inv['secure_mask_scan_deadline_ms'] / 1000.0}" in swift_secure_mask
    assert (
        f"CAPTURE_MASK_SCAN_DEADLINE: Duration = Duration::from_millis({inv['secure_mask_scan_deadline_ms']});"
        in win_review
    )
    assert f"var pacer = FramePacer(minInterval: {inv['secure_mask_sample_min_interval_ms'] / 1000.0})" in swift_capture
    assert (
        f"CAPTURE_MASK_SAMPLE_MIN_INTERVAL: Duration = Duration::from_millis({inv['secure_mask_sample_min_interval_ms']});"
        in win_review
    )
    assert inv["ax_query_budget_max_ms"] == max(
        adapt["ax_query_budget_ms"]["macos"]["sensitive"],
        adapt["ax_query_budget_ms"]["windows"]["sensitive"],
    )

    # Platform adaptations live-bound to actual OS sources
    assert adapt["typing"]["macos"]["chunk_unit"] == "utf16"
    assert "let u = ch.utf16.count" in swift_event_plan
    assert 'ch.encode("utf-16-le"' in py_events
    # Live UTF-16 unit check: 11 supplementary-plane emoji = 22 UTF-16 units -> splits at 20 UTF-16 units (10 + 1).
    emoji_evs = plan_events(Command("type", {"text": "\U0001f600" * 11}, raw=""), drag_map, HeldState())
    assert [e.text for e in emoji_evs if e.kind == "unicode"] == ["\U0001f600" * 10, "\U0001f600"]
    assert f"usleep({adapt['typing']['macos']['inter_chunk_gap_ms']}_000)" in swift_executor
    assert (
        adapt["typing"]["macos"]["carry_trailing_space_run"] is True
        and 'if ch == " ", chunk.last == " "' in swift_event_plan
    )
    assert adapt["typing"]["macos"]["crlf_pair_atomic"] is True and "crlf_pair =" in py_events
    # Live macOS CRLF atomicity check: 19 ASCII chars + CRLF keeps "\r\n" intact in chunk 2 instead of splitting CR/LF.
    crlf_evs = plan_events(Command("type", {"text": "a" * 19 + "\r\n"}, raw=""), drag_map, HeldState())
    assert [e.text for e in crlf_evs if e.kind == "unicode"] == ["a" * 19, "\r\n"]
    assert adapt["typing"]["windows"]["chunk_unit"] == "unicode_scalar"
    assert adapt["typing"]["windows"]["chunk_size"] == 1
    assert "for (i, ch) in text.chars().enumerate()" in win_keys
    assert "out.push(PlannedEvent::Unicode { text: ch.to_string() });" in win_keys
    assert f"TYPE_GAP_MS: u64 = {adapt['typing']['windows']['inter_chunk_gap_ms']}" in win_keys
    newline_vk = adapt["typing"]["windows"]["newline_vk"]
    tab_vk = adapt["typing"]["windows"]["tab_vk"]
    assert f"pub const {newline_vk}:" in win_keys
    assert f"pub const {tab_vk}:" in win_keys
    assert f"'\\n' | '\\r' => out.push(Typed::Key({newline_vk}))" in win_keys
    assert f"'\\t' => out.push(Typed::Key({tab_vk}))" in win_keys
    assert (
        adapt["typing"]["windows"]["crlf_pair_atomic"] is True and win_keys.count('text.replace("\\r\\n", "\\n")') >= 2
    )
    assert f"waitCancelable(ms: {adapt['double_click_gap_ms']['macos_background_pid']})" in swift_executor
    assert (
        adapt["double_click_gap_ms"]["macos_drive"] == 0
        and "return try plan(.click(x: x, y: y, button: .left, count: 2), mapping: mapping, held: &held)"
        in swift_event_plan
    )
    assert (
        adapt["double_click_gap_ms"]["windows_drive"] == 0
        and "Line::Double { x, y } => std::iter::once(at(*x, *y)?).chain(click(Button::Left, 2)).collect(),"
        in rust_plan
    )
    # Live zero-gap double-click check: Drive double click emits 0 sleep events between the two clicks.
    dbl_evs = plan_events(parse_line("double 10 10"), drag_map, HeldState())
    assert [e for e in dbl_evs if e.kind == "sleep"] == []
    assert [e.kind for e in dbl_evs] == ["mouse_move", "mouse_down", "mouse_up", "mouse_down", "mouse_up"]
    assert f"totalBudgetNanos: UInt64 = {adapt['ax_query_budget_ms']['macos']['normal']}_000_000" in swift_ax_guard
    assert f"approvedBudgetNanos: UInt64 = {adapt['ax_query_budget_ms']['macos']['sensitive']}_000_000" in swift_ax_guard
    assert (
        f"AXUIElementSetMessagingTimeout(app.element, {adapt['ax_query_budget_ms']['macos']['normal'] / 1000.0})"
        in swift_ax_guard
    )
    assert f"QUERY_BUDGET_MS: u64 = {adapt['ax_query_budget_ms']['windows']['normal']}" in rust_ax_guard
    assert f"APPROVED_QUERY_BUDGET_MS: u64 = {adapt['ax_query_budget_ms']['windows']['sensitive']}" in rust_ax_guard
    assert f"static let focusHintLifetime = {adapt['dialog_hint_ttl_s']['macos_focus_hint_s']}" in swift_client_session
    win_dialog_ttl_ms = int(round(adapt["dialog_hint_ttl_s"]["windows_dialog_ttl_s"] * 1000))
    assert f"Duration::from_millis({win_dialog_ttl_ms})" in rust_session
    return accessed


def test_platform_params_and_budget_params_are_live_bound_across_all_stacks():
    params = _load_json("platform_params.json")
    sources = _load_platform_param_sources()
    accessed_leaves = _assert_platform_params_live_bound(params, sources)

    # Meta-check: EVERY leaf key in platform_params.json must be live-asserted (zero silent drift).
    all_leaves = _collect_leaf_paths(params, skip_top_keys=frozenset({"schema", "description"}))
    assert len(all_leaves) >= 50, f"expected >= 50 platform_params.json leaf keys, got {len(all_leaves)}"
    unasserted = sorted(all_leaves - accessed_leaves)
    assert not unasserted, f"unasserted platform_params.json leaf key(s): {unasserted}"
    assert accessed_leaves == all_leaves

    # In-memory mutation proof: mutating ANY leaf key in platform_params.json MUST fail the live-binding assertions.
    surviving_mutations: list[str] = []
    for leaf in sorted(all_leaves):
        mutated = _mutate_leaf_path(params, leaf)
        try:
            _assert_platform_params_live_bound(mutated, sources)
        except AssertionError:
            continue
        surviving_mutations.append(leaf)
    assert not surviving_mutations, (
        f"platform_params.json leaf key(s) survived mutation without failing live-binding assertions: {surviving_mutations}"
    )

    # Budget params contract binding across Python, macOS Swift, and Windows Rust
    swift_app_state = sources["swift_app_state"]
    win_session_host = sources["win_session_host"]
    budget = _load_json("budget_params.json")["token_budget"]
    assert LIVE_DEFAULT_MAX_TOKENS == budget["default_max_tokens"]
    assert LIVE_DEFAULT_MAX_STEPS == budget["default_max_steps"]
    assert LIVE_DEFAULT_MAX_SECONDS == budget["default_max_seconds"]
    assert set(budget["cwd_config_untrusted_keys"]) <= set(CWD_CONFIG_UNTRUSTED)

    presets_swift = ", ".join(f"{v:_}" for v in budget["allowed_presets"])
    assert f"static let defaultTaskTokenLimit = {budget['default_max_tokens']}" in swift_app_state
    assert f"static let validTaskTokenLimits: [Int] = [{presets_swift}]" in swift_app_state
    assert f"[{presets_swift}]" in win_session_host

    pending = _load_json("pending_python.json")
    tracker = PendingTracker(pending, {"budget_params"}, "pending_python.json")
    tracker.record(
        "budget_params",
        "BUDGET-01/default-checkpoint-tokens-disabled",
        None
        if LIVE_DEFAULT_CHECKPOINT_TOKENS == budget["default_checkpoint_tokens"]
        else f"LIVE_DEFAULT_CHECKPOINT_TOKENS={LIVE_DEFAULT_CHECKPOINT_TOKENS} != {budget['default_checkpoint_tokens']}",
    )
    tracker.record(
        "budget_params",
        "BUDGET-02/default-checkpoint-seconds-disabled",
        None
        if LIVE_DEFAULT_CHECKPOINT_SECONDS == budget["default_checkpoint_seconds"]
        else f"LIVE_DEFAULT_CHECKPOINT_SECONDS={LIVE_DEFAULT_CHECKPOINT_SECONDS} != {budget['default_checkpoint_seconds']}",
    )
    tracker.assert_clean()


def test_realtime_connection_diagnostics_are_local_and_duration_only():
    from freefall.agent_trace import filter_diagnostic_log_lines, format_agent_trace, sanitize_agent_trace_line

    cases = _load_json("realtime_connection_cases.json")
    assert cases["rule"] == "R-TIME-13"
    lines = cases["accepted"] + cases["rejected"]
    assert filter_diagnostic_log_lines("\n".join(lines)) == (cases["accepted"], len(cases["rejected"]))
    for line in cases["accepted"]:
        assert sanitize_agent_trace_line(line) == line
    fields = dict(transport_ms=11, session_created_ms=17, config_wait_ms=23, config_ack_ms=60)
    line = format_agent_trace(ts="2026-01-01T00:00:00Z", agent="stardive", ev="connection", **fields)
    assert line == cases["accepted"][1]
    for value in (None, True, -1, "42", 0.5, float("nan"), float("inf"), 10**400):
        malformed = format_agent_trace(agent="stardive", ev="connection", **(fields | {"config_ack_ms": value}))
        assert "config_ack_ms=" not in malformed and sanitize_agent_trace_line(malformed) is None
    assert "transport_ms=" not in format_agent_trace(agent="stardive", ev="timing", **fields)
    for event in ("step", "turn_end"):
        record = format_agent_trace(agent="planner", ev=event, dur_ms=9, **fields)
        assert "dur_ms=9" in record and not any(key in record for key in fields)
    assert format_agent_trace(agent="planner", ev="connection", **fields) == ""
    assert (
        format_agent_trace(
            agent="stardive",
            ev="connection",
            ts="2026-01-01T00:00:00Z",
            task="synthetic",
            sid="a123",
            model="example",
            **fields,
        )
        == line
    )


def test_parity_matrix_enforces_bidirectional_macos_windows_integrity():
    matrix = _load_json("parity_matrix.json")
    caps = matrix["capabilities"]
    assert isinstance(caps, list) and len(caps) >= 15

    valid_areas = {"protocol", "primitives", "safety", "security", "lifecycle", "budget", "ux", "audio"}
    valid_statuses = {"implemented", "pending", "platform_na"}
    seen_ids: set[str] = set()

    for cap in caps:
        cid = cap["id"]
        assert cid not in seen_ids, f"duplicate parity_matrix id {cid}"
        seen_ids.add(cid)
        assert cap["area"] in valid_areas, f"{cid}: invalid area {cap['area']}"
        assert isinstance(cap["rule"], str) and cap["rule"].startswith("R-"), f"{cid}: bad rule"
        assert isinstance(cap["summary"], str) and len(cap["summary"]) >= 12, f"{cid}: short summary"

        for side in ("macos", "windows"):
            entry = cap[side]
            status = entry["status"]
            assert status in valid_statuses, f"{cid}.{side}: invalid status {status}"
            for field in ("code", "tests"):
                paths = entry.get(field, [])
                assert isinstance(paths, list), f"{cid}.{side}.{field} must be a list"
                if status == "implemented":
                    assert paths, f"{cid}.{side} is implemented but {field} is empty"
                for rel in paths:
                    resolved = (ROOT / rel).resolve()
                    assert resolved.exists(), f"{cid}.{side}.{field}: path does not exist: {rel}"
                    assert resolved.is_relative_to(ROOT), f"{cid}.{side}.{field}: path escapes repo: {rel}"
            if status == "pending":
                reason = entry.get("reason", "")
                tracking = entry.get("tracking", "")
                assert isinstance(reason, str) and len(reason.strip()) >= 15, f"{cid}.{side}: pending needs reason"
                assert isinstance(tracking, str) and len(tracking.strip()) >= 4, f"{cid}.{side}: pending needs tracking"


def test_every_parity_matrix_code_path_is_covered_by_contract_guard():
    import importlib.util

    guard_path = ROOT / "scripts/ci/check_contract_guard.py"
    spec = importlib.util.spec_from_file_location("check_contract_guard_coverage", guard_path)
    assert spec is not None and spec.loader is not None
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)

    matrix = _load_json("parity_matrix.json")
    uncovered: list[str] = []
    seen_code_paths: set[str] = set()
    for cap in matrix["capabilities"]:
        cid = cap["id"]
        containers: list[tuple[str, dict]] = [(cid, cap)]
        if isinstance(cap.get("brain"), dict):
            containers.append((f"{cid}.brain", cap["brain"]))
        for side in ("macos", "windows"):
            containers.append((f"{cid}.{side}", cap[side]))
        for label, container in containers:
            for rel in container.get("code", []):
                seen_code_paths.add(rel)
                covered = (
                    guard.is_contracted_path(rel)
                    or guard.is_macos_parity_path(rel)
                    or guard.is_windows_parity_path(rel)
                )
                if not covered:
                    uncovered.append(f"{label}: {rel}")
    assert len(seen_code_paths) >= 50, f"unexpectedly few code paths in parity_matrix.json: {len(seen_code_paths)}"
    assert not uncovered, (
        "parity_matrix.json references production code file(s) uncovered by scripts/ci/check_contract_guard.py:\n"
        + "\n".join(uncovered)
    )


def test_ai_discoverability_entrypoints_and_contract_source_anchors():
    for rel in AI_DISCOVERABILITY_DOCS:
        p = ROOT / rel
        assert p.is_file(), f"missing AI discoverability doc {rel}"
        text = p.read_text(encoding="utf-8")
        assert "client-contract" in text, (
            f"{rel} must reference docs/design/client-contract.md or protocol/client-contract/"
        )

    for rel in CORE_CONTRACT_ANCHOR_FILES:
        p = ROOT / rel
        assert p.is_file(), f"missing core boundary file {rel}"
        first_line = p.read_text(encoding="utf-8").splitlines()[0]
        assert "@contract:" in first_line, f"{rel}: line 1 must declare `@contract:` anchor"


def test_contract_docs_and_fixtures_contain_no_local_paths_or_untracked_decisions():
    targets = [ROOT / DOC_REL, *[p for p in sorted(CONTRACT_DIR.rglob("*")) if p.is_file()]]
    for path in targets:
        rel = path.relative_to(ROOT)
        text = path.read_text(encoding="utf-8")
        if path.name == "open_resolution.json":
            # Synthetic RFC test input `file:///etc/passwd` is allowed only in open_resolution.json;
            # local user/repo `file://` URIs remain strictly banned everywhere.
            scrubbed = text.replace('"file:///etc/passwd"', '""')
            assert "file://" not in scrubbed, f"{rel} contains disallowed file:// URI"
        else:
            assert "file://" not in text, f"{rel} contains hardcoded file:// URI"
        assert "/Users/" not in text, f"{rel} contains hardcoded /Users/ path"
        assert "/home/" not in text, f"{rel} contains hardcoded /home/ path"
        assert not WIN_USER_PATH_RE.search(text), f"{rel} contains Windows user path"
        assert not DECISIONS_JSON_RE.search(text), f"{rel} references untracked decisions/*.json"

        if path.suffix == ".md":
            for raw_target in MD_LINK_RE.findall(text):
                link_path = raw_target.split("#", 1)[0].strip()
                if not link_path or link_path.startswith(("http://", "https://", "mailto:")):
                    continue
                resolved = (path.parent / link_path).resolve()
                assert resolved.exists(), f"{rel} has broken relative link {raw_target!r} -> {resolved}"
                assert resolved.is_relative_to(ROOT), f"{rel} link escapes repo root: {raw_target!r}"

    # Verify protocol/client-contract/README.md does not advertise phantom backticked files.
    readme_text = (CONTRACT_DIR / "README.md").read_text(encoding="utf-8")
    for token in re.findall(r"`([A-Za-z0-9_./-]+\.(?:json|md))`", readme_text):
        assert (CONTRACT_DIR / token).exists() or (ROOT / token).exists(), (
            f"protocol/client-contract/README.md references nonexistent file `{token}`"
        )


def test_error_codes_catalog_protocol_schema_live_activity_and_static_client_scan():
    data = _load_json("error_codes.json")
    allowlist = _load_json("platform_forks_allowlist.json")
    seen_codes: set[str] = set()
    seed_errors_from_catalog: set[str] = set()
    protocol_errors_from_catalog: set[str] = set()

    for entry in data["codes"]:
        code = entry["code"]
        assert SNAKE_CASE_RE.fullmatch(code), f"non-canonical error code {code!r}"
        assert code not in seen_codes, f"duplicate error code {code}"
        seen_codes.add(code)
        assert entry["origin"] in ("client", "brain", "shared")
        assert entry["delivery"] in ("zero", "partial_or_posted", "zero_or_partial", "brain_internal")
        assert isinstance(entry["in_seed_trace_errors"], bool)
        assert isinstance(entry["in_protocol_x_client_errors"], bool)
        assert entry["requires_confirm_token"] is (code == "local_ax_guard_confirm")
        assert isinstance(entry["summary"], str) and entry["summary"].isascii()
        if entry["origin"] in ("client", "shared"):
            assert entry["in_seed_trace_errors"], f"client/shared code {code} must be in seed_trace.ERRORS"
            assert entry["in_protocol_x_client_errors"], f"client/shared code {code} must be in v1.json x-client-errors"
        if entry["in_seed_trace_errors"]:
            seed_errors_from_catalog.add(code)
        if entry["in_protocol_x_client_errors"]:
            protocol_errors_from_catalog.add(code)

    assert seed_errors_from_catalog == set(seed_trace.ERRORS)
    assert protocol_errors_from_catalog == set(SPEC["x-client-errors"])
    assert set(SPEC["x-observed-via"]) == set(seed_trace.CHANNELS)

    # LiveActivity cross-language field parity (v1.json == brain.rs == lib.rs == Protocol.swift)
    spec_la_fields = set(SPEC["$defs"]["LiveActivity"]["properties"])
    assert spec_la_fields == {"who", "active", "interrupted", "cancel_actions", "manual_input", "epoch"}
    for rel, pat in (
        ("clients/protocol/src/brain.rs", r"pub struct LiveActivity\s*\{([^}]+)\}"),
        ("clients/protocol/src/lib.rs", r"pub struct LiveActivity\s*\{([^}]+)\}"),
        ("app/Sources/FreefallCore/Protocol.swift", r"public struct LiveActivity[^{]*\{([^}]+)\}"),
    ):
        body = re.search(pat, (ROOT / rel).read_text(encoding="utf-8"), re.S)
        assert body is not None, f"LiveActivity struct not found in {rel}"
        for field in spec_la_fields:
            assert re.search(rf"\b{field}\b", body.group(1)), f"{rel}: LiveActivity missing field {field}"

    # Static wire error-code scan across Swift and Rust sources (blocks uncataloged codes like screen_unavailable)
    known_unregistered_codes = {
        item["code"] for item in allowlist["known_unregistered_client_errors"] if isinstance(item.get("code"), str)
    }
    swift_matched: set[str] = set()
    for swift_root in ("app/Sources/FreefallCore", "app/Sources/FreefallClient"):
        for p in sorted((ROOT / swift_root).rglob("*.swift")):
            for m in SWIFT_WIRE_ERR_RE.finditer(p.read_text(encoding="utf-8")):
                code = m.group(1)
                swift_matched.add(code)
                assert code in seen_codes, f"{p.relative_to(ROOT)}: uncataloged Swift wire error code {code!r}"
    assert len(swift_matched) >= 20, f"Swift static wire error scanner matched unexpectedly few codes: {swift_matched}"

    rust_matched: set[str] = set()
    for rel in RUST_WIRE_ERR_FILES:
        p = ROOT / rel
        assert p.is_file(), f"missing Rust wire-error source file {rel}"
        text = p.read_text(encoding="utf-8")
        # Split only at an inline `#[cfg(test)] mod <name> {` block so top-of-file
        # `#[cfg(test)] mod feature_tests;` or inline `#[cfg(test)]` statements never
        # truncate production code in session.rs or win/input.rs.
        prod_text = re.split(r"#\[cfg\(test\)\]\s*mod\s+\w+\s*\{", text, maxsplit=1)[0]
        for m in RUST_WIRE_ERR_RE.finditer(prod_text):
            code = m.group(1) or m.group(2) or m.group(3)
            rust_matched.add(code)
            assert code in seen_codes or code in known_unregistered_codes, (
                f"{rel}: uncataloged Rust wire error code {code!r}"
            )
    assert len(rust_matched) >= 25, f"Rust static wire error scanner matched unexpectedly few codes: {rust_matched}"
    assert {"stale_context", "local_ax_guard_confirm", "effect_unknown"} <= rust_matched, (
        f"Rust static wire error scanner missed core session/input codes: {rust_matched}"
    )

    # Verify known_unregistered_client_errors has burned down to 0 (all Rust client errors canonicalized)
    assert allowlist["known_unregistered_client_errors"] == [], (
        f"all Rust client error prefixes must be canonicalized: {allowlist['known_unregistered_client_errors']}"
    )

    # CommandResult.observed.via enum MUST match x-observed-via 1:1 and validate positive/negative schema fixtures.
    cmd_res_schema = SPEC["$defs"]["CommandResult"]
    assert "observed" in cmd_res_schema.get("required", []), "CommandResult must require observed"
    observed_via_enum = cmd_res_schema["properties"]["observed"]["properties"]["via"]["enum"]
    assert set(observed_via_enum) == set(SPEC["x-observed-via"]), (
        f"CommandResult.observed.via enum drifted from x-observed-via: {observed_via_enum}"
    )
    cmd_res_validator = Draft202012Validator({"$defs": SPEC["$defs"], "$ref": "#/$defs/CommandResult"})
    schema_case_ids: set[str] = set()
    for sc in data["command_result_schema_cases"]:
        scid = sc["id"]
        assert scid not in schema_case_ids, f"duplicate command_result_schema_cases id {scid}"
        schema_case_ids.add(scid)
        errs = list(cmd_res_validator.iter_errors(sc["result"]))
        if sc["expect_valid"]:
            assert not errs, f"{scid}: expected valid CommandResult, got {errs}"
        else:
            assert errs, f"{scid}: expected schema rejection for {sc['result']}"

    # ErrorEvent & LiveState cross-language field parity (v1.json == Rust == Protocol.swift)
    spec_err_fields = set(SPEC["$defs"]["Error"]["properties"])
    assert {"code", "message", "speech_fallback", "audio_end_id", "terminal", "task_id", "category"} <= spec_err_fields
    for rel, pat in (
        ("clients/protocol/src/lib.rs", r"pub struct ErrorEvent\s*\{([^}]+)\}"),
        ("app/Sources/FreefallCore/Protocol.swift", r"public struct ErrorEvent[^{]*\{([^}]+)\}"),
    ):
        body = re.search(pat, (ROOT / rel).read_text(encoding="utf-8"), re.S)
        assert body is not None, f"ErrorEvent struct not found in {rel}"
        for field in spec_err_fields:
            assert re.search(rf"\b{field}\b", body.group(1)), f"{rel}: ErrorEvent missing field {field}"

    spec_ls_fields = set(SPEC["$defs"]["LiveState"]["properties"])
    assert {"on", "error", "error_code", "error_category"} <= spec_ls_fields
    for rel, pat, required_ls in (
        ("clients/protocol/src/brain.rs", r"pub struct LiveState\s*\{([^}]+)\}", spec_ls_fields),
        (
            "app/Sources/FreefallCore/Protocol.swift",
            r"public struct LiveState[^{]*\{([^}]+)\}",
            spec_ls_fields - {"audio_rate"},
        ),
    ):
        body = re.search(pat, (ROOT / rel).read_text(encoding="utf-8"), re.S)
        assert body is not None, f"LiveState struct not found in {rel}"
        for field in required_ls:
            assert re.search(rf"\b{field}\b", body.group(1)), f"{rel}: LiveState missing field {field}"

    probe_ids: set[str] = set()
    for probe in data["rust_client_probes"]:
        pid = probe["id"]
        assert pid not in probe_ids, f"duplicate rust_client_probes id {pid}"
        probe_ids.add(pid)
        for field in ("setup_cmd", "cmd"):
            payload = probe.get(field)
            if payload is not None:
                errs = list(WIRE_CMD_VALIDATOR.iter_errors(payload))
                assert not errs, f"{pid} {field} violates WireCommand schema: {errs}"

    geom = DisplayGeometry(display_id=1, x=0.0, y=0.0, width_pt=1280.0, height_pt=720.0, scale=1.0)
    frame = Frame(jpeg=b"\xff\xd8\xff\xd9", width=1280, height=720, t=10.0, seq=1, display=geom)
    frame.meta["meta_received"] = True
    frame.meta["display"] = 1
    frame.meta["region"] = [0, 0, 1280, 720]
    cmd = parse_line("press a")

    receipt_ids: set[str] = set()
    for case in data["zero_delivery_receipt_cases"]:
        cid = case["id"]
        assert cid not in receipt_ids, f"duplicate receipt case id {cid}"
        receipt_ids.add(cid)
        reply = case["reply"]
        assert seed_trace.error_code(reply.get("error")) == case["expect_code"], cid

        session = _FakeSession(frame, now=10.2, reply=reply)
        step = LiveStep(frame, "drive")
        sink = WireSink(session)
        sink.live_step = step
        asyncio.run(sink.execute(cmd, frame))
        assert step.error == case["expect_code"], cid
        assert step.not_executed is case["expect_not_executed"], cid


def test_platform_forks_allowlist_blocks_new_platform_branches():
    allowlist = _load_json("platform_forks_allowlist.json")
    pattern = re.compile(allowlist["pattern"])
    ceilings: dict[str, int] = allowlist["file_max_counts"]

    actual: dict[str, int] = {}
    for root_rel in allowlist["scanned_roots"]:
        for p in sorted((ROOT / root_rel).rglob("*.py")):
            rel = p.relative_to(ROOT).as_posix()
            n = sum(1 for line in p.read_text(encoding="utf-8").splitlines() if pattern.search(line))
            if n > 0:
                actual[rel] = n

    violations: list[str] = []
    for rel, count in sorted(actual.items()):
        limit = ceilings.get(rel, 0)
        if count > limit:
            violations.append(
                f"{rel}: {count} platform-branch site(s) exceed allowlist ceiling {limit}. "
                "Branch on capabilities instead of platform, or justify in platform_forks_allowlist.json."
            )
    assert not violations, "\n".join(violations)


def _evaluate_python_plan_case(case: dict, mapping: Mapping) -> str | None:
    held = HeldState()
    all_events = []
    bg = case.get("mode") == "background"
    if "type_text" in case:
        all_events.extend(
            plan_events(Command("type", {"text": case["type_text"]}, raw=""), mapping, held, background=bg)
        )
    else:
        for raw in case["lines"]:
            cmd = parse_line(raw)
            if not isinstance(cmd, Command):
                return f"failed to parse {raw!r}: {cmd!r}"
            all_events.extend(plan_events(cmd, mapping, held, background=bg))

    if "expect_type_chunks" in case:
        actual_chunks = [e.text for e in all_events if e.kind == "unicode"]
        if actual_chunks != case["expect_type_chunks"]:
            return f"expected chunks {case['expect_type_chunks']!r}, got {actual_chunks!r}"
        return None

    if "expect_drag" in case:
        exp = case["expect_drag"]
        if len(all_events) < 4:
            return f"too few drag events: {len(all_events)}"
        if all_events[0].kind != "mouse_move" or [all_events[0].x, all_events[0].y] != exp["start"]:
            return f"drag start mismatch: {all_events[0]}"
        if all_events[1].kind != "mouse_down":
            return f"expected mouse_down at index 1, got {all_events[1]}"
        if all_events[2].kind != "sleep" or all_events[2].ms != exp["settle_ms"]:
            return f"expected settle sleep {exp['settle_ms']} ms, got {all_events[2]}"
        if all_events[-1].kind != "mouse_up" or [all_events[-1].x, all_events[-1].y] != exp["end"]:
            return f"drag end mismatch: {all_events[-1]}"
        mid = all_events[3:-1]
        moves = [e for e in mid if e.kind in ("mouse_drag", "mouse_move")]
        sleeps = [e for e in mid if e.kind == "sleep"]
        if len(moves) != exp["move_steps"] or len(sleeps) != exp["move_steps"]:
            return f"expected {exp['move_steps']} steps, got {len(moves)} moves / {len(sleeps)} sleeps"
        bad_sleep = [s.ms for s in sleeps if s.ms != exp["step_ms"]]
        if bad_sleep:
            return f"expected step_ms={exp['step_ms']}, got {bad_sleep}"
        for wp in exp.get("waypoints", []):
            if not any(abs(m.x - wp[0]) <= 1e-6 and abs(m.y - wp[1]) <= 1e-6 for m in moves):
                return f"drag polyline missing waypoint {wp} in moves {[(m.x, m.y) for m in moves]}"
        return None

    exp_evs = case["expect_events"]
    if len(all_events) != len(exp_evs):
        return f"expected {len(exp_evs)} events, got {len(all_events)}: {all_events}"
    for actual, exp in zip(all_events, exp_evs, strict=True):
        if actual.kind != exp["kind"]:
            return f"expected kind {exp['kind']}, got {actual.kind}"
        for attr in ("x", "y", "button", "key", "dx", "dy", "ms", "text"):
            if attr in exp and getattr(actual, attr) != exp[attr]:
                return f"expected {attr}={exp[attr]!r}, got {getattr(actual, attr)!r}"
    return None


@pytest.mark.parametrize("platform", ("macos", "windows"))
@pytest.mark.parametrize("case", _load_json("timed_input_cases.json")["prompt_cases"])
def test_timed_key_guidance_in_prompt_and_combo_repair(monkeypatch, platform, case):
    from unittest.mock import AsyncMock

    import brain_host
    from freefall.live.qwen_direct import QwenDirectLiveAgent
    from freefall.stardive.adapters import qwen_realtime as wire
    from test_qwen_live_text_input import _make_session
    from test_stardive_ws_window import _Peer, _Turn

    brain_host.as_brain_host(monkeypatch, platform)

    async def run():
        session, client = _make_session(monkeypatch, mode=case["mode"])
        session.platform = platform
        session.local = False
        session.capabilities = set(case["capabilities"])
        peer = _Peer([_Turn("combo\nwait 800\nend\n"), _Turn("done ok\n")])
        monkeypatch.setattr(wire, "ws_connect", AsyncMock(return_value=peer))
        agent = session._qwen_text_agent = QwenDirectLiveAgent(
            session, adapter=wire.QwenRealtimeAdapter("offline"), db_path=":memory:"
        )
        monkeypatch.setattr(agent, "_resolve_slow_brain", lambda: None)
        try:
            await agent.run_text_once("页面中央是什么？")
            assert not any(event["type"] == "computer.commands" for event in client.messages)
            assert sum(e["type"] == "response.create" for e in peer.sent) == 2
            [header] = [e["session"]["instructions"] for e in peer.sent if e["type"] == "session.update"]
            _, repair = [e["item"]["content"][0]["text"] for e in peer.sent if e["type"] == "conversation.item.create"]
            assert "combo_wait_exceeded" in repair
            for text in (header, agent._effective_base_prompt(voice_turn=True), repair):
                assert "combo ... end" in text
                assert ("combo keys" in text) is case["expect_timed"]
            assert "hold_key MOD" in header and "release_key MOD" in header
            assert ("hold_key KEY MS" in header) is case["expect_timed"]
        finally:
            await session.close()

    asyncio.run(run())


def test_timed_key_prompt_rechecks_session_and_preserves_custom_instructions():
    from freefall.live.qwen_direct import QwenDirectLiveAgent

    session = SimpleNamespace(platform="macos", cfg=SimpleNamespace(data_dir=""))
    agent = QwenDirectLiveAgent(session, adapter=SimpleNamespace(), db_path=":memory:")
    try:
        assert "combo keys" not in agent.context.system_prompt
        session.capabilities = {"input.timed_keys.v1"}
        assert "combo keys" not in agent._effective_base_prompt()
        session.mode = "drive"
        assert "combo keys" in agent._effective_base_prompt()
        session.mode = "background"
        assert "combo keys" not in agent._effective_base_prompt()
    finally:
        agent.context.store.close()

    custom = "Custom instructions / combo keys ... end"
    agent = QwenDirectLiveAgent(session, adapter=SimpleNamespace(), system_prompt=custom, db_path=":memory:")
    try:
        assert agent.context.system_prompt == agent._effective_base_prompt(voice_turn=True) == custom
    finally:
        agent.context.store.close()


def test_timed_input_cases_match_python_parser():
    data = _load_json("timed_input_cases.json")
    assert data["schema"] == 1
    assert len(data["cases"]) >= 15
    for case in data["cases"]:
        parsed = parse_line(case["line"])
        is_ok = isinstance(parsed, Command)
        assert is_ok == case["expect_ok"], f"{case['id']}: line={case['line']!r} parsed={parsed!r}"
        if is_ok and "expect_segments" in case:
            assert parsed.verb == "timed_keys"
            got = [[k, s, d] for k, s, d in parsed.args["segments"]]
            assert got == case["expect_segments"], f"{case['id']}: got={got} want={case['expect_segments']}"


def test_python_plan_cases_match_contract_with_bidirectional_pending():
    data = _load_json("plan_cases.json")
    pending = _load_json("pending_python.json")
    m = data["mapping"]
    mapping = Mapping(m["shot_w"], m["shot_h"], m["display_x"], m["display_y"], m["display_w"], m["display_h"])
    tracker = PendingTracker(pending, {"plan_cases"}, "pending_python.json")

    for case in data["cases"]:
        tracker.record("plan_cases", case["id"], _evaluate_python_plan_case(case, mapping))
    tracker.assert_clean()


def test_client_state_cases_validate_real_wire_shapes_and_terminal_gate(monkeypatch):
    import brain_host

    data = _load_json("client_state_cases.json")
    pending = _load_json("pending_python.json")
    tracker = PendingTracker(pending, {"client_state_cases"}, "pending_python.json")

    for case in data["cases"]:
        state = case["client_state"]
        errs = list(CLIENT_STATE_VALIDATOR.iter_errors(state))
        assert not errs, f"{case['id']}: client_state violates freefall-protocol.v1.json: {errs}"

        with monkeypatch.context() as m:
            brain_host.as_brain_host(m, case["platform"])
            fake_session = SimpleNamespace(
                platform=case["platform"],
                state=state,
                cfg=Config(),
                confirmations=True,
                held=set(),
                typed_line="",
            )
            gate = WireGate(fake_session, None, direct=False)
            actual = gate._in_terminal_context()
        mismatch = (
            None
            if actual is case["expect_terminal_context"]
            else f"WireGate._in_terminal_context() expected {case['expect_terminal_context']}, got {actual}"
        )
        tracker.record("client_state_cases", case["id"], mismatch)
    tracker.assert_clean()


def test_readme_canonical_naming_and_default_mode_guard():
    pending = _load_json("pending_python.json")
    tracker = PendingTracker(pending, {"readme_guard"}, "pending_python.json")

    en = (ROOT / "README.md").read_text(encoding="utf-8")
    zh = (ROOT / "README.zh-CN.md").read_text(encoding="utf-8")
    combined = en + "\n" + zh

    legacy_hits = [ln.strip() for ln in combined.splitlines() if BANNED_LEGACY_NAME in ln.lower()]
    tracker.record(
        "readme_guard",
        "README-01/no-banned-legacy-product-identity",
        f"found {len(legacy_hits)} banned legacy name line(s) in README" if legacy_hits else None,
    )

    assert SPEC.get("x-default-mode") == "drive"
    bad_mode = (
        "defaults to silent **Background**" in en or "defaults to silent Background" in en or "默认后台静默执行" in zh
    )
    tracker.record(
        "readme_guard",
        "README-02/default-mode-matches-drive-spec",
        "README claims default silent Background mode, contradicting x-default-mode='drive'" if bad_mode else None,
    )
    tracker.assert_clean()


def _evaluate_python_keys_case(case: dict) -> str | None:
    inp = case["input"]
    if case["kind"] == "normalize":
        expected = case["expect_key"]
        actual = act_keys.normalize_key(inp)
        if actual != expected:
            return f"act_keys.normalize_key({inp!r}) expected {expected!r}, got {actual!r}"
        for verb in ("press", "hold", "release"):
            parsed = parse_line(f"{verb} {inp}")
            if isinstance(parsed, Command):
                if verb == "press":
                    keys = parsed.args.get("keys", [])
                    cmd_key = keys[0] if len(keys) == 1 else None
                else:
                    cmd_key = parsed.args.get("key")
            else:
                cmd_key = None
            if cmd_key != expected:
                return f"parse_line('{verb} {inp}') expected {expected!r}, got {cmd_key!r}"
        return None

    if case["kind"] == "combo":
        expected_combo = case["expect_combo"]
        actual_combo = act_keys.parse_combo(inp)
        if actual_combo != expected_combo:
            return f"act_keys.parse_combo({inp!r}) expected {expected_combo!r}, got {actual_combo!r}"
        parsed = parse_line(f"press {inp}")
        cmd_combo = parsed.args.get("keys") if isinstance(parsed, Command) and parsed.verb == "press" else None
        if cmd_combo != expected_combo:
            return f"parse_line('press {inp}') expected {expected_combo!r}, got {cmd_combo!r}"
        return None

    return f"unknown keys_cases kind {case['kind']!r}"


def test_python_act_keys_and_commands_match_keys_cases_with_bidirectional_pending(monkeypatch):
    data = _load_json("keys_cases.json")
    pending_python = _load_json("pending_python.json")
    assert len(data["cases"]) >= 20

    seen_ids: set[str] = set()
    for case in data["cases"]:
        cid = case["id"]
        assert cid not in seen_ids, f"duplicate keys_cases id {cid}"
        seen_ids.add(cid)
        assert case["kind"] in ("normalize", "combo")

    tracker = PendingTracker(pending_python, {"keys_cases_darwin", "keys_cases_win32"}, "pending_python.json")

    for host_platform, suite_name in (("darwin", "keys_cases_darwin"), ("win32", "keys_cases_win32")):
        with monkeypatch.context() as m:
            m.setattr(act_keys.sys, "platform", host_platform)
            for case in data["cases"]:
                tracker.record(suite_name, case["id"], _evaluate_python_keys_case(case))

    tracker.assert_clean()


def test_pending_files_have_strict_referential_integrity():
    keys_ids = {c["id"] for c in _load_json("keys_cases.json")["cases"]}
    suite_ids: dict[str, set[str]] = {
        "gate1_cases": {c["id"] for c in _load_json("gate1_cases.json")["cases"]},
        "arbiter_cases": {c["id"] for c in _load_json("arbiter_cases.json")["cases"]},
        "keys_cases": keys_ids,
        "keys_cases_darwin": keys_ids,
        "keys_cases_win32": keys_ids,
        "error_codes": {c["id"] for c in _load_json("error_codes.json")["rust_client_probes"]},
        "plan_cases": {c["id"] for c in _load_json("plan_cases.json")["cases"]},
        "ax_guard_cases": {c["id"] for c in _load_json("ax_guard_cases.json")["cases"]},
        "client_state_cases": {c["id"] for c in _load_json("client_state_cases.json")["cases"]},
        "budget_params": {
            "BUDGET-01/default-checkpoint-tokens-disabled",
            "BUDGET-02/default-checkpoint-seconds-disabled",
        },
        "readme_guard": {
            "README-01/no-banned-legacy-product-identity",
            "README-02/default-mode-matches-drive-spec",
        },
    }
    allowed_by_file = {
        "pending_python.json": {
            "keys_cases_darwin",
            "keys_cases_win32",
            "plan_cases",
            "client_state_cases",
            "budget_params",
            "readme_guard",
        },
        "pending_swift.json": {
            "gate1_cases",
            "arbiter_cases",
            "keys_cases",
            "plan_cases",
            "ax_guard_cases",
            "error_codes",
        },
        "pending_rust.json": {
            "gate1_cases",
            "arbiter_cases",
            "keys_cases",
            "error_codes",
            "plan_cases",
            "ax_guard_cases",
        },
    }

    for filename, allowed_suites in allowed_by_file.items():
        pending = _load_json(filename)
        assert isinstance(pending.get("about"), list) and pending["about"]
        seen_pairs: set[tuple[str, str]] = set()
        required_keys = {"suite", "id", "rule", "reason"}
        optional_keys = {"expected_error", "expected_actual"}
        for entry in pending["cases"]:
            assert required_keys <= set(entry) <= (required_keys | optional_keys), f"{filename}: bad keys in {entry}"
            for opt in optional_keys:
                if opt in entry:
                    assert isinstance(entry[opt], str) and entry[opt].strip(), (
                        f"{filename}: {opt} must be a non-empty string in {entry}"
                    )
            suite, cid = entry["suite"], entry["id"]
            assert suite in allowed_suites, f"{filename}: unexpected suite {suite}"
            assert (suite, cid) not in seen_pairs, f"{filename}: duplicate entry {(suite, cid)}"
            seen_pairs.add((suite, cid))
            assert cid in suite_ids[suite], f"{filename}: unknown case id {cid!r} in suite {suite}"
            assert isinstance(entry["rule"], str) and entry["rule"].startswith("R-")
            assert isinstance(entry["reason"], str) and len(entry["reason"]) >= 10


def test_pending_tracker_enforces_bidirectional_discipline_and_ghost_ids():
    synthetic = {
        "schema": 1,
        "about": ["synthetic unit test"],
        "cases": [
            {"suite": "keys_cases_win32", "id": "still_diverging", "rule": "R-CMD-09", "reason": "still pending"},
            {"suite": "keys_cases_win32", "id": "now_fixed", "rule": "R-CMD-09", "reason": "already fixed"},
            {"suite": "keys_cases_win32", "id": "ghost_case", "rule": "R-CMD-07", "reason": "never evaluated"},
        ],
    }
    tracker = PendingTracker(synthetic, {"keys_cases_win32"})
    tracker.record("keys_cases_win32", "aligned", None)
    tracker.record("keys_cases_win32", "still_diverging", "expected 'a', got 'b'")
    tracker.record("keys_cases_win32", "now_fixed", None)
    tracker.record("keys_cases_win32", "unlisted_bug", "unexpected None")

    assert tracker.unknown_keys() == [("keys_cases_win32", "ghost_case")]
    assert len(tracker.stale_pending) == 1 and "now_fixed" in tracker.stale_pending[0]
    assert len(tracker.unlisted_divergences) == 1 and "unlisted_bug" in tracker.unlisted_divergences[0]


def test_pending_tracker_binds_divergence_reasons_and_rejects_unrelated_exceptions():
    synthetic = {
        "schema": 1,
        "about": ["synthetic divergence-binding test"],
        "cases": [
            {
                "suite": "keys_cases_win32",
                "id": "expected_error_match",
                "rule": "R-CMD-09",
                "reason": "known win32 delete alias",
                "expected_error": "forwarddelete",
            },
            {
                "suite": "keys_cases_win32",
                "id": "expected_error_drift",
                "rule": "R-CMD-09",
                "reason": "known win32 delete alias",
                "expected_error": "forwarddelete",
            },
            {
                "suite": "keys_cases_win32",
                "id": "expected_actual_drift",
                "rule": "R-CMD-09",
                "reason": "known value drift",
                "expected_actual": "['control', 'forwarddelete']",
            },
            {
                "suite": "keys_cases_win32",
                "id": "blank_mismatch",
                "rule": "R-CMD-09",
                "reason": "blank mismatch must fail",
            },
            {
                "suite": "keys_cases_win32",
                "id": "swallowed_keyerror",
                "rule": "R-CMD-09",
                "reason": "unrelated runtime exception must not be swallowed",
            },
            {
                "suite": "keys_cases_win32",
                "id": "expected_error_does_not_mask_keyerror",
                "rule": "R-CMD-09",
                "reason": "expected_error substring must not mask KeyError",
                "expected_error": "forwarddelete",
            },
            {
                "suite": "keys_cases_win32",
                "id": "both_expected_fields_checked",
                "rule": "R-CMD-09",
                "reason": "both expected_error and expected_actual must be enforced independently",
                "expected_error": "forwarddelete",
                "expected_actual": "['control', 'forwarddelete']",
            },
        ],
    }
    tracker = PendingTracker(synthetic, {"keys_cases_win32"})
    tracker.record(
        "keys_cases_win32",
        "expected_error_match",
        "act_keys.normalize_key('delete') expected 'delete', got 'forwarddelete'",
    )
    tracker.record(
        "keys_cases_win32",
        "expected_error_drift",
        "act_keys.normalize_key('delete') expected 'delete', got 'space'",
    )
    tracker.record(
        "keys_cases_win32",
        "expected_actual_drift",
        "act_keys.parse_combo('ctrl+delete') expected ['control', 'delete'], got None",
    )
    tracker.record("keys_cases_win32", "blank_mismatch", "   ")
    tracker.record("keys_cases_win32", "swallowed_keyerror", "KeyError: 'unexpected_key'")
    tracker.record("keys_cases_win32", "expected_error_does_not_mask_keyerror", "KeyError: 'forwarddelete'")
    tracker.record(
        "keys_cases_win32",
        "both_expected_fields_checked",
        "act_keys.parse_combo('ctrl+delete') got 'forwarddelete' instead of list",
    )

    assert not tracker.unknown_keys()
    assert not tracker.stale_pending
    assert not tracker.unlisted_divergences
    assert ("keys_cases_win32", "expected_error_match") in tracker.recorded_divergences
    joined = "\n".join(tracker.mismatched_pending)
    assert len(tracker.mismatched_pending) == 6, tracker.mismatched_pending
    assert "expected_error_drift" in joined
    assert "expected_actual_drift" in joined
    assert "blank_mismatch" in joined
    assert "swallowed_keyerror" in joined
    assert "expected_error_does_not_mask_keyerror" in joined
    assert "both_expected_fields_checked" in joined

    # Empty pending list (0 entries, post-PR 3-B state) passes cleanly.
    empty_tracker = PendingTracker({"schema": 1, "about": ["empty"], "cases": []}, {"keys_cases_win32"})
    empty_tracker.record("keys_cases_win32", "aligned_case", None)
    empty_tracker.assert_clean()


def test_structured_error_feedback_contract_and_no_macos_prose_rewriting():
    """CAP-UX-02 / A8: Brain emits structured Error/LiveState fields; macOS retires prose-substring rewriting."""
    from freefall.server.session import (
        Session,
        classify_error_category,
        classify_live_error,
        is_non_terminal_error_code,
    )

    fb = _load_json("error_feedback_cases.json")
    spec_cats = set(SPEC["$defs"]["Error"]["properties"]["category"]["enum"])
    assert set(fb["categories"]) == spec_cats
    err_validator = Draft202012Validator({"$defs": SPEC["$defs"], "$ref": "#/$defs/Error"})

    seen_ids: set[str] = set()
    for case in fb["cases"]:
        cid = case["id"]
        assert cid not in seen_ids, f"duplicate error_feedback_cases id {cid}"
        seen_ids.add(cid)
        ev = case["event"]
        errs = list(err_validator.iter_errors(ev))
        assert not errs, f"{cid}: invalid Error fixture: {errs}"
        if ev.get("terminal") is None:
            assert is_non_terminal_error_code(ev["code"]) is (not case["expect_show"] and not case["expect_buffer"]), (
                cid
            )

    # Brain helper categorizes errors structurally across languages/codes.
    assert classify_error_category("insufficient_credits", "") == "credits"
    assert classify_error_category("auth_expired", "") == "auth"
    assert classify_error_category("missing_key", "") == "config"
    assert classify_error_category("accessibility", "") == "permission"
    assert classify_error_category("screen_unavailable", "") == "permission"
    assert classify_error_category("audio", "") == "voice"
    assert classify_error_category("timeout", "") == "network"
    assert classify_error_category("task", "HTTP 402 payment required") == "credits"
    assert classify_error_category("task", "HTTP 401 unauthorized") == "auth"
    assert classify_error_category("task", "千问 API 密钥无效或已过期，请检查密钥设置。") == "auth"
    assert classify_error_category("task", "所选千问实时模型不存在或未开通，请检查模型名称。") == "config"
    assert classify_error_category("task", "所选千问实时模型不可用，请检查模型配置。") == "config"
    assert classify_live_error("所选千问实时模型不存在或未开通，请检查模型名称。") == ("invalid_model", "config")
    assert classify_error_category("audio", "锐识积分不足，请充值后重试。") == "credits"
    assert classify_error_category("audio", "锐识登录已过期，请重新登录。") == "auth"
    assert classify_error_category("audio", "锐识账号暂无语音权限，请检查账号状态。") == "auth"
    assert classify_error_category("audio", "语音服务鉴权失败（HTTP 401），请检查密钥。") == "auth"
    assert classify_error_category("audio", "No speech heard") == "voice"
    assert classify_error_category("task", "Worker pid 44000 crashed") == "task"
    assert classify_live_error("Worker pid 44000 disconnected") == ("live_error", "network")
    assert classify_error_category("stopped", "Task stopped: command failed or denied") == "task"

    # Brain helper classifies real fatal & transient live.state startup/disconnect errors structurally.
    assert classify_live_error("WebSocket close 4402") == ("insufficient_credits", "credits")
    assert classify_live_error("Seed-Realtime connection refused (HTTP 402)") == ("insufficient_credits", "credits")
    assert classify_live_error("WebSocket close 4403") == ("forbidden", "auth")
    assert classify_live_error("HTTP 403 Forbidden") == ("forbidden", "auth")
    assert classify_live_error("请确认锐识账号已开通千问实时语音。") == ("forbidden", "auth")
    assert classify_live_error("锐识实时语音未开通") == ("forbidden", "auth")
    assert classify_live_error("当前千问 API 密钥无权访问所选实时模型，请检查模型权限。") == ("forbidden", "auth")
    assert classify_live_error("千问 API 密钥无效或已过期，请检查密钥设置。") == ("auth_expired", "auth")
    assert classify_live_error("no Qwen API key (set DASHSCOPE_API_KEY)") == ("missing_key", "config")
    assert classify_live_error("所选千问实时模型不可用，请检查模型配置。") == ("invalid_model", "config")
    assert classify_live_error("千问实时请求参数无效，请检查模型配置。") == ("invalid_model", "config")
    assert classify_live_error("InvalidApiKey") == ("auth_expired", "auth")
    assert classify_live_error("Arrearage") == ("insufficient_credits", "credits")
    assert classify_live_error("DataInspectionFailed") == ("content_filter", "safety")
    assert classify_live_error("WebSocket close 4422") == ("content_filter", "safety")
    assert classify_live_error("WebSocket close 4429") == ("rate_limited", "network")
    assert classify_live_error("锐识实时连接过多，请关闭其他监听后重试。") == ("rate_limited", "network")
    assert classify_live_error("千问实时请求过于频繁或并发超限，请稍后重试。") == ("rate_limited", "network")
    assert classify_live_error("another_stardive: only the app that started it") == ("another_stardive", "auth")
    assert classify_live_error("realtime_timeout") == ("realtime_timeout", "network")
    assert classify_live_error("live session closed") == ("live_closed", "network")

    # Live Session.emit enriches error and live.state frames and sanitizes None/invalid values.
    sent: list[dict] = []

    class _CaptureWS:
        async def send(self, raw):
            sent.append(json.loads(raw))

    async def _exercise():
        s = Session(Config(provider="fake:demo", decider="fake", stt="off"), _CaptureWS())
        await s.emit("error", code="task", message="Something failed")
        await s.emit("error", code="step_failed", message="Retrying")
        await s.emit("error", code="insufficient_credits", message="out of credits", task_id=9)
        await s.emit("live.state", on=False, provider="raixis-realtime:qwen", error="WebSocket close 4402")
        await s.emit("error", code="task", message="Sanitize None", terminal=None, task_id=None, category="bogus")
        await s.emit(
            "live.state",
            on=False,
            provider="raixis-realtime:qwen",
            error="HTTP 403 Forbidden",
            error_code=None,
            error_category="bogus",
        )

    asyncio.run(_exercise())
    assert len(sent) == 6
    assert sent[0]["data"]["terminal"] is True and sent[0]["data"]["category"] == "task"
    assert sent[1]["data"]["terminal"] is False and sent[1]["data"]["category"] == "task"
    assert sent[2]["data"]["terminal"] is True and sent[2]["data"]["category"] == "credits"
    assert sent[2]["data"]["task_id"] == 9
    assert sent[3]["data"]["error_code"] == "insufficient_credits"
    assert sent[3]["data"]["error_category"] == "credits"
    assert sent[4]["data"]["terminal"] is True and sent[4]["data"]["category"] == "task"
    assert "task_id" not in sent[4]["data"]
    assert sent[5]["data"]["error_code"] == "forbidden"
    assert sent[5]["data"]["error_category"] == "auth"
    spec_validator = Draft202012Validator(SPEC)
    for frame in sent:
        assert not list(spec_validator.iter_errors(frame)), frame

    # macOS retires prose-substring rewriting helpers (symmetric with Windows retiring classifyProblem/friendly_problem).
    companion_swift = (ROOT / "app/Sources/FreefallCore/CompanionNotice.swift").read_text(encoding="utf-8")
    app_state_swift = (ROOT / "app/Sources/FreefallApp/AppState.swift").read_text(encoding="utf-8")
    assert "func taskFeedback(" not in companion_swift, "CompanionNotice.taskFeedback must be retired (A8)"
    assert "func localizeLiveError(" not in app_state_swift, "AppState.localizeLiveError must be retired (A8)"


def test_live_temporary_ink_uses_only_existing_overlay_events():
    fixture = _load_json("live_ink_cases.json")
    validator = Draft202012Validator(SPEC)
    label, clear = fixture["events"]
    assert [e["data"]["shape"] for e in (label, clear)] == fixture["interrupted_after_label"]
    for event in (label, clear):
        assert event["type"] == "ink.draw"
        validator.validate(event)
    assert label["data"]["shape"] == "text"
    assert label["data"]["coord_space"] == "norm_1000"
    assert label["data"]["ttl_ms"] > 0
    assert clear["data"] == {"shape": "clear", "params": {}}


def test_cap_ux_06_no_unilateral_pointer_vfx_contract():
    """CAP-UX-06 / R-PROD-20: neither platform unilaterally enables animated action-execution pointer VFX."""
    matrix = json.loads((CONTRACT_DIR / "parity_matrix.json").read_text(encoding="utf-8"))
    by_id = {cap["id"]: cap for cap in matrix["capabilities"]}
    assert "CAP-UX-06" in by_id, "parity_matrix.json must register CAP-UX-06 (R-PROD-20)"
    cap = by_id["CAP-UX-06"]
    assert cap["area"] == "ux"
    assert cap["rule"] == "R-PROD-20"
    assert cap["macos"]["status"] == "implemented"
    assert cap["windows"]["status"] == "implemented"
    doc = (ROOT / "docs/design/client-contract.md").read_text(encoding="utf-8")
    assert "R-PROD-20" in doc
    session_host = (ROOT / "clients/windows-app/src-tauri/src/session_host.rs").read_text(encoding="utf-8")
    assert "fn pointer_visual_for_request(_req: &Value) -> bool {\n    false\n}" in session_host


def test_open_resolution_fixture_and_cap_open_and_prim04_contract_coverage():
    """CAP-OPEN-01 & CAP-PRIM-04: validate open_resolution.json, parity_matrix entries, and Contract-as-You-Build rules."""
    from freefall.open_links import instant_link, link_error

    # Windows drive-letter paths pass through link_error and instant_link without open_scheme_refused,
    # while true unknown single-letter schemes without slash/backslash remain refused.
    assert link_error(r"C:\Fixtures\Demo\Desktop") is None
    assert link_error("D:/Projects") is None
    assert instant_link(r"C:\Fixtures\Demo\Desktop") is None
    assert (link_error("x:foo") or "").startswith("open_scheme_refused")

    fixture = _load_json("open_resolution.json")
    assert isinstance(fixture.get("description"), str) and len(fixture["description"]) >= 20

    # 1. URL validation cases must match Python brain open_links.link_error 1:1.
    url_cases = fixture["url_cases"]
    assert len(url_cases) >= 8
    seen_ids: set[str] = set()
    for case in url_cases:
        cid = case["id"]
        assert cid not in seen_ids, f"duplicate open_resolution id {cid}"
        seen_ids.add(cid)
        assert isinstance(case["rule"], str) and case["rule"].startswith("R-OPEN-")
        raw = case["input"]
        expect = case["expect"]
        assert expect in ("url", "draft", "error", "not_url"), cid
        err = link_error(raw)
        if expect == "error":
            assert err is not None, f"{cid}: expected link_error for {raw!r}"
            got_code = err.split(":", 1)[0].strip()
            assert got_code == case["expect_error"], f"{cid}: expected {case['expect_error']}, got {got_code}"
        else:
            assert err is None, f"{cid}: unexpected link_error for {raw!r}: {err}"
            if expect in ("url", "draft"):
                assert raw.lower().startswith(f"{case['expect_scheme']}:"), cid

    # 2. Folder resolution cases schema check.
    folder_cases = fixture["folder_cases"]
    assert len(folder_cases) >= 10
    for case in folder_cases:
        cid = case["id"]
        assert cid not in seen_ids, f"duplicate open_resolution id {cid}"
        seen_ids.add(cid)
        assert isinstance(case["rule"], str) and case["rule"].startswith("R-OPEN-")
        assert isinstance(case["input"], str) and case["input"]
        assert case["expect_subpath"] is None or isinstance(case["expect_subpath"], str), cid

    # 2b. System default-browser queries schema check (CAP-OPEN-01 symmetric across macOS & Windows).
    browser_queries = fixture["default_browser_queries"]
    assert len(browser_queries) >= 7
    positive_browser_queries = set()
    for case in browser_queries:
        cid = case["id"]
        assert cid not in seen_ids, f"duplicate open_resolution id {cid}"
        seen_ids.add(cid)
        assert isinstance(case["rule"], str) and case["rule"].startswith("R-OPEN-")
        assert isinstance(case["query"], str) and case["query"].strip()
        assert isinstance(case["expect_is_default_browser"], bool), cid
        if case["expect_is_default_browser"]:
            positive_browser_queries.add(case["query"].strip().lower())
    assert positive_browser_queries == {"浏览器", "browser", "默认浏览器", "系统默认浏览器", "default browser"}

    # 3. App multi-ID matching cases schema check.
    app_cases = fixture["app_cases"]
    assert len(app_cases) >= 7
    for case in app_cases:
        cid = case["id"]
        assert cid not in seen_ids, f"duplicate open_resolution id {cid}"
        seen_ids.add(cid)
        assert isinstance(case["rule"], str) and case["rule"].startswith("R-OPEN-")
        assert isinstance(case["query"], str) and case["query"]
        assert case["expect_outcome"] in ("found", "ambiguous", "not_found"), cid
        catalog = case["catalog"]
        assert isinstance(catalog, list) and catalog, cid
        entry_ids = {e["id"] for e in catalog}
        assert len(entry_ids) == len(catalog), f"{cid}: duplicate catalog entry id"
        if case["expect_outcome"] == "found":
            assert case["expect_winner_id"] in entry_ids, cid
        else:
            assert case["expect_winner_id"] is None, cid

    # 4. parity_matrix.json must register CAP-OPEN-01 and CAP-PRIM-04 as implemented on both macOS and Windows.
    matrix = _load_json("parity_matrix.json")
    caps_by_id = {c["id"]: c for c in matrix["capabilities"]}
    for cap_id in ("CAP-OPEN-01", "CAP-PRIM-04"):
        assert cap_id in caps_by_id, f"parity_matrix.json missing {cap_id}"
        cap = caps_by_id[cap_id]
        for side in ("macos", "windows"):
            assert cap[side]["status"] == "implemented", f"{cap_id}.{side} must be implemented"
            assert cap[side].get("code"), f"{cap_id}.{side} must list code paths"
            assert cap[side].get("tests"), f"{cap_id}.{side} must list test paths"

    # 5. Contract-as-You-Build develop-time discipline must be present across all AI entrypoint docs.
    for rel in ("AGENTS.md", "CLAUDE.md", ".github/pull_request_template.md", "docs/design/client-contract.md"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "Contract-as-You-Build" in text, f"{rel} must document Contract-as-You-Build develop-time rule"
    doc_text = (ROOT / DOC_REL).read_text(encoding="utf-8")
    for required_token in ("CAP-OPEN-01", "CAP-PRIM-04", "open_resolution.json", "MAPVK_VK_TO_VSC"):
        assert required_token in doc_text, f"{DOC_REL} missing required contract section/token {required_token!r}"


def test_cap_vision_01_aligned_cruise_contract_and_tile_grid_fixture():
    """CAP-VISION-01 / R-TIME-11: macOS & Windows StarDive 32x32-aligned cruise sizing parity."""
    from freefall.stardive.vision import (
        CRUISE_TOKEN_BUDGET,
        TILE_SIZE,
        compute_tile_dimensions,
        same_tiled_surface,
    )
    from freefall.types import Frame

    fixture_path = ROOT / "tests/fixtures/tile_grid_parity.json"
    assert fixture_path.is_file(), "missing shared tests/fixtures/tile_grid_parity.json"
    cases = json.loads(fixture_path.read_text(encoding="utf-8"))
    assert len(cases) >= 25
    for case in cases:
        w, h, _ = compute_tile_dimensions(
            int(case["widthPt"] * case["scale"]),
            int(case["heightPt"] * case["scale"]),
            budget_tokens=CRUISE_TOKEN_BUDGET,
            tile_size=TILE_SIZE,
        )
        assert (w, h) == (case["width"], case["height"]), case
        # Idempotency required for Brain passthrough_jpeg zero-reencode fast path
        # (holds for every real display above the 0.41x tiny-surface lift floor).
        if w * h >= int(CRUISE_TOKEN_BUDGET * (TILE_SIZE**2) * (0.41**2)):
            assert compute_tile_dimensions(w, h, budget_tokens=CRUISE_TOKEN_BUDGET, tile_size=TILE_SIZE)[:2] == (w, h)

    # 4K / 2K / 1080p StarDive cruise (1152x640) must match rounded inspect frames in same_tiled_surface.
    for phys_w, phys_h, exp_cruise, exp_inspect in (
        (3840, 2160, (1152, 640), (2048, 1152)),
        (2560, 1440, (1152, 640), (2048, 1152)),
        (1920, 1080, (1152, 640), (1920, 1080)),
        (3440, 1440, (1312, 544), (2048, 857)),
        (2160, 3840, (640, 1152), (1152, 2048)),
    ):
        assert compute_tile_dimensions(phys_w, phys_h)[:2] == exp_cruise
        f_cruise = Frame(b"c", *exp_cruise, 0.0, meta={"meta_received": True, "display": 1, "scale": 1.0})
        f_inspect = Frame(b"i", *exp_inspect, 0.0, meta={"meta_received": True, "display": 1, "scale": 1.0})
        assert same_tiled_surface(f_cruise, f_inspect)
        assert same_tiled_surface(f_inspect, f_cruise)

    # parity_matrix.json must register CAP-VISION-01 as implemented on both macOS and Windows.
    matrix = _load_json("parity_matrix.json")
    caps_by_id = {cap["id"]: cap for cap in matrix["capabilities"]}
    assert "CAP-VISION-01" in caps_by_id, "parity_matrix.json missing CAP-VISION-01"
    cap = caps_by_id["CAP-VISION-01"]
    assert cap["rule"] == "R-TIME-11"
    assert cap["macos"]["status"] == "implemented"
    assert cap["windows"]["status"] == "implemented"

    # client-contract.md must document R-TIME-11 and tile_grid_parity.json.
    doc = (ROOT / "docs/design/client-contract.md").read_text(encoding="utf-8")
    for token in ("R-TIME-11", "CAP-VISION-01", "tile_grid_parity.json", "passthrough_jpeg"):
        assert token in doc, f"docs/design/client-contract.md missing {token}"


def test_cap_quit_01_self_quit_contract_and_parity():
    """CAP-QUIT-01 / R-QUIT-01: validate self_quit_cases.json, wire schema, owner gate, and dual-OS parity."""
    from freefall.server.app_quit import APP_QUIT_REASON_USER, CAP_APP_QUIT, can_quit_self
    from jsonschema import Draft202012Validator

    fixture = _load_json("self_quit_cases.json")
    assert fixture.get("schema") == 1
    assert isinstance(fixture.get("description"), str) and len(fixture["description"]) >= 20

    app_quit_schema = {
        "$defs": SPEC["$defs"],
        "$ref": "#/$defs/AppQuit",
    }
    validator = Draft202012Validator(app_quit_schema)

    seen_ids: set[str] = set()
    for case in fixture["wire_cases"]:
        cid = case["id"]
        assert cid not in seen_ids, f"duplicate self_quit_cases id {cid}"
        seen_ids.add(cid)
        assert case["rule"] == "R-QUIT-01"
        errs = list(validator.iter_errors(case["data"]))
        assert (not errs) is case["expect_valid"], f"{cid}: schema errors={errs}"

    for case in fixture["capability_cases"]:
        cid = case["id"]
        assert cid not in seen_ids, f"duplicate self_quit_cases id {cid}"
        seen_ids.add(cid)
        assert case["rule"] == "R-QUIT-01"
        tok = "   " if case.get("blank_owner_token") else ("tok" if case["has_owner_token"] else None)
        caps = {CAP_APP_QUIT} if (case["allows_app_quit"] and tok and tok.strip()) else set()
        sess = SimpleNamespace(
            _closed=False,
            local=False,
            ws=object(),
            owner=bool(tok and tok.strip()),
            owner_proof=tok,
            capabilities=caps,
        )
        assert can_quit_self(sess) is case["expect_advertised"], cid

    # Direct fail-closed check: even if a spoofed session claims owner=True and app.quit,
    # a missing, empty, or whitespace-only owner_proof must never pass can_quit_self.
    for bad_proof in (None, "", "   ", "\t\n"):
        spoofed = SimpleNamespace(
            _closed=False,
            local=False,
            ws=object(),
            owner=True,
            owner_proof=bad_proof,
            capabilities={CAP_APP_QUIT},
        )
        assert can_quit_self(spoofed) is False, f"spoofed blank proof {bad_proof!r} must fail closed"

    gate_cases = fixture["client_gate_cases"]
    assert len(gate_cases) >= 8
    for case in gate_cases:
        cid = case["id"]
        assert cid not in seen_ids, f"duplicate self_quit_cases id {cid}"
        seen_ids.add(cid)
        assert case["rule"] == "R-QUIT-01"
        assert isinstance(case["expect_accept"], bool)
        assert case["expect_nack_sent"] is False
        assert not list(validator.iter_errors(case["data"])), cid

    assert APP_QUIT_REASON_USER == "user_request"
    assert CAP_APP_QUIT in SPEC.get("x-capabilities", {})

    # parity_matrix.json must register CAP-QUIT-01 as implemented on both macOS and Windows (0 pending).
    matrix = _load_json("parity_matrix.json")
    caps_by_id = {cap["id"]: cap for cap in matrix["capabilities"]}
    assert "CAP-QUIT-01" in caps_by_id, "parity_matrix.json missing CAP-QUIT-01"
    cap = caps_by_id["CAP-QUIT-01"]
    assert cap["rule"] == "R-QUIT-01"
    assert cap["macos"]["status"] == "implemented"
    assert cap["windows"]["status"] == "implemented"
    for win_code in ("clients/windows-app/src-tauri/src/answer.rs", "clients/windows-app/ui/app.js"):
        assert win_code in cap["windows"]["code"], f"CAP-QUIT-01 windows.code missing {win_code}"
    for win_test in ("clients/windows-app/tests/compose.cjs", "clients/windows-app/tests/gateway_live.cjs"):
        assert win_test in cap["windows"]["tests"], f"CAP-QUIT-01 windows.tests missing {win_test}"

    # client-contract.md & check_contract_guard.py must document and protect R-QUIT-01 / app_quit.py.
    doc = (ROOT / "docs/design/client-contract.md").read_text(encoding="utf-8")
    for token in (
        "R-QUIT-01",
        "CAP-QUIT-01",
        "self_quit_cases.json",
        "app.quit",
        "600 ms",
        "450 ms",
        "reset_gate()",
        "is_self_quit_intent",
    ):
        assert token in doc, f"docs/design/client-contract.md missing {token}"
    guard_src = (ROOT / "scripts/ci/check_contract_guard.py").read_text(encoding="utf-8")
    assert '"src/freefall/server/app_quit.py"' in guard_src


def _strip_swift_comments(source: str) -> str:
    """Strip Swift `//` and `/* ... */` comments outside double-quoted string literals."""
    out: list[str] = []
    i = 0
    n = len(source)
    in_str = False
    escaped = False
    while i < n:
        ch = source[i]
        if in_str:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            i += 2
            while i < n and source[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and source[i + 1] == "*":
            depth = 1
            i += 2
            while i < n and depth > 0:
                if source[i] == "/" and i + 1 < n and source[i + 1] == "*":
                    depth += 1
                    i += 2
                elif source[i] == "*" and i + 1 < n and source[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _extract_swift_bracket_block(source: str, decl_pattern: str) -> str:
    """Return the substring strictly inside the balanced `[...]` literal after `decl_pattern`."""
    m = re.search(decl_pattern, source)
    assert m is not None, f"Swift declaration not found: {decl_pattern}"
    start = source.find("[", m.end() - 1)
    assert start != -1, f"opening '[' not found for {decl_pattern}"
    depth = 0
    in_str = False
    escaped = False
    for idx in range(start, len(source)):
        ch = source[idx]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
            continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return source[start + 1 : idx]
    raise AssertionError(f"unterminated Swift bracket literal for {decl_pattern}")


def _extract_swift_string_set(source: str, let_name: str) -> set[str]:
    block = _extract_swift_bracket_block(source, rf"\blet\s+{re.escape(let_name)}\s*:\s*Set<String>\s*=\s*\[")
    items = re.findall(r'"([^"]+)"', block)
    assert items, f"no string literals found in Swift Set<String> {let_name}"
    return set(items)


def _extract_swift_enum_map(source: str, let_name: str) -> dict[str, set[str]]:
    outer = _extract_swift_bracket_block(source, rf"\blet\s+{re.escape(let_name)}\s*:\s*\[String:\s*Set<String>\]\s*=\s*\[")
    out: dict[str, set[str]] = {}
    pos = 0
    key_re = re.compile(r'"([^"]+)"\s*:\s*\[')
    while True:
        m = key_re.search(outer, pos)
        if m is None:
            break
        key = m.group(1)
        bracket_start = m.end() - 1
        depth = 0
        in_str = False
        escaped = False
        end_idx = -1
        for idx in range(bracket_start, len(outer)):
            ch = outer[idx]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    end_idx = idx
                    break
        assert end_idx != -1, f"unterminated Swift enum array for {let_name}[{key!r}]"
        vals = set(re.findall(r'"([^"]+)"', outer[bracket_start + 1 : end_idx]))
        assert vals, f"empty Swift enum set for {let_name}[{key!r}]"
        assert key not in out, f"duplicate key {key!r} in {let_name}"
        out[key] = vals
        pos = end_idx + 1
    assert out, f"no enum entries parsed from Swift map {let_name}"
    return out


def test_agent_trace_allowlists_match_swift_diagnostic_report():
    """CAP-PRIM-04 / §3.4: Python agent_trace.py and Swift DiagnosticReport.swift allowlists must stay 1:1 identical."""
    from freefall import agent_trace

    swift_path = ROOT / "app/Sources/FreefallCore/DiagnosticReport.swift"
    swift_src = _strip_swift_comments(swift_path.read_text(encoding="utf-8"))

    swift_enums = _extract_swift_enum_map(swift_src, "agentTraceEnumValues")
    swift_caps = _extract_swift_string_set(swift_src, "agentTraceCaps")
    swift_verbs = _extract_swift_string_set(swift_src, "agentTraceVerbs")
    swift_receipts = _extract_swift_string_set(swift_src, "agentTraceReceipts")
    swift_errors = _extract_swift_string_set(swift_src, "agentTraceErrors")
    swift_int_keys = _extract_swift_string_set(swift_src, "agentTraceIntKeys")
    swift_connection_ms = _extract_swift_string_set(swift_src, "connectionDurations")

    # Only count unions chained to agentTraceAllKeys, regardless of their order.
    all_keys = re.search(
        r"\blet\s+agentTraceAllKeys\s*:\s*Set<String>\s*=\s*Set\(\s*agentTraceEnumValues\.keys\s*\)"
        r"((?:\s*\.union\(\s*(?:\w+|\[[^\]]*\])\s*\))+)(?!\s*\.)",
        swift_src,
    )
    assert all_keys, "missing or unsupported Swift agentTraceAllKeys initializer"
    named_sets = set(re.findall(r"\.union\(\s*(\w+)\s*\)", all_keys[1]))
    assert named_sets == {"agentTraceIntKeys", "connectionDurations"}
    swift_extra_keys = set(re.findall(r'"([^"]+)"', all_keys[1]))
    swift_general_keys = set(swift_enums) | swift_int_keys | swift_extra_keys
    assert swift_connection_ms == set(agent_trace._CONNECTION_MS), (
        f"connection duration drift: python_only={set(agent_trace._CONNECTION_MS) - swift_connection_ms}, "
        f"swift_only={swift_connection_ms - set(agent_trace._CONNECTION_MS)}"
    )
    assert swift_connection_ms.isdisjoint(swift_general_keys)
    swift_all_keys = swift_general_keys | swift_connection_ms

    # Explicit 1:1 assertions for required diagnostic trace allowlists.
    assert swift_enums["inspect_src"] == set(agent_trace.INSPECT_SOURCES), (
        f"inspect_src drift: python_only={set(agent_trace.INSPECT_SOURCES) - swift_enums['inspect_src']}, "
        f"swift_only={swift_enums['inspect_src'] - set(agent_trace.INSPECT_SOURCES)}"
    )
    assert {"pre_click_roi", "sticky_roi", "roi_coord_echo", "done_hires_verify", "watchdog"} <= swift_enums[
        "inspect_src"
    ]

    assert swift_enums["cancel_why"] == set(agent_trace.CANCEL_REASONS), (
        f"cancel_why drift: python_only={set(agent_trace.CANCEL_REASONS) - swift_enums['cancel_why']}, "
        f"swift_only={swift_enums['cancel_why'] - set(agent_trace.CANCEL_REASONS)}"
    )

    assert swift_caps == set(agent_trace.CAPS), (
        f"caps drift: python_only={set(agent_trace.CAPS) - swift_caps}, swift_only={swift_caps - set(agent_trace.CAPS)}"
    )
    assert "timed_keys" in swift_caps

    assert swift_verbs == set(agent_trace.VERBS), (
        f"verbs drift: python_only={set(agent_trace.VERBS) - swift_verbs}, "
        f"swift_only={swift_verbs - set(agent_trace.VERBS)}"
    )
    assert {"combo", "timed_keys", "hold_key", "release_key", "hold", "release"} <= swift_verbs

    assert swift_receipts == set(agent_trace.RECEIPTS), (
        f"receipts drift: python_only={set(agent_trace.RECEIPTS) - swift_receipts}, "
        f"swift_only={swift_receipts - set(agent_trace.RECEIPTS)}"
    )
    assert {
        "done_needs_hires_verify",
        "hollow_done_retry",
        "user_utterance_echo_in_type",
        "combo_dispatched",
        "combo_aborted",
        "combo_aborted_unknown",
        "empty_combo",
        "timed_keys_unsupported",
        "mode_unavailable",
        "combo_rejected",
    } <= swift_receipts

    assert {"barge_abs", "barge_abt", "barge_coa", "idle_ff"} <= swift_int_keys
    assert "idle_ff" in agent_trace._INT_KEYS
    assert swift_int_keys == set(agent_trace._INT_KEYS), (
        f"int keys drift: python_only={set(agent_trace._INT_KEYS) - swift_int_keys}, "
        f"swift_only={swift_int_keys - set(agent_trace._INT_KEYS)}"
    )

    # Confirmations fact line parity across macOS DiagnosticReport + AppState+Report and Windows bridge.py.
    app_report_src = _strip_swift_comments(
        (ROOT / "app/Sources/FreefallApp/AppState+Report.swift").read_text(encoding="utf-8")
    )
    win_bridge_src = (ROOT / "clients/windows-app/bridge.py").read_text(encoding="utf-8")
    assert 'Confirmations: \\(onOff(confirmations))' in swift_src
    assert "confirmations: confirmRisky" in app_report_src
    assert "confirm_risky:" in win_bridge_src

    # Full closed-set parity across all remaining enum keys, error codes, and allowed top-level keys.
    assert set(swift_enums.keys()) == set(agent_trace._ENUM_KEYS.keys()), (
        f"enum key set drift: python_only={set(agent_trace._ENUM_KEYS) - set(swift_enums)}, "
        f"swift_only={set(swift_enums) - set(agent_trace._ENUM_KEYS)}"
    )
    for key, py_values in agent_trace._ENUM_KEYS.items():
        assert swift_enums[key] == set(py_values), (
            f"enum {key!r} drift: python_only={set(py_values) - swift_enums[key]}, "
            f"swift_only={swift_enums[key] - set(py_values)}"
        )

    assert swift_errors == set(agent_trace.ERROR_CODES), (
        f"error codes drift: python_only={set(agent_trace.ERROR_CODES) - swift_errors}, "
        f"swift_only={swift_errors - set(agent_trace.ERROR_CODES)}"
    )
    assert swift_all_keys == set(agent_trace.ALLOWED_KEYS), (
        f"allowed key set drift: python_only={set(agent_trace.ALLOWED_KEYS) - swift_all_keys}, "
        f"swift_only={swift_all_keys - set(agent_trace.ALLOWED_KEYS)}"
    )


def _extract_swift_static_int(source: str, let_name: str) -> int:
    matches = re.findall(
        rf"\b(?:(?:public|internal|private|fileprivate)\s+)?static\s+let\s+{re.escape(let_name)}\s*(?::\s*Int\s*)?=\s*([0-9][0-9_]*)\b",
        source,
    )
    assert len(matches) == 1, f"expected single static int declaration for {let_name}, found {matches!r}"
    return int(matches[0].replace("_", ""))


def test_diagnostic_report_budget_constants_match_swift():
    """CAP-PRIM-04 / §3.4: Swift DiagnosticReport and Python agent_trace budget constants must stay 1:1 identical."""
    from freefall import agent_trace

    swift_path = ROOT / "app/Sources/FreefallCore/DiagnosticReport.swift"
    swift_src = _strip_swift_comments(swift_path.read_text(encoding="utf-8"))

    swift_max_report_chars = _extract_swift_static_int(swift_src, "maxReportChars")
    swift_log_lines = _extract_swift_static_int(swift_src, "logLines")
    swift_line_limit = _extract_swift_static_int(swift_src, "lineLimit")

    assert swift_max_report_chars == agent_trace.DEFAULT_REPORT_CHAR_BUDGET, (
        f"DiagnosticReport.maxReportChars ({swift_max_report_chars}) != "
        f"agent_trace.DEFAULT_REPORT_CHAR_BUDGET ({agent_trace.DEFAULT_REPORT_CHAR_BUDGET})"
    )
    assert swift_log_lines == agent_trace.DEFAULT_LOG_LIMIT, (
        f"DiagnosticReport.logLines ({swift_log_lines}) != "
        f"agent_trace.DEFAULT_LOG_LIMIT ({agent_trace.DEFAULT_LOG_LIMIT})"
    )
    assert swift_line_limit == agent_trace.DEFAULT_LINE_LIMIT, (
        f"DiagnosticReport.lineLimit ({swift_line_limit}) != "
        f"agent_trace.DEFAULT_LINE_LIMIT ({agent_trace.DEFAULT_LINE_LIMIT})"
    )


def test_python_gate4_matches_shared_ax_guard_cases_and_live_tipping_policy():
    """CAP-SAFE-02 / R-G4-01..02: Python action_approval & payment_risky must match shared ax_guard_cases.json
    (AXG-01..35 including card_context) and stay aligned with macOS Swift LocalAXGuard and Windows Rust ax_guard."""
    from freefall.decide.local import has_live_gift_intent, payment_risky, risky
    from freefall.server.action_approval import (
        is_live_room_context,
        is_spend_intent,
        sensitive,
        sensitive_control,
        sensitive_intent,
    )
    from freefall.stardive.context import DEFAULT_SYSTEM_PROMPT

    ax_cases = _load_json("ax_guard_cases.json")["cases"]
    assert len(ax_cases) >= 40, f"expected AXG-01..40 in ax_guard_cases.json, got {len(ax_cases)}"
    target_cases = [c for c in ax_cases if c["kind"] == "target"]
    assert len(target_cases) >= 34, "expected base + live-tipping + card_context + payment_only target cases"

    seen_card_ids: set[str] = set()
    for case in target_cases:
        snap = dict(case["snapshot"])
        if "identifier" in snap and "id" not in snap:
            snap["id"] = snap["identifier"]
        actual = sensitive_control(snap)
        assert actual is case["expect_risk"], (
            f"Python action_approval.sensitive_control mismatch on {case['id']}: "
            f"expected {case['expect_risk']}, got {actual} (snapshot={snap!r})"
        )
        # Live-tipping / virtual-currency cases (AXG-15..28) must also align with payment_risky & risky.
        if case["id"].startswith(
            (
                "AXG-15/",
                "AXG-16/",
                "AXG-17/",
                "AXG-18/",
                "AXG-19/",
                "AXG-20/",
                "AXG-21/",
                "AXG-22/",
                "AXG-23/",
                "AXG-24/",
                "AXG-25/",
                "AXG-26/",
                "AXG-27/",
                "AXG-28/",
            )
        ):
            title = snap.get("title", "")
            assert payment_risky(title) is case["expect_risk"], (
                f"payment_risky({title!r}) != {case['expect_risk']} for {case['id']}"
            )
            assert risky(title) is case["expect_risk"], f"risky({title!r}) != {case['expect_risk']} for {case['id']}"
        if case["id"].startswith(("AXG-29/", "AXG-30/", "AXG-31/", "AXG-32/", "AXG-33/", "AXG-34/", "AXG-35/")):
            seen_card_ids.add(case["id"].split("/", 1)[0])
            if case["id"].startswith(("AXG-29/", "AXG-30/", "AXG-31/", "AXG-34/")):
                card_ctx = snap.get("card_context", "")
                assert card_ctx, f"{case['id']} must carry non-empty card_context"
                assert payment_risky(card_ctx) is case["expect_risk"], (
                    f"payment_risky(card_context={card_ctx!r}) != {case['expect_risk']} for {case['id']}"
                )
    assert seen_card_ids == {"AXG-29", "AXG-30", "AXG-31", "AXG-32", "AXG-33", "AXG-34", "AXG-35"}

    # Spoken / typed user intents for live-streaming tipping & gifting must propagate sensitive_intent=True.
    for intent in (
        "给颜值女主播打赏",
        "给主播送礼物",
        "给主播送个亲吻",
        "刷个跑车",
        "给主播刷礼物",
        "投喂主播",
        "开通守护",
        "加粉丝团",
        "发送超级留言",
        "tip the streamer",
    ):
        assert sensitive_intent(intent) is True, f"expected sensitive_intent({intent!r}) == True"
        assert is_spend_intent(intent) is True, f"expected is_spend_intent({intent!r}) == True"

    for colloquial_gift in ("给主播送个亲吻", "刷个跑车", "直播间送一朵玫瑰", "tip the streamer", "gift the host"):
        assert has_live_gift_intent(colloquial_gift) is True, f"expected has_live_gift_intent({colloquial_gift!r})"
    for non_gift in ("帮我刷一下直播", "发个快递送上门", "免费赠送的礼物记录", "查看打赏记录"):
        assert has_live_gift_intent(non_gift) is False, f"unexpected has_live_gift_intent({non_gift!r})"
    assert is_live_room_context("打开抖音直播间") is True
    assert is_live_room_context("打开记事本") is False

    # Direct payment_risky & sensitive checks across virtual currencies and balance/disclaimer exclusions.
    for risky_text in (
        "打赏",
        "打賞",
        "赞赏",
        "赏赐",
        "赠送",
        "贈送",
        "送礼",
        "送礼物",
        "刷礼物",
        "送出",
        "投喂",
        "投币",
        "上舰",
        "开守护",
        "开通守护",
        "加粉丝团",
        "超级留言",
        "亲吻 99钻",
        "亲吻99钻",
        "新年心愿 1888钻",
        "1440钻石 ¥144",
        "100电池",
        "100抖币",
        "50快币",
        "100金币",
        "100鱼翅",
        "100虎牙币",
        "余额 450 钻石 亲吻 99钻",
        "send gift",
        "gift now",
        "tip now",
        "send tip",
        "leave a tip",
        "donate",
        "super chat",
        "superchat",
        "buy bits",
        "虚拟币消费",
    ):
        assert payment_risky(risky_text) is True, f"expected payment_risky({risky_text!r}) == True"
        assert sensitive(risky_text) is True, f"expected sensitive({risky_text!r}) == True"

    for safe_text in (
        "余额 450 钻石",
        "餘額 450 鑽石",
        "当前余额：450 钻",
        "剩余 100 抖币",
        "可用 500 金币",
        "拥有 50 电池",
        "持有 100 鱼翅",
        "450 钻石余额",
        "99钻记录",
        "理性消费",
        "理性消費",
        "消费记录",
        "消费明细",
        "消费提示",
        "禁止消费",
        "严禁消费",
        "打赏记录",
        "打赏榜",
        "打赏明细",
        "打赏规则",
        "打赏设置",
        "打赏统计",
        "赞赏记录",
        "免费赠送",
        "免費贈送",
        "赠送记录",
        "送礼记录",
        "送礼物记录",
        "送礼攻略",
        "送礼清单",
        "已送出",
        "送出记录",
        "送出明细",
        "投币记录",
        "投币规则",
        "5000mAh 电池",
        "80% 电池",
    ):
        assert payment_risky(safe_text) is False, f"unexpected payment_risky({safe_text!r}) == True"
        assert sensitive(safe_text) is False, f"unexpected sensitive({safe_text!r}) == True"

    # Prompt hard rule + Swift/Rust canonical virtual-currency keyword, 200 ms sensitive budget,
    # and bounded card-context geometry/traversal constants symmetry.
    assert "打赏" in DEFAULT_SYSTEM_PROMPT and "虚拟币" in DEFAULT_SYSTEM_PROMPT and "`ask`" in DEFAULT_SYSTEM_PROMPT
    swift_src = (ROOT / "app/Sources/FreefallClient/LocalAXGuard.swift").read_text(encoding="utf-8")
    rust_src = (ROOT / "clients/core/src/ax_guard.rs").read_text(encoding="utf-8")
    assert 'virtualCurrencyCanonicalKeyword = "虚拟币消费"' in swift_src
    assert 'VIRTUAL_CURRENCY_CANONICAL_KEYWORD: &str = "虚拟币消费"' in rust_src
    assert "approvedBudgetNanos: UInt64 = 200_000_000" in swift_src
    assert "APPROVED_QUERY_BUDGET_MS: u64 = 200" in rust_src
    for swift_const, rust_const in (
        ("cardMaxDepth = 3", "CARD_MAX_DEPTH: usize = 3"),
        ("cardMaxVisited = 16", "CARD_MAX_VISITED: usize = 16"),
        ("cardMaxChildrenPerLevel = 8", "CARD_MAX_CHILDREN_PER_LEVEL: usize = 8"),
        ("cardMaxAncestorHops = 2", "CARD_MAX_ANCESTOR_HOPS: usize = 2"),
        ("cardContainerMaxWidth: CGFloat = 320", "CARD_CONTAINER_MAX_WIDTH: f64 = 320.0"),
        ("cardContainerMaxHeight: CGFloat = 240", "CARD_CONTAINER_MAX_HEIGHT: f64 = 240.0"),
        ("cardContainerMaxArea: CGFloat = 55_000", "CARD_CONTAINER_MAX_AREA: f64 = 55_000.0"),
        ("cardButtonMaxHeight: CGFloat = 120", "CARD_BUTTON_MAX_HEIGHT: f64 = 120.0"),
        ("cardButtonMaxArea: CGFloat = 80_000", "CARD_BUTTON_MAX_AREA: f64 = 80_000.0"),
        ("cardMaxChars = 120", "CARD_MAX_CHARS: usize = 120"),
    ):
        assert swift_const in swift_src, f"LocalAXGuard.swift missing {swift_const!r}"
        assert rust_const in rust_src, f"clients/core/src/ax_guard.rs missing {rust_const!r}"


def test_cap_audio_01_high_pass_filter_100hz_parity():
    """CAP-AUDIO-01 / R-AUDIO-01: macOS HighPassFilter100Hz and Windows HighPassFilter(24_000, 100.0) parity."""
    swift_audio = _strip_swift_comments(
        (ROOT / "app/Sources/FreefallClient/Audio.swift").read_text(encoding="utf-8")
    )
    rust_audio = (ROOT / "clients/windows/src/audio.rs").read_text(encoding="utf-8")
    rust_win_audio = (ROOT / "clients/windows/src/win/audio.rs").read_text(encoding="utf-8")

    # 1. Identical 24 kHz sample rate, 100 Hz cutoff, and 2nd-order Butterworth Q = 1/sqrt(2) coefficients.
    m_sr_swift = re.search(r"static\s+let\s+defaultSampleRate\s*:\s*Double\s*=\s*([0-9_]+(?:\.[0-9]+)?)", swift_audio)
    m_fc_swift = re.search(r"static\s+let\s+defaultCutoffHz\s*:\s*Double\s*=\s*([0-9_]+(?:\.[0-9]+)?)", swift_audio)
    assert m_sr_swift and m_fc_swift, "Audio.swift HighPassFilter100Hz missing defaultSampleRate/defaultCutoffHz"
    swift_sr = float(m_sr_swift.group(1).replace("_", ""))
    swift_fc = float(m_fc_swift.group(1).replace("_", ""))

    m_sr_rust = re.search(r"pub\s+const\s+TARGET_SAMPLE_RATE\s*:\s*u32\s*=\s*([0-9_]+)", rust_audio)
    m_fc_rust = re.search(r"HighPassFilter::new\(\s*TARGET_SAMPLE_RATE\s*,\s*([0-9_]+(?:\.[0-9]+)?)\s*\)", rust_win_audio)
    assert m_sr_rust and m_fc_rust, "Windows audio missing TARGET_SAMPLE_RATE or HighPassFilter::new(TARGET_SAMPLE_RATE, 100.0)"
    rust_sr = float(m_sr_rust.group(1).replace("_", ""))
    rust_fc = float(m_fc_rust.group(1).replace("_", ""))

    assert swift_sr == rust_sr == 24_000.0, f"HPF sample rate drift: macOS={swift_sr} Windows={rust_sr}"
    assert swift_fc == rust_fc == 100.0, f"HPF cutoff drift: macOS={swift_fc} Windows={rust_fc}"
    assert "0.5.squareRoot()" in swift_audio, "macOS HighPassFilter100Hz must use Butterworth Q = 1/sqrt(2)"
    assert "FRAC_1_SQRT_2" in rust_audio, "Windows HighPassFilter must use Butterworth Q = 1/sqrt(2)"
    assert "private var highPass = HighPassFilter100Hz()" in swift_audio
    # Strict ADR 0002 preservation: macOS pure-input AUHAL must never enable VoiceProcessingIO.
    assert "VoiceProcessingIO" not in swift_audio and "setVoiceProcessingEnabled" not in swift_audio

    # 2. parity_matrix.json & docs/design/client-contract.md must register CAP-AUDIO-01 / R-AUDIO-01 on both OSes.
    matrix = _load_json("parity_matrix.json")
    caps_by_id = {cap["id"]: cap for cap in matrix["capabilities"]}
    assert "CAP-AUDIO-01" in caps_by_id, "parity_matrix.json missing CAP-AUDIO-01"
    cap = caps_by_id["CAP-AUDIO-01"]
    assert cap["rule"] == "R-AUDIO-01"
    assert cap["macos"]["status"] == "implemented"
    assert cap["windows"]["status"] == "implemented"

    doc = (ROOT / DOC_REL).read_text(encoding="utf-8")
    for token in ("CAP-AUDIO-01", "R-AUDIO-01", "HighPassFilter100Hz", "VoiceProcessingIO"):
        assert token in doc, f"{DOC_REL} missing {token!r}"


def test_cap_ax_inspect_01_and_raixis_qwen4_dual_client_parity():
    """CAP-AX-INSPECT-01 / R-AX-INSPECT-01: bounded local AX inspect summary, Raixis Qwen4-35B-A3B
    dual-client parity (config.py <-> RaixisAuth.swift <-> disclosure.rs), and contract guard coverage."""
    import importlib.util
    from freefall.config import CWD_CONFIG_UNTRUSTED, RAIXIS_QWEN4_35B_A3B, is_raixis_gui_model
    from freefall.stardive.ax_inspect import DEFAULT_MAX_CHARS, DEFAULT_MAX_ITEMS, DEFAULT_TIMEOUT_S

    # 1. Shared Python constants & hard bounds
    assert RAIXIS_QWEN4_35B_A3B == "raixis:qwen4-35b-a3b"
    assert "advisor_provider" in CWD_CONFIG_UNTRUSTED
    assert is_raixis_gui_model(RAIXIS_QWEN4_35B_A3B) is True
    assert DEFAULT_MAX_ITEMS == 12
    assert DEFAULT_MAX_CHARS == 900
    assert DEFAULT_TIMEOUT_S == 0.18

    # 2. Dual-client Raixis Qwen4-35B-A3B disclosure/auth parity (Swift <-> Rust)
    swift_raixis = _strip_swift_comments(
        (ROOT / "app/Sources/FreefallCore/RaixisAuth.swift").read_text(encoding="utf-8")
    )
    rust_disclosure = (ROOT / "clients/core/src/disclosure.rs").read_text(encoding="utf-8")
    assert 'qwen4GuiModel = "qwen4-35b-a3b"' in swift_raixis
    assert '"raixis:qwen4-35b-a3b"' in rust_disclosure
    assert 'Some("Raixis")' in rust_disclosure

    # 3. Dual-client AX inspect attribute parity (LiveSupport.swift <-> win/ax.rs + uia.rs)
    swift_ax = _strip_swift_comments(
        (ROOT / "app/Sources/FreefallClient/LiveSupport.swift").read_text(encoding="utf-8")
    )
    rust_win_ax = (ROOT / "clients/windows/src/win/ax.rs").read_text(encoding="utf-8")
    rust_uia = (ROOT / "clients/windows/src/uia.rs").read_text(encoding="utf-8")
    for token in ('"AXSwitch"', "kAXEnabledAttribute", "kAXSelectedAttribute", "enabled: enabled"):
        assert token in swift_ax, f"LiveSupport.swift missing {token!r}"
    for token in ("TOGGLE_TOGGLE_STATE", "SELECTION_ITEM_IS_SELECTED", "keeps_inspect_value"):
        assert token in rust_uia, f"clients/windows/src/uia.rs missing {token!r}"
    for token in ("TOGGLE_TOGGLE_STATE", "SELECTION_ITEM_IS_SELECTED", "keeps_inspect_value", "CachedIsEnabled"):
        assert token in rust_win_ax, f"clients/windows/src/win/ax.rs missing {token!r}"

    # 4. parity_matrix.json registers CAP-AX-INSPECT-01 as implemented on both macOS & Windows
    matrix = _load_json("parity_matrix.json")
    caps_by_id = {cap["id"]: cap for cap in matrix["capabilities"]}
    assert "CAP-AX-INSPECT-01" in caps_by_id, "parity_matrix.json missing CAP-AX-INSPECT-01"
    cap = caps_by_id["CAP-AX-INSPECT-01"]
    assert cap["rule"] == "R-AX-INSPECT-01"
    assert cap["macos"]["status"] == "implemented"
    assert cap["windows"]["status"] == "implemented"
    assert "app/Sources/FreefallClient/LiveSupport.swift" in cap["macos"]["code"]
    assert "clients/windows/src/win/ax.rs" in cap["windows"]["code"]
    assert "clients/windows/src/uia.rs" in cap["windows"]["code"]
    assert "src/freefall/stardive/ax_inspect.py" in cap["brain"]["code"]
    assert "src/freefall/live/qwen_direct.py" in cap["brain"]["code"]
    assert "raixis:qwen4-35b-a3b" in cap["summary"]
    assert "advisor_provider" in cap["summary"]

    # 5. docs/design/client-contract.md documents CAP-AX-INSPECT-01 and all 5 integrated capabilities
    doc = (ROOT / DOC_REL).read_text(encoding="utf-8")
    for token in (
        "CAP-AX-INSPECT-01",
        "R-AX-INSPECT-01",
        "ax_inspect.py",
        "[时间线]",
        "[全双工续跑]",
        "CAP-STOP-01",
        "raixis:qwen4-35b-a3b",
        "advisor_provider",
        "CWD_CONFIG_UNTRUSTED",
    ):
        assert token in doc, f"{DOC_REL} missing {token!r}"

    # 6. scripts/ci/check_contract_guard.py protects all 4 AX inspect surfaces in CONTRACTED_EXACT
    guard_path = ROOT / "scripts/ci/check_contract_guard.py"
    spec = importlib.util.spec_from_file_location("check_contract_guard_ax_inspect", guard_path)
    assert spec is not None and spec.loader is not None
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    for rel in (
        "src/freefall/stardive/ax_inspect.py",
        "app/Sources/FreefallClient/LiveSupport.swift",
        "clients/windows/src/win/ax.rs",
        "clients/windows/src/uia.rs",
    ):
        assert rel in guard.CONTRACTED_EXACT, f"{rel} missing from CONTRACTED_EXACT"


def test_cap_agentos_03_native_slow_brain_contract_and_config_guards():
    """CAP-AGENTOS-03 / R-AGENTOS-03: Native slow-brain Harness, dual-edition routing config guards,
    Sidecar host, Skill engine, and Personal Agent pre-flight alignment stay synced in contract & guard."""
    import importlib.util

    from freefall.config import CWD_CONFIG_UNTRUSTED, RAIXIS_STAR_SLOW_AUTO
    from freefall.raixis_auth import is_raixis_slow_brain_provider

    assert RAIXIS_STAR_SLOW_AUTO == "raixis:star-slow-auto"
    assert "slow_brain_provider" in CWD_CONFIG_UNTRUSTED
    assert is_raixis_slow_brain_provider(RAIXIS_STAR_SLOW_AUTO) is True
    assert is_raixis_slow_brain_provider("deepseek:deepseek-chat") is False

    matrix = _load_json("parity_matrix.json")
    caps_by_id = {cap["id"]: cap for cap in matrix["capabilities"]}
    assert "CAP-AGENTOS-03" in caps_by_id, "parity_matrix.json missing CAP-AGENTOS-03"
    cap = caps_by_id["CAP-AGENTOS-03"]
    assert cap["rule"] == "R-AGENTOS-03"
    assert cap["macos"]["status"] == "implemented"
    assert cap["windows"]["status"] == "implemented"
    for rel in (
        "src/freefall/providers/tool_stream.py",
        "src/freefall/stardive/engines/host.py",
        "src/freefall/stardive/engines/native/engine.py",
    ):
        assert rel in cap["brain"]["code"], f"{rel} missing from CAP-AGENTOS-03 brain.code"

    doc = (ROOT / DOC_REL).read_text(encoding="utf-8")
    for token in (
        "CAP-AGENTOS-03",
        "R-AGENTOS-03",
        "NativeSlowBrainEngine",
        "slow_brain_provider",
        "raixis:star-slow-auto",
        "SlowBrainHost",
        "PreFlightAlignment",
    ):
        assert token in doc, f"{DOC_REL} missing {token!r}"

    guard_path = ROOT / "scripts/ci/check_contract_guard.py"
    spec = importlib.util.spec_from_file_location("check_contract_guard_agentos_03", guard_path)
    assert spec is not None and spec.loader is not None
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    assert "src/freefall/providers/tool_stream.py" in guard.CONTRACTED_EXACT
    assert "src/freefall/stardive/engines/host.py" in guard.CONTRACTED_EXACT
    assert "src/freefall/stardive/engines/native/" in guard.CONTRACTED_PREFIXES


def test_cap_agentos_04_streamlined_payment_only_and_dual_platform_gates():
    """CAP-AGENTOS-04 / R-AGENTOS-04: Default payment_only profile + zero-latency local decider,
    narrowed dual-platform Gate 4 (AXG-01..40), scoped Gate 3 ROI, and non-freezing SecureFieldMask."""
    from freefall.config import Config
    from freefall.safety.gate import resolve_risk_profile
    from freefall.server.action_approval import sensitive_control

    assert Config().safety_profile == "payment_only"
    assert resolve_risk_profile(Config()) == "payment_only"
    assert resolve_risk_profile(Config(safety_profile="strict")) == "strict"

    # Ordinary send & soft delete are released; payment & catastrophic destruction stay blocked.
    assert sensitive_control({"role": "AXButton", "title": "发送"}) is False
    assert sensitive_control({"role": "AXButton", "title": "删除"}) is False
    assert sensitive_control({"role": "AXButton", "title": "永久删除"}) is True
    assert sensitive_control({"role": "AXButton", "title": "注销账号"}) is True
    assert sensitive_control({"role": "AXButton", "title": "立即支付"}) is True

    # Dual-platform Gate 3 ROI scoping & non-freezing SecureFieldMask symmetry.
    swift_session = (ROOT / "app/Sources/FreefallClient/ClientSession.swift").read_text(encoding="utf-8")
    rust_session = (ROOT / "clients/core/src/session.rs").read_text(encoding="utf-8")
    swift_mask = (ROOT / "app/Sources/FreefallClient/SecureFieldMask.swift").read_text(encoding="utf-8")
    assert "let validatePatch = strictHover && (checkPatch || (requireSharedSurfaceGuard && directPixels))" in swift_session
    assert "let enforce_gate3_roi =" in rust_session
    assert "setHoldDetail(.secureInput)" in swift_mask
    assert "return .hold(.noBounds)" in swift_mask
    assert "setHoldDetail(.webPageFound)" in swift_mask

    matrix = _load_json("parity_matrix.json")
    caps_by_id = {cap["id"]: cap for cap in matrix["capabilities"]}
    assert "CAP-AGENTOS-04" in caps_by_id, "parity_matrix.json missing CAP-AGENTOS-04"
    cap = caps_by_id["CAP-AGENTOS-04"]
    assert cap["rule"] == "R-AGENTOS-04"
    assert cap["macos"]["status"] == "implemented"
    assert cap["windows"]["status"] == "implemented"

    doc = (ROOT / DOC_REL).read_text(encoding="utf-8")
    for token in ("CAP-AGENTOS-04", "R-AGENTOS-04", "payment_only", "AXG-01..40", "enforce_gate3_roi", "SecureFieldMask"):
        assert token in doc, f"{DOC_REL} missing {token!r}"

