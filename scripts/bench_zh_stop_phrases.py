"""Measure Chinese whole-utterance stop phrases recognized by the voice stack."""

from __future__ import annotations

import argparse
import json
from itertools import product

from freefall.audio.utterance import is_stop
from freefall.stardive.eou import evaluate_semantic_closure, is_abort_phrase

# Whole-utterance stop requests: they must stop the running task, not start a new one.
STOPS = (
    # Existing guards.
    "停",
    "停止",
    "停下",
    "停一下",
    "先停一下",
    "停下来",
    "住手",
    "别动",
    "算了",
    "不用了",
    "取消",
    "请停止",
    "请停一下",
    # Polite, urgent or soft lead-ins joined to an existing stop word.
    "请停下",
    "请停",
    "请你停下",
    "请停吧",
    "请停手",
    "快停下",
    "快停",
    "快停手",
    "先停",
    "先停下",
    "麻烦停下",
    "麻烦停一下",
    "帮我停下",
    "帮我停一下",
    # Stop word plus a task object or an aspect particle.
    "停下吧",
    "停手吧",
    "停一停吧",
    "停掉",
    "停掉吧",
    "停掉它",
    "停止任务",
    "停下任务",
    "停止当前任务",
    "停止操作",
    # Cancelling the operation rather than a subscription or an order.
    "取消掉",
    "取消一下",
    "取消操作",
    "取消任务",
    # Negated continuing actions said on their own.
    "别继续了",
    "不要继续了",
    "别再继续了",
    "别继续",
    "不要继续",
    "先别继续",
    "别做了",
    "不要做了",
    "不用做了",
    "不做了",
    "先别做了",
    "别弄了",
    "不要弄了",
    "不弄了",
    "先别弄了",
    "别干了",
    "不要干了",
    "不干了",
    "别点了",
    "不要点了",
    "别再点了",
    "算了别点了",
    "不要了",
    "先不要了",
    "停一下别弄了",
    "请别再点了",
    "麻烦别点了",
    "别再操作了算了",
)

# Full tasks that merely contain a stop word: they must reach the planner.
FULL_TASKS = (
    "停止播放",
    "请停止播放",
    "先停一下音乐",
    "帮我停一下音乐",
    "请停下音乐",
    "停掉音乐",
    "取消订阅",
    "取消订单",
    "别点保存",
    "不要停止",
    "StarDive请不要停止",
    "StarDive，输入停一下",
    "等等再打开邮件",
    "算了帮我查一下天气",
    "停一下音乐",
    "取消我的会员",
    "你不做了？",
)

# Repeated stops, with or without a pause and with or without a lead-in.
REPEATS = (
    "请停止，请停止！",
    "请停止，请停止请停止",
    "请停止请停止、请停止",
    "请停，请停",
    "先别动先别动",
    "先别动，先别动",
    "停，停停！",
    "停下，停下！",
    "算了，算了！",
    "取消，取消！",
    "麻烦，停下",
    "麻烦，停一下",
    "快停手，快停手",
    "帮我停下，帮我停下",
)


def _row(text: str) -> dict:
    closure = evaluate_semantic_closure(text)
    return dict(
        text=text,
        is_stop=is_stop(text),
        abort=is_abort_phrase(text),
        fastpath=closure.tier == "complete" and closure.is_stop_fastpath and closure.reason == "stop",
    )


def run() -> dict:
    stops = [_row(text) for text in STOPS]
    tasks = [_row(text) for text in FULL_TASKS]
    repeats = [_row(text) for text in REPEATS]
    return dict(
        summary=dict(
            stops_recognized=sum(row["is_stop"] and row["abort"] and row["fastpath"] for row in stops),
            stops_total=len(stops),
            tasks_misread=sum(row["is_stop"] or row["abort"] or row["fastpath"] for row in tasks),
            tasks_total=len(tasks),
            repeats_recognized=sum(row["is_stop"] and row["abort"] and row["fastpath"] for row in repeats),
            repeats_total=len(repeats),
        ),
        stops=stops,
        tasks=tasks,
        repeats=repeats,
    )


def _forms(copies: int) -> list[str]:
    return [
        word + "".join(pause + word for pause in pauses)
        for word in STOPS
        for pauses in product(("", "，"), repeat=copies - 1)
    ]


def repeat_matrix() -> dict:
    repeats = _forms(2) + _forms(3)
    suffixes = ("播放", "音乐", "订阅", "，继续执行任务", "是什么意思？")
    groups = (
        ("repeated_stops", [text + "！" for text in repeats], True),
        ("four_copies", [text + "！" for text in _forms(4)], False),
        ("longer_requests", [text + tail for text in repeats for tail in suffixes], False),
    )
    report = {}
    for name, texts, expected in groups:
        mismatches = [
            row for row in map(_row, texts) if any(row[key] != expected for key in ("is_stop", "abort", "fastpath"))
        ]
        report[name] = dict(total=len(texts), matched=len(texts) - len(mismatches), mismatches=mismatches)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat-matrix", action="store_true", help="vary the pauses between repeated stop requests")
    args = parser.parse_args()
    print(json.dumps(repeat_matrix() if args.repeat_matrix else run(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
