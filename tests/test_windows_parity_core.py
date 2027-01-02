"""Wave 1 Windows <-> macOS core parity tests (shared Python brain)."""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

from freefall.config import Config
from freefall.providers.gemini_computer_use import (
    GeminiComputerUseProvider,
    action_to_lines,
    normalize_gemini_key,
)
from freefall.server import session as session_mod


def test_windows_stardive_defaults_to_semantic_vad_ec_matching_macos(monkeypatch, tmp_path):
    """#700 parity: Windows resident WS StarDive live defaults to semantic_vad_ec like macOS."""
    monkeypatch.delenv("STARDIVE_NATIVE_VAD", raising=False)

    assert session_mod._default_native_vad_mode(stream_audio_live_client=True, record_replay=False) == "semantic_vad_ec"
    assert session_mod._default_native_vad_mode(stream_audio_live_client=False, record_replay=False) is None
    assert session_mod._default_native_vad_mode(stream_audio_live_client=True, record_replay=True) is None

    monkeypatch.setenv("STARDIVE_NATIVE_VAD", "0")
    assert session_mod._default_native_vad_mode(stream_audio_live_client=True, record_replay=False) is None

    monkeypatch.delenv("STARDIVE_NATIVE_VAD", raising=False)
    captured_kwargs: dict[str, object] = {}

    class _FakeQwenDirect:
        def __init__(self, sess, spec, **kwargs):
            captured_kwargs.clear()
            captured_kwargs.update(kwargs)
            self._closed = False
            self._interrupt_seq = 0
            self.backend = SimpleNamespace(name=spec, max_fps=4)

        async def start(self):
            return None

        async def close(self):
            self._closed = True

        def cancel_tools(self):
            return []

    class _FakeDetector:
        backend = "firered"

    class _FakeGate:
        detector = _FakeDetector()

    async def _run():
        cfg = Config(provider="raixis:doubao-seed-2-2-turbo", data_dir=str(tmp_path))
        s = session_mod.Session(cfg)
        s.owner = True
        s.owner_proof = True
        s.platform = "windows"
        s.desktop = None
        s.capabilities = {"ax.query", "live", "voice.out"}
        assert s.stream_audio_live_client is True

        async def _noop_emit(*_a, **_kw):
            return None

        monkeypatch.setattr(s, "emit", _noop_emit)
        import freefall.live.qwen_direct as qd_mod

        monkeypatch.setattr(qd_mod, "QwenDirectLiveAgent", _FakeQwenDirect)
        monkeypatch.setattr(session_mod, "_windows_speaker_encoder", lambda *_a, **_kw: None)
        monkeypatch.setattr(
            session_mod,
            "_windows_mic_profile",
            lambda _root: (
                SimpleNamespace(min_rms=0.01, vad_threshold=0.5),
                SimpleNamespace(
                    mic_uid="mic-1",
                    device_name="USB Mic",
                    calibrated=True,
                    sensitivity_mode="auto",
                    snr_db=20.0,
                    speech_rms_p50=1950.0,
                ),
            ),
        )
        monkeypatch.setattr(s, "_make_live_audio_gate", lambda _settings: _FakeGate())
        try:
            await s.live_start("raixis-realtime:qwen3.8-omni-flash-realtime", speak=False)
        finally:
            await s.close()

    asyncio.run(_run())
    assert captured_kwargs.get("native_vad") == "semantic_vad_ec"


def test_gemini_computer_use_honors_client_platform_not_host_os(monkeypatch):
    """Gemini Computer Use key/shortcut mapping must follow client platform, not brain host sys.platform."""
    # Host pretends to be macOS while client is Windows.
    monkeypatch.setattr(sys, "platform", "darwin")
    assert normalize_gemini_key("BackSpace", platform="windows") == "backspace"
    assert normalize_gemini_key("BackSpace", platform="macos") == "delete"
    win_lines = action_to_lines(
        "type_text_at",
        {"text": "hello", "clear_before_typing": True},
        width=1000,
        height=1000,
        platform="windows",
    )
    assert win_lines[:2] == ["press ctrl+a", "press delete"]

    # Host pretends to be Windows while client is macOS.
    monkeypatch.setattr(sys, "platform", "win32")
    assert normalize_gemini_key("BackSpace", platform="macos") == "delete"
    assert normalize_gemini_key("BackSpace", platform="windows") == "backspace"
    mac_lines = action_to_lines(
        "type_text_at",
        {"text": "hello", "clear_before_typing": True},
        width=1000,
        height=1000,
        platform="macos",
    )
    assert mac_lines[:2] == ["press cmd+a", "press delete"]

    provider = GeminiComputerUseProvider(api_key="test-key", platform="windows")
    assert provider.platform == "windows"


