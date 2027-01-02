"""Independent click feedback and page-scoped toggle rescue on the shared Live brain."""

from __future__ import annotations

import asyncio
import json
from itertools import product
from pathlib import Path

import pytest

import brain_host
from freefall.config import Config
from freefall.live import qwen_direct
from freefall.stardive.progress import TaskProgress
from freefall.types import Frame
from test_configurable_token_limit import _distinct_jpeg, _make_session, _SteppingWS, _TokenStepAdapter
from test_stardive_progress import _distinct_grid

_PAGE = ("Fixture", "Page")
_POINTS = {"A": (800, 800), "B": (900, 900), "C": (300, 300)}
_CASES = json.loads(
    (Path(__file__).parents[1] / "protocol/client-contract/toggle_progress_cases.json").read_text(encoding="utf-8")
)["cases"]


def _clicks(progress, feedback, points="ABABAB", page=_PAGE):
    before, _ = _distinct_grid(0)
    for seed, (symbol, point) in enumerate(zip(feedback, points, strict=False), 1):
        after = before if symbol == "N" else _distinct_grid(seed)[0]
        yield progress.evaluate_step(
            verbs=["click"],
            receipts=["click->dispatched_no_visual_change" if symbol == "N" else "click->dispatched_check_new_frame"],
            before_luma=before,
            after_luma=after,
            page_key=page,
            verified_pixel_change=symbol != "N",
            strong_visual_evidence=symbol == "Y",
            click_points=[_POINTS[point]],
        )
        before = after


@pytest.mark.parametrize("word", ["".join(parts) for parts in product("NY", repeat=6)])
def test_only_two_recent_matching_rounds_can_signal_a_toggle(word):
    p = TaskProgress()
    for step, v in enumerate(_clicks(p, word), 1):
        assert v.toggle_loop_detected == (word[:step].endswith(("NYNY", "YNYN")))
        if word.count("N") == 1:
            assert not v.should_halt and not p.avoid_toggles_summary()
        if v.should_halt:
            break


@pytest.mark.parametrize(
    "feedback,points,expected",
    [
        ("WYWY", "ABAB", True),
        ("YWYW", "ABAB", True),
        ("WWWW", "ABAB", False),
        ("YNYN", "ABBA", False),
        ("YNYN", "ABAC", False),
        ("YNYNYY", "ABABAB", False),
        ("YNNYN", "AABAB", False),
    ],
)
def test_each_leg_needs_consistent_recent_evidence(feedback, points, expected):
    assert list(_clicks(TaskProgress(), feedback, points))[-1].toggle_loop_detected is expected


def test_a_multi_click_batch_has_only_one_visual_result():
    p = TaskProgress()
    verdict = p.evaluate_step(
        verbs=["click"] * 4,
        receipts=["click->dispatched_check_new_frame"] * 3 + ["click->dispatched_no_visual_change"],
        click_points=[_POINTS[point] for point in "ABAB"],
        verified_pixel_change=True,
        strong_visual_evidence=True,
        page_key=_PAGE,
    )
    assert not verdict.toggle_loop_detected and not p.avoid_toggles_summary()
    assert not any(v.toggle_loop_detected for v in _clicks(p, "YNY"))


@pytest.mark.parametrize("verb", ["inspect", "load_history", "wait", "think", "key"])
@pytest.mark.parametrize("page", [("Other", "Page"), ("Fixture", "Other")])
def test_known_page_change_breaks_clicks_even_when_the_step_returns_early(verb, page):
    p = TaskProgress()
    list(_clicks(p, "YNY"))
    p.evaluate_step(verbs=[verb], page_key=page, had_failure=verb == "key")
    assert not next(_clicks(p, "N", "B")).toggle_loop_detected


@pytest.mark.parametrize("page", [None, _PAGE, ("  FIXTURE ", " page ")])
def test_same_or_unknown_page_inspection_preserves_pending_loop(page):
    p = TaskProgress()
    list(_clicks(p, "YNY"))
    p.evaluate_step(verbs=["inspect"], page_key=page)
    assert next(_clicks(p, "N", "B")).toggle_loop_detected


def test_compaction_cannot_reintroduce_older_coordinates_after_switching_apps():
    context = qwen_direct._LiveContext()
    try:
        context.begin_isolated_task()
        context.observe_toggle_app("fixture")
        context.add_note("保留当前笔记")
        context.set_avoid_toggles_summary("切换区域 (800, 800)")
        context._window_header = context._compact_header("")
        assert "Avoid toggles: 切换区域 (800, 800)" in context._window_header
        context.set_avoid_toggles_summary("切换区域 (801, 800)")
        context.observe_toggle_app("other")
        for text in (context._window_header, context.live_snapshot()):
            assert "保留当前笔记" in text
            assert "Avoid toggles:" not in text
    finally:
        context.store.close()


