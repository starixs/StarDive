"""Offline guard verifying Python code, tests, scripts, and docs contain no legacy name."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
_BANNED_RE = re.compile(r"sky[\s_-]*dive", re.IGNORECASE)
_LEGACY_TITLE = "Sky" + "dive"
# The 3 LLM prompt/tool-description lines are updated in the dedicated prompt+ADR PR (#643)
# to respect risk-domain PR splitting; once #643 lands, these 3 lines are also gone.
_PR1_PROMPT_LINE_EXEMPTIONS: dict[str, set[str]] = {
    "src/freefall/stardive/context.py": {
        f"You are {_LEGACY_TITLE}, a real-time desktop control agent.",
    },
    "src/freefall/stardive/adapters/doubao_realtime.py": {
        f'"Execute one or more plain-text {_LEGACY_TITLE} DSL lines on the 0-1000 normalized screen grid "',
        f'"description": "Newline-separated {_LEGACY_TITLE} DSL commands, e.g. \'click 500 500\'",',
    },
}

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
        str(p.relative_to(REPO_ROOT)) for p in _iter_target_files() if _BANNED_RE.search(str(p.relative_to(REPO_ROOT)))
    ]
    assert not bad_paths, f"Legacy name found in paths: {bad_paths[:20]}"


def test_no_legacy_name_in_python_sources_tests_scripts_and_docs() -> None:
    leaks: list[str] = []
    for path in _iter_target_files():
        rel = str(path.relative_to(REPO_ROOT))
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        exempt = _PR1_PROMPT_LINE_EXEMPTIONS.get(rel, set())
        for lineno, line in enumerate(text.splitlines(), 1):
            if _BANNED_RE.search(line) and line.strip() not in exempt:
                leaks.append(f"{rel}:{lineno}: {line.strip()[:120]}")
    assert not leaks, f"Found {len(leaks)} legacy-name hits, first 20:\n" + "\n".join(leaks[:20])
