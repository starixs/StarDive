# Offline risk check skips the Unicode scan on ASCII text

`LocalDecider.risky` is the offline risk check the safety gate runs on the
task text plus the recent actions (`Task: ...\nRecent: ...`, usually 1-2 KB).
It matches four readings of the text against three patterns: `RISKY` and two
long i18n alternations, `RISKY_I18N` (~193 branches) and `RISKY_I18N_PLAIN`
(~218 branches). Python's `re` tries the branches of an alternation one after
another at every position, so on plain ASCII text that matches nothing each
i18n pattern costs about 0.4-0.5 ms per reading.

Run from a checkout with the Freefall environment active:

```sh
python scripts/bench_risky_ascii.py
```

The script calls only `local.risky`, `local.normalize`, `local.strip_marks`,
the three compiled patterns and `LocalDecider.decide` on the standard `risk()`
question with in-memory text. It opens no screen, uses no network, model, key
or input device, and exits nonzero if any control disagrees with its expected
verdict.

The controls cover 34 strings: 15 ASCII risk words and phrases (including
`send_button` with its underscore, `mot de passe` and `se connecter` from the
phrase branches, `sell 100 shares`, `rm -rf /tmp`), 12 ASCII safe strings
(including the lookahead exclusions `sell price` and `withdraw history`, words
that merely start like a risk word such as `payload`, `postcard`, `spending`
and `deleterious`, and `Deleted Items`), 5 non-ASCII risk strings (`删除这个文件`,
`清空回收站`, `отправить`, the lookalike `Ѕеnd` and `submi̇t` with a combining
dot) and 2 non-ASCII safe strings (`请清空搜索` excluded by the negative
lookahead, `pagó` kept out of the marks-stripped reading).

The timings use a 1,500-character ASCII context and a 1,500-character Chinese
context, median of 7 batches of 200 calls (100 for `decide`):

| Metric (ASCII 1,500 chars) | main | branch |
| --- | --- | --- |
| `risky` | ~1,050 µs | ~131 µs |
| `LocalDecider.decide(risk())` | ~1,075 µs | ~156 µs |
| `normalize` | ~2.8 µs | ~0.3 µs |
| `strip_marks` | ~50 µs | ~0 µs |
| `RISKY_I18N.search` (full pattern, avoided) | ~424 µs | ~418 µs |
| `RISKY_I18N_PLAIN.search` (full pattern, avoided) | ~466 µs | ~468 µs |

On the 1,500-character Chinese context `risky` goes from ~509 µs to ~470 µs;
both readings still run the full patterns there. The remaining ASCII cost is
`RISKY.search` (~100 µs), which is ASCII-only and unchanged.

## What changed

The ASCII projection is built from the compiled patterns, so editing the word
lists keeps it in step:

- A branch with no token that can consume an ASCII character (all non-ASCII
  literals or classes of non-ASCII characters) is dropped. Branches whose
  non-ASCII character is mandatory before any group, alternation or quantifier
  that could drop it are dropped too. Negated classes, escapes that could spell
  ASCII, and the two non-ASCII characters `re.IGNORECASE` folds to ASCII
  (`U+212A` Kelvin sign, `U+017F` long s) keep a branch in the residual regex
  instead of guessing.
- Word-bounded ASCII letter branches of `RISKY_I18N` (`\b(...)\b`) become a
  set of words checked against the `\w+` runs of the lowercased text; the 10
  remaining ASCII phrase branches (`mot de passe`, `se connecter`,
  `connectez-vous`, ...) keep a small residual regex. All 218 branches of
  `RISKY_I18N_PLAIN` are non-ASCII and drop out on ASCII text.
- `normalize` returns `text.lower()` for ASCII (NFKC and the invisible filter
  leave ASCII unchanged), `strip_marks` returns ASCII unchanged, and `risky`
  skips the `_MARKED_SAFE` substitution and the `_LOOKALIKES` translation on
  ASCII readings. Non-ASCII text still takes the full patterns and all four
  readings as before.

`tests/test_local_risky_ascii.py` pins that ASCII text uses the projection,
non-ASCII text keeps the full patterns, the projected builders agree with the
full patterns on synthetic shapes (including `[^x]中`, optional `中?pay`, a
Kelvin-sign branch and a long-s branch), and the result agrees with the full
reference on 1,500 seeded random ASCII strings plus the control list.

The benchmark is synthetic and times only the offline check; it does not
measure end-to-end task latency or the accuracy of risk prompts on real
transcripts.
