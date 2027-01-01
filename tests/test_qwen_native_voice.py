"""Offline tests for Qwen3.8-Omni-Flash-Realtime native audio output + run_dsl tool calling."""

from __future__ import annotations

import asyncio
import base64
import json
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from freefall import raixis_auth
from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.live.qwen_native_vad import NativeVoiceTurn, QwenNativeVadDuplex, _is_probe_noise_or_echo
from freefall.live.speaker_lock import SpeakerExecutionLock
from freefall.server.session import HEADER, Session
from freefall.stardive.adapters import qwen_realtime
from freefall.stardive.adapters.qwen_realtime import QwenRealtimeAdapter, _classify_tool_receipt
from freefall.stardive.audio import CHUNK_BYTES
from freefall.stardive.audio_gate import GateEvent
from freefall.stardive.context import ContextManager, DEFAULT_SYSTEM_PROMPT
from freefall.stardive.focus_policy import looks_like_hollow_promise_done


def _jpeg(w: int = 640, h: int = 400, color: tuple[int, int, int] = (220, 230, 240)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _force_single_channel_ab_mode(monkeypatch):
    """Legacy single-channel (Group A) native-voice tests pin STARDIVE_VOICE_AB_MODE=single."""
    monkeypatch.setenv("STARDIVE_VOICE_AB_MODE", "single")


class _FakeClientWS:
    def __init__(self, holder: list[Session | None] | None = None) -> None:
        self.events: list[dict] = []
        self.media: list[tuple[int, bytes]] = []
        self._holder = holder

    async def send(self, raw) -> None:
        if isinstance(raw, (bytes, bytearray)):
            kind = raw[0]
            self.media.append((kind, bytes(raw[13:])))
            return
        msg = json.loads(raw)
        self.events.append(msg)
        if msg.get("type") == "frame.request" and self._holder and self._holder[0] is not None:
            s = self._holder[0]
            loop = asyncio.get_running_loop()
            seq = max(s.ring.seq, s.roi_ring.seq) + 1
            ts = s.clock.now() + 0.01
            data = msg.get("data") or {}
            w, h = (960, 540) if "region" in data else (1152, 640)
            img = _jpeg(w, h)
            meta_data: dict = {"seq": seq, "width": w, "height": h, "display": 1, "scale": 2, "captured": ts}
            if "region" in data:
                meta_data["crop_region"] = [float(v) for v in data["region"]]
            if "inspect_id" in data:
                meta_data["inspect_id"] = data["inspect_id"]
            loop.call_soon(s.media, HEADER.pack(1, ts, seq) + img)
            meta = json.dumps(
                {"type": "media.frame.meta", "id": f"m_{seq}", "session": s.id, "ts": ts, "data": meta_data}
            )
            loop.call_soon(lambda: asyncio.create_task(s.receive(meta)))
            return
        if msg.get("type") == "computer.commands" and self._holder and self._holder[0] is not None:
            s = self._holder[0]
            for item in (msg.get("data") or {}).get("cmds") or []:
                s.resolve(item["cmd_id"], {"ok": True, "at": 10.1, "observed": {"via": "workspace"}})
                seq = max(s.ring.seq, s.roi_ring.seq) + 1
                img = _jpeg(1152, 640, color=(20, 200, 90))
                asyncio.get_running_loop().call_soon(s.media, HEADER.pack(1, float(seq), seq) + img)
                if "frame.inspect.region" in getattr(s, "capabilities", ()):
                    meta = json.dumps(
                        {
                            "type": "media.frame.meta",
                            "id": f"mc_{seq}",
                            "session": s.id,
                            "ts": float(seq),
                            "data": {"seq": seq, "width": 1152, "height": 640, "display": 1, "scale": 2},
                        }
                    )
                    asyncio.get_running_loop().call_soon(lambda m=meta: asyncio.create_task(s.receive(m)))


class _StubQwenToolSocket:
    def __init__(self, turns: list[list[dict]]) -> None:
        self._turns = list(turns)
        self.sent: list[dict] = []
        self.incoming: asyncio.Queue[str] = asyncio.Queue()

    async def send(self, raw: str | bytes) -> None:
        ev = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        self.sent.append(ev)
        et = ev.get("type")
        if et == "session.update":
            self.incoming.put_nowait(json.dumps({"type": "session.updated"}))
        elif et == "response.create":
            items = (
                self._turns.pop(0)
                if self._turns
                else [
                    {"type": "response.audio_transcript.delta", "delta": "完成了。"},
                    {"type": "response.done", "response": {"status": "completed", "output": [{"id": "o_end"}]}},
                ]
            )
            for item in items:
                self.incoming.put_nowait(json.dumps(item))

    async def recv(self) -> str:
        return await self.incoming.get()

    async def close(self) -> None:
        return None


def test_qwen_native_voice_prompt_appends_5_rules_only_when_speak_enabled(monkeypatch):
    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)
    monkeypatch.setattr(Config, "api_key", lambda self, vendor: "test-key" if vendor == "dashscope" else "")
    s = Session(Config(provider="fake:scripted", decider="local", stt="none"), _FakeClientWS())
    s.owner = True

    silent = QwenDirectLiveAgent(s, "qwen-direct:qwen3.8-omni-flash-realtime", speak=False)
    silent_prompt = silent._effective_base_prompt()
    assert "原生语音输出模式补充规则" not in silent_prompt
    assert "run_dsl" not in silent_prompt
    assert "原生语音输出模式补充规则" not in DEFAULT_SYSTEM_PROMPT

    voiced = QwenDirectLiveAgent(
        s,
        "qwen-direct:qwen3.8-omni-flash-realtime",
        speak=True,
        native_audio_out=True,
    )
    assert voiced.speak is True
    voiced_prompt = voiced._effective_base_prompt()
    assert "原生语音输出模式补充规则" in voiced_prompt
    assert "run_dsl" in voiced_prompt
    assert "好的，这就为您打开" in voiced_prompt
    assert "done 简短结果" in voiced_prompt
    assert "严禁把命令名、done 或坐标直接念出来" in voiced_prompt


