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
from freefall.server.session import HEADER, Session
from freefall.stardive.adapters import qwen_realtime
from freefall.stardive.adapters.qwen_realtime import QwenRealtimeAdapter
from freefall.stardive.context import ContextManager, DEFAULT_SYSTEM_PROMPT


def _jpeg(w: int = 640, h: int = 400) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (w, h), (220, 230, 240)).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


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
        if msg.get("type") == "computer.commands" and self._holder and self._holder[0] is not None:
            s = self._holder[0]
            for item in (msg.get("data") or {}).get("cmds") or []:
                s.resolve(item["cmd_id"], {"ok": True, "at": 10.1, "observed": {"via": "workspace"}})
                seq = s.ring.seq + 1
                asyncio.get_running_loop().call_soon(s.media, HEADER.pack(1, float(seq), seq) + _jpeg())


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
    assert "不再输出 done 前缀" in voiced_prompt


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
