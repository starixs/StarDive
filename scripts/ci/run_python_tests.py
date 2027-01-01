#!/usr/bin/env python3
"""Run the Python test suite across parallel file shards using stdlib only.

Each shard runs in its own pytest subprocess with an isolated ``--basetemp`` and
(for instrumented shards) its own ``COVERAGE_FILE``. A mandatory latency test
runs before the instrumented suite, which covers the same write workload.
Shards are balanced by
test file size (LPT greedy bin-packing) so wall-clock time scales down cleanly
on multi-core CI runners without introducing third-party test-runner plugins.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
NO_TESTS_COLLECTED = 5  # pytest.ExitCode.NO_TESTS_COLLECTED


def discover_test_files(tests_dir: Path) -> list[Path]:
    """Match pytest's default test-file discovery (`test_*.py` and `*_test.py`)."""
    files = [
        p
        for p in tests_dir.rglob("*.py")
        if p.is_file() and (p.name.startswith("test_") or p.name.endswith("_test.py"))
    ]
    return sorted(files, key=lambda p: p.as_posix())


def partition_files(files: list[Path], workers: int) -> list[list[Path]]:
    """Assign files to up to ``workers`` shards via LPT greedy bin-packing."""
    count = max(1, min(workers, len(files))) if files else 0
    if count == 0:
        return []
    sized = sorted(
        ((p.stat().st_size if p.exists() else 0, p.as_posix(), p) for p in files),
        key=lambda item: (-item[0], item[1]),
    )
    loads = [0] * count
    buckets: list[list[Path]] = [[] for _ in range(count)]
    for size, _, path in sized:
        idx = min(range(count), key=lambda i: (loads[i], len(buckets[i]), i))
        buckets[idx].append(path)
        loads[idx] += size + 1024  # small per-file import overhead floor
    return [sorted(b, key=lambda p: p.as_posix()) for b in buckets if b]


def default_workers() -> int:
    raw = os.environ.get("CI_PYTHON_WORKERS", "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    cpus = os.cpu_count() or 2
    return max(1, min(4, cpus))


def _run_shard(
    idx: int,
    files: list[Path],
    *,
    python: str,
    basetemp_root: Path,
    coverage_dir: Path | None,
) -> tuple[int, float, subprocess.CompletedProcess[str]]:
    basetemp = basetemp_root / f"shard-{idx}"
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    rel_files = [str(p.relative_to(ROOT)) for p in files]
    if coverage_dir is not None:
        env["COVERAGE_FILE"] = str(coverage_dir / f".coverage.shard{idx}")
        cmd = [
            python,
            "-m",
            "coverage",
            "run",
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "--basetemp",
            str(basetemp),
            *rel_files,
        ]
    else:
        cmd = [
            python,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "--basetemp",
            str(basetemp),
            *rel_files,
        ]
    if files == [ROOT / "tests" / "test_lane_c_write_latency.py"]:
        # Capture the one successful measurement too. Only the numeric
        # diagnostic below may enter the log from passing test output.
        cmd.insert(-1, "-rP")
    t0 = time.monotonic()
    proc = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, encoding="utf-8", errors="replace")
    elapsed = time.monotonic() - t0
    return idx, elapsed, proc


def _latency_line(stdout: str) -> str:
    result = re.search(
        r"^writes=[0-9]+ callbacks=[0-9]+ max_enqueue_frame=[0-9]+ "
        r"peak=(?:producer|before_write|after_write) #[0-9]+ wall_ms=[0-9]+[.][0-9]+ "
        r"loop_cpu_ms=[0-9]+[.][0-9]+ enqueue_ms=[0-9]+[.][0-9]+ "
        r"poll_ms=(?:na|[0-9]+[.][0-9]+) polls=[0-9]+ zero_timeout=[0-9]+ gc_starts=[0-9]+$",
        stdout,
        re.MULTILINE,
    )
    return result[0] if result else ""


