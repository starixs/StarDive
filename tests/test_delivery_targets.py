"""Offline requests, real workspace files and an in-memory engine peer."""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from zipfile import ZipFile

import pytest

from deliverable_files import document_bytes
from freefall.stardive.agent_os.conversation import ConversationCoordinator
from freefall.stardive.agent_os.models import EngineRunRecord, EvidenceState, TaskRecord
from freefall.stardive.agent_os.store import AgentOSStore
from freefall.stardive.engines.base import EngineProbeResult
from freefall.stardive.engines.delivery import _Targets, original_is_unambiguous
from test_deliverable_outcomes import DECLARATION, GOAL, _end, _item, _Rpc, _start, _text_agent

_COMMAND = _item(type="commandExecution", status="completed", exitCode=0)
_DONE = _end(status="completed")


@pytest.fixture
def coord():
    store = AgentOSStore()
    try:
        store.upsert_matter(matter_id="M1", title="项目")
        yield ConversationCoordinator(store)
    finally:
        store.close()


def _change(path, kind="add", **extra):
    return _item(type="fileChange", changes=[dict(path=path, kind={"type": kind}, **extra)])


@pytest.mark.parametrize(
    "goal,files",
    [
        ("制作季度 PPT 两份", ["a.pptx", "b.pptx"]),
        ("制作两份 PPT 2 份", ["a.pptx", "b.pptx"]),
        ("制作 PPT、PDF，各两份", ["a.pptx", "b.pptx", "a.pdf", "b.pdf"]),
        ("制作 PPT 和 PDF, 各 2 份", ["a.pptx", "b.pptx", "a.pdf", "b.pdf"]),
        ("做 PPT 两份，PDF 一份", ["a.pptx", "b.pptx", "a.pdf"]),
        ("做 PPT，2份 PDF", ["a.pptx", "a.pdf", "b.pdf"]),
        ("做一份 PPT，2份 PDF", ["a.pptx", "a.pdf", "b.pdf"]),
        ("做 PPT 和 PDF 文件，各两份", ["a.pptx", "b.pptx", "a.pdf", "b.pdf"]),
        ("做 1 份 PPT 和 PDF 2份", ["a.pptx", "a.pdf", "b.pdf"]),
        ("做 PPT 两份，再写一份 PPT", ["a.pptx", "b.pptx", "c.pptx"]),
        ("做两份 Excel 表格", ["a.xlsx", "b.xlsx"]),
        ("做两份 Word 文档", ["a.docx", "b.docx"]),
        ("生成名为“a.xlsx”和“b.xlsx”的两份 Excel", ["a.xlsx", "b.xlsx"]),
    ],
)
@pytest.mark.parametrize("declared", [True, False])
@pytest.mark.parametrize("short", [True, False])
def test_explicit_quantities_are_exact_for_both_delivery_paths(coord, tmp_path, goal, files, declared, short):
    produced = files[:-1] if short else files
    claims = [_item(type="artifactDelivered", path=name) for name in produced] if declared else []
    rpc = _Rpc([_COMMAND, *claims, _DONE], files=produced)
    _, _, call = _start(coord, rpc, tmp_path, goal)
    result = asyncio.run(call)
    assert result.status == ("unknown" if short else "completed")
    assert sorted(Path(a.location).name for a in coord.store.list_artifacts()) == ([] if short else sorted(files))
    assert all((tmp_path / name).is_file() for name in produced)
    assert rpc.requests.count("turn/start") == 1


@pytest.mark.parametrize(
    "goal,files,valid",
    [
        ("做一份 PPT 两份", ["a.pptx"], False),
        ("做一份 PPT 两份", ["a.pptx", "b.pptx"], False),
        ("做一份 PPT，文件名为“a.pptx”和“b.pptx”", ["a.pptx", "b.pptx"], False),
        ("做两份 PPT，文件名为“a.pptx”", ["a.pptx", "b.pptx"], False),
        ("做 PPT 几份", ["a.pptx"], False),
        ("生成两份“a.pptx”", ["a.pptx"], False),
        ("生成 a.pptx 两份", ["a.pptx"], False),
        ("生成两份报告文件，名为“a.docx”", ["a.docx"], False),
        ("做 PPT 2份 PDF", ["a.pptx", "b.pptx", "a.pdf", "b.pdf"], False),
        ("做 PPT 含两页，PDF 各两份", ["a.pptx", "a.pdf"], False),
        ("生成一份报告文件，名为“a.docx”", ["a.docx"], True),
        ("生成两份销售表格，名为“a.xlsx”和“b.xlsx”", ["a.xlsx", "b.xlsx"], True),
        ("制作一份季度报告文件，格式为 Word", ["a.docx"], True),
        ("制作一份季度报告文件，格式为 Word", ["a.pdf"], False),
        ("制作一份 Word 版报告文件", ["a.docx"], True),
        ("制作 Excel 销售表格", ["a.xlsx"], True),
        ("制作 Excel 销售表格", ["a.csv"], False),
        ("制作一份表格，格式为 Excel", ["a.xlsx"], True),
        ("做 PPT 0份", ["a.pptx"], False),
        ("做 PPT，再做 PDF，各两份", ["a.pptx", "a.pdf"], False),
        ("做 PPT，基于 Excel，PDF 各两份", ["a.pptx", "a.pdf"], False),
        ("做 PPT，不要 Excel，PDF 各两份", ["a.pptx", "a.pdf"], False),
        ("做 PPT，基于两份 PDF 的内容", ["a.pptx"], True),
        ("做 PPT 两页 2026年2月第3版", ["a.pptx"], True),
        ("做一个含三张表的 Excel", ["a.xlsx"], True),
        ("生成一个 Excel，包含3个工作表", ["a.xlsx"], True),
        ("生成“更新两份 PDF 的方案2.docx”", ["更新两份 PDF 的方案2.docx"], True),
        ("生成“2026年第二份报告.docx”", ["2026年第二份报告.docx"], True),
        ("生成“2026年第二份报告.docx”", ["其他.docx"], False),
        ("做 PPT 和 PDF 各两份，不要 Word", ["a.pptx", "b.pptx", "a.pdf", "b.pdf"], True),
    ],
)
def test_file_counts_are_local_to_outputs(goal, files, valid):
    assert _Targets.parse(goal).matches(set(map(Path, files))) is valid


@pytest.mark.parametrize("verb", ["修改", "更新", "调整", "重写", "改写", "完善", "改成", "改为"])
def test_editing_verbs_distinguish_source_and_output(verb):
    goal = f"把这份 Excel {verb} PPT" if verb in {"改成", "改为"} else f"根据 Excel {verb} PPT"
    target = _Targets.parse(goal)
    assert target.matches({Path("report.pptx")})
    assert not target.matches({Path("source.xlsx")})


