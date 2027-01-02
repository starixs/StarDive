"""Unified multi-vendor native Tool-Calling streaming layer for StarDive's native slow brain.

Supports:
- OpenAI / Ark / Raixis Responses API (`/responses`), including StarAI closed-source routing
  headers (`X-StarDive-Task-Kind`, `X-StarDive-Complexity`, `X-StarDive-Task-Id`, `X-StarDive-Run-Id`)
  and Raixis OAuth token refresh.
- OpenAI-Compatible / DeepSeek / OpenRouter / Ollama Chat Completions (`/chat/completions`).
- Anthropic Messages API (`/messages`).
- `LegacyStreamToolClient` wrapper for 0-tool compatibility with existing text-stream providers/fakes.

Strictly leaves `Provider.stream() -> AsyncIterator[str]` untouched so fast-brain and deciders have
zero regression risk, and adds zero third-party SDK dependencies.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import os
import re
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

import httpx

from freefall import raixis_auth
from freefall.config import Config, split_spec
from freefall.providers._http import sse_json
from freefall.providers.ark import normalize_ark_reasoning_effort
from freefall.providers.base import Frame, Message, ProviderError, StreamTiming, ToolSpec
from freefall.providers.raixis import normalize_raixis_reasoning_effort

_SAFE_HEADER_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,64}$")
_ANTHROPIC_API_VERSION = "2023-06-01"

_RESPONSES_VENDORS = frozenset({"raixis", "ark", "openai", "openai-responses"})
_ANTHROPIC_VENDORS = frozenset({"anthropic", "claude"})
_CHAT_VENDORS = frozenset(
    {"deepseek", "openai-compatible", "openrouter", "ollama", "lmstudio", "vllm", "bailian", "vercel"}
)


def _sanitize_header_token(raw: str) -> str:
    cleaned = (raw or "").strip()
    if not cleaned or not _SAFE_HEADER_TOKEN_RE.fullmatch(cleaned):
        return ""
    return cleaned


def _parse_json_object(raw_json: str) -> tuple[dict[str, Any], str]:
    text = (raw_json or "").strip()
    if not text:
        return {}, ""
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        return {}, f"invalid_json_arguments: {exc.msg}"
    if not isinstance(parsed, dict):
        return {}, "arguments_must_be_json_object"
    return parsed, ""


@dataclass(frozen=True)
class ToolCall:
    """Normalized model tool invocation."""

    call_id: str
    name: str
    arguments_json: str = "{}"
    arguments: dict[str, Any] = field(default_factory=dict)
    parse_error: str = ""

    def __post_init__(self) -> None:
        if not self.arguments and not self.parse_error and self.arguments_json and self.arguments_json.strip() not in ("", "{}"):
            parsed, err = _parse_json_object(self.arguments_json)
            object.__setattr__(self, "arguments", parsed)
            if err:
                object.__setattr__(self, "parse_error", err)


@dataclass(frozen=True)
class AgentMessage:
    """Provider-agnostic multi-turn conversation message supporting tool calls and images."""

    role: Literal["system", "user", "assistant", "tool"]
    content: str = ""
    images: tuple[Frame, ...] = ()
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str = ""
    tool_name: str = ""


@dataclass(frozen=True)
class TaskRoutingHint:
    """Sanitized routing metadata forwarded to StarAI's gateway for sticky per-task model selection."""

    task_kind: str = "deliverable"
    complexity: Literal["normal", "hard"] = "normal"
    task_id: str = ""
    run_id: str = ""

    def to_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        kind = _sanitize_header_token(self.task_kind)
        if kind:
            headers["X-StarDive-Task-Kind"] = kind
        comp = "hard" if self.complexity == "hard" else "normal"
        headers["X-StarDive-Complexity"] = comp
        tid = _sanitize_header_token(self.task_id)
        if tid:
            headers["X-StarDive-Task-Id"] = tid
        rid = _sanitize_header_token(self.run_id)
        if rid:
            headers["X-StarDive-Run-Id"] = rid
        return headers


@dataclass(frozen=True)
class TextDelta:
    text: str


@dataclass(frozen=True)
class ReasoningDelta:
    text: str


@dataclass(frozen=True)
class ToolCallReady:
    call: ToolCall


