"""A repeated assertion must not turn a dispatched input into a verified result."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import brain_host
import pytest
from test_form_focus_and_roi_reliability import _ScriptedRealtimeAdapter
from test_qwen_live_text_input import _jpeg

from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import HEADER, Session

_CASE = json.loads(
    (Path(__file__).resolve().parents[1] / "protocol/client-contract/no_change_completion_cases.json").read_text(
        "utf-8"
    )
)
_CLAIM = "done 已切换到列表视图"


class _Screen:
    """In-memory command acknowledgements and stable full or cropped frames."""

    def __init__(self, *, change_key=False, readback=False):
        self.commands = []
        self.requests = []
        self.messages = []
        self.change_key = change_key
        self.readback = readback
        self.changed = False
        self.seq = 0

    async def frame(self, *, inspect=False, region=None, changed=False):
        self.seq += 1
        full_size = (1376 + 64 * self.seq, 864 + 40 * self.seq)
        w, h = (992, 640) if region else (full_size if inspect else (1024, 640))
        ts = self.session.clock.now() + 0.01
        data = dict(seq=self.seq, width=w, height=h, display=1, scale=2, captured=ts)
        data.update(diff_tiles=[[10, 500, 90, 200, 200]] if changed else [], diff_tile_overflow=changed)
        if region:
            data["crop_region"] = [float(v) for v in region]
        image = _jpeg(w, h, (160, 170, 180) if self.changed else (25, 35, 45))
        self.session.media(HEADER.pack(1, ts, self.seq) + image)
        await self.session.receive(
            json.dumps({"type": "media.frame.meta", "id": f"m_{self.seq}", "ts": ts, "data": data})
        )

    async def ack(self, item):
        line = item["line"]
        observed = {"via": "hid-events", "posted": "1"}
        if self.readback and line.startswith("type "):
            observed["ax_result"] = "insertion_verified"
        result = {"cmd_id": item["cmd_id"], "ok": True, "observed": observed}
        await self.session.receive(json.dumps({"type": "computer.command.results", "data": {"results": [result]}}))
        changed = self.change_key and line.startswith("press ")
        self.changed |= changed
        await self.frame(changed=changed)

    async def send(self, raw):
        message = json.loads(raw)
        event, data = message["type"], message.get("data", {})
        if event == "frame.request":
            self.requests.append(data.get("region"))
            asyncio.create_task(self.frame(inspect=True, region=data.get("region")))
        elif event == "computer.commands":
            for item in data["cmds"]:
                self.commands.append(item["line"])
                asyncio.create_task(self.ack(item))
        elif event in ("say", "error") or (event == "live.transcript" and data.get("role") == "agent"):
            self.messages.append((event, data))


def _run(
    monkeypatch,
    replies,
    *,
    host="macos",
    roi=True,
    standalone=False,
    goal=None,
    budget=12,
    interrupt=None,
    foreground=None,
    **options,
):
    brain_host.as_brain_host(monkeypatch, host)

    async def run():
        screen = _Screen(**options)
        session = screen.session = Session(Config(stt="none", provider="fake:scripted", decider="local"), screen)
        session.platform = host
        session.mode = "drive"
        session.modes.add("drive")
        session.capture_mode = "screen"
        session.local = False
        session.owner = True
        session.owner_proof = "verified"
        session.displays = {1: {"id": 1, "width_pt": 1440, "height_pt": 900, "scale": 2, "origin": [0, 0]}}
        if roi:
            session.capabilities.update({"frame.inspect", "frame.inspect.region"})
        adapter = screen.adapter = _ScriptedRealtimeAdapter([line + "\n" for line in replies])
        agent = screen.agent = QwenDirectLiveAgent(
            session, adapter=adapter, db_path=":memory:", max_steps=budget, heartbeat_s=0.1
        )
        if standalone:
            session._qwen_text_agent = agent
        else:
            session.live = agent
        monkeypatch.setattr(session, "record_fastbrain_task", AsyncMock())
        monkeypatch.setattr(agent, "_consult_visual_strategy_advisor", AsyncMock(return_value=None))
        monkeypatch.setattr(agent, "_resolve_visual_advisor", lambda: None)
        monkeypatch.setattr(agent, "_emit_diag_trace", Mock(wraps=agent._emit_diag_trace))
        original = adapter.stream_turn

        async def stream(**kwargs):
            if foreground and "no_change_done_retry" in kwargs["user_text"]:
                session.state = {"frontmost_app": foreground, "frontmost_bundle": "test.app"}
                agent._opened = (foreground, "test.app")
            if interrupt and "no_change_done_retry" in kwargs["user_text"]:
                if interrupt == "takeover":
                    agent._last_takeover_scope = "input"
                    agent.cancel_tools()
                else:
                    agent._interrupt_for_voice(stop=True)
                return
            assert adapter._replies, "the supplied script ended before the turn stopped"
            async for chunk in original(**kwargs):
                yield chunk

        monkeypatch.setattr(adapter, "stream_turn", stream)
        try:
            await agent.start()
            await screen.frame()
            await agent._run_utterance(None, goal or _CASE["goal"], text_input=True)
            trace = [call.kwargs for call in agent._emit_diag_trace.call_args_list]
            screen.outcome = [row["outcome"] for row in trace if row.get("ev") == "turn_end"]
            screen.receipts = [r for row in trace if row.get("ev") == "step" for r in row["rcpt"]]
            screen.status = agent.context.primary_goal.status
            screen.history = list(agent.context.dialogue_history)
            assert len(adapter.texts) == len(replies), screen.receipts
            return screen
        finally:
            await agent.close()

    return asyncio.run(run())


def _assert_incomplete(screen, *, standalone=False, message=None):
    assert screen.outcome == [_CASE["status"]]
    assert screen.status == _CASE["status"]
    assert not screen.history
    screen.session.record_fastbrain_task.assert_not_awaited()
    assert len(screen.messages) == 1
    event, data = screen.messages[0]
    if standalone:
        assert event == "error" and data["code"] == "task" and data["terminal"]
        assert data["message"] == (message or _CASE["notice"])
    else:
        assert event == "live.transcript" and data["final"] is False
        assert data["text"] == (message or _CASE["notice"])


@pytest.mark.parametrize("host", ["macos", "windows"])
@pytest.mark.parametrize("claims", _CASE["claims"])
def test_static_crop_rejects_repeated_claims_even_across_wait_inspect_and_prose(monkeypatch, host, claims):
    result = _run(monkeypatch, _CASE["crop_click"] + claims, host=host)
    assert result.commands == ["click 154 70"]
    assert result.receipts[1] == "click->dispatched_no_visual_change"
    assert sum("no_change_done_retry" in r for r in result.receipts) == _CASE["extra_observations"]
    assert result.requests[-1] is None
    _assert_incomplete(result)


@pytest.mark.parametrize("budget", [3, 8])
@pytest.mark.parametrize("prefix", ["done ", "answer ", ""])
def test_fullscreen_retry_never_extends_budget_or_turns_into_success(monkeypatch, budget, prefix):
    replies = _CASE["full_clicks"] + [prefix + "已经切换到列表视图", "done 已确认切换到列表视图"][: budget - 2]
    result = _run(monkeypatch, replies, roi=False, budget=budget, standalone=True)
    assert len(result.commands) == 2 and result.requests == []
    assert sum("no_change_done_retry" in r for r in result.receipts) == int(budget > 3)
    _assert_incomplete(result, standalone=True)


def test_one_ordinary_fullscreen_click_is_outside_recovery(monkeypatch):
    result = _run(monkeypatch, [_CASE["full_clicks"][0], _CLAIM], roi=False)
    assert result.receipts == ["click->dispatched_no_visual_change", "done->done"]
    assert result.status == "done"


def test_vague_assessment_is_not_proof_and_does_not_prompt_another_click(monkeypatch):
    result = _run(monkeypatch, _CASE["crop_click"] + ["done 已核对"])
    assert result.commands == ["click 154 70"]
    assert len(result.requests) == 2
    _assert_incomplete(result)


def test_automatic_return_to_fullscreen_already_provided_the_followup(monkeypatch):
    replies = ["click 450 500", "click 480 500", "click 510 500", "click 540 500", "done 完成"]
    result = _run(monkeypatch, replies)
    assert len(result.commands) == 3
    assert [r is not None for r in result.requests] == [True, True, True, False]
    _assert_incomplete(result)


def test_fullscreen_blocker_does_not_create_a_success(monkeypatch):
    replies = _CASE["full_clicks"] + ["done " + _CASE["blocker"]]
    result = _run(monkeypatch, replies, roi=False)
    _assert_incomplete(result, message=_CASE["blocker"])


def test_effect_does_not_replenish_the_turns_extra_observation(monkeypatch):
    replies = _CASE["crop_click"] + [_CLAIM, "key ctrl+l"] + _CASE["crop_click"] + [_CLAIM]
    result = _run(monkeypatch, replies, change_key=True)
    assert result.receipts.count("done->no_change_done_retry") == 1
    assert result.receipts[3] == "key->dispatched_check_new_frame"
    assert result.receipts[-2] == "click->dispatched_no_visual_change"
    _assert_incomplete(result)


@pytest.mark.parametrize("change_key", [False, True])
def test_followup_key_keeps_fullscreen_hires_check_and_needs_real_change(monkeypatch, change_key):
    replies = _CASE["crop_click"] + [_CLAIM, "key ctrl+l", _CLAIM, _CLAIM]
    result = _run(monkeypatch, replies, change_key=change_key)
    assert result.commands == ["click 154 70", "press control+l"]
    assert result.requests[-2:] == [None, None]
    assert result.receipts[2] == "done->no_change_done_retry"
    assert result.receipts[-2] == "done->done_needs_hires_verify"
    if change_key:
        assert result.receipts[3] == "key->dispatched_check_new_frame"
        assert result.status == "done" and len(result.history) == 1
    else:
        assert result.receipts[3] == "key->dispatched_no_visual_change"
        _assert_incomplete(result)


@pytest.mark.parametrize("prior_claim", [False, True])
def test_blocker_is_reported_verbatim_without_success_or_an_extra_click(monkeypatch, prior_claim):
    replies = _CASE["crop_click"] + ([_CLAIM] if prior_claim else []) + ["done " + _CASE["blocker"]]
    result = _run(monkeypatch, replies)
    assert result.commands == ["click 154 70"]
    _assert_incomplete(result, message=_CASE["blocker"])


def test_verified_field_readback_survives_unchanged_pixels(monkeypatch):
    replies = _CASE["crop_click"] + ["done 已输入", "type Sample", "done 已输入", "done 已输入"]
    result = _run(monkeypatch, replies, goal="输入 Sample", readback=True)
    assert result.receipts[3] == "type->field_value_verified"
    assert result.status == "done" and len(result.history) == 1
    assert result.requests[-2:] == [None, None]


def test_readonly_question_still_returns_its_answer(monkeypatch):
    result = _run(monkeypatch, ["answer 已经是列表视图。"], goal="只读，当前是列表视图吗？")
    assert not result.commands and result.status == "done"
    assert result.messages == [("say", {"text": "已经是列表视图。"})]


def test_target_already_confirmed_in_foreground_requires_no_second_launch(monkeypatch):
    claim = "done 已打开 Example"
    replies = _CASE["full_clicks"] + [claim, "open Example", claim]
    result = _run(monkeypatch, replies, goal="点击图标切换到 Example 应用", foreground="Example", roi=False)
    assert result.receipts[-2:] == ["open->already_open_foreground", "done->done"]
    assert len(result.commands) == 2
    assert result.status == "done" and len(result.history) == 1


@pytest.mark.parametrize("interrupt", ["stop", "takeover"])
def test_stop_during_fullscreen_recovery_prevents_late_reply_and_history(monkeypatch, interrupt):
    result = _run(monkeypatch, _CASE["crop_click"] + [_CLAIM], interrupt=interrupt)
    assert result.outcome == ["cancelled"]
    assert result.status == ("paused" if interrupt == "takeover" else "cancelled")
    assert result.commands == ["click 154 70"]
    assert not result.messages and not result.history
    result.session.record_fastbrain_task.assert_not_awaited()
