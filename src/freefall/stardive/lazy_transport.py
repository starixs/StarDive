"""Single-owner, single-turn realtime uplink. All methods run on one event loop."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from freefall.providers._http import WS_CLOSE_TIMEOUT_S, ws_close_bounded
from freefall.redact import error_text, redact_provider_text
from freefall.stardive.adapters.base import TurnTelemetry
from freefall.stardive.adapters.qwen_realtime import QwenRealtimeAdapter, TextScopeExpired
from freefall.stardive.audio import CHUNK_BYTES
from freefall.stardive.context import ContextManager
from freefall.stardive.vision import ScaledFrame

_log = logging.getLogger(__name__)
MAX_TURN_QUEUE_ITEMS = 32_768  # >10 min of 20ms packets; last slot reserved for _Commit


@dataclass
class _Commit:
    audio_pcm: bytes | None
    frame: ScaledFrame | None
    user_text: str
    on_delta: Callable[[str], Awaitable[None] | None] | None


@dataclass
class _Warmup:
    epoch: int
    utterance_id: int
    task: asyncio.Task[None]


@dataclass
class _Turn:
    key: tuple[int, int]
    end: int
    deadline: float
    ws: object | None = None
    initial_ws: object | None = None
    warmup: _Warmup | None = None
    opening: bool = False
    opened: bool = False
    queue: asyncio.Queue[bytes | _Commit] = field(default_factory=lambda: asyncio.Queue(maxsize=MAX_TURN_QUEUE_ITEMS))
    size: int = 0
    pending_bytes: int = 0
    drained: asyncio.Event = field(default_factory=asyncio.Event)
    committing: bool = False
    preserve_socket: bool = False
    failure: Exception | None = None
    text_ready: asyncio.Event | None = None
    text_allowed: Callable[[], bool] | None = None
    task: asyncio.Task = field(init=False)


class LazyTransport:
    """Increasing (epoch, utterance_id) pairs. Cancel retires the entire epoch."""

    def __init__(
        self,
        adapter: QwenRealtimeAdapter,
        context: ContextManager,
        *,
        hot_tail_s: float = 30,
        handshake_timeout_s: float = 1.5,
        max_pending_bytes: int | None = None,
        allowed: Callable[[int, int], bool] = lambda epoch, utterance_id: True,
    ):
        if not 15 <= hot_tail_s <= 30:
            raise ValueError("hot tail must be 15–30 seconds")
        if handshake_timeout_s <= 0:
            raise ValueError("handshake timeout must be positive")
        self._adapter = adapter
        self._context = context
        self._allowed = allowed
        self._tail = hot_tail_s
        self._handshake_timeout_s = float(handshake_timeout_s)
        self._max_pending_bytes = max_pending_bytes
        self._turn: _Turn | None = None
        self._warmup: _Warmup | None = None
        self._last = (-1, -1)
        self._last_prewarm_key: tuple[int, int] = (-1, -1)
        self._cancelled = -1
        self._idle: asyncio.Task | None = None
        self._closed = False
        self._lock = asyncio.Lock()
        self._clear_done: asyncio.Event | None = None
        self._clear_epoch: int = -1

    def _check(self, t: _Turn):
        if self._turn is not t or self._closed or t.key[0] <= self._cancelled:
            raise asyncio.CancelledError
        if t.text_allowed is not None and not t.text_allowed():
            raise TextScopeExpired("text scope expired")
        if not self._allowed(*t.key):
            raise PermissionError("audio scope expired")

    def _cancel_idle(self) -> None:
        if self._idle:
            self._idle.cancel()
            self._idle = None

    def _arm_idle(self, key: tuple[int, int]) -> None:
        self._cancel_idle()
        if not self._closed and self._turn is None:
            self._idle = asyncio.create_task(self._expire(key))

    def _same_warmup(self, warmup: _Warmup, key: tuple[int, int]) -> bool:
        # Duplex increments the wire epoch once on this utterance's first send.
        return (
            warmup.utterance_id == key[1]
            and warmup.epoch > self._cancelled
            and key[0] in (warmup.epoch, warmup.epoch + 1)
        )

    def voice_owner(self, epoch: int, utterance_id: int) -> Callable[[bool], bool]:
        """Snapshot this turn before yielding to a concurrent answer. Never checks or grants upload permission."""
        key, turn, warmup = (epoch, utterance_id), self._turn, self._warmup
        adapter, last, last_warmup = self._adapter, self._last, self._last_prewarm_key
        initial = turn.initial_ws if turn else adapter._ws
        source = turn.warmup if turn else warmup

        def owns(retired: bool = False) -> bool:
            if (
                self._closed
                or self._adapter is not adapter
                or self._last != last
                or self._last_prewarm_key != last_warmup
                or (self._warmup is not None and self._warmup is not warmup)
                or (self._turn is not None and self._turn is not turn)
                or (turn is not None and (turn.key != key or turn.text_ready is not None))
            ):
                return False
            ws, handshake = adapter._ws, adapter._handshake_ws
            if retired:
                return (
                    self._cancelled == epoch
                    and self._turn is None
                    and self._warmup is None
                    and ws is None
                    and handshake is None
                )
            if epoch <= self._cancelled or (ws is not None and handshake is not None):
                return False
            # A completed preview has already vacated its slot. A cancelled
            # or displaced pump cannot keep the request alive by dropping it.
            if turn and self._turn is None and not (turn.committing and turn.task.done()):
                return False
            current = ws if ws is not None else handshake
            if current is None:
                return True
            if turn and turn.opened and current is not turn.ws:
                return False
            if ws is initial and ws is not None:
                return True
            return (turn is not None and adapter.opened_by(current, turn.task)) or (
                source is not None and self._same_warmup(source, key) and adapter.opened_by(current, source.task)
            )

        return owns

    def _turn_owns_socket(self, t: _Turn, current: object | None) -> bool:
        if current is None or getattr(self._adapter, "_handshake_ws", None) is not None:
            return False
        if current is t.ws:
            return True
        if t.opened or self._last != t.key or self._last_prewarm_key > t.key or self._turn not in (None, t):
            return False
        # While dial is suspended, a successor may publish before cancel()
        # or _open's finally runs. Only accept this pump or its own prewarm.
        if getattr(self._adapter, "_socket_origin", None) is not None:
            return self._adapter.opened_by(current, t.task) or (
                t.warmup is not None and self._adapter.opened_by(current, t.warmup.task)
            )
        # Custom adapters may publish directly during open(), without a handshake.
        return t.opening and current is not t.initial_ws

    def _begin(self, key, start, *, text_allowed: Callable[[], bool] | None = None):
        if self._closed or key[0] <= self._cancelled or key <= self._last:
            raise ValueError("retired turn")
        if not self._allowed(*key):
            raise PermissionError("audio scope expired")
        self._cancel_idle()
        self._last = key
        existing_ws = getattr(self._adapter, "_ws", None)
        self._turn = t = _Turn(
            key,
            start,
            asyncio.get_running_loop().time() + self._handshake_timeout_s,
            ws=existing_ws,
            initial_ws=existing_ws,
            text_ready=asyncio.Event() if text_allowed is not None else None,
            text_allowed=text_allowed,
        )
        if self._warmup is not None and self._same_warmup(self._warmup, key):
            t.warmup = self._warmup
        t.task = asyncio.create_task(self._pump(t))
        return t

    def prepare_text(self, epoch: int, allowed: Callable[[], bool]) -> None:
        """Reserve the real turn so a fast refusal and the original deadline survive until commit."""
        if not self.can_prewarm:
            raise ValueError("transport busy")
        self._begin((epoch, 0), 0, text_allowed=allowed)

    def preparing_text(self, epoch: int) -> bool:
        t = self._turn
        return t is not None and t.key == (epoch, 0) and t.text_ready is not None and not t.committing

    @property
    def can_prewarm(self) -> bool:
        return (
            not self._closed
            and not self._lock.locked()
            and self._clear_done is None
            and self._turn is None
            and self._warmup is None
            and self._adapter._ws is None
        )

    def prewarm(self, epoch: int, utterance_id: int) -> None:
        """Open only the socket. The first send or text commit owns the turn and its key."""
        if not self.can_prewarm or epoch <= self._cancelled or not self._allowed(epoch, utterance_id):
            return
        self._cancel_idle()
        self._last_prewarm_key = max(self._last_prewarm_key, (epoch, utterance_id))
        deadline = asyncio.get_running_loop().time() + self._handshake_timeout_s

        async def warm():
            if self._turn is not None:
                self._check(self._turn)
            elif self._closed or epoch <= self._cancelled or not self._allowed(epoch, utterance_id):
                return
            await self._open(deadline)

        task = asyncio.create_task(warm())
        self._warmup = _Warmup(epoch, utterance_id, task)
        task.add_done_callback(self._warmed)

    def _warmed(self, task):
        # Clear warmup ownership on both success and failure so can_prewarm recovers
        # immediately, and arm idle expiry only if the transport is still open and idle.
        failed = not task.cancelled() and task.exception() is not None
        if not self._warmup or self._warmup.task is not task:
            return
        if failed:
            exc = task.exception()
            _log.warning(
                "lazy_transport_prewarm_failed key=%s exc_type=%s err=%s",
                (self._warmup.epoch, self._warmup.utterance_id),
                type(exc).__name__,
                redact_provider_text(error_text(exc, limit=256))[:200],
            )
        self._warmup = None
        if not self._closed and self._turn is None and getattr(self._adapter, "_ws", None) is not None:
            self._arm_idle(self._last)

    async def _open(self, deadline, *, turn: _Turn | None = None):
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError("handshake expired")
        ws_before = getattr(self._adapter, "_ws", None)
        if turn is not None:
            turn.opening = True
        try:
            async with asyncio.timeout_at(deadline):
                if turn is not None and turn.text_ready is not None:
                    ready = turn.text_ready

                    async def prompt_when_ready():
                        await ready.wait()
                        self._check(turn)
                        return self._context.system_prompt

                    await self._adapter.open_for_text(prompt_when_ready)
                else:
                    await self._adapter.open(self._context.system_prompt)
        finally:
            if (
                turn is not None
                and self._last == turn.key
                and self._last_prewarm_key <= turn.key
                and self._turn in (None, turn)
            ):
                ws_after = getattr(self._adapter, "_ws", None)
                if ws_after is not ws_before and self._turn_owns_socket(turn, ws_after):
                    turn.ws = ws_after
            if turn is not None:
                turn.opening = False
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError("handshake expired")

    async def _finish_failed_turn(self, t: _Turn) -> None:
        if not t.task.done():
            try:
                async with asyncio.timeout(0.5):
                    await asyncio.gather(asyncio.shield(t.task), return_exceptions=True)
            except TimeoutError:
                t.task.cancel()
                await asyncio.gather(t.task, return_exceptions=True)

    async def wait_capacity(self, epoch: int, utterance_id: int, incoming_bytes: int) -> None:
        """Wait for the active turn's pump to drain backlog before pushing another chunk."""
        if self._max_pending_bytes is None:
            return
        key = (epoch, utterance_id)
        while True:
            t = self._turn
            if t is None or t.key != key or t.failure is not None or t.task.done():
                return
            if (
                t.pending_bytes + incoming_bytes <= self._max_pending_bytes
                and t.queue.qsize() < MAX_TURN_QUEUE_ITEMS - 1
            ):
                return
            t.drained.clear()
            waiter = asyncio.create_task(t.drained.wait())
            try:
                done, pending = await asyncio.wait(
                    {waiter, t.task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if waiter in pending:
                    waiter.cancel()
                    await asyncio.gather(waiter, return_exceptions=True)
                if t.task in done:
                    return
            except BaseException:
                if not waiter.done():
                    waiter.cancel()
                    await asyncio.gather(waiter, return_exceptions=True)
                raise

    async def _wait_clear_done(self, epoch: int) -> None:
        while (clear_done := self._clear_done) is not None:
            if self._closed or epoch <= self._cancelled:
                return
            await clear_done.wait()

    async def send(self, epoch: int, utterance_id: int, sample_start: int, pcm16: bytes):
        if not pcm16 or len(pcm16) % 2 or sample_start < 0:
            raise ValueError("invalid PCM interval")
        await self._wait_clear_done(epoch)
        key = (epoch, utterance_id)
        detached_ws = None
        need_retire_turn: _Turn | None = None
        failed_task: asyncio.Task | None = None
        exc_to_raise: Exception | None = None
        async with self._lock:
            t = self._turn
            if t is not None and t.failure is not None:
                self._turn = None
                await self._finish_failed_turn(t)
                if key == t.key:
                    raise t.failure
                _log.warning(
                    "lazy_transport_cleared_failed_turn prev_key=%s next_key=%s exc_type=%s",
                    t.key,
                    key,
                    type(t.failure).__name__,
                )
                t = None
            if t is None and self._max_pending_bytes is not None and len(pcm16) > self._max_pending_bytes:
                raise BufferError("audio send backlog exceeded")
            t = t or self._begin(key, sample_start)
            if key != t.key or t.committing or t.text_ready is not None:
                raise ValueError("inactive turn")
            self._check(t)
            if sample_start != t.end:
                raise ValueError("non-contiguous utterance")
            if self._max_pending_bytes is not None and t.pending_bytes + len(pcm16) > self._max_pending_bytes:
                exc_to_raise = BufferError("audio send backlog exceeded")
            elif t.queue.qsize() >= MAX_TURN_QUEUE_ITEMS - 1:
                exc_to_raise = BufferError("audio send queue full")
            if exc_to_raise is not None:
                t.failure = exc_to_raise
                self._turn = None
                current = getattr(self._adapter, "_ws", None)
                if self._turn_owns_socket(t, current):
                    if hasattr(self._adapter, "detach_socket"):
                        detached_ws = self._adapter.detach_socket(abort=True, preserve_goal=True)
                    else:
                        need_retire_turn = t
                t.task.cancel("buffer_limit")
                failed_task = t.task
            else:
                t.pending_bytes += len(pcm16)
                t.size += len(pcm16)
                t.end += len(pcm16) // 2
                t.queue.put_nowait(pcm16)
        if exc_to_raise is not None:
            if detached_ws is not None:
                await ws_close_bounded(detached_ws, timeout_s=WS_CLOSE_TIMEOUT_S)
            elif need_retire_turn is not None:
                await self._retire_turn_socket(need_retire_turn, reason="buffer_limit")
            if failed_task is not None:
                await asyncio.gather(failed_task, return_exceptions=True)
            raise exc_to_raise

    async def _retire_turn_socket(self, t: _Turn, *, reason: str = "retire"):
        current = getattr(self._adapter, "_ws", None)
        if not self._turn_owns_socket(t, current):
            return
        _log.info("lazy_transport_retire key=%s reason=%s", t.key, reason)
        try:
            async with asyncio.timeout(WS_CLOSE_TIMEOUT_S):
                await self._adapter.retire_socket(abort=True)
        except TimeoutError:
            _log.warning("lazy_transport_retire_timeout key=%s reason=%s", t.key, reason)

    async def _pump(self, t):
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        try:
            self._check(t)
            was_connected = getattr(self._adapter, "_ws", None) is not None
            warmup, self._warmup = self._warmup, None
            if warmup is not None:
                # QwenDuplex calls prewarm(wire_epoch, uid) before bumping wire_epoch += 1
                # on the same utterance's first send()/stream(). Treat an uncancelled
                # prewarm for the same utterance_id within that +1 handoff as the same turn
                # so a terminal refusal (e.g. 401/402/403) fails fast without double-dialing.
                same_turn = self._same_warmup(warmup, t.key)
                if same_turn or not warmup.task.done():
                    try:
                        async with asyncio.timeout_at(t.deadline) as cm:
                            await asyncio.shield(warmup.task)
                    except TimeoutError:
                        if cm.expired():
                            warmup.task.cancel("superseded_timeout")
                            await asyncio.gather(warmup.task, return_exceptions=True)
                            raise TimeoutError("handshake expired") from None
                        if same_turn:
                            raise
                        _log.warning(
                            "lazy_transport_stale_prewarm_ignored warmup_key=%s turn_key=%s exc_type=TimeoutError",
                            (warmup.epoch, warmup.utterance_id),
                            t.key,
                        )
                    except asyncio.CancelledError:
                        cur_task = asyncio.current_task()
                        if cur_task is not None and cur_task.cancelling():
                            warmup.task.cancel("turn_cancelled")
                            await asyncio.gather(warmup.task, return_exceptions=True)
                            raise
                        self._check(t)
                    except Exception as exc:
                        if same_turn:
                            raise
                        _log.warning(
                            "lazy_transport_stale_prewarm_ignored warmup_key=%s turn_key=%s exc_type=%s",
                            (warmup.epoch, warmup.utterance_id),
                            t.key,
                            type(exc).__name__,
                        )
                elif not warmup.task.cancelled():
                    warmup.task.exception()
                self._check(t)
            # A superseded warmup may never dial. open() checks readiness under
            # the session lock and also waits for an idle prompt refresh.
            await self._open(t.deadline, turn=t)
            dial_ms = (loop.time() - started_at) * 1000.0
            t.ws = getattr(self._adapter, "_ws", None)
            t.opened = True
            if not was_connected:
                _log.info("lazy_transport_connected key=%s dial_ms=%.1f", t.key, dial_ms)
            self._check(t)
            step = CHUNK_BYTES * 10
            while isinstance(packet := await t.queue.get(), bytes):
                for off in range(0, len(packet), step):
                    self._check(t)
                    part = packet[off : off + step]
                    if not await self._adapter.push_live_audio(part):
                        raise ConnectionError("audio socket retired")
                    t.pending_bytes -= len(part)
                    t.drained.set()
            result = await self._finish(t, packet)
            _log.info(
                "lazy_transport_turn_done key=%s audio_bytes=%d dur_ms=%.1f",
                t.key,
                t.size,
                (loop.time() - started_at) * 1000.0,
            )
            return result
        except asyncio.CancelledError:
            _log.info("lazy_transport_pump_cancelled key=%s", t.key)
            if not t.preserve_socket:
                await self._retire_turn_socket(t, reason="cancelled")
            raise
        except Exception as exc:
            t.failure = exc
            _log.warning(
                "lazy_transport_pump_failed key=%s exc_type=%s err=%s",
                t.key,
                type(exc).__name__,
                redact_provider_text(error_text(exc, limit=256))[:200],
            )
            await self._retire_turn_socket(t, reason=type(exc).__name__)

    async def commit(
        self,
        epoch: int,
        utterance_id: int,
        *,
        audio_pcm: bytes | None = None,
        frame: ScaledFrame | None = None,
        user_text: str = "",
        on_delta: Callable[[str], Awaitable[None] | None] | None = None,
    ) -> TurnTelemetry:
        await self._wait_clear_done(epoch)
        key = (epoch, utterance_id)
        async with self._lock:
            t = self._turn
            if t is not None and t.key != key and t.failure is not None:
                self._turn = None
                await self._finish_failed_turn(t)
                _log.warning(
                    "lazy_transport_cleared_failed_turn_on_commit prev_key=%s next_key=%s exc_type=%s",
                    t.key,
                    key,
                    type(t.failure).__name__,
                )
                t = None
            if t is None and user_text and not audio_pcm:
                t = self._begin(key, 0)
            if not t or t.key != key or t.committing:
                raise ValueError("inactive turn")
            if t.text_ready is not None:
                self._check(t)
                if audio_pcm is not None or not user_text:
                    raise ValueError("expected a text turn")
                t.text_ready.set()
            t.committing = True
            t.queue.put_nowait(_Commit(audio_pcm, frame, user_text, on_delta))
        try:
            result = await t.task
            if t.failure:
                # Revocation outranks even a simultaneous retryable handshake timeout.
                if t.text_allowed is not None:
                    self._check(t)
                raise t.failure
            self._check(t)
            return result
        finally:
            if self._turn is t:
                self._turn = None
                if not self._closed and not t.failure and not t.task.cancelled():
                    self._arm_idle(t.key)

    async def _finish(self, t: _Turn, request: _Commit):
        self._check(t)
        # From here normal streaming checks apply. A new confirmation can be a valid reply.
        t.text_allowed = None
        audio_pcm = request.audio_pcm
        if audio_pcm is not None and len(audio_pcm) % 2:
            raise ValueError("invalid audio length")
        async for delta in self._adapter.stream_turn(
            context=self._context,
            frame=request.frame,
            user_text=request.user_text,
            audio_pcm=audio_pcm,
            required_prefix_bytes=t.size,
        ):
            self._check(t)
            if request.on_delta:
                pending = request.on_delta(delta)
                if pending is not None:
                    await pending
        self._check(t)
        return self._adapter.last_telemetry

    async def _expire(self, key):
        try:
            await asyncio.sleep(self._tail)
            if not self._closed and self._last == key and self._turn is None:
                self._warmup = None
                _log.info("lazy_transport_idle_disconnect key=%s tail_s=%.1f", key, self._tail)
                await self._adapter.disconnect_idle()
        finally:
            if self._idle is asyncio.current_task():
                self._idle = None

    def mark_cancelled(self, epoch: int, *, clear_audio: bool = False) -> None:
        """Publish cancellation on the owner loop before its authority or epoch changes."""
        self._cancelled = max(epoch, self._cancelled)
        t = self._turn
        if t and t.key[0] <= epoch:
            t.preserve_socket = clear_audio and not t.committing

    async def clear_uncommitted_audio(self, epoch: int):
        """Discard uncommitted pre-streamed audio on `epoch` while keeping the warm WS open."""
        self.mark_cancelled(epoch, clear_audio=True)
        t = None
        retire = False
        detached_ws = None
        clear_done: asyncio.Event | None = None
        async with self._lock:
            cand = self._turn
            if not cand or cand.key[0] > epoch:
                return
            t = cand
            self._turn = None
            if t.committing:
                current = getattr(self._adapter, "_ws", None)
                if self._turn_owns_socket(t, current):
                    if hasattr(self._adapter, "detach_socket"):
                        detached_ws = self._adapter.detach_socket(abort=True, preserve_goal=True)
                    else:
                        retire = True
                t.task.cancel("clear_audio")
            else:
                t.preserve_socket = True
                clear_done = asyncio.Event()
                self._clear_done = clear_done
                self._clear_epoch = epoch
                t.task.cancel("clear_audio")
        if clear_done is not None:
            try:
                await asyncio.gather(t.task, return_exceptions=True)
                current = getattr(self._adapter, "_ws", None)
                if self._turn_owns_socket(t, current) and self._clear_done is clear_done:
                    await self._adapter.clear_live_audio()
                    if not self._closed and self._turn is None and self._last == t.key:
                        self._arm_idle(t.key)
            finally:
                if self._clear_done is clear_done:
                    self._clear_done = None
                clear_done.set()
            return
        if detached_ws is not None:
            await ws_close_bounded(detached_ws, timeout_s=WS_CLOSE_TIMEOUT_S)
        elif retire:
            await self._retire_turn_socket(t, reason="clear_audio")
        await asyncio.gather(t.task, return_exceptions=True)

    async def cancel(self, epoch: int, reason: str):
        self.mark_cancelled(epoch)
        t = None
        warmup = None
        detached_ws = None
        need_retire = False
        async with self._lock:
            if self._clear_done is not None and self._clear_epoch <= epoch:
                stale_clear, self._clear_done = self._clear_done, None
                stale_clear.set()
            cand = self._turn
            if cand and cand.key[0] > epoch:
                return
            if self._warmup and self._warmup.epoch <= epoch:
                warmup, self._warmup = self._warmup, None
                warmup.task.cancel(reason)
            if cand:
                _log.info("lazy_transport_cancel epoch=%s key=%s reason=%s", epoch, cand.key, reason)
                self._turn = None
                t = cand
                current = getattr(self._adapter, "_ws", None)
                if self._turn_owns_socket(t, current):
                    if hasattr(self._adapter, "detach_socket"):
                        detached_ws = self._adapter.detach_socket(abort=True, preserve_goal=True)
                    else:
                        need_retire = True
                t.task.cancel(reason)
        # Wait for warmup/pump teardown and socket close OUTSIDE self._lock so new epochs never block.
        if warmup is not None:
            await asyncio.gather(warmup.task, return_exceptions=True)
            # We took ownership from _warmed, possibly after open already finished.
            if (
                t is None
                and not self._closed
                and self._turn is None
                and self._warmup is None
                and getattr(self._adapter, "_ws", None) is not None
            ):
                self._arm_idle(self._last)
        if t is None:
            return
        if detached_ws is not None:
            await ws_close_bounded(detached_ws, timeout_s=WS_CLOSE_TIMEOUT_S)
        elif need_retire:
            await self._retire_turn_socket(t, reason=reason)
        await asyncio.gather(t.task, return_exceptions=True)

    async def close(self):
        self._closed = True
        epoch = max(self._last[0], self._warmup.epoch) if self._warmup else self._last[0]
        await self.cancel(epoch, "close")
        if self._idle:
            idle, self._idle = self._idle, None
            idle.cancel()
            await asyncio.gather(idle, return_exceptions=True)
        await self._adapter.close()
