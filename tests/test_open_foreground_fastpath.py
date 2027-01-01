import asyncio
from contextlib import suppress
import io
import json
import time

import brain_host
from PIL import Image

from freefall.config import Config
import freefall.live.qwen_direct as qwen_direct_mod
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import HEADER, Session
from freefall.stardive.dsl import parse_dsl_line

RAIXIS_STARDIVE = "raixis-realtime:qwen3.8-omni-flash-realtime"


def _jpeg_bytes(*, color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(buf, format="JPEG", quality=85)
    return buf.getvalue()


class _IdleAdapter:
    async def close(self) -> None:
        return None


def _make_macos_session(
    ws,
    monkeypatch,
    *,
    mode: str = "drive",
    front_bundle: str | None = None,
    front_app: str | None = None,
):
    brain_host.as_brain_host(monkeypatch, "macos")
    s = Session(Config(stt="none", provider="fake", decider="local"), ws)
    s.local = False
    s.platform = "macos"
    s.owner = True
    s.owner_proof = "a" * 64
    s.mode = mode
    s.modes = {mode}
    s.capabilities.update({"live", "ax.query", "input.open_app", "input.local_confirm"})
    state: dict[str, str] = {}
    if front_bundle is not None:
        state["frontmost_bundle"] = front_bundle
    if front_app is not None:
        state["frontmost_app"] = front_app
    s.state = state
    return s


async def _cancel_task(task: asyncio.Task | None) -> None:
    if task is not None:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


async def _emit_frame(s: Session, seq: int, jpeg: bytes, *, ts: float | None = None) -> None:
    cap_t = s.clock.now() if ts is None else ts
    s.media(HEADER.pack(1, cap_t, seq) + jpeg)
    await s.receive(
        json.dumps({"type": "media.frame.meta", "data": {"seq": seq, "display": 1, "scale": 1.0, "captured": cap_t}})
    )


async def _ack_open(
    s: Session,
    cmd_id: str,
    *,
    bundle: str | None = "com.apple.calculator",
    app: str | None = "计算器",
) -> None:
    at = s.clock.now()
    observed: dict[str, str] = {"open": "app", "via": "workspace"}
    if bundle is not None:
        observed["opened_bundle"] = bundle
    if app is not None:
        observed["opened_app"] = app
    await s.receive(
        json.dumps(
            {
                "type": "computer.command.results",
                "data": {"results": [{"cmd_id": cmd_id, "ok": True, "at": at, "observed": observed}]},
            }
        )
    )


def test_macos_already_frontmost_open_exits_early_instead_of_burning_full_budget(monkeypatch):
    monkeypatch.setattr(qwen_direct_mod, "_OPEN_APP_OBS_BUDGET_S", 2.0)

    async def run():
        holder: list[Session] = []
        base_jpeg = _jpeg_bytes(color=(30, 40, 50))
        frame_task: asyncio.Task | None = None

        class FakeWS:
            async def send(self, raw: str) -> None:
                nonlocal frame_task
                msg = json.loads(raw)
                if msg.get("type") != "computer.commands":
                    return
                s = holder[0]
                await _ack_open(s, msg["data"]["cmds"][0]["cmd_id"])

                async def push_quiet_frames():
                    for idx in range(2, 30):
                        await asyncio.sleep(0.06)
                        await _emit_frame(s, idx, base_jpeg)

                frame_task = asyncio.create_task(push_quiet_frames())

        s = _make_macos_session(
            FakeWS(),
            monkeypatch,
            mode="drive",
            front_bundle="com.apple.calculator",
            front_app="计算器",
        )
        holder.append(s)
        agent = s.live = QwenDirectLiveAgent(s, RAIXIS_STARDIVE, adapter=_IdleAdapter(), heartbeat_s=1.0)
        try:
            await _emit_frame(s, 1, base_jpeg)
            started = time.monotonic()
            rcpt, status = await agent._dispatch_dsl(parse_dsl_line("open 计算器"), s.ring.newest(), started)
            elapsed = time.monotonic() - started
            assert (rcpt, status) == ("already_open_foreground", "observe")
            assert elapsed < 1.1, f"already-frontmost open burned {elapsed:.2f}s instead of exiting after grace"
        finally:
            await _cancel_task(frame_task)
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_macos_cold_launch_open_still_waits_past_grace_for_window_paint(monkeypatch):
    monkeypatch.setattr(qwen_direct_mod, "_OPEN_APP_OBS_BUDGET_S", 2.0)

    async def run():
        holder: list[Session] = []
        base_jpeg = _jpeg_bytes(color=(30, 40, 50))
        painted_jpeg = _jpeg_bytes(color=(210, 140, 40))
        frame_task: asyncio.Task | None = None

        class FakeWS:
            async def send(self, raw: str) -> None:
                nonlocal frame_task
                msg = json.loads(raw)
                if msg.get("type") != "computer.commands":
                    return
                s = holder[0]
                # Simulate cold launch: app flips frontmost in menu bar immediately,
                # but window does not finish painting until ~0.65s later (past 0.32s grace).
                s.state = {"frontmost_bundle": "com.apple.calculator", "frontmost_app": "计算器"}
                await _ack_open(s, msg["data"]["cmds"][0]["cmd_id"])

                async def push_delayed_paint():
                    for idx in range(2, 12):
                        await asyncio.sleep(0.07)
                        await _emit_frame(s, idx, painted_jpeg if idx >= 10 else base_jpeg)

                frame_task = asyncio.create_task(push_delayed_paint())

        s = _make_macos_session(
            FakeWS(),
            monkeypatch,
            mode="drive",
            front_bundle="com.apple.finder",
            front_app="访达",
        )
        holder.append(s)
        agent = s.live = QwenDirectLiveAgent(s, RAIXIS_STARDIVE, adapter=_IdleAdapter(), heartbeat_s=1.0)
        try:
            await _emit_frame(s, 1, base_jpeg)
            rcpt, status = await agent._dispatch_dsl(parse_dsl_line("open 计算器"), s.ring.newest(), time.monotonic())
            assert (rcpt, status) == ("dispatched_check_new_frame", "observe")
        finally:
            await _cancel_task(frame_task)
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_macos_already_frontmost_open_captures_late_unminimize_paint_within_grace(monkeypatch):
    monkeypatch.setattr(qwen_direct_mod, "_OPEN_APP_OBS_BUDGET_S", 2.0)

    async def run():
        holder: list[Session] = []
        base_jpeg = _jpeg_bytes(color=(30, 40, 50))
        restored_jpeg = _jpeg_bytes(color=(220, 220, 220))
        frame_task: asyncio.Task | None = None

        class FakeWS:
            async def send(self, raw: str) -> None:
                nonlocal frame_task
                msg = json.loads(raw)
                if msg.get("type") != "computer.commands":
                    return
                s = holder[0]
                await _ack_open(s, msg["data"]["cmds"][0]["cmd_id"])

                async def push_unminimize_paint():
                    await asyncio.sleep(0.05)
                    await _emit_frame(s, 2, base_jpeg)
                    await asyncio.sleep(0.10)
                    await _emit_frame(s, 3, restored_jpeg)

                frame_task = asyncio.create_task(push_unminimize_paint())

        s = _make_macos_session(
            FakeWS(),
            monkeypatch,
            mode="drive",
            front_bundle="com.apple.calculator",
            front_app="计算器",
        )
        holder.append(s)
        agent = s.live = QwenDirectLiveAgent(s, RAIXIS_STARDIVE, adapter=_IdleAdapter(), heartbeat_s=1.0)
        try:
            await _emit_frame(s, 1, base_jpeg)
            rcpt, status = await agent._dispatch_dsl(parse_dsl_line("open 计算器"), s.ring.newest(), time.monotonic())
            assert (rcpt, status) == ("dispatched_check_new_frame", "observe")
        finally:
            await _cancel_task(frame_task)
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_macos_already_frontmost_open_fails_closed_if_focus_lost_during_grace(monkeypatch):
    monkeypatch.setattr(qwen_direct_mod, "_OPEN_APP_OBS_BUDGET_S", 1.0)

    async def run():
        holder: list[Session] = []
        base_jpeg = _jpeg_bytes(color=(30, 40, 50))
        frame_task: asyncio.Task | None = None

        class FakeWS:
            async def send(self, raw: str) -> None:
                nonlocal frame_task
                msg = json.loads(raw)
                if msg.get("type") != "computer.commands":
                    return
                s = holder[0]
                await _ack_open(s, msg["data"]["cmds"][0]["cmd_id"])

                async def push_and_lose_focus():
                    await asyncio.sleep(0.05)
                    await _emit_frame(s, 2, base_jpeg)
                    await asyncio.sleep(0.08)
                    # User switched away before grace expired: must never falsely succeed.
                    s.state = {"frontmost_bundle": "com.apple.finder", "frontmost_app": "访达"}
                    for idx in range(3, 18):
                        await asyncio.sleep(0.06)
                        await _emit_frame(s, idx, base_jpeg)

                frame_task = asyncio.create_task(push_and_lose_focus())

        s = _make_macos_session(
            FakeWS(),
            monkeypatch,
            mode="drive",
            front_bundle="com.apple.calculator",
            front_app="计算器",
        )
        holder.append(s)
        agent = s.live = QwenDirectLiveAgent(s, RAIXIS_STARDIVE, adapter=_IdleAdapter(), heartbeat_s=1.0)
        try:
            await _emit_frame(s, 1, base_jpeg)
            rcpt, status = await agent._dispatch_dsl(parse_dsl_line("open 计算器"), s.ring.newest(), time.monotonic())
            assert (rcpt, status) == ("effect_unknown", "failed")
        finally:
            await _cancel_task(frame_task)
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_macos_transient_focus_loss_during_grace_restores_full_budget_for_late_paint(monkeypatch):
    """P1 regression: once focus dips or stale pre-open state clears during observation,
    pre_open_was_frontmost must latch False so subsequent quiet frames after focus returns
    cannot re-arm the 0.32s shortcut before the late window paint arrives."""
    monkeypatch.setattr(qwen_direct_mod, "_OPEN_APP_OBS_BUDGET_S", 2.0)

    async def run(stale_cold_launch: bool):
        holder: list[Session] = []
        base_jpeg = _jpeg_bytes(color=(30, 40, 50))
        painted_jpeg = _jpeg_bytes(color=(190, 220, 60))
        frame_task: asyncio.Task | None = None

        class FakeWS:
            async def send(self, raw: str) -> None:
                nonlocal frame_task
                msg = json.loads(raw)
                if msg.get("type") != "computer.commands":
                    return
                s = holder[0]
                if stale_cold_launch:
                    # Stale pre-open frontmost_bundle clears right after open dispatches.
                    s.state = {"frontmost_bundle": "com.apple.finder", "frontmost_app": "访达"}
                await _ack_open(s, msg["data"]["cmds"][0]["cmd_id"])

                async def push_sequence():
                    if stale_cold_launch:
                        # Quiet frame #2 sees _target_valid() == False and must latch fastpath off.
                        await asyncio.sleep(0.05)
                        await _emit_frame(s, 2, base_jpeg)
                        # App activates in menu bar at ~0.14s, emits quiet frame #3 at ~0.18s,
                        # and paints >0.32s later at ~0.64s.
                        await asyncio.sleep(0.09)
                        s.state = {"frontmost_bundle": "com.apple.calculator", "frontmost_app": "计算器"}
                        await asyncio.sleep(0.04)
                        await _emit_frame(s, 3, base_jpeg)
                        await asyncio.sleep(0.46)
                        await _emit_frame(s, 4, painted_jpeg)
                    else:
                        # Quiet frame #2 narrows obs_deadline to ~0.37s.
                        await asyncio.sleep(0.05)
                        await _emit_frame(s, 2, base_jpeg)
                        # Focus briefly dips before grace ends; no frames arrive until after 0.37s.
                        await asyncio.sleep(0.08)
                        s.state = {"frontmost_bundle": "com.apple.finder", "frontmost_app": "访达"}
                        await asyncio.sleep(0.36)
                        # Focus returns at ~0.49s, quiet frame #3 arrives at ~0.53s (must NOT re-arm
                        # 0.32s shortcut), and real window paints >0.32s later at ~0.98s.
                        s.state = {"frontmost_bundle": "com.apple.calculator", "frontmost_app": "计算器"}
                        await asyncio.sleep(0.04)
                        await _emit_frame(s, 3, base_jpeg)
                        await asyncio.sleep(0.45)
                        await _emit_frame(s, 4, painted_jpeg)

                frame_task = asyncio.create_task(push_sequence())

        s = _make_macos_session(
            FakeWS(),
            monkeypatch,
            mode="drive",
            front_bundle="com.apple.calculator",
            front_app="计算器",
        )
        holder.append(s)
        agent = s.live = QwenDirectLiveAgent(s, RAIXIS_STARDIVE, adapter=_IdleAdapter(), heartbeat_s=1.0)
        try:
            await _emit_frame(s, 1, base_jpeg)
            rcpt, status = await agent._dispatch_dsl(parse_dsl_line("open 计算器"), s.ring.newest(), time.monotonic())
            assert (rcpt, status) == ("dispatched_check_new_frame", "observe")
        finally:
            await _cancel_task(frame_task)
            await agent.close()
            await s.close()

    asyncio.run(run(stale_cold_launch=False))
    asyncio.run(run(stale_cold_launch=True))


def test_macos_already_frontmost_open_cancelled_or_revoked_during_grace_returns_cancelled(monkeypatch):
    """P1 regression: soft cancellation or memory revocation (clearing _opened) during
    grace must return skipped_stale_context/cancelled without unlocking replay_lock."""
    monkeypatch.setattr(qwen_direct_mod, "_OPEN_APP_OBS_BUDGET_S", 2.0)

    async def run(revoke_opened: bool):
        holder: list[Session] = []
        agent_holder: list[QwenDirectLiveAgent] = []
        base_jpeg = _jpeg_bytes(color=(30, 40, 50))
        frame_task: asyncio.Task | None = None

        class FakeWS:
            async def send(self, raw: str) -> None:
                nonlocal frame_task
                msg = json.loads(raw)
                if msg.get("type") != "computer.commands":
                    return
                s = holder[0]
                await _ack_open(s, msg["data"]["cmds"][0]["cmd_id"])

                async def push_then_cancel():
                    await asyncio.sleep(0.05)
                    await _emit_frame(s, 2, base_jpeg)
                    await asyncio.sleep(0.06)
                    if revoke_opened:
                        agent_holder[0]._opened = None
                    agent_holder[0]._cancel_event.set()
                    await asyncio.sleep(0.06)
                    await _emit_frame(s, 3, base_jpeg)

                frame_task = asyncio.create_task(push_then_cancel())

        s = _make_macos_session(
            FakeWS(),
            monkeypatch,
            mode="drive",
            front_bundle="com.apple.calculator",
            front_app="计算器",
        )
        holder.append(s)
        agent = s.live = QwenDirectLiveAgent(s, RAIXIS_STARDIVE, adapter=_IdleAdapter(), heartbeat_s=1.0)
        agent_holder.append(agent)
        try:
            await _emit_frame(s, 1, base_jpeg)
            rcpt, status = await agent._dispatch_dsl(parse_dsl_line("open 计算器"), s.ring.newest(), time.monotonic())
            assert (rcpt, status) == ("skipped_stale_context", "cancelled")
            assert agent._replay_lock.is_locked('open "计算器"'.casefold())
        finally:
            await _cancel_task(frame_task)
            await agent.close()
            await s.close()

    asyncio.run(run(revoke_opened=False))
    asyncio.run(run(revoke_opened=True))


def test_macos_background_open_never_uses_foreground_fastpath(monkeypatch):
    monkeypatch.setattr(qwen_direct_mod, "_OPEN_APP_OBS_BUDGET_S", 1.5)

    async def run():
        holder: list[Session] = []
        base_jpeg = _jpeg_bytes(color=(30, 40, 50))
        painted_jpeg = _jpeg_bytes(color=(120, 200, 90))
        frame_task: asyncio.Task | None = None

        class FakeWS:
            async def send(self, raw: str) -> None:
                nonlocal frame_task
                msg = json.loads(raw)
                if msg.get("type") != "computer.commands":
                    return
                s = holder[0]
                await _ack_open(s, msg["data"]["cmds"][0]["cmd_id"])

                async def push_bg_paint():
                    for idx in range(2, 12):
                        await asyncio.sleep(0.07)
                        await _emit_frame(s, idx, painted_jpeg if idx >= 10 else base_jpeg)

                frame_task = asyncio.create_task(push_bg_paint())

        s = _make_macos_session(
            FakeWS(),
            monkeypatch,
            mode="background",
            front_bundle="com.apple.calculator",
            front_app="计算器",
        )
        holder.append(s)
        agent = s.live = QwenDirectLiveAgent(s, RAIXIS_STARDIVE, adapter=_IdleAdapter(), heartbeat_s=1.0)
        try:
            await _emit_frame(s, 1, base_jpeg)
            rcpt, status = await agent._dispatch_dsl(parse_dsl_line("open 计算器"), s.ring.newest(), time.monotonic())
            assert (rcpt, status) == ("dispatched_check_new_frame", "observe")
        finally:
            await _cancel_task(frame_task)
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_macos_already_frontmost_open_name_only_fallback_exits_early(monkeypatch):
    monkeypatch.setattr(qwen_direct_mod, "_OPEN_APP_OBS_BUDGET_S", 2.0)

    async def run():
        holder: list[Session] = []
        base_jpeg = _jpeg_bytes(color=(30, 40, 50))
        frame_task: asyncio.Task | None = None

        class FakeWS:
            async def send(self, raw: str) -> None:
                nonlocal frame_task
                msg = json.loads(raw)
                if msg.get("type") != "computer.commands":
                    return
                s = holder[0]
                await _ack_open(s, msg["data"]["cmds"][0]["cmd_id"], bundle=None, app="Calculator")

                async def push_quiet():
                    for idx in range(2, 25):
                        await asyncio.sleep(0.06)
                        await _emit_frame(s, idx, base_jpeg)

                frame_task = asyncio.create_task(push_quiet())

        s = _make_macos_session(
            FakeWS(),
            monkeypatch,
            mode="drive",
            front_bundle=None,
            front_app="calculator",
        )
        holder.append(s)
        agent = s.live = QwenDirectLiveAgent(s, RAIXIS_STARDIVE, adapter=_IdleAdapter(), heartbeat_s=1.0)
        try:
            await _emit_frame(s, 1, base_jpeg)
            started = time.monotonic()
            rcpt, status = await agent._dispatch_dsl(parse_dsl_line("open Calculator"), s.ring.newest(), started)
            elapsed = time.monotonic() - started
            assert (rcpt, status) == ("already_open_foreground", "observe")
            assert elapsed < 1.1, f"name-only already-frontmost open burned {elapsed:.2f}s"
        finally:
            await _cancel_task(frame_task)
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_macos_already_frontmost_open_mid_grace_frame_hold_and_clear_fails_closed(monkeypatch):
    """Real client.state frames_held (including hold+clear bumping frame_generation) during
    grace invalidates raw_frame and fails closed quickly without returning already_open_foreground."""
    monkeypatch.setattr(qwen_direct_mod, "_OPEN_APP_OBS_BUDGET_S", 2.0)

    async def run(clear_after_hold: bool):
        holder: list[Session] = []
        base_jpeg = _jpeg_bytes(color=(30, 40, 50))
        frame_task: asyncio.Task | None = None

        class FakeWS:
            async def send(self, raw: str) -> None:
                nonlocal frame_task
                msg = json.loads(raw)
                if msg.get("type") != "computer.commands":
                    return
                s = holder[0]
                await _ack_open(s, msg["data"]["cmds"][0]["cmd_id"])

                async def push_hold_during_grace():
                    await asyncio.sleep(0.05)
                    await _emit_frame(s, 2, base_jpeg)
                    await asyncio.sleep(0.06)
                    # Real wire client.state hold (also suppresses frontmost_bundle on macOS).
                    await s.receive(
                        json.dumps(
                            {
                                "type": "client.state",
                                "data": {"frames_held": "password", "frames_held_since": s.clock.now()},
                            }
                        )
                    )
                    if clear_after_hold:
                        await asyncio.sleep(0.06)
                        await s.receive(
                            json.dumps(
                                {
                                    "type": "client.state",
                                    "data": {
                                        "frontmost_bundle": "com.apple.calculator",
                                        "frontmost_app": "计算器",
                                        "frames_held": None,
                                    },
                                }
                            )
                        )
                        await _emit_frame(s, 3, base_jpeg)

                frame_task = asyncio.create_task(push_hold_during_grace())

        s = _make_macos_session(
            FakeWS(),
            monkeypatch,
            mode="drive",
            front_bundle="com.apple.calculator",
            front_app="计算器",
        )
        holder.append(s)
        agent = s.live = QwenDirectLiveAgent(s, RAIXIS_STARDIVE, adapter=_IdleAdapter(), heartbeat_s=1.0)
        try:
            await _emit_frame(s, 1, base_jpeg)
            started = time.monotonic()
            rcpt, status = await agent._dispatch_dsl(parse_dsl_line("open 计算器"), s.ring.newest(), started)
            elapsed = time.monotonic() - started
            assert (rcpt, status) == ("effect_unknown", "failed")
            # Must not sleep out the full 2.0s budget once raw_frame is invalidated by hold.
            assert elapsed < 1.1, f"invalidated frame_hold open stalled for {elapsed:.2f}s"
        finally:
            await _cancel_task(frame_task)
            await agent.close()
            await s.close()

    asyncio.run(run(clear_after_hold=False))
    asyncio.run(run(clear_after_hold=True))


def test_macos_already_frontmost_open_reverted_flash_restores_full_budget(monkeypatch):
    monkeypatch.setattr(qwen_direct_mod, "_OPEN_APP_OBS_BUDGET_S", 2.0)

    async def run():
        holder: list[Session] = []
        base_jpeg = _jpeg_bytes(color=(30, 40, 50))
        flash_jpeg = _jpeg_bytes(color=(150, 50, 50))
        final_jpeg = _jpeg_bytes(color=(60, 180, 220))
        frame_task: asyncio.Task | None = None

        class FakeWS:
            async def send(self, raw: str) -> None:
                nonlocal frame_task
                msg = json.loads(raw)
                if msg.get("type") != "computer.commands":
                    return
                s = holder[0]
                await _ack_open(s, msg["data"]["cmds"][0]["cmd_id"])

                async def push_reverted_flash_then_paint():
                    # First quiet frame shortens obs_deadline.
                    await asyncio.sleep(0.05)
                    await _emit_frame(s, 2, base_jpeg)
                    # Rapid flash + revert triggers saw_reverted_flash and restores full budget.
                    await asyncio.sleep(0.05)
                    t_flash = s.clock.now()
                    s.media(HEADER.pack(1, t_flash, 3) + flash_jpeg)
                    s.media(HEADER.pack(1, t_flash + 0.01, 4) + base_jpeg)
                    await s.receive(
                        json.dumps(
                            {
                                "type": "media.frame.meta",
                                "data": {"seq": 3, "display": 1, "scale": 1.0, "captured": t_flash},
                            }
                        )
                    )
                    await s.receive(
                        json.dumps(
                            {
                                "type": "media.frame.meta",
                                "data": {"seq": 4, "display": 1, "scale": 1.0, "captured": t_flash + 0.01},
                            }
                        )
                    )
                    # Subsequent quiet frames must NOT re-shorten obs_deadline before real paint at ~0.65s.
                    for idx in range(5, 11):
                        await asyncio.sleep(0.09)
                        await _emit_frame(s, idx, final_jpeg if idx == 10 else base_jpeg)

                frame_task = asyncio.create_task(push_reverted_flash_then_paint())

        s = _make_macos_session(
            FakeWS(),
            monkeypatch,
            mode="drive",
            front_bundle="com.apple.calculator",
            front_app="计算器",
        )
        holder.append(s)
        agent = s.live = QwenDirectLiveAgent(s, RAIXIS_STARDIVE, adapter=_IdleAdapter(), heartbeat_s=1.0)
        try:
            await _emit_frame(s, 1, base_jpeg)
            rcpt, status = await agent._dispatch_dsl(parse_dsl_line("open 计算器"), s.ring.newest(), time.monotonic())
            assert (rcpt, status) == ("dispatched_check_new_frame", "observe")
        finally:
            await _cancel_task(frame_task)
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_macos_already_frontmost_open_with_confirm_token_waits_past_grace(monkeypatch):
    monkeypatch.setattr(qwen_direct_mod, "_OPEN_APP_OBS_BUDGET_S", 2.0)

    async def run():
        holder: list[Session] = []
        base_jpeg = _jpeg_bytes(color=(30, 40, 50))
        painted_jpeg = _jpeg_bytes(color=(90, 140, 230))
        frame_task: asyncio.Task | None = None

        class FakeWS:
            async def send(self, raw: str) -> None:
                nonlocal frame_task
                msg = json.loads(raw)
                if msg.get("type") != "computer.commands":
                    return
                s = holder[0]
                await _ack_open(s, msg["data"]["cmds"][0]["cmd_id"])

                async def push_after_grace():
                    for idx in range(2, 11):
                        await asyncio.sleep(0.07)
                        await _emit_frame(s, idx, painted_jpeg if idx == 10 else base_jpeg)

                frame_task = asyncio.create_task(push_after_grace())

        s = _make_macos_session(
            FakeWS(),
            monkeypatch,
            mode="drive",
            front_bundle="com.apple.calculator",
            front_app="计算器",
        )
        holder.append(s)
        agent = s.live = QwenDirectLiveAgent(s, RAIXIS_STARDIVE, adapter=_IdleAdapter(), heartbeat_s=1.0)
        try:
            await _emit_frame(s, 1, base_jpeg)
            rcpt, status = await agent._dispatch_dsl(
                parse_dsl_line("open 计算器"),
                s.ring.newest(),
                time.monotonic(),
                confirm_token="tok_1",
            )
            assert (rcpt, status) == ("dispatched_check_new_frame", "observe")
        finally:
            await _cancel_task(frame_task)
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_windows_desktop_open_unaffected_by_macos_already_frontmost_fastpath(monkeypatch):
    """Windows desktop open must stay on its _verify_windows_open path and never
    short-circuit into the macOS already_open_foreground fastpath."""
    monkeypatch.setattr(qwen_direct_mod, "_OPEN_APP_OBS_BUDGET_S", 1.5)

    async def run():
        holder: list[Session] = []
        base_jpeg = _jpeg_bytes(color=(30, 40, 50))
        painted_jpeg = _jpeg_bytes(color=(40, 190, 120))
        frame_task: asyncio.Task | None = None
        ax_queries: list[dict] = []
        newest_jpeg_at_ax_query: list[bytes] = []

        class FakeWS:
            async def send(self, raw: str) -> None:
                nonlocal frame_task
                msg = json.loads(raw)
                s = holder[0]
                if msg.get("type") == "ax.query":
                    ax_queries.append(msg["data"])
                    newest = s.ring.newest()
                    newest_jpeg_at_ax_query.append(newest.jpeg if newest is not None else b"")
                    await s.receive(
                        json.dumps(
                            {
                                "type": "ax.result",
                                "data": {"query_id": msg["data"]["query_id"], "open_state": "foreground"},
                            }
                        )
                    )
                    return
                if msg.get("type") != "computer.commands":
                    return
                # Omit `opened_bundle` so post-#1046 Windows open exercises `_verify_windows_open`
                # while `s.state["frontmost_app"]` still matches `"Notepad"`.
                await _ack_open(
                    s,
                    msg["data"]["cmds"][0]["cmd_id"],
                    bundle=None,
                    app="Notepad",
                )

                async def push_win_paint():
                    # Emit quiet frames past 0.32s grace and paint at ~1.05s (well past 0.32s + 0.55s settle),
                    # proving the observation loop did not short-circuit on Windows.
                    for idx in range(2, 16):
                        await asyncio.sleep(0.075)
                        await _emit_frame(s, idx, painted_jpeg if idx == 15 else base_jpeg)

                frame_task = asyncio.create_task(push_win_paint())

        brain_host.as_brain_host(monkeypatch, "windows")
        s = Session(Config(stt="none", provider="fake", decider="local"), FakeWS())
        s.local = False
        s.platform = "windows"
        s.owner = True
        s.owner_proof = "a" * 64
        s.mode = "drive"
        s.modes = {"drive"}
        s.capabilities.update({"live", "ax.query", "input.open_app", "input.local_confirm"})
        s.state = {"frontmost_bundle": "notepad.exe", "frontmost_app": "Notepad"}
        holder.append(s)
        agent = s.live = QwenDirectLiveAgent(s, RAIXIS_STARDIVE, adapter=_IdleAdapter(), heartbeat_s=1.0)
        try:
            await _emit_frame(s, 1, base_jpeg)
            rcpt, status = await agent._dispatch_dsl(parse_dsl_line("open Notepad"), s.ring.newest(), time.monotonic())
            assert (rcpt, status) == ("dispatched_check_new_frame", "observe")
            assert len(ax_queries) == 1
            assert newest_jpeg_at_ax_query == [painted_jpeg]
        finally:
            await _cancel_task(frame_task)
            await agent.close()
            await s.close()

    asyncio.run(run())
