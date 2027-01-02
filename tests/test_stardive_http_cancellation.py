"""A cancelled HTTP turn must not start another model request."""

import asyncio
import json

import httpx
import pytest

from freefall.stardive.adapters import ArkSeedAdapter, QwenOmniHttpAdapter
from freefall.stardive.context import ContextManager


async def _turn(adapter, handler, event):
    ctx = ContextManager()
    ctx.start_turn(user_text="hello", frame=None)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter._client = client
        stream = adapter.stream_turn(context=ctx, frame=None, user_text="hello", cancel_event=event)
        return [token async for token in stream]


@pytest.mark.parametrize("factory", [QwenOmniHttpAdapter, ArkSeedAdapter])
def test_pre_cancelled_turn_never_posts(factory):
    async def run():
        event = asyncio.Event()
        event.set()
        adapter = factory("offline")
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(200, text="data: [DONE]\n\n")

        assert await _turn(adapter, handler, event) == []
        assert not calls
        assert adapter.last_telemetry.cancelled
        assert not adapter.last_telemetry.error

    asyncio.run(run())


def test_qwen_cancel_interrupts_rate_limit_backoff():
    async def run():
        event = asyncio.Event()
        adapter = QwenOmniHttpAdapter("offline")
        calls = []

        def handler(request):
            calls.append(request)
            # Set after the 429 handler yields to the event loop.
            asyncio.get_running_loop().call_soon(event.set)
            return httpx.Response(429 if len(calls) == 1 else 200, text="data: [DONE]\n\n")

        async with asyncio.timeout(1):  # first retry delay is 2.5 s
            assert await _turn(adapter, handler, event) == []
        assert len(calls) == 1
        assert adapter.last_telemetry.cancelled
        assert not adapter.last_telemetry.error

    asyncio.run(run())


@pytest.mark.parametrize("cancel", [True, False])
def test_ark_recovery_only_replays_context_if_still_active(cancel):
    async def run():
        event = asyncio.Event()
        adapter = ArkSeedAdapter("offline")
        adapter._prev_response_id = "old"
        payloads = []

        def handler(request):
            payloads.append(json.loads(request.content))
            if len(payloads) == 1:
                if cancel:
                    event.set()
                return httpx.Response(400, text="PreviousResponseNotFound")
            return httpx.Response(200, text='data: {"type":"response.completed","response":{"id":"new"}}\n\n')

        assert await _turn(adapter, handler, event) == []
        assert payloads[0]["previous_response_id"] == "old"
        assert len(payloads) == (1 if cancel else 2)
        if not cancel:
            assert "previous_response_id" not in payloads[1]
        assert adapter._prev_response_id == (None if cancel else "new")
        assert adapter.last_telemetry.cancelled is cancel
        assert not adapter.last_telemetry.error

    asyncio.run(run())
