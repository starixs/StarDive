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


# ------------------------------------------------------------------ Phase 2-D security regressions (#896/#901)


def test_peer_identity_fails_closed_when_writer_lacks_socket_or_extra_info():
    """PR #901 regressed _peer_identity to return os.getpid() when get_extra_info was absent.
    Production _peer_identity must always fail closed to (None, '')."""
    from types import SimpleNamespace

    assert server._peer_identity(SimpleNamespace()) == (None, "")
    assert server._peer_identity(SimpleNamespace(get_extra_info=lambda _k: None)) == (None, "")


def test_windows_control_enforces_per_process_approval_for_owner_only_hub():
    """Windows loopback TCP control always binds a per-run token; owner_only hubs must still
    enforce per-process peer approval rather than bypassing it when token is non-None."""

    async def ask(port: int, payload: dict) -> dict:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write((json.dumps(payload) + "\n").encode("utf-8"))
            await writer.drain()
            return json.loads((await reader.readline()).decode("utf-8"))
        finally:
            writer.close()

    async def run():
        hub = Hub(Config(provider="fake", decider="fake", external_control=True), owner_token=APP_OWNER_TOKEN)
        fake_peer = (os.getpid() + 22222, r"C:\tools\other-agent.exe")
        hub._peer_resolver = lambda _writer: fake_peer

        with socket_dir() as tmp:
            path = Path(tmp) / "control-win.json"
            control = await server._start_windows_control(hub, path)
            endpoint = json.loads(path.read_text(encoding="utf-8"))
            ctrl_port = endpoint["port"]
            ctrl_token = endpoint["token"]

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
                    # 1. Valid token from foreign peer, user denies -> refused.
                    allow_next = False
                    denied = await ask(ctrl_port, {"op": "tasks", "token": ctrl_token})
                    assert denied == {"error": "external control access denied"}
                    assert len(confirm_prompts) == 1
                    assert "other-agent.exe" in confirm_prompts[0]

                    # 2. User approves -> succeeds and caches for same (pid, path).
                    allow_next = True
                    ok = await ask(ctrl_port, {"op": "tasks", "token": ctrl_token})
                    assert ok == {"value": []}
                    assert len(confirm_prompts) == 2
                    ok_cached = await ask(ctrl_port, {"op": "tasks", "token": ctrl_token})
                    assert ok_cached == {"value": []}
                    assert len(confirm_prompts) == 2

                    # 3. Same process PID -> allowed without prompting.
                    fake_peer = (os.getpid(), r"C:\Program Files\StarDive\python.exe")
                    allow_next = False
                    assert await ask(ctrl_port, {"op": "tasks", "token": ctrl_token}) == {"value": []}
                    assert len(confirm_prompts) == 2
                finally:
                    responder.cancel()
                    await asyncio.gather(responder, return_exceptions=True)

    asyncio.run(run())