@dataclass(frozen=True)
class TurnUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0


@dataclass(frozen=True)
class TurnDone:
    finish_reason: str = "stop"
    usage: TurnUsage = field(default_factory=TurnUsage)


TurnEvent = TextDelta | ReasoningDelta | ToolCallReady | TurnDone
SseStreamFn = Callable[..., AsyncIterator[dict[str, Any]]]


class ToolModelClient(Protocol):
    """Unified multi-vendor streaming client supporting native tool calls."""

    model_name: str
    supports_images: bool
    supports_tools: bool

    def stream_turn(
        self,
        messages: Sequence[AgentMessage],
        *,
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 4096,
        reasoning_effort: str | None = None,
        routing_hint: TaskRoutingHint | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> AsyncIterator[TurnEvent]: ...


def _frame_to_data_url(frame: Frame) -> str:
    if hasattr(frame, "data_url") and callable(frame.data_url):
        return str(frame.data_url())
    encoded = base64.b64encode(frame.jpeg).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}"


def _endpoint_url(base_url: str, suffix: str) -> str:
    parts = urlsplit(base_url.rstrip("/"))
    path = parts.path.rstrip("/")
    if not path.endswith(suffix):
        path += suffix
    return parts._replace(path=path).geturl()


def _to_responses_input(messages: Sequence[AgentMessage]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for msg in messages:
        if msg.role in ("system", "user"):
            if msg.images:
                parts: list[dict[str, Any]] = []
                if msg.content:
                    parts.append({"type": "input_text", "text": msg.content})
                for frame in msg.images:
                    parts.append({"type": "input_image", "image_url": _frame_to_data_url(frame)})
                items.append({"role": msg.role, "content": parts})
            else:
                items.append({"role": msg.role, "content": msg.content})
        elif msg.role == "assistant":
            if msg.content:
                items.append({"role": "assistant", "content": msg.content})
            for call in msg.tool_calls:
                items.append(
                    {
                        "type": "function_call",
                        "call_id": call.call_id,
                        "name": call.name,
                        "arguments": call.arguments_json or json.dumps(call.arguments, ensure_ascii=False),
                    }
                )
        elif msg.role == "tool":
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": msg.tool_call_id,
                    "output": msg.content,
                }
            )
    return items


def _to_responses_tools(tools: Sequence[ToolSpec]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "name": t.name,
            "description": t.description,
            "parameters": t.parameters,
        }
        for t in tools
    ]


