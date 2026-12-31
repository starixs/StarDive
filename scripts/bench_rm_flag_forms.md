# Hard-deny covers rm's separated and long recursive/force flags

Measure which destructive `rm` spellings the safety gate hard-denies. On main,
`DENY_TEXT` only matched the combined short form `rm -rf` / `rm -fr` (and
`rm -...r...f...`), so typing the same command with separate flags
(`rm -r -f build`), long options (`rm --recursive --force build`) or mixed
forms (`rm -r --force build`) was not rejected by the hard-deny rule and could
be executed after the risk prompt. Run from a checkout with the Freefall
environment active:

```sh
python scripts/bench_rm_flag_forms.py
```

The benchmark targets the macOS rule set on every host, matching
`tests/test_gate_rm_flag_forms.py`. The report records `platform` as
`macos`. A Windows client also applies Windows shell rules, so its results
use separate expectations.

This calls only `SafetyGate.text_rules` on in-memory strings. It opens no
screen, uses no network, model, key or input device, and exits nonzero on a
failed or empty control. The JSON gives the action for each case and a summary
for each group.

- `destructive` (15 cases): separated or long recursive + force combinations,
  in both orders, with extra short flags in between or around them, and behind
  `&&` / `;` / `/bin/rm` / `command`. All are expected to be denied.
- `combined` (3 cases): `rm -rf`, `rm -fr`, `rm -Rf`, already denied on main.
- `safe` (9 cases): recursive-only or force-only invocations, a trailing `--`
  that turns `-f` into a filename, and unrelated words containing the flag
  letters (`perform -r -f`, `please format the report`). None may be flagged.

It also times `text_rules` at the 2,000-character type cap on an adversarial
chain of options that never becomes recursive + force (`"rm " + "-v " * 664 +
"build"`), which must not be denied and must stay linear.

With the fix, the summary is `destructive_denied: 15, destructive_missed: 0,
combined_denied: 3, safe_allowed: 9, safe_flagged: 0, adversarial_denied:
false` (adversarial ~0.4 ms). On main before it, the same script reports
`destructive_denied: 0, destructive_missed: 15`, with `combined_denied: 3` and
`safe_allowed: 9` unchanged and the adversarial chain timing the same. The new
pattern uses possessive quantifiers for the running flag lists so long option
chains cannot backtrack, and requires word boundaries around `rm` and the two
flags so `perform -r -f` does not match.

The Rust gate keeps parity through `clients/brain/gate/src/pypatterns.rs`, which
is updated to the same pattern text and replayed by
`tests/test_gate_parity_fixture.py` over the stored corpus.

The cases are synthetic and verify the hard-deny regex only; they do not model
the risk prompt, which still fires for commands the hard-deny rule does not
match.
