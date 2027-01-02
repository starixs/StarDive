"""Comprehensive offline tests for StarDive's `NativeSlowBrainEngine` and model-agnostic tools."""

from __future__ import annotations

import asyncio
import json
import sys
import zipfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from freefall.providers.base import ToolSpec
from freefall.providers.tool_stream import (
    AgentMessage,
    TaskRoutingHint,
    TextDelta,
    ToolCall,
    ToolCallReady,
    TurnDone,
    TurnEvent,
)
from freefall.stardive.agent_os.context_view import ContextViewBuilder
from freefall.stardive.agent_os.conversation import ConversationCoordinator
from freefall.stardive.agent_os.models import EvidenceState, TaskRecord
from freefall.stardive.agent_os.store import AgentOSStore
from freefall.stardive.engines.base import EngineApprovalDecision
from freefall.stardive.engines.desktop_mcp import (
    DesktopActionResult,
    DesktopBridgeHooks,
    DesktopObservation,
)
from freefall.stardive.engines.native.engine import NativeSlowBrainEngine
from freefall.stardive.engines.native.protocol import NativeEngineConfig
from freefall.stardive.engines.native.tools import build_default_tool_registry
from freefall.stardive.web_search import WebSearchItem, WebSearchResponse


class _ScriptedToolModelClient:
    """Deterministic offline fake `ToolModelClient` recording every request and emitting scripted turns."""

    model_name = "fake:native-scripted"
    supports_images = True
    supports_tools = True

    def __init__(self, turns: list[list[TurnEvent]], *, step_delay_s: float = 0.0) -> None:
        self._turns = list(turns)
        self._step_delay_s = step_delay_s
        self.calls: list[dict[str, Any]] = []

    async def stream_turn(
        self,
        messages: Sequence[AgentMessage],
        *,
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 4096,
        reasoning_effort: str | None = None,
        routing_hint: TaskRoutingHint | None = None,
        cancel_event: asyncio.Event | None = None,
    ):
        self.calls.append(
            {
                "messages": list(messages),
                "tool_names": [t.name for t in tools],
                "routing_hint": routing_hint,
                "reasoning_effort": reasoning_effort,
            }
        )
        idx = len(self.calls) - 1
        events = self._turns[idx] if idx < len(self._turns) else [TextDelta("done"), TurnDone("stop")]
        for ev in events:
            if self._step_delay_s > 0:
                await asyncio.sleep(self._step_delay_s)
            if cancel_event is not None and cancel_event.is_set():
                yield TurnDone("cancelled")
                return
            yield ev


def _tc(cid: str, name: str, args: dict[str, Any]) -> ToolCallReady:
    return ToolCallReady(ToolCall(call_id=cid, name=name, arguments_json=json.dumps(args, ensure_ascii=False), arguments=args))


def _make_harness(tmp_path: Path, client: _ScriptedToolModelClient, *, web_search_fn=None):
    store = AgentOSStore(db_path=":memory:", markdown_dir=tmp_path / "agent_os")
    coord = ConversationCoordinator(store, conversation_id="C-native")
    views = ContextViewBuilder(coord)
    reg = build_default_tool_registry(web_search_fn=web_search_fn)
    engine = NativeSlowBrainEngine(
        coord,
        model_client=client,
        tool_registry=reg,
        engine_config=NativeEngineConfig(spill_threshold_chars=300, max_steps=10, progress_throttle_s=0.0, progress_min_chars=1),
    )
    return store, coord, views, engine


