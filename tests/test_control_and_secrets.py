"""Regression tests for Issue #4 (external control default-off & peer confirmation)
and Issue #6 (stdin secret delivery & Keychain-owned in-memory stores)."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from ws_test_server import APP_OWNER_TOKEN, owner_fields, socket_dir, ws_connection

from freefall import cli, raixis_auth, secrets_store, server
from freefall.config import Config, load_config
from freefall.server import Hub, take_owner_token
from freefall.stardive import context as sd_context


@pytest.fixture(autouse=True)
def reset_secret_store():
    secrets_store.reset()
    yield
    secrets_store.reset()


# ------------------------------------------------------------------ #4: External control channel


def test_app_owned_brain_disables_control_channel_by_default(monkeypatch, tmp_path):
    """Owner-only brains launched by the desktop app must not expose control sockets or active-control.json."""
    target = tmp_path / "active-control.json"
    sock = tmp_path / "control.sock"
    monkeypatch.setattr(server, "active_control_path", lambda: target)
    monkeypatch.setattr(server, "socket_path", lambda _port: sock)
    monkeypatch.setattr(server, "take_owner_token", lambda: APP_OWNER_TOKEN)

    start_unix = AsyncMock(side_effect=AssertionError("unix control socket must not start by default"))
    start_win = AsyncMock(side_effect=AssertionError("windows control listener must not start by default"))
    monkeypatch.setattr(asyncio, "start_unix_server", start_unix, raising=False)
    monkeypatch.setattr(server, "_start_windows_control", start_win)

    @asynccontextmanager
    async def fake_listen(*args, **kwargs):
        yield Mock(sockets=[Mock(getsockname=lambda: ("127.0.0.1", 49152))])

    monkeypatch.setattr(server, "listen", fake_listen)

    async def run():
        ready = asyncio.Event()
        task = asyncio.create_task(
            server.serve("127.0.0.1", 49152, Config(provider="fake", decider="fake"), on_ready=lambda *_: ready.set())
        )
        await asyncio.wait_for(ready.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert not target.exists()
    assert not sock.exists()
    start_unix.assert_not_awaited()
    start_win.assert_not_awaited()


def test_untrusted_cwd_config_cannot_enable_external_control(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "stardive.toml").write_text("external_control = true\n", encoding="utf-8")
    monkeypatch.setattr("freefall.config.CONFIG_PATHS", [Path("stardive.toml")])
    monkeypatch.setattr("freefall.config.CWD_CONFIG", Path("stardive.toml"))
    cfg = load_config()
    assert cfg.external_control is None


def test_external_control_peer_requires_first_access_approval_including_observe(monkeypatch):
    """When external control is enabled on an owner-only brain, foreign local PIDs must
    obtain explicit user confirmation even for read-only operations like `observe`."""
    from freefall import mcp

    async def run():
        hub = Hub(Config(provider="fake", decider="fake", external_control=True), owner_token=APP_OWNER_TOKEN)
        fake_peer = (os.getpid() + 12345, "/usr/local/bin/other-agent")
        hub._peer_resolver = lambda _writer: fake_peer

        with socket_dir() as tmp:
            path = Path(tmp) / "control.sock"
            if sys.platform == "win32":
                pytest.skip("POSIX unix peer credential test")
            control = await asyncio.start_unix_server(hub.control, str(path))
            monkeypatch.setattr(mcp, "socket_path", lambda _port: path)

            confirm_prompts: list[str] = []
            allow_next = False

            async def app_responder(ws):
                async for raw in ws:
                    msg = json.loads(raw)
                    if msg.get("type") == "confirm.request":
                        confirm_prompts.append(msg["data"]["summary"])
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "confirm.reply",
                                    "data": {"confirm_id": msg["data"]["confirm_id"], "approved": allow_next},
                                }
                            )
                        )

            async with control, ws_connection(hub.websocket, tmp + "/ws") as app:
                await app.send(json.dumps({"type": "session.create", "data": {"modes": ["drive"], **owner_fields()}}))
                assert json.loads(await app.recv())["type"] == "session.created"
                responder = asyncio.create_task(app_responder(app))
                try:
                    bridge = mcp.Bridge()
                    # 1. Denied first access -> refused even for read-only `tasks`.
                    allow_next = False
                    with pytest.raises(ValueError, match="external control access denied"):
                        await bridge.call("tasks")
                    assert len(confirm_prompts) == 1
                    assert "other-agent" in confirm_prompts[0]
                    assert "tasks" in confirm_prompts[0]

                    # 2. Approved first access -> allowed and cached for same (pid, path).
                    allow_next = True
                    assert await bridge.call("tasks") == []
                    assert len(confirm_prompts) == 2
                    assert await bridge.call("tasks") == []
                    assert len(confirm_prompts) == 2  # cached for same peer

                    # 3. Different peer process -> prompts again.
                    fake_peer = (os.getpid() + 54321, "/usr/local/bin/second-agent")
                    allow_next = False
                    with pytest.raises(ValueError, match="external control access denied"):
                        await bridge.call("tasks")
                    assert len(confirm_prompts) == 3
                    assert "second-agent" in confirm_prompts[2]
                finally:
                    responder.cancel()
                    await asyncio.gather(responder, return_exceptions=True)

    asyncio.run(run())


# ------------------------------------------------------------------ #6: Stdin secret delivery & Keychain store


def test_stdin_secret_pipe_loads_secrets_without_polluting_environ(monkeypatch):
    monkeypatch.delenv("FREEFALL_OWNER_TOKEN", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("FREEFALL_KEYCHAIN_OWNER", "app")

    mem_key_raw = os.urandom(32)
    mem_key_b64 = base64.b64encode(mem_key_raw).decode("ascii")
    session_obj = {
        "access_token": "tok-access-abc",
        "refresh_token": "tok-refresh-xyz",
        "expires_at": 4_102_444_800.0,
    }
    session_b64 = base64.b64encode(json.dumps(session_obj).encode("utf-8")).decode("ascii")
    payload = {
        "schema": 1,
        "owner_token": APP_OWNER_TOKEN,
        "keys": {"OPENAI_API_KEY": "sk-stdin-only-secret"},
        "raixis_session": session_b64,
        "memory_key": mem_key_b64,
    }

    r_fd, w_fd = os.pipe()
    try:
        os.write(w_fd, (json.dumps(payload) + "\n").encode("utf-8"))
        # Write trailing byte to confirm load_from_stdin stops strictly at '\n' (keeping pipe intact for exit_with_app).
        os.write(w_fd, b"X")
        assert secrets_store.load_from_stdin(fd=r_fd) is True
        assert os.read(r_fd, 1) == b"X"
    finally:
        os.close(r_fd)
        os.close(w_fd)

    # Secrets must NEVER enter os.environ.
    assert "FREEFALL_OWNER_TOKEN" not in os.environ
    assert "OPENAI_API_KEY" not in os.environ

    # Owner token, API key, Raixis session, and memory key all resolve from in-memory store.
    assert take_owner_token() == APP_OWNER_TOKEN
    assert take_owner_token() is None  # consumed once
    cfg = Config()
    assert cfg.api_key("openai") == "sk-stdin-only-secret"
    assert cfg.api_key_source("openai") == "OPENAI_API_KEY"

    store = raixis_auth.default_store()
    assert isinstance(store, raixis_auth.MemoryCredentialStore)
    loaded = store.load()
    assert loaded is not None and loaded.access_token == "tok-access-abc"

    # Memory key resolves without calling /usr/bin/security.
    monkeypatch.setattr(
        sd_context,
        "_run_security",
        lambda *_a, **_kw: pytest.fail("/usr/bin/security must not be called when memory_key is fed over stdin"),
    )
    assert sd_context.load_or_create_local_key(use_keychain=True) == mem_key_raw


def test_cmd_login_returns_session_to_app_keychain_owner(monkeypatch, capsys):
    monkeypatch.setenv("FREEFALL_KEYCHAIN_OWNER", "app")
    monkeypatch.delenv("FREEFALL_SECRETS_STDIN", raising=False)

    def fake_login(**_kw):
        store = raixis_auth.default_store()
        assert isinstance(store, raixis_auth.MemoryCredentialStore)
        store.save(
            raixis_auth.RaixisSession(
                access_token="tok-new-access",
                refresh_token="tok-new-refresh",
                expires_at=4_102_444_800.0,
            )
        )
        return {"email": "user@example.com", "credits": 100}

    monkeypatch.setattr(raixis_auth, "login_via_browser", fake_login)
    rc = cli.main(["login", "--json", "--no-browser"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert "_raixis_session" in out
    decoded = json.loads(base64.b64decode(out["_raixis_session"]).decode("utf-8"))
    assert decoded["access_token"] == "tok-new-access"