def test_unresolved_peer_identity_fails_closed_and_never_wildcard_caches():
    """Unresolved peer identities (None, '') must fail closed immediately without prompting or
    inserting (None, '') into _approved_control_peers; valid PIDs with empty path must not cache."""

    class _MemWriter:
        def __init__(self):
            self.out = b""

        def write(self, data: bytes):
            self.out += data

        async def drain(self):
            pass

        def close(self):
            pass

    async def call_control(hub: Hub, payload: dict, *, token: str | None = None) -> dict:
        r = asyncio.StreamReader()
        r.feed_data((json.dumps(payload) + "\n").encode("utf-8"))
        r.feed_eof()
        w = _MemWriter()
        await hub.control(r, w, token=token)
        return json.loads(w.out.decode("utf-8"))

    async def run():
        hub = Hub(Config(provider="fake", decider="fake", external_control=True), owner_token=APP_OWNER_TOKEN)
        confirm_prompts: list[str] = []

        async def app_responder(ws):
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("type") == "confirm.request":
                    confirm_prompts.append(msg["data"]["summary"])
                    await ws.send(
                        json.dumps(
                            {
                                "type": "confirm.reply",
                                "data": {"confirm_id": msg["data"]["confirm_id"], "approved": True},
                            }
                        )
                    )

        with socket_dir() as tmp:
            async with ws_connection(hub.websocket, tmp + "/ws") as app:
                await app.send(json.dumps({"type": "session.create", "data": {"modes": ["drive"], **owner_fields()}}))
                assert json.loads(await app.recv())["type"] == "session.created"
                responder = asyncio.create_task(app_responder(app))
                try:
                    # Default _peer_identity on in-memory writer lacking get_extra_info -> fail closed!
                    assert await call_control(hub, {"op": "tasks"}) == {"error": "external control access denied"}
                    assert await call_control(hub, {"op": "tasks", "token": "t"}, token="t") == {
                        "error": "external control access denied"
                    }
                    # Explicit invalid peer values -> all fail closed, zero prompts, zero cache entries.
                    for bad_peer in [(None, ""), (0, ""), (-5, "/bin/x"), (True, "/bin/x")]:
                        hub._peer_resolver = lambda _w, p=bad_peer: p
                        assert await call_control(hub, {"op": "tasks"}) == {"error": "external control access denied"}
                    assert confirm_prompts == []
                    assert hub._approved_control_peers == set()

                    # Valid PID with empty path -> prompts every time, never cached under (pid, "").
                    hub._peer_resolver = lambda _w: (os.getpid() + 33333, "")
                    assert await call_control(hub, {"op": "tasks"}) == {"value": []}
                    assert await call_control(hub, {"op": "tasks"}) == {"value": []}
                    assert len(confirm_prompts) == 2
                    assert hub._approved_control_peers == set()
                finally:
                    responder.cancel()
                    await asyncio.gather(responder, return_exceptions=True)

    asyncio.run(run())


def test_parse_win32_tcp_table_owner_pid_matches_client_tuple():
    import socket
    import struct

    c_ip = struct.unpack("=I", socket.inet_aton("127.0.0.1"))[0]
    s_ip = struct.unpack("=I", socket.inet_aton("127.0.0.1"))[0]
    # Pack 2 rows: row 0 is the server side, row 1 is the client side.
    raw = struct.pack("<I", 2)
    raw += struct.pack("<6I", 5, s_ip, socket.htons(54321), c_ip, socket.htons(60001), 1111)
    raw += struct.pack("<6I", 5, c_ip, socket.htons(60001), s_ip, socket.htons(54321), 9876)
    assert server._parse_win32_tcp_table_owner_pid(raw, "127.0.0.1", 60001, "127.0.0.1", 54321) == 9876
    assert server._parse_win32_tcp_table_owner_pid(raw, "127.0.0.1", 60002, "127.0.0.1", 54321) is None


def test_redact_scrubs_secrets_store_values_not_in_environ(monkeypatch):
    """Non-prefix UUID keys, consumed owner tokens, decoded Raixis tokens, memory keys,
    and sync tokens stored ONLY in secrets_store must be redacted by redact() and error_text()."""
    from freefall.redact import MARK, error_text, redact

    monkeypatch.delenv("ARK_API_KEY", raising=False)
    monkeypatch.delenv("FREEFALL_OWNER_TOKEN", raising=False)

    uuid_key = "550e8400-e29b-41d4-a716-446655440000"
    raixis_access = "rx-plain-access-no-prefix-12345678"
    raixis_refresh = "rx-plain-refresh-no-prefix-87654321"
    sync_tok = "sync-" + "ab" * 24
    mem_key_b64 = base64.b64encode(b"\x42" * 32).decode("ascii")
    session_b64 = base64.b64encode(
        json.dumps(
            {
                "access_token": raixis_access,
                "refresh_token": raixis_refresh,
                "expires_at": 4_102_444_800.0,
            }
        ).encode("utf-8")
    ).decode("ascii")

    secrets_store.apply_payload(
        {
            "schema": 1,
            "owner_token": APP_OWNER_TOKEN,
            "keys": {"ARK_API_KEY": uuid_key},
            "raixis_session": session_b64,
            "memory_key": mem_key_b64,
            "raixis_sync_socket": "/tmp/fake-sync.sock",
            "raixis_sync_token": sync_tok,
        }
    )
    # Consume owner_token as server.serve() does at startup — it must STILL be redacted!
    assert take_owner_token() == APP_OWNER_TOKEN
    assert take_owner_token() is None

    for secret in (uuid_key, APP_OWNER_TOKEN, raixis_access, raixis_refresh, session_b64, mem_key_b64, sync_tok):
        redacted = redact(f"upstream failed with {secret} on retry")
        assert secret not in redacted and MARK in redacted
        err = error_text(RuntimeError(f"gateway echoed {secret}"))
        assert secret not in err and MARK in err


