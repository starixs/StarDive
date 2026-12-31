"""Use the recording backend to exercise timestamped frames without desktop input."""

import asyncio

import pytest

from freefall.decide.fake import FakeDecider
from freefall.types import Frame
from test_brain import DISPLAY, _live


def typing(script, on_post, *, timed=True, score=0.99, **config):
    judge = FakeDecider({"risk": 0, "step_done": score, "needs_replan": 0.0})
    brain, planner, _, _ = _live(script, judge, **config)
    if timed:
        brain.ring.newest().meta.update(captured=1.0, meta_received=True)
    execute = brain.executor.execute
    writes = []

    async def record(command, frame):
        result = await execute(command, frame)
        if command.verb == "type":
            assert not result.error
            writes.append(command.verb)
            result.posted_client_t = 1.5
            on_post(brain)
        return result

    brain.executor.execute = record
    return brain, planner, judge, writes


def capture(brain, at, *, changed=True):
    meta = {"meta_received": True}
    if at is not None:
        meta["captured"] = at
    return brain.ring.push(Frame(b"field", 1280, 831, brain.clock.now(), display=DISPLAY, changed=changed, meta=meta))


@pytest.mark.parametrize("stamp", [1.4, None, "absent"], ids=["late", "missing-clock", "no-frame"])
@pytest.mark.parametrize("phase", ["explicit", "early", "last", "replan"])
def test_no_judgment_or_second_write_from_a_pre_input_screen(stamp, phase):
    def on_post(brain):
        if stamp != "absent":
            capture(brain, stamp)

    first = 'type "sample"\n' + ('done "entered"\n' if phase == "explicit" else "")
    brain, planner, judge, writes = typing(
        [first, 'type "sample"\ndone "entered"\n'],
        on_post,
        early_done_threshold=None if phase == "replan" else 0.8,
        max_turns=1 if phase == "last" else 2,
    )
    result = asyncio.run(brain.run("fill the field"))
    assert result.status == "unverified" and result.verified_p is None
    assert not any("step_done" in call["questions"] for call in judge.calls)
    assert writes == ["type"] and len(planner.calls) == 1


@pytest.mark.parametrize("stamp", [1.5, 1.6, None], ids=["coarse-clock", "fresh", "legacy"])
def test_valid_evidence_keeps_normal_completion(stamp):
    brain, _, judge, writes = typing(
        'type "sample"\ndone "entered"\n', lambda b: capture(b, stamp), timed=stamp is not None
    )
    result = asyncio.run(brain.run("fill the field"))
    assert result.status == "done" and writes == ["type"]
    assert sum("step_done" in call["questions"] for call in judge.calls) == 1


def test_recheck_does_not_replace_fresh_evidence_with_a_late_frame():
    brain, _, judge, writes = typing(
        'type "sample"\ndone "entered"\n', lambda b: capture(b, 1.6), score=0.1, max_turns=1
    )
    decide = judge.decide

    async def inject(questions, **kwargs):
        answers = await decide(questions, **kwargs)
        if "step_done" in judge.calls[-1]["questions"]:
            capture(brain, 1.4).jpeg = b"late"
        return answers

    judge.decide = inject
    result = asyncio.run(brain.run("fill the field"))
    assert result.status == "unverified" and writes == ["type"]
    assert sum("step_done" in call["questions"] for call in judge.calls) == 1


def test_metadata_can_arrive_after_the_first_change_before_verification():
    # An earlier change wakes settle, but the planner and verifier both read
    # the newest JPEG. Its time, delivered separately, must be checked too.
    def on_post(brain):
        capture(brain, 1.6)
        capture(brain, None).meta.clear()

    brain, _, judge, writes = typing('type "sample"\ndone "entered"\n', on_post)
    wait = brain.ring.wait_change_after
    brain.cfg.app_response_timeout_s = 1.0

    def receive_meta():
        brain.ring.newest().meta.update(captured=1.7, meta_received=True)
        brain.ring.notify()

    async def on_change(*args, **kwargs):
        first = await wait(*args, **kwargs)
        if kwargs.get("client_t") is not None:
            asyncio.get_running_loop().call_soon(receive_meta)
        return first

    brain.ring.wait_change_after = on_change
    decide = judge.decide

    async def check(questions, **kwargs):
        assert kwargs["images"][0].meta.get("captured") == 1.7
        return await decide(questions, **kwargs)

    judge.decide = check
    result = asyncio.run(brain.run("fill the field"))
    assert result.status == "done" and writes == ["type"]


def test_timed_read_only_answer_does_not_require_another_frame():
    brain, _, _, writes = typing('done "read"\n', lambda _: pytest.fail("unexpected input"))
    result = asyncio.run(brain.run("read the field"))
    assert result.status == "done" and not writes


def test_stop_while_waiting_takes_priority_over_missing_pixels():
    def on_post(brain):
        brain.killswitch.trigger("stop")

    brain, planner, _, writes = typing('type "sample"\n', on_post)
    result = asyncio.run(brain.run("fill the field"))
    assert result.status == "stopped" and writes == ["type"] and len(planner.calls) == 1


def test_missing_timestamps_on_both_sides_of_input_do_not_erase_the_stream_clock():
    brain, planner, judge, writes = typing('type "sample"\ndone "typed"\n', lambda b: capture(b, None))
    capture(brain, None)  # The planner's own frame has no timestamp either.
    result = asyncio.run(brain.run("fill the field"))
    assert result.status == "unverified" and writes == ["type"] and len(planner.calls) == 1
    assert not any("step_done" in call["questions"] for call in judge.calls)


@pytest.mark.parametrize("stamps", [(None,), (1.6, 1.4), (1.6,)], ids=["missing-clock", "late", "fresh"])
def test_folder_table_must_match_a_post_input_frame(monkeypatch, stamps):
    from brain_host import as_brain_host
    from freefall.elements import ElementStore
    from test_completion_feedback import listing, navigation

    as_brain_host(monkeypatch, "macos")
    brain, planner, *_ = navigation(["double 170 118\n"], max_turns=1)
    brain.ring.newest().meta.update(captured=1.0, meta_received=True)
    brain.elements = ElementStore()
    brain.elements.put(listing(brain.ring.seq, "Home", ["Archive"]))
    execute = brain.executor.execute

    async def navigate(cmd, frame):
        result = await execute(cmd, frame)
        result.posted_client_t = 1.5
        for stamp in stamps:
            capture(brain, stamp)
        brain.elements.put(listing(brain.ring.seq, "Archive", []))
        return result

    brain.executor.execute = navigate
    result = asyncio.run(brain.run("双击Archive文件夹"))
    assert result.status == ("done" if stamps == (1.6,) else "unverified")
    assert len(planner.calls) == 1 and [t.command for t in result.timings] == ["double 170 118"]
