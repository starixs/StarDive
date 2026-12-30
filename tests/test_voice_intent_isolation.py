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


def test_voice_clarification_chinese_aliases_and_multistep():
    from freefall.stardive.intent import voice_clarification

    # Localized CN <-> EN and shorthand <-> canonical single-app opens must match.
    for utterance, target in (
        ("打开计算器", "Calculator"),
        ("打开微信", "WeChat"),
        ("打开备忘录", "Notes"),
        ("打开访达", "Finder"),
        ("打开终端", "Terminal"),
        ("打开飞书", "Lark"),
        ("打开飞书", "Feishu"),
        ("打开系统设置", "System Settings"),
        ("打开设置", "System Settings"),
        ("打开Chrome", "Google Chrome"),
        ("打开VSCode", "Visual Studio Code"),
    ):
        assert voice_clarification(utterance, open_target=target) == "", (utterance, target)

    # Genuine wrong-app mismatches and extra actions on single opens stay blocked.
    assert voice_clarification("打开计算器", open_target="Notes") == "target_conflict"
    assert voice_clarification("打开计算器", other_action=True) == "extra_action"

    # Comma-less Chinese multi-step commands (including ASCII app + Chinese task) must not be treated as single-app opens.
    for utterance, target in (
        ("打开计算器算16-9", "Calculator"),
        ("打开计算器算 78+56-45", "Calculator"),
        ("打开备忘录写一段文字", "Notes"),
        ("打开Safari查天气", "Safari"),
        ("打开浏览器查天气", "Safari"),
        ("打开微信给张三发消息", "WeChat"),
        ("打开Cursor写文档", "Cursor"),
        ("打开Cursor看文档", "Cursor"),
        ("打开Notion写笔记", "Notion"),
        ("打开Obsidian写日记", "Obsidian"),
        ("打开Figma画草图", "Figma"),
        ("打开Docker启动容器", "Docker"),
        ("打开Slack回复消息", "Slack"),
        ("打开Spotify播放音乐", "Spotify"),
        ("打开Cursor运行测试", "Cursor"),
        ("打开Xcode编译项目", "Xcode"),
        ("打开Postman测试接口", "Postman"),
        ("打开QQ音乐听歌", "QQMusic"),
    ):
        assert voice_clarification(utterance, open_target=target) == "", utterance
        assert voice_clarification(utterance, other_action=True) == "", utterance
    # Single open for QQ音乐 itself still matches QQMusic and rejects wrong apps.
    assert voice_clarification("打开QQ音乐", open_target="QQMusic") == ""
    assert voice_clarification("打开QQ音乐", open_target="Notes") == "target_conflict"


class _AllowPermit:
    def can_dispatch_action(self, *_args, **_kwargs) -> bool:
        return True


def test_duplex_preview_does_not_delete_step0_items_on_step1(monkeypatch):
    from freefall.live.qwen_duplex import QwenDuplex, Speech

    async def run():
        client = _client(monkeypatch)
        peer = _NativeVadPeer(manual_replies=["done 第二步完成\n"])
        async with _native_live(monkeypatch, [peer], client=client) as (a, _, _, _):
            # Simulate an already-connected warm socket with step 0 items created during duplex preview.
            await a.adapter.open(a.context.system_prompt)
            a.adapter._ws_turn_items.clear()
            from freefall.stardive.adapters.qwen_realtime import _WsTurn

            a.adapter._ws_turn_items.append(_WsTurn(item_ids=["step0_audio", "step0_out"], is_voice_source=True))
            a.context.begin_voice(continuing=False)
            a.context.retire_previous_items = False

            orig_live_act = client.session.live_act

            async def _act_and_push_frame(*args, **kwargs):
                res = await orig_live_act(*args, **kwargs)
                client.frame(2)
                return res

            monkeypatch.setattr(client.session, "live_act", _act_and_push_frame)

            duplex = QwenDuplex(a, None, None, None)
            duplex.native_stream = True
            speech = Speech(authority=a._capture_authority(), key=(1, "1"), onset=0.0, busy=False)
            speech.permit = _AllowPermit()
            speech.frame = client.session.ring.newest()
            speech.sent = 640
            speech.preview = asyncio.create_task(asyncio.sleep(0, result=["click 500 500\n"]))
            a.duplex = duplex
            duplex.active = speech

            await a._run_utterance(
                b"\x01\x00" * 320,
                "",
                authority=speech.authority,
                local_transcript="点击按钮",
                prestreamed_audio=True,
                skip_fast_lane=True,
            )

            assert a.stats["steps"] == 2
            assert client.commands == ["click 320 200"]
            deleted_ids = {
                ev.get("item_id")
                for ev in peer.sent
                if isinstance(ev, dict) and ev.get("type") == "conversation.item.delete"
            }
            assert "step0_audio" not in deleted_ids
            assert "step0_out" not in deleted_ids

    asyncio.run(run())


