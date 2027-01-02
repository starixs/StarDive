# Traditional Chinese in offline surface decisions

Measure Traditional Chinese parity in `freefall.decide.surfaces`
(`describe_surfaces`, `surface_probability`, `single_app_request`) and the
resulting `LocalDecider` `step_done` / `needs_replan` probabilities used by the
local completion path. Run from a checkout with the Freefall environment active:

```sh
python scripts/bench_zh_surface_decisions.py
```

The script uses only in-memory strings: no screen, network, model, key or input
device. It prints JSON with every case, expected and actual value, and a summary;
it exits nonzero when any case fails or the list is empty.

The default set has 31 cases in 3 categories:

- `description` (14): Traditional pairs with 期望/目標/計劃/計畫 roles and
  面板/視窗/頁面/分頁/標籤頁/檢視/應用 nouns compare like Simplified/English,
  plus six guards (single field, non-current second role, mismatched noun, unknown
  name, trailing text, prose) that stay neutral.
- `single_app` (13): Traditional launch verbs (打開/開啟/啟動/切換到/切換至),
  polite prefixes (請/幫我/請幫我) and 「」 quotes match the app, while compound,
  sequential, longer-name, mismatched and negated requests stay non-terminal.
- `decider` (4): the local decider reads Traditional surface evidence
  (matched -> `step_done`, mismatched -> low `step_done`, planned/current
  mismatch -> `needs_replan`, prose -> neutral).

With the fix, the expected summary is 31 passed and 0 failed. On `origin/main`
before it, the same script reports 12 passed and 19 failed: `description` 6/14,
`single_app` 5/13, `decider` 1/4. Simplified Chinese and English controls pass
on both; Traditional inputs fail on main because the field roles, surface nouns,
launch verbs and quote stripping only recognized Simplified/English forms.

The cases are synthetic strings that verify parser and decision semantics only.
They do not estimate real accessibility-tree accuracy or end-to-end task success.
