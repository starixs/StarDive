"""A Private planner must recheck every image after a capture hold or Stop."""

import asyncio
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from freefall.commands import parse_line
from freefall.config import Config
from freefall.providers.fake import FakeProvider
from freefall.server.session import HEADER, Session

HELD = "frame held: focused password field has no bounds"


def push(session, seq):
    data = BytesIO()
    Image.new("RGB", (64, 48), (seq, 0, 0)).save(data, "JPEG")
    session.media(HEADER.pack(1, 0.5, seq) + data.getvalue())


async def setup():
    s = Session(Config(provider="fake", decider="fake", frames_per_turn=4, log_sessions=False), ws=AsyncMock())
    await s.create(dict(mode="drive", modes=["drive"], capture="screen", capabilities=["draw"]))
    s.request = AsyncMock(return_value={"ok": True})
    received = []
    model = FakeProvider()

    async def stream(messages, *, images, **kw):
        received.append(["zoom" if f.label else f.seq for f in images])
        yield 'answer "A heading"\ndone "ok"\n'

    model.stream = stream
    b = s.brain(planning=True, model=model)
    b.cfg.max_turns = 1
    b.cfg.verify_done = False
    b.cfg.frames_held_max_s = 0
    return s, b, received


@pytest.mark.parametrize("recover", [False, True])
def test_hold_arrives_while_the_planner_waits_for_elements(recover):
    async def run():
        s, b, received = await setup()
        try:
            push(s, 1)

            async def read(seq, width, height, **_kw):
                if seq == 1:
                    s.note_frames_held(HELD)
                    if recover:
                        s.note_frames_held(None)
                        push(s, 2)

            b.elements.wait_for = read
            result = await b.run("Read the heading")
            if recover:
                assert received == [[2]] and result.status == "done"
            else:
                assert not received and result.status != "done"
                assert HELD in (result.error or result.summary)
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("boundary", ["hold", "stop", "none"])
def test_history_and_inspect_keep_only_images_from_the_current_capture(boundary):
    async def run():
        s, b, received = await setup()
        try:
            push(s, 1)
            command = parse_line("inspect 0 0 8 8", width=64, height=48)
            b._inspect(command, s.ring.newest())
            if boundary == "hold":
                s.note_frames_held(HELD)
                push(s, 2)
                s.note_frames_held(None)
            elif boundary == "stop":
                await s.stop()
                after = s.clock.now() + 1
                s.clock.now = lambda: after
            push(s, 3)
            await s.fresh()
            b._inspect(command, s.ring.newest())
            push(s, 4)
            result = await b.run("Read the heading")
            assert result.status == "done"
            expected = [1, 3, 4, "zoom", "zoom"] if boundary == "none" else [3, 4, "zoom"]
            assert received == [expected]
        finally:
            await s.close()

    asyncio.run(run())
