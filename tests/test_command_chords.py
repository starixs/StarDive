"""Key chords that mix whitespace and "+" in command lines."""

import asyncio

import pytest

from freefall import instant
from freefall.commands import Command, LineParser, Rejected, parse_line, wire_line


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


def desktop_press_keys(line):
    """Mirror the desktop parsers (`clients/core/src/lines.rs` combo and Swift
    `Keys.parseCombo`): only "+" joins keys, `cmd++` is cmd and "+"."""
    assert line.startswith("press "), line
    rest = line[len("press ") :]
    if "+" not in rest:
        return [rest.split()[0].lower()]
    text = "".join(rest.split()).lower()
    keys = text.split("+")
    if text.endswith("++"):
        keys = keys[:-2] + ["+"]
    assert all(keys), line
    return keys


@pytest.mark.parametrize(
    "line, wire",
    [
        ("press ctrl shift+t", "press control+shift+t"),
        ("press shift n", "press shift+n"),
        ("press option shift+n", "press option+shift+n"),
        ("press cmd shift p", "press cmd+shift+p"),
        ("press shift cmd+4", "press shift+cmd+4"),
        ("press command shift t", "press cmd+shift+t"),
        ("press cmd shift 4", "press cmd+shift+4"),
        ("press shift enter", "press shift+return"),
        ("press control shift tab", "press control+shift+tab"),
        ("press cmd option esc", "press cmd+option+escape"),
        ("press ctrl shift + t", "press control+shift+t"),
        ("press command shift + plus", "press cmd+shift++"),
        ("press cmd + +", "press cmd++"),
        ("press cmd++", "press cmd++"),
        ("press cmd + shift + t", "press cmd+shift+t"),
        ("press shift + t", "press shift+t"),
        ("press cmd + l", "press cmd+l"),
        ("hotkey ctrl shift+t", "press control+shift+t"),
        ("Key cmd shift 4", "press cmd+shift+4"),
        ("press cmd+shift+t", "press cmd+shift+t"),
        ("press enter (skipped: an earlier line was refused)", "press return"),
    ],
)
def test_wire_line_serializes_chords_for_desktop_parsers(line, wire):
    # The desktop parsers only join keys with "+"; the raw whitespace chord
    # lost keys there (`press shift n` pressed only shift, `press ctrl
    # shift+t` pressed ctrlshift+t). The wire line must keep every planned key,
    # and the model text stays on Command.raw for display.
    cmd = parse_line(line)
    assert isinstance(cmd, Command) and cmd.verb == "press"
    assert cmd.raw == line
    out = wire_line(cmd)
    assert out == wire
    assert desktop_press_keys(out) == cmd.args["keys"]


def swift_tokens(line):
    """Mirror Swift `Commands.swift` argument splitting and key normalization:
    `press` splits arguments on spaces and commas before `Keys.normalize`."""
    rest = line[len("press ") :]
    tokens = [t for t in rest.replace(",", " ").split() if t]
    from freefall.act.keys import normalize_key

    return [normalize_key(t) for t in tokens]


@pytest.mark.parametrize(
    "line",
    ["press comma", "press comma (sample)", "press comma,", "press comma, comma"],
)
def test_wire_line_spells_a_single_comma_key(line):
    # The Swift parser splits `press` arguments on commas, so `press ,`
    # was rejected on macOS; the canonical `press comma` parses on both
    # desktop clients. Trailing notes and commas must not leak to the wire.
    cmd = parse_line(line)
    assert isinstance(cmd, Command) and cmd.verb == "press"
    assert cmd.args["keys"] == [","]
    out = wire_line(cmd)
    assert out == "press comma"
    assert swift_tokens(out) == [","]


def test_chords_keep_comma_inside_plus_form():
    for line, expected in (("press cmd + ,", ["cmd", ","]), ("press cmd + shift comma", ["cmd", "shift", ","])):
        cmd = parse_line(line)
        assert isinstance(cmd, Command) and cmd.args["keys"] == expected, line
        out = wire_line(cmd)
        assert out.endswith("+,") and desktop_press_keys(out) == expected, out


def test_wire_line_keeps_already_canonical_raw_lines():
    # Desktop clients accept these aliases and a single "+"-joined chord, so the
    # raw model line already presses every planned key and stays on the wire
    # (benchmarks and declined-action reports keep the model's own spelling).
    cases = (
        ("keypress cmd+r", ["cmd", "r"]),
        ("press cmd+r", ["cmd", "r"]),
        ("hotkey shift+t", ["shift", "t"]),
        ("key cmd++", ["cmd", "+"]),
        ("press return", ["return"]),
    )
    for line, expected in cases:
        cmd = parse_line(line)
        assert isinstance(cmd, Command) and cmd.verb == "press"
        assert cmd.args["keys"] == expected
        assert wire_line(cmd) == line
        # The desktop parsers normalize the verb alias before parsing the chord.
        assert desktop_press_keys(wire_line(cmd).replace(line.split(maxsplit=1)[0], "press", 1)) == expected


def test_wire_line_leaves_other_lines_alone():
    for line in ("click 10 20", 'type "hello"', "waited", "scroll 10 20 0 -3"):
        cmd = parse_line(line)
        if cmd is not None:
            assert wire_line(cmd) == cmd.raw
    # A literal "+" key alone stays as written: a bare "press +" is invalid.
    plus = parse_line("press plus")
    assert plus.args["keys"] == ["+"]
    assert wire_line(plus) == "press plus"

    class Table:
        table = "t1"

        def get(self, n):
            return dict(role="AXButton", title="Send") if n == 2 else None

    assert wire_line(parse_line("press #2", elements=Table())) == "press #2"


def test_session_sends_plus_chord_to_the_desktop(monkeypatch):
    from brain_host import as_brain_host
    from test_elements import client
    from test_server import send, until

    as_brain_host(monkeypatch, "macos")

    async def run():
        async with client() as (ws, s):
            work = asyncio.create_task(s.call("act", lines=["press ctrl shift+t"]))
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == "press control+shift+t"
            assert desktop_press_keys(c["line"]) == ["control", "shift", "t"]
            await send(ws, "computer.command.results", results=[dict(cmd_id=c["cmd_id"], at=1, ok=True)])
            out = await work
            assert out[-1].startswith("press ctrl shift+t")  # display keeps model text

    asyncio.run(run())
