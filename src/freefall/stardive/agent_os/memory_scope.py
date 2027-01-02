"""Matter binding, structured rule resolution, A/B/C manual-edit boundaries, and DeepSeek async consolidation."""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from freefall.stardive.agent_os.models import (
    MatterBindingResult,
    MatterRecord,
    MemoryRule,
    RuleScope,
    RuleStatus,
)
from freefall.stardive.agent_os.store import AgentOSStore, _is_unsafe_memory_text

_log = logging.getLogger(__name__)

# Signals that a user utterance explicitly starts or switches to another client/project.
_NEW_SCOPE_CUE_RE = re.compile(
    r"(?:帮|给|换到|切到|切换到|新建|另外|再帮|再给|针对)([^\s，。,.；;：:]{1,16}?(?:客户|公司|项目|团队|品牌|版本))",
    re.I,
)
_GLOBAL_PREF_CUE_RE = re.compile(r"(?:所有项目|全局|以后一律|无论哪个|平时习惯|称呼我|叫我)", re.I)
_EXPLICIT_RULE_CUE_RE = re.compile(
    r"(?:以后|记住|统一|默认|一律|不要再|别再|禁止按提示|禁止|不准|"
    r"不要点提示|别点提示|不要按|别按|不要点|别点|不要用|别用|"
    r"只选|只要|必须|称呼我|叫我|不要放|别放)",
    re.I,
)
_EPHEMERAL_CONSTRAINT_CUE_RE = re.compile(
    r"(?:不要点提示|别点提示|禁止按提示|不要按|别按|不要点|别点|不要用|别用|"
    r"禁止|不准|只选|只要|不要再|别再|不要放|别放|不要发|别发|先别发)",
    re.I,
)
_CLAUSE_SPLIT_RE = re.compile(r"[，,。；;！!？?\n]+")
_STRIP_CLAUSE_CHARS = " \t\r\n，,。；;！!？?\"'“”‘’"
_VALID_SHORT_CONSTRAINTS = frozenset({"别发", "别点", "别按"})


def extract_ephemeral_session_constraint(text: str) -> str | None:
    """Extract a short session-local constraint from an unbound user utterance without DB writes.

    Examples:
    - "不要按提示" -> "不要按提示"
    - "帮我查明天机票，只选上午出发" -> "只选上午出发"
    - "玩扫雷的时候禁止按提示" -> "禁止按提示"

    Returns `None` for non-constraints, global long-term preference cues, secrets, or injections.
    """
    cleaned = (text or "").strip()
    if cleaned.lower().startswith("user said:"):
        cleaned = cleaned[10:].strip()
    if not cleaned or len(cleaned) > 240:
        return None
    if _GLOBAL_PREF_CUE_RE.search(cleaned) or _is_unsafe_memory_text(cleaned):
        return None
    if not _EPHEMERAL_CONSTRAINT_CUE_RE.search(cleaned):
        return None

    extracted: list[str] = []
    seen: set[str] = set()
    for raw_clause in _CLAUSE_SPLIT_RE.split(cleaned):
        clause = raw_clause.strip(_STRIP_CLAUSE_CHARS)
        if not clause:
            continue
        match = _EPHEMERAL_CONSTRAINT_CUE_RE.search(clause)
        if match is None:
            continue
        candidate = clause[match.start() :].strip(_STRIP_CLAUSE_CHARS)
        if len(candidate) < 3 and candidate not in _VALID_SHORT_CONSTRAINTS:
            continue
        if _is_unsafe_memory_text(candidate):
            return None
        key = candidate.casefold()
        if key not in seen:
            seen.add(key)
            extracted.append(candidate)
    if not extracted:
        return None
    return "；".join(extracted)[:120]