def _summary(stdout: str) -> str:
    # Pytest writes counts to stdout. Ignore blank lines and trailing color resets.
    for line in reversed(stdout.splitlines()):
        text = re.sub(r"\x1b\[[0-9;]*m", "", line).strip()
        if text:
            return f" — {text}"
    return ""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--workers", type=int, default=default_workers())
    ap.add_argument("--coverage", action="store_true")
    ap.add_argument("--fail-under", type=float, default=0.0)
    ap.add_argument(
        "--tests-dir", type=Path, default=ROOT / "tests", help="Test directory within the checkout (default: tests)"
    )
    ap.add_argument("--basetemp", type=Path, default=ROOT / ".scratch" / "pytest-tmp")
    ap.add_argument("--coverage-dir", type=Path, default=ROOT / ".scratch" / "coverage")
    args = ap.parse_args(argv)

    args.basetemp = args.basetemp.resolve()
    args.coverage_dir = args.coverage_dir.resolve()
    tests_dir = args.tests_dir.resolve()
    if not tests_dir.is_relative_to(ROOT):
        ap.error("--tests-dir must be inside the checkout")
    files = discover_test_files(tests_dir)
    if not files:
        print(f"error: no test files found under {args.tests_dir}", file=sys.stderr)
        return NO_TESTS_COLLECTED

    # Wall time includes the tracer and competing shards. Run the 2 ms
    # gate once before both. The ordinary integrity test exercises the
    # identical 25-frame workload with line coverage enabled.
    timing = ROOT / "tests" / "test_lane_c_write_latency.py"
    # CPU contention can distort growth comparisons, expire the simulated
    # desktop between observations, or delay a scheduled repaint. Keep the
    # real deadlines and normal coverage, but run these files serially.
    observations = [
        ROOT / "tests" / "test_gate_backtracking.py",
        ROOT / "tests" / "test_configurable_token_limit.py",
        ROOT / "tests" / "test_realtime_inspect_roi.py",
        ROOT / "tests" / "test_fastbrain_post_wait_and_roi.py",
    ]
    observed = [p for p in observations if p in files]
    isolated = [[timing]] if timing in files else []
    if observed:
        isolated.append(observed)
    parallel = partition_files([p for p in files if p != timing and p not in observed], args.workers)
    shards = isolated + parallel
    args.basetemp.mkdir(parents=True, exist_ok=True)
    cov_dir: Path | None = None
    if args.coverage:
        cov_dir = args.coverage_dir
        cov_dir.mkdir(parents=True, exist_ok=True)
        for stale in cov_dir.glob(".coverage*"):
            if stale.is_file():
                stale.unlink()

    print(
        f"run_python_tests: {len(files)} test file(s) across {len(shards)} shard(s)"
        + (" (with coverage)" if args.coverage else ""),
        flush=True,
    )
    t0 = time.monotonic()
    failed: list[tuple[int, int, str]] = []
    empty = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(parallel))) as pool:
        futures = []
        for idx, shard in enumerate(shards, start=1):
            no_trace = shard == [timing]
            if no_trace:
                print("  [latency] isolated, without line tracing, 2 ms maximum", flush=True)
            elif shard == observed:
                print(f"  [timing] {len(shard)} file(s) before parallel workers", flush=True)
            future = pool.submit(
                _run_shard,
                idx,
                shard,
                python=sys.executable,
                basetemp_root=args.basetemp,
                coverage_dir=None if no_trace else cov_dir,
            )
            futures.append(future)
            if idx <= len(isolated):
                future.result()
        for fut in concurrent.futures.as_completed(futures):
            idx, elapsed, proc = fut.result()
            code = proc.returncode
            # A selector such as -k can match just one shard. Judge an empty selection across the suite.
            if code == NO_TESTS_COLLECTED:
                empty += 1
                status = "EMPTY"
            elif code:
                out = proc.stdout
                if proc.stderr:
                    out = f"{out}\n{proc.stderr}" if out else proc.stderr
                failed.append((idx, code, out))
                status = f"FAIL (exit {code})"
            else:
                status = "PASS"
            print(f"  [shard {idx}/{len(shards)}] {status} in {elapsed:.1f}s{_summary(proc.stdout)}", flush=True)
            if code == 0 and shards[idx - 1] == [timing] and (sample := _latency_line(proc.stdout)):
                print(f"  [latency] {sample}", flush=True)
            if code in (0, NO_TESTS_COLLECTED) and proc.stderr.strip():
                # Keep the same last stderr line visible without exposing earlier diagnostics.
                lines = proc.stderr.rstrip().splitlines()
                label = f"  [shard {idx}/{len(shards)}] stderr ({len(lines)} line(s))"
                print(f"{label} — {lines[-1].strip()}", file=sys.stderr, flush=True)

    wall = time.monotonic() - t0
    if failed:
        for idx, code, out in sorted(failed):
            print(f"\n=== SHARD {idx} FAILED (exit {code}) ===", file=sys.stderr)
            print(out, file=sys.stderr)
        print(f"run_python_tests: {len(failed)}/{len(shards)} shard(s) failed in {wall:.1f}s", file=sys.stderr)
        return 1

    if empty == len(shards):
        print("error: pytest collected no tests across all shards", file=sys.stderr)
        return NO_TESTS_COLLECTED
    passed = f"{len(shards) - empty}/{len(shards)}" if empty else f"all {len(shards)}"
    print(f"run_python_tests: {passed} shard(s) passed in {wall:.1f}s", flush=True)

    if cov_dir is not None:
        shard_files = sorted(str(p) for p in cov_dir.glob(".coverage.shard*"))
        if not shard_files:
            print("error: no shard coverage files generated", file=sys.stderr)
            return 1
        combined = cov_dir / ".coverage"
        env = dict(os.environ, COVERAGE_FILE=str(combined))
        if len(shard_files) == 1:
            shutil.move(shard_files[0], combined)
        else:
            comb = subprocess.run(
                [sys.executable, "-m", "coverage", "combine", *shard_files],
                cwd=ROOT,
                env=env,
            )
            if comb.returncode != 0:
                return comb.returncode
        print(f"line coverage (%), floor {args.fail_under}:", flush=True)
        rep = subprocess.run(
            [
                sys.executable,
                "-m",
                "coverage",
                "report",
                "--format=total",
                f"--fail-under={args.fail_under}",
            ],
            cwd=ROOT,
            env=env,
        )
        return rep.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
