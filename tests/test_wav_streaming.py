"""Stream mono WAV files while preserving the whole-recording channel policy.

Adapted from walidboulanouar/freefall#3335 by jiangjiangshishi123 (MIT).
"""

import asyncio
import builtins
import io
import os
import struct
import wave
from contextlib import aclosing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from freefall.audio import sources
from freefall.audio.voice import VoicePipeline


def write(path, pcm, rate=16000, channels=1, width=2):
    with wave.open(str(path), "wb") as audio:
        audio.setparams((channels, width, rate, 0, "NONE", "PCM"))
        audio.writeframes(pcm)


def observe(path, monkeypatch):
    opened, reads = [], []
    real_open, readframes = builtins.open, wave.Wave_read.readframes

    def track_open(name, *args, **kwargs):
        stream = real_open(name, *args, **kwargs)
        if str(name) == str(path):
            opened.append(stream)
        return stream

    def track_read(wav, frames):
        data = readframes(wav, frames)
        reads.append(len(data))
        return data

    monkeypatch.setattr(builtins, "open", track_open)
    monkeypatch.setattr(wave.Wave_read, "readframes", track_read)
    return opened, reads


@pytest.mark.parametrize("cancel", [False, True], ids=["first-block", "cancel-before-first"])
def test_early_exit_reads_at_most_one_block_and_the_last_frame(tmp_path, monkeypatch, cancel):
    path = tmp_path / "speech.wav"
    write(path, b"\0\x10" * 48000, rate=48000)
    opened, reads = observe(path, monkeypatch)

    async def start():
        async with aclosing(sources.wav_chunks(path, realtime=cancel)) as stream:
            first = asyncio.ensure_future(anext(stream))
            if cancel:
                asyncio.get_running_loop().call_soon(first.cancel)
                with pytest.raises(asyncio.CancelledError):
                    await first
            else:
                assert await first == (b"\0\x10" * 1440, 48000)

    asyncio.run(start())
    assert len(opened) == 1 and opened[0].closed
    assert sum(reads) <= (1440 + 1) * 2


@pytest.mark.parametrize("channels", [1, 2])
@pytest.mark.parametrize("defect", ["cut", "partial", "only-partial", "overrun"])
def test_invalid_last_frame_stops_before_first_utterance(tmp_path, channels, defect):
    path = tmp_path / "broken.wav"
    speech = (b"\0\x20" * 4800 + bytes(19200)) * channels
    if defect == "cut":
        write(path, speech, channels=channels)
        path.write_bytes(path.read_bytes()[:-2])
    elif defect == "overrun":
        write(path, speech, channels=channels)
        data = bytearray(path.read_bytes())
        struct.pack_into("<I", data, 40, len(speech) + 4096)
        path.write_bytes(data)
    else:
        write(path, (speech if defect == "partial" else b"") + b"x", channels=channels)
    engine = AsyncMock()
    pipe = VoicePipeline(engine, None)
    with pytest.raises(ValueError, match="truncated PCM WAV"):
        asyncio.run(pipe.run(sources.wav_chunks(path, realtime=False)))
    engine.transcribe.assert_not_awaited()
    assert not pipe.events


@pytest.mark.parametrize("change", ["same-size", "shorter"])
def test_mid_playback_edit_never_delivers_a_second_block(tmp_path, monkeypatch, change):
    path = tmp_path / "edited.wav"
    write(path, b"\0\x20" * 4800)
    opened, _ = observe(path, monkeypatch)

    async def edit():
        async with aclosing(sources.wav_chunks(path, realtime=False)) as stream:
            await anext(stream)
            if change == "shorter":
                path.write_bytes(b"")
            else:
                write(path, b"\0\x30" * 4800)
            os.utime(path, (1700000000, 1700000000))
            with pytest.raises(ValueError, match="WAV.*changed|truncated PCM WAV"):
                await anext(stream)

    asyncio.run(edit())
    assert opened[0].closed


def test_a_short_read_after_validation_stops_playback(tmp_path, monkeypatch):
    path = tmp_path / "short-read.wav"
    write(path, bytes(16000))
    opened, _ = observe(path, monkeypatch)
    readframes = wave.Wave_read.readframes

    async def replay():
        async with aclosing(sources.wav_chunks(path, realtime=False)) as stream:
            await anext(stream)
            monkeypatch.setattr(wave.Wave_read, "readframes", lambda w, n: readframes(w, n)[:-2])
            with pytest.raises(ValueError, match="truncated PCM WAV"):
                await anext(stream)

    asyncio.run(replay())
    assert opened[0].closed


def test_read_time_is_included_in_each_deadline(tmp_path, monkeypatch):
    path = tmp_path / "paced.wav"
    write(path, bytes(1440 * 2))
    now = 0.0
    times = []
    original = wave.Wave_read.readframes

    def read(reader, frames):
        nonlocal now
        if frames > 1:
            now += 0.003
        return original(reader, frames)

    async def sleep(delay):
        nonlocal now
        now += delay

    async def play():
        async for _ in sources.wav_chunks(path):
            times.append(now)

    monkeypatch.setattr(wave.Wave_read, "readframes", read)
    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(sources, "asyncio", SimpleNamespace(get_running_loop=lambda: clock, sleep=sleep))
    asyncio.run(play())
    assert times == pytest.approx([0.030, 0.060, 0.090])


def test_forward_only_input_keeps_whole_file_validation(tmp_path, monkeypatch):
    path = tmp_path / "pipe.wav"
    pcm = b"\0\x10" * 1000
    write(path, pcm)

    class Pipe(io.BytesIO):
        def seekable(self):
            return False

        def tell(self):
            raise io.UnsupportedOperation("forward only")

        def seek(self, *args):
            raise io.UnsupportedOperation("forward only")

    data = path.read_bytes()

    async def play():
        return b"".join([chunk async for chunk, _ in sources.wav_chunks(path, realtime=False)])

    original = builtins.open
    monkeypatch.setattr(
        builtins, "open", lambda p, *a, **kw: Pipe(data) if str(p) == str(path) else original(p, *a, **kw)
    )
    assert asyncio.run(play()) == pcm
    data = data[:-2]
    with pytest.raises(ValueError, match="truncated PCM WAV"):
        asyncio.run(play())


def test_multichannel_replay_keeps_one_channel_for_the_whole_file(tmp_path):
    path = tmp_path / "opposite.wav"
    first = struct.pack("<hh", 4000, -3960) * 480
    rest = struct.pack("<hh", 3960, -4040) * 960
    write(path, first + rest, channels=2)

    async def replay():
        return [pcm async for pcm, _ in sources.wav_chunks(path, realtime=False)]

    # The right channel wins overall although the first block alone favors the left.
    assert asyncio.run(replay()) == [struct.pack("<h", -3960) * 480] + [struct.pack("<h", -4040) * 480] * 2
