"""Tests for minimal breakpoint telemetry across QwenRealtimeAdapter and PrivateReplay."""

from __future__ import annotations

import json
from collections import deque
from pathlib import Path
from typing import Any

import pytest

from freefall.stardive.adapters.qwen_realtime import QwenRealtimeAdapter
from freefall.stardive.context import ContextManager
from freefall.stardive.private_replay import PrivateReplay


class _FakeWs:
    def __init__(self, responses: list[list[dict[str, Any]]]) -> None:
        self.sent: list[dict[str, Any]] = []
        self._batches = deque(responses)
        self._inbox: deque[str] = deque()

    async def send(self, raw: str | bytes) -> None:
        msg = json.loads(raw if isinstance(raw, str) else raw.decode("utf-8"))
        self.sent.append(msg)
        if msg.get("type") == "response.create" and self._batches:
            for ev in self._batches.popleft():
                self._inbox.append(json.dumps(ev))

    async def recv(self) -> str:
        if not self._inbox:
            raise AssertionError("FakeWs inbox exhausted")
        return self._inbox.popleft()

    async def close(self) -> None:
        pass


@pytest.mark.asyncio
async def test_qwen_realtime_ws_history_summary_separates_output_items_from_user_items() -> None:
    adapter = QwenRealtimeAdapter(api_key="test-key", model="qwen3.8-omni-flash-realtime", max_hot_ws_turns=6)
    fake_ws = _FakeWs(
        [
            [
                {"type": "input_audio_buffer.committed", "item_id": "item_audio_1"},
                {"type": "conversation.item.created", "item": {"id": "item_user_1", "role": "user", "content": []}},
                {"type": "response.output_item.added", "item": {"id": "item_asst_1", "role": "assistant"}},
                {"type": "response.text.delta", "delta": "click 520 651"},
                {
                    "type": "response.done",
                    "response": {
                        "status": "completed",
                        "output": [{"id": "item_asst_1", "role": "assistant"}],
                        "usage": {"input_tokens": 120, "output_tokens": 10},
                    },
                },
            ]
        ]
    )
    adapter._ws = fake_ws
    adapter._system_prompt = "sys"
    adapter._acked_system_prompt = "sys"
    ctx = ContextManager(system_prompt="sys")

    chunks = [
        delta
        async for delta in adapter.stream_turn(
            context=ctx,
            user_text="用计算器算15×18",
            frame=None,
            audio_pcm=b"\x01\x02" * 1600,
        )
    ]
    assert "".join(chunks) == "click 520 651"

    summary = adapter.ws_history_summary()
    assert summary["turn_count"] == 1
    assert summary["item_count"] == 3
    assert summary["assistant_output_items"] == 1
    assert summary["last_output_item_ids"] == ["item_asst_1"]
    assert "item_audio_1" not in summary["last_output_item_ids"]
    assert "item_user_1" not in summary["last_output_item_ids"]

    await adapter.discard_native_output({"item_asst_1"})
    after_discard = adapter.ws_history_summary()
    assert after_discard["assistant_output_items"] == 0
    assert after_discard["last_output_item_ids"] == []
    assert after_discard["item_count"] == 2
    assert after_discard["pruned_items"] == 1

    adapter._reset_socket_state()
    reset_summary = adapter.ws_history_summary()
    assert reset_summary["turn_count"] == 0
    assert reset_summary["last_output_item_ids"] == []


@pytest.mark.asyncio
async def test_qwen_realtime_read_native_vad_tracks_output_item_ids() -> None:
    adapter = QwenRealtimeAdapter(api_key="test-key", model="qwen3.8-omni-flash-realtime", max_hot_ws_turns=6)
    fake_ws = _FakeWs([])
    for ev in [
        {"type": "input_audio_buffer.committed", "item_id": "item_vad_audio"},
        {"type": "response.output_item.added", "item": {"id": "item_vad_asst"}},
        {"type": "response.text.delta", "delta": "click 100 200"},
        {
            "type": "response.done",
            "response": {
                "status": "completed",
                "output": [{"id": "item_vad_asst"}],
                "usage": {"input_tokens": 90, "output_tokens": 8},
            },
        },
    ]:
        fake_ws._inbox.append(json.dumps(ev))
    adapter._ws = fake_ws
    ctx = ContextManager(system_prompt="sys")
    out_ids: set[str] = set()
    prep = {
        "ws": fake_ws,
        "window_enabled": True,
        "deleting": set(),
        "sent_snapshot_key": "",
        "sent_live_key": None,
        "sent_dialogue_key": None,
        "sent_ltm_key": None,
        "urgent_keys": frozenset(),
        "steering": False,
        "hydrated_recover": False,
    }

    tel = await adapter.read_native_vad_turn(context=ctx, prep=prep, output_ids=out_ids)
    assert tel.raw_text == "click 100 200"
    assert out_ids == {"item_vad_asst"}
    summary = adapter.ws_history_summary()
    assert summary["assistant_output_items"] == 1
    assert summary["last_output_item_ids"] == ["item_vad_asst"]


