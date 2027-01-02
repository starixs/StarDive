"""The verifier and the speculative planner can finish in either order."""

import asyncio
from dataclasses import replace

import pytest

from test_brain import _screen_moves_after_each_action, clicks, make


def _pair():
    brain, provider, backend, judge = make(
        ["click 10 10\n", 'click 20 20\ndone "second"\n'], max_turns=2, verify_done=False
    )
    _screen_moves_after_each_action(brain)
    return brain, provider, backend, judge


@pytest.mark.parametrize("order", ["immediate", "reader_queued", "streaming"])
@pytest.mark.parametrize("score", [0.79, 0.8, 0.99, None, TimeoutError(), ValueError()])
def test_only_an_already_verified_turn_skips_the_next_request(monkeypatch, order, score):
    brain, provider, backend, judge = _pair()
    ready = asyncio.Event()
    started = []
    before_verdict = []
    original = provider.stream

    async def stream(*args, **kwargs):
        started.append(len(started) + 1)
        if len(started) == 2 and order == "streaming":
            ready.set()
        async for token in original(*args, **kwargs):
            yield token

    async def hints(frame):
        if len(started) == 1 and order == "reader_queued":
            # The verifier resumes after _turn queues the reader but before its first token.
            ready.set()
        return []

    decide = judge.decide

    async def verdict(questions, **kwargs):
        if questions[0].name == "step_done":
            if order != "immediate":
                await ready.wait()
            before_verdict.append(len(clicks(backend)))
            if isinstance(score, Exception):
                raise score
            if score is None:
                return []
            judge.answers["step_done"] = score
        return await decide(questions, **kwargs)

    monkeypatch.setattr(provider, "stream", stream)
    monkeypatch.setattr(brain, "_frame_hints", hints)
    monkeypatch.setattr(judge, "decide", verdict)

    async def run():
        async with asyncio.timeout(3):  # a serialized planner would deadlock
            return await brain.run("advance")

    result = asyncio.run(run())
    verified = isinstance(score, float) and score >= brain.cfg.early_done_threshold
    assert result.status == "done"
    assert result.turns == len(clicks(backend)) == (1 if verified else 2)
    assert before_verdict == [1]
    assert started == ([1] if verified and order != "streaming" else [1, 2])
    if verified:
        assert result.verified_p == score
    else:
        assert result.summary == "second" and len(clicks(backend)) == 2


@pytest.mark.parametrize(
    "change", ["heartbeat", "clock", "target", "window", "display", "full", "replaced", "discarded", "held", "stop"]
)
def test_early_verdict_must_still_describe_the_shared_target(monkeypatch, change):
    brain, provider, backend, judge = _pair()
    decide = judge.decide

    async def verdict(questions, **kwargs):
        answers = await decide(questions, **kwargs)
        if questions[0].name != "step_done":
            return answers
        frame = kwargs["images"][0]
        if change == "stop":
            brain.killswitch.trigger("stop")
        elif change == "held":
            brain.frames_held = lambda: ("privacy", brain.clock.now())
        elif change == "discarded":
            frame.meta["discarded"] = True
        elif change == "replaced":
            brain.ring.pop_seq(frame.seq)
            brain.ring.push(replace(frame), seq=frame.seq)
        else:
            current = replace(frame, meta=dict(frame.meta), changed=False)
            if change == "window":
                current.meta["windows"] = [[2]]
            elif change == "display":
                current.display = replace(current.display, display_id=2)
            elif change != "heartbeat":
                current.jpeg = b"different"
                current.changed = True
                current.meta["changed_rect"] = {
                    "clock": [1200, 12, 15, 8],
                    "target": [9, 9, 10, 10],
                    "full": [0, 0, 1280, 831],
                }[change]
            brain.ring.push(current)
        return answers

    monkeypatch.setattr(judge, "decide", verdict)
    result = asyncio.run(brain.run("advance"))
    valid = change in ("heartbeat", "clock")
    assert result.status == ("done" if valid else "stopped" if change == "stop" else "unverified")
    assert result.verified_p == (0.9 if valid else None)
    assert len(provider.calls) == len(clicks(backend)) == 1


@pytest.mark.parametrize("event", ["cancel", "window", "stop"])
def test_held_action_never_runs_after_verification_is_invalidated(monkeypatch, event):
    brain, provider, backend, judge = _pair()
    streamed = asyncio.Event()
    original = provider.stream

    async def stream(*args, **kwargs):
        async for token in original(*args, **kwargs):
            yield token
        if len(provider.calls) == 2:
            streamed.set()

    decide = judge.decide

    async def verdict(questions, **kwargs):
        if questions[0].name == "step_done":
            await streamed.wait()
            if event == "cancel":
                raise asyncio.CancelledError
            if event == "stop":
                brain.killswitch.trigger("stop")
            else:
                frame = kwargs["images"][0]
                brain.ring.push(replace(frame, meta={"windows": [[2]]}))
            judge.answers["step_done"] = 0.1
        return await decide(questions, **kwargs)

    monkeypatch.setattr(provider, "stream", stream)
    monkeypatch.setattr(judge, "decide", verdict)

    async def run():
        async with asyncio.timeout(3):
            return await brain.run("advance")

    if event == "cancel":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(run())
    else:
        result = asyncio.run(run())
        assert result.status == ("stopped" if event == "stop" else "unverified")
        assert result.verified_p is None
    assert len(provider.calls) == 2 and len(clicks(backend)) == 1
    assert brain._hold is None


@pytest.mark.parametrize("new_target", [False, True])
def test_one_fresh_recheck_can_finish_only_on_the_same_target(monkeypatch, new_target):
    brain, provider, backend, judge = _pair()
    decide = judge.decide
    scored = []

    async def verdict(questions, **kwargs):
        if questions[0].name == "step_done":
            frame = kwargs["images"][0]
            scored.append(frame.seq)
            if len(scored) == 1:
                meta = {"windows": [[2]]} if new_target else {}
                brain.ring.push(replace(frame, jpeg=b"settled", meta=meta))
                judge.answers["step_done"] = 0.1
            else:
                judge.answers["step_done"] = 0.9
        return await decide(questions, **kwargs)

    monkeypatch.setattr(judge, "decide", verdict)
    result = asyncio.run(brain.run("advance"))
    assert result.status == ("unverified" if new_target else "done")
    assert result.verified_p == (None if new_target else 0.9)
    assert len(scored) == (1 if new_target else 2)
    assert len(provider.calls) == len(clicks(backend)) == 1


def test_view_loss_while_draining_a_cancelled_stream_invalidates_the_verdict(monkeypatch):
    brain, provider, backend, judge = _pair()
    streaming = asyncio.Event()
    original = provider.stream

    async def stream(*args, **kwargs):
        if provider.calls:
            streaming.set()
            try:
                await asyncio.Event().wait()
            finally:
                brain.ring.newest().meta["discarded"] = True
        async for token in original(*args, **kwargs):
            yield token

    decide = judge.decide

    async def verdict(questions, **kwargs):
        if questions[0].name == "step_done":
            await streaming.wait()
        return await decide(questions, **kwargs)

    monkeypatch.setattr(provider, "stream", stream)
    monkeypatch.setattr(judge, "decide", verdict)

    async def run():
        async with asyncio.timeout(3):
            return await brain.run("advance")

    result = asyncio.run(run())
    assert result.status == "unverified" and result.verified_p is None
    assert len(clicks(backend)) == 1 and brain._hold is None


