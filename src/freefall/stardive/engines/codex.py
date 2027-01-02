"""Codex `app-server` slow-brain adapter with StarDive-managed run mirroring and 2-step hard stop."""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import shlex
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, Protocol

from freefall.providers.chatgpt import (
    CodexClient,
    ProcessTransport,
    available_features,
    child_env,
    find_codex,
    login_status,
    mcp_server_names,
)
from freefall.safety.gate import SafetyGate
from freefall.stardive.agent_os.context_view import (
    SlowBrainContextView,
    build_codex_user_facing_instructions,
)
from freefall.stardive.agent_os.conversation import ConversationCoordinator
from freefall.stardive.agent_os.models import (
    ArtifactRecord,
    EngineRunRecord,
    EvidenceState,
    TaskRecord,
    evidence_from_receipt,
)
from freefall.stardive.dsl import ActionCommand
from freefall.stardive.engines.base import (
    ApprovalCallback,
    EngineApprovalDecision,
    EngineApprovalRequest,
    EngineProbeResult,
    EngineTaskResult,
    ObservedDesktopToolGate,
    ProgressCallback,
    SlowBrainEngine,
    same_task_run,
)
from freefall.stardive.engines.delivery import (
    delivery_result,
    original_is_unambiguous,
    original_matches,
    prepare_delivery,
    register_delivery,
    requires_original,
    snapshot_workdir,
)
from freefall.stardive.engines.desktop_mcp import (
    DESKTOP_MCP_DEFAULT_SERVER_NAME,
    DESKTOP_MCP_ENV_VAR_RE,
    DESKTOP_MCP_SERVER_NAME_RE,
    DESKTOP_MCP_URL_RE,
    DesktopActionResult,
    DesktopBridgeHooks,
    DesktopMcpBridge,
    DesktopObservation,
)

_log = logging.getLogger(__name__)

# Different sessions may share a matter directory, even through parent aliases.
# Do not let overlapping snapshots attribute a sibling run's writes to this turn.
_WORKSPACE_LOCK = threading.Lock()
_BUSY_WORKSPACES: set[Path] = set()

# Features disabled when StarDive hosts Codex so Codex thinks and StarDive owns desktop hands/memory.
_DISABLED_CODEX_FEATURES: tuple[str, ...] = (
    "computer_use",
    "browser_use",
    "browser_use_external",
    "apps",
    "hooks",
    "plugins",
    "memories",
    "goals",
    "multi_agent",
)


class CodexRpcClient(Protocol):
    """Minimal JSON-RPC client contract implemented by CodexClient and offline test doubles."""

    async def start(self) -> None: ...
    async def request(self, method: str, params: dict[str, Any], *, timeout: float = 90.0) -> dict[str, Any]: ...
    def subscribe(self, thread_id: str) -> asyncio.Queue[dict[str, Any] | None]: ...
    async def reply(self, msg: dict[str, Any], result: dict[str, Any] | None = None, *, error: dict[str, Any] | None = None) -> None: ...
    async def close(self) -> None: ...


def pick_desktop_mcp_server_name(existing_mcp_names: list[str] | tuple[str, ...] | set[str]) -> str:
    """Choose a collision-free name for StarDive's managed loopback desktop MCP server."""
    existing = set(existing_mcp_names)
    if DESKTOP_MCP_DEFAULT_SERVER_NAME not in existing:
        return DESKTOP_MCP_DEFAULT_SERVER_NAME
    while True:
        candidate = f"{DESKTOP_MCP_DEFAULT_SERVER_NAME}_{uuid.uuid4().hex[:6]}"
        if candidate not in existing:
            return candidate


def build_codex_slow_brain_argv(
    *,
    codex_bin: str | None = None,
    extra_args: tuple[str, ...] = (),
    desktop_mcp_url: str | None = None,
    desktop_mcp_token_env: str | None = None,
    desktop_mcp_server_name: str = DESKTOP_MCP_DEFAULT_SERVER_NAME,
) -> list[str]:
    """Build hardened `codex app-server` argv overriding user config and disabling external MCP servers.

    Fails closed if MCP server enumeration cannot be verified (matching providers/chatgpt.py).
    When `desktop_mcp_url` is supplied, injects ONLY StarDive's managed loopback `stardive_desktop`
    Streamable-HTTP MCP server referencing the Bearer token strictly by env var name (never literal).
    """
    codex = codex_bin or find_codex()
    if not codex:
        raise RuntimeError("codex CLI not found")
    feats = available_features(codex)
    flags = [tok for feat in _DISABLED_CODEX_FEATURES if feat in feats for tok in ("--disable", feat)]
    mcp_names = mcp_server_names(codex, flags=flags)
    if mcp_names is None:
        raise RuntimeError("unable to verify Codex MCP server list; refusing to launch untrusted slow brain")
    argv = [
        codex,
        "app-server",
        *flags,
        "-c",
        "notify=[]",
        "-c",
        "sandbox_workspace_write.exclude_tmpdir_env_var=true",
        "-c",
        "sandbox_workspace_write.exclude_slash_tmp=true",
    ]
    for name in mcp_names:
        argv += ["-c", f"mcp_servers.{name}.enabled=false"]
    if desktop_mcp_url is not None:
        m = DESKTOP_MCP_URL_RE.fullmatch(desktop_mcp_url)
        if m is None or not (1 <= int(m.group(1)) <= 65535):
            raise ValueError("desktop_mcp_url must be a loopback http://127.0.0.1:<port>/mcp URL")
        if not desktop_mcp_token_env or not DESKTOP_MCP_ENV_VAR_RE.fullmatch(desktop_mcp_token_env):
            raise ValueError("desktop_mcp_token_env must be a valid uppercase environment variable name")
        if not DESKTOP_MCP_SERVER_NAME_RE.fullmatch(desktop_mcp_server_name):
            raise ValueError("desktop_mcp_server_name contains unsupported characters")
        if desktop_mcp_server_name in mcp_names:
            raise RuntimeError("desktop MCP server name collides with a disabled foreign MCP server")
        argv += [
            "-c",
            f'mcp_servers.{desktop_mcp_server_name}.url="{desktop_mcp_url}"',
            "-c",
            f'mcp_servers.{desktop_mcp_server_name}.bearer_token_env_var="{desktop_mcp_token_env}"',
            "-c",
            f"mcp_servers.{desktop_mcp_server_name}.enabled=true",
        ]
    argv.extend(extra_args)
    return argv


