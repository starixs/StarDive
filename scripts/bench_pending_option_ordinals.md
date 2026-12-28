# Numbered option replies beyond the first four options

Measure how three short-reply matchers read a numbered answer to a pending
disambiguation question:

- `arbiter.matches_option` (barge-in arbitration, `stardive/arbiter.py`)
- `fast_lane._matches_pending_option` (local fast lane, `stardive/fast_lane.py`)
- `qwen_direct._matches_pending_option` (hosted turn, `live/qwen_direct.py`)

Run from a checkout with the Freefall environment active:

```sh
python scripts/bench_pending_option_ordinals.py
```

It uses only pure functions on in-memory strings: no audio, model, network or
input device. The JSON reports each matcher's `correct / total` on 112 positive
replies (indices 1–5 for a five-option question, and 5/11/12 for a twelve-option
question, in Chinese, Arabic and English forms, including 选第N项) and
`guards_ok / guards` on 23 replies that must not select an option (out-of-range
sixth, zero, empty, unrelated text, no options, and Chinese count phrases with
a classifier such as 选两项, 请选两个, 请选择3条, 选一条, 一个, 选一个, 两个, 3个,
2项 and 三项, against both a three-option and a five-option question).

Default set: 112 positive cases and 23 guard cases.

| checkout | arbiter | fast_lane | qwen_direct | guards (arbiter / fast_lane / qwen) |
| --- | --- | --- | --- | --- |
| e0e97061 (`main`) | 43 / 112 | 27 / 112 | 27 / 112 | 20 / 23 · 23 / 23 · 23 / 23 |
| branch | 112 / 112 | 112 / 112 | 112 / 112 | 23 / 23 · 23 / 23 · 23 / 23 |

On main both `fast_lane` and `qwen_direct` hardcode a map of only the first four
ordinals (`1`–`4`, 一–四, 第一个–第四个, first–fourth), so "第五个", "选第5个",
"选项五", "fifth" and "option 5" are not recognised for a five-option question;
`arbiter` additionally accepts bare 一–四 and digits up to the option count
through its loop, but rejects every Chinese ordinal form, "第五", "选项5" and
English ordinals beyond `fourth`. The branch replaces the three duplicate maps with one
pure `stardive.option_index.option_index` parser that reads Chinese numerals
(including 十/百 compounds, refusing ambiguous forms like 一百五), Arabic
numbers, optional 选/选项/第/个/项 suffixes and English ordinals (`first`–
`twentieth`, `Nth`, `option N`) and compares the index against the number of
pending options, so all three matchers agree and the guards still reject.

A reply such as 选两项, 请选两个 or 请选择3条 counts items rather than choosing
an ordinal. `option_index` returns `None` when a numeral is followed by 个/项/条
unless there is explicit ordinal wording (第 before the numeral, a leading 选项,
or a trailing 选项); `号` stays an identifier suffix (五号, 3号). Without this,
the three matchers turned such replies into option 2/3 and the arbiter cancelled
the in-flight step. On main the arbiter alone already accepted 一个, 选一个 and
3个 through its `选?第?[一2]个?` pattern (the three failed guards above).