@pytest.mark.parametrize(
    "event,status,wait_count",
    [
        ("before_cancel", "done", 1),
        ("during_cancel", "done", 1),
        ("paired_during_cancel", "done", 0),
        ("legacy", "done", 0),
        ("silent", "unverified", 1),
        ("old_capture", "unverified", 1),
        ("scale", "unverified", 1),
        ("region", "unverified", 1),
        ("wrong_display", "unverified", 1),
        ("discarded", "unverified", 1),
        ("discarded_during_cancel", "unverified", 0),
        ("held", "unverified", 1),
        ("hold_and_clear", "unverified", 1),
        ("takeover", "unverified", 1),
        ("takeover_during_cancel", "unverified", 0),
        ("newer", "unverified", 1),
        ("replacement", "unverified", 1),
        ("stop", "stopped", 1),
        ("cancel", "cancelled", 1),
    ],
)
def test_a_passing_score_can_only_wait_for_its_own_matching_tail(monkeypatch, event, status, wait_count):
    import json
    from types import SimpleNamespace

    from freefall.config import Config
    from freefall.providers.fake import FakeProvider
    from freefall.server.session import Session
    from test_server import frame

    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", json.dumps({"risk": 0, "step_done": 0.95}))

    async def run():
        posted, scored, waits = [], [], []

        async def send(raw):
            msg = json.loads(raw)
            if msg["type"] == "computer.commands":
                for cmd in msg["data"]["cmds"]:
                    posted.append(cmd["line"])
                    session.resolve(cmd["cmd_id"], {"ok": True, "at": 0.2})

        async def meta(seq, **fields):
            if event == "legacy":
                return
            data = {"seq": seq, "display": 1, "scale": 2.0, "captured": 0.3} | fields
            await session.receive(json.dumps({"type": "media.frame.meta", "data": data}))

        cfg = Config(provider="fake", decider="fake", grounder="", stt="none")
        session = Session(cfg, ws=SimpleNamespace(send=send))
        try:
            displays = [{"id": 1}] if event.startswith("discarded") else []
            await session.create({"mode": "drive", "displays": displays})
            session.media(frame(1))
            await meta(1)
            provider = FakeProvider(script=["click 10 10\n", "click 20 20\n"])
            brain = session.brain(model=provider)
            settle = brain._settle
            decide = brain.decider.decide
            discard = brain._discard_held_turn
            wait_for = session.ring.wait_for

            async def settled():
                session.media(frame(2, "blue"))
                await meta(2)
                return await settle()

            async def verdict(questions, **kwargs):
                if questions[0].name == "step_done":
                    scored.append(kwargs["images"][0].seq)
                    session.media(frame(3, "blue"))
                    await meta(3)
                    # Deliver the scripted event inside the pairing window even
                    # if the event loop is descheduled while draining the plan.
                    # The next test advances this clock across the actual limits.
                    at_tail = brain.clock.now()
                    monkeypatch.setattr(brain.clock, "now", lambda: at_tail)
                    if event not in ("during_cancel", "takeover_during_cancel"):
                        session.media(frame(4, "blue"))
                return await decide(questions, **kwargs)

            async def finish(task):
                await discard(task)
                if event in ("during_cancel", "takeover_during_cancel"):
                    session.media(frame(4, "blue"))
                    if event == "takeover_during_cancel":
                        brain.interrupt()
                elif event == "paired_during_cancel":
                    await meta(4)
                elif event == "discarded_during_cancel":
                    with pytest.raises(ValueError, match="outside shared scope"):
                        await meta(4, display=2)
                session.ring.wait_for = waiting

            async def deliver():
                if event == "discarded":
                    with pytest.raises(ValueError, match="outside shared scope"):
                        await meta(4, display=2)
                    return
                if event == "silent":
                    return
                if event in ("held", "hold_and_clear"):
                    session.note_frames_held("privacy")
                    if event == "hold_and_clear":
                        session.note_frames_held(None)
                if event == "takeover":
                    brain.interrupt()
                if event == "newer":
                    session.media(frame(5, "blue"))
                    await meta(5)
                if event == "replacement":
                    removed = session.ring.pop_seq(4)
                    session.ring.push(replace(removed, meta=dict(removed.meta)), seq=4)
                if event == "stop":
                    brain.killswitch.trigger("stop")
                if event == "cancel":
                    owner.cancel()
                changes = {
                    "wrong_display": {"display": 2},
                    "old_capture": {"captured": 0.1},
                    "scale": {"scale": 1},
                    "region": {"region": [1, 0, 64, 48]},
                }
                await meta(4, **changes.get(event, {}))

            async def waiting(predicate, timeout, *args, **kwargs):
                assert brain._hold is None
                waits.append(timeout)
                delivery = asyncio.create_task(deliver())
                try:
                    return await wait_for(predicate, timeout, *args, **kwargs)
                finally:
                    await delivery

            brain._settle = settled
            brain.decider.decide = verdict
            brain._discard_held_turn = finish
            async with asyncio.timeout(2):
                owner = asyncio.create_task(brain.run("advance"))
                if event == "cancel":
                    with pytest.raises(asyncio.CancelledError):
                        await owner
                else:
                    result = await owner
                    assert result.status == status
                    assert result.verified_p == (0.95 if status == "done" else None)
            assert posted == ["click 10 10"] and scored == [2]
            assert len(provider.calls) == 1 and brain._hold is None
            assert not session.ring._waiters
            assert len(waits) == wait_count
            assert all(0 < timeout <= 0.05 for timeout in waits)
        finally:
            await session.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "event,wait_count",
    [
        ("silent", 1),
        ("late_reply", 1),
        ("drain_expired", 0),
        ("changed_during_cancel", 0),
        ("changed_while_waiting", 1),
        ("prefix_removed", 1),
        ("budget", 1),
        ("two_pending", 0),
        ("missing_source", 0),
        ("changed", 0),
        ("resized", 0),
        ("replaced_during_cancel", 0),
        ("removed_during_cancel", 0),
        ("low", 0),
        ("invalid", 0),
    ],
)
def test_matching_defaults_cannot_stand_in_for_missing_frame_metadata(monkeypatch, event, wait_count):
    brain, provider, backend, judge = _pair()
    decide = judge.decide
    discard = brain._discard_held_turn
    waits = []
    now = 1.0

    async def verdict(questions, **kwargs):
        if questions[0].name == "step_done":
            scored = kwargs["images"][0]
            scored.meta["meta_received"] = event != "missing_source"
            brain.ring.push(replace(scored, meta={"meta_received": event != "two_pending"}))
            last = brain.ring.push(replace(scored, meta={}))
            if event == "changed":
                last.jpeg = b"different"
            if event == "resized":
                last.width -= 1
            if event == "low":
                judge.answers["step_done"] = 0.1
                last.meta["display"] = 2  # a low score keeps the existing rejection
            if event == "invalid":
                judge.answers["step_done"] = 1.1
            monkeypatch.setattr(brain.clock, "now", lambda: now)
            if event == "budget":
                brain._deadline = now + 0.02
        return await decide(questions, **kwargs)

    async def finish(task):
        nonlocal now
        await discard(task)
        now += 0.01
        tail = brain.ring.newest()
        if event == "drain_expired":
            now += 0.05
            tail.meta["meta_received"] = True
        if event == "changed_during_cancel":
            tail.jpeg = b"new"
            tail.meta.update(meta_received=True, changed_rect=[1200, 12, 15, 8])
        if event in ("replaced_during_cancel", "removed_during_cancel"):
            brain.ring.pop_seq(tail.seq)
            if event == "replaced_during_cancel":
                brain.ring.push(replace(tail, meta={"meta_received": True}), seq=tail.seq)
        monkeypatch.setattr(brain.ring, "wait_for", wait)

    async def wait(predicate, timeout):
        nonlocal now
        waits.append(timeout)
        if event in ("late_reply", "changed_while_waiting", "prefix_removed"):
            tail = brain.ring.newest()
            if event == "late_reply":
                now += 0.05
            elif event == "prefix_removed":
                brain.ring.pop_seq(tail.seq - 1)
            else:
                tail.jpeg = b"new"
                tail.meta["changed_rect"] = [1200, 12, 15, 8]
            tail.meta["meta_received"] = True
            return tail
        return None

    monkeypatch.setattr(judge, "decide", verdict)
    monkeypatch.setattr(brain, "_discard_held_turn", finish)
    result = asyncio.run(brain.run("advance"))
    assert result.status == "unverified" and result.verified_p is None
    assert len(provider.calls) == len(clicks(backend)) == 1 and brain._hold is None
    assert len(waits) == wait_count
    if waits:
        assert waits[0] == pytest.approx(0.01 if event == "budget" else 0.04)


