"""Validate the independent L2–L4 attestation before any production distribution.

The reviewed candidate, the application signature and the benchmark approval
are distinct. This module has no signing or publishing operation.
"""

from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys

if __package__:
    from .benchmark_gate import ROOT, canonical, check, is_sha, load_contract, read_json, smoke
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from benchmark_gate import ROOT, canonical, check, is_sha, load_contract, read_json, smoke

CONTEXT = b"StarDive-Benchmark-Release/v1\0"
NATIVE = {
    "StarDive-macOS.dmg",
    "StarDive-linux-x86_64.AppImage",
    "StarDive-windows-x64.msi",
    "StarDive-windows-x64.exe",
}
KEY = "STARDIVE_BENCHMARK_TRUSTED_KEY"
RECEIPT = "STARDIVE_BENCHMARK_RECEIPT"
FILE = "STARDIVE_BENCHMARK_RECEIPT_FILE"
LIMIT = 32768


def product_commit():
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    check(is_sha(commit, 40), "missing product commit")
    subprocess.run(["git", "diff", "--quiet", "HEAD", "--"], cwd=ROOT, check=True)
    return commit


def asset_names(version, folder, mode):
    present = {
        p.name
        for p in folder.iterdir()
        if p.name in NATIVE or p.name.startswith("stardive-brain-") and p.name.endswith(".tar.gz")
    }
    archive = f"stardive-brain-{version}.tar.gz"
    if mode == "macos":
        expected = {"StarDive-macOS.dmg"}
    elif mode == "windows":
        expected = {"StarDive-windows-x64.exe"}
    elif mode == "hotfix":
        expected = {archive}
    elif mode == "full":
        expected = NATIVE | ({archive} if archive in present else set())
    elif mode == "mirror":
        expected = {"StarDive-macOS.dmg"}
        if "StarDive-windows-x64.msi" in present:
            expected.add("StarDive-windows-x64.msi")
        check(expected <= present, "missing mirror payload")
        return expected
    else:
        raise ValueError("unknown release type")
    check(present == expected, "incomplete or unexpected candidate files")
    return expected


def subject(folder: Path, version: str, names):
    check(re.fullmatch(r"[0-9]+(?:\.[0-9]+){2,3}", version), "incorrect release version")
    payloads = {}
    for name in sorted(names):
        check(
            name not in payloads and (name in NATIVE or name == f"stardive-brain-{version}.tar.gz"),
            "unknown or duplicated package",
        )
        path = folder / name
        check(path.is_file() and not path.is_symlink() and path.stat().st_size > 0, "missing package or symbolic link")
        with path.open("rb") as stream:
            payloads[name] = hashlib.file_digest(stream, "sha256").hexdigest()
    check(payloads, "empty shipment")
    return dict(repository="starixs/StarDive", commit=product_commit(), version=version, assets=payloads)


def evidence():
    supplied = os.getenv(RECEIPT, "").strip()
    local = os.getenv(FILE, "").strip()
    check(bool(supplied) != bool(local), "provide one independent L2-L4 benchmark receipt")
    if local:
        path = Path(local)
        check(path.is_file() and not path.is_symlink() and path.stat().st_size <= LIMIT, "unreadable approval file")
        supplied = path.read_text(encoding="utf-8")
    check(0 < len(supplied.encode()) <= LIMIT, "empty or oversized approval")
    return read_json(supplied)


