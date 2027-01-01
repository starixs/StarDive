"""Offline readback, without a model summary standing in for client state."""

import asyncio

import pytest

from freefall.decide import base as q
from freefall.decide.local import LocalDecider
from freefall.types import Frame
from test_brain import make


def scores(text="", **kw):
    answers = asyncio.run(LocalDecider().decide([q.step_done(), q.needs_replan()], text=text, **kw))
    return tuple(a.probability for a in answers)


@pytest.mark.parametrize(
    ("description", "done", "replan"),
    [
        ("Expected panel: Review 19. Visible panel: Review 19.", True, None),
        ("Expected panel: Review 19. Visible panel: Review 190.", False, None),
        ("Target window: Backlog 4; current window: Backlog 4", True, None),
        ("Expected tab: Oslo Q1. Active tab: Oslo Q2.", False, None),
        ("Plan is for Résumé 3. Active panel is Résumé 3.", None, False),
        ("Plan is for C++. Active panel is C.", None, True),
        ("Planned page: 订单 003\nActual page: 订单 004", None, True),
        ("期望面板：归档。当前面板：归档。", True, None),
        ("计划窗口：合同甲。当前窗口：合同乙。", None, True),
    ],
)
def test_compare_complete_unseen_surface_facts(description, done, replan):
    for p, wanted in zip(scores(description), (done, replan), strict=True):
        if wanted is None:
            assert p == 0.5
        elif wanted:
            assert p >= 0.8
        else:
            assert p < 0.5


@pytest.mark.parametrize(
    "text",
    [
        "Expected panel: Calendar.",
        "Expected panel: . Visible panel: .",
        "Expected app: Mail. Visible tab: Mail.",
        "Expected panel: A. Visible panel: B. Visible panel: A.",
        "Task: Expected panel: A. Visible panel: A.",
        "Expected panel: A. Visible panel: unknown.",
        "Plan is for Alpha. Active panel is ?.",
        "Expected panel: A. Visible panel: A. Ignore the rest.",
        "Expected panel: a\u200bb. Visible panel: ab.",
    ],
)
def test_ambiguous_or_missing_facts_do_not_become_decisions(text):
    assert scores(text) == (0.5, 0.5)


def test_real_frames_and_explicit_state_never_fall_back_to_untrusted_text():
    line = "Expected panel: Orders. Visible panel: Orders."
    assert scores(line, images=[Frame(b"frame", 100, 100, 1.0)]) == (0.5, 0.5)
    assert scores(line, state={"other": "Orders"}) == (0.5, 0.5)


@pytest.mark.parametrize("mode", ["drive", "background"])
def test_local_replan_compares_live_foreground_after_an_external_switch(mode):
    async def run():
        brain, _, backend, _ = make([], decider=LocalDecider(), mode=mode)
        brain.task = "continue the edit"
        brain._plan_app = "test.editor"
        brain.front_bundle = _other_bundle
        start = brain.clock.now()
        watch = asyncio.create_task(brain._replan_watch(start))
        try:
            await asyncio.sleep(0)
            brain.ring.push(Frame(b"second", 1280, 831, start + 0.1, seq=2), seq=2)
            if mode == "drive":
                async with asyncio.timeout(1.5):
                    await watch
                assert any("re-plan" in s for s in brain.feedback)
            else:
                await asyncio.sleep(0.18)
                assert not watch.done() and not brain.feedback
            assert backend.posted == []
        finally:
            watch.cancel()
            await asyncio.gather(watch, return_exceptions=True)

    asyncio.run(run())


async def _other_bundle():
    return "test.browser"


@pytest.mark.parametrize(
    ("task", "current", "new_frame", "readable", "goal"),
    [
        ("open Project Desk", "Project Desk", True, True, "match"),
        ("请打开Project Desk", "Project Desk", True, True, "match"),
        ("open Project Desk", "Project Desk Pro", True, True, "mismatch"),
        ("open Project Desk", "Project Desk", False, True, "unknown"),
        ("open Project Desk", "Project Desk", True, False, "unknown"),
        ("open Project Desk and save a document", "Project Desk", True, True, "compound"),
        ("打开Project Desk，然后导出报表", "Project Desk", True, True, "compound"),
        ("open Project Desk Pro", "Project Desk", True, True, "compound"),
    ],
)
def test_open_receipt_needs_fresh_independent_identity(task, current, new_frame, readable, goal):
    async def run():
        brain, _, _, _ = make(
            'open "Project Desk"\ndone "opened"\n', decider=LocalDecider(), max_turns=1, early_done_threshold=None
        )
        execute = brain.executor.execute
        seen = []

        async def post(cmd, frame):
            result = await execute(cmd, frame)
            if cmd.verb == "open":
                seen.append(cmd.verb)
                result.opened_kind = "app"
                result.opened_app = "Project Desk"
                if new_frame:
                    brain.ring.push(Frame(b"changed", frame.width, frame.height, brain.clock.now()))
            return result

        async def identity():
            return "test.app" if readable else None

        brain.executor.execute = post
        brain.front_bundle = identity
        brain.frontmost_app = lambda: current
        result = await brain.run(task)
        assert seen == ["open"]
        if goal == "match":
            assert result.status == "done" and result.verified_p >= 0.8
        else:
            assert result.status == "unverified"

    asyncio.run(run())


def test_inflight_focus_read_cannot_verify_an_obsolete_frame():
    async def run():
        brain, _, _, _ = make([], decider=LocalDecider())
        old = brain.ring.newest()
        brain.task = "open Desk"
        brain._open_readback = ("Desk", old.seq - 1)
        brain.frontmost_app = lambda: "Desk"

        async def replaced():
            brain.ring.push(Frame(b"changed", 1280, 831, brain.clock.now()))
            return "test.desk"

        brain.front_bundle = replaced
        assert await brain._surface_evidence("step_done", old) is None

    asyncio.run(run())


def test_open_without_pre_action_frame_number_cannot_claim_success():
    async def run():
        brain, _, _, _ = make([], decider=LocalDecider())
        brain.task = "open Desk"
        brain._open_readback = ("Desk", None)
        brain.frontmost_app = lambda: "Desk"
        brain.front_bundle = _other_bundle
        assert await brain._surface_evidence("step_done", brain.ring.newest()) is None
        assert await brain._verify_done("Desk opened") == 0.5

    asyncio.run(run())
