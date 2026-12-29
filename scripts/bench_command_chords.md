# Command-line key chords with mixed spaces and plus signs

Measure `freefall.commands.parse_line` for `press` lines that mix
whitespace-separated keys with `+` (for example `press ctrl shift+t`,
`press cmd shift 4`, `press command shift + plus`). Run from a checkout with
the Freefall environment active:

```sh
python scripts/bench_command_chords.py
```

It uses only the pure parser on in-memory strings: no screen, network, model,
key or input device. The JSON reports each positive case with its expected and
actual canonical key list, a summary of three exclusive outcomes (`resolved`,
`wrong_keys`, `dropped`), guard lines that must stay rejected, and legacy note
lines whose first key must still parse.

Default set: 20 positive cases, 9 guard cases and 3 legacy note cases.

| checkout | resolved | wrong_keys | dropped | guards rejected | legacy preserved |
| --- | --- | --- | --- | --- | --- |
| c82f3e61 (`main`) | 5 / 20 | 9 / 20 | 6 / 20 | 7 / 9 | 3 / 3 |
| branch | 20 / 20 | 0 / 20 | 0 / 20 | 9 / 9 | 3 / 3 |

On main `parse_line` removed every space when the line contained `+`
(`rest.replace(" ", "")`), so `press ctrl shift+t` became `ctrlshift+t` and was
rejected; with no `+` it parsed only `tokens[0]`, so `press cmd shift 4`,
`press command shift t`, `press shift enter` and `press cmd option esc`
silently pressed just the first key. Ten of the twenty positive cases ran the
wrong keys or no keys at all. The branch first trims whitespace around `+`
(`cmd + +` stays cmd and `+`), then treats the remaining whitespace groups as a
chord only when every group before the last names modifiers, matching
`instant.match` and the DSL key parser. Lines like `press cmd shift foo` and
six-group chords now reject instead of pressing only `cmd`, while trailing
note lines such as `press enter (skipped: ...)` keep their old first-key
behavior.

The shared Rust/Python line parity fixture recorded two `press command shift t`
cases as `["cmd"]`; both are updated to `["cmd", "shift", "t"]`, and
`clients/brain/lines/src/commands.rs` mirrors the new rule.
