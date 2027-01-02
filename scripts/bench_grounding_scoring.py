"""Measure grounding candidate scoring speed on a 150-element AX table (offline).

The baseline functions are the scoring path from main: every candidate rebuilds
its text, tokenizes it with ``re.findall`` and re-checks each target word for
CJK/prefix matches. The current implementation prepares the target words once
and uses compiled tokenizer patterns. Scores must stay bit-for-bit identical.
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import time

from freefall.live import resolve


def baseline_is_cjk(token: str) -> bool:
    return bool(token) and all("\u4e00" <= ch <= "\u9fff" for ch in token)


def baseline_words(text: str) -> list[str]:
    out = []
    for w in re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", text.lower()):
        if baseline_is_cjk(w):
            out.append(w)
        else:
            out.append(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w)
    return out


def baseline_visible_names(c: dict) -> frozenset[str]:
    return frozenset(
        name.strip().casefold()
        for key in ("title", "label", "placeholder")
        if isinstance(name := c.get(key), str) and name.strip()
    )


def baseline_candidate_text(c: dict) -> str:
    return " ".join(str(c.get(k) or "") for k in ("title", "label", "placeholder", "id", "value"))


def baseline_score(target_words: list[str], roles: set[str] | None, c: dict, *, labels_only: bool = False) -> float:
    labels = tuple(" ".join(label.split()) for label in baseline_visible_names(c))
    cw = set(baseline_words(" ".join(labels) if labels_only else baseline_candidate_text(c)))
    if not target_words:
        s = 0.6 if roles else 0.0
    else:
        hit = 0.0
        for w in target_words:
            if w in cw:
                hit += 1.0
            elif baseline_is_cjk(w):
                if any(w in x for x in cw if baseline_is_cjk(x)) or (
                    len(w) >= 2 and any(x in w for x in cw if baseline_is_cjk(x) and len(x) >= 2)
                ):
                    hit += 0.65
            elif any(x.startswith(w) or w.startswith(x) for x in cw if len(x) > 2 and not baseline_is_cjk(x)):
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


def baseline_scores(target: str, candidates: list[dict], *, labels_only: bool = False) -> list[float]:
    _, _, roles, content, _ = resolve._parse_query(target)
    return [baseline_score(content, roles, c, labels_only=labels_only) for c in candidates]


def current_scores(target: str, candidates: list[dict], *, labels_only: bool = False) -> list[float]:
    _, _, roles, content, _ = resolve._parse_query(target)
    prepared = resolve._prepare_target_words(content)
    return [resolve._score_candidate_prepared(prepared, roles, c, labels_only=labels_only) for c in candidates]


EN_NAMES = [
    "Save",
    "Cancel",
    "Search",
    "Settings",
    "Downloads",
    "New Tab",
    "Close",
    "Back",
    "Forward",
    "Refresh",
    "Profile",
    "Menu",
    "Share",
    "Copy link",
    "Delete",
    "Archive",
    "Reply",
    "Reply all",
    "Forward message",
    "Mark as read",
    "Compose",
    "Send",
    "Attach",
    "Draft",
    "Inbox",
    "Starred",
    "Important",
    "Chats",
    "Spam",
    "Trash",
    "Account",
    "Help",
    "Feedback",
    "Sign out",
    "Open folder",
    "Rename",
    "Move to",
    "Details",
    "Properties",
    "Zoom in",
    "Zoom out",
    "Fit to screen",
    "Full screen",
    "Undo",
    "Redo",
    "Cut",
    "Paste",
    "Select all",
    "Find",
    "Replace",
    "Preferences",
    "Extensions",
    "History",
    "Bookmarks",
    "Print",
    "Export",
    "Import",
    "Sync",
    "Pause",
    "Resume",
    "Start",
    "Stop",
    "Next",
    "Previous",
    "Finish",
    "Skip",
    "Continue",
    "Agree",
    "Decline",
    "Allow",
    "Block",
    "Retry",
]
ZH_NAMES = [
    "保存",
    "取消",
    "搜索",
    "设置",
    "下载",
    "新建标签页",
    "关闭",
    "返回",
    "前进",
    "刷新",
    "个人资料",
    "菜单",
    "分享",
    "复制链接",
    "删除",
    "归档",
    "回复",
    "回复全部",
    "转发",
    "标记已读",
]


def build_table(names: list[str], roles: list[str]) -> list[dict]:
    table = []
    for i in range(150):
        name = names[i % len(names)] + (f" {i // len(names) + 1}" if i >= len(names) else "")
        c = {
            "role": roles[i % len(roles)],
            "title": name,
            "x": (i * 37) % 1200,
            "y": (i * 53) % 800,
            "w": 80 + (i % 5) * 10,
            "h": 24,
            "enabled": True,
        }
        if i % 7 == 0:
            c["value"] = f"value {i}"
        if i % 11 == 0:
            c["label"] = f"Label {i}"
        table.append(c)
    return table


def cases() -> list[tuple[str, str, list[dict]]]:
    en = build_table(EN_NAMES, ["AXButton", "AXStaticText", "AXLink", "AXTextField", "AXMenuItem"])
    zh = build_table(ZH_NAMES, ["AXButton", "AXStaticText", "AXLink", "AXTextField"])
    return [
        ("en_exact", "save 1", en),
        ("en_fuzzy", "sav", en),
        ("en_miss", "zebra", en),
        ("en_two_words", "new tab", en),
        ("zh_exact", "保存1", zh),
        ("zh_partial", "下", zh),
        ("zh_ordinal", "倒数第二个归档", zh),
        ("zh_miss", "完全不存在的事项", zh),
    ]


def measure(fn, repeats: int) -> float:
    samples = []
    inner = max(1, 200 // max(1, repeats // 10))
    for _ in range(repeats):
        t0 = time.perf_counter()
        for _ in range(inner):
            fn()
        samples.append((time.perf_counter() - t0) / inner * 1e6)
    return statistics.median(samples)


def run(repeats: int = 200) -> dict:
    rows = []
    for name, target, table in cases():
        before = baseline_scores(target, table)
        after = current_scores(target, table)
        if before != after:
            raise SystemExit(f"score mismatch in {name}: {before} != {after}")
        old_us = measure(lambda t=target, cs=table: baseline_scores(t, cs), repeats)
        new_us = measure(lambda t=target, cs=table: current_scores(t, cs), repeats)
        rows.append(
            {
                "case": name,
                "target": target,
                "baseline_us": round(old_us, 1),
                "optimized_us": round(new_us, 1),
                "speedup": round(old_us / new_us, 2),
                "identical": before == after,
            }
        )
    return {"cases": rows, "resolution": _resolution(repeats)}


def _resolution(repeats: int) -> dict:
    en = build_table(EN_NAMES, ["AXButton", "AXStaticText", "AXLink", "AXTextField"])
    zh = build_table(ZH_NAMES, ["AXButton", "AXStaticText", "AXLink", "AXTextField"])
    queries = [("save", en), ("新建标签页", zh), ("settings", en), ("下载", zh), ("zebra", en)]
    timings = []
    decisions = []
    for target, table in queries:
        result = resolve.match_ax(target, table)
        timings.append(measure(lambda t=target, cs=table: resolve.match_ax(t, cs), repeats))
        decisions.append(
            {
                "target": target,
                "title": result[0].get("title") if isinstance(result, tuple) else None,
                "score": round(result[1], 3) if isinstance(result, tuple) else None,
            }
        )
    return {"match_ax_us": round(statistics.median(timings), 1), "decisions": decisions}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=200)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    result = run(args.repeats)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    print(f"{'case':<14} {'baseline_us':>12} {'optimized_us':>13} {'speedup':>8}")
    for row in result["cases"]:
        print(f"{row['case']:<14} {row['baseline_us']:>12.1f} {row['optimized_us']:>13.1f} {row['speedup']:>7.2f}x")
    print(json.dumps(result["resolution"], ensure_ascii=False))


if __name__ == "__main__":
    main()
