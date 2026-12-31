"""Adapted from Freefall v0.4.0 (PR 936, MIT).

When the repeat guard skips every action of a turn, `done` must not report success.

The third copy of the same actions never runs (the repeat guard skips it),
so nothing in the turn was done and nothing could change the screen. A
step_done score that would pass, or no verifier at all, must not turn that
into `done`.
"""

import asyncio

import pytest

from freefall.decide.fake import FakeDecider
from test_brain import _clicks, _live


@pytest.mark.parametrize("verify_done", [True, False])
def test_click_wait_done_after_the_repeat_guard_skips_the_click(verify_done):
    """click, click, then (the third click is skipped) wait and done."""
    click = "click 102 390 left\n"
    brain, _, backend, _ = _live(
        [click, click, click + 'wait 1000\ndone "Opened the Wi-Fi pane."\n'],
        decider=FakeDecider({"risk": 0, "step_done": 0.99}),
        early_done_threshold=None,
        verify_done=verify_done,
    )
    result = asyncio.run(brain.run("show the Wi-Fi pane"))
    assert _clicks(backend) == 2  # the third click never ran
    assert result.status != "done", result
    assert result.status in ("stuck", "no_effect"), result
    assert "click 102 390 left" in result.error


@pytest.mark.parametrize("verify_done", [True, False])
def test_done_after_a_skipped_third_keypress_is_not_done(verify_done):
    """A key press is outside the click/Return no-change
    check, so only the repeat guard knows the third press never ran."""
    press = "press right\n"
    brain, _, backend, _ = _live(
        [press, press, press + 'done "Pressed Right three times"\n'],
        decider=FakeDecider({"risk": 0, "step_done": 0.7}),  # passes final verification, not early completion
        verify_done=verify_done,
    )
    result = asyncio.run(brain.run("Press Right exactly three times"))
    assert [e.key for e in backend.posted if e.kind == "key_down"] == ["right", "right"]
    assert result.status != "done", result
    assert result.status == "stuck" and "press right" in result.error, result


def test_skipped_typing_does_not_expose_the_text_in_the_result():
    line = 'type "sample message"\n'
    brain, _, backend, _ = _live([line, line, line + 'done "sent"\n'], verify_done=False)
    result = asyncio.run(brain.run("fill the box"))
    assert [e.text for e in backend.posted if e.kind == "unicode"] == ["sample message"] * 2
    assert result.status == "stuck"
    assert "type [redacted]" in result.error and "sample message" not in result.error


@pytest.mark.parametrize("last", ["", "press right\npress left\n"])
def test_done_is_still_allowed_after_no_action_or_a_partial_skip(last):
    press = "press right\n"
    brain, _, backend, _ = _live([press, press, last + 'done "finished"\n'], verify_done=False)
    result = asyncio.run(brain.run("finish the sequence"))
    expected = ["right", "right"] + (["left"] if last else [])
    assert [e.key for e in backend.posted if e.kind == "key_down"] == expected
    assert result.status == "done" and result.summary == "finished"