@pytest.mark.parametrize("host,mode", [("macos", "drive"), ("windows", "background")])
@pytest.mark.parametrize("case", _CASES, ids=lambda case: case["id"])
def test_text_turn_scopes_toggle_advice_to_one_unresolved_loop(monkeypatch, host, mode, case):
    """Remove the cooldown so it cannot mask duplicate advisor calls."""
    brain_host.as_brain_host(monkeypatch, host)
    monkeypatch.setattr(qwen_direct, "_STRATEGY_ADVISOR_STRATEGY_COOLDOWN_S", 0)
    monkeypatch.setattr(qwen_direct, "_STRATEGY_ADVISOR_COOLDOWN_S", 0)

    async def run():
        ws = _SteppingWS(_distinct_jpeg)
        session = _make_session(ws, Config(stt="off", provider="fake:scripted"))
        session.platform, session.mode = host, mode
        session.modes.add(mode)
        session.state = {"frontmost_app": "Fixture", "ax_focus": {"context": "Page"}}
        samples = []
        advice = []
        clicks = []

        class Adapter(_TokenStepAdapter):
            _ws_pruned_items = 0

            async def reset_session(self, system_prompt):
                if case.get("switch_app") == "rollover" and len(clicks) == 4:
                    switch_app()

            async def stream_turn(self, **kwargs):
                samples.append((kwargs["user_text"], kwargs["context"].live_snapshot()))
                async for reply in super().stream_turn(**kwargs):
                    yield reply

        actions = ["click %d %d\n" % _POINTS[point] for point in case["points"]]
        adapter = Adapter([*actions, "done 已检查页面\n"])
        agent = session.live = qwen_direct.QwenDirectLiveAgent(
            session, adapter=adapter, db_path=":memory:", enable_roi_guard=False, milestone_interval=0
        )

        def switch_app():
            session.state = {"frontmost_app": "Other", "ax_focus": {"context": "Page"}}
            adapter._ws_pruned_items += 1

        async def advise(*, reason, **kwargs):
            advice.append((len(clicks), reason))
            if case.get("switch_app") == "advisor":
                switch_app()
            return "" if case.get("empty_advice") else "请核对目标"

        async def dispatch(cmd, *args, **kwargs):
            if cmd.verb == "done":
                return "done", "done"
            assert cmd.verb == "click"
            clicks.append((cmd.args["x"], cmd.args["y"]))
            step = len(clicks)
            if step == case.get("prune"):
                adapter._ws_pruned_items += 1
                if case.get("switch_app") is True:
                    switch_app()
                if case.get("switch_app") == "rollover":
                    agent.context.compactions += 1
            symbol = case["feedback"][step - 1]
            agent._last_action_pixel_changed = symbol != "N"
            agent._last_action_strong_visual_evidence = symbol == "Y"
            if symbol == "N":
                return "dispatched_no_visual_change", "observe"
            session.ring.push(
                Frame(
                    seq=session.ring.seq + 1,
                    t=session.clock.now() + 0.01,
                    jpeg=_distinct_jpeg(step),
                    width=640,
                    height=400,
                    meta={"display": 1, "scale": 1, "meta_received": True},
                )
            )
            return "dispatched_check_new_frame", "continue"

        async def inspect(prev_frame, **kwargs):
            if case.get("switch_app") == "inspect":
                switch_app()
            return prev_frame

        monkeypatch.setattr(agent, "_dispatch_dsl", dispatch)
        monkeypatch.setattr(agent, "_request_inspect_frame", inspect)
        monkeypatch.setattr(agent, "_consult_visual_strategy_advisor", advise)
        monkeypatch.setattr(agent, "_resolve_visual_advisor", lambda: None)
        try:
            await agent.run_text_once("逐次点击按钮切换到指定页面")
            expected = case["halt"] or len(actions)
            assert clicks == [_POINTS[point] for point in case["points"][:expected]]
            assert agent.stats["stall_halts"] == int(bool(case["halt"]))
            assert adapter.calls == expected + int(not case["halt"])
            assert not ws.commands
            assert advice == [(step, "toggle_loop") for step in case["advisor_steps"]]
            if step := case.get("prune"):
                for text in samples[step]:
                    assert ("已反复点击无效的切换区域" in text) == (not case.get("switch_app"))
                    if case.get("switch_app"):
                        assert "请核对目标" not in text
                        assert "切换按钮且页面未向前推进" not in text
        finally:
            await agent.close()

    asyncio.run(run())
