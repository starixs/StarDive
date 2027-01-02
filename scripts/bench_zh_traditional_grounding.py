"""Measure Traditional Chinese grounding in the live AX resolver.

Calls the real `freefall.live.match_ax` on synthetic accessibility tables only.
No network, screen, microphone, model or desktop action is involved.
"""

from __future__ import annotations

import argparse
import json

from freefall.live import match_ax
from freefall.live.resolve import Ambiguous


def el(role: str, title: str, x: int, y: int, w: int = 80, h: int = 24) -> dict:
    return {"role": role, "title": title, "x": x, "y": y, "w": w, "h": h}


def outcome(target: str, candidates: list[dict]):
    result = match_ax(target, candidates)
    if result is None:
        return None
    if isinstance(result, Ambiguous):
        return "ambiguous"
    return (result[0]["role"], result[0]["title"])


def _expect(role: str, title: str) -> tuple[str, str]:
    return (role, title)


# (category, simplified target, traditional target, simplified candidates,
#  traditional candidates, simplified expected, traditional expected)
CASES: tuple[tuple, ...] = (
    (
        "role",
        "点击搜索输入框",
        "請點擊搜尋輸入框",
        [el("AXTextField", "搜索", 10, 10), el("AXButton", "搜索", 300, 10)],
        [el("AXTextField", "搜尋", 10, 10), el("AXButton", "搜尋", 300, 10)],
        _expect("AXTextField", "搜索"),
        _expect("AXTextField", "搜尋"),
    ),
    (
        "role",
        "点击搜索按钮",
        "點擊搜尋按鈕",
        [el("AXTextField", "搜索", 10, 10), el("AXButton", "搜索", 300, 10)],
        [el("AXTextField", "搜尋", 10, 10), el("AXButton", "搜尋", 300, 10)],
        _expect("AXButton", "搜索"),
        _expect("AXButton", "搜尋"),
    ),
    (
        "role",
        "点击下载按钮",
        "點擊下載按鈕",
        [el("AXLink", "取消下载", 0, 0), el("AXButton", "下载", 300, 0)],
        [el("AXLink", "取消下載", 0, 0), el("AXButton", "下載", 300, 0)],
        _expect("AXButton", "下载"),
        _expect("AXButton", "下載"),
    ),
    (
        "role",
        "点击同意复选框",
        "點擊同意核取方塊",
        [el("AXButton", "同意", 0, 0), el("AXCheckBox", "同意", 300, 0)],
        [el("AXButton", "同意", 0, 0), el("AXCheckBox", "同意", 300, 0)],
        _expect("AXCheckBox", "同意"),
        _expect("AXCheckBox", "同意"),
    ),
    (
        "role",
        "点击设置标签页",
        "點擊設定標籤頁",
        [el("AXButton", "设置", 0, 0), el("AXTab", "设置", 300, 0)],
        [el("AXButton", "設定", 0, 0), el("AXTab", "設定", 300, 0)],
        _expect("AXTab", "设置"),
        _expect("AXTab", "設定"),
    ),
    (
        "role",
        "点击说明链接",
        "點擊說明連結",
        [el("AXButton", "说明", 0, 0), el("AXLink", "说明", 300, 0)],
        [el("AXButton", "說明", 0, 0), el("AXLink", "說明", 300, 0)],
        _expect("AXLink", "说明"),
        _expect("AXLink", "說明"),
    ),
    (
        "role",
        "点击选项单选框",
        "點擊選項單選框",
        [el("AXCheckBox", "选项", 0, 0), el("AXRadioButton", "选项", 300, 0)],
        [el("AXCheckBox", "選項", 0, 0), el("AXRadioButton", "選項", 300, 0)],
        _expect("AXRadioButton", "选项"),
        _expect("AXRadioButton", "選項"),
    ),
    (
        "role",
        "点击语言下拉框",
        "點擊語言下拉選單",
        [el("AXButton", "语言", 0, 0), el("AXPopUpButton", "语言", 300, 0)],
        [el("AXButton", "語言", 0, 0), el("AXPopUpButton", "語言", 300, 0)],
        _expect("AXPopUpButton", "语言"),
        _expect("AXPopUpButton", "語言"),
    ),
    (
        "role",
        "点击新建菜单项",
        "點擊新增選單項目",
        [el("AXButton", "新建", 0, 0), el("AXMenuItem", "新建", 300, 0)],
        [el("AXButton", "新增", 0, 0), el("AXMenuItem", "新增", 300, 0)],
        _expect("AXMenuItem", "新建"),
        _expect("AXMenuItem", "新增"),
    ),
    (
        "role",
        "点击文件菜单",
        "點擊檔案選單",
        [el("AXButton", "文件", 0, 0), el("AXMenuButton", "文件", 300, 0)],
        [el("AXButton", "檔案", 0, 0), el("AXMenuButton", "檔案", 300, 0)],
        _expect("AXMenuButton", "文件"),
        _expect("AXMenuButton", "檔案"),
    ),
)


