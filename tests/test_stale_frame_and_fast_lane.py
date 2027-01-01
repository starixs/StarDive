"""Regression tests for stale-frame gating across local fast-lane and cloud Step 0."""

from __future__ import annotations

import asyncio
import json
from io import BytesIO

from PIL import Image

from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import Session
from freefall.stardive.adapters.base import ModelSessionAdapter, TurnTelemetry
from freefall.types import Frame


def _jpeg(w: int = 1280, h: int = 800, color=(220, 230, 240)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def _frame(seq: int, t: float, *, display: int = 1) -> Frame:
    return Frame(
        seq=seq,
        t=t,
        jpeg=_jpeg(color=((seq * 37) % 255, 120, 180)),
        width=1280,
        height=800,
        meta={"display": display, "scale": 1, "meta_received": True, "client_ts": seq / 10.0},
    )


class _RecordingAdapter(ModelSessionAdapter):
    arch = "realtime_ws"
    model = "qwen3.8-omni-flash-realtime"
    name = "stub:recording"

    def __init__(self, reply: str = "done ok\n") -> None:
        super().__init__()
        self._reply = reply
        self.open_calls = 0
        self.stream_calls = 0
        self.seen_frame_seqs: list[int] = []

    async def open(self, system_prompt: str) -> None:
        self.open_calls += 1

    async def stream_turn(self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None):
        self.stream_calls += 1
        if frame is not None:
            self.seen_frame_seqs.append(frame.seq)
        self.last_telemetry = TurnTelemetry(model=self.model, arch=self.arch, audio_mode="text", raw_text=self._reply)
        yield self._reply


class _CaptureWS:
    def __init__(self) -> None:
        self.messages: list[dict] = []

    async def send(self, raw) -> None:
        if isinstance(raw, str):
            self.messages.append(json.loads(raw))


def _make_session(ws: _CaptureWS) -> Session:
    s = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
    s.owner = True
    s.mode = "drive"
    s.modes.add("drive")
    s.platform = "windows"
    s.displays = {1: {"id": 1, "origin": [0, 0], "width_pt": 1280, "height_pt": 800, "scale": 1}}
    s.state["frontmost_app"] = "Chrome"
    return s


def _reply_texts(ws: _CaptureWS) -> list[str]:
    out: list[str] = []
    for m in ws.messages:
        if m.get("type") in ("say", "live.transcript"):
            txt = (m.get("data") or {}).get("text")
            if isinstance(txt, str):
                out.append(txt)
    return out


def test_fast_lane_skips_stale_frame_and_cloud_waits_for_fresh_frame():
    from freefall.server.dispatch import MAX_LIVE_FRAME_AGE_S

    assert MAX_LIVE_FRAME_AGE_S == 2.5

    async def run():
        ws = _CaptureWS()
        s = _make_session(ws)
        # Idle session left with a 1-hour-old cached frame.
        s.ring.push(_frame(seq=10, t=s.clock.now() - 3600.0), seq=10)

        adapter = _RecordingAdapter()
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.6)

        async def push_fresh_later():
            await asyncio.sleep(0.03)
            s.ring.push(_frame(seq=11, t=s.clock.now()), seq=11)

        pusher = asyncio.create_task(push_fresh_later())
        try:
            await agent.run_text_once("往下滑")
            await pusher
            assert agent.stats["local_fast_lane_hits"] == 0
            assert adapter.stream_calls == 1
            assert adapter.seen_frame_seqs == [11]
            assert not any("安全规则拦截" in t for t in _reply_texts(ws))
        finally:
            await agent.close()

    asyncio.run(run())


def test_cloud_step0_never_sends_stale_idle_frame_and_waits_for_fresh_frame():
    async def run():
        ws = _CaptureWS()
        s = _make_session(ws)
        # Reproduces Case 4: 19.6-minute-old frame from a previous task.
        s.ring.push(_frame(seq=11076, t=s.clock.now() - 1175.0), seq=11076)

        adapter = _RecordingAdapter()
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.6)

        async def push_fresh_later():
            await asyncio.sleep(0.03)
            s.ring.push(_frame(seq=11077, t=s.clock.now()), seq=11077)

        pusher = asyncio.create_task(push_fresh_later())
        try:
            await agent.run_text_once("在 WPS 中润色更新日志并保留技术术语")
            await pusher
            assert adapter.stream_calls == 1
            assert adapter.seen_frame_seqs == [11077]
        finally:
            await agent.close()

    asyncio.run(run())


