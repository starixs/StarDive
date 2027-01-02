"""Synthetic single-display turns through Session, QwenDuplex, LazyTransport and the real adapter."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from PIL import Image

from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import HEADER, Session
from freefall.stardive.adapters.qwen_realtime import QwenRealtimeAdapter
from test_qwen_live_text_input import _FakeWS, _jpeg

QUESTION = "请只读出屏幕里的项目编号，不要操作。"
ANSWER = "合成样例甲"
IMAGE = "input_image_buffer.append"
TEXT = "conversation.item.create"
GENERATE = "response.create"
FIRST = _jpeg(color=(178, 32, 39))
SECOND = _jpeg(color=(31, 59, 179))


def test_readonly_view_imports_before_realtime_adapter(tmp_path):
    # The session imports above would otherwise hide a circular import on first use.
    src = Path(__file__).resolve().parents[1] / "src"
    code = (
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from freefall.live.qwen_readonly import ReadonlyView, ViewUnavailable\n"
        "from freefall.stardive.adapters.qwen_realtime import QwenRealtimeAdapter\n"
    )
    env = {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    if "SYSTEMROOT" in os.environ:
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    subprocess.run([sys.executable, "-I", "-B", "-c", code, str(src)], cwd=tmp_path, env=env, check=True, timeout=20)


def _patch(box):
    with Image.open(io.BytesIO(FIRST)) as im:
        im.paste((255, 255, 255), box)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=80)
        return buf.getvalue()


class _Peer:
    def __init__(self):
        self.sent = []
        self.pending = asyncio.Queue()
        self.pending.put_nowait({"type": "session.created"})
        self.change = lambda event: None
        self.reply = f"done {ANSWER}\n"
        self.closed = False

    async def recv(self):
        event = await self.pending.get()
        self.change(event["type"])
        return json.dumps(event)

    async def send(self, raw):
        event = json.loads(raw)
        self.sent.append(event)
        self.change(event["type"])
        if event["type"] == "session.update":
            self.pending.put_nowait({"type": "session.updated", "session": event["session"]})
        elif event["type"] == GENERATE:
            if self.reply.startswith("inspect") and self.pending.empty():
                # Without the provider's item ID the adapter has no retained full-screen
                # context and intentionally downgrades a regional request to full screen.
                self.pending.put_nowait({"type": "input_audio_buffer.committed", "item_id": "first"})
            self.pending.put_nowait({"type": "response.text.delta", "delta": self.reply})
            self.pending.put_nowait({"type": "response.done", "response": {"status": "completed"}})

    async def close(self):
        self.closed = True

    def events(self, kind):
        return [event for event in self.sent if event["type"] == kind]

    def assert_image(self, expected):
        [event] = self.events(IMAGE)
        with Image.open(io.BytesIO(base64.b64decode(event["image"]))) as im:
            r, _, b = im.getpixel((im.width // 2, im.height // 2))
        assert (r > b) == (expected == FIRST)


class _Turn:
    def __init__(self, platform):
        self.client = _FakeWS([None])
        s = self.session = Session(Config(provider="fake", decider="local", stt="none"), self.client)
        s.owner = True
        s.platform = platform
        s.mode = "drive"
        s.modes.update({"drive", "background"})
        s.display = 1
        s.displays[1] = {"origin": [0.0, 0.0], "width_pt": 1280, "height_pt": 800}
        fixture = Path(__file__).resolve().parents[1] / "protocol/client-contract/client_state_cases.json"
        states = json.loads(fixture.read_text(encoding="utf-8"))["cases"]
        s.state = next(
            c["client_state"] for c in states if c["platform"] == platform and not c["expect_terminal_context"]
        )
        self.show(FIRST)
        self.peer = _Peer()
        self.opens = 0
        adapter = QwenRealtimeAdapter("offline", max_hot_ws_turns=4)

        async def dial():
            self.opens += 1
            self.peer.change("dial")
            return self.peer

        adapter._dial = dial
        self.agent = s._qwen_text_agent = QwenDirectLiveAgent(
            s, adapter=adapter, db_path=":memory:", speak=False, stream_audio_live=False
        )
        assert self.agent.duplex.native_stream

    def show(self, data):
        seq = self.session.ring.seq + 1
        self.session.media(HEADER.pack(1, float(seq), seq) + data)
        frame = self.session.ring.newest()
        meta = dict(seq=seq, display=1, scale=1.0, region=[0, 0, 1280, 800], captured=float(seq))
        self.session._apply_fullscreen_meta_fields(frame, meta)
        self.session._finish_fullscreen_meta(frame, meta)

    def change_at(self, stage, change):
        self.peer.change = lambda event: change() if event == stage else None

    async def run(self, question=QUESTION):
        await asyncio.wait_for(self.agent.run_text_once(question), 5)
        assert self.opens == 1 and self.peer.closed
        assert not any(m["type"] == "computer.commands" for m in self.client.messages)

    def says(self):
        return [m["data"]["text"] for m in self.client.messages if m["type"] in ("say", "live.transcript")]

    def assert_paused(self):
        assert not any(ANSWER in text for text in self.says())
        messages = self.says() + [m["data"]["message"] for m in self.client.messages if m["type"] == "error"]
        assert any("暂停" in text or "无法核实" in text or "已变化" in text for text in messages)
        assert not self.agent.context.dialogue_history
        assert not self.agent.context.history_frame_steps()
        assert not self.agent.context._window_turns
        assert not self.agent._last_reported_goal


@asynccontextmanager
async def _turn(platform="macos"):
    turn = _Turn(platform)
    try:
        yield turn
    finally:
        await turn.session.close()


@pytest.mark.parametrize(
    "stage", ["unchanged", "heartbeat", "clock", "dial", "session.updated", "input_audio_buffer.append"]
)
def test_readonly_wire_uses_one_current_view(stage):
    async def run():
        async with _turn() as t:
            if stage == "heartbeat":
                t.change_at(GENERATE, lambda: t.show(FIRST))
            elif stage == "clock":
                t.change_at(GENERATE, lambda: t.show(_patch((1230, 0, 1280, 24))))
            else:
                t.change_at(stage, lambda: t.show(SECOND))
            await t.run()
            changed = stage not in ("unchanged", "heartbeat", "clock")
            t.peer.assert_image(SECOND if changed else FIRST)
            assert len(t.peer.events(GENERATE)) == len(t.peer.events(TEXT)) == 1
            assert t.says() == [ANSWER]
            assert len(t.agent.context.dialogue_history) == 1
            [record] = t.agent.context._window_turns
            assert record.frame.seq == (2 if changed else 1)
            assert record.ts == record.frame.frame_ts
            if changed:
                assert record.ts == t.session.ring.newest().t
                header = f"seq={record.frame.seq} t={record.ts:.3f}s"
                assert header in record.user_text
                assert header in str(t.peer.events(TEXT))
                assert t.agent._uploaded_ws_frames[-1][1].seq == 2

    asyncio.run(run())


@pytest.mark.parametrize("stage", [IMAGE, TEXT, "input_audio_buffer.commit", GENERATE, "response.done"])
def test_readonly_change_after_first_content_stops_without_resending(stage):
    async def run():
        async with _turn() as t:
            t.change_at(stage, lambda: t.show(SECOND))
            await t.run()
            t.peer.assert_image(FIRST)
            assert len(t.peer.events(TEXT)) == int(stage != IMAGE)
            assert len(t.peer.events(GENERATE)) == int(stage in (GENERATE, "response.done"))
            t.assert_paused()

    asyncio.run(run())


@pytest.mark.parametrize("platform", ["macos", "windows"])
@pytest.mark.parametrize("change", ["focus", "bundle", "display", "owner", "hold", "takeover", "discard"])
def test_readonly_target_or_authority_change_before_content(platform, change):
    async def run():
        async with _turn(platform) as t:
            s = t.session

            def mutate():
                if change == "focus":
                    s.state["ax_focus"]["context"] = "Other page"
                elif change == "bundle":
                    s.state["frontmost_bundle"] = "other.app"
                elif change == "display":
                    s.display = 2
                elif change == "owner":
                    s.owner = False
                elif change == "hold":
                    s.note_frames_held("privacy")
                    s.note_frames_held(None)
                elif change == "takeover":
                    t.agent.record_takeover("input")
                elif change == "discard":
                    s.ring.newest().meta["discarded"] = True
                t.show(SECOND)

            t.change_at("dial", mutate)
            await t.run()
            assert not t.peer.events(IMAGE) and not t.peer.events(TEXT) and not t.peer.events(GENERATE)
            t.assert_paused()

    asyncio.run(run())


@pytest.mark.parametrize(
    "problem", ["missing_meta", "window", "capture", "other_display", "stale", "unstable", "lost_target"]
)
def test_readonly_uncertain_replacement_stays_local(problem):
    async def run():
        async with _turn() as t:

            def change():
                t.show(SECOND)
                latest = t.session.ring.newest()
                if problem == "missing_meta":
                    latest.meta.pop("meta_received")
                elif problem == "window":
                    latest.meta["windows"] = [2]
                elif problem == "capture":
                    latest.meta["region"] = [1, 0, 1280, 800]
                elif problem == "other_display":
                    latest.meta["display"] = 2
                elif problem == "stale":
                    latest.t -= 90
                elif problem == "unstable":
                    t.show(FIRST)
                elif problem == "lost_target":
                    t.session.state.clear()

            t.change_at("dial", change)
            await t.run()
            assert not t.peer.events(IMAGE) and not t.peer.events(TEXT) and not t.peer.events(GENERATE)
            t.assert_paused()

    asyncio.run(run())


def test_readonly_change_during_reprepare_aborts_once():
    async def run():
        async with _turn() as t:
            t.change_at("dial", lambda: t.show(SECOND))
            scaled = []
            vision = t.agent._run_vision

            async def instrument(func, *args, **kwargs):
                result = await vision(func, *args, **kwargs)
                if "seq" in kwargs:
                    scaled.append(kwargs["seq"])
                    if kwargs["seq"] == 2:
                        t.show(FIRST)
                return result

            t.agent._run_vision = instrument
            await t.run()
            assert scaled == [1, 2]
            assert not t.peer.events(IMAGE) and not t.peer.events(GENERATE)
            t.assert_paused()

    asyncio.run(run())


@pytest.mark.parametrize("answer", [f"answer {ANSWER}\n", f"ask {ANSWER}\n", ANSWER, f"note {ANSWER}\ndone {ANSWER}\n"])
def test_readonly_interior_repaint_before_completion_rejects_reply_and_notes(answer):
    async def run():
        async with _turn() as t:
            t.peer.reply = answer
            t.change_at("response.done", lambda: t.show(_patch((630, 390, 671, 430))))
            await t.run()
            assert len(t.peer.events(GENERATE)) == 1
            assert not t.agent.context._note_log_tail
            t.assert_paused()

    asyncio.run(run())


def test_readonly_partial_request_is_not_replayed_into_the_next_task():
    async def run():
        async with _turn() as t:
            t.change_at(IMAGE, lambda: t.show(SECOND))
            await t.run()
            t.assert_paused()
            t.peer = _Peer()
            t.opens = 0
            await t.run("只读当前页面上的代号，不要操作。")
            t.peer.assert_image(SECOND)
            assert len(t.peer.events(GENERATE)) == 1
            assert QUESTION not in str(t.peer.sent)
            assert t.says()[-1] == ANSWER
            assert len(t.agent.context.dialogue_history) == 1
            assert not t.agent.context.recall_frame(1)

    asyncio.run(run())


def test_readonly_aborted_reply_preserves_last_completed_question_and_history():
    async def run():
        async with _turn() as t:
            await t.run()
            ctx = t.agent.context
            [first] = ctx._window_turns
            [dialogue] = ctx.dialogue_history
            previous_goal = ctx.primary_goal
            t.peer = _Peer()
            t.opens = 0
            t.change_at(GENERATE, lambda: t.show(SECOND))
            await t.run("只读当前页面上的代号，不要操作。")
            assert t.says() == [ANSWER]
            assert ctx._window_turns == [first]
            assert ctx.dialogue_history == [dialogue]
            assert ctx.primary_goal is previous_goal
            assert ctx.recall_frame(first.step_id).jpeg == first.frame.jpeg
            assert not ctx.recall_frame(first.step_id + 1)

    asyncio.run(run())


@pytest.mark.parametrize("stage", [IMAGE, TEXT, "input_audio_buffer.commit", GENERATE, "response.done"])
def test_readonly_abandoned_turn_cannot_remove_a_successors_goal_or_ask(stage):
    async def run():
        async with _turn() as t:
            ctx = t.agent.context
            successor = []

            def replace_task():
                ctx.record_user_intent("another request", force_new_goal=True, persist=False)
                successor.append(ctx.start_turn(user_text="another request", frame=None))
                t.agent.adapter._active_voice_goal = "another request"
                t.agent._pending_ask_options = ["another option"]
                t.agent._awaiting_ask_reply = True
                t.show(SECOND)

            t.change_at(stage, replace_task)
            await t.run()
            assert ctx._window_turns == successor
            assert ctx.active_primary_goal_text == t.agent.adapter._active_voice_goal == "another request"
            assert t.agent._pending_ask_options == ["another option"]
            assert t.agent._awaiting_ask_reply
            assert not t.says()
            assert not any(m["type"] == "error" for m in t.client.messages)

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["dial", IMAGE, GENERATE])
def test_readonly_explicit_stop_sends_no_late_reply_or_error(stage):
    async def run():
        async with _turn() as t:
            t.change_at(stage, t.agent._cancel_event.set)
            await t.run()
            assert len(t.peer.events(IMAGE)) == int(stage != "dial")
            assert len(t.peer.events(GENERATE)) == int(stage == GENERATE)
            assert not t.says()
            assert not any(m["type"] == "error" for m in t.client.messages)
            assert not t.agent.context._window_turns
            assert not t.agent.context.dialogue_history
            assert not t.agent.context.active_primary_goal_text
            assert not t.agent._active_upload_frames

    asyncio.run(run())


def test_readonly_correctly_keeps_existing_slow_answer_outside_live_view():
    async def run():
        async with _turn() as t:

            async def local_slow(*args, **kwargs):
                return "synthetic long reply", "done"

            t.agent._try_slow_brain_qa = local_slow
            await t.agent.run_text_once(QUESTION)
            assert t.says() == ["synthetic long reply"]
            assert t.opens == 0
            assert t.agent.context.primary_goal.text == QUESTION
            assert t.agent.context.primary_goal.status == "done"

    asyncio.run(run())


@pytest.mark.parametrize("verb", ["click 500 500", "draw_circle 500 500 50", "inspect", "load_history 1"])
def test_readonly_new_source_cannot_reuse_or_dispatch_model_actions(verb):
    async def run():
        async with _turn() as t:
            t.change_at("dial", lambda: t.show(SECOND))
            t.peer.reply = f"{verb}\ndone {ANSWER}\n"
            await t.run()
            t.peer.assert_image(SECOND)
            assert len(t.peer.events(GENERATE)) == 1
            assert not any(m["type"] == "ink.draw" for m in t.client.messages)
            t.assert_paused()

    asyncio.run(run())


@pytest.mark.parametrize(
    "question", ["刚才的屏幕是什么意思？不要操作。", "请解释这个概念，不要操作。", "在页面里填写一个清单"]
)
def test_non_current_questions_and_action_turns_keep_original_selection(question):
    async def run():
        async with _turn() as t:
            t.change_at("dial", lambda: t.show(SECOND))
            await t.run(question)
            t.peer.assert_image(FIRST)
            assert len(t.peer.events(GENERATE)) == 1
            assert t.says() == [ANSWER]

    asyncio.run(run())


@pytest.mark.parametrize("reason", ["explicit_stop", "user_takeover"])
def test_readonly_real_session_stop_does_not_arm_a_followup_request(reason):
    async def run():
        async with _turn() as t:
            s = t.session
            spec = "qwen-direct:qwen3.8-omni-flash-realtime"
            s._qwen_text_scope = (spec, s.mode, s.voice_session_id, s.memory_on)
            started = asyncio.Event()
            receive = t.peer.recv

            async def response():
                if t.peer.events(GENERATE):
                    started.set()
                    await asyncio.Event().wait()
                return await receive()

            t.peer.recv = response
            job = await s.start_qwen_text(QUESTION, spec)
            await asyncio.wait_for(started.wait(), 5)
            await s.receive(
                json.dumps(
                    {
                        "type": "computer.input.nack",
                        "data": {"scope": "user-input", "reason": reason, "cmd_ids": []},
                    }
                )
            )
            assert job.done() and t.peer.closed
            assert s._resume_watchdog is None
            assert not t.agent.context._window_turns
            assert not t.agent.context.dialogue_history
            assert not t.says()
            assert not any(m["type"] == "error" for m in t.client.messages)
            assert len(t.peer.events(GENERATE)) == 1

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["dial", "response.done"])
@pytest.mark.parametrize(
    "change", ["lossless", "held", "same_frame_meta", "wrong_clock", "session", "new_confirmation"]
)
def test_readonly_incomplete_or_revoked_evidence_is_rechecked_at_both_ends(stage, change):
    async def run():
        async with _turn() as t:
            s = t.session

            def mutate():
                if change == "lossless":
                    t.show(_patch((640, 400, 645, 407)))
                    s.ring.newest().meta.update(diff_tiles=[(528, 35, 200, 5, 7)], tile_rgb_diff_ratio=0.0)
                elif change == "held":
                    s.note_frames_held("privacy")
                elif change == "same_frame_meta":
                    s.ring.newest().meta["region"][0] += 1
                elif change == "wrong_clock":
                    t.show(SECOND)
                    s.ring.newest().meta["captured"] = 0.5
                elif change == "session":
                    s.voice_session_id = "another-session"
                elif change == "new_confirmation":
                    s._pending_confirms["new"] = "different task"

            t.change_at(stage, mutate)
            await t.run()
            if change == "lossless" and stage == "dial":
                [record] = t.agent.context._window_turns
                assert record.frame.seq == 2 and t.says() == [ANSWER]
            else:
                assert len(t.peer.events(IMAGE)) == int(stage == "response.done")
                assert len(t.peer.events(GENERATE)) == int(stage == "response.done")
                t.assert_paused()

    asyncio.run(run())


def test_readonly_delivery_does_not_archive_after_target_changes_while_client_accepts_it():
    async def run():
        async with _turn() as t:
            send = t.client.send

            async def consume(message):
                await send(message)
                if json.loads(message)["type"] == "say":
                    t.show(SECOND)

            t.client.send = consume
            await t.run()
            # The reply was valid on delivery. The awaited send must not authorize a later archive.
            assert t.says() == [ANSWER]
            assert not any(m["type"] == "error" for m in t.client.messages)
            assert not t.agent.context.dialogue_history
            assert not t.agent.context._window_turns
            assert not t.agent.context.history_frame_steps()
            assert not t.agent.context._pending
            assert not t.agent.context.store.list_tasks(prefix=t.agent.context._prefix)

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["dial", GENERATE])
def test_unclassified_new_jpeg_is_never_treated_as_a_current_full_screen(stage):
    async def run():
        async with _turn() as t:
            t.session.capabilities.add("frame.inspect.region")

            def stage_jpeg():
                t.session.media(HEADER.pack(1, 2.0, 2) + SECOND)
                assert t.session.ring.newest().seq == 1
                assert 2 in t.session._pending_meta_frames

            t.change_at(stage, stage_jpeg)
            await t.run()
            assert len(t.peer.events(IMAGE)) == int(stage == GENERATE)
            assert len(t.peer.events(GENERATE)) == int(stage == GENERATE)
            t.assert_paused()

    asyncio.run(run())


@pytest.mark.parametrize("signal", [None, [], [0, 0, 1280, 800]])
@pytest.mark.parametrize("changed", [False, True])
def test_readonly_heartbeat_also_checks_pixels_instead_of_trusting_changed_rect(signal, changed):
    async def run():
        async with _turn() as t:

            def heartbeat():
                t.show(SECOND if changed else FIRST)
                if signal is not None:
                    t.session.ring.newest().meta["changed_rect"] = signal

            t.change_at(GENERATE, heartbeat)
            await t.run()
            if changed:
                t.assert_paused()
            else:
                assert t.says() == [ANSWER]
            t.peer.assert_image(FIRST)
            assert len(t.peer.events(GENERATE)) == 1

    asyncio.run(run())


_VIEW_FIXTURE = json.loads(
    (Path(__file__).resolve().parents[1] / "protocol/client-contract/readonly_view_cases.json").read_text("utf-8")
)


@pytest.mark.parametrize("platform", ["macos", "windows"])
@pytest.mark.parametrize("case", _VIEW_FIXTURE["cases"], ids=lambda case: case["id"])
def test_readonly_heartbeat_continuity(monkeypatch, platform, case):
    async def run():
        async with _turn(platform) as t:
            s = t.session
            start = s.ring.newest().t = 10.0
            now = start
            monkeypatch.setattr(s.clock, "now", lambda: now)

            def heartbeat():
                nonlocal now
                kind = case["id"]
                for second in range(1, case["heartbeats"] + 1):
                    now = start + second
                    t.show(SECOND if second == 2 and kind == "page_return" else FIRST)
                    if second == 2 and kind == "window_return":
                        s.ring.newest().meta["windows"] = [123]
                now = start + case["now_ms"] / 1000
                if kind in ("hold", "hold_clear"):
                    s.note_frames_held("secure")
                    if kind == "hold_clear":
                        s.note_frames_held(None)
                elif kind == "display":
                    s.display = 2

            t.change_at(GENERATE, heartbeat)
            await t.run()
            t.peer.assert_image(FIRST)
            assert len(t.peer.events(GENERATE)) == len(t.peer.events(TEXT)) == 1
            errors = [m["data"] for m in t.client.messages if m["type"] == "error"]
            if case["expect"] == "answer":
                assert not errors and t.says() == [ANSWER]
            else:
                assert errors == [_VIEW_FIXTURE["notices"][case["expect"]]]
                t.assert_paused()

    asyncio.run(run())


@pytest.mark.parametrize("problem", ["sequence", "arrival_gap", "arrival_nan", "capture_gap", "capture_nan"])
def test_readonly_rejects_discontinuous_heartbeats_with_same_pixels(monkeypatch, problem):
    async def run():
        async with _turn() as t:
            s = t.session
            now = s.ring.newest().t = 10.0
            monkeypatch.setattr(s.clock, "now", lambda: now)

            def heartbeat():
                nonlocal now
                now += 3 if problem == "arrival_gap" else 1
                t.show(FIRST)
                frame = s.ring.newest()
                if problem == "sequence":
                    frame.seq += 1
                elif problem == "capture_gap":
                    frame.meta.update(captured=4.0, client_ts=4.0)
                elif problem == "capture_nan":
                    frame.meta["captured"] = float("nan")
                elif problem == "arrival_nan":
                    frame.t = float("nan")
                    now += 1
                    t.show(FIRST)

            t.change_at(GENERATE, heartbeat)
            await t.run()
            t.assert_paused()

    asyncio.run(run())


def test_readonly_frontmost_change_and_return_between_frames():
    async def run():
        async with _turn() as t:
            send = t.peer.send

            async def switch(raw):
                await send(raw)
                if json.loads(raw)["type"] == GENERATE:
                    state = dict(t.session.state)
                    for new in (dict(state, frontmost_bundle="other.app"), state):
                        await t.session.receive(json.dumps({"type": "client.state", "data": new}))

            t.peer.send = switch
            await t.run()
            t.assert_paused()

    asyncio.run(run())


@pytest.mark.parametrize("end", ["success", "change", "cancel", "supersede"])
def test_readonly_retry_archive_belongs_to_one_request(end):
    async def run():
        async with _turn() as t:
            await t.run()
            ctx = t.agent.context
            await ctx.writes.join()
            [prior] = ctx._window_turns
            previous_goal = ctx.primary_goal
            t.peer = _Peer()
            t.opens = 0
            t.agent.max_steps = 3
            successor = []
            entered = asyncio.Event()
            send = t.peer.send

            async def retry(raw):
                if json.loads(raw)["type"] == GENERATE:
                    if not t.peer.events(GENERATE):
                        t.peer.reply = ""
                    else:
                        t.peer.reply = f"done {ANSWER}\n"
                        if end == "change":
                            t.show(SECOND)
                        elif end == "cancel":
                            entered.set()
                            await asyncio.Event().wait()
                        elif end == "supersede":
                            ctx.record_user_intent("new task", force_new_goal=True, persist=False)
                            successor.append(ctx.start_turn(user_text="new task", frame=None))
                            t.agent._pending_ask_options = ["new option"]
                            t.agent.adapter._active_voice_goal = "new task"
                await send(raw)

            t.peer.send = retry
            question = "只读当前页面上的代号，不要操作。"
            if end == "cancel":
                task = asyncio.create_task(t.agent.run_text_once(question))
                await asyncio.wait_for(entered.wait(), 5)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 5)
                assert t.peer.closed
            else:
                await t.run(question)
                assert len(t.peer.events(GENERATE)) == 2
            await ctx.writes.join()
            assert ctx.recall_frame(prior.step_id).jpeg == prior.frame.jpeg
            assert not ctx._pending
            if end == "success":
                assert len(ctx._window_turns) == 3 and len(ctx.dialogue_history) == 2
                assert ctx.history_frame_steps() == [1, 2, 3]
                assert t.says() == [ANSWER, ANSWER]
            else:
                assert ctx._window_turns == [prior, *successor]
                assert ctx.history_frame_steps() == [prior.step_id]
                assert ctx.recall_frame(2) is None and ctx.recall_frame(3) is None
                assert len(ctx.dialogue_history) == 1 and t.says() == [ANSWER]
                if successor:
                    assert ctx.active_primary_goal_text == t.agent.adapter._active_voice_goal == "new task"
                    assert t.agent._pending_ask_options == ["new option"]
                else:
                    assert ctx.primary_goal is previous_goal
                assert sum(m["type"] == "error" for m in t.client.messages) == int(end == "change")
            assert not any(m["type"] == "computer.commands" for m in t.client.messages)

    asyncio.run(run())


@pytest.mark.parametrize("question", [QUESTION, "只读核对屏幕上的删除提示，不要操作。", "请删除合成清单。"])
def test_text_question_never_pins_an_unverified_or_sensitive_goal(question):
    async def run():
        async with _turn() as t:
            adapter = t.agent.adapter
            adapter._active_voice_goal = adapter._pinned_voice_transcript = "previous task"
            adapter._pinned_voice_pcm = b"old audio"
            seen = []
            t.peer.change = lambda _: seen.append(
                (adapter._active_voice_goal, adapter._pinned_voice_transcript, adapter._pinned_voice_pcm)
            )
            await t.run(question)
            assert seen and all(row == ("", "", b"") for row in seen)
            texts = json.dumps(t.peer.events(TEXT), ensure_ascii=False)
            assert question in texts and "previous task" not in texts
            assert "[Active " not in texts
            assert len(t.peer.events(GENERATE)) == 1

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["dial", "input_audio_buffer.append"])
@pytest.mark.parametrize("change", ["none", "replace", "return"])
def test_readonly_long_setup_uses_only_one_verified_snapshot(monkeypatch, stage, change):
    async def run():
        async with _turn() as t:
            s = t.session
            now = s.ring.newest().t = 10.0
            monkeypatch.setattr(s.clock, "now", lambda: now)
            snapshots = []
            from freefall.live.qwen_readonly import ReadonlyView

            prepare = ReadonlyView.prepare

            async def capture(view, text):
                result = await prepare(view, text)
                snapshots.append((view.source.seq, view.snapshot.seq, view.snapshot.t))
                return result

            monkeypatch.setattr(ReadonlyView, "prepare", capture)

            def setup(event):
                nonlocal now
                if event == stage:
                    for tick in range(1, 11):
                        now += 1
                        t.show(SECOND if change == "replace" or (change == "return" and tick == 1) else FIRST)

            t.peer.change = setup
            await t.run()
            if change == "return":
                assert not t.peer.events(IMAGE) and not t.peer.events(GENERATE)
                t.assert_paused()
            else:
                t.peer.assert_image(SECOND if change == "replace" else FIRST)
                assert snapshots == ([(11, 11, 20.0)] if change == "replace" else [(1, 1, 10.0)])
                assert t.says() == [ANSWER] and len(t.peer.events(GENERATE)) == 1
            assert getattr(t.agent, "_readonly_view", None) is None

    asyncio.run(run())


@pytest.mark.parametrize("replace", [False, True])
def test_readonly_expired_socket_cleanup_does_not_close_a_replacement(replace):
    async def run():
        async with _turn() as t:
            adapter = t.agent.adapter
            successor = _Peer()
            send = t.client.send
            close = t.peer.close
            closed = 0
            states = []

            async def count_close():
                nonlocal closed
                closed += 1
                await close()

            async def report(raw):
                if json.loads(raw)["type"] == "error":
                    states.append((t.peer.closed, adapter._ws is None))
                    if replace:
                        adapter._ws = successor
                        adapter._active_voice_goal = "next request"
                await send(raw)

            t.peer.close = count_close
            t.client.send = report
            t.change_at("response.done", lambda: t.show(SECOND))
            await t.run()
            assert states == [(True, True)] and closed == 1
            if replace:
                assert adapter._ws is successor and not successor.closed
                assert adapter._active_voice_goal == "next request"
            else:
                assert adapter._ws is None and not adapter._recovery_allowed
            t.assert_paused()

    asyncio.run(run())


@pytest.mark.parametrize("valid", [False, True])
def test_readonly_retry_notes_follow_the_answer(valid):
    async def run():
        async with _turn() as t:
            ctx = t.agent.context
            t.agent.max_steps = 3
            send = t.peer.send

            async def retry(raw):
                if json.loads(raw)["type"] == GENERATE:
                    if not t.peer.events(GENERATE):
                        t.peer.reply = "note synthetic draft\ninspect\n"
                    else:
                        if not valid:
                            t.show(SECOND)
                        t.peer.reply = f"done {ANSWER}\n"
                await send(raw)

            t.peer.send = retry
            await t.run()
            await ctx.writes.join()
            assert len(t.peer.events(GENERATE)) == 2
            notes = ctx.store.read_file(ctx._prefix + "vfs/notes.md") or ""
            if valid:
                assert t.says() == [ANSWER]
                assert len(ctx._note_log_tail) == 1
                assert "[step 1] synthetic draft" in notes and "[step 1] synthetic draft" in ctx._live_notes
            else:
                t.assert_paused()
                assert not ctx._note_log_tail and not ctx._live_notes and not notes

    asyncio.run(run())


@pytest.mark.parametrize("replacement", ["agent", "turn", "session", "scope_owner"])
def test_readonly_expiry_before_delivery_has_a_single_request_owner(replacement):
    async def run():
        async with _turn() as t:
            following = asyncio.create_task(asyncio.Event().wait())
            a = t.agent
            s = t.session

            def change():
                if replacement == "agent":
                    s._qwen_text_agent = None
                elif replacement == "turn":
                    a._active_turn = following
                elif replacement == "scope_owner":
                    s.owner = False
                else:
                    s.voice_session_id = "new-scope"

            t.change_at("dial", change)
            try:
                job = asyncio.create_task(a.run_text_once(QUESTION))
                result = (await asyncio.gather(job, return_exceptions=True))[0]
                errors = [m["data"]["message"] for m in t.client.messages if m["type"] == "error"]
                if replacement in ("agent", "turn"):
                    assert isinstance(result, asyncio.CancelledError)
                    assert not errors and not t.says()
                else:
                    assert result is None and len(errors) == 1
                    assert "共享范围" in errors[0]
                assert not t.peer.events(IMAGE) and not t.peer.events(GENERATE)
                assert not any(m["type"] == "computer.commands" for m in t.client.messages)
                if replacement == "turn":
                    assert a._active_turn is following and not following.done()
            finally:
                following.cancel()
                await asyncio.gather(following, return_exceptions=True)
                if a._active_turn is following:
                    a._active_turn = None
                s._qwen_text_agent = a
                s.owner = True

    asyncio.run(run())


@pytest.mark.parametrize("platform", ["macos", "windows"])
@pytest.mark.parametrize("mode", ["full", "crop", "legacy"])
@pytest.mark.parametrize("change", ["steady", "heartbeat", "page", "gap", "old_capture", "wrong_image"])
def test_native_readonly_inspect_keeps_fullscreen_evidence(platform, mode, change):
    async def run():
        async with _turn(platform) as t:
            s = t.session
            s.capabilities.update({"frame.inspect", "frame.inspect.region"})
            if mode != "legacy":
                s.capabilities.add("frame.inspect.id")
            s.displays[1].update(width_pt=2560, height_pt=1600, scale=1.0)
            first = s.ring.newest()
            first.meta.pop("region")
            t.agent.max_steps = 3
            send = t.client.send
            traces = []
            t.agent._emit_diag_trace = lambda **fields: traces.append(fields)
            t.peer.reply = "inspect\n" if mode == "full" else "inspect 500 500\n"

            async def frame(seq, data, **fields):
                s.media(HEADER.pack(1, float(seq), seq) + data)
                meta = dict(seq=seq, display=1, scale=1.0, captured=float(seq)) | fields
                await s.receive(json.dumps({"type": "media.frame.meta", "data": meta}))

            async def respond(raw):
                await send(raw)
                event = json.loads(raw)
                if event["type"] != "frame.request":
                    return
                data = event["data"]
                assert data == _VIEW_FIXTURE["inspect_requests"][mode]
                t.peer.reply = f"done {ANSWER}\n"
                meta = {}
                if mode != "full":
                    meta["crop_region"] = data["region"]
                    if mode == "crop":
                        meta["inspect_id"] = data["inspect_id"]
                if change == "old_capture":
                    meta["captured"] = 0.5
                color = (31, 59, 179) if change == "wrong_image" else (178, 32, 39)
                width, height = (2048, 1280) if mode == "full" else (1280, 800)
                await frame(2, _jpeg(width, height, color), **meta)
                if change in ("page", "heartbeat", "gap"):
                    await frame(4 if change == "gap" else 3, SECOND if change == "page" else FIRST)

            t.client.send = respond
            await t.run()
            assert len([m for m in t.client.messages if m["type"] == "frame.request"]) == 1
            if change in ("steady", "heartbeat"):
                assert t.says() == [ANSWER]
                assert len(t.peer.events(IMAGE)) == len(t.peer.events(GENERATE)) == 2
                assert [record.frame.seq for record in t.agent.context._window_turns] == [1, 2]
                assert t.agent._uploaded_ws_frames[-1][1].seq == 2
                assert not any(m["type"] == "error" for m in t.client.messages)
            else:
                t.assert_paused()
                assert [e["err"] for e in traces if e["ev"] == "step" and e["idx"] == 1] == ["stale_view"]
                assert len(t.peer.events(IMAGE)) == len(t.peer.events(GENERATE)) == 1
                assert [m["data"] for m in t.client.messages if m["type"] == "error"] == [
                    _VIEW_FIXTURE["notices"]["stale_view"]
                ]

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["session.updated", "response.done"])
def test_readonly_held_during_handshake_or_answer_has_terminal_notice_and_step(stage):
    async def run():
        async with _turn() as t:
            traces = []
            t.agent._emit_diag_trace = lambda **fields: traces.append(fields)
            t.change_at(stage, lambda: t.session.note_frames_held("privacy"))
            await t.run()
            assert not t.says()
            assert [m["data"] for m in t.client.messages if m["type"] == "error"] == [
                _VIEW_FIXTURE["notices"]["frame_held"]
            ]
            assert [e.get("err") for e in traces if e["ev"] == "step"] == ["frame_held"]
            t.assert_paused()

    asyncio.run(run())


@pytest.mark.parametrize("platform", ["macos", "windows"])
@pytest.mark.parametrize("problem", ["none", "other_id", "other_box", "swapped", "missing_display", "late_meta"])
def test_readonly_window_snap_after_aligned_cruise_and_full_inspect(platform, problem):
    from PIL import ImageDraw

    from freefall.stardive.vision import compute_tile_dimensions

    def encode(image, quality):
        stream = io.BytesIO()
        image.save(stream, "JPEG", quality=quality)
        return stream.getvalue()

    # A 2560x1600 shared display. The client may expand or shift the requested
    # crop to frame the actual window and encode that portion at a higher quality.
    desktop = Image.new("RGB", (2560, 1600), "#d5dfec")
    draw = ImageDraw.Draw(desktop)
    draw.rectangle((448, 272, 1983, 1231), fill="#ffffff")
    draw.rectangle((448, 272, 759, 1231), fill="#283755")
    for row in range(10):
        y = 300 + row * 84
        draw.rectangle((820, y, 1940, y + 72), fill="#e2e7ed" if row % 2 else "#f4f6fa")
        draw.text((844, y + 24), f"Test item {row + 1:03d} / offline workspace", fill="#374553", font_size=24)
    crop = desktop.crop((448, 272, 1984, 1232))
    cruise = encode(desktop.resize(compute_tile_dimensions(*desktop.size)[:2]), 70)
    full = encode(desktop.resize((2048, 1280)), 90)
    snap = encode(crop, 90)

    async def run():
        async with _turn(platform) as t:
            s = t.session
            s.capabilities.update({"frame.inspect", "frame.inspect.region", "frame.inspect.id"})
            if platform == "macos":
                s.displays[1].update(width_pt=1280, height_pt=800, scale=2.0)
            else:
                s.displays[1].update(width_pt=2560, height_pt=1600, scale=1.0)
            t.agent.max_steps = 4
            send = t.client.send
            t.peer.reply = "inspect\n"

            async def meta(seq, **fields):
                data = dict(seq=seq, display=1, scale=s.displays[1]["scale"], captured=float(seq)) | fields
                if problem == "missing_display" and seq == 4:
                    del data["display"]
                await s.receive(json.dumps({"type": "media.frame.meta", "data": data}))

            def jpeg(seq, data):
                s.media(HEADER.pack(1, float(seq), seq) + data)

            async def respond(raw):
                await send(raw)
                event = json.loads(raw)
                if event["type"] != "frame.request":
                    return
                data = event["data"]
                if "region" not in data:
                    assert data == _VIEW_FIXTURE["inspect_requests"]["full"]
                    t.peer.reply = "inspect 500 500\n"
                    jpeg(3, full)
                    await meta(3)
                    return
                assert data == _VIEW_FIXTURE["inspect_requests"]["crop"]
                t.peer.reply = f"done {ANSWER}\n"
                region = [175, 170, 600, 600] if problem != "other_box" else [0, 0, 175, 170]
                jpeg(4, snap)
                if problem == "swapped":
                    jpeg(5, cruise)
                    await meta(5)
                await meta(4, inspect_id=2 if problem == "other_id" else 1, crop_region=region)
                if problem != "swapped":
                    jpeg(5, cruise)
                    await meta(5)
                if problem == "late_meta":
                    await meta(4, inspect_id=2, crop_region=region)

            jpeg(2, cruise)
            await meta(2)
            t.client.send = respond
            await t.run()
            requests = [m["data"] for m in t.client.messages if m["type"] == "frame.request"]
            assert len(requests) == 2
            if problem == "none":
                assert t.says() == [ANSWER]
                assert len(t.peer.events(IMAGE)) == 3
                records = t.agent.context._window_turns
                assert [rec.frame.seq for rec in records] == [2, 3, 4]
                assert records[-1].frame.crop_region == (175, 170, 600, 600)
                assert [f.seq for _, f in t.agent._uploaded_ws_frames] == [2, 3, 4]
            else:
                t.assert_paused()
                assert len(t.peer.events(IMAGE)) == 2

    asyncio.run(run())


@pytest.mark.parametrize(
    "size,buffer,crop,expected",
    [
        # Fractional physical dimensions are rounded before aligning the crop.
        ((1691 * 1.5, 1067 * 1.5), (2537, 1601), (0, 0, 1269, 801), [(1269, 801)]),
        ((3840.0, 2160.0), (3840, 2160), (619, 353, 2619, 1528), [(2048, 1194), (2048, 1195)]),
        ((10240.0, 5760.0), (8192, 4608), (6272, 3528, 1920, 1080), [(1920, 1080)]),
    ],
)
def test_readonly_native_crop_uses_actual_pixel_buffer_and_client_fit(size, buffer, crop, expected):
    from freefall.live.qwen_readonly import _matches_native_crop

    bounds = [v * 1000 / dimension for v, dimension in zip(crop, buffer * 2)]
    for dimensions in expected:
        assert _matches_native_crop(size, bounds, dimensions)
    w, h = expected[0]
    assert not _matches_native_crop(size, bounds, (w // 2, h // 2))
    assert not _matches_native_crop(size, bounds, (w, h + 2))
