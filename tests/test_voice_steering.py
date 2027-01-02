"""Offline Live speech, simulated clients and actual outgoing model requests."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

import brain_host
from test_fastbrain_full_duplex_e2e import BusyClient, _Peer, _Turn, _created, live, until
from test_qwen_native_vad import VOICE, _native_live, _NativeVadPeer, _RecordingClient, _until
from test_voice_asr_internal_anchor import _created_texts

_CASES = json.loads(
    (Path(__file__).parents[1] / "protocol/client-contract/voice_steering_cases.json").read_text(encoding="utf-8")
)


class _LateTranscriptPeer(_NativeVadPeer):
    """Deliver final ASR after the first prediction, before response.done."""

    def _emit_vad_completion(self, spec):
        super()._emit_vad_completion(spec)
        events = [json.loads(self.inbox.get_nowait()) for _ in range(self.inbox.qsize())]
        final = next(e for e in events if e["type"].endswith("transcription.completed"))
        events.remove(final)
        events.insert(-1, final)
        for event in events:
            self.inbox.put_nowait(json.dumps(event))


@pytest.mark.parametrize("platform", ["macos", "windows"])
@pytest.mark.parametrize("case", _CASES["cases"], ids=lambda case: case["id"])
def test_voice_followup_on_wire(monkeypatch, platform, case):
    async def run():
        brain_host.as_brain_host(monkeypatch, platform)
        client = _RecordingClient()
        client.session.platform = platform
        speech = case["speech"]
        options = case.get("options")
        goal = _CASES["goal"]
        first = _NativeVadPeer(
            vad_replies=[{"transcript": goal, "reply": "click 300 600\n"}],
            manual_replies=["click 900 900\n"],
            hold_manual_event=asyncio.Event(),
        )
        current = _LateTranscriptPeer(
            vad_replies=[{"transcript": speech, "reply": "click 300 400\n"}],
            manual_replies=["done 已核对\n"],
        )
        if options:
            current.vad_replies.insert(0, {"transcript": goal, "reply": f"ask 请选择分组 | {' | '.join(options)}\n"})
        async with _native_live(monkeypatch, [current] if options else [first, current], client=client) as (
            agent,
            _,
            mic,
            dial,
        ):
            await mic.feed(12, VOICE)
            if options:
                await _until(lambda: agent.turn is not None and agent.turn.done())
                assert agent._pending_ask_options == options
                assert agent._paused_voice_ask_goal == goal
                current._vad_triggered = False
            else:
                await _until(lambda: any(e["type"] == "response.create" for e in first.sent))
            before = len(current.sent)
            await mic.feed(12, VOICE)
            await _until(lambda: agent.stats["turns"] >= 2 and agent.turn.done())
            assert dial.call_count == (1 if options else 2)
            assert any(e["type"] == "input_audio_buffer.append" for e in current.sent[before:])
            if case.get("readonly"):
                assert client.commands == ["click 192 240"]
                assert agent.stats["readonly_blocks"] == 1
                assert agent._active_session_constraints() == [speech]
                return
            assert client.commands == (["click 192 160"] if options else ["click 192 240", "click 192 160"])
            sent = _created_texts(current)
            requirement = case.get("requirement")
            expected = speech if case.get("replacement") else goal
            if requirement:
                expected += f"；补充要求：{requirement}"
            assert [t for t in sent if t.startswith("[Active voice goal]:")] == [f"[Active voice goal]: {expected}"]
            assert [n.text for n in agent.context.steering_notes] == ([requirement] if requirement else [])
            if not requirement and not case.get("replacement"):
                assert not any(speech in t for t in sent)
                assert not agent._active_session_constraints()
                assert not any(speech in t.user_text for t in agent.context.dialogue_history)
                assert not any(speech in (t.user_text or "") for t in agent.context._window_turns)
                assert not any(
                    e.kind == "user_input" and e.payload.get("raw_text") == speech
                    for e in agent.s.coordinator.store.list_events()
                )
            assert not agent._paused_voice_ask_goal
            assert not agent.adapter._pinned_voice_transcript
            assert agent._pending_confirm is None
            commands = [e["data"] for e in client.all_events if e["type"] == "computer.commands"]
            assert "confirm_token" not in json.dumps(commands)
            await agent.context.writes.join()
            assert agent.context.store.list_tasks(prefix=agent.context._prefix) == []

    asyncio.run(run())


def test_local_barge_delivers_current_direction_once(monkeypatch):
    async def run():
        speech = "点右边那个"
        peer = _Peer([_Turn("click 500 500"), _Turn("done 已收到", speech)])
        async with live(monkeypatch, [peer], client=BusyClient()) as (agent, client, mic, _):
            agent.submit_text(_CASES["goal"])
            await client.waiting.wait()
            previous = agent.turn
            await mic.say(speech)
            await until(lambda: agent.turn is not previous and agent.turn.done())
            assert agent.context.primary_goal.text == _CASES["goal"]
            assert not agent.context.steering_notes
            assert "\n".join(_created(peer)).count(speech) == 1
            assert not client.commands

    asyncio.run(run())


def test_choice_does_not_replace_goal_across_pause_or_bind_the_next_task(monkeypatch):
    async def run():
        goal = _CASES["goal"]
        label = "只选白天场"
        peer = _NativeVadPeer(
            vad_replies=[
                {"transcript": goal, "reply": f"ask 选哪一组 | 全天 | {label}\n"},
                {"transcript": label, "reply": "click 300 400\n"},
            ],
            manual_replies=["click 400 500\n"],
        )
        resumed = _NativeVadPeer(
            vad_replies=[
                {"transcript": "继续", "reply": "click 500 600\n"},
                {"transcript": f"帮我查明天的安排，{label}", "reply": "done 已查看\n"},
            ],
            manual_replies=["done 已完成\n"],
        )
        async with _native_live(monkeypatch, [peer, resumed]) as (agent, client, mic, dial):
            await mic.feed(12, VOICE)
            await _until(lambda: agent.turn is not None and agent.turn.done())
            assert agent._pending_ask_options == ["全天", label]
            agent.max_steps = 2
            peer._vad_triggered = False
            await mic.feed(12, VOICE)
            await _until(lambda: agent.stats["turns"] == 2 and agent.turn.done())
            assert agent._checkpoint_paused
            assert agent.adapter._pinned_voice_transcript == goal
            assert not agent.context.steering_notes and not agent._active_session_constraints()
            await agent.adapter.disconnect_idle()
            agent.max_steps = 5
            await mic.feed(12, VOICE)
            await _until(lambda: agent.stats["turns"] == 3 and agent.turn.done())
            assert dial.call_count == 2
            sent = _created_texts(resumed)
            assert any(goal in t and "Earlier voice goal" in t for t in sent)
            assert sent.count(f"[Active voice goal]: {goal}") == 1
            assert not any(label in t for t in sent)
            assert client.commands == ["click 192 160", "click 256 200", "click 320 240"]
            resumed._vad_triggered = False
            await mic.feed(12, VOICE)
            await _until(lambda: agent.stats["turns"] == 4 and agent.turn.done())
            assert agent._active_session_constraints() == [label]

    asyncio.run(run())


def test_repeated_and_ambiguous_updates_preserve_whole_requirements(monkeypatch):
    async def run():
        async with _native_live(monkeypatch, []) as (agent, _, _, dial):
            agent.adapter._pinned_voice_transcript = _CASES["goal"]
            for _ in range(2):
                agent._merge_voice_steering_goal("点左边那个，禁止按提示，只选上午场")
            agent._merge_voice_steering_goal("禁止按提示，只选上午场。")
            assert agent.adapter._active_voice_goal == f"{_CASES['goal']}；补充要求：禁止按提示；只选上午场"
            assert agent.adapter._pinned_voice_transcript == agent.adapter._active_voice_goal
            assert [n.text for n in agent.context.steering_notes] == ["禁止按提示；只选上午场"]
            uncertain = "右边那个字段要改成日期，禁止按提示"
            agent._merge_voice_steering_goal(uncertain)
            assert agent.context.steering_notes[-1].text == uncertain
            assert agent.adapter._active_voice_goal.endswith(uncertain)
            saved = agent.adapter._active_voice_goal
            for text in ("继续", "取消", "确认", "支付订单", "删除联系人", "密码是 Sample-4532!"):
                agent._merge_voice_steering_goal(text)
            assert agent.adapter._pinned_voice_transcript == agent.adapter._active_voice_goal == saved
            assert len(agent.context.steering_notes) == 2
            dial.assert_not_called()

    asyncio.run(run())