def _rows(title: str, count: int) -> list[dict]:
    rows = [el("AXButton", f"{title} {i}", 10, i * 30) for i in range(1, count + 1)]
    return rows[::-1]


ORDINAL_CASES: tuple[tuple, ...] = (
    (
        "ordinal",
        "第三个结果",
        "第三個結果",
        _rows("结果", 6),
        _rows("結果", 6),
        _expect("AXButton", "结果 3"),
        _expect("AXButton", "結果 3"),
    ),
    (
        "ordinal",
        "倒数第二个结果",
        "倒數第二個結果",
        _rows("结果", 6),
        _rows("結果", 6),
        _expect("AXButton", "结果 5"),
        _expect("AXButton", "結果 5"),
    ),
    (
        "ordinal",
        "最后一个结果",
        "最後一個結果",
        _rows("结果", 6),
        _rows("結果", 6),
        _expect("AXButton", "结果 6"),
        _expect("AXButton", "結果 6"),
    ),
    (
        "ordinal",
        "首个结果",
        "首個結果",
        _rows("结果", 6),
        _rows("結果", 6),
        _expect("AXButton", "结果 1"),
        _expect("AXButton", "結果 1"),
    ),
    (
        "ordinal",
        "点击第四个结果",
        "點擊第四個結果",
        _rows("结果", 6),
        _rows("結果", 6),
        _expect("AXButton", "结果 4"),
        _expect("AXButton", "結果 4"),
    ),
    (
        "ordinal",
        "第2个结果",
        "第2個結果",
        _rows("结果", 6),
        _rows("結果", 6),
        _expect("AXButton", "结果 2"),
        _expect("AXButton", "結果 2"),
    ),
    (
        "ordinal",
        "第十二个结果",
        "第十二個結果",
        _rows("结果", 12),
        _rows("結果", 12),
        _expect("AXButton", "结果 12"),
        _expect("AXButton", "結果 12"),
    ),
)


def _corners(title: str) -> list[dict]:
    return [
        el("AXButton", title, 0, 0),
        el("AXButton", title, 300, 0),
        el("AXButton", title, 10, 200),
        el("AXButton", title, 300, 200),
    ]


