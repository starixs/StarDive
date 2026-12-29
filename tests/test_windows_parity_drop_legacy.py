"""Wave 7 tests: complete removal of legacy Windows SDUI/stdio/timing/WPF dead code."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[1]

LEGACY_FILES = [
    ROOT / "windows-ui" / "DesktopUpdate.py",
    ROOT / "src" / "freefall" / "server" / "windows_ui.py",
    ROOT / "src" / "freefall" / "windows_timing.py",
    ROOT / "clients" / "core" / "src" / "timing.rs",
    ROOT / "clients" / "windows-app" / "tests" / "action_session.py",
    ROOT / "tests" / "test_windows_ui.py",
    ROOT / "tests" / "test_windows_timing.py",
    ROOT / "tests" / "test_windows_live_audio.py",
]

LEGACY_TOKENS = (
    "windows_ui",
    "windows_timing",
    "DesktopUpdate",
    "SDUI ",
    "STARDIVE_TIMELINE",
    "STARDIVE_CONTEXT_PIPE",
)


def test_legacy_modules_and_dead_tests_are_removed():
    still_present = [str(p.relative_to(ROOT)) for p in LEGACY_FILES if p.exists()]
    assert still_present == [], f"legacy files still exist: {still_present}"


def test_production_code_contains_no_legacy_sdui_timing_or_desktop_update_refs():
    roots = [
        ROOT / "src" / "freefall",
        ROOT / "clients" / "core" / "src",
        ROOT / "clients" / "windows" / "src",
        ROOT / "windows-ui",
    ]
    files: list[Path] = [
        ROOT / "clients" / "windows-app" / "bridge.py",
        ROOT / "clients" / "windows-app" / "build.ps1",
    ]
    for base in roots:
        for path in base.rglob("*"):
            if path.is_file() and path.suffix in {".py", ".rs", ".ps1", ".nsi", ".md"}:
                files.append(path)

    hits: list[str] = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        for token in LEGACY_TOKENS:
            if token in text:
                hits.append(f"{path.relative_to(ROOT)}:{token}")
    assert hits == [], f"legacy tokens remain in production code: {hits}"


def test_shared_stt_and_session_replace_windows_ui_helpers():
    stt_py = (ROOT / "src" / "freefall" / "audio" / "stt.py").read_text(encoding="utf-8")
    session_py = (ROOT / "src" / "freefall" / "server" / "session.py").read_text(encoding="utf-8")
    dispatch_py = (ROOT / "src" / "freefall" / "server" / "dispatch.py").read_text(encoding="utf-8")
    cli_py = (ROOT / "src" / "freefall" / "cli.py").read_text(encoding="utf-8")

    assert "async def transcribe_audio(" in stt_py
    assert "async def _prepare_raixis_planner(" in session_py
    assert "self.desktop.send(" not in session_py
    assert "self.desktop.save_context(" not in session_py
    assert "self.desktop.ask_ui(" not in session_py
    assert "self.desktop.show(" not in session_py
    assert "desktop.send(" not in dispatch_py
    assert "windows_ui.start()" not in cli_py


def test_bridge_drops_dead_task_subprocess_runner_and_offline_uses_ws():
    bridge_py = (ROOT / "clients" / "windows-app" / "bridge.py").read_text(encoding="utf-8")
    offline_py = (ROOT / "clients" / "windows-app" / "tests" / "offline.py").read_text(encoding="utf-8")

    assert "class Task:" not in bridge_py
    assert "def transcribe_voice(" not in bridge_py
    assert 'if op == "task":' not in bridge_py
    assert 'if op == "live":' not in bridge_py
    assert 'if op == "voice":' not in bridge_py

    assert "bridge.Task" not in offline_py
    assert "SDUI " not in offline_py
    assert "windows_ui" not in offline_py
    assert "/v1/session" in offline_py


def test_windows_packaging_scripts_drop_legacy_wpf_and_windows_ui_checks():
    pkg_ps1 = (ROOT / "windows-ui" / "package.ps1").read_text(encoding="utf-8")
    setup_nsi = (ROOT / "windows-ui" / "Setup.nsi").read_text(encoding="utf-8")
    build_ps1 = (ROOT / "clients" / "windows-app" / "build.ps1").read_text(encoding="utf-8")

    assert "DesktopUpdate.py" not in pkg_ps1
    assert "windows_ui.py" not in pkg_ps1
    assert "StarDiveIsland.exe" not in setup_nsi
    assert "!else" not in setup_nsi
    assert "0.0.6.0" not in setup_nsi
    assert "windows_ui" not in build_ps1
    # Keep release/rollback safety invariants intact.
    assert "rollback-manifest.txt" in pkg_ps1
    assert "brain-prev" in pkg_ps1
    assert '!define CAPTION_VERSION "' in setup_nsi


def test_modern_windows_ws_desktop_memory_records_without_legacy_desktop_pipe():
    from freefall.config import Config
    from freefall.server.session import Session

    async def run():
        s = Session(Config())
        s.platform = "windows"
        s.owner = True
        s.desktop_memory = MagicMock()
        s.desktop_memory.context.return_value = "remembered"

        assert s.desktop is None
        await s._record_desktop_memory("open calculator")
        s.desktop_memory.record.assert_called_once_with("open calculator")
        assert s.memory == "remembered"

    asyncio.run(run())
