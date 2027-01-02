"""Changing the rate needs a whole sample. The same-rate path passes bytes through."""

import struct

import pytest

from freefall.live.base import resample_pcm16


@pytest.mark.parametrize(("src", "dst"), [(24_000, 16_000), (16_000, 24_000)])
def test_resampling_needs_a_complete_pcm16_sample(src, dst):
    assert resample_pcm16(b"", src, dst) == b""
    assert resample_pcm16(b"\x01", src, dst) == b""


@pytest.mark.parametrize(("src", "dst"), [(24_000, 16_000), (16_000, 24_000)])
def test_resampling_ignores_only_the_incomplete_tail(src, dst):
    pcm = b"\x00\x80\xff\x7f"
    complete = resample_pcm16(pcm, src, dst)
    assert complete and len(complete) % 2 == 0
    assert resample_pcm16(pcm + b"\x01", src, dst) == complete


@pytest.mark.parametrize("chunk", [b"\x01", b"\x01\x00\x02"])
def test_same_rate_passes_through_even_a_partial_sample(chunk):
    assert resample_pcm16(chunk, 24_000, 24_000) == chunk


def test_microphone_packet_keeps_samples_and_truncates_midpoints_toward_zero():
    packet = struct.pack("<12h", -32768, -32768, -32767, 32767, 32767, 32766, 13, -32768, 32767, -21, -13, 8) * 40
    expected = struct.pack("<8h", -32768, -32767, 32767, 32766, 13, 0, -21, -2) * 40
    assert resample_pcm16(packet, 24_000, 16_000) == expected
    assert resample_pcm16(packet + b"\xff", 24_000, 16_000) == expected
