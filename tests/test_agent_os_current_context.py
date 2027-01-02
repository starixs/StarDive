"""Offline regressions for scoped tails, forward-only consolidation and session idleness."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest

from freefall.config import Config
from freefall.server.session import Session
from freefall.stardive.agent_os.context_view import ContextViewBuilder
from freefall.stardive.agent_os.conversation import ConversationCoordinator
from freefall.stardive.agent_os.models import TaskRecord
from freefall.stardive.agent_os.store import AgentOSStore


@pytest.fixture
def coord():
    with closing(AgentOSStore()) as store:
        store.upsert_matter(matter_id="A", title="Alpha")
        store.upsert_matter(matter_id="B", title="Beta")
        yield ConversationCoordinator(store, conversation_id="current")


def _event(store, kind="fact_update", *, matter="A", conversation="current", **payload):
    event = store.append_event(
        conversation_id=conversation, matter_id=matter, task_id=None, kind=kind, source="synthetic", payload=payload
    )
    assert event is not None
    return event.seq


def _views(coord):
    builder = ContextViewBuilder(coord)
    return builder.build_fast_brain_view(query_text="修订"), builder.build_longform_view(query_text="修订")


def _brief(coord):
    task = TaskRecord(task_id="T", matter_id="A", goal="修订", status="queued")
    return ContextViewBuilder(coord).build_slow_brain_view(task=task, raw_utterance="修订", intent_hint="")


@pytest.mark.parametrize("count", [1, 59, 60, 61, 120, 199, 200, 201])
def test_latest_facts_after_summary_are_ordered_and_bounded(coord, count):
    coord.set_current_matter("A")
    store = coord.store
    covered = _event(store, fact="already covered")
    assert store.update_matter_summary(
        "A", "initial", covered_seq=covered, expected_privacy_epoch=store.privacy_epoch()
    )
    expected = []
    for i in range(count):
        fact = f"revision-{i:03d}"
        seq = _event(store, fact=fact)
        expected.append(f"[最新事实 seq={seq}] {fact}")
    for _ in range(64):
        _event(store, "visual_drift_notice", note="unrelated")
        _event(store, matter="B", fact="other matter")
    fast, long = _views(coord)
    brief = _brief(coord)
    for view in (fast, long, brief):
        assert view.immediate_facts == tuple(expected[-60:])
    assert fast.prompt_tail_block.endswith("\n".join(expected[-10:]))
    assert long.context_block.endswith("\n".join(expected[-12:]))
    assert brief.summary_covered_seq == covered
    assert brief.brief_text.endswith("\n".join(expected[-60:]))


def test_latest_correction_and_withdrawal_follow_evidence(coord):
    coord.set_current_matter("A")
    for _ in range(61):
        _event(coord.store, fact="obsolete")
    _event(coord.store, "verified_edit_diff", summary="corrected")
    _event(coord.store, "action_evidence", action_summary="draft", evidence_state="unknown")
    _event(coord.store, "artifact_registered", ref="v2", title="replacement")
    coord.ingest_user_input("报价改为待定，撤回上一版。", explicit_matter_id="A")
    for view in (*_views(coord), _brief(coord)):
        edits = view.immediate_facts[-4:]
        assert "corrected" in edits[0]
        assert "draft -> unknown" in edits[1]
        assert "replacement" in edits[2]
        assert "撤回上一版" in edits[3]


@pytest.mark.parametrize("matter", ["A", None])
def test_recent_exchanges_filter_before_limiting(coord, matter):
    coord.set_current_matter(matter)
    expected = []
    for i in range(25):
        _event(coord.store, "user_input", matter="B", raw_text="unrelated")
        seq = _event(coord.store, "user_input", matter=matter, raw_text=f"question-{i}")
        expected.append((seq, "user", f"question-{i}"))
        seq = _event(coord.store, "assistant_reply", matter=matter, text=f"answer-{i}")
        expected.append((seq, "assistant", f"answer-{i}"))
    for _ in range(35):
        _event(coord.store, "user_input", matter="B", raw_text="other matter")
        _event(coord.store, "user_input", matter=matter, conversation="elsewhere", raw_text="other session")
        _event(coord.store, "user_input", matter="A" if matter is None else None, raw_text="wrong scope")
        _event(coord.store, "action_evidence", matter=matter, action_summary="non-dialogue")
    fast, long = _views(coord)
    for view, limit in ((fast, 8), (long, 10)):
        assert [(e["seq"], e["role"], e["text"]) for e in view.recent_exchanges] == expected[-limit:]


def _session(tmp_path, cold_store=None):
    cfg = Config(provider="fake", decider="local", stt="none")
    cfg.data_dir = str(tmp_path)
    session = Session(cfg)
    coord = session.ensure_agent_os(cold_store=cold_store, start_scheduler=False)
    session.set_memory("", enabled=True)
    coord.store.upsert_matter(matter_id="A", title="Alpha")
    return session


def test_finished_job_allows_forward_batches_without_force(tmp_path):
    async def run():
        session = _session(tmp_path)
        try:
            store = session.agent_os_store
            expected = [_event(store, fact=f"fact-{i}") for i in range(401)]
            pages = []

            def summarize(title, previous, events):
                pages.append([e["seq"] for e in events])
                return f"batch-{len(pages)}"

            session.consolidator._summarize_fn = summarize
            session.job = asyncio.create_task(asyncio.sleep(0))
            await session.job
            assert not session.turn_busy()
            scheduler = session.consolidator_scheduler
            for last in (199, 399, 400):
                assert await scheduler.run_once() == 1
                assert store.get_matter("A").summary_covered_seq == expected[last]
            assert await scheduler.run_once() == 0
            assert pages == [expected[:200], expected[200:400], expected[400:]]
        finally:
            await session.close()

    asyncio.run(run())


@pytest.mark.parametrize("state", ["job", "live", "queued", "acting", "stopping", "slow", "disabled"])
def test_unavailable_session_does_not_consolidate(tmp_path, state):
    async def run():
        session = _session(tmp_path)
        pending = asyncio.create_task(asyncio.Event().wait())
        try:
            _event(session.agent_os_store, fact="pending")

            def unexpected(*args):
                pytest.fail("summary attempted while session unavailable")

            session.consolidator._summarize_fn = unexpected
            scheduler = session.consolidator_scheduler
            if state == "job":
                session.job = pending
            elif state == "live":
                session.live = SimpleNamespace(_active_turn=pending)
            elif state == "queued":
                session.live = SimpleNamespace(_has_queued_task=lambda: True)
            elif state == "slow":
                session._active_slow_brain_task = object()
            elif state == "disabled":
                session.set_memory("", enabled=False)
            else:
                setattr(session, state, True)
            assert await scheduler.run_once() == 0
        finally:
            session.live = session.job = session._active_slow_brain_task = None
            session.acting = session.stopping = False
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            await session.close()

    asyncio.run(run())


def test_one_upper_bound_excludes_events_appended_between_reads(coord, monkeypatch):
    coord.set_current_matter("A")
    store = coord.store
    _event(store, fact="first")
    cutoff = _event(store, "user_input", raw_text="initial")
    latest = store.latest_seq

    def append_after_cutoff(**kwargs):
        seq = latest(**kwargs)
        _event(store, fact="late")
        _event(store, "assistant_reply", text="late")
        return seq

    with monkeypatch.context() as patch:
        patch.setattr(store, "latest_seq", append_after_cutoff)
        view = ContextViewBuilder(coord).build_fast_brain_view(query_text="修订")
    assert view.state_seq == cutoff
    assert "late" not in view.prompt_tail_block
    assert [e["seq"] for e in view.recent_exchanges] == [cutoff]
    fast, long = _views(coord)
    for view in (fast, long):
        assert "late" in view.immediate_facts[-1]
        assert view.recent_exchanges[-1]["text"] == "late"


@pytest.mark.parametrize("failure", ["read", "corrupt"])
def test_failed_tail_read_does_not_replay_summary_or_log_contents(coord, monkeypatch, caplog, failure):
    coord.set_current_matter("A")
    store = coord.store
    assert store.update_matter_summary("A", "outdated", covered_seq=0, expected_privacy_epoch=store.privacy_epoch())
    _event(store, fact="withdrawn")

    def unavailable(row):
        raise sqlite3.OperationalError("synthetic-private-marker")

    if failure == "read":
        monkeypatch.setattr(store, "_row_to_event", unavailable)
    else:
        with store.db:
            store.db.execute("UPDATE os_events SET payload_enc = ?", ("synthetic-private-marker",))
    _assert_all_reads_fail(coord, sqlite3.OperationalError if failure == "read" else ValueError)
    assert "synthetic-private-marker" not in caplog.text


def test_finished_job_cannot_create_a_new_provider_request(tmp_path, monkeypatch):
    async def run():
        session = _session(tmp_path)
        try:
            store = session.agent_os_store
            seq = _event(store, fact="local-only")

            async def forbidden(*args):
                pytest.fail("finished job must not enable a provider call")

            monkeypatch.setattr(session.consolidator, "_summarize_with_deepseek", forbidden)
            session.job = asyncio.create_task(asyncio.sleep(0))
            await session.job
            assert await session.consolidator_scheduler.run_once() == 1
            assert store.get_matter("A").summary_covered_seq == seq
            assert "local-only" in store.get_matter("A").summary_md
        finally:
            await session.close()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["disabled", "re-enabled", "detached", "busy", "cancelled"])
def test_inflight_summary_invalidated_before_write_or_next_matter(tmp_path, change):
    async def run():
        session = _session(tmp_path)
        store = session.agent_os_store
        store.upsert_matter(matter_id="B", title="Beta")
        _event(store, fact="first")
        _event(store, matter="B", fact="second")
        entered, resume = asyncio.Event(), asyncio.Event()
        calls = []

        async def summarize(title, previous, events):
            calls.append(title)
            entered.set()
            await resume.wait()
            return "stale"

        session.consolidator._summarize_fn = summarize
        task = asyncio.create_task(session.consolidator_scheduler.run_once())
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            if change in ("disabled", "re-enabled"):
                session.set_memory("", enabled=False)
                if change == "re-enabled":
                    session.set_memory("", enabled=True)
            elif change == "detached":
                session.detach_agent_os_store(store.cold_store)
            elif change == "busy":
                session.acting = True
            else:
                task.cancel()
            resume.set()
            if change == "cancelled":
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                assert await task == 0
            assert len(calls) == 1
            assert all(m.summary_covered_seq == 0 for m in store.list_matters())
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            session.acting = False
            await session.close()
            if change == "detached":
                store.close()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["disabled", "switched", "closed", "purging"])
def test_session_history_respects_lifetime_without_losing_current_task(tmp_path, change):
    from freefall.stardive.agent_os.models import RuleScope
    from freefall.stardive.context import ColdMemoryStore

    async def run():
        with closing(ColdMemoryStore(":memory:", encrypt=False)) as cold:
            session = _session(tmp_path, cold)
            coord = session.coordinator
            store, views = coord.store, session.context_views
            try:
                coord.set_current_matter("A")
                coord.ingest_user_input("报价改为待定", explicit_matter_id="A")
                task = TaskRecord(task_id="T", matter_id="A", goal="active goal", status="running")
                store.upsert_task(task)
                store.upsert_rule(scope_kind=RuleScope.TASK, scope_id="T", rule_key="format", value="active constraint")
                assert views.build_fast_brain_view(query_text="修订").immediate_facts
                if change == "disabled":
                    session.set_memory("", enabled=False)
                elif change == "switched":
                    session.detach_agent_os_store(cold)
                    session.ensure_agent_os(start_scheduler=False)
                elif change == "closed":
                    await session.close()
                else:
                    session._pending_fastbrain_purge = True
                fast = views.build_fast_brain_view(query_text="修订")
                long = views.build_longform_view(query_text="修订")
                brief = views.build_slow_brain_view(task=task, raw_utterance="修订", intent_hint="")
                assert not fast.recent_exchanges and not long.recent_exchanges
                assert not any(v.immediate_facts for v in (fast, long, brief))
                if change == "disabled":
                    # Pausing memory keeps the task, but a detached view loses
                    # its entire grant. Only a still-bound task may use its rule.
                    assert [t.task_id for t in store.current_tasks("A")] == ["T"]
                    assert "active goal" in brief.brief_text
                    if session.coordinator is coord:
                        assert fast.task_deltas[0]["task_id"] == "T"
                        assert "active constraint" in brief.brief_text
                    else:
                        assert session.coordinator is None
                        assert not fast.task_deltas and not brief.effective_rules and not brief.privacy_epoch
            finally:
                session._pending_fastbrain_purge = False
                if change != "closed":
                    await session.close()

    asyncio.run(run())


def test_local_digest_keeps_latest_correction_visible_after_consolidation(tmp_path):
    async def run():
        session = _session(tmp_path)
        try:
            store = session.agent_os_store
            session.coordinator.set_current_matter("A")
            session.job = asyncio.create_task(asyncio.sleep(0))
            await session.job
            scheduler = session.consolidator_scheduler
            _event(store, fact="")
            assert await scheduler.run_once() == 0
            assert store.get_matter("A").summary_covered_seq == 0
            _event(store, fact="首条约束")
            for batch in range(3):
                for i in range(60):
                    _event(store, fact=f"revision-{i} " + "报价待确认 " * 38)
                correction = f"撤回上一版-{batch}"
                seq = _event(store, fact=correction)
                assert await scheduler.run_once() == 1
                assert await scheduler.run_once() == 0
                matter = store.get_matter("A")
                assert matter.summary_covered_seq == seq
                fast, long = _views(session.coordinator)
                for summary, limit in (
                    (matter.summary_md, 8000),
                    (fast.prompt_tail_block.split("事项摘要：\n")[-1], 800),
                    (long.context_block.split("事项背景：\n")[-1], 1200),
                ):
                    assert len(summary) <= limit
                    assert summary.count("首条约束") == summary.count(correction) == 1
                    assert summary.index("首条约束") < summary.index(correction)
                    assert summary.count("\n…\n") <= 1
        finally:
            await session.close()

    asyncio.run(run())


def test_original_idle_path_keeps_provider_scope_and_redaction(tmp_path, monkeypatch, caplog):
    async def run():
        session = _session(tmp_path)
        try:
            session.coordinator.set_current_matter("A")
            store = session.agent_os_store
            seq = _event(store, fact="密码是 synthetic-private-marker")
            _event(store, matter="B", fact="unrelated")
            seen = []

            async def local_double(title, existing, events):
                seen.extend(events)
                return "synthetic summary"

            monkeypatch.setattr(session.consolidator, "_summarize_with_deepseek", local_double)
            assert session.job is None
            assert await session.consolidator_scheduler.run_once() == 1
            assert [e["seq"] for e in seen] == [seq]
            assert seen[0]["payload"]["fact"] == "[redacted_secret]"
            assert "synthetic-private-marker" not in caplog.text
        finally:
            await session.close()

    asyncio.run(run())


def _matter_cases():
    from pathlib import Path

    source = Path(__file__).resolve().parents[1] / "protocol/client-contract/matter_context_cases.json"
    return json.loads(source.read_text(encoding="utf-8"))


def _prompts(coord):
    fast, long = _views(coord)
    brief = _brief(coord)
    return ((fast, fast.prompt_tail_block), (long, long.context_block), (brief, brief.brief_text))


def test_matter_context_keeps_receipts_after_digest_and_long_fact_tail(tmp_path):
    from freefall.stardive.agent_os.models import EvidenceState

    async def run():
        session = _session(tmp_path)
        try:
            coord, store = session.coordinator, session.agent_os_store
            coord.set_current_matter("A")
            session.job = asyncio.create_task(asyncio.sleep(0))
            await session.job
            scheduler = session.consolidator_scheduler
            covered = _event(store, fact="first")
            assert await scheduler.run_once() == 1
            for case in _matter_cases()["receipts"]:
                assert coord.record_action_evidence(
                    task_id="T",
                    action_key=case["key"],
                    action_summary=f"step-{case['key']}",
                    evidence_state=EvidenceState(case["state"]),
                    detail="private-detail",
                )
            assert await scheduler.run_once() == 0
            assert store.get_matter("A").summary_covered_seq == covered
            for i in range(402):
                _event(store, fact=f"revision-{i}")
            for _ in range(3):
                assert await scheduler.run_once() == 1
                for view, text in _prompts(coord):
                    assert len(view.immediate_facts) <= 60
                    assert "revision-401" in text and "private-detail" not in text
                    for case in _matter_cases()["receipts"]:
                        assert text.count(case["label"]) == 1
                        assert any(case["label"] in line for line in view.immediate_facts)
            assert await scheduler.run_once() == 0
            # Reconnection keeps matter evidence, but never the previous conversation's raw dialogue.
            _event(store, "user_input", raw_text="unrelated-raw-dialogue")
            reconnected = ConversationCoordinator(store, conversation_id="next")
            reconnected.set_current_matter("A")
            for view, text in _prompts(reconnected):
                assert "unrelated-raw-dialogue" not in str(view)
                assert "结果不明禁止重放" in text
        finally:
            await session.close()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["action_evidence", "fact_update", "assistant_reply", "visual_drift_notice"])
def test_non_digestible_pages_do_not_starve_the_next_fact(coord, kind):
    from freefall.stardive.agent_os.memory_scope import DeepSeekMemoryConsolidator

    store = coord.store
    coord.set_current_matter("A")
    consolidator = DeepSeekMemoryConsolidator(store, allow_provider=lambda: False)
    for i in range(405):
        if kind == "action_evidence":
            _event(store, kind, action_key="key", action_summary=f"operation-{i}", evidence_state="unknown")
        else:
            _event(store, kind)
    assert not asyncio.run(consolidator.consolidate_matter("A"))
    assert store.get_matter("A").summary_covered_seq == 0
    final = _event(store, fact="visible-update")
    assert asyncio.run(consolidator.consolidate_matter("A"))
    matter = store.get_matter("A")
    assert matter.summary_covered_seq == final and "visible-update" in matter.summary_md
    if kind == "action_evidence":
        for _, text in _prompts(coord):
            assert "operation-404" in text and "operation-403" not in text


def test_action_state_is_scoped_bounded_and_never_inferred_from_descriptions(coord):
    coord.set_current_matter("A")
    store = coord.store
    for i in range(24):
        _event(
            store,
            "action_evidence",
            action_key=f"op{i}",
            action_summary=f"step{i}-" + "较长的操作说明 " * 260,
            evidence_state="denied",
        )
    _event(store, "action_evidence", action_key="pending", action_summary="same text", evidence_state="unknown")
    _event(store, "action_evidence", action_key="other", action_summary="same text", evidence_state="dispatched")
    _event(store, "action_evidence", action_key="other", action_summary="checked", evidence_state="verified")
    _event(store, "action_evidence", action_key="pending", action_summary="bad", evidence_state="nonsense")
    _event(
        store, "action_evidence", matter="B", action_key="pending", action_summary="foreign", evidence_state="verified"
    )
    for view, text in _prompts(coord):
        assert "same text -> unknown" in text and "checked -> verified" in text
        assert "dispatched" not in text and "foreign" not in text and "nonsense" not in text
        assert "step23-" in text and "step0-" not in text
        assert len(view.immediate_facts) <= 8
        assert len("\n".join(view.immediate_facts)) <= 2000
    coord.set_current_matter("B")
    for view in _views(coord):
        assert not any("same text" in line for line in view.immediate_facts)


def test_new_evidence_during_a_read_waits_for_the_next_view(coord, monkeypatch):
    coord.set_current_matter("A")
    store = coord.store
    _event(store, "action_evidence", action_key="op", action_summary="first", evidence_state="unknown")
    latest = store.latest_seq

    def append(**kwargs):
        cutoff = latest(**kwargs)
        _event(store, "action_evidence", action_key="op", action_summary="second", evidence_state="verified")
        return cutoff

    with monkeypatch.context() as patch:
        patch.setattr(store, "latest_seq", append)
        view = ContextViewBuilder(coord).build_fast_brain_view(query_text="query")
    assert "first -> unknown" in view.prompt_tail_block and "second" not in view.prompt_tail_block
    for _, text in _prompts(coord):
        assert "second -> verified" in text and "first" not in text


@pytest.mark.parametrize("kind", ["fact_update", "user_input", "assistant_reply", "action_evidence"])
def test_empty_object_skipped_before_applying_view_limits(coord, kind):
    coord.set_current_matter("A")
    store = coord.store
    assert store.update_matter_summary("A", "initial", covered_seq=0, expected_privacy_epoch=store.privacy_epoch())
    _event(store, fact="correction")
    _event(store, "user_input", raw_text="question")
    for _ in range(72):
        _event(store, kind)
    for view, text in _prompts(coord):
        assert "initial" in text and "correction" in text
        if hasattr(view, "recent_exchanges"):
            assert [row["text"] for row in view.recent_exchanges] == ["question"]


@pytest.mark.parametrize("invalid", ["[]", "null", "truncated", "ENC:invalid"])
def test_unreadable_payload_does_not_authorize_a_digest_or_stale_history(invalid):
    from freefall.stardive.agent_os.memory_scope import DeepSeekMemoryConsolidator

    with closing(AgentOSStore(encrypt=True)) as store:
        coord = ConversationCoordinator(store, conversation_id="current")
        coord.set_current_matter("A")
        store.upsert_matter(matter_id="A", title="A")
        assert store.update_matter_summary("A", "old", covered_seq=0, expected_privacy_epoch=store.privacy_epoch())
        seq = _event(store, fact="lost")
        with store.db:
            store.db.execute("UPDATE os_events SET payload_enc=? WHERE seq=?", (invalid, seq))
        _event(store, fact="another")
        assert store.list_events()[0].payload == {}
        _assert_all_reads_fail(coord, ValueError)
        consolidator = DeepSeekMemoryConsolidator(store, allow_provider=lambda: False)
        assert not asyncio.run(consolidator.consolidate_matter("A"))
        assert store.get_matter("A").summary_covered_seq == 0


def _add_history(coord):
    from freefall.stardive.agent_os.models import EngineRunRecord, RuleScope

    coord.set_current_matter("A")
    store = coord.store
    coord.scope.record_explicit_user_rule(matter_id=None, explicit_global=True, rule_key="format", value="prior-global")
    coord.scope.record_explicit_user_rule(matter_id="A", rule_key="color", value="prior-color")
    _event(store, "user_input", raw_text="prior-dialogue")
    _event(store, fact="prior-fact")
    task = TaskRecord(task_id="prior-task", matter_id="A", goal="prior-work", status="completed")
    store.upsert_task(task)
    store.upsert_rule(scope_kind=RuleScope.TASK, scope_id=task.task_id, rule_key="old", value="prior-rule")
    art = coord.register_artifact(artifact_id="old", artifact_type="text", title="prior-file", summary="prior-body")
    store.save_engine_run(EngineRunRecord("work", task.task_id, "A", "codex", "prior-thread", "completed"))
    return art.ref


def _context_views(views, ref):
    task = TaskRecord(task_id="new", matter_id="A", goal="current-goal", status="queued")
    return (
        views.build_fast_brain_view(query_text="current"),
        views.build_longform_view(query_text="current", artifact_ref=ref),
        views.build_longform_view(query_text="current"),
        views.build_slow_brain_view(task=task, raw_utterance="current", intent_hint="", target_artifact_ref=ref),
    )


@pytest.mark.parametrize("disk", [False, True])
def test_history_callback_blocks_every_indirect_read(tmp_path, monkeypatch, disk):
    with closing(AgentOSStore(db_path=tmp_path / "db" if disk else ":memory:")) as store:
        store.upsert_matter(matter_id="A", title="A")
        coord = ConversationCoordinator(store, conversation_id="current")
        ref = _add_history(coord)
        enabled = True
        views = ContextViewBuilder(coord, can_read_history=lambda: enabled)
        fast, long, auto, slow = _context_views(views, ref)
        assert fast.task_deltas and fast.focus_artifact and fast.effective_rules
        assert long.referenced_artifact and auto.referenced_artifact and slow.artifacts
        assert slow.authorized_thread_ids == ("prior-thread",)
        enabled = False

        def forbidden(*args, **kwargs):
            pytest.fail("read from a disabled store")

        for method in (
            "list_tasks",
            "get_artifact_by_ref",
            "list_artifacts",
            "list_authorized_engine_runs",
            "list_rules",
            "list_recent_events",
            "import_edited_matter_rules",
        ):
            monkeypatch.setattr(store, method, forbidden)
        result = _context_views(views, ref)
        assert "prior-" not in str(result)
        assert "current-goal" in result[-1].brief_text


@pytest.mark.parametrize("change", ["disable", "pending", "forget", "switch"])
@pytest.mark.parametrize("index", [0, 1, 3])
def test_revocation_mid_view_discards_the_entire_snapshot(coord, monkeypatch, change, index):
    store = coord.store
    ref = _add_history(coord)
    enabled = True
    views = ContextViewBuilder(coord, can_read_history=lambda: enabled)
    method = {0: "get_artifact_by_ref", 1: "get_artifact_by_ref", 3: "list_authorized_engine_runs"}[index]
    original = getattr(store, method)

    def revoke(*args, **kwargs):
        nonlocal enabled
        result = original(*args, **kwargs)
        if change == "disable":
            enabled = False
        elif change == "pending":
            with store.db:
                store.db.execute("UPDATE os_meta SET value='1' WHERE key='pending_purge_epoch'")
        elif change == "forget":
            coord.forget_matter("A")
        else:
            coord.set_current_matter("B")
        return result

    monkeypatch.setattr(store, method, revoke)
    if index == 0:
        result = views.build_fast_brain_view(query_text="current")
    elif index == 1:
        result = views.build_longform_view(query_text="current", artifact_ref=ref)
    else:
        task = TaskRecord(task_id="new", matter_id="A", goal="current-goal", status="queued")
        result = views.build_slow_brain_view(
            task=task, raw_utterance="current", intent_hint="", target_artifact_ref=ref
        )
    assert "prior-" not in str(result)


@pytest.mark.parametrize("platform", ["macos", "windows"])
@pytest.mark.parametrize("setting", _matter_cases()["settings"])
def test_memory_setting_guards_persisted_context_without_erasing_records(tmp_path, platform, setting):
    from freefall.stardive.context import ColdMemoryStore

    async def run():
        with closing(ColdMemoryStore(tmp_path / "test.db")) as cold:
            session = _session(tmp_path, cold)
            try:
                ref = _add_history(session.coordinator)
                store, views = session.agent_os_store, session.context_views
                session.platform = platform
                await session.receive(json.dumps({"type": setting["type"], "data": setting["data"]}))
                result = _context_views(views, ref)
                assert ("prior-" in str(result)) is setting["expected_history"]
                assert "current-goal" in result[-1].brief_text
                assert store.get_task("prior-task") is not None
            finally:
                await session.close()

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["fresh", "unset", "off"])
def test_only_current_constraints_survive_without_a_history_grant(tmp_path, mode):
    from freefall.stardive.agent_os.models import RuleScope
    from freefall.stardive.context import ColdMemoryStore

    async def run():
        with closing(ColdMemoryStore()) as cold:
            session = Session(Config(provider="fake", stt="none", data_dir=str(tmp_path)))
            if mode in ("fresh", "off"):
                session.set_memory("", enabled=False)
            if mode == "fresh":
                cold.session_only = True
            coord = session.ensure_agent_os(cold_store=cold, start_scheduler=False)
            try:
                store = coord.store
                store.upsert_matter(matter_id="A", title="A")
                ref = _add_history(coord)
                task = TaskRecord(task_id="new", matter_id="A", goal="current-goal", status="running")
                store.upsert_task(task)
                store.upsert_rule(scope_kind=RuleScope.TASK, scope_id="new", rule_key="style", value="current-task")
                coord.scope.record_explicit_user_rule(
                    matter_id=None, explicit_global=True, rule_key="format", value="current-style"
                )
                views = session.context_views
                result = _context_views(views, ref)
                assert [item["task_id"] for item in result[0].task_deltas] == ["new"]
                assert "current-task" in result[-1].brief_text
                for view in result:
                    assert ("current-style" in str(view)) is (mode != "off")
                    assert not view.immediate_facts
                    for excluded in ("prior-thread", "prior-task", "prior-rule", "prior-file", "prior-dialogue"):
                        assert excluded not in str(view)
                assert await session.consolidator_scheduler.run_once() == 0
                session.detach_agent_os_store(cold)
                assert "current-style" not in str(_context_views(views, ref))
            finally:
                await session.close()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["summary", "pending"])
def test_consolidation_drops_a_stale_write_at_the_same_watermark(coord, change):
    from freefall.stardive.agent_os.memory_scope import DeepSeekMemoryConsolidator

    store = coord.store
    seq = _event(store, fact="current")

    async def summarize(title, previous, events):
        if change == "summary":
            assert store.update_matter_summary(
                "A", "winner", covered_seq=seq, expected_privacy_epoch=store.privacy_epoch()
            )
        else:
            with store.db:
                store.db.execute("UPDATE os_meta SET value='1' WHERE key='pending_purge_epoch'")
        return "late"

    runner = DeepSeekMemoryConsolidator(store, summarize_fn=summarize)
    assert not asyncio.run(runner.consolidate_matter("A"))
    assert store.get_matter("A").summary_md == ("winner" if change == "summary" else "")


@pytest.mark.parametrize("disk", [True, False])
def test_unset_memory_only_accepts_rules_written_through_this_binding(tmp_path, disk):
    from freefall.stardive.context import ColdMemoryStore

    async def run():
        with closing(ColdMemoryStore(tmp_path / "temp.db" if disk else ":memory:")) as cold:
            previous = ConversationCoordinator(AgentOSStore(cold))
            previous.scope.record_explicit_user_rule(
                matter_id=None, explicit_global=True, rule_key="old", value="prior-rule"
            )
            session = Session(Config(provider="fake", stt="none", data_dir=str(tmp_path)))
            coord = session.ensure_agent_os(cold_store=cold, start_scheduler=False)
            try:
                coord.scope.record_explicit_user_rule(
                    matter_id=None, explicit_global=True, rule_key="now", value="new-rule"
                )
                previous.scope.record_explicit_user_rule(
                    matter_id=None, explicit_global=True, rule_key="late", value="foreign-rule"
                )
                views = session.context_views
                fast = views.build_fast_brain_view(query_text="current")
                assert [r.value for r in fast.effective_rules] == ["new-rule"]
                session.set_memory("", enabled=False)
                assert not views.build_fast_brain_view(query_text="current").effective_rules
            finally:
                await session.close()

    asyncio.run(run())


def test_closed_borrowed_store_never_leaks_an_old_view():
    with closing(AgentOSStore()) as store:
        coord = ConversationCoordinator(store, conversation_id="current")
        store.upsert_matter(matter_id="A", title="A")
        views = ContextViewBuilder(coord)
        ref = _add_history(coord)
        store.cold_store.close()
        assert "prior-" not in str(_context_views(views, ref))


def test_receipt_survives_many_settled_actions_and_a_corrupt_display_label(coord):
    coord.set_current_matter("A")
    store = coord.store
    _event(
        store,
        "action_evidence",
        action_key="first",
        action_summary="unconfirmed",
        evidence_state="unknown",
        evidence_label="fake-success",
    )
    for i in range(410):
        _event(
            store, "action_evidence", action_key=f"done-{i}", action_summary=f"completed-{i}", evidence_state="verified"
        )
    for view, text in _prompts(coord):
        assert "unconfirmed -> unknown" in text and "结果不明禁止重放" in text
        assert "fake-success" not in text and len(view.immediate_facts) <= 8
        assert "completed-409" in text


def test_blank_fact_cannot_advance_an_existing_summary(coord):
    from freefall.stardive.agent_os.memory_scope import DeepSeekMemoryConsolidator

    store = coord.store
    assert store.update_matter_summary("A", "first", covered_seq=0, expected_privacy_epoch=store.privacy_epoch())
    _event(store, fact="  ")
    consolidator = DeepSeekMemoryConsolidator(store, allow_provider=lambda: False)
    assert not asyncio.run(consolidator.consolidate_matter("A"))
    assert store.get_matter("A").summary_covered_seq == 0


@pytest.mark.parametrize("attempt", ["planned", "not_executed"])
def test_unstarted_attempt_cannot_verify_an_earlier_unknown_action(coord, attempt):
    from freefall.stardive.agent_os.models import EvidenceState

    coord.set_current_matter("A")
    for state in (EvidenceState.UNKNOWN, EvidenceState(attempt)):
        assert coord.record_action_evidence(
            task_id="T", action_key="submission", action_summary="submit", evidence_state=state
        )
    assert not coord.can_replay_or_escalate("submission")[0]
    for _, text in _prompts(coord):
        assert "submit -> unknown" in text
    assert coord.record_action_evidence(
        task_id="T", action_key="submission", action_summary="submit", evidence_state=EvidenceState.VERIFIED
    )
    for _, text in _prompts(coord):
        assert "submit -> verified" in text and "unknown" not in text


def test_revoked_during_rule_resolution_does_not_read_artifacts_or_threads(coord, monkeypatch):
    ref = _add_history(coord)
    enabled = True
    builder = ContextViewBuilder(coord, can_read_history=lambda: enabled)
    resolve = coord.scope.resolve_effective_rules

    def revoke(**kwargs):
        nonlocal enabled
        rules = resolve(**kwargs)
        enabled = False
        return rules

    def forbidden(*args, **kwargs):
        pytest.fail("authorization ended during rule resolution")

    monkeypatch.setattr(coord.scope, "resolve_effective_rules", revoke)
    for method in ("get_artifact_by_ref", "list_artifacts", "list_authorized_engine_runs"):
        monkeypatch.setattr(coord.store, method, forbidden)
    task = TaskRecord(task_id="new", matter_id="A", goal="current-goal", status="queued")
    view = builder.build_slow_brain_view(task=task, raw_utterance="current", intent_hint="", target_artifact_ref=ref)
    assert "prior-" not in str(view)


@pytest.mark.parametrize("case", ["new", "unrelated", "old_generation", "unreadable", "bound_elsewhere", "revoked"])
def test_current_run_without_a_matter_has_no_implicit_history(case):
    # An independent engine can receive a queued task before its matter row
    # has been materialized. An empty view must not invalidate this new run.
    with closing(AgentOSStore()) as store:
        coord = ConversationCoordinator(store, conversation_id="current")
        if case == "old_generation":
            store.purge_all()
        if case in ("unrelated", "bound_elsewhere"):
            store.upsert_matter(matter_id="Other", title="Elsewhere")
            _event(store, matter="Other", fact="earlier")
            if case == "bound_elsewhere":
                coord.set_current_matter("Other")
        if case == "unreadable":
            _event(store, matter="A", fact="orphaned")
        reader = ContextViewBuilder(coord, can_read_history=lambda: case != "revoked")
        task = TaskRecord(task_id="new", matter_id="A", goal="生成季度报告", status="queued", run_id="now")
        view = reader.build_slow_brain_view(task=task, raw_utterance=task.goal, intent_hint="")
        assert view.privacy_epoch == (store.privacy_epoch() if case in ("new", "unrelated") else 0)
        assert not view.effective_rules and not view.immediate_facts and not view.artifacts
        assert not view.authorized_thread_ids and not view.summary_covered_seq
        assert "earlier" not in view.brief_text and "orphaned" not in view.brief_text


def _assert_all_reads_fail(coord, failure):
    views = ContextViewBuilder(coord)
    with pytest.raises(failure):
        views.build_fast_brain_view(query_text="修订")
    with pytest.raises(failure):
        views.build_longform_view(query_text="修订")
    with pytest.raises(failure):
        _brief(coord)


@pytest.mark.parametrize(
    "method", ["context_epoch", "latest_seq", "get_matter", "list_recent_events", "latest_action_evidence"]
)
@pytest.mark.parametrize("failure", [sqlite3.ProgrammingError, sqlite3.OperationalError, OSError, ValueError])
def test_only_authorized_reads_surface_storage_errors(coord, monkeypatch, method, failure):
    coord.set_current_matter("A")
    calls = []

    def fail(*args, **kwargs):
        calls.append(method)
        raise failure("synthetic-private-marker")

    monkeypatch.setattr(coord.store, method, fail)
    denied = ContextViewBuilder(coord, can_read_history=lambda: False)
    assert all(view.privacy_epoch == 0 for view in _context_views(denied, None))
    assert not calls
    _assert_all_reads_fail(coord, failure)
    assert calls == [method] * 3


@pytest.mark.parametrize("next_status", ["completed", "running"])
def test_failed_task_commit_preserves_current_versions_without_loading_history(coord, monkeypatch, next_status):
    store = coord.store
    previous = AgentOSStore(store.cold_store)
    previous.upsert_task(TaskRecord("foreign", "A", "not in this session", "queued"))
    current = store.upsert_task(TaskRecord("T", "A", "current", "running"))
    peer = store.upsert_task(TaskRecord("peer", "A", "unrelated", "queued"))
    assert current and peer
    # Force SQLite to reject the commit after both the task and its local index were updated.
    store.db.executescript("""
        PRAGMA foreign_keys = ON;
        CREATE TABLE valid_delivery (id INTEGER PRIMARY KEY);
        CREATE TABLE delivery (id INTEGER REFERENCES valid_delivery(id) DEFERRABLE INITIALLY DEFERRED);
        CREATE TRIGGER reject_commit AFTER UPDATE ON os_tasks
        BEGIN
            INSERT INTO delivery VALUES (1);
        END;
    """)
    with pytest.raises(sqlite3.IntegrityError):
        store.upsert_task(replace(current, status=next_status))
    assert store.get_task("T") == current
    monkeypatch.setattr(store, "list_tasks", lambda **kwargs: pytest.fail("read task history"))
    assert {t.task_id: t for t in store.current_tasks("A")} == {"T": current, "peer": peer}
    assert [t.task_id for t in previous.current_tasks("A")] == ["foreign"]
    store.db.execute("DROP TRIGGER reject_commit")
    updated = store.upsert_task(replace(current, status=next_status))
    expected = {"peer": peer}
    if next_status == "running":
        expected["T"] = updated
    assert {t.task_id: t for t in store.current_tasks("A")} == expected


def test_task_versions_are_local_to_the_writer_and_follow_mutations(tmp_path):
    database = tmp_path / "context.sqlite"
    with closing(AgentOSStore(db_path=database)) as store:
        store.upsert_matter(matter_id="A", title="Alpha")
        store.upsert_matter(matter_id="B", title="Beta")
        task = store.upsert_task(TaskRecord("T", "A", "initial", "running"))
        peer = store.upsert_task(TaskRecord("peer", "B", "unrelated", "queued"))
        assert store.current_tasks("A") == [task]
        other = AgentOSStore(store.cold_store)
        assert not other.current_tasks("A")
        changed = other.upsert_task(replace(task, goal="another session"))
        assert not store.current_tasks("A") and other.current_tasks("A") == [changed]
        with closing(AgentOSStore(db_path=database)) as second:
            assert not second.current_tasks("A")
            second.upsert_task(replace(changed, status="pending_verification"))
            assert not other.current_tasks("A")
        store.forget_matter("A")
        assert not store.current_tasks("A") and store.current_tasks("B") == [peer]
        store.purge_all()
        assert not store.current_tasks("B")
        store.upsert_task(TaskRecord("peer", "B", "reused", "queued"))
    with closing(AgentOSStore(db_path=database)) as reopened:
        assert reopened.get_task("peer").goal == "reused"
        assert not reopened.current_tasks("B")


@pytest.mark.parametrize(
    "stage,following",
    [
        ("latest_seq", "get_matter"),
        ("get_matter", "list_recent_events"),
        ("list_recent_events", "latest_action_evidence"),
    ],
)
def test_revocation_before_next_lookup_does_not_open_more_history(coord, monkeypatch, stage, following):
    coord.set_current_matter("A")
    enabled = True
    views = ContextViewBuilder(coord, can_read_history=lambda: enabled)
    original = getattr(coord.store, stage)

    def revoke(*args, **kwargs):
        nonlocal enabled
        result = original(*args, **kwargs)
        enabled = False
        return result

    def forbidden(*args, **kwargs):
        pytest.fail("another history read after access was revoked")

    monkeypatch.setattr(coord.store, stage, revoke)
    monkeypatch.setattr(coord.store, following, forbidden)
    assert views.build_fast_brain_view(query_text="查询").privacy_epoch == 0
