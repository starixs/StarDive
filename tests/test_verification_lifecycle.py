"""Event-driven post-action verification lifecycle regressions.

Covers:
1. Quiet post-action frames must not chop the observation window so short that a
   real UI repaint is missed.
2. Multi-frame UI transitions settle onto the completed frame before handing off
   to the model.
3. Confirmed (`confirm_token`) actions are not truncated by early quiet frames.
4. Slow app launches (`open`, > 1.5s) wait dynamically instead of prematurely
   emitting `effect_unknown` ("无法核实上一步是否生效").
5. Planner `_verify_done` and Dispatch `control_step` recheck a newer completed
   frame arriving during verification before declaring `unverified`.
"""

import asyncio
import time

import brain_host
from freefall.brain import Brain, BrainConfig
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.decide.base import Answer
from freefall.decide.fake import FakeDecider
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.stardive.dsl import parse_dsl_line
from freefall.types import DisplayGeometry, Frame
from test_stardive_gate_convergence import _FakeMacWS, _ScriptedAdapter, _jpeg, _make_mac_session, _push_frame

DISPLAY = DisplayGeometry(1, 0, 0, 1512, 982, 2.0)


def test_quiet_frame_does_not_truncate_late_ui_change_into_stale_frame(monkeypatch):
    """An unchanged quiet frame at +50ms must not chop the wait to +230ms and miss a +340ms UI repaint."""
    brain_host.as_brain_host(monkeypatch, "macos")
    base = _jpeg(640, 400, (240, 240, 240))
    done_view = _jpeg(640, 400, (40, 120, 220))

    async def run():
        loop = asyncio.get_running_loop()

        def on_command(ws, session, cmd):
            at = session.clock.now()
            session.resolve(cmd["cmd_id"], {"ok": True, "at": at, "observed": {"via": "hid-events"}})
            # Client sends an unchanged liveness frame at +50ms; actual UI completes at +340ms.
            loop.call_later(0.05, lambda: _push_frame(session, 2, 640, 400, base, ts=at + 0.05))
            loop.call_later(0.34, lambda: _push_frame(session, 3, 640, 400, done_view, ts=at + 0.34))

        holder = []
        ws = _FakeMacWS(holder, on_command=on_command)
        session = _make_mac_session(ws)
        holder.append(session)
        agent = session.live = QwenDirectLiveAgent(session, adapter=_ScriptedAdapter([]), heartbeat_s=1.5)
        evidence = []
        monkeypatch.setattr(agent, "_trace", lambda kind, **data: evidence.append(data.get("evidence_seq")))
        try:
            raw = _push_frame(session, 1, 640, 400, base)
            result = await agent._dispatch_dsl(parse_dsl_line("click 500 500"), raw, time.monotonic())
            assert result == ("dispatched_check_new_frame", "observe")
            assert evidence[-1] == 3
        finally:
            await agent.close()

    asyncio.run(run())


def test_multi_frame_transition_settles_to_completed_screenshot(monkeypatch):
    """When an action triggers an intermediate paint followed immediately by the final view, settle onto the final view."""
    brain_host.as_brain_host(monkeypatch, "macos")
    base = _jpeg(640, 400, (240, 240, 240))
    intermediate = _jpeg(640, 400, (160, 160, 160))
    completed = _jpeg(640, 400, (30, 180, 90))

    async def run():
        loop = asyncio.get_running_loop()

        def on_command(ws, session, cmd):
            at = session.clock.now()
            session.resolve(cmd["cmd_id"], {"ok": True, "at": at, "observed": {"via": "hid-events"}})
            # Intermediate hover/transition frame at +40ms, completed page at +75ms.
            loop.call_later(0.04, lambda: _push_frame(session, 2, 640, 400, intermediate, ts=at + 0.04))
            loop.call_later(0.075, lambda: _push_frame(session, 3, 640, 400, completed, ts=at + 0.075))

        holder = []
        ws = _FakeMacWS(holder, on_command=on_command)
        session = _make_mac_session(ws)
        holder.append(session)
        agent = session.live = QwenDirectLiveAgent(session, adapter=_ScriptedAdapter([]), heartbeat_s=1.5)
        evidence = []
        monkeypatch.setattr(agent, "_trace", lambda kind, **data: evidence.append(data.get("evidence_seq")))
        try:
            raw = _push_frame(session, 1, 640, 400, base)
            result = await agent._dispatch_dsl(parse_dsl_line("click 500 500"), raw, time.monotonic())
            assert result == ("dispatched_check_new_frame", "observe")
            assert evidence[-1] == 3
        finally:
            await agent.close()

    asyncio.run(run())


