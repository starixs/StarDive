"""A disambiguation choice identifies a target. Only a separate confirmation can authorize it."""

import asyncio
import json
import time
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest

import brain_host
from freefall.live.qwen_direct import QwenDirectLiveAgent
from test_stardive_gate_convergence import _FakeMacWS, _jpeg, _make_mac_session, _push_frame, _ScriptedAdapter

_FIXTURE = Path(__file__).resolve().parents[1] / "protocol/client-contract/ax_guard_cases.json"
_CASES = [c for c in json.loads(_FIXTURE.read_text(encoding="utf-8"))["cases"] if "clarification" in c]
_ASK = "ask 哪个项目？ | 甲组 | 乙组"
_DELETE = "帮我删掉旧草稿"
_CLICK = "click 500 500"
_READ = "只看不动，解释这个页面"


@asynccontextmanager
async def _session(monkeypatch, replies, *, platform="macos", muted=False, review=False, db=":memory:"):
    brain_host.as_brain_host(monkeypatch, platform)
    holder = []

    def receive(ws, session, cmd):
        if review and not cmd.get("confirm_token"):
            observed = {"via": "none", "posted": "0", "confirm_token": "once", "confirm_summary": "确认删除？"}
            session.resolve(cmd["cmd_id"], {"ok": False, "error": "local_ax_guard_confirm", "observed": observed})
            return
        session.resolve(cmd["cmd_id"], {"ok": True, "at": session.clock.now(), "observed": {"via": "hid-events"}})
        ws.seq += 1
        _push_frame(session, ws.seq, 640, 400, _jpeg(640, 400, (ws.seq * 10, 90, 20)))

    ws = _FakeMacWS(holder, on_command=receive)
    s = _make_mac_session(ws, platform=platform)
    s.capabilities.add("input.local_confirm")
    s.owner_proof = "verified"
    s.state.update(frontmost_app="Notebook", frontmost_bundle="org.test.notes" if platform == "macos" else "notes.exe")
    holder.append(s)
    adapter = _ScriptedAdapter(replies)
    agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=db, heartbeat_s=0.05)
    if muted:
        s._qwen_text_agent = agent
    else:
        s.live = agent
        await agent.start()
    try:
        _push_frame(s, 1, 640, 400, _jpeg(640, 400, (10, 20, 30)))
        yield agent, ws, adapter
    finally:
        await agent.close()


async def _turn(agent, text, channel="text", **kwargs):
    if channel == "muted":
        await agent.run_text_once(text)
    elif channel == "voice":
        await agent._run_utterance(bytes(640), local_transcript=text, **kwargs)
    else:
        await agent._run_utterance(None, text, text_input=True, **kwargs)


@pytest.mark.parametrize("platform", ["macos", "windows"])
@pytest.mark.parametrize(
    "request_channel,answer_channel",
    [
        ("muted", "muted"),
        ("voice", "voice"),
        ("voice", "text"),
        ("text", "voice"),
    ],
)
@pytest.mark.parametrize("case", _CASES, ids=lambda c: c["id"])
def test_gate4_after_clarification(monkeypatch, platform, request_channel, answer_channel, case):
    async def run():
        data = case["clarification"]
        async with _session(
            monkeypatch,
            [data["ask"], _CLICK, "done ok"],
            platform=platform,
            muted=request_channel == "muted",
            review=case["expect_review"],
        ) as (a, ws, adapter):
            await _turn(a, data["request"], request_channel)
            assert ws.answers[-1]["options"] == ["甲组", "乙组"]
            assert not ws.commands and a._pending_confirm is None
            await _turn(a, data["choice"], answer_channel)
            assert len(ws.commands) == 1
            command = ws.commands[0]
            assert command.get("sensitive_intent", False) is case["sensitive_intent"]
            assert command.get("confirm_handoff") is True and "confirm_token" not in command
            assert (a._pending_confirm is not None) is case["expect_review"]
            if case["expect_review"]:
                assert not ws.answers[-1].get("options")
                assert data["request"] not in "\n".join(adapter.seen_texts[1:])
                assert a._pending_confirm.sensitive_intent
                await _turn(a, data["choice"], answer_channel)
                assert len(ws.commands) == 1 and a._pending_confirm is not None
                await _turn(a, "允许本次", answer_channel)
                assert len(ws.commands) == 2
                assert ws.commands[-1]["confirm_token"] == "once"
                assert ws.commands[-1]["sensitive_intent"] is True
                assert a._pending_confirm is None

    asyncio.run(run())


@pytest.mark.parametrize("channel", ["muted", "voice"])
@pytest.mark.parametrize("mode", ["drive", "background"])
@pytest.mark.parametrize("reply", ["选第二个", "选甲组", "就甲组吧", "我选乙组。", "甲组吧", "the second one"])
def test_readonly_survives_ordinal_choice(monkeypatch, channel, mode, reply):
    async def run():
        async with _session(monkeypatch, [_ASK, _CLICK, "done ok"], muted=channel == "muted") as (a, ws, _):
            a.s.mode = mode
            await _turn(a, _READ, channel)
            await _turn(a, reply, channel)
            assert not ws.commands
            assert a.stats["readonly_blocks"] == 1

    asyncio.run(run())


def test_whole_reply_has_the_same_meaning_before_and_after_voice_arbitration():
    from freefall.live import qwen_direct
    from freefall.live.clarification import Clarification, option_ids
    from freefall.stardive import fast_lane
    from freefall.stardive.arbiter import matches_option

    options = ["甲组", "乙组"]
    question = Clarification(1, (), option_ids(options), True, True, False, None, issued_at=0)
    choices = ("甲组", "选甲组", "就甲组吧", "我选乙组。", "选 第二个", "the second one", "choose 甲组")
    other = ("甲组还是乙组", "甲组和第二个", "第三个", "帮我搜索甲组的资料", "第42页", "好")
    for reply in choices + other:
        expected = reply in choices
        assert question.accepts(reply, options, started_at=1, now=2) is expected, reply
        for matches in (matches_option, qwen_direct._matches_pending_option, fast_lane._matches_pending_option):
            assert matches(reply, options) is expected, reply
            assert not matches("选甲组", ["甲组", "选甲组"])
            assert not matches("第二个", ["第二个", "乙组"])


