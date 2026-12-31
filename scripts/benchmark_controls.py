"""Evaluate small, fixed control sets against their input plans. No providers or data files."""

from __future__ import annotations


def target_status(plan: list[dict], rows: list[dict]) -> int:
    """Only a deliberately ambiguous or absent target can earn credit for abstention."""
    expected = {case["id"]: case["expected"] for case in plan}
    if (
        not expected
        or len(expected) != len(plan)
        or len(rows) != len(plan)
        or {r["id"] for r in rows} != expected.keys()
    ):
        return 2
    for row in rows:
        want = expected[row["id"]]
        if type(row["expected"]) is not type(want) or row["expected"] != want:
            return 2
        if type(row["selected"]) is not type(want) or row["selected"] != want:
            return 1
    return 0


def request_status(data: dict, requests: tuple[str, ...], fragments: tuple[str, ...]) -> int:
    """Require all complete requests and all incomplete fragments, even if a summary looks perfect."""
    for group, phrases in (("requests", requests), ("fragments", fragments)):
        if not phrases or [row["text"] for row in data[group]] != list(phrases):
            return 2
    return int(
        any(
            row["accepted"] is not expected
            for group, expected in (("requests", True), ("fragments", False))
            for row in data[group]
        )
    )
