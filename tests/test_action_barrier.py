"""Behavior tests for the StarDive causal frame barrier and replay lock state."""

import math

import pytest

from freefall.stardive.action_barrier import (
    ActionClockAnchor,
    FrameCausality,
    PostActionBarrier,
    ReplayLockState,
    command_ack_timeout_s,
    is_proven_post_action_frame,
)
from freefall.types import Frame


def _frame(seq: int, t: float, *, captured=None, client_ts=None, meta_received: bool = True) -> Frame:
    meta: dict[str, object] = {"meta_received": meta_received}
    if captured is not None:
        meta["captured"] = captured
    if client_ts is not None:
        meta["client_ts"] = client_ts
    return Frame(jpeg=b"x", width=640, height=400, t=t, seq=seq, meta=meta)


def test_is_proven_post_action_frame_requires_valid_strictly_later_captured():
    assert not is_proven_post_action_frame(None, source_seq=1, client_at=2.0)
    assert not is_proven_post_action_frame(_frame(1, 3.0, captured=2.5), source_seq=1, client_at=2.0)
    assert not is_proven_post_action_frame(_frame(2, 3.0, captured=2.5), source_seq=1, client_at=None)
    assert not is_proven_post_action_frame(
        _frame(2, 3.0, captured=2.5, meta_received=False), source_seq=1, client_at=2.0
    )
    assert not is_proven_post_action_frame(_frame(2, 3.0, captured=2.0), source_seq=1, client_at=2.0)
    assert not is_proven_post_action_frame(_frame(2, 3.0, captured=True), source_seq=1, client_at=0.5)
    assert not is_proven_post_action_frame(_frame(2, 3.0, captured=math.nan), source_seq=1, client_at=0.5)
    assert is_proven_post_action_frame(_frame(2, 3.0, captured=2.01), source_seq=1, client_at=2.0)


def test_command_ack_timeout_is_tiered_by_verb():
    assert command_ack_timeout_s("click") == 8.0
    assert command_ack_timeout_s("type") == 8.0
    assert command_ack_timeout_s("copy") == 10.0
    assert command_ack_timeout_s("drag") == 12.0
    assert command_ack_timeout_s("open") == 15.0
    assert command_ack_timeout_s("wait", wait_ms=500) == 8.0
    assert command_ack_timeout_s("wait", wait_ms=10_000) == 15.0
    assert command_ack_timeout_s("wait", wait_ms=90_000) == 30.0


def test_anchor_rejects_inflight_pre_action_frame_even_with_higher_seq_and_arrival():
    anchor = ActionClockAnchor(source_seq=10, acknowledged_at=2.0, client_at=2.0)

    # Original pre-action frame -> stale
    assert anchor.classify(_frame(10, 1.9, captured=1.8)) == FrameCausality.PRE_ACTION_STALE
    # Higher seq & arrived after ACK, but hardware captured BEFORE click -> stale!
    inflight_old = _frame(11, 2.05, captured=1.95, client_ts=2.02)
    assert anchor.classify(inflight_old) == FrameCausality.PRE_ACTION_STALE
    assert not anchor.is_post_action(inflight_old)
    # Captured at exact click instant (tie) -> still not strictly after click
    assert anchor.classify(_frame(11, 2.05, captured=2.0)) == FrameCausality.PRE_ACTION_STALE
    # Metadata not received yet while client_at is known -> treated as pending/stale, not proven
    assert anchor.classify(_frame(11, 2.05, meta_received=False)) == FrameCausality.PRE_ACTION_STALE
    # Strictly after click with metadata received -> proven post-action
    fresh = _frame(12, 2.15, captured=2.08, client_ts=2.12)
    assert anchor.classify(fresh) == FrameCausality.PROVEN_POST_ACTION
    assert anchor.is_proven_post_action(fresh)
    assert anchor.is_post_action(fresh)


def test_anchor_falls_back_to_arrival_time_when_client_at_is_absent():
    anchor = ActionClockAnchor(source_seq=5, acknowledged_at=3.0, client_at=None)
    assert anchor.classify(_frame(5, 3.5)) == FrameCausality.PRE_ACTION_STALE
    assert anchor.classify(_frame(6, 2.9)) == FrameCausality.PRE_ACTION_STALE
    assert anchor.classify(_frame(6, 3.1)) == FrameCausality.ARRIVAL_POST_ACTION
    assert anchor.is_post_action(_frame(6, 3.1))


def test_post_action_barrier_distinguishes_proven_stale_vs_unconfirmed_meta_and_hides_pixels():
    barrier = PostActionBarrier()
    f1 = _frame(1, 1.0, captured=0.9)
    assert barrier.classify(f1) == FrameCausality.UNBOUND
    assert barrier.step_tag(f1) == "seq=1"
    assert barrier.stale_frame_warning(f1) == ""

    barrier.record_dispatched(source_seq=1, acknowledged_at=2.0, client_at=2.0)
    inflight_old = _frame(2, 2.04, captured=1.95)
    assert barrier.needs_fresh_wait(inflight_old)
    assert barrier.step_tag(inflight_old) == "seq=2 post_action=pending"
    warning = barrier.stale_frame_warning(inflight_old)
    assert "采集于上一步动作完成之前" in warning
    assert "640" not in warning and "400" not in warning

    no_meta = _frame(2, 2.04, meta_received=False)
    unknown_warning = barrier.stale_frame_warning(no_meta)
    assert "采集时间尚未确认" in unknown_warning
    assert "采集于上一步动作完成之前" not in unknown_warning

    fresh = _frame(3, 2.20, captured=2.10)
    assert not barrier.needs_fresh_wait(fresh)
    assert barrier.step_tag(fresh) == "seq=3 post_action=proven"
    assert barrier.stale_frame_warning(fresh) == ""


def test_replay_lock_state_locks_unlocks_and_resets_both_keys():
    lock = ReplayLockState()
    assert not lock.is_locked("click 320 200", "norm:click:500,500")
    lock.lock("click 320 200", "norm:click:500,500", unconfirmed="click->effect_unknown")
    assert lock.is_locked("click 320 200")
    # Resolution change produces a different pixel line, but norm_key still locks it.
    assert lock.is_locked("click 640 400", "norm:click:500,500")
    assert lock.unconfirmed == "click->effect_unknown"

    lock.unlock("click 320 200", "norm:click:500,500", clear_unconfirmed=True)
    assert not lock.is_locked("click 640 400", "norm:click:500,500")
    assert lock.unconfirmed == ""

    lock.lock('open "Safari"', unconfirmed="open->effect_unknown")
    lock.reset()
    assert not lock.is_locked('open "Safari"')
    assert lock.unconfirmed == ""


@pytest.mark.parametrize("bad_meta", [None, "not-a-dict"])
def test_is_proven_post_action_frame_handles_malformed_meta(bad_meta):
    f = Frame(jpeg=b"", width=10, height=10, t=1.0, seq=2)
    f.meta = bad_meta  # type: ignore[assignment]
    assert not is_proven_post_action_frame(f, source_seq=1, client_at=0.5)