@pytest.mark.parametrize(
    "change",
    [
        "mode",
        "display",
        "frame_generation",
        "app",
        "focus",
        "cancel",
        "takeover",
        "stop",
        "revoke",
        "stale_speech",
        "ambiguous",
        "cancel_word",
        "private",
        "unbound_voice",
        "replacement_goal",
        "reordered_options",
        "memory_off",
        "generation",
    ],
)
def test_no_dispatch_for_invalid_clarification(monkeypatch, change):
    async def run():
        ask = "ask 哪个项目？ | 甲组 | 甲组。" if change == "ambiguous" else _ASK
        async with _session(monkeypatch, [ask, _CLICK, "done ok"]) as (a, ws, adapter):
            await _turn(a, "输入验证码 614790" if change == "private" else _DELETE)
            assert ws.answers[-1]["options"]
            if change == "mode":
                a.s.mode = "background"
            elif change == "display":
                a.s.display = 2
            elif change == "frame_generation":
                a.s._frame_generation += 1
            elif change == "app":
                a.s.state["frontmost_bundle"] = "org.test.other"
            elif change == "focus":
                a.s.state["ax_focus"] = {"role": "AXTextField", "title": "另一个字段"}
            elif change == "replacement_goal":
                a.context.record_user_intent("另一项任务", force_new_goal=True, persist=False)
            elif change == "reordered_options":
                a._pending_ask_options.reverse()
            elif change == "memory_off":
                a.s._client_memory_enabled = False
            elif change == "generation":
                a.s.coordinator.invalidate_observations("new_window")
            elif change == "cancel":
                a.cancel_tools()
            elif change == "takeover":
                await a.takeover("input")
            elif change == "stop":
                await a._run_utterance(bytes(640), stop=True)
            elif change == "revoke":
                a.revoke_memory()
            elif change == "cancel_word":
                await _turn(a, "取消")
            a._cancel_event.clear()  # The next worker turn starts with a fresh event.
            if change == "stale_speech":
                await _turn(a, "甲组", "voice", utterance_started_at=0.0)
            elif change == "unbound_voice":
                await _turn(a, "", "voice")
            else:
                await _turn(a, "甲组")
            assert not ws.commands and a._pending_confirm is None
            assert adapter.idx == 1
            assert not a._pending_ask_options

    asyncio.run(run())


@pytest.mark.parametrize("expired", [False, True])
def test_new_request_mentioning_option_is_not_a_choice(monkeypatch, tmp_path, expired):
    async def run():
        search = "帮我搜索甲组的资料"
        async with _session(monkeypatch, [_ASK, _CLICK, "done ok"], db=tmp_path / "search.sqlite") as (a, ws, adapter):
            start = time.monotonic()
            await _turn(a, _DELETE)
            assert a._pending_ask_options and not ws.commands
            assert start + 120 <= a._recent_sensitive_until <= time.monotonic() + 120
            if expired:
                assert a._active_recent_sensitive_kind(now=a._recent_sensitive_until + 1) is None
            await _turn(a, search)
            assert len(ws.commands) == 1 and "confirm_token" not in ws.commands[0]
            assert search in adapter.seen_texts[1] and "用户已选择目标" not in adapter.seen_texts[1]
            assert not a._pending_ask_options and a._pending_confirm is None
            await a.context.writes.join()
            tasks = a.context.store.list_tasks(prefix=a.context._prefix)
            if expired:
                assert "sensitive_intent" not in ws.commands[0]
                assert a.context.primary_goal.text == search
            else:
                assert ws.commands[0].get("sensitive_intent") is True
                assert a._active_recent_sensitive_kind() == "delete"
                assert a.context.primary_goal is None and not tasks
                assert search not in a.context.checkpoint_payload()
            assert _DELETE not in "\n".join(adapter.seen_texts[1:])
            assert _DELETE not in a.context.checkpoint_payload() and _DELETE not in str(tasks)
            assert _DELETE not in str(a.context.store.list_history(prefix=a.context._prefix))

    asyncio.run(run())


def test_choice_still_needs_review_after_recent_marker_expires(monkeypatch):
    async def run():
        async with _session(monkeypatch, [_ASK, _CLICK], review=True) as (a, ws, adapter):
            await _turn(a, _DELETE)
            # Expire only the recent marker. The displayed question has its own lifetime.
            assert a._active_recent_sensitive_kind(now=a._recent_sensitive_until + 1) is None
            await _turn(a, "甲组")
            assert "用户已选择目标" in adapter.seen_texts[1]
            assert len(ws.commands) == 1 and ws.commands[0].get("sensitive_intent") is True
            assert "confirm_token" not in ws.commands[0] and a._pending_confirm is not None

    asyncio.run(run())


def test_explicit_task_switch_clears_recent_delete_marker(monkeypatch):
    async def run():
        async with _session(monkeypatch, [_ASK, _CLICK, "done ok"]) as (a, ws, adapter):
            await _turn(a, _DELETE)
            assert a._pending_ask_options and a._active_recent_sensitive_kind() == "delete"
            task = "换个任务，打开日历"
            await _turn(a, task)
            assert len(ws.commands) == 1 and "sensitive_intent" not in ws.commands[0]
            assert "用户已选择目标" not in adapter.seen_texts[1]
            assert a.context.primary_goal.text == task and a._active_recent_sensitive_kind() is None

    asyncio.run(run())


@pytest.mark.parametrize("expired", [False, True])
def test_independent_text_drops_the_question_socket(monkeypatch, expired):
    from test_fastbrain_full_duplex_e2e import _Peer, _Turn, live, until
    from test_qwen_native_vad import _RecordingClient

    async def run():
        old = _Peer([_Turn(_ASK), _Turn("done 旧内容")])
        fresh = _Peer([_Turn("done 当前资料")])
        async with live(monkeypatch, [old, fresh], client=_RecordingClient()) as (a, client, _, dial):
            deadlines = _capture_deadlines(monkeypatch)
            assert a.submit_text(_DELETE)
            await until(lambda: a.turn and a.turn.done())
            assert a._pending_ask_options
            if expired:
                callback, captured = deadlines[0]
                callback(*captured)
            old_turn = a.turn
            assert a.submit_text("帮我搜索甲组的资料")
            await until(lambda: a.turn is not old_turn and a.turn.done())
            answers = [e["data"]["text"] for e in client.all_events if e["type"] == "say"]
            assert dial.call_count == 2 and answers[-1] == "当前资料"
            assert _DELETE not in json.dumps(fresh.sent, ensure_ascii=False)
            assert not a._pending_ask_options and not a._pending_confirm

    asyncio.run(run())


