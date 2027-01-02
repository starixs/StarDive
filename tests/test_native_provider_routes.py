"""Gateway parameters belong to the query, even when a value ends in a slash."""

import asyncio
import json

import httpx
import pytest

from freefall.config import Config
from freefall.providers import _http, get_provider
from freefall.providers.base import Message


@pytest.mark.parametrize(("vendor", "path"), [("openai", "responses"), ("ark", "responses"), ("anthropic", "messages")])
@pytest.mark.parametrize("source", ["config", "desktop"])
@pytest.mark.parametrize("full", [False, True])
def test_native_gateway_route(monkeypatch, vendor, path, source, full):
    base = "https://gateway.example.test/team/v1"
    query = "?api-version=2&tag=a%2Fb&tag=/demo/"
    configured = base + (f"/{path}" if full else "") + "/" + query
    cfg = Config()
    env_name = f"FREEFALL_{vendor.upper()}_BASE_URL"
    monkeypatch.setenv(f"{vendor.upper()}_API_KEY", "offline")
    monkeypatch.delenv("FREEFALL_EXIT_WITH_APP", raising=False)
    if source == "desktop":
        monkeypatch.setenv("FREEFALL_APP_BASE_URLS", vendor)
        monkeypatch.setenv(env_name, configured)
    else:
        monkeypatch.delenv(env_name, raising=False)
        cfg.base_urls[vendor] = configured
    seen = []

    def respond(request):
        seen.append(str(request.url))
        events = [
            {"type": "response.output_text.delta", "delta": "ok"},
            {"type": "response.completed", "response": {"status": "completed"}},
        ]
        if vendor == "anthropic":
            events = [
                {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "ok"}},
                {"type": "message_stop"},
            ]
        return httpx.Response(200, text="".join(f"data: {json.dumps(ev)}\n\n" for ev in events))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: real(transport=httpx.MockTransport(respond)))
            monkeypatch.setattr(_http, "client", lambda base_url: client)
            provider = get_provider(f"{vendor}:fixture", cfg)
            assert [chunk async for chunk in provider.stream([Message("user", "test")])] == ["ok"]

    real = httpx.AsyncClient
    asyncio.run(run())
    assert seen == [base + "/" + path + query]