def test_qwen_native_voice_ack_plus_run_dsl_and_spoken_completion(monkeypatch):
    pcm_ack = b"\x11\x22" * 480
    pcm_done = b"\x33\x44" * 480
    turns = [
        # Step 0: spoken acknowledgement + run_dsl tool call in the same response (zero staging).
        [
            {"type": "response.created", "response": {"id": "r1"}},
            {"type": "response.audio.delta", "delta": base64.b64encode(pcm_ack).decode("ascii")},
            {"type": "response.audio_transcript.delta", "delta": "好的，这就为您点击屏幕中央。"},
            {
                "type": "response.output_item.added",
                "item": {"id": "fc_item_1", "type": "function_call", "call_id": "call_1", "name": "run_dsl"},
            },
            {
                "type": "response.function_call_arguments.delta",
                "call_id": "call_1",
                "delta": '{"dsl": "click 500 500"}',
            },
            {
                "type": "response.function_call_arguments.done",
                "call_id": "call_1",
                "arguments": '{"dsl": "click 500 500"}',
            },
            {
                "type": "response.done",
                "response": {"status": "completed", "output": [{"id": "fc_item_1"}], "usage": {"input_tokens": 60}},
            },
        ],
        # Step 1: after function_call_output + new frame, Qwen speaks completion natively without `done`.
        [
            {"type": "response.created", "response": {"id": "r2"}},
            {"type": "response.audio.delta", "delta": base64.b64encode(pcm_done).decode("ascii")},
            {"type": "response.audio_transcript.delta", "delta": "已经帮你点好了。"},
            {
                "type": "response.done",
                "response": {"status": "completed", "output": [{"id": "msg_2"}], "usage": {"input_tokens": 40}},
            },
        ],
    ]
    peer = _StubQwenToolSocket(turns)
    peer.incoming.put_nowait(json.dumps({"type": "session.created"}))

    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))
    monkeypatch.setattr(Config, "api_key", lambda self, vendor: "test-key" if vendor == "dashscope" else "")
    monkeypatch.setenv("STARDIVE_QWEN_NATIVE_AUDIO", "1")

    async def run() -> None:
        holder: list[Session | None] = [None]
        ws = _FakeClientWS(holder)
        s = holder[0] = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.owner = True
        s.modes = {"drive"}
        s.mode = "drive"
        await s.live_start("qwen-direct:qwen3.8-omni-flash-realtime", speak=True)
        try:
            assert isinstance(s.live, QwenDirectLiveAgent)
            assert s.live.speak is True
            s.media(HEADER.pack(1, 1.0, 1) + _jpeg())
            await s.live._run_utterance(None, "帮我点一下屏幕中央", text_input=True)

            # 1. session.update negotiated native audio + run_dsl tool.
            update = next(ev for ev in peer.sent if ev.get("type") == "session.update")
            assert update["session"]["modalities"] == ["text", "audio"]
            assert update["session"]["tools"][0]["name"] == "run_dsl"

            # 2. Step 1 sent function_call_output for call_1 back to Qwen.
            fc_outputs = [
                ev["item"]
                for ev in peer.sent
                if ev.get("type") == "conversation.item.create"
                and (ev.get("item") or {}).get("type") == "function_call_output"
            ]
            assert len(fc_outputs) == 1
            assert fc_outputs[0]["call_id"] == "call_1"

            # 3. Both spoken ack and completion audio passed straight through (kind=3, zero staging).
            assert [chunk for kind, chunk in ws.media if kind == 3] == [pcm_ack, pcm_done]
            assert s.live.stats["commands_dispatched"] == 1
            replies = [
                ev["data"]["text"]
                for ev in ws.events
                if ev.get("type") in ("live.transcript", "say") and (ev.get("data") or {}).get("text")
            ]
            assert any("已经帮你点好了" in r for r in replies)
        finally:
            await s.live_stop()

    asyncio.run(run())


def test_qwen_native_voice_pure_chat_in_drive_mode_speaks_directly(monkeypatch):
    pcm = b"\x55\x66" * 480
    turns = [
        [
            {"type": "response.created", "response": {"id": "r_chat"}},
            {"type": "response.audio.delta", "delta": base64.b64encode(pcm).decode("ascii")},
            {"type": "response.audio_transcript.delta", "delta": "你好，我是 StarDive 桌面语音助手。"},
            {
                "type": "response.done",
                "response": {"status": "completed", "output": [{"id": "o_chat"}], "usage": {"input_tokens": 30}},
            },
        ]
    ]
    peer = _StubQwenToolSocket(turns)
    peer.incoming.put_nowait(json.dumps({"type": "session.created"}))

    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))
    monkeypatch.setattr(Config, "api_key", lambda self, vendor: "test-key" if vendor == "dashscope" else "")
    monkeypatch.setenv("STARDIVE_QWEN_NATIVE_AUDIO", "1")

    async def run() -> None:
        holder: list[Session | None] = [None]
        ws = _FakeClientWS(holder)
        s = holder[0] = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.owner = True
        s.modes = {"drive"}
        s.mode = "drive"
        await s.live_start("qwen-direct:qwen3.8-omni-flash-realtime", speak=True)
        try:
            s.media(HEADER.pack(1, 1.0, 1) + _jpeg())
            await s.live._run_utterance(None, "你好，介绍一下你自己", text_input=True)
            assert [chunk for kind, chunk in ws.media if kind == 3] == [pcm]
            assert any(
                ev.get("type") in ("live.transcript", "say") and "StarDive" in (ev.get("data") or {}).get("text", "")
                for ev in ws.events
            )
        finally:
            await s.live_stop()

    asyncio.run(run())


def test_qwen_native_vad_streams_audio_and_extracts_run_dsl_call():
    pcm = b"\x77\x88" * 480

    class _FakeVadWs:
        def __init__(self) -> None:
            self.sent: list[dict] = []
            self.items = [
                {"type": "input_audio_buffer.speech_started"},
                {"type": "input_audio_buffer.speech_stopped"},
                {"type": "conversation.item.input_audio_transcription.completed", "transcript": "打开WPS"},
                {"type": "response.created", "response": {"id": "r_nv"}},
                {"type": "response.audio.delta", "delta": base64.b64encode(pcm).decode("ascii")},
                {"type": "response.audio_transcript.delta", "delta": "好的，这就为您打开WPS。"},
                {
                    "type": "response.output_item.added",
                    "item": {"id": "fc_nv", "type": "function_call", "call_id": "call_wps", "name": "run_dsl"},
                },
                {
                    "type": "response.function_call_arguments.done",
                    "call_id": "call_wps",
                    "arguments": '{"dsl": "open WPS"}',
                },
                {"type": "response.done", "response": {"status": "completed", "output": [{"id": "fc_nv"}]}},
            ]

        async def send(self, raw: str) -> None:
            self.sent.append(json.loads(raw))

        async def recv(self) -> str:
            return json.dumps(self.items.pop(0))

    async def run() -> None:
        ad = QwenRealtimeAdapter("test-key", speak=True)
        ws = _FakeVadWs()
        ad._ws = ws  # type: ignore[assignment]
        ctx = ContextManager(system_prompt="test")
        got_audio: list[bytes] = []
        got_deltas: list[str] = []
        prep = {
            "ws": ws,
            "deleting": set(),
            "sent_snapshot_key": "",
            "sent_live_key": None,
            "urgent_keys": frozenset(),
            "hydrated_recover": False,
            "steering": False,
            "preserve_paused_goal": False,
        }
        tel = await ad.read_native_vad_turn(
            context=ctx,
            prep=prep,
            on_delta=got_deltas.append,
            on_audio_delta=got_audio.append,
        )
        assert got_audio == [pcm]
        assert "".join(got_deltas).strip() == "open WPS"
        assert ad.last_tool_calls == [("call_wps", "open WPS")]
        assert tel.error == ""

    asyncio.run(run())


