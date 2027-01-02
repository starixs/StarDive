# Vision tile-grid change ratios: Pillow C operations instead of Python pixel loops

`TileDiffDetector._change_ratio` (32x32 luma grid) and `_rgb_ratio` (32x32 RGB
grid) are the zero-decode comparison helpers behind `TileDiffDetector.feed`,
`frame_change_ratio`, `post_click_change`, `click_in_transition` and
`wait_for_change`. On `main` both helpers walk every byte in a Python
generator/`sum` loop; on frames that carry client-computed tile grids this is
the remaining Python cost of a frame change check (the JPEG is never decoded).

The branch keeps the same inputs, thresholds and fallback cases, but hands the
pixel comparison to Pillow's C image operations:

- `_change_ratio` builds two 32x32 `L` images from the grid bytes, runs
  `ImageChops.difference`, and counts histogram bins at or above
  `pixel_threshold`.
- `_rgb_ratio` runs `ImageChops.difference` on the two 32x32 `RGB` images,
  takes the per-pixel maximum channel difference with `ImageChops.lighter`,
  marks it through a cached 256-entry threshold lookup table, and counts the
  marked pixels (cropped to the interior 28x28 region when `interior_only` is
  set).
- Non-grid inputs (wrong length, odd byte counts, non-integer or out-of-range
  thresholds, grids of at most 4x4 with `interior_only`) keep the previous
  pure-Python path, so every edge case keeps its old value.

The results are exact: the script compares the branch output with the
per-pixel reference functions from `main` on every case and exits nonzero on
any difference. No JPEG is opened or decoded; the existing zero-decode test in
`tests/test_metal_tile_diff_bridge.py` still forbids `PIL.Image.open` on this
path (its mock now also exposes `Image.frombytes`, which only wraps the
client-supplied 32x32 tile bytes).

Run from a checkout with the Freefall environment:

```sh
python scripts/bench_vision_tile_ratio.py
```

The script builds deterministic synthetic 32x32 tile grids (identical frames,
one changed tile, 30-40% changed, border-only and single-interior-pixel cases),
asserts that the branch and reference ratios are identical, and reports the
median of five batches of 2,000 calls in microseconds per call:

| case | main (us) | branch (us) | speedup |
| --- | ---: | ---: | ---: |
| luma identical | 22.24 | 5.45 | 4.08x |
| luma 1 tile changed | 22.29 | 5.80 | 3.85x |
| luma 40% changed | 24.37 | 5.86 | 4.16x |
| rgb identical | 115.78 | 15.26 | 7.59x |
| rgb 1 interior pixel (`interior_only`) | 130.65 | 16.28 | 8.03x |
| rgb border + 1 interior (`interior_only`) | 133.71 | 16.27 | 8.22x |
| rgb 30% changed | 119.88 | 15.81 | 7.58x |

The luma ratio is about 4x faster and the RGB ratio about 7.5-8x faster, with
larger absolute savings on the RGB helper. These are microbenchmarks of the
grid comparison itself; end-to-end frame intervals are dominated by capture,
JPEG encoding and model latency, which are unchanged. New regression coverage
lives in `tests/test_vision_tile_ratio_fastpath.py` and checks the exact
ratios across grid sizes, thresholds, interior mode, public
`frame_change_ratio` / `post_click_change` / `feed` behavior, and the
no-`Image.open` guarantee.