@pytest.mark.parametrize(
    "goal,files,expected",
    [
        ("做一个季度销售表格", ["report.xlsx"], True),
        ("做一个季度销售表格", ["report.csv"], True),
        ("做一个季度销售表格", ["report.pdf"], False),
        ("做一个季度销售表格", ["report.xlsx", "report.csv"], False),
        ("做一个 Excel 表格", ["report.csv"], False),
        ("做一份 Word 文档", ["report.pdf"], False),
        ("生成一份报告文件", ["report.docx"], True),
        ("生成一份报告文件", ["report.pdf"], True),
        ("制作一份文档", ["report.docx"], True),
        ("生成一份报告文件", ["first.docx", "second.docx"], False),
        ("生成一份报告文件", ["notes.md"], False),
        ("生成一份报告文件", ["draft.html"], False),
        ("生成一份报告文件", ["build.py"], False),
        ("生成一份报告文件", ["draft.docx"], False),
        ("根据来源.docx生成一份报告文件", ["来源.docx"], False),
        ("根据“底稿.docx”生成一份报告文件", ["底稿.docx"], False),
        ("制作 PPT", ["draft.pptx"], False),
        ("制作 draft.pptx", ["draft.pptx"], True),
        ("生成“草稿.pdf”", ["草稿.pdf"], True),
        ("生成一份报告文件", ["草稿.pdf"], False),
        ("根据“数据.docx”生成一份报告文件", ["数据.docx"], False),
        ("根据“数据.docx”生成一份报告文件", ["成品.docx"], True),
        ("根据 Excel 生成一个表格", ["source.xlsx"], False),
        ("把第3页标题改成蓝色", ["deck.pptx"], False),
    ],
)
def test_command_discovery_rejects_ambiguous_unbound_or_intermediate_files(coord, tmp_path, goal, files, expected):
    rpc = _Rpc([_COMMAND, _DONE], files=files)
    _, _, call = _start(coord, rpc, tmp_path, goal)
    result = asyncio.run(call)
    assert result.status == ("completed" if expected else "unknown")
    assert [Path(a.location).name for a in coord.store.list_artifacts()] == (files if expected else [])


@pytest.mark.parametrize("suffix", ["md", "html"])
@pytest.mark.parametrize("name,fmt", [("report.pdf", "PDF"), ("report.docx", "Word")])
@pytest.mark.parametrize("detail", ["deleted", "missing", "claimed", "requested", "foreign", "target"])
def test_only_unrequested_intermediate_changes_may_disappear(coord, tmp_path, detail, suffix, name, fmt):
    draft = "draft." + suffix
    goal = "制作季度 " + fmt
    events = [_change(draft), _COMMAND]
    if detail == "claimed":
        events.append(_item(type="artifactDelivered", path=draft))
    if detail == "requested":
        goal += " 和 " + draft
    if detail == "foreign":
        events.append(_change(draft, "delete", run_id="elsewhere"))
    if detail == "target":
        events.append(_change(name, "delete"))
    if detail != "missing":
        events.append(_change(draft, "delete"))
    rpc = _Rpc([*events, _DONE], files=[name])
    _, _, call = _start(coord, rpc, tmp_path, goal)
    result = asyncio.run(call)
    expected = [name] if detail in {"deleted", "missing"} else []
    assert [Path(a.location).name for a in result.artifacts] == expected
    assert [Path(a.location).name for a in coord.store.list_artifacts()] == expected


@pytest.mark.parametrize(
    "change",
    [
        "command",
        "fileChange",
        "wrong-path",
        "wrong-format",
        "other-id",
        "missing",
        "touch",
        "rollback",
        "not-owned",
        "conflict",
    ],
)
def test_an_edit_without_format_is_bound_to_its_verified_previous_version(monkeypatch, tmp_path, change):
    async def run():
        agent, _, engine = _text_agent(monkeypatch, tmp_path)
        visible = agent._codex_visible_output_dir = tmp_path / "visible"
        visible.mkdir()
        agent.s.set_memory("", enabled=True)
        coord = agent.s.coordinator
        coord.store.upsert_matter(matter_id="M", title="季度项目")
        coord.set_current_matter("M")
        first = _Rpc([_item(**DECLARATION), _DONE])
        files = {"wrong-path": ["other.pptx"], "wrong-format": ["deck.pdf"], "missing": []}.get(change, ["deck.pptx"])
        events = [_COMMAND]
        if change == "fileChange":
            events = [_change("deck.pptx", "update")]
        if change == "other-id":
            events.append(_item(type="artifactDelivered", path="deck.pptx", artifact_id="elsewhere"))

        class Edit(_Rpc):
            async def request(self, method, params, *, timeout):
                reply = await super().request(method, params, timeout=timeout)
                if method == "turn/start":
                    path = self.cwd / "deck.pptx"
                    if change == "touch":
                        path.touch()
                    elif "deck.pptx" in files:
                        with ZipFile(BytesIO(document_bytes(".pptx"))) as source, ZipFile(path, "w") as output:
                            for name in source.namelist():
                                output.writestr(name, source.read(name).replace(b"Report", b"Revised"))
                return reply

        second = Edit([*events, _DONE], files=[] if change == "touch" else files)
        clients = iter([first, second])
        engine._client_factory = lambda _: next(clients)
        try:
            await agent.run_text_once(GOAL)
            previous = coord.store.get_artifact("A1")
            original_task = coord.store.get_task(previous.task_id)
            before = coord.store.list_events(kinds=("artifact_registered",))
            declined = []
            if change == "rollback":
                save = coord.store.save_engine_run

                def decline(row, **kwargs):
                    if row.status == "completed":
                        declined.append(coord.store.get_artifact("A1").version)
                        return None
                    return save(row, **kwargs)

                monkeypatch.setattr(coord.store, "save_engine_run", decline)
            if change == "not-owned":
                monkeypatch.setattr(coord.store, "get_artifact_by_ref", lambda ref: replace(previous, task_id="other"))
            if change == "conflict":
                events = [_COMMAND, _item(type="artifactDelivered", path="deck.pptx", derived_from="A1@9"), _DONE]
                second.events = events
            await agent.run_text_once("把第3页标题改成蓝色")
            if change == "not-owned":
                assert not second.requests and agent._awaiting_ask_reply
                assert coord.store.get_task(previous.task_id) == original_task
            else:
                assert second.requests == ["thread/resume", "turn/start"]
            task = coord.store.get_task(previous.task_id)
            (current,) = coord.store.list_artifacts()
            if change in {"command", "fileChange"}:
                assert task.status == "completed"
                assert current.artifact_id == previous.artifact_id and current.version == 2
                assert current.location == previous.location and current.derived_from == previous.ref
                assert (visible / "deck_2.pptx").read_bytes() == Path(current.location).read_bytes()
            else:
                assert task.status == ("completed" if change == "not-owned" else "unknown") and current == previous
                assert sorted(p.name for p in visible.iterdir()) == ["deck.pptx"]
                assert coord.store.list_events(kinds=("artifact_registered",)) == before
                assert coord.focus_artifact_ref == previous.ref
                assert not coord.store.db.in_transaction
                if change == "rollback":
                    assert declined == [2]
            assert not agent.adapter.turn_texts
            agent._try_slow_brain_qa.assert_not_awaited()
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


