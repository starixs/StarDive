"""The prepared-target scoring fast path must return the same scores as the reference."""

from __future__ import annotations

import math
import re

import pytest

from freefall.live import resolve
from freefall.live.resolve import BUTTON_ROLES, TEXT_ROLES, match_ax, score_candidate


def _ref_is_cjk(token: str) -> bool:
    return bool(token) and all("\u4e00" <= ch <= "\u9fff" for ch in token)


def _ref_words(text: str) -> list[str]:
    out = []
    for w in re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", text.lower()):
        if _ref_is_cjk(w):
            out.append(w)
        else:
            out.append(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w)
    return out


def _ref_visible_names(c: dict) -> frozenset[str]:
    return frozenset(
        name.strip().casefold()
        for key in ("title", "label", "placeholder")
        if isinstance(name := c.get(key), str) and name.strip()
    )


def _ref_candidate_text(c: dict) -> str:
    return " ".join(str(c.get(k) or "") for k in ("title", "label", "placeholder", "id", "value"))


def _ref_score_candidate(
    target_words: list[str], roles: set[str] | None, c: dict, *, labels_only: bool = False
) -> float:
    labels = tuple(" ".join(label.split()) for label in _ref_visible_names(c))
    cw = set(_ref_words(" ".join(labels) if labels_only else _ref_candidate_text(c)))
    if not target_words:
        s = 0.6 if roles else 0.0
    else:
        hit = 0.0
        for w in target_words:
            if w in cw:
                hit += 1.0
            elif _ref_is_cjk(w):
                if any(w in x for x in cw if _ref_is_cjk(x)) or (
                    len(w) >= 2 and any(x in w for x in cw if _ref_is_cjk(x) and len(x) >= 2)
                ):
                    hit += 0.65
            elif any(x.startswith(w) or w.startswith(x) for x in cw if len(x) > 2 and not _ref_is_cjk(x)):
                hit += 1.0
        s = hit / len(target_words)
    role = c.get("role", "")
    if roles:
        if s > 0 or not target_words:
            s = s + 0.3 if role in roles else s * 0.5
        else:
            s = 0.0
    if role == "AXStaticText":
        s *= 0.8
    elif role not in resolve.INTERACTIVE and not (labels_only and roles and role in roles):
        s *= 0.6
    if any(resolve._coordinate(side) and side <= 0 for side in (c.get("w"), c.get("h"))):
        s = 0.0
    return min(s, 1.0)


CANDIDATES = [
    {"role": "AXButton", "title": "Save", "x": 0, "y": 0, "w": 80, "h": 24},
    {"role": "AXButton", "title": "Save As", "x": 10, "y": 0, "w": 90, "h": 24},
    {"role": "AXButton", "title": "Saved", "x": 20, "y": 0, "w": 80, "h": 24},
    {"role": "AXButton", "title": "Settings", "x": 0, "y": 30, "w": 80, "h": 24},
    {"role": "AXButton", "title": "Cancel 2", "x": 0, "y": 60, "w": 80, "h": 24},
    {"role": "AXStaticText", "title": "Download", "x": 0, "y": 90, "w": 80, "h": 24},
    {"role": "AXLink", "title": "Copy link", "x": 0, "y": 120, "w": 80, "h": 24},
    {"role": "AXTextField", "placeholder": "Search", "x": 0, "y": 150, "w": 120, "h": 24},
    {"role": "AXButton", "title": "保存", "x": 0, "y": 180, "w": 80, "h": 24},
    {"role": "AXButton", "title": "回复全部", "x": 0, "y": 210, "w": 80, "h": 24},
    {"role": "AXButton", "title": "下载", "x": 0, "y": 240, "w": 80, "h": 24},
    {"role": "AXButton", "title": "取消下载", "x": 0, "y": 270, "w": 80, "h": 24},
    {
        "role": "AXButton",
        "title": "  菜单  项目 ",
        "id": "btn_menu",
        "value": "菜单",
        "x": 0,
        "y": 300,
        "w": 80,
        "h": 24,
    },
    {"role": "AXStaticText", "label": "Status", "value": "save settings now", "x": 0, "y": 330, "w": 200, "h": 24},
    {"role": "AXImage", "title": "Icon", "x": 0, "y": 360, "w": 80, "h": 24},
    {"role": "AXButton", "title": "Zero", "x": 0, "y": 390, "w": 0, "h": 24},
    {"role": "AXButton", "title": "Negative", "x": 0, "y": 420, "w": 80, "h": -5},
    {"role": "AXButton", "title": "Float", "x": 0, "y": 450, "w": 80.0, "h": 24.0},
    {"role": "AXButton", "title": "Nan", "x": 0, "y": 480, "w": float("nan"), "h": 24},
    {"role": "AXButton", "title": "Missing", "x": 0, "y": 510},
    {"role": "AXMenuItem", "title": "It's", "x": 0, "y": 540, "w": 80, "h": 24},
    {"role": "AXButton", "title": "", "label": "  ", "placeholder": None, "x": 0, "y": 570, "w": 80, "h": 24},
]

