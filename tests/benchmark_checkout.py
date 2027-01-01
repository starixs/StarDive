"""Populate packaging fixtures with the same offline smoke inputs used by a clean checkout."""

import shutil
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def stage_benchmark_checkout(root: Path) -> None:
    # A script-only symlink mixes paths from two checkouts. Windows runners
    # may also disallow symlinks. Stage real, independently mutable copies.
    for relative in (
        "scripts/ci/benchmark_gate.py",
        "scripts/ci/benchmark/pin.json",
        "scripts/ci/benchmark/observations.json",
    ):
        dst = root / relative
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO / relative, dst)
    shutil.copytree(
        REPO / "src/freefall",
        root / "src/freefall",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )
