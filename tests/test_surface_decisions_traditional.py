"""Traditional Chinese parity for offline surface comparison and single-app requests."""

from __future__ import annotations

import asyncio

import pytest

from freefall.decide import base as q
from freefall.decide.local import LocalDecider
from freefall.decide.surfaces import describe_surfaces, single_app_request, surface_probability


def _scores(text: str):
    answers = asyncio.run(LocalDecider().decide([q.step_done(), q.needs_replan()], text=text))
    return tuple(a.probability for a in answers)


@pytest.mark.parametrize(
    ("description", "predicate", "expected", "observed"),
    [
        ("期望面板：歸檔。當前面板：歸檔。", "step_done", "歸檔", "歸檔"),
        ("目標視窗：待辦 4；當前視窗：待辦 4", "step_done", "待辦 4", "待辦 4"),
        ("期望分頁：奧斯陸 Q1。可見分頁：奧斯陸 Q2。", "step_done", "奧斯陸 Q1", "奧斯陸 Q2"),
        ("期望標籤頁：設定。可見標籤頁：設定。", "step_done", "設定", "設定"),
        ("期望檢視：日曆。實際檢視：日曆。", "step_done", "日曆", "日曆"),
        ("期望應用：郵件。可見應用：郵件。", "step_done", "郵件", "郵件"),
        ("計劃視窗：合約甲。當前視窗：合約乙。", "needs_replan", "合約甲", "合約乙"),
        ("計畫面板：合約甲。當前面板：合約乙。", "needs_replan", "合約甲", "合約乙"),
    ],
)
def test_traditional_surface_descriptions_compare_like_simplified(description, predicate, expected, observed):
    comparison = describe_surfaces(description)
    assert comparison is not None
    assert (comparison.predicate, comparison.expected, comparison.observed) == (predicate, expected, observed)
    positive = (predicate == "step_done") == (expected == observed)
    wanted = 0.95 if positive else 0.05
    assert surface_probability(predicate, description, has_frames=False, state=None) == wanted


@pytest.mark.parametrize(
    "description",
    [
        "期望面板：歸檔",
        "期望面板：歸檔。計劃面板：歸檔。",
        "期望面板：歸檔。可見視窗：歸檔。",
        "期望面板：歸檔。可見面板：歸檔。多餘內容",
        "目前沒有這個詞",
    ],
)
def test_traditional_surface_guards_stay_neutral(description):
    assert describe_surfaces(description) is None
    assert _scores(description) == (0.5, 0.5)


def test_traditional_unknown_surface_name_stays_neutral():
    assert describe_surfaces("期望面板：未知。可見面板：歸檔。") is not None
    assert _scores("期望面板：未知。可見面板：歸檔。") == (0.5, 0.5)


@pytest.mark.parametrize(
    "task",
    [
        "打開設定",
        "開啟設定",
        "啟動計算機。",
        "切換到瀏覽器",
        "切換至設定",
        "請打開「Project Desk」",
        "請幫我打開設定",
        "幫我開啟設定",
    ],
)
def test_traditional_single_app_requests_match(task):
    app = "計算機" if "計算機" in task else "設定"
    if "瀏覽器" in task:
        app = "瀏覽器"
    if "Project Desk" in task:
        app = "Project Desk"
    assert single_app_request(task, app) is True


@pytest.mark.parametrize(
    ("task", "app"),
    [
        ("打開設定並調整音量", "設定"),
        ("打開設定後點擊儲存", "設定"),
        ("打開「Project Desk」Pro", "Project Desk"),
        ("切換到設定頁面", "設定"),
        ("請打開設定", "日曆"),
        ("不要打開設定", "設定"),
        ("open Project Desk and save a document", "Project Desk"),
    ],
)
def test_traditional_single_app_guards_stay_terminal(task, app):
    assert single_app_request(task, app) is False


def test_traditional_surface_evidence_reaches_local_decider():
    matched = _scores("期望面板：歸檔。當前面板：歸檔。")
    assert matched[0] >= 0.8 and matched[1] == 0.5
    mismatch = _scores("期望面板：歸檔。可見面板：歸檔備份。")
    assert mismatch[0] < 0.5 and mismatch[1] == 0.5
    replanned = _scores("計劃視窗：合約甲。當前視窗：合約乙。")
    assert replanned[0] == 0.5 and replanned[1] >= 0.8
