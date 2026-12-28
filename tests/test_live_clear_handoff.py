"""A retiring voice or text writer can outlive the handover drain timeout."""

import asyncio
import json
import threading

import pytest

from test_lane_c_readonly_and_memory import _new_hosted_agent
from test_live_store_revocation import _seed
from test_live_write_latency import _agent


@pytest.mark.parametrize("target", ["live", "_qwen_text_agent"])
@pytest.mark.parametrize("overlap", ["retiring", "both", "twice"])
def test_one_clear_behind_retiring_writes_before_new_authorization(tmp_path, monkeypatch, target, overlap):
    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        first = _agent(tmp_path)
        await _seed(first)
        session = first.s
        loop = asyncio.get_running_loop()
        entered = [asyncio.Event(), asyncio.Event()]
        release = [threading.Event(), threading.Event()]
        prior_finished = threading.Event()
        deletes = []

        def hold(agent, k):
            def late():
                loop.call_soon_threadsafe(entered[k].set)
                assert release[k].wait(10)
                ctx = agent.context
                ctx.store.append_note(ctx._prefix + "vfs/notes.md", "late", scope=ctx._prefix)
                if k == 0:
                    prior_finished.set()

            agent.context._enqueue_write(None, late)

        current = None
        try:
            async with asyncio.timeout(6):
                hold(first, 0)
                await entered[0].wait()
                session.live = None
                session._track_retiring_live(first)
                await first.stop_stream(session._live_writes)
                current = _new_hosted_agent(session)
                setattr(session, target, current)
                await current.start()
                assert first._managed_disk_db and current._managed_disk_db
                ctx = current.context
                purge = ctx.store.purge_scope

                def checked_delete(*args, **kwargs):
                    assert prior_finished.is_set()
                    deletes.append(True)
                    return purge(*args, **kwargs)

                monkeypatch.setattr(ctx.store, "purge_scope", checked_delete)
                if overlap == "both":
                    hold(current, 1)
                    await entered[1].wait()

                message = json.dumps({"type": "memory.set", "data": {"text": "", "clear": True}})
                await session.receive(message)
                assert not ctx._persistence_enabled and not first.context._persistence_enabled
                assert ctx.store._managed_clear_marker.is_file()
                release[1].set()
                if overlap == "twice":
                    session.set_memory("interrupted")
                    ctx.queue_note("interrupted")
                    await session.receive(message)
                session.set_memory("allowed")
                ctx.queue_goal("replacement", "active")
                ctx.queue_note("new note")
                assert await ctx.recall(1) is None
                release[0].set()
                await first.close()
                await ctx.writes.join()
                assert not first.stats["write_failures"] and not current.stats["write_failures"]
                assert deletes == [True]
                assert not session._pending_fastbrain_purge and not ctx.store._managed_clear_marker.exists()
        finally:
            for gate in release:
                gate.set()
            await first.close()
            if current is not None:
                await current.close()
        after = _agent(tmp_path)
        try:
            ctx = after.context
            assert ctx.active_primary_goal_text == "replacement"
            notes = ctx.store.read_file(ctx._prefix + "vfs/notes.md")
            assert notes and len(notes.splitlines()) == 1 and "new note" in notes
            assert not ctx.store.list_history()
            assert not ctx.store.table_counts()["history_blobs"]
        finally:
            await after.close()

    asyncio.run(run())


@pytest.mark.parametrize("current_active", [False, True])
def test_multiple_retiring_writers_share_one_clear_without_waiting_on_each_other(tmp_path, monkeypatch, current_active):
    from freefall.stardive.context import ColdMemoryStore

    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        first = _agent(tmp_path)
        await _seed(first)
        session = first.s
        loop = asyncio.get_running_loop()
        retirees = []
        release = [threading.Event() for _ in range(3)]
        finished = [threading.Event() for _ in release]
        calls = []
        delete = ColdMemoryStore.purge_scope

        def checked_delete(store, *args, **kwargs):
            assert all(event.is_set() for event in finished)
            calls.append(1)
            return delete(store, *args, **kwargs)

        monkeypatch.setattr(ColdMemoryStore, "purge_scope", checked_delete)

        async def retire(agent, k):
            entered = asyncio.Event()

            def older():
                loop.call_soon_threadsafe(entered.set)
                assert release[k].wait(12)
                agent.context.store.append_note("vfs/notes.md", "previous")
                finished[k].set()

            retirees.append(agent)
            agent.context._enqueue_write(None, older)
            await entered.wait()
            session.live = None
            session._track_retiring_live(agent)
            await agent.stop_stream(session._live_writes)

        current = None
        try:
            async with asyncio.timeout(8):
                await retire(first, 0)
                for k in (1, 2):
                    other = session.live = _new_hosted_agent(session)
                    await other.start()
                    await retire(other, k)
                if current_active:
                    current = session.live = _new_hosted_agent(session)
                    await current.start()
                message = json.dumps({"type": "memory.set", "data": {"text": "", "clear": True}})
                await session.receive(message)
                await session.receive(message)
                assert all(not a.context._persistence_enabled for a in retirees)
                if current:
                    session.set_memory("enabled again")
                    current.context.queue_note("latest")
                for k in (1, 0, 2):
                    release[k].set()
                await asyncio.gather(*(a.close() for a in retirees))
                if current:
                    await current.context.writes.join()
                    assert not current.stats["write_failures"]
                assert all(not a.stats["write_failures"] for a in retirees)
                assert calls == [1]
                assert not list(tmp_path.glob(".*.clear-*"))
        finally:
            for gate in release:
                gate.set()
            await asyncio.gather(*(a.close() for a in retirees))
            if current is not None:
                await current.close()
        recovered = _agent(tmp_path)
        try:
            ctx = recovered.context
            assert not ctx.store.read_file("vfs/notes.md")
            if current_active:
                assert "latest" in ctx.store.read_file(ctx._prefix + "vfs/notes.md")
            else:
                assert not ctx.hydrated and not any(ctx.store.table_counts().values())
        finally:
            await recovered.close()

    asyncio.run(run())
