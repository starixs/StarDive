"""Offline Codex event ownership, artifact selection and atomic publication."""

from __future__ import annotations

import asyncio
import shutil
import sqlite3
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from freefall.stardive.agent_os import store as stores
from freefall.stardive.agent_os.conversation import ConversationCoordinator
from freefall.stardive.agent_os.store import AgentOSStore
from freefall.stardive.engines.delivery import delivery_result
from test_deliverable_outcomes import DECLARATION, GOAL, OUTLINE, _end, _item, _Rpc, _start, _text_agent


@pytest.fixture
def coord(tmp_path):
    store = AgentOSStore(db_path=tmp_path / "test.sqlite", markdown_dir=tmp_path / "views")
    try:
        store.upsert_matter(matter_id="M1", title="季度")
        yield ConversationCoordinator(store)
    finally:
        store.close()


def _command(**overrides):
    return _item(**({"type": "commandExecution", "status": "completed", "exitCode": 0} | overrides))


def _change(*names):
    return _item(type="fileChange", changes=[{"path": name} for name in names], status="completed")


def _foreign(event, turn):
    return {**event, "params": {**event["params"], "turnId": turn}}


@pytest.mark.parametrize(
    "goal,files,events,expected",
    [
        (GOAL, ["deck.pptx", "raw.txt"], [_command()], ["deck.pptx"]),
        ("生成季度 Excel", ["data.xlsx"], [_command()], ["data.xlsx"]),
        ("生成季度 PDF", ["report.pdf"], [_command()], ["report.pdf"]),
        ("制作两份季度 PPT", ["A.pptx", "B.pptx"], [_command()], ["A.pptx", "B.pptx"]),
        ("制作两份季度 PPT", ["A.pptx"], [_command()], []),
        (GOAL, ["A.pptx", "B.pptx"], [_command()], []),
        (GOAL, [".temp.pptx", "~$lock.pptx", "tmp/deck.pptx"], [_command()], []),
        (GOAL, ["A.pptx"], [_command(status="failed")], []),
        (GOAL, ["A.pptx"], [_item(type="fileChange", path="A.pptx", run_id="other")], []),
        (GOAL, ["A.pptx"], [_item(type="fileChange", changes=[{"path": "A.pptx", "kind": {"type": "delete"}}])], []),
        (GOAL, ["A.pptx"], [_item(type="commandExecution", status="completed", exitCode=0, error="failed")], []),
        ("生成季度报告文件，不要 PDF", ["A.pdf"], [_item(type="artifactDelivered", path="A.pdf")], []),
        (GOAL, ["A.pptx"], [_command(exitCode=1)], []),
        (GOAL, ["A.pptx"], [_command(exitCode=False)], []),
        (GOAL, ["A.pptx"], [_foreign(_command(), "old")], []),
        (GOAL, ["A.pptx"], [_foreign(_command(), None)], []),
        (GOAL, ["A.pptx"], [_item(type="agentMessage", text="已生成 A.pptx")], []),
        (GOAL, ["A.pptx"], [_change("helper.py"), _command()], ["A.pptx"]),
        (GOAL, ["A.pptx", "config.yaml"], [_change("config.yaml"), _command()], ["A.pptx"]),
        (GOAL, ["deck.pptx"], [_change("helper.py"), _item(**DECLARATION)], ["deck.pptx"]),
        (GOAL, ["deck.pptx", "build.py"], [_change("deck.pptx", "build.py")], ["deck.pptx"]),
        (GOAL, ["deck.pptx"], [_command(), _item(type="artifactDelivered", path="missing.py")], []),
        (GOAL, ["deck.pptx"], [_command(), _change("missing.pptx")], []),
        (GOAL, ["deck.pptx"], [_command(), _item(**DECLARATION, content_hash="0" * 64), _item(**DECLARATION)], []),
        ("生成 deck.pptx", ["other.pptx"], [_command()], []),
        ("生成季度 PPT 和 PDF", ["deck.pptx"], [_command()], []),
        ("生成季度 PPT 和 PDF", ["deck.pptx", "X.pdf"], [_command(), _item(**DECLARATION)], ["X.pdf", "deck.pptx"]),
        ("做季度 PPT，不要 PDF", ["deck.pptx"], [_item(**DECLARATION)], ["deck.pptx"]),
        ("做季度 PPT，不要再生成 PDF", ["deck.pptx"], [_command()], ["deck.pptx"]),
        ("做季度 PPT，基于 Excel 中的数据", ["deck.pptx"], [_command()], ["deck.pptx"]),
        ("基于 Excel 做季度 PPT", ["deck.pptx"], [_command()], ["deck.pptx"]),
        ("做 PPT，基于 Excel，同时生成 PDF", ["deck.pptx"], [_command()], []),
        (
            "制作季度 PPT，并编写脚本",
            ["deck.pptx", "run.py"],
            [_change("run.py"), _item(**DECLARATION)],
            ["deck.pptx", "run.py"],
        ),
        ("制作季度 PPT 和 run.py", ["deck.pptx", "run.py"], [_command()], ["deck.pptx", "run.py"]),
    ],
)
def test_only_unambiguous_outputs_are_deliverable(coord, tmp_path, goal, files, events, expected):
    (tmp_path / "tmp").mkdir()
    rpc = _Rpc([*events, _end(status="completed")], files=files)
    _, _, call = _start(coord, rpc, tmp_path, goal)
    result = asyncio.run(call)
    assert sorted(Path(a.location).name for a in result.artifacts) == expected
    assert sorted(Path(a.location).name for a in coord.store.list_artifacts()) == expected
    assert result.status == ("completed" if expected else "unknown")
    assert rpc.requests.count("turn/start") == 1