@pytest.mark.parametrize("goal,expected", [("制作一份季度 Excel", False), ("制作一份空白模板 Excel", True)])
def test_styled_sheet_requires_an_explicit_blank_template_request(coord, tmp_path, goal, expected):
    from test_document_evidence import _STYLE, _workbook

    class Template(_Rpc):
        async def request(self, method, params, *, timeout):
            if method == "turn/start":
                _workbook(self.cwd / "book.xlsx", [_STYLE])
            return await super().request(method, params, timeout=timeout)

    rpc = Template([_COMMAND, _DONE], files=[])
    _, _, call = _start(coord, rpc, tmp_path, goal)
    assert bool(asyncio.run(call).artifacts) is expected


@pytest.mark.parametrize("failure", ["exception", "empty", "malformed"])
def test_empty_or_failed_engine_call_keeps_cleanup_and_never_retries(monkeypatch, tmp_path, failure):
    async def run():
        agent, _, engine = _text_agent(monkeypatch, tmp_path)
        engine.start_task = (
            AsyncMock(side_effect=OSError("interrupted"))
            if failure == "exception"
            else AsyncMock(return_value=None if failure == "empty" else object())
        )
        try:
            await agent.run_text_once(GOAL)
            engine.start_task.assert_awaited_once()
            agent._try_slow_brain_qa.assert_not_awaited()
            assert agent.s._active_slow_brain_task is None and not agent._in_background_slow_brain
            assert not agent.adapter.turn_texts
            (task,) = agent.s.coordinator.store.list_tasks()
            assert task.status == "unknown" and not agent.s.coordinator.store.list_artifacts()
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "case",
    [
        "existing",
        "failed",
        "file-change-only",
        "two-candidates",
        "wrong-owner",
        "draft-folder",
        "outside",
        "removed-source",
    ],
)
def test_implicit_report_needs_unique_fresh_output_and_owned_intermediates(coord, tmp_path, case):
    name = "report.docx"
    files = [name]
    events = [_COMMAND]
    if case == "existing":
        (tmp_path / name).write_bytes(b"existing")
    if case == "failed":
        events = [_item(type="commandExecution", status="completed", exitCode=1)]
    if case == "file-change-only":
        events = [_change(name)]
    if case == "two-candidates":
        files.append("second.pdf")
        events.append(_change(name))
    if case == "wrong-owner":
        events.append(_change("draft.html", matter_id="other"))
    if case == "draft-folder":
        (tmp_path / "drafts").mkdir()
        files = ["drafts/" + name]
    if case == "outside":
        events.append(_change("../draft.md", "delete"))
    if case == "removed-source":
        (tmp_path / "source.md").write_bytes(b"existing")
        events.append(_change("source.md", "delete"))
    rpc = _Rpc([*events, _DONE], files=files)
    _, _, call = _start(coord, rpc, tmp_path, "根据内容生成一份报告文件")
    assert asyncio.run(call).status == "unknown"
    assert not coord.store.list_artifacts()


@pytest.mark.parametrize("kind", ["plain", "another-turn", "match"])
def test_explicit_report_claim_is_distinct_from_a_discovered_file(coord, tmp_path, kind):
    event = _item(type="artifactDelivered", path="report.docx")
    events = [event] if kind != "plain" else [_COMMAND]
    if kind == "another-turn":
        event["params"]["turnId"] = None
        events.append(_COMMAND)
    rpc = _Rpc([*events, _DONE], files=["report.docx", "another.docx"])
    _, _, call = _start(coord, rpc, tmp_path, "生成一份报告文件")
    assert asyncio.run(call).status == ("completed" if kind == "match" else "unknown")


_EDIT_GOAL = "把第3页改简洁一点"


def _matter_agent(monkeypatch, tmp_path, *, memory=True):
    agent, ws, engine = _text_agent(monkeypatch, tmp_path)
    if memory is not None:
        agent.s.set_memory("", enabled=memory)
    if agent.s.coordinator is None:
        agent._sync_agent_os_store()
        engine = agent.s.slow_brain_engine
    coord = agent.s.coordinator
    coord.store.upsert_matter(matter_id="M", title="合成事项")
    coord.set_current_matter("M")
    return agent, ws, engine, coord


@pytest.mark.parametrize("memory", [None, False, True])
@pytest.mark.parametrize("seed", ["unbound", "workspace", "ambiguous"])
def test_unconfirmed_page_edit_never_reaches_a_writable_turn(monkeypatch, tmp_path, memory, seed):
    async def run():
        agent, ws, engine, coord = _matter_agent(monkeypatch, tmp_path, memory=memory)
        if seed == "unbound":
            coord.set_current_matter(None)
        workspace = tmp_path / "workspaces" / (coord.current_matter_id or "default")
        workspace.mkdir(parents=True)
        path = workspace / "deck.pptx"
        original = b"original document"
        path.write_bytes(original)
        if seed == "ambiguous":
            for i in range(2):
                coord.register_artifact(matter_id="M", title=f"private-{i}", artifact_type="pptx", location=str(path))
        rpc = _Rpc([_COMMAND, _DONE])
        engine._client_factory = Mock(return_value=rpc)
        history = Mock(wraps=coord.store.list_artifacts)
        monkeypatch.setattr(coord.store, "list_artifacts", history)
        try:
            await agent.run_text_once(_EDIT_GOAL)
            assert not rpc.requests and path.read_bytes() == original
            engine._client_factory.assert_not_called()
            agent._try_slow_brain_qa.assert_not_awaited()
            assert not agent.adapter.turn_texts and not agent.context.dialogue_history
            assert not any(m["type"] == "computer.commands" for m in ws.messages)
            (question,) = [m["data"] for m in ws.messages if m["type"] == "say"]
            assert agent._awaiting_ask_reply and question["kind"] == "question"
            assert "private-" not in question["text"] and "deck" not in question["text"]
            assert not coord.store.list_tasks(statuses=("queued", "running", "completed"))
            if not memory:
                history.assert_not_called()
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


