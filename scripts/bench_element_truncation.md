# Truncation reports only visible elements dropped at the cap

Measure whether `parse_table` calls an accessibility table truncated when the
client sent more raw elements than fit in the 150-element table but every
element the model could see is listed. Run from a checkout with the Freefall
environment active:

```sh
python scripts/bench_element_truncation.py
```

The script builds synthetic Finder-like directory listings: one header, one
`statusBarText`, and 74 folder rows (each a text field plus a `文件夹` kind
label) fill the 150-element table exactly. It calls the real `parse_table` and
`FolderGoal.resolve("打开报告文件夹", table)` on those tables. It opens no
screen, uses no network, model, key or input device, and always exits 0.

There are four `decoy` cases: the complete 150-element listing followed by one,
two, three or five extra rows positioned off-screen (centre outside the frame),
so the client sends 152 to 160 raw elements while the visible list is complete.
There are three `guard` cases: the exact 150 elements with no extra rows (must
stay not truncated and resolve the goal), one extra *visible* row past the cap
(must stay truncated, reported as `table_truncated`), and an off-screen row
followed by a visible row past the cap (must also stay truncated).

With the fix, the summary is `false_truncation: 0` and
`decoy_goals_resolved: 4/4`; all three guards report the expected truncation,
and only the exact-cap guard resolves the folder goal (`guard_goals_resolved:
1/3`). On main before it, `parse_table` sets `truncated` whenever the raw list
is longer than the kept table (`len(els) > len(out)`), so the same script
reports `false_truncation: 4/4` and `decoy_goals_resolved: 0/4`: the skipped
off-screen rows mark a complete visible list as truncated, the prompt tells
the model "more not listed", and the private folder completion check refuses
the unique match as `table_truncated`. The guard counts are identical on both
revisions.

The synthetic tables verify the cap boundary only; they do not estimate how
often real accessibility trees exceed 150 elements. The `ax.elements` protocol
schema caps its input array at 150 elements, so a conforming desktop client
cannot send the off-screen tail cases; they exercise `parse_table`'s own
`MAX_WIRE_ELEMENTS` (300) compatibility path. `parse_table` is also called on
uncapped `ax.query` reply elements by `controls.read_controls` (which rejects a
truncated table) and `screen_directory.ScreenDirectory.prepare` (which requires
exactly one visible row), not on a 150-row folder listing.

`clients/brain/lines/tests/fixtures/elements_cases.json` holds the shared
Python/Rust cases (exact cap, off-screen tail, visible row past the cap,
off-screen then visible row, and an explicit `truncated` flag).
`tests/test_elements.py` and the `elements.rs` unit tests both read it, so the
two parsers stay aligned on when a table is reported truncated.