SPATIAL_CASES: tuple[tuple, ...] = (
    (
        "spatial",
        "右下角的关闭按钮",
        "右下角的關閉按鈕",
        _corners("关闭"),
        _corners("關閉"),
        _expect("AXButton", "关闭"),
        _expect("AXButton", "關閉"),
    ),
    (
        "spatial",
        "右上角的关闭按钮",
        "右上角的關閉按鈕",
        _corners("关闭"),
        _corners("關閉"),
        _expect("AXButton", "关闭"),
        _expect("AXButton", "關閉"),
    ),
    (
        "spatial",
        "左下角的关闭按钮",
        "左下角的關閉按鈕",
        _corners("关闭"),
        _corners("關閉"),
        _expect("AXButton", "关闭"),
        _expect("AXButton", "關閉"),
    ),
    (
        "spatial",
        "左上角的关闭按钮",
        "左上角的關閉按鈕",
        _corners("关闭"),
        _corners("關閉"),
        _expect("AXButton", "关闭"),
        _expect("AXButton", "關閉"),
    ),
    (
        "spatial",
        "请点击右下角的关闭按钮",
        "請點擊右下角的關閉按鈕",
        _corners("关闭"),
        _corners("關閉"),
        _expect("AXButton", "关闭"),
        _expect("AXButton", "關閉"),
    ),
    (
        "spatial",
        "点击这个右上角的关闭按钮",
        "點擊這個右上角的關閉按鈕",
        _corners("关闭"),
        _corners("關閉"),
        _expect("AXButton", "关闭"),
        _expect("AXButton", "關閉"),
    ),
    (
        "spatial",
        "最右边的关闭按钮",
        "最右邊的關閉按鈕",
        [el("AXButton", "关闭", 0, 0), el("AXButton", "关闭", 300, 0), el("AXButton", "关闭", 10, 200)],
        [el("AXButton", "關閉", 0, 0), el("AXButton", "關閉", 300, 0), el("AXButton", "關閉", 10, 200)],
        _expect("AXButton", "关闭"),
        _expect("AXButton", "關閉"),
    ),
    (
        "spatial",
        "最下面的关闭按钮",
        "最下面的關閉按鈕",
        [el("AXButton", "关闭", 0, 0), el("AXButton", "关闭", 300, 0), el("AXButton", "关闭", 10, 200)],
        [el("AXButton", "關閉", 0, 0), el("AXButton", "關閉", 300, 0), el("AXButton", "關閉", 10, 200)],
        _expect("AXButton", "关闭"),
        _expect("AXButton", "關閉"),
    ),
)

PREFIX_CASES: tuple[tuple, ...] = (
    (
        "prefix",
        "点击蓝色的保存按钮",
        "點擊藍色的儲存按鈕",
        [el("AXButton", "取消保存", 0, 0), el("AXButton", "保存", 300, 0)],
        [el("AXButton", "取消儲存", 0, 0), el("AXButton", "儲存", 300, 0)],
        _expect("AXButton", "保存"),
        _expect("AXButton", "儲存"),
    ),
    (
        "prefix",
        "请帮我点击保存按钮",
        "請幫我點擊儲存按鈕",
        [el("AXButton", "取消保存", 0, 0), el("AXButton", "保存", 300, 0)],
        [el("AXButton", "取消儲存", 0, 0), el("AXButton", "儲存", 300, 0)],
        _expect("AXButton", "保存"),
        _expect("AXButton", "儲存"),
    ),
    (
        "prefix",
        "点击复制链接",
        "點擊複製連結",
        [el("AXMenuItem", "复制", 10, 50, 144, 28), el("AXMenuItem", "复制链接", 10, 100, 144, 28)],
        [el("AXMenuItem", "複製", 10, 50, 144, 28), el("AXMenuItem", "複製連結", 10, 100, 144, 28)],
        _expect("AXMenuItem", "复制链接"),
        _expect("AXMenuItem", "複製連結"),
    ),
    (
        "prefix",
        "按下保存按钮",
        "按下儲存按鈕",
        [el("AXButton", "取消保存", 0, 0), el("AXButton", "保存", 300, 0)],
        [el("AXButton", "取消儲存", 0, 0), el("AXButton", "儲存", 300, 0)],
        _expect("AXButton", "保存"),
        _expect("AXButton", "儲存"),
    ),
    (
        "prefix",
        "点击复制链接。",
        "點擊複製連結。",
        [el("AXMenuItem", "复制", 10, 50, 144, 28), el("AXMenuItem", "复制链接", 10, 100, 144, 28)],
        [el("AXMenuItem", "複製", 10, 50, 144, 28), el("AXMenuItem", "複製連結", 10, 100, 144, 28)],
        _expect("AXMenuItem", "复制链接"),
        _expect("AXMenuItem", "複製連結"),
    ),
)

