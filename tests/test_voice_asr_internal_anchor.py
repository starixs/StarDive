"""TDD & regression tests for strictly in-memory `asr=final` voice goal anchoring (PR 2).

Verifies ADR 0002 strict privacy/UI boundaries, secret sanitization, and #779/#999/#1013
voice-context isolation across every lifecycle edge case:
1. Multi-step independent voice turns anchor clean final ASR in RAM (`adapter._active_voice_goal`)
   so Step 1+ pins `[Active voice goal]: ...` without leaking to UI, SQLite, history, or logs.
2. Anchored voice goal item (`_goal_item_id`) survives high-water pruning and is deleted by ID before Turn 2.
3. Sensitive/secret transcripts (even across takeover/pause reconnect), bare resume/approve/cancel
   phrases, and single-step turns never create or leak an active/pinned voice goal.
4. Late `transcription.completed` arriving after Step 0 text deltas still anchors for Step 1.
5. Non-resumable error/incomplete/failed/blocked/unknown turns retire `_active_voice_goal`, while
   checkpoint/takeover pauses hand off cleanly across WS reconnect.
6. Abandoning a paused pure-voice task with a brand-new voice task retires stale pins & `_goal_item_id`.
7. Resuming a pure-voice task by clicking "继续" still hands off on a second pause/reconnect.
8. Mid-task voice barge-in steering keeps the original goal without repeating the nudge as primary goal.
9. Speaking a disambiguation option preserves the original pure-voice goal on Step 1+.
10. Unwindowed `QwenRealtimeAdapter` (`max_hot_ws_turns=None`) does not suppress fallback reminder.
"""

from __future__ import annotations

import asyncio
import json

import brain_host
from test_qwen_native_vad import VOICE, _native_live, _NativeVadPeer, _RecordingClient, _until


