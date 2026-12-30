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

from jsonschema import Draft202012Validator

from freefall.act import keys as act_keys
from freefall.act.events import SCROLL_PX_PER_LINE, TYPE_CHUNK, HeldState, Mapping, plan_events
from freefall.commands import MAX_STROKE_POINTS, MAX_TYPE_CHARS, MAX_WAIT_MS, Command, parse_line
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
    r'(?:error:\s*Some\(\s*|Err\(\s*(?:format!\(\s*)?|\.ok_or(?:_else)?\(\s*(?:\|\|\s*)?|refusal_error:\s*|target_refusal_error:\s*)"([a-z][a-z0-9_]*)(?::|")'
    r'|(?:error:\s*Some\(\s*|Err\(\s*(?:format!\(\s*)?|\.ok_or(?:_else)?\(\s*(?:\|\|\s*)?|refusal_error:\s*|target_refusal_error:\s*)"([a-z][a-z0-9_]*_[a-z0-9_]+)\s',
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


class PendingTracker:
    """Bidirectional pending-divergence tracker mirroring Swift and Rust runners."""

    def __init__(self, pending_doc: dict, allowed_suites: set[str], source_name: str = "pending_python.json") -> None:
        assert pending_doc.get("schema") == 1
        assert isinstance(pending_doc.get("about"), list) and pending_doc["about"]
        self._source_name = source_name
        self._entries: dict[tuple[str, str], dict] = {}
        self._seen: set[tuple[str, str]] = set()
        self.unlisted_divergences: list[str] = []
        self.stale_pending: list[str] = []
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
            if mismatch is None:
                self.stale_pending.append(f"{suite}::{cid} now matches contract; remove it from {self._source_name}")
        elif mismatch is not None:
            self.unlisted_divergences.append(f"{suite}::{cid}: {mismatch}")

    def unknown_keys(self) -> list[tuple[str, str]]:
        return sorted(k for k in self._entries if k not in self._seen)

    def assert_clean(self) -> None:
        unknown = self.unknown_keys()
        assert not unknown, f"{self._source_name} references unknown fixture cases: {unknown}"
        assert not self.stale_pending, f"stale {self._source_name} entries:\n" + "\n".join(self.stale_pending)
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
        "gate1_cases.json",
        "arbiter_cases.json",
        "keys_cases.json",
        "platform_params.json",
        "budget_params.json",
        "parity_matrix.json",
        "plan_cases.json",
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


