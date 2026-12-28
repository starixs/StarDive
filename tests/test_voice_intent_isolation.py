"""Exercise the real audio -> WS -> dispatch boundary with synthetic data only."""

import asyncio
import json

import pytest
import brain_host

from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent, _LiveContext
from freefall.server.session import Session
from freefall.stardive.adapters.qwen_realtime import QwenRealtimeAdapter
from freefall.stardive.context import ColdMemoryStore
from freefall.stardive.memory_policy import MANAGED_DB_FILENAME
from test_memory_protocol_convergence import _FakeWS
from test_qwen_native_vad import VOICE, _native_live, _NativeVadPeer, _RecordingClient, _until


def test_disable_keeps_both_databases_and_clear_is_explicit(tmp_path):
    s = Session(Config(data_dir=str(tmp_path), stt="none", provider="fake:scripted"), _FakeWS())
    s.owner = True
    path = tmp_path / MANAGED_DB_FILENAME
    legacy = tmp_path / "fastbrain-memory.sqlite"
    legacy.write_bytes(b"old sealed data")
    store = ColdMemoryStore(path, encrypt=True)
    store.upsert_task("scope/voice_goal", "Previous", "paused")
    store.close()
    s.set_memory("Recent tasks (newest first): hidden", enabled=True)
    s.set_memory("", enabled=False)
    assert not s.memory_on and not s.live_context()
    assert legacy.read_bytes() == b"old sealed data"
    s.set_memory("", enabled=True)
    store = ColdMemoryStore(path, encrypt=True)
    assert len(store.list_tasks(prefix="scope/")) == 1
    store.close()
    s.set_memory("", enabled=False, clear=True)
    assert not legacy.exists()
    store = ColdMemoryStore(path, encrypt=True)
    assert not store.list_tasks(prefix="scope/")
    store.close()


def test_disable_live_drops_access_and_queued_writes_without_erasing(tmp_path):
    async def run():
        s = Session(Config(data_dir=str(tmp_path), stt="none", provider="fake:scripted"), _FakeWS())
        s.owner = True
        s.set_memory("", enabled=True)
        a = s.live = QwenDirectLiveAgent(s, adapter=QwenRealtimeAdapter("offline"))
        await a.start()
        try:
            a.context.queue_goal("Previous", "paused")
            await a.context.writes.join()
            a.context.queue_goal("Queued", "active")
            s.set_memory("", enabled=False)
            await a.context.writes.join()
            assert not a.context.active_primary_goal_text
            assert not a.context._persistence_enabled
            assert a.context.vfs_list()["error"] == "memory_disabled"
            assert a.context.store.list_tasks(prefix=a.context._prefix)[0]["title"] == "Previous"
            a.context.queue_note("PrivatePeriod")
            a.context.queue_goal("PrivatePeriod", "active")
            disabled_generation = a.context.revoke_generation
            s.set_memory("", enabled=True)
            assert a.context.revoke_generation > disabled_generation
            assert not a.context._note_log_tail and "PrivatePeriod" not in a.context._voice_goal
            assert a.context.active_primary_goal_text == "Previous"
            legacy = tmp_path / "fastbrain-memory.sqlite"
            legacy.write_bytes(b"legacy")
            s.set_memory("", enabled=True, clear=True)
            await a.context.writes.join()
            assert not a.context.store.list_tasks(prefix=a.context._prefix)
            assert not legacy.exists()
            a.context.queue_goal("AfterClear", "active")
            await a.context.writes.join()
            assert a.context.store.list_tasks(prefix=a.context._prefix)[0]["title"] == "AfterClear"
        finally:
            await a.close()

    asyncio.run(run())


