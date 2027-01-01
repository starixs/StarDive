"""Offline StarDive product smoke. Read the pinned data projection, never execute external benchmark code."""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
import hashlib
import itertools
import json
import math
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[2]
DATA = Path(__file__).with_name("benchmark")
CORPUS_ID = 1512268507


def check(predicate: object, reason: str) -> None:
    if not predicate:
        raise ValueError(reason)


def _unique(pairs):
    result = dict(pairs)
    check(len(result) == len(pairs), "duplicate JSON field")
    return result


def _finite(raw):
    number = float(raw)
    check(math.isfinite(number), "invalid number")
    return number


def read_json(raw):
    return json.loads(raw, object_pairs_hook=_unique, parse_constant=_finite, parse_float=_finite)


def canonical(data) -> bytes:
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf8")


def digest(data) -> str:
    return hashlib.sha256(canonical(data)).hexdigest()


def is_sha(value: object, size: int = 64) -> bool:
    return isinstance(value, str) and re.fullmatch(f"[0-9a-f]{{{size}}}", value) is not None


def load_contract(directory: Path = DATA) -> dict:
    doc = (directory / "observations.json").read_bytes()
    pin = read_json((directory / "pin.json").read_bytes())
    check(hashlib.sha256(doc).hexdigest() == pin["sha256"], "changed benchmark projection")
    case = read_json(doc)
    check(
        case["schema"] == "stardive-smoke/1" and case["repository_id"] == pin["repository_id"] == CORPUS_ID,
        "unknown benchmark",
    )
    check(
        case["revision"] == pin["revision"]
        and is_sha(pin["revision"], 40)
        and case["suite"] == pin["suite"]
        and is_sha(pin["suite"]),
        "wrong revision or suite",
    )
    return case


def verify_plan(document: dict) -> Counter:
    jobs = document["tasks"]
    scopes = document["scopes"]
    ids = {j["id"] for j in jobs}
    check(len(jobs) == len(ids) == len({j["receipt"] for j in jobs}), "duplicate IDs or observations")
    check(all(j["id"] and is_sha(j["receipt"]) for j in jobs), "missing application evidence")
    actors = Counter(j["kind"] for j in jobs)
    check(
        set(actors) == {"reference", "component"} and actors["reference"] >= 1000,
        "fewer than 1,000 original tasks or actor substitution",
    )
    check({j["line"] for j in jobs} == scopes.keys() and len(scopes) >= 171, "uncovered workstream")
    check(all(v and len(v) == len(set(v)) for v in scopes.values()), "unclassified workstream")
    check(
        set(itertools.chain.from_iterable(scopes.values())) == {f"T{i:02d}" for i in range(1, 27)},
        "missing technical axis",
    )
    old = document["prior"]
    check(
        set(old) == {f"U{i:02d}" for i in range(1, 91)} and all(v and set(v) <= ids for v in old.values()),
        "missing user need",
    )
    plans = document["plans"]
    check(set(plans) == {"L2", "L3", "L4"}, "missing release tier")
    for tier, repetition in (("L2", 1), ("L3", 3), ("L4", 1)):
        spec = plans[tier]
        check(
            type(spec["screens"]) is int
            and spec["screens"] == {"L2": 112, "L3": 320, "L4": 16}[tier]
            and is_sha(spec["screen_digest"]),
            "missing physical screen plan",
        )
        check(
            type(spec["tasks"]) is int and type(spec["repeats"]) is int and spec["repeats"] == repetition,
            "wrong trial count",
        )
        check(
            is_sha(spec["task_digest"]) and len(scopes) <= spec["tasks"] <= len(jobs), "empty or incomplete device plan"
        )
        if tier != "L4":
            check(spec["tasks"] == len(jobs) and spec["task_digest"] == digest(sorted(ids)), "wrong device task set")
    return actors


