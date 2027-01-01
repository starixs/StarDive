"""Fail-closed engineering controls. These injected failures are never an Agent or user score."""

from __future__ import annotations
from collections import Counter
import itertools
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

if __package__:
    from .benchmark_gate import ROOT, DATA, check as require, read_json
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from benchmark_gate import ROOT, DATA, check as require, read_json

PLAN = read_json((DATA / "engineering.json").read_bytes())


def exact(got, expected):
    a, b = list(got), list(expected)
    require(bool(b) and len(set(b)) == len(b) and Counter(a) == Counter(b), "unexpected item set")


def check_control(name, data):
    if name == "zh-stop":
        for group, texts in PLAN["zh"].items():
            exact((r["text"] for r in data[group]), texts)
            for row in data[group]:
                require(
                    all(row[k] is (group != "tasks") for k in ("is_stop", "abort", "fastpath")),
                    "zh-stop classification",
                )
        require(
            data["summary"]
            == {
                "stops_recognized": 69,
                "stops_total": 69,
                "repeats_recognized": 14,
                "repeats_total": 14,
                "tasks_total": 17,
                "tasks_misread": 0,
            },
            "zh-stop totals",
        )
        return dict(checks=100, text_only=True)
    if name == "archive+voice":
        rows = data["checks"]
        exact((r["id"] for r in rows), PLAN["archive_and_speech"])
        require(
            data["passed"] == data["total"] == len(rows) and all(r["passed"] is True for r in rows), "archive or speech"
        )
        return dict(checks=len(rows), historical_failures=sum(r.get("recorded_failures", 0) for r in rows))
    rows = data["trials"]
    if name == "live":
        exact(
            ((r["scenario"], r["phase"], r["seed"]) for r in rows),
            itertools.product(
                ["interrupt", "redelivery", "lost_reply", "frame_burst", "cancel"], range(4), range(1, 4)
            ),
        )
        require(
            data["total"] == data["passed"] == 60 and data["synthetic"] is True and not data["failed_by_scenario"],
            "live totals",
        )
        require(all(r["passed"] is True and r["fault"] is None for r in rows), "live event")
        require(
            all((r["changes"], r["dropped_replies"]) == (2, 1) for r in rows if r["scenario"] == "lost_reply"),
            "duplicate",
        )
    elif name == "faults":
        exact((r["id"] for r in rows), PLAN["faults"])
        require(
            all(r["matched"] is True and [r["outcome"], r["effects"]] == PLAN["faults"][r["id"]] for r in rows),
            "faults",
        )
    elif name == "tasks":
        exact(
            (r["case_id"] for r in rows),
            (
                "-".join(x)
                for x in itertools.product(
                    "search scroll find replace undo select answer open-second".split(),
                    ["en", "zh"],
                    ["normal", "delayed", "lost"],
                )
            ),
        )
        require(
            data["attempts"] == 48
            and data["false_completions"] == 16
            and data["counts"] == {"passed": 32, "wrong_state": 16},
            "task totals",
        )
        for r in rows:
            lost = r["case_id"].endswith("-lost")
            require(
                r["claimed"] is True
                and r["false_completion"] is lost
                and r["status"] == ("wrong_state" if lost else "passed"),
                "false completion",
            )
        return dict(checks=48, planted_false_completions_detected=16)
    elif name in ("click+", "click-"):
        all_ids = {f"C{i:02d}" for i in range(1, 13)}
        exact((r["case_id"] for r in rows), all_ids)
        if name == "click-":
            require(
                {r["case_id"]: r["status"] for r in rows} == PLAN["negative_clicks"], "fixed-click error modes changed"
            )
        hits = {r["case_id"] for r in rows if r["status"] == "passed"}
        require(hits == (all_ids if name == "click+" else {"C01"}), "click oracle")
        return dict(checks=12, observed_hits=len(hits))
    else:
        raise ValueError("unknown check")
    return {"checks": len(rows)}


def pytest_worker(output):
    import pytest

    sys.path.insert(0, str(Path("src").resolve()))
    info = {"nodes": [], "events": [], "everyday": {}}

    class Probe:
        def pytest_collection_finish(self, session):
            info["nodes"] = [x.nodeid for x in session.items]

        def pytest_runtest_logreport(self, report):
            fail = report.outcome if not hasattr(report, "wasxfail") else "xfail/xpass"
            info["events"].append([report.nodeid, report.when, fail])

        def pytest_sessionfinish(self, session, exitstatus):
            for item in session.items:
                if item.nodeid.endswith("::test_first_try_score"):
                    info["everyday"] = dict(item.module.MEASURED)
            Path(output).write_text(json.dumps(info), encoding="utf-8")

    return pytest.main(
        ["-o", "addopts=", "-p", "no:cacheprovider", "-q", "--tb=short", *PLAN["selectors"]], plugins=[Probe()]
    )


