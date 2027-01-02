import asyncio

import httpx
import pytest

from freefall import cli, datadir
from freefall.capture import displays
from freefall.cli import _local_servers
from freefall.config import Config


def test_local_servers_requires_200_openai_json_and_skips_loopback_proxy(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")

    def handler(request: httpx.Request) -> httpx.Response:
        port = request.url.port
        if port == 11434:
            return httpx.Response(200, json={"object": "list", "data": [{"id": "llama3"}]})
        if port == 1234:
            return httpx.Response(403, text="proxy denied")
        if port == 8000:
            return httpx.Response(200, text="<html>not an openai server</html>")
        raise AssertionError(f"unexpected port {port}")

    cfg = Config()
    status = dict(asyncio.run(_local_servers(cfg, transport=httpx.MockTransport(handler))))
    assert status["ollama"] == f"reachable at {cfg.base_url('ollama')} (1 models)"
    assert status["lmstudio"] == f"HTTP 403 ({cfg.base_url('lmstudio')})"
    assert status["vllm"] == f"unexpected response ({cfg.base_url('vllm')})"


def test_local_servers_loopback_does_not_hit_proxy(monkeypatch):
    seen_trust_env = []
    real_client = httpx.AsyncClient

    class SpyClient(real_client):
        def __init__(self, *args, **kwargs):
            seen_trust_env.append(kwargs.get("trust_env", True))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", SpyClient)
    status = dict(
        asyncio.run(
            _local_servers(
                Config(), transport=httpx.MockTransport(lambda request: httpx.Response(503, text="Service Unavailable"))
            )
        )
    )
    assert seen_trust_env == [False, True]
    assert all(not msg.startswith("reachable") for msg in status.values())


def test_local_servers_sends_bearer_auth_when_ollama_api_key_is_set(monkeypatch):
    # public #1276, #1283: Ollama's key goes to Ollama's address only.
    token = "-".join(["synthetic", "ollama", "doctor"])
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    seen_headers: dict[int, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        port = request.url.port
        seen_headers[port] = request.headers.get("authorization")
        if port == 11434:
            if request.headers.get("authorization") != f"Bearer {token}":
                return httpx.Response(401, json={"error": "API key required"})
            return httpx.Response(200, json={"object": "list", "data": [{"id": "qwen"}]})
        return httpx.Response(503, text="down")

    cfg = Config()
    status_no_key = dict(asyncio.run(_local_servers(cfg, transport=httpx.MockTransport(handler))))
    assert seen_headers[11434] is None
    assert status_no_key["ollama"] == f"HTTP 401 ({cfg.base_url('ollama')})"

    monkeypatch.setenv("OLLAMA_API_KEY", token)
    seen_headers.clear()
    status_with_key = dict(asyncio.run(_local_servers(cfg, transport=httpx.MockTransport(handler))))
    assert seen_headers[11434] == f"Bearer {token}"
    assert seen_headers[1234] is None and seen_headers[8000] is None
    assert status_with_key["ollama"] == f"reachable at {cfg.base_url('ollama')} (1 models)"


@pytest.mark.parametrize("vendor", ["lmstudio", "vllm"])
@pytest.mark.parametrize(
    "listed,ping,ok",
    [
        ("team/vision:4b", None, True),
        ("team/vision:8b", None, False),
        ("Team/vision:4b", None, False),
        ("team/vision:8b", "other", False),
        (None, None, False),
        ("team/vision:8b", "failed", False),
        ("team/vision:8b", "answered", True),
    ],
)
def test_doctor_selected_loopback_model(monkeypatch, capsys, vendor, listed, ping, ok):
    for name in ("LMSTUDIO", "VLLM", "OLLAMA"):
        monkeypatch.delenv(f"FREEFALL_{name}_BASE_URL", raising=False)
    cfg = Config(provider=f"{vendor}:team/vision:4b", decider="local", stt="off", key_envs={})
    calls, pings = [], []
    endpoint = cfg.base_url(vendor) + "/models"

    def respond(request):
        calls.append((request.method, str(request.url)))
        model = listed if str(request.url) == endpoint else "team/vision:4b"
        rows = [None, {"id": " "}, {"id": model}]
        if model:
            rows.append({"id": "private-fixture"})
        return httpx.Response(200, json={"data": rows})

    async def fake_ping(spec, cfg):
        pings.append(spec)
        return ping != "failed", "fixture ping"

    monkeypatch.setattr(cli, "_local_servers", lambda cfg: _local_servers(cfg, transport=httpx.MockTransport(respond)))
    monkeypatch.setattr(cli, "_ping", fake_ping)
    monkeypatch.setattr(cli, "_config_from_args", lambda args: cfg)
    monkeypatch.setattr(cli, "_perm_checks", lambda: [])
    monkeypatch.setattr(cli, "_port_open", lambda *args: True)
    monkeypatch.setattr(cli, "app_selection", lambda: (None, None))
    monkeypatch.setattr(cli.app_status, "check", lambda: ([], [], False))
    monkeypatch.setattr(displays, "list_displays", lambda: [])
    monkeypatch.setattr(displays, "cursor_position", lambda: (0, 0))
    monkeypatch.setattr(datadir, "report", lambda path: [])
    for check in ("pointer_check", "voice_check"):
        monkeypatch.setattr(cli, check, lambda cfg: ("ok", None))

    spec = f"{vendor}:other" if ping == "other" else cfg.provider
    args = ["--ping", "--ping-spec", spec] if ping else []
    assert cli.main(["doctor", *args]) == 0
    out = " ".join(capsys.readouterr().out.split())
    assert calls == [("GET", cfg.base_url(v) + "/models") for v in ("ollama", "lmstudio", "vllm")]
    assert pings == ([spec] if ping else [])
    assert ("All good" in out) == ok
    assert ("answered the text ping" in out) == (ping == "answered")
    assert ("--ping-spec" in out) == (listed is not None and not ok and ping != "failed")
    assert "private-fixture" not in out
    if listed is None:
        assert "(0 models)" in out
        assert "team/vision" not in out.split("To fix (", 1)[-1]
    elif listed != "team/vision:4b":
        assert listed not in out
        assert f"{cli.LOCAL_SERVERS[vendor][0]} did not list the configured model ID." in out


@pytest.mark.parametrize("provider", ["lmstudio:sample", "vllm:sample", "ollama:sample"])
def test_doctor_does_not_infer_aliases_for_remote_servers_or_ollama(monkeypatch, provider):
    vendor = provider.split(":")[0]
    monkeypatch.delenv(f"FREEFALL_{vendor.upper()}_BASE_URL", raising=False)
    cfg = Config(provider=provider, key_envs={})
    if vendor != "ollama":
        cfg.base_urls[vendor] = "https://gateway.example.invalid/v1"
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"data": [{"id": "other"}]}))
    status = dict(asyncio.run(_local_servers(cfg, transport=transport)))
    assert status[vendor] == f"reachable at {cfg.base_url(vendor)} (1 models)"
