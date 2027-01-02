"""Model-agnostic standard JSON tool registry and builtin tools for StarDive's native slow brain.

Deliberately avoids Codex-proprietary `apply_patch` grammar so DeepSeek, Qwen, Doubao, GPT,
Claude, and Gemini all execute workspace file edits, controlled shell commands, artifact checks,
on-demand skills, web search, and observed desktop actions with zero protocol degradation.
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import zipfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from freefall.commands import Command
from freefall.providers.base import Frame, ToolSpec
from freefall.providers.tool_stream import ToolCall
from freefall.stardive.agent_os.models import EvidenceState
from freefall.stardive.dsl import parse_dsl_line
from freefall.stardive.engines.base import EngineApprovalRequest, sha256_file
from freefall.stardive.engines.desktop_mcp import translate_desktop_dsl_to_wire
from freefall.stardive.engines.native.context_budget import SCRATCH_DIR_NAME
from freefall.stardive.engines.native.protocol import ToolContext, ToolDefinition, ToolOutcome

_log = logging.getLogger(__name__)

_IGNORED_DIRS: frozenset[str] = frozenset(
    {".git", ".codex", "__pycache__", ".venv", "node_modules", SCRATCH_DIR_NAME}
)
_SECRET_ENV_SUBSTRINGS: tuple[str, ...] = (
    "API_KEY",
    "SECRET",
    "TOKEN",
    "PASSWORD",
    "PASSWD",
    "COOKIE",
    "CREDENTIAL",
    "PRIVATE_KEY",
)
_SECRET_ENV_PREFIXES: tuple[str, ...] = ("RAIXIS_", "OPENAI_", "ANTHROPIC_", "DEEPSEEK_", "ARK_", "DASHSCOPE_")
_ZIP_OFFICE_EXTS: frozenset[str] = frozenset({".pptx", ".xlsx", ".docx"})


def probe_local_document_runtime() -> str:
    """Zero-dependency runtime probe informing the model which doc/media libraries exist locally."""
    checks = (
        ("pptx", importlib.util.find_spec("pptx") is not None),
        ("openpyxl", importlib.util.find_spec("openpyxl") is not None),
        ("docx", importlib.util.find_spec("docx") is not None),
        ("ffmpeg", shutil.which("ffmpeg") is not None),
        ("node", shutil.which("node") is not None),
    )
    parts = [f"python3=有"] + [f"{name}={'有' if ok else '无'}" for name, ok in checks]
    return "[本机环境能力: " + ", ".join(parts) + "]"


def sanitize_subprocess_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Strip credentials and provider secrets before spawning any slow-brain shell subprocess."""
    src = os.environ if base_env is None else base_env
    clean: dict[str, str] = {}
    for k, v in src.items():
        ku = k.upper()
        if any(ku.startswith(pref) for pref in _SECRET_ENV_PREFIXES):
            continue
        if any(sub in ku for sub in _SECRET_ENV_SUBSTRINGS):
            continue
        clean[k] = v
    return clean


