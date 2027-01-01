"""The local choice scorer must give each option the same score after the
normalized text is computed once per question (instead of once per option)."""

from __future__ import annotations

import asyncio

import pytest

from freefall.decide.base import Question
from freefall.decide.local import (
    LocalDecider,
    _choice_name,
    _choice_tokens,
    _choice_tokens_from_normalized,
    _whole_label,
    _whole_label_from_normalized,
    normalize,
)


def _reference_scores(opts, text):
    """The per-option scoring loop as it ran before normalized text was shared."""
    words = _choice_tokens(text)
    names = [_choice_name(o) for o in opts]
    scores = []
    for name in names:
        overlap = len(words & _choice_tokens(name))
        bonus = len(words) if _whole_label(text, name) else 0
        scores.append(overlap + bonus + 0.01)
    top = max(scores, default=0.0)
    if top > 0 and scores.count(top) > 1:
        # The caller applies the clarification tie-break with the full option
        # name; mirror it here only for the score comparison.
        pass
    return scores


CHOICE_CASES = [
    ("点击保存", ["AXButton '保存'", "AXButton '取消'"]),
    ("点击发送", ["AXButton '保存'", "AXButton '发送'"]),
    ("项目2", ["AXButton '项目记录2'", "AXButton '项目2'"]),
    ("点击是", ["AXButton '是'", "AXButton '否'"]),
    ("Save the document", ["AXButton 'Save'", "AXButton 'Save As'", "AXButton 'Discard'"]),
    ("SaveAs is not Save", ["AXButton 'Save'", "AXButton 'SaveAs'"]),
    # Full-width, combining marks, underscores, regex metacharacters and quoted names.
    ("Ｓａｖｅ　ｔｈｅ　ｆｉｌｅ", ["AXButton 'Save'", "AXButton 'Open'"]),
    ("submitting", ["AXButton 'Submit'", "AXButton 'Cancel'"]),
    ("send_button", ["AXButton 'Send'", "AXButton 'Delete'"]),
    ("Open (all)", ["AXButton 'Open (all)'", "AXButton 'Open'"]),
    ("He said 'Save' now", ["AXButton 'Save'", "AXButton 'Close'"]),
    ("Choose 項目 2 of 20", ["AXButton '項目2'", "AXButton '項目20'"]),
    ("保存草稿", ["AXButton '保存'", "AXButton '草稿'"]),
    ("wi-fi settings", ["AXButton 'Wi-Fi'", "AXButton 'Bluetooth'"]),
]


@pytest.mark.parametrize("text,opts", CHOICE_CASES)
def test_choice_probabilities_match_the_per_option_reference(text, opts):
    q = Question("target", "choice", "Which element?", options=opts)

    async def run():
        return (await LocalDecider().decide([q], text=text))[0]

    answer = asyncio.run(run())
    ref = _reference_scores(opts, text)
    total = sum(ref) or 1.0
    expected = {o: s / total for o, s in zip(opts, ref)}
    assert answer.probabilities == pytest.approx(expected)
    assert answer.choice == max(expected, key=expected.get)


@pytest.mark.parametrize(
    "text,label",
    [
        ("点击保存", "保存"),
        ("点击保存", "保"),
        ("Save", "Save"),
        ("SaveAs", "Save"),
        ("Save As", "Save"),
        ("项目2", "项目2"),
        ("项目20", "项目2"),
        ("项目2按钮", "项目2"),
        ("a_save_button", "save"),
        ("Open (all)", "Open (all)"),
        ("Open (all)", "Open"),
        ("Café", "Cafe\u0301"),
        ("cafe\u0301", "Café"),
        ("", "Save"),
        ("Save", ""),
        ("Save", "   "),
        ("Order[1]", "Order[1]"),
        ("Order[1]", "Order"),
    ],
)
def test_whole_label_from_normalized_matches_whole_label(text, label):
    assert _whole_label_from_normalized(normalize(text), normalize(label)) == _whole_label(text, label)


def test_choice_tokens_from_normalized_matches_choice_tokens():
    for text in (
        "",
        "save",
        "点击保存这个文件",
        "Process 项目记录2 和 项目2",
        "Cafe\u0301 ＳＡＶＥ_fix",
        "a b c",
    ):
        assert _choice_tokens_from_normalized(normalize(text)) == _choice_tokens(text)


def test_empty_options_and_abstention_label_still_work():
    async def run(opts, text):
        q = Question("target", "choice", "Which element?", options=opts)
        return (await LocalDecider().decide([q], text=text))[0]

    empty = asyncio.run(run([], "click"))
    assert empty.choice is None and empty.probabilities == {}
    abstain = asyncio.run(run(["AXButton 'Close'", "AXButton 'Ask which one'"], "click something unrelated"))
    assert abstain.choice == "AXButton 'Ask which one'"
