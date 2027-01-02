import asyncio
import json

import anyio
import httpx
import pytest

from freefall.providers import _http
from freefall.providers.anthropic import AnthropicProvider
from freefall.providers.base import Message, ProviderError, blip_delay
from freefall.providers.deepseek import DeepSeekProvider
from freefall.providers.gemini import GeminiProvider
from freefall.providers.gemini_computer_use import GeminiComputerUseProvider
from freefall.providers.openai_compatible import OpenAICompatibleProvider
from freefall.providers.vercel import VercelProvider


def collect(monkeypatch, body: str) -> list[str]:
    async def stream():
        transport = httpx.MockTransport(lambda _: httpx.Response(200, text=body))
        async with httpx.AsyncClient(transport=transport) as client:
            monkeypatch.setattr(_http, "client", lambda base_url: client)
            provider = OpenAICompatibleProvider("test", None, "https://example.invalid")
            return [s async for s in provider.stream([Message("user", "hello")])]

    return asyncio.run(stream())


@pytest.mark.parametrize(
    "adapter,delta",
    [
        (OpenAICompatibleProvider, {"choices": [{"delta": {"content": "hi"}}]}),
        (VercelProvider, {"choices": [{"delta": {"content": "hi"}}]}),
        (AnthropicProvider, {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "hi"}}),
        (GeminiProvider, {"candidates": [{"content": {"parts": [{"text": "hi"}]}}]}),
        (GeminiComputerUseProvider, {"candidates": [{"content": {"parts": [{"functionCall": {"name": "wait"}}]}}]}),
    ],
)
@pytest.mark.parametrize("stop", ["error", "error-and-close", "consumer"])
def test_adapter_releases_response_before_returning(monkeypatch, adapter, delta, stop):
    event = delta if stop == "consumer" else {"type": "error", "error": {"message": "unavailable"}}
    closed = []

    class Reply(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield f"data: {json.dumps(event)}\n\n".encode()
            pytest.fail("read past the last event")

        async def aclose(self):
            await asyncio.sleep(0)
            closed.append(True)
            if stop == "error-and-close":
                raise httpx.CloseError("secondary close failure")

    async def run():
        transport = httpx.MockTransport(lambda _: httpx.Response(200, stream=Reply()))
        async with httpx.AsyncClient(transport=transport) as client:
            monkeypatch.setattr(_http, "client", lambda _: client)
            provider = adapter("test", "fixture", "https://fixture.invalid")
            stream = provider.stream([Message("user", "hello")])
            if stop == "consumer":
                assert await anext(stream)
                await stream.aclose()
            else:
                with pytest.raises(ProviderError):
                    await anext(stream)
            # Closing at asyncio.run shutdown is too late for another request.
            assert closed == [True]

    asyncio.run(asyncio.wait_for(run(), 2))


@pytest.mark.parametrize("status,expected", [(200, "DeepSeek stream failed"), (403, "HTTP 403 from fixture.invalid")])
def test_deepseek_errors_stay_private_and_close_without_desktop_mode(monkeypatch, status, expected):
    monkeypatch.delenv("STARDIVE_DESKTOP_UI", raising=False)
    error = b'{"error":{"message":"private diagnostic"}}'
    closed = []

    class Reply(httpx.AsyncByteStream):
        async def __aiter__(self):
            if status == 200:
                yield b"data: " + error + b"\r"
                pytest.fail("read beyond the in-band error")
            yield error

        async def aclose(self):
            closed.append(True)

    async def run():
        transport = httpx.MockTransport(lambda _: httpx.Response(status, stream=Reply()))
        async with httpx.AsyncClient(transport=transport) as client:
            monkeypatch.setattr(_http, "client", lambda _: client)
            provider = DeepSeekProvider("test", "fixture", "https://fixture.invalid")
            with pytest.raises(ProviderError) as failure:
                await anext(provider.stream([Message("user", "hello")]))
            assert str(failure.value) == expected
            assert failure.value.status == (403 if status == 403 else None)
            assert closed == [True]

    asyncio.run(asyncio.wait_for(run(), 2))


def test_anthropic_message_stop_closes_without_waiting_for_eof(monkeypatch):
    class Reply(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            yield b'data: {"type":"message_stop"}\n\n'
            pytest.fail("read past message_stop")

        async def aclose(self):
            self.closed = True

    async def run():
        body = Reply()
        transport = httpx.MockTransport(lambda _: httpx.Response(200, stream=body))
        async with httpx.AsyncClient(transport=transport) as client:
            monkeypatch.setattr(_http, "client", lambda _: client)
            provider = AnthropicProvider("test", "fixture", "https://fixture.invalid")
            assert [v async for v in provider.stream([Message("user", "hello")])] == []
            assert body.closed

    asyncio.run(asyncio.wait_for(run(), 2))


def test_comments_alone_are_not_stream_data(monkeypatch):
    with pytest.raises(ProviderError, match="sent no stream events"):
        collect(monkeypatch, ": keepalive\n\n")


def test_stream_can_finish_without_text(monkeypatch):
    assert collect(monkeypatch, "data: [DONE]\n\n") == []
    assert collect(monkeypatch, ': keepalive\n\ndata: {"usage": {"prompt_tokens": 7}}\n\ndata: [DONE]\n\n') == []


def test_multiline_event_keeps_nested_data_and_ignores_comments(monkeypatch):
    body = (
        "event: message\r\n"
        'data: {"choices": [\r\n'
        ": keepalive\r\n"
        'data: {"delta": {"content": "hello"}}\r\n'
        "data:]}\r\n\r\n"
        "data: [DONE]\r\n\r\n"
        'data: {"choices": [{"delta": {"content": "ignored"}}]}\r\n\r\n'
    )
    assert collect(monkeypatch, body) == ["hello"]


def test_blank_line_discards_incomplete_event_and_eof_keeps_last_event(monkeypatch):
    body = 'data: {"choices":\n\ndata: {"choices":\ndata: [{"delta": {"content": "last"}, "finish_reason": "stop"}]}'
    assert collect(monkeypatch, body) == ["last"]


def test_single_line_events_without_blank_separators(monkeypatch):
    body = (
        'data: {"choices": [{"delta": {"content": "one"}}]}\n'
        'data: {"choices": [{"delta": {"content": "two"}}]}\n'
        "data: [DONE]\n"
    )
    assert collect(monkeypatch, body) == ["one", "two"]


def test_bad_line_does_not_hide_next_complete_object(monkeypatch):
    body = 'data: not-json\ndata: {"choices": [{"delta": {"content": "ok"}}]}\n\ndata: [DONE]\n\n'
    assert collect(monkeypatch, body) == ["ok"]


@pytest.mark.parametrize("ending", ["eof", "held", "reset", "extra", "split"])
def test_done_releases_a_buffered_end_without_waiting_for_another_event(monkeypatch, ending):
    class Reply(httpx.AsyncByteStream):
        resumed = closed = cleaned = False

        async def __aiter__(self):
            yield b'data: {"value":1}\n\n'
            if ending == "split":
                yield b"data: [DONE]\r"
                yield b"\n\r"
                yield b"\n"
            else:
                yield b"data: [DONE]\n\n"
            self.resumed = True
            if ending == "held":
                await asyncio.Future()
            if ending == "reset":
                # httpcore shields its cleanup after an early read error.
                with anyio.CancelScope(shield=True):
                    await asyncio.sleep(0)
                    self.cleaned = True
                raise httpx.ReadError("connection closed after completion")
            if ending == "extra":
                yield b'data: {"value":2}\n\n'

        async def aclose(self):
            self.closed = True

    async def run():
        body = Reply()
        transport = httpx.MockTransport(lambda _: httpx.Response(200, stream=body))
        async with httpx.AsyncClient(transport=transport) as client:
            monkeypatch.setattr(_http, "client", lambda _: client)
            events = _http.sse_json("https://fixture.invalid/v1/chat/completions", headers={}, payload={})
            assert [event async for event in events] == [{"value": 1}]
        assert body.resumed and body.closed
        if ending == "reset":
            assert body.cleaned

    asyncio.run(asyncio.wait_for(run(), 2))


@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize("cancel", [False, True])
def test_done_preserves_cancellation_and_close_errors(monkeypatch, held, cancel):
    async def run():
        closing, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

        class Reply(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"data: [DONE]\n\n"
                if held:
                    await asyncio.Future()

            async def aclose(self):
                closing.set()
                await release.wait()
                closed.set()
                raise httpx.CloseError("fixture close")

        transport = httpx.MockTransport(lambda _: httpx.Response(200, stream=Reply()))
        async with httpx.AsyncClient(transport=transport) as client:
            monkeypatch.setattr(_http, "client", lambda _: client)
            events = _http.sse_json("https://fixture.invalid/v1/chat/completions", headers={}, payload={})
            task = asyncio.create_task(anext(events, None))
            await closing.wait()
            if cancel:
                task.cancel("first")
                await asyncio.sleep(0)
                task.cancel("second")
            release.set()
            if cancel:
                with pytest.raises(asyncio.CancelledError, match="first"):
                    await task
            else:
                with pytest.raises(httpx.CloseError, match="fixture close"):
                    await task
            assert closed.is_set()

    asyncio.run(asyncio.wait_for(run(), 2))


@pytest.mark.parametrize("platform, expected", [("windows", "press backspace"), ("macos", "press delete")])
def test_gemini_tool_stream_preserves_client_platform_before_blank_line(monkeypatch, platform, expected):
    class Reply(httpx.AsyncByteStream):
        async def __aiter__(self):
            call = {"name": "press_key", "args": {"key": "BackSpace"}}
            event = {"candidates": [{"content": {"parts": [{"functionCall": call}]}}]}
            yield f"data: {json.dumps(event)}\r".encode()
            pytest.fail("a complete tool event must not wait for an empty line or EOF")

    async def run():
        transport = httpx.MockTransport(lambda _: httpx.Response(200, stream=Reply()))
        async with httpx.AsyncClient(transport=transport) as client:
            monkeypatch.setattr(_http, "client", lambda _: client)
            provider = GeminiComputerUseProvider(api_key="fixture", platform=platform)
            stream = provider.stream([Message("user", "fixture")])
            try:
                assert await anext(stream) == expected + "\n"
            finally:
                await stream.aclose()

    asyncio.run(asyncio.wait_for(run(), 2))


@pytest.mark.parametrize("adapter", [OpenAICompatibleProvider, VercelProvider])
@pytest.mark.parametrize(
    "raw,code,retry",
    [
        (None, 503, True),
        ({"detail": "private field"}, 529, True),
        (False, 500, False),
        (7, 502, False),
        (["private field"], 504, False),
        (None, 401, False),
        (None, 403, False),
        (None, 429, False),
        (None, "503", False),
        (None, 503.0, False),
        ([], 500, True),
        (" ", 502, True),
    ],
)
@pytest.mark.parametrize("partial", [False, True])
def test_stream_error_with_nontext_message_limits_retries_and_closes(monkeypatch, adapter, raw, code, retry, partial):
    closed = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            if partial:
                yield b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
            event = {"error": {"message": raw, "code": code, "other": "private field"}}
            yield f"data: {json.dumps(event)}\n\n".encode()
            pytest.fail("the error ends the stream")

        async def aclose(self):
            closed.append(True)

    async def run():
        transport = httpx.MockTransport(lambda _: httpx.Response(200, stream=Body()))
        async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
            monkeypatch.setattr(_http, "client", lambda _: client)
            provider = adapter("test", "fixture", "https://fixture.invalid")
            stream = provider.stream([Message("user", "hello")])
            if partial:
                assert await anext(stream) == "hello"
            with pytest.raises(ProviderError) as result:
                await anext(stream)
            detail = f" (code {code})" if type(code) is int else ""
            assert str(result.value) == f"{provider.vendor} error: no error message{detail}"
            assert result.value.stream_output is partial
            eligible = retry and not partial and adapter is OpenAICompatibleProvider
            assert result.value.status == (code if eligible else None)
            assert (blip_delay(result.value) is not None) is eligible
            assert closed == [True]

    asyncio.run(run())
