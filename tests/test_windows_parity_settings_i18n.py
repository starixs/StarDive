"""Wave 5 server parity tests: all-provider Windows memory."""

from __future__ import annotations

from pathlib import Path

import pytest

from freefall.server import windows_memory


def _fake_dpapi(raw: bytes, *, protect: bool = True) -> bytes:
    prefix = b"DPAPI:"
    if protect:
        return prefix + raw
    if not raw.startswith(prefix):
        raise ValueError("bad dpapi")
    return raw[len(prefix) :]


def test_windows_memory_supports_all_real_providers_and_rejects_fake_or_traversal(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(windows_memory, "_windows_session_bytes", _fake_dpapi)

    for provider in (
        "raixis",
        "ark",
        "ollama",
        "openai-compatible",
        "deepseek",
        "bailian",
        "openai",
        "anthropic",
        "gemini",
        "openrouter",
        "chatgpt",
    ):
        store = windows_memory.Memory(provider)
        assert store.enabled is True
        snap = store.update({"action": "add", "text": f"prefer {provider}"})
        assert snap["preferences"] == [f"prefer {provider}"]

    for bad in ("fake", "", "../escape", "bad/name", "UPPER", None, 123, [], {}):
        with pytest.raises(ValueError):
            windows_memory.Memory(bad)
