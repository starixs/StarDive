"""Use the actual Live command stream with synthetic UI responses and no desktop."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

import brain_host
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.ui_surface import CAP_UI_SURFACE
from test_qwen_live_text_input import _make_session, _StubAdapter

_FILE = Path(__file__).resolve().parents[1] / "protocol/client-contract/unsupported_ui_cases.json"
_CASES = json.loads(_FILE.read_text(encoding="utf-8"))["cases"]
_BAD = 'ui {"preset":"calculator","expression":"78+56-45"}'
_RAW = {"bad": _BAD, "bad-with-tail": _BAD + "\nclick 500 500\ndone 假结果"}


@pytest.mark.parametrize("platform", ["macos", "windows"])
@pytest.mark.parametrize("muted", [True, False])
@pytest.mark.parametrize("case", _CASES, ids=lambda case: case["id"])
def test_ui_rejection_keeps_answer_and_recovery_budget(monkeypatch, platform, muted, case):
    async def run():
        brain_host.as_brain_host(monkeypatch, platform)
        s, ws = _make_session(monkeypatch)
        s.platform = platform
        s.capabilities.add(CAP_UI_SURFACE)
        replies = [_RAW.get(line, line) + "\n" for line in case["lines"]]
        adapter = _StubAdapter([*replies, "done 未授权的下一次请求\n"])
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:", enable_roi_guard=False)
        try:
            if muted:
                s._qwen_text_agent = agent
                await agent.run_text_once("算一下 78+56-45")
            else:
                s.live = agent
                await agent.start()
                await agent._run_utterance(None, "算一下 78+56-45", text_input=True)
            assert len(adapter.turn_texts) == len(replies)
            assert "ui 指令参数无效" in adapter.turn_texts[1]
            assert not any(m["type"] == "computer.commands" for m in ws.messages)
            delivered = [m["data"]["text"] for m in ws.messages if m["type"] == "say"]
            if case["answer"] is not None:
                assert delivered == [case["answer"]]
            else:
                assert not delivered
                assert not agent.context.dialogue_history
                assert not any(m["data"].get("state") == "done" for m in ws.messages)
                if muted:
                    errors = [m["data"] for m in ws.messages if m["type"] == "error"]
                    assert len(errors) == 1 and errors[0]["terminal"]
                    assert "组件" in errors[0]["message"]
                else:
                    assert any(
                        m["type"] == "live.transcript"
                        and not m["data"].get("final")
                        and "组件" in m["data"].get("text", "")
                        for m in ws.messages
                    )
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("via", ["typed", "spoken", "readonly"])
def test_an_unsupported_preset_does_not_poison_the_next_question(monkeypatch, via):
    async def run():
        s, ws = _make_session(monkeypatch)
        s.capabilities.add(CAP_UI_SURFACE)
        s.readonly_mode = via == "readonly"
        adapter = _StubAdapter([_BAD + "\n", "done ok\n", "done 已完成\n", "done ok\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:", enable_roi_guard=False)
        try:
            await agent.start()
            if via == "spoken":
                await agent._run_utterance(bytes(6400), local_transcript="算一下 78+56-45")
            else:
                await agent._run_utterance(None, "算一下 78+56-45", text_input=True)
            assert len(adapter.turn_texts) == 3
            assert not any(m["type"] == "say" for m in ws.messages)
            assert not agent.context.dialogue_history
            await agent._run_utterance(None, "你好", text_input=True)
            assert len(adapter.turn_texts) == 4
            assert [m["data"]["text"] for m in ws.messages if m["type"] == "say"] == ["ok"]
            assert not any(m["type"] == "computer.commands" for m in ws.messages)
        finally:
            await s.close()

    asyncio.run(run())


def test_a_supported_component_clears_the_pending_rejection(monkeypatch):
    async def run():
        s, ws = _make_session(monkeypatch)
        s.capabilities.add(CAP_UI_SURFACE)
        valid = 'ui {"preset":"countdown","duration_s":10,"label":"测试"}\n'
        adapter = _StubAdapter([_BAD + "\n", valid, "done ok\n"])
        agent = s._qwen_text_agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:")
        try:
            await agent.run_text_once("开始十秒倒计时")
            assert any(m["type"] == "ui.surface" for m in ws.messages)
            assert [m["data"]["text"] for m in ws.messages if m["type"] == "say"] == ["ok"]
            assert len(adapter.turn_texts) == 3
            assert not any(m["type"] == "computer.commands" for m in ws.messages)
        finally:
            await s.close()

    asyncio.run(run())
