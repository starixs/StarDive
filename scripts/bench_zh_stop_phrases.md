# Chinese whole-utterance stop phrases

Measure how many spoken Chinese stop requests are recognized by the voice stack
as a whole-utterance stop, through `is_stop` and `is_abort_phrase` in
`freefall/audio/utterance.py` and `freefall/stardive/eou.py`, and how many full
tasks that merely contain a stop word are left to the planner. Run from a
checkout with the Freefall environment active:

```sh
python scripts/bench_zh_stop_phrases.py
```

This calls the real `is_stop`, `is_abort_phrase` and
`evaluate_semantic_closure` on text only. It opens no microphone or screen, uses
no network, model, key or input device, and always exits 0. The JSON lists every
phrase with its three booleans and a summary with three pairs of counts:

- `stops_recognized` / `stops_total`: 69 whole-utterance stop requests that
  must be `is_stop`, `is_abort_phrase` and an EOU stop fast path.
- `tasks_misread` / `tasks_total`: 17 full tasks that contain a stop word
  (`停止播放`, `先停一下音乐`, `取消订阅`, `别点保存`, `StarDive请不要停止`,
  `你不做了？`, ...) and must not be classified as a stop.
- `repeats_recognized` / `repeats_total`: 14 repeated stops with or without a
  pause and with or without a lead-in (`请停止，请停止！`, `先别动先别动`,
  `麻烦，停下`, `请停，请停`, ...). The whole phrase is checked before each
  lead-in is removed, so every existing stop word still survives every repeat
  form (the 28 Chinese stop words from main in six repeat forms: 168/168), while
  fourfold repeats such as `停停 停停` still stay out.

The 13 existing guard phrases pass on main. The other 56 are common Chinese
stop forms that main misses:

- a polite, urgent or soft lead-in joined to a stop word (`请停下`, `请你停下`,
  `快停手`, `先停下`, `麻烦停一下`, `帮我停一下`);
- a stop word with a task object or particle (`停下吧`, `停掉`, `停止任务`,
  `停下任务`, `停止当前任务`, `停止操作`);
- cancelling the operation rather than a subscription or an order (`取消掉`,
  `取消一下`, `取消操作`, `取消任务`);
- negated continuing actions said on their own (`别继续了`, `不要继续了`,
  `别做了`, `不要做了`, `不做了`, `别弄了`, `别点了`, `算了别点了`,
  `不要了`, `先不要了`);
- multi-part forms covered by the EOU abort pattern (`停一下别弄了`,
  `请别再点了`, `麻烦别点了`, `别再操作了算了`).

With the lead-in stripping, the added stop words and the extended EOU abort
pattern, the expected summary is 69 of 69 stops recognized, 0 of 17 tasks
misread and 14 of 14 repeated stops recognized. On main before the fix, the
same script reports 13 of 69 stops, 0 of 17 tasks and 9 of 14 repeats: an idle
utterance such as `请停下` or `别做了` is not recognized as a stop, so a running
task keeps going (or the turn is planned as a new task) instead of stopping at
once.

A leading 你 is not a lead-in: `你不做了？` is a question and stays a task.
The immediate stop fast path still acts on the first partial that is a stop
word, so a probe that hears only `请停下` aborts before `音乐` arrives; this is
the same ambiguity as `请停止` against `请停止播放` and is covered by
`test_leadin_stop_partial_commits_before_resumed_speech`.

The cases are synthetic and verify whole-utterance classification only. They do
not estimate recognition accuracy on real speech transcripts.

## Repeated requests with missing pauses

Run the optional matrix with the same environment as the default benchmark.

```sh
python scripts/bench_zh_stop_phrases.py --repeat-matrix
```

For each of the 69 phrases, each gap between copies can be a comma or
nothing. Two copies give two variants and three copies give four. This
covers both `快停，快停！` and `快停快停！`. The checks also cover four copies
and five continuations such as `快停快停音乐`.

Each group reports its total, the number of matching cases and the full
rows for any disagreements. A match requires all three classifiers to
agree with the expected outcome.

| Group | Expected | With the classifier at 4fb14a0f | With this change |
| --- | --- | ---: | ---: |
| Two or three copies | Stop | 346 / 414 | 414 / 414 |
| Four copies | Do not stop | 552 / 552 | 552 / 552 |
| A longer request | Do not stop | 2,070 / 2,070 | 2,070 / 2,070 |

These counts use complete synthetic transcripts. A partial transcript
ending at `快停快停` can already stop a task before the next word arrives.
The default command and its JSON output are unchanged.
