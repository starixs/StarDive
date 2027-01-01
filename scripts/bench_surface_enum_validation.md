# Unhashable enum values in `ui.surface` payloads

A `ui` tool call decoded from model JSON can carry a list or object where an
enum string belongs: `op`, `placement`, `lifecycle`, `gap`, `justify`, `style`,
`tone` (Badge/Button) or `local_op.op`. `validate_surface_payload` checked
those fields with `value in ALLOWED_*` where `ALLOWED_*` is a `frozenset`, so
an unhashable value raised `TypeError: unhashable type` before the schema
error `SurfaceValidationError` was constructed. `Session.dispatch_ui_tool`
and the readonly Live pre-check only catch `SurfaceValidationError`, so a
malformed model payload escaped as a raw crash instead of returning
`{"ok": False, "error": ...}` / `ui_error:...`. Run from a checkout with the
Freefall environment:

```sh
python scripts/bench_surface_enum_validation.py
```

The script feeds 18 surface payloads (nine enum fields x list/dict) through
`validate_surface_payload`, plus two `normalize_ui_tool_args` payloads whose
`op` is a list/dict, and one valid control payload that uses every enum field
with legal values. All cases are pure in-memory calls: no session, network,
model or frame.

| checkout | malformed cases rejected with `SurfaceValidationError` | raw `TypeError` | valid control preserved |
| --- | --- | --- | --- |
| 3aab2083 (`main`) | 0 / 20 | 20 / 20 (`unhashable type: 'list'/'dict'`) | yes |
| branch | 20 / 20 | 0 / 20 | yes |

On `main` every malformed enum value raises `TypeError` out of the validator,
normalizer and `Session.dispatch_ui_tool`. The branch validates enum fields
through one helper that requires a string from the allowed set and raises
`SurfaceValidationError` (message names the allowed values), while valid
values validate and are preserved in the wire payload exactly as before.

The command exits nonzero if any malformed case takes the wrong path, is
accepted, or the valid control is not preserved.
