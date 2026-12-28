"""End-to-end offline regression tests for StarDive CUA causal alignment and deadlock fixes."""

import asyncio
import time
from types import SimpleNamespace as NS


import brain_host
from freefall.commands import parse_line
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.dispatch import WireSink, _after_input, _local_review, _wait_after_input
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
        def on_cmd(ws, session, cmd):
            at = session.clock.now()
            session.resolve(cmd["cmd_id"], {"ok": True, "at": at, "observed": {"via": "hid-events"}})
            # Deliver a late in-flight frame captured BEFORE the click (`captured < at`).
            f_old = _push_frame(session, 2, 640, 400, pre_click_inflight, ts=at + 0.02)
            f_old.meta["captured"] = max(0.0, at - 0.08)
            session.ring.notify()

        holder = []
        ws = _FakeMacWS(holder, on_command=on_cmd)
        s = _make_mac_session(ws)
        holder.append(s)
        agent = s.live = QwenDirectLiveAgent(s, adapter=_ScriptedAdapter([]), heartbeat_s=0.05, db_path=":memory:")
        try:
            raw = _push_frame(s, 1, 640, 400, base, ts=0.1)
            barrier = PostActionBarrier()
            rcpt, ctrl = await agent._dispatch_dsl(
                parse_dsl_line("click 500 500"), raw, time.monotonic(), barrier=barrier
            )
            assert (rcpt, ctrl) == ("dispatched_no_visual_change", "observe")

            # Push seq=3 deterministically only after _get_latest_frame enters ring.wait_for.
            entered_wait = asyncio.Event()
            orig_wait_for = s.ring.wait_for

            async def spy_wait_for(predicate, timeout, poll=None):
                entered_wait.set()
                return await orig_wait_for(predicate, timeout, poll=poll)

            s.ring.wait_for = spy_wait_for
            get_task = asyncio.create_task(agent._get_latest_frame(timeout_s=0.5, barrier=barrier))
            await asyncio.wait_for(entered_wait.wait(), timeout=0.5)
            post_ts = max(s.clock.now(), barrier.anchor.client_at or 0.0) + 0.05
            _push_frame(s, 3, 640, 400, post_click_real, ts=post_ts)

            next_frame = await asyncio.wait_for(get_task, timeout=0.5)
            assert next_frame is not None and next_frame.seq == 3
            assert barrier.step_tag(next_frame) == "seq=3 post_action=proven"
        finally:
            await agent.close()

    asyncio.run(run())