def test_cloud_step0_fails_with_no_frame_when_only_stale_frame_exists():
    async def run():
        ws = _CaptureWS()
        s = _make_session(ws)
        s.ring.push(_frame(seq=5, t=s.clock.now() - 60.0), seq=5)

        adapter = _RecordingAdapter()
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.12)
        try:
            await agent.run_text_once("帮我总结当前页面")
            assert adapter.stream_calls == 0
            assert adapter.seen_frame_seqs == []
            assert agent.stats["last_error"] == "no_frame"
        finally:
            await agent.close()

    asyncio.run(run())


def test_fast_lane_retires_moderately_stale_frame_so_cloud_still_waits_for_newer_frame():
    async def run():
        ws = _CaptureWS()
        s = _make_session(ws)
        # Frame is > 2.5s (stale for local fast-lane / dispatch) but < 10s (would otherwise pass cloud age).
        # Once fast-lane skips it, cloud Step 0 must STILL wait for a strictly newer frame.
        s.ring.push(_frame(seq=20, t=s.clock.now() - 3.5), seq=20)

        adapter = _RecordingAdapter()
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.6)

        async def push_newer_frame():
            await asyncio.sleep(0.03)
            s.ring.push(_frame(seq=21, t=s.clock.now()), seq=21)

        pusher = asyncio.create_task(push_newer_frame())
        try:
            await agent.run_text_once("往下滑")
            await pusher
            assert agent.stats["local_fast_lane_hits"] == 0
            assert adapter.stream_calls == 1
            assert adapter.seen_frame_seqs == [21]
        finally:
            await agent.close()

    asyncio.run(run())


def test_fast_lane_zero_delivery_stale_target_falls_back_and_blocks_rejected_frame_from_cloud():
    async def run():
        ws = _CaptureWS()
        s = _make_session(ws)
        s.ring.push(_frame(seq=30, t=s.clock.now()), seq=30)

        async def fake_live_act(lines, *, step=None):
            assert step is not None
            step.sent = False
            step.error = "stale_target"
            return ["denied: stale_view"]

        s.live_act = fake_live_act  # type: ignore[method-assign]
        adapter = _RecordingAdapter()
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.6)

        async def push_newer_frame():
            await asyncio.sleep(0.03)
            s.ring.push(_frame(seq=31, t=s.clock.now()), seq=31)

        pusher = asyncio.create_task(push_newer_frame())
        try:
            await agent.run_text_once("往下滑")
            await pusher
            assert adapter.stream_calls == 1
            assert adapter.seen_frame_seqs == [31]
            assert not any("安全规则拦截" in t for t in _reply_texts(ws))
        finally:
            await agent.close()

    asyncio.run(run())


def test_fast_lane_stale_target_error_not_misreported_as_security_block():
    async def run():
        ws = _CaptureWS()
        s = _make_session(ws)
        s.ring.push(_frame(seq=40, t=s.clock.now()), seq=40)

        async def fake_live_act(lines, *, step=None):
            assert step is not None
            step.sent = False
            step.error = "stale_target"
            return ["denied: stale_view"]

        s.live_act = fake_live_act  # type: ignore[method-assign]
        adapter = _RecordingAdapter()
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.4)
        try:
            handled = await agent._try_local_fast_lane("往下滑", text_input=False, prestreamed_audio=True)
            assert handled is True
            says = _reply_texts(ws)
            assert any("画面发生变化" in t for t in says), f"unexpected says: {says}"
            assert not any("安全规则拦截" in t for t in says), f"misreported security block: {says}"
        finally:
            await agent.close()

    asyncio.run(run())
