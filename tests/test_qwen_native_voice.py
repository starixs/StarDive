"""Offline tests for anti-noise voice barge-in, tail playback flush, and live_start speak wiring."""

from __future__ import annotations

import asyncio
import json
import time
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from freefall import raixis_auth
from freefall.agent_trace import sanitize_agent_trace_line
from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.live.qwen_native_vad import NativeVoiceTurn, QwenNativeVadDuplex, _is_probe_noise_or_echo
from freefall.live.speaker_lock import SpeakerExecutionLock
from freefall.server.session import HEADER, Session
from freefall.stardive.adapters.qwen_realtime import QwenRealtimeAdapter
from freefall.stardive.audio import CHUNK_BYTES
from freefall.stardive.audio_gate import GateEvent


def _jpeg(w: int = 640, h: int = 400, color: tuple[int, int, int] = (220, 230, 240)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


class _FakeClientWS:
    def __init__(self) -> None:
        self.events: list[dict] = []
        self.media: list[tuple[int, bytes]] = []

    async def send(self, raw) -> None:
        if isinstance(raw, (bytes, bytearray)):
            self.media.append((raw[0], bytes(raw[13:])))
            return
        self.events.append(json.loads(raw))


def test_voice_flushes_tail_playback_immediately_on_barge_in(monkeypatch):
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
        await agent._on_dual_voice_audio_delta(pcm_2s)
        assert agent.is_voice_playing is True

        # 1. Idle tail playback speech onset flushes speaker without canceling actions.
        agent._flush_voice_playback(cancel_actions=False)
        await asyncio.sleep(0)
        assert agent.is_voice_playing is False
        acts = [ev["data"] for ev in ws.events if ev.get("type") == "live.activity"]
        assert acts[-1]["interrupted"] is True
        assert acts[-1]["cancel_actions"] is False

        # 2. Busy barge-in flushes speaker AND cancels actions immediately.
        await agent._on_dual_voice_audio_delta(pcm_2s)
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


def test_scattered_noise_blips_do_not_flush_voice_playback(monkeypatch):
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

        await agent._on_dual_voice_audio_delta(pcm_3s)
        assert agent.is_voice_playing is True

        turn = NativeVoiceTurn(authority=agent._capture_authority(), key=(0, "1"), onset_ts=1.0, barge_in=False)
        nv.current = turn
        nv.speaker.begin_utterance(*turn.key)

        voiced_20ms = b"\x10\x20" * (CHUNK_BYTES // 2)
        silent_20ms = b"\x00" * CHUNK_BYTES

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
        await agent._on_dual_voice_audio_delta(pcm_3s)
        assert agent.is_voice_playing is True

        turn = NativeVoiceTurn(authority=agent._capture_authority(), key=(0, "2"), onset_ts=1.0, barge_in=False)
        nv.current = turn
        nv.speaker.begin_utterance(*turn.key)

        voiced_20ms = b"\x10\x20" * (CHUNK_BYTES // 2)
        for i in range(10):
            await nv._handle_audio_chunk(turn, GateEvent("audio", 2, voiced_20ms, 0, 320, None, 0), seq=i + 1)
        assert turn.barge_in_ready() is True
        assert turn.upload_started is False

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
        await agent._on_dual_voice_audio_delta(pcm_3s)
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


def test_voice_flush_trace_on_barge_in(monkeypatch, capsys):
    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)
    monkeypatch.setenv("STARDIVE_QWEN_NATIVE_AUDIO", "1")

    async def run() -> None:
        ws = _FakeClientWS()
        s = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        agent = QwenDirectLiveAgent(
            s,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=QwenRealtimeAdapter("test-key"),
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


def test_speech_safe_verbs_preserves_overlays_and_ui_while_gating_vfs_patch():
    from freefall.live.qwen_direct import OVERLAY_VERBS, _SPEECH_SAFE_VERBS

    assert OVERLAY_VERBS <= _SPEECH_SAFE_VERBS
    assert "ui" in _SPEECH_SAFE_VERBS
    assert "vfs_patch" not in _SPEECH_SAFE_VERBS