class _UpdatingView:
    """Paired, synthetic frames and scripted requests with explicit scheduling barriers."""

    def __init__(self, *scripts, **cfg):
        from freefall.commands import MUTATING
        from freefall.providers.raixis import _STEP_REQUEST_CTX

        self.brain, self.provider, self.backend, self.judge = make(
            list(scripts), **{"max_turns": 2, "verify_done": False, **cfg}
        )
        self.posted, self.scored, self.planned, self.requests = [], [], [], []
        self.finished = [asyncio.Event() for _ in scripts]
        self.brain.ring.newest().meta.update(meta_received=True, display=1, captured=0.1, windows=[[1]])
        execute, stream = self.brain.executor.execute, self.provider.stream

        async def record(cmd, frame):
            result = await execute(cmd, frame)
            if cmd.verb in MUTATING:
                self.posted.append(cmd.verb)
                result.posted_client_t = 0.2
                self.update()
            return result

        async def plan(messages, *, images, **kwargs):
            self.requests.append(_STEP_REQUEST_CTX.get())
            self.planned.append([f.seq for f in images])
            completed = self.finished[len(self.planned) - 1]
            async for chunk in stream(messages, images=images, **kwargs):
                yield chunk
            completed.set()

        self.brain.executor.execute = record
        self.provider.stream = plan

    def update(self, **fields):
        ring = self.brain.ring
        frame = ring.newest()
        meta = dict(frame.meta, captured=0.3, changed_rect=[100, 80, 1000, 700]) | fields
        return ring.push(replace(frame, jpeg=bytes([ring.seq]), t=self.brain.clock.now(), meta=meta))

    def run(self, on_score):
        decide = self.judge.decide

        async def check(questions, **kwargs):
            if questions[0].name == "step_done":
                self.scored.append(kwargs["images"][0].seq)
                score = await on_score(len(self.scored))
                if score is None:
                    return []
                if isinstance(score, bool):
                    from freefall.decide.base import Answer

                    return [Answer("step_done", "predicate", probability=score, backend="fake")]
                self.judge.answers["step_done"] = score
            return await decide(questions, **kwargs)

        async def run():
            async with asyncio.timeout(3):
                self.judge.decide = check
                try:
                    return await self.brain.run("Check the panel")
                finally:
                    assert self.brain._hold is None
                    assert not self.brain.ring._waiters
                    self.brain.tasks.close()

        return asyncio.run(run())


@pytest.mark.parametrize(
    "first",
    [
        'type "sample"',
        "press tab",
        "key tab",
        "scroll 30 20 0 32",
        "drag 10 10 90 75",
        'open "Sample"',
        'click 10 10\ntype "sample"',
    ],
)
@pytest.mark.parametrize("first_score,second_score", [(0.95, 0.9), (0.95, 0.1), (0.2, 0.1)])
def test_non_click_change_requires_fresh_evidence(first, first_score, second_score):
    view = _UpdatingView(first + "\n", 'click 30 40\ndone "next"\n')

    async def score(n):
        if n == 1:
            view.update(changed_rect=[1200, 12, 15, 8])
            return first_score
        return second_score

    result = view.run(score)
    complete = second_score >= 0.8
    count = len(first.splitlines())
    assert view.scored == [count + 1, count + 2]
    assert result.status == "done"
    assert result.turns == (1 if complete else 2)
    assert result.verified_p == (second_score if complete else None)
    assert view.planned == ([[1]] if complete else [[1], [count + 2]])
    assert len(view.posted) == count + (not complete)


@pytest.mark.parametrize(
    "script,status", [('say "Which item?"\n', "asked"), ('answer "Current"\ndone "checked"\n', "done")]
)
@pytest.mark.parametrize("before", [0.2, 0.95])
def test_reply_planned_on_the_rechecked_view_is_delivered(script, status, before):
    view = _UpdatingView("click 10 10\n", script)

    async def score(n):
        if n == 1:
            view.update()
            await view.finished[1].wait()
            return before
        return 0.9

    result = view.run(score)
    assert (result.status, result.turns) == (status, 2)
    assert view.scored == [2, 3] and view.planned == [[1], [3]]
    assert view.posted == ["click"] and view.brain.said == ["Which item?" if status == "asked" else "Current"]
    assert result.verified_p == (0.9 if status == "done" else None)


@pytest.mark.parametrize(
    "new_plan,expected",
    [
        ('answer "New"\ndone "checked"\n', "done"),
        ('say "Which?"\n', "asked"),
        ('click 20 20\ndone "no"\n', "unverified"),
    ],
)
def test_a_new_passing_score_cannot_authorize_an_old_reply_or_an_action(new_plan, expected):
    view = _UpdatingView("click 10 10\n", 'answer "Old"\ndone "stale"\n', new_plan, max_turns=3)

    async def score(n):
        if n == 1:
            await view.finished[1].wait()
            view.update()
            return 0.2
        return 0.95

    result = view.run(score)
    assert (result.status, result.turns) == (expected, 1 if expected == "unverified" else 2)
    assert view.scored == [2, 3] and view.planned == [[1], [2], [3]]
    assert view.posted == ["click"]
    assert view.brain.said == {"done": ["New"], "asked": ["Which?"], "unverified": []}[expected]


def test_changed_view_replans_after_drain_with_fresh_identity_and_original_turn_budget():
    view = _UpdatingView(
        "click 10 10\n", "click 20 20\nhold mouse\n", 'press tab\ndone "current"\n', frames_per_turn=2, max_turns=3
    )
    brain = view.brain
    discard = brain._discard_held_turn
    settle = brain._settle
    drained = []

    async def settled():
        if not view.scored:
            brain.feedback.append("check the active panel")
            brain.extra_images.append(replace(brain.ring.newest(), label="stale zoom"))
        return await settle()

    async def finish(task):
        await discard(task)
        assert task.done() and len(view.planned) == 2
        drained.append(brain.ring.newest().seq)

    async def score(n):
        if n == 1:
            await view.finished[1].wait()
            view.update()
        return 0.1

    brain._settle = settled
    brain._discard_held_turn = finish
    result = view.run(score)
    assert (result.status, result.summary, result.turns, result.commands) == ("done", "current", 2, 3)
    assert drained == [3] and view.scored == [2, 3]
    assert view.planned == [[1], [1, 2, 2], [3]]
    assert view.posted == ["click", "press"]
    assert [t.turn for t in result.timings] == [1, 2, 2]
    assert result.progress_actions == ["click 10 10", "press tab"]
    assert len({request for request, attempt in view.requests if attempt == 0}) == 3
    prompt = view.provider.calls[2]["messages"][1].content
    assert "check the active panel" in prompt and "stale zoom" not in prompt
    assert not brain._hold_points and not brain._planned_held


@pytest.mark.parametrize("stage", ["check", "drain", "clock", "stop", "cancel"])
def test_abandoning_an_overlapped_turn_never_counts_it(stage):
    view = _UpdatingView("click 10 10\n", "click 20 20\n", max_seconds=0.25)
    brain = view.brain
    discard = brain._discard_held_turn
    draining = []

    async def finish(task):
        await discard(task)
        draining.append(task.done())
        if stage == "drain":
            await asyncio.Event().wait()
        if stage == "clock":
            brain._deadline = brain.clock.now() - 0.001

    async def score(n):
        await view.finished[1].wait()
        if stage == "check":
            await asyncio.Event().wait()
        if stage == "stop":
            brain.killswitch.trigger("explicit stop")
        if stage == "cancel":
            asyncio.current_task().cancel()
            await asyncio.sleep(0)
        return 0.9

    brain._discard_held_turn = finish
    if stage == "cancel":
        with pytest.raises(asyncio.CancelledError):
            view.run(score)
    else:
        result = view.run(score)
        assert (result.status, result.turns, result.commands) == ("stopped" if stage == "stop" else "timeout", 1, 1)
        if stage == "stop":
            assert result.summary == "explicit stop"
    assert draining == [True] and view.posted == ["click"]


@pytest.mark.parametrize(
    "first,repeat",
    [
        ("press tab", "key tab"),
        ("click 10 10", "click 10 10"),
        ('type "test"', 'write "test"'),
        ("double 10 10", "doubleclick 10 10"),
    ],
)
@pytest.mark.parametrize("order", ["existing", "replacement"])
def test_a_recovered_plan_cannot_replay_posted_input(first, repeat, order):
    scripts = ["click 20 20\n"] if order == "replacement" else []
    view = _UpdatingView(first + "\n", *scripts, f'{repeat}\nclick 40 40\ndone "no"\n', max_turns=3)

    async def score(n):
        if n == 1:
            if order == "replacement":
                await view.finished[1].wait()
            view.update()
            if order == "existing":
                await view.finished[1].wait()
        return 0.1

    result = view.run(score)
    assert (result.status, result.turns, result.commands) == ("unverified", 1, 1)
    assert view.scored == [2, 3] and len(view.posted) == 1
    assert view.planned == ([[1], [2], [3]] if order == "replacement" else [[1], [3]])


