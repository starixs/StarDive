# Mandarin polite prefixes on instant commands

Measure `freefall.instant.match` for Mandarin instant commands with spoken
polite lead-ins (`请`, `请你`, `请您`, `麻烦你`, `帮我`, `请你帮我`, ...).
Run from a checkout with the Freefall environment active:

```sh
python scripts/bench_zh_instant_politeness.py
```

It uses only the pure matcher on in-memory strings: no screen, network, model,
key or input device. Ten mapped commands are combined with twelve polite
prefixes (120 cases), plus guard phrases that must not become instant commands
and a browser-scope check (`请你刷新页面` in a non-browser app).

| checkout | resolved | wrong | dropped | guards rejected | browser scope kept |
| --- | --- | --- | --- | --- | --- |
| 7a457b00 (`main`) | 50 / 120 | 0 / 120 | 70 / 120 | 5 / 5 | yes |
| branch | 120 / 120 | 0 / 120 | 0 / 120 | 5 / 5 | yes |

On `main` the prefix regex tried `请` before `请你`, so `请你刷新页面`
stripped only `请` and left `你刷新页面`, which is not in the Chinese command
map; the same happened for `请您`, `麻烦你`, `麻烦您`, `请你帮我`, `麻烦你帮我`
and `你帮我`. Every command with those lead-ins was sent to the model instead
of running instantly. The branch matches the longest polite forms first
(`请你/请您/麻烦你/麻烦您/你帮我/您帮我/请/麻烦/帮我`), allows spaces or
commas after them, and keeps non-command sentences, bare `你...` and the
browser-only shortcut scope unchanged.
