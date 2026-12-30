"""Measure Traditional Chinese coverage of the hosted Live task rules.

Calls the real `freefall.live.hosted_tasks` helpers (`interaction`,
`explicit_switch`, `standalone_request`) on synthetic text only. No network,
screen, microphone, model or key is used.
"""

from __future__ import annotations

import argparse
import json

from freefall.live.hosted_tasks import explicit_switch, interaction, standalone_request

PROGRESS_PAIRS = (
    ("现在做到哪了？", "現在做到哪了？"),
    ("请问做到哪里了", "請問做到哪裡了"),
    ("告诉我进展如何", "告訴我進展如何"),
    ("进度怎么样了", "進度怎麼樣了"),
    ("进度如何", "進度如何"),
    ("完成了吗", "完成了嗎"),
    ("做完了吗", "做完了嗎"),
)

CLARIFY_PAIRS = (
    ("不是这个，是旁边那个。", "不是這個，是旁邊那個。"),
    ("打开刚才那个文件夹。", "打開剛才那個文件夾。"),
    ("切换到刚才那个文件夹", "切換到剛才那個資料夾"),
    ("切换到另一个窗口", "切換到另一個視窗"),
)

SWITCH_PAIRS = (
    ("请停止", "請停止"),
    ("别做了", "別做了"),
    ("换成微信", "換成微信"),
    ("改为搜索", "改為搜尋"),
    ("请帮我取消", "請幫我取消"),
    ("停下来", "停下來"),
)

STANDALONE_PAIRS = (
    ("打开设置", "打開設定"),
    ("进入设置", "進入設定"),
    ("双击保存", "雙擊儲存"),
    ("点击保存", "點擊儲存"),
    ("点一下保存", "點一下儲存"),
    ("搜索设置", "搜尋設定"),
    ("切换到设置", "切換到設定"),
    ("输入文字", "輸入文字"),
    ("填写内容", "填寫內容"),
    ("发送消息", "發送訊息"),
    ("滚动页面", "滾動頁面"),
    ("选择文件", "選擇檔案"),
    ("关闭窗口", "關閉視窗"),
    ("删除文件", "刪除檔案"),
    ("保存草稿", "儲存草稿"),
    ("导出报告", "匯出報告"),
    ("复制链接", "複製連結"),
    ("撤销操作", "撤銷操作"),
)

GUARD_PAIRS = (
    ("点击", "點擊"),
    ("点一下", "點一下"),
    ("点开", "點開"),
    ("按下", "按下"),
    ("切换到", "切換到"),
    ("点哪个？", "點哪個？"),
    ("点哪个", "點哪個"),
    ("右击哪个", "右擊哪個"),
    ("在列表里点它", "在列表裡點它"),
    ("继续上一次", "繼續上一次"),
    ("在对话框不要点保存", "在對話框不要點保存"),
    ("在列表里点哪个？", "在列表裡點哪個？"),
    ("在对话框输入", "在對話框輸入"),
    ("导出报告失败", "匯出報告失敗"),
    ("删除失败", "刪除失敗"),
)


def run() -> dict:
    rows = []
    for category, pairs, check in (
        ("progress", PROGRESS_PAIRS, lambda text: interaction(text) == "progress"),
        ("clarify", CLARIFY_PAIRS, lambda text: interaction(text) == "clarify_target"),
        ("switch", SWITCH_PAIRS, explicit_switch),
        (
            "standalone",
            STANDALONE_PAIRS,
            lambda text: standalone_request(text, scoped=True) and standalone_request(text),
        ),
        (
            "guards",
            GUARD_PAIRS,
            lambda text: not standalone_request(text, scoped=True),
        ),
    ):
        for lang, index in (("simplified", 0), ("traditional", 1)):
            for pair in pairs:
                text = pair[index]
                rows.append({"category": category, "lang": lang, "text": text, "correct": bool(check(text))})
    summary = {"total": len(rows), "correct": sum(row["correct"] for row in rows)}
    for category in ("progress", "clarify", "switch", "standalone", "guards"):
        for lang in ("simplified", "traditional"):
            selected = [row for row in rows if row["category"] == category and row["lang"] == lang]
            summary[f"{category}_{lang}_correct"] = sum(row["correct"] for row in selected)
            summary[f"{category}_{lang}_total"] = len(selected)
    return {"summary": summary, "rows": rows}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pretty", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run(), ensure_ascii=False, indent=2 if args.pretty else None))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