def test_session_brain_forwards_client_platform_to_gemini_computer_use(monkeypatch):
    """Session.brain() wires resolved client platform through get_provider -> gemini_computer_use.create()."""
    from unittest.mock import AsyncMock

    import brain_host

    brain_host.as_brain_host(monkeypatch, "windows")
    monkeypatch.setattr(sys, "platform", "darwin")
    cfg = Config(provider="gemini-computer-use:gemini-2.5-computer-use-preview-10-2025", decider="local", stt="none")
    monkeypatch.setattr(Config, "api_key", lambda self, vendor: "offline-test-fixture")
    s = session_mod.Session(cfg, ws=AsyncMock())
    s.platform = "windows"
    try:
        brain = s.brain(planning=True)
        assert isinstance(brain.provider, GeminiComputerUseProvider)
        assert brain.provider.platform == "windows"
    finally:
        s.tasks.close()


def test_windows_ws_20ms_fastbrain_wires_audio_gate_speaker_lock_and_decouples_wire_gate(monkeypatch, tmp_path):
    """Windows resident WS fast-brain wires AudioGate + SpeakerExecutionLock + stream_audio_live=True
    over 20 ms binary AudioIn (kind 2) & raw binary VoiceOut (kind 3) while keeping WireGate(direct=False)."""
    from unittest.mock import AsyncMock

    import pytest
    from brain_host import as_brain_host

    np = pytest.importorskip("numpy")
    as_brain_host(monkeypatch, "windows")

    from freefall.audio import speaker_embedding as spk
    from freefall.audio.speaker_profile import MacSpeakerProfileStore, MemoryProfileBackend
    from freefall.config import ARK_SEED, RAIXIS_SEED, RAIXIS_STARDIVE
    from freefall.live.speaker_lock import SpeakerExecutionLock
    from freefall.server.dispatch import WireGate
    from freefall.server.session import HEADER, Session
    from freefall.stardive.audio_gate import AudioGate
    from test_lazy_transport import Peer
    from test_qwen_direct_session import _jpeg, _pcm24k_tone

    class _RecordingWS:
        def __init__(self):
            self.sent_text = []
            self.sent_binary = []

        async def send(self, raw):
            if isinstance(raw, bytes):
                self.sent_binary.append(raw)
            else:
                self.sent_text.append(raw)

    async def _check_provider(provider_spec: str, live_spec: str, *, legacy_eou: bool):
        if legacy_eou:
            monkeypatch.setenv("STARDIVE_NATIVE_VAD", "0")
        else:
            monkeypatch.delenv("STARDIVE_NATIVE_VAD", raising=False)
        ws = _RecordingWS()
        cfg = Config(provider=provider_spec, live_provider=live_spec, decider="local", stt="none")
        cfg.data_dir = str(tmp_path)
        s = Session(cfg, ws)
        s.owner = True
        s.owner_proof = "a" * 64
        s.platform = "windows"
        s.modes = {"drive", "background"}
        s.mode = "drive"
        s.capabilities.update({"ax.query", "live", "voice.out"})

        store = MacSpeakerProfileStore(MemoryProfileBackend())
        vec = np.zeros(spk.DIM, dtype="<f4")
        vec[0] = 1.0
        store.save_enrollment(vec, model_sha256=spk.MODEL_SHA256, enabled=True)
        s.windows_speaker_store = store

        peer = Peer()
        dial = AsyncMock(return_value=peer)
        monkeypatch.setattr("freefall.stardive.adapters.qwen_realtime.ws_connect", dial)
        monkeypatch.setattr(Config, "api_key", lambda self, vendor: "offline")
        monkeypatch.setattr(
            "freefall.server.session.Session._make_live_audio_gate",
            lambda self, settings: AudioGate(
                __import__("freefall.audio.silero", fromlist=["SileroDetector"]).SileroDetector(
                    probability=lambda samples: 1.0
                ),
                profile=settings,
            ),
        )

        assert s.stream_audio_live_client is True
        assert s.direct_live_client is False
        b = s.brain(planning=False, live_step=1)
        assert isinstance(b.gate, WireGate)
        assert b.gate.direct is False

        # Advertising seed.direct without input.local_confirm (while confirmations=True) stays non-direct;
        # pairing seed.direct + input.local_confirm enables direct_live_client + WireGate(direct=True).
        s.capabilities.add("seed.direct")
        assert s.direct_live_client is False
        s.capabilities.add("input.local_confirm")
        assert s.direct_live_client is True
        b_direct = s.brain(planning=False, live_step=1)
        assert isinstance(b_direct.gate, WireGate)
        assert b_direct.gate.direct is True

        await s.live_start(live_spec, speak=False)
        try:
            agent = s.live
            assert agent is not None
            assert agent.stream_audio_live is True
            assert getattr(agent, "windows_input", None) is None
            controller = agent.duplex if legacy_eou else agent.native_vad
            assert controller is not None
            assert isinstance(controller.gate, AudioGate)
            assert isinstance(agent.speaker_lock, SpeakerExecutionLock)
            assert agent.speaker_lock.state.status == "idle"

            s.media(HEADER.pack(1, 0.1, 1) + _jpeg(640, 400))
            pcm = _pcm24k_tone(320)
            for seq, off in enumerate(range(0, len(pcm), 960), start=1):
                chunk = pcm[off : off + 960]
                if len(chunk) == 960:
                    s.media(HEADER.pack(2, 0.2 + seq * 0.02, seq) + chunk)
            if legacy_eou:
                await controller.events.join()
                assert controller.gate.state == "open"

            await s.emit_media(3, bytes(960))
            assert len(ws.sent_binary) == 1
            kind, _ts, seq, payload = HEADER.unpack_from(ws.sent_binary[0]) + (ws.sent_binary[0][HEADER.size :],)
            assert kind == 3 and seq == 1 and len(payload) == 960
        finally:
            await s.close()

    asyncio.run(_check_provider(RAIXIS_SEED, RAIXIS_STARDIVE, legacy_eou=False))
    asyncio.run(_check_provider(ARK_SEED, "qwen-direct:qwen3.8-omni-flash-realtime", legacy_eou=True))

    s_unverified = Session(Config(provider=ARK_SEED, decider="local", stt="none"))
    s_unverified.owner = True
    s_unverified.owner_proof = None
    s_unverified.platform = "windows"
    s_unverified.capabilities.update({"live", "voice.out"})
    assert s_unverified.stream_audio_live_client is False
    assert s_unverified.direct_live_client is False


