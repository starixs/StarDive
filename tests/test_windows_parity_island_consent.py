"""Wave 4 parity tests: Windows Dialogue Consent matches macOS (2026-12-27 decision)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from freefall.live.qwen_direct import QwenDirectLiveAgent


def _make_agent(platform: str) -> tuple[QwenDirectLiveAgent, list[tuple[str, dict]]]:
    emitted: list[tuple[str, dict]] = []

    async def _emit(event_type: str, /, **payload):
        emitted.append((event_type, payload))

    agent = object.__new__(QwenDirectLiveAgent)
    agent.s = SimpleNamespace(platform=platform, emit=AsyncMock(side_effect=_emit))
    agent._pending_ask_options = None
    return agent, emitted


def test_windows_ask_confirmation_matches_macos_dialogue_consent_without_buttons():
    async def _run():
        win_agent, win_emitted = _make_agent("windows")
        mac_agent, mac_emitted = _make_agent("macos")

        await win_agent._ask_confirmation("即将删除桌面的临时文件。", text_input=False)
        await mac_agent._ask_confirmation("即将删除桌面的临时文件。", text_input=False)

        assert win_agent._pending_ask_options is None
        assert mac_agent._pending_ask_options is None
        assert win_emitted == mac_emitted
        kind, payload = win_emitted[0]
        assert kind == "live.transcript"
        assert payload["kind"] == "question"
        assert "options" not in payload
        assert payload["text"] == "即将删除桌面的临时文件。确定要继续吗？"
        assert "点击下方按钮" not in payload["text"]

    asyncio.run(_run())


def test_windows_ask_confirmation_preserves_existing_question_mark_and_text_input_channel():
    async def _run():
        win_agent, win_emitted = _make_agent("windows")
        await win_agent._ask_confirmation("确认要发送这封邮件吗？", text_input=True)

        assert win_agent._pending_ask_options is None
        assert len(win_emitted) == 1
        kind, payload = win_emitted[0]
        assert kind == "say"
        assert payload["kind"] == "question"
        assert "options" not in payload
        assert payload["text"] == "确认要发送这封邮件吗？"

    asyncio.run(_run())


def test_linux_ask_confirmation_keeps_fallback_options():
    async def _run():
        linux_agent, linux_emitted = _make_agent("linux")
        await linux_agent._ask_confirmation("删除文件", text_input=False)

        assert linux_agent._pending_ask_options == ["允许本次", "取消"]
        kind, payload = linux_emitted[0]
        assert kind == "live.transcript"
        assert payload["options"] == ["允许本次", "取消"]
        assert "点击下方按钮确认" in payload["text"]

    asyncio.run(_run())
