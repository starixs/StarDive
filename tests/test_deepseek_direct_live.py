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


def _parallel_handler(calls):
    state = {"chat": 0}
    def handle(request):
        calls.append(request)
        if request.url.path.endswith("/chat/completions"):
            state["chat"] += 1
            payload = json.loads(request.content)
            roles = [m["role"] for m in payload["messages"]]
            # Mirror the real API: incomplete tool replies are a 400.
            if roles.count("tool") == 1:
                return httpx.Response(400, json={"error": {"message": "insufficient tool messages"}})
            if state["chat"] == 1:
                return httpx.Response(200, json={"choices": [{"message": {"content": "", "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "find", "arguments": "{}"}},
                    {"id": "call_2", "type": "function", "function": {"name": "act", "arguments": "{}"}},
                ]}}], "usage": {}})
            return httpx.Response(200, json={"choices": [{"message": {"content": "完成"}}], "usage": {}})
        return httpx.Response(404, json={})
    return handle


def test_parallel_tool_results_wait_for_all_before_continuing():
    calls = []
    backend = DeepSeekDirectBackend("deepseek-flash", api_key="test-key",
        transport=httpx.MockTransport(_parallel_handler(calls)), silence_ms=100)
    async def run():
        await backend.connect("system", [ToolSpec("find", "f", {"type": "object"}), ToolSpec("act", "a", {"type": "object"})])
        await backend.send_text("做两件事")
        events = await _collect(backend, 4)  # 2 tool_call + usage + turn_complete
        assert [e.call_id for e in events if e.kind == "tool_call"] == ["call_1", "call_2"]
        await backend.send_tool_result("call_1", "find", {"ok": True})
        await asyncio.sleep(0.2)
        chats = [c for c in calls if c.url.path.endswith("/chat/completions")]
        assert len(chats) == 1, "continued before all parallel tool results arrived"
        await backend.send_tool_result("call_2", "act", {"ok": True})
        events2 = await _collect(backend, 3)
        await backend.close()
        return events2
    events = asyncio.run(run())
    assert any(e.kind == "transcript_out" and e.text == "完成" for e in events)
    assert not any(e.kind == "error" for e in events)


def test_chat_400_does_not_pollute_history_or_blame_key():
    calls = []
    state = {"n": 0}
    def handle(request):
        calls.append(request)
        state["n"] += 1
        if state["n"] == 1:
            return httpx.Response(400, json={"error": {"message": "insufficient tool messages"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "好"}}], "usage": {}})
    backend = DeepSeekDirectBackend("deepseek-flash", api_key="test-key",
        transport=httpx.MockTransport(handle), silence_ms=100)
    async def run():
        await backend.connect("system", [])
        await backend.send_text("第一句会失败")
        events = await _collect(backend, 1)
        await backend.send_text("第二句")
        events2 = await _collect(backend, 3)
        await backend.close()
        return events, events2
    events, events2 = asyncio.run(run())
    err = next(e for e in events if e.kind == "error")
    assert "insufficient tool messages" in err.text
    assert "check the key" not in err.text
    payload = json.loads(calls[1].content)
    texts = json.dumps(payload["messages"], ensure_ascii=False)
    assert "第一句会失败" not in texts
    assert any(e.kind == "transcript_out" for e in events2)


def test_tool_result_does_not_cancel_inflight_voice_turn():
    calls = []
    started = asyncio.Event()
    release = asyncio.Event()
    async def handle(request):
        calls.append(request)
        if request.url.path.endswith("/v1/tools/asr"):
            started.set()
            await release.wait()
            return httpx.Response(200, json={"text": "别丢这句"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "收到"}}], "usage": {}})
    backend = DeepSeekDirectBackend("deepseek-flash", api_key="test-key",
        transport=httpx.MockTransport(handle), silence_ms=100)
    async def run():
        await backend.connect("system", [])
        await backend.send_audio(_pcm(0.2), 16000)
        await backend.send_audio(_silence(0.2), 16000)
        await asyncio.wait_for(started.wait(), 2)
        # Old tool result arrives while the user utterance is transcribing.
        await backend.send_tool_result("old_call", "act", {"ok": True})
        release.set()
        events = await _collect(backend, 8, timeout=3)
        await backend.close()
        return events
    events = asyncio.run(run())
    assert any(e.kind == "transcript_in" and e.text == "别丢这句" for e in events)


