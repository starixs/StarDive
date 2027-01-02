"""Offline admission, cross-window ordering and last-mile release authorization."""

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchmark_checkout import stage_benchmark_checkout
from benchmark_approval_fixture import allow_fixture, laboratory_body, laboratory_sign
from scripts import upload_oss
from scripts.ci import benchmark_gate as smoke
from scripts.ci import benchmark_release as gate

ROOT = Path(__file__).resolve().parents[1]
DMG = "StarDive-macOS.dmg"
MSI = "StarDive-windows-x64.msi"
EXE = "StarDive-windows-x64.exe"
BRAIN = "stardive-brain-1.2.3.4.tar.gz"


@pytest.fixture
def candidate(tmp_path, monkeypatch):
    monkeypatch.setattr(gate, "product_commit", lambda: "1" * 40)
    for key in (gate.KEY, gate.RECEIPT, gate.FILE):
        monkeypatch.delenv(key, raising=False)
    (tmp_path / DMG).write_bytes(b"test-only application")
    return gate.subject(tmp_path, "1.2.3", [DMG])


def test_staged_packaging_smoke_is_self_contained_and_fails_closed(tmp_path):
    staged = tmp_path / "staged [2026]"
    stage_benchmark_checkout(staged)
    gate_file = staged / "scripts/ci/benchmark_gate.py"
    projection = staged / "scripts/ci/benchmark/observations.json"
    installed = smoke.DATA / "observations.json"
    assert not projection.samefile(installed) and not gate_file.is_symlink()
    # -X utf8 keeps the isolated child's stdio UTF-8 regardless of the OS locale, and the
    # parent decodes UTF-8 explicitly so localized error paths round-trip on every platform.
    command = [sys.executable, "-I", "-B", "-S", "-X", "utf8", str(gate_file), "smoke"]

    def run():
        return subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", timeout=20)

    correct = run()
    assert correct.returncode == 0, correct.stderr
    assert json.loads(correct.stdout)["revision"] == smoke.load_contract()["revision"]
    projection.write_bytes(projection.read_bytes() + b" ")
    changed = run()
    assert changed.returncode == 1 and "changed benchmark projection" in changed.stderr
    projection.unlink()
    missing = run()
    assert missing.returncode == 1 and "Benchmark smoke blocked" in missing.stderr


def test_offline_projection_matches_the_declared_program():
    actual = smoke.smoke()
    assert actual["scope"] == "offline-L0-L1"
    assert actual["original"] >= 1000 and actual["components"] == 18
    assert actual["decisions"] == 8 and actual["release"] is False
    assert actual["windows"] == dict(profiles=32, instances=120, changes=672)
    assert actual["displays"] == dict(profiles=41, layouts=16, goals=7, cases=4080, obscured=1275, reflow=2, moved=765)


@pytest.mark.parametrize("geometry", [(1800, 1125), (1707, 1067), (1280, 1200), (2560, 1600)])
def test_replaying_the_same_number_of_samples_cannot_hide_a_missing_desktop(geometry):
    document = smoke.load_contract()
    item = next(
        profile
        for profile in document["display_profiles"]
        if tuple(profile["raster"]) == geometry and profile["browser_dpr"] == 1 and profile["zoom"] == 100
    )
    item["raster"][1] += 1
    with pytest.raises(ValueError, match="missing unscaled web desktop size"):
        smoke.replay_displays(document)


@pytest.mark.parametrize(
    "fault", ["occlusion", "duplicate", "point", "bounds", "scale", "evidence", "layout", "goal", "density"]
)
def test_every_screen_receipt_is_rechecked(fault):
    d = smoke.load_contract()
    row = next(v for v in d["screens"] if ".sliver.web" in v[0])
    if fault == "occlusion":
        row[4] = 1
    if fault == "duplicate":
        d["screens"][-1] = row
    if fault == "point":
        row[2][1] += 6
    if fault == "bounds":
        row[1][2] = 0
    if fault == "scale":
        row[3] += 1
    if fault == "evidence":
        row[5] = ""
    if fault == "layout":
        d["display_layouts"].remove("covered")
    if fault == "goal":
        del d["display_goals"]["sheet"]
    if fault == "density":
        d["display_profiles"][0] = d["display_profiles"][-1]
    with pytest.raises(ValueError):
        smoke.replay_displays(d)


