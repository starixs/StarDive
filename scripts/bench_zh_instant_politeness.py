"""Measure Mandarin polite prefixes on instant commands (offline)."""

from __future__ import annotations

import argparse
import json
import time

from freefall import instant
from freefall.stardive.fast_lane import match_fast_lane

BASES = [
    ("刷新页面", "press", dict(keys=("cmd", "r"))),
    ("点击这里", "click", {}),
    ("向下滚动", "scroll", dict(dy=360)),
    ("向上翻一页", "scroll", dict(pages=-1.0)),
    ("放大", "press", dict(keys=("cmd", "="))),
    ("缩小", "press", dict(keys=("cmd", "-"))),
    ("新建标签页", "press", dict(keys=("cmd", "t"))),
    ("后退", "press", dict(keys=("cmd", "["))),
    ("撤销", "press", dict(keys=("cmd", "z"))),
    ("打开系统设置", "open", dict(text="系统设置")),
]
PREFIXES = ["", "请", "请你", "请您", "麻烦", "麻烦你", "麻烦您", "帮我", "请帮我", "请你帮我", "麻烦你帮我", "你帮我"]
GUARDS = [
    "请你把页面刷新一下然后点击确认",
    "请",
    "请你",
    "你刷新页面",
    "麻烦你把窗口最大化",
]


# Fast-lane boundary: these phrases must reach the cloud model no matter which
# polite lead-in precedes them (bare forms were already guarded on main).
FAST_PREFIXES = ["", "请", "请你", "请您", "麻烦你", "麻烦您", "麻烦您，", "请帮我", "豆包，"]
FAST_GUARDED = [
    ("撤回", "微信"),
    ("撤回", "飞书"),
    ("下一页", "Keynote"),
    ("上一页", "Microsoft PowerPoint"),
]
FAST_ALLOWED = [
    ("撤销", "微信"),
    ("下一页", "Safari"),
    ("上一页", "Google Chrome"),
]


def run_fast_lane(now: float) -> dict:
    guarded = []
    for prefix in FAST_PREFIXES:
        for base, app in FAST_GUARDED:
            text = prefix + base
            intent, _ = match_fast_lane(text, mode="drive", platform="macos", app=app, last_scroll=None, now=now)
            guarded.append(
                dict(
                    text=text,
                    app=app,
                    blocked=intent is None,
                    emitted=None if intent is None else intent.kind,
                )
            )
    allowed = []
    for prefix in FAST_PREFIXES:
        for base, app in FAST_ALLOWED:
            text = prefix + base
            intent, _ = match_fast_lane(text, mode="drive", platform="macos", app=app, last_scroll=None, now=now)
            allowed.append(dict(text=text, app=app, emitted=intent is not None))
    return dict(
        guarded=len(guarded),
        blocked=sum(case["blocked"] for case in guarded),
        leaked=[case["text"] + " in " + case["app"] for case in guarded if not case["blocked"]],
        allowed=len(allowed),
        allowed_emitted=sum(case["emitted"] for case in allowed),
        cases=guarded,
        allowed_cases=allowed,
    )


def run() -> dict:
    results = []
    summary = dict(resolved=0, wrong=0, dropped=0)
    for prefix in PREFIXES:
        for base, kind, extra in BASES:
            text = prefix + base
            got = instant.match(text, platform="macos", app="Safari")
            expected = instant.Intent(kind, **extra)
            outcome = "resolved" if got == expected else "wrong" if got is not None else "dropped"
            summary[outcome] += 1
            results.append(
                dict(
                    text=text,
                    expected=[kind, extra],
                    got=None if got is None else [got.kind, got.dx or got.dy],
                    outcome=outcome,
                )
            )
    guards = []
    for text in GUARDS:
        guards.append(dict(text=text, rejected=instant.match(text, platform="macos", app="Safari") is None))
    scope = instant.match("请你刷新页面", platform="macos", app="notepad")
    return dict(
        cases=len(results),
        prefixes=len(PREFIXES),
        bases=len(BASES),
        summary=summary,
        guards_rejected=sum(g["rejected"] for g in guards),
        guards=len(guards),
        browser_scope_preserved=scope is None,
        fast_lane=run_fast_lane(time.monotonic()),
        results=results,
        guard_results=guards,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    data = run()
    print(json.dumps(data, ensure_ascii=False, indent=2))
    lane = data["fast_lane"]
    if not data["results"] or not data["guard_results"] or not lane["guarded"] or not lane["allowed"]:
        return 2
    return int(
        any(r["outcome"] != "resolved" for r in data["results"])
        or data["guards_rejected"] != data["guards"]
        or not data["browser_scope_preserved"]
        or lane["blocked"] != lane["guarded"]
        or lane["allowed_emitted"] != lane["allowed"]
    )


if __name__ == "__main__":
    raise SystemExit(main())
