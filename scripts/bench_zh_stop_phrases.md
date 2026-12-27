# Chinese whole-utterance stop phrases

Measure how many spoken Chinese stop requests are recognized by the voice stack
as a whole-utterance stop, through `is_stop` and `is_abort_phrase` in
`freefall/audio/utterance.py` and `freefall/skydive/eou.py`, and how many full
tasks that merely contain a stop word are left to the planner. Run from a
checkout with the Freefall environment active:

```sh
python scripts/bench_zh_stop_phrases.py
```

This calls the real `is_stop`, `is_abort_phrase` and
`evaluate_semantic_closure` on text only. It opens no microphone or screen, uses
no network, model, key or input device, and always exits 0. The JSON lists every
phrase with its three booleans and a summary with two pairs of counts:

- `stops_recognized` / `stops_total`: 69 whole-utterance stop requests that
  must be `is_stop`, `is_abort_phrase` and an EOU stop fast path.
- `tasks_misread` / `tasks_total`: 16 full tasks that contain a stop word
  (`停止播放`, `先停一下音乐`, `取消订阅`, `别点保存`, `StarDive请不要停止`,
  ...) and must not be classified as a stop.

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
pattern, the expected summary is 69 of 69 stops recognized and 0 of 16 tasks
misread. On main before the fix, the same script reports 13 of 69 recognized
and 0 of 16 tasks misread: an idle utterance such as `请停下` or `别做了` is
not recognized as a stop, so a running task keeps going (or the turn is planned
as a new task) instead of stopping at once.

The cases are synthetic and verify whole-utterance classification only. They do
not estimate recognition accuracy on real speech transcripts.