@pytest.mark.parametrize("goal", [_EDIT_GOAL, "修改《deck.pptx》第3页标题"])
@pytest.mark.parametrize("change", ["deleted", "replaced", "unverified", "old-ref", "wrong-role", "during-resume"])
def test_edit_validates_the_bound_file_before_writing(monkeypatch, tmp_path, goal, change):
    async def run():
        agent, ws, engine, coord = _matter_agent(monkeypatch, tmp_path)
        rpc = _Rpc([_item(**DECLARATION), _DONE])
        engine._client_factory = lambda wd: rpc
        try:
            await agent.run_text_once(GOAL)
            old = coord.store.get_artifact("A1")
            original_task = coord.store.get_task(old.task_id)
            path = Path(old.location)
            query = goal
            if change == "deleted":
                path.unlink()
            if change == "replaced":
                path.write_bytes(b"replacement document")
            if change == "old-ref":
                query = "A1@10 " + query
            if change in ("unverified", "wrong-role"):
                with coord.store.db:
                    field = "verification_status" if change == "unverified" else "capabilities_json"
                    coord.store.db.execute(
                        f"UPDATE os_artifacts SET {field} = ?", ("unverified" if change == "unverified" else "[]",)
                    )
            before = path.read_bytes() if path.exists() else None

            class ChangedDuringResume(_Rpc):
                async def request(self, method, params, *, timeout):
                    if method == "thread/resume" and change == "during-resume":
                        path.write_bytes(b"another version")
                    return await super().request(method, params, timeout=timeout)

            second = ChangedDuringResume([_COMMAND, _DONE])
            engine._client_factory = lambda wd: second
            await agent.run_text_once(query)
            assert "turn/start" not in second.requests
            if change == "during-resume":
                assert path.read_bytes() == b"another version"
            else:
                assert not second.requests and agent._awaiting_ask_reply
                assert coord.store.get_task(old.task_id) == original_task
                assert (path.read_bytes() if path.exists() else None) == before
            assert coord.store.get_artifact("A1").version == 1
            assert not any(m["type"] == "computer.commands" for m in ws.messages)
            agent._try_slow_brain_qa.assert_not_awaited()
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


def _previous_task(store, status="completed"):
    previous = store.upsert_task(
        TaskRecord(
            "T",
            "M",
            "private-title",
            status,
            run_id="R",
            engine_kind="codex",
            engine_thread_id="thread",
            evidence_state=EvidenceState.VERIFIED if status == "completed" else EvidenceState.DISPATCHED,
        )
    )
    store.save_engine_run(EngineRunRecord("R", "T", "M", "codex", "thread", status))
    return previous


@pytest.mark.parametrize("memory", [None, False])
def test_new_file_with_history_off_keeps_only_current_task_rules(monkeypatch, tmp_path, memory):
    async def run():
        agent, _, engine, coord = _matter_agent(monkeypatch, tmp_path, memory=memory)
        # Write previous data through a separate binding. Rules issued by the
        # active user after memory was paused are current constraints.
        prior = AgentOSStore(cold_store=coord.store.cold_store)
        try:
            other = ConversationCoordinator(prior, conversation_id="previous")
            previous = _previous_task(prior)
            other.scope.record_explicit_user_rule(matter_id="M", rule_key="old", value="private-rule")
            other.register_artifact(matter_id="M", title="private-file", artifact_type="pptx", location="private-file")
        finally:
            prior.close()
        rpc = _Rpc([_item(type="artifactDelivered", path="fresh.pptx"), _DONE], files=["fresh.pptx"])
        engine._client_factory = lambda wd: rpc
        engine.start_task = AsyncMock(wraps=engine.start_task)
        try:
            with monkeypatch.context() as patch:
                for owner, name in (
                    (coord.store, "list_artifacts"),
                    (coord.store, "list_authorized_engine_runs"),
                    (coord.store, "get_artifact_by_ref"),
                    (coord, "resolve_artifact_reference"),
                ):
                    patch.setattr(owner, name, Mock(side_effect=AssertionError(name)))
                await agent.run_text_once(GOAL)
            assert rpc.requests == ["thread/start", "turn/start"]
            assert coord.store.get_task("T") == previous
            task, view = engine.start_task.await_args.args
            assert task.task_id != "T" and not task.engine_thread_id
            assert not view.artifacts and not view.authorized_thread_ids and view.target_artifact is None
            assert "private-" not in view.brief_text
            assert coord.store.get_task(task.task_id).status == "completed"
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


@pytest.mark.parametrize("failure", [sqlite3.OperationalError, OSError, ValueError])
@pytest.mark.parametrize("stage", ["probe", "view", "write"])
def test_file_setup_error_is_redacted_terminal_and_next_turn_survives(monkeypatch, tmp_path, failure, stage):
    async def run():
        agent, ws, engine, coord = _matter_agent(monkeypatch, tmp_path)
        previous = _previous_task(coord.store)
        rpc = _Rpc([_item(**DECLARATION), _DONE])
        engine._client_factory = lambda wd: rpc
        try:
            with monkeypatch.context() as patch:
                error = Mock(side_effect=failure("private-local-marker"))

                async def probe():
                    patch.setattr(coord.store, "privacy_epoch", error)
                    return EngineProbeResult("codex", True, True)

                if stage == "probe":
                    patch.setattr(engine, "probe", probe)
                if stage == "view":
                    patch.setattr(agent.s.context_views, "build_slow_brain_view", error)
                if stage == "write":
                    patch.setattr(coord.store, "upsert_task", error)
                await agent.run_text_once(GOAL)
                error.assert_called_once()
            assert not rpc.requests and coord.store.list_tasks() == [previous]
            assert not agent.adapter.turn_texts and not agent._busy and not agent.s._active_slow_brain_task
            agent._try_slow_brain_qa.assert_not_awaited()
            assert not any(m["type"] == "computer.commands" for m in ws.messages)
            (notice,) = [m["data"] for m in ws.messages if m["type"] == "error"]
            assert "存储" in notice["message"] and "private-local-marker" not in str(ws.messages)
            await agent.run_text_once(GOAL)
            assert rpc.requests == ["thread/resume", "turn/start"]
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