@pytest.mark.parametrize(
    "stray",
    [
        {"method": "thread/status/changed", "params": {"turnId": None}},
        {"method": "thread/status/changed", "params": {"threadId": "other"}},
        _foreign(_item(type="agentMessage", text="上一轮", phase="final_answer"), "old"),
        _foreign(_item(type="artifactDelivered", path="old.pptx"), "old"),
        _end(status="completed", id="old"),
        _end(status="failed", id="old"),
    ],
)
def test_unrelated_notifications_do_not_end_an_owned_turn(coord, tmp_path, stray):
    rpc = _Rpc([stray, _item(**DECLARATION), _item(type="agentMessage", text="本轮"), _end(status="completed")])
    _, _, call = _start(coord, rpc, tmp_path)
    result = asyncio.run(call)
    assert result.status == "completed" and result.final_text == "本轮"
    assert rpc.requests == ["thread/start", "turn/start"]


@pytest.mark.parametrize("missing", [True, False])
def test_unowned_declaration_and_approval_are_never_accepted(coord, tmp_path, missing):
    def unowned(event):
        event["params"].pop("turnId", None)
        if not missing:
            event["params"]["turnId"] = None
        return event

    rpc = _Rpc([unowned(_item(**DECLARATION)), _end(status="completed")])
    _, _, call = _start(coord, rpc, tmp_path)
    assert asyncio.run(call).status == "unknown"
    assert not coord.store.list_artifacts()

    approval = unowned({"id": 1, "method": "item/fileChange/requestApproval", "params": {}})
    rpc = _Rpc([approval, _item(**DECLARATION), _end(status="completed")])
    rpc.reply = AsyncMock()
    fresh = ConversationCoordinator(AgentOSStore())
    try:
        _, _, call = _start(fresh, rpc, tmp_path)
        assert asyncio.run(call).status == "denied"
        rpc.reply.assert_awaited_once_with(approval, {"decision": "decline"})
        assert not fresh.store.list_artifacts()
    finally:
        fresh.store.close()


