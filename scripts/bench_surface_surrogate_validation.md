# Lone surrogate escapes in `ui.surface` payloads

A `ui` tool call decoded from model JSON can carry an unpaired UTF-16
surrogate escape (`"\ud800"`). The repo already rejects this input class in
`live/ark.py` and the Ark provider as invalid text. `validate_surface_payload`
did not check for it: text fields passed `_clean_text` and produced a wire
payload that later fails `utf-8` encoding during `Session.emit`, while `data`
and action `context` values raised a raw `UnicodeEncodeError` from the
validator itself. `Session.dispatch_ui_tool` and the readonly Live pre-check
only catch `SurfaceValidationError`, so the malformed payload escaped as a raw
crash instead of returning `{"ok": False, "error": ...}` / `ui_error:...`.

Run from a checkout with the Freefall environment:

```sh
python scripts/bench_surface_surrogate_validation.py
```

The script feeds 13 malformed payloads through `validate_surface_payload`:
text fields (`fallback_text`, `Text`, `Badge`, button label, Stopwatch label,
Checklist title, ChoiceList item title, KeyValue label/value), `data` values
(top-level and nested), action `context` values, and one payload decoded from
a JSON escape `"\ud83d"`. It also checks two valid controls (astral emoji text
and Chinese text) validate, serialize to UTF-8 and round-trip unchanged. All
cases are pure in-memory calls: no session, network, model or frame.

| checkout | malformed rejected with `SurfaceValidationError` | raw validator `UnicodeEncodeError` | accepted but not UTF-8 serializable | valid controls preserved |
| --- | --- | --- | --- | --- |
| 45d362c8 (`main`) | 0 / 13 | 3 / 13 (`data`, nested `data`, action `context`) | 10 / 13 | 2 / 2 |
| branch | 13 / 13 | 0 / 13 | 0 / 13 | 2 / 2 |

On `main`, `"保存\ud800按钮"` in a `Text` component validates successfully and
then fails when the surface event is serialized for the client, while the same
escape in `data.title` or `context.note` raises `UnicodeEncodeError` out of
the validator. The branch rejects unpaired surrogates in `_clean_text` with
`<field> must be valid Unicode text` (`SurfaceValidationError`), so session
dispatch returns a recoverable error and never emits a broken surface. Valid
astral characters (emoji, CJK) and their UTF-8 round-trip are unchanged.

The command exits nonzero if any malformed case takes the wrong path, is
accepted, or a valid control is not preserved.
