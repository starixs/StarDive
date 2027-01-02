"""A push-to-talk recognizer can take time to close after cancellation."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import call

import pytest

from freefall.config import Config
from freefall.providers.fake import FakeProvider
from freefall.server.session import HEADER, Session

from test_early_stt import quiet, voiced
from test_server import frame
from test_talk_packet_gap import END, recording, release


@pytest.mark.parametrize("after_take", [False, True])
def test_stop_cancels_early_speech_on_both_sides_of_the_handoff(monkeypatch, after_take):
    async def run():
        started, taken = asyncio.Event(), asyncio.Event()
        result = asyncio.get_running_loop().create_future()

        async def transcribe(pcm, rate):
            started.set()
            return await result

        monkeypatch.setattr("freefall.server.session.make_stt", lambda *_: SimpleNamespace(transcribe=transcribe))
        async with recording(early="on") as (s, _):
            s.media(HEADER.pack(2, 0, 1) + voiced(600) + quiet(400))
            await started.wait()
            take = s.early.take

            async def observe_take():
                taken.set()
                return await take()

            monkeypatch.setattr(s.early, "take", observe_take)
            await s.receive(END)
            if after_take:
                await taken.wait()
            # Without yielding here, Stop wins before listen() can even start.
            await s.stop(notify=False)
            assert taken.is_set() is after_take
            assert s.transcription.cancelled() and result.cancelled()
            s.start.assert_not_awaited()
            s.transcribe.assert_not_awaited()

    asyncio.run(asyncio.wait_for(run(), 3))


def test_finishing_one_listener_preserves_the_next_early_recording(monkeypatch):
    async def run():
        results = asyncio.Queue()

        async def transcribe(pcm, rate):
            result = asyncio.get_running_loop().create_future()
            results.put_nowait(result)
            return await result

        monkeypatch.setattr("freefall.server.session.make_stt", lambda *_: SimpleNamespace(transcribe=transcribe))
        async with recording(early="on") as (s, _):
            s.media(HEADER.pack(2, 0, 1) + voiced(600) + quiet(400))
            first = await results.get()
            await s.receive(END)
            s.media(HEADER.pack(2, 0, 2) + voiced(600) + quiet(400))
            second = await results.get()
            first.set_result("first request")
            await s.transcription
            assert not second.done()
            second.set_result("second request")
            await release(s)
            assert s.start.await_args_list == [call("first request", user=True), call("second request", user=True)]
            s.transcribe.assert_not_awaited()

    asyncio.run(asyncio.wait_for(run(), 3))


@pytest.mark.parametrize("scope", ["escape", "user-input"])
def test_stop_cancels_the_planner_before_waiting_for_speech_cleanup(monkeypatch, scope):
    async def run():
        planning = asyncio.Event()
        transcribing = asyncio.Event()
        cleaning_up = asyncio.Event()
        settled = asyncio.Event()
        commands = []

        class Planner(FakeProvider):
            async def stream(self, *args, **kwargs):
                planning.set()
                await cleaning_up.wait()
                yield "click 12 20\n"

        async def transcribe(pcm, rate):
            transcribing.set()
            try:
                await asyncio.Future()
            finally:
                # Hold cleanup until the planner exits or sends the late command.
                cleaning_up.set()
                await settled.wait()

        async def send(raw):
            event = json.loads(raw)
            if event["type"] == "computer.commands":
                commands.extend(c["line"] for c in event["data"]["cmds"])
                settled.set()

        monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: Planner())
        monkeypatch.setattr("freefall.server.session.make_stt", lambda *_: SimpleNamespace(transcribe=transcribe))
        session = Session(Config(provider="fake", decider="fake", stt="fake"), ws=SimpleNamespace(send=send))
        try:
            await session.receive(frame())
            task = await session.start("find the calendar", user=True)
            session.job.add_done_callback(lambda _: settled.set())
            await planning.wait()
            await session.receive(HEADER.pack(2, 0.6, 1) + b"\x00\x20" * 2400)
            await session.receive(json.dumps({"type": "input.audio.end", "data": {}}))
            await transcribing.wait()
            nack = {"scope": scope, "cmd_ids": [], "released": ["shift"] if scope == "user-input" else []}
            await session.receive(json.dumps({"type": "computer.input.nack", "data": nack}))

            assert not commands
            assert session.job.done() and session.transcription.done()
            assert session.describe(session.tasks.get(task["task_id"]))["state"] == "stopped"
            assert not session.pending and not session.turn_busy()
        finally:
            settled.set()
            await session.close()

    asyncio.run(asyncio.wait_for(run(), 3))
