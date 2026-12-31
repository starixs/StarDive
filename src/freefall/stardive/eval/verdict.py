"""Decide a benchmark from its planned cases, never from report existence or rounded rates."""

from __future__ import annotations

import sys
from collections.abc import Iterable
from typing import Any, TypeVar

PASS, FAIL, INVALID = 0, 1, 2
Adapter = TypeVar("Adapter")


def select_adapters(specs: list[tuple[str, Adapter]], selection: str) -> list[tuple[str, Adapter]]:
    """Resolve every explicit route before any TTS, browser or metered request."""
    if selection.strip() == "all":
        return specs
    wanted: set[str] = set()
    for token in selection.split(","):
        token = token.strip()
        matches = [
            key
            for key, adapter in specs
            if token and token in (key, getattr(adapter, "model", None), getattr(adapter, "name", None))
        ]
        if len(matches) != 1 or matches[0] in wanted:
            print("INVALID: missing, duplicate or ambiguous model selection.", file=sys.stderr)
            return []
        wanted.add(matches[0])
    return [(key, adapter) for key, adapter in specs if key in wanted]


def result_code(
    adapters: Iterable[str],
    cases: Iterable[str],
    rows: Iterable[dict[str, Any]],
    *,
    report_only: bool = False,
    id_key: str = "case_id",
    pass_key: str = "passed",
) -> int:
    """Require one boolean judgement per (adapter, case). Keep failures visible in report-only mode."""
    models, ids = list(adapters), list(cases)
    if (
        not models
        or not ids
        or not all(isinstance(s, str) and s.strip() for s in (*models, *ids))
        or len(set(models)) != len(models)
        or len(set(ids)) != len(ids)
    ):
        print("INVALID: empty or duplicate evaluation plan.", file=sys.stderr)
        return INVALID
    missing = {(m, c) for m in models for c in ids}
    failed = 0
    for row in rows:
        if not isinstance(row, dict) or type(row.get(pass_key)) is not bool:
            print("INVALID: missing or non-boolean verdict.", file=sys.stderr)
            return INVALID
        key = row.get("adapter"), row.get(id_key)
        if not all(isinstance(k, str) for k in key) or key not in missing:
            print("INVALID: duplicate or unexpected adapter/case.", file=sys.stderr)
            return INVALID
        missing.remove(key)
        if not row[pass_key]:
            failed += 1
    if missing:
        print(f"INVALID: {len(missing)} planned evaluation(s) missing.", file=sys.stderr)
        return INVALID
    if failed:
        print(f"FAIL: {failed}/{len(models) * len(ids)} failed.", file=sys.stderr)
    if report_only:
        print("REPORT ONLY: score is not enforced.", file=sys.stderr)
    return FAIL if failed and not report_only else PASS