@pytest.mark.parametrize(
    "messages,files,expected,status",
    [
        ([("final_answer", "正文"), (None, "其他")], ["deck.pptx"], "正文", "completed"),
        ([(None, "先前"), (None, "最后"), ("commentary", "进度")], ["deck.pptx"], "最后", "completed"),
        ([("commentary", OUTLINE), ("analysis", OUTLINE)], [], "", "unknown"),
        ([(None, OUTLINE)], [], OUTLINE, "incomplete"),
        ([(None, "文件已交付")], [], "", "unknown"),
    ],
)
def test_only_final_or_last_completed_unphased_text(coord, tmp_path, messages, files, expected, status):
    events = [_item(type="agentMessage", text=text, phase=phase) for phase, text in messages]
    rpc = _Rpc([_command(), *events, _end(status="completed")], files=files)
    _, _, call = _start(coord, rpc, tmp_path)
    result = asyncio.run(call)
    assert (result.status, result.final_text) == (status, expected)
    assert bool(coord.store.list_events(kinds=("assistant_reply",))) == bool(files and expected)


@pytest.mark.parametrize("name", ["relative", "lexical", "canonical", "inner-link", "hard-link", "root-link"])
def test_workspace_alias_is_limited_to_the_root_parent(coord, tmp_path, name):
    base = tmp_path / "base"
    wd = tmp_path / "alias" / "work"
    (base / "work").mkdir(parents=True)
    try:
        wd.parent.symlink_to(base, target_is_directory=True)
        if name == "inner-link":
            (wd / "sub").symlink_to(wd, target_is_directory=True)
        if name == "hard-link":
            (wd / "deck.pptx").touch()
            (tmp_path / "alias.pptx").hardlink_to(wd / "deck.pptx")
        if name == "root-link":
            wd = tmp_path / "root-link"
            wd.symlink_to(base / "work", target_is_directory=True)
    except OSError:
        pytest.skip("links unavailable")
    path = {
        "lexical": str(wd / "deck.pptx"),
        "canonical": str(wd.resolve() / "deck.pptx"),
        "inner-link": "sub/deck.pptx",
    }.get(name, "deck.pptx")
    rpc = _Rpc([_item(type="artifactDelivered", path=path), _end(status="completed")])
    _, _, call = _start(coord, rpc, wd)
    assert bool(asyncio.run(call).artifacts) == (name in {"relative", "lexical", "canonical"})


def test_clock_rollback_cannot_reject_this_run_or_admit_an_old_one(monkeypatch, coord, tmp_path):
    before = time.time()
    monkeypatch.setattr(stores, "time", SimpleNamespace(time=lambda: before - 300))
    rpc = _Rpc([_item(**DECLARATION), _end(status="completed")])
    _, task, call = _start(coord, rpc, tmp_path)
    task = replace(task, updated_at=before, engine_kind="codex")
    result = asyncio.run(call)
    assert result.artifacts[0].created_at < task.updated_at
    assert delivery_result(task, result, tmp_path, coord).status == "completed"
    latest = coord.store.get_engine_run(task.run_id)
    other = replace(task, run_id="different-run")
    coord.store.upsert_task(replace(other, status="completed", evidence_state=result.evidence_state))
    coord.store.save_engine_run(replace(latest, run_id=other.run_id))
    forged = replace(result, run_id=other.run_id)
    assert delivery_result(other, forged, tmp_path, coord).status == "unknown"


