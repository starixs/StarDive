"""Codex `app-server` slow-brain adapter with StarDive-managed run mirroring and 2-step hard stop."""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import shlex
import time
import uuid
from pathlib import Path
from typing import Any, Protocol

from freefall.providers.chatgpt import (
    CodexClient,
    ProcessTransport,
    available_features,
    find_codex,
    mcp_server_names,
)
from freefall.safety.gate import SafetyGate
from freefall.stardive.agent_os.context_view import SlowBrainContextView
from freefall.stardive.agent_os.conversation import ConversationCoordinator
from freefall.stardive.agent_os.models import (
    ArtifactRecord,
    EngineRunRecord,
    EvidenceState,
    TaskRecord,
)
from freefall.stardive.engines.base import (
    ApprovalCallback,
    EngineApprovalDecision,
    EngineApprovalRequest,
    EngineProbeResult,
    EngineTaskResult,
    ObservedDesktopToolGate,
    ProgressCallback,
    SlowBrainEngine,
    sha256_file,
)

_log = logging.getLogger(__name__)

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


def build_codex_slow_brain_argv(
    *,
    codex_bin: str | None = None,
    extra_args: tuple[str, ...] = (),
) -> list[str]:
    """Build hardened `codex app-server` argv overriding user config and disabling external MCP servers.

    Fails closed if MCP server enumeration cannot be verified (matching providers/chatgpt.py).
    """
    codex = codex_bin or find_codex()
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
        'web_search="disabled"',
        "-c",
        "notify=[]",
        "-c",
        "sandbox_workspace_write.exclude_tmpdir_env_var=true",
        "-c",
        "sandbox_workspace_write.exclude_slash_tmp=true",
    ]
    for name in mcp_names:
        argv += ["-c", f"mcp_servers.{name}.enabled=false"]
    argv.extend(extra_args)
    return argv


_IGNORED_WORKSPACE_DIRS: frozenset[str] = frozenset({".git", ".codex", "__pycache__", ".venv", "node_modules"})

_CODEX_DELIVERABLE_RE = re.compile(
    r"(?:(?:做|写|生成|制作|整理|导出|输出|修改|重构|开发|编写).{0,24}?"
    r"(?:ppt|pptx|幻灯片|演示文稿|excel|xlsx|表格|csv|pdf|word|docx|脚本|代码|程序|网页|html|markdown|报告文件))|"
    r"(?:(?:用|交给|让)\s*codex\b)|"
    r"(?:把第\s*[0-9一二三四五六七八九十百]+\s*页.{0,12}?(?:改|调整|精简|重写|删|加))",
    re.I,
)
_CODEX_UI_ONLY_RE = re.compile(
    r"^(?:打开|关闭|退出|切换|切到|点一下|点击|双击|按一下|滚动|截图|放大|缩小|返回)\s*\S{1,16}$",
    re.I,
)


def is_codex_slow_brain_intent(text: str, *, has_matter_file_artifact: bool = False) -> bool:
    """Return True when a request should delegate to the Codex slow-brain deliverable engine.

    Pure desktop navigation clicks remain on the fast brain, and pure-text Q&A remains on longform.
    """
    cleaned = (text or "").strip()
    if not cleaned or _CODEX_UI_ONLY_RE.match(cleaned):
        return False
    if _CODEX_DELIVERABLE_RE.search(cleaned):
        return True
    if has_matter_file_artifact and re.search(r"(?:改一下|修改|更新|重做|导出|加一页|删一页|润色文件)", cleaned):
        return True
    return False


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


def _snapshot_workdir(workdir: Path) -> dict[Path, tuple[int, int]]:
    snap: dict[Path, tuple[int, int]] = {}
    if not workdir.exists():
        return snap
    for p in workdir.rglob("*"):
        if any(part in _IGNORED_WORKSPACE_DIRS for part in p.relative_to(workdir).parts):
            continue
        if p.is_file() and not p.is_symlink():
            try:
                st = p.stat()
                snap[p.resolve()] = (st.st_mtime_ns, st.st_size)
            except OSError:
                continue
    return snap