def test_confirm_token_action_not_truncated_by_early_quiet_frame(monkeypatch):
    """A user-confirmed action must not let an early quiet frame cut off its post-action observation."""
    brain_host.as_brain_host(monkeypatch, "macos")
    base = _jpeg(640, 400, (240, 240, 240))
    sent_view = _jpeg(640, 400, (50, 90, 180))

    async def run():
        loop = asyncio.get_running_loop()

        def on_command(ws, session, cmd):
            at = session.clock.now()
            session.resolve(cmd["cmd_id"], {"ok": True, "at": at, "observed": {"via": "hid-events"}})
            loop.call_later(0.05, lambda: _push_frame(session, 2, 640, 400, base, ts=at + 0.05))
            loop.call_later(0.65, lambda: _push_frame(session, 3, 640, 400, sent_view, ts=at + 0.65))

        holder = []
        ws = _FakeMacWS(holder, on_command=on_command)
        session = _make_mac_session(ws)
        holder.append(session)
        agent = session.live = QwenDirectLiveAgent(session, adapter=_ScriptedAdapter([]), heartbeat_s=1.5)
        evidence = []
        monkeypatch.setattr(agent, "_trace", lambda kind, **data: evidence.append(data.get("evidence_seq")))
        try:
            raw = _push_frame(session, 1, 640, 400, base)
            result = await agent._dispatch_dsl(
                parse_dsl_line("click 500 500"), raw, time.monotonic(), confirm_token="a" * 64
            )
            assert result == ("dispatched_check_new_frame", "observe")
            assert evidence[-1] == 3
        finally:
            await agent.close()

    asyncio.run(run())


def test_open_app_slow_launch_over_1_5s_does_not_falsely_emit_effect_unknown(monkeypatch):
    """macOS `open` taking 1.75s (> 1.5s heartbeat_s) must wait dynamically rather than prematurely failing effect_unknown."""
    brain_host.as_brain_host(monkeypatch, "macos")
    desktop = _jpeg(640, 400, (240, 240, 240))
    safari = _jpeg(640, 400, (40, 100, 220))

    async def run():
        loop = asyncio.get_running_loop()

        def on_command(ws, session, cmd):
            at = session.clock.now()
            observed = {"via": "workspace", "open": "app", "opened_app": "Safari", "opened_bundle": "com.apple.Safari"}
            session.resolve(
                cmd["cmd_id"],
                {"cmd_id": cmd["cmd_id"], "ok": True, "at": at, "observed": observed},
            )
            loop.call_later(0.15, lambda: _push_frame(session, 2, 640, 400, desktop, ts=at + 0.15))
            loop.call_later(
                1.70, lambda: session.state.update(frontmost_app="Safari", frontmost_bundle="com.apple.Safari")
            )
            loop.call_later(1.75, lambda: _push_frame(session, 3, 640, 400, safari, ts=at + 1.75))

        holder = []
        ws = _FakeMacWS(holder, on_command=on_command)
        session = _make_mac_session(ws)
        session.state.update(frontmost_app="Finder", frontmost_bundle="com.apple.finder")
        holder.append(session)
        agent = session.live = QwenDirectLiveAgent(session, adapter=_ScriptedAdapter([]), heartbeat_s=1.5)
        evidence = []
        monkeypatch.setattr(agent, "_trace", lambda kind, **data: evidence.append(data.get("evidence_seq")))
        try:
            raw = _push_frame(session, 1, 640, 400, desktop)
            result = await agent._dispatch_dsl(parse_dsl_line("open Safari"), raw, time.monotonic())
            assert result == ("dispatched_check_new_frame", "observe")
            assert evidence[-1] == 3
            assert agent.stats["last_error"] == ""
        finally:
            await agent.close()

    asyncio.run(run())