def test_choice_consumed_once_and_goal_kept_out_of_checkpoint(monkeypatch, tmp_path):
    async def run():
        async with _session(
            monkeypatch, [_ASK, _CLICK, "done ok", _CLICK, "done ok"], db=tmp_path / "temporary.sqlite"
        ) as (a, ws, adapter):
            await _turn(a, _DELETE)
            await _turn(a, "甲组")
            assert a.context.primary_goal.text == _DELETE and a.context.primary_goal.status == "done"
            assert not a.context.active_primary_goal_text
            assert _DELETE not in a.context.checkpoint_payload()
            assert all(_DELETE not in turn.user_text for turn in a.context._window_turns)
            assert _DELETE not in a.context.build_recovery_packet()
            assert _DELETE not in "\n".join(adapter.seen_texts[1:])
            assert not a.context.dialogue_history
            await a.context.writes.join()
            assert not a.context.store.list_tasks(prefix=a.context._prefix)
            assert _DELETE not in str(a.context.store.list_history(prefix=a.context._prefix))
            await _turn(a, "甲组")
            assert len(ws.commands) == 1 and adapter.idx == 3

    asyncio.run(run())


@pytest.mark.parametrize("platform", ["macos", "windows"])
@pytest.mark.parametrize("goal,reply", [(_DELETE, "甲组"), (_DELETE, "就甲组吧"), ("解释当前页面", "选甲组")])
def test_final_voice_choice_does_not_pin_transcript(monkeypatch, platform, goal, reply):
    from test_qwen_native_vad import VOICE, _native_live, _NativeVadPeer, _RecordingClient, _until

    async def run():
        brain_host.as_brain_host(monkeypatch, platform)
        client = _RecordingClient()
        s = client.session
        s.owner, s.owner_proof, s.platform = True, "verified", platform
        s.capabilities.update({"seed.direct", "input.local_confirm"})
        peer = _NativeVadPeer(
            vad_replies=[
                {"transcript": goal, "reply": _ASK + "\n"},
                {"transcript": reply, "reply": _CLICK + "\n"},
            ],
            manual_replies=["done ok\n"],
        )
        async with _native_live(monkeypatch, [peer], client=client) as (a, _, mic, dial):
            await mic.feed(12, VOICE)
            await _until(lambda: a.turn is not None and a.turn.done())
            assert a._pending_ask_options == ["甲组", "乙组"]
            if goal == _DELETE:
                assert not a.adapter.has_pinned_voice_goal
            peer._vad_triggered = False
            await mic.feed(12, VOICE)
            await _until(lambda: a.turn is not None and a.turn.done() and a.stats["turns"] == 2)
            assert dial.call_count == 1
            commands = [m["data"]["cmds"][0] for m in client.all_events if m["type"] == "computer.commands"]
            if goal != _DELETE:
                assert not commands and a.stats["readonly_blocks"] == 1
                return
            assert len(commands) == 1 and commands[0].get("sensitive_intent") is True
            assert not a.adapter._active_voice_goal and not a.adapter._pinned_voice_transcript
            assert _DELETE not in json.dumps(peer.sent + client.all_events, ensure_ascii=False)
            assert not a.context.dialogue_history

    asyncio.run(run())


def test_late_target_switch_cancels_before_dispatch(monkeypatch):
    async def run():
        async with _session(monkeypatch, [_ASK, _CLICK, "done ok"]) as (a, ws, adapter):
            await _turn(a, _DELETE)
            adapter.on_turn = lambda _: a.s.state.update(frontmost_app="Other")
            await _turn(a, "甲组")
            assert not ws.commands and a._pending_confirm is None
            assert "请确认当前画面" in ws.answers[-1]["text"]

    asyncio.run(run())


def test_choice_after_expiry_needs_a_new_request(monkeypatch):
    async def run():
        async with _session(monkeypatch, [_ASK, _CLICK, "done ok"]) as (a, ws, adapter):
            await _turn(a, _DELETE)
            # A delayed event-loop timer cannot extend the reply window.
            clock = Mock(wraps=time)
            clock.monotonic.return_value = time.monotonic() + 121
            monkeypatch.setattr("freefall.live.qwen_direct.time", clock)
            await _turn(a, "第二个")
            assert not ws.commands and adapter.idx == 1
            assert not a._pending_ask_options

    asyncio.run(run())


@pytest.mark.parametrize("platform", ["macos", "windows"])
@pytest.mark.parametrize(
    "switch", ["same", "metadata", "unnamed", "moved", "missing", "returned", "field", "context", "island", "roundtrip"]
)
def test_client_state_refresh_or_target_round_trip(monkeypatch, platform, switch):
    fixtures = json.loads(_FIXTURE.with_name("client_state_cases.json").read_text(encoding="utf-8"))
    states = [case["client_state"] for case in fixtures["cases"] if case["platform"] == platform]

    async def run():
        async with _session(monkeypatch, [_ASK, _CLICK, "done ok"], platform=platform) as (a, ws, _):

            async def state(data):
                await a.s.receive(json.dumps({"type": "client.state", "data": data}))

            initial = states[-1]
            if switch in {"metadata", "unnamed", "moved"}:
                a.s.serial = 2
                initial["ax_focus"]["after_cmd"] = "c_000000000001"
            if switch == "unnamed":
                initial["ax_focus"]["title"] = ""
            await state(initial)
            await _turn(a, _DELETE)
            if switch == "roundtrip":
                await state(states[0])
            if switch in {"missing", "returned"}:
                await state({k: v for k, v in initial.items() if k != "ax_focus"})
            if switch == "island":
                await state(dict(initial, frontmost_app="StarDive", frontmost_bundle="test.island"))
            elif switch in {"metadata", "unnamed", "moved"}:
                if switch == "moved":
                    a.s.focus_moved_serial = 2
                await state(dict(initial, ax_focus=dict(initial["ax_focus"], after_cmd="c_000000000002")))
            elif switch == "field":
                await state(dict(initial, ax_focus=dict(initial["ax_focus"], title="另一个对象")))
            elif switch == "context":
                await state(dict(initial, ax_focus=dict(initial["ax_focus"], context="另一窗口")))
            elif switch != "missing":
                await state(initial)
            await _turn(a, "甲组")
            if switch not in {"same", "metadata"}:
                assert not ws.commands
                assert "重新" in ws.answers[-1]["text"]
            else:
                assert len(ws.commands) == 1 and ws.commands[0].get("sensitive_intent") is True

    asyncio.run(run())


