"""Offline tests for StarDive DSL key chords with mixed spaces and plus signs."""

from __future__ import annotations

import pytest

from freefall.commands import parse_line
from freefall.live.qwen_direct import dsl_to_stardive_line
from freefall.stardive.dsl import parse_dsl_line


@pytest.mark.parametrize(
    ("line", "combo", "keys"),
    [
        ("key ctrl shift+t", "ctrl+shift+t", ["control", "shift", "t"]),
        ("key option shift+n", "option+shift+n", ["option", "shift", "n"]),
        ("key shift cmd+4", "shift+cmd+4", ["shift", "cmd", "4"]),
        ("key ctrl shift+t.", "ctrl+shift+t", ["control", "shift", "t"]),
        ("Key ctrl shift+t", "ctrl+shift+t", ["control", "shift", "t"]),
        ("key cmd + c", "cmd+c", ["cmd", "c"]),
        ("key cmd + +", "cmd++", ["cmd", "+"]),
        ("key cmd++", "cmd++", ["cmd", "+"]),
        ("key cmd c", "cmd+c", ["cmd", "c"]),
        ("key shift enter", "shift+enter", ["shift", "return"]),
    ],
)
def test_dsl_key_chords_round_trip_to_press_line(line: str, combo: str, keys: list[str]) -> None:
    cmd = parse_dsl_line(line)
    assert cmd is not None and cmd.verb == "key" and cmd.args == {"combo": combo}
    wire = dsl_to_stardive_line(cmd, 1280, 800)
    assert wire is not None
    parsed = parse_line(wire)
    assert parsed is not None and parsed.verb == "press" and parsed.args["keys"] == keys


@pytest.mark.parametrize("line", ["key cmd+", "key cmd +", "Key findings show improvement", "key cmd + + extra +"])
def test_invalid_or_prose_key_lines_stay_rejected(line: str) -> None:
    assert parse_dsl_line(line) is None
