# English spatial qualifiers

Measure English spatial-qualifier grounding (`top left`, `top right`,
`bottom left`, `bottom right`, `topmost`/`leftmost`/`rightmost`, `upper`,
`lower`, trailing `... at the top right`, `... in the bottom right corner`)
against synthetic control lists. Run from a checkout with the Freefall
environment active:

```sh
python scripts/bench_en_spatial.py
```

This calls the real `match_ax` on in-memory element tables. It opens no screen,
uses no network, model, key or input device, and always exits 0. The JSON lists
every case with the selected control index and the expected index, and a summary
with three exclusive outcomes: `resolved`, `abstained`, `wrong_target`.

The default set has thirty-three cases. Twenty-four resolve to the expected
control: the four corners (`top left Close button`, `top right Close button`,
`bottom left Close button`, `bottom-right Close button`, plus `click the
upper-left Close button` and trailing `Close button in the bottom right corner`
/ `Close at the top right`), the four edges (`top` / `bottom` / `leftmost` /
`rightmost`), upper/lower synonyms, a list of `Download` rows with `top` /
`bottom`, a single control, a disabled extreme control that is skipped, two
`Save` controls next to a similarly named `Save Draft` that must not win, a
spoken `button` role that excludes a same-name `AXLink` or `AXTab`, and a corner
whose candidates share one row one pixel apart in both input orders.

Nine guard cases must abstain: equal top/left/rightmost extremes on a 2x2 grid,
a bare `Close button` with no direction, a wrong name, a role mismatch
(`top left Close link` against buttons), fuzzy partial names (`rightmost
Download link` against two `Cancel Download` links, which must stay a miss
instead of clicking the opposite action), a visible label that itself starts
with a direction word (`Top Stories`), and two rightmost controls on the same
row.

With the fix, the expected summary is 24 resolved, 9 abstained and 0 wrong
target. On main before it, the same script reports 2 resolved, 31 abstained and
0 wrong target: English spatial words were either dropped as STOP words or
scored as ordinary content, so several same-name controls always tied and the
resolver abstained (or fell back to a vision grounder). Only the single-control
and exact-name cases resolved by accident. The retry now requires the exact
visible name after removing the qualifier and spoken role, ranks only the
remaining tied controls by the requested corner or edge, and groups overlapping
controls into visual rows for corners.

The cases are synthetic and verify target parsing only. They do not estimate
grounding accuracy on real accessibility trees.
