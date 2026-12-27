"""Tests for pausing/discarding live audio input without interrupting a running task."""

from __future__ import annotations

import asyncio
import io
import json
import math
import struct
from typing import AsyncIterator

from PIL import Image

from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import HEADER, Session
from freefall.stardive.adapters.base import ModelSessionAdapter, TurnTelemetry


def _jpeg(w: int = 1280, h: int = 800, color: tuple[int, int, int] = (240, 240, 240)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def _pcm24k_tone(ms: int = 180, amp: int = 6000) -> bytes:
    n = int(24000 * ms / 1000)
    return struct.pack(f"<{n}h", *[int(amp * math.sin(2 * math.pi * 440 * i / 24000)) for i in range(n)])


class _SlowMultiStepAdapter(ModelSessionAdapter):
    arch = "realtime_ws"
    model = "qwen3.8-omni-flash-realtime"
    name = "stub:qwen-direct"

    def __init__(self, replies: list[str], step_gate: asyncio.Event, step1_started: asyncio.Event) -> None:
        super().__init__()
        self._replies = list(replies)
        self._step_gate = step_gate
        self._step1_started = step1_started
        self.calls = 0

    async def stream_turn(
        self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None
    ) -> AsyncIterator[str]:
        self.calls += 1
        if self.calls == 1:
            self._step1_started.set()
            await self._step_gate.wait()
        txt = self._replies.pop(0) if self._replies else "done 已完成\n"
        self.last_telemetry = TurnTelemetry(
            model=self.model, arch=self.arch, audio_mode="pcm_stream", ttft_ms=8.0, raw_text=txt
        )
        yield txt


class _FakeWS:
    def __init__(self, holder: list[Session | None]) -> None:
        self.messages: list[dict] = []
        self._holder = holder

    async def send(self, raw) -> None:
        msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
        self.messages.append(msg)
        if msg.get("type") == "computer.commands":
            s = self._holder[0]
            if s is not None:
                for item in (msg.get("data") or {}).get("cmds") or []:
                    s.resolve(item["cmd_id"], {"ok": True})
                    seq = s.ring.seq + 1
                    image = _jpeg(color=((seq * 35) % 250, 90, 180))
                    asyncio.get_running_loop().call_soon(s.media, HEADER.pack(1, float(seq), seq) + image)


def test_discard_audio_unblocks_in_flight_noise_and_keeps_running_task_alive(monkeypatch):
    async def run():
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        cfg = Config(stt="none", live_silence_ms=650)
        session = Session(cfg, ws)
        holder[0] = session
        session.mode = "drive"
        session.modes.add("drive")
        session.consent = True

        # Ensure bundled local transcription path is active so ambient noise clears _speech_ready.
        from freefall.audio import local_speech

        monkeypatch.setattr(local_speech, "is_bundled", lambda *_args, **_kw: True)

        step_gate = asyncio.Event()
        step1_started = asyncio.Event()
        adapter = _SlowMultiStepAdapter(
            ["click 500 500\n", "done 任务未被静音打断，顺利完成\n"],
            step_gate=step_gate,
            step1_started=step1_started,
        )
        agent = QwenDirectLiveAgent(
            session,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=4,
            db_path=":memory:",
        )
        session.live = agent
        await agent.start()
        try:
            session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
            # Start a voice task via normal utterance.
            turn_task = asyncio.create_task(agent._run_utterance(b"\x01\x00" * 1600, user_note=""))
            await asyncio.wait_for(step1_started.wait(), timeout=2.0)

            # While the task is running, office ambient noise crosses SpeechOnsetGate (180ms tone),
            # entering _barge_recording and clearing _speech_ready (holding input).
            noise = _pcm24k_tone(180)
            for i in range(0, len(noise), 960):
                session.media(HEADER.pack(2, 0.5 + i / 48000.0, i // 960 + 1) + noise[i : i + 960])
            assert agent._barge_recording is True
            assert agent.holding_input() is True

            # User clicks Pause voice input -> client sends input.audio.end(discard=True).
            await session.receive(json.dumps({"type": "input.audio.end", "data": {"discard": True}}))

            # Buffered ambient noise must be discarded immediately and wait_for_speech unblocked,
            # while the running task stays completely alive and uncancelled.
            assert agent._barge_recording is False
            assert agent.holding_input() is False
            assert agent.vad.is_speaking is False
            assert agent.onset_gate.speaking is False
            assert agent.stats["barge_ins"] == 0
            assert not turn_task.done()

            # Let step 1 emit click and step 2 emit done -> task completes cleanly without interruption!
            step_gate.set()
            await asyncio.wait_for(turn_task, timeout=3.0)

            dispatched = [
                c["line"]
                for m in ws.messages
                if m.get("type") == "computer.commands"
                for c in (m.get("data") or {}).get("cmds", [])
            ]
            assert dispatched == ["click 640 400"]
            assert any(
                m.get("type") == "live.transcript"
                and (m.get("data") or {}).get("role") == "agent"
                and "顺利完成" in str((m.get("data") or {}).get("text", ""))
                for m in ws.messages
            )
            assert session.live is agent
        finally:
            await agent.close()

    asyncio.run(run())


def test_idle_manual_live_stop_discards_unfinished_speech_without_asr_or_draft(monkeypatch):
    async def run():
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        cfg = Config(stt="none", live_silence_ms=650)
        session = Session(cfg, ws)
        holder[0] = session
        session.mode = "drive"
        session.modes.add("drive")
        session.consent = True

        from freefall.audio import local_speech

        transcribe_called = False
        monkeypatch.setattr(local_speech, "is_bundled", lambda *_args, **_kw: True)

        class _GuardTranscriber:
            def __init__(self, *_args, **_kw):
                pass

            async def transcribe(self, pcm: bytes, rate: int) -> str:
                nonlocal transcribe_called
                transcribe_called = True
                return "不应转写"

        monkeypatch.setattr(local_speech, "LocalTranscription", _GuardTranscriber)

        step_gate = asyncio.Event()
        step1_started = asyncio.Event()
        adapter = _SlowMultiStepAdapter(
            ["done 不应执行\n"],
            step_gate=step_gate,
            step1_started=step1_started,
        )
        agent = QwenDirectLiveAgent(
            session,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=4,
            db_path=":memory:",
        )
        session.live = agent
        await agent.start()
        try:
            session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
            speech = _pcm24k_tone(240)
            for i in range(0, len(speech), 960):
                session.media(HEADER.pack(2, 0.2 + i / 48000.0, i // 960 + 1) + speech[i : i + 960])
            assert agent.vad.is_speaking is True

            await session.receive(json.dumps({"type": "live.stop", "data": {}}))

            assert adapter.calls == 0
            assert transcribe_called is False
            user_transcripts = [
                m
                for m in ws.messages
                if m.get("type") == "live.transcript" and (m.get("data") or {}).get("role") == "user"
            ]
            assert user_transcripts == []
        finally:
            await agent.close()

    asyncio.run(run())


def test_discard_audio_during_active_turn_does_not_cancel_in_flight_ws_send():
    async def run():
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        cfg = Config(stt="none", live_silence_ms=650)
        session = Session(cfg, ws)
        holder[0] = session
        session.mode = "drive"
        session.modes.add("drive")
        session.consent = True

        step_gate = asyncio.Event()
        step1_started = asyncio.Event()
        adapter = _SlowMultiStepAdapter(["done ok\n"], step_gate=step_gate, step1_started=step1_started)
        agent = QwenDirectLiveAgent(
            session,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=4,
            db_path=":memory:",
        )
        session.live = agent
        await agent.start()
        try:
            session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
            turn_task = asyncio.create_task(agent._run_utterance(b"\x01\x00" * 1600, user_note=""))
            await asyncio.wait_for(step1_started.wait(), timeout=2.0)

            # Simulate an in-flight audio send task on the active turn.
            in_flight_cancelled = False

            async def _fake_send():
                nonlocal in_flight_cancelled
                try:
                    await asyncio.sleep(5)
                except asyncio.CancelledError:
                    in_flight_cancelled = True
                    raise

            agent._audio_send = asyncio.create_task(_fake_send())
            await asyncio.sleep(0)
            agent.discard_audio()
            await asyncio.sleep(0)

            assert in_flight_cancelled is False
            agent._audio_send.cancel()
            step_gate.set()
            await asyncio.wait_for(turn_task, timeout=2.0)
        finally:
            await agent.close()

    asyncio.run(run())


def _make_duplex_live(monkeypatch, peers, lock=None):
    from unittest.mock import AsyncMock

    from freefall.audio.silero import SileroDetector
    from freefall.stardive.adapters import qwen_realtime
    from freefall.stardive.audio_gate import AudioGate
    from test_qwen_live_control import Client

    dial = AsyncMock(side_effect=peers)
    monkeypatch.setattr(qwen_realtime, "ws_connect", dial)
    client = Client("success")
    now = [0.0]
    gate = AudioGate(SileroDetector(probability=lambda _samples: 1.0), clock=lambda: now[0])
    adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
    agent = client.session.live = QwenDirectLiveAgent(
        client.session,
        adapter=adapter,
        db_path=":memory:",
        audio_gate=gate,
        speaker_lock=lock,
        stream_audio_live=True,
        heartbeat_s=0.1,
    )
    return agent, client, dial, now


async def _until(predicate, timeout: float = 3.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.005)


def test_idle_manual_keep_task_pause_flushes_duplex_utterance_and_executes_muted(monkeypatch):
    import pytest

    pytest.importorskip("numpy")
    from test_stardive_ws_window import _Peer, _Turn

    async def run():
        peer = _Peer([_Turn("click 500 500"), _Turn("done 已执行完成")])
        agent, client, dial, now = _make_duplex_live(monkeypatch, [peer])
        await agent.start()
        client.frame(1)
        try:
            # Speak 400ms rapidly (opens AudioGate, no EOU silence timeout yet), then immediately mute.
            chunk = _pcm24k_tone(20, amp=4000)
            for idx in range(20):
                now[0] += 0.02
                await client.session.receive(HEADER.pack(2, now[0], idx + 1) + chunk)
            assert agent.duplex is not None
            assert agent.duplex.gate.state == "open"
            assert agent.stats["turns"] == 0

            # Manual mute sends live.stop(keep_task=True) without prior discard.
            await client.session.receive(json.dumps({"type": "live.stop", "data": {"keep_task": True}}))

            assert client.states, "expected live.state(on=False, audio_on=False, task_active=True)"
            assert client.states[0]["on"] is False
            assert client.states[0]["audio_on"] is False
            assert client.states[0]["task_active"] is True

            # Late audio after mute must be ignored while the flushed utterance runs.
            now[0] += 0.02
            await client.session.receive(HEADER.pack(2, now[0], 99) + chunk)

            await _until(lambda: client.session.live is None and len(client.states) >= 2)
            assert dial.call_count == 1
            assert client.commands == ["click 320 200"]
            assert any("已执行完成" in ans for ans in client.answers)
            assert client.states[-1]["on"] is False
            assert client.states[-1]["audio_on"] is False
            assert client.states[-1]["task_active"] is False
        finally:
            await agent.close()

    asyncio.run(run())


def test_idle_manual_keep_task_pause_enforces_speaker_lock_and_retires_on_rejection(monkeypatch):
    import pytest

    pytest.importorskip("numpy")
    from test_mac_speaker_lock import OTHER, make_lock
    from test_stardive_ws_window import _Peer, _Turn

    async def run():
        peer = _Peer([_Turn("click 500 500\ndone 不应执行")])
        lock = make_lock(lambda _samples: OTHER)
        agent, client, dial, now = _make_duplex_live(monkeypatch, [peer], lock=lock)
        await agent.start()
        client.frame(1)
        try:
            chunk = _pcm24k_tone(20, amp=4000)
            for idx in range(20):
                now[0] += 0.02
                await client.session.receive(HEADER.pack(2, now[0], idx + 1) + chunk)
            assert agent.duplex is not None
            assert agent.duplex.gate.state == "open"

            await client.session.receive(json.dumps({"type": "live.stop", "data": {"keep_task": True}}))
            await _until(lambda: client.session.live is None)

            assert not dial.called
            assert client.commands == []
            assert agent.stats["turns"] == 0
            assert client.states[-1]["on"] is False
            assert client.states[-1]["audio_on"] is False
            assert client.states[-1]["task_active"] is False
        finally:
            await agent.close()

    asyncio.run(run())


def test_idle_manual_keep_task_pause_while_silent_or_discarded_closes_immediately(monkeypatch):
    import pytest

    pytest.importorskip("numpy")
    from test_stardive_ws_window import _Peer, _Turn

    async def run():
        # Case A: completely silent -> immediate shutdown without task_active=True.
        peer_a = _Peer([_Turn("done 不应执行")])
        agent_a, client_a, dial_a, _ = _make_duplex_live(monkeypatch, [peer_a])
        await agent_a.start()
        client_a.frame(1)
        try:
            await client_a.session.receive(json.dumps({"type": "live.stop", "data": {"keep_task": True}}))
            assert client_a.session.live is None
            assert not dial_a.called
            assert not any(s.get("task_active") is True for s in client_a.states)
        finally:
            await agent_a.close()

        # Case B: discard sent before keep_task=True (e.g. idle silence timeout) -> drops speech & closes.
        peer_b = _Peer([_Turn("done 不应执行")])
        agent_b, client_b, dial_b, now_b = _make_duplex_live(monkeypatch, [peer_b])
        await agent_b.start()
        client_b.frame(1)
        try:
            chunk = _pcm24k_tone(20, amp=4000)
            for idx in range(20):
                now_b[0] += 0.02
                await client_b.session.receive(HEADER.pack(2, now_b[0], idx + 1) + chunk)
            assert agent_b.duplex is not None and agent_b.duplex.gate.state == "open"
            await client_b.session.receive(json.dumps({"type": "input.audio.end", "data": {"discard": True}}))
            await client_b.session.receive(json.dumps({"type": "live.stop", "data": {"keep_task": True}}))
            assert client_b.session.live is None
            assert agent_b.stats["turns"] == 0
            assert client_b.commands == []
            assert not any(e.get("type") == "response.create" for e in peer_b.sent)
            assert not any(s.get("task_active") is True for s in client_b.states)
        finally:
            await agent_b.close()

    asyncio.run(run())


def test_mid_task_keep_task_pause_discards_new_duplex_speech_and_finishes_running_task(monkeypatch):
    import pytest

    pytest.importorskip("numpy")
    from test_stardive_ws_window import _Peer, _Turn

    async def run():
        gate_release = asyncio.Event()
        step1_sent = asyncio.Event()

        class _GatedClient:
            def __init__(self):
                from test_qwen_live_control import Client

                self.inner = Client("takeover")
                self.session = self.inner.session
                self.states = self.inner.states
                self.answers = self.inner.answers
                self.commands = self.inner.commands
                self.session.ws = self
                self._cmd_ids: list[str] = []

            def frame(self, seq):
                self.inner.frame(seq)

            async def send(self, raw):
                msg = json.loads(raw)
                d = msg["data"]
                if msg["type"] == "live.state":
                    self.states.append(d)
                elif msg["type"] == "live.transcript":
                    self.answers.append(d["text"])
                elif msg["type"] == "computer.commands":
                    for item in d["cmds"]:
                        self.commands.append(item["line"])
                        self._cmd_ids.append(item["cmd_id"])
                    step1_sent.set()

            async def ack_all(self):
                for cid in list(self._cmd_ids):
                    self._cmd_ids.remove(cid)
                    await self.session.receive(
                        json.dumps(
                            {"type": "computer.command.results", "data": {"results": [{"cmd_id": cid, "ok": True}]}}
                        )
                    )
                    self.frame(len(self.commands) + 1)

        from unittest.mock import AsyncMock

        from freefall.audio.silero import SileroDetector
        from freefall.stardive.adapters import qwen_realtime
        from freefall.stardive.audio_gate import AudioGate

        peer = _Peer([_Turn("click 500 500"), _Turn("done 原任务已完成")])
        dial = AsyncMock(side_effect=[peer])
        monkeypatch.setattr(qwen_realtime, "ws_connect", dial)
        client = _GatedClient()
        now = [0.0]
        gate = AudioGate(SileroDetector(probability=lambda _s: 1.0), clock=lambda: now[0])
        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)

        class _StubRecognizer:
            def __init__(self):
                self.calls = 0

            async def transcribe(self, _pcm: bytes, _rate: int) -> str:
                self.calls += 1
                return "打开设置。" if self.calls == 1 else "嗯"

        agent = client.session.live = QwenDirectLiveAgent(
            client.session,
            adapter=adapter,
            db_path=":memory:",
            audio_gate=gate,
            local_transcriber=_StubRecognizer(),
            stream_audio_live=True,
            heartbeat_s=0.1,
        )
        await agent.start()
        client.frame(1)
        try:
            chunk = _pcm24k_tone(20, amp=4000)
            silence = bytes(960)
            # Utterance 1 completes normally and starts executing step 1.
            for idx in range(15):
                now[0] += 0.02
                await client.session.receive(HEADER.pack(2, now[0], idx + 1) + chunk)
            for idx in range(35):
                now[0] += 0.02
                await client.session.receive(HEADER.pack(2, now[0], idx + 20) + silence)
            await asyncio.wait_for(step1_sent.wait(), timeout=3.0)

            # Mid-task ambient speech opens AudioGate, then user mutes with keep_task=True.
            for idx in range(10):
                now[0] += 0.02
                await client.session.receive(HEADER.pack(2, now[0], idx + 100) + chunk)
            assert agent.duplex is not None and agent.duplex.gate.state == "open"
            await client.session.receive(json.dumps({"type": "live.stop", "data": {"keep_task": True}}))

            # Mid-task mute MUST discard the new speech, keep the running task alive, and retire after step 2.
            assert agent.duplex.gate.state == "closed"
            assert agent.duplex.current is None
            await client.ack_all()
            await _until(lambda: client.session.live is None)
            assert client.commands == ["click 320 200"]
            assert any("原任务已完成" in ans for ans in client.answers)
            assert agent.stats["turns"] == 1
        finally:
            gate_release.set()
            await agent.close()

    asyncio.run(run())


def test_idle_flush_cancelled_by_user_nack_during_verification_retires_cleanly(monkeypatch):
    import threading

    import pytest

    pytest.importorskip("numpy")
    from freefall.audio.speaker_embedding import MODEL_SHA256, SpeakerEncoder
    from freefall.audio.speaker_profile import MacSpeakerProfileStore, MemoryProfileBackend
    from freefall.live.speaker_lock import SpeakerExecutionLock
    from test_mac_speaker_lock import OWNER
    from test_stardive_ws_window import _Peer, _Turn

    async def run():
        started = threading.Event()
        release = threading.Event()

        def slow_extract(_samples):
            started.set()
            release.wait(timeout=3.0)
            return OWNER

        store = MacSpeakerProfileStore(MemoryProfileBackend())
        store.save_enrollment(OWNER, model_sha256=MODEL_SHA256, enabled=True)
        profile = store.load(expected_model_sha256=MODEL_SHA256)
        lock = SpeakerExecutionLock("s-nack", profile, encoder=SpeakerEncoder(extractor=slow_extract))
        peer = _Peer([_Turn("done 不应执行")])
        agent, client, dial, now = _make_duplex_live(monkeypatch, [peer], lock=lock)
        await agent.start()
        client.frame(1)
        try:
            chunk = _pcm24k_tone(20, amp=4000)
            for idx in range(20):
                now[0] += 0.02
                await client.session.receive(HEADER.pack(2, now[0], idx + 1) + chunk)
            await client.session.receive(json.dumps({"type": "live.stop", "data": {"keep_task": True}}))
            await _until(lambda: started.is_set())

            # User hits Left Shift + X (stop task) while verification is still running.
            await client.session.receive(json.dumps({"type": "computer.input.nack", "data": {"scope": "user-input"}}))
            release.set()
            await _until(lambda: client.session.live is None)

            assert not dial.called
            assert client.states[-1]["on"] is False
            assert client.states[-1]["audio_on"] is False
            assert client.states[-1]["task_active"] is False
        finally:
            release.set()
            await agent.close()

    asyncio.run(run())


def test_idle_manual_keep_task_pause_while_finishing_is_in_flight_completes_task(monkeypatch):
    import threading

    import pytest

    pytest.importorskip("numpy")
    from freefall.audio.speaker_embedding import MODEL_SHA256, SpeakerEncoder
    from freefall.audio.speaker_profile import MacSpeakerProfileStore, MemoryProfileBackend
    from freefall.live.speaker_lock import SpeakerExecutionLock
    from test_mac_speaker_lock import OWNER
    from test_stardive_ws_window import _Peer, _Turn

    async def run():
        started = threading.Event()
        release = threading.Event()

        def slow_owner_extract(_samples):
            started.set()
            release.wait(timeout=3.0)
            return OWNER

        store = MacSpeakerProfileStore(MemoryProfileBackend())
        store.save_enrollment(OWNER, model_sha256=MODEL_SHA256, enabled=True)
        profile = store.load(expected_model_sha256=MODEL_SHA256)
        lock = SpeakerExecutionLock("s-finishing", profile, encoder=SpeakerEncoder(extractor=slow_owner_extract))
        peer = _Peer([_Turn("click 500 500"), _Turn("done 收尾中关麦仍执行完成")])
        agent, client, dial, now = _make_duplex_live(monkeypatch, [peer], lock=lock)
        await agent.start()
        client.frame(1)
        try:
            chunk = _pcm24k_tone(20, amp=4000)
            silence = bytes(960)
            for idx in range(20):
                now[0] += 0.02
                await client.session.receive(HEADER.pack(2, now[0], idx + 1) + chunk)
            # Trigger normal EOU close so duplex moves utterance into `finishing` and starts final speaker verify.
            for idx in range(35):
                now[0] += 0.02
                await client.session.receive(HEADER.pack(2, now[0], idx + 30) + silence)
            await _until(lambda: started.is_set() and agent.duplex is not None and agent.duplex.finishing is not None)
            assert agent.duplex.gate.state == "closed"

            # User clicks Pause Listening right while `finishing` is verifying.
            await client.session.receive(json.dumps({"type": "live.stop", "data": {"keep_task": True}}))
            assert client.states[0]["on"] is False and client.states[0]["task_active"] is True

            release.set()
            await _until(lambda: client.session.live is None and len(client.states) >= 2)
            assert dial.call_count == 1
            assert client.commands == ["click 320 200"]
            assert any("收尾中关麦仍执行完成" in ans for ans in client.answers)
            assert client.states[-1]["task_active"] is False
        finally:
            release.set()
            await agent.close()

    asyncio.run(run())


def test_idle_manual_keep_task_pause_absorbs_filler_and_retires_cleanly(monkeypatch):
    import pytest

    pytest.importorskip("numpy")
    from test_stardive_ws_window import _Peer, _Turn

    async def run():
        peer = _Peer([_Turn("done 不应执行")])
        agent, client, dial, now = _make_duplex_live(monkeypatch, [peer])

        class _FillerRecognizer:
            async def transcribe(self, _pcm: bytes, _rate: int) -> str:
                return "嗯"

        assert agent.duplex is not None
        agent.duplex.recognizer = _FillerRecognizer()
        await agent.start()
        client.frame(1)
        try:
            chunk = _pcm24k_tone(20, amp=4000)
            silence = bytes(960)
            # Speak briefly, pause >=200ms so local probe runs and identifies filler, then click mute before 600ms EOU.
            for idx in range(10):
                now[0] += 0.02
                await client.session.receive(HEADER.pack(2, now[0], idx + 1) + chunk)
            for idx in range(12):
                now[0] += 0.02
                await client.session.receive(HEADER.pack(2, now[0], idx + 20) + silence)
            assert agent.duplex.gate.state == "open"

            await client.session.receive(json.dumps({"type": "live.stop", "data": {"keep_task": True}}))
            await _until(lambda: client.session.live is None)

            assert agent.stats["turns"] == 0
            assert client.commands == []
            assert not any(e.get("type") == "response.create" for e in peer.sent)
            assert client.states[-1]["on"] is False
            assert client.states[-1]["audio_on"] is False
            assert client.states[-1]["task_active"] is False
        finally:
            await agent.close()

    asyncio.run(run())


def test_idle_manual_keep_task_pause_flushes_non_duplex_vad_utterance():
    async def run():
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        cfg = Config(stt="none", live_silence_ms=650)
        session = Session(cfg, ws)
        holder[0] = session
        session.mode = "drive"
        session.modes.add("drive")
        session.consent = True

        step_gate = asyncio.Event()
        step_gate.set()
        step1_started = asyncio.Event()
        adapter = _SlowMultiStepAdapter(
            ["click 500 500\n", "done 闭麦前语音已执行\n"],
            step_gate=step_gate,
            step1_started=step1_started,
        )
        agent = QwenDirectLiveAgent(
            session,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=4,
            db_path=":memory:",
        )
        session.live = agent
        await agent.start()
        try:
            session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
            speech = _pcm24k_tone(240)
            for i in range(0, len(speech), 960):
                session.media(HEADER.pack(2, 0.2 + i / 48000.0, i // 960 + 1) + speech[i : i + 960])
            assert agent.vad.is_speaking is True

            await session.receive(json.dumps({"type": "live.stop", "data": {"keep_task": True}}))
            await _until(lambda: session.live is None)

            assert adapter.calls >= 1
            live_states = [m["data"] for m in ws.messages if m.get("type") == "live.state"]
            assert any(s.get("on") is False and s.get("task_active") is True for s in live_states)
            assert live_states[-1].get("on") is False and live_states[-1].get("task_active") is False
            assert any(
                m.get("type") == "live.transcript"
                and (m.get("data") or {}).get("role") == "agent"
                and "闭麦前语音已执行" in str((m.get("data") or {}).get("text", ""))
                for m in ws.messages
            )
        finally:
            await agent.close()

    asyncio.run(run())
