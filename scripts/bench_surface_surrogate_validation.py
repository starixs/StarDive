"""Measure lone surrogate escapes in `ui.surface` payloads (offline).

A `ui` tool call decoded from JSON can carry an unpaired surrogate escape
(`"\\ud800"`), the same input class `live/ark.py` and the Ark provider reject
as invalid text. `ui_surface.validate_surface_payload` did not check for
them: text fields passed `_clean_text` and produced a wire payload that later
fails `utf-8` encoding during session emit, while `data` and action `context`
values raised a raw `UnicodeEncodeError` from the validator itself.
`Session.dispatch_ui_tool` and the readonly Live pre-check only catch
`SurfaceValidationError`, so the malformed payload escaped as a raw crash
instead of a recoverable `ui_error`. This benchmark runs pure in-memory
validator calls only: no session, network, model or frame.
"""

from __future__ import annotations

import argparse
import json
import sys

from freefall.ui_surface import (
    CAP_UI_PINNED,
    CAP_UI_SURFACE,
    SurfaceValidationError,
    validate_surface_payload,
)

CAPS = {CAP_UI_SURFACE, CAP_UI_PINNED}
SURROGATE = "\ud800"


def _base(**extra):
    payload = {
        "fallback_text": "fallback",
        "components": [{"id": "t", "type": "Text", "text": "hi"}],
    }
    payload.update(extra)
    return payload


def _surrogate_payloads():
    yield "fallback_text", _base(fallback_text=f"值{SURROGATE}尾")
    yield "text", _base(components=[{"id": "t", "type": "Text", "text": f"保存{SURROGATE}按钮"}])
    yield "badge_text", _base(components=[{"id": "t", "type": "Badge", "text": f"完成{SURROGATE}"}])
    yield (
        "button_label",
        _base(components=[{"id": "t", "type": "Button", "label": f"取消{SURROGATE}", "action": {"name": "go"}}]),
    )
    yield "stopwatch_label", _base(components=[{"id": "t", "type": "Stopwatch", "label": f"计{SURROGATE}时"}])
    yield (
        "checklist_title",
        _base(components=[{"id": "t", "type": "Checklist", "title": f"清单{SURROGATE}", "items": [{"text": "a"}]}]),
    )
    yield (
        "choice_title",
        _base(
            components=[
                {
                    "id": "t",
                    "type": "ChoiceList",
                    "action": "pick",
                    "items": [{"id": "a", "title": f"选项{SURROGATE}"}],
                }
            ]
        ),
    )
    yield (
        "keyvalue_label",
        _base(components=[{"id": "t", "type": "KeyValue", "items": [{"label": f"标题{SURROGATE}", "value": "v"}]}]),
    )
    yield (
        "keyvalue_value",
        _base(components=[{"id": "t", "type": "KeyValue", "items": [{"label": "标题", "value": f"值{SURROGATE}"}]}]),
    )
    yield "data_value", _base(data={"title": f"值{SURROGATE}"})
    yield "data_nested", _base(data={"row": {"note": f"值{SURROGATE}"}})
    yield (
        "context_value",
        _base(
            components=[
                {
                    "id": "t",
                    "type": "Button",
                    "label": "Go",
                    "action": {"name": "go", "context": {"note": f"值{SURROGATE}"}},
                }
            ]
        ),
    )
    yield (
        "json_escape_high_surrogate",
        json.loads('{"fallback_text":"ok","components":[{"id":"t","type":"Text","text":"\\ud83d"}]}'),
    )


def _control_payloads():
    emoji = "\U0001f600"
    yield (
        "astral_emoji",
        _base(
            components=[
                {"id": "t", "type": "Text", "text": f"保存 {emoji} 完成"},
                {
                    "id": "b",
                    "type": "Button",
                    "label": f"确认 {emoji}",
                    "action": {"name": "go", "context": {"note": f"上下文 {emoji}"}},
                },
            ],
            data={"title": f"数据 {emoji}"},
        ),
    )
    yield "chinese_text", _base(components=[{"id": "t", "type": "Text", "text": "保存并关闭窗口"}])


def _classify(payload):
    try:
        validated = validate_surface_payload(payload, capabilities=CAPS)
    except SurfaceValidationError as exc:
        return "rejected_schema", str(exc)
    except Exception as exc:  # noqa: BLE001 - benchmark records raw validator escapes
        return "raw_exception", type(exc).__name__
    try:
        json.dumps(validated.wire, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except UnicodeEncodeError:
        return "accepted_unserializable", "UnicodeEncodeError"
    return "accepted", ""


def _controls_ok(validated, expected_texts):
    try:
        encoded = json.dumps(validated.wire, ensure_ascii=False, allow_nan=False).encode("utf-8")
        restored = json.loads(encoded.decode("utf-8"))
    except (UnicodeEncodeError, ValueError):
        return False
    return restored == validated.wire and all(
        text in json.dumps(restored, ensure_ascii=False) for text in expected_texts
    )


def run() -> dict:
    malformed = []
    for name, payload in _surrogate_payloads():
        outcome, detail = _classify(payload)
        malformed.append({"case": name, "outcome": outcome, "detail": detail})

    controls = []
    for name, payload in _control_payloads():
        expected = []
        for comp in payload.get("components", []):
            for key in ("text", "label"):
                if isinstance(comp.get(key), str):
                    expected.append(comp[key])
            action = comp.get("action")
            if isinstance(action, dict):
                context = action.get("context")
                if isinstance(context, dict):
                    expected.extend(v for v in context.values() if isinstance(v, str))
            if isinstance(comp.get("items"), list):
                for item in comp["items"]:
                    for key in ("label", "value", "title"):
                        if isinstance(item.get(key), str):
                            expected.append(item[key])
        for value in payload.get("data", {}).values():
            if isinstance(value, str):
                expected.append(value)
        if isinstance(payload.get("fallback_text"), str):
            expected.append(payload["fallback_text"])
        try:
            validated = validate_surface_payload(payload, capabilities=CAPS)
        except Exception as exc:  # noqa: BLE001
            controls.append({"case": name, "outcome": "error", "detail": type(exc).__name__})
            continue
        ok = _controls_ok(validated, expected)
        controls.append({"case": name, "outcome": "preserved" if ok else "broken", "detail": ""})

    return {
        "malformed": malformed,
        "controls": controls,
        "rejected_schema": sum(c["outcome"] == "rejected_schema" for c in malformed),
        "raw_exception": sum(c["outcome"] == "raw_exception" for c in malformed),
        "accepted_unserializable": sum(c["outcome"] == "accepted_unserializable" for c in malformed),
        "accepted": sum(c["outcome"] == "accepted" for c in malformed),
        "controls_preserved": sum(c["outcome"] == "preserved" for c in controls),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="print the full per-case result as JSON")
    args = parser.parse_args()
    result = run()
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(
            f"malformed={len(result['malformed'])} rejected_schema={result['rejected_schema']} "
            f"raw_exception={result['raw_exception']} accepted_unserializable={result['accepted_unserializable']} "
            f"accepted={result['accepted']} controls_preserved={result['controls_preserved']}/{len(result['controls'])}"
        )
        for case in result["malformed"]:
            print(f"  {case['case']}: {case['outcome']} {case['detail']}")
    ok = (
        result["rejected_schema"] == len(result["malformed"])
        and result["raw_exception"] == 0
        and result["accepted_unserializable"] == 0
        and result["accepted"] == 0
        and result["controls_preserved"] == len(result["controls"])
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
