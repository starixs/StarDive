"""A screen coordinate echoed into a crop must never become a different click."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

import brain_host
from freefall.config import Config
from freefall.live import qwen_direct
from freefall.live.qwen_direct import QwenDirectLiveAgent, _is_roi_fullscreen_coord_echo
from freefall.server.session import HEADER, Session
from freefall.stardive.dsl import ActionCommand
from test_form_focus_and_roi_reliability import _jpeg_bytes, _ScriptedRealtimeAdapter

_CASES = Path(__file__).parents[1] / "protocol/client-contract/roi_coordinate_cases.json"
_CLICK = "click 150 150"
_DONE = "done 已点击绿色方块"


@pytest.mark.parametrize("case", json.loads(_CASES.read_text(encoding="utf-8"))["cases"], ids=lambda c: c["id"])
def test_coordinate_conflict_boundaries(case):
    x, y = case["local"]
    cmd = ActionCommand("click", {"x": x, "y": y})
    assert _is_roi_fullscreen_coord_echo(cmd, tuple(case["screen"]), tuple(case["crop"])) is case["conflict"]


class _Screen:
    """The wrong projection lands on the orange square at half the target coordinates."""

    def __init__(self, fault):
        self.fault = fault
        self.requests = []
        self.dispatched = []
        self.replies = []
        self.seq = 0
        self.now = 1000.0

    async def frame(self, *, crop=None, hires=False):
        s = self.session
        self.seq += 1
        seq = self.seq
        ts = s.clock.now() + 0.01
        width, height = (992, 640) if crop else (1376, 896) if hires else (1024, 640)
        x, y, w, h = crop or (0, 0, 1000, 1000)
        image = Image.new("RGB", (width, height), (40, 52, 60))
        draw = ImageDraw.Draw(image)
        for center, color in ((75, "orange"), (150, "green" if not self.dispatched else "white")):
            draw.rectangle(
                (
                    (center - x - 20) * width / w,
                    (center - y - 20) * height / h,
                    (center - x + 20) * width / w,
                    (center - y + 20) * height / h,
                ),
                fill=color,
            )
        meta = dict(seq=seq, display=1, width=width, height=height, scale=2, captured=ts)
        if crop:
            meta["crop_region"] = crop
            if self.fault == "old_capture_legacy":
                del meta["captured"]
        if hires and self.fault == "geometry":
            meta["scale"] = 1
        if hires and self.fault in ("old_capture", "old_capture_legacy"):
            meta["captured"] = 0
        if hires and self.fault == "old_frame_legacy":
            del meta["captured"]
            ts = 0
        s.media(HEADER.pack(1, ts, seq) + _jpeg_bytes(image))
        await s.receive(json.dumps(dict(type="media.frame.meta", id=f"m_{seq}", session=s.id, ts=ts, data=meta)))

    async def send(self, raw):
        message = json.loads(raw)
        data = message.get("data", {})
        s = self.session
        if message["type"] == "frame.request":
            crop = data.get("region")
            self.requests.append(crop)
            if crop:
                await self.frame(crop=crop)
                return
            if self.fault == "timeout":
                return
            if self.fault == "wrong_view":
                await self.frame(crop=[0, 0, 500, 500])
                return
            if self.fault in ("stop", "takeover"):
                if self.fault == "takeover":
                    s.live.record_takeover("input")
                s.live.cancel_tools()
            elif self.fault == "hold":
                s.frames_held = ("secure_input", s.clock.now())
            elif self.fault == "target":
                s.state["frontmost_app"] = "Other"
            elif self.fault == "scope":
                s.display = 2
            elif self.fault == "deadline":
                self.now += 1.0
            await self.frame(hires=self.fault != "same_res")
        elif message["type"] == "computer.commands":
            for item in data["cmds"]:
                self.dispatched.append((len(self.adapter.texts), item["line"]))
                result = {"cmd_id": item["cmd_id"], "ok": True, "via": "cg"}
                await s.receive(json.dumps({"type": "computer.command.results", "data": {"results": [result]}}))
                await self.frame()
        elif message["type"] == "say":
            self.replies.append(data["text"])


class _Adapter(_ScriptedRealtimeAdapter):
    async def stream_turn(self, context, frame, user_text="", **kwargs):
        assert self._replies, "unexpected extra model request"
        if len(self.texts) == 2 and self.board.fault == "late_target":
            self.board.session.state["frontmost_app"] = "Other"
        if len(self.texts) == 2 and self.board.fault == "late_deadline":
            self.board.now += 1.0
        self.last_telemetry.input_tokens = 10
        async for line in super().stream_turn(context, frame, user_text=user_text, **kwargs):
            yield line
        if len(self.texts) == 2 and self.board.fault == "fresh_cruise":
            await self.board.frame()


def _run(monkeypatch, replies, *, host="macos", fault="", **limits):
    brain_host.as_brain_host(monkeypatch, host)
    ws = _Screen(fault)
    if fault in ("deadline", "late_deadline"):
        clock = SimpleNamespace(monotonic=lambda: ws.now, time=time.time, perf_counter=time.perf_counter)
        monkeypatch.setattr(qwen_direct, "time", clock)

    async def run():
        s = ws.session = Session(Config(stt="none"), ws)
        s.platform = host
        s.capture_mode = "screen"
        s.mode = "drive"
        s.modes.add("drive")
        s.state = {"frontmost_app": "Board"}
        s.capabilities.add("frame.inspect.region")
        if fault not in ("no_cap", "fresh_cruise"):
            s.capabilities.add("frame.inspect")
        s.displays = {1: {"id": 1, "width_pt": 1440, "height_pt": 900, "scale": 2, "origin": [0, 0]}}
        ws.adapter = _Adapter([reply + "\n" for reply in replies])
        ws.adapter.board = ws
        agent = s.live = QwenDirectLiveAgent(s, adapter=ws.adapter, db_path=":memory:", heartbeat_s=0.1, **limits)
        try:
            await agent.start()
            await ws.frame()
            await agent._run_utterance(None, "点击绿色方块", text_input=True)
            ws.history = [(t.assistant_text, t.receipt) for t in agent.context._window_turns]
        finally:
            await agent.close()

    asyncio.run(run())
    return ws


@pytest.mark.parametrize("host", ["macos", "windows"])
@pytest.mark.parametrize("echo", [_CLICK, "click 158 146", _CLICK + "\n" + _CLICK, _CLICK + "\nclick 300 300"])
def test_first_conflict_discards_reply_then_replans_on_fullscreen(monkeypatch, host, echo):
    ws = _run(monkeypatch, [_CLICK, echo, _CLICK, _DONE, _DONE], host=host)
    assert ws.requests[:2] == [[0, 0, 500, 500], None]
    assert ws.adapter.crop_regions[:3] == [None, (0, 0, 500, 500), None]
    assert ws.dispatched == [(3, "click 206 134")]
    assert ws.history[1] == ("", "click->roi_coord_frame_mismatch")
    text = ws.adapter.texts[2]
    assert "未执行" in text and "已切回全屏高清视图" in text
    assert all(digits not in text for digits in ("150 150", "(150, 150)", "158 146"))


@pytest.mark.parametrize("host", ["macos", "windows"])
def test_non_echo_executes_once_in_the_current_view(monkeypatch, host):
    ws = _run(monkeypatch, [_CLICK, "click 300 300", _DONE, _DONE], host=host)
    assert ws.dispatched == [(2, "click 154 96")]
    assert ws.adapter.crop_regions[1] == (0, 0, 500, 500)
    assert "roi_coord_frame_mismatch" not in str(ws.history)


def test_new_command_on_recovered_view_does_not_replay_prior_point(monkeypatch):
    ws = _run(monkeypatch, [_CLICK, _CLICK, "click 600 700", _DONE, _DONE])
    assert ws.dispatched == [(3, "click 826 627")]
    assert ws.requests[:2] == [[0, 0, 500, 500], None]


def test_fixed_point_keeps_the_crop(monkeypatch):
    ws = _run(monkeypatch, ["click 500 500", "click 500 500", _DONE, _DONE])
    assert ws.dispatched == [(2, "click 512 320")]
    assert "roi_coord_frame_mismatch" not in str(ws.history)


def test_explicit_new_crop_rearms_conflict_check_without_replaying(monkeypatch):
    ws = _run(monkeypatch, [_CLICK, _CLICK, "inspect 150 150", _CLICK, _CLICK, _DONE, _DONE])
    assert ws.requests[:4] == [[0, 0, 500, 500], None] * 2
    assert ws.history[1] == ws.history[3] == ("", "click->roi_coord_frame_mismatch")
    assert ws.dispatched == [(5, "click 206 134")]


def test_conflict_in_later_combo_point_rejects_whole_batch(monkeypatch):
    first = "combo\nclick 150 150\nclick 210 210\nend"
    conflict = "combo\nclick 350 350\nclick 210 210\nend"
    ws = _run(monkeypatch, [first, conflict, _CLICK, _DONE, _DONE])
    assert ws.requests[0] and ws.requests[1] is None
    assert ws.history[1] == ("", "combo->roi_coord_frame_mismatch")
    assert ws.dispatched == [(3, "click 206 134")]


@pytest.mark.parametrize(
    "fault",
    [
        "timeout",
        "wrong_view",
        "no_cap",
        "old_capture",
        "old_capture_legacy",
        "old_frame_legacy",
        "stop",
        "takeover",
        "hold",
        "target",
        "scope",
        "geometry",
    ],
)
def test_unusable_recovery_never_replays_or_prompts_on_stale_view(monkeypatch, fault):
    ws = _run(monkeypatch, [_CLICK, _CLICK, _CLICK, _DONE, _DONE], fault=fault)
    assert ws.dispatched == []
    assert ws.requests == [[0, 0, 500, 500]] + ([] if fault == "no_cap" else [None])
    assert len(ws.adapter.texts) == 2
    assert ws.history[1][1] == "click->roi_coord_frame_mismatch"


@pytest.mark.parametrize("fault", ["same_res", "fresh_cruise"])
def test_same_resolution_fresh_frame_uses_fullscreen_without_claiming_higher_resolution(monkeypatch, fault):
    ws = _run(monkeypatch, [_CLICK, _CLICK, _CLICK, _DONE, _DONE], fault=fault)
    assert ws.dispatched == [(3, "click 154 96")]
    assert ws.adapter.crop_regions[2] is None
    assert "已切回全屏高清视图" not in ws.adapter.texts[2]
    assert "未执行" in ws.adapter.texts[2]


def test_target_switch_while_planning_on_new_frame_prevents_click(monkeypatch):
    ws = _run(monkeypatch, [_CLICK, _CLICK, _CLICK, _DONE, _DONE], fault="late_target")
    assert len(ws.adapter.texts) == 3
    assert ws.dispatched == []


@pytest.mark.parametrize(("fault", "steps"), [("deadline", 2), ("late_deadline", 3)])
def test_recovery_respects_deadline_before_request_and_dispatch(monkeypatch, fault, steps):
    ws = _run(monkeypatch, [_CLICK, _CLICK, _CLICK, _DONE, _DONE], fault=fault, max_turn_seconds=1.0)
    assert ws.requests == [[0, 0, 500, 500], None]
    assert len(ws.adapter.texts) == steps
    assert ws.dispatched == []


@pytest.mark.parametrize("limits", [dict(max_steps=1, max_observe_steps=1), dict(max_turn_tokens=20)])
def test_no_observation_budget_does_not_disable_veto(monkeypatch, limits):
    ws = _run(monkeypatch, [_CLICK, _CLICK], **limits)
    assert ws.requests == [[0, 0, 500, 500]]
    assert ws.dispatched == []
    assert ws.history[1][1] == "click->roi_coord_frame_mismatch"
