"""Measure unhashable enum values in `ui.surface` payloads (offline).

A model tool argument decoded from JSON can carry a list or object where an
enum string belongs (`op`, `placement`, `lifecycle`, `gap`, `justify`, `style`,
`tone`, `local_op.op`). The validator checks those fields with `value in
frozenset(...)`, which raises `TypeError: unhashable type` before the schema
error `SurfaceValidationError`; `Session.dispatch_ui_tool` and the readonly
Live pre-check only catch `SurfaceValidationError`, so the malformed payload
escapes as a raw crash instead of a recoverable `ui_error`. This benchmark
runs pure validator / normalizer calls only: no session, network, model or
frame.
"""

from __future__ import annotations

import argparse
import json

from freefall.ui_surface import (
    CAP_UI_PINNED,
    CAP_UI_SURFACE,
    SurfaceValidationError,
    normalize_ui_tool_args,
    validate_surface_payload,
)

CAPS = {CAP_UI_SURFACE, CAP_UI_PINNED}
BAD_VALUES = [("list", []), ("dict", {})]


def _surface_payloads():
    for label, bad in BAD_VALUES:
        base = {"fallback_text": "fallback", "components": [{"id": "t", "type": "Text", "text": "hi"}]}
        yield f"op.{label}", {**base, "op": bad}
        yield f"placement.{label}", {**base, "placement": bad}
        yield f"lifecycle.{label}", {**base, "lifecycle": bad}
        yield (
            f"gap.{label}",
            {
                "fallback_text": "fallback",
                "components": [
                    {"id": "r", "type": "Row", "gap": bad, "children": ["t"]},
                    {"id": "t", "type": "Text", "text": "hi"},
                ],
            },
        )
        yield (
            f"justify.{label}",
            {
                "fallback_text": "fallback",
                "components": [
                    {"id": "r", "type": "Row", "justify": bad, "children": ["t"]},
                    {"id": "t", "type": "Text", "text": "hi"},
                ],
            },
        )
        yield (
            f"style.{label}",
            {"fallback_text": "fallback", "components": [{"id": "t", "type": "Text", "text": "hi", "style": bad}]},
        )
        yield (
            f"badge_tone.{label}",
            {"fallback_text": "fallback", "components": [{"id": "t", "type": "Badge", "text": "hi", "tone": bad}]},
        )
        yield (
            f"button_tone.{label}",
            {
                "fallback_text": "fallback",
                "components": [{"id": "t", "type": "Button", "label": "hi", "tone": bad, "action": {"name": "go"}}],
            },
        )
        yield (
            f"local_op_op.{label}",
            {
                "fallback_text": "fallback",
                "components": [
                    {"id": "t", "type": "Button", "label": "hi", "local_op": {"target": "c", "op": bad}},
                    {"id": "c", "type": "Countdown", "duration_ms": 5_000},
                ],
            },
        )


def _valid_control():
    return {
        "fallback_text": "fallback",
        "components": [
            {"id": "r", "type": "Row", "gap": "sm", "justify": "between", "children": ["t", "badge", "b", "btn"]},
            {"id": "t", "type": "Text", "text": "hi", "style": "mono"},
            {"id": "badge", "type": "Badge", "text": "ok", "tone": "success"},
            {"id": "b", "type": "Button", "label": "go", "tone": "primary", "action": {"name": "go"}},
            {
                "id": "btn",
                "type": "Button",
                "label": "pause",
                "tone": "secondary",
                "local_op": {"target": "c", "op": "toggle_pause"},
            },
            {"id": "c", "type": "Countdown", "duration_ms": 5_000},
        ],
    }


def run() -> dict:
    cases = []
    for name, payload in _surface_payloads():
        try:
            validate_surface_payload(payload, capabilities=CAPS)
        except SurfaceValidationError as exc:
            cases.append(dict(case=name, outcome="rejected_schema", detail=str(exc)))
        except Exception as exc:  # noqa: BLE001 - benchmark records raw validator escapes
            cases.append(dict(case=name, outcome="raw_exception", detail=type(exc).__name__))
        else:
            cases.append(dict(case=name, outcome="accepted", detail=""))

    preset_cases = []
    for label, bad in BAD_VALUES:
        try:
            kind, normalized = normalize_ui_tool_args(
                {"op": bad, "fallback_text": "fallback", "components": [{"id": "t", "type": "Text", "text": "hi"}]}
            )
            validate_surface_payload(normalized, capabilities=CAPS)
        except SurfaceValidationError as exc:
            preset_cases.append(dict(case=f"normalize_op.{label}", outcome="rejected_schema", detail=str(exc)))
        except Exception as exc:  # noqa: BLE001 - benchmark records uncaught normalizer errors
            preset_cases.append(dict(case=f"normalize_op.{label}", outcome="raw_exception", detail=type(exc).__name__))
        else:
            preset_cases.append(dict(case=f"normalize_op.{label}", outcome="accepted", detail=""))

    control_ok = False
    try:
        control = validate_surface_payload(_valid_control(), capabilities=CAPS)
        by_id = {c["id"]: c for c in control.wire["components"]}
        control_ok = (
            by_id["r"]["gap"] == "sm"
            and by_id["r"]["justify"] == "between"
            and by_id["t"]["style"] == "mono"
            and by_id["badge"]["tone"] == "success"
            and by_id["b"]["tone"] == "primary"
            and by_id["btn"]["local_op"] == {"target": "c", "op": "toggle_pause"}
        )
    except Exception:  # noqa: BLE001 - control must validate
        control_ok = False

    all_cases = cases + preset_cases

    def _count(outcome):
        return sum(case["outcome"] == outcome for case in all_cases)

    return dict(
        cases=len(all_cases),
        rejected_schema=_count("rejected_schema"),
        raw_exceptions=_count("raw_exception"),
        accepted=_count("accepted"),
        control_ok=control_ok,
        results=all_cases,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    data = run()
    print(json.dumps(data, ensure_ascii=False, indent=2))
    if not data["cases"] or not data["control_ok"]:
        return 2
    return int(data["raw_exceptions"] or data["accepted"])


if __name__ == "__main__":
    raise SystemExit(main())