def _client(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")
    client = _RecordingClient()
    s = client.session
    s.platform, s.capture_mode, s.target_app = "macos", "screen", None
    s.set_memory("Stated preferences: CompactStyle\nRecent tasks (newest first): open MemoApp", enabled=True)
    return client


def test_new_voice_has_preferences_but_no_recovered_task(monkeypatch, tmp_path):
    async def run():
        peer = _NativeVadPeer(vad_replies=[{"transcript": "现在几时", "reply": "done ok\n"}])
        async with _native_live(monkeypatch, [peer], client=_client(monkeypatch)) as (a, _, mic, _dial):
            store = ColdMemoryStore(tmp_path / "test.sqlite", encrypt=False)
            store.write_file(
                "audit/vfs/.checkpoint.json",
                json.dumps(dict(step_counter=23, live_actions=["[step 22] open PriorApp -> dispatched"])),
                redact=False,
            )
            store.write_file("audit/vfs/compacted.md", "HistoryTitle")
            store.upsert_task("audit/voice_goal", "DormantGoal", "paused")
            a.context.store.close()
            a.context = _LiveContext(store=store, scope_key="audit", system_prompt=a.context.system_prompt)
            await mic.feed(12, VOICE)
            await _until(lambda: a.turn is not None and a.turn.done())
            messages = json.dumps([e["item"] for e in peer.sent if e["type"] == "conversation.item.create"])
            assert "CompactStyle" in messages
            for marker in ("MemoApp", "PriorApp", "HistoryTitle", "DormantGoal"):
                assert marker not in messages

    asyncio.run(run())


@pytest.mark.parametrize(
    ("text", "reply", "dispatch"),
    [
        ("打开", "open OldApp", False),
        ("打开", "click 500 500", False),
        ("打开 NewApp", "open OldApp", False),
        ("打开 NewApp", "open NewApp", True),
        ("点一下", "click 500 500", True),
        ("点击这里", "click 500 500", True),
        ("打开 NewApp，然后打开 OldApp", "open NewApp", True),
    ],
)
def test_native_intent_before_dispatch(monkeypatch, text, reply, dispatch):
    async def run():
        peer = _NativeVadPeer(vad_replies=[{"transcript": text, "reply": reply + "\ndone ok\n"}])
        async with _native_live(monkeypatch, [peer], client=_client(monkeypatch)) as (a, client, mic, _dial):
            await mic.feed(12, VOICE)
            await _until(lambda: a.turn is not None and a.turn.done())
            assert bool(client.commands) is dispatch
            if not dispatch:
                assert any("？" in ans for ans in client.answers)
                assert "ok" not in client.answers

    asyncio.run(run())


def test_completed_socket_items_retire_before_next_audio(monkeypatch):
    async def run():
        peer = _NativeVadPeer(
            vad_replies=[
                {"transcript": "画面上有什么", "reply": "done FirstAnswer\n"},
                {"transcript": "介绍一下今天的天气", "reply": "done SecondAnswer\n"},
            ]
        )
        async with _native_live(monkeypatch, [peer], client=_client(monkeypatch)) as (a, _, mic, dial):
            await mic.feed(12, VOICE)
            await _until(lambda: a.turn is not None and a.turn.done())
            before = len(peer.sent)
            peer._vad_triggered = False  # Simulate a new server speech onset on the warm socket.
            ids = set(a.adapter._ws_turn_items[-1].item_ids)
            await mic.feed(12, VOICE)
            await _until(lambda: a.stats["turns"] == 2 and a.turn.done())
            events = peer.sent[before:]
            idx = next(i for i, e in enumerate(events) if e["type"] == "input_audio_buffer.append")
            assert ids and ids <= {e["item_id"] for e in events[:idx] if e["type"] == "conversation.item.delete"}
            assert dial.call_count == 1

    asyncio.run(run())


@pytest.mark.parametrize("resume", [False, True])
def test_explicit_history_only_after_current_voice(monkeypatch, resume):
    async def run():
        text = "继续" if resume else "上次我让你打开了什么"
        peer = _NativeVadPeer(
            vad_replies=[{"transcript": text, "reply": "click 500 500\n"}], manual_replies=["done Confirmed\n"]
        )
        async with _native_live(monkeypatch, [peer], client=_client(monkeypatch)) as (a, client, mic, _):
            if resume:
                a.context._hydrated = True
                a.context.record_user_intent("SuspendedGoal", source="text", persist=False)
                a.context.set_primary_goal_status("paused", persist=False)
            await mic.feed(12, VOICE)
            await _until(lambda: a.turn is not None and a.turn.done())
            idx = next(i for i, e in enumerate(peer.sent) if e["type"] == "input_audio_buffer.append")
            marker = "SuspendedGoal" if resume else "MemoApp"
            assert marker not in json.dumps(peer.sent[:idx])
            assert marker in json.dumps(peer.sent[idx:])
            assert not client.commands
            assert "Confirmed" in client.answers

    asyncio.run(run())


def test_voice_diagnostics_are_content_free(monkeypatch, tmp_path, capsys):
    from freefall.audio.mic_calibration import AudioEvalLog

    log = AudioEvalLog(
        tmp_path / "audio.jsonl",
        meta=dict(
            mic_uid="private-device",
            device_name="Built-in",
            calibrated=False,
            sensitivity_mode="auto",
            vad_backend="injected",
        ),
    )

    async def run():
        peer = _NativeVadPeer(vad_replies=[{"transcript": "打开 NewApp", "reply": "open OldApp\n"}])
        async with _native_live(monkeypatch, [peer], client=_client(monkeypatch)) as (a, _, mic, _):
            a.native_vad.audio_eval = log
            await mic.feed(12, VOICE)
            await _until(lambda: a.turn is not None and a.turn.done())
            return a._trace_sid

    sid = asyncio.run(run())
    raw = log.path.read_text()
    trace = capsys.readouterr().err
    assert "intent=target_conflict" in trace and "context=independent" in trace
    row = next(r for r in map(json.loads, raw.splitlines()) if r["kind"] == "utterance")
    assert row["trace_sid"] == sid
    assert row["close_reason"] == "native_semantic_vad_ec"
    assert all(s not in raw + trace for s in ("NewApp", "OldApp", "MemoApp", "private-device"))


def test_no_retroactive_save_when_starting_with_memory_disabled(tmp_path):
    async def run():
        s = Session(Config(data_dir=str(tmp_path), stt="none", provider="fake:scripted"), _FakeWS())
        s.owner = True
        s.set_memory("", enabled=False)
        a = s.live = QwenDirectLiveAgent(s, adapter=QwenRealtimeAdapter("offline"))
        await a.start()
        try:
            a.context.queue_note("DisabledNote")
            a.context.queue_goal("DisabledGoal", "active")
            await a.context.writes.join()
            s.set_memory("", enabled=True)
            await a.context.writes.join()
            assert not a.context.store.list_tasks(prefix=a.context._prefix)
            assert "DisabledNote" not in (a.context.store.read_file(a.context._prefix + "vfs/notes.md") or "")
        finally:
            await a.close()

    asyncio.run(run())


def test_history_references_are_not_calendar_queries():
    from freefall.stardive.intent import references_history

    assert not references_history("告诉我昨天的天气")
    assert not references_history("切到上一个标签页")
    assert references_history("打开昨天那个")
    assert references_history("上次我让你打开了什么")


def test_manual_weak_audio_and_valid_short_command(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")
    from test_stardive_readonly import _WirePeer, _WireTurn, _RecordingClient as ManualClient
    from unittest.mock import AsyncMock
    from freefall.stardive.adapters import qwen_realtime

    async def run():
        peer = _WirePeer(
            [
                _WireTurn(deltas=["open OldApp\n"]),
                _WireTurn(deltas=["click 500 500\n"]),
                _WireTurn(deltas=["done ok\n"]),
            ]
        )
        monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))
        client = ManualClient()
        a = client.session.live = QwenDirectLiveAgent(client.session, adapter=QwenRealtimeAdapter("offline"))
        await a.start()
        try:
            client.frame(1)
            await a._run_utterance(bytes(1230 * 32), voiced_ms=180, skip_fast_lane=True)
            assert not client.commands and "？" in client.agent_texts[-1]
            assert "OldApp" not in a.context._window_turns[-1].assistant_text
            await a._run_utterance(bytes(1230 * 32), voiced_ms=180, local_transcript="点这里", skip_fast_lane=True)
            assert client.commands == ["click 320 200"]
        finally:
            await a.close()

    asyncio.run(run())


