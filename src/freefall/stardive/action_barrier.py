"""Causal frame barrier, replay lock state, and wire-timing primitives for StarDive CUA.

Consolidates scattered per-turn action/frame synchronization logic into one small,
pure-memory module:
- `resolve_wire_frame_ts`: single source of truth for client-clock frame timestamps
  sent on `WireCommand.frame_ts` and `ink.draw.frame_ts` (prefers real capture time
  `captured` over wire send time `client_ts`; never substitutes a server clock).
- `command_ack_timeout_s`: verb-tiered client receipt timeout replacing a flat 30 s stall.
- `ActionClockAnchor` / `FrameCausality` / `PostActionBarrier`: classifies candidate
  frames against the last acknowledged mutating action so in-flight pre-action frames
  cannot masquerade as post-action observations.
- `ReplayLockState`: owns unknown/unconfirmed action deduplication across main and
  fast-lane dispatch, including safe unlock on verified confirmation.
"""

from __future__ import annotations

import math
import sys
from dataclasses import dataclass
from enum import Enum
from typing import Any

from ..capture.ring import shows_after
from ..types import Frame


class FrameCausality(str, Enum):
    """Causal relationship between a candidate frame and the last acknowledged action."""

    UNBOUND = "unbound"
    PROVEN_POST_ACTION = "proven_post_action"
    ARRIVAL_POST_ACTION = "arrival_post_action"
    PRE_ACTION_STALE = "pre_action_stale"


def _valid_nonneg_client_ts(value: Any) -> float | None:
    if type(value) is not int and type(value) is not float:
        return None
    if not (0 <= value <= sys.float_info.max):
        return None
    out = float(value)
    return out if math.isfinite(out) else None


def resolve_wire_frame_ts(frame: Frame | None) -> float | None:
    """Return the client-clock timestamp to send on wire commands and annotations.

    Prefers the hardware capture instant (`meta["captured"]`) when present so
    client Gate 1 (`FinalReviewGate`) evaluates true capture causality even if
    the frame ages out of local history. Falls back to `meta["client_ts"]` and
    never substitutes a server clock.
    """
    if frame is None:
        return None
    meta = getattr(frame, "meta", None)
    if not isinstance(meta, dict):
        return None
    captured = _valid_nonneg_client_ts(meta.get("captured"))
    if captured is not None:
        return captured
    return _valid_nonneg_client_ts(meta.get("client_ts"))


def command_ack_timeout_s(verb: str, *, wait_ms: float | None = None) -> float:
    """Verb-tiered timeout (seconds) when awaiting a client command receipt."""
    if verb == "open":
        return 15.0
    if verb == "drag":
        return 12.0
    if verb == "copy":
        return 10.0
    if verb == "wait":
        ms = max(0.0, float(wait_ms or 0.0))
        return min(30.0, max(8.0, ms / 1000.0 + 5.0))
    return 8.0


@dataclass(frozen=True)
class ActionClockAnchor:
    """Causal anchor captured when the client acknowledges a mutating action."""

    source_seq: int
    acknowledged_at: float
    client_at: float | None
    verb: str
    click_norm: tuple[int, int] | None = None
    frame_size: tuple[int, int] | None = None

    def is_proven_post_action(self, frame: Frame) -> bool:
        """True only when client metadata proves capture happened strictly after dispatch."""
        if frame.seq <= self.source_seq or self.client_at is None:
            return False
        meta = frame.meta
        if not meta.get("meta_received"):
            return False
        captured = _valid_nonneg_client_ts(meta.get("captured"))
        return captured is not None and captured > self.client_at

    def classify(self, frame: Frame | None) -> FrameCausality:
        """Classify `frame` relative to this action anchor."""
        if frame is None or frame.seq <= self.source_seq:
            return FrameCausality.PRE_ACTION_STALE
        if self.client_at is not None:
            if self.is_proven_post_action(frame):
                return FrameCausality.PROVEN_POST_ACTION
            captured = _valid_nonneg_client_ts(frame.meta.get("captured"))
            if captured is not None and captured <= self.client_at:
                return FrameCausality.PRE_ACTION_STALE
            if not frame.meta.get("meta_received"):
                return FrameCausality.PRE_ACTION_STALE
            if shows_after(frame, self.acknowledged_at, self.client_at):
                return FrameCausality.ARRIVAL_POST_ACTION
            return FrameCausality.PRE_ACTION_STALE
        if shows_after(frame, self.acknowledged_at, None):
            return FrameCausality.ARRIVAL_POST_ACTION
        return FrameCausality.PRE_ACTION_STALE

    def is_post_action(self, frame: Frame | None) -> bool:
        return self.classify(frame) in (
            FrameCausality.PROVEN_POST_ACTION,
            FrameCausality.ARRIVAL_POST_ACTION,
        )