@pytest.mark.parametrize("callable_", [True, False])
@pytest.mark.parametrize("event", ["rebind", "forget", "pending", "missing", "orphan", "closed", "stop"])
def test_probe_cannot_fall_back_or_register_after_scope_loss(monkeypatch, tmp_path, callable_, event):
    async def run():
        agent, ws, engine, coord = _matter_agent(monkeypatch, tmp_path)
        previous = _previous_task(coord.store)
        rpc = _Rpc([_COMMAND, _DONE])
        engine._client_factory = lambda wd: rpc

        async def probe():
            if event == "rebind":
                coord.set_current_matter(None)
            elif event == "forget":
                coord.store.forget_matter("M")
            elif event == "stop":
                agent._cancel_event.set()
            else:
                with coord.store.db:
                    coord.store.db.execute(
                        {
                            "pending": "UPDATE os_meta SET value = '9' WHERE key = 'pending_purge_epoch'",
                            "missing": "DELETE FROM os_meta WHERE key = 'privacy_epoch'",
                            "orphan": "DELETE FROM os_matters WHERE matter_id = 'M'",
                            "closed": "UPDATE os_matters SET status = 'closed' WHERE matter_id = 'M'",
                        }[event]
                    )
            return EngineProbeResult("codex", True, callable_)

        engine.probe = probe
        try:
            await agent.run_text_once(GOAL)
            assert not rpc.requests and not agent.adapter.turn_texts
            agent._try_slow_brain_qa.assert_not_awaited()
            assert not any(m["type"] == "computer.commands" for m in ws.messages)
            assert coord.store.list_tasks() == ([] if event == "forget" else [previous])
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["zero", "new-epoch", "changed-matter", "new-run", "readonly"])
def test_last_scope_check_runs_after_view_and_before_registration(monkeypatch, tmp_path, change):
    async def run():
        agent, _, engine, coord = _matter_agent(monkeypatch, tmp_path)
        previous = _previous_task(coord.store)
        rpc = _Rpc([_COMMAND, _DONE])
        engine._client_factory = lambda wd: rpc
        build = agent.s.context_views.build_slow_brain_view
        write = Mock(wraps=coord.store.upsert_task)
        monkeypatch.setattr(coord.store, "upsert_task", write)

        def build_then_change(**kwargs):
            nonlocal previous
            view = build(**kwargs)
            if change == "zero":
                return replace(view, privacy_epoch=0)
            if change == "new-epoch":
                coord.store.forget_matter("unrelated")
            if change == "changed-matter":
                coord.set_current_matter(None)
            if change == "new-run":
                previous = coord.store.upsert_task(replace(previous, status="running", run_id="new"))
            if change == "readonly":
                agent.s.readonly_mode = True
            return view

        monkeypatch.setattr(agent.s.context_views, "build_slow_brain_view", build_then_change)
        try:
            await agent.run_text_once(GOAL)
            assert not rpc.requests and not agent.adapter.turn_texts
            assert coord.store.list_tasks() == [previous]
            if change != "new-run":
                write.assert_not_called()
            agent._try_slow_brain_qa.assert_not_awaited()
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


def test_restricted_file_brief_retains_only_a_current_task_rule(coord):
    from freefall.stardive.agent_os.context_view import ContextViewBuilder

    coord.scope.record_explicit_user_rule(matter_id=None, task_id="T", rule_key="now", value="只保存到项目目录")
    coord.scope.record_explicit_user_rule(matter_id="M1", rule_key="old", value="private-matter")
    coord.scope.record_explicit_user_rule(matter_id=None, explicit_global=True, rule_key="past", value="private-global")
    previous = coord.register_artifact(matter_id="M1", title="private-file", artifact_type="pptx")
    view = ContextViewBuilder(coord).build_slow_brain_view(
        task=TaskRecord("T", "M1", GOAL, "queued"),
        raw_utterance=GOAL,
        intent_hint=GOAL,
        include_history=False,
        target_artifact_ref=previous.ref,
    )
    assert [r.rule_key for r in view.effective_rules] == ["now"]
    assert "private-" not in view.brief_text and "只保存到项目目录" in view.brief_text
    assert not view.artifacts and not view.target_artifact and not view.authorized_thread_ids


@pytest.mark.parametrize("goal", [_EDIT_GOAL, "修改《deck.pptx》第3页标题", "修改年度预算.pptx的第3页标题"])
def test_direct_engine_refuses_unbound_edit_before_any_request(coord, tmp_path, goal):
    path = tmp_path / "deck.pptx"
    path.write_bytes(b"original")
    rpc = _Rpc([_COMMAND, _DONE])
    _, _, call = _start(coord, rpc, tmp_path, goal)
    assert asyncio.run(call).status == "unknown"
    assert not rpc.requests and path.read_bytes() == b"original"


@pytest.mark.parametrize("change", ["new-thread", "wrong-name", "duplicate-name", "same"])
def test_named_edit_cannot_bypass_binding_at_the_engine_boundary(monkeypatch, tmp_path, change):
    async def run():
        agent, _, engine, coord = _matter_agent(monkeypatch, tmp_path)
        try:
            first = _Rpc([_item(**DECLARATION), _DONE])
            engine._client_factory = lambda wd: first
            await agent.run_text_once(GOAL)
            doc = coord.store.get_artifact("A1")
            old = coord.store.get_task(doc.task_id)
            path = Path(doc.location)
            before = path.read_bytes()
            goal = "修改《other.pptx》" if change == "wrong-name" else "修改《deck.pptx》"
            task = replace(old, goal=goal, run_id="next", status="queued", revision=old.revision + 1)
            view = agent.s.context_views.build_slow_brain_view(
                task=task, raw_utterance=goal, intent_hint=goal, target_artifact_ref=doc.ref, prior_run_id=old.run_id
            )
            if change == "duplicate-name":
                other = replace(doc, artifact_id="A2", title="旧版本", location="archive/deck.pptx")
                view = replace(view, artifacts=(doc, other))
            assert view.target_artifact == doc and view.prior_run_id == old.run_id
            assert coord.store.upsert_task(task, min_revision=old.revision)
            peer = _Rpc([_COMMAND, _DONE])
            engine._client_factory = Mock(return_value=peer)
            if change == "new-thread":
                await engine.start_task(task, view, workdir=path.parent)
            else:
                await engine.resume_task(task, view, workdir=path.parent, followup_prompt=goal)
            if change == "same":
                assert peer.requests == ["thread/resume", "turn/start"]
            else:
                engine._client_factory.assert_not_called()
                assert not peer.requests and path.read_bytes() == before
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


@pytest.mark.parametrize("error", [ValueError, OSError, sqlite3.OperationalError])
def test_file_probe_failure_does_not_claim_a_local_storage_problem(monkeypatch, tmp_path, error):
    async def run():
        agent, ws, engine = _text_agent(monkeypatch, tmp_path)
        engine.probe = AsyncMock(side_effect=error("private-engine-marker"))
        try:
            await agent.run_text_once(GOAL)
            assert not agent.adapter.turn_texts and not agent.s.coordinator.store.list_tasks()
            agent._try_slow_brain_qa.assert_not_awaited()
            (notice,) = [m["data"] for m in ws.messages if m["type"] == "error"]
            assert "存储" not in notice["message"] and "private-engine-marker" not in str(ws.messages)
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


