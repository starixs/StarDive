"""Step 0 Personal Agent Pre-Flight Alignment before launching heavy slow-brain loops.

Decides deterministically between:
- `proceed`: clear request with unambiguous scope -> launch immediately (optionally noting user style).
- `confirm_scope`: broad deliverable request where relevant prior matter/artifact or profile exists ->
  ask one concise question with 2-3 quick options (without leaking other clients' private body text).
- `clarify_required`: ambiguous pronoun across multiple artifacts or bare request missing topic.
"""

from __future__ import annotations

import re

from freefall.stardive.agent_os.conversation import ConversationCoordinator
from freefall.stardive.agent_os.models import ArtifactRecord, MatterRecord
from freefall.stardive.engines.codex import is_incomplete_codex_deliverable_request
from freefall.stardive.engines.native.protocol import PreFlightDecision, PreFlightOption

_BROAD_DELIVERABLE_RE = re.compile(
    r"(?:做|写|生成|制作|整理|准备).{0,10}?"
    r"(?:(?:产品|项目|工作|季度|月度|年度|客户|业务)?(?:汇报|复盘|总结|方案|介绍|提案|演示))?"
    r"(?:ppt|pptx|幻灯片|演示文稿|报告|方案文档|汇报材料)",
    re.I,
)
_EXPLICIT_INDEPENDENT_CUE_RE = re.compile(
    r"(?:新开|独立|重新做|从零|空白|主题是|关于|标题是|针对|给[^\s，。]{1,8}(?:客户|公司|项目)|"
    r"刚才这些|根据(?:上面|刚才|这份|这个|当前|屏幕))",
    re.I,
)
_PPT_ARTIFACT_TYPES = frozenset({"pptx", "ppt", "html", "pdf"})
_DOC_ARTIFACT_TYPES = frozenset({"docx", "doc", "md", "markdown", "pdf", "html"})
_SHEET_ARTIFACT_TYPES = frozenset({"xlsx", "xls", "csv"})


def _requested_artifact_family(text: str) -> frozenset[str]:
    low = (text or "").lower()
    if any(k in low for k in ("ppt", "pptx", "幻灯片", "演示文稿")):
        return _PPT_ARTIFACT_TYPES
    if any(k in low for k in ("excel", "xlsx", "表格", "csv")):
        return _SHEET_ARTIFACT_TYPES
    if any(k in low for k in ("word", "docx", "报告", "方案", "文档")):
        return _DOC_ARTIFACT_TYPES
    return frozenset()


def _find_relevant_candidate(
    coordinator: ConversationCoordinator,
    *,
    current_matter_id: str | None,
    requested_types: frozenset[str],
) -> tuple[MatterRecord | None, ArtifactRecord | None]:
    """Find at most one relevant matter/artifact candidate (title/filename only; never private body)."""
    store = coordinator.store
    matters: list[MatterRecord] = []
    if current_matter_id:
        m = store.get_matter(current_matter_id)
        if m is not None:
            matters.append(m)
    else:
        matters = store.list_matters(status="active")[:5]

    for m in matters:
        arts = store.list_artifacts(matter_id=m.matter_id, latest_only=True, limit=6)
        if requested_types:
            matched = [a for a in arts if a.artifact_type.lower() in requested_types]
            if matched:
                return m, matched[0]
        elif arts:
            return m, arts[0]

    if len(matters) == 1:
        return matters[0], None
    return None, None