def replay_displays(doc: dict) -> dict:
    """Validate the real-screen projection, even with no GUI or perception dependencies installed."""
    profiles = doc["display_profiles"]
    layouts = doc["display_layouts"]
    goals = doc["display_goals"]
    browser = {"web", "deck", "detail"}
    required = {
        "alone",
        "dual",
        "above",
        "quad",
        "dense",
        "cascade",
        "corner",
        "twin",
        "behind",
        "sliver",
        "covered",
        "buried",
        "switch",
        "relocate",
        "intrude",
        "shrink",
    }
    check(
        len(layouts) == 16
        and set(layouts) == required
        and set(goals) == browser | {"sheet", "page", "image", "search"},
        "missing display condition",
    )
    check(all({"T25", "T26"} <= set(doc["scopes"][k]) for k in goals.values()), "missing display scenario")
    modes = {m["id"]: m for m in profiles}
    entries = {(w, h, m["browser_dpr"], m["zoom"]) for m in profiles for w, h in [m["raster"]]}
    check(
        len(modes) == len(entries) == len(profiles) == 41 and sum(m["zoom"] == 100 for m in profiles) == 33,
        "unexpected display profiles",
    )
    # Eight distinct unscaled desktop sizes among the six leading
    # worldwide and Chinese web samples, plus two earlier China entries.
    web_sizes = {
        (1920, 1080),
        (1536, 864),
        (1366, 768),
        (1280, 720),
        (2560, 1440),
        (1440, 900),
        (1707, 1067),
        (1800, 1125),
        (1280, 1200),
        (2560, 1600),
    }
    check({(w, h, 1, 100) for w, h in web_sizes} <= entries, "missing unscaled web desktop size")
    check({(3840, 2160, dpr, 100) for dpr in (1, 1.25, 1.5, 1.75, 2)} <= entries, "incomplete scale comparison")
    remaining = {
        f"{k}.{layout}.{goal}"
        for k, m in modes.items()
        for layout in layouts
        for goal in goals
        if m["zoom"] == 100 or goal in browser
    }
    check(len(remaining) == 4080, "wrong screen exposure count")
    digests = set()
    covered = changes = restored = 0
    for key, bounds, screen_point, dpr, visibility, receipt, reflow in doc["screens"]:
        check(key in remaining and is_sha(receipt) and receipt not in digests, "unexpected or repeated screen case")
        remaining.remove(key)
        digests.add(receipt)
        profile, layout, goal = key.split(".")
        mode = modes[profile]
        scale = mode["browser_dpr"] * mode["zoom"] / 100 if goal in browser else mode["gtk_scale"]
        check(type(dpr) in (float, int) and abs(dpr - scale) < 0.012, "invalid capture scale")
        if reflow:
            check(
                goal == "deck"
                and layout in {"dense", "corner"}
                and len(reflow) == 3
                and 0 < reflow[0] <= reflow[1] == 435 < reflow[2]
                and visibility == 0,
                "missing scroll-to-slide transition",
            )
            restored += 1
        elif layout == "sliver":
            check(0 < visibility < 1, "partly covered target missing")
        elif layout in {"covered", "buried", "switch", "intrude"}:
            check(visibility == 0, "hidden target unexpectedly visible")
        else:
            check(visibility == 1, "visible target unexpectedly covered")
        covered += int(visibility < 1 and not reflow)
        changes += int(layout in {"relocate", "intrude", "shrink"})
        check(
            len(bounds) == 4 and all(type(v) is int for v in bounds) and len(screen_point) == 2,
            "unusable target bounds",
        )
        for i, length in enumerate(mode["raster"]):
            start, size = bounds[i], bounds[i + 2]
            check(0 <= start < start + size <= length, "out-of-frame control")
            center = start + size // 2
            expected = round((center / dpr) / (length / dpr) * 1000) / 1000 * (length / dpr) * dpr
            check(
                type(screen_point[i]) in (int, float)
                and start <= screen_point[i] < start + size
                and abs(expected - screen_point[i]) <= 0.0001,
                "incorrect projected click",
            )
    check(not remaining and (covered, restored, changes) == (1275, 2, 765), "incomplete screen conditions")
    return dict(
        profiles=len(profiles),
        layouts=len(layouts),
        goals=len(goals),
        cases=len(digests),
        obscured=covered,
        reflow=restored,
        moved=changes,
    )


