"""Offline tests for the privacy-safe desktop activation funnel client and CLI."""

from __future__ import annotations

import json
import time

import httpx
import pytest

from freefall import raixis_auth
from freefall.cli import main


class _MemStore:
    def __init__(self, session: raixis_auth.RaixisSession | None = None):
        self.session = session

    def load(self) -> raixis_auth.RaixisSession | None:
        return self.session

    def save(self, session: raixis_auth.RaixisSession) -> None:
        self.session = session

    def clear(self) -> None:
        self.session = None


def test_report_activation_funnel_posts_minimal_payload_and_headers():
    seen: list[tuple[str, dict[str, str], dict[str, object]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), dict(request.headers), json.loads(request.content.decode("utf-8"))))
        return httpx.Response(200, json={"ok": True, "stage": "first_command_sent", "recorded": True})

    res = raixis_auth.report_activation_funnel(
        "first_command_sent",
        mode="drive",
        access_token="valid_tok",
        api_base_url="https://api.raixis.example",
        transport=httpx.MockTransport(handler),
    )
    assert res == {"ok": True, "stage": "first_command_sent", "recorded": True}
    assert len(seen) == 1
    url, headers, body = seen[0]
    assert url == "https://api.raixis.example/api/seeddive/v1/funnel"
    assert headers["authorization"] == "Bearer valid_tok"
    assert "x-stardive-version" in headers
    assert body == {"stage": "first_command_sent", "mode": "drive"}


def test_report_activation_funnel_refreshes_on_401():
    store = _MemStore(
        raixis_auth.RaixisSession(
            access_token="stale_tok",
            refresh_token="refresh_123",
            expires_at=time.time() + 600,
        )
    )
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/api/seeddive/v1/funnel":
            if request.headers.get("authorization") == "Bearer stale_tok":
                return httpx.Response(401, json={"detail": "expired"})
            assert request.headers.get("authorization") == "Bearer fresh_tok"
            return httpx.Response(200, json={"ok": True, "stage": "share_selected", "recorded": True})
        if request.url.path == "/api/auth/refresh":
            return httpx.Response(
                200,
                json={"access_token": "fresh_tok", "refresh_token": "refresh_456", "expires_in": 3600},
            )
        return httpx.Response(404)

    res = raixis_auth.report_activation_funnel(
        "share_selected",
        store=store,
        api_base_url="https://api.raixis.example",
        transport=httpx.MockTransport(handler),
        use_env_token=False,
    )
    assert res == {"ok": True, "stage": "share_selected", "recorded": True}
    assert calls == ["/api/seeddive/v1/funnel", "/api/auth/refresh", "/api/seeddive/v1/funnel"]
    assert store.session is not None and store.session.access_token == "fresh_tok"


@pytest.mark.parametrize(
    ("stage", "mode"),
    [
        ("unknown_stage", None),
        ("", None),
        ("first_command_sent", "readonly"),
    ],
)
def test_report_activation_funnel_rejects_invalid_inputs(stage, mode):
    with pytest.raises(ValueError):
        raixis_auth.report_activation_funnel(
            stage,
            mode=mode,
            access_token="valid_tok",
            api_base_url="https://api.raixis.example",
        )


def test_cli_funnel_subcommand_json(monkeypatch, capsys):
    captured: list[tuple[str, str | None]] = []

    def fake_report(stage: str, *, mode: str | None = None, **kwargs):
        captured.append((stage, mode))
        return {"ok": True, "stage": stage, "recorded": True}

    monkeypatch.setattr(raixis_auth, "report_activation_funnel", fake_report)
    code = main(["funnel", "permissions_granted", "--mode", "background", "--json"])
    assert code == 0
    assert captured == [("permissions_granted", "background")]
    parsed = json.loads(capsys.readouterr().out)
    assert parsed == {"ok": True, "stage": "permissions_granted", "recorded": True}


def test_windows_bridge_funnel_waits_for_completion_and_deduplicates(tmp_path, monkeypatch, official_build):
    import importlib.util
    import sys
    import types
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    bridge_path = root / "clients" / "windows-app" / "bridge.py"
    # Provide a minimal stub for Windows-only `native` so bridge.py can be imported on macOS/Linux.
    fake_native = types.ModuleType("native")
    for name in ("apps", "dismissible_dialog", "focus_bound_app", "prepare_bound_app", "screens", "u"):
        setattr(fake_native, name, object())
    monkeypatch.setitem(sys.modules, "native", fake_native)
    spec = importlib.util.spec_from_file_location("win_bridge_funnel_test", bridge_path)
    assert spec is not None and spec.loader is not None
    bridge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bridge)

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    session = types.SimpleNamespace(user_id="123", email=None, access_token="fixture")
    monkeypatch.setattr(raixis_auth, "default_store", lambda: types.SimpleNamespace(load=lambda: session))
    monkeypatch.setattr(raixis_auth, "get_access_token", lambda **kw: session.access_token)
    key = bridge._profile({"user_id": session.user_id})["funnelKey"]
    req = {"op": "funnel", "stage": "share_selected", "mode": "drive", "accountKey": key}

    calls: list[tuple[str, str | None]] = []

    def slow_report(stage: str, *, mode: str | None = None, timeout: float = 5.0, **kwargs):
        time.sleep(0.05)
        calls.append((stage, mode))
        return {"ok": True, "stage": stage, "recorded": True}

    monkeypatch.setattr(raixis_auth, "report_activation_funnel", slow_report)

    monkeypatch.setenv("STARDIVE_EDITION", "opensource")
    with pytest.raises(bridge.Failure, match="开源自编译版"):
        bridge.run(req)
    assert calls == []

    monkeypatch.setenv("STARDIVE_EDITION", "official")
    res1 = bridge.run(req)
    assert res1 == {"ok": True, "stage": "share_selected", "reported": True}
    assert calls == [("share_selected", "drive")]
    assert (tmp_path / ".stardive" / "funnel" / key / "share_selected").read_bytes() == b""

    # Second call for the same stage is deduplicated without hitting network again.
    res2 = bridge.run(req)
    assert res2 == {"ok": True, "stage": "share_selected", "reported": True}
    assert calls == [("share_selected", "drive")]

    # Verify Tauri main.rs allows `funnel` without claiming the exclusive global task slot.
    main_rs = (root / "clients/windows-app/src-tauri/src/main.rs").read_text(encoding="utf-8")
    assert main_rs.count('| "funnel"') >= 2
