"""Wave 2 parity tests: Windows foreground drive type UIA readback & close-chord effect_unknown."""

from __future__ import annotations

import asyncio
import json

import brain_host

from freefall.live.qwen_direct import QwenDirectLiveAgent
from tests.test_verification_lifecycle import (
    _FakeMacWS,
    _ScriptedAdapter,
    _jpeg,
    _make_mac_session,
    _push_frame,
)


def _make_windows_session(ws, *, owner_proof: bool = True, confirm_risky: bool = True):
    session = _make_mac_session(ws, platform="windows")
    session.owner = True
    session.owner_proof = owner_proof
    session.desktop = None
    session.mode = "drive"
    session.confirm_risky = confirm_risky
    return session


def test_windows_drive_type_with_client_uia_readback_verifies_field_value(monkeypatch, tmp_path):
    """Owner-proof Windows foreground drive `type` with content-free UIA proof verifies as `field_value_verified`."""
    brain_host.as_brain_host(monkeypatch, "windows")
    base = _jpeg(640, 400, (240, 240, 240))
    typed = _jpeg(640, 400, (40, 120, 220))

    async def run():
        loop = asyncio.get_running_loop()

        def on_command(ws, session, cmd):
            at = session.clock.now()
            observed = {"via": "hid-events", "ax_result": "insertion_verified"}
            session.resolve(
                cmd["cmd_id"],
                {"cmd_id": cmd["cmd_id"], "ok": True, "at": at, "observed": observed},
            )
            loop.call_later(0.02, lambda: _push_frame(session, 2, 640, 400, typed, ts=at + 0.02))

        holder = []
        ws = _FakeMacWS(holder, on_command=on_command)
        session = _make_windows_session(ws)
        holder.append(session)

        class _CaptureTurnAdapter(_ScriptedAdapter):
            def __init__(self, replies):
                super().__init__(replies)
                self.full_turns: list[str] = []

            async def stream_turn(self, **kwargs):
                ctx = kwargs["context"]
                self.full_turns.append(kwargs.get("user_text") or ctx.latest_turn_text())
                async for delta in super().stream_turn(**kwargs):
                    yield delta

        adapter = _CaptureTurnAdapter(["type 早上好\n", "done 已输入早上好\n"])
        agent = session.live = QwenDirectLiveAgent(session, adapter=adapter, heartbeat_s=0.5, flywheel_dir=tmp_path)
        try:
            _push_frame(session, 1, 640, 400, base)
            await agent._run_utterance(None, "输入早上好", text_input=True)
            replies = [a["text"] for a in ws.answers]
            assert replies == ["已输入早上好"]
            assert any("type->field_value_verified" in t for t in adapter.full_turns)
            assert not any("核对目标输入框" in t for t in adapter.full_turns)
        finally:
            await agent.close()
        rows = [json.loads(line) for line in agent.flywheel.trajectory_path.read_text().splitlines()]
        assert [r["payload"]["status"] for r in rows if r["kind"] == "turn_end"] == ["done"]

    asyncio.run(run())


def test_windows_drive_type_rejects_leaky_or_unverified_owner_payload(monkeypatch, tmp_path):
    """Leaky observed payload or missing owner_proof fails closed (never `field_value_verified`)."""
    brain_host.as_brain_host(monkeypatch, "windows")
    base = _jpeg(640, 400, (240, 240, 240))

    async def run(owner_proof: bool, observed: dict):
        loop = asyncio.get_running_loop()

        def on_command(ws, session, cmd):
            at = session.clock.now()
            session.resolve(
                cmd["cmd_id"],
                {"cmd_id": cmd["cmd_id"], "ok": True, "at": at, "observed": observed},
            )
            loop.call_later(0.02, lambda: _push_frame(session, 2, 640, 400, base, ts=at + 0.02))

        holder = []
        ws = _FakeMacWS(holder, on_command=on_command)
        session = _make_windows_session(ws, owner_proof=owner_proof)
        holder.append(session)

        class _CaptureTurnAdapter(_ScriptedAdapter):
            def __init__(self, replies):
                super().__init__(replies)
                self.full_turns: list[str] = []

            async def stream_turn(self, **kwargs):
                ctx = kwargs["context"]
                self.full_turns.append(kwargs.get("user_text") or ctx.latest_turn_text())
                async for delta in super().stream_turn(**kwargs):
                    yield delta

        adapter = _CaptureTurnAdapter(["type secret\n", "done 完成\n"])
        agent = session.live = QwenDirectLiveAgent(session, adapter=adapter, heartbeat_s=0.5, flywheel_dir=tmp_path)
        try:
            _push_frame(session, 1, 640, 400, base)
            await agent._run_utterance(None, "输入 secret", text_input=True)
            assert not any("type->field_value_verified" in t for t in adapter.full_turns)
        finally:
            await agent.close()

    asyncio.run(run(True, {"via": "hid-events", "ax_result": "insertion_verified", "value": "secret"}))
    asyncio.run(run(False, {"via": "hid-events", "ax_result": "insertion_verified"}))


def test_windows_drive_close_chord_effect_unknown_surfaces_error(monkeypatch, tmp_path):
    """When Windows foreground Alt+F4 leaves the target open, client `effect_unknown` surfaces cleanly."""
    import time

    from freefall.stardive.dsl import parse_dsl_line

    brain_host.as_brain_host(monkeypatch, "windows")
    base = _jpeg(640, 400, (240, 240, 240))
    dialog = _jpeg(640, 400, (220, 200, 180))

    async def run():
        loop = asyncio.get_running_loop()

        def on_command(ws, session, cmd):
            at = session.clock.now()
            session.resolve(
                cmd["cmd_id"],
                {
                    "cmd_id": cmd["cmd_id"],
                    "ok": False,
                    "at": at,
                    "error": "effect_unknown",
                    "observed": {"via": "hid-events", "quit": "unverified"},
                },
            )
            loop.call_later(0.02, lambda: _push_frame(session, 2, 640, 400, dialog, ts=at + 0.02))

        class _AutoApproveWS(_FakeMacWS):
            async def send(self, raw):
                await super().send(raw)
                if not isinstance(raw, (bytes, bytearray)):
                    env = json.loads(raw)
                    if env.get("type") == "confirm.request":
                        cid = (env.get("data") or {}).get("confirm_id")
                        if cid:
                            self.holder[0].resolve(cid, True)

        holder = []
        ws = _AutoApproveWS(holder, on_command=on_command)
        session = _make_windows_session(ws)
        holder.append(session)
        agent = session.live = QwenDirectLiveAgent(session, adapter=_ScriptedAdapter([]), heartbeat_s=0.5)
        try:
            raw = _push_frame(session, 1, 640, 400, base)
            result = await agent._dispatch_dsl(parse_dsl_line("press alt+f4"), raw, time.monotonic())
            # Aligned with macOS #441 local approval policy: ordinary close chords do not prompt.
            assert ws.confirm_requests == []
            assert result[0] == "effect_unknown"
        finally:
            await agent.close()

    asyncio.run(run())