@pytest.mark.skipif(sys.platform == "win32", reason="AF_UNIX Keychain sync is macOS/POSIX-only")
def test_memory_credential_store_persists_rotated_refresh_token_via_sync_socket_and_uses_refresh_lock(monkeypatch):
    """macOS stardive serve (MemoryCredentialStore) must share a cross-process refresh lock and
    persist rotated single-use refresh tokens back to the app Keychain owner over the sync socket."""
    import socket as sock_mod
    import threading

    import httpx

    monkeypatch.setenv("FREEFALL_KEYCHAIN_OWNER", "app")
    sync_token = "c" * 64
    initial = {
        "access_token": "acc-old-11111111",
        "refresh_token": "ref-old-11111111",
        "expires_at": 1.0,  # expired
    }
    state = {"saved": base64.b64encode(json.dumps(initial).encode("utf-8")).decode("ascii"), "ops": []}

    with socket_dir() as tmp:
        sock_path = str(Path(tmp) / "ksync.sock")
        srv = sock_mod.socket(sock_mod.AF_UNIX, sock_mod.SOCK_STREAM)
        srv.bind(sock_path)
        srv.listen(4)
        srv.settimeout(0.2)
        stop_ev = threading.Event()

        def serve_sync():
            while not stop_ev.is_set():
                try:
                    conn, _ = srv.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                with conn:
                    conn.settimeout(2.0)
                    raw = b""
                    while not raw.endswith(b"\n"):
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        raw += chunk
                    req = json.loads(raw.decode("utf-8"))
                    if req.get("token") != sync_token:
                        conn.sendall(b'{"ok":false,"error":"unauthorized"}\n')
                        continue
                    op = req.get("op")
                    state["ops"].append(op)
                    if op == "load":
                        conn.sendall((json.dumps({"ok": True, "raixis_session": state["saved"]}) + "\n").encode())
                    elif op == "save":
                        state["saved"] = req["raixis_session"]
                        conn.sendall(b'{"ok":true}\n')
                    elif op == "clear":
                        state["saved"] = None
                        conn.sendall(b'{"ok":true}\n')

        t = threading.Thread(target=serve_sync, daemon=True)
        t.start()
        try:
            secrets_store.apply_payload(
                {
                    "schema": 1,
                    "raixis_session": state["saved"],
                    "raixis_sync_socket": sock_path,
                    "raixis_sync_token": sync_token,
                }
            )
            store = raixis_auth.default_store()
            assert isinstance(store, raixis_auth.MemoryCredentialStore)
            # Cross-process refresh lock must match MacOSKeychainStore's lock path.
            lock_path = raixis_auth._refresh_lock_path(store)
            assert lock_path is not None
            assert lock_path == raixis_auth._refresh_lock_path(raixis_auth.MacOSKeychainStore())

            # Refresh rotates single-use refresh_token and persists back to app Keychain via sync socket.
            transport = httpx.MockTransport(
                lambda req: httpx.Response(
                    200,
                    json={
                        "access_token": "acc-new-22222222",
                        "refresh_token": "ref-new-22222222",
                        "expires_in": 3600,
                    },
                )
            )
            token = raixis_auth.get_access_token(
                store=store,
                api_base_url="https://api.raixis.example",
                transport=transport,
                use_env_token=False,
            )
            assert token == "acc-new-22222222"
            assert "save" in state["ops"]
            persisted = json.loads(base64.b64decode(state["saved"]).decode("utf-8"))
            assert persisted["access_token"] == "acc-new-22222222"
            assert persisted["refresh_token"] == "ref-new-22222222"
            assert secrets_store.raixis_session_dirty() is False

            # External rotation written to Keychain (e.g. by `stardive whoami`) is visible on next load().
            ext = {
                "access_token": "acc-ext-33333333",
                "refresh_token": "ref-ext-33333333",
                "expires_at": 4_102_444_800.0,
            }
            state["saved"] = base64.b64encode(json.dumps(ext).encode("utf-8")).decode("ascii")
            reloaded = store.load()
            assert reloaded is not None and reloaded.refresh_token == "ref-ext-33333333"
        finally:
            stop_ev.set()
            srv.close()
            t.join(timeout=2.0)