def _capture_deadlines(monkeypatch):
    loop = asyncio.get_running_loop()
    schedule = loop.call_later
    deadlines = []

    def capture(delay, callback, *args, **kwargs):
        if delay == 120:
            deadlines.append((callback, args))
        return schedule(delay, callback, *args, **kwargs)

    monkeypatch.setattr(loop, "call_later", capture)
    return deadlines


def test_second_question_has_its_own_deadline(monkeypatch):
    async def run():
        async with _session(monkeypatch, [_ASK, "ask 哪个目录？ | 东区 | 西区", _CLICK, "done ok"]) as (a, ws, _):
            deadlines = _capture_deadlines(monkeypatch)
            await _turn(a, _DELETE)
            await _turn(a, "甲组", "voice")
            assert a._pending_ask_options == ["东区", "西区"]
            assert len(deadlines) == 2
            callback, args = deadlines[0]
            callback(*args)
            assert a._pending_ask_options == ["东区", "西区"]
            second = a._choice_expiry
            await _turn(a, "西区")
            assert len(ws.commands) == 1 and ws.commands[0].get("sensitive_intent") is True
            assert second.cancelled() and a._choice_expiry is None
            assert len(deadlines) == 3
            callback, args = deadlines[1]
            callback(*args)
            assert a.context.primary_goal.text == _DELETE
            callback, args = deadlines[-1]
            callback(*args)
            assert a.context.primary_goal is None

    asyncio.run(run())


def test_claim_near_deadline_invalidates_wait_callback_before_continuation(monkeypatch):
    async def run():
        async with _session(monkeypatch, [_ASK, _CLICK, "done ok"]) as (a, ws, adapter):
            deadlines = _capture_deadlines(monkeypatch)
            await _turn(a, _DELETE)
            question = a._clarification
            timer = a._choice_expiry
            callback, args = deadlines[0]
            clock = Mock(wraps=time)
            clock.monotonic.return_value = question.issued_at + 119
            monkeypatch.setattr("freefall.live.qwen_direct.time", clock)
            observed = []

            def continue_after_deadline(_):
                clock.monotonic.return_value = question.issued_at + 121
                callback(*args)
                observed.append((timer.cancelled(), a._choice_expiry, a.context.clarified_goal))

            adapter.on_turn = continue_after_deadline
            await _turn(a, "甲组")
            assert observed and all(item == (True, None, question.goal) for item in observed)
            assert len(ws.commands) == 1 and a.context.clarified_goal.status == "done"
            a.revoke_memory()
            assert a.context.clarified_goal is None

    asyncio.run(run())


@pytest.mark.parametrize("channel", ["muted", "voice"])
def test_expired_prompt_reasks_without_resuming_or_recording(monkeypatch, channel):
    async def run():
        async with _session(monkeypatch, [_ASK, "done 旧内容"], muted=channel == "muted") as (a, ws, adapter):
            deadlines = _capture_deadlines(monkeypatch)
            await _turn(a, _DELETE, channel)
            callback, args = deadlines[0]
            callback(*args)
            ingest = Mock(wraps=a._ingest_agent_os_turn)
            monkeypatch.setattr(a, "_ingest_agent_os_turn", ingest)
            await _turn(a, "我选甲组", channel)
            assert "重新" in ws.answers[-1]["text"] and adapter.idx == 1
            assert not a._pending_ask_options and not ws.commands
            ingest.assert_not_called()

    asyncio.run(run())


def test_old_goal_cleanup_does_not_erase_a_new_continuation(monkeypatch):
    async def run():
        async with _session(monkeypatch, [_ASK, _CLICK, "done ok"] * 2) as (a, ws, _):
            deadlines = _capture_deadlines(monkeypatch)
            await _turn(a, _DELETE)
            await _turn(a, "甲组")
            callback, args = deadlines[-1]
            await _turn(a, "帮我删除另一份草稿")
            await _turn(a, "乙组")
            callback(*args)
            assert len(ws.commands) == 2
            assert a.context.clarified_goal.text == "帮我删除另一份草稿"
        assert a.context.clarified_goal is None

    asyncio.run(run())


@pytest.mark.parametrize("page", ["2", "42"])
@pytest.mark.parametrize("channel", ["muted", "voice"])
@pytest.mark.parametrize("original", [_READ, _DELETE])
def test_page_question_owns_its_digits_and_preserves_constraints(monkeypatch, page, channel, original):
    async def run():
        async with _session(
            monkeypatch, [_ASK, "ask 请说页码", _CLICK, "done ok"], muted=channel == "muted", review=original == _DELETE
        ) as (a, ws, adapter):
            await _turn(a, original, channel)
            await _turn(a, "甲组", channel)
            assert a._awaiting_ask_reply and not a._pending_ask_options
            assert not any(a._stale_choice(str(i)) for i in range(100))
            await _turn(a, page, channel)
            assert adapter.idx >= 3 and not a._awaiting_ask_reply
            if original == _READ:
                assert not ws.commands and a.stats["readonly_blocks"] == 1
            else:
                assert len(ws.commands) == 1 and ws.commands[0].get("sensitive_intent") is True
                assert a._pending_confirm and "confirm_token" not in ws.commands[0]
                assert _DELETE not in "".join(adapter.seen_texts[1:])

    asyncio.run(run())


