"""Only an authorized view read can fail a Live turn. No real device, engine or provider is used."""

from __future__ import annotations

import asyncio
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from freefall.live import qwen_direct
from freefall.live.qwen_direct import TURN_STORE_ERROR, QwenDirectLiveAgent
from test_qwen_live_text_input import _StubAdapter, _make_session


def _agent(monkeypatch):
    session, ws = _make_session(monkeypatch)
    session._client_memory_enabled = True
    adapter = _StubAdapter(["done 已恢复\n"])
    agent = QwenDirectLiveAgent(session, adapter=adapter, db_path=":memory:", idle_disconnect_s=None)
    agent._sync_agent_os_store()
    coord = session.coordinator
    coord.store.upsert_matter(matter_id="A", title="合成测试")
    coord.set_current_matter("A")
    return agent, adapter, ws


def _engine():
    return SimpleNamespace(
        _client_factory=object(),
        probe=AsyncMock(return_value=SimpleNamespace(installed=True, callable=True)),
        start_task=AsyncMock(
            return_value=SimpleNamespace(
                status="cancelled", evidence_state=SimpleNamespace(value="planned"), artifacts=()
            )
        ),
        resume_task=AsyncMock(),
    )


def _assert_stopped(agent, adapter, ws, caplog):
    errors = [m["data"] for m in ws.messages if m["type"] == "error"]
    assert errors == [{"code": "task", "message": TURN_STORE_ERROR, "category": "task", "terminal": True}]
    assert "synthetic-private-marker" not in str(ws.messages) + repr(agent.stats) + caplog.text
    assert not any(m["type"] in ("computer.commands", "say") for m in ws.messages)
    assert not adapter.turn_texts
    assert not agent._busy and not agent.context._turn_sensitive and not agent.context._turn_sensitive_secret


@pytest.mark.parametrize("failure", [sqlite3.ProgrammingError, sqlite3.OperationalError, OSError, ValueError])
@pytest.mark.parametrize("route", ["fast", "longform", "file"])
def test_context_read_failure_precedes_model_task_and_input(monkeypatch, caplog, route, failure):
    async def run():
        agent, adapter, ws = _agent(monkeypatch)
        s = agent.s
        s._qwen_text_agent = agent
        slow = AsyncMock(return_value="合成长答")
        engine = s.slow_brain_engine = _engine()
        monkeypatch.setattr(qwen_direct, "run_slow_brain_answer", slow)
        monkeypatch.setattr(agent, "_resolve_slow_brain", lambda: object())
        monkeypatch.setattr(qwen_direct, "is_slow_brain_qa_intent", lambda query: query.startswith("只读"))
        store = s.coordinator.store
        owner, method, query = {
            "fast": (store, "latest_action_evidence", "点击中间的蓝色按钮"),
            "longform": (s.coordinator, "resolve_artifact_reference", "只读总结当前页面"),
            "file": (store, "list_authorized_engine_runs", "帮我做一份年度总结 PPT"),
        }[route]
        fail = Mock(side_effect=failure("synthetic-private-marker"))
        try:
            with monkeypatch.context() as patch:
                patch.setattr(owner, method, fail)
                await agent.run_text_once(query)
            fail.assert_called_once()
            _assert_stopped(agent, adapter, ws, caplog)
            slow.assert_not_awaited()
            engine.start_task.assert_not_awaited()
            engine.resume_task.assert_not_awaited()
            assert not store.current_tasks("A") and s._active_slow_brain_task is None
            await agent.run_text_once("请回复已恢复")
            assert len(adapter.turn_texts) == 1
            assert sum(m["type"] == "error" for m in ws.messages) == 1
        finally:
            await s.close()

    asyncio.run(run())


def test_prestreamed_failure_discards_audio_and_releases_turn(monkeypatch, caplog):
    async def run():
        agent, adapter, ws = _agent(monkeypatch)
        retired = AsyncMock()
        monkeypatch.setattr(agent, "_retire_prestreamed_audio", retired)
        fail = Mock(side_effect=OSError("synthetic-private-marker"))
        monkeypatch.setattr(agent.s.coordinator.store, "list_recent_events", fail)
        try:
            await agent._run_utterance(bytes(960), local_transcript="点击中间的蓝色按钮", prestreamed_audio=True)
            _assert_stopped(agent, adapter, ws, caplog)
            retired.assert_awaited_once()
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


