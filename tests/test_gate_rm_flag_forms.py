"""Separated and long `rm` flags must deny like the combined `rm -rf`."""

from __future__ import annotations

import asyncio

import pytest

from freefall.commands import parse_line
from freefall.safety import gate


@pytest.mark.parametrize(
    "text",
    [
        "rm -r -f /tmp/build",
        "rm -f -r build",
        "rm -R -F build",
        "rm -r -v -f build",
        "rm -v -r -f -i build",
        "rm -i -r -f build",
        "rm --recursive --force build",
        "rm --force --recursive build",
        "rm -r --force build",
        "rm --recursive -f build",
        "rm -f --recursive build",
        "rm -R --force /tmp/x",
        "echo hi && rm -r -f /tmp/x",
        "true; rm -f -R ./cache",
        "/bin/rm -r -f /tmp/x",
        "command rm -R --force /var/tmp/x",
    ],
)
def test_separated_recursive_force_is_denied(text):
    verdict = gate.SafetyGate(platform="macos").text_rules(text)
    assert verdict is not None and verdict.action == "deny"


def test_separated_flags_typed_in_pieces_deny_on_return():
    g = gate.SafetyGate(platform="macos")
    for piece in ('type "rm -r "', 'type "-f /tmp/build"'):
        g.track_line(parse_line(piece))
    verdict = g.line_check(parse_line("press return"))
    assert verdict is not None and verdict.action == "deny"


def test_separated_flags_deny_even_with_risk_off():
    cmd = parse_line('type "rm -r -f /tmp/build"')
    verdict = asyncio.run(gate.SafetyGate(platform="macos", mode="off").check(cmd))
    assert verdict.action == "deny"


@pytest.mark.parametrize(
    "text",
    [
        "rm -r build",
        "rm -f tmp.log",
        "rm --recursive build",
        "rm --force tmp.log",
        "rm -r -i build",
        "rm -r -- -f",
        "rm build.txt",
        "perform -r -f",
        "please format the report",
    ],
)
def test_safe_rm_forms_stay_allowed(text):
    assert gate.SafetyGate(platform="macos").text_rules(text) is None


def test_adversarial_option_chain_stays_fast():
    text = "rm " + "-v " * 664 + "build"
    g = gate.SafetyGate(platform="macos")
    assert g.text_rules(text) is None
    assert g.text_rules("rm " + "-v " * 663 + "-r") is None
