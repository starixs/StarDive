"""Offline Codex delivery evidence, task history and live routing."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from deliverable_files import document_bytes
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.stardive.agent_os.context_view import ContextViewBuilder
from freefall.stardive.agent_os.conversation import ConversationCoordinator
from freefall.stardive.agent_os.models import ArtifactRecord, EvidenceState, TaskRecord
from freefall.stardive.agent_os.store import AgentOSStore
from freefall.stardive.engines.base import EngineProbeResult, EngineTaskResult
from freefall.stardive.engines.codex import CodexSlowBrainEngine
from test_qwen_live_text_input import _make_session, _StubAdapter

GOAL = "帮我生成一份季度汇报 PPT"
PROGRESS = "正在处理数据"
DECLARATION = {"type": "artifactDelivered", "path": "deck.pptx", "artifact_id": "A1"}


def _item(**item):
    return {"method": "item/completed", "params": {"item": item, "turnId": "turn"}}


def _end(**turn):
    return {"method": "turn/completed", "params": {"turn": {"id": "turn", **turn}}}


class _Rpc:
    """An app-server double. Only a turn/start can produce files or events."""

    def __init__(self, events, *, files=("deck.pptx",)):
        self.events = events
        self.files = files
        self.requests = []
        self.queue = asyncio.Queue()
        self.started = asyncio.Event()

    async def start(self):
        pass

    async def close(self):
        pass

    def subscribe(self, thread_id):
        return self.queue

    async def request(self, method, params, *, timeout):
        self.requests.append(method)
        if method in ("thread/start", "thread/resume"):
            self.cwd = Path(params["cwd"])
            return {"thread": {"id": "thread"}}
        if method == "turn/start":
            for name in self.files:
                (self.cwd / name).write_bytes(document_bytes(Path(name).suffix))
            for ev in self.events:
                self.queue.put_nowait(ev)
            self.started.set()
            return {"turn": {"id": "turn"}}
        return {}


@pytest.fixture
def coord():
    store = AgentOSStore()
    try:
        yield ConversationCoordinator(store)
    finally:
        store.close()


def _start(coord, rpc, workdir, goal=GOAL):
    task = TaskRecord("T1", "M1", goal, "queued", run_id="R1")
    view = ContextViewBuilder(coord).build_slow_brain_view(task=task, raw_utterance=goal, intent_hint=goal)
    engine = CodexSlowBrainEngine(coord, client_factory=lambda wd: rpc)
    return engine, task, engine.start_task(task, view, workdir=workdir)


@pytest.mark.parametrize(
    "last,status",
    [
        (_end(status="failed"), "failed"),
        (_end(status="interrupted"), "interrupted"),
        (_end(status="cancelled"), "interrupted"),
        (_end(status="completed", error={"message": "not finished"}), "failed"),
        (_end(), "unknown"),
        (_end(status="inProgress"), "unknown"),
        (_end(status="completed", id="another-turn"), "unknown"),
        (None, "unknown"),
    ],
)
def test_incomplete_turn_does_not_publish_leftovers(coord, tmp_path, last, status):
    rpc = _Rpc([_item(type="agentMessage", text=PROGRESS), _item(**DECLARATION), last, None])
    _, task, call = _start(coord, rpc, tmp_path)
    result = asyncio.run(call)
    saved = coord.store.get_task(task.task_id)
    mirror = coord.store.get_engine_run(task.run_id)
    assert saved.status == mirror.status == result.status == status
    assert saved.evidence_state == result.evidence_state == EvidenceState.UNKNOWN
    assert not result.artifacts and not coord.store.list_artifacts(matter_id="M1")
    assert not coord.store.list_events(kinds=("assistant_reply",))
    assert PROGRESS not in saved.milestone and not result.final_text
    assert (tmp_path / "deck.pptx").is_file()
    assert rpc.requests.count("turn/start") == 1


@pytest.mark.parametrize(
    "declarations,files",
    [
        ([], ()),
        ([], ("helper.py",)),
        ([DECLARATION], ()),
        ([DECLARATION], ("helper.py",)),
        ([DECLARATION, {"type": "artifactDelivered", "path": "absent.pdf"}], ("deck.pptx",)),
        ([DECLARATION, {"type": "artifactDelivered"}], ("deck.pptx",)),
        ([{"type": "fileChange", "changes": [{"path": "deck.pptx"}, {"path": "absent.pdf"}]}], ("deck.pptx",)),
        ([{"type": "fileChange", "changes": [{"path": "helper.py"}]}], ("helper.py",)),
        ([{"type": "fileChange", "status": "failed", "path": "deck.pptx"}], ("deck.pptx",)),
    ],
)
def test_missing_or_partial_delivery_preserves_files_without_publication(coord, tmp_path, declarations, files):
    rpc = _Rpc([*(_item(**d) for d in declarations), _end(status="completed")], files=files)
    _, task, call = _start(coord, rpc, tmp_path)
    result = asyncio.run(call)
    assert result.status == "unknown" and result.evidence_state == EvidenceState.UNKNOWN
    assert not result.artifacts and not coord.store.list_artifacts(matter_id=task.matter_id)
    assert all((tmp_path / name).is_file() for name in files)


@pytest.mark.parametrize("problem", ["outside", "symlink", "empty", "stale", "foreign-id", "foreign-turn"])
def test_declaration_must_belong_to_this_turn(coord, tmp_path, problem):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside.pptx"
    outside.write_bytes(b"foreign")
    item = _item(**DECLARATION)
    files = ()
    if problem == "outside":
        item["params"]["item"]["path"] = "../outside.pptx"
    elif problem == "symlink":
        try:
            (root / "deck.pptx").symlink_to(outside)
        except OSError:
            pytest.skip("symlinks unavailable")
    elif problem in ("empty", "stale"):
        (root / "deck.pptx").write_bytes(b"" if problem == "empty" else b"stale")
    else:
        files = ("deck.pptx",)
        if problem == "foreign-id":
            coord.register_artifact(artifact_id="A1", matter_id="M2", artifact_type="pptx", title="other")
        else:
            item["params"]["turnId"] = "other"
    rpc = _Rpc([item, _end(status="completed")], files=files)
    _, task, call = _start(coord, rpc, root)
    result = asyncio.run(call)
    assert result.status == "unknown" and not result.artifacts
    assert not coord.store.list_artifacts(matter_id=task.matter_id)
    if problem == "foreign-id":
        assert coord.store.get_artifact("A1").matter_id == "M2"


@pytest.mark.parametrize("declaration", [DECLARATION, {"type": "fileChange", "changes": [{"path": "deck.pptx"}]}])
def test_verified_result_uses_only_final_answer_and_declared_files(coord, tmp_path, declaration):
    rpc = _Rpc(
        [
            _item(type="agentMessage", phase="commentary", text=PROGRESS),
            _item(**declaration),
            _item(type="agentMessage", phase="final_answer", text="交付说明"),
            _end(status="completed"),
        ],
        files=("deck.pptx", "scratch.txt"),
    )
    _, task, call = _start(coord, rpc, tmp_path)
    result = asyncio.run(call)
    assert result.status == "completed" and result.evidence_state == EvidenceState.VERIFIED
    assert result.final_text == "交付说明"
    (artifact,) = result.artifacts
    assert artifact.task_id == task.task_id and artifact.matter_id == task.matter_id
    assert Path(artifact.location) == tmp_path / "deck.pptx"
    assert artifact.verification_status == "verified" and len(artifact.content_hash) == 64
    assert len(coord.store.list_artifacts(matter_id=task.matter_id)) == 1


def test_interrupt_wins_over_late_completion(coord, tmp_path):
    async def run():
        rpc = _Rpc([])
        engine, task, call = _start(coord, rpc, tmp_path)
        pending = asyncio.create_task(call)
        await rpc.started.wait()
        assert await engine.interrupt_task(task)
        rpc.queue.put_nowait(_item(**DECLARATION))
        rpc.queue.put_nowait(_end(status="completed"))
        result = await pending
        assert result.status == "interrupted" and result.evidence_state == EvidenceState.UNKNOWN
        assert not result.artifacts and not coord.store.list_artifacts(matter_id="M1")
        mirror = coord.store.get_engine_run(task.run_id)
        assert mirror.revoked and mirror.status == "interrupted"

    asyncio.run(run())


def test_cancellation_does_not_leave_running_history(coord, tmp_path):
    async def run():
        rpc = _Rpc([])
        engine, task, call = _start(coord, rpc, tmp_path)
        pending = asyncio.create_task(call)
        await rpc.started.wait()
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert not engine._active_clients
        assert coord.store.get_task(task.task_id).status == "interrupted"
        assert coord.store.get_engine_run(task.run_id).status == "interrupted"

    asyncio.run(run())


def _attach(agent, tmp_path, engine):
    agent.s.cfg.data_dir = str(tmp_path)
    agent._sync_agent_os_store()
    agent.s.slow_brain_engine = engine
    agent.s._codex_probe_result = None
    agent._try_slow_brain_qa = AsyncMock(return_value=(None, "none"))


def _text_agent(monkeypatch, tmp_path):
    s, ws = _make_session(monkeypatch)
    adapter = _StubAdapter(["done 未采用的回答\n"])
    agent = s._qwen_text_agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:")
    agent._sync_agent_os_store()
    engine = CodexSlowBrainEngine(s.coordinator, client_factory=lambda wd: None)
    _attach(agent, tmp_path, engine)
    return agent, ws, engine


@pytest.mark.parametrize("text", ["", PROGRESS])
@pytest.mark.parametrize(
    "status,evidence,expected",
    [
        ("failed", EvidenceState.UNKNOWN, "failed"),
        ("timeout", EvidenceState.UNKNOWN, "timeout"),
        ("interrupted", EvidenceState.UNKNOWN, "interrupted"),
        ("completed", EvidenceState.DENIED, "denied"),
        ("completed", EvidenceState.VERIFIED, "unknown"),
    ],
)
def test_text_engine_handoff_is_terminal_even_without_an_answer(
    monkeypatch, tmp_path, text, status, evidence, expected
):
    async def run():
        agent, ws, engine = _text_agent(monkeypatch, tmp_path)

        async def result(task, view, *, workdir, **kwargs):
            return EngineTaskResult(task.task_id, task.run_id, "thread", status, text, evidence_state=evidence)

        engine.start_task = AsyncMock(side_effect=result)
        try:
            await agent.run_text_once(GOAL)
            engine.start_task.assert_awaited_once()
            agent._try_slow_brain_qa.assert_not_awaited()
            assert not agent.adapter.turn_texts
            (saved,) = agent.s.coordinator.store.list_tasks()
            assert saved.status == expected
            assert saved.evidence_state == (EvidenceState.DENIED if expected == "denied" else EvidenceState.UNKNOWN)
            assert not agent.context.dialogue_history
            (error,) = [m["data"] for m in ws.messages if m["type"] == "error"]
            assert error["terminal"] and PROGRESS not in error["message"]
            assert not any(m["type"] == "say" or m["data"].get("state") == "done" for m in ws.messages)
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("bad", ["exception", "task", "run", "matter", "hash", "unverified", "missing", "cancel"])
def test_text_does_not_accept_unowned_or_unverified_delivery(monkeypatch, tmp_path, bad):
    async def run():
        agent, ws, engine = _text_agent(monkeypatch, tmp_path)

        async def result(task, view, *, workdir, **kwargs):
            if bad == "exception":
                raise OSError("engine disconnected")
            file = workdir / "deck.pptx"
            workdir.mkdir(parents=True, exist_ok=True)
            if bad != "missing":
                file.write_bytes(b"synthetic")
            art = ArtifactRecord(
                "A",
                1,
                task.matter_id,
                task.task_id,
                "pptx",
                "deck",
                str(file),
                "wrong" if bad == "hash" else sha256(b"synthetic").hexdigest(),
                verification_status="verified",
            )
            if bad == "matter":
                art = replace(art, matter_id="other")
            if bad == "unverified":
                art = replace(art, verification_status="unverified")
            if bad == "cancel":
                agent.cancel_tools()
            return EngineTaskResult(
                "other" if bad == "task" else task.task_id,
                "other" if bad == "run" else task.run_id,
                "thread",
                "completed",
                PROGRESS,
                (art,),
                EvidenceState.VERIFIED,
            )

        engine.start_task = AsyncMock(side_effect=result)
        try:
            await agent.run_text_once(GOAL)
            engine.start_task.assert_awaited_once()
            agent._try_slow_brain_qa.assert_not_awaited()
            assert not agent.adapter.turn_texts
            (task,) = agent.s.coordinator.store.list_tasks()
            assert task.status == ("interrupted" if bad == "cancel" else "unknown")
            assert not any(m["type"] == "say" or m["data"].get("state") == "done" for m in ws.messages)
            assert not agent.context.dialogue_history
        finally:
            await agent.close()

    asyncio.run(run())


def test_text_clarification_is_waiting_not_done(monkeypatch, tmp_path):
    async def run():
        agent, ws, engine = _text_agent(monkeypatch, tmp_path)
        agent.s.set_memory("", enabled=True)
        coord = agent.s.coordinator
        coord.store.upsert_matter(matter_id="M", title="季度项目")
        coord.set_current_matter("M")
        for title in ("简报", "方案"):
            coord.register_artifact(matter_id="M", title=title, artifact_type="pptx", location="local")
        engine.start_task = AsyncMock()
        try:
            await agent.run_text_once("把第3页改简洁一点")
            engine.start_task.assert_not_awaited()
            agent._try_slow_brain_qa.assert_not_awaited()
            assert agent._awaiting_ask_reply and not agent._pending_confirm
            (question,) = [m["data"] for m in ws.messages if m["type"] == "say"]
            assert question["kind"] == "question"
            (saved,) = coord.store.list_tasks(matter_id="M")
            assert saved.needs_input and saved.question == question["text"]
            assert not agent.context.dialogue_history
            assert agent.context.primary_goal.status == "asked"
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize(
    "status", ["completed", "failed", "timeout", "denied", "interrupted", "unknown", "awaiting_input"]
)
def test_native_voice_does_not_replay_or_archive_discarded_output(monkeypatch, tmp_path, status, late):
    from test_qwen_native_vad import VOICE, _native_live, _NativeVadPeer, _until

    async def run():
        question = status == "awaiting_input"
        goal = "把第3页改简洁一点" if question else GOAL
        if late:
            from freefall.live.qwen_native_vad import NativeVoiceTurn

            original = NativeVoiceTurn.iter_deltas

            async def late_transcript(turn, **kwargs):
                async for delta in original(turn, **kwargs):
                    yield delta
                turn.transcript = goal

            monkeypatch.setattr(NativeVoiceTurn, "iter_deltas", late_transcript)
        peer = _NativeVadPeer(vad_replies=[{"transcript": "" if late else goal, "reply": "done 未采用的回答\n"}])
        async with _native_live(monkeypatch, [peer]) as (agent, client, mic, _dial):
            agent._trace = Mock(wraps=agent._trace)
            agent._sync_agent_os_store()
            rpc = _Rpc([_item(**DECLARATION), _end(status=status)])
            engine = CodexSlowBrainEngine(agent.s.coordinator, client_factory=lambda wd: rpc)
            _attach(agent, tmp_path, engine)
            if question:
                agent.s.set_memory("", enabled=True)
                coord = agent.s.coordinator
                coord.store.upsert_matter(matter_id="M", title="季度项目")
                coord.set_current_matter("M")
                for title in ("简报", "方案"):
                    coord.register_artifact(matter_id="M", title=title, artifact_type="pptx", location="local")
            if late:
                archive = agent.context.queue_turn
                agent.context.queue_turn = Mock(wraps=archive)
            await mic.feed(12, VOICE)
            await _until(lambda: agent.turn is not None and agent.turn.done())
            assert rpc.requests.count("turn/start") == (0 if question else 1)
            assert not any(event["type"] == "response.create" for event in peer.sent)
            expected = {
                "completed": "done",
                "awaiting_input": "asked",
                "denied": "blocked",
                "interrupted": "cancelled",
            }.get(status, status)
            agent._trace.assert_any_call("turn_end", status=expected)
            agent._try_slow_brain_qa.assert_not_awaited()
            assert not client.commands
            if question:
                assert agent._awaiting_ask_reply
                assert any(
                    m["type"] == "live.transcript" and m["data"].get("kind") == "question" for m in client.all_events
                )
            messages = [e["data"] for e in client.all_events if e["type"] == "live.transcript"]
            if not question:
                progress = messages.pop(0)
                assert progress["final"] is False and "正在整理内容与排版" in progress["text"]
            (response,) = messages
            assert response["final"] is (question or status == "completed")
            assert not any(e["type"] in ("error", "say") for e in client.all_events)
            reply = response["text"]
            assert not any("未采用" in answer for answer in client.answers)
            assert ("deck.pptx" in reply) == (status == "completed")
            if late:
                agent.context.queue_turn.assert_called_once()
                assert "未采用" not in agent.context.queue_turn.call_args.args[1]
            assert not any("未采用" in t.assistant_text for t in agent.context._window_turns)
            assert bool(agent.context.dialogue_history) == (status == "completed")
            (saved,) = agent.s.coordinator.store.list_tasks()
            assert saved.status == status

    asyncio.run(run())


def test_hollow_done_after_unavailable_engine_ends_incomplete(monkeypatch, tmp_path):
    async def run():
        agent, ws, engine = _text_agent(monkeypatch, tmp_path)
        engine.probe = AsyncMock(return_value=EngineProbeResult("codex", installed=False, callable=False))
        engine.start_task = AsyncMock()
        agent.adapter._replies = ["done 已为您保存演示文稿。\n"] * 2
        try:
            await agent.run_text_once(GOAL)
            # One correction is allowed. The repeated claim must end the turn.
            assert len(agent.adapter.turn_texts) == 2
            assert agent.context.primary_goal.status == "incomplete"
            engine.start_task.assert_not_awaited()
            assert not agent.context.dialogue_history
            assert not agent.s.coordinator.store.list_artifacts()
            assert not any(m["data"].get("state") == "done" for m in ws.messages)
        finally:
            await agent.close()

    asyncio.run(run())


def test_not_handled_is_the_only_fallback(monkeypatch, tmp_path):
    async def run():
        agent, ws, engine = _text_agent(monkeypatch, tmp_path)
        engine.probe = AsyncMock(return_value=EngineProbeResult("codex", installed=False, callable=False))
        engine.start_task = AsyncMock()
        try:
            await agent.run_text_once(GOAL)
            engine.start_task.assert_not_awaited()
            agent._try_slow_brain_qa.assert_awaited_once()
            assert len(agent.adapter.turn_texts) == 1
            assert not agent.s.coordinator.store.list_tasks()
        finally:
            await agent.close()

    asyncio.run(run())


def test_verified_text_without_prose_is_a_delivery(monkeypatch, tmp_path):
    async def run():
        agent, ws, engine = _text_agent(monkeypatch, tmp_path)
        rpc = _Rpc([_item(**DECLARATION), _end(status="completed")])
        engine._client_factory = lambda wd: rpc
        try:
            await agent.run_text_once(GOAL)
            assert rpc.requests.count("turn/start") == 1
            agent._try_slow_brain_qa.assert_not_awaited()
            assert not agent.adapter.turn_texts
            (reply,) = [m["data"]["text"] for m in ws.messages if m["type"] == "say"]
            assert "deck.pptx" in reply
            (task,) = agent.s.coordinator.store.list_tasks()
            assert task.status == "completed" and task.evidence_state == EvidenceState.VERIFIED
            assert agent.context.primary_goal.status == "done"
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "goal,status",
    [
        ("帮我生成季度汇报 PPT 和 PDF", "unknown"),
        ("帮我生成季度汇报 PPT", "unknown"),
        ("帮我生成 deck.pptx", "completed"),
    ],
)
def test_discovery_needs_independent_target_evidence(coord, tmp_path, goal, status):
    # A workspace change alone cannot identify the requested output.
    rpc = _Rpc([_end(status="completed")])
    _, _, call = _start(coord, rpc, tmp_path, goal)
    result = asyncio.run(call)
    assert result.status == status
    assert bool(result.artifacts) == (status == "completed")


def test_explicit_multiple_formats_all_required(coord, tmp_path):
    goal = "帮我生成季度汇报 PPT 和 PDF"
    rpc = _Rpc([_item(**DECLARATION), _end(status="completed")])
    _, _, call = _start(coord, rpc, tmp_path, goal)
    result = asyncio.run(call)
    assert result.status == "unknown" and not result.artifacts


def test_result_never_defaults_to_verified():
    result = EngineTaskResult("T", "R", "thread", status="completed")
    assert result.evidence_state == EvidenceState.UNKNOWN


@pytest.mark.parametrize(
    "invalid",
    [
        {"task_id": "foreign"},
        {"matter_id": "foreign"},
        {"run_id": "foreign"},
        {"artifact_type": "pdf"},
        {"content_hash": "0" * 64},
    ],
)
def test_explicit_claim_cannot_contradict_independent_evidence(coord, tmp_path, invalid):
    rpc = _Rpc([_item(**(DECLARATION | invalid)), _end(status="completed")])
    _, _, call = _start(coord, rpc, tmp_path)
    result = asyncio.run(call)
    assert result.status == "unknown"
    assert not coord.store.list_artifacts(matter_id="M1")


@pytest.mark.parametrize("goal", ["帮我生成 other.pptx", "帮我生成 deck.pptx 和 appendix.pptx"])
def test_specific_named_targets_must_match_and_be_complete(coord, tmp_path, goal):
    rpc = _Rpc([_item(**DECLARATION), _end(status="completed")])
    _, _, call = _start(coord, rpc, tmp_path, goal)
    result = asyncio.run(call)
    assert result.status == "unknown" and not result.artifacts


def test_two_verified_outputs(coord, tmp_path):
    rpc = _Rpc(
        [
            _item(**DECLARATION),
            _item(type="fileChange", changes=[{"path": "deck.pdf"}]),
            _end(status="completed"),
        ],
        files=("deck.pptx", "deck.pdf"),
    )
    _, _, call = _start(coord, rpc, tmp_path, "帮我生成 PPT 和 PDF")
    result = asyncio.run(call)
    assert result.status == "completed" and len(result.artifacts) == 2


def test_replaced_task_beats_old_terminal_and_does_not_get_overwritten(coord, tmp_path):
    async def run():
        rpc = _Rpc([])
        _, task, call = _start(coord, rpc, tmp_path)
        pending = asyncio.create_task(call)
        await rpc.started.wait()
        coord.store.upsert_task(replace(task, run_id="R2", status="running"))
        rpc.queue.put_nowait(_item(**DECLARATION))
        rpc.queue.put_nowait(_end(status="completed"))
        result = await pending
        assert not result.artifacts and not coord.store.list_artifacts(matter_id="M1")
        assert coord.store.get_task(task.task_id).run_id == "R2"
        assert coord.store.get_engine_run(task.run_id).status == "interrupted"

    asyncio.run(run())


def test_stop_during_transport_close_prevents_publication(monkeypatch, tmp_path):
    async def run():
        agent, ws, engine = _text_agent(monkeypatch, tmp_path)
        rpc = _Rpc([_item(**DECLARATION), _end(status="completed")])
        rpc.close = AsyncMock(side_effect=agent.cancel_tools)
        engine._client_factory = lambda wd: rpc
        try:
            await agent.run_text_once(GOAL)
            rpc.close.assert_awaited_once()
            assert not any(m["type"] in ("say", "error") for m in ws.messages)
            assert not agent.s.coordinator.store.list_artifacts()
            (saved,) = agent.s.coordinator.store.list_tasks()
            assert saved.status == "interrupted"
            assert agent.s._active_slow_brain_task is None
            assert not agent.adapter.turn_texts
        finally:
            await agent.close()

    asyncio.run(run())


def test_early_readonly_rejection_never_probes(monkeypatch, tmp_path):
    async def run():
        agent, ws, engine = _text_agent(monkeypatch, tmp_path)
        engine.probe = AsyncMock()
        try:
            agent.s.readonly_mode = True
            reply, status = await agent._try_codex_slow_brain(
                GOAL, authority=agent._capture_authority(), text_input=True
            )
            assert (reply, status) == (None, "none")
            engine.probe.assert_not_awaited()
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["before_start", "after_start", "before_finish"])
def test_incomplete_or_mismatched_rpc_ids_do_not_attest_delivery(coord, tmp_path, stage):
    class IncompleteRpc(_Rpc):
        async def request(self, method, params, *, timeout):
            reply = await super().request(method, params, timeout=timeout)
            if stage == "before_start" and method == "thread/start":
                return {"thread": {"id": 7}}
            if stage == "after_start" and method == "turn/start":
                return {"turn": {}}
            return reply

    terminal = _end(status="completed")
    if stage == "before_finish":
        terminal["params"]["turn"].pop("id")
    rpc = IncompleteRpc([_item(**DECLARATION), terminal, None])
    _, _, call = _start(coord, rpc, tmp_path)
    result = asyncio.run(call)
    assert not result.artifacts and result.evidence_state == EvidenceState.UNKNOWN


def test_only_authorized_resume_creates_a_new_owned_version(monkeypatch, tmp_path):
    async def run():
        agent, ws, engine = _text_agent(monkeypatch, tmp_path)
        agent.s.set_memory("", enabled=True)
        coord = agent.s.coordinator
        coord.store.upsert_matter(matter_id="M", title="季度项目")
        coord.set_current_matter("M")
        first = _Rpc([_item(**DECLARATION), _end(status="completed")])
        second = _Rpc([_item(**DECLARATION), _end(status="completed")])
        clients = iter([first, second])
        engine._client_factory = lambda wd: next(clients)
        try:
            await agent.run_text_once(GOAL)
            (old,) = coord.store.list_tasks()
            await agent.run_text_once("帮我修改季度汇报 PPT")
            (new,) = coord.store.list_tasks()
            assert new.task_id == old.task_id and new.run_id != old.run_id
            assert new.status == "completed"
            assert second.requests == ["thread/resume", "turn/start"]
            assert coord.store.get_artifact("A1").version == 2
            assert coord.store.get_engine_run(old.run_id).transcript[-1]["artifacts"] == ["A1@1"]
            assert coord.store.get_engine_run(new.run_id).transcript[-1]["artifacts"] == ["A1@2"]
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("name", ["scratch.tmp", "draft.unknown", "summary", "notes.txt"])
def test_an_unknown_or_irrelevant_file_cannot_prove_script_delivery(coord, tmp_path, name):
    rpc = _Rpc([_item(type="fileChange", path=name), _end(status="completed")], files=(name,))
    _, _, call = _start(coord, rpc, tmp_path, "帮我写一个脚本")
    result = asyncio.run(call)
    assert result.status == "unknown" and not result.artifacts


def test_revocation_while_checking_files_prevents_registration(monkeypatch, coord, tmp_path):
    async def run():
        rpc = _Rpc([_item(**DECLARATION), _end(status="completed")])
        engine, task, call = _start(coord, rpc, tmp_path)
        loop = asyncio.get_running_loop()
        original = Path.open

        def stop_while_hashing(path, mode="r", *args, **kwargs):
            if mode == "rb" and path == tmp_path / "deck.pptx":
                loop.call_soon_threadsafe(engine.tool_gate.revoke_run, task.run_id)
            return original(path, mode, *args, **kwargs)

        monkeypatch.setattr(Path, "open", stop_while_hashing)
        result = await call
        assert result.status == "interrupted"
        assert not coord.store.list_artifacts(matter_id="M1")

    asyncio.run(run())


@pytest.mark.parametrize("suffix", [".docx", ".xlsx", ".pptx", ".pdf"])
@pytest.mark.parametrize("shape", ["valid", "text", "empty_package", "wrong_type"])
def test_evidence_requires_real_document_structure(coord, tmp_path, suffix, shape):
    from zipfile import ZipFile

    name = "report" + suffix

    class DocumentRpc(_Rpc):
        async def request(self, method, params, *, timeout):
            response = await super().request(method, params, timeout=timeout)
            if method == "turn/start" and shape != "valid":
                file = self.cwd / name
                if shape == "text":
                    file.write_text("renamed plain text")
                elif shape == "wrong_type":
                    file.write_bytes(document_bytes(".docx" if suffix != ".docx" else ".xlsx"))
                elif suffix == ".pdf":
                    file.write_bytes(b"%PDF-1.7\n%%EOF\n")
                else:
                    with ZipFile(file, "w") as archive:
                        archive.writestr("[Content_Types].xml", "<Types/>")
                        archive.writestr("_rels/.rels", "<Relationships/>")
            return response

    rpc = DocumentRpc([_item(type="artifactDelivered", path=name), _end(status="completed")], files=(name,))
    _, _, call = _start(coord, rpc, tmp_path, f"帮我生成 {name}")
    result = asyncio.run(call)
    assert result.status == ("completed" if shape == "valid" else "unknown")
    assert bool(result.artifacts) == (shape == "valid")


@pytest.mark.parametrize(
    "goal,files,expected",
    [
        ("帮我制作「季度 汇报.pptx」与「全年 汇报.pptx」", ("季度 汇报.pptx",), "unknown"),
        ("帮我制作“季度 汇报.pptx”和“全年 汇报.pptx”", ("季度 汇报.pptx", "全年 汇报.pptx"), "completed"),
        ('帮我制作 "sales team.pptx" 与 "sales total.pptx"', ("sales team.pptx",), "unknown"),
        ("根据 PDF 制作 Excel", ("report.xlsx",), "completed"),
        ("根据 PDF 制作 Excel", ("report.pdf",), "unknown"),
        ("把年度 PPT 导出为 PDF", ("report.pdf",), "completed"),
    ],
)
def test_only_the_requested_output_names_and_types_count(coord, tmp_path, goal, files, expected):
    events = [_item(type="artifactDelivered", path=name) for name in files]
    rpc = _Rpc([*events, _end(status="completed")], files=files)
    _, _, call = _start(coord, rpc, tmp_path, goal)
    result = asyncio.run(call)
    assert result.status == expected
    assert bool(result.artifacts) == (expected == "completed")


@pytest.mark.parametrize("switch,cancel", [(True, False), (False, False), (True, True), (False, True)])
def test_closed_store_during_handoff_never_masks_cancellation(monkeypatch, tmp_path, switch, cancel):
    async def run():
        agent, _, _ = _text_agent(monkeypatch, tmp_path)
        original = agent.s.coordinator
        detached = ConversationCoordinator(AgentOSStore())
        agent.s.coordinator = detached
        agent.s.context_views = ContextViewBuilder(detached)
        monkeypatch.setattr(agent, "_sync_agent_os_store", lambda: None)

        class RetiringRpc(_Rpc):
            async def request(self, method, params, *, timeout):
                response = await super().request(method, params, timeout=timeout)
                if method == "turn/start":
                    detached.store.close()
                    if switch:
                        agent.s.coordinator = original
                    if cancel:
                        raise asyncio.CancelledError
                return response

        rpc = RetiringRpc([_item(**DECLARATION), _end(status="completed")])
        engine = agent.s.slow_brain_engine = CodexSlowBrainEngine(detached, client_factory=lambda wd: rpc)
        try:
            call = agent._try_codex_slow_brain(GOAL, authority=agent._capture_authority(), text_input=True)
            if cancel:
                with pytest.raises(asyncio.CancelledError):
                    await call
            else:
                assert await call == (None, "cancelled")
            assert rpc.requests.count("turn/start") == 1
            assert not engine._active_clients
            assert agent.s._active_slow_brain_task is None
            assert not original.store.list_tasks()
        finally:
            agent.s.coordinator = original
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "goal,files,complete",
    [
        ("帮我生成一份 PPT 并输出一份 PDF", ("only.pdf",), False),
        ("帮我生成一份 PPT 并输出一份 PDF", ("deck.pptx", "copy.pdf"), True),
        ("帮我生成一个 Excel 表格，再制作汇报 PPT", ("deck.pptx",), False),
        ("帮我生成一个 Excel 表格，再制作汇报 PPT", ("sheet.xlsx", "deck.pptx"), True),
        ("帮我做两份PPT", ("deck.pptx",), False),
        ("帮我做两份PPT", ("deck.pptx", "second.pptx"), True),
        ("生成两个 CSV 文件", ("first.csv",), False),
        ("生成两个 CSV 文件", ("first.csv", "second.csv"), True),
        ("帮我生成 2 份 PPT 和 1 份 PDF", ("deck.pptx", "copy.pdf", "extra.pdf"), False),
        ("帮我生成 2 份 PPT 和 1 份 PDF", ("deck.pptx", "second.pptx", "copy.pdf"), True),
        ("帮我做两页 PPT", ("deck.pptx",), True),
        ("根据 PDF 内容生成一份 Excel 表", ("sheet.xlsx",), True),
        ("帮我写两份 PPT 并制作一份 PPT", ("deck.pptx", "second.pptx"), False),
        ("帮我写两份 PPT 并制作一份 PPT", ("deck.pptx", "second.pptx", "third.pptx"), True),
        ("帮我做几份 PPT", ("deck.pptx",), False),
        ("用 Codex 把年度 PPT 导出为一份 PDF", ("copy.pdf",), True),
    ],
)
def test_live_text_requires_every_output_and_requested_count(monkeypatch, tmp_path, goal, files, complete):
    async def run():
        agent, ws, engine = _text_agent(monkeypatch, tmp_path)
        events = [_item(type="fileChange", path=name) for name in files]
        rpc = _Rpc([*events, _end(status="completed")], files=files)
        engine._client_factory = lambda wd: rpc
        try:
            await agent.run_text_once(goal)
            assert rpc.requests.count("turn/start") == 1
            agent._try_slow_brain_qa.assert_not_awaited()
            assert not agent.adapter.turn_texts
            store = agent.s.coordinator.store
            (saved,) = store.list_tasks()
            assert saved.status == ("completed" if complete else "unknown")
            assert store.get_engine_run(saved.run_id).status == saved.status
            assert len(store.list_artifacts()) == (len(files) if complete else 0)
            replies = [m for m in ws.messages if m["type"] in ("say", "error")]
            assert [m["type"] for m in replies] == (["say"] if complete else ["error"])
            if not complete:
                assert replies[0]["data"]["terminal"]
        finally:
            await agent.close()

    asyncio.run(run())


OUTLINE = (
    "# 季度汇报大纲\n"
    "- 第1页 回顾本季度的产品发布，列出三项主要里程碑与责任团队。\n"
    "- 第2页 比较计划和实际完成的工作，说明影响进度的两个原因。\n"
    "- 第3页 给出下季度工作安排、主要风险和需要协调的事项。"
)


@pytest.mark.parametrize(
    "phase,text,terminal,expected",
    [
        ("final_answer", OUTLINE, _end(status="completed"), "incomplete"),
        ("commentary", OUTLINE, _end(status="completed"), "unknown"),
        ("final_answer", OUTLINE, _end(), "unknown"),
        ("final_answer", OUTLINE, _end(status="completed", id="old"), "unknown"),
        ("final_answer", OUTLINE, _end(status="completed", error={}), "failed"),
        ("final_answer", OUTLINE, _end(status="denied"), "denied"),
        ("final_answer", OUTLINE, _end(status="timeout"), "timeout"),
        ("final_answer", OUTLINE, _end(status="interrupted"), "interrupted"),
        ("final_answer", "缺少 python-pptx 依赖，无法生成 PPT 文件。", _end(status="completed"), "unknown"),
    ],
)
def test_outline_needs_a_clean_terminal_and_never_signals_delivery(
    monkeypatch, tmp_path, phase, text, terminal, expected
):
    async def run():
        agent, ws, engine = _text_agent(monkeypatch, tmp_path)
        agent.s.record_fastbrain_task = AsyncMock()
        agent._codex_visible_output_dir = tmp_path / "visible"
        rpc = _Rpc(
            [
                {"method": "item/started", "params": {"item": {"type": "reasoning"}}},
                {"method": "item/agentMessage/delta", "params": {"delta": "未采用的回答"}},
                _item(type="agentMessage", phase=phase, text=text),
                terminal,
                _item(**DECLARATION),
                _end(status="completed"),
            ],
            files=(),
        )
        engine._client_factory = lambda wd: rpc
        try:
            await agent.run_text_once(GOAL)
            assert rpc.requests.count("turn/start") == 1 and not agent.adapter.turn_texts
            agent._try_slow_brain_qa.assert_not_awaited()
            agent.s.record_fastbrain_task.assert_not_awaited()
            assert not agent.context.dialogue_history and not agent._codex_visible_output_dir.exists()
            assert not any(m["type"] in ("say", "computer.commands") for m in ws.messages)
            events = [m for m in ws.messages if m["type"] in ("live.transcript", "error")]
            assert [m["type"] for m in events] == ["live.transcript"] * 3 + ["error"]
            assert all(m["data"]["final"] is False for m in events[:-1])
            error = events[-1]["data"]
            assert error["terminal"] and "未采用" not in str(events) and "python-pptx" not in str(events)
            assert (OUTLINE in error["message"]) == (expected == "incomplete")
            if expected == "incomplete":
                assert "未能直接生成文件" in error["message"]
                assert agent.context.primary_goal.status == "incomplete"
            store = agent.s.coordinator.store
            (task,) = store.list_tasks()
            run = store.get_engine_run(task.run_id)
            assert run.status == task.status == expected
            assert task.evidence_state != EvidenceState.VERIFIED
            assert run.transcript[-1]["artifacts"] == []
            assert not store.list_artifacts() and not store.list_events(kinds=("assistant_reply",))
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("late", [False, True])
def test_voice_outline_is_partial_and_does_not_suppress_the_next_turn(monkeypatch, tmp_path, late):
    from freefall.live.qwen_native_vad import NativeVoiceTurn
    from test_qwen_native_vad import SILENCE, VOICE, _native_live, _NativeVadPeer, _until

    async def run():
        if late:
            original = NativeVoiceTurn.iter_deltas

            async def late_transcript(turn, **kwargs):
                async for delta in original(turn, **kwargs):
                    yield delta
                if not turn.transcript:
                    turn.transcript = GOAL

            monkeypatch.setattr(NativeVoiceTurn, "iter_deltas", late_transcript)
        followup = {"transcript": "第四季度从几月开始？", "reply": "done 第四季度从十月开始。\n"}
        peers = [
            _NativeVadPeer(
                vad_replies=[{"transcript": "" if late else GOAL, "reply": "done 未采用的回答\n"}, followup]
            ),
            _NativeVadPeer(vad_replies=[followup]),
        ]
        async with _native_live(monkeypatch, peers) as (agent, client, mic, _dial):
            agent._sync_agent_os_store()
            rpc = _Rpc(
                [_item(type="agentMessage", phase="final_answer", text=OUTLINE), _end(status="completed")], files=()
            )
            _attach(agent, tmp_path, CodexSlowBrainEngine(agent.s.coordinator, client_factory=lambda wd: rpc))
            agent._trace = Mock(wraps=agent._trace)
            await mic.feed(12, VOICE)
            await _until(lambda: agent.turn is not None and agent.turn.done())
            agent._trace.assert_any_call("turn_end", status="incomplete")
            assert not agent.context.dialogue_history and not client.commands
            assert not any(m["type"] in ("error", "say") for m in client.all_events)
            progress, partial = [m["data"] for m in client.all_events if m["type"] == "live.transcript"]
            assert progress["final"] is partial["final"] is False
            assert OUTLINE in partial["text"] and "未能直接生成文件" in partial["text"]
            assert not any("未采用" in a for a in client.answers)
            assert not agent.s.coordinator.store.list_artifacts()
            agent._try_slow_brain_qa.assert_not_awaited()
            # The fake VAD needs a fresh onset for a second utterance on a warm socket.
            peers[0]._vad_triggered = False
            peers[0]._buf_bytes = 0
            await mic.feed(12, SILENCE)
            await mic.feed(12, VOICE)
            await _until(lambda: agent.stats["turns"] == 2 and agent.turn.done())
            assert client.answers[2:] == ["第四季度从十月开始。"]
            assert [r.assistant_text for r in agent.context.dialogue_history] == client.answers[2:]
            assert rpc.requests.count("turn/start") == 1
            assert not any(e["type"] == "response.create" for p in peers for e in p.sent)

    asyncio.run(run())


def test_bare_request_asks_once_and_uses_followup_topic(monkeypatch, tmp_path):
    async def run():
        agent, ws, engine = _text_agent(monkeypatch, tmp_path)
        rpc = _Rpc([_item(**DECLARATION), _end(status="completed")])
        engine._client_factory = lambda wd: rpc
        try:
            await agent.run_text_once("做个PPT")
            assert not rpc.requests and agent._awaiting_ask_reply
            assert agent.context.primary_goal.status == "asked"
            (question,) = [m["data"] for m in ws.messages if m["type"] == "say"]
            assert question["kind"] == "question" and "主题" in question["text"]
            await agent.run_text_once("主题是季度进展")
            assert rpc.requests.count("turn/start") == 1
            (saved,) = agent.s.coordinator.store.list_tasks()
            assert saved.goal == "做个PPT，主题是季度进展" and saved.status == "completed"
            assert not agent._pending_codex_ask_query and not agent.adapter.turn_texts
            agent._try_slow_brain_qa.assert_not_awaited()
            assert [m["type"] for m in ws.messages if m["type"] in ("say", "live.transcript")] == [
                "say",
                "live.transcript",
                "say",
            ]
        finally:
            await agent.close()

    asyncio.run(run())


def test_a_previous_deck_is_not_redelivered_or_copied_again(monkeypatch, tmp_path):
    async def run():
        agent, ws, engine = _text_agent(monkeypatch, tmp_path)
        visible = agent._codex_visible_output_dir = tmp_path / "visible"
        first = _Rpc([_item(**DECLARATION), _end(status="completed")])
        second = _Rpc([_item(**DECLARATION), _end(status="completed")], files=())
        clients = iter([first, second])
        engine._client_factory = lambda wd: next(clients)
        try:
            await agent.run_text_once(GOAL)
            (artifact,) = agent.s.coordinator.store.list_artifacts()
            original = (visible / "deck.pptx").read_bytes()
            assert original == Path(artifact.location).read_bytes()
            ws.messages.clear()
            await agent.run_text_once(GOAL)
            assert first.cwd == second.cwd and second.requests.count("turn/start") == 1
            assert not any(m["type"] in ("say", "computer.commands") for m in ws.messages)
            (error,) = [m["data"] for m in ws.messages if m["type"] == "error"]
            assert error["terminal"] and "deck.pptx" not in error["message"]
            assert agent.s.coordinator.store.list_artifacts() == [artifact]
            assert list(visible.iterdir()) == [visible / "deck.pptx"]
            assert (visible / "deck.pptx").read_bytes() == original
            assert not agent.adapter.turn_texts
            agent._try_slow_brain_qa.assert_not_awaited()
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("block", ["none", "superseded", "stop", "readonly", "changed_scope"])
def test_progress_is_scoped_to_only_the_live_file_attempt(monkeypatch, tmp_path, block):
    async def run():
        agent, ws, engine = _text_agent(monkeypatch, tmp_path)
        store = agent.s.coordinator.store
        callbacks = []
        visible = agent._codex_visible_output_dir = tmp_path / "visible"

        async def start(task, view, *, workdir, progress_callback, **kwargs):
            callbacks.append(progress_callback)
            await progress_callback({"summary": "正在写入成稿文件…"})
            await progress_callback({"summary": "其他任务", "task_id": "other"})
            await progress_callback({"summary": "其他轮次", "run_id": "other"})
            if block == "superseded":
                store.upsert_task(replace(task, run_id="new", status="running"))
            elif block == "stop":
                agent._interrupt_for_voice(stop=True)
            elif block == "readonly":
                agent.s.readonly_mode = True
            elif block == "changed_scope":
                agent.s._frame_generation += 1
            if block != "none":
                await progress_callback({"summary": "失效进度"})
            return EngineTaskResult(
                task.task_id, task.run_id, "thread", "completed", OUTLINE, evidence_state=EvidenceState.VERIFIED
            )

        engine.start_task = AsyncMock(side_effect=start)
        try:
            if block == "stop":
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.create_task(agent.run_text_once(GOAL))
            else:
                await agent.run_text_once(GOAL)
            engine.start_task.assert_awaited_once()
            await callbacks[0]({"summary": "迟到进度"})
            messages = [m["data"] for m in ws.messages if m["type"] == "live.transcript"]
            assert len(messages) == 2 and all(d["final"] is False for d in messages)
            assert "正在整理内容与排版" in messages[0]["text"] and messages[1]["text"] == "正在写入成稿文件…"
            assert not agent.adapter.turn_texts and not agent._in_background_slow_brain
            assert not visible.exists() and not store.list_artifacts()
            assert not any(m["type"] in ("say", "computer.commands") for m in ws.messages)
            errors = [m["data"]["message"] for m in ws.messages if m["type"] == "error"]
            assert any(OUTLINE in message for message in errors) == (block == "none")
            if block == "superseded":
                (saved,) = store.list_tasks()
                assert saved.run_id == "new" and saved.status == "running"
        finally:
            await agent.close()

    asyncio.run(run())


def test_visible_copy_skips_existing_names_including_dangling_links(monkeypatch, tmp_path):
    async def run():
        agent, ws, engine = _text_agent(monkeypatch, tmp_path)
        visible = agent._codex_visible_output_dir = tmp_path / "visible"
        visible.mkdir()
        (visible / "deck.pptx").write_bytes(b"previous")
        elsewhere = tmp_path / "not-a-destination"
        try:
            try:
                (visible / "deck_2.pptx").symlink_to(elsewhere)
            except OSError:
                pytest.skip("symlinks unavailable")
            rpc = _Rpc([_item(**DECLARATION), _end(status="completed")])
            engine._client_factory = lambda wd: rpc
            await agent.run_text_once(GOAL)
            assert not elsewhere.exists() and (visible / "deck_2.pptx").is_symlink()
            assert (visible / "deck.pptx").read_bytes() == b"previous"
            assert (visible / "deck_3.pptx").read_bytes() == (rpc.cwd / "deck.pptx").read_bytes()
            (reply,) = [m["data"]["text"] for m in ws.messages if m["type"] == "say"]
            assert "deck_3.pptx" in reply
        finally:
            await agent.close()

    asyncio.run(run())
