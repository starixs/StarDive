"""Measure whether the offline choice decider scores only a control's visible name."""

from __future__ import annotations

import argparse
import asyncio
import json

from freefall.decide.base import Question
from freefall.decide.local import LocalDecider, _CLARIFY, _choice_name

if __package__:
    from .benchmark_controls import target_status
else:
    from benchmark_controls import target_status


def cases() -> list[dict]:
    draft_vs_final = ["1. AXTextField '名称' = '草稿'", "2. AXTextField '备注' = '最终版'", "none of these"]
    rows = [
        ("decoy-value-final", "decoy", "点击最终版", draft_vs_final, "none of these"),
        ("decoy-value-draft", "decoy", "点击草稿", draft_vs_final, "none of these"),
        (
            "decoy-value-button",
            "decoy",
            "点击发送",
            ["1. AXButton '保存' = '发送'", "2. AXButton '取消'", "none of these"],
            "none of these",
        ),
        ("guard-name-first", "guard", "点击名称", draft_vs_final, draft_vs_final[0]),
        ("guard-name-second", "guard", "点击备注", draft_vs_final, draft_vs_final[1]),
        (
            "guard-whole-label",
            "guard",
            "点击保存",
            ["1. AXButton '保存并发送' = '发送'", "2. AXButton '保存'", "none of these"],
            "2. AXButton '保存'",
        ),
        (
            "guard-numbered-name",
            "guard",
            "点击文档2",
            ["1. AXButton '文档1'", "2. AXButton '文档2'", "none of these"],
            "2. AXButton '文档2'",
        ),
        (
            "guard-single-character",
            "guard",
            "点击是",
            ["1. AXButton '否'", "2. AXButton '是'", "none of these"],
            "2. AXButton '是'",
        ),
        (
            "guard-value-decorated-name",
            "guard",
            "点击保存",
            ["1. AXButton '保存' = '已保存'", "2. AXButton '取消'", "none of these"],
            "1. AXButton '保存' = '已保存'",
        ),
        (
            "guard-unrelated",
            "guard",
            "点击发送",
            ["1. AXButton '保存'", "2. AXButton '取消'", "none of these"],
            "none of these",
        ),
        (
            "decoy-empty-name-value",
            "decoy",
            "点击草稿",
            ["1. AXTextField '' = '草稿'", "2. AXTextField '备注' = '最终版'", "none of these"],
            "none of these",
        ),
        (
            "guard-empty-name-other",
            "guard",
            "点击备注",
            ["1. AXTextField '' = '草稿'", "2. AXTextField '备注' = '最终版'", "none of these"],
            "2. AXTextField '备注' = '最终版'",
        ),
    ]
    return [dict(id=i, group=g, text=t, options=o, expected=e) for i, g, t, o, e in rows]


def resolver_cases() -> list[dict]:
    rows = []
    for title in (None, "Client's copy"):
        for unnamed_y in (30, 80):
            notes_y = 80 if unnamed_y == 30 else 30
            notes = dict(role="AXTextField", title="Notes", x=40, y=notes_y, w=80, h=24)
            other = dict(role="AXTextField", value="Draft", x=40, y=unnamed_y, w=80, h=24)
            if title is not None:
                other["title"] = title
            tag = "quoted" if title else "empty"
            rows.append(
                dict(
                    id=f"resolver-{tag}-{unnamed_y}",
                    group="decoy",
                    controls=[notes, other],
                    text="blue draft file",
                    expected=None,
                )
            )
            rows.append(
                dict(
                    id=f"resolver-guard-{tag}-{unnamed_y}",
                    group="guard",
                    controls=[notes, other],
                    text="blue notes file",
                    expected="AXTextField 'Notes'",
                )
            )
    return rows


def _abstains(answer) -> bool:
    return not answer.choice or answer.choice == "none of these" or bool(_CLARIFY.match(_choice_name(answer.choice)))


async def run_cases(items: list[dict]) -> list[dict]:
    decider = LocalDecider()
    results = []
    for case in items:
        question = Question("target", "choice", "Which?", options=case["options"])
        answer = (await decider.decide([question], text=case["text"]))[0]
        selected = answer.choice
        if selected == case["expected"]:
            outcome = "correct"
        elif _abstains(answer):
            outcome = "abstained"
        else:
            outcome = "wrong_target"
        results.append(
            dict(
                id=case["id"],
                group=case["group"],
                text=case["text"],
                options=case["options"],
                expected=case["expected"],
                selected=selected,
                outcome=outcome,
            )
        )
    return results


async def run_resolver_cases(items: list[dict]) -> list[dict]:
    from unittest.mock import AsyncMock

    from freefall.live.resolve import Resolver

    results = []
    for case in items:
        resolver = Resolver(AsyncMock(return_value=case["controls"]), None, lambda: None, chooser=LocalDecider())
        found = await resolver.lookup(case["text"], wait_s=0)
        label = found.label if found is not None else None
        if label == case["expected"]:
            outcome = "correct"
        elif label is None:
            outcome = "abstained"
        else:
            outcome = "wrong_target"
        results.append(dict(case, selected=label, outcome=outcome))
    return results


def summarize(results: list[dict], group: str | None = None) -> dict[str, int]:
    rows = [r for r in results if group is None or r["group"] == group]
    keys = ("correct", "abstained", "wrong_target")
    return {name: sum(r["outcome"] == name for r in rows) for name in keys}


def run() -> dict:
    results = asyncio.run(run_cases(cases()))
    resolver_results = asyncio.run(run_resolver_cases(resolver_cases()))
    return dict(
        cases=len(results),
        summary=summarize(results),
        decoy_summary=summarize(results, "decoy"),
        guard_summary=summarize(results, "guard"),
        results=results,
        resolver_cases=len(resolver_results),
        resolver_summary=summarize(resolver_results),
        resolver_decoy_summary=summarize(resolver_results, "decoy"),
        resolver_guard_summary=summarize(resolver_results, "guard"),
        resolver_results=resolver_results,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    data = run()
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return target_status(cases() + resolver_cases(), data["results"] + data["resolver_results"])


if __name__ == "__main__":
    raise SystemExit(main())