def test_secure_hold_while_probing_keeps_the_pause_notice_and_no_input(monkeypatch, tmp_path):
    async def run():
        agent, ws, engine = _text_agent(monkeypatch, tmp_path)

        async def probe():
            agent.s.frames_held = "secure"
            return EngineProbeResult("codex", True, True)

        engine.probe = AsyncMock(side_effect=probe)
        engine.start_task = AsyncMock()
        agent.adapter._replies = ["click 500 500\n"]
        try:
            await agent.run_text_once(GOAL)
            engine.probe.assert_awaited_once()
            engine.start_task.assert_not_awaited()
            assert not agent.adapter.turn_texts and not agent.s.coordinator.store.list_tasks()
            assert not any(
                m.get("type") in ("computer.commands", "frame.inspect", "media.frame.meta") for m in ws.messages
            )
            assert any(m["type"] == "say" and "屏幕共享已暂停" in m["data"]["text"] for m in ws.messages)
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


def test_genuine_first_task_can_complete_before_its_matter_row_exists(monkeypatch, tmp_path):
    async def run():
        agent, _, engine = _text_agent(monkeypatch, tmp_path)
        agent.s.set_memory("", enabled=True)
        coord = agent.s.coordinator
        coord.set_current_matter("new")
        rpc = _Rpc([_item(**DECLARATION), _DONE])
        engine._client_factory = lambda wd: rpc
        try:
            _, status = await agent._try_codex_slow_brain(GOAL, authority=agent._capture_authority(), text_input=True)
            assert status == "done" and rpc.requests == ["thread/start", "turn/start"]
            assert coord.store.get_artifact("A1").matter_id == "new"
            (saved,) = coord.store.list_tasks()
            assert saved.status == "completed"
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


@pytest.mark.parametrize("event", ["rebind", "forget", "stop", "failure"])
def test_scope_change_while_sending_progress_never_queues_a_task(monkeypatch, tmp_path, event):
    async def run():
        agent, _, engine, coord = _matter_agent(monkeypatch, tmp_path)
        previous = _previous_task(coord.store)
        emit = agent.s.emit
        engine.resume_task = AsyncMock()

        async def during_progress(kind, **kwargs):
            if kind == "live.transcript" and "正在整理" in kwargs.get("text", ""):
                if event == "rebind":
                    coord.set_current_matter(None)
                if event == "forget":
                    coord.store.forget_matter("M")
                if event == "stop":
                    agent._cancel_event.set()
                if event == "failure":
                    monkeypatch.setattr(coord.store, "privacy_epoch", Mock(side_effect=ValueError("private")))
            await emit(kind, **kwargs)

        monkeypatch.setattr(agent.s, "emit", during_progress)
        write = Mock(wraps=coord.store.upsert_task)
        monkeypatch.setattr(coord.store, "upsert_task", write)
        try:
            await agent.run_text_once(GOAL)
            assert coord.store.list_tasks() == ([] if event == "forget" else [previous])
            write.assert_not_called()
            engine.resume_task.assert_not_awaited()
            assert not agent.adapter.turn_texts
            agent._try_slow_brain_qa.assert_not_awaited()
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


@pytest.mark.parametrize("problem", ["unfinished", "different-task", "different-engine", "revoked", "another-run"])
def test_a_completed_task_alone_cannot_authorize_an_old_thread(monkeypatch, tmp_path, problem):
    async def run():
        agent, _, engine, coord = _matter_agent(monkeypatch, tmp_path)
        previous = _previous_task(coord.store)
        run = coord.store.get_engine_run("R")
        invalid = {
            "unfinished": replace(run, status="running"),
            "different-task": replace(run, task_id="elsewhere"),
            "different-engine": replace(run, engine_kind="other"),
            "revoked": replace(run, revoked=True),
            "another-run": replace(run, status="unknown"),
        }[problem]
        coord.store.save_engine_run(invalid)
        if problem == "another-run":
            coord.store.save_engine_run(replace(run, run_id="old-success"))
        rpc = _Rpc([_COMMAND, _DONE])
        engine._client_factory = lambda wd: rpc
        try:
            await agent.run_text_once(GOAL)
            assert "thread/resume" not in rpc.requests
            assert coord.store.get_task(previous.task_id) == previous
            assert not agent.adapter.turn_texts
            agent._try_slow_brain_qa.assert_not_awaited()
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["during-progress", "content-during-progress", "during-resume", "ambiguous"])
def test_only_the_resolved_original_version_can_be_edited(monkeypatch, tmp_path, change):
    async def run():
        agent, _, engine, coord = _matter_agent(monkeypatch, tmp_path)
        first = _Rpc([_item(**DECLARATION), _DONE])
        engine._client_factory = lambda wd: first
        try:
            await agent.run_text_once(GOAL)
            old = coord.store.get_artifact("A1")
            previous = coord.store.get_task(old.task_id)

            def revise(artifact_id):
                coord.register_artifact(
                    artifact_id=artifact_id,
                    title="another",
                    matter_id="M",
                    task_id=old.task_id,
                    artifact_type="pptx",
                    content_hash=old.content_hash,
                    location=old.location,
                )

            emit = agent.s.emit

            async def on_progress(event, **kwargs):
                if event == "live.transcript" and "正在整理" in kwargs.get("text", ""):
                    if change == "during-progress":
                        revise("A1")
                    elif change == "content-during-progress":
                        Path(old.location).write_bytes(b"changed during progress")
                await emit(event, **kwargs)

            class DuringResume(_Rpc):
                async def request(self, method, params, *, timeout):
                    if change == "during-resume" and method == "thread/resume":
                        revise("A1")
                    return await super().request(method, params, timeout=timeout)

            monkeypatch.setattr(agent.s, "emit", on_progress)
            second = DuringResume([_COMMAND, _DONE])
            engine._client_factory = lambda wd: second
            if change == "ambiguous":
                revise("A2")
            await agent.run_text_once("改一下标题" if change == "ambiguous" else _EDIT_GOAL)
            assert "turn/start" not in second.requests
            if change != "during-resume":
                assert not second.requests and coord.store.get_task(previous.task_id) == previous
            assert not agent.adapter.turn_texts
            agent._try_slow_brain_qa.assert_not_awaited()
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


def test_fresh_brief_keeps_its_authorized_thread_list(coord):
    from freefall.stardive.agent_os.context_view import ContextViewBuilder

    coord.store.save_engine_run(EngineRunRecord("first", "T1", "M1", "codex", "first-thread", "completed"))
    view = ContextViewBuilder(coord).build_slow_brain_view(
        task=TaskRecord("T2", "M1", GOAL, "queued"), raw_utterance=GOAL, intent_hint=GOAL
    )
    assert view.authorized_thread_ids == ("first-thread",)