def test_qwen_native_vad_audio_not_dropped_by_prior_turn_cancel_event(monkeypatch):
    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)
    monkeypatch.setattr(Config, "api_key", lambda self, vendor: "test-key" if vendor == "dashscope" else "")
    pcm = b"\x21\x43" * 480

    async def run() -> None:
        ws = _FakeClientWS()
        s = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.owner = True
        agent = QwenDirectLiveAgent(
            s,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            speak=True,
            native_audio_out=True,
        )
        # Simulate stale _cancel_event left set by a prior interrupted turn during handoff.
        agent._cancel_event.set()
        await agent._on_native_audio_delta(pcm, ignore_cancel=True)
        assert [chunk for kind, chunk in ws.media if kind == 3] == [pcm]

    asyncio.run(run())


def test_qwen_native_voice_flushes_tail_playback_immediately_on_barge_in(monkeypatch):
    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)
    monkeypatch.setattr(Config, "api_key", lambda self, vendor: "test-key" if vendor == "dashscope" else "")
    pcm_2s = b"\x12\x34" * 48_000  # 2.0 s @ 24 kHz mono PCM16

    async def run() -> None:
        ws = _FakeClientWS()
        s = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.owner = True
        agent = QwenDirectLiveAgent(
            s,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            speak=True,
            native_audio_out=True,
        )
        assert agent.is_voice_playing is False
        await agent._on_native_audio_delta(pcm_2s, ignore_cancel=True)
        assert agent.is_voice_playing is True

        # 1. Idle tail playback speech onset flushes speaker without canceling actions.
        agent._flush_voice_playback(cancel_actions=False)
        await asyncio.sleep(0)
        assert agent.is_voice_playing is False
        acts = [ev["data"] for ev in ws.events if ev.get("type") == "live.activity"]
        assert acts[-1]["interrupted"] is True
        assert acts[-1]["cancel_actions"] is False

        # 2. Busy barge-in flushes speaker AND cancels actions immediately (no _loop wait).
        await agent._on_native_audio_delta(pcm_2s, ignore_cancel=True)
        assert agent.is_voice_playing is True
        agent._interrupt_for_voice()
        await asyncio.sleep(0)
        assert agent.is_voice_playing is False
        acts = [ev["data"] for ev in ws.events if ev.get("type") == "live.activity"]
        assert acts[-1]["interrupted"] is True
        assert acts[-1]["cancel_actions"] is True

    asyncio.run(run())


@pytest.mark.parametrize(
    ("spec", "vendor_key", "expected_key"),
    [
        ("openai-realtime:gpt-realtime-2.1", "openai", "output_modalities"),
        ("qwen-omni:qwen3.8-omni-flash-realtime", "dashscope", "modalities"),
    ],
)
def test_session_live_start_propagates_speak_to_openai_and_qwen_omni(
    monkeypatch, spec: str, vendor_key: str, expected_key: str
):
    class _FakeSock:
        def __init__(self) -> None:
            self.sent: list[dict] = []
            self.incoming: asyncio.Queue[str] = asyncio.Queue()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return None

        async def send(self, raw: str) -> None:
            self.sent.append(json.loads(raw))

        async def recv(self) -> str:
            return await self.incoming.get()

        async def close(self) -> None:
            return None

    ws_peer = _FakeSock()
    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)
    monkeypatch.setattr("freefall.live.openai.connect", lambda *a, **kw: ws_peer)
    monkeypatch.setattr("freefall.live.qianwen._PinnedConnect", AsyncMock(return_value=ws_peer))
    monkeypatch.setattr(
        Config,
        "api_key",
        lambda self, vendor: "test-key" if vendor in (vendor_key, "openai", "dashscope") else "",
    )

    async def run() -> None:
        for speak_flag in (True, False):
            ws_peer.sent.clear()
            while not ws_peer.incoming.empty():
                ws_peer.incoming.get_nowait()
            ws_peer.incoming.put_nowait(json.dumps({"type": "session.created"}))
            ws_peer.incoming.put_nowait(json.dumps({"type": "session.updated"}))
            cfg = Config(provider="openai:gpt-4o", bailian_platform="qianwen", decider="local", stt="none")
            s = Session(cfg, _FakeClientWS())
            s.owner = True
            await s.live_start(spec, speak=speak_flag)
            try:
                assert s.live is not None
                assert s.live.backend.speak is speak_flag
                update = next(m for m in ws_peer.sent if m.get("type") == "session.update")
                assert ("audio" in update["session"][expected_key]) is speak_flag
            finally:
                await s.live_stop()

    asyncio.run(run())


def test_probe_noise_and_echo_helper():
    assert _is_probe_noise_or_echo("", "好的，这就为您打开浏览器。") is True
    assert _is_probe_noise_or_echo("Yeah.", "好的，这就为您打开浏览器。") is True
    assert _is_probe_noise_or_echo("그.", "好的，这就为您打开浏览器。") is True
    assert _is_probe_noise_or_echo("这就为您打开", "好的，这就为您打开浏览器。") is True
    assert _is_probe_noise_or_echo("停", "好的，停下来。") is False
    assert _is_probe_noise_or_echo("打开记事本", "好的，这就为您打开浏览器。") is False