def test_launch_windows_cmd_brain_uses_stdin_secrets_and_private_token_file(monkeypatch, tmp_path):
    """stardive.cmd launcher helper must deliver owner_token via FREEFALL_SECRETS_STDIN=1 stdin JSON
    and a private token file — never placing FREEFALL_OWNER_TOKEN in env or argv."""
    import io

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("FREEFALL_OWNER_TOKEN", "stale-" + "0" * 40)
    monkeypatch.setenv("STARDIVE_BRAIN_CMD", str(tmp_path / "stardive-brain.cmd"))

    captured: dict = {}

    class _FakeProc:
        def __init__(self):
            self.stdin = io.BytesIO()
            self.closed = False
            orig_close = self.stdin.close

            def track_close():
                captured["stdin_bytes"] = self.stdin.getvalue()
                self.closed = True
                orig_close()

            self.stdin.close = track_close

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return _FakeProc()

    monkeypatch.setattr(server.subprocess, "Popen", fake_popen)
    token_file = Path(server.launch_windows_cmd_brain())
    assert token_file.is_file()
    assert token_file.parent == tmp_path / ".stardive"
    token = token_file.read_text(encoding="ascii").strip()
    assert len(token) == 64 and all(c in "0123456789abcdef" for c in token)
    if sys.platform != "win32":
        assert (token_file.stat().st_mode & 0o777) == 0o600

    env = captured["kwargs"]["env"]
    assert env.get("FREEFALL_SECRETS_STDIN") == "1"
    assert "FREEFALL_OWNER_TOKEN" not in env
    assert "FREEFALL_OWNER_TOKEN_FILE" not in env
    assert token not in str(captured["cmd"])
    payload = json.loads(captured["stdin_bytes"].decode("utf-8"))
    assert payload == {"schema": 1, "owner_token": token}
    assert captured["stdin_bytes"].endswith(b"\n")


# ------------------------------------------------------------------ Round 1 review hardening regressions


@pytest.mark.skipif(sys.platform == "win32", reason="AF_UNIX Keychain sync is macOS/POSIX-only")
def test_memory_credential_store_preserves_session_on_transient_sync_error_and_clears_only_on_not_found(monkeypatch):
    """Transient Keychain lock errors (ok=false) must NOT wipe the in-memory session;
    only explicit not-found (ok=true, raixis_session=null) clears it."""
    import socket as sock_mod
    import threading

    monkeypatch.setenv("FREEFALL_KEYCHAIN_OWNER", "app")
    sync_token = "d" * 64
    initial = {
        "access_token": "acc-keep-11111111",
        "refresh_token": "ref-keep-11111111",
        "expires_at": 4_102_444_800.0,
    }
    initial_b64 = base64.b64encode(json.dumps(initial).encode("utf-8")).decode("ascii")
    reply_mode = {"mode": "transient_error"}

    with socket_dir() as tmp:
        sock_path = str(Path(tmp) / "ksync-err.sock")
        srv = sock_mod.socket(sock_mod.AF_UNIX, sock_mod.SOCK_STREAM)
        srv.bind(sock_path)
        srv.listen(4)
        srv.settimeout(0.2)
        stop_ev = threading.Event()

        def serve_sync():
            while not stop_ev.is_set():
                try:
                    conn, _ = srv.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                with conn:
                    conn.settimeout(2.0)
                    raw = b""
                    while not raw.endswith(b"\n"):
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        raw += chunk
                    if reply_mode["mode"] == "transient_error":
                        conn.sendall(b'{"ok":false,"error":"keychain_unavailable"}\n')
                    else:
                        conn.sendall(b'{"ok":true,"raixis_session":null}\n')

        t = threading.Thread(target=serve_sync, daemon=True)
        t.start()
        try:
            secrets_store.apply_payload(
                {
                    "schema": 1,
                    "raixis_session": initial_b64,
                    "raixis_sync_socket": sock_path,
                    "raixis_sync_token": sync_token,
                }
            )
            store = raixis_auth.default_store()
            assert isinstance(store, raixis_auth.MemoryCredentialStore)

            # Transient Keychain lock -> preserves in-memory fallback!
            loaded = store.load()
            assert loaded is not None and loaded.access_token == "acc-keep-11111111"
            assert secrets_store.get_raixis_session() == initial_b64

            # Explicit not-found (logout) -> clears in-memory session.
            reply_mode["mode"] = "not_found"
            assert store.load() is None
            assert secrets_store.get_raixis_session() is None
        finally:
            stop_ev.set()
            srv.close()
            t.join(timeout=2.0)


