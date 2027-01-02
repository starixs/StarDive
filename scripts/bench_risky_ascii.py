"""Measure the offline risk check on an ASCII safety context.

`LocalDecider.risky` is called by the safety gate on the task text plus the
recent actions, usually 1-2 KB of plain ASCII. This times `risky` on a
1.5 KB ASCII context and on a 1.5 KB Chinese context, next to the two long
i18n regex scans it used to run, and checks a set of ASCII and non-ASCII
controls against the full patterns.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time

from freefall.decide import local
from freefall.decide.base import risk


def cases() -> list[dict]:
    risky = [
        "Delete the draft",
        "send_button",
        "please confirm order",
        "sell 100 shares",
        "mot de passe",
        "se connecter",
        "payments",
        "resend the code",
        "Sign In",
        "checkout",
        "api key",
        "empty the trash",
        "rm -rf /tmp",
        "transfer 5 usdt",
        "cancel my subscription",
    ]
    safe = [
        "Please open the report and summarize it.",
        "sell price",
        "withdraw history",
        "redeem code",
        "payload",
        "postcard",
        "spending",
        "deleterious",
        "Paid",
        "Deleted Items",
        "100 usdt",
        "a_b_c",
    ]
    i18n_risky = ["删除这个文件", "清空回收站", "отправить", "Ѕеnd", "submi\u0307t"]
    i18n_safe = ["请清空搜索", "pagó"]
    return (
        [{"group": "ascii_risky", "text": t, "expect": True} for t in risky]
        + [{"group": "ascii_safe", "text": t, "expect": False} for t in safe]
        + [{"group": "i18n_risky", "text": t, "expect": True} for t in i18n_risky]
        + [{"group": "i18n_safe", "text": t, "expect": False} for t in i18n_safe]
    )


def _median_us(fn, text: str, batches: int = 7, calls: int = 200) -> float:
    for _ in range(50):
        fn(text)
    samples = []
    for _ in range(batches):
        began = time.perf_counter()
        for _ in range(calls):
            fn(text)
        samples.append((time.perf_counter() - began) / calls * 1e6)
    return round(statistics.median(samples), 1)


def _decide_risk_us(text: str, batches: int = 7, calls: int = 100) -> float:
    decider = local.LocalDecider()
    question = risk()

    async def run(calls: int) -> float:
        began = time.perf_counter()
        for _ in range(calls):
            await decider.decide([question], text=text)
        return (time.perf_counter() - began) / calls * 1e6

    for _ in range(20):
        asyncio.run(run(1))
    samples = [asyncio.run(run(calls)) for _ in range(batches)]
    return round(statistics.median(samples), 1)


def contexts() -> dict[str, str]:
    ascii_text = (
        "Task: Please review the quarterly report and summarize the key findings for the team meeting.\nRecent: "
    )
    ascii_text = (ascii_text * 20)[:1500]
    zh_text = "任务：请确认是否删除该文件并发送给团队。报告内容显示本季度收入增长百分之二十，需要进一步核对明细。"
    zh_text = (zh_text * 40)[:1500]
    return {"ascii": ascii_text, "zh": zh_text}


def run() -> dict:
    results = []
    for case in cases():
        got = local.risky(case["text"])
        results.append(dict(case, got=got, ok=got == case["expect"]))

    contexts_ = contexts()
    timings = {}
    for name, text in contexts_.items():
        timings[name] = {
            "chars": len(text),
            "risky_us": _median_us(local.risky, text),
            "risky_search_us": _median_us(lambda t: local.RISKY.search(t), text),
            "i18n_search_us": _median_us(lambda t: local.RISKY_I18N.search(t), text),
            "plain_search_us": _median_us(lambda t: local.RISKY_I18N_PLAIN.search(t), text),
            "normalize_us": _median_us(local.normalize, text),
            "strip_marks_us": _median_us(local.strip_marks, text),
            "decide_risk_us": _decide_risk_us(text),
        }
    return dict(
        cases=len(results),
        passed=sum(r["ok"] for r in results),
        failed=[r for r in results if not r["ok"]],
        results=results,
        timings=timings,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    data = run()
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0 if data["passed"] == data["cases"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