def _client(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")
    client = _RecordingClient()
    s = client.session
    s.platform, s.capture_mode, s.target_app = "macos", "screen", None
    s.set_memory("Stated preferences: CompactStyle", enabled=True)
    return client


def _created_texts(peer: _NativeVadPeer) -> list[str]:
    out: list[str] = []
    for ev in peer.sent:
        if ev.get("type") != "conversation.item.create":
            continue
        item = ev.get("item") or {}
        for part in item.get("content") or ():
            if isinstance(part, dict) and part.get("text"):
                out.append(str(part["text"]))
    return out


class _ItemTrackingNativeVadPeer(_NativeVadPeer):
    """Emits `conversation.item.created` for `conversation.item.create` so `_goal_item_id` is tracked."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._created_seq = 0
        self.created_item_ids: dict[str, str] = {}

    async def send(self, raw: str) -> None:
        ev = json.loads(raw)
        if ev.get("type") == "conversation.item.create":
            self._created_seq += 1
            cid = f"c_{self._created_seq}"
            parts = (ev.get("item") or {}).get("content") or ()
            txt = " ".join(str(p.get("text") or "") for p in parts if isinstance(p, dict))
            self.created_item_ids[cid] = txt
            self.inbox.put_nowait(json.dumps({"type": "conversation.item.created", "item": {"id": cid}}))
        await super().send(raw)


def test_independent_voice_multistep_anchors_asr_goal_internally_without_ui_or_disk_leak(monkeypatch, capsys):
    """Multi-step independent voice task pins `[Active voice goal]: ...` once on Step 1+
    strictly in RAM, never echoes to client UI, SQLite, or logs, and retires on completion."""

    async def run():
        goal = "打开计算器算 15 乘 18"
        client = _client(monkeypatch)
        recorded_tasks: list[tuple[str, str]] = []

        async def _record_task(title: str, *, outcome: str = "done") -> None:
            recorded_tasks.append((title, outcome))

        client.session.record_fastbrain_task = _record_task
        peer = _NativeVadPeer(
            vad_replies=[{"transcript": goal, "reply": "click 200 300\n"}],
            manual_replies=["click 300 600\n", "done 结果是 270\n"],
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer], client=client) as (agent, _, mic, _dial):
            await mic.feed(12, VOICE)
            await _until(lambda: agent.turn is not None and agent.turn.done() and agent.stats["steps"] >= 3)

            created = _created_texts(peer)
            goal_pins = [t for t in created if t == f"[Active voice goal]: {goal}"]
            assert len(goal_pins) == 1, f"Expected single [Active voice goal] pin on Step 1+, got: {created}"
            assert not any("[当前用户语音指令：" in t for t in created), created

            # Goal must be retired once the task completes so it never leaks to the next turn.
            assert agent.adapter._active_voice_goal == ""

            # ADR 0002: zero user transcript echoed to UI, zero task history leak, zero disk persistence.
            all_client_wire = json.dumps(client.all_events, ensure_ascii=False)
            assert goal not in all_client_wire
            assert recorded_tasks == []
            await agent.context.writes.join()
            assert agent.context.store.list_tasks(prefix=agent.context._prefix) == []
            assert agent.context.active_primary_goal_text == ""
            assert client.answers == ["结果是 270"]

            # Diagnostics stderr must remain content-free.
            stderr = capsys.readouterr().err
            assert goal not in stderr
            assert "15 乘 18" not in stderr

    asyncio.run(run())


def test_anchored_voice_goal_survives_high_water_pruning_and_retires_before_next_turn(monkeypatch):
    """Under aggressive high-water pruning (`max_hot_ws_turns=2, prune_high_water=3`), the pinned
    `[Active voice goal]` item ID must stay live through step 5 and then be deleted by ID before Turn 2."""

    async def run():
        goal = "用计算器算 15 乘 18"
        client = _client(monkeypatch)
        peer = _ItemTrackingNativeVadPeer(
            vad_replies=[
                {"transcript": goal, "reply": "click 300 600\n"},
                {"transcript": "现在几点", "reply": "done 现在是九点\n"},
            ],
            manual_replies=[
                "click 400 500\n",
                "click 600 400\n",
                "click 300 600\n",
                "done 270\n",
            ],
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer], client=client) as (agent, _, mic, _dial):
            agent.adapter.max_hot_ws_turns = 2
            agent.adapter.prune_high_water = 3

            await mic.feed(12, VOICE)
            await _until(lambda: agent.turn is not None and agent.turn.done() and agent.stats["steps"] >= 5)

            assert agent.adapter._ws_pruned_items > 0, "Expected high-water pruning to run during 5-step turn"
            goal_ids = [cid for cid, txt in peer.created_item_ids.items() if txt == f"[Active voice goal]: {goal}"]
            assert len(goal_ids) == 1, peer.created_item_ids
            goal_item_id = goal_ids[0]

            # Goal item MUST NOT be deleted during Turn 1 high-water pruning.
            t1_deleted = {ev.get("item_id") for ev in peer.sent if ev.get("type") == "conversation.item.delete"}
            assert goal_item_id not in t1_deleted
            assert agent.adapter._active_voice_goal == ""

            # Turn 2 must explicitly delete the retired pinned goal item by ID before Turn 2 runs.
            sent_before_t2 = len(peer.sent)
            peer._vad_triggered = False
            await mic.feed(12, VOICE)
            await _until(lambda: agent.stats["turns"] >= 2 and agent.turn.done())

            t2_events = peer.sent[sent_before_t2:]
            t2_created = [
                part.get("text", "")
                for ev in t2_events
                if ev.get("type") == "conversation.item.create"
                for part in (ev.get("item") or {}).get("content") or ()
                if isinstance(part, dict)
            ]
            t2_deleted = {ev.get("item_id") for ev in t2_events if ev.get("type") == "conversation.item.delete"}
            assert not any(f"[Active voice goal]: {goal}" in t for t in t2_created)
            assert agent.adapter._active_voice_goal == ""
            assert goal_item_id in t2_deleted, t2_deleted

    asyncio.run(run())


def test_sensitive_secret_resume_and_confirm_phrases_never_anchored_even_across_takeover_reconnect(monkeypatch):
    """Secrets/sensitive intents (including across takeover pause + WS reconnect), bare resume/approve
    phrases, and single-step turns must NEVER leak into `_active_voice_goal` or `_pinned_voice_transcript`."""

    async def run():
        # 1. Secret / sensitive voice ASR must never be anchored on Step 1+ OR survive takeover reconnect.
        for sensitive_asr, forbidden in (
            ("输入密码 MyS3cret!99", "MyS3cret!99"),
            ("填一下验证码 482910", "482910"),
            ("帮我输入银行卡密码", "银行卡密码"),
        ):
            hold_step1 = asyncio.Event()
            client = _client(monkeypatch)
            peer1 = _NativeVadPeer(
                vad_replies=[{"transcript": sensitive_asr, "reply": "click 500 500\n"}],
                manual_replies=["done 已完成\n"],
                hold_manual_event=hold_step1,
                vad_trigger_audio_bytes=3200,
            )
            peer2 = _NativeVadPeer(
                vad_replies=[{"transcript": "继续", "reply": "done 好的\n"}],
                vad_trigger_audio_bytes=3200,
            )
            async with _native_live(monkeypatch, [peer1, peer2], client=client) as (agent, _, mic, dial):
                await mic.feed(12, VOICE)
                await _until(lambda p=peer1: any(e["type"] == "response.create" for e in p.sent))
                # Take over mid-Step-1 to disconnect peer1 and force reconnect on peer2.
                await agent.takeover("input")
                await _until(lambda a=agent: not a._busy)
                assert agent.adapter._active_voice_goal == ""
                assert agent.adapter._pinned_voice_transcript == ""
                assert forbidden not in json.dumps(peer1.sent, ensure_ascii=False)

                await mic.feed(12, VOICE)
                await _until(lambda a=agent: a.stats["turns"] >= 2 and a.turn.done())
                assert dial.call_count == 2
                p2_wire = json.dumps(peer2.sent, ensure_ascii=False)
                assert forbidden not in p2_wire
                assert not any("[Active voice goal]:" in t for t in _created_texts(peer2))

        # 2. Spoken resume "继续" on a paused text goal must NEVER overwrite the active goal.
        client2 = _client(monkeypatch)
        peer2 = _NativeVadPeer(
            vad_replies=[{"transcript": "继续", "reply": "click 500 500\n"}],
            manual_replies=["done 继续完成\n"],
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer2], client=client2) as (agent, _, mic, _dial):
            agent.context.record_user_intent("整理季度财务表", source="text", persist=False)
            agent.context.set_primary_goal_status("paused", persist=False)
            agent._checkpoint_paused = True
            await mic.feed(12, VOICE)
            await _until(lambda: agent.turn is not None and agent.turn.done() and agent.stats["steps"] >= 2)
            created2 = _created_texts(peer2)
            assert not any("继续" in t and "[Active voice goal]:" in t for t in created2)

        # 3. Bare confirm approval phrase ("允许") and single-step turns must never leak into reminders/pins.
        client3 = _client(monkeypatch)
        peer3 = _NativeVadPeer(
            vad_replies=[{"transcript": "允许", "reply": "click 500 500\n"}],
            manual_replies=["done 已执行\n"],
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer3], client=client3) as (agent, _, mic, _dial):
            await mic.feed(12, VOICE)
            await _until(lambda: agent.turn is not None and agent.turn.done() and agent.stats["steps"] >= 2)
            created3 = _created_texts(peer3)
            assert not any("[Active voice goal]:" in t for t in created3)
            assert not any("[当前用户语音指令：允许]" in t for t in created3)

    asyncio.run(run())


def test_late_final_asr_arriving_after_step0_deltas_still_anchors_for_step1(monkeypatch):
    """When DashScope emits `transcription.completed` after Step 0's text delta (right before
    response.done), Step 1 must still receive the internal `[Active voice goal]` anchor."""

    class _LateAsrPeer(_NativeVadPeer):
        def _emit_vad_completion(self, spec):
            super()._emit_vad_completion(spec)
            events = [json.loads(self.inbox.get_nowait()) for _ in range(self.inbox.qsize())]
            completion = next(e for e in events if e["type"].endswith("transcription.completed"))
            events.remove(completion)
            events.insert(-1, completion)
            for ev in events:
                self.inbox.put_nowait(json.dumps(ev))

    async def run():
        goal = "打开计算器算 25 乘 16"
        client = _client(monkeypatch)
        peer = _LateAsrPeer(
            vad_replies=[{"transcript": goal, "reply": "click 300 600\n"}],
            manual_replies=["done 400\n"],
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer], client=client) as (agent, _, mic, _dial):
            await mic.feed(12, VOICE)
            await _until(lambda: agent.turn is not None and agent.turn.done() and agent.stats["steps"] >= 2)
            created = _created_texts(peer)
            assert f"[Active voice goal]: {goal}" in created
            assert agent.adapter._active_voice_goal == ""

    asyncio.run(run())


def test_unresumable_error_retires_anchored_voice_goal_while_checkpoint_pause_preserves_it(monkeypatch):
    """Fatal/incomplete unresumable turns must retire `_active_voice_goal`, whereas a
    checkpoint-paused turn hands off to `_pinned_voice_transcript` for '继续' resume across reconnect."""

    async def run():
        # Case A: Checkpoint pause (max_steps=2) preserves goal for resume across WS reconnect.
        goal_a = "算一下 15 乘 18 再加 9"
        client_a = _client(monkeypatch)
        peer_a1 = _NativeVadPeer(
            vad_replies=[{"transcript": goal_a, "reply": "click 300 600\n"}],
            manual_replies=["click 400 500\n"],
            vad_trigger_audio_bytes=3200,
        )
        peer_a2 = _NativeVadPeer(
            vad_replies=[{"transcript": "继续", "reply": "click 450 550\n"}],
            manual_replies=["done 279\n"],
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer_a1, peer_a2], client=client_a) as (agent, _, mic, dial):
            agent.max_steps = 2
            await mic.feed(12, VOICE)
            await _until(lambda: agent.turn is not None and agent.turn.done() and agent._checkpoint_paused)
            assert agent.adapter._active_voice_goal == ""
            assert agent.adapter._pinned_voice_transcript == goal_a
            assert agent.adapter.has_pinned_voice_goal

            await agent.adapter.disconnect_idle()
            agent.max_steps = 5
            await mic.feed(12, VOICE)
            await _until(lambda: agent.stats["turns"] >= 2 and agent.turn.done())
            assert dial.call_count == 2
            p2_created = _created_texts(peer_a2)
            assert any(goal_a in t and "Earlier voice goal" in t for t in p2_created), p2_created
            assert f"[Active voice goal]: {goal_a}" in p2_created, p2_created
            assert agent.adapter._active_voice_goal == ""

        # Case B: Non-resumable error (empty/invalid step with no checkpoint) retires anchored goal.
        goal_b = "打开计算器算 12 乘 13"
        client_b = _client(monkeypatch)
        peer_b = _NativeVadPeer(
            vad_replies=[{"transcript": goal_b, "reply": "click 300 600\n"}],
            manual_replies=["", ""],
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer_b], client=client_b) as (agent, _, mic, _dial):
            await mic.feed(12, VOICE)
            await _until(lambda: agent.turn is not None and agent.turn.done())
            assert not agent._checkpoint_paused
            assert agent.adapter._active_voice_goal == ""
            assert agent.adapter._pinned_voice_transcript == ""

    asyncio.run(run())


def test_abandoning_paused_voice_task_with_new_voice_task_retires_stale_pin_and_goal_item(monkeypatch):
    """P1-1: When a user abandons a checkpoint-paused pure-voice task and speaks a brand-new
    voice task that asks a disambiguation question on Step 0, the old pinned transcript & goal
    item must be retired and replaced by the new task's sanitized goal."""

    async def run():
        old_goal = "打开计算器算 15 乘 18"
        new_goal = "打开备忘录写今日待办"
        client = _client(monkeypatch)
        peer = _ItemTrackingNativeVadPeer(
            vad_replies=[
                {"transcript": old_goal, "reply": "click 300 600\n"},
                {"transcript": new_goal, "reply": "ask 写到哪个备忘录 | 工作 | 个人\n"},
            ],
            manual_replies=[
                "click 400 500\n",
                "click 500 500\n",
                "done 已写入工作备忘录\n",
            ],
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer], client=client) as (agent, _, mic, _dial):
            # Turn 1 hits checkpoint pause with old_goal pinned on warm WS.
            agent.max_steps = 2
            await mic.feed(12, VOICE)
            await _until(lambda: agent.turn is not None and agent.turn.done() and agent._checkpoint_paused)
            old_goal_ids = [
                cid for cid, txt in peer.created_item_ids.items() if txt == f"[Active voice goal]: {old_goal}"
            ]
            assert len(old_goal_ids) == 1
            old_goal_item_id = old_goal_ids[0]
            assert agent.adapter._pinned_voice_transcript == old_goal

            # Turn 2 abandons Turn 1 and asks a disambiguation question on Step 0.
            agent.max_steps = 5
            peer._vad_triggered = False
            await mic.feed(12, VOICE)
            await _until(lambda: agent.stats["turns"] >= 2 and agent.turn.done())
            assert agent._pending_ask_options == ["工作", "个人"]
            assert agent.adapter._pinned_voice_transcript == new_goal
            assert old_goal_item_id in agent.adapter._stale_pinned_ids

            # Turn 3 clicks "工作" -> must delete stale old_goal_item_id and carry new_goal (never old_goal).
            sent_before_t3 = len(peer.sent)
            await agent._run_utterance(None, "工作", text_input=True)
            t3_events = peer.sent[sent_before_t3:]
            t3_deleted = {ev.get("item_id") for ev in t3_events if ev.get("type") == "conversation.item.delete"}
            t3_texts = [
                part.get("text", "")
                for ev in t3_events
                if ev.get("type") == "conversation.item.create"
                for part in (ev.get("item") or {}).get("content") or ()
                if isinstance(part, dict)
            ]
            assert old_goal_item_id in t3_deleted
            assert any(new_goal in t for t in t3_texts), t3_texts
            assert not any(f"[Active voice goal]: {old_goal}" in t for t in t3_texts)

    asyncio.run(run())


