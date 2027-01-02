"""Offline erasure, export ownership and failed-turn recovery with generated local files."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from test_agent_os_turn_store import _agent
from test_qwen_live_text_input import _StubAdapter, _make_session

from freefall.live import qwen_direct
from freefall.stardive.agent_os.store import AgentOSStore
from freefall.stardive.context import ColdMemoryStore
from freefall.stardive.memory_policy import MANAGED_DB_FILENAME


def _open(tmp_path):
    return AgentOSStore(db_path=tmp_path / "example.sqlite", markdown_dir=tmp_path / "views")


def _meta(store):
    return dict(store.db.execute("SELECT key, value FROM os_meta"))


def _seed(store, *, legacy=False):
    matter = store.upsert_matter(matter_id="M-1", title="合成")
    store.cold_store.upsert_task("old", "旧归档")
    if legacy:
        with store.db:
            store.db.execute("DELETE FROM os_meta WHERE key LIKE 'export_%'")
    return store.matter_markdown_dir(matter)


@pytest.mark.parametrize("metadata", [".DS_Store", "desktop.ini", "Thumbs.db"])
@pytest.mark.parametrize("legacy", [True, False])
def test_browser_metadata_is_preserved_without_blocking_migration_or_erasure(tmp_path, metadata, legacy):
    with closing(_open(tmp_path)) as old:
        folder = _seed(old, legacy=legacy)
        for directory in (folder, folder.parent):
            (directory / metadata).write_bytes(b"browser")
    with closing(_open(tmp_path)) as store:
        assert store.sync_matter_markdown("M-1") == folder
        store.purge_all()
        assert not store.get_matter("M-1") and not store.cold_store.list_tasks()
        assert not list(folder.parent.rglob("*.md"))
        assert _meta(store)["pending_purge_epoch"] == "0"
        for directory in (folder, folder.parent):
            assert (directory / metadata).read_bytes() == b"browser"
        assert store.upsert_matter(matter_id="M-1", title="合成")
        assert (folder / "rules.md").is_file()


@pytest.mark.parametrize("legacy", [True, False])
@pytest.mark.parametrize("location", ["root", "matter", "same-suffix", "changed"])
def test_erasure_removes_only_attributed_views_and_never_reimports_residue(tmp_path, legacy, location):
    with closing(_open(tmp_path)) as old:
        folder = _seed(old, legacy=legacy)
        root = folder.parent
        other = root / "note.md"
        if location == "matter":
            other = folder / "draft.md"
        elif location == "same-suffix":
            other = root / "other-M-1" / "rules.md"
            other.parent.mkdir()
        elif location == "changed":
            other = folder / "rules.md"
        other.write_text("- [old]: private fixture\n", encoding="utf-8")
    with closing(_open(tmp_path)) as store:
        with pytest.raises(OSError):
            store.purge_all()
        assert not store.get_matter("M-1") and not store.cold_store.list_tasks()
        if location != "changed":
            assert not (folder / "rules.md").exists() and not (folder / "background.md").exists()
        assert _meta(store)["pending_purge_epoch"] == "0"
        assert _meta(store).get("export_identity") != "unverified"
    for _ in range(2):
        with closing(_open(tmp_path)) as store:
            assert store.upsert_matter(matter_id="M-1", title="合成")
            assert store.import_edited_matter_rules("M-1") == []
            assert other.read_text(encoding="utf-8") == "- [old]: private fixture\n"
            with pytest.raises(OSError):
                store.purge_all()
    root.rename(root.with_name("kept"))
    with closing(_open(tmp_path)) as store:
        assert store.upsert_matter(matter_id="M-1", title="合成")
        assert (folder / "rules.md").is_file()
        store.purge_all()


@pytest.mark.parametrize("moved", [False, True])
def test_invalid_upgrade_marker_cannot_replay_deletion_or_capture_new_content(tmp_path, moved):
    with closing(_open(tmp_path)) as old:
        folder = _seed(old)
        root = folder.parent
        with old.db:
            old.db.execute("DELETE FROM os_matters")
            old.db.execute("UPDATE os_meta SET value='unverified' WHERE key='export_identity'")
            old.db.execute("UPDATE os_meta SET value='1' WHERE key='pending_purge_epoch'")
        old.cold_store.upsert_task("later", "后续会话")
        if moved:
            root.rename(root.with_name("moved"))
        else:
            (folder / "rules.md").write_text("- [old]: private fixture\n", encoding="utf-8")
    for _ in range(2):
        with closing(_open(tmp_path)) as store:
            assert _meta(store)["pending_purge_epoch"] == "0"
            assert "export_identity" not in _meta(store)
            assert len(store.cold_store.list_tasks()) == 2
            if not moved:
                assert store.upsert_matter(matter_id="M-1", title="合成")
                assert not store.import_edited_matter_rules("M-1")
                assert (folder / "rules.md").read_text(encoding="utf-8").endswith("private fixture\n")
    with closing(_open(tmp_path)) as store:
        if moved:
            assert store.upsert_matter(matter_id="M-1", title="合成")
            store.purge_all()
            assert (root.with_name("moved") / folder.name / "rules.md").exists()
        else:
            with pytest.raises(OSError):
                store.purge_all()


@pytest.mark.parametrize("target", ["root", "folder", "rules", "link"])
def test_replacement_never_becomes_an_edit_or_a_cleanup_target(tmp_path, target):
    with closing(_open(tmp_path)) as store:
        folder = _seed(store)
        root = folder.parent
        rules = folder / "rules.md"
        victim = {"root": root, "folder": folder, "rules": rules, "link": rules}[target]
        victim.rename(tmp_path / "moved")
        folder.mkdir(exist_ok=True, parents=True)
        if target == "link":
            try:
                rules.symlink_to(tmp_path / "external")
            except OSError:
                pytest.skip("cannot create links on this host")
        rules.write_text("- [old]: private fixture\n", encoding="utf-8")
        assert not store.import_edited_matter_rules("M-1")
        assert not store.list_rules(scope_id="M-1")
        assert store.sync_matter_markdown("M-1") is None
        with pytest.raises(OSError):
            store.purge_all()
        assert not store.cold_store.list_tasks()
    with closing(_open(tmp_path)) as reopened:
        assert reopened.upsert_matter(matter_id="M-1", title="合成")
        assert not reopened.import_edited_matter_rules("M-1")
        assert rules.read_text(encoding="utf-8") == "- [old]: private fixture\n"
        reopened.forget_matter("M-1")
        assert rules.read_text(encoding="utf-8") == "- [old]: private fixture\n"


def test_missing_root_rebinds_and_persistent_lock_never_blocks_new_database_work(tmp_path, monkeypatch):
    with closing(_open(tmp_path)) as old:
        folder = _seed(old)
        folder.parent.rename(tmp_path / "first")
        assert old.sync_matter_markdown("M-1") == folder
    with monkeypatch.context() as patch:
        original = Path.unlink

        def locked(path, *args, **kwargs):
            if path.name == "rules.md":
                raise PermissionError("private fixture")
            return original(path, *args, **kwargs)

        patch.setattr(Path, "unlink", locked)
        with closing(_open(tmp_path)) as store:
            with pytest.raises(PermissionError):
                store.purge_all()
            epoch = store.privacy_epoch()
            assert int(_meta(store)["pending_purge_epoch"]) == epoch
            assert not store.cold_store.list_tasks()
        with closing(_open(tmp_path)) as reopened:
            assert reopened.upsert_matter(matter_id="M-1", title="合成")
            reopened.cold_store.upsert_task("later", "新归档")
            assert reopened.privacy_epoch() == epoch
            assert not reopened.import_edited_matter_rules("M-1")
            with reopened.committed_read():
                assert reopened.get_matter("M-1")
    with closing(_open(tmp_path)) as recovered:
        assert _meta(recovered)["pending_purge_epoch"] == "0"
        assert recovered.privacy_epoch() == epoch and recovered.get_matter("M-1")
        assert [t["task_id"] for t in recovered.cold_store.list_tasks()] == ["later"]
        assert not list((tmp_path / "views").rglob("rules.md"))
        assert (tmp_path / "first" / folder.name / "rules.md").exists()


@pytest.mark.parametrize("agent_active", [False, True])
@pytest.mark.parametrize("fault", [PermissionError, sqlite3.OperationalError])
def test_synchronous_cleanup_failure_does_not_abandon_other_bindings(tmp_path, monkeypatch, agent_active, fault):
    async def run():
        db = tmp_path / MANAGED_DB_FILENAME
        with closing(ColdMemoryStore(db)) as disk:
            disk.upsert_task("old", "旧归档")
        session, client = _make_session(monkeypatch)
        session.cfg.data_dir = str(tmp_path)
        session.set_memory("已有记忆")
        agent = qwen_direct.QwenDirectLiveAgent(
            session, adapter=_StubAdapter([]), db_path=tmp_path / "other.sqlite", idle_disconnect_s=None
        )
        if agent_active:
            session._qwen_text_agent = agent
        coord = session.coordinator
        coord.store.upsert_matter(matter_id="M", title="合成")
        coord.set_current_matter("M")
        fail = Mock(side_effect=fault("private fixture"))
        purge = Mock(wraps=session._purge_managed_fastbrain_db)
        try:
            with monkeypatch.context() as patch:
                patch.setattr(coord.store.cold_store.exports, "remove", fail)
                patch.setattr(session, "_purge_managed_fastbrain_db", purge)
                await session.receive(json.dumps({"type": "memory.set", "data": {"text": "", "clear": True}}))
                await asyncio.gather(*list(session._live_writes))
            assert not session.memory_on and session._pending_fastbrain_purge
            assert coord.current_matter_id is None and session.coordinator is None
            assert fail.call_count == purge.call_count == 1
            with closing(ColdMemoryStore(db)) as clean:
                assert not clean.list_tasks()
            errors = [m["data"] for m in client.messages if m["type"] == "error"]
            assert len(errors) == 1 and errors[0]["terminal"] and errors[0]["code"] == "task"
            assert "private fixture" not in str(errors) and "清理" in errors[0]["message"]
            await session.receive(json.dumps({"type": "memory.set", "data": {"enabled": False, "text": ""}}))
            assert not session.memory_on
        finally:
            await agent.close()
            await session.close()

    asyncio.run(run())


@pytest.mark.parametrize("fault", [OSError, ValueError, sqlite3.OperationalError])
def test_file_route_store_failure_ends_one_turn_and_worker_accepts_next(monkeypatch, fault):
    async def run():
        agent, adapter, client = _agent(monkeypatch, db_path=":memory:")
        session = agent.s
        session.live = agent
        monkeypatch.setattr(qwen_direct, "is_slow_brain_qa_intent", lambda *a, **kw: False)
        original = agent._try_codex_slow_brain
        entered = asyncio.Event()

        async def fail_sync(*args, **kwargs):
            entered.set()
            with monkeypatch.context() as patch:
                patch.setattr(agent, "_sync_agent_os_store", Mock(side_effect=fault("private fixture")))
                return await original(*args, **kwargs)

        await agent.start()
        try:
            with monkeypatch.context() as patch:
                patch.setattr(agent, "_try_codex_slow_brain", fail_sync)
                assert agent.submit_text("帮我做一份年度总结 PPT")
                await asyncio.wait_for(entered.wait(), 2)
                await asyncio.wait_for(agent.turn, 2)
            assert agent.turn_store_failed and not agent._worker.done() and not agent._busy
            assert not adapter.turn_texts and not any(m["type"] == "computer.commands" for m in client.messages)
            errors = [m["data"] for m in client.messages if m["type"] == "error"]
            assert len(errors) == 1 and errors[0]["message"] == qwen_direct.TURN_STORE_ERROR
            previous = agent.turn
            assert agent.submit_text("请概括页面上的一句话")
            async with asyncio.timeout(2):
                while agent.turn is previous:
                    await asyncio.sleep(0)
                await agent.turn
            assert len(adapter.turn_texts) == 1 and not agent.turn_store_failed and not agent._worker.done()
        finally:
            await agent.close()
            await session.close()

    asyncio.run(run())


@pytest.mark.parametrize("fault", [OSError, ValueError, sqlite3.OperationalError])
def test_an_engine_failure_is_not_a_local_store_failure(monkeypatch, fault):
    async def run():
        agent, _, _ = _agent(monkeypatch, db_path=":memory:")
        engine = agent.s.slow_brain_engine
        monkeypatch.setattr(engine, "_client_factory", object())
        monkeypatch.setattr(engine, "probe", AsyncMock(side_effect=fault("synthetic")))
        try:
            with pytest.raises(fault):
                await agent._codex_for_turn("做一份演示文稿", authority=agent._capture_authority(), text_input=True)
            assert not agent.turn_store_failed
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


@pytest.mark.parametrize("writer", ["live", "sync", "background"])
def test_incomplete_erasure_is_reported_once_without_poisoning_the_next_session(tmp_path, monkeypatch, writer):
    async def run():
        s, client = _make_session(monkeypatch)
        s.cfg.data_dir = str(tmp_path)
        s.set_memory("合成", enabled=True)
        agent = s.live = qwen_direct.QwenDirectLiveAgent(s, adapter=_StubAdapter([]), idle_disconnect_s=None)
        store = s.agent_os_store
        folder = _seed(store)
        note = folder / "keep.md"
        note.write_bytes(b"kept")
        if writer == "live":
            await agent.start()
        elif writer == "background":
            s.live = None
            await agent.close()
        try:
            await s.receive(json.dumps({"type": "memory.set", "data": {"text": "", "enabled": False, "clear": True}}))
            await agent.context.writes.join()
            await asyncio.gather(*list(s._live_writes))
            errors = [m["data"] for m in client.messages if m["type"] == "error"]
            assert len(errors) == 1 and errors[0]["terminal"] and "清理" in errors[0]["message"]
            assert not (folder / "rules.md").exists() and note.read_bytes() == b"kept"
            await s.receive(json.dumps({"type": "memory.set", "data": {"text": "", "enabled": True}}))
            await agent.context.writes.join()
            assert s.memory_on and not s._pending_fastbrain_purge
            if writer == "background":
                agent = s.live = qwen_direct.QwenDirectLiveAgent(s, adapter=_StubAdapter([]), idle_disconnect_s=None)
            agent._ingest_agent_os_turn("继续", source="text", modality="text")
            assert not s.agent_os_store.get_matter("M-1")
            assert s.agent_os_store.cold_store.path == str(tmp_path / MANAGED_DB_FILENAME)
            assert not s.agent_os_store.cold_store.list_tasks()
            assert len([m for m in client.messages if m["type"] == "error"]) == 1
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("route", ["sync", "background"])
def test_refresh_io_failure_pauses_memory_without_closing_the_stream(tmp_path, monkeypatch, route):
    async def run():
        s, client = _make_session(monkeypatch)
        s.cfg.data_dir = str(tmp_path)
        s.set_memory("", enabled=False)
        agent = s.live = qwen_direct.QwenDirectLiveAgent(s, adapter=_StubAdapter([]), idle_disconnect_s=None)
        if route == "background":
            with closing(ColdMemoryStore(tmp_path / MANAGED_DB_FILENAME)) as original:
                original.upsert_task("old", "旧记录")
        setting = {"text": "", "enabled": True, "clear": route == "background"}
        try:
            with monkeypatch.context() as patch:
                failure = Mock(side_effect=sqlite3.OperationalError("private fixture"))
                patch.setattr(agent, "refresh_user_context", failure)
                await s.receive(json.dumps({"type": "memory.set", "data": setting}))
                await asyncio.gather(*list(s._live_writes))
                assert failure.call_count == 1
            assert not s.memory_on and s.coordinator is None and s.live is agent
            errors = [m["data"] for m in client.messages if m["type"] == "error"]
            assert len(errors) == 1 and "private fixture" not in str(errors)
            await s.receive(json.dumps({"type": "memory.set", "data": {"text": "", "enabled": True}}))
            assert s.memory_on and not agent._memory_suspended
        finally:
            await s.close()

    asyncio.run(run())


def test_all_agents_lose_authority_before_a_sync_purge_can_fail(tmp_path, monkeypatch):
    async def run():
        s, client = _make_session(monkeypatch)
        s.cfg.data_dir = str(tmp_path)
        s.set_memory("合成")
        first = s.live = qwen_direct.QwenDirectLiveAgent(s, adapter=_StubAdapter([]), idle_disconnect_s=None)
        second = s._qwen_text_agent = qwen_direct.QwenDirectLiveAgent(
            s, adapter=_StubAdapter([]), idle_disconnect_s=None, db_path=tmp_path / "isolated.sqlite"
        )
        coord = s.coordinator
        coord.set_current_matter("M")
        calls = []
        original = second.context.store.purge_scope

        def fail(*args, **kwargs):
            calls.append((first._memory_revoked, second._memory_revoked, coord.current_matter_id))
            raise sqlite3.OperationalError("private fixture")

        try:
            second_purge = Mock(wraps=original)
            with monkeypatch.context() as patch:
                patch.setattr(first.context.store, "purge_scope", fail)
                patch.setattr(second.context.store, "purge_scope", second_purge)
                await s.receive(json.dumps({"type": "memory.set", "data": {"text": "", "clear": True}}))
            assert calls == [(True, True, None)]
            assert second_purge.call_count == 1
            assert not s.memory_on and s._pending_fastbrain_purge and s.coordinator is None
            assert len([m for m in client.messages if m["type"] == "error"]) == 1
        finally:
            await s.close()

    asyncio.run(run())


def test_locked_only_export_does_not_block_database_only_reopen(tmp_path, monkeypatch):
    with closing(_open(tmp_path)) as store:
        _seed(store)
        with monkeypatch.context() as patch:
            patch.setattr(store.cold_store.exports, "remove", Mock(side_effect=PermissionError("busy")))
            with pytest.raises(PermissionError):
                store.purge_all()
    with closing(AgentOSStore(db_path=tmp_path / "example.sqlite")) as db_only:
        assert not db_only.get_matter("M-1")
        assert db_only.upsert_matter(matter_id="next", title="其他")
        assert _meta(db_only)["pending_purge_epoch"] != "0"
        db_only.forget_matter("next")
    with closing(_open(tmp_path)) as recovered:
        assert _meta(recovered)["pending_purge_epoch"] == "0"
        assert not list((tmp_path / "views").rglob("rules.md"))


def test_no_active_agent_clears_a_known_legacy_export_once(tmp_path, monkeypatch):
    async def run():
        db = tmp_path / MANAGED_DB_FILENAME
        with closing(AgentOSStore(db_path=db, markdown_dir=tmp_path / "agent_os")) as old:
            folder = _seed(old, legacy=True)
            note = folder.parent / ".DS_Store"
            note.write_bytes(b"browser")
            before = old.privacy_epoch()
        s, client = _make_session(monkeypatch)
        s.cfg.data_dir = str(tmp_path)
        try:
            await s.receive(json.dumps({"type": "memory.set", "data": {"text": "", "clear": True}}))
            await asyncio.gather(*list(s._live_writes))
            assert note.read_bytes() == b"browser" and not list(folder.parent.rglob("*.md"))
            assert not [m for m in client.messages if m["type"] == "error"]
            with closing(AgentOSStore(db_path=db, markdown_dir=tmp_path / "agent_os")) as clean:
                assert clean.privacy_epoch() == before + 1
                assert not clean.cold_store.list_tasks() and not clean.get_matter("M-1")
        finally:
            await s.close()

    asyncio.run(run())


def test_borrowed_managed_store_and_archive_are_purged_in_one_generation(tmp_path, monkeypatch):
    async def run():
        s, _ = _make_session(monkeypatch)
        s.cfg.data_dir = str(tmp_path)
        with closing(ColdMemoryStore(tmp_path / MANAGED_DB_FILENAME)) as disk:
            coord = s.ensure_agent_os(cold_store=disk, start_scheduler=False)
            _seed(coord.store)
            before = coord.store.privacy_epoch()
            try:
                await s.receive(json.dumps({"type": "memory.set", "data": {"text": "", "clear": True}}))
                await asyncio.gather(*list(s._live_writes))
                assert coord.store.privacy_epoch() == before + 1
                assert not disk.list_tasks() and not coord.store.get_matter("M-1")
            finally:
                await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("failure", [sqlite3.OperationalError, OSError, ValueError])
@pytest.mark.parametrize(
    "stage", ["list_artifacts", "resolve_artifact_reference", "list_tasks", "build_slow_brain_view", "upsert_task"]
)
def test_file_preparation_never_calls_an_engine_after_a_local_fault(monkeypatch, stage, failure):
    from freefall.stardive.engines.base import EngineProbeResult

    async def run():
        agent, adapter, client = _agent(monkeypatch, db_path=":memory:")
        s = agent.s
        s.set_memory("", enabled=True)
        s.live = agent
        engine = s.slow_brain_engine
        coord = s.coordinator
        coord.store.upsert_matter(matter_id="m", title="测试")
        coord.set_current_matter("m")
        engine._client_factory = lambda _: None
        engine.start_task = AsyncMock()
        engine.resume_task = AsyncMock()
        s._codex_probe_result = EngineProbeResult("codex", True, True)
        fn = agent._try_codex_slow_brain
        failed = Mock(side_effect=failure("private fixture"))

        async def inject(*args, **kwargs):
            with monkeypatch.context() as patch:
                caller = {"build_slow_brain_view": s.context_views, "resolve_artifact_reference": coord}.get(
                    stage, coord.store
                )
                patch.setattr(caller, stage, failed)
                return await fn(*args, **kwargs)

        try:
            monkeypatch.setattr(agent, "_try_codex_slow_brain", inject)
            await agent._run_utterance(None, "帮我做一份年度总结 PPT", text_input=True)
            assert failed.call_count == 1 and agent.turn_store_failed
            assert not coord.store.list_tasks() and not adapter.turn_texts
            assert not engine.start_task.await_count and not engine.resume_task.await_count
            assert not any(m["type"] == "computer.commands" for m in client.messages)
            errors = [m["data"] for m in client.messages if m["type"] == "error"]
            assert len(errors) == 1 and errors[0]["message"] == qwen_direct.TURN_STORE_ERROR
        finally:
            await s.close()

    asyncio.run(run())


def test_live_probe_io_failure_is_not_a_memory_error_or_a_dead_worker(monkeypatch):
    async def run():
        agent, adapter, client = _agent(monkeypatch, db_path=":memory:")
        s = agent.s
        s.live = agent
        engine = s.slow_brain_engine
        engine._client_factory = lambda _: None
        engine.probe = AsyncMock(side_effect=OSError("private fixture"))
        await agent.start()
        try:
            assert agent.submit_text("帮我做一份年度总结 PPT")
            async with asyncio.timeout(2):
                while not engine.probe.await_count:
                    await asyncio.sleep(0)
                await asyncio.gather(agent.turn, return_exceptions=True)
                while not agent._worker.done() and not any(m["type"] == "error" for m in client.messages):
                    await asyncio.sleep(0)
            assert not agent.turn_store_failed and not agent._worker.done() and not adapter.turn_texts
            errors = [m["data"] for m in client.messages if m["type"] == "error"]
            assert len(errors) == 1 and errors[0]["message"] != qwen_direct.TURN_STORE_ERROR
            assert "private fixture" not in str(errors)
            assert not any(m["type"] == "computer.commands" for m in client.messages)
            previous = agent.turn
            assert agent.submit_text("请概括页面上的一句话")
            async with asyncio.timeout(2):
                while agent.turn is previous:
                    await asyncio.sleep(0)
                await agent.turn
            assert len(adapter.turn_texts) == 1 and not agent._worker.done()
        finally:
            await s.close()

    asyncio.run(run())


def test_retry_after_scoped_export_lock_only_finishes_retired_files(tmp_path, monkeypatch):
    async def run():
        s, client = _make_session(monkeypatch)
        s.cfg.data_dir = str(tmp_path)
        s.set_memory("合成")
        agent = s._qwen_text_agent = qwen_direct.QwenDirectLiveAgent(
            s, adapter=_StubAdapter([]), db_path=tmp_path / "explicit.sqlite", idle_disconnect_s=None
        )
        store = s.agent_os_store
        folder = _seed(store)
        try:
            with monkeypatch.context() as patch:
                patch.setattr(store.cold_store.exports, "remove", Mock(side_effect=PermissionError("private fixture")))
                await s.receive(json.dumps({"type": "memory.set", "data": {"text": "", "clear": True}}))
                assert s._pending_fastbrain_purge and (folder / "rules.md").exists()
            store.cold_store.upsert_task("later", "新会话")
            epoch = store.privacy_epoch()
            await s.receive(json.dumps({"type": "memory.set", "data": {"text": "", "enabled": True}}))
            assert not s._pending_fastbrain_purge and not (folder / "rules.md").exists()
            assert any(row["task_id"] == "later" for row in store.cold_store.list_tasks())
            assert store.privacy_epoch() == epoch
            agent._ingest_agent_os_turn("新任务", source="text", modality="text")
            assert len([m for m in client.messages if m["type"] == "error"]) == 1
        finally:
            await s.close()

    asyncio.run(run())


def test_delayed_manual_edit_cannot_revive_rules_after_erase(tmp_path, monkeypatch):
    from freefall.stardive.agent_os.models import RuleScope

    with closing(_open(tmp_path)) as store:
        folder = _seed(store)
        rules = folder / "rules.md"
        rules.write_text("- [old]: 旧规则\n", encoding="utf-8")
        save = store.upsert_rule

        def erase_and_reuse_id(**kwargs):
            # Retire the old view before applying the already-parsed line.
            folder.parent.rename(tmp_path / "retired")
            store.purge_all()
            store.upsert_matter(matter_id="M-1", title="合成")
            save(scope_kind=RuleScope.MATTER, scope_id="M-1", rule_key="keep", value="新规则")
            return save(**kwargs)

        monkeypatch.setattr(store, "upsert_rule", erase_and_reuse_id)
        assert store.import_edited_matter_rules("M-1") == []
        assert [r.value for r in store.list_rules(scope_id="M-1")] == ["新规则"]
        assert "旧规则" not in rules.read_text(encoding="utf-8")


@pytest.mark.parametrize("changed", ["background.md", "rules.md"])
def test_changed_legacy_view_keeps_only_the_unverified_file(tmp_path, changed):
    with closing(_open(tmp_path)) as store:
        folder = _seed(store, legacy=True)
    (folder / changed).write_bytes(b"private fixture")
    with closing(_open(tmp_path)) as store:
        with pytest.raises(OSError):
            store.purge_all()
    assert (folder / changed).read_bytes() == b"private fixture"
    assert [p.name for p in folder.iterdir()] == [changed]


def test_synchronous_revoke_fault_before_claim_still_erases_the_managed_archive(tmp_path, monkeypatch):
    async def run():
        s, client = _make_session(monkeypatch)
        s.cfg.data_dir = str(tmp_path)
        s.set_memory("合成")
        agent = s._qwen_text_agent = qwen_direct.QwenDirectLiveAgent(
            s, adapter=_StubAdapter([]), idle_disconnect_s=None
        )
        coord = s.coordinator
        _seed(coord.store)
        coord.set_current_matter("M-1")
        try:
            with monkeypatch.context() as patch:
                revoke = Mock(side_effect=sqlite3.OperationalError("private fixture"))
                patch.setattr(agent, "revoke_memory", revoke)
                await s.receive(json.dumps({"type": "memory.set", "data": {"text": "", "clear": True}}))
                await asyncio.gather(*list(s._live_writes))
            assert revoke.call_count == 1 and not s.memory_on
            assert coord.current_matter_id is None and s.coordinator is None
            assert not coord.store.cold_store.list_tasks() and not coord.store.get_matter("M-1")
            assert not agent.context._persistence_enabled and agent._memory_suspended
            assert len([m for m in client.messages if m["type"] == "error"]) == 1
        finally:
            await s.close()

    asyncio.run(run())


def test_writer_never_moves_an_edited_export_and_keeps_the_enabled_session_usable(tmp_path, monkeypatch):
    async def run():
        s, client = _make_session(monkeypatch)
        s.cfg.data_dir = str(tmp_path)
        s.set_memory("合成")
        agent = s.live = qwen_direct.QwenDirectLiveAgent(s, adapter=_StubAdapter([]), idle_disconnect_s=None)
        store = s.agent_os_store
        rules = _seed(store) / "rules.md"
        rules.write_bytes(b"edited")
        await agent.start()
        try:
            await s.receive(json.dumps({"type": "memory.set", "data": {"text": "", "enabled": True, "clear": True}}))
            await agent.context.writes.join()
            assert rules.read_bytes() == b"edited"
            assert not s._pending_fastbrain_purge and s.memory_on
            assert len([m for m in client.messages if m["type"] == "error"]) == 1
            agent._ingest_agent_os_turn("下一轮", source="text", modality="text")
            assert not s.agent_os_store.get_matter("M-1")
        finally:
            await s.close()

    asyncio.run(run())


def test_permission_recovery_retries_original_bytes_without_reclearing_sql(tmp_path, monkeypatch):
    with closing(_open(tmp_path)) as store:
        folder = _seed(store)
        rules = folder / "rules.md"
        with monkeypatch.context() as patch:
            patch.setattr(store.cold_store.exports, "remove", Mock(side_effect=PermissionError("busy")))
            with pytest.raises(PermissionError):
                store.purge_all()
        rules.chmod(0o400)
        rules.chmod(0o600)
        store.cold_store.upsert_task("new", "新任务")
        store.clear_exports()
        assert not rules.exists() and _meta(store)["pending_purge_epoch"] == "0"
        assert [r["task_id"] for r in store.cold_store.list_tasks()] == ["new"]


@pytest.mark.parametrize("step", ["probe", "after_view", "announcement"])
@pytest.mark.parametrize("change", ["switch", "forget", "failure"])
def test_file_handoff_rechecks_store_across_waits(monkeypatch, step, change):
    from freefall.stardive.engines.base import EngineProbeResult

    async def run():
        agent, adapter, client = _agent(monkeypatch, db_path=":memory:")
        s = agent.s
        s.set_memory("", enabled=True)
        s._qwen_text_agent = agent
        coord = s.coordinator
        store = coord.store
        store.upsert_matter(matter_id="m", title="合成")
        coord.set_current_matter("m")
        engine = s.slow_brain_engine
        engine._client_factory = lambda _: None
        engine.start_task = AsyncMock()
        engine.resume_task = AsyncMock()
        old_build = s.context_views.build_slow_brain_view
        old_emit = s.emit
        fired = []

        def transition():
            fired.append(step)
            if change == "switch":
                coord.set_current_matter(None)
            elif change == "forget":
                store.forget_matter("m")
            else:
                monkeypatch.setattr(store, "privacy_epoch", Mock(side_effect=OSError("private-path-marker")))

        async def probe():
            if step == "probe":
                transition()
            return EngineProbeResult("codex", True, True)

        def build(**kwargs):
            view = old_build(**kwargs)
            if step == "after_view":
                transition()
            return view

        async def emit(kind, **kwargs):
            await old_emit(kind, **kwargs)
            if step == "announcement" and kind == "live.transcript" and kwargs.get("role") == "agent" and not fired:
                transition()

        try:
            engine.probe = AsyncMock(side_effect=probe)
            monkeypatch.setattr(s.context_views, "build_slow_brain_view", build)
            monkeypatch.setattr(s, "emit", emit)
            [out] = await asyncio.gather(agent.run_text_once("帮我做一份年度总结 PPT"), return_exceptions=True)
            assert out is None or isinstance(out, asyncio.CancelledError)
            assert fired == [step]
            engine.start_task.assert_not_awaited()
            engine.resume_task.assert_not_awaited()
            assert not adapter.turn_texts and s._active_slow_brain_task is None and not agent._busy
            assert not any(m["type"] == "computer.commands" for m in client.messages)
            assert "private-path-marker" not in repr(client.messages)
            if change == "failure":
                assert [m["data"]["message"] for m in client.messages if m["type"] == "error"] == [
                    qwen_direct.TURN_STORE_ERROR
                ]
            if step != "announcement":
                assert not store.list_tasks()
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("grant", [False, True])
def test_inactive_resume_never_reuses_a_different_run_with_the_same_thread_id(grant):
    from freefall.stardive.agent_os.context_view import ContextViewBuilder
    from freefall.stardive.agent_os.conversation import ConversationCoordinator
    from freefall.stardive.agent_os.models import EngineRunRecord, TaskRecord

    with closing(AgentOSStore()) as store:
        store.upsert_matter(matter_id="M", title="sample")
        views = ContextViewBuilder(ConversationCoordinator(store, conversation_id="test"))
        task = TaskRecord("t", "M", "new", "queued", run_id="next", engine_kind="codex", engine_thread_id="id")
        store.save_engine_run(EngineRunRecord("unrelated", "t", "M", "codex", "id", "completed"))
        store.save_engine_run(EngineRunRecord("last", "t", "M", "codex", "id", "failed"))
        view = views.build_slow_brain_view(
            task=task, raw_utterance="new", intent_hint="", include_history=grant, prior_run_id="last"
        )
        assert not view.authorized_thread_ids
        store.save_engine_run(EngineRunRecord("last", "t", "M", "codex", "id", "completed"))
        view = views.build_slow_brain_view(
            task=task, raw_utterance="new", intent_hint="", include_history=grant, prior_run_id="last"
        )
        assert view.authorized_thread_ids == (("id",) if grant else ())


def _lock_export(monkeypatch, target):
    original = Path.unlink

    def locked(path, *args, **kwargs):
        if path == target:
            raise PermissionError("synthetic lock")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", locked)


@pytest.mark.parametrize("keep_note", [False, True])
def test_forget_follows_only_registered_views_across_title_changes(tmp_path, keep_note):
    from freefall.stardive.agent_os.models import RuleScope
    from freefall.stardive.memory_exports import RetainedExport

    with closing(_open(tmp_path)) as store:
        old = _seed(store)
        store.upsert_rule(scope_kind=RuleScope.MATTER, scope_id="M-1", rule_key="color", value="old-rule")
        other = store.matter_markdown_dir(store.upsert_matter(matter_id="1", title="another-M"))
        sibling = other / "rules.md"
        sibling_body = sibling.read_bytes()
        middle = store.matter_markdown_dir(store.upsert_matter(matter_id="M-1", title="intermediate-title"))
        new = store.matter_markdown_dir(store.upsert_matter(matter_id="M-1", title="private-title"))
        impostor = old.parent / "unregistered-M-1" / "rules.md"
        impostor.parent.mkdir()
        impostor.write_bytes((old / "rules.md").read_bytes())
        note = old / "saved.md"
        if keep_note:
            note.write_bytes(b"independent")
    with closing(_open(tmp_path)) as store:
        if keep_note:
            with pytest.raises(RetainedExport):
                store.forget_matter("M-1")
            assert note.read_bytes() == b"independent"
        else:
            store.forget_matter("M-1")
        assert not store.get_matter("M-1") and not store.list_rules(scope_id="M-1")
        assert not any((d / name).exists() for d in (old, middle, new) for name in ("rules.md", "background.md"))
        assert store.get_matter("1") and sibling.read_bytes() == sibling_body
        assert b"old-rule" in impostor.read_bytes()
        meta = repr(_meta(store))
        assert all(s not in meta for s in ("M-1", "private-title", "intermediate-title", "old-rule", str(tmp_path)))


@pytest.mark.parametrize("retry", ["same", "reopen", "second-store"])
def test_forget_locked_file_retries_only_original_exports(tmp_path, monkeypatch, retry):
    with closing(_open(tmp_path)) as store, ExitStack() as readers:
        old = _seed(store)
        rules = old / "rules.md"
        with monkeypatch.context() as patch:
            _lock_export(patch, rules)
            with pytest.raises(PermissionError, match="synthetic lock"):
                store.forget_matter("M-1")
            assert rules.exists() and not store.get_matter("M-1")
            epoch = store.privacy_epoch()
            new = store.matter_markdown_dir(store.upsert_matter(matter_id="B", title="later")) / "rules.md"
            assert new.exists()
            store.cold_store.upsert_task("new", "new")
            with pytest.raises(PermissionError):
                store.forget_matter("M-1")
            if retry == "second-store":
                # Open while the export is still busy. Once a reopen has
                # finished the deletion a new call is no longer a retry.
                second = readers.enter_context(closing(_open(tmp_path)))
                assert rules.exists() and second.privacy_epoch() == epoch
        if retry == "same":
            store.forget_matter("M-1")
            assert not rules.exists()
        if retry == "second-store":
            assert second.forget_matter("M-1") == epoch
            assert not rules.exists()
        assert store.privacy_epoch() == epoch
    for _ in range(2):
        with closing(_open(tmp_path)) as reopened:
            assert not rules.exists() and new.exists()
            assert reopened.get_matter("B") and not reopened.get_matter("M-1")
            assert reopened.context_epoch() == epoch
            assert {row["task_id"] for row in reopened.cold_store.list_tasks()} == {"old", "new"}


def test_new_forget_after_reopen_recovered_the_export_is_a_new_request(tmp_path, monkeypatch):
    with closing(_open(tmp_path)) as store:
        rules = _seed(store) / "rules.md"
        with monkeypatch.context() as patch:
            _lock_export(patch, rules)
            with pytest.raises(PermissionError):
                store.forget_matter("M-1")
        epoch = store.privacy_epoch()
        later = store.upsert_matter(matter_id="B", title="later")
        other = store.matter_markdown_dir(later) / "rules.md"
        body = other.read_bytes()
        with closing(_open(tmp_path)) as recovered:
            assert not rules.exists() and recovered.privacy_epoch() == epoch
            assert recovered.forget_matter("M-1") == epoch + 1
        assert store.get_matter("B") and other.read_bytes() == body
        assert store.privacy_epoch() == epoch + 1


@pytest.mark.parametrize("variant", ["edited", "duplicate", "folder", "root", "missing-proof", "legacy", "link"])
def test_forget_retains_unverified_or_replaced_files_and_reports_residue(tmp_path, variant):
    from freefall.stardive.memory_exports import UnverifiedExport

    with closing(_open(tmp_path)) as store:
        folder = _seed(store)
        root = folder.parent
        rules = folder / "rules.md"
        original = rules.read_bytes()
        if variant in {"duplicate", "folder", "root", "link"}:
            {"folder": folder, "root": root}.get(variant, rules).rename(tmp_path / "original")
            folder.mkdir(exist_ok=True, parents=True)
            if variant == "link":
                try:
                    rules.symlink_to(tmp_path / "original")
                except OSError:
                    pytest.skip("cannot create links on this host")
            else:
                rules.write_bytes(original)
        elif variant == "missing-proof":
            with store.db:
                store.db.execute("DELETE FROM os_meta WHERE key GLOB 'export_view:*'")
        elif variant == "legacy":
            with store.db:
                for key, value in _meta(store).items():
                    if key.startswith("export_view:"):
                        store.db.execute(
                            "UPDATE os_meta SET value=? WHERE key=?", ("|".join(value.split("|")[:3]), key)
                        )
        else:
            rules.write_text("- [old]: private note\n", encoding="utf-8")
        retained = rules.read_bytes()
        with pytest.raises(UnverifiedExport) as error:
            store.forget_matter("M-1")
        assert not store.get_matter("M-1") and rules.read_bytes() == retained
        assert str(tmp_path) not in str(error.value)
    for _ in range(2):
        with closing(_open(tmp_path)) as reopened:
            assert reopened.upsert_matter(matter_id="M-1", title="合成")
            assert not reopened.import_edited_matter_rules("M-1")
            assert not reopened.list_rules(scope_id="M-1")
            assert rules.read_bytes() == retained


@pytest.mark.parametrize("replace", ["id", "same-bytes", "edited", "directory"])
def test_forget_does_not_transfer_a_pending_deletion_to_successors(tmp_path, monkeypatch, replace):
    from freefall.stardive.agent_os.models import RuleScope
    from freefall.stardive.memory_exports import UnverifiedExport

    with closing(_open(tmp_path)) as store:
        folder = _seed(store)
        rules = folder / "rules.md"
        with monkeypatch.context() as patch:
            _lock_export(patch, rules)
            with pytest.raises(PermissionError):
                store.forget_matter("M-1")
        if replace == "id":
            assert store.upsert_matter(matter_id="M-1", title="合成")
            store.upsert_rule(scope_kind=RuleScope.MATTER, scope_id="M-1", rule_key="color", value="new-rule")
        elif replace == "edited":
            rules.write_bytes(b"- [old]: retained\n")
        else:
            content = rules.read_bytes()
            (folder if replace == "directory" else rules).rename(tmp_path / "moved")
            folder.mkdir(exist_ok=True)
            rules.write_bytes(content)
        identity = rules.stat().st_ino
        retained = rules.read_bytes()
        with pytest.raises(UnverifiedExport):
            store.forget_matter("M-1")
        assert rules.stat().st_ino == identity and rules.read_bytes() == retained
    for _ in range(2):
        with closing(_open(tmp_path)) as reopened:
            assert not reopened.import_edited_matter_rules("M-1")
            if replace == "id":
                assert reopened.get_matter("M-1")
                assert [r.value for r in reopened.list_rules(scope_id="M-1")] == ["new-rule"]
            assert rules.stat().st_ino == identity and rules.read_bytes() == retained


@pytest.mark.parametrize("method", ["clear_exports", "request"])
@pytest.mark.parametrize("swap_root", [False, True])
def test_forget_during_full_export_retry_keeps_original_scope(tmp_path, monkeypatch, method, swap_root):
    from freefall.stardive.context import MemoryClear
    from freefall.stardive.memory_exports import ReplacedExport

    with closing(_open(tmp_path)) as store:
        folder = _seed(store)
        rules = folder / "rules.md"
        request = MemoryClear(store.cold_store, "", False, (), True)
        with monkeypatch.context() as patch:
            _lock_export(patch, rules)
            with pytest.raises(PermissionError):
                request()
        pending = _meta(store)["pending_purge_epoch"]
        assert pending == str(request.committed_epoch)
        store.cold_store.upsert_task("later", "new")
        store.upsert_matter(matter_id="later", title="new")
        store.upsert_matter(matter_id="B", title="other")
        store.forget_matter("B")
        current = store.privacy_epoch()
        assert current > request.committed_epoch and _meta(store)["pending_purge_epoch"] == pending
        assert not store.context_epoch() and rules.is_file()
        if swap_root:
            folder.parent.rename(tmp_path / "original")
            folder.mkdir(parents=True)
            rules.write_bytes(b"replacement")
        retry = store.clear_exports if method == "clear_exports" else request
        for _ in range(2):
            if swap_root:
                with pytest.raises(ReplacedExport):
                    retry()
                assert rules.read_bytes() == b"replacement"
                assert _meta(store)["pending_purge_epoch"] == pending
            else:
                retry()
                assert not rules.exists() and store.context_epoch() == current
                assert _meta(store)["pending_purge_epoch"] == "0"
            assert store.get_matter("later") and not store.get_matter("B")
            assert [r["task_id"] for r in store.cold_store.list_tasks()] == ["later"]
    for _ in range(2):
        with closing(_open(tmp_path)) as reopened:
            assert reopened.get_matter("later") and reopened.context_epoch() == current
            if swap_root:
                assert rules.read_bytes() == b"replacement"


def test_forget_coordinator_drops_binding_even_when_sql_commits_before_file_lock(tmp_path, monkeypatch):
    from freefall.stardive.agent_os.conversation import ConversationCoordinator

    with closing(_open(tmp_path)) as store:
        folder = _seed(store)
        coord = ConversationCoordinator(store)
        coord.set_current_matter("M-1")
        before = coord.execution_epoch
        with monkeypatch.context() as patch:
            _lock_export(patch, folder / "rules.md")
            with pytest.raises(PermissionError):
                coord.forget_matter("M-1")
        assert coord.current_matter_id is None and coord.execution_epoch > before
        coord.set_current_matter("later")
        coord.forget_matter("M-1")
        assert coord.current_matter_id == "later" and not folder.exists()


def test_forget_missing_summary_hash_does_not_leave_a_live_receipt(tmp_path):
    with closing(_open(tmp_path)) as store:
        folder = _seed(store)
        with store.db:
            store.db.execute("UPDATE os_matters SET md_hash=''")
        store.forget_matter("M-1")
        assert not (folder / "rules.md").exists()
        assert not any(key.startswith("export_view:") for key in _meta(store))


def test_forget_must_not_release_unrelated_superseded_clear(tmp_path, monkeypatch):
    from freefall.stardive.context import MemoryClear

    with closing(_open(tmp_path)) as store:
        folder = _seed(store)
        request = MemoryClear(store.cold_store, "", False, (), True)
        with monkeypatch.context() as patch:
            _lock_export(patch, folder / "rules.md")
            with pytest.raises(PermissionError):
                request()
        with store.db:
            store.db.execute("UPDATE os_meta SET value='99' WHERE key='privacy_epoch'")
        with pytest.raises(sqlite3.OperationalError, match="superseded"):
            request()
        assert (folder / "rules.md").exists() and not request.complete


def test_forget_does_not_defer_a_second_deletion_to_an_unverified_file(tmp_path, monkeypatch):
    from freefall.stardive.memory_exports import RetainedExport

    with closing(_open(tmp_path)) as store:
        folder = _seed(store)
        rules = folder / "rules.md"
        with monkeypatch.context() as patch:
            _lock_export(patch, rules)
            with pytest.raises(PermissionError):
                store.forget_matter("M-1")
        rules.write_bytes(b"private note")
        for _ in range(2):
            with pytest.raises(RetainedExport):
                store.forget_matter("M-1")
            assert rules.read_bytes() == b"private note"


def test_forget_sql_rollback_does_not_touch_files_or_schedule_a_future_deletion(tmp_path):
    with closing(_open(tmp_path)) as store:
        folder = _seed(store)
        before = _meta(store)
        rules = (folder / "rules.md").read_bytes()
        with store.db:
            store.db.execute(
                "CREATE TEMP TRIGGER reject_forget AFTER DELETE ON os_matters "
                "BEGIN SELECT RAISE(ABORT, 'synthetic rollback'); END"
            )
        with pytest.raises(sqlite3.IntegrityError, match="synthetic rollback"):
            store.forget_matter("M-1")
        assert _meta(store) == before and store.get_matter("M-1")
    with closing(_open(tmp_path)) as reopened:
        assert _meta(reopened) == before and (folder / "rules.md").read_bytes() == rules


def test_forget_never_claims_another_matter_with_a_colliding_slug(tmp_path):
    with closing(_open(tmp_path)) as store:
        first = store.upsert_matter(matter_id="Z-Y", title="same")
        second = store.upsert_matter(matter_id="Y", title="same-Z")
        folder = store.matter_markdown_dir(first)
        assert folder == store.matter_markdown_dir(second)
        rules = folder / "rules.md"
        original = rules.read_bytes()
        store.forget_matter("Y")
        assert store.get_matter("Z-Y") and rules.read_bytes() == original
        store.forget_matter("Z-Y")
        assert not rules.exists()


def test_forget_locked_retry_cannot_expand_to_later_receipts(tmp_path, monkeypatch):
    from freefall.stardive.memory_exports import RetainedExport, _fingerprint

    with closing(_open(tmp_path)) as store:
        folder = _seed(store)
        rules = folder / "rules.md"
        with monkeypatch.context() as patch:
            _lock_export(patch, rules)
            with pytest.raises(PermissionError):
                store.forget_matter("M-1")
        rules.rename(tmp_path / "old")
        rules.write_bytes(b"later bytes")
        # Emulate another writer updating a receipt after the original SQL deletion.
        with store.db:
            key, value = next((k, v) for k, v in _meta(store).items() if k.startswith("export_view:"))
            receipt = value.split("|")
            receipt[2] = _fingerprint(rules)
            store.db.execute("UPDATE os_meta SET value=? WHERE key=?", ("|".join(receipt), key))
        with pytest.raises(RetainedExport):
            store.forget_matter("M-1")
        assert rules.read_bytes() == b"later bytes"


def test_forget_replacement_never_opens_unrelated_content(tmp_path, monkeypatch):
    from freefall.stardive.memory_exports import RetainedExport

    with closing(_open(tmp_path)) as store:
        rules = _seed(store) / "rules.md"
        rules.rename(tmp_path / "old")
        rules.write_bytes(b"replacement")
        original = Path.open

        def checked(path, *args, **kwargs):
            assert path != rules, "do not read a replacement file"
            return original(path, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "open", checked)
            with pytest.raises(RetainedExport):
                store.forget_matter("M-1")
        assert rules.read_bytes() == b"replacement"


@pytest.mark.parametrize("backing", ["memory", "disk"])
def test_forget_before_first_write_invalidates_late_task_registration(tmp_path, backing):
    from freefall.stardive.agent_os.models import TaskRecord

    with closing(_open(tmp_path) if backing == "disk" else AgentOSStore()) as store:
        before = store.file_task_epoch("not-yet-saved")
        pending = TaskRecord("task", "not-yet-saved", "合成草稿", "running", run_id="old")
        # A provider may be preparing the very first task, with no rows to delete yet.
        after = store.forget_matter("not-yet-saved")
        assert store.upsert_task(pending, expected_privacy_epoch=before) is None
        assert after == before + 1 and store.privacy_epoch() == after
        assert not store.get_task("task") and not store.get_matter("not-yet-saved")
        fresh = TaskRecord("new", "new-matter", "新的合成任务", "running", run_id="current")
        assert store.upsert_task(fresh, expected_privacy_epoch=after) is not None
        assert store.get_task("new").run_id == "current"