@pytest.mark.parametrize("missing", ["job", "kind", "scope", "prior", "digest", "level", "duplicate"])
def test_catalogue_gaps_fail_closed(missing):
    d = smoke.load_contract()
    if missing == "job":
        d["tasks"].pop()
    if missing == "kind":
        d["tasks"][0]["kind"] = "agent"
    if missing == "scope":
        d["scopes"].popitem()
    if missing == "prior":
        d["prior"].pop("U04")
    if missing == "digest":
        d["tasks"][0]["receipt"] = ""
    if missing == "level":
        d["plans"].pop("L4")
    if missing == "duplicate":
        d["tasks"].append(d["tasks"][0])
    with pytest.raises(ValueError):
        smoke.verify_plan(d)


def test_external_ledger_is_pinned(tmp_path):
    for name in ("pin.json", "observations.json"):
        (tmp_path / name).write_bytes((smoke.DATA / name).read_bytes())
    with (tmp_path / "observations.json").open("ab") as f:
        f.write(b" ")
    with pytest.raises(ValueError, match="changed benchmark"):
        smoke.load_contract(tmp_path)
    for data in ('{"L2":1,"L2":0}', "NaN", "1e999"):
        with pytest.raises(ValueError):
            smoke.read_json(data)


@pytest.mark.parametrize(
    "fault", ["identity", "stop", "old", "hold", "paint", "source", "final", "order", "serial", "duplicate"]
)
def test_recompute_checks_instead_of_trusting_recorded_verdict(fault):
    d = smoke.load_contract()
    profile = {"stop": "stop", "old": "revise", "hold": "take", "paint": "take"}.get(fault, "baseline")
    original = next(m for m in d["windows"] if m["label"] == "shared-4-" + profile)
    lane = original["lanes"][original["selected"] - 1]
    events = lane["events"]
    if fault == "identity":
        events[1]["lane"] = 42
    if fault == "stop":
        events.append(events[0].copy())
    if fault == "old":
        events[-1]["revision"] = 1
    if fault == "hold":
        events[3]["op"] = "resume"
    if fault == "paint":
        events[3]["frame"] = events[2]["frame"]
    if fault == "source":
        lane["files_intact"] = False
    if fault == "final":
        events.pop()
    if fault == "order":
        events[-1]["sent"] = 0
    if fault == "serial":
        for e in events:
            for k in ("sent", "observed", "at"):
                e[k] += 10**10
        original["end"] += 10**10
    if fault == "duplicate":
        d["windows"].append(original)
    d["window_digest"] = smoke.digest(d["windows"])
    with pytest.raises(ValueError):
        smoke.replay_windows(d)


def test_unsigned_summary_or_missing_key_never_grants_approval(candidate, monkeypatch, tmp_path):
    with pytest.raises(ValueError):
        gate.authorize(candidate)
    monkeypatch.setenv(gate.RECEIPT, '{"ok":true}')
    with pytest.raises(ValueError):
        gate.authorize(candidate)
    monkeypatch.setenv(gate.KEY, "f" * 64)
    with pytest.raises(ValueError):
        gate.authorize(candidate)
    monkeypatch.setenv(gate.FILE, str(tmp_path / "another"))
    with pytest.raises(ValueError, match="one independent"):
        gate.evidence()


