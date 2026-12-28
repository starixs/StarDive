"""Offline regression tests for PR 3 concurrency, event-loop offload, and task lifecycle fixes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from freefall.commands import Command
from freefall.config import Config
from freefall.live.agent import LiveAgent
from freefall.live.base import LiveBackend
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.live.qwen_duplex import QwenDuplex, _await_probe_bounded
from freefall.live.speaker_lock import SpeakerExecutionLock
from freefall.server import dispatch
from freefall.server.display_stream import CAPABILITY as DISPLAY_SEGMENTS
from freefall.server.display_stream import FOREGROUND, SEGMENT
from freefall.server.session import HEADER, Session
from freefall.stardive.adapters.base import TurnTelemetry
from freefall.stardive.adapters.qwen_realtime import QwenRealtimeAdapter
from freefall.stardive.audio_gate import AudioGate
from freefall.stardive.context import ColdMemoryStore, ContextManager
from freefall.stardive.lazy_transport import LazyTransport
from freefall.stardive.memory_policy import MANAGED_DB_FILENAME
from freefall.stardive.runtime import ExecReceipt, StarDiveRuntime
from freefall.stardive.vision import ScaledFrame
from freefall.types import Frame


def _make_jpeg(w: int = 32, h: int = 24, color: tuple[int, int, int] = (40, 120, 200)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (w, h), color).save(buf, "JPEG")
    return buf.getvalue()


class _FakeWS:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, raw) -> None:
        if isinstance(raw, str):
            self.sent.append(json.loads(raw))


def _make_display_segment_packet(
    display_id: int,
    seq: int,
    source_seq: int,
    jpeg: bytes,
    *,
    w: int = 32,
    h: int = 24,
    priority: int = FOREGROUND,
    ts: float = 1.0,
) -> bytes:
    meta = json.dumps({"seq": seq, "display": display_id, "width": w, "height": h, "scale": 1.0}).encode("utf-8")
    body = len(meta).to_bytes(2, "big") + meta + jpeg
    digest = hashlib.sha256(body).digest()
    seg = SEGMENT.pack(display_id, 0, len(body), priority, source_seq) + digest + body
    return HEADER.pack(4, ts, seq) + seg


def test_p1_display_segments_verify_and_decode_runs_off_event_loop():
    """[P-1] Multi-display kind==4 SHA-256 + Pillow decode runs via asyncio.to_thread and drops on clear."""

    async def run():
        main_tid = threading.get_ident()
        decode_threads: list[int] = []

        s = Session(Config(stt="none", provider="fake:scripted", decider="local"), _FakeWS())
        s.owner = True
        s.owner_proof = "proof"
        await s.create(
            {
                "modes": ["drive"],
                "mode": "drive",
                "capture": "screen",
                "capabilities": [DISPLAY_SEGMENTS, "live.shared-displays"],
                "displays": [
                    {"id": 1, "origin": [0, 0], "scale": 1.0, "width_pt": 100, "height_pt": 100},
                    {"id": 2, "origin": [100, 0], "scale": 1.0, "width_pt": 100, "height_pt": 100},
                ],
            }
        )
        assert s.display_inbox is not None
        orig_verify = s.display_inbox._verify_and_decode

        def spy_verify(p, source, generation):
            decode_threads.append(threading.get_ident())
            return orig_verify(p, source, generation)

        s.display_inbox._verify_and_decode = spy_verify
        pkt = _make_display_segment_packet(1, seq=1, source_seq=1, jpeg=_make_jpeg(), ts=s.clock.now())
        await s.receive(pkt)
        assert decode_threads and decode_threads[0] != main_tid
        assert s.ring.newest() is not None and s.ring.newest().seq == 1

        # Clearing display_inbox while worker decode is in flight must drop the stale frame.
        entered = threading.Event()
        release = threading.Event()

        def blocking_verify(p, source, generation):
            entered.set()
            release.wait(timeout=2.0)
            return orig_verify(p, source, generation)

        s.display_inbox._verify_and_decode = blocking_verify
        pkt2 = _make_display_segment_packet(
            1, seq=2, source_seq=2, jpeg=_make_jpeg(color=(10, 20, 30)), ts=s.clock.now()
        )
        recv_task = asyncio.create_task(s.receive(pkt2))
        await asyncio.to_thread(entered.wait, 2.0)
        s.display_inbox.clear()
        release.set()
        await recv_task
        assert s.ring.newest().seq == 1
        await s.close()

    asyncio.run(run())


def test_p1_dispatch_crop_png_runs_off_event_loop(monkeypatch):
    """[P-1] dispatch.py offloads crop_png() via asyncio.to_thread."""

    async def run():
        main_tid = threading.get_ident()
        crop_threads: list[int] = []
        orig_crop = dispatch.crop_png

        def spy_crop(frame, args):
            crop_threads.append(threading.get_ident())
            return orig_crop(frame, args)

        monkeypatch.setattr(dispatch, "crop_png", spy_crop)
        ws = _FakeWS()
        s = Session(Config(stt="none", provider="fake:scripted", decider="local"), ws)
        frame = Frame(_make_jpeg(64, 48), 64, 48, s.clock.now(), seq=1, meta={"meta_received": True, "client_ts": 1.0})
        s.ring.push(frame, seq=1)
        sink = dispatch.WireSink(s)
        s.cmd_id = "c_copy_1"
        cmd = Command("copy", {"x": 0, "y": 0, "w": 32, "h": 24}, "copy 0 0 32 24")

        async def _auto_reply():
            while not any(m["type"] == "computer.commands" for m in ws.sent):
                await asyncio.sleep(0.005)
            sent_cmd = next(m for m in ws.sent if m["type"] == "computer.commands")["data"]["cmds"][0]
            assert "image" in sent_cmd
            s.resolve(sent_cmd["cmd_id"], {"cmd_id": sent_cmd["cmd_id"], "ok": True, "via": "clipboard"})

        replier = asyncio.create_task(_auto_reply())
        try:
            res = await sink.execute(cmd, frame)
        finally:
            if not replier.done():
                replier.cancel()
            await asyncio.gather(replier, return_exceptions=True)
            await s.close()
        assert res.error is None
        assert crop_threads and crop_threads[0] != main_tid

    asyncio.run(run())


def test_p2_live_start_loads_audio_gate_off_event_loop(tmp_path, monkeypatch):
    """[P-2] Session.live_start loads MicProfileStore + FireRedVAD AudioGate off the event loop."""

    async def run():
        main_tid = threading.get_ident()
        gate_threads: list[int] = []

        s = Session(Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), _FakeWS())
        s.owner = True
        s.owner_proof = "proof"
        s.platform = "macos"
        s.capabilities.add("live")

        def fake_make_gate(settings):
            gate_threads.append(threading.get_ident())
            gate = AudioGate()
            gate.detector = SimpleNamespace(backend="firered")
            return gate

        monkeypatch.setattr(s, "_make_macos_audio_gate", fake_make_gate)
        monkeypatch.setattr("freefall.server.session._mac_speaker_encoder", lambda _store, *, mic_uid=None: None)

        class _StubAgent:
            def __init__(self, session, spec, **kwargs):
                self.s = session
                self.spec = spec
                self.backend = SimpleNamespace(name=spec, max_fps=1)
                self._closed = False
                self._interrupt_seq = 0
                self.replay = None

            async def start(self):
                return None

            async def close(self):
                self._closed = True

            def cancel_tools(self):
                return []

        monkeypatch.setattr("freefall.live.qwen_direct.QwenDirectLiveAgent", _StubAgent)
        await s.live_start("qwen-direct:offline")
        assert gate_threads and gate_threads[0] != main_tid
        await s.close()

    asyncio.run(run())


def test_p2_qwen_duplex_feed_async_runs_gate_off_event_loop_and_preserves_order():
    """[P-2] QwenDuplex.feed_async runs gate.feed_packet on a FIFO worker thread and closes cleanly."""

    async def run():
        main_tid = threading.get_ident()
        seen: list[tuple[int, int]] = []

        class _SpyGate(AudioGate):
            def feed_packet(self, packet, client_ts=None, *, target_silence_ms=600, pending_bytes=0):
                seen.append((threading.get_ident(), int.from_bytes(packet[:2], "little")))
                return []

        s = Session(Config(stt="none", provider="fake:scripted", decider="local"), _FakeWS())
        adapter = QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        spy_gate = _SpyGate()
        agent = QwenDirectLiveAgent(s, adapter=adapter, idle_disconnect_s=None, audio_gate=spy_gate)
        agent.duplex = QwenDuplex(agent, SpeakerExecutionLock("sid", None), spy_gate, None)
        s.live = agent
        try:
            for seq in range(1, 6):
                pcm = seq.to_bytes(2, "little") + b"\x00" * 958
                await s.receive(HEADER.pack(2, seq * 0.02, seq) + pcm)
            assert [seq for _, seq in seen] == [1, 2, 3, 4, 5]
            assert all(tid != main_tid for tid, _ in seen)
            assert agent.duplex._gate_executor is not None
        finally:
            await agent.close()
        assert agent.duplex._gate_executor is None

    asyncio.run(run())


def test_p3_purge_managed_fastbrain_db_runs_off_event_loop_and_serializes(tmp_path, monkeypatch):
    """[P-3] _purge_managed_fastbrain_db offloads open/purge/vacuum off the event loop and serializes overlapping calls."""

    async def run():
        main_tid = threading.get_ident()
        db_path = tmp_path / MANAGED_DB_FILENAME
        st = ColdMemoryStore(db_path, encrypt=False)
        st.upsert_task("scope/t1", "secret task", "active")
        st.close()

        purge_threads: list[int] = []
        active_purges = 0
        max_concurrent = 0
        orig_purge = ColdMemoryStore.purge_scope

        def spy_purge(self, prefix, *, vacuum=False):
            nonlocal active_purges, max_concurrent
            purge_threads.append(threading.get_ident())
            active_purges += 1
            max_concurrent = max(max_concurrent, active_purges)
            time.sleep(0.03)
            try:
                return orig_purge(self, prefix, vacuum=vacuum)
            finally:
                active_purges -= 1

        monkeypatch.setattr(ColdMemoryStore, "purge_scope", spy_purge)
        s = Session(Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), _FakeWS())
        s.owner = True
        s._purge_managed_fastbrain_db()
        s._purge_managed_fastbrain_db()
        assert s._pending_fastbrain_purge is True
        await asyncio.gather(*list(s._live_writes))
        assert s._pending_fastbrain_purge is False
        assert len(purge_threads) == 2
        assert all(tid != main_tid for tid in purge_threads)
        assert max_concurrent == 1

        chk = ColdMemoryStore(db_path, encrypt=False)
        assert chk.list_tasks(prefix="scope/") == []
        chk.close()
        await s.close()

    asyncio.run(run())


def test_p4_live_start_race_with_live_stop_closes_orphan_agent(monkeypatch):
    """[P-4] live_stop() arriving during agent.start() must prevent orphan agent publication and close it."""

    async def run():
        start_entered = asyncio.Event()
        release_start = asyncio.Event()
        closed_agents: list[str] = []

        class _SlowLiveAgent:
            def __init__(self, session, backend, resolver, decider, speak=False):
                self.s = session
                self.backend = backend
                self._closed = False

            async def start(self):
                start_entered.set()
                await release_start.wait()

            async def close(self, *, keep_task: bool = False):
                self._closed = True
                closed_agents.append("live")

        class _FakeBackend(LiveBackend):
            name = "fake:live"

            async def connect(self, system, tools, *, speak=False):
                return None

            async def send_frame(self, jpeg, mime="image/jpeg"):
                return None

            async def send_audio(self, pcm):
                return None

            async def send_tool_result(self, call_id, name, result):
                return None

            async def send_text(self, text):
                return None

            async def events(self):
                if False:
                    yield None

            async def close(self):
                return None

        monkeypatch.setattr("freefall.live.make_backend", lambda *_a, **_k: _FakeBackend())
        monkeypatch.setattr("freefall.live.LiveAgent", _SlowLiveAgent)
        monkeypatch.setattr("freefall.live.fallbacks", lambda _spec: ())

        s = Session(Config(stt="none", provider="fake:scripted", decider="local", live_provider="fake:live"), _FakeWS())
        s.owner = True
        start_task = asyncio.create_task(s.live_start("fake:live"))
        await asyncio.wait_for(start_entered.wait(), timeout=2.0)

        # Concurrent live_stop while agent.start() is suspended.
        await s.live_stop()
        release_start.set()
        await start_task

        assert s.live is None
        assert closed_agents == ["live"]
        await s.close()

    asyncio.run(run())


def test_p6_lazy_transport_does_not_hold_lock_during_clear_or_cancel():
    """[P-6] clear_uncommitted_audio and cancel must release self._lock before awaiting I/O or task teardown."""

    async def run():
        clear_entered = asyncio.Event()
        release_clear = asyncio.Event()
        lock_held_during_clear: list[bool] = []
        warm_ws = SimpleNamespace(transport=SimpleNamespace(abort=lambda: None), close=AsyncMock())

        class _WarmAdapter:
            def __init__(self):
                self._ws = warm_ws

            async def open(self, system_prompt):
                self._ws = warm_ws

            async def push_live_audio(self, pcm):
                return True

            async def clear_live_audio(self):
                lock_held_during_clear.append(lt._lock.locked())
                clear_entered.set()
                await release_clear.wait()

            async def retire_socket(self, *, abort=False, preserve_goal=True):
                self._ws = None

            async def close(self):
                self._ws = None

        adapter = _WarmAdapter()
        lt = LazyTransport(adapter, ContextManager())
        try:
            await lt.send(1, 1, 0, b"\x00" * 640)
            await asyncio.sleep(0.01)
            clear_task = asyncio.create_task(lt.clear_uncommitted_audio(1))
            await asyncio.wait_for(clear_entered.wait(), timeout=1.0)
            assert lock_held_during_clear == [False]
            assert not lt._lock.locked()
            # Concurrent cancel(2) must complete immediately without blocking on clear_live_audio.
            await asyncio.wait_for(lt.cancel(2, "stop"), timeout=0.5)
            release_clear.set()
            await clear_task
        finally:
            release_clear.set()
            await lt.close()

        # Also verify cancel() does not hold _lock while awaiting warmup teardown.
        warm_entered = asyncio.Event()
        release_warm = asyncio.Event()
        lock_held_during_warm_cancel: list[bool] = []

        class _SlowOpenAdapter:
            def __init__(self):
                self._ws = None

            async def open(self, system_prompt):
                warm_entered.set()
                try:
                    await asyncio.Future()
                finally:
                    lock_held_during_warm_cancel.append(lt2._lock.locked())
                    await release_warm.wait()

            async def close(self):
                self._ws = None

        lt2 = LazyTransport(_SlowOpenAdapter(), ContextManager())
        try:
            lt2.prewarm(1, 1)
            await asyncio.wait_for(warm_entered.wait(), timeout=1.0)
            cancel_task = asyncio.create_task(lt2.cancel(1, "abort"))
            await asyncio.sleep(0.02)
            assert not lt2._lock.locked()
            assert lock_held_during_warm_cancel == [False]
            release_warm.set()
            await cancel_task
        finally:
            release_warm.set()
            await lt2.close()

    asyncio.run(run())


def test_p7_duplex_reset_draining_disconnect_probe_and_bg_tasks():
    """[P-7] Verify keep_live_connection reset, draining cancellation, disconnect close, probe cleanup, and _bg_tasks."""

    async def run():
        loop = asyncio.get_running_loop()
        loop_exceptions: list[dict] = []
        orig_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _l, ctx: loop_exceptions.append(ctx))
        try:
            # 1. _await_probe_bounded consumes exceptions on timed-out / failing tasks.
            async def _failing_probe():
                try:
                    await asyncio.sleep(1.0)
                except asyncio.CancelledError:
                    raise RuntimeError("late probe boom") from None

            t = asyncio.create_task(_failing_probe())
            res = await _await_probe_bounded(t, 0.01)
            assert res is None
            await asyncio.sleep(0.03)
            assert not loop_exceptions

            # 2. QwenDuplex.reset() clears keep_live_connection, and close() cancels disconnect.
            s = Session(Config(stt="none", provider="fake:scripted", decider="local"), _FakeWS())
            agent = QwenDirectLiveAgent(s, adapter=QwenRealtimeAdapter("offline"), idle_disconnect_s=None)
            duplex = QwenDuplex(agent, SpeakerExecutionLock("sid", None), None, None)
            duplex.keep_live_connection = True
            duplex.reset()
            assert duplex.keep_live_connection is False

            disc_cancelled = False

            async def _hanging_disc():
                nonlocal disc_cancelled
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    disc_cancelled = True
                    raise

            duplex.disconnect = asyncio.create_task(_hanging_disc())
            await asyncio.sleep(0.01)
            await duplex.close()
            assert disc_cancelled is True
            assert duplex.disconnect is None

            # 3. _bg_tasks tracking on Session, QwenDirectLiveAgent, and LiveAgent.
            async def _fail_bg():
                raise ValueError("bg boom")

            live_agent = LiveAgent(s, SimpleNamespace(name="fake:live", close=AsyncMock()), None, None)
            bg_s = s._track_bg_task(asyncio.create_task(_fail_bg()))
            bg_a = agent._track_bg_task(asyncio.create_task(_fail_bg()))
            bg_l = live_agent._track_bg_task(asyncio.create_task(_fail_bg()))
            await asyncio.sleep(0.02)
            assert bg_s not in s._bg_tasks
            assert bg_a not in agent._bg_tasks
            assert bg_l not in live_agent._bg_tasks
            assert not loop_exceptions
            await live_agent.close()
            await agent.close()
            await s.close()
        finally:
            loop.set_exception_handler(orig_handler)

    asyncio.run(run())


def test_p8_desktop_memory_and_stardive_runtime_off_thread_and_flush_on_error():
    """[P-8] _record_desktop_memory runs off-thread; StarDiveRuntime.run_episode offloads finish_turn and flushes on error."""

    async def run():
        main_tid = threading.get_ident()
        mem_threads: list[int] = []

        class _FakeDesktopMemory:
            def __init__(self):
                self.items: list[str] = []

            def record(self, title: str) -> None:
                mem_threads.append(threading.get_ident())
                self.items.append(title)

            def context(self) -> str:
                return "tasks: " + ",".join(self.items)

        s = Session(Config(stt="none", provider="fake:scripted", decider="local"), _FakeWS())
        s.desktop_memory = _FakeDesktopMemory()
        await s._record_desktop_memory("打开日历")
        assert mem_threads and mem_threads[0] != main_tid
        assert s.memory == "tasks: 打开日历"
        await s.close()

        # StarDiveRuntime: finish_turn off-thread + flush_writes guaranteed on exception.
        finish_threads: list[int] = []
        finish_done = False

        class _SpyContext(ContextManager):
            def finish_turn(self, turn, assistant_text, receipt=""):
                nonlocal finish_done
                finish_threads.append(threading.get_ident())
                time.sleep(0.03)
                super().finish_turn(turn, assistant_text, receipt)
                finish_done = True

        class _FakeAdapter:
            name = "fake"
            arch = "http"
            model = "fake"
            last_telemetry = TurnTelemetry(model="fake", arch="http", audio_mode="text")

            async def open(self, system_prompt):
                return None

            async def close(self):
                return None

            async def stream_turn(self, **_kwargs):
                yield "click 500 500\n"

        step_calls = 0

        class _FailingSecondStepEnv:
            async def capture_frame(self, *, tier: str = "cruise") -> ScaledFrame:
                nonlocal step_calls
                step_calls += 1
                if step_calls >= 2:
                    raise RuntimeError("capture crashed on step 2")
                return ScaledFrame(
                    jpeg=_make_jpeg(),
                    width=32,
                    height=24,
                    src_width=32,
                    src_height=24,
                    tiles=1,
                    tier=tier,
                    frame_ts=time.monotonic(),
                    seq=step_calls,
                )

            def current_cursor_norm(self):
                return None

            def visible_control_boxes_norm(self):
                return ()

            async def execute(self, cmd, *, x_norm=None, y_norm=None):
                return ExecReceipt(ok=True, status="ok")

            def on_stream_event(self, event):
                return None

        rt = StarDiveRuntime(
            _FakeAdapter(),
            _FailingSecondStepEnv(),
            context=_SpyContext(),
            enable_roi_guard=False,
            settle_delay_s=0.0,
            max_steps=4,
        )
        with pytest.raises(RuntimeError, match="capture crashed on step 2"):
            await rt.run_episode(user_text="测试")
        assert finish_done is True
        assert not rt._bg_writes
        assert finish_threads and finish_threads[0] != main_tid

    asyncio.run(run())
