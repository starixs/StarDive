"""OpenAI Realtime backend for the always-on session (gpt-realtime-2.1).

One persistent WebSocket with server VAD (barge-in cancels the reply), audio
in at 24 kHz, screen frames as still `input_image` conversation items, and
function calling. Realtime has no video input, so every frame is a separate
image item that stays in the context: we send changed regions when they are
small and delete old image items so the 128K context does not fill up.
"""

from __future__ import annotations

import asyncio
import base64
import json
import ssl
from collections import deque
from typing import Any, AsyncIterator, Sequence

import certifi
from websockets.exceptions import ConnectionClosed

from freefall.config import ws_proxy
from freefall.providers._http import (
    WS_CLOSE_TIMEOUT_S,
    WS_SEND_TIMEOUT_S,
    no_redirect_ws_connect as connect,
    ws_aexit_bounded,
    ws_send_bounded,
)
from freefall.providers.base import ProviderError
from freefall.providers.openai_realtime import _validated_ws_url
from freefall.types import Frame, ToolSpec
from freefall.live.base import LiveEvent, MissingLiveKey, Usage


def usage_from(u: dict[str, Any]) -> Usage:
    i = u.get("input_token_details") or {}
    o = u.get("output_token_details") or {}
    out = Usage(
        in_text=int(i.get("text_tokens") or 0),
        in_audio=int(i.get("audio_tokens") or 0),
        in_image=int(i.get("image_tokens") or 0),
        out_text=int(o.get("text_tokens") or 0),
        out_audio=int(o.get("audio_tokens") or 0),
    )
    if not i and u.get("input_tokens"):
        out.in_text = int(u["input_tokens"])
    if not o and u.get("output_tokens"):
        out.out_text = int(u["output_tokens"])
    return out


# Adapted from codingfeng-fufu, Freefall PR 3473 (48b3cd71c993, MIT).
def _final_caption(response: dict, ref: tuple[str, int, int] | None, *, audio: bool) -> str:
    """Read only the completed assistant part that supplied this caption."""
    items = response.get("output")
    if response.get("status") != "completed" or not isinstance(items, list):
        return ""
    kind, field = ("output_audio", "transcript") if audio else ("output_text", "text")
    candidate = None
    for index, message in enumerate(items):
        if not isinstance(message, dict) or message.get("type") != "message":
            continue
        if message.get("role") != "assistant" or message.get("status") != "completed":
            continue
        parts = message.get("content")
        if not isinstance(parts, list):
            continue
        for slot, part in enumerate(parts):
            if ref is not None and (message.get("id"), index, slot) != ref:
                continue
            if not isinstance(part, dict) or part.get("type") != kind:
                continue
            text = part.get(field)
            if candidate is not None or not isinstance(text, str) or not text.strip():
                return ""
            candidate = text
    return candidate or ""


class _CaptionOrder:
    """Only the newest reply owns the preview. Never guess across an overlap."""

    def __init__(self):
        self.active: str | None = None
        self.pending: deque[str] = deque(maxlen=64)
        self.finished: deque[str] = deque(maxlen=64)
        self.unlabelled = 0
        # Once an unresolved ID has been evicted, only an explicit match
        # can establish ownership of a later caption on this connection.
        self.overflow = False

    def accepts(self, rid: str | None) -> bool:
        if self.active is not None:
            return not rid or rid == self.active
        return not self.pending and not self.overflow and rid not in self.finished

    def start(self, rid: str) -> bool:
        if rid in self.pending or rid in self.finished:
            return False
        if len(self.pending) == self.pending.maxlen:
            self.overflow = True
        self.pending.append(rid)
        self.active = rid
        return True

    def finish(self, rid: str | None) -> tuple[bool, bool]:
        """Return whether to finish this turn and whether the event belongs to it."""
        if rid in self.finished:
            return False, False
        if not self.pending:
            return (False, False) if self.overflow else (True, True)  # legacy stream without response.created
        current = rid == self.active and rid is not None
        if rid is None:
            current = len(self.pending) == 1 and not self.overflow and self.active is not None
            self.unlabelled += 1
        elif rid in self.pending:
            self.pending.remove(rid)
            self.finished.append(rid)
        else:
            return False, False
        empty = self.unlabelled >= len(self.pending)
        if empty:
            self.finished.extend(self.pending)
            self.pending.clear()
            self.unlabelled = 0
        finish = current or (empty and self.active is not None)
        if finish:
            self.active = None
        return finish, current


