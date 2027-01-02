"""Slow-brain engine framework, StarDive native Harness, Sidecar host, and legacy Codex adapter."""

from __future__ import annotations

import os
from typing import Any

from freefall.config import Config
from freefall.safety.gate import SafetyGate
from freefall.stardive.agent_os.conversation import ConversationCoordinator
from freefall.stardive.engines.base import (
    EngineApprovalDecision,
    EngineApprovalRequest,
    EngineProbeResult,
    EngineTaskResult,
    ObservedDesktopToolGate,
    SlowBrainEngine,
)
from freefall.stardive.engines.codex import (
    CodexRpcClient,
    CodexSlowBrainEngine,
    build_codex_slow_brain_argv,
    is_codex_slow_brain_intent,
)
from freefall.stardive.engines.desktop_mcp import (
    DesktopActionResult,
    DesktopBridgeHooks,
    DesktopMcpBridge,
    DesktopObservation,
)
from freefall.stardive.engines.host import (
    ActiveSlowBrainRun,
    ConcurrentDispatchResult,
    ConcurrentInputAction,
    SlowBrainHost,
    SubmitOutcome,
    classify_concurrent_input,
)
from freefall.stardive.engines.native.engine import NativeSlowBrainEngine


def create_slow_brain_engine(
    coordinator: ConversationCoordinator,
    *,
    config: Config | None = None,
    safety_gate: SafetyGate | None = None,
    engine_override: str | None = None,
    model_client: Any | None = None,
) -> SlowBrainEngine:
    """Create the session slow-brain engine.

    Defaults to `NativeSlowBrainEngine`. Set `STARDIVE_SLOW_BRAIN_ENGINE=codex` (or pass
    `engine_override="codex"`) to retain the legacy external Codex CLI adapter as an optional fallback.
    """
    selected = (engine_override or os.environ.get("STARDIVE_SLOW_BRAIN_ENGINE") or "native").strip().lower()
    if selected == "codex":
        return CodexSlowBrainEngine(
            coordinator,
            safety_gate=safety_gate,
        )
    return NativeSlowBrainEngine(
        coordinator,
        config=config,
        safety_gate=safety_gate,
        model_client=model_client,
    )


__all__ = [
    "ActiveSlowBrainRun",
    "CodexRpcClient",
    "CodexSlowBrainEngine",
    "ConcurrentDispatchResult",
    "ConcurrentInputAction",
    "DesktopActionResult",
    "DesktopBridgeHooks",
    "DesktopMcpBridge",
    "DesktopObservation",
    "EngineApprovalDecision",
    "EngineApprovalRequest",
    "EngineProbeResult",
    "EngineTaskResult",
    "NativeSlowBrainEngine",
    "ObservedDesktopToolGate",
    "SlowBrainEngine",
    "SlowBrainHost",
    "SubmitOutcome",
    "build_codex_slow_brain_argv",
    "classify_concurrent_input",
    "create_slow_brain_engine",
    "is_codex_slow_brain_intent",
]
