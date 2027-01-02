"""Measure Traditional Chinese instant commands (offline, in-memory strings only)."""

from __future__ import annotations

import argparse
import json

from freefall import instant

MATCH_KW = dict(platform="macos", app="Safari", last_scroll=(100.0, 0, 360), now=105.0)

# Every (Simplified, Traditional) wording pair of the Mandarin instant map.
COMMAND_PAIRS = [
    ("向下滚动", "向下滾動"),
    ("往下滚动", "往下滾動"),
    ("向下滚", "向下滾"),
    ("往下滚", "往下滾"),
    ("向下滑", "向下滑"),
    ("往下滑", "往下滑"),
    ("下滑", "下滑"),
    ("滑下去", "滑下去"),
    ("往下翻", "往下翻"),
    ("向下翻", "向下翻"),
    ("往下拉", "往下拉"),
    ("向下拉", "向下拉"),
    ("向上滚动", "向上滾動"),
    ("往上滚动", "往上滾動"),
    ("向上滚", "向上滾"),
    ("往上滚", "往上滾"),
    ("向上滑", "向上滑"),
    ("往上滑", "往上滑"),
    ("上滑", "上滑"),
    ("滑上去", "滑上去"),
    ("往上翻", "往上翻"),
    ("向上翻", "向上翻"),
    ("往上拉", "往上拉"),
    ("向上拉", "向上拉"),
    ("往下滑一点", "往下滑一點"),
    ("往下滚一点", "往下滾一點"),
    ("向下滑一点", "向下滑一點"),
    ("往下翻一点", "往下翻一點"),
    ("往上滑一点", "往上滑一點"),
    ("往上滚一点", "往上滾一點"),
    ("向上滑一点", "向上滑一點"),
    ("往上翻一点", "往上翻一點"),
    ("往下多滑一点", "往下多滑一點"),
    ("往下多滚一点", "往下多滾一點"),
    ("往下多翻一点", "往下多翻一點"),
    ("往上多滑一点", "往上多滑一點"),
    ("往上多滚一点", "往上多滾一點"),
    ("往上多翻一点", "往上多翻一點"),
    ("向下翻页", "向下翻頁"),
    ("往下翻页", "往下翻頁"),
    ("往下翻一页", "往下翻一頁"),
    ("向下翻一页", "向下翻一頁"),
    ("翻下一页", "翻下一頁"),
    ("下一页", "下一頁"),
    ("向上翻页", "向上翻頁"),
    ("往上翻页", "往上翻頁"),
    ("往上翻一页", "往上翻一頁"),
    ("向上翻一页", "向上翻一頁"),
    ("翻上一页", "翻上一頁"),
    ("上一页", "上一頁"),
    ("往下翻半页", "往下翻半頁"),
    ("向下翻半页", "向下翻半頁"),
    ("翻半页", "翻半頁"),
    ("往上翻半页", "往上翻半頁"),
    ("向上翻半页", "向上翻半頁"),
    ("再滑一下", "再滑一下"),
    ("再滚一下", "再滾一下"),
    ("再翻一下", "再翻一下"),
    ("继续滑", "繼續滑"),
    ("继续滚", "繼續滾"),
    ("继续翻", "繼續翻"),
    ("再来一次", "再來一次"),
    ("再滑一点", "再滑一點"),
    ("再滚一点", "再滾一點"),
    ("再翻一点", "再翻一點"),
    ("稍微再滑一点", "稍微再滑一點"),
    ("下一个标签页", "下一個標籤頁"),
    ("下一个标签", "下一個標籤"),
    ("下个标签页", "下個標籤頁"),
    ("下个标签", "下個標籤"),
    ("切到下一个标签页", "切到下一個標籤頁"),
    ("切到下一个标签", "切到下一個標籤"),
    ("上一个标签页", "上一個標籤頁"),
    ("上一个标签", "上一個標籤"),
    ("上个标签页", "上個標籤頁"),
    ("上个标签", "上個標籤"),
    ("切到上一个标签页", "切到上一個標籤頁"),
    ("切到上一个标签", "切到上一個標籤"),
    ("新建标签页", "新建標籤頁"),
    ("新建标签", "新建標籤"),
    ("开个新标签", "開個新標籤"),
    ("打开新标签页", "打開新標籤頁"),
    ("新标签页", "新標籤頁"),
    ("放大", "放大"),
    ("放大一点", "放大一點"),
    ("放大页面", "放大頁面"),
    ("缩小", "縮小"),
    ("缩小一点", "縮小一點"),
    ("缩小页面", "縮小頁面"),
    ("在本页查找", "在本頁查找"),
    ("页内查找", "頁內查找"),
    ("页面查找", "頁面查找"),
    ("查找本页", "查找本頁"),
    ("搜索本页", "搜尋本頁"),
    ("刷新页面", "刷新頁面"),
    ("刷新", "刷新"),
    ("刷新一下", "刷新一下"),
    ("重新加载", "重新載入"),
    ("重新加载页面", "重新載入頁面"),
    ("后退", "後退"),
    ("返回上一页", "返回上一頁"),
    ("退回上一页", "退回上一頁"),
    ("前进", "前進"),
    ("前进一页", "前進一頁"),
    ("撤销", "撤銷"),
    ("撤回", "撤回"),
    ("撤销一下", "撤銷一下"),
    ("点一下", "點一下"),
    ("单击", "單擊"),
    ("点这里", "點這裡"),
    ("点击这里", "點擊這裡"),
    ("双击", "雙擊"),
    ("双击这里", "雙擊這裡"),
    ("点两下", "點兩下"),
    ("右键", "右鍵"),
    ("右键点击", "右鍵點擊"),
    ("右键这里", "右鍵這裡"),
    ("点右键", "點右鍵"),
]