def test_failed_read_leaves_live_consumer_ready_for_next_request(monkeypatch, caplog):
    async def run():
        agent, adapter, ws = _agent(monkeypatch)
        agent.s.live = agent
        await agent.start()
        observed = asyncio.Queue()
        original = agent._run_utterance

        async def track(*args, **kwargs):
            try:
                await original(*args, **kwargs)
            finally:
                observed.put_nowait(asyncio.current_task())

        async def completed_turn():
            async with asyncio.timeout(2):
                task = await observed.get()
                await task

        monkeypatch.setattr(agent, "_run_utterance", track)
        try:
            with monkeypatch.context() as patch:
                patch.setattr(
                    agent.s.coordinator.store,
                    "context_epoch",
                    Mock(side_effect=sqlite3.ProgrammingError("synthetic-private-marker")),
                )
                assert agent.submit_text("点击中间的蓝色按钮")
                await completed_turn()
            _assert_stopped(agent, adapter, ws, caplog)
            assert not agent.worker_failed and agent.submit_text("请回复已恢复")
            await completed_turn()
            assert not agent._worker.done() and len(adapter.turn_texts) == 1
            assert sum(m["type"] == "error" for m in ws.messages) == 1
        finally:
            await agent.s.close()

    asyncio.run(run())


def test_file_preparation_cannot_bypass_disabled_history(monkeypatch):
    async def run():
        agent, _, ws = _agent(monkeypatch)
        s = agent.s
        s._client_memory_enabled = False
        engine = s.slow_brain_engine = _engine()

        def forbidden(*args, **kwargs):
            pytest.fail("file preparation read disabled history")

        try:
            with monkeypatch.context() as patch:
                patch.setattr(s.coordinator, "resolve_artifact_reference", forbidden)
                for name in ("list_artifacts", "list_authorized_engine_runs", "list_tasks"):
                    patch.setattr(s.agent_os_store, name, forbidden)
                await agent._try_codex_slow_brain(
                    "帮我做一份年度总结 PPT", authority=agent._capture_authority(), text_input=True
                )
            engine.start_task.assert_awaited_once()
            engine.resume_task.assert_not_awaited()
            assert not any(m["type"] == "error" for m in ws.messages)
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_native_read_failure_cancels_only_this_turn(monkeypatch, caplog):
    from freefall.live.qwen_native_vad import NativeVoiceTurn

    async def run():
        agent, adapter, ws = _agent(monkeypatch)
        native = NativeVoiceTurn(
            authority=agent._capture_authority(),
            key=(1, "test"),
            onset_ts=0.0,
            barge_in=False,
            onset_rms=1500.0,
            transcript="点击中间的蓝色按钮",
            raw_frame=agent.s.ring.newest(),
        )
        monkeypatch.setattr(
            agent.s.coordinator.store, "latest_action_evidence", Mock(side_effect=OSError("synthetic-private-marker"))
        )
        try:
            await agent._run_utterance(bytes(960), native_vad_turn=native)
            _assert_stopped(agent, adapter, ws, caplog)
            assert native.cancel_event.is_set()
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


def test_error_in_typed_request_preparation_uses_terminal_task_error(monkeypatch, caplog):
    async def run():
        agent, adapter, ws = _agent(monkeypatch)
        s = agent.s
        s._qwen_text_agent = agent
        s._qwen_text_scope = (agent.spec, s.mode, s.voice_session_id, s.memory_on)
        try:
            with monkeypatch.context() as patch:
                patch.setattr(s.agent_os_store, "list_tasks", Mock(side_effect=ValueError("synthetic-private-marker")))
                await (await s.start_qwen_text("请回复已恢复", agent.spec))
            _assert_stopped(agent, adapter, ws, caplog)
            assert not adapter.opens
            await (await s.start_qwen_text("请回复已恢复", agent.spec))
            assert len(adapter.turn_texts) == 1 and not s.turn_busy()
        finally:
            await s.close()

    asyncio.run(run())


def test_provider_failure_is_not_classified_as_a_storage_failure(monkeypatch):
    async def run():
        agent, _, ws = _agent(monkeypatch)
        monkeypatch.setattr(agent, "_resolve_slow_brain", lambda: object())
        monkeypatch.setattr(qwen_direct, "is_slow_brain_qa_intent", lambda query: True)
        failure = OSError("synthetic provider failure")
        monkeypatch.setattr(qwen_direct, "run_slow_brain_answer", AsyncMock(side_effect=failure))
        try:
            with pytest.raises(OSError) as caught:
                await agent.run_text_once("只读总结当前页面")
            assert caught.value is failure
            assert not agent.turn_store_failed
            assert not any(m["type"] == "error" for m in ws.messages)
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


