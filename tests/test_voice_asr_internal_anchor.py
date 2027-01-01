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


def test_cancelled_and_failed_turns_skip_dialogue_history_and_ltm_updates(monkeypatch):
    """Track A-direct: Cancelled, failed, and errored turns must NOT pollute dialogue history or LTM."""

    async def run():
        # 1. Cancelled turn (voice barge-in / user stop mid-turn after mutating `type`) must skip dialogue & LTM writes.
        client_c = _client(monkeypatch)
        peer_c = _NativeVadPeer(
            vad_replies=[{"transcript": "帮我算一下十五乘十八", "reply": 'type "15*8"\n'}],
            manual_replies=["click 300 400\n", "done 270\n"],
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer_c], client=client_c) as (agent, _, mic, _dial):
            orig_dispatch = agent._dispatch_dsl

            async def cancel_on_step1(cmd, *args, **kwargs):
                res = await orig_dispatch(cmd, *args, **kwargs)
                if cmd.verb == "click":
                    agent._interrupt_reason = "user_stop"
                    agent._cancel_event.set()
                return res

            monkeypatch.setattr(agent, "_dispatch_dsl", cancel_on_step1)
            ltm_local_calls: list[dict] = []
            ltm_distill_calls: list[dict] = []
            monkeypatch.setattr(
                agent.context,
                "queue_ltm_local_update",
                lambda **kw: ltm_local_calls.append(kw) or False,
            )
            monkeypatch.setattr(
                agent,
                "_schedule_ltm_distillation",
                lambda **kw: ltm_distill_calls.append(kw),
            )

            await mic.feed(12, VOICE)
            await _until(lambda: agent.turn is not None and agent.turn.done())
            assert list(agent.context._dialogue_history) == []
            assert ltm_local_calls == []
            assert ltm_distill_calls == []

        # 2. Failed/errored turn (even after an earlier action in the turn) must skip dialogue & LTM writes,
        # while a later clean done turn DOES record.
        client_f = _client(monkeypatch)
        peer_f = _NativeVadPeer(
            vad_replies=[
                {"transcript": "打开不存在的应用", "reply": 'type "broken"\n'},
                {"transcript": "你好", "reply": "done 你好，有什么可以帮你？\n"},
            ],
            manual_replies=["open NonExistentApp\n"],
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer_f], client=client_f) as (agent, _, mic, _dial):
            orig_dispatch = agent._dispatch_dsl

            async def fail_open(cmd, *args, **kwargs):
                if cmd.verb == "open":
                    return "open_unavailable", "failed"
                return await orig_dispatch(cmd, *args, **kwargs)

            monkeypatch.setattr(agent, "_dispatch_dsl", fail_open)
            ltm_local_calls2: list[dict] = []
            monkeypatch.setattr(
                agent.context,
                "queue_ltm_local_update",
                lambda **kw: ltm_local_calls2.append(kw) or False,
            )
            monkeypatch.setattr(agent, "_schedule_ltm_distillation", lambda **kw: None)

            await mic.feed(12, VOICE)
            await _until(lambda: agent.turn is not None and agent.turn.done())
            assert list(agent.context._dialogue_history) == [], "failed turn must not pollute dialogue history"
            assert ltm_local_calls2 == [], "failed turn must not trigger LTM update"

            peer_f._vad_triggered = False
            await mic.feed(12, VOICE)
            await _until(lambda: agent.stats["turns"] >= 2 and agent.turn.done())
            assert len(agent.context._dialogue_history) == 1
            assert agent.context._dialogue_history[0].user_text == "你好"
            assert len(ltm_local_calls2) == 1

    asyncio.run(run())