def test_incomplete_request_does_not_destroy_resume_or_repeat_bad_prediction(monkeypatch):
    async def run():
        peer = _NativeVadPeer(
            vad_replies=[
                {"transcript": "打开", "reply": "open WrongApp\n"},
                {"transcript": "继续", "reply": "open WrongApp\n"},
            ],
            manual_replies=["done Resumed\n"],
        )
        async with _native_live(monkeypatch, [peer], client=_client(monkeypatch)) as (a, client, mic, _):
            a.context._hydrated = True
            a.context.record_user_intent("SavedGoal", source="text", persist=False)
            a.context.set_primary_goal_status("paused", persist=False)
            await mic.feed(12, VOICE)
            await _until(lambda: a.turn is not None and a.turn.done())
            assert a.context.active_primary_goal_text == "SavedGoal"
            assert "WrongApp" not in a.context._window_turns[-1].assistant_text
            peer._vad_triggered = False
            await mic.feed(12, VOICE)
            await _until(lambda: a.stats["turns"] == 2 and a.turn.done())
            assert not client.commands and "Resumed" in client.answers
            assert "SavedGoal" in json.dumps(peer.sent)
            assert (
                len([e for e in peer.sent if e["type"] == "conversation.item.delete" and "vad_out" in e["item_id"]])
                == 2
            )

    asyncio.run(run())


