"""Traditional Chinese stop phrases and semantic-closure tiers for voice EOU."""

from __future__ import annotations

import pytest

from freefall.audio.utterance import is_stop
from freefall.stardive.eou import evaluate_semantic_closure, is_abort_phrase

STOP_PAIRS = [
    ("别继续了", "別繼續了"),
    ("不要继续了", "不要繼續了"),
    ("别再继续了", "別再繼續了"),
    ("别继续", "別繼續"),
    ("先别继续", "先別繼續"),
    ("别做了", "別做了"),
    ("先别做了", "先別做了"),
    ("别弄了", "別弄了"),
    ("先别弄了", "先別弄了"),
    ("别干了", "別幹了"),
    ("不要干了", "不要幹了"),
    ("不干了", "不幹了"),
    ("别点了", "別點了"),
    ("不要点了", "不要點了"),
    ("别再点了", "別再點了"),
    ("算了别点了", "算了別點了"),
    ("先别动", "先別動"),
    ("别动了", "別動了"),
    ("取消任务", "取消任務"),
    ("停止任务", "停止任務"),
    ("停止当前任务", "停止當前任務"),
    ("不用了", "不用了"),
    ("停下来", "停下來"),
    ("请停止", "請停止"),
    ("请停一下", "請停一下"),
    ("别动", "別動"),
]


@pytest.mark.parametrize("simplified,traditional", STOP_PAIRS)
def test_traditional_stop_phrases_match_simplified(simplified, traditional):
    assert is_stop(simplified) is True
    assert is_stop(traditional) is True
    assert is_abort_phrase(traditional) is True


@pytest.mark.parametrize(
    "text",
    [
        "请停止音乐",
        "請停止音樂",
        "别继续播放音乐",
        "別繼續播放音樂",
        "请停一下音乐",
        "請停一下音樂",
        "别点发送",
        "別點傳送",
        "先别动鼠标",
        "先別動滑鼠",
        "别做了这个再保存",
        "別做了這個再儲存",
    ],
)
def test_traditional_stop_guards_keep_full_tasks(text):
    assert is_stop(text) is False
    assert is_abort_phrase(text) is False


@pytest.mark.parametrize(
    "text",
    ["不過", "然後", "並且", "最後", "還有", "不對", "換成", "或者說", "先別", "順便", "因為", "那個", "幫我把"],
)
def test_traditional_hanging_connectors_extend(text):
    closure = evaluate_semantic_closure(text)
    assert (closure.tier, closure.target_silence_ms, closure.reason) == ("extend", 900, "trailing_connector")


@pytest.mark.parametrize(
    "text",
    [
        "幫我打開",
        "請打開",
        "點一下",
        "關閉",
        "發給",
        "發送給",
        "輸入",
        "搜尋",
        "刪除",
        "複製",
        "選擇",
        "幫我關閉",
        "請幫我複製",
    ],
)
def test_traditional_incomplete_commands_extend(text):
    closure = evaluate_semantic_closure(text)
    assert (closure.tier, closure.target_silence_ms, closure.reason) == ("extend", 900, "missing_object")


@pytest.mark.parametrize("text", ["住手", "停一下別點", "別點了", "取消任務", "只看不動"])
def test_traditional_stop_closure_is_fast_path(text):
    closure = evaluate_semantic_closure(text)
    assert (closure.tier, closure.target_silence_ms, closure.reason) == ("complete", 300, "stop")
    assert closure.is_stop_fastpath is True


@pytest.mark.parametrize("text", ["這是什麼", "要選哪個", "幾點嗎", "怎麼弄", "請幫我打開設定", "關閉這個視窗"])
def test_traditional_questions_and_commands_close_fast(text):
    closure = evaluate_semantic_closure(text)
    assert (closure.tier, closure.target_silence_ms, closure.reason) == ("complete", 300, "closed_clause")


@pytest.mark.parametrize("text", ["這份文件", "我們來看看", "把設定"])
def test_traditional_neutral_or_prefix_content_still_uses_default(text):
    closure = evaluate_semantic_closure(text)
    assert closure.tier == "default"