TARGETS = [
    [],
    ["save"],
    ["save", "as"],
    ["sav"],
    ["settings"],
    ["setting", "save"],
    ["cancel", "2"],
    ["s"],
    ["下载"],
    ["取消", "下载"],
    ["保存"],
    ["回复", "全"],
    ["回复", "全部"],
    ["菜单"],
    ["menu"],
    ["button"],
    ["it", "s"],
]

ROLE_SETS = [None, {"AXButton"}, BUTTON_ROLES, TEXT_ROLES, {"AXLink"}, {"AXButton", "AXLink"}]


@pytest.mark.parametrize("labels_only", [False, True])
def test_score_candidate_matches_reference(labels_only):
    for target_words in TARGETS:
        for roles in ROLE_SETS:
            for candidate in CANDIDATES:
                expected = _ref_score_candidate(target_words, roles, candidate, labels_only=labels_only)
                actual = score_candidate(target_words, roles, candidate, labels_only=labels_only)
                assert actual == expected, (target_words, roles, candidate, actual, expected)


def test_prepared_target_scoring_matches_public_scoring():
    for target_words in TARGETS:
        prepared = resolve._prepare_target_words(target_words)
        for roles in ROLE_SETS:
            for candidate in CANDIDATES:
                for labels_only in (False, True):
                    expected = score_candidate(target_words, roles, candidate, labels_only=labels_only)
                    actual = resolve._score_candidate_prepared(prepared, roles, candidate, labels_only=labels_only)
                    assert actual == expected, (target_words, roles, candidate, labels_only, actual, expected)


def test_prepared_scoring_keeps_match_ax_decisions():
    table = [dict(c) for c in CANDIDATES]

    def title(target: str, threshold: float = 0.5):
        result = match_ax(target, table, threshold)
        return (result[0]["title"], result[1]) if isinstance(result, tuple) else result

    assert title("save") == ("Save", 1.0)
    assert title("settings") == ("Settings", 1.0)
    assert title("下载") == ("下载", 1.0)
    assert title("保存") == ("保存", 1.0)
    assert title("sav") is None
    assert title("missing target") is None
    assert title("zzz", 0.1) is None
    # Finite zero or negative sides still zero the score; a non-finite box is
    # left to the separate box checks, exactly as before.
    assert score_candidate(["zero"], None, CANDIDATES[15]) == 0.0
    assert score_candidate(["negative"], None, CANDIDATES[16]) == 0.0
    assert score_candidate(["nan"], None, CANDIDATES[18]) == 1.0


def test_scoring_fast_path_does_not_mutate_target_words():
    target_words = ["Save", "保存"]
    prepared = resolve._prepare_target_words(target_words)
    assert target_words == ["Save", "保存"]
    assert prepared == (("Save", False), ("保存", True))
    assert math.isfinite(score_candidate(target_words, None, CANDIDATES[0]))
