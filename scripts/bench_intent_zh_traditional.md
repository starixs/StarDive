# Traditional Chinese read-only, history and observer routing

Measure `freefall.stardive.intent` (`is_readonly_intent`, `references_history`,
`references_previous_answer`) and `BargeInArbiter.decide` for synchronized
Simplified/Traditional Chinese inputs. Run from a checkout with the Freefall
environment active:

```sh
python scripts/bench_intent_zh_traditional.py
```

The script uses only pure in-memory strings and synthetic arbitration inputs:
no audio, network, model, screen or input device.

Default set: 34 read-only request pairs, 22 write-request guard pairs, 4 history
pairs, 6 previous-answer follow-up pairs and 11 busy-turn observer pairs, each
given in Simplified and Traditional Chinese. The JSON reports per-language
counts and any failing pair.

| checkout | simp read-only | trad read-only | simp write guards | trad write guards | simp history | trad history | simp follow-up | trad follow-up | simp observer | trad observer |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `origin/main` | 34 / 34 | 4 / 34 | 22 / 22 | 22 / 22 | 4 / 4 | 1 / 4 | 6 / 6 | 0 / 6 | 11 / 11 | 1 / 11 |
| branch | 34 / 34 | 34 / 34 | 22 / 22 | 22 / 22 | 4 / 4 | 4 / 4 | 6 / 6 | 6 / 6 | 11 / 11 | 11 / 11 |

On `main` every Traditional phrase misses the Simplified-only verbs, nouns and
connectors in `intent.py`: `只看不動，幫我看下這段日誌`, `不要點確定，先解釋一下這個彈窗`,
`這個按鈕在哪裡？`, `幫我圈出來`, `怎麼匯出成 PDF` and `先向我確認再繼續` all return
`is_readonly_intent(...) == False`. The same happens for history references
(`剛才我讓你做的任務`, `歷史任務`, `上次你打開過那個設定視窗`) and previous-answer
follow-ups (`再詳細說明一點`, `換個說法`, `為什麼呢`). As a result, during a busy
turn `BargeInArbiter` does not route traditional observer phrases to the
`absorb/observer` branch: `怎麼點擊儲存`, `怎麼打開設定`, `這個按鈕在哪裡？` and
`幫我翻譯一下這段英文` are treated as new goals or steering changes, and how-to
questions such as `怎麼點擊儲存` are misread as restrictions that cancel the
in-flight step (because `_restricts_action` only exempted Simplified `怎么` / `如何`).

The branch adds Traditional equivalents to the existing intent patterns (verbs,
UI nouns, negated/how-to stripping, consent-waiting, observations, read-only
scene questions, history references, previous-answer follow-ups) and lets
`_restricts_action` recognize the Traditional `怎麼` how-to prefix. Traditional
write requests such as `幫我點選傳送`, `把譯文發給張三`, `請在草稿裡輸入法國`,
`不要點傳送，先儲存草稿` and `傳送人員名單給同事` remain non-read-only (22 / 22 guards,
unchanged Simplified results). Busy-turn how-to questions such as `怎么选第一个选项？`,
`这个日期怎么填入？`, `如何填入日期？`, `怎麼寫入日期？` and `怎麼選第一個選項？`
stay observers, and write requests such as `先總結一下當前頁面，再寫入筆記` remain
actionable (the character classes use `入`/`到`, not `人`, and the short `选`/`選`
question form is covered again).
