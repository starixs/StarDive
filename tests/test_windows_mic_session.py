"""Synthetic, local-only coverage of the Windows call lifetime and per-endpoint gate."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

np = pytest.importorskip("numpy")

from freefall.audio.mic_calibration import MicProfileStore  # noqa: E402
from freefall.audio.speaker_profile import SessionSpeaker, WindowsVoiceFilter  # noqa: E402
from freefall.live.speaker_lock import WindowsStreamFilter  # noqa: E402
from freefall.server.session import _windows_lock, _windows_mic_profile, _windows_speaker_encoder  # noqa: E402

FRAME = b"\x00\x20" * 320
OWNER, OTHER = np.eye(192, dtype=np.float32)[:2]


def test_windows_mic_selection_is_per_endpoint(tmp_path, monkeypatch):
    store = MicProfileStore(tmp_path)
    store.set_mode("a" * 64, "quiet")
    store.set_mode("b" * 64, "nearfield")
    for key, mode in [("a", "quiet"), ("b", "nearfield"), ("c", "auto")]:
        monkeypatch.setenv("STARDIVE_WINDOWS_MIC", key * 64)
        gate, profile = _windows_mic_profile(tmp_path)
        assert gate.sensitivity_mode == mode and profile.mic_uid == key * 64


def test_session_never_reads_persisted_voice(monkeypatch):
    from freefall.audio import speaker_embedding as speaker

    store = Mock()
    monkeypatch.setenv("STARDIVE_SPEAKER", "session")
    monkeypatch.setattr(speaker, "_sherpa", lambda: None)
    monkeypatch.setattr(speaker, "models_ready", lambda root: True)
    assert _windows_speaker_encoder(store)[0] is None
    monkeypatch.setenv("STARDIVE_SPEAKER", "off")
    assert _windows_speaker_encoder(store) is None
    store.load.assert_not_called()
    monkeypatch.setenv("STARDIVE_SPEAKER", "saved")
    store.load.return_value = None
    with pytest.raises(ValueError):
        _windows_speaker_encoder(store)


def test_session_speaker_verifies_before_upload_and_expires():
    async def run():
        encoder = Mock()
        encoder.extract_16k.side_effect = [OWNER, OTHER, OWNER, OTHER]
        lock = _windows_lock("first", (None, encoder))
        lock.begin_utterance(1, "short")
        assert await lock.feed_16k(1, "short", FRAME * 20, voiced=True, final=True) == "cancel_to_closed"
        assert not lock.session_speaker.ready()
        for name, allowed in [("first", True), ("stranger", False), ("return", True)]:
            key = (1, name)
            lock.begin_utterance(*key)
            await lock.feed_16k(*key, FRAME * 25, voiced=True)
            assert not lock.can_upload(*key) and not lock.take_buffered_audio(*key)
            await lock.feed_16k(*key, FRAME * 25, voiced=True)
            assert lock.can_upload(*key) == lock.can_dispatch_action(*key) == allowed
            assert lock.take_buffered_audio(*key) == (FRAME * 50 if allowed else b"")
        lock.end_call()
        assert not lock.can_upload(*key) and not lock.session_speaker.ready()
        other = _windows_lock("second", (None, encoder))
        other.begin_utterance(1, "other")
        assert await other.feed_16k(1, "other", FRAME * 50, voiced=True) == "verified"

    asyncio.run(run())


def test_segmented_session_filter_ignores_other_speakers():
    reference = SessionSpeaker()
    encoder = Mock()
    encoder.extract_16k.side_effect = [OWNER, OTHER]
    filt = WindowsVoiceFilter(encoder=encoder, detector=Mock(feed=lambda frame: 1), session_speaker=reference)
    clip = b"\x00\x20" * 24000
    assert not filt.process(clip[:16000]) and not reference.ready()
    assert filt.process(clip) == clip
    assert not filt.process(clip)
    reference.close()
    assert not reference.ready()


def test_realtime_gate_does_not_send_unverified_speaker():
    async def run():
        encoder = Mock()
        encoder.extract_16k.side_effect = [OWNER, OTHER]
        lock = _windows_lock("live", (None, encoder))
        gate = Mock()
        filt = WindowsStreamFilter(gate, lock)
        for uid in (1, 2):
            gate.feed_packet.return_value = []
            prefix = bytes([uid]) * 960 * 4
            assert not any(await filt.feed(prefix))
            ev = NS(kind="open", utterance_id=uid, pcm16=FRAME * 5, silent_ms=0)
            gate.feed_packet.return_value = [ev]
            packet = b"\x00\x20" * 480
            assert not any(await filt.feed(packet))
            ev.kind, ev.pcm16 = "audio", FRAME
            for _ in range(44):
                assert not any(await filt.feed(packet))
            output = await filt.feed(packet)
            if uid == 1:
                assert output == prefix + packet * 46
            else:
                assert not any(output)
            ev.kind = "close"
            await filt.feed(bytes(960))

    asyncio.run(run())


def test_reset_discards_previous_capture():
    async def run():
        gate = Mock()
        filt = WindowsStreamFilter(gate, _windows_lock("test", None))
        gate.feed_packet.return_value = []
        await filt.feed(b"A" * 980)
        filt.reset()
        gate.feed_packet.return_value = [NS(kind="open", utterance_id=1, pcm16=FRAME * 5, silent_ms=0)]
        assert await filt.feed(b"B" * 960) == b"B" * 960

    asyncio.run(run())


@pytest.mark.parametrize(
    "model",
    ["sensevoice:small", "qwen3-asr:0.6b", "whisper-local", "raixis", "local-live", False, "no-proof", "local-error"],
)
def test_ws_recording_only_returns_transcript(monkeypatch, tmp_path, model):
    import json
    from unittest.mock import AsyncMock

    from brain_host import as_brain_host
    from freefall import raixis_auth
    from freefall.audio import windows_asr
    from freefall.config import Config, RAIXIS_SEED
    from freefall.server import windows_ui
    from freefall.server.session import HEADER, Session

    as_brain_host(monkeypatch, "windows")
    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)
    monkeypatch.setattr(WindowsVoiceFilter, "process", lambda self, pcm: pcm)
    monkeypatch.setattr(windows_asr, "installed", lambda spec: True)
    remote = AsyncMock(return_value="hello")
    local = AsyncMock(return_value="hello")
    if model == "local-error":
        local.side_effect = RuntimeError("offline")
    monkeypatch.setattr(windows_asr, "recognizer", lambda spec, lang: NS(transcribe=local))
    monkeypatch.setattr(windows_ui, "transcribe", remote)

    async def run():
        cfg = Config(provider=RAIXIS_SEED, stt="off")
        cfg.data_dir = str(tmp_path)
        s = Session(cfg, Mock(send=AsyncMock()))
        s.owner = True
        s.owner_proof = None if model == "no-proof" else "a" * 64
        s.platform = "windows"
        s.emit, s.start = AsyncMock(), AsyncMock()
        s.windows_speaker_store = Mock(load=lambda **kw: None)
        pcm = FRAME * 30
        await s.receive(HEADER.pack(2, 0.2, 42) + pcm)
        choice = {"no-proof": "raixis", "local-error": windows_asr.DEFAULT}.get(model, model)
        await s.receive(json.dumps({"type": "input.audio.end", "data": {"transcribe_only": choice}}))
        if s.transcription:
            await s.transcription
        s.start.assert_not_awaited()
        assert not s.audio
        if model in ("local-live", False, "no-proof", "local-error"):
            assert s.emit.await_args.args[0] == "error"
            remote.assert_not_awaited()
            return
        s.emit.assert_awaited_once_with(
            "live.transcript", role="user", text="hello", final=True, acting=False, recording_seq=42
        )
        if model in ("whisper-local", "raixis"):
            remote.assert_awaited_once_with(RAIXIS_SEED if model == "raixis" else model, pcm)
        else:
            local.assert_awaited_once_with(pcm, 24000)
            remote.assert_not_awaited()

    asyncio.run(run())