def test_scattered_noise_blips_do_not_flush_native_voice_playback(monkeypatch):
    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)
    monkeypatch.setattr(Config, "api_key", lambda self, vendor: "test-key" if vendor == "dashscope" else "")
    pcm_3s = b"\x12\x34" * 72_000

    async def run() -> None:
        ws = _FakeClientWS()
        s = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.owner = True
        s.media(HEADER.pack(1, 1.0, 1) + _jpeg())
        agent = QwenDirectLiveAgent(
            s,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            speak=True,
            native_audio_out=True,
            native_vad="semantic_vad_ec",
        )
        nv = agent.native_vad
        assert nv is not None
        nv._enable_busy_probe = False

        await agent._on_native_audio_delta(pcm_3s, ignore_cancel=True)
        assert agent.is_voice_playing is True

        turn = NativeVoiceTurn(authority=agent._capture_authority(), key=(0, "1"), onset_ts=1.0, barge_in=False)
        nv.current = turn
        nv.speaker.begin_utterance(*turn.key)

        voiced_20ms = b"\x10\x20" * (CHUNK_BYTES // 2)
        silent_20ms = b"\x00" * CHUNK_BYTES

        # Three 60 ms blips separated by 80 ms silence -> total voiced 180 ms >= 160 ms,
        # but max continuous streak is only 60 ms -> must NOT flush voice playback!
        for burst in range(3):
            for _ in range(3):
                await nv._handle_audio_chunk(
                    turn, GateEvent("audio", 1, voiced_20ms, 0, 320, None, 0), seq=burst * 10 + 1
                )
            for si in range(1, 5):
                await nv._handle_audio_chunk(
                    turn, GateEvent("audio", 1, silent_20ms, 0, 320, None, si * 20), seq=burst * 10 + 5 + si
                )

        assert turn.voiced_ms == 180
        assert turn.max_voiced_streak_ms == 60
        assert turn.barge_in_ready() is False
        assert turn.upload_started is False
        assert agent.is_voice_playing is True
        assert not [ev for ev in ws.events if ev.get("type") == "live.activity" and ev["data"].get("interrupted")]

        # Closing utterance discards cleanly as barge_in_too_short without flushing speaker.
        await nv._handle_local_close(turn, "silence", is_flush=False)
        assert nv.current is None
        assert agent.is_voice_playing is True

    asyncio.run(run())


@pytest.mark.parametrize("probe_text", ["嗯。", "Yeah.", "그.", "这就为您打开"])
def test_busy_probe_absorbs_noise_and_speaker_echo_during_voice_tail(monkeypatch, probe_text: str):
    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)
    monkeypatch.setattr(Config, "api_key", lambda self, vendor: "test-key" if vendor == "dashscope" else "")
    pcm_3s = b"\x12\x34" * 72_000

    async def run() -> None:
        ws = _FakeClientWS()
        s = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.owner = True
        s.media(HEADER.pack(1, 1.0, 1) + _jpeg())
        agent = QwenDirectLiveAgent(
            s,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            speak=True,
            native_audio_out=True,
            native_vad="semantic_vad_ec",
        )
        nv = QwenNativeVadDuplex(
            agent,
            SpeakerExecutionLock("sid-test", None),
            None,
            busy_probe_transcriber=AsyncMock(return_value=probe_text),
        )
        agent.native_vad = nv
        agent._note_spoken_text("好的，这就为您打开浏览器。")
        await agent._on_native_audio_delta(pcm_3s, ignore_cancel=True)
        assert agent.is_voice_playing is True

        turn = NativeVoiceTurn(authority=agent._capture_authority(), key=(0, "2"), onset_ts=1.0, barge_in=False)
        nv.current = turn
        nv.speaker.begin_utterance(*turn.key)

        voiced_20ms = b"\x10\x20" * (CHUNK_BYTES // 2)
        for i in range(10):  # 200 ms continuous voiced
            await nv._handle_audio_chunk(turn, GateEvent("audio", 2, voiced_20ms, 0, 320, None, 0), seq=i + 1)
        assert turn.barge_in_ready() is True
        assert turn.upload_started is False  # Held pending local SenseVoice probe!

        await nv._handle_local_close(turn, "silence", is_flush=False)
        assert turn.busy_probe_task is not None
        await turn.busy_probe_task
        if nv.worker is not None:
            await nv.worker

        assert agent.stats["barge_absorbed"] == 1
        assert turn.upload_started is False
        assert agent.is_voice_playing is True
        assert not [ev for ev in ws.events if ev.get("type") == "live.activity" and ev["data"].get("interrupted")]
        await nv.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("probe_text", "expect_abort", "expect_upload"),
    [
        ("停", True, False),
        ("打开记事本", False, True),
        ("屏幕上写了什么", False, True),
    ],
)
def test_busy_probe_real_speech_and_abort_flush_voice_tail(
    monkeypatch, probe_text: str, expect_abort: bool, expect_upload: bool
):
    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)
    monkeypatch.setattr(Config, "api_key", lambda self, vendor: "test-key" if vendor == "dashscope" else "")
    pcm_3s = b"\x12\x34" * 72_000

    async def run() -> None:
        ws = _FakeClientWS()
        s = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.owner = True
        s.media(HEADER.pack(1, 1.0, 1) + _jpeg())
        agent = QwenDirectLiveAgent(
            s,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            speak=True,
            native_audio_out=True,
            native_vad="semantic_vad_ec",
        )
        nv = QwenNativeVadDuplex(
            agent,
            SpeakerExecutionLock("sid-test", None),
            None,
            busy_probe_transcriber=AsyncMock(return_value=probe_text),
        )
        agent.native_vad = nv
        started_sessions: list[NativeVoiceTurn] = []

        async def _stub_session(c: NativeVoiceTurn, **kw) -> None:
            started_sessions.append(c)

        monkeypatch.setattr(nv, "_run_native_vad_session", _stub_session)

        agent._note_spoken_text("好的，这就为您打开浏览器。")
        await agent._on_native_audio_delta(pcm_3s, ignore_cancel=True)
        assert agent.is_voice_playing is True

        turn = NativeVoiceTurn(authority=agent._capture_authority(), key=(0, "3"), onset_ts=1.0, barge_in=False)
        nv.current = turn
        nv.speaker.begin_utterance(*turn.key)
        voiced_20ms = b"\x10\x20" * (CHUNK_BYTES // 2)
        for i in range(10):
            await nv._handle_audio_chunk(turn, GateEvent("audio", 3, voiced_20ms, 0, 320, None, 0), seq=i + 1)
        await nv._handle_local_close(turn, "silence", is_flush=False)
        assert turn.busy_probe_task is not None
        await turn.busy_probe_task
        if nv.worker is not None:
            await nv.worker
        await asyncio.sleep(0)

        assert agent.is_voice_playing is False
        acts = [ev["data"] for ev in ws.events if ev.get("type") == "live.activity" and ev["data"].get("interrupted")]
        assert len(acts) >= 1
        assert acts[-1]["cancel_actions"] is False
        assert (agent.stats["barge_aborts"] == 1) is expect_abort
        assert (len(started_sessions) == 1) is expect_upload
        await nv.close()

    asyncio.run(run())


def test_reference_rerun_suppresses_and_flushes_prior_native_audio(monkeypatch):
    pcm_ref = b"\x44\x55" * 480
    turns = [
        [
            {"type": "response.created", "response": {"id": "r_ref"}},
            {"type": "response.audio.delta", "delta": base64.b64encode(pcm_ref).decode("ascii")},
            {"type": "response.audio_transcript.delta", "delta": "好的，按刚才那段内容重新说明。"},
            {"type": "response.done", "response": {"status": "completed", "output": [{"id": "o_ref"}]}},
        ]
    ]
    peer = _StubQwenToolSocket(turns)
    peer.incoming.put_nowait(json.dumps({"type": "session.created"}))

    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))
    monkeypatch.setattr(Config, "api_key", lambda self, vendor: "test-key" if vendor == "dashscope" else "")
    monkeypatch.setenv("STARDIVE_QWEN_NATIVE_AUDIO", "1")

    async def run() -> None:
        ws = _FakeClientWS()
        s = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.owner = True
        s.modes = {"drive"}
        s.mode = "drive"
        await s.live_start("qwen-direct:qwen3.8-omni-flash-realtime", speak=True)
        try:
            assert isinstance(s.live, QwenDirectLiveAgent)
            s.media(HEADER.pack(1, 1.0, 1) + _jpeg())
            # Seed a prior turn in the context window + voice_floor so references_previous_answer triggers `reference`.
            from freefall.stardive.context import TurnRecord

            s.live.context._window_turns.append(
                TurnRecord(step_id=1, ts=1.0, user_text="介绍一下今天任务", assistant_text="刚才列出了三项任务。")
            )
            s.live.context.voice_floor = 1
            await s.live.adapter.open_native_vad(s.live.context.system_prompt)
            ws_ref = s.live.adapter._ws

            turn = NativeVoiceTurn(
                authority=s.live._capture_authority(),
                key=(0, "9"),
                onset_ts=1.0,
                barge_in=False,
                transcript="再说一遍",
                session_ws=ws_ref,
                voice_audio_emitted=True,
                output_ids={"old_out_1"},
            )
            turn.delta_queue.put_nowait("旧预测文本")
            turn.delta_queue.put_nowait(None)
            await s.live._on_native_audio_delta(b"\x11\x11" * 48_000, ignore_cancel=True)
            assert s.live.is_voice_playing is True

            await s.live._run_utterance(
                b"\x01\x02" * 1600,
                "",
                authority=turn.authority,
                local_transcript=turn.transcript,
                prestreamed_audio=True,
                native_vad_turn=turn,
            )
            await asyncio.sleep(0)

            assert turn.suppress_voice_audio is True
            flushes = [
                ev["data"]
                for ev in ws.events
                if ev.get("type") == "live.activity" and ev["data"].get("interrupted") is True
            ]
            assert any(f.get("cancel_actions") is False for f in flushes)
            assert pcm_ref in [chunk for kind, chunk in ws.media if kind == 3]
        finally:
            await s.live_stop()

    asyncio.run(run())


