"""Measure Traditional Chinese stop phrases and EOU semantic-closure tiers (offline)."""

from __future__ import annotations

import argparse
import json

from freefall.audio.utterance import is_stop
from freefall.stardive.eou import evaluate_semantic_closure, is_abort_phrase

STOP_PAIRS = [
    ("别继续了", "別繼續了"),
    ("不要继续了", "不要繼續了"),
    ("别再继续了", "別再繼續了"),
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
]

HANGING = ["不過", "然後", "並且", "最後", "還有", "不對", "換成", "或者說", "先別", "順便", "因為", "那個", "幫我把"]

FRAGMENTS = [
    "幫我打開",
    "請打開",
    "點一下",
    "關閉",
    "發給",
    "發送給",
    "輸入",
    "搜尋",
    "刪除",
    "選擇",
    "幫我關閉",
]

STOP_CLOSURE = ["住手", "停一下別點", "別點了", "取消任務", "只看不動"]

QUERIES = ["這是什麼", "要選哪個", "幾點嗎", "怎麼弄", "請幫我打開設定", "關閉這個視窗"]

GUARDS = [
    ("請停止音樂", "stop_guard"),
    ("別繼續播放音樂", "stop_guard"),
    ("先別動滑鼠", "stop_guard"),
    ("別點傳送", "stop_guard"),
    ("這份文件", "default"),
    ("我們來看看", "default"),
    ("複製", "default"),
    ("請幫我複製", "default"),
]


def run() -> dict:
    stop_s = sum(is_stop(s) for s, _ in STOP_PAIRS)
    stop_t = sum(is_stop(t) for _, t in STOP_PAIRS)
    abort_t = sum(is_abort_phrase(t) for _, t in STOP_PAIRS)
    hang_ok = sum(
        (lambda c: c.tier == "extend" and c.reason == "trailing_connector")(evaluate_semantic_closure(t))
        for t in HANGING
    )
    frag_ok = sum(
        (lambda c: c.tier == "extend" and c.reason == "missing_object")(evaluate_semantic_closure(t)) for t in FRAGMENTS
    )
    stop_ok = sum(
        (lambda c: c.tier == "complete" and c.reason == "stop" and c.is_stop_fastpath)(evaluate_semantic_closure(t))
        for t in STOP_CLOSURE
    )
    query_ok = sum(
        (lambda c: c.tier == "complete" and c.reason == "closed_clause")(evaluate_semantic_closure(t)) for t in QUERIES
    )
    guard_failures = []
    for text, kind in GUARDS:
        closure = evaluate_semantic_closure(text)
        if kind == "stop_guard":
            ok = not is_stop(text) and not is_abort_phrase(text) and closure.tier == "default"
        else:
            ok = closure.tier == "default"
        if not ok:
            guard_failures.append(text)
    return dict(
        stop_pairs=len(STOP_PAIRS),
        simplified_stops=stop_s,
        traditional_stops=stop_t,
        traditional_abort_phrases=abort_t,
        hanging_cases=len(HANGING),
        hanging_extend_ok=hang_ok,
        fragment_cases=len(FRAGMENTS),
        fragment_extend_ok=frag_ok,
        stop_closure_cases=len(STOP_CLOSURE),
        stop_closure_ok=stop_ok,
        query_cases=len(QUERIES),
        query_complete_ok=query_ok,
        guard_cases=len(GUARDS),
        guard_failures=guard_failures,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    print(json.dumps(run(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