def test_step1_recall_hint_uses_clean_goal_never_step_receipt(monkeypatch):
    """Track A-direct: Step 1+ `set_recall_hint` must pass the clean voice/text goal, never `[step N] ...`."""

    async def run():
        goal = "算一下15乘18"
        client = _client(monkeypatch)
        peer = _NativeVadPeer(
            vad_replies=[{"transcript": goal, "reply": "click 300 400\n"}],
            manual_replies=["done 270\n"],
            vad_trigger_audio_bytes=3200,
        )
        peer2 = _NativeVadPeer(
            vad_replies=[],
            manual_replies=["click 400 500\n", "done 已完成\n"],
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer, peer2], client=client) as (agent, _, mic, _dial):
            seen_queries: list[str] = []
            orig_hint = agent.context.set_recall_hint

            def spy_hint(*, query=None, frontmost_app=None):
                seen_queries.append(str(query or ""))
                return orig_hint(query=query, frontmost_app=frontmost_app)

            monkeypatch.setattr(agent.context, "set_recall_hint", spy_hint)

            await mic.feed(12, VOICE)
            await _until(lambda: agent.turn is not None and agent.turn.done() and agent.stats["steps"] >= 2)
            assert len(seen_queries) >= 2
            assert all(not q.startswith("[step ") for q in seen_queries), seen_queries
            assert all("dispatched_" not in q for q in seen_queries), seen_queries
            assert seen_queries[-1] == goal, seen_queries

            # Multi-step typed-text turn must also keep the clean user prompt on Step 1+.
            seen_queries.clear()
            assert agent.submit_text("把结果复制到备忘录") is True
            await _until(lambda: agent.stats["turns"] >= 2 and agent.turn.done() and agent.stats["steps"] >= 4)
            assert len(seen_queries) >= 2
            assert all(q == "把结果复制到备忘录" for q in seen_queries), seen_queries

    asyncio.run(run())


def test_typed_text_isolates_unrelated_task_even_when_voice_floor_is_none(monkeypatch):
    """Track A-direct: An unrelated typed-text task must isolate prior task state even if `voice_floor` is None."""

    async def run():
        client = _client(monkeypatch)
        peer = _NativeVadPeer(
            vad_replies=[],
            manual_replies=["done 昨天天气晴\n", "done 270\n"],
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer], client=client) as (agent, _, _mic, _dial):
            assert agent.context.voice_floor is None
            assert agent.submit_text("帮我查一下天气") is True
            await _until(lambda: agent.turn is not None and agent.turn.done())
            # Seed a prior-task failure & compacted note from Task 1 while voice_floor is still None.
            agent.context.queue_failure("click", "click 100 100", "stale_target")
            agent.context._compacted_summary = "- step 1: old weather task failed"
            assert agent.context.voice_floor is None

            # Brand-new unrelated typed-text Task 2 must isolate Task 1!
            assert agent.submit_text("打开计算器算 15 乘 18") is True
            await _until(lambda: agent.stats["turns"] >= 2 and agent.turn.done())
            assert agent.context.voice_floor is not None
            assert agent.context.retire_previous_items is True
            snap = agent.context.live_snapshot(include_compacted=True, include_goal=True)
            assert "old weather task failed" not in snap
            assert "click 100 100" not in snap

    asyncio.run(run())