@pytest.mark.asyncio
async def test_private_replay_preserves_breakpoint_telemetry_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("freefall.stardive.private_replay.replay_root", lambda: tmp_path)
    rec = PrivateReplay(model="qwen3.8-omni-flash-realtime", mode="drive", capture="screen")
    rec.start()
    rec.detail(
        "context",
        mode="drive",
        tier="inspect",
        inspect_src="pre_click_roi",
        crop_region=[312.5, 180.0, 382.0, 560.0],
        ws_history={
            "turn_count": 1,
            "item_count": 3,
            "assistant_output_items": 1,
            "last_output_item_ids": ["item_asst_1"],
            "pruned_items": 0,
        },
    )
    rec.detail(
        "model_end",
        output="click 268 742",
        error="",
        ttft_ms=412.5,
        decode_ms=34.2,
        total_ms=446.7,
        input_tokens=120,
        output_tokens=10,
        audio_tokens=0,
        image_tokens=600,
        cached_tokens=80,
        cancelled=False,
    )
    await rec.close()

    index_files = list(tmp_path.rglob("index.html"))
    assert index_files
    html = index_files[0].read_text(encoding="utf-8")
    raw = html.split('<script id="trace" type="application/json">', 1)[1].split("</script>", 1)[0]
    rows = json.loads(raw)["events"]
    ctx_row = next(r for r in rows if r.get("kind") == "context")
    assert ctx_row["inspect_src"] == "pre_click_roi"
    assert ctx_row["crop_region"] == [312.5, 180.0, 382.0, 560.0]
    assert ctx_row["ws_history"]["last_output_item_ids"] == ["item_asst_1"]

    end_row = next(r for r in rows if r.get("kind") == "model_end")
    assert end_row["ttft_ms"] == 412.5
    assert end_row["decode_ms"] == 34.2
    assert end_row["total_ms"] == 446.7