@pytest.mark.parametrize("followup", ["click 500 500", "type secret", "load_history 1"])
def test_single_app_request_cannot_expand_to_screen_or_history_action(monkeypatch, followup):
    from test_stardive_readonly import _run_turns, _WireTurn

    brain_host.as_brain_host(monkeypatch, "macos")
    client, _, _ = asyncio.run(
        _run_turns(
            monkeypatch,
            [
                _WireTurn(transcript="打开 Translate", deltas=["open Translate\n"]),
                _WireTurn(deltas=[followup + "\n"]),
                _WireTurn(deltas=["done Unrequested\n"]),
            ],
        )
    )
    assert client.commands == ['open "Translate"']
    assert "Unrequested" not in client.agent_texts
    assert any("？" in x for x in client.agent_texts)


def test_followup_only_gets_last_answer_without_task_list(monkeypatch):
    async def run():
        peer = _NativeVadPeer(
            vad_replies=[
                {"transcript": "解释一下这个图", "reply": "done FirstAnswer\n"},
                {"transcript": "再详细一点", "reply": "open WrongApp\n"},
            ],
            manual_replies=["done Explanation\n"],
        )
        async with _native_live(monkeypatch, [peer], client=_client(monkeypatch)) as (a, client, mic, _):
            await mic.feed(12, VOICE)
            await _until(lambda: a.turn is not None and a.turn.done())
            before = len(peer.sent)
            peer._vad_triggered = False
            await mic.feed(12, VOICE)
            await _until(lambda: a.stats["turns"] == 2 and a.turn.done())
            sent = json.dumps(peer.sent[before:])
            assert not client.commands and "Explanation" in client.answers
            assert "FirstAnswer" in sent and "MemoApp" not in sent

    asyncio.run(run())


@pytest.mark.parametrize("final", [True, False])
def test_late_or_partial_asr_cannot_authorize_wrong_app(monkeypatch, final):
    class DelayedTranscriptPeer(_NativeVadPeer):
        def _emit_vad_completion(self, spec):
            super()._emit_vad_completion(spec)
            events = [json.loads(self.inbox.get_nowait()) for _ in range(self.inbox.qsize())]
            completion = next(e for e in events if e["type"].endswith("transcription.completed"))
            events.remove(completion)
            if final:
                events.insert(-1, completion)
            for event in events:
                self.inbox.put_nowait(json.dumps(event))

    async def run():
        peer = DelayedTranscriptPeer(vad_replies=[{"transcript": "打开 NewApp", "reply": "open WrongApp\n"}])
        async with _native_live(monkeypatch, [peer], client=_client(monkeypatch)) as (a, client, mic, _):
            await mic.feed(12, VOICE)
            await _until(lambda: a.turn is not None and a.turn.done())
            assert not client.commands and any("？" in ans for ans in client.answers)

    asyncio.run(run())


def test_manual_recall_is_transient_and_rollover_does_not_replay(monkeypatch):
    from test_qwen_direct_session import _StubAdapter

    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        client = _client(monkeypatch)
        adapter = _StubAdapter(["done OldReply\n", "done OtherReply\n", "done CurrentReply\n", "done HistoryReply\n"])
        a = client.session.live = QwenDirectLiveAgent(client.session, adapter=adapter, db_path=":memory:")
        a.context.policy.max_hot_images = 1
        a.context.policy.max_turns_before_compact = 2
        await a.start()
        try:
            client.frame(1)
            for text in ("第一个问题", "第二个问题", "第三个问题", "上次我让你打开了什么"):
                await a._run_utterance(bytes(640), local_transcript=text, skip_fast_lane=True)
            assert a.context.compactions
            assert "OldReply" not in adapter.turn_texts[2]
            assert "MemoApp" in adapter.turn_texts[3]
            assert "MemoApp" not in a.context._window_turns[-1].user_text
        finally:
            await a.close()

    asyncio.run(run())


