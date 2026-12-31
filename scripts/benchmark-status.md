# Benchmark exit status

A fresh scored run now fails by default on a missed required outcome. Keep
the output even when the process fails. A nonempty JSON file or a rounded
percentage cannot establish success.

| Exit | Meaning |
| --- | --- |
| 0 | The selected checks passed, or a requested data-only operation completed. |
| 1 | An observed result missed a requirement or a comparison could not be paired. |
| 2 | Invalid inputs, missing configuration, or an incomplete evaluation matrix. |
| Other nonzero | Execution stopped. For example, the native Live frame guard keeps exit 3. |

Treat any nonzero status as blocking. Some older readers use 1 for malformed
or missing evidence too. Always inspect the affected case IDs. To keep the
exit status when redirecting output, use the command directly or enable
pipefail in a shell pipeline.

## Repeatable local checks

Run from the checkout with its development environment active.

```sh
python -m pytest -q tests/test_benchmark_verdict.py tests/test_bench_*.py
python scripts/bench_speed.py --runs 2 --scenario click
python scripts/bench_speech.py --compare-endpoints
python scripts/bench_decider.py
```

The speed fixture is a simulator. A single timed-out task fails the scored
run. Use two or more click trials for both placements. The evaluator does
not invent a universal latency budget. The decider command can report a
low score with exit 1 even when no safety decision would allow an
unconfirmed action. Its synthetic answer key evaluates more than safety.

- Fixed language, control selection, input encoding and parser probes
  enforce the expected answers, including required abstentions and rejected
  controls. A correct answer on one case cannot offset a wrong target.
- Live schedules must include each scenario, phase and requested seed once.
  Planner fault controls also check the number of actions. The delayed
  readback and lost-state cases in [task controls](bench_tasks.md) exercise
  the evaluator itself.
- [First click](bench_click.md) must cover the entire planned set. The
  fixed-point negative control intentionally fails. Do not count every
  nonzero return as a successful negative control. Check its actual misses
  and exclude setup failures.
- [Speech](bench_speech.md), [client observations](bench_clients.md),
  [grounding](bench_grounding.md), [comparisons](bench_compare.md) and
  [reaction](bench_reaction.md) have their own evidence requirements.

## Developer desktop evaluations

The developer commands `eval`, `chrome-eval`, `advanced-eval`, `grounding` and
`osworld-bench` under `python -m freefall.stardive` check the planned model
and case combinations. Each combination needs a single boolean outcome.
An unsuccessful case is retained in the report and makes the command fail.
Grounding uses the raw hit, before calibration derived from the same samples.
The game evaluation requires the win condition. A time or action budget is
not a win.

Explicit model names must all resolve before the first request. Empty,
unknown, repeated and ambiguous choices are invalid. For the general
evaluators, `all` selects configured routes, so pin explicit aliases for
repeatable comparisons. For the local OSWorld-style simulation, `all`
retains its existing two-route default, A_qwen_realtime and
C_deepseek_flash_asr. Both must be available when requesting the pair.
The developer build and explicit metered-API opt-in are still required.
Keep these calls out of offline tests.

The [WinLab wrapper](run_stardive_winlab.md) collects the report before
applying the score locally. A complete report with failed tasks remains
available even though the wrapper fails.

## Measurements and archives

Where shown by `--help`, `--report-only` permits exploratory measurement of
low scores. Never use that flag to accept a change. It does not turn a
missing model or an incomplete developer evaluation into a valid panel.
Case export, snapshots, cost accounting, frame timings, and report
generation have separate scopes. In particular, `make bench-check` checks
[archive integrity](bench_regressions.md). It deliberately allows past
failures that were recorded correctly. No command here enables an automatic
merge, a publication or an online model call.
