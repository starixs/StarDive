"""Browser fixtures and advanced scenarios own their scratch SQLite stores."""

import asyncio
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from freefall.stardive.eval import advanced_e2e, chrome_e2e, osworld_bench


@pytest.mark.parametrize("module", [chrome_e2e, osworld_bench, advanced_e2e])
@pytest.mark.parametrize("cancel", [False, True])
def test_browser_eval_closes_stores(monkeypatch, tmp_path, module, cancel):
    html = tmp_path / "fixture.html"
    html.touch()
    args = SimpleNamespace(html=html, models="all", calibrate=False, out=tmp_path / "report.json")
    env = AsyncMock()
    env.read_dom_state.return_value = env.eval_js.return_value = {}
    env.read_overlays.return_value = []
    adapter = SimpleNamespace(
        name="test", model="test", arch="realtime_ws", close=AsyncMock(), reset_session=AsyncMock()
    )
    create = module.ContextManager
    connections = []

    def track(**kwargs):
        ctx = create(**kwargs)
        connections.append(ctx.store.db)
        return ctx

    monkeypatch.setattr(module, "ContextManager", track)
    monkeypatch.setattr(module, "ChromeCDPEnv", lambda *a, **kw: env)
    monkeypatch.setattr(module, "synthesize_mandarin_pcm", lambda *a, **kw: bytes(640))
    episode = SimpleNamespace(final_status="asked", steps=[], total_ms=1, total_cached_tokens=0)
    run = AsyncMock(return_value=episode, side_effect=asyncio.CancelledError if cancel else None)
    monkeypatch.setattr(module.StarDiveRuntime, "run_episode", run)
    if module is osworld_bench:
        monkeypatch.setenv("QWEN_API_KEY", "mock")
        monkeypatch.setattr(module, "OSWORLD_TASKS", module.OSWORLD_TASKS[:1])
        monkeypatch.setattr(module, "_find_browser_bin", lambda: "mock")
        monkeypatch.setattr(module, "QwenRealtimeAdapter", lambda *a, **kw: adapter)
        step = SimpleNamespace(step_id=1, telemetry=SimpleNamespace(ttft_ms=1), commands=[], receipts=[])
        episode.steps = [step]
        recorder = Mock(close=AsyncMock(return_value={}))
        monkeypatch.setattr(module, "FlywheelRecorder", lambda *a, **kw: recorder)
        monkeypatch.setattr(module.tempfile, "tempdir", str(tmp_path))
        job = module.run_osworld_bench(models=["A_qwen_realtime"], flywheel_dir=tmp_path / "replay")
    else:
        monkeypatch.setattr(module, "build_orthogonal_adapters", lambda _: [("test", adapter)])
        if module is chrome_e2e:
            monkeypatch.setattr(module, "CHROME_CASES", module.CHROME_CASES[:1])
            job = module.run_chrome_eval_cli(args)
        else:
            monkeypatch.setattr(
                module.StarDiveEventLoop, "run_with_injected_barge_in", AsyncMock(return_value=(episode, episode))
            )
            job = module.run_advanced_eval_cli(args)

    try:
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                asyncio.run(job)
        else:
            asyncio.run(job)
            if module is osworld_bench:
                recorder.record_event.assert_called_once()
        assert len(connections) == (4 if module is advanced_e2e and not cancel else 1)
        env.close.assert_awaited_once()
        adapter.close.assert_awaited_once()
        for db in connections:
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                db.execute("SELECT 1")
    finally:
        for db in connections:
            db.close()