class OpenAIRealtimeBackend:
    max_fps = 0.5  # every image is a separate item billed on each reply
    # For about 2 s after an act, changed frames (mostly small crops) go out
    # faster so the model sees the result; keep_images bounds what stays billed.
    burst_fps = 2.5
    audio_rate = 24_000
    prefers_crops = True
    keep_images = 2
    vendor = "openai"
    key_account = "OPENAI_API_KEY"
    function_call_event = "response.output_item.done"
    text_delta_events = ("response.output_text.delta", "response.output_audio_transcript.delta")
    audio_delta_events = ("response.output_audio.delta",)

    def __init__(
        self,
        model: str = "gpt-realtime-2.1",
        *,
        api_key: str | None,
        base_url: str = "https://api.openai.com/v1",
        silence_ms: int = 300,
        speak: bool = False,
        transcribe: str | None = "gpt-4o-mini-transcribe",
    ):
        if not api_key:
            raise MissingLiveKey(self.vendor, self.key_account)
        self.model = model
        self.name = f"{self.vendor}-realtime:{model}"
        self._key = api_key
        self.base_url = base_url.rstrip("/")
        self.silence_ms = silence_ms
        self.speak = speak
        self.transcribe = transcribe
        self._ws = None
        self._cm = None
        self._lock = asyncio.Lock()
        self._images: list[str] = []
        self._crops_since_full = 0
        self._seq = 0
        self.frames_sent = 0
        self.reconnects = 0
        self._last_audio = 0

    def url(self) -> str:
        return _validated_ws_url(self.base_url, self.model)

    def session_update(self, system: str, tools: Sequence[ToolSpec]) -> dict:
        audio_in: dict[str, Any] = {
            "format": {"type": "audio/pcm", "rate": 24000},
            "turn_detection": {
                "type": "server_vad",
                "silence_duration_ms": self.silence_ms,
                "create_response": True,
                "interrupt_response": True,
            },
        }
        if self.transcribe:
            audio_in["transcription"] = {"model": self.transcribe}
        session: dict[str, Any] = {
            "type": "realtime",
            "instructions": system,
            "output_modalities": ["audio"] if self.speak else ["text"],
            "audio": {"input": audio_in},
            "tools": [
                {"type": "function", "name": t.name, "description": t.description, "parameters": t.parameters}
                for t in tools
            ],
            "tool_choice": "auto",
        }
        return {"type": "session.update", "session": session}

    async def connect(self, system: str, tools: Sequence[ToolSpec]) -> None:
        url = self.url()
        self._cm = connect(
            url,
            ssl=ssl.create_default_context(cafile=certifi.where()) if url.startswith("wss://") else None,
            additional_headers={"Authorization": f"Bearer {self._key}"},
            max_size=16 << 20,
            proxy=ws_proxy(url),
        )
        self._ws = await self._cm.__aenter__()
        await self._send(self.session_update(system, tools))
        self._images.clear()
        self._crops_since_full = 0
        self.prefers_crops = False  # no full screen in the new conversation yet

    async def _send(self, payload: dict) -> None:
        async with self._lock:
            ws = self._ws
            if ws is None:
                raise ProviderError("Realtime WebSocket is not connected")
            await ws_send_bounded(ws, json.dumps(payload), timeout_s=WS_SEND_TIMEOUT_S)

    async def send_audio(self, pcm: bytes, rate: int) -> None:
        from .base import resample_pcm16

        await self._send(
            {"type": "input_audio_buffer.append", "audio": base64.b64encode(resample_pcm16(pcm, rate, 24000)).decode()}
        )

    def image_content(self, frame: Frame) -> dict:
        return {"type": "input_image", "image_url": f"data:{frame.mime};base64,{frame.b64()}"}

    async def send_frame(self, frame: Frame, note: str = "") -> bool:
        crop = "crop" in frame.meta
        if crop and (not self._images or not self.prefers_crops):
            return False
        self._seq += 1
        item_id = f"img_{self._seq:06d}"
        content = [self.image_content(frame)]
        if note:
            content.insert(0, {"type": "input_text", "text": note})
        await self._send(
            {
                "type": "conversation.item.create",
                "item": {"id": item_id, "type": "message", "role": "user", "content": content},
            }
        )
        # Crops are relative to the previous update. Keep the whole chain
        # from its full screen, then replace it with a fresh full screen.
        rebase = self._crops_since_full > 0 and not crop
        while self._images and (rebase or len(self._images) >= self.keep_images):
            index = -1 if rebase else 0  # retire dependent crops before their base
            await self._send({"type": "conversation.item.delete", "item_id": self._images[index]})
            self._images.pop(index)
        self._images.append(item_id)
        self._crops_since_full = self._crops_since_full + 1 if crop else 0
        self.prefers_crops = self._crops_since_full + 1 < self.keep_images
        self.frames_sent += 1
        return True

    async def send_text(self, text: str) -> None:
        await self._send(
            {
                "type": "conversation.item.create",
                "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]},
            }
        )
        await self._send({"type": "response.create"})

    async def send_tool_result(self, call_id: str, name: str, result: dict) -> None:
        await self._send(
            {
                "type": "conversation.item.create",
                "item": {"type": "function_call_output", "call_id": call_id, "output": json.dumps(result)},
            }
        )
        await self._send({"type": "response.create"})

    async def events(self) -> AsyncIterator[LiveEvent]:
        # One current caption, even when an earlier transcription finishes
        # later. Keep only recent speech IDs, never any audio or text.
        speech_items: deque[str] = deque(maxlen=64)
        cancelled_responses: set[str] = set()
        recent_cancellations: deque[tuple[str, str]] = deque(maxlen=64)
        output_events = (*self.text_delta_events, *self.audio_delta_events, self.function_call_event)
        caption_events = (*self.text_delta_events, "response.output_text.done", "response.output_audio_transcript.done")
        order = _CaptionOrder()
        caption_ref: tuple[str, int, int] | None = None
        recover = False
        reset_caption = False
        caption_kind = "response.output_audio_transcript" if self.speak else "response.output_text"
        while True:
            try:
                ev = json.loads(await self._ws.recv())
            except ConnectionClosed as exc:
                yield LiveEvent("error", text=f"closed ({exc.code})")
                yield LiveEvent("closed")
                return
            kind = ev.get("type", "")
            item = ev.get("item_id")
            if self.vendor == "openai":
                if kind == "response.created":
                    response = ev.get("response")
                    rid = response.get("id") if isinstance(response, dict) else None
                    replacing = order.active is not None
                    if isinstance(rid, str) and rid and rid not in cancelled_responses and order.start(rid):
                        reset_caption = replacing
                        caption_ref, recover = None, True
                    continue
                if kind in ("input_audio_buffer.speech_started", "input_audio_buffer.committed"):
                    if isinstance(item, str) and item and item not in speech_items:
                        speech_items.append(item)
                elif kind in (
                    "conversation.item.input_audio_transcription.delta",
                    "conversation.item.input_audio_transcription.completed",
                ):
                    if speech_items and item != speech_items[-1] and item in speech_items:
                        continue
            # A late tool call can have a new call_id even after its response was cancelled.
            if kind in output_events:
                response_id = ev.get("response_id")
                if isinstance(response_id, str) and response_id in cancelled_responses:
                    continue
            if kind in caption_events and self.vendor == "openai":
                rid = ev.get("response_id")
                if not order.accepts(rid):
                    continue
                # A missing delta is recoverable, a mix of different parts is not.
                index, slot = ev.get("output_index"), ev.get("content_index")
                if (
                    rid != order.active
                    or not kind.startswith(caption_kind + ".")
                    or not isinstance(item, str)
                    or not item
                    or type(index) is not int
                    or type(slot) is not int
                    or (caption_ref is not None and caption_ref != (item, index, slot))
                ):
                    recover = False
                else:
                    caption_ref = (item, index, slot)
            if kind in self.text_delta_events:
                yield LiveEvent("transcript_out", text=ev.get("delta", ""), replace=reset_caption)
                reset_caption = False
            elif kind in self.audio_delta_events:
                yield LiveEvent("audio_out", audio=base64.b64decode(ev.get("delta", "")))
            elif kind == "conversation.item.input_audio_transcription.delta":
                yield LiveEvent("transcript_in", text=ev.get("delta", ""))
            elif kind == "conversation.item.input_audio_transcription.completed":
                yield LiveEvent("transcript_in", text=ev.get("transcript", ""), final=True)
            elif kind == "input_audio_buffer.speech_started":
                yield LiveEvent("activity", active=True)
            elif kind == "input_audio_buffer.speech_stopped":
                yield LiveEvent("activity", active=False)
            elif kind == self.function_call_event:
                if kind == "response.output_item.done":
                    # The argument stream can end even when the call is interrupted.
                    ev = ev.get("item") or {}
                    if ev.get("type") != "function_call" or ev.get("status") != "completed":
                        continue
                try:
                    args = json.loads(ev.get("arguments") or "{}")
                except ValueError:
                    args = {"_raw": ev.get("arguments")}
                yield LiveEvent("tool_call", call_id=ev.get("call_id", ""), name=ev.get("name", ""), args=args)
            elif kind == "response.done":
                resp = ev.get("response") or {}
                response_id = resp.get("id")
                if resp.get("status") == "cancelled":
                    if isinstance(response_id, str) and response_id:
                        # A replay can interrupt the next reply and count usage twice.
                        event_id = ev.get("event_id")
                        if isinstance(event_id, str) and event_id:
                            key = (response_id, event_id)
                            if key in recent_cancellations:
                                continue
                            recent_cancellations.append(key)
                        cancelled_responses.add(response_id)
                tracked = order.active is not None
                finish, current = order.finish(response_id)
                if current and resp.get("status") == "cancelled":
                    yield LiveEvent("interrupted")
                if resp.get("usage"):
                    yield LiveEvent("usage", usage=usage_from(resp["usage"]))
                if not finish:
                    continue
                # If anonymous completions overlap, keep the observed preview.
                matched = tracked and current and recover
                caption = _final_caption(resp, caption_ref, audio=self.speak) if matched else ""
                yield LiveEvent("turn_complete", text=caption, replace=bool(caption) or reset_caption)
                reset_caption = False
            elif kind == "error":
                err = ev.get("error") or {}
                yield LiveEvent("error", text=str(err.get("code") or err.get("message") or "error"))

    async def close(self) -> None:
        cm, ws, self._cm, self._ws = self._cm, self._ws, None, None
        if cm is not None:
            await ws_aexit_bounded(cm, ws, timeout_s=WS_CLOSE_TIMEOUT_S)


def create(model: str, config, **kw) -> OpenAIRealtimeBackend:
    return OpenAIRealtimeBackend(
        model or "gpt-realtime-2.1",
        api_key=config.api_key("openai"),
        base_url=config.base_url("openai") or "https://api.openai.com/v1",
        **kw,
    )
