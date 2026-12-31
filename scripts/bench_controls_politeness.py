"""Measure direct local-control resolution for polite Chinese and English prefixes (no desktop or model)."""

from __future__ import annotations

import argparse
import json
from types import SimpleNamespace

from freefall.server.controls import Request, read_controls, resolve


def table():
    rows = [
        dict(n=1, role="AXButton", title="设置", id="c1", x=20, y=80, w=70, h=30),
        dict(n=2, role="AXSearchField", title="搜索", id="c2", x=20, y=120, w=200, h=30),
        dict(n=3, role="AXLink", title="帮助", id="c3", x=20, y=160, w=70, h=30),
    ]
    return read_controls(
        dict(frame=[800, 600], elements=rows, controls_table="ui_fixture"),
        SimpleNamespace(width=800, height=600, seq=8),
    )


PREFIXES = ["", "请", "请你", "帮我", "请帮我", "请你帮我", "麻烦你", "你帮我", "Please "]
COMMANDS = [
    ("点击设置", "press #1"),
    ("点击设置按钮", "press #1"),
    ("打开帮助链接", "press #3"),
    ("点击帮助链接", "press #3"),
    ("在搜索框里输入苹果", 'type #2 "苹果"'),
]
GUARDS = ["请你点击下载然后提交", "请你在输入框里输入你好并回车", "请你不要点击设置"]


def run() -> dict:
    controls = table()
    results = []
    for prefix in PREFIXES:
        for words, expected in COMMANDS:
            text = prefix + words
            request = Request.parse(text)
            proposal = resolve(request, controls) if request else None
            line = proposal.line() if proposal else None
            results.append(
                dict(
                    text=text,
                    expected=expected,
                    line=line,
                    outcome="resolved" if line == expected else "fell_back",
                )
            )
    guards = []
    for text in GUARDS:
        request = Request.parse(text)
        guards.append(dict(text=text, outcome="rejected" if request is None else "promoted"))
    summary = {
        "direct_resolved": sum(r["outcome"] == "resolved" for r in results),
        "fell_back": sum(r["outcome"] == "fell_back" for r in results),
        "guards_rejected": sum(g["outcome"] == "rejected" for g in guards),
        "guards_promoted": sum(g["outcome"] == "promoted" for g in guards),
    }
    return dict(cases=len(results), summary=summary, results=results, guards=guards)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    data = run()
    print(json.dumps(data, ensure_ascii=False, indent=2))
    if not data["results"] or not data["guards"]:
        return 2
    return int(
        any(r["line"] != r["expected"] for r in data["results"])
        or any(r["outcome"] != "rejected" for r in data["guards"])
    )


if __name__ == "__main__":
    raise SystemExit(main())