def test_click_loop_monotonic_l0_to_l1_to_l2_never_ping_pongs_to_fullscreen(monkeypatch):
    """Track B-direct: Repeated zero-visual-change clicks must drill monotonically L0 -> L1 -> L2
    (and stay in L2), never bouncing L1 -> L0 fullscreen -> L1 ping-pong."""
    from freefall.types import Frame

    async def run():
        import pytest

        client = _client(monkeypatch)
        client.session.capabilities = ("frame.inspect", "frame.inspect.region", "seed.direct", "live")

        peer = _NativeVadPeer(
            vad_replies=[],
            manual_replies=[
                "click 500 500\n",  # Step 0 (L0 fullscreen) -> pre_click_roi or L0->L1
                "click 500 500\n",  # Step 1 (L1 ROI) -> dispatched_no_visual_change -> MUST drill L1 -> L2!
                "click 500 500\n",  # Step 2 (L2 ROI) -> dispatched_no_visual_change -> MUST stay in L2, NOT L0!
                "done ok\n",  # Step 3 (still L2 ROI)
            ],
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer], client=client) as (agent, _, _mic, _dial):
            import io
            from PIL import Image

            buf = io.BytesIO()
            Image.new("RGB", (1152, 640), (40, 44, 52)).save(buf, format="JPEG", quality=80)
            base_jpeg = buf.getvalue()
            # High-res display (2560x1440) with cruise frame (1152x640) so native ROI is eligible.
            cruise = Frame(
                jpeg=base_jpeg,
                width=1152,
                height=640,
                seq=10,
                t=1.0,
                meta={"display": 1, "region": [0, 0, 2560, 1440], "scale": 1.0, "meta_received": True},
            )
            client.session.ring.push(cruise)
            agent._latest_frame = cruise
            requested_regions: list[tuple[int, int, int, int]] = []
            roi_seq = [100]

            async def fake_request_roi(raw_f, req_region, *, authority=None):
                requested_regions.append(tuple(req_region))
                roi_seq[0] += 1
                agent._last_hires_status = "ok"
                roi_f = Frame(
                    jpeg=base_jpeg,
                    width=1152,
                    height=640,
                    seq=roi_seq[0],
                    t=raw_f.t + 0.05,
                    meta={
                        "display": 1,
                        "region": [0, 0, 2560, 1440],
                        "scale": 1.0,
                        "meta_received": True,
                        "crop_region": [float(v) for v in req_region],
                    },
                )
                return roi_f, raw_f

            async def fake_request_inspect(raw_f, *, authority=None):
                pytest.fail("click_loop inside native ROI must NOT bounce to fullscreen _request_inspect_frame")

            async def fake_dispatch(cmd, *args, **kwargs):
                if cmd.verb == "click":
                    return "dispatched_no_visual_change", "observe"
                if cmd.verb == "done":
                    return "done", "done"
                return "ok", "continue"

            monkeypatch.setattr(agent, "_request_roi_frame", fake_request_roi)
            monkeypatch.setattr(agent, "_request_inspect_frame", fake_request_inspect)
            monkeypatch.setattr(agent, "_dispatch_dsl", fake_dispatch)

            assert agent.submit_text("点击关闭按钮") is True
            await _until(lambda: agent.turn is not None and agent.turn.done())

            # Verify monotonic funnel progression with model-owned L1:
            # 1) requested_regions[0] = L1 ROI (from pre_click_roi on Step 0)
            # 2) requested_regions[1] = stays in crisp L1 on 1st miss (with local dead-click coords)
            # 3) requested_regions[2] = drills monotonically to L2 on 2nd miss at the exact same spot,
            #    NEVER bouncing back to L0 fullscreen!
            assert len(requested_regions) >= 3, requested_regions
            l1 = requested_regions[0]
            l1_stay = requested_regions[1]
            l2 = requested_regions[2]
            assert l1_stay == l1, f"expected 1st miss to stay at crisp L1: L1={l1}, stay={l1_stay}"
            assert l2[2] < l1[2] and l2[3] < l1[3], (
                f"expected L2 narrower than L1 on 2nd same-spot miss: L1={l1}, L2={l2}"
            )

    asyncio.run(run())


