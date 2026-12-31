# Non-finite numbers in `ui.surface` payloads

Python `json.loads` accepts `NaN` and `Infinity` by default, so a model tool
argument can carry a non-finite float into `normalize_ui_tool_args` /
`validate_surface_payload`. `Session.emit` serializes events with
`json.dumps(..., allow_nan=False)`, and `Session.dispatch_ui_tool` only catches
`SurfaceValidationError`. Run from a checkout with the Freefall environment:

```sh
python scripts/bench_surface_nonfinite.py
```

The script feeds 15 surface payloads (`data` top-level/nested/deep, button
`action.context`, Countdown `end_ts`, each with `nan`/`inf`/`-inf`) through
`validate_surface_payload` and tries strict `json.dumps(..., allow_nan=False)`
on any accepted wire payload. It also feeds four countdown presets
(`duration_s` `nan`/`inf`/`-inf`/`1e308`) through `normalize_ui_tool_args`.
All cases are pure in-memory calls: no session, network, model or frame.

| checkout | surface: schema-rejected | accepted, then strict emit fails | preset: schema-rejected | preset: raw exception |
| --- | --- | --- | --- | --- |
| ace6ea4a (`main`) | 1 / 15 | 14 / 15 | 1 / 4 | 3 / 4 (`ValueError`, `OverflowError`) |
| branch | 15 / 15 | 0 / 15 | 4 / 4 | 0 / 4 |

On `main` the only `end_ts` caught is `-inf` (negative); `NaN`/`inf` pass the
range check, and `data`/`context` only check `isinstance(v, (bool, int, float))`.
`dispatch_ui_tool` then lets the `ValueError` escape (and leaves the surface
record registered before `emit` failed), while non-finite `duration_s` raises
`ValueError`/`OverflowError` out of `normalize_ui_tool_args` instead of
`SurfaceValidationError`. The branch rejects non-finite numbers at every
numeric leaf (`data`, `action.context`, `end_ts`, `duration_s`) with
`SurfaceValidationError`, while finite floats still validate and serialize as
strict JSON.

The command exits nonzero if a surface or preset control is empty or
rejects a malformed input through the wrong path.