@pytest.mark.parametrize("failure", ["refused", "write", "event", "reply", "run", "task", "revoked", "cancelled"])
def test_atomic_delivery_leaves_no_versions_events_or_views_on_failure(monkeypatch, coord, tmp_path, failure):
    store = coord.store
    previous = coord.register_artifact(artifact_id="A1", task_id="T1", matter_id="M1", artifact_type="pptx", title="旧")
    earlier = store.list_events()
    # Model an observer whose cache revision advances alongside the writes.
    with store.db:
        store.db.execute("INSERT INTO os_meta (key, value) VALUES ('test_revision', '0')")
        for table in ("os_artifacts", "os_events"):
            store.db.execute(
                f"CREATE TRIGGER {table}_test AFTER INSERT ON {table} "
                "BEGIN UPDATE os_meta SET value = value + 1 WHERE key = 'test_revision'; END"
            )
    view = store.matter_markdown_dir(store.get_matter("M1")) / "background.md"
    old_view = view.read_bytes()
    rpc = _Rpc(
        [
            _item(**DECLARATION),
            _change("B.pdf"),
            _item(type="agentMessage", phase="final_answer", text="说明"),
            _end(status="completed"),
        ],
        files=("deck.pptx", "B.pdf"),
    )
    engine, task, call = _start(coord, rpc, tmp_path, "制作 PPT 和 PDF")
    register = coord.register_artifact
    append = store.append_event
    save_run = store.save_engine_run
    save_task = store.upsert_task

    def second(**kwargs):
        if kwargs["location"].endswith(".pdf"):
            if failure == "refused":
                return None
            if failure == "write":
                raise sqlite3.OperationalError("synthetic failure")
            if failure == "revoked":
                engine.tool_gate.revoke_run(task.run_id)
            if failure == "cancelled":
                raise asyncio.CancelledError
        return register(**kwargs)

    def add_event(**kwargs):
        if (failure == "event" and kwargs["kind"] == "artifact_registered") or (
            failure == "reply" and kwargs["kind"] == "assistant_reply"
        ):
            return None
        return append(**kwargs)

    def run_record(row, **kwargs):
        if failure == "run" and row.status == "completed":
            raise sqlite3.OperationalError("synthetic failure")
        return save_run(row, **kwargs)

    def task_record(row, **kwargs):
        if failure == "task" and row.status == "completed":
            return None
        return save_task(row, **kwargs)

    monkeypatch.setattr(coord, "register_artifact", second)
    monkeypatch.setattr(store, "append_event", add_event)
    monkeypatch.setattr(store, "save_engine_run", run_record)
    monkeypatch.setattr(store, "upsert_task", task_record)
    if failure == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(call)
    else:
        assert asyncio.run(call).status == ("interrupted" if failure == "revoked" else "unknown")
    assert store.list_artifacts(latest_only=False) == [previous]
    assert store.list_events() == earlier
    assert coord.focus_artifact_ref == previous.ref and view.read_bytes() == old_view
    assert not store.db.in_transaction
    assert store.db.execute("SELECT value FROM os_meta WHERE key = 'test_revision'").fetchone() == ("0",)
    run = store.get_engine_run(task.run_id)
    assert run.revoked and run.status == store.get_task(task.task_id).status
    assert run.transcript[-1]["artifacts"] == []
    assert (tmp_path / "deck.pptx").exists() and (tmp_path / "B.pdf").exists()

    # A failed batch must leave subsequent independent writes and view updates enabled.
    monkeypatch.setattr(store, "append_event", append)
    new = register(artifact_id="A2", task_id="T2", matter_id="M1", artifact_type="pptx", title="新")
    assert coord.focus_artifact_ref == new.ref and new.ref in view.read_text()
    reader = sqlite3.connect(tmp_path / "test.sqlite")
    try:
        assert reader.execute("SELECT value FROM os_meta WHERE key = 'test_revision'").fetchone() == ("2",)
    finally:
        reader.close()


@pytest.mark.parametrize("failure", ["write", "publish", "changed", "none"])
def test_visible_copy_is_all_or_none_without_overwriting(monkeypatch, tmp_path, failure):
    async def run():
        agent, ws, engine = _text_agent(monkeypatch, tmp_path)
        visible = agent._codex_visible_output_dir = tmp_path / "visible"
        visible.mkdir()
        (visible / "deck.pptx").write_bytes(b"existing")
        rpc = _Rpc([_change("deck.pptx", "B.pdf"), _end(status="completed")], files=("deck.pptx", "B.pdf"))
        engine._client_factory = lambda _: rpc
        copy = shutil.copyfileobj
        link = Path.hardlink_to

        def copy_file(src, dst, *args, **kwargs):
            if src.name.endswith("B.pdf"):
                if failure == "write":
                    dst.write(b"partial")
                    raise OSError("synthetic failure")
                if failure == "changed":
                    dst.write(b"changed")
                    return
            copy(src, dst, *args, **kwargs)

        def publish(dest, source):
            if failure == "publish" and dest.name == "B.pdf":
                raise OSError("synthetic publication failure")
            link(dest, source)

        monkeypatch.setattr(shutil, "copyfileobj", copy_file)
        monkeypatch.setattr(Path, "hardlink_to", publish)
        try:
            await agent.run_text_once("制作季度 PPT 和 PDF")
            assert len(agent.s.coordinator.store.list_artifacts()) == 2
            assert (visible / "deck.pptx").read_bytes() == b"existing"
            expected = {"deck.pptx"}
            if failure == "none":
                expected |= {"deck_2.pptx", "B.pdf"}
            assert {p.name for p in visible.iterdir()} == expected
            (reply,) = [m["data"]["text"] for m in ws.messages if m["type"] == "say"]
            assert ("文件已保存在" in reply) == (failure == "none")
            assert rpc.requests.count("turn/start") == 1 and not agent.adapter.turn_texts
            agent._try_slow_brain_qa.assert_not_awaited()
        finally:
            await agent.close()

    asyncio.run(run())


