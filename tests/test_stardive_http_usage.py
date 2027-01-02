"""Optional statistics must not erase a completed HTTP model turn."""

import asyncio
import json

import httpx
import pytest

from freefall.stardive.adapters import ArkSeedAdapter, DeepSeekVLMAdapter, QwenOmniHttpAdapter
from freefall.stardive.adapters.base import TurnTelemetry
from freefall.stardive.context import ContextManager


def test_split_usage_preserves_prior_counts_and_explicit_zero():
    tel = TurnTelemetry("test", "multimodal_http", "text")
    tel.record_http_usage({"prompt_tokens": 15, "prompt_tokens_details": {"cached_tokens": 3}})
    tel.record_http_usage({"prompt_tokens": float("inf"), "completion_tokens": "9", "prompt_cache_hit_tokens": 0})
    tel.record_http_usage({"prompt_tokens": False, "completion_tokens": -2, "prompt_tokens_details": []})
    assert (tel.input_tokens, tel.output_tokens, tel.cached_tokens) == (15, 9, 0)


@pytest.mark.parametrize("adapter_cls", [ArkSeedAdapter, DeepSeekVLMAdapter, QwenOmniHttpAdapter])
@pytest.mark.parametrize("case", ["invalid_usage", "invalid_details", "partial", "valid"])
def test_usage_does_not_interrupt_http_reply(adapter_cls, case):
    async def run():
        ark = adapter_cls is ArkSeedAdapter
        prompt, output = ("input_tokens", "output_tokens") if ark else ("prompt_tokens", "completion_tokens")
        details = {"cached_tokens": "7", "audio_tokens": 3, "image_tokens": 4}
        usage = {prompt: 39, output: "6", prompt + "_details": details}
        if case == "invalid_usage":
            usage = ["unexpected"]
        elif case == "invalid_details":
            usage[prompt + "_details"] = ["unexpected"]
        elif case == "partial":
            usage[output] = "unknown"
            details.update(cached_tokens=-1, image_tokens=True)
        if ark:
            events = [
                {"type": "response.output_text.delta", "delta": "answer"},
                {"type": "response.completed", "response": {"id": "test", "usage": usage}},
            ]
        else:
            events = [
                {"choices": [{"delta": {"content": "answer"}, "finish_reason": "stop"}]},
                {"choices": [], "usage": usage},
            ]
        body = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"
        adapter = adapter_cls("offline")
        adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=body)))
        ctx = ContextManager()
        try:
            ctx.start_turn(user_text="question", frame=None)
            reply = [part async for part in adapter.stream_turn(context=ctx, frame=None, user_text="question")]
            tel = adapter.last_telemetry
            assert reply == ["answer"] and tel.raw_text == "answer" and not tel.error
            assert tel.input_tokens == (0 if case == "invalid_usage" else 39)
            assert tel.output_tokens == (6 if case in ("valid", "invalid_details") else 0)
            assert tel.cached_tokens == (7 if case == "valid" else 0)
            if adapter_cls is QwenOmniHttpAdapter:
                assert tel.audio_tokens == (3 if case in ("valid", "partial") else 0)
                assert tel.image_tokens == (4 if case == "valid" else 0)
        finally:
            await adapter.close()
            ctx.store.close()

    asyncio.run(run())