def verify(packet, public_key, candidate, contract, *, subset=False):
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    check(is_sha(public_key), "missing independent benchmark reviewer public key")
    check(
        type(packet) is dict and set(packet) == {"body", "signature"} and is_sha(packet["signature"], 128),
        "malformed approval",
    )
    body = packet["body"]
    check(
        type(body) is dict and set(body) == {"schema", "subject", "benchmark", "suite", "levels"},
        "invalid signed fields",
    )
    reviewer = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key))
    try:
        reviewer.verify(bytes.fromhex(packet["signature"]), CONTEXT + canonical(body))
    except InvalidSignature as exc:
        raise ValueError("untrusted independent benchmark approval") from exc
    check(
        body["schema"] == "stardive-release/1"
        and body["benchmark"] == contract["revision"]
        and body["suite"] == contract["suite"],
        "wrong benchmark revision",
    )
    approved = body["subject"]
    check(
        type(approved) is dict and set(approved) == {"repository", "commit", "version", "assets"},
        "invalid candidate identity",
    )
    for field in ("repository", "commit", "version"):
        check(approved[field] == candidate[field], "approval for another product, revision or version")
    check(type(approved["assets"]) is dict and approved["assets"] and candidate["assets"], "missing release assets")
    check(all(is_sha(val) for val in approved["assets"].values()), "invalid artifact digest")
    check(subset or set(approved["assets"]) == set(candidate["assets"]), "unreviewed or missing asset")
    for name, digest in candidate["assets"].items():
        check(approved["assets"].get(name) == digest, "shipped bytes differ from the tested candidate")
    levels = body["levels"]
    check(type(levels) is dict and set(levels) == {"L2", "L3", "L4"}, "missing device, model or user acceptance")
    evidence_hashes = set()
    for name in ("L2", "L3", "L4"):
        row = levels[name]
        policy = contract["plans"][name]
        check(
            set(row)
            == {
                "tasks",
                "repeats",
                "task_digest",
                "screens",
                "screen_digest",
                "screen_observed",
                "screen_receipts",
                "status",
                "platforms",
                "observed",
                "failures",
                "missing",
                "plan",
                "measurements",
                "report",
            },
            "malformed benchmark result",
        )
        check(
            row["status"] == "verified" and row["platforms"] == ["macos", "windows"],
            "unsupported status or missing platform",
        )
        check(
            all(
                type(row[k]) is int
                for k in ("tasks", "repeats", "observed", "failures", "missing", "screens", "screen_observed")
            ),
            "non-integer result",
        )
        check(
            all(row[k] == policy[k] for k in ("tasks", "repeats", "task_digest", "screens", "screen_digest")),
            "wrong frozen task set",
        )
        check(
            row["observed"] == 2 * policy["tasks"] * policy["repeats"] and row["failures"] == row["missing"] == 0,
            "missing or failed acceptance",
        )
        check(
            row["screen_observed"] == 2 * policy["screens"] * policy["repeats"], "incomplete physical screen coverage"
        )
        for field in ("plan", "report", "measurements", "screen_receipts"):
            value = row[field]
            check(is_sha(value) and value not in evidence_hashes, "missing or reused evidence")
            evidence_hashes.add(value)
    return dict(
        commit=candidate["commit"],
        version=candidate["version"],
        verified=["L2", "L3", "L4"],
        assets=sorted(candidate["assets"]),
    )


def authorize(candidate, *, subset=False):
    baseline = load_contract()
    smoke()
    return verify(evidence(), os.getenv(KEY, "").strip(), candidate, baseline, subset=subset)


def require_publication(folder, version, names):
    """Called at the actual upload boundary, also for direct library use."""
    try:
        return authorize(subject(Path(folder), version, names), subset=True)
    except (ValueError, TypeError, KeyError, OSError, ImportError, subprocess.SubprocessError) as exc:
        raise SystemExit(
            "Release blocked: supply verified L2, L3 and L4 evidence for this exact checkout and payload."
        ) from exc


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["describe", "check"])
    parser.add_argument("--dir", required=True, type=Path)
    parser.add_argument("--version", required=True)
    parser.add_argument("--mode", choices=["macos", "windows", "hotfix", "full", "mirror"], required=True)
    parser.add_argument("--subject-file", type=Path)
    args = parser.parse_args(argv)
    try:
        candidate = subject(args.dir, args.version, asset_names(args.version, args.dir, args.mode))
        if args.subject_file:
            with args.subject_file.open("x", encoding="utf8", newline="\n") as output:
                output.write(canonical(candidate).decode() + "\n")
        if args.operation == "describe":
            print(canonical(candidate).decode())
        else:
            print(canonical(authorize(candidate, subset=args.mode == "mirror")).decode())
    except (ValueError, TypeError, KeyError, ImportError, OSError, subprocess.SubprocessError) as exc:
        print(
            f"Release blocked ({type(exc).__name__}). Check candidate files, the independent reviewer key and L2-L4 evidence. See docs/benchmark-release.md.",
            file=sys.stderr,
        )
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
