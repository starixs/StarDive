"""Measure local choice scoring when normalized text is shared by every option (offline).

`LocalDecider.decide` scores a `choice` question by token overlap and a
whole-label match for every option. Before this change, each option re-ran
`normalize(text)` (NFKC, casefold, invisible-character stripping) and compiled
a regex to search that text, so a 150-option element list against a multi-KB
task text spent almost all its time re-normalizing the same string. The branch
normalizes the text and tokenizes it once per question, normalizes each option
name once, and rejects non-matching whole labels with a C-level substring test
before any regex runs.

The reference path below is the exact per-option loop from `main`. All inputs
are synthetic strings; no session, model, frame or network is involved. Run
from a checkout with the Freefall environment:

    python scripts/bench_local_choice_scoring.py
"""

from __future__ import annotations

import argparse
import asyncio
import random
import statistics
import time

from freefall.decide.base import Question
from freefall.decide.local import (
    LocalDecider,
    _choice_name,
    _choice_tokens,
    _whole_label,
)

EN_WORDS = [
    "Settings",
    "General",
    "Privacy",
    "Security",
    "Advanced",
    "Network",
    "Bluetooth",
    "Display",
    "Keyboard",
    "Mouse",
    "Sound",
    "Notifications",
    "Focus",
    "Screen",
    "Time",
    "Battery",
    "Storage",
    "Updates",
    "Developer",
    "About",
    "Save",
    "Cancel",
    "Open",
    "Close",
    "Search",
    "Export",
    "Import",
    "Delete",
    "Rename",
]
ZH_WORDS = [
    "设置",
    "通用",
    "隐私",
    "安全",
    "网络",
    "蓝牙",
    "显示",
    "键盘",
    "鼠标",
    "声音",
    "通知",
    "专注",
    "屏幕",
    "时间",
    "电池",
    "存储",
    "更新",
    "开发者",
    "关于",
    "保存",
    "取消",
    "打开",
    "关闭",
    "搜索",
    "导出",
    "导入",
    "删除",
    "重命名",
]


def reference_scores(opts, text):
    """The per-option scoring loop from `main` (normalizes the text per option)."""
    words = _choice_tokens(text)
    names = [_choice_name(o) for o in opts]
    scores = []
    for name in names:
        overlap = len(words & _choice_tokens(name))
        bonus = len(words) if _whole_label(text, name) else 0
        scores.append(overlap + bonus + 0.01)
    top = max(scores, default=0.0)
    return scores, names, top


def reference_probabilities(opts, text):
    scores, names, top = reference_scores(opts, text)
    if top > 0 and scores.count(top) > 1:
        from freefall.decide.local import _CLARIFY

        ask = next((i for i, name in enumerate(names) if _CLARIFY.match(name)), None)
        if ask is not None:
            scores[ask] = top * 2
    total = sum(scores) or 1.0
    return {o: s / total for o, s in zip(opts, scores)}


def build_cases():
    rng = random.Random(2)
    en_opts = [f"AXButton '{' '.join(rng.choice(EN_WORDS) for _ in range(2))} {i}'" for i in range(150)]
    en_text = (
        "Task: open settings and change display resolution to 1920x1080 while keeping scale at 100 percent. "
        + " ".join(rng.choice(EN_WORDS) for _ in range(400))
        + " 点击 设置 然后 选择 显示 分辨率"
    )
    zh_opts = [f"AXButton '{''.join(rng.choice(ZH_WORDS) for _ in range(3))}{i}'" for i in range(150)]
    zh_text = "任务：打开设置，进入显示，把分辨率改成 1920x1080，保持缩放 100%。" + "".join(
        rng.choice(ZH_WORDS) for _ in range(600)
    )
    small_opts = ["AXButton 'Save'", "AXButton 'Cancel'", "AXButton 'Open'", "AXButton 'Delete'"]
    return [
        ("en 150 options / 3.1 KB text", en_text, en_opts),
        ("zh 150 options / 1.3 KB text", zh_text, zh_opts),
        ("en 4 options / short text", "Task: click save now", small_opts),
    ]


async def measure(text, opts, *, repeats: int, reference: bool):
    q = Question("target", "choice", "Which element?", options=opts)
    decider = LocalDecider()
    if reference:
        answer = await decider.decide([q], text=text)
        ref = reference_probabilities(opts, text)
        assert answer[0].probabilities.keys() == ref.keys()
        for key, value in ref.items():
            assert abs(answer[0].probabilities[key] - value) < 1e-12
        samples = []
        for _ in range(repeats):
            t = time.perf_counter()
            reference_probabilities(opts, text)
            samples.append((time.perf_counter() - t) * 1000.0)
        return samples

    answer = await decider.decide([q], text=text)
    ref = reference_probabilities(opts, text)
    for key, value in ref.items():
        assert abs(answer[0].probabilities[key] - value) < 1e-12, (key, answer[0].probabilities[key], value)
    samples = []
    for _ in range(repeats):
        t = time.perf_counter()
        await decider.decide([q], text=text)
        samples.append((time.perf_counter() - t) * 1000.0)
    return samples


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeats", type=int, default=25)
    args = parser.parse_args()
    print(f"{'case':<34} {'main ms':>9} {'branch ms':>10} {'speedup':>8}")
    ok = True
    for name, text, opts in build_cases():
        old = await measure(text, opts, repeats=args.repeats, reference=True)
        new = await measure(text, opts, repeats=args.repeats, reference=False)
        old_ms = statistics.median(old)
        new_ms = statistics.median(new)
        speedup = old_ms / new_ms if new_ms else float("inf")
        print(f"{name:<34} {old_ms:>9.2f} {new_ms:>10.2f} {speedup:>7.1f}x")
        if old_ms < 1.0 and new_ms > old_ms:
            ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
