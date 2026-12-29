"""Measure press key chords with mixed whitespace and plus signs (offline)."""

from __future__ import annotations

import argparse
import json

from freefall.commands import Command, Rejected, parse_line


def positive_cases() -> list[tuple[str, list[str]]]:
    return [
        ("press ctrl shift+t", ["control", "shift", "t"]),
        ("press option shift+n", ["option", "shift", "n"]),
        ("press cmd shift p", ["cmd", "shift", "p"]),
        ("press shift cmd+4", ["shift", "cmd", "4"]),
        ("press command shift t", ["cmd", "shift", "t"]),
        ("press cmd shift 4", ["cmd", "shift", "4"]),
        ("press ctrl shift 4", ["control", "shift", "4"]),
        ("press shift enter", ["shift", "return"]),
        ("press control shift tab", ["control", "shift", "tab"]),
        ("press cmd option esc", ["cmd", "option", "escape"]),
        ("press ctrl shift + t", ["control", "shift", "t"]),
        ("press command shift + plus", ["cmd", "shift", "+"]),
        ("press cmd + +", ["cmd", "+"]),
        ("press cmd++", ["cmd", "+"]),
        ("press cmd + shift + t", ["cmd", "shift", "t"]),
        ("press shift + t", ["shift", "t"]),
        ("press cmd + l", ["cmd", "l"]),
        ("hotkey ctrl shift+t", ["control", "shift", "t"]),
        ("Key cmd shift 4", ["cmd", "shift", "4"]),
        ("press cmd shift 1", ["cmd", "shift", "1"]),
    ]


def guard_cases() -> list[str]:
    return [
        "press",
        "press cmd+",
        "press cmd +",
        "press ctrl shift+",
        "press cmd shift foo",
        "press cmd shift ctrl alt option t",
        "press cmd + l;",
        "press cmd + + extra",
        "press the button",
    ]


def legacy_cases() -> list[tuple[str, list[str]]]:
    return [
        ("press enter (skipped: an earlier line was refused)", ["return"]),
        ("press escape (refused: guide mode never acts)", ["escape"]),
        ("press tab (ok)", ["tab"]),
    ]


def resolve(line: str) -> tuple[str, list[str] | None]:
    parsed = parse_line(line)
    if isinstance(parsed, Command) and parsed.verb == "press":
        return "parsed", list(parsed.args.get("keys", ()))
    if isinstance(parsed, Rejected):
        return "rejected", None
    return "dropped", None


def run() -> dict:
    results = []
    summary = dict(resolved=0, wrong_keys=0, dropped=0)
    for line, expected in positive_cases():
        status, keys = resolve(line)
        if status == "parsed" and keys == expected:
            outcome = "resolved"
        elif status == "parsed":
            outcome = "wrong_keys"
        else:
            outcome = "dropped"
        summary[outcome] += 1
        results.append(dict(line=line, expected=expected, got=keys, outcome=outcome))
    guards = []
    for line in guard_cases():
        status, _ = resolve(line)
        guards.append(dict(line=line, rejected=status == "rejected"))
    legacy = []
    for line, expected in legacy_cases():
        status, keys = resolve(line)
        legacy.append(dict(line=line, expected=expected, got=keys, preserved=keys == expected))
    return dict(
        cases=len(results),
        summary=summary,
        guards_rejected=sum(g["rejected"] for g in guards),
        guards=len(guards),
        legacy_preserved=sum(x["preserved"] for x in legacy),
        legacy=len(legacy),
        results=results,
        guard_results=guards,
        legacy_results=legacy,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    print(json.dumps(run(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
