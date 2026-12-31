"""Chinese stop requests with a polite lead-in, a task object or a negated verb."""

import pytest

from freefall.audio.utterance import is_stop
from freefall.stardive.eou import EOUController, EOUState, evaluate_semantic_closure, is_abort_phrase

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
    "你不做了？",
    "请停请停播放",
    "快停快停音乐",
    "请停请停请停请停",
    "快停快停，快停快停",
    "快停快，停",
    "请stop请stop",
    "快停快停？",
    "“快停快停",
    "「请停请停",
    "（请停请停",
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


@pytest.mark.parametrize(
    "text",
    [
        "请停止，请停止！",
        "请停止，请停止请停止",
        "请停止请停止、请停止",
        "先别动先别动",
        "先别动，先别动",
        "麻烦，停下",
        "麻烦，停一下",
        "请停，请停",
        "请停请停",
        "快停快停！",
        "快停快停快停",
        "快停手，快停手快停手",
        "帮我停下帮我停下、帮我停下",
        "先停一下，先停一下",
        "快停手，快停手",
        "帮我停下，帮我停下",
    ],
)
def test_repeated_chinese_stop_with_lead_in(text):
    assert is_stop(text)
    assert is_abort_phrase(text)
    closure = evaluate_semantic_closure(text)
    assert closure.tier == "complete" and closure.is_stop_fastpath and closure.reason == "stop"


def _frame(c, pcm, ms):
    return c.on_frame(voiced=bool(pcm), chunk_ms=ms, pcm_chunk=pcm, now_ts=2.0, epoch=1, frame_ts=1.5)


def test_leadin_stop_partial_commits_before_resumed_speech():
    """A probe that hears only "请停下" aborts at 240 ms, before "音乐" arrives at 260 ms.

    This is the same ambiguity as "请停止" vs "请停止播放": the stop fast path
    cannot wait for the rest of the sentence, so the tail starts a new utterance.
    """
    c = EOUController()
    _frame(c, b"a", 20)
    [probe] = _frame(c, b"", 200)
    assert probe.kind == "probe_asr"
    [commit] = c.on_semantic_probe(probe.utterance_id, evaluate_semantic_closure("请停下"))
    assert commit.kind == "commit_utterance" and c.closure.is_stop_fastpath
    assert c.state == EOUState.COMMITTED
    first = c.utterance_id
    # 20 ms later the rest of "请停下音乐" resumes speech as a new utterance.
    assert not _frame(c, b"b", 20)
    assert c.state == EOUState.SPEAKING and c.utterance_id == first + 1
