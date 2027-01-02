"""Content-free, strictly allowlisted Agent invocation traces for diagnostic reports.

Lines formatted here go to the brain's stderr (macOS ``brain.log``, Windows
``desktop-service.log``) and are surfaced when a user copies a diagnostic report.
They MUST NEVER carry API keys, user speech/prompts, typed text, window or file
names, URLs, paths, screen pixels/text, or free-form model replies.
"""

from __future__ import annotations

import math
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Iterable, Sequence

from freefall.modes import VALID_MODES
from freefall.redact import batch_redactor, redact

PREFIX = "agent.trace"
MAX_LINE_LEN = 400
DEFAULT_LOG_LIMIT = 300
DEFAULT_LINE_LIMIT = 400
DEFAULT_REPORT_CHAR_BUDGET = 16_000
_CLIENT_EARLY_ERROR_MAX_CHARS = 1_000
_EARLIER_INFO_OMITTED_MARKER = "…(earlier info lines omitted)…"
_ROTATED_LOG_RE = re.compile(r"\.\d+\.log$", re.IGNORECASE)
_CLIENT_HIGH_PRIORITY_RE = re.compile(
    r"\[(?:ERROR|WARNING)\]|(?:^|\s)(?:ERROR|WARNING)(?:\b|:)|(?:^|\s)(?:error|warning):|\bTraceback\b|^[A-Za-z_][\w.]*(?:Error|Exception|Warning)\b"
)

AGENTS = frozenset({"stardive", "planner", "seed"})
EVENTS = frozenset(
    {
        "session_start",
        "step",
        "timing",
        "connection",
        "tool",
        "turn_end",
        "session_end",
        "speaker_rejected",
        "voice_context",
    }
)
SPEAKER_REASONS = frozenset(
    {
        "too_short",
        "mismatch",
        "insufficient_speech",
        "model_error",
        "profile_revoked",
        "invalid_embedding",
        "borderline_deferred",
        "local_stop",
        "cancelled",
        "buffer_limit",
        "invalid_pcm",
        "other",
    }
)
INPUT_KINDS = frozenset({"voice", "text", "wake", "routine", "other"})
MODES = VALID_MODES | {"other"}
CAPTURES = frozenset({"screen", "app", "other"})
TIERS = frozenset({"cruise", "inspect", "recalled", "other"})
INSPECT_SOURCES = frozenset(
    {
        "none",
        "model",
        "wait_loop",
        "scroll_loop",
        "click_loop",
        "prev_turn",
        "pre_click_roi",
        "sticky_roi",
        "roi_coord_echo",
        "done_hires_verify",
        "watchdog",
        "other",
    }
)
CANCEL_REASONS = frozenset({"voice_barge_in", "user_takeover", "superseded", "cancel_tools", "frame_held", "other"})
HIRES_STATUSES = frozenset({"none", "ok", "same_res", "timeout", "no_cap", "blocked", "cancelled", "other"})
CONTROLS = frozenset(
    {"continue", "observe", "inspect", "recall", "done", "asked", "failed", "blocked", "cancelled", "other"}
)
# A continuation describes the previous control decision, never the new
# response or whether the call could have been avoided.
_CONTINUATIONS = {
    ("observe", "dispatched"): "post_input",
    ("observe", "dispatched_no_visual_change"): "no_visual_change",
    ("observe", "verified"): "verified_input",
    ("inspect", "done_needs_hires_verify"): "verify_done",
    ("observe", "no_change_done_retry"): "verify_done",
    ("observe", "hollow_done_retry"): "verify_done",
    ("inspect", "scheduled_inspect"): "inspect",
    ("recall", "recalled"): "recall",
    ("observe", "waited"): "wait",
    ("observe", "no_command_retry"): "empty_retry",
}
STEP_CAUSES = frozenset({"initial", "transport_retry", "unknown", *_CONTINUATIONS.values()})
EFFECTS = frozenset({"observed", "unknown", "not_checked"})
OUTCOMES = frozenset(
    {
        "done",
        "asked",
        "failed",
        "cancelled",
        "blocked",
        "max_steps",
        "max_turns",
        "error",
        "incomplete",
        "stopped",
        "stuck",
        "timeout",
        "unverified",
        "ok",
        "other",
    }
)
TOOLS = frozenset({"cua_run_code", "act", "draw", "task", "inspect", "find", "say", "check", "submit_task", "other"})
CAPS = frozenset({"frame_inspect", "tile_grid", "ax", "timed_keys", "direct", "jev", "none"})
VERBS = frozenset(
    {
        "click",
        "double",
        "double_click",
        "right_click",
        "move",
        "drag",
        "scroll",
        "type",
        "key",
        "press",
        "combo",
        "timed_keys",
        "hold_key",
        "release_key",
        "hold",
        "release",
        "open",
        "wait",
        "inspect",
        "ask",
        "note",
        "task",
        "say",
        "load_history",
        "draw_box",
        "draw_circle",
        "draw_arrow",
        "draw_line",
        "draw_label",
        "draw_ink",
        "highlight",
        "copy",
        "clear",
        "done",
        "none",
        "other",
    }
)
RECEIPTS = frozenset(
    {
        "ok",
        "dispatched",
        "dispatched_no_visual_change",
        "verified",
        "waited",
        "scheduled_inspect",
        "recalled",
        "history_unavailable",
        "note_saved",
        "done",
        "asked",
        "answer",
        "no_command",
        "no_command_retry",
        "loop_blocked_same_zone",
        "focus_in_recipient_field",
        "focus_in_subject_field",
        "no_change_done_retry",
        "pre_click_not_executed",
        "done_needs_hires_verify",
        "hollow_done_retry",
        "roi_coord_frame_mismatch",
        "own_floating_window",
        "overlay_draw_in_canvas_task",
        "ai_meta_text_in_type",
        "user_utterance_echo_in_type",
        "calc_word_func_in_type",
        "skipped_roi_mutated",
        "skipped_stale_context",
        "stale_target",
        "stale_view",
        "not_dispatched",
        "no_ack",
        "effect_unknown",
        "local_ax_guard_confirm",
        "local_ax_guard_cancelled",
        "local_ax_guard_timeout",
        "confirm_target_changed",
        "combo_dispatched",
        "combo_aborted",
        "combo_aborted_unknown",
        "empty_combo",
        "timed_keys_unsupported",
        "mode_unavailable",
        "combo_rejected",
        "rejected",
        "blocked_readonly",
        "open_not_found",
        "open_unavailable",
        "open_needs_location",
        "draw_failed",
        "frame_held",
        "no_frame",
        "cancelled",
        "authority_blocked",
        "post_permission_denied",
        "denied",
        "error",
        "none",
        "other",
    }
)
ERROR_CODES = frozenset(
    {
        "realtime_timeout",
        "response_cancelled",
        "response_incomplete",
        "response_failed",
        "provider_error",
        "frame_held",
        "no_frame",
        "cancelled",
        "stale_target",
        "stale_view",
        "not_dispatched",
        "no_ack",
        "effect_unknown",
        "local_ax_guard_confirm",
        "local_ax_guard_cancelled",
        "local_ax_guard_timeout",
        "confirm_target_changed",
        "loop_blocked_same_zone",
        "skipped_roi_mutated",
        "open_not_found",
        "open_unavailable",
        "open_needs_location",
        "draw_failed",
        "authority_blocked",
        "start_failed",
        "scope_changed",
        "sharing_disabled",
        "window_lost",
        "app_not_in_front",
        "off_target_app",
        "off_target_window",
        "post_permission_denied",
        "timeout",
        "stuck",
        "stopped",
        "unverified",
        "other",
    }
)

