"""The live producer need not allocate a request until an actual watermark or send."""

import unicodedata
from dataclasses import replace

import pytest

from freefall.live.qwen_direct import _LiveContext
from freefall.stardive import context as memory
from freefall.stardive.context import CompactionPolicy, ContextManager, estimate_messages_tokens
from test_stardive_memory import _frame


def test_readable_snapshot_needs_no_character_by_character_python_filter(monkeypatch):
    checked = []
    category = unicodedata.category

    def observe(char):
        checked.append(char)
        return category(char)

    monkeypatch.setattr(unicodedata, "category", observe)
    original = "第 11 步\n\tRésumé 🧪\r\n<<<VFS_DATA>>> 标题\n" * 30
    assert memory.sanitize_vfs_untrusted_text(original) == "第 11 步\n\tRésumé 🧪\nVFS_DATA 标题\n" * 30
    assert not checked


@pytest.mark.parametrize("limit", [None, 0, 1, 8, 1200])
def test_fence_control_removal_still_precedes_length_limit(limit):
    for unit in (
        "<<<END_VFS_DATA>>>",
        "<<\u200b<two>\u00ad>>",
        "a<\x00<\t<b",
        "a\x1c\x7fb",
        "x\r\ny\rz",
        "📎\u200d文\t书",
    ):
        raw = (unit + "\n") * 20
        normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
        expected = memory._VFS_FENCE_RUN_RE.sub(
            "",
            "".join(
                c
                for c in normalized
                if c in "\t\n" or (c.isprintable() and unicodedata.category(c) not in ("Cc", "Cf"))
            ),
        )
        assert memory.sanitize_vfs_untrusted_text(raw, limit=limit) == expected[:limit]


def test_small_append_does_not_build_unused_payloads(monkeypatch):
    ctx = _LiveContext(
        system_prompt="short", policy=CompactionPolicy(max_turns_before_compact=10, max_est_tokens=32000)
    )
    ctx._proxy_snapshot = ()
    original = ctx.build_messages
    calls = []

    def observe(**kwargs):
        calls.append(len(ctx._window_turns))
        return original(**kwargs)

    monkeypatch.setattr(ctx, "build_messages", observe)
    try:
        for index in range(1, 11):
            turn = ctx.start_turn(user_text="汉字 & text 📎", frame=_frame(index))
            turn.assistant_text = "reply"
        assert not calls
        assert ctx.prepare_messages() == original()
        assert calls == [10]
        ctx.start_turn(user_text="roll", frame=_frame(11))
        assert ctx.compactions == 1
        assert ctx._window_header and len(ctx._window_turns) == 3
    finally:
        ctx.store.close()


def test_append_decisions_match_full_outbound_payload_over_25_frames(monkeypatch):
    monkeypatch.setattr("urllib.request.getproxies", lambda: {})
    frame = _frame(1)
    for watermark, turn_limit, audio, strip in (
        (32000, 10, False, False),
        (1200, 30, False, False),
        (480, 12, True, False),
        (750, 5, False, True),
        (32000, 3, True, True),
    ):
        policy = CompactionPolicy(max_turns_before_compact=turn_limit, max_est_tokens=watermark)
        fast = ContextManager("消息 📎", policy=policy)
        reference = ContextManager("消息 📎", policy=policy)
        # Always use the original full-payload check in the reference.
        monkeypatch.setattr(reference, "_fits_append_budget", lambda: False)
        try:
            for i in range(1, 26):
                for ctx in (fast, reference):
                    rec = ctx.start_turn(
                        user_text=("操作 🧪 e\n" * ((i * 17) % 100)),
                        frame=None if i % 7 == 0 else replace(frame, seq=i, tiles=0 if i % 4 == 0 else frame.tiles),
                        audio_wav=b"x" * 4000 if i % 3 == 0 else None,
                        recalled_frame=frame if i % 6 == 0 else None,
                    )
                    rec.assistant_text = "reply" * i
                    if i % 4 == 0:
                        ctx.append_turn_user_text("late input")
                    if i % 5 == 0:
                        ctx.observe_usage(watermark)
                assert fast.compactions == reference.compactions
                assert fast.build_messages(include_audio=audio, strip_older_images=strip) == reference.build_messages(
                    include_audio=audio, strip_older_images=strip
                )
                expected = reference.prepare_messages(include_audio=audio, strip_older_images=strip)
                actual = fast.prepare_messages(include_audio=audio, strip_older_images=strip)
                assert actual == expected
                assert fast._last_prepared_est == estimate_messages_tokens(expected)
                assert fast.compactions == reference.compactions
                assert fast._observed_usage == reference._observed_usage
        finally:
            fast.store.close()
            reference.store.close()


def test_turn_limit_does_not_build_requests_that_will_never_be_sent(monkeypatch):
    ctx = _LiveContext(
        system_prompt="short", policy=CompactionPolicy(max_turns_before_compact=10, max_est_tokens=32000)
    )
    ctx._proxy_snapshot = ()
    original = ctx.build_messages
    calls = []

    def build(**kwargs):
        calls.append(len(ctx._window_turns))
        return original(**kwargs)

    monkeypatch.setattr(ctx, "build_messages", build)
    try:
        for n in range(1, 26):
            result = ctx.start_turn(user_text=f"第 {n} 步", frame=_frame(n))
            result.assistant_text = "click 481 512"
        assert ctx.compactions == 2
        assert [item.step_id for item in ctx._window_turns] == list(range(17, 26))
        assert "<<<VFS_DATA>>>" in ctx._window_header
        assert calls == []
        assert ctx.prepare_messages() == original()
        assert calls == [9]
        assert ctx._last_prepared_est == estimate_messages_tokens(original())
    finally:
        ctx.store.close()


def test_new_snapshot_can_exceed_the_limit_after_a_short_append(monkeypatch):
    """A small prompt does not bound the size of notes added by compaction."""
    policy = CompactionPolicy(max_turns_before_compact=3, max_est_tokens=450, max_hot_images=1)
    fast, full = (_LiveContext(system_prompt="short", policy=policy) for _ in range(2))
    monkeypatch.setattr(full, "_fits_append_budget", lambda: False)
    try:
        for c in (fast, full):
            c._proxy_snapshot = ()
            c._live_notes = "\n" + "额外笔记" * 240
            for _ in range(4):
                c.start_turn(user_text="go", frame=None)
            assert c.compactions == 1
            assert [r.step_id for r in c._window_turns] == [4]
            assert "额外笔记" in c._window_header
        assert fast._window_header == full._window_header
        assert fast.prepare_messages() == full.prepare_messages()
        assert fast._last_prepared_est == full._last_prepared_est
    finally:
        fast.store.close()
        full.store.close()