POLITE_PREFIXES = [
    "請",
    "請你",
    "請您",
    "麻煩",
    "麻煩你",
    "麻煩您",
    "幫我",
    "請幫我",
    "請你幫我",
    "麻煩你幫我",
    "你幫我",
    "您幫我",
]

POLITE_BASES = [
    ("重新整理", "press", dict(keys=("cmd", "r"))),
    ("點擊這裡", "click", {}),
    ("向下捲動", "scroll", dict(dy=360)),
    ("向上翻一頁", "scroll", dict(pages=-1.0)),
    ("縮小", "press", dict(keys=("cmd", "-"))),
    ("開新分頁", "press", dict(keys=("cmd", "t"))),
    ("後退", "press", dict(keys=("cmd", "["))),
    ("撤銷", "press", dict(keys=("cmd", "z"))),
    ("打開系統設定", "open", dict(text="系統設定")),
]

OPEN_REQUESTS = [
    ("打開計算機", "計算機"),
    ("開啟備忘錄", "備忘錄"),
    ("啟動終端機", "終端機"),
    ("切換到系統設定", "系統設定"),
    ("請幫我打開備忘錄", "備忘錄"),
    ("打開系統設定應用程式", "系統設定"),
    ("打開系統設定應用", "系統設定"),
    ("打開系統設定軟體", "系統設定"),
    ("打開系統設定程式", "系統設定"),
    ("打開“備忘錄”", "備忘錄"),
]

