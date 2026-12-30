"""Measure traditional Chinese read-only, history and observer routing (offline)."""

from __future__ import annotations

import argparse
import json

from freefall.stardive.arbiter import BargeInArbiter
from freefall.stardive.intent import is_readonly_intent, references_history, references_previous_answer


def readonly_pairs() -> list[tuple[str, str]]:
    return [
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
    ]


def write_pairs() -> list[tuple[str, str]]:
    return [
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


def history_pairs() -> list[tuple[str, str]]:
    return [
        ("刚才我让你做的任务", "剛才我讓你做的任務"),
        ("上次你打开过那个设置窗口", "上次你打開過那個設定視窗"),
        ("历史任务", "歷史任務"),
        ("再来一次", "再來一次"),
    ]


def previous_pairs() -> list[tuple[str, str]]:
    return [
        ("再详细说明一点", "再詳細說明一點"),
        ("再解释一下", "再解釋一下"),
        ("再说一遍", "再說一遍"),
        ("接着说", "接著說"),
        ("换个说法", "換個說法"),
        ("为什么呢", "為什麼呢"),
    ]


def observer_phrases() -> list[tuple[str, str]]:
    return [
        ("帮我翻译一下这段英文", "幫我翻譯一下這段英文"),
        ("这个按钮在哪里？", "這個按鈕在哪裡？"),
        ("解释一下这个报错是什么意思", "解釋一下這個報錯是什麼意思"),
        ("怎么点击保存", "怎麼點擊儲存"),
        ("怎么打开设置", "怎麼打開設定"),
        ("怎么回复这条消息", "怎麼回覆這條訊息"),
        ("怎么选第一个选项？", "怎麼選第一個選項？"),
        ("这个日期怎么填入？", "這個日期怎麼填入？"),
        ("如何填入日期？", "如何填入日期？"),
        ("请翻译这段描写人物的文字", "請翻譯這段描寫人物的文字"),
        ("怎么写入日期？", "怎麼寫入日期？"),
    ]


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


def _observer(text: str) -> bool:
    decision = _busy(text)
    return decision.branch == "absorb" and decision.reason == "observer" and not decision.cancel_inflight_step


def run() -> dict:
    ro = [(s, t, is_readonly_intent(s), is_readonly_intent(t)) for s, t in readonly_pairs()]
    wr = [(s, t, is_readonly_intent(s), is_readonly_intent(t)) for s, t in write_pairs()]
    hist = [(s, t, references_history(s), references_history(t)) for s, t in history_pairs()]
    prev = [(s, t, references_previous_answer(s), references_previous_answer(t)) for s, t in previous_pairs()]
    obs = [(s, t, _observer(s), _observer(t)) for s, t in observer_phrases()]
    return dict(
        readonly_cases=len(ro),
        simplified_readonly_ok=sum(s_ok for _, _, s_ok, _ in ro),
        traditional_readonly_ok=sum(t_ok for _, _, _, t_ok in ro),
        write_guard_cases=len(wr),
        simplified_write_ok=sum(not s_ok for _, _, s_ok, _ in wr),
        traditional_write_ok=sum(not t_ok for _, _, _, t_ok in wr),
        history_cases=len(hist),
        simplified_history_ok=sum(s_ok for _, _, s_ok, _ in hist),
        traditional_history_ok=sum(t_ok for _, _, _, t_ok in hist),
        previous_cases=len(prev),
        simplified_previous_ok=sum(s_ok for _, _, s_ok, _ in prev),
        traditional_previous_ok=sum(t_ok for _, _, _, t_ok in prev),
        observer_cases=len(obs),
        simplified_observer_ok=sum(s_ok for _, _, s_ok, _ in obs),
        traditional_observer_ok=sum(t_ok for _, _, _, t_ok in obs),
        failures=[dict(kind="readonly", simplified=s, traditional=t) for s, t, s_ok, t_ok in ro if not (s_ok and t_ok)]
        + [dict(kind="write_guard", simplified=s, traditional=t) for s, t, s_ok, t_ok in wr if s_ok or t_ok]
        + [dict(kind="observer", simplified=s, traditional=t) for s, t, s_ok, t_ok in obs if not (s_ok and t_ok)],
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    print(json.dumps(run(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