@pytest.mark.parametrize("first_score", [0.1, 0.95])
@pytest.mark.parametrize("event", ["display", "windows", "mapping", "expired", "discarded", "missing", "gap", "hold"])
def test_broken_target_chain_never_enters_a_recheck_or_a_new_plan(event, first_score):
    view = _UpdatingView("click 10 10\n", "click 20 20\n")
    brain = view.brain

    async def score(n):
        if n == 1:
            source = brain.ring.newest()
            bad = view.update(
                **{
                    "display": {"display": 2},
                    "windows": {"windows": [[2]]},
                    "mapping": {"region": [0, 0, 10, 10]},
                    "expired": {"captured": 0.1},
                    "discarded": {"discarded": True},
                    "missing": {"meta_received": False},
                }.get(event, {})
            )
            if event == "gap":
                brain.ring.pop_seq(bad.seq)
            if event == "hold":
                brain.frame_ready = lambda frame: frame is not bad
            brain.ring.push(replace(source, jpeg=b"back", meta=dict(source.meta)))
        return first_score

    result = view.run(score)
    assert result.status == "unverified" and result.turns == 1
    assert view.posted == ["click"] and view.scored == [2] and view.planned == [[1]]


@pytest.mark.parametrize("which", ["recheck", "replan"])
def test_multiple_steps_can_each_recheck_a_changed_view_within_the_task_budget(which):
    scripts = ["press tab\n"] if which == "replan" else []
    view = _UpdatingView("press tab\n", *scripts, "click 30 30\n", "click 40 40\n", max_turns=3)

    async def score(n):
        if n == 1:
            if which == "replan":
                await view.finished[1].wait()
            view.update()
            return 0.1 if which == "replan" else 0.95
        if n == 2:
            return 0.1
        if n == 3:
            view.update()
        return 0.95

    result = view.run(score)
    assert (result.status, result.turns, result.commands) == ("done", 2, 2)
    assert result.verified_p == 0.95
    assert view.scored == [2, 3, 4, 5] and view.posted == ["press", "click"]
    assert view.planned == ([[1], [2], [3]] if which == "replan" else [[1], [3]])


@pytest.mark.parametrize("stage", ["drain", "request", "stream"])
@pytest.mark.parametrize("loss", ["stop", "hold", "window", "moved", "timeout", "takeover"])
def test_replacement_requires_continuous_evidence_until_release(stage, loss):
    view = _UpdatingView("click 10 10\n", "click 20 20\n", 'press tab\ndone "new"\n', max_turns=3)
    brain = view.brain
    discard, hints, stream = brain._discard_held_turn, brain._frame_hints, view.provider.stream
    lost = []

    def invalidate():
        lost.append(loss)
        if loss == "stop":
            brain.killswitch.trigger("stop")
        if loss == "hold":
            brain.frames_held = lambda: ("privacy", brain.clock.now())
        if loss == "window":
            view.update(windows=[[2]])
        if loss == "moved":
            view.update(region=[1, 0, 100, 100])
        if loss == "timeout":
            brain._deadline = brain.clock.now() - 0.001
        if loss == "takeover":
            brain.interrupt()

    async def finish(task):
        await discard(task)
        if stage == "drain" and not lost:
            invalidate()

    async def marks(frame):
        if stage == "request" and frame.seq == 3:
            invalidate()
        return await hints(frame)

    async def plan(*args, **kwargs):
        async for token in stream(*args, **kwargs):
            yield token
        if stage == "stream" and len(view.planned) == 3:
            invalidate()

    async def score(n):
        if n == 1:
            await view.finished[1].wait()
            view.update()
        return 0.1

    brain._discard_held_turn = finish
    brain._frame_hints = marks
    view.provider.stream = plan
    result = view.run(score)
    assert lost == [loss]
    assert result.status == {"stop": "stopped", "timeout": "timeout"}.get(loss, "unverified")
    assert result.turns == result.commands == 1
    assert view.scored == [2, 3] and view.posted == ["click"]
    # A takeover while the old stream drains may re-observe the target.
    reopened = stage == "stream" or (loss == "takeover" and stage == "drain")
    assert view.planned == ([[1], [2], [3]] if reopened else [[1], [2]])


@pytest.mark.parametrize("explicit", [0.1, 0.5, 0.9, None])
def test_updated_answer_below_early_threshold_still_needs_its_own_explicit_check(explicit):
    view = _UpdatingView(
        "click 10 10\n", 'answer "Current"\ndone "checked"\n', "click 40 40\n", max_turns=3, verify_done=True
    )
    checks = []
    verify = view.brain._verify_done

    async def verify_summary(summary, **kwargs):
        checks.append(summary)
        return await verify(summary, **kwargs)

    async def score(n):
        if n == 1:
            view.update()
            await view.finished[1].wait()
        return 0.1 if n < 3 else explicit

    view.brain._verify_done = verify_summary
    result = view.run(score)
    verified = explicit is not None and explicit >= view.brain.cfg.done_threshold
    assert checks == ["checked"] and view.scored == [2, 3, 3]
    assert result.status == ("done" if verified else "unverified")
    assert view.planned == [[1], [3]] and view.posted == ["click"]
    assert view.brain.said == (["Current"] if verified else [])


@pytest.mark.parametrize("invalid", [None, 1.2, -0.2, float("nan"), True])
def test_no_inheritance_of_a_passing_score_after_an_inconclusive_update(invalid):
    view = _UpdatingView("press tab\n", "click 20 20\n")

    async def score(n):
        if n == 1:
            view.update()
            return 0.95
        return invalid

    result = view.run(score)
    assert (result.status, result.verified_p, result.turns) == ("unverified", None, 1)
    assert view.scored == [2, 3] and view.planned == [[1]] and view.posted == ["press"]


@pytest.mark.parametrize("event", ["second_update", "contradiction", "stale", "nested", "wrong_target"])
def test_a_recheck_cannot_authorize_stale_input_or_exceed_the_request_budget(event):
    view = _UpdatingView("press tab\n", "click 20 20\n", "click 30 30\n")

    async def score(n):
        if n == 1:
            if event == "nested":
                await view.finished[1].wait()
            view.update(**({"changed_rect": []} if event == "contradiction" else {}))
            return 0.95
        if event == "second_update":
            view.update()
        if event == "stale":
            view.brain.ring.newest().meta["captured"] = 0.1
        if event == "wrong_target":
            view.update(display=2)
        return 0.1 if event == "nested" else 0.9

    result = view.run(score)
    assert (result.status, result.turns, result.commands) == ("unverified", 1, 1)
    assert view.posted == ["press"]
    assert view.scored == ([2] if event == "contradiction" else [2, 3])
    # After a second refresh the unused opportunity may inspect frame 4.
    # The old passing score gives it no authority to act.
    assert view.planned == {"nested": [[1], [2]], "second_update": [[1], [4]]}.get(event, [[1]])


def test_a_superseded_unsent_request_never_opens_its_stream():
    view = _UpdatingView("click 10 10\n", 'press tab\ndone "current"\n', 'say "unexpected"\n')
    preparing, changed, crossed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    turn, plan = view.brain._turn, view.provider.stream

    async def hints(frame):
        if frame.seq == 2:
            preparing.set()
            await changed.wait()
        return []

    async def planning(number):
        try:
            return await turn(number)
        finally:
            if number == 2:
                crossed.set()

    async def stream(messages, *, images, **kwargs):
        if images[-1].seq == 2:
            crossed.set()
        async for chunk in plan(messages, images=images, **kwargs):
            yield chunk

    async def score(n):
        if n == 1:
            await preparing.wait()
            view.update()
            changed.set()
            await crossed.wait()
        return 0.1

    view.brain._frame_hints = hints
    view.brain._turn = planning
    view.provider.stream = stream
    result = view.run(score)
    assert (result.status, result.turns) == ("done", 2)
    assert view.planned == [[1], [3]] and view.scored == [2, 3]
    assert view.posted == ["click", "press"]