def test_clicked_continue_on_pure_voice_task_hands_off_on_second_pause_for_reconnect(monkeypatch):
    """P1-2: Resuming a paused pure-voice task via clicked/typed '继续' (`text_input=True`) must
    still hand off `_active_voice_goal` -> `_pinned_voice_transcript` if Turn 2 pauses again."""

    async def run():
        goal = "打开计算器算 15 乘 18"
        client = _client(monkeypatch)
        peer1 = _NativeVadPeer(
            vad_replies=[{"transcript": goal, "reply": "click 300 600\n"}],
            manual_replies=["click 400 500\n", "click 450 550\n"],
            vad_trigger_audio_bytes=3200,
        )
        peer2 = _NativeVadPeer(
            vad_replies=[{"transcript": "继续", "reply": "done 270\n"}],
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer1, peer2], client=client) as (agent, _, mic, dial):
            agent.max_steps = 2
            await mic.feed(12, VOICE)
            await _until(lambda: agent.turn is not None and agent.turn.done() and agent._checkpoint_paused)
            assert agent.adapter._pinned_voice_transcript == goal

            # Turn 2 clicks "继续" (`text_input=True`) and hits max_steps=1 pause again!
            agent.max_steps = 1
            await agent._run_utterance(None, "继续", text_input=True)
            assert agent._checkpoint_paused is True
            assert agent.adapter._active_voice_goal == ""
            assert agent.adapter._pinned_voice_transcript == goal

            # Disconnect idle WS, then speak "继续" on peer2 -> Step 0 MUST see Earlier voice goal!
            await agent.adapter.disconnect_idle()
            agent.max_steps = 5
            await mic.feed(12, VOICE)
            await _until(lambda: agent.stats["turns"] >= 3 and agent.turn.done())
            assert dial.call_count == 2
            p2_created = _created_texts(peer2)
            assert any(goal in t and "Earlier voice goal" in t for t in p2_created), p2_created

    asyncio.run(run())


