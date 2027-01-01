"""Measure Traditional Chinese parity in offline surface decisions.

Offline benchmark over in-memory strings only: no screen, network, model or input device.
"""

from __future__ import annotations

import argparse
import json

from freefall.decide import base as q
from freefall.decide.local import LocalDecider
from freefall.decide.surfaces import describe_surfaces, single_app_request, surface_probability


def _describe(text: str) -> bool:
    return describe_surfaces(text) is not None


def _describe_probability(text: str) -> bool:
    return surface_probability("step_done", text, has_frames=False, state=None) >= 0.8


def _single(task: str, app: str) -> bool:
    return single_app_request(task, app)


def _decision(text: str) -> str:
    import asyncio

    answers = asyncio.run(LocalDecider().decide([q.step_done(), q.needs_replan()], text=text))
    done, replan = (a.probability for a in answers)
    if done >= 0.8:
        return "step_done"
    if replan >= 0.8:
        return "needs_replan"
    if done == 0.5 and replan == 0.5:
        return "neutral"
    return "other"


def cases() -> list[dict]:
    items: list[tuple[str, str, callable, tuple, object]] = [
        # Traditional descriptions: expected match/replan comparisons.
        ("desc-panel-match", "description", _describe, ("期望面板：歸檔。當前面板：歸檔。",), True),
        ("desc-window-match", "description", _describe, ("目標視窗：待辦 4；當前視窗：待辦 4",), True),
        ("desc-tab-pair", "description", _describe, ("期望分頁：奧斯陸 Q1。可見分頁：奧斯陸 Q2。",), True),
        ("desc-label-tab", "description", _describe, ("期望標籤頁：設定。可見標籤頁：設定。",), True),
        ("desc-view", "description", _describe, ("期望檢視：日曆。實際檢視：日曆。",), True),
        ("desc-app", "description", _describe, ("期望應用：郵件。可見應用：郵件。",), True),
        ("desc-plan", "description", _describe, ("計劃視窗：合約甲。當前視窗：合約乙。",), True),
        ("desc-plan-alt", "description", _describe, ("計畫面板：合約甲。當前面板：合約乙。",), True),
        # Guards: malformed or ambiguous Traditional descriptions stay neutral.
        ("desc-guard-single", "description", _describe, ("期望面板：歸檔",), False),
        ("desc-guard-not-current", "description", _describe, ("期望面板：歸檔。計劃面板：歸檔。",), False),
        ("desc-guard-kind", "description", _describe, ("期望面板：歸檔。可見視窗：歸檔。",), False),
        ("desc-guard-unknown", "description", _describe_probability, ("期望面板：未知。可見面板：歸檔。",), False),
        ("desc-guard-extra", "description", _describe, ("期望面板：歸檔。可見面板：歸檔。多餘內容",), False),
        ("desc-guard-prose", "description", _describe, ("目前沒有這個詞",), False),
        # Traditional single-app requests.
        ("single-open", "single_app", _single, ("打開設定", "設定"), True),
        ("single-open-2", "single_app", _single, ("開啟設定", "設定"), True),
        ("single-launch", "single_app", _single, ("啟動計算機。", "計算機"), True),
        ("single-switch", "single_app", _single, ("切換到瀏覽器", "瀏覽器"), True),
        ("single-switch-to", "single_app", _single, ("切換至設定", "設定"), True),
        ("single-quoted", "single_app", _single, ("請打開「Project Desk」", "Project Desk"), True),
        ("single-prefix", "single_app", _single, ("請幫我打開設定", "設定"), True),
        ("single-prefix-2", "single_app", _single, ("幫我開啟設定", "設定"), True),
        ("single-guard-compound", "single_app", _single, ("打開設定並調整音量", "設定"), False),
        ("single-guard-sequence", "single_app", _single, ("打開設定後點擊儲存", "設定"), False),
        ("single-guard-long", "single_app", _single, ("打開「Project Desk」Pro", "Project Desk"), False),
        ("single-guard-mismatch", "single_app", _single, ("請打開設定", "日曆"), False),
        ("single-guard-negation", "single_app", _single, ("不要打開設定", "設定"), False),
        # End-to-end local decider reads Traditional surface evidence.
        ("decide-match", "decider", _decision, ("期望面板：歸檔。當前面板：歸檔。",), "step_done"),
        ("decide-mismatch", "decider", _decision, ("期望面板：歸檔。可見面板：歸檔備份。",), "other"),
        ("decide-replan", "decider", _decision, ("計劃視窗：合約甲。當前視窗：合約乙。",), "needs_replan"),
        ("decide-guard-neutral", "decider", _decision, ("目前沒有這個詞",), "neutral"),
    ]
    return [
        {"id": cid, "category": cat, "fn": fn, "args": args, "expected": expected}
        for cid, cat, fn, args, expected in items
    ]


def run() -> dict:
    results = []
    for item in cases():
        actual = item["fn"](*item["args"])
        results.append(
            {
                "id": item["id"],
                "category": item["category"],
                "expected": item["expected"],
                "actual": actual,
                "passed": actual == item["expected"],
            }
        )
    summary = {
        "cases": len(results),
        "passed": sum(r["passed"] for r in results),
        "failed": sum(not r["passed"] for r in results),
        "categories": sorted({r["category"] for r in results}),
    }
    return {"summary": summary, "results": results}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    data = run()
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0 if data["summary"]["failed"] == 0 and data["summary"]["cases"] > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