def _match_condition(condition: str, query_text: str) -> tuple[bool, int]:
    """Return `(matched, specificity)` for a rule condition against the current turn text."""
    cond = (condition or "").strip()
    if not cond:
        return True, 0
    q = (query_text or "").strip().lower()
    if not q:
        return False, 0
    cond_l = cond.lower()
    if cond_l in q:
        return True, len(cond_l) + 10
    # Support short CJK/alphanumeric stems (e.g. "春节版本" matches "春节版" or "春节")
    stems = [tok for tok in re.split(r"[\s,/|、，]+", cond_l) if len(tok) >= 2]
    matched_len = 0
    for stem in stems:
        core = re.sub(r"(?:版本|版|场景|项目|客户|风格)$", "", stem)
        if stem in q:
            matched_len += len(stem)
        elif len(core) >= 2 and core in q:
            matched_len += len(core)
    if matched_len > 0:
        return True, matched_len
    return False, 0


class MemoryScopeManager:
    """Deterministic matter binding and structured rule manager."""

    def __init__(self, store: AgentOSStore) -> None:
        self.store = store

    def resolve_matter_binding(
        self,
        utterance: str,
        *,
        explicit_matter_id: str | None = None,
        document_identity: str | None = None,
        reply_matter_id: str | None = None,
        current_matter_id: str | None = None,
        active_task_matter_ids: Sequence[str] = (),
    ) -> MatterBindingResult:
        """Bind a user turn to a matter using deterministic precedence; stay unbound on ambiguity."""
        # Priority 1a: Explicit matter ID
        if explicit_matter_id:
            matter = self.store.get_matter(explicit_matter_id)
            if matter is not None:
                return MatterBindingResult(matter_id=matter.matter_id, confidence="explicit")

        matters = self.store.list_matters(status="active")
        text_l = (utterance or "").strip().lower()

        # Priority 1b: Explicit matter title or alias mention in utterance
        explicit_hits: list[MatterRecord] = []
        if text_l:
            for m in matters:
                tokens = [m.title, *m.aliases]
                if any(tok and tok.strip().lower() in text_l for tok in tokens):
                    explicit_hits.append(m)
        if len(explicit_hits) == 1:
            return MatterBindingResult(matter_id=explicit_hits[0].matter_id, confidence="explicit")
        if len(explicit_hits) > 1:
            names = "、".join(m.title for m in explicit_hits[:4])
            return MatterBindingResult(
                matter_id=None,
                confidence="ambiguous",
                candidates=tuple(m.matter_id for m in explicit_hits),
                needs_clarification=True,
                clarification_prompt=f"这句话同时提到多个事项（{names}），请问是针对哪一个？",
            )

        # Priority 2: Unique authorized document identity
        doc_clean = (document_identity or "").strip()
        if doc_clean:
            doc_hits = [m for m in matters if doc_clean in m.document_ids]
            if len(doc_hits) == 1:
                return MatterBindingResult(matter_id=doc_hits[0].matter_id, confidence="document")
            if len(doc_hits) > 1:
                names = "、".join(m.title for m in doc_hits[:4])
                return MatterBindingResult(
                    matter_id=None,
                    confidence="ambiguous",
                    candidates=tuple(m.matter_id for m in doc_hits),
                    needs_clarification=True,
                    clarification_prompt=f"当前文档关联了多个事项（{names}），请问要归到哪一个？",
                )

        # Priority 3: Explicit reply to a task / approval / artifact with a known matter
        if reply_matter_id:
            matter = self.store.get_matter(reply_matter_id)
            if matter is not None:
                return MatterBindingResult(matter_id=matter.matter_id, confidence="reply_ref")

        # Detect explicit switch to an unknown client/project -> do NOT leak current matter!
        switch_match = _NEW_SCOPE_CUE_RE.search(utterance or "")
        if switch_match is not None:
            mentioned = switch_match.group(1).strip()
            if current_matter_id:
                cur = self.store.get_matter(current_matter_id)
                cur_tokens = [cur.title, *cur.aliases] if cur else []
                if not any(tok and (tok.lower() in mentioned.lower() or mentioned.lower() in tok.lower()) for tok in cur_tokens):
                    return MatterBindingResult(
                        matter_id=None,
                        confidence="unbound",
                        candidates=(),
                        needs_clarification=False,
                        clarification_prompt="",
                    )

        # Priority 4: Single unambiguous continuity candidate
        unique_active = tuple(dict.fromkeys([m for m in active_task_matter_ids if m]))
        if len(unique_active) > 1 and not current_matter_id:
            titles = [
                m.title for mid in unique_active[:4] if (m := self.store.get_matter(mid)) is not None
            ]
            return MatterBindingResult(
                matter_id=None,
                confidence="ambiguous",
                candidates=unique_active,
                needs_clarification=True,
                clarification_prompt=f"当前同时有多个活跃事项（{'、'.join(titles)}），请问这句话针对哪一个？",
            )
        if current_matter_id and self.store.get_matter(current_matter_id) is not None:
            return MatterBindingResult(matter_id=current_matter_id, confidence="continuity")
        if len(unique_active) == 1 and self.store.get_matter(unique_active[0]) is not None:
            return MatterBindingResult(matter_id=unique_active[0], confidence="continuity")

        return MatterBindingResult(matter_id=None, confidence="unbound")

    def resolve_effective_rules(
        self,
        *,
        matter_id: str | None,
        task_id: str | None = None,
        query_text: str = "",
        include_global: bool = True,
        current_only: bool = False,
        can_continue: Callable[[], bool] | None = None,
    ) -> list[MemoryRule]:
        """Return only currently active, applicable rules in deterministic precedence order.

        For the same `rule_key`, a more specific condition (e.g. '春节版本') overrides an
        unconditional rule ('普通品牌版本' or ''), and task rules override matter rules, which
        override global preferences.
        """
        if matter_id and not current_only:
            # Respect manual user edits to the matter's readable rules.md file.
            self.store.import_edited_matter_rules(matter_id, can_continue=can_continue)

        candidates: list[tuple[int, int, float, MemoryRule]] = []
        scopes: list[tuple[int, RuleScope, str]] = []
        if include_global:
            scopes.append((1, RuleScope.GLOBAL, "global"))
        if matter_id:
            scopes.append((2, RuleScope.MATTER, matter_id))
        if task_id:
            scopes.append((3, RuleScope.TASK, task_id))

        now = time.time()
        for scope_rank, skind, sid in scopes:
            if can_continue is not None and not can_continue():
                return []
            for rule in self.store.list_rules(
                scope_kind=skind, scope_id=sid, active_only=True, now=now, current_only=current_only
            ):
                matched, specificity = _match_condition(rule.condition, query_text)
                if not matched:
                    continue
                candidates.append((scope_rank, specificity, rule.updated_at, rule))

        # Keep the single winning rule per `rule_key` (highest scope_rank -> highest specificity -> newest).
        winners: dict[str, tuple[int, int, float, MemoryRule]] = {}
        for item in candidates:
            _, _, _, rule = item
            prev = winners.get(rule.rule_key)
            if prev is None or item[:3] >= prev[:3]:
                winners[rule.rule_key] = item

        ordered = sorted(winners.values(), key=lambda x: (-x[0], -x[1], x[3].rule_key))
        return [item[3] for item in ordered]

    def record_explicit_user_rule(
        self,
        *,
        matter_id: str | None,
        task_id: str | None = None,
        rule_key: str,
        value: str,
        condition: str = "",
        source_event_id: str = "",
        explicit_global: bool = False,
        expires_at: float | None = None,
        expected_privacy_epoch: int | None = None,
    ) -> MemoryRule | None:
        """Evidence Grade C: only explicit user statements or user Markdown edits become rules.

        Client/matter corrections never auto-promote to global scope unless explicitly global.
        """
        if explicit_global or (matter_id is None and _GLOBAL_PREF_CUE_RE.search(value)):
            scope_kind = RuleScope.GLOBAL
            scope_id = "global"
        elif matter_id is not None:
            scope_kind = RuleScope.MATTER
            scope_id = matter_id
        elif task_id is not None:
            scope_kind = RuleScope.TASK
            scope_id = task_id
        else:
            # Unbound turn without explicit global cue: do NOT pollute global preferences.
            return None
        return self.store.upsert_rule(
            scope_kind=scope_kind,
            scope_id=scope_id,
            rule_key=rule_key,
            value=value,
            condition=condition,
            status=RuleStatus.ACTIVE,
            source_event_id=source_event_id,
            source_kind="user_spoken",
            expires_at=expires_at,
            expected_privacy_epoch=expected_privacy_epoch,
        )

    def maybe_capture_explicit_rule(
        self,
        utterance: str,
        *,
        matter_id: str | None,
        task_id: str | None = None,
        source_event_id: str = "",
        expected_privacy_epoch: int | None = None,
    ) -> MemoryRule | None:
        """Capture Grade C explicit user rules from live speech/text without inferring implicit habits."""
        text = (utterance or "").strip()
        if not text or len(text) > 220 or not _EXPLICIT_RULE_CUE_RE.search(text):
            return None
        rule_key = "preference"
        if any(k in text for k in ("称呼我", "叫我")):
            rule_key = "address_style"
        elif any(k in text for k in ("价格", "报价", "金额", "费用")):
            rule_key = "pricing_policy"
        elif any(k in text for k in ("格式", "模板", "字体", "排版", "中文", "英文", "PDF", "pdf")):
            rule_key = "output_style"
        return self.record_explicit_user_rule(
            matter_id=matter_id,
            task_id=task_id,
            rule_key=rule_key,
            value=text,
            source_event_id=source_event_id,
            expected_privacy_epoch=expected_privacy_epoch,
        )

    def record_verified_file_diff(
        self,
        *,
        conversation_id: str,
        matter_id: str | None,
        task_id: str | None,
        artifact_ref_before: str,
        artifact_ref_after: str,
        diff_summary: str,
        expected_privacy_epoch: int | None = None,
    ) -> bool:
        """Evidence Grade A: verifiable file/API version diff enters factual history, not auto-rules."""
        if not diff_summary.strip():
            return False
        ev = self.store.append_event(
            conversation_id=conversation_id,
            matter_id=matter_id,
            task_id=task_id,
            kind="verified_edit_diff",
            source="file_diff",
            payload={
                "before_ref": artifact_ref_before,
                "after_ref": artifact_ref_after,
                "summary": diff_summary.strip(),
            },
            expected_privacy_epoch=expected_privacy_epoch,
        )
        return ev is not None

    def record_visual_drift_notice(
        self,
        *,
        conversation_id: str,
        matter_id: str | None,
        task_id: str | None,
        note: str,
        expected_privacy_epoch: int | None = None,
    ) -> bool:
        """Evidence Grade B: UI/AX visual change only warns active task to re-observe (never writes rules)."""
        ev = self.store.append_event(
            conversation_id=conversation_id,
            matter_id=matter_id,
            task_id=task_id,
            kind="visual_drift_notice",
            source="ui_observer",
            payload={"note": note.strip(), "requires_reobserve": True},
            expected_privacy_epoch=expected_privacy_epoch,
        )
        return ev is not None


