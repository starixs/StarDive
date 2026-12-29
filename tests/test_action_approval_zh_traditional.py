"""Traditional Chinese uninstall and trash controls need local confirmation."""

from __future__ import annotations

import pytest

from freefall.commands import parse_line
from freefall.server.action_approval import needs_approval, sensitive, sensitive_control, sensitive_intent

DESTRUCTIVE = [
    "卸載",
    "卸載應用程式",
    "移到廢紙簍",
    "移至廢紙簍",
    "移到回收筒",
    "移至回收筒",
    "移到資源回收筒",
    "移至資源回收筒",
    "清空資源回收筒",
    "永久刪除",
]
SAFE = [
    "安裝應用程式",
    "載入",
    "查看資源回收筒",
    "打開回收筒",
    "清除搜尋",
    "清除篩選",
    "清除快取",
    "重設視圖",
]


@pytest.mark.parametrize("text", DESTRUCTIVE)
def test_traditional_uninstall_and_trash_words_are_sensitive(text):
    assert sensitive(text) is True
    assert sensitive_intent(text) is True


@pytest.mark.parametrize("text", SAFE)
def test_routine_traditional_labels_stay_safe(text):
    assert sensitive(text) is False


@pytest.mark.parametrize("title", ["卸載", "卸載應用程式", "移至廢紙簍", "移至資源回收筒"])
def test_pixel_click_on_traditional_destructive_control_asks_for_approval(title):
    button = [dict(role="AXButton", title=title)]
    assert sensitive_control(button[0]) is True
    assert needs_approval(parse_line("click 20 30"), "Task: 整理檔案", "", button, set()) is True


def test_generic_button_with_traditional_trash_dialog_asks_for_approval():
    button = [dict(role="AXButton", title="確定", dialog="要將「舊版設計稿」移到廢紙簍嗎？")]
    assert sensitive_control(button[0]) is True
    assert needs_approval(parse_line("click 20 30"), "Task: 整理檔案", "", button, set()) is True

    recycle = [dict(role="AXButton", title="確定", dialog="要將「資料」移至資源回收筒嗎？")]
    assert sensitive_control(recycle[0]) is True
    assert needs_approval(parse_line("click 20 30"), "Task: 整理檔案", "", recycle, set()) is True


def test_traditional_destructive_task_intent_still_asks_with_generic_button():
    button = [dict(role="AXButton", title="確定")]
    assert needs_approval(parse_line("click 20 30"), "Task: 請幫我卸載這個應用程式", "", button, set()) is True
    assert needs_approval(parse_line("click 20 30"), "Task: 打開回收筒", "", button, set()) is False