def test_brain_verify_done_rechecks_completed_frame_arriving_during_verification():
    """If the completed screenshot arrives while step_done is judging an intermediate frame, recheck it instead of popping unverified."""
    from freefall.act.executor import Executor
    from freefall.act.quartz import RecordingBackend

    clock = SessionClock()
    ring = FrameRing()
    before_jpeg = b"\xff\xd8before"
    mid_jpeg = b"\xff\xd8intermediate"
    done_jpeg = b"\xff\xd8completed"
    ring.push(Frame(before_jpeg, 1280, 831, clock.now(), display=DISPLAY))

    class LateFrameDecider(FakeDecider):
        async def decide(self, questions, *, text="", images=None):
            if questions and questions[0].name == "step_done":
                img = images[0] if images else None
                if img is not None and img.jpeg == mid_jpeg:
                    # Completed screenshot lands while the verifier is still evaluating the intermediate frame.
                    ring.push(Frame(done_jpeg, 1280, 831, clock.now() + 0.05, display=DISPLAY, changed=True))
                    return [Answer("step_done", "predicate", probability=0.10, latency_ms=1.0, backend="fake")]
                if img is not None and img.jpeg == done_jpeg:
                    return [Answer("step_done", "predicate", probability=0.96, latency_ms=1.0, backend="fake")]
            return await super().decide(questions, text=text, images=images)

    backend = RecordingBackend()
    ks = KillSwitch()
    orig_post = backend.post

    def post_with_mid_frame(event):
        orig_post(event)
        if event.kind == "mouse_up":
            ring.push(Frame(mid_jpeg, 1280, 831, clock.now() + 0.01, display=DISPLAY, changed=True))

    backend.post = post_with_mid_frame
    brain = Brain(
        provider=FakeProvider(script=['click 100 100\ndone "opened"\n'], chunk=64, delay_s=0.0),
        decider=LateFrameDecider({"risk": 0.0}),
        ring=ring,
        executor=Executor(backend, clock, ks),
        gate=SafetyGate(FakeDecider({"risk": 0.0})),
        clock=clock,
        killswitch=ks,
        config=BrainConfig(max_turns=1, app_response_timeout_s=0.05, early_done_threshold=None),
        printer=lambda _msg: None,
    )
    result = asyncio.run(brain.run("Open target"))
    assert result.status == "done", (
        f"Expected done after rechecking completed frame, got {result.status}: {result.error}"
    )
    assert result.verified_p is not None and result.verified_p >= 0.9


def test_brain_early_done_rechecks_completed_frame_arriving_during_check():
    """If a newer completed screenshot arrives while `_early_done` is judging an intermediate frame, recheck it once."""
    from freefall.act.executor import Executor
    from freefall.act.quartz import RecordingBackend

    clock = SessionClock()
    ring = FrameRing()
    mid_jpeg = b"\xff\xd8intermediate_early"
    done_jpeg = b"\xff\xd8completed_early"
    ring.push(Frame(mid_jpeg, 1280, 831, clock.now(), display=DISPLAY, changed=True))

    class LateEarlyDecider(FakeDecider):
        async def decide(self, questions, *, text="", images=None):
            if questions and questions[0].name == "step_done":
                img = images[0] if images else None
                if img is not None and img.jpeg == mid_jpeg:
                    ring.push(Frame(done_jpeg, 1280, 831, clock.now() + 0.05, display=DISPLAY, changed=True))
                    return [Answer("step_done", "predicate", probability=0.15, latency_ms=1.0, backend="fake")]
                if img is not None and img.jpeg == done_jpeg:
                    return [Answer("step_done", "predicate", probability=0.95, latency_ms=1.0, backend="fake")]
            return await super().decide(questions, text=text, images=images)

    ks = KillSwitch()
    brain = Brain(
        provider=FakeProvider(script=[]),
        decider=LateEarlyDecider({"risk": 0.0}),
        ring=ring,
        executor=Executor(RecordingBackend(), clock, ks),
        gate=SafetyGate(FakeDecider({"risk": 0.0})),
        clock=clock,
        killswitch=ks,
        config=BrainConfig(max_turns=1, early_done_threshold=0.8),
        printer=lambda _msg: None,
    )
    brain.task = "Open target"
    score = asyncio.run(brain._early_done())
    assert score is not None and score >= 0.9, f"Expected rechecked early_done >= 0.9, got {score}"


def test_post_permission_denied_failure_reply_and_trace_receipt():
    """Normalized `post_permission_denied` must explain Accessibility permission and stay visible in agent_trace."""
    from freefall.agent_trace import RECEIPTS, format_agent_trace, normalize_receipt
    from freefall.live.qwen_direct import _failure_reply_message

    msg = _failure_reply_message("post_permission_denied")
    assert "辅助功能" in msg
    assert "无法核实上一步是否生效" not in msg
    assert "post_permission_denied" in RECEIPTS
    assert normalize_receipt("click->post_permission_denied") == "post_permission_denied"
    line = format_agent_trace(
        agent="stardive",
        sid="s1",
        ev="step",
        rcpt=["click->post_permission_denied"],
    )
    assert "rcpt=post_permission_denied" in line