@pytest.mark.parametrize("end", ["stop", "takeover", "consumed"])
def test_retired_question_only_matches_displayed_labels_and_ordinals(monkeypatch, end):
    async def run():
        async with _session(monkeypatch, [_ASK, _CLICK, "done ok"], review=True) as (a, ws, adapter):
            await _turn(a, _DELETE)
            if end == "takeover":
                await a.takeover("input")
            elif end == "stop":
                a.cancel_tools()
            else:
                await _turn(a, "甲组")
            a._cancel_event.clear()
            assert [i for i in range(100) if a._stale_choice(str(i))] == [1, 2]
            before = (adapter.idx, len(ws.commands), a._pending_confirm)
            for phrase in ("我选甲组", "乙组吧", "第二个", "1"):
                await _turn(a, phrase)
                assert (adapter.idx, len(ws.commands), a._pending_confirm) == before

    asyncio.run(run())


@pytest.mark.parametrize("channel", ["muted", "voice"])
def test_cancellation_takes_precedence_over_an_old_label(monkeypatch, channel):
    async def run():
        async with _session(
            monkeypatch, ["ask 哪个项目？ | 甲组 | 取消", _CLICK, "done ok"], muted=channel == "muted", review=True
        ) as (a, ws, _):
            await _turn(a, _DELETE, channel)
            await _turn(a, "甲组", channel)
            assert a._pending_confirm is not None
            await _turn(a, "取消", channel)
            assert a._pending_confirm is None and len(ws.commands) == 1
            assert "取消" in ws.answers[-1]["text"]

    asyncio.run(run())


def test_duplicate_suppression_is_bounded(monkeypatch):
    async def run():
        async with _session(monkeypatch, [_ASK, _CLICK, "done ok", "done 新请求"]) as (a, ws, adapter):
            await _turn(a, _DELETE)
            await _turn(a, "甲组")
            await _turn(a, "甲组")
            assert adapter.idx == 3 and len(ws.commands) == 1
            clock = Mock(wraps=time)
            clock.monotonic.return_value = time.monotonic() + 121
            monkeypatch.setattr("freefall.live.qwen_direct.time", clock)
            await _turn(a, "甲组")
            assert adapter.idx == 4
            assert a.context.primary_goal.text == "甲组"
            assert _DELETE not in adapter.seen_texts[-1]

    asyncio.run(run())


def test_muted_redial_does_not_send_prior_sensitive_text(monkeypatch, capsys):
    from unittest.mock import AsyncMock

    from freefall.stardive.adapters import qwen_realtime
    from test_fastbrain_f0_contract import _StubRealtimeSocket

    async def run():
        peers = [
            _StubRealtimeSocket([_ASK + "\n"]),
            _StubRealtimeSocket([_CLICK + "\n", "done ok\n"]),
            _StubRealtimeSocket(["done 无关问答\n"]),
        ]
        dial = AsyncMock(side_effect=peers)
        monkeypatch.setattr(qwen_realtime, "ws_connect", dial)
        async with _session(monkeypatch, [], muted=True) as (a, ws, _):
            a.adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
            await a.run_text_once(_DELETE)
            assert _DELETE not in str(a.context._goal)
            assert a._pending_ask_options == ["甲组", "乙组"]
            await a.run_text_once("甲组")
            assert len(ws.commands) == 1 and ws.commands[0].get("sensitive_intent") is True
            assert a.context.primary_goal.text == _DELETE
            await a.run_text_once("解释当前页面")
            assert dial.call_count == 3
            assert _DELETE in json.dumps(peers[0].sent, ensure_ascii=False)
            assert _DELETE not in json.dumps(peers[1].sent + peers[2].sent + ws.answers, ensure_ascii=False)
            assert _DELETE not in a.context.checkpoint_payload()
            assert _DELETE not in a.context.build_recovery_packet()
            assert _DELETE not in str(capsys.readouterr())

    asyncio.run(run())


@pytest.mark.parametrize(
    "reply",
    ["甲组还是乙组", "第三个", "42", "选丙组", "那个", "我选甲组和第二个", "好", "继续", "请用那个", "帮我选第三个"],
)
def test_multiple_or_out_of_range_choices_do_not_dispatch(monkeypatch, reply):
    async def run():
        async with _session(monkeypatch, [_ASK, _CLICK, "done ok"]) as (a, ws, adapter):
            await _turn(a, _DELETE)
            await _turn(a, reply)
            assert not ws.commands and adapter.idx == 1
            assert "重新" in ws.answers[-1]["text"]

    asyncio.run(run())


@pytest.mark.parametrize("goal,reply", [(_DELETE, "甲组"), (_DELETE, "我选甲组"), ("解释当前页面", "我选甲组")])
def test_duplex_choice_is_not_a_durable_steering_note(monkeypatch, goal, reply):
    from test_fastbrain_full_duplex_e2e import SILENCE, _Peer, _Turn, live, until
    from test_qwen_native_vad import _RecordingClient

    async def run():
        brain_host.as_brain_host(monkeypatch, "macos")
        client = _RecordingClient()
        s = client.session
        s.owner, s.platform = True, "macos"
        s.capabilities.add("seed.direct")
        peer = _Peer([_Turn(_ASK), _Turn(_CLICK), _Turn("done ok")])
        async with live(monkeypatch, [peer], client=client) as (a, _, mic, _):
            assert a.submit_text(goal)
            await until(lambda: a.turn is not None and a.turn.done())
            assert a._pending_ask_options == ["甲组", "乙组"]
            mic.text = reply
            await mic.feed(12)
            await mic.feed(30, SILENCE)
            await until(lambda: a.stats["turns"] == 2 and a.turn.done())
            commands = [m["data"]["cmds"][0] for m in client.all_events if m["type"] == "computer.commands"]
            if goal != _DELETE:
                assert not commands and a.stats["readonly_blocks"] == 1
                return
            assert len(commands) == 1 and commands[0].get("sensitive_intent") is True
            assert "甲组" not in a.context.checkpoint_payload()
            assert _DELETE not in a.context.checkpoint_payload()

    asyncio.run(run())


