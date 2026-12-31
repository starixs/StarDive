"""A late screenshot cannot verify typing or justify sending the text again."""

import asyncio

import pytest

from freefall.decide.fake import FakeDecider
from freefall.types import Frame
from test_brain import DISPLAY, make


def run_typing(captured, *, next_turn=False, timed=True, verify=True, last=False):
    plan = ['type "draft"\n', 'type "duplicate"\ndone "ok"\n'] if next_turn else 'type "draft"\ndone "ok"\n'
    judge = FakeDecider({"risk": 0, "step_done": 0.99, "needs_replan": 0})
    brain, provider, _, _ = make(
        plan, decider=judge, max_turns=1 if last else 2, early_done_threshold=0.8 if last else None, verify_done=verify
    )
    if timed:
        brain.ring.newest().meta.update(captured=10.0, meta_received=True)
    if captured == "missing pair":
        brain.ring.push(Frame(b"middle", 1280, 831, brain.clock.now(), display=DISPLAY))
        captured = None
    execute = brain.executor.execute
    typed = []

    async def acknowledge(cmd, frame):
        result = await execute(cmd, frame)
        if cmd.verb == "type":
            typed.append(cmd.raw)
            result.posted_client_t = 12.0
            if captured != "no frame":
                meta = {"meta_received": True}
                if captured is not None and captured != "evicted":
                    meta["captured"] = captured
                for _ in range(12 if captured == "evicted" else 1):
                    brain.ring.push(
                        Frame(
                            b"updated", frame.width, frame.height, brain.clock.now(), display=DISPLAY, meta=meta.copy()
                        )
                    )
        return result

    brain.executor.execute = acknowledge
    try:
        result = asyncio.run(brain.run("Fill the draft field"))
        checked = any("step_done" in call["questions"] for call in judge.calls)
        return result, typed, len(provider.calls), checked
    finally:
        brain.tasks.close()


@pytest.mark.parametrize("captured", [11.5, 12.0, "no frame", None, "evicted", "missing pair"])
@pytest.mark.parametrize("next_turn,last", [(False, False), (True, False), (True, True)])
def test_unseen_typing_is_not_verified_or_replayed(captured, next_turn, last):
    result, sent, calls, checked = run_typing(captured, next_turn=next_turn, last=last)
    assert result.status == "unverified" and result.verified_p is None
    assert "after" in result.error and "input" in result.error
    assert sent == ['type "draft"'] and calls == 1 and not checked


@pytest.mark.parametrize("captured,timed", [(12.000000001, True), (12.5, True), (None, False)])
def test_typing_still_verifies_on_fresh_frames_or_legacy_streams(captured, timed):
    result, sent, calls, checked = run_typing(captured, timed=timed)
    assert result.status == "done" and result.verified_p == 0.99
    assert sent == ['type "draft"'] and calls == 1 and checked


def test_typing_preserves_explicit_verification_opt_out():
    result, sent, calls, checked = run_typing(11.5, verify=False)
    assert result.status == "done" and result.verified_p is None
    assert sent == ['type "draft"'] and calls == 1 and not checked


# Additional synthetic post-input cases adapted from MJ94's MIT-licensed fixture (#2840).
def observed_type(*, explicit=False, early=False, turns=2, on_ack=None):
    script = 'type "draft"\ndone "ok"\n' if explicit else ['type "draft"\n', 'done "ok"\n']
    judge = FakeDecider({"risk": 0, "step_done": 0.99, "needs_replan": 0})
    brain, provider, _, _ = make(script, decider=judge, max_turns=turns, early_done_threshold=0.8 if early else None)
    brain.ring.newest().meta.update(captured=10.0, meta_received=True)
    execute = brain.executor.execute

    def push(captured):
        meta = {"captured": captured, "meta_received": True}
        image = Frame(str(captured).encode(), 1280, 831, brain.clock.now(), display=DISPLAY, changed=True, meta=meta)
        brain.ring.push(image)

    async def acknowledge(cmd, frame):
        ack = await execute(cmd, frame)
        if cmd.verb == "type":
            ack.posted_client_t = 12.0
            if on_ack:
                on_ack(brain, push)
            else:
                push(12.1)
        return ack

    brain.executor.execute = acknowledge
    return brain, provider, judge, push


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("captured", [11.9, 12.0, 12.2])
def test_both_completion_checks_recheck_the_second_image(explicit, captured):
    brain, _, judge, push = observed_type(explicit=explicit, early=True, turns=1)
    decide = judge.decide
    seen = []

    async def decide_again(questions, **kwargs):
        if any(q.name == "step_done" for q in questions):
            seen.append(kwargs["images"][0].meta["captured"])
            judge.answers["step_done"] = 0.1 if len(seen) == 1 else 0.99
            if len(seen) == 1:
                push(captured)
        return await decide(questions, **kwargs)

    judge.decide = decide_again
    try:
        result = asyncio.run(brain.run("Fill the field"))
        assert seen == ([12.1, 12.2] if captured > 12 else [12.1])
        assert (result.status == "done") == (captured > 12)
    finally:
        brain.tasks.close()


@pytest.mark.parametrize("early", [False, True])
def test_late_image_cannot_reach_the_next_planner_or_early_verifier(early):
    brain, provider, judge, push = observed_type(early=early)
    method = "_early_done" if early else "_turn"
    original = getattr(brain, method)

    async def with_late_frame(*args, **kwargs):
        if early or args[0] == 2:
            push(11.9)
        return await original(*args, **kwargs)

    setattr(brain, method, with_late_frame)
    try:
        result = asyncio.run(brain.run("Fill the field"))
        assert result.status == "unverified" and len(provider.calls) == 1
        assert not any("step_done" in call["questions"] for call in judge.calls)
    finally:
        brain.tasks.close()


@pytest.mark.parametrize("recovery", ["hold", "hold_done", "takeover"])
@pytest.mark.parametrize("fresh", [False, True])
def test_resuming_after_typing_still_requires_post_input_pixels(recovery, fresh):
    def on_ack(brain, push):
        if recovery == "takeover":
            brain.interrupted.set()

            def idle():
                if fresh:
                    push(12.1)
                return 2.0

            brain.user_idle = idle
            return
        held = ("sensitive field", brain.clock.now())
        brain.frames_held = lambda: held
        wait = brain._wait_frames

        async def recover():
            def release():
                nonlocal held
                held = None
                push(12.1 if fresh else 11.9)

            asyncio.get_running_loop().call_soon(release)
            return await wait()

        brain._wait_frames = recover

    brain, provider, judge, _ = observed_type(explicit=recovery == "hold_done", on_ack=on_ack)
    try:
        result = asyncio.run(brain.run("Fill the field"))
        assert result.status == ("done" if fresh else "unverified")
        assert len(provider.calls) == (2 if fresh and recovery != "hold_done" else 1)
        assert any("step_done" in call["questions"] for call in judge.calls) == fresh
        assert [t.command for t in result.timings if t.command.startswith("type")] == ['type "draft"']
    finally:
        brain.tasks.close()