def test_drive_type_with_client_ax_readback_verifies_field_value(monkeypatch, tmp_path):
    """macOS foreground drive `type` with content-free AX insertion proof verifies as `field_value_verified`."""
    import json

    brain_host.as_brain_host(monkeypatch, "macos")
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
        session = _make_mac_session(ws)
        session.mode = "drive"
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


def test_drive_type_rejects_leaky_or_wrong_via_observed_payload():
    """Drive typing readback must reject payloads that leak field text or use invalid channels."""
    from freefall.server.dispatch import _drive_text_verified

    assert _drive_text_verified({"via": "hid-events", "ax_result": "insertion_verified"}) is True
    assert _drive_text_verified({"via": "pid-events", "ax_result": "insertion_verified"}) is True
    assert _drive_text_verified({"via": "hid-events", "ax_result": "insertion_verified", "value": "secret"}) is False
    assert _drive_text_verified({"via": "none", "ax_result": "insertion_verified"}) is False
    assert _drive_text_verified({"via": "hid-events"}) is False


def test_drive_type_visual_change_clears_unverified_prefix_for_rich_text_apps(monkeypatch, tmp_path):
    """In drive mode without AX readback (e.g. Feishu/Electron), a visually changed post-typing frame observed by the model should not prepend unverified typing warning."""
    import json

    brain_host.as_brain_host(monkeypatch, "macos")
    base = _jpeg(640, 400, (240, 240, 240))
    typed = _jpeg(640, 400, (40, 120, 220))
    sent = _jpeg(640, 400, (30, 180, 90))

    async def run():
        loop = asyncio.get_running_loop()
        seq = [1]

        def on_command(ws, session, cmd):
            at = session.clock.now()
            session.resolve(cmd["cmd_id"], {"ok": True, "at": at, "observed": {"via": "hid-events"}})
            seq[0] += 1
            cur = seq[0]
            img = typed if cur == 2 else sent
            loop.call_later(0.02, lambda c=cur, i=img: _push_frame(session, c, 640, 400, i, ts=at + 0.02))

        holder = []
        ws = _FakeMacWS(holder, on_command=on_command)
        session = _make_mac_session(ws)
        session.mode = "drive"
        holder.append(session)
        adapter = _ScriptedAdapter(["type 早上好\n", "click 500 500\n", "done 已发送早上好\n"])
        agent = session.live = QwenDirectLiveAgent(session, adapter=adapter, heartbeat_s=0.5, flywheel_dir=tmp_path)
        try:
            _push_frame(session, 1, 640, 400, base)
            await agent._run_utterance(None, "给李若涵发早上好", text_input=True)
            replies = [a["text"] for a in ws.answers]
            assert replies == ["已发送早上好"]
            assert any("type->dispatched_check_new_frame" in t for t in adapter.seen_texts)
            assert any("核对目标输入框" in t for t in adapter.seen_texts)
        finally:
            await agent.close()
        rows = [json.loads(line) for line in agent.flywheel.trajectory_path.read_text().splitlines()]
        assert [r["payload"]["status"] for r in rows if r["kind"] == "turn_end"] == ["done"]

    asyncio.run(run())


def test_drive_type_without_ax_or_visual_change_still_warns_unverified(monkeypatch, tmp_path):
    """Safety guard: drive `type` with neither AX readback nor visual change MUST keep the unverified warning."""
    import json

    brain_host.as_brain_host(monkeypatch, "macos")
    base = _jpeg(640, 400, (240, 240, 240))

    async def run():
        loop = asyncio.get_running_loop()

        def on_command(ws, session, cmd):
            at = session.clock.now()
            session.resolve(cmd["cmd_id"], {"ok": True, "at": at, "observed": {"via": "hid-events"}})
            # Push only an unchanged quiet frame -> dispatched_no_visual_change.
            loop.call_later(0.02, lambda: _push_frame(session, 2, 640, 400, base, ts=at + 0.02))

        holder = []
        ws = _FakeMacWS(holder, on_command=on_command)
        session = _make_mac_session(ws)
        session.mode = "drive"
        holder.append(session)
        adapter = _ScriptedAdapter(["type 早上好\n", "done 已发送早上好\n"])
        agent = session.live = QwenDirectLiveAgent(session, adapter=adapter, heartbeat_s=0.1, flywheel_dir=tmp_path)
        try:
            _push_frame(session, 1, 640, 400, base)
            await agent._run_utterance(None, "给李若涵发早上好", text_input=True)
            replies = [a["text"] for a in ws.answers]
            assert replies == ["未能核实文字是否写入目标输入框。\n模型回复「已发送早上好」"]
        finally:
            await agent.close()
        rows = [json.loads(line) for line in agent.flywheel.trajectory_path.read_text().splitlines()]
        assert [r["payload"]["status"] for r in rows if r["kind"] == "turn_end"] == ["unknown"]

    asyncio.run(run())