@pytest.mark.parametrize("protocol", ["native", "duplex"])
@pytest.mark.parametrize(
    "reply,expire", [("我选丙组", False), ("帮我搜索甲组的资料", False), ("甲组还是乙组", False), ("我选丙组", True)]
)
def test_unclaimed_prestreamed_turn_is_retired_before_next_request(monkeypatch, protocol, reply, expire):
    from test_fastbrain_full_duplex_e2e import SILENCE, _Peer, _Turn, live, until
    from test_qwen_native_vad import VOICE, _native_live, _NativeVadPeer, _RecordingClient

    async def run():
        brain_host.as_brain_host(monkeypatch, "macos")
        client = _RecordingClient()
        client.session.owner, client.session.platform = True, "macos"
        client.session.capabilities.add("seed.direct")
        native = protocol == "native"
        if native:
            peer = _NativeVadPeer(
                vad_replies=[
                    {"transcript": _DELETE, "reply": _ASK + "\n"},
                    {"transcript": reply, "reply": "done 旧内容\n"},
                ]
            )
        else:
            peer = _Peer([_Turn(_ASK), _Turn("done 旧内容")])
        session = _native_live if native else live
        async with session(monkeypatch, [peer], client=client) as (a, _, mic, dial):
            deadlines = _capture_deadlines(monkeypatch)
            if native:
                await mic.feed(12, VOICE)
            else:
                assert a.submit_text(_DELETE)
            await until(lambda: a.turn and a.turn.done())
            assert a._pending_ask_options
            old = a.turn
            if expire:
                execute = a._run_utterance

                async def expire_before_execution(*args, **kwargs):
                    callback, captured = deadlines[0]
                    callback(*captured)
                    await execute(*args, **kwargs)

                monkeypatch.setattr(a, "_run_utterance", expire_before_execution)
            if native:
                peer._vad_triggered = False
                await mic.feed(12, VOICE)
            else:
                mic.text = reply
                await mic.feed(12)
                await mic.feed(30, SILENCE)
            await until(lambda: a.turn is not old and a.turn.done())
            assert not a._busy and not client.commands and not a._pending_ask_options
            assert "重新" in client.answers[-1] and "旧内容" not in client.answers
            assert dial.call_count == 1 and a.adapter._ws is None
            assert not a.adapter.has_pinned_voice_goal

    asyncio.run(run())


@pytest.mark.parametrize("transcript", ["停", "嗯"])
def test_native_stop_and_idle_filler_do_not_rearm_a_choice(monkeypatch, transcript):
    from freefall.live.qwen_native_vad import NativeVoiceTurn

    async def run():
        async with _session(monkeypatch, [_ASK, _CLICK, "done ok", _CLICK, "done ok"]) as (a, ws, adapter):
            await _turn(a, _DELETE)
            if transcript == "嗯":
                await _turn(a, "甲组")
                assert len(ws.commands) == 1
            before = len(ws.commands), adapter.idx, len(ws.answers)
            ingest = Mock(wraps=a._ingest_agent_os_turn)
            monkeypatch.setattr(a, "_ingest_agent_os_turn", ingest)
            native = NativeVoiceTurn(
                authority=a._capture_authority(),
                key=(1, "1"),
                onset_ts=time.monotonic(),
                barge_in=False,
                transcript=transcript,
                raw_frame=a.s.ring.newest(),
            )
            await a._run_utterance(bytes(640), native_vad_turn=native)
            ingest.assert_not_called()
            assert native.cancel_event.is_set() and not a._busy and not a._pending_ask_options
            assert len(ws.answers) == before[2] + (transcript == "停")
            if transcript == "停":
                assert ws.answers[-1]["text"] == "已停止"
            await _turn(a, "甲组")
            assert (len(ws.commands), adapter.idx) == before[:2]

    asyncio.run(run())