def test_base_url_with_v1_does_not_double_v1_for_asr():
    calls = []
    backend = DeepSeekDirectBackend("deepseek-flash", api_key="test-key",
        base_url="https://api.deepseek.com/v1",
        transport=httpx.MockTransport(_handler(calls)), silence_ms=100)
    async def run():
        await backend.connect("system", [])
        await backend.send_audio(_pcm(0.2), 16000)
        await backend.send_audio(_silence(0.2), 16000)
        events = await _collect(backend, 6)
        await backend.close()
        return events
    asyncio.run(run())
    paths = [c.url.path for c in calls]
    assert "/v1/tools/asr" in paths
    assert not any("/v1/v1/" in p for p in paths)


def _slow_chat_handler(calls, *, delay=0.6, transcript="算了取消第一条"):
    """Chat replies echo the last user text after `delay`; ASR is instant."""
    async def handle(request):
        calls.append(request)
        if request.url.path.endswith("/v1/tools/asr"):
            return httpx.Response(200, json={"text": transcript})
        payload = json.loads(request.content)
        texts = [
            part["text"]
            for m in payload["messages"] if m["role"] == "user"
            for part in (m["content"] if isinstance(m["content"], list) else [{"text": m["content"]}])
            if part.get("type", "text") == "text"
        ]
        await asyncio.sleep(delay)
        return httpx.Response(200, json={
            "choices": [{"message": {"content": f"回复:{texts[-1] if texts else '工具续聊'}"}}],
            "usage": {},
        })
    return handle


def test_new_text_barges_in_and_cancels_stale_reply():
    """Regression (#849 retest): FIFO queue made barge-in wait for the old
    reply. New user input must cancel the in-flight chat request; the stale
    reply is never emitted and the new turn does not queue behind it."""
    calls = []
    backend = DeepSeekDirectBackend("deepseek-flash", api_key="test-key",
        transport=httpx.MockTransport(_slow_chat_handler(calls)), silence_ms=100)
    async def run():
        await backend.connect("system", [])
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        await backend.send_text("第一条指令")
        await asyncio.sleep(0.1)
        await backend.send_text("算了取消第一条")
        events = await _collect(backend, 3, timeout=3)  # transcript_out+usage+turn_complete
        elapsed = loop.time() - t0
        await backend.close()
        return events, elapsed
    events, elapsed = asyncio.run(run())
    outs = [e.text for e in events if e.kind == "transcript_out"]
    assert outs == ["回复:算了取消第一条"], f"stale reply emitted: {outs}"
    # Two 0.6 s generations serialized would take >=1.2 s; barge-in ~0.7 s.
    assert elapsed < 1.05, f"new turn queued behind stale reply ({elapsed:.2f}s)"
    assert len(calls) == 2


def test_voice_barge_in_keeps_asr_and_cancels_stale_reply():
    """Speaking over a generating reply: ASR result is kept (transcript_in)
    and its chat turn cancels the stale generation instead of queueing."""
    calls = []
    backend = DeepSeekDirectBackend("deepseek-flash", api_key="test-key",
        transport=httpx.MockTransport(_slow_chat_handler(calls)), silence_ms=100)
    async def run():
        await backend.connect("system", [])
        await backend.send_text("第一条指令")
        await asyncio.sleep(0.1)
        await backend.send_audio(_pcm(0.2), 16000)
        await backend.send_audio(_silence(0.2), 16000)
        events = await _collect(backend, 6, timeout=3)
        await backend.close()
        return events
    events = asyncio.run(run())
    assert any(e.kind == "transcript_in" and e.text == "算了取消第一条" for e in events)
    outs = [e.text for e in events if e.kind == "transcript_out"]
    assert outs == ["回复:算了取消第一条"], f"stale reply emitted: {outs}"


def test_tool_continuation_stays_serialized_not_barged():
    """Tool-result continuation is protected: user text arriving while it
    generates queues behind it (history order), it is not cancelled."""
    calls = []
    backend = DeepSeekDirectBackend("deepseek-flash", api_key="test-key",
        transport=httpx.MockTransport(_slow_chat_handler(calls, delay=0.3)), silence_ms=100)
    async def run():
        await backend.connect("system", [])
        await backend.send_tool_result("call_1", "act", {"ok": True})
        await asyncio.sleep(0.05)
        await backend.send_text("下一条")
        events = await _collect(backend, 6, timeout=3)
        await backend.close()
        return events
    events = asyncio.run(run())
    outs = [e.text for e in events if e.kind == "transcript_out"]
    assert outs == ["回复:工具续聊", "回复:下一条"], outs
