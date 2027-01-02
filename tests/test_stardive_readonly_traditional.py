"""Traditional Chinese read-only, history and follow-up intent routing."""

from __future__ import annotations

import pytest

from freefall.stardive.arbiter import BargeInArbiter
from freefall.stardive.intent import is_readonly_intent, references_history, references_previous_answer

READ_ONLY_PAIRS = [
    ("帮我翻译一下这段英文", "幫我翻譯一下這段英文"),
    ("把屏幕上的报错翻译成中文", "把螢幕上的報錯翻譯成中文"),
    ("给我提个词", "給我提個詞"),
    ("这条消息怎么回复比较合适", "這條訊息怎麼回覆比較合適"),
    ("解释一下这个报错是什么意思", "解釋一下這個報錯是什麼意思"),
    ("为什么提交失败了", "為什麼提交失敗了"),
    ("怎么导出成 PDF", "怎麼匯出成 PDF"),
    ("如何打开开发者选项", "如何打開開發者選項"),
    ("指出保存按钮在哪里", "指出儲存按鈕在哪裡"),
    ("把输入框圈出来", "把輸入框圈出來"),
    ("保存按钮在哪", "儲存按鈕在哪"),
    ("别替我点，告诉我怎么操作", "別替我點，告訴我怎麼操作"),
    ("不要点确定，先解释一下这个弹窗", "不要點確定，先解釋一下這個彈窗"),
    ("请勿发送", "請勿傳送"),
    ("别按下回车", "別按下Enter"),
    ("请不要点击发送", "請不要點擊傳送"),
    ("怎么点关闭", "怎麼點關閉"),
    ("先别点那个发送", "先別點那個傳送"),
    ("只看不动，帮我看下这段日志", "只看不動，幫我看下這段日誌"),
    ("不要操作电脑，先看下这个页面", "不要操作電腦，先看下這個頁面"),
    ("总结一下屏幕画面", "總結一下螢幕畫面"),
    ("这个按钮在哪里？", "這個按鈕在哪裡？"),
    ("帮我圈出来", "幫我圈出來"),
    ("这是什么意思", "這是什麼意思"),
    ("只读模式", "只讀模式"),
    ("先向我确认再继续", "先向我確認再繼續"),
    ("告诉我你在看什么，做个概括", "告訴我你在看什麼，做個概括"),
    ("描述一下当前屏幕上的内容", "描述一下當前螢幕上的內容"),
    ("删除前跟我确认一下", "刪除前跟我確認一下"),
    ("不要碰任何控件，念一下发送人", "不要碰任何控件，唸一下傳送人"),
    ("怎么选第一个选项？", "怎麼選第一個選項？"),
    ("这个日期怎么填入？", "這個日期怎麼填入？"),
    ("如何填入日期？", "如何填入日期？"),
    ("请翻译这段描写人物的文字", "請翻譯這段描寫人物的文字"),
    ("看起来有一点暗", "看起來有一點暗"),
]
SEARCH_BOX_ERROR_PAIRS = [("搜索框出现了错误", "搜尋框出現了錯誤")]


@pytest.mark.parametrize("simplified,traditional", SEARCH_BOX_ERROR_PAIRS)
def test_search_box_error_is_not_readonly_intent(simplified: str, traditional: str):
    assert is_readonly_intent(simplified) is False
    assert is_readonly_intent(traditional) is False


WRITE_PAIRS = [
    ("把译文写进输入框", "把譯文寫進輸入框"),
    ("翻译并粘贴到聊天框里", "翻譯並貼上到聊天框裡"),
    ("把译文发给张三", "把譯文發給張三"),
    ("帮我打开 Safari", "幫我打開 Safari"),
    ("帮我输入 hello world", "幫我輸入 hello world"),
    ("帮我点确定", "幫我點確定"),
    ("点击保存按钮", "點擊儲存按鈕"),
    ("往下滚动一点", "往下捲動一點"),
    ("按回车", "按Enter"),
    ("不对，不要点取消，点确定", "不對，不要點取消，點確定"),
    ("先翻译一下，然后帮我点发送", "先翻譯一下，然後幫我點傳送"),
    ("帮我导出月报", "幫我匯出月報"),
    ("不要点发送，先保存草稿", "不要點傳送，先儲存草稿"),
    ("请勿删除，改成点击保存", "請勿刪除，改成點擊儲存"),
    ("先别点提交，打开草稿箱", "先別點提交，打開草稿箱"),
    ("发送人员名单给同事", "傳送人員名單給同事"),
    ("按类别导出", "按類別匯出"),
    ("把类别切换成产品", "把類別切換成產品"),
    ("将级别输入到表格", "將級別輸入到表格"),
    ("把币别填写到列表", "把幣別填寫到列表"),
    ("请在草稿里输入法国", "請在草稿裡輸入法國"),
    ("先总结一下当前页面，再写入笔记", "先總結一下當前頁面，再寫入筆記"),
]


@pytest.mark.parametrize("simplified,traditional", READ_ONLY_PAIRS)
def test_traditional_readonly_matches_simplified(simplified, traditional):
    assert is_readonly_intent(simplified) is True
    assert is_readonly_intent(traditional) is True


@pytest.mark.parametrize("simplified,traditional", WRITE_PAIRS)
def test_traditional_write_requests_are_not_readonly(simplified, traditional):
    assert is_readonly_intent(simplified) is False
    assert is_readonly_intent(traditional) is False


@pytest.mark.parametrize(
    "text",
    [
        "刚才我让你做的任务",
        "剛才我讓你做的任務",
        "上次你打开过那个设置窗口",
        "上次你打開過那個設定視窗",
        "历史任务",
        "歷史任務",
        "再来一次",
        "再來一次",
    ],
)
def test_traditional_history_references(text):
    assert references_history(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "再详细说明一点",
        "再詳細說明一點",
        "再解释一下",
        "再解釋一下",
        "再说一遍",
        "再說一遍",
        "接着说",
        "接著說",
        "换个说法",
        "換個說法",
        "为什么呢",
        "為什麼呢",
    ],
)
def test_traditional_previous_answer_followups(text):
    assert references_previous_answer(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "今天的任务清单",
        "今天的任務清單",
        "打開設定並儲存檔案",
        "詳細說明一下這個文件",
        "详细说明一下这个文件",
    ],
)
def test_traditional_history_and_followup_guards(text):
    assert references_history(text) is False
    assert references_previous_answer(text) is False


def _busy(text: str):
    return BargeInArbiter().decide(
        text,
        is_busy=True,
        has_active_goal=True,
        pending_ask_options=(),
        epoch=3,
        speech_ts=2,
        frame_ts=1,
    )


@pytest.mark.parametrize(
    "text",
    [
        "幫我翻譯一下這段英文",
        "這個按鈕在哪裡？",
        "解釋一下這個報錯是什麼意思",
        "怎麼點擊儲存",
        "怎麼打開設定",
        "怎麼回覆這條訊息",
        "怎么选第一个选项？",
        "這個日期怎麼填入？",
        "如何填入日期？",
        "请翻译这段描写人物的文字",
        "怎麼寫入日期？",
        "怎麼選第一個選項？",
    ],
)
def test_traditional_observer_phrases_do_not_steer_or_cancel(text):
    decision = _busy(text)
    assert decision.branch == "absorb"
    assert decision.reason == "observer"
    assert decision.cancel_inflight_step is False