def test_gateway_stream_retry_requires_numeric_server_failure_before_output(monkeypatch):
    import pytest

    from freefall.providers.ark import ArkProvider
    from freefall.providers.base import ProviderError, StreamTiming, blip_delay

    monkeypatch.setenv("STARDIVE_DESKTOP_UI", "1")

    async def run(kind, code, partial=False):
        async def stream(*args, **kwargs):
            if partial:
                yield {"type": "response.output_text.delta", "delta": "partial", "output_index": 0, "content_index": 0}
            if kind == "response.created":
                yield {"type": kind}
            else:
                yield {"type": kind, "response": {"error": {"code": code}}, "code": code}

        source = ArkProvider._stream_responses_once(
            SimpleNamespace(base_url="https://example.invalid"),
            headers={},
            payload={},
            buffered=None,
            timing=StreamTiming(),
            error_prefix="fixture",
            vendor="raixis",
            sse=stream,
        )
        with pytest.raises(ProviderError) as exc:
            async for _ in source:
                pass
        return blip_delay(exc.value)

    for kind in ("error", "response.failed"):
        assert asyncio.run(run(kind, 503)) is not None
        for code in (401, 402, 403, 429, "503", "unknown"):
            assert asyncio.run(run(kind, code)) is None
        assert asyncio.run(run(kind, 503, partial=True)) is None
    assert asyncio.run(run("response.refusal.done", 503)) is None
    assert asyncio.run(run("response.incomplete", None)) is None
    assert asyncio.run(run("response.created", None)) is not None
    assert asyncio.run(run("response.created", None, partial=True)) is None