@pytest.mark.asyncio
async def test_bare_inspect_return_from_click_loop_preserves_no_change_streak_and_stops_ping_pong(monkeypatch) -> None:
    """Regression for Feishu `sid=266332d1`: bare `inspect` popping back from a `click_loop` L2 crop
    must preserve `sticky_roi_no_change_streak`, carry the no-change `type`/shortcut hint back to L1,
    and NEVER ping-pong drill L1 -> L2 -> L1 -> L2 on a subsequent no-change click."""
    from io import BytesIO
    from PIL import Image

    from freefall.config import Config
    from freefall.live.qwen_direct import QwenDirectLiveAgent
    from freefall.server.session import Session
    from freefall.stardive.adapters.base import ModelSessionAdapter, TurnTelemetry
    from freefall.types import Frame

    class _CapturingAdapter(ModelSessionAdapter):
        arch = "realtime_ws"
        model = "qwen3.8-omni-flash-realtime"
        name = "stub:capturing"

        def __init__(self, replies: list[str]) -> None:
            super().__init__()
            self._replies = list(replies)
            self.seen_texts: list[str] = []

        async def stream_turn(self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None):
            self.seen_texts.append(user_text or "")
            txt = self._replies.pop(0) if self._replies else "done ok\n"
            self.last_telemetry = TurnTelemetry(
                model=self.model, arch=self.arch, audio_mode="text_only", ttft_ms=5.0, raw_text=txt
            )
            yield txt

    class _NoopWS:
        async def send(self, raw) -> None:
            return None

    buf = BytesIO()
    Image.new("RGB", (1120, 728), (36, 40, 48)).save(buf, format="JPEG", quality=80)
    base_jpeg = buf.getvalue()

    session = Session(Config(stt="none", provider="fake:scripted", decider="local"), _NoopWS())
    session.mode = "drive"
    session.modes.add("drive")
    session.capabilities = {"live", "frame.inspect", "frame.inspect.region", "frame.inspect.id"}
    session.displays = {1: {"id": 1, "width_pt": 1470, "height_pt": 956, "scale": 2.0}}
    session.active_display = 1

    adapter = _CapturingAdapter(
        [
            "think 聚飞书\ninspect 500 500\n",  # Step 1 (L0) -> L1 (500x500 norm = 1470x956 px)
            "think 点输入框\nclick 500 500\n",  # Step 2 (L1) -> 1st miss -> STAYS in L1 with local coord (500, 500)!
            "think 再点输入框\nclick 500 500\n",  # Step 3 (L1) -> 2nd miss same spot -> L2 drill ONCE!
            "think 不在框内\ninspect\n",  # Step 4 (L2 click_loop) -> bare inspect back to L1
            "think 点输入框\nclick 500 500\n",  # Step 5 (L1) -> MUST NOT re-drill to L2!
            "done 已核对完成\n",  # Step 6
        ]
    )
    agent = QwenDirectLiveAgent(
        session,
        "qwen-direct:qwen3.8-omni-flash-realtime",
        adapter=adapter,
        max_steps=8,
    )
    session.live = agent
    await agent.start()

    cruise = Frame(
        jpeg=base_jpeg,
        width=1120,
        height=728,
        seq=10,
        t=1.0,
        meta={"display": 1, "region": [0, 0, 1470, 956], "scale": 2.0, "meta_received": True},
    )
    session.ring.push(cruise)
    agent._latest_frame = cruise

    requested_regions: list[tuple[int, int, int, int]] = []
    roi_seq = [100]

    async def fake_request_roi(raw_f, req_region, *, authority=None):
        reg = tuple(int(v) for v in req_region)
        requested_regions.append(reg)
        roi_seq[0] += 1
        agent._last_hires_status = "ok"
        pw = max(64, round(2940 * reg[2] / 1000.0))
        ph = max(64, round(1912 * reg[3] / 1000.0))
        b = BytesIO()
        Image.new("RGB", (min(1120, pw), min(728, ph)), (36, 40, 48)).save(b, format="JPEG", quality=80)
        return (
            Frame(
                jpeg=b.getvalue(),
                width=pw,
                height=ph,
                seq=roi_seq[0],
                t=raw_f.t + 0.05,
                meta={
                    "display": 1,
                    "region": [0, 0, 1470, 956],
                    "scale": 2.0,
                    "meta_received": True,
                    "crop_region": [float(v) for v in reg],
                },
            ),
            raw_f,
        )

    async def fake_dispatch(cmd, *args, **kwargs):
        if cmd.verb == "inspect":
            return "scheduled_inspect", "inspect"
        if cmd.verb == "click":
            return "dispatched_no_visual_change", "observe"
        if cmd.verb == "done":
            return "done", "done"
        return "ok", "continue"

    monkeypatch.setattr(agent, "_has_crop_context", lambda: True)
    monkeypatch.setattr(agent, "_request_roi_frame", fake_request_roi)
    monkeypatch.setattr(agent, "_dispatch_dsl", fake_dispatch)

    await agent.run_text_once("给同事发新年祝福")
    await agent.close()

    # Step 2 (1st miss) stays in crisp L1 (no hijack into L2), Step 3 (2nd miss same spot) drills ONCE to L2,
    # Step 4 returns to L1, and Step 5 (3rd consecutive miss) cleanly exits to L0 — NEVER re-drilling into L2!
    assert len(requested_regions) == 4, requested_regions
    l1, stay_l1, l2, back_l1 = requested_regions
    assert stay_l1 == l1
    assert l2[2] < l1[2] and l2[3] < l1[3]
    assert back_l1 == l1

    # First miss stays in L1 and reports exact local dead-click coordinate (500, 500)!
    assert "(500, 500)" in adapter.seen_texts[2] and "直接 type" in adapter.seen_texts[2], adapter.seen_texts[2]
    assert "直接 type" in adapter.seen_texts[3], adapter.seen_texts[3]
    assert "已返回上一层" in adapter.seen_texts[4] and "直接 type" in adapter.seen_texts[4], adapter.seen_texts[4]


