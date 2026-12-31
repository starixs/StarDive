"""Measure non-finite numbers in `ui.surface` payloads (offline).

Python's `json.loads` accepts `NaN`/`Infinity` by default, so model tool
arguments can carry non-finite floats. `Session.emit` serializes with
`allow_nan=False`, and `Session.dispatch_ui_tool` only catches
`SurfaceValidationError`. This benchmark runs the payloads through the pure
validator / preset normalizer and checks whether a validated surface can still
be serialized as strict JSON.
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
NON_FINITE = [("nan", float("nan")), ("inf", float("inf")), ("-inf", float("-inf"))]


def _surface_payloads():
    for label, bad in NON_FINITE:
        base = {"fallback_text": "fallback", "components": [{"id": "root", "type": "Stopwatch"}]}
        yield f"data.{label}", {**base, "data": {"ratio": bad}}
        yield f"data_nested.{label}", {**base, "data": {"nested": {"ratio": bad}}}
        yield f"data_deep.{label}", {**base, "data": {"a": {"b": {"c": {"d": {"x": bad}}}}}}
        yield (
            f"context.{label}",
            {
                "fallback_text": "fallback",
                "components": [
                    {"id": "root", "type": "Button", "label": "Go", "action": {"name": "go", "context": {"v": bad}}}
                ],
            },
        )
        yield (
            f"end_ts.{label}",
            {
                "fallback_text": "fallback",
                "components": [
                    {"id": "root", "type": "Row", "children": ["cd"]},
                    {"id": "cd", "type": "Countdown", "end_ts": bad},
                ],
            },
        )


def _preset_payloads():
    for label, bad in [*NON_FINITE, ("1e308", 1e308)]:
        yield f"duration_s.{label}", {"preset": "countdown", "duration_s": bad, "label": "倒计时"}


def run() -> dict:
    surface_cases = []
    for name, payload in _surface_payloads():
        try:
            validated = validate_surface_payload(payload, capabilities=CAPS)
        except SurfaceValidationError as exc:
            surface_cases.append(dict(case=name, outcome="rejected_schema", detail=str(exc)))
            continue
        except Exception as exc:  # noqa: BLE001 - benchmark records raw validator escapes
            surface_cases.append(dict(case=name, outcome="raw_exception", detail=type(exc).__name__))
            continue
        try:
            json.dumps(validated.wire, allow_nan=False)
        except ValueError as exc:
            surface_cases.append(dict(case=name, outcome="accepted_emit_crash", detail=str(exc)))
        else:
            surface_cases.append(dict(case=name, outcome="accepted", detail=""))

    preset_cases = []
    for name, args in _preset_payloads():
        try:
            normalize_ui_tool_args(args)
        except SurfaceValidationError as exc:
            preset_cases.append(dict(case=name, outcome="rejected_schema", detail=str(exc)))
        except Exception as exc:  # noqa: BLE001 - benchmark records uncaught preset errors
            preset_cases.append(dict(case=name, outcome="raw_exception", detail=type(exc).__name__))
        else:
            preset_cases.append(dict(case=name, outcome="accepted", detail=""))

    def _count(cases, outcome):
        return sum(case["outcome"] == outcome for case in cases)

    return dict(
        surface_cases=len(surface_cases),
        surface_rejected_schema=_count(surface_cases, "rejected_schema"),
        surface_accepted_emit_crash=_count(surface_cases, "accepted_emit_crash"),
        surface_accepted=_count(surface_cases, "accepted"),
        preset_cases=len(preset_cases),
        preset_rejected_schema=_count(preset_cases, "rejected_schema"),
        preset_raw_exceptions=_count(preset_cases, "raw_exception"),
        surface_results=surface_cases,
        preset_results=preset_cases,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    data = run()
    print(json.dumps(data, ensure_ascii=False, indent=2))
    if not data["surface_results"] or not data["preset_results"]:
        return 2
    return int(any(r["outcome"] != "rejected_schema" for r in data["surface_results"] + data["preset_results"]))


if __name__ == "__main__":
    raise SystemExit(main())
