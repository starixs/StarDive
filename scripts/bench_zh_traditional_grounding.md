# Traditional Chinese grounding in the live AX resolver

Measure how `freefall.live.match_ax` resolves Traditional Chinese speech against
synthetic accessibility tables, compared with the same requests in simplified
Chinese. Run from a checkout with the Freefall environment active:

```sh
python scripts/bench_zh_traditional_grounding.py
```

The script calls the real `match_ax` on in-memory element dicts only. It never
opens a network, screen, microphone, model or desktop action, and always exits
0. The JSON lists every case with the selected control and a summary:

- `role_traditional_correct` / `role_traditional_total`: ten requests that name
  a control type (`請點擊搜尋輸入框`, `點擊搜尋按鈕`, `點擊同意核取方塊`,
  `點擊設定標籤頁`, `點擊說明連結`, `點擊選項單選框`, `點擊語言下拉選單`,
  `點擊新增選單項目`, `點擊檔案選單`, `點擊下載按鈕`) with a same-named control
  of another type next to it; the named type must win.
- `ordinal_traditional_correct` / `ordinal_traditional_total`: seven positional
  requests over reversed `結果 1..12` rows: `第三個結果`, `倒數第二個結果`,
  `最後一個結果`, `首個結果`, `點擊第四個結果`, `第2個結果`, `第十二個結果`.
  They must pick the same row as `第三个结果`, `倒数第二个结果`, ... .
- `spatial_traditional_correct` / `spatial_traditional_total`: eight requests
  with a corner or edge qualifier (`右下角的關閉按鈕`, `右上角`, `左下角`, `左上角`,
  `請點擊右下角的關閉按鈕`, `點擊這個右上角的關閉按鈕`, `最右邊的關閉按鈕`,
  `最下面的關閉按鈕`).
- `prefix_traditional_correct` / `prefix_traditional_total`: colour, polite and
  click qualifiers before a visible name (`點擊藍色的儲存按鈕`, `請幫我點擊儲存按鈕`,
  `點擊複製連結`, `按下儲存按鈕`, `點擊複製連結。`) must match `儲存`/`複製連結`, not
  `取消儲存`/`複製`; trailing punctuation is ignored.
- `guards_quiet` / `guards_total`: sixteen negative controls that must stay
  unresolved (an action word before the name, an out-of-range ordinal, an
  ambiguous extreme tie, a missing role word on a same-named pair, and a
  visible label shared by two controls).
- `total` / `correct`: all 60 simplified and Traditional cases.

On main before the fix, the same script reports:

| metric | main | branch |
| --- | --- | --- |
| simplified cases resolved correctly | 27 / 30 | 30 / 30 |
| traditional cases resolved correctly | 9 / 30 | 30 / 30 |
| traditional cases resolved to the wrong control | 1 / 30 | 0 / 30 |
| traditional cases unresolved | 20 / 30 | 0 / 30 |
| traditional role requests | 2 / 10 | 10 / 10 |
| traditional ordinal requests | 4 / 7 | 7 / 7 |
| traditional spatial requests | 0 / 8 | 8 / 8 |
| traditional prefix requests | 3 / 5 | 5 / 5 |
| negative controls quiet | 12 / 16 | 16 / 16 |

The one wrong Traditional target on main is `倒數第二個結果`: the parser only
knew `倒数`, so it read the inner `第二` and clicked `結果 2` instead of
`結果 5`. `最後一個結果` and `首個結果` were not recognized at all, and
Traditional role words (`按鈕`, `核取方塊`, `標籤頁`, `連結`, `單選框`,
`下拉選單`, `選單項目`, `選單`) and spatial forms (`右下角`/`最右邊` with
`關閉按鈕`) left the request unresolved or tied. Main also accepted
`點擊刪除儲存按鈕` as a click on `儲存` because the button-shaped request check
only matched the simplified `按钮`; it stays unresolved on the branch.

The branch adds the Traditional role words, `倒數`/`最後`/`首個`/`頭一個`
ordinals, classifiers (`個`, `條`, `項`) and numerals (`兩`), Traditional
imperative/polite phrases, colours and spatial qualifiers. Simplified results
and every guard are unchanged.

A follow-up revision also checks the whole visible label after an explicit
click prefix before splitting a role suffix, so `點擊複製連結` (and simplified
`点击复制链接`) picks the menu item `複製連結` instead of the shorter `複製`; a
label shared by two controls stays ambiguous. The spatial prefix now accepts
`这个` again (it had repeated `那个` and dropped `这个`, so
`点击这个右上角的关闭按钮` missed while the `那个` form matched).

A later revision orders `按下` before `按` in the button-shaped request check so
`按下保存按钮` / `按下儲存按鈕` name `保存`/`儲存` instead of leaving `下儲存`, and
only strips a polite/click prefix down to a single-character label after an
explicit multi-character click verb. Bare nouns such as `请假`/`請假` and
`点餐`/`點餐` therefore no longer resolve to a one-character control (`假`/`餐`)
at confidence 1.0, while `点击是` keeps working.
