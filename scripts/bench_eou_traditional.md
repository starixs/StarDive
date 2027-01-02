# Traditional Chinese stop phrases and EOU semantic-closure tiers

Measure `freefall.audio.utterance.is_stop` and
`freefall.stardive.eou.evaluate_semantic_closure` / `is_abort_phrase` for
Traditional Chinese voice input. Run from a checkout with the Freefall
environment active:

```sh
python scripts/bench_eou_traditional.py
```

The script uses only pure in-memory strings: no audio, network, model, screen
or input device.

Default set: 24 Simplified/Traditional stop-phrase pairs, 13 hanging-connector
partials, 11 incomplete-command fragments, 5 stop closures, 6 question/command
closures and 8 guards. The JSON reports per-category counts and any failing
guards.

| checkout | trad stops | trad abort | hanging extend | fragment extend | stop fast-path | query/command complete | guards |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `origin/main` | 5 / 24 | 5 / 24 | 0 / 13 | 0 / 11 | 1 / 5 | 0 / 6 | 8 / 8 |
| branch | 24 / 24 | 24 / 24 | 13 / 13 | 11 / 11 | 5 / 5 | 6 / 6 | 8 / 8 |

On `main`, Traditional Chinese negated stop phrases (`別繼續了`, `別做了`,
`別弄了`, `別幹了`, `別點了`, `先別動`, `算了別點了`, `取消任務`, `停止當前任務`)
are not in `_STOP_WORDS`, so `is_stop` and `is_abort_phrase` return False and
the voice session does not stop. The endpoint controller also only knows
Simplified particles: `也許... 不過`, `然後`, `並且`, `最後`, `還有`, `不對`,
`換成`, `或者說`, `先別`, `順便`, `因為`, `那個`, `幫我把` return the 600 ms
default tier instead of the 900 ms `extend` tier, incomplete Traditional
commands (`幫我打開`, `點一下`, `發送給`, `刪除`) are committed early
like complete requests, and Traditional questions (`這是什麼`, `要選哪個`,
`怎麼弄`) lose the 300 ms fast path.

The branch adds Traditional equivalents to `_STOP_WORDS` and the `您` polite
lead-in in `audio/utterance.py`, and to `_STOP`, `_HANGING`, `_FRAGMENT`,
`_COMMAND` and `_QUERY` in `stardive/eou.py`. Simplified results and the six
guards (`請停止音樂`, `別繼續播放音樂`, `先別動滑鼠`, `別點傳送`, `這份文件`,
`我們來看看`) are unchanged; bare `複製`/`請幫我複製` follow `origin/main`'s
semantics for bare `复制` (600 ms default tier) instead of the old
`missing_object` extension.
