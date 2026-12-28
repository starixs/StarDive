"""The wire operation must establish a recoverable boundary before returning."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import threading

import pytest

from freefall.stardive.context import ColdMemoryStore
from test_live_store_revocation import _seed
from test_live_write_latency import _agent


@pytest.mark.parametrize("active", [True, False])
def test_clear_message_returns_after_marker_or_commit_before_maintenance(tmp_path, monkeypatch, active):
    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        agent = _agent(tmp_path)
        session = agent.s
        await _seed(agent)
        disk = agent.context.store
        path = Path(disk.path)
        marker = disk._managed_clear_marker
        assert marker and not marker.exists()
        if not active:
            await agent.close()
            session.live = None
        loop = asyncio.get_running_loop()
        caller = threading.get_ident()
        entered = asyncio.Event()
        release = threading.Event()
        phase = "purge_scope" if active else "_checkpoint_and_vacuum"
        original = getattr(ColdMemoryStore, phase)

        def pause(store, *args, **kwargs):
            assert threading.get_ident() != caller
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(8)
            return original(store, *args, **kwargs)

        monkeypatch.setattr(ColdMemoryStore, phase, pause)
        try:
            async with asyncio.timeout(5):
                await session.receive(json.dumps({"type": "memory.set", "data": {"text": "", "clear": True}}))
                assert not session.memory_on
                # The test could terminate the process here. No yield to the
                # background writer may be needed to protect a later restart.
                if active:
                    assert marker.is_file()
                else:
                    with closing(ColdMemoryStore(path, encryption_key=disk._enc_key)) as reader:
                        assert not any(reader.table_counts().values())
                await entered.wait()
                await session.receive(json.dumps({"type": "client.state", "data": {"pointer": {"x": 2, "y": 3}}}))
                assert session.state["pointer"]["x"] == 2
        finally:
            release.set()
            if active:
                await agent.close()
            await asyncio.gather(*list(session._live_writes))
        assert not marker.exists()
        fresh = _agent(tmp_path)
        try:
            assert not fresh.context.hydrated
            assert not any(fresh.context.store.table_counts().values())
        finally:
            await fresh.close()

    asyncio.run(run())


def test_failed_recording_does_not_confirm_a_clear(tmp_path, monkeypatch):
    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "offline-write-probe")
    from freefall.stardive import memory_policy

    async def run():
        agent = _agent(tmp_path)
        await _seed(agent)
        ctx = agent.context

        def fail(*_):
            raise OSError("synthetic unavailable marker")

        try:
            with monkeypatch.context() as patch:
                patch.setattr(memory_policy, "_clear_marker", fail)
                async with asyncio.timeout(5):
                    with pytest.raises(OSError, match="could not be recorded"):
                        await agent.s.receive(json.dumps({"type": "memory.set", "data": {"text": ""}}))
                    await ctx.writes.join()
                assert agent.s._pending_fastbrain_purge
                assert not ctx._persistence_enabled and await ctx.recall(1) is None
        finally:
            await agent.close()
        assert not any(_counts(tmp_path).values())

    asyncio.run(run())


def _counts(tmp_path):
    with closing(ColdMemoryStore(tmp_path / "stardive-memory.sqlite")) as db:
        return db.table_counts()


def test_cancelled_caller_does_not_cancel_persistence_of_revocation(tmp_path, monkeypatch):
    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        agent = _agent(tmp_path)
        await _seed(agent)
        ctx = agent.context
        loop = asyncio.get_running_loop()
        began = asyncio.Event()
        release = threading.Event()
        submit = ctx._submit_disk

        def stop_before_marker(fn):
            def paused():
                loop.call_soon_threadsafe(began.set)
                assert release.wait(8)
                return fn()

            return submit(paused)

        monkeypatch.setattr(ctx, "_submit_disk", stop_before_marker)
        try:
            async with asyncio.timeout(5):
                request = asyncio.create_task(agent.s.receive(json.dumps({"type": "memory.set", "data": {"text": ""}})))
                await began.wait()
                assert not request.done() and not agent.s.memory_on
                assert await ctx.recall(1) is None
                request.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request
                release.set()
                await ctx.writes.join()
                assert not agent.stats["write_failures"]
                assert not any(ctx.store.table_counts().values())
        finally:
            release.set()
            await agent.close()

    asyncio.run(run())


def test_stale_record_notification_cannot_release_a_second_clear(tmp_path, monkeypatch):
    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "offline-write-probe")
    from freefall.live import qwen_direct

    async def run():
        agent = _agent(tmp_path)
        await _seed(agent)
        original = qwen_direct.clear_managed_workspace
        loop = asyncio.get_running_loop()
        entered = [asyncio.Event(), asyncio.Event()]
        release = [threading.Event(), threading.Event()]
        calls = []

        def paused(*args, **kwargs):
            i = len(calls)
            calls.append(i)
            loop.call_soon_threadsafe(entered[i].set)
            assert release[i].wait(8)
            original(*args, **kwargs)

        monkeypatch.setattr(qwen_direct, "clear_managed_workspace", paused)
        message = json.dumps({"type": "memory.set", "data": {"text": "", "clear": True}})
        try:
            async with asyncio.timeout(5):
                first = asyncio.create_task(agent.s.receive(message))
                await entered[0].wait()
                second = asyncio.create_task(agent.s.receive(message))
                with pytest.raises(OSError, match="could not be recorded"):
                    await first
                release[0].set()
                await entered[1].wait()
                assert not second.done()
                release[1].set()
                await second
                await agent.context.writes.join()
                assert calls == [0, 1]
                assert not any(agent.context.store.table_counts().values())
        finally:
            for event in release:
                event.set()
            await agent.close()

    asyncio.run(run())


def test_unstarted_managed_writer_cannot_report_success_when_marker_creation_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "offline-write-probe")
    from freefall.stardive import memory_policy

    async def run():
        agent = _agent(tmp_path)
        agent.context.store.write_file("vfs/notes.md", "kept until cleanup")

        def fail(*_):
            raise OSError("synthetic unavailable marker")

        try:
            with monkeypatch.context() as patch:
                patch.setattr(memory_policy, "_clear_marker", fail)
                with pytest.raises(OSError, match="could not be recorded"):
                    await agent.s.receive(json.dumps({"type": "memory.set", "data": {"text": "", "clear": True}}))
            assert agent.s._pending_fastbrain_purge
            assert not agent.s.memory_on
        finally:
            await agent.close()

    asyncio.run(run())


def test_prior_marker_cannot_make_retry_skip_a_new_failed_clear(tmp_path, monkeypatch):
    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "offline-write-probe")
    from freefall.stardive import memory_policy

    async def run():
        agent = _agent(tmp_path)
        await _seed(agent)
        ctx = agent.context
        try:
            agent.s.set_memory("")
            await ctx.writes.join()
            agent.s.set_memory("second workspace")
            ctx.queue_note("remove on second clear")
            await ctx.writes.join()
            path = ctx._prefix + "vfs/notes.md"
            assert ctx.store.read_file(path)

            def fail(*_):
                raise OSError("synthetic failure before the new marker")

            with monkeypatch.context() as patch:
                patch.setattr(memory_policy, "_clear_marker", fail)
                agent.s.set_memory("")
                await ctx.writes.join()
            assert agent.s._pending_fastbrain_purge
            agent.s.set_memory("third workspace")
            ctx.queue_note("permitted")
            await ctx.writes.join()
            saved = ctx.store.read_file(path)
            assert "permitted" in saved
            assert "remove on second clear" not in saved
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "interleave", ["single", "supersede", "submission_failure", "reservation_failure", "shared_busy"]
)
def test_revoke_records_intent_while_an_older_write_still_owns_sqlite(tmp_path, monkeypatch, interleave):
    """Hub receives sequentially. Do not strand the next control behind disk I/O."""
    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        agent = _agent(tmp_path)
        await _seed(agent)
        ctx = agent.context
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        original = ctx.store.append_note

        def hold_shared_worker():
            loop.call_soon_threadsafe(shared_entered.set)
            assert release.wait(10)

        shared_entered = asyncio.Event()
        shared = None

        def paused(*args, **kwargs):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(10)
            return original(*args, **kwargs)

        monkeypatch.setattr(ctx.store, "append_note", paused)
        try:
            async with asyncio.timeout(5):
                if interleave == "shared_busy":
                    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
                    shared = loop.run_in_executor(None, hold_shared_worker)
                    await shared_entered.wait()
                ctx.queue_note("queued before withdrawal")
                await entered.wait()
                message = json.dumps({"type": "memory.set", "data": {"text": ""}})
                if interleave == "reservation_failure":
                    from freefall.live import qwen_direct

                    def refuse_marker(_store):
                        raise OSError("synthetic marker failure")

                    monkeypatch.setattr(qwen_direct, "reserve_managed_clear", refuse_marker)
                    with pytest.raises(OSError, match="could not be recorded"):
                        await agent.s.receive(message)
                    release.set()
                    await ctx.writes.join()
                    assert agent.s._pending_fastbrain_purge and ctx._reserved_clear is None
                    assert not ctx._persistence_enabled
                    return
                await agent.s.receive(message)
                if interleave == "supersede":
                    agent.s.set_memory("temporary")
                    ctx.queue_note("discard this too")
                    await agent.s.receive(message)
                assert not agent.s.memory_on and ctx.store._managed_clear_marker.is_file()
                await agent.s.receive(json.dumps({"type": "client.state", "data": {"held": ["x"]}}))
                assert agent.s.state["held"] == ["x"]
                assert not release.is_set()
                other = _agent(tmp_path)
                try:
                    assert other.context.store.path == ":memory:" and not other.context.hydrated
                finally:
                    await other.close()
                if interleave == "submission_failure":
                    submit = ctx._submit_disk

                    def refuse_once(_):
                        monkeypatch.setattr(ctx, "_submit_disk", submit)
                        raise RuntimeError("synthetic executor refusal")

                    monkeypatch.setattr(ctx, "_submit_disk", refuse_once)
                release.set()
                await ctx.writes.join()
                assert ctx._reserved_clear is None
                if interleave == "submission_failure":
                    assert agent.s._pending_fastbrain_purge
                    # Retry on the same connection must be able to lock the marker.
                    agent.s.set_memory("new authorization")
                    await ctx.writes.join()
                    assert not agent.s._pending_fastbrain_purge
                assert not any(ctx.store.table_counts().values())
                assert not ctx.store._managed_clear_marker.exists()
        finally:
            release.set()
            if shared is not None:
                await shared
            await agent.close()

    asyncio.run(run())


def test_cancelled_writer_keeps_marker_locked_until_the_last_sqlite_call_returns(tmp_path, monkeypatch):
    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        agent = _agent(tmp_path)
        await _seed(agent)
        ctx = agent.context
        loop = asyncio.get_running_loop()
        entered, closing = asyncio.Event(), asyncio.Event()
        release = threading.Event()
        close = ctx.close_after_writes

        def in_flight():
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(10)
            ctx.store.append_note(ctx._prefix + "vfs/notes.md", "last unconfirmed write", scope=ctx._prefix)

        async def retiring():
            closing.set()
            await close()

        monkeypatch.setattr(ctx, "close_after_writes", retiring)
        try:
            async with asyncio.timeout(5):
                ctx._enqueue_write(None, in_flight)
                await entered.wait()
                await agent.s.receive(json.dumps({"type": "memory.set", "data": {"text": ""}}))
                agent._write_worker.cancel()
                await closing.wait()
                other = _agent(tmp_path)
                try:
                    assert other.context.store.path == ":memory:"
                    assert not other.context.hydrated
                finally:
                    await other.close()
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await agent.close()
        recovered = _agent(tmp_path)
        try:
            assert recovered.context.store.path != ":memory:"
            assert not recovered.context.hydrated
            assert not any(recovered.context.store.table_counts().values())
        finally:
            await recovered.close()

    asyncio.run(run())
