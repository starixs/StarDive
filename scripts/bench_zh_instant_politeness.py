"""Measure Mandarin polite prefixes on instant commands (offline)."""

from __future__ import annotations

import argparse
import json

from freefall import instant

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
        results=results,
        guard_results=guards,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    print(json.dumps(run(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
