"""Measure whether the offline choice decider scores only a control's visible name."""

from __future__ import annotations

import argparse
import asyncio
import json

from freefall.decide.base import Question
from freefall.decide.local import LocalDecider, _CLARIFY, _choice_name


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


async def clarification_matrix() -> dict:
    """Distinguish a real button from a request to clarify or a visual fallback."""
    from unittest.mock import AsyncMock, Mock

    from freefall.live.resolve import Ambiguous, Resolver

    rows = []
    for name, other, searches, missing, tied, named in (
        ("Ask", "Notes", ["Search messages", "Search files"], "Travel draft", "Search travel reports", "blue Ask icon"),
        ("请问", "笔记", ["搜索消息", "搜索文件"], "出行草稿", "搜索报表", "绿色的 请问 图标"),
    ):
        for labels, target, expected in (
            ([name, other], missing, "ambiguous"),
            ([name, other, *searches], missing, "ambiguous"),
            ([name, *searches], tied, "ambiguous"),
            ([name, other], named, f"AXButton {name!r}"),
            ([name, other], other, f"AXButton {other!r}"),
            ([other, *searches], missing, None),
        ):
            for order in (labels, labels[::-1]):
                controls = [
                    dict(role="AXButton", title=caption, x=20, y=20 + i * 40, w=80, h=26)
                    for i, caption in enumerate(order)
                ]
                frame = Mock(return_value=None)
                resolver = Resolver(AsyncMock(return_value=controls), None, frame, chooser=LocalDecider())
                found = await resolver.lookup(target, wait_s=0)
                # Only an ordinary miss should ask for a frame. An empty result alone is insufficient.
                if isinstance(found, Ambiguous):
                    selected = "ambiguous"
                else:
                    selected = found.label if found is not None else None
                rows.append(
                    dict(
                        labels=order,
                        target=target,
                        expected=expected,
                        selected=selected,
                        frame_requests=frame.call_count,
                        correct=selected == expected and frame.call_count == int(expected is None),
                    )
                )
    return dict(
        cases=len(rows),
        correct=sum(row["correct"] for row in rows),
        wrong_controls=sum(row["selected"] not in (None, "ambiguous", row["expected"]) for row in rows),
        frame_requests=sum(row["frame_requests"] for row in rows),
        results=rows,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clarification-matrix", action="store_true", help="check buttons named Ask or 请问 on ties")
    args = parser.parse_args()
    report = asyncio.run(clarification_matrix()) if args.clarification_matrix else run()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
