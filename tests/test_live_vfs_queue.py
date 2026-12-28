"""Ordering, failure and revocation while a live memory queue is busy."""

import asyncio
import threading
from contextlib import asynccontextmanager

import pytest

from test_live_write_latency import _agent


@pytest.fixture(autouse=True)
def synthetic_key(monkeypatch):
    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "offline-vfs-ordering-fixture")


@asynccontextmanager
async def live(tmp_path):
    agent = _agent(tmp_path)
    await agent.start()
    try:
        async with asyncio.timeout(6):
            yield agent
    finally:
        await agent.close()


def blocker():
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def hold():
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(8)

    return hold, entered, release


def test_read_observes_its_fifo_position_and_uses_the_private_writer(tmp_path):
    async def run():
        async with live(tmp_path) as agent:
            ctx = agent.context
            hold, entered, release = blocker()
            workers = []

            def pause():
                workers.append(threading.current_thread())
                hold()

            def read():
                workers.append(threading.current_thread())
                return ctx.vfs_read("notes.md")

            try:
                before = agent.stats["async_writes_completed"]
                ctx.queue_note("first-item")
                ctx._enqueue_write(None, pause)
                await entered.wait()
                req = asyncio.create_task(agent._run_vfs_op(read, is_write=False, generation=ctx.generation))
                await asyncio.sleep(0)
                ctx.queue_note("later-item")
            finally:
                release.set()
            result = await req
            await ctx.writes.join()
            assert result["ok"] and "first-item" in result["content"]
            assert "later-item" not in result["content"]
            assert "later-item" in ctx.store.read_file(ctx._prefix + "vfs/notes.md")
            assert len(workers) == 2 and workers[0] is workers[1] is not threading.current_thread()
            assert agent.stats["async_writes_completed"] - before == 3
            assert not agent.stats["write_failures"]

    asyncio.run(run())


@pytest.mark.parametrize("explicit_generation", [False, True])
def test_completed_read_is_discarded_after_revoke_even_if_reenabled(tmp_path, explicit_generation):
    async def run():
        async with live(tmp_path) as agent:
            ctx = agent.context
            hold, entered, release = blocker()
            ctx.queue_note("old-workspace")
            await ctx.writes.join()

            def read():
                result = ctx.vfs_read("notes.md")
                assert "old-workspace" in result["content"]
                hold()
                return result

            rev = ctx.generation if explicit_generation else None
            task = asyncio.create_task(agent._run_vfs_op(read, is_write=False, generation=rev))
            try:
                await entered.wait()
                ctx.revoke_all(writer_active=True, disable_disk=True)
                ctx.enable_persistence()
            finally:
                release.set()
            result = await task
            await ctx.writes.join()
            assert result == {"ok": False, "error": "memory_disabled"}
            assert not ctx._pending_vfs_futures
            assert ctx.store.read_file(ctx._prefix + "vfs/notes.md") is None

    asyncio.run(run())


@pytest.mark.parametrize("is_write", [False, True])
def test_pending_clear_prevents_vfs_operations(tmp_path, is_write):
    async def run():
        async with live(tmp_path) as agent:
            ctx = agent.context
            seen = []

            def op():
                seen.append(True)
                return ({"ok": True}, None) if is_write else {"ok": True}

            ctx._purge_on_exit_prefix = ""
            try:
                assert await agent._run_vfs_op(op, is_write=is_write, generation=ctx.generation) == {
                    "ok": False,
                    "error": "memory_disabled",
                }
                assert not seen
            finally:
                ctx._purge_on_exit_prefix = None

    asyncio.run(run())


