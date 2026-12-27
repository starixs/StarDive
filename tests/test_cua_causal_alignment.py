"""End-to-end offline regression tests for StarDive CUA causal alignment and deadlock fixes."""

import asyncio
import time
from types import SimpleNamespace as NS

from PIL import Image

import brain_host
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.dispatch import _after_input
from freefall.stardive.action_barrier import PostActionBarrier
from freefall.stardive.dsl import parse_dsl_line
from freefall.stardive.progress import TaskProgress
from freefall.types import Frame
from test_stardive_gate_convergence import _FakeMacWS, _ScriptedAdapter, _jpeg, _make_mac_session, _push_frame


def test_inflight_pre_action_frame_is_skipped_for_proven_post_action_frame(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")
    base = _jpeg(640, 400, (30, 30, 30))
    pre_click_inflight = _jpeg(640, 400, (90, 90, 90))
    post_click_real = _jpeg(640, 400, (200, 200, 200))

    async def run():
        loop = asyncio.get_running_loop()

        def on_cmd(ws, session, cmd):
            at = session.clock.now()
            session.resolve(cmd["cmd_id"], {"ok": True, "at": at, "observed": {"via": "hid-events"}})
            # First deliver a late in-flight frame captured BEFORE the click (`captured < at`),
            # then deliver the true post-action frame slightly after observation expires.
            f_old = _push_frame(session, 2, 640, 400, pre_click_inflight, ts=at + 0.02)
            f_old.meta["captured"] = max(0.0, at - 0.08)
            session.ring.notify()
            loop.call_later(
                0.09,
                lambda: _push_frame(session, 3, 640, 400, post_click_real, ts=at + 0.09),
            )

        holder = []
        ws = _FakeMacWS(holder, on_command=on_cmd)
        s = _make_mac_session(ws)
        holder.append(s)
        agent = s.live = QwenDirectLiveAgent(s, adapter=_ScriptedAdapter([]), heartbeat_s=0.05, db_path=":memory:")
        try:
            raw = _push_frame(s, 1, 640, 400, base, ts=0.1)
            barrier = PostActionBarrier()
            rcpt, ctrl = await agent._dispatch_dsl(parse_dsl_line("click 500 500"), raw, time.monotonic(), barrier=barrier)
            assert (rcpt, ctrl) == ("dispatched_no_visual_change", "observe")
            # Immediately after timeout, ring head is the pre-click in-flight frame (seq=2),
            # but _get_latest_frame waits briefly for the proven post-action frame (seq=3).
            next_frame = await agent._get_latest_frame(timeout_s=0.3, barrier=barrier)
            assert next_frame is not None and next_frame.seq == 3
            assert barrier.step_tag(next_frame) == "seq=3 post_action=proven"
        finally:
            await agent.close()

    asyncio.run(run())


def test_stuck_pre_action_inflight_frame_warns_model_and_tags_pending(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")
    base = _jpeg(640, 400, (30, 30, 30))
    pre_click_inflight = _jpeg(640, 400, (90, 90, 90))

    async def run():
        def on_cmd(ws, session, cmd):
            at = session.clock.now()
            session.resolve(cmd["cmd_id"], {"ok": True, "at": at, "observed": {"via": "hid-events"}})
            f_old = _push_frame(session, 2, 640, 400, pre_click_inflight, ts=at + 0.02)
            f_old.meta["captured"] = max(0.0, at - 0.05)
            session.ring.notify()

        holder = []
        ws = _FakeMacWS(holder, on_command=on_cmd)
        s = _make_mac_session(ws)
        holder.append(s)
        adapter = _ScriptedAdapter(["click 500 500", "done ok"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.05, db_path=":memory:")
        await agent.start()
        try:
            _push_frame(s, 1, 640, 400, base, ts=0.1)
            await agent._run_utterance(None, "点按钮", text_input=True, skip_fast_lane=True)
            assert len(adapter.seen_texts) >= 2
            second_turn = adapter.seen_texts[1]
            assert "post_action=pending" in second_turn
            assert "采集于上一步动作完成之前" in second_turn
        finally:
            await agent.close()

    asyncio.run(run())


def test_barrier_prefers_captured_timestamp_over_client_send_timestamp(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        holder = []
        ws = _FakeMacWS(holder, on_command=lambda ws, s, c: s.resolve(c["cmd_id"], {"ok": True}))
        s = _make_mac_session(ws)
        holder.append(s)
        agent = s.live = QwenDirectLiveAgent(s, adapter=_ScriptedAdapter([]), heartbeat_s=0.04, db_path=":memory:")
        try:
            frame = _push_frame(s, 1, 640, 400, _jpeg(640, 400, (30, 30, 30)), ts=2.5)
            frame.meta["client_ts"] = 2.5
            frame.meta["captured"] = 2.15
            # Wire frame_ts preserves the client_ts contract (clients independently enforce capturedTs),
            # while PostActionBarrier classifies causality strictly by captured (2.15 < 2.3).
            await agent._dispatch_dsl(parse_dsl_line("click 500 500"), frame, time.monotonic())
            assert len(ws.commands) == 1
            assert ws.commands[0]["frame_ts"] == 2.5

            barrier = PostActionBarrier()
            barrier.record_dispatched(source_seq=0, acknowledged_at=2.0, client_at=2.3, verb="click")
            assert barrier.classify(frame).value == "pre_action_stale"
            assert barrier.stale_frame_warning(frame) is not None
        finally:
            await agent.close()

    asyncio.run(run())


def test_opened_app_focus_loss_does_not_deadlock_reopen(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        holder = []

        def on_cmd(ws, session, cmd):
            if cmd["line"].startswith("open "):
                session.state.update(frontmost_app="Safari", frontmost_bundle="com.apple.Safari")
                session.resolve(
                    cmd["cmd_id"],
                    {
                        "ok": True,
                        "at": session.clock.now(),
                        "observed": {"open": "app", "opened_app": "Safari", "opened_bundle": "com.apple.Safari"},
                    },
                )
                _push_frame(
                    session,
                    session.ring.seq + 1,
                    640,
                    400,
                    _jpeg(640, 400, (120 + len(ws.commands) * 30, 120, 180)),
                )
            else:
                session.resolve(cmd["cmd_id"], {"ok": True, "at": session.clock.now()})

        ws = _FakeMacWS(holder, on_command=on_cmd)
        s = _make_mac_session(ws)
        s.state.update(frontmost_app="Notes", frontmost_bundle="com.apple.Notes")
        holder.append(s)
        agent = s.live = QwenDirectLiveAgent(s, adapter=_ScriptedAdapter([]), heartbeat_s=0.05, db_path=":memory:")
        try:
            f1 = _push_frame(s, 1, 640, 400, _jpeg(640, 400, (40, 40, 40)))
            rcpt, ctrl = await agent._dispatch_dsl(parse_dsl_line("open Safari"), f1, time.monotonic())
            assert (rcpt, ctrl) == ("dispatched_check_new_frame", "observe")
            # Another window steals focus before the next click.
            s.state.update(frontmost_app="Finder", frontmost_bundle="com.apple.finder")
            f2 = s.ring.newest()
            assert f2 is not None
            rcpt2, ctrl2 = await agent._dispatch_dsl(parse_dsl_line("click 500 500"), f2, time.monotonic())
            assert (rcpt2, ctrl2) == ("target_not_frontmost", "observe")
            assert len(ws.commands) == 1  # click was NOT sent to the wrong foreground app
            # Re-opening Safari must succeed instead of failing with open_unavailable!
            rcpt3, ctrl3 = await agent._dispatch_dsl(parse_dsl_line("open Safari"), f2, time.monotonic())
            assert (rcpt3, ctrl3) == ("dispatched_check_new_frame", "observe")
            assert len(ws.commands) == 2
        finally:
            await agent.close()

    asyncio.run(run())


def test_stale_target_waits_past_500ms_static_heartbeat_instead_of_false_fail(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        loop = asyncio.get_running_loop()

        def on_cmd(ws, session, cmd):
            session.resolve(
                cmd["cmd_id"],
                {"ok": False, "error": "stale_target", "observed": {"via": "none", "posted": "0"}},
            )
            # Frame arrives at 0.62s (> old 0.5s cutoff, < new 1.2s cutoff).
            loop.call_later(
                0.62,
                lambda: _push_frame(session, 2, 640, 400, _jpeg(640, 400, (80, 120, 80))),
            )

        holder = []
        ws = _FakeMacWS(holder, on_command=on_cmd)
        s = _make_mac_session(ws)
        holder.append(s)
        agent = s.live = QwenDirectLiveAgent(s, adapter=_ScriptedAdapter([]), heartbeat_s=1.5, db_path=":memory:")
        try:
            f1 = _push_frame(s, 1, 640, 400, _jpeg(640, 400, (40, 40, 40)))
            rcpt, ctrl = await agent._dispatch_dsl(parse_dsl_line("click 500 500"), f1, time.monotonic())
            assert (rcpt, ctrl) == ("stale_target", "observe")
        finally:
            await agent.close()

    asyncio.run(run())


def test_confirmed_action_stays_one_shot_while_allowing_followup_actions(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        def on_cmd(ws, session, cmd):
            at = session.clock.now()
            session.resolve(cmd["cmd_id"], {"ok": True, "at": at, "observed": {"via": "hid-events"}})
            _push_frame(session, session.ring.seq + 1, 640, 400, _jpeg(640, 400, (120 + len(ws.commands) * 30, 40, 40)))

        holder = []
        ws = _FakeMacWS(holder, on_command=on_cmd)
        s = _make_mac_session(ws)
        holder.append(s)
        agent = s.live = QwenDirectLiveAgent(s, adapter=_ScriptedAdapter([]), heartbeat_s=0.05, db_path=":memory:")
        try:
            f1 = _push_frame(s, 1, 640, 400, _jpeg(640, 400, (20, 20, 20)))
            rcpt1, ctrl1 = await agent._dispatch_dsl(
                parse_dsl_line("click 500 500"), f1, time.monotonic(), confirm_token="tok_once"
            )
            assert (rcpt1, ctrl1) == ("dispatched_check_new_frame", "observe")
            f2 = s.ring.newest()
            assert f2 is not None
            # Confirmed high-risk target stays strictly one-shot within the turn.
            rcpt_dup, ctrl_dup = await agent._dispatch_dsl(parse_dsl_line("click 500 500"), f2, time.monotonic())
            assert (rcpt_dup, ctrl_dup) == ("effect_unknown", "failed")
            # A different follow-up action is not blocked because unconfirmed state cleared.
            rcpt_next, ctrl_next = await agent._dispatch_dsl(parse_dsl_line("click 200 200"), f2, time.monotonic())
            assert (rcpt_next, ctrl_next) == ("dispatched_check_new_frame", "observe")
            assert len(ws.commands) == 2
        finally:
            await agent.close()

    asyncio.run(run())


def test_same_zone_click_preserves_prior_stall_score_and_caps_runaway_clicks():
    progress = TaskProgress(stall_limit=5.0)
    frame = _jpeg(640, 400, (40, 40, 40))
    # Accumulate 3.0 stall score on distant failures first.
    for _ in range(2):
        verdict = progress.evaluate_step(verbs=["click"], had_failure=True)
    assert verdict.stall_score == 3.0

    # Two clicks in the same unresponsive zone must NOT wipe prior stall_score back to 0.
    for _ in range(2):
        progress.observe_click(
            parse_dsl_line("click 500 500"),
            frame_jpeg=frame,
            frame_w=640,
            frame_h=400,
            receipt="dispatched_no_visual_change",
            failed=False,
            after_jpeg=frame,
        )
        verdict = progress.evaluate_step(
            verbs=["click"],
            receipts=["click->dispatched_no_visual_change"],
            before_jpeg=frame,
            after_jpeg=frame,
            click_points=[(500, 500)],
            click_frame_size=(640, 400),
        )
    assert verdict.stall_reason == "same_zone_click"
    assert verdict.stall_score == 3.0

    # Continuing to hammer the same dead button past 12 hits eventually halts.
    halted = False
    for _ in range(15):
        progress.observe_click(
            parse_dsl_line("click 500 500"),
            frame_jpeg=frame,
            frame_w=640,
            frame_h=400,
            receipt="dispatched_no_visual_change",
            failed=False,
            after_jpeg=frame,
        )
        verdict = progress.evaluate_step(
            verbs=["click"],
            receipts=["click->dispatched_no_visual_change"],
            before_jpeg=frame,
            after_jpeg=frame,
            click_points=[(500, 500)],
            click_frame_size=(640, 400),
        )
        if verdict.should_halt:
            halted = True
            break
    assert halted and verdict.halt_reason == "same_zone_click"


def test_runtime_bare_skipped_roi_mutated_counts_as_replan_observe():
    progress = TaskProgress()
    verdict = progress.evaluate_step(verbs=["click"], receipts=["skipped_roi_mutated"])
    assert verdict.is_observe_only and verdict.stall_score == 0.0


def test_after_input_waits_for_meta_within_grace_when_client_clock_present():
    session = NS(frame_hold=lambda f: None)
    executor = NS(last_input_clock=(10.0, 5.0))
    # JPEG arrived 10 ms after ack, but meta (carrying `captured`) has not arrived yet -> reject!
    raced_jpeg = NS(seq=11, t=10.01, meta={})
    assert not _after_input(session, executor, raced_jpeg, 10)
    # Once meta arrives with pre-click captured -> still rejected.
    raced_jpeg.meta = {"meta_received": True, "captured": 4.9}
    assert not _after_input(session, executor, raced_jpeg, 10)
    # Post-click captured -> accepted.
    raced_jpeg.meta = {"meta_received": True, "captured": 5.1}
    assert _after_input(session, executor, raced_jpeg, 10)


def test_local_asr_interruption_timeout_does_not_deadlock_speech_ready(monkeypatch):
    from freefall.live import qwen_direct

    brain_host.as_brain_host(monkeypatch, "macos")

    class _HangingRecognizer:
        def __init__(self, _model):
            pass

        async def transcribe(self, _pcm, _rate):
            await asyncio.sleep(60)
            return "never"

    async def run():
        holder = []
        ws = _FakeMacWS(holder)
        s = _make_mac_session(ws)
        holder.append(s)
        agent = s.live = QwenDirectLiveAgent(s, adapter=_ScriptedAdapter([]), heartbeat_s=0.05, db_path=":memory:")
        monkeypatch.setattr(qwen_direct.local_speech, "LocalTranscription", _HangingRecognizer)

        orig_timeout = asyncio.timeout

        def _fast_timeout(delay):
            return orig_timeout(0.05 if delay == 5.0 else delay)

        monkeypatch.setattr(qwen_direct.asyncio, "timeout", _fast_timeout)
        agent._speech_ready.clear()
        agent._barge_recording = False
        payload = (bytes(640), 1, None, None, None, agent._capture_authority())
        task = asyncio.create_task(agent._check_interruption(payload))
        agent._speech_checks.append(task)
        try:
            await asyncio.wait_for(task, timeout=1.0)
            assert agent._speech_ready.is_set()
        finally:
            await agent.close()

    asyncio.run(run())


def test_fast_lane_unconfirmed_click_locks_normalized_key_across_resolutions(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        holder = []
        # Never resolve the command -> triggers no_ack -> unconfirmed lock.
        ws = _FakeMacWS(holder, on_command=lambda ws, s, c: s.resolve(c["cmd_id"], None))
        s = _make_mac_session(ws)
        s.displays = {1: {"id": 1, "origin": [0, 0], "width_pt": 640, "height_pt": 400, "scale": 1}}
        holder.append(s)
        s.pointer_trail.record_pointer(320.0, 200.0, ts=time.monotonic(), from_client_state=True)
        agent = s.live = QwenDirectLiveAgent(s, adapter=_ScriptedAdapter([]), heartbeat_s=0.05, db_path=":memory:")
        try:
            img1 = _jpeg(640, 400, (30, 30, 30))
            _push_frame(s, 1, 640, 400, img1)
            handled = await agent._try_local_fast_lane("点一下", text_input=True)
            assert handled is True
            # Switch resolution from 640x400 to 1280x800: pixel line changes to `click 640 400`,
            # but normalized key `norm:click:500,500` MUST still lock it!
            f2 = _push_frame(s, 2, 1280, 800, _jpeg(1280, 800, (50, 50, 50)))
            rcpt, ctrl = await agent._dispatch_dsl(parse_dsl_line("click 500 500"), f2, time.monotonic())
            assert (rcpt, ctrl) == ("effect_unknown", "failed")
        finally:
            await agent.close()

    asyncio.run(run())
