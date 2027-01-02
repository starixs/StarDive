"""Tile-grid change ratios keep the exact per-pixel results after moving the scan to Pillow."""

from __future__ import annotations

import random
from types import SimpleNamespace

import pytest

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


GRIDS = ((32, 32), (17, 11), (8, 8), (5, 4), (4, 4), (2, 3), (1, 1))
THRESHOLDS = (1, 8, 12, 37, 128, 255)


@pytest.mark.parametrize(("cols", "rows"), GRIDS)
@pytest.mark.parametrize("threshold", THRESHOLDS)
def test_change_ratio_matches_per_pixel_reference(cols: int, rows: int, threshold: int) -> None:
    rng = random.Random(cols * 1000 + rows * 10 + threshold)
    detector = TileDiffDetector(grid_cols=cols, grid_rows=rows, pixel_threshold=threshold)
    total = cols * rows
    for trial in range(6):
        base = bytearray(rng.randrange(256) for _ in range(total))
        if trial == 0:
            other = bytes(base)
        elif trial == 1:
            other = bytes(rng.randrange(256) for _ in range(total))
        else:
            edited = bytearray(base)
            for _ in range(rng.randint(1, 4)):
                edited[rng.randrange(total)] = rng.randrange(256)
            other = bytes(edited)
        before = bytes(base)
        assert detector._change_ratio(before, other) == reference_change_ratio(detector, before, other)


@pytest.mark.parametrize(("cols", "rows"), GRIDS)
@pytest.mark.parametrize("threshold", THRESHOLDS)
def test_rgb_ratio_matches_per_pixel_reference(cols: int, rows: int, threshold: int) -> None:
    rng = random.Random(cols * 2000 + rows * 20 + threshold)
    detector = TileDiffDetector(grid_cols=cols, grid_rows=rows, pixel_threshold=threshold)
    total = cols * rows
    for trial in range(4):
        base = bytearray(rng.randrange(256) for _ in range(total * 3))
        if trial == 0:
            other = bytes(base)
        elif trial == 1:
            other = bytes(rng.randrange(256) for _ in range(total * 3))
        else:
            edited = bytearray(base)
            for _ in range(rng.randint(1, 5)):
                edited[rng.randrange(total * 3)] = rng.randrange(256)
            other = bytes(edited)
        before = bytes(base)
        assert detector._rgb_ratio(before, other) == reference_rgb_ratio(detector, before, other)
        assert detector._rgb_ratio(before, other, interior_only=True) == reference_rgb_ratio(
            detector, before, other, interior_only=True
        )


def test_tile_ratio_fast_path_never_decodes_jpeg(monkeypatch) -> None:
    def forbid_open(*_args, **_kwargs):
        raise AssertionError("tile-grid ratios must not decode JPEGs through PIL.Image.open")

    monkeypatch.setattr("freefall.stardive.vision.Image.open", forbid_open)
    detector = TileDiffDetector()
    first = bytes([10] * 1024)
    second = bytes([10] * 1024)
    assert detector._change_ratio(first, second) == 0.0
    assert detector._rgb_ratio(first * 3, second * 3) == 0.0


def test_small_grid_interior_ratio_is_zero() -> None:
    detector = TileDiffDetector(grid_cols=4, grid_rows=4)
    before = bytes(range(48))
    after = bytes(reversed(range(48)))
    assert detector._rgb_ratio(before, after, interior_only=True) == 0.0


def test_non_grid_inputs_keep_the_original_fallbacks() -> None:
    detector = TileDiffDetector()
    rng = random.Random(9)
    before = bytes(rng.randrange(256) for _ in range(50))
    after = bytes(rng.randrange(256) for _ in range(40))
    assert detector._change_ratio(before, after) == reference_change_ratio(detector, before, after)
    assert detector._change_ratio(b"", b"") == 0.0
    assert detector._rgb_ratio(b"\x00" * 30, b"\x01" * 30) == reference_rgb_ratio(detector, b"\x00" * 30, b"\x01" * 30)
    float_detector = TileDiffDetector(pixel_threshold=12.5)
    grid = bytes(rng.randrange(256) for _ in range(1024))
    other = bytes(rng.randrange(256) for _ in range(1024))
    assert float_detector._change_ratio(grid, other) == reference_change_ratio(float_detector, grid, other)
    assert float_detector._rgb_ratio(grid * 3, other * 3) == reference_rgb_ratio(float_detector, grid * 3, other * 3)
    for threshold in (0, -1, 256):
        odd = TileDiffDetector(pixel_threshold=threshold)
        assert odd._change_ratio(grid, other) == reference_change_ratio(odd, grid, other)
        assert odd._rgb_ratio(grid * 3, other * 3) == reference_rgb_ratio(odd, grid * 3, other * 3)


def test_frame_change_ratio_and_post_click_stay_exact() -> None:
    rng = random.Random(11)
    first = bytes(rng.randrange(256) for _ in range(3072))
    second = bytearray(first)
    # Change one interior pixel by exactly the detector's threshold and the border by more.
    target = (10 * 32 + 10) * 3
    second[target : target + 3] = bytes((first[target] ^ 0x20, first[target + 1], first[target + 2]))
    border = (0 * 32 + 5) * 3
    second[border : border + 3] = (
        bytes((0, 0, 0)) if first[border : border + 3] != b"\x00\x00\x00" else bytes((255, 255, 255))
    )
    second = bytes(second)
    before = SimpleNamespace(seq=0, meta={"tile_grid_rgb": first})
    after = SimpleNamespace(seq=1, meta={"tile_grid_rgb": second})
    detector = TileDiffDetector()
    assert detector.frame_change_ratio(before, after) == reference_rgb_ratio(detector, first, second)
    assert detector.frame_change_ratio(before, after, interior_only=True) == reference_rgb_ratio(
        detector, first, second, interior_only=True
    )
    assert detector.post_click_change(before, after) == (
        False,
        detector._rgb_ratio(first, second, interior_only=True) >= 0.5 / 1024,
    )


def test_feed_uses_the_same_settle_decisions() -> None:
    detector = TileDiffDetector()
    first = bytes([40] * 1024)
    assert detector.feed(SimpleNamespace(meta={"tile_grid_luma": first}), 0.0) == (True, 1.0, False)
    assert detector.feed(SimpleNamespace(meta={"tile_grid_luma": first}), 0.1) == (False, 0.0, False)
    changed = bytearray(first)
    changed[:32] = bytes([90] * 32)
    assert detector.feed(SimpleNamespace(meta={"tile_grid_luma": bytes(changed)}), 0.2) == (True, 32 / 1024, False)
