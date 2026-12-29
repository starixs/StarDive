"""Offline tests for deepseek-direct live provider (#339). No network, no real key."""

from __future__ import annotations

import asyncio
import json
import struct

import httpx
import pytest

from freefall.config import Config
from freefall.live import make_backend
from freefall.live.base import MissingLiveKey
from freefall.live.deepseek_direct import DeepSeekDirectBackend, create
from freefall.types import Frame, ToolSpec


def _pcm(seconds: float, rate: int = 16000, amp: int = 8000) -> bytes:
    return struct.pack("<h", amp) * int(seconds * rate)


def _silence(seconds: float, rate: int = 16000) -> bytes:
    return b"\x00\x00" * int(seconds * rate)


async def _collect(backend, n: int, timeout: float = 2.0):
    events = []

    async def take():
        async for ev in backend.events():
            events.append(ev)
            if len(events) >= n:
                return

    await asyncio.wait_for(take(), timeout)
    return events


def _handler(calls, *, transcript="打开浏览器", chat_status=200):
    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path.endswith("/v1/tools/asr"):
            return httpx.Response(200, json={"text": transcript})
        if request.url.path.endswith("/chat/completions"):
            if chat_status != 200:
                return httpx.Response(chat_status, json={"error": {"message": "boom"}})
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": "好的",
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "act",
                                            "arguments": json.dumps({"lines": ['click @"browser"']}),
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 11, "completion_tokens": 7},
                },
            )
        return httpx.Response(404, json={})

    return handle


def _backend(calls, **kw):
    return DeepSeekDirectBackend(
        "deepseek-flash",
        api_key="test-key",
        base_url="https://api.deepseek.com",
        transport=httpx.MockTransport(_handler(calls, **kw)),
        silence_ms=100,
    )


def test_make_backend_selects_deepseek_direct(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    backend = make_backend("deepseek-direct:deepseek-flash", Config())
    assert isinstance(backend, DeepSeekDirectBackend)
    assert backend.name == "deepseek-direct:deepseek-flash"


def test_missing_key_is_clear(monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    with pytest.raises(MissingLiveKey, match="DEEPSEEK_API_KEY"):
        create("deepseek-flash", Config())


def test_voice_turn_transcribes_then_calls_tool_with_frame():
    calls = []
    backend = _backend(calls)

    async def run():
        await backend.connect("system", [ToolSpec("act", "act", {"type": "object"})])
        await backend.send_frame(Frame(jpeg=b"\xff\xd8fake", width=10, height=10, t=0.0))
        await backend.send_audio(_pcm(0.2), 16000)
        await backend.send_audio(_silence(0.2), 16000)
        events = await _collect(backend, 7)
        await backend.close()
        return events

    events = asyncio.run(run())
    kinds = [e.kind for e in events]
    assert "transcript_in" in kinds
    assert next(e for e in events if e.kind == "transcript_in").text == "打开浏览器"
    tool = next(e for e in events if e.kind == "tool_call")
    assert tool.name == "act" and tool.args == {"lines": ['click @"browser"']}
    assert kinds[-1] == "turn_complete"
    chat = next(c for c in calls if c.url.path.endswith("/chat/completions"))
    payload = json.loads(chat.content)
    assert payload["model"] == "deepseek-flash"
    assert payload["thinking"] == {"type": "disabled"}
    user = payload["messages"][-1]["content"]
    assert any(p["type"] == "image_url" for p in user)
    assert any(p["type"] == "text" and "打开浏览器" in p["text"] for p in user)


def test_empty_transcript_is_clear_error_and_skips_chat():
    calls = []
    backend = _backend(calls, transcript="  ")

    async def run():
        await backend.connect("system", [])
        await backend.send_audio(_pcm(0.2), 16000)
        await backend.send_audio(_silence(0.2), 16000)
        events = await _collect(backend, 3)
        await backend.close()
        return events

    events = asyncio.run(run())
    assert any(e.kind == "error" and "empty" in e.text.lower() for e in events)
    assert not any(c.url.path.endswith("/chat/completions") for c in calls)


def test_audio_over_120s_is_refused_before_upload():
    calls = []
    backend = _backend(calls)

    async def run():
        await backend.connect("system", [])
        await backend.send_audio(_pcm(121), 16000)
        events = await _collect(backend, 3)
        await backend.close()
        return events

    events = asyncio.run(run())
    assert any(e.kind == "error" and "120" in e.text for e in events)
    assert calls == []


def test_chat_http_failure_is_clear_error_without_key():
    calls = []
    backend = _backend(calls, chat_status=500)

    async def run():
        await backend.connect("system", [])
        await backend.send_text("你好")
        events = await _collect(backend, 1)
        await backend.close()
        return events

    events = asyncio.run(run())
    err = next(e for e in events if e.kind == "error")
    assert "500" in err.text and "test-key" not in err.text


def test_live_start_passes_silence_once(monkeypatch):
    """Regression (#849 review): Session.live_start already passes
    silence_ms; the factory must not pass it again via **kw."""
    from types import SimpleNamespace

    from freefall.server.session import Session

    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    cfg = Config(
        provider="fake",
        live_provider="deepseek-direct:deepseek-flash",
        decider="fake",
        grounder="",
        live_silence_ms=975,
    )
    events = []

    async def send(raw):
        events.append(json.loads(raw))

    async def run():
        s = Session(cfg, ws=SimpleNamespace(send=send))
        try:
            await s.live_start()
            assert s.live is not None
            assert s.live.backend.silence_s == pytest.approx(0.975)
        finally:
            await s.close()

    asyncio.run(asyncio.wait_for(run(), 5))