def test_spoken_resume_keeps_voice_floor_for_in_session_paused_task(monkeypatch):
    """Spoken '继续' on an active in-session paused task must keep voice_floor and not leak ancient SQLite history."""

    async def run():
        client = _client(monkeypatch)
        peer = _NativeVadPeer(vad_replies=[{"transcript": "继续", "reply": "done 已继续完成\n"}])
        async with _native_live(monkeypatch, [peer], client=client) as (a, _, mic, _dial):
            a.context._step_counter = 75
            a.context.remember_failure("click", "click 450 18", "post_permission_denied", x_norm=450, y_norm=18)
            a.context._compacted_summary = (
                "ge\n- step 8: act=none | receipt=\n- step 75: act=click 450 18 | receipt=post_permission_denied"
            )
            a.context._step_counter = 929
            a.context.begin_voice(continuing=False)
            a.context._step_counter = 930
            a.context.record_user_intent("用计算器算 78+56-45", step_id=930)
            a.context.set_primary_goal_status("paused", persist=False)
            a.context.remember_action("click 401 363", "dispatched_check_new_frame")
            a._checkpoint_paused = True

            await mic.feed(12, VOICE)
            await _until(lambda: a.turn is not None and a.turn.done())

            assert a.context.voice_floor == 929
            wire_dump = json.dumps(peer.sent, ensure_ascii=False)
            assert "post_permission_denied" not in wire_dump
            assert "450 18" not in wire_dump
            assert "- step 8:" not in wire_dump

    asyncio.run(run())


def test_in_task_failures_and_steering_notes_send_incrementally_above_voice_floor(monkeypatch):
    """In-task avoid zones and steering notes (step_id > voice_floor) must still be sent incrementally, while pre-floor ones stay blocked."""

    async def run():
        client = _client(monkeypatch)
        peer = _NativeVadPeer(
            vad_replies=[{"transcript": "帮我点一下", "reply": "done step0\n"}],
            manual_replies=["done step1\n"],
        )
        async with _native_live(monkeypatch, [peer], client=client) as (a, _, mic, _dial):
            a.adapter.max_hot_ws_turns = 8
            a.context._step_counter = 5
            a.context.remember_failure("click", "click 111 222", "stale_pre_floor", x_norm=111, y_norm=222)
            a.context._step_counter = 20
            await mic.feed(12, VOICE)
            await _until(lambda: a.turn is not None and a.turn.done())
            floor = a.context.voice_floor
            assert floor == 20

            # Active in-task goal above voice_floor, followed by an in-task failure and steering note.
            a.context._step_counter = floor + 1
            a.context.record_user_intent("帮我点一下", source="voice", step_id=floor + 1, persist=False)
            a.context._step_counter = floor + 2
            a.context.remember_failure("click", "click 333 444", "in_task_avoid", x_norm=333, y_norm=444)
            a.context.record_user_intent("改点右下角", source="voice", force_steering=True, persist=False)

            # Follow-up warm-WS step (snapshot unchanged, so incremental pending path must fire).
            sent_before = len(peer.sent)
            deltas = [
                d
                async for d in a.adapter.stream_turn(
                    context=a.context,
                    frame=None,
                    user_text="继续核对",
                )
            ]
            assert deltas
            new_wire = json.dumps(peer.sent[sent_before:], ensure_ascii=False)
            assert "in_task_avoid" in new_wire
            assert "改点右下角" in new_wire
            assert "stale_pre_floor" not in new_wire
            assert "111 222" not in new_wire

    asyncio.run(run())