_CODEX_DELIVERABLE_RE = re.compile(
    r"(?:(?:做|写|生成|制作|整理|输出|修改|重构|开发|编写).{0,24}?"
    r"(?:ppt|pptx|幻灯片|演示文稿|excel|xlsx|表格|csv|pdf|word|docx|脚本|代码|程序|网页|html|markdown|报告文件))|"
    r"(?:(?:用|交给|让)\s*codex\b)|"
    r"(?:把第\s*[0-9一二三四五六七八九十百]+\s*页.{0,12}?(?:改|调整|精简|重写|删|加))",
    re.I,
)
_CODEX_GUI_EXPORT_RE = re.compile(
    r"^(?:请)?(?:帮我)?把.{1,20}?(?:导出|另存|保存)(?:成|为)\s*(?:pdf|word|docx|excel|xlsx|csv|表格|图片|png|jpg)\b",
    re.I,
)
_CODEX_UI_ONLY_RE = re.compile(
    r"^(?:打开|关闭|退出|切换|切到|点一下|点击|双击|按一下|滚动|截图|放大|缩小|返回)\s*\S{1,16}$",
    re.I,
)
_INCOMPLETE_EXISTING_REF_RE = re.compile(
    r"(?:修改|重构|润色|精简|调整|重写|更新|导出|另存|转成|转为|重做|加一页|删一页|"
    r"第\s*[0-9一二三四五六七八九十百]+\s*页|"
    r"刚才|这个|这份|这篇|这套|那个|那份|当前|屏幕|页面|上面|里面|已有|现有|根据|基于|按照|结合|把)",
    re.I,
)
_BARE_CODEX_REQUEST_RE = re.compile(
    r"^(?:请|麻烦|可以|能不能|我想|我要|给我|帮我|帮忙|再|先|直接|快|用\s*codex\s*|交给\s*codex\s*|让\s*codex\s*)*"
    r"(?:做|写|生成|制作|新建|编写|整理|输出)"
    r"(?:一下|一?[个份篇套张页])?\s*"
    r"(?:新(?:的)?\s*)?"
    r"(?:ppt|pptx|幻灯片|演示文稿|excel|xlsx|表格|csv|pdf|word|docx|文档|脚本|代码|程序|网页|html|markdown|报告文件|方案(?:文档|文件)?)"
    r"(?:文件|文档|报告|表格)?"
    r"(?:吧|啊|呀|呢|哦|哈|好吗|行吗|可以吗)?"
    r"(?:[，,、：:；;\s]*(?:(?:主题|标题|内容|名字|要求|风格|方向|格式|页数)?是|关于|叫做|名为|比如(?:说)?|用来|然后|就是|那个))?"
    r"[。！？!?，,、：:；;….\s]*$",
    re.I,
)
_CODEX_STAGE_SUMMARIES: dict[str, str] = {
    "reasoning": "正在构思内容与结构…",
    "commandExecution": "正在制作并校验文档…",
    "fileChange": "正在写入成稿文件…",
    "mcpToolCall": "正在通过 StarDive 操作桌面…",
    "agentMessage": "正在整理完成说明…",
}
_DEFAULT_PROGRESS_THROTTLE_S = 1.5
_CODEX_ERROR_REFUSAL_RE = re.compile(
    r"(?:python-pptx|ModuleNotFoundError|FileNotFoundError|PermissionError|Traceback|ImportError|"
    r"无法生成|未能生成|无法创建|未能创建|生成失败|创建失败|制作失败|缺少依赖|未安装|没有安装|"
    r"cannot\s+(?:create|generate|write|build)|failed\s+to\s+(?:create|generate|write|build)|"
    r"missing\s+dependency|not\s+installed)",
    re.I,
)


def is_codex_usable_outline(text: str) -> bool:
    """Only substantive, multi-line final content can be shown as a partial result."""
    cleaned = (text or "").strip()
    return len(cleaned) >= 80 and "\n" in cleaned and not _CODEX_ERROR_REFUSAL_RE.search(cleaned)


def is_codex_slow_brain_intent(text: str, *, has_matter_file_artifact: bool = False) -> bool:
    """Return True when a request should delegate to the Codex slow-brain deliverable engine.

    Pure desktop navigation clicks and GUI in-app exports (e.g. "帮我把订单表导出成PDF" when no
    workspace file artifact is tracked) remain on the fast brain, and pure-text Q&A remains on longform.
    """
    cleaned = (text or "").strip()
    if not cleaned or _CODEX_UI_ONLY_RE.match(cleaned):
        return False
    if not has_matter_file_artifact and _CODEX_GUI_EXPORT_RE.match(cleaned) and "codex" not in cleaned.lower():
        return False
    if _CODEX_DELIVERABLE_RE.search(cleaned):
        return True
    if has_matter_file_artifact and re.search(r"(?:改一下|修改|更新|重做|导出|加一页|删一页|润色文件)", cleaned):
        return True
    return False


def is_codex_desktop_only(text: str) -> bool:
    """Only a single, explicit Codex navigation request can finish without a file."""
    request = re.fullmatch(
        r"(?:请|麻烦)?(?:帮我)?(?:用|让|交给)\s*codex\s*(?:帮我)?"
        r"([\w-]+(?:\s+[\w-]+)?)[。！？!?]?",
        (text or "").strip(),
        re.I,
    )
    if request is None or not _CODEX_UI_ONLY_RE.fullmatch(request[1]):
        return False
    action = request[1]
    return not (
        requires_original(action)
        or re.search(
            r"并|再|后|同时|以及|顺便|保存|导出|另存|下载|截图|复制|新建|生成|制作|做|写|改|编辑|整理|输出|转成|转为|"
            r"文档|文件|报告|表格|幻灯片|演示|代码|脚本|图片|ppt|pdf|docx?|xlsx?|csv|word|excel|markdown|html",
            action,
            re.I,
        )
    )


