"""Chat Completions must end explicitly before the runtime flushes a partial DSL line."""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

from .base import TurnTelemetry


def _valid_choice(choice: Any, stopped: bool) -> bool:
    if not isinstance(choice, dict):
        return False
    index = choice.get("index", 0)
    if type(index) is not int or index != 0:
        return False
    delta = choice.get("delta")
    if delta is None:
        return True
    if not isinstance(delta, dict):
        return False
    content = delta.get("content")
    return content is None or (isinstance(content, str) and (not stopped or not content))


async def chat_events(
    lines: AsyncIterator[str], tel: TurnTelemetry, cancel_event: asyncio.Event | None
) -> AsyncIterator[dict[str, Any]]:
    stopped = False
    async for line in lines:
        if cancel_event is not None and cancel_event.is_set():
            tel.cancelled = True
            return
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data:
            continue
        if data == "[DONE]":
            return
        try:
            event = json.loads(data)
        except json.JSONDecodeError:
            tel.error = "chat_invalid_event"
            return
        if not isinstance(event, dict):
            tel.error = "chat_invalid_event"
            return
        if event.get("error") or event.get("type") == "error":
            tel.error = "chat_stream_error"
            return
        # Each adapter requests one candidate. A usage-only footer is legal
        # after stop, but no more text may extend the runtime's buffered line.
        choices = event.get("choices")
        if choices is None:
            choices = []
        if not isinstance(choices, list) or len(choices) > 1:
            tel.error = "chat_invalid_event"
            return
        if choices:
            choice = choices[0]
            if not _valid_choice(choice, stopped):
                tel.error = "chat_invalid_event"
                return
            reason = choice.get("finish_reason")
            if reason not in (None, "stop"):
                tel.error = "chat_incomplete"
                return
            stopped = stopped or reason == "stop"
        yield event
    tel.error = "chat_missing_done"