GUARD_CASES: tuple[tuple, ...] = (
    (
        "guard",
        "点击删除保存按钮",
        "點擊刪除儲存按鈕",
        [el("AXButton", "保存", 300, 0)],
        [el("AXButton", "儲存", 300, 0)],
    ),
    ("guard", "第五个结果", "第五個結果", _rows("结果", 2), _rows("結果", 2)),
    ("guard", "最右边的关闭按钮", "最右邊的關閉按鈕", _corners("关闭"), _corners("關閉")),
    (
        "guard",
        "点击搜索",
        "點擊搜尋",
        [el("AXTextField", "搜索", 10, 10), el("AXButton", "搜索", 300, 10)],
        [el("AXTextField", "搜尋", 10, 10), el("AXButton", "搜尋", 300, 10)],
    ),
    (
        "guard",
        "点击保存按钮",
        "點擊儲存按鈕",
        [el("AXLink", "取消保存", 0, 0)],
        [el("AXLink", "取消儲存", 0, 0)],
    ),
    (
        "guard",
        "点击复制链接",
        "點擊複製連結",
        [el("AXMenuItem", "复制链接", 10, 50, 144, 28), el("AXLink", "复制链接", 10, 100, 144, 28)],
        [el("AXMenuItem", "複製連結", 10, 50, 144, 28), el("AXLink", "複製連結", 10, 100, 144, 28)],
    ),
    (
        "guard",
        "请假",
        "請假",
        [el("AXButton", "假", 10, 10)],
        [el("AXButton", "假", 10, 10)],
    ),
    (
        "guard",
        "点餐",
        "點餐",
        [el("AXButton", "餐", 10, 10)],
        [el("AXButton", "餐", 10, 10)],
    ),
)


def _tally(rows: list[dict]) -> dict:
    resolved = [row for row in rows if isinstance(row["outcome"], list)]
    correct = sum(bool(row["correct"]) for row in rows)
    return {
        "total": len(rows),
        "correct": correct,
        "resolved": len(resolved),
        "wrong": len(resolved) - correct,
        "unresolved": len(rows) - len(resolved),
    }


def _run_case(case: tuple) -> list[dict]:
    out = []
    for lang, target, candidates, expected in (
        ("simplified", case[1], case[3], case[5]),
        ("traditional", case[2], case[4], case[6]),
    ):
        result = outcome(target, candidates)
        out.append(
            {
                "category": case[0],
                "lang": lang,
                "text": target,
                "outcome": list(result) if isinstance(result, tuple) else result,
                "expected": list(expected),
                "correct": result == expected,
            }
        )
    return out


def _run_guard(case: tuple) -> list[dict]:
    out = []
    for lang, target, candidates in (
        ("simplified", case[1], case[3]),
        ("traditional", case[2], case[4]),
    ):
        result = outcome(target, candidates)
        out.append(
            {
                "category": case[0],
                "lang": lang,
                "text": target,
                "outcome": list(result) if isinstance(result, tuple) else result,
                "correct": result is None,
            }
        )
    return out


def run() -> dict:
    grouped: dict[str, list[dict]] = {}
    for case in (*CASES, *ORDINAL_CASES, *SPATIAL_CASES, *PREFIX_CASES):
        for row in _run_case(case):
            grouped.setdefault(row["category"], []).append(row)
    guards = [row for case in GUARD_CASES for row in _run_guard(case)]
    by_lang = {}
    for lang in ("simplified", "traditional"):
        rows = [row for values in grouped.values() for row in values if row["lang"] == lang]
        by_lang[lang] = _tally(rows)
    summary = {
        "total": sum(t["total"] for t in by_lang.values()),
        "correct": sum(t["correct"] for t in by_lang.values()),
        "simplified_correct": by_lang["simplified"]["correct"],
        "simplified_total": by_lang["simplified"]["total"],
        "traditional_correct": by_lang["traditional"]["correct"],
        "traditional_total": by_lang["traditional"]["total"],
        "traditional_wrong": by_lang["traditional"]["wrong"],
        "traditional_unresolved": by_lang["traditional"]["unresolved"],
        "guards_quiet": sum(row["correct"] for row in guards),
        "guards_total": len(guards),
    }
    for category, rows in grouped.items():
        trad = [row for row in rows if row["lang"] == "traditional"]
        summary[f"{category}_traditional_correct"] = sum(row["correct"] for row in trad)
        summary[f"{category}_traditional_total"] = len(trad)
    return {
        "summary": summary,
        "cases": [row for values in grouped.values() for row in values],
        "guards": guards,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    print(json.dumps(run(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