@pytest.mark.parametrize("level", ["L2", "L3", "L4"])
@pytest.mark.parametrize(
    "failure",
    [
        "absent",
        "skipped",
        "missing",
        "downgrade",
        "failed",
        "truncated",
        "platform",
        "task_set",
        "repeated",
        "self_score",
        "screens",
        "screen_plan",
        "screen_proof",
        "screen_count",
        "screen_reuse",
        "short",
    ],
)
def test_even_a_correct_signature_cannot_approve_incomplete_evidence(candidate, level, failure):
    body = laboratory_body(candidate)
    row = body["levels"][level]
    if failure == "screens":
        row["screen_observed"] -= 1
    if failure == "screen_plan":
        row["screen_digest"] = "b" * 64
    if failure == "screen_proof":
        del row["screen_receipts"]
    if failure == "screen_reuse":
        row["screen_receipts"] = row["measurements"]
    if failure == "screen_count":
        row["screens"] = False
    if failure == "absent":
        del body["levels"][level]
    if failure == "skipped":
        row["status"] = "not_run"
    if failure == "missing":
        row["missing"] = 1
    if failure == "downgrade":
        row["repeats"] = False
    if failure == "failed":
        row["failures"] = 1
    if failure == "truncated":
        row["observed"] -= 1
    if failure == "platform":
        row["platforms"] = ["macos"]
    if failure == "task_set":
        row["task_digest"] = "f" * 64
    if failure == "repeated":
        row["measurements"] = row["plan"]
    if failure == "self_score":
        row["claimed"] = True
    if failure == "short":
        row["report"] = ""
    packet, key = laboratory_sign(body)
    with pytest.raises(ValueError):
        gate.verify(packet, key, candidate, smoke.load_contract())


@pytest.mark.parametrize(
    "field", ["version", "commit", "artifacts", "revision", "suite", "repo", "shape", "wrong-key", "altered-body"]
)
def test_proof_is_bound_to_both_trees_and_the_candidate(candidate, field):
    body = laboratory_body(candidate)
    data = body["subject"]
    if field == "version":
        data["version"] = "9.9.9"
    if field == "commit":
        data["commit"] = "9" * 40
    if field == "artifacts":
        data["assets"][DMG] = "9" * 64
    if field == "revision":
        body["benchmark"] = "9" * 40
    if field == "suite":
        body["suite"] = "9" * 64
    if field == "repo":
        data["repository"] = "other"
    if field == "shape":
        body["schema"] = "draft"
    packet, key = laboratory_sign(body)
    if field == "wrong-key":
        _, key = laboratory_sign(body)
    if field == "altered-body":
        packet["body"]["levels"]["L4"]["plan"] = "0" * 64
    with pytest.raises(ValueError):
        gate.verify(packet, key, candidate, smoke.load_contract())


def test_only_same_bytes_can_be_promoted(candidate, tmp_path, monkeypatch):
    packet, pub = laboratory_sign(laboratory_body(candidate))
    monkeypatch.setenv(gate.KEY, pub)
    path = tmp_path / "approval.json"
    path.write_bytes(smoke.canonical(packet))
    monkeypatch.setenv(gate.FILE, str(path))
    assert gate.authorize(candidate)["verified"] == ["L2", "L3", "L4"]
    assert gate.main(["check", "--dir", str(tmp_path), "--mode", "macos", "--version", "1.2.3"]) == 0
    (tmp_path / DMG).write_bytes(b"different package")
    with pytest.raises(SystemExit, match="blocked"):
        gate.require_publication(tmp_path, "1.2.3", [DMG])
    assert gate.main(["check", "--dir", str(tmp_path), "--mode", "macos", "--version", "1.2.3"]) != 0


def test_candidate_material_can_be_examined_without_authorizing_any_release(candidate, tmp_path):
    args = ["--dir", str(tmp_path), "--mode", "macos", "--version", "1.2.3"]
    marker = tmp_path / "candidate.json"
    assert gate.main(["describe", *args, "--subject-file", str(marker)]) == 0
    assert json.loads(marker.read_bytes()) == candidate
    assert gate.main(["check", *args]) != 0
    with pytest.raises(ValueError):
        gate.asset_names("1.2.3", tmp_path, "full")


