"""Tests for StarDive one-time web handoff recharge URL (Python core, CLI, and Windows bridge)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from freefall import cli, raixis_auth


class _MemoryStore:
    def __init__(self, session: raixis_auth.RaixisSession | None) -> None:
        self.session = session

    def load(self) -> raixis_auth.RaixisSession | None:
        return self.session

    def save(self, session: raixis_auth.RaixisSession) -> None:
        self.session = session

    def clear(self) -> None:
        self.session = None


def test_request_recharge_url_returns_handoff_url_and_preserves_fragment():
    seen: list[tuple[str, str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url), json.loads(request.content.decode())))
        assert request.headers["authorization"] == "Bearer tok-live-1"
        return httpx.Response(
            200,
            json={
                "url": "https://www.raixis.com/recharge?tab=credits&from=stardive#handoff=abcDEF_1234567890",
                "expires_in": 60,
            },
        )

    url = raixis_auth.request_recharge_url(
        access_token="tok-live-1",
        api_base_url="https://api.raixis.com",
        transport=httpx.MockTransport(handler),
    )
    assert url == "https://www.raixis.com/recharge?tab=credits&from=stardive#handoff=abcDEF_1234567890"
    assert seen == [("POST", "https://api.raixis.com/api/auth/desktop/web-handoff", {"target": "stardive_recharge"})]


def test_request_recharge_url_refreshes_on_401_then_succeeds():
    store = _MemoryStore(
        raixis_auth.RaixisSession(
            access_token="expired-tok",
            refresh_token="ref-1",
            expires_at=9_999_999_999.0,
        )
    )
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.url.path == "/api/auth/desktop/web-handoff":
            if request.headers["authorization"] == "Bearer expired-tok":
                return httpx.Response(401, json={"detail": "expired"})
            assert request.headers["authorization"] == "Bearer fresh-tok"
            return httpx.Response(
                200,
                json={"url": "https://www.raixis.com/recharge?tab=credits&from=stardive#handoff=refreshed_987654321"},
            )
        if request.url.path == "/api/auth/refresh":
            return httpx.Response(
                200,
                json={"access_token": "fresh-tok", "refresh_token": "ref-2", "expires_in": 3600},
            )
        raise AssertionError(f"unexpected request: {request.url}")

    url = raixis_auth.request_recharge_url(
        store=store,
        api_base_url="https://api.raixis.com",
        transport=httpx.MockTransport(handler),
        use_env_token=False,
    )
    assert url == "https://www.raixis.com/recharge?tab=credits&from=stardive#handoff=refreshed_987654321"
    assert calls == [
        "POST /api/auth/desktop/web-handoff",
        "POST /api/auth/refresh",
        "POST /api/auth/desktop/web-handoff",
    ]


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(404, json={"detail": "not found"}),
        httpx.Response(500, json={"detail": "boom"}),
        httpx.Response(200, json={"url": "https://evil.example/recharge#handoff=1234567890123456"}),
        httpx.Response(200, json={"url": "http://www.raixis.com/recharge#handoff=1234567890123456"}),
    ],
)
def test_request_recharge_url_falls_back_silently_on_error_or_untrusted_host(reply):
    fallback = "https://staging.raixis.com/recharge?tab=credits&from=stardive"
    url = raixis_auth.request_recharge_url(
        access_token="tok-1",
        api_base_url="https://api.raixis.com",
        transport=httpx.MockTransport(lambda _req: reply),
        fallback_url=fallback,
    )
    assert url == fallback


def test_request_recharge_url_falls_back_on_timeout_or_signed_out():
    def raise_timeout(_req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    assert (
        raixis_auth.request_recharge_url(
            access_token="tok-1",
            api_base_url="https://api.raixis.com",
            transport=httpx.MockTransport(raise_timeout),
        )
        == raixis_auth.RECHARGE_URL
    )
    assert (
        raixis_auth.request_recharge_url(
            store=_MemoryStore(None),
            api_base_url="https://api.raixis.com",
            use_env_token=False,
        )
        == raixis_auth.RECHARGE_URL
    )


def test_cli_recharge_url_json_outputs_handoff_url(monkeypatch, capsys):
    expected = "https://www.raixis.com/recharge?tab=credits&from=stardive#handoff=cli_ticket_0123456789"
    monkeypatch.setattr(raixis_auth, "request_recharge_url", lambda **_kw: expected)
    rc = cli.cmd_recharge_url(SimpleNamespace(json=True, fallback_url=None))
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "url": expected}


def test_windows_bridge_recharge_opens_handoff_url_and_rejects_untrusted_host(monkeypatch):
    bridge_path = Path(__file__).resolve().parents[1] / "clients" / "windows-app" / "bridge.py"
    monkeypatch.setattr(sys, "path", list(sys.path))
    if sys.platform != "win32":
        monkeypatch.setitem(sys.modules, "native", Mock())
    spec = importlib.util.spec_from_file_location("stardive_win_bridge_test", bridge_path)
    assert spec and spec.loader
    bridge = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, bridge)
    spec.loader.exec_module(bridge)

    opened: list[str] = []
    monkeypatch.setattr(bridge, "_open_external_url", lambda url: opened.append(url) or True)

    handoff = "https://www.raixis.com/recharge?tab=credits&from=stardive#handoff=win_ticket_1234567890"
    monkeypatch.setattr(raixis_auth, "request_recharge_url", lambda: handoff)
    monkeypatch.setenv("STARDIVE_EDITION", "opensource")
    with pytest.raises(bridge.Failure, match="开源自编译版"):
        bridge.run({"op": "recharge"})
    assert opened == []

    monkeypatch.setenv("STARDIVE_EDITION", "official")
    with monkeypatch.context() as legacy:
        legacy.delattr(raixis_auth, "request_recharge_url")
        assert bridge.run({"op": "recharge"}) == {}
        assert opened == [raixis_auth.RECHARGE_URL]
    opened.clear()

    assert bridge.run({"op": "recharge"}) == {}
    assert opened[-1] == handoff

    # Defense in depth: even if helper returned an untrusted host, bridge falls back to default URL
    monkeypatch.setattr(raixis_auth, "request_recharge_url", lambda: "https://evil.example/recharge#handoff=abc")
    assert bridge.run({"op": "recharge"}) == {}
    assert opened[-1] == "https://www.raixis.com/recharge?tab=credits&from=stardive"
