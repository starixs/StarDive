"""Offline end-to-end integration tests for NativeSlowBrainEngine + Session + QwenDirect + MemoryConsolidator."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from freefall.config import Config
from freefall.providers.tool_stream import (
    AgentMessage,
    TaskRoutingHint,
    TextDelta,
    ToolCall,
    ToolCallReady,
    TurnDone,
)
from freefall.server.session import Session
from freefall.stardive.agent_os.memory_scope import DeepSeekMemoryConsolidator
from freefall.stardive.agent_os.models import TaskRecord
from freefall.stardive.engines import CodexSlowBrainEngine, NativeSlowBrainEngine, SlowBrainHost


class _ScriptedClient:
    def __init__(self, turns: list[list[Any]]) -> None:
        self.turns = list(turns)
        self.calls: list[dict[str, Any]] = []
        self.supports_images = True
        self.provider_name = "raixis"
        self.model = "star-slow-auto"
        self.api_key = "test-raixis"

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
        events = self.turns[idx] if idx < len(self.turns) else [TurnDone("stop")]
        for ev in events:
            if cancel_event is not None and cancel_event.is_set():
                return
            yield ev


def _tc(cid: str, name: str, args: dict[str, Any]) -> ToolCallReady:
    return ToolCallReady(ToolCall(call_id=cid, name=name, arguments_json=json.dumps(args, ensure_ascii=False)))


def test_session_ensure_agent_os_defaults_to_native_and_honors_codex_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("STARDIVE_SLOW_BRAIN_ENGINE", raising=False)
    cfg = Config(provider="raixis:doubao-seed-2-2-turbo", data_dir=str(tmp_path / "data"))
    s = Session(cfg)
    try:
        s.ensure_agent_os(db_path=":memory:", start_scheduler=False)
        assert isinstance(s.slow_brain_engine, NativeSlowBrainEngine)
        assert isinstance(s.slow_brain_host, SlowBrainHost)
        assert s.slow_brain_host.engine is s.slow_brain_engine
    finally:
        if s.agent_os_store is not None:
            s.agent_os_store.close()

    monkeypatch.setenv("STARDIVE_SLOW_BRAIN_ENGINE", "codex")
    s2 = Session(cfg)
    try:
        s2.ensure_agent_os(db_path=":memory:", start_scheduler=False)
        assert isinstance(s2.slow_brain_engine, CodexSlowBrainEngine)
        assert isinstance(s2.slow_brain_host, SlowBrainHost)
    finally:
        if s2.agent_os_store is not None:
            s2.agent_os_store.close()


def test_memory_consolidator_uses_raixis_client_when_deepseek_key_missing(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    from freefall import raixis_auth
    from freefall.providers import tool_stream
    from freefall.stardive.agent_os.store import AgentOSStore

    fake_client = _ScriptedClient([[TextDelta("- 客户确认 Q3 预算为 50 万"), TurnDone("stop")]])
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: True)
    monkeypatch.setattr(tool_stream, "resolve_tool_model_client", lambda cfg: fake_client)

    store = AgentOSStore(db_path=":memory:")
    try:
        m = store.upsert_matter(matter_id="M-raixis", title="大客户合作")
        store.append_event(
            conversation_id="c1",
            matter_id=m.matter_id,
            task_id=None,
            kind="fact_update",
            source="user",
            payload={"fact": "Q3 预算 50 万"},
        )
        cfg = Config(provider="raixis:doubao-seed-2-2-turbo", slow_brain_provider="raixis:star-slow-auto")
        consolidator = DeepSeekMemoryConsolidator(store, config=cfg)
        ok = asyncio.run(consolidator.consolidate_matter(m.matter_id))
        assert ok is True
        updated = store.get_matter(m.matter_id)
        assert updated is not None and "50 万" in updated.summary_md
        assert len(fake_client.calls) == 1
        assert fake_client.calls[0]["routing_hint"] is not None
        assert fake_client.calls[0]["routing_hint"].task_kind == "memory_consolidate"
    finally:
        store.close()


def test_qwen_direct_native_preflight_ask_user_and_concurrent_text_routing(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("STARDIVE_SLOW_BRAIN_ENGINE", raising=False)
    from freefall.live.qwen_direct import QwenDirectLiveAgent
    from freefall.stardive.adapters.qwen_realtime import QwenRealtimeAdapter

    class _FakeWS:
        def __init__(self) -> None:
            self.sent: list[dict[str, Any]] = []

        async def send(self, raw: str) -> None:
            self.sent.append(json.loads(raw))

        def final_texts(self) -> list[str]:
            out: list[str] = []
            for m in self.sent:
                if m.get("type") in ("say", "live.transcript"):
                    d = m.get("data") or {}
                    if d.get("final", True):
                        out.append(str(d.get("text") or ""))
            return out

    async def _run() -> None:
        cfg = Config(provider="raixis:doubao-seed-2-2-turbo", data_dir=str(tmp_path / "data"))
        ws = _FakeWS()
        s = Session(cfg)
        s.ws = ws
        adapter = QwenRealtimeAdapter(api_key="offline", hosted_session="offline")
        ag = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:")
        ag._codex_visible_output_dir = tmp_path / "visible"

        coord = s.coordinator
        assert coord is not None and s.agent_os_store is not None
        s.agent_os_store.update_user_profile(role_summary="AI 产品总监", style_preferences=("简洁数据风",))
        matter = s.agent_os_store.upsert_matter(matter_id="M-a", title="星图商业化")
        coord.set_current_matter(matter.matter_id)

        client = _ScriptedClient(
            [
                # Step 1 after preflight confirm -> ask_user
                [
                    _tc("c_ask", "ask_user", {"question": "配色选深蓝还是极简白？", "options": ["深蓝", "极简白"]}),
                    TurnDone("tool_calls"),
                ],
                # Step 2 after user answers ask_user -> write HTML deliverable & register
                [
                    _tc(
                        "c_w",
                        "workspace_write",
                        {"path": "星图商业化汇报.html", "content": "<!doctype html><html><body><h1>星图商业化</h1></body></html>"},
                    ),
                    _tc(
                        "c_reg",
                        "artifact_register",
                        {"path": "星图商业化汇报.html", "title": "星图商业化汇报", "summary": "深蓝主题"},
                    ),
                    TurnDone("tool_calls"),
                ],
                [TextDelta("已按深蓝主题生成星图商业化汇报。"), TurnDone("stop")],
            ]
        )
        engine = NativeSlowBrainEngine(coord, config=cfg, model_client=client)
        s.slow_brain_engine = engine
        assert s.slow_brain_host is not None
        s.slow_brain_host.engine = engine

        try:
            # 1. Broad PPT request triggers Step-0 Personal Agent pre-flight WITHOUT hitting model!
            r1, st1 = await ag._try_codex_slow_brain(
                "帮我做一份产品汇报PPT",
                authority=ag._capture_authority(),
                text_input=True,
            )
            assert st1 == "asked" and r1 is not None and "星图商业化" in r1
            assert len(client.calls) == 0

            # 2. User picks option 1 -> launches native engine -> pauses on ask_user
            r2, st2 = await ag._try_codex_slow_brain(
                "选1",
                authority=ag._capture_authority(),
                text_input=True,
            )
            assert st2 == "asked" and r2 is not None and "深蓝" in r2
            assert len(client.calls) == 1

            # 3. User answers ask_user -> resumes exact thread -> registers & mirrors deliverable!
            r3, st3 = await ag._try_codex_slow_brain(
                "深蓝",
                authority=ag._capture_authority(),
                text_input=True,
            )
            assert st3 == "done" and r3 is not None
            assert "星图商业化汇报.html" in r3
            assert (tmp_path / "visible" / "星图商业化汇报.html").exists()

            # 4. Concurrent text routing in `run_text_once` while a slow-brain task is active
            steered_msgs: list[str] = []
            interrupted_ids: list[str] = []

            class _SpyEngine:
                engine_kind = "stardive_native"

                async def steer_task(self, t: TaskRecord, instruction: str) -> bool:
                    steered_msgs.append(instruction)
                    return True

                async def interrupt_task(self, t: TaskRecord) -> bool:
                    interrupted_ids.append(t.task_id)
                    return True

            active_t = TaskRecord(
                task_id="T-bg-1",
                matter_id=matter.matter_id,
                goal="做视频剪辑",
                status="running",
                milestone="正在剪辑第 2 段镜头…",
            )
            s.slow_brain_engine = _SpyEngine()
            s._active_slow_brain_task = active_t

            ws.sent.clear()
            await ag.run_text_once("做到哪了")
            assert any("第 2 段镜头" in t for t in ws.final_texts())
            assert steered_msgs == [] and interrupted_ids == []

            ws.sent.clear()
            await ag.run_text_once("顺便加一页竞品对比")
            assert steered_msgs == ["顺便加一页竞品对比"]
            assert any("已收到补充要求" in t for t in ws.final_texts())

            ws.sent.clear()
            await ag.run_text_once("停")
            assert interrupted_ids == ["T-bg-1"]
            assert any("已停止" in t for t in ws.final_texts())
        finally:
            s._active_slow_brain_task = None
            await ag.close()
            if s.agent_os_store is not None:
                s.agent_os_store.close()

    asyncio.run(_run())
