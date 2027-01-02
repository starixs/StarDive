# Local decider choice scoring: normalize the question text once

`LocalDecider.decide` answers a `choice` question (for example the Live
resolver's `target` question over up to 150 numbered elements) by scoring each
option against the question text. For every option, `_whole_label(text, name)`
called `normalize(text)` — NFKC, casefold and invisible-character stripping —
and then compiled and ran a boundary regex over the whole text, and
`_choice_tokens(text)` normalized the text again. A 150-option list against a
multi-KB task text therefore normalized the same string 150 times and ran 150
regex scans, even though almost no option appears as a whole label.

The branch normalizes the question text and builds its token set once per
question, normalizes each option name once, and checks `label in normalized_text`
(a C-level substring test) before compiling the boundary regex. Scoring is
mathematically unchanged: token overlap, the whole-label bonus, the
clarification tie-break and the returned probabilities are identical. Run from
a checkout with the Freefall environment:

```sh
python scripts/bench_local_choice_scoring.py
```

The script builds deterministic synthetic option lists and task texts (no
session, frame, model or network), compares the new `LocalDecider.decide`
probabilities against the old per-option loop for every case (asserting
equality), and reports the median wall time over 25 calls in each path:

| case | main per-option loop (ms) | branch (ms) | speedup |
| --- | --- | --- | --- |
| 150 English options / 3.1 KB text | 6.46 | 0.63 | 10.2x |
| 150 Chinese options / 1.3 KB text | 14.29 | 0.61 | 23.5x |
| 4 English options / short text | 0.01 | 0.01 | 1.2x |

The gain grows with option count and text length, and is largest for CJK text
where Unicode normalization is costlier. The returned choice and full
probability distribution match the old implementation in every case; the small
option list gains nothing but adds no measurable overhead. The command exits
nonzero if any probability differs by more than 1e-12.
