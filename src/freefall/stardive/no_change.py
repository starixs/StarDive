"""Turn-local evidence for the existing Drive no-change recovery."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from .focus_policy import (
    looks_like_bare_completion_claim,
    looks_like_done_refusal_or_blocker,
    looks_like_hollow_action_done,
)

# Preserve a reported failure as the explanation, never as proof of success.
_FAILED_EFFECT = re.compile(
    r"未生效|没变化|没有(?:任何)?(?:可见)?变化|失败|取消|"
    r"\b(?:failed|cancelled|canceled|no (?:visible )?change|did not (?:work|take effect))\b",
    re.I,
)


@dataclass
class NoChangeRecovery:
    """An observation spends the turn's allowance. Only evidence resolves the action."""

    pending: bool = False
    observation_used: bool = False
    _unchanged_actions: int = 0
    _turn_progress: bool = False

    def record(self, verb: str, receipt: str, *, cropped: bool, pixel_changed: bool) -> None:
        if receipt == "dispatched_no_visual_change":
            self._unchanged_actions += 1
            if cropped and verb in ("click", "double_click", "right_click"):
                self.pending = True
        elif receipt in ("field_value_verified", "clipboard_copied", "already_open_foreground") or (
            receipt == "dispatched_check_new_frame" and (pixel_changed or verb == "open")
        ):
            self._turn_progress = True
            self.pending = False
        elif receipt in ("dispatched_check_new_frame", "ok") or receipt.startswith("combo_dispatched("):
            # Keep the original full-screen entry threshold. An ACK or an overlay
            # cannot clear an already pending check.
            self._turn_progress = True

    def review(self, text: str, *, can_observe: bool) -> Literal["observe", "blocker", "unverified"] | None:
        if not self.pending and (self._turn_progress or self._unchanged_actions < 2):
            return None
        if looks_like_done_refusal_or_blocker(text) or _FAILED_EFFECT.search(text):
            return "blocker"
        action_claim = looks_like_hollow_action_done(text)
        if not self.pending and not action_claim:
            return None
        self.pending = True
        # A noncommittal assessment alone establishes nothing. Reserve the
        # follow-up for an actual claim, including a bare completion in a crop.
        if can_observe and not self.observation_used and (action_claim or looks_like_bare_completion_claim(text)):
            self.observation_used = True
            return "observe"
        return "unverified"
