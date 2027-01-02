"""Compare a requested UI surface with an independent observation, offline.

A destination is evidence for a navigation step. A plan's starting surface
is instead a precondition for the remaining actions. Keep these separate.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal

Subject = Literal["step_done", "needs_replan"]


def _name(value: object) -> str | None:
    if not isinstance(value, str) or not 0 < len(value) <= 255 or not value.isprintable():
        return None
    name = unicodedata.normalize("NFC", value).strip().casefold()
    if name in {"", "?", "-", "unknown", "none", "n/a", "unavailable", "未知", "不确定", "不可用"}:
        return None
    return name


@dataclass(frozen=True)
class SurfaceComparison:
    """Two observations from the same scope. Never serialize these values to a remote provider."""

    predicate: Subject
    expected: str
    observed: str

    def probability(self, question: str) -> float:
        left, right = _name(self.expected), _name(self.observed)
        if self.predicate != question or left is None or right is None:
            return 0.5
        positive = (left == right) if question == "step_done" else (left != right)
        return 0.95 if positive else 0.05


# The text-only API also accepts a complete two-field description. Do not
# search arbitrary task prompts, command results or accessibility text.
_SURFACE = r"panel|window|page|tab|view|app|application|面板|窗口|視窗|页面|頁面|标签页|標籤頁|分頁|视图|檢視|应用|應用"
_FIELD = re.compile(
    rf"(?P<role>expected|target|requested|planned|visible|active|current|observed|actual|期望|目标|目標|计划|計劃|計畫|当前|當前|可见|可見|实际|實際)"
    rf"\s*(?P<kind>{_SURFACE})\s*(?:[:：]|\bis\b|是)\s*(?P<name>.+)",
    re.IGNORECASE,
)
_PLAN = re.compile(r"plan\s+is\s+for\s+(.+)", re.IGNORECASE)
_CURRENT = {"visible", "active", "current", "observed", "actual", "当前", "可见", "实际", "當前", "可見", "實際"}


def describe_surfaces(text: str) -> SurfaceComparison | None:
    if len(text) > 640:
        return None
    parts = re.split(r"[.;]\s+|[。；]|\n", text.strip().removesuffix(".").removesuffix("。"))
    if len(parts) != 2:
        return None
    now = _FIELD.fullmatch(parts[1].strip())
    if not now or now["role"].casefold() not in _CURRENT:
        return None
    target = _FIELD.fullmatch(parts[0].strip())
    if target:
        role = target["role"].casefold()
        if role in _CURRENT or target["kind"].casefold() != now["kind"].casefold():
            return None
        return SurfaceComparison(
            "needs_replan" if role in {"planned", "计划", "計劃", "計畫"} else "step_done", target["name"], now["name"]
        )
    plan = _PLAN.fullmatch(parts[0].strip())
    if plan:
        return SurfaceComparison("needs_replan", plan[1], now["name"])
    return None


def surface_probability(question: str, text: str, *, has_frames: bool, state: dict | None) -> float:
    if state is not None:
        evidence = state.get("surface_comparison")
    elif not has_frames:
        evidence = describe_surfaces(text)
    else:
        evidence = None
    if not isinstance(evidence, SurfaceComparison):
        return 0.5
    return evidence.probability(question)


def single_app_request(task: str, application: str) -> bool:
    """An app launch must be the entire request, not a prefix of a larger job."""
    intent = re.fullmatch(
        r"(?:(?:please\s+)?(?:open|launch|switch\s+to)\s+|(?:请|請|帮我|幫我|请帮我|請幫我)?(?:打开|打開|开启|開啟|启动|啟動|切换到|切換到|切换至|切換至)\s*)(.+?)",
        task.strip().removesuffix(".").removesuffix("。"),
        re.IGNORECASE,
    )
    if intent is None:
        return False
    target = intent[1].strip()
    if (target[:1], target[-1:]) in {('"', '"'), ("'", "'"), ("“", "”"), ("「", "」")}:
        target = target[1:-1]
    name = _name(target)
    return name is not None and name == _name(application)