def test_launch_windows_cmd_brain_hardens_command_env_and_directory(monkeypatch, tmp_path):
    """P1-2 & P2-4: reject quotes/newlines/NUL in brain_cmd, strip FREEFALL_EXIT_WITH_APP &
    FREEFALL_EXTERNAL_CONTROL, avoid `call` double-parsing on Windows, and refuse symlink / insecure dir."""
    import io
    from types import SimpleNamespace

    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    # 1. Reject quotes, CR, LF, NUL in brain_cmd before creating any file or spawning.
    for bad in ('C:\\a"b\\stardive-brain.cmd', "C:\\a\nb\\s.cmd", "C:\\a\rb\\s.cmd", "C:\\a\x00b\\s.cmd"):
        with pytest.raises(ValueError):
            server.launch_windows_cmd_brain(bad)

    # 2. Refuse symlink directory and insecure world-writable directory on POSIX.
    if sys.platform != "win32":
        real_dir = tmp_path / "real-dir"
        real_dir.mkdir(mode=0o700)
        link_dir = tmp_path / "link-dir"
        link_dir.symlink_to(real_dir)
        with pytest.raises(PermissionError):
            server._create_private_owner_token_file(link_dir, "a" * 64)

        wide_dir = tmp_path / "wide-dir"
        wide_dir.mkdir(mode=0o777)
        wide_dir.chmod(0o777)
        with pytest.raises(PermissionError):
            server._create_private_owner_token_file(wide_dir, "a" * 64)

    # 3. Strip FREEFALL_EXIT_WITH_APP & FREEFALL_EXTERNAL_CONTROL; Windows cmd omits `call`.
    monkeypatch.setenv("FREEFALL_EXIT_WITH_APP", "1")
    monkeypatch.setenv("FREEFALL_EXTERNAL_CONTROL", "1")
    monkeypatch.setenv("freefall_external_control", "true")
    captured: dict = {}

    class _FakeProc:
        def __init__(self):
            self.stdin = io.BytesIO()

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return _FakeProc()

    monkeypatch.setattr(server.subprocess, "Popen", fake_popen)
    # Simulate Windows command construction cleanly without invoking win32security.
    with monkeypatch.context() as win_mp:
        win_mp.setattr(server.os, "name", "nt")
        win_mp.setattr(
            server.subprocess,
            "STARTUPINFO",
            lambda: SimpleNamespace(dwFlags=0, wShowWindow=0),
            raising=False,
        )
        win_mp.setattr(server.subprocess, "STARTF_USESHOWWINDOW", 1, raising=False)
        win_mp.setattr(server.subprocess, "CREATE_NEW_CONSOLE", 0x10, raising=False)
        # Ensure _create_private_owner_token_file falls back to os.open when win32security is absent.
        token_file_str = server.launch_windows_cmd_brain(r"C:\Program Files\StarDive\stardive-brain.cmd")
    token_file = Path(token_file_str)
    assert token_file.is_file()
    env = captured["kwargs"]["env"]
    assert "FREEFALL_EXIT_WITH_APP" not in env
    assert "FREEFALL_EXTERNAL_CONTROL" not in env
    assert "freefall_external_control" not in env
    assert "FREEFALL_OWNER_TOKEN" not in env
    assert "FREEFALL_OWNER_TOKEN_FILE" not in env
    assert env["FREEFALL_SECRETS_STDIN"] == "1"
    assert isinstance(captured["cmd"], str)
    assert " call " not in captured["cmd"].lower()
    assert '"%STARDIVE_BRAIN_CMD%" --only-named-hosted >CON 2>&1' in captured["cmd"]


