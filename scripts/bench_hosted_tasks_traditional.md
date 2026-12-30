# Traditional Chinese in the hosted Live task loop

Measure how the hosted Live task rules (`freefall.live.hosted_tasks`) read
Traditional Chinese requests, compared with the same requests in simplified
Chinese. Run from a checkout with the Freefall environment active:

```sh
python scripts/bench_hosted_tasks_traditional.py
```

The script calls the real `interaction`, `explicit_switch` and
`standalone_request` on text only. It opens no network, screen, microphone,
model or key, and always exits 0. The JSON lists every phrase with its verdict
and a summary:

- `progress_simplified_correct` / `progress_simplified_total` and
  `progress_traditional_correct` / `progress_traditional_total`: seven progress
  questions (`现在做到哪了？` / `現在做到哪了？`, `请问做到哪里了` /
  `請問做到哪裡了`, `告诉我进展如何` / `告訴我進展如何`, `进度怎么样了` /
  `進度怎麼樣了`, `进度如何` / `進度如何`, `完成了吗` / `完成了嗎`,
  `做完了吗` / `做完了嗎`) that must return `progress`.
- `clarify_*`: four unresolved references (`不是这个，是旁边那个。` /
  `不是這個，是旁邊那個。`, `打开刚才那个文件夹。` / `打開剛才那個文件夾。`,
  `切换到刚才那个文件夹` / `切換到剛才那個資料夾`, `切换到另一个窗口` /
  `切換到另一個視窗`) that must return `clarify_target`.
- `switch_*`: six explicit switches (`请停止` / `請停止`, `别做了` / `別做了`,
  `换成微信` / `換成微信`, `改为搜索` / `改為搜尋`, `请帮我取消` /
  `請幫我取消`, `停下来` / `停下來`) that must stop the old plan.
- `standalone_*`: eighteen standalone commands (`打开设置` / `打開設定`,
  `点击保存` / `點擊儲存`, `搜索设置` / `搜尋設定`, `输入文字` / `輸入文字`,
  `删除文件` / `刪除檔案`, `保存草稿` / `儲存草稿`, ...) that must open a new
  task both scoped and unscoped.
- `guards_*`: fifteen fragments, questions, anaphora, scoped negatives and
  failure reports (`点击` / `點擊`, `点哪个？` / `點哪個？`, `在对话框不要点保存` /
  `在對話框不要點保存`, `导出报告失败` / `匯出報告失敗`, ...) that must stay
  unaccepted.

On main before the fix, the same script reports:

| metric | main | branch |
| --- | --- | --- |
| progress questions recognized (simplified) | 6 / 7 | 7 / 7 |
| progress questions recognized (Traditional) | 0 / 7 | 7 / 7 |
| unresolved references recognized (simplified) | 2 / 4 | 4 / 4 |
| unresolved references recognized (Traditional) | 0 / 4 | 4 / 4 |
| explicit switches recognized (simplified) | 6 / 6 | 6 / 6 |
| explicit switches recognized (Traditional) | 1 / 6 | 6 / 6 |
| standalone commands accepted (simplified) | 18 / 18 | 18 / 18 |
| standalone commands accepted (Traditional) | 0 / 18 | 18 / 18 |
| guards quiet (simplified / Traditional) | 15 / 15, 15 / 15 | 15 / 15, 15 / 15 |

Main only knew the simplified forms: `interaction` missed Traditional progress
words (`請問`, `哪裡`, `進展`, `完成了嗎`) and references (`剛才`, `旁邊`,
`資料夾`, `視窗`), and also `进度如何` and the `切换到` form even in simplified
Chinese. `explicit_switch` missed Traditional polite prefixes and
`別做了`/`換成`/`改為`. `standalone_request` rejected every Traditional verb
(`點擊`, `打開`, `搜尋`, `輸入`, `刪除`, `儲存`, ...) as `needs_clarification`
while idle. The branch adds the Traditional forms to all three rules and to the
question, anaphora, failure-report and scoped-negation checks, and every guard
stays quiet.
