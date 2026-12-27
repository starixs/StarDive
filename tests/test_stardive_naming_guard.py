"""Offline guard enforcing StarDive canonical naming in prompts, tools, UI copy, and ADR."""

from __future__ import annotations

import importlib
import json
import re
from pathlib import Path
from types import ModuleType, SimpleNamespace

from freefall.brain.prompt import SYSTEM_PROMPT as BRAIN_SYSTEM_PROMPT
from freefall.live.qwen_direct import QwenDirectLiveAgent

REPO_ROOT = Path(__file__).resolve().parents[1]
_BANNED_LEGACY_NAME = "sky" + "dive"
_BANNED_RE = re.compile(r"sky[\s_-]*dive", re.IGNORECASE)


def _import_fastbrain_module(submodule: str) -> ModuleType:
    """Resolve `freefall.stardive.<submodule>` after package migration, or legacy path before PR #645 lands."""
    try:
        return importlib.import_module(f"freefall.stardive.{submodule}")
    except ModuleNotFoundError:
        return importlib.import_module(f"freefall.{_BANNED_LEGACY_NAME}.{submodule}")


DEFAULT_SYSTEM_PROMPT: str = _import_fastbrain_module("context").DEFAULT_SYSTEM_PROMPT
_ACT_TOOL: dict = _import_fastbrain_module("adapters.doubao_realtime")._ACT_TOOL


def test_default_system_prompt_uses_stardive_identity() -> None:
    assert DEFAULT_SYSTEM_PROMPT.startswith("You are StarDive, a real-time desktop control agent.")
    assert not _BANNED_RE.search(DEFAULT_SYSTEM_PROMPT)


def test_qwen_direct_runtime_system_prompt_uses_stardive_only() -> None:
    for platform in ("macos", "windows"):
        session = SimpleNamespace(
            platform=platform,
            capabilities=("ui.surface",),
            cfg=SimpleNamespace(data_dir=""),
            can_open=True,
        )
        agent = QwenDirectLiveAgent(
            session,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=SimpleNamespace(),
            db_path=":memory:",
        )
        try:
            prompt = agent._effective_base_prompt()
            assert "You are StarDive, a real-time desktop control agent." in prompt
            assert not _BANNED_RE.search(prompt), f"Legacy name leaked into {platform} prompt"
        finally:
            agent.context.store.close()


def test_brain_system_prompt_has_no_legacy_name() -> None:
    assert "You are StarDive" in BRAIN_SYSTEM_PROMPT
    assert not _BANNED_RE.search(BRAIN_SYSTEM_PROMPT)


def test_doubao_act_tool_schema_uses_stardive_dsl() -> None:
    payload = json.dumps(_ACT_TOOL, ensure_ascii=False)
    assert "StarDive DSL" in payload
    assert not _BANNED_RE.search(payload)


def test_canonical_naming_adr_present() -> None:
    adr_path = REPO_ROOT / "docs" / "adr" / "0004-stardive-naming.md"
    assert adr_path.is_file(), "Missing docs/adr/0004-stardive-naming.md"
    text = adr_path.read_text(encoding="utf-8")
    assert "StarDive" in text
    assert _BANNED_LEGACY_NAME in text.lower()  # documents the retired term explicitly


def test_macos_localized_ui_strings_have_no_legacy_name() -> None:
    app_sources = REPO_ROOT / "app" / "Sources"
    tr_string_re = re.compile(r'\btr\(\s*"([^"]*)"\s*,\s*"([^"]*)"\s*\)')
    leaks: list[str] = []
    for swift_file in sorted(app_sources.rglob("*.swift")):
        content = swift_file.read_text(encoding="utf-8")
        for match in tr_string_re.finditer(content):
            for text in match.groups():
                if _BANNED_RE.search(text):
                    leaks.append(f"{swift_file.relative_to(REPO_ROOT)}: {text}")
    assert not leaks, f"Legacy name found in localized UI copy: {leaks}"
