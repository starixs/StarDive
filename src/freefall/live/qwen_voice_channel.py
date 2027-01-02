"""Dedicated audio-only Qwen Realtime voice channel for dual-channel async live replies.

Execution stays pure-text on the main fast-brain connection while this channel:
- never uploads screenshots and registers no desktop tools;
- speaks a brief async opening acknowledgement as soon as step 0 dispatches a real action;
- cancels an unstarted opening ack if a fast task completes before any audio plays, or waits
  smoothly when ack audio has already started so streams never chop or overlap;
- speaks mid-task issues/questions and strictly post-verification final completions;
- prunes prior turn items before each request so token usage stays flat across long sessions.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import logging
import os
import re
import ssl
import time
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import certifi
from websockets.exceptions import ConnectionClosed, InvalidStatus

from freefall import raixis_auth
from freefall.live.qianwen import DEFAULT_MODEL
from freefall.stardive.adapters.qwen_realtime import (
    hosted_connect,
    wait_for_qwen_session,
    ws_close_bounded,
    ws_connect,
    ws_proxy,
)
from freefall.stardive.context import contains_sensitive_secret

_log = logging.getLogger(__name__)

_VOICE_SYSTEM_PROMPT = (
    "你是桌面助手的语音播报通道。你只负责用简洁、自然、礼貌的中文口语播报收到的事件，"
    "绝不输出代码、命令、文件名、变量名、坐标或网址。\n"
    "规则：\n"
    "1. 收到 [开始执行]：立刻用一句极简自然口语回应（例如「好的，这就为您打开网页。」），不超过12个字。\n"
    "2. 收到 [中途问题]：自然简短地说明卡在哪里或向用户提问，不超过25个字。\n"
    "3. 收到 [核实完成]：简洁汇报已完成结果（例如「已经为您打开网页了。」），一般不超过25个字；"
    "若标注「刚才已说过开场白」，切勿再重复说「好的这就为您打开」。\n"
    "4. 收到 [直接回答]：自然清晰地口语回答，长内容请提炼重点。\n"
    "5. 收到 [停止确认]：立刻用一句极简自然口语回应（例如「好的，已停止。」），不超过6个字。"
)

_SECRET_HINT_RE = re.compile(r"(?i)(?:sk-[a-z0-9_-]{6,}|密码|口令|验证码|token|secret|password|bearer)")
_MARKDOWN_CLEAN_RE = re.compile(r"[`*_#>]+")

_VERB_LABELS: dict[str, str] = {
    "open": "打开应用",
    "click": "点击页面",
    "double_click": "打开目标",
    "right_click": "打开菜单",
    "type": "输入内容",
    "key": "按键操作",
    "press": "按键操作",
    "drag": "拖动操作",
    "scroll": "滚动页面",
    "inspect": "查看屏幕细节",
    "draw_box": "标注屏幕位置",
    "draw_circle": "标注屏幕位置",
    "draw_arrow": "标注屏幕位置",
    "draw_line": "标注屏幕位置",
    "draw_label": "标注屏幕位置",
    "draw_ink": "标注屏幕位置",
    "highlight": "高亮屏幕位置",
    "copy": "复制内容",
    "ui": "更新界面",
}


def _clean_text(raw: str, *, limit: int = 240) -> str:
    text = _MARKDOWN_CLEAN_RE.sub("", (raw or "").strip())
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        text = text[:limit].rstrip() + "……"
    return text


def _sanitize_open_target(target: str) -> str:
    raw = (target or "").strip()
    if not raw:
        return ""
    if contains_sensitive_secret(raw) or _SECRET_HINT_RE.search(raw):
        return ""
    low = raw.lower()
    if low.startswith(("http://", "https://", "mailto:")):
        # Never forward URL query parameters, fragments, credentials, or private paths to voice.
        return "网页"
    if any(ch in raw for ch in ("?", "&", "#", "@", "/", "\\", ":")):
        return "目标"
    return _clean_text(raw, limit=30)


def _safe_ack_prompt(*, goal_hint: str, verb: str, target: str, sensitive: bool) -> str:
    if (
        sensitive
        or verb == "type"
        or contains_sensitive_secret(goal_hint or "")
        or contains_sensitive_secret(target or "")
        or _SECRET_HINT_RE.search(goal_hint or "")
        or _SECRET_HINT_RE.search(target or "")
    ):
        return "[开始执行] 正在为您处理当前操作，请用一句不超过10字的极简口语回应。"
    clean_goal = _clean_text(goal_hint, limit=60)
    clean_target = _sanitize_open_target(target) if verb == "open" else ""
    action_label = f"打开{clean_target}" if clean_target else _VERB_LABELS.get(verb, "执行操作")
    if clean_goal:
        return f"[开始执行] 用户要求「{clean_goal}」，已开始{action_label}。请自然简短应一声，不超过12字。"
    return f"[开始执行] 已开始{action_label}。请自然简短应一声，不超过12字。"


def _safe_reply_prompt(*, text: str, kind: str, ack_already_spoken: bool, sensitive: bool = False) -> str:
    if kind == "stop":
        return "[停止确认] 已停止。请简短自然地应一声「好的，已停止」，不超过6个字。"
    if sensitive or contains_sensitive_secret(text or "") or _SECRET_HINT_RE.search(text or ""):
        if kind == "issue":
            return "[中途问题] 当前操作涉及敏感信息，请用极简中文口语提醒用户查看屏幕文字卡片，绝不复述具体内容。"
        if kind == "qa":
            return "[直接回答] 回复内容涉及敏感信息，已显示在屏幕文字卡片中。请用极简中文口语提醒用户查看文字。"
        return "[核实完成] 操作涉及敏感内容，结果已显示在屏幕文字卡片中。请用极简中文口语提醒用户查看屏幕。"
    clean = _clean_text(text, limit=320)
    if kind == "issue":
        return f"[中途问题] {clean}\n请用自然简短的中文口语告知用户。"
    if kind == "qa":
        return f"[直接回答] {clean}\n请用自然清晰的中文口语直接说给用户听。"
    prefix = (
        "[核实完成，刚才已说过开场白，请直接汇报完成结果，不要再说好的这就为您打开]"
        if ack_already_spoken
        else "[核实完成]"
    )
    return f"{prefix} {clean}\n请自然简洁地向用户汇报已完成。"


@dataclass
class VoiceChannelStats:
    calls: int = 0
    acks_triggered: int = 0
    acks_cancelled_before_audio: int = 0
    issues_spoken: int = 0
    completions_spoken: int = 0
    qa_spoken: int = 0
    barge_cancels: int = 0
    errors: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    text_output_tokens: int = 0
    audio_output_tokens: int = 0
    cached_tokens: int = 0
    frames_total: int = 0
    audio_ms_total: float = 0.0
    first_audio_ms_list: list[float] = field(default_factory=list)
    total_ms_list: list[float] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        avg_first = (
            round(sum(self.first_audio_ms_list) / len(self.first_audio_ms_list), 1) if self.first_audio_ms_list else 0.0
        )
        avg_total = round(sum(self.total_ms_list) / len(self.total_ms_list), 1) if self.total_ms_list else 0.0
        return {
            "calls": self.calls,
            "acks_triggered": self.acks_triggered,
            "acks_cancelled_before_audio": self.acks_cancelled_before_audio,
            "issues_spoken": self.issues_spoken,
            "completions_spoken": self.completions_spoken,
            "qa_spoken": self.qa_spoken,
            "barge_cancels": self.barge_cancels,
            "errors": self.errors,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "text_output_tokens": self.text_output_tokens,
            "audio_output_tokens": self.audio_output_tokens,
            "cached_tokens": self.cached_tokens,
            "frames_total": self.frames_total,
            "audio_ms_total": round(self.audio_ms_total, 1),
            "avg_first_audio_ms": avg_first,
            "avg_total_ms": avg_total,
        }


class QwenVoiceChannel:
    """Async voice-only Qwen Realtime sidecar channel coordinated with pure-text execution."""

    def __init__(
        self,
        *,
        api_key: str = "",
        host: str = "dashscope.aliyuncs.com",
        hosted_session: str | None = None,
        model: str = DEFAULT_MODEL,
        voice: str = "Tina",
        rate: int = 24000,
        timeout_s: float = 15.0,
        idle_timeout_s: float | None = None,
        max_total_timeout_s: float | None = None,
        ack_finish_wait_s: float = 2.5,
        ws_factory: Callable[[], Awaitable[Any]] | None = None,
        on_audio_delta: Callable[[bytes], Awaitable[None] | None] | None = None,
        on_spoken_text: Callable[[str], None] | None = None,
        on_trace: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.api_key = api_key
        self.host = host
        self.hosted_session = hosted_session
        self.model = model or DEFAULT_MODEL
        self.voice = (voice or "Tina").strip() or "Tina"
        self.rate = rate
        self.timeout_s = timeout_s
        self.idle_timeout_s = float(idle_timeout_s) if idle_timeout_s is not None else min(float(timeout_s), 10.0)
        self.max_total_timeout_s = (
            float(max_total_timeout_s) if max_total_timeout_s is not None else max(float(timeout_s), 90.0)
        )
        self.ack_finish_wait_s = ack_finish_wait_s
        self._ws_factory = ws_factory
        self.on_audio_delta = on_audio_delta
        self.on_spoken_text = on_spoken_text
        self.on_trace = on_trace

        self.stats = VoiceChannelStats()
        self._ws: Any | None = None
        self._connect_lock = asyncio.Lock()
        self._ws_io_lock = asyncio.Lock()
        self._tracked_item_ids: list[str] = []
        self._closed = False
        self._epoch = 0
        self._turn_id = 0
        self._turn_sensitive = False
        self._ack_triggered = False
        self._ack_audio_started = False
        self._ack_finished = asyncio.Event()
        self._ack_finished.set()
        self._ack_task: asyncio.Task[None] | None = None
        self._reply_task: asyncio.Task[None] | None = None
        self._in_flight_response = False
        self._cancel_ack_event: asyncio.Event | None = None
        self._stale_cancel_dones: int = 0
        self._ws_dirty = False
        self._retire_tasks: set[asyncio.Task[None]] = set()

    async def _dial_socket(self) -> Any:
        if self._ws_factory is not None:
            return await self._ws_factory()
        if self.hosted_session is None:
            url = f"wss://{self.host}/api-ws/v1/realtime?model={self.model}"
            return await ws_connect(
                url,
                additional_headers={"Authorization": f"Bearer {self.api_key}"},
                proxy=ws_proxy(url),
                ssl=ssl.create_default_context(cafile=certifi.where()),
                open_timeout=10,
                max_size=16 * 1024 * 1024,
            )
        base = raixis_auth.api_base()
        url = base.replace("http", "ws", 1) + f"/api/seeddive/v1/realtime?model={self.model}"
        env_token = os.environ.get("RAIXIS_ACCESS_TOKEN", "").strip()
        token = env_token or await asyncio.to_thread(
            raixis_auth.get_access_token, api_base_url=base, use_env_token=False
        )
        if not token:
            raise RuntimeError("missing Raixis access token for voice channel")
        can_refresh = not env_token
        while True:
            try:
                return await hosted_connect(
                    url,
                    additional_headers={
                        **raixis_auth.client_headers(),
                        "Authorization": f"Bearer {token}",
                        "X-SeedDive-Session-Id": self.hosted_session,
                    },
                    proxy=ws_proxy(url),
                    ssl=ssl.create_default_context(cafile=certifi.where()) if url.startswith("wss:") else None,
                    open_timeout=10,
                    max_size=16 * 1024 * 1024,
                )
            except (InvalidStatus, raixis_auth.RaixisAuthError) as exc:
                status = exc.response.status_code if isinstance(exc, InvalidStatus) else exc.status_code
                if status != 401 or not can_refresh:
                    raise
                can_refresh = False
                session = await asyncio.to_thread(
                    raixis_auth.refresh_saved_session, api_base_url=base, failed_access_token=token
                )
                token = session.access_token

    async def _ensure_connected(self) -> Any:
        if self._closed:
            raise RuntimeError("voice channel closed")
        if self._ws is not None:
            return self._ws
        async with self._connect_lock:
            if self._closed:
                raise RuntimeError("voice channel closed")
            if self._ws is not None:
                return self._ws
            ws = await self._dial_socket()
            try:
                await wait_for_qwen_session(ws, "session.created", 10)
                session_cfg = {
                    "modalities": ["text", "audio"],
                    "instructions": _VOICE_SYSTEM_PROMPT,
                    "input_audio_format": "pcm16",
                    "turn_detection": None,
                    "audio": {
                        "input": {"format": {"type": "pcm", "sample_rate": 16000}},
                        "output": {"format": {"type": "pcm", "sample_rate": self.rate}, "voice": self.voice},
                    },
                }
                await ws.send(json.dumps({"type": "session.update", "session": session_cfg}))
                await wait_for_qwen_session(ws, "session.updated", 10)
            except BaseException:
                await ws_close_bounded(ws, timeout_s=1.0)
                raise
            self._ws = ws
            self._tracked_item_ids.clear()
            return ws

    async def _close_detached_ws(self, ws: Any, *, send_cancel: bool = False) -> None:
        if send_cancel:
            with suppress(Exception):
                await asyncio.wait_for(ws.send(json.dumps({"type": "response.cancel"})), timeout=0.2)
        with suppress(Exception):
            await ws_close_bounded(ws, timeout_s=0.5)

    async def _drop_ws_locked(self, *, expected_ws: Any | None = None, send_cancel: bool = False) -> None:
        """Close and detach `self._ws` while holding `_ws_io_lock`."""
        ws = self._ws
        if expected_ws is not None and ws is not expected_ws:
            return
        self._ws = None
        self._tracked_item_ids.clear()
        self._in_flight_response = False
        self._stale_cancel_dones = 0
        self._ws_dirty = False
        if ws is not None:
            await self._close_detached_ws(ws, send_cancel=send_cancel)

    async def _retire_dirty_ws(self, dirty_ws: Any, *, send_cancel: bool = False) -> None:
        async with self._ws_io_lock:
            await self._drop_ws_locked(expected_ws=dirty_ws, send_cancel=send_cancel)

    async def prewarm(self) -> bool:
        if self._closed:
            return False
        try:
            async with self._ws_io_lock:
                if self._ws_dirty:
                    await self._drop_ws_locked(send_cancel=self._in_flight_response)
                await self._ensure_connected()
            return True
        except Exception as exc:
            self.stats.errors += 1
            _log.warning("qwen_voice_channel_prewarm_failed err=%s", type(exc).__name__)
            return False

    def _cancel_task_nowait(self, task: asyncio.Task[None] | None) -> None:
        if task is not None and not task.done():
            task.cancel()

    async def _send_response_cancel(self) -> None:
        """Send `response.cancel` — callers MUST hold `_ws_io_lock`."""
        ws = self._ws
        if ws is None or not self._in_flight_response:
            return
        self._in_flight_response = False
        self._stale_cancel_dones += 1
        with suppress(Exception):
            await ws.send(json.dumps({"type": "response.cancel"}))

    def has_pending_reply(self) -> bool:
        return self._reply_task is not None and not self._reply_task.done()

    def begin_turn(self, turn_id: int, *, goal_hint: str = "", sensitive: bool = False) -> None:
        if self._closed:
            return
        # Swallow any unstarted or lingering reply from a previous turn (e.g., "已停止")
        # as soon as the user immediately cuts in with a new voice task.
        if self.has_pending_reply():
            self.interrupt(reason="barge_in")
        self._turn_id = turn_id
        self._turn_sensitive = bool(
            sensitive or contains_sensitive_secret(goal_hint or "") or _SECRET_HINT_RE.search(goal_hint or "")
        )
        self._ack_triggered = False
        self._ack_audio_started = False
        self._ack_finished.set()
        self._cancel_task_nowait(self._ack_task)
        self._ack_task = None

    def notify_action_started(
        self,
        turn_id: int,
        *,
        goal_hint: str = "",
        verb: str = "",
        target: str = "",
        sensitive: bool = False,
    ) -> None:
        if self._closed or turn_id != self._turn_id or self._ack_triggered:
            return
        self._ack_triggered = True
        self._ack_audio_started = False
        self._ack_finished.clear()
        self._cancel_ack_event = asyncio.Event()
        self.stats.acks_triggered += 1
        epoch = self._epoch
        prompt = _safe_ack_prompt(
            goal_hint=goal_hint,
            verb=verb,
            target=target,
            sensitive=bool(sensitive or self._turn_sensitive),
        )
        self._ack_task = asyncio.create_task(
            self._run_utterance(
                epoch=epoch,
                turn_id=turn_id,
                prompt=prompt,
                voice_src="dual_ack",
                is_ack=True,
                cancel_event=self._cancel_ack_event,
            ),
            name=f"qwen-voice-ack-{turn_id}",
        )

    def speak_reply(
        self,
        turn_id: int,
        text: str,
        *,
        kind: str = "done",
        is_action_task: bool = False,
        sensitive: bool = False,
    ) -> None:
        cleaned = _clean_text(text, limit=320)
        if self._closed or not cleaned:
            return
        if turn_id != self._turn_id:
            self._turn_id = turn_id
        if kind == "issue":
            self.stats.issues_spoken += 1
            voice_src = "dual_issue"
        elif kind == "stop":
            self.stats.qa_spoken += 1
            voice_src = "dual_qa"
        elif is_action_task or kind == "done":
            self.stats.completions_spoken += 1
            voice_src = "dual_done"
        else:
            self.stats.qa_spoken += 1
            voice_src = "dual_qa"
        epoch = self._epoch
        prev_reply = self._reply_task
        is_sensitive = bool(sensitive or self._turn_sensitive)
        self._reply_task = asyncio.create_task(
            self._coordinate_and_speak_reply(
                epoch=epoch,
                turn_id=turn_id,
                text=cleaned,
                kind=kind,
                voice_src=voice_src,
                prev_reply=prev_reply,
                sensitive=is_sensitive,
            ),
            name=f"qwen-voice-reply-{turn_id}-{voice_src}",
        )

    async def _coordinate_and_speak_reply(
        self,
        *,
        epoch: int,
        turn_id: int,
        text: str,
        kind: str,
        voice_src: str,
        prev_reply: asyncio.Task[None] | None,
        sensitive: bool = False,
    ) -> None:
        if prev_reply is not None and not prev_reply.done():
            with suppress(Exception, asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(prev_reply), timeout=self.ack_finish_wait_s)
        if self._closed or epoch != self._epoch:
            return

        ack_spoken = False
        ack_task = self._ack_task
        if self._ack_triggered and ack_task is not None and not ack_task.done():
            if not self._ack_audio_started:
                # Ultra-fast task finished before opening ack emitted any audio: signal ack_task
                # to cancel inside `_ws_io_lock` without racing `ws.send` from outside the lock.
                self.stats.acks_cancelled_before_audio += 1
                if self._cancel_ack_event is not None:
                    self._cancel_ack_event.set()
                with suppress(asyncio.TimeoutError, Exception, asyncio.CancelledError):
                    await asyncio.wait_for(self._ack_finished.wait(), timeout=0.6)
                if not ack_task.done():
                    self._ws_dirty = True
                    ack_task.cancel()
                    with suppress(Exception, asyncio.CancelledError):
                        await ack_task
                self._ack_finished.set()
            else:
                # Ack already started playing: let it finish smoothly so audio never chops or overlaps.
                ack_spoken = True
                with suppress(asyncio.TimeoutError, Exception, asyncio.CancelledError):
                    await asyncio.wait_for(self._ack_finished.wait(), timeout=self.ack_finish_wait_s)
        elif self._ack_triggered and self._ack_audio_started:
            ack_spoken = True

        if self._closed or epoch != self._epoch:
            return

        prompt = _safe_reply_prompt(text=text, kind=kind, ack_already_spoken=ack_spoken, sensitive=sensitive)
        await self._run_utterance(
            epoch=epoch,
            turn_id=turn_id,
            prompt=prompt,
            voice_src=voice_src,
            is_ack=False,
        )

    async def _prune_tracked_items(self, ws: Any) -> None:
        if not self._tracked_item_ids:
            return
        ids = list(self._tracked_item_ids)
        self._tracked_item_ids.clear()
        for iid in ids:
            with suppress(Exception):
                await ws.send(json.dumps({"type": "conversation.item.delete", "item_id": iid}))

    async def _run_utterance(
        self,
        *,
        epoch: int,
        turn_id: int,
        prompt: str,
        voice_src: str,
        is_ack: bool,
        cancel_event: asyncio.Event | None = None,
    ) -> None:
        t0 = time.monotonic()
        first_audio_ms: float | None = None
        frames = 0
        audio_bytes = 0
        pcm_carry = b""
        spoken_parts: list[str] = []
        in_tok = 0
        out_tok = 0
        aborted_early = False
        try:
            async with self._ws_io_lock:
                if self._ws_dirty:
                    await self._drop_ws_locked(send_cancel=self._in_flight_response)
                if self._closed or epoch != self._epoch or (cancel_event is not None and cancel_event.is_set()):
                    return
                try:
                    ws = await self._ensure_connected()
                    await self._prune_tracked_items(ws)
                    await ws.send(
                        json.dumps(
                            {
                                "type": "conversation.item.create",
                                "item": {
                                    "type": "message",
                                    "role": "user",
                                    "content": [{"type": "input_text", "text": prompt}],
                                },
                            }
                        )
                    )
                    self._in_flight_response = True
                    await ws.send(json.dumps({"type": "response.create"}))

                    active_response_id = ""
                    cancel_sent = False
                    total_deadline = time.monotonic() + self.max_total_timeout_s
                    cancel_deadline: float | None = None
                    while True:
                        if self._closed or epoch != self._epoch:
                            await self._drop_ws_locked(send_cancel=self._in_flight_response)
                            return
                        if cancel_event is not None and cancel_event.is_set() and not cancel_sent:
                            aborted_early = True
                            cancel_sent = True
                            await self._send_response_cancel()
                            cancel_deadline = time.monotonic() + 0.5
                        now_mono = time.monotonic()
                        total_rem = total_deadline - now_mono
                        rem = min(self.idle_timeout_s, total_rem)
                        if cancel_deadline is not None:
                            rem = min(rem, cancel_deadline - now_mono)
                        if rem <= 0:
                            if aborted_early:
                                await self._drop_ws_locked(send_cancel=False)
                                return
                            raise TimeoutError("voice channel response timeout")
                        if cancel_event is not None and not cancel_sent:
                            recv_task = asyncio.create_task(ws.recv())
                            cancel_task = asyncio.create_task(cancel_event.wait())
                            try:
                                done, pending = await asyncio.wait(
                                    (recv_task, cancel_task),
                                    timeout=rem,
                                    return_when=asyncio.FIRST_COMPLETED,
                                )
                                for p in pending:
                                    p.cancel()
                                if pending:
                                    await asyncio.gather(*pending, return_exceptions=True)
                                if not done:
                                    raise TimeoutError("voice channel response timeout")
                                if cancel_task in done and recv_task not in done:
                                    aborted_early = True
                                    cancel_sent = True
                                    await self._send_response_cancel()
                                    cancel_deadline = time.monotonic() + 0.5
                                    continue
                                raw = recv_task.result()
                            except BaseException:
                                for t in (recv_task, cancel_task):
                                    if not t.done():
                                        t.cancel()
                                with suppress(Exception, asyncio.CancelledError):
                                    await asyncio.gather(recv_task, cancel_task, return_exceptions=True)
                                raise
                        else:
                            try:
                                raw = await asyncio.wait_for(ws.recv(), timeout=rem)
                            except TimeoutError:
                                if aborted_early:
                                    await self._drop_ws_locked(send_cancel=False)
                                    return
                                raise
                        if isinstance(raw, bytes):
                            raw = raw.decode("utf-8", errors="ignore")
                        ev = json.loads(raw)
                        et = ev.get("type", "")
                        if et == "response.created":
                            rid = str((ev.get("response") or {}).get("id") or "")
                            if rid:
                                active_response_id = rid
                        elif et == "conversation.item.created":
                            iid = str((ev.get("item") or {}).get("id") or "")
                            if iid:
                                self._tracked_item_ids.append(iid)
                        elif et == "response.output_item.added":
                            iid = str((ev.get("item") or {}).get("id") or "")
                            if iid:
                                self._tracked_item_ids.append(iid)
                        elif et in ("response.audio.delta", "response.output_audio.delta"):
                            ev_rid = str(ev.get("response_id") or "")
                            if active_response_id and ev_rid and ev_rid != active_response_id:
                                continue
                            if aborted_early or (cancel_event is not None and cancel_event.is_set()):
                                continue
                            if self._closed or epoch != self._epoch:
                                await self._drop_ws_locked(send_cancel=self._in_flight_response)
                                return
                            b64 = ev.get("delta") or ""
                            if b64:
                                pcm = base64.b64decode(b64)
                                if pcm_carry:
                                    pcm = pcm_carry + pcm
                                    pcm_carry = b""
                                if len(pcm) & 1:
                                    pcm_carry = pcm[-1:]
                                    pcm = pcm[:-1]
                                if pcm:
                                    if first_audio_ms is None:
                                        first_audio_ms = (time.monotonic() - t0) * 1000.0
                                    if is_ack:
                                        self._ack_audio_started = True
                                    frames += 1
                                    audio_bytes += len(pcm)
                                    if self.on_audio_delta is not None:
                                        res = self.on_audio_delta(pcm)
                                        if inspect.isawaitable(res):
                                            await res
                        elif et in ("response.audio_transcript.delta", "response.output_audio_transcript.delta"):
                            ev_rid = str(ev.get("response_id") or "")
                            if active_response_id and ev_rid and ev_rid != active_response_id:
                                continue
                            if aborted_early or (cancel_event is not None and cancel_event.is_set()):
                                continue
                            delta = str(ev.get("delta") or "")
                            if delta:
                                spoken_parts.append(delta)
                                if self.on_spoken_text is not None:
                                    self.on_spoken_text(delta)
                        elif et in ("response.audio_transcript.done", "response.output_audio_transcript.done"):
                            ev_rid = str(ev.get("response_id") or "")
                            if active_response_id and ev_rid and ev_rid != active_response_id:
                                continue
                            if aborted_early or (cancel_event is not None and cancel_event.is_set()):
                                continue
                            if not spoken_parts:
                                final_tr = str(ev.get("transcript") or ev.get("text") or "")
                                if final_tr:
                                    spoken_parts.append(final_tr)
                                    if self.on_spoken_text is not None:
                                        self.on_spoken_text(final_tr)
                        elif et == "response.done":
                            resp = ev.get("response") or {}
                            resp_id = str(resp.get("id") or "")
                            if active_response_id and resp_id and resp_id != active_response_id:
                                continue
                            status = str(resp.get("status") or "")
                            for out_item in resp.get("output") or ():
                                if isinstance(out_item, dict) and out_item.get("id"):
                                    oid = str(out_item["id"])
                                    if oid not in self._tracked_item_ids:
                                        self._tracked_item_ids.append(oid)
                            if (
                                status in ("cancelled", "canceled")
                                and not aborted_early
                                and self._stale_cancel_dones > 0
                            ):
                                self._stale_cancel_dones -= 1
                                continue
                            if status in ("cancelled", "canceled") and aborted_early and self._stale_cancel_dones > 0:
                                self._stale_cancel_dones -= 1
                            self._in_flight_response = False
                            if aborted_early:
                                return
                            usage = resp.get("usage") or {}
                            in_tok = int(usage.get("input_tokens") or 0)
                            out_tok = int(usage.get("output_tokens") or 0)
                            in_det = usage.get("input_tokens_details") or {}
                            out_det = usage.get("output_tokens_details") or {}
                            self.stats.calls += 1
                            self.stats.input_tokens += in_tok
                            self.stats.output_tokens += out_tok
                            self.stats.cached_tokens += int(in_det.get("cached_tokens") or 0)
                            self.stats.text_output_tokens += int(out_det.get("text_tokens") or 0)
                            self.stats.audio_output_tokens += int(out_det.get("audio_tokens") or 0)
                            break
                        elif et == "error":
                            code = (ev.get("error") or {}).get("code") if isinstance(ev.get("error"), dict) else "error"
                            if code == "item_not_found":
                                continue
                            if code == "response_cancel_not_active":
                                self._stale_cancel_dones = max(0, self._stale_cancel_dones - 1)
                                if aborted_early:
                                    self._in_flight_response = False
                                    return
                                continue
                            self._in_flight_response = False
                            raise RuntimeError(f"voice_channel_error:{code}")
                except asyncio.CancelledError:
                    was_in_flight = self._in_flight_response
                    ws_drop = self._ws
                    self._ws = None
                    self._tracked_item_ids.clear()
                    self._in_flight_response = False
                    self._stale_cancel_dones = 0
                    self._ws_dirty = False
                    if ws_drop is not None:
                        with suppress(Exception, asyncio.CancelledError):
                            await asyncio.shield(self._close_detached_ws(ws_drop, send_cancel=was_in_flight))
                    raise
                except (ConnectionClosed, Exception) as exc:
                    self._in_flight_response = False
                    self.stats.errors += 1
                    _log.warning("qwen_voice_channel_utterance_failed src=%s err=%s", voice_src, type(exc).__name__)
                    await self._drop_ws_locked(send_cancel=False)
                    return

            total_ms = (time.monotonic() - t0) * 1000.0
            audio_ms = (audio_bytes / float(self.rate * 2)) * 1000.0
            self.stats.frames_total += frames
            self.stats.audio_ms_total += audio_ms
            if first_audio_ms is not None:
                self.stats.first_audio_ms_list.append(round(first_audio_ms, 1))
            self.stats.total_ms_list.append(round(total_ms, 1))
            if self.on_trace is not None and (frames > 0 or spoken_parts):
                self.on_trace(
                    {
                        "turn": turn_id,
                        "ev": "voice_out",
                        "voice_src": voice_src,
                        "voice_frames": frames,
                        "voice_ms": round(audio_ms),
                        "voice_overlap_ms": 0,
                        "spoken_chars": len("".join(spoken_parts).strip()),
                        "in_tok": in_tok,
                        "out_tok": out_tok,
                        "ttft_ms": round(first_audio_ms) if first_audio_ms is not None else 0,
                        "dur_ms": round(total_ms),
                    }
                )
        finally:
            if is_ack:
                self._ack_finished.set()

    def interrupt(self, *, reason: str = "barge_in") -> None:
        self._epoch += 1
        had_active = (self._ack_task is not None and not self._ack_task.done()) or (
            self._reply_task is not None and not self._reply_task.done()
        )
        if had_active or self._in_flight_response:
            self.stats.barge_cancels += 1
        self._ack_triggered = False
        self._ack_audio_started = False
        if self._cancel_ack_event is not None:
            self._cancel_ack_event.set()
        self._cancel_task_nowait(self._ack_task)
        self._cancel_task_nowait(self._reply_task)
        self._ack_finished.set()
        dirty_ws = self._ws
        if dirty_ws is not None:
            self._ws_dirty = True
            was_in_flight = self._in_flight_response
            with suppress(RuntimeError):
                task = asyncio.create_task(
                    self._retire_dirty_ws(dirty_ws, send_cancel=was_in_flight),
                    name=f"qwen-voice-retire-{self._epoch}",
                )
                self._retire_tasks.add(task)
                task.add_done_callback(self._retire_tasks.discard)

    async def wait_idle(self, *, timeout: float = 5.0) -> None:
        tasks = [t for t in (self._ack_task, self._reply_task, *self._retire_tasks) if t is not None and not t.done()]
        if not tasks:
            return
        with suppress(asyncio.TimeoutError, Exception, asyncio.CancelledError):
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=timeout)

    async def close(self) -> None:
        self._closed = True
        self._epoch += 1
        self._ack_triggered = False
        self._ack_audio_started = False
        self._cancel_task_nowait(self._ack_task)
        self._cancel_task_nowait(self._reply_task)
        self._ack_finished.set()
        tasks = [t for t in (self._ack_task, self._reply_task, *self._retire_tasks) if t is not None and not t.done()]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        async with self._ws_io_lock:
            await self._drop_ws_locked(send_cancel=False)