def test_classify_tool_receipt_marks_intercepted_steps_not_executed():
    for bad in (
        "click->scheduled_inspect",
        "type->pre_click_not_executed",
        "done->hollow_done_retry",
        "open->effect_unknown",
        "error:timeout",
        "",
    ):
        assert _classify_tool_receipt(bad) == (False, False)
    for good in ("click->dispatched", "type->field_value_verified", "open->already_open_foreground"):
        assert _classify_tool_receipt(good) == (True, True)


def test_hollow_promise_matches_mid_sentence_searching_reply():
    assert looks_like_hollow_promise_done("已点开搜索框，正在帮您搜索核废水相关论文。") is True
    assert looks_like_hollow_promise_done("好的，已打开浏览器，接下来帮您搜索论文。") is True
    assert looks_like_hollow_promise_done("已经帮您打开两篇核废水相关论文了。") is False
    assert looks_like_hollow_promise_done("搜索完成，已经打开了两篇论文。") is False


def test_qwen_native_voice_scheduled_inspect_recovers_from_spoken_promise_and_closes_with_silent_done(monkeypatch):
    pcm_step = b"\x21\x22" * 240
    turns = [
        # Step 0 (cruise): click search box -> intercepted into scheduled_inspect (not executed!).
        [
            {"type": "response.created", "response": {"id": "r0"}},
            {"type": "response.audio.delta", "delta": base64.b64encode(pcm_step).decode("ascii")},
            {"type": "response.audio_transcript.delta", "delta": "好的，帮您搜索核废水论文。"},
            {
                "type": "response.output_item.added",
                "item": {"id": "fc0", "type": "function_call", "call_id": "call_zoom", "name": "run_dsl"},
            },
            {
                "type": "response.function_call_arguments.done",
                "call_id": "call_zoom",
                "arguments": '{"dsl": "click 500 200"}',
            },
            {"type": "response.done", "response": {"status": "completed", "output": [{"id": "fc0"}]}},
        ],
        # Step 1 (hires ROI): model slips and speaks "已点开搜索框，正在帮您搜索..." without run_dsl.
        # Guard must intercept and continue the loop instead of marking done!
        [
            {"type": "response.created", "response": {"id": "r1"}},
            {"type": "response.audio.delta", "delta": base64.b64encode(pcm_step).decode("ascii")},
            {"type": "response.audio_transcript.delta", "delta": "已点开搜索框，正在帮您搜索核废水相关论文。"},
            {"type": "response.done", "response": {"status": "completed", "output": [{"id": "msg1"}]}},
        ],
        # Step 2 (hires ROI): model obeys corrective hint and actually clicks the search box.
        [
            {"type": "response.created", "response": {"id": "r2"}},
            {
                "type": "response.output_item.added",
                "item": {"id": "fc2", "type": "function_call", "call_id": "call_real_click", "name": "run_dsl"},
            },
            {
                "type": "response.function_call_arguments.done",
                "call_id": "call_real_click",
                "arguments": '{"dsl": "click 500 500"}',
            },
            {"type": "response.done", "response": {"status": "completed", "output": [{"id": "fc2"}]}},
        ],
        # Step 3: model calls silent done on cruise frame -> intercepted by done_needs_hires_verify.
        [
            {"type": "response.created", "response": {"id": "r3"}},
            {
                "type": "response.output_item.added",
                "item": {"id": "fc3", "type": "function_call", "call_id": "call_done_1", "name": "run_dsl"},
            },
            {
                "type": "response.function_call_arguments.done",
                "call_id": "call_done_1",
                "arguments": '{"dsl": "done 已帮您搜索并打开两篇核废水相关论文"}',
            },
            {"type": "response.done", "response": {"status": "completed", "output": [{"id": "fc3"}]}},
        ],
        # Step 4 (post hires verify): model speaks final summary AND closes silently via run_dsl("done ...").
        [
            {"type": "response.created", "response": {"id": "r4"}},
            {"type": "response.audio.delta", "delta": base64.b64encode(pcm_step).decode("ascii")},
            {"type": "response.audio_transcript.delta", "delta": "已经帮您搜索并打开两篇核废水相关论文了。"},
            {
                "type": "response.output_item.added",
                "item": {"id": "fc4", "type": "function_call", "call_id": "call_done_2", "name": "run_dsl"},
            },
            {
                "type": "response.function_call_arguments.done",
                "call_id": "call_done_2",
                "arguments": '{"dsl": "done 已帮您搜索并打开两篇核废水相关论文"}',
            },
            {"type": "response.done", "response": {"status": "completed", "output": [{"id": "fc4"}]}},
        ],
    ]
    peer = _StubQwenToolSocket(turns)
    peer.incoming.put_nowait(json.dumps({"type": "session.created"}))

    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))
    monkeypatch.setattr(Config, "api_key", lambda self, vendor: "test-key" if vendor == "dashscope" else "")
    monkeypatch.setenv("STARDIVE_QWEN_NATIVE_AUDIO", "1")

    async def run() -> None:
        holder: list[Session | None] = [None]
        ws = _FakeClientWS(holder)
        s = holder[0] = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.owner = True
        s.modes = {"drive"}
        s.mode = "drive"
        s.capture_mode = "screen"
        s.capabilities.update({"frame.inspect", "frame.inspect.region"})
        s.displays = {1: {"id": 1, "width_pt": 1440, "height_pt": 900, "scale": 2, "origin": [0, 0]}}
        await s.live_start("qwen-direct:qwen3.8-omni-flash-realtime", speak=True)
        try:
            assert isinstance(s.live, QwenDirectLiveAgent)
            s.live.enable_roi_guard = False
            s.live.heartbeat_s = 0.05
            # Supply a hi-DPI cruise frame (2880x1800 physical > 1152x640 logical) so Step 0 triggers scheduled_inspect.
            s.media(HEADER.pack(1, 1.0, 1) + _jpeg(1152, 640))
            await s.receive(
                json.dumps(
                    {
                        "type": "media.frame.meta",
                        "id": "m_init",
                        "session": s.id,
                        "ts": 1.0,
                        "data": {"seq": 1, "width": 1152, "height": 640, "display": 1, "scale": 2},
                    }
                )
            )
            await s.live._run_utterance(None, "帮我搜索核废水相关论文并打开两篇", text_input=True)

            # 1. Tool output for scheduled_inspect MUST report ok=False, executed=False.
            fc_outputs = [
                json.loads(ev["item"]["output"])
                for ev in peer.sent
                if ev.get("type") == "conversation.item.create"
                and (ev.get("item") or {}).get("type") == "function_call_output"
            ]
            assert fc_outputs, "expected function_call_output items"
            assert fc_outputs[0]["ok"] is False
            assert fc_outputs[0]["executed"] is False
            assert "scheduled_inspect" in fc_outputs[0]["receipt"]

            # 2. Explicit user corrective hint message MUST be sent alongside function_call_output.
            user_msgs = [
                ev["item"]["content"][0]["text"]
                for ev in peer.sent
                if ev.get("type") == "conversation.item.create"
                and (ev.get("item") or {}).get("type") == "message"
                and (ev.get("item") or {}).get("role") == "user"
            ]
            assert any("尚未真正点击" in msg or "尚未执行" in msg for msg in user_msgs)

            # 3. Real click in Step 2 WAS dispatched after Step 1's spoken promise was intercepted.
            assert s.live.stats["commands_dispatched"] == 1
            replies = [
                ev["data"]["text"]
                for ev in ws.events
                if ev.get("type") in ("live.transcript", "say") and (ev.get("data") or {}).get("text")
            ]
            assert any("已帮您搜索并打开两篇核废水相关论文" in r for r in replies)
        finally:
            await s.live_stop()

    asyncio.run(run())


