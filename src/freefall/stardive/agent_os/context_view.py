"""Strictly scoped, KV-cache-friendly context view builders for Fast Brain, Longform, and Slow Brain."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from freefall.stardive.agent_os.conversation import ConversationCoordinator
from freefall.stardive.agent_os.models import ArtifactRecord, MemoryRule, TaskRecord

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
    target_artifact: ArtifactRecord | None = None
    prior_run_id: str | None = None


class ContextViewBuilder:
    """Constructs authorized per-brain views from StarDive's single runtime source of truth."""

    def __init__(self, coordinator: ConversationCoordinator) -> None:
        self.coord = coordinator
        self.store = coordinator.store
        self.scope = coordinator.scope

    def _immediate_facts_for_matter(self, matter_id: str | None) -> tuple[str, int, tuple[str, ...]]:
        """Read-your-own-writes: summary up to `covered_seq` + every fact/edit event after `covered_seq`."""
        if not matter_id:
            return "", 0, ()
        matter = self.store.get_matter(matter_id)
        if matter is None:
            return "", 0, ()
        events = self.store.list_events(
            matter_id=matter_id,
            after_seq=matter.summary_covered_seq,
            kinds=("fact_update", "verified_edit_diff", "action_evidence", "artifact_registered"),
            limit=60,
        )
        facts: list[str] = []
        for ev in events:
            p = ev.payload
            if ev.kind == "fact_update" and p.get("fact"):
                facts.append(f"[最新事实 seq={ev.seq}] {p['fact']}")
            elif ev.kind == "verified_edit_diff" and p.get("summary"):
                facts.append(f"[已验证改动 {p.get('before_ref', '')}→{p.get('after_ref', '')}] {p['summary']}")
            elif ev.kind == "artifact_registered" and p.get("ref"):
                facts.append(f"[产出物 {p['ref']}] {p.get('title', '')} ({p.get('artifact_type', '')}, {p.get('verification_status', '')})")
            elif ev.kind == "action_evidence" and p.get("action_summary"):
                # Preserve exact 6-state evidence; never claim dispatched/unknown is completed.
                facts.append(f"[动作证据] {p['action_summary']} -> {p.get('evidence_label', p.get('evidence_state', ''))}")
        return matter.summary_md, matter.summary_covered_seq, tuple(facts)

    def _recent_exchanges(self, *, matter_id: str | None, limit: int = 8) -> tuple[dict[str, Any], ...]:
        if matter_id is None:
            events = self.store.list_events(
                conversation_id=self.coord.conversation_id,
                kinds=("user_input", "assistant_reply"),
                limit=limit * 3,
            )
            # When unbound, strictly exclude turns belonging to other matters!
            events = [e for e in events if e.matter_id is None][-limit:]
        else:
            events = self.store.list_events(
                matter_id=matter_id,
                kinds=("user_input", "assistant_reply"),
                limit=limit * 2,
            )[-limit:]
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
    ) -> FastBrainContextView:
        eff_matter = matter_id if matter_id is not None else self.coord.current_matter_id
        epoch = self.store.privacy_epoch()
        rules = tuple(
            self.scope.resolve_effective_rules(
                matter_id=eff_matter,
                query_text=query_text,
                include_global=True,
            )
        )
        summary_md, _, facts = self._immediate_facts_for_matter(eff_matter)
        latest_seq = self.store.latest_seq(matter_id=eff_matter)

        tasks = self.store.list_tasks(matter_id=eff_matter, limit=8) if eff_matter else []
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
        focus_art = (
            self.store.get_artifact_by_ref(self.coord.focus_artifact_ref)
            if self.coord.focus_artifact_ref
            else None
        )
        if focus_art is not None and focus_art.matter_id != eff_matter:
            focus_art = None
        recent = self._recent_exchanges(matter_id=eff_matter, limit=8)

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
            blocks.append("事项摘要：\n" + summary_md[:800])
        if facts:
            blocks.append("实时事实与动作证据（以最新 seq 为准）：\n" + "\n".join(facts[-10:]))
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
            recent_exchanges=recent,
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
    ) -> LongformContextView:
        """Pure-text view: screen attachment and desktop auto-insert are strictly opt-in (default False)."""
        eff_matter = matter_id if matter_id is not None else self.coord.current_matter_id
        epoch = self.store.privacy_epoch()
        rules = tuple(
            self.scope.resolve_effective_rules(
                matter_id=eff_matter,
                query_text=query_text,
                include_global=True,
            )
        )
        summary_md, _, facts = self._immediate_facts_for_matter(eff_matter)
        art: ArtifactRecord | None = None
        if artifact_ref:
            candidate = self.store.get_artifact_by_ref(artifact_ref)
            if candidate is not None and candidate.matter_id == eff_matter:
                art = candidate
        elif eff_matter:
            res = self.coord.resolve_artifact_reference(query_text, matter_id=eff_matter)
            art = res.resolved

        recent = self._recent_exchanges(matter_id=eff_matter, limit=10)
        parts: list[str] = []
        if rules:
            parts.append(
                "当前生效规则：\n"
                + "\n".join(f"- [{r.rule_key}] {r.value}" for r in rules)
            )
        if summary_md:
            parts.append("事项背景：\n" + summary_md[:1200])
        if facts:
            parts.append("最新事实与证据：\n" + "\n".join(facts[-12:]))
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
            recent_exchanges=recent,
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
        epoch = self.store.context_epoch()
        # A new task may have a temporary constraint even when access to
        # prior matters, preferences, files and threads has been disabled.
        history_matter = eff_matter if include_history else None
        rules = tuple(
            self.scope.resolve_effective_rules(
                matter_id=history_matter,
                task_id=task.task_id,
                query_text=f"{raw_utterance} {intent_hint}",
                include_global=include_history,
            )
        )
        summary_md, covered_seq, facts = self._immediate_facts_for_matter(history_matter)
        artifacts = (
            tuple(self.store.list_artifacts(matter_id=history_matter, latest_only=True, limit=10))
            if history_matter
            else ()
        )
        runs = self.store.list_authorized_engine_runs(matter_id=history_matter) if history_matter else []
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
        thread_ids = tuple(dict.fromkeys(r.thread_id for r in runs if r.thread_id))

        target_art = (
            self.store.get_artifact_by_ref(target_artifact_ref) if include_history and target_artifact_ref else None
        )
        if target_art is not None and target_art.matter_id != eff_matter:
            target_art = None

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
            sections.append("摘要之后的最新实时事实（优先级高于旧摘要）：\n" + "\n".join(facts))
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
            target_artifact=target_art,
            prior_run_id=prior_run_id if task.engine_thread_id in thread_ids else None,
        )