@pytest.mark.asyncio
async def test_narrow_input_bar_no_change_click_does_not_shred_into_tiny_l2_patch(monkeypatch) -> None:
    """Regression for Feishu `sid=1ff04b03`: clicking a narrow 1:1 input bar (2048x456 px) with
    zero visual change must NOT shred it into a tiny 460x299 L2 patch; it must stay on the clear
    input bar and emit `_ROI_LOCAL_NO_CHANGE_HINT` so the model can immediately `type`."""
    from io import BytesIO
    from PIL import Image

    from freefall.config import Config
    from freefall.live.qwen_direct import QwenDirectLiveAgent
    from freefall.server.session import Session
    from freefall.stardive.adapters.base import ModelSessionAdapter, TurnTelemetry
    from freefall.types import Frame

    class _CapturingAdapter(ModelSessionAdapter):
        arch = "realtime_ws"
        model = "qwen3.8-omni-flash-realtime"
        name = "stub:capturing-narrow"

        def __init__(self, replies: list[str]) -> None:
            super().__init__()
            self._replies = list(replies)
            self.seen_texts: list[str] = []

        async def stream_turn(self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None):
            self.seen_texts.append(user_text or "")
            txt = self._replies.pop(0) if self._replies else "done ok\n"
            self.last_telemetry = TurnTelemetry(
                model=self.model, arch=self.arch, audio_mode="text_only", ttft_ms=5.0, raw_text=txt
            )
            yield txt

    class _NoopWS:
        async def send(self, raw) -> None:
            return None

    buf = BytesIO()
    Image.new("RGB", (1120, 728), (36, 40, 48)).save(buf, format="JPEG", quality=80)
    base_jpeg = buf.getvalue()

    session = Session(Config(stt="none", provider="fake:scripted", decider="local"), _NoopWS())
    session.mode = "drive"
    session.modes.add("drive")
    session.capabilities = {"live", "frame.inspect", "frame.inspect.region", "frame.inspect.id"}
    session.displays = {1: {"id": 1, "width_pt": 1470, "height_pt": 956, "scale": 2.0}}
    session.active_display = 1

    adapter = _CapturingAdapter(
        [
            "think 聚输入框\ninspect 150 740 700 238\n",  # Narrow horizontal strip (~2058x455 px)
            "think 点输入框\nclick 500 500\n",  # Already focused -> dispatched_no_visual_change
            "think 输入祝福\ntype 新年快乐\n",  # Immediately types on clear bar!
            "done 已发送新年祝福\n",
        ]
    )
    agent = QwenDirectLiveAgent(
        session,
        "qwen-direct:qwen3.8-omni-flash-realtime",
        adapter=adapter,
        max_steps=6,
    )
    session.live = agent
    await agent.start()

    cruise = Frame(
        jpeg=base_jpeg,
        width=1120,
        height=728,
        seq=10,
        t=1.0,
        meta={"display": 1, "region": [0, 0, 1470, 956], "scale": 2.0, "meta_received": True},
    )
    session.ring.push(cruise)
    agent._latest_frame = cruise

    requested_regions: list[tuple[int, int, int, int]] = []
    roi_seq = [100]

    async def fake_request_roi(raw_f, req_region, *, authority=None):
        reg = tuple(int(v) for v in req_region)
        requested_regions.append(reg)
        roi_seq[0] += 1
        agent._last_hires_status = "ok"
        pw = max(64, round(2940 * reg[2] / 1000.0))
        ph = max(64, round(1912 * reg[3] / 1000.0))
        b = BytesIO()
        Image.new("RGB", (min(1120, pw), min(728, ph)), (36, 40, 48)).save(b, format="JPEG", quality=80)
        return (
            Frame(
                jpeg=b.getvalue(),
                width=pw,
                height=ph,
                seq=roi_seq[0],
                t=raw_f.t + 0.05,
                meta={
                    "display": 1,
                    "region": [0, 0, 1470, 956],
                    "scale": 2.0,
                    "meta_received": True,
                    "crop_region": [float(v) for v in reg],
                },
            ),
            raw_f,
        )

    async def fake_dispatch(cmd, *args, **kwargs):
        if cmd.verb == "inspect":
            return "scheduled_inspect", "inspect"
        if cmd.verb == "click":
            return "dispatched_no_visual_change", "observe"
        if cmd.verb == "type":
            return "field_value_verified", "observe"
        if cmd.verb == "done":
            return "done", "done"
        return "ok", "continue"

    monkeypatch.setattr(agent, "_has_crop_context", lambda: True)
    monkeypatch.setattr(agent, "_request_roi_frame", fake_request_roi)
    monkeypatch.setattr(agent, "_dispatch_dsl", fake_dispatch)

    await agent.run_text_once("在飞书输入框发新年快乐")
    await agent.close()

    # Step 2->3 MUST NOT shred the 700x238 bar into a ~155x155 tiny square; it stays on the bar!
    assert len(requested_regions) >= 2, requested_regions
    bar = requested_regions[0]
    after_click = requested_regions[1]
    assert after_click == bar, f"Narrow bar shredded from {bar} into {after_click}!"
    assert "直接 type" in adapter.seen_texts[2], adapter.seen_texts[2]