def test_drive_type_sticky_unverified_latch_clears_after_ax_verified_retry(monkeypatch, tmp_path):
    """If an earlier `type` had no visual change, a subsequent AX-verified `type` clears `unverified_typing`."""
    import json

    brain_host.as_brain_host(monkeypatch, "macos")
    base = _jpeg(640, 400, (240, 240, 240))
    clicked = _jpeg(640, 400, (180, 200, 220))
    typed = _jpeg(640, 400, (40, 120, 220))

    async def run():
        loop = asyncio.get_running_loop()
        step = [0]

        def on_command(ws, session, cmd):
            step[0] += 1
            at = session.clock.now()
            if step[0] == 1:
                # First type had no visual change (box wasn't focused yet).
                session.resolve(cmd["cmd_id"], {"ok": True, "at": at, "observed": {"via": "hid-events"}})
                loop.call_later(0.02, lambda: _push_frame(session, 2, 640, 400, base, ts=at + 0.02))
            elif step[0] == 2:
                # Click focuses the input box.
                session.resolve(cmd["cmd_id"], {"ok": True, "at": at, "observed": {"via": "hid-events"}})
                loop.call_later(0.02, lambda: _push_frame(session, 3, 640, 400, clicked, ts=at + 0.02))
            else:
                # Retry type succeeds with real AX insertion proof!
                session.resolve(
                    cmd["cmd_id"],
                    {"ok": True, "at": at, "observed": {"via": "hid-events", "ax_result": "insertion_verified"}},
                )
                loop.call_later(0.02, lambda: _push_frame(session, 4, 640, 400, typed, ts=at + 0.02))

        holder = []
        ws = _FakeMacWS(holder, on_command=on_command)
        session = _make_mac_session(ws)
        session.mode = "drive"
        holder.append(session)
        adapter = _ScriptedAdapter(["type 早上好\n", "click 500 500\n", "type 早上好\n", "done 已输入早上好\n"])
        agent = session.live = QwenDirectLiveAgent(session, adapter=adapter, heartbeat_s=0.1, flywheel_dir=tmp_path)
        try:
            _push_frame(session, 1, 640, 400, base)
            await agent._run_utterance(None, "输入早上好", text_input=True)
            assert [a["text"] for a in ws.answers] == ["已输入早上好"]
        finally:
            await agent.close()
        rows = [json.loads(line) for line in agent.flywheel.trajectory_path.read_text().splitlines()]
        assert [r["payload"]["status"] for r in rows if r["kind"] == "turn_end"] == ["done"]

    asyncio.run(run())


def test_background_mode_type_without_ax_still_warns_even_on_changed_frame(monkeypatch, tmp_path):
    """Safety guard: `background` mode `type` without AX readback MUST still warn even when screen pixels change."""
    import json

    brain_host.as_brain_host(monkeypatch, "macos")
    base = _jpeg(640, 400, (240, 240, 240))
    changed = _jpeg(640, 400, (40, 120, 220))

    async def run():
        loop = asyncio.get_running_loop()

        def on_command(ws, session, cmd):
            at = session.clock.now()
            session.resolve(cmd["cmd_id"], {"ok": True, "at": at, "observed": {"via": "pid-events"}})
            loop.call_later(0.02, lambda: _push_frame(session, 2, 640, 400, changed, ts=at + 0.02))

        holder = []
        ws = _FakeMacWS(holder, on_command=on_command)
        session = _make_mac_session(ws)
        session.mode = "background"
        holder.append(session)
        adapter = _ScriptedAdapter(["type 早上好\n", "done 已输入\n"])
        agent = session.live = QwenDirectLiveAgent(session, adapter=adapter, heartbeat_s=0.5, flywheel_dir=tmp_path)
        try:
            _push_frame(session, 1, 640, 400, base)
            await agent._run_utterance(None, "后台输入", text_input=True)
            assert [a["text"] for a in ws.answers] == ["未能核实文字是否写入目标输入框。\n模型回复「已输入」"]
        finally:
            await agent.close()
        rows = [json.loads(line) for line in agent.flywheel.trajectory_path.read_text().splitlines()]
        assert [r["payload"]["status"] for r in rows if r["kind"] == "turn_end"] == ["unknown"]

    asyncio.run(run())


