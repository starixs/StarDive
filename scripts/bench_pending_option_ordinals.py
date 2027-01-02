"""Measure numbered-option replies beyond the first four options (offline)."""

from __future__ import annotations

import argparse
import json

from freefall.live.qwen_direct import _matches_pending_option as qwen_pending_option
from freefall.stardive.arbiter import matches_option
from freefall.stardive.fast_lane import _matches_pending_option as fast_lane_pending_option

FIVE = ["保存", "另存为", "导出", "打印", "取消"]
TWELVE = [f"选项{i}" for i in range(1, 13)]
TRIO = ["交通", "住宿", "餐饮"]

_ZH = "零一二三四五六七八九十"
_EN = [
    "first",
    "second",
    "third",
    "fourth",
    "fifth",
    "sixth",
    "seventh",
    "eighth",
    "ninth",
    "tenth",
    "eleventh",
    "twelfth",
]


def _zh_number(n: int) -> str:
    if n <= 10:
        return _ZH[n]
    if n < 20:
        return "十" + _ZH[n - 10]
    return _ZH[n // 10] + "十" + (_ZH[n % 10] if n % 10 else "")


def forms(index: int) -> list[str]:
    zh = _zh_number(index)
    en = _EN[index - 1]
    return [
        zh,
        f"第{zh}",
        f"第{zh}个",
        f"第{index}个",
        f"选{zh}",
        f"选第{zh}个",
        f"选第{zh}项",
        str(index),
        f"选项{index}",
        f"选项{zh}",
        f"第{index}项",
        en,
        f"the {en} one",
        f"{index}th",
    ]


def positive_cases() -> list[tuple[list[str], str, bool]]:
    cases: list[tuple[list[str], str, bool]] = []
    for index in range(1, 6):
        for text in forms(index):
            cases.append((FIVE, text, True))
    for index in (5, 11, 12):
        for text in forms(index):
            cases.append((TWELVE, text, True))
    return cases


def guard_cases() -> list[tuple[list[str], str, bool]]:
    return [
        (FIVE, "第六个", False),
        (FIVE, "第6个", False),
        (FIVE, "6", False),
        (FIVE, "六", False),
        (FIVE, "sixth", False),
        (FIVE, "option 6", False),
        (FIVE, "0", False),
        (FIVE, "第0个", False),
        (FIVE, "", False),
        (FIVE, "随便", False),
        ([], "第一个", False),
        (TRIO, "选两项", False),
        (TRIO, "请选两个", False),
        (FIVE, "选两项", False),
        (FIVE, "请选两个", False),
        (FIVE, "请选择3条", False),
        (FIVE, "选一条", False),
        (FIVE, "两个", False),
        (FIVE, "一个", False),
        (FIVE, "选一个", False),
        (FIVE, "3个", False),
        (FIVE, "2项", False),
        (FIVE, "三项", False),
    ]


def run() -> dict:
    matchers = {
        "arbiter.matches_option": matches_option,
        "fast_lane._matches_pending_option": fast_lane_pending_option,
        "qwen_direct._matches_pending_option": qwen_pending_option,
    }
    cases = positive_cases()
    guards = guard_cases()
    summary = {}
    details = {}
    for name, fn in matchers.items():
        missed = []
        for options, text, expected in cases:
            if bool(fn(text, options)) != expected:
                missed.append(text)
        guard_failures = []
        for options, text, expected in guards:
            if bool(fn(text, options)) != expected:
                guard_failures.append(text)
        summary[name] = {
            "correct": len(cases) - len(missed),
            "total": len(cases),
            "guards_ok": len(guards) - len(guard_failures),
            "guards": len(guards),
        }
        details[name] = {"missed": missed, "guard_failures": guard_failures}
    return {"cases": len(cases), "guards": len(guards), "summary": summary, "details": details}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    print(json.dumps(run(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