def test_closed_live_store_is_a_turn_error_even_when_a_retained_view_is_empty(monkeypatch, caplog):
    async def run():
        agent, adapter, ws = _agent(monkeypatch)
        try:
            views = agent.s.context_views
            agent.context.store.close()
            assert not views.build_fast_brain_view(query_text="旧引用").privacy_epoch
            await agent._run_utterance(None, "点击中间的蓝色按钮", text_input=True)
            _assert_stopped(agent, adapter, ws, caplog)
        finally:
            await agent.close()
            await agent.s.close()

    asyncio.run(run())


def test_busy_local_task_store_does_not_block_the_worker_or_forget_constraints(monkeypatch, caplog):
    import threading

    from freefall.stardive.agent_os.models import RuleScope, TaskRecord

    async def run():
        agent, adapter, ws = _agent(monkeypatch)
        s = agent.s
        s._client_memory_enabled = None
        coord = s.coordinator
        store = coord.store
        task = store.upsert_task(TaskRecord("T", "A", "current", "running", run_id="now"))
        store.upsert_rule(scope_kind=RuleScope.TASK, scope_id="T", rule_key="format", value="本轮任务约束")
        entered, release = threading.Event(), threading.Event()

        def hold_writer():
            with store.cold_store._lock:
                entered.set()
                return release.wait(2)

        holder = asyncio.create_task(asyncio.to_thread(hold_writer))
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            try:
                await agent._run_utterance(None, "检查当前任务", text_input=True)
            finally:
                release.set()
            assert await holder, "the event loop waited for a busy store"
            _assert_stopped(agent, adapter, ws, caplog)
            brief = s.context_views.build_slow_brain_view(task=task, raw_utterance="检查进度", intent_hint="")
            assert "本轮任务约束" in brief.brief_text
            await agent._run_utterance(None, "检查当前任务", text_input=True)
            assert len(adapter.turn_texts) == 1 and "T [running/" in adapter.turn_texts[0]
        finally:
            release.set()
            await holder
            await agent.close()
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("change", "available"),
    [
        (case, ready)
        for case in ("matter", "forget", "no_epoch", "pending", "orphan", "fault")
        for ready in (True, False)
    ]
    + [("zero", True), ("mismatch", True)],
)
def test_file_probe_cannot_hand_a_stale_request_to_another_path(monkeypatch, change, available):
    from dataclasses import replace

    from freefall.stardive.agent_os.models import EvidenceState, TaskRecord

    async def run():
        agent, adapter, ws = _agent(monkeypatch)
        s = agent.s
        s._qwen_text_agent = agent
        coord, views = s.coordinator, s.context_views
        store = coord.store
        prior = store.upsert_task(
            TaskRecord(
                "first",
                "A",
                "earlier",
                "completed",
                run_id="old",
                engine_kind="codex",
                engine_thread_id="retained",
                evidence_state=EvidenceState.VERIFIED,
            )
        )
        engine = s.slow_brain_engine = _engine()

        async def probe():
            if change == "matter":
                coord.set_current_matter(None)
            elif change == "forget":
                store.forget_matter("A")
            elif change == "fault":
                monkeypatch.setattr(store, "privacy_epoch", Mock(side_effect=sqlite3.OperationalError("private-test")))
            elif change in {"no_epoch", "pending", "orphan"}:
                sql = {
                    "no_epoch": "DELETE FROM os_meta WHERE key='privacy_epoch'",
                    "pending": "UPDATE os_meta SET value='2' WHERE key='pending_purge_epoch'",
                    "orphan": "DELETE FROM os_matters WHERE matter_id='A'",
                }[change]
                with store.db:
                    store.db.execute(sql)
            else:
                original = views.build_slow_brain_view
                monkeypatch.setattr(
                    views,
                    "build_slow_brain_view",
                    lambda **kwargs: replace(original(**kwargs), privacy_epoch=0 if change == "zero" else 2),
                )
            return SimpleNamespace(installed=True, callable=available)

        engine.probe = AsyncMock(side_effect=probe)
        slow = AsyncMock(return_value=(None, "none"))
        monkeypatch.setattr(agent, "_try_slow_brain_qa", slow)
        try:
            result = await asyncio.gather(agent.run_text_once("帮我做一份年度总结 PPT"), return_exceptions=True)
            assert result == [None] or isinstance(result[0], asyncio.CancelledError)
            engine.probe.assert_awaited_once()
            engine.start_task.assert_not_awaited()
            engine.resume_task.assert_not_awaited()
            slow.assert_not_awaited()
            assert not adapter.turn_texts
            assert not any(m["type"] == "computer.commands" for m in ws.messages)
            assert not s._active_slow_brain_task and "private-test" not in str(ws.messages)
            if change in {"no_epoch", "pending", "fault", "zero", "mismatch", "orphan"}:
                assert [m["data"]["message"] for m in ws.messages if m["type"] == "error"] == [TURN_STORE_ERROR]
            if change != "forget":
                assert store.get_task("first") == prior
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("status", ["queued", "running", "awaiting_approval", "pending_verification"])
def test_file_probe_keeps_unfinished_task_versions(monkeypatch, status):
    from freefall.stardive.agent_os.models import EvidenceState, TaskRecord

    async def run():
        agent, _, _ = _agent(monkeypatch)
        s = agent.s
        engine = s.slow_brain_engine = _engine()
        store = s.coordinator.store
        prior = store.upsert_task(
            TaskRecord(
                "earlier",
                "A",
                "prior",
                status,
                run_id="old",
                engine_kind="codex",
                engine_thread_id="existing",
                evidence_state=EvidenceState.DISPATCHED,
            )
        )
        try:
            await agent._try_codex_slow_brain(
                "帮我做一份年度总结 PPT", authority=agent._capture_authority(), text_input=True
            )
            engine.start_task.assert_awaited_once()
            engine.resume_task.assert_not_awaited()
            assert store.get_task("earlier") == prior
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("difference", ["none", "run", "task", "type", "state", "revoked", "thread", "epoch"])
def test_a_thread_name_alone_does_not_authorize_overwriting_a_completed_task(monkeypatch, difference):
    from dataclasses import replace

    from freefall.stardive.agent_os.models import EngineRunRecord, EvidenceState, TaskRecord

    async def run():
        agent, adapter, ws = _agent(monkeypatch)
        s = agent.s
        s._qwen_text_agent = agent
        engine = s.slow_brain_engine = _engine()
        engine.resume_task.return_value = engine.start_task.return_value
        store = s.coordinator.store
        prior = store.upsert_task(
            TaskRecord(
                "work",
                "A",
                "draft",
                "completed",
                run_id="last",
                engine_kind="codex",
                engine_thread_id="shared-name",
                evidence_state=EvidenceState.VERIFIED,
            )
        )
        row = EngineRunRecord("last", "work", "A", "codex", "shared-name", "completed")
        changes = {
            "run": {"run_id": "different"},
            "task": {"task_id": "another"},
            "type": {"engine_kind": "other"},
            "state": {"status": "running"},
            "revoked": {"revoked": True},
            "thread": {"thread_id": "another"},
        }
        store.save_engine_run(replace(row, **changes.get(difference, {})))
        if difference == "epoch":
            with store.db:
                store.db.execute("UPDATE os_engine_runs SET privacy_epoch = 0 WHERE run_id = 'last'")
        try:
            await agent.run_text_once("帮我做一份年度总结 PPT")
            assert not adapter.turn_texts
            engine.start_task.assert_not_awaited()
            if difference == "none":
                engine.resume_task.assert_awaited_once()
            else:
                engine.resume_task.assert_not_awaited()
                assert store.get_task("work") == prior
                assert len([m for m in ws.messages if m["type"] == "error"]) == 1
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("route", ["fast", "longform"])
def test_live_turn_stops_if_authorization_changes_while_reading_rules(monkeypatch, route):
    async def run():
        agent, adapter, ws = _agent(monkeypatch)
        s = agent.s
        s._qwen_text_agent = agent
        slow = AsyncMock(return_value="合成长答")
        monkeypatch.setattr(qwen_direct, "run_slow_brain_answer", slow)
        monkeypatch.setattr(agent, "_resolve_slow_brain", lambda: object())
        monkeypatch.setattr(qwen_direct, "is_slow_brain_qa_intent", lambda query: query.startswith("只读"))
        query = "只读总结当前页面" if route == "longform" else "点击中间的蓝色按钮"
        store = s.coordinator.store
        original = store.list_rules
        reads = []

        def revoke(**kwargs):
            result = original(**kwargs)
            reads.append(kwargs["scope_kind"])
            s._client_memory_enabled = False
            return result

        try:
            with monkeypatch.context() as patch:
                patch.setattr(store, "list_rules", revoke)
                with pytest.raises(asyncio.CancelledError):
                    await agent.run_text_once(query)
            assert len(reads) == 1
            assert not agent._busy and not adapter.turn_texts
            slow.assert_not_awaited()
            assert not any(m["type"] in ("computer.commands", "say") for m in ws.messages)
            s._client_memory_enabled = True
            await agent.run_text_once("请回复已恢复")
            assert len(adapter.turn_texts) == 1
        finally:
            await s.close()

    asyncio.run(run())
