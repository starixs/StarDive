"""A Live check must not inspect a suspended frame or report a result for a retired one."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from freefall.live.agent import LiveAgent
from freefall.live.fake import FakeLiveBackend
from test_live import run_with_session


def _new_screen(session):
    old = session.ring.newest()
    session._accept_frame(2.0, old.seq + 1, old.jpeg, old.width, old.height, received_at=session.clock.now())
    return session.ring.newest()


@pytest.mark.parametrize("resume", [False, True])
def test_check_waits_for_fresh_pixels_after_a_hold(resume):
    async def check(s, _):
        decide = AsyncMock(return_value=[SimpleNamespace(probability=0.9)])
        agent = LiveAgent(s, FakeLiveBackend(), None, SimpleNamespace(decide=decide))
        s.note_frames_held("private fixture")
        if resume:
            s.note_frames_held(None)
        result = await agent.tool_check()
        assert not result["ok"] and "held" in result["error"]
        assert "private fixture" not in result["error"]
        decide.assert_not_awaited()
        assert agent.metrics.decisions == 0
        if not resume:
            s.note_frames_held(None)
        frame = _new_screen(s)
        assert (await agent.tool_check())["answer"] == "yes"
        assert decide.await_args.kwargs["images"] == [frame]
        assert agent.metrics.decisions == 1

    run_with_session(check)


@pytest.mark.parametrize("when", ["before", "action", "metadata", "decision"])
def test_check_revalidates_the_frame_across_awaits(monkeypatch, when):
    async def check(s, _):
        reached = asyncio.Event()
        proceed = asyncio.Event()
        calls = []

        async def wait():
            reached.set()
            await proceed.wait()

        async def decide(questions, images):
            calls.extend(images)
            if when == "decision":
                await wait()
            return [SimpleNamespace(probability=0.9)]

        agent = LiveAgent(s, FakeLiveBackend(), None, SimpleNamespace(decide=decide))
        frame = s.ring.newest()
        if when in ("before", "action"):
            agent.last_act_t = frame.t

            async def next_frame(predicate, timeout):
                assert when != "before", "an active hold must not wait for the post-action frame"
                await wait()

            monkeypatch.setattr(s.ring, "wait_for", next_frame)
        if when == "metadata":

            async def verified():
                await wait()
                return frame

            monkeypatch.setattr(s, "_verified_frame", verified)
        if when == "before":
            s.note_frames_held("paused")
            result = await agent.tool_check()
        else:
            async with asyncio.timeout(3):
                task = asyncio.create_task(agent.tool_check())
                await reached.wait()
                s.note_frames_held("paused")
                s.note_frames_held(None)
                if when == "decision":
                    _new_screen(s)
                proceed.set()
                result = await task
        assert not result["ok"] and "held" in result["error"]
        assert calls == ([frame] if when == "decision" else [])
        assert agent.metrics.decisions == len(calls)

    run_with_session(check)