def test_unrelated_text_task_while_paused_advances_floor_and_retires_ws_items(monkeypatch):
    """An unrelated text task sent while _checkpoint_paused or _pending_ask_options is active must advance voice_floor and retire stale WS items."""

    async def run():
        client = _client(monkeypatch)
        peer = _NativeVadPeer(
            vad_replies=[{"transcript": "画面上有什么", "reply": "done FirstAnswer\n"}],
            manual_replies=["done 新任务完成\n"],
        )
        async with _native_live(monkeypatch, [peer], client=client) as (a, _, mic, _dial):
            await mic.feed(12, VOICE)
            await _until(lambda: a.turn is not None and a.turn.done())
            prior_ids = [iid for t in a.adapter._ws_turn_items for iid in t.item_ids]
            old_floor = a.context.voice_floor
            assert prior_ids and old_floor is not None
            a._checkpoint_paused = True
            a._pending_ask_options = ["选项A", "选项B"]

            await a._run_utterance(None, "帮我总结当前网页的重点内容", text_input=True)

            assert a.context.voice_floor > old_floor
            deleted_ids = {
                ev.get("item_id")
                for ev in peer.sent
                if isinstance(ev, dict) and ev.get("type") == "conversation.item.delete"
            }
            for iid in prior_ids:
                assert iid in deleted_ids

    asyncio.run(run())


def test_fast_lane_unrelated_text_task_retires_stale_ws_items(monkeypatch):
    """A fast-lane unrelated text task after a voice task must retire stale warm-socket items and pinned goal."""

    async def run():
        client = _client(monkeypatch)
        peer = _NativeVadPeer(
            vad_replies=[{"transcript": "画面上有什么", "reply": "done FirstAnswer\n"}],
        )
        async with _native_live(monkeypatch, [peer], client=client) as (a, _, mic, _dial):
            await mic.feed(12, VOICE)
            await _until(lambda: a.turn is not None and a.turn.done())
            prior_ids = [iid for t in a.adapter._ws_turn_items for iid in t.item_ids]
            assert prior_ids
            a.adapter._goal_item_id = "stale_goal_fastlane"
            a.adapter._pinned_audio_item_id = "stale_audio_fastlane"

            await a._run_utterance(None, "打开计算器", text_input=True)

            deleted_ids = {
                ev.get("item_id")
                for ev in peer.sent
                if isinstance(ev, dict) and ev.get("type") == "conversation.item.delete"
            }
            for iid in prior_ids:
                assert iid in deleted_ids
            assert "stale_goal_fastlane" in deleted_ids
            assert "stale_audio_fastlane" in deleted_ids
            assert a.context.retire_previous_items is False

    asyncio.run(run())


def test_native_vad_revoked_authority_after_response_ready_drains_session_task(monkeypatch):
    from freefall.live.qwen_native_vad import NativeVoiceTurn, QwenNativeVadDuplex

    async def run():
        client = _client(monkeypatch)
        a = QwenDirectLiveAgent(client.session, adapter=QwenRealtimeAdapter("offline"), db_path=":memory:")
        duplex = QwenNativeVadDuplex(a, None, None)
        drained = False

        async def _session():
            nonlocal drained
            await turn.cancel_event.wait()
            drained = True

        turn = NativeVoiceTurn(
            authority=a._capture_authority(),
            key=(1, "7"),
            onset_ts=0.0,
            barge_in=False,
            created_mono=0.0,
        )
        turn.permit = _AllowPermit()
        turn.session_task = asyncio.create_task(_session())

        async def _revoke_mid_wait():
            await asyncio.sleep(0.01)
            a.s._frame_generation += 1
            turn.response_ready.set()

        revoker = asyncio.create_task(_revoke_mid_wait())
        try:
            await duplex.run(turn)
            await revoker
            assert turn.response_ready.is_set()
            assert turn.cancel_event.is_set()
            assert drained is True
            assert turn.session_task.done()
        finally:
            await a.close()

    asyncio.run(run())