_KEY_ORDER: tuple[str, ...] = (
    "ts",
    "agent",
    "sid",
    "task",
    "turn",
    "step",
    "idx",
    "ev",
    "in",
    "mode",
    "capture",
    "caps",
    "model",
    "tier",
    "inspect_src",
    "hires",
    "src",
    "sent",
    "tiles",
    "roi",
    "downgraded",
    "wire_b",
    "zooms",
    "tool",
    "verbs",
    "ctrl",
    "rcpt",
    "err",
    "code",
    "voiced_ms",
    "speaker_reason",
    "context",
    "intent",
    "asr",
    "utterance_id",
    "speaker_similarity",
    "effect",
    "outcome",
    "cancel_why",
    "steps",
    "turns",
    "cruise",
    "inspect",
    "model_inspect",
    "auto_inspect",
    "hires_ok",
    "hires_miss",
    "cmds",
    "roi_blk",
    "barge",
    "barge_abs",
    "barge_abt",
    "barge_coa",
    "idle_ff",
    "ws_roll",
    "compactions",
    "step_cause",
    "fseq",
    "cap_send_ms",
    "frame_age_ms",
    "prep_ms",
    "submit_tok_ms",
    "ttft_ms",
    "tok_ready_ms",
    "disp_ack_ms",
    "send_inj_ms",
    "cap_inj_ms",
    "dur_ms",
    "in_tok",
    "out_tok",
    "img_tok",
    "cache_tok",
    "jpeg_q",
    "jpeg_sub",
)
_CONNECTION_MS = ("transport_ms", "session_created_ms", "config_wait_ms", "config_ack_ms")
_CONNECTION_ORDER = ("ts", "agent", "ev", *_CONNECTION_MS)
ALLOWED_KEYS = frozenset(_KEY_ORDER + _CONNECTION_MS)

