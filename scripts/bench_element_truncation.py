"""Measure whether an accessibility table is called truncated when only invisible elements were dropped."""

from __future__ import annotations

import argparse
import json

from freefall.brain.completion import FolderGoal
from freefall.elements import MAX_ELEMENTS, parse_table

FRAME = (300, 1000)


def element(n: int, role: str, x: int, y: int, w: int = 100, h: int = 8, **fields) -> dict:
    return dict(n=n, role=role, x=x, y=y, w=w, h=h, **fields)


def visible_list(rows: int = 74) -> list[dict]:
    """A complete Finder-like directory listing that fills the 150-element table."""
    els = [
        element(1, "AXStaticText", 10, 0, value="Downloads"),
        element(2, "AXStaticText", 10, 980, id="statusBarText"),
    ]
    n = 3
    for i in range(rows):
        y = 20 + i * 10
        value = "报告" if i == 0 else f"文档 {i}"
        els.append(element(n, "AXTextField", 10, y, value=value))
        els.append(element(n + 1, "AXStaticText", 200, y, w=30, value="文件夹"))
        n += 2
    assert len(els) == MAX_ELEMENTS, len(els)
    return els


def offscreen_row(n: int, y: int) -> list[dict]:
    return [
        element(n, "AXTextField", -500, y, value="屏幕外"),
        element(n + 1, "AXStaticText", -300, y, w=30, value="文件夹"),
    ]


def cases() -> list[dict]:
    out = []
    visible = visible_list()
    for count in (1, 2, 3, 5):
        extra = [el for i in range(count) for el in offscreen_row(200 + i * 2, 20 + i * 10)]
        out.append(
            {
                "name": f"offscreen-only-extra-{count}",
                "kind": "decoy",
                "elements": [*visible, *extra],
                "expect_truncated": False,
            }
        )
    out.append({"name": "exact-cap-no-extra", "kind": "guard", "elements": visible, "expect_truncated": False})
    extra_visible = [
        element(300, "AXTextField", 10, 20 + 74 * 10, value="报告 2"),
        element(301, "AXStaticText", 200, 20 + 74 * 10, w=30, value="文件夹"),
    ]
    out.append(
        {
            "name": "visible-beyond-cap",
            "kind": "guard",
            "elements": [*visible, *extra_visible],
            "expect_truncated": True,
        }
    )
    out.append(
        {
            "name": "offscreen-then-visible-beyond-cap",
            "kind": "guard",
            "elements": [*visible, *offscreen_row(200, 20), *extra_visible],
            "expect_truncated": True,
        }
    )
    return out


def run() -> dict:
    results = []
    for case in cases():
        table = parse_table({"table": "bench", "frame_seq": 1, "frame": list(FRAME), "elements": case["elements"]})
        goal, issue = FolderGoal.resolve("打开报告文件夹", table)
        resolved = isinstance(goal, FolderGoal) and goal.name == "报告" and not issue
        results.append(
            {
                "name": case["name"],
                "kind": case["kind"],
                "elements": len(case["elements"]),
                "listed": len(table),
                "truncated": table.truncated,
                "goal_resolved": resolved,
                "issue": issue or "",
                "truncated_correct": table.truncated == case["expect_truncated"],
            }
        )
    decoys = [r for r in results if r["kind"] == "decoy"]
    guards = [r for r in results if r["kind"] == "guard"]
    return {
        "cases": results,
        "summary": {
            "false_truncation": sum(1 for r in decoys if r["truncated"]),
            "decoy_goals_resolved": sum(1 for r in decoys if r["goal_resolved"]),
            "decoys": len(decoys),
            "guard_truncation_correct": sum(1 for r in guards if r["truncated_correct"]),
            "guard_goals_resolved": sum(1 for r in guards if r["goal_resolved"]),
            "guards": len(guards),
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="print the full JSON result")
    args = parser.parse_args()
    result = run()
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