def test_zero_tool_streaming_longform_hides_desktop_tools_and_streams_deltas(tmp_path: Path) -> None:
    client = _ScriptedToolModelClient([[TextDelta("第一段总结。"), TextDelta("第二段结论。"), TurnDone("stop")]])
    store, coord, views, engine = _make_harness(tmp_path, client)
    partials: list[str] = []

    async def run() -> None:
        probe = await engine.probe()
        assert probe.installed and probe.callable
        task = TaskRecord(task_id="T-lf", matter_id=None, goal="写一份600字周报", status="queued", run_id="run-lf")
        view = views.build_slow_brain_view(task=task, raw_utterance="写一份600字周报", intent_hint="写一份600字周报")
        res = await engine.start_task(
            task,
            view,
            workdir=tmp_path / "ws",
            allow_tools=False,
            allow_desktop=False,
            progress_callback=lambda ev: partials.append(str(ev.get("cumulative") or "")) if ev.get("kind") == "text_delta" else None,
        )
        assert res.status == "completed"
        assert res.evidence_state == EvidenceState.VERIFIED
        assert res.final_text == "第一段总结。第二段结论。"
        assert client.calls[0]["tool_names"] == []
        assert client.calls[0]["routing_hint"].task_kind == "longform"
        assert len(partials) >= 2 and partials[-1] == "第一段总结。第二段结论。"

    try:
        asyncio.run(run())
    finally:
        store.close()


def test_multi_step_skill_search_workspace_edit_and_magic_header_verification(tmp_path: Path) -> None:
    async def fake_search(query: str, **kwargs: Any) -> WebSearchResponse:
        return WebSearchResponse(
            ok=True,
            provider="raixis",
            query=query,
            freshness="oneDay",
            results=(WebSearchItem(title="2027 新能源趋势", snippet="增长 35%", site_name="行业报告", date="2027-01-01", url="https://example.com/r"),),
        )

    ws = tmp_path / "ws"
    # Pre-create a fake corrupt .pptx to verify bad magic rejection, plus a real zip .pptx via script.
    client = _ScriptedToolModelClient(
        [
            [_tc("c1", "skill_load", {"skill_id": "ppt-deck"}), _tc("c2", "web_search", {"query": "2027 新能源"}), TurnDone("tool_calls")],
            [_tc("c3", "workspace_write", {"path": "fake.pptx", "content": "not a zip"}), _tc("c4", "artifact_register", {"path": "fake.pptx", "title": "假PPT"}), TurnDone("tool_calls")],
            [_tc("c5", "workspace_write", {"path": "新能源汇报.html", "content": "<html><h1>初稿</h1></html>"}), _tc("c6", "workspace_edit", {"path": "新能源汇报.html", "old_text": "初稿", "new_text": "2027 新能源趋势 35%"}), _tc("c7", "artifact_register", {"path": "新能源汇报.html", "title": "新能源趋势幻灯片", "summary": "含最新 35% 增长数据"}), TurnDone("tool_calls")],
            [TextDelta("已完成 2027 新能源趋势演示文稿，包含最新 35% 增长数据。"), TurnDone("stop")],
        ]
    )
    store, coord, views, engine = _make_harness(tmp_path, client, web_search_fn=fake_search)

    async def run() -> None:
        m = store.upsert_matter(matter_id="M-1", title="新能源项目")
        assert m is not None
        task = TaskRecord(task_id="T-ppt", matter_id="M-1", goal="做新能源PPT", status="queued", run_id="run-ppt")
        view = views.build_slow_brain_view(task=task, raw_utterance="做新能源PPT", intent_hint="做新能源PPT")
        res = await engine.start_task(task, view, workdir=ws)
        assert res.status == "completed"
        assert "35%" in (ws / "新能源汇报.html").read_text(encoding="utf-8")
        # After skill_load("ppt-deck"), subsequent calls carry skill-enriched routing kind!
        assert client.calls[1]["routing_hint"].task_kind == "deliverable:ppt-deck"
        # Fake .pptx was rejected by magic-header validator; valid HTML was registered
        titles = [a.title for a in res.artifacts]
        assert "新能源趋势幻灯片" in titles
        assert "假PPT" not in titles
        # Verify tool output for fake.pptx contained magic-header failure
        tool_msgs = [m.content for m in client.calls[2]["messages"] if m.role == "tool"]
        assert any("invalid_office_zip_header" in t for t in tool_msgs)

    try:
        asyncio.run(run())
    finally:
        store.close()


