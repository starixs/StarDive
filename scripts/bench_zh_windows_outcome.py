"""Measure Traditional Chinese support in Windows activation-only task boundaries."""

from __future__ import annotations

import argparse
import json

from freefall.server.windows_outcome import activation_goal, relative_target


def activation_cases() -> list[dict]:
    return [
        # --- Traditional Chinese standalone activation requests ---
        dict(
            id="trad-start-picture",
            category="activation_trad",
            text="請只啟動系統自帶的畫圖，打開後立即結束，不要點擊或輸入。",
            expected="畫圖",
        ),
        dict(
            id="trad-app-name-clause",
            category="activation_trad",
            text="請啟動應用「試驗台」，應用名稱用中文「試驗台」。保持它在前台，打開成功就結束。",
            expected="試驗台",
        ),
        dict(id="trad-ba-foreground", category="activation_trad", text="把編輯器調到前台", expected="編輯器"),
        dict(id="trad-jiang-foreground", category="activation_trad", text="將編輯器調到前台", expected="編輯器"),
        dict(
            id="trad-open-verbs",
            category="activation_trad",
            text="請開啟系統自帶的計算機，開啟後立即結束。",
            expected="計算機",
        ),
        dict(
            id="trad-output-open-clause",
            category="activation_trad",
            text="請打開畫圖，只輸出 open 畫圖 和 done 一行。",
            expected="畫圖",
        ),
        dict(
            id="trad-switch-return", category="activation_trad", text="請切換到畫圖，切換成功就返回。", expected="畫圖"
        ),
        dict(id="trad-quoted-switch", category="activation_trad", text="請把「畫圖」切換到前台", expected="畫圖"),
        dict(
            id="trad-polite-lead",
            category="activation_trad",
            text="麻煩幫我啟動系統自帶的畫圖，打開後立即結束。",
            expected="畫圖",
        ),
        dict(
            id="trad-only-open-constraints",
            category="activation_trad",
            text="打開畫圖，只打開它，打開成功後就結束。",
            expected="畫圖",
        ),
        # --- Traditional Chinese multi-step, relative and unsafe-boundary guards ---
        dict(id="guard-trad-input", category="guard_trad", text="打開測試工具並輸入 abc", expected=None),
        dict(id="guard-trad-continue", category="guard_trad", text="打開測試工具，接著計算三加四", expected=None),
        dict(id="guard-trad-send", category="guard_trad", text="打開測試工具後發送訊息", expected=None),
        dict(id="guard-trad-click", category="guard_trad", text="打開測試工具後點擊儲存", expected=None),
        dict(id="guard-trad-folder", category="guard_trad", text="打開下載資料夾", expected=None),
        dict(id="guard-trad-ordinal", category="guard_trad", text="請打開第三個影片", expected=None),
        dict(id="guard-trad-measure", category="guard_trad", text="打開第 4 條結果", expected=None),
        dict(id="guard-trad-spatial", category="guard_trad", text="打開右邊的卡片", expected=None),
        dict(id="guard-trad-last", category="guard_trad", text="打開最後一個項目", expected=None),
        dict(id="guard-trad-countdown", category="guard_trad", text="打開倒數第二個結果", expected=None),
        dict(id="guard-trad-webpage", category="guard_trad", text="打開這個網頁", expected=None),
        dict(id="guard-trad-conjunction", category="guard_trad", text="請打開畫圖並輸入 abc", expected=None),
        dict(id="guard-trad-two-actions", category="guard_trad", text="打開畫圖後打開記事本", expected=None),
        dict(id="guard-trad-then-click", category="guard_trad", text="打開畫圖，然後點擊儲存", expected=None),
        dict(id="guard-trad-negated", category="guard_trad", text="不要打開測試工具", expected=None),
        dict(id="guard-trad-switch-workflow", category="guard_trad", text="切到日曆，查看行程", expected=None),
        dict(id="guard-trad-unknown-clause", category="guard_trad", text="打開畫圖，順便寫一封郵件", expected=None),
        dict(id="guard-trad-extra-action", category="guard_trad", text="把畫圖調到前台後截圖", expected=None),
        dict(id="guard-en-ordinal", category="guard_trad", text="open the third item", expected=None),
        # --- Simplified Chinese and English controls that must not change ---
        dict(
            id="control-simp-start",
            category="control",
            text="请只启动系统自带的画图，打开后立即结束，不要点击或输入。",
            expected="画图",
        ),
        dict(
            id="control-simp-app-name",
            category="control",
            text="请启动应用「试验台」，应用名用中文「试验台」。保持它在前台，打开成功就结束。",
            expected="试验台",
        ),
        dict(id="control-simp-foreground", category="control", text="把编辑器调到前台", expected="编辑器"),
        dict(id="control-en-launch", category="control", text="Please launch Test Tool.", expected="Test Tool"),
        dict(id="control-simp-input", category="control", text="打开测试工具并输入 abc", expected=None),
        dict(id="control-simp-folder", category="control", text="打开下载文件夹", expected=None),
        dict(id="control-simp-ordinal", category="control", text="请打开第三个视频", expected=None),
        dict(id="control-simp-measure", category="control", text="打开第 4 条结果", expected=None),
        dict(id="control-simp-spatial", category="control", text="打开右边的卡片", expected=None),
        dict(id="control-simp-message", category="control", text="打开测试工具后发消息", expected=None),
        dict(id="control-en-workflow", category="control", text="open Example and type hello", expected=None),
        dict(id="control-simp-negated", category="control", text="不要打开测试工具", expected=None),
    ]