def test_duplicate_run_is_not_started_or_rewritten(coord, tmp_path):
    first = _Rpc([_item(**DECLARATION), _end(status="completed")])
    _, task, call = _start(coord, first, tmp_path)
    done = asyncio.run(call)
    record = coord.store.get_engine_run(task.run_id)
    second = _Rpc([_item(**DECLARATION), _end(status="completed")])
    _, _, other = _start(coord, second, tmp_path)
    assert asyncio.run(other).status != "completed"
    assert not second.requests
    assert coord.store.get_engine_run(task.run_id) == record
    assert coord.store.list_artifacts() == list(done.artifacts)


def test_only_one_workspace_writer_across_sessions(coord, tmp_path):
    async def run():
        first = _Rpc([])
        _, _, call = _start(coord, first, tmp_path)
        waiting = asyncio.create_task(call)
        await first.started.wait()
        other = ConversationCoordinator(AgentOSStore())
        try:
            rpc = _Rpc([_command(), _end(status="completed")])
            _, _, second = _start(other, rpc, tmp_path)
            assert (await second).status == "unknown"
            assert not rpc.requests and not other.store.list_artifacts()
            first.queue.put_nowait(_command())
            first.queue.put_nowait(_end(status="completed"))
            assert (await waiting).status == "completed"
            assert first.requests.count("turn/start") == 1
        finally:
            other.store.close()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["created", "changed", "revoked"])
def test_close_cannot_create_or_replace_the_deliverable(coord, tmp_path, kind):
    from deliverable_files import document_bytes

    rpc = _Rpc([_command(), _end(status="completed")], files=() if kind == "created" else ("deck.pptx",))
    _, task, call = _start(coord, rpc, tmp_path)

    async def close():
        if kind == "revoked":
            run = coord.store.get_engine_run(task.run_id)
            coord.store.save_engine_run(replace(run, revoked=True))
        else:
            other = tmp_path / "after.pptx"
            other.write_bytes(document_bytes(".pptx"))
            other.replace(tmp_path / "deck.pptx")

    rpc.close = close
    result = asyncio.run(call)
    assert result.status == ("interrupted" if kind == "revoked" else "unknown")
    assert not coord.store.list_artifacts() and not result.artifacts


def test_database_trigger_rolls_back_before_other_reader_sees_batch(coord, tmp_path):
    store = coord.store
    seen = []

    def observe():
        reader = sqlite3.connect(tmp_path / "test.sqlite")
        try:
            seen.append(reader.execute("SELECT COUNT(*) FROM os_artifacts").fetchone()[0])
        finally:
            reader.close()

    store.db.create_function("observe_batch", 0, observe)
    store.db.execute(
        """CREATE TRIGGER reject_second BEFORE INSERT ON os_artifacts
           WHEN NEW.artifact_type = 'pdf' BEGIN
            SELECT observe_batch();
            SELECT RAISE(ABORT, 'synthetic');
           END"""
    )
    rpc = _Rpc([_change("deck.pptx", "B.pdf"), _end(status="completed")], files=("deck.pptx", "B.pdf"))
    _, task, call = _start(coord, rpc, tmp_path, "制作 PPT 和 PDF")
    assert asyncio.run(call).status == "unknown"
    assert seen == [0] and not store.list_events() and not store.list_artifacts()
    assert store.get_engine_run(task.run_id).revoked and not store.db.in_transaction


