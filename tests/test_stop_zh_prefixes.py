"""Chinese stop requests with a polite lead-in, a task object or a negated verb."""

import pytest

from freefall.audio.utterance import is_stop
from freefall.skydive.eou import evaluate_semantic_closure, is_abort_phrase

STOP_PHRASES = [
    # Polite, urgent or soft lead-ins joined to an existing stop word.
    "请停下",
    "请停",
    "请你停下",
    "请停吧",
    "请停手",
    "快停下",
    "快停",
    "快停手",
    "先停",
    "先停下",
    "麻烦停下",
    "麻烦停一下",
    "帮我停下",
    "帮我停一下",
    # Stop word plus a task object or an aspect particle.
    "停下吧",
    "停手吧",
    "停一停吧",
    "停掉",
    "停掉吧",
    "停掉它",
    "停止任务",
    "停下任务",
    "停止当前任务",
    "停止操作",
    # Cancelling the operation rather than a subscription or an order.
    "取消掉",
    "取消一下",
    "取消操作",
    "取消任务",
    # Negated continuing actions said on their own.
    "别继续了",
    "不要继续了",
    "别再继续了",
    "别继续",
    "不要继续",
    "先别继续",
    "别做了",
    "不要做了",
    "不用做了",
    "不做了",
    "先别做了",
    "别弄了",
    "不要弄了",
    "不弄了",
    "先别弄了",
    "别干了",
    "不要干了",
    "不干了",
    "别点了",
    "不要点了",
    "别再点了",
    "算了别点了",
    "不要了",
    "先不要了",
    # Multi-part negation forms that the EOU abort pattern covers.
    "停一下别弄了",
    "请别再点了",
    "麻烦别点了",
    "别再操作了算了",
]

FULL_TASKS = [
    "停止播放",
    "请停止播放",
    "先停一下音乐",
    "帮我停一下音乐",
    "请停下音乐",
    "停掉音乐",
    "取消订阅",
    "取消订单",
    "别点保存",
    "不要停止",
    "StarDive请不要停止",
    "StarDive，输入停一下",
    "等等再打开邮件",
    "算了帮我查一下天气",
    "停一下音乐",
]


@pytest.mark.parametrize("text", STOP_PHRASES)
def test_chinese_stop_phrase_interrupts_at_once(text):
    assert is_stop(text)
    assert is_abort_phrase(text)
    closure = evaluate_semantic_closure(text)
    assert closure.tier == "complete" and closure.is_stop_fastpath and closure.reason == "stop"


@pytest.mark.parametrize("text", FULL_TASKS)
def test_chinese_full_task_with_stop_word_is_not_a_stop(text):
    assert not is_stop(text)
    assert not is_abort_phrase(text)