@pytest.mark.parametrize("table", ["os_tasks", "os_artifacts", "os_engine_runs"])
def test_zero_epoch_prevents_reusing_the_original(monkeypatch, tmp_path, table):
    async def run():
        agent, _, engine, coord = _matter_agent(monkeypatch, tmp_path)
        first = _Rpc([_item(**DECLARATION), _DONE])
        second = _Rpc([_DONE])
        peers = iter([first, second])
        engine._client_factory = lambda wd: next(peers)
        try:
            await agent.run_text_once(GOAL)
            assert first.requests == ["thread/start", "turn/start"]
            with coord.store.db:
                coord.store.db.execute(f"UPDATE {table} SET privacy_epoch = 0")
            previous = coord.store.list_tasks()[0]
            await agent.run_text_once(_EDIT_GOAL)
            assert not second.requests
            assert coord.store.get_task(previous.task_id) == previous
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


_PAGE_EDITS = (
    "把第3页改简洁一点，其他页保持原样",
    "把第3页改简洁一点，其他地方原样保留",
    "把第3页改成表格",
    "把第3页的表格改简洁一点",
    "把第三页的表格精简一下",
    "把第3页的标题改成《年度预算》",
    "把第3页的标题改为《年度预算》",
    "把第3页的标题改为《年度预算.pdf》",
    "修改《deck.pptx》第3页的标题",
    "修改“deck.pptx”第3页的标题",
    "修改deck.pptx的第3页标题",
    "修改 deck.pptx",
    "把第3页的标题改短，修改的是「deck.pptx」",
    "把第3页改简洁，原件是 deck.pptx",
    "修改《deck.pptx》第3页标题为“年度预算.pptx”",
    "修改deck.pptx的第3页，把标题改成《预算.pdf》",
    "修改《deck.pptx》中的表格",
    "修改《deck.pptx》第3页，参考《来源.docx》",
    "把第3页的标题《旧版.pdf》改为《新版.pptx》",
)

_WRONG_ORIGINALS = (
    "修改《年度预算.pptx》第3页的标题",
    "修改“年度预算.pptx”第3页的标题",
    "请修改「年度预算.pptx」第3页标题",
    "修改年度预算.pptx的第3页标题",
    "修改《年度预算.pdf》第3页标题",
    "把第3页的标题改短，修改的是《年度预算.pptx》",
    "修改《deck.pdf》第3页的标题",
    "修改《mydeck.pptx》",
    "修改《另一份/deck.pptx》第3页",
    "修改《deck.pptx》和《旧版.pptx》第3页",
    "修改deck.pptx、deck.pdf的第3页",
    "修改《年度预算.pptx》第3页标题为“deck.pptx”",
    "修改年度 deck.pptx的第3页标题",
    "修改副本.pptx的第3页标题",
    "修改生成版.pptx的第3页标题",
    "修改《deck.pptx》两份",
    "修改《年度预算.pptx》改为蓝白色",
)


@pytest.mark.parametrize(
    "goal,bound,allowed",
    [
        *((goal, bound, bound) for goal in _PAGE_EDITS for bound in (False, True)),
        *((goal, bound, False) for goal in _WRONG_ORIGINALS for bound in (False, True)),
        ("修改《年度预算》第3页的标题", True, False),
        ("把第3页改简洁一点，修改的是《年度预算》", True, False),
        ("修改《deck 年度预算》第3页的标题", True, False),
        ("把第3页改简洁一点，目标是《年度预算》", True, False),
        ("把第3页改简洁一点，改的是《年度预算》", True, False),
        ("修改《deck》第3页的标题", True, True),
    ],
)
def test_page_content_is_not_a_new_file_or_permission_to_edit_a_different_title(
    monkeypatch, tmp_path, goal, bound, allowed
):
    async def run():
        agent, ws, engine, coord = _matter_agent(monkeypatch, tmp_path, memory=bound)
        path = tmp_path / "workspaces" / "M" / "deck.pptx"
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if bound:
                first = _Rpc([_item(**DECLARATION), _DONE])
                engine._client_factory = lambda wd: first
                await agent.run_text_once(GOAL)
            else:
                path.write_bytes(document_bytes(".pptx"))
            before = path.read_bytes()
            tasks = coord.store.list_tasks()
            ws.messages.clear()

            class Edit(_Rpc):
                async def request(self, method, params, *, timeout):
                    if method == "turn/start":
                        with ZipFile(BytesIO(before)) as source, ZipFile(path, "w") as output:
                            for name in source.namelist():
                                output.writestr(name, source.read(name).replace(b"Report", b"Revised"))
                    return await super().request(method, params, timeout=timeout)

            second = Edit([_COMMAND, _DONE], files=())
            engine._client_factory = Mock(return_value=second)
            await agent.run_text_once(goal)
            if allowed:
                assert second.requests == ["thread/resume", "turn/start"]
                assert path.read_bytes() != before
                assert coord.store.get_artifact("A1").ref == "A1@2"
                assert coord.store.get_artifact("A1").derived_from == "A1@1"
            else:
                assert not second.requests and path.read_bytes() == before
                engine._client_factory.assert_not_called()
                assert agent._awaiting_ask_reply and coord.store.list_tasks() == tasks
                (question,) = [m["data"] for m in ws.messages if m["type"] == "say"]
                assert question["kind"] == "question" and question["text"] == "请说明要修改哪一份文件。"
            assert not any(m["type"] == "computer.commands" for m in ws.messages)
            assert not agent.adapter.turn_texts
            agent._try_slow_brain_qa.assert_not_awaited()
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


def test_named_original_requires_one_matching_filename_in_the_authorized_view(coord):
    goal = "修改《deck.pptx》第3页标题"
    deck = coord.register_artifact(matter_id="M1", title="deck", artifact_type="pptx", location="deck.pptx")
    other = replace(deck, artifact_id="A2", location="archive/deck.pptx", title="旧版本")
    assert not original_is_unambiguous(goal, deck, [deck, other])
    assert not original_is_unambiguous(goal, other, [deck, other])
    alias = replace(other, title="deck.pptx", location="another.pptx")
    assert not original_is_unambiguous(goal, alias, [alias])
    assert not original_is_unambiguous(goal, deck, [deck, alias])
    mislabeled = replace(deck, title="other.pptx")
    assert not original_is_unambiguous(goal, mislabeled, [mislabeled])
    pdf = replace(other, title="deck", artifact_type="pdf", location="deck.pdf")
    assert original_is_unambiguous(goal, deck, [deck, pdf])
    assert not original_is_unambiguous(goal, pdf, [deck, pdf])
    assert not original_is_unambiguous("把第3页标题改为《deck.pptx》", deck, [deck, other])


