"""Both StarDive VADs should retain onset audio and use PCM16 time."""

import math
import struct

import pytest

from freefall.stardive.audio import EnergyVAD, SpectralSileroVAD

TONE = struct.pack("<320h", *(int(4500 * math.sin(2 * math.pi * 440 * i / 16000)) for i in range(320)))
SHORT = TONE[:160]  # 5 ms at 16 kHz


@pytest.fixture(params=[EnergyVAD, SpectralSileroVAD])
def detector(request):
    return request.param


def test_partial_packets_do_not_advance_by_a_whole_frame(detector):
    vad = detector(onset_chunks=1, preroll_chunks=1)
    assert vad.feed(bytes(len(SHORT))) is None
    assert vad.feed(TONE) is None
    assert vad.feed(SHORT) is None
    first = vad.flush()
    assert first is not None
    assert (first.start_ms, first.end_ms, first.duration_ms) == pytest.approx((5, 30, 25))
    assert first.pcm == TONE + SHORT
    assert vad.feed(TONE) is None
    second = vad.flush()
    assert second is not None
    assert (second.start_ms, second.end_ms, second.duration_ms) == pytest.approx((30, 50, 20))


def test_short_silence_does_not_end_speech_early(detector):
    vad = detector(onset_chunks=1, silence_ms=20)
    assert vad.feed(TONE) is None
    assert vad.feed(b"") is None
    assert vad.feed(bytes(len(SHORT))) is None
    utt = vad.feed(bytes(len(TONE) - len(SHORT)))
    assert utt is not None
    assert utt.pcm == TONE + bytes(len(TONE))
    assert utt.end_ms == pytest.approx(40)


@pytest.mark.parametrize("preroll", [0, 1])
def test_short_preroll_preserves_the_entire_voiced_onset(detector, preroll):
    vad = detector(onset_chunks=3, preroll_chunks=preroll)
    assert vad.feed(bytes(len(TONE))) is None
    for _ in range(3):
        assert vad.feed(TONE) is None
    utt = vad.flush()
    assert utt is not None
    assert utt.pcm == TONE * 3
    assert (utt.start_ms, utt.end_ms, utt.duration_ms) == pytest.approx((20, 80, 60))


def test_duration_limit_reached_on_onset_flushes_immediately(detector):
    vad = detector(onset_chunks=3, max_speech_ms=60)
    assert vad.feed(TONE) is None
    assert vad.feed(TONE) is None
    utt = vad.feed(TONE)
    assert utt is not None
    assert utt.pcm == TONE * 3
    assert vad.flush() is None
