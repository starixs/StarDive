"""Offline tests for event-loop offload, shared decode cache, and fast thumb decode in Brain."""

from __future__ import annotations

import asyncio
import io
import threading
import types

from PIL import Image, ImageDraw

from freefall.brain.loop import OSCILLATION_DIFF_MAX, Brain, BrainConfig, RunResult
from freefall.types import DisplayGeometry, Frame


def _make_jpeg(w: int, h: int, badge_color: tuple[int, int, int]) -> bytes:
    img = Image.new("RGB", (w, h), (30, 40, 50))
    draw = ImageDraw.Draw(img)
    draw.rectangle((10, 10, 26, 26), fill=badge_color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _make_frame(seq: int, jpeg: bytes, w: int = 320, h: int = 180) -> Frame:
    return Frame(
        seq=seq,
        jpeg=jpeg,
        width=w,
        height=h,
        t=float(seq),
        changed=True,
        display=DisplayGeometry(display_id=1, x=0.0, y=0.0, width_pt=float(w), height_pt=float(h), scale=1.0),
        meta={"display": 1, "scale": 1.0, "region": [0, 0, w, h], "windows": []},
    )


def _minimal_brain(frames: list[Frame], quiet_looks: list[tuple[Frame, Frame]]) -> Brain:
    brain = object.__new__(Brain)
    brain.cfg = BrainConfig()
    brain.ring = types.SimpleNamespace(
        changes=len(frames),
        latest=lambda n: list(frames),
        newest=lambda: frames[-1],
    )
    brain.feedback = []
    brain._turn_actions = ["click 200 120"]
    brain._prev_actions = ["click 200 120"]
    brain._turn_points = [(200.0, 120.0)]
    brain._turn_arrows = []
    brain._turn_frames = list(frames)
    brain._turn_acted = 2
    brain._turn_gap = False
    brain._turn_anchor = frames[-1]
    brain._quiet_looks = list(quiet_looks)
    brain._repeat_streak = 0
    brain._repeat_blocked = []
    brain._refused_streak = 0
    brain._unread_streak = 0
    brain._refused_turn = False
    brain._no_line_turn = False
    brain._seq_at_mutation = None
    brain._last_dispatch_t = None
    brain._last_dispatch_client_t = None
    brain._stopping = lambda: False
    brain._frames_held_now = lambda: False
    brain.killswitch = types.SimpleNamespace(stopped=False, reason="")
    return brain


def test_after_repeat_async_and_thumb_async_offload_off_event_loop(monkeypatch):
    f0 = _make_frame(1, _make_jpeg(320, 180, (250, 20, 20)))
    f1 = _make_frame(2, _make_jpeg(320, 180, (20, 250, 20)))
    f2 = _make_frame(3, _make_jpeg(320, 180, (20, 20, 250)))
    brain = _minimal_brain([f0, f1, f2], [(f0, f1)])

    main_tid = threading.get_ident()
    decode_threads: list[int] = []
    orig_open = Image.open

    def tracking_open(*args, **kwargs):
        decode_threads.append(threading.get_ident())
        return orig_open(*args, **kwargs)

    monkeypatch.setattr(Image, "open", tracking_open)

    async def run():
        result = RunResult(status="ok")
        stuck = await brain._after_repeat_async(0, result)
        assert not stuck
        assert brain._repeat_streak == 1
        thumb = await brain._thumb_bytes_async(f2)
        assert thumb is not None and len(thumb) == 32 * 18

    asyncio.run(run())
    assert decode_threads, "expected Pillow Image.open to be invoked"
    assert all(tid != main_tid for tid in decode_threads), f"decoded on main loop thread: {decode_threads}"


def test_shared_frame_decode_cache_deduplicates_overlapping_frames(monkeypatch):
    f0 = _make_frame(1, _make_jpeg(320, 180, (250, 20, 20)))
    f1 = _make_frame(2, _make_jpeg(320, 180, (20, 250, 20)))
    f2 = _make_frame(3, _make_jpeg(320, 180, (20, 20, 250)))
    # f0 and f1 appear in frames AND twice in quiet_looks; each unique Frame must decode once.
    looks = ((f0, f1), (f1, f0))
    orig_open = Image.open
    calls = 0

    def counting_open(*args, **kwargs):
        nonlocal calls
        calls += 1
        return orig_open(*args, **kwargs)

    monkeypatch.setattr(Image, "open", counting_open)
    assert Brain._compute_changed_only_elsewhere([(200.0, 120.0)], (f0, f1, f2), looks, 2, 0.02) is True
    assert calls == 3

    calls = 0
    ok, reason = Brain._compute_visual_progress(f0, f2, (f0, f1, f2), looks, 2, 0.02)
    assert not ok and reason == "unrelated_change_only"
    assert calls == 3


def test_thumb_bytes_uses_jpeg_draft_within_oscillation_tolerance():
    img = Image.effect_noise((640, 360), 40).convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=75)
    frame = _make_frame(1, buf.getvalue(), w=640, h=360)

    brain = object.__new__(Brain)
    got = brain._thumb_bytes(frame)
    assert got is not None and len(got) == 32 * 18

    with Image.open(io.BytesIO(frame.jpeg)) as full:
        expected = full.convert("L").resize((32, 18)).tobytes()
    mean_diff = sum(abs(a - b) for a, b in zip(got, expected)) / len(got)
    assert mean_diff < OSCILLATION_DIFF_MAX / 2


