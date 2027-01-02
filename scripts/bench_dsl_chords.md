# StarDive DSL key chords with mixed spaces and plus signs

Measure `parse_dsl_line` and the fast brain's `dsl_to_stardive_line` -> `parse_line`
round trip for `key` lines that mix whitespace-separated keys with `+` (for example
`key ctrl shift+t`, `key cmd + +`). Run from a checkout with the Freefall
environment active:

```sh
python scripts/bench_dsl_chords.py
```

It uses only pure parsers on in-memory strings: no screen, network, model, key or
input device. The JSON reports each positive case with its expected and actual
canonical key list, a summary of three exclusive outcomes:

- `resolved`: the line parses, turns into a `press` line, and yields the expected keys.
- `wrong_keys`: a `press` line is produced with a different key list.
- `dropped`: the line or its `press` line is rejected, so the key press never runs.

Guard lines (`key cmd+`, `key cmd +`, prose, bare `key`, extra tokens after `+ +`,
and whitespace between non-modifier keys such as `key a b`, `key enter tab`,
`Key up down`) must stay rejected.

Default set: 21 positive cases and 11 guard cases.

| checkout | resolved | wrong_keys | dropped | guards rejected |
| --- | --- | --- | --- | --- |
| e0e97061 (`main`) | 10 / 21 | 3 / 21 | 8 / 21 | 11 / 11 |
| branch | 21 / 21 | 0 / 21 | 0 / 21 | 11 / 11 |

On main, the key parser treated `+` anywhere in the line as the chord syntax, so a
space-separated chord whose last key contains `+` failed the combo regex and the
whole command was dropped (`key ctrl shift+t`, `key option shift+n`,
`key shift cmd+4`, `key ctrl shift+t.`, `Key ctrl shift+t`). Worse, `key cmd + +`
matched the regex but reached `parse_combo("cmd + +")`, where the trailing `++`
check ran on the spaced text and returned `None`; the wire fallback then split on
`+` and planned `press cmd`, pressing Command without the `+` key. The branch
normalizes whitespace around `+` first and then joins remaining whitespace groups
with `+` only when every earlier group names modifiers (the main rule for
whitespace boundaries), matching `instant.match` for `press ctrl shift+t`: 21/21
resolve with the expected keys while every guard still rejects.