_INT_KEYS = frozenset(
    {
        "turn",
        "step",
        "idx",
        "tiles",
        "zooms",
        "steps",
        "turns",
        "cruise",
        "inspect",
        "model_inspect",
        "auto_inspect",
        "hires_ok",
        "hires_miss",
        "cmds",
        "roi_blk",
        "barge",
        "barge_abs",
        "barge_abt",
        "barge_coa",
        "idle_ff",
        "ws_roll",
        "compactions",
        "fseq",
        "cap_send_ms",
        "frame_age_ms",
        "prep_ms",
        "submit_tok_ms",
        "ttft_ms",
        "tok_ready_ms",
        "disp_ack_ms",
        "send_inj_ms",
        "cap_inj_ms",
        "dur_ms",
        "in_tok",
        "out_tok",
        "img_tok",
        "cache_tok",
        "wire_b",
        "jpeg_q",
        "jpeg_sub",
        "downgraded",
        "roi",
        "code",
        "voiced_ms",
        "utterance_id",
    }
)
_ENUM_KEYS: dict[str, frozenset[str]] = {
    "agent": AGENTS,
    "ev": EVENTS,
    "in": INPUT_KINDS,
    "mode": MODES,
    "capture": CAPTURES,
    "tier": TIERS,
    "inspect_src": INSPECT_SOURCES,
    "cancel_why": CANCEL_REASONS,
    "step_cause": STEP_CAUSES,
    "hires": HIRES_STATUSES,
    "ctrl": CONTROLS,
    "effect": EFFECTS,
    "outcome": OUTCOMES,
    "tool": TOOLS,
    "speaker_reason": SPEAKER_REASONS,
    "context": frozenset({"independent", "continuation", "reference"}),
    "asr": frozenset({"final", "partial", "absent"}),
    "intent": frozenset({"missing_object", "target_conflict", "weak_audio", "extra_action"}),
}

_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_SID_RE = re.compile(r"^[0-9a-f]{4,16}$")
_TASK_RE = re.compile(r"^[A-Za-z0-9_-]{1,24}$")
_DIM_RE = re.compile(r"^[1-9]\d{0,4}x[1-9]\d{0,4}$")
_SIM_RE = re.compile(r"^-?(?:0(?:\.\d{1,3})?|1(?:\.0{1,3})?)$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/+-]{0,63}$")
_EXC_NAME_RE = re.compile(r"^[A-Z][A-Za-z0-9]{1,39}(?:Error|Exception|Warning|Timeout|Cancelled)$")
_SAFE_TOKEN_VAL_RE = re.compile(r"^[A-Za-z0-9_.:/+,-]{1,80}$")
_SECRET_VALUE_RE = re.compile(r"(?i)(?:^sk-[a-z0-9_-]{8,}|bearer|api[_-]?key|token|secret|password)")
_TASK_LINE_RE = re.compile(r"^task (\S+) (\w+)(?:: (.*))?$")
_EXC_LINE_RE = re.compile(r"^[A-Za-z_][\w.]*(Error|Exception|Warning|Exit|Interrupt)\b")
_RUN_LOG_WARN_PREFIXES = (
    "run log stopped: cannot write ",
    "run log may be incomplete: cannot close ",
)
_LOG_ALLOW_PREFIXES = (
    "brain listening",
    "stardive ",
    "freefall ",
    "provider ",
    "push to talk:",
    "refused ",
    "Could not ",
    "WARNING",
    "ERROR",
    "error:",
    "warning:",
)
_DOUBLE_QUOTE_RE = re.compile(r'"(?:[^"\\]|\\.?)*(?:"|$)')
_CN_QUOTE_RE = re.compile(r"“[^”]*(?:”|$)")
_SINGLE_QUOTE_RE = re.compile(r"(^|[\s(\[=:])'(?:[^'\\]|\\.?)*(?:'|$)")
_GENERIC_SECRET_RE = re.compile(
    r"(?i)\b(?:sk-[a-z0-9_-]{12,}|bearer\s+[\w./+=-]{8,}|(?:api[_-]?key|access_token)\s*[:=]\s*[\w./+=-]{8,})"
)

_RECEIPT_ALIASES: dict[str, str] = {
    "dispatched_check_new_frame": "dispatched",
    "field_value_verified": "verified",
    "clipboard_copied": "verified",
    "note_in_session": "note_saved",
    "note_duplicate": "note_saved",
}


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_dim(width: object, height: object) -> str | None:
    if isinstance(width, bool) or isinstance(height, bool):
        return None
    if isinstance(width, (int, float)) and isinstance(height, (int, float)):
        w, h = int(width), int(height)
        if 1 <= w <= 32768 and 1 <= h <= 32768:
            return f"{w}x{h}"
    return None