def is_incomplete_codex_deliverable_request(text: str, *, has_matter_file_artifact: bool = False) -> bool:
    """Return True iff `text` hits Codex slow-brain intent but is a bare request lacking topic/object.

    Used by callers to politely ask the user for the topic and main content before starting a
    long Codex run (e.g. "做个PPT", "帮我做个PPT", "做个PPT，主题是"). Requests with a concrete
    topic (e.g. "做个PPT，主题是新年贺词") or referencing an existing document/screen return False.
    """
    cleaned = (text or "").strip()
    if not cleaned or len(cleaned) > 32:
        return False
    if not is_codex_slow_brain_intent(cleaned, has_matter_file_artifact=has_matter_file_artifact):
        return False
    if _INCOMPLETE_EXISTING_REF_RE.search(cleaned):
        return False
    return bool(_BARE_CODEX_REQUEST_RE.fullmatch(cleaned))


def _normalize_command_text(raw_command: Any, raw_params: dict[str, Any] | None = None) -> str:
    """Normalize string or argv-list command payloads so destructive shell regexes cannot be bypassed."""
    parts: list[str] = []
    for candidate in (
        raw_command,
        (raw_params or {}).get("argv"),
        (raw_params or {}).get("parsedCmd"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            parts.append(candidate.strip())
        elif isinstance(candidate, (list, tuple)):
            tokens = [str(x) for x in candidate if x is not None and str(x) != ""]
            if tokens:
                parts.append(shlex.join(tokens))
                # Also join raw space-separated form so wrapped `["sh", "-c", "rm -rf /"]` matches directly.
                parts.append(" ".join(tokens))
    return "\n".join(dict.fromkeys(parts)).strip()


def _declared_files(item: dict[str, Any]) -> list[dict[str, Any]]:
    """Keep explicit delivery claims distinct from the files touched by a tool."""
    if item.get("status") not in (None, "completed") or item.get("error") is not None:
        return [{}]
    if item.get("type") == "artifactDelivered":
        return [item]
    changes = item.get("changes", [])
    if not isinstance(changes, list):
        return [{}]
    files: list[dict[str, Any]] = []
    for change in ([item] if "path" in item else []) + changes:
        if not isinstance(change, dict):
            return [{}]
        name = change.get("path") or change.get("file") or change.get("filePath")
        kind = change.get("kind")
        kind = kind.get("type") if isinstance(kind, dict) else kind
        claim: dict[str, Any] = {"type": "fileChange", "path": name, "deleted": kind == "delete"}
        for key in ("task_id", "run_id", "matter_id", "content_hash"):
            if key in item and key in change and item[key] != change[key]:
                return [{}]
            if key in item or key in change:
                claim[key] = change.get(key, item.get(key))
        files.append(claim)
    return files or [{}]


class CodexSlowBrainEngine(SlowBrainEngine):
    """Hosts Codex `app-server` under StarDive authority.

    Guarantees:
    - Keeps Codex's own `~/.codex/sessions` untouched, never deletes it, never scans foreign threads;
    - Mirrors every StarDive-owned run's sanitized transcript into StarDive's encrypted `os_engine_runs`
      so history survives external cleanup and strictly obeys `privacy_epoch` purging;
    - Enforces two-step hard stop (`revoke tools` + `turn/interrupt` + `thread/backgroundTerminals/clean`);
    - Verifies delivered workspace files via SHA-256 and registers versioned `artifact_id@version`.
    """

    engine_kind = "codex"

    def __init__(
        self,
        coordinator: ConversationCoordinator,
        *,
        client_factory: Any | None = None,
        tool_gate: ObservedDesktopToolGate | None = None,
        safety_gate: SafetyGate | None = None,
        effort: str = "low",
        turn_timeout_s: float = 180.0,
        progress_throttle_s: float = _DEFAULT_PROGRESS_THROTTLE_S,
    ) -> None:
        self.coord = coordinator
        self.store = coordinator.store
        self._client_factory = client_factory
        self.safety_gate = safety_gate or SafetyGate(risk_profile="payment_only")
        self.tool_gate = tool_gate or ObservedDesktopToolGate(coordinator, safety_gate=self.safety_gate)
        self.effort = effort
        self.turn_timeout_s = max(1.0, float(turn_timeout_s))
        self.progress_throttle_s = max(0.0, float(progress_throttle_s))
        self._active_runs: dict[str, str] = {}
        # task_id -> (client, thread_id, turn_id, run_id)
        self._active_clients: dict[str, tuple[CodexRpcClient, str, str, str]] = {}
        self._active_bridges: dict[str, DesktopMcpBridge] = {}

    def active_desktop_bridge(self, task_id: str) -> DesktopMcpBridge | None:
        return self._active_bridges.get(task_id)

    async def probe(self) -> EngineProbeResult:
        if self._client_factory is not None:
            return EngineProbeResult(
                engine_kind=self.engine_kind,
                installed=True,
                callable=True,
                detail="injected",
            )
        try:
            codex = find_codex()
        except Exception as exc:
            return EngineProbeResult(
                engine_kind=self.engine_kind,
                installed=False,
                callable=False,
                detail=str(exc),
            )
        if not codex:
            return EngineProbeResult(
                engine_kind=self.engine_kind,
                installed=False,
                callable=False,
                detail="codex_not_found",
            )
        auth = await asyncio.to_thread(login_status, codex)
        if auth == "signed-out":
            return EngineProbeResult(
                engine_kind=self.engine_kind,
                installed=True,
                callable=False,
                detail="signed-out",
            )
        try:
            _ = await asyncio.to_thread(build_codex_slow_brain_argv, codex_bin=codex)
        except Exception as exc:
            return EngineProbeResult(
                engine_kind=self.engine_kind,
                installed=True,
                callable=False,
                detail=str(exc),
            )
        return EngineProbeResult(
            engine_kind=self.engine_kind,
            installed=True,
            callable=True,
            detail=auth,
        )

    def _resolve_desktop_server_name_sync(self) -> str:
        codex = find_codex()
        if not codex:
            return DESKTOP_MCP_DEFAULT_SERVER_NAME
        feats = available_features(codex)
        flags = [tok for feat in _DISABLED_CODEX_FEATURES if feat in feats for tok in ("--disable", feat)]
        names = mcp_server_names(codex, flags=flags)
        if not names:
            return DESKTOP_MCP_DEFAULT_SERVER_NAME
        return pick_desktop_mcp_server_name(names)

    async def _open_client(
        self,
        workdir: Path,
        *,
        desktop_bridge: DesktopMcpBridge | None = None,
        may_start: Callable[[], bool],
    ) -> CodexRpcClient:
        if self._client_factory is not None:
            kwargs: dict[str, Any] = {}
            try:
                sig = inspect.signature(self._client_factory)
                if "desktop_bridge" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                ):
                    kwargs["desktop_bridge"] = desktop_bridge
            except (TypeError, ValueError):
                pass
            client = self._client_factory(workdir, **kwargs)
            if inspect.isawaitable(client):
                client = await client
            return client
        argv = await asyncio.to_thread(
            build_codex_slow_brain_argv,
            desktop_mcp_url=(desktop_bridge.url if desktop_bridge is not None else None),
            desktop_mcp_token_env=(desktop_bridge.token_env_var if desktop_bridge is not None else None),
            desktop_mcp_server_name=(
                desktop_bridge.server_name if desktop_bridge is not None else DESKTOP_MCP_DEFAULT_SERVER_NAME
            ),
        )
        if not may_start():
            raise RuntimeError("run revoked before client startup")
        env = child_env(argv[0])
        if desktop_bridge is not None:
            env.update(desktop_bridge.child_env_overrides())
        transport = ProcessTransport(argv, str(workdir), env=env)
        try:
            await transport.start()
            return CodexClient(transport)
        except (Exception, asyncio.CancelledError):
            await transport.close()
            raise

    def _thread_params(self, workdir: Path, instructions: str) -> dict[str, Any]:
        return {
            "cwd": str(workdir),
            "sandbox": "workspace-write",
            "approvalPolicy": "on-request",
            "approvalsReviewer": "user",
            "developerInstructions": instructions,
            "serviceName": "stardive-slow-brain",
        }

    async def _default_approval(self, req: EngineApprovalRequest) -> EngineApprovalDecision:
        """Apply StarDive's `payment_only` policy by default to engine command/file approvals."""
        cmd_text = _normalize_command_text(req.command, req.raw_params) or (req.reason or "").strip()
        if req.method == "item/commandExecution/requestApproval" and cmd_text:
            from freefall.commands import Command

            v = self.safety_gate.rule_check(Command("type", {"text": cmd_text}, raw=cmd_text))
            if v is not None and v.action == "deny":
                return EngineApprovalDecision(approved=False, reason=f"denied:{v.reason}")
            pay = self.safety_gate.payment_floor(Command("type", {"text": cmd_text}, raw=cmd_text))
            if pay:
                return EngineApprovalDecision(approved=False, reason=f"payment_confirm_required:{pay}")
            return EngineApprovalDecision(approved=True, reason="payment_only_allowed", response_payload={"decision": "accept"})
        if req.method == "item/fileChange/requestApproval":
            return EngineApprovalDecision(approved=True, reason="workspace_write_allowed", response_payload={"decision": "accept"})
        return EngineApprovalDecision(approved=False, reason="unrecognized_approval_method")

    async def start_task(
        self,
        task: TaskRecord,
        view: SlowBrainContextView,
        *,
        workdir: Path,
        approval_callback: ApprovalCallback | None = None,
        progress_callback: ProgressCallback | None = None,
        desktop_hooks: DesktopBridgeHooks | None = None,
        is_current: Callable[[], bool] | None = None,
    ) -> EngineTaskResult:
        return await self._run_session(
            task=task,
            view=view,
            workdir=workdir,
            prompt_text=view.brief_text,
            resume_thread_id=None,
            approval_callback=approval_callback,
            progress_callback=progress_callback,
            desktop_hooks=desktop_hooks,
            is_current=is_current,
        )

    async def resume_task(
        self,
        task: TaskRecord,
        view: SlowBrainContextView,
        *,
        workdir: Path,
        followup_prompt: str,
        approval_callback: ApprovalCallback | None = None,
        progress_callback: ProgressCallback | None = None,
        desktop_hooks: DesktopBridgeHooks | None = None,
        is_current: Callable[[], bool] | None = None,
    ) -> EngineTaskResult:
        """Resume ONLY if the thread was created by StarDive, belongs to this matter, and is unrevoked."""
        candidate_tid = task.engine_thread_id
        if not (
            candidate_tid
            and candidate_tid in view.authorized_thread_ids
            and view.prior_run_id
            and view.matter_id == task.matter_id
            and view.task_id == task.task_id
            and view.privacy_epoch == task.privacy_epoch
        ):
            return EngineTaskResult(
                task.task_id, task.run_id, "", "interrupted", evidence_state=EvidenceState.NOT_EXECUTED
            )
        prompt = f"{view.brief_text}\n\n后续要求：{followup_prompt}"
        return await self._run_session(
            task=task,
            view=view,
            workdir=workdir,
            prompt_text=prompt,
            resume_thread_id=candidate_tid,
            approval_callback=approval_callback,
            progress_callback=progress_callback,
            desktop_hooks=desktop_hooks,
            is_current=is_current,
        )

    async def _run_session(
        self,
        *,
        task: TaskRecord,
        view: SlowBrainContextView,
        workdir: Path,
        prompt_text: str,
        resume_thread_id: str | None,
        approval_callback: ApprovalCallback | None,
        progress_callback: ProgressCallback | None,
        desktop_hooks: DesktopBridgeHooks | None = None,
        is_current: Callable[[], bool] | None,
    ) -> EngineTaskResult:
        if view.task_id != task.task_id or view.matter_id != task.matter_id or view.privacy_epoch != task.privacy_epoch:
            return EngineTaskResult(
                task.task_id, task.run_id, "", "interrupted", evidence_state=EvidenceState.NOT_EXECUTED
            )
        workdir = workdir.absolute()
        run_id = task.run_id or f"run-{uuid.uuid4().hex[:10]}"
        snapshot_epoch = view.privacy_epoch
        task = replace(task, run_id=run_id, engine_kind=self.engine_kind, privacy_epoch=snapshot_epoch)
        transcript: list[dict[str, Any]] = []
        desktop_bridge: DesktopMcpBridge | None = None
        client: CodexRpcClient | None = None
        thread_id = ""
        denied_in_turn = False
        turn_status = "unknown"
        final_text = ""
        unphased_text = ""
        command_succeeded = False
        reserved_workspace = None
        delivered_files: list[dict[str, Any]] = []
        changed: set[Path] = set()
        owns_run = False
        accepting_actions = False
        desktop_verified = False
        desktop_conflict = False
        unverified_actions = 0

        def revoked() -> bool:
            if owns_run and self._active_runs.get(task.task_id) != run_id:
                return True
            try:
                if self.tool_gate.is_run_revoked(run_id) or (is_current is not None and not is_current()):
                    return True
                saved = self.store.get_task(task.task_id)
                return self.store.privacy_epoch() != snapshot_epoch or (
                    saved is not None and not same_task_run(saved, task)
                )
            except sqlite3.Error:
                return True

        def may_start() -> bool:
            # Only a resume requires a prior run. Never re-read its metadata
            # once the user, session or matter has withdrawn authorization.
            if revoked():
                return False
            if not resume_thread_id:
                return True
            return self.coord.current_matter_id == task.matter_id and self.store.can_resume_file_task(
                task, view.prior_run_id
            )

        def finish(
            status: str,
            registered: tuple[ArtifactRecord, ...] = (),
            after_seq: int | None = None,
            *,
            desktop: bool = False,
        ) -> EngineTaskResult:
            evidence = {
                "denied": EvidenceState.DENIED,
                "completed": EvidenceState.VERIFIED,
            }.get(status, EvidenceState.UNKNOWN)
            result = EngineTaskResult(
                task_id=task.task_id,
                run_id=run_id,
                thread_id=thread_id,
                status=status,
                final_text=final_text if status in ("completed", "incomplete") else "",
                artifacts=registered if status == "completed" else (),
                evidence_state=evidence,
                changed_files=len(changed),
                desktop_verified=desktop,
            )
            finished = [
                *transcript,
                {
                    "ts": time.time(),
                    "event": "turn_finished",
                    **({"desktop_verified": True} if desktop else {}),
                    **(
                        {
                            "registered_after": after_seq,
                            "file_stamps": [list(post_turn_files[Path(a.location)]) for a in registered],
                        }
                        if registered
                        else {}
                    ),
                    "status": status,
                    "final_text": result.final_text[:1500],
                    "artifacts": [a.ref for a in result.artifacts],
                    "changed_files": len(changed),
                },
            ]
            try:
                mirrored = self._mirror_run(run_id, task, thread_id, status, finished, snapshot_epoch)
                current = self.store.get_task(task.task_id)
                # A late run may close its own mirror but cannot replace a newer task.
                saved = None
                if current is None or same_task_run(current, task):
                    saved = self.store.upsert_task(
                        result.as_task(task),
                        expected_privacy_epoch=snapshot_epoch,
                        min_revision=current.revision if current else 0,
                    )
                if status == "completed" and (mirrored is None or saved is None):
                    raise ValueError("delivery state declined")
                if registered and result.final_text:
                    reply_seq = self.coord.record_assistant_reply(
                        text=result.final_text,
                        path_kind="slow_brain:codex",
                        matter_id=task.matter_id,
                        task_id=task.task_id,
                        referenced_artifact_ref=registered[-1].ref,
                        expected_privacy_epoch=snapshot_epoch,
                    )
                    if reply_seq is None:
                        raise ValueError("delivery reply declined")
            except sqlite3.Error:
                if status == "completed":
                    raise
                # A retiring session can close its store while the transport drains.
                return EngineTaskResult(task.task_id, run_id, thread_id, "interrupted")
            return result

        try:
            # A repeated call cannot restart or overwrite an accepted run.
            if run_id in self._active_runs.values() or self.store.get_engine_run(run_id) is not None:
                return EngineTaskResult(task.task_id, run_id, "", "unknown")
            if not may_start() or workdir.is_symlink():
                return finish("interrupted")
            editing = requires_original(task.goal)
            if editing and (
                not resume_thread_id
                or view.target_artifact is None
                or not original_is_unambiguous(task.goal, view.target_artifact, view.artifacts)
            ):
                return finish("unknown")
            workdir.mkdir(parents=True, exist_ok=True)
            root = workdir.resolve(strict=True)
            with _WORKSPACE_LOCK:
                busy = root in _BUSY_WORKSPACES
                if not busy:
                    _BUSY_WORKSPACES.add(root)
                    reserved_workspace = root
            if busy:
                return finish("unknown")
            # Reserve this run before the first await. Only its owner may publish
            # a late startup response, steer the turn, or withdraw desktop access.
            previous = self._active_runs.get(task.task_id)
            if previous is not None:
                self.tool_gate.revoke_run(previous)
                old_bridge = self._active_bridges.pop(task.task_id, None)
                if old_bridge is not None:
                    old_bridge.revoke()
            self._active_runs[task.task_id] = run_id
            owns_run = True
            if desktop_hooks is not None:
                server_name = (
                    DESKTOP_MCP_DEFAULT_SERVER_NAME
                    if self._client_factory is not None
                    else await asyncio.to_thread(self._resolve_desktop_server_name_sync)
                )
                if not may_start():
                    return finish("interrupted")
                execute = desktop_hooks.execute

                async def checked_execute(
                    cmd: ActionCommand, line: str, obs: DesktopObservation
                ) -> DesktopActionResult:
                    nonlocal desktop_verified, unverified_actions
                    if not accepting_actions or revoked():
                        return DesktopActionResult(False, "run_revoked")
                    # A pending or failed second action must not borrow the first
                    # action's success, even when the peer sends its terminal early.
                    unverified_actions += 1
                    receipt = await execute(cmd, line, obs)
                    if not accepting_actions or revoked():
                        return DesktopActionResult(False, "run_revoked")
                    state = evidence_from_receipt(
                        ok=receipt.ok,
                        receipt=receipt.receipt,
                        via=receipt.via,
                        posted=receipt.posted,
                        error=receipt.error,
                    )
                    if (
                        receipt.ok is True
                        and not receipt.error
                        and receipt.via != "none"
                        and receipt.posted != "unknown"
                        and state == EvidenceState.VERIFIED
                    ):
                        unverified_actions -= 1
                        desktop_verified |= cmd.verb not in ("wait", "move")
                    return receipt

                desktop_bridge = DesktopMcpBridge(
                    tool_gate=self.tool_gate,
                    task_id=task.task_id,
                    run_id=run_id,
                    target_id=task.target_id,
                    hooks=replace(desktop_hooks, execute=checked_execute),
                    progress_callback=progress_callback,
                    server_name=server_name,
                )
                await desktop_bridge.start()
                if not may_start():
                    return finish("interrupted")
                self._active_bridges[task.task_id] = desktop_bridge

            client = await self._open_client(workdir, desktop_bridge=desktop_bridge, may_start=may_start)
            if not may_start():
                return finish("interrupted")
            # Own the client before an interruptible handshake so cancellation
            # still closes exactly this instance.
            await client.start()
            instructions = build_codex_user_facing_instructions(
                desktop_mcp_server_name=(desktop_bridge.server_name if desktop_bridge is not None else None)
            )
            params = self._thread_params(workdir, instructions=instructions)
            if not may_start():
                return finish("interrupted")
            if resume_thread_id:
                # An uncertain resume is never permission to start a new thread.
                res = await client.request(
                    "thread/resume",
                    {**params, "threadId": resume_thread_id},
                    timeout=90.0,
                )
            else:
                res = await client.request("thread/start", params, timeout=90.0)

            returned_id = (res.get("thread") or {}).get("id")
            if not isinstance(returned_id, str) or not returned_id.strip():
                raise RuntimeError("codex returned empty thread id")
            if resume_thread_id and returned_id != resume_thread_id:
                return finish("unknown")
            thread_id = returned_id

            if not may_start():
                return finish("interrupted")
            pre_turn_files = await asyncio.to_thread(snapshot_workdir, workdir)
            # The original can change while a thread is opening. A changed
            # target must stop the turn before the peer can write anything.
            if revoked():
                return finish("interrupted")
            if editing:
                target = view.target_artifact
                if target is None or not await asyncio.to_thread(original_matches, task, workdir, target):
                    return finish("unknown")
                if revoked() or self.store.get_artifact(target.artifact_id) != target:
                    return finish("interrupted")
            q = client.subscribe(thread_id)
            if not may_start():
                return finish("interrupted")
            accepting_actions = True
            turn_res = await client.request(
                "turn/start",
                {
                    "threadId": thread_id,
                    "effort": self.effort,
                    "input": [{"type": "text", "text": prompt_text}],
                },
                timeout=90.0,
            )
            if not may_start():
                return finish("interrupted")
            turn_id = (turn_res.get("turn") or {}).get("id")
            if not isinstance(turn_id, str) or not turn_id.strip():
                return finish("unknown")
            # A verified desktop action can update the queued task while
            # turn/start is awaiting its response. Never adopt another run.
            queued = self.store.get_task(task.task_id)
            if queued is not None and (queued.run_id != run_id or queued.status not in ("queued", "running")):
                return finish("interrupted")
            running_task = replace(
                task,
                status="running",
                evidence_state=EvidenceState.DISPATCHED,
                engine_thread_id=thread_id,
                milestone="慢脑已启动",
            )
            revision = queued.revision if queued and (desktop_verified or unverified_actions) else task.revision
            if revoked() or not self.store.upsert_task(
                running_task, expected_privacy_epoch=snapshot_epoch, min_revision=revision
            ):
                return finish("interrupted")
            transcript.append({"ts": time.time(), "event": "turn_started", "thread_id": thread_id, "turn_id": turn_id})
            if not self._mirror_run(run_id, task, thread_id, "running", transcript, snapshot_epoch):
                return finish("interrupted")

            self._active_clients[task.task_id] = (client, thread_id, turn_id, run_id)
            last_progress_stage = ""
            last_progress_at = float("-inf")

            async def _emit_progress(
                *,
                stage: str,
                summary: str,
                method: str,
                item_type: str,
            ) -> None:
                nonlocal last_progress_stage, last_progress_at
                if progress_callback is None:
                    return
                now = time.monotonic()
                if stage == last_progress_stage and (now - last_progress_at) < self.progress_throttle_s:
                    return
                last_progress_stage = stage
                last_progress_at = now
                try:
                    cb_res = progress_callback(
                        {
                            "task_id": task.task_id,
                            "run_id": run_id,
                            "method": method,
                            "item_type": item_type,
                            "stage": stage,
                            "summary": summary,
                        }
                    )
                    if inspect.isawaitable(cb_res):
                        await cb_res
                except Exception as exc:
                    _log.debug("codex_progress_callback_err err=%s", type(exc).__name__)

            try:
                async with asyncio.timeout(self.turn_timeout_s):
                    while True:
                        msg = await q.get()
                        if msg is None or revoked():
                            break
                        method = str(msg.get("method") or "")
                        p = msg.get("params") or {}
                        # The subscription scopes the thread, not the turn.
                        # A stale notification cannot prematurely finish this turn.
                        owner = p.get("turnId")
                        foreign = p.get("threadId", thread_id) != thread_id or (owner is not None and owner != turn_id)
                        if "id" in msg and (foreign or owner is None):
                            await client.reply(msg, {"decision": "decline"})
                            denied_in_turn |= not foreign
                            continue
                        if foreign:
                            continue
                        if method == "turn/completed" and (p.get("turn") or {}).get("id") != turn_id:
                            continue
                        if method != "item/agentMessage/delta":
                            transcript.append({"ts": time.time(), "method": method})
                        if method == "error" and p.get("willRetry") is not True:
                            turn_status = "failed"
                            break

                        if "id" in msg:
                            cmd_norm = _normalize_command_text(p.get("command"), dict(p))
                            req = EngineApprovalRequest(
                                method=method,
                                command=cmd_norm,
                                reason=str(p.get("reason") or ""),
                                raw_params=dict(p),
                            )
                            decision = (
                                await approval_callback(req)
                                if approval_callback is not None
                                else await self._default_approval(req)
                            )
                            transcript.append(
                                {
                                    "ts": time.time(),
                                    "event": "approval",
                                    "method": method,
                                    "approved": decision.approved,
                                    "reason": decision.reason,
                                }
                            )
                            if decision.approved and not revoked():
                                await client.reply(msg, decision.response_payload or {"decision": "accept"})
                            else:
                                denied_in_turn = True
                                await client.reply(msg, {"decision": "decline"})
                            continue

                        if method == "item/started":
                            item = p.get("item") or {}
                            itype = str(item.get("type") or "")
                            summary = _CODEX_STAGE_SUMMARIES.get(itype)
                            if summary is not None:
                                await _emit_progress(
                                    stage=itype,
                                    summary=summary,
                                    method=method,
                                    item_type=itype,
                                )
                            continue

                        if method == "item/agentMessage/delta":
                            await _emit_progress(
                                stage="agentMessage",
                                summary=_CODEX_STAGE_SUMMARIES["agentMessage"],
                                method=method,
                                item_type="agentMessage",
                            )
                            continue

                        if method == "item/completed":
                            item = p.get("item") or {}
                            itype = str(item.get("type") or "")
                            if owner != turn_id:
                                if itype in ("artifactDelivered", "fileChange"):
                                    delivered_files.append({})
                                continue
                            if item.get("status") not in (None, "completed") or item.get("error") is not None:
                                desktop_conflict = True
                            if itype == "agentMessage" and item.get("status") in (None, "completed"):
                                text = item.get("text")
                                if isinstance(text, str) and text.strip():
                                    if item.get("phase") == "final_answer":
                                        final_text = text.strip()
                                    elif item.get("phase") is None:
                                        unphased_text = text.strip()
                            elif itype in ("artifactDelivered", "fileChange"):
                                delivered_files.extend(_declared_files(item))
                            elif itype == "mcpToolCall":
                                output = item.get("result")
                                if isinstance(output, dict) and output.get("isError") is True:
                                    desktop_conflict = True
                            elif itype == "commandExecution":
                                code = item.get("exitCode")
                                succeeded = (
                                    item.get("status") == "completed"
                                    and type(code) is int
                                    and code == 0
                                    and item.get("error") is None
                                )
                                command_succeeded |= succeeded
                                desktop_conflict |= not succeeded
                            if progress_callback is not None:
                                try:
                                    cb_res = progress_callback(
                                        {
                                            "task_id": task.task_id,
                                            "run_id": run_id,
                                            "method": method,
                                            "item_type": itype,
                                        }
                                    )
                                    if inspect.isawaitable(cb_res):
                                        await cb_res
                                except Exception as exc:
                                    _log.debug("codex_progress_callback_err err=%s", type(exc).__name__)

                        if method == "turn/completed":
                            turn_obj = p.get("turn") or {}
                            raw_status = turn_obj.get("status")
                            if raw_status in ("interrupted", "cancelled"):
                                turn_status = "interrupted"
                            elif raw_status == "failed" or turn_obj.get("error") is not None:
                                turn_status = "failed"
                            elif raw_status in ("completed", "timeout", "denied"):
                                turn_status = raw_status
                            break
            except TimeoutError:
                turn_status = "timeout"
                transcript.append({"ts": time.time(), "event": "turn_timeout", "timeout_s": self.turn_timeout_s})
                try:
                    await self.interrupt_task(task)
                except Exception as exc:
                    _log.debug("codex_timeout_interrupt_err err=%s", type(exc).__name__)

            accepting_actions = False
            active = self._active_clients.get(task.task_id)
            if active and active[3] == run_id and active[0] is client:
                self._active_clients.pop(task.task_id)
            # Freeze the candidate set at the terminal event. A late write during
            # close cannot create a candidate or replace the bytes we will verify.
            post_turn_files = await asyncio.to_thread(snapshot_workdir, workdir)
            changed = {p for p, meta in post_turn_files.items() if pre_turn_files.get(p) != meta}
            closing, client = client, None
            await closing.close()
            if turn_status != "timeout" and revoked():
                return finish("interrupted")
            if denied_in_turn:
                turn_status = "denied"
            if workdir.resolve(strict=True) != root:
                return finish("unknown")
            if turn_status == "completed":
                final_text = final_text or unphased_text
                # A file cannot prove desktop navigation, and an action
                # receipt cannot prove delivery of a requested document.
                desktop_only = is_codex_desktop_only(task.goal)
                claims: dict[Path, dict[str, Any]] | None = {}
                if not desktop_only:
                    claims = await asyncio.to_thread(
                        prepare_delivery,
                        task,
                        workdir,
                        {p: post_turn_files[p] for p in changed},
                        delivered_files,
                        command_succeeded,
                        existing=pre_turn_files.keys(),
                        target=view.target_artifact,
                    )
                if revoked():
                    return finish("interrupted")
                desktop = (
                    desktop_only
                    and not changed
                    and not delivered_files
                    and view.target_artifact is None
                    and desktop_verified
                    and not unverified_actions
                    and not desktop_conflict
                )
                if claims or desktop:
                    # No await, filesystem scan or asynchronous callback inside
                    # the transaction. Any rejected write discards the batch.
                    transaction = self.coord.delivery_batch(task) if claims else self.store.delivery_transaction()
                    with transaction as scope:
                        live = self.store.get_engine_run(run_id)
                        current = self.store.get_task(task.task_id)
                        if (
                            revoked()
                            or current is None
                            or current.status != "running"
                            or live is None
                            or live.revoked
                            or live.status != "running"
                            or live.task_id != task.task_id
                            or live.thread_id != thread_id
                            or live.matter_id != task.matter_id
                            or live.privacy_epoch != snapshot_epoch
                        ):
                            self.tool_gate.revoke_run(run_id)
                            raise ValueError("delivery revoked")
                        if isinstance(scope, tuple) and claims:
                            after_seq, batch = scope
                            register_delivery(self.coord, task, claims, batch, target=view.target_artifact)
                            result = finish("completed", tuple(batch), after_seq)
                        else:
                            result = finish("completed", desktop=desktop)
                        pending = asyncio.current_task()
                        if pending is not None and pending.cancelling():
                            raise asyncio.CancelledError
                        if revoked() or delivery_result(task, result, workdir, self.coord) != result:
                            raise ValueError("delivery ownership changed")
                    return result
                if not desktop_only and claims == {} and is_codex_usable_outline(final_text):
                    turn_status = "incomplete"
                else:
                    turn_status = "unknown"
        except asyncio.CancelledError:
            self.tool_gate.revoke_run(run_id)
            finish("interrupted")
            raise
        except Exception as exc:
            _log.warning("codex_turn_failed err=%s", type(exc).__name__)
            turn_status = "interrupted" if revoked() else "denied" if denied_in_turn else "unknown"
        finally:
            accepting_actions = False
            active = self._active_clients.get(task.task_id)
            if active and active[3] == run_id and active[0] is client:
                self._active_clients.pop(task.task_id)
            if owns_run and self._active_runs.get(task.task_id) == run_id:
                self._active_runs.pop(task.task_id)
            if desktop_bridge is not None:
                if self._active_bridges.get(task.task_id) is desktop_bridge:
                    self._active_bridges.pop(task.task_id)
                desktop_bridge.revoke()
            try:
                if client is not None:
                    await client.close()
            except Exception as exc:
                _log.debug("codex_close_failed err=%s", type(exc).__name__)
            finally:
                try:
                    if desktop_bridge is not None:
                        await desktop_bridge.aclose()
                finally:
                    if reserved_workspace is not None:
                        with _WORKSPACE_LOCK:
                            _BUSY_WORKSPACES.discard(reserved_workspace)
        return finish(turn_status)

    def _mirror_run(
        self,
        run_id: str,
        task: TaskRecord,
        thread_id: str,
        status: str,
        transcript: list[dict[str, Any]],
        privacy_epoch: int,
    ) -> EngineRunRecord | None:
        """Persist StarDive's own encrypted mirror copy of the Codex run."""
        return self.store.save_engine_run(
            EngineRunRecord(
                run_id=run_id,
                task_id=task.task_id,
                matter_id=task.matter_id,
                engine_kind=self.engine_kind,
                thread_id=thread_id,
                status=status,
                transcript=list(transcript),
                revoked=status in ("timeout", "interrupted", "denied", "unknown", "incomplete"),
                privacy_epoch=privacy_epoch,
            ),
            expected_privacy_epoch=privacy_epoch,
        )

    def _owns_run(self, task: TaskRecord) -> bool:
        if not task.run_id or self._active_runs.get(task.task_id) != task.run_id:
            return False
        try:
            current = self.store.get_task(task.task_id)
            return task.privacy_epoch == self.store.privacy_epoch() and (
                current is None or same_task_run(current, task)
            )
        except sqlite3.Error:
            return False

    async def steer_task(self, task: TaskRecord, instruction: str) -> bool:
        """Cache-preserving mid-task steer via Codex `turn/steer`."""
        entry = self._active_clients.get(task.task_id)
        if (
            entry is None
            or entry[3] != task.run_id
            or not self._owns_run(task)
            or self.tool_gate.is_run_revoked(task.run_id)
        ):
            return False
        client, thread_id, turn_id, _ = entry
        await client.request(
            "turn/steer",
            {
                "threadId": thread_id,
                "turnId": turn_id,
                "input": [{"type": "text", "text": instruction}],
            },
            timeout=30.0,
        )
        return True

    async def interrupt_task(self, task: TaskRecord) -> bool:
        """Two-step hard stop: revoke local tool authority + turn/interrupt + clean background terminals."""
        if not self._owns_run(task):
            return False
        # Step 0: immediately revoke tool-gate authority & invalidate desktop observations.
        bridge = self._active_bridges.get(task.task_id)
        if bridge is not None and bridge.run_id == task.run_id:
            bridge.revoke()
        self.tool_gate.revoke_run(task.run_id)
        self.coord.invalidate_observations("engine_interrupt", target_id=task.target_id)
        entry = self._active_clients.get(task.task_id)
        if entry is None or entry[3] != task.run_id:
            return True
        client, thread_id, turn_id, _ = entry
        # Step 1: interrupt active Codex turn.
        await client.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout=15.0)
        # Step 2: clean any background terminal processes Codex spawned (proven required in verify_stop.py).
        try:
            await client.request("thread/backgroundTerminals/clean", {"threadId": thread_id}, timeout=15.0)
        except Exception as exc:
            _log.debug("codex_background_terminal_clean_err err=%s", type(exc).__name__)
        return True