def test_text_continue_after_completed_goal_does_not_leak_ancient_sqlite_history(monkeypatch):
    """Typing '继续' after a completed goal (active_primary_goal_text == '') must NOT reset voice_floor to None."""

    async def run():
        client = _client(monkeypatch)
        peer = _NativeVadPeer(manual_replies=["done 好的\n"])
        async with _native_live(monkeypatch, [peer], client=client) as (a, _, _, _):
            a.context._step_counter = 75
            a.context.remember_failure("click", "click 450 18", "post_permission_denied", x_norm=450, y_norm=18)
            a.context._compacted_summary = (
                "ge\n- step 8: act=none | receipt=\n- step 75: act=click 450 18 | receipt=post_permission_denied"
            )
            a.context._step_counter = 100
            a.context.record_user_intent("打开计算器", step_id=100, persist=False)
            a.context.set_primary_goal_status("done", persist=False)
            a.context.voice_floor = 100
            assert a.context.active_primary_goal_text == ""

            await a._run_utterance(None, "继续", text_input=True)

            assert a.context.voice_floor == 100
            wire_dump = json.dumps(peer.sent, ensure_ascii=False)
            assert "post_permission_denied" not in wire_dump
            assert "450 18" not in wire_dump

    asyncio.run(run())


def test_clear_while_enabled_after_disable_resets_suspended_and_upgrades_in_memory(tmp_path):
    async def run():
        # 8a: disk DB active -> disable -> clear with enabled=True -> record new work -> preference update must NOT wipe new work.
        s = Session(Config(data_dir=str(tmp_path / "case_a"), stt="none", provider="fake:scripted"), _FakeWS())
        s.owner = True
        s.set_memory("", enabled=True)
        a = s.live = QwenDirectLiveAgent(s, adapter=QwenRealtimeAdapter("offline"))
        await a.start()
        try:
            a.context.queue_goal("BeforeDisable", "active")
            await a.context.writes.join()
            s.set_memory("", enabled=False)
            assert a._memory_suspended is True
            s.set_memory("", enabled=True, clear=True)
            await a.context.writes.join()
            assert a._memory_suspended is False
            a.context.queue_goal("NewWork", "active")
            await a.context.writes.join()
            s.set_memory("Stated preferences: Brief", enabled=True)
            assert a.context.active_primary_goal_text == "NewWork"
        finally:
            await a.close()

        # 8b: started disabled with no disk DB -> set_memory("", enabled=True, clear=True) must upgrade from :memory: to managed disk DB.
        s2 = Session(Config(data_dir=str(tmp_path / "case_b"), stt="none", provider="fake:scripted"), _FakeWS())
        s2.owner = True
        s2.set_memory("", enabled=False)
        a2 = s2.live = QwenDirectLiveAgent(s2, adapter=QwenRealtimeAdapter("offline"))
        await a2.start()
        try:
            assert a2.context.store.path == ":memory:"
            s2.set_memory("", enabled=True, clear=True)
            assert a2._managed_disk_db is True
            assert a2.context.store.path != ":memory:"
            assert a2._memory_suspended is False
        finally:
            await a2.close()

    asyncio.run(run())


