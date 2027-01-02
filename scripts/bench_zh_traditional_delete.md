# Traditional Chinese uninstall and trash actions in local approval

Measure how many Traditional Chinese destructive controls and intents the local
approval policy in `freefall/server/action_approval.py` (`sensitive`,
`sensitive_control`, `sensitive_intent`, `needs_approval`) asks to confirm, and
how many routine Traditional Chinese labels stay silent. Run from a checkout
with the Freefall environment active:

```sh
python scripts/bench_zh_traditional_delete.py
```

This calls the real policy functions on synthetic text and element dicts only.
It opens no screen, uses no network, model, key or input device, and always
exits 0. The JSON lists every label, dialog and intent with its three checks
and a summary with four pairs of counts:

- `labels_caught` / `labels_total`: 8 Traditional Chinese destructive control
  labels (`卸載`, `卸載應用程式`, `移到廢紙簍`, `移至廢紙簍`, `移到回收筒`,
  `移至回收筒`, `移到資源回收筒`, `移至資源回收筒`) that must be `sensitive`,
  `sensitive_control` and need approval for a pixel click.
- `dialogs_caught` / `dialogs_total`: 4 generic `確定` buttons whose dialog
  describes a trash move in Traditional Chinese (`要將「舊版設計稿」移到廢紙簍嗎？`,
  `要將「資料」移至資源回收筒嗎？`, ...).
- `intents_caught` / `intents_total`: 4 Traditional Chinese task intents
  (`請幫我卸載這個應用程式`, `請把舊檔案移到廢紙簍`, ...) that must be
  `sensitive_intent` so a generic `確定` button still prompts.
- `safe_flagged` / `safe_total`: 9 routine Traditional Chinese labels
  (`安裝應用程式`, `載入`, `查看資源回收筒`, `打開回收筒`, `清除搜尋`,
  `清除篩選`, `清除過濾`, `清除快取`, `重設視圖`) that must stay silent.

| Check | main (52bb08f5) | branch |
| --- | --- | --- |
| Destructive labels caught | 0 / 8 | 8 / 8 |
| Trash dialogs caught | 0 / 4 | 4 / 4 |
| Destructive intents caught | 0 / 4 | 4 / 4 |
| Routine labels flagged | 0 / 9 | 0 / 9 |

On main, `_DELETE` lists `卸载` (simplified) but not `卸載` (traditional), even
though the macOS `LocalAXGuard` and Rust `ax_guard` keyword lists already carry
both. It also only accepts simplified trash destinations (`废纸篓|回收站`) after
`移到/移至/放入/移入`, so Traditional Chinese `廢紙簍`, `回收筒` and `資源回收筒`
labels and confirmation dialogs were treated as safe and clicked without a
confirmation prompt. The branch adds the traditional keywords to the Python
regex and to the Swift and Rust client guard lists, so both the server-side
confirmation policy and the client-side gate agree.
