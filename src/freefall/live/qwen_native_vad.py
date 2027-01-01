"""Thin local FireRedVAD onset gate + DashScope native `semantic_vad_ec` controller.

Keeps local responsibility strictly to:
1. Quiet-room zero-upload gating (FireRedVAD AudioGate onset + idle WS disconnect).
2. Optional on-device speaker lock (ERes2NetV2) before uploading or interrupting.
3. Screen frame synchronization (first frame immediately after initial audio append,
   plus <= 1 fps changed-frame updates while the user is still speaking).

Delegates speech recognition, utterance endpointing (EOU), backchannel/noise filtering,
and interruption turn-taking to Qwen3.8-Omni-Flash-Realtime (`semantic_vad_ec` +
internal `qwen3-asr-flash-realtime`), eliminating local SenseVoice probing and
hand-written EOU/arbiter regexes.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from copy import copy
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any, AsyncIterator, Callable

from websockets.exceptions import ConnectionClosed

from freefall.live.speaker_lock import SpeakerExecutionLock
from freefall.redact import error_text, redact_provider_text
from freefall.stardive.adapters.base import TurnTelemetry
from freefall.stardive.adapters.qwen_realtime import (
    GatewayRefusal,
    HostedError,
    QwenRealtimeAdapter,
    _sanitize_pinned_voice_transcript,
    direct_error,
    hosted_error,
    is_fatal_hosted_error,
    normalize_native_vad,
)
from freefall.stardive.audio import CHUNK_BYTES
from freefall.stardive.audio_gate import DEFAULT_PRODUCTION_MAX_UTTERANCE_MS, AudioGate
from freefall.stardive.progress import _screen_changed
from freefall.stardive.vision import (
    REALTIME_MAX_IMAGE_BYTES,
    ScaledFrame,
    frame_tile_grid_luma,
    frame_tile_grid_rgb,
    passthrough_jpeg,
    scale_frame,
)
from freefall.types import Frame

if TYPE_CHECKING:
    from freefall.live.qwen_direct import QwenDirectLiveAgent

_log = logging.getLogger(__name__)

# Generous local silence ceiling so local FireRedVAD never truncates natural pauses
# while DashScope `semantic_vad_ec` owns end-of-utterance detection.
NATIVE_VAD_GATE_SILENCE_MS = 6_000
# If server `semantic_vad_ec` ignores a cough/noise (no speech_started), stop uploading
# and clear the audio buffer after this much continuous local silence.
NATIVE_VAD_UNSTARTED_SILENCE_MS = 3_500
# Hard escape if server emitted speech_started but never emitted speech_stopped.
NATIVE_VAD_STARTED_SILENCE_MS = 6_000
# Batch 100 ms (5 x 20 ms = 3,200 B @ 16 kHz PCM16) per WS append for low latency without flooding.
AUDIO_BATCH_BYTES = CHUNK_BYTES * 5
# DashScope recommends <= 1 fps image updates while speaking.
FRAME_SYNC_MIN_INTERVAL_S = 1.0
# Cap total `input_image_buffer.append` frames per single utterance (initial + up to 2 meaningful updates)
# so ambient video/animation during a long spoken prompt cannot flood server image tokens.
MAX_SPEECH_SYNC_FRAMES = 3
# Require sustained speech beyond the 100 ms local onset before interrupting an active task,
# blocking brief clicks/coughs while preserving crisp single-syllable stops like "停!".
BARGE_IN_MIN_VOICED_MS = 160
# Discard sub-threshold busy noise bursts once continuous local silence exceeds this window.
BARGE_IN_NOISE_CANCEL_SILENCE_MS = 240
# Short trailing silence padded only on explicit flush/short-speaker-lock completion so
# server VAD can finalize cleanly when mic input ends abruptly.
FLUSH_TRAILING_SILENCE_BYTES = CHUNK_BYTES * 45  # 900 ms @ 16 kHz PCM16
_GATE_ERROR_EMIT_COOLDOWN_S = 5.0
_ERROR_REPLY_COOLDOWN_S = 10.0
_BLOCKED_REJECT_COOLDOWN_S = 5.0
_SHORT_SPEAKER_FINALIZE_SILENCE_MS = 650
_BARGE_IN_WAIT_TIMEOUT_S = 1.5
_ZERO_SE_FRAGMENT_MAX_AGE_S = 6.0
_NATIVE_SPEECH_EVENT_KINDS = frozenset({"begin", "open", "audio", "close", "flush", "speaker"})
_BARGE_IN_ANCHOR = (
    "[VOICE BARGE-IN: User interrupted an ongoing task. Listen carefully to the new audio. "
    "If the user asked to stop or cancel, reply with `done 已停止` and perform no desktop actions. "
    "If the user corrected or redirected the task, check the latest screen and adjust without "
    "repeating already-dispatched actions. Ignore pure noise or meaningless fillers.]"
)


def _consume_task_result(task: asyncio.Task[Any]) -> None:
    if not task.cancelled():
        with suppress(Exception):
            task.exception()


def _safe_exc_summary(exc: BaseException) -> str:
    """Summarize exceptions for logs without echoing raw WS close reason strings."""
    if isinstance(exc, ConnectionClosed):
        code = exc.rcvd.code if exc.rcvd else None
        return f"ws_code={code}"
    return redact_provider_text(error_text(exc, limit=256))[:200]


def _is_retryable_warm_drop(exc: BaseException) -> bool:
    """Return True for transient transport drops eligible for a single warm-socket retry."""
    if isinstance(exc, (GatewayRefusal, HostedError)):
        return False
    if is_fatal_hosted_error(exc):
        return False
    if isinstance(exc, ConnectionClosed) and exc.rcvd and exc.rcvd.code == 4429:
        return False
    return isinstance(exc, (ConnectionClosed, ConnectionError, TimeoutError, OSError))


def _frame_visually_unchanged_for_speech_sync(prev: Frame, cand: Frame) -> bool:
    """True when `cand` carries no meaningful screen change over last-uploaded `prev` during speech."""
    if cand.jpeg == prev.jpeg:
        return True
    if (cand.width, cand.height) != (prev.width, prev.height):
        return False
    prev_luma = frame_tile_grid_luma(prev)
    cand_luma = frame_tile_grid_luma(cand)
    prev_rgb = frame_tile_grid_rgb(prev)
    cand_rgb = frame_tile_grid_rgb(cand)
    if (prev_luma is not None and cand_luma is not None) or (prev_rgb is not None and cand_rgb is not None):
        return not _screen_changed(
            None,
            None,
            before_luma=prev_luma,
            after_luma=cand_luma,
            before_rgb=prev_rgb,
            after_rgb=cand_rgb,
        )
    # `cand.changed` is computed against the adjacent ring frame, not `prev`; only trust it
    # when no intervening frames were dropped between `prev` and `cand`.
    if cand.seq == prev.seq + 1 and cand.meta.get("meta_received") and cand.changed is False:
        return True
    return False


@dataclass
class NativeVoiceTurn:
    """Single live native-VAD utterance bridged directly into QwenDirectLiveAgent step 0."""

    authority: tuple[Any, ...]
    key: tuple[int, str]
    onset_ts: float
    barge_in: bool
    seq: int | None = None
    created_mono: float = field(default_factory=time.monotonic)
    pcm_buf: bytearray = field(default_factory=bytearray)
    pending_batch: bytearray = field(default_factory=bytearray)
    voiced_ms: int = 0
    local_silent_ms: int = 0
    silent_since_upload_ms: int = 0
    upload_started: bool = False
    first_audio_sent: bool = False
    server_speech_started: bool = False
    server_speech_stopped: bool = False
    enqueued: bool = False
    steering: bool = False
    continuing: bool = False
    reading_response: bool = False
    execution_started: bool = False
    exiting_run: bool = False
    preserve_goal_on_cancel: bool = False
    retire_prev_ws: bool = False
    preempted_fragment: str = ""
    preempted_turn: NativeVoiceTurn | None = None
    blocked: str | None = None
    permit: SpeakerExecutionLock | None = None
    verification: asyncio.Task[Any] | None = None
    raw_frame: Frame | None = None
    scaled_frame: ScaledFrame | None = None
    controls_table: Any = None
    controls_frame: Frame | None = None
    pending_frame: Frame | None = None
    last_frame_seq: int = -1
    last_frame_sent_at: float = 0.0
    frames_sent: int = 0
    sent_cursor: tuple[Any, Any, tuple[int, int]] | None = None
    transcript: str = ""
    transcript_partial: str = ""
    output_ids: set[str] = field(default_factory=set)
    response_ready: asyncio.Event = field(default_factory=asyncio.Event)
    telemetry: TurnTelemetry | None = None
    error: BaseException | None = None
    frame_discarded: bool = False
    uploaded_frames: list[Any] = field(default_factory=list)
    session_ws: Any = None
    audio_only_confirm: bool = False
    pending_confirm_summary: str = ""
    pending_confirm_verb: str = ""
    metrics: dict[str, Any] = field(default_factory=dict)
    evaluated: bool = False
    tx_queue: asyncio.Queue[tuple[str, Any] | None] = field(default_factory=asyncio.Queue)
    delta_queue: asyncio.Queue[str | None] = field(default_factory=asyncio.Queue)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    idle_abort_event: asyncio.Event = field(default_factory=asyncio.Event)
    tx_task: asyncio.Task[None] | None = None
    session_task: asyncio.Task[None] | None = None

    def authorized(self) -> bool:
        return self.permit is not None and self.permit.can_dispatch_action(*self.key)

    def has_discarded_frame(self) -> bool:
        if self.frame_discarded:
            return True
        if self.raw_frame is not None and self.raw_frame.meta.get("discarded"):
            return True
        if self.controls_frame is not None and self.controls_frame.meta.get("discarded"):
            return True
        return any(f.meta.get("discarded") for f in self.uploaded_frames)

    async def iter_deltas(self, *, cancel_event: asyncio.Event | None = None) -> AsyncIterator[str]:
        """Yield model response.text.delta chunks from the live native-VAD reader."""
        cancelled_locally = False
        try:
            while True:
                ext_cancelled = cancel_event is not None and cancel_event.is_set()
                if ext_cancelled or self.cancel_event.is_set():
                    cancelled_locally = True
                    self.cancel_event.set()
                    if not ext_cancelled and not self.frame_discarded:
                        if self.session_task is not None:
                            await self.session_task
                        if self.error is not None:
                            raise self.error
                    return
                get_task = asyncio.create_task(self.delta_queue.get())
                own_wait_task = asyncio.create_task(self.cancel_event.wait())
                wait_set = {get_task, own_wait_task}
                ext_wait_task = asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None
                if ext_wait_task is not None:
                    wait_set.add(ext_wait_task)
                done, pending = await asyncio.wait(
                    wait_set,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for p in pending:
                    p.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                ext_done = ext_wait_task is not None and ext_wait_task in done
                if own_wait_task in done or ext_done:
                    cancelled_locally = True
                    self.cancel_event.set()
                    if not ext_done and not self.frame_discarded:
                        if self.session_task is not None:
                            await self.session_task
                        if self.error is not None:
                            raise self.error
                    return
                delta = get_task.result()
                if delta is None:
                    break
                yield delta
            if self.session_task is not None:
                await self.session_task
            if self.error is not None:
                raise self.error
        finally:
            if cancelled_locally or self.cancel_event.is_set() or (cancel_event is not None and cancel_event.is_set()):
                self.cancel_event.set()
                self.stop_tx()
                if self.session_task is not None and not self.session_task.done():
                    with suppress(Exception):
                        await asyncio.gather(self.session_task, return_exceptions=True)

    def stop_tx(self) -> None:
        if not self.server_speech_stopped:
            self.server_speech_stopped = True
        with suppress(asyncio.QueueFull):
            self.tx_queue.put_nowait(None)


class QwenNativeVadDuplex:
    """Thin local FireRedVAD onset gate driving DashScope native `semantic_vad_ec`."""

    def __init__(
        self,
        agent: QwenDirectLiveAgent,
        speaker: SpeakerExecutionLock,
        gate: AudioGate | None,
        *,
        vad_type: str = "semantic_vad_ec",
        enable_transcription: bool = True,
        audio_eval: Any = None,
        unstarted_silence_ms: int = NATIVE_VAD_UNSTARTED_SILENCE_MS,
        started_silence_ms: int = NATIVE_VAD_STARTED_SILENCE_MS,
        frame_sync_interval_s: float = FRAME_SYNC_MIN_INTERVAL_S,
        max_speech_sync_frames: int = MAX_SPEECH_SYNC_FRAMES,
        barge_in_min_voiced_ms: int = BARGE_IN_MIN_VOICED_MS,
        barge_in_noise_cancel_silence_ms: int = BARGE_IN_NOISE_CANCEL_SILENCE_MS,
        hot_tail_s: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.agent = agent
        self.speaker = speaker
        self.gate = gate or AudioGate(max_utterance_ms=DEFAULT_PRODUCTION_MAX_UTTERANCE_MS)
        self.vad_type = normalize_native_vad(vad_type) or "semantic_vad_ec"
        self.enable_transcription = bool(enable_transcription)
        self.audio_eval = audio_eval
        self.unstarted_silence_ms = max(600, int(unstarted_silence_ms))
        self.started_silence_ms = max(self.unstarted_silence_ms, int(started_silence_ms))
        self.frame_sync_interval_s = max(0.0, float(frame_sync_interval_s))
        self.max_speech_sync_frames = max(1, int(max_speech_sync_frames))
        self.barge_in_min_voiced_ms = max(0, int(barge_in_min_voiced_ms))
        self.barge_in_noise_cancel_silence_ms = max(60, int(barge_in_noise_cancel_silence_ms))
        self.clock = clock
        tail = agent.idle_disconnect_s if hot_tail_s is None else hot_tail_s
        self.hot_tail_s = float(min(30.0, max(5.0, tail if tail else 30.0)))
        self._packets = 0
        self.calibrate = True
        self.epoch = 0
        self.takeover = False
        self.connected = False
        self.disconnect: asyncio.Task[None] | None = None
        self.current: NativeVoiceTurn | None = None
        self.active: NativeVoiceTurn | None = None
        self._pending_run_turn: tuple[asyncio.Task[Any], NativeVoiceTurn] | None = None
        self._last_session_task: asyncio.Task[None] | None = None
        self.events: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        self.worker: asyncio.Task[None] | None = None
        self._idle_task: asyncio.Task[None] | None = None
        self.cleanup: set[asyncio.Task[Any]] = set()
        self._last_gate_error_at = -_GATE_ERROR_EMIT_COOLDOWN_S
        self._last_nonfatal_error_reply_at = float("-inf")
        self.blocked_reject_cooldown_s = _BLOCKED_REJECT_COOLDOWN_S
        self._last_blocked_reject: tuple[str, int, float] | None = None
        self._gate_lock = threading.Lock()
        self._gate_epoch = 0
        self._gate_executor: ThreadPoolExecutor | None = None
        self._gate_in_flight = 0
        self._gate_max_in_flight = 16
        self._closed = False
        self._ws_serial = 0
        self._uploaded_ws_frames: list[tuple[Any, Any]] = []

    def _record_uploaded_frame(self, ws: Any, frame: Any) -> None:
        buf = getattr(self, "_uploaded_ws_frames", None)
        if buf is None:
            buf = []
            self._uploaded_ws_frames = buf
        buf.append((ws, frame))
        if len(buf) > 8:
            del buf[:-8]

    def retire_if_uploaded(self, frame: Any) -> None:
        """Retire the hot socket if a late-discarded frame was uploaded to it."""
        buf = getattr(self, "_uploaded_ws_frames", None)
        if not buf:
            return
        cur_ws = getattr(self.agent.adapter, "_ws", None)
        if cur_ws is None:
            return
        matched = any(ws is cur_ws and f is frame for ws, f in buf)
        if not matched:
            return
        self._uploaded_ws_frames = [(ws, f) for ws, f in buf if f is not frame]
        target_ws = cur_ws
        if getattr(self.agent.adapter, "arch", "") == "realtime_ws" and hasattr(self.agent.adapter, "retire_socket"):

            async def _retire_bound() -> None:
                if getattr(self.agent.adapter, "_ws", None) is target_ws:
                    with suppress(Exception):
                        await self.agent.adapter.retire_socket(
                            abort=True,
                            preserve_goal=not getattr(self.agent, "_memory_revoked", False)
                            and not getattr(self.agent, "_closed", False),
                        )

            with suppress(RuntimeError):
                task = asyncio.create_task(_retire_bound(), name="qwen-native-vad-discard-retire")
                if hasattr(self, "_track_cleanup"):
                    self._track_cleanup(task)

    def _track_cleanup(self, task: asyncio.Task[Any]) -> None:
        self.cleanup.add(task)
        task.add_done_callback(self._discard_cleanup)

    def _discard_cleanup(self, task: asyncio.Task[Any]) -> None:
        self.cleanup.discard(task)
        _consume_task_result(task)

    def _cancel_idle(self) -> None:
        if self._idle_task is not None:
            self._idle_task.cancel()
            self._idle_task = None

    def arm_idle_disconnect(self) -> None:
        """Close the warm WebSocket after `hot_tail_s` of quiet idle time."""
        self._cancel_idle()
        if self._closed or self.current is not None or self.active is not None:
            return
        if getattr(self.agent.adapter, "_ws", None) is None:
            return
        serial = self._ws_serial

        async def _expire() -> None:
            try:
                await asyncio.sleep(self.hot_tail_s)
                if (
                    not self._closed
                    and self._ws_serial == serial
                    and self.current is None
                    and self.active is None
                    and not self.agent._busy
                ):
                    _log.info("native_vad_idle_disconnect tail_s=%.1f", self.hot_tail_s)
                    await self.agent.adapter.disconnect_idle()
            finally:
                if self._idle_task is asyncio.current_task():
                    self._idle_task = None

        self._idle_task = asyncio.create_task(_expire(), name="qwen-native-vad-idle")

    def report_dial_failure(self, exc: BaseException, *, message: str | None = None) -> None:
        a = self.agent
        if not a._hosted or self.disconnect is not None:
            return
        fatal = is_fatal_hosted_error(exc)
        initial_hosted = not self.connected and isinstance(exc, HostedError)
        if not (fatal or initial_hosted):
            return
        _log.warning(
            "native_vad_dial_failure connected=%s fatal=%s exc_type=%s err=%s",
            self.connected,
            fatal,
            type(exc).__name__,
            _safe_exc_summary(exc),
        )

        async def stop() -> None:
            if a.s.live is a:
                a.backend.terminal_error = message or hosted_error(exc)
                await a.s.live_stop(disconnected=True)

        self.disconnect = asyncio.create_task(stop())

    def reset_gate(self) -> None:
        with self._gate_lock:
            self._gate_epoch += 1
            self.gate.reset()
            self.calibrate = True

    def _run_gate_packet(self, packet: bytes, ts: float | None, pending_bytes: int, epoch: int):
        with self._gate_lock:
            if epoch != self._gate_epoch or self._closed:
                return None, {}
            if self.calibrate and ts is not None:
                self.gate.clock_offset_s = self.gate.clock() - ts
                self.calibrate = False
            events = self.gate.feed_packet(
                packet,
                ts,
                target_silence_ms=NATIVE_VAD_GATE_SILENCE_MS,
                pending_bytes=pending_bytes,
            )
            metrics: dict[str, dict[str, Any]] = {}
            if self.audio_eval:
                for ev in events:
                    if ev.kind in ("open", "close"):
                        metrics[ev.kind] = self.gate.last_utterance_metrics()
            return events, metrics

    def _handle_gate_error(self, exc: Exception, seq: int | None) -> None:
        a = self.agent
        _log.warning(
            "native_vad_audio_gate_error seq=%s exc_type=%s err=%s",
            seq,
            type(exc).__name__,
            redact_provider_text(error_text(exc, limit=256))[:200],
        )
        a.stats["last_error"] = type(exc).__name__
        self.reset_gate()
        self.reset_candidate("audio_gate_error")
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
                self._track_cleanup(task)

    def _handle_gate_events(
        self,
        events,
        seq: int | None,
        ts: float | None,
        *,
        metrics: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        a = self.agent
        for event in events:
            if event.kind in ("reset", "drop_stale", "overflow"):
                if event.reason == "clock":
                    with self._gate_lock:
                        self.calibrate = ts is None
                        if ts is not None:
                            self.gate.clock_offset_s = self.gate.clock() - ts
                self.reset_candidate(event.kind)
                continue
            if event.kind == "open":
                busy = self._is_agent_busy()
                turn = NativeVoiceTurn(
                    authority=a._capture_authority(),
                    key=(self.epoch, str(event.utterance_id)),
                    onset_ts=float(event.speech_ts or time.monotonic()),
                    barge_in=busy,
                    seq=seq,
                )
                pending_confirm = (
                    a._effective_pending_confirm() if hasattr(a, "_effective_pending_confirm") else a._pending_confirm
                )
                if pending_confirm is not None:
                    turn.audio_only_confirm = True
                    turn.pending_confirm_summary = pending_confirm.summary
                    turn.pending_confirm_verb = str(getattr(getattr(pending_confirm, "cmd", None), "verb", "") or "")
                if self.audio_eval:
                    if metrics and "open" in metrics:
                        turn.metrics = metrics["open"]
                    else:
                        with self._gate_lock:
                            turn.metrics = self.gate.last_utterance_metrics()
                self.put("begin", turn)
            if event.kind == "close":
                close_metrics = (
                    metrics["close"]
                    if (self.audio_eval and metrics and "close" in metrics)
                    else (self.gate.last_utterance_metrics() if self.audio_eval else {})
                )
                self.put("close", (event.utterance_id, event.reason, close_metrics))
            else:
                self.put(event.kind, (event, seq))
        if self.audio_eval:
            self._packets += 1
            if self._packets >= 3000:
                self._window(via_events=True)

    def feed(self, packet: bytes, seq: int | None, ts: float | None) -> None:
        epoch = self._gate_epoch
        pending_bytes = self.events.qsize() * len(packet) if ts is not None else 0
        try:
            events, metrics = self._run_gate_packet(packet, ts, pending_bytes, epoch)
        except Exception as exc:
            self._handle_gate_error(exc, seq)
            return
        if events is None:
            return
        self._handle_gate_events(events, seq, ts, metrics=metrics)

    async def feed_async(self, packet: bytes, seq: int | None, ts: float | None) -> None:
        """Run 50 Hz FireRedVAD onset inference off the event loop on one FIFO worker thread."""
        if self._closed or self._gate_in_flight >= self._gate_max_in_flight:
            return
        epoch = self._gate_epoch
        pending_bytes = self.events.qsize() * len(packet) if ts is not None else 0
        if self._gate_executor is None:
            self._gate_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="qwen-native-vad-gate")
        executor = self._gate_executor
        loop = asyncio.get_running_loop()
        self._gate_in_flight += 1
        try:
            events, metrics = await loop.run_in_executor(
                executor,
                self._run_gate_packet,
                packet,
                ts,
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

    def _can_upload_turn(self, c: NativeVoiceTurn, *, frame: Frame | None = None) -> bool:
        a = self.agent
        if (
            self._closed
            or c.cancel_event.is_set()
            or c.server_speech_stopped
            or not c.authorized()
            or a._authority_block_reason(c.authority)
        ):
            return False
        if frame is not None:
            if frame.meta.get("discarded"):
                return False
            displays = getattr(a.s, "displays", None)
            if isinstance(displays, dict) and displays and frame.meta.get("meta_received"):
                if frame.meta.get("display") not in displays:
                    return False
            if c.audio_only_confirm or a._pending_confirm is not None:
                return False
            if a.s.frame_hold(frame) is not None:
                return False
        elif not c.audio_only_confirm and a._pending_confirm is None and a.s.frame_hold() is not None:
            return False
        return True

    def on_frame(self, frame: Frame) -> None:
        """Sync changed screen frames during active speech at <= 1 fps."""
        c = self.current
        if c is None or not c.first_audio_sent:
            return
        if c.frames_sent >= self.max_speech_sync_frames:
            return
        if not self._can_upload_turn(c, frame=frame):
            return
        if frame.seq <= c.last_frame_seq:
            return
        if c.raw_frame is not None and _frame_visually_unchanged_for_speech_sync(c.raw_frame, frame):
            return
        had_pending = c.pending_frame is not None
        c.pending_frame = frame
        if not had_pending:
            with suppress(asyncio.QueueFull):
                c.tx_queue.put_nowait(("frame", None))

    def put(self, kind: str, value: Any) -> None:
        self.events.put_nowait((kind, value))
        if self.worker is None or self.worker.done():
            self.worker = asyncio.create_task(self.process(), name="qwen-native-vad-events")

    def has_pending_speech(self) -> bool:
        with self._gate_lock:
            gate_open = self.gate.state == "open"
        if gate_open or self.current is not None:
            return True
        return any(kind in _NATIVE_SPEECH_EVENT_KINDS for kind, _ in getattr(self.events, "_queue", ()))

    def flush_for_pause(self) -> bool:
        """Close any open local gate and finalize an in-flight idle utterance while muting.

        Returns True when a candidate utterance remains to finalize on the server/speaker
        gate, or False when completely silent/idle.
        """
        close_metrics: dict[str, Any] = {}
        with self._gate_lock:
            self._gate_epoch += 1
            gate_open = self.gate.state == "open"
            uid = self.gate.utterance_id
            if gate_open and self.audio_eval:
                close_metrics = self.gate.last_utterance_metrics()
            self.gate.reset()
            self.calibrate = True
        if gate_open:
            self.put("flush", (uid, "flush", close_metrics))
            return True
        queued = list(getattr(self.events, "_queue", ()))
        has_speech_events = any(kind in _NATIVE_SPEECH_EVENT_KINDS for kind, _ in queued)
        has_close_or_flush = any(kind in ("close", "flush") for kind, _ in queued)
        if self.current is not None and not has_close_or_flush and not self.current.server_speech_stopped:
            self.put("flush", (int(self.current.key[1]), "flush", close_metrics))
            return True
        if not has_close_or_flush:
            pending_uid: int | None = None
            for kind, val in reversed(queued):
                if kind == "begin" and isinstance(val, NativeVoiceTurn):
                    pending_uid = int(val.key[1])
                    break
                if kind in ("open", "audio") and isinstance(val, tuple) and val:
                    ev = val[0]
                    ev_uid = getattr(ev, "utterance_id", None)
                    if ev_uid is not None:
                        pending_uid = int(ev_uid)
                        break
            if pending_uid is not None:
                self.put("flush", (pending_uid, "flush", close_metrics))
                return True
        return bool(has_speech_events or self.current is not None)

    def flush(self) -> None:
        """Explicitly finish current mic capture (e.g., push-to-talk stop) without losing speech."""
        with self._gate_lock:
            is_open = self.gate.state == "open"
            uid = self.gate.utterance_id
            if is_open:
                self.gate.close_utterance()
                metrics = self.gate.last_utterance_metrics() if self.audio_eval else {}
            else:
                metrics = {}
        if is_open:
            self.put("flush", (uid, "flush", metrics))

    def _window(self, *, via_events: bool = False) -> None:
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

    def _evaluate(self, c: NativeVoiceTurn, outcome: str, reason: str) -> None:
        if not self.audio_eval or c.evaluated:
            return
        c.evaluated = True
        if self.gate.utterance_id == int(c.key[1]):
            c.metrics = self.gate.last_utterance_metrics()
        extra: dict[str, Any] = {}
        spk = self.speaker.state
        if spk.status != "disabled" and spk.epoch == c.key[0] and spk.utterance_id == c.key[1]:
            if spk.reason:
                extra["speaker_reason"] = spk.reason
            if spk.similarity is not None:
                extra["speaker_similarity"] = round(float(spk.similarity), 3)
        payload = dict(
            c.metrics,
            trace_sid=self.agent._trace_sid,
            utterance_id=int(c.key[1]),
            duration_ms=len(c.pcm_buf) // 32,
            voiced_ms=c.voiced_ms,
            outcome=outcome,
            close_reason=reason,
            vad_mode=f"native:{self.vad_type}",
            **extra,
        )
        if hasattr(self.audio_eval, "write_background"):
            self.audio_eval.write_background("utterance", payload)
        else:
            self.audio_eval.write("utterance", payload)

    def reset_candidate(self, reason: str, *, preserve_goal: bool = True) -> None:
        c, self.current = self.current, None
        if c is not None:
            self._cancel_turn(c, reason, preserve_goal=preserve_goal)
        while not self.events.empty():
            kind, value = self.events.get_nowait()
            self.events.task_done()
            if kind == "begin" and isinstance(value, NativeVoiceTurn):
                self._evaluate(value, "discarded", "cancelled")
            elif self.audio_eval and kind == "eval":
                ekind, edata = value
                if hasattr(self.audio_eval, "write_background"):
                    self.audio_eval.write_background(ekind, edata)
                else:
                    self.audio_eval.write(ekind, edata)

    async def abort_turn(self, c: NativeVoiceTurn, reason: str = "aborted", *, preserve_goal: bool = True) -> None:
        """Synchronously stop a live native-VAD turn and retire its socket to prevent concurrent recv."""
        if self.current is c:
            self.current = None
        keep_goal = bool(preserve_goal and not getattr(self.agent, "_memory_revoked", False) and not self._closed)
        c.preserve_goal_on_cancel = keep_goal
        c.cancel_event.set()
        c.stop_tx()
        self._close_local_gate_for(c)
        if c.verification and not c.verification.done():
            c.verification.cancel()
        if c.session_task is not None and not c.session_task.done():
            try:
                async with asyncio.timeout(_BARGE_IN_WAIT_TIMEOUT_S):
                    await asyncio.gather(c.session_task, return_exceptions=True)
            except TimeoutError:
                c.session_task.cancel()
                await asyncio.gather(c.session_task, return_exceptions=True)
        has_ws = hasattr(self.agent.adapter, "_ws")
        cur_ws = getattr(self.agent.adapter, "_ws", None)
        if not has_ws or (cur_ws is not None and (c.session_ws is None or cur_ws is c.session_ws)):
            with suppress(Exception):
                await self.agent.adapter.retire_socket(abort=True, preserve_goal=keep_goal)
        self._evaluate(c, "discarded", reason)

    def _cancel_turn(self, c: NativeVoiceTurn, reason: str, *, preserve_goal: bool = True) -> None:
        self._evaluate(c, "discarded", reason)
        c.cancel_event.set()
        c.stop_tx()
        if c.verification and not c.verification.done():
            c.verification.cancel()
        if c.session_task and not c.session_task.done():
            c.session_task.cancel()
            self._track_cleanup(c.session_task)
        if not c.enqueued:
            with suppress(asyncio.QueueFull):
                c.delta_queue.put_nowait(None)

    def _should_emit_blocked_reject(self, reason: str) -> bool:
        """Deduplicate repeated blocked-turn notices within the same hold generation."""
        clock = getattr(self, "clock", time.monotonic)
        now = float(clock())
        session = getattr(getattr(self, "agent", None), "s", None)
        gen = int(getattr(session, "_frame_generation", 0) or 0)
        cooldown = float(getattr(self, "blocked_reject_cooldown_s", _BLOCKED_REJECT_COOLDOWN_S))
        last = getattr(self, "_last_blocked_reject", None)
        if last is not None and last[0] == reason and last[1] == gen and now - last[2] < cooldown:
            return False
        self._last_blocked_reject = (reason, gen, now)
        return True

    def start_run_task(self, c: NativeVoiceTurn) -> asyncio.Task[None]:
        """Schedule `run(c)` while explicitly tracking `(task, c)` before the coroutine enters."""
        task = asyncio.create_task(self.run(c))
        self._pending_run_turn = (task, c)

        def _clear_pending(done_task: asyncio.Task[None]) -> None:
            pending = getattr(self, "_pending_run_turn", None)
            if pending is not None and pending[0] is done_task:
                self._pending_run_turn = None

        task.add_done_callback(_clear_pending)
        return task

    def _active_turn_native_candidate(self) -> NativeVoiceTurn | None:
        """Return the `NativeVoiceTurn` owned by `agent._active_turn` when `run(c)` hasn't set `self.active` yet."""
        active_task = getattr(self.agent, "_active_turn", None)
        if active_task is None or active_task.done():
            return None
        pending = getattr(self, "_pending_run_turn", None)
        if pending is not None and pending[0] is active_task:
            return pending[1]
        coro = active_task.get_coro()
        frame = getattr(coro, "cr_frame", None)
        frame_locals = frame.f_locals if frame is not None else {}
        cand = frame_locals.get("c")
        if frame_locals.get("self") is self and isinstance(cand, NativeVoiceTurn):
            return cand
        return None

    def reset(self, *, takeover: bool = False, preserve_goal: bool = True) -> None:
        self._cancel_idle()
        self._last_blocked_reject = None
        self.reset_gate()
        self.reset_candidate("reset", preserve_goal=preserve_goal)
        keep_goal = bool(preserve_goal and not getattr(self.agent, "_memory_revoked", False) and not self._closed)
        in_flight: list[NativeVoiceTurn] = []
        if self.active is not None:
            in_flight.append(self.active)
        elif (cand := self._active_turn_native_candidate()) is not None:
            in_flight.append(cand)
        for kind, payload in getattr(self.agent._queue, "_queue", ()):
            if kind == "native_vad" and isinstance(payload, NativeVoiceTurn) and payload not in in_flight:
                in_flight.append(payload)
        for turn in in_flight:
            turn.preserve_goal_on_cancel = keep_goal
            turn.cancel_event.set()
            turn.stop_tx()
        self.epoch += 1
        self._ws_serial += 1
        if not self._closed:
            ws_retire = asyncio.create_task(self.agent.adapter.retire_socket(abort=True, preserve_goal=keep_goal))
            self._track_cleanup(ws_retire)

    async def close(self) -> None:
        self._closed = True
        self._cancel_idle()
        self.speaker.end_call()
        with self._gate_lock:
            self._gate_epoch += 1
            if self.audio_eval:
                self.gate.close_intervals()
        self._window(via_events=False)
        self.reset_candidate("close", preserve_goal=False)
        active_session_task: asyncio.Task[Any] | None = None
        if self.active is not None:
            self.active.preserve_goal_on_cancel = False
            self.active.cancel_event.set()
            self.active.stop_tx()
            if self.active.session_task is not None and not self.active.session_task.done():
                active_session_task = self.active.session_task
                if not self.active.reading_response:
                    self.active.session_task.cancel()
                self._track_cleanup(self.active.session_task)
        elif (cand := self._active_turn_native_candidate()) is not None:
            cand.preserve_goal_on_cancel = False
            cand.cancel_event.set()
            cand.stop_tx()
            if cand.session_task is not None and not cand.session_task.done():
                if not cand.reading_response:
                    cand.session_task.cancel()
                self._track_cleanup(cand.session_task)
        for kind, payload in getattr(self.agent._queue, "_queue", ()):
            if kind == "native_vad" and isinstance(payload, NativeVoiceTurn):
                payload.preserve_goal_on_cancel = False
                payload.cancel_event.set()
                payload.stop_tx()
                if payload.session_task is not None and not payload.session_task.done():
                    if not payload.reading_response:
                        payload.session_task.cancel()
                    self._track_cleanup(payload.session_task)
        if self._last_session_task is not None and not self._last_session_task.done():
            if self._last_session_task is not active_session_task:
                self._last_session_task.cancel()
            self._track_cleanup(self._last_session_task)
        if self.worker is not None and not self.worker.done():
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
            self.worker = None
        disc, self.disconnect = self.disconnect, None
        if disc is not None and disc is not asyncio.current_task():
            if not disc.done():
                disc.cancel()
            await asyncio.gather(disc, return_exceptions=True)
        if self.cleanup:
            await asyncio.gather(*list(self.cleanup), return_exceptions=True)
        await self.agent.adapter.close()
        executor, self._gate_executor = self._gate_executor, None
        if executor is not None:
            with suppress(Exception):
                await asyncio.to_thread(executor.shutdown, wait=True, cancel_futures=True)
        if self.audio_eval and hasattr(self.audio_eval, "aclose"):
            await self.audio_eval.aclose()

    def _verification_done(self, queue: asyncio.Queue[Any], c: NativeVoiceTurn, task: asyncio.Task[Any]) -> None:
        try:
            if not task.cancelled():
                if self.current is c and queue is self.events:
                    self.put("speaker", (c, task))
                else:
                    exc = task.exception()
                    if exc is not None:
                        _log.warning(
                            "native_vad_discarded_verification_failed key=%s exc_type=%s err=%s",
                            c.key,
                            type(exc).__name__,
                            redact_provider_text(error_text(exc, limit=256))[:200],
                        )
        finally:
            queue.task_done()

    async def process(self) -> None:
        queue = self.events
        my_worker = asyncio.current_task()
        while queue is self.events and self.worker is my_worker and not queue.empty():
            kind, value = queue.get_nowait()
            verification: asyncio.Task[Any] | None = None
            try:
                if kind == "eval":
                    if self.audio_eval:
                        ekind, edata = value
                        if hasattr(self.audio_eval, "write_async"):
                            await self.audio_eval.write_async(ekind, edata)
                        else:
                            self.audio_eval.write(ekind, edata)
                elif kind == "begin":
                    if self.current is not None:
                        self._cancel_turn(self.current, "superseded")
                    self.current = value
                    self.speaker.begin_utterance(*value.key)
                elif kind == "speaker":
                    candidate, task = value
                    if candidate is self.current and candidate.verification is task:
                        candidate.verification = None
                        result = task.result()
                        if result == "cancel_to_closed":
                            await self._discard(candidate, "speaker_rejected")
                        elif result == "verified":
                            await self._maybe_start_upload(candidate)
                    elif not task.cancelled():
                        exc = task.exception()
                        if exc is not None:
                            _log.warning(
                                "native_vad_verification_error key=%s exc_type=%s err=%s",
                                candidate.key,
                                type(exc).__name__,
                                redact_provider_text(error_text(exc, limit=256))[:200],
                            )
                elif (c := self.current) is not None:
                    if kind in ("close", "flush"):
                        uid, close_reason, close_metrics = value
                        if int(c.key[1]) == uid:
                            if close_metrics:
                                c.metrics = close_metrics
                            await self._handle_local_close(c, close_reason, is_flush=(kind == "flush"))
                    else:
                        event, seq = value
                        if int(c.key[1]) == event.utterance_id:
                            verification = await self._handle_audio_chunk(c, event, seq)
            except Exception as exc:
                _log.warning(
                    "native_vad_process_error kind=%s exc_type=%s err=%s",
                    kind,
                    type(exc).__name__,
                    redact_provider_text(error_text(exc, limit=256))[:200],
                )
                self.agent.stats["last_error"] = type(exc).__name__
                if self.current is not None:
                    await self._discard(self.current, "audio_error")
                message = hosted_error(exc) if self.agent._hosted else direct_error(exc)
                await self.agent._emit_reply(message, text_input=False)
                self.report_dial_failure(exc)
            finally:
                if verification is None:
                    queue.task_done()
                else:
                    verification.add_done_callback(partial(self._verification_done, queue, c))
        if queue is self.events and self.worker is my_worker and not self.has_pending_speech():
            self.agent._should_retire_paused()

    async def _discard(self, c: NativeVoiceTurn, reason: str) -> None:
        self._evaluate(c, "discarded", reason)
        if reason == "speaker_rejected":
            spk = self.speaker.state
            matched = spk.epoch == c.key[0] and spk.utterance_id == c.key[1]
            spk_reason = spk.reason if matched and spk.reason else "other"
            spk_sim = round(float(spk.similarity), 3) if matched and spk.similarity is not None else None
            self.agent._trace(
                "speaker_rejected",
                reason=spk_reason,
                voiced_ms=c.voiced_ms,
                **({"similarity": spk_sim} if spk_sim is not None else {}),
            )
        if self.current is c:
            self.current = None
        c.cancel_event.set()
        c.stop_tx()
        if c.verification and not c.verification.done():
            c.verification.cancel()
        with self._gate_lock:
            if self.gate.utterance_id == int(c.key[1]):
                self.gate.close_utterance()
        if c.session_task and not c.session_task.done():
            c.session_task.cancel()
            self._track_cleanup(c.session_task)
        if not c.enqueued:
            with suppress(asyncio.QueueFull):
                c.delta_queue.put_nowait(None)

    async def _handle_audio_chunk(self, c: NativeVoiceTurn, event, seq: int | None) -> asyncio.Task[Any] | None:
        if c.server_speech_stopped or c.cancel_event.is_set():
            return None
        c.seq = seq
        voiced = not event.silent_ms
        chunk = event.pcm16
        c.pcm_buf.extend(chunk)
        # Feed speaker lock (prefix pre-roll as unvoiced, confirmed onset/speech as voiced).
        prefix = chunk[:-3200] if event.kind == "open" and len(chunk) > 3200 else b""
        tail = chunk[-3200:] if prefix else chunk
        if voiced:
            c.voiced_ms += len(tail) // 32
            c.local_silent_ms = 0
        else:
            c.local_silent_ms = int(event.silent_ms)
        if prefix:
            await self.speaker.feed_16k(*c.key, prefix, voiced=False)
        result = await self.speaker.feed_16k(*c.key, tail, voiced=voiced, background=True)
        if result == "cancel_to_closed":
            await self._discard(c, "speaker_rejected")
            return None
        verification: asyncio.Task[Any] | None = None
        if isinstance(result, asyncio.Task):
            c.verification = verification = result

        if c.upload_started:
            self._enqueue_audio_bytes(c, chunk)
            if c.first_audio_sent:
                if voiced:
                    c.silent_since_upload_ms = 0
                else:
                    c.silent_since_upload_ms += len(chunk) // 32
                    if c.local_silent_ms == 20:
                        self._flush_audio_batch(c)
                # Check server noise-filter silence timeout only after first audio actually reached the server.
                if not c.server_speech_started and c.silent_since_upload_ms >= self.unstarted_silence_ms:
                    _log.info(
                        "native_vad_unstarted_silence_abort key=%s silent_ms=%d",
                        c.key,
                        c.silent_since_upload_ms,
                    )
                    c.idle_abort_event.set()
                    c.stop_tx()
                    self._close_local_gate_for(c)
                elif c.server_speech_started and c.silent_since_upload_ms >= self.started_silence_ms:
                    _log.warning(
                        "native_vad_started_silence_abort key=%s silent_ms=%d",
                        c.key,
                        c.silent_since_upload_ms,
                    )
                    c.idle_abort_event.set()
                    c.stop_tx()
                    self._close_local_gate_for(c)
            elif not voiced and c.local_silent_ms == 20:
                self._flush_audio_batch(c)
        else:
            await self._maybe_start_upload(c)
            if (
                not c.upload_started
                and not c.audio_only_confirm
                and self._is_agent_busy()
                and c.voiced_ms < self.barge_in_min_voiced_ms
                and c.local_silent_ms >= self.barge_in_noise_cancel_silence_ms
            ):
                await self._discard(c, "barge_in_too_short")
                return None
            # Short utterance while speaker lock is still collecting: run final verdict on pause.
            if (
                not c.upload_started
                and c.local_silent_ms >= _SHORT_SPEAKER_FINALIZE_SILENCE_MS
                and self.speaker.state.status in ("collecting", "borderline")
                and c.verification is None
            ):
                verdict = await self.speaker.feed_16k(*c.key, b"", voiced=False, final=True)
                if verdict == "cancel_to_closed":
                    await self._discard(c, "speaker_rejected")
                    return None
                await self._maybe_start_upload(c)
        return verification

    async def _handle_local_close(self, c: NativeVoiceTurn, reason: str, *, is_flush: bool) -> None:
        if reason == "steady":
            await self._discard(c, "steady")
            return
        if not c.upload_started:
            # Wait for any in-flight background speaker verification before finalizing so
            # an immediate mute during ERes2NetV2 scoring doesn't drop a valid utterance.
            ver_task = c.verification
            if ver_task is not None:
                c.verification = None
                try:
                    ver_result = await ver_task
                except asyncio.CancelledError:
                    raise
                except Exception:
                    ver_result = None
                if self.current is not c:
                    return
                if ver_result == "cancel_to_closed":
                    await self._discard(c, "speaker_rejected")
                    return
            # Finalize speaker lock for short utterances before deciding whether to upload.
            if self.speaker.state.status in ("collecting", "borderline"):
                verdict = await self.speaker.feed_16k(*c.key, b"", voiced=False, final=True)
                if verdict == "cancel_to_closed":
                    await self._discard(c, "speaker_rejected")
                    return
            # Local gate is already closed; no further mic packets will arrive for this utterance,
            # so always pad trailing silence and send EOF to let server VAD finalize cleanly.
            if (
                not is_flush
                and not c.audio_only_confirm
                and self._is_agent_busy()
                and c.voiced_ms < self.barge_in_min_voiced_ms
            ):
                await self._discard(c, "barge_in_too_short")
                return
            await self._maybe_start_upload(c, pad_trailing_silence=True, allow_short_barge_in=is_flush)
            if not c.upload_started:
                await self._discard(c, reason or "not_authorized")
            return
        if (is_flush or not c.first_audio_sent) and not c.server_speech_stopped:
            # Flush remaining audio + trailing silence onto tx_queue and send EOF sentinel
            # (without setting server_speech_stopped so _tx_pump drains the tail once dial completes).
            self._flush_audio_batch(c)
            self._enqueue_audio_raw(c, bytes(FLUSH_TRAILING_SILENCE_BYTES))
            with suppress(asyncio.QueueFull):
                c.tx_queue.put_nowait(None)
        elif not c.server_speech_stopped:
            # Local gate reached its 6s safety ceiling without server speech_stopped.
            c.idle_abort_event.set()
            c.stop_tx()

    def _close_local_gate_for(self, c: NativeVoiceTurn) -> None:
        with self._gate_lock:
            if self.gate.utterance_id == int(c.key[1]) and self.gate.state == "open":
                self.gate.close_utterance()

    def _enqueue_audio_bytes(self, c: NativeVoiceTurn, chunk: bytes) -> None:
        if c.server_speech_stopped or c.cancel_event.is_set() or not chunk:
            return
        c.pending_batch.extend(chunk)
        if len(c.pending_batch) >= AUDIO_BATCH_BYTES:
            self._flush_audio_batch(c)

    def _flush_audio_batch(self, c: NativeVoiceTurn) -> None:
        if not c.pending_batch:
            return
        data = bytes(c.pending_batch)
        c.pending_batch.clear()
        self._enqueue_audio_raw(c, data)

    def _enqueue_audio_raw(self, c: NativeVoiceTurn, data: bytes) -> None:
        if not data or c.server_speech_stopped or c.cancel_event.is_set():
            return
        with suppress(asyncio.QueueFull):
            c.tx_queue.put_nowait(("audio", data))

    @staticmethod
    def _is_pre_execution_independent_turn(turn: NativeVoiceTurn) -> bool:
        """True iff `turn` is an independent native-VAD turn that has NOT yet started `_run_utterance`."""
        return (
            not turn.execution_started
            and not turn.exiting_run
            and not turn.steering
            and not turn.barge_in
            and not turn.continuing
            and not turn.audio_only_confirm
        )

    def _preemptable_zero_side_effect_turns(self) -> list[NativeVoiceTurn] | None:
        """Return queued/active native-VAD turns iff EVERY active/queued turn is a pre-execution
        independent native-VAD turn and no non-native task or paused/confirm/ask state is active;
        otherwise None (real mid-task barge-in)."""
        a = self.agent
        if a._pending_confirm is not None or a._pending_ask_options or a._takeover_paused or a._checkpoint_paused:
            return None
        preemptable: list[NativeVoiceTurn] = []
        if self.active is not None:
            if not self._is_pre_execution_independent_turn(self.active):
                return None
            preemptable.append(self.active)
        elif a._active_turn is not None and not a._active_turn.done():
            cand = self._active_turn_native_candidate()
            if cand is not None:
                if not self._is_pre_execution_independent_turn(cand):
                    return None
                preemptable.append(cand)
            else:
                return None
        elif a._busy:
            return None
        for kind, payload in getattr(a._queue, "_queue", ()):
            if kind == "native_vad" and isinstance(payload, NativeVoiceTurn):
                if not self._is_pre_execution_independent_turn(payload):
                    return None
                if payload not in preemptable:
                    preemptable.append(payload)
            elif kind in ("text", "utterance", "duplex", "mailbox"):
                return None
        return preemptable or None

    def _is_agent_busy(self) -> bool:
        a = self.agent
        has_queued_task = a._has_queued_task() if hasattr(a, "_has_queued_task") else not a._queue.empty()
        return bool(
            a._busy
            or has_queued_task
            or self.active is not None
            or (a._active_turn is not None and not a._active_turn.done())
        )

    async def _maybe_start_upload(
        self,
        c: NativeVoiceTurn,
        *,
        pad_trailing_silence: bool = False,
        allow_short_barge_in: bool = False,
    ) -> None:
        if c.upload_started or c.cancel_event.is_set():
            return
        a = self.agent
        if reason := c.blocked or a._authority_block_reason(c.authority):
            c.blocked = reason
            await self._discard(c, reason)
            if not c.barge_in and reason != "cancelled" and self._should_emit_blocked_reject(reason):
                await a._reject_blocked(reason)
            return
        if not c.audio_only_confirm and a.s.ring.newest() is None and a._latest_frame is None:
            return
        if not c.audio_only_confirm and a.s.frame_hold() is not None:
            return
        if (
            a._pending_confirm is not None
            and not c.audio_only_confirm
            and c.created_mono < a._pending_confirm.created_at
        ):
            await self._discard(c, "stale_confirm")
            return
        actually_busy = self._is_agent_busy()
        if (
            actually_busy
            and not allow_short_barge_in
            and not c.audio_only_confirm
            and c.voiced_ms < self.barge_in_min_voiced_ms
        ):
            return
        if not self.speaker.can_upload(*c.key):
            return
        c.permit = copy(self.speaker)
        if not c.authorized():
            return
        c.upload_started = True
        self._last_blocked_reject = None
        self._cancel_idle()
        self._ws_serial += 1

        # Re-evaluate busy state at actual upload time: a stale onset `barge_in` from
        # a turn that already finished must NOT force `steering=True` / `continuing=True`.
        # Likewise, preempting an unexecuted zero-side-effect native-VAD turn (e.g. a
        # mid-sentence VAD split still waiting on server response) must cleanly retire
        # that aborted turn instead of poisoning this turn with `_BARGE_IN_ANCHOR`.
        prev_turn_task: asyncio.Task[Any] | None = None
        extra_prev_tasks: list[asyncio.Task[Any]] = []
        if actually_busy:
            preemptable = self._preemptable_zero_side_effect_turns()
            if preemptable:
                c.barge_in = False
                c.steering = False
                c.retire_prev_ws = True
                c.preempted_turn = preemptable[-1]
                for prev in preemptable:
                    prev.preserve_goal_on_cancel = False
                    prev.cancel_event.set()
                    prev.stop_tx()
                    if prev.session_task is not None and not prev.session_task.done():
                        if not prev.reading_response:
                            prev.session_task.cancel()
                        extra_prev_tasks.append(prev.session_task)
                prev_turn_task = a._active_turn
                a._interrupt_reason = "superseded"
                a._discard_queued_turns("superseded")
                a._cancel_event.set()
                if prev_turn_task is not None and not prev_turn_task.done():
                    prev_turn_task.cancel()
            else:
                c.barge_in = True
                c.steering = True
                preserve_on_barge = not getattr(a, "_memory_revoked", False) and not self._closed
                if self.active is not None:
                    self.active.preserve_goal_on_cancel = preserve_on_barge
                    self.active.cancel_event.set()
                    self.active.stop_tx()
                    if self.active.session_task is not None and not self.active.session_task.done():
                        if not self.active.reading_response:
                            self.active.session_task.cancel()
                        extra_prev_tasks.append(self.active.session_task)
                elif (cand := self._active_turn_native_candidate()) is not None:
                    cand.preserve_goal_on_cancel = preserve_on_barge
                    cand.cancel_event.set()
                    cand.stop_tx()
                    if cand.session_task is not None and not cand.session_task.done():
                        if not cand.reading_response:
                            cand.session_task.cancel()
                        extra_prev_tasks.append(cand.session_task)
                for kind, payload in getattr(a._queue, "_queue", ()):
                    if kind == "native_vad" and isinstance(payload, NativeVoiceTurn):
                        payload.preserve_goal_on_cancel = preserve_on_barge
                        payload.cancel_event.set()
                        payload.stop_tx()
                        if payload.session_task is not None and not payload.session_task.done():
                            if not payload.reading_response:
                                payload.session_task.cancel()
                            extra_prev_tasks.append(payload.session_task)
                prev_turn_task = a._active_turn
                a._interrupt_for_voice()
        else:
            c.barge_in = False
            c.steering = False

        # Enqueue all audio buffered since onset (pre-roll + onset + speaker-lock wait).
        buffered = bytes(c.pcm_buf)
        if buffered:
            with suppress(asyncio.QueueFull):
                c.tx_queue.put_nowait(("audio", buffered))
        if pad_trailing_silence:
            with suppress(asyncio.QueueFull):
                c.tx_queue.put_nowait(("audio", bytes(FLUSH_TRAILING_SILENCE_BYTES)))
            with suppress(asyncio.QueueFull):
                c.tx_queue.put_nowait(None)

        prev_session_task = self._last_session_task
        c.session_task = asyncio.create_task(
            self._run_native_vad_session(
                c,
                prev_turn_task=prev_turn_task,
                prev_session_task=prev_session_task,
                extra_prev_tasks=tuple(extra_prev_tasks),
            ),
            name=f"qwen-native-vad-{c.key[1]}",
        )
        self._last_session_task = c.session_task
        c.session_task.add_done_callback(_consume_task_result)

    async def _encode_frame_for_wire(self, frame: Frame) -> ScaledFrame | None:
        a = self.agent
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
        return scaled

    def _enqueue_for_execution(self, c: NativeVoiceTurn) -> None:
        if c.enqueued or c.cancel_event.is_set() or self._closed:
            return
        c.enqueued = True
        if self.current is c:
            self.current = None
        self._close_local_gate_for(c)
        self.agent._queue.put_nowait(("native_vad", c))

    async def _run_native_vad_session(
        self,
        c: NativeVoiceTurn,
        *,
        prev_turn_task: asyncio.Task[Any] | None = None,
        prev_session_task: asyncio.Task[Any] | None = None,
        extra_prev_tasks: tuple[asyncio.Task[Any], ...] = (),
    ) -> None:
        a = self.agent
        adapter = a.adapter
        assert isinstance(adapter, QwenRealtimeAdapter)
        tx_task: asyncio.Task[None] | None = None
        eof_watchdog: asyncio.Task[None] | None = None
        tx_failed = False
        try:
            # Drain any cancelled previous turn or superseded native session before touching the socket.
            pending_prev: list[asyncio.Task[Any]] = []
            seen_prev: set[int] = set()
            for t in (prev_turn_task, prev_session_task, *extra_prev_tasks):
                if t is not None and not t.done() and id(t) not in seen_prev:
                    seen_prev.add(id(t))
                    pending_prev.append(t)
            if pending_prev:
                try:
                    async with asyncio.timeout(_BARGE_IN_WAIT_TIMEOUT_S):
                        await asyncio.gather(*(asyncio.shield(t) for t in pending_prev), return_exceptions=True)
                except TimeoutError:
                    _log.warning("native_vad_prev_turn_drain_timeout key=%s", c.key)
                    await adapter.retire_socket(abort=True, preserve_goal=not c.retire_prev_ws)

            preempted_prev, c.preempted_turn = c.preempted_turn, None
            if (
                preempted_prev is not None
                and preempted_prev.authorized()
                and preempted_prev.authority == c.authority
                and preempted_prev.blocked is None
                and a._authority_block_reason(preempted_prev.authority) is None
                and not getattr(a, "_memory_revoked", False)
                and not preempted_prev.audio_only_confirm
                and not preempted_prev.has_discarded_frame()
                and (preempted_prev.raw_frame is None or a.s.frame_hold(preempted_prev.raw_frame) is None)
                and (c.created_mono - preempted_prev.created_mono) <= _ZERO_SE_FRAGMENT_MAX_AGE_S
            ):
                raw_frag = (preempted_prev.transcript or preempted_prev.transcript_partial).strip()
                if raw_frag:
                    c.preempted_fragment = _sanitize_pinned_voice_transcript(raw_frag)

            if c.cancel_event.is_set() or self._closed:
                return
            if (
                a._pending_confirm is not None
                and not c.audio_only_confirm
                and c.created_mono < a._pending_confirm.created_at
            ):
                self._evaluate(c, "discarded", "stale_confirm")
                c.cancel_event.set()
                c.stop_tx()
                self._close_local_gate_for(c)
                if self.current is c:
                    self.current = None
                return

            pending_after_drain = (
                a._effective_pending_confirm() if hasattr(a, "_effective_pending_confirm") else a._pending_confirm
            )
            if pending_after_drain is not None:
                c.audio_only_confirm = True
                c.pending_confirm_summary = pending_after_drain.summary
                c.pending_confirm_verb = str(getattr(getattr(pending_after_drain, "cmd", None), "verb", "") or "")
            elif c.audio_only_confirm:
                c.audio_only_confirm = False
                c.pending_confirm_summary = ""
                c.pending_confirm_verb = ""
                if a._authority_block_reason(c.authority) or a.s.frame_hold() is not None:
                    c.cancel_event.set()
                    c.stop_tx()
                    return

            base_prompt = a._effective_base_prompt()
            if base_prompt != a.context.system_prompt:
                a.context.system_prompt = base_prompt

            paused_goal = bool((a._takeover_paused or a._checkpoint_paused) and a._has_resumable_goal())
            preserve_goal = bool(paused_goal or (a._pending_ask_options and a._has_resumable_goal()))
            continuing = bool(
                c.steering
                or preserve_goal
                or a._pending_ask_options
                or c.audio_only_confirm
                or a._pending_confirm is not None
            )
            c.continuing = continuing
            needs_clean_reset = (
                bool(adapter.needs_clean_reset_for_independent_turn())
                if hasattr(adapter, "needs_clean_reset_for_independent_turn")
                else False
            )
            if not continuing and (c.retire_prev_ws or needs_clean_reset):
                if getattr(adapter, "_ws", None) is not None and hasattr(adapter, "_ws_clean_resets"):
                    adapter._ws_clean_resets = int(getattr(adapter, "_ws_clean_resets", 0) or 0) + 1
                await adapter.retire_socket(abort=c.retire_prev_ws, preserve_goal=False)
                if c.cancel_event.is_set() or self._closed:
                    return

            cand_ctrl_frame: Frame | None = None
            controls_task: asyncio.Task[Any] | None = None
            if (
                not c.audio_only_confirm
                and a._pending_confirm is None
                and getattr(a.s, "mode", None) in ("drive", "background")
                and not getattr(a.s, "local", False)
                and "ax.controls" in getattr(a.s, "capabilities", ())
                and hasattr(a, "_sense_step_controls")
            ):
                ring = getattr(a.s, "ring", None)
                cand_ctrl = (ring.newest() if ring is not None else None) or getattr(a, "_latest_frame", None)
                if cand_ctrl is not None and self._can_upload_turn(c, frame=cand_ctrl):
                    displays = getattr(a.s, "displays", None)
                    if (
                        isinstance(displays, dict)
                        and displays
                        and not cand_ctrl.meta.get("meta_received")
                        and not cand_ctrl.meta.get("discarded")
                        and hasattr(a.s, "wait_for_frame_meta")
                    ):
                        await a.s.wait_for_frame_meta(cand_ctrl)
                    if c.cancel_event.is_set() or self._closed:
                        return
                    if self._can_upload_turn(c, frame=cand_ctrl):
                        cand_ctrl_frame = cand_ctrl
                        controls_task = asyncio.create_task(
                            a._sense_step_controls(cand_ctrl_frame),
                            name=f"qwen-native-vad-controls-{c.key[1]}",
                        )

            try:
                prev_ws = getattr(adapter, "_ws", None)
                await adapter.open_native_vad(
                    a.context.system_prompt,
                    vad_type=self.vad_type,
                    enable_transcription=self.enable_transcription,
                )
                reused_warm = prev_ws is not None and getattr(adapter, "_ws", None) is prev_ws
                if adapter._ws is not None:
                    self.connected = True
                    c.session_ws = adapter._ws
                if self._closed:
                    if (
                        c.session_ws is not None
                        and getattr(adapter, "_ws", None) is c.session_ws
                        and hasattr(adapter, "retire_socket")
                    ):
                        with suppress(Exception):
                            await adapter.retire_socket(abort=True, preserve_goal=False)
                    return
                if c.cancel_event.is_set():
                    return

                extra_parts: list[str] = []
                if c.audio_only_confirm and c.pending_confirm_summary:
                    if c.pending_confirm_verb == "quit_self":
                        extra_parts.append(
                            f"[高危操作待用户语音确认：{c.pending_confirm_summary}。"
                            "为防止屏幕内容干扰确认判断，本步未附带屏幕画面，请严格仅根据用户这段语音决定："
                            "只有当用户明确、清晰地回答同意退出（如说“确定/确认/是的/确定退出/确认退出/退出吧/yes/confirm”）时，才输出一行 confirm_allow；"
                            "若用户拒绝或取消（如说“取消/不退了/别退出/不要/算了/no/cancel”），请只输出一行 confirm_deny；"
                            "若这段音频只是环境杂音、呼吸声、停顿、含糊语气词（如“嗯/啊/呃”）或未明确表态，严禁输出 confirm_allow，请只输出一行 done；"
                            "若用户提出了其他新的指令，请忽略本次待确认动作，如需查看最新画面再操作请先输出 inspect，或直接按用户新指令操作。]"
                        )
                    else:
                        extra_parts.append(
                            f"[高危操作待用户语音确认：{c.pending_confirm_summary}。"
                            "为防止屏幕内容干扰确认判断，本步未附带屏幕画面，请严格仅根据用户这段语音决定："
                            "若用户明确同意执行（如说“允许/可以/好/发吧/发送/确认/继续”），请只输出一行 confirm_allow；"
                            "若用户拒绝或取消（如说“取消/别发/算了/不要”），请只输出一行 confirm_deny；"
                            "若这段音频只是环境杂音、呼吸声、停顿或含糊语气词，严禁输出 confirm_allow，请只输出一行 done；"
                            "若用户提出了修改内容或新的指令，请忽略本次待确认动作，如需查看最新画面再操作请先输出 inspect，或直接按用户新指令操作。]"
                        )
                elif c.barge_in:
                    extra_parts.append(_BARGE_IN_ANCHOR)
                elif paused_goal:
                    extra_parts.append(
                        "[A previous task was paused after takeover or checkpoint. "
                        "If the user says to continue/resume, continue that earlier goal using the latest screen; "
                        "if the user gives a new instruction, follow the new instruction.]"
                    )
                elif c.preempted_fragment:
                    extra_parts.append(
                        f"[Unfinished preceding speech fragment (not executed yet): {c.preempted_fragment}. "
                        "If the new audio continues this sentence, combine them; "
                        "if the new audio is a new or corrected request, follow only the new audio.]"
                    )
                if not c.audio_only_confirm and a._pending_confirm is None:
                    cursor = a._cursor_from_pointer()
                    if cursor is not None:
                        c.sent_cursor = cursor
                        _, _, (cx, cy) = cursor
                        extra_parts.append(f"cursor=({cx},{cy})")

                if a._voice_question and not (c.steering or c.audio_only_confirm):
                    extra_parts.append(a._voice_question)
                a.context.begin_voice(continuing=continuing)
                state_dict = getattr(a.s, "state", None)
                if not c.audio_only_confirm and getattr(a.s, "mode", None) in ("drive", "background"):
                    from freefall.stardive.focus_policy import format_frontmost_app_note

                    frontmost_note = format_frontmost_app_note(
                        state_dict,
                        mode=getattr(a.s, "mode", None),
                        background_target=getattr(a.s, "background_target", None),
                    )
                    if frontmost_note:
                        extra_parts.append(frontmost_note)

                sensed_table: Any = None
                if controls_task is not None:
                    if not controls_task.done():
                        cancel_wait = asyncio.create_task(c.cancel_event.wait())
                        try:
                            done_set, _ = await asyncio.wait(
                                {controls_task, cancel_wait},
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                        finally:
                            if not cancel_wait.done():
                                cancel_wait.cancel()
                                with suppress(asyncio.CancelledError, Exception):
                                    await cancel_wait
                            elif not cancel_wait.cancelled():
                                with suppress(Exception):
                                    cancel_wait.exception()
                        if controls_task not in done_set:
                            return
                    with suppress(asyncio.CancelledError, Exception):
                        sensed_table = controls_task.result()
                    controls_task = None
                    if self._closed or c.cancel_event.is_set():
                        return
                base_extra_parts = list(extra_parts)
                ring = getattr(a.s, "ring", None)
                latest_ctrl_target = (
                    (ring.newest() if ring is not None else None)
                    or getattr(a, "_latest_frame", None)
                    or cand_ctrl_frame
                )
                if (
                    sensed_table is not None
                    and cand_ctrl_frame is not None
                    and not c.audio_only_confirm
                    and a._pending_confirm is None
                    and getattr(a.s, "mode", None) in ("drive", "background")
                    and not getattr(a.s, "local", False)
                    and self._can_upload_turn(c, frame=cand_ctrl_frame)
                    and (
                        not hasattr(a, "_controls_table_compatible_with_frame")
                        or a._controls_table_compatible_with_frame(
                            sensed_table,
                            cand_ctrl_frame,
                            latest_ctrl_target,
                        )
                    )
                ):
                    from freefall.server.controls import format_live_controls_context

                    controls_note = format_live_controls_context(sensed_table)
                    if controls_note:
                        c.controls_table = sensed_table
                        c.controls_frame = cand_ctrl_frame
                        extra_parts.append(controls_note)
            finally:
                if controls_task is not None:
                    if not controls_task.done():
                        controls_task.cancel()
                        with suppress(asyncio.CancelledError, Exception):
                            await controls_task
                    elif not controls_task.cancelled():
                        with suppress(Exception):
                            controls_task.exception()
            fg_app = str(state_dict.get("frontmost_app") or "") if isinstance(state_dict, dict) else ""
            if hasattr(a.context, "set_recall_hint"):
                recall_query = a.context.active_primary_goal_text if continuing else c.preempted_fragment
                a.context.set_recall_hint(query=recall_query, frontmost_app=fg_app)
            if self._closed or c.cancel_event.is_set() or c.has_discarded_frame() or not self._can_upload_turn(c):
                return

            def _record_controls_upload(ws_obj: Any, frame_obj: Frame) -> None:
                if not any(f is frame_obj for f in c.uploaded_frames):
                    c.uploaded_frames.append(frame_obj)
                if ws_obj is not None:
                    self._record_uploaded_frame(ws_obj, frame_obj)
                    if hasattr(a, "_record_uploaded_frame"):
                        a._record_uploaded_frame(ws_obj, frame_obj)

            extra_text = "\n".join(extra_parts)
            if c.controls_frame is not None:
                _record_controls_upload(getattr(adapter, "_ws", None), c.controls_frame)
            try:
                prep = await adapter.prepare_native_vad_turn(
                    a.context,
                    steering=c.steering,
                    preserve_paused_goal=preserve_goal,
                    extra_text=extra_text,
                )
            except Exception as exc:
                if (
                    not reused_warm
                    or c.first_audio_sent
                    or c.cancel_event.is_set()
                    or self._closed
                    or c.has_discarded_frame()
                    or not _is_retryable_warm_drop(exc)
                ):
                    raise
                _log.info(
                    "native_vad_warm_prepare_retry key=%s exc_type=%s err=%s",
                    c.key,
                    type(exc).__name__,
                    _safe_exc_summary(exc),
                )
                if (
                    c.session_ws is not None
                    and getattr(adapter, "_ws", None) is c.session_ws
                    and hasattr(adapter, "retire_socket")
                ):
                    with suppress(Exception):
                        await adapter.retire_socket(abort=True, preserve_goal=True)
                c.session_ws = None
                if c.cancel_event.is_set() or self._closed or c.has_discarded_frame():
                    return
                await adapter.open_native_vad(
                    a.context.system_prompt,
                    vad_type=self.vad_type,
                    enable_transcription=self.enable_transcription,
                )
                if adapter._ws is not None:
                    self.connected = True
                    c.session_ws = adapter._ws
                if self._closed or c.cancel_event.is_set() or c.has_discarded_frame() or not self._can_upload_turn(c):
                    if (
                        (self._closed or c.has_discarded_frame())
                        and c.session_ws is not None
                        and getattr(adapter, "_ws", None) is c.session_ws
                        and hasattr(adapter, "retire_socket")
                    ):
                        with suppress(Exception):
                            await adapter.retire_socket(
                                abort=True,
                                preserve_goal=not a._memory_revoked and not self._closed,
                            )
                    return
                if c.controls_frame is not None:
                    ring = getattr(a.s, "ring", None)
                    retry_target = (
                        (ring.newest() if ring is not None else None)
                        or getattr(a, "_latest_frame", None)
                        or c.controls_frame
                    )
                    still_valid_controls = (
                        c.controls_table is not None
                        and not c.audio_only_confirm
                        and a._pending_confirm is None
                        and getattr(a.s, "mode", None) in ("drive", "background")
                        and not getattr(a.s, "local", False)
                        and self._can_upload_turn(c, frame=c.controls_frame)
                        and (
                            not hasattr(a, "_controls_table_compatible_with_frame")
                            or a._controls_table_compatible_with_frame(
                                c.controls_table,
                                c.controls_frame,
                                retry_target,
                            )
                        )
                    )
                    if still_valid_controls:
                        _record_controls_upload(getattr(adapter, "_ws", None), c.controls_frame)
                    else:
                        old_ctrl = c.controls_frame
                        c.uploaded_frames = [f for f in c.uploaded_frames if f is not old_ctrl]
                        c.controls_table = None
                        c.controls_frame = None
                        extra_text = "\n".join(base_extra_parts)
                prep = await adapter.prepare_native_vad_turn(
                    a.context,
                    steering=c.steering,
                    preserve_paused_goal=preserve_goal,
                    extra_text=extra_text,
                )
            prep_ws = prep.get("ws") if isinstance(prep, dict) else getattr(prep, "ws", None)
            if prep_ws is not None:
                c.session_ws = prep_ws
                if c.controls_frame is not None:
                    _record_controls_upload(prep_ws, c.controls_frame)
            if c.controls_frame is not None and c.controls_frame.meta.get("discarded"):
                c.frame_discarded = True
                c.controls_table = None
                c.cancel_event.set()
                c.stop_tx()
                if (
                    c.session_ws is not None
                    and getattr(adapter, "_ws", None) is c.session_ws
                    and hasattr(adapter, "retire_socket")
                ):
                    with suppress(Exception):
                        await adapter.retire_socket(
                            abort=True,
                            preserve_goal=not a._memory_revoked and not self._closed,
                        )
                return

            async def _arm_eof_watchdog() -> None:
                nonlocal eof_watchdog
                if eof_watchdog is not None or c.cancel_event.is_set() or c.server_speech_stopped:
                    return
                wait_s = min(
                    self.unstarted_silence_ms / 1000.0,
                    max(0.05, float(getattr(adapter, "timeout_s", 15.0) or 15.0)),
                )

                async def _expire_eof() -> None:
                    await asyncio.sleep(wait_s)
                    if not c.cancel_event.is_set() and not c.server_speech_stopped:
                        _log.info("native_vad_eof_silence_abort key=%s wait_s=%.2f", c.key, wait_s)
                        c.idle_abort_event.set()
                        c.stop_tx()
                        self._close_local_gate_for(c)

                eof_watchdog = asyncio.create_task(_expire_eof(), name=f"qwen-native-vad-eof-{c.key[1]}")

            async def _tx_pump() -> None:
                sent_first_audio = False
                while not c.cancel_event.is_set() and not c.server_speech_stopped:
                    item = await c.tx_queue.get()
                    if item is None:
                        await _arm_eof_watchdog()
                        break
                    item_kind, payload = item
                    if item_kind == "audio":
                        if not payload:
                            continue
                        if not sent_first_audio:
                            # Pre-encode the initial frame before the first audio append so
                            # audio -> image happen back-to-back without yielding to a thread
                            # pool where a fast server speech_stopped could beat the image.
                            initial = None
                            initial_scaled = None
                            if not c.audio_only_confirm and a._pending_confirm is None:
                                cand_init = a.s.ring.newest() or a._latest_frame
                                if cand_init is not None and self._can_upload_turn(c, frame=cand_init):
                                    displays = getattr(a.s, "displays", None)
                                    if (
                                        isinstance(displays, dict)
                                        and displays
                                        and not cand_init.meta.get("meta_received")
                                        and not cand_init.meta.get("discarded")
                                        and hasattr(a.s, "wait_for_frame_meta")
                                    ):
                                        await a.s.wait_for_frame_meta(cand_init)
                                    if self._can_upload_turn(c, frame=cand_init):
                                        initial = cand_init
                                        initial_scaled = await self._encode_frame_for_wire(cand_init)
                            if not self._can_upload_turn(c):
                                c.cancel_event.set()
                                break
                            ok = await adapter.push_live_audio(payload)
                            if not ok:
                                raise ConnectionError("audio socket retired")
                            a.stats["live_audio_chunks_sent"] += 1
                            sent_first_audio = True
                            c.first_audio_sent = True
                            if (
                                initial is not None
                                and initial_scaled is not None
                                and self._can_upload_turn(c, frame=initial)
                            ):
                                ws_before = getattr(adapter, "_ws", None)
                                if ws_before is not None:
                                    c.session_ws = ws_before
                                c.uploaded_frames.append(initial)
                                self._record_uploaded_frame(ws_before, initial)
                                if hasattr(a, "_record_uploaded_frame"):
                                    a._record_uploaded_frame(ws_before, initial)
                                pushed_init = await adapter.push_native_vad_image(initial_scaled)
                                if initial.meta.get("discarded"):
                                    c.frame_discarded = True
                                    c.cancel_event.set()
                                    break
                                if pushed_init:
                                    c.raw_frame = initial
                                    c.scaled_frame = initial_scaled
                                    c.last_frame_seq = initial.seq
                                    c.last_frame_sent_at = self.clock()
                                    c.frames_sent += 1
                        else:
                            if not self._can_upload_turn(c):
                                c.cancel_event.set()
                                break
                            ok = await adapter.push_live_audio(payload)
                            if not ok:
                                raise ConnectionError("audio socket retired")
                            a.stats["live_audio_chunks_sent"] += 1
                    elif item_kind == "frame" and sent_first_audio:
                        cand = c.pending_frame
                        c.pending_frame = None
                        if cand is None or c.frames_sent >= self.max_speech_sync_frames:
                            continue
                        if not self._can_upload_turn(c, frame=cand):
                            continue
                        if cand.seq <= c.last_frame_seq:
                            continue
                        if (
                            c.last_frame_sent_at > 0
                            and (self.clock() - c.last_frame_sent_at) < self.frame_sync_interval_s
                        ):
                            continue
                        displays = getattr(a.s, "displays", None)
                        if (
                            isinstance(displays, dict)
                            and displays
                            and not cand.meta.get("meta_received")
                            and not cand.meta.get("discarded")
                            and hasattr(a.s, "wait_for_frame_meta")
                        ):
                            await a.s.wait_for_frame_meta(cand)
                        if (
                            not self._can_upload_turn(c, frame=cand)
                            or cand.seq <= c.last_frame_seq
                            or c.frames_sent >= self.max_speech_sync_frames
                        ):
                            continue
                        if c.raw_frame is not None and _frame_visually_unchanged_for_speech_sync(c.raw_frame, cand):
                            continue
                        scaled = await self._encode_frame_for_wire(cand)
                        if scaled is not None and self._can_upload_turn(c, frame=cand) and cand.seq > c.last_frame_seq:
                            ws_before = getattr(adapter, "_ws", None)
                            if ws_before is not None:
                                c.session_ws = ws_before
                            c.uploaded_frames.append(cand)
                            self._record_uploaded_frame(ws_before, cand)
                            if hasattr(a, "_record_uploaded_frame"):
                                a._record_uploaded_frame(ws_before, cand)
                            pushed_cand = await adapter.push_native_vad_image(scaled)
                            if cand.meta.get("discarded"):
                                c.frame_discarded = True
                                c.cancel_event.set()
                                break
                            if pushed_cand:
                                c.raw_frame = cand
                                c.scaled_frame = scaled
                                c.last_frame_seq = cand.seq
                                c.last_frame_sent_at = self.clock()
                                c.frames_sent += 1

            tx_task = asyncio.create_task(_tx_pump(), name=f"qwen-native-vad-tx-{c.key[1]}")
            c.tx_task = tx_task
            tx_error: list[BaseException] = []

            def _on_tx_done(task: asyncio.Task[None]) -> None:
                nonlocal tx_failed
                if task.cancelled():
                    return
                exc = task.exception()
                if exc is not None:
                    tx_error.append(exc)
                    if not c.cancel_event.is_set():
                        tx_failed = True
                    c.cancel_event.set()

            tx_task.add_done_callback(_on_tx_done)

            def _on_speech_started() -> None:
                c.server_speech_started = True
                _log.debug("native_vad_speech_started key=%s", c.key)

            def _on_speech_stopped() -> None:
                c.stop_tx()
                self._enqueue_for_execution(c)

            def _on_transcript_delta(preview: str) -> None:
                c.transcript_partial = preview

            def _on_transcript_completed(text: str) -> None:
                c.transcript = text

            def _on_delta(delta: str) -> None:
                if c.transcript:
                    c.response_ready.set()
                if not c.enqueued:
                    c.stop_tx()
                    self._enqueue_for_execution(c)
                with suppress(asyncio.QueueFull):
                    c.delta_queue.put_nowait(delta)

            read_extra: dict[str, Any] = {}
            if c.audio_only_confirm and self.enable_transcription and c.pending_confirm_verb == "quit_self":
                read_extra["wait_for_transcript_s"] = 0.45
            c.reading_response = True
            try:
                tel = await adapter.read_native_vad_turn(
                    context=a.context,
                    prep=prep,
                    cancel_event=c.cancel_event,
                    idle_abort_event=c.idle_abort_event,
                    preserve_goal_on_cancel=lambda: bool(
                        c.preserve_goal_on_cancel
                        and not getattr(a, "_memory_revoked", False)
                        and not self._closed
                        and not c.has_discarded_frame()
                    ),
                    on_speech_started=_on_speech_started,
                    on_speech_stopped=_on_speech_stopped,
                    on_transcript_delta=_on_transcript_delta,
                    on_transcript_completed=_on_transcript_completed,
                    on_delta=_on_delta,
                    output_ids=c.output_ids,
                    **read_extra,
                )
            finally:
                c.reading_response = False
            c.telemetry = tel

            # Stop TX pump cleanly once reader finishes.
            c.stop_tx()
            if not tx_task.done():
                tx_task.cancel()
            await asyncio.gather(tx_task, return_exceptions=True)
            if tx_error:
                raise tx_error[0]

            if tel.error == "native_vad_idle_filtered":
                self._evaluate(c, "discarded", "native_vad_filtered")
                if self.current is c:
                    self.current = None
                self._close_local_gate_for(c)
                self.arm_idle_disconnect()
                return

            if tel.raw_text and not tel.error and not tel.cancelled:
                self._last_nonfatal_error_reply_at = float("-inf")

            if not c.enqueued and not c.cancel_event.is_set() and not self._closed:
                if tel.raw_text or tel.error:
                    self._enqueue_for_execution(c)
                else:
                    self._evaluate(c, "discarded", "empty_response")
                    if self.current is c:
                        self.current = None
                    self._close_local_gate_for(c)
                    self.arm_idle_disconnect()
            else:
                self._evaluate(c, "finished", f"native_{adapter.active_vad_type or self.vad_type}")
        except asyncio.CancelledError:
            c.stop_tx()
            if tx_task is not None and not tx_task.done():
                tx_task.cancel()
                await asyncio.gather(tx_task, return_exceptions=True)
            raise
        except Exception as exc:
            c.error = exc
            c.stop_tx()
            if tx_task is not None and not tx_task.done():
                tx_task.cancel()
                await asyncio.gather(tx_task, return_exceptions=True)
            _log.warning(
                "native_vad_session_failed key=%s exc_type=%s err=%s",
                c.key,
                type(exc).__name__,
                _safe_exc_summary(exc),
            )
            if self.current is c:
                self.current = None
            self._close_local_gate_for(c)
            if (
                c.session_ws is not None
                and getattr(adapter, "_ws", None) is c.session_ws
                and hasattr(adapter, "retire_socket")
            ):
                with suppress(Exception):
                    await adapter.retire_socket(
                        abort=True,
                        preserve_goal=not is_fatal_hosted_error(exc)
                        and not getattr(a, "_memory_revoked", False)
                        and not self._closed,
                    )
            if not c.enqueued and (tx_failed or not c.cancel_event.is_set()) and not self._closed:
                a.stats["last_error"] = type(exc).__name__
                message = hosted_error(exc) if a._hosted else direct_error(exc)
                always_emit = (
                    is_fatal_hosted_error(exc)
                    or (not self.connected and isinstance(exc, HostedError))
                    or (isinstance(exc, GatewayRefusal) and exc.status_code in (402, 429))
                    or (isinstance(exc, ConnectionClosed) and exc.rcvd is not None and exc.rcvd.code == 4429)
                )
                now = self.clock()
                if always_emit or (now - self._last_nonfatal_error_reply_at) >= _ERROR_REPLY_COOLDOWN_S:
                    if not always_emit:
                        self._last_nonfatal_error_reply_at = now
                    await a._emit_reply(message, text_input=False)
                self.report_dial_failure(exc)
        finally:
            c.response_ready.set()
            if eof_watchdog is not None and not eof_watchdog.done():
                eof_watchdog.cancel()
                with suppress(Exception):
                    await asyncio.gather(eof_watchdog, return_exceptions=True)
            with suppress(asyncio.QueueFull):
                c.delta_queue.put_nowait(None)
            if c.has_discarded_frame():
                c.frame_discarded = True
                cur_ws = getattr(a.adapter, "_ws", None)
                if (
                    c.session_ws is not None
                    and cur_ws is c.session_ws
                    and getattr(a.adapter, "arch", "") == "realtime_ws"
                    and hasattr(a.adapter, "retire_socket")
                ):
                    with suppress(Exception):
                        await a.adapter.retire_socket(
                            abort=True,
                            preserve_goal=not getattr(a, "_memory_revoked", False) and not getattr(a, "_closed", False),
                        )
            if not c.enqueued:
                if self.current is c:
                    self.current = None
                if not self.has_pending_speech():
                    self.agent._should_retire_paused()

    async def run(self, c: NativeVoiceTurn) -> None:
        a = self.agent
        self.active = c
        pending = getattr(self, "_pending_run_turn", None)
        if pending is not None and pending[1] is c:
            self._pending_run_turn = None
        retired_for_discard = False
        try:

            async def _retire_if_discarded(*, notify: bool) -> bool:
                nonlocal retired_for_discard
                if not c.has_discarded_frame():
                    return False
                c.frame_discarded = True
                c.cancel_event.set()
                c.stop_tx()
                if c.session_task is not None and not c.session_task.done():
                    await asyncio.gather(c.session_task, return_exceptions=True)
                cur_ws = getattr(a.adapter, "_ws", None)
                if (
                    not retired_for_discard
                    and cur_ws is not None
                    and (c.session_ws is None or cur_ws is c.session_ws)
                    and getattr(a.adapter, "arch", "") == "realtime_ws"
                    and hasattr(a.adapter, "retire_socket")
                ):
                    retired_for_discard = True
                    await a.adapter.retire_socket(
                        abort=True,
                        preserve_goal=not getattr(a, "_memory_revoked", False) and not getattr(a, "_closed", False),
                    )
                if (
                    notify
                    and c.authorized()
                    and not getattr(a, "_closed", False)
                    and not getattr(getattr(a, "s", None), "stopping", False)
                    and not (hasattr(a, "_cancel_event") and a._cancel_event.is_set())
                    and hasattr(a, "_reject_blocked")
                    and self._should_emit_blocked_reject("frame_held")
                ):
                    await a._reject_blocked("frame_held")
                return True

            if not c.authorized() or a._authority_block_reason(c.authority):
                c.cancel_event.set()
                c.stop_tx()
                if c.session_task is not None and not c.session_task.done():
                    await asyncio.gather(c.session_task, return_exceptions=True)
                await _retire_if_discarded(notify=False)
                return
            if await _retire_if_discarded(notify=True):
                return
            # No separate ASR request or timeout. If the first token races a
            # transcript, the existing reader buffers until response completion.
            if c.session_task is not None and (
                (not c.audio_only_confirm and a._pending_confirm is None)
                or (
                    self.enable_transcription
                    and (
                        (c.audio_only_confirm and c.pending_confirm_verb == "quit_self")
                        or a._is_self_quit_confirm_pending()
                    )
                )
            ):
                await c.response_ready.wait()
                if await _retire_if_discarded(notify=True):
                    return
                if c.cancel_event.is_set() or a._authority_block_reason(c.authority) or not c.authorized():
                    c.cancel_event.set()
                    c.stop_tx()
                    if not c.session_task.done():
                        await asyncio.gather(c.session_task, return_exceptions=True)
                    await _retire_if_discarded(notify=False)
                    return
            if c.steering:
                a.context.steering = True
            c.execution_started = True
            await a._run_utterance(
                bytes(c.pcm_buf),
                "",
                interrupted=c.barge_in or c.steering,
                authority=c.authority,
                local_transcript=c.transcript,
                audio_seq=c.seq,
                speech_cursor=c.sent_cursor,
                prestreamed_audio=True,
                utterance_started_at=c.created_mono,
                native_vad_turn=c,
            )
        finally:
            c.exiting_run = True
            a.context.steering = False
            self.active = None
            pending = getattr(self, "_pending_run_turn", None)
            if pending is not None and pending[1] is c:
                self._pending_run_turn = None
            if c.session_task is not None and not c.session_task.done():
                c.cancel_event.set()
                c.stop_tx()
                if not c.reading_response:
                    c.session_task.cancel()
                self._track_cleanup(c.session_task)
            if not retired_for_discard and c.has_discarded_frame():
                cur_ws = getattr(a.adapter, "_ws", None)
                if (
                    cur_ws is not None
                    and (c.session_ws is None or cur_ws is c.session_ws)
                    and getattr(a.adapter, "arch", "") == "realtime_ws"
                    and hasattr(a.adapter, "retire_socket")
                ):
                    with suppress(Exception):
                        await a.adapter.retire_socket(
                            abort=True,
                            preserve_goal=not getattr(a, "_memory_revoked", False) and not getattr(a, "_closed", False),
                        )
            self.arm_idle_disconnect()
