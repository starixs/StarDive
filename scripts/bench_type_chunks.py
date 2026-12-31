"""Measure UTF-16 chunk sizes emitted by the Python `type` planner."""

from __future__ import annotations

import argparse
import json

from freefall.act.events import HeldState, plan_events
from freefall.commands import Command

TYPED = {
    "ascii45": "x" * 45,
    "ascii2000": "x" * 2000,
    "emoji11": "\U0001f600" * 11,
    "emoji_mixed": "a" * 15 + "\U0001f600" * 5,
    "cjk_ext_b12": "\U00020000" * 12,
    "combining12": "e\u0301" * 12,
    "meeting_notes": "会议纪要：" + "进展顺利\U0001f600" * 5,
    "crlf_after_emoji": "a" * 17 + "\U0001f600\r\nb",
}


def chunks(text: str) -> list[str]:
    cmd = Command("type", {"text": text}, f"type {text!r}")
    return [e.text for e in plan_events(cmd, None, HeldState()) if e.kind == "unicode"]


def units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def measure() -> dict:
    cases = []
    for name, text in TYPED.items():
        parts = chunks(text)
        sizes = [units(part) for part in parts]
        cases.append(
            dict(
                name=name,
                chars=len(text),
                utf16_units=units(text),
                chunks=len(parts),
                chunk_units=sizes,
                max_chunk_units=max(sizes, default=0),
                chunks_over_20=sum(size > 20 for size in sizes),
                units_beyond_20=sum(max(0, size - 20) for size in sizes),
                preserved="".join(parts) == text,
                crlf_split=sum(1 for a, b in zip(parts, parts[1:]) if a.endswith("\r") and b.startswith("\n")),
                windows_normalized_preserved=(
                    "".join(part.replace("\r\n", "\n") for part in parts) == text.replace("\r\n", "\n")
                ),
            )
        )
    summary = dict(
        cases=len(cases),
        chunks_over_20=sum(c["chunks_over_20"] for c in cases),
        units_beyond_20=sum(c["units_beyond_20"] for c in cases),
        max_chunk_units=max(c["max_chunk_units"] for c in cases),
        preserved=sum(c["preserved"] for c in cases),
        crlf_split=sum(c["crlf_split"] for c in cases),
        windows_normalized_preserved=sum(c["windows_normalized_preserved"] for c in cases),
    )
    return dict(summary=summary, cases=cases)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="print the full JSON result")
    args = parser.parse_args()
    result = measure()
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(" ".join(f"{k}={v}" for k, v in result["summary"].items()))
    if not result["cases"]:
        return 2
    return int(
        any(
            row["chunks_over_20"]
            or not row["preserved"]
            or row["crlf_split"]
            or not row["windows_normalized_preserved"]
            for row in result["cases"]
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
