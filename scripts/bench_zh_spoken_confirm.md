# Traditional Chinese spoken confirmations for pending actions

Measure whether Traditional Chinese spoken replies approve the pending action
shown in the confirmation summary, through `affirmative`, `declined` and
`agrees_with` in `freefall/live/spoken_decision.py`. Run from a checkout with
the Freefall environment active:

```sh
python scripts/bench_zh_spoken_confirm.py
```

This calls the real pure functions on text only. It opens no microphone or
screen, uses no network, model, key or input device, and always exits 0. The
JSON lists every phrase with its booleans and a summary with three pairs of
counts:

- `confirmations_allowed` / `confirmations_total`: 11 Traditional Chinese
  confirmations that answer the pending summary
  (`確定` / `確認` / `確認刪除` / `確定刪除` / `刪掉吧` / `刪除吧` /
  `確定，刪掉吧。` / `確認執行` / `確認支付` / `確定支付`) for delete, trash,
  uninstall and payment prompts.
- `wrong_summary_allowed` / `wrong_summary_total`: 6 phrases that must not
  approve the given summary (`確認刪除` for a payment prompt, `確認支付` for a
  delete prompt, a partial sentence `確定，先別刪`, a question `確定嗎？`,
  `我說的是確認刪除`, `我不要`).
- `declines_recognized` / `declines_total`: 6 Traditional Chinese refusals
  (`拒絕`, `不允許`, `別刪了`, `不要刪了`, `拒絕執行`, `別付了`).

| Check | main (52bb08f5) | branch |
| --- | --- | --- |
| Confirmations allowed | 0 / 11 | 11 / 11 |
| Wrong-summary approvals | 0 / 6 | 0 / 6 |
| Declines recognized | 0 / 6 | 6 / 6 |

On main, `_AFFIRM` and `_DENY` only list simplified Chinese forms (`确认`,
`确定`, `确认删除`, `删除吧`, `拒绝`, `不允许`, `别删了`, ...), and
`agrees_with` checks `"删" in phrase` and simplified summary words only. A
Traditional Chinese speaker therefore cannot approve a pending delete, trash,
uninstall or payment prompt by voice, and a spoken `拒絕` / `別刪了` is not
recognized as a refusal. The branch adds the Traditional Chinese forms to
`_AFFIRM`, `_DENY` and the summary check while keeping the existing guards:
a phrase about deleting never approves a payment prompt and vice versa, and
questions or partial sentences still do not approve anything.
