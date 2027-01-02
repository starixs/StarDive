"""Core domain models for StarDive Agent OS v2: 4 objects, 6-state evidence, rules, observations."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class EvidenceState(str, Enum):
    """Unified 6-state execution evidence shared across fast-brain, longform, and slow-brain engines."""

    PLANNED = "planned"
    NOT_EXECUTED = "not_executed"
    DISPATCHED = "dispatched"
    VERIFIED = "verified"
    UNKNOWN = "unknown"
    DENIED = "denied"

    def is_safe_to_retry(self, *, idempotent: bool = False) -> bool:
        """Return True only when re-attempting or escalating cannot cause duplicate side effects."""
        if self in (EvidenceState.PLANNED, EvidenceState.NOT_EXECUTED):
            return True
        return bool(idempotent and self == EvidenceState.DISPATCHED)

    def forbids_replay(self) -> bool:
        """Return True when automatic replay or cross-engine escalation is strictly forbidden."""
        return self in (EvidenceState.UNKNOWN, EvidenceState.DENIED)

    def label_zh(self) -> str:
        return {
            EvidenceState.PLANNED: "已规划未执行",
            EvidenceState.NOT_EXECUTED: "确认未派发",
            EvidenceState.DISPATCHED: "已派发待核实",
            EvidenceState.VERIFIED: "已核实生效",
            EvidenceState.UNKNOWN: "结果不明禁止重放",
            EvidenceState.DENIED: "已拒绝禁止绕过",
        }[self]


class RuleScope(str, Enum):
    """Explicit authorization scope of a structured memory rule."""

    GLOBAL = "global"
    MATTER = "matter"
    TASK = "task"


class RuleStatus(str, Enum):
    """Lifecycle status of a structured memory rule."""

    ACTIVE = "active"
    SUPERSEDED = "superseded"
    REVOKED = "revoked"
    CANDIDATE = "candidate"


RULE_PRIORITY_ORDER: tuple[str, ...] = (
    "safety_privacy",
    "current_turn_explicit",
    "task_constraint",
    "matter_active_rule",
    "global_preference",
    "inferred_habit",
)


def evidence_from_receipt(
    *,
    ok: bool,
    receipt: str = "",
    via: str = "",
    posted: str = "",
    error: str = "",
) -> EvidenceState:
    """Classify a raw execution receipt into the canonical 6-state evidence model.

    Never upgrades dispatched/unverified receipts into VERIFIED.
    """
    rcpt = (receipt or "").strip().lower()
    err = (error or "").strip().lower()
    via_l = (via or "").strip().lower()
    posted_l = (posted or "").strip().lower()

    if any(tok in err for tok in ("denied", "not confirmed", "local_ax_guard_cancelled", "readonly_mode")) or any(
        tok in rcpt for tok in ("denied", "cancelled", "refused_by_user", "blocked_by_safety")
    ):
        return EvidenceState.DENIED

    if not ok:
        if via_l == "none" and posted_l in ("", "0"):
            return EvidenceState.NOT_EXECUTED
        if "effect_unknown" in err or "unknown" in posted_l or "timeout" in err or "target_changed" in err:
            return EvidenceState.UNKNOWN
        if posted_l and posted_l != "0":
            return EvidenceState.UNKNOWN
        if any(
            code in err
            for code in (
                "stale_context",
                "stale_target",
                "off_target_window",
                "off_target_app",
                "mode_unavailable",
                "no_frame_mapping",
                "bad_command",
                "screen_unavailable",
                "local_ax_guard_confirm",
                "frame_held",
                "open_not_found",
                "open_unavailable",
                "open_needs_location",
                "target_not_frontmost",
                "run_revoked",
                "user_takeover_active",
                "own_floating_window",
                "skipped_roi_mutated",
                "skipped_stale_context",
            )
        ):
            return EvidenceState.NOT_EXECUTED
        return EvidenceState.UNKNOWN

    if rcpt in ("dispatched_check_new_frame", "dispatched_no_visual_change", "dispatched"):
        return EvidenceState.DISPATCHED
    if any(tok in rcpt for tok in ("effect_unknown", "unverified", "timeout")):
        return EvidenceState.UNKNOWN
    if rcpt in (
        "ok",
        "verified",
        "field_value_verified",
        "clipboard_copied",
        "open_verified",
        "already_open_foreground",
        "released",
        "held",
    ) or rcpt.startswith("waited("):
        return EvidenceState.VERIFIED
    if rcpt == "":
        return EvidenceState.DISPATCHED
    return EvidenceState.DISPATCHED


@dataclass(frozen=True)
class MatterRecord:
    """Stable work isolation scope (e.g. a specific client project or independent topic)."""

    matter_id: str
    title: str
    status: str = "active"
    aliases: tuple[str, ...] = ()
    document_ids: tuple[str, ...] = ()
    summary_md: str = ""
    summary_covered_seq: int = 0
    md_hash: str = ""
    privacy_epoch: int = 1
    updated_at: float = 0.0


@dataclass(frozen=True)
class EventRecord:
    """Append-only authoritative runtime event sequenced monotonically by StarDive."""

    seq: int
    event_id: str
    conversation_id: str
    matter_id: str | None
    task_id: str | None
    kind: str
    source: str
    payload: dict[str, Any]
    privacy_epoch: int
    created_at: float


@dataclass(frozen=True)
class TaskRecord:
    """Authoritative task record decoupled from model sessions."""

    task_id: str
    matter_id: str | None
    goal: str
    status: str
    evidence_state: EvidenceState = EvidenceState.PLANNED
    run_id: str = ""
    revision: int = 1
    engine_kind: str = ""
    engine_thread_id: str = ""
    target_id: str = "screen:main"
    target_generation: int = 1
    milestone: str = ""
    needs_input: bool = False
    question: str = ""
    privacy_epoch: int = 1
    updated_at: float = 0.0


@dataclass(frozen=True)
class ArtifactRecord:
    """Versioned deliverable or intermediate work object (`artifact_id@version`)."""

    artifact_id: str
    version: int
    matter_id: str | None
    task_id: str | None
    artifact_type: str
    title: str
    location: str = ""
    content_hash: str = ""
    derived_from: str = ""
    verification_status: str = "unverified"
    summary: str = ""
    capabilities: tuple[str, ...] = ()
    privacy_epoch: int = 1
    created_at: float = 0.0

    @property
    def ref(self) -> str:
        return f"{self.artifact_id}@{self.version}"


@dataclass(frozen=True)
class MemoryRule:
    """Structured memory rule with explicit scope, condition, versioning, and revocation."""

    rule_id: str
    scope_kind: RuleScope
    scope_id: str
    rule_key: str
    value: str
    condition: str = ""
    status: RuleStatus = RuleStatus.ACTIVE
    source_event_id: str = ""
    source_kind: str = "user_spoken"
    supersedes_rule_id: str = ""
    expires_at: float | None = None
    privacy_epoch: int = 1
    updated_at: float = 0.0


@dataclass(frozen=True)
class EngineRunRecord:
    """StarDive-managed mirror of an authorized external engine thread/run."""

    run_id: str
    task_id: str
    matter_id: str | None
    engine_kind: str
    thread_id: str
    status: str
    transcript: list[dict[str, Any]] = field(default_factory=list)
    revoked: bool = False
    privacy_epoch: int = 1
    updated_at: float = 0.0


@dataclass(frozen=True)
class ObservationToken:
    """Non-reusable observation lease preventing stale coordinates across window/screen drift."""

    observation_id: str
    task_id: str
    run_id: str
    target_id: str
    target_generation: int
    window_identity: str
    frame_seq: int
    captured_at: float
    privacy_epoch: int
    execution_epoch: int
    active: bool = True


@dataclass(frozen=True)
class MatterBindingResult:
    """Deterministic matter resolution result controlled by StarDive (not the LLM)."""

    matter_id: str | None
    confidence: str
    candidates: tuple[str, ...] = ()
    needs_clarification: bool = False
    clarification_prompt: str = ""


@dataclass(frozen=True)
class ReferenceResolution:
    """Result of resolving a cross-turn object reference such as '把刚才那个发给洪波'."""

    resolved: ArtifactRecord | None
    ambiguous: bool = False
    candidates: tuple[ArtifactRecord, ...] = ()
    clarification_prompt: str = ""


@dataclass(frozen=True)
class UserProfile:
    """Lightweight Personal Agent profile (role, domains, style) fenced by privacy_epoch."""

    role_summary: str = ""
    work_domains: tuple[str, ...] = ()
    style_preferences: tuple[str, ...] = ()
    privacy_epoch: int = 1
    updated_at: float = 0.0

    @property
    def is_empty(self) -> bool:
        return not (self.role_summary.strip() or self.work_domains or self.style_preferences)

    def format_brief(self) -> str:
        lines: list[str] = []
        if self.role_summary.strip():
            lines.append(f"- 身份/岗位：{self.role_summary.strip()}")
        if self.work_domains:
            lines.append(f"- 常做领域：{'、'.join(self.work_domains)}")
        if self.style_preferences:
            lines.append(f"- 表达与版式风格：{'；'.join(self.style_preferences)}")
        return "\n".join(lines)