class PreFlightAlignment:
    """Evaluates whether a slow-brain request should launch directly or confirm scope first."""

    def evaluate(
        self,
        utterance: str,
        *,
        coordinator: ConversationCoordinator,
        current_matter_id: str | None = None,
        is_pure_longform: bool = False,
    ) -> PreFlightDecision:
        cleaned = (utterance or "").strip()
        eff_matter = current_matter_id if current_matter_id is not None else coordinator.current_matter_id
        profile = coordinator.store.get_user_profile()
        style_hint = "、".join(profile.style_preferences[:2]) if profile.style_preferences else ""

        if not cleaned:
            return PreFlightDecision(action="clarify_required", question="请告诉我你想让我做什么内容？", reason="empty")

        # Pure long-form writing skips deliverable scope prompts unless ambiguous artifact reference.
        if is_pure_longform:
            return PreFlightDecision(
                action="proceed",
                resolved_matter_id=eff_matter,
                style_hint=style_hint,
                reason="pure_longform",
            )

        # Case C1: Explicit ambiguous pronoun across multiple existing artifacts in active matter.
        if eff_matter:
            ref_res = coordinator.resolve_artifact_reference(cleaned, matter_id=eff_matter)
            if ref_res.ambiguous and ref_res.clarification_prompt:
                opts = tuple(
                    PreFlightOption(
                        option_id=f"art:{a.ref}",
                        label=f"使用「{a.title}」({a.ref})",
                        mode="update_artifact",
                        matter_id=eff_matter,
                        artifact_ref=a.ref,
                    )
                    for a in ref_res.candidates[:3]
                )
                return PreFlightDecision(
                    action="clarify_required",
                    question=ref_res.clarification_prompt,
                    options=opts,
                    reason="ambiguous_artifact_reference",
                )

        has_file_art = bool(
            eff_matter
            and any(
                a.location
                for a in coordinator.store.list_artifacts(matter_id=eff_matter, latest_only=True, limit=6)
            )
        )

        # Case C2: Bare request with no topic at all (e.g. "做个PPT") -> clarify cheaply.
        if is_incomplete_codex_deliverable_request(cleaned, has_matter_file_artifact=has_file_art):
            # If user has a clear active matter or profile, still offer helpful quick choices!
            req_types = _requested_artifact_family(cleaned)
            cand_matter, cand_art = _find_relevant_candidate(
                coordinator,
                current_matter_id=eff_matter,
                requested_types=req_types,
            )
            if cand_matter is not None or not profile.is_empty:
                return self._build_scope_confirm(
                    cand_matter=cand_matter,
                    cand_art=cand_art,
                    profile_role=profile.role_summary,
                    style_hint=style_hint,
                    reason="bare_request_with_context",
                )
            return PreFlightDecision(
                action="clarify_required",
                question="好的，请告诉我这份文档或演示文稿的主题和大致内容，我马上为你制作。",
                reason="bare_request_missing_topic",
            )

        # Case A: Explicit topic/target/client or explicit "新开/基于刚才" -> proceed directly!
        if _EXPLICIT_INDEPENDENT_CUE_RE.search(cleaned):
            resolved_ref = ""
            if eff_matter:
                ref_res = coordinator.resolve_artifact_reference(cleaned, matter_id=eff_matter)
                if ref_res.resolved is not None:
                    resolved_ref = ref_res.resolved.ref
            return PreFlightDecision(
                action="proceed",
                resolved_matter_id=eff_matter,
                resolved_artifact_ref=resolved_ref,
                style_hint=style_hint,
                reason="explicit_scope",
            )

        # Case B: Broad deliverable request ("帮我做一份产品汇报PPT") with relevant prior context -> confirm scope.
        if _BROAD_DELIVERABLE_RE.search(cleaned) and len(cleaned) <= 28:
            req_types = _requested_artifact_family(cleaned)
            cand_matter, cand_art = _find_relevant_candidate(
                coordinator,
                current_matter_id=eff_matter,
                requested_types=req_types,
            )
            if cand_matter is not None or (cand_art is not None) or (not profile.is_empty):
                return self._build_scope_confirm(
                    cand_matter=cand_matter,
                    cand_art=cand_art,
                    profile_role=profile.role_summary,
                    style_hint=style_hint,
                    reason="broad_request_with_personal_context",
                )

        # Default Case A: Proceed directly.
        resolved_ref = ""
        if eff_matter:
            ref_res = coordinator.resolve_artifact_reference(cleaned, matter_id=eff_matter)
            if ref_res.resolved is not None:
                resolved_ref = ref_res.resolved.ref
        return PreFlightDecision(
            action="proceed",
            resolved_matter_id=eff_matter,
            resolved_artifact_ref=resolved_ref,
            style_hint=style_hint,
            reason="clear_default",
        )

    @staticmethod
    def _build_scope_confirm(
        *,
        cand_matter: MatterRecord | None,
        cand_art: ArtifactRecord | None,
        profile_role: str,
        style_hint: str,
        reason: str,
    ) -> PreFlightDecision:
        """Construct a concise 1-sentence question + 2-3 quick options exposing titles/filenames ONLY."""
        options: list[PreFlightOption] = []
        lead_parts: list[str] = []

        if cand_matter is not None and cand_art is not None:
            lead_parts.append(f"你在推进【{cand_matter.title}】（已有旧稿「{cand_art.title}」）")
            options.append(
                PreFlightOption(
                    option_id="1",
                    label=f"结合【{cand_matter.title}】进展，在「{cand_art.title}」上更新",
                    mode="update_artifact",
                    matter_id=cand_matter.matter_id,
                    artifact_ref=cand_art.ref,
                )
            )
        elif cand_matter is not None:
            lead_parts.append(f"你最近在推进【{cand_matter.title}】")
            options.append(
                PreFlightOption(
                    option_id="1",
                    label=f"结合【{cand_matter.title}】背景制作",
                    mode="select_matter",
                    matter_id=cand_matter.matter_id,
                )
            )

        if profile_role:
            lead_parts.append(f"你的常用身份是「{profile_role}」")
            options.append(
                PreFlightOption(
                    option_id=str(len(options) + 1),
                    label="结合我的日常工作背景新做一份",
                    mode="use_profile_new",
                    matter_id=None,
                )
            )

        options.append(
            PreFlightOption(
                option_id=str(len(options) + 1),
                label="完全独立的新主题（不带旧项目内容）",
                mode="fresh_independent",
                matter_id=None,
            )
        )

        lead = "、".join(lead_parts)
        opt_lines = "\n".join(f"{i}. {opt.label}" for i, opt in enumerate(options, start=1))
        question = f"检测到{lead}，这份内容你想怎么开始？\n{opt_lines}"
        return PreFlightDecision(
            action="confirm_scope",
            question=question,
            options=tuple(options),
            style_hint=style_hint,
            reason=reason,
        )


