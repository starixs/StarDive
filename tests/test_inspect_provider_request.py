"""Check the images a planner actually receives after an inspect turn (#1864)."""

import asyncio
import base64
from contextlib import closing
from dataclasses import replace
from io import BytesIO

import pytest
from PIL import Image

from brain_host import as_brain_host
from freefall.capture.ring import FrameRing
from freefall.providers.openai_responses import inputs
from freefall.types import DisplayGeometry, Frame
from test_annotations import recording_brain


def screen(t, gray, display=11, *, targets=False):
    image = Image.new("L", (128, 96), gray)
    if targets:
        # Give equal-sized crops different pixels so swapping them is observable.
        image.paste(0, (16, 16, 40, 40))
        image.paste(255, (80, 16, 104, 40))
    buf = BytesIO()
    image.save(buf, "JPEG")
    return Frame(buf.getvalue(), *image.size, t, display=DisplayGeometry(display, 0, 0, *image.size, scale=1))


def jpeg(part):
    assert part["type"] == "input_image"
    prefix, data = part["image_url"].split(",", 1)
    assert prefix == "data:image/jpeg;base64"
    return base64.b64decode(data, validate=True)


@pytest.mark.parametrize(("screens", "display"), [(1, 22), (4, 11)], ids=["switch-and-evict", "four-screens"])
def test_inspect_pixels_follow_the_numbered_screens_in_the_responses_input(monkeypatch, screens, display):
    as_brain_host(monkeypatch, "macos")
    brain, _ = recording_brain(["inspect 16 16 24 24\ninspect 80 16 24 24\n", 'done "OK"\n'])
    monkeypatch.setattr(brain.clock, "now", lambda: 0.5)
    brain.cfg.frames_per_turn = 4
    brain.ring = FrameRing(screens)
    original = screen(0.3, 128, targets=True)
    current = screen(0.4, 192, display)
    frames = [screen(0.1, 48), screen(0.2, 96), original]
    for frame in frames:
        brain.ring.push(frame)

    requests = []
    stream = brain.provider.stream

    def capture(messages, *, images, **options):
        requests.append(inputs(messages, images)[-1]["content"])
        if len(requests) == 1:
            # The inspect commands refer to the screen already sent, even if the ring advances.
            brain.ring.push(current)
        return stream(messages, images=images, **options)

    brain.provider.stream = capture
    with closing(brain.tasks):
        asyncio.run(brain.run("Explain the two regions"))
    first, second = requests
    assert jpeg(first[-1]) == original.jpeg
    text, *parts = second
    assert text["type"] == "input_text"
    assert len(parts) == screens + 2
    assert [jpeg(p) for p in parts[:screens]] == [f.jpeg for f in (frames + [current])[-screens:]]
    assert f"image {screens} for screen coordinates" in text["text"]
    assert f"Image {screens + 1} shows inspect (16, 16, 40, 40)" in text["text"]
    assert f"Image {screens + 2} shows inspect (80, 16, 104, 40)" in text["text"]
    with Image.open(BytesIO(jpeg(parts[-2]))) as left, Image.open(BytesIO(jpeg(parts[-1]))) as right:
        assert left.convert("L").getextrema()[1] < 32
        assert right.convert("L").getextrema()[0] > 223


@pytest.mark.parametrize(
    "pattern,limit,expected",
    [("AAABBA", 6, [3, 5, 6]), ("ABA", 3, [1, 2, 3]), ("AAA", 1, [3])],
)
def test_only_local_heartbeats_share_a_planner_image(monkeypatch, pattern, limit, expected):
    as_brain_host(monkeypatch, "macos")
    brain, _ = recording_brain(["inspect 4 5 10 8\ninspect 34 5 10 8\n", 'done "OK"\n'])
    brain.cfg.frames_per_turn = limit
    brain.ring = FrameRing(8)
    for i, color in enumerate(pattern):
        frame = screen(i * 2, 80 if color == "A" else 160)
        frame.changed = not i or color != pattern[i - 1]
        frame.meta = {"backend": "fixture", "verified_t": frame.t + 1, "grab_ms": i}
        brain.ring.push(frame)
    history = brain.ring.latest(8)
    requests = []
    stream = brain.provider.stream

    def capture(messages, *, images, **options):
        requests.append((list(images), inputs(messages, images)[-1]["content"]))
        return stream(messages, images=images, **options)

    brain.provider.stream = capture
    with closing(brain.tasks):
        assert asyncio.run(brain.run("Explain the fields")).status == "done"
    (screens, _), (images, parts) = requests
    assert [f.seq for f in screens] == expected
    assert screens[-1] is brain.ring.newest()
    assert brain.ring.latest(8) == history
    assert images[:-2] == screens
    assert [jpeg(part) for part in parts[1:]] == [f.jpeg for f in images]
    assert f"Use image {len(expected)} for screen coordinates" in parts[0]["text"]
    assert f"Image {len(expected) + 1} shows inspect (4, 5, 14, 13)" in parts[0]["text"]
    assert f"Image {len(expected) + 2} shows inspect (34, 5, 44, 13)" in parts[0]["text"]


def test_heartbeat_keeps_distinct_observations():
    from freefall.brain.loop import _repeated_capture

    first = screen(1, 80)
    first.meta = {"backend": "fixture"}
    second = replace(first, t=3, seq=1, changed=False)
    assert _repeated_capture(first, second, None)
    assert not _repeated_capture(first, second, 2)
    for change in (
        dict(changed=True),
        dict(diff=0.01),
        dict(seq=2),
        dict(t=1),
        dict(width=64),
        dict(label="inspection"),
        dict(display=replace(first.display, x=5)),
        dict(meta={"backend": "other"}),
        dict(jpeg=second.jpeg + b"\x00"),
    ):
        assert not _repeated_capture(first, replace(second, **change), None)
    for key in ("focus", "captured", "ordinal", "region", "hold_generation", "unknown"):
        marked = {"backend": "fixture", key: 1}
        assert not _repeated_capture(replace(first, meta=marked), second, None)
        assert not _repeated_capture(first, replace(second, meta=marked), None)


@pytest.mark.parametrize("line", ["move 70 45", "release shift", ""], ids=["move", "release", "takeover"])
def test_local_heartbeats_do_not_cross_moves_or_key_up(monkeypatch, line):
    from test_brain import make

    as_brain_host(monkeypatch, "macos")
    brain, provider, backend, _ = make([f"hold shift\n{line}\n", 'done "OK"\n'], frames_per_turn=3, verify_done=False)
    brain.ring = FrameRing(3)
    first = screen(0.5, 80)
    first.meta = {"backend": "fixture"}
    brain.ring.push(first)
    now = first.t
    monkeypatch.setattr(brain.clock, "now", lambda: now)

    def heartbeat():
        nonlocal now
        now += 2
        brain.ring.push(replace(first, t=now, changed=False))
        return 2  # user idle after the interrupted turn released Shift

    execute = brain.executor.execute

    async def dispatch(cmd, frame):
        nonlocal now
        now += 0.05
        result = await execute(cmd, frame)
        if cmd.verb in ("hold", "move", "release"):
            heartbeat()
        if cmd.verb == "hold" and not line:
            brain.interrupt()
        return result

    brain.user_idle = heartbeat
    brain.executor.execute = dispatch
    with closing(brain.tasks):
        assert asyncio.run(brain.run("Explain the sample")).status == "done"
    assert [call["images"] for call in provider.calls] == [1, 3]
    assert [e.kind for e in backend.posted].count("key_up") == 1
    assert brain._last_dispatch_t == first.t + 0.05
