"""Causal frame barrier, replay lock state, and wire-timing primitives for StarDive CUA.

Consolidates per-turn action/frame synchronization logic into one pure-memory module:
- `command_ack_timeout_s`: verb-tiered client receipt timeout replacing a flat 30 s stall.
- `is_proven_post_action_frame`: checks whether client capture metadata proves a frame
  was captured strictly after action dispatch.
- `ActionClockAnchor` / `FrameCausality` / `PostActionBarrier`: classifies candidate
  frames against the last acknowledged mutating action so in-flight pre-action frames
  cannot masquerade as post-action observations.
- `ReplayLockState`: owns unknown/unconfirmed action deduplication across main and
  fast-lane dispatch.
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


def is_proven_post_action_frame(
    frame: Frame | None,
    *,
    source_seq: int,
    client_at: float | None,
) -> bool:
    """True only when client metadata proves capture happened strictly after dispatch."""
    if frame is None or frame.seq <= source_seq or client_at is None:
        return False
    meta = getattr(frame, "meta", None)
    if not isinstance(meta, dict) or not meta.get("meta_received"):
        return False
    captured = _valid_nonneg_client_ts(meta.get("captured"))
    return captured is not None and captured > client_at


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

    def is_proven_post_action(self, frame: Frame) -> bool:
        """True only when client metadata proves capture happened strictly after dispatch."""
        return is_proven_post_action_frame(frame, source_seq=self.source_seq, client_at=self.client_at)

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

    def clear(self) -> None:
        self.anchor = None

    def record_dispatched(
        self,
        *,
        source_seq: int,
        acknowledged_at: float,
        client_at: float | None,
    ) -> ActionClockAnchor:
        anchor = ActionClockAnchor(
            source_seq=source_seq,
            acknowledged_at=acknowledged_at,
            client_at=client_at,
        )
        self.anchor = anchor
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
        """Return an explicit model note when the frame predates or has not proven post-action capture."""
        if self.anchor is None or frame is None:
            return ""
        if self.classify(frame) != FrameCausality.PRE_ACTION_STALE:
            return ""
        if self.anchor.client_at is not None and frame.seq > self.anchor.source_seq:
            captured = _valid_nonneg_client_ts(frame.meta.get("captured"))
            if captured is not None and captured <= self.anchor.client_at:
                return (
                    "[帧因果提醒] 当前画面采集于上一步动作完成之前，并非动作后的界面结果。"
                    "切勿因为画面看似未变化而盲目重复点击，请先输出 wait 300 或 inspect 获取动作后最新画面。"
                )
            return (
                "[帧因果提醒] 当前画面采集时间尚未确认，可能并非动作后的最终结果。"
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
        # This stops other writes too, including commands with different
        # coordinates or verbs. Observation cannot resolve a lost press.
        self.writes_blocked = False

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
        self.writes_blocked = False


_MAX_TRACE_MS = 999_999_999
_MAX_FSEQ = 0xFFFF_FFFF


def _delta_ms(start: object, end: object) -> int | None:
    """Compute a non-negative integer millisecond delta within one monotonic clock domain."""
    s = _valid_nonneg_client_ts(start)
    e = _valid_nonneg_client_ts(end)
    if s is None or e is None or e < s:
        return None
    delta_ms = (e - s) * 1000.0
    if not math.isfinite(delta_ms):
        return None
    ms = int(round(delta_ms))
    return min(ms, _MAX_TRACE_MS) if ms >= 0 else None


@dataclass
class StepDispatchClock:
    """Step-local single-writer capture of the first dispatched OS action timestamps."""

    first_dispatch_t: float | None = None
    first_ack_t: float | None = None
    first_client_at: float | None = None

    def record(
        self,
        *,
        dispatch_t: float | None,
        ack_t: float | None,
        client_at: float | None,
    ) -> None:
        if self.first_dispatch_t is not None:
            return
        self.first_dispatch_t = dispatch_t
        self.first_ack_t = ack_t
        self.first_client_at = client_at


@dataclass(frozen=True)
class StepStageTiming:
    """Single-clock-domain latency breakdown anchored to one captured frame sequence.

    Client-clock metrics (`cap_send_ms`, `send_inj_ms`, `cap_inj_ms`) subtract only
    timestamps produced on the client's monotonic `SessionClock`. Gateway-clock metrics
    (`frame_age_ms`, `prep_ms`, `submit_tok_ms`, `ttft_ms`, `tok_ready_ms`,
    `disp_ack_ms`, `dur_ms`) subtract only timestamps produced on the gateway's own
    monotonic clock:
    - `submit_tok_ms`: gateway `model_submit_t` (including connect/upload) to first token.
    - `ttft_ms`: model adapter `commit` to first token (aligned with `ev=step`).
    - `disp_ack_ms`: dispatch channel total (pre-dispatch gate + wire + client ACK).
    """

    fseq: int | None = None
    cap_send_ms: int | None = None
    frame_age_ms: int | None = None
    prep_ms: int | None = None
    submit_tok_ms: int | None = None
    ttft_ms: int | None = None
    tok_ready_ms: int | None = None
    disp_ack_ms: int | None = None
    send_inj_ms: int | None = None
    cap_inj_ms: int | None = None
    dur_ms: int | None = None

    def to_trace_fields(self) -> dict[str, int]:
        fields: dict[str, int] = {}
        if type(self.fseq) is int and 0 <= self.fseq <= _MAX_FSEQ:
            fields["fseq"] = self.fseq
        for key in (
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
        ):
            val = getattr(self, key)
            if type(val) is int and val >= 0:
                fields[key] = min(val, _MAX_TRACE_MS)
        return fields


def compute_step_stage_timing(
    *,
    frame: Frame | None,
    step_session_t: float | None,
    step_t0: float | None,
    model_submit_t: float | None,
    first_tok_t: float | None,
    first_ready_t: float | None,
    step_end_t: float | None,
    dispatch: StepDispatchClock | None = None,
    adapter_ttft_ms: float | None = None,
) -> StepStageTiming:
    """Build a content-free `StepStageTiming` without ever subtracting across clock domains."""
    meta = getattr(frame, "meta", None) if frame is not None else None
    captured = meta.get("captured") if isinstance(meta, dict) else None
    client_ts = meta.get("client_ts") if isinstance(meta, dict) else None
    frame_t = getattr(frame, "t", None) if frame is not None else None
    raw_seq = getattr(frame, "seq", None) if frame is not None else None
    fseq = raw_seq if type(raw_seq) is int and 0 <= raw_seq <= _MAX_FSEQ else None

    submit_tok_ms = _delta_ms(model_submit_t, first_tok_t)
    valid_first_tok_t = first_tok_t if (model_submit_t is None or submit_tok_ms is not None) else None
    ttft_ms: int | None = None
    valid_adapter_ttft = _valid_nonneg_client_ts(adapter_ttft_ms)
    if valid_adapter_ttft is not None and valid_adapter_ttft > 0.0:
        ttft_ms = min(int(round(valid_adapter_ttft)), _MAX_TRACE_MS)

    first_dispatch_t = dispatch.first_dispatch_t if dispatch is not None else None
    first_ack_t = dispatch.first_ack_t if dispatch is not None else None
    first_client_at = dispatch.first_client_at if dispatch is not None else None

    return StepStageTiming(
        fseq=fseq,
        cap_send_ms=_delta_ms(captured, client_ts),
        frame_age_ms=_delta_ms(frame_t, step_session_t),
        prep_ms=_delta_ms(step_t0, model_submit_t),
        submit_tok_ms=submit_tok_ms,
        ttft_ms=ttft_ms,
        tok_ready_ms=_delta_ms(valid_first_tok_t, first_ready_t),
        disp_ack_ms=_delta_ms(first_dispatch_t, first_ack_t),
        send_inj_ms=_delta_ms(client_ts, first_client_at),
        cap_inj_ms=_delta_ms(captured, first_client_at),
        dur_ms=_delta_ms(step_t0, step_end_t),
    )
