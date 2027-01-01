"""Interrupt reason disambiguation, 2s yield-and-resume state machine, and 7-state main cursor aura."""

from __future__ import annotations

import time
from dataclasses import dataclass
from enum import Enum


class NackReason(str, Enum):
    """Canonical `computer.input.nack.reason` distinguishing physical yield from explicit stops."""

    USER_TAKEOVER = "user_takeover"
    EXPLICIT_STOP = "explicit_stop"
    ESCAPE = "escape"
    PERMISSION = "permission"
    SLEEP = "sleep"


class MainCursorAuraState(str, Enum):
    """Symmetric macOS/Windows 7-state visual aura overlaid around the real main-screen cursor."""

    ACTING = "acting"
    MOVING = "moving"
    CLICKING = "clicking"
    DRAGGING = "dragging"
    YIELDING = "yielding"
    RESUMING = "resuming"
    ASKING = "asking"


def parse_nack_reason(scope: str | None, raw_reason: str | None) -> NackReason:
    """Fail-closed parser: missing or unknown reason NEVER triggers automatic 2s resume."""
    if isinstance(raw_reason, str):
        norm = raw_reason.strip().lower()
        for member in NackReason:
            if member.value == norm:
                return member
    scope_l = (scope or "").strip().lower()
    if scope_l == "escape":
        return NackReason.ESCAPE
    if scope_l == "permission":
        return NackReason.PERMISSION
    # Legacy clients omitting `reason` on `scope="user-input"` MUST fail closed to EXPLICIT_STOP.
    return NackReason.EXPLICIT_STOP


@dataclass(frozen=True)
class ResumeDecision:
    """Outcome evaluated when checking whether a yielded task may auto-resume."""

    action: str  # "stopped" | "yielding" | "resuming_countdown" | "ask_user" | "resume_after_reobserve"
    aura_state: MainCursorAuraState | None
    message: str = ""
    countdown_progress: float = 0.0
    ask_reason: str = ""


class TakeoverResumeController:
    """Manages 'bump mouse -> yield -> 2s idle auto-resume' while strictly respecting explicit stops.

    Safety invariants:
    1. Only `NackReason.USER_TAKEOVER` enters yield mode; `EXPLICIT_STOP`, `ESCAPE`, `SLEEP`,
       `PERMISSION`, or legacy missing reason enter hard `stopped` and NEVER auto-resume.
    2. Any human pointer/key activity resets the 2s countdown; >10s shows "你先用，我等着".
    3. Before auto-resuming, three mandatory 'ask-first' checks run:
       - conflicting human edit on the active target;
       - target window closed or missing;
       - next action is payment / financial transaction.
       Any hit transitions to orange `ASKING` state instead of resuming.
    """

    def __init__(self, *, resume_idle_s: float = 2.0, long_yield_prompt_s: float = 10.0) -> None:
        self.resume_idle_s = max(0.1, float(resume_idle_s))
        self.long_yield_prompt_s = max(self.resume_idle_s, float(long_yield_prompt_s))
        self._mode: str = "idle"  # "idle" | "yielding" | "stopped" | "asking"
        self._last_reason: NackReason | None = None
        self._yield_started_at: float = 0.0
        self._last_human_activity_at: float = 0.0
        self._ask_question: str = ""

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def last_reason(self) -> NackReason | None:
        return self._last_reason

    @property
    def auto_resume_allowed(self) -> bool:
        return self._mode == "yielding" and self._last_reason == NackReason.USER_TAKEOVER

    def on_interrupt(self, reason: NackReason, *, now: float | None = None) -> ResumeDecision:
        ts = time.monotonic() if now is None else float(now)
        self._last_reason = reason
        if reason == NackReason.USER_TAKEOVER:
            self._mode = "yielding"
            self._yield_started_at = ts
            self._last_human_activity_at = ts
            self._ask_question = ""
            return ResumeDecision(
                action="yielding",
                aura_state=MainCursorAuraState.YIELDING,
                message="你先用，我等着",
            )
        self._mode = "stopped"
        self._ask_question = ""
        return ResumeDecision(action="stopped", aura_state=None, message="已停止，说「继续」再恢复")

    def on_human_activity(self, *, now: float | None = None) -> ResumeDecision:
        ts = time.monotonic() if now is None else float(now)
        if self._mode != "yielding":
            return ResumeDecision(action="stopped", aura_state=None)
        self._last_human_activity_at = ts
        elapsed_yield = max(0.0, ts - self._yield_started_at)
        msg = "你先用，我等着（也可以说「挪到旁边做」）" if elapsed_yield >= self.long_yield_prompt_s else "你先用，我等着"
        return ResumeDecision(
            action="yielding",
            aura_state=MainCursorAuraState.YIELDING,
            message=msg,
            countdown_progress=0.0,
        )

    def explicit_resume(self) -> None:
        """User explicitly said '继续' to resume from stopped/asking state."""
        self._mode = "idle"
        self._last_reason = None
        self._ask_question = ""

    def evaluate_resume(
        self,
        *,
        now: float | None = None,
        conflict_detected: bool = False,
        target_window_missing: bool = False,
        next_action_is_payment: bool = False,
    ) -> ResumeDecision:
        """Evaluate whether a yielded task should still wait, ask the user, or re-observe and resume."""
        ts = time.monotonic() if now is None else float(now)
        if not self.auto_resume_allowed:
            return ResumeDecision(action="stopped", aura_state=None)

        idle_for = max(0.0, ts - self._last_human_activity_at)
        if idle_for < self.resume_idle_s:
            progress = min(1.0, idle_for / self.resume_idle_s)
            total_yield = max(0.0, ts - self._yield_started_at)
            if total_yield >= self.long_yield_prompt_s and idle_for < 0.3:
                return ResumeDecision(
                    action="yielding",
                    aura_state=MainCursorAuraState.YIELDING,
                    message="你先用，我等着（也可以说「挪到旁边做」）",
                    countdown_progress=0.0,
                )
            return ResumeDecision(
                action="resuming_countdown",
                aura_state=MainCursorAuraState.RESUMING,
                message="准备接着做",
                countdown_progress=progress,
            )

        # Mandatory 3 ask-first checks before auto-resuming.
        if conflict_detected:
            self._mode = "asking"
            self._ask_question = "你刚才修改了正在处理的内容，和我原计划有冲突，要按你的改动继续吗？"
            return ResumeDecision(
                action="ask_user",
                aura_state=MainCursorAuraState.ASKING,
                message=self._ask_question,
                ask_reason="conflicting_user_edit",
            )
        if target_window_missing:
            self._mode = "asking"
            self._ask_question = "刚才操作的窗口不见了，要重新打开还是先暂停？"
            return ResumeDecision(
                action="ask_user",
                aura_state=MainCursorAuraState.ASKING,
                message=self._ask_question,
                ask_reason="target_window_missing",
            )
        if next_action_is_payment:
            self._mode = "asking"
            self._ask_question = "下一步涉及支付或资金交易，确认后我再操作。"
            return ResumeDecision(
                action="ask_user",
                aura_state=MainCursorAuraState.ASKING,
                message=self._ask_question,
                ask_reason="payment_confirmation_required",
            )

        self._mode = "idle"
        return ResumeDecision(
            action="resume_after_reobserve",
            aura_state=MainCursorAuraState.ACTING,
            message="重新观察屏幕并继续",
            countdown_progress=1.0,
        )