def test_voice_floor_preserves_in_task_goal_notes_compacted_and_history():
    """Voice-initiated long tasks must retain in-task goal, compacted summary, VFS notes, and history frames above voice_floor while blocking pre-floor history."""
    from freefall.live.qwen_direct import _LiveContext
    from freefall.stardive.context import CompactionPolicy, StepSummary

    ctx = _LiveContext(policy=CompactionPolicy(max_hot_images=4, max_turns_before_compact=16))

    # Pre-floor history from an earlier unrelated task (steps <= 10) must stay isolated.
    ctx._step_counter = 5
    ctx.record_user_intent("删除旧项目文件", step_id=5, source="voice", persist=False)
    ctx.add_note("旧任务敏感备注：永久删除草稿")
    ctx.remember_action("click 100 100", "dispatched")
    ctx.remember_failure("click", "click 100 100", "pre_floor_fail", x_norm=100, y_norm=100, persist=False)
    ctx._step_index.append(StepSummary(step_id=6, has_frame=True, action="click 100 100", receipt="dispatched"))
    ctx._compacted_summary = "ancient header\n- step 8: act=click 100 100 | receipt=pre_floor_fail"

    # Start a new unrelated voice task at step 10 -> voice_floor = 10.
    ctx._step_counter = 10
    ctx.begin_voice(continuing=False)
    assert ctx.voice_floor == 10

    # In-task state above voice_floor (steps 11..16).
    ctx._step_counter = 11
    ctx.record_user_intent("帮我打这局斗地主，先出小单张保留炸弹", step_id=11, source="voice", persist=False)
    ctx._step_counter = 12
    ctx.add_note("手牌：双王、四个2、顺子34567")
    ctx._step_index.append(StepSummary(step_id=13, has_frame=True, action="click 500 680", receipt="dispatched"))
    ctx._step_counter = 16
    ctx.remember_action("click 500 680", "dispatched")

    header = ctx._compact_header(
        "- step 11: act=click 500 680 | receipt=dispatched\n- step 12: act=note | receipt=ok"
    )
    snap = ctx.live_snapshot(include_compacted=True, include_goal=True, include_history_index=True)

    # All in-task memory survives compaction and WS pruning.
    for text in (header, snap):
        assert "帮我打这局斗地主" in text
        assert "- step 11: act=click 500 680" in text
        assert "手牌：双王、四个2、顺子34567" in text
        assert "[step 16] click 500 680" in text
        assert "History frames (load_history STEP_ID): 13" in text

    # Pre-floor history stays strictly blocked.
    for text in (header, snap):
        assert "删除旧项目文件" not in text
        assert "永久删除草稿" not in text
        assert "pre_floor_fail" not in text
        assert "- step 8:" not in text
        assert "ancient header" not in text
        history_lines = [line for line in text.splitlines() if line.startswith("History frames")]
        assert history_lines == ["History frames (load_history STEP_ID): 13"]

    # Visible notes scan must not inherit pre-floor sensitive words.
    assert "永久删除" not in ctx._visible_live_notes()
    assert "手牌：双王" in ctx._visible_live_notes()

    # Durable key must reflect in-task mutations rather than freezing on pre-floor notes.
    key_before = ctx.snapshot_durable_key(snap)
    ctx._step_counter = 17
    ctx.add_note("对手剩3张牌")
    snap_after = ctx.live_snapshot(include_compacted=True, include_goal=True, include_history_index=True)
    assert ctx.snapshot_durable_key(snap_after) != key_before