def test_shell_security_env_redaction_and_process_group_hard_stop(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-must-not-leak")
    monkeypatch.setenv("RAIXIS_ACCESS_TOKEN", "raixis-secret-token")
    ws = tmp_path / "ws"
    marker = ws / "zombie_marker.txt"

    # 1) Destructive shell denied, env scrubbed, outside workspace write denied
    client = _ScriptedToolModelClient(
        [
            [
                _tc("c1", "shell_exec", {"command": "rm -rf /"}),
                _tc("c2", "shell_exec", {"command": f"{sys.executable} -c \"import os; print(os.environ.get('OPENAI_API_KEY', 'CLEAN'), os.environ.get('RAIXIS_ACCESS_TOKEN', 'CLEAN'))\""}),
                _tc("c3", "workspace_write", {"path": "../escape.txt", "content": "bad"}),
                TurnDone("tool_calls"),
            ],
            [TextDelta("已确认安全限制生效。"), TurnDone("stop")],
        ]
    )
    store, coord, views, engine = _make_harness(tmp_path, client)

    async def run_security() -> None:
        task = TaskRecord(task_id="T-sec", matter_id=None, goal="安全检查", status="queued", run_id="run-sec")
        view = views.build_slow_brain_view(task=task, raw_utterance="安全检查", intent_hint="安全检查")
        res = await engine.start_task(task, view, workdir=ws)
        assert res.evidence_state == EvidenceState.DENIED
        tool_outputs = [m.content for m in client.calls[1]["messages"] if m.role == "tool"]
        assert any("硬拦截" in o for o in tool_outputs)
        assert any("CLEAN CLEAN" in o for o in tool_outputs)
        assert any("outside_workspace_denied" in o for o in tool_outputs)
        assert not (tmp_path / "escape.txt").exists()

    # 2) Long-running child + grandchild script killed cleanly on interrupt_task
    ws.mkdir(parents=True, exist_ok=True)
    started_flag = ws / "started.txt"
    grandchild_py = ws / "grandchild.py"
    parent_py = ws / "parent.py"
    grandchild_py.write_text(
        f"import pathlib, time\ntime.sleep(0.5)\npathlib.Path({str(marker)!r}).write_text('ZOMBIE')\n",
        encoding="utf-8",
    )
    parent_py.write_text(
        f"import pathlib, subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, {str(grandchild_py)!r}])\n"
        f"pathlib.Path({str(started_flag)!r}).write_text('OK')\n"
        f"time.sleep(5)\n",
        encoding="utf-8",
    )
    bg_script = f'"{sys.executable}" "{parent_py}"'
    client_kill = _ScriptedToolModelClient(
        [
            [_tc("ck", "shell_exec", {"command": bg_script, "timeout_s": 10}), TurnDone("tool_calls")],
            [TextDelta("done"), TurnDone("stop")],
        ]
    )
    engine_kill = NativeSlowBrainEngine(coord, model_client=client_kill)

    async def run_kill() -> None:
        task = TaskRecord(task_id="T-kill", matter_id=None, goal="跑长脚本", status="queued", run_id="run-kill")
        view = views.build_slow_brain_view(task=task, raw_utterance="跑长脚本", intent_hint="跑长脚本")
        bg = asyncio.create_task(engine_kill.start_task(task, view, workdir=ws))
        for _ in range(40):
            if started_flag.exists():
                break
            await asyncio.sleep(0.02)
        assert started_flag.exists()
        stopped = await engine_kill.interrupt_task(task)
        assert stopped is True
        res = await bg
        assert res.status == "interrupted"
        await asyncio.sleep(0.6)
        assert not marker.exists()

    try:
        asyncio.run(run_security())
        asyncio.run(run_kill())
    finally:
        store.close()


def test_steer_ask_user_checkpoint_resume_and_privacy_epoch_fence(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    # Turn 1 asks user -> pauses with checkpoint; Turn 2 resumes and receives live steer.
    client1 = _ScriptedToolModelClient(
        [[_tc("c_ask", "ask_user", {"question": "配色选蓝还是绿？", "options": ["深蓝", "翠绿"]}), TurnDone("tool_calls")]]
    )
    store, coord, views, engine = _make_harness(tmp_path, client1)

    async def run() -> None:
        store.upsert_matter(matter_id="M-ck", title="品牌画册")
        task = TaskRecord(task_id="T-ck", matter_id="M-ck", goal="做品牌画册", status="queued", run_id="run-ck-1")
        view = views.build_slow_brain_view(task=task, raw_utterance="做品牌画册", intent_hint="做品牌画册")

        r1 = await engine.start_task(task, view, workdir=ws)
        assert r1.status == "awaiting_input"
        assert "深蓝" in r1.final_text
        saved_task = store.get_task("T-ck")
        assert saved_task is not None and saved_task.needs_input and saved_task.engine_thread_id == r1.thread_id

        # Resume on the exact saved thread + inject live steering between step 0 and step 1
        client2 = _ScriptedToolModelClient(
            [
                [_tc("c_w", "workspace_write", {"path": "draft.md", "content": "初稿深蓝"}), TurnDone("tool_calls")],
                [TextDelta("已按深蓝并融入中途补充的精简要求完成。"), TurnDone("stop")],
            ],
            step_delay_s=0.05,
        )
        engine._explicit_model_client = client2
        resume_coro = asyncio.create_task(
            engine.resume_task(saved_task, view, workdir=ws, followup_prompt="选深蓝")
        )
        await asyncio.sleep(0.03)
        steered = await engine.steer_task(saved_task, "顺便把标题再精简一点")
        assert steered is True
        r2 = await resume_coro
        assert r2.status == "completed"
        assert r2.thread_id == r1.thread_id
        # Verify checkpoint restored earlier ask_user turn AND live steer was appended before step 2!
        step1_msgs = client2.calls[0]["messages"]
        assert any(m.role == "tool" and m.tool_name == "ask_user" and "选深蓝" in m.content for m in step1_msgs)
        step2_msgs = client2.calls[1]["messages"]
        assert any("顺便把标题再精简一点" in m.content for m in step2_msgs)

        # Forget matter -> bumps privacy_epoch -> old thread is no longer authorized to restore checkpoint!
        coord.forget_matter("M-ck")
        assert not store.is_authorized_engine_thread(engine_kind="stardive_native", thread_id=r1.thread_id, matter_id="M-ck")

    try:
        asyncio.run(run())
    finally:
        store.close()


def test_desktop_observe_and_act_enforces_fresh_observation_and_no_unknown_replay(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    win_state = {"id": "com.apple.Safari#Home"}
    exec_calls: list[str] = []

    async def fake_observe(include_ax: bool, include_image: bool) -> DesktopObservation:
        return DesktopObservation(
            ok=True,
            frame_seq=10,
            width=1000,
            height=1000,
            window_identity=win_state["id"],
            frontmost_app="Safari",
            window_title="Home",
            jpeg_bytes=b"\xff\xd8\xff\xe0FAKEJPEG" if include_image else b"",
            ax_summary='- button "提交" @(500,500)' if include_ax else "",
        )

    async def fake_execute(cmd, wire: str, obs: DesktopObservation) -> DesktopActionResult:
        exec_calls.append(wire)
        if "900" in wire:
            return DesktopActionResult(ok=False, receipt="effect_unknown", error="effect_unknown")
        return DesktopActionResult(ok=True, receipt="ok")

    hooks = DesktopBridgeHooks(
        observe=fake_observe,
        execute=fake_execute,
        current_window_identity=lambda: win_state["id"],
    )

    class _DynamicDesktopClient:
        model_name = "fake:desktop"
        supports_images = True
        supports_tools = True

        def __init__(self) -> None:
            self.step = 0
            self.obs_id = ""
            self.tool_results: list[str] = []

        async def stream_turn(self, messages, *, tools=(), **kwargs):
            for m in messages:
                if m.role == "tool":
                    self.tool_results.append(m.content)
                    if "observation_id=" in m.content:
                        self.obs_id = m.content.splitlines()[0].split("=", 1)[1].strip()
            self.step += 1
            if self.step == 1:
                yield _tc("d1", "screen_observe", {"include_ax": True, "include_image": True})
                yield TurnDone("tool_calls")
            elif self.step == 2:
                # Mutate window BEFORE clicking with stale observation -> must be rejected!
                win_state["id"] = "com.tencent.xinWeChat#Chat"
                yield _tc("d2", "desktop_act", {"observation_id": self.obs_id, "dsl_line": "click 500 500", "action_key": "k1"})
                yield TurnDone("tool_calls")
            elif self.step == 3:
                # Re-observe fresh window -> act -> returns unknown
                yield _tc("d3", "screen_observe", {"include_ax": False, "include_image": False})
                yield TurnDone("tool_calls")
            elif self.step == 4:
                yield _tc("d4", "desktop_act", {"observation_id": self.obs_id, "dsl_line": "click 900 900", "action_key": "send_once"})
                yield TurnDone("tool_calls")
            elif self.step == 5:
                # Attempt to replay same unknown action_key -> MUST be blocked by replay fence!
                yield _tc("d5", "desktop_act", {"observation_id": self.obs_id, "dsl_line": "click 900 900", "action_key": "send_once"})
                yield TurnDone("tool_calls")
            else:
                yield TextDelta("桌面检查完成。")
                yield TurnDone("stop")

    dyn = _DynamicDesktopClient()
    store, coord, views, engine = _make_harness(tmp_path, dyn)  # type: ignore[arg-type]

    async def run() -> None:
        task = TaskRecord(task_id="T-desk", matter_id=None, goal="点按钮", status="queued", run_id="run-desk")
        view = views.build_slow_brain_view(task=task, raw_utterance="点按钮", intent_hint="点按钮")
        res = await engine.start_task(task, view, workdir=ws, desktop_hooks=hooks, allow_desktop=True)
        assert res.status == "completed"
        # Stale click 500 500 was never executed; click 900 900 executed ONCE and second replay blocked!
        assert exec_calls == ["click 900 900"]
        assert any("observation_window_changed" in r for r in dyn.tool_results)
        assert any("unknown_effect_must_verify" in r for r in dyn.tool_results)

    try:
        asyncio.run(run())
    finally:
        store.close()


def test_consecutive_tool_failures_trip_circuit_breaker(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    client = _ScriptedToolModelClient(
        [
            [_tc("f1", "workspace_read", {"path": "missing.txt"}), TurnDone("tool_calls")],
            [_tc("f2", "workspace_read", {"path": "missing.txt"}), TurnDone("tool_calls")],
            [_tc("f3", "workspace_read", {"path": "missing.txt"}), TurnDone("tool_calls")],
            [TextDelta("unreachable"), TurnDone("stop")],
        ]
    )
    store, coord, views, engine = _make_harness(tmp_path, client)

    async def run() -> None:
        task = TaskRecord(task_id="T-cb", matter_id=None, goal="读不存在文件", status="queued", run_id="run-cb")
        view = views.build_slow_brain_view(task=task, raw_utterance="读不存在文件", intent_hint="读不存在文件")
        res = await engine.start_task(task, view, workdir=ws)
        assert res.status == "failed"
        assert res.error == "consecutive_tool_failures"
        assert len(client.calls) == 3

    try:
        asyncio.run(run())
    finally:
        store.close()
