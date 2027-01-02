"""Offline unit tests for QuartzBackend optional field validation and unicode events."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import freefall.act.quartz as quartz_mod
from freefall.act.events import OSEvent
from freefall.act.quartz import QuartzBackend


def test_quartz_post_requires_key_and_keycode_and_handles_empty_unicode(monkeypatch):
    backend = QuartzBackend.__new__(QuartzBackend)
    backend.source = None
    backend.down_codes = {}
    backend.down_flags = {}
    sent = []
    unicode_calls = []
    backend._post = lambda event, flags: sent.append((event, flags))
    backend.Q = SimpleNamespace(
        CGEventCreateKeyboardEvent=lambda source, code, down: (code, down),
        CGEventKeyboardSetUnicodeString=lambda ev, length, text: unicode_calls.append((ev, length, text)),
    )
    monkeypatch.setattr(quartz_mod.time, "sleep", lambda _: None)

    with pytest.raises(ValueError, match="requires a key name"):
        backend.post(OSEvent("key_down"))
    with pytest.raises(ValueError, match="requires a keycode"):
        backend.post(OSEvent("key_down", key="return"))

    backend.post(OSEvent("unicode", text=None))
    backend.post(OSEvent("unicode", text=""))
    assert unicode_calls == []
    assert sent == []

    backend.post(OSEvent("unicode", text="a"))
    assert unicode_calls == [((0, True), 1, "a"), ((0, False), 1, "a")]
    assert sent == [((0, True), 0), ((0, False), 0)]


def test_quartz_system_unicode_keeps_the_whole_string(monkeypatch):
    """This backend only posts to the HID tap (system-wide input). The whole
    string must still travel in one down/up pair: the per-scalar split belongs
    to the macOS client's background (per-PID) path, not to this route."""
    backend = QuartzBackend.__new__(QuartzBackend)
    backend.source = None
    backend.down_codes = {}
    backend.down_flags = {}
    sent = []
    unicode_calls = []
    sleeps = []
    backend._post = lambda event, flags: sent.append((event, flags))
    backend.Q = SimpleNamespace(
        CGEventCreateKeyboardEvent=lambda source, code, down: (code, down),
        CGEventKeyboardSetUnicodeString=lambda ev, length, text: unicode_calls.append((ev, length, text)),
    )
    monkeypatch.setattr(quartz_mod.time, "sleep", lambda s: sleeps.append(s))

    backend.post(OSEvent("unicode", text="ab😀"))
    # One down/up pair carrying every UTF-16 unit of the string.
    assert unicode_calls == [((0, True), 4, "ab😀"), ((0, False), 4, "ab😀")]
    assert sent == [((0, True), 0), ((0, False), 0)]
    # Only the trailing settle sleep, no per-scalar gaps.
    assert sleeps == [0.004]