def normalize_model(raw: object) -> str:
    if not isinstance(raw, str):
        return "other"
    s = raw.strip()
    if (
        not s
        or "://" in s
        or ".." in s
        or "@" in s
        or "\\" in s
        or s.startswith(("/", "~"))
        or not _MODEL_RE.fullmatch(s)
        or _SECRET_VALUE_RE.search(s)
    ):
        return "other"
    return s


def normalize_verb(raw: object) -> str:
    if not isinstance(raw, str):
        return "other"
    v = raw.strip().lower()
    return v if v in VERBS else "other"


def normalize_receipt(raw: object) -> str:
    if not isinstance(raw, str):
        return "other"
    s = raw.strip()
    if not s:
        return "none"
    if "->" in s:
        _, _, s = s.partition("->")
        s = s.strip()
    if "(" in s:
        s = s.partition("(")[0].strip()
    if s.startswith("error:"):
        return "error"
    if (
        s == "truncated_combo"
        or s.startswith("invalid_combo")
        or (s.startswith("combo_") and s.endswith("_exceeded"))
        or s in ("invalid_timed_keys", "timed_keys_concurrency_exceeded", "timed_keys_duration_out_of_range")
    ):
        return "combo_rejected"
    s = _RECEIPT_ALIASES.get(s, s)
    return s if s in RECEIPTS else "other"


def next_step_cause(control: str, receipts: Sequence[str]) -> str:
    """Classify a single unambiguous Live transition. Never return any part of a receipt."""
    if len(receipts) != 1:
        return "unknown"
    return _CONTINUATIONS.get((control, normalize_receipt(receipts[0])), "unknown")


def normalize_error(raw: object) -> str:
    if not isinstance(raw, str):
        return "other"
    s = raw.strip()
    if not s:
        return "other"
    head = s.partition(":")[0].partition("(")[0].strip()
    if head in ERROR_CODES:
        return head
    if _EXC_NAME_RE.fullmatch(head):
        return head
    return "other"


def _normalize_list(raw: object, allow: frozenset[str], normalizer, *, max_items: int = 8) -> str:
    if isinstance(raw, str):
        items: list[object] = [part for part in raw.split(",") if part.strip()]
    elif isinstance(raw, Iterable):
        items = list(raw)
    else:
        items = []
    out: list[str] = []
    for item in items[:max_items]:
        norm = normalizer(item)
        if norm in allow:
            out.append(norm)
    return ",".join(out) if out else "none"


def _sanitize_field(key: str, value: object) -> str | None:
    if value is None or key not in ALLOWED_KEYS:
        return None
    if key == "ts":
        if isinstance(value, str) and _TS_RE.fullmatch(value.strip()):
            return value.strip()
        return utc_stamp()
    if key == "sid":
        s = str(value).strip().lower()
        return s if _SID_RE.fullmatch(s) else None
    if key == "task":
        s = str(value).strip()
        return s if _TASK_RE.fullmatch(s) else "other"
    if key in _ENUM_KEYS:
        s = str(value).strip().lower() if isinstance(value, str) else ""
        allow = _ENUM_KEYS[key]
        return s if s in allow else ("other" if "other" in allow else None)
    if key in _CONNECTION_MS:
        return str(value) if type(value) is int and 0 <= value <= 999_999_999 else None
    if key in _INT_KEYS:
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            if not math.isfinite(value):
                return None
            n = int(round(value))
            if key == "fseq":
                return str(n) if 0 <= n <= 0xFFFF_FFFF else None
            return str(max(0, min(n, 999_999_999)))
        return None
    if key in ("src", "sent"):
        if isinstance(value, tuple) and len(value) == 2:
            return format_dim(value[0], value[1])
        if isinstance(value, str) and _DIM_RE.fullmatch(value.strip()):
            return value.strip()
        return None
    if key == "model":
        return normalize_model(value)
    if key == "verbs":
        return _normalize_list(value, VERBS, normalize_verb, max_items=8)
    if key == "rcpt":
        return _normalize_list(value, RECEIPTS, normalize_receipt, max_items=6)
    if key == "caps":
        return _normalize_list(value, CAPS, lambda x: str(x).strip().lower(), max_items=6)
    if key == "err":
        return normalize_error(value)
    if key == "speaker_similarity":
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            clamped = max(-1.0, min(1.0, float(value)))
            return f"{clamped:.3f}"
        if isinstance(value, str) and _SIM_RE.fullmatch(value.strip()):
            return value.strip()
        return None
    return None


