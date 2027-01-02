# Traditional Chinese in focus policy

Measure Traditional Chinese parity in `freefall.stardive.focus_policy`: AX focus
classification, recipient/subject typing guards, schedule and calculator goal
detection, meta-complaint and assistant meta-reply detection, hollow
promise/deliverable detection, literal-echo and user-utterance echo guards, info
gathering and document audit goals. Run from a checkout with the Freefall
environment active:

```sh
python scripts/bench_focus_policy_zh_traditional.py
```

This calls the real functions from `focus_policy.py` on in-memory strings. It
opens no screen, uses no network, model, key or input device, and exits nonzero
when any case fails or the case list is empty. The JSON lists every case with
its category, expected and actual value, plus a summary with total, passed and
failed counts.

The default set has 102 cases in 12 categories:

- `focus_kind` (14): Traditional Chinese titles for recipient, subject, search,
  body and non-text controls, plus simplified Chinese, English and button guards.
- `recipient_guard` (7): email prose and body-only goals must not be typed into
  the recipient field; explicit recipients, multiple recipients and email
  addresses are still allowed.
- `subject_guard` (3): long greetings are blocked from the subject field while
  short titles and explicit subject goals are allowed.
- `schedule` (7): Traditional Chinese calendar, alarm, appointment and reschedule
  goals trigger schedule handling; chat goals and English schedule goals behave
  as on main.
- `complaint` (8): Traditional Chinese complaints about the assistant/software
  are classified as meta complaints, while actionable corrections (`點錯了，點右邊那個`)
  and delegated resends (`發錯了，幫我發給他`) stay actionable.
- `meta_reply` (9): assistant meta replies (sent summary, apology, filled field,
  read-only mode, stalled task, runaway loop, interruption, echoed vent) are
  recognised; a real greeting is not.
- `analysis` (5): post-mortem / why-error / evaluation queries are detected;
  a draft-email request is not.
- `calculator` (6): Traditional Chinese calculator compute goals are detected;
  terminal and spreadsheet compute goals are not.
- `hollow_done` (9): hollow promises (`我這就幫你規劃行程`, `請稍等`) and
  hollow deliverables (`已經為您制定好了完整行程`, `已幫您彙總完成`) are
  detected; concrete results and refusals are not.
- `literal_echo` (10): explicit literal/delegated bodies, user corrections,
  questions about AI output and shell commands are guarded from being echoed
  into typed text; a literal body and a search-field copy guard behave as
  intended.
- `info_doc` (8): news/rankings/hot-topic gathering goals and invoice/receipt
  audit goals are detected; weather chat and creating a new invoice are not.
- `delegation_scope` (16): bare Traditional verbs (`說`, `告诉`) in ordinary prose
  (`這份文件說明了配置步驟`, `我說：不要亂發`) must not trigger the delegation or
  literal-goal regexes, while recipient-scoped forms (`回覆他：明天見`,
  `告訴她明天見`, `幫我回覆他`) still match; hybrid software words (`这软體`,
  `這軟件`) stay rejected by the complaint guard.

With the fix, the expected summary is 102 passed and 0 failed. On main before it,
the same script reports 46 passed and 56 failed, distributed as: `focus_kind`
7/14, `recipient_guard` 6/7, `subject_guard` 3/3, `schedule` 3/7, `complaint`
3/8, `meta_reply` 1/9, `analysis` 2/5, `calculator` 3/6, `hollow_done` 3/9,
`literal_echo` 2/10, `info_doc` 2/8 and `delegation_scope` 11/16. Simplified
Chinese and English controls pass in both; the Traditional Chinese inputs fail
on main because the classifiers and guards only matched simplified characters.

The cases are synthetic strings that verify classifier and guard semantics only.
They do not estimate real accessibility-tree accuracy or end-to-end task
success.
