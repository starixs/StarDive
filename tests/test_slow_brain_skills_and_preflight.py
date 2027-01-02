"""Offline tests for context budget hygiene, progressive Skill Engine, UserProfile, and Pre-Flight alignment."""

from __future__ import annotations

from pathlib import Path

from freefall.providers.tool_stream import AgentMessage, ToolCall
from freefall.stardive.agent_os.conversation import ConversationCoordinator
from freefall.stardive.agent_os.store import AgentOSStore
from freefall.stardive.engines.native.context_budget import (
    compact_messages_if_needed,
    estimate_messages_chars,
    spill_large_output,
)
from freefall.stardive.engines.native.preflight import PreFlightAlignment, resolve_preflight_reply
from freefall.stardive.engines.native.skills import SkillManager


def test_spill_large_output_writes_0600_file_and_compact_preserves_pairs(tmp_path: Path) -> None:
    huge = ("line-data-1234567890\n" * 400).strip()
    summary, spilled = spill_large_output(
        huge,
        workdir=tmp_path,
        call_id="call_big_1",
        tool_name="shell_exec",
        threshold_chars=500,
        head_chars=120,
        tail_chars=80,
    )
    assert spilled is not None
    assert spilled.exists()
    assert (spilled.stat().st_mode & 0o777) == 0o600
    assert "自动落盘" in summary
    assert ".stardive_scratch/shell_exec_call_big_1.txt" in summary

    # Build a multi-turn conversation exceeding budget and verify prefix + assistant/tool pairs stay intact.
    msgs: list[AgentMessage] = [
        AgentMessage("system", "FROZEN_SYSTEM_PREFIX"),
        AgentMessage("user", "INITIAL_TASK_BRIEF"),
    ]
    for i in range(8):
        tc = ToolCall(call_id=f"c{i}", name="workspace_read", arguments_json="{}", arguments={})
        msgs.append(AgentMessage("assistant", "", tool_calls=(tc,)))
        msgs.append(AgentMessage("tool", f"payload-{i}-" + ("X" * 1500), tool_call_id=f"c{i}", tool_name="workspace_read"))

    compacted, folded = compact_messages_if_needed(msgs, budget_chars=8000, keep_recent_turns=3)
    assert folded > 0
    assert compacted[0].content == "FROZEN_SYSTEM_PREFIX"
    assert compacted[1].content == "INITIAL_TASK_BRIEF"
    assert len(compacted) == len(msgs)
    # Recent 3 turns untouched, earlier tool responses folded to 1-line digest while preserving tool_call_id
    assert "[已折叠工具输出" in compacted[3].content
    assert compacted[3].tool_call_id == "c0"
    assert "X" * 1000 in compacted[-1].content
    assert estimate_messages_chars(compacted) < estimate_messages_chars(msgs)


def test_skill_manager_three_tier_precedence_and_l0_budget(tmp_path: Path) -> None:
    builtin_dir = tmp_path / "builtin"
    user_dir = tmp_path / "user"
    matter_dir = tmp_path / "matter_a"

    def _mk(root: Path, sid: str, desc: str, body: str, *, add_template: bool = False) -> None:
        d = root / sid
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(f"---\nid: {sid}\ndescription: {desc}\n---\n\n{body}\n", encoding="utf-8")
        if add_template:
            (d / "templates").mkdir(exist_ok=True)
            (d / "templates" / "base.html").write_text("<html></html>", encoding="utf-8")

    _mk(builtin_dir, "ppt-deck", "内置PPT规范", "BUILTIN_BODY", add_template=True)
    _mk(builtin_dir, "video-edit", "内置视频剪辑", "VIDEO_BODY")
    _mk(user_dir, "ppt-deck", "用户自定义PPT", "USER_BODY")
    _mk(matter_dir / "skills", "ppt-deck", "客户A专属母版", "MATTER_BODY")

    mgr = SkillManager(builtin_dir=builtin_dir, user_dir=user_dir)
    # Without matter_dir: user overrides builtin
    loaded_user = mgr.load_skill("ppt-deck")
    assert loaded_user is not None
    assert loaded_user.meta.source_layer == "user"
    assert "USER_BODY" in loaded_user.instructions_md

    # With matter_dir: matter overrides user & builtin
    loaded_matter = mgr.load_skill("ppt-deck", matter_dir=matter_dir)
    assert loaded_matter is not None
    assert loaded_matter.meta.source_layer == "matter"
    assert "MATTER_BODY" in loaded_matter.instructions_md

    # Builtin-only skill still loads with templates
    loaded_vid = mgr.load_skill("video-edit", matter_dir=matter_dir)
    assert loaded_vid is not None
    assert loaded_vid.meta.source_layer == "builtin"

    # L0 catalog strictly respects max_chars cap
    l0 = mgr.format_l0_catalog(matter_dir=matter_dir, max_chars=260)
    assert len(l0) <= 260
    assert "ppt-deck" in l0