def format_agent_trace(**fields: object) -> str:
    """Build one strictly allowlisted, single-line ``agent.trace ...`` record."""
    if "ts" not in fields or not fields["ts"]:
        fields["ts"] = utc_stamp()
    parts: list[str] = [PREFIX]
    total_len = len(PREFIX)
    connection = _sanitize_field("ev", fields.get("ev")) == "connection"
    for key in _CONNECTION_ORDER if connection else _KEY_ORDER:
        if key not in fields:
            continue
        val = _sanitize_field(key, fields[key])
        if val is None:
            continue
        token = f"{key}={val}"
        if total_len + 1 + len(token) > MAX_LINE_LEN:
            continue
        parts.append(token)
        total_len += 1 + len(token)
    if connection and (len(parts) != len(_CONNECTION_ORDER) + 1 or "agent=stardive" not in parts):
        return ""
    return " ".join(parts)


def emit_agent_trace(sink=None, **fields: object) -> str:
    """Format and write one sanitized ``agent.trace`` line to ``sink`` (default stderr)."""
    line = format_agent_trace(**fields)
    if not line:
        return ""
    if sink is None:
        print(line, file=sys.stderr, flush=True)
    else:
        sink(line)
    return line


def sanitize_agent_trace_line(line: str) -> str | None:
    """Validate an ``agent.trace`` line from an untrusted log file.

    Rejects any line containing unknown keys, malformed/quoted values, URLs,
    paths, emails, or credential-like patterns.
    """
    if not line.startswith(PREFIX + " "):
        return None
    tokens = line.split(" ")
    if len(tokens) < 3 or tokens[0] != PREFIX:
        return None
    seen_keys: set[str] = set()
    clean_tokens: list[str] = [PREFIX]
    for tok in tokens[1:]:
        if "=" not in tok:
            return None
        key, _, val = tok.partition("=")
        if key not in ALLOWED_KEYS or key in seen_keys:
            return None
        if (
            not val
            or not _SAFE_TOKEN_VAL_RE.fullmatch(val)
            or "://" in val
            or ".." in val
            or "@" in val
            or "\\" in val
            or val.startswith(("/", "~"))
            or _SECRET_VALUE_RE.search(val)
        ):
            return None
        # Re-validate structured field types so tampered log lines cannot smuggle prose.
        if key in _ENUM_KEYS and val not in _ENUM_KEYS[key]:
            return None
        if key in _CONNECTION_MS and not re.fullmatch(r"0|[1-9][0-9]{0,8}", val):
            return None
        if key in _INT_KEYS and not val.isdigit():
            return None
        if key in ("src", "sent") and not _DIM_RE.fullmatch(val):
            return None
        if key == "ts" and not _TS_RE.fullmatch(val):
            return None
        if key == "sid" and not _SID_RE.fullmatch(val):
            return None
        if key == "task" and not _TASK_RE.fullmatch(val):
            return None
        if key == "verbs" and not all(v in VERBS for v in val.split(",")):
            return None
        if key == "rcpt" and not all(r in RECEIPTS for r in val.split(",")):
            return None
        if key == "caps" and not all(c in CAPS for c in val.split(",")):
            return None
        if key == "err" and val not in ERROR_CODES and not _EXC_NAME_RE.fullmatch(val):
            return None
        if key == "speaker_similarity" and not _SIM_RE.fullmatch(val):
            return None
        seen_keys.add(key)
        clean_tokens.append(f"{key}={val}")
    if "agent" not in seen_keys or "ev" not in seen_keys:
        return None
    if "ev=connection" in clean_tokens:
        if "agent=stardive" not in clean_tokens or seen_keys | {"ts"} != set(_CONNECTION_ORDER):
            return None
    elif not seen_keys.isdisjoint(_CONNECTION_MS):
        return None
    return " ".join(clean_tokens)


def _scrub_diagnostic_line(
    line: str,
    *,
    secrets: Sequence[str] = (),
    home: str = "",
    line_limit: int = DEFAULT_LINE_LIMIT,
    redactor: Callable[[str], str] | None = None,
) -> str:
    t = line
    for secret in secrets:
        if secret and len(secret) >= 4:
            t = t.replace(secret, "[redacted]")
    t = (redactor or redact)(t)
    t = _GENERIC_SECRET_RE.sub("[redacted]", t)
    if home and home not in ("/", "\\"):
        t = t.replace(home, "~")
    if not t.lstrip().startswith('File "'):
        t = _DOUBLE_QUOTE_RE.sub('"…"', t)
        t = _CN_QUOTE_RE.sub("“…”", t)
        t = _SINGLE_QUOTE_RE.sub(r"\1'…'", t)
    if len(t) > line_limit:
        return t[: line_limit - 1] + "…"
    return t


