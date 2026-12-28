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
input device. The JSON reports each matcher's `correct / total` on 104 positive
replies (indices 1–5 for a five-option question, and 5/11/12 for a twelve-option
question, in Chinese, Arabic and English forms) and `guards_ok / guards` on 11
replies that must not select an option (out-of-range sixth, zero, empty,
unrelated text, no options).

Default set: 104 positive cases and 11 guard cases.

| checkout | arbiter | fast_lane | qwen_direct | guards |
| --- | --- | --- | --- | --- |
| e0e97061 (`main`) | 43 / 104 | 27 / 104 | 27 / 104 | 11 / 11 |
| branch | 104 / 104 | 104 / 104 | 104 / 104 | 11 / 11 |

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