@pytest.mark.asyncio
async def test_no_command_retry_rolls_back_ws_resets_after_progress_and_logs_think_n(monkeypatch, capsys) -> None:
    """Comprehensive think-layer resilience:
    1) Step 1 emits `think` alone -> rolls back broken WS output via `discard_last_output()`,
       gives targeted `think`-only hint, and logs `think_n=1` in agent.trace!
    2) Step 2 executes a healthy `click` -> resets consecutive empty-step counter!
    3) Step 3 emits `<tool_call>` XML -> still retries (not killed by Step 1's earlier blip!),
       rolls back broken WS output again, and gives XML-specific hint!
    4) Step 4 finishes cleanly with `done` AND archived local context strips internal `think` lines!
    """
    from io import BytesIO
    from PIL import Image

    from freefall.config import Config
    from freefall.live.qwen_direct import QwenDirectLiveAgent
    from freefall.server.session import Session
    from freefall.stardive.adapters.base import ModelSessionAdapter, TurnTelemetry
    from freefall.types import Frame

    class _RollbackTrackingAdapter(ModelSessionAdapter):
        arch = "realtime_ws"
        model = "qwen3.8-omni-flash-realtime"
        name = "stub:no-cmd-recovery"

        def __init__(self, replies: list[str]) -> None:
            super().__init__()
            self._replies = list(replies)
            self.seen_texts: list[str] = []
            self.discard_calls: int = 0

        async def discard_last_output(self) -> list[str]:
            self.discard_calls += 1
            return [f"item_bad_{self.discard_calls}"]

        async def stream_turn(self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None):
            self.seen_texts.append(user_text or "")
            txt = self._replies.pop(0) if self._replies else "done ok\n"
            self.last_telemetry = TurnTelemetry(
                model=self.model,
                arch=self.arch,
                audio_mode="text_only",
                ttft_ms=12.0,
                decode_ms=42.0,
                raw_text=txt,
            )
            yield txt

    class _RecordingWS:
        def __init__(self) -> None:
            self.says: list[str] = []

        async def send(self, raw) -> None:
            if isinstance(raw, str):
                msg = json.loads(raw)
                if msg.get("type") == "say":
                    self.says.append((msg.get("data") or {}).get("text", ""))

    buf = BytesIO()
    Image.new("RGB", (1120, 728), (36, 40, 48)).save(buf, format="JPEG", quality=80)
    base_jpeg = buf.getvalue()

    ws = _RecordingWS()
    session = Session(Config(stt="none", provider="fake:scripted", decider="local"), ws)
    session.mode = "drive"
    session.modes.add("drive")
    session.capabilities = {"live"}

    adapter = _RollbackTrackingAdapter(
        [
            "think 找飞书输入框\n",  # Step 1: think ONLY -> retry #1 + WS rollback!
            "think 点输入框\nclick 500 500\n",  # Step 2: real action -> resets consecutive empty counter!
            "<tool_call><function=computer_use></tool_call>\n",  # Step 3: XML blip -> retry #2 + WS rollback!
            "think 见已完成\ndone 已完成发消息。\n",  # Step 4: clean finish!
        ]
    )
    agent = QwenDirectLiveAgent(
        session,
        "qwen-direct:qwen3.8-omni-flash-realtime",
        adapter=adapter,
        max_steps=8,
    )
    session.live = agent
    await agent.start()
    cruise = Frame(
        jpeg=base_jpeg,
        width=1120,
        height=728,
        seq=1,
        t=1.0,
        meta={"display": 1, "region": [0, 0, 1470, 956], "scale": 2.0, "meta_received": True},
    )
    session.ring.push(cruise)
    agent._latest_frame = cruise

    async def fake_dispatch(cmd, *args, **kwargs):
        if cmd.verb == "click":
            return "dispatched_check_new_frame", "observe"
        if cmd.verb == "done":
            return "done", "done"
        return "ok", "continue"

    monkeypatch.setattr(agent, "_dispatch_dsl", fake_dispatch)
    capsys.readouterr()
    await agent.run_text_once("在飞书发新年祝福")
    err_log = capsys.readouterr().err
    await agent.close()

    # Never failed with "未能识别有效操作"; completed cleanly!
    assert any("已完成发消息" in s for s in ws.says), ws.says
    assert not any("未能识别有效操作" in s for s in ws.says), ws.says
    # Both broken steps rolled back via WS discard_last_output()!
    assert adapter.discard_calls == 2
    # Targeted hints sent for think-only and XML failures!
    assert "省略 think" in adapter.seen_texts[1], adapter.seen_texts[1]
    assert "XML" in adapter.seen_texts[3], adapter.seen_texts[3]
    # agent.trace prints content-free `think_n=1` and `decode_ms=42`!
    assert "think_n=1" in err_log, err_log
    assert "decode_ms=42" in err_log, err_log
    # Local context archive never stores raw internal `think` lines!
    snap = agent.context.live_snapshot()
    assert "think 找飞书输入框" not in snap and "think 点输入框" not in snap and "think 见已完成" not in snap


