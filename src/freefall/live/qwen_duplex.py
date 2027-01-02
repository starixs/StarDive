"""One local speech candidate beside the single realtime execution lane."""

from __future__ import annotations

import asyncio
import logging
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from copy import copy
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Callable, Literal

from freefall.audio import local_speech
from freefall.live.speaker_lock import SpeakerExecutionLock
from freefall.redact import error_text, redact_provider_text
from freefall.stardive.adapters.qwen_realtime import (
    HostedError,
    QwenRealtimeAdapter,
    TextScopeExpired,
    direct_error,
    hosted_error,
    is_fatal_hosted_error,
)
from freefall.stardive.arbiter import BargeInArbiter
from freefall.stardive.audio_gate import DEFAULT_PRODUCTION_MAX_UTTERANCE_MS, AudioGate
from freefall.stardive.context import is_checkpoint_resume_phrase
from freefall.stardive.eou import EOUController, EOUState, evaluate_semantic_closure
from freefall.stardive.lazy_transport import LazyTransport
from freefall.stardive.mailbox import IntentMailbox, QueuedIntent
from freefall.stardive.vision import REALTIME_MAX_IMAGE_BYTES, passthrough_jpeg, scale_frame
from freefall.types import Frame

if TYPE_CHECKING:
    from freefall.live.qwen_direct import QwenDirectLiveAgent

_log = logging.getLogger(__name__)
_GATE_ERROR_EMIT_COOLDOWN_S = 5.0
_DRAIN_WAIT_TIMEOUT_S = 1.5
_DEFAULT_DUPLEX_MAX_PENDING_BYTES = 4 * 1024 * 1024  # 4 MiB OOM safety cap on LazyTransport backlog
_SPEECH_EVENT_KINDS = frozenset({"begin", "open", "audio", "close", "flush", "probe", "speaker"})


@dataclass
class Speech:
    authority: tuple
    key: tuple[int, str]
    onset: float
    busy: bool
    early_interrupt: Literal["barge_in", "stop"] | None = None
    blocked: str | None = None
    eou: EOUController = field(
        default_factory=lambda: EOUController(max_utterance_ms=DEFAULT_PRODUCTION_MAX_UTTERANCE_MS)
    )
    released: tuple = ()
    sent: int = 0
    probe: asyncio.Task | None = None
    verification: asyncio.Task | None = None
    preview: asyncio.Task | None = None
    preview_ws: object | None = field(default=None, repr=False)
    preview_t0: float | None = None
    preview_session_t: float | None = None
    preview_submit_t: float | None = None
    preview_first_tok_t: float | None = None
    preview_consumed: bool = False
    frame: Frame | None = None
    rebound_ts: float | None = None
    permit: SpeakerExecutionLock | None = None
    transcript: str | None = None
    steering: bool = False
    seq: int | None = None
    replay_id: int | None = None
    sample_end: int = 0
    metrics: dict = field(default_factory=dict)
    close_reason: str = "semantic"
    awaiting_asr: bool = False
    evaluated: bool = False
    finalizing: bool = False
    onset_hold_expired: bool = False
    created_mono: float = field(default_factory=time.monotonic)

    def authorized(self):
        return self.permit is not None and self.permit.can_dispatch_action(*self.key)


@dataclass
class PendingSpeech(QueuedIntent):
    speech: Speech | None = None


class SpeechMailbox(IntentMailbox):
    """Account for unstarted speech removed by slot replacement or epoch changes."""

    def __init__(self, skip):
        super().__init__()
        self.skip = skip

    def enqueue(self, intent):
        previous = tuple(self._pending)
        super().enqueue(intent)
        retained = {id(item) for item in self._pending}
        for item in (*previous, intent):
            if id(item) not in retained:
                self.skip(item.speech.replay_id, "superseded")

    def clear_stale(self, min_valid_epoch):
        if min_valid_epoch > self._min_epoch:
            for item in self._pending:
                if item.anchor.epoch < min_valid_epoch:
                    self.skip(item.speech.replay_id, "cancelled")
        super().clear_stale(min_valid_epoch)


class ObserverLane:
    def __init__(self, emit):
        self.emit = emit

    async def progress(self, dispatched):
        await self.emit("live.transcript", role="agent", final=True, text=f"正在处理，已发出 {dispatched} 条操作指令。")


IDLE_PROBE_WAIT_S = 0.12
ARBITER_PROBE_WAIT_S = 0.6
# The 100 ms onset plus this delay samples two seconds of speech.
_ONSET_HOLD_S = 1.9


def _consume_task_result(task: asyncio.Task) -> None:
    if not task.cancelled():
        with suppress(Exception):
            task.exception()


async def _await_probe_bounded(task, timeout_s: float):
    """Wait at most `timeout_s` for local SenseVoice probe so it never stalls Realtime API."""
    try:
        async with asyncio.timeout(timeout_s):
            return await asyncio.shield(task)
    except Exception:
        return None
    finally:
        if not task.done():
            task.cancel()
            task.add_done_callback(_consume_task_result)
        else:
            _consume_task_result(task)