def test_roi_single_quantization_avoids_integer_norm_double_rounding():
    """Track B-direct: ROI local 0..1000 coords must map directly to full-screen pixels in ONE
    rounding step without intermediate integer 0..1000 quantization."""
    from freefall.live.qwen_direct import dsl_to_stardive_line
    from freefall.stardive.dsl import ActionCommand

    # Exact global norm = (312.5 + 417 * 0.24, 405.2 + 521 * 0.24) = (412.58, 530.24)
    # On 1920x1080: exact pixels = (792.1536, 572.6592) -> nearest integer = (792, 573).
    # Double-quantizing through integer 0..1000 gives round(412.58)=413 -> round(413*1.92)=793 (WRONG!).
    crop_region = (312.5, 405.2, 240.0, 240.0)
    local_click = ActionCommand(verb="click", args={"x": 417, "y": 521}, raw="click 417 521")
    line = dsl_to_stardive_line(local_click, 1920, 1080, crop_region=crop_region)
    assert line == "click 792 573", line

    # Also verify drag (2-point & polyline) and copy avoid intermediate 0..1000 rounding.
    local_drag = ActionCommand(
        verb="drag",
        args={"x1": 417, "y1": 521, "x2": 500, "y2": 600},
        raw="drag 417 521 500 600",
    )
    # x2 = 312.5 + 120.0 = 432.5 -> 432.5 * 1.92 = 830.4 -> 830 (old int round(432.5)=432 -> 829)
    # y2 = 405.2 + 144.0 = 549.2 -> 549.2 * 1.08 = 593.136 -> 593
    drag_line = dsl_to_stardive_line(local_drag, 1920, 1080, crop_region=crop_region)
    assert drag_line == "drag 792 573 830 593", drag_line

    # P2-1 regression: `crop_box` supplied without `crop_src_dim` must default to (width, height)
    # rather than silently treating crop-local coords as full-screen!
    box_click = ActionCommand(verb="click", args={"x": 500, "y": 500}, raw="click 500 500")
    assert dsl_to_stardive_line(box_click, 1920, 1080, crop_box=(0, 0, 480, 270)) == "click 240 135"