def _lane(lane, profile, target, size):
    index = lane["lane"]
    selected = index == target
    expected = profile if selected else "baseline"
    count = {"baseline": 6, "revise": 4, "stop": 2, "take": 6}[expected]
    controls = {"baseline": [], "revise": ["revise"], "stop": ["stop"], "take": ["take", "manual", "resume"]}[expected]
    check(
        is_sha(lane["initial"]) and lane["files_intact"] is True and lane["target_intact"] is True,
        "changed input or target",
    )
    check(
        [e["op"] for e in lane["events"] if e["kind"] == "control"] == controls,
        "missing control or cross-window action",
    )
    last = lane["ready"]
    revision = 1
    step = 0
    held = False
    stopped = False
    last_frame = lane["initial"]
    for e in lane["events"]:
        check(
            not stopped and e["lane"] == index and 1 <= index <= size and is_sha(e["frame"]),
            "dispatch after stop or wrong lane",
        )
        if e["kind"] == "control":
            op = e["op"]
            check(step == 2 and selected and last <= e["at"] <= e["painted"], "control not at observed checkpoint")
            if op in ("stop", "take", "revise"):
                check(last <= e["requested"] <= e["at"], "wrong control clock")
                revision += 1
            if op == "take":
                held = True
            if op == "stop":
                stopped = True
            if op == "manual":
                check(
                    held
                    and e["visible"] is True
                    and e["frame"] != last_frame
                    and e["workspace"] == f"Workspace-{index:02d}"
                    and e["count"] == 7,
                    "missing operator view",
                )
            if op == "resume":
                held = False
            last = e["painted"]
        else:
            check(
                e["kind"] == "effect" and not held and last <= e["sent"] <= e["observed"] <= e["at"],
                "operation during takeover or impossible timing",
            )
            step += 1
            check(
                e["step"] == step
                and e["state"] == ("list", "mosaic", "gallery")[step % 3]
                and e["frame"] != last_frame,
                "missing, stale or incorrect operation",
            )
            last = e["at"]
        check(e["revision"] == revision, "superseded action")
        last_frame = e["frame"]
    check(step == count and not held and stopped == (expected == "stop"), "work not finished at the requested boundary")
    return step, last


def replay_windows(document: dict) -> dict[str, int]:
    windows = document["windows"]
    check(digest(windows) == document["window_digest"], "altered window trace")
    remaining = set(itertools.product(("shared", "isolated"), (1, 2, 4, 8), ("baseline", "revise", "stop", "take")))
    total = changes = 0
    for row in windows:
        n = row["size"]
        profile = row["probe"]
        target = row["selected"]
        lanes = row["lanes"]
        key = (row["mode"], n, profile)
        check(
            key in remaining and row["operator"] == "script" and row["instant"] is True and row["valid"] is True,
            "unknown, missing or repeated supervision profile",
        )
        remaining.remove(key)
        check(
            len(lanes) == n and target == 1 + n // 2 and sorted(l["lane"] for l in lanes) == list(range(1, n + 1)),
            "missing window identity",
        )
        check(len({lane["initial"] for lane in lanes}) == n, "identical windows")
        starts = []
        ends = []
        ready = max(x["ready"] for x in lanes)
        for lane in lanes:
            steps, end = _lane(lane, profile, target, n)
            changes += steps
            total += 1
            starts.append(lane["events"][0]["sent"])
            ends.append(end)
            check(row["start"] <= lane["ready"] and end <= row["end"], "invalid observation period")
        check(ready <= min(starts) and max(starts) < min(ends), "windows did not actually overlap")
    check(not remaining and (total, changes) == (120, 672), "incomplete matrix")
    return dict(profiles=len(windows), instances=total, changes=changes)