@pytest.mark.parametrize("script", ['press tab\ndone "current"\n', 'answer "Current"\ndone "checked"\n'])
def test_target_loss_between_release_and_dispatch_cannot_use_a_held_plan(script):
    view = _UpdatingView("click 10 10\n", script)

    async def score(n):
        if n == 1:
            view.update()
            await view.finished[1].wait()
            release = view.brain._hold.set

            def change_before_dispatch():
                asyncio.get_running_loop().call_soon(lambda: view.update(display=2))
                release()

            view.brain._hold.set = change_before_dispatch
            return 0.1
        return 0.95 if script.startswith("answer") else 0.1

    result = view.run(score)
    assert (result.status, result.turns, result.commands) == ("unverified", 1, 1)
    assert view.posted == ["click"] and not view.brain.said


@pytest.mark.parametrize("event", ["error", "cancel", "truncated", "duplicate", "no_text", "nested"])
def test_unsafe_replacement_cannot_fall_through_to_another_request(event):
    from freefall.providers.base import ProviderError

    reply = {
        "duplicate": "press tab\npress tab\n",
        "nested": 'point "item"\n',
        "no_text": "",
    }.get(event, "click 30 30\n")
    view = _UpdatingView("click 10 10\n", "click 20 20\n", reply, "click 40 40\n", max_turns=3)
    stream = view.provider.stream

    async def plan(*args, **kwargs):
        async for chunk in stream(*args, **kwargs):
            if len(view.planned) == 3:
                if event == "error":
                    raise ProviderError("busy", status=503)
                if event == "cancel":
                    owner.cancel()
                    await asyncio.Event().wait()
            yield chunk
        if len(view.planned) == 3 and event == "truncated":
            view.provider.timing.truncated = True

    owner = None

    async def score(n):
        nonlocal owner
        owner = asyncio.current_task()
        if n == 1:
            await view.finished[1].wait()
            view.update()
        return 0.1

    view.provider.stream = plan
    if event == "cancel":
        with pytest.raises(asyncio.CancelledError):
            view.run(score)
    else:
        result = view.run(score)
        assert (result.status, result.turns, result.commands) == ("unverified", 1, 1)
    assert view.posted == ["click"] and view.planned == [[1], [2], [3]]
    assert view.scored == [2, 3]


@pytest.mark.parametrize("repeat", ["move 30 40", "press tab", 'type "sample"'])
def test_replacement_cannot_resend_an_earlier_line_even_after_a_different_action(repeat):
    view = _UpdatingView(
        'move 30 40\npress tab\ntype "sample"\nclick 10 10\n',
        "click 20 20\n",
        f'click 30 30\n{repeat}\ndone "no"\n',
        max_turns=3,
    )

    async def score(n):
        if n == 1:
            await view.finished[1].wait()
            view.update()
        return 0.1

    result = view.run(score)
    assert result.status == "unverified" and result.turns == 1
    assert view.posted == ["press", "type", "click"]
    assert view.scored == [4, 5] and view.planned == [[1], [4], [5]]


@pytest.mark.parametrize("first_score", [0.1, 0.95])
def test_permission_change_during_verification_never_authorizes_a_new_request(first_score):
    from freefall.modes import ExecutionMode

    view = _UpdatingView("press tab\n", "click 20 20\n")

    async def score(n):
        view.update()
        view.brain.cfg.mode = ExecutionMode.BACKGROUND
        return first_score

    result = view.run(score)
    assert result.status == "unverified" and result.turns == 1
    assert view.posted == ["press"] and view.scored == [2] and view.planned == [[1]]


@pytest.mark.parametrize("budget", [2, 3])
@pytest.mark.parametrize("first_score", [0.1, 0.95, None, TimeoutError()])
def test_opened_stale_plan_uses_one_request_but_no_execution_turn(budget, first_score):
    view = _UpdatingView("press tab\n", "click 20 20\n", 'click 30 30\ndone "new"\n', max_turns=budget)
    events = []
    view.brain.completion_trace = events.append

    async def score(n):
        if n == 1:
            await view.finished[1].wait()
            view.update()
            if isinstance(first_score, Exception):
                raise first_score
            return first_score
        return 0.1

    result = view.run(score)
    assert view.scored == [2, 3]
    assert result.verified_p is None
    assert view.planned == [[1], [2], [3]][:budget]
    assert view.posted == ["press", "click"][: budget - 1]
    assert [t.command for t in result.timings] == ["press tab", "click 30 30", 'done "new"'][: 1 if budget == 2 else 3]
    assert result.turns == budget - 1
    assert result.status == ("done" if budget == 3 else "unverified")
    assert result.planner_requests == budget and result.discarded_plans == 1
    assert len(result.request_ms["early"]) == len(result.request_ms["early_recheck"]) == 1
    assert len(result.request_ms["plan"]) == 2
    assert len(result.request_ms.get("replan", [])) == budget - 2
    assert all(ms >= 0 for times in result.request_ms.values() for ms in times)
    assert sum("request_ms=" in line for line in events) == budget + 2


@pytest.mark.parametrize("during", ["decision", "drain", "hints", "stream", "release"])
def test_successive_same_target_updates_replan_only_from_the_latest_frame(during):
    view = _UpdatingView(
        "press tab\n", "click 20 20\n", 'click 30 30\ndone "older"\n', 'click 40 40\ndone "new"\n', max_turns=4
    )
    brain = view.brain
    drain, stream = brain._discard_held_turn, view.provider.stream

    async def after(task):
        await drain(task)
        if during == "drain" and brain.ring.seq == 3:
            view.update()

    async def hints(frame):
        if during == "hints" and frame.seq == 3:
            view.update()
        return []

    async def plan(*args, **kwargs):
        async for token in stream(*args, **kwargs):
            yield token
        if len(view.planned) == 3:
            if during == "stream":
                view.update()
            if during == "release":
                release = brain._hold.set

                def invalidate():
                    asyncio.get_running_loop().call_soon(view.update)
                    release()

                brain._hold.set = invalidate

    async def score(n):
        if n == 1:
            await view.finished[1].wait()
            view.update()
        if n == 2 and during == "decision":
            view.update()
        return 0.1

    view.provider.stream = plan
    brain._frame_hints = hints
    brain._discard_held_turn = after
    result = view.run(score)
    reopened = during in ("stream", "release")
    assert view.planned == ([[1], [2], [3], [4]] if reopened else [[1], [2], [4]])
    assert (result.status, result.turns, result.commands) == ("done", 2, 3)
    assert view.scored == [2, 3] and view.posted == ["press", "click"]
    assert result.timings[1].command == ("click 40 40" if reopened else "click 30 30")
    assert result.planner_requests == len(view.planned) and result.discarded_plans == 1 + int(reopened)


@pytest.mark.parametrize("opened", [False, True])
def test_continual_updates_end_at_the_task_budget_without_releasing_a_stale_line(opened):
    view = _UpdatingView("press tab\n", *["click 20 20\n"] * 4, max_turns=4)
    stream = view.provider.stream
    prepared = []

    async def hints(frame):
        prepared.append(frame.seq)
        if not opened and frame.seq >= 3:
            view.update()
        return []

    async def plan(*args, **kwargs):
        async for token in stream(*args, **kwargs):
            yield token
        if opened and len(view.planned) > 2:
            view.update()

    async def score(n):
        if n == 1:
            await view.finished[1].wait()
            view.update()
        return 0.1

    view.provider.stream = plan
    view.brain._frame_hints = hints
    result = view.run(score)
    assert (result.status, result.turns, result.commands) == ("unverified", 1, 1)
    assert view.scored == [2, 3] and view.posted == ["press"]
    assert 3 <= len(prepared) <= 6
    assert len(view.planned) == result.planner_requests == (4 if opened else 2)
    assert result.discarded_plans == len(view.planned) - 1


@pytest.mark.parametrize("updated", [False, True])
@pytest.mark.parametrize("next_plan", ['say "Which page?"\n', 'click 30 30\ndone "no"\n'])
def test_takeover_reobserves_the_same_target_without_granting_new_input(updated, next_plan):
    view = _UpdatingView("press tab\n", "click 20 20\n", next_plan, max_turns=3)
    idle = []
    view.brain.user_idle = lambda: idle.append(True) or 2.0

    async def score(n):
        await view.finished[1].wait()
        if updated:
            view.update()
        view.brain.interrupt()
        return 0.95

    result = view.run(score)
    assert idle == [True] and view.scored == [2]
    assert view.posted == ["press"]
    assert view.planned == [[1], [2], [3 if updated else 2]]
    assert result.verified_p is None
    assert "user interrupted" in view.provider.calls[-1]["messages"][1].content
    assert result.planner_requests == 3 and result.discarded_plans >= 1
    if next_plan.startswith("say"):
        assert (result.status, result.turns, view.brain.said) == ("asked", 2, ["Which page?"])
    else:
        assert (result.status, result.turns, view.brain.said) == ("unverified", 1, [])


