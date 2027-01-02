"""Regression tests for cross-client memory.set protocol, corrupt DB recovery, and revocation races."""

from __future__ import annotations

import asyncio

import pytest

from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import Session
from freefall.stardive.adapters import qwen_realtime
from freefall.stardive.context import ColdMemoryStore
from freefall.stardive.memory_policy import MANAGED_DB_FILENAME, upgrade_context_to_managed_disk


class _FakeWS:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, raw) -> None:
        if isinstance(raw, str):
            self.sent.append(raw)


@pytest.mark.parametrize("writer", ["live", "text", "retiring"])
def test_explicit_clear_retires_legacy_files_without_a_second_current_purge(tmp_path, writer):
    async def run():
        s = Session(Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), _FakeWS())
        s.owner = True
        s.set_memory("", enabled=True)
        legacy = [tmp_path / f"fastbrain-memory.sqlite{suffix}" for suffix in ("", "-wal", "-shm")]
        for path in legacy:
            path.write_bytes(b"old")

        class Writer:
            _managed_disk_db = True
            _writer_closing_store = False
            revoked = 0

            def revoke_memory(self):
                self.revoked += 1

        agent = Writer()
        if writer == "retiring":
            s._retiring_live_agents.add(agent)
        elif writer == "live":
            s.live = agent
        else:
            s._qwen_text_agent = agent
        try:
            # The writer still owns the purge of its own store.
            s._pending_fastbrain_purge = True
            generation = s._fastbrain_purge_gen
            s.set_memory("", enabled=True, clear=True)
            await asyncio.gather(*list(s._live_writes))
            assert agent.revoked == 1
            assert s._pending_fastbrain_purge and s._fastbrain_purge_gen == generation
            assert not any(path.exists() for path in legacy)
        finally:
            s.live = s._qwen_text_agent = None
            s._retiring_live_agents.discard(agent)
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("busy", ["", "-wal", "-shm"])
def test_legacy_clear_retries_only_on_an_explicit_clear(tmp_path, monkeypatch, busy):
    from pathlib import Path

    s = Session(Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), _FakeWS())
    s.owner = True
    files = {suffix: tmp_path / f"fastbrain-memory.sqlite{suffix}" for suffix in ("", "-wal", "-shm")}
    for path in files.values():
        path.write_bytes(b"old")
    unlink = Path.unlink

    def temporarily_busy(path, *args, **kwargs):
        if path == files[busy]:
            raise PermissionError("busy")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "unlink", temporarily_busy)
        s.set_memory("", enabled=True, clear=True)
    assert files[busy].exists()
    if not busy:
        assert all(path.exists() for path in files.values())
    else:
        s.set_memory("", enabled=False)
        assert files[busy].exists()
    s.set_memory("", enabled=True)
    assert files[busy].exists()
    s.set_memory("", enabled=True, clear=True)
    assert not any(path.exists() for path in files.values())


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm"])
def test_legacy_stat_error_does_not_prevent_current_clear(tmp_path, monkeypatch, suffix):
    from pathlib import Path

    s = Session(Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), _FakeWS())
    s.owner = True
    s.set_memory("", enabled=True)
    current = tmp_path / MANAGED_DB_FILENAME
    previous = tmp_path / f"fastbrain-memory.sqlite{suffix}"
    previous.write_bytes(b"old")
    store = ColdMemoryStore(current, encrypt=False)
    store.upsert_task("scope/voice_goal", "current", "active")
    store.close()
    stat = Path.stat

    def unavailable(path, *args, **kwargs):
        if path == previous:
            raise PermissionError("metadata unavailable")
        return stat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", unavailable)
        s.set_memory("", enabled=False, clear=True)
    assert not s.memory_on
    assert previous.read_bytes() == b"old"
    check = ColdMemoryStore(current, encrypt=False)
    try:
        assert not check.list_tasks(prefix="scope/")
    finally:
        check.close()

    s.set_memory("", enabled=False, clear=True)
    assert not previous.exists()


