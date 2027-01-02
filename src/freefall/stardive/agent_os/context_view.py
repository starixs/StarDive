"""Strictly scoped, KV-cache-friendly context view builders for Fast Brain, Longform, and Slow Brain."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from freefall.stardive.agent_os.conversation import ConversationCoordinator
from freefall.stardive.agent_os.memory_scope import summary_excerpt
from freefall.stardive.agent_os.models import ArtifactRecord, EvidenceState, MatterRecord, MemoryRule, TaskRecord


@dataclass(frozen=True)
class _RecentHistory:
    seq: int = 0
    summary: str = ""
    covered_seq: int = 0
    facts: tuple[str, ...] = ()
    exchanges: tuple[dict[str, Any], ...] = ()
    epoch: int = 0
    rules: tuple[MemoryRule, ...] = ()
    tasks: tuple[TaskRecord, ...] = ()
    artifact: ArtifactRecord | None = None
    artifacts: tuple[ArtifactRecord, ...] = ()
    threads: tuple[str, ...] = ()


CODEX_USER_FACING_INSTRUCTIONS: str = (
    "你是 StarDive 的慢脑规划与文档制作引擎，负责复杂任务的规划、文档/演示文稿/表格/代码制作，以及在需要时通过 StarDive 受管桌面通道安全查看并操作桌面。\n"
    "请严格遵守以下交付与沟通规范：\n"
    "1. 使用平实、自然、简洁的中文回复最终用户；最终答复控制在 2–3 句，简明交代完成了几页（或哪几个部分/步骤）以及核心结果即可。\n"
    "2. 严禁暴露技术术语与实现细节：不要提及 PPTX、python-pptx、MCP、observation_id、dsl_line、脚本、沙盒、命令行、终端、代码、Python、依赖库或底层文件路径，统称为「演示文稿 / 幻灯片 / 表格 / 文档 / 桌面操作」。\n"
    "3. 产出文件必须使用有意义的中文或清晰表意的文件名（如 新年贺词.pptx、季度复盘表格.xlsx），禁止使用 output.pptx、test.pptx、demo.pptx 等无意义占位名称。\n"
    "4. 若制作过程中收到用户补充的新要求，请立即融入当前作品继续完成，并在最终说明中体现。\n"
    "5. 若受限于环境依赖确实无法生成真实可打开的演示文稿或文档文件，请明确、诚实地说明原因，并直接提供一份结构清晰的逐页文字大纲，绝不编造成功或输出程序员报错。"
)


def build_codex_user_facing_instructions(*, desktop_mcp_server_name: str | None = None) -> str:
    """Return Codex developer instructions, appending StarDive desktop-bridge rules when wired."""
    if not desktop_mcp_server_name:
        return CODEX_USER_FACING_INSTRUCTIONS
    return (
        f"{CODEX_USER_FACING_INSTRUCTIONS}\n\n"
        f"受管桌面工具（服务器 `{desktop_mcp_server_name}`：observe_screen / act_desktop / report_progress）使用守则：\n"
        "6. 纯本地文件制作（如生成演示文稿、表格、文档）无需触碰桌面；仅当任务确实需要查看屏幕内容或操作桌面应用时才调用桌面工具。\n"
        "7. 每次调用 `act_desktop` 前，必须先调用 `observe_screen` 获取最新的 `observation_id` 与画面；坐标统一采用 0-1000 归一化坐标（左上角 0,0，右下角 1000,1000）；每次变更操作会消耗当前观测令牌，下一步前须重新 `observe_screen`。\n"
        "8. 若 `act_desktop` 返回 `must_stop: true`（如 `denied`、`unknown`、`run_revoked`、`user_takeover_active`），必须立即停止后续桌面操作，绝不重放或绕过结果不明/已拒绝动作。\n"
        "9. 仅在证据为 `verified` 或 `dispatched` 时方可陈述已执行，并区分「已核实生效」与「已派发待核实」；切勿把失败或未执行动作说成已完成。"
    )


@dataclass(frozen=True)
class FastBrainContextView:
    """Append-only incremental tail context for Fast Brain without mutating frozen system prefix."""

    matter_id: str | None
    state_seq: int
    privacy_epoch: int
    effective_rules: tuple[MemoryRule, ...]
    immediate_facts: tuple[str, ...]
    task_deltas: tuple[dict[str, Any], ...]
    recent_exchanges: tuple[dict[str, Any], ...]
    focus_artifact: ArtifactRecord | None
    prompt_tail_block: str


@dataclass(frozen=True)
class LongformContextView:
    """Strictly scoped view for pure-text / summary generation (screen & auto-insert off by default)."""

    matter_id: str | None
    privacy_epoch: int
    allow_screen: bool
    allow_auto_insert: bool
    effective_rules: tuple[MemoryRule, ...]
    immediate_facts: tuple[str, ...]
    referenced_artifact: ArtifactRecord | None
    recent_exchanges: tuple[dict[str, Any], ...]
    context_block: str


@dataclass(frozen=True)
class SlowBrainContextView:
    """Isolated task brief for Codex / external engines (never leaks global INDEX or other matters)."""

    matter_id: str | None
    task_id: str
    privacy_epoch: int
    effective_rules: tuple[MemoryRule, ...]
    summary_md: str
    summary_covered_seq: int
    immediate_facts: tuple[str, ...]
    artifacts: tuple[ArtifactRecord, ...]
    authorized_thread_ids: tuple[str, ...]
    brief_text: str


class ContextViewBuilder:
    """Constructs authorized per-brain views from StarDive's single runtime source of truth."""

    def __init__(
        self,
        coordinator: ConversationCoordinator,
        *,
        can_read_history: Callable[[], bool] | None = None,
        current_access: Callable[[], str] | None = None,
        session_generation: Callable[[], str] | None = None,
    ) -> None:
        self.coord = coordinator
        self.store = coordinator.store
        self.scope = coordinator.scope
        self._cold_store = self.store.cold_store
        self._can_read_history = can_read_history or (lambda: True)
        self._current_access = current_access or (lambda: "")
        self._session_generation = session_generation or (lambda: "")

    def _access(self) -> str:
        if (
            self.coord.store is not self.store
            or self.coord.scope is not self.scope
            or self.scope.store is not self.store
            or self.store.cold_store is not self._cold_store
            or getattr(self._cold_store, "closed", False)
        ):
            return ""
        if self._can_read_history() and not getattr(self._cold_store, "session_only", False):
            return "history"
        return self._current_access()

    def can_read_history(self) -> bool:
        """Use the same permission for file routing as for the final brief."""
        return self._access() == "history"

    def _recent_history(
        self,
        matter_id: str | None,
        query: str,
        *,
        exchange_limit: int = 0,
        include_tasks: bool = False,
        task: TaskRecord | None = None,
        prior_run_id: str | None = None,
        include_history: bool = True,
        artifact_ref: str | None = None,
        resolve_reference: bool = False,
        cancel_on_revoke: bool = False,
    ) -> _RecentHistory:
        """Build one authorized snapshot, including indirect lookups and the final task brief."""
        access = self._access()
        if not access:
            return _RecentHistory()
        generation = self._session_generation()
        bound_matter = self.coord.current_matter_id
        conversation = self.coord.conversation_id
        # A closed or detached binding was rejected above. Once authorized,
        # a failed read must stop this turn, never produce an empty rule set.
        epoch = self.store.context_epoch()
        if not epoch:
            return _RecentHistory()

        # A view that once lost its grant must stay invalid, even if memory
        # is re-enabled. Live requests also stop before predicting with it.
        revoked = False

        def attached() -> bool:
            return (
                self._access() == access
                and self._session_generation() == generation
                and self.coord.current_matter_id == bound_matter
                and self.coord.conversation_id == conversation
            )

        def valid() -> bool:
            nonlocal revoked
            if revoked or not attached() or self.store.context_epoch() != epoch or not attached():
                revoked = True
                if cancel_on_revoke:
                    raise asyncio.CancelledError("conversation memory revoked")
            return not revoked

        if not valid():
            return _RecentHistory()
        if not include_history and access == "history" and task is not None:
            # A caller may restrict a view even when the session has broader
            # access. Keep only this binding's rules for the current task.
            rules = tuple(
                self.scope.resolve_effective_rules(
                    matter_id=None,
                    task_id=task.task_id,
                    query_text=query,
                    include_global=False,
                    current_only=True,
                    can_continue=valid,
                )
            )
            return _RecentHistory(epoch=epoch, rules=rules) if valid() else _RecentHistory()
        if access != "history":
            # An active task is not permission to import Markdown, replay exchanges,
            # discover old files or resume an engine thread.
            active = self.store.current_tasks(matter_id)
            if not valid():
                return _RecentHistory()
            current = next(
                (t for t in active if task and (t.task_id, t.run_id) == (task.task_id, task.run_id)),
                None,
            )
            rules = ()
            if access == "session" or current:
                rules = tuple(
                    self.scope.resolve_effective_rules(
                        matter_id=matter_id if access == "session" else None,
                        task_id=current.task_id if current else None,
                        query_text=query,
                        include_global=access == "session",
                        current_only=True,
                        can_continue=valid,
                    )
                )
            if not valid():
                return _RecentHistory()
            return _RecentHistory(epoch=epoch, rules=rules, tasks=tuple(active[:8]) if include_tasks else ())

        seq = self.store.latest_seq(matter_id=matter_id)
        if not valid():
            return _RecentHistory()
        matter = self.store.get_matter(matter_id) if matter_id else None
        if not valid():
            return _RecentHistory()
        if matter_id and matter is None:
            # The engine can be given a fresh task before its first matter
            # row exists. Preserve its current generation only, never any
            # history, rules, artifact, or authority to resume a thread.
            if (
                task is not None
                and task.status == "queued"
                and task.privacy_epoch == epoch
                and not task.engine_thread_id
                and not artifact_ref
                and not seq
                and bound_matter in (None, matter_id)
                and self.store.get_task(task.task_id) is None
                and valid()
            ):
                return _RecentHistory(epoch=epoch)
            return _RecentHistory()
        if matter and (matter.status != "active" or matter.summary_covered_seq > seq):
            return _RecentHistory()
        facts = self._immediate_facts_for_matter(matter, seq, valid) if matter else ()
        if facts is None or not valid():
            return _RecentHistory()
        exchanges = self._recent_exchanges(matter_id, seq, exchange_limit) if exchange_limit else ()
        if not valid():
            return _RecentHistory()
        rules = tuple(
            self.scope.resolve_effective_rules(
                matter_id=matter_id,
                task_id=task.task_id if task else None,
                query_text=query,
                include_global=True,
                can_continue=valid,
            )
        )
        if not valid():
            return _RecentHistory()
        tasks = tuple(self.store.list_tasks(matter_id=matter_id, limit=8)) if include_tasks and matter_id else ()
        if include_tasks and matter_id and not valid():
            return _RecentHistory()
        artifact = self.store.get_artifact_by_ref(artifact_ref) if artifact_ref else None
        if resolve_reference and not artifact_ref and matter_id:
            artifact = self.coord.resolve_artifact_reference(query, matter_id=matter_id).resolved
        if artifact is not None and artifact.matter_id != matter_id:
            artifact = None
        artifacts: tuple[ArtifactRecord, ...] = ()
        threads: tuple[str, ...] = ()
        if task and matter_id:
            if artifact_ref and not valid():
                return _RecentHistory()
            artifacts = tuple(self.store.list_artifacts(matter_id=matter_id, latest_only=True, limit=10))
            if not valid():
                return _RecentHistory()
            runs = self.store.list_authorized_engine_runs(matter_id=matter_id)
            if task.engine_thread_id:
                # An older success in the same thread cannot attest a later run.
                runs = [
                    r
                    for r in runs
                    if r.thread_id == task.engine_thread_id
                    and r.run_id == prior_run_id
                    and r.status == "completed"
                    and r.task_id == task.task_id
                    and r.matter_id == task.matter_id
                    and r.engine_kind == task.engine_kind
                    and r.privacy_epoch == epoch
                ]
            threads = tuple(dict.fromkeys(r.thread_id for r in runs if r.thread_id))
        if not valid():
            return _RecentHistory()
        return _RecentHistory(
            seq=seq,
            summary=matter.summary_md if matter else "",
            covered_seq=matter.summary_covered_seq if matter else 0,
            facts=facts,
            exchanges=exchanges,
            epoch=epoch,
            rules=rules,
            tasks=tasks,
            artifact=artifact,
            artifacts=artifacts,
            threads=threads,
        )

    def _immediate_facts_for_matter(
        self, matter: MatterRecord, through_seq: int, attached: Callable[[], bool]
    ) -> tuple[str, ...] | None:
        events = self.store.list_recent_events(
            matter_id=matter.matter_id,
            after_seq=matter.summary_covered_seq,
            through_seq=through_seq,
            kinds=("fact_update", "verified_edit_diff", "artifact_registered"),
            limit=60,
        )
        if not attached():
            return None
        # Keep a bounded receipt budget even when many newer facts would fill the tail.
        events.extend(self.store.latest_action_evidence(matter.matter_id, through_seq))
        facts: list[str] = []
        for ev in sorted(events, key=lambda event: event.seq):
            p = ev.payload
            if ev.kind == "fact_update" and p.get("fact"):
                facts.append(f"[最新事实 seq={ev.seq}] {p['fact']}")
            elif ev.kind == "verified_edit_diff" and p.get("summary"):
                facts.append(f"[已验证改动 {p.get('before_ref', '')}→{p.get('after_ref', '')}] {p['summary']}")
            elif ev.kind == "artifact_registered" and p.get("ref"):
                facts.append(
                    f"[产出物 {p['ref']}] {p.get('title', '')} ({p.get('artifact_type', '')}, {p.get('verification_status', '')})"
                )
            elif ev.kind == "action_evidence":
                state = EvidenceState(p["evidence_state"])
                summary = p.get("action_summary")
                action = summary[:180] if isinstance(summary, str) and summary.strip() else f"seq={ev.seq}"
                facts.append(f"[动作证据] {action} -> {state.value}（{state.label_zh()}）")
        return self._fact_tail(tuple(facts), 60)

    @staticmethod
    def _fact_tail(facts: tuple[str, ...], limit: int) -> tuple[str, ...]:
        """Reserve space for action evidence without changing the chronology of corrections."""
        remaining = limit - sum(f.startswith("[动作证据]") for f in facts)
        out = []
        for fact in reversed(facts):
            if fact.startswith("[动作证据]"):
                out.append(fact)
            elif remaining > 0:
                out.append(fact)
                remaining -= 1
        return tuple(reversed(out))

    def _recent_exchanges(self, matter_id: str | None, through_seq: int, limit: int) -> tuple[dict[str, Any], ...]:
        events = self.store.list_recent_events(
            conversation_id=self.coord.conversation_id,
            matter_id=matter_id,
            through_seq=through_seq,
            kinds=("user_input", "assistant_reply"),
            limit=limit,
        )
        out: list[dict[str, Any]] = []
        for e in events:
            if e.kind == "user_input":
                out.append({"seq": e.seq, "role": "user", "text": str(e.payload.get("raw_text", ""))[:600]})
            elif e.kind == "assistant_reply":
                out.append(
                    {
                        "seq": e.seq,
                        "role": "assistant",
                        "source": e.source,
                        "text": str(e.payload.get("text", ""))[:900],
                        "artifact_ref": str(e.payload.get("artifact_ref", "")),
                    }
                )
        return tuple(out)

    def build_fast_brain_view(
        self,
        *,
        query_text: str,
        matter_id: str | None = None,
        since_state_seq: int = 0,
        cancel_on_revoke: bool = False,
    ) -> FastBrainContextView:
        eff_matter = matter_id if matter_id is not None else self.coord.current_matter_id
        history = self._recent_history(
            eff_matter,
            query_text,
            exchange_limit=8,
            include_tasks=True,
            artifact_ref=self.coord.focus_artifact_ref,
            cancel_on_revoke=cancel_on_revoke,
        )
        epoch, rules, tasks = history.epoch, history.rules, history.tasks
        summary_md, facts, latest_seq = history.summary, history.facts, history.seq
        if not epoch:
            eff_matter = matter_id
        task_deltas = tuple(
            {
                "task_id": t.task_id,
                "status": t.status,
                "evidence_state": t.evidence_state.value,
                "milestone": t.milestone,
                "needs_input": t.needs_input,
                "question": t.question,
                "revision": t.revision,
            }
            for t in tasks
            if t.updated_at >= 0
        )
        focus_art = history.artifact
        blocks: list[str] = [f"[AGENT_OS_STATE seq={latest_seq} matter={eff_matter or 'unbound'} epoch={epoch}]"]
        if rules:
            blocks.append(
                "当前生效规则：\n"
                + "\n".join(
                    f"- [{r.scope_kind.value}:{r.rule_key}] {r.value}"
                    + (f"（条件：{r.condition}）" if r.condition else "")
                    for r in rules
                )
            )
        if summary_md:
            blocks.append("事项摘要：\n" + summary_excerpt(summary_md, 800))
        if facts:
            blocks.append("实时事实与动作证据（以最新 seq 为准）：\n" + "\n".join(self._fact_tail(facts, 10)))
        if task_deltas and latest_seq >= since_state_seq:
            blocks.append(
                "活跃任务状态：\n"
                + "\n".join(
                    f"- {d['task_id']} [{d['status']}/{d['evidence_state']}] {d['milestone']}"
                    + (f" | 待确认：{d['question']}" if d["needs_input"] and d["question"] else "")
                    for d in task_deltas
                )
            )
        if focus_art is not None:
            blocks.append(f"当前焦点产出物：{focus_art.ref} ({focus_art.artifact_type}) {focus_art.title}")

        return FastBrainContextView(
            matter_id=eff_matter,
            state_seq=latest_seq,
            privacy_epoch=epoch,
            effective_rules=rules,
            immediate_facts=facts,
            task_deltas=task_deltas,
            recent_exchanges=history.exchanges,
            focus_artifact=focus_art,
            prompt_tail_block="\n".join(blocks),
        )

    def build_longform_view(
        self,
        *,
        query_text: str,
        matter_id: str | None = None,
        artifact_ref: str | None = None,
        allow_screen: bool = False,
        allow_auto_insert: bool = False,
        cancel_on_revoke: bool = False,
    ) -> LongformContextView:
        """Pure-text view: screen attachment and desktop auto-insert are strictly opt-in (default False)."""
        eff_matter = matter_id if matter_id is not None else self.coord.current_matter_id
        history = self._recent_history(
            eff_matter,
            query_text,
            exchange_limit=10,
            artifact_ref=artifact_ref,
            resolve_reference=True,
            cancel_on_revoke=cancel_on_revoke,
        )
        epoch, rules, art = history.epoch, history.rules, history.artifact
        summary_md, facts = history.summary, history.facts
        if not epoch:
            eff_matter = matter_id
        parts: list[str] = []
        if rules:
            parts.append("当前生效规则：\n" + "\n".join(f"- [{r.rule_key}] {r.value}" for r in rules))
        if summary_md:
            parts.append("事项背景：\n" + summary_excerpt(summary_md, 1200))
        if facts:
            parts.append("最新事实与证据：\n" + "\n".join(self._fact_tail(facts, 12)))
        if art is not None:
            parts.append(
                f"当前引用产出物：{art.ref}（{art.title}，类型 {art.artifact_type}，状态 {art.verification_status}）\n"
                f"产出物摘要/正文：\n{art.summary or '（未提供摘要）'}"
            )
        return LongformContextView(
            matter_id=eff_matter,
            privacy_epoch=epoch,
            allow_screen=allow_screen,
            allow_auto_insert=allow_auto_insert,
            effective_rules=rules,
            immediate_facts=facts,
            referenced_artifact=art,
            recent_exchanges=history.exchanges,
            context_block="\n\n".join(parts),
        )

    def build_slow_brain_view(
        self,
        *,
        task: TaskRecord,
        raw_utterance: str,
        intent_hint: str,
        target_artifact_ref: str | None = None,
        include_history: bool = True,
        prior_run_id: str | None = None,
    ) -> SlowBrainContextView:
        """Strictly isolated task view for Codex: only current matter rules, facts, and authorized threads."""
        eff_matter = task.matter_id
        history = self._recent_history(
            eff_matter,
            f"{raw_utterance} {intent_hint}",
            task=task,
            artifact_ref=target_artifact_ref,
            include_history=include_history,
            prior_run_id=prior_run_id,
        )
        epoch, rules = history.epoch, history.rules
        summary_md, covered_seq, facts = history.summary, history.covered_seq, history.facts
        artifacts, thread_ids, target_art = history.artifacts, history.threads, history.artifact

        sections = [
            f"任务 ID：{task.task_id}（run_id={task.run_id}，target={task.target_id}）",
            f"用户完整原话：{raw_utterance}",
            f"改写后目标：{intent_hint or task.goal}",
        ]
        if target_art is not None:
            sections.append(
                f"指定目标产出物：{target_art.ref} | {target_art.title} | 路径：{target_art.location or '无'} | "
                f"内容摘要：{target_art.summary[:600]}"
            )
        if rules:
            sections.append(
                "必须遵守的当前生效规则（仅限本事项与全局偏好）：\n"
                + "\n".join(
                    f"- [{r.rule_key}] {r.value}" + (f"（适用条件：{r.condition}）" if r.condition else "")
                    for r in rules
                )
            )
        if summary_md:
            sections.append(f"事项历史摘要（截至 seq={covered_seq}）：\n{summary_md}")
        if facts:
            sections.append("最新事实与动作证据（优先级高于旧摘要）：\n" + "\n".join(facts))
        if artifacts:
            sections.append(
                "本事项可用产出物版本：\n"
                + "\n".join(f"- {a.ref}: {a.title} ({a.artifact_type}, {a.verification_status})" for a in artifacts)
            )
        return SlowBrainContextView(
            matter_id=eff_matter,
            task_id=task.task_id,
            privacy_epoch=epoch,
            effective_rules=rules,
            summary_md=summary_md,
            summary_covered_seq=covered_seq,
            immediate_facts=facts,
            artifacts=artifacts,
            authorized_thread_ids=thread_ids,
            brief_text="\n\n".join(sections),
        )