@pytest.mark.parametrize("stage", ["during", "cleanup", "gate"])
@pytest.mark.parametrize("loss", ["focus", "target", "mode", "stop"])
def test_replan_rechecks_target_after_asynchronous_work(stage, loss):
    from freefall.modes import ExecutionMode

    view = _UpdatingView("press tab\n", "click 20 20\n", 'click 30 30\ndone "new"\n', max_turns=3)
    brain = view.brain
    brain.cfg.app_client = True
    brain.client_focus = lambda: {"role": "field", "title": "Search"}
    drain, finalize = brain._discard_held_turn, brain._finalize

    def invalidate():
        if loss == "focus":
            brain.client_focus = lambda: None
        elif loss == "target":
            brain.task = "different task"
        elif loss == "stop":
            brain.killswitch.trigger("stop")
        else:
            brain.cfg.mode = ExecutionMode.BACKGROUND

    async def finish(task):
        await drain(task)
        if stage == "cleanup":
            invalidate()

    async def gate(cmd, verdict):
        result = await finalize(cmd, verdict)
        if stage == "gate" and len(view.planned) == 3:
            invalidate()
        return result

    async def score(n):
        if n == 1:
            await view.finished[1].wait()
            view.update()
            if stage == "during":
                invalidate()
        return 0.1

    brain._discard_held_turn = finish
    brain._finalize = gate
    result = view.run(score)
    assert view.posted == ["press"] and result.verified_p is None
    assert view.planned == ([[1], [2], [3]] if stage == "gate" else [[1], [2]])
    assert result.status == ("stopped" if loss == "stop" else "unverified")
    assert not brain.said


@pytest.mark.parametrize("source", ["cli", "paired"])
@pytest.mark.parametrize(
    "action,repeat,allow",
    [
        ("press tab", "key tab", True),
        ("press down", "press down", True),
        ("scroll 30 20 0 32", "scroll 30 20 0 32", True),
        ("click 10 10", "click 10 10", True),
        ("press return", "key enter", False),
        ('type "sample"', 'write "sample"', False),
        ("double 10 10", "doubleclick 10 10", False),
    ],
)
@pytest.mark.parametrize("progress", [False, True])
def test_only_a_fresh_step_with_visual_progress_can_repeat_navigation(source, action, repeat, allow, progress):
    from types import SimpleNamespace

    from PIL import Image

    from freefall.capture.capturer import Capturer
    from freefall.capture.gate import ChangeGate
    from test_brain import DISPLAY

    view = _UpdatingView(action + "\n", "click 15 15\n", repeat + '\ndone "next"\n', max_turns=3)
    brain = view.brain
    brain.ring.pop_seq(1)
    colors = iter(["white", "blue" if progress else "white", "green", "yellow"])
    backend = SimpleNamespace(name="synthetic", grab=lambda *_: Image.new("RGB", (320, 208), next(colors)))
    capture = Capturer(backend, DISPLAY, brain.clock, brain.ring, gate=ChangeGate(heartbeat_s=0.0))

    def update():
        frame = capture.capture_once()
        assert frame is not None
        if source == "paired":
            frame.meta.update(meta_received=True, display=1, captured=0.3)
        else:
            assert frame.display is DISPLAY and "meta_received" not in frame.meta
        return frame

    view.update = update
    update()

    async def score(n):
        if n == 1:
            await view.finished[1].wait()
            view.update()
        return 0.1

    result = view.run(score)
    assert view.scored == [3, 4] and view.planned == [[2], [3], [4]]
    if allow and progress:
        assert (result.status, result.turns, len(view.posted)) == ("done", 2, 2)
        assert view.posted[0] == view.posted[1]
    else:
        assert (result.status, result.turns, len(view.posted)) == ("unverified", 1, 1)


@pytest.mark.parametrize("gap", ["old_capture", "region", "missing_display", "remote", "client_ts"])
def test_remote_or_incomplete_frames_never_inherit_local_capture_authority(gap):
    view = _UpdatingView("press tab\n", "click 15 15\n", 'say "which?"\n', max_turns=3)
    brain = view.brain

    async def score(n):
        next_frame = view.update()
        if gap == "region":
            next_frame.display = replace(next_frame.display, x=10)
        elif gap == "old_capture":
            next_frame.meta["captured"] = 0.1
        elif gap == "missing_display":
            next_frame.meta.pop("display")
        else:
            brain.cfg.app_client = gap == "remote"
            for f in brain.ring.latest(8):
                f.meta = {"backend": "synthetic", "grab_ms": 1, "encode_ms": 1}
                if gap == "client_ts":
                    f.meta["client_ts"] = 0.4
        return 0.95

    result = view.run(score)
    assert (result.status, result.turns, result.verified_p) == ("unverified", 1, None)
    assert view.planned == [[1]] and view.scored == [2]
    assert view.posted == ["press"] and not brain.said