def _allowed_diagnostic_line(line: str) -> str | None:
    trace = sanitize_agent_trace_line(line)
    if trace is not None:
        return trace
    m = _TASK_LINE_RE.match(line)
    if m:
        head = f"task {m.group(1)} {m.group(2)}"
        if m.group(2) == "done" or not m.group(3):
            return head
        first = m.group(3).partition(": ")[0].strip()
        return f"{head}: {first}" if first else head
    if line.startswith(_LOG_ALLOW_PREFIXES):
        return line
    if _EXC_LINE_RE.match(line):
        return line
    return None


def _is_run_log_warning(line: str, *, in_traceback: bool) -> bool:
    for idx, part in enumerate(line.split("\r")):
        msg = part.lstrip(" \t") if (in_traceback or idx > 0) else part
        if msg.startswith(_RUN_LOG_WARN_PREFIXES):
            return True
    return False


def filter_diagnostic_log_lines(
    text: str,
    *,
    secrets: Sequence[str] = (),
    home: str = "",
    limit: int = DEFAULT_LOG_LIMIT,
    line_limit: int = DEFAULT_LINE_LIMIT,
) -> tuple[list[str], int]:
    """Filter a brain/service log with the same strict allowlist as macOS DiagnosticReport."""
    hint = "Run log may be incomplete. Check free disk space and write permissions for the log folder."
    kept: list[str] = []
    left = 0
    in_traceback = False
    redactor = batch_redactor()
    for raw in text.replace("\r\n", "\n").split("\n"):
        if not raw:
            continue
        line = raw.strip("\r")
        if _is_run_log_warning(line, in_traceback=in_traceback):
            in_traceback = False
            kept.append(hint)
            continue
        if line.startswith("Traceback (most recent call last)"):
            in_traceback = True
            kept.append(line)
            continue
        if in_traceback:
            if line.startswith((" ", "\t")):
                kept.append(
                    _scrub_diagnostic_line(line, secrets=secrets, home=home, line_limit=line_limit, redactor=redactor)
                )
                continue
            in_traceback = False
            kept.append(
                _scrub_diagnostic_line(line, secrets=secrets, home=home, line_limit=line_limit, redactor=redactor)
            )
            continue
        safe = _allowed_diagnostic_line(line)
        if safe is not None:
            kept.append(
                _scrub_diagnostic_line(safe, secrets=secrets, home=home, line_limit=line_limit, redactor=redactor)
            )
        else:
            left += 1
    if len(kept) > limit:
        left += len(kept) - limit
        kept = kept[-limit:]
    return kept, left


@dataclass(frozen=True)
class _PreparedSection:
    index: int
    name: str
    lines: list[str]
    left: int
    pool: str  # "brain" | "client"
    is_rotated: bool
    full_header: str
    full_cost: int


@dataclass(frozen=True)
class _RenderedSection:
    header: str
    lines: list[str]
    trimmed: bool
    cost: int


def _is_rotated_log_name(name: str) -> bool:
    return bool(_ROTATED_LOG_RE.search(name))


def _log_pool(name: str) -> str:
    lower = name.lower()
    return "client" if ("client" in lower or "bridge" in lower) else "brain"


def _is_high_priority_client_line(line: str) -> bool:
    return bool(_CLIENT_HIGH_PRIORITY_RE.search(line))


def _section_cost(header: str, lines: Sequence[str]) -> int:
    return 2 + len(header) + sum(1 + len(line) for line in lines)


def _continuous_tail_start(lines: Sequence[str], body_budget: int) -> int:
    used = 0
    start_idx = len(lines)
    for idx in range(len(lines) - 1, -1, -1):
        line_cost = 1 + len(lines[idx])
        if used + line_cost > body_budget:
            break
        used += line_cost
        start_idx = idx
    return start_idx


