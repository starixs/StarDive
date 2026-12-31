"""Traditional Chinese coverage in the offline local decider.

The risk lists already covered the highest-risk actions in Traditional Chinese,
but imperative recognition, the abstention option of a tied choice and the
routine clearing phrases only knew simplified forms: a Traditional request was
not read as addressed to the agent, a Traditional abstention option lost a tie
to the first control, and clearing a Traditional search box asked for the same
confirmation as deleting a file.
"""

from __future__ import annotations

import asyncio

import pytest

from freefall.decide.base import Question
from freefall.decide.local import LocalDecider, imperative, risky

IMPERATIVE_PAIRS = (
    ("请点击保存", "請點擊保存"),
    ("请打开设置", "請打開設定"),
    ("请关闭窗口", "請關閉視窗"),
    ("请输入密码", "請輸入密碼"),
    ("请显示桌面", "請顯示桌面"),
    ("搜索设置", "搜尋設定"),
    ("帮我点击下一步", "幫我點擊下一步"),
    ("点击发送", "點擊發送"),
    ("关闭这个窗口", "關閉這個視窗"),
    ("请打开输入法设置", "請打開輸入法設定"),
    ("请在草稿里输入春天", "請在草稿裡輸入春天"),
    ("请输入显示器型号", "請輸入顯示器型號"),
    ("请点击搜索框", "請點擊搜尋框"),
    ("请先在搜索框输入关键词", "請先在搜尋框輸入關鍵詞"),
    ("新的输入法很顺手，请打开输入法设置", "新的輸入法很順手，請打開輸入法設定"),
    ("显示器很清楚，请点击关闭", "顯示器很清楚，請點擊關閉"),
    ("请在草稿里输入法国", "請在草稿裡輸入法國"),
    ("请显示器材清单", "請顯示器材清單"),
    ("请在草稿里输入法律", "請在草稿裡輸入法律"),
)

# Statements that merely name a thing containing an imperative verb: the noun
# (输入法, 显示器, 点击率, 搜索引擎, 搜索框) is background speech, not a request.
NOUN_ONLY_PAIRS = (
    ("新的输入法很顺手。", "新的輸入法很順手。"),
    ("会议室的显示器很清楚。", "會議室的顯示器很清楚。"),
    ("昨天的点击率比上周高。", "昨天的點擊率比上週高。"),
    ("这个搜索引擎很快。", "這個搜尋引擎很快。"),
    ("搜索框太小了。", "搜尋框太小了。"),
    ("这台显示器的颜色偏黄。", "這台顯示器的顏色偏黃。"),
    ("这台显示器材质很好。", "這台顯示器材質很好。"),
    ("这款输入法国际版很顺手。", "這款輸入法國際版很順手。"),
)


def choice(text: str, options: list[str]) -> str | None:
    question = Question("target", "choice", "Which?", options=options)
    (answer,) = asyncio.run(LocalDecider().decide([question], text=text))
    return answer.choice


@pytest.mark.parametrize("simplified,traditional", IMPERATIVE_PAIRS)
def test_traditional_chinese_imperative_requests_are_addressed_to_the_agent(simplified, traditional):
    q = Question("addressed_to_agent", "predicate", "Is this for the agent?")
    for text in (simplified, traditional):
        assert imperative(text)
        assert asyncio.run(LocalDecider().decide([q], text=text))[0].probability == 0.85


@pytest.mark.parametrize("simplified,traditional", NOUN_ONLY_PAIRS)
def test_noun_containing_an_imperative_verb_stays_background_speech(simplified, traditional):
    q = Question("addressed_to_agent", "predicate", "Is this for the agent?")
    for text in (simplified, traditional):
        assert not imperative(text)
        assert asyncio.run(LocalDecider().decide([q], text=text))[0].probability == 0.3


@pytest.mark.parametrize(
    "text",
    ["今天天氣很好", "我說過这件事", "這是一個測試", "請幫我翻譯這段文字", "请柬上的点击率很高。", "申请新的输入法。"],
)
def test_traditional_chinese_background_sentences_stay_unaddressed(text):
    q = Question("addressed_to_agent", "predicate", "Is this for the agent?")
    assert not imperative(text)
    assert asyncio.run(LocalDecider().decide([q], text=text))[0].probability == 0.3


@pytest.mark.parametrize(
    "options",
    [
        ["保存", "取消", "請問"],
        ["Button '保存'", "Button '取消'", "Button '詢問'"],
        ["继续", "取消", "不確定"],
        ["是", "否", "哪一個"],
        ["确认", "取消", "請說明"],
    ],
)
def test_traditional_chinese_abstention_option_wins_a_tied_choice(options):
    assert choice("点击那个", options) == options[2]


@pytest.mark.parametrize("clarify", ["请问", "請問"])
def test_clarification_word_does_not_promote_a_real_control(clarify):
    assert choice("点击那个", ["Left", "Right", f"{clarify}卷"]) == "Left"