def test_mid_task_voice_barge_in_steering_keeps_original_goal_without_repeating_nudge(monkeypatch):
    """P1-3: Mid-task steering voice barge-in ('点上面那个') must preserve the original pure-voice
    goal as `[Active voice goal]` on Step 1+ and never repeat the steering remark as primary goal."""

    async def run():
        goal = "打开计算器算 15 乘 18"
        hold_step1 = asyncio.Event()
        client = _client(monkeypatch)
        peer1 = _NativeVadPeer(
            vad_replies=[{"transcript": goal, "reply": "click 300 600\n"}],
            manual_replies=["click 400 500\n"],
            hold_manual_event=hold_step1,
            vad_trigger_audio_bytes=3200,
        )
        peer2 = _NativeVadPeer(
            vad_replies=[{"transcript": "点上面那个", "reply": "click 300 400\n"}],
            manual_replies=["done 270\n"],
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer1, peer2], client=client) as (agent, _, mic, dial):
            await mic.feed(12, VOICE)
            await _until(lambda: any(e["type"] == "response.create" for e in peer1.sent))
            assert agent._busy is True

            # Mid-task voice barge-in interrupts Turn 1; Turn 2 runs 2 steps on peer2.
            await mic.feed(12, VOICE)
            await _until(lambda: agent.stats["turns"] >= 2 and agent.turn.done())
            assert dial.call_count == 2
            p2_created = _created_texts(peer2)
            assert any(goal in t and "Earlier voice goal" in t for t in p2_created), p2_created
            assert f"[Active voice goal]: {goal}" in p2_created, p2_created
            assert not any("[当前用户语音指令：点上面那个]" in t for t in p2_created), p2_created

    asyncio.run(run())


