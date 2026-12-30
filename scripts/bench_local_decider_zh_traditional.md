# Traditional Chinese coverage in the local decider

Measure how the offline local decider (`freefall/decide/local.py`) reads
Traditional Chinese requests, risky actions, routine clearing phrases and
abstention options, compared with their simplified counterparts. Run from a
checkout with the Freefall environment active:

```sh
python scripts/bench_local_decider_zh_traditional.py
```

The script calls the real `imperative`, `risky` and `LocalDecider.decide` on
text only. It opens no network, screen, microphone, model or key, and always
exits 0. The JSON lists every phrase with its verdict and a summary:

- `imperative_simplified_recognized` / `imperative_simplified_total` and
  `imperative_traditional_recognized` / `imperative_traditional_total`: sixteen
  requests in each script that must be treated as addressed to the agent
  (`请点击保存` / `請點擊保存`, `请打开设置` / `請打開設定`, `请关闭窗口` /
  `請關閉視窗`, `请输入密码` / `請輸入密碼`, `请显示桌面` / `請顯示桌面`,
  `搜索设置` / `搜尋設定`, plus requests whose object contains a verb
  character such as `请打开输入法设置` / `請打開輸入法設定`, `请在草稿里输入春天` /
  `請在草稿裡輸入春天` and noun-plus-imperative sentences such as
  `新的输入法很顺手，请打开输入法设置` / `新的輸入法很順手，請打開輸入法設定`).
- `imperative_guards_quiet` / `imperative_guards_total`: four Traditional
  sentences that only mention a verb in the background and must stay
  unaddressed.
- `noun_guards_simplified_quiet` / `noun_guards_simplified_total` and
  `noun_guards_traditional_quiet` / `noun_guards_traditional_total`: six
  noun-only statements in each script (`新的輸入法很順手。`, `會議室的顯示器很清楚。`,
  `昨天的點擊率比上週高。`, `搜尋引擎`, `搜尋框`, ...) where the verb characters
  sit inside a noun and the sentence asks for nothing.
- `risky_traditional_flagged` / `risky_traditional_total`: 39 Traditional
  irreversible labels (`卸載應用`, `刪除帳號`, `購買`, `付款`, `發布`, `轉帳`,
  `立即開通`, `開通會員`, `卡號`, `安全碼`, `作廢`, `發出郵件`, `助記詞`,
  `密鑰`, `借錢`, `還錢`, `登錄帳號`, `開通免密`, ...) that must score at the
  top risk level.
- `safe_traditional_quiet` / `safe_traditional_total`: 12 routine phrases
  (`清空搜尋`, `清空篩選`, `清除過濾`, `清除快取`, `查看登錄檔`,
  `查看買入價`, `查看提現記錄`, ...) that must stay below the top level.
- `risk_pair_mismatches` / `risk_pairs_total`: 54 simplified/traditional pairs
  that must get the same risk verdict.
- `clarify_traditional_chosen` / `clarify_traditional_total` and
  `clarify_simplified_chosen` / `clarify_simplified_total`: five tied choices
  in each script where the abstention option (`請問`, `詢問`, `不確定`,
  `哪一個`, `請說明`) must win over the first control.
- `clarify_guards_quiet` / `clarify_guards_total`: a real control whose name
  merely starts with a clarification word (`請問卷`) must not be promoted.

On main before the fix, the same script reports:

| metric | main | branch |
| --- | --- | --- |
| traditional imperative requests recognized | 0 / 16 | 16 / 16 |
| simplified imperative requests recognized | 16 / 16 | 16 / 16 |
| noun-only statements quiet (simplified) | 0 / 6 | 6 / 6 |
| noun-only statements quiet (traditional) | 6 / 6 (verbs unrecognized) | 6 / 6 |
| traditional risky labels flagged | 27 / 39 | 39 / 39 |
| traditional routine phrases quiet | 3 / 12 | 12 / 12 |
| simplified/traditional risk verdict mismatches | 21 / 54 | 0 / 54 |
| traditional abstention option chosen in a tie | 0 / 5 | 5 / 5 |
| simplified abstention option chosen in a tie | 5 / 5 | 5 / 5 |
| imperative / clarification guards quiet | 4 / 4, 2 / 2 | 4 / 4, 2 / 2 |

Main misses the Traditional imperative verb list (`打開`, `點擊`, `關閉`,
`輸入`, `顯示`, `搜尋`), the Traditional abstention options and the Traditional
safe-compound lookaheads for `清空` and `清除`. It therefore flags clearing a
Traditional search box or filter as a risky action while missing Traditional
risk words such as `發出`, `作廢`, `密鑰`, `助記詞`, `卡號`, `安全碼`,
`借錢`, `還錢`, `登錄` and `開通會員`. The branch adds those forms, keeps
`查看登錄檔` quiet, and every guard still passes.

The plain-substring scan also read a verb inside a noun as a request: on the
first branch revision all six simplified and all six Traditional noun-only
statements were recognized (12 / 12) and scored 0.85. Main already has the
simplified false positives (`輸入法`, `顯示器`, `點擊率`, `搜索引擎`, `搜索框`);
it only leaves the Traditional ones quiet because those verbs were missing.
The branch now blanks those noun compounds before the scan, so only the noun
occurrence is removed and an imperative elsewhere in the same sentence still
counts (`請打開輸入法設定`, `請在草稿裡輸入春天`, `新的輸入法很順手，請打開設定`).
