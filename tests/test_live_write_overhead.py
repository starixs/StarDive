"""Work done while the 25-frame producer and the SQLite writer share the interpreter."""

import asyncio
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from freefall.stardive.context import ColdMemoryStore
from test_live_write_latency import _agent


def test_async_notes_advance_their_scope_once_without_python_readbacks(tmp_path, monkeypatch):
    """Count crossings, not elapsed time. The separate wall-clock contract stays unchanged."""
    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "offline-append-work")

    async def run():
        a = _agent(tmp_path)
        await a.start()
        ctx = a.context
        calls = []
        main_thread = threading.get_ident()

        def trace(sql):
            if "state_revisions" in sql:
                calls.append((sql.lstrip().split()[0], threading.get_ident()))

        try:
            await ctx.writes.join()
            before = ctx.state_revision()
            ctx.store.db.set_trace_callback(trace)
            for step in range(25):
                ctx.queue_note(f"synthetic note {step}")
            await ctx.writes.join()
            ctx.store.db.set_trace_callback(None)
            assert not a.stats["write_failures"]
            assert ctx.state_revision() == before + 25
            assert len(ctx.store.read_file(ctx._prefix + "vfs/notes.md").splitlines()) == 25
            assert len(calls) == 25
            assert all(verb == "INSERT" and owner != main_thread for verb, owner in calls)
        finally:
            await a.close()

    asyncio.run(run())


def test_scope_and_global_revision_are_read_from_one_snapshot():
    store = ColdMemoryStore()
    try:
        scope = "workspace/b/"
        store.write_file("workspace/a/vfs/note", "x", scope="workspace/a/")
        store.purge_scope("")
        store.append_note(scope + "vfs/notes.md", "line", scope=scope)
        calls = []
        store.db.set_trace_callback(lambda sql: calls.append(sql.split()[0]))
        assert store.state_revision(scope) == 3
        assert calls == ["SELECT"]
        store.db.set_trace_callback(None)
        assert store.state_revision("workspace/a/") == 2
    finally:
        store.close()


def test_concurrent_workspace_patch_receipts_remain_exact_after_global_clear(tmp_path):
    path = tmp_path / "revision.sqlite"
    stores = [ColdMemoryStore(path, encrypt=True, encryption_key=b"x" * 32) for _ in range(2)]
    prefix = "workspace/paired/"
    try:
        stores[0].upsert_task("seed", "synthetic")
        stores[0].purge_scope("")
        initial = stores[1].state_revision(prefix)
        assert initial == 2
        start = threading.Barrier(2, timeout=10)

        def change(i):
            start.wait()
            receipts = []
            for step in range(12):
                result = stores[i].patch_file(
                    f"{i}-{step}.md", old="", new="value", prefix=prefix, create_if_missing=True
                )
                assert result["ok"] and result["revision"] == 1
                receipts.append(result["state_revision"])
            return receipts

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(change, range(2)))
        assert sorted(results[0] + results[1]) == list(range(initial + 1, initial + 25))
        assert all(s.state_revision(prefix) == initial + 24 for s in stores)
        assert stores[0].state_revision("workspace/other/") == initial
        stale = stores[1].patch_file("1-0.md", prefix=prefix, old="value", new="other", expected_revision=2)
        assert stale["error"] == "revision_mismatch"
        assert stores[0].state_revision(prefix) == initial + 24
    finally:
        for s in stores:
            s.close()


@pytest.mark.parametrize("global_counter", [False, True])
def test_last_integer_revision_rolls_back_instead_of_becoming_a_float(global_counter):
    store = ColdMemoryStore()
    scope = "workspace/counter/"
    try:
        limit = (1 << 63) - 1
        with store.db:
            store.db.execute(
                "INSERT INTO state_revisions VALUES (?, ?)", ("__global__" if global_counter else scope, limit)
            )
        path = scope + "vfs/notes.md"
        with pytest.raises((OverflowError, sqlite3.IntegrityError)):
            store.append_note(path, "must not commit", scope=scope)
        assert store.read_file(path) is None
        assert store.state_revision(scope) == limit
        assert not store.db.in_transaction
    finally:
        store.close()


def test_active_turn_scans_its_full_prompt_once_on_enqueue(monkeypatch):
    from freefall.live.qwen_direct import _LiveContext
    from freefall.stardive import context as memory

    store = ColdMemoryStore()
    ctx = _LiveContext(store=store)
    ctx._proxy_snapshot = ()
    try:
        turn = ctx.start_turn(user_text="步骤 27", frame=None, cursor_norm=(500, 500))
        searches = []
        pattern = memory._SENSITIVE_INTENT_RE

        class Capture:
            def search(self, text):
                searches.append(text)
                return pattern.search(text)

        with monkeypatch.context() as m:
            m.setattr(memory, "_SENSITIVE_INTENT_RE", Capture())
            ctx.queue_turn(turn, "click 11 12", "ok")
        assert searches.count(turn.user_text) == 1
        assert "步骤 27" in searches
    finally:
        store.close()


@pytest.mark.parametrize("sensitive", ["queued", "latest", "goal", "none"])
@pytest.mark.parametrize("live", [True, False])
def test_delayed_turn_still_checks_queued_prompt_latest_prompt_and_goal(sensitive, live):
    from freefall.live.qwen_direct import _LiveContext
    from freefall.stardive.context import ContextManager

    store = ColdMemoryStore()
    ctx = _LiveContext(store=store) if live else ContextManager(store=store)
    if live:
        ctx._proxy_snapshot = ()
    try:
        first = ctx.start_turn(user_text="输入密码" if sensitive == "queued" else "先打开", frame=None)
        ctx.start_turn(user_text="确认PIN" if sensitive == "latest" else "稍后", frame=None)
        # Vary the goal independently from the visible latest prompt.
        ctx._record_goal(3, user_text="verification code" if sensitive == "goal" else "继续")
        if live:
            ctx.queue_turn(first, "type fixture-input", "ok")
        else:
            ctx.finish_turn(first, "type fixture-input", "ok")
        assert ("fixture-input" in first.assistant_text) == (sensitive == "none")
    finally:
        store.close()