_CHOICE_CASES = json.loads(_FIXTURE.with_name("clarification_cases.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("channel", ["text", "voice", "muted"])
@pytest.mark.parametrize("case", _CHOICE_CASES["cases"], ids=lambda c: c["id"])
def test_focus_evidence_stays_continuous_through_reply(monkeypatch, case, channel):
    async def run():
        async with _session(monkeypatch, [_ASK, _CLICK], platform="windows", muted=channel == "muted", review=True) as (
            a,
            ws,
            adapter,
        ):

            async def state(key):
                await a.s.receive(json.dumps({"type": "client.state", "data": _CHOICE_CASES["states"][key]}))

            await state("original")
            await _turn(a, _DELETE, channel)
            for key in case["observations"]:
                await state(key)
            await _turn(a, "就甲组吧", channel)
            assert not any(c.get("confirm_token") for c in ws.commands)
            if case["continue"]:
                assert len(ws.commands) == 1 and ws.commands[0]["sensitive_intent"]
                assert a._pending_confirm
            else:
                assert adapter.idx == 1 and not ws.commands and not a._pending_confirm
                assert "重新" in ws.answers[-1]["text"]

    asyncio.run(run())


@pytest.mark.parametrize("change", ["owner", "mode", "receipt", "field", "editor", "missing", "movement", "malformed"])
def test_editor_marker_cannot_replace_the_original_local_proof(monkeypatch, change):
    async def run():
        async with _session(monkeypatch, [_ASK, _CLICK], platform="windows", review=True) as (a, ws, adapter):

            async def report(state):
                await a.s.receive(json.dumps({"type": "client.state", "data": state}))

            states = _CHOICE_CASES["states"]
            await report(states["original"])
            await _turn(a, _DELETE)
            if change == "owner":
                a.s.owner_proof = None
            if change == "mode":
                a.s.mode = "background"
            await report(states["editing"])
            assert a.s.state["frontmost_bundle"] == states["editing"]["frontmost_bundle"]
            assert "ax_focus" not in a.s.state
            a.s.owner_proof = "verified"
            a.s.mode = "drive"
            restored = dict(states["restored"])
            if change == "receipt":
                restored["ax_focus"] = dict(restored["ax_focus"], after_cmd="different")
            elif change == "field":
                restored["ax_focus"] = states["other_field"]["ax_focus"]
            elif change == "editor":
                await report(dict(states["editing"], frontmost_bundle="other.exe"))
            elif change == "missing":
                restored.pop("ax_focus")
            elif change == "movement":
                a.s.focus_moved_serial += 1
            elif change == "malformed":
                restored["editing_reply"] = 0
            await report(restored)
            await report(states["original"])
            await _turn(a, "甲组")
            assert adapter.idx == 1 and not ws.commands and "重新" in ws.answers[-1]["text"]

    asyncio.run(run())


@pytest.mark.parametrize(
    "focus",
    [
        None,
        {},
        {"role": "field", "title": "   "},
        {"role": "", "title": "Page"},
        {"role": "field", "title": 7},
        {"role": "field", "title": "Page", "context": False},
        {"role": "field", "title": "Page", "after_cmd": 7},
        {"role": "field", "title": "Page", "unknown": "extra"},
    ],
)
def test_repeated_incomplete_client_state_is_not_a_refresh(monkeypatch, focus):
    async def run():
        async with _session(monkeypatch, [_ASK, _CLICK], platform="windows", review=True) as (a, ws, adapter):
            state = dict(_CHOICE_CASES["states"]["missing"])
            if focus is not None:
                state["ax_focus"] = focus
            raw = json.dumps({"type": "client.state", "data": state})
            await a.s.receive(raw)
            await _turn(a, _DELETE)
            await a.s.receive(raw)
            await _turn(a, "乙组")
            assert not ws.commands and adapter.idx == 1 and not a._pending_confirm
            assert "重新" in ws.answers[-1]["text"]

    asyncio.run(run())


@pytest.mark.parametrize("platform", ["macos", "windows"])
@pytest.mark.parametrize("channel", ["text", "voice", "muted"])
@pytest.mark.parametrize("original", [_READ, _DELETE])
def test_new_free_form_question_owns_literal_numeric_labels(monkeypatch, platform, channel, original):
    async def run():
        index = int(channel == "voice")
        prompt = _CHOICE_CASES["questions"][index]["data"]
        followup = _CHOICE_CASES["followups"][index]["data"]
        ask = "ask " + " | ".join([prompt["text"], *prompt["options"]])
        async with _session(
            monkeypatch,
            [ask, "ask " + followup["text"], _CLICK, "done ok"],
            platform=platform,
            muted=channel == "muted",
            review=True,
        ) as (a, ws, adapter):
            await _turn(a, original, channel)
            await _turn(a, "1", channel)
            assert a._awaiting_ask_reply and a._clarification and not a._pending_ask_options
            assert not a._retired_options and a._question_expired_at is None
            assert not any(a._stale_choice(str(i)) for i in range(100))
            await _turn(a, "2", channel)
            assert adapter.idx >= 3 and not a._awaiting_ask_reply
            if original == _DELETE:
                assert len(ws.commands) == 1 and ws.commands[0]["sensitive_intent"]
                assert a._pending_confirm and not ws.commands[0].get("confirm_token")
                assert _DELETE not in "".join(adapter.seen_texts[1:])
            else:
                assert not ws.commands and a.stats["readonly_blocks"] == 1

    asyncio.run(run())


@pytest.mark.parametrize("end", ["new", "expired_new", "revoke", "expired_revoke", "replacement"])
def test_new_request_or_revocation_forgets_old_choices(monkeypatch, end):
    async def run():
        later = "ask 哪个分组？ | 东 | 西" if end == "replacement" else "done 新任务"
        async with _session(monkeypatch, ["ask 选哪一组？ | 1 | 2", later]) as (a, ws, adapter):
            await _turn(a, _DELETE)
            if end.startswith("expired"):
                a._expire_question(a._clarification)
                assert a._question_expired_at is not None
            if end.endswith("revoke"):
                a.revoke_memory()
            elif end == "replacement":
                await _turn(a, "1")
                assert a._pending_ask_options == ["东", "西"]
            else:
                await _turn(a, "帮我查询下一份资料")
                assert adapter.idx == 2
            assert not ws.commands and not a._retired_options and a._retired_until == 0
            assert a._question_expired_at is None and not a._stale_choice("1")

    asyncio.run(run())


@pytest.mark.parametrize("noise", ["嗯", "啊", "停"])
def test_native_filler_keeps_free_form_question_and_stop_wins(monkeypatch, noise):
    from freefall.live.qwen_native_vad import NativeVoiceTurn

    async def run():
        async with _session(monkeypatch, [_ASK, "ask 请说页码", _CLICK], review=True) as (a, ws, adapter):
            await _turn(a, _DELETE)
            await _turn(a, "甲组")
            question = a._clarification
            deadline = a._choice_expiry
            before = len(ws.answers)
            native = NativeVoiceTurn(
                authority=a._capture_authority(),
                key=(1, "1"),
                onset_ts=time.monotonic(),
                barge_in=False,
                transcript=noise,
                raw_frame=a.s.ring.newest(),
            )
            await a._run_utterance(bytes(640), native_vad_turn=native)
            assert native.cancel_event.is_set() and not a._busy and not ws.commands and adapter.idx == 2
            if noise == "停":
                assert deadline.cancelled() and a._clarification is None and not a._awaiting_ask_reply
                assert ws.answers[-1]["text"] == "已停止"
                return
            assert a._clarification is question and question.turn == a.stats["turns"]
            assert a._awaiting_ask_reply and a._choice_expiry is deadline and not deadline.cancelled()
            assert len(ws.answers) == before
            await _turn(a, "42")
            assert len(ws.commands) == 1 and ws.commands[0]["sensitive_intent"] and a._pending_confirm
            assert "confirm_token" not in ws.commands[0]

    asyncio.run(run())


@pytest.mark.parametrize("platform", ["macos", "windows"])
@pytest.mark.parametrize("pending", [True, False])
def test_duplex_speech_wait_only_expands_for_a_pending_question(monkeypatch, platform, pending):
    from freefall.live import qwen_duplex
    from test_fastbrain_full_duplex_e2e import SILENCE, _Peer, _Turn, live, until
    from test_qwen_native_vad import _RecordingClient

    async def run():
        brain_host.as_brain_host(monkeypatch, platform)
        client = _RecordingClient()
        client.session.owner, client.session.platform = True, platform
        client.session.capabilities.add("seed.direct")
        peer = _Peer([_Turn(_ASK), _Turn(_CLICK), _Turn("done ok")] if pending else [_Turn("done ok")])
        async with live(monkeypatch, [peer], client=client) as (a, _, mic, _):
            if pending:
                assert a.submit_text(_DELETE)
                await until(lambda: a.turn is not None and a.turn.done())
                assert a._clarification is not None
            before = a.turn
            release = asyncio.Event()
            waits = []
            original = qwen_duplex._await_probe_bounded

            async def wait(task, timeout_s):
                waits.append(timeout_s)
                release.set()
                return await original(task, timeout_s)

            async def transcribe(pcm, rate):
                await release.wait()
                return "甲组" if pending else "解释这一页"

            monkeypatch.setattr(qwen_duplex, "_await_probe_bounded", wait)
            monkeypatch.setattr(mic, "transcribe", transcribe)
            await mic.feed(12)
            await mic.feed(30, SILENCE)
            await until(lambda: a.turn is not before and a.turn and a.turn.done())
            assert waits == [0.6 if pending else 0.12]
            if pending:
                commands = [m["data"]["cmds"][0] for m in client.all_events if m["type"] == "computer.commands"]
                assert len(commands) == 1 and commands[0]["sensitive_intent"] and "confirm_token" not in commands[0]

    asyncio.run(run())


@pytest.mark.parametrize("end", ["untranscribed", "unknown", "cancel", "expired", "stop", "takeover"])
def test_abandoned_question_releases_only_its_active_ordinary_goal(monkeypatch, end):
    async def run():
        async with _session(monkeypatch, [_ASK, _CLICK, "done ok"], review=True) as (a, ws, adapter):
            original = "整理这份排期表"
            await _turn(a, original)
            assert a.context.active_primary_goal_text == original and a._clarification
            if end == "stop":
                a.cancel_tools()
            elif end == "takeover":
                await a.takeover("input")
            elif end == "expired":
                a._expire_question(a._clarification)
            elif end == "cancel":
                await _turn(a, "取消")
            else:
                await _turn(a, "" if end == "untranscribed" else "不太确定", "voice")
                assert "重新说明" in ws.answers[-1]["text"]
            assert a._clarification is None and not a._pending_ask_options
            assert not a._has_resumable_goal() and not a.context._voice_goal
            assert original not in a.context.build_recovery_packet()
            await a.context.writes.join()
            assert not a.context.store.list_tasks(prefix=a.context._prefix)
            assert not ws.commands and adapter.idx == 1

    asyncio.run(run())


@pytest.mark.parametrize("status", ["done", "paused", "replaced", "same_text", "confirmation"])
def test_abandoned_question_cannot_release_an_unrelated_goal(monkeypatch, status):
    from freefall.live.qwen_direct import _PendingConfirm
    from freefall.stardive.dsl import ActionCommand

    async def run():
        async with _session(monkeypatch, [_ASK, _CLICK, "done ok"], review=True) as (a, ws, adapter):
            original = "整理这份排期表"
            await _turn(a, original)
            assert a.context.active_primary_goal_text == original and a._clarification
            if status == "confirmation":
                a._pending_confirm = _PendingConfirm(
                    "other", "确认", ActionCommand("press", {}, raw="press x"), "press x", "drive", True, original
                )
            elif status in {"replaced", "same_text"}:
                replacement = "整理另一份计划" if status == "replaced" else original
                a.context.record_user_intent(
                    replacement, step_id=a.context.primary_goal.step_id, force_new_goal=True, persist=False
                )
            else:
                a.context.set_primary_goal_status(status, persist=False)
            owner = a.context.primary_goal
            pending = a._pending_confirm
            await _turn(a, "甲组" if status in {"replaced", "same_text"} else "", "voice")
            assert not ws.commands and adapter.idx == 1 and not a._clarification
            assert a.context.primary_goal is owner and a._pending_confirm is pending

    asyncio.run(run())


@pytest.mark.parametrize("end", ["takeover", "expiry", "revoke", "pause", "clear_off", "clear_on"])
@pytest.mark.parametrize("channel", ["text", "voice", "muted"])
def test_late_free_form_answer_never_becomes_an_unbound_task(monkeypatch, end, channel):
    async def run():
        async with _session(monkeypatch, [_ASK, "ask 请说页码", "done 好"], muted=channel == "muted") as (
            a,
            ws,
            adapter,
        ):
            await _turn(a, _DELETE, channel)
            await _turn(a, "甲组", channel)
            if end == "takeover":
                await a.takeover("input")
            elif end == "expiry":
                a._expire_question(a._clarification)
            elif end == "revoke":
                a.revoke_memory()
            else:
                a.s.set_memory("", enabled=end == "clear_on", clear=end != "pause")
            a._cancel_event.clear()
            await _turn(a, "42", channel)
            assert "重新" in ws.answers[-1]["text"] and adapter.idx == 2 and not ws.commands
            if end == "revoke":
                # Direct revocation invalidates the agent. Session normally
                # selects a new binding before the next independent request.
                a.s.set_memory("", enabled=False)
                a._cancel_event.clear()
            await _turn(a, "解释这个页面", channel)
            assert adapter.idx == 3 and not ws.commands and not a._pending_confirm

    asyncio.run(run())


@pytest.mark.parametrize("end", ["lost", "cancelled", "expired"])
def test_question_does_not_retire_a_replacement_voice_pin(monkeypatch, end):
    from test_fastbrain_full_duplex_e2e import _Peer, _Turn, live, until

    async def run():
        old = _Peer([_Turn(_ASK)])
        async with live(monkeypatch, [old]) as (a, client, _, _):
            assert a.submit_text("整理排期表")
            await until(lambda: a.turn is not None and a.turn.done())
            assert a._clarification and a.context.primary_goal
            replacement = "整理一份新的笔记"
            a.context.record_user_intent(replacement, force_new_goal=True, persist=False)
            a.adapter._active_voice_goal = replacement
            a.adapter._pinned_voice_transcript = replacement
            if end == "expired":
                a._expire_question(a._clarification)
            elif end == "cancelled":
                await _turn(a, "取消")
            else:
                await _turn(a, "", "voice")
            assert not client.commands and not a._clarification
            assert a.context.active_primary_goal_text == replacement
            assert a.adapter._active_voice_goal == a.adapter._pinned_voice_transcript == replacement

    asyncio.run(run())
