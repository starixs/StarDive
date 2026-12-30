"""Wave 5 parity tests: all-provider Windows memory, official feedback submit, and OSS chatgpt/fake."""

from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest

from freefall.server import windows_memory

ROOT = Path(__file__).resolve().parents[1]
WINDOWS_APP_DIR = ROOT / "clients" / "windows-app"


def _load_bridge(monkeypatch):
    monkeypatch.syspath_prepend(str(WINDOWS_APP_DIR))
    if "native" not in sys.modules:
        stub = types.ModuleType("native")
        stub.apps = lambda: []
        stub.screens = lambda: []
        stub.dismissible_dialog = lambda *a, **k: False
        stub.focus_bound_app = lambda *a, **k: None
        stub.prepare_bound_app = lambda *a, **k: None
        stub.u = types.SimpleNamespace()
        monkeypatch.setitem(sys.modules, "native", stub)
    if "bridge" in sys.modules:
        return sys.modules["bridge"]
    mod = importlib.import_module("bridge")
    sys.modules.pop("bridge", None)
    monkeypatch.setitem(sys.modules, "bridge", mod)
    return mod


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
        assert snap["preferences"][0] == f"prefer {provider}"
    assert len(windows_memory.Memory("raixis").preferences) == 11

    for bad in ("fake", "", "../escape", "bad/name", "UPPER", None, 123, [], {}):
        with pytest.raises(ValueError):
            windows_memory.Memory(bad)


def test_frontend_rust_and_python_memory_providers_stay_aligned():
    """Python ALLOWED_PROVIDERS, Rust is_memory_provider, and UI app.js isMemoryProvider stay 1:1 aligned."""
    app_js = (WINDOWS_APP_DIR / "ui" / "app.js").read_text(encoding="utf-8")
    session_host_rs = (WINDOWS_APP_DIR / "src-tauri" / "src" / "session_host.rs").read_text(encoding="utf-8")

    assert 'const isMemoryProvider=provider=>provider==="raixis"||provider==="ark";' not in app_js
    assert (
        'const isMemoryProvider=provider=>official?provider==="raixis":'
        '(Boolean(provider)&&Object.hasOwn(providers,provider)&&provider!=="fake");'
    ) in app_js

    for provider in windows_memory.ALLOWED_PROVIDERS:
        assert f'"{provider}"' in session_host_rs, f"missing {provider} in session_host.rs"
        if provider not in ("raixis", "chatgpt"):
            assert f"{provider}:" in app_js or f'"{provider}":' in app_js, f"missing {provider} in app.js providers"


def test_bridge_supports_official_feedback_submit_and_chatgpt_fake_recipients(monkeypatch):
    bridge = _load_bridge(monkeypatch)
    assert "chatgpt" in bridge.RECIPIENTS
    assert "fake" in bridge.RECIPIENTS

    with (
        patch.object(bridge, "is_official_build", return_value=True),
        patch("freefall.raixis_auth.submit_feedback", return_value={"id": "fb-123", "message": "ok"}) as mock_submit,
    ):
        res = bridge.run(
            {
                "op": "feedback_submit",
                "category": "functional",
                "title": "窗口焦点异常",
                "description": "复现步骤说明",
                "email": "user@example.com",
            },
            b"",
        )
        assert res == {"id": "fb-123", "message": "ok"}
        mock_submit.assert_called_once()
        kwargs = mock_submit.call_args.kwargs
        assert kwargs["category"] == "functional"
        assert kwargs["title"] == "窗口焦点异常"
        assert kwargs["description"] == "复现步骤说明"
        assert kwargs["email"] == "user@example.com"

    # Open-source build refuses in-app feedback and directs to GitHub (never hits live API).
    with (
        patch.object(bridge, "is_official_build", return_value=False),
        patch("freefall.raixis_auth.get_access_token", return_value=None),
        patch("freefall.raixis_auth.submit_feedback") as mock_oss_submit,
    ):
        with pytest.raises(bridge.Failure, match="GitHub"):
            bridge.run({"op": "feedback_submit", "title": "t", "description": "d"}, b"")
        mock_oss_submit.assert_not_called()


def test_bridge_memory_allows_oss_providers_and_blocks_non_raixis_on_official(tmp_path, monkeypatch):
    bridge = _load_bridge(monkeypatch)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(windows_memory, "_windows_session_bytes", _fake_dpapi)

    with patch.object(bridge, "is_official_build", return_value=False):
        snap = bridge.run({"op": "memory", "provider": "ollama", "action": "read"}, b"")
        assert snap["enabled"] is True

    with patch.object(bridge, "is_official_build", return_value=True):
        with pytest.raises(bridge.Failure):
            bridge.run({"op": "memory", "provider": "ollama", "action": "read"}, b"")
