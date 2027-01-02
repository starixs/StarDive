"""The PCM frame statistics stay bit-identical to their reference formulas.

`pcm_rms`, `pcm_zcr` and `pcm_speech_band_ratio` run on every 20 ms audio
frame, so they now use C-level integer loops (`math.sumprod` and a sign-bit
fold) instead of per-sample Python generators. These tests pin the exact
results, including the Python 3.11 fallback without `math.sumprod`.
"""

from __future__ import annotations

import math
import random
import struct

import pytest

from freefall.stardive import audio
from freefall.stardive.audio import pcm_rms, pcm_speech_band_ratio, pcm_zcr


def _reference_rms(chunk: bytes) -> float:
    if len(chunk) < 2:
        return 0.0
    n = len(chunk) // 2
    samples = struct.unpack(f"<{n}h", chunk[: n * 2])
    return math.sqrt(sum(s * s for s in samples) / n)


def _reference_zcr(chunk: bytes) -> float:
    if len(chunk) < 4:
        return 0.0
    n = len(chunk) // 2
    samples = struct.unpack(f"<{n}h", chunk[: n * 2])
    crossings = sum(1 for i in range(1, n) if (samples[i - 1] >= 0) != (samples[i] >= 0))
    return crossings / max(1, n - 1)


def _reference_band_ratio(chunk: bytes) -> float:
    if len(chunk) < 8:
        return 0.0
    n = len(chunk) // 2
    samples = struct.unpack(f"<{n}h", chunk[: n * 2])
    total_e = sum(s * s for s in samples) / max(1, n)
    if total_e <= 1e-6:
        return 0.0
    diff_e = sum((samples[i] - samples[i - 1]) ** 2 for i in range(1, n)) / max(1, n - 1)
    ratio = diff_e / total_e
    return max(0.0, min(1.0, 1.0 - max(0.0, ratio - 1.6) / 2.0))


def _pack(samples: list[int]) -> bytes:
    return struct.pack(f"<{len(samples)}h", *samples)


def _tone(samples: int, hz: float = 300.0, rate: float = 16000.0, amplitude: int = 4000) -> bytes:
    return _pack([int(amplitude * math.sin(2 * math.pi * hz * i / rate)) for i in range(samples)])


def _signals() -> list[bytes]:
    rng = random.Random(20270102)
    out = [b"", b"\x00", b"\x01\x02", b"\xff\x7f", b"\x00\x80", b"\x00\x80\x00\x80", b"\x00\x00\x00\x00"]
    for n in (1, 2, 3, 4, 5, 6, 7, 8, 9, 15, 16, 17, 159, 160, 240, 319, 320, 321, 480, 481, 640, 1000, 2000):
        out.append(_pack([0] * n))
        out.append(_pack([rng.randint(-32768, 32767) for _ in range(n)]))
        out.append(_pack([rng.choice([-32768, -1, 0, 1, 32767]) for _ in range(n)]))
        out.append(_tone(n))
        out.append(bytes(rng.getrandbits(8) for _ in range(2 * n)))
    for _ in range(120):
        n = rng.randint(1, 600)
        # Odd byte lengths exercise the trailing partial sample.
        out.append(bytes(rng.getrandbits(8) for _ in range(2 * n + rng.randint(0, 1))))
    return out


SIGNALS = _signals()


def test_reference_functions_match_the_committed_statistics():
    for chunk in SIGNALS:
        assert pcm_rms(chunk) == _reference_rms(chunk)
        assert pcm_zcr(chunk) == _reference_zcr(chunk)
        assert pcm_speech_band_ratio(chunk) == _reference_band_ratio(chunk)


def test_statistics_accept_bytearray_and_memoryview_inputs():
    for chunk in SIGNALS[:40]:
        for view in (bytearray(chunk), memoryview(chunk)):
            assert pcm_rms(view) == _reference_rms(chunk)
            assert pcm_zcr(view) == _reference_zcr(chunk)
            assert pcm_speech_band_ratio(view) == _reference_band_ratio(chunk)


def test_short_frames_keep_their_zero_results():
    assert pcm_rms(b"") == 0.0
    assert pcm_rms(b"\x01") == 0.0
    assert pcm_zcr(b"") == 0.0
    assert pcm_zcr(b"\x01\x02\x03") == 0.0
    assert pcm_speech_band_ratio(b"") == 0.0
    assert pcm_speech_band_ratio(b"\x01\x02\x03\x04\x05\x06\x07") == 0.0


@pytest.mark.parametrize("length", [2, 3, 4, 5, 6])
def test_zcr_matches_exhaustive_sign_patterns(length: int):
    # Every combination of zero/negative samples for a short frame.
    for pattern in range(1 << length):
        samples = [-1000 if pattern >> i & 1 else 0 for i in range(length)]
        chunk = _pack(samples)
        assert pcm_zcr(chunk) == _reference_zcr(chunk)


def test_zcr_counts_negative_values_only():
    assert pcm_zcr(_pack([-32768, -32768])) == 0.0
    assert pcm_zcr(_pack([-32768, 32767])) == 1.0
    assert pcm_zcr(_pack([32767, -32768])) == 1.0
    assert pcm_zcr(_pack([0, -1])) == 1.0
    assert pcm_zcr(_pack([-1, 0])) == 1.0
    assert pcm_zcr(_pack([0, 1, -1, 1, 0])) == 0.5


def test_silence_and_steady_dc_have_no_speech_band_ratio():
    assert pcm_rms(_pack([0] * 320)) == 0.0
    assert pcm_speech_band_ratio(_pack([0] * 320)) == 0.0
    # A constant DC level has no first-order difference: smooth band, no crossings.
    assert pcm_speech_band_ratio(_pack([500] * 320)) == 1.0
    assert pcm_zcr(_pack([500] * 320)) == 0.0


def test_extreme_full_scale_samples_stay_exact():
    loud = _pack([-32768] * 320)
    assert pcm_rms(loud) == 32768.0
    alternating = _pack([-32768 if i % 2 else 32767 for i in range(480)])
    assert pcm_zcr(alternating) == 1.0
    assert pcm_speech_band_ratio(alternating) == 0.0
    assert pcm_speech_band_ratio(_tone(480)) > 0.9


def test_python311_fallback_without_sumprod_is_identical(monkeypatch):
    monkeypatch.setattr(audio, "_SUMPROD", None)
    for chunk in SIGNALS:
        assert pcm_rms(chunk) == _reference_rms(chunk)
        assert pcm_speech_band_ratio(chunk) == _reference_band_ratio(chunk)
        assert pcm_zcr(chunk) == _reference_zcr(chunk)


def test_spectral_vad_decisions_match_the_reference_statistics():
    vad = audio.SpectralSileroVAD(onnx_path="/nonexistent/silero.onnx")
    assert vad.backend == "spectral"

    def decision(chunk: bytes, floor: float) -> float:
        rms = _reference_rms(chunk)
        threshold = max(vad.rms_threshold, min(floor * 2.1, math.inf))
        if rms < threshold:
            return 0.0
        zcr = _reference_zcr(chunk)
        band = _reference_band_ratio(chunk)
        return rms if 0.008 <= zcr <= 0.42 and band >= 0.25 else 0.0

    tone = _tone(320)
    rng = random.Random(5)
    noise = _pack([rng.randint(-3000, 3000) for _ in range(320)])
    floor = 260.0 * 0.45
    assert vad._speech_rms(tone) == decision(tone, floor) > 0
    assert vad._speech_rms(noise) == decision(noise, floor)
    assert vad._speech_rms(_pack([0] * 320)) == 0.0