def test_qwen_native_voice_silent_done_tool_blocked_when_spoken_text_is_hollow_promise(monkeypatch):
    pcm_step = b"\x31\x32" * 240
    turns = [
        # Step 0: model speaks hollow promise AND calls run_dsl("done 完成") prematurely.
        [
            {"type": "response.created", "response": {"id": "rh0"}},
            {"type": "response.audio.delta", "delta": base64.b64encode(pcm_step).decode("ascii")},
            {"type": "response.audio_transcript.delta", "delta": "已点开搜索框，正在帮您搜索核废水相关论文。"},
            {
                "type": "response.output_item.added",
                "item": {"id": "fch0", "type": "function_call", "call_id": "call_bad_done", "name": "run_dsl"},
            },
            {
                "type": "response.function_call_arguments.done",
                "call_id": "call_bad_done",
                "arguments": '{"dsl": "done 搜索中"}',
            },
            {"type": "response.done", "response": {"status": "completed", "output": [{"id": "fch0"}]}},
        ],
        # Step 1: after hollow_done_retry (ok=False, executed=False), model executes real click.
        [
            {"type": "response.created", "response": {"id": "rh1"}},
            {
                "type": "response.output_item.added",
                "item": {"id": "fch1", "type": "function_call", "call_id": "call_act", "name": "run_dsl"},
            },
            {
                "type": "response.function_call_arguments.done",
                "call_id": "call_act",
                "arguments": '{"dsl": "click 500 500"}',
            },
            {"type": "response.done", "response": {"status": "completed", "output": [{"id": "fch1"}]}},
        ],
        # Step 2: real completion via silent run_dsl("done ...").
        [
            {"type": "response.created", "response": {"id": "rh2"}},
            {"type": "response.audio.delta", "delta": base64.b64encode(pcm_step).decode("ascii")},
            {"type": "response.audio_transcript.delta", "delta": "已经帮您处理好了。"},
            {
                "type": "response.output_item.added",
                "item": {"id": "fch2", "type": "function_call", "call_id": "call_ok_done", "name": "run_dsl"},
            },
            {
                "type": "response.function_call_arguments.done",
                "call_id": "call_ok_done",
                "arguments": '{"dsl": "done 已经帮您处理好了"}',
            },
            {"type": "response.done", "response": {"status": "completed", "output": [{"id": "fch2"}]}},
        ],
    ]
    peer = _StubQwenToolSocket(turns)
    peer.incoming.put_nowait(json.dumps({"type": "session.created"}))

    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))
    monkeypatch.setattr(Config, "api_key", lambda self, vendor: "test-key" if vendor == "dashscope" else "")
    monkeypatch.setenv("STARDIVE_QWEN_NATIVE_AUDIO", "1")

    async def run() -> None:
        holder: list[Session | None] = [None]
        ws = _FakeClientWS(holder)
        s = holder[0] = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.owner = True
        s.modes = {"drive"}
        s.mode = "drive"
        await s.live_start("qwen-direct:qwen3.8-omni-flash-realtime", speak=True)
        try:
            assert isinstance(s.live, QwenDirectLiveAgent)
            s.media(HEADER.pack(1, 1.0, 1) + _jpeg())
            await s.live._run_utterance(None, "帮我搜索核废水论文", text_input=True)

            fc_outputs = [
                json.loads(ev["item"]["output"])
                for ev in peer.sent
                if ev.get("type") == "conversation.item.create"
                and (ev.get("item") or {}).get("type") == "function_call_output"
            ]
            assert fc_outputs[0]["ok"] is False
            assert fc_outputs[0]["executed"] is False
            assert "hollow_done_retry" in fc_outputs[0]["receipt"]
            assert s.live.stats["commands_dispatched"] == 1
        finally:
            await s.live_stop()

    asyncio.run(run())


def test_qwen_realtime_classify_tool_receipt_marks_roi_mismatch_and_stale_context_unexecuted():
    for unexecuted in (
        "click->roi_coord_frame_mismatch",
        "open->stale_context",
        "click->skipped_roi_mutated(diff=18.4)",
        "click->stale_target",
        "click->stale_view",
        "click->not_dispatched",
        "click->no_ack",
        "open->open_not_found",
        "click->frame_held",
    ):
        assert qwen_realtime._classify_tool_receipt(unexecuted) == (False, False), unexecuted

    for executed in (
        "click->dispatched_check_new_frame",
        "type->field_value_verified",
        "wait->waited(198ms)",
        "done->done",
        "note->note_saved",
    ):
        assert qwen_realtime._classify_tool_receipt(executed) == (True, True), executed


