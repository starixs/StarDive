"""Live feedback must explain the real failure reason, without echoing raw commands."""

import asyncio
from types import SimpleNamespace

import pytest

from freefall.live.seed_agent import (
    _ActionFeedback,
    _MAX_PREFLIGHT_RETRIES,
    _UNCONFIRMED,
    _failure_reason,
    SeedRealtimeAgent,
)


@pytest.mark.parametrize(
    "result, expected",
    [
        ({"ok": False, "error": "no_target_app", "done": []}, "点击位置没有可操作的窗口"),
        (
            {
                "ok": False,
                "error": "click 145 147 (failed: no_target_app)",
                "done": ["click 145 147 (failed: no_target_app)"],
            },
            "点击位置没有可操作的窗口",
        ),
        ({"ok": False, "error": "stale_view"}, "画面已更新"),
        ({"ok": False, "error": "invalid_cua_program", "done": []}, "操作脚本格式有误"),
        ({"ok": False, "error": "read_only_display"}, "目标屏幕为只读"),
        ({"ok": False, "error": "unknown_future_code"}, "未能确认操作结果"),
        (None, "未能确认操作结果"),
    ],
)
def test_failure_reason_maps_known_codes(result, expected):
    assert expected in _failure_reason(result)


def test_failure_reason_never_echoes_raw_command_text():
    reason = _failure_reason({"ok": False, "error": "click 901 233 (failed: something secret)"})
    assert "901" not in reason
    assert "secret" not in reason
    assert reason == _UNCONFIRMED


def test_quoted_command_text_never_becomes_the_failure_code():
    """Hold the trailing outcome fixed and vary only what the command quoted:
    the reason must follow the outcome, never a code-looking word inside quotes."""
    from freefall.live.seed_agent import _error_code_any

    for quoted in ("plain", "stale_view", "post_permission_denied", "no_target_app"):
        receipt = f'type "{quoted}" (error: insertion_unverified)'
        assert _error_code_any(receipt) == "insertion_unverified"
        for result in (
            {"ok": False, "done": [receipt], "error": receipt},
            {"ok": False, "done": [], "error": receipt},
        ):
            reason = _failure_reason(result)
            assert reason == "输入结果未确认，请先核对当前画面。"
            assert "画面已更新" not in reason and "权限不足" not in reason


def test_unconfirmed_notifies_once_and_blocks_further_replies():
    fb = _ActionFeedback()
    first = fb.unconfirmed(
        {"ok": False, "done": ["click 1 2 (failed: no_target_app)"], "error": "click 1 2 (failed: no_target_app)"}
    )
    assert "点击位置没有可操作的窗口" in first
    assert fb.wait_for_user is True
    assert fb.unconfirmed({"ok": False, "error": "stale_view"}) == ""


def _fake_agent():
    emitted = []

    async def emit(kind, **data):
        emitted.append((kind, data))

    agent = SimpleNamespace(
        backend=SimpleNamespace(response_id="r1"),
        closed=False,
        _superseded=False,
        _mode="drive",
        _native=False,
        playing_until=0,
        _feedback=_ActionFeedback(pending=set()),
        s=SimpleNamespace(live=None, emit=emit, clock=SimpleNamespace(now=lambda: 0)),
    )
    agent.s.live = agent
    return agent, emitted


def test_preflight_rejections_let_model_self_correct_before_canned_notice():
    agent, emitted = _fake_agent()
    result = {"ok": False, "done": [], "error": "invalid_cua_program"}
    for attempt in range(_MAX_PREFLIGHT_RETRIES):
        asyncio.run(SeedRealtimeAgent._report_unconfirmed(agent, result))
        assert emitted == []
        assert agent._feedback.notified is False
        assert agent._feedback.withhold is False
        assert agent._feedback.preflight_retries == attempt + 1

    asyncio.run(SeedRealtimeAgent._report_unconfirmed(agent, result))
    assert len(emitted) == 1
    assert emitted[0][0] == "live.transcript"
    assert "操作脚本格式有误" in emitted[0][1]["text"]
    assert agent._feedback.notified is True
    assert agent._feedback.withhold is True


def test_dispatched_failure_is_not_deferred():
    agent, emitted = _fake_agent()
    result = {"ok": False, "done": ["click 145 147 (failed: no_target_app)"], "error": "no_target_app"}
    asyncio.run(SeedRealtimeAgent._report_unconfirmed(agent, result))
    assert len(emitted) == 1
    assert "点击位置没有可操作的窗口" in emitted[0][1]["text"]
    assert agent._feedback.wait_for_user is True


def test_blocked_repeat_is_deferred_then_explained_not_generic():
    from freefall.live.seed_agent import _REPEATED_HINT

    result = {
        "ok": False,
        "done": [],
        "not_repeated": True,
        "error": "Already acknowledged. Check the visible result before trying again.",
    }
    assert _failure_reason(result) == _REPEATED_HINT
    assert _REPEATED_HINT != _UNCONFIRMED and "没有再执行" in _REPEATED_HINT
    agent, emitted = _fake_agent()
    for _ in range(_MAX_PREFLIGHT_RETRIES):
        asyncio.run(SeedRealtimeAgent._report_unconfirmed(agent, result))
    assert emitted == []
    asyncio.run(SeedRealtimeAgent._report_unconfirmed(agent, result))
    assert len(emitted) == 1 and emitted[0][1]["text"] == _REPEATED_HINT
    assert agent._feedback.notified is True


def test_prefixed_stale_error_counts_as_preflight_and_maps_reason():
    result = {"ok": False, "error": "stale_view: frame 9 expired", "done": []}
    assert "画面已更新" in _failure_reason(result)
    agent, emitted = _fake_agent()
    for attempt in range(_MAX_PREFLIGHT_RETRIES):
        asyncio.run(SeedRealtimeAgent._report_unconfirmed(agent, result))
        assert agent._feedback.preflight_retries == attempt + 1
    assert emitted == []
    asyncio.run(SeedRealtimeAgent._report_unconfirmed(agent, result))
    assert len(emitted) == 1
    assert "画面已更新" in emitted[0][1]["text"]
    # A preflight miss posted nothing: after a fresh VIEW the same response may continue.
    assert agent._feedback.wait_for_user is False


def test_invalid_cua_program_carries_model_facing_hint():
    from freefall.live.seed_agent import _INVALID_CUA_HINT

    assert "cua.open" in _INVALID_CUA_HINT and "未执行" in _INVALID_CUA_HINT