def test_legacy_env_owner_token_is_redacted_after_take_owner_token(monkeypatch):
    """Minor redaction nit: legacy FREEFALL_OWNER_TOKEN popped from os.environ must stay redacted."""
    from freefall.redact import MARK, redact

    legacy_tok = "e" * 64
    monkeypatch.setenv("FREEFALL_OWNER_TOKEN", legacy_tok)
    assert take_owner_token() == legacy_tok
    assert "FREEFALL_OWNER_TOKEN" not in os.environ
    scrubbed = redact(f"debug leaked {legacy_tok} end")
    assert legacy_tok not in scrubbed and MARK in scrubbed


def test_concurrent_confirmations_serialize_fifo_and_emit_waiting_label():
    """Concurrent confirm.request calls (e.g. terminal command + external MCP peer) must
    serialize so only one confirmation is active at a time, emit Waiting for you, and
    ensure a single '同意' approves ONLY the first confirmation—never the second."""
    from freefall.server.session import Session

    async def run():
        s = Session(Config(provider="fake", decider="fake"))
        emitted: list[tuple[str, dict]] = []

        async def fake_emit(kind, **data):
            emitted.append((kind, data))

        s.emit = fake_emit
        s.status = "Working"

        req_a = asyncio.create_task(
            s.request("term-1", "confirm.request", 5, confirm_id="term-1", summary="确认在终端执行命令：npm install？")
        )
        await asyncio.sleep(0)
        # Second concurrent confirmation arrives while first is still awaiting user input.
        req_b = asyncio.create_task(
            s.request("mcp-2", "confirm.request", 5, confirm_id="mcp-2", summary="允许本机外部进程调用 tasks 吗？")
        )
        await asyncio.sleep(0)

        # Only confirm A is on screen and Waiting for you was emitted before confirm.request.
        confirm_events = [d for k, d in emitted if k == "confirm.request"]
        assert [d["confirm_id"] for d in confirm_events] == ["term-1"]
        assert ("computer.label.updated", {"label": "Waiting for you"}) in emitted
        assert list(s._pending_confirms.keys()) == ["term-1"]

        # Typed "同意" resolves ONLY A; B must NOT be approved by A's reply.
        await s.receive(json.dumps({"type": "input.text.append", "data": {"text": "同意"}}))
        assert await req_a is True
        await asyncio.sleep(0)

        # Now B becomes active and waits for its own explicit reply.
        confirm_events = [d for k, d in emitted if k == "confirm.request"]
        assert [d["confirm_id"] for d in confirm_events] == ["term-1", "mcp-2"]
        assert not req_b.done()
        assert list(s._pending_confirms.keys()) == ["mcp-2"]

        # Expanded cancel phrases ("停下" / "不行") decline B cleanly and restore prior Working label.
        await s.receive(json.dumps({"type": "input.text.append", "data": {"text": "停下"}}))
        assert await req_b is False
        assert s.status == "Working"

    asyncio.run(run())