@pytest.mark.asyncio
async def test_no_command_retry_preserves_l1_roi_and_exhausted_fallback_rolls_back_ws(monkeypatch) -> None:
    """Think-only retry inside L1 ROI must keep L1 zoom; exhausted fallback must roll back WS & hide think."""
    from io import BytesIO

    from PIL import Image

    from freefall.config import Config
    from freefall.live.qwen_direct import QwenDirectLiveAgent
    from freefall.server.session import Session
    from freefall.stardive.adapters.base import ModelSessionAdapter, TurnTelemetry
    from freefall.types import Frame

    class _Adapter(ModelSessionAdapter):
        arch = "realtime_ws"
        model = "qwen3.8-omni-flash-realtime"
        name = "stub:l1-retry"

        def __init__(self, replies: list[str]) -> None:
            super().__init__()
            self._replies = list(replies)
            self.discard_calls = 0
            self.seen_frames: list[tuple[int, int]] = []

        async def discard_last_output(self) -> list[str]:
            self.discard_calls += 1
            return [f"rb_{self.discard_calls}"]

        async def stream_turn(self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None):
            if frame is not None:
                self.seen_frames.append((frame.width, frame.height))
            txt = self._replies.pop(0) if self._replies else "think 卡住了\n"
            self.last_telemetry = TurnTelemetry(model=self.model, arch=self.arch, audio_mode="text_only", raw_text=txt)
            yield txt

    class _WS:
        def __init__(self) -> None:
            self.says: list[str] = []

        async def send(self, raw) -> None:
            if isinstance(raw, str):
                msg = json.loads(raw)
                if msg.get("type") == "say":
                    self.says.append((msg.get("data") or {}).get("text", ""))

    b_full = BytesIO()
    Image.new("RGB", (1120, 728), (30, 30, 30)).save(b_full, format="JPEG", quality=80)

    ws = _WS()
    session = Session(Config(stt="none", provider="fake:scripted", decider="local"), ws)
    session.mode = "drive"
    session.modes.add("drive")
    session.capabilities = {"live", "frame.inspect", "frame.inspect.region", "frame.inspect.id"}
    session.displays = {1: {"id": 1, "width_pt": 1470, "height_pt": 956, "scale": 2.0}}
    session.active_display = 1

    # Step 1: inspect L1 -> Step 2 (L1): think ONLY (retry #1, MUST keep L1!) -> Step 3 (L1): think ONLY (fallback!)
    adapter = _Adapter(["inspect 500 500\n", "think 见输入框\n", "think 仍只思考\n"])
    agent = QwenDirectLiveAgent(session, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter, max_steps=6)
    session.live = agent
    await agent.start()
    cruise = Frame(
        jpeg=b_full.getvalue(),
        width=1120,
        height=728,
        seq=1,
        t=1.0,
        meta={"display": 1, "region": [0, 0, 1470, 956], "scale": 2.0, "meta_received": True},
    )
    session.ring.push(cruise)
    agent._latest_frame = cruise
    monkeypatch.setattr(agent, "_has_crop_context", lambda: True)
    requested_regions: list[tuple[int, int, int, int]] = []
    roi_seq = [10]

    async def fake_request_roi(raw_f, req_region, *, authority=None):
        reg = tuple(int(v) for v in req_region)
        requested_regions.append(reg)
        roi_seq[0] += 1
        agent._last_hires_status = "ok"
        pw = max(64, round(2940 * reg[2] / 1000.0))
        ph = max(64, round(1912 * reg[3] / 1000.0))
        b = BytesIO()
        Image.new("RGB", (min(1120, pw), min(728, ph)), (50, 60, 70)).save(b, format="JPEG", quality=80)
        return (
            Frame(
                jpeg=b.getvalue(),
                width=pw,
                height=ph,
                seq=roi_seq[0],
                t=raw_f.t + 0.05,
                meta={
                    "display": 1,
                    "region": [0, 0, 1470, 956],
                    "scale": 2.0,
                    "meta_received": True,
                    "crop_region": [float(v) for v in reg],
                },
            ),
            raw_f,
        )

    monkeypatch.setattr(agent, "_request_roi_frame", fake_request_roi)
    await agent.run_text_once("给同事发消息")
    await agent.close()

    # Step 1 triggered L1 inspect; Step 2 think-only retry MUST keep exact L1 ROI (len == 2, identical region)!
    assert len(requested_regions) == 2 and requested_regions[0] == requested_regions[1], requested_regions
    # Both broken think-only steps rolled back via WS discard_last_output() (retry + exhausted fallback)!
    assert adapter.discard_calls == 2
    assert any("未能识别有效操作" in s for s in ws.says), ws.says
    snap = agent.context.live_snapshot()
    assert "think 见输入框" not in snap and "think 仍只思考" not in snap


