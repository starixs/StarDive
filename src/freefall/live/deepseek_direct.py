"""DeepSeek Flash live voice backend for the open-source build (#339).

DeepSeek has no realtime voice session, so this backend simulates one from
the pieces the repo already has: buffer mic audio until a pause, transcribe
the utterance with DeepSeek ASR (``/v1/tools/asr``, 120 s per request), then
ask ``deepseek-flash`` over chat completions with the newest screen frame
and the live tools. Model tool calls become ``LiveEvent``s exactly like the
realtime backends, so ``LiveAgent`` and its safety gate are unchanged.

Select it with ``live_provider = "deepseek-direct:deepseek-flash"`` (or the
matching CLI flag). It needs ``DEEPSEEK_API_KEY``; audio and frames go to
DeepSeek only when the user picks this provider. httpx direct, no vendor
SDK, per CONTRIBUTING. ``transport`` is injectable so tests run offline
against ``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio
import json
from typing import AsyncIterator, Sequence

import httpx

from ..audio.stt import pcm_seconds, pcm_to_wav
from ..types import Frame, ToolSpec
from .agent import voiced
from .base import LiveEvent, MissingLiveKey, Usage

MAX_AUDIO_SECONDS = 120.0  # DeepSeek ASR per-request cap


class DeepSeekDirectBackend:
    max_fps = 1.0
    audio_rate = 16_000
    prefers_crops = False

    def __init__(
        self,
        model: str = "deepseek-flash",
        *,
        api_key: str | None,
        base_url: str = "https://api.deepseek.com",
        transport: httpx.AsyncBaseTransport | None = None,
        silence_ms: int = 700,
        timeout_s: float = 60.0,
        **_kw,
    ):
        if not api_key:
            raise MissingLiveKey("DeepSeek", "DEEPSEEK_API_KEY")
        self.model = model or "deepseek-flash"
        self.name = f"deepseek-direct:{self.model}"
        self._key = api_key
        self.base_url = base_url.rstrip("/")
        self._transport = transport
        self.silence_s = max(0.05, silence_ms / 1000)
        self.timeout_s = timeout_s
        self.q: asyncio.Queue[LiveEvent] = asyncio.Queue()
        self.frames_sent = 0
        self._system = ""
        self._tools: list[ToolSpec] = []
        self._frame: Frame | None = None
        self._history: list[dict] = []
        self._buf = bytearray()
        self._rate = self.audio_rate
        self._speaking = False
        self._quiet_s = 0.0
        self._task: asyncio.Task | None = None
        self._current: asyncio.Task | None = None
        self._current_kind = ""
        self._generation = 0
        # Queue items are (kind, generation, coro). Kinds: "user" chat
        # generation (barge-in cancellable), "voice" ASR (protected: speech
        # must not be dropped), "tool" continuation (serialized, protected).
        self._queue: asyncio.Queue = asyncio.Queue()
        self._pending_tool_calls: set[str] = set()
        self._closed = False

    # ------------------------------------------------------------ lifecycle
    async def connect(self, system: str, tools: Sequence[ToolSpec]) -> None:
        self._system = system
        self._tools = list(tools)

    async def close(self) -> None:
        self._closed = True
        while not self._queue.empty():
            self._queue.get_nowait()[2].close()
        if self._current and not self._current.done():
            self._current.cancel()
        if self._task and not self._task.done():
            self._task.cancel()
        await self.q.put(LiveEvent("closed"))

    async def events(self) -> AsyncIterator[LiveEvent]:
        while True:
            ev = await self.q.get()
            yield ev
            if ev.kind == "closed":
                return

    # --------------------------------------------------------------- inputs
    async def send_frame(self, frame: Frame, note: str = "") -> bool:
        self._frame = frame
        self.frames_sent += 1
        return True

    async def send_audio(self, pcm: bytes, rate: int) -> None:
        if self._closed or not pcm:
            return
        self._rate = rate
        if voiced(pcm):
            if not self._speaking:
                self._speaking = True
                await self.q.put(LiveEvent("activity", active=True))
            self._quiet_s = 0.0
            self._buf += pcm
        elif self._speaking:
            self._buf += pcm
            self._quiet_s += len(pcm) / 2 / rate
            if self._quiet_s < self.silence_s:
                return
            await self._flush_utterance()
            return
        else:
            return
        if pcm_seconds(bytes(self._buf), self._rate) > MAX_AUDIO_SECONDS:
            self._buf.clear()
            self._speaking = False
            await self.q.put(LiveEvent("activity", active=False))
            await self.q.put(
                LiveEvent(
                    "error",
                    text=(
                        f"DeepSeek speech-to-text takes at most {MAX_AUDIO_SECONDS:.0f} s "
                        "at a time; this utterance was longer, so nothing was sent"
                    ),
                )
            )

    async def _flush_utterance(self) -> None:
        pcm, rate = bytes(self._buf), self._rate
        self._buf.clear()
        self._speaking = False
        self._quiet_s = 0.0
        await self.q.put(LiveEvent("activity", active=False))
        # The utterance itself is the barge-in: stale reply generation is
        # superseded now, but the ASR turn is protected until the
        # transcript lands, so speech is never dropped.
        self._barge_in()
        self._spawn("voice", self._voice_turn(pcm, rate))

    async def send_text(self, text: str) -> None:
        if text.strip():
            self._barge_in()
            self._spawn("user", self._chat_turn(text.strip()))

    async def send_tool_result(self, call_id: str, name: str, result: dict) -> None:
        self._history.append(
            {"role": "tool", "tool_call_id": call_id, "content": json.dumps(result, ensure_ascii=False)}
        )
        self._pending_tool_calls.discard(call_id)
        # Parallel tool_calls: the API rejects a continuation until every
        # tool result is in history, so wait for the full set.
        if not self._pending_tool_calls:
            self._spawn("tool", self._chat_turn(None))

    def _barge_in(self) -> None:
        # New user input supersedes queued and in-flight reply generation.
        # ASR ("voice") and tool-result continuation ("tool") are not
        # cancelled: speech must not be dropped, and tool history must be
        # continued in order. Their turns stay serialized in the queue.
        self._generation += 1
        kept = []
        while not self._queue.empty():
            kind, generation, coro = self._queue.get_nowait()
            if kind == "user":
                coro.close()  # stale queued reply: never generated
            else:
                kept.append((kind, generation, coro))
        for item in kept:
            self._queue.put_nowait(item)
        if self._current_kind == "user" and self._current and not self._current.done():
            self._current.cancel()

    def _spawn(self, kind: str, coro) -> None:
        self._queue.put_nowait((kind, self._generation, coro))
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._worker())

    async def _worker(self) -> None:
        while not self._queue.empty():
            kind, generation, coro = self._queue.get_nowait()
            if kind == "user" and generation < self._generation:
                coro.close()
                continue
            self._current_kind = kind
            self._current = asyncio.get_running_loop().create_task(coro)
            try:
                await self._current
            except asyncio.CancelledError:
                if self._closed:
                    raise
                # Barge-in cancelled a stale reply generation; the new
                # user turn is already queued behind it. Keep working.
            finally:
                self._current = None
                self._current_kind = ""

    # ---------------------------------------------------------------- turns
    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=self._transport, timeout=httpx.Timeout(self.timeout_s), trust_env=False
        )

    async def _voice_turn(self, pcm: bytes, rate: int) -> None:
        try:
            async with self._client() as client:
                resp = await client.post(
                    f"{self.base_url.removesuffix('/v1')}/v1/tools/asr",
                    headers={"authorization": f"Bearer {self._key}"},
                    files={"file": ("audio.wav", pcm_to_wav(pcm, rate), "audio/wav")},
                )
            if resp.status_code >= 400:
                await self.q.put(LiveEvent("error", text=f"DeepSeek ASR HTTP {resp.status_code}"))
                return
            transcript = (resp.json().get("text") or "").strip()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # network / malformed reply: say so, keep listening
            await self.q.put(LiveEvent("error", text=f"DeepSeek ASR failed: {type(exc).__name__}"))
            return
        if not transcript:
            await self.q.put(LiveEvent("error", text="DeepSeek ASR returned an empty transcript"))
            return
        await self.q.put(LiveEvent("transcript_in", text=transcript, final=True))
        # Enqueue as a normal user turn at the current generation: it was
        # already the barge-in at flush time, and input that arrived while
        # ASR ran stays ahead of it instead of being superseded by speech
        # that started earlier. The transcript itself is never dropped.
        self._spawn("user", self._chat_turn(transcript))

    async def _chat_turn(self, user_text: str | None) -> None:
        history_before = len(self._history)
        if user_text is not None:
            content: list[dict] = [{"type": "text", "text": user_text}]
            if self._frame is not None:
                content.append({"type": "image_url", "image_url": {"url": self._frame.data_url()}})
            self._history.append({"role": "user", "content": content})
        payload: dict = {
            "model": self.model,
            "messages": [{"role": "system", "content": self._system}, *self._history],
            "temperature": 0.0,
            "thinking": {"type": "disabled"},
        }
        if self._tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {"name": t.name, "description": t.description, "parameters": t.parameters},
                }
                for t in self._tools
            ]
        try:
            async with self._client() as client:
                resp = await client.post(
                    f"{self.base_url}/chat/completions",
                    headers={"authorization": f"Bearer {self._key}"},
                    json=payload,
                )
            if resp.status_code >= 400:
                # Roll back this turn's user message so a failed request
                # does not pollute history for every later turn.
                del self._history[history_before:]
                detail = ""
                try:
                    detail = str((resp.json().get("error") or {}).get("message") or "")[:200]
                except Exception:
                    detail = ""
                hint = "; check the key and model" if resp.status_code in (401, 403, 404) else ""
                await self.q.put(
                    LiveEvent(
                        "error",
                        text=f"DeepSeek chat HTTP {resp.status_code}{': ' + detail if detail else ''}{hint}",
                    )
                )
                return
            data = resp.json()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            del self._history[history_before:]
            await self.q.put(LiveEvent("error", text=f"DeepSeek chat failed: {type(exc).__name__}"))
            return

        message = ((data.get("choices") or [{}])[0].get("message") or {})
        self._history.append(
            {
                "role": "assistant",
                "content": message.get("content") or "",
                **({"tool_calls": message["tool_calls"]} if message.get("tool_calls") else {}),
            }
        )
        if message.get("content"):
            await self.q.put(LiveEvent("transcript_out", text=message["content"], final=True))
        self._pending_tool_calls = {
            call.get("id") or "" for call in message.get("tool_calls") or []
        }
        for call in message.get("tool_calls") or []:
            fn = call.get("function") or {}
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except (TypeError, ValueError):
                args = {}
            await self.q.put(
                LiveEvent("tool_call", call_id=call.get("id") or "", name=fn.get("name") or "", args=args)
            )
        usage = data.get("usage") or {}
        await self.q.put(
            LiveEvent(
                "usage",
                usage=Usage(
                    in_text=int(usage.get("prompt_tokens") or 0),
                    out_text=int(usage.get("completion_tokens") or 0),
                ),
            )
        )
        await self.q.put(LiveEvent("turn_complete"))


def create(model: str, config, **kw) -> DeepSeekDirectBackend:
    # Session.live_start already passes silence_ms; only fill the config
    # default when the caller did not, and expand parameters once.
    kw.setdefault("silence_ms", getattr(config, "live_silence_ms", 700))
    return DeepSeekDirectBackend(
        model or "deepseek-flash",
        api_key=config.api_key("deepseek"),
        base_url=config.base_url("deepseek") or "https://api.deepseek.com",
        **kw,
    )
