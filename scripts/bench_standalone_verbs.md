# Standalone requests with non-点 action verbs

Measure how many spoken Chinese and English requests that start with an action
verb other than a 点 click form open a standalone task when the realtime
session is idle, through `standalone_request` in
`freefall/live/hosted_tasks.py`. Run from a checkout with the Freefall
environment active:

```sh
python scripts/bench_standalone_verbs.py
```

This calls the real `standalone_request(..., scoped=True)` on text only. It
opens no screen, uses no network, model, key or input device, and exits nonzero
on a failed or empty control. The JSON lists every phrase with whether it was
accepted, plus a summary
with two pairs of counts:

- `requests_accepted` / `requests_total`: 67 spoken requests that name an
  explicit target and must be accepted.
- `fragments_accepted` / `fragments_total`: 58 fragments, questions and
  negated phrases that must stay out of a new task.

The first 20 requests and 12 fragments are the set from
`scripts/bench_zh_standalone.py` and stay as guards. The new requests cover
verbs Chinese speakers use for actions other than clicking: `右击`, `拖动`,
`拖拽`, `启动`, `关掉`, `导出`, `选中`, `圈出`, `框选`, `收起`, `展开`,
`返回`, `撤销`, `剪切`, `保存`, `删除`, `删掉`, `提交`, with and without
polite lead-ins (`帮我`, `请`, `然后`) and a scoped location (`在窗口`). The
English requests cover `right-click`, `drag`, `launch`, `switch to`, `fill`,
`save`, `delete`, `export` and `refresh`. The new fragments are the same verbs
with no target, an anaphoric target (`它`), a question (with or without
punctuation, `右击哪个？` and `右击哪个`), a negation, a past or continuing
remark, or a report that the action did nothing or failed (`右击桌面没反应`,
`导出报告失败`, `save failed`). The bare multiword verbs `fill in` and
`please fill in` must not give their particle back as a target, while
`fill in the form` and `please fill in the form` remain requests, and
`导出失败记录` / `删除失败的文件` remain requests because the failure word is
part of the target rather than the end of a report.

The dangling-particle check is limited to English verbs and to particles that
are not a whole short target: `scroll down`, `scroll up`, `please scroll down`,
`scroll down one page`, `press Up`, `press Down`, `press enter` and `scroll to
top` are requests, and `输入in` is a Chinese verb with a Latin target. Only an
incomplete English tail such as `click in`, `type in`, `fill in on`, `fill in
in`, `switch to to` or `scroll to` stays a clarification.

With the verbs added to both lists and the negative controls handled, the
expected summary is 67 of 67 requests accepted and 0 of 58 fragments accepted.
On main before the fix, the same script reports 30 of 67 accepted and 3 of 58
fragments accepted: every request starting with one of the new verbs is
rejected, so an idle utterance such as `右击桌面` or `拖动窗口` asks for
clarification instead of opening a task, while `click in`, `type in` and
`scroll to` with no object are accepted. The
starting `点` catch-all already covered `点选`, `点进` and `点两下`, which is
why only non-点 verbs are added here.

The cases are synthetic and verify request classification only. They do not
estimate recognition accuracy on real speech transcripts.