_LOCAL_DIGEST = "本地事件摘录（按时间顺序）：\n"


def summary_excerpt(summary: str, limit: int) -> str:
    """Keep the first constraint and newest revisions in a long chronological local digest."""
    gap = "\n…\n"
    budget = limit - len(_LOCAL_DIGEST) - len(gap)
    if budget <= 0 or len(summary) <= limit or not summary.startswith(_LOCAL_DIGEST):
        return summary[: max(0, limit)]
    body = summary.removeprefix(_LOCAL_DIGEST).replace(gap, "\n")
    head = body.partition("\n")[0][: budget // 3]
    tail = body[-(budget - len(head)) :]
    if "\n" in tail:
        tail = tail.partition("\n")[2]
    return _LOCAL_DIGEST + head + gap + tail


class DeepSeekMemoryConsolidator:
    """Async DeepSeek sidecar that summarizes matter history with `covered_seq` + `privacy_epoch` fencing.

    Even if DeepSeek is offline or slow, live turns stay 100% consistent via immediate events.
    """

    def __init__(
        self,
        store: AgentOSStore,
        *,
        summarize_fn: Callable[[str, str, list[dict[str, Any]]], Awaitable[str] | str] | None = None,
        model_spec: str = "deepseek:deepseek-chat",
        allow_provider: Callable[[], bool] | None = None,
    ) -> None:
        self.store = store
        self._summarize_fn = summarize_fn
        self.model_spec = model_spec
        self._allow_provider = allow_provider

    async def consolidate_matter(self, matter_id: str, *, can_continue: Callable[[], bool] | None = None) -> bool:
        """Incrementally summarize events after `summary_covered_seq` with privacy_epoch fencing."""
        snapshot_epoch = self.store.context_epoch()
        if not snapshot_epoch:
            return False
        matter = self.store.get_matter(matter_id)
        if matter is None or matter.status != "active":
            return False

        # Only a local digest may look past an empty page. Never send later pages
        # to the provider, and never move the persisted cursor without a new summary.
        local_only = self._summarize_fn is None and self._allow_provider is not None and not self._allow_provider()
        through_seq = self.store.latest_seq(matter_id=matter_id)
        cursor = matter.summary_covered_seq
        while cursor < through_seq:
            if (can_continue is not None and not can_continue()) or self.store.context_epoch() != snapshot_epoch:
                return False
            try:
                events = self.store.list_events(
                    matter_id=matter_id,
                    after_seq=cursor,
                    through_seq=through_seq,
                    kinds=("fact_update", "verified_edit_diff", "artifact_registered") if local_only else (),
                    limit=200,
                    strict=True,
                )
            except ValueError:
                return False
            if not events:
                return False
            cursor = events[-1].seq
            compact_events = [
                {"seq": e.seq, "kind": e.kind, "source": e.source, "payload": e.payload}
                for e in events
                if e.payload and e.kind != "action_evidence"
            ]
            if local_only:
                new_summary = self._offline_digest(matter.summary_md, compact_events)
            elif not compact_events:
                local_only = True
                continue
            elif self._summarize_fn is not None:
                res = self._summarize_fn(matter.title, matter.summary_md, compact_events)
                new_summary = await res if inspect.isawaitable(res) else str(res)
            else:
                new_summary = await self._summarize_with_deepseek(matter.title, matter.summary_md, compact_events)

            summary = (new_summary or "").strip()
            if not summary or summary == matter.summary_md.strip():
                if self._summarize_fn is not None:
                    return False
                local_only = True
                continue
            if can_continue is not None and not can_continue():
                return False
            return self.store.update_matter_summary(
                matter_id,
                summary,
                covered_seq=cursor,
                expected_privacy_epoch=snapshot_epoch,
                expected_covered_seq=matter.summary_covered_seq,
            )
        return False

    async def _summarize_with_deepseek(
        self,
        matter_title: str,
        existing_summary: str,
        events: list[dict[str, Any]],
    ) -> str:
        """Call DeepSeek via StarDive's provider layer when configured; fail safely to local digest."""
        try:
            from freefall.config import load_config
            from freefall.providers import get_provider
            from freefall.providers.base import Message

            cfg = load_config()
            provider = get_provider(self.model_spec, cfg)
            if not getattr(provider, "key_missing", True) and callable(getattr(provider, "stream", None)):
                prompt = (
                    "你是 StarDive 记忆整理助手。请把已有摘要和新增事实事件合并为简洁、客观的 Markdown 背景摘要。"
                    "只保留明确事实、数字、决策、产出物版本与已验证修改；绝不记录密码/验证码/密钥，绝不编造。"
                )
                body = (
                    f"事项：{matter_title}\n"
                    f"已有摘要：\n{existing_summary or '（无）'}\n\n"
                    f"新增事件：\n{events}"
                )
                chunks: list[str] = []
                async with asyncio.timeout(25.0):
                    async for delta in provider.stream(
                        [Message("system", prompt), Message("user", body)],
                        max_tokens=900,
                    ):
                        if isinstance(delta, str):
                            chunks.append(delta)
                text = "".join(chunks).strip()
                if text:
                    return text
        except Exception as exc:
            _log.debug("deepseek_consolidate_fallback err=%s", type(exc).__name__)

        return self._offline_digest(existing_summary, events)

    @staticmethod
    def _offline_digest(existing_summary: str, events: list[dict[str, Any]]) -> str:
        lines: list[str] = []
        for ev in events:
            kind = ev["kind"]
            payload = ev["payload"]
            if kind == "fact_update" and str(payload.get("fact") or "").strip():
                lines.append(f"- 事实更新：{payload['fact']}")
            elif kind == "verified_edit_diff" and str(payload.get("summary") or "").strip():
                lines.append(
                    f"- 已验证改动（{payload.get('before_ref', '')}→{payload.get('after_ref', '')}）：{payload['summary']}"
                )
            elif kind == "artifact_registered" and str(payload.get("ref") or "").strip():
                lines.append(f"- 产出物 `{payload['ref']}`：{payload.get('title', '')}")
        if not lines:
            return ""
        lines = existing_summary.strip().removeprefix(_LOCAL_DIGEST).splitlines() + lines
        if len(lines) > 40:
            lines = [lines[0], "…", *lines[-38:]]
        digest = "\n".join(lines).strip()
        return summary_excerpt(_LOCAL_DIGEST + digest, 8000) if len(digest) > 800 else digest


class AgentOSConsolidationScheduler:
    """Quiet background scheduler running 5-minute incremental & daily full DeepSeek consolidations.

    Never runs while desktop execution is busy or when memory is disabled, and always respects
    `privacy_epoch` fencing inside `DeepSeekMemoryConsolidator`.
    """

    def __init__(
        self,
        consolidator: DeepSeekMemoryConsolidator,
        *,
        is_idle: Callable[[], bool] | None = None,
        is_enabled: Callable[[], bool] | None = None,
        session_generation: Callable[[], str] | None = None,
        idle_interval_s: float = 300.0,
        daily_interval_s: float = 86400.0,
    ) -> None:
        self.consolidator = consolidator
        self._is_idle = is_idle or (lambda: True)
        self._is_enabled = is_enabled or (lambda: True)
        self._session_generation = session_generation or (lambda: "")
        self.idle_interval_s = max(0.05, float(idle_interval_s))
        self.daily_interval_s = max(self.idle_interval_s, float(daily_interval_s))
        self._task: asyncio.Task[None] | None = None
        self._last_daily_at: float = time.monotonic()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def run_once(self, *, force: bool = False) -> int:
        generation = self._session_generation()

        def ready() -> bool:
            return self._is_enabled() and self._is_idle() and self._session_generation() == generation

        if not force and not ready():
            return 0
        updated = 0
        try:
            matters = self.consolidator.store.list_matters(status="active")
        except sqlite3.ProgrammingError:
            self.stop()
            return 0
        for matter in matters:
            if not force and not ready():
                break
            try:
                latest = self.consolidator.store.latest_seq(matter_id=matter.matter_id)
            except sqlite3.ProgrammingError:
                self.stop()
                return updated
            if latest <= matter.summary_covered_seq:
                continue
            try:
                if await self.consolidator.consolidate_matter(matter.matter_id, can_continue=None if force else ready):
                    updated += 1
            except sqlite3.ProgrammingError:
                self.stop()
                return updated
            except Exception as exc:
                _log.debug("agent_os_consolidate_matter_err matter=%s err=%s", matter.matter_id, type(exc).__name__)
        return updated

    def start(self, loop: asyncio.AbstractEventLoop | None = None) -> asyncio.Task[None]:
        if self.running and self._task is not None:
            return self._task
        eff_loop = loop or asyncio.get_running_loop()

        async def _runner() -> None:
            try:
                while True:
                    await asyncio.sleep(self.idle_interval_s)
                    now_m = time.monotonic()
                    daily_due = (now_m - self._last_daily_at) >= self.daily_interval_s
                    await self.run_once(force=False)
                    if not self.running:
                        return
                    if daily_due:
                        self._last_daily_at = now_m
            except asyncio.CancelledError:
                return
            except Exception as exc:
                _log.debug("agent_os_consolidator_stopped err=%s", type(exc).__name__)
                return

        self._task = eff_loop.create_task(_runner(), name="agent-os-consolidator")
        return self._task

    def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