def test_stop_during_final_thumb_bytes_async_returns_stopped_with_reason(monkeypatch):
    from test_brain import _live

    brain, _, _, _ = _live("wait 10\n", max_turns=1)
    brain.cfg.max_turns_hard = 2
    brain.cfg.early_done_threshold = None
    jpeg = _make_jpeg(320, 180, (250, 20, 20))
    frame = _make_frame(1, jpeg)
    brain.ring.push(frame)

    orig_to_thread = asyncio.to_thread
    thumb_calls = 0

    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()

        async def gated_to_thread(func, /, *args, **kwargs):
            nonlocal thumb_calls
            if getattr(func, "__name__", "") == "_thumb_bytes":
                thumb_calls += 1
                if thumb_calls == 2:
                    started.set()
                    await release.wait()
            return await orig_to_thread(func, *args, **kwargs)

        monkeypatch.setattr(asyncio, "to_thread", gated_to_thread)
        task = asyncio.create_task(brain.run("wait briefly"))
        await asyncio.wait_for(started.wait(), timeout=2.0)
        brain.killswitch.trigger("esc twice")
        release.set()
        return await task

    result = asyncio.run(scenario())
    assert thumb_calls == 2
    assert result.status == "stopped"
    assert result.summary == "esc twice"
    assert result.stop_detail == ""


def test_stop_during_after_repeat_async_wins_over_stuck(monkeypatch):
    f0 = _make_frame(1, _make_jpeg(320, 180, (250, 20, 20)))
    f1 = _make_frame(2, _make_jpeg(320, 180, (20, 250, 20)))
    f2 = _make_frame(3, _make_jpeg(320, 180, (20, 20, 250)))
    brain = _minimal_brain([f0, f1, f2], [(f0, f1)])
    # Third attempt skipped: without KillSwitch, _after_repeat would mark status="stuck".
    brain._repeat_streak = 1
    brain._repeat_blocked = ["click 200 120"]

    # Control: without stop, real comparison returns True and marks stuck.
    control = RunResult(status="ok")
    assert asyncio.run(brain._after_repeat_async(0, control)) is True
    assert control.status == "stuck"

    # With KillSwitch triggered while awaiting the comparison thread, stopped must win over stuck.
    brain2 = _minimal_brain([f0, f1, f2], [(f0, f1)])
    brain2._repeat_streak = 1
    brain2._repeat_blocked = ["click 200 120"]
    orig_to_thread = asyncio.to_thread

    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()

        async def gated_to_thread(func, /, *args, **kwargs):
            if getattr(func, "__name__", "") == "_compute_changed_only_elsewhere":
                started.set()
                await release.wait()
            return await orig_to_thread(func, *args, **kwargs)

        monkeypatch.setattr(asyncio, "to_thread", gated_to_thread)
        result = RunResult(status="ok")
        task = asyncio.create_task(brain2._after_repeat_async(0, result))
        await asyncio.wait_for(started.wait(), timeout=2.0)
        brain2.killswitch.stopped = True
        brain2.killswitch.reason = "esc twice"
        release.set()
        assert await task is True
        return result

    stopped_result = asyncio.run(scenario())
    assert stopped_result.status == "stopped"
    assert stopped_result.summary == "esc twice"
    assert stopped_result.error is None
