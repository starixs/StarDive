"""Key chords that mix whitespace and "+" in command lines."""

import pytest

from freefall import instant
from freefall.commands import Command, LineParser, Rejected, parse_line


def keys(line):
    p = parse_line(line)
    assert isinstance(p, Command), p
    assert p.verb == "press"
    return p.args["keys"]


@pytest.mark.parametrize(
    "line, expected",
    [
        ("press ctrl shift+t", ["control", "shift", "t"]),
        ("press option shift+n", ["option", "shift", "n"]),
        ("press cmd shift p", ["cmd", "shift", "p"]),
        ("press shift cmd+4", ["shift", "cmd", "4"]),
        ("press command shift t", ["cmd", "shift", "t"]),
        ("press cmd shift 4", ["cmd", "shift", "4"]),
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
    ],
)
def test_whitespace_chords_keep_every_key(line, expected):
    # Before, "press cmd shift 4" pressed only cmd and "press ctrl shift+t" was rejected.
    assert keys(line) == expected


@pytest.mark.parametrize(
    "combo",
    ["ctrl shift+t", "shift cmd+4", "cmd shift 4", "command shift + plus", "ctrl shift + t", "cmd + +"],
)
def test_chords_agree_with_instant(combo):
    intent = instant.match(f"press {combo}", platform="macos")
    assert intent == instant.Intent("press", keys=tuple(keys(f"press {combo}")))


@pytest.mark.parametrize(
    "line",
    [
        "press cmd+",
        "press cmd +",
        "press ctrl shift+",
        "press cmd shift foo",
        "press cmd shift ctrl alt option t",
        "press cmd + l;",
        "press the button",
    ],
)
def test_bad_chords_stay_rejected(line):
    p = parse_line(line)
    assert isinstance(p, Rejected) and "unknown key" in p.reason, p


def test_empty_press_is_rejected():
    p = parse_line("press")
    assert isinstance(p, Rejected) and "needs KEY" in p.reason


def test_non_modifier_note_after_key_keeps_first_key():
    # Existing leniency for a trailing note, e.g. a resolved status suffix.
    assert keys("press enter (skipped: an earlier line was refused)") == ["return"]
    assert keys("press escape (refused: guide mode never acts)") == ["escape"]


def test_line_parser_streams_whitespace_chord():
    p = LineParser(width=1280, height=800)
    assert p.feed("press ctrl shift+t\n")[0].args["keys"] == ["control", "shift", "t"]
    assert parse_line("press ctrl shift+t").source is None