def test_round1_regressions_typed_continuations_secrets_roi_fallback_and_dialogue_hygiene(monkeypatch):
    """Round 1 adversarial review regressions:
    - P1-1: Open-ended `ask` answers, Gate 4 confirm replies, and `references_previous_answer` follow-ups
      preserve active task context without wiping WS items or hiding behind `voice_floor`.
    - P1-2: Secrets/sensitive typed inputs clear `_ltm_recall_query`; resumed tasks recall the original goal.
    - P1-3: `_request_roi_frame` returning None during `click_loop` drill resets cleanly to cruise (no blurry software crop).
    - P1-4: Partial unconfirmed ASR, unconfirmed `confirm_handoff`, and `sensitive_intent` turns skip dialogue/LTM writes."""
    from freefall.types import Frame

    async def run():
        # 1. P1-1: Open-ended `ask` (no options) -> typed answer preserves context + `references_previous_answer`
        client1 = _client(monkeypatch)
        peer1a = _NativeVadPeer(
            vad_replies=[], manual_replies=["ask 会议时间定在几点？\n"], vad_trigger_audio_bytes=3200
        )
        peer1b = _NativeVadPeer(vad_replies=[], manual_replies=["done 已安排下午三点\n"], vad_trigger_audio_bytes=3200)
        peer1c = _NativeVadPeer(
            vad_replies=[], manual_replies=["done 会议时长为30分钟\n"], vad_trigger_audio_bytes=3200
        )
        async with _native_live(monkeypatch, [peer1a, peer1b, peer1c], client=client1) as (agent, _, _mic, _dial):
            assert agent.submit_text("在日历新建会议") is True
            await _until(lambda: agent.turn is not None and agent.turn.done())
            assert agent._awaiting_ask_reply is True
            # Open-ended typed reply MUST NOT isolate or retire Turn 1 WS items!
            assert agent.submit_text("下午三点") is True
            await _until(lambda: agent.stats["turns"] >= 2 and agent.turn.done())
            assert agent.context.retire_previous_items is False
            assert agent.context.voice_floor is None

            # Follow-up referencing previous answer ("再详细一点") preserves context!
            assert agent.submit_text("再详细一点") is True
            await _until(lambda: agent.stats["turns"] >= 3 and agent.turn.done())
            assert agent.context.retire_previous_items is False

        # 2. P1-2 & P1-4: Sensitive typed turn clears `_ltm_recall_query` and skips dialogue/LTM writes.
        client2 = _client(monkeypatch)
        peer2 = _NativeVadPeer(
            vad_replies=[],
            manual_replies=["done 已完成\n"],
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer2], client=client2) as (agent, _, _mic, _dial):
            assert agent.submit_text("输入密码 MyS3cret!99") is True
            await _until(lambda: agent.turn is not None and agent.turn.done())
            assert agent.context._ltm_recall_query == ""
            assert list(agent.context._dialogue_history) == []

        # 3. P1-3: `_request_roi_frame` returning None during `click_loop` drill falls back cleanly to cruise
        # without software-cropping the low-res cruise frame into a tiny L2 patch.
        client3 = _client(monkeypatch)
        client3.session.capabilities = ("frame.inspect", "frame.inspect.region", "seed.direct", "live")
        peer3 = _NativeVadPeer(
            vad_replies=[],
            manual_replies=["click 500 500\n", "click 500 500\n", "done ok\n"],
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer3], client=client3) as (agent, _, _mic, _dial):
            import io
            from PIL import Image

            buf = io.BytesIO()
            Image.new("RGB", (1152, 640), (40, 44, 52)).save(buf, format="JPEG", quality=80)
            base_jpeg = buf.getvalue()
            cruise = Frame(
                jpeg=base_jpeg,
                width=1152,
                height=640,
                seq=10,
                t=1.0,
                meta={"display": 1, "region": [0, 0, 2560, 1440], "scale": 1.0, "meta_received": True},
            )
            client3.session.ring.push(cruise)
            agent._latest_frame = cruise
            roi_calls = [0]

            async def fail_on_l2_roi(raw_f, req_region, *, authority=None):
                roi_calls[0] += 1
                if roi_calls[0] == 1:
                    agent._last_hires_status = "ok"
                    return (
                        Frame(
                            jpeg=base_jpeg,
                            width=1152,
                            height=640,
                            seq=101,
                            t=raw_f.t + 0.05,
                            meta={
                                "display": 1,
                                "region": [0, 0, 2560, 1440],
                                "scale": 1.0,
                                "meta_received": True,
                                "crop_region": [float(v) for v in req_region],
                            },
                        ),
                        raw_f,
                    )
                # Second call (L1->L2 click_loop drill) fails -> must fall back cleanly to full cruise!
                agent._last_hires_status = "timeout"
                return None, raw_f

            async def fake_dispatch(cmd, *args, **kwargs):
                if cmd.verb == "click":
                    return "dispatched_no_visual_change", "observe"
                if cmd.verb == "done":
                    return "done", "done"
                return "ok", "continue"

            monkeypatch.setattr(agent, "_request_roi_frame", fail_on_l2_roi)
            monkeypatch.setattr(agent, "_dispatch_dsl", fake_dispatch)
            seen_crops: list[object] = []
            orig_start_turn = agent.context.start_turn

            def spy_start_turn(*args, **kwargs):
                fr = kwargs.get("frame")
                seen_crops.append((fr.crop_region if fr else None, fr.crop_box if fr else None))
                return orig_start_turn(*args, **kwargs)

            monkeypatch.setattr(agent.context, "start_turn", spy_start_turn)

            assert agent.submit_text("点击关闭按钮") is True
            await _until(lambda: agent.turn is not None and agent.turn.done())
            assert roi_calls[0] >= 2
            # Step 2 (after failed L2 ROI request) must NOT have a software crop_region or crop_box!
            assert seen_crops[2] == (None, None), seen_crops
            assert seen_crops[-1] == (None, None), seen_crops

        # 4. P1-1b & R2-P1/P2: Gate 4 confirm reply ("允许") preserves context (exercising real step_count > 0),
        # while abandoning an optioned `ask`, abandoning a Gate 4 `confirm_handoff`, or cancelling an open `ask`
        # with `cancel_tools()` all isolate a brand-new unrelated typed task.
        from freefall.live.qwen_direct import _PendingConfirm
        from freefall.stardive.dsl import ActionCommand

        client4 = _client(monkeypatch)
        peer4a = _NativeVadPeer(vad_replies=[], manual_replies=["done 已发送\n"], vad_trigger_audio_bytes=3200)
        peer4b = _NativeVadPeer(
            vad_replies=[], manual_replies=["ask 发给谁？ | 张三 | 李四\n"], vad_trigger_audio_bytes=3200
        )
        peer4c = _NativeVadPeer(vad_replies=[], manual_replies=["done 270\n"], vad_trigger_audio_bytes=3200)
        peer4d = _NativeVadPeer(vad_replies=[], manual_replies=["done 北京晴\n"], vad_trigger_audio_bytes=3200)
        peer4e = _NativeVadPeer(vad_replies=[], manual_replies=["ask 几点开始？\n"], vad_trigger_audio_bytes=3200)
        peer4f = _NativeVadPeer(vad_replies=[], manual_replies=["done 已完成\n"], vad_trigger_audio_bytes=3200)
        async with _native_live(monkeypatch, [peer4a, peer4b, peer4c, peer4d, peer4e, peer4f], client=client4) as (
            agent,
            _,
            _mic,
            _dial,
        ):
            retire_flags_at_stream: list[bool] = []
            orig_stream_turn = agent.adapter.stream_turn

            def spy_stream_turn(*args, **kwargs):
                retire_flags_at_stream.append(bool(agent.context.retire_previous_items))
                return orig_stream_turn(*args, **kwargs)

            monkeypatch.setattr(agent.adapter, "stream_turn", spy_stream_turn)

            agent.context._step_counter = 2
            assert agent.context.step_count == 2
            agent.context.queue_goal("给张三发微信", "active", source="text")
            agent._pending_confirm = _PendingConfirm(
                token="cfm_abc123",
                summary="发送消息",
                cmd=ActionCommand(verb="click", args={"x": 500, "y": 500}, raw="click 500 500"),
                line="click 320 200",
                mode="drive",
                sensitive_intent=True,
                goal_text="给张三发微信",
            )
            agent._pending_ask_options = []
            assert agent.submit_text("允许") is True
            await _until(lambda: agent.turn is not None and agent.turn.done())
            assert retire_flags_at_stream[-1] is False
            assert agent.context.voice_floor is None

            # Abandoning an optioned `ask` with an unrelated text task MUST isolate!
            assert agent.submit_text("发年报") is True
            await _until(lambda: agent.stats["turns"] >= 2 and agent.turn.done())
            assert agent._pending_ask_options == ["张三", "李四"]
            assert agent._awaiting_ask_reply is False
            floor_before = agent.context.step_count
            assert agent.submit_text("打开计算器算 15 乘 18") is True
            await _until(lambda: agent.stats["turns"] >= 3 and agent.turn.done())
            assert retire_flags_at_stream[-1] is True
            assert agent.context.voice_floor is not None and agent.context.voice_floor >= floor_before

            # Abandoning a Gate 4 `confirm_handoff` (with goal.status == "asked") MUST isolate!
            agent.context.voice_floor = None
            agent.context.queue_goal("给张三转账", "asked", source="text")
            agent._pending_confirm = _PendingConfirm(
                token="cfm_def456",
                summary="确认转账",
                cmd=ActionCommand(verb="click", args={"x": 500, "y": 500}, raw="click 500 500"),
                line="click 320 200",
                mode="drive",
                sensitive_intent=True,
                goal_text="给张三转账",
            )
            assert agent.submit_text("帮我查一下今天北京天气") is True
            await _until(lambda: agent.stats["turns"] >= 4 and agent.turn.done())
            assert retire_flags_at_stream[-1] is True
            assert agent.context.voice_floor is not None

            # Cancelling an open-ended `ask` via `cancel_tools()` clears `_awaiting_ask_reply`; next unrelated task isolates!
            agent.context.voice_floor = None
            assert agent.submit_text("新建日程") is True
            await _until(lambda: agent.stats["turns"] >= 5 and agent.turn.done())
            assert agent._awaiting_ask_reply is True
            agent.cancel_tools()
            assert agent._awaiting_ask_reply is False
            assert agent.submit_text("打开记事本") is True
            await _until(lambda: agent.stats["turns"] >= 6 and agent.turn.done())
            assert retire_flags_at_stream[-1] is True
            assert agent.context.voice_floor is not None

    asyncio.run(run())