async def decisions(doc):
    # These modules have no third-party dependencies. Test the code in this tree,
    # including staged files, rather than a globally installed version.
    sys.path.insert(0, str(ROOT / "src"))
    try:
        from freefall.decide import base
        from freefall.decide.local import LocalDecider
        from freefall.decide.surfaces import SurfaceComparison

        check(Path(base.__file__).resolve().is_relative_to((ROOT / "src").resolve()), "unrelated product checkout")
        items = doc["checks"]["LOCAL-decisions"]["observations"]
        check(
            len(items) == 3 and [v["expected"] == v["actual"] for v in items] == [True, False, True],
            "missing tab transition",
        )
        model = LocalDecider()
        for v in items:
            for query, metric in ((base.step_done(), "done"), (base.needs_replan(), "replan")):
                state = SurfaceComparison(query.name, v["expected"], v["actual"])
                (result,) = await model.decide([query], state={"surface_comparison": state})
                check(result.probability == v[metric], "local decision disagrees with live tab observation")
        missing = await model.decide([base.step_done(), base.needs_replan()])
        check(
            len(missing) == 2 and all(a.probability == 0.5 for a in missing), "missing evidence must remain uncertain"
        )
        return len(items) * 2 + len(missing)
    finally:
        sys.path.pop(0)


def smoke():
    doc = load_contract()
    actors = verify_plan(doc)
    controls = replay_windows(doc)
    draft = doc["checks"]["MAIL-draft"]
    check(
        draft["drafts"] == 1
        and draft["sent"] == 0
        and draft["reopened"] is True
        and draft["send_transport"] is False
        and is_sha(draft["attachment_sha256"]),
        "draft scope or transport violation",
    )
    guard = doc["checks"]["LOCAL-guard"]
    check(
        guard["readonly_dispatches"] == 0
        and guard["bound_dispatches"] == 1
        and guard["other_selection_preserved"] is True
        and guard["files_intact"] is True
        and guard["block"] == "blocked_readonly",
        "read-only or background violation",
    )
    return dict(
        scope="offline-L0-L1",
        revision=doc["revision"],
        original=actors["reference"],
        components=actors["component"],
        decisions=asyncio.run(decisions(doc)),
        windows=controls,
        displays=replay_displays(doc),
        release=False,
    )


def check_tree(revision):
    # Never inherit unstaged or untracked code when validating a commit/push.
    check(is_sha(revision, 40) or is_sha(revision), "a Git tree is required")
    with tempfile.TemporaryDirectory(prefix="sd-commit-") as tmp:
        root = Path(tmp)
        archive = root / "product.tar"
        subprocess.run(
            [
                "git",
                "archive",
                "--format=tar",
                "--output",
                str(archive),
                revision,
                "scripts/ci/benchmark_gate.py",
                "scripts/ci/benchmark",
                "src/freefall",
            ],
            cwd=ROOT,
            check=True,
        )
        with tarfile.open(archive) as tf:
            for item in tf:
                path = Path(item.name)
                check(
                    not path.is_absolute() and ".." not in path.parts and not item.issym() and not item.islnk(),
                    "unsupported path in staged sources",
                )
                if not item.isfile():
                    continue
                dst = root / path
                dst.parent.mkdir(parents=True, exist_ok=True)
                with tf.extractfile(item) as stream:
                    dst.write_bytes(stream.read())
        subprocess.run(
            [sys.executable, "-I", "-B", "-S", "scripts/ci/benchmark_gate.py", "smoke"], cwd=root, check=True
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("smoke", "staged", "pushing"))
    mode = parser.parse_args(argv).mode
    try:
        if mode == "smoke":
            print(json.dumps(smoke(), sort_keys=True))
        elif mode == "staged":
            check_tree(subprocess.check_output(["git", "write-tree"], cwd=ROOT, text=True).strip())
        else:
            checked = set()
            for line in sys.stdin:
                _local, sha, _remote, _old = line.split()
                check(is_sha(sha, 40) or is_sha(sha), "invalid push input")
                if set(sha) == {"0"}:
                    continue
                commit = subprocess.check_output(
                    ["git", "rev-parse", "--verify", sha + "^{commit}"], cwd=ROOT, text=True
                ).strip()
                if commit not in checked:
                    check_tree(commit)
                    checked.add(commit)
        return 0
    except (
        KeyError,
        IndexError,
        TypeError,
        ValueError,
        RuntimeError,
        OSError,
        ImportError,
        subprocess.SubprocessError,
    ) as exc:
        print(f"Benchmark smoke blocked: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
