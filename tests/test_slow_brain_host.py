"""Offline unit tests for Sidecar `SlowBrainHost`, 5-level concurrent input routing, and engine factory."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from freefall.providers.tool_stream import AgentMessage, TaskRoutingHint, TextDelta, ToolCall, ToolCallReady, TurnDone
from freefall.stardive.agent_os.context_view import ContextViewBuilder
from freefall.stardive.agent_os.conversation import ConversationCoordinator
from freefall.stardive.agent_os.models import EvidenceState, TaskRecord, UserProfile
from freefall.stardive.agent_os.store import AgentOSStore
from freefall.stardive.engines import (
    CodexSlowBrainEngine,
    ConcurrentInputAction,
    NativeSlowBrainEngine,
    SlowBrainHost,
    classify_concurrent_input,
    create_slow_brain_engine,
)
from freefall.stardive.engines.host import ActiveSlowBrainRun


class _FakeSlowClient:
    def __init__(self, steps: list[list[Any]], *, step_gate: asyncio.Event | None = None, started_evt: asyncio.Event | None = None) -> None:
        self.steps = list(steps)
        self.step_gate = step_gate
        self.started_evt = started_evt
        self.calls: list[dict[str, Any]] = []
        self.supports_images = True
        self.provider_name = "raixis"
        self.model = "star-slow-auto"

    async def stream_turn(
        self,
        messages: list[AgentMessage],
        *,
        tools: Any = (),
        max_tokens: int = 4096,
        reasoning_effort: str | None = None,
        routing_hint: TaskRoutingHint | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> AsyncIterator[Any]:
        idx = len(self.calls)
        self.calls.append({"messages": list(messages), "routing_hint": routing_hint})
        if idx == 0 and self.started_evt is not None:
            self.started_evt.set()
        if idx == 0 and self.step_gate is not None:
            while not self.step_gate.is_set():
                if cancel_event is not None and cancel_event.is_set():
                    return
                await asyncio.sleep(0.01)
        events = self.steps[idx] if idx < len(self.steps) else [TurnDone("stop")]
        for ev in events:
            if cancel_event is not None and cancel_event.is_set():
                return
            yield ev


def _tc(call_id: str, name: str, args: dict[str, Any]) -> ToolCallReady:
    return ToolCallReady(ToolCall(call_id=call_id, name=name, arguments_json=json.dumps(args, ensure_ascii=False)))


def test_classify_concurrent_input_five_level_priority(tmp_path: Path) -> None:
    running = ActiveSlowBrainRun(
        task=TaskRecord(task_id="T-1", matter_id=None, goal="做PPT", status="running"),
        raw_utterance="做一份产品PPT",
        workdir=tmp_path,
        status="running",
        milestone="正在写第 3 页…",
    )
    awaiting = ActiveSlowBrainRun(
        task=TaskRecord(task_id="T-2", matter_id=None, goal="做PPT", status="awaiting_input"),
        raw_utterance="做一份PPT",
        workdir=tmp_path,
        status="awaiting_preflight",
        pending_question="选 1 还是 2？",
    )

    # Priority 1: STOP overrides both running and awaiting_input
    assert classify_concurrent_input("停", active_run=running) == ConcurrentInputAction.STOP
    assert classify_concurrent_input("取消吧", active_run=awaiting) == ConcurrentInputAction.STOP

    # Priority 2: ANSWER_ASK when awaiting preflight or ask_user
    assert classify_concurrent_input("选1", active_run=awaiting) == ConcurrentInputAction.ANSWER_ASK
    assert classify_concurrent_input("新开一份", active_run=awaiting) == ConcurrentInputAction.ANSWER_ASK

    # Priority 3: QUERY_PROGRESS while running (without steering edit cues)
    assert classify_concurrent_input("做到哪了？", active_run=running) == ConcurrentInputAction.QUERY_PROGRESS
    assert classify_concurrent_input("还要多久好了吗", active_run=running) == ConcurrentInputAction.QUERY_PROGRESS

    # Priority 4: FAST_BRAIN_PREEMPT for independent side action / quick check
    assert classify_concurrent_input("帮我打开微信", active_run=running) == ConcurrentInputAction.FAST_BRAIN_PREEMPT
    assert classify_concurrent_input("明天北京天气怎么样", active_run=running) == ConcurrentInputAction.FAST_BRAIN_PREEMPT

    # Priority 5: STEER_SLOW_BRAIN for supplements / edits to the active deliverable
    assert classify_concurrent_input("顺便加一页竞品对比", active_run=running) == ConcurrentInputAction.STEER_SLOW_BRAIN
    assert classify_concurrent_input("把配色改成深蓝色", active_run=running) == ConcurrentInputAction.STEER_SLOW_BRAIN
    assert classify_concurrent_input("帮我打开微信看看有没有新要求加到PPT里", active_run=running) == ConcurrentInputAction.STEER_SLOW_BRAIN

    # None when idle
    assert classify_concurrent_input("做一份PPT", active_run=None) == ConcurrentInputAction.NONE


def test_host_preflight_pause_then_background_run_steer_progress_and_complete(tmp_path: Path) -> None:
    store = AgentOSStore(db_path=":memory:", markdown_dir=tmp_path / "md")
    coord = ConversationCoordinator(store, conversation_id="conv-host")
    views = ContextViewBuilder(coord)
    store.update_user_profile(role_summary="SaaS 产品总监", style_preferences=("极简数据风",))
    m = store.upsert_matter(matter_id="M-q2", title="Q2 商业化复盘")
    coord.set_current_matter(m.matter_id)

    started = asyncio.Event()
    gate = asyncio.Event()
    completed_evt = asyncio.Event()
    completed_results: list[Any] = []

    client = _FakeSlowClient(
        [
            [_tc("c1", "workspace_write", {"path": "汇报.md", "content": "# Q2"}), TurnDone("tool_calls")],
            [TextDelta("已结合补充要求完成 Q2 汇报。"), TurnDone("stop")],
        ],
        step_gate=gate,
        started_evt=started,
    )
    engine = NativeSlowBrainEngine(coord, model_client=client)
    host = SlowBrainHost(
        coord,
        views,
        engine,
        on_complete=lambda run, res: (completed_results.append((run, res)), completed_evt.set()),
    )

    async def run() -> None:
        # 1. Broad request triggers Step-0 PreFlight WITHOUT launching slow-brain model loop!
        s1 = await host.submit("帮我做一份产品汇报PPT", workdir=tmp_path / "ws", background=True)
        assert s1.status == "awaiting_preflight"
        assert "Q2 商业化复盘" in s1.reply_text
        assert len(client.calls) == 0
        assert host.is_awaiting_reply is True

        # 2. User chooses option 1 -> starts non-blocking background run immediately!
        d_ans = await host.handle_concurrent_input("选1", background=True)
        assert d_ans.action == ConcurrentInputAction.ANSWER_ASK
        assert d_ans.handled is True
        assert d_ans.submit_outcome is not None and d_ans.submit_outcome.status == "started_background"

        await asyncio.wait_for(started.wait(), timeout=2.0)
        assert host.is_running is True

        # 3. Concurrent progress query does NOT interrupt or steer the model!
        d_prog = await host.handle_concurrent_input("做到哪了")
        assert d_prog.action == ConcurrentInputAction.QUERY_PROGRESS
        assert d_prog.handled is True
        assert "还在制作中" in d_prog.reply_text

        # 4. Concurrent independent fast-brain request returns handled=False (no desktop conflict)
        d_fast = await host.handle_concurrent_input("帮我打开微信")
        assert d_fast.action == ConcurrentInputAction.FAST_BRAIN_PREEMPT
        assert d_fast.handled is False
        assert d_fast.desktop_conflict is False

        # 5. Concurrent live steer injects into steer_queue before step 2!
        d_steer = await host.handle_concurrent_input("加一页下季度目标")
        assert d_steer.action == ConcurrentInputAction.STEER_SLOW_BRAIN
        assert d_steer.handled is True

        # Release gate -> completes cleanly and delivers callback with steered turn!
        gate.set()
        await asyncio.wait_for(completed_evt.wait(), timeout=2.0)
        assert len(completed_results) == 1
        finished_run, res = completed_results[0]
        assert res.status == "completed"
        assert "Q2 汇报" in res.final_text
        assert any("加一页下季度目标" in m.content for m in client.calls[1]["messages"])
        assert host.is_running is False
        assert finished_run.status == "completed"

    try:
        asyncio.run(run())
    finally:
        store.close()


def test_host_stop_ask_user_resume_startup_recovery_and_engine_factory(tmp_path: Path, monkeypatch) -> None:
    store = AgentOSStore(db_path=":memory:")
    coord = ConversationCoordinator(store, conversation_id="conv-host2")
    views = ContextViewBuilder(coord)

    # 1. Engine factory defaults to NativeSlowBrainEngine; switches to Codex only via env override
    monkeypatch.delenv("STARDIVE_SLOW_BRAIN_ENGINE", raising=False)
    assert isinstance(create_slow_brain_engine(coord), NativeSlowBrainEngine)
    monkeypatch.setenv("STARDIVE_SLOW_BRAIN_ENGINE", "codex")
    assert isinstance(create_slow_brain_engine(coord), CodexSlowBrainEngine)
    monkeypatch.delenv("STARDIVE_SLOW_BRAIN_ENGINE", raising=False)

    # 2. Startup recovery marks stale `running` tasks as `interrupted`
    store.upsert_task(
        TaskRecord(task_id="T-stale", matter_id=None, goal="旧任务", status="running", engine_kind="stardive_native")
    )
    client = _FakeSlowClient(
        [
            [_tc("c_ask", "ask_user", {"question": "需要英文版吗？", "options": ["中文", "英文"]}), TurnDone("tool_calls")],
            [TextDelta("好的，已输出英文版。"), TurnDone("stop")],
        ]
    )
    engine = NativeSlowBrainEngine(coord, model_client=client)
    host = SlowBrainHost(coord, views, engine)
    recovered = host.recover_interrupted_on_startup()
    assert [t.task_id for t in recovered] == ["T-stale"]
    stale = store.get_task("T-stale")
    assert stale is not None and stale.status == "interrupted"

    # 3. `ask_user` pauses cleanly -> `ANSWER_ASK` resumes exact thread -> `STOP` works when running
    async def run() -> None:
        out1 = await host.submit("制作一份关于 AI 架构的白皮书", workdir=tmp_path / "ws2", background=False, skip_preflight=True)
        assert out1.status == "awaiting_input"
        assert host.is_awaiting_reply is True

        d_ans = await host.handle_concurrent_input("英文", background=False)
        assert d_ans.action == ConcurrentInputAction.ANSWER_ASK
        assert d_ans.handled is True
        assert d_ans.submit_outcome is not None and d_ans.submit_outcome.status == "completed"
        assert "英文版" in d_ans.reply_text

        # Test STOP on a gated background run
        started = asyncio.Event()
        gate = asyncio.Event()
        slow_client = _FakeSlowClient([[TextDelta("never"), TurnDone("stop")]], step_gate=gate, started_evt=started)
        host.engine = NativeSlowBrainEngine(coord, model_client=slow_client)
        await host.submit("帮我写一篇深度行业报告", workdir=tmp_path / "ws3", background=True, skip_preflight=True)
        await asyncio.wait_for(started.wait(), timeout=2.0)
        d_stop = await host.handle_concurrent_input("停")
        assert d_stop.action == ConcurrentInputAction.STOP
        assert d_stop.handled is True
        assert host.active_run is None

    try:
        asyncio.run(run())
    finally:
        store.close()
