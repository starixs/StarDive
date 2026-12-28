"""Offline tests for seeing any numbered option, not only the first four."""

from __future__ import annotations

import pytest

from freefall.live.qwen_direct import _matches_pending_option as qwen_pending_option
from freefall.stardive.arbiter import BargeInArbiter, matches_option
from freefall.stardive.dsl import parse_ask_payload
from freefall.stardive.fast_lane import _matches_pending_option as fast_lane_pending_option
from freefall.stardive.option_index import option_index

FIVE = ["保存", "另存为", "导出", "打印", "取消"]
TWELVE = [f"选项{i}" for i in range(1, 13)]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("第一个", 1),
        ("第一", 1),
        ("选第一个", 1),
        ("选一", 1),
        ("1", 1),
        ("一", 1),
        ("first", 1),
        ("the first one", 1),
        ("第三个", 3),
        ("第3个", 3),
        ("3", 3),
        ("third", 3),
        ("3rd", 3),
        ("第五个", 5),
        ("第5个", 5),
        ("选第五个", 5),
        ("选第5个", 5),
        ("第五", 5),
        ("5", 5),
        ("五", 5),
        ("五号", 5),
        ("选项5", 5),
        ("选项五", 5),
        ("第五项", 5),
        ("请选第五个", 5),
        ("fifth", 5),
        ("the fifth", 5),
        ("fifth one", 5),
        ("the fifth one", 5),
        ("5th", 5),
        ("option 5", 5),
        ("number 5", 5),
        ("第十二个", 12),
        ("十二", 12),
        ("12", 12),
        ("twelfth", 12),
        ("第12项", 12),
        ("选第二项", 2),
        ("选项2", 2),
        ("2nd", 2),
        ("the second one", 2),
        ("选两项", None),
        ("请选两个", None),
        ("请选择3条", None),
        ("选一条", None),
        ("两个", None),
        ("一个", None),
        ("选一个", None),
        ("3个", None),
        ("today fifth", None),
        ("第五个按钮", None),
        ("第一百五", None),
        ("零", None),
        ("0", None),
        ("第0个", None),
        ("", None),
    ],
)
def test_option_index_reads_any_numbered_reply(text: str, expected: int | None) -> None:
    assert option_index(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "第五个",
        "第5个",
        "选第五个",
        "第五",
        "5",
        "选项5",
        "fifth",
        "the fifth one",
        "5th",
        "option 5",
    ],
)
def test_all_pending_option_matchers_accept_fifth_of_five(text: str) -> None:
    assert matches_option(text, FIVE) is True
    assert fast_lane_pending_option(text, FIVE) is True
    assert qwen_pending_option(text, FIVE) is True


@pytest.mark.parametrize(
    "text",
    ["第十二个", "十二", "12", "twelfth", "第12项", "the twelfth one"],
)
def test_twelfth_option_is_recognized(text: str) -> None:
    assert matches_option(text, TWELVE) is True
    assert fast_lane_pending_option(text, TWELVE) is True
    assert qwen_pending_option(text, TWELVE) is True


@pytest.mark.parametrize(
    "text",
    ["第六个", "6", "六", "sixth", "option 6", "第七个", "0", "第0个", "", "随便"],
)
def test_out_of_range_and_unrelated_replies_are_not_options(text: str) -> None:
    assert matches_option(text, FIVE) is False
    assert fast_lane_pending_option(text, FIVE) is False
    assert qwen_pending_option(text, FIVE) is False


def test_option_index_leaves_longer_phrases_alone() -> None:
    assert option_index("保存按钮") is None
    assert matches_option("保存按钮", FIVE) is False


def test_exact_option_names_still_match() -> None:
    for text in ("保存", "取消", "另存为"):
        assert matches_option(text, FIVE) is True
        assert fast_lane_pending_option(text, FIVE) is True
        assert qwen_pending_option(text, FIVE) is True


@pytest.mark.parametrize(
    ("text", "branch", "reason"),
    [
        ("第五个", "steer", "option"),
        ("第5个", "steer", "option"),
        ("5", "steer", "option"),
        ("fifth", "steer", "option"),
        ("保存", "steer", "option"),
    ],
)
def test_arbiter_steers_on_fifth_option_reply(text: str, branch: str, reason: str) -> None:
    decision = BargeInArbiter().decide(
        text,
        is_busy=True,
        has_active_goal=True,
        pending_ask_options=FIVE,
        epoch=3,
        speech_ts=2,
        frame_ts=1,
    )
    assert decision.branch == branch and decision.reason == reason
    assert decision.force_steering and decision.cancel_inflight_step and not decision.enqueue_mailbox


def test_arbiter_does_not_treat_sixth_reply_as_option() -> None:
    decision = BargeInArbiter().decide(
        "第六个",
        is_busy=True,
        has_active_goal=True,
        pending_ask_options=FIVE,
        epoch=3,
        speech_ts=2,
        frame_ts=1,
    )
    assert decision.reason != "option"


@pytest.mark.parametrize(
    "text",
    ["选两项", "请选两个", "请选择3条", "选一条", "一个", "选一个", "两个", "3个", "2项", "三项"],
)
def test_count_phrases_are_not_option_ordinals(text: str) -> None:
    trio = ["交通", "住宿", "餐饮"]
    assert option_index(text) is None
    assert matches_option(text, trio) is False
    assert fast_lane_pending_option(text, trio) is False
    assert qwen_pending_option(text, trio) is False


def test_three_option_ask_keeps_count_replies_out_of_option_steering() -> None:
    question, options = parse_ask_payload("想保留哪些内容？ | 交通 | 住宿 | 餐饮")
    assert question and options == ["交通", "住宿", "餐饮"]
    for text in ("选两项", "请选两个", "请选择3条"):
        decision = BargeInArbiter().decide(
            text,
            is_busy=True,
            has_active_goal=True,
            pending_ask_options=options,
            epoch=3,
            speech_ts=2,
            frame_ts=1,
        )
        assert decision.branch == "follow_up" and decision.reason == "new_goal"
        assert not decision.cancel_inflight_step
        assert qwen_pending_option(text, options) is False
        assert fast_lane_pending_option(text, options) is False
    for text in ("选第二项", "选项2", "2", "2nd", "the second one"):
        decision = BargeInArbiter().decide(
            text,
            is_busy=True,
            has_active_goal=True,
            pending_ask_options=options,
            epoch=3,
            speech_ts=2,
            frame_ts=1,
        )
        assert decision.branch == "steer" and decision.reason == "option"
        assert decision.cancel_inflight_step
        assert qwen_pending_option(text, options) is True
        assert fast_lane_pending_option(text, options) is True
