"""Only benchmark-owned intermediate files should disappear after a run."""

import asyncio
import json
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from freefall.stardive.eval import game_2048 as game
from freefall.stardive.eval import osworld_bench as osworld


@pytest.fixture
def scratch(monkeypatch, tmp_path):
    monkeypatch.setenv("QWEN_API_KEY", "mock")
    root = tmp_path / "scratch"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


@pytest.mark.parametrize("bench", [game, osworld])
def test_discovery_failure_removes_staged_html(bench, scratch, monkeypatch):
    def missing():
        raise FileNotFoundError("mock browser missing")

    monkeypatch.setattr(bench, "_find_browser_bin", missing)
    with pytest.raises(FileNotFoundError, match="mock browser missing"):
        if bench is game:
            asyncio.run(game.run_2048_benchmark(record_video=scratch.parent / "clip.mp4"))
        else:
            asyncio.run(osworld.run_osworld_bench(models=["A_qwen_realtime"]))
    assert not list(scratch.iterdir())


def test_osworld_cancellation_removes_staged_html(scratch, monkeypatch):
    env = AsyncMock()
    env.reload.side_effect = asyncio.CancelledError
    monkeypatch.setattr(osworld, "_find_browser_bin", lambda: "mock")
    monkeypatch.setattr(osworld, "ChromeCDPEnv", lambda *a, **kw: env)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(osworld.run_osworld_bench(models=["A_qwen_realtime"]))
    env.close.assert_awaited_once()
    assert not list(scratch.iterdir())


@pytest.mark.parametrize("fail", [False, True])
def test_capture_survives_until_encoder_finishes(scratch, monkeypatch, fail):
    env = AsyncMock()
    env.eval_js.return_value = {"over": True}
    agent = SimpleNamespace(
        context=SimpleNamespace(policy=SimpleNamespace()),
        start=AsyncMock(),
        close=AsyncMock(),
        _queue=SimpleNamespace(empty=lambda: False),
        flush_audio=lambda: None,
        stats={"ttfts_ms": [], "steps": 0},
    )
    monkeypatch.setattr(game, "_find_browser_bin", lambda: "mock")
    monkeypatch.setattr(game, "ChromeCDPEnv", lambda *a, **kw: env)
    monkeypatch.setattr(game, "Session", lambda *a: SimpleNamespace(media=lambda _: None))
    monkeypatch.setattr(game, "QwenDirectLiveAgent", lambda *a, **kw: agent)
    monkeypatch.setattr(game, "QwenRealtimeAdapter", lambda *a, **kw: SimpleNamespace(model="mock", arch="mock"))
    monkeypatch.setattr(game, "synthesize_mandarin_pcm", lambda *a, **kw: bytes(640))

    async def capture(bridge):
        frame = bridge._record_dir / f"{len(bridge.recorded_frames)}.jpg"
        frame.write_bytes(b"stub")
        bridge.recorded_frames.append((0.0, frame))

    def encode(frames, voice, output):
        assert [path.read_bytes() for _, path in frames] == [b"stub", b"stub"]
        if fail:
            raise OSError("mock encode failure")
        output.write_bytes(b"complete")
        return {"ok": True}

    monkeypatch.setattr(game._ChromeSessionBridgeWS, "push_frame", capture)
    monkeypatch.setattr(game, "_encode_realtime_mp4", encode)
    video = scratch.parent / "clip.mp4"
    report = scratch.parent / "report.json"
    run = game.run_2048_benchmark(record_video=video, out_path=report)
    if fail:
        with pytest.raises(OSError, match="mock encode failure"):
            asyncio.run(run)
    else:
        asyncio.run(run)
        assert video.read_bytes() == b"complete"
        assert json.loads(report.read_text(encoding="utf-8"))["video"]["ok"]
    env.close.assert_awaited_once()
    agent.close.assert_awaited_once()
    assert not list(scratch.iterdir())
