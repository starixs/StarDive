"""Traditional Chinese steering, correction and checkpoint-resume routing.

Pure string classification: no audio, model, network, screen or real input.
"""

from __future__ import annotations

import pytest

from freefall.stardive.context import (
    CompactionPolicy,
    ContextManager,
    classify_utterance,
    is_checkpoint_resume_phrase,
)

STEERING_TRAD = [
    "往左邊一點",
    "往右邊一點",
    "往左側",
    "往右側",
    "看中間",
    "看旁邊",
    "點那個",
    "點這個",
    "點這裡",
    "看那兒",
    "看這兒",
    "看下面",
    "選第一個",
    "選第二個",
    "選第三個",
    "選最後一個",
    "換個右邊",
    "點左邊",
    "點右邊",
    "選第2個",
    "第3個",
]
CONSTRAINT_TRAD = [
    "先看這個",
    "先點左邊",
    "先選第一個",
    "只看不動",
    "不要點",
    "別點",
    "別發",
    "不要發",
    "先別發",
    "繼續",
    "接著",
    "恢復剛才",
]
SHORT_ACK_TRAD = ["繼續", "確定", "確認", "對", "是的", "再試一次", "再點一下", "點一下", "回車"]
CORRECTION_TRAD = [
    "不對，改成匯出年度報表",
    "不對，幫我打開備忘錄",
    "算了，改為郵件",
    "換個任務，查天氣",
    "不用了，改去整理資料",
    "取消，改做總結",
    "別做這個，改成郵件",
    "不要做這個，改為日曆",
    "不對，換去查資料",
    "不對，幫我寫總結",
]
RESUME_TRAD = [
    "繼續",
    "繼續剛才的任務",
    "繼續執行",
    "繼續做吧",
    "繼續一下",
    "接著做",
    "接著幹",
    "接著執行",
    "恢復",
    "恢復剛才的任務",
    "請繼續",
    "好的，繼續",
]


@pytest.mark.parametrize("text", STEERING_TRAD + CONSTRAINT_TRAD + SHORT_ACK_TRAD)
def test_traditional_steering_stays_steering_with_active_goal(text: str):
    assert classify_utterance(text, has_active_goal=True) == "steering"


@pytest.mark.parametrize("text", CORRECTION_TRAD)
def test_traditional_correction_replaces_active_goal(text: str):
    assert classify_utterance(text, has_active_goal=True) == "correction"


@pytest.mark.parametrize("text", RESUME_TRAD)
def test_traditional_checkpoint_resume_phrases(text: str):
    assert is_checkpoint_resume_phrase(text) is True


@pytest.mark.parametrize("text", ["繼續", "继续", "繼續幫我打開郵件", "继续帮我打开邮件"])
def test_resume_phrases_do_not_start_without_an_active_goal(text: str):
    assert classify_utterance(text, has_active_goal=False) == "new_goal"


@pytest.mark.parametrize(
    "text",
    ["繼續幫我打開郵件", "繼續幫我發郵件", "繼續幫我整理檔案", "繼續幫我寫總結", "繼續幫我搜尋資料"],
)
def test_traditional_continuation_with_new_task_is_a_new_goal(text: str):
    assert classify_utterance(text, has_active_goal=True) == "new_goal"


@pytest.mark.parametrize(
    "text",
    ["匯出這個年度報表", "繼續匯出年度報表", "導出這份年度報表", "导出这个年度报表", "继续导出年度报表"],
)
def test_export_report_goal_with_deictic_stays_a_new_goal(text: str):
    assert classify_utterance(text, has_active_goal=True) == "new_goal"


@pytest.mark.parametrize(
    "text",
    ["继续", "继续刚才的任务", "继续执行", "继续做吧", "继续一下", "接着做", "接着干", "接着执行", "恢复", "请继续"],
)
def test_simplified_resume_phrases_and_trailing_ba(text: str):
    assert is_checkpoint_resume_phrase(text) is True


def test_traditional_continuation_preserves_primary_goal():
    ctx = ContextManager(policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=4))
    try:
        assert ctx.record_user_intent("幫我把 Q4 銷售明細匯出為 PDF 並存到桌面", step_id=1) == "new_goal"
        assert ctx.record_user_intent("繼續", step_id=2) == "steering"
        assert ctx.record_user_intent("點右邊那個", step_id=3) == "steering"
        assert ctx.primary_goal is not None
        assert ctx.primary_goal.text == "幫我把 Q4 銷售明細匯出為 PDF 並存到桌面"
        assert [note.text for note in ctx.steering_notes] == ["繼續", "點右邊那個"]
        # An explicit Traditional correction replaces the goal and clears stale steering notes.
        assert ctx.record_user_intent("不對，改成匯出年度報表", step_id=4) == "correction"
        assert ctx.primary_goal.text == "不對，改成匯出年度報表"
        assert ctx.steering_notes == []
    finally:
        ctx.store.close()