@pytest.mark.parametrize(
    "goal",
    ["修改年度 deck.pptx的标题", "请修改《年度 deck.pptx》第3页标题", "把第3页改短，原件是年度 deck.pptx"],
)
def test_bare_or_quoted_names_include_the_whole_stem(goal):
    targets = _Targets.parse(goal)
    assert targets.edit and targets.matches({Path("年度 deck.pptx")})
    assert not targets.matches({Path("deck.pptx")})


@pytest.mark.parametrize(
    "goal,output",
    [
        ("生成《deck.pptx》，把第3页标题改短", "deck.pptx"),
        ("修改《旧版.pptx》第3页后另存为《新版.pptx》", "新版.pptx"),
        ("修改旧版.pptx的第3页后另存为 PDF", "copy.pdf"),
        ("修改《旧版.pptx》，导出为“交付.pdf”", "交付.pdf"),
        ("修改《旧版.pptx》，输出文件名为“成品.pptx”", "成品.pptx"),
        ("根据“来源.docx”生成“更新版.docx”", "更新版.docx"),
        ("根据《旧版.pptx》修改 Word", "report.docx"),
        ("把《旧版.pptx》改为 PDF", "copy.pdf"),
        ("把《旧版.pptx》改成《新版.pptx》", "新版.pptx"),
        ("修改《旧版.pptx》，另存为新版.pptx", "新版.pptx"),
        ("修改《旧版.docx》的表格，另存为《新版.docx》", "新版.docx"),
    ],
)
def test_named_input_does_not_replace_an_explicit_output(goal, output):
    targets = _Targets.parse(goal)
    assert not targets.edit and targets.matches({Path(output)})
    assert not targets.matches({Path("旧版.pptx")})


@pytest.mark.parametrize(
    "goal,output",
    [
        ("制作一份表格，第三页是费用明细", "sales.xlsx"),
        ("把第3页的表格改简洁，另存为 PDF", "copy.pdf"),
        ("把第3页改成表格，另存为 PDF", "copy.pdf"),
        ("把第3页改成表格后另存为 PDF", "copy.pdf"),
        ("把第3页改成表格再新建一份 PPT", "copy.pptx"),
        ("把第3页改为两列，再生成一份销售表格", "sales.xlsx"),
        ("把第3页改为两列，另存为表格", "copy.csv"),
        ("把第3页的内容单独导出成表格", "copy.xlsx"),
        ("把第3页改简洁一点，再新建一份季度表格", "new.xlsx"),
    ],
)
def test_page_content_preserves_independent_explicit_outputs(goal, output):
    targets = _Targets.parse(goal)
    assert not targets.edit and targets.includes(Path(output))
    assert targets.matches({Path(output)})


@pytest.mark.parametrize("phase", ["progress", "opening", "resuming", "subscribe"])
@pytest.mark.parametrize(
    "change",
    ["memory", "matter", "closed", "revoked", "unfinished", "wrong-task", "wrong-owner", "epoch", "new-run", "valid"],
)
def test_resume_authority_must_still_hold_before_each_request(monkeypatch, tmp_path, phase, change):
    async def run():
        agent, _, engine, coord = _matter_agent(monkeypatch, tmp_path)
        try:
            original = _previous_task(coord.store)
            prior = coord.store.get_engine_run(original.run_id)
            emit = agent.s.emit
            changes = []

            def apply(when):
                if phase != when or changes:
                    return
                changes.append(when)
                if change == "memory":
                    agent.s._client_memory_enabled = False
                elif change == "matter":
                    coord.set_current_matter(None)
                elif change == "closed":
                    with coord.store.db:
                        coord.store.db.execute("UPDATE os_matters SET status = 'closed' WHERE matter_id = 'M'")
                elif change == "epoch":
                    with coord.store.db:
                        coord.store.db.execute("UPDATE os_engine_runs SET privacy_epoch = 0 WHERE run_id = 'R'")
                elif change != "valid":
                    update = {
                        "revoked": replace(prior, revoked=True),
                        "unfinished": replace(prior, status="running"),
                        "wrong-task": replace(prior, task_id="other"),
                        "wrong-owner": replace(prior, matter_id="other"),
                        "new-run": replace(prior, run_id="new", status="running"),
                    }[change]
                    coord.store.save_engine_run(update)

            async def progress(event, **kwargs):
                if event == "live.transcript" and "正在整理" in kwargs.get("text", ""):
                    apply("progress")
                await emit(event, **kwargs)

            class Peer(_Rpc):
                async def start(self):
                    apply("opening")

                async def request(self, method, params, *, timeout):
                    if method == "thread/resume":
                        apply("resuming")
                    return await super().request(method, params, timeout=timeout)

                def subscribe(self, thread_id):
                    apply("subscribe")
                    return super().subscribe(thread_id)

            peer = Peer([_COMMAND, _DONE])
            monkeypatch.setattr(agent.s, "emit", progress)
            engine._client_factory = lambda wd: peer
            await agent.run_text_once(GOAL)
            assert changes == [phase]
            if change == "valid":
                assert peer.requests == ["thread/resume", "turn/start"]
            else:
                assert peer.requests == (["thread/resume"] if phase in ("resuming", "subscribe") else [])
                if phase == "progress":
                    assert coord.store.get_task("T") == original
            assert not agent.adapter.turn_texts and agent.s._active_slow_brain_task is None
            agent._try_slow_brain_qa.assert_not_awaited()
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


def test_failed_resume_cannot_start_a_new_thread_after_revocation(monkeypatch, tmp_path):
    async def run():
        agent, _, engine, coord = _matter_agent(monkeypatch, tmp_path)
        try:
            original = _previous_task(coord.store)
            prior = coord.store.get_engine_run(original.run_id)

            class FailedResume(_Rpc):
                async def request(self, method, params, *, timeout):
                    result = await super().request(method, params, timeout=timeout)
                    if method == "thread/resume":
                        coord.store.save_engine_run(replace(prior, revoked=True))
                        raise OSError("synthetic refusal")
                    return result

            peer = FailedResume([_COMMAND, _DONE])
            engine._client_factory = lambda wd: peer
            await agent.run_text_once(GOAL)
            assert peer.requests == ["thread/resume"]
            assert not agent.adapter.turn_texts and not coord.store.list_artifacts()
            agent._try_slow_brain_qa.assert_not_awaited()
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


@pytest.mark.parametrize("verb", ["新建", "生成", "制作"])
def test_an_explicit_new_document_does_not_need_an_original(verb):
    assert not _Targets.parse(f"用 Codex {verb}一份季度总结，把第3页改成表格").edit