@pytest.mark.asyncio
async def test_l1_viewport_ownership_dead_click_coords_zero_drift_and_stale_target_no_evict(monkeypatch) -> None:
    """Verify 3 viewport-ownership invariants observed in Gomoku logs:
    1) A 1st `no_visual_change` click inside L1 stays in L1 (never hijacks to L2) and reports
       the exact viewport-local dead-click coordinate `(lx, ly)` plus recent dead spots.
    2) Sticky ROI reuses the exact integer `step_requested_region` so fractional client `crop_region`
       rounding NEVER causes +1..2px per-step region drift.
    3) A transient `stale_target` refusal (dynamic screen update) does NOT increment
       `sticky_roi_no_change_streak`, so `stale_target` + 2 dead clicks still stays in L1.
    """
    from io import BytesIO

    from PIL import Image

    from freefall.config import Config
    from freefall.live.qwen_direct import QwenDirectLiveAgent
    from freefall.server.session import Session
    from freefall.stardive.adapters.base import ModelSessionAdapter, TurnTelemetry
    from freefall.types import Frame

    class _Adapter(ModelSessionAdapter):
        arch = "realtime_ws"
        model = "qwen3.8-omni-flash-realtime"
        name = "stub:viewport-own"

        def __init__(self, replies: list[str]) -> None:
            super().__init__()
            self._replies = list(replies)
            self.seen_texts: list[str] = []

        async def stream_turn(self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None):
            self.seen_texts.append(user_text or "")
            txt = self._replies.pop(0) if self._replies else "done ok\n"
            self.last_telemetry = TurnTelemetry(model=self.model, arch=self.arch, audio_mode="text_only", raw_text=txt)
            yield txt

    class _NoopWS:
        async def send(self, raw) -> None:
            return None

    b_full = BytesIO()
    Image.new("RGB", (1120, 728), (32, 36, 44)).save(b_full, format="JPEG", quality=80)
    session = Session(Config(stt="none", provider="fake:scripted", decider="local"), _NoopWS())
    session.mode = "drive"
    session.modes.add("drive")
    session.capabilities = {"live", "frame.inspect", "frame.inspect.region", "frame.inspect.id"}
    session.displays = {1: {"id": 1, "width_pt": 1470, "height_pt": 956, "scale": 2.0}}
    session.active_display = 1

    adapter = _Adapter(
        [
            "think 聚棋盘\ninspect 200 100 600 700\n",  # Step 1: enter L1 exact box (200, 100, 600, 700)
            "think 点空位\nclick 400 500\n",  # Step 2 (L1): stale_target (dynamic opponent move!)
            "think 换位点\nclick 450 500\n",  # Step 3 (L1): no_visual_change #1 -> stays L1, reports (450, 500)
            "think 再换位\nclick 550 500\n",  # Step 4 (L1): no_visual_change #2 -> STILL stays L1, reports (550, 500) + (450, 500)
            "done 结束\n",  # Step 5
        ]
    )
    agent = QwenDirectLiveAgent(session, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter, max_steps=8)
    session.live = agent
    await agent.start()
    cruise = Frame(
        jpeg=b_full.getvalue(),
        width=1120,
        height=728,
        seq=1,
        t=1.0,
        meta={"display": 1, "region": [0, 0, 1470, 956], "scale": 2.0, "meta_received": True},
    )
    session.ring.push(cruise)
    agent._latest_frame = cruise
    monkeypatch.setattr(agent, "_has_crop_context", lambda: True)

    requested_regions: list[tuple[int, int, int, int]] = []
    roi_seq = [10]

    async def fake_request_roi_with_float_rounding(raw_f, req_region, *, authority=None):
        reg = tuple(int(v) for v in req_region)
        requested_regions.append(reg)
        roi_seq[0] += 1
        agent._last_hires_status = "ok"
        b = BytesIO()
        Image.new("RGB", (900, 640), (48, 52, 60)).save(b, format="JPEG", quality=80)
        # Simulate ScreenCaptureKit even-pixel rounding returning height +0.6 norm larger than requested!
        return (
            Frame(
                jpeg=b.getvalue(),
                width=1470,
                height=956,
                seq=roi_seq[0],
                t=raw_f.t + 0.05,
                meta={
                    "display": 1,
                    "region": [0, 0, 1470, 956],
                    "scale": 2.0,
                    "meta_received": True,
                    "crop_region": [float(reg[0]), float(reg[1]), float(reg[2]), float(reg[3]) + 0.6],
                },
            ),
            raw_f,
        )

    dispatch_outcomes = [
        ("stale_target", "observe"),
        ("dispatched_no_visual_change", "observe"),
        ("dispatched_no_visual_change", "observe"),
    ]

    async def fake_dispatch(cmd, *args, **kwargs):
        if cmd.verb == "inspect":
            return "scheduled_inspect", "inspect"
        if cmd.verb == "click":
            return dispatch_outcomes.pop(0) if dispatch_outcomes else ("dispatched_check_new_frame", "observe")
        if cmd.verb == "done":
            return "done", "done"
        return "ok", "continue"

    monkeypatch.setattr(agent, "_request_roi_frame", fake_request_roi_with_float_rounding)
    monkeypatch.setattr(agent, "_dispatch_dsl", fake_dispatch)

    await agent.run_text_once("继续下五子棋")
    await agent.close()

    # All 4 ROI frames stayed on the EXACT initial L1 box (200, 100, 600, 700) — zero drift, zero L2 hijack,
    # and stale_target did NOT cause premature eviction to L0!
    assert len(requested_regions) == 4, requested_regions
    assert all(r == requested_regions[0] for r in requested_regions), f"ROI drifted or hijacked: {requested_regions}"
    # Dead-click local coordinates projected cleanly into L1 hints!
    assert "(450, 500)" in adapter.seen_texts[3], adapter.seen_texts[3]
    assert "(550, 500)" in adapter.seen_texts[4] and "(450, 500)" in adapter.seen_texts[4], adapter.seen_texts[4]
