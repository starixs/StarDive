# Traditional Chinese instant commands

Measure `freefall.instant.match` for Traditional Chinese voice input. The
instant grammar is the fast path checked before any model call; a phrase it
does not recognize falls through to the planner. Run from a checkout with the
Freefall environment active:

```sh
python scripts/bench_instant_zh_traditional.py
```

The script uses only pure in-memory strings: no audio, network, model, screen
or input device. The default set has 118 Simplified/Traditional command pairs
from the Mandarin command map, 12 Traditional polite prefixes × 9 commands
(108), 10 open-app requests, 29 Traditional-only phrasings (分頁/捲動/
重新整理), 15 guards and 3 Simplified regression checks.

| checkout | Traditional commands | Simplified commands | Traditional polite | Traditional open | Traditional synonyms | guards | Simplified guards |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `origin/main` | 22 / 118 | 118 / 118 | 0 / 108 | 0 / 10 | 0 / 29 | 15 / 15 | 3 / 3 |
| branch | 118 / 118 | 118 / 118 | 108 / 108 | 10 / 10 | 29 / 29 | 15 / 15 | 3 / 3 |

On `main`, the Mandarin instant map, polite-prefix regex, open verb regex,
task-word guard, explicit app suffix and known-app list are Simplified only, so
only the 22 phrases whose characters are identical in both scripts match
(`向下滑`, `放大`, `刷新`, `撤回`, `上滑`, …). Traditional dictation such as
`向下滾動`, `下一頁`, `重新整理`, `雙擊這裡`, `請幫我打開備忘錄` or
`打開系統設定應用程式` falls through to the model, losing the fast path and
paying a planner round trip for the same command.

The branch adds Traditional equivalents to the command map (including the
common zh-TW wording 捲動, 分頁 and 重新整理), the polite prefixes
(`請/請你/請您/麻煩/麻煩你/麻煩您/幫我/...`), open verbs
(`打開/開啟/啟動/切換到`), the task-word guard (`然後/並且/接著/...`, `裡/裏`),
the explicit-app suffixes (`應用程式/應用/軟體/客戶端/程式`) and the known-app
names (`計算機`, `備忘錄`, `系統設定`, `終端機`, `行事曆`, …). Simplified
results, browser/platform scope and the guards (long tasks, unknown bare app
names, anaphora, bare `請`/`麻煩`/`你`) are unchanged.
