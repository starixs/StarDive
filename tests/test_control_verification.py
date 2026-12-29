import asyncio
from types import SimpleNamespace

import pytest

from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.decide.base import Answer
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.server.dispatch import SessionBrain
from freefall.types import Frame


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("already_reverted", []),
        ("reverted", [2]),
        ("late", [2]),
        ("reverted_during_check", [2, 3]),
        ("paused", [2, 3]),
        ("stopped", [2, 3]),
        ("progress", [2, 3]),
    ],
)
def test_control_result_requires_post_input_evidence(change, expected):
    ring = FrameRing()
    checked = []
    session = SimpleNamespace(ring=ring, frame_hold=lambda frame: None)

    def push(pixels, at):
        return ring.push(Frame(pixels, 100, 100, float(ring.seq + 1), meta={"captured": at}))

    source = push(b"overview", 1.0)
    push(b"loading", 2.0)
    if change == "already_reverted":
        push(source.jpeg, 3.0)

    class Observer(FakeDecider):
        async def decide(self, questions, *, text="", images=None):
            checked.append(images[0].seq)
            if checked == [2]:
                push(source.jpeg if change == "reverted" else b"details", 1.4 if change == "late" else 3.0)
            elif change == "reverted_during_check":
                push(source.jpeg, 4.0)
            elif change == "progress":
                push(b"ready", 4.0)
            elif change == "paused":
                brain.frames_held = lambda: ("paused", 1.0)
            elif change == "stopped":
                brain.interrupted.set()
            score = 0.1 if checked == [2] else 0.99
            return [Answer("step_done", "predicate", probability=score, latency_ms=1.0, backend="fake")]

    decider = Observer({})
    brain = SessionBrain(
        provider=FakeProvider(script=[]),
        decider=decider,
        ring=ring,
        executor=SimpleNamespace(s=session, last_input_clock=(1.5, 1.5)),
        gate=SafetyGate(decider),
        clock=SessionClock(),
        killswitch=KillSwitch(),
        printer=lambda msg: None,
    )
    brain.task = "显示更多说明"
    brain.control_step = source
    brain.timings = [SimpleNamespace(turn=1, extra={})]
    result = SimpleNamespace()
    assert asyncio.run(brain._turn_outcome(result))
    assert checked == expected
    assert result.status == ("done" if change == "progress" else "unverified")