def test_closing_session_does_not_remove_pre_rename_files(tmp_path):
    from freefall.stardive.memory_policy import resolve_managed_memory_policy

    old = tmp_path / "fastbrain-memory.sqlite"
    old.write_bytes(b"previous")
    cfg = Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path))
    s = Session(cfg, _FakeWS())
    s.owner = True
    s.set_memory("", enabled=True)
    asyncio.run(s.close())
    assert old.read_bytes() == b"previous"
    restarted = Session(cfg, _FakeWS())
    restarted.owner = True
    restarted.set_memory("", enabled=True)
    assert resolve_managed_memory_policy(restarted).db_path == tmp_path / MANAGED_DB_FILENAME
    asyncio.run(restarted.close())


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm"])
def test_legacy_only_clear_leaves_new_store_available_after_reenable(tmp_path, suffix):
    from freefall.stardive.memory_policy import resolve_managed_memory_policy

    async def run():
        s = Session(Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), _FakeWS())
        s.owner = True
        old = tmp_path / f"fastbrain-memory.sqlite{suffix}"
        old.write_bytes(b"legacy")
        current = tmp_path / MANAGED_DB_FILENAME
        try:
            generation = s._fastbrain_purge_gen
            s.set_memory("", enabled=False, clear=True)
            # Re-enable before the background cleanup can run.
            s.set_memory("after clear", enabled=True)
            assert not s._pending_fastbrain_purge and not s._fastbrain_purge_active
            assert s._fastbrain_purge_gen == generation
            assert resolve_managed_memory_policy(s).db_path == current
            current.write_bytes(b"new task")
            await asyncio.gather(*list(s._live_writes))
            assert not old.exists()
            assert current.read_bytes() == b"new task"
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("suffix", ["", "-wal"])
def test_blocked_legacy_cleanup_cannot_delay_or_repeat_the_current_purge(tmp_path, monkeypatch, suffix):
    import threading
    from pathlib import Path

    from freefall.stardive import context, memory_policy

    async def run():
        s = Session(Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), _FakeWS())
        s.owner = True
        current = tmp_path / MANAGED_DB_FILENAME
        previous = tmp_path / f"fastbrain-memory.sqlite{suffix}"
        current.write_bytes(b"before")
        previous.write_bytes(b"old")
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()
        purges = []

        class Store:
            def __init__(self, path, **kwargs):
                assert path == current

            def purge_scope(self, prefix, **kwargs):
                purges.append(prefix)
                current.write_bytes(b"")

            def _checkpoint_and_vacuum(self, **kwargs):
                pass

            def close(self):
                pass

        unlink = Path.unlink

        def delayed(path, *args, **kwargs):
            if path == previous:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(3)
            return unlink(path, *args, **kwargs)

        monkeypatch.setattr(context, "ColdMemoryStore", Store)
        monkeypatch.setattr(Path, "unlink", delayed)
        s.set_memory("", enabled=False, clear=True)
        pending = list(s._live_writes)
        waiting = asyncio.create_task(entered.wait())
        try:
            await asyncio.wait([waiting, *pending], timeout=2, return_when=asyncio.FIRST_COMPLETED)
            assert entered.is_set()
            s.set_memory("after clear", enabled=True)
            selected = memory_policy.resolve_managed_memory_policy(s).db_path
            state = s._pending_fastbrain_purge, s._fastbrain_purge_active
            # A reopened session can commit while the old file is busy.
            current.write_bytes(b"new task")
        finally:
            release.set()
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
            await asyncio.gather(*pending)
            await s.close()
        assert current.read_bytes() == b"new task" and purges == [""]
        assert selected == current and state == (False, False)
        assert not previous.exists()

    asyncio.run(run())


def test_memory_set_enabled_empty_preserves_disk_and_clear_wipes(tmp_path):
    """memory.set(text='', enabled=True) must keep managed SQLite intact; clear=True wipes all 4 tables."""
    ws = _FakeWS()
    s = Session(Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), ws)
    s.owner = True
    db_path = tmp_path / MANAGED_DB_FILENAME

    store = ColdMemoryStore(db_path, encrypt=True, encryption_key=b"K" * 32)
    store.upsert_task("scope/voice_goal", "keep me alive", "active")
    store.close()

    # macOS connects with memoryEnabled=True and empty memory.json -> must NOT wipe SQLite!
    s.set_memory("", enabled=True)
    assert s.memory_on is True
    chk = ColdMemoryStore(db_path, encrypt=True, encryption_key=b"K" * 32)
    assert len(chk.list_tasks(prefix="scope/")) == 1
    chk.close()

    # Explicit clear=True with enabled=True -> wipes all 4 tables while keeping memory_on=True.
    s.set_memory("", enabled=True, clear=True)
    assert s.memory_on is True
    chk2 = ColdMemoryStore(db_path, encrypt=True, encryption_key=b"K" * 32)
    assert len(chk2.list_tasks(prefix="scope/")) == 0
    chk2.close()

    # Turning memory off (enabled=False) disables memory_on.
    s.set_memory("", enabled=False)
    assert s.memory_on is False