def test_complete_and_partial_delivery_bindings(tmp_path, monkeypatch):
    files = gate.NATIVE | {BRAIN}
    for name in files:
        (tmp_path / name).write_bytes(name.encode())
    allow_fixture(monkeypatch, tmp_path, "1.2.3.4", files)
    assert set(gate.asset_names("1.2.3.4", tmp_path, "full")) == files
    approved = gate.require_publication(tmp_path, "1.2.3.4", [DMG, MSI])
    assert set(approved["assets"]) == {DMG, MSI}
    with pytest.raises(ValueError):
        gate.authorize(gate.subject(tmp_path, "1.2.3.4", [DMG]))
    with pytest.raises(SystemExit):
        gate.require_publication(tmp_path, "1.2.3.5", [BRAIN])
    (tmp_path / BRAIN).write_bytes(b"changed")
    with pytest.raises(SystemExit):
        gate.require_publication(tmp_path, "1.2.3.4", [BRAIN])
    for names in ([], ["../other"], [DMG, DMG]):
        with pytest.raises(ValueError):
            gate.subject(tmp_path, "1.2.3.4", names)


@pytest.mark.parametrize("hotfix", [True, False])
def test_direct_publication_requires_evidence_before_any_remote_operation(tmp_path, monkeypatch, hotfix):
    monkeypatch.setattr(gate, "product_commit", lambda: "b" * 40)
    for key in (gate.KEY, gate.RECEIPT, gate.FILE):
        monkeypatch.delenv(key, raising=False)
    name = BRAIN if hotfix else DMG
    asset = tmp_path / name
    asset.write_bytes(b"temporary fixture")
    entry = dict(version="1.2.3.4", asset=name, assets=[name])
    fake = SimpleNamespace(verify_dir=lambda *a, **k: entry, verify_hotfix_dir=lambda *a, **k: entry)
    monkeypatch.setattr(upload_oss, "_load_signer", lambda: fake)
    monkeypatch.setattr(
        upload_oss,
        "hotfix_upload_plan" if hotfix else "upload_plan",
        lambda *a, **k: ("v1.2.3.4", [(asset, "key", "type", "ttl")]),
    )

    def forbid(*args, **kwargs):
        pytest.fail("no live read or write may precede the release check")

    monkeypatch.setattr(upload_oss, "fetch_live_manifest", forbid)
    monkeypatch.setattr(upload_oss.http.client, "HTTPSConnection", forbid)
    monkeypatch.setattr(upload_oss.http.client, "HTTPConnection", forbid)
    publish = upload_oss.publish_hotfix_dir if hotfix else upload_oss.publish_dir
    with pytest.raises(SystemExit, match="L2, L3 and L4"):
        publish(tmp_path, access_key_id="unused", access_key_secret="unused")


def test_every_delivery_path_has_a_hard_precondition():
    text = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf8")
    archive = text.split("\n  hotfix:", 1)[1].split("\n  dmg:", 1)[0]
    assert "upload_oss.py" not in archive
    assert "release-hotfix" in archive
    assert (
        "benchmark_release.py check" in text.split("\n  benchmark-acceptance:", 1)[1].split("\n  publish-hotfix:", 1)[0]
    )
    for name in ("publish-oss", "publish-hotfix", "release"):
        block = text.split(f"\n  {name}:\n", 1)[1].split("\n    runs-on:", 1)[0]
        assert "benchmark-acceptance" in block.split("    if:")[0]
        assert "needs.benchmark-acceptance.result == 'success'" in block
    shell = (ROOT / "scripts/publish_oss.sh").read_text()
    assert shell.index('benchmark_release.py" check') < shell.index("run_oss cp")
    windows = (ROOT / ".github/workflows/windows-desktop.yml").read_text(encoding="utf8")
    assert (
        windows.index("benchmark_release.py check")
        < windows.index("scripts/upload_oss.py")
        < windows.rindex("benchmark_release.py check")
        < windows.index("draft       = $false")
    )
    assert "Draft contains unreviewed assets" in windows
    assert "make bench-check" in (ROOT / ".github/workflows/benchmark.yml").read_text(encoding="utf8")
    assert "make bench-check" in (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf8")
    for name in (
        "scripts/build_dmg.sh",
        "clients/windows/packaging/build-msi.ps1",
        "clients/windows-app/build.ps1",
        "windows-ui/package.ps1",
        "clients/linux/packaging/build-appimage.sh",
        "scripts/sign_update_manifest.py",
    ):
        assert "benchmark_gate.py" in (ROOT / name).read_text(encoding="utf8")
