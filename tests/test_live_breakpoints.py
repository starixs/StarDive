"""Tests for breakpoint telemetry, no_command_retry WS rollback, and tel.decode_ms compat."""

from __future__ import annotations

import asyncio
import json
from collections import deque
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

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


def test_qwen_realtime_ws_history_summary_separates_output_items_from_user_items() -> None:
    async def _run() -> None:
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

    asyncio.run(_run())


def test_qwen_realtime_read_native_vad_tracks_output_item_ids() -> None:
    async def _run() -> None:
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

    asyncio.run(_run())


def test_private_replay_preserves_breakpoint_telemetry_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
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

    asyncio.run(_run())


def test_no_command_retry_rolls_back_ws_resets_after_progress_and_logs_think_n(monkeypatch, capsys) -> None:
    """Comprehensive think-layer resilience:
    1) Step 1 emits `think` alone -> rolls back broken WS output via `discard_last_output()`,
       gives targeted `think`-only hint, and logs `think_n=1` in agent.trace!
    2) Step 2 executes a healthy `click` -> resets consecutive empty-step counter!
    3) Step 3 emits `<tool_call>` XML -> still retries (not killed by Step 1's earlier blip!),
       rolls back broken WS output again, and gives XML-specific hint!
    4) Step 4 finishes cleanly with `done` AND archived local context strips internal `think` lines!
    """

    async def _run() -> None:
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
                    if msg.get("type") == "say" or (
                        msg.get("type") == "live.transcript" and (msg.get("data") or {}).get("role") == "agent"
                    ):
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
                "think 找飞书输入框\n",
                "think 点输入框\nclick 500 500\n",
                "<tool_call><function=computer_use></tool_call>\n",
                "think 见已完成\ndone 已完成发消息。\n",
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

        assert any("已完成发消息" in s for s in ws.says), ws.says
        assert not any("未能识别有效操作" in s for s in ws.says), ws.says
        assert adapter.discard_calls == 2
        assert "省略 think" in adapter.seen_texts[1], adapter.seen_texts[1]
        assert "XML" in adapter.seen_texts[3], adapter.seen_texts[3]
        assert "think_n=1" in err_log, err_log
        assert "decode_ms=42" in err_log, err_log
        snap = agent.context.live_snapshot()
        assert "think 找飞书输入框" not in snap and "think 点输入框" not in snap and "think 见已完成" not in snap

    asyncio.run(_run())


def test_no_command_retry_preserves_l1_roi_and_exhausted_fallback_rolls_back_ws(monkeypatch) -> None:
    """Think-only retry inside L1 ROI must keep L1 zoom; exhausted fallback must roll back WS & hide think."""

    async def _run() -> None:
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

        assert len(requested_regions) == 2 and requested_regions[0] == requested_regions[1], requested_regions
        assert adapter.discard_calls == 2
        assert any("未能识别有效操作" in s for s in ws.says), ws.says
        snap = agent.context.live_snapshot()
        assert "think 见输入框" not in snap and "think 仍只思考" not in snap

    asyncio.run(_run())


