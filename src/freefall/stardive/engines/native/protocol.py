"""Core data contracts for StarDive's native slow-brain Harness."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from freefall.providers.base import Frame, ToolSpec
from freefall.stardive.agent_os.conversation import ConversationCoordinator
from freefall.stardive.agent_os.models import ArtifactRecord, EvidenceState, TaskRecord
from freefall.stardive.engines.base import ApprovalCallback, ObservedDesktopToolGate, ProgressCallback
from freefall.stardive.engines.desktop_mcp import DesktopBridgeHooks


@dataclass(frozen=True)
class ToolOutcome:
    """Structured result returned by any native slow-brain tool execution."""

    ok: bool
    output: str
    error: str = ""
    evidence_state: EvidenceState | None = None
    images: tuple[Frame, ...] = ()
    registered_artifact: ArtifactRecord | None = None
    ask_question: str = ""
    ask_options: tuple[str, ...] = ()
    loaded_skill_id: str = ""
    is_desktop_action: bool = False


@dataclass
class ToolContext:
    """Per-run execution context passed into every native tool handler."""

    task: TaskRecord
    run_id: str
    workdir: Path
    privacy_epoch: int
    coordinator: ConversationCoordinator
    tool_gate: ObservedDesktopToolGate
    approval_callback: ApprovalCallback | None = None
    progress_callback: ProgressCallback | None = None
    desktop_hooks: DesktopBridgeHooks | None = None
    allow_desktop: bool = False
    active_procs: set[Any] = field(default_factory=set)
    cancel_event: asyncio.Event | None = None
    skill_manager: Any | None = None
    config: Any | None = None
    observations: dict[str, Any] = field(default_factory=dict)
    loaded_skills: set[str] = field(default_factory=set)
    registered_artifacts: list[ArtifactRecord] = field(default_factory=list)
    denied_in_turn: bool = False
    desktop_used: bool = False


ToolHandler = Callable[[dict[str, Any], ToolContext], Awaitable[ToolOutcome]]


@dataclass(frozen=True)
class ToolDefinition:
    """Registered tool entry combining schema, handler, and exposure flags."""

    spec: ToolSpec
    handler: ToolHandler
    requires_desktop: bool = False
    category: str = "general"


@dataclass(frozen=True)
class SkillMeta:
    """L0 compact skill index entry injected into the frozen system prefix."""

    skill_id: str
    name: str
    description: str
    source_layer: Literal["matter", "user", "builtin"]
    root_dir: Path
    task_kinds: tuple[str, ...] = ()
    verify_hint: str = ""


@dataclass(frozen=True)
class LoadedSkill:
    """L1/L2 skill payload returned on demand by `skill_load(skill_id)`."""

    meta: SkillMeta
    instructions_md: str
    templates: tuple[str, ...] = ()
    scripts: tuple[str, ...] = ()


@dataclass(frozen=True)
class PreFlightOption:
    """One quick-pick option offered during Personal Agent pre-flight confirmation."""

    option_id: str
    label: str
    mode: Literal["update_artifact", "use_profile_new", "fresh_independent", "select_matter"]
    matter_id: str | None = None
    artifact_ref: str = ""


@dataclass(frozen=True)
class PreFlightDecision:
    """Result of Step 0 Personal Agent pre-flight alignment before launching heavy tool loops."""

    action: Literal["proceed", "confirm_scope", "clarify_required"]
    question: str = ""
    options: tuple[PreFlightOption, ...] = ()
    resolved_matter_id: str | None = None
    resolved_artifact_ref: str = ""
    style_hint: str = ""
    reason: str = ""


@dataclass(frozen=True)
class NativeEngineConfig:
    """Runtime guardrails and budgets for `NativeSlowBrainEngine`."""

    max_steps: int = 24
    max_consecutive_failures: int = 3
    max_output_tokens: int = 4096
    turn_timeout_s: float = 240.0
    step_timeout_s: float = 90.0
    shell_timeout_s: float = 30.0
    spill_threshold_chars: int = 4096
    context_budget_chars: int = 48_000
    keep_recent_turns: int = 4
    l0_skill_catalog_max_chars: int = 600
    reasoning_effort: str = "low"
    progress_throttle_s: float = 0.08
    progress_min_chars: int = 12
