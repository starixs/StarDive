"""Synthetic checks for memory suspension, snapshot validity and per-turn storage failures."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from test_agent_os_turn_store import _agent, _events
from test_self_quit import _make_native_turn

from freefall.live import qwen_direct
from freefall.stardive.agent_os.store import AgentOSStore


@pytest.mark.parametrize("backing", ["disk", "ram", "scoped-ram"])
def test_suspension_detaches_even_scoped_ram_and_retires_temporary_rules(tmp_path, monkeypatch, backing):
    async def run():
        path = tmp_path / "old.sqlite" if backing == "disk" else ":memory:"
        agent, _, _ = _agent(monkeypatch, db_path=path, scope_key="scope" if backing == "scoped-ram" else None)
        s = agent.s
        s.live = agent
        old = s.coordinator
        assert (old.store.cold_store.path != ":memory:") == (backing == "disk")
        old.scope.record_explicit_user_rule(matter_id=None, explicit_global=True, rule_key="old", value="旧约束")
        old.set_current_matter("old")
        try:
            s.set_memory("", enabled=False)
            assert s.coordinator is None and s.agent_os_store is None
            agent._ingest_agent_os_turn("本次合成请求", source="voice", modality="voice")
            current = s.coordinator
            ram = current.store.cold_store
            assert ram is not old.store.cold_store and ram.path == ":memory:"
            assert current.current_matter_id is None and not _events(old)
            current.scope.record_explicit_user_rule(
                matter_id=None, explicit_global=True, rule_key="new", value="临时约束"
            )
            view, _ = await agent._fast_turn_view("检查约束", agent._capture_authority())
            assert [r.value for r in view.effective_rules] == ["临时约束"]
            assert len(_events(current)) == 1
            s.set_memory("", enabled=False)
            assert ram.closed and s.coordinator is None
            agent._sync_agent_os_store()
            second = s.agent_os_store.cold_store
            assert second is not ram and not _events(s.coordinator)
            s.set_memory("", enabled=True)
            assert second.closed
            agent._sync_agent_os_store()
            assert s.agent_os_store.cold_store is old.store.cold_store
            assert not _events(s.coordinator)
            if backing == "disk":
                assert [r.value for r in old.store.list_rules()] == ["旧约束"]
        finally:
            await s.close()

    asyncio.run(run())


def test_failed_temporary_attach_does_not_pin_an_unusable_handle(monkeypatch):
    async def run():
        agent, _, _ = _agent(monkeypatch, db_path=":memory:")
        agent.suspend_memory()
        seen = []

        def fail(*, cold_store, **kwargs):
            seen.append(cold_store)
            raise sqlite3.OperationalError("synthetic")

        try:
            with monkeypatch.context() as patch:
                patch.setattr(agent.s, "ensure_agent_os", fail)
                with pytest.raises(sqlite3.OperationalError):
                    agent._sync_agent_os_store()
            assert len(seen) == 1 and seen[0].closed and agent.s.coordinator is None
            agent._sync_agent_os_store()
            assert agent.s.agent_os_store.cold_store is not seen[0]
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


@pytest.mark.parametrize("mutation", ["archive", "rule", "task", "epoch", "pending", "purge", "close", "edit"])
def test_committed_view_only_tolerates_unrelated_cold_archive(tmp_path, mutation):
    with closing(AgentOSStore(db_path=tmp_path / "read.sqlite", markdown_dir=tmp_path / "views")) as st:
        matter = st.upsert_matter(matter_id="m", title="合成事项")
        rules = st.matter_markdown_dir(matter) / "rules.md"
        from freefall.stardive.agent_os.models import TaskRecord

        st.upsert_task(TaskRecord(task_id="t", matter_id="m", status="running", goal="old"))
        db = st.cold_store.db

        def read():
            with st.committed_read():
                assert st.get_matter("m") and st.get_task("t") and not st.list_rules()
                st.import_edited_matter_rules("m")
                if mutation == "archive":
                    st.cold_store.upsert_task("archive", "合成归档")
                elif mutation == "purge":
                    st.cold_store.purge_scope("")
                elif mutation == "close":
                    st.cold_store.close()
                elif mutation == "edit":
                    rules.write_text("- 合成修改", encoding="utf-8")
                else:
                    with db:
                        db.execute(
                            {
                                "rule": "INSERT INTO os_memory_rules (rule_id,scope_kind,scope_id,rule_key,value_enc,privacy_epoch,updated_at) VALUES ('r','global','global','style','new',1,1)",
                                "task": "UPDATE os_tasks SET status='done' WHERE task_id='t'",
                                "epoch": "UPDATE os_meta SET value='9' WHERE key='privacy_epoch'",
                                "pending": "UPDATE os_meta SET value='9' WHERE key='pending_purge_epoch'",
                            }[mutation]
                        )

        if mutation == "archive":
            read()
        else:
            with pytest.raises(sqlite3.OperationalError):
                read()


def _pending(store):
    return store.db.execute("SELECT value FROM os_meta WHERE key='pending_purge_epoch'").fetchone()[0]


_unlink = Path.unlink


def _locked_rule_file(path, *args, **kwargs):
    if path.name == "rules.md":
        raise PermissionError("synthetic lock")
    return _unlink(path, *args, **kwargs)


@pytest.mark.parametrize("replace", [False, True])
def test_locked_exports_do_not_block_database_erasure_or_delete_a_new_session(tmp_path, monkeypatch, replace):
    path = tmp_path / "old.sqlite"
    folder = tmp_path / "views"
    root = folder / "matters"
    with closing(AgentOSStore(db_path=path, markdown_dir=folder)) as st:
        st.upsert_matter(matter_id="old", title="旧事项")
        st.cold_store.upsert_task("cold", "旧归档")
        before = st.privacy_epoch()
        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", _locked_rule_file)
            with pytest.raises(PermissionError):
                st.purge_all()
        assert not st.get_matter("old") and not st.cold_store.list_tasks()
        assert int(_pending(st)) == st.privacy_epoch() > before
        assert list(folder.rglob("rules.md"))
        st.cold_store.upsert_task("new", "新归档")
    if replace:
        root.mkdir(exist_ok=True)
        (root / "new.md").write_text("new", encoding="utf-8")
    with closing(AgentOSStore(db_path=path, markdown_dir=folder)) as reopened:
        assert _pending(reopened) == "0" and not list(folder.rglob("rules.md"))
        assert len(reopened.cold_store.list_tasks()) == 1
        if replace:
            assert (root / "new.md").read_text(encoding="utf-8") == "new"


@pytest.mark.parametrize(
    "pathway,stage",
    [
        (pathway, stage)
        for pathway in ("typed", "native", "late", "prestream")
        for stage in ("fast", "long", "record")
        if pathway != "late" or stage != "fast"
    ],
)
def test_failed_store_retires_only_turn_before_one_error(monkeypatch, pathway, stage):
    async def run():
        agent, adapter, ws = _agent(monkeypatch, db_path=":memory:")
        question = "请只读总结当前页面内容"
        provider = AsyncMock(return_value="合成回答")
        monkeypatch.setattr(agent, "_resolve_slow_brain", lambda: object())
        monkeypatch.setattr(qwen_direct, "is_slow_brain_qa_intent", lambda _: True)
        monkeypatch.setattr(qwen_direct, "run_slow_brain_answer", provider)
        retire = AsyncMock()
        monkeypatch.setattr(agent, "_retire_prestreamed_audio", retire)
        native = None
        if pathway in ("native", "late"):
            native = _make_native_turn(
                agent,
                transcript=question if pathway == "native" else "",
                deltas=("done 合成答复\n",),
                on_before_deltas=lambda t: setattr(t, "transcript", question),
            )
            native.raw_frame = agent.s.ring.newest()
        emit = agent.s.emit

        async def check_order(kind, **kwargs):
            if kind == "error":
                if native:
                    assert native.cancel_event.is_set()
                if pathway == "prestream":
                    retire.assert_awaited_once()
            await emit(kind, **kwargs)

        monkeypatch.setattr(agent.s, "emit", check_order)
        try:
            with monkeypatch.context() as patch:
                caller, name = {
                    "fast": (agent.s.context_views, "build_fast_brain_view"),
                    "long": (agent.s.context_views, "build_longform_view"),
                    "record": (agent.s.coordinator, "record_assistant_reply"),
                }[stage]
                patch.setattr(caller, name, Mock(side_effect=sqlite3.OperationalError("private-synthetic")))
                if native:
                    await agent._run_utterance(bytes(3200), native_vad_turn=native, prestreamed_audio=True)
                else:
                    await agent._run_utterance(
                        None, question, text_input=True, prestreamed_audio=pathway == "prestream"
                    )
            assert not agent._busy and agent.turn_store_failed
            assert provider.await_count == int(stage == "record")
            errors = [m["data"] for m in ws.messages if m["type"] == "error"]
            assert len(errors) == 1 and errors[0]["message"] == qwen_direct.TURN_STORE_ERROR
            assert not any(m["type"] in ("computer.commands", "say") for m in ws.messages)
            assert retire.await_count == int(pathway == "prestream")
            assert not adapter.turn_texts
            await agent._run_utterance(None, "合成第二轮", text_input=True)
            assert not agent.turn_store_failed and provider.await_count == 1 + int(stage == "record")
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


@pytest.mark.parametrize("message", ["给主播打赏", "验证码 000000", "请输验。证。码 000000"])
def test_sensitive_text_never_enters_agent_os_before_local_fast_lane(monkeypatch, message):
    async def run():
        agent, _, _ = _agent(monkeypatch)
        monkeypatch.setattr(agent, "_try_local_fast_lane", AsyncMock(return_value=True))
        try:
            await agent.run_text_once(message)
            assert not _events(agent.s.coordinator)
            assert agent._last_ingested_agent_os_turn is None
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


@pytest.mark.parametrize("suspend_first", [False, True])
def test_archive_writer_retries_locked_exports_without_reclearing_database(tmp_path, monkeypatch, suspend_first):
    from test_qwen_live_text_input import _StubAdapter, _make_session

    from freefall.stardive.context import ColdMemoryStore

    async def run():
        s, _ = _make_session(monkeypatch)
        s.cfg.data_dir = str(tmp_path)
        s.set_memory("初始记忆", enabled=True)
        agent = s.live = qwen_direct.QwenDirectLiveAgent(s, adapter=_StubAdapter([]), idle_disconnect_s=None)
        store = s.agent_os_store
        disk = store.cold_store
        path = disk.path
        root = tmp_path / "agent_os" / "matters"
        store.upsert_matter(matter_id="old", title="旧事项")
        disk.upsert_task("old", "旧归档")
        await agent.start()
        try:
            if suspend_first:
                s.set_memory("", enabled=False)
                agent._sync_agent_os_store()
                assert s.agent_os_store.cold_store is not disk and root.is_dir()
            with monkeypatch.context() as patch:
                patch.setattr(Path, "unlink", _locked_rule_file)
                s.set_memory("", enabled=False, clear=True)
                await asyncio.wait_for(agent.context.writes.join(), 3)
                assert not disk.list_tasks() and not store.get_matter("old")
                assert s._pending_fastbrain_purge and _pending(store) != "0"
                assert not agent.context._persistence_enabled
            root.mkdir(exist_ok=True)
            (root / "new.md").write_text("new", encoding="utf-8")
            disk.upsert_task("new", "新归档")
        finally:
            await s.close()
        with closing(ColdMemoryStore(path, encrypt=True)) as check:
            assert [row["task_id"] for row in check.list_tasks()] == ["new"]
            assert check.db.execute("SELECT value FROM os_meta WHERE key='pending_purge_epoch'").fetchone() == ("0",)
        assert not list(tmp_path.rglob("rules.md"))
        assert (root / "new.md").read_text(encoding="utf-8") == "new"

    asyncio.run(run())


@pytest.mark.parametrize("suspend_first", [False, True])
def test_explicit_clear_reaches_scoped_memory_store_when_suspended(monkeypatch, suspend_first):
    async def run():
        agent, _, _ = _agent(monkeypatch, db_path=":memory:", scope_key="same")
        s = agent.s
        s.live = agent
        s.owner = False
        old = s.coordinator
        old.scope.record_explicit_user_rule(matter_id=None, explicit_global=True, rule_key="prior", value="旧规则")
        try:
            if suspend_first:
                s.set_memory("", enabled=False)
                agent._sync_agent_os_store()
            s.set_memory("", enabled=False, clear=True)
            s.set_memory("", enabled=True)
            agent._sync_agent_os_store()
            assert not s.agent_os_store.list_rules()
        finally:
            await s.close()

    asyncio.run(run())


def test_live_store_failure_does_not_end_worker_or_contaminate_the_next_request(monkeypatch):
    async def run():
        agent, adapter, client = _agent(monkeypatch)
        monkeypatch.setattr(agent, "_resolve_slow_brain", lambda: object())
        monkeypatch.setattr(qwen_direct, "is_slow_brain_qa_intent", lambda _: True)
        answer = AsyncMock(return_value="第二个请求已完成")
        monkeypatch.setattr(qwen_direct, "run_slow_brain_answer", answer)
        started = asyncio.Event()
        real = agent.s.context_views.build_longform_view

        def fail(**_):
            started.set()
            raise sqlite3.OperationalError("synthetic")

        await agent.start()
        try:
            with monkeypatch.context() as patch:
                patch.setattr(agent.s.context_views, "build_longform_view", fail)
                assert agent.submit_text("只读总结当前页面")
                await asyncio.wait_for(started.wait(), 2)
                await asyncio.wait_for(agent.turn, 2)
            assert not agent._worker.done() and not agent.worker_failed
            assert not answer.await_count and not adapter.turn_texts
            assert len([m for m in client.messages if m["type"] == "error"]) == 1
            started.clear()

            def recover(**kwargs):
                started.set()
                return real(**kwargs)

            monkeypatch.setattr(agent.s.context_views, "build_longform_view", recover)
            assert agent.submit_text("只读总结第二页")
            await asyncio.wait_for(started.wait(), 2)
            await asyncio.wait_for(agent.turn, 2)
            assert not agent._worker.done() and not agent.turn_store_failed
            assert answer.await_count == 1
            assert not any(m["type"] == "computer.commands" for m in client.messages)
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError, sqlite3.OperationalError])
def test_unmarked_provider_error_or_cancel_never_becomes_a_storage_error(monkeypatch, failure):
    async def run():
        agent, _, client = _agent(monkeypatch)
        monkeypatch.setattr(agent, "_resolve_slow_brain", lambda: object())
        monkeypatch.setattr(qwen_direct, "is_slow_brain_qa_intent", lambda _: True)
        error = failure("synthetic")
        monkeypatch.setattr(qwen_direct, "run_slow_brain_answer", AsyncMock(side_effect=error))
        try:
            with pytest.raises(failure) as caught:
                await agent._run_utterance(None, "只读总结当前页面", text_input=True)
            assert caught.value is error and not agent.turn_store_failed
            assert not any(m["type"] == "error" for m in client.messages)
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "final,writes", [("请给主播打赏", 0), ("验证码 000000", 0), ("嗯", 0), ("停", 0), ("看看页面", 1)]
)
def test_late_transcript_filters_before_storage(monkeypatch, final, writes):
    async def run():
        agent, _, _ = _agent(monkeypatch)
        try:
            turn = _make_native_turn(
                agent,
                deltas=("done 合成回复\n",),
                on_before_deltas=lambda t: setattr(t, "transcript", final),
            )
            turn.raw_frame = agent.s.ring.newest()
            await agent._run_utterance(bytes(3200), native_vad_turn=turn, prestreamed_audio=True)
            assert len(_events(agent.s.coordinator)) == writes
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


def test_pause_during_committed_clear_does_not_enqueue_a_second_erasure(tmp_path, monkeypatch):
    import threading

    from test_qwen_live_text_input import _StubAdapter, _make_session

    async def run():
        s, _ = _make_session(monkeypatch)
        s.cfg.data_dir = str(tmp_path)
        s.set_memory("", enabled=True)
        agent = s.live = qwen_direct.QwenDirectLiveAgent(s, adapter=_StubAdapter([]), idle_disconnect_s=None)
        store = s.agent_os_store
        disk = store.cold_store
        store.upsert_matter(matter_id="m", title="旧事项")
        old_epoch = store.privacy_epoch()
        entered, resume = threading.Event(), threading.Event()
        finish = disk.finish_export_clear

        def slow_finish(epoch):
            finish(epoch)
            if not entered.is_set():
                disk.upsert_task("new", "另一会话的新归档")
                entered.set()
                assert resume.wait(3)

        monkeypatch.setattr(disk, "finish_export_clear", slow_finish)
        await agent.start()
        try:
            s.set_memory("", enabled=True, clear=True)
            assert await asyncio.to_thread(entered.wait, 2)
            s.set_memory("", enabled=False)
            resume.set()
            await asyncio.wait_for(agent.context.writes.join(), 3)
            assert [row["task_id"] for row in disk.list_tasks()] == ["new"]
            assert store.privacy_epoch() == old_epoch + 1
            assert not s._pending_fastbrain_purge and not agent.context._persistence_enabled
        finally:
            resume.set()
            await s.close()

    asyncio.run(run())


def test_deferred_owner_clear_never_selects_a_replacement_database(tmp_path):
    from freefall.config import Config
    from freefall.server.session import Session
    from freefall.stardive.context import ColdMemoryStore
    from freefall.stardive.memory_policy import MANAGED_DB_FILENAME

    async def run():
        s = Session(Config(data_dir=str(tmp_path), stt="none", provider="fake"))
        s.owner = True
        db = tmp_path / MANAGED_DB_FILENAME
        with closing(ColdMemoryStore(db)) as old:
            old.upsert_task("old", "待清除记录")
        try:
            s.set_memory("", enabled=False, clear=True)
            # No await between request and replacement. The background worker
            # cannot have opened the original handle yet.
            db.rename(tmp_path / "detached.sqlite")
            with closing(ColdMemoryStore(db)) as new:
                new.upsert_task("new", "新会话")
            await asyncio.gather(*list(s._live_writes))
            with closing(ColdMemoryStore(db)) as check:
                assert [row["task_id"] for row in check.list_tasks()] == ["new"]
            assert s._pending_fastbrain_purge
        finally:
            await s.close()

    asyncio.run(run())


def test_existing_exports_from_before_the_identity_migration_are_still_cleared(tmp_path):
    db = tmp_path / "shared.sqlite"
    directory = tmp_path / "view"
    with closing(AgentOSStore(db_path=db, markdown_dir=directory)) as store:
        store.upsert_matter(matter_id="m", title="已存在的事项")
        with store.db:
            store.db.execute("DELETE FROM os_meta WHERE key='export_identity'")
    with closing(AgentOSStore(db_path=db, markdown_dir=directory)) as reopened:
        reopened.purge_all()
        assert not (directory / "matters").exists() and _pending(reopened) == "0"


def test_replaced_export_root_survives_and_is_not_marked_complete(tmp_path):
    directory = tmp_path / "view"
    with closing(AgentOSStore(db_path=tmp_path / "original.sqlite", markdown_dir=directory)) as old:
        old.upsert_matter(matter_id="m", title="已存在的事项")
        old.cold_store.upsert_task("old", "旧归档")
        root = directory / "matters"
        root.rename(directory / "detached")
        root.mkdir()
        (root / "new.md").write_text("new", encoding="utf-8")
        with pytest.raises(OSError):
            old.purge_all()
        assert (root / "new.md").read_text(encoding="utf-8") == "new"
        assert not old.cold_store.list_tasks() and _pending(old) != "0"


def test_a_closed_or_replaced_audio_owner_never_clears_successor_audio(monkeypatch):
    async def run():
        agent, _, client = _agent(monkeypatch)
        retire = AsyncMock()
        monkeypatch.setattr(agent, "_retire_prestreamed_audio", retire)
        replacement = asyncio.create_task(asyncio.Event().wait())

        def replace(**_):
            agent._active_turn = replacement
            raise sqlite3.OperationalError("synthetic")

        monkeypatch.setattr(agent.s.context_views, "build_fast_brain_view", replace)
        try:
            await agent._run_utterance(None, "检查第一轮", text_input=True, prestreamed_audio=True)
            retire.assert_not_awaited()
            assert not any(m["type"] in ("error", "computer.commands") for m in client.messages)
            assert not replacement.done()
        finally:
            replacement.cancel()
            await asyncio.gather(replacement, return_exceptions=True)
            agent._active_turn = None
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


@pytest.mark.parametrize("when", ["before", "after_read", "during_check", "retained"])
def test_snapshot_rule_recheck_needs_continuous_permission(tmp_path, monkeypatch, when):
    with closing(AgentOSStore(db_path=tmp_path / "read.db", markdown_dir=tmp_path / "views")) as st:
        matter = st.upsert_matter(matter_id="m", title="合成事项")
        rules = st.matter_markdown_dir(matter) / "rules.md"
        allowed = when != "before"
        original = Path.read_text
        reads = []

        def read_text(path, *args, **kwargs):
            nonlocal allowed
            result = original(path, *args, **kwargs)
            if path == rules:
                reads.append(allowed)
                if when == "during_check" and len(reads) == 2:
                    allowed = False
            return result

        def snapshot():
            nonlocal allowed
            with st.committed_read(allowed=lambda: allowed):
                assert st.db is not st.cold_store.db
                st.import_edited_matter_rules("m")
                if when == "after_read":
                    allowed = False

        monkeypatch.setattr(Path, "read_text", read_text)
        if when == "retained":
            snapshot()
        else:
            with pytest.raises(asyncio.CancelledError):
                snapshot()
        assert reads == [True] * {"before": 0, "after_read": 1, "during_check": 2, "retained": 2}[when]
        assert st.db is st.cold_store.db
        with st.committed_read():
            assert st.get_matter("m")


@pytest.mark.parametrize("mode", ["off", "unset", "on", "revoke", "matter", "session", "replace", "rule"])
@pytest.mark.parametrize("has_file", [False, True])
def test_busy_snapshot_respects_history_permission(tmp_path, monkeypatch, mode, has_file):
    async def run():
        agent, adapter, ws = _agent(monkeypatch, db_path=tmp_path / "busy.db")
        s = agent.s
        authorized = mode not in {"off", "unset", "rule"}
        if authorized:
            s.set_memory("合成授权", enabled=True)
        elif mode == "off":
            # Keep this disk binding to catch an in-flight permission change.
            monkeypatch.setattr(s, "_client_memory_enabled", False)
        assert s.memory_on == authorized
        coord = s.coordinator
        store = coord.store
        assert store.cold_store.path != ":memory:"
        store.upsert_matter(matter_id="m", title="合成事项")
        coord.set_current_matter("m")
        if has_file:
            coord.register_artifact(
                artifact_id="old",
                artifact_type="pptx",
                title="旧文件内容",
                location=str(tmp_path / "old.pptx"),
            )
        if mode == "rule":
            coord.scope.record_explicit_user_rule(
                matter_id=None, explicit_global=True, rule_key="format", value="合成约束"
            )
        entered, release = threading.Event(), threading.Event()
        history_reads = []
        original = store.list_artifacts

        def artifacts(*args, **kwargs):
            history_reads.append("list")
            result = original(*args, **kwargs)
            if mode == "revoke":
                monkeypatch.setattr(s, "_client_memory_enabled", False)
            elif mode == "matter":
                coord.set_current_matter("other")
            elif mode == "session":
                monkeypatch.setattr(s, "voice_session_id", "replacement")
            elif mode == "replace":
                monkeypatch.setattr(s, "context_views", None)
            return result

        def hold():
            with store.cold_store._lock:
                entered.set()
                return release.wait(4)

        holder = asyncio.create_task(asyncio.to_thread(hold))
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            with monkeypatch.context() as patch:
                patch.setattr(store, "list_artifacts", artifacts)
                lookup = Mock(wraps=store.get_artifact_by_ref)
                patch.setattr(store, "get_artifact_by_ref", lookup)
                build = Mock(wraps=s.context_views.build_fast_brain_view)
                patch.setattr(s.context_views, "build_fast_brain_view", build)
                request = agent._fast_turn_view("改一下", agent._capture_authority())
                if mode in {"revoke", "matter", "session", "replace"}:
                    with pytest.raises(asyncio.CancelledError):
                        await request
                    build.assert_not_called()
                elif mode == "rule" or (mode == "on" and has_file):
                    with pytest.raises(sqlite3.OperationalError):
                        await request
                else:
                    view, snapshot_only = await request
                    assert snapshot_only
                    assert "旧文件内容" not in str(view)
                assert history_reads == (["list"] if authorized else [])
                if not authorized:
                    lookup.assert_not_called()
            assert not adapter.turn_texts and not any(m["type"] == "computer.commands" for m in ws.messages)
        finally:
            release.set()
            assert await holder
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_cancelling_busy_snapshot_stops_the_worker_before_reading_context(tmp_path, monkeypatch):
    async def run():
        agent, _, _ = _agent(monkeypatch, db_path=tmp_path / "cancel.db")
        s = agent.s
        s.set_memory("合成授权", enabled=True)
        coord = s.coordinator
        store = coord.store
        coord.set_current_matter("m")
        started, release = threading.Event(), threading.Event()
        writer, finish = threading.Event(), threading.Event()
        stopped = threading.Event()

        def hold():
            with store.cold_store._lock:
                writer.set()
                return finish.wait(5)

        original = store.list_artifacts
        original_snapshot = store.committed_read

        def artifacts(*args, **kwargs):
            found = original(*args, **kwargs)
            started.set()
            assert release.wait(4)
            return found

        @contextmanager
        def track(**kwargs):
            try:
                with original_snapshot(**kwargs):
                    yield
            finally:
                stopped.set()

        holder = asyncio.create_task(asyncio.to_thread(hold))
        try:
            assert await asyncio.to_thread(writer.wait, 1)
            build = Mock(wraps=s.context_views.build_fast_brain_view)
            monkeypatch.setattr(s.context_views, "build_fast_brain_view", build)
            monkeypatch.setattr(store, "list_artifacts", artifacts)
            monkeypatch.setattr(store, "committed_read", track)
            task = asyncio.create_task(agent._fast_turn_view("查看内容", agent._capture_authority()))
            assert await asyncio.to_thread(started.wait, 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            release.set()
            assert await asyncio.to_thread(stopped.wait, 2)
            build.assert_not_called()
        finally:
            release.set()
            finish.set()
            assert await holder
            await agent.close()
            await s.close()

    asyncio.run(run())