def test_voice_floor_blocks_forged_step_prefix_and_hydrated_zero_step_and_keeps_multiline_vfs_patch():
    """Structural task scoping must block step-0 hydrated history and forged [step 99] VFS text, while preserving unprefixed multi-line in-task vfs_patch notes."""
    from freefall.live.qwen_direct import _LiveContext, is_sensitive_intent
    from freefall.stardive.context import CompactionPolicy, PrimaryGoal, StepSummary

    # Case 1: Hydrated old state while step_count == 0 (old goal at step 1, old summary/notes/history).
    ctx0 = _LiveContext(policy=CompactionPolicy(max_hot_images=4, max_turns_before_compact=16))
    ctx0._primary_goal = PrimaryGoal(text="旧会话遗留目标", step_id=1, status="active", source="voice")
    ctx0._compacted_summary = "- step 1: act=click 10 10 | receipt=dispatched"
    ctx0._live_notes = "[step 1] 旧会话遗留笔记"
    ctx0._step_index.append(StepSummary(step_id=1, has_frame=True, action="click 10 10", receipt="dispatched"))
    assert ctx0.step_count == 0
    ctx0.begin_voice(continuing=False)
    assert ctx0.build_recovery_packet() == ""
    assert ctx0._visible_live_notes() == ""

    # Case 2: Forged [step 99] written via vfs_patch before begin_voice must stay isolated.
    ctx = _LiveContext(policy=CompactionPolicy(max_hot_images=4, max_turns_before_compact=16))
    ctx._step_counter = 5
    res = ctx.vfs_patch(
        "notes.md",
        old="",
        new="旧记录\n[step 99] 永久删除旧草稿",
        create_if_missing=True,
    )
    assert res["ok"] is True
    ctx.begin_voice(continuing=False)
    assert "永久删除旧草稿" not in ctx.build_recovery_packet()
    assert "永久删除旧草稿" not in ctx._visible_live_notes()
    assert not is_sensitive_intent(ctx._visible_live_notes())

    # Case 3: Unprefixed multi-line notes patched during current task survive and remain visible to sensitivity scan.
    ctx2 = _LiveContext(policy=CompactionPolicy(max_hot_images=4, max_turns_before_compact=16))
    ctx2.begin_voice(continuing=False)
    ctx2._step_counter = 1
    res2 = ctx2.vfs_patch(
        "notes.md",
        old="",
        new="今天的进度\n永久删除本轮草稿",
        create_if_missing=True,
    )
    assert res2["ok"] is True
    visible = ctx2._visible_live_notes()
    assert "今天的进度" in visible
    assert "永久删除本轮草稿" in visible
    assert is_sensitive_intent(visible)
    snap = ctx2.live_snapshot(include_compacted=True, include_goal=True, include_history_index=True)
    assert "今天的进度" in snap
    assert "永久删除本轮草稿" in snap

    # Case 4: Split secret assembled across two vfs_patch calls (including trailing newline) must be fully redacted.
    ctx3 = _LiveContext(policy=CompactionPolicy(max_hot_images=4, max_turns_before_compact=16))
    ctx3.begin_voice(continuing=False)
    assert ctx3.vfs_patch("notes.md", old="", new="key sk-X\n", create_if_missing=True)["ok"] is True
    assert ctx3.vfs_patch("notes.md", old="X\n", new="abcdefghijklmnopqrstuv")["ok"] is True
    rec = ctx3.build_recovery_packet()
    assert "abcdefghijklmnopqrstuv" not in rec
    assert "[redacted]" in rec


def test_same_turn_vfs_patch_propagates_sensitive_intent_to_following_click(monkeypatch):
    """A multi-line vfs_patch with sensitive content must propagate sensitive_intent=True to subsequent clicks in the same turn."""
    from test_qwen_direct_session import _StubAdapter

    async def run():
        client = _client(monkeypatch)
        client.frame(1)
        patch_cmd = 'vfs_patch {"path":"notes.md","old":"","new":"今天的进度\\n永久删除本轮草稿","create":true}\n'
        stub = _StubAdapter([patch_cmd, "click 500 500\n", "done ok\n"])
        agent = QwenDirectLiveAgent(client.session, adapter=stub, db_path=":memory:")
        await agent.start()
        captured_sensitive: list[bool] = []
        orig_dispatch = agent._dispatch_dsl

        async def spy_dispatch(cmd, *args, **kwargs):
            if cmd.verb == "click":
                captured_sensitive.append(bool(kwargs.get("sensitive_intent")))
                return "dispatched", "done"
            return await orig_dispatch(cmd, *args, **kwargs)

        agent._dispatch_dsl = spy_dispatch
        try:
            await agent._run_utterance(None, "整理草稿", text_input=True)
            assert captured_sensitive == [True]
        finally:
            await agent.close()

    asyncio.run(run())