class QwenDuplex:
    def __init__(
        self,
        agent: QwenDirectLiveAgent,
        speaker: SpeakerExecutionLock,
        gate: AudioGate | None,
        recognizer,
        audio_eval=None,
        *,
        eou_default_silence_ms: int = 600,
        eou_speculate_without_probe: bool = False,
    ):
        self.audio_eval = audio_eval
        self.eou_default_silence_ms = eou_default_silence_ms
        self.eou_speculate_without_probe = eou_speculate_without_probe
        self._packets = 0
        self.agent = agent
        # A custom stream_turn owns the complete request, including its audio.
        self.native_stream = type(agent.adapter).stream_turn is QwenRealtimeAdapter.stream_turn
        self.speaker = speaker
        self.gate = gate or AudioGate(max_utterance_ms=DEFAULT_PRODUCTION_MAX_UTTERANCE_MS)
        self.calibrate = True
        self.recognizer = recognizer
        self.arbiter = BargeInArbiter()
        self.mailbox = SpeechMailbox(agent._skip_speech)
        self.observer = ObserverLane(agent.s.emit)
        # One semantic epoch can span several WS generations (including a
        # discarded preview). Retiring a generation must not retire the mailbox.
        self.epoch = self.wire_epoch = 0
        self.takeover = self.keep_live_connection = False
        self.rebind = False
        self.connected = False
        self.disconnect = None
        self.current: Speech | None = None
        self.finishing: Speech | None = None
        self.active: Speech | None = None
        self.owner: Speech | None = None
        self.authority = None
        self.transport = LazyTransport(
            agent.adapter,
            agent.context,
            hot_tail_s=min(30, max(15, agent.idle_disconnect_s or 30)),
            handshake_timeout_s=5.0,
            max_pending_bytes=_DEFAULT_DUPLEX_MAX_PENDING_BYTES,
            allowed=self.allowed,
        )
        self.events = asyncio.Queue()
        self.worker = None
        self.draining = None
        self.cleanup = set()
        self._pending_preview_ws: object | None = None
        self._pending_preview_tasks: set[asyncio.Task] = set()
        self.holds: dict[int, asyncio.Task] = {}
        self._last_gate_error_at = -_GATE_ERROR_EMIT_COOLDOWN_S
        self._gate_lock = threading.Lock()
        self._gate_epoch = 0
        self._gate_executor: ThreadPoolExecutor | None = None
        self._gate_in_flight = 0
        self._gate_max_in_flight = 16
        self._closed = False

    def report_dial_failure(self, exc, *, message: str | None = None):
        a = self.agent
        if not a._hosted or self.disconnect is not None:
            return
        fatal = is_fatal_hosted_error(exc)
        initial_hosted = not self.connected and isinstance(exc, HostedError)
        if not (fatal or initial_hosted):
            return
        _log.warning(
            "duplex_dial_failure connected=%s fatal=%s exc_type=%s err=%s",
            self.connected,
            fatal,
            type(exc).__name__,
            redact_provider_text(error_text(exc, limit=256))[:200],
        )

        # Preserve terminal off/error notification both on initial handshake
        # failures and on unrecoverable mid-session auth/billing/safety refusals.
        async def stop():
            if a.s.live is a:
                a.backend.terminal_error = message or hosted_error(exc)
                await a.s.live_stop(disconnected=True)

        self.disconnect = asyncio.create_task(stop())

    def allowed(self, epoch, uid):
        if self.agent.adapter._ws is not None:
            self.connected = True
        if epoch != self.wire_epoch or not self.authority or self.agent._authority_block_reason(self.authority):
            return False
        c = self.owner
        return c is None or (uid == int(c.key[1]) and (c.authorized() if c.permit else self.speaker.can_upload(*c.key)))

    def frame_ts(self):
        f = self.agent.s.ring.newest()
        if not f:
            return time.monotonic()
        captured = f.meta.get("captured")
        if type(captured) in (int, float) and math.isfinite(captured) and captured >= 0:
            return float(captured)
        wire = self.agent._frame_wire_ts(f, f.t)
        return wire if wire is not None else max(0.0, float(f.t))

    def _has_local_recognizer(self) -> bool:
        return self.recognizer is not None or self.has_bundled_speech()

    def has_bundled_speech(self):
        try:
            return local_speech.is_bundled(local_speech.BUNDLED_DEFAULT)
        except OSError:
            self.agent._trace("local_transcription_unavailable")
            return False

    def reset_gate(self) -> None:
        """Reset AudioGate under its thread lock and advance epoch to drop stale worker results."""
        with self._gate_lock:
            self._gate_epoch += 1
            self.gate.reset()
            self.calibrate = True

    def _run_gate_packet(self, packet, ts, target: int, pending_bytes: int, epoch: int):
        with self._gate_lock:
            if epoch != self._gate_epoch or self._closed:
                return None, {}
            if self.calibrate and ts is not None:
                # Swift uptime and the gateway can have different clock origins.
                self.gate.clock_offset_s = self.gate.clock() - ts
                self.calibrate = False
            events = self.gate.feed_packet(
                packet,
                ts,
                target_silence_ms=target,
                pending_bytes=pending_bytes,
            )
            metrics: dict[str, dict] = {}
            if self.audio_eval:
                for ev in events:
                    if ev.kind in ("open", "close"):
                        metrics[ev.kind] = self.gate.last_utterance_metrics()
            return events, metrics

    def _handle_gate_error(self, exc: Exception, seq) -> None:
        a = self.agent
        _log.warning(
            "duplex_audio_gate_error seq=%s exc_type=%s err=%s",
            seq,
            type(exc).__name__,
            redact_provider_text(error_text(exc, limit=256))[:200],
        )
        a.stats["last_error"] = type(exc).__name__
        with self._gate_lock:
            self._gate_epoch += 1
            with suppress(Exception):
                self.gate.reset()
            self.calibrate = True
        self.reset_candidate("audio_gate_error", include_finishing=False)
        a._trace("audio_gate_error", error=type(exc).__name__)
        now = time.monotonic()
        if not a._closed and now - self._last_gate_error_at >= _GATE_ERROR_EMIT_COOLDOWN_S:
            self._last_gate_error_at = now
            with suppress(RuntimeError):
                asyncio.get_running_loop()
                task = asyncio.create_task(
                    a.s.emit(
                        "error",
                        code="audio_gate_error",
                        message="语音检测暂时异常，已自动重置，请重试。",
                    )
                )
                self.cleanup.add(task)
                task.add_done_callback(self._discard_cleanup)

    def _discard_cleanup(self, task: asyncio.Task) -> None:
        self.cleanup.discard(task)
        _consume_task_result(task)

    def _handle_gate_events(self, events, seq, ts, *, metrics: dict[str, dict] | None = None) -> None:
        a = self.agent
        for event in events:
            if event.kind in ("reset", "drop_stale", "overflow"):
                if event.reason == "clock":
                    with self._gate_lock:
                        self.calibrate = ts is None
                        if ts is not None:
                            self.gate.clock_offset_s = self.gate.clock() - ts
                self.reset_candidate(event.kind, include_finishing=False)
                continue
            if event.kind == "open":
                # Do NOT call reset_candidate("superseded") on an already COMMITTED speech:
                # finish() moves COMMITTED candidates into `self.finishing`, so ambient noise
                # opening the gate while ASR/speaker-verify is in-flight can never swallow them.
                busy = (
                    a._busy
                    or not a._queue.empty()
                    or not self.events.empty()
                    or self.current is not None
                    or self.finishing is not None
                )
                speech = Speech(
                    a._capture_authority(),
                    (self.epoch, str(event.utterance_id)),
                    event.speech_ts,
                    busy,
                    eou=EOUController(
                        default_silence_ms=self.eou_default_silence_ms,
                        speculate_without_probe=self.eou_speculate_without_probe,
                        max_utterance_ms=DEFAULT_PRODUCTION_MAX_UTTERANCE_MS,
                    ),
                )
                if busy:
                    self._hold(speech)
                    if (
                        self.speaker.state.status == "disabled"
                        and not self._has_local_recognizer()
                        and not a._authority_block_reason(speech.authority)
                    ):
                        # No local verdict can arrive. Keep recording for upstream
                        # verification, but stop the old input at confirmed onset.
                        speech.early_interrupt = "barge_in"
                        a._interrupt_for_voice()
                if self.audio_eval:
                    if metrics and "open" in metrics:
                        speech.metrics = metrics["open"]
                    else:
                        with self._gate_lock:
                            speech.metrics = self.gate.last_utterance_metrics()
                self.put("begin", speech)
            if event.kind == "close":
                if self.audio_eval:
                    if metrics and "close" in metrics:
                        close_metrics = metrics["close"]
                    else:
                        with self._gate_lock:
                            close_metrics = self.gate.last_utterance_metrics()
                else:
                    close_metrics = {}
                self.put("close", (event.reason, close_metrics))
                if (
                    event.reason != "steady"
                    and self.finishing is not None
                    and self.finishing.busy
                    and self.finishing.awaiting_asr
                    and int(self.finishing.key[1]) != event.utterance_id
                ):
                    self._supersede_finishing("superseded")
            else:
                self.put(event.kind, (event, seq))
        if self.audio_eval:
            self._packets += 1
            if self._packets >= 3000:
                self._window(via_events=True)

    def feed(self, packet, seq, ts):
        epoch = self._gate_epoch
        target = self.current.eou.closure.target_silence_ms if self.current else 600
        pending_bytes = self.events.qsize() * len(packet) if ts is not None else 0
        try:
            events, metrics = self._run_gate_packet(packet, ts, target, pending_bytes, epoch)
        except Exception as exc:
            self._handle_gate_error(exc, seq)
            return
        if events is None:
            return
        self._handle_gate_events(events, seq, ts, metrics=metrics)

    async def feed_async(self, packet, seq, ts) -> None:
        """Run 50 Hz AudioGate/VAD inference off the event loop on a single FIFO worker thread."""
        if self._closed or self._gate_in_flight >= self._gate_max_in_flight:
            return
        epoch = self._gate_epoch
        target = self.current.eou.closure.target_silence_ms if self.current else 600
        pending_bytes = self.events.qsize() * len(packet) if ts is not None else 0
        if self._gate_executor is None:
            self._gate_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="qwen-audio-gate")
        executor = self._gate_executor
        loop = asyncio.get_running_loop()
        self._gate_in_flight += 1
        try:
            events, metrics = await loop.run_in_executor(
                executor,
                self._run_gate_packet,
                packet,
                ts,
                target,
                pending_bytes,
                epoch,
            )
        except Exception as exc:
            if epoch == self._gate_epoch and not self._closed:
                self._handle_gate_error(exc, seq)
            return
        finally:
            self._gate_in_flight = max(0, self._gate_in_flight - 1)
        if events is None or epoch != self._gate_epoch or self._closed:
            return
        self._handle_gate_events(events, seq, ts, metrics=metrics)

    def _window(self, *, via_events: bool = False):
        self._packets = 0
        if self.audio_eval:
            data = self.gate.drain_window_metrics()
            if data["frames_total"] or data["shadow_only_opens"] or data["calibrated_only_opens"]:
                if via_events:
                    self.put("eval", ("window", data))
                elif hasattr(self.audio_eval, "write_background"):
                    self.audio_eval.write_background("window", data)
                else:
                    self.audio_eval.write("window", data)

    def _evaluate(self, c, outcome, reason):
        if not self.audio_eval or c.evaluated:
            return
        c.evaluated = True
        if self.gate.utterance_id == int(c.key[1]):
            c.metrics = self.gate.last_utterance_metrics()
        extra = {}
        spk = self.speaker.state
        if spk.status != "disabled" and spk.epoch == c.key[0] and spk.utterance_id == c.key[1]:
            if spk.reason:
                extra["speaker_reason"] = spk.reason
            if spk.similarity is not None:
                extra["speaker_similarity"] = round(float(spk.similarity), 3)
        payload = dict(
            c.metrics,
            trace_sid=self.agent._trace_sid,
            eou_reason=c.eou.closure.reason,
            target_silence_ms=c.eou.closure.target_silence_ms,
            utterance_id=int(c.key[1]),
            duration_ms=len(c.eou.pcm_buf) // 32,
            voiced_ms=c.eou.voiced_ms,
            outcome=outcome,
            close_reason=reason,
            **extra,
        )
        if hasattr(self.audio_eval, "write_background"):
            self.audio_eval.write_background("utterance", payload)
        else:
            self.audio_eval.write("utterance", payload)

    def put(self, kind, value):
        self.events.put_nowait((kind, value))
        if self.worker is None or self.worker.done():
            self.worker = asyncio.create_task(self.process())

    def has_pending_speech(self) -> bool:
        with self._gate_lock:
            gate_open = self.gate.state == "open"
        if gate_open or self.current is not None or self.finishing is not None:
            return True
        return any(kind in _SPEECH_EVENT_KINDS for kind, _ in getattr(self.events, "_queue", ()))

    def flush_for_pause(self) -> bool:
        """Close any open gate and finalize an in-flight idle utterance while muting.

        Returns True when a candidate utterance remains to finalize (or is already
        finalizing), False when completely silent/idle.
        """
        close_metrics: dict = {}
        with self._gate_lock:
            self._gate_epoch += 1
            gate_open = self.gate.state == "open"
            if gate_open and self.audio_eval:
                close_metrics = self.gate.last_utterance_metrics()
            self.gate.reset()
            self.calibrate = True
        if gate_open:
            self.put("flush", ("flush", close_metrics))
            return True
        queued = list(getattr(self.events, "_queue", ()))
        has_speech_events = any(kind in _SPEECH_EVENT_KINDS for kind, _ in queued)
        has_close_or_flush = any(kind in ("close", "flush") for kind, _ in queued)
        if (
            (self.current is not None or any(kind in ("begin", "open", "audio") for kind, _ in queued))
            and not has_close_or_flush
            and self.finishing is None
        ):
            self.put("flush", ("flush", close_metrics))
            return True
        return bool(has_speech_events or self.current is not None or self.finishing is not None)

    def flush(self):
        if self.gate.state == "open":
            closed_uid = self.gate.utterance_id
            self.gate.close_utterance()
            self.put("flush", ("flush", self.gate.last_utterance_metrics() if self.audio_eval else {}))
            if (
                self.finishing is not None
                and self.finishing.busy
                and self.finishing.awaiting_asr
                and int(self.finishing.key[1]) != closed_uid
            ):
                self._supersede_finishing("superseded")

    def _supersede_finishing(self, reason: str = "superseded") -> None:
        """Retire a COMMITTED busy utterance still stuck in local ASR when a newer utterance finishes."""
        f, self.finishing = self.finishing, None
        if f is None:
            return
        self._evaluate(f, "discarded", "cancelled")
        self.agent._skip_speech(f.replay_id, "superseded" if reason == "superseded" else "cancelled")
        if f.probe and not f.probe.done():
            f.probe.cancel()
        if f.verification and not f.verification.done():
            f.verification.cancel()
        if f.preview and not f.preview.done():
            f.preview.cancel()
        if f is self.owner:
            self.retire(reason)
        self.release(f)
        if self.worker and not self.worker.done():
            self.worker.cancel()
            self.cleanup.add(self.worker)
            self.worker.add_done_callback(self.cleanup.discard)
            self.worker = None
        if not self.events.empty():
            self.worker = asyncio.create_task(self.process())

    def _hold(self, c, *, probe=None):
        uid = int(c.key[1])
        if c.busy and uid not in self.holds:
            self.agent._speech_ready.clear()
            self.holds[uid] = probe or asyncio.create_task(self._bound_hold(c))

    def _decide(self, c, text):
        a = self.agent
        return self.arbiter.decide(
            text,
            is_busy=c.busy,
            has_active_goal=a._has_resumable_goal(),
            pending_ask_options=a._pending_ask_options,
            epoch=self.epoch,
            speech_ts=c.onset,
            frame_ts=self.frame_ts(),
        )

    def _can_interrupt(self, c):
        a = self.agent
        return (
            not c.early_interrupt
            and not c.blocked
            and (a._busy or a._has_queued_task())
            and self.speaker.can_dispatch_action(*c.key)
            and not a._authority_block_reason(c.authority)
        )

    def _resolve_hold(self, c, text):
        if self.current is not c or c.eou.state == EOUState.COMMITTED:
            # finish() owns the final verdict and release after commitment.
            return
        if self._can_interrupt(c):
            decision = self._decide(c, text or "")
            if text is None or decision.cancel_inflight_step:
                c.early_interrupt = "stop" if decision.clear_mailbox else "barge_in"
                self.keep_live_connection = (
                    self.agent._busy and decision.force_steering and decision.keep_live_connection
                )
                self.agent._interrupt_for_voice(stop=decision.clear_mailbox)
        self.release(c)

    async def _bound_hold(self, c):
        await asyncio.sleep(_ONSET_HOLD_S)
        c.onset_hold_expired = True
        if (
            self.finishing is c
            or c.finalizing
            or (self.current is c and c.eou.state == EOUState.COMMITTED and not c.blocked)
        ):
            # finish() already owns the bounded final transcription and release.
            return
        if c.blocked or self.current is not c or not self._can_interrupt(c):
            self.release(c)
            return

        # Resuming speech cancels the EOU probe, never this onset snapshot.
        snapshot = asyncio.create_task(self.transcribe(bytes(c.eou.pcm_buf)))
        self._resolve_hold(c, await _await_probe_bounded(snapshot, ARBITER_PROBE_WAIT_S))

    def release(self, c):
        if c:
            owner = self.holds.pop(int(c.key[1]), None)
            if owner and owner is not asyncio.current_task():
                owner.cancel()
        if not self.holds:
            self.agent._speech_ready.set()

    def voice_owner(self, speech: Speech, *, prestreamed: bool) -> Callable[[bool], bool]:
        """Bind a concurrent answer to the active speech and its transport generation."""
        transport, epoch, key = self.transport, self.wire_epoch, speech.key
        session, speech_epoch = self.agent.s, self.epoch
        session_id, owner = session.voice_session_id, session.owner
        owns_turn = transport.voice_owner(epoch, int(key[1]))

        def owns(retired: bool) -> bool:
            return (
                not self._closed
                and self.agent.s is session
                and session.voice_session_id == session_id
                and session.owner == owner
                and self.epoch == speech_epoch
                and self.active is speech
                and speech.key == key
                and self.transport is transport
                and transport._adapter is self.agent.adapter
                and self.wire_epoch == epoch + int(retired)
                and self.owner is (speech if prestreamed and not retired else None)
                and owns_turn(retired)
            )

        return owns

    async def clear_active_audio(self):
        """Clear pre-streamed uncommitted audio on the active turn without tearing down the warm WS."""
        epoch = self.wire_epoch
        self.transport.mark_cancelled(epoch, clear_audio=True)
        self.wire_epoch += 1
        c = self.active
        self.owner = None
        self.agent.context.previewing = False
        await self.transport.clear_uncommitted_audio(epoch)
        if c is not None:
            if c.preview:
                await asyncio.gather(c.preview, return_exceptions=True)
                c.preview = None
            c.sent = 0

    def retire(self, reason, *, preserve_goal: bool = True):
        _log.info("duplex_retire reason=%s epoch=%s wire_epoch=%s", reason, self.epoch, self.wire_epoch)
        transport, epoch = self.transport, self.wire_epoch
        transport.mark_cancelled(epoch)
        self.wire_epoch += 1
        owner, self.owner = self.owner, None
        previews: list[asyncio.Task] = []
        seen_previews: set[int] = set()
        for cand in (owner, self.current, self.finishing, self.active):
            if cand is not None:
                p = getattr(cand, "preview", None)
                if p is not None and id(p) not in seen_previews:
                    seen_previews.add(id(p))
                    previews.append(p)
                    # A completed prediction has vacated the transport slot.
                    # Only its actual socket can contain those conversation items.
                    self._pending_preview_ws = getattr(cand, "preview_ws", getattr(self.agent.adapter, "_ws", None))
        pending_tasks = getattr(self, "_pending_preview_tasks", None)
        if pending_tasks is None:
            pending_tasks = set()
            self._pending_preview_tasks = pending_tasks
        for p in previews:
            pending_tasks.add(p)
        self.agent.context.previewing = False

        async def cancel():
            await transport.cancel(epoch, reason)
            to_await = list(pending_tasks) if pending_tasks else list(previews)
            if to_await:
                await asyncio.gather(*to_await, return_exceptions=True)
                for p in to_await:
                    pending_tasks.discard(p)
            # Completed predictions already left the transport slot.
            # Drop their remote conversation items before reuse even across back-to-back retires.
            if self.wire_epoch == epoch + 1 and getattr(self, "_pending_preview_ws", None) is not None:
                ws, self._pending_preview_ws = self._pending_preview_ws, None
                keep_goal = (
                    preserve_goal and not self.agent._memory_revoked and not getattr(self.agent, "_closed", False)
                )
                if self.agent.adapter._ws is ws and getattr(self.agent.adapter, "_handshake_ws", None) is None:
                    await self.agent.adapter.retire_socket(abort=True, preserve_goal=keep_goal)

        task = asyncio.create_task(cancel())
        self.cleanup.add(task)
        task.add_done_callback(self.cleanup.discard)
        return task

    def reset_candidate(self, reason, *, preserve_goal: bool = True, include_finishing: bool = True):
        if self.finishing is not None and not include_finishing:
            # Preserve an already-COMMITTED utterance finishing ASR/speaker verify;
            # only drop any queued events behind it and any unstarted current candidate.
            while not self.events.empty():
                kind, value = self.events.get_nowait()
                self.events.task_done()
                if kind == "begin":
                    self.release(value)
                    if self.audio_eval:
                        self._evaluate(value, "discarded", "cancelled")
                elif self.audio_eval and kind == "eval":
                    ekind, edata = value
                    if hasattr(self.audio_eval, "write_background"):
                        self.audio_eval.write_background(ekind, edata)
                    else:
                        self.audio_eval.write(ekind, edata)
            c, self.current = self.current, None
            if c:
                self._evaluate(c, "discarded", "cancelled")
                self.agent._skip_speech(c.replay_id, "superseded" if reason == "superseded" else "cancelled")
                if c.probe:
                    c.probe.cancel()
                if c.verification:
                    c.verification.cancel()
                if c.preview and not c.preview.done():
                    c.preview.cancel()
                if c is self.owner:
                    self.retire(reason, preserve_goal=preserve_goal)
                self.release(c)
            self.release(None)
            return
        if self.worker and not self.worker.done():
            self.worker.cancel()
            self.cleanup.add(self.worker)
            self.worker.add_done_callback(self.cleanup.discard)
            self.worker = None
        # A gate can open just before cancellation, before process() sees begin.
        if self.audio_eval:
            while not self.events.empty():
                kind, value = self.events.get_nowait()
                self.events.task_done()
                if kind == "begin":
                    self._evaluate(value, "discarded", "cancelled")
                elif kind == "eval":
                    ekind, edata = value
                    if hasattr(self.audio_eval, "write_background"):
                        self.audio_eval.write_background(ekind, edata)
                    else:
                        self.audio_eval.write(ekind, edata)
        self.events = asyncio.Queue()
        c, self.current = self.current, None
        f, self.finishing = self.finishing, None
        for cand in (c, f):
            if cand:
                self._evaluate(cand, "discarded", "cancelled")
                self.agent._skip_speech(cand.replay_id, "superseded" if reason == "superseded" else "cancelled")
                if cand.probe:
                    cand.probe.cancel()
                if cand.verification:
                    cand.verification.cancel()
                if cand.preview and not cand.preview.done():
                    cand.preview.cancel()
                if cand is self.owner:
                    self.retire(reason, preserve_goal=preserve_goal)
        for owner in self.holds.values():
            owner.cancel()
        self.holds.clear()
        self.release(None)

    def reset(self, *, takeover=False, preserve_goal: bool = True):
        self.keep_live_connection = False
        self.reset_gate()
        previous = self.wire_epoch
        self.reset_candidate("reset", preserve_goal=preserve_goal, include_finishing=True)
        self.epoch += 1
        self.rebind = takeover
        if not takeover:
            self.mailbox.clear_stale(self.epoch)
        if previous == self.wire_epoch:
            self.retire("cancelled", preserve_goal=preserve_goal)

    async def close(self):
        self._closed = True
        self.speaker.end_call()
        with self._gate_lock:
            self._gate_epoch += 1
            if self.audio_eval:
                self.gate.close_intervals()
        self._window(via_events=False)
        self.reset()
        disc, self.disconnect = self.disconnect, None
        if disc is not None and disc is not asyncio.current_task():
            if not disc.done():
                disc.cancel()
            await asyncio.gather(disc, return_exceptions=True)
        await asyncio.gather(*self.cleanup, return_exceptions=True)
        await self.transport.close()
        draining, self.draining = self.draining, None
        if draining is not None:
            if not draining.done():
                draining.cancel()
            await asyncio.gather(draining, return_exceptions=True)
        executor, self._gate_executor = self._gate_executor, None
        if executor is not None:
            with suppress(Exception):
                await asyncio.to_thread(executor.shutdown, wait=True, cancel_futures=True)
        if self.audio_eval and hasattr(self.audio_eval, "aclose"):
            await self.audio_eval.aclose()

    def _verification_done(self, queue, c, task):
        try:
            if not task.cancelled():
                if self.current is c and queue is self.events:
                    self.put("speaker", (c, task))
                else:
                    exc = task.exception()
                    if exc is not None:
                        _log.warning(
                            "duplex_discarded_verification_failed key=%s exc_type=%s err=%s",
                            c.key,
                            type(exc).__name__,
                            redact_provider_text(error_text(exc, limit=256))[:200],
                        )
        finally:
            queue.task_done()

    async def process(self):
        queue = self.events
        my_worker = asyncio.current_task()
        while queue is self.events and self.worker is my_worker and not queue.empty():
            kind, value = queue.get_nowait()
            verification = None
            try:
                if kind == "eval":
                    if self.audio_eval:
                        ekind, edata = value
                        if hasattr(self.audio_eval, "write_async"):
                            await self.audio_eval.write_async(ekind, edata)
                        else:
                            self.audio_eval.write(ekind, edata)
                elif kind == "begin":
                    if value.early_interrupt:
                        # A prior segment can have queued its turn since feed().
                        self.agent._discard_queued_turns("superseded")
                    self.current = value
                    self.speaker.begin_utterance(*value.key)
                elif kind == "speaker":
                    candidate, task = value
                    if candidate is self.current:
                        candidate.verification = None
                        result = task.result()
                        if result == "cancel_to_closed":
                            await self.discard(candidate, "speaker_rejected")
                        elif self.speaker.state.reason == "borderline_deferred":
                            self.release(candidate)
                        elif result == "verified":
                            if not candidate.onset_hold_expired:
                                self._hold(candidate)
                            if not candidate.sent:
                                await self._stream_audio(candidate)
                    elif not task.cancelled():
                        exc = task.exception()
                        if exc is not None:
                            _log.warning(
                                "duplex_discarded_verification_failed key=%s exc_type=%s err=%s",
                                candidate.key,
                                type(exc).__name__,
                                redact_provider_text(error_text(exc, limit=256))[:200],
                            )
                elif (c := self.current) is not None:
                    if kind == "probe":
                        candidate, token, text = value
                        if candidate is c and token == c.eou.utterance_id:
                            c.transcript = text
                            if result := c.eou.on_semantic_probe(
                                token,
                                evaluate_semantic_closure(text or "", default_ms=c.eou.default_silence_ms),
                            ):
                                c.released = result[0].released_actions
                                await self.finish(c)
                    elif kind in ("flush", "close"):
                        c.close_reason, c.metrics = value
                        if c.close_reason == "steady":
                            await self.discard(c, "steady")
                        else:
                            await self.finish(c)
                    else:
                        verification = await self.audio(c, *value)
            except Exception as exc:
                _log.warning(
                    "duplex_process_error kind=%s exc_type=%s err=%s",
                    kind,
                    type(exc).__name__,
                    redact_provider_text(error_text(exc, limit=256))[:200],
                )
                self.agent.stats["last_error"] = type(exc).__name__
                rcvd = getattr(exc, "rcvd", None)
                resp = getattr(exc, "response", None)
                ws_code = (
                    getattr(rcvd, "code", None)
                    or getattr(resp, "status_code", None)
                    or getattr(exc, "status_code", None)
                )
                self.agent._emit_diag_trace(
                    turn=self.agent.stats["turns"],
                    step=0,
                    idx=0,
                    ev="step",
                    **{"in": "voice"},
                    mode=self.agent.s.mode,
                    ctrl="failed",
                    rcpt=["error"],
                    err=type(exc).__name__,
                    **({"code": int(ws_code)} if isinstance(ws_code, int) else {}),
                )
                target = self.current or self.finishing
                if target is not None:
                    await self.discard(target, "audio_error")
                message = hosted_error(exc) if self.agent._hosted else direct_error(exc)
                await self.agent._emit_reply(message, text_input=False)
                self.report_dial_failure(exc)
            finally:
                if verification is None:
                    queue.task_done()
                else:
                    # The threshold frame remains unfinished for join(), but later frames can flow.
                    verification.add_done_callback(partial(self._verification_done, queue, c))
        if queue is self.events and self.worker is my_worker and not self.has_pending_speech():
            self.agent._should_retire_paused()

    def record_voice(self, c, pcm):
        if self.agent.replay:
            remaining = (self.gate.sample_pos - c.sample_end) * 2
            c.replay_id = self.agent.replay.voice(pcm, c.seq, remaining_bytes=remaining)

    async def discard(self, c, reason):
        self._evaluate(c, "discarded", reason)
        if reason == "speaker_rejected":
            spk = self.speaker.state
            matched = spk.epoch == c.key[0] and spk.utterance_id == c.key[1]
            spk_reason = spk.reason if matched and spk.reason else "other"
            spk_sim = round(float(spk.similarity), 3) if matched and spk.similarity is not None else None
            self.agent._trace(
                "speaker_rejected",
                reason=spk_reason,
                voiced_ms=c.eou.voiced_ms,
                **({"similarity": spk_sim} if spk_sim is not None else {}),
            )
            self.agent._emit_diag_trace(
                ev="speaker_rejected",
                **{"in": "voice"},
                mode=self.agent.s.mode,
                voiced_ms=c.eou.voiced_ms,
                speaker_reason=spk_reason,
                **({"speaker_similarity": spk_sim} if spk_sim is not None else {}),
            )
        if self.current is not c and self.finishing is not c:
            return
        skip_reason = reason if reason in ("frame_held", "sharing_disabled", "scope_changed") else "cancelled"
        self.agent._skip_speech(c.replay_id, skip_reason)
        if c.probe:
            c.probe.cancel()
        if c.verification:
            c.verification.cancel()
        if c.preview and not c.preview.done():
            c.preview.cancel()
        if self.gate.utterance_id == int(c.key[1]):
            self.gate.close_utterance()
        if self.current is c:
            self.current = None
        if self.finishing is c:
            self.finishing = None
        self.release(c)
        if self.owner is c or (not c.busy and self.owner is None):
            await self.retire(reason)

    async def transcribe(self, pcm, *, timeout_s=2):
        try:
            if self.recognizer is None:
                if not self.has_bundled_speech():
                    return None
                self.recognizer = local_speech.LocalTranscription(local_speech.BUNDLED_DEFAULT)
            async with asyncio.timeout(timeout_s):
                return await self.recognizer.transcribe(pcm, 16000)
        except Exception:
            self.agent._trace("local_transcription_unavailable")
            return None

    async def probe(self, c, token, pcm):
        # After the onset verdict a pause can hold only for its own ASR.
        owns_hold = self.holds.get(int(c.key[1])) is asyncio.current_task()
        if owns_hold:
            text = await _await_probe_bounded(asyncio.create_task(self.transcribe(pcm)), ARBITER_PROBE_WAIT_S)
        else:
            text = await self.transcribe(pcm)
        if self.current is c and c.eou.utterance_id == token:
            if owns_hold:
                self._resolve_hold(c, text)
            self.put("probe", (c, token, text))
        return text

    async def _drain_before_send(self, timeout_s: float = _DRAIN_WAIT_TIMEOUT_S) -> None:
        draining = self.draining
        if draining is None:
            return
        try:
            async with asyncio.timeout(timeout_s):
                await asyncio.gather(asyncio.shield(draining), return_exceptions=True)
        except TimeoutError:
            _log.warning("duplex_drain_timeout timeout_s=%.2f", timeout_s)
            await self.retire("drain_timeout")
            if not draining.done():
                draining.cancel()
            await asyncio.gather(draining, return_exceptions=True)
        finally:
            if self.draining is draining:
                self.draining = None

    def _can_live_connect(self, c):
        a = self.agent
        return (
            a.stream_audio_live
            and self.native_stream
            and not c.busy
            and not c.preview
            and a.s.ring.newest() is not None
            and not a.s.frame_hold()
        )

    def prepare_text(self, authority, frame: Frame) -> int | None:
        """Reserve one cold, mic-off text turn. Voice prewarm may send session instructions."""
        a = self.agent
        adapter = a.adapter
        if (
            not self.native_stream
            or type(adapter) is not QwenRealtimeAdapter
            or a.stream_audio_live
            or self.active
            or self.owner
            or self.draining
            or self.cleanup
            or not isinstance(self.transport, LazyTransport)
            or self.transport._adapter is not adapter
            or not self.transport.can_prewarm
            or adapter._handshake_ws is not None
            or adapter._session_lock.locked()
        ):
            return None
        owner = asyncio.current_task()
        session_id = a.s.voice_session_id
        generation = a.context.revoke_generation

        def allowed():
            # A retired request can no longer report an error to the current
            # client. Keep cancellation separate from a real scope change.
            if (
                a._active_turn is not owner
                or a.s._qwen_text_agent is not a
                or a.s.live is not None
                or a.adapter is not adapter
                or a.s._closed
                or a._closed
                or a.s.stopping
                or a._cancel_event.is_set()
            ):
                raise asyncio.CancelledError
            return (
                a.context.revoke_generation == generation
                and a.s.voice_session_id == session_id
                and a.s.owner is True
                and not a.s._pending_confirms
                and a._effective_pending_confirm() is None
                and not a._memory_revoked
                and not a._last_takeover_scope
                and not a._turn_block_reason(authority)
                and a.s.capture_mode == "screen"
                and a.s._frame_ready(frame, a.s._fresh_cutoff)
            )

        if not allowed():
            return None
        self.authority = authority
        self.wire_epoch += 1
        self.transport.prepare_text(self.wire_epoch, allowed)
        return self.wire_epoch

    def _prewarm(self, c):
        # A verified short reply may be handled locally without ever owning a turn.
        if (
            not c.sent
            and not self.agent._busy
            and self.owner is None
            and not self.draining
            and not self.cleanup
            and self._can_live_connect(c)
            and c.authorized()
            and self.transport.can_prewarm
        ):
            self.authority = c.authority
            self.transport.prewarm(self.wire_epoch, int(c.key[1]))

    async def send(self, c, data):
        if not c.sent and self.owner is not c:
            await self._drain_before_send()
            if self.cleanup:
                await asyncio.gather(*self.cleanup, return_exceptions=True)
            self.wire_epoch += 1
            self.authority, self.owner = c.authority, c
        await self.transport.send(self.wire_epoch, int(c.key[1]), c.sent // 2, data)
        c.sent += len(data)
        self.agent.stats["live_audio_chunks_sent"] += 1

    async def audio(self, c, event, seq):
        c.seq = seq
        c.sample_end = event.sample_end
        voiced = not event.silent_ms
        if voiced:
            c.transcript = None
            if c.probe:
                if self.holds.get(int(c.key[1])) is c.probe:
                    self.release(c)
                else:
                    c.probe.cancel()
                c.probe = None
        actions = c.eou.on_frame(
            voiced=voiced,
            chunk_ms=len(event.pcm16) // 32,
            preroll_ms=len(event.pcm16) // 32 - 100 if event.kind == "open" else 0,
            pcm_chunk=event.pcm16,
            now_ts=c.onset,
            epoch=c.key[0],
            frame_ts=self.frame_ts(),
        )
        if c.preview and any(action.kind == "cancel_speculation_and_merge" for action in actions):
            await self.retire("cancel_speculation_and_merge")
            c.preview = None
            c.sent = 0
        # Only the last five onset packets are confirmed speech. Preserve earlier
        # pre-roll for upload, but do not count it towards verification.
        prefix = event.pcm16[:-3200]
        if prefix:
            await self.speaker.feed_16k(*c.key, prefix, voiced=False)
        previous = self.speaker.state
        result = await self.speaker.feed_16k(*c.key, event.pcm16[-3200:], voiced=voiced, background=True)
        if result == "cancel_to_closed":
            await self.discard(c, "speaker_rejected")
            return
        verification = None
        if isinstance(result, asyncio.Task):
            c.verification = verification = result
        elif self.speaker.state.reason == "borderline_deferred" and not previous.reason:
            # The lock will retry at the endpoint. This candidate has no
            # authority over the independently verified task in the meantime.
            self.release(c)
        elif result == "verified" and not previous.verified:
            if not c.onset_hold_expired:
                self._hold(c)
        await self._stream_audio(c, event.pcm16)
        if c.blocked:
            return verification
        for action in actions:
            if action.kind == "probe_asr":
                if self._has_local_recognizer():
                    c.probe = asyncio.create_task(self.probe(c, action.utterance_id, action.pcm16))
                    if self._can_interrupt(c):
                        self._hold(c, probe=c.probe)
                else:
                    self.put("probe", (c, action.utterance_id, None))
            elif action.kind == "start_speculation" and c.eou.state != EOUState.COMMITTED:
                if c.sent and self.speaker.can_dispatch_action(*c.key):
                    self.preview(c)
            elif action.kind == "commit_utterance":
                c.released = action.released_actions
                await self.finish(c)
        return verification

    async def _stream_audio(self, c, packet=b""):
        a = self.agent
        # Stop speculative work, but keep the utterance intact until endpointing.
        if reason := c.blocked or a._authority_block_reason(c.authority):
            c.blocked = reason
            if self.owner is c:
                await self.retire(reason)
                c.sent = 0
                c.preview = None
            return
        if self._can_live_connect(c) and self.speaker.can_upload(*c.key):
            data = packet if c.sent else self.speaker.take_buffered_audio(*c.key) or packet
            if len(c.eou.pcm_buf) != c.sent + len(data):
                data = bytes(c.eou.pcm_buf[c.sent :])
            await self.send(c, data)

    def preview(self, c):
        a = self.agent
        frame = a.s.ring.newest()
        if (
            not frame
            or frame.meta.get("discarded")
            or a.s.frame_hold(frame)
            or a._unconfirmed
            or a._inspect_next_turn
            or a._voice_question
            or a._pending_confirm is not None
        ):
            return
        c.frame = frame
        c.preview_ws = getattr(getattr(a, "adapter", None), "_ws", None)
        c.preview_t0 = time.monotonic()
        c.preview_session_t = a.s.clock.now()
        c.preview_submit_t = None
        c.preview_first_tok_t = None
        c.preview_consumed = False
        a.context.begin_voice(
            continuing=bool(
                getattr(c, "busy", False)
                or getattr(c, "steering", False)
                or a._checkpoint_paused
                or a._takeover_paused
                or a._pending_ask_options
            )
        )
        a.context.previewing = True
        outputs = []
        epoch, pcm = self.wire_epoch, bytes(c.eou.pcm_buf)
        interrupt_seq = getattr(a, "_interrupt_seq", 0)
        was_cancelled = a._cancel_event.is_set()
        # Custom adapters can request a standalone preview outside the live audio lane.
        standalone = not self.native_stream and self.current is None

        def hold(delta):
            if c.preview_first_tok_t is None:
                c.preview_first_tok_t = time.monotonic()
            if not c.eou.hold_mutating_action(delta):
                outputs.append(delta)

        async def predict():
            displays = getattr(a.s, "displays", None)
            has_displays = isinstance(displays, dict) and bool(displays)
            if (
                has_displays
                and not frame.meta.get("meta_received")
                and not frame.meta.get("discarded")
                and hasattr(a.s, "wait_for_frame_meta")
            ):
                await a.s.wait_for_frame_meta(frame)
            off_display = bool(
                has_displays and frame.meta.get("meta_received") and frame.meta.get("display") not in displays
            )
            if frame.meta.get("discarded") or off_display or a.s.frame_hold(frame) is not None:
                if c.preview is asyncio.current_task():
                    c.preview = None
                if c.frame is frame:
                    c.frame = None
                active_preview = self.current.preview if self.current is not None else None
                if active_preview is None or active_preview.done():
                    a.context.previewing = False
                return outputs
            options = dict(
                frame_ts=frame.t,
                seq=frame.seq,
                tier="cruise",
                budget_tokens=a.cruise_budget,
                max_bytes=REALTIME_MAX_IMAGE_BYTES,
            )
            scaled = passthrough_jpeg(frame.jpeg, frame.width, frame.height, **options)
            if scaled is None:
                scaled = await a._run_vision(scale_frame, frame.jpeg, **options)
            # finish() clears current while the same committed speech still owns
            # the prestreamed audio. Keep that prefix instead of appending the quiet tail.
            finalized = self.owner is c and c.eou.state == EOUState.COMMITTED
            stale = self.current is not c and not (self.current is None and (standalone or finalized))
            off_display = bool(
                has_displays and frame.meta.get("meta_received") and frame.meta.get("display") not in displays
            )
            cancelled_since = (
                a._closed
                or getattr(a, "_interrupt_seq", interrupt_seq) != interrupt_seq
                or (not was_cancelled and a._cancel_event.is_set())
                or bool(frame.meta.get("discarded"))
                or off_display
                or a.s.frame_hold(frame) is not None
            )
            if stale or epoch != self.wire_epoch or cancelled_since:
                # A finalized utterance must still be able to stream without a prediction.
                if c.preview is asyncio.current_task():
                    c.preview = None
                if c.frame is frame and (frame.meta.get("discarded") or off_display):
                    c.frame = None
                active_preview = self.current.preview if self.current is not None else None
                if active_preview is None or active_preview.done():
                    a.context.previewing = False
                return outputs
            c.preview_submit_t = time.monotonic()
            preview_tracked = (
                a._begin_frame_upload(frame, duplex_epoch=epoch) if hasattr(a, "_begin_frame_upload") else []
            )
            try:
                await self.transport.commit(epoch, int(c.key[1]), audio_pcm=pcm, frame=scaled, on_delta=hold)
                c.preview_ws = getattr(a.adapter, "_ws", None)
            finally:
                still_owner_epoch = epoch == self.wire_epoch and not getattr(a, "_closed", False)
                if preview_tracked and hasattr(a, "_end_frame_upload"):
                    a._end_frame_upload(preview_tracked, record=still_owner_epoch)
                elif still_owner_epoch and hasattr(a, "_record_uploaded_frame"):
                    a._record_uploaded_frame(getattr(a.adapter, "_ws", None), frame)
                if still_owner_epoch and frame.meta.get("discarded"):
                    cur_ws = getattr(a.adapter, "_ws", None)
                    if cur_ws is not None and hasattr(a, "_retire_poisoned_ws"):
                        a._retire_poisoned_ws(cur_ws)
            return outputs

        c.preview = asyncio.create_task(predict())

    async def finish(self, c):
        a = self.agent
        c.finalizing = True
        try:
            self._hold(c)
            if self.gate.utterance_id == int(c.key[1]):
                self.gate.close_utterance()
            if c.eou.state != EOUState.COMMITTED:
                c.released = c.eou.commit().released_actions
            # Move COMMITTED speech out of `self.current` into the dedicated finalizing slot
            # so an ambient-noise "open" cannot overwrite or cancel it while ASR/speaker-verify runs.
            if self.current is c:
                self.current = None
            self.finishing = c
            pcm = bytes(c.eou.pcm_buf)
            self.record_voice(c, pcm)
            paused_resume_eligible = bool(
                a._checkpoint_paused or a._takeover_paused or getattr(a, "_pending_confirm", None) is not None
            )
            duration_s = c.eou.voiced_ms / 1000
            arbitrate = not self.speaker.too_short(*c.key) and (
                c.busy or self.rebind or paused_resume_eligible or getattr(a.s, "awaiting_resume_reply", False)
            )
            check_stop = self.speaker.can_fast_stop(*c.key, duration_s=duration_s)
            paused_flush = c.close_reason == "flush" and a._audio_paused
            wait_s = ARBITER_PROBE_WAIT_S if arbitrate else IDLE_PROBE_WAIT_S
            if c.probe:
                if (
                    c.probe.done()
                    or arbitrate
                    or check_stop
                    or paused_flush
                    or self.speaker.state.status != "collecting"
                ):
                    c.awaiting_asr = True
                    try:
                        c.transcript = await _await_probe_bounded(c.probe, wait_s)
                    finally:
                        c.awaiting_asr = False
                else:
                    c.probe.cancel()
            elif (arbitrate or check_stop or paused_flush) and self._has_local_recognizer():
                c.awaiting_asr = True
                try:
                    c.transcript = await self.transcribe(pcm, timeout_s=wait_s)
                finally:
                    c.awaiting_asr = False
            if self.finishing is not c:  # Cancelled during recognition.
                return
            text = c.transcript or ""
            fast = self.speaker.check_fast_stop(*c.key, text, duration_s=duration_s) == "fast_stop"
            if not fast:
                if await self.speaker.feed_16k(*c.key, b"", voiced=False, final=True) == "cancel_to_closed":
                    await self.discard(c, "speaker_rejected")
                    return
                if self.finishing is not c:
                    return
                # Snapshot the immutable verdict, retaining profile revocation checks
                # even when begin_utterance replaces the candidate on the live lock.
                c.permit = copy(self.speaker)
                if not c.authorized():
                    await self.discard(c, "speaker_rejected")
                    return
                if reason := a._authority_block_reason(c.authority) or c.blocked:
                    await self.discard(c, reason)
                    if (not c.busy or c.early_interrupt) and reason != "cancelled":
                        await a._reject_blocked(reason)
                    return
            self._evaluate(c, "finished", c.close_reason)
            decision = self._decide(c, text)
            if getattr(a.s, "awaiting_resume_reply", False) and not (fast or decision.clear_mailbox):
                # A takeover question needs new instructions. Never rebind old
                # queued speech or register an answer as steering before review.
                self.rebind = False
                self.mailbox.clear_stale(self.epoch)
                a._queue.put_nowait(("duplex", c))
                return
            if fast or decision.clear_mailbox:
                had_pending_confirm = a._pending_confirm is not None
                a._skip_speech(c.replay_id, "cancelled")
                self.finishing = None
                self.epoch += 1
                self.mailbox.clear_stale(self.epoch)
                if c.early_interrupt != "stop":
                    a._interrupt_for_voice(stop=True)
                if had_pending_confirm:
                    await a._emit_reply("已取消该操作。", text_input=False)
                if not a._audio_paused:
                    await a.s.label("Listening")
                await self.retire("abort", preserve_goal=False)
            elif c.transcript is not None and decision.branch == "absorb":
                a._skip_speech(c.replay_id, "filler")
                self.finishing = None
                if self.owner is c:
                    await self.retire("absorb")
                if decision.observer_reply_hint:
                    self.release(c)
                    await self.observer.progress(a.stats["commands_dispatched"])
            else:
                self._prewarm(c)
                resume_phrase = is_checkpoint_resume_phrase(text)
                resume = self.rebind and resume_phrase
                resume_paused = paused_resume_eligible and resume_phrase
                if self.rebind:
                    if resume:
                        self.mailbox.rebind_after_nack(self.frame_ts(), self.epoch)
                    else:
                        self.mailbox.clear_stale(self.epoch)
                    self.rebind = False
                # Unknown speech needs upstream ASR. Cancel before releasing the
                # dispatch hold, but only after the speaker and scope checks above.
                c.steering = decision.force_steering or resume or resume_paused
                if not c.early_interrupt and (decision.cancel_inflight_step or (c.busy and c.transcript is None)):
                    self.keep_live_connection = c.steering and decision.keep_live_connection
                    a._interrupt_for_voice()
                if decision.enqueue_mailbox:
                    self.mailbox.enqueue(
                        PendingSpeech(decision.anchor, text, pcm, decision.slot_key, "follow_up", speech=c)
                    )
                    a._queue.put_nowait(("mailbox", None))
                else:
                    a._queue.put_nowait(("duplex", c))
                if resume or (c.steering and decision.cancel_inflight_step):
                    a._queue.put_nowait(("mailbox", None))
        finally:
            c.finalizing = False
            if self.finishing is c:
                self.finishing = None
            if self.current is c:
                self.current = None
            self.release(c)

    async def prepare_preview(self, *, context_changed: bool = False):
        # Resolve speculation before binding the execution step to its frame.
        # stream() consumes the result (including any transport error) only
        # when the preview is still usable.
        c = self.active
        if not c or not c.preview:
            return
        latest = self.agent.s.ring.newest()
        if (
            not context_changed
            and latest
            and c.frame is not None
            and not c.frame.meta.get("discarded")
            and not latest.meta.get("discarded")
            and c.frame.jpeg == latest.jpeg
        ):
            await asyncio.wait([c.preview])
            latest = self.agent.s.ring.newest()
        if (
            context_changed
            or not latest
            or latest.meta.get("discarded")
            or c.frame is None
            or c.frame.meta.get("discarded")
            or self.agent.s.frame_hold(latest)
            or c.frame.jpeg != latest.jpeg
        ):
            await self.retire("context_changed" if context_changed else "frame_changed")
            c.preview = None
            c.preview_t0 = None
            c.preview_session_t = None
            c.preview_submit_t = None
            c.preview_first_tok_t = None
            c.preview_consumed = False
            c.released = ()
            c.sent = 0

    async def run(self, c):
        a = self.agent
        self.active = c
        a.context.previewing = False
        try:
            if not c.authorized() or a._authority_block_reason(c.authority):
                return
            note = ""
            if c.rebound_ts is not None:
                note = f"[接管后重新定位 frame_ts={c.rebound_ts}] 核对最新画面，不重放已派发操作。"
            if c.steering:
                a.context.steering = True
                is_paused_resume = (a._checkpoint_paused or a._takeover_paused) and is_checkpoint_resume_phrase(
                    c.transcript or ""
                )
                if not is_paused_resume:
                    a.context.record_user_intent(c.transcript, source="voice", force_steering=True, persist=False)
                    note = f"[语音纠正 frame_ts={self.frame_ts()}] {c.transcript}。核对最新画面，不重放已派发操作。"
            pcm = bytes(c.eou.pcm_buf)
            await a._run_utterance(
                pcm,
                note,
                interrupted=c.busy or c.steering or c.rebound_ts is not None,
                authority=c.authority,
                local_transcript=c.transcript or "",
                voiced_ms=c.eou.voiced_ms,
                speech=c.replay_id,
                audio_seq=c.seq,
                speech_cursor=a._cursor_from_pointer(),
                prestreamed_audio=bool(c.sent),
                utterance_started_at=c.created_mono,
            )
        finally:
            if self.active is c:
                a.context.steering = False
                self.active = None
            if self.owner is c:
                await self.retire("unfinished")

    async def stream(self, kwargs, authority):
        a = self.agent
        c = self.active
        pcm = kwargs["audio_pcm"]
        if self.cleanup:
            await asyncio.gather(*self.cleanup, return_exceptions=True)
        await self._drain_before_send()
        if not self.native_stream:
            await a.adapter.open(a.context.system_prompt)
            async for delta in a.adapter.stream_turn(**kwargs):
                yield delta
            return
        if c and pcm and c.preview:
            c.preview_consumed = True
            a.context.retire_previous_items = False
            try:
                outputs = await c.preview
                for delta in (*c.released, *outputs):
                    yield delta
            finally:
                a.context.previewing = False
                self.owner = None
            return
        prepared = kwargs.get("prepared_text_epoch")
        if prepared is not None:
            if prepared != self.wire_epoch or not self.transport.preparing_text(prepared):
                raise asyncio.CancelledError("text turn retired")
        elif not (c and pcm and self.owner is c):
            self.wire_epoch += 1
        self.authority, self.owner = authority, c
        epoch = self.wire_epoch
        uid = int(c.key[1]) if c else 0
        if pcm and not (c and c.sent):
            chunk_size = 65_536  # 64 KiB (~2s @ 16kHz PCM16), even-aligned for streaming backpressure
            try:
                for off in range(0, len(pcm), chunk_size):
                    part = pcm[off : off + chunk_size]
                    if off > 0:
                        await self.transport.wait_capacity(epoch, uid, len(part))
                    await self.transport.send(epoch, uid, off // 2, part)
            except BufferError:
                await self.retire("audio_backlog")
                raise
        tracked_frames = tuple(getattr(a, "_last_step_upload_frames", ()))
        queue: asyncio.Queue[str | None] = asyncio.Queue()

        def deliver(delta):
            # LazyTransport checks authority on receipt. The execution lane
            # checks again at dispatch, independently of the socket reader.
            if self.draining is not task and not a._cancel_event.is_set():
                queue.put_nowait(delta)

        async def generate():
            gen_tracked = (
                a._begin_frame_upload(*tracked_frames, duplex_epoch=epoch)
                if tracked_frames and hasattr(a, "_begin_frame_upload")
                else []
            )
            try:
                await self.transport.commit(
                    epoch,
                    uid,
                    audio_pcm=pcm,
                    frame=kwargs["frame"],
                    user_text=kwargs["user_text"]
                    or ("" if pcm else a.context.latest_turn_text() or "Inspect the latest screen and act."),
                    on_delta=deliver,
                )
            finally:
                still_owner_epoch = epoch == self.wire_epoch and not getattr(a, "_closed", False)
                if gen_tracked and hasattr(a, "_end_frame_upload"):
                    a._end_frame_upload(gen_tracked, record=still_owner_epoch)
                if still_owner_epoch and tracked_frames and any(f.meta.get("discarded") for f in tracked_frames):
                    cur_ws = getattr(a.adapter, "_ws", None)
                    if cur_ws is not None and hasattr(a, "_retire_poisoned_ws"):
                        a._retire_poisoned_ws(cur_ws)
                queue.put_nowait(None)

        task = asyncio.create_task(generate())
        try:
            while (delta := await queue.get()) is not None:
                if a._cancel_event.is_set() or epoch != self.wire_epoch:
                    return
                if task.done() and (task.cancelled() or task.exception() is not None):
                    break
                yield delta
            await task
        except TextScopeExpired:
            raise
        except PermissionError:
            # Let the caller report the precise scope change after the handshake.
            if not a._turn_block_reason(authority):
                raise
        finally:
            if task.done():
                # The consumer may have been cancelled with unread deltas.
                if not task.cancelled():
                    task.exception()
            elif self.keep_live_connection and a._cancel_event.is_set():
                # Discard the old tail before submitting a correction on this socket.
                prev_draining = self.draining
                if prev_draining is not None and prev_draining is not task and not prev_draining.done():
                    prev_draining.cancel()
                    self.cleanup.add(prev_draining)
                    prev_draining.add_done_callback(self._discard_cleanup)
                self.draining = task
                task.add_done_callback(_consume_task_result)
            else:
                cleanup = self.retire("interrupted")
                await asyncio.shield(asyncio.gather(cleanup, task, return_exceptions=True))
                if a._interrupt_reason == "voice_barge_in" and a._cancel_event.is_set() and not a._closed:
                    await a.s.label("Listening")
            if self.wire_epoch == epoch:
                self.owner = None
