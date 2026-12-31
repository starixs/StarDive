# Politeness prefixes in direct local control requests

Measure whether short, single-step voice requests such as `点击设置` resolve to a
direct local control action after a polite prefix (`请`, `请你`, `麻烦你`,
`Please ` and the like). The synthetic table has a settings button, a search
field and a help link, and the script calls the real `Request.parse` and
`resolve` from `freefall.server.controls`. It opens no screen or network, uses
no model, key or input device, and exits nonzero on a failed or empty control.

```sh
python scripts/bench_controls_politeness.py
```

The JSON lists every request with its expected canonical line, its actual `Request.parse` / `resolve` result, and a summary. The default set has 45 cases:
nine polite prefixes (including no prefix) times five direct commands (two
button clicks, two link clicks/opens, one search-field typing) and three
complex-request guards that must stay with the planner.

On main before the fix, the polite-prefix strip lists `请` before `请你`, so the
regex consumes `请` and leaves `你点击设置`, which no longer matches any command
verb. All 5 `请你...` cases fall back to the planner while the other 40 resolve.
The summary is 40 resolved, 5 fell back, 3/3 guards rejected.

With the fix (longest polite prefix checked first), all 45 direct requests
resolve to the same canonical line as their unprefixed form and all 3 guards
still stay with the planner: 45 resolved, 0 fell back, 3/3 guards rejected.

These cases are synthetic and verify local control parsing only. They do not
estimate end-to-end latency or planner quality.
