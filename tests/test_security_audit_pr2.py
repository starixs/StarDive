"""Offline security regression tests for PR 2 ([S-1] through [S-7]).

Covers:
- [S-1]/[S-4]/[P-5]/[U-2] A2UI epoch server-ownership, prototype-key rejection,
  Countdown.on_finish privilege-escalation removal, strict epoch/interrupt anti-replay,
  non-destructive handle_ui_action on busy start, patch_data placement/lifecycle inheritance,
  TTL expiry pruning, emit_surface interrupt race, and QwenDirectLiveAgent readonly UI guard.
- [S-2] synthesize_mandarin_pcm PowerShell quote-injection hardening and POSIX private cache dir.
- [S-3] QwenDirectLiveAgent pure-audio confirm_allow screen-frame isolation.
- [S-5] Windows StarDive memory key DPAPI fail-closed and legacy plaintext key migration.
- [S-6] PrivateReplay redact.py integration, trajectory.jsonl pre-write redaction, and 0700/0600 modes.
- [S-7] hotfix.py notes_url & archive-bomb limits, and TaskStore symlink refusal + 0700/0600 modes.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import subprocess
import sys
import tarfile
import time
import wave
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import patch

import brain_host
import pytest

from freefall import hotfix, raixis_auth, update
from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import Session
from freefall.stardive import audio as stardive_audio
from freefall.stardive import context as stardive_context
from freefall.stardive.dsl import parse_dsl_line
from freefall.stardive.private_replay import PrivateReplay, _clean, replay_root
from freefall.tasks import TaskStore
from freefall.ui_surface import (
    CAP_UI_PINNED,
    CAP_UI_SURFACE,
    SurfaceValidationError,
    build_countdown_surface,
    normalize_ui_tool_args,
    validate_surface_payload,
)
from test_stardive_gate_convergence import _FakeMacWS, _jpeg, _make_mac_session, _push_frame, _ScriptedAdapter


class _FakeWS:
    def __init__(self, *, on_send=None) -> None:
        self.frames: list[dict[str, Any]] = []
        self.on_send = on_send

    async def send(self, msg: Any) -> None:
        if isinstance(msg, str):
            frame = json.loads(msg)
            self.frames.append(frame)
            if self.on_send is not None:
                res = self.on_send(frame)
                if asyncio.iscoroutine(res):
                    await res


# ------------------------------------------------------------------ [S-1]/[S-4]/[P-5]/[U-2] A2UI
def test_a2ui_epoch_is_strictly_server_owned_and_ignores_model_payload():
    base = {
        "surface_id": "s_epoch",
        "op": "upsert",
        "placement": "island",
        "lifecycle": "ephemeral",
        "fallback_text": "hello",
        "components": [{"id": "root", "type": "Text", "text": "hi"}],
    }
    for spoofed in (None, 0, 999, "bad"):
        payload = {**base, "epoch": spoofed}
        validated = validate_surface_payload(
            payload,
            capabilities={CAP_UI_SURFACE, CAP_UI_PINNED},
            default_epoch=7,
        )
        assert validated.epoch == 7
        assert validated.wire["epoch"] == 7

    # Even when default_epoch is None, model cannot inject an epoch.
    validated_none = validate_surface_payload(
        {**base, "epoch": 42},
        capabilities={CAP_UI_SURFACE},
        default_epoch=None,
    )
    assert validated_none.epoch is None
    assert "epoch" not in validated_none.wire

    # normalize_ui_tool_args strips model-provided epoch too.
    kind, norm = normalize_ui_tool_args({**base, "epoch": None})
    assert kind == "surface"
    assert "epoch" not in norm


@pytest.mark.parametrize("bad_key", ["__proto__", "prototype", "constructor"])
def test_a2ui_rejects_prototype_pollution_keys_in_data_context_and_path(bad_key):
    base = {
        "surface_id": "s_proto",
        "op": "upsert",
        "placement": "island",
        "lifecycle": "ephemeral",
        "fallback_text": "hello",
        "components": [{"id": "root", "type": "Text", "text": "ok"}],
    }
    # 1. data key
    with pytest.raises(SurfaceValidationError):
        validate_surface_payload({**base, "data": {bad_key: "x"}}, capabilities={CAP_UI_SURFACE})
    # 2. nested data key
    with pytest.raises(SurfaceValidationError):
        validate_surface_payload({**base, "data": {"outer": {bad_key: "x"}}}, capabilities={CAP_UI_SURFACE})
    # 3. action.context key
    with pytest.raises(SurfaceValidationError):
        validate_surface_payload(
            {
                **base,
                "components": [
                    {
                        "id": "root",
                        "type": "Button",
                        "label": "Go",
                        "action": {"name": "go", "context": {bad_key: "x"}},
                    }
                ],
            },
            capabilities={CAP_UI_SURFACE},
        )
    # 4. @path top-level and nested segments
    for path in (f"/{bad_key}", f"/user/{bad_key}/val", f"/{bad_key}/toString"):
        with pytest.raises(SurfaceValidationError):
            validate_surface_payload(
                {**base, "components": [{"id": "root", "type": "Text", "text": {"@path": path}}]},
                capabilities={CAP_UI_SURFACE},
            )


def test_a2ui_on_finish_cannot_escalate_privileges_or_acknowledge_manual_input():
    async def run():
        ws = _FakeWS()
        s = Session(Config(provider="fake:demo", decider="fake", stt="fake:ok"), ws)
        start_calls: list[tuple[str, dict[str, Any]]] = []
        ack_calls: list[bool] = []
        submit_calls: list[str] = []

        async def fake_start(text: str, **kwargs):
            start_calls.append((text, kwargs))
            return {"task_id": 1}

        async def fake_ack():
            ack_calls.append(True)

        s.start = fake_start  # type: ignore[method-assign]
        s.acknowledge_manual_input = fake_ack  # type: ignore[method-assign]
        await s.create({"mode": "drive", "modes": ["drive"], "capabilities": [CAP_UI_SURFACE, CAP_UI_PINNED]})

        # Attach a live QwenDirectLiveAgent to prove on_finish never submits writable turns to it either.
        adapter = _ScriptedAdapter(["done noop"])
        agent = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.1, db_path=":memory:")
        s.live = agent
        agent.submit_text = lambda text, **kw: submit_calls.append(text) or True  # type: ignore[method-assign]

        await s.emit_surface(
            build_countdown_surface(
                5_000,
                label="泡茶",
                surface_id="cd_priv",
                on_finish={"name": "timer_done", "context": {"label": "泡茶", "cmd": "delete all files"}},
            )
        )
        assert s.active_surfaces["cd_priv"].epoch == 0

        # Valid on_finish fires: must ONLY emit a local `say`, NEVER ack/start/submit_text!
        await s.receive(
            json.dumps(
                {
                    "type": "ui.action",
                    "id": "evt_fin_1",
                    "session": s.id,
                    "ts": 1.0,
                    "data": {
                        "surface_id": "cd_priv",
                        "action": "timer_done",
                        "epoch": 0,
                        "context": {"label": "泡茶", "cmd": "delete all files"},
                    },
                }
            )
        )
        assert start_calls == []
        assert ack_calls == []
        assert submit_calls == []
        say_frames = [f for f in ws.frames if f["type"] == "say"]
        assert len(say_frames) == 1
        assert "泡茶" in say_frames[0]["data"]["text"]
        assert "delete all files" not in say_frames[0]["data"]["text"]
        assert s.active_surfaces["cd_priv"].finish_invalidated is True

        # Replay of the same on_finish is dropped.
        await s.receive(
            json.dumps(
                {
                    "type": "ui.action",
                    "id": "evt_fin_2",
                    "session": s.id,
                    "ts": 2.0,
                    "data": {"surface_id": "cd_priv", "action": "timer_done", "epoch": 0},
                }
            )
        )
        assert len([f for f in ws.frames if f["type"] == "say"]) == 1
        await s.close()

    asyncio.run(run())


def test_a2ui_strict_epoch_check_interrupt_replay_and_non_destructive_busy_retry():
    async def run():
        ws = _FakeWS()
        s = Session(Config(provider="fake:demo", decider="fake", stt="fake:ok"), ws)
        calls: list[tuple[str, dict[str, Any]]] = []
        should_fail_busy = {"fail": True}

        async def fake_start(text: str, **kwargs):
            if should_fail_busy["fail"]:
                raise ValueError("busy")
            calls.append((text, kwargs))
            return {"task_id": 1}

        s.start = fake_start  # type: ignore[method-assign]
        await s.create({"mode": "drive", "modes": ["drive"], "capabilities": [CAP_UI_SURFACE, CAP_UI_PINNED]})

        # 1. Pinned surface with a button action (epoch=0)
        await s.emit_surface(
            {
                "surface_id": "pin_btn",
                "op": "upsert",
                "placement": "corner_pill",
                "lifecycle": "pinned",
                "fallback_text": "控制",
                "components": [
                    {"id": "root", "type": "Row", "children": ["b"]},
                    {"id": "b", "type": "Button", "label": "执行", "action": {"name": "do_it"}},
                ],
            }
        )
        # Missing epoch, wrong future epoch, and forbidden context key must all be rejected.
        for bad_data in (
            {"surface_id": "pin_btn", "action": "do_it"},  # omitted epoch
            {"surface_id": "pin_btn", "action": "do_it", "epoch": 99},  # mismatched epoch
        ):
            await s.receive(json.dumps({"type": "ui.action", "id": "e", "session": s.id, "ts": 1.0, "data": bad_data}))
        assert calls == []

        with pytest.raises(ValueError, match="invalid ui.action context"):
            await s.handle_ui_action(
                {"surface_id": "pin_btn", "action": "do_it", "epoch": 0, "context": {"__proto__": {"x": 1}}}
            )

        # Esc interrupt bumps epoch boundary on pinned surface so pre-Esc button action (epoch=0) cannot replay!
        await s.invalidate_surfaces_on_interrupt(reason="escape")
        assert "pin_btn" in s.active_surfaces
        assert s.active_surfaces["pin_btn"].epoch == 1
        should_fail_busy["fail"] = False
        await s.handle_ui_action({"surface_id": "pin_btn", "action": "do_it", "epoch": 0})
        assert calls == []

        # 2. Ephemeral card: busy failure during start() must NOT destroy the card record!
        await s.emit_surface(
            {
                "surface_id": "eph_retry",
                "op": "upsert",
                "placement": "island",
                "lifecycle": "ephemeral",
                "fallback_text": "继续",
                "components": [
                    {"id": "root", "type": "Row", "children": ["b"]},
                    {"id": "b", "type": "Button", "label": "继续", "action": {"name": "go"}},
                ],
            }
        )
        eph_epoch = s.active_surfaces["eph_retry"].epoch
        assert eph_epoch == 1
        should_fail_busy["fail"] = True
        with pytest.raises(ValueError, match="busy"):
            await s.handle_ui_action({"surface_id": "eph_retry", "action": "go", "epoch": eph_epoch})
        assert "eph_retry" in s.active_surfaces
        assert s.active_surfaces["eph_retry"].in_flight is False

        # Subsequent retry once idle succeeds with user=False and pops the ephemeral surface.
        should_fail_busy["fail"] = False
        await s.handle_ui_action({"surface_id": "eph_retry", "action": "go", "epoch": eph_epoch})
        assert len(calls) == 1
        assert calls[0][1].get("user") is False
        assert "eph_retry" not in s.active_surfaces
        await s.close()

    asyncio.run(run())


def test_a2ui_patch_data_inherits_pinned_placement_ttl_pruning_and_eviction_interrupt_race():
    async def run():
        ws = _FakeWS()
        s = Session(Config(provider="fake:demo", decider="fake", stt="fake:ok"), ws)
        await s.create({"mode": "drive", "modes": ["drive"], "capabilities": [CAP_UI_SURFACE, CAP_UI_PINNED]})

        # Pinned surface with TTL
        await s.emit_surface(
            {
                "surface_id": "pin_1",
                "op": "upsert",
                "placement": "corner_pill",
                "lifecycle": "pinned",
                "ttl_ms": 60_000,
                "fallback_text": "状态",
                "data": {"step": "1"},
                "components": [{"id": "root", "type": "Text", "text": {"@path": "/step"}}],
            }
        )
        assert s.active_surfaces["pin_1"].expires_at is not None
        assert s.active_surfaces["pin_1"].data_version == 0

        # patch_data omitting placement/lifecycle MUST inherit corner_pill + pinned onto wire!
        patch_res = await s.emit_surface(
            {
                "surface_id": "pin_1",
                "op": "patch_data",
                "fallback_text": "状态更新",
                "data": {"step": "2"},
            }
        )
        assert patch_res == {"ok": True, "surface_id": "pin_1", "placement": "corner_pill", "lifecycle": "pinned"}
        wire = ws.frames[-1]["data"]
        assert wire["placement"] == "corner_pill"
        assert wire["lifecycle"] == "pinned"
        assert s.active_surfaces["pin_1"].data_version == 1

        # Expired surface is pruned automatically and rejects late patch_data / ui.action.
        s.active_surfaces["pin_1"].expires_at = time.monotonic() - 1.0
        with pytest.raises(SurfaceValidationError):
            await s.emit_surface({"surface_id": "pin_1", "op": "patch_data", "fallback_text": "x", "data": {"a": 1}})
        assert "pin_1" not in s.active_surfaces

        # Eviction interrupt race: fill 3 pinned surfaces, then trigger Esc during eviction await of the 4th.
        for i in range(3):
            await s.dispatch_ui_tool({"preset": "countdown", "duration_s": 10 + i, "surface_id": f"p_{i}"})

        interrupted = {"done": False}

        async def on_send(frame: dict[str, Any]) -> None:
            if (
                not interrupted["done"]
                and frame.get("type") == "ui.surface.close"
                and frame["data"].get("surface_id") == "p_0"
            ):
                interrupted["done"] = True
                await s.invalidate_surfaces_on_interrupt(reason="escape")

        ws.on_send = on_send
        frames_before = len(ws.frames)
        res = await s.dispatch_ui_tool({"preset": "countdown", "duration_s": 30, "surface_id": "p_3"})
        assert res["ok"] is False and res["error"] == "interrupted"
        assert "p_3" not in s.active_surfaces
        emitted_after = ws.frames[frames_before:]
        assert not any(f["type"] == "ui.surface" and f["data"]["surface_id"] == "p_3" for f in emitted_after)
        await s.close()

    asyncio.run(run())


def test_qwen_direct_readonly_blocks_writable_ui_surfaces_but_allows_pure_display(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        holder: list[Session | None] = [None]
        ws = _FakeMacWS(holder)
        s = _make_mac_session(ws)
        s.capabilities.update({CAP_UI_SURFACE, CAP_UI_PINNED})
        holder[0] = s
        adapter = _ScriptedAdapter(["done ok"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.1, db_path=":memory:")
        await agent.start()
        try:
            frame = _push_frame(s, 1, 640, 400, _jpeg(640, 400, (30, 30, 30)))

            # 1. Pure display countdown without on_finish is allowed in readonly mode and recorded readonly=True.
            cmd_ok = parse_dsl_line('ui {"preset":"countdown","duration_s":10,"label":"看表","surface_id":"ro_cd"}')
            assert cmd_ok is not None
            rcpt, ctrl = await agent._dispatch_dsl(cmd_ok, frame, time.monotonic(), readonly=True)
            assert (rcpt, ctrl) == ("ui_ok", "continue")
            assert s.active_surfaces["ro_cd"].readonly is True

            # 2. Countdown WITH on_finish is blocked in readonly mode.
            cmd_fin = parse_dsl_line(
                'ui {"preset":"countdown","duration_s":10,"surface_id":"ro_fin","on_finish":{"name":"done_hook"}}'
            )
            assert cmd_fin is not None
            assert await agent._dispatch_dsl(cmd_fin, frame, time.monotonic(), readonly=True) == (
                "blocked_readonly",
                "blocked",
            )
            assert "ro_fin" not in s.active_surfaces

            # 3. ChoiceList (brain-bound action) is blocked in readonly mode.
            cmd_choice = parse_dsl_line(
                'ui {"preset":"choices","surface_id":"ro_ch","title":"选","action":"pick","items":["A","B"]}'
            )
            assert cmd_choice is not None
            assert await agent._dispatch_dsl(cmd_choice, frame, time.monotonic(), readonly=True) == (
                "blocked_readonly",
                "blocked",
            )
            assert "ro_ch" not in s.active_surfaces

            # 4. KeyValue with insertable=True is blocked in readonly mode; copy-only KeyValue is allowed.
            cmd_ins = parse_dsl_line(
                'ui {"preset":"keyvalue","surface_id":"ro_kv_bad","items":[{"label":"密码","value":"123","insertable":true}]}'
            )
            assert cmd_ins is not None
            assert await agent._dispatch_dsl(cmd_ins, frame, time.monotonic(), readonly=True) == (
                "blocked_readonly",
                "blocked",
            )
            cmd_copy = parse_dsl_line(
                'ui {"preset":"keyvalue","surface_id":"ro_kv_ok","items":[{"label":"电话","value":"10086","insertable":false}]}'
            )
            assert cmd_copy is not None
            assert await agent._dispatch_dsl(cmd_copy, frame, time.monotonic(), readonly=True) == ("ui_ok", "continue")
        finally:
            await agent.close()

    asyncio.run(run())


# ------------------------------------------------------------------ [S-2] audio.py TTS & cache
def test_synthesize_mandarin_pcm_windows_uses_literal_ps_and_env_no_quote_injection(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(stardive_audio, "_find_ffmpeg", lambda: "ffmpeg")
    fake_ps = tmp_path / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    fake_ps.parent.mkdir(parents=True)
    fake_ps.write_bytes(b"")
    monkeypatch.setenv("SystemRoot", str(tmp_path))

    seen_calls: list[tuple[list[str], dict[str, str] | None]] = []

    def fake_run(argv, *, env=None, check=False, **kwargs):
        seen_calls.append((list(argv), env))
        if argv[0] == str(fake_ps):
            out = Path(env["STARDIVE_TTS_OUT"])
            out.write_bytes(b"raw")
        else:
            # ffmpeg writes valid tiny wav
            out = Path(argv[-1])
            with wave.open(str(out), "wb") as wf:
                wf.setparams((1, 2, stardive_audio.SAMPLE_RATE, 0, "NONE", "not compressed"))
                wf.writeframes(b"\x01\x02" * 16)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    evil_text = "你好\u2019; Start-Process calc.exe; \u2018$(whoami)'`n"
    pcm = stardive_audio.synthesize_mandarin_pcm(evil_text, cache_dir=tmp_path / "cache", pad_silence_ms=0)
    assert pcm == b"\x01\x02" * 16
    assert len(seen_calls) == 2
    ps_argv, ps_env = seen_calls[0]
    assert ps_argv[0] == str(fake_ps)
    # Neither evil_text nor output path may ever be interpolated into the PowerShell command!
    assert "Start-Process" not in ps_argv[-1]
    assert "\u2019" not in ps_argv[-1]
    assert "$env:STARDIVE_TTS_TEXT" in ps_argv[-1]
    assert "$env:STARDIVE_TTS_OUT" in ps_argv[-1]
    assert ps_env is not None and ps_env["STARDIVE_TTS_TEXT"] == evil_text


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions/symlink test")
def test_synthesize_mandarin_pcm_posix_private_cache_dir_permissions_and_symlink_refusal(tmp_path, monkeypatch):
    monkeypatch.delenv("STARDIVE_AUDIO_CACHE", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(stardive_audio, "_find_ffmpeg", lambda: "ffmpeg")

    def fake_run(argv, **kwargs):
        if argv[0] == "say":
            out = Path(argv[argv.index("-o") + 1])
            out.write_bytes(b"aiff")
        else:
            out = Path(argv[-1])
            with wave.open(str(out), "wb") as wf:
                wf.setparams((1, 2, stardive_audio.SAMPLE_RATE, 0, "NONE", "not compressed"))
                wf.writeframes(b"\x00\x01" * 10)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)

    # Pre-create default cache dir with loose 0o755; must tighten to 0o700 and write 0o600 wav.
    default_dir = tmp_path / ".stardive" / "cache" / "audio"
    default_dir.mkdir(parents=True)
    os.chmod(default_dir, 0o755)

    pcm = stardive_audio.synthesize_mandarin_pcm("测试语音", pad_silence_ms=0)
    assert pcm == b"\x00\x01" * 10
    assert (os.lstat(default_dir).st_mode & 0o777) == 0o700
    wavs = list(default_dir.glob("zh_*.wav"))
    assert len(wavs) == 1
    assert (os.lstat(wavs[0]).st_mode & 0o777) == 0o600

    # Symlink cache directory is refused.
    real_dir = tmp_path / "real_cache"
    real_dir.mkdir()
    link_dir = tmp_path / "link_cache"
    link_dir.symlink_to(real_dir)
    with pytest.raises(PermissionError):
        stardive_audio.synthesize_mandarin_pcm("测试", cache_dir=link_dir)


# ------------------------------------------------------------------ [S-3] Pure-audio confirm_allow isolation
def test_pure_audio_confirm_allow_isolates_screen_frame_and_blocks_blind_click(monkeypatch, tmp_path):
    from freefall.stardive.replay import replay

    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        holder: list[Session | None] = [None]
        token = "cfm_iso_1"

        def on_cmd(ws, s, cmd):
            now = s.clock.now()
            if cmd.get("confirm_token") == token:
                s.resolve(
                    cmd["cmd_id"],
                    {"cmd_id": cmd["cmd_id"], "ok": True, "at": now, "observed": {"via": "hid-events"}},
                )
                ws.seq += 1
                _push_frame(s, ws.seq, 640, 400, _jpeg(640, 400, (120, 120, 120)), ts=now + 0.02)
                return
            s.resolve(
                cmd["cmd_id"],
                {
                    "cmd_id": cmd["cmd_id"],
                    "ok": False,
                    "at": now,
                    "error": "local_ax_guard_confirm",
                    "observed": {"via": "none", "posted": "0", "confirm_token": token, "confirm_summary": "确认发送？"},
                },
            )

        ws = _FakeMacWS(holder, on_command=on_cmd)
        s = _make_mac_session(ws)
        holder[0] = s

        seen_frames: list[Any] = []

        class _FrameSpyAdapter(_ScriptedAdapter):
            async def stream_turn(self, **kwargs):
                seen_frames.append(kwargs.get("frame"))
                async for delta in super().stream_turn(**kwargs):
                    yield delta

        adapter = _FrameSpyAdapter(["click 500 500", "confirm_allow", "done 已发送"])
        agent = s.live = QwenDirectLiveAgent(
            s, adapter=adapter, max_steps=6, heartbeat_s=0.05, db_path=":memory:", flywheel_dir=tmp_path
        )
        await agent.start()
        try:
            _push_frame(s, 1, 640, 400, _jpeg(640, 400, (20, 20, 20)))
            await agent._run_utterance(bytes(640))
            assert agent._pending_confirm is not None
            assert len(seen_frames) == 1 and seen_frames[0] is not None

            # Pure-audio confirmation turn: step 0 MUST pass frame=None; step 1 (post-dispatch) passes real frame!
            await agent._run_utterance(bytes(640), local_transcript="")
            assert len(seen_frames) == 3
            assert seen_frames[1] is None, "screen pixels must NOT be sent to model during pure-audio confirmation"
            assert seen_frames[2] is not None, "post-confirmation verification step must receive updated screen frame"
            assert ws.commands[-1].get("confirm_token") == token
        finally:
            await agent.close()

        recorder = agent.flywheel
        assert recorder is not None
        assert replay(recorder.dir) == 0
        rows = [json.loads(row) for row in recorder.trajectory_path.read_text(encoding="utf-8").splitlines()]
        starts = [row["payload"] for row in rows if row["kind"] == "model_start"]
        assert [row.get("audio_only", False) for row in starts] == [False, True, False]
        assert "frame_seq" not in starts[1]

    asyncio.run(run())


def test_pure_audio_confirm_step_refuses_blind_coordinate_click_and_reobserves_with_frame(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        holder: list[Session | None] = [None]

        def on_cmd(ws, s, cmd):
            now = s.clock.now()
            if len(ws.commands) == 1:
                s.resolve(
                    cmd["cmd_id"],
                    {
                        "cmd_id": cmd["cmd_id"],
                        "ok": False,
                        "at": now,
                        "error": "local_ax_guard_confirm",
                        "observed": {
                            "via": "none",
                            "posted": "0",
                            "confirm_token": "cfm_blind",
                            "confirm_summary": "确认发送？",
                        },
                    },
                )
            else:
                s.resolve(
                    cmd["cmd_id"],
                    {"cmd_id": cmd["cmd_id"], "ok": True, "at": now, "observed": {"via": "hid-events"}},
                )
                ws.seq += 1
                _push_frame(s, ws.seq, 640, 400, _jpeg(640, 400, (90, 90, 90)), ts=now + 0.02)

        ws = _FakeMacWS(holder, on_command=on_cmd)
        s = _make_mac_session(ws)
        holder[0] = s

        seen_frames: list[Any] = []

        class _FrameSpyAdapter(_ScriptedAdapter):
            async def stream_turn(self, **kwargs):
                seen_frames.append(kwargs.get("frame"))
                async for delta in super().stream_turn(**kwargs):
                    yield delta

        # Turn 2 step 0 tries to click blindly without seeing screen -> must be intercepted and forced to observe!
        adapter = _FrameSpyAdapter(["click 500 500", "click 100 100", "click 200 200", "done ok"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, max_steps=6, heartbeat_s=0.05, db_path=":memory:")
        await agent.start()
        try:
            _push_frame(s, 1, 640, 400, _jpeg(640, 400, (20, 20, 20)))
            await agent._run_utterance(bytes(640))
            assert agent._pending_confirm is not None
            await agent._run_utterance(bytes(640), local_transcript="")
            # Blind click 100 100 (64, 40) was NOT dispatched; click 200 200 (128, 80) ran after observing real frame.
            assert [c["line"] for c in ws.commands] == ["click 320 200", "click 128 80"]
            assert seen_frames[1] is None
            assert seen_frames[2] is not None
        finally:
            await agent.close()

    asyncio.run(run())


def test_pure_audio_confirm_allow_sends_zero_wire_images_on_qwen_realtime(monkeypatch):
    """End-to-end wire check: QwenRealtimeAdapter sends zero input_image_buffer.append on pure-audio confirmation."""
    from test_fastbrain_full_duplex_e2e import SILENCE, Client, _Peer, _Turn, live, until

    brain_host.as_brain_host(monkeypatch, "macos")

    class _ConfirmWireClient(Client):
        def __init__(self):
            super().__init__("success")
            self.session.platform = "macos"
            self.session.owner = True
            self.session.capture_mode = "screen"
            self.session.capabilities.update({"seed.direct", "frame.inspect"})
            self.rows: list[dict] = []

        def frame(self, seq):
            _push_frame(self.session, seq, 640, 400, _jpeg(640, 400, (seq * 30, 20, 20)))

        async def send(self, raw):
            e = json.loads(raw)
            d = e.get("data", {})
            if e["type"] == "computer.commands":
                for x in d["cmds"]:
                    self.rows.append(x)
                    if x.get("confirm_token"):
                        res = {
                            "cmd_id": x["cmd_id"],
                            "ok": True,
                            "at": self.session.clock.now(),
                            "observed": {"via": "hid-events"},
                        }
                        asyncio.get_running_loop().call_soon(self.frame, 2)
                    else:
                        res = {
                            "cmd_id": x["cmd_id"],
                            "ok": False,
                            "at": self.session.clock.now(),
                            "error": "local_ax_guard_confirm",
                            "observed": {
                                "via": "none",
                                "posted": "0",
                                "confirm_token": "cfm_wire_zero_img",
                                "confirm_summary": "确认发送？",
                            },
                        }
                    await self.session.receive(
                        json.dumps({"type": "computer.command.results", "data": {"results": [res]}})
                    )
            elif e["type"] in ("live.transcript", "say") and d.get("role") != "user":
                self.answers.append(d["text"])

    async def run():
        client = _ConfirmWireClient()
        peer = _Peer([_Turn("click 500 500", "发送给团队"), _Turn("confirm_allow"), _Turn("done 已发送")])
        async with live(monkeypatch, [peer], client=client) as (a, _c, m, _dial):
            await m.say("发送给团队")
            await until(lambda: a.turn and a.turn.done() and not a._busy)
            assert a._pending_confirm is not None
            before_turn = a.turn
            sent_before = len(peer.sent)

            # Pure-audio confirmation (no local ASR)
            a.duplex.recognizer = None
            a.duplex.has_bundled_speech = lambda: False
            m.text = None
            await m.feed(12)
            await m.feed(30, SILENCE)
            await a.duplex.events.join()
            await until(lambda: a.turn is not before_turn and a.turn.done() and not a._busy)

            assert [r.get("confirm_token") for r in client.rows] == [None, "cfm_wire_zero_img"]
            new_events = peer.sent[sent_before:]
            # Split events at the first response.create (the confirmation decision step) vs the second (post-action).
            first_resp_idx = next(i for i, ev in enumerate(new_events) if ev["type"] == "response.create")
            confirm_step_events = new_events[: first_resp_idx + 1]
            verify_step_events = new_events[first_resp_idx + 1 :]
            assert not any(ev["type"] == "input_image_buffer.append" for ev in confirm_step_events)
            assert any(ev["type"] == "input_image_buffer.append" for ev in verify_step_events)

    asyncio.run(run())


# ------------------------------------------------------------------ [S-5] Windows DPAPI fail-closed & migration
def test_windows_dpapi_key_fail_closed_and_migrates_legacy_plaintext(tmp_path, monkeypatch):
    monkeypatch.delenv("STARDIVE_MEMORY_KEY", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(sys, "platform", "win32")

    def fake_dpapi(data: bytes, *, protect: bool) -> bytes:
        if protect:
            return b"DPAPI:" + data
        assert data.startswith(b"DPAPI:")
        return data[6:]

    monkeypatch.setattr(raixis_auth, "_windows_session_bytes", fake_dpapi)

    # 1. Legacy plaintext key exists -> migrates into .stardive_mem.dpapi and securely unlinks legacy file.
    legacy = tmp_path / ".local" / "share" / "stardive" / ".stardive_mem.key"
    legacy.parent.mkdir(parents=True)
    orig_key = bytes(range(32))
    legacy.write_bytes(orig_key)

    k1 = stardive_context.load_or_create_local_key(use_keychain=False)
    assert k1 == orig_key
    assert not legacy.exists()
    dpapi_path = tmp_path / ".stardive" / ".stardive_mem.dpapi"
    assert dpapi_path.is_file() and dpapi_path.read_bytes() == b"DPAPI:" + orig_key

    # 2. Subsequent load reads from DPAPI file.
    k2 = stardive_context.load_or_create_local_key(use_keychain=False)
    assert k2 == orig_key

    # 3. DPAPI unprotect failure raises KeychainUnavailableError and NEVER writes plaintext fallback.
    def broken_dpapi(data: bytes, *, protect: bool) -> bytes:
        raise OSError("DPAPI unavailable")

    monkeypatch.setattr(raixis_auth, "_windows_session_bytes", broken_dpapi)
    with pytest.raises(stardive_context.KeychainUnavailableError):
        stardive_context.load_or_create_local_key(use_keychain=False)
    assert not legacy.exists()

    # 4. DPAPI protect failure on fresh install raises KeychainUnavailableError and NEVER writes plaintext fallback.
    dpapi_path.unlink()
    with pytest.raises(stardive_context.KeychainUnavailableError):
        stardive_context.load_or_create_local_key(use_keychain=False)
    assert not legacy.exists()
    assert not dpapi_path.exists()

    # 5. QwenDirectLiveAgent catches KeychainUnavailableError on Windows DPAPI failure and degrades to `:memory:`.
    brain_host.as_brain_host(monkeypatch, "windows")
    data_dir = tmp_path / "win_data"
    data_dir.mkdir()
    ws = _FakeWS()
    s = Session(Config(provider="fake:demo", decider="fake", stt="fake:ok", data_dir=str(data_dir)), ws)
    try:
        s.platform = "windows"
        s.owner = True
        s.set_memory("", enabled=True)
        agent = QwenDirectLiveAgent(
            s,
            adapter=_ScriptedAdapter(["done ok"]),
            db_path=tmp_path / "win_mem.sqlite",
            encrypt_memory=True,
        )
        assert agent.context.store.path == ":memory:"
        assert not legacy.exists()
        asyncio.run(agent.close())
    finally:
        s.tasks.close()


# ------------------------------------------------------------------ [S-6] PrivateReplay redaction & permissions
def test_private_replay_redacts_trajectory_and_html_and_enforces_owner_permissions(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    # _clean handles broad redact.py token shapes and > MAX_SCAN strings without truncation.
    gh_pat = "ghp_" + "A1b2C3d4" * 4 + "E5f6"
    aws_key = "AKIAIOSFODNN7EXAMPLE"
    jwt_tok = ".".join(["eyJhbGciOiJIUzI1NiJ9", "eyJzdWIiOiIxMjM0NTY3ODkwIn0", "signaturepart1234"])
    long_body = ("hello world " * 6000) + f" token={gh_pat} aws={aws_key} jwt={jwt_tok} tail_marker"
    cleaned = _clean(long_body)
    assert gh_pat not in cleaned
    assert aws_key not in cleaned
    assert jwt_tok not in cleaned
    assert cleaned.endswith("tail_marker")

    if os.name == "posix":
        # Pre-existing loose replay_root is tightened to 0o700.
        root_dir = tmp_path / "Library/Application Support/StarDive/StarDive Replays"
        root_dir.mkdir(parents=True)
        os.chmod(root_dir, 0o755)
        assert replay_root() == root_dir
        assert (os.lstat(root_dir).st_mode & 0o777) == 0o700

    query_key = "api" + "_key"
    query_val = "abc" + "123456789"
    proxy_url = f"https://alice:hunter2secret{'@'}example.com:8080/x?{query_key}={query_val}"

    async def run():
        replay = PrivateReplay(model="test", mode="drive", capture="screen")
        replay.start()
        replay.record_audio(replay._origin, bytes(640), seq=1)
        replay.record_frame(1, replay._origin, b"\xff\xd8\xff\xd9")
        replay.record_event(
            "dsl",
            {
                "step": 1,
                "text": f"Authorization: Bearer secret_tok_9876543210 {gh_pat}",
                "note": proxy_url,
                "error": f"jwt={jwt_tok}",
            },
        )
        replay.voice(bytes(640), 1)
        await replay.close()

        traj_text = (replay.dir / "trajectory.jsonl").read_text(encoding="utf-8")
        html_text = (replay.dir / "index.html").read_text(encoding="utf-8")
        for secret in (gh_pat, "secret_tok_9876543210", "hunter2secret", query_val, jwt_tok):
            assert secret not in traj_text, f"secret leaked into trajectory.jsonl: {secret}"
            assert secret not in html_text, f"secret leaked into index.html: {secret}"
        assert "[redacted]" in traj_text

        if os.name == "posix":
            assert (os.lstat(replay.dir).st_mode & 0o777) == 0o700
            assert (os.lstat(replay.frames_dir).st_mode & 0o777) == 0o700
            for p in replay.dir.rglob("*"):
                mode = os.lstat(p).st_mode & 0o777
                if p.is_dir():
                    assert mode == 0o700, f"dir {p} has mode {oct(mode)}"
                elif p.is_file():
                    assert mode == 0o600, f"file {p} has mode {oct(mode)}"

    asyncio.run(run())


@pytest.mark.skipif(os.name != "posix", reason="POSIX symlink test")
def test_private_replay_root_rejects_symlink(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    parent = tmp_path / "Library/Application Support/StarDive"
    parent.mkdir(parents=True)
    target = tmp_path / "outside"
    target.mkdir()
    (parent / "StarDive Replays").symlink_to(target)
    with pytest.raises(PermissionError):
        replay_root()


# ------------------------------------------------------------------ [S-7] hotfix limits & TaskStore hardening
def test_hotfix_extract_enforces_member_size_total_size_and_file_count_limits(tmp_path, monkeypatch):
    def make_tar(path: Path, files: dict[str, bytes]) -> Path:
        with tarfile.open(path, "w:gz") as tf:
            for name, body in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(body)
                tf.addfile(info, io.BytesIO(body))
        return path

    # 1. Per-file size limit
    monkeypatch.setattr(hotfix, "MAX_ARCHIVE_MEMBER_BYTES", 512)
    t_big = make_tar(
        tmp_path / "big.tar.gz",
        {"freefall/__init__.py": b'__version__ = "0.0.12.1"\n', "freefall/huge.py": b"x" * 1024},
    )
    with pytest.raises(update.UpdateError, match="size limit"):
        hotfix.extract_brain_archive(t_big, tmp_path / "d1")
    monkeypatch.undo()

    # 2. Total decompressed bytes limit
    monkeypatch.setattr(hotfix, "MAX_ARCHIVE_TOTAL_BYTES", 1024)
    t_tot = make_tar(
        tmp_path / "tot.tar.gz",
        {
            "freefall/__init__.py": b'__version__ = "0.0.12.1"\n',
            "freefall/a.py": b"a" * 600,
            "freefall/b.py": b"b" * 600,
        },
    )
    with pytest.raises(update.UpdateError, match="total decompressed"):
        hotfix.extract_brain_archive(t_tot, tmp_path / "d2")
    monkeypatch.undo()

    # 3. File count limit
    monkeypatch.setattr(hotfix, "MAX_ARCHIVE_FILES", 3)
    t_cnt = make_tar(
        tmp_path / "cnt.tar.gz",
        {
            "freefall/__init__.py": b'__version__ = "0.0.12.1"\n',
            "freefall/a.py": b"1",
            "freefall/b.py": b"2",
            "freefall/c.py": b"3",
        },
    )
    with pytest.raises(update.UpdateError, match="max file count"):
        hotfix.extract_brain_archive(t_cnt, tmp_path / "d3")


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_task_store_skips_compliant_db_and_repairs_loose_permissions(tmp_path):
    db_path = tmp_path / "tasks.sqlite"
    db_path.touch()
    db_path.chmod(0o644)
    with closing(TaskStore(db_path)) as store:
        assert store.db.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert db_path.stat().st_mode & 0o777 == 0o600
        with patch("os.open", wraps=os.open) as opened, patch("os.fchmod", wraps=os.fchmod) as changed:
            for _ in range(2):
                store.log("event", "text")
                store.note_for(None, "note")
            changed.assert_not_called()
            assert all(Path(call.args[0]) != db_path for call in opened.call_args_list)

        db_path.chmod(0o644)
        store.log("event", "text")
        assert db_path.stat().st_mode & 0o777 == 0o600


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions/symlink test")
def test_task_store_rejects_symlinks_and_tightens_db_and_wal_permissions(tmp_path):
    # 1. Tightens loose directory and DB/WAL/SHM permissions
    data_dir = tmp_path / "tasks_data"
    data_dir.mkdir(mode=0o755)
    os.chmod(data_dir, 0o755)
    db_path = data_dir / "tasks.sqlite"
    store = TaskStore(db_path)
    try:
        assert store.db.execute("PRAGMA journal_mode=WAL;").fetchone() == ("wal",)
        store.db.execute("CREATE TABLE force_wal_creation (id INTEGER)")
        sidecars = [Path(f"{db_path}{suffix}") for suffix in ("-wal", "-shm")]
        for sidecar in sidecars:
            sidecar.chmod(0o644)
        store.add("task one")
        assert (os.lstat(data_dir).st_mode & 0o777) == 0o700
        assert (os.lstat(db_path).st_mode & 0o777) == 0o600
        for sidecar in sidecars:
            assert sidecar.stat().st_mode & 0o777 == 0o600
    finally:
        store.close()

    # 2. Rejects symlinked DB file
    real_db = tmp_path / "real.sqlite"
    real_db.write_bytes(b"")
    link_db = tmp_path / "link.sqlite"
    link_db.symlink_to(real_db)
    with pytest.raises(PermissionError):
        TaskStore(link_db)

    # 3. Rejects symlinked parent dir
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    link_dir = tmp_path / "link_dir"
    link_dir.symlink_to(real_dir)
    with pytest.raises(PermissionError):
        TaskStore(link_dir / "tasks.sqlite")

    # 4. Rejects symlinked WAL sidecar
    wal_dir = tmp_path / "wal_dir"
    wal_dir.mkdir()
    target = tmp_path / "target.txt"
    target.write_text("x", encoding="utf-8")
    (wal_dir / "tasks.sqlite-wal").symlink_to(target)
    with pytest.raises(PermissionError):
        TaskStore(wal_dir / "tasks.sqlite")