def test_user_profile_markdown_sync_and_privacy_epoch_purge(tmp_path: Path) -> None:
    store = AgentOSStore(db_path=":memory:", markdown_dir=tmp_path / "agent_os")
    try:
        prof = store.update_user_profile(
            role_summary="AI 产品负责人",
            work_domains=("桌面智能体", "商业化"),
            style_preferences=("精简商务风", "先给结论"),
        )
        assert prof is not None
        user_md = store.user_profile_markdown_path()
        assert user_md is not None and user_md.exists()
        assert "AI 产品负责人" in user_md.read_text(encoding="utf-8")

        # User edits USER.md directly -> imported cleanly on next read
        user_md.write_text("# 个人画像（USER.md）\n\n- 身份：首席产品架构师\n- 领域：AI OS\n- 风格：极简留白\n", encoding="utf-8")
        reloaded = store.get_user_profile()
        assert reloaded.role_summary == "首席产品架构师"
        assert reloaded.style_preferences == ("极简留白",)

        # Stale epoch write rejected after purge_all, and USER.md removed
        old_epoch = store.privacy_epoch()
        new_epoch = store.purge_all()
        assert new_epoch > old_epoch
        assert not user_md.exists()
        assert store.get_user_profile().is_empty
        assert store.update_user_profile(role_summary="复活测试", expected_privacy_epoch=old_epoch) is None
        assert store.get_user_profile().is_empty
    finally:
        store.close()


def test_preflight_alignment_three_cases_and_zero_private_body_leak(tmp_path: Path) -> None:
    store = AgentOSStore(db_path=":memory:", markdown_dir=tmp_path / "agent_os")
    try:
        coord = ConversationCoordinator(store, conversation_id="C-pf")
        pf = PreFlightAlignment()

        # Populate personal profile + matter + prior PPT artifact with sensitive body text
        store.update_user_profile(role_summary="AI 产品负责人", style_preferences=("精简商务风",))
        matter = store.upsert_matter(
            matter_id="M-sd",
            title="StarDive 底座升级",
        )
        assert matter is not None
        store.update_matter_summary(
            "M-sd",
            summary_md="绝密私有正文：内部定价策略与未公开财务明细 987654",
            covered_seq=1,
            expected_privacy_epoch=store.privacy_epoch(),
        )
        coord.register_artifact(
            artifact_id="A1",
            matter_id="M-sd",
            artifact_type="pptx",
            title="StarDive底座方案",
            location=str(tmp_path / "deck.pptx"),
            summary="绝密旧稿内部数字 555666",
        )

        # Case B: broad deliverable request triggers concise scope confirmation WITHOUT leaking private body
        dec_b = pf.evaluate("帮我做一份产品汇报PPT", coordinator=coord, current_matter_id=None)
        assert dec_b.action == "confirm_scope"
        assert "StarDive 底座升级" in dec_b.question
        assert "StarDive底座方案" in dec_b.question
        assert "987654" not in dec_b.question
        assert "555666" not in dec_b.question
        assert len(dec_b.options) == 3

        picked, extra = resolve_preflight_reply("1，顺便加上Q1数据", dec_b)
        assert picked is not None
        assert picked.mode == "update_artifact"
        assert picked.artifact_ref == "A1@1"
        assert "Q1数据" in extra

        # Case A: explicit topic -> proceed directly with style hint
        dec_a = pf.evaluate("新开一份PPT，主题是2027新年贺词", coordinator=coord, current_matter_id=None)
        assert dec_a.action == "proceed"
        assert "精简商务风" in dec_a.style_hint

        # Case C: two artifacts in active matter + ambiguous pronoun -> clarify_required
        coord.register_artifact(
            artifact_id="A2",
            matter_id="M-sd",
            artifact_type="pptx",
            title="客户沟通演示稿",
            location=str(tmp_path / "client.pptx"),
        )
        dec_c = pf.evaluate("把刚才那个发给洪波", coordinator=coord, current_matter_id="M-sd")
        assert dec_c.action == "clarify_required"
        assert len(dec_c.options) >= 2
    finally:
        store.close()
