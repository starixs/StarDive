"""Tests for PR 1-B Contract Guard CI workflow, checker script, path detection, and Makefile targets."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
GUARD_SCRIPT = ROOT / "scripts" / "ci" / "check_contract_guard.py"
WORKFLOW_PATH = ROOT / ".github" / "workflows" / "contract-guard.yml"
CI_WORKFLOW_PATH = ROOT / ".github" / "workflows" / "ci.yml"
MAKEFILE_PATH = ROOT / "Makefile"


def _load_script(name: str):
    path = ROOT / "scripts" / "ci" / f"{name}.py"
    assert path.is_file(), f"missing script: {path}"
    spec = importlib.util.spec_from_file_location(f"ci_{name}", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def guard():
    return _load_script("check_contract_guard")


@pytest.fixture(scope="module")
def detect():
    return _load_script("detect_changes")


@pytest.fixture(scope="module")
def gate():
    return _load_script("gate")


def _write_matrix(repo_root: Path, payload: object) -> Path:
    path = repo_root / "protocol" / "client-contract" / "parity_matrix.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _make_valid_matrix(repo_root: Path) -> dict:
    (repo_root / "app" / "Sources" / "FreefallCore").mkdir(parents=True, exist_ok=True)
    (repo_root / "app" / "Sources" / "FreefallCore" / "FinalReviewGate.swift").write_text("", encoding="utf-8")
    (repo_root / "app" / "Tests" / "FreefallCoreTests").mkdir(parents=True, exist_ok=True)
    (repo_root / "app" / "Tests" / "FreefallCoreTests" / "ClientContractTests.swift").write_text("", encoding="utf-8")
    (repo_root / "clients" / "core" / "src").mkdir(parents=True, exist_ok=True)
    (repo_root / "clients" / "core" / "src" / "final_gate.rs").write_text("", encoding="utf-8")
    (repo_root / "clients" / "core" / "tests").mkdir(parents=True, exist_ok=True)
    (repo_root / "clients" / "core" / "tests" / "client_contract.rs").write_text("", encoding="utf-8")
    return {
        "schema": 1,
        "capabilities": [
            {
                "id": "final_review_gate",
                "macos": {
                    "status": "implemented",
                    "code": ["app/Sources/FreefallCore/FinalReviewGate.swift"],
                    "tests": ["app/Tests/FreefallCoreTests/ClientContractTests.swift"],
                },
                "windows": {
                    "status": "implemented",
                    "code": ["clients/core/src/final_gate.rs"],
                    "tests": ["clients/core/tests/client_contract.rs"],
                },
            },
            {
                "id": "platform_pending_example",
                "macos": {
                    "status": "implemented",
                    "code": ["app/Sources/FreefallCore/FinalReviewGate.swift"],
                },
                "windows": {
                    "status": "pending",
                    "reason": "Waiting for Windows shell integration in follow-up PR",
                    "tracking": "#999",
                },
            },
            {
                "id": "macos_only_capability",
                "macos": {
                    "status": "implemented",
                    "code": ["app/Sources/FreefallCore/FinalReviewGate.swift"],
                },
                "windows": {
                    "status": "platform_na",
                    "reason": "macOS-specific system API with no Windows equivalent",
                },
            },
        ],
    }


def _run_cli(args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged = {k: v for k, v in os.environ.items() if k not in ("PR_BODY", "GITHUB_EVENT_NAME", "GITHUB_BASE_REF")}
    if env:
        merged.update(env)
    return subprocess.run(
        [sys.executable, str(GUARD_SCRIPT), *args],
        capture_output=True,
        text=True,
        env=merged,
    )


# ---------------------------------------------------------------------------
# Rule 1 & Rule 2: non-triggering surfaces
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "files",
    [
        ["README.md", "docs/index.md", "docs/safety.md"],
        ["tests/test_client_contract.py", "tests/test_protocol_spec.py"],
        ["app/Tests/FreefallCoreTests/ClientContractTests.swift", "clients/core/tests/client_contract.rs"],
        ["clients/core/src/session/feature_tests.rs"],
        ["scripts/bench_speed.py", "benchmarks/latest.json", "eval/cases.json", "assets/icon.png"],
        ["clients/windows/packaging/build-msi.ps1", "windows-ui/Setup.nsi", "clients/linux/src/lib.rs"],
        ["clients/windows-app/ui/mark.png", "clients/windows-app/ui/wechat-feedback-qr.png"],
        ["clients/windows/src/bin/fixture.rs", "app/Sources/FixtureApp/main.swift"],
    ],
)
def test_non_triggering_paths_pass_without_declarations(guard, tmp_path, files):
    res = guard.evaluate_guard(files=files, pr_body="", repo_root=tmp_path)
    assert res.ok, res.errors


# ---------------------------------------------------------------------------
# Rule 1: Contracted-surface sync
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "contracted_file",
    [
        "protocol/freefall-protocol.v1.json",
        "src/freefall/commands.py",
        "src/freefall/open_links.py",
        "src/freefall/config.py",
        "src/freefall/act/events.py",
        "src/freefall/act/keys.py",
        "src/freefall/safety/gate.py",
        "src/freefall/server/dispatch.py",
        "src/freefall/server/action_approval.py",
        "src/freefall/brain/loop.py",
        "src/freefall/capture/ring.py",
        "src/freefall/server/session.py",
        "src/freefall/server/windows_memory.py",
        "src/freefall/server/__init__.py",
        "src/freefall/live/qwen_direct.py",
        "src/freefall/live/qwen_duplex.py",
        "src/freefall/live/qwen_native_vad.py",
        "src/freefall/stardive/audio_gate.py",
        "src/freefall/stardive/lazy_transport.py",
        "src/freefall/live/seed_trace.py",
        "src/freefall/raixis_auth.py",
        "src/freefall/redact.py",
        "src/freefall/secrets_store.py",
        "src/freefall/hotfix.py",
        "scripts/brain_boot.py",
        "clients/protocol/src/lib.rs",
        "clients/core/src/disclosure.rs",
        "clients/windows/src/win/monitor.rs",
        "clients/brain/gate/src/lib.rs",
        "clients/brain/lines/src/lib.rs",
    ],
)
def test_contracted_surface_without_doc_or_declaration_fails(guard, tmp_path, contracted_file):
    res = guard.evaluate_guard(files=[contracted_file], pr_body="", repo_root=tmp_path)
    assert not res.ok
    joined = "\n".join(res.errors)
    assert contracted_file in joined
    assert "Contract-Impact: none" in joined


def test_contracted_surface_with_contract_doc_passes(guard, tmp_path):
    res = guard.evaluate_guard(
        files=["src/freefall/server/dispatch.py", "docs/design/client-contract.md"],
        pr_body="",
        repo_root=tmp_path,
    )
    assert res.ok, res.errors


def test_contracted_surface_with_contract_fixture_passes(guard, tmp_path):
    res = guard.evaluate_guard(
        files=["src/freefall/act/keys.py", "protocol/client-contract/keys_cases.json"],
        pr_body="",
        repo_root=tmp_path,
    )
    assert res.ok, res.errors


@pytest.mark.parametrize(
    "pr_body",
    [
        "Contract-Impact: none — Internal logging refactor only; wire framing unchanged.",
        "- Contract-Impact: none -- Renamed local helper in dispatch.py without behavior change.",
        "* Contract-Impact: none - Comment cleanup in safety/gate.py only.",
        "Contract-Impact：none：纯内部变量整理，未改动协议字段和错误码",
        "Contract-Impact: none — 无协议字段变更，仅调整日志输出格式",
        "**Contract-Impact**: none — Internal logging refactor only.",
        "- **Contract-Impact**: none — Internal logging refactor only.",
        "- **Contract-Impact:** none — Internal logging refactor only.",
        "**Contract-Impact: none** — Internal logging refactor only.",
        "`Contract-Impact: none` — Internal logging refactor only.",
        "- [x] Contract-Impact: none — Internal logging refactor only.",
        "> Contract-Impact: none — Internal logging refactor only.",
        "Contract-Impact: none – Internal logging refactor only.",
        "Summary\r\n\r\nContract-Impact: none — CRLF body internal refactor only.\r\n",
        "Summary\n\n<!-- Contract-Impact: none — TODO -->\n- Contract-Impact: none: Internal refactor with identical wire schema",
    ],
)
def test_contracted_surface_with_valid_declaration_passes(guard, tmp_path, pr_body):
    res = guard.evaluate_guard(
        files=["src/freefall/server/dispatch.py"],
        pr_body=pr_body,
        repo_root=tmp_path,
    )
    assert res.ok, res.errors


@pytest.mark.parametrize(
    "bad_body",
    [
        "Contract-Impact: none — TODO",
        "Contract-Impact: none — N/A",
        "Contract-Impact: none — none",
        "Contract-Impact: none — TODO: fill in later",
        "Contract-Impact: none — TBD pending review",
        "Contract-Impact: none — N/A / none / TBD",
        "Contract-Impact: none — short",
        "Contract-Impact: none — abc       ",
        "Contract-Impact: none — <explain why unchanged>",
        "Contract-Impact: none — <why no contract/fixture change is needed>.",
        "Contract-Impact: none —— TODO: fill in later",
        "Contract-Impact: none --- TODO: fill in later",
        "Contract-Impact: none :: TODO: fill in later",
        "Contract-Impact: none —— 12345678",
        "Contract-Impact: none — 待补充待补充待补充待补充",
        "Contract-Impact: none — 待补充：后续补写说明",
        "Contract-Impact: none — ----------",
        "Contract-Impact: none — aaaaaaaaaaaa",
        "<!-- Contract-Impact: none — Valid looking reason trapped inside HTML comment -->",
    ],
)
def test_contracted_surface_rejects_placeholder_declarations(guard, tmp_path, bad_body):
    res = guard.evaluate_guard(
        files=["src/freefall/server/dispatch.py"],
        pr_body=bad_body,
        repo_root=tmp_path,
    )
    assert not res.ok, f"expected failure for {bad_body!r}"


# ---------------------------------------------------------------------------
# Rule 2: Bidirectional Mac <-> Windows parity (Scheme A)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mac_file",
    [
        "app/Sources/FreefallApp/SettingsView.swift",
        "app/Sources/FreefallClient/Capture.swift",
        "app/Sources/FreefallCore/Memory.swift",
    ],
)
def test_macos_only_parity_change_fails_without_matrix_or_declaration(guard, tmp_path, mac_file):
    res = guard.evaluate_guard(files=[mac_file], pr_body="", repo_root=tmp_path)
    assert not res.ok
    joined = "\n".join(res.errors)
    assert mac_file in joined
    assert "parity_matrix.json" in joined
    assert "Parity-Impact: none" in joined


@pytest.mark.parametrize(
    "win_file",
    [
        "clients/core/src/runner.rs",
        "clients/windows/src/lib.rs",
        "clients/windows-app/src-tauri/src/island.rs",
        "clients/windows-app/ui/app.js",
    ],
)
def test_windows_only_parity_change_fails_symmetrically(guard, tmp_path, win_file):
    res = guard.evaluate_guard(files=[win_file], pr_body="", repo_root=tmp_path)
    assert not res.ok
    joined = "\n".join(res.errors)
    assert win_file in joined
    assert "parity_matrix.json" in joined
    assert "Parity-Impact: none" in joined


def test_bilateral_mac_and_windows_change_passes_parity(guard, tmp_path):
    res = guard.evaluate_guard(
        files=["app/Sources/FreefallApp/SettingsView.swift", "clients/windows-app/ui/app.js"],
        pr_body="",
        repo_root=tmp_path,
    )
    assert res.ok, res.errors


def test_single_platform_change_with_parity_matrix_update_passes(guard, tmp_path):
    _write_matrix(tmp_path, _make_valid_matrix(tmp_path))
    res = guard.evaluate_guard(
        files=["app/Sources/FreefallApp/SettingsView.swift", "protocol/client-contract/parity_matrix.json"],
        pr_body="",
        repo_root=tmp_path,
    )
    assert res.ok, res.errors


def test_single_platform_change_with_valid_parity_declaration_passes(guard, tmp_path):
    res = guard.evaluate_guard(
        files=["clients/windows-app/src-tauri/src/island.rs"],
        pr_body="- Parity-Impact: none — Pure Win32 HWND z-order helper refactor; UX unchanged.",
        repo_root=tmp_path,
    )
    assert res.ok, res.errors


@pytest.mark.parametrize(
    "bad_body",
    [
        "Parity-Impact: none — TODO",
        "Parity-Impact: none — N/A",
        "Parity-Impact: none — TBD later maybe",
        "<!-- Parity-Impact: none — Hidden in comment so must not pass -->",
    ],
)
def test_single_platform_change_rejects_placeholder_parity_declaration(guard, tmp_path, bad_body):
    res = guard.evaluate_guard(
        files=["app/Sources/FreefallApp/SettingsView.swift"],
        pr_body=bad_body,
        repo_root=tmp_path,
    )
    assert not res.ok


def test_contracted_and_single_platform_file_checks_both_rules(guard, tmp_path):
    # FinalReviewGate.swift is both contracted AND a macOS parity path.
    res = guard.evaluate_guard(
        files=["app/Sources/FreefallCore/FinalReviewGate.swift"],
        pr_body="",
        repo_root=tmp_path,
    )
    assert not res.ok
    joined = "\n".join(res.errors)
    assert "Contract-Impact: none" in joined
    assert "Parity-Impact: none" in joined

    # Providing only Contract-Impact still fails Rule 2.
    res_only_contract = guard.evaluate_guard(
        files=["app/Sources/FreefallCore/FinalReviewGate.swift"],
        pr_body="Contract-Impact: none — Refactored internal helper without changing gate rules.",
        repo_root=tmp_path,
    )
    assert not res_only_contract.ok
    assert "Parity-Impact: none" in "\n".join(res_only_contract.errors)

    # Providing both declarations passes.
    res_both = guard.evaluate_guard(
        files=["app/Sources/FreefallCore/FinalReviewGate.swift"],
        pr_body=(
            "Contract-Impact: none — Refactored internal helper without changing gate rules.\n"
            "Parity-Impact: none — Swift-only internal helper split; behavior identical."
        ),
        repo_root=tmp_path,
    )
    assert res_both.ok, res_both.errors


def test_stardive_cmd_triggers_both_rule1_and_rule2_without_false_positives(guard, tmp_path):
    # clients/windows/packaging/stardive.cmd is contracted AND a Windows parity path.
    assert guard.is_contracted_path("clients/windows/packaging/stardive.cmd")
    assert guard.is_windows_parity_path("clients/windows/packaging/stardive.cmd")
    assert not guard.is_contracted_path("clients/windows/packaging/build-msi.ps1")
    assert not guard.is_windows_parity_path("clients/windows/packaging/build-msi.ps1")

    res = guard.evaluate_guard(
        files=["clients/windows/packaging/stardive.cmd"],
        pr_body="",
        repo_root=tmp_path,
    )
    assert not res.ok
    joined = "\n".join(res.errors)
    assert "Rule 1" in joined
    assert "Rule 2" in joined
    assert "clients/windows/packaging/stardive.cmd" in joined

    # Providing both declarations passes cleanly.
    res_ok = guard.evaluate_guard(
        files=["clients/windows/packaging/stardive.cmd"],
        pr_body=(
            "Contract-Impact: none — Internal batch wrapper quoting adjustment only.\n"
            "Parity-Impact: none — Windows cmd wrapper syntax adjustment; behavior identical."
        ),
        repo_root=tmp_path,
    )
    assert res_ok.ok, res_ok.errors


@pytest.mark.parametrize(
    ("path", "platform_side"),
    [
        ("app/Sources/FreefallCore/OpenTarget.swift", "macos"),
        ("app/Sources/FreefallClient/ApplicationNames.swift", "macos"),
        ("app/Sources/FreefallClient/EventPoster.swift", "macos"),
        ("app/Sources/FreefallClient/KeyboardLayout.swift", "macos"),
        ("clients/windows/src/catalog.rs", "windows"),
        ("clients/windows/src/win/catalog.rs", "windows"),
        ("clients/windows/src/win/launch.rs", "windows"),
    ],
)
def test_open_and_keyboard_fidelity_surfaces_trigger_both_rule1_and_rule2(guard, tmp_path, path, platform_side):
    assert guard.is_contracted_path(path), f"{path} must be in CONTRACTED_EXACT"
    if platform_side == "macos":
        assert guard.is_macos_parity_path(path)
    else:
        assert guard.is_windows_parity_path(path)

    res = guard.evaluate_guard(files=[path], pr_body="", repo_root=tmp_path)
    assert not res.ok
    joined = "\n".join(res.errors)
    assert "Rule 1" in joined, f"{path} must trigger Rule 1: {joined}"
    assert "Rule 2" in joined, f"{path} must trigger Rule 2: {joined}"
    assert path in joined


def test_parity_matrix_only_edit_does_not_satisfy_rule1(guard, tmp_path):
    matrix = _make_valid_matrix(tmp_path)
    (tmp_path / "app" / "Sources" / "FreefallClient").mkdir(parents=True, exist_ok=True)
    (tmp_path / "app" / "Sources" / "FreefallClient" / "ClientSession.swift").write_text("", encoding="utf-8")
    matrix["capabilities"].append(
        {
            "id": "CAP-PROTO-01",
            "macos": {
                "status": "implemented",
                "code": ["app/Sources/FreefallClient/ClientSession.swift"],
            },
            "windows": {
                "status": "implemented",
                "code": ["clients/core/src/final_gate.rs"],
            },
        }
    )
    _write_matrix(tmp_path, matrix)

    # Touching only parity_matrix.json alongside a contracted file MUST fail Rule 1.
    assert not guard.is_contract_spec_path("protocol/client-contract/parity_matrix.json")
    assert guard.is_contract_spec_path("docs/design/client-contract.md")
    assert guard.is_contract_spec_path("protocol/client-contract/keys_cases.json")

    res_fail = guard.evaluate_guard(
        files=[
            "app/Sources/FreefallClient/ClientSession.swift",
            "protocol/client-contract/parity_matrix.json",
        ],
        pr_body="",
        repo_root=tmp_path,
    )
    assert not res_fail.ok
    joined = "\n".join(res_fail.errors)
    assert "Rule 1" in joined
    assert "Rule 2" not in joined

    # Adding Contract-Impact: none — <reason> satisfies Rule 1 while parity_matrix satisfies Rule 2.
    res_decl = guard.evaluate_guard(
        files=[
            "app/Sources/FreefallClient/ClientSession.swift",
            "protocol/client-contract/parity_matrix.json",
        ],
        pr_body="Contract-Impact: none — Internal session bookkeeping refactor without wire change.",
        repo_root=tmp_path,
    )
    assert res_decl.ok, res_decl.errors

    # Updating a behavioral contract fixture (other than parity_matrix.json) satisfies Rule 1.
    res_fixture = guard.evaluate_guard(
        files=[
            "app/Sources/FreefallClient/ClientSession.swift",
            "protocol/client-contract/parity_matrix.json",
            "protocol/client-contract/error_codes.json",
        ],
        pr_body="",
        repo_root=tmp_path,
    )
    assert res_fixture.ok, res_fixture.errors


def test_rule2_capability_level_diff_rejects_noop_and_unrelated_matrix_edits(guard, tmp_path):
    base_matrix = _make_valid_matrix(tmp_path)
    (tmp_path / "app" / "Sources" / "FreefallClient").mkdir(parents=True, exist_ok=True)
    (tmp_path / "app" / "Sources" / "FreefallClient" / "ClientSession.swift").write_text("", encoding="utf-8")
    (tmp_path / "app" / "Sources" / "FreefallApp").mkdir(parents=True, exist_ok=True)
    (tmp_path / "app" / "Sources" / "FreefallApp" / "UnmappedView.swift").write_text("", encoding="utf-8")
    base_matrix["capabilities"].append(
        {
            "id": "CAP-PROTO-01",
            "summary": "Single terminal receipt semantics.",
            "macos": {
                "status": "implemented",
                "code": ["app/Sources/FreefallClient/ClientSession.swift"],
            },
            "windows": {
                "status": "implemented",
                "code": ["clients/core/src/final_gate.rs"],
            },
        }
    )

    pr_body = "Contract-Impact: none — Internal refactor without changing wire behavior."

    # 1. No-op / description-only / whitespace-padding / list-reordering edit to parity_matrix.json fails Rule 2.
    (tmp_path / "app" / "Sources" / "FreefallClient" / "Executor.swift").write_text("", encoding="utf-8")
    base_matrix["capabilities"][-1]["macos"]["code"] = [
        "app/Sources/FreefallClient/ClientSession.swift",
        "app/Sources/FreefallClient/Executor.swift",
    ]
    noop_head = json.loads(json.dumps(base_matrix))
    noop_head["description"] = "Cosmetic top-level description tweak only"
    noop_head["capabilities"][-1]["summary"] = "Single terminal receipt semantics.   "
    noop_head["capabilities"][-1]["macos"]["code"] = [
        "app/Sources/FreefallClient/Executor.swift",
        "app/Sources/FreefallClient/ClientSession.swift",
    ]
    _write_matrix(tmp_path, noop_head)
    res_noop = guard.evaluate_guard(
        files=[
            "app/Sources/FreefallClient/ClientSession.swift",
            "protocol/client-contract/parity_matrix.json",
        ],
        pr_body=pr_body,
        repo_root=tmp_path,
        base_matrix=base_matrix,
        head_matrix=noop_head,
    )
    assert not res_noop.ok
    assert any("Rule 2" in e for e in res_noop.errors)

    # 2. Editing an unrelated capability (final_review_gate) while changing ClientSession.swift fails Rule 2.
    unrelated_head = json.loads(json.dumps(base_matrix))
    unrelated_head["capabilities"][0]["summary"] = "Updated unrelated capability summary"
    _write_matrix(tmp_path, unrelated_head)
    res_unrelated = guard.evaluate_guard(
        files=[
            "app/Sources/FreefallClient/ClientSession.swift",
            "protocol/client-contract/parity_matrix.json",
        ],
        pr_body=pr_body,
        repo_root=tmp_path,
        base_matrix=base_matrix,
        head_matrix=unrelated_head,
    )
    assert not res_unrelated.ok
    joined_unrel = "\n".join(res_unrelated.errors)
    assert "Rule 2" in joined_unrel
    assert "CAP-PROTO-01" in joined_unrel

    # 3. Editing the actually affected capability (CAP-PROTO-01) passes Rule 2!
    affected_head = json.loads(json.dumps(base_matrix))
    affected_head["capabilities"][-1]["windows"] = {
        "status": "pending",
        "reason": "Tracking Windows follow-up parity implementation for receipt update",
        "tracking": "#1001",
    }
    _write_matrix(tmp_path, affected_head)
    res_affected = guard.evaluate_guard(
        files=[
            "app/Sources/FreefallClient/ClientSession.swift",
            "protocol/client-contract/parity_matrix.json",
        ],
        pr_body=pr_body,
        repo_root=tmp_path,
        base_matrix=base_matrix,
        head_matrix=affected_head,
    )
    assert res_affected.ok, res_affected.errors

    # 4. Unmapped single-OS file + whitespace/description-only matrix edit fails Rule 2,
    #    whereas adding/changing a real capability entry passes Rule 2.
    _write_matrix(tmp_path, noop_head)
    res_unmapped_noop = guard.evaluate_guard(
        files=[
            "app/Sources/FreefallApp/UnmappedView.swift",
            "protocol/client-contract/parity_matrix.json",
        ],
        pr_body="",
        repo_root=tmp_path,
        base_matrix=base_matrix,
        head_matrix=noop_head,
    )
    assert not res_unmapped_noop.ok
    assert any("Rule 2" in e for e in res_unmapped_noop.errors)

    mapped_new_head = json.loads(json.dumps(base_matrix))
    mapped_new_head["capabilities"].append(
        {
            "id": "CAP-NEW-01",
            "macos": {
                "status": "implemented",
                "code": ["app/Sources/FreefallApp/UnmappedView.swift"],
            },
            "windows": {
                "status": "pending",
                "reason": "Follow-up PR implements equivalent Windows panel view",
                "tracking": "#1002",
            },
        }
    )
    _write_matrix(tmp_path, mapped_new_head)
    res_unmapped_ok = guard.evaluate_guard(
        files=[
            "app/Sources/FreefallApp/UnmappedView.swift",
            "protocol/client-contract/parity_matrix.json",
        ],
        pr_body="",
        repo_root=tmp_path,
        base_matrix=base_matrix,
        head_matrix=mapped_new_head,
    )
    assert res_unmapped_ok.ok, res_unmapped_ok.errors


# ---------------------------------------------------------------------------
# Rule 3: parity_matrix.json integrity validation
# ---------------------------------------------------------------------------


def test_missing_parity_matrix_skips_rule3_gracefully(guard, tmp_path):
    res = guard.evaluate_guard(files=[], pr_body="", repo_root=tmp_path)
    assert res.ok
    assert any("parity_matrix.json" in note for note in res.notes)


def test_valid_parity_matrix_passes(guard, tmp_path):
    _write_matrix(tmp_path, _make_valid_matrix(tmp_path))
    assert guard.validate_parity_matrix(tmp_path) == []


def test_parity_matrix_rejects_bad_schema_and_empty_capabilities(guard, tmp_path):
    _write_matrix(tmp_path, {"schema": 2, "capabilities": []})
    errs = guard.validate_parity_matrix(tmp_path)
    assert any("schema" in e for e in errs)
    assert any("capabilities" in e for e in errs)

    # Python bool True == 1 must be rejected as schema.
    _write_matrix(tmp_path, {"schema": True, "capabilities": []})
    errs_bool = guard.validate_parity_matrix(tmp_path)
    assert any("schema" in e for e in errs_bool)


def test_parity_matrix_rejects_duplicate_id_and_invalid_status(guard, tmp_path):
    matrix = _make_valid_matrix(tmp_path)
    matrix["capabilities"].append(
        {
            "id": "final_review_gate",
            "macos": {"status": "wip"},
            "windows": {"status": "implemented"},
        }
    )
    _write_matrix(tmp_path, matrix)
    errs = guard.validate_parity_matrix(tmp_path)
    assert any("duplicate" in e.lower() for e in errs)
    assert any("wip" in e for e in errs)


def test_parity_matrix_rejects_pending_without_valid_reason_and_tracking(guard, tmp_path):
    matrix = _make_valid_matrix(tmp_path)
    matrix["capabilities"].append(
        {
            "id": "bad_pending",
            "macos": {"status": "implemented"},
            "windows": {"status": "pending", "reason": "too short", "tracking": "   "},
        }
    )
    matrix["capabilities"].append(
        {
            "id": "placeholder_pending",
            "macos": {"status": "implemented"},
            "windows": {"status": "pending", "reason": "TODO: fill later", "tracking": "TBD"},
        }
    )
    matrix["capabilities"].append(
        {
            "id": "empty_platform_na",
            "macos": {"status": "implemented"},
            "windows": {"status": "platform_na"},
        }
    )
    _write_matrix(tmp_path, matrix)
    errs = guard.validate_parity_matrix(tmp_path)
    assert any("bad_pending" in e and "reason" in e for e in errs)
    assert any("bad_pending" in e and "tracking" in e for e in errs)
    assert any("placeholder_pending" in e and "reason" in e for e in errs)
    assert any("placeholder_pending" in e and "tracking" in e for e in errs)
    assert any("empty_platform_na" in e and "reason" in e for e in errs)


def test_deleting_parity_matrix_fails_rule2_and_rule3(guard, tmp_path):
    # Matrix is in changed files (deleted), so it does not exist on disk.
    res = guard.evaluate_guard(
        files=["app/Sources/FreefallApp/SettingsView.swift", "protocol/client-contract/parity_matrix.json"],
        pr_body="",
        repo_root=tmp_path,
    )
    assert not res.ok
    joined = "\n".join(res.errors)
    assert "Rule 2" in joined
    assert "Rule 3" in joined


def test_contracted_paths_all_exist_in_repository(guard):
    missing_exact = [p for p in sorted(guard.CONTRACTED_EXACT) if not (ROOT / p).is_file()]
    missing_prefixes = [p for p in guard.CONTRACTED_PREFIXES if not (ROOT / p).is_dir()]
    assert missing_exact == [], f"stale CONTRACTED_EXACT entries: {missing_exact}"
    assert missing_prefixes == [], f"stale CONTRACTED_PREFIXES entries: {missing_prefixes}"


def test_parity_matrix_rejects_missing_or_escaping_code_and_test_paths(guard, tmp_path):
    matrix = _make_valid_matrix(tmp_path)
    matrix["capabilities"][0]["macos"]["code"].append("app/Sources/FreefallCore/DoesNotExist.swift")
    matrix["capabilities"][0]["macos"]["code"].append(".")
    matrix["capabilities"][0]["windows"]["tests"].append("../outside.rs")
    matrix["capabilities"][0]["windows"]["tests"].append(r"clients\core\tests\client_contract.rs")
    matrix["capabilities"][0]["windows"]["code"].append(r"C:\absolute\path.rs")
    _write_matrix(tmp_path, matrix)
    errs = guard.validate_parity_matrix(tmp_path)
    assert any("DoesNotExist.swift" in e for e in errs)
    assert any("repo root" in e for e in errs)
    assert any("../outside.rs" in e for e in errs)
    assert any("client_contract.rs" in e and "repo-relative" in e for e in errs)
    assert any("repo-relative" in e and "absolute" in e for e in errs)


def test_parity_matrix_rejects_invalid_json(guard, tmp_path):
    _write_matrix(tmp_path, "{not valid json")
    errs = guard.validate_parity_matrix(tmp_path)
    assert errs and any("JSON" in e or "json" in e for e in errs)


# ---------------------------------------------------------------------------
# CLI & git integration
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("event", ["push", "workflow_dispatch", "local"])
def test_cli_non_pr_event_validates_matrix_and_exits_zero(tmp_path, event):
    _write_matrix(tmp_path, _make_valid_matrix(tmp_path))
    proc = _run_cli(["--event", event, "--repo-root", str(tmp_path)])
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_cli_non_pr_event_fails_when_existing_matrix_is_invalid(tmp_path):
    _write_matrix(tmp_path, {"schema": 99, "capabilities": []})
    proc = _run_cli(["--event", "push", "--repo-root", str(tmp_path)])
    assert proc.returncode == 1


def test_cli_reads_pr_body_from_env_and_file_and_files_from(tmp_path):
    files_list = tmp_path / "changed.txt"
    files_list.write_text("src/freefall/commands.py\n", encoding="utf-8")

    # Fails without PR_BODY
    proc_fail = _run_cli(["--event", "pull_request", "--files-from", str(files_list), "--repo-root", str(tmp_path)])
    assert proc_fail.returncode == 1

    # Passes via PR_BODY env var
    proc_env = _run_cli(
        ["--event", "pull_request", "--files-from", str(files_list), "--repo-root", str(tmp_path)],
        env={"PR_BODY": "Contract-Impact: none — Pure docstring fix in commands.py"},
    )
    assert proc_env.returncode == 0, proc_env.stdout + proc_env.stderr

    # Passes via --pr-body-file
    body_file = tmp_path / "pr_body.md"
    body_file.write_text("Contract-Impact: none — Pure comment wording adjustment\n", encoding="utf-8")
    proc_file = _run_cli(
        [
            "--event",
            "pull_request",
            "--file",
            "src/freefall/commands.py",
            "--pr-body-file",
            str(body_file),
            "--repo-root",
            str(tmp_path),
        ]
    )
    assert proc_file.returncode == 0, proc_file.stdout + proc_file.stderr


def test_cli_git_pr_merge_commit_diff(tmp_path):
    def git(*args: str) -> None:
        subprocess.run(
            ["git", *args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            },
        )

    git("init", "-b", "main")
    (tmp_path / "README.md").write_text("base\n", encoding="utf-8")
    git("add", "README.md")
    git("commit", "-m", "base")

    git("checkout", "-b", "feat")
    (tmp_path / "src" / "freefall").mkdir(parents=True)
    (tmp_path / "src" / "freefall" / "commands.py").write_text("# change\n", encoding="utf-8")
    git("add", "src/freefall/commands.py")
    git("commit", "-m", "touch contracted file")

    git("checkout", "main")
    (tmp_path / "NOTES.md").write_text("main advance\n", encoding="utf-8")
    git("add", "NOTES.md")
    git("commit", "-m", "advance main")

    git("merge", "--no-ff", "feat", "-m", "merge PR")

    proc_fail = _run_cli(["--event", "pull_request", "--repo-root", str(tmp_path)])
    assert proc_fail.returncode == 1
    assert "src/freefall/commands.py" in proc_fail.stdout + proc_fail.stderr

    proc_pass = _run_cli(
        ["--event", "pull_request", "--repo-root", str(tmp_path)],
        env={"PR_BODY": "Contract-Impact: none — Internal comment adjustment only"},
    )
    assert proc_pass.returncode == 0, proc_pass.stdout + proc_pass.stderr

    # Explicit --base / --head also works on local event.
    proc_base_head = _run_cli(["--event", "local", "--base", "HEAD^1", "--head", "HEAD", "--repo-root", str(tmp_path)])
    assert proc_base_head.returncode == 1
    assert "src/freefall/commands.py" in proc_base_head.stdout + proc_base_head.stderr


def test_cli_git_diff_catches_renames_unicode_and_rejects_single_parent_pr_head(guard, tmp_path):
    def git(*args: str) -> None:
        subprocess.run(
            ["git", *args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            },
        )

    git("init", "-b", "main")
    (tmp_path / "src" / "freefall").mkdir(parents=True)
    (tmp_path / "src" / "freefall" / "commands.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "docs").mkdir(parents=True)
    (tmp_path / "docs" / "方案 说明.md").write_text("v1\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "base")

    # Rename contracted file out of CONTRACTED_EXACT and edit a Unicode + spaced filename.
    git("checkout", "-b", "rename-pr")
    git("mv", "src/freefall/commands.py", "src/freefall/commands_renamed.py")
    (tmp_path / "docs" / "方案 说明.md").write_text("v2\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "rename and unicode edit")

    # Single-parent non-merge HEAD without origin/$GITHUB_BASE_REF must fail loudly instead of silently diffing HEAD^1..HEAD.
    proc_single = _run_cli(["--event", "pull_request", "--repo-root", str(tmp_path)])
    assert proc_single.returncode == 1
    assert "Unable to determine PR changed files" in proc_single.stdout + proc_single.stderr

    # Explicit base..head sees BOTH the rename source path and the unescaped Unicode/spaced path.
    paths = guard.changed_paths_from_git(tmp_path, base="main", head="HEAD")
    assert "src/freefall/commands.py" in paths
    assert "src/freefall/commands_renamed.py" in paths
    assert "docs/方案 说明.md" in paths

    # Evaluating the rename commit catches Rule 1 on the original contracted path.
    proc_rename = _run_cli(
        ["--event", "pull_request", "--base", "main", "--head", "HEAD", "--repo-root", str(tmp_path)]
    )
    assert proc_rename.returncode == 1
    assert "src/freefall/commands.py" in proc_rename.stdout + proc_rename.stderr


def test_cli_git_diff_enforces_rule2_capability_matching_for_parity_matrix(tmp_path):
    def git(*args: str) -> None:
        subprocess.run(
            ["git", *args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            },
        )

    git("init", "-b", "main")
    matrix = _make_valid_matrix(tmp_path)
    (tmp_path / "app" / "Sources" / "FreefallClient").mkdir(parents=True, exist_ok=True)
    (tmp_path / "app" / "Sources" / "FreefallClient" / "ClientSession.swift").write_text("// v1\n", encoding="utf-8")
    matrix["capabilities"].append(
        {
            "id": "CAP-PROTO-01",
            "summary": "Single terminal receipt.",
            "macos": {
                "status": "implemented",
                "code": ["app/Sources/FreefallClient/ClientSession.swift"],
            },
            "windows": {
                "status": "implemented",
                "code": ["clients/core/src/final_gate.rs"],
            },
        }
    )
    matrix_path = _write_matrix(tmp_path, matrix)
    git("add", ".")
    git("commit", "-m", "base")

    # Branch 1: edit ClientSession.swift + whitespace-only edit to parity_matrix.json -> MUST fail Rule 2.
    git("checkout", "-b", "noop-matrix")
    (tmp_path / "app" / "Sources" / "FreefallClient" / "ClientSession.swift").write_text("// v2\n", encoding="utf-8")
    matrix_path.write_text(matrix_path.read_text(encoding="utf-8") + "\n\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "noop matrix bypass attempt")

    proc_noop = _run_cli(
        ["--event", "pull_request", "--base", "main", "--head", "HEAD", "--repo-root", str(tmp_path)],
        env={"PR_BODY": "Contract-Impact: none — Internal comment tweak without wire impact."},
    )
    assert proc_noop.returncode == 1
    assert "Rule 2" in proc_noop.stdout + proc_noop.stderr

    # Branch 2: edit ClientSession.swift + update unrelated capability -> MUST fail Rule 2.
    git("checkout", "-b", "unrelated-matrix", "main")
    (tmp_path / "app" / "Sources" / "FreefallClient" / "ClientSession.swift").write_text("// v3\n", encoding="utf-8")
    unrel = json.loads(json.dumps(matrix))
    unrel["capabilities"][0]["summary"] = "Unrelated edit only"
    _write_matrix(tmp_path, unrel)
    git("add", ".")
    git("commit", "-m", "unrelated matrix edit")

    proc_unrel = _run_cli(
        ["--event", "pull_request", "--base", "main", "--head", "HEAD", "--repo-root", str(tmp_path)],
        env={"PR_BODY": "Contract-Impact: none — Internal comment tweak without wire impact."},
    )
    assert proc_unrel.returncode == 1
    assert "Rule 2" in proc_unrel.stdout + proc_unrel.stderr
    assert "CAP-PROTO-01" in proc_unrel.stdout + proc_unrel.stderr

    # Branch 3: edit ClientSession.swift + update affected CAP-PROTO-01 -> MUST pass!
    git("checkout", "-b", "affected-matrix", "main")
    (tmp_path / "app" / "Sources" / "FreefallClient" / "ClientSession.swift").write_text("// v4\n", encoding="utf-8")
    aff = json.loads(json.dumps(matrix))
    aff["capabilities"][-1]["windows"] = {
        "status": "pending",
        "reason": "Windows follow-up PR aligns ClientSession receipt handling",
        "tracking": "#1005",
    }
    _write_matrix(tmp_path, aff)
    git("add", ".")
    git("commit", "-m", "affected capability edit")

    # Without Contract-Impact (or behavioral fixture), Rule 1 MUST still fail!
    proc_no_r1 = _run_cli(
        ["--event", "pull_request", "--base", "main", "--head", "HEAD", "--repo-root", str(tmp_path)],
        env={"PR_BODY": ""},
    )
    assert proc_no_r1.returncode == 1
    assert "Rule 1" in proc_no_r1.stdout + proc_no_r1.stderr
    assert "Rule 2" not in proc_no_r1.stdout + proc_no_r1.stderr

    # With valid Contract-Impact, both Rule 1 and Rule 2 pass!
    proc_ok = _run_cli(
        ["--event", "pull_request", "--base", "main", "--head", "HEAD", "--repo-root", str(tmp_path)],
        env={"PR_BODY": "Contract-Impact: none — Internal comment tweak without wire impact."},
    )
    assert proc_ok.returncode == 0, proc_ok.stdout + proc_ok.stderr

    # Merge-commit PR mode (no --base/--head, matching .github/workflows/contract-guard.yml):
    # merging the no-op matrix branch onto main MUST fail Rule 2 automatically via HEAD^1..HEAD.
    git("checkout", "main")
    git("merge", "--no-ff", "noop-matrix", "-m", "PR merge commit with noop matrix edit")
    proc_merge_noop = _run_cli(
        ["--event", "pull_request", "--repo-root", str(tmp_path)],
        env={"PR_BODY": "Contract-Impact: none — Internal comment tweak without wire impact."},
    )
    assert proc_merge_noop.returncode == 1
    assert "Rule 2" in proc_merge_noop.stdout + proc_merge_noop.stderr


def test_cli_files_flag_splits_commas_and_newlines(tmp_path):
    proc = _run_cli(
        [
            "--event",
            "pull_request",
            "--files",
            "src/freefall/commands.py,docs/design/client-contract.md\nREADME.md",
            "--repo-root",
            str(tmp_path),
        ]
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


# ---------------------------------------------------------------------------
# detect_changes.py updates
# ---------------------------------------------------------------------------


def test_detect_changes_client_contract_doc_triggers_schema_and_ubuntu_python(detect):
    res = detect.classify(["docs/design/client-contract.md"])
    assert res["schema"] is True
    assert [m["name"] for m in res["python_matrix"]] == ["ubuntu"]
    assert res["has_python"] is True
    assert res["has_rust"] is False
    assert res["swift"] is False


def test_detect_changes_client_contract_test_triggers_schema(detect):
    res = detect.classify(["tests/test_client_contract.py"])
    assert res["schema"] is True
    assert [m["name"] for m in res["python_matrix"]] == ["ubuntu"]


def test_detect_changes_ordinary_docs_still_skip_heavy_jobs(detect):
    res = detect.classify(["README.md", "docs/index.md"])
    assert res["schema"] is False
    assert res["has_python"] is False
    assert res["has_rust"] is False
    assert res["swift"] is False


# ---------------------------------------------------------------------------
# .github/workflows/contract-guard.yml policy & hygiene
# ---------------------------------------------------------------------------


def test_contract_guard_workflow_passes_policy_and_security_hygiene(gate):
    assert WORKFLOW_PATH.is_file(), f"missing workflow: {WORKFLOW_PATH}"
    assert gate.workflow_problems(WORKFLOW_PATH) == []

    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "pull_request:" in text
    assert "edited" in text
    assert "github.event.pull_request.state == 'open'" in text
    assert "push:" in text
    assert "workflow_dispatch:" in text
    assert "persist-credentials: false" in text
    assert "PR_BODY:" in text
    assert "github.event.pull_request.body" in text

    # Never interpolate ${{ ... }} inside any run: block (prevents template injection).
    lines = text.splitlines()
    in_run_block = False
    run_indent = 0
    for idx, line in enumerate(lines, start=1):
        stripped = line.lstrip()
        indent = len(line) - len(stripped)
        if in_run_block:
            if stripped and indent <= run_indent:
                in_run_block = False
            else:
                assert "${{" not in line, f"template expression inside run block at line {idx}: {line}"
                continue
        m_run = re.match(r"^(\s*(?:-\s+)?)run:\s*(.*)$", line)
        if m_run:
            tail = m_run.group(2).strip()
            if tail.startswith("|") or tail.startswith(">"):
                in_run_block = True
                run_indent = indent
            else:
                assert "${{" not in tail, f"template expression inside inline run at line {idx}: {line}"

    # Verify pinned action SHAs match ci.yml exactly.
    ci_text = CI_WORKFLOW_PATH.read_text(encoding="utf-8")
    for action in ("actions/checkout", "actions/setup-python", "actions/cache"):
        ci_pins = set(re.findall(rf"{re.escape(action)}@([0-9a-f]{{40}})", ci_text))
        wf_pins = set(re.findall(rf"{re.escape(action)}@([0-9a-f]{{40}})", text))
        assert ci_pins, f"no pinned {action} in ci.yml"
        assert wf_pins == ci_pins, f"{action} SHA mismatch: {wf_pins} != {ci_pins}"


# ---------------------------------------------------------------------------
# Makefile targets
# ---------------------------------------------------------------------------


def test_makefile_has_test_contract_and_updates_protocol_and_schema():
    text = MAKEFILE_PATH.read_text(encoding="utf-8")

    # Extract target blocks.
    def target_block(name: str) -> str:
        m = re.search(rf"(?m)^{re.escape(name)}:[^\n]*\n((?:\t[^\n]*\n|[ \t]*\n)*)", text)
        assert m, f"Makefile target {name!r} not found"
        return m.group(1)

    assert re.search(r"(?m)^\.PHONY:.*\btest-contract\b", text), "test-contract must be .PHONY"

    contract_block = target_block("test-contract")
    assert "tests/test_client_contract.py" in contract_block
    assert "--filter ClientContract" in contract_block
    assert "uname -s" in contract_block and "Darwin" in contract_block
    assert "-p freefall-client-core --test client_contract" in contract_block

    protocol_block = target_block("test-protocol")
    assert "tests/test_protocol_spec.py" in protocol_block
    assert "tests/test_client_contract.py" in protocol_block

    schema_block = target_block("ci-schema")
    assert "tests/test_protocol_spec.py" in schema_block
    assert "tests/test_client_contract.py" in schema_block