def test_qwen_native_voice_blocks_roi_mid_task_plain_reply_without_done_tool(monkeypatch, capsys):
    """Reproduces real log cd6ccb52 turn=4 step=543..545: roi=1 plain_reply without run_dsl('done') must not exit."""
    pcm_step = b"\x21\x22" * 240
    turns = [
        # Step 0 (cruise): click triggers scheduled_inspect -> enters roi=1.
        [
            {"type": "response.created", "response": {"id": "rm0"}},
            {
                "type": "response.output_item.added",
                "item": {"id": "fcm0", "type": "function_call", "call_id": "call_m0", "name": "run_dsl"},
            },
            {
                "type": "response.function_call_arguments.done",
                "call_id": "call_m0",
                "arguments": '{"dsl": "click 500 300"}',
            },
            {"type": "response.done", "response": {"status": "completed", "output": [{"id": "fcm0"}]}},
        ],
        # Step 1 (roi=1): real click dispatched, screen barely changes so session remains in sticky roi=1.
        [
            {"type": "response.created", "response": {"id": "rm1"}},
            {
                "type": "response.output_item.added",
                "item": {"id": "fcm1", "type": "function_call", "call_id": "call_m1", "name": "run_dsl"},
            },
            {
                "type": "response.function_call_arguments.done",
                "call_id": "call_m1",
                "arguments": '{"dsl": "click 500 500"}',
            },
            {"type": "response.done", "response": {"status": "completed", "output": [{"id": "fcm1"}]}},
        ],
        # Step 2 (roi=1): model speaks premature completion WITHOUT calling run_dsl("done ...").
        [
            {"type": "response.created", "response": {"id": "rm2"}},
            {"type": "response.audio.delta", "delta": base64.b64encode(pcm_step).decode("ascii")},
            {"type": "response.audio_transcript.delta", "delta": "好的，结果页面已经打开好了。"},
            {"type": "response.text.delta", "delta": "好的，结果页面已经打开好了。"},
            {"type": "response.done", "response": {"status": "completed", "output": []}},
        ],
        # Step 3 (full-screen hires verify): model closes properly via silent run_dsl("done ...").
        [
            {"type": "response.created", "response": {"id": "rm3"}},
            {"type": "response.audio.delta", "delta": base64.b64encode(pcm_step).decode("ascii")},
            {"type": "response.audio_transcript.delta", "delta": "已核实整屏，目标页面确实已打开。"},
            {
                "type": "response.output_item.added",
                "item": {"id": "fcm3", "type": "function_call", "call_id": "call_m3", "name": "run_dsl"},
            },
            {
                "type": "response.function_call_arguments.done",
                "call_id": "call_m3",
                "arguments": '{"dsl": "done 已核实整屏，目标页面确实已打开"}',
            },
            {"type": "response.done", "response": {"status": "completed", "output": [{"id": "fcm3"}]}},
        ],
    ]
    peer = _StubQwenToolSocket(turns)
    peer.incoming.put_nowait(json.dumps({"type": "session.created"}))

    class _StickyRoiFakeWS(_FakeClientWS):
        """Returns matching post-click frame color so sticky ROI stays active into Step 2 (as in cd6ccb52 step=545)."""

        async def send(self, raw) -> None:
            if isinstance(raw, (bytes, bytearray)):
                await super().send(raw)
                return
            msg = json.loads(raw)
            if msg.get("type") == "frame.request" and self._holder and self._holder[0] is not None:
                self.events.append(msg)
                s = self._holder[0]
                loop = asyncio.get_running_loop()
                seq = max(s.ring.seq, s.roi_ring.seq) + 1
                ts = s.clock.now() + 0.01
                data = msg.get("data") or {}
                w, h = (960, 540) if "region" in data else (1920, 1080)
                img = _jpeg(w, h)
                meta_data: dict = {"seq": seq, "width": w, "height": h, "display": 1, "scale": 2, "captured": ts}
                if "region" in data:
                    meta_data["crop_region"] = [float(v) for v in data["region"]]
                if "inspect_id" in data:
                    meta_data["inspect_id"] = data["inspect_id"]
                loop.call_soon(s.media, HEADER.pack(1, ts, seq) + img)
                meta = json.dumps(
                    {"type": "media.frame.meta", "id": f"m_{seq}", "session": s.id, "ts": ts, "data": meta_data}
                )
                loop.call_soon(lambda: asyncio.create_task(s.receive(meta)))
                return
            if msg.get("type") == "computer.commands" and self._holder and self._holder[0] is not None:
                self.events.append(msg)
                s = self._holder[0]
                for item in (msg.get("data") or {}).get("cmds") or []:
                    s.resolve(item["cmd_id"], {"ok": True, "at": 10.1, "observed": {"via": "workspace"}})
                    seq = max(s.ring.seq, s.roi_ring.seq) + 1
                    # Keep same base frame color so visual diff stays small and sticky ROI persists into Step 2.
                    img = _jpeg(1152, 640)
                    asyncio.get_running_loop().call_soon(s.media, HEADER.pack(1, float(seq), seq) + img)
                    meta = json.dumps(
                        {
                            "type": "media.frame.meta",
                            "id": f"mc_{seq}",
                            "session": s.id,
                            "ts": float(seq),
                            "data": {"seq": seq, "width": 1152, "height": 640, "display": 1, "scale": 2},
                        }
                    )
                    asyncio.get_running_loop().call_soon(lambda m=meta: asyncio.create_task(s.receive(m)))
                return
            await super().send(raw)

    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))
    monkeypatch.setattr(Config, "api_key", lambda self, vendor: "test-key" if vendor == "dashscope" else "")
    monkeypatch.setenv("STARDIVE_QWEN_NATIVE_AUDIO", "1")

    async def run() -> None:
        holder: list[Session | None] = [None]
        ws = _StickyRoiFakeWS(holder)
        s = holder[0] = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.owner = True
        s.modes = {"drive"}
        s.mode = "drive"
        s.capture_mode = "screen"
        s.capabilities.update({"frame.inspect", "frame.inspect.region"})
        s.displays = {1: {"id": 1, "width_pt": 1440, "height_pt": 900, "scale": 2, "origin": [0, 0]}}
        await s.live_start("qwen-direct:qwen3.8-omni-flash-realtime", speak=True)
        try:
            assert isinstance(s.live, QwenDirectLiveAgent)
            s.live.enable_roi_guard = False
            s.live.heartbeat_s = 0.05
            s.media(HEADER.pack(1, 1.0, 1) + _jpeg(1152, 640))
            await s.receive(
                json.dumps(
                    {
                        "type": "media.frame.meta",
                        "id": "m_init",
                        "session": s.id,
                        "ts": 1.0,
                        "data": {"seq": 1, "width": 1152, "height": 640, "display": 1, "scale": 2},
                    }
                )
            )
            await s.live._run_utterance(None, "帮我搜索并打开论文", text_input=True)

            # All 4 scripted turns must have run (Step 2 roi=1 plain_reply was intercepted, not terminal).
            assert not peer._turns, f"expected Step 2 roi=1 plain_reply to be intercepted, left={len(peer._turns)}"
            replies = [
                ev["data"]["text"]
                for ev in ws.events
                if ev.get("type") in ("live.transcript", "say") and (ev.get("data") or {}).get("text")
            ]
            assert not any("结果页面已经打开好了" in r for r in replies)
            assert any("已核实整屏，目标页面确实已打开" in r for r in replies)
        finally:
            await s.live_stop()

    asyncio.run(run())
    err = capsys.readouterr().err
    step_lines = [ln for ln in err.splitlines() if ln.startswith("agent.trace ") and "ev=step" in ln]
    # Step 2 (idx=2) must be in roi=1 and intercepted with mid_task_plain_reply_retry + ctrl=inspect!
    idx2 = [ln for ln in step_lines if "idx=2" in ln]
    assert idx2 and "roi=1" in idx2[0] and "rcpt=mid_task_plain_reply_retry" in idx2[0] and "ctrl=inspect" in idx2[0]


