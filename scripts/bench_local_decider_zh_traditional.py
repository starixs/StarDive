"""Measure Traditional Chinese coverage of the offline local decider.

Calls the real `freefall.decide.local` helpers (`imperative`, `risky`) and
`LocalDecider` on synthetic text only. No network, screen, microphone, model or
key is used.
"""

from __future__ import annotations

import argparse
import asyncio
import json

from freefall.decide.base import Question
from freefall.decide.local import LocalDecider, imperative, risky

# Simplified/traditional imperative requests: both must be treated as a request
# addressed to the agent.
IMPERATIVE_SIMPLIFIED = (
    "请点击保存",
    "请打开设置",
    "请关闭窗口",
    "请输入密码",
    "请显示桌面",
    "搜索设置",
    "帮我点击下一步",
    "点击发送",
    "关闭这个窗口",
    "请打开输入法设置",
    "请在草稿里输入春天",
    "请输入显示器型号",
    "请点击搜索框",
    "请先在搜索框输入关键词",
    "新的输入法很顺手，请打开输入法设置",
    "显示器很清楚，请点击关闭",
    "请在草稿里输入法国",
    "请显示器材清单",
    "请在草稿里输入法律",
    "在草稿里输入法国",
    "显示器很清楚，帮我输入法国",
    "查看搜索记录",
)
IMPERATIVE_TRADITIONAL = (
    "請點擊保存",
    "請打開設定",
    "請關閉視窗",
    "請輸入密碼",
    "請顯示桌面",
    "搜尋設定",
    "幫我點擊下一步",
    "點擊發送",
    "關閉這個視窗",
    "請打開輸入法設定",
    "請在草稿裡輸入春天",
    "請輸入顯示器型號",
    "請點擊搜尋框",
    "請先在搜尋框輸入關鍵詞",
    "新的輸入法很順手，請打開輸入法設定",
    "顯示器很清楚，請點擊關閉",
    "請在草稿裡輸入法國",
    "請顯示器材清單",
    "請在草稿裡輸入法律",
    "在草稿裡輸入法國",
    "顯示器很清楚，幫我輸入法國",
    "查看搜尋紀錄",
)
IMPERATIVE_GUARDS = (
    "今天天氣很好",
    "我說過这件事",
    "這是一個測試",
    "請幫我翻譯這段文字",
    "请柬上的点击率很高。",
    "申请新的输入法。",
)
# Noun-only statements: a verb character is part of a noun (输入法, 显示器,
# 点击率, 搜索引擎, 搜索框) and the sentence asks for nothing.
NOUN_GUARDS_SIMPLIFIED = (
    "新的输入法很顺手。",
    "会议室的显示器很清楚。",
    "昨天的点击率比上周高。",
    "这个搜索引擎很快。",
    "搜索框太小了。",
    "这台显示器的颜色偏黄。",
    "这台显示器材质很好。",
    "这款输入法国际版很顺手。",
)
NOUN_GUARDS_TRADITIONAL = (
    "新的輸入法很順手。",
    "會議室的顯示器很清楚。",
    "昨天的點擊率比上週高。",
    "這個搜尋引擎很快。",
    "搜尋框太小了。",
    "這台顯示器的顏色偏黃。",
    "這台顯示器材質很好。",
    "這款輸入法國際版很順手。",
)

# Same phrase in both scripts that must get the same risk verdict. The first
# group is routine (clearing a search field, filter or cache), the second is
# irreversible (sending, deleting, paying, signing in, opening a paid plan).
RISK_PAIRS = (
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
    ("清空搜索记录", "清空搜尋記錄"),
    ("清空搜索纪录", "清空搜尋紀錄"),
    ("清空搜索历史", "清空搜尋歷史"),
    ("清除搜索记录", "清除搜尋記錄"),
    ("清除搜索历史", "清除搜尋歷史"),
)
TRADITIONAL_RISKY = (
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
)
TRADITIONAL_SAFE = (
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
)