def _trim_client_lines(lines: Sequence[str], body_budget: int) -> tuple[list[str], int] | None:
    total = len(lines)
    full_tail_start = _continuous_tail_start(lines, body_budget)
    if full_tail_start >= total:
        return None

    has_early_high_priority = any(_is_high_priority_client_line(lines[i]) for i in range(full_tail_start))
    if not has_early_high_priority:
        return list(lines[full_tail_start:total]), total - full_tail_start

    ellipsis_cost = 1 + len(_EARLIER_INFO_OMITTED_MARKER)
    early_budget_cap = min(body_budget // 4, _CLIENT_EARLY_ERROR_MAX_CHARS)
    tail_budget_base = body_budget - early_budget_cap
    tail_start0 = _continuous_tail_start(lines, tail_budget_base)
    if tail_start0 >= total:
        return list(lines[full_tail_start:total]), total - full_tail_start

    early_indices: list[int] = []
    early_used = 0
    next_kept_idx = tail_start0
    for i in range(tail_start0 - 1, -1, -1):
        if not _is_high_priority_client_line(lines[i]):
            continue
        gap_cost = ellipsis_cost if (i + 1 < next_kept_idx) else 0
        marginal = 1 + len(lines[i]) + gap_cost
        if early_used + marginal > early_budget_cap:
            break
        early_indices.append(i)
        early_used += marginal
        next_kept_idx = i

    if not early_indices:
        return list(lines[full_tail_start:total]), total - full_tail_start

    early_set = set(early_indices)

    def merged_cost(tail_start: int) -> int:
        indices = sorted(i for i in early_indices if i < tail_start)
        cost = 0
        prev: int | None = None
        for idx in indices:
            if prev is not None and idx > prev + 1:
                cost += ellipsis_cost
            cost += 1 + len(lines[idx])
            prev = idx
        for idx in range(tail_start, total):
            if prev is not None and idx > prev + 1:
                cost += ellipsis_cost
            cost += 1 + len(lines[idx])
            prev = idx
        return cost

    tail_start = tail_start0
    for idx in range(tail_start0 - 1, -1, -1):
        if idx in early_set:
            tail_start = idx
            continue
        if merged_cost(idx) > body_budget:
            break
        tail_start = idx

    kept_indices = sorted(i for i in early_indices if i < tail_start)
    kept_indices.extend(range(tail_start, total))

    output_lines: list[str] = []
    prev: int | None = None
    for idx in kept_indices:
        if prev is not None and idx > prev + 1:
            output_lines.append(_EARLIER_INFO_OMITTED_MARKER)
        output_lines.append(lines[idx])
        prev = idx
    return output_lines, len(kept_indices)


def _trim_section(section: _PreparedSection, *, pool: str, budget: int) -> _RenderedSection | None:
    if budget <= 0:
        return None
    if section.full_cost <= budget:
        return _RenderedSection(
            header=section.full_header,
            lines=section.lines,
            trimmed=False,
            cost=section.full_cost,
        )
    if not section.lines:
        return None

    total_lines = len(section.lines)
    worst_header = f"--- {section.name}: {total_lines} lines kept, {section.left + total_lines} left out (newest tail) ---"
    body_budget = budget - (2 + len(worst_header))
    if body_budget <= 0:
        return None

    if pool == "brain":
        start_idx = _continuous_tail_start(section.lines, body_budget)
        if start_idx >= total_lines:
            return None
        selected_lines = section.lines[start_idx:total_lines]
        kept_count = total_lines - start_idx
    else:
        client_result = _trim_client_lines(section.lines, body_budget)
        if client_result is None:
            return None
        selected_lines, kept_count = client_result

    new_left = section.left + (total_lines - kept_count)
    header = f"--- {section.name}: {kept_count} lines kept, {new_left} left out (newest tail) ---"
    cost = _section_cost(header, selected_lines)
    return _RenderedSection(header=header, lines=selected_lines, trimmed=True, cost=cost)


def _allocate_fair(
    indices: Sequence[int],
    sections: Sequence[_PreparedSection],
    *,
    pool: str,
    budget: int,
    rendered: dict[int, _RenderedSection],
) -> int:
    if not indices or budget <= 0:
        return 0
    ordered = sorted(indices, key=lambda idx: (sections[idx].full_cost, idx))
    remaining = budget
    left_count = len(ordered)
    used = 0
    for idx in ordered:
        share = remaining // left_count
        res = _trim_section(sections[idx], pool=pool, budget=share)
        if res is not None:
            rendered[idx] = res
            remaining -= res.cost
            used += res.cost
        left_count -= 1
    return used


def format_diagnostic_log_sections(
    logs: Sequence[tuple[str, str]],
    *,
    header_chars: int = 0,
    max_chars: int = DEFAULT_REPORT_CHAR_BUDGET,
    secrets: Sequence[str] = (),
    home: str = "",
    limit: int = DEFAULT_LOG_LIMIT,
    line_limit: int = DEFAULT_LINE_LIMIT,
) -> list[str]:
    """Format allowlisted diagnostic log sections within a total report character budget.

    Mirrors macOS ``DiagnosticReport``:
    - Small logs keep the exact legacy format untouched.
    - Over budget, allocates 75% to Brain logs and 25% to Client/Bridge logs,
      prioritizes active logs, routes Brain surplus to rotated Brain logs (for
      crash tracebacks right after restart), skips exhausted rotated logs, and
      keeps each section in chronological order (newest tail).
    """
    if not logs:
        return []
    total_log_budget = max(0, max_chars - header_chars)

    sections: list[_PreparedSection] = []
    full_total_cost = 0
    for idx, (name, text) in enumerate(logs):
        kept, left = filter_diagnostic_log_lines(
            text,
            secrets=secrets,
            home=home,
            limit=limit,
            line_limit=line_limit,
        )
        full_header = f"--- {name}: {len(kept)} lines kept, {left} left out ---"
        cost = _section_cost(full_header, kept)
        full_total_cost += cost
        sections.append(
            _PreparedSection(
                index=idx,
                name=name,
                lines=kept,
                left=left,
                pool=_log_pool(name),
                is_rotated=_is_rotated_log_name(name),
                full_header=full_header,
                full_cost=cost,
            )
        )

    if full_total_cost <= total_log_budget:
        out: list[str] = []
        for section in sections:
            out.append("")
            out.append(section.full_header)
            out.extend(section.lines)
        return out

    if total_log_budget <= 0:
        return []

    active_client_indices = [s.index for s in sections if s.pool == "client" and not s.is_rotated]
    active_brain_indices = [s.index for s in sections if s.pool == "brain" and not s.is_rotated]
    rotated_brain_indices = [s.index for s in sections if s.pool == "brain" and s.is_rotated]
    rotated_client_indices = [s.index for s in sections if s.pool == "client" and s.is_rotated]

    rotated_names = [s.name for s in sections if s.is_rotated]
    if rotated_names:
        worst_footer = f"--- omitted older logs (size cap): {', '.join(rotated_names)} ---"
        worst_cost = 2 + len(worst_footer)
        footer_reserve = worst_cost if total_log_budget >= worst_cost * 4 else 0
    else:
        footer_reserve = 0

    work_budget = total_log_budget - footer_reserve
    client_initial = work_budget // 4
    brain_initial = work_budget - client_initial

    rendered: dict[int, _RenderedSection] = {}

    # Stage 1: Active Client (up to 25%); surplus flows to Active Brain.
    active_client_used = _allocate_fair(
        active_client_indices, sections, pool="client", budget=client_initial, rendered=rendered
    )
    active_client_has_truncated = any(
        (idx not in rendered) or rendered[idx].trimmed for idx in active_client_indices
    )
    client_surplus = client_initial - active_client_used

    # Stage 2: Active Brain (75% + Client surplus).
    stage2_budget = brain_initial + client_surplus
    active_brain_used = _allocate_fair(
        active_brain_indices, sections, pool="brain", budget=stage2_budget, rendered=rendered
    )
    all_active_brain_complete = all(
        (idx in rendered) and not rendered[idx].trimmed for idx in active_brain_indices
    )
    brain_remaining = stage2_budget - active_brain_used

    # Stage 3: If Active Brain fit completely, keep Brain surplus in the Brain pool
    # for rotated Brain logs (preserving crash tracebacks right after restart).
    all_rotated_brain_complete = all_active_brain_complete
    if all_active_brain_complete and brain_remaining > 0:
        for idx in rotated_brain_indices:
            if not sections[idx].lines:
                continue
            res = _trim_section(sections[idx], pool="brain", budget=brain_remaining)
            if res is None:
                all_rotated_brain_complete = False
                break
            rendered[idx] = res
            brain_remaining -= res.cost
            if res.trimmed:
                all_rotated_brain_complete = False
                break

    # Stage 4a: Return any remaining Brain surplus to truncated Active Client logs.
    remaining = brain_remaining
    if remaining > 0 and active_client_has_truncated:
        expanded_client_budget = active_client_used + remaining
        for idx in active_client_indices:
            rendered.pop(idx, None)
        active_client_used = _allocate_fair(
            active_client_indices, sections, pool="client", budget=expanded_client_budget, rendered=rendered
        )
        active_client_has_truncated = any(
            (idx not in rendered) or rendered[idx].trimmed for idx in active_client_indices
        )
        remaining = expanded_client_budget - active_client_used

    # Stage 4b: If both Active pools and Rotated Brain fit completely, give remaining
    # budget to Rotated Client logs (newest first).
    if all_active_brain_complete and all_rotated_brain_complete and not active_client_has_truncated and remaining > 0:
        for idx in rotated_client_indices:
            if not sections[idx].lines:
                continue
            res = _trim_section(sections[idx], pool="client", budget=remaining)
            if res is None:
                break
            rendered[idx] = res
            remaining -= res.cost
            if res.trimmed:
                break

    # Emit rendered sections in original input order so active brain log stays first.
    out: list[str] = []
    total_used = 0
    omitted_names: list[str] = []
    for section in sections:
        res = rendered.get(section.index)
        if res is not None:
            out.append("")
            out.append(res.header)
            out.extend(res.lines)
            total_used += res.cost
        else:
            omitted_names.append(section.name)

    if omitted_names:
        footer = f"--- omitted older logs (size cap): {', '.join(omitted_names)} ---"
        if 2 + len(footer) <= total_log_budget - total_used:
            out.append("")
            out.append(footer)

    return out