def test_transport_retry_is_timed_separately_and_does_not_buy_another_plan():
    from freefall.providers.base import ProviderError

    view = _UpdatingView("press tab\n", "click 20 20\n", 'say "unexpected"\n', max_turns=2)
    stream = view.provider.stream
    calls = []

    async def plan(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise ProviderError("busy", status=503)
        async for token in stream(*args, **kwargs):
            yield token

    async def score(n):
        if n == 1:
            await view.finished[1].wait()
            view.update()
        return 0.1

    view.provider.stream = plan
    view.brain._blip_sleep = lambda _: asyncio.sleep(0)
    result = view.run(score)
    assert (result.status, result.turns) == ("unverified", 1)
    assert view.posted == ["press"] and len(calls) == result.planner_requests == 3
    assert len(result.request_ms["plan"]) == 2 and len(result.request_ms["transport_retry"]) == 1
    assert result.discarded_plans == 1 and view.scored == [2, 3]


@pytest.mark.parametrize("platform", ["macos", "windows"])
@pytest.mark.parametrize(
    "change", ["stable", "focus", "switch_back", "bundle", "owner", "mode", "task", "missing_display", "no_meta"]
)
def test_client_state_and_split_frame_authority_survive_until_release(monkeypatch, platform, change):
    import json
    from pathlib import Path
    from types import SimpleNamespace

    from freefall.config import Config
    from freefall.providers.fake import FakeProvider
    from freefall.server.session import Session
    from test_server import frame

    from brain_host import as_brain_host

    as_brain_host(monkeypatch, platform)
    cases = Path(__file__).resolve().parents[1] / "protocol/client-contract/client_state_cases.json"
    state = next(
        c["client_state"]
        for c in json.loads(cases.read_text())["cases"]
        if c["platform"] == platform and not c["expect_terminal_context"]
    )
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", json.dumps({"risk": 0, "step_done": 0.1}))

    async def run():
        posted, scores, planned = [], [], []
        ready = asyncio.Event()

        async def event(name, **data):
            await session.receive(json.dumps({"type": name, "data": data}))

        async def capture(seq, color):
            session.media(frame(seq, color))
            if seq != 3 or change != "no_meta":
                fields = {} if seq == 3 and change == "missing_display" else {"display": 7}
                await event("media.frame.meta", seq=seq, captured=0.3, **fields)

        async def send(raw):
            msg = json.loads(raw)
            if msg["type"] == "computer.commands":
                for cmd in msg["data"]["cmds"]:
                    posted.append(cmd["line"])
                    session.resolve(cmd["cmd_id"], {"ok": True, "at": 0.2})
                    if len(posted) == 1:
                        await capture(2, "blue")

        session = Session(
            Config(provider="fake", decider="fake", grounder="", stt="none"), ws=SimpleNamespace(send=send)
        )
        try:
            await session.create({"platform": platform, "mode": "drive", "displays": [{"id": 7}]})
            await event("client.state", **state)
            await capture(1, "white")
            model = FakeProvider(script=["press tab\n", "click 10 10\n", 'say "Current?"\n'])
            brain = session.brain(model=model)
            stream, decide = model.stream, brain.decider.decide

            async def plan(*args, **kwargs):
                planned.append(kwargs["images"][-1].seq)
                async for token in stream(*args, **kwargs):
                    yield token
                if len(planned) == 2:
                    ready.set()

            async def verdict(questions, **kwargs):
                if questions[0].name == "step_done":
                    scores.append(kwargs["images"][0].seq)
                    if len(scores) == 1:
                        await ready.wait()
                        await capture(3, "green")
                        if change == "owner":
                            session.owner = not session.owner
                        if change == "task":
                            session.current = 12345
                        if change == "mode":
                            session.mode = "background"
                        if change == "switch_back":
                            await event("client.state", held=[], frontmost_bundle="other")
                        if change == "focus":
                            await event("client.state", **{**state, "ax_focus": None})
                        elif change == "bundle":
                            await event("client.state", **{**state, "frontmost_bundle": "other"})
                        else:
                            await event("client.state", **state)
                return await decide(questions, **kwargs)

            brain.decider.decide, model.stream = verdict, plan
            async with asyncio.timeout(3):
                result = await brain.run("Check the panel")
            if change == "stable":
                assert result.status == "asked" and brain.said == ["Current?"]
                assert planned == [1, 2, 3] and scores == [2, 3]
                assert posted == ["press tab", 'say "Current?"']
            else:
                assert result.status == "unverified" and result.verified_p is None
                assert planned == [1, 2] and scores == [2]
                assert posted == ["press tab"] and not brain.said
            assert not session.ring._waiters and brain._hold is None
        finally:
            await session.close()

    asyncio.run(run())


@pytest.mark.parametrize("line", ["inspect 1 1 10 10", 'point "locate"'])
@pytest.mark.parametrize("invalid", [False, True])
def test_new_inspection_or_pointer_step_preserves_dispatch_guards(line, invalid):
    from test_pointer import ScriptedPointer, masked_jpeg

    view = _UpdatingView("press tab\n", "click 20 20\n", line + '\ndone "new"\n', max_turns=3)
    brain = view.brain
    pointer = ScriptedPointer(["key tab" if invalid else "click 30 30"])
    brain.pointer = pointer

    async def score(n):
        if n == 1:
            await view.finished[1].wait()
            latest = view.update()
            latest.jpeg = masked_jpeg()
            if line.startswith("inspect") and invalid:
                latest.meta["discarded"] = True
        return 0.1

    result = view.run(score)
    if invalid:
        assert view.posted == ["press"] and result.status != "done"
    else:
        assert result.status == "done"
        if line.startswith("inspect"):
            assert view.posted == ["press"] and brain.extra_images[0].seq == 3
        else:
            assert pointer.calls == [("locate", False)] and view.posted == ["press", "click"]


@pytest.mark.parametrize("change", ["update", "focus", "stop"])
def test_target_changes_before_a_prepared_reader_starts_cannot_release_old_input(change):
    view = _UpdatingView("press tab\n", 'click 30 30\ndone "new"\n', max_turns=2)
    brain = view.brain
    observed = []

    async def hints(frame):
        observed.append(frame.seq)
        if frame.seq == 2:
            if change == "stop":
                brain.killswitch.trigger("stop")
            else:
                view.update(**({"windows": [[2]]} if change == "focus" else {}))
        return []

    async def score(n):
        return 0.1

    brain._frame_hints = hints
    result = view.run(score)
    assert result.discarded_plans == 0 and view.scored == [2]
    if change == "update":
        assert result.status == "done" and result.turns == 2
        assert observed == [1, 2, 3] and view.planned == [[1], [3]]
        assert view.posted == ["press", "click"]
    else:
        assert result.status == ("stopped" if change == "stop" else "unverified")
        assert result.turns == 1
        assert view.planned == [[1]] and view.posted == ["press"]


@pytest.mark.parametrize("loss", ["stop", "target", "takeover", "stale"])
def test_unchanged_score_cannot_release_an_input_after_a_read_only_prefix(loss):
    view = _UpdatingView("press tab\n", 'inspect 0 0 30 30\nclick 10 10\ndone "stale"\n', max_turns=2)
    brain = view.brain
    execute = brain.executor.execute

    async def inspect(cmd, frame):
        result = await execute(cmd, frame)
        if cmd.verb == "inspect":
            if loss == "target":
                view.update(display=2)
            if loss == "stop":
                brain.killswitch.trigger("stop")
            if loss == "takeover":
                brain.interrupt()
            if loss == "stale":
                view.update(captured=0.1)
        return result

    async def score(n):
        if n == 1:
            view.update()
            await view.finished[1].wait()
        return 0.1

    brain.executor.execute = inspect
    result = view.run(score)
    assert view.posted == ["press"]
    assert result.status == ("stopped" if loss == "stop" else "unverified")
    assert result.verified_p is None


@pytest.mark.parametrize("kind", ["early", "last"])
@pytest.mark.parametrize("change", ["target", "stale", "hold", "lost_history"])
def test_expired_or_unpaired_post_input_history_never_inherits_a_passing_score(kind, change):
    view = _UpdatingView("press tab\n", "click 20 20\n", max_turns=1 if kind == "last" else 2)
    brain = view.brain
    settle = brain._settle

    async def settled():
        result = await settle()
        if change == "lost_history":
            for _ in range(8):
                frame = view.update()
                frame.meta = {"client_ts": 1, "display": 1, "captured": 0.3}
        return result

    async def score(n):
        if change == "hold":
            brain.frames_held = lambda: ("privacy", brain.clock.now())
        elif change != "lost_history":
            view.update(**({"display": 2} if change == "target" else {"captured": 0.1}))
        return 0.95

    brain._settle = settled
    result = view.run(score)
    assert result.verified_p is None and result.status in ("max_turns", "unverified")
    assert view.planned == [[1]] and view.posted == ["press"] and result.turns == 1
    assert view.scored == ([] if change == "lost_history" else [2])


@pytest.mark.parametrize("change", ["unchanged", "display", "older", "focus", "takeover", "silent", "timeout", "stop"])
def test_explicit_verification_after_replanning_only_uses_the_new_input(change):
    view = _UpdatingView(
        "press tab\n",
        "click 20 20\n",
        'click 30 30\ndone "result"\n',
        max_turns=3,
        verify_done=True,
        max_seconds=0.3 if change == "timeout" else 3,
    )

    async def score(n):
        if n == 1:
            await view.finished[1].wait()
            view.update()
            return 0.1
        if n == 2:
            return 0.1
        if change == "display":
            view.update(display=2)
        elif change == "older":
            view.update(captured=0.1)
        elif change == "focus":
            view.update(windows=[[2]])
        elif change == "takeover":
            view.brain.interrupt()
        elif change == "stop":
            view.brain.killswitch.trigger("explicit stop")
        elif change == "silent":
            return None
        elif change == "timeout":
            await asyncio.Event().wait()
        return 0.95

    result = view.run(score)
    assert view.planned == [[1], [2], [3]] and view.posted == ["press", "click"]
    assert view.scored == [2, 3, 4]
    assert result.turns == 2 and result.planner_requests == 3 and result.discarded_plans == 1
    assert len(result.request_ms["explicit"]) == 1
    assert result.status == {"unchanged": "done", "timeout": "timeout", "stop": "stopped"}.get(change, "unverified")
    assert result.verified_p == (0.95 if change == "unchanged" else None)


@pytest.mark.parametrize("change", ["display", "window", "missing", "old", "takeover", "mode"])
def test_final_recheck_cannot_turn_target_loss_into_a_budget_extension(change):
    from freefall.modes import ExecutionMode

    view = _UpdatingView("press tab\n", 'click 10 10\ndone "unsafe"\n', max_turns=1, max_turns_hard=4)

    async def score(n):
        if change == "takeover":
            view.brain.interrupt()
        elif change == "mode":
            view.brain.cfg.mode = ExecutionMode.BACKGROUND
        else:
            view.update(
                **{
                    "display": {"display": 2},
                    "window": {"windows": [[2]]},
                    "missing": {"meta_received": False},
                    "old": {"captured": 0.1},
                }[change]
            )
        return 0.95

    result = view.run(score)
    assert result.status in ("max_turns", "unverified", "stopped") and result.verified_p is None
    assert view.scored == [2] and view.planned == [[1]] and view.posted == ["press"]
    assert result.extensions == 0 and result.turns == result.planner_requests == 1


@pytest.mark.parametrize("prefix", ['note "ok"', "move 5 5", "press down"])
@pytest.mark.parametrize("stage", ["after_prefix", "after_refocus"])
@pytest.mark.parametrize("change", ["stable", "window", "display", "held", "old", "missing", "stop", "takeover"])
def test_every_line_keeps_the_original_target_after_a_prefix(prefix, stage, change):
    view = _UpdatingView("press tab\n", "click 20 20\n", prefix + '\nclick 30 30\ndone "current"\n', max_turns=4)
    brain = view.brain
    execute, refocus = brain.executor.execute, brain._still_in_front
    sent = []

    def update():
        if change == "stop":
            brain.killswitch.trigger("stop")
        elif change == "takeover":
            brain.interrupt()
        elif change == "held":
            brain.frames_held = lambda: ("privacy", brain.clock.now())
        elif change != "stable":
            view.update(
                **{
                    "window": {"windows": [[2]]},
                    "display": {"display": 2},
                    "old": {"captured": 0.1},
                    "missing": {"meta_received": False},
                }[change]
            )

    async def record(cmd, frame):
        sent.append(cmd.raw)
        result = await execute(cmd, frame)
        if stage == "after_prefix" and cmd.raw == prefix:
            update()
        return result

    async def final_focus(cmd):
        result = await refocus(cmd)
        if stage == "after_refocus" and cmd.raw == "click 30 30":
            update()
        return result

    async def score(n):
        if n == 1:
            await view.finished[1].wait()
            view.update()
        return 0.1

    brain.executor.execute, brain._still_in_front = record, final_focus
    result = view.run(score)
    assert view.planned == [[1], [2], [3]] and view.scored == [2, 3]
    assert result.turns == 2 and result.planner_requests == 3 and result.discarded_plans == 1
    if change == "stable":
        assert result.status == "done" and sent == ["press tab", prefix, "click 30 30", 'done "current"']
    else:
        assert sent == ["press tab", prefix] and result.commands == 2
        assert result.status == ("stopped" if change == "stop" else "unverified")


@pytest.mark.parametrize("platform", ["macos", "windows"])
@pytest.mark.parametrize("prefix", ['note "ok"', "move 5 5", "press down"])
@pytest.mark.parametrize("action", ["press right", "click 30 30"])
@pytest.mark.parametrize(
    "change",
    ["stable", "late_heartbeat", "switch", "back", "late_back", "focus", "late_focus", "permission", "late_permission"],
)
def test_replanned_batch_rechecks_the_client_after_each_receipt_and_before_send(
    monkeypatch, platform, prefix, action, change
):
    import json
    from pathlib import Path
    from types import SimpleNamespace

    from brain_host import as_brain_host
    from freefall.config import Config
    from freefall.providers.fake import FakeProvider
    from freefall.server.session import Session
    from test_server import frame

    as_brain_host(monkeypatch, platform)
    cases = Path(__file__).resolve().parents[1] / "protocol/client-contract/client_state_cases.json"
    state = next(
        c["client_state"]
        for c in json.loads(cases.read_text())["cases"]
        if c["platform"] == platform and not c["expect_terminal_context"]
    )
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", json.dumps({"risk": 0, "step_done": 0.1}))

    async def run():
        posted, scores, planned = [], [], []
        ready = asyncio.Event()

        async def event(name, **data):
            await session.receive(json.dumps({"type": name, "data": data}))

        async def capture(seq, color):
            session.media(frame(seq, color))
            await event("media.frame.meta", seq=seq, captured=0.5 if seq == 5 else 0.3, display=7)

        async def invalidate():
            if change.endswith("permission"):
                session.owner = not session.owner
            elif change.endswith("focus"):
                await event("client.state", **{**state, "ax_focus": None})
            elif change != "stable":
                await event("client.state", **{**state, "frontmost_bundle": "other"})
                if change.endswith("back"):
                    await event("client.state", **state)

        async def send(raw):
            msg = json.loads(raw)
            if msg["type"] == "computer.commands":
                for cmd in msg["data"]["cmds"]:
                    line = cmd["line"]
                    posted.append(line)
                    at = 0.4 if line == action and change == "late_heartbeat" else 0.2
                    session.resolve(cmd["cmd_id"], {"ok": True, "at": at})
                    if len(posted) == 1:
                        await capture(2, "blue")
                    if line == prefix and not change.startswith("late_"):
                        await invalidate()
                    if line == action:
                        await capture(5 if change == "late_heartbeat" else 4, "red")

        session = Session(
            Config(provider="fake", decider="fake", grounder="", stt="none"), ws=SimpleNamespace(send=send)
        )
        try:
            await session.create({"platform": platform, "mode": "drive", "displays": [{"id": 7}]})
            await event("client.state", **state)
            await capture(1, "white")
            model = FakeProvider(script=["press tab\n", "click 10 10\n", f'{prefix}\n{action}\ndone "new"\n'])
            brain = session.brain(model=model)
            brain.cfg.max_turns = 4
            brain.cfg.verify_done = False
            stream, decide, stale = model.stream, brain.decider.decide, brain.executor._stale_target

            async def last_check(cmd, origin):
                result = await stale(cmd, origin)
                if change.startswith("late_") and cmd.raw == action:
                    if change == "late_heartbeat":
                        await capture(4, "green")
                    else:
                        await invalidate()
                return result

            async def plan(*args, **kwargs):
                planned.append(kwargs["images"][-1].seq)
                async for token in stream(*args, **kwargs):
                    yield token
                if len(planned) == 2:
                    ready.set()

            async def verdict(questions, **kwargs):
                if questions[0].name == "step_done":
                    scores.append(kwargs["images"][0].seq)
                    if len(scores) == 1:
                        await ready.wait()
                        await capture(3, "green")
                answers = await decide(questions, **kwargs)
                if questions[0].name == "step_done" and len(scores) == 1:
                    answers[0].probability = 0.95
                return answers

            brain.decider.decide, model.stream, brain.executor._stale_target = verdict, plan, last_check
            async with asyncio.timeout(3):
                result = await brain.run("Check the panel")
            assert planned == [1, 2, 3] and scores == [2, 3]
            assert result.turns == 2 and result.planner_requests == 3 and result.discarded_plans == 1
            if change in ("stable", "late_heartbeat"):
                assert result.status == "done" and posted == ["press tab", prefix, action, 'done "new"']
            else:
                assert posted == ["press tab", prefix] and result.commands == 2
                assert result.status == "unverified" and result.verified_p is None
            assert not session.pending and not session.ring._waiters
        finally:
            await session.close()

    asyncio.run(run())


@pytest.mark.parametrize("prefix", ['note "ok"', "move 5 5", "press down"])
@pytest.mark.parametrize("change", ["stable", "redraw", "switch_back", "held"])
def test_cli_capture_keeps_the_display_binding_across_a_replanned_batch(prefix, change):
    from types import SimpleNamespace

    from PIL import Image

    from freefall.capture.capturer import Capturer
    from test_brain import DISPLAY

    view = _UpdatingView("press tab\n", "click 20 20\n", prefix + '\npress right\ndone "current"\n', max_turns=4)
    brain = view.brain
    brain.ring.pop_seq(1)
    colors = iter(["white", "blue", "yellow", "black", "white", "blue", "yellow"])
    backend = SimpleNamespace(name="synthetic", grab=lambda *_: Image.new("RGB", (320, 208), next(colors)))
    capture = Capturer(backend, DISPLAY, brain.clock, brain.ring)

    def update():
        shot = capture.capture_once()
        assert shot is not None and "meta_received" not in shot.meta

    view.update = update
    update()
    sent = []
    execute = brain.executor.execute

    async def record(cmd, frame):
        sent.append(cmd.raw)
        result = await execute(cmd, frame)
        if cmd.raw == prefix:
            if change == "switch_back":
                capture.display = replace(DISPLAY, display_id=2)
                update()
                capture.display = DISPLAY
                update()
            elif change == "redraw":
                update()
            elif change == "held":
                brain.frames_held = lambda: ("privacy", brain.clock.now())
        return result

    async def score(n):
        if n == 1:
            await view.finished[1].wait()
            update()
        return 0.1

    brain.executor.execute = record
    result = view.run(score)
    assert view.planned == [[2], [3], [4]] and view.scored == [3, 4]
    assert result.turns == 2 and result.planner_requests == 3 and result.discarded_plans == 1
    if change == "stable" or (change == "redraw" and prefix == "press down"):
        assert result.status == "done" and sent == ["press tab", prefix, "press right", 'done "current"']
    else:
        assert result.status == "unverified" and sent == ["press tab", prefix]