def test_qwen_direct_handles_stub_telemetry_without_decode_ms_attribute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Regression (#1081/#1085 review): stub telemetry objects omitting `decode_ms` (or setting it to None)
    must not raise AttributeError/TypeError during replay recording or agent.trace emission."""

    async def _run() -> None:
        from freefall.config import Config
        from freefall.live.qwen_direct import QwenDirectLiveAgent
        from freefall.server.session import Session
        from freefall.stardive.adapters.base import ModelSessionAdapter
        from freefall.stardive.private_replay import replay_root
        from freefall.types import Frame

        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        assert replay_root().is_relative_to(tmp_path)

        class _MinimalTelAdapter(ModelSessionAdapter):
            arch = "realtime_ws"
            model = "qwen3.8-omni-flash-realtime"
            name = "stub:no-decode-ms"

            async def stream_turn(self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None):
                # Deliberately omit `decode_ms` on last_telemetry to mirror minimal test stubs.
                self.last_telemetry = SimpleNamespace(
                    model=self.model,
                    arch=self.arch,
                    audio_mode="text_only",
                    error="",
                    cancelled=False,
                    ttft_ms=10.0,
                    total_ms=25.0,
                    input_tokens=100,
                    output_tokens=12,
                    audio_tokens=0,
                    image_tokens=0,
                    cached_tokens=0,
                    raw_text="done ok\n",
                )
                yield "done ok\n"

        class _NoopWS:
            async def send(self, raw) -> None:
                return None

        buf = BytesIO()
        Image.new("RGB", (640, 400), (20, 20, 20)).save(buf, format="JPEG", quality=80)
        session = Session(Config(stt="none", provider="fake:scripted", decider="local"), _NoopWS())
        session.mode = "drive"
        session.modes.add("drive")
        session.capabilities = {"live"}

        agent = QwenDirectLiveAgent(
            session,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=_MinimalTelAdapter(),
            max_steps=3,
            record_replay=True,
        )
        session.live = agent
        await agent.start()
        cruise = Frame(
            jpeg=buf.getvalue(),
            width=640,
            height=400,
            seq=1,
            t=1.0,
            meta={"display": 1, "region": [0, 0, 640, 400], "scale": 1.0, "meta_received": True},
        )
        session.ring.push(cruise)
        agent._latest_frame = cruise

        capsys.readouterr()
        await agent.run_text_once("测试")
        err_log = capsys.readouterr().err
        await agent.close()

        assert "decode_ms=" not in err_log
        index_files = list(tmp_path.rglob("index.html"))
        assert index_files
        html = index_files[0].read_text(encoding="utf-8")
        raw = html.split('<script id="trace" type="application/json">', 1)[1].split("</script>", 1)[0]
        rows = json.loads(raw)["events"]
        end_row = next(r for r in rows if r.get("kind") == "model_end")
        assert end_row["decode_ms"] == 0.0

    asyncio.run(_run())


def test_native_vad_step0_think_only_retries_and_rolls_back_ws(monkeypatch) -> None:
    """Regression (P1-5): on native-VAD step 0, if the model emits `think` alone (no executable command),
    the agent must roll back the broken WS output and retry instead of silently dropping the voice turn,
    while truly silent empty responses with no transcript remain quiet."""

    async def _run() -> None:
        from freefall.config import Config
        from freefall.live.qwen_direct import QwenDirectLiveAgent
        from freefall.live.qwen_native_vad import NativeVoiceTurn
        from freefall.server.session import Session
        from freefall.stardive.adapters.base import ModelSessionAdapter, TurnTelemetry
        from freefall.types import Frame

        class _NativeStep0Adapter(ModelSessionAdapter):
            arch = "realtime_ws"
            model = "qwen3.8-omni-flash-realtime"
            name = "stub:native-step0"

            def __init__(self) -> None:
                super().__init__()
                self.discard_calls = 0
                self.stream_calls = 0

            async def discard_last_output(self) -> list[str]:
                self.discard_calls += 1
                return [f"vad_bad_{self.discard_calls}"]

            async def stream_turn(self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None):
                self.stream_calls += 1
                txt = "done 已打开计算器。\n"
                self.last_telemetry = TurnTelemetry(
                    model=self.model, arch=self.arch, audio_mode="text_only", raw_text=txt
                )
                yield txt

        class _RecordingWS:
            def __init__(self) -> None:
                self.says: list[str] = []

            async def send(self, raw) -> None:
                if isinstance(raw, str):
                    msg = json.loads(raw)
                    if msg.get("type") == "say" or (
                        msg.get("type") == "live.transcript" and (msg.get("data") or {}).get("role") == "agent"
                    ):
                        self.says.append((msg.get("data") or {}).get("text", ""))

        buf = BytesIO()
        Image.new("RGB", (640, 400), (24, 28, 36)).save(buf, format="JPEG", quality=80)
        ws = _RecordingWS()
        session = Session(Config(stt="none", provider="fake:scripted", decider="local"), ws)
        session.mode = "drive"
        session.modes.add("drive")
        session.capabilities = {"live"}

        adapter = _NativeStep0Adapter()
        agent = QwenDirectLiveAgent(session, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter, max_steps=4)
        session.live = agent
        await agent.start()

        cruise = Frame(
            jpeg=buf.getvalue(),
            width=640,
            height=400,
            seq=1,
            t=1.0,
            meta={"display": 1, "region": [0, 0, 640, 400], "scale": 1.0, "meta_received": True},
        )
        session.ring.push(cruise)
        agent._latest_frame = cruise

        nv_turn = NativeVoiceTurn(
            authority=agent._capture_authority(),
            key=(1, "test"),
            onset_ts=1.0,
            barge_in=False,
            raw_frame=cruise,
            transcript="打开计算器",
            telemetry=TurnTelemetry(
                model=adapter.model,
                arch=adapter.arch,
                audio_mode="native_semantic_vad_ec",
                raw_text="think 找计算器\n",
            ),
        )
        nv_turn.delta_queue.put_nowait("think 找计算器\n")
        nv_turn.delta_queue.put_nowait(None)
        nv_turn.response_ready.set()

        await agent._run_utterance(
            audio_pcm=None,
            text_input=False,
            native_vad_turn=nv_turn,
        )
        assert adapter.discard_calls == 1, "Step-0 native-VAD think-only output must be rolled back via WS"
        assert adapter.stream_calls == 1, "Step-0 native-VAD think-only output must trigger retry step"
        assert any("已打开计算器" in s for s in ws.says), ws.says

        # Negative control: empty native-VAD turn with no transcript and no think/XML must stay silent.
        ws.says.clear()
        silent_turn = NativeVoiceTurn(
            authority=agent._capture_authority(),
            key=(2, "test"),
            onset_ts=2.0,
            barge_in=False,
            raw_frame=cruise,
            transcript="",
            telemetry=TurnTelemetry(
                model=adapter.model,
                arch=adapter.arch,
                audio_mode="native_semantic_vad_ec",
                raw_text="",
            ),
        )
        silent_turn.delta_queue.put_nowait(None)
        silent_turn.response_ready.set()
        await agent._run_utterance(
            audio_pcm=None,
            text_input=False,
            native_vad_turn=silent_turn,
        )
        await agent.close()

        assert adapter.discard_calls == 1
        assert adapter.stream_calls == 1
        assert ws.says == []

    asyncio.run(_run())