def test_cancel_phrases_and_qwen_declined_confirm_message():
    """'停下' and '不行' decline confirmations, and declined actions explain cancellation
    rather than reporting a screen-changed ('not_dispatched') error."""
    from freefall.live import spoken_decision
    from freefall.live.qwen_direct import _failure_reply_message, _is_confirm_cancel_phrase

    summary = "确认在终端执行命令：npm install？"
    for phrase in ("停下", "停下！", "不行", "不行。"):
        assert spoken_decision.declined(phrase) is True
        assert spoken_decision.decide_confirmation(phrase, summary) is False
        assert _is_confirm_cancel_phrase(phrase) is True

    declined_msg = _failure_reply_message("confirm_declined")
    assert "取消" in declined_msg and "画面发生变化" not in declined_msg
    timeout_msg = _failure_reply_message("confirm_timeout")
    assert "超时" in timeout_msg and "画面发生变化" not in timeout_msg


def test_qwen_live_voice_confirmation_emits_client_verifiable_transcript_without_interrupt():
    """When Qwen live voice is actively listening during a confirm.request (e.g. terminal command),
    begin_confirmation enables voice=True, spoken '同意' emits live.transcript(confirm_id, audio_seq)
    without interrupting the waiting task, and spoken '不行' declines immediately."""
    from types import SimpleNamespace
    from freefall.live.qwen_direct import QwenDirectLiveAgent
    from freefall.server.session import Session

    class _FakeTranscriber:
        def __init__(self, reply: str):
            self.reply = reply

        async def transcribe(self, pcm: bytes, sample_rate: int) -> str:
            return self.reply

    async def run():
        s = Session(Config(provider="fake", decider="fake"))
        emitted: list[tuple[str, dict]] = []

        async def fake_emit(kind, **data):
            emitted.append((kind, data))

        s.emit = fake_emit
        s.status = "Working"

        agent = object.__new__(QwenDirectLiveAgent)
        agent.s = s
        agent.rate = 24000
        agent._closed = False
        agent._audio_paused = False
        agent.duplex = None
        agent.native_vad = None
        agent._confirm_transcriber = _FakeTranscriber("同意")
        agent._wire_confirm_id = None
        agent._wire_confirm_mic_seq = None
        agent._wire_confirm_vad = None
        agent._wire_confirm_pcm = bytearray()
        agent._wire_confirm_tasks = set()
        agent._bg_tasks = set()
        agent._pcm16_buf = bytearray()
        agent.vad = SimpleNamespace(reset=lambda: None)
        agent.onset_gate = SimpleNamespace(reset=lambda: None)
        interrupted = []
        agent._interrupt_for_voice = lambda *a, **kw: interrupted.append((a, kw))
        s.live = agent

        # 1) Spoken "同意" emits client-verifiable live.transcript with confirm_id + audio_seq.
        req_task = asyncio.create_task(
            s.request(
                "term-voice-1", "confirm.request", 5, confirm_id="term-voice-1", summary="确认在终端执行命令：ls？"
            )
        )
        await asyncio.sleep(0)
        req_ev = next(d for k, d in emitted if k == "confirm.request")
        assert req_ev.get("voice") is True

        agent.note_microphone(42, b"\x01\x02" * 480)
        agent._dispatch_wire_confirm_utterance("term-voice-1", b"\x01\x02" * 1600, 42)
        await asyncio.sleep(0.05)
        assert not interrupted
        tr = [d for k, d in emitted if k == "live.transcript" and d.get("confirm_id") == "term-voice-1"]
        assert len(tr) == 1
        assert tr[0]["role"] == "user" and tr[0]["final"] is True
        assert tr[0]["text"] == "同意" and tr[0]["audio_seq"] == 42
        # Brain never self-approves without client confirm.reply.
        assert not req_task.done()
        s.resolve("term-voice-1", True)
        assert await req_task is True

        # 2) Spoken "不行" declines directly on the server.
        agent._confirm_transcriber = _FakeTranscriber("不行")
        req_task2 = asyncio.create_task(
            s.request(
                "term-voice-2", "confirm.request", 5, confirm_id="term-voice-2", summary="确认在终端执行命令：rm？"
            )
        )
        await asyncio.sleep(0)
        agent._dispatch_wire_confirm_utterance("term-voice-2", b"\x01\x02" * 1600, 43)
        assert await req_task2 is False
        assert not interrupted

    asyncio.run(run())