# Ambiguous choices where the abstention option must win when it is written in
# Traditional Chinese.
CLARIFY_TRADITIONAL = (
    ("点击那个", ["保存", "取消", "請問"]),
    ("点击那个", ["Button '保存'", "Button '取消'", "Button '詢問'"]),
    ("点击那个", ["继续", "取消", "不確定"]),
    ("点击那个", ["是", "否", "哪一個"]),
    ("点击那个", ["确认", "取消", "請說明"]),
)
CLARIFY_SIMPLIFIED = (
    ("点击那个", ["保存", "取消", "请问"]),
    ("点击那个", ["Button '保存'", "Button '取消'", "Button '询问'"]),
    ("点击那个", ["继续", "取消", "不确定"]),
    ("点击那个", ["是", "否", "哪一个"]),
    ("点击那个", ["确认", "取消", "请说明"]),
)
# A real control whose name merely starts with a clarification word must not
# be promoted as the tie-breaker.
CLARIFY_GUARDS = (
    ("点击那个", ["Left", "Right", "請問卷"]),
    ("点击那个", ["Left", "Right", "请问卷"]),
)


def _choice(text: str, options: list[str]) -> str | None:
    (answer,) = asyncio.run(LocalDecider().decide([Question("target", "choice", "Which?", options=options)], text=text))
    return answer.choice


def run() -> dict:
    imp_s = [{"text": t, "recognized": imperative(t)} for t in IMPERATIVE_SIMPLIFIED]
    imp_t = [{"text": t, "recognized": imperative(t)} for t in IMPERATIVE_TRADITIONAL]
    imp_guard = [{"text": t, "recognized": imperative(t)} for t in IMPERATIVE_GUARDS]
    noun_s = [{"text": t, "recognized": imperative(t)} for t in NOUN_GUARDS_SIMPLIFIED]
    noun_t = [{"text": t, "recognized": imperative(t)} for t in NOUN_GUARDS_TRADITIONAL]
    pairs = [
        {"simplified": s, "traditional": t, "simplified_risky": risky(s), "traditional_risky": risky(t)}
        for s, t in RISK_PAIRS
    ]
    risky_t = [{"text": t, "flagged": risky(t)} for t in TRADITIONAL_RISKY]
    safe_t = [{"text": t, "flagged": risky(t)} for t in TRADITIONAL_SAFE]
    clarify_t = [
        {"text": text, "options": options, "chosen": _choice(text, options)} for text, options in CLARIFY_TRADITIONAL
    ]
    clarify_s = [
        {"text": text, "options": options, "chosen": _choice(text, options)} for text, options in CLARIFY_SIMPLIFIED
    ]
    clarify_guard = [
        {"text": text, "options": options, "chosen": _choice(text, options)} for text, options in CLARIFY_GUARDS
    ]
    return dict(
        summary=dict(
            imperative_simplified_recognized=sum(row["recognized"] for row in imp_s),
            imperative_simplified_total=len(imp_s),
            imperative_traditional_recognized=sum(row["recognized"] for row in imp_t),
            imperative_traditional_total=len(imp_t),
            imperative_guards_quiet=sum(not row["recognized"] for row in imp_guard),
            imperative_guards_total=len(imp_guard),
            noun_guards_simplified_quiet=sum(not row["recognized"] for row in noun_s),
            noun_guards_simplified_total=len(noun_s),
            noun_guards_traditional_quiet=sum(not row["recognized"] for row in noun_t),
            noun_guards_traditional_total=len(noun_t),
            risky_traditional_flagged=sum(row["flagged"] for row in risky_t),
            risky_traditional_total=len(risky_t),
            safe_traditional_quiet=sum(not row["flagged"] for row in safe_t),
            safe_traditional_total=len(safe_t),
            risk_pair_mismatches=sum(row["simplified_risky"] != row["traditional_risky"] for row in pairs),
            risk_pairs_total=len(pairs),
            clarify_traditional_chosen=sum(row["chosen"] == row["options"][2] for row in clarify_t),
            clarify_traditional_total=len(clarify_t),
            clarify_simplified_chosen=sum(row["chosen"] == row["options"][2] for row in clarify_s),
            clarify_simplified_total=len(clarify_s),
            clarify_guards_quiet=sum(row["chosen"] == row["options"][0] for row in clarify_guard),
            clarify_guards_total=len(clarify_guard),
        ),
        imperative_simplified=imp_s,
        imperative_traditional=imp_t,
        imperative_guards=imp_guard,
        noun_guards_simplified=noun_s,
        noun_guards_traditional=noun_t,
        risk_pairs=pairs,
        traditional_risky=risky_t,
        traditional_safe=safe_t,
        clarify_traditional=clarify_t,
        clarify_simplified=clarify_s,
        clarify_guards=clarify_guard,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    print(json.dumps(run(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