class PostActionBarrier:
    """Per-turn causal barrier linking the last dispatched action to the next model frame."""

    def __init__(self) -> None:
        self.anchor: ActionClockAnchor | None = None
        self.observed_frame: Frame | None = None

    def clear(self) -> None:
        self.anchor = None
        self.observed_frame = None

    def record_dispatched(
        self,
        *,
        source_seq: int,
        acknowledged_at: float,
        client_at: float | None,
        verb: str,
        click_norm: tuple[int, int] | None = None,
        frame_size: tuple[int, int] | None = None,
        observed_frame: Frame | None = None,
    ) -> ActionClockAnchor:
        anchor = ActionClockAnchor(
            source_seq=source_seq,
            acknowledged_at=acknowledged_at,
            client_at=client_at,
            verb=verb,
            click_norm=click_norm,
            frame_size=frame_size,
        )
        self.anchor = anchor
        self.observed_frame = observed_frame if anchor.is_post_action(observed_frame) else None
        return anchor

    def classify(self, frame: Frame | None) -> FrameCausality:
        if self.anchor is None:
            return FrameCausality.UNBOUND
        return self.anchor.classify(frame)

    def needs_fresh_wait(self, candidate: Frame | None) -> bool:
        """True when an in-flight pre-action frame is sitting at the head of the ring."""
        if self.anchor is None or self.anchor.client_at is None or candidate is None:
            return False
        return self.classify(candidate) == FrameCausality.PRE_ACTION_STALE and candidate.seq > self.anchor.source_seq

    def is_post_action(self, frame: Frame | None) -> bool:
        if self.anchor is None:
            return frame is not None
        return self.anchor.is_post_action(frame)

    def stale_frame_warning(self, frame: Frame | None) -> str:
        """Return an explicit model note when the frame predates the last acknowledged action."""
        if self.anchor is None or frame is None:
            return ""
        if self.classify(frame) != FrameCausality.PRE_ACTION_STALE:
            return ""
        # Only emit the strong pre-action warning when client timing explicitly
        # proves an in-flight frame predates the click (or when the ring never
        # advanced after a click with client timing).
        if self.anchor.client_at is not None and frame.seq > self.anchor.source_seq:
            return (
                "[帧因果提醒] 当前画面采集于上一步动作完成之前，并非动作后的界面结果。"
                "切勿因为画面看似未变化而盲目重复点击，请先输出 wait 300 或 inspect 获取动作后最新画面。"
            )
        return ""

    def step_tag(self, frame: Frame | None) -> str:
        """Compact causality tag for the step header (strictly free of pixel dimensions)."""
        if frame is None:
            return ""
        causality = self.classify(frame)
        if causality == FrameCausality.PROVEN_POST_ACTION:
            return f"seq={frame.seq} post_action=proven"
        if causality == FrameCausality.PRE_ACTION_STALE and self.anchor is not None:
            return f"seq={frame.seq} post_action=pending"
        return f"seq={frame.seq}"


class ReplayLockState:
    """Single owner for unconfirmed/unknown action deduplication within and across turns."""

    def __init__(self) -> None:
        self._lines: set[str] = set()
        self._norm_keys: set[str] = set()
        self._unconfirmed: str = ""

    @property
    def unconfirmed(self) -> str:
        return self._unconfirmed

    @unconfirmed.setter
    def unconfirmed(self, value: str) -> None:
        self._unconfirmed = value

    def is_locked(self, line_key: str, norm_key: str | None = None) -> bool:
        return line_key in self._lines or (norm_key is not None and norm_key in self._norm_keys)

    def lock(self, line_key: str, norm_key: str | None = None, *, unconfirmed: str = "") -> None:
        if line_key:
            self._lines.add(line_key)
        if norm_key is not None:
            self._norm_keys.add(norm_key)
        if unconfirmed:
            self._unconfirmed = unconfirmed

    def unlock(self, line_key: str, norm_key: str | None = None, *, clear_unconfirmed: bool = False) -> None:
        self._lines.discard(line_key)
        if norm_key is not None:
            self._norm_keys.discard(norm_key)
        if clear_unconfirmed:
            self._unconfirmed = ""

    def clear_unconfirmed(self) -> None:
        self._unconfirmed = ""

    def reset(self) -> None:
        self._lines.clear()
        self._norm_keys.clear()
        self._unconfirmed = ""
