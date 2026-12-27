"""Offline smoke check for optional local single-utterance models."""

import asyncio
import sys
import wave

from freefall.audio import windows_asr as asr


async def check(spec, pcm, expected):
    model = asr.recognizer(spec)
    for _ in range(2):
        assert await model.transcribe(pcm, 24000) == expected
    print("PASS", spec, flush=True)


if __name__ == "__main__":
    assert asr.transcript_text("language Chinese<asr_text>测试") == "测试"
    assert asr.transcript_text("language None<asr_text>") == ""
    assert asr.transcript_text("plain text") == "plain text"
    with wave.open(sys.argv[1], "rb") as source:
        assert (source.getframerate(), source.getnchannels(), source.getsampwidth()) == (24000, 1, 2)
        data = source.readframes(source.getnframes())
    for model in (asr.SMALL, asr.LARGE):
        asyncio.run(check(model, data, sys.argv[2]))