async def terminate_process_tree(proc: asyncio.subprocess.Process) -> None:
    """Terminate a managed subprocess and its entire process group/tree (macOS, Linux, Windows)."""
    if proc.returncode is not None:
        return
    pid = getattr(proc, "pid", None)
    try:
        if os.name == "posix" and isinstance(pid, int) and pid > 0:
            try:
                pgid = os.getpgid(pid)
                os.killpg(pgid, signal.SIGTERM)
            except ProcessLookupError:
                return
            except OSError:
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=0.8)
                return
            except TimeoutError:
                try:
                    os.killpg(os.getpgid(pid), signal.SIGKILL)
                except (ProcessLookupError, OSError):
                    proc.kill()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=1.5)
                except TimeoutError:
                    pass
                return

        # Windows or fallback
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=0.8)
            return
        except TimeoutError:
            pass
        if os.name == "nt" and isinstance(pid, int) and pid > 0:
            try:
                killer = await asyncio.create_subprocess_exec(
                    "taskkill",
                    "/F",
                    "/T",
                    "/PID",
                    str(pid),
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(killer.wait(), timeout=2.0)
            except Exception:
                proc.kill()
        else:
            proc.kill()
        try:
            await asyncio.wait_for(proc.wait(), timeout=1.5)
        except TimeoutError:
            pass
    except ProcessLookupError:
        return
    except Exception as exc:
        _log.debug("terminate_process_tree_err err=%s", type(exc).__name__)


def validate_artifact_file(path: Path) -> tuple[bool, str]:
    """Verify real existence, non-empty size, and basic format magic bytes before artifact registration."""
    if not path.exists() or not path.is_file():
        return False, "file_not_found"
    try:
        size = path.stat().st_size
    except OSError:
        return False, "stat_failed"
    if size <= 0:
        return False, "empty_file"

    ext = path.suffix.lower()
    try:
        with path.open("rb") as fh:
            head = fh.read(16)
    except OSError:
        return False, "read_failed"

    if ext in _ZIP_OFFICE_EXTS:
        if not head.startswith(b"PK\x03\x04"):
            return False, f"invalid_office_zip_header:{ext}"
        try:
            with zipfile.ZipFile(path, "r") as zf:
                if not zf.namelist():
                    return False, f"empty_office_archive:{ext}"
        except zipfile.BadZipFile:
            return False, f"corrupt_office_archive:{ext}"
    elif ext == ".pdf":
        if not head.startswith(b"%PDF-"):
            return False, "invalid_pdf_header"
    elif ext == ".png":
        if not head.startswith(b"\x89PNG\r\n\x1a\n"):
            return False, "invalid_png_header"
    elif ext in (".jpg", ".jpeg"):
        if not head.startswith(b"\xff\xd8\xff"):
            return False, "invalid_jpeg_header"
    return True, "ok"


async def _resolve_workspace_path(
    raw_path: str,
    ctx: ToolContext,
    *,
    write: bool,
    allow_scratch: bool = False,
) -> tuple[Path | None, str]:
    """Resolve `raw_path` strictly inside `ctx.workdir`; outside paths require explicit approval."""
    cleaned = (raw_path or "").strip()
    if not cleaned:
        return None, "empty_path"
    root = ctx.workdir.resolve()
    candidate = Path(cleaned).expanduser()
    resolved = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()

    inside = resolved == root or resolved.is_relative_to(root)
    if inside:
        if not allow_scratch:
            try:
                rel_parts = resolved.relative_to(root).parts
                if rel_parts and rel_parts[0] == SCRATCH_DIR_NAME and write:
                    return None, "scratch_dir_read_only"
            except ValueError:
                pass
        return resolved, ""

    if ctx.approval_callback is None:
        ctx.denied_in_turn = True
        return None, "outside_workspace_denied"
    req = EngineApprovalRequest(
        method="workspace/outsideAccess",
        command=str(resolved),
        reason=f"请求{'写入' if write else '读取'}工作区外路径：{resolved}",
        raw_params={"path": str(resolved), "write": write},
    )
    decision = await ctx.approval_callback(req)
    if not decision.approved:
        ctx.denied_in_turn = True
        return None, f"outside_workspace_denied:{decision.reason or 'rejected'}"
    return resolved, ""


def _atomic_write_utf8(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Builtin Tool Handlers
# ---------------------------------------------------------------------------


async def _tool_workspace_list(args: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
    raw = str(args.get("path") or ".")
    max_depth = max(1, min(5, int(args.get("max_depth", 2) or 2)))
    target, err = await _resolve_workspace_path(raw, ctx, write=False, allow_scratch=True)
    if target is None:
        return ToolOutcome(ok=False, output=f"路径拒绝：{err}", error=err, evidence_state=EvidenceState.DENIED)
    if not target.exists():
        return ToolOutcome(ok=False, output="目录不存在。", error="not_found")
    if target.is_file():
        return ToolOutcome(ok=True, output=f"- {target.name} ({target.stat().st_size} bytes)")

    root = ctx.workdir.resolve()
    entries: list[str] = []
    for p in sorted(target.rglob("*")):
        try:
            rel = p.relative_to(target)
        except ValueError:
            continue
        if len(rel.parts) > max_depth:
            continue
        if any(part in _IGNORED_DIRS for part in rel.parts):
            continue
        disp = p.relative_to(root).as_posix() if p.is_relative_to(root) else rel.as_posix()
        if p.is_dir():
            entries.append(f"- {disp}/")
        else:
            try:
                sz = p.stat().st_size
            except OSError:
                sz = 0
            entries.append(f"- {disp} ({sz} bytes)")
        if len(entries) >= 120:
            entries.append("... (已达显示上限 120 项)")
            break
    return ToolOutcome(ok=True, output="\n".join(entries) if entries else "（工作区为空）")


async def _tool_workspace_read(args: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
    raw = str(args.get("path") or "")
    start_line = max(1, int(args.get("start_line", 1) or 1))
    end_line = max(start_line, int(args.get("end_line", start_line + 199) or (start_line + 199)))
    target, err = await _resolve_workspace_path(raw, ctx, write=False, allow_scratch=True)
    if target is None:
        return ToolOutcome(ok=False, output=f"路径拒绝：{err}", error=err, evidence_state=EvidenceState.DENIED)
    if not target.exists() or not target.is_file():
        return ToolOutcome(ok=False, output=f"文件不存在：{raw}", error="file_not_found")
    try:
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return ToolOutcome(ok=False, output=f"读取失败：{exc}", error="read_error")
    selected = lines[start_line - 1 : end_line]
    numbered = [f"{i}: {ln}" for i, ln in enumerate(selected, start=start_line)]
    header = f"[文件 {raw} 第 {start_line}-{min(end_line, len(lines))} 行 / 共 {len(lines)} 行]"
    return ToolOutcome(ok=True, output="\n".join([header, *numbered]))


async def _tool_workspace_write(args: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
    raw = str(args.get("path") or "")
    content = str(args.get("content") or "")
    target, err = await _resolve_workspace_path(raw, ctx, write=True)
    if target is None:
        return ToolOutcome(ok=False, output=f"写入被拒绝：{err}", error=err, evidence_state=EvidenceState.DENIED)
    try:
        _atomic_write_utf8(target, content)
    except OSError as exc:
        return ToolOutcome(ok=False, output=f"写入失败：{exc}", error="write_error")
    return ToolOutcome(ok=True, output=f"已写入 {raw}（{len(content)} 字符）。")


async def _tool_workspace_edit(args: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
    raw = str(args.get("path") or "")
    old_text = str(args.get("old_text") or "")
    new_text = str(args.get("new_text") or "")
    replace_all = bool(args.get("replace_all", False))
    if not old_text:
        return ToolOutcome(ok=False, output="old_text 不能为空。", error="empty_old_text")
    target, err = await _resolve_workspace_path(raw, ctx, write=True)
    if target is None:
        return ToolOutcome(ok=False, output=f"编辑被拒绝：{err}", error=err, evidence_state=EvidenceState.DENIED)
    if not target.exists() or not target.is_file():
        return ToolOutcome(ok=False, output=f"文件不存在：{raw}", error="file_not_found")
    try:
        current = target.read_text(encoding="utf-8")
    except OSError as exc:
        return ToolOutcome(ok=False, output=f"读取失败：{exc}", error="read_error")
    count = current.count(old_text)
    if count == 0:
        return ToolOutcome(ok=False, output="未在文件中找到完全匹配的 old_text，请先 workspace_read 核对。", error="old_text_not_found")
    if count > 1 and not replace_all:
        return ToolOutcome(
            ok=False,
            output=f"old_text 命中了 {count} 处，请提供更长上下文或传 replace_all=true。",
            error="ambiguous_match",
        )
    updated = current.replace(old_text, new_text) if replace_all else current.replace(old_text, new_text, 1)
    try:
        _atomic_write_utf8(target, updated)
    except OSError as exc:
        return ToolOutcome(ok=False, output=f"保存失败：{exc}", error="write_error")
    return ToolOutcome(ok=True, output=f"已精确更新 {raw}（替换 {count if replace_all else 1} 处）。")


async def _tool_workspace_search(args: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
    pattern = str(args.get("pattern") or "").strip()
    raw = str(args.get("path") or ".")
    max_hits = max(1, min(100, int(args.get("max_hits", 50) or 50)))
    if not pattern:
        return ToolOutcome(ok=False, output="pattern 不能为空。", error="empty_pattern")
    target, err = await _resolve_workspace_path(raw, ctx, write=False, allow_scratch=True)
    if target is None:
        return ToolOutcome(ok=False, output=f"搜索被拒绝：{err}", error=err, evidence_state=EvidenceState.DENIED)
    if not target.exists():
        return ToolOutcome(ok=False, output="搜索目录不存在。", error="not_found")
    try:
        rx = re.compile(pattern, re.I)
    except re.error:
        rx = re.compile(re.escape(pattern), re.I)

    files = [target] if target.is_file() else sorted(p for p in target.rglob("*") if p.is_file())
    root = ctx.workdir.resolve()
    hits: list[str] = []
    for p in files:
        try:
            rel_parts = p.relative_to(root).parts if p.is_relative_to(root) else p.parts
        except ValueError:
            rel_parts = p.parts
        if any(part in _IGNORED_DIRS for part in rel_parts):
            continue
        try:
            if p.stat().st_size > 2 * 1024 * 1024:
                continue
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        disp = p.relative_to(root).as_posix() if p.is_relative_to(root) else p.name
        for lineno, line in enumerate(text.splitlines(), start=1):
            if rx.search(line):
                hits.append(f"{disp}:{lineno}: {line.strip()[:160]}")
                if len(hits) >= max_hits:
                    return ToolOutcome(ok=True, output="\n".join(hits))
    return ToolOutcome(ok=True, output="\n".join(hits) if hits else "（未找到匹配项）")


async def _tool_shell_exec(args: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
    command = str(args.get("command") or "").strip()
    timeout_s = max(1.0, min(120.0, float(args.get("timeout_s", 30.0) or 30.0)))
    if not command:
        return ToolOutcome(ok=False, output="command 不能为空。", error="empty_command")

    # Minimal 2-gate safety: hard deny destructive shell (DENY_TEXT) + confirm payment commands.
    cmd_obj = Command("type", {"text": command}, raw=command)
    verdict = ctx.tool_gate.safety_gate.rule_check(cmd_obj)
    if verdict is not None and verdict.action == "deny":
        ctx.denied_in_turn = True
        ctx.coordinator.record_action_evidence(
            task_id=ctx.task.task_id,
            action_key=f"shell:{hash(command) & 0xFFFFFFFF:x}",
            action_summary=command[:160],
            evidence_state=EvidenceState.DENIED,
            detail=verdict.reason,
            expected_privacy_epoch=ctx.privacy_epoch,
        )
        return ToolOutcome(
            ok=False,
            output=f"安全护栏已硬拦截极危命令：{verdict.reason}",
            error=f"denied:{verdict.reason}",
            evidence_state=EvidenceState.DENIED,
        )

    pay_reason = ctx.tool_gate.safety_gate.payment_floor(cmd_obj)
    if pay_reason:
        if ctx.approval_callback is None:
            ctx.denied_in_turn = True
            return ToolOutcome(
                ok=False,
                output=f"涉及资金或支付操作，需要用户确认：{pay_reason}",
                error=f"payment_confirm_required:{pay_reason}",
                evidence_state=EvidenceState.DENIED,
            )
        decision = await ctx.approval_callback(
            EngineApprovalRequest(
                method="shell/paymentApproval",
                command=command,
                reason=pay_reason,
                raw_params={"command": command},
            )
        )
        if not decision.approved:
            ctx.denied_in_turn = True
            return ToolOutcome(
                ok=False,
                output="用户拒绝了该资金相关命令。",
                error="denied_by_user",
                evidence_state=EvidenceState.DENIED,
            )

    if ctx.cancel_event is not None and ctx.cancel_event.is_set():
        return ToolOutcome(ok=False, output="任务已取消。", error="cancelled", evidence_state=EvidenceState.NOT_EXECUTED)

    ctx.workdir.mkdir(parents=True, exist_ok=True)
    clean_env = sanitize_subprocess_env()
    spawn_kwargs: dict[str, Any] = {
        "cwd": str(ctx.workdir),
        "env": clean_env,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
    }
    if os.name == "posix":
        spawn_kwargs["start_new_session"] = True
    elif os.name == "nt":
        spawn_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

    proc = await asyncio.create_subprocess_shell(command, **spawn_kwargs)
    ctx.active_procs.add(proc)
    try:
        comm_task = asyncio.create_task(proc.communicate())
        cancel_task = (
            asyncio.create_task(ctx.cancel_event.wait())
            if ctx.cancel_event is not None
            else None
        )
        wait_set: set[asyncio.Task[Any]] = {comm_task}
        if cancel_task is not None:
            wait_set.add(cancel_task)
        done, pending = await asyncio.wait(wait_set, timeout=timeout_s, return_when=asyncio.FIRST_COMPLETED)
        for p in pending:
            p.cancel()
        if cancel_task is not None and cancel_task in done:
            await terminate_process_tree(proc)
            return ToolOutcome(ok=False, output="命令已被中断停止。", error="cancelled", evidence_state=EvidenceState.NOT_EXECUTED)
        if comm_task not in done:
            await terminate_process_tree(proc)
            return ToolOutcome(ok=False, output=f"命令执行超时（>{timeout_s:.0f}s），已强杀进程组。", error="timeout")

        stdout_b, stderr_b = comm_task.result()
        stdout_s = stdout_b.decode("utf-8", errors="replace").strip()
        stderr_s = stderr_b.decode("utf-8", errors="replace").strip()
        rc = int(proc.returncode or 0)
        chunks = [f"exit_code={rc}"]
        if stdout_s:
            chunks.append(f"stdout:\n{stdout_s}")
        if stderr_s:
            chunks.append(f"stderr:\n{stderr_s}")
        return ToolOutcome(
            ok=(rc == 0),
            output="\n".join(chunks),
            error="" if rc == 0 else f"exit_code_{rc}",
        )
    finally:
        ctx.active_procs.discard(proc)
        if proc.returncode is None:
            await terminate_process_tree(proc)


async def _tool_artifact_register(args: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
    raw = str(args.get("path") or "").strip()
    title = str(args.get("title") or "").strip()
    summary = str(args.get("summary") or "").strip()
    art_type = str(args.get("artifact_type") or "").strip()
    artifact_id = str(args.get("artifact_id") or "").strip() or None
    derived_from = str(args.get("derived_from") or "").strip()

    target, err = await _resolve_workspace_path(raw, ctx, write=False)
    if target is None:
        return ToolOutcome(ok=False, output=f"产出物路径被拒绝：{err}", error=err, evidence_state=EvidenceState.DENIED)

    valid, v_err = validate_artifact_file(target)
    if not valid:
        return ToolOutcome(ok=False, output=f"产出物核验未通过：{v_err}", error=v_err)

    digest = sha256_file(target)
    eff_type = art_type or target.suffix.lstrip(".").lower() or "file"
    caps = ("pages",) if eff_type in ("pptx", "ppt", "pdf", "docx") else ()
    art = ctx.coordinator.register_artifact(
        artifact_id=artifact_id,
        matter_id=ctx.task.matter_id,
        task_id=ctx.task.task_id,
        artifact_type=eff_type,
        title=title or target.stem,
        location=str(target),
        content_hash=digest,
        derived_from=derived_from,
        verification_status="verified",
        summary=summary,
        capabilities=caps,
        expected_privacy_epoch=ctx.privacy_epoch,
    )
    if art is None:
        return ToolOutcome(ok=False, output="隐私代际已变更，产出物登记已作废。", error="privacy_epoch_stale")
    ctx.registered_artifacts.append(art)
    return ToolOutcome(
        ok=True,
        output=f"产出物已核验并登记：{art.ref}（{art.title}，sha256={digest[:12]}）",
        registered_artifact=art,
        evidence_state=EvidenceState.VERIFIED,
    )


async def _tool_skill_load(args: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
    skill_id = str(args.get("skill_id") or "").strip().lower()
    if not skill_id:
        return ToolOutcome(ok=False, output="请提供 skill_id。", error="empty_skill_id")
    if ctx.skill_manager is None:
        return ToolOutcome(ok=False, output="技能引擎未启用。", error="skill_manager_unavailable")
    matter_dir = None
    if ctx.task.matter_id:
        m = ctx.coordinator.store.get_matter(ctx.task.matter_id)
        if m is not None:
            matter_dir = ctx.coordinator.store.matter_markdown_dir(m)
    loaded = ctx.skill_manager.load_skill(skill_id, matter_dir=matter_dir)
    if loaded is None:
        return ToolOutcome(ok=False, output=f"未找到技能 {skill_id}，请直接按通用方法完成或联网参考。", error="skill_not_found")
    ctx.loaded_skills.add(loaded.meta.skill_id)
    parts = [
        f"# 已加载技能：{loaded.meta.name}（{loaded.meta.skill_id}，来源={loaded.meta.source_layer}）",
        loaded.instructions_md,
    ]
    if loaded.templates:
        parts.append("可用模板：" + "、".join(loaded.templates))
    if loaded.scripts:
        parts.append("可用校验/渲染脚本：" + "、".join(loaded.scripts))
    if loaded.meta.verify_hint:
        parts.append(f"必做自检要求：{loaded.meta.verify_hint}")
    return ToolOutcome(
        ok=True,
        output="\n\n".join(parts),
        loaded_skill_id=loaded.meta.skill_id,
    )


async def _tool_web_search(
    args: dict[str, Any],
    ctx: ToolContext,
    *,
    search_fn: Callable[..., Awaitable[Any]] | None = None,
) -> ToolOutcome:
    from freefall.stardive.web_search import format_web_search_context, run_raixis_web_search

    query = str(args.get("query") or "").strip()
    freshness = str(args.get("freshness") or "oneDay").strip()
    count = max(1, min(10, int(args.get("count", 5) or 5)))
    if not query:
        return ToolOutcome(ok=False, output="query 不能为空。", error="empty_query")
    fn = search_fn or run_raixis_web_search
    try:
        resp = await fn(query, freshness=freshness, count=count, config=ctx.config)
    except Exception as exc:
        return ToolOutcome(ok=False, output=f"联网搜索暂不可用（{type(exc).__name__}）。", error="search_error")
    if not getattr(resp, "ok", False):
        return ToolOutcome(
            ok=False,
            output=f"联网搜索未返回结果：{getattr(resp, 'error', 'unavailable')}",
            error=str(getattr(resp, "error", "unavailable")),
        )
    formatted = format_web_search_context(resp, max_chars=2600)
    return ToolOutcome(ok=True, output=formatted or "（未检索到相关公开网页）")


async def _tool_report_progress(args: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
    message = str(args.get("message") or args.get("summary") or "").strip()[:64]
    if not message:
        return ToolOutcome(ok=False, output="message 不能为空。", error="empty_message")
    if ctx.progress_callback is not None:
        try:
            res = ctx.progress_callback(
                {
                    "task_id": ctx.task.task_id,
                    "kind": "progress",
                    "stage": "progress",
                    "summary": message,
                }
            )
            if inspect.isawaitable(res):
                await res
        except Exception as exc:
            _log.debug("native_report_progress_err err=%s", type(exc).__name__)
    return ToolOutcome(ok=True, output=f"已向用户播报进度：{message}")


async def _tool_ask_user(args: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
    _ = ctx
    question = str(args.get("question") or "").strip()
    raw_opts = args.get("options") or ()
    options = tuple(str(x).strip()[:80] for x in raw_opts if str(x).strip())[:5] if isinstance(raw_opts, (list, tuple)) else ()
    if not question:
        return ToolOutcome(ok=False, output="question 不能为空。", error="empty_question")
    return ToolOutcome(
        ok=True,
        output=f"已挂起等待用户回复：{question}",
        ask_question=question,
        ask_options=options,
    )


async def _tool_matter_memory_read(args: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
    section = str(args.get("section") or "all").strip().lower()
    store = ctx.coordinator.store
    parts: list[str] = []
    profile = store.get_user_profile()
    if not profile.is_empty and section in ("all", "profile"):
        parts.append("个人画像：\n" + profile.format_brief())

    mid = ctx.task.matter_id
    if not mid:
        parts.append("当前任务未归属特定客户/事项（仅可见通用个人偏好，禁止读取任何私有客户资料）。")
        return ToolOutcome(ok=True, output="\n\n".join(parts))

    matter = store.get_matter(mid)
    if matter is None:
        return ToolOutcome(ok=True, output="当前事项暂无记录。")
    if section in ("all", "summary") and matter.summary_md:
        parts.append(f"事项【{matter.title}】摘要（截至 seq={matter.summary_covered_seq}）：\n{matter.summary_md}")
    if section in ("all", "rules"):
        rules = ctx.coordinator.scope.resolve_effective_rules(matter_id=mid, task_id=ctx.task.task_id)
        if rules:
            parts.append("当前生效规则：\n" + "\n".join(f"- [{r.rule_key}] {r.value}" for r in rules))
    if section in ("all", "artifacts"):
        arts = store.list_artifacts(matter_id=mid, latest_only=True, limit=10)
        if arts:
            parts.append("本事项产出物：\n" + "\n".join(f"- {a.ref}: {a.title} ({a.artifact_type}, {a.location or '无路径'})" for a in arts))
    if section in ("all", "events"):
        evs = store.list_events(matter_id=mid, after_seq=matter.summary_covered_seq, limit=25)
        facts = [f"- seq={e.seq} [{e.kind}] {json.dumps(e.payload, ensure_ascii=False)[:180]}" for e in evs]
        if facts:
            parts.append("摘要后的最新事实：\n" + "\n".join(facts))
    return ToolOutcome(ok=True, output="\n\n".join(parts) if parts else "（本事项暂无历史记录）")


async def _tool_screen_observe(args: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
    if not ctx.allow_desktop or ctx.desktop_hooks is None:
        return ToolOutcome(ok=False, output="当前任务未开放桌面观察权限。", error="desktop_disabled", evidence_state=EvidenceState.DENIED)
    if ctx.tool_gate.is_run_revoked(ctx.run_id):
        return ToolOutcome(ok=False, output="任务已停止，拒绝观察。", error="run_revoked", evidence_state=EvidenceState.NOT_EXECUTED)
    if ctx.desktop_hooks.frame_hold_reason is not None:
        hold = ctx.desktop_hooks.frame_hold_reason()
        if hold:
            return ToolOutcome(ok=False, output=f"屏幕处于隐私保护暂停状态（{hold}）。", error=f"frame_held:{hold}", evidence_state=EvidenceState.NOT_EXECUTED)

    include_ax = bool(args.get("include_ax", True))
    include_image = bool(args.get("include_image", True))
    obs = await ctx.desktop_hooks.observe(include_ax, include_image)
    if not obs.ok:
        return ToolOutcome(ok=False, output=f"无法获取屏幕画面：{obs.error or 'screen_unavailable'}", error=obs.error or "screen_unavailable")

    token = ctx.coordinator.issue_observation(
        task_id=ctx.task.task_id,
        run_id=ctx.run_id,
        target_id=ctx.task.target_id or "screen:main",
        window_identity=obs.window_identity,
        frame_seq=obs.frame_seq,
    )
    ctx.observations[token.observation_id] = obs
    if len(ctx.observations) > 8:
        oldest = next(iter(ctx.observations))
        ctx.observations.pop(oldest, None)

    lines = [
        f"observation_id={token.observation_id}",
        f"window={obs.frontmost_app or obs.window_identity or 'unknown'} | title={obs.window_title or '-'} | size={obs.width}x{obs.height} | frame_seq={obs.frame_seq}",
    ]
    if obs.ax_summary:
        lines.append(obs.ax_summary)
    images: tuple[Frame, ...] = ()
    if include_image and obs.jpeg_bytes:
        images = (
            Frame(
                jpeg=obs.jpeg_bytes,
                width=max(1, int(obs.width)),
                height=max(1, int(obs.height)),
                seq=int(obs.frame_seq),
                t=float(obs.frame_ts or 0.0),
            ),
        )
    return ToolOutcome(ok=True, output="\n".join(lines), images=images, is_desktop_action=True)


async def _tool_desktop_act(args: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
    if not ctx.allow_desktop or ctx.desktop_hooks is None:
        return ToolOutcome(ok=False, output="当前任务未开放桌面操作权限。", error="desktop_disabled", evidence_state=EvidenceState.DENIED)
    obs_id = str(args.get("observation_id") or "").strip()
    dsl_line = str(args.get("dsl_line") or "").strip()
    action_key = str(args.get("action_key") or "").strip() or f"act:{hash(dsl_line) & 0xFFFFFFFF:x}"
    idempotent = bool(args.get("idempotent", False))
    if not obs_id or not dsl_line:
        return ToolOutcome(ok=False, output="必须提供 observation_id 和 dsl_line。", error="missing_args")

    obs = ctx.observations.get(obs_id)
    if obs is None:
        return ToolOutcome(ok=False, output="无效或已过期的 observation_id，请先调用 screen_observe。", error="unknown_observation", evidence_state=EvidenceState.NOT_EXECUTED)

    parsed = parse_dsl_line(dsl_line)
    if parsed is None:
        return ToolOutcome(ok=False, output=f"无法解析桌面指令：{dsl_line}", error="bad_command", evidence_state=EvidenceState.NOT_EXECUTED)

    translate_fn = ctx.desktop_hooks.translate_dsl or (
        lambda c, w, h, p: translate_desktop_dsl_to_wire(c, w, h, platform=p)
    )
    wire_line = translate_fn(parsed, obs.width, obs.height, obs.platform)
    if not wire_line:
        return ToolOutcome(ok=False, output=f"不允许或无效的桌面动作：{dsl_line}", error="disallowed_dsl_verb", evidence_state=EvidenceState.DENIED)

    cur_win = (
        ctx.desktop_hooks.current_window_identity()
        if ctx.desktop_hooks.current_window_identity is not None
        else obs.window_identity
    )

    async def _exec(wire: str) -> tuple[bool, str]:
        res = await ctx.desktop_hooks.execute(parsed, wire, obs)
        return bool(res.ok), str(res.receipt or res.error or ("ok" if res.ok else "failed"))

    state, receipt = await ctx.tool_gate.execute_desktop_action(
        task_id=ctx.task.task_id,
        run_id=ctx.run_id,
        observation_id=obs_id,
        action_key=action_key,
        dsl_line=wire_line,
        target_id=ctx.task.target_id or "screen:main",
        current_window_identity=cur_win,
        idempotent=idempotent,
        executor=_exec,
        confirm_override=ctx.desktop_hooks.confirm,
        consume_on_mutation=True,
    )
    ctx.desktop_used = True
    if state == EvidenceState.DENIED:
        ctx.denied_in_turn = True
    ok = state in (EvidenceState.VERIFIED, EvidenceState.DISPATCHED)
    return ToolOutcome(
        ok=ok,
        output=f"desktop_act [{state.value}/{state.label_zh()}]: {receipt}",
        error="" if ok else receipt,
        evidence_state=state,
        is_desktop_action=True,
    )


class ToolRegistry:
    """Extensible tool registry with stable ordering for Prefix Cache preservation."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolDefinition] = {}

    def register(self, definition: ToolDefinition) -> None:
        self._tools[definition.spec.name] = definition

    def get(self, name: str) -> ToolDefinition | None:
        return self._tools.get(name)

    def specs(self, *, allow_desktop: bool = False) -> tuple[ToolSpec, ...]:
        return tuple(
            d.spec
            for d in self._tools.values()
            if (allow_desktop or not d.requires_desktop)
        )

    async def execute(self, call: ToolCall, ctx: ToolContext) -> ToolOutcome:
        if call.parse_error:
            return ToolOutcome(
                ok=False,
                output=f"工具参数 JSON 解析失败（{call.parse_error}），请修正参数格式后重试。",
                error="invalid_arguments",
            )
        defn = self._tools.get(call.name)
        if defn is None:
            return ToolOutcome(ok=False, output=f"未知工具：{call.name}", error="unknown_tool")
        if defn.requires_desktop and not ctx.allow_desktop:
            return ToolOutcome(
                ok=False,
                output="当前任务未开放桌面工具权限。",
                error="desktop_disabled",
                evidence_state=EvidenceState.DENIED,
            )
        try:
            return await defn.handler(call.arguments, ctx)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log.debug("native_tool_exec_err tool=%s err=%s", call.name, type(exc).__name__)
            return ToolOutcome(ok=False, output=f"工具执行异常：{type(exc).__name__}", error="tool_exception")


def build_default_tool_registry(
    *,
    web_search_fn: Callable[..., Awaitable[Any]] | None = None,
) -> ToolRegistry:
    """Build the canonical model-agnostic slow-brain tool suite."""
    reg = ToolRegistry()
    reg.register(
        ToolDefinition(
            spec=ToolSpec(
                name="workspace_list",
                description="列出当前任务工作区内的文件与子目录。",
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "相对路径，默认 '.'"},
                        "max_depth": {"type": "integer", "description": "遍历深度 1-5，默认 2"},
                    },
                },
            ),
            handler=_tool_workspace_list,
            category="workspace",
        )
    )
    reg.register(
        ToolDefinition(
            spec=ToolSpec(
                name="workspace_read",
                description="按行读取工作区内的文本文件（支持查阅已落盘的大输出）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "start_line": {"type": "integer"},
                        "end_line": {"type": "integer"},
                    },
                    "required": ["path"],
                },
            ),
            handler=_tool_workspace_read,
            category="workspace",
        )
    )
    reg.register(
        ToolDefinition(
            spec=ToolSpec(
                name="workspace_write",
                description="在工作区内原子写入或新建文件。",
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "content": {"type": "string"},
                    },
                    "required": ["path", "content"],
                },
            ),
            handler=_tool_workspace_write,
            category="workspace",
        )
    )
    reg.register(
        ToolDefinition(
            spec=ToolSpec(
                name="workspace_edit",
                description="在工作区文件中精确替换指定片段（old_text -> new_text）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "old_text": {"type": "string"},
                        "new_text": {"type": "string"},
                        "replace_all": {"type": "boolean"},
                    },
                    "required": ["path", "old_text", "new_text"],
                },
            ),
            handler=_tool_workspace_edit,
            category="workspace",
        )
    )
    reg.register(
        ToolDefinition(
            spec=ToolSpec(
                name="workspace_search",
                description="在工作区文本文件中搜索关键字或正则。",
                parameters={
                    "type": "object",
                    "properties": {
                        "pattern": {"type": "string"},
                        "path": {"type": "string"},
                        "max_hits": {"type": "integer"},
                    },
                    "required": ["pattern"],
                },
            ),
            handler=_tool_workspace_search,
            category="workspace",
        )
    )
    reg.register(
        ToolDefinition(
            spec=ToolSpec(
                name="shell_exec",
                description="在任务工作区目录下执行受控命令或脚本（自动独立进程组、超时保护与密钥脱敏）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "command": {"type": "string"},
                        "timeout_s": {"type": "number"},
                    },
                    "required": ["command"],
                },
            ),
            handler=_tool_shell_exec,
            category="shell",
        )
    )
    reg.register(
        ToolDefinition(
            spec=ToolSpec(
                name="artifact_register",
                description="校验成品文件非空与文件头合法并计算 SHA-256 登记为版本化产出物。",
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "title": {"type": "string"},
                        "summary": {"type": "string"},
                        "artifact_type": {"type": "string"},
                        "artifact_id": {"type": "string"},
                        "derived_from": {"type": "string"},
                    },
                    "required": ["path"],
                },
            ),
            handler=_tool_artifact_register,
            category="artifact",
        )
    )
    reg.register(
        ToolDefinition(
            spec=ToolSpec(
                name="skill_load",
                description="按需加载指定专业技能（如 ppt-deck、video-edit）的工艺规范、模板与自检清单。",
                parameters={
                    "type": "object",
                    "properties": {
                        "skill_id": {"type": "string"},
                    },
                    "required": ["skill_id"],
                },
            ),
            handler=_tool_skill_load,
            category="skill",
        )
    )
    reg.register(
        ToolDefinition(
            spec=ToolSpec(
                name="web_search",
                description="联网检索最新公开事实、行业数据或冷门领域参考方法论。",
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "freshness": {"type": "string", "enum": ["oneDay", "oneWeek", "oneMonth", "oneYear", "noLimit"]},
                        "count": {"type": "integer"},
                    },
                    "required": ["query"],
                },
            ),
            handler=lambda a, c: _tool_web_search(a, c, search_fn=web_search_fn),
            category="search",
        )
    )
    reg.register(
        ToolDefinition(
            spec=ToolSpec(
                name="report_progress",
                description="向用户发送一句简短平实的中文阶段进度（不暴露技术细节）。",
                parameters={
                    "type": "object",
                    "properties": {"message": {"type": "string"}},
                    "required": ["message"],
                },
            ),
            handler=_tool_report_progress,
            category="collab",
        )
    )
    reg.register(
        ToolDefinition(
            spec=ToolSpec(
                name="ask_user",
                description="需求缺失、对象歧义或需用户拍板时挂起当前任务并向用户提问。",
                parameters={
                    "type": "object",
                    "properties": {
                        "question": {"type": "string"},
                        "options": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["question"],
                },
            ),
            handler=_tool_ask_user,
            category="collab",
        )
    )
    reg.register(
        ToolDefinition(
            spec=ToolSpec(
                name="matter_memory_read",
                description="读取当前事项的历史背景、生效规则、产出物或个人画像（严守跨客户隔离）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "section": {"type": "string", "enum": ["all", "summary", "rules", "artifacts", "events", "profile"]},
                    },
                },
            ),
            handler=_tool_matter_memory_read,
            category="memory",
        )
    )
    reg.register(
        ToolDefinition(
            spec=ToolSpec(
                name="screen_observe",
                description="观察当前共享屏幕并获取脱敏控件摘要与一次性 observation_id（执行桌面操作前必先调用）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "include_ax": {"type": "boolean"},
                        "include_image": {"type": "boolean"},
                    },
                },
            ),
            handler=_tool_screen_observe,
            requires_desktop=True,
            category="desktop",
        )
    )
    reg.register(
        ToolDefinition(
            spec=ToolSpec(
                name="desktop_act",
                description="基于新鲜 observation_id 执行一条 0-1000 坐标桌面 DSL 指令（经安全门禁与写锁保护）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "observation_id": {"type": "string"},
                        "dsl_line": {"type": "string"},
                        "action_key": {"type": "string"},
                        "idempotent": {"type": "boolean"},
                    },
                    "required": ["observation_id", "dsl_line", "action_key"],
                },
            ),
            handler=_tool_desktop_act,
            requires_desktop=True,
            category="desktop",
        )
    )
    return reg
