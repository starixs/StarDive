# StreamGuard reply assembly benchmark

Offline comparison of `StreamGuard.feed` in `src/freefall/brain/stream_guard.py`
for replies delivered in many small chunks. No network, provider, model, screen
or input is used.

The baseline column runs the implementation from `main`, which re-concatenates
the attempt text with `+=` and compares prefixes of the whole reply with slices
on every chunk (`O(chunks * reply length)`). The current implementation keeps
the attempt text and the emitted text as piece lists with cumulative end offsets,
and checks only the newly appended range against the emitted text, so each chunk
costs `O(chunk length)` apart from tiny bookkeeping. Every case asserts that the
returned output, `text`, `repeats`, `reordered`, `restarts`, `diverged` and
`missing` are identical between both implementations before timing.

Command:

```sh
.venv/bin/python scripts/bench_stream_guard.py --repeats 11
```

Each reply is the repeated line `click 100 200\ntype "hello"\ndone "ok"\n`
truncated to the listed size. `plain` yields `str` chunks, `delta` yields
`providers.base.Delta` at increasing offsets, and `restart` feeds the whole reply
once and then times only the retry replay (`attempt=1` from offset 0 in 5-char
deltas), which emits nothing.

| Case | Bytes | Chunk | Baseline (ms) | Current (ms) | Speedup |
| --- | ---: | ---: | ---: | ---: | ---: |
| plain_2k_c1 | 2000 | 1 | 0.360 | 0.253 | 1.4x |
| plain_2k_c4 | 2000 | 4 | 0.102 | 0.070 | 1.5x |
| plain_8k_c4 | 8000 | 4 | 0.593 | 0.273 | 2.2x |
| plain_64k_c1 | 64000 | 1 | 98.201 | 8.100 | 12.1x |
| plain_64k_c4 | 64000 | 4 | 24.885 | 2.153 | 11.6x |
| plain_64k_c16 | 64000 | 16 | 6.223 | 0.577 | 10.8x |
| delta_2k_c4 | 2000 | 4 | 0.236 | 0.177 | 1.3x |
| delta_8k_c4 | 8000 | 4 | 1.137 | 0.693 | 1.6x |
| delta_64k_c4 | 64000 | 4 | 29.367 | 5.594 | 5.2x |
| delta_64k_c16 | 64000 | 16 | 7.288 | 1.365 | 5.3x |
| restart_8k_c5 | 8000 | 5 | 1.112 | 1.044 | 1.1x |
| restart_64k_c5 | 64000 | 5 | 24.848 | 9.683 | 2.6x |

Short planner replies (a few hundred bytes to a couple of kilobytes) are already
cheap; the gain grows with reply length and chunk count, up to 12x for a 64 KB
reply streamed one character at a time. All cases produce identical output and
counters, and `tests/test_stream_guard_linear.py` plus
`tests/test_stream_repeats.py` cover the replay, gap, restart and divergence
paths. These timings are synthetic and measure only guard assembly, not parsing,
model latency or transport.