def test_manual_preview_predating_explicit_recall_is_discarded(monkeypatch):
    from unittest.mock import AsyncMock
    from freefall.live.qwen_duplex import QwenDuplex, Speech

    async def run():
        client = _client(monkeypatch)
        client.frame(1)
        a = QwenDirectLiveAgent(client.session, adapter=QwenRealtimeAdapter("offline"), db_path=":memory:")
        duplex = QwenDuplex(a, None, None, None)
        speech = Speech(authority=a._capture_authority(), key=(1, "1"), onset=0.0, busy=False)
        speech.preview = asyncio.create_task(asyncio.sleep(0, result=["open OldApp\n"]))
        speech.sent = 640
        speech.frame = client.session.ring.newest()
        duplex.active = speech
        monkeypatch.setattr(duplex, "retire", AsyncMock())
        try:
            await duplex.prepare_preview(context_changed=True)
            assert not speech.preview and not speech.sent
            duplex.retire.assert_awaited_once()
        finally:
            await a.close()

    asyncio.run(run())


def test_text_resume_keeps_voice_floor_and_blocks_ancient_sqlite_leak(monkeypatch):
    """Typing '继续' after an active voice task must keep voice_floor so ancient pre-task failures/compacted lines do not flood in."""

    async def run():
        client = _client(monkeypatch)
        peer = _NativeVadPeer(manual_replies=["done 已继续完成\n"])
        async with _native_live(monkeypatch, [peer], client=client) as (a, _, _, _):
            # Seed pre-task stale history (step 75) and an active voice task starting after floor=929.
            a.context._step_counter = 75
            a.context.remember_failure("click", "click 450 18", "post_permission_denied", x_norm=450, y_norm=18)
            a.context._compacted_summary = (
                "ge\n- step 8: act=none | receipt=\n- step 75: act=click 450 18 | receipt=post_permission_denied"
            )
            a.context._step_counter = 929
            a.context.begin_voice(continuing=False)
            assert a.context.voice_floor == 929
            a.context._step_counter = 930
            a.context.record_user_intent("用计算器算 78+56-45", step_id=930)
            a.context.remember_action("click 401 363", "dispatched_check_new_frame")
            a._checkpoint_paused = True

            await a._run_utterance(None, "继续", text_input=True)
            assert a.context.voice_floor == 929
            wire_dump = json.dumps(peer.sent, ensure_ascii=False)
            assert "post_permission_denied" not in wire_dump
            assert "450 18" not in wire_dump
            assert "- step 8:" not in wire_dump
            snap = a.context.live_snapshot(include_compacted=True, include_goal=True)
            assert "post_permission_denied" not in snap
            assert "450 18" not in snap
            assert "- step 8:" not in snap
            assert "[step 930] click 401 363" in snap

    asyncio.run(run())


def test_unrelated_text_task_after_voice_retires_stale_ws_items(monkeypatch):
    """A brand-new unrelated text task after a voice task must delete stale warm-socket items and pinned goal/audio."""

    async def run():
        client = _client(monkeypatch)
        peer = _NativeVadPeer(
            vad_replies=[{"transcript": "画面上有什么", "reply": "done FirstAnswer\n"}],
            manual_replies=["done 已完成新文字任务\n"],
        )
        async with _native_live(monkeypatch, [peer], client=client) as (a, _, mic, _dial):
            await mic.feed(12, VOICE)
            await _until(lambda: a.turn is not None and a.turn.done())
            assert a.adapter._ws_turn_items, "voice turn should leave items on warm socket"
            prior_ids = [iid for t in a.adapter._ws_turn_items for iid in t.item_ids]
            # Simulate a pinned goal/audio left behind by an earlier multi-step voice task.
            a.adapter._goal_item_id = "stale_goal_item"
            a.adapter._goal_pinned_text = "[Active voice goal]: 打开计算器"
            a.adapter._pinned_audio_item_id = "stale_audio_item"

            await a._run_utterance(None, "帮我总结页面里的重点内容", text_input=True)

            deleted_ids = {
                ev.get("item_id")
                for ev in peer.sent
                if isinstance(ev, dict) and ev.get("type") == "conversation.item.delete"
            }
            for iid in prior_ids:
                assert iid in deleted_ids
            assert "stale_goal_item" in deleted_ids
            assert "stale_audio_item" in deleted_ids
            assert a.context.retire_previous_items is False

    asyncio.run(run())