def test_platform_params_and_budget_params_are_live_bound_across_all_stacks():
    params = _load_json("platform_params.json")
    inv = params["shared_invariants"]
    adapt = params["platform_adaptations"]

    # Python runtime constant bindings
    assert inv["max_type_chars"] == MAX_TYPE_CHARS
    assert inv["max_wait_ms"] == MAX_WAIT_MS
    assert inv["scroll_px_per_line"] == SCROLL_PX_PER_LINE
    assert inv["focus_report_lag_s"] == FOCUS_REPORT_LAG_S
    assert inv["drag_polyline_max_points"] == MAX_STROKE_POINTS
    assert adapt["typing"]["macos"]["chunk_size"] == TYPE_CHUNK
    assert adapt["typing"]["windows"]["brain_drive_max_chars"] == WINDOWS_DRIVE_TYPE_CHARS

    # Live source constant checks across Swift and Rust (no `or` loopholes, no bare-number matches)
    swift_commands = (ROOT / "app/Sources/FreefallCore/Commands.swift").read_text(encoding="utf-8")
    swift_safety = (ROOT / "app/Sources/FreefallCore/Safety.swift").read_text(encoding="utf-8")
    swift_final_gate = (ROOT / "app/Sources/FreefallCore/FinalReviewGate.swift").read_text(encoding="utf-8")
    swift_event_plan = (ROOT / "app/Sources/FreefallCore/EventPlan.swift").read_text(encoding="utf-8")
    swift_client_session = (ROOT / "app/Sources/FreefallClient/ClientSession.swift").read_text(encoding="utf-8")
    swift_capture = (ROOT / "app/Sources/FreefallClient/Capture.swift").read_text(encoding="utf-8")
    swift_executor = (ROOT / "app/Sources/FreefallClient/Executor.swift").read_text(encoding="utf-8")
    swift_ax_guard = (ROOT / "app/Sources/FreefallClient/LocalAXGuard.swift").read_text(encoding="utf-8")
    swift_app_state = (ROOT / "app/Sources/FreefallApp/AppState.swift").read_text(encoding="utf-8")
    rust_final_gate = (ROOT / "clients/core/src/final_gate.rs").read_text(encoding="utf-8")
    rust_ax_guard = (ROOT / "clients/core/src/ax_guard.rs").read_text(encoding="utf-8")
    rust_lines = (ROOT / "clients/core/src/lines.rs").read_text(encoding="utf-8")
    rust_plan = (ROOT / "clients/core/src/plan.rs").read_text(encoding="utf-8")
    rust_session = (ROOT / "clients/core/src/session.rs").read_text(encoding="utf-8")
    win_keys = (ROOT / "clients/windows/src/keys.rs").read_text(encoding="utf-8")
    win_review = (ROOT / "clients/windows/src/win/review.rs").read_text(encoding="utf-8")
    win_session_host = (ROOT / "clients/windows-app/src-tauri/src/session_host.rs").read_text(encoding="utf-8")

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
    assert f"let substeps = {inv['drag_polyline_substeps']}" in swift_event_plan
    assert f"cfg.takeoverCooldownSeconds = {inv['takeover_cooldown_s']}" in swift_app_state
    assert f"cfg.takeover_cooldown_secs = {inv['takeover_cooldown_s']}" in win_session_host
    assert f"var holdReportAfter = {inv['secure_hold_report_debounce_s']}" in swift_capture
    assert f"now - since >= {inv['secure_hold_report_debounce_s']}" in rust_session
    assert f"<= {float(inv['confirm_token_ttl_s'])}" in swift_client_session
    assert f"Duration::from_secs({inv['confirm_token_ttl_s']})" in rust_session
    assert f"<= {inv['confirm_point_tolerance_px']}" in swift_client_session
    assert f"points_within_px(point_f, d.point, {inv['confirm_point_tolerance_px']})" in rust_session
    assert f"MAX_OPEN_CHARS: usize = {inv['max_open_chars']}" in rust_lines
    assert f"SCROLL_PX_PER_LINE: i64 = {inv['scroll_px_per_line']}" in rust_plan
    assert f"LINES_PER_NOTCH: i64 = {inv['lines_per_notch']}" in rust_plan
    assert f".clamp({inv['drag_min_steps']}, {inv['drag_max_steps']})" in rust_plan
    assert f"/ {float(inv['drag_px_per_step'])}" in rust_plan
    assert f"Sleep {{ ms: {inv['drag_drive_settle_ms']} }}" in rust_plan
    assert (
        f"if steps > {inv['drag_min_steps']} {{ {inv['drag_drive_long_step_ms']} }} else {{ {inv['drag_drive_step_ms']} }}"
        in rust_plan
    )
    assert f"let substeps = {inv['drag_polyline_substeps']};" in rust_plan
    assert f"Sleep {{ ms: {inv['drag_polyline_drive_step_ms']} }}" in rust_plan
    assert inv["secure_hold_pixel_delay_ms"] == 0
    assert "SecureFieldMask.shared.verdict" in swift_capture and "pub(super) fn safe_area" in win_review
    assert inv["ax_query_budget_max_ms"] == max(
        adapt["ax_query_budget_ms"]["macos"]["sensitive"],
        adapt["ax_query_budget_ms"]["windows"]["sensitive"],
    )

    # Platform adaptations live-bound to actual OS sources
    assert f"usleep({adapt['typing']['macos']['inter_chunk_gap_ms']}_000)" in swift_executor
    assert (
        adapt["typing"]["macos"]["carry_trailing_space_run"] is True
        and 'if ch == " ", chunk.last == " "' in swift_event_plan
    )
    assert adapt["typing"]["macos"]["crlf_pair_atomic"] is True
    assert f"TYPE_GAP_MS: u64 = {adapt['typing']['windows']['inter_chunk_gap_ms']}" in win_keys
    assert f"pub const {adapt['typing']['windows']['newline_vk']}:" in win_keys
    assert f"pub const {adapt['typing']['windows']['tab_vk']}:" in win_keys
    assert (
        adapt["typing"]["windows"]["crlf_pair_atomic"] is True
        and "'\\n' | '\\r' => out.push(Typed::Key(VK_RETURN))" in win_keys
    )
    assert f"waitCancelable(ms: {adapt['double_click_gap_ms']['macos_background_pid']})" in swift_executor
    assert adapt["double_click_gap_ms"]["macos_drive"] == 0
    assert adapt["double_click_gap_ms"]["windows_drive"] == 0
    assert f"totalBudgetNanos: UInt64 = {adapt['ax_query_budget_ms']['macos']['normal']}_000_000" in swift_ax_guard
    assert f"QUERY_BUDGET_MS: u64 = {adapt['ax_query_budget_ms']['windows']['normal']}" in rust_ax_guard
    assert f"APPROVED_QUERY_BUDGET_MS: u64 = {adapt['ax_query_budget_ms']['windows']['sensitive']}" in rust_ax_guard
    assert f"static let focusHintLifetime = {adapt['dialog_hint_ttl_s']['macos_focus_hint_s']}" in swift_client_session
    win_dialog_ttl_ms = int(round(adapt["dialog_hint_ttl_s"]["windows_dialog_ttl_s"] * 1000))
    assert f"Duration::from_millis({win_dialog_ttl_ms})" in rust_session

    # Budget params contract binding across Python, macOS Swift, and Windows Rust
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


def test_parity_matrix_enforces_bidirectional_macos_windows_integrity():
    matrix = _load_json("parity_matrix.json")
    caps = matrix["capabilities"]
    assert isinstance(caps, list) and len(caps) >= 15

    valid_areas = {"protocol", "primitives", "safety", "security", "lifecycle", "budget", "ux"}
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
            code = m.group(1) or m.group(2)
            rust_matched.add(code)
            assert code in seen_codes or code in known_unregistered_codes, (
                f"{rel}: uncataloged Rust wire error code {code!r}"
            )
    assert len(rust_matched) >= 25, f"Rust static wire error scanner matched unexpectedly few codes: {rust_matched}"
    assert {"stale_context", "local_ax_guard_confirm", "effect_unknown"} <= rust_matched, (
        f"Rust static wire error scanner missed core session/input codes: {rust_matched}"
    )

    # Verify known_unregistered_client_errors entries still exist (bidirectional burn-down)
    for item in allowlist["known_unregistered_client_errors"]:
        target_text = (ROOT / item["file"]).read_text(encoding="utf-8")
        assert item["token"] in target_text, (
            f"stale known_unregistered_client_errors entry {item['token']!r} in {item['file']}; remove it!"
        )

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
        for entry in pending["cases"]:
            assert set(entry) == {"suite", "id", "rule", "reason"}, f"{filename}: bad keys in {entry}"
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
