"""Traditional Chinese spoken confirmations for pending confirmations."""

from __future__ import annotations

import pytest

from freefall.live.spoken_decision import affirmative, agrees_with, declined

ALLOWED = [
    ("確定", "要刪除這個檔案嗎？"),
    ("確認", "要把「草案」移到廢紙簍嗎？"),
    ("確認刪除", "要刪除這個檔案嗎？"),
    ("確定刪除", "要刪除這個檔案嗎？"),
    ("刪掉吧", "要移到廢紙簍嗎？"),
    ("刪除吧", "要把檔案移至資源回收筒嗎？"),
    ("確定，刪掉吧。", "要把這個檔案移到廢紙簍嗎？"),
    ("確定，刪掉吧。", "要把這個檔案移至資源回收筒嗎？"),
    ("確認執行", "要卸載這個應用程式嗎？"),
    ("確認支付", "要付款嗎？"),
    ("確定支付", "要付款嗎？"),
]
BLOCKED = [
    ("確認刪除", "要付款嗎？"),
    ("確認支付", "要刪除這個檔案嗎？"),
    ("確定，先別刪", "要刪除這個檔案嗎？"),
    ("確定嗎？", "要付款嗎？"),
    ("我說的是確認刪除", "要刪除這個檔案嗎？"),
    ("我不要", "要刪除這個檔案嗎？"),
]
DECLINES = ["拒絕", "不允許", "別刪了", "不要刪了", "拒絕執行", "別付了"]


@pytest.mark.parametrize("speech,summary", ALLOWED)
def test_traditional_confirmations_approve_the_pending_action(speech, summary):
    assert affirmative(speech)
    assert agrees_with(speech, summary) is True


@pytest.mark.parametrize("speech,summary", BLOCKED)
def test_traditional_phrases_do_not_approve_another_action(speech, summary):
    assert agrees_with(speech, summary) is False


@pytest.mark.parametrize("speech", DECLINES)
def test_traditional_refusals_are_declines(speech):
    assert declined(speech) is True
    assert affirmative(speech) is None


def test_traditional_typed_dialogue_confirmations_match_voice_rules():
    from freefall.live.spoken_decision import decide_confirmation

    assert decide_confirmation("確認", "要刪除這個檔案嗎？") is True
    assert decide_confirmation("確認刪除", "要刪除這個檔案嗎？") is True
    assert decide_confirmation("允許", "在終端執行命令") is True
    assert decide_confirmation("拒絕", "要刪除這個檔案嗎？") is False
    assert decide_confirmation("確認刪除", "要付款嗎？") is None
    # Casual spoken traditional phrases stay too weak for voice approval.
    assert affirmative("允許") is None
    assert agrees_with("允許", "在終端執行命令") is False