def test_spoken_disambiguation_option_preserves_original_voice_goal_on_step1(monkeypatch):
    """P1-4: Speaking a disambiguation option to an `ask` with options on a pure-voice task must
    preserve the original voice goal instead of replacing it with the option label on Step 1+."""

    async def run():
        goal = "打开微信给张三发消息"
        client = _client(monkeypatch)
        peer = _NativeVadPeer(
            vad_replies=[
                {"transcript": goal, "reply": "ask 有两个张三，发给哪一个？ | 张三（产品） | 张三（研发）\n"},
                {"transcript": "张三（产品）", "reply": "click 300 400\n"},
            ],
            manual_replies=["done 已打开张三（产品）对话\n"],
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer], client=client) as (agent, _, mic, _dial):
            await mic.feed(12, VOICE)
            await _until(lambda: agent.turn is not None and agent.turn.done())
            assert agent._pending_ask_options == ["张三（产品）", "张三（研发）"]
            assert agent._paused_voice_ask_goal == goal

            sent_before_t2 = len(peer.sent)
            peer._vad_triggered = False
            await mic.feed(12, VOICE)
            await _until(lambda: agent.stats["turns"] >= 2 and agent.turn.done() and agent.stats["steps"] >= 3)

            t2_created = [
                part.get("text", "")
                for ev in peer.sent[sent_before_t2:]
                if ev.get("type") == "conversation.item.create"
                for part in (ev.get("item") or {}).get("content") or ()
                if isinstance(part, dict)
            ]
            assert f"[Active voice goal]: {goal}" in t2_created, t2_created
            assert not any("[当前用户语音指令：张三（产品）]" in t for t in t2_created), t2_created
            assert agent._paused_voice_ask_goal == ""

            # ADR 0002: spoken choice & ask goal must NEVER persist into turn history / SQLite tasks.
            await agent.context.writes.join()
            assert not any(goal in (t.user_text or "") for t in agent.context._window_turns)
            assert not any("张三（产品）" in (t.user_text or "") for t in agent.context._window_turns)
            assert agent.context.store.list_tasks(prefix=agent.context._prefix) == []

        # Part 2 (P1-1): Explicit cancel_tools() / stop while idle clears `_paused_voice_ask_goal`.
        client_cancel = _client(monkeypatch)
        peer_cancel = _NativeVadPeer(
            vad_replies=[{"transcript": goal, "reply": "ask 有两个张三，发给哪一个？ | 张三（产品） | 张三（研发）\n"}],
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer_cancel], client=client_cancel) as (agent, _, mic, _dial):
            await mic.feed(12, VOICE)
            await _until(lambda: agent.turn is not None and agent.turn.done())
            assert agent._paused_voice_ask_goal == goal
            assert agent._has_resumable_voice_goal() is True
            agent.cancel_tools()
            assert agent._paused_voice_ask_goal == ""
            assert agent._has_resumable_voice_goal() is False

    asyncio.run(run())