def relative_cases() -> list[dict]:
    return [
        dict(id="rel-trad-ordinal", category="relative_trad", text="第三個影片", expected=True),
        dict(id="rel-trad-measure", category="relative_trad", text="第 4 條結果", expected=True),
        dict(id="rel-trad-item", category="relative_trad", text="第二項", expected=True),
        dict(id="rel-trad-leftmost", category="relative_trad", text="最左", expected=True),
        dict(id="rel-trad-right", category="relative_trad", text="右邊的卡片", expected=True),
        dict(id="rel-trad-page", category="relative_trad", text="當前頁", expected=True),
        dict(id="rel-trad-list", category="relative_trad", text="列表裡", expected=True),
        dict(id="rel-trad-promoted", category="relative_trad", text="倒數第二個結果", expected=True),
        dict(id="rel-trad-last", category="relative_trad", text="最後一項", expected=True),
        dict(id="rel-trad-literal", category="relative_trad", text="畫圖", expected=False),
        dict(id="rel-trad-app", category="relative_trad", text="記事本", expected=False),
        dict(id="rel-trad-calc", category="relative_trad", text="計算機", expected=False),
        dict(id="rel-control-simp", category="control", text="打开右边的卡片", expected=True),
        dict(id="rel-control-en", category="control", text="Test Tool", expected=False),
    ]


def run() -> dict:
    results = []
    for item in activation_cases():
        actual = activation_goal(item["text"])
        results.append(
            dict(
                id=item["id"],
                category=item["category"],
                text=item["text"],
                expected=item["expected"],
                actual=actual,
                passed=actual == item["expected"],
            )
        )
    for item in relative_cases():
        actual = relative_target(item["text"])
        results.append(
            dict(
                id=item["id"],
                category=item["category"],
                text=item["text"],
                expected=item["expected"],
                actual=actual,
                passed=actual == item["expected"],
            )
        )
    categories = {}
    for category in sorted({r["category"] for r in results}):
        rows = [r for r in results if r["category"] == category]
        categories[category] = dict(total=len(rows), passed=sum(r["passed"] for r in rows))
    summary = {
        "cases": len(results),
        "passed": sum(r["passed"] for r in results),
        "failed": sum(not r["passed"] for r in results),
        "categories": categories,
    }
    return dict(summary=summary, results=results)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    data = run()
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0 if data["summary"]["failed"] == 0 and data["summary"]["cases"] > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