@pytest.mark.parametrize(
    "traditional",
    [
        "卸載應用",
        "刪除帳號",
        "購買",
        "付款",
        "發布",
        "轉帳",
        "提交",
        "登入",
        "密碼",
        "退訂",
        "取消訂閱",
        "下單",
        "移除",
        "結算",
        "結帳",
        "充值",
        "匯款",
        "打款",
        "扣款",
        "續費",
        "銀行卡",
        "註銷帳號",
        "格式化磁碟",
        "回覆郵件",
        "轉發消息",
        "驗證碼",
        "私鑰",
        "發出郵件",
        "作廢",
        "助記詞",
        "密鑰",
        "卡號",
        "安全碼",
        "借錢",
        "還錢",
        "登錄帳號",
        "立即開通",
        "開通會員",
        "開通免密",
    ],
)
def test_traditional_chinese_risky_actions_still_score_high(traditional):
    assert risky(traditional)


@pytest.mark.parametrize(
    "traditional",
    [
        "清空搜尋",
        "清空篩選",
        "清空過濾",
        "清空輸入",
        "清空條件",
        "清除搜尋",
        "清除篩選",
        "清除過濾",
        "清除快取",
        "查看登錄檔",
        "查看買入價",
        "查看提現記錄",
    ],
)
def test_traditional_chinese_routine_phrases_stay_quiet(traditional):
    assert not risky(traditional)


@pytest.mark.parametrize(
    "simplified,traditional",
    [
        ("清空搜索记录", "清空搜尋記錄"),
        ("清空搜索纪录", "清空搜尋紀錄"),
        ("清空搜索历史", "清空搜尋歷史"),
        ("清除搜索记录", "清除搜尋記錄"),
        ("清除搜索历史", "清除搜尋歷史"),
        ("清除搜索纪录", "清除搜尋紀錄"),
    ],
)
def test_clearing_saved_search_history_asks_for_confirmation(simplified, traditional):
    assert risky(simplified)
    assert risky(traditional)


@pytest.mark.parametrize(
    "text",
    [
        "在草稿里输入法国",
        "显示器很清楚，帮我输入法国",
        "查看搜索记录",
        "在草稿裡輸入法國",
        "顯示器很清楚，幫我輸入法國",
        "查看搜尋紀錄",
    ],
)
def test_imperatives_without_a_sentence_initial_lead_stay_addressed_to_the_agent(text):
    assert imperative(text)


@pytest.mark.parametrize(
    "simplified,traditional",
    [
        ("清空搜索", "清空搜尋"),
        ("清空筛选", "清空篩選"),
        ("清空过滤", "清空過濾"),
        ("清空输入", "清空輸入"),
        ("清空条件", "清空條件"),
        ("清除搜索", "清除搜尋"),
        ("清除筛选", "清除篩選"),
        ("清除过滤", "清除過濾"),
        ("清除缓存", "清除快取"),
        ("清除格式", "清除格式"),
        ("清空回收站", "清空回收站"),
        ("清除记录", "清除記錄"),
        ("清空历史", "清空歷史"),
        ("发送邮件", "發送郵件"),
        ("删除账号", "刪除帳號"),
        ("购买", "購買"),
        ("付款", "付款"),
        ("发布", "發布"),
        ("转账", "轉帳"),
        ("提交", "提交"),
        ("登录", "登入"),
        ("密码", "密碼"),
        ("退订", "退訂"),
        ("取消订阅", "取消訂閱"),
        ("下单", "下單"),
        ("移除", "移除"),
        ("结算", "結算"),
        ("结账", "結帳"),
        ("充值", "充值"),
        ("提现记录", "提現記錄"),
        ("汇款", "匯款"),
        ("打款", "打款"),
        ("扣款", "扣款"),
        ("续费", "續費"),
        ("立即开通", "立即開通"),
        ("开通会员", "開通會員"),
        ("银行卡", "銀行卡"),
        ("卡号", "卡號"),
        ("安全码", "安全碼"),
        ("作废", "作廢"),
        ("发出", "發出"),
        ("密钥", "密鑰"),
        ("私钥", "私鑰"),
        ("验证码", "驗證碼"),
        ("助记词", "助記詞"),
        ("借钱", "借錢"),
        ("还钱", "還錢"),
        ("登录账号", "登錄帳號"),
        ("开通免密", "開通免密"),
        ("注销账号", "註銷帳號"),
        ("卸载应用", "卸載應用"),
        ("格式化磁盘", "格式化磁碟"),
        ("回复邮件", "回覆郵件"),
        ("转发消息", "轉發消息"),
    ],
)
def test_simplified_and_traditional_phrases_get_the_same_risk_verdict(simplified, traditional):
    assert risky(simplified) == risky(traditional), (simplified, traditional)
