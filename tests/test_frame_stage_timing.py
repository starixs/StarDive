"""Offline tests for frame-anchored single-clock-domain stage timing traces."""

from __future__ import annotations

import asyncio
import io
import json
import math
from typing import AsyncIterator

from PIL import Image

from freefall.agent_trace import MAX_LINE_LEN, format_agent_trace, sanitize_agent_trace_line
from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.live.qwen_duplex import QwenDuplex, Speech
from freefall.live.speaker_lock import SpeakerExecutionLock
from freefall.server.session import HEADER, Session
from freefall.stardive.action_barrier import (
    StepDispatchClock,
    _delta_ms,
    _valid_nonneg_client_ts,
    compute_step_stage_timing,
)
from freefall.stardive.adapters.base import ModelSessionAdapter, TurnTelemetry
from freefall.stardive.adapters.qwen_realtime import QwenRealtimeAdapter
from freefall.stardive.dsl import parse_dsl_line
from freefall.stardive.eou import EOUState
from freefall.types import Frame


def _jpeg(w: int = 1280, h: int = 800, color=(210, 210, 210)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


async def _push_frame(s: Session, seq: int, client_ts: float, captured: float, *, color=(210, 210, 210)) -> None:
    s.media(HEADER.pack(1, client_ts, seq) + _jpeg(color=color))
    await s.receive(
        json.dumps(
            {
                "type": "media.frame.meta",
                "id": f"m_{seq}",
                "session": s.id,
                "ts": client_ts,
                "data": {
                    "seq": seq,
                    "width": 1280,
                    "height": 800,
                    "display": 1,
                    "scale": 2,
                    "captured": captured,
                },
            }
        )
    )


def test_compute_step_stage_timing_keeps_clock_domains_separate():
    # Client clock is near 1000s while gateway session clock is near 5s and monotonic clock is near 500s.
    frame = Frame(
        seq=42,
        t=5.100,
        width=1280,
        height=800,
        jpeg=b"x",
        meta={"captured": 1000.000, "client_ts": 1000.018, "meta_received": True},
    )
    dispatch = StepDispatchClock()
    dispatch.record(dispatch_t=5.320, ack_t=5.355, client_at=1000.312)
    # Subsequent actions in the same step must not overwrite first-action timestamps.
    dispatch.record(dispatch_t=5.900, ack_t=5.999, client_at=1000.999)

    timing = compute_step_stage_timing(
        frame=frame,
        step_session_t=5.125,
        step_t0=500.000,
        model_submit_t=500.012,
        first_tok_t=500.162,
        first_ready_t=500.205,
        step_end_t=500.290,
        dispatch=dispatch,
        adapter_ttft_ms=61.4,
    )
    assert timing.to_trace_fields() == {
        "fseq": 42,
        "cap_send_ms": 18,
        "frame_age_ms": 25,
        "prep_ms": 12,
        "submit_tok_ms": 150,
        "ttft_ms": 61,
        "tok_ready_ms": 43,
        "disp_ack_ms": 35,
        "send_inj_ms": 294,
        "cap_inj_ms": 312,
        "dur_ms": 290,
    }


def test_compute_step_stage_timing_fails_closed_on_invalid_overflow_and_uint32_fseq():
    # F1: finite float64 timestamps whose millisecond delta overflows float must not raise OverflowError.
    assert _delta_ms(10.0, 1e308) is None
    assert _valid_nonneg_client_ts(10**400) is None

    # F4: full protocol uint32 fseq must be preserved without clamping; out-of-range rejected.
    high_frame = Frame(seq=0xFFFF_FFFF, t=10.0, width=640, height=400, jpeg=b"x", meta={})
    assert (
        compute_step_stage_timing(
            frame=high_frame,
            step_session_t=10.01,
            step_t0=1.0,
            model_submit_t=1.0,
            first_tok_t=None,
            first_ready_t=None,
            step_end_t=1.01,
        ).to_trace_fields()["fseq"]
        == 4_294_967_295
    )
    overflow_frame = Frame(seq=0x1_0000_0000, t=10.0, width=640, height=400, jpeg=b"x", meta={})
    assert (
        "fseq"
        not in compute_step_stage_timing(
            frame=overflow_frame,
            step_session_t=10.01,
            step_t0=1.0,
            model_submit_t=1.0,
            first_tok_t=None,
            first_ready_t=None,
            step_end_t=1.01,
        ).to_trace_fields()
    )

    # F5 + F7: invalid/inverted first_tok_t fails closed for submit_tok_ms without being masked by adapter_ttft_ms.
    frame = Frame(
        seq=7,
        t=10.0,
        width=640,
        height=400,
        jpeg=b"x",
        meta={"captured": 50.0, "client_ts": 49.5},  # inverted client clock
    )
    dispatch = StepDispatchClock()
    dispatch.record(dispatch_t=10.5, ack_t=10.4, client_at=math.nan)

    for bad_first_tok in (99.0, True, math.nan, math.inf):
        timing = compute_step_stage_timing(
            frame=frame,
            step_session_t=9.9,
            step_t0=100.0,
            model_submit_t=100.010,
            first_tok_t=bad_first_tok,  # type: ignore[arg-type]
            first_ready_t=100.050,
            step_end_t=100.080,
            dispatch=dispatch,
            adapter_ttft_ms=22.6,
        )
        fields = timing.to_trace_fields()
        assert fields == {
            "fseq": 7,
            "prep_ms": 10,
            "ttft_ms": 23,
            "dur_ms": 80,
        }
        assert "submit_tok_ms" not in fields
        assert "cap_send_ms" not in fields
        assert "frame_age_ms" not in fields
        assert "tok_ready_ms" not in fields
        assert "disp_ack_ms" not in fields
        assert "send_inj_ms" not in fields
        assert "cap_inj_ms" not in fields


def test_agent_trace_timing_event_allowlist_uint32_and_line_budget():
    line = format_agent_trace(
        ts="2026-12-28T03:20:00Z",
        agent="stardive",
        sid="a1b2c3d4",
        turn=12,
        step=34,
        idx=3,
        ev="timing",
        **{"in": "voice"},
        mode="drive",
        fseq=4_294_967_295,
        cap_send_ms=14,
        frame_age_ms=22,
        prep_ms=9,
        submit_tok_ms=195,
        ttft_ms=180,
        tok_ready_ms=35,
        disp_ack_ms=28,
        send_inj_ms=290,
        cap_inj_ms=304,
        dur_ms=260,
    )
    assert len(line) <= MAX_LINE_LEN
    assert "ev=timing" in line
    assert "fseq=4294967295" in line
    assert "submit_tok_ms=195" in line
    assert "cap_inj_ms=304" in line
    assert sanitize_agent_trace_line(line) == line

    out_of_range = format_agent_trace(
        ts="2026-12-28T03:20:00Z",
        agent="stardive",
        ev="timing",
        fseq=4_294_967_296,
    )
    assert "fseq=" not in out_of_range

    for bad in (
        "agent.trace ts=2026-12-28T03:20:00Z agent=stardive ev=timing cap_inj_ms=-1",
        "agent.trace ts=2026-12-28T03:20:00Z agent=stardive ev=timing fseq=abc",
        "agent.trace ts=2026-12-28T03:20:00Z agent=stardive ev=timing extra_ms=10",
    ):
        assert sanitize_agent_trace_line(bad) is None, bad


class _TimingStubAdapter(ModelSessionAdapter):
    arch = "realtime_ws"
    model = "qwen3.8-omni-flash-realtime"
    name = "stub:timing"

    def __init__(self, replies: list[str | BaseException], *, ttft_ms: float = 15.0) -> None:
        super().__init__()
        self._replies = list(replies)
        self._ttft_ms = ttft_ms

    async def stream_turn(
        self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None
    ) -> AsyncIterator[str]:
        item = self._replies.pop(0) if self._replies else "done ok\n"
        if isinstance(item, BaseException):
            raise item
        self.last_telemetry = TurnTelemetry(
            model=self.model,
            arch=self.arch,
            audio_mode="text",
            ttft_ms=self._ttft_ms,
            input_tokens=600,
            output_tokens=6,
            image_tokens=frame.tiles if frame else 0,
            raw_text=item,
        )
        for ch in item:
            yield ch


class _TimingFakeWS:
    def __init__(self, holder: list[Session | None], *, client_at: float) -> None:
        self._holder = holder
        self._client_at = client_at

    async def send(self, raw) -> None:
        msg = json.loads(raw) if isinstance(raw, str) else {}
        s = self._holder[0]
        if s is None or msg.get("type") != "computer.commands":
            return
        for item in (msg.get("data") or {}).get("cmds") or []:
            s.resolve(item["cmd_id"], {"ok": True, "at": self._client_at, "observed": {"via": "hid-events"}})
            seq = s.ring.seq + 1
            post_t = self._client_at + 0.040

            async def _push_after(seq=seq, post_t=post_t):
                await _push_frame(s, seq, post_t, post_t - 0.010, color=(40, 140, 220))

            asyncio.get_running_loop().create_task(_push_after())


def test_qwen_direct_emits_exact_timing_without_leaking_dispatch_to_next_step(capsys):
    async def _run():
        holder: list[Session | None] = [None]
        ws = _TimingFakeWS(holder, client_at=10.312)
        s = Session(Config(stt="none"), ws)
        holder[0] = s
        s.owner = True
        s.mode = "drive"
        s.modes.add("drive")
        s.capture_mode = "screen"

        adapter = _TimingStubAdapter(["click 500 500\n", "done clicked\n"])
        agent = QwenDirectLiveAgent(
            s,
            "raixis:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=4,
            heartbeat_s=0.15,
        )
        s.live = agent
        await agent.start()
        await _push_frame(s, 1, 10.020, 10.000)

        await agent._run_utterance(None, "click center", text_input=True)
        await agent.close()
        return agent

    agent = asyncio.run(_run())
    err = capsys.readouterr().err
    traces = [ln for ln in err.splitlines() if ln.startswith("agent.trace ")]
    timing_lines = [ln for ln in traces if "ev=timing" in ln]
    # S2: exact step count and no dispatch leakage into step 2 (done).
    assert len(timing_lines) == 2
    for ln in timing_lines:
        assert sanitize_agent_trace_line(ln) == ln

    records = list(agent.stats["stage_timings"])
    assert len(records) == 2
    assert [row["step_cause"] for row in records] == ["initial", "post_input"]
    assert "step_cause=initial" in timing_lines[0]
    assert "step_cause=post_input" in timing_lines[1]
    assert records[0]["turn"] == 1
    assert records[0]["step"] == 1
    assert records[0]["idx"] == 0
    assert records[0]["fseq"] == 1
    assert records[0]["cap_send_ms"] == 20
    assert records[0]["cap_inj_ms"] == 312
    assert records[0]["send_inj_ms"] == 292
    assert "disp_ack_ms" in records[0]
    assert "submit_tok_ms" in records[0]
    assert records[0]["ttft_ms"] == 15

    assert records[1]["turn"] == 1
    assert records[1]["step"] == 2
    assert records[1]["idx"] == 1
    assert records[1]["fseq"] == 2
    assert records[1]["cap_send_ms"] == 10
    for key in ("disp_ack_ms", "send_inj_ms", "cap_inj_ms"):
        assert key not in records[1]
        assert f"{key}=" not in timing_lines[1]


def test_live_step_cause_uses_only_unambiguous_control_and_receipts():
    from freefall.agent_trace import next_step_cause

    assert next_step_cause("observe", ["click->dispatched_check_new_frame"]) == "post_input"
    assert next_step_cause("observe", ["click->dispatched_no_visual_change"]) == "no_visual_change"
    assert next_step_cause("observe", ["type->field_value_verified"]) == "verified_input"
    assert next_step_cause("inspect", ["done->done_needs_hires_verify"]) == "verify_done"
    assert next_step_cause("observe", ["done->no_change_done_retry"]) == "verify_done"
    assert next_step_cause("observe", ["answer->hollow_done_retry"]) == "verify_done"
    assert next_step_cause("inspect", ["inspect->scheduled_inspect"]) == "inspect"
    assert next_step_cause("observe", ["wait->waited(100ms,paced)"]) == "wait"
    assert next_step_cause("recall", ["load_history->recalled(7)"]) == "recall"
    assert next_step_cause("observe", ["no_command_retry"]) == "empty_retry"
    assert next_step_cause("observe", []) == "unknown"
    assert next_step_cause("observe", ["type->private_label"]) == "unknown"
    assert next_step_cause("observe", ["type->field_value_verified", "wait->waited(1ms)"]) == "unknown"
    assert next_step_cause("continue", ["type->field_value_verified"]) == "unknown"
    assert next_step_cause("observe", ["type->effect_unknown"]) == "unknown"


def test_qwen_direct_handles_huge_float64_client_ts_without_overflow():
    """F1 E2E: protocol-valid 1e308 client_ts must not abort a turn with OverflowError."""

    async def _run():
        holder: list[Session | None] = [None]
        ws = _TimingFakeWS(holder, client_at=10.312)
        s = Session(Config(stt="none"), ws)
        holder[0] = s
        s.owner = True
        s.mode = "drive"
        s.modes.add("drive")
        s.capture_mode = "screen"

        agent = QwenDirectLiveAgent(
            s,
            "raixis:qwen3.8-omni-flash-realtime",
            adapter=_TimingStubAdapter(["done ok\n"]),
            max_steps=2,
            heartbeat_s=0.15,
        )
        s.live = agent
        await agent.start()
        await _push_frame(s, 1, 1e308, 10.0)
        await agent._run_utterance(None, "finish", text_input=True)
        await agent.close()
        return agent

    agent = asyncio.run(_run())
    assert agent.stats["last_error"] == ""
    records = list(agent.stats["stage_timings"])
    assert len(records) == 1
    assert records[0]["fseq"] == 1
    assert "cap_send_ms" not in records[0]


def test_qwen_direct_records_timing_on_error_without_stale_telemetry_and_omits_frame_on_audio_deny():
    """F3 + M2 + F6: errors emit ev=timing without inheriting prior ttft_ms; audio-only deny omits frame."""

    async def _run():
        holder: list[Session | None] = [None]
        ws = _TimingFakeWS(holder, client_at=10.312)
        s = Session(Config(stt="none"), ws)
        holder[0] = s
        s.owner = True
        s.mode = "drive"
        s.modes.add("drive")
        s.capture_mode = "screen"

        adapter = _TimingStubAdapter(["done first\n", ConnectionError("boom")], ttft_ms=88.0)
        agent = QwenDirectLiveAgent(
            s,
            "raixis:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=2,
            heartbeat_s=0.15,
        )
        s.live = agent
        await agent.start()
        await _push_frame(s, 1, 10.020, 10.000)

        await agent._run_utterance(None, "step 1", text_input=True)
        await agent._run_utterance(None, "step 2 fails", text_input=True)

        # F6: audio-only confirm deny with cached frame and zero dispatch must omit frame anchor.
        from freefall.live.qwen_direct import _PendingConfirm

        agent._pending_confirm = _PendingConfirm(
            token="tok_1",
            summary="confirm delete",
            cmd=parse_dsl_line("click 500 500"),
            line="click 640 400",
            mode="drive",
            sensitive_intent=True,
            goal_text="delete item",
        )
        adapter._replies.append("confirm_deny\n")
        await agent._run_utterance(b"\x00\x01" * 1600, "", text_input=False)
        await agent.close()
        return agent

    agent = asyncio.run(_run())
    records = list(agent.stats["stage_timings"])
    assert len(records) == 3
    assert [r["step_cause"] for r in records] == ["initial"] * 3
    assert records[0]["ttft_ms"] == 88
    # Step 2 failed before new telemetry: must still emit timing, and must NOT inherit step 1's ttft_ms.
    assert records[1]["turn"] == 2
    assert "ttft_ms" not in records[1]
    assert "dur_ms" in records[1]
    # Step 3 audio-only confirm_deny: zero dispatch, no frame sent -> no fseq/cap_send_ms/frame_age_ms.
    assert records[2]["turn"] == 3
    for key in ("fseq", "cap_send_ms", "frame_age_ms"):
        assert key not in records[2]


def test_duplex_preview_anchors_preview_frame_and_preserves_model_latency():
    """M1: duplex preview must anchor to c.frame (not later heartbeat) and record non-zero submit_tok_ms."""

    class _FakePreviewTransport:
        def __init__(self, adapter: QwenRealtimeAdapter) -> None:
            self._adapter = adapter

        async def commit(self, epoch, uid, *, audio_pcm, frame, on_delta):
            await asyncio.sleep(0.06)
            self._adapter.last_telemetry = TurnTelemetry(
                model=self._adapter.model,
                arch=self._adapter.arch,
                audio_mode="audio",
                ttft_ms=62.0,
                input_tokens=400,
                output_tokens=4,
                image_tokens=frame.tiles if frame else 0,
                raw_text="done ok\n",
            )
            on_delta("done ok\n")

        async def wait_capacity(self, *args, **kwargs):
            return None

        async def send(self, *args, **kwargs):
            return None

        async def retire(self, *args, **kwargs):
            return None

        def mark_cancelled(self, epoch):
            return None

        async def close(self):
            return None

    async def _run():
        holder: list[Session | None] = [None]
        s = Session(Config(stt="none"), _TimingFakeWS(holder, client_at=10.5))
        holder[0] = s
        s.owner = True
        s.mode = "drive"
        s.modes.add("drive")
        s.capture_mode = "screen"

        adapter = QwenRealtimeAdapter(api_key="test", model="qwen3.8-omni-flash-realtime")
        agent = QwenDirectLiveAgent(
            s,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=2,
            heartbeat_s=0.15,
        )
        speaker = SpeakerExecutionLock(s.id, None)
        duplex = QwenDuplex(agent, speaker, None, None)
        duplex.transport = _FakePreviewTransport(adapter)
        agent.duplex = duplex
        s.live = agent
        await agent.start()

        img = _jpeg(1280, 800, color=(120, 130, 140))
        s.media(HEADER.pack(1, 10.020, 1) + img)
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 10.020,
                    "data": {"seq": 1, "width": 1280, "height": 800, "display": 1, "scale": 2, "captured": 10.000},
                }
            )
        )
        c = Speech(authority=agent._capture_authority(), key=(1, "1"), onset=0.0, busy=False, permit=speaker)
        c.eou.pcm_buf.extend(b"\x00\x01" * 1600)
        c.eou.state = EOUState.COMMITTED
        c.sent = len(c.eou.pcm_buf)
        duplex.owner = c
        duplex.active = c
        duplex.preview(c)
        assert c.preview is not None
        await c.preview

        # Identical-pixel heartbeat frame arrives after preview finished.
        s.media(HEADER.pack(1, 10.220, 2) + img)
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_2",
                    "session": s.id,
                    "ts": 10.220,
                    "data": {"seq": 2, "width": 1280, "height": 800, "display": 1, "scale": 2, "captured": 10.200},
                }
            )
        )

        await agent._run_utterance(bytes(c.eou.pcm_buf), "", text_input=False, prestreamed_audio=True)
        await agent.close()
        return agent

    agent = asyncio.run(_run())
    records = list(agent.stats["stage_timings"])
    assert len(records) == 1
    assert records[0]["fseq"] == 1
    assert records[0]["step_cause"] == "unknown"
    assert records[0]["submit_tok_ms"] >= 40
    assert records[0]["ttft_ms"] == 62
    assert "tok_ready_ms" not in records[0]
