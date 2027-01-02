"""Offline regressions for shared conversation storage across turns and shutdown."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from contextlib import closing
from unittest.mock import AsyncMock, Mock

import pytest

from freefall.config import RAIXIS_STARDIVE, Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.live.qwen_native_vad import NativeVoiceTurn
from freefall.server.session import Session
from freefall.stardive.agent_os.conversation import ConversationCoordinator
from freefall.stardive.agent_os.store import AgentOSStore
from freefall.stardive.context import ColdMemoryStore
from test_qwen_live_text_input import _StubAdapter, _make_session


def _agent(monkeypatch, **kwargs):
    session, ws = _make_session(monkeypatch)
    adapter = _StubAdapter(["done ok\n"])
    agent = QwenDirectLiveAgent(session, adapter=adapter, idle_disconnect_s=None, **kwargs)
    return agent, adapter, ws


def _events(coord):
    return coord.store.list_events(conversation_id=coord.conversation_id, kinds=("user_input",))


@pytest.mark.parametrize("transcript, writes", [("停", 0), ("嗯嗯", 0), ("屏幕上有什么", 1)])
def test_native_final_transcript_only_enters_memory_once_after_filtering(monkeypatch, transcript, writes):
    async def run():
        agent, _, ws = _agent(monkeypatch)
        coord, views = agent.s.coordinator, agent.s.context_views
        build = Mock(wraps=views.build_fast_brain_view)
        monkeypatch.setattr(views, "build_fast_brain_view", build)
        turn = NativeVoiceTurn(
            authority=agent._capture_authority(),
            key=(1, "1"),
            onset_ts=1.0,
            barge_in=False,
            transcript=transcript,
            raw_frame=agent.s.ring.newest(),
        )
        turn.delta_queue.put_nowait("done 屏幕为空。\n")
        turn.delta_queue.put_nowait(None)
        try:
            await agent._run_utterance(bytes(640), native_vad_turn=turn)
            assert len(_events(coord)) == build.call_count == writes
            assert not agent._busy
            assert not any(m["type"] in {"error", "computer.commands"} for m in ws.messages)
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


def test_voice_store_failure_stops_before_input_and_allows_explicit_retry(monkeypatch):
    async def run():
        agent, adapter, ws = _agent(monkeypatch)
        coord = agent.s.coordinator
        try:
            with monkeypatch.context() as patch:
                patch.setattr(coord, "ingest_user_input", Mock(side_effect=sqlite3.OperationalError("synthetic")))
                await agent._run_utterance(bytes(640), local_transcript="屏幕上有什么")
            assert not agent._busy and not _events(coord) and not adapter.turn_texts
            assert not any(m["type"] == "computer.commands" for m in ws.messages)
            errors = [m["data"] for m in ws.messages if m["type"] == "error"]
            assert len(errors) == 1 and errors[0]["code"] == "task" and "存储" in errors[0]["message"]
            await agent._run_utterance(bytes(640), local_transcript="屏幕上有什么")
            assert len(_events(coord)) == len(adapter.turn_texts) == 1
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


@pytest.mark.parametrize("failure", [sqlite3.OperationalError, PermissionError, asyncio.CancelledError])
def test_failed_ingest_releases_turn_and_allows_same_request(monkeypatch, failure):
    async def run():
        agent, adapter, ws = _agent(monkeypatch)
        coord = agent.s.coordinator
        error = failure("synthetic storage failure")
        text = "合成请求"
        try:
            with monkeypatch.context() as patch:

                def fail(*args, **kwargs):
                    raise error

                patch.setattr(coord, "ingest_user_input", fail)
                with pytest.raises(failure) as caught:
                    await agent.run_text_once(text)
                assert caught.value is error
            assert not agent._busy and agent._active_turn is None and not agent.is_running_task()
            assert agent._last_ingested_agent_os_turn is None
            assert not adapter.opens and not _events(coord)
            assert not any(m["type"] == "computer.commands" for m in ws.messages)
            await agent.run_text_once(text)
            assert len(_events(coord)) == 1
            assert len(adapter.turn_texts) == 1
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


def test_cleanup_failure_does_not_replace_ingest_failure_or_cancellation(monkeypatch):
    async def run():
        agent, adapter, _ = _agent(monkeypatch)
        try:
            for error in (sqlite3.OperationalError("synthetic"), asyncio.CancelledError()):

                def fail(*args, _error=error, **kwargs):
                    raise _error

                with monkeypatch.context() as patch:
                    patch.setattr(agent.s.coordinator, "ingest_user_input", fail)
                    close = AsyncMock(side_effect=ConnectionError("secondary failure"))
                    patch.setattr(adapter, "close", close)
                    with pytest.raises(type(error)) as caught:
                        await agent.run_text_once("一次请求")
                    assert caught.value is error
                    close.assert_awaited_once()
                    assert not agent._busy and agent._active_turn is None
            with monkeypatch.context() as patch:
                patch.setattr(adapter, "close", AsyncMock(side_effect=ConnectionError("only failure")))
                with pytest.raises(ConnectionError, match="only failure"):
                    await agent.run_text_once("合成请求")
                assert len(adapter.turn_texts) == 1
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


def test_rule_capture_failure_does_not_duplicate_committed_input_or_run_actions(monkeypatch):
    async def run():
        agent, adapter, ws = _agent(monkeypatch)
        coord = agent.s.coordinator
        text = "之后默认用中文回答"
        try:
            with monkeypatch.context() as patch:

                def fail(*args, **kwargs):
                    raise sqlite3.OperationalError("rule capture failed")

                patch.setattr(coord.scope, "maybe_capture_explicit_rule", fail)
                with pytest.raises(sqlite3.OperationalError, match="rule capture"):
                    await agent.run_text_once(text)
                assert not agent._busy and agent._active_turn is None
                assert not adapter.opens and not any(m["type"] == "computer.commands" for m in ws.messages)
            # Repeated receipt of the same turn must not append another user_input.
            agent._ingest_agent_os_turn(text, source="text", modality="text")
            assert len(_events(coord)) == 1
            # A new explicit request is distinct even when no model step ran in the first.
            await agent.run_text_once(text)
            assert len(_events(coord)) == 2
            assert len(adapter.turn_texts) == 1
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


def test_repeated_fast_lane_requests_are_distinct_even_without_model_steps(monkeypatch):
    async def run():
        agent, adapter, _ = _agent(monkeypatch)
        lane = AsyncMock(return_value=True)
        monkeypatch.setattr(agent, "_try_local_fast_lane", lane)
        try:
            await agent.run_text_once("本地请求")
            await agent.run_text_once("本地请求")
            assert len(_events(agent.s.coordinator)) == lane.await_count == 2
            assert not adapter.opens
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


@pytest.mark.parametrize("hosted", [True, False])
def test_session_reports_storage_failure_without_provider_or_raw_error(monkeypatch, hosted):
    async def run():
        agent, adapter, ws = _agent(monkeypatch)
        s = agent.s
        spec = RAIXIS_STARDIVE if hosted else agent.spec
        s._qwen_text_agent = agent
        s._qwen_text_scope = (spec, s.mode, s.voice_session_id, s.memory_on)

        def fail(*args, **kwargs):
            raise sqlite3.OperationalError("private-synthetic-path")

        monkeypatch.setattr(s.coordinator, "ingest_user_input", fail)
        try:
            await (await s.start_qwen_text("示例", spec))
            errors = [m["data"] for m in ws.messages if m["type"] == "error"]
            assert len(errors) == 1 and errors[0]["code"] == "task"
            message = errors[0]["message"]
            assert "存储" in message and "登录" not in message and "private-synthetic-path" not in message
            assert not adapter.opens and not s.turn_busy()
        finally:
            await s.close()

    asyncio.run(run())


def test_revoked_queued_text_never_enters_new_memory(monkeypatch):
    async def run():
        agent, adapter, ws = _agent(monkeypatch)
        s = agent.s
        s.owner = False
        s._qwen_text_agent = agent
        s._qwen_text_scope = (agent.spec, s.mode, s.voice_session_id, s.memory_on)
        try:
            job = await s.start_qwen_text("旧一轮", agent.spec)
            s.set_memory("", enabled=False, clear=True)
            s.set_memory("新记忆", enabled=True)
            await asyncio.gather(job, return_exceptions=True)
            assert not adapter.opens and not _events(s.coordinator)
            assert not any(m["type"] in {"error", "computer.commands"} for m in ws.messages)
        finally:
            await s.close()

    asyncio.run(run())


def test_closed_shared_store_is_detached_before_clear_without_opening_another(tmp_path, monkeypatch):
    async def run():
        s = Session(Config(stt="none", provider="fake", data_dir=str(tmp_path)))
        s.owner = False
        s.set_memory("合成")
        shared = ColdMemoryStore()
        s.ensure_agent_os(cold_store=shared)
        scheduler = s.consolidator_scheduler
        shared.close()
        try:
            with monkeypatch.context() as patch:

                def unexpected(*args, **kwargs):
                    pytest.fail("must not open another store or purge a closed one")

                patch.setattr(ColdMemoryStore, "__init__", unexpected)
                patch.setattr(s.coordinator, "purge_all_memory", unexpected)
                s.set_memory("")
            assert not scheduler.running and s.agent_os_store is None and s.coordinator is None
            assert s.context_views is None and s.slow_brain_engine is None
            assert not s.memory_on
        finally:
            await s.close()

    asyncio.run(run())


def test_live_stop_detaches_before_writer_closes_without_detaching_replacement(monkeypatch):
    async def run():
        agent, _, _ = _agent(monkeypatch)
        s = agent.s
        s.live = agent
        await agent.start()
        try:
            await s.live_stop()
            assert s.agent_os_store is None and s.coordinator is None
            with closing(ColdMemoryStore()) as other:
                replacement = s.ensure_agent_os(cold_store=other)
                replacement.ingest_user_input("新请求")
                await agent.close()
                assert s.coordinator is replacement
                s.set_memory("")
                assert not _events(replacement)
        finally:
            await s.close()

    asyncio.run(run())


def test_open_store_clear_failure_still_propagates(tmp_path, monkeypatch):
    s = Session(Config(stt="none", provider="fake", data_dir=str(tmp_path)))
    s.set_memory("旧数据")
    coord = s.ensure_agent_os(start_scheduler=False)
    failure = sqlite3.ProgrammingError("synthetic invalid SQL")

    def fail(**kwargs):
        raise failure

    monkeypatch.setattr(coord, "purge_all_memory", fail)
    try:
        with pytest.raises(sqlite3.ProgrammingError) as caught:
            s.set_memory("")
        assert caught.value is failure
    finally:
        asyncio.run(s.close())


def test_failed_event_never_switches_matter_and_revocation_during_binding_does_not_replay(monkeypatch):
    with closing(AgentOSStore()) as store:
        coord = ConversationCoordinator(store)
        for mid in ("old", "new"):
            store.upsert_matter(matter_id=mid, title=mid)
        coord.set_current_matter("old")
        with monkeypatch.context() as patch:

            def fail(**kwargs):
                raise sqlite3.OperationalError("no write")

            patch.setattr(store, "append_event", fail)
            with pytest.raises(sqlite3.OperationalError):
                coord.ingest_user_input("合成", explicit_matter_id="new")
        assert coord.current_matter_id == "old"
        resolve = coord.scope.resolve_matter_binding

        def revoke(*args, **kwargs):
            binding = resolve(*args, **kwargs)
            coord.purge_all_memory()
            return binding

        monkeypatch.setattr(coord.scope, "resolve_matter_binding", revoke)
        with pytest.raises(asyncio.CancelledError):
            coord.ingest_user_input("合成", explicit_matter_id="new")
        assert coord.current_matter_id is None and not _events(coord)


def test_existing_schema_requires_no_write_lock_and_missing_keys_are_recovered(tmp_path):
    path = tmp_path / "shared.sqlite"
    with closing(AgentOSStore(db_path=path)) as owner:
        epoch = owner.purge_all(purge_cold_store=False)
        with closing(ColdMemoryStore(path)) as incoming:
            incoming.db.execute("PRAGMA busy_timeout=0")
            owner.db.execute("BEGIN IMMEDIATE")
            try:
                ready = AgentOSStore(cold_store=incoming)
                assert ready.privacy_epoch() == epoch
            finally:
                owner.db.rollback()
            with owner.db:
                owner.db.execute("DELETE FROM os_meta WHERE key='pending_purge_epoch'")
            owner.db.execute("BEGIN IMMEDIATE")
            try:
                with pytest.raises(sqlite3.OperationalError):
                    AgentOSStore(cold_store=incoming)
            finally:
                owner.db.rollback()
            restored = AgentOSStore(cold_store=incoming)
            assert restored.privacy_epoch() == epoch
            assert restored.db.execute("SELECT value FROM os_meta WHERE key='pending_purge_epoch'").fetchone() == ("0",)


@pytest.mark.parametrize("edited", [False, True])
def test_locked_archive_reads_committed_rules_or_pauses_for_pending_edit(tmp_path, monkeypatch, edited):
    async def run():
        agent, adapter, ws = _agent(monkeypatch, db_path=tmp_path / "history.db")
        s = agent.s
        s.set_memory("合成授权", enabled=True)
        coord = s.coordinator
        store = coord.store
        matter = store.upsert_matter(matter_id="m", title="合成事项")
        coord.ingest_user_input("报价改为十元", explicit_matter_id="m")
        coord.scope.record_explicit_user_rule(matter_id="m", rule_key="format", value="合成约束")
        rules = store.matter_markdown_dir(matter) / "rules.md"
        if edited:
            rules.write_text("# 合成编辑\n- 新约束\n", encoding="utf-8")
        expected = rules.read_bytes()
        await agent.start()
        entered = threading.Event()
        release = threading.Event()

        def hold_history_writer():
            with agent.context.store._lock:
                entered.set()
                return release.wait(3)

        holder = asyncio.create_task(asyncio.to_thread(hold_history_writer))
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            try:
                await agent._run_utterance(None, "核对合成事项", text_input=True)
            finally:
                release.set()
            assert await holder, "the event loop waited for the history writer"
            assert rules.read_bytes() == expected
            assert not any(m["type"] == "computer.commands" for m in ws.messages)
            if edited:
                assert not adapter.turn_texts
                assert any(m["type"] == "error" and "存储" in m["data"]["message"] for m in ws.messages)
            else:
                assert len(adapter.turn_texts) == 1
                assert "合成约束" in adapter.turn_texts[0] and "报价改为十元" in adapter.turn_texts[0]
        finally:
            release.set()
            await holder
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_discard_late_longform_reply_after_memory_revocation(monkeypatch):
    async def run():
        agent, _, ws = _agent(monkeypatch)
        s = agent.s
        s.live = agent
        s.owner = False
        coord = s.coordinator

        async def revoked(**kwargs):
            s.set_memory("", enabled=False, clear=True)
            s.set_memory("新记忆")
            return "旧一轮回复"

        monkeypatch.setattr(agent, "_resolve_slow_brain", lambda: object())
        monkeypatch.setattr("freefall.live.qwen_direct.is_slow_brain_qa_intent", lambda _: True)
        monkeypatch.setattr("freefall.live.qwen_direct.run_slow_brain_answer", revoked)
        try:
            result = await agent._try_slow_brain_qa(
                "生成合成段落",
                authority=agent._capture_authority(),
                text_input=True,
                generation=agent.context.generation,
            )
            assert result == (None, "none")
            assert not coord.store.list_events(kinds=("assistant_reply",))
            assert not any(m["type"] == "computer.commands" for m in ws.messages)
        finally:
            await s.close()

    asyncio.run(run())


def test_clear_while_archive_owns_write_lock_revokes_now_and_drains_in_order(tmp_path, monkeypatch):
    async def run():
        s, ws = _make_session(monkeypatch)
        s.cfg.data_dir = str(tmp_path)
        s.set_memory("初始记忆", enabled=True)
        adapter = _StubAdapter(["click 500 500\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, idle_disconnect_s=None)
        coord = s.coordinator
        coord.store.upsert_matter(matter_id="M", title="旧事项")
        coord.ingest_user_input("旧一轮", explicit_matter_id="M")
        old_epoch = coord.store.privacy_epoch()
        exports = tmp_path / "agent_os" / "matters"
        assert exports.exists()
        await agent.start()
        ctx = agent.context
        entered, release = threading.Event(), threading.Event()
        finished = []

        def archive():
            entered.set()
            finished.append(release.wait(3))
            ctx.store.upsert_task("synthetic/late", "旧记录", "active")

        try:
            ctx.writes.put_nowait((ctx.generation, None, archive))
            assert await asyncio.to_thread(entered.wait, 1)
            try:
                s.set_memory("", enabled=True, clear=True)
                assert coord.current_matter_id is None
                assert not finished, "clear blocked the event loop on an in-flight archive"
                assert not exports.exists()
                assert not any(m["type"] == "computer.commands" for m in ws.messages)
            finally:
                release.set()
            await asyncio.wait_for(ctx.writes.join(), timeout=3)
            assert finished == [True] and not agent.stats["write_failures"]
            assert not _events(coord) and not ctx.store.list_tasks()
            assert coord.store.privacy_epoch() > old_epoch
            assert s.memory_on and not s._pending_fastbrain_purge
            agent._ingest_agent_os_turn("新的用户请求", source="text", modality="text")
            assert len(_events(s.coordinator)) == 1
        finally:
            release.set()
            await s.close()

    asyncio.run(run())


def test_locked_snapshot_never_dispatches_or_exposes_an_uncommitted_rule(tmp_path, monkeypatch):
    async def run():
        agent, adapter, ws = _agent(monkeypatch, db_path=tmp_path / "memory.sqlite")
        agent.s.set_memory("合成授权", enabled=True)
        store = agent.s.coordinator.store
        agent.s.coordinator.scope.record_explicit_user_rule(
            matter_id=None, explicit_global=True, rule_key="format", value="合成约束"
        )
        adapter._replies = ["click 500 500\n", "done ok\n"]
        await agent.start()
        entered, release = threading.Event(), threading.Event()

        def uncommitted():
            with store.cold_store._lock:
                store.db.execute("UPDATE os_memory_rules SET value_enc=?", (store._seal("尚未提交"),))
                entered.set()
                try:
                    return release.wait(3)
                finally:
                    store.db.rollback()

        holder = asyncio.create_task(asyncio.to_thread(uncommitted))
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            try:
                await agent._run_utterance(None, "操作目标", text_input=True)
            finally:
                release.set()
            assert await holder
            assert not any(m["type"] == "computer.commands" for m in ws.messages)
            assert adapter.turn_texts and "合成约束" in adapter.turn_texts[0]
            assert "尚未提交" not in str(adapter.turn_texts)
        finally:
            release.set()
            await holder
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


def test_explicit_store_failure_is_not_mistaken_for_a_connection_failure(monkeypatch):
    async def run():
        agent, adapter, ws = _agent(monkeypatch)
        s = agent.s
        s._qwen_text_agent = agent
        s._qwen_text_scope = (RAIXIS_STARDIVE, s.mode, s.voice_session_id, s.memory_on)
        agent.context.store.close()
        try:
            await (await s.start_qwen_text("合成", RAIXIS_STARDIVE))
            errors = [m["data"]["message"] for m in ws.messages if m["type"] == "error"]
            assert len(errors) == 1 and "存储" in errors[0] and "登录" not in errors[0]
            assert not agent._busy and not adapter.opens and not agent._last_ingested_agent_os_turn
        finally:
            await s.close()

    asyncio.run(run())


def test_store_lock_never_runs_user_action_or_blocks_typed_ingest(tmp_path, monkeypatch):
    async def run():
        agent, adapter, ws = _agent(monkeypatch, db_path=tmp_path / "shared.db")
        store = agent.s.coordinator.store
        entered, release = threading.Event(), threading.Event()

        def blocked_writer():
            with store.cold_store._lock:
                entered.set()
                return release.wait(3)

        holder = asyncio.create_task(asyncio.to_thread(blocked_writer))
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            try:
                with pytest.raises(sqlite3.OperationalError):
                    await agent.run_text_once("输入示例")
            finally:
                release.set()
            assert await holder
            assert not adapter.opens and not agent._busy and not _events(agent.s.coordinator)
            assert not any(m["type"] == "computer.commands" for m in ws.messages)
            await agent.run_text_once("输入示例")
            assert len(_events(agent.s.coordinator)) == 1
        finally:
            release.set()
            await holder
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


def test_disable_does_not_store_or_recover_longform_context(tmp_path, monkeypatch):
    async def run():
        s, _ = _make_session(monkeypatch)
        s.cfg.data_dir = str(tmp_path)
        s.set_memory("", enabled=True)
        agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter([]), idle_disconnect_s=None)
        coord = s.coordinator
        coord.scope.record_explicit_user_rule(matter_id=None, explicit_global=True, rule_key="format", value="合成约束")
        seen = []

        async def answer(**kwargs):
            seen.append(kwargs["agent_os_context"])
            return "合成回答"

        monkeypatch.setattr(agent, "_resolve_slow_brain", lambda: object())
        monkeypatch.setattr("freefall.live.qwen_direct.is_slow_brain_qa_intent", lambda _: True)
        monkeypatch.setattr("freefall.live.qwen_direct.run_slow_brain_answer", answer)
        try:
            s.set_memory("", enabled=False)
            agent._cancel_event.clear()
            await agent._try_slow_brain_qa("测试", authority=agent._capture_authority(), text_input=True)
            assert seen == [""]
            assert not coord.store.list_events(kinds=("assistant_reply",))
            s.set_memory("已恢复", enabled=True)
            assert coord.scope.resolve_effective_rules(matter_id=None)[0].value == "合成约束"
        finally:
            await s.close()

    asyncio.run(run())


def test_stale_borrowed_store_never_clears_a_different_workspace(tmp_path, monkeypatch):
    path = tmp_path / "stardive-memory.sqlite"
    with closing(ColdMemoryStore(path)) as owner:
        owner.upsert_task("foreign/1", "另一个工作区", "active")
        s = Session(Config(stt="none", provider="fake", data_dir=str(tmp_path)))
        s.owner = True
        s.set_memory("当前会话")
        with closing(ColdMemoryStore(tmp_path / "borrowed.sqlite")) as other:
            s.ensure_agent_os(cold_store=other, start_scheduler=False)
        try:
            with monkeypatch.context() as patch:

                def unexpected():
                    pytest.fail("a stale handle must not select a fallback database")

                patch.setattr(s, "_purge_managed_fastbrain_db", unexpected)
                s.set_memory("")
            assert s.coordinator is None and not s.memory_on
            assert owner.table_counts()["tasks"] == 1
        finally:
            asyncio.run(s.close())


def test_locked_sqlite_write_restores_archive_timeout_and_allows_explicit_resubmit(tmp_path, monkeypatch):
    async def run():
        path = tmp_path / "shared.db"
        agent, adapter, _ = _agent(monkeypatch, db_path=path)
        store = agent.s.coordinator.store
        store.db.execute("PRAGMA busy_timeout=35")
        try:
            with closing(sqlite3.connect(path)) as other:
                other.execute("BEGIN IMMEDIATE")
                with pytest.raises(sqlite3.OperationalError):
                    await agent.run_text_once("数据库占用")
            assert store.db.execute("PRAGMA busy_timeout").fetchone() == (35,)
            assert not adapter.opens and not agent._busy
            await agent.run_text_once("数据库占用")
            assert len(_events(agent.s.coordinator)) == 1
            assert store.db.execute("PRAGMA busy_timeout").fetchone() == (35,)
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


def test_remote_failure_keeps_transport_feedback_and_does_not_repeat(monkeypatch):
    async def run():
        agent, adapter, ws = _agent(monkeypatch)
        s = agent.s
        s._qwen_text_agent = agent
        s._qwen_text_scope = (RAIXIS_STARDIVE, s.mode, s.voice_session_id, s.memory_on)
        dial = AsyncMock(side_effect=TimeoutError("synthetic"))
        monkeypatch.setattr(adapter, "open", dial)
        try:
            await (await s.start_qwen_text("请求", RAIXIS_STARDIVE))
            errors = [m["data"]["message"] for m in ws.messages if m["type"] == "error"]
            assert len(errors) == 1 and "超时" in errors[0] and "存储" not in errors[0]
            assert not agent._busy and len(_events(s.coordinator)) == 1
            dial.assert_awaited_once()
        finally:
            await s.close()

    asyncio.run(run())


def test_sync_purge_failure_before_writer_starts_keeps_memory_disabled(tmp_path, monkeypatch):
    async def run():
        s, _ = _make_session(monkeypatch)
        s.cfg.data_dir = str(tmp_path)
        s.set_memory("合成记忆")
        agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter([]), idle_disconnect_s=None)
        failure = sqlite3.OperationalError("synthetic purge failure")

        def reject(*args, **kwargs):
            raise failure

        monkeypatch.setattr(agent.context.store, "purge_scope", reject)
        try:
            with pytest.raises(sqlite3.OperationalError) as caught:
                s.set_memory("")
            assert caught.value is failure
            assert not s.memory_on and s._pending_fastbrain_purge
            assert not agent.context._persistence_enabled and agent._memory_revoked
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("initially_enabled", [False, True])
def test_history_off_keeps_current_rules_resume_cancellation_and_file_route(tmp_path, monkeypatch, initially_enabled):
    from freefall.stardive.agent_os.models import EvidenceState
    from freefall.stardive.engines.base import EngineProbeResult, EngineTaskResult

    async def run():
        s, ws = _make_session(monkeypatch)
        s.cfg.data_dir = str(tmp_path)
        s.set_memory("", enabled=initially_enabled)
        adapter = _StubAdapter(["done 意外回退\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, idle_disconnect_s=None)
        old = s.coordinator
        if initially_enabled:
            old.scope.record_explicit_user_rule(matter_id=None, explicit_global=True, rule_key="old", value="旧库约束")
            s.set_memory("", enabled=False)
        agent._sync_agent_os_store()
        current = s.coordinator
        watchdog = asyncio.create_task(asyncio.Event().wait())
        s._resume_watchdog = watchdog
        s._yielded_resume_ctx = object()
        try:
            assert current.store.cold_store.path == ":memory:"
            current.scope.record_explicit_user_rule(
                matter_id=None, explicit_global=True, rule_key="format", value="本轮约束"
            )
            engine = s.slow_brain_engine
            engine._client_factory = lambda _: None
            s._codex_probe_result = EngineProbeResult("codex", True, True)

            async def deliver(task, view, **kwargs):
                return EngineTaskResult(
                    task.task_id, task.run_id, "thread", "interrupted", evidence_state=EvidenceState.NOT_EXECUTED
                )

            engine.start_task = AsyncMock(side_effect=deliver)
            engine.resume_task = AsyncMock()
            with monkeypatch.context() as patch:
                qa = AsyncMock(return_value=(None, "none"))
                patch.setattr(agent, "_try_slow_brain_qa", qa)
                await agent.run_text_once("帮我做一份年度总结 PPT")
                engine.start_task.assert_awaited_once()
                engine.resume_task.assert_not_awaited()
                brief = engine.start_task.await_args.args[1].brief_text
                assert "本轮约束" in brief and "旧库约束" not in brief
                qa.assert_not_awaited()
                assert not adapter.turn_texts and len(_events(current)) == 1
                assert s._yielded_resume_ctx is None and s._resume_watchdog is None
            seen = []

            async def answer(**kwargs):
                seen.append(kwargs["agent_os_context"])
                return "只读回答"

            monkeypatch.setattr(agent, "_resolve_slow_brain", lambda: object())
            monkeypatch.setattr("freefall.live.qwen_direct.is_slow_brain_qa_intent", lambda _: True)
            monkeypatch.setattr("freefall.live.qwen_direct.run_slow_brain_answer", answer)
            await agent._try_slow_brain_qa(
                "只读归纳", authority=agent._capture_authority(), text_input=True, readonly=True
            )
            assert len(seen) == 1 and "本轮约束" in seen[0] and "旧库约束" not in seen[0]
            assert not any(m["type"] == "computer.commands" for m in ws.messages)
            if initially_enabled:
                assert not old.store.list_events()
                s.set_memory("", enabled=True)
                assert current.store.cold_store.closed
                agent._sync_agent_os_store()
                assert not s.coordinator.store.list_events()
                assert s.coordinator.scope.resolve_effective_rules(matter_id=None)[0].value == "旧库约束"
        finally:
            watchdog.cancel()
            await asyncio.gather(watchdog, return_exceptions=True)
            await s.close()

    asyncio.run(run())


def test_busy_history_does_not_redirect_a_file_request_to_another_model(tmp_path, monkeypatch):
    async def run():
        agent, adapter, ws = _agent(monkeypatch, db_path=tmp_path / "locked.sqlite")
        engine = agent.s.slow_brain_engine
        engine._client_factory = lambda _: None
        engine.probe = AsyncMock()
        engine.start_task = AsyncMock()
        await agent.start()
        entered, release = threading.Event(), threading.Event()

        def hold_writer():
            with agent.context.store._lock:
                entered.set()
                return release.wait(3)

        holder = asyncio.create_task(asyncio.to_thread(hold_writer))
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            try:
                await agent._run_utterance(None, "帮我做一份年度总结 PPT", text_input=True)
            finally:
                release.set()
            assert await holder
            engine.probe.assert_not_awaited()
            engine.start_task.assert_not_awaited()
            assert not adapter.turn_texts and not agent._busy
            assert any(m["type"] == "error" and "存储" in m["data"]["message"] for m in ws.messages)
        finally:
            release.set()
            await holder
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["before_start", "during_inspect", "during_request", "during_retirement"])
def test_stale_long_answer_never_crosses_a_new_store_generation(monkeypatch, stage):
    async def run():
        agent, adapter, ws = _agent(monkeypatch)
        s = agent.s
        s.live = agent
        s.owner = False
        original = agent.context.generation
        coord = s.coordinator
        provider = AsyncMock(return_value="只属于旧回合的回复")

        def rotate_history():
            s.set_memory("", enabled=False, clear=True)
            s.set_memory("新设置")
            # A subsequent turn can clear the cancellation latch. Its memory
            # generation must still fence the previous turn's delayed work.
            agent._cancel_event.clear()
            assert agent.context.generation != original

        async def inspect_frame(*args, **kwargs):
            rotate_history()
            return None

        async def answer(**kwargs):
            text = await provider()
            if stage == "during_request":
                rotate_history()
                await kwargs["on_partial"](text)
            return text

        async def retire(reason):
            rotate_history()

        monkeypatch.setattr(agent, "_resolve_slow_brain", lambda: object())
        monkeypatch.setattr("freefall.live.qwen_direct.is_slow_brain_qa_intent", lambda _: True)
        monkeypatch.setattr("freefall.live.qwen_direct.run_slow_brain_answer", answer)
        if stage == "during_inspect":
            s.capabilities.add("frame.inspect")
            monkeypatch.setattr("freefall.live.qwen_direct.needs_hires_screen_for_qa", lambda _: True)
            monkeypatch.setattr(agent, "_request_inspect_frame", inspect_frame)
        if stage == "during_retirement":
            monkeypatch.setattr(agent, "_retire_prestreamed_audio", retire)

        try:
            if stage == "before_start":
                rotate_history()
            with pytest.raises(asyncio.CancelledError):
                await agent._try_slow_brain_qa(
                    "生成合成段落",
                    authority=agent._capture_authority(),
                    text_input=False,
                    prestreamed_audio=stage == "during_retirement",
                    generation=original,
                )
            assert provider.await_count == int(stage in ("during_request", "during_retirement"))
            assert not coord.store.list_events(kinds=("assistant_reply",))
            assert not any(m["type"] in ("computer.commands", "live.transcript") for m in ws.messages)
            assert not adapter.turn_texts
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("revoke_after_first", [False, True])
def test_long_answer_insert_cannot_move_to_a_new_history_generation(monkeypatch, revoke_after_first):
    async def run():
        agent, _, ws = _agent(monkeypatch)
        s = agent.s
        s.live = agent
        s.owner = False
        s.platform = "windows"
        s.state = {"frontmost_app": "Mail", "ax_focus": {"role": "AXTextArea", "title": "正文"}}
        pieces = []
        reply = "合成正文" * 300
        provider = AsyncMock(return_value=reply)

        async def insert(cmd, *args, **kwargs):
            assert cmd.verb == "type"
            pieces.append(cmd.args["text"])
            if revoke_after_first and len(pieces) == 1:
                s.set_memory("", enabled=False, clear=True)
                s.set_memory("新设置")
                agent._cancel_event.clear()
            return "field_value_verified", "continue"

        monkeypatch.setattr(agent, "_resolve_slow_brain", lambda: object())
        monkeypatch.setattr(agent, "_dispatch_dsl", insert)
        monkeypatch.setattr("freefall.live.qwen_direct.is_slow_brain_qa_intent", lambda _: True)
        monkeypatch.setattr("freefall.live.qwen_direct.should_auto_insert_slow_reply", lambda *a, **kw: True)
        monkeypatch.setattr("freefall.live.qwen_direct.run_slow_brain_answer", provider)
        try:
            task = agent._try_slow_brain_qa(
                "帮我写入正文",
                authority=agent._capture_authority(),
                text_input=True,
                generation=agent.context.generation,
            )
            if revoke_after_first:
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert len(pieces) == 1 and reply.startswith(pieces[0]) and pieces[0] != reply
                assert not s.coordinator.store.list_events(kinds=("assistant_reply",))
            else:
                result, status = await task
                assert status == "done" and result and reply in result
                assert len(pieces) == 2 and "".join(pieces) == reply
            provider.assert_awaited_once()
            assert not any(m["type"] == "computer.commands" for m in ws.messages)
        finally:
            await s.close()

    asyncio.run(run())