def test_self_quit_and_spoken_fallback_confirm_isolation_parity(monkeypatch):
    """Verify #1025 + #1042 interaction boundaries:
    1) `_sanitize_internal_voice_goal` never pins self-quit utterances;
    2) `spoken_fallback=True` uses spoken confirm rules (`confirm_text_input=False`) so valid spoken
       approvals preserve task context and rejected casual replies on `quit_self` isolate;
    3) self-quit fast-lane / confirmation clears `_awaiting_ask_reply` and `_paused_voice_ask_goal`.
    """
    from freefall.live.qwen_direct import _PendingConfirm, _sanitize_internal_voice_goal
    from freefall.stardive.dsl import ActionCommand

    assert _sanitize_internal_voice_goal("退出你自己") == ""
    assert _sanitize_internal_voice_goal("退出 StarDive") == ""
    assert _sanitize_internal_voice_goal("用计算器算15乘18") == "用计算器算15乘18"

    async def run():
        client = _client(monkeypatch)
        peer1 = _NativeVadPeer(vad_replies=[], manual_replies=["done 已删掉\n"], vad_trigger_audio_bytes=3200)
        peer2 = _NativeVadPeer(vad_replies=[], manual_replies=["done 已打开\n"], vad_trigger_audio_bytes=3200)
        async with _native_live(monkeypatch, [peer1, peer2], client=client) as (agent, _, _mic, _dial):
            agent.s.capabilities.add("app.quit")
            agent.s.owner = True
            agent.s.owner_proof = "owner-proof-test"
            # 1) Self-quit fast-lane clears `_awaiting_ask_reply` and `_paused_voice_ask_goal`.
            agent._awaiting_ask_reply = True
            agent._paused_voice_ask_goal = "帮我算 15 乘 18"
            agent.context.queue_goal("帮我算 15 乘 18", "asked", source="voice")
            await agent.run_text_once("退出 StarDive")
            assert agent._awaiting_ask_reply is False
            assert agent._paused_voice_ask_goal == ""
            assert agent._pending_confirm is not None and agent._pending_confirm.cmd.verb == "quit_self"

            # 2) Spoken-fallback approval (`删掉吧`) on non-quit Gate 4 confirm keeps active task context!
            agent._pending_confirm = _PendingConfirm(
                token="cfm_del_1",
                summary="删除文件",
                cmd=ActionCommand(verb="click", args={"x": 500, "y": 500}, raw="click 500 500"),
                line="click 320 200",
                mode="drive",
                sensitive_intent=True,
                goal_text="删除临时文件",
            )
            agent.context._step_counter = 2
            agent.context.voice_floor = None
            agent.context.queue_goal("删除临时文件", "active", source="text")
            agent.context.retire_previous_items = False
            assert agent.submit_text("删掉吧", spoken_fallback=True) is True
            await _until(lambda: agent.turn is not None and agent.turn.done())
            assert agent.context.voice_floor is None

            # 3) Spoken-fallback casual `"好的"` while `quit_self` is pending is NOT a valid self-quit approval,
            #    so it must isolate as a new unrelated turn instead of skipping isolation!
            agent._pending_confirm = _PendingConfirm(
                token="cfm_quit_1",
                summary="退出 StarDive",
                cmd=ActionCommand(verb="quit_self", args={}, raw="quit_self"),
                line="quit_self",
                mode="drive",
                sensitive_intent=False,
                goal_text="退出 StarDive",
            )
            agent.context._step_counter = 4
            agent.context.voice_floor = None
            agent.context.queue_goal("打开计算器", "active", source="text")
            retire_seen: list[bool] = []
            orig_stream = agent.adapter.stream_turn

            def _spy(*args, **kwargs):
                retire_seen.append(bool(agent.context.retire_previous_items))
                return orig_stream(*args, **kwargs)

            monkeypatch.setattr(agent.adapter, "stream_turn", _spy)
            assert agent.submit_text("好的", spoken_fallback=True) is True
            await _until(lambda: agent.stats["turns"] >= 2 and agent.turn.done())
            assert retire_seen and retire_seen[-1] is True
            assert agent.context.voice_floor is not None

    asyncio.run(run())
