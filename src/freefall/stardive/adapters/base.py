"""Base interface and telemetry types for orthogonal StarDive model adapters."""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

from ..context import ContextManager
from ..vision import ScaledFrame


def _usage_count(value: object, fallback: int) -> int:
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        try:
            return int(value)
        except ValueError:  # beyond the interpreter's integer conversion limit
            pass
    return fallback


@dataclass
class TurnTelemetry:
    model: str
    arch: str  # "realtime_ws" | "multimodal_http" | "simulated_video_vlm"
    audio_mode: str  # "pcm_stream" | "wav_direct" | "asr_stream" | "text"
    asr_ms: float = 0.0
    ttft_ms: float = 0.0
    decode_ms: float = 0.0
    total_ms: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    audio_tokens: int = 0
    image_tokens: int = 0
    transcript: str = ""
    raw_text: str = ""
    cancelled: bool = False
    error: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def record_http_usage(self, usage: object, *, responses: bool = False) -> None:
        """Merge valid counters independently, including split usage events."""
        if not isinstance(usage, dict):
            return
        prompt, output = ("input_tokens", "output_tokens") if responses else ("prompt_tokens", "completion_tokens")
        self.input_tokens = _usage_count(usage.get(prompt), self.input_tokens)
        self.output_tokens = _usage_count(usage.get(output), self.output_tokens)
        details = usage.get(f"{prompt}_details")
        if isinstance(details, dict):
            self.cached_tokens = _usage_count(details.get("cached_tokens"), self.cached_tokens)
            self.audio_tokens = _usage_count(details.get("audio_tokens"), self.audio_tokens)
            self.image_tokens = _usage_count(details.get("image_tokens"), self.image_tokens)
        self.cached_tokens = _usage_count(usage.get("prompt_cache_hit_tokens"), self.cached_tokens)


class ModelSessionAdapter(ABC):
    """Unified decoupled contract between StarDive media/execution base and any model."""

    arch: str = "base"
    model: str = ""
    name: str = ""

    def __init__(self) -> None:
        self.last_telemetry = TurnTelemetry(model=self.model, arch=self.arch, audio_mode="text")

    async def open(self, system_prompt: str) -> None:
        return None

    async def close(self) -> None:
        return None

    async def reset_session(self, system_prompt: str) -> None:
        await self.close()
        await self.open(system_prompt)

    @abstractmethod
    async def stream_turn(
        self,
        *,
        context: ContextManager,
        frame: ScaledFrame | None,
        user_text: str,
        audio_pcm: bytes | None = None,
        audio_wav: bytes | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> AsyncIterator[str]:
        """Yield incremental text deltas for the current turn and populate `last_telemetry`."""
        if False:  # pragma: no cover
            yield ""