class ResponsesToolClient:
    """Streaming ToolModelClient for Raixis, Ark, and OpenAI Responses API (`/responses`)."""

    supports_images = True
    supports_tools = True

    def __init__(
        self,
        *,
        vendor: str,
        model: str,
        config: Config,
        api_key: str | None = None,
        base_url: str | None = None,
        sse_fn: SseStreamFn | None = None,
        token_loader: Callable[[], str | None] | None = None,
    ) -> None:
        self.vendor = vendor
        self.model = model
        self.model_name = f"{vendor}:{model}"
        self.config = config
        self._api_key = api_key
        raw_base = base_url if base_url is not None else config.base_url(vendor)
        if vendor == "raixis":
            raw_base = raixis_auth.validate_base_url(raw_base, label="Raixis base URL")
        self.base_url = raw_base.rstrip("/")
        self._sse_fn: SseStreamFn = sse_fn or sse_json
        self._token_loader = token_loader
        self._session_id = f"sd-sb-{uuid.uuid4().hex[:16]}"
        self.timing = StreamTiming()

    def _resolve_bearer(self) -> tuple[str, bool]:
        if self.vendor == "raixis":
            if self._token_loader is not None:
                tok = (self._token_loader() or "").strip()
                if not tok:
                    raise ProviderError("尚未登录锐识账号，请先执行 stardive login 登录。", status=401, vendor="raixis")
                return tok, False
            env_tok = (os.environ.get("RAIXIS_ACCESS_TOKEN") or "").strip()
            if env_tok:
                return env_tok, False
            try:
                tok = raixis_auth.get_access_token()
            except raixis_auth.RaixisAuthError as exc:
                raise ProviderError("锐识登录已失效，请重新登录（stardive login）。", status=401, vendor="raixis") from exc
            if not tok or not str(tok).strip():
                raise ProviderError("尚未登录锐识账号，请先执行 stardive login 登录。", status=401, vendor="raixis")
            return str(tok).strip(), True
        key = self._api_key or self.config.api_key(self.vendor)
        if not key:
            raise ProviderError(f"missing API key for {self.vendor}", status=401, vendor=self.vendor)
        return key, False

    def build_payload(
        self,
        messages: Sequence[AgentMessage],
        *,
        tools: Sequence[ToolSpec],
        max_tokens: int,
        reasoning_effort: str | None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "input": _to_responses_input(messages),
            "stream": True,
            "store": False,
            "max_output_tokens": max(128, int(max_tokens)),
        }
        if tools:
            payload["tools"] = _to_responses_tools(tools)
        if self.vendor == "raixis":
            effort = normalize_raixis_reasoning_effort(self.model_name, self.model, reasoning_effort)
            payload["reasoning"] = {"effort": effort}
        elif self.vendor == "ark":
            effort = normalize_ark_reasoning_effort(reasoning_effort)
            payload["reasoning"] = {"effort": effort}
        elif reasoning_effort:
            payload["reasoning"] = {"effort": reasoning_effort}
        return payload

    def build_headers(self, token: str, routing_hint: TaskRoutingHint | None) -> dict[str, str]:
        headers: dict[str, str] = {
            "authorization": f"Bearer {token}",
            "content-type": "application/json",
        }
        if self.vendor == "raixis":
            headers["x-session-id"] = self._session_id
            if routing_hint is not None:
                headers.update(routing_hint.to_headers())
        return headers

    async def stream_turn(
        self,
        messages: Sequence[AgentMessage],
        *,
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 4096,
        reasoning_effort: str | None = None,
        routing_hint: TaskRoutingHint | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> AsyncIterator[TurnEvent]:
        token, can_refresh = self._resolve_bearer()
        url = _endpoint_url(self.base_url, "/responses")
        payload = self.build_payload(
            messages,
            tools=tools,
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort,
        )

        for attempt in range(2):
            headers = self.build_headers(token, routing_hint)
            self.timing = StreamTiming()
            pending_calls: dict[str, dict[str, str]] = {}
            emitted_ids: set[str] = set()
            had_tool_calls = False
            usage = TurnUsage()
            finish_reason = "stop"
            stream_kwargs: dict[str, Any] = {
                "headers": headers,
                "payload": payload,
                "timing": self.timing,
                "base_url": self.base_url,
                "model_spec": self.model_name,
            }
            if self.vendor == "raixis":
                stream_kwargs["follow_redirects"] = False

            try:
                async for ev in self._sse_fn(url, **stream_kwargs):
                    if cancel_event is not None and cancel_event.is_set():
                        yield TurnDone(finish_reason="cancelled", usage=usage)
                        return
                    if not isinstance(ev, dict):
                        continue
                    kind = str(ev.get("type") or "")
                    if kind == "response.output_text.delta":
                        delta = ev.get("delta")
                        if isinstance(delta, str) and delta:
                            yield TextDelta(delta)
                    elif kind in ("response.reasoning_summary_text.delta", "response.reasoning.delta"):
                        delta = ev.get("delta")
                        if isinstance(delta, str) and delta:
                            yield ReasoningDelta(delta)
                    elif kind == "response.output_item.added":
                        item = ev.get("item")
                        if isinstance(item, dict) and item.get("type") == "function_call":
                            item_key = str(item.get("id") or item.get("call_id") or ev.get("output_index") or "")
                            pending_calls[item_key] = {
                                "call_id": str(item.get("call_id") or item.get("id") or f"call-{uuid.uuid4().hex[:8]}"),
                                "name": str(item.get("name") or ""),
                                "arguments": str(item.get("arguments") or ""),
                            }
                    elif kind == "response.function_call_arguments.delta":
                        item_key = str(ev.get("item_id") or ev.get("call_id") or ev.get("output_index") or "")
                        slot = pending_calls.setdefault(
                            item_key,
                            {"call_id": str(ev.get("call_id") or item_key or f"call-{uuid.uuid4().hex[:8]}"), "name": "", "arguments": ""},
                        )
                        delta = ev.get("delta")
                        if isinstance(delta, str):
                            slot["arguments"] += delta
                    elif kind == "response.output_item.done":
                        item = ev.get("item")
                        if isinstance(item, dict) and item.get("type") == "function_call":
                            item_key = str(item.get("id") or item.get("call_id") or ev.get("output_index") or "")
                            slot = pending_calls.pop(item_key, {})
                            call_id = str(item.get("call_id") or slot.get("call_id") or item.get("id") or f"call-{uuid.uuid4().hex[:8]}")
                            if call_id in emitted_ids:
                                continue
                            name = str(item.get("name") or slot.get("name") or "")
                            raw_args = item.get("arguments")
                            args_json = str(raw_args) if isinstance(raw_args, str) and raw_args else str(slot.get("arguments") or "{}")
                            parsed, err = _parse_json_object(args_json)
                            emitted_ids.add(call_id)
                            had_tool_calls = True
                            yield ToolCallReady(
                                ToolCall(
                                    call_id=call_id,
                                    name=name,
                                    arguments_json=args_json,
                                    arguments=parsed,
                                    parse_error=err,
                                )
                            )
                    elif kind == "response.completed":
                        resp_obj = ev.get("response") or {}
                        if isinstance(resp_obj, dict):
                            u = resp_obj.get("usage") or {}
                            if isinstance(u, dict):
                                cached = 0
                                details = u.get("input_tokens_details")
                                if isinstance(details, dict):
                                    cached = int(details.get("cached_tokens") or 0)
                                usage = TurnUsage(
                                    input_tokens=int(u.get("input_tokens") or 0),
                                    output_tokens=int(u.get("output_tokens") or 0),
                                    cached_tokens=cached,
                                )
                            if str(resp_obj.get("status") or "") == "incomplete":
                                finish_reason = "length"
                    elif kind in ("error", "response.failed"):
                        err_obj = ev.get("error") or (ev.get("response") or {}).get("error") or {}
                        msg = str(err_obj.get("message") or "model stream failed") if isinstance(err_obj, dict) else "model stream failed"
                        raise ProviderError(msg, vendor=self.vendor)

                # Flush any calls added without a trailing output_item.done
                for slot in pending_calls.values():
                    call_id = slot["call_id"]
                    if call_id in emitted_ids or not slot.get("name"):
                        continue
                    parsed, err = _parse_json_object(slot.get("arguments") or "{}")
                    emitted_ids.add(call_id)
                    had_tool_calls = True
                    yield ToolCallReady(
                        ToolCall(
                            call_id=call_id,
                            name=slot["name"],
                            arguments_json=slot.get("arguments") or "{}",
                            arguments=parsed,
                            parse_error=err,
                        )
                    )

                yield TurnDone(finish_reason="tool_calls" if had_tool_calls else finish_reason, usage=usage)
                return
            except ProviderError as exc:
                if (
                    self.vendor == "raixis"
                    and attempt == 0
                    and can_refresh
                    and exc.status == 401
                ):
                    try:
                        refreshed = await asyncio.to_thread(raixis_auth.refresh_tokens)
                        token = str(refreshed.get("access_token") or "").strip() if isinstance(refreshed, dict) else ""
                    except Exception:
                        token = ""
                    if token:
                        continue
                raise


def _to_chat_messages(messages: Sequence[AgentMessage]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for msg in messages:
        if msg.role in ("system", "user"):
            if msg.images:
                parts: list[dict[str, Any]] = []
                if msg.content:
                    parts.append({"type": "text", "text": msg.content})
                for frame in msg.images:
                    parts.append({"type": "image_url", "image_url": {"url": _frame_to_data_url(frame)}})
                out.append({"role": msg.role, "content": parts})
            else:
                out.append({"role": msg.role, "content": msg.content})
        elif msg.role == "assistant":
            item: dict[str, Any] = {"role": "assistant", "content": msg.content or None}
            if msg.tool_calls:
                item["tool_calls"] = [
                    {
                        "id": c.call_id,
                        "type": "function",
                        "function": {
                            "name": c.name,
                            "arguments": c.arguments_json or json.dumps(c.arguments, ensure_ascii=False),
                        },
                    }
                    for c in msg.tool_calls
                ]
            out.append(item)
        elif msg.role == "tool":
            item = {"role": "tool", "tool_call_id": msg.tool_call_id, "content": msg.content}
            if msg.tool_name:
                item["name"] = msg.tool_name
            out.append(item)
    return out


class ChatCompletionsToolClient:
    """Streaming ToolModelClient for DeepSeek, OpenAI-Compatible, OpenRouter, and Ollama."""

    supports_images = True
    supports_tools = True

    def __init__(
        self,
        *,
        vendor: str,
        model: str,
        config: Config,
        api_key: str | None = None,
        base_url: str | None = None,
        sse_fn: SseStreamFn | None = None,
    ) -> None:
        self.vendor = vendor
        self.model = model
        self.model_name = f"{vendor}:{model}"
        self.config = config
        self._api_key = api_key if api_key is not None else config.api_key(vendor)
        self.base_url = (base_url if base_url is not None else config.base_url(vendor)).rstrip("/")
        self._sse_fn: SseStreamFn = sse_fn or sse_json
        self.timing = StreamTiming()

    def build_payload(
        self,
        messages: Sequence[AgentMessage],
        *,
        tools: Sequence[ToolSpec],
        max_tokens: int,
        reasoning_effort: str | None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": _to_chat_messages(messages),
            "stream": True,
            "max_tokens": max(128, int(max_tokens)),
            "stream_options": {"include_usage": True},
        }
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.parameters,
                    },
                }
                for t in tools
            ]
        if self.vendor == "deepseek":
            if (reasoning_effort or "").strip().lower() == "none":
                payload["thinking"] = {"type": "disabled"}
        elif reasoning_effort and self.vendor not in ("openrouter", "vercel"):
            payload["reasoning_effort"] = reasoning_effort
        return payload

    async def stream_turn(
        self,
        messages: Sequence[AgentMessage],
        *,
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 4096,
        reasoning_effort: str | None = None,
        routing_hint: TaskRoutingHint | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> AsyncIterator[TurnEvent]:
        _ = routing_hint
        if not self.base_url:
            raise ProviderError(f"no base URL for {self.vendor}", vendor=self.vendor)
        if self.vendor == "deepseek" and not self._api_key:
            raise ProviderError("no DeepSeek API key (set DEEPSEEK_API_KEY)", status=401, vendor="deepseek")

        headers = {"content-type": "application/json"}
        if self._api_key:
            headers["authorization"] = f"Bearer {self._api_key}"

        url = _endpoint_url(self.base_url, "/chat/completions")
        payload = self.build_payload(
            messages,
            tools=tools,
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort,
        )
        self.timing = StreamTiming()
        slots: dict[int, dict[str, str]] = {}
        usage = TurnUsage()
        finish_reason = "stop"

        async for ev in self._sse_fn(
            url,
            headers=headers,
            payload=payload,
            timing=self.timing,
            base_url=self.base_url,
            model_spec=self.model_name,
        ):
            if cancel_event is not None and cancel_event.is_set():
                yield TurnDone(finish_reason="cancelled", usage=usage)
                return
            if not isinstance(ev, dict):
                continue
            if isinstance(ev.get("usage"), dict):
                u = ev["usage"]
                details = u.get("prompt_tokens_details")
                cached = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
                usage = TurnUsage(
                    input_tokens=int(u.get("prompt_tokens") or 0),
                    output_tokens=int(u.get("completion_tokens") or 0),
                    cached_tokens=cached,
                )
            choices = ev.get("choices")
            if not isinstance(choices, list) or not choices:
                continue
            choice = choices[0]
            if not isinstance(choice, dict):
                continue
            if choice.get("finish_reason"):
                finish_reason = str(choice["finish_reason"])
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                continue
            content = delta.get("content")
            if isinstance(content, str) and content:
                yield TextDelta(content)
            rc = delta.get("reasoning_content")
            if isinstance(rc, str) and rc:
                yield ReasoningDelta(rc)
            raw_tcs = delta.get("tool_calls")
            if isinstance(raw_tcs, list):
                for tc in raw_tcs:
                    if not isinstance(tc, dict):
                        continue
                    idx = int(tc.get("index", 0))
                    slot = slots.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    if tc.get("id"):
                        slot["id"] = str(tc["id"])
                    fn = tc.get("function")
                    if isinstance(fn, dict):
                        if fn.get("name"):
                            slot["name"] += str(fn["name"])
                        if fn.get("arguments"):
                            slot["arguments"] += str(fn["arguments"])

        emitted = 0
        for idx in sorted(slots):
            slot = slots[idx]
            if not slot["name"]:
                continue
            call_id = slot["id"] or f"call-{idx}-{uuid.uuid4().hex[:6]}"
            raw_args = slot["arguments"] or "{}"
            parsed, err = _parse_json_object(raw_args)
            emitted += 1
            yield ToolCallReady(
                ToolCall(
                    call_id=call_id,
                    name=slot["name"],
                    arguments_json=raw_args,
                    arguments=parsed,
                    parse_error=err,
                )
            )

        yield TurnDone(finish_reason="tool_calls" if emitted > 0 else finish_reason, usage=usage)


def _to_anthropic_payload(
    model: str,
    messages: Sequence[AgentMessage],
    tools: Sequence[ToolSpec],
    max_tokens: int,
) -> dict[str, Any]:
    system_parts: list[str] = []
    convo: list[dict[str, Any]] = []
    for msg in messages:
        if msg.role == "system":
            if msg.content:
                system_parts.append(msg.content)
        elif msg.role == "user":
            blocks: list[dict[str, Any]] = []
            for frame in msg.images:
                blocks.append(
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/jpeg",
                            "data": base64.b64encode(frame.jpeg).decode("ascii"),
                        },
                    }
                )
            if msg.content:
                blocks.append({"type": "text", "text": msg.content})
            convo.append({"role": "user", "content": blocks or [{"type": "text", "text": ""}]})
        elif msg.role == "assistant":
            blocks = []
            if msg.content:
                blocks.append({"type": "text", "text": msg.content})
            for call in msg.tool_calls:
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": call.call_id,
                        "name": call.name,
                        "input": call.arguments,
                    }
                )
            convo.append({"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]})
        elif msg.role == "tool":
            block = {
                "type": "tool_result",
                "tool_use_id": msg.tool_call_id,
                "content": msg.content,
            }
            if convo and convo[-1]["role"] == "user" and isinstance(convo[-1]["content"], list):
                convo[-1]["content"].append(block)
            else:
                convo.append({"role": "user", "content": [block]})
    payload: dict[str, Any] = {
        "model": model,
        "max_tokens": max(128, int(max_tokens)),
        "messages": convo,
        "stream": True,
    }
    if system_parts:
        payload["system"] = "\n\n".join(system_parts)
    if tools:
        payload["tools"] = [
            {
                "name": t.name,
                "description": t.description,
                "input_schema": t.parameters,
            }
            for t in tools
        ]
    return payload


class AnthropicToolClient:
    """Streaming ToolModelClient for Anthropic Messages API (`/messages`)."""

    supports_images = True
    supports_tools = True

    def __init__(
        self,
        *,
        model: str,
        config: Config,
        api_key: str | None = None,
        base_url: str | None = None,
        sse_fn: SseStreamFn | None = None,
    ) -> None:
        self.vendor = "anthropic"
        self.model = model
        self.model_name = f"anthropic:{model}"
        self.config = config
        self._api_key = api_key if api_key is not None else config.api_key("anthropic")
        self.base_url = (base_url if base_url is not None else config.base_url("anthropic")).rstrip("/")
        self._sse_fn: SseStreamFn = sse_fn or sse_json
        self.timing = StreamTiming()

    async def stream_turn(
        self,
        messages: Sequence[AgentMessage],
        *,
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 4096,
        reasoning_effort: str | None = None,
        routing_hint: TaskRoutingHint | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> AsyncIterator[TurnEvent]:
        _ = (reasoning_effort, routing_hint)
        if not self._api_key:
            raise ProviderError("no Anthropic API key (set ANTHROPIC_API_KEY)", status=401, vendor="anthropic")
        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": _ANTHROPIC_API_VERSION,
            "content-type": "application/json",
        }
        payload = _to_anthropic_payload(self.model, messages, tools, max_tokens)
        url = _endpoint_url(self.base_url, "/messages")
        self.timing = StreamTiming()

        active_blocks: dict[int, dict[str, Any]] = {}
        had_tool_calls = False
        in_tok = 0
        out_tok = 0
        cached_tok = 0
        finish_reason = "stop"

        async for ev in self._sse_fn(
            url,
            headers=headers,
            payload=payload,
            timing=self.timing,
            base_url=self.base_url,
            model_spec=self.model_name,
        ):
            if cancel_event is not None and cancel_event.is_set():
                yield TurnDone(finish_reason="cancelled", usage=TurnUsage(in_tok, out_tok, cached_tok))
                return
            if not isinstance(ev, dict):
                continue
            kind = str(ev.get("type") or "")
            if kind == "message_start":
                u = (ev.get("message") or {}).get("usage") or {}
                if isinstance(u, dict):
                    in_tok = int(u.get("input_tokens") or 0)
                    cached_tok = int(u.get("cache_read_input_tokens") or 0)
            elif kind == "content_block_start":
                idx = int(ev.get("index", 0))
                blk = ev.get("content_block") or {}
                if isinstance(blk, dict) and blk.get("type") == "tool_use":
                    active_blocks[idx] = {
                        "id": str(blk.get("id") or f"toolu-{uuid.uuid4().hex[:8]}"),
                        "name": str(blk.get("name") or ""),
                        "input_json": "",
                        "initial_input": blk.get("input") if isinstance(blk.get("input"), dict) else {},
                    }
            elif kind == "content_block_delta":
                idx = int(ev.get("index", 0))
                delta = ev.get("delta") or {}
                if not isinstance(delta, dict):
                    continue
                dtype = str(delta.get("type") or "")
                if dtype == "text_delta" and isinstance(delta.get("text"), str):
                    yield TextDelta(delta["text"])
                elif dtype == "thinking_delta" and isinstance(delta.get("thinking"), str):
                    yield ReasoningDelta(delta["thinking"])
                elif dtype == "input_json_delta" and isinstance(delta.get("partial_json"), str):
                    if idx in active_blocks:
                        active_blocks[idx]["input_json"] += delta["partial_json"]
            elif kind == "content_block_stop":
                idx = int(ev.get("index", 0))
                blk = active_blocks.pop(idx, None)
                if blk is not None and blk["name"]:
                    raw_json = blk["input_json"].strip()
                    if raw_json:
                        parsed, err = _parse_json_object(raw_json)
                    else:
                        parsed = dict(blk["initial_input"])
                        raw_json = json.dumps(parsed, ensure_ascii=False)
                        err = ""
                    had_tool_calls = True
                    yield ToolCallReady(
                        ToolCall(
                            call_id=blk["id"],
                            name=blk["name"],
                            arguments_json=raw_json,
                            arguments=parsed,
                            parse_error=err,
                        )
                    )
            elif kind == "message_delta":
                u = ev.get("usage") or {}
                if isinstance(u, dict) and u.get("output_tokens") is not None:
                    out_tok = int(u["output_tokens"])
                sr = (ev.get("delta") or {}).get("stop_reason")
                if sr == "max_tokens":
                    finish_reason = "length"
                elif sr == "tool_use":
                    finish_reason = "tool_calls"
            elif kind == "error":
                err_obj = ev.get("error") or {}
                msg = str(err_obj.get("message") or err_obj.get("type") or "anthropic error") if isinstance(err_obj, dict) else "anthropic error"
                raise ProviderError(msg, vendor="anthropic")
            elif kind == "message_stop":
                break

        yield TurnDone(
            finish_reason="tool_calls" if had_tool_calls else finish_reason,
            usage=TurnUsage(in_tok, out_tok, cached_tok),
        )


class LegacyStreamToolClient:
    """Adapts a legacy text-only `Provider` (only implementing `stream()`) for 0-tool slow-brain use."""

    supports_tools = False

    def __init__(self, provider: Any) -> None:
        self._provider = provider
        self.model_name = str(getattr(provider, "name", "legacy:stream"))
        self.supports_images = bool(getattr(provider, "supports_images", True))

    async def stream_turn(
        self,
        messages: Sequence[AgentMessage],
        *,
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 4096,
        reasoning_effort: str | None = None,
        routing_hint: TaskRoutingHint | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> AsyncIterator[TurnEvent]:
        _ = (tools, routing_hint)
        plain_msgs: list[Message] = []
        images: list[Frame] = []
        for m in messages:
            if m.role in ("system", "user", "assistant"):
                plain_msgs.append(Message(m.role, m.content))
                if m.images:
                    images.extend(m.images)
            elif m.role == "tool":
                plain_msgs.append(Message("user", f"[tool:{m.tool_name}] {m.content}"))

        kwargs: dict[str, Any] = {"images": tuple(images), "max_tokens": max(128, int(max_tokens))}
        try:
            sig = inspect.signature(self._provider.stream)
            if reasoning_effort and (
                "reasoning_effort" in sig.parameters
                or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            ):
                kwargs["reasoning_effort"] = reasoning_effort
        except (TypeError, ValueError):
            pass

        stream = self._provider.stream(plain_msgs, **kwargs)
        try:
            async for delta in stream:
                if cancel_event is not None and cancel_event.is_set():
                    yield TurnDone(finish_reason="cancelled")
                    return
                if isinstance(delta, str) and delta:
                    yield TextDelta(delta)
        finally:
            aclose = getattr(stream, "aclose", None)
            if callable(aclose):
                try:
                    await aclose()
                except Exception:
                    pass
        yield TurnDone(finish_reason="stop")


def resolve_slow_brain_spec(config: Config | None = None, *, spec_override: str = "") -> str:
    """Resolve effective slow-brain model spec with explicit override -> env -> config -> provider fallback."""
    cfg = config if config is not None else Config()
    candidates = (
        spec_override,
        os.environ.get("STARDIVE_SLOW_BRAIN_MODEL", ""),
        getattr(cfg, "slow_brain_provider", ""),
        getattr(cfg, "provider", ""),
    )
    for raw in candidates:
        if not isinstance(raw, str):
            continue
        spec = raw.strip()
        if not spec:
            continue
        vendor, model = split_spec(spec)
        if vendor in ("", "fake", "demo", "stub") or not model:
            continue
        if raixis_auth.is_official_build() and not raixis_auth.is_raixis_provider(spec):
            continue
        return spec
    return ""


def _has_credentials(vendor: str, cfg: Config) -> bool:
    if vendor == "raixis":
        if (os.environ.get("RAIXIS_ACCESS_TOKEN") or "").strip():
            return True
        return bool(raixis_auth.is_logged_in())
    if vendor in ("ollama", "lmstudio", "vllm"):
        return bool(cfg.base_url(vendor))
    if vendor == "openai-compatible":
        return bool(cfg.base_url(vendor))
    return bool(cfg.api_key(vendor))


def resolve_tool_model_client(
    config: Config | None = None,
    *,
    explicit_client: Any | None = None,
    spec_override: str = "",
    sse_fn: SseStreamFn | None = None,
) -> ToolModelClient | None:
    """Resolve a dual-edition ToolModelClient (Raixis-only on official builds; multi-vendor on OSS)."""
    if explicit_client is not None:
        if callable(getattr(explicit_client, "stream_turn", None)):
            return explicit_client
        if callable(getattr(explicit_client, "stream", None)):
            return LegacyStreamToolClient(explicit_client)
        return None

    cfg = config if config is not None else Config()
    spec = resolve_slow_brain_spec(cfg, spec_override=spec_override)
    if not spec:
        return None
    vendor, model = split_spec(spec)
    if raixis_auth.is_official_build() and not raixis_auth.is_raixis_provider(spec):
        return None
    if not _has_credentials(vendor, cfg):
        return None

    try:
        if vendor in _RESPONSES_VENDORS:
            return ResponsesToolClient(vendor=vendor, model=model, config=cfg, sse_fn=sse_fn)
        if vendor in _ANTHROPIC_VENDORS:
            return AnthropicToolClient(model=model, config=cfg, sse_fn=sse_fn)
        if vendor in _CHAT_VENDORS:
            return ChatCompletionsToolClient(vendor=vendor, model=model, config=cfg, sse_fn=sse_fn)
    except Exception:
        return None
    return None
