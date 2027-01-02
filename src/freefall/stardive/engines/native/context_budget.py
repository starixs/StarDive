"""Context hygiene for StarDive's native slow brain: prefix freezing, 4KB spill-to-disk, micro-compaction."""

from __future__ import annotations

import os
import re
from pathlib import Path

from freefall.providers.tool_stream import AgentMessage

SCRATCH_DIR_NAME = ".stardive_scratch"
DEFAULT_SPILL_THRESHOLD_CHARS = 4096
DEFAULT_HEAD_CHARS = 1600
DEFAULT_TAIL_CHARS = 800
DEFAULT_CONTEXT_BUDGET_CHARS = 48_000
DEFAULT_KEEP_RECENT_TURNS = 4
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _safe_filename(raw: str) -> str:
    cleaned = _SAFE_FILENAME_RE.sub("_", (raw or "").strip())
    return cleaned[:64] or "tool_output"


def spill_large_output(
    text: str,
    *,
    workdir: Path,
    call_id: str,
    tool_name: str,
    threshold_chars: int = DEFAULT_SPILL_THRESHOLD_CHARS,
    head_chars: int = DEFAULT_HEAD_CHARS,
    tail_chars: int = DEFAULT_TAIL_CHARS,
) -> tuple[str, Path | None]:
    """Spill tool output exceeding `threshold_chars` into a 0600 file under `workdir/.stardive_scratch/`."""
    raw = text or ""
    if len(raw) <= threshold_chars:
        return raw, None

    scratch_dir = workdir / SCRATCH_DIR_NAME
    scratch_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(scratch_dir, 0o700)
    except OSError:
        pass

    fname = f"{_safe_filename(tool_name)}_{_safe_filename(call_id)}.txt"
    out_path = scratch_dir / fname
    tmp_path = scratch_dir / f".{fname}.tmp"
    tmp_path.write_text(raw, encoding="utf-8")
    try:
        os.chmod(tmp_path, 0o600)
    except OSError:
        pass
    os.replace(tmp_path, out_path)
    try:
        os.chmod(out_path, 0o600)
    except OSError:
        pass

    rel_display = f"{SCRATCH_DIR_NAME}/{fname}"
    head = raw[:head_chars]
    tail = raw[-tail_chars:] if tail_chars > 0 else ""
    summary = (
        f"{head}\n\n"
        f"... [输出过长已自动落盘，共 {len(raw)} 字符，完整内容见 {rel_display}，可用 workspace_read 分行查阅] ...\n\n"
        f"{tail}"
    )
    return summary, out_path


def estimate_messages_chars(messages: list[AgentMessage]) -> int:
    total = 0
    for msg in messages:
        total += len(msg.content or "")
        for call in msg.tool_calls:
            total += len(call.name) + len(call.arguments_json or "")
    return total


def compact_messages_if_needed(
    messages: list[AgentMessage],
    *,
    budget_chars: int = DEFAULT_CONTEXT_BUDGET_CHARS,
    keep_recent_turns: int = DEFAULT_KEEP_RECENT_TURNS,
    min_fold_chars: int = 400,
) -> tuple[list[AgentMessage], int]:
    """Deterministically fold verbose older tool outputs while keeping prefix and assistant/tool pairs intact.

    Invariants:
    - `messages[0]` (frozen system prompt) and `messages[1]` (initial task brief) are NEVER mutated.
    - The most recent `keep_recent_turns` assistant/tool turns stay verbatim.
    - Every `assistant(tool_calls)` retains its matching `tool` responses (folded to 1-line digest, never dropped).
    """
    if len(messages) <= 3 or estimate_messages_chars(messages) <= budget_chars:
        return list(messages), 0

    # Identify boundary indices of recent turns (counted backwards by assistant messages).
    assistant_indices = [i for i, m in enumerate(messages) if i >= 2 and m.role == "assistant"]
    if len(assistant_indices) <= keep_recent_turns:
        return list(messages), 0
    protected_from = assistant_indices[-keep_recent_turns]

    out = list(messages)
    folded_count = 0
    scratch_path_re = re.compile(r"完整内容见\s+([^\s，,]+)")

    for idx in range(2, protected_from):
        msg = out[idx]
        if msg.role != "tool" or len(msg.content) <= min_fold_chars:
            continue
        match = scratch_path_re.search(msg.content)
        scratch_ref = match.group(1) if match else "none"
        first_line = (msg.content.splitlines()[0] if msg.content else "").strip()[:120]
        folded_text = (
            f"[已折叠工具输出 tool={msg.tool_name or 'tool'} "
            f"orig_chars={len(msg.content)} scratch={scratch_ref}] {first_line}"
        )
        out[idx] = AgentMessage(
            role="tool",
            content=folded_text,
            tool_call_id=msg.tool_call_id,
            tool_name=msg.tool_name,
        )
        folded_count += 1
        if estimate_messages_chars(out) <= budget_chars:
            break

    return out, folded_count
