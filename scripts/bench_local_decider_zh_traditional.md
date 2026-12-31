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
  `imperative_traditional_recognized` / `imperative_traditional_total`: twenty-two
  requests in each script that must be treated as addressed to the agent
  (`请点击保存` / `請點擊保存`, `请打开设置` / `請打開設定`, `请关闭窗口` /
  `請關閉視窗`, `请输入密码` / `請輸入密碼`, `请显示桌面` / `請顯示桌面`,
  `搜索设置` / `搜尋設定`, plus requests whose object contains a verb
  character such as `请打开输入法设置` / `請打開輸入法設定`, `请在草稿里输入春天` /
  `請在草稿裡輸入春天`, requests whose verb opens a verb+object phrase shaped
  like a noun (`请在草稿里输入法国` / `請在草稿裡輸入法國`, `请显示器材清单` /
  `請顯示器材清單`, `请在草稿里输入法律` / `請在草稿裡輸入法律`,
  `在草稿里输入法国` / `在草稿裡輸入法國`, `查看搜索记录` / `查看搜尋紀錄`) and
  noun-plus-imperative sentences such as `新的输入法很顺手，请打开输入法设置` /
  `新的輸入法很順手，請打開輸入法設定`).
- `imperative_guards_quiet` / `imperative_guards_total`: six sentences that
  only mention a verb in the background and must stay unaddressed, including
  noun words that merely start with 请 (`请柬上的点击率很高。`, `申请新的输入法。`).
- `noun_guards_simplified_quiet` / `noun_guards_simplified_total` and
  `noun_guards_traditional_quiet` / `noun_guards_traditional_total`: eight
  noun-only statements in each script (`新的輸入法很順手。`, `會議室的顯示器很清楚。`,
  `昨天的點擊率比上週高。`, `搜尋引擎`, `搜尋框`, `這台顯示器材質很好。`,
  `這款輸入法國際版很順手。`, ...) where the verb characters sit inside a noun
  and the sentence asks for nothing.
- `risky_traditional_flagged` / `risky_traditional_total`: 39 Traditional
  irreversible labels (`卸載應用`, `刪除帳號`, `購買`, `付款`, `發布`, `轉帳`,
  `立即開通`, `開通會員`, `卡號`, `安全碼`, `作廢`, `發出郵件`, `助記詞`,
  `密鑰`, `借錢`, `還錢`, `登錄帳號`, `開通免密`, ...) that must score at the
  top risk level.
- `safe_traditional_quiet` / `safe_traditional_total`: 12 routine phrases
  (`清空搜尋`, `清空篩選`, `清除過濾`, `清除快取`, `查看登錄檔`,
  `查看買入價`, `查看提現記錄`, ...) that must stay below the top level.
- `risk_pair_mismatches` / `risk_pairs_total`: 59 simplified/traditional pairs
  that must get the same risk verdict, including clearing saved search history
  (`清空搜尋記錄`, `清空搜尋紀錄`, `清空搜尋歷史`, `清除搜尋記錄`, `清除搜尋歷史`).
- `clarify_traditional_chosen` / `clarify_traditional_total` and
  `clarify_simplified_chosen` / `clarify_simplified_total`: five tied choices
  in each script where the abstention option (`請問`, `詢問`, `不確定`,
  `哪一個`, `請說明`) must win over the first control.
- `clarify_guards_quiet` / `clarify_guards_total`: a real control whose name
  merely starts with a clarification word (`請問卷`) must not be promoted.

On main before the fix, the same script reports:

| metric | main | branch |
| --- | --- | --- |
| traditional imperative requests recognized | 0 / 22 | 22 / 22 |
| simplified imperative requests recognized | 22 / 22 | 22 / 22 |
| noun-only statements quiet (simplified) | 0 / 8 | 8 / 8 |
| noun-only statements quiet (traditional) | 8 / 8 (verbs unrecognized) | 8 / 8 |
| traditional risky labels flagged | 27 / 39 | 39 / 39 |
| traditional routine phrases quiet | 3 / 12 | 12 / 12 |
| simplified/traditional risk verdict mismatches | 26 / 59 | 0 / 59 |
| traditional abstention option chosen in a tie | 0 / 5 | 5 / 5 |
| simplified abstention option chosen in a tie | 5 / 5 | 5 / 5 |
| imperative / clarification guards quiet | 4 / 6, 2 / 2 | 6 / 6, 2 / 2 |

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

A follow-up revision keeps the verb when the request opens with a polite
lead-in (`请`/`請`/`帮我`/`幫我`/`麻烦`/`麻煩`/`可以`/`能不能`, excluding noun
words such as `请柬` or `请假`): `请在草稿里输入法国`, `请显示器材清单` and
`請在草稿裡輸入法律` are verb+object phrases (`输入` + `法国`), not the nouns
`输入法`/`显示器`, so they stay at 0.85 again. Background statements without a
lead-in, including the single-character-after-noun controls
`这台显示器材质很好。` and `這款輸入法國際版很順手。`, stay masked at 0.30.

A follow-up revision keeps saved search history risky in both scripts: the
`清空`/`清除` safe-compound lookaheads for `搜尋`/`篩選`/`過濾`/`搜索` no longer
exempt a following history noun (`记录`, `記錄`, `紀錄`, `纪录`, `历史`, `歷史`),
so `清空搜尋記錄` and `清除搜尋歷史` ask for confirmation again (and Simplified
`清空搜索记录` is now gated consistently with #703). `imperative()` also keeps
verbs inside noun-shaped verb+object phrases when the request has a polite
marker anywhere (`显示器很清楚，帮我输入法国`) or an opening location frame
(`在草稿里输入法国`), and `查看搜索记录` stays a request; noun-only statements
(`新的輸入法很順手。`, `申请新的输入法。`) remain quiet.
