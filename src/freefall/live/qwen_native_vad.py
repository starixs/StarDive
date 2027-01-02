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
import math
import os
import re
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from copy import copy
from dataclasses import dataclass, field
from functools import partial
from statistics import median
from typing import TYPE_CHECKING, Any, AsyncIterator, Awaitable, Callable

from websockets.exceptions import ConnectionClosed

from freefall.audio import local_speech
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
from freefall.server.action_approval import sensitive_intent as is_sensitive_intent
from freefall.stardive.arbiter import BargeInArbiter
from freefall.stardive.audio import CHUNK_BYTES, SAMPLE_RATE, is_filler_transcript, pcm_rms
from freefall.stardive.audio_gate import DEFAULT_PRODUCTION_MAX_UTTERANCE_MS, AudioGate
from freefall.stardive.context import contains_sensitive_secret
from freefall.stardive.intent import is_readonly_intent, readonly_instruction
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
# Reset continuous voiced streak after >= 80 ms silence (4 silent frames) so scattered
# keyboard/ambient blips cannot sum over seconds into a false barge-in while preserving
# brief inter-syllable stops (20-60 ms).
_BARGE_IN_STREAK_RESET_SILENCE_MS = 80
# Two-phase busy barge-in (HOLD -> ARBITRATE -> RELEASE / ABORT / STEER) bounds:
# while held, new mutating desktop actions are frozen; probe resolves on a brief pause,
# a bounded speech prefix, or a hard wall-clock ceiling so HOLD never stalls.
_BUSY_PROBE_PAUSE_MS = 180
_BUSY_PROBE_PREFIX_VOICED_MS = 420
_BUSY_PROBE_REPROBE_VOICED_MS = 720
_BUSY_PROBE_MAX_WAIT_S = 0.60
_BUSY_PROBE_ASR_TIMEOUT_S = 0.45
# Idle far-field filtering scaled by mic sensitivity mode (`quiet` 0.25x, `auto` 0.40x, `nearfield` 0.50x):
# defer WS dial/upload while idle when speech energy stays below max(gate_min_rms, ratio * owner_rms);
# silently discard once local silence reaches 360 ms or sustained low-volume chatter reaches 800 ms,
# while preserving lossless pcm_buf upload if sustained volume rises over a 300 ms window or explicit PTT flushes.
IDLE_FARFIELD_RATIO = 0.40
IDLE_FARFIELD_RATIO_QUIET = 0.25
IDLE_FARFIELD_RATIO_NEARFIELD = 0.50
IDLE_FARFIELD_WINDOW_FRAMES = 15  # 300 ms @ 20 ms/frame
IDLE_FARFIELD_SILENCE_DISCARD_MS = 360
IDLE_FARFIELD_MAX_DEFER_VOICED_MS = 800
# Busy far-field and adaptive high-noise backoff thresholds:
# >= 3 absorbed busy utterances within 15 s raises busy far-field floor to 0.55x and keeps
# candidates < 0.65 * owner_rms on non-blocking async probe (no Phase-1 HOLD freeze).
BUSY_FARFIELD_RATIO = 0.35
BUSY_HIGH_NOISE_WINDOW_S = 15.0
BUSY_HIGH_NOISE_ABSORB_THRESHOLD = 3
BUSY_HIGH_NOISE_FARFIELD_RATIO = 0.55
BUSY_HIGH_NOISE_NONBLOCKING_RATIO = 0.65
COLD_START_OWNER_RMS_MIN = 800.0
_EMPTY_DONE_RE = re.compile(r"^done(?:\s+[\"'`.,。！？…:：;\-–—]*\s*)?$", re.IGNORECASE)
# Short trailing silence padded only on explicit flush/short-speaker-lock completion so
# server VAD can finalize cleanly when mic input ends abruptly.
FLUSH_TRAILING_SILENCE_BYTES = CHUNK_BYTES * 45  # 900 ms @ 16 kHz PCM16
_GATE_ERROR_EMIT_COOLDOWN_S = 5.0
_ERROR_REPLY_COOLDOWN_S = 10.0
_BLOCKED_REJECT_COOLDOWN_S = 2.5
_POST_HOLD_FRAME_WAIT_S = 0.45
_SHORT_SPEAKER_FINALIZE_SILENCE_MS = 650
_BARGE_IN_WAIT_TIMEOUT_S = 1.5
_ZERO_SE_FRAGMENT_MAX_AGE_S = 6.0
_NATIVE_SPEECH_EVENT_KINDS = frozenset({"begin", "open", "audio", "close", "flush", "speaker", "busy_probe"})
_BARGE_IN_ANCHOR = (
    "[VOICE BARGE-IN: User interrupted an ongoing task. Listen carefully to the new audio. "
    "If the user asked to stop or cancel, reply with `done 已停止` and perform no desktop actions. "
    "If the user corrected or redirected the task, check the latest screen and adjust without "
    "repeating already-dispatched actions. Ignore pure noise or meaningless fillers.]"
)
_UNCONFIRMED_DISPATCH_NOTE = (
    "[EXECUTION FACT: A desktop action from the interrupted step was already dispatched with "
    "unconfirmed/unknown delivery status. Do NOT assume it was unexecuted or blindly repeat "
    "the same click/send without first verifying the latest screen.]"
)
_FRAGMENT_SEP_RE = re.compile(r"[\s，。、！？；：,.!?;:'\"“”‘’()（）\[\]【】—…·`~]+")


def _fragment_variants(parts: list[str]) -> list[str]:
    joined = " ".join(parts)
    variants = list(parts)
    for text in (joined, _FRAGMENT_SEP_RE.sub(" ", joined).strip(), _FRAGMENT_SEP_RE.sub("", joined)):
        if text and text not in variants:
            variants.append(text)
    return variants


def _readonly_fragments(parts: list[str]) -> list[str]:
    # Recover operands before removing punctuation. A boundary may separate
    # whole words or split a single word (e.g. "ty" + "pe"). Preserve the
    # original positions so a restriction outside a quoted value still wins.
    for separator in (" ", ""):
        joined = separator.join(parts)
        # The synthetic space in 这部 + 分别执行 must not turn the end
        # of 部分 into a separate word. Inspect compounds on the tight join.
        instruction = readonly_instruction(joined, compounds=not separator or len(parts) == 1)
        if instruction != joined:
            fragments = []
            offset = 0
            for part in parts:
                fragments.append(instruction[offset : offset + len(part)])
                offset += len(part) + len(separator)
            parts = fragments
        if len(parts) == 1:
            break
    return parts


def analyze_fragment_safety(*parts: str) -> tuple[bool, bool, bool]:
    """Check split voice fragments for (readonly, sensitive_intent, contains_secret).

    Evaluates each fragment, space-joined text, punctuation-normalized space-joined text,
    and punctuation/whitespace-stripped tight text so ASR-inserted punctuation (e.g.
    `不要` + `帮我，` + `点击中间` or `验` + `证。` + `码 000000` or `verification,` + `code 000000`)
    cannot bypass read-only or secret redaction checks.
    """
    cleaned = [p.strip() for p in parts if p and p.strip()]
    if not cleaned:
        return False, False, False
    variants = _fragment_variants(cleaned)
    instructions = _readonly_fragments(cleaned)
    readonly_variants = _fragment_variants(instructions) if instructions is not cleaned else variants
    readonly = any(is_readonly_intent(v) for v in readonly_variants)
    if not readonly and len(instructions) > 1:
        readonly = is_readonly_intent("".join(instructions))
    # Sensitive intent and secret checks always see the complete original data.
    has_secret = any(contains_sensitive_secret(v) for v in variants)
    sensitive = has_secret or any(is_sensitive_intent(v) for v in variants)
    return readonly, sensitive, has_secret