SYNONYMS = [
    ("新分頁", "press", dict(keys=("cmd", "t"))),
    ("開新分頁", "press", dict(keys=("cmd", "t"))),
    ("開啟新分頁", "press", dict(keys=("cmd", "t"))),
    ("打開新分頁", "press", dict(keys=("cmd", "t"))),
    ("新增分頁", "press", dict(keys=("cmd", "t"))),
    ("下一個分頁", "press", dict(keys=("control", "tab"))),
    ("下個分頁", "press", dict(keys=("control", "tab"))),
    ("切到下一個分頁", "press", dict(keys=("control", "tab"))),
    ("切換到下一個分頁", "press", dict(keys=("control", "tab"))),
    ("上一個分頁", "press", dict(keys=("control", "shift", "tab"))),
    ("上個分頁", "press", dict(keys=("control", "shift", "tab"))),
    ("切到上一個分頁", "press", dict(keys=("control", "shift", "tab"))),
    ("切換到上一個分頁", "press", dict(keys=("control", "shift", "tab"))),
    ("重新整理", "press", dict(keys=("cmd", "r"))),
    ("重新整理頁面", "press", dict(keys=("cmd", "r"))),
    ("向下捲動", "scroll", dict(dy=360)),
    ("往上捲動", "scroll", dict(dy=-360)),
    ("往下捲", "scroll", dict(dy=360)),
    ("往上捲", "scroll", dict(dy=-360)),
    ("往下捲一頁", "scroll", dict(pages=1.0)),
    ("往上捲一頁", "scroll", dict(pages=-1.0)),
    ("往下捲一點", "scroll", dict(dy=120)),
    ("往上捲一點", "scroll", dict(dy=-120)),
    ("往下多捲一點", "scroll", dict(dy=960)),
    ("往上多捲一點", "scroll", dict(dy=-960)),
    ("再捲一下", "repeat", dict(dy=360)),
    ("再捲一點", "repeat", dict(dy=360, scale=0.5)),
    ("稍微再捲一點", "repeat", dict(dy=360, scale=0.5)),
    ("繼續捲", "repeat", dict(dy=360)),
]

# (text, app) that must stay on the model path (match -> None).
GUARDS = [
    ("打開系統設定然後點擊確認", "Safari"),
    ("打開系統設定並且輸入文字", "Safari"),
    ("打開設定", "Safari"),
    ("打開這個", "Safari"),
    ("打開系統設定裡的顯示器", "Safari"),
    ("請幫我打開設定", "Safari"),
    ("請", "Safari"),
    ("麻煩你", "Safari"),
    ("你重新整理", "Safari"),
    ("重新整理", "notepad"),
    ("搜尋本頁", "notepad"),
    ("開新分頁", "notepad"),
    ("向下捲動然後點擊確認", "Safari"),
    ("關閉?", "Safari"),
    ("請幫我打開系統設定然後輸入文字", "Safari"),
]

# Simplified wording must keep resolving to the same intent.
SIMPLIFIED_CHECKS = [
    ("请帮我刷新页面", "Safari", instant.Intent("press", keys=("cmd", "r"))),
    ("打开系统设置", "Safari", instant.Intent("open", text="系统设置")),
    ("向下滚动", "Safari", instant.Intent("scroll", dy=360)),
]


def run() -> dict:
    simp_ok = 0
    trad_ok = 0
    for simp, trad in COMMAND_PAIRS:
        s = instant.match(simp, **MATCH_KW)
        t = instant.match(trad, **MATCH_KW)
        simp_ok += s is not None
        trad_ok += t is not None and t == s

    polite_ok = 0
    for prefix in POLITE_PREFIXES:
        for base, kind, extra in POLITE_BASES:
            got = instant.match(prefix + base, platform="macos", app="Safari")
            polite_ok += got == instant.Intent(kind, **extra)

    open_ok = sum(
        instant.match(text, platform="macos") == instant.Intent("open", text=name) for text, name in OPEN_REQUESTS
    )
    syn_ok = sum(instant.match(text, **MATCH_KW) == instant.Intent(kind, **extra) for text, kind, extra in SYNONYMS)

    guard_failures = []
    for text, app in GUARDS:
        kwargs = dict(MATCH_KW)
        kwargs["app"] = app
        if instant.match(text, **kwargs) is not None:
            guard_failures.append(text)

    simplified_failures = [
        text for text, app, expected in SIMPLIFIED_CHECKS if instant.match(text, platform="macos", app=app) != expected
    ]

    return dict(
        command_pairs=len(COMMAND_PAIRS),
        simplified_commands_ok=simp_ok,
        traditional_commands_ok=trad_ok,
        polite_total=len(POLITE_PREFIXES) * len(POLITE_BASES),
        polite_traditional_ok=polite_ok,
        open_total=len(OPEN_REQUESTS),
        open_traditional_ok=open_ok,
        synonyms_total=len(SYNONYMS),
        synonyms_ok=syn_ok,
        guard_total=len(GUARDS),
        guard_failures=guard_failures,
        simplified_guard_failures=simplified_failures,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    print(json.dumps(run(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
