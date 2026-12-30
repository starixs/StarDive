"""TDD contract tests for de-platforming shared Python brain/server code (Step 3 + Step 5)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from functools import partial
import json
from pathlib import Path
import time
import types
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
from PIL import Image
import pytest

import freefall.act.keys as act_keys
from freefall.commands import parse_line
from freefall.config import RAIXIS_STARDIVE, Config
from freefall.live.qwen_direct import QwenDirectLiveAgent, _failure_reply_message, dsl_to_stardive_line
from freefall.live.seed_trace import ERRORS, error_code
from freefall.providers import _http
from freefall.providers.ark import ArkProvider
from freefall.providers.base import ProviderError, StreamTiming, blip_delay
from freefall.providers.openai_compatible import OpenAICompatibleProvider
from freefall.safety.gate import TypedLine
from freefall.server.dispatch import WireGate, WireSink
from freefall.server.session import HEADER, Session
from freefall.stardive.dsl import ActionCommand, parse_dsl_line

ROOT = Path(__file__).resolve().parents[1]


def _jpeg_bytes(w: int = 640, h: int = 400, color: tuple[int, int, int] = (40, 80, 120)) -> bytes:
    import io

    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def test_dead_windows_legacy_modules_and_branches_removed():
    """Step 3: windows_caption, _windows_desktop, ClickHistory, STARDIVE_WINDOWS_ASR, STARDIVE_PACE removed."""
    assert not (ROOT / "src" / "freefall" / "server" / "windows_caption.py").exists()
    assert not (ROOT / "tests" / "test_windows_caption.py").exists()
    assert not (ROOT / "tests" / "test_windows_click_history.py").exists()

    pkg_ps1 = (ROOT / "windows-ui" / "package.ps1").read_text(encoding="utf-8")
    assert "windows_caption" not in pkg_ps1

    dispatch_py = (ROOT / "src" / "freefall" / "server" / "dispatch.py").read_text(encoding="utf-8")
    for dead_token in (
        "windows_caption",
        "_windows_desktop",
        "ClickHistory",
        "click_history",
        "desktop_approval",
        "caption_points",
        "caption_click",
        "STARDIVE_PACE",
    ):
        assert dead_token not in dispatch_py, f"dead token {dead_token!r} remains in dispatch.py"

    session_py = (ROOT / "src" / "freefall" / "server" / "session.py").read_text(encoding="utf-8")
    for dead_token in ("ClickHistory", "click_history", "STARDIVE_WINDOWS_ASR"):
        assert dead_token not in session_py, f"dead token {dead_token!r} remains in session.py"


def test_wire_gate_windows_local_task_requires_owner_proof(monkeypatch):
    """Step 3.2: legacy `s.desktop` object without `owner_proof` no longer grants local approval policy."""
    import brain_host

    brain_host.as_brain_host(monkeypatch, "windows")
    decider = SimpleNamespace(name="structured:ark:test", decide=AsyncMock(return_value=[]))

    unverified_session = SimpleNamespace(
        owner=True,
        owner_proof=None,
        desktop=SimpleNamespace(),
        mode="drive",
        current=1,
        user_tasks={1},
        capabilities=set(),
        platform="windows",
        cfg=Config(),
        state={},
        held=set(),
        typed_line=TypedLine(),
        stopping=False,
        _closed=False,
    )
    gate_unverified = WireGate(unverified_session, decider)
    assert gate_unverified._windows_local_task() is False

    verified_session = SimpleNamespace(**{**unverified_session.__dict__, "owner_proof": "a" * 64, "desktop": None})
    gate_verified = WireGate(verified_session, decider)
    assert gate_verified._windows_local_task() is True


def test_no_stardive_pace_sleep_after_windows_mutating_command(monkeypatch):
    """R-TIME-08: STARDIVE_PACE env var must never add artificial post-write asyncio.sleep in WireSink."""
    import brain_host

    brain_host.as_brain_host(monkeypatch, "windows")
    monkeypatch.setenv("STARDIVE_PACE", "0")

    slept: list[float] = []
    real_sleep = asyncio.sleep

    async def spy_sleep(delay: float):
        slept.append(delay)
        await real_sleep(0)

    monkeypatch.setattr("freefall.server.dispatch.asyncio.sleep", spy_sleep)

    async def run():
        s = Session(Config(provider="fake", decider="fake"), ws=AsyncMock())
        try:
            s.platform = "windows"
            s.owner = True
            s.owner_proof = "a" * 64
            s.mode = "drive"
            s.modes = {"drive"}
            s.cmd_id = "c_1"
            s.request = AsyncMock(return_value={"ok": True, "observed": {"via": "hid-events"}})
            s.media(HEADER.pack(1, 1.0, 1) + _jpeg_bytes())
            frame = s.ring.newest()
            frame.meta.update(display=1, scale=1.0, meta_received=True)
            res = await WireSink(s).execute(parse_line("click 20 20"), frame)
            assert res.error is None
            assert slept == []
        finally:
            await s.close()

    asyncio.run(run())


def test_dsl_to_stardive_line_uses_session_platform_not_host_sys_platform(monkeypatch):
    """P3 / R-CMD-09: dsl_to_stardive_line normalizes delete/backspace by client platform, not host OS."""
    import sys as real_sys

    # 1. Host is macOS ("darwin"), client is Windows ("windows")
    monkeypatch.setattr(real_sys, "platform", "darwin")
    monkeypatch.setattr(act_keys, "sys", types.SimpleNamespace(platform="darwin"))
    assert (
        dsl_to_stardive_line(ActionCommand("key", {"combo": "delete"}), 1280, 800, platform="windows")
        == "press forwarddelete"
    )
    assert (
        dsl_to_stardive_line(ActionCommand("key", {"combo": "shift+delete"}), 1280, 800, platform="windows")
        == "press shift+forwarddelete"
    )
    assert (
        dsl_to_stardive_line(ActionCommand("key", {"combo": "backspace"}), 1280, 800, platform="windows")
        == "press backspace"
    )
    assert (
        dsl_to_stardive_line(ActionCommand("key", {"combo": "del"}), 1280, 800, platform="windows")
        == "press forwarddelete"
    )

    # 2. Host is Windows ("win32"), client is macOS ("macos")
    monkeypatch.setattr(real_sys, "platform", "win32")
    monkeypatch.setattr(act_keys, "sys", types.SimpleNamespace(platform="win32"))
    assert (
        dsl_to_stardive_line(ActionCommand("key", {"combo": "delete"}), 1280, 800, platform="macos") == "press delete"
    )
    assert (
        dsl_to_stardive_line(ActionCommand("key", {"combo": "shift+delete"}), 1280, 800, platform="macos")
        == "press shift+delete"
    )
    assert (
        dsl_to_stardive_line(ActionCommand("key", {"combo": "backspace"}), 1280, 800, platform="macos")
        == "press delete"
    )
    assert (
        dsl_to_stardive_line(ActionCommand("key", {"combo": "del"}), 1280, 800, platform="macos")
        == "press forwarddelete"
    )


def test_no_win32_ctypes_foreground_polling_and_wire_state_tracks_windows_open(monkeypatch):
    """P2: qwen_direct & seed_agent have 0 Win32 GetForegroundWindow/user32 calls;
    Windows open verification and focus tracking rely exclusively on wire ax.query + client.state."""
    import brain_host

    brain_host.as_brain_host(monkeypatch, "windows")
    for rel in (
        "src/freefall/live/qwen_direct.py",
        "src/freefall/live/seed_agent.py",
    ):
        src = (ROOT / rel).read_text(encoding="utf-8")
        for forbidden in ("GetForegroundWindow", "WinDLL", "windll", "WindowFromPhysicalPoint"):
            assert forbidden not in src, f"forbidden Win32 call {forbidden!r} found in {rel}"

    async def run():
        sent_cmds: list[str] = []
        holder: list[Session] = []

        class FakeWS:
            request = None

            async def send(self, raw: str) -> None:
                msg = json.loads(raw)
                s = holder[0]
                if msg["type"] == "ax.query":
                    await s.receive(
                        json.dumps(
                            {
                                "type": "ax.result",
                                "data": {"query_id": msg["data"]["query_id"], "open_state": "foreground"},
                            }
                        )
                    )
                    return
                if msg["type"] == "computer.commands":
                    (item,) = msg["data"]["cmds"]
                    sent_cmds.append(item["line"])
                    at = s.clock.now()
                    observed = (
                        {"via": "windows-app", "open": "app", "opened_app": parse_line(item["line"]).args["text"]}
                        if item["line"].startswith("open ")
                        else {"via": "hid-events"}
                    )
                    await s.receive(json.dumps({"type": "client.state", "data": {"frontmost_bundle": "notepad.exe"}}))
                    await s.receive(
                        json.dumps(
                            {
                                "type": "computer.command.results",
                                "data": {
                                    "results": [{"cmd_id": item["cmd_id"], "ok": True, "at": at, "observed": observed}]
                                },
                            }
                        )
                    )
                    seq = len(sent_cmds) + 1
                    s.media(HEADER.pack(1, at + 0.05, seq) + _jpeg_bytes(color=(seq * 30, 80, 120)))
                    await s.receive(
                        json.dumps(
                            {
                                "type": "media.frame.meta",
                                "data": {"seq": seq, "display": 1, "scale": 1.0, "captured": at + 0.04},
                            }
                        )
                    )

        ws = FakeWS()
        s = Session(Config(stt="none", provider="fake", decider="local"), ws)
        holder.append(s)
        s.local = False
        s.platform = "windows"
        s.owner = True
        s.owner_proof = "a" * 64
        s.mode = "drive"
        s.modes = {"drive"}
        s.capabilities.update({"live", "ax.query", "input.open_app", "input.local_confirm"})

        class IdleAdapter:
            async def close(self) -> None:
                return None

        agent = s.live = QwenDirectLiveAgent(s, RAIXIS_STARDIVE, adapter=IdleAdapter(), heartbeat_s=0.2)
        try:
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg_bytes(color=(10, 20, 30)))
            await s.receive(json.dumps({"type": "media.frame.meta", "data": {"seq": 1, "display": 1, "scale": 1.0}}))

            rcpt1, status1 = await agent._dispatch_dsl(
                parse_dsl_line("open Notepad"),
                s.ring.newest(),
                time.monotonic(),
            )
            assert status1 == "observe"
            assert rcpt1 in ("dispatched_check_new_frame", "already_open_foreground")
            assert agent._target_valid() is True

            # Wire client.state reports user switched foreground to another executable -> target invalid!
            await s.receive(json.dumps({"type": "client.state", "data": {"frontmost_bundle": "explorer.exe"}}))
            assert agent._target_valid() is False
            rcpt2, status2 = await agent._dispatch_dsl(
                parse_dsl_line("click 500 500"),
                s.ring.newest(),
                time.monotonic(),
            )
            assert (rcpt2, status2) == ("target_not_frontmost", "observe")
            assert sent_cmds == ['open "Notepad"']
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_stardive_desktop_ui_forks_removed_and_planner_timeout_unified(monkeypatch):
    """R-TIME-09: planner timeout and DeepSeek stream error handling no longer fork on STARDIVE_DESKTOP_UI."""
    monkeypatch.delenv("STARDIVE_DESKTOP_UI", raising=False)

    for rel in (
        "src/freefall/providers/_http.py",
        "src/freefall/providers/ark.py",
        "src/freefall/providers/openai_compatible.py",
        "src/freefall/config.py",
        "src/freefall/cli.py",
    ):
        assert "STARDIVE_DESKTOP_UI" not in (ROOT / rel).read_text(encoding="utf-8"), f"fork remains in {rel}"

    seen_timeouts = []

    class FakeClient:
        @asynccontextmanager
        async def stream(self, method, url, **kwargs):
            seen_timeouts.append(kwargs.get("timeout"))
            raise httpx.ReadTimeout("upstream-timeout")
            yield  # pragma: no cover

    monkeypatch.setattr(_http, "client", lambda base: FakeClient())

    async def call_sse():
        source = ArkProvider._stream_responses_once(
            SimpleNamespace(base_url="https://example.invalid"),
            headers={},
            payload={},
            buffered=None,
            timing=StreamTiming(),
            error_prefix="Raixis",
            vendor="raixis",
            sse=partial(_http.sse_json, read_responses_tail=True),
        )
        with pytest.raises(ProviderError, match="^Raixis transport failed$") as exc:
            async for _ in source:
                pass
        return exc.value

    err = asyncio.run(call_sse())
    assert len(seen_timeouts) == 1 and seen_timeouts[0].read == 15.0
    assert blip_delay(err) is not None

    # DeepSeek OpenAICompatibleProvider also sanitizes stream errors without STARDIVE_DESKTOP_UI.
    async def fake_sse(*args, **kwargs):
        assert kwargs.get("map_http_error") is not None
        yield {"error": {"message": "sensitive upstream body", "code": 503}}

    monkeypatch.setattr("freefall.providers.openai_compatible.sse_json", fake_sse)
    ds = OpenAICompatibleProvider("deepseek-chat", "test-key", "https://api.deepseek.com", vendor="deepseek")

    async def collect_ds():
        with pytest.raises(ProviderError) as exc:
            async for _ in ds.stream([]):
                pass
        return exc.value

    ds_err = asyncio.run(collect_ds())
    assert "sensitive upstream body" not in str(ds_err)
    assert ds_err.status == 503


def test_canonical_client_error_codes_and_platform_aware_failure_messages():
    """R-ERR-12: seed_trace.ERRORS includes all canonical error codes and _failure_reply_message is platform-aware."""
    required = {
        "copy_failed",
        "ambiguous_app",
        "unsupported_app",
        "background_focus",
        "user_modifier_held",
        "open_unavailable",
    }
    assert required <= ERRORS
    for code in required:
        assert error_code(code) == code
        assert error_code(f"{code}: extra diagnostic detail") == code

    # Platform-aware post_permission_denied
    win_perm = _failure_reply_message("post_permission_denied", platform="windows")
    assert "macOS" not in win_perm and "辅助功能" not in win_perm
    assert any(tok in win_perm for tok in ("管理员", "UIPI", "UAC", "权限"))

    mac_perm = _failure_reply_message("post_permission_denied", platform="macos")
    assert "macOS" in mac_perm and "辅助功能" in mac_perm
    assert _failure_reply_message("post_permission_denied") == mac_perm

    # Distinct Chinese user messages for new canonical refusal codes
    fallback = _failure_reply_message("totally_unknown_code")
    for code, expected_substr in (
        ("user_modifier_held", "按键"),
        ("ambiguous_app", "应用"),
        ("unsupported_app", "应用"),
        ("background_focus", "后台"),
    ):
        msg = _failure_reply_message(code, platform="windows")
        assert msg != fallback, f"{code} fell through to generic fallback"
        assert expected_substr in msg


def test_deepseek_desktop_profile_preserves_explicit_stt_and_overrides(monkeypatch, tmp_path):
    """[P1-1] FREEFALL_EXIT_WITH_APP=1 with DeepSeek must not clobber explicit --stt or --key-env."""
    from freefall import cli, raixis_auth, server

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text('allowed_providers = ["deepseek:deepseek-flash"]\n', encoding="utf-8")
    monkeypatch.setenv("FREEFALL_EXIT_WITH_APP", "1")
    monkeypatch.setenv("STARDIVE_EDITION", "opensource")
    monkeypatch.setenv("CUSTOM_DS_KEY", "synthetic-ds-key")
    monkeypatch.setattr(cli, "exit_with_app", lambda: None)
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: False)
    started = AsyncMock()
    monkeypatch.setattr(server, "serve", started)

    rc = cli.main(
        [
            "serve",
            "--port",
            "0",
            "--config",
            str(cfg_path),
            "--app-provider",
            "deepseek:deepseek-flash",
            "--stt",
            "sensevoice:small",
            "--key-env",
            "deepseek=CUSTOM_DS_KEY",
        ]
    )
    assert rc == 0
    started.assert_awaited_once()
    cfg = started.await_args.args[2]
    assert cfg.provider == "deepseek:deepseek-flash"
    assert cfg.stt == "sensevoice:small"
    assert cfg.key_envs["deepseek"][0] == "CUSTOM_DS_KEY"
    assert cfg.allowed_providers == ["deepseek:deepseek-flash"]


def test_windows_open_rejects_stale_pre_open_bundle_and_latches_late_client_state(monkeypatch):
    """[P1-2] Pre-open frontmost_bundle ('explorer.exe') must never be mistaken for post-open identity,
    cold-start 'unknown' retries once, and late post-open client.state latches the opened executable."""
    import brain_host

    brain_host.as_brain_host(monkeypatch, "windows")

    async def run():
        holder: list[Session] = []
        ax_replies = iter(["unknown", "foreground"])
        sent_cmds: list[str] = []

        class FakeWS:
            request = None

            async def send(self, raw: str) -> None:
                msg = json.loads(raw)
                s = holder[0]
                if msg["type"] == "ax.query":
                    await s.receive(
                        json.dumps(
                            {
                                "type": "ax.result",
                                "data": {"query_id": msg["data"]["query_id"], "open_state": next(ax_replies)},
                            }
                        )
                    )
                    return
                if msg["type"] == "computer.commands":
                    (item,) = msg["data"]["cmds"]
                    sent_cmds.append(item["line"])
                    at = s.clock.now()
                    observed = (
                        {"via": "windows-app", "open": "app", "opened_app": parse_line(item["line"]).args["text"]}
                        if item["line"].startswith("open ")
                        else {"via": "hid-events"}
                    )
                    # Realistic Windows order: send_results() arrives BEFORE post-open sync_state()!
                    await s.receive(
                        json.dumps(
                            {
                                "type": "computer.command.results",
                                "data": {
                                    "results": [{"cmd_id": item["cmd_id"], "ok": True, "at": at, "observed": observed}]
                                },
                            }
                        )
                    )
                    seq = len(sent_cmds) + 1
                    s.media(HEADER.pack(1, at + 0.05, seq) + _jpeg_bytes(color=(seq * 30, 80, 120)))
                    await s.receive(
                        json.dumps(
                            {
                                "type": "media.frame.meta",
                                "data": {"seq": seq, "display": 1, "scale": 1.0, "captured": at + 0.04},
                            }
                        )
                    )

        s = Session(Config(stt="none", provider="fake", decider="local"), FakeWS())
        holder.append(s)
        s.local = False
        s.platform = "windows"
        s.owner = True
        s.owner_proof = "a" * 64
        s.mode = "drive"
        s.modes = {"drive"}
        s.capabilities.update({"live", "ax.query", "input.open_app", "input.local_confirm"})

        class IdleAdapter:
            async def close(self) -> None:
                return None

        agent = s.live = QwenDirectLiveAgent(s, RAIXIS_STARDIVE, adapter=IdleAdapter(), heartbeat_s=0.3)
        try:
            # Pre-open foreground is explorer.exe!
            await s.receive(json.dumps({"type": "client.state", "data": {"frontmost_bundle": "explorer.exe"}}))
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg_bytes(color=(10, 20, 30)))
            await s.receive(json.dumps({"type": "media.frame.meta", "data": {"seq": 1, "display": 1, "scale": 1.0}}))

            rcpt1, status1 = await agent._dispatch_dsl(
                parse_dsl_line("open Notepad"),
                s.ring.newest(),
                time.monotonic(),
            )
            assert (rcpt1, status1) == ("dispatched_check_new_frame", "observe")
            assert agent._target_valid() is True

            # Late post-open sync_state() arrives with notepad.exe -> latches notepad.exe!
            await s.receive(json.dumps({"type": "client.state", "data": {"frontmost_bundle": "notepad.exe"}}))
            assert agent._target_valid() is True

            # User switches back to pre-open explorer.exe -> MUST NOT match!
            await s.receive(json.dumps({"type": "client.state", "data": {"frontmost_bundle": "explorer.exe"}}))
            assert agent._target_valid() is False
            rcpt2, status2 = await agent._dispatch_dsl(
                parse_dsl_line("click 500 500"),
                s.ring.newest(),
                time.monotonic(),
            )
            assert (rcpt2, status2) == ("target_not_frontmost", "observe")

            # Without ax.query capability, stale pre-open explorer.exe must NEVER false-confirm open!
            s.capabilities.discard("ax.query")
            agent._opened = None
            agent._opened_windows_wire = None
            agent._replay_lock.reset()
            rcpt3, status3 = await agent._dispatch_dsl(
                parse_dsl_line("open Calculator"),
                s.ring.newest(),
                time.monotonic(),
            )
            assert (rcpt3, status3) == ("effect_unknown", "failed")
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_no_opened_windows_fg_residue_and_windows_fast_lane_open_verifies_wire(monkeypatch):
    """[P1-3] Zero _opened_windows_fg references remain, and Windows fast-lane open runs _verify_windows_open."""
    import brain_host

    brain_host.as_brain_host(monkeypatch, "windows")

    for rel in ("src/freefall/live/qwen_direct.py", "src/freefall/live/seed_agent.py"):
        assert "_opened_windows_fg" not in (ROOT / rel).read_text(encoding="utf-8")
        assert "_opening_windows_fg" not in (ROOT / rel).read_text(encoding="utf-8")

    async def run(open_state: str) -> tuple[bool, Any, str]:
        holder: list[Session] = []

        class FakeWS:
            request = None

            async def send(self, raw: str) -> None:
                msg = json.loads(raw)
                s = holder[0]
                if msg["type"] == "ax.query":
                    await s.receive(
                        json.dumps(
                            {
                                "type": "ax.result",
                                "data": {"query_id": msg["data"]["query_id"], "open_state": open_state},
                            }
                        )
                    )
                    return
                if msg["type"] == "computer.commands":
                    (item,) = msg["data"]["cmds"]
                    at = s.clock.now()
                    await s.receive(
                        json.dumps(
                            {
                                "type": "computer.command.results",
                                "data": {
                                    "results": [
                                        {
                                            "cmd_id": item["cmd_id"],
                                            "ok": True,
                                            "at": at,
                                            "observed": {
                                                "via": "windows-app",
                                                "open": "app",
                                                "opened_app": "计算器",
                                            },
                                        }
                                    ]
                                },
                            }
                        )
                    )
                    # The command receipt and its following frame use the same client clock.
                    s.media(HEADER.pack(1, at + 0.2, 2) + _jpeg_bytes(color=(40, 50, 60)))
                    meta = {"seq": 2, "display": 1, "scale": 1.0, "captured": at + 0.1}
                    await s.receive(json.dumps({"type": "media.frame.meta", "data": meta}))
                    if open_state == "foreground":
                        await s.receive(json.dumps({"type": "client.state", "data": {"frontmost_bundle": "calc.exe"}}))

        s = Session(Config(stt="none", provider="fake", decider="local"), FakeWS())
        holder.append(s)
        s.local = False
        s.platform = "windows"
        s.owner = True
        s.owner_proof = "a" * 64
        s.mode = "drive"
        s.modes = {"drive"}
        s.capabilities.update({"live", "ax.query", "input.open_app", "input.local_confirm"})

        class IdleAdapter:
            async def close(self) -> None:
                return None

        agent = s.live = QwenDirectLiveAgent(s, RAIXIS_STARDIVE, adapter=IdleAdapter(), heartbeat_s=0.2)
        try:
            await s.receive(json.dumps({"type": "client.state", "data": {"frontmost_bundle": "explorer.exe"}}))
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg_bytes(color=(10, 20, 30)))
            await s.receive(json.dumps({"type": "media.frame.meta", "data": {"seq": 1, "display": 1, "scale": 1.0}}))

            handled = await agent._try_local_fast_lane("打开计算器", text_input=True)
            assert handled is True
            opened = agent._opened
            if open_state == "foreground":
                assert agent._target_valid() is True
                await s.receive(json.dumps({"type": "client.state", "data": {"frontmost_bundle": "explorer.exe"}}))
                still_valid = agent._target_valid()
            else:
                still_valid = False
            return still_valid, opened, agent.stats["last_error"]
        finally:
            await agent.close()
            await s.close()

    still_valid_ok, opened_ok, err_ok = asyncio.run(run("foreground"))
    assert opened_ok == ("计算器", None)
    assert err_ok == ""
    assert still_valid_ok is False

    _, opened_fail, err_fail = asyncio.run(run("background"))
    assert opened_fail is None
    assert err_fail == "effect_unknown"


def test_seed_agent_windows_open_rejects_stale_pre_open_bundle_and_queries_ax(monkeypatch):
    """[P1-4] SeedRealtimeAgent must not snapshot pre-open frontmost_bundle or accept arbitrary bundle."""
    import brain_host
    from freefall.live.seed_agent import SeedAction, SeedRealtimeAgent, SentView, current_action
    from freefall.live.seed_view import SeedView
    from freefall.types import Frame

    brain_host.as_brain_host(monkeypatch, "windows")

    async def run():
        s = Session(Config(stt="none", provider="fake", decider="local"), AsyncMock())
        s.local = False
        s.platform = "windows"
        s.owner = True
        s.owner_proof = "a" * 64
        s.mode = "drive"
        s.modes = {"drive"}
        s.capabilities.update({"input.open_app"})

        class FakeBackend:
            name = "seed-realtime:test"
            max_fps = 1
            response_id = "resp_1"
            filtered_audio_packets = 0
            observe = None
            on_delivery = None

            def require_user_turns(self) -> None:
                return None

            async def connect(self, instructions, tools) -> None:
                return None

            async def close(self) -> None:
                return None

            async def events(self):
                await asyncio.Event().wait()
                if False:
                    yield

        agent = s.live = SeedRealtimeAgent(
            s, FakeBackend(), SimpleNamespace(ax_query=None, on_lookup=None), decider=SimpleNamespace()
        )
        await agent.start()

        def fresh_action() -> SeedAction:
            f = s.ring.push(
                Frame(_jpeg_bytes(), 640, 400, s.clock.now(), meta={"display": 1, "scale": 1.0, "meta_received": True})
            )
            sv = SentView(SeedView.native_size(f), f, agent._scope(), None)
            return SeedAction(agent=agent, sent=sv, reply="resp_1")

        try:
            # 1. Without ax.query, stale pre-open explorer.exe must NOT match!
            await s.receive(json.dumps({"type": "client.state", "data": {"frontmost_bundle": "explorer.exe"}}))
            s.cmd_id = "c_000000000001"
            fresh_action().acknowledged(parse_line('open "Notepad"'), opened_app="Notepad")

            tok = current_action.set(fresh_action())
            try:
                line_out, err = await agent._resolve_line("click 100 100")
                assert (line_out, err) == (None, "app_not_in_front")
            finally:
                current_action.reset(tok)

            # Post-open client.state arrives with a NEW executable ('notepad.exe' != 'explorer.exe') -> matches!
            await s.receive(json.dumps({"type": "client.state", "data": {"frontmost_bundle": "notepad.exe"}}))
            tok = current_action.set(fresh_action())
            try:
                line_out2, err2 = await agent._resolve_line("click 100 100")
                assert err2 is None and line_out2 is not None
            finally:
                current_action.reset(tok)

            # 2. With ax.query capability, _resolve_line queries open_cmd_id and rejects non-foreground!
            s.capabilities.add("ax.query")
            s.cmd_id = "c_000000000002"
            fresh_action().acknowledged(parse_line('open "Calculator"'), opened_app="Calculator")
            s.request = AsyncMock(return_value={"open_state": "background"})
            tok = current_action.set(fresh_action())
            try:
                line_out3, err3 = await agent._resolve_line("click 100 100")
                assert (line_out3, err3) == (None, "app_not_in_front")

                # When ax.query confirms foreground (even after one 'unknown' cold-start probe), it succeeds!
                s.request = AsyncMock(side_effect=[{"open_state": "unknown"}, {"open_state": "foreground"}])
                line_out4, err4 = await agent._resolve_line("click 100 100")
                assert err4 is None and line_out4 is not None
                assert s.request.await_count == 2
            finally:
                current_action.reset(tok)
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_windows_open_rejects_focus_stealing_latch_and_inflight_pre_bundle(monkeypatch):
    """[P2-1] Scenario A: re-opening already-frontmost app must not blindly latch a focus-stealing popup;
    Scenario B: an in-flight pre-foreground client.state carrying pre_bundle must not be latched early."""
    import brain_host

    brain_host.as_brain_host(monkeypatch, "windows")

    async def run_scenario_a() -> None:
        holder: list[Session] = []
        current_open_state = "foreground"
        sent_cmds: list[str] = []

        class FakeWS:
            request = None

            async def send(self, raw: str) -> None:
                msg = json.loads(raw)
                s = holder[0]
                if msg["type"] == "ax.query":
                    await s.receive(
                        json.dumps(
                            {
                                "type": "ax.result",
                                "data": {"query_id": msg["data"]["query_id"], "open_state": current_open_state},
                            }
                        )
                    )
                    return
                if msg["type"] == "computer.commands":
                    (item,) = msg["data"]["cmds"]
                    sent_cmds.append(item["line"])
                    at = s.clock.now()
                    observed = (
                        {"via": "windows-app", "open": "app", "opened_app": parse_line(item["line"]).args["text"]}
                        if item["line"].startswith("open ")
                        else {"via": "hid-events"}
                    )
                    # notepad.exe was already frontmost: Rust sync_state() deduplicates (emits NO client.state).
                    await s.receive(
                        json.dumps(
                            {
                                "type": "computer.command.results",
                                "data": {
                                    "results": [{"cmd_id": item["cmd_id"], "ok": True, "at": at, "observed": observed}]
                                },
                            }
                        )
                    )
                    seq = len(sent_cmds) + 1
                    s.media(HEADER.pack(1, at + 0.05, seq) + _jpeg_bytes(color=(seq * 30, 80, 120)))
                    await s.receive(
                        json.dumps(
                            {
                                "type": "media.frame.meta",
                                "data": {"seq": seq, "display": 1, "scale": 1.0, "captured": at + 0.04},
                            }
                        )
                    )

        s = Session(Config(stt="none", provider="fake", decider="local"), FakeWS())
        holder.append(s)
        s.local = False
        s.platform = "windows"
        s.owner = True
        s.owner_proof = "a" * 64
        s.mode = "drive"
        s.modes = {"drive"}
        s.capabilities.update({"live", "ax.query", "input.open_app", "input.local_confirm"})

        class IdleAdapter:
            async def close(self) -> None:
                return None

        agent = s.live = QwenDirectLiveAgent(s, RAIXIS_STARDIVE, adapter=IdleAdapter(), heartbeat_s=0.3)
        try:
            await s.receive(json.dumps({"type": "client.state", "data": {"frontmost_bundle": "notepad.exe"}}))
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg_bytes(color=(10, 20, 30)))
            await s.receive(json.dumps({"type": "media.frame.meta", "data": {"seq": 1, "display": 1, "scale": 1.0}}))

            rcpt1, status1 = await agent._dispatch_dsl(
                parse_dsl_line("open Notepad"),
                s.ring.newest(),
                time.monotonic(),
            )
            assert (rcpt1, status1) == ("dispatched_check_new_frame", "observe")

            # popup.exe steals focus right before Step 2; ax.query now reports Notepad is in "background"!
            current_open_state = "background"
            await s.receive(json.dumps({"type": "client.state", "data": {"frontmost_bundle": "popup.exe"}}))
            rcpt2, status2 = await agent._dispatch_dsl(
                parse_dsl_line('type "hello"'),
                s.ring.newest(),
                time.monotonic(),
            )
            assert (rcpt2, status2) == ("target_not_frontmost", "observe")
            assert agent._target_valid() is False
            assert sent_cmds == ['open "Notepad"']
        finally:
            await agent.close()
            await s.close()

    async def run_scenario_b() -> None:
        holder: list[Session] = []
        sent_cmds: list[str] = []

        class FakeWS:
            request = None

            async def send(self, raw: str) -> None:
                msg = json.loads(raw)
                s = holder[0]
                if msg["type"] == "ax.query":
                    await s.receive(
                        json.dumps(
                            {
                                "type": "ax.result",
                                "data": {"query_id": msg["data"]["query_id"], "open_state": "foreground"},
                            }
                        )
                    )
                    return
                if msg["type"] == "computer.commands":
                    (item,) = msg["data"]["cmds"]
                    sent_cmds.append(item["line"])
                    at = s.clock.now()
                    if item["line"].startswith("open "):
                        # In-flight pre-foreground client.state still carrying pre_bundle ('explorer.exe')
                        # lands during live_act BEFORE ax.query confirms foreground!
                        await s.receive(
                            json.dumps({"type": "client.state", "data": {"frontmost_bundle": "explorer.exe"}})
                        )
                        observed = {"via": "windows-app", "open": "app", "opened_app": "Notepad"}
                    else:
                        observed = {"via": "hid-events"}
                    await s.receive(
                        json.dumps(
                            {
                                "type": "computer.command.results",
                                "data": {
                                    "results": [{"cmd_id": item["cmd_id"], "ok": True, "at": at, "observed": observed}]
                                },
                            }
                        )
                    )
                    seq = len(sent_cmds) + 1
                    s.media(HEADER.pack(1, at + 0.05, seq) + _jpeg_bytes(color=(seq * 30, 80, 120)))
                    await s.receive(
                        json.dumps(
                            {
                                "type": "media.frame.meta",
                                "data": {"seq": seq, "display": 1, "scale": 1.0, "captured": at + 0.04},
                            }
                        )
                    )

        s = Session(Config(stt="none", provider="fake", decider="local"), FakeWS())
        holder.append(s)
        s.local = False
        s.platform = "windows"
        s.owner = True
        s.owner_proof = "a" * 64
        s.mode = "drive"
        s.modes = {"drive"}
        s.capabilities.update({"live", "ax.query", "input.open_app", "input.local_confirm"})

        class IdleAdapter:
            async def close(self) -> None:
                return None

        agent = s.live = QwenDirectLiveAgent(s, RAIXIS_STARDIVE, adapter=IdleAdapter(), heartbeat_s=0.3)
        try:
            await s.receive(json.dumps({"type": "client.state", "data": {"frontmost_bundle": "explorer.exe"}}))
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg_bytes(color=(10, 20, 30)))
            await s.receive(json.dumps({"type": "media.frame.meta", "data": {"seq": 1, "display": 1, "scale": 1.0}}))

            rcpt1, status1 = await agent._dispatch_dsl(
                parse_dsl_line("open Notepad"),
                s.ring.newest(),
                time.monotonic(),
            )
            assert (rcpt1, status1) == ("dispatched_check_new_frame", "observe")
            assert agent._opened_windows_wire is not None and agent._opened_windows_wire["bundle"] is None

            # Real post-open sync_state() arrives with notepad.exe -> verified via ax.query and dispatched!
            await s.receive(json.dumps({"type": "client.state", "data": {"frontmost_bundle": "notepad.exe"}}))
            rcpt2, status2 = await agent._dispatch_dsl(
                parse_dsl_line("click 500 500"),
                s.ring.newest(),
                time.monotonic(),
            )
            assert status2 == "observe" and rcpt2 == "dispatched_check_new_frame"
            assert sent_cmds == ['open "Notepad"', "click 320 200"]
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run_scenario_a())
    asyncio.run(run_scenario_b())


def test_wiresink_and_live_agents_tolerate_lightweight_session_without_state():
    """Blocker 1: lightweight test session doubles lacking `.state` must never raise AttributeError."""
    from freefall.capture.ring import FrameRing
    from freefall.elements import ElementStore
    from freefall.types import Frame

    class NoStateSession:
        local = False
        platform = None
        mode = "drive"
        stopping = False
        cmd_id = "c_wait_1"
        sent_cmd_id = None
        serial = 1
        job = None
        live = None

        def __init__(self) -> None:
            self.clock = SimpleNamespace(now=lambda: 1.0, sleep=AsyncMock())
            self.ring = FrameRing(4)
            self.elements = ElementStore()
            self.acted: list[Any] = []
            self.action_times: list[Any] = []
            self.last_scroll = None

        def validate_mode(self, _mode: str) -> None:
            return None

        def frame_hold(self, _frame: Any) -> None:
            return None

        def held_message(self) -> str:
            return "held"

        async def label(self, _text: str) -> None:
            return None

        async def request(self, _key: str, _kind: str, _timeout: float, **_payload: Any) -> dict[str, Any]:
            return {"ok": True, "at": 1.0, "observed": {"via": "timer"}}

    async def run() -> None:
        s = NoStateSession()
        assert not hasattr(s, "state")
        frame = s.ring.push(
            Frame(_jpeg_bytes(), 640, 400, s.clock.now(), meta={"display": 1, "scale": 1.0, "meta_received": True})
        )
        res = await WireSink(s).execute(parse_line("wait 100"), frame)
        assert res.error is None

    asyncio.run(run())


def test_unified_session_live_and_drive_capabilities_have_zero_platform_forks(monkeypatch):
    """P1: Session.direct_live_client, stream_audio_live_client, direct_ws_drive_client, and
    dialogue_confirm_client are purely capability/mode driven with zero platform checks."""
    import brain_host
    from freefall.server.dispatch import LiveStep
    from freefall.types import Frame

    for legacy_prop in ("direct_ws_drive_client", "dialogue_confirm_client"):
        assert not hasattr(Session, f"windows_{legacy_prop}")

    for plat in ("macos", "windows"):
        brain_host.as_brain_host(monkeypatch, "windows" if plat == "windows" else "macos")
        s = Session(Config(stt="none", provider="fake", decider="local"), AsyncMock())
        try:
            s.platform = plat
            s.owner = True
            s.owner_proof = "a" * 64
            s.mode = "drive"
            s.modes = {"drive", "background"}
            s.capabilities = {"live", "seed.direct", "input.local_confirm"}

            assert s.direct_live_client is True
            assert s.stream_audio_live_client is True
            assert s.direct_ws_drive_client is True
            assert s.dialogue_confirm_client is True

            frame = s.ring.push(
                Frame(_jpeg_bytes(), 1280, 800, s.clock.now(), meta={"display": 1, "scale": 1.0, "meta_received": True})
            )
            step = LiveStep(frame, "drive", epoch=1, sensitive_intent=True, confirm_handoff=True)
            b = s.brain(planning=False, live_step=step)
            assert isinstance(b.gate, WireGate) and b.gate.direct is True

            # Background mode always disables direct_ws_drive_client (even on macOS where direct_live_client=True).
            s.mode = "background"
            assert s.direct_ws_drive_client is False
            if plat == "windows":
                assert s.direct_live_client is False
                assert s.dialogue_confirm_client is False

            # Background mode without seed.direct / input.local_confirm stays non-direct and non-dialogue-confirm.
            s.capabilities = {"live"}
            assert s.direct_live_client is False
            assert s.direct_ws_drive_client is False
            assert s.dialogue_confirm_client is False
            assert s.stream_audio_live_client is True

            # Windows security gates on direct_live_client: missing owner_proof or missing input.local_confirm
            # (while confirmations=True) must fail closed, whereas confirmations=False permits direct_live_client.
            if plat == "windows":
                s.mode = "drive"
                s.owner_proof = None
                s.capabilities = {"live", "seed.direct", "input.local_confirm"}
                assert s.direct_live_client is False
                assert s.dialogue_confirm_client is False

                s.owner_proof = "a" * 64
                s.confirmations = True
                s.capabilities = {"live", "seed.direct"}
                assert s.direct_live_client is False
                assert s.dialogue_confirm_client is False

                s.confirmations = False
                assert s.direct_live_client is True
                assert s.dialogue_confirm_client is False
                s.confirmations = True

            # Unverified owner=False stays False across all four properties.
            s.owner = False
            s.mode = "drive"
            s.capabilities = {"live", "seed.direct", "input.local_confirm"}
            assert s.direct_live_client is False
            assert s.stream_audio_live_client is False
            assert s.direct_ws_drive_client is False
            assert s.dialogue_confirm_client is False
        finally:
            s.tasks.close()

    # Non-macOS after_click must not claim macOS AX bound insertion verification.
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run_linux_after_click_check() -> None:
        s = Session(Config(stt="none", provider="fake", decider="local"), AsyncMock())
        try:
            s.local = False
            s.platform = "linux"
            s.owner = True
            s.mode = "background"
            s.modes = {"background"}
            s.capabilities = {"seed.direct"}
            assert s.direct_live_client is True
            frame = s.ring.push(
                Frame(_jpeg_bytes(), 1280, 800, s.clock.now(), meta={"display": 1, "scale": 1.0, "meta_received": True})
            )
            s.request = AsyncMock(
                return_value={"ok": True, "at": 1.0, "observed": {"via": "ax-value", "ax_result": "insertion_verified"}}
            )
            step_bg = LiveStep(frame, "background", after_click="c_prev_click")
            await s.live_act(['type "abc"'], step=step_bg)
            assert step_bg.text_verified is False
        finally:
            await s.close()

    asyncio.run(run_linux_after_click_check())

    # Windows Drive session with seed.direct delegates ordinary delete confirm to Gate 4 when live_step is set,
    # enforces hard system combos & deny rules, AND keeps full server WireGate confirm.request (without
    # confirm_handoff) when live_step is None (SeedRealtimeAgent).
    brain_host.as_brain_host(monkeypatch, "windows")

    async def run_win_gate_checks() -> None:
        from freefall.live.seed_agent import SeedAction, SeedRealtimeAgent, SentView, current_action
        from freefall.live.seed_view import SeedView

        s = Session(Config(stt="none", provider="fake", decider="local"), AsyncMock())
        try:
            s.local = False
            s.platform = "windows"
            s.owner = True
            s.owner_proof = "a" * 64
            s.mode = "drive"
            s.modes = {"drive"}
            s.capabilities = {"live", "seed.direct", "input.local_confirm"}
            frame = s.ring.push(
                Frame(_jpeg_bytes(), 1280, 800, s.clock.now(), meta={"display": 1, "scale": 1.0, "meta_received": True})
            )

            seen: list[tuple[str, dict[str, Any]]] = []
            confirm_answer = False

            async def handle_req(_key: str, kind: str, _timeout: float, **payload: Any) -> Any:
                seen.append((kind, payload))
                if kind == "confirm.request":
                    return confirm_answer
                return {
                    "ok": False,
                    "error": "local_ax_guard_confirm",
                    "observed": {
                        "via": "none",
                        "posted": "0",
                        "confirm_token": "cfm_" + "1" * 64,
                        "confirm_summary": "确认执行删除？",
                    },
                }

            s.request = handle_req

            # 1. LiveStep path (QwenDirectLiveAgent): ordinary delete delegated to client Gate 4.
            step_del = LiveStep(frame, "drive", epoch=1, sensitive_intent=True, confirm_handoff=True)
            await s.live_act(["press delete"], step=step_del)
            assert [k for k, _ in seen] == ["computer.commands"]
            assert step_del.confirm_pending == ("cfm_" + "1" * 64, "确认执行删除？")

            # 2. Hard system combo (win+r) -> still gated by server confirm.request and blocked on refusal.
            seen.clear()
            step_sys = LiveStep(frame, "drive", epoch=2, sensitive_intent=True, confirm_handoff=True)
            await s.live_act(["press win+r"], step=step_sys)
            assert [k for k, _ in seen] == ["confirm.request"]
            assert step_sys.sent is False

            # 3. Hard shell deny -> blocked outright without reaching computer.commands.
            seen.clear()
            step_deny = LiveStep(frame, "drive", epoch=3, sensitive_intent=True, confirm_handoff=True)
            await s.live_act(['type "cmd /c del /f /q C:\\\\secret.txt"'], step=step_deny)
            assert seen == []
            assert step_deny.sent is False

            # 4. SeedRealtimeAgent path (live_step is None, current_action set, s.live active):
            #    gate.direct MUST be False, bare delete & shift+forwarddelete MUST trigger server
            #    confirm.request, and approved commands MUST NOT inject confirm_handoff=True!
            class FakeSeedBackend:
                name = "seed-realtime:test"
                max_fps = 1
                response_id = "resp_seed_1"
                filtered_audio_packets = 0
                observe = None
                on_delivery = None

                def require_user_turns(self) -> None:
                    return None

                async def allow_pending_action(self) -> bool:
                    return True

                async def connect(self, _instructions: Any, _tools: Any) -> None:
                    return None

                async def close(self) -> None:
                    return None

                async def events(self):
                    await asyncio.Event().wait()
                    if False:
                        yield

            seed_agent = s.live = SeedRealtimeAgent(
                s, FakeSeedBackend(), SimpleNamespace(ax_query=None, on_lookup=None), decider=SimpleNamespace()
            )
            await seed_agent.start()
            fresh_frame = s.ring.push(
                Frame(_jpeg_bytes(), 1280, 800, s.clock.now(), meta={"display": 1, "scale": 1.0, "meta_received": True})
            )
            seed_action = SeedAction(
                agent=seed_agent,
                sent=SentView(SeedView.native_size(fresh_frame), fresh_frame, seed_agent._scope(), None),
                reply="resp_seed_1",
            )
            tok = current_action.set(seed_action)
            try:
                b_seed = s.brain(planning=False, direct=True, live_step=None)
                assert isinstance(b_seed.gate, WireGate) and b_seed.gate.direct is False

                # Refused bare delete -> blocked by server confirm.request!
                seen.clear()
                confirm_answer = False
                await s.live_act(["press delete"], step=None)
                assert [k for k, _ in seen] == ["confirm.request"]

                # Approved shift+forwarddelete -> server confirm.request then computer.commands WITHOUT confirm_handoff!
                seen.clear()
                confirm_answer = True

                async def handle_seed_ok(_key: str, kind: str, _timeout: float, **payload: Any) -> Any:
                    seen.append((kind, payload))
                    if kind == "confirm.request":
                        return True
                    return {"ok": True, "at": 1.0, "observed": {"via": "hid-events"}}

                s.request = handle_seed_ok
                await s.live_act(["press shift+forwarddelete"], step=None)
                assert [k for k, _ in seen] == ["confirm.request", "computer.commands"]
                dispatched_item = seen[1][1]["cmds"][0]
                assert "confirm_handoff" not in dispatched_item
            finally:
                current_action.reset(tok)
                await seed_agent.close()
                s.live = None
        finally:
            await s.close()

    asyncio.run(run_win_gate_checks())


def test_windows_memory_global_store_cross_provider_migration_and_clear_cleanup(tmp_path, monkeypatch):
    """R-PROD-08: windows_memory uses global ~/.stardive/memory.bin, migrates legacy memory-{p}.bin,
    and unlinks legacy files on clear."""
    from freefall.server import windows_memory as wm

    def fake_dpapi(raw: bytes, *, protect: bool = True) -> bytes:
        prefix = b"DPAPI:"
        if protect:
            return prefix + raw
        if not raw.startswith(prefix):
            raise ValueError("bad dpapi")
        return raw[len(prefix) :]

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(wm, "_windows_session_bytes", fake_dpapi)

    stardive_dir = tmp_path / ".stardive"
    # Owner-only directory, as the store requires on Windows (a plain mkdir is untrusted).
    wm.storage.prepare(stardive_dir)

    # Seed legacy provider-scoped files plus one corrupt file and one legacy pending file.
    def write_legacy(prov: str, payload: dict[str, Any]) -> Path:
        p = stardive_dir / f"memory-{prov}.bin"
        tag = f"stardive-memory-{prov}-v1\0".encode()
        p.write_bytes(fake_dpapi(tag + json.dumps(payload, ensure_ascii=False).encode(), protect=True))
        return p

    leg_raixis = write_legacy(
        "raixis",
        {
            "enabled": True,
            "tasks": ["打开飞书", "整理周报"],
            "preferences": ["默认用中文"],
            "_customMeta": "from-raixis",
        },
    )
    leg_ark = write_legacy(
        "ark",
        {
            "enabled": False,
            "tasks": ["整理周报", "导出表格"],
            "preferences": ["默认用中文", "回复简短"],
            "_customMeta": "from-ark",
        },
    )
    leg_ollama_corrupt = stardive_dir / "memory-ollama.bin"
    leg_ollama_corrupt.write_bytes(b"not-valid-dpapi")
    leg_ark_pending = stardive_dir / "memory-ark.pending.bin"
    leg_ark_pending.write_bytes(b"stale-pending")

    # 1. Requested provider ('deepseek') has no legacy file, while legacy ark had enabled=False -> enabled=False.
    m_ds = wm.Memory("deepseek")
    assert m_ds.path == stardive_dir / "memory.bin"
    assert m_ds.tag == b"stardive-memory-global-v1\0"
    assert m_ds.pending == stardive_dir / "memory.pending.bin"
    assert m_ds.retry_tag == b"stardive-memory-global-pending-v1\0"
    assert m_ds.enabled is False
    assert m_ds.tasks == ["打开飞书", "整理周报", "导出表格"]
    assert m_ds.preferences == ["默认用中文", "回复简短"]

    # 2. Requested provider ('raixis') has its own legacy file with enabled=True -> honors provider's enabled=True
    # and preserves unknown top-level metadata from first valid legacy file.
    m_rx = wm.Memory()
    assert m_rx.enabled is True
    assert m_rx.tasks == ["打开飞书", "整理周报", "导出表格"]
    assert m_rx.preferences == ["默认用中文", "回复简短"]
    assert m_rx._data.get("_customMeta") == "from-raixis"

    # 3. Cross-provider sharing via global memory.bin.
    m_rx.record("我习惯深色主题")
    assert m_rx.path.exists()
    m_ark = wm.Memory("ark")
    assert "我习惯深色主题" in m_ark.tasks
    assert "我习惯深色主题" in m_ark.preferences

    # 4. Clear wipes global memory and unlinks legacy memory-{p}.bin & memory-{p}.pending.bin so nothing resurrects.
    m_ark.update({"action": "clear"})
    assert not leg_raixis.exists()
    assert not leg_ark.exists()
    assert not leg_ollama_corrupt.exists()
    assert not leg_ark_pending.exists()


def test_server_dead_code_and_platform_audio_gate_forks_removed():
    """Item 4: obsolete server click helper, legacy desktop store, unused field-binding helpers, and
    duplicate platform audio gate constructors are removed in favor of _make_live_audio_gate."""
    win_server_modules = {p.name for p in (ROOT / "src" / "freefall" / "server").glob("windows_*.py")}
    assert win_server_modules == {"windows_memory.py", "windows_outcome.py", "windows_storage.py"}

    assert hasattr(Session, "_make_live_audio_gate")
    for plat in ("macos", "windows"):
        assert not hasattr(Session, f"_make_{plat}_audio_gate")
    legacy_mem_attr = "_".join(("desktop", "memory"))
    assert not hasattr(Session, f"_record_{legacy_mem_attr}")

    s = Session(Config(stt="none", provider="fake", decider="local"))
    try:
        assert not hasattr(s, legacy_mem_attr)
    finally:
        s.tasks.close()

    dispatch_src = (ROOT / "src" / "freefall" / "server" / "dispatch.py").read_text(encoding="utf-8")
    for dead_symbol in (
        "_".join(("_bind", "windows", "field")),
        "_ordinary_field",
        "_field_hit",
        "def " + "_".join(("_plain", "reply")),
    ):
        assert dead_symbol not in dispatch_src, f"{dead_symbol} still in dispatch.py"