def resolve_preflight_reply(
    reply_text: str,
    decision: PreFlightDecision,
) -> tuple[PreFlightOption | None, str]:
    """Match a user's short reply ('1', '更新旧稿', '新开一份，主题是AI') against pre-flight options."""
    cleaned = (reply_text or "").strip()
    if not cleaned or not decision.options:
        return None, cleaned

    # 1. Ordinal selection ("1", "第1个", "选2", "一", "二", "三")
    ord_map = {"1": 0, "一": 0, "2": 1, "二": 1, "两": 1, "3": 2, "三": 2}
    m = re.match(r"^(?:选|第)?\s*([123一二两三])(?:个|项)?(?:[，,。.\s]+(.*))?$", cleaned)
    if m:
        idx = ord_map.get(m.group(1), -1)
        if 0 <= idx < len(decision.options):
            extra = (m.group(2) or "").strip()
            return decision.options[idx], extra

    # 2. Keyword intent match
    low = cleaned.lower()
    if any(k in low for k in ("旧稿", "更新", "原来", "接着改", "结合")):
        for opt in decision.options:
            if opt.mode in ("update_artifact", "select_matter"):
                return opt, cleaned
    if any(k in low for k in ("工作背景", "身份", "平时")):
        for opt in decision.options:
            if opt.mode == "use_profile_new":
                return opt, cleaned
    if any(k in low for k in ("新开", "独立", "新主题", "不要旧", "不带旧")):
        for opt in decision.options:
            if opt.mode == "fresh_independent":
                return opt, cleaned

    return None, cleaned
