"""Optional usage metadata must not interrupt an otherwise complete text stream."""

import asyncio
import json
from functools import partial

import httpx
import pytest

from freefall.providers import _http
from freefall.providers.anthropic import AnthropicProvider
from freefall.providers.base import Message, StreamTiming
from freefall.providers.gemini import GeminiProvider
from freefall.providers.openai_compatible import OpenAICompatibleProvider
from freefall.providers.openai_responses import OpenAIResponses
from freefall.providers.vercel import VercelProvider


def events(adapter, usage):
    if adapter is AnthropicProvider:
        return [
            {"type": "message_start", "message": {"usage": usage}},
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "hello"}},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": usage},
            {"type": "message_stop"},
        ]
    if adapter is OpenAIResponses:
        return [
            {"type": "response.output_text.delta", "delta": "hello"},
            {"type": "response.completed", "response": {"status": "completed", "usage": usage}},
        ]
    if adapter is GeminiProvider:
        candidate = {"content": {"parts": [{"text": "hello"}]}, "finishReason": "STOP"}
        return [{"candidates": [candidate], "usageMetadata": usage}]
    return [{"choices": [{"delta": {"content": "hello"}, "finish_reason": "stop"}], "usage": usage}]


@pytest.mark.parametrize(
    "adapter,keys",
    [
        (AnthropicProvider, ("input_tokens", "output_tokens")),
        (OpenAIResponses, ("input_tokens", "output_tokens")),
        (GeminiProvider, ("promptTokenCount", "candidatesTokenCount")),
        (OpenAICompatibleProvider, ("prompt_tokens", "completion_tokens")),
        (VercelProvider, ("prompt_tokens", "completion_tokens")),
    ],
)
@pytest.mark.parametrize(
    "raw,expected",
    [
        (["unexpected"], (None, None)),
        (None, (None, None)),
        ((True, -1), (None, None)),
        (("unknown", 0), (None, 0)),
        ((12, 3), (12, 3)),
    ],
)
def test_optional_usage_does_not_break_streams(monkeypatch, adapter, keys, raw, expected):
    usage = dict(zip(keys, raw, strict=True)) if isinstance(raw, tuple) else raw
    body = "".join(f"data: {json.dumps(e)}\n\n" for e in events(adapter, usage)) + "data: [DONE]\n\n"
    provider = adapter(model="fixture", api_key="test", base_url="https://model.example.invalid")

    async def run():
        transport = httpx.MockTransport(lambda _: httpx.Response(200, text=body))
        async with httpx.AsyncClient(transport=transport) as client:
            monkeypatch.setattr(_http, "client", lambda _: client)
            if adapter is OpenAIResponses:
                monkeypatch.setattr(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=transport))
            return [text async for text in provider.stream([Message("user", "hi")])]

    assert asyncio.run(run()) == ["hello"]
    assert provider.timing.done_at is not None
    assert (provider.timing.input_tokens, provider.timing.output_tokens) == expected


def test_partial_usage_updates_only_the_counts_that_were_reported():
    timing = StreamTiming()
    timing.record_usage({"in": 12}, input_key="in", output_key="out")
    timing.record_usage({"out": 2}, input_key="in", output_key="out")
    assert (timing.input_tokens, timing.output_tokens) == (12, 2)
    timing.record_usage({"in": 1.5, "out": 3}, input_key="in", output_key="out")
    assert (timing.input_tokens, timing.output_tokens) == (12, 3)
