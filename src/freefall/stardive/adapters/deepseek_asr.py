"""Bridge DeepSeek HTTP ASR (`deepseek:asr`) to the `transcribe_stream` interface.

`DeepSeekVLMAdapter` consumes a recognizer exposing `transcribe_stream(pcm)` that
returns an `ASRResult` (16 kHz mono PCM16, matching `stardive.audio.SAMPLE_RATE`).
`DeepSeekTranscription` already talks to DeepSeek's `/v1/tools/asr` with key, URL
and size checks; this wrapper adapts its return type without duplicating the
upload logic, so a DeepSeek model can be benchmarked with a DeepSeek-only key.
"""

from __future__ import annotations

import time

from ...audio.stt import DeepSeekTranscription
from ..audio import SAMPLE_RATE, ASRResult


class DeepSeekStreamASR:
    """Adapt a `DeepSeekTranscription` instance to `transcribe_stream`."""

    def __init__(self, stt: DeepSeekTranscription) -> None:
        self.stt = stt
        self.name = stt.name

    @property
    def key_missing(self) -> bool:
        return self.stt.key_missing

    async def transcribe_stream(self, pcm: bytes) -> ASRResult:
        t0 = time.perf_counter()
        text = await self.stt.transcribe(pcm, SAMPLE_RATE)
        final_ms = (time.perf_counter() - t0) * 1000.0
        return ASRResult(transcript=text, first_partial_ms=None, final_ms=final_ms, partials=[])
