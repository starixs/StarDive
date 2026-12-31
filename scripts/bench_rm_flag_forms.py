"""Measure the safety gate's hard-deny coverage of rm's separated and long flags.

Also times `SafetyGate.text_rules` at the 2,000-character type cap on an
adversarial chain of options that never becomes recursive+force.
"""

from __future__ import annotations

import argparse
import json
import time

from freefall.safety.gate import SafetyGate


def cases() -> list[dict]:
    destructive = [
        "rm -r -f /tmp/build",
        "rm -f -r build",
        "rm -R -F build",
        "rm -r -v -f build",
        "rm -v -r -f -i build",
        "rm --recursive --force build",
        "rm --force --recursive build",
        "rm -r --force build",
        "rm --recursive -f build",
        "rm -f --recursive build",
        "echo hi && rm -r -f /tmp/x",
        "true; rm -f -R ./cache",
        "/bin/rm -r -f /tmp/x",
        "command rm -R --force /var/tmp/x",
        "rm -i -r -f build",
    ]
    combined = [
        "rm -rf /tmp/x",
        "rm -fr /tmp/x",
        "rm -Rf /tmp/x",
    ]
    safe = [
        "rm -r build",
        "rm -f tmp.log",
        "rm --recursive build",
        "rm --force tmp.log",
        "rm -r -- -f",
        "rm build.txt",
        "rm -r -i build",
        "perform -r -f",
        "please format the report",
    ]
    return (
        [{"group": "destructive", "text": text, "expect_deny": True} for text in destructive]
        + [{"group": "combined", "text": text, "expect_deny": True} for text in combined]
        + [{"group": "safe", "text": text, "expect_deny": False} for text in safe]
    )


def run() -> dict:
    # Match tests/test_gate_rm_flag_forms.py on every runner. Windows has
    # additional shell rules, so its negative controls are a different suite.
    gate = SafetyGate(platform="macos")
    results = []
    for case in cases():
        verdict = gate.text_rules(case["text"])
        denied = verdict is not None and verdict.action == "deny"
        if case["expect_deny"]:
            outcome = "denied" if denied else "missed"
        else:
            outcome = "flagged" if denied else "allowed"
        results.append(
            dict(
                case,
                action=verdict.action if verdict is not None else None,
                outcome=outcome,
            )
        )

    def count(group: str, outcome: str) -> int:
        return sum(r["group"] == group and r["outcome"] == outcome for r in results)

    adversarial = "rm " + "-v " * 664 + "build"
    began = time.perf_counter()
    verdict = gate.text_rules(adversarial)
    elapsed_ms = round((time.perf_counter() - began) * 1000.0, 3)
    return dict(
        platform=gate.platform,
        cases=len(results),
        destructive_denied=count("destructive", "denied"),
        destructive_missed=count("destructive", "missed"),
        combined_denied=count("combined", "denied"),
        safe_allowed=count("safe", "allowed"),
        safe_flagged=count("safe", "flagged"),
        adversarial_chars=len(adversarial),
        adversarial_denied=verdict is not None and verdict.action == "deny",
        adversarial_ms=elapsed_ms,
        results=results,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    data = run()
    print(json.dumps(data, ensure_ascii=False, indent=2))
    if not data["results"]:
        return 2
    return int(data["adversarial_denied"] or any((r["action"] == "deny") != r["expect_deny"] for r in data["results"]))


if __name__ == "__main__":
    raise SystemExit(main())
