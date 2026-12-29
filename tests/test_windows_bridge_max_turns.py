"""Windows bridge retires legacy client-side policy and dead task helpers."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

BRIDGE_PATH = Path(__file__).resolve().parents[1] / "clients" / "windows-app" / "bridge.py"

RETIRED_BRIDGE_SYMBOLS = (
    "REFUSAL_DETAILS",
    "live_problem",
    "_clean_options",
    "filter_voice_pcm",
    "first_key_refused",
    "task_args",
    "task_base_url",
    "text_live_provider",
    "local_model",
    "max_turns_notice",
    "record_history_entry",
)


def _load_bridge(monkeypatch):
    stub = SimpleNamespace(
        apps=lambda: [],
        dismissible_dialog=None,
        focus_bound_app=lambda *a, **kw: None,
        prepare_bound_app=lambda *a, **kw: None,
        screens=lambda: [],
        u=SimpleNamespace(),
    )
    monkeypatch.setitem(sys.modules, "native", stub)
    spec = importlib.util.spec_from_file_location("windows_app_bridge", BRIDGE_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_bridge_exposes_no_retired_client_timeout_or_turn_policy_helpers(monkeypatch):
    bridge = _load_bridge(monkeypatch)
    for name in RETIRED_BRIDGE_SYMBOLS:
        assert not hasattr(bridge, name), f"bridge.py still exposes dead symbol {name}"

    source = BRIDGE_PATH.read_text(encoding="utf-8")
    assert '"--seconds"' not in source
    assert '"--island-task"' not in source


def test_bridge_keeps_active_provider_problem_and_history_handlers(monkeypatch):
    bridge = _load_bridge(monkeypatch)
    assert "401" in bridge.problem("Ark HTTP 401", "ark")
    assert callable(bridge.handle_history)