def test_corrupt_managed_fastbrain_db_recovers_on_start_and_purge(tmp_path):
    """Corrupt stardive-memory.sqlite must self-heal on startup, upgrade, and clear."""
    ws = _FakeWS()
    s = Session(Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), ws)
    s.owner = True
    s.set_memory("偏好：简洁回复", enabled=True)
    db_path = tmp_path / MANAGED_DB_FILENAME
    db_path.write_bytes(b"NOT A VALID SQLITE FILE CORRUPT GARBAGE" * 16)

    # 1. Startup on corrupt managed DB quarantines and recreates cleanly instead of raising DatabaseError.
    adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
    agent = QwenDirectLiveAgent(s, adapter=adapter)
    assert agent._managed_disk_db is True
    assert agent.context.store.path == str(db_path)
    agent.context.store.close()

    # 2. Corrupt DB again -> _purge_managed_fastbrain_db unlinks cleanly without raising.
    db_path.write_bytes(b"CORRUPT AGAIN" * 32)
    s._purge_managed_fastbrain_db()
    assert not db_path.exists()
    assert s._pending_fastbrain_purge is False

    # 3. Corrupt DB during mid-session :memory: -> disk upgrade recovers cleanly and rebases _header_step.
    s.set_memory("", enabled=False)
    agent2 = QwenDirectLiveAgent(s, adapter=qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4))
    agent2.context._header_step = 3
    agent2.context.record_user_intent("打开设置", source="text", persist=False)
    db_path.write_bytes(b"CORRUPT UPGRADE" * 32)
    old_store, _ = upgrade_context_to_managed_disk(agent2.context, disk_path=db_path, scope_key="scope/")
    old_store.close()
    assert agent2.context.store.path == str(db_path)
    agent2.context.store.close()


def test_mid_turn_disk_upgrade_preserves_turn_writes_and_revoke_blocks_duplex_recovery(tmp_path):
    """Upgrading :memory: -> disk mid-turn must not trigger false revoked_mid_turn; revoke_memory blocks recovery."""

    async def run():
        ws = _FakeWS()
        s = Session(Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), ws)
        s.owner = True
        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        agent = QwenDirectLiveAgent(s, adapter=adapter)
        assert agent.context.store.path == ":memory:"
        revoke_gen_before = agent.context.revoke_generation
        rev_before = agent.context.generation

        # Simulate mid-turn memory enablement (:memory: -> managed disk).
        s.set_memory("记住我的偏好", enabled=True)
        agent.refresh_user_context()
        assert agent._managed_disk_db is True
        assert agent.context.generation > rev_before
        assert agent.context.revoke_generation == revoke_gen_before

        # Revoke memory: _revoke_rev increments and duplex.reset(preserve_goal=False) keeps recovery disabled.
        adapter._recovery_allowed = True
        agent.revoke_memory()
        assert agent.context.revoke_generation > revoke_gen_before
        assert agent._memory_revoked is True
        assert adapter._recovery_allowed is False
        if agent.duplex:
            await asyncio.gather(*agent.duplex.cleanup, return_exceptions=True)
        assert adapter._recovery_allowed is False
        await agent.close()

    asyncio.run(run())


def test_session_close_awaits_qwen_text_agent_write_worker(tmp_path):
    """Session.close() must await _qwen_text_agent._write_worker even when added during teardown."""

    async def run():
        ws = _FakeWS()
        s = Session(Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), ws)
        s.owner = True
        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:")
        await agent.start()
        s._qwen_text_agent = agent
        worker = agent._write_worker
        assert worker is not None and not worker.done()
        await s.close()
        assert worker.done()

    asyncio.run(run())


def test_stardive_managed_db_filename_avoids_stale_key_mac_lockout(tmp_path, monkeypatch):
    """Upgrading to the StarDive key must open stardive-memory.sqlite cleanly even if an older key-sealed DB exists."""
    from contextlib import closing
    from freefall.stardive.context import ColdMemoryStore, ContextManager, workspace_scope_key

    # Pre-existing DB sealed under a previous release's key.
    stale_db = tmp_path / "fastbrain-memory.sqlite"
    with closing(ColdMemoryStore(stale_db, encrypt=True, encryption_key=b"OLD-KEY-32BYTES-1234567890123456")) as old_st:
        old_ctx = ContextManager(store=old_st, scope_key=workspace_scope_key(str(tmp_path)))
        old_ctx.record_user_intent("历史旧任务")

    # Upgraded runtime uses the new StarDive key and managed DB filename.
    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "new-stardive-key-32bytes-abcdefg")
    ws = _FakeWS()
    s = Session(Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), ws)
    s.owner = True
    s.set_memory("偏好：简洁回复", enabled=True)

    adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
    agent = QwenDirectLiveAgent(s, adapter=adapter)
    try:
        assert MANAGED_DB_FILENAME == "stardive-memory.sqlite"
        assert agent.context.store.path == str(tmp_path / "stardive-memory.sqlite")
        assert agent.context._hydration_error == ""
        assert agent.context._persistence_enabled is True
    finally:
        agent.context.store.close()

    # Clear memory must purge stardive-memory.sqlite AND remove any leftover pre-rename DB file.
    s._purge_managed_fastbrain_db()
    assert not stale_db.exists()
