"""Offline guard verifying Python code, tests, scripts, and docs contain no legacy name."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
_BANNED_RE = re.compile(r"sky[\s_-]*dive", re.IGNORECASE)

_SCAN_TARGETS = (
    "src/freefall",
    "tests",
    "scripts",
    "pyproject.toml",
    "DOUBAO.zh-CN.md",
    "SECURITY.md",
    "docs/adr/0002-mac-fastbrain-audio.md",
    "docs/release-notes",
)


def _iter_target_files() -> list[Path]:
    files: list[Path] = []
    for rel in _SCAN_TARGETS:
        p = REPO_ROOT / rel
        if p.is_file():
            files.append(p)
        elif p.is_dir():
            for child in sorted(p.rglob("*")):
                if child.is_file() and "__pycache__" not in child.parts and child.suffix != ".pyc":
                    files.append(child)
    return files


def test_no_legacy_name_in_python_filenames_or_dirs() -> None:
    bad_paths = [
        p.relative_to(REPO_ROOT).as_posix()
        for p in _iter_target_files()
        if _BANNED_RE.search(p.relative_to(REPO_ROOT).as_posix())
    ]
    assert not bad_paths, f"Legacy name found in paths: {bad_paths[:20]}"


def test_no_legacy_name_in_python_sources_tests_scripts_and_docs() -> None:
    leaks: list[str] = []
    for path in _iter_target_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if _BANNED_RE.search(line):
                leaks.append(f"{rel}:{lineno}: {line.strip()[:120]}")
    assert not leaks, f"Found {len(leaks)} legacy-name hits, first 20:\n" + "\n".join(leaks[:20])