def test_get_latest_frame_returns_newest_post_action_frame_not_older_seq(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        holder = []
        ws = _FakeMacWS(holder)
        s = _make_mac_session(ws)
        holder.append(s)
        agent = s.live = QwenDirectLiveAgent(s, adapter=_ScriptedAdapter([]), heartbeat_s=0.2, db_path=":memory:")
        try:
            _push_frame(s, 1, 640, 400, _jpeg(640, 400, (10, 10, 10)), ts=1.0)
            barrier = PostActionBarrier()
            barrier.record_dispatched(source_seq=1, acknowledged_at=1.5, client_at=1.5)
            # Both seq=2 and seq=3 are proven post-action; seq=4 arrived as JPEG without meta yet.
            _push_frame(s, 2, 640, 400, _jpeg(640, 400, (60, 60, 60)), ts=1.6)
            _push_frame(s, 3, 640, 400, _jpeg(640, 400, (120, 120, 120)), ts=1.8)
            f4 = _push_frame(s, 4, 640, 400, _jpeg(640, 400, (180, 180, 180)), ts=1.9)
            f4.meta.clear()

            chosen = await agent._get_latest_frame(timeout_s=0.3, barrier=barrier)
            assert chosen is not None and chosen.seq == 3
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
            barrier.record_dispatched(source_seq=0, acknowledged_at=2.0, client_at=2.3)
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
    clock_now = [10.02]
    session = NS(frame_hold=lambda f: None, clock=NS(now=lambda: clock_now[0]))
    executor = NS(last_input_clock=(10.0, 5.0))
    # JPEG arrived 10 ms after ack, meta not received yet -> rejected within per-frame grace.
    raced_jpeg = NS(seq=11, t=10.01, meta={})
    assert not _after_input(session, executor, raced_jpeg, 10)
    # A JPEG arriving 60 ms after ack ALSO waits within its own per-frame grace window.
    clock_now[0] = 10.07
    late_jpeg = NS(seq=12, t=10.06, meta={})
    assert not _after_input(session, executor, late_jpeg, 10)
    # Once per-frame grace elapses with no meta (legacy no-meta client), it unblocks.
    clock_now[0] = 10.12
    assert _after_input(session, executor, raced_jpeg, 10)
    # If meta arrives with pre-click captured -> rejected.
    late_jpeg.meta = {"meta_received": True, "captured": 4.9}
    assert not _after_input(session, executor, late_jpeg, 10)
    # Post-click captured -> accepted.
    late_jpeg.meta = {"meta_received": True, "captured": 5.1}
    assert _after_input(session, executor, late_jpeg, 10)


def test_wait_after_input_uses_per_frame_grace_for_late_and_no_meta_frames():
    from freefall.capture.ring import FrameRing

    async def run():
        ring = FrameRing(10)
        session = NS(ring=ring, frame_hold=lambda f: None)
        executor = NS(last_input_clock=(10.0, 5.0))

        # 1) Legacy client sends JPEG at ack+10ms with no meta -> unblocks after META_GRACE_S (~50ms).
        f1 = Frame(jpeg=b"a", width=10, height=10, t=10.01, seq=0, meta={})
        ring.push(f1)
        got = await _wait_after_input(session, executor, 0, 0.3)
        assert got is not None and got.seq == f1.seq

        # 2) JPEG arriving at ack+60ms still waits for meta; pre-action captured arriving inside grace rejects it.
        f2 = Frame(jpeg=b"b", width=10, height=10, t=10.06, seq=0, meta={})
        ring.push(f2)
        loop = asyncio.get_running_loop()
        loop.call_later(0.015, lambda: (f2.meta.update(meta_received=True, captured=4.9), ring.notify()))
        got2 = await _wait_after_input(session, executor, f1.seq, 0.12)
        assert got2 is None

    asyncio.run(run())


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


def test_fast_lane_cancelled_during_ack_still_locks_replay_state(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        holder = []
        ws = _FakeMacWS(holder)
        s = _make_mac_session(ws)
        s.displays = {1: {"id": 1, "origin": [0, 0], "width_pt": 640, "height_pt": 400, "scale": 1}}
        holder.append(s)
        s.pointer_trail.record_pointer(320.0, 200.0, ts=time.monotonic(), from_client_state=True)
        agent = s.live = QwenDirectLiveAgent(s, adapter=_ScriptedAdapter([]), heartbeat_s=0.05, db_path=":memory:")

        async def cancel_after_send(lines, *, step=None, **kwargs):
            step.sent = True
            raise asyncio.CancelledError()

        s.live_act = cancel_after_send
        try:
            _push_frame(s, 1, 640, 400, _jpeg(640, 400, (30, 30, 30)))
            try:
                await agent._try_local_fast_lane("点一下", text_input=True)
            except asyncio.CancelledError:
                pass
            assert agent._replay_lock.is_locked("click 320 200", "norm:click:500,500")
            f2 = _push_frame(s, 2, 1280, 800, _jpeg(1280, 800, (60, 60, 60)))
            rcpt, ctrl = await agent._dispatch_dsl(parse_dsl_line("click 500 500"), f2, time.monotonic())
            assert (rcpt, ctrl) == ("effect_unknown", "failed")
        finally:
            await agent.close()

    asyncio.run(run())


def test_fast_lane_unconfirmed_scroll_locks_normalized_key_across_resolutions(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        holder = []
        ws = _FakeMacWS(holder, on_command=lambda ws, s, c: s.resolve(c["cmd_id"], None))
        s = _make_mac_session(ws)
        s.displays = {1: {"id": 1, "origin": [0, 0], "width_pt": 640, "height_pt": 400, "scale": 1}}
        holder.append(s)
        agent = s.live = QwenDirectLiveAgent(s, adapter=_ScriptedAdapter([]), heartbeat_s=0.05, db_path=":memory:")
        try:
            _push_frame(s, 1, 640, 400, _jpeg(640, 400, (30, 30, 30)))
            handled = await agent._try_local_fast_lane("scroll down", text_input=True)
            assert handled is True
            assert len(ws.commands) == 1
            parts = ws.commands[0]["line"].split()
            dx, dy = int(parts[3]), int(parts[4])
            f2 = _push_frame(s, 2, 1280, 800, _jpeg(1280, 800, (50, 50, 50)))
            rcpt, ctrl = await agent._dispatch_dsl(parse_dsl_line(f"scroll 500 500 {dx} {dy}"), f2, time.monotonic())
            assert (rcpt, ctrl) == ("effect_unknown", "failed")
        finally:
            await agent.close()

    asyncio.run(run())


def test_same_zone_click_with_background_animation_does_not_subtract_prior_stall_score():
    progress = TaskProgress(stall_limit=5.0)
    frame_a = _jpeg(640, 400, (40, 40, 40))
    frame_b = _jpeg(640, 400, (120, 120, 120))
    # Two prior no-progress waits accumulate 2.0 stall_score.
    for _ in range(2):
        verdict = progress.evaluate_step(verbs=["wait"], receipts=["wait->ok"], before_jpeg=frame_a, after_jpeg=frame_a)
    assert verdict.stall_score == 2.0

    # Hit #1 encounters background animation (coarse changed + dispatched_no_visual_change) -> adds 0.0.
    progress.observe_click(
        parse_dsl_line("click 500 500"),
        frame_jpeg=frame_a,
        frame_w=640,
        frame_h=400,
        receipt="dispatched_no_visual_change",
        failed=False,
        after_jpeg=frame_a,
    )
    verdict1 = progress.evaluate_step(
        verbs=["click"],
        receipts=["click->dispatched_no_visual_change"],
        before_jpeg=frame_a,
        after_jpeg=frame_b,
        click_points=[(500, 500)],
        click_frame_size=(640, 400),
    )
    assert verdict1.stall_score == 2.0

    # Hit #2 enters same_zone_click -> must NOT subtract 1.0 that hit #1 never charged!
    progress.observe_click(
        parse_dsl_line("click 500 500"),
        frame_jpeg=frame_a,
        frame_w=640,
        frame_h=400,
        receipt="dispatched_no_visual_change",
        failed=False,
        after_jpeg=frame_a,
    )
    verdict2 = progress.evaluate_step(
        verbs=["click"],
        receipts=["click->dispatched_no_visual_change"],
        before_jpeg=frame_a,
        after_jpeg=frame_a,
        click_points=[(500, 500)],
        click_frame_size=(640, 400),
    )
    assert verdict2.stall_reason == "same_zone_click"
    assert verdict2.stall_score == 2.0


def test_wire_sink_and_local_review_pass_tiered_ack_timeouts(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        holder = []
        ws = _FakeMacWS(holder)
        s = _make_mac_session(ws)
        holder.append(s)
        frame = _push_frame(s, 1, 640, 400, _jpeg(640, 400, (30, 30, 30)))

        recorded: list[tuple[str, float, list[dict]]] = []

        async def fake_request(req_id, event_type, timeout, **data):
            recorded.append((event_type, timeout, data.get("cmds", [])))
            if event_type == "confirm.request":
                return True
            return None

        s.request = fake_request
        for idx, (line, expected_timeout) in enumerate(
            [("click 320 200", 8.0), ('open "Safari"', 15.0), ("wait 10000", 15.0)],
            start=1,
        ):
            # Independent requests: a missing click receipt seals its own run.
            sink = WireSink(s)
            recorded.clear()
            s.cmd_id = f"c_{idx}"
            cmd = parse_line(line, width=640, height=400)
            res = await sink.execute(cmd, frame)
            assert res.error is not None
            assert len(recorded) == 1
            assert recorded[0][0] == "computer.commands"
            assert recorded[0][1] == expected_timeout

        # _local_review retry uses tiered timeout for the retried verb too.
        recorded.clear()
        s.platform = "windows"
        s.owner_proof = True
        s.capabilities.add("input.local_confirm")
        s.cmd_id = "c_1"
        reply = {
            "ok": False,
            "error": "local_ax_guard_confirm",
            "observed": {
                "via": "none",
                "posted": "0",
                "confirm_token": "a" * 64,
                "confirm_summary": "确认点击？",
            },
        }
        item = {"cmd_id": "c_1", "line": "click 320 200", "seq": 1, "frame_seq": 1, "confirm_handoff": True}
        await _local_review(s, item, reply, frame, None, lambda: False)
        cmd_calls = [r for r in recorded if r[0] == "computer.commands"]
        assert len(cmd_calls) == 1
        assert cmd_calls[0][1] == 8.0

    asyncio.run(run())


def test_late_focus_loss_during_working_label_returns_target_not_frontmost(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        holder = []
        ws = _FakeMacWS(holder)
        s = _make_mac_session(ws)
        s.state.update(frontmost_app="Safari", frontmost_bundle="com.apple.Safari")
        holder.append(s)
        agent = s.live = QwenDirectLiveAgent(s, adapter=_ScriptedAdapter([]), heartbeat_s=0.05, db_path=":memory:")
        agent._opened = ("Safari", "com.apple.Safari")

        orig_label = s.label

        async def steal_focus_on_working(label, *args, **kwargs):
            await orig_label(label, *args, **kwargs)
            if label == "Working":
                s.state.update(frontmost_app="Finder", frontmost_bundle="com.apple.finder")

        s.label = steal_focus_on_working
        try:
            f1 = _push_frame(s, 1, 640, 400, _jpeg(640, 400, (30, 30, 30)))
            rcpt, ctrl = await agent._dispatch_dsl(parse_dsl_line("click 500 500"), f1, time.monotonic())
            assert (rcpt, ctrl) == ("target_not_frontmost", "observe")
            assert ws.commands == []
        finally:
            await agent.close()

    asyncio.run(run())
