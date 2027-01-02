"""Sidecar Async Host and 5-level concurrent input router for StarDive's slow brain.

Mounted on `Session`, `SlowBrainHost` decouples slow-brain execution from the live voice/text
turn loop so:
- Step 0 `PreFlightAlignment` can pause and confirm scope before launching heavy model loops;
- Heavy deliverable runs can execute asynchronously in the background while the fast brain
  stays responsive to progress queries, live steering, independent fast-brain tasks, or stops;
- Both voice and text share the exact same 5-level deterministic priority arbitration:
    1. STOP
    2. ANSWER_ASK
    3. QUERY_PROGRESS
    4. FAST_BRAIN_PREEMPT
    5. STEER_SLOW_BRAIN
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from freefall.config import Config
from freefall.providers.base import Frame
from freefall.providers.tool_stream import TaskRoutingHint
from freefall.stardive.agent_os.context_view import ContextViewBuilder
from freefall.stardive.agent_os.conversation import ConversationCoordinator
from freefall.stardive.agent_os.models import EvidenceState, TaskRecord
from freefall.stardive.engines.base import (
    ApprovalCallback,
    EngineTaskResult,
    ProgressCallback,
    SlowBrainEngine,
)
from freefall.stardive.engines.desktop_mcp import DesktopBridgeHooks
from freefall.stardive.engines.native.preflight import (
    PreFlightAlignment,
    resolve_preflight_reply,
)
from freefall.stardive.engines.native.protocol import PreFlightDecision

_log = logging.getLogger(__name__)

# Priority 1: Explicit stop/cancel commands (always win over every other concurrent rule).
_STOP_RE = re.compile(
    r"^(?:请|先|快|帮我)?(?:停|停下|停一下|停止|别做了|不用做了|不要做了|取消|终止|算了|放弃|先停|stop|cancel|abort)"
    r"(?:吧|了|一下|掉|任务|制作|吧！|！|!|。|\.)*$",
    re.I,
)

# Priority 3: Pure progress / status queries while slow brain is running.
_PROGRESS_QUERY_RE = re.compile(
    r"(?:做到哪(?:里|儿)?了|做完(?:了)?吗|好了(?:吗|没|没有)|进度(?:怎么样|如何|多少)?|"
    r"还要多久|还需要多久|第几步|搞定了(?:吗|没)|还在做吗|进展(?:怎么样|如何))",
    re.I,
)

# Steering cues that clearly modify or supplement the active deliverable/task.
_STEER_DELIVERABLE_CUE_RE = re.compile(
    r"(?:加一页|加个|加上|补充|顺便把|改成|换成|改为|调整|删掉|删除|去掉|不要放|别放|"
    r"配色|字体|排版|风格|主题|标题|封面|目录|结尾|总结页|竞品|对比|数据|图表|案例|"
    r"第[一二三四五六七八九十\d]+页|每页|再精简|详细一点|短一点|长一点|英文|中文|"
    r"输出|导出|格式|pdf|pptx|ppt|excel|word|html|视频|字幕|配乐|剪辑|节奏)",
    re.I,
)

# Priority 4: Clearly independent fast-brain actions / side questions unrelated to modifying the active deliverable.
_FAST_PREEMPT_RE = re.compile(
    r"^(?:先|顺便|帮我|请问|查一下|看看)?(?:"
    r"(?:打开|切到|切换到|关掉|关闭|最小化|最大化|点一下|点击|搜一下|搜索).{1,24}|"
    r"(?:今天|明天|后天)?.{0,6}(?:天气|温度|几点|日期|星期几|时间).{0,10}|"
    r"(?:发条|发个|回条|回个|看看)(?:微信|消息|邮件|飞书|钉钉|短信).{0,24}|"
    r"(?:播放|暂停|切歌|调大音量|调小音量|静音).{0,16}"
    r")[？?。!！]*$",
    re.I,
)


class ConcurrentInputAction(str, Enum):
    """5-level deterministic action for user input arriving while a slow-brain run is active."""

    STOP = "stop"
    ANSWER_ASK = "answer_ask"
    QUERY_PROGRESS = "query_progress"
    FAST_BRAIN_PREEMPT = "fast_brain_preempt"
    STEER_SLOW_BRAIN = "steer_slow_brain"
    NONE = "none"


@dataclass
class ActiveSlowBrainRun:
    """In-memory handle tracking one active or paused slow-brain run on a `Session`."""

    task: TaskRecord
    raw_utterance: str
    workdir: Path
    status: str = "running"  # awaiting_preflight | running | awaiting_input | completed | interrupted | failed
    milestone: str = "正在准备开始…"
    started_at: float = field(default_factory=time.monotonic)
    updated_at: float = field(default_factory=time.monotonic)
    preflight_decision: PreFlightDecision | None = None
    pending_question: str = ""
    desktop_hooks: DesktopBridgeHooks | None = None
    allow_desktop: bool = False
    target_artifact_ref: str | None = None
    allow_tools: bool = True
    initial_frame: Frame | None = None
    routing_hint: TaskRoutingHint | None = None
    reasoning_effort: str | None = None
    model_client_override: Any | None = None
    asyncio_task: asyncio.Task[EngineTaskResult] | None = None
    last_result: EngineTaskResult | None = None

    @property
    def is_live(self) -> bool:
        return self.status in ("awaiting_preflight", "running", "awaiting_input")

    @property
    def is_running(self) -> bool:
        return self.status == "running"

    @property
    def is_awaiting_reply(self) -> bool:
        return self.status in ("awaiting_preflight", "awaiting_input")


@dataclass(frozen=True)
class SubmitOutcome:
    """Result returned by `SlowBrainHost.submit(...)`."""

    status: str  # awaiting_preflight | started_background | completed | awaiting_input | interrupted | failed
    reply_text: str = ""
    run: ActiveSlowBrainRun | None = None
    result: EngineTaskResult | None = None
    decision: PreFlightDecision | None = None


@dataclass(frozen=True)
class ConcurrentDispatchResult:
    """Result returned by `SlowBrainHost.handle_concurrent_input(...)`."""

    action: ConcurrentInputAction
    handled: bool
    reply_text: str = ""
    desktop_conflict: bool = False
    submit_outcome: SubmitOutcome | None = None


CompletionCallback = Callable[[ActiveSlowBrainRun, EngineTaskResult], Awaitable[None] | None]


def classify_concurrent_input(
    text: str,
    *,
    active_run: ActiveSlowBrainRun | None,
) -> ConcurrentInputAction:
    """Classify a concurrent voice or text input using strict 5-level priority arbitration.

    Order:
    1. `STOP`: explicit stop/cancel overrides everything (including pending questions).
    2. `ANSWER_ASK`: if waiting on pre-flight scope confirmation or `ask_user`, answer & resume.
    3. `QUERY_PROGRESS`: status/progress inquiry returns live milestone without disturbing run.
    4. `FAST_BRAIN_PREEMPT`: clearly independent fast-brain action/side-query (no deliverable edit cues).
    5. `STEER_SLOW_BRAIN`: default live steering supplement into the running slow brain.
    """
    if active_run is None or not active_run.is_live:
        return ConcurrentInputAction.NONE

    cleaned = (text or "").strip()
    if not cleaned:
        return ConcurrentInputAction.NONE

    # Priority 1: STOP always wins.
    if _STOP_RE.match(cleaned):
        return ConcurrentInputAction.STOP

    # Priority 2: Answering pending pre-flight confirmation or `ask_user`.
    if active_run.is_awaiting_reply:
        return ConcurrentInputAction.ANSWER_ASK

    # Priority 3: Progress query while running.
    if _PROGRESS_QUERY_RE.search(cleaned) and not _STEER_DELIVERABLE_CUE_RE.search(cleaned):
        return ConcurrentInputAction.QUERY_PROGRESS

    # Priority 4: Independent fast-brain side action or quick factual check.
    if _FAST_PREEMPT_RE.match(cleaned) and not _STEER_DELIVERABLE_CUE_RE.search(cleaned):
        return ConcurrentInputAction.FAST_BRAIN_PREEMPT

    # Priority 5: Live steering into active slow-brain run.
    return ConcurrentInputAction.STEER_SLOW_BRAIN


class SlowBrainHost:
    """Session-mounted Sidecar async host managing slow-brain lifecycle and concurrent input."""

    def __init__(
        self,
        coordinator: ConversationCoordinator,
        context_views: ContextViewBuilder,
        engine: SlowBrainEngine,
        *,
        config: Config | None = None,
        preflight: PreFlightAlignment | None = None,
        on_progress: ProgressCallback | None = None,
        on_complete: CompletionCallback | None = None,
    ) -> None:
        self.coord = coordinator
        self.views = context_views
        self.engine = engine
        self.config = config
        self.preflight = preflight or PreFlightAlignment()
        self._default_on_progress = on_progress
        self._default_on_complete = on_complete
        self._active_run: ActiveSlowBrainRun | None = None

    @property
    def active_run(self) -> ActiveSlowBrainRun | None:
        if self._active_run is not None and not self._active_run.is_live:
            return None
        return self._active_run

    @property
    def is_running(self) -> bool:
        run = self.active_run
        return bool(run is not None and run.is_running)

    @property
    def is_awaiting_reply(self) -> bool:
        run = self.active_run
        return bool(run is not None and run.is_awaiting_reply)

    @property
    def desktop_active(self) -> bool:
        run = self.active_run
        if run is None or not run.is_running:
            return False
        bridge_fn = getattr(self.engine, "active_desktop_bridge", None)
        if callable(bridge_fn):
            bridge = bridge_fn(run.task.task_id)
            if bridge is not None:
                return bool(getattr(bridge, "desktop_used", False))
        return False

    def recover_interrupted_on_startup(self) -> list[TaskRecord]:
        """Mark any leftover `running` tasks from a previous crashed process as `interrupted`."""
        recovered: list[TaskRecord] = []
        store = self.coord.store
        epoch = store.privacy_epoch()
        for t in store.list_tasks(statuses=("running",), limit=50):
            updated = TaskRecord(
                task_id=t.task_id,
                matter_id=t.matter_id,
                goal=t.goal,
                status="interrupted",
                evidence_state=t.evidence_state,
                run_id=t.run_id,
                revision=t.revision,
                engine_kind=t.engine_kind,
                engine_thread_id=t.engine_thread_id,
                target_id=t.target_id,
                target_generation=t.target_generation,
                milestone="上次任务因程序退出已暂停，可随时说「继续」恢复。",
                needs_input=False,
                privacy_epoch=t.privacy_epoch,
            )
            if store.upsert_task(updated, expected_privacy_epoch=epoch):
                recovered.append(updated)
        return recovered

    async def _emit_progress_event(
        self,
        run: ActiveSlowBrainRun,
        payload: dict[str, Any],
        extra_cb: ProgressCallback | None,
    ) -> None:
        summary = str(payload.get("summary") or "").strip()
        if summary:
            run.milestone = summary
            run.updated_at = time.monotonic()
        for cb in (extra_cb, self._default_on_progress):
            if cb is None:
                continue
            try:
                out = cb(payload)
                if inspect.isawaitable(out):
                    await out
            except Exception as exc:
                _log.debug("slow_brain_host_progress_err err=%s", type(exc).__name__)

    async def _notify_complete(
        self,
        run: ActiveSlowBrainRun,
        result: EngineTaskResult,
        extra_cb: CompletionCallback | None,
    ) -> None:
        for cb in (extra_cb, self._default_on_complete):
            if cb is None:
                continue
            try:
                out = cb(run, result)
                if inspect.isawaitable(out):
                    await out
            except Exception as exc:
                _log.debug("slow_brain_host_complete_err err=%s", type(exc).__name__)

    def _default_workdir(self, matter_id: str | None) -> Path:
        data_dir = str(getattr(self.config, "data_dir", "") or "").strip()
        slug = matter_id or "default"
        if data_dir:
            return Path(data_dir).expanduser() / "workspaces" / slug
        return Path.home() / ".stardive" / "workspaces" / slug

    async def submit(
        self,
        utterance: str,
        *,
        workdir: Path | None = None,
        background: bool = True,
        skip_preflight: bool = False,
        is_pure_longform: bool = False,
        matter_id_override: str | None = None,
        use_unbound_matter: bool = False,
        target_artifact_ref: str | None = None,
        approval_callback: ApprovalCallback | None = None,
        progress_callback: ProgressCallback | None = None,
        complete_callback: CompletionCallback | None = None,
        desktop_hooks: DesktopBridgeHooks | None = None,
        allow_tools: bool = True,
        allow_desktop: bool | None = None,
        initial_frame: Frame | None = None,
        routing_hint: TaskRoutingHint | None = None,
        reasoning_effort: str | None = None,
        model_client_override: Any | None = None,
    ) -> SubmitOutcome:
        """Evaluate Step 0 pre-flight alignment and launch a slow-brain run (background or awaited)."""
        cleaned = (utterance or "").strip()
        eff_matter: str | None = (
            None
            if use_unbound_matter
            else (matter_id_override if matter_id_override is not None else self.coord.current_matter_id)
        )

        # Step 0: Personal Agent pre-flight alignment before launching heavy tool loops.
        if not skip_preflight and allow_tools and not is_pure_longform:
            decision = self.preflight.evaluate(
                cleaned,
                coordinator=self.coord,
                current_matter_id=eff_matter,
                is_pure_longform=False,
            )
            if decision.action in ("confirm_scope", "clarify_required"):
                ws = workdir or self._default_workdir(eff_matter)
                placeholder_task = TaskRecord(
                    task_id=f"T-{uuid.uuid4().hex[:8]}",
                    matter_id=eff_matter,
                    goal=cleaned,
                    status="awaiting_input",
                    evidence_state=EvidenceState.PLANNED,
                    run_id=f"run-{uuid.uuid4().hex[:8]}",
                    engine_kind=self.engine.engine_kind,
                    needs_input=True,
                    milestone="等待你的确认…",
                    privacy_epoch=self.coord.store.privacy_epoch(),
                )
                run = ActiveSlowBrainRun(
                    task=placeholder_task,
                    raw_utterance=cleaned,
                    workdir=ws,
                    status="awaiting_preflight",
                    milestone="等待你确认背景与范围…",
                    preflight_decision=decision,
                    pending_question=decision.question,
                    desktop_hooks=desktop_hooks,
                    allow_desktop=bool(allow_desktop) if allow_desktop is not None else (desktop_hooks is not None),
                    target_artifact_ref=target_artifact_ref,
                    allow_tools=allow_tools,
                    initial_frame=initial_frame,
                    routing_hint=routing_hint,
                    reasoning_effort=reasoning_effort,
                    model_client_override=model_client_override,
                )
                self._active_run = run
                return SubmitOutcome(
                    status="awaiting_preflight",
                    reply_text=decision.question,
                    run=run,
                    decision=decision,
                )
            if decision.resolved_matter_id is not None and not use_unbound_matter:
                eff_matter = decision.resolved_matter_id
            if not target_artifact_ref and decision.resolved_artifact_ref:
                target_artifact_ref = decision.resolved_artifact_ref

        return await self._launch_engine_run(
            utterance=cleaned,
            matter_id=eff_matter,
            target_artifact_ref=target_artifact_ref,
            workdir=workdir or self._default_workdir(eff_matter),
            background=background,
            resume_task_record=None,
            followup_prompt="",
            approval_callback=approval_callback,
            progress_callback=progress_callback,
            complete_callback=complete_callback,
            desktop_hooks=desktop_hooks,
            allow_tools=allow_tools,
            allow_desktop=(desktop_hooks is not None) if allow_desktop is None else bool(allow_desktop and desktop_hooks is not None),
            initial_frame=initial_frame,
            routing_hint=routing_hint,
            reasoning_effort=reasoning_effort,
            model_client_override=model_client_override,
        )

    async def _launch_engine_run(
        self,
        *,
        utterance: str,
        matter_id: str | None,
        target_artifact_ref: str | None,
        workdir: Path,
        background: bool,
        resume_task_record: TaskRecord | None,
        followup_prompt: str,
        approval_callback: ApprovalCallback | None,
        progress_callback: ProgressCallback | None,
        complete_callback: CompletionCallback | None,
        desktop_hooks: DesktopBridgeHooks | None,
        allow_tools: bool,
        allow_desktop: bool,
        initial_frame: Frame | None,
        routing_hint: TaskRoutingHint | None,
        reasoning_effort: str | None,
        model_client_override: Any | None,
    ) -> SubmitOutcome:
        store = self.coord.store
        resumable = resume_task_record
        if resumable is None and matter_id and allow_tools:
            prior_tasks = store.list_tasks(matter_id=matter_id, limit=5)
            resumable = next(
                (t for t in prior_tasks if t.engine_kind == self.engine.engine_kind and t.engine_thread_id),
                None,
            )

        task_id = resumable.task_id if resumable is not None else f"T-{uuid.uuid4().hex[:8]}"
        task = TaskRecord(
            task_id=task_id,
            matter_id=matter_id,
            goal=utterance if resume_task_record is None else resume_task_record.goal,
            status="queued",
            evidence_state=EvidenceState.PLANNED,
            run_id=f"run-{uuid.uuid4().hex[:8]}",
            revision=(resumable.revision + 1) if resumable is not None else 1,
            engine_kind=self.engine.engine_kind,
            engine_thread_id=resumable.engine_thread_id if resumable is not None else "",
            privacy_epoch=store.privacy_epoch(),
        )
        store.upsert_task(task)
        view = self.views.build_slow_brain_view(
            task=task,
            raw_utterance=utterance,
            intent_hint=utterance,
            target_artifact_ref=target_artifact_ref,
        )

        run = ActiveSlowBrainRun(
            task=task,
            raw_utterance=utterance,
            workdir=workdir,
            status="running",
            milestone="正在整理内容与规划…",
            desktop_hooks=desktop_hooks,
            allow_desktop=allow_desktop,
            target_artifact_ref=target_artifact_ref,
            allow_tools=allow_tools,
            initial_frame=initial_frame,
            routing_hint=routing_hint,
            reasoning_effort=reasoning_effort,
            model_client_override=model_client_override,
        )
        self._active_run = run

        async def _progress_proxy(ev: dict[str, Any]) -> None:
            await self._emit_progress_event(run, ev, progress_callback)

        is_resume = bool(resumable is not None and resumable.engine_thread_id)
        call_fn = self.engine.resume_task if is_resume else self.engine.start_task
        call_kwargs: dict[str, Any] = {"workdir": workdir}
        if is_resume:
            call_kwargs["followup_prompt"] = followup_prompt or utterance

        # Inspect engine signature so both `NativeSlowBrainEngine` and `CodexSlowBrainEngine` work seamlessly.
        optional_kwargs: dict[str, Any] = {
            "approval_callback": approval_callback,
            "progress_callback": _progress_proxy,
            "desktop_hooks": desktop_hooks,
            "allow_tools": allow_tools,
            "allow_desktop": allow_desktop,
            "initial_frame": initial_frame,
            "routing_hint": routing_hint,
            "reasoning_effort": reasoning_effort,
            "model_client_override": model_client_override,
        }
        try:
            sig = inspect.signature(call_fn)
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            for k, v in optional_kwargs.items():
                if k in sig.parameters or has_var_kw:
                    call_kwargs[k] = v
        except (TypeError, ValueError):
            call_kwargs["progress_callback"] = _progress_proxy
            if desktop_hooks is not None:
                call_kwargs["desktop_hooks"] = desktop_hooks

        async def _execute() -> EngineTaskResult:
            try:
                res = await call_fn(task, view, **call_kwargs)
            except asyncio.CancelledError:
                res = EngineTaskResult(
                    engine_kind=self.engine.engine_kind,
                    task_id=task.task_id,
                    run_id=task.run_id,
                    thread_id=task.engine_thread_id,
                    status="interrupted",
                    evidence_state=EvidenceState.NOT_EXECUTED,
                    final_text="",
                    error="cancelled",
                )
            except Exception as exc:
                _log.warning("slow_brain_host_exec_err err=%s", type(exc).__name__)
                res = EngineTaskResult(
                    engine_kind=self.engine.engine_kind,
                    task_id=task.task_id,
                    run_id=task.run_id,
                    thread_id=task.engine_thread_id,
                    status="failed",
                    evidence_state=EvidenceState.UNKNOWN,
                    final_text="",
                    error=type(exc).__name__,
                )

            run.last_result = res
            run.updated_at = time.monotonic()
            # Keep thread_id synced on run.task for follow-up resume after `ask_user`.
            if res.thread_id:
                run.task = TaskRecord(
                    task_id=run.task.task_id,
                    matter_id=run.task.matter_id,
                    goal=run.task.goal,
                    status=res.status,
                    evidence_state=res.evidence_state,
                    run_id=res.run_id or run.task.run_id,
                    revision=run.task.revision,
                    engine_kind=self.engine.engine_kind,
                    engine_thread_id=res.thread_id,
                    milestone=run.milestone,
                    needs_input=(res.status == "awaiting_input"),
                    privacy_epoch=run.task.privacy_epoch,
                )
            if res.status == "awaiting_input":
                run.status = "awaiting_input"
                run.pending_question = res.final_text
                run.milestone = "等待你的确认…"
            elif res.status == "completed":
                run.status = "completed"
                run.milestone = "已完成"
            elif res.status in ("interrupted", "cancelled"):
                run.status = "interrupted"
                run.milestone = "已停止"
            else:
                run.status = "failed"
                run.milestone = "未能完成"
            await self._notify_complete(run, res, complete_callback)
            return res

        if background:
            bg_task = asyncio.create_task(_execute(), name=f"stardive-slow-brain-{task.task_id}")
            run.asyncio_task = bg_task
            return SubmitOutcome(
                status="started_background",
                reply_text="正在后台为你制作，期间随时可以补充要求、问进度，或说「停」取消。",
                run=run,
            )

        res = await _execute()
        return SubmitOutcome(
            status=res.status,
            reply_text=res.final_text,
            run=run,
            result=res,
        )

    def query_progress(self) -> str:
        """Return a concise human-readable progress report for the active slow-brain run."""
        run = self.active_run
        if run is None:
            return "当前没有正在进行的后台制作任务。"
        elapsed = max(1, int(time.monotonic() - run.started_at))
        if run.status == "awaiting_preflight":
            return f"正在等你确认制作范围：{run.pending_question}"
        if run.status == "awaiting_input":
            return f"正在等你确认一个细节：{run.pending_question}"
        return f"还在制作中（已用 {elapsed} 秒），当前进度：{run.milestone}"

    async def steer_active(self, instruction: str) -> bool:
        """Inject a live steering instruction into the currently running slow-brain turn."""
        run = self.active_run
        if run is None or not run.is_running:
            return False
        if not hasattr(self.engine, "steer_task"):
            return False
        return bool(await self.engine.steer_task(run.task, instruction))

    async def cancel_active(self) -> bool:
        """Two-phase hard stop for any active or paused slow-brain run."""
        run = self._active_run
        if run is None:
            return False
        was_live = run.is_live
        run.status = "interrupted"
        run.milestone = "已停止"
        run.updated_at = time.monotonic()

        if hasattr(self.engine, "interrupt_task"):
            try:
                await self.engine.interrupt_task(run.task)
            except Exception as exc:
                _log.debug("slow_brain_host_interrupt_err err=%s", type(exc).__name__)

        bg = run.asyncio_task
        if bg is not None and not bg.done():
            bg.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(bg), timeout=1.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
        self._active_run = None
        return was_live

    async def handle_concurrent_input(
        self,
        text: str,
        *,
        background: bool = True,
        approval_callback: ApprovalCallback | None = None,
        progress_callback: ProgressCallback | None = None,
        complete_callback: CompletionCallback | None = None,
    ) -> ConcurrentDispatchResult:
        """Route a concurrent voice or text input according to the 5-level priority table."""
        run = self.active_run
        action = classify_concurrent_input(text, active_run=run)
        if action == ConcurrentInputAction.NONE or run is None:
            return ConcurrentDispatchResult(action=ConcurrentInputAction.NONE, handled=False)

        if action == ConcurrentInputAction.STOP:
            await self.cancel_active()
            return ConcurrentDispatchResult(
                action=ConcurrentInputAction.STOP,
                handled=True,
                reply_text="已停止当前制作任务。",
            )

        if action == ConcurrentInputAction.QUERY_PROGRESS:
            return ConcurrentDispatchResult(
                action=ConcurrentInputAction.QUERY_PROGRESS,
                handled=True,
                reply_text=self.query_progress(),
            )

        if action == ConcurrentInputAction.FAST_BRAIN_PREEMPT:
            return ConcurrentDispatchResult(
                action=ConcurrentInputAction.FAST_BRAIN_PREEMPT,
                handled=False,
                desktop_conflict=self.desktop_active,
            )

        if action == ConcurrentInputAction.ANSWER_ASK:
            cleaned = (text or "").strip()
            if run.status == "awaiting_preflight":
                decision = run.preflight_decision
                picked, extra = (
                    resolve_preflight_reply(cleaned, decision) if decision is not None else (None, cleaned)
                )
                eff_matter = run.task.matter_id
                eff_ref = run.target_artifact_ref
                use_unbound = False
                if picked is not None:
                    if picked.mode in ("update_artifact", "select_matter"):
                        eff_matter = picked.matter_id
                        if picked.artifact_ref:
                            eff_ref = picked.artifact_ref
                        if eff_matter:
                            self.coord.set_current_matter(eff_matter)
                    elif picked.mode in ("use_profile_new", "fresh_independent"):
                        eff_matter = None
                        eff_ref = None
                        use_unbound = True
                combined = run.raw_utterance
                if extra and extra != cleaned:
                    combined = f"{run.raw_utterance}，{extra}"
                elif picked is None and cleaned:
                    combined = f"{run.raw_utterance}，{cleaned}"
                elif picked is not None and picked.mode == "fresh_independent" and extra:
                    combined = f"{run.raw_utterance}（独立新主题：{extra}）"
                elif picked is not None and picked.mode == "fresh_independent":
                    combined = f"{run.raw_utterance}（独立新主题，不带旧项目内容）"

                outcome = await self.submit(
                    combined,
                    workdir=run.workdir if not use_unbound else self._default_workdir(None),
                    background=background,
                    skip_preflight=True,
                    matter_id_override=eff_matter,
                    use_unbound_matter=use_unbound,
                    target_artifact_ref=eff_ref,
                    approval_callback=approval_callback,
                    progress_callback=progress_callback,
                    complete_callback=complete_callback,
                    desktop_hooks=run.desktop_hooks,
                    allow_tools=run.allow_tools,
                    allow_desktop=run.allow_desktop,
                    initial_frame=run.initial_frame,
                    routing_hint=run.routing_hint,
                    reasoning_effort=run.reasoning_effort,
                    model_client_override=run.model_client_override,
                )
                return ConcurrentDispatchResult(
                    action=ConcurrentInputAction.ANSWER_ASK,
                    handled=True,
                    reply_text=outcome.reply_text,
                    submit_outcome=outcome,
                )

            # Resuming an `ask_user`-paused engine thread.
            outcome = await self._launch_engine_run(
                utterance=run.raw_utterance,
                matter_id=run.task.matter_id,
                target_artifact_ref=run.target_artifact_ref,
                workdir=run.workdir,
                background=background,
                resume_task_record=run.task,
                followup_prompt=cleaned,
                approval_callback=approval_callback,
                progress_callback=progress_callback,
                complete_callback=complete_callback,
                desktop_hooks=run.desktop_hooks,
                allow_tools=run.allow_tools,
                allow_desktop=run.allow_desktop,
                initial_frame=run.initial_frame,
                routing_hint=run.routing_hint,
                reasoning_effort=run.reasoning_effort,
                model_client_override=run.model_client_override,
            )
            return ConcurrentDispatchResult(
                action=ConcurrentInputAction.ANSWER_ASK,
                handled=True,
                reply_text=outcome.reply_text,
                submit_outcome=outcome,
            )

        # Priority 5: STEER_SLOW_BRAIN
        steered = await self.steer_active(text)
        if steered:
            return ConcurrentDispatchResult(
                action=ConcurrentInputAction.STEER_SLOW_BRAIN,
                handled=True,
                reply_text="已收到补充要求，会融入当前作品继续制作。",
            )
        return ConcurrentDispatchResult(action=ConcurrentInputAction.NONE, handled=False)