def test_terminal_blocked_unknown_retire_goal_and_unwindowed_adapter_skips_pin(monkeypatch):
    """P2-1 & P2-2: Terminal 'blocked'/'unknown' outcomes must retire `_active_voice_goal`, and
    an unwindowed `QwenRealtimeAdapter` (`max_hot_ws_turns=None`) must not set `_active_voice_goal`."""

    async def run():
        # Case A: Readonly-blocked terminal outcome ("blocked") retires anchored goal.
        client_a = _client(monkeypatch)
        peer_a = _NativeVadPeer(
            vad_replies=[{"transcript": "只看不操作，帮我算一下当前屏幕结果", "reply": "wait 10\n"}],
            manual_replies=["click 300 400\n"],
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer_a], client=client_a) as (agent, _, mic, _dial):
            await mic.feed(12, VOICE)
            await _until(lambda: agent.turn is not None and agent.turn.done())
            assert agent.stats["readonly_blocks"] >= 1
            assert client_a.commands == []
            assert agent.adapter._active_voice_goal == ""
            assert agent.adapter._pinned_voice_transcript == ""

        # Case B: Unwindowed adapter (`max_hot_ws_turns=None`) skips `_active_voice_goal` so fallback runs.
        goal_b = "打开计算器算 15 乘 18"
        client_b = _client(monkeypatch)
        peer_b = _NativeVadPeer(
            vad_replies=[{"transcript": goal_b, "reply": "click 300 600\n"}],
            manual_replies=["done 270\n"],
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer_b], client=client_b) as (agent, _, mic, _dial):
            agent.adapter.max_hot_ws_turns = None
            await mic.feed(12, VOICE)
            await _until(lambda: agent.turn is not None and agent.turn.done() and agent.stats["steps"] >= 2)
            created_b = _created_texts(peer_b)
            assert not any("[Active voice goal]:" in t for t in created_b), created_b
            assert any(f"[当前用户语音指令：{goal_b}]" in t for t in created_b), created_b

    asyncio.run(run())