@pytest.mark.parametrize("is_write", [False, True])
def test_vfs_worker_error_settles_request_without_stranding_the_queue(tmp_path, is_write):
    async def run():
        async with live(tmp_path) as agent:
            ctx = agent.context
            loop = asyncio.get_running_loop()
            attempted = asyncio.Event()

            def fail():
                loop.call_soon_threadsafe(attempted.set)
                raise OSError("temporary storage unavailable")

            task = asyncio.create_task(agent._run_vfs_op(fail, is_write=is_write, generation=ctx.generation))
            try:
                await attempted.wait()
                await ctx.writes.join()
                if is_write:
                    assert all(f.done() for f in ctx._pending_vfs_futures)
                assert await task == {"ok": False, "error": "store_error"}
                ctx.queue_note("recovered")
                await ctx.writes.join()
                assert "recovered" in ctx.store.read_file(ctx._prefix + "vfs/notes.md")
                assert not ctx._pending_vfs_futures
                assert agent.stats["write_failures"] == int(is_write)
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_notes_patch_keeps_every_fitting_note_from_a_25_frame_backlog(tmp_path):
    async def run():
        async with live(tmp_path) as agent:
            ctx = agent.context
            hold, entered, release = blocker()
            path = ctx._prefix + "vfs/notes.md"

            def patch_notes():
                result = ctx.store.patch_file(
                    "notes.md", old="", new="anchor", prefix=ctx._prefix, create_if_missing=True
                )
                hold()
                return result, ctx.store.read_file(path)

            try:
                task = asyncio.create_task(agent._run_vfs_op(patch_notes, is_write=True, generation=ctx.generation))
                await entered.wait()
                for i in range(25):
                    ctx.queue_note(f"later-{i:02d}")
            finally:
                release.set()
            assert (await task)["ok"]
            await ctx.writes.join()
            persisted = ctx.store.read_file(path)
            assert len(persisted.splitlines()) == 26 and len(persisted) < 1200
            assert ctx._live_notes.strip() == persisted
            assert ctx.state_revision() == 26

    asyncio.run(run())


def test_cancel_after_db_change_still_updates_live_notes(tmp_path):
    async def run():
        async with live(tmp_path) as agent:
            ctx = agent.context
            hold, entered, release = blocker()
            path = ctx._prefix + "vfs/notes.md"

            def patch_notes():
                result = ctx.store.patch_file(
                    "notes.md", old="", new="committed", prefix=ctx._prefix, create_if_missing=True
                )
                hold()
                return result, ctx.store.read_file(path)

            try:
                task = asyncio.create_task(agent._run_vfs_op(patch_notes, is_write=True, generation=None))
                await entered.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                ctx.queue_note("queued-after-cancel")
            finally:
                release.set()
            await ctx.writes.join()
            assert ctx._live_notes.strip() == ctx.store.read_file(path)
            assert "committed" in ctx._live_notes and "queued-after-cancel" in ctx._live_notes
            assert not ctx._pending_vfs_futures and not ctx._pending_edits

    asyncio.run(run())


def test_cancelled_read_in_front_of_a_write_does_not_run(tmp_path):
    async def run():
        async with live(tmp_path) as agent:
            ctx = agent.context
            hold, entered, release = blocker()
            attempts = []

            def read():
                attempts.append(True)
                return {"ok": True}

            ctx._enqueue_write(None, hold)
            try:
                await entered.wait()
                requesting = asyncio.create_task(agent._run_vfs_op(read, is_write=False, generation=None))
                await asyncio.sleep(0)
                assert len(ctx._pending_vfs_futures) == 1
                requesting.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await requesting
                ctx.queue_note("after-cancel")
            finally:
                release.set()
            await ctx.writes.join()
            assert attempts == []
            assert "after-cancel" in ctx.store.read_file(ctx._prefix + "vfs/notes.md")
            assert not agent.stats["write_failures"] and not ctx._pending_vfs_futures

    asyncio.run(run())


