"""Only the owning task may report an action or complete a handoff."""

from __future__ import annotations

import asyncio
import json
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from freefall.stardive.agent_os.conversation import ConversationCoordinator
from freefall.stardive.agent_os.models import EngineRunRecord, EvidenceState, TaskRecord
from freefall.stardive.agent_os.store import AgentOSStore
from freefall.stardive.engines.base import EngineTaskResult, ObservedDesktopToolGate
from freefall.stardive.engines.delivery import delivery_result
from test_deliverable_outcomes import GOAL, _text_agent


@pytest.mark.parametrize("stage", ["assessment", "input"])
@pytest.mark.parametrize("change", ["run_id", "matter_id", "target_id", "target_generation", "revoked", "none"])
def test_action_result_never_belongs_to_a_successor(stage, change):
    async def run():
        with closing(AgentOSStore()) as store:
            coord = ConversationCoordinator(store)
            task = store.upsert_task(TaskRecord("T", None, "合成", "running", run_id="R"))
            obs = coord.issue_observation(task_id=task.task_id, run_id=task.run_id, frame_seq=7)
            gate = ObservedDesktopToolGate(coord)
            active = task

            def switch():
                nonlocal active
                if change == "revoked":
                    gate.revoke_run(task.run_id)
                elif change != "none":
                    value = 2 if change == "target_generation" else "other"
                    active = store.upsert_task(replace(task, **{change: value}))

            assess = gate.safety_gate.assess

            async def assessment(*args, **kwargs):
                result = await assess(*args, **kwargs)
                if stage == "assessment":
                    switch()
                return result

            async def execute(line):
                if stage == "input":
                    switch()
                return True, "open_verified"

            gate.safety_gate.assess = assessment
            executor = AsyncMock(side_effect=execute)
            outcome, _ = await gate.execute_desktop_action(
                task_id=task.task_id,
                run_id=task.run_id,
                action_key="open-1",
                observation_id=obs.observation_id,
                dsl_line='open "Notebook"',
                executor=executor,
            )
            evidence = store.list_events(kinds=("action_evidence",))
            if change == "none":
                assert outcome == EvidenceState.VERIFIED and len(evidence) == 1
                executor.assert_awaited_once()
            else:
                assert not evidence and store.get_task(task.task_id) == active
                if stage == "assessment":
                    executor.assert_not_awaited()
                    assert outcome == EvidenceState.NOT_EXECUTED
                else:
                    executor.assert_awaited_once()
                    assert outcome == EvidenceState.UNKNOWN

    asyncio.run(run())


@pytest.mark.parametrize("change", ["run_id", "target_generation", "target_id", "matter_id"])
def test_file_route_never_finishes_a_retargeted_turn(monkeypatch, tmp_path, change):
    async def run():
        agent, ws, engine = _text_agent(monkeypatch, tmp_path)
        store = agent.s.coordinator.store
        replacement = None

        async def handoff(task, view, **kwargs):
            nonlocal replacement
            assert kwargs["is_current"]()
            value = 2 if change == "target_generation" else "different"
            replacement = store.upsert_task(replace(task, status="running", **{change: value}))
            await kwargs["progress_callback"]({"summary": "迟到的制作进度"})
            return EngineTaskResult(task.task_id, task.run_id, "thread", "failed")

        engine.start_task = AsyncMock(side_effect=handoff)
        agent._try_web_search_qa = AsyncMock(return_value=(None, "none"))
        try:
            await agent.run_text_once(GOAL)
            engine.start_task.assert_awaited_once()
            assert replacement is not None and store.get_task(replacement.task_id) == replacement
            assert "迟到的制作进度" not in str(ws.messages)
            agent._try_web_search_qa.assert_not_awaited()
            agent._try_slow_brain_qa.assert_not_awaited()
            assert not agent.adapter.turn_texts
        finally:
            await agent.s.close()

    asyncio.run(run())


_FIXTURE = Path(__file__).resolve().parents[1] / "protocol/client-contract/codex_handoff_cases.json"
_CASES = json.loads(_FIXTURE.read_text(encoding="utf-8"))["cases"]


