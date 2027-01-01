"""Time the 32x32 tile-grid change ratios used by the vision frame pipeline (offline).

`TileDiffDetector._change_ratio` and `_rgb_ratio` compare two client tile grids
on every frame-change check, post-click check and click-transition guard. The
reference functions below are the exact per-pixel Python loops from `main`; the
branch runs the same comparisons through Pillow's C image ops and must return
identical ratios. Run from a checkout with the Freefall environment:

    python scripts/bench_vision_tile_ratio.py [--runs 2000] [--json]
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
import time
from functools import partial

from freefall.stardive.vision import TileDiffDetector


def reference_change_ratio(detector: TileDiffDetector, before: bytes, after: bytes) -> float:
    changed = sum(abs(a - b) >= detector.pixel_threshold for a, b in zip(before, after))
    return changed / max(1, len(after))


def reference_rgb_ratio(detector: TileDiffDetector, ga: bytes, gb: bytes, *, interior_only: bool = False) -> float:
    thresh = max(8, detector.pixel_threshold)
    total = detector.grid_cols * detector.grid_rows
    changed = sum(
        max(abs(ga[i] - gb[i]), abs(ga[i + 1] - gb[i + 1]), abs(ga[i + 2] - gb[i + 2])) >= thresh
        for i in range(0, len(ga), 3)
        if not interior_only
        or (
            2 <= i // 3 % detector.grid_cols < detector.grid_cols - 2
            and 2 <= i // 3 // detector.grid_cols < detector.grid_rows - 2
        )
    )
    return changed / max(1, total)


def _edited(pixels: bytearray, indices: list[int], rng: random.Random, amount: int = 40) -> bytes:
    for i in indices:
        pixels[i] = (pixels[i] + rng.randint(8, amount)) % 256
    return bytes(pixels)


def build_cases() -> list[tuple[str, str, bytes, bytes, bool, int]]:
    """Return (name, kind, before, after, interior_only, pixel_threshold)."""
    rng = random.Random(23)
    luma = bytearray(rng.randrange(256) for _ in range(1024))
    rgb = bytearray(rng.randrange(256) for _ in range(3072))
    tile = [4 * 32 + 4]  # first column/row of one tile in the 32x32 luma grid
    many = [i for i in range(1024) if i % 3 == 0]
    interior_tile = [i for i in range(1024) if 2 <= i % 32 < 30 and 2 <= i // 32 < 30][:1]
    border = [i for i in range(1024) if i < 64 or i % 32 < 2 or i % 32 >= 30 or i // 32 >= 30]
    cases = [
        (
            "luma identical",
            "luma",
            bytes(luma),
            bytes(luma),
            False,
            12,
        ),
        (
            "luma 1 tile changed",
            "luma",
            bytes(luma),
            _edited(luma, tile, rng),
            False,
            12,
        ),
        (
            "luma 40% changed",
            "luma",
            bytes(luma),
            _edited(luma, many, rng),
            False,
            12,
        ),
        (
            "rgb identical",
            "rgb",
            bytes(rgb),
            bytes(rgb),
            False,
            12,
        ),
        (
            "rgb 1 interior pixel (interior_only)",
            "rgb",
            bytes(rgb),
            _edited(rgb, [i * 3 for i in interior_tile], rng),
            True,
            12,
        ),
        (
            "rgb border + 1 interior (interior_only)",
            "rgb",
            bytes(rgb),
            _edited(rgb, [i * 3 for i in border[:1] + interior_tile], rng, amount=180),
            True,
            12,
        ),
        (
            "rgb 30% changed",
            "rgb",
            bytes(rgb),
            _edited(rgb, [i * 3 + 1 for i in many], rng),
            False,
            12,
        ),
    ]
    return cases


def measure(fn, runs: int) -> float:
    samples = []
    for _ in range(5):
        started = time.perf_counter()
        for _ in range(runs):
            fn()
        samples.append((time.perf_counter() - started) / runs * 1_000_000.0)
    return statistics.median(samples)


def run(runs: int) -> dict:
    results = []
    for name, kind, before, after, interior, threshold in build_cases():
        detector = TileDiffDetector(pixel_threshold=threshold)
        if kind == "luma":
            old = partial(reference_change_ratio, detector, before, after)
            new = partial(detector._change_ratio, before, after)
        else:
            old = partial(reference_rgb_ratio, detector, before, after, interior_only=interior)
            new = partial(detector._rgb_ratio, before, after, interior_only=interior)
        expected, actual = old(), new()
        if expected != actual:
            raise AssertionError(f"{name}: reference={expected!r} branch={actual!r}")
        old_us, new_us = measure(old, runs), measure(new, runs)
        results.append(
            dict(
                case=name,
                reference=expected,
                ratio=old_us / new_us if new_us else 0.0,
                main_us=round(old_us, 2),
                branch_us=round(new_us, 2),
            )
        )
    return dict(cases=len(results), runs=runs, results=results)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=2000)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    data = run(max(1, args.runs))
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(f"{'case':42} {'main us':>9} {'branch us':>10} {'speedup':>8}")
        for row in data["results"]:
            print(f"{row['case']:42} {row['main_us']:9.2f} {row['branch_us']:10.2f} {row['ratio']:7.2f}x")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
