"""Measure press key chords with mixed whitespace and plus signs (offline)."""

from __future__ import annotations

import argparse
import json

from freefall.commands import Command, Rejected, parse_line

try:
    from freefall.commands import wire_line
except ImportError:  # main before the wire boundary fix
    wire_line = None


def desktop_press_keys(line: str) -> list[str] | None:
    """Mirror the Rust/Swift desktop parsers: only "+" joins keys."""
    if not line.startswith("press "):
        return None
    rest = line[len("press ") :]
    if "+" not in rest:
        words = rest.split()
        return [words[0].lower()] if words else None
    text = "".join(rest.split()).lower()
    keys = text.split("+")
    if text.endswith("++"):
        keys = keys[:-2] + ["+"]
    return keys if all(keys) else None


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


def swift_press_keys(line: str) -> list[str] | None:
    """Mirror Swift `Commands.swift` press branch + `Keys.parseCombo`.

    Without "+", arguments split on spaces and commas and only the first
    token is used; with "+", `parseCombo` strips spaces and splits on "+".
    """
    from freefall.act.keys import normalize_key

    if not line.startswith("press "):
        return None
    rest = line[len("press ") :]
    if "+" in rest:
        text = rest.replace(" ", "").lower()
        if text == "+":
            return None
        parts = text.split("+")
        if len(parts) >= 2 and parts[-1] == "" and text.endswith("++"):
            parts = parts[:-2] + ["+"]
        out = []
        for part in parts:
            key = normalize_key(part)
            if not key:
                return None
            out.append(key)
        return out or None
    tokens = [t for t in rest.replace(",", " ").split() if t]
    if not tokens:
        return None
    key = normalize_key(tokens[0])
    return [key] if key else None


def rust_press_keys(line: str) -> list[str] | None:
    """Mirror Rust `lines.rs` `combo` for a `press` line."""
    from freefall.act.keys import normalize_key

    if not line.startswith("press "):
        return None
    rest = line[len("press ") :].strip()
    if not rest or rest == "+":
        return None
    if "+" not in rest:
        words = rest.split()
        if len(words) != 1:
            return None
        key = normalize_key(words[0])
        return [key] if key else None
    compact = "".join(rest.split())
    parts = compact.split("+")
    if compact.endswith("++"):
        parts = parts[:-2] + ["+"]
    out = []
    for part in parts:
        key = normalize_key(part) if part else None
        if not key:
            return None
        out.append(key)
    return out


def comma_cases() -> list[str]:
    return [
        "press comma",
        "press comma (sample)",
        "press comma,",
        "press comma, comma",
        "press comma + shift",
        "press cmd + ,",
        "press cmd + shift comma",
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
    handoff = []
    for line, expected in positive_cases():
        parsed = parse_line(line)
        if not (isinstance(parsed, Command) and parsed.args.get("keys") == expected):
            continue
        wire = wire_line(parsed) if wire_line else parsed.raw
        handoff.append(
            dict(
                line=line,
                raw_keys=desktop_press_keys(parsed.raw),
                wire=wire,
                wire_keys=desktop_press_keys(wire),
                expected=expected,
                raw_ok=desktop_press_keys(parsed.raw) == expected,
                wire_ok=desktop_press_keys(wire) == expected,
            )
        )
    comma = []
    for line in comma_cases():
        parsed = parse_line(line)
        if not (isinstance(parsed, Command) and parsed.verb == "press"):
            continue
        expected = list(parsed.args["keys"])
        naive = "press " + "+".join(expected)
        wire = wire_line(parsed) if wire_line else parsed.raw
        comma.append(
            dict(
                line=line,
                expected=expected,
                naive=naive,
                wire=wire,
                naive_swift_ok=swift_press_keys(naive) == expected,
                naive_rust_ok=rust_press_keys(naive) == expected,
                wire_swift_ok=swift_press_keys(wire) == expected,
                wire_rust_ok=rust_press_keys(wire) == expected,
            )
        )
    return dict(
        cases=len(results),
        summary=summary,
        guards_rejected=sum(g["rejected"] for g in guards),
        guards=len(guards),
        legacy_preserved=sum(x["preserved"] for x in legacy),
        legacy=len(legacy),
        handoff_cases=len(handoff),
        raw_wire_ok=sum(h["raw_ok"] for h in handoff),
        wire_ok=sum(h["wire_ok"] for h in handoff),
        results=results,
        guard_results=guards,
        legacy_results=legacy,
        handoff_results=handoff,
        comma_cases=len(comma),
        comma_naive_swift_ok=sum(c["naive_swift_ok"] for c in comma),
        comma_naive_rust_ok=sum(c["naive_rust_ok"] for c in comma),
        comma_wire_swift_ok=sum(c["wire_swift_ok"] for c in comma),
        comma_wire_rust_ok=sum(c["wire_rust_ok"] for c in comma),
        comma_results=comma,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    print(json.dumps(run(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
