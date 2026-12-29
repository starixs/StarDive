"""Cross-platform Brain<->Client contract fixture & parity tests.

Validates:
- JSON structure & schemas of all `protocol/client-contract/*.json` files;
- absence of local absolute file URIs (`file://`, `/Users/`, `/home/`, `C:\\Users\\`)
  and untracked `decisions/*.json` citations across contract docs and fixtures;
- `seed_trace.ERRORS` and `protocol/freefall-protocol.v1.json` `x-client-errors`
  parity against `error_codes.json`, `WireCommand` probe validation, plus `WireSink`
  zero-delivery (`not_executed`) receipt classification;
- `freefall.act.keys` & `freefall.commands.parse_line` (`press`, `hold`, `release`)
  against `keys_cases.json` under both `darwin` and `win32` via bidirectional
  `PendingTracker` (`pending_python.json`);
- `pending_python.json`, `pending_swift.json`, and `pending_rust.json` referential
  integrity and naming hygiene.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace

from jsonschema import Draft202012Validator

from freefall.act import keys as act_keys
from freefall.commands import MAX_TYPE_CHARS, MAX_WAIT_MS, Command, parse_line
from freefall.live import seed_trace
from freefall.server.dispatch import FOCUS_REPORT_LAG_S, LiveStep, WireSink
from freefall.types import DisplayGeometry, Frame

CONTRACT_REL = Path("protocol/client-contract")
SPEC_REL = Path("protocol/freefall-protocol.v1.json")
DOC_REL = Path("docs/design/client-contract.md")
SNAKE_CASE_RE = re.compile(r"^[a-z][a-z0-9_]*$")
WIN_USER_PATH_RE = re.compile(r"[A-Za-z]:\\Users\\", re.IGNORECASE)
DECISIONS_JSON_RE = re.compile(r"decisions/[^\s)`\"']*\.json", re.IGNORECASE)
MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
BANNED_LEGACY_NAME = "sky" + "dive"


def _repo_root() -> Path:
    for p in Path(__file__).resolve().parents:
        if (p / SPEC_REL).is_file():
            return p
    raise AssertionError(f"{SPEC_REL} not found above {__file__}")


ROOT = _repo_root()
CONTRACT_DIR = ROOT / CONTRACT_REL
SPEC = json.loads((ROOT / SPEC_REL).read_text(encoding="utf-8"))
WIRE_CMD_VALIDATOR = Draft202012Validator({"$defs": SPEC["$defs"], "$ref": "#/$defs/WireCommand"})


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
            assert suite in allowed_suites, f"{source_name}: unexpected suite {suite!r}"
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

    params = _load_json("platform_params.json")
    inv = params["shared_invariants"]
    assert inv["max_type_chars"] == MAX_TYPE_CHARS == 2000
    assert inv["max_wait_ms"] == MAX_WAIT_MS == 10000
    assert inv["focus_report_lag_s"] == FOCUS_REPORT_LAG_S == 1.2
    assert inv["takeover_cooldown_s"] == 0.45
    assert inv["secure_hold_pixel_delay_ms"] == 0
    assert inv["secure_hold_report_debounce_s"] == 2.0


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


def test_error_codes_catalog_matches_seed_trace_protocol_and_zero_delivery_rules():
    data = _load_json("error_codes.json")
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
        if entry["in_seed_trace_errors"]:
            seed_errors_from_catalog.add(code)
        if entry["in_protocol_x_client_errors"]:
            protocol_errors_from_catalog.add(code)

    assert seed_errors_from_catalog == set(seed_trace.ERRORS)
    assert protocol_errors_from_catalog == set(SPEC["x-client-errors"])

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

    unknown = tracker.unknown_keys()
    assert not unknown, f"pending_python.json references unknown fixture cases: {unknown}"
    assert not tracker.stale_pending, "stale pending_python.json entries:\n" + "\n".join(tracker.stale_pending)
    assert not tracker.unlisted_divergences, "unlisted Python contract divergences:\n" + "\n".join(
        tracker.unlisted_divergences
    )


def test_pending_files_have_strict_referential_integrity():
    keys_ids = {c["id"] for c in _load_json("keys_cases.json")["cases"]}
    suite_ids: dict[str, set[str]] = {
        "gate1_cases": {c["id"] for c in _load_json("gate1_cases.json")["cases"]},
        "arbiter_cases": {c["id"] for c in _load_json("arbiter_cases.json")["cases"]},
        "keys_cases": keys_ids,
        "keys_cases_darwin": keys_ids,
        "keys_cases_win32": keys_ids,
        "error_codes": {c["id"] for c in _load_json("error_codes.json")["rust_client_probes"]},
    }
    allowed_by_file = {
        "pending_python.json": {"keys_cases_darwin", "keys_cases_win32"},
        "pending_swift.json": {"gate1_cases", "arbiter_cases", "keys_cases"},
        "pending_rust.json": {"gate1_cases", "arbiter_cases", "keys_cases", "error_codes"},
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
