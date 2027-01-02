"""Validate synthetic audio before using it as 16 kHz mono PCM16."""

import hashlib
import io
import wave

import pytest

from freefall.stardive import audio


@pytest.mark.parametrize("fault", ["valid", "stereo", "8bit", "rate", "truncated", "empty", "missing_header"])
def test_synthetic_cache_requires_complete_mono_pcm16(tmp_path, monkeypatch, fault):
    text = "fixture"
    key = hashlib.sha256(f"Tingting:185:10:{text}".encode()).hexdigest()[:16]
    path = tmp_path / f"zh_{key}.wav"
    raw = bytes(640)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(2 if fault == "stereo" else 1)
        wav.setsampwidth(1 if fault == "8bit" else 2)
        wav.setframerate(8000 if fault == "rate" else 16000)
        wav.writeframes(b"" if fault == "empty" else raw)
    contents = buf.getvalue()
    if fault == "truncated":
        contents = contents[:-2]
    elif fault == "missing_header":
        contents = b""
    path.write_bytes(contents)
    monkeypatch.setattr(audio, "_find_ffmpeg", lambda: pytest.fail("no synthesis on cache hits"))

    def reuse():
        return audio.synthesize_mandarin_pcm(text, cache_dir=tmp_path, pad_silence_ms=10)

    if fault == "valid":
        assert reuse() == raw + bytes(320)
    else:
        with pytest.raises(ValueError, match="16 kHz mono PCM16"):
            reuse()
    assert path.read_bytes() == contents