def _pcm_frame_rms_samples(pcm: bytes) -> list[float]:
    """Return 20 ms frame RMS levels for a 16 kHz PCM16 byte slice."""
    n = len(pcm)
    if n < 2:
        return []
    if n <= CHUNK_BYTES:
        return [pcm_rms(pcm)]
    out: list[float] = []
    for off in range(0, n - CHUNK_BYTES + 1, CHUNK_BYTES):
        out.append(pcm_rms(pcm[off : off + CHUNK_BYTES]))
    rem = n % CHUNK_BYTES
    if rem >= 2:
        out.append(pcm_rms(pcm[n - rem :]))
    return out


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
    last_audio_mono: float = field(default_factory=time.monotonic)
    last_audio_wall: float = field(default_factory=time.monotonic)
    pcm_buf: bytearray = field(default_factory=bytearray)
    pending_batch: bytearray = field(default_factory=bytearray)
    voiced_ms: int = 0
    barge_in_threshold_ms: int = BARGE_IN_MIN_VOICED_MS
    voiced_streak_ms: int = 0
    max_voiced_streak_ms: int = 0
    _streak_tracked: bool = False
    barge_in_voiced_reached: bool = False
    holding_dispatch: bool = False
    hold_watchdog_task: asyncio.Task[None] | None = None
    busy_probe_task: asyncio.Task[None] | None = None
    busy_probe_pending: bool = False
    busy_probe_approved: bool = False
    busy_probe_attempts: int = 0
    busy_probe_absorbed: bool = False
    busy_probe_absorbed_voiced_ms: int = 0
    busy_probe_reprobed: bool = False
    barge_absorbed_counted: bool = False
    onset_rms: float = 0.0
    voiced_rms_samples: list[float] = field(default_factory=list)
    owner_rms_recorded: bool = False
    provisional_owner_rms: bool = False
    pending_pad_trailing_silence: bool = False
    pending_allow_short_barge_in: bool = False
    post_hold_waited: bool = False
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
    dispatch_pending: bool = False
    dispatch_sent_count: int = 0
    dispatch_acked: int = 0
    onset_unconfirmed_dispatch_seq: int = 0
    reply_emitted: bool = False
    preserve_goal_on_cancel: bool = False
    retire_prev_ws: bool = False
    preempted_fragment: str = ""
    fragment_origin_mono: float = 0.0
    inherited_readonly: bool = False
    inherited_sensitive: bool = False
    inherited_unconfirmed_dispatch: bool = False
    preempted_turn: NativeVoiceTurn | None = None
    interrupted_turn: NativeVoiceTurn | None = None
    blocked: str | None = None
    permit: SpeakerExecutionLock | None = None
    verification: asyncio.Task[Any] | None = None
    raw_frame: Frame | None = None
    scaled_frame: ScaledFrame | None = None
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

    def barge_in_ready(self) -> bool:
        """True iff this turn met its frozen continuous voiced threshold on a voiced frame."""
        if self.barge_in_threshold_ms <= 0:
            return True
        if self._streak_tracked:
            return self.barge_in_voiced_reached
        return self.voiced_ms >= self.barge_in_threshold_ms

    def has_unconfirmed_dispatch(self) -> bool:
        """True when a desktop command left or is leaving the server without confirmed ACK,
        or when this turn inherited an unconfirmed dispatch from an interrupted predecessor."""
        return bool(
            self.inherited_unconfirmed_dispatch
            or self.dispatch_pending
            or self.dispatch_sent_count > self.dispatch_acked
        )

    def has_discarded_frame(self) -> bool:
        if self.frame_discarded:
            return True
        if self.raw_frame is not None and self.raw_frame.meta.get("discarded"):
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
        busy_probe_transcriber: Callable[[bytes], Awaitable[str | None]] | None = None,
        enable_busy_probe: bool | None = None,
        hot_tail_s: float | None = None,
        clock: Callable[[], float] = time.monotonic,
        initial_owner_rms: float = 0.0,
        on_owner_rms_update: Callable[[float], None] | None = None,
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
        self._busy_probe_transcriber = busy_probe_transcriber
        self._enable_busy_probe = enable_busy_probe
        self.arbiter = BargeInArbiter()
        self._barge_holds: set[tuple[int, str]] = set()
        self._barge_absorbed_times: deque[float] = deque()
        init_rms = initial_owner_rms
        if (
            isinstance(init_rms, bool)
            or not isinstance(init_rms, (int, float))
            or not math.isfinite(init_rms)
            or init_rms <= 0.0
        ):
            sess_init = getattr(getattr(agent, "s", None), "initial_owner_speech_rms", 0.0)
            if (
                not isinstance(sess_init, bool)
                and isinstance(sess_init, (int, float))
                and math.isfinite(sess_init)
                and sess_init > 0.0
            ):
                init_rms = float(sess_init)
            else:
                init_rms = 0.0
        else:
            init_rms = float(init_rms)
        self._owner_speech_rms_p50: float = init_rms
        self._owner_rms_provisional: bool = False
        self._active_turn_cold_guard: tuple[NativeVoiceTurn, int, int, int, int] | None = None
        if on_owner_rms_update is not None:
            self._on_owner_rms_update: Callable[[float], None] | None = on_owner_rms_update
        else:
            sess_cb = getattr(getattr(agent, "s", None), "record_owner_speech_rms", None)
            self._on_owner_rms_update = sess_cb if callable(sess_cb) else None
        self.idle_farfield_filtered: int = 0
        self.barge_absorbed: int = 0
        self.barge_aborts: int = 0
        self.barge_coalesced: int = 0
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
                now_mono = float(self.clock())
                onset_tail = event.pcm16[-3200:] if len(event.pcm16) > 3200 else event.pcm16
                onset_samples = _pcm_frame_rms_samples(onset_tail)
                onset_rms = float(median(onset_samples)) if onset_samples else 0.0
                turn = NativeVoiceTurn(
                    authority=a._capture_authority(),
                    key=(self.epoch, str(event.utterance_id)),
                    onset_ts=float(event.speech_ts or time.monotonic()),
                    barge_in=busy,
                    seq=seq,
                    created_mono=now_mono,
                    last_audio_mono=now_mono,
                    last_audio_wall=time.monotonic(),
                    barge_in_threshold_ms=self.barge_in_min_voiced_ms,
                    onset_unconfirmed_dispatch_seq=int(getattr(a, "_unconfirmed_dispatch_seq", 0)),
                    onset_rms=onset_rms,
                )
                pending_confirm = (
                    a._effective_pending_confirm()
                    if hasattr(a, "_effective_pending_confirm")
                    else a._pending_confirm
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

    def on_frame_hold_cleared(self) -> None:
        """Reset blocked-reject cooldown whenever a screen-sharing hold episode clears."""
        self._last_blocked_reject = None

    def on_frame(self, frame: Frame) -> None:
        """Sync changed screen frames during active speech at <= 1 fps."""
        if self.agent.s.frame_hold(frame) is None:
            self._last_blocked_reject = None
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
            self.put("flush", (uid, "pause_flush", close_metrics))
            return True
        queued = list(getattr(self.events, "_queue", ()))
        has_speech_events = any(kind in _NATIVE_SPEECH_EVENT_KINDS for kind, _ in queued)
        has_close_or_flush = any(kind in ("close", "flush") for kind, _ in queued)
        if self.current is not None and not has_close_or_flush and not self.current.server_speech_stopped:
            self.put("flush", (int(self.current.key[1]), "pause_flush", close_metrics))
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
                self.put("flush", (pending_uid, "pause_flush", close_metrics))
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

    def _prune_barge_absorbed_times(self, now: float | None = None) -> None:
        times = getattr(self, "_barge_absorbed_times", None)
        if times is None:
            return
        ts = float(self.clock()) if now is None else float(now)
        cutoff = ts - BUSY_HIGH_NOISE_WINDOW_S
        while times and times[0] < cutoff:
            times.popleft()

    def _is_busy_high_noise(self) -> bool:
        times = getattr(self, "_barge_absorbed_times", None)
        if times is None:
            return False
        self._prune_barge_absorbed_times()
        return len(times) >= BUSY_HIGH_NOISE_ABSORB_THRESHOLD

    def _inc_barge_absorbed(self, c: NativeVoiceTurn | None = None) -> None:
        if c is not None:
            if c.barge_absorbed_counted:
                return
            c.barge_absorbed_counted = True
        self.barge_absorbed = int(getattr(self, "barge_absorbed", 0)) + 1
        self.agent.stats["barge_absorbed"] = int(self.agent.stats.get("barge_absorbed", 0)) + 1
        times = getattr(self, "_barge_absorbed_times", None)
        if times is not None:
            now = float(self.clock())
            self._prune_barge_absorbed_times(now)
            times.append(now)

    def _inc_barge_aborts(self) -> None:
        self.barge_aborts = int(getattr(self, "barge_aborts", 0)) + 1
        self.agent.stats["barge_aborts"] = int(self.agent.stats.get("barge_aborts", 0)) + 1

    def _inc_barge_coalesced(self) -> None:
        self.barge_coalesced = int(getattr(self, "barge_coalesced", 0)) + 1
        self.agent.stats["barge_coalesced"] = int(self.agent.stats.get("barge_coalesced", 0)) + 1

    def _inc_idle_farfield_filtered(self) -> None:
        self.idle_farfield_filtered = int(getattr(self, "idle_farfield_filtered", 0)) + 1
        self.agent.stats["idle_farfield_filtered"] = int(self.agent.stats.get("idle_farfield_filtered", 0)) + 1

    def _notify_owner_rms_update(self, rms: float) -> None:
        cb = getattr(self, "_on_owner_rms_update", None)
        if callable(cb) and math.isfinite(rms) and rms > 0.0:
            with suppress(Exception):
                cb(float(rms))

    def _cold_start_owner_rms_floor(self) -> float:
        gate = getattr(self, "gate", None)
        profile = getattr(gate, "profile", None)
        gate_min_rms = float(getattr(profile, "min_rms", 300.0) or 300.0)
        return max(gate_min_rms * 2.0, COLD_START_OWNER_RMS_MIN)

    @staticmethod
    def _is_empty_done_raw(raw_text: str) -> bool:
        lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
        if not lines:
            return True
        return all(bool(_EMPTY_DONE_RE.fullmatch(ln)) for ln in lines)

    def _set_provisional_owner_rms(self, c: NativeVoiceTurn, rms: float) -> bool:
        if isinstance(rms, bool) or not isinstance(rms, (int, float)) or not math.isfinite(rms) or rms <= 0.0:
            return False
        if float(getattr(self, "_owner_speech_rms_p50", 0.0) or 0.0) > 0.0:
            return False
        if float(rms) < self._cold_start_owner_rms_floor():
            return False
        self._owner_speech_rms_p50 = float(rms)
        self._owner_rms_provisional = True
        c.provisional_owner_rms = True
        c.owner_rms_recorded = True
        return True

    def rollback_provisional_owner_rms(self, cand: NativeVoiceTurn | None = None) -> bool:
        """Roll back an uncommitted cold-start provisional owner RMS baseline to 0.0."""
        if not getattr(self, "_owner_rms_provisional", False):
            return False
        if cand is not None and not getattr(cand, "provisional_owner_rms", False):
            return False
        self._owner_speech_rms_p50 = 0.0
        self._owner_rms_provisional = False
        if cand is not None:
            cand.provisional_owner_rms = False
            cand.owner_rms_recorded = False
        return True

    def commit_provisional_owner_rms(self, cand: NativeVoiceTurn | None = None) -> bool:
        """Solidify a cold-start provisional owner RMS baseline and publish it to Session cache."""
        if not getattr(self, "_owner_rms_provisional", False):
            return False
        if cand is not None and not getattr(cand, "provisional_owner_rms", False):
            return False
        val = float(getattr(self, "_owner_speech_rms_p50", 0.0) or 0.0)
        self._owner_rms_provisional = False
        if cand is not None:
            cand.provisional_owner_rms = False
        if val > 0.0 and math.isfinite(val):
            self._notify_owner_rms_update(val)
            return True
        return False

    def _should_rollback_provisional_owner_rms(
        self,
        c: NativeVoiceTurn,
        *,
        executed_action: bool,
        dialogue_before: int,
        ro_before: int,
    ) -> bool:
        if executed_action:
            return False
        a = self.agent
        if (
            c.cancel_event.is_set()
            or a._cancel_event.is_set()
            or c.error is not None
            or (c.telemetry is not None and (bool(c.telemetry.error) or bool(c.telemetry.cancelled)))
        ):
            return True
        raw_text = (c.telemetry.raw_text if c.telemetry is not None else "") or ""
        if c.telemetry is not None and self._is_empty_done_raw(raw_text):
            return True
        dialogue_grew = int(getattr(a.context, "_dialogue_turn_seq", 0) or 0) > dialogue_before
        if (
            dialogue_grew
            or a._pending_confirm is not None
            or bool(a._pending_ask_options)
            or bool(a._voice_question)
            or int(a.stats.get("readonly_blocks", 0)) > ro_before
        ):
            return False
        if (
            getattr(a.context, "_dialogue_enabled", True)
            and not getattr(a, "_memory_revoked", False)
            and not getattr(a, "_closed", False)
            and not is_sensitive_intent(c.transcript or "")
        ):
            return True
        lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
        has_explicit_dsl_reply = any(re.match(r"^(?:done|ask|say)\s+\S", ln, re.IGNORECASE) for ln in lines)
        return not has_explicit_dsl_reply

    def _record_owner_speech_rms(self, rms: float) -> None:
        """Update the near-field owner speech RMS baseline via a slow EMA."""
        if isinstance(rms, bool) or not isinstance(rms, (int, float)) or not math.isfinite(rms) or rms <= 0.0:
            return
        cur = float(getattr(self, "_owner_speech_rms_p50", 0.0) or 0.0)
        if cur <= 0.0:
            guard = getattr(self, "_active_turn_cold_guard", None)
            if guard is not None:
                guard_c, g_cmds, g_draws, g_slow, g_vfs = guard
                a = self.agent
                g_acted = (
                    int(a.stats.get("commands_dispatched", 0)) > g_cmds
                    or int(a.stats.get("draws_emitted", 0)) > g_draws
                    or int(a.stats.get("slow_brain_turns", 0)) > g_slow
                    or int(a.stats.get("vfs_ops", 0)) > g_vfs
                )
                g_raw = (guard_c.telemetry.raw_text if guard_c.telemetry is not None else "") or ""
                if not g_acted and (
                    float(rms) < self._cold_start_owner_rms_floor()
                    or (guard_c.telemetry is not None and self._is_empty_done_raw(g_raw))
                ):
                    return
            self._owner_speech_rms_p50 = float(rms)
        elif getattr(self, "_owner_rms_provisional", False):
            self._owner_speech_rms_p50 = float(rms)
        else:
            self._owner_speech_rms_p50 = 0.8 * cur + 0.2 * float(rms)
        self._owner_rms_provisional = False
        self._notify_owner_rms_update(self._owner_speech_rms_p50)

    @staticmethod
    def _candidate_median_rms(c: NativeVoiceTurn) -> float:
        samples = getattr(c, "voiced_rms_samples", None)
        if samples:
            return float(median(samples))
        onset = float(getattr(c, "onset_rms", 0.0) or 0.0)
        if onset > 0.0:
            return onset
        buf = getattr(c, "pcm_buf", None)
        if buf:
            frame_rms = [r for r in _pcm_frame_rms_samples(bytes(buf)) if r > 0.0]
            if frame_rms:
                return float(median(frame_rms))
        return 0.0

    def _idle_farfield_ratio(self) -> float:
        gate = getattr(self, "gate", None)
        profile = getattr(gate, "profile", None)
        mode = str(getattr(profile, "sensitivity_mode", "auto") or "auto").strip().lower()
        if mode == "quiet":
            return IDLE_FARFIELD_RATIO_QUIET
        if mode == "nearfield":
            return IDLE_FARFIELD_RATIO_NEARFIELD
        return float(IDLE_FARFIELD_RATIO)

    def _busy_farfield_ratio(self) -> float:
        return BUSY_HIGH_NOISE_FARFIELD_RATIO if self._is_busy_high_noise() else BUSY_FARFIELD_RATIO

    def _is_farfield_while_busy(self, c: NativeVoiceTurn) -> bool:
        """True iff candidate speech is significantly quieter than the calibrated owner baseline while busy."""
        owner_rms = float(getattr(self, "_owner_speech_rms_p50", 0.0) or 0.0)
        if owner_rms <= 0.0:
            return False
        a = self.agent
        pending_confirm = (
            a._effective_pending_confirm()
            if hasattr(a, "_effective_pending_confirm")
            else getattr(a, "_pending_confirm", None)
        )
        if c.audio_only_confirm or pending_confirm is not None or getattr(a, "_pending_ask_options", ()):
            return False
        speaker = getattr(self, "speaker", None)
        spk_state = getattr(speaker, "state", None)
        if spk_state is not None and getattr(spk_state, "status", "disabled") != "disabled":
            return False
        gate = getattr(self, "gate", None)
        profile = getattr(gate, "profile", None)
        gate_min_rms = float(getattr(profile, "min_rms", 300.0) or 300.0)
        cand_rms = self._candidate_median_rms(c)
        return cand_rms > 0.0 and cand_rms < max(gate_min_rms, self._busy_farfield_ratio() * owner_rms)

    def _is_high_noise_nonblocking_probe(self, c: NativeVoiceTurn) -> bool:
        """True when busy high-noise backoff is active and candidate RMS < 0.65 * owner_rms."""
        if not self._is_busy_high_noise():
            return False
        owner_rms = float(getattr(self, "_owner_speech_rms_p50", 0.0) or 0.0)
        if owner_rms <= 0.0:
            return False
        a = self.agent
        pending_confirm = (
            a._effective_pending_confirm()
            if hasattr(a, "_effective_pending_confirm")
            else getattr(a, "_pending_confirm", None)
        )
        if c.audio_only_confirm or pending_confirm is not None or getattr(a, "_pending_ask_options", ()):
            return False
        speaker = getattr(self, "speaker", None)
        spk_state = getattr(speaker, "state", None)
        if spk_state is not None and getattr(spk_state, "status", "disabled") != "disabled":
            return False
        cand_rms = self._candidate_median_rms(c)
        return cand_rms > 0.0 and cand_rms < BUSY_HIGH_NOISE_NONBLOCKING_RATIO * owner_rms

    def _is_farfield_while_idle(self, c: NativeVoiceTurn) -> bool:
        """True iff idle candidate speech stays below the sensitivity-linked far-field threshold.

        Uses a 300 ms sliding voiced window (15 frames, or full median if < 15 frames) so brief
        60-100 ms laugh/SFX spikes cannot punch through while soft-onset owner speech recovers
        losslessly once sustained volume rises.
        """
        owner_rms = float(getattr(self, "_owner_speech_rms_p50", 0.0) or 0.0)
        if owner_rms <= 0.0:
            return False
        a = self.agent
        pending_confirm = (
            a._effective_pending_confirm()
            if hasattr(a, "_effective_pending_confirm")
            else getattr(a, "_pending_confirm", None)
        )
        if c.audio_only_confirm or pending_confirm is not None or getattr(a, "_pending_ask_options", ()):
            return False
        speaker = getattr(self, "speaker", None)
        spk_state = getattr(speaker, "state", None)
        if spk_state is not None and getattr(spk_state, "status", "disabled") != "disabled":
            return False
        gate = getattr(self, "gate", None)
        profile = getattr(gate, "profile", None)
        gate_min_rms = float(getattr(profile, "min_rms", 300.0) or 300.0)
        threshold = max(gate_min_rms, self._idle_farfield_ratio() * owner_rms)
        cand_rms = self._candidate_median_rms(c)
        if cand_rms <= 0.0:
            return False
        samples = getattr(c, "voiced_rms_samples", None)
        if samples:
            window = samples[-IDLE_FARFIELD_WINDOW_FRAMES:] if len(samples) >= IDLE_FARFIELD_WINDOW_FRAMES else samples
            cand_rms = max(cand_rms, float(median(window)))
        return cand_rms < threshold

    def _is_busy_onset_subthreshold_after_idle(self, c: NativeVoiceTurn) -> bool:
        """True when a busy-onset candidate that has not passed probe falls below idle (or high-noise 0.55x) floor."""
        if self._is_farfield_while_idle(c):
            return True
        if self._is_busy_high_noise() and self._is_farfield_while_busy(c):
            return True
        return False

    @staticmethod
    def _is_genuine_fragment_continuation(pending_turns: list[NativeVoiceTurn] | None, text: str) -> bool:
        """Return True iff `text` completes a split safety/constraint phrase started in `pending_turns`."""
        if not pending_turns or not text or not text.strip():
            return False
        prev = pending_turns[-1]
        prev_frag = " ".join(
            part
            for part in (
                (prev.preempted_fragment or "").strip(),
                (prev.transcript or prev.transcript_partial).strip(),
            )
            if part
        ).strip()
        if not prev_frag:
            return False
        prev_ro, prev_sens, _ = analyze_fragment_safety(prev_frag)
        comb_ro, comb_sens, _ = analyze_fragment_safety(prev_frag, text)
        return bool((comb_ro and not prev_ro) or (comb_sens and not prev_sens))

    def _engage_barge_hold(self, c: NativeVoiceTurn) -> None:
        """Phase 1 HOLD: freeze new mutating dispatches while evaluating busy speech without killing the task."""
        a = self.agent
        if (
            self._closed
            or c.audio_only_confirm
            or a._pending_confirm is not None
            or a._pending_ask_options
            or not self._is_agent_busy()
            or not c.barge_in_ready()
            or self._is_farfield_while_busy(c)
            or self._is_high_noise_nonblocking_probe(c)
        ):
            return
        holds = getattr(self, "_barge_holds", None)
        if holds is None:
            holds = set()
            self._barge_holds = holds
        holds.add(c.key)
        c.holding_dispatch = True
        a._speech_ready.clear()
        # Independent wall-clock watchdog so HOLD can never stall if mic packets stop arriving.
        if c.hold_watchdog_task is None or c.hold_watchdog_task.done():

            async def _hold_watchdog() -> None:
                try:
                    await asyncio.sleep(_BUSY_PROBE_MAX_WAIT_S)
                    if (
                        not self._closed
                        and self.current is c
                        and c.holding_dispatch
                        and not c.upload_started
                        and not c.cancel_event.is_set()
                    ):
                        self.put("hold_timeout", c)
                except asyncio.CancelledError:
                    return

            wd = asyncio.create_task(_hold_watchdog(), name=f"qwen-native-vad-hold-wd-{c.key[1]}")
            c.hold_watchdog_task = wd
            self._track_cleanup(wd)

    def _release_barge_hold(self, c: NativeVoiceTurn) -> None:
        """Release Phase 1 HOLD for candidate `c` and wake any waiting dispatcher if no holds remain."""
        c.holding_dispatch = False
        wd = c.hold_watchdog_task
        if wd is not None and not wd.done() and wd is not asyncio.current_task():
            wd.cancel()
        c.hold_watchdog_task = None
        probe = c.busy_probe_task
        if probe is not None and not probe.done() and probe is not asyncio.current_task():
            probe.cancel()
        c.busy_probe_task = None
        c.busy_probe_pending = False
        holds = getattr(self, "_barge_holds", None)
        if holds is not None:
            holds.discard(c.key)
        if not holds:
            a = self.agent
            if not getattr(a, "_barge_recording", False) and not getattr(a, "_speech_checks", None):
                a._speech_ready.set()

    def _release_all_barge_holds(self) -> None:
        holds = getattr(self, "_barge_holds", None)
        if holds is not None:
            holds.clear()
        a = getattr(self, "agent", None)
        if a is not None and hasattr(a, "_speech_ready"):
            if not getattr(a, "_barge_recording", False) and not getattr(a, "_speech_checks", None):
                a._speech_ready.set()

    def _busy_probe_enabled(self) -> bool:
        if getattr(self, "_busy_probe_transcriber", None) is not None:
            return True
        explicit = getattr(self, "_enable_busy_probe", None)
        if explicit is False:
            return False
        env_flag = os.environ.get("STARDIVE_NATIVE_VAD_BUSY_PROBE", "1").strip().lower()
        if env_flag in ("0", "false", "no", "off"):
            return False
        try:
            return bool(
                local_speech.is_bundled(local_speech.BUNDLED_DEFAULT)
                and local_speech.runtime_available(local_speech.BUNDLED_DEFAULT)
            )
        except Exception:
            return False

    def preload_busy_probe(self) -> None:
        """Preload bundled SenseVoice off the event loop when busy probing uses the real local model."""
        if not self._busy_probe_enabled() or getattr(self, "_busy_probe_transcriber", None) is not None:
            return
        try:
            if local_speech.is_loaded(local_speech.BUNDLED_DEFAULT):
                return
            local_speech.preload(local_speech.BUNDLED_DEFAULT)
        except Exception as exc:
            _log.debug("native_vad_busy_probe_preload_failed err=%s", type(exc).__name__)

    async def _transcribe_busy_probe(self, pcm: bytes) -> str | None:
        transcriber = getattr(self, "_busy_probe_transcriber", None)
        if transcriber is not None:
            return await transcriber(pcm)
        recognizer = local_speech.LocalTranscription(local_speech.BUNDLED_DEFAULT)
        return await recognizer.transcribe(pcm, SAMPLE_RATE)

    def _start_busy_barge_probe(
        self,
        c: NativeVoiceTurn,
        *,
        is_paused_or_closed: bool,
        pad_trailing_silence: bool,
        allow_short_barge_in: bool,
    ) -> None:
        if c.busy_probe_pending or (c.busy_probe_task is not None and not c.busy_probe_task.done()):
            return
        pcm_snapshot = bytes(c.pcm_buf)
        voiced_snapshot = c.voiced_ms
        closed_snapshot = bool(pad_trailing_silence or allow_short_barge_in)
        c.busy_probe_pending = True

        async def _probe() -> None:
            text: str | None = None
            posted = False
            try:
                async with asyncio.timeout(_BUSY_PROBE_ASR_TIMEOUT_S):
                    text = await self._transcribe_busy_probe(pcm_snapshot)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                _log.debug("native_vad_busy_probe_failed key=%s err=%s", c.key, type(exc).__name__)
                text = None
            finally:
                if (
                    not self._closed
                    and self.current is c
                    and not c.cancel_event.is_set()
                    and not c.upload_started
                ):
                    self.put(
                        "busy_probe",
                        (
                            c,
                            asyncio.current_task(),
                            text,
                            is_paused_or_closed,
                            voiced_snapshot,
                            closed_snapshot,
                            pad_trailing_silence,
                            allow_short_barge_in,
                        ),
                    )
                    posted = True
                if not posted and c.busy_probe_task is asyncio.current_task():
                    c.busy_probe_pending = False

        task = asyncio.create_task(_probe(), name=f"qwen-native-vad-probe-{c.key[1]}")
        c.busy_probe_task = task
        self._track_cleanup(task)

    async def _handle_busy_probe_result(
        self,
        c: NativeVoiceTurn,
        task: asyncio.Task[None],
        text: str | None,
        is_paused_or_closed: bool,
        voiced_snapshot: int,
        closed_snapshot: bool,
        pad_trailing_silence: bool,
        allow_short_barge_in: bool,
    ) -> None:
        if c.busy_probe_task is task:
            c.busy_probe_task = None
            c.busy_probe_pending = False
        if self.current is not c or c.cancel_event.is_set() or c.upload_started:
            return
        a = self.agent
        # Never apply backchannel absorption during pending confirmation or pending ask choices.
        if c.audio_only_confirm or a._pending_confirm is not None or a._pending_ask_options:
            c.busy_probe_approved = True
            self._release_barge_hold(c)
            await self._maybe_start_upload(
                c,
                pad_trailing_silence=pad_trailing_silence,
                allow_short_barge_in=allow_short_barge_in,
            )
            return
        # Probe failure / timeout: never fail-open and kill an active task on far-field noise
        # or while the bundled model is cold-loading with low/moderate energy.
        if text is None:
            cand_rms = self._candidate_median_rms(c)
            owner_rms = float(getattr(self, "_owner_speech_rms_p50", 0.0) or 0.0)
            cold_low_energy = (
                getattr(self, "_busy_probe_transcriber", None) is None
                and not local_speech.is_loaded(local_speech.BUNDLED_DEFAULT)
                and cand_rms < max(600.0, 0.5 * owner_rms)
            )
            if (self._is_agent_busy() or c.barge_in) and (
                self._is_farfield_while_busy(c) or cold_low_energy or c.busy_probe_absorbed
            ):
                self._inc_barge_absorbed(c)
                await self._discard(c, "barge_in_probe_timeout_absorbed")
                return
            c.busy_probe_approved = True
            self._release_barge_hold(c)
            await self._maybe_start_upload(
                c,
                pad_trailing_silence=pad_trailing_silence,
                allow_short_barge_in=allow_short_barge_in,
            )
            return
        frame = a.s.ring.newest() or a._latest_frame
        frame_ts = float(frame.t) if frame is not None else 0.0
        arbiter = getattr(self, "arbiter", None) or BargeInArbiter()
        actually_busy = self._is_agent_busy()
        active_sb = getattr(a.s, "_active_slow_brain_task", None)
        sb_engine = getattr(a.s, "slow_brain_engine", None)
        preemptable = self._preemptable_zero_side_effect_turns() if actually_busy else None
        coalescable = self._coalescable_steering_turns() if (actually_busy and not preemptable) else None
        has_goal = bool(a._has_resumable_goal() or preemptable or coalescable or active_sb is not None)
        decision = arbiter.decide(
            text,
            is_busy=True,
            has_active_goal=has_goal,
            pending_ask_options=a._pending_ask_options,
            epoch=self.epoch,
            speech_ts=c.onset_ts,
            frame_ts=frame_ts,
        )
        # Always enforce explicit abort BEFORE checking whether the prior task already finished,
        # so an explicit "停" can never fall through to cloud and execute a rogue click.
        if decision.branch == "abort":
            self._inc_barge_aborts()
            if active_sb is not None and sb_engine is not None and hasattr(sb_engine, "interrupt_task"):
                with suppress(Exception):
                    await sb_engine.interrupt_task(active_sb)
            if actually_busy:
                for prev in (self.active, self._active_turn_native_candidate()):
                    if prev is not None:
                        prev.preserve_goal_on_cancel = False
                        prev.cancel_event.set()
                        prev.stop_tx()
                a._interrupt_for_voice(stop=True)
            else:
                a._stop_pending_resume()
                a._checkpoint_paused = False
                a._takeover_paused = False
                a.context.clear_primary_goal()
                if isinstance(a.adapter, QwenRealtimeAdapter):
                    a.adapter.retire_active_goal()
            await self._discard(c, "barge_in_abort")
            await a._emit_reply("已停止", text_input=False)
            if not a._closed and not a.s.stopping and not a._has_queued_task():
                await a.s.label("Listening")
            return
        # Enforce far-field and `absorb` checks BEFORE `not actually_busy` so background noise
        # or fillers probed while busy can never slip through as a new idle command if the old
        # task happens to finish while probing.
        if self._is_farfield_while_busy(c):
            self._inc_barge_absorbed(c)
            await self._discard(c, "barge_in_farfield_absorbed")
            return
        if decision.branch == "absorb":
            if not actually_busy:
                self._inc_barge_absorbed(c)
                await self._discard(c, "barge_in_absorbed")
                return
            speech_resumed = c.voiced_ms > voiced_snapshot
            paused_now = bool((closed_snapshot or c.local_silent_ms >= _BUSY_PROBE_PAUSE_MS) and not speech_resumed)
            # If user paused after a leading filler (e.g. "嗯…") and resumed speaking while
            # the first probe was in flight, allow at most 1 immediate follow-up re-probe.
            if (
                is_paused_or_closed
                and speech_resumed
                and not c.busy_probe_reprobed
                and not c.busy_probe_absorbed
            ):
                c.busy_probe_attempts += 1
                c.busy_probe_reprobed = True
                self._start_busy_barge_probe(
                    c,
                    is_paused_or_closed=bool(closed_snapshot or c.local_silent_ms >= _BUSY_PROBE_PAUSE_MS),
                    pad_trailing_silence=pad_trailing_silence,
                    allow_short_barge_in=allow_short_barge_in,
                )
                return
            self._inc_barge_absorbed(c)
            if paused_now or c.busy_probe_reprobed or c.busy_probe_absorbed:
                await self._discard(c, "barge_in_absorbed")
                return
            # Ongoing filler/chatter: release HOLD immediately so active clicks/typing continue;
            # allow at most 1 follow-up re-probe only if voiced speech continues >= 720 ms past absorb.
            c.busy_probe_attempts += 1
            c.busy_probe_absorbed = True
            c.busy_probe_absorbed_voiced_ms = c.voiced_ms
            self._release_barge_hold(c)
            return
        # Re-check busy state for non-abort/non-absorb near-field utterances: if old task
        # finished while probing, run normally unless this candidate was already absorbed.
        if not actually_busy:
            if c.busy_probe_absorbed:
                self._inc_barge_absorbed(c)
                await self._discard(c, "barge_in_absorbed")
                return
            c.busy_probe_approved = True
            self._release_barge_hold(c)
            await self._maybe_start_upload(
                c,
                pad_trailing_silence=pad_trailing_silence,
                allow_short_barge_in=allow_short_barge_in,
            )
            return
        # Active slow-brain task (e.g. Codex deliverable generation): inject near-field
        # user supplements/corrections (`steer` or `follow_up`) directly into `turn/steer`
        # instead of dropping them via `barge_in_followup_absorbed` or interrupting the task.
        if active_sb is not None and sb_engine is not None and decision.branch in ("steer", "follow_up"):
            probed_text = (text or "").strip()
            self._release_barge_hold(c)
            if probed_text and not contains_sensitive_secret(probed_text) and hasattr(sb_engine, "steer_task"):
                steered = False
                try:
                    steered = bool(await sb_engine.steer_task(active_sb, probed_text))
                except Exception as exc:
                    _log.warning("native_vad_slow_brain_steer_failed key=%s err=%s", c.key, type(exc).__name__)
                if steered:
                    if not a._closed and not a.s.stopping:
                        with suppress(Exception):
                            await a.s.emit(
                                "live.transcript",
                                role="agent",
                                text="已补充要求，继续制作中…",
                                final=False,
                            )
                    await self._discard(c, "barge_in_slow_brain_steered")
                    return
                if getattr(a.s, "_active_slow_brain_task", None) is None and not self._is_agent_busy():
                    c.busy_probe_approved = True
                    await self._maybe_start_upload(
                        c,
                        pad_trailing_silence=pad_trailing_silence,
                        allow_short_barge_in=allow_short_barge_in,
                    )
                    return
            await self._discard(c, "barge_in_slow_brain_steer_skipped")
            return
        # Strict BargeInArbiter branch handling:
        # 1. `steer` (`cancel_inflight_step=True`): clean STEER / preemptable / coalescable handoff.
        if decision.branch == "steer" and decision.cancel_inflight_step:
            c.busy_probe_approved = True
            self._release_barge_hold(c)
            await self._maybe_start_upload(
                c,
                pad_trailing_silence=pad_trailing_silence,
                allow_short_barge_in=allow_short_barge_in,
            )
            return
        # 2. `follow_up` (`cancel_inflight_step=False`): catches ambient office chatter falling
        # into `new_goal` as well as non-interrupting follow-ups. Never interrupt the active task;
        # only allow genuine split-fragment continuations on pre-execution turns.
        pending_preexec = preemptable or coalescable
        if pending_preexec and self._is_genuine_fragment_continuation(pending_preexec, text):
            c.busy_probe_approved = True
            self._release_barge_hold(c)
            await self._maybe_start_upload(
                c,
                pad_trailing_silence=pad_trailing_silence,
                allow_short_barge_in=allow_short_barge_in,
            )
            return
        self._release_barge_hold(c)
        self._inc_barge_absorbed(c)
        await self._discard(c, "barge_in_followup_absorbed")

    def reset_candidate(self, reason: str, *, preserve_goal: bool = True) -> None:
        c, self.current = self.current, None
        if c is not None:
            self._cancel_turn(c, reason, preserve_goal=preserve_goal)
        self._release_all_barge_holds()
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
        self._release_barge_hold(c)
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
        self._release_barge_hold(c)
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
            ws_retire = asyncio.create_task(
                self.agent.adapter.retire_socket(
                    abort=True, preserve_goal=keep_goal
                )
            )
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
                    value.onset_unconfirmed_dispatch_seq = min(
                        value.onset_unconfirmed_dispatch_seq,
                        int(getattr(self.agent, "_unconfirmed_dispatch_seq", 0)),
                    )
                    if value.barge_in:
                        # Capture active turn at speech onset so even if that turn ends with
                        # `no_ack` while we hold/probe, unconfirmed-dispatch protection survives.
                        # Defer Phase-1 HOLD until `c.barge_in_ready()` (160 ms continuous voiced)
                        # and non-farfield to avoid freezing mouse/keyboard on brief SFX/chatter.
                        onset_active = self.active or self._active_turn_native_candidate()
                        if onset_active is not None:
                            value.interrupted_turn = onset_active
                    self.speaker.begin_utterance(*value.key)
                elif kind == "busy_probe":
                    cand, task, text, is_paused_or_closed, voiced_snap, closed_snap, pad_tail, allow_short = value
                    await self._handle_busy_probe_result(
                        cand, task, text, is_paused_or_closed, voiced_snap, closed_snap, pad_tail, allow_short
                    )
                elif kind == "hold_timeout":
                    cand = value
                    if (
                        cand is self.current
                        and cand.holding_dispatch
                        and not cand.upload_started
                        and not cand.cancel_event.is_set()
                    ):
                        probe_active = bool(
                            cand.busy_probe_pending
                            or (cand.busy_probe_task is not None and not cand.busy_probe_task.done())
                        )
                        if probe_active:
                            continue
                        if not self._is_agent_busy():
                            self._release_barge_hold(cand)
                            if cand.busy_probe_absorbed:
                                self._inc_barge_absorbed(cand)
                                await self._discard(cand, "barge_in_absorbed")
                            elif (
                                cand.barge_in
                                and not cand.busy_probe_approved
                                and self._is_busy_onset_subthreshold_after_idle(cand)
                            ):
                                self._inc_barge_absorbed(cand)
                                await self._discard(cand, "barge_in_farfield_absorbed")
                            else:
                                await self._maybe_start_upload(cand)
                        elif not cand.barge_in_ready():
                            await self._discard(cand, "barge_in_too_short")
                        elif self._is_farfield_while_busy(cand):
                            self._release_barge_hold(cand)
                            if self._busy_probe_enabled() and not cand.busy_probe_approved and self.speaker.can_upload(*cand.key):
                                self._start_busy_barge_probe(
                                    cand,
                                    is_paused_or_closed=True,
                                    pad_trailing_silence=True,
                                    allow_short_barge_in=False,
                                )
                            else:
                                self._inc_barge_absorbed(cand)
                                await self._discard(cand, "barge_in_farfield_absorbed")
                        elif self._is_high_noise_nonblocking_probe(cand):
                            self._release_barge_hold(cand)
                            if self._busy_probe_enabled() and not cand.busy_probe_approved and self.speaker.can_upload(*cand.key):
                                self._start_busy_barge_probe(
                                    cand,
                                    is_paused_or_closed=True,
                                    pad_trailing_silence=True,
                                    allow_short_barge_in=False,
                                )
                            else:
                                await self._maybe_start_upload(cand, pad_trailing_silence=True)
                        else:
                            elapsed_audio = max(
                                float(self.clock()) - cand.last_audio_mono,
                                time.monotonic() - cand.last_audio_wall,
                            )
                            still_receiving_audio = bool(
                                elapsed_audio < 0.25
                                and not cand.pending_pad_trailing_silence
                                and not cand.pending_allow_short_barge_in
                            )
                            # Finalize any collecting/borderline speaker lock so HOLD never stalls.
                            if self.speaker.state.status in ("collecting", "borderline") and cand.verification is None:
                                verdict = await self.speaker.feed_16k(*cand.key, b"", voiced=False, final=True)
                                if verdict == "cancel_to_closed":
                                    await self._discard(cand, "speaker_rejected")
                                    continue
                            pad_tail = not still_receiving_audio
                            if self._busy_probe_enabled() and not cand.busy_probe_approved and self.speaker.can_upload(*cand.key):
                                self._start_busy_barge_probe(
                                    cand,
                                    is_paused_or_closed=pad_tail,
                                    pad_trailing_silence=pad_tail,
                                    allow_short_barge_in=False,
                                )
                            else:
                                await self._maybe_start_upload(cand, pad_trailing_silence=pad_tail)
                                # Guarantee HOLD never stays stuck if speaker lock or authority still cannot upload.
                                probe_now = bool(
                                    cand.busy_probe_pending
                                    or (cand.busy_probe_task is not None and not cand.busy_probe_task.done())
                                )
                                ver_running = bool(cand.verification is not None and not cand.verification.done())
                                if (
                                    cand is self.current
                                    and not cand.upload_started
                                    and not probe_now
                                    and not (still_receiving_audio and ver_running)
                                ):
                                    await self._discard(cand, "barge_in_hold_timeout")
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
        self._release_barge_hold(c)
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
        c.last_audio_mono = float(self.clock())
        c.last_audio_wall = time.monotonic()
        voiced = not event.silent_ms
        chunk = event.pcm16
        c.pcm_buf.extend(chunk)
        # Feed speaker lock (prefix pre-roll as unvoiced, confirmed onset/speech as voiced).
        prefix = chunk[:-3200] if event.kind == "open" and len(chunk) > 3200 else b""
        tail = chunk[-3200:] if prefix else chunk
        if voiced:
            if len(c.voiced_rms_samples) < 200:
                c.voiced_rms_samples.extend(_pcm_frame_rms_samples(tail))
            chunk_ms = len(tail) // 32
            c.voiced_ms += chunk_ms
            c._streak_tracked = True
            c.voiced_streak_ms += chunk_ms
            if c.voiced_streak_ms > c.max_voiced_streak_ms:
                c.max_voiced_streak_ms = c.voiced_streak_ms
            if c.voiced_streak_ms >= c.barge_in_threshold_ms:
                c.barge_in_voiced_reached = True
            c.local_silent_ms = 0
        else:
            c._streak_tracked = True
            c.local_silent_ms = int(event.silent_ms)
            if c.local_silent_ms >= _BARGE_IN_STREAK_RESET_SILENCE_MS:
                c.voiced_streak_ms = 0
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
            if self.current is not c or c.cancel_event.is_set():
                return None
            if (
                not c.upload_started
                and not c.audio_only_confirm
                and self._is_agent_busy()
                and not c.barge_in_ready()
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
            # Only explicit PTT `flush()` relaxes short/idle-farfield gates; manual mute
            # `flush_for_pause()` ("pause_flush") still enforces `_is_farfield_while_idle`.
            is_explicit_ptt_flush = bool(is_flush and reason != "pause_flush")
            if (
                not is_explicit_ptt_flush
                and not c.audio_only_confirm
                and self._is_agent_busy()
                and not c.barge_in_ready()
            ):
                await self._discard(c, "barge_in_too_short")
                return
            await self._maybe_start_upload(
                c,
                pad_trailing_silence=True,
                allow_short_barge_in=is_explicit_ptt_flush,
            )
            if (
                self.current is c
                and not c.cancel_event.is_set()
                and not c.upload_started
                and not c.busy_probe_pending
                and (c.busy_probe_task is None or c.busy_probe_task.done())
            ):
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
            and not turn.dispatch_pending
            and turn.dispatch_sent_count == 0
            and not turn.reply_emitted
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

    @staticmethod
    def _is_pre_execution_steering_turn(turn: NativeVoiceTurn) -> bool:
        """True iff `turn` is a pre-execution steering/barge-in native-VAD turn with zero side effects."""
        return (
            not turn.execution_started
            and not turn.exiting_run
            and not turn.dispatch_pending
            and turn.dispatch_sent_count == 0
            and not turn.reply_emitted
            and not turn.audio_only_confirm
            and (turn.steering or turn.barge_in)
        )

    def _coalescable_steering_turns(self) -> list[NativeVoiceTurn] | None:
        """Return queued/active native-VAD steering turns iff EVERY active/queued turn is a
        pre-execution steering/barge-in turn (zero side effects) and no confirm/ask/paused state is active."""
        a = self.agent
        if a._pending_confirm is not None or a._pending_ask_options or a._takeover_paused or a._checkpoint_paused:
            return None
        turns: list[NativeVoiceTurn] = []
        if self.active is not None:
            if not self._is_pre_execution_steering_turn(self.active):
                return None
            turns.append(self.active)
        elif a._active_turn is not None and not a._active_turn.done():
            cand = self._active_turn_native_candidate()
            if cand is not None:
                if not self._is_pre_execution_steering_turn(cand):
                    return None
                turns.append(cand)
            else:
                return None
        elif a._busy:
            return None
        for kind, payload in getattr(a._queue, "_queue", ()):
            if kind == "native_vad" and isinstance(payload, NativeVoiceTurn):
                if not self._is_pre_execution_steering_turn(payload):
                    return None
                if payload not in turns:
                    turns.append(payload)
            elif kind in ("text", "utterance", "duplex", "mailbox"):
                return None
        return turns or None

    def _is_agent_busy(self) -> bool:
        a = self.agent
        has_queued_task = a._has_queued_task() if hasattr(a, "_has_queued_task") else not a._queue.empty()
        return bool(
            a._busy
            or has_queued_task
            or self.active is not None
            or (a._active_turn is not None and not a._active_turn.done())
            or getattr(a.s, "_active_slow_brain_task", None) is not None
        )

    async def _wait_for_post_hold_frame(self, c: NativeVoiceTurn, *, timeout_s: float) -> bool:
        """Wait briefly for a fresh post-hold frame after `frames_held` clears, cancellation-safe."""
        a = self.agent
        if a.s.frame_hold() is None:
            return True
        if timeout_s <= 0.0 or c.cancel_event.is_set() or self._closed:
            return False
        frame_task = asyncio.create_task(
            a.s.ring.wait_for(
                lambda f: (
                    a.s.frames_held is not None
                    or a.s.frame_hold(f) is None
                    or c.cancel_event.is_set()
                    or self._closed
                ),
                timeout_s,
            )
        )
        cancel_task = asyncio.create_task(c.cancel_event.wait())
        waiters: set[asyncio.Task[Any]] = {frame_task, cancel_task}
        try:
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in waiters:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)
        return a.s.frame_hold() is None

    async def _maybe_start_upload(
        self,
        c: NativeVoiceTurn,
        *,
        pad_trailing_silence: bool = False,
        allow_short_barge_in: bool = False,
    ) -> None:
        if c.upload_started or c.cancel_event.is_set():
            return
        # Sticky flush flags so a local close/mute arriving during an in-flight busy probe
        # never loses trailing silence or EOF when the probe resolves/times out.
        if pad_trailing_silence:
            c.pending_pad_trailing_silence = True
        if allow_short_barge_in:
            c.pending_allow_short_barge_in = True
        pad_trailing_silence = pad_trailing_silence or c.pending_pad_trailing_silence
        allow_short_barge_in = allow_short_barge_in or c.pending_allow_short_barge_in
        # Never cancel or bypass an in-flight or queued busy probe (e.g. "停") on subsequent
        # silence chunks even if the prior task just finished while probing.
        if c.busy_probe_pending or (c.busy_probe_task is not None and not c.busy_probe_task.done()):
            return
        a = self.agent
        if reason := c.blocked or a._authority_block_reason(c.authority):
            c.blocked = reason
            await self._discard(c, reason)
            if not c.barge_in and reason != "cancelled" and self._should_emit_blocked_reject(reason):
                await a._reject_blocked(reason)
            return
        if not c.audio_only_confirm and a.s.frame_hold() is not None:
            if a.s.frames_held is None and not c.post_hold_waited:
                elapsed = max(0.0, float(self.clock()) - float(c.created_mono))
                if not pad_trailing_silence and elapsed < _POST_HOLD_FRAME_WAIT_S:
                    return
                c.post_hold_waited = True
                wait_s = max(0.05, _POST_HOLD_FRAME_WAIT_S - elapsed) if pad_trailing_silence else 0.05
                await self._wait_for_post_hold_frame(c, timeout_s=wait_s)
                if self.current is not c or c.cancel_event.is_set() or self._closed:
                    return
                if reason := c.blocked or a._authority_block_reason(c.authority):
                    c.blocked = reason
                    await self._discard(c, reason)
                    if not c.barge_in and reason != "cancelled" and self._should_emit_blocked_reject(reason):
                        await a._reject_blocked(reason)
                    return
            if a.s.frame_hold() is not None:
                c.blocked = "frame_held"
                await self._discard(c, "frame_held")
                if not c.barge_in and self._should_emit_blocked_reject("frame_held"):
                    await a._reject_blocked("frame_held")
                return
        if not c.audio_only_confirm and a.s.ring.newest() is None and a._latest_frame is None:
            return
        if (
            a._pending_confirm is not None
            and not c.audio_only_confirm
            and c.created_mono < a._pending_confirm.created_at
        ):
            await self._discard(c, "stale_confirm")
            return
        actually_busy = self._is_agent_busy()
        if not actually_busy and c.busy_probe_absorbed:
            self._inc_barge_absorbed(c)
            await self._discard(c, "barge_in_absorbed")
            return
        if (
            not actually_busy
            and c.barge_in
            and not c.busy_probe_approved
            and not allow_short_barge_in
            and self._is_busy_onset_subthreshold_after_idle(c)
        ):
            if c.holding_dispatch:
                self._release_barge_hold(c)
            self._inc_barge_absorbed(c)
            await self._discard(c, "barge_in_farfield_absorbed")
            return
        if (
            actually_busy
            and not allow_short_barge_in
            and not c.audio_only_confirm
            and not c.barge_in_ready()
        ):
            return
        if (
            actually_busy
            and not c.audio_only_confirm
            and a._pending_confirm is None
            and not a._pending_ask_options
            and not c.busy_probe_absorbed
            and not c.busy_probe_approved
            and not self.speaker.can_upload(*c.key)
            and not self._is_farfield_while_busy(c)
            and not self._is_high_noise_nonblocking_probe(c)
        ):
            self._engage_barge_hold(c)
        if not self.speaker.can_upload(*c.key):
            return
        c.permit = copy(self.speaker)
        if not c.authorized():
            return
        # Idle far-field filtering (zero added latency for near-field speech):
        # defer WS dial/upload while retaining `c.pcm_buf` so soft-onset owner speech uploads
        # losslessly as soon as sustained volume rises; silently discard if energy stays
        # sub-threshold through 360 ms silence, 800 ms low-volume chatter, or local gate close.
        if not actually_busy and not allow_short_barge_in and self._is_farfield_while_idle(c):
            if c.holding_dispatch:
                self._release_barge_hold(c)
            if (
                pad_trailing_silence
                or c.local_silent_ms >= IDLE_FARFIELD_SILENCE_DISCARD_MS
                or c.voiced_ms >= IDLE_FARFIELD_MAX_DEFER_VOICED_MS
            ):
                self._inc_idle_farfield_filtered()
                await self._discard(c, "idle_farfield_filtered")
            return
        preemptable = self._preemptable_zero_side_effect_turns() if actually_busy else None
        coalescable = self._coalescable_steering_turns() if (actually_busy and not preemptable) else None
        busy_arbitration_eligible = bool(
            actually_busy
            and not c.audio_only_confirm
            and a._pending_confirm is None
            and not a._pending_ask_options
        )
        # Far-field speech while busy: never engage Phase 1 HOLD (do not freeze clicks/typing).
        # If local probe is enabled, run non-blocking probe only to catch explicit abort ("停");
        # otherwise silently absorb and discard.
        if busy_arbitration_eligible and self._is_farfield_while_busy(c):
            if c.holding_dispatch:
                self._release_barge_hold(c)
            if self._busy_probe_enabled() and not c.busy_probe_approved:
                if c.busy_probe_pending or (c.busy_probe_task is not None and not c.busy_probe_task.done()):
                    return
                paused_or_closed = bool(
                    pad_trailing_silence or allow_short_barge_in or c.local_silent_ms >= _BUSY_PROBE_PAUSE_MS
                )
                enough_prefix = bool(c.voiced_ms >= _BUSY_PROBE_PREFIX_VOICED_MS and c.busy_probe_attempts == 0)
                wall_expired = bool((self.clock() - c.created_mono) >= _BUSY_PROBE_MAX_WAIT_S and c.busy_probe_attempts == 0)
                if paused_or_closed or enough_prefix or wall_expired:
                    self._start_busy_barge_probe(
                        c,
                        is_paused_or_closed=paused_or_closed,
                        pad_trailing_silence=pad_trailing_silence,
                        allow_short_barge_in=allow_short_barge_in,
                    )
                return
            self._inc_barge_absorbed(c)
            await self._discard(c, "barge_in_farfield_absorbed")
            return
        # Option C Phase 2: classify busy speech (including pre-execution `preemptable` and
        # `coalescable` turns) before committing cancellation so ambient chatter/fillers
        # RELEASE the old task and explicit stops ABORT directly.
        if busy_arbitration_eligible and self._busy_probe_enabled() and not c.busy_probe_approved:
            paused_or_closed = bool(
                pad_trailing_silence or allow_short_barge_in or c.local_silent_ms >= _BUSY_PROBE_PAUSE_MS
            )
            if c.busy_probe_absorbed:
                if c.busy_probe_pending or (c.busy_probe_task is not None and not c.busy_probe_task.done()):
                    return
                if (
                    not c.busy_probe_reprobed
                    and (c.voiced_ms - c.busy_probe_absorbed_voiced_ms) >= _BUSY_PROBE_REPROBE_VOICED_MS
                ):
                    c.busy_probe_reprobed = True
                    self._start_busy_barge_probe(
                        c,
                        is_paused_or_closed=paused_or_closed,
                        pad_trailing_silence=pad_trailing_silence,
                        allow_short_barge_in=allow_short_barge_in,
                    )
                    return
                if paused_or_closed:
                    await self._discard(c, "barge_in_absorbed")
                return
            if self._is_high_noise_nonblocking_probe(c):
                if c.holding_dispatch:
                    self._release_barge_hold(c)
            else:
                self._engage_barge_hold(c)
            if c.busy_probe_pending or (c.busy_probe_task is not None and not c.busy_probe_task.done()):
                return
            enough_prefix = bool(
                c.voiced_ms >= _BUSY_PROBE_PREFIX_VOICED_MS
                and c.busy_probe_attempts == 0
            )
            wall_expired = bool((self.clock() - c.created_mono) >= _BUSY_PROBE_MAX_WAIT_S and c.busy_probe_attempts == 0)
            if paused_or_closed or enough_prefix or wall_expired:
                self._start_busy_barge_probe(
                    c,
                    is_paused_or_closed=paused_or_closed,
                    pad_trailing_silence=pad_trailing_silence,
                    allow_short_barge_in=allow_short_barge_in,
                )
            return

        # Commit upload: release Phase 1 HOLD immediately so neither `_loop` nor handoff deadlocks.
        self._release_barge_hold(c)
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
            if preemptable:
                c.barge_in = False
                c.steering = False
                c.retire_prev_ws = True
                c.preempted_turn = preemptable[-1]
                for prev in preemptable:
                    if prev.has_unconfirmed_dispatch():
                        c.inherited_unconfirmed_dispatch = True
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
            elif coalescable:
                c.barge_in = True
                c.steering = True
                c.preempted_turn = coalescable[-1]
                self._inc_barge_coalesced()
                preserve_on_barge = not getattr(a, "_memory_revoked", False) and not self._closed
                for prev in coalescable:
                    if prev.has_unconfirmed_dispatch():
                        c.inherited_unconfirmed_dispatch = True
                    prev.preserve_goal_on_cancel = preserve_on_barge
                    prev.cancel_event.set()
                    prev.stop_tx()
                    if prev.session_task is not None and not prev.session_task.done():
                        if not prev.reading_response:
                            prev.session_task.cancel()
                        extra_prev_tasks.append(prev.session_task)
                prev_turn_task = a._active_turn
                a._interrupt_reason = "voice_barge_in"
                a._discard_queued_turns("superseded")
                a._cancel_event.set()
                if prev_turn_task is not None and not prev_turn_task.done():
                    prev_turn_task.cancel()
            else:
                c.barge_in = True
                c.steering = True
                preserve_on_barge = not getattr(a, "_memory_revoked", False) and not self._closed
                interrupted_cand = self.active or self._active_turn_native_candidate()
                if interrupted_cand is not None:
                    # Track interrupted turn strictly for post-drain unconfirmed-dispatch fact propagation
                    # (NEVER claim "not executed yet" once execution started).
                    c.interrupted_turn = interrupted_cand
                    if interrupted_cand.has_unconfirmed_dispatch():
                        c.inherited_unconfirmed_dispatch = True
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
                pre_drain_ws = getattr(adapter, "_ws", None)
                try:
                    async with asyncio.timeout(_BARGE_IN_WAIT_TIMEOUT_S):
                        await asyncio.gather(*(asyncio.shield(t) for t in pending_prev), return_exceptions=True)
                except TimeoutError:
                    _log.warning("native_vad_prev_turn_drain_timeout key=%s", c.key)
                    if pre_drain_ws is not None and getattr(adapter, "_ws", None) is pre_drain_ws:
                        await adapter.retire_socket(abort=True, preserve_goal=not c.retire_prev_ws)

            # Re-verify unconfirmed/pending dispatch AFTER drain (covering both voice and text
            # turns via agent-level counters) so ACK-pending cancellations always carry
            # unknown-delivery protection and never claim "not executed yet".
            interrupted_prev, c.interrupted_turn = c.interrupted_turn, None
            if interrupted_prev is not None and interrupted_prev.has_unconfirmed_dispatch():
                c.inherited_unconfirmed_dispatch = True
            if (
                int(getattr(a, "_dispatch_pending_count", 0)) > 0
                or int(getattr(a, "_unconfirmed_dispatch_seq", 0)) > c.onset_unconfirmed_dispatch_seq
            ):
                c.inherited_unconfirmed_dispatch = True

            preempted_prev, c.preempted_turn = c.preempted_turn, None
            if preempted_prev is not None and preempted_prev.has_unconfirmed_dispatch():
                c.inherited_unconfirmed_dispatch = True
            if (
                preempted_prev is not None
                and not preempted_prev.execution_started
                and not preempted_prev.dispatch_pending
                and preempted_prev.dispatch_sent_count == 0
                and not preempted_prev.reply_emitted
                and preempted_prev.authorized()
                and preempted_prev.authority == c.authority
                and preempted_prev.blocked is None
                and a._authority_block_reason(preempted_prev.authority) is None
                and not getattr(a, "_memory_revoked", False)
                and not preempted_prev.audio_only_confirm
                and not preempted_prev.has_discarded_frame()
                and (preempted_prev.raw_frame is None or a.s.frame_hold(preempted_prev.raw_frame) is None)
            ):
                origin_mono = preempted_prev.fragment_origin_mono or preempted_prev.created_mono
                now_mono = max(c.created_mono, float(self.clock()))
                if (now_mono - origin_mono) <= _ZERO_SE_FRAGMENT_MAX_AGE_S:
                    prior_frag = (preempted_prev.preempted_fragment or "").strip()
                    raw_frag = (preempted_prev.transcript or preempted_prev.transcript_partial).strip()
                    combined_raw = " ".join(part for part in (prior_frag, raw_frag) if part).strip()
                    frag_ro, frag_sens, _ = analyze_fragment_safety(prior_frag, raw_frag)
                    # Latch safety constraints BEFORE truncation or sanitization so a leading or
                    # multi-hop split read-only / sensitive directive can never be lost across merges.
                    c.inherited_readonly = bool(
                        c.inherited_readonly or preempted_prev.inherited_readonly or frag_ro
                    )
                    raw_sensitive = bool(
                        c.inherited_sensitive or preempted_prev.inherited_sensitive or frag_sens
                    )
                    c.inherited_sensitive = raw_sensitive
                    c.fragment_origin_mono = origin_mono
                    if not raw_sensitive and combined_raw:
                        safe_combined = _sanitize_pinned_voice_transcript(combined_raw)
                        if safe_combined:
                            c.preempted_fragment = safe_combined[-240:]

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
                a._effective_pending_confirm()
                if hasattr(a, "_effective_pending_confirm")
                else a._pending_confirm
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

            # Re-check absolute fragment TTL AFTER open_native_vad handshake so a slow handshake
            # cannot upload an expired fragment (while keeping structured safety flags latched).
            if c.preempted_fragment and c.fragment_origin_mono > 0:
                if (float(self.clock()) - c.fragment_origin_mono) > _ZERO_SE_FRAGMENT_MAX_AGE_S:
                    c.preempted_fragment = ""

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
                if not c.inherited_unconfirmed_dispatch and c.preempted_fragment:
                    extra_parts.append(
                        f"[Unfinished preceding interruption speech fragment (not executed yet): {c.preempted_fragment}. "
                        "If the new audio continues this correction, combine them; "
                        "if the new audio supersedes it, follow the new audio.]"
                    )
            elif paused_goal:
                extra_parts.append(
                    "[A previous task was paused after takeover or checkpoint. "
                    "If the user says to continue/resume, continue that earlier goal using the latest screen; "
                    "if the user gives a new instruction, follow the new instruction.]"
                )
            elif c.preempted_fragment and not c.inherited_unconfirmed_dispatch:
                extra_parts.append(
                    f"[Unfinished preceding speech fragment (not executed yet): {c.preempted_fragment}. "
                    "If the new audio continues this sentence, combine them; "
                    "if the new audio is a new or corrected request, follow only the new audio.]"
                )
            if c.inherited_unconfirmed_dispatch and not c.audio_only_confirm:
                extra_parts.append(_UNCONFIRMED_DISPATCH_NOTE)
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
            fg_app = str(state_dict.get("frontmost_app") or "") if isinstance(state_dict, dict) else ""
            if hasattr(a.context, "set_recall_hint"):
                recall_query = a.context.active_primary_goal_text if continuing else c.preempted_fragment
                a.context.set_recall_hint(query=recall_query, frontmost_app=fg_app)
            extra_text = "\n".join(extra_parts)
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
                if c.cancel_event.is_set() or self._closed:
                    return
                await adapter.open_native_vad(
                    a.context.system_prompt,
                    vad_type=self.vad_type,
                    enable_transcription=self.enable_transcription,
                )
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
                prep = await adapter.prepare_native_vad_turn(
                    a.context,
                    steering=c.steering,
                    preserve_paused_goal=preserve_goal,
                    extra_text=extra_text,
                )
            prep_ws = prep.get("ws") if isinstance(prep, dict) else getattr(prep, "ws", None)
            if prep_ws is not None:
                c.session_ws = prep_ws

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
            elif self.enable_transcription and (
                c.barge_in
                or c.steering
                or bool(c.preempted_fragment)
                or bool(getattr(a, "_pending_ask_options", ()))
                or bool(getattr(a, "_awaiting_ask_reply", False))
                or getattr(a.s, "awaiting_resume_reply", False)
            ):
                read_extra["wait_for_transcript_s"] = 0.35
            elif self.enable_transcription:
                read_extra["wait_for_transcript_s"] = 0.30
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
            cmds_before = int(a.stats.get("commands_dispatched", 0))
            draws_before = int(a.stats.get("draws_emitted", 0))
            slow_before = int(a.stats.get("slow_brain_turns", 0))
            vfs_before = int(a.stats.get("vfs_ops", 0))
            ro_before = int(a.stats.get("readonly_blocks", 0))
            dialogue_before = int(getattr(a.context, "_dialogue_turn_seq", 0) or 0)
            self._active_turn_cold_guard = (c, cmds_before, draws_before, slow_before, vfs_before)
            if (
                float(getattr(self, "_owner_speech_rms_p50", 0.0) or 0.0) <= 0.0
                and not c.owner_rms_recorded
                and not c.barge_in
                and not c.steering
                and not c.audio_only_confirm
                and c.error is None
                and (
                    c.telemetry is None
                    or (bool(c.telemetry.raw_text) and not c.telemetry.error and not c.telemetry.cancelled)
                )
                and (not c.transcript or not is_filler_transcript(c.transcript))
            ):
                cand_rms = self._candidate_median_rms(c)
                if cand_rms >= self._cold_start_owner_rms_floor():
                    self._set_provisional_owner_rms(c, cand_rms)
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
            if c.provisional_owner_rms:
                executed_action = (
                    int(a.stats.get("commands_dispatched", 0)) > cmds_before
                    or int(a.stats.get("draws_emitted", 0)) > draws_before
                    or int(a.stats.get("slow_brain_turns", 0)) > slow_before
                    or int(a.stats.get("vfs_ops", 0)) > vfs_before
                )
                if self._should_rollback_provisional_owner_rms(
                    c,
                    executed_action=executed_action,
                    dialogue_before=dialogue_before,
                    ro_before=ro_before,
                ):
                    self.rollback_provisional_owner_rms(c)
                else:
                    self.commit_provisional_owner_rms(c)
        finally:
            if c.provisional_owner_rms:
                guard = getattr(self, "_active_turn_cold_guard", None)
                acted = False
                if guard is not None and guard[0] is c:
                    _, g_cmds, g_draws, g_slow, g_vfs = guard
                    acted = (
                        int(a.stats.get("commands_dispatched", 0)) > g_cmds
                        or int(a.stats.get("draws_emitted", 0)) > g_draws
                        or int(a.stats.get("slow_brain_turns", 0)) > g_slow
                        or int(a.stats.get("vfs_ops", 0)) > g_vfs
                    )
                if acted:
                    self.commit_provisional_owner_rms(c)
                else:
                    self.rollback_provisional_owner_rms(c)
            self._active_turn_cold_guard = None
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
                    and c.session_ws is not None
                    and cur_ws is c.session_ws
                    and getattr(a.adapter, "arch", "") == "realtime_ws"
                    and hasattr(a.adapter, "retire_socket")
                ):
                    with suppress(Exception):
                        await a.adapter.retire_socket(
                            abort=True,
                            preserve_goal=not getattr(a, "_memory_revoked", False) and not getattr(a, "_closed", False),
                        )
            self.arm_idle_disconnect()