def audit_tests(info, code):
    expected = PLAN["nodes"]
    require(len(expected) == 212, "unexpected engineering plan size")
    exact(info["nodes"], expected)
    failed, invalid = set(), set()
    counts = Counter((name, stage) for name, stage, _ in info["events"])
    for name, stage, state in info["events"]:
        require(name in expected and stage in ("setup", "call", "teardown"), "unknown report")
        if state == "failed" and stage == "call":
            failed.add(name)
        elif state != "passed":
            invalid.add(name)
    for name in expected:
        if any(counts[name, step] != 1 for step in ("setup", "call", "teardown")):
            invalid.add(name)
    wanted = [x.rsplit("[", 1)[1][:-1] for x in expected if "::test_everyday_request_first_try[" in x]
    require(len(wanted) == 11, "missing first-attempt coverage")
    exact(info["everyday"], wanted)
    wrong = [k for k, v in info["everyday"].items() if v is not True]
    verdict = (
        "INVALID"
        if invalid or code not in (0, 1) or (code == 1 and not failed)
        else ("FAIL" if failed or wrong else "PASS")
    )
    return dict(
        verdict=verdict,
        expected=len(expected),
        passed=len(expected) - len(failed | invalid),
        failed=sorted(failed),
        invalid=sorted(invalid),
        everyday_checked=len(wanted),
        everyday_wrong=wrong,
    )


def run():
    start = time.monotonic()
    result = dict(plan=PLAN["version"], actor="engineering", controls={})
    # Keep caches, operator credentials, host-specific pytest options and real desktops out of the subprocess.
    with tempfile.TemporaryDirectory(prefix="sd-smoke-") as tmp:
        base = Path(tmp).resolve()
        src = ROOT
        home = base / "home"
        home.mkdir()
        env = {
            k: os.environ[k]
            for k in ("PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "LANG", "LC_ALL")
            if k in os.environ
        }
        env.update(
            HOME=str(home),
            USERPROFILE=str(home),
            TEMP=str(base),
            TMP=str(base),
            TMPDIR=str(base),
            PYTHONDONTWRITEBYTECODE="1",
            PYTHONNOUSERSITE="1",
            PYTHONUTF8="1",
            PYTHONPATH=str(src / "src"),
        )

        def cmd(args, timeout=30):
            return subprocess.run(
                [sys.executable, "-B", *args],
                cwd=src,
                env=env,
                timeout=timeout,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

        for name, args, rc in [
            ("speech", ["bench_speech", "--compare-endpoints"], 0),
            ("archive+voice", ["bench_regressions", "--speech-controls", str(base / "speech.json")], 0),
            ("zh-stop", ["bench_zh_stop_phrases"], 0),
            ("live", ["bench_live_events"], 0),
            ("faults", ["bench_faults"], 0),
            ("tasks", ["bench_tasks"], 0),
            ("click+", ["bench_click"], 0),
            ("click-", ["bench_click", "--provider", "fake:fixed"], 1),
        ]:
            t = time.monotonic()
            try:
                proc = cmd(["scripts/" + args[0] + ".py", *args[1:]])
                require(proc.returncode == rc, "unexpected exit")
                data = read_json(proc.stdout)
                if name == "speech":
                    require(
                        data["controls"] is True
                        and data["voice_policy"] == "available"
                        and data["summary"]["trials"] == 15,
                        "voice source",
                    )
                    (base / "speech.json").write_bytes(proc.stdout)
                    continue
                item = dict(verdict="PASS", **check_control(name, data))
            except Exception as e:
                item = dict(verdict="INVALID", error=str(e) if isinstance(e, ValueError) else type(e).__name__)
            item["seconds"] = round(time.monotonic() - t, 3)
            result["controls"][name] = item
        try:
            dest = base / "tests.json"
            p = cmd([str(Path(__file__).resolve()), "--worker", str(dest)], timeout=150)
            if p.returncode:
                # Show the failing local tests, never print a copied environment or provider response.
                for line in p.stdout.decode("utf-8", "replace").splitlines():
                    if line.startswith(("FAILED ", "ERROR ")):
                        print(line.split(" - ")[0][:240], file=sys.stderr)
            result["tests"] = audit_tests(read_json(dest.read_bytes()), p.returncode)
        except Exception as e:
            result["tests"] = dict(verdict="INVALID", error=type(e).__name__)
    flags = [x["verdict"] for x in result["controls"].values()] + [result["tests"]["verdict"]]
    result.update(
        seconds=round(time.monotonic() - start, 3),
        verdict="INVALID" if "INVALID" in flags else ("FAIL" if "FAIL" in flags else "PASS"),
    )
    return result


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--worker":
        return pytest_worker(sys.argv[2])
    require(len(sys.argv) == 1, "unexpected engineering control argument")
    output = run()
    print(json.dumps(output, indent=2, ensure_ascii=True))
    return {"PASS": 0, "FAIL": 1, "INVALID": 2}[output["verdict"]]


if __name__ == "__main__":
    raise SystemExit(main())
