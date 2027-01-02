"""Each CLI ping owns its asyncio.run loop, including the HTTP client used by Raixis."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from freefall import cli, raixis_auth
from freefall.config import RAIXIS_SEED, Config
from freefall.providers import _http


@pytest.mark.parametrize("outcome", ["ok", "unavailable", "cancel"])
@pytest.mark.parametrize("close_error", [None, httpx.CloseError, OSError])
def test_ping_closes_its_raixis_client_before_the_loop_exits(monkeypatch, outcome, close_error):
    reading = asyncio.Event()
    closed = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            reading.set()
            if outcome == "cancel":
                await asyncio.Event().wait()
            yield b'data: {"type":"response.output_text.delta","delta":"ok"}\n\n'
            yield b'data: {"type":"response.output_text.done","text":"ok"}\n\n'
            yield b'data: {"type":"response.completed","response":{"status":"completed"}}\n\n'

        async def aclose(self):
            closed.append(("body", asyncio.get_running_loop()))

    class Client(httpx.AsyncClient):
        def __init__(self, **kwargs):
            status = 503 if outcome == "unavailable" else 200
            transport = httpx.MockTransport(lambda request: httpx.Response(status, stream=Body()))
            super().__init__(transport=transport, **kwargs)

        async def aclose(self):
            await super().aclose()
            closed.append(("client", asyncio.get_running_loop()))
            if close_error:
                raise close_error("disconnected")

    monkeypatch.setattr(_http, "_clients", {})
    monkeypatch.setattr(_http, "getproxies", lambda: {})
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(raixis_auth, "get_access_token", lambda: "synthetic-token")

    async def run():
        loop = asyncio.get_running_loop()
        task = asyncio.create_task(cli._ping(RAIXIS_SEED, Config()))
        if outcome == "cancel":
            async with asyncio.timeout(5):
                await reading.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        else:
            ok, message = await task
            assert ok == (outcome == "ok")
            assert ("first token" if ok else "FAIL") in message
        assert closed == [("body", loop), ("client", loop)]

    asyncio.run(run())


@pytest.mark.parametrize("startup,reply", [(7.5, 0.25), (0.25, 6.0), (None, 6.0)])
def test_ping_times_the_first_chunk_after_startup_and_keeps_the_total(monkeypatch, startup, reply):
    from freefall import providers

    elapsed = 0.0
    events = []

    async def warm():
        nonlocal elapsed
        events.append("warm")
        elapsed += startup

    async def stream(messages, *, max_tokens):
        nonlocal elapsed
        assert len(messages) == 1 and max_tokens == 20
        if startup is not None and not events:
            await warm()  # A cold provider would otherwise start inside stream.
        events.append("stream")
        elapsed += reply
        yield "ok"
        elapsed += 0.5

    provider = SimpleNamespace(stream=stream)
    if startup is not None:
        provider.warm = warm
    monkeypatch.setattr(providers, "get_provider", lambda *_: provider)
    monkeypatch.setattr(cli, "time", SimpleNamespace(perf_counter=lambda: elapsed))
    ok, message = asyncio.run(cli._ping("fake:fixture", Config()))
    assert ok and events == (["stream"] if startup is None else ["warm", "stream"])
    prefix = "" if startup is None else f"warm-up {startup * 1000:.0f} ms\n    "
    assert message == f"{prefix}ok  first token {reply * 1000:.0f} ms, total {elapsed * 1000:.0f} ms, reply 'ok'"


@pytest.mark.parametrize("outcome", ["timeout", "error", "cancel", "ok", "stream-error", "cancel-close"])
def test_ping_only_closes_its_private_client(monkeypatch, outcome):
    from freefall import providers
    from freefall.providers import chatgpt

    async def run():
        key = ("fixture",)
        calls = []
        peer = SimpleNamespace(close=AsyncMock())
        shared = {}
        locks = {}
        monkeypatch.setattr(chatgpt, "_CLIENTS", shared)
        monkeypatch.setattr(chatgpt, "_LOCKS", locks)
        monkeypatch.setattr(cli, "PING_WARM_TIMEOUT_S", 0.01, raising=False)

        async def start():
            calls.append("warm")
            assert not shared and not locks
            shared[key] = peer  # A separate consumer arrived during startup.
            if outcome == "timeout":
                await asyncio.Event().wait()
            if outcome == "error":
                raise ValueError("failed at https://example.invalid/private?token=synthetic")
            if outcome == "cancel":
                raise asyncio.CancelledError

        closed = []

        async def close():
            if outcome == "cancel-close":
                task.cancel()
                await asyncio.sleep(0)
            closed.append(True)

        client = SimpleNamespace(
            t=object(), start=start, close=close, account=True, request=AsyncMock(return_value={"data": []})
        )
        monkeypatch.setattr(chatgpt, "CodexClient", lambda transport: client)

        class Probe(chatgpt.ChatGPTProvider):
            async def stream(self, *args, **kwargs):
                calls.append("stream")
                assert await self._client() is client
                if outcome == "stream-error":
                    raise ValueError("stream failed")
                yield "ok"

        probe = Probe(argv=list(key), transport_factory=lambda *_: object())
        monkeypatch.setattr(providers, "get_provider", lambda *_: probe)
        task = asyncio.create_task(cli._ping("chatgpt:fixture", Config()))
        if outcome in ("cancel", "cancel-close"):
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            ok, message = await task
            assert ok == (outcome == "ok")
            assert "warm-up" in message and "private" not in message and "synthetic" not in message
        assert calls == (["warm", "stream"] if outcome in ("ok", "stream-error", "cancel-close") else ["warm"])
        assert closed == [True]
        peer.close.assert_not_awaited()
        assert shared == {key: peer} and not locks

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["factory", "warm", "stream", "after-warm"])
def test_ping_keeps_error_urls_and_line_breaks_out_of_the_report(monkeypatch, stage):
    from freefall import providers, redact
    from freefall.providers.base import ProviderError

    monkeypatch.setattr(redact, "configured_secrets", lambda: [])
    monkeypatch.setattr(redact, "proxy_passwords", lambda: [])
    cleanup = AsyncMock()
    monkeypatch.setattr(_http, "aclose_all", cleanup)
    detail = "See https://example.invalid/project-legend/help?trace=demo-id\nPlease retry"
    calls = []

    async def warm():
        calls.append("warm")
        if stage == "warm":
            raise ValueError(detail)

    async def stream(messages, *, max_tokens):
        calls.append("stream")
        if messages:
            raise ProviderError("HTTP 400 from example.invalid: " + detail)
        yield "unexpected"

    def make_provider(spec, cfg):
        if stage == "factory":
            raise ValueError(detail)
        if stage == "stream":
            return SimpleNamespace(stream=stream)
        return SimpleNamespace(stream=stream, warm=warm)

    monkeypatch.setattr(providers, "get_provider", make_provider)
    ok, message = asyncio.run(cli._ping("fake:fixture", Config()))
    assert not ok
    assert "project-legend" not in message and "demo-id" not in message
    assert "example.invalid" in message and "Please retry" in message
    assert len(message.splitlines()) == (2 if stage == "after-warm" else 1)
    if "stream" in calls:
        assert "HTTP 400" in message
    assert calls == {"factory": [], "warm": ["warm"], "stream": ["stream"], "after-warm": ["warm", "stream"]}[stage]
    cleanup.assert_awaited_once_with()