def test_windows_open_slow_launch_over_1_5s_passes_extended_budget_to_verify(monkeypatch):
    """Windows `open` taking 1.65s (> 1.5s heartbeat_s) must pass `open_obs_s` (4.0s) into `_verify_windows_open`."""
    from unittest.mock import Mock

    from freefall.server import windows_click, windows_ui

    brain_host.as_brain_host(monkeypatch, "windows")
    monkeypatch.setattr(windows_ui, "send", Mock())
    monkeypatch.setattr(windows_click, "foreground", lambda point=None: (100, 4242, 0, 0, 640, 400))
    desktop = _jpeg(640, 400, (240, 240, 240))
    notepad = _jpeg(640, 400, (40, 100, 220))

    async def run():
        loop = asyncio.get_running_loop()

        def on_command(ws, session, cmd):
            at = session.clock.now()
            observed = {"via": "windows-app", "open": "app", "opened_app": "Notepad"}
            session.resolve(
                cmd["cmd_id"],
                {"cmd_id": cmd["cmd_id"], "ok": True, "at": at, "observed": observed},
            )
            loop.call_later(0.10, lambda: _push_frame(session, 2, 640, 400, desktop, ts=at + 0.10))
            loop.call_later(1.65, lambda: _push_frame(session, 3, 640, 400, notepad, ts=at + 1.65))

        holder = []
        ws = _FakeMacWS(holder, on_command=on_command)
        session = _make_mac_session(ws, platform="windows")
        session.local = False
        session.owner_proof = "a" * 64
        session.desktop = windows_ui
        session.capture_mode = "screen"
        session.capabilities.update({"ax.query", "input.open_app"})
        holder.append(session)

        seen_timeouts = []
        orig_request = session.request

        async def fake_request(req_id, kind, timeout, **kwargs):
            if kind != "ax.query":
                return await orig_request(req_id, kind, timeout, **kwargs)
            seen_timeouts.append(timeout)
            assert timeout > 0.0
            return {"open_state": "foreground"}

        monkeypatch.setattr(session, "request", fake_request)
        agent = session.live = QwenDirectLiveAgent(session, adapter=_ScriptedAdapter([]), heartbeat_s=1.5)
        try:
            raw = _push_frame(session, 1, 640, 400, desktop)
            result = await agent._dispatch_dsl(parse_dsl_line("open Notepad"), raw, time.monotonic())
            assert result == ("dispatched_check_new_frame", "observe")
            assert len(seen_timeouts) == 1 and seen_timeouts[0] > 0.0
        finally:
            await agent.close()

    asyncio.run(run())


def test_post_action_settle_detects_revert_to_raw_frame(monkeypatch):
    """If an intermediate frame reverts back to `raw_frame.jpeg` during settle drain, do not return the stale flash."""
    brain_host.as_brain_host(monkeypatch, "macos")
    base = _jpeg(640, 400, (240, 240, 240))
    flash = _jpeg(640, 400, (120, 140, 160))

    async def run():
        loop = asyncio.get_running_loop()

        def on_command(ws, session, cmd):
            at = session.clock.now()
            session.resolve(cmd["cmd_id"], {"ok": True, "at": at, "observed": {"via": "hid-events"}})
            # Brief flash at +20ms, then immediately reverts back to identical base frame at +40ms
            # (with non-empty incremental diff_tiles relative to flash, matching real macOS clients).
            loop.call_later(0.02, lambda: _push_frame(session, 2, 640, 400, flash, ts=at + 0.02))

            def push_revert():
                f = _push_frame(session, 3, 640, 400, base, ts=at + 0.04)
                f.meta["diff_tiles"] = [[0, 0, 1000, 1000]]

            loop.call_later(0.04, push_revert)

        holder = []
        ws = _FakeMacWS(holder, on_command=on_command)
        session = _make_mac_session(ws)
        holder.append(session)
        agent = session.live = QwenDirectLiveAgent(session, adapter=_ScriptedAdapter([]), heartbeat_s=1.0)
        try:
            raw = _push_frame(session, 1, 640, 400, base)
            result = await agent._dispatch_dsl(parse_dsl_line("click 500 500"), raw, time.monotonic())
            assert result == ("dispatched_no_visual_change", "observe")
        finally:
            await agent.close()

    asyncio.run(run())
