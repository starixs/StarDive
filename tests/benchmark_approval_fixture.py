"""Throw-away issuer for local publish-boundary tests, never a product observation."""

import copy
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from scripts.ci import benchmark_gate as gate
from scripts.ci import benchmark_release as release


def laboratory_body(candidate):
    contract = gate.load_contract()
    layers = {}
    for name, plan in contract["plans"].items():
        layers[name] = dict(
            **plan,
            status="verified",
            platforms=["macos", "windows"],
            observed=plan["tasks"] * 2 * plan["repeats"],
            screen_observed=plan["screens"] * 2 * plan["repeats"],
            screen_receipts=gate.digest([name, "screens"]),
            failures=0,
            missing=0,
            plan=gate.digest([name, "plan"]),
            measurements=gate.digest([name, "rows"]),
            report=gate.digest([name, "summary"]),
        )
    return dict(
        schema="stardive-release/1",
        benchmark=contract["revision"],
        suite=contract["suite"],
        subject=copy.deepcopy(candidate),
        levels=layers,
    )


def laboratory_sign(body):
    private = Ed25519PrivateKey.generate()
    signed = private.sign(release.CONTEXT + gate.canonical(body))
    return dict(body=body, signature=signed.hex()), private.public_key().public_bytes_raw().hex()


def allow_fixture(monkeypatch, directory, version, names):
    # Tests must not depend on a workstation identity, real key or release receipt.
    monkeypatch.setattr(release, "product_commit", lambda: "0" * 40)
    candidate = release.subject(directory, version, names)
    envelope, public = laboratory_sign(laboratory_body(candidate))
    monkeypatch.delenv(release.FILE, raising=False)
    monkeypatch.setenv(release.KEY, public)
    monkeypatch.setenv(release.RECEIPT, gate.canonical(envelope).decode())
