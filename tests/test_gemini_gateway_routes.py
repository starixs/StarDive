"""Gemini HTTP methods share a base URL, not the same response encoding."""

import asyncio
import json

import httpx
import pytest

from freefall.audio import stt
from freefall.config import Config
from freefall.decide import gemini_decisions
from freefall.decide.base import Question
from freefall.providers import _http, get_provider
from freefall.providers.base import Message


@pytest.mark.parametrize("source", ["config", "desktop"])
@pytest.mark.parametrize("api", ["gemini", "gemini-computer-use", "audio", "decisions"])
@pytest.mark.parametrize("fmt", ["", "alt=json&%61lt=other&"])
def test_raw_gateway_query_is_preserved(monkeypatch, source, api, fmt):
    base = "https://gateway.example.test/team/v1beta"
    tags = "tag=a%2Fb&tag=hello+world&path=/demo/"
    configured = base + "/?" + fmt + tags
    cfg = Config()
    monkeypatch.setenv("GEMINI_API_KEY", "offline")
    monkeypatch.delenv("FREEFALL_EXIT_WITH_APP", raising=False)
    if source == "desktop":
        monkeypatch.setenv("FREEFALL_APP_BASE_URLS", "gemini")
        monkeypatch.setenv("FREEFALL_GEMINI_BASE_URL", configured)
    else:
        monkeypatch.delenv("FREEFALL_GEMINI_BASE_URL", raising=False)
        cfg.base_urls["gemini"] = configured
    seen = []

    def respond(request):
        seen.append(str(request.url))
        reply = {"candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}]}
        if api == "decisions":
            return httpx.Response(200, json={"answers": {"ready": {"type": "noul", "noul": 1, "confidence": 1}}})
        if api == "audio":
            return httpx.Response(200, json=reply)
        return httpx.Response(200, text=f"data: {json.dumps(reply)}\n\n")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            for module in (_http, stt, gemini_decisions):
                monkeypatch.setattr(module, "client", lambda base_url: client)
            if api == "audio":
                audio = stt.GeminiTranscription("models/test", "offline", cfg.base_url("gemini"))
                assert await audio.transcribe(bytes(640), 16000) == "ok"
            elif api == "decisions":
                decider = gemini_decisions.GeminiDecider(api_key="offline", base_url=cfg.base_url("gemini"))
                assert await decider.decide([Question("ready", "predicate", "Ready?")], text="test")
            else:
                provider = get_provider(f"{api}:test", cfg)
                assert [piece async for piece in provider.stream([Message("user", "test")])]

    asyncio.run(run())
    if api == "audio":
        assert seen == [base + "/models/test:generateContent?" + fmt + tags]
    elif api == "decisions":
        assert seen == [base + "/decisions?" + fmt + tags]
    else:
        assert seen == [base + "/models/test:streamGenerateContent?" + tags + "&alt=sse"]
