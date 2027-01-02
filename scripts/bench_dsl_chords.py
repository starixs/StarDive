"""Measure StarDive DSL key chords with mixed spaces and plus signs (offline)."""

from __future__ import annotations

import argparse
import json

from freefall.commands import parse_line
from freefall.live.qwen_direct import dsl_to_stardive_line
from freefall.stardive.dsl import parse_dsl_line


def positive_cases() -> list[tuple[str, list[str]]]:
    return [
        ("key ctrl shift+t", ["control", "shift", "t"]),
        ("key option shift+n", ["option", "shift", "n"]),
        ("key cmd shift p", ["cmd", "shift", "p"]),
        ("key shift cmd+4", ["shift", "cmd", "4"]),
        ("key ctrl alt delete", ["control", "option", "delete"]),
        ("key cmd c", ["cmd", "c"]),
        ("key cmd+c", ["cmd", "c"]),
        ("key cmd + c", ["cmd", "c"]),
        ("key ctrl+alt shift+t", ["control", "option", "shift", "t"]),
        ("key shift + t", ["shift", "t"]),
        ("key shift enter", ["shift", "return"]),
        ("key cmd++", ["cmd", "+"]),
        ("key cmd + +", ["cmd", "+"]),
        ("key cmd+ +", ["cmd", "+"]),
        ("key cmd + +.", ["cmd", "+"]),
        ("key shift cmd + +", ["shift", "cmd", "+"]),
        ("key ctrl shift+t.", ["control", "shift", "t"]),
        ("Key ctrl shift+t", ["control", "shift", "t"]),
        ("Key cmd + +", ["cmd", "+"]),
        ("Key enter", ["return"]),
        ("key rightctrl+c", ["rightcontrol", "c"]),
    ]


def guard_cases() -> list[str]:
    return [
        "key cmd+",
        "key cmd +",
        "key cmd + + extra",
        "key cmd + + +",
        "key ctrl shift+",
        "Key findings show improvement",
        "key",
        "key a b",
        "key enter tab",
        "Key up down",
        "Key a b",
    ]


def resolve(line: str) -> tuple[str, list[str] | None]:
    cmd = parse_dsl_line(line)
    if cmd is None or cmd.verb != "key":
        return "dropped", None
    wire = dsl_to_stardive_line(cmd, 1280, 800)
    parsed = parse_line(wire) if wire else None
    if parsed is None or parsed.verb != "press":
        return "dropped", None
    return "wired", list(parsed.args.get("keys", ()))


def run() -> dict:
    results = []
    summary = dict(resolved=0, wrong_keys=0, dropped=0)
    for line, expected in positive_cases():
        status, keys = resolve(line)
        if status == "wired" and keys == expected:
            outcome = "resolved"
        elif status == "wired":
            outcome = "wrong_keys"
        else:
            outcome = "dropped"
        summary[outcome] += 1
        results.append(dict(line=line, expected=expected, got=keys, outcome=outcome))
    guards = []
    for line in guard_cases():
        rejected = parse_dsl_line(line) is None
        guards.append(dict(line=line, rejected=rejected))
    return dict(
        cases=len(results),
        summary=summary,
        guards_rejected=sum(g["rejected"] for g in guards),
        guards=len(guards),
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
