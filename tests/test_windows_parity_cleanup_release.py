"""Wave 6 parity tests: Windows profile migration, Rust deduplication, #673 update cleanup, and release parity."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TAURI_DIR = ROOT / "clients" / "windows-app" / "src-tauri"
TAURI_SRC = TAURI_DIR / "src"


def test_windows_tauri_identifier_uses_official_production_id():
    conf = json.loads((TAURI_DIR / "tauri.conf.json").read_text(encoding="utf-8"))
    assert conf["identifier"] == "com.starixs.stardive"
    assert "tauri007" not in json.dumps(conf)


def test_windows_production_rust_uses_stardive_profile_and_auto_migrates_legacy():
    brain_rs = (TAURI_SRC / "brain_manager.rs").read_text(encoding="utf-8")
    main_rs = (TAURI_SRC / "main.rs").read_text(encoding="utf-8")

    # Central profile constants and lossless migration helper live in brain_manager.rs.
    assert 'pub const SERVICE_APP_DIR: &str = "StarDive";' in brain_rs
    assert 'pub const LEGACY_SERVICE_APP_DIR: &str = "StarDiveIslandTest007";' in brain_rs
    assert "pub fn migrate_legacy_profile(" in brain_rs
    assert "pub fn default_service_home_dir(" in brain_rs

    # main.rs delegates service_home_dir() to brain_manager::default_service_home_dir()
    # and uses "StarDive" as the active Run key while still migrating legacy "StarDiveIslandTest007".
    assert "brain_manager::default_service_home_dir()" in main_rs
    assert 'const RUN_NAME: &str = "StarDive";' in main_rs
    assert 'const LEGACY_RUN_NAME: &str = "StarDiveIslandTest007";' in main_rs
    assert '.join("StarDiveIslandTest007")' not in main_rs


def test_nsis_uninstaller_cleans_legacy_and_production_run_values():
    nsi = (ROOT / "windows-ui" / "Setup.nsi").read_text(encoding="utf-8")
    for name in ("StarDiveIslandTest007", "StarDive", "${APP_DIR}"):
        assert f'ReadRegStr $1 HKCU "Software\\Microsoft\\Windows\\CurrentVersion\\Run" "{name}"' in nsi
        assert f'DeleteRegValue HKCU "Software\\Microsoft\\Windows\\CurrentVersion\\Run" "{name}"' in nsi


def test_windows_rust_deduplicates_owner_crypto_probe_and_breakaway():
    owner_rs = (ROOT / "clients" / "core" / "src" / "owner.rs").read_text(encoding="utf-8")
    brain_rs = (TAURI_SRC / "brain_manager.rs").read_text(encoding="utf-8")
    main_rs = (TAURI_SRC / "main.rs").read_text(encoding="utf-8")

    # Shared SHA-256 exported from freefall-client-core::owner.
    assert "pub fn sha256(" in owner_rs

    # brain_manager.rs reuses freefall_client_core::owner instead of duplicating BCryptGenRandom,
    # hand-rolled RFC 6455 WS frame parsing, or local SHA-256.
    assert "BCryptGenRandom" not in brain_rs
    assert "fn fill_random_bytes(" not in brain_rs
    assert "fn find_crlf_crlf(" not in brain_rs
    assert "fn sha256(" not in brain_rs
    assert "freefall_client_core::owner::random_hex" in brain_rs
    assert "freefall_client_core::owner::listener" in brain_rs
    assert "freefall_client_core::owner::sha256" in brain_rs

    # main.rs reuses freefall_windows::spawn_breakaway_with instead of duplicating it.
    assert "fn spawn_breakaway_with" not in main_rs
    assert "freefall_windows::" in main_rs and "spawn_breakaway_with" in main_rs


def test_windows_update_cleanup_tracks_post_install_state_and_prunes_stale_installers():
    cleanup_rs = (TAURI_SRC / "update_cleanup.rs").read_text(encoding="utf-8")
    main_rs = (TAURI_SRC / "main.rs").read_text(encoding="utf-8")

    assert "mod update_cleanup;" in main_rs
    assert "record_pending_installer_update" in cleanup_rs
    assert "reclaim_completed_update_artifacts" in cleanup_rs
    assert "update-state.json" in cleanup_rs
    assert "update_cleanup::record_pending_installer_update" in main_rs
    assert "update_cleanup::reclaim_completed_update_artifacts" in main_rs


def test_windows_docs_and_e2e_scripts_reference_production_profile_dir():
    readme = (ROOT / "clients" / "windows-app" / "README.md").read_text(encoding="utf-8")
    synth = (ROOT / "clients" / "windows-app" / "tests" / "synthetic_live.py").read_text(encoding="utf-8")
    webview = (ROOT / "clients" / "windows-app" / "tests" / "webview.cjs").read_text(encoding="utf-8")

    assert r"%LOCALAPPDATA%\StarDive\Service" in readme
    assert "StarDiveIslandTest007" not in synth
    assert "StarDiveIslandTest007" not in webview


def test_release_pipeline_builds_windows_and_macos_together_for_new_versions():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    macos_only = set(pyproject["tool"]["stardive"]["release"]["macos-only"])
    # Only already-declared releases may be exceptions. Validate against the checked-out
    # version, so the next unlisted release still defaults to the full platform matrix.
    current = tuple(map(int, pyproject["project"]["version"].split(".")))
    assert len(current) == 3
    for version in macos_only:
        assert re.fullmatch(r"\d+\.\d+\.\d+", version)
        assert tuple(map(int, version.split("."))) <= current
    assert f"{current[0]}.{current[1]}.{current[2] + 1}" not in macos_only
    wf = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "windows-desktop:" in wf
    assert "if: needs.version.outputs.mode == 'full'" in wf
    assert (
        "needs: [version, dmg, appimage, msi, windows-desktop, hotfix, benchmark-acceptance, publish-hotfix, publish-oss]"
        in wf
    )