def _extract_file_change_paths(item: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    if isinstance(item.get("path"), str) and item["path"].strip():
        paths.append(item["path"].strip())
    changes = item.get("changes")
    if isinstance(changes, list):
        for ch in changes:
            if isinstance(ch, dict):
                cp = ch.get("path") or ch.get("file") or ch.get("filePath")
                if isinstance(cp, str) and cp.strip():
                    paths.append(cp.strip())
    return paths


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
        turn_timeout_s: float = 600.0,
    ) -> None:
        self.coord = coordinator
        self.store = coordinator.store
        self._client_factory = client_factory
        self.safety_gate = safety_gate or SafetyGate(risk_profile="payment_only")
        self.tool_gate = tool_gate or ObservedDesktopToolGate(coordinator, safety_gate=self.safety_gate)
        self.effort = effort
        self.turn_timeout_s = max(1.0, float(turn_timeout_s))
        self._active_clients: dict[str, tuple[CodexRpcClient, str, str, str]] = {}
        # task_id -> (client, thread_id, turn_id, run_id)

    async def probe(self) -> EngineProbeResult:
        try:
            codex = find_codex()
        except Exception as exc:
            return EngineProbeResult(
                engine_kind=self.engine_kind,
                installed=False,
                callable=False,
                detail=str(exc),
            )
        try:
            _ = build_codex_slow_brain_argv(codex_bin=codex)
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
            detail=codex,
        )

    async def _open_client(self, workdir: Path) -> CodexRpcClient:
        if self._client_factory is not None:
            client = self._client_factory(workdir)
            if inspect.isawaitable(client):
                client = await client
            await client.start()
            return client
        argv = build_codex_slow_brain_argv()
        transport = ProcessTransport(argv, str(workdir))
        await transport.start()
        client = CodexClient(transport)
        await client.start()
        return client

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
    ) -> EngineTaskResult:
        return await self._run_session(
            task=task,
            view=view,
            workdir=workdir,
            prompt_text=view.brief_text,
            resume_thread_id=None,
            approval_callback=approval_callback,
            progress_callback=progress_callback,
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
    ) -> EngineTaskResult:
        """Resume ONLY if the thread was created by StarDive, belongs to this matter, and is unrevoked."""
        candidate_tid = task.engine_thread_id
        authorized = bool(
            candidate_tid
            and self.store.is_authorized_engine_thread(
                engine_kind=self.engine_kind,
                thread_id=candidate_tid,
                matter_id=task.matter_id,
            )
        )
        prompt = f"{view.brief_text}\n\n后续要求：{followup_prompt}"
        return await self._run_session(
            task=task,
            view=view,
            workdir=workdir,
            prompt_text=prompt,
            resume_thread_id=candidate_tid if authorized else None,
            approval_callback=approval_callback,
            progress_callback=progress_callback,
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
    ) -> EngineTaskResult:
        workdir.mkdir(parents=True, exist_ok=True)
        pre_turn_files = _snapshot_workdir(workdir)
        run_id = task.run_id or f"run-{uuid.uuid4().hex[:10]}"
        snapshot_epoch = view.privacy_epoch
        transcript: list[dict[str, Any]] = []
        client = await self._open_client(workdir)
        thread_id = ""
        turn_id = ""

        try:
            params = self._thread_params(workdir, instructions=view.brief_text)
            if resume_thread_id:
                try:
                    res = await client.request(
                        "thread/resume",
                        {**params, "threadId": resume_thread_id},
                        timeout=90.0,
                    )
                except Exception:
                    # Clean rebuild from authoritative StarDive task facts when resume fails.
                    res = await client.request("thread/start", params, timeout=90.0)
            else:
                res = await client.request("thread/start", params, timeout=90.0)

            thread_id = str((res.get("thread") or {}).get("id") or "")
            if not thread_id:
                raise RuntimeError("codex returned empty thread id")

            q = client.subscribe(thread_id)
            turn_res = await client.request(
                "turn/start",
                {
                    "threadId": thread_id,
                    "effort": self.effort,
                    "input": [{"type": "text", "text": prompt_text}],
                },
                timeout=90.0,
            )
            turn_id = str((turn_res.get("turn") or {}).get("id") or f"turn-{uuid.uuid4().hex[:8]}")
            self._active_clients[task.task_id] = (client, thread_id, turn_id, run_id)

            running_task = TaskRecord(
                task_id=task.task_id,
                matter_id=task.matter_id,
                goal=task.goal,
                status="running",
                evidence_state=EvidenceState.DISPATCHED,
                run_id=run_id,
                revision=task.revision,
                engine_kind=self.engine_kind,
                engine_thread_id=thread_id,
                target_id=task.target_id,
                target_generation=task.target_generation,
                milestone="慢脑已启动",
                privacy_epoch=snapshot_epoch,
            )
            self.store.upsert_task(running_task, expected_privacy_epoch=snapshot_epoch)
            transcript.append({"ts": time.time(), "event": "turn_started", "thread_id": thread_id, "turn_id": turn_id})
            self._mirror_run(run_id, task, thread_id, "running", transcript, snapshot_epoch)

            messages: list[str] = []
            delivered_files: list[dict[str, Any]] = []
            turn_status = "completed"
            evidence_state = EvidenceState.VERIFIED
            denied_in_turn = False

            try:
                async with asyncio.timeout(self.turn_timeout_s):
                    while True:
                        msg = await q.get()
                        if msg is None:
                            turn_status = "interrupted"
                            evidence_state = EvidenceState.UNKNOWN
                            break
                        method = str(msg.get("method") or "")
                        p = msg.get("params") or {}
                        transcript.append({"ts": time.time(), "method": method})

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
                            if decision.approved:
                                await client.reply(msg, decision.response_payload or {"decision": "accept"})
                            else:
                                await client.reply(msg, {"decision": "decline"})
                                denied_in_turn = True
                                evidence_state = EvidenceState.DENIED
                            continue

                        if method == "item/completed":
                            item = p.get("item") or {}
                            itype = str(item.get("type") or "")
                            if itype == "agentMessage" and item.get("text"):
                                messages.append(str(item["text"]))
                            elif itype == "artifactDelivered" and item.get("path"):
                                delivered_files.append(dict(item))
                            elif itype == "fileChange":
                                for changed_path in _extract_file_change_paths(item):
                                    delivered_files.append({"path": changed_path})
                            if progress_callback is not None:
                                cb_res = progress_callback({"task_id": task.task_id, "method": method, "item_type": itype})
                                if inspect.isawaitable(cb_res):
                                    await cb_res

                        if method == "turn/completed":
                            turn_obj = p.get("turn") or {}
                            raw_status = str(turn_obj.get("status") or "completed")
                            if raw_status in ("interrupted", "cancelled"):
                                turn_status = "interrupted"
                                evidence_state = EvidenceState.DENIED if denied_in_turn else EvidenceState.NOT_EXECUTED
                            elif raw_status == "failed":
                                turn_status = "failed"
                                evidence_state = EvidenceState.DENIED if denied_in_turn else EvidenceState.UNKNOWN
                            elif denied_in_turn:
                                evidence_state = EvidenceState.DENIED
                            break
            except TimeoutError:
                turn_status = "timeout"
                evidence_state = EvidenceState.UNKNOWN
                transcript.append({"ts": time.time(), "event": "turn_timeout", "timeout_s": self.turn_timeout_s})
                try:
                    await self.interrupt_task(task)
                except Exception as exc:
                    _log.debug("codex_timeout_interrupt_err err=%s", type(exc).__name__)

            # Also discover real workspace file creations/updates produced by Codex even without explicit artifact items.
            seen_paths: set[Path] = set()
            for df in delivered_files:
                fp = Path(str(df["path"]))
                if not fp.is_absolute():
                    fp = (workdir / fp).resolve()
                else:
                    fp = fp.resolve()
                seen_paths.add(fp)
            if turn_status == "completed":
                post_turn_files = _snapshot_workdir(workdir)
                for fpath, meta in sorted(post_turn_files.items()):
                    if fpath not in seen_paths and pre_turn_files.get(fpath) != meta:
                        delivered_files.append({"path": str(fpath)})
                        seen_paths.add(fpath)

            registered: list[ArtifactRecord] = []
            registered_paths: set[Path] = set()
            for df in delivered_files:
                fpath = Path(str(df["path"]))
                if not fpath.is_absolute():
                    fpath = (workdir / fpath).resolve()
                else:
                    fpath = fpath.resolve()
                if fpath in registered_paths:
                    continue
                if fpath.exists() and fpath.is_file():
                    registered_paths.add(fpath)
                    art = self.coord.register_artifact(
                        artifact_id=df.get("artifact_id"),
                        matter_id=task.matter_id,
                        task_id=task.task_id,
                        artifact_type=str(df.get("artifact_type") or fpath.suffix.lstrip(".") or "file"),
                        title=str(df.get("title") or fpath.stem),
                        location=str(fpath),
                        content_hash=sha256_file(fpath),
                        derived_from=str(df.get("derived_from") or ""),
                        verification_status="verified",
                        summary=str(df.get("summary") or ""),
                        expected_privacy_epoch=snapshot_epoch,
                    )
                    if art is not None:
                        registered.append(art)

            final_text = "\n".join(messages).strip()
            transcript.append(
                {
                    "ts": time.time(),
                    "event": "turn_finished",
                    "status": turn_status,
                    "final_text": final_text[:1500],
                    "artifacts": [a.ref for a in registered],
                }
            )
            self._mirror_run(run_id, task, thread_id, turn_status, transcript, snapshot_epoch)
            self.store.upsert_task(
                TaskRecord(
                    task_id=task.task_id,
                    matter_id=task.matter_id,
                    goal=task.goal,
                    status=turn_status,
                    evidence_state=evidence_state,
                    run_id=run_id,
                    revision=task.revision + 1,
                    engine_kind=self.engine_kind,
                    engine_thread_id=thread_id,
                    target_id=task.target_id,
                    target_generation=task.target_generation,
                    milestone=final_text[:200] or turn_status,
                    privacy_epoch=snapshot_epoch,
                ),
                expected_privacy_epoch=snapshot_epoch,
            )
            if final_text:
                self.coord.record_assistant_reply(
                    text=final_text,
                    path_kind="slow_brain:codex",
                    matter_id=task.matter_id,
                    task_id=task.task_id,
                    referenced_artifact_ref=registered[-1].ref if registered else "",
                    expected_privacy_epoch=snapshot_epoch,
                )
            return EngineTaskResult(
                task_id=task.task_id,
                run_id=run_id,
                thread_id=thread_id,
                status=turn_status,
                final_text=final_text,
                artifacts=tuple(registered),
                evidence_state=evidence_state,
            )
        finally:
            self._active_clients.pop(task.task_id, None)
            await client.close()

    def _mirror_run(
        self,
        run_id: str,
        task: TaskRecord,
        thread_id: str,
        status: str,
        transcript: list[dict[str, Any]],
        privacy_epoch: int,
    ) -> None:
        """Persist StarDive's own encrypted mirror copy of the Codex run."""
        self.store.save_engine_run(
            EngineRunRecord(
                run_id=run_id,
                task_id=task.task_id,
                matter_id=task.matter_id,
                engine_kind=self.engine_kind,
                thread_id=thread_id,
                status=status,
                transcript=list(transcript),
                revoked=False,
                privacy_epoch=privacy_epoch,
            ),
            expected_privacy_epoch=privacy_epoch,
        )

    async def steer_task(self, task: TaskRecord, instruction: str) -> bool:
        """Cache-preserving mid-task steer via Codex `turn/steer`."""
        entry = self._active_clients.get(task.task_id)
        if entry is None:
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
        entry = self._active_clients.get(task.task_id)
        if entry is None:
            return False
        client, thread_id, turn_id, run_id = entry
        # Step 0: immediately revoke tool-gate authority & invalidate desktop observations.
        self.tool_gate.revoke_run(run_id)
        self.coord.invalidate_observations("engine_interrupt", target_id=task.target_id)
        # Step 1: interrupt active Codex turn.
        await client.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout=15.0)
        # Step 2: clean any background terminal processes Codex spawned (proven required in verify_stop.py).
        try:
            await client.request("thread/backgroundTerminals/clean", {"threadId": thread_id}, timeout=15.0)
        except Exception as exc:
            _log.debug("codex_background_terminal_clean_err err=%s", type(exc).__name__)
        return True
