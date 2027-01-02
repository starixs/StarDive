"""Measure English spatial-qualifier grounding (top left / rightmost / ...) on synthetic controls."""

from __future__ import annotations

import argparse
import json

from freefall.live.resolve import match_ax


def ctrl(name: str, x: int, y: int, role: str = "AXButton", **extra) -> dict:
    return dict(role=role, title=name, x=x, y=y, w=80, h=24, **extra)


def corners(name: str = "Close") -> list[dict]:
    return [
        ctrl(name, 40, 30),
        ctrl(name, 300, 30),
        ctrl(name, 40, 300),
        ctrl(name, 300, 300),
    ]


def edges(name: str = "Close") -> list[dict]:
    return [
        ctrl(name, 40, 60),
        ctrl(name, 200, 30),
        ctrl(name, 80, 300),
        ctrl(name, 320, 200),
    ]


def cases() -> list[dict]:
    corner_controls = corners()
    edge_controls = edges()
    saves_with_draft = [ctrl("Save Draft", 40, 30), ctrl("Save", 300, 30), ctrl("Save", 40, 300)]
    list_controls = [ctrl("Download", 20, 20 + i * 30) for i in range(4)]
    return [
        dict(id="top-left-corner", query="top left Close button", controls=corner_controls, expected=0),
        dict(id="top-right-corner", query="top right Close button", controls=corner_controls, expected=1),
        dict(id="bottom-left-corner", query="bottom left Close button", controls=corner_controls, expected=2),
        dict(id="bottom-right-corner", query="bottom-right Close button", controls=corner_controls, expected=3),
        dict(id="polite-top-left", query="click the upper-left Close button", controls=corner_controls, expected=0),
        dict(
            id="trailing-bottom-right",
            query="Close button in the bottom right corner",
            controls=corner_controls,
            expected=3,
        ),
        dict(id="trailing-top-right", query="Close at the top right", controls=corner_controls, expected=1),
        dict(id="top-edge", query="top Close button", controls=edge_controls, expected=1),
        dict(id="bottom-edge", query="bottom Close button", controls=edge_controls, expected=2),
        dict(id="leftmost-edge", query="leftmost Close button", controls=edge_controls, expected=0),
        dict(id="rightmost-edge", query="rightmost Close button", controls=edge_controls, expected=3),
        dict(id="upper-synonym", query="upper Close button", controls=edge_controls, expected=1),
        dict(id="lower-synonym", query="lower close button", controls=edge_controls, expected=2),
        dict(id="exact-name-beats-draft", query="top right Save button", controls=saves_with_draft, expected=1),
        dict(id="bottom-exact-name", query="bottom Save button", controls=saves_with_draft, expected=2),
        dict(id="draft-exact-name", query="top left Save Draft button", controls=saves_with_draft, expected=0),
        dict(id="single-control", query="bottom right Close button", controls=corner_controls[:1], expected=0),
        dict(id="list-first", query="top Download button", controls=list_controls, expected=0),
        dict(id="list-last", query="bottom Download button", controls=list_controls, expected=3),
        dict(
            id="disabled-skipped",
            query="bottom Close button",
            controls=[ctrl("Close", 40, 30), ctrl("Close", 40, 300), ctrl("Close", 40, 300, enabled=False)],
            expected=1,
        ),
        dict(
            id="row-jitter",
            query="top right Close button",
            controls=[ctrl("Close", 40, 30), ctrl("Close", 400, 31)],
            expected=1,
        ),
        dict(
            id="row-jitter-reversed",
            query="top right Close button",
            controls=[ctrl("Close", 400, 31), ctrl("Close", 40, 30)],
            expected=0,
        ),
        dict(
            id="role-button-over-link",
            query="rightmost Download button",
            controls=[ctrl("Download", 40, 30), ctrl("Download", 400, 30, "AXLink")],
            expected=0,
        ),
        dict(
            id="role-button-over-tab",
            query="rightmost Download button",
            controls=[ctrl("Download", 40, 30), ctrl("Download", 400, 30, "AXTab")],
            expected=0,
        ),
        dict(id="guard-top-tie", query="top Close button", controls=corner_controls, expected=None),
        dict(id="guard-left-tie", query="left Close button", controls=corner_controls, expected=None),
        dict(id="guard-rightmost-tie", query="rightmost Close button", controls=corner_controls, expected=None),
        dict(id="guard-no-direction", query="Close button", controls=corner_controls, expected=None),
        dict(id="guard-wrong-name", query="top right Keep button", controls=corner_controls, expected=None),
        dict(id="guard-role-mismatch", query="top left Close link", controls=corner_controls, expected=None),
        dict(
            id="guard-opposite-action",
            query="rightmost Download link",
            controls=[ctrl("Cancel Download", 40, 30, "AXLink"), ctrl("Cancel Download", 400, 30, "AXLink")],
            expected=None,
        ),
        dict(
            id="guard-label-direction",
            query="Top Stories",
            controls=[ctrl("Top Stories", 40, 30, "AXLink"), ctrl("Top Stories", 40, 300, "AXLink")],
            expected=None,
        ),
        dict(
            id="guard-ambiguous-row",
            query="top right Close button",
            controls=[ctrl("Close", 40, 30), ctrl("Close", 400, 31), ctrl("Close", 400, 32)],
            expected=None,
        ),
    ]


def run() -> dict:
    results = []
    for case in cases():
        controls = case["controls"]
        hit = match_ax(case["query"], controls)
        selected = next((i for i, ctrl in enumerate(controls) if hit and ctrl is hit[0]), None)
        expected = case["expected"]
        if selected == expected:
            outcome = "resolved" if expected is not None else "abstained"
        elif selected is None:
            outcome = "abstained"
        else:
            outcome = "wrong_target"
        results.append(dict(id=case["id"], query=case["query"], selected=selected, expected=expected, outcome=outcome))
    summary = {name: sum(r["outcome"] == name for r in results) for name in ("resolved", "abstained", "wrong_target")}
    return dict(cases=len(results), summary=summary, results=results)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    print(json.dumps(run(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
