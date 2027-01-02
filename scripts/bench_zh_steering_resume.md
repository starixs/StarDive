# Traditional Chinese steering, correction and checkpoint-resume routing

Measure `freefall.stardive.context` (`classify_utterance` and
`is_checkpoint_resume_phrase`) on Traditional and Simplified Chinese
utterances. Run from a checkout with the StarDive Python environment active:

```sh
python scripts/bench_zh_steering_resume.py
```

The script uses only in-memory strings: no audio, model, network, screen or
input device.

| checkout | steering (Trad) | steering (Simp) | short ack (Trad) | short ack (Simp) | correction (Trad) | correction (Simp) | resume (Trad) | resume (Simp) | new-task guards (Trad) | new-task guards (Simp) | no active goal stays new_goal |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `origin/main` | 7 / 34 | 34 / 34 | 1 / 9 | 9 / 9 | 5 / 10 | 10 / 10 | 0 / 12 | 11 / 12 | 8 / 8 | 8 / 8 | 2 / 2 |
| branch | 34 / 34 | 34 / 34 | 9 / 9 | 9 / 9 | 10 / 10 | 10 / 10 | 12 / 12 | 12 / 12 | 8 / 8 | 8 / 8 | 2 / 2 |

On `origin/main`, the Traditional deictic/constraint/ack phrases in
`_STEERING_ZH_DEICTIC`, `_STEERING_ZH_CONSTRAINT`, `_STEERING_SHORT_ACK`,
`_CORRECTION_ZH` and `_NEW_TASK_VERBS_ZH` are Simplified-only, so mid-task
Traditional utterances such as `繼續`, `點右邊那個`, `不對，幫我打開備忘錄` or
`選第二個` classify as `new_goal` and replace the active primary goal instead of
being recorded as steering/correction. `is_checkpoint_resume_phrase` likewise
rejects every Traditional resume phrase (`繼續`, `接著做`, `恢復剛才的任務`), so a
Traditional user cannot resume a paused checkpoint by voice.

The Simplified checkpoint pattern also missed a trailing `吧` after the verb
group (`继续做吧`, `继续执行吧`, `接着做吧`), which the branch accepts for both
scripts. The branch adds Traditional equivalents to all five classifiers and
the complement guard (`幫我打開/匯出/發郵件/整理/搜尋/寫...`) so a Traditional
continuation that actually starts a new task still classifies as `new_goal`.
Simplified results and the new-task guards are unchanged. The Traditional
new-task guard keeps report-export goals such as `匯出這個年度報表` and
`繼續匯出年度報表` classified as `new_goal` (the regex now accepts Traditional
`報`, so they are not pulled into steering by the deictic phrase). `origin/main`
passes the guard table trivially because none of these Traditional steering
phrases match there.
