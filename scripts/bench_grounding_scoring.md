# Grounding candidate scoring benchmark

Offline comparison of the AX candidate scoring pass in `src/freefall/live/resolve.py`
(`score_candidate` / `_score_candidate_prepared`) on synthetic 150-element tables.
No screen, model, network or real input is used.

The baseline column runs the scoring code from `main` (per-candidate text join,
`re.findall` tokenizer and repeated CJK checks inside the scoring loops). The
optimized column prepares the target words once per lookup, uses compiled
tokenizer patterns and lazily partitions candidate words into CJK/Latin lists.
Every candidate score is asserted to be bit-for-bit identical (`before == after`)
before timing.

Command:

```sh
.venv/bin/python scripts/bench_grounding_scoring.py --repeats 200
```

| Case | Query | Baseline (us) | Optimized (us) | Speedup |
| --- | --- | ---: | ---: | ---: |
| en_exact | `save 1` | 449.0 | 173.2 | 2.59x |
| en_fuzzy | `sav` | 352.7 | 146.8 | 2.40x |
| en_miss | `zebra` | 354.4 | 147.2 | 2.41x |
| en_two_words | `new tab` | 353.0 | 147.1 | 2.40x |
| zh_exact | `保存1` | 501.2 | 193.8 | 2.59x |
| zh_partial | `下` | 365.2 | 149.3 | 2.45x |
| zh_ordinal | `倒数第二个归档` | 441.2 | 161.6 | 2.73x |
| zh_miss | `完全不存在的事项` | 477.1 | 165.9 | 2.88x |

End-to-end `match_ax` on the same synthetic tables (median of six queries, main
worktree vs branch, 120 batches x 15 runs): **169.5 us -> 90.7 us (1.87x)**.
English exact/miss queries 300-302 us -> 152-155 us (~1.97x), Chinese queries
38 us -> 29 us (~1.32x); all decisions and scores are unchanged.

The script also prints current-branch `match_ax` timings and decisions
(`save` -> `Save` 1.0, `新建标签页` -> `新建标签页` 1.0, `zebra` -> `None`).