def test_vfs_read_is_not_stuck_behind_shared_pool_saturation(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    async def run():
        async with live(tmp_path) as agent:
            loop = asyncio.get_running_loop()
            loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
            hold, entered, release = blocker()
            busy = loop.run_in_executor(None, hold)
            try:
                await entered.wait()
                agent.context.queue_note("durable")
                result = await agent._run_vfs_op(
                    lambda: agent.context.vfs_read("notes.md"), is_write=False, generation=None
                )
                assert result["ok"] and "durable" in result["content"]
                assert not busy.done()
            finally:
                release.set()
                await busy

    asyncio.run(run())


def test_overlapping_notes_patches_keep_only_their_own_later_notes(tmp_path):
    async def run():
        async with live(tmp_path) as agent:
            ctx = agent.context
            hold, entered, release = blocker()
            path = ctx._prefix + "vfs/notes.md"

            def patch(old, new):
                result = ctx.store.patch_file("notes.md", old=old, new=new, prefix=ctx._prefix, create_if_missing=True)
                return result, ctx.store.read_file(path)

            ctx._enqueue_write(None, hold)
            try:
                await entered.wait()
                first = asyncio.create_task(
                    agent._run_vfs_op(lambda: patch("", "alpha"), is_write=True, generation=None)
                )
                await asyncio.sleep(0)
                ctx.queue_note("one")
                second = asyncio.create_task(
                    agent._run_vfs_op(lambda: patch("alpha", "beta"), is_write=True, generation=None)
                )
                await asyncio.sleep(0)
                ctx.queue_note("two")
            finally:
                release.set()
            assert (await first)["ok"] and (await second)["ok"]
            await ctx.writes.join()
            assert ctx._live_notes.strip() == ctx.store.read_file(path)
            assert ctx._live_notes.strip().splitlines() == ["beta", "[step 0] one", "[step 0] two"]
            assert not ctx._pending_edits and not ctx._pending_vfs_futures

    asyncio.run(run())


@pytest.mark.parametrize("memory_only", [True, False])
def test_live_vfs_does_not_block_the_loop_on_system_proxy_discovery(tmp_path, monkeypatch, memory_only):
    import urllib.request

    from freefall.config import Config
    from freefall.server.session import Session
    from freefall.stardive.dsl import parse_dsl_line
    from test_lane_c_readonly_and_memory import _frame, _new_hosted_agent, _RecordingWS

    main = threading.get_ident()
    calls = []
    password = "offline-proxy-password"

    def discover():
        calls.append(threading.get_ident())
        return {"https": f"http://example:{password}@localhost"}

    async def run():
        nonlocal password
        ws = _RecordingWS()
        session = ws.session = Session(Config(data_dir=str(tmp_path), stt="none"), ws)
        session.owner, session.platform = True, "macos"
        if not memory_only:
            session.memory = "offline"
        agent = session.live = _new_hosted_agent(session)
        monkeypatch.setattr(urllib.request, "getproxies", discover)
        await agent.start()
        ctx = agent.context
        frame = _frame()
        try:
            assert (ctx.store.path == ":memory:") is memory_only
            # A query must notice a rotation after session creation.
            password = "rotated-proxy-password"
            calls.clear()
            for action in [
                'vfs_patch {"path":"readme.md","old":"","new":"needle rotated-proxy-password","create":true}',
                "vfs_read readme.md",
                'vfs_search "needle"',
                "vfs_list",
            ]:
                receipt, _ = await agent._dispatch_dsl(parse_dsl_line(action), frame, frame.t)
                assert not receipt.startswith("vfs_error"), receipt
                assert password not in agent._last_vfs_hint
            assert password not in ctx.store.read_file(ctx._prefix + "vfs/readme.md")
            assert main not in calls
            assert 1 <= len(calls) <= 4
            if memory_only:
                assert ctx._disk_executor is None
        finally:
            await agent.close()

    asyncio.run(run())


def test_search_uses_one_fresh_proxy_snapshot_per_operation(monkeypatch):
    import urllib.request

    from freefall.stardive.context import ColdMemoryStore

    calls = []
    password = "fixture-first-value"

    def settings():
        calls.append(True)
        return {"http": f"http://test:{password}@localhost"}

    monkeypatch.setattr(urllib.request, "getproxies", settings)
    store = ColdMemoryStore()
    try:
        for index in range(25):
            store.write_file(f"vfs/row-{index}.md", "needle fixture-first-value fixture-second-value", redact=False)
        for password in ("fixture-first-value", "fixture-second-value"):
            calls.clear()
            result = store.search_files("needle", max_matches=20)
            assert len(result["matches"]) == 20
            assert result["truncated"] and password not in str(result)
            assert len(calls) == 1
    finally:
        store.close()


def test_credential_rotation_does_not_expose_existing_file_names(monkeypatch):
    from freefall.stardive.context import ColdMemoryStore

    store = ColdMemoryStore()
    try:
        for name in ("ordinary", "rotated-value"):
            store.write_file(f"vfs/{name}.md", "needle")
        monkeypatch.setenv("TEMPORARY_ROOM_TOKEN", "rotated-value")
        assert [v["path"] for v in store.list_vfs_paths()] == ["vfs/ordinary.md"]
        results = store.search_files("needle")
        assert [v["path"] for v in results["matches"]] == ["vfs/ordinary.md"]
        assert store.read_vfs_file("rotated-value.md")["error"] == "invalid_path"
        monkeypatch.delenv("TEMPORARY_ROOM_TOKEN")
        assert len(store.list_vfs_paths()) == 2
    finally:
        store.close()


def test_memory_upgrade_during_proxy_discovery_cannot_patch_the_new_store(tmp_path, monkeypatch):
    import urllib.request

    from freefall.config import Config
    from freefall.server.session import Session
    from freefall.stardive.memory_policy import MANAGED_DB_FILENAME, upgrade_context_to_managed_disk
    from test_lane_c_readonly_and_memory import _new_hosted_agent, _RecordingWS

    async def run():
        ws = _RecordingWS()
        session = ws.session = Session(Config(data_dir=str(tmp_path), stt="none"), ws)
        session.owner, session.platform = True, "macos"
        agent = session.live = _new_hosted_agent(session)
        await agent.start()
        ctx = agent.context
        assert ctx.store.path == ":memory:"
        hold, entered, release = blocker()

        def discover():
            hold()
            return {}

        calls = []

        def stale():
            calls.append(True)
            return {"ok": True}, None

        try:
            monkeypatch.setattr(urllib.request, "getproxies", discover)
            pending = asyncio.create_task(agent._run_vfs_op(stale, is_write=True, generation=None))
            async with asyncio.timeout(4):
                await entered.wait()
                old_store, _ = upgrade_context_to_managed_disk(
                    ctx, disk_path=tmp_path / MANAGED_DB_FILENAME, scope_key="workspace/new/"
                )
                assert ctx.store is not old_store
                old_store.close()
                release.set()
                assert await pending == {"ok": False, "error": "memory_disabled"}
                await ctx.writes.join()
                assert not calls and not ctx._pending_edits
                assert ctx.state_revision() == 0
        finally:
            release.set()
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("method", ["list", "read", "search"])
def test_ram_read_processing_yields_to_input_and_discards_retired_store(tmp_path, method):
    from freefall.config import Config
    from freefall.server.session import Session
    from test_lane_c_readonly_and_memory import _new_hosted_agent, _RecordingWS

    async def run():
        ws = _RecordingWS()
        session = ws.session = Session(Config(data_dir=str(tmp_path), stt="none"), ws)
        session.owner, session.platform = True, "macos"
        agent = session.live = _new_hosted_agent(session)
        await agent.start()
        ctx = agent.context
        assert ctx.store.path == ":memory:"
        ctx.store.write_file(ctx._prefix + "vfs/ready.md", "needle")
        hold, entered, release = blocker()
        main = threading.current_thread()
        loop = asyncio.get_running_loop()
        seen = []

        def fetch():
            if method == "read":
                info = ctx.vfs_read("ready.md")
            elif method == "list":
                info = ctx.vfs_list()
            else:
                info = ctx.vfs_search("needle")
            assert info["ok"]
            seen.append(threading.current_thread())
            if seen[-1] is main:
                loop.call_soon(entered.set)
            else:
                hold()
            return info

        task = asyncio.create_task(agent._run_vfs_op(fetch, is_write=False, generation=None))
        try:
            async with asyncio.timeout(5):
                await entered.wait()
                assert len(seen) == 1 and seen[0] is not main
                assert not task.done()
                ctx.revoke_all(writer_active=True, disable_disk=True)
                ctx.enable_persistence()
                release.set()
                assert await task == {"ok": False, "error": "memory_disabled"}
                await ctx.writes.join()
                assert ctx._disk_executor is None
                assert not ctx._pending_vfs_futures
                assert not agent.stats["write_failures"]
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("disposition", ["cancelled", "conflict", "unchanged", "committed"])
def test_completion_counter_matches_durable_edits_only(tmp_path, disposition):
    async def run():
        async with live(tmp_path) as agent:
            ctx = agent.context
            before = agent.stats["async_writes_completed"]
            hold, entered, release = blocker()
            ctx._enqueue_write(None, hold)
            path = "audit.md"
            ctx.store.write_file(ctx._prefix + "vfs/" + path, "value")
            initial = ctx.state_revision()

            def patch_file():
                info = ctx.store.patch_file(
                    path,
                    prefix=ctx._prefix,
                    old="value",
                    new="value" if disposition == "unchanged" else "edited",
                    expected_revision=2 if disposition == "conflict" else 1,
                )
                return info, None

            try:
                await entered.wait()
                task = asyncio.create_task(agent._run_vfs_op(patch_file, is_write=True, generation=None))
                await asyncio.sleep(0)
                if disposition == "cancelled":
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
            finally:
                release.set()
            if disposition != "cancelled":
                edit = await task
                if disposition == "conflict":
                    assert edit["error"] == "revision_mismatch"
                elif disposition == "unchanged":
                    assert edit["ok"] and edit["unchanged"]
                else:
                    assert edit["ok"] and edit["revision"] == 2
            await ctx.writes.join()
            applied = int(disposition == "committed")
            assert ctx.state_revision() - initial == applied
            # Include the one non-VFS marker ahead of this operation.
            assert agent.stats["async_writes_completed"] - before == 1 + applied
            assert not agent.stats["write_failures"]
            assert not ctx._pending_edits

    asyncio.run(run())


@pytest.mark.parametrize("cause", ["capture", "scope", "interruption"])
@pytest.mark.parametrize("write", [False, True])
def test_vfs_backlog_cannot_outlive_turn_authority(tmp_path, monkeypatch, cause, write):
    from freefall.stardive.dsl import parse_dsl_line
    from test_lane_c_readonly_and_memory import _frame

    async def run():
        async with live(tmp_path) as agent:
            ctx = agent.context
            path = ctx._prefix + "vfs/ready.md"
            ctx.store.write_file(path, "older-workspace")
            hold, entered, release = blocker()
            frame = _frame()
            if write:
                command = parse_dsl_line(
                    'vfs_patch {"path":"ready.md","old":"older-workspace","new":"retired-action","expected_revision":1}'
                )
                ctx._enqueue_write(None, hold)
                await entered.wait()
            else:
                original = ctx.vfs_read

                def read(*args, **kwargs):
                    value = original(*args, **kwargs)
                    hold()
                    return value

                monkeypatch.setattr(ctx, "vfs_read", read)
                command = parse_dsl_line("vfs_read ready.md")
            assert command is not None
            auth = agent._capture_authority()
            queued = asyncio.create_task(
                agent._dispatch_dsl(command, frame, frame.t, authority=auth, generation=ctx.generation)
            )
            try:
                if write:
                    await asyncio.sleep(0)
                    assert not queued.done() and ctx._pending_vfs_futures
                else:
                    await entered.wait()
                if cause == "capture":
                    agent.s._frame_generation += 1
                elif cause == "scope":
                    agent.s.target_app = "different workspace"
                else:
                    agent.cancel_tools()
                    # A new turn can have resumed while the old result was in flight.
                    agent._cancel_event.clear()
                agent._last_vfs_hint = "new turn"
            finally:
                release.set()
            result = await queued
            await ctx.writes.join()
            assert ctx.store.read_file(path) == "older-workspace"
            assert agent._last_vfs_hint == "new turn"
            assert result[1] in ("cancelled", "authority_blocked")
            assert not ctx._pending_edits and not ctx._pending_vfs_futures
            assert not agent.stats["write_failures"]

    asyncio.run(run())


@pytest.mark.parametrize("exists", [True, False])
def test_turn_is_rechecked_after_patch_preparation_before_sql(tmp_path, monkeypatch, exists):
    from freefall.stardive.dsl import parse_dsl_line
    from test_lane_c_readonly_and_memory import _frame

    async def run():
        async with live(tmp_path) as agent:
            ctx = agent.context
            path = ctx._prefix + "vfs/final.md"
            if exists:
                ctx.store.write_file(path, "before")
            version = ctx.state_revision()
            writes = agent.stats["async_writes_completed"]
            hold, entered, release = blocker()
            seal = ctx.store._seal_text

            def prepared(value):
                output = seal(value)
                if value == "late":
                    hold()
                return output

            monkeypatch.setattr(ctx.store, "_seal_text", prepared)
            change = (
                'vfs_patch {"path":"final.md","old":"before","new":"late","expected_revision":1}'
                if exists
                else 'vfs_patch {"path":"final.md","old":"","new":"late","create":true}'
            )
            frame = _frame()
            task = asyncio.create_task(
                agent._dispatch_dsl(
                    parse_dsl_line(change),
                    frame,
                    frame.t,
                    authority=agent._capture_authority(),
                    generation=ctx.generation,
                )
            )
            try:
                await entered.wait()
                agent.cancel_tools()
                agent._cancel_event.clear()
            finally:
                release.set()
            _, control = await task
            await ctx.writes.join()
            assert control == "cancelled"
            assert ctx.store.read_file(path) == ("before" if exists else None)
            assert ctx.state_revision() == version
            assert agent.stats["async_writes_completed"] == writes
            assert not ctx._pending_edits and not agent.stats["write_failures"]

    asyncio.run(run())


def test_revoked_patch_does_not_remove_an_expired_record_or_bump_scope():
    from contextlib import closing
    from freefall.stardive.context import ColdMemoryStore

    with closing(ColdMemoryStore(ttl_seconds=1)) as store:
        prefix = "workspace/offline/"
        key = prefix + "vfs/notes.md"
        store.write_file(key, "expired", scope=prefix)
        before = store.read_file_with_ts(key)
        version = store.state_revision(prefix)
        result = store.patch_file(
            "notes.md",
            old="",
            new="late",
            create_if_missing=True,
            prefix=prefix,
            now=before[1] + 2,
            can_apply=lambda: False,
        )
        assert result == {"ok": False, "error": "cancelled"}
        assert store.read_file_with_ts(key) == before
        assert store.state_revision(prefix) == version


def test_committed_patch_survives_interruption_without_publishing_the_old_hint(tmp_path, monkeypatch):
    from freefall.stardive.dsl import parse_dsl_line
    from test_lane_c_readonly_and_memory import _frame

    async def run():
        async with live(tmp_path) as agent:
            ctx = agent.context
            old = ctx.store.patch_file
            hold, entered, release = blocker()

            def after_commit(*args, **kw):
                result = old(*args, **kw)
                assert result["ok"]
                hold()
                return result

            monkeypatch.setattr(ctx.store, "patch_file", after_commit)
            frame = _frame()
            cmd = parse_dsl_line('vfs_patch {"path":"notes.md","old":"","new":"applied","create":true}')
            task = asyncio.create_task(agent._dispatch_dsl(cmd, frame, frame.t, authority=agent._capture_authority()))
            try:
                await entered.wait()
                agent.cancel_tools()
                agent._cancel_event.clear()
                agent._last_vfs_hint = "next"
            finally:
                release.set()
            assert (await task)[1] == "cancelled"
            await ctx.writes.join()
            assert agent._last_vfs_hint == "next"
            assert ctx._live_notes.strip() == "applied"
            assert ctx.store.read_file(ctx._prefix + "vfs/notes.md") == "applied"
            assert ctx.state_revision() == 1
            assert not agent.stats["write_failures"]

    asyncio.run(run())


def test_inflight_ram_reader_finishes_before_retirement_across_upgrade_and_clear(tmp_path):
    from freefall.config import Config
    from freefall.server.session import Session
    from test_lane_c_readonly_and_memory import _new_hosted_agent, _RecordingWS

    async def run():
        ws = _RecordingWS()
        session = ws.session = Session(Config(data_dir=str(tmp_path), stt="none"), ws)
        session.owner, session.platform = True, "macos"
        agent = session.live = _new_hosted_agent(session)
        await agent.start()
        ctx = agent.context
        ram = ctx.store
        assert ram.path == ":memory:"
        path = ctx._prefix + "vfs/ready.md"
        ram.write_file(path, "retired text")
        hold, entered, release = blocker()
        finished = []

        def read():
            hold()
            finished.append(ram.read_file(path))
            return {"ok": True, "content": finished[-1]}

        task = asyncio.create_task(agent._run_vfs_op(read, is_write=False, generation=None))
        try:
            async with asyncio.timeout(6):
                await entered.wait()
                session.set_memory("enabled")
                assert ram is not ctx.store
                session.set_memory("", enabled=False, clear=True)
                assert await task == {"ok": False, "error": "memory_disabled"}
                assert not finished
                release.set()
                await ctx.writes.join()
                assert finished == ["retired text"]
                assert not ctx.store.read_file(ctx._prefix + "vfs/ready.md")
                assert not agent.stats["write_failures"]
        finally:
            release.set()
            await agent.close()

    asyncio.run(run())
