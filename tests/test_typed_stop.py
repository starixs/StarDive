"""A typed stop names one activation on one connection. No model or device runs."""

import asyncio
from contextlib import asynccontextmanager
import json
import re

import pytest
from brain_host import as_brain_host
from test_server import frame

from freefall.brain import RunResult
from freefall.config import Config
from freefall.server.session import HEADER, Session


@pytest.fixture(autouse=True)
def windows_host(monkeypatch):
    as_brain_host(monkeypatch, "windows")


class Peer:
    def __init__(self, address):
        self.remote_address = address
        self.events = []
        self.started = asyncio.Event()
        self.finish = asyncio.Event()

    async def send(self, message):
        self.events.append(json.loads(message))

    async def work(self, *args, **kwargs):
        self.started.set()
        await self.finish.wait()
        return RunResult("done")

    def targets(self):
        return [e["data"] for e in self.events if e["type"] == "task.stop_target"]

    def ref(self, task_id):
        assert self.targets(), "missing task.stop_target for the active user task"
        target = self.targets()[-1]
        assert set(target) == {"task_id", "stop_ref"} and target["task_id"] == task_id
        assert re.fullmatch("[0-9a-f]{32}", target["stop_ref"])
        events = [e for e in self.events if e["type"] in ("task.updated", "task.stop_target")]
        i = max(i for i, e in enumerate(events) if e["type"] == "task.stop_target")
        matching = [e["data"] for e in events[:i] if e["type"] == "task.updated" and e["data"]["task_id"] == task_id]
        assert matching[-1]["state"] == "active" and matching[-1]["origin"] == "user"
        return target["stop_ref"]


@asynccontextmanager
async def connected(*, address=("127.0.0.1", 4000), owner=True, proof=True, capability=True, mode="background"):
    peer = Peer(address)
    s = Session(Config(provider="fake", decider="fake", log_sessions=False), ws=peer)
    s.owner, s.owner_proof = owner, "a" * 64 if proof else None
    original = s.brain

    def brain(*args, **kwargs):
        b = original(*args, **kwargs)
        b.run = b.raw = peer.work  # pause at the planner or instant command boundary
        return b

    s.brain = brain
    try:
        async with asyncio.timeout(3):
            caps = ["task.typed_stop"] if capability else []
            await s.create(dict(mode=mode, modes=[mode], platform="windows", capabilities=caps))
            s.media(frame(1))
            yield s, peer
    finally:
        await s.close()


async def send(s, kind, **data):
    await s.receive(json.dumps(dict(type=kind, data=data)))


async def begin(s, text="check this synthetic note", *, publish_first=False, **fields):
    s.ws.started.clear()
    await send(s, "input.text.append", text=text, **fields)
    if publish_first:
        # A different publisher may have sent the active update before the job runs.
        await s.publish_tasks()
    await s.ws.started.wait()
    return s.current, s.job


@pytest.mark.parametrize("text", ["next tab", "check this synthetic note"])
@pytest.mark.parametrize("publish_first", [False, True])
def test_only_the_current_activation_can_stop(text, publish_first):
    async def run():
        async with connected() as (s, peer):
            key, first = await begin(s, text, publish_first=publish_first)
            assert len(peer.targets()) == 1
            assert first.get_coro().__name__ == ("run_instant" if text == "next tab" else "plan")
            ref = peer.ref(key)
            await send(s, "task.stop_request", stop_ref=ref)
            assert first.cancelled() and s.current is None and key in s.stopped
            peer.started.clear()
            await send(s, "task.activate", task_id=key)
            s.media(frame(2))
            await peer.started.wait()
            second = s.job
            current = peer.ref(key)
            assert current != ref and len(peer.targets()) == 2
            await send(s, "task.stop_request", stop_ref=ref)
            assert s.current == key and not second.done() and not second.cancelling()
            await send(s, "task.stop_request", stop_ref=current)
            assert second.cancelled() and s.current is None

    asyncio.run(run())


@pytest.mark.parametrize(
    "options",
    [
        dict(capability=False),
        dict(owner=False),
        dict(proof=False),
        dict(address=("192.0.2.1", 4000)),
        dict(mode="drive"),
    ],
)
def test_target_requires_paired_local_background_opt_in(options):
    async def run():
        async with connected(**options) as (s, peer):
            await begin(s)
            assert not peer.targets()

    asyncio.run(run())


def test_reference_cannot_cross_connections_or_target_a_replay():
    async def run():
        async with connected() as (s, origin), connected() as (other, remote):
            key, _ = await begin(s)
            other_key, other_job = await begin(other)
            assert key == other_key and origin.ref(key) != remote.ref(other_key)
            await send(other, "task.stop_request", stop_ref=origin.ref(key))
            assert not other_job.done() and not other_job.cancelling() and other.current == other_key
            origin.finish.set()
            await s.job
            origin.finish.clear()
            _, replay = await begin(s, replay=True)
            assert len(origin.targets()) == 1
            await send(s, "task.stop_request", stop_ref=origin.ref(key))
            assert not replay.done() and not replay.cancelling()

    asyncio.run(run())


def test_matching_stop_preserves_a_separate_pending_transcript():
    async def run():
        async with connected() as (s, peer):
            key, first = await begin(s)
            ref = peer.ref(key)
            entered, release = asyncio.Event(), asyncio.Event()

            async def transcribe(pcm):
                entered.set()
                await release.wait()
                return "summarize this synthetic note"

            s.transcribe = transcribe
            await s.receive(HEADER.pack(2, 0.1, 1) + b"\x00\x40" * 480)
            await send(s, "input.audio.end")
            await entered.wait()
            speech = s.transcription
            await send(s, "task.stop_request", stop_ref=ref)
            assert first.cancelled() and not speech.done()
            peer.started.clear()
            s.media(frame(2))
            release.set()
            await speech
            await peer.started.wait()
            second = s.job
            await send(s, "task.stop_request", stop_ref=ref)
            assert not second.done() and not second.cancelling() and s.current != key

    asyncio.run(run())