def test_qwen_native_voice_emits_per_step_voice_out_and_overlap_trace_logs(monkeypatch, capsys):
    from freefall.agent_trace import sanitize_agent_trace_line

    pcm_1s = b"\x11\x12" * 24000  # 1000 ms @ 24 kHz mono PCM16
    pcm_200ms = b"\x21\x22" * 4800  # 200 ms @ 24 kHz mono PCM16
    secret_spoken = "机密播报内容SecretToken99"
    turns = [
        # Step 0: speaks 1000 ms + calls click.
        [
            {"type": "response.created", "response": {"id": "rv0"}},
            {"type": "response.audio.delta", "delta": base64.b64encode(pcm_1s).decode("ascii")},
            {"type": "response.audio_transcript.delta", "delta": secret_spoken},
            {
                "type": "response.output_item.added",
                "item": {"id": "fcv0", "type": "function_call", "call_id": "call_v0", "name": "run_dsl"},
            },
            {
                "type": "response.function_call_arguments.done",
                "call_id": "call_v0",
                "arguments": '{"dsl": "click 500 500"}',
            },
            {"type": "response.done", "response": {"status": "completed", "output": [{"id": "fcv0"}]}},
        ],
        # Step 1: immediately speaks 200 ms while Step 0 audio still has >500 ms remaining -> overlap logged!
        [
            {"type": "response.created", "response": {"id": "rv1"}},
            {"type": "response.audio.delta", "delta": base64.b64encode(pcm_200ms).decode("ascii")},
            {"type": "response.audio_transcript.delta", "delta": "已经完成了。"},
            {
                "type": "response.output_item.added",
                "item": {"id": "fcv1", "type": "function_call", "call_id": "call_v1", "name": "run_dsl"},
            },
            {
                "type": "response.function_call_arguments.done",
                "call_id": "call_v1",
                "arguments": '{"dsl": "done 已经完成了"}',
            },
            {"type": "response.done", "response": {"status": "completed", "output": [{"id": "fcv1"}]}},
        ],
    ]
    peer = _StubQwenToolSocket(turns)
    peer.incoming.put_nowait(json.dumps({"type": "session.created"}))

    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))
    monkeypatch.setattr(Config, "api_key", lambda self, vendor: "test-key" if vendor == "dashscope" else "")
    monkeypatch.setenv("STARDIVE_QWEN_NATIVE_AUDIO", "1")

    async def run() -> None:
        holder: list[Session | None] = [None]
        ws = _FakeClientWS(holder)
        s = holder[0] = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.owner = True
        s.modes = {"drive"}
        s.mode = "drive"
        await s.live_start("qwen-direct:qwen3.8-omni-flash-realtime", speak=True)
        try:
            assert isinstance(s.live, QwenDirectLiveAgent)
            s.media(HEADER.pack(1, 1.0, 1) + _jpeg())
            await s.live._run_utterance(None, "点击中间", text_input=True)
        finally:
            await s.live_stop()

    asyncio.run(run())
    err = capsys.readouterr().err
    assert secret_spoken not in err
    assert "SecretToken99" not in err

    voice_lines = [ln for ln in err.splitlines() if ln.startswith("agent.trace ") and "ev=voice_out" in ln]
    assert len(voice_lines) == 2, f"expected 2 ev=voice_out lines, got:\n{err}"
    for ln in voice_lines:
        assert sanitize_agent_trace_line(ln) == ln, ln

    assert "voice_src=stream" in voice_lines[0]
    assert "voice_frames=1" in voice_lines[0]
    assert "voice_ms=1000" in voice_lines[0]
    assert "voice_overlap_ms=0" in voice_lines[0]
    assert f"spoken_chars={len(secret_spoken)}" in voice_lines[0]

    assert "voice_src=stream" in voice_lines[1]
    assert "voice_frames=1" in voice_lines[1]
    assert "voice_ms=200" in voice_lines[1]
    overlap_tok = [t for t in voice_lines[1].split() if t.startswith("voice_overlap_ms=")][0]
    assert int(overlap_tok.split("=")[1]) >= 500


def test_qwen_native_voice_emits_voice_flush_trace_on_barge_in(monkeypatch, capsys):
    import time
    from freefall.agent_trace import sanitize_agent_trace_line

    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)
    monkeypatch.setenv("STARDIVE_QWEN_NATIVE_AUDIO", "1")

    async def run() -> None:
        ws = _FakeClientWS()
        s = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        agent = QwenDirectLiveAgent(
            s,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=QwenRealtimeAdapter("test-key", speak=True),
            speak=True,
            native_audio_out=True,
        )
        agent._playback_until = time.monotonic() + 1.5
        agent._flush_voice_playback(cancel_actions=False, reason="barge_in")
        await asyncio.sleep(0)

    asyncio.run(run())
    err = capsys.readouterr().err
    flush_lines = [ln for ln in err.splitlines() if ln.startswith("agent.trace ") and "ev=voice_flush" in ln]
    assert len(flush_lines) == 1, f"expected 1 ev=voice_flush line, got:\n{err}"
    assert sanitize_agent_trace_line(flush_lines[0]) == flush_lines[0]
    assert "voice_flush_reason=barge_in" in flush_lines[0]
    rem_tok = [t for t in flush_lines[0].split() if t.startswith("voice_rem_ms=")][0]
    assert int(rem_tok.split("=")[1]) >= 1000
