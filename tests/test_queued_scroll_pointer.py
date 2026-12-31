"""A queued local scroll should target the indicated part of the shared screen."""

import asyncio
import json

import pytest

import brain_host
from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import Session
from test_lane_c_fast_lane_and_pointer import _AckWS, _CountingAdapter, _frame


@pytest.mark.parametrize(
    "physical,size,point,state,expected",
    [
        ((3840, 2160), (2560, 1440), {"x": 3839, "y": 1080}, None, (2559, 720)),
        ((2160, 3840), (1440, 2560), {"x": 1080, "y": 3839}, None, (720, 2559)),
        ((3840, 2160), (2560, 1440), {"x": 3840, "y": 1080}, None, (1280, 720)),
        ((3840, 2160), (2560, 1440), {"x": 3839, "y": 1080, "injected": True}, None, (1280, 720)),
        ((3840, 2160), (2560, 1440), {"x": 3839, "y": 1080}, {"held": []}, (1280, 720)),
        ((3840, 2160), (2560, 1440), {"x": 3839, "y": 1080}, {"pointer": {"x": 960, "y": 540}}, (640, 360)),
    ],
)
def test_queued_scroll_keeps_a_valid_edge_pointer(monkeypatch, physical, size, point, state, expected):
    """The model grid includes 1000, but frame pixels stop at width/height minus one."""
    brain_host.as_brain_host(monkeypatch, "windows")

    async def run():
        ws = _AckWS(frame_size=size, display=1)
        s = ws.session = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.owner = True
        s.mode = "drive"
        s.modes.add("drive")
        s.platform = "windows"
        w, h = physical
        s.displays = {1: {"id": 1, "origin": [0, 0], "width_pt": w, "height_pt": h, "scale": 1}}
        s.ring.push(_frame(w=size[0], h=size[1]))
        adapter = _CountingAdapter()
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter)
        try:
            if state is None:
                await agent.start()
            data = {"text": "往下滑", "pointer": point}
            await s.receive(json.dumps({"type": "input.text.append", "data": data}))
            if state is not None:
                # Resolve the queued command after a newer pointer or an explicit clear.
                await s.receive(json.dumps({"type": "client.state", "data": state}))
                await agent.start()
            async with asyncio.timeout(3):
                while not agent._queue.empty() or agent._busy or (agent._active_turn and not agent._active_turn.done()):
                    await asyncio.sleep(0.001)
            commands = [cmd for m in ws.messages if m.get("type") == "computer.commands" for cmd in m["data"]["cmds"]]
            assert [cmd["line"] for cmd in commands] == [f"scroll {expected[0]} {expected[1]} 0 360"]
            assert adapter.stream_calls == 0
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())