def test_windows_planner_timeout_is_bounded_and_retryable_before_output(monkeypatch):
    from contextlib import asynccontextmanager
    from functools import partial

    import httpx
    import pytest

    from freefall.providers import _http
    from freefall.providers.ark import ArkProvider
    from freefall.providers.base import ProviderError, StreamTiming, blip_delay

    monkeypatch.delenv("STARDIVE_DESKTOP_UI", raising=False)
    seen_timeouts = []

    class FakeClient:
        @asynccontextmanager
        async def stream(self, method, url, **kwargs):
            seen_timeouts.append(kwargs.get("timeout"))
            raise httpx.ReadTimeout("internal-upstream-diagnostic-marker")
            yield  # pragma: no cover

    monkeypatch.setattr(_http, "client", lambda base: FakeClient())

    async def call_real_sse():
        source = ArkProvider._stream_responses_once(
            SimpleNamespace(base_url="https://example.invalid"),
            headers={},
            payload={},
            buffered=None,
            timing=StreamTiming(),
            error_prefix="Raixis",
            vendor="raixis",
            sse=partial(_http.sse_json, read_responses_tail=True),
        )
        with pytest.raises(ProviderError, match="^Raixis transport failed$") as exc:
            async for _ in source:
                pass
        return exc.value

    err = asyncio.run(call_real_sse())
    assert seen_timeouts == [_http.PLANNER_TIMEOUT]
    assert "internal-upstream-diagnostic-marker" not in str(err)
    assert "internal-upstream-diagnostic-marker" not in repr(err.__cause__)
    assert blip_delay(err) is not None


def test_stt_transcribe_audio_bounds_fallback_and_errors(monkeypatch):
    """Direct unit coverage for shared freefall.audio.stt.transcribe_audio()."""
    from unittest.mock import AsyncMock

    import pytest

    from freefall.audio import local_speech, stt
    from freefall.config import RAIXIS_SEED

    # 1. Invalid PCM lengths: empty, odd byte count, >30s at 24 kHz 16-bit mono.
    for bad in (b"", b"\x00\x01\x02", b"\x00" * (24000 * 2 * 30 + 2)):
        with pytest.raises(ValueError, match="invalid PCM length"):
            asyncio.run(stt.transcribe_audio(RAIXIS_SEED, bad))

    valid_pcm = b"\x00\x01" * 480

    # 2. AudioTooLong propagates without falling back to local speech.
    too_long_stt = SimpleNamespace(transcribe=AsyncMock(side_effect=stt.AudioTooLong("Raixis", 31.0, 30.0)))
    monkeypatch.setattr(stt, "make_stt", lambda spec, cfg: too_long_stt)
    monkeypatch.setattr(local_speech, "downloaded", lambda exclude=None: "local-whisper-tiny")
    with pytest.raises(stt.AudioTooLong):
        asyncio.run(stt.transcribe_audio(RAIXIS_SEED, valid_pcm))

    # 3. Cloud failure falls back to downloaded local model and fires on_fallback callback.
    calls = []
    fallback_fired = []

    def fake_make_stt(spec, cfg):
        calls.append(spec)
        if spec == RAIXIS_SEED:
            return SimpleNamespace(transcribe=AsyncMock(side_effect=RuntimeError("cloud offline")))
        return SimpleNamespace(transcribe=AsyncMock(return_value="本地识别结果"))

    monkeypatch.setattr(stt, "make_stt", fake_make_stt)
    monkeypatch.setattr(local_speech, "downloaded", lambda exclude=None: "whisper-tiny")
    text = asyncio.run(stt.transcribe_audio(RAIXIS_SEED, valid_pcm, on_fallback=lambda: fallback_fired.append(True)))
    assert text == "本地识别结果"
    assert calls == [RAIXIS_SEED, "whisper-tiny"]
    assert fallback_fired == [True]

    # 4. When local fallback also fails, original cloud exception is re-raised cleanly.
    def fake_both_fail(spec, cfg):
        if spec == RAIXIS_SEED:
            return SimpleNamespace(transcribe=AsyncMock(side_effect=RuntimeError("primary cloud error")))
        return SimpleNamespace(transcribe=AsyncMock(side_effect=OSError("local broken")))

    monkeypatch.setattr(stt, "make_stt", fake_both_fail)
    with pytest.raises(RuntimeError, match="primary cloud error"):
        asyncio.run(stt.transcribe_audio(RAIXIS_SEED, valid_pcm))