@pytest.mark.parametrize("case", _CASES, ids=lambda case: case["id"])
def test_desktop_completion_requires_the_same_verified_run_without_file_changes(tmp_path, case):
    change = case["id"]
    with closing(AgentOSStore()) as store:
        coord = ConversationCoordinator(store)
        goal = {"file": GOAL, "mixed": "用 Codex 打开浏览器并保存为 PDF"}.get(change, "用 Codex 打开浏览器")
        task = TaskRecord("T", None, goal, "queued", engine_kind="codex", run_id="R")
        result = EngineTaskResult(
            "T",
            "R",
            "thread",
            "completed",
            evidence_state=EvidenceState.VERIFIED,
            desktop_verified=True,
            changed_files=int(change == "reported"),
        )
        end = {
            "event": "turn_finished",
            "status": "completed",
            "desktop_verified": change != "unverified",
            "artifacts": [],
            "changed_files": int(change == "changed"),
        }
        if change == "missing_count":
            del end["changed_files"]
        if change == "zero_flag":
            end["changed_files"] = False
        store.save_engine_run(EngineRunRecord("R", "T", None, "codex", "thread", "completed", [end]))
        active = result.as_task(task)
        if change == "different_run":
            active = replace(active, run_id="new")
        if change == "different_target":
            active = replace(active, target_generation=2)
        if change == "unknown":
            active = replace(active, evidence_state=EvidenceState.UNKNOWN)
        if change == "prior_thread":
            active = replace(active, engine_thread_id="prior")
        if change == "other_goal":
            active = replace(active, goal="用 Codex 打开日历")
        store.upsert_task(active)
        verified = delivery_result(task, result, tmp_path, coord)
        assert verified.status == case["expected"]
        assert not store.list_artifacts(matter_id=None)


@pytest.mark.parametrize("mode", ["open", "mixed", "progress", "failed"])
def test_text_handoff_distinguishes_navigation_from_file_work(monkeypatch, tmp_path, mode):
    from test_codex_run_ownership import Peer, _act

    from freefall.stardive.engines.desktop_mcp import (
        DesktopActionResult,
        DesktopBridgeHooks,
        DesktopMcpBridge,
        DesktopObservation,
    )

    async def run():
        agent, ws, engine = _text_agent(monkeypatch, tmp_path)
        peer = Peer()
        observed = DesktopObservation(True, frame_seq=1, width=640, height=480, window_identity="test")
        hooks = DesktopBridgeHooks(
            observe=AsyncMock(return_value=observed),
            execute=AsyncMock(return_value=DesktopActionResult(True, "open_verified")),
        )
        monkeypatch.setattr(DesktopMcpBridge, "start", AsyncMock(return_value="memory"))
        monkeypatch.setattr(agent, "_build_codex_desktop_hooks", lambda **kw: hooks)
        agent._try_web_search_qa = AsyncMock(return_value=(None, "none"))
        engine._client_factory = lambda wd: peer
        goal = "用 Codex 打开浏览器" + ("并保存为 PDF" if mode == "mixed" else "")
        pending = asyncio.create_task(agent.run_text_once(goal))
        try:
            await asyncio.wait_for(peer.ready.wait(), 3)
            active = agent.s._active_slow_brain_task
            bridge = engine.active_desktop_bridge(active.task_id)
            assert bridge is not None
            if mode != "progress":
                await _act(bridge, "one")
            peer.finish(status="failed" if mode == "failed" else "completed")
            await asyncio.wait_for(pending, 3)
            assert peer.requests == ["thread/start", "turn/start"]
            assert agent.s._active_slow_brain_task is None and bridge._closed and peer.closes == 1
            agent._try_web_search_qa.assert_not_awaited()
            agent._try_slow_brain_qa.assert_not_awaited()
            assert not agent.adapter.turn_texts
            task = agent.s.coordinator.store.get_task(active.task_id)
            assert (task.status == "completed") == (mode == "open")
            assert (task.evidence_state == EvidenceState.VERIFIED) == (mode == "open")
            if mode == "open":
                assert not any(m["type"] == "error" for m in ws.messages)
                assert any(m["type"] == "say" for m in ws.messages)
            else:
                assert not agent.context.dialogue_history
                assert not any(m["type"] == "say" for m in ws.messages)
        finally:
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            await agent.close()

    asyncio.run(run())