def test_requested_cancellation_inside_registration_rolls_back(monkeypatch, coord, tmp_path):
    register = coord.register_artifact

    def stop(**kwargs):
        artifact = register(**kwargs)
        asyncio.current_task().cancel()
        return artifact

    monkeypatch.setattr(coord, "register_artifact", stop)
    rpc = _Rpc([_item(**DECLARATION), _end(status="completed")])
    _, task, call = _start(coord, rpc, tmp_path)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(call)
    assert not coord.store.list_artifacts() and not coord.store.list_events()
    assert coord.store.get_engine_run(task.run_id).status == "interrupted"


def test_visible_stage_cancelled_before_publication(monkeypatch, tmp_path):
    async def run():
        agent, ws, engine = _text_agent(monkeypatch, tmp_path)
        visible = agent._codex_visible_output_dir = tmp_path / "visible"
        rpc = _Rpc([_item(**DECLARATION), _end(status="completed")])
        engine._client_factory = lambda _: rpc
        loop = asyncio.get_running_loop()
        copy_file = shutil.copyfileobj

        def stop(src, dst, *args, **kwargs):
            loop.call_soon_threadsafe(agent.cancel_tools)
            copy_file(src, dst, *args, **kwargs)

        monkeypatch.setattr(shutil, "copyfileobj", stop)
        try:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.create_task(agent.run_text_once(GOAL))
            assert visible.exists() and not list(visible.iterdir())
            assert not any(m["type"] in ("say", "error", "computer.commands") for m in ws.messages)
            assert not agent.adapter.turn_texts and rpc.requests.count("turn/start") == 1
        finally:
            await agent.close()

    asyncio.run(run())


def test_helper_only_does_not_suppress_an_owned_outline(coord, tmp_path):
    rpc = _Rpc(
        [_change("build.py"), _item(type="agentMessage", text=OUTLINE), _end(status="completed")],
        files=("build.py",),
    )
    _, _, call = _start(coord, rpc, tmp_path)
    result = asyncio.run(call)
    assert (result.status, result.final_text) == ("incomplete", OUTLINE)
    assert not coord.store.list_artifacts() and not coord.store.list_events()


def test_replacing_a_file_after_hashing_invalidates_the_batch(monkeypatch, coord, tmp_path):
    register = coord.register_artifact

    def change(**kwargs):
        registered = register(**kwargs)
        (tmp_path / "deck.pptx").write_bytes(b"other content")
        return registered

    monkeypatch.setattr(coord, "register_artifact", change)
    rpc = _Rpc([_item(**DECLARATION), _end(status="completed")])
    _, task, call = _start(coord, rpc, tmp_path)
    result = asyncio.run(call)
    assert result.status == "unknown" and not coord.store.list_artifacts()
    assert not coord.store.list_events() and coord.store.get_engine_run(task.run_id).revoked


def test_rollback_does_not_select_an_old_version_after_reopen(monkeypatch, coord, tmp_path):
    before = time.time()
    old = coord.register_artifact(artifact_id="A1", task_id="T1", matter_id="M1", artifact_type="pptx", title="旧")
    monkeypatch.setattr(stores, "time", SimpleNamespace(time=lambda: before - 300))
    rpc = _Rpc([_item(**DECLARATION), _end(status="completed")])
    _, task, call = _start(coord, rpc, tmp_path)
    result = asyncio.run(call)
    (current,) = result.artifacts
    assert current.version == old.version + 1 and current.created_at < old.created_at
    reader = AgentOSStore(db_path=tmp_path / "test.sqlite")
    try:
        assert reader.list_artifacts() == [current] and reader.get_artifact_by_ref(old.ref) == old
        task = replace(task, engine_kind="codex")
        assert delivery_result(task, result, tmp_path, ConversationCoordinator(reader)) == result
    finally:
        reader.close()
