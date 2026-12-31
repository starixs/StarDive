# Choice scoring uses only the visible name

Measure whether `LocalDecider` scores the visible control name or also the
list number, role and current value in the numbered options the live resolver
sends (`1. AXButton '保存' = '发送'`), and whether the resolver's option text
survives fields whose visible name is empty or contains a quote. Run from a
checkout with the Freefall environment active:

```sh
python scripts/bench_choice_visible_name.py
```

This calls the real `LocalDecider.decide` on in-memory questions and, for the
resolver section, `Resolver.lookup(wait_s=0)` over synthetic AX rows with no
frame or grounder. It opens no screen, uses no network, model, key or input
device, and always exits 0. The JSON lists every case with the selected option
and the expected one, and a summary with three exclusive outcomes: `correct`,
`abstained` (`none of these` or a clarification option, or no target for the
resolver, so Live asks again or falls back instead of clicking) and
`wrong_target`.

The decider set has twelve cases: four `decoy` cases where the spoken text only
matches an element's current value (`点击最终版` against a field whose value is
`最终版`, `点击草稿` against `草稿`, `点击发送` against a Save button whose
value is `发送`, and `点击草稿` against a value-only field whose name is `''`),
and eight `guard` cases where visible names must keep winning (`点击名称` /
`点击备注` against the same fields, the value-only field's neighbour `点击备注`,
a whole label over a longer option, a digit inside a name, a single-character
CJK label, a value-decorated name and an unrelated request).

The resolver set has eight cases built from the same two `AXTextField` rows at
x=40, w=80, h=24 as the regression tests: one titled `Notes`, one holding only
the value `Draft` whose visible name is either empty or `Client's copy`, in
both vertical orders. Asking for `blue draft file` must abstain; asking for
`blue notes file` must pick `AXTextField 'Notes'`.

With the fix, the expected summary is 12 correct, 0 abstained and 0 wrong
targets for the decider (4/4 decoys abstain through `none of these`, 8/8 guards
pass) and 8 correct, 0 abstained, 0 wrong for the resolver. On main before it,
the same script reports 8 correct, 0 abstained and 4 wrong for the decider
(all four decoys pick a control because its value contains the spoken words)
and 4 correct, 0 abstained and 4 wrong for the resolver: the value-only field
and the field whose title `Client's copy` is wrapped in unescaped single quotes
both fall back to the whole option in `_choice_name`, so their value `Draft`
wins. The chooser now formats the visible name with `repr` and keeps an
explicitly parsed empty name empty, while the full option remains the answer
key in both cases.

The cases are synthetic and verify choice scoring only. They do not estimate
grounding accuracy on real accessibility trees or speech transcripts.

## Buttons named Ask or 请问

```sh
python scripts/bench_choice_visible_name.py --clarification-matrix
```

This optional check calls `Resolver.lookup(wait_s=0)` with a local chooser.
It tries six situations in English and Chinese, each in both reading orders.
The frame callback counts requests and returns no image. There is no grounder.

A missing target beside a real Ask or 请问 button and a tie between two search
buttons should both return `Ambiguous` without requesting a frame. Naming
the button or its neighbour should still find that control. An ordinary
miss without a clarification label should still request a frame exactly once.

On e0e97061, 12 of 24 cases pass. Eight return the wrong control and four
request a frame instead of asking for clarification. With the fix, all 24
pass, with zero wrong controls and four frame requests for the ordinary
misses. Running without the flag keeps the original report.
