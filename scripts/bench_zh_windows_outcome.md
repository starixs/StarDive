# Traditional Chinese activation boundaries on Windows

Measure Traditional Chinese parity in `freefall.server.windows_outcome`:
standalone foreground activation requests (`activation_goal`) and relative
target detection (`relative_target`). Run from a checkout with the Freefall
environment active:

```sh
python scripts/bench_zh_windows_outcome.py
```

This calls the real functions on in-memory task strings. It opens no screen,
uses no network, model, key or input device, and exits nonzero when any case
fails or the case list is empty. The JSON lists every case with its category,
expected and actual value, plus a summary with total, passed, failed and
per-category counts.

The default set has 55 cases in 4 categories:

- `activation_trad` (10): Traditional Chinese requests that only activate one
  app (`請只啟動系統自帶的畫圖，打開後立即結束，不要點擊或輸入。`,
  `將編輯器調到前台`, `請把「畫圖」切換到前台`, `只輸出 open 畫圖 一行` and
  related constraints). Each must return the literal app name.
- `guard_trad` (19): Traditional Chinese multi-step workflows, relative
  targets, negated requests and unknown clauses (`打開測試工具並輸入 abc`,
  `打開下載資料夾`, `打開第 4 條結果`, `打開右邊的卡片`, `打開倒數第二個結果`,
  `把畫圖調到前台後截圖` and others). Each must return `None` so the planner
  keeps the full workflow.
- `relative_trad` (12): `relative_target` must recognise Traditional Chinese
  ordinals and spatial words (`第三個影片`, `第 4 條結果`, `右邊的卡片`,
  `列表裡`, `倒數第二個結果`, `最後一項`) and must leave literal app names
  (`畫圖`, `記事本`, `計算機`) literal.
- `control` (14): Simplified Chinese and English activation/relative controls
  that must keep their existing behavior.

On main before the fix, 37 of 55 cases pass and 18 fail: `activation_trad`
0/10, `guard_trad` 19/19, `relative_trad` 4/12 and `control` 14/14. Traditional
Chinese requests return `None` or, for `把編輯器調到前台`, return the whole
`編輯器調到前台` as the app name because the Traditional suffix is not stripped;
Traditional positions such as `第三個影片` and `右邊的卡片` are not treated as
relative (so they can be sent as literal app names).

With the fix, all 55 cases pass: `activation_trad` 10/10, `guard_trad` 19/19,
`relative_trad` 12/12 and `control` 14/14. Simplified and English controls
pass unchanged in both runs.

The cases are synthetic strings that verify task-boundary classification only.
