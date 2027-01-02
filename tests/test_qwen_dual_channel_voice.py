"""Offline tests for dual-channel async Qwen voice replies."""

from __future__ import annotations

import asyncio
import base64
import json
from io import BytesIO
from typing import Any

from PIL import Image

from freefall import raixis_auth
from freefall.agent_trace import format_agent_trace
from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.live.qwen_voice_channel import QwenVoiceChannel
from freefall.server.session import HEADER, Session
from freefall.stardive.adapters.qwen_realtime import QwenRealtimeAdapter
from freefall.stardive.adapters.base import TurnTelemetry


def _jpeg(w: int = 1152, h: int = 640, color: tuple[int, int, int] = (210, 225, 240)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


class _FakeClientWS:
    def __init__(self, holder: list[Session | None] | None = None, *, cmd_delay_s: float = 0.0) -> None:
        self.events: list[dict[str, Any]] = []
        self.media: list[tuple[int, bytes]] = []
        self._holder = holder
        self._cmd_delay_s = cmd_delay_s

    async def send(self, raw) -> None:
        if isinstance(raw, (bytes, bytearray)):
            self.media.append((raw[0], bytes(raw[13:])))
            return
        msg = json.loads(raw)
        self.events.append(msg)
        if msg.get("type") == "computer.commands" and self._holder and self._holder[0] is not None:
            s = self._holder[0]

            async def _resolve_later(items: list[dict[str, Any]]) -> None:
                if self._cmd_delay_s > 0:
                    await asyncio.sleep(self._cmd_delay_s)
                for item in items:
                    s.resolve(item["cmd_id"], {"ok": True, "at": 10.1, "observed": {"via": "workspace"}})
                    seq = max(s.ring.seq, s.roi_ring.seq) + 1
                    s.media(HEADER.pack(1, float(seq), seq) + _jpeg(color=(30, 190, 90)))

            asyncio.create_task(_resolve_later(list((msg.get("data") or {}).get("cmds") or [])))


class _ScriptedExecAdapter:
    """Pure-text execution channel stub (never emits audio)."""

    arch = "realtime_ws"
    model = "qwen3.8-omni-flash-realtime"

    def __init__(self, replies: list[str], *, step_delay_s: float = 0.0) -> None:
        self._replies = list(replies)
        self._step_delay_s = step_delay_s
        self.last_telemetry = TurnTelemetry(model=self.model, arch=self.arch, audio_mode="text")
        self.calls: list[dict[str, Any]] = []
        self._ws = None
        self.speak = False

    async def open(self, system_prompt: str) -> None:
        return None

    async def close(self, *, abort: bool = False) -> None:
        return None

    async def retire_socket(self, *, abort: bool = False, preserve_goal: bool = True) -> None:
        return None

    async def stream_turn(
        self,
        *,
        context,
        frame,
        user_text,
        audio_pcm=None,
        audio_wav=None,
        cancel_event=None,
        **kwargs,
    ):
        self.calls.append({"user_text": user_text, "kwargs": dict(kwargs)})
        if self._step_delay_s > 0:
            await asyncio.sleep(self._step_delay_s)
        text = self._replies.pop(0) if self._replies else "done 已完成\n"
        tel = TurnTelemetry(
            model=self.model,
            arch=self.arch,
            audio_mode="text",
            ttft_ms=120.0,
            input_tokens=3600,
            output_tokens=10,
            image_tokens=594,
            raw_text=text,
        )
        self.last_telemetry = tel
        yield text

    def remember(self, rec: Any) -> None:
        return None


class _FakeVoiceSocket:
    """Deterministic fake Qwen Realtime voice-only socket."""

    def __init__(
        self,
        *,
        first_audio_delay_s: float = 0.01,
        chunk_delay_s: float = 0.01,
        chunks_per_turn: int = 2,
    ) -> None:
        self.first_audio_delay_s = first_audio_delay_s
        self.chunk_delay_s = chunk_delay_s
        self.chunks_per_turn = chunks_per_turn
        self.sent: list[dict[str, Any]] = []
        self.user_prompts: list[str] = []
        self.deleted_items: list[str] = []
        self.cancel_requests: int = 0
        self._incoming: asyncio.Queue[str] = asyncio.Queue()
        self._turn_seq = 0
        self._responder: asyncio.Task[None] | None = None
        self.closed = False
        self._incoming.put_nowait(json.dumps({"type": "session.created"}))

    async def send(self, raw: str | bytes) -> None:
        ev = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        self.sent.append(ev)
        et = ev.get("type")
        if et == "session.update":
            self._incoming.put_nowait(json.dumps({"type": "session.updated"}))
        elif et == "conversation.item.create":
            item = ev.get("item") or {}
            text = ""
            for part in item.get("content") or []:
                if isinstance(part, dict) and part.get("type") == "input_text":
                    text += str(part.get("text") or "")
            self.user_prompts.append(text)
            self._turn_seq += 1
            self._incoming.put_nowait(
                json.dumps({"type": "conversation.item.created", "item": {"id": f"u_{self._turn_seq}"}})
            )
        elif et == "conversation.item.delete":
            iid = str(ev.get("item_id") or "")
            if iid:
                self.deleted_items.append(iid)
        elif et == "response.cancel":
            self.cancel_requests += 1
            if self._responder is not None and not self._responder.done():
                self._responder.cancel()
            self._incoming.put_nowait(
                json.dumps(
                    {
                        "type": "response.done",
                        "response": {
                            "status": "cancelled",
                            "output": [],
                            "usage": {
                                "input_tokens": 760,
                                "output_tokens": 0,
                                "output_tokens_details": {"text_tokens": 0, "audio_tokens": 0},
                            },
                        },
                    }
                )
            )
        elif et == "response.create":
            prompt = self.user_prompts[-1] if self.user_prompts else ""
            seq = self._turn_seq
            self._responder = asyncio.create_task(self._emit_response(seq, prompt))

    async def _emit_response(self, seq: int, prompt: str) -> None:
        try:
            if self.first_audio_delay_s > 0:
                await asyncio.sleep(self.first_audio_delay_s)
            out_id = f"a_{seq}"
            self._incoming.put_nowait(json.dumps({"type": "response.output_item.added", "item": {"id": out_id}}))
            if "[开始执行]" in prompt:
                spoken = "好的，这就为您打开。"
            elif "[中途问题]" in prompt:
                spoken = "没找到按钮，请确认一下。"
            else:
                spoken = "已经为您完成了。"
            pcm = b"\x01\x02" * 2400  # 100 ms @ 24 kHz mono PCM16
            b64 = base64.b64encode(pcm).decode("ascii")
            for idx in range(self.chunks_per_turn):
                if idx > 0 and self.chunk_delay_s > 0:
                    await asyncio.sleep(self.chunk_delay_s)
                self._incoming.put_nowait(json.dumps({"type": "response.audio.delta", "delta": b64}))
            self._incoming.put_nowait(json.dumps({"type": "response.audio_transcript.delta", "delta": spoken}))
            self._incoming.put_nowait(
                json.dumps(
                    {
                        "type": "response.done",
                        "response": {
                            "status": "completed",
                            "output": [{"id": out_id}],
                            "usage": {
                                "input_tokens": 760,
                                "output_tokens": 42,
                                "input_tokens_details": {"text_tokens": 760, "cached_tokens": 0},
                                "output_tokens_details": {"text_tokens": 10, "audio_tokens": 32},
                            },
                        },
                    }
                )
            )
        except asyncio.CancelledError:
            return

    async def recv(self) -> str:
        return await self._incoming.get()

    async def close(self) -> None:
        self.closed = True
        if self._responder is not None and not self._responder.done():
            self._responder.cancel()


def _make_session(
    holder: list[Session | None], monkeypatch, *, cmd_delay_s: float = 0.0
) -> tuple[Session, _FakeClientWS]:
    import brain_host

    brain_host.as_brain_host(monkeypatch, "windows")
    ws = _FakeClientWS(holder, cmd_delay_s=cmd_delay_s)
    s = holder[0] = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
    s.owner = True
    s.owner_proof = "test-proof"
    s.local = False
    s.consent = True
    s.mode = "drive"
    s.modes.add("drive")
    s.platform = "windows"
    s.capabilities.update({"seed.direct", "input.open_app"})
    s.media(HEADER.pack(1, 1.0, 1) + _jpeg())
    return s, ws


def test_voice_switch_toggles_dual_voice_channel_while_execution_stays_pure_text(monkeypatch):
    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)
    monkeypatch.setattr(Config, "api_key", lambda self, vendor: "test-key" if vendor == "dashscope" else "")
    holder: list[Session | None] = [None]
    s, _ = _make_session(holder, monkeypatch)

    on_agent = QwenDirectLiveAgent(s, speak=True, native_audio_out=True)
    assert on_agent.speak is True
    assert isinstance(on_agent.adapter, QwenRealtimeAdapter)
    assert on_agent._voice_channel is not None

    off_agent = QwenDirectLiveAgent(s, speak=False, native_audio_out=True)
    assert off_agent.speak is False
    assert off_agent._voice_channel is None
    assert isinstance(off_agent.adapter, QwenRealtimeAdapter)


def test_dual_channel_async_ack_and_verified_completion_and_pruning(monkeypatch):
    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)

    async def run():
        holder: list[Session | None] = [None]
        s, ws = _make_session(holder, monkeypatch, cmd_delay_s=0.06)
        fake_voice_ws = _FakeVoiceSocket(first_audio_delay_s=0.01, chunk_delay_s=0.01, chunks_per_turn=2)
        voice_channel = QwenVoiceChannel(
            ws_factory=lambda: asyncio.sleep(0, result=fake_voice_ws),
        )
        exec_adapter = _ScriptedExecAdapter(
            [
                "click 200 200\n",
                "click 500 500\n",
                "done 已经为您打开网页了。\n",
            ],
            step_delay_s=0.03,
        )
        agent = s.live = QwenDirectLiveAgent(
            s,
            adapter=exec_adapter,
            speak=True,
            native_audio_out=True,
            voice_channel=voice_channel,
            stream_dsl_deltas=False,
        )
        await agent.start()
        try:
            await agent._run_utterance(bytes(640), local_transcript="帮我打开网页")
            await voice_channel.wait_idle(timeout=3.0)

            # Top-right text card preserved AND voice audio streamed!
            transcripts = [
                m for m in ws.events if m.get("type") == "live.transcript" and m["data"].get("role") == "agent"
            ]
            assert any("已经为您打开网页了" in m["data"]["text"] for m in transcripts)
            voice_media = [payload for kind, payload in ws.media if kind == 3]
            assert len(voice_media) >= 4  # 2 chunks for ack + 2 chunks for verified completion

            # Exactly 1 opening ack + 1 verified completion (intermediate click stayed silent!)
            assert voice_channel.stats.acks_triggered == 1
            assert voice_channel.stats.completions_spoken == 1
            assert voice_channel.stats.calls == 2
            assert voice_channel.stats.input_tokens == 1520
            assert voice_channel.stats.output_tokens == 84
            assert voice_channel.stats.audio_output_tokens == 64
            assert len(voice_channel.stats.first_audio_ms_list) == 2

            # Session configured with audio output, NO tools, NO images!
            updates = [m for m in fake_voice_ws.sent if m.get("type") == "session.update"]
            assert len(updates) == 1
            assert updates[0]["session"]["modalities"] == ["text", "audio"]
            assert "tools" not in updates[0]["session"]
            assert not any(m.get("type") == "input_image_buffer.append" for m in fake_voice_ws.sent)

            # Prior items pruned before the second voice call so token usage stays flat!
            assert "u_1" in fake_voice_ws.deleted_items
            assert "a_1" in fake_voice_ws.deleted_items
            # Second prompt knows opening ack was already spoken!
            assert any("刚才已说过开场白" in p for p in fake_voice_ws.user_prompts)
        finally:
            await agent.close()
        assert fake_voice_ws.closed is True

    asyncio.run(run())


def test_dual_channel_fast_task_cancels_unstarted_ack_before_audio():
    async def run():
        fake_ws = _FakeVoiceSocket(first_audio_delay_s=0.35, chunk_delay_s=0.01, chunks_per_turn=2)
        emitted: list[bytes] = []
        spoken_texts: list[str] = []

        async def _emit(pcm: bytes) -> None:
            emitted.append(pcm)

        vc = QwenVoiceChannel(
            ws_factory=lambda: asyncio.sleep(0, result=fake_ws),
            on_audio_delta=_emit,
            on_spoken_text=spoken_texts.append,
        )
        await vc.prewarm()
        vc.begin_turn(1, goal_hint="帮我打开网页")
        vc.notify_action_started(1, goal_hint="帮我打开网页", verb="open", target="浏览器")
        # Task finishes in 20 ms — well before ack's 350 ms first audio!
        await asyncio.sleep(0.02)
        vc.speak_reply(1, "已经为您打开网页了。", kind="done", is_action_task=True)
        await vc.wait_idle(timeout=3.0)
        await vc.close()

        assert vc.stats.acks_triggered == 1
        assert vc.stats.acks_cancelled_before_audio == 1
        assert vc.stats.completions_spoken == 1
        assert fake_ws.cancel_requests >= 1
        # Only the completion audio played — zero ack audio!
        assert len(emitted) == 2
        assert spoken_texts == ["已经为您完成了。"]

    asyncio.run(run())


def test_dual_channel_fast_task_waits_smoothly_when_ack_already_started_audio():
    async def run():
        fake_ws = _FakeVoiceSocket(first_audio_delay_s=0.01, chunk_delay_s=0.08, chunks_per_turn=2)
        spoken_texts: list[str] = []

        vc = QwenVoiceChannel(
            ws_factory=lambda: asyncio.sleep(0, result=fake_ws),
            on_spoken_text=spoken_texts.append,
        )
        await vc.prewarm()
        vc.begin_turn(1, goal_hint="帮我打开网页")
        vc.notify_action_started(1, goal_hint="帮我打开网页", verb="open", target="浏览器")
        # Wait until first ack audio chunk has arrived, while second chunk is still streaming.
        await asyncio.sleep(0.03)
        vc.speak_reply(1, "已经为您打开网页了。", kind="done", is_action_task=True)
        await vc.wait_idle(timeout=3.0)
        await vc.close()

        assert vc.stats.acks_cancelled_before_audio == 0
        assert vc.stats.completions_spoken == 1
        assert fake_ws.cancel_requests == 0
        assert spoken_texts == ["好的，这就为您打开。", "已经为您完成了。"]

    asyncio.run(run())


def test_dual_channel_pure_qa_and_mid_task_issue_and_barge_in_and_text_isolation(monkeypatch):
    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)

    async def run():
        holder: list[Session | None] = [None]
        s, ws = _make_session(holder, monkeypatch)
        fake_voice_ws = _FakeVoiceSocket(first_audio_delay_s=0.01, chunk_delay_s=0.01, chunks_per_turn=2)
        vc = QwenVoiceChannel(ws_factory=lambda: asyncio.sleep(0, result=fake_voice_ws))
        exec_adapter = _ScriptedExecAdapter(
            [
                "done 今天是星期四。\n",
                "ask 要打开哪一个浏览器？ | Edge | Chrome\n",
                "done 文本回复不触发语音。\n",
            ]
        )
        agent = s.live = QwenDirectLiveAgent(
            s,
            adapter=exec_adapter,
            speak=True,
            native_audio_out=True,
            voice_channel=vc,
            stream_dsl_deltas=False,
        )
        await agent.start()
        try:
            # 1) Pure Q&A -> no ack, direct qa speech
            await agent._run_utterance(bytes(640), local_transcript="今天星期几")
            await vc.wait_idle(timeout=3.0)
            assert vc.stats.acks_triggered == 0
            assert vc.stats.qa_spoken == 1

            # 2) Mid-task question -> speaks issue/question
            await agent._run_utterance(bytes(640), local_transcript="帮我打开浏览器")
            await vc.wait_idle(timeout=3.0)
            assert vc.stats.issues_spoken == 1

            # 3) Typed text input -> NEVER calls voice channel
            calls_before = vc.stats.calls
            await agent._run_utterance(None, user_note="纯文字提问", text_input=True)
            await vc.wait_idle(timeout=1.0)
            assert vc.stats.calls == calls_before

            # 4) Barge-in cancels in-flight voice cleanly
            fake_voice_ws.first_audio_delay_s = 0.5
            vc.begin_turn(99, goal_hint="帮我打开设置")
            vc.notify_action_started(99, goal_hint="帮我打开设置", verb="open", target="设置")
            await asyncio.sleep(0.02)
            vc.interrupt(reason="barge_in")
            await vc.wait_idle(timeout=1.0)
            assert vc.stats.barge_cancels >= 1
            assert fake_voice_ws.cancel_requests >= 1
        finally:
            await agent.close()

    asyncio.run(run())


def test_dual_channel_privacy_redacts_typed_text_and_trace_allowlist():
    async def run():
        fake_ws = _FakeVoiceSocket(first_audio_delay_s=0.01, chunk_delay_s=0.01, chunks_per_turn=1)
        vc = QwenVoiceChannel(ws_factory=lambda: asyncio.sleep(0, result=fake_ws))
        await vc.prewarm()
        vc.begin_turn(1, goal_hint="输入密码 sk-secret123456", sensitive=True)
        vc.notify_action_started(
            1,
            goal_hint="输入密码 sk-secret123456",
            verb="type",
            target="sk-secret123456",
            sensitive=True,
        )
        await vc.wait_idle(timeout=2.0)
        await vc.close()
        assert fake_ws.user_prompts
        assert "sk-secret123456" not in fake_ws.user_prompts[0]
        assert "密码" not in fake_ws.user_prompts[0]

    asyncio.run(run())

    for src in ("dual_ack", "dual_issue", "dual_done", "dual_qa"):
        line = format_agent_trace(
            agent="stardive",
            sid="a1b2c3d4",
            turn=1,
            ev="voice_out",
            voice_src=src,
            voice_frames=9,
            voice_ms=2640,
            voice_overlap_ms=0,
            spoken_chars=12,
            in_tok=760,
            out_tok=42,
            ttft_ms=610,
            dur_ms=860,
        )
        assert f"voice_src={src}" in line
        assert "in_tok=760" in line
        assert "out_tok=42" in line


def test_dual_channel_carries_odd_pcm_byte_across_audio_deltas():
    class _OddChunkVoiceSocket(_FakeVoiceSocket):
        async def _emit_response(self, seq: int, prompt: str) -> None:
            out_id = f"a_{seq}"
            self._incoming.put_nowait(json.dumps({"type": "response.output_item.added", "item": {"id": out_id}}))
            # Split 6 bytes (3 PCM16 samples) across two odd-length deltas (3 + 3 bytes).
            for chunk in (b"\x10\x20\x30", b"\x40\x50\x60"):
                self._incoming.put_nowait(
                    json.dumps(
                        {
                            "type": "response.audio.delta",
                            "delta": base64.b64encode(chunk).decode("ascii"),
                        }
                    )
                )
            self._incoming.put_nowait(
                json.dumps(
                    {
                        "type": "response.done",
                        "response": {
                            "status": "completed",
                            "output": [{"id": out_id}],
                            "usage": {
                                "input_tokens": 760,
                                "output_tokens": 12,
                                "input_tokens_details": {"text_tokens": 760, "cached_tokens": 0},
                                "output_tokens_details": {"text_tokens": 2, "audio_tokens": 10},
                            },
                        },
                    }
                )
            )

    async def run():
        fake_ws = _OddChunkVoiceSocket()
        emitted: list[bytes] = []

        async def _emit(pcm: bytes) -> None:
            emitted.append(pcm)

        vc = QwenVoiceChannel(ws_factory=lambda: asyncio.sleep(0, result=fake_ws), on_audio_delta=_emit)
        await vc.prewarm()
        vc.begin_turn(1, goal_hint="测试")
        vc.speak_reply(1, "测试内容", kind="qa", is_action_task=False)
        await vc.wait_idle(timeout=3.0)
        await vc.close()

        assert emitted, "expected aligned PCM chunks"
        assert all(len(c) % 2 == 0 for c in emitted), f"odd-length PCM chunk emitted: {[len(c) for c in emitted]}"
        assert b"".join(emitted) == b"\x10\x20\x30\x40\x50\x60"

    asyncio.run(run())


def test_dual_channel_takeover_cancels_voice_channel_and_blocks_late_audio(monkeypatch):
    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)

    async def run():
        holder: list[Session | None] = [None]
        s, ws = _make_session(holder, monkeypatch)
        fake_voice_ws = _FakeVoiceSocket(first_audio_delay_s=0.01, chunk_delay_s=0.08, chunks_per_turn=4)
        vc = QwenVoiceChannel(ws_factory=lambda: asyncio.sleep(0, result=fake_voice_ws))
        exec_adapter = _ScriptedExecAdapter(["done 这是一段正在播报的回复。\n"])
        agent = s.live = QwenDirectLiveAgent(
            s,
            adapter=exec_adapter,
            speak=True,
            native_audio_out=True,
            voice_channel=vc,
            stream_dsl_deltas=False,
        )
        await agent.start()
        try:
            await agent._run_utterance(bytes(640), local_transcript="帮我介绍一下")
            # Wait until first audio frame arrives while remaining chunks are still streaming.
            for _ in range(40):
                if any(kind == 3 for kind, _ in ws.media):
                    break
                await asyncio.sleep(0.01)
            before_count = sum(1 for kind, _ in ws.media if kind == 3)
            assert before_count >= 1
            # Agent-active signal was emitted so client clears any prior takeover gate.
            assert any(
                e.get("type") == "live.activity"
                and (e.get("data") or {}).get("who") == "agent"
                and (e.get("data") or {}).get("active") is True
                for e in ws.events
            )

            await agent.takeover("input")
            await asyncio.sleep(0.02)
            assert agent._cancel_event.is_set()
            assert fake_voice_ws.cancel_requests >= 1
            after_takeover = sum(1 for kind, _ in ws.media if kind == 3)

            # Even if a late audio frame races cancel, it must NOT enter client media.
            await agent._on_dual_voice_audio_delta(b"\x01\x02" * 80)
            await asyncio.sleep(0.12)
            final_count = sum(1 for kind, _ in ws.media if kind == 3)
            assert final_count == after_takeover
        finally:
            await agent.close()

    asyncio.run(run())


def test_dual_channel_interrupt_rebuilds_socket_and_prevents_stale_crosstalk_and_cancel_race():
    class _StaleLeakingVoiceSocket(_FakeVoiceSocket):
        def __init__(self, tag: str, **kw: Any) -> None:
            super().__init__(**kw)
            self.tag = tag

        async def _emit_response(self, seq: int, prompt: str) -> None:
            try:
                if self.first_audio_delay_s > 0:
                    await asyncio.sleep(self.first_audio_delay_s)
                out_id = f"{self.tag}_a_{seq}"
                resp_id = f"{self.tag}_r_{seq}"
                self._incoming.put_nowait(json.dumps({"type": "response.created", "response": {"id": resp_id}}))
                self._incoming.put_nowait(json.dumps({"type": "response.output_item.added", "item": {"id": out_id}}))
                pcm = (b"\x11\x11" if self.tag == "old" else b"\x22\x22") * 480
                b64 = base64.b64encode(pcm).decode("ascii")
                self._incoming.put_nowait(
                    json.dumps({"type": "response.audio.delta", "response_id": resp_id, "delta": b64})
                )
                spoken = "旧语音残余" if self.tag == "old" else "已停止"
                self._incoming.put_nowait(
                    json.dumps({"type": "response.audio_transcript.delta", "response_id": resp_id, "delta": spoken})
                )
                self._incoming.put_nowait(
                    json.dumps(
                        {
                            "type": "response.done",
                            "response": {
                                "id": resp_id,
                                "status": "completed",
                                "output": [{"id": out_id}],
                                "usage": {
                                    "input_tokens": 760,
                                    "output_tokens": 20,
                                    "output_tokens_details": {"text_tokens": 5, "audio_tokens": 15},
                                },
                            },
                        }
                    )
                )
            except asyncio.CancelledError:
                return

    async def run():
        sockets: list[_StaleLeakingVoiceSocket] = []

        async def _dial():
            tag = "old" if not sockets else f"new_{len(sockets)}"
            sock = _StaleLeakingVoiceSocket(
                tag,
                first_audio_delay_s=0.15 if tag == "old" else 0.01,
                chunk_delay_s=0.01,
                chunks_per_turn=1,
            )
            sockets.append(sock)
            return sock

        emitted: list[bytes] = []
        spoken_texts: list[str] = []

        async def _emit(pcm: bytes) -> None:
            emitted.append(pcm)

        vc = QwenVoiceChannel(ws_factory=_dial, on_audio_delta=_emit, on_spoken_text=spoken_texts.append)
        await vc.prewarm()
        assert len(sockets) == 1
        old_ws = sockets[0]

        vc.begin_turn(1, goal_hint="帮我打开浏览器")
        vc.notify_action_started(1, goal_hint="帮我打开浏览器", verb="open", target="浏览器")
        await asyncio.sleep(0.02)
        # Pre-seed stale audio/done in old_ws receive buffer to simulate in-flight crosstalk.
        old_ws._incoming.put_nowait(
            json.dumps(
                {
                    "type": "response.audio.delta",
                    "response_id": "stale_r",
                    "delta": base64.b64encode(b"\x99\x99" * 480).decode("ascii"),
                }
            )
        )
        # Interrupt mid-flight and immediately speak a follow-up utterance on the same tick.
        vc.interrupt(reason="barge_in")
        assert vc._ack_triggered is False
        assert vc._ack_audio_started is False
        vc.speak_reply(2, "已停止", kind="done", is_action_task=False)
        await vc.wait_idle(timeout=3.0)
        await vc.close()

        assert old_ws.closed is True, "interrupt must close old WS instead of reusing a dirty socket"
        assert len(sockets) == 2, f"expected fresh WS after interrupt, got {len(sockets)}"
        new_ws = sockets[1]
        assert new_ws.cancel_requests == 0, "stale response.cancel must never hit the rebuilt WS"
        assert vc.stats.errors == 0
        assert spoken_texts == ["已停止"], f"stale crosstalk leaked: {spoken_texts}"
        assert emitted and all(chunk == b"\x22\x22" * 480 for chunk in emitted)

    asyncio.run(run())


def test_dual_channel_ignores_response_cancel_not_active_and_mismatched_response_id():
    class _CancelRaceSocket(_FakeVoiceSocket):
        async def send(self, raw: str | bytes) -> None:
            ev = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
            if ev.get("type") == "response.cancel":
                self.sent.append(ev)
                self.cancel_requests += 1
                if self._responder is not None and not self._responder.done():
                    self._responder.cancel()
                # Simulate Qwen returning response_cancel_not_active instead of response.done(cancelled).
                self._incoming.put_nowait(
                    json.dumps(
                        {
                            "type": "error",
                            "error": {"code": "response_cancel_not_active", "message": "No active response"},
                        }
                    )
                )
                return
            await super().send(raw)

        async def _emit_response(self, seq: int, prompt: str) -> None:
            try:
                if self.first_audio_delay_s > 0:
                    await asyncio.sleep(self.first_audio_delay_s)
                resp_id = f"resp_{seq}"
                out_id = f"a_{seq}"
                self._incoming.put_nowait(json.dumps({"type": "response.created", "response": {"id": resp_id}}))
                # Inject a mismatched stale response_id delta right before real audio!
                self._incoming.put_nowait(
                    json.dumps(
                        {
                            "type": "response.audio.delta",
                            "response_id": "resp_stale_0",
                            "delta": base64.b64encode(b"\x77\x77" * 480).decode("ascii"),
                        }
                    )
                )
                self._incoming.put_nowait(json.dumps({"type": "response.output_item.added", "item": {"id": out_id}}))
                self._incoming.put_nowait(
                    json.dumps(
                        {
                            "type": "response.audio.delta",
                            "response_id": resp_id,
                            "delta": base64.b64encode(b"\x33\x33" * 480).decode("ascii"),
                        }
                    )
                )
                self._incoming.put_nowait(
                    json.dumps(
                        {
                            "type": "response.audio_transcript.delta",
                            "response_id": resp_id,
                            "delta": "已完成。",
                        }
                    )
                )
                self._incoming.put_nowait(
                    json.dumps(
                        {
                            "type": "response.done",
                            "response": {
                                "id": resp_id,
                                "status": "completed",
                                "output": [{"id": out_id}],
                                "usage": {
                                    "input_tokens": 760,
                                    "output_tokens": 18,
                                    "output_tokens_details": {"text_tokens": 4, "audio_tokens": 14},
                                },
                            },
                        }
                    )
                )
            except asyncio.CancelledError:
                return

    async def run():
        sock = _CancelRaceSocket(first_audio_delay_s=0.35, chunk_delay_s=0.01, chunks_per_turn=1)
        emitted: list[bytes] = []
        spoken: list[str] = []

        async def _emit(pcm: bytes) -> None:
            emitted.append(pcm)

        vc = QwenVoiceChannel(
            ws_factory=lambda: asyncio.sleep(0, result=sock),
            on_audio_delta=_emit,
            on_spoken_text=spoken.append,
        )
        await vc.prewarm()
        vc.begin_turn(1, goal_hint="打开设置")
        vc.notify_action_started(1, goal_hint="打开设置", verb="open", target="设置")
        await asyncio.sleep(0.02)
        sock.first_audio_delay_s = 0.01
        vc.speak_reply(1, "已为您打开设置。", kind="done", is_action_task=True)
        await vc.wait_idle(timeout=3.0)
        await vc.close()

        assert vc.stats.errors == 0
        assert vc.stats.acks_cancelled_before_audio == 1
        assert spoken == ["已完成。"]
        assert emitted == [b"\x33\x33" * 480]

    asyncio.run(run())


def test_dual_channel_no_premature_ack_when_blocked_by_readonly_or_confirm_gate(monkeypatch):
    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)

    class _ConfirmGateClientWS(_FakeClientWS):
        async def send(self, raw) -> None:
            if isinstance(raw, (bytes, bytearray)):
                self.media.append((raw[0], bytes(raw[13:])))
                return
            msg = json.loads(raw)
            self.events.append(msg)
            if msg.get("type") == "computer.commands" and self._holder and self._holder[0] is not None:
                s = self._holder[0]
                for item in (msg.get("data") or {}).get("cmds") or []:
                    s.resolve(
                        item["cmd_id"],
                        {
                            "ok": False,
                            "error": "local_ax_guard_confirm",
                            "observed": {
                                "via": "none",
                                "confirm_token": "tok_send_1",
                                "confirm_summary": "点击「发送」按钮",
                            },
                        },
                    )

    async def run():
        # 1) Readonly request: model attempts a mutating click, blocked by readonly gate -> ZERO opening ack.
        holder: list[Session | None] = [None]
        s1, _ = _make_session(holder, monkeypatch)
        vc1 = QwenVoiceChannel(ws_factory=lambda: asyncio.sleep(0, result=_FakeVoiceSocket()))
        exec1 = _ScriptedExecAdapter(["click 200 200\n", "done 屏幕上显示了设置页。\n"])
        agent1 = s1.live = QwenDirectLiveAgent(
            s1,
            adapter=exec1,
            speak=True,
            native_audio_out=True,
            voice_channel=vc1,
            stream_dsl_deltas=False,
        )
        await agent1.start()
        try:
            await agent1._run_utterance(bytes(640), local_transcript="帮我看看屏幕上有什么，不要点")
            await vc1.wait_idle(timeout=3.0)
            assert vc1.stats.acks_triggered == 0, "readonly-blocked action must never trigger opening ack"
            assert agent1._active_voice_turn_had_action is False
            assert vc1.stats.qa_spoken == 1
        finally:
            await agent1.close()

        # 2) Confirmation gate (local_ax_guard_confirm): blocked before execution -> ZERO opening ack.
        import brain_host

        brain_host.as_brain_host(monkeypatch, "windows")
        holder2: list[Session | None] = [None]
        ws2 = _ConfirmGateClientWS(holder2)
        s2 = holder2[0] = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws2)
        s2.owner = True
        s2.owner_proof = "test-proof"
        s2.local = False
        s2.consent = True
        s2.mode = "drive"
        s2.modes.add("drive")
        s2.platform = "windows"
        s2.capabilities.update({"seed.direct", "input.open_app", "input.local_confirm"})
        s2.media(HEADER.pack(1, 1.0, 1) + _jpeg())
        vc2 = QwenVoiceChannel(ws_factory=lambda: asyncio.sleep(0, result=_FakeVoiceSocket()))
        exec2 = _ScriptedExecAdapter(["click 300 300\n"])
        agent2 = s2.live = QwenDirectLiveAgent(
            s2,
            adapter=exec2,
            speak=True,
            native_audio_out=True,
            voice_channel=vc2,
            stream_dsl_deltas=False,
        )
        await agent2.start()
        try:
            await agent2._run_utterance(bytes(640), local_transcript="帮我点发送")
            await vc2.wait_idle(timeout=3.0)
            assert vc2.stats.acks_triggered == 0, "confirm-gated action must never trigger opening ack"
            assert agent2._active_voice_turn_had_action is False
        finally:
            await agent2.close()

        # 3) Fast allowed action: passes gate, triggers ack, but finishes before ack audio -> cancels ack cleanly.
        holder3: list[Session | None] = [None]
        s3, ws3 = _make_session(holder3, monkeypatch, cmd_delay_s=0.01)
        slow_ack_ws = _FakeVoiceSocket(first_audio_delay_s=0.35, chunk_delay_s=0.01, chunks_per_turn=1)
        vc3 = QwenVoiceChannel(ws_factory=lambda: asyncio.sleep(0, result=slow_ack_ws))
        exec3 = _ScriptedExecAdapter(["click 200 200\n", "done 已为您点开了。\n"], step_delay_s=0.01)
        agent3 = s3.live = QwenDirectLiveAgent(
            s3,
            adapter=exec3,
            speak=True,
            native_audio_out=True,
            voice_channel=vc3,
            stream_dsl_deltas=False,
            heartbeat_s=0.05,
        )
        await agent3.start()
        try:
            await agent3._run_utterance(bytes(640), local_transcript="帮我点开这个按钮")
            await vc3.wait_idle(timeout=3.0)
            assert vc3.stats.acks_triggered == 1
            assert vc3.stats.acks_cancelled_before_audio == 1
            assert vc3.stats.completions_spoken == 1
            # Agent-active live.activity carries monotonic epoch for client takeover fencing.
            agent_act = [
                e
                for e in ws3.events
                if e.get("type") == "live.activity"
                and (e.get("data") or {}).get("who") == "agent"
                and (e.get("data") or {}).get("active") is True
            ]
            assert agent_act and isinstance((agent_act[0].get("data") or {}).get("epoch"), int)
        finally:
            await agent3.close()

    asyncio.run(run())


def test_dual_channel_privacy_redacts_reply_prompts_and_open_targets():
    async def run():
        fake_ws = _FakeVoiceSocket(first_audio_delay_s=0.01, chunk_delay_s=0.01, chunks_per_turn=1)
        vc = QwenVoiceChannel(ws_factory=lambda: asyncio.sleep(0, result=fake_ws))
        await vc.prewarm()

        # 1) open target with URL query params or private filesystem path must never leak into ack prompt.
        vc.begin_turn(1, goal_hint="打开登录页面")
        vc.notify_action_started(
            1,
            goal_hint="打开登录页面",
            verb="open",
            target="https://mail.example.com/auth?token=abc123xyz&user=alice",
        )
        await vc.wait_idle(timeout=2.0)

        vc.begin_turn(2, goal_hint="打开文档")
        vc.notify_action_started(
            2,
            goal_hint="打开文档",
            verb="open",
            target=r"C:\Users\alice\private\passwords.docx",
        )
        await vc.wait_idle(timeout=2.0)

        # 2) Reply containing secret must be redacted even on a non-sensitive turn.
        vc.begin_turn(3, goal_hint="查看配置", sensitive=False)
        vc.speak_reply(3, "配置里的密钥是 sk-live-secret987654，已复制。", kind="done", is_action_task=True)
        await vc.wait_idle(timeout=2.0)

        # 3) Reply on a sensitive turn must be redacted even without an explicit secret prefix.
        vc.begin_turn(4, goal_hint="查询银行卡余额", sensitive=True)
        vc.speak_reply(4, "当前账户余额为 88421 元。", kind="qa", is_action_task=False)
        await vc.wait_idle(timeout=2.0)
        await vc.close()

        assert len(fake_ws.user_prompts) == 4
        joined = "\n".join(fake_ws.user_prompts)
        for leaked in ("abc123xyz", "alice", "passwords.docx", "sk-live-secret987654", "88421"):
            assert leaked not in joined, f"sensitive value {leaked!r} leaked into voice prompt: {joined}"

    asyncio.run(run())


def test_dual_channel_hosted_401_refreshes_token_and_long_stream_uses_idle_timeout(monkeypatch):
    from types import SimpleNamespace
    from websockets.exceptions import InvalidStatus
    from freefall.live import qwen_voice_channel as qvc_mod

    async def run():
        # 1) Hosted 401 triggers raixis_auth.refresh_saved_session and retries with refreshed token.
        monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)
        monkeypatch.setattr(raixis_auth, "api_base", lambda: "https://api.raixis.example")
        monkeypatch.setattr(raixis_auth, "client_headers", lambda: {"X-Client": "test"})
        monkeypatch.setattr(raixis_auth, "get_access_token", lambda **kw: "stale-tok-1")
        refresh_calls: list[str] = []

        def _fake_refresh(**kw):
            refresh_calls.append(str(kw.get("failed_access_token") or ""))
            return SimpleNamespace(access_token="fresh-tok-2")

        monkeypatch.setattr(raixis_auth, "refresh_saved_session", _fake_refresh)
        seen_auth_headers: list[str] = []
        ok_ws = _FakeVoiceSocket(first_audio_delay_s=0.01, chunk_delay_s=0.01, chunks_per_turn=1)

        async def _fake_hosted_connect(url, **kw):
            hdr = str((kw.get("additional_headers") or {}).get("Authorization") or "")
            seen_auth_headers.append(hdr)
            if len(seen_auth_headers) == 1:
                raise InvalidStatus(SimpleNamespace(status_code=401, reason_phrase="Unauthorized", headers={}))
            return ok_ws

        monkeypatch.setattr(qvc_mod, "hosted_connect", _fake_hosted_connect)
        vc = QwenVoiceChannel(hosted_session="sess-hosted-1")
        assert await vc.prewarm() is True
        assert refresh_calls == ["stale-tok-1"]
        assert seen_auth_headers == ["Bearer stale-tok-1", "Bearer fresh-tok-2"]
        await vc.close()

        # 2) Streaming reply exceeding idle_timeout_s in total wall-clock succeeds as long as chunks arrive on time.
        long_ws = _FakeVoiceSocket(first_audio_delay_s=0.05, chunk_delay_s=0.06, chunks_per_turn=5)
        vc_long = QwenVoiceChannel(
            ws_factory=lambda: asyncio.sleep(0, result=long_ws),
            idle_timeout_s=0.18,
            max_total_timeout_s=2.0,
        )
        await vc_long.prewarm()
        vc_long.begin_turn(1, goal_hint="长回答")
        vc_long.speak_reply(1, "这是一段持续流式返回的长回复。", kind="qa", is_action_task=False)
        await vc_long.wait_idle(timeout=3.0)
        await vc_long.close()
        assert vc_long.stats.errors == 0
        assert vc_long.stats.frames_total == 5

        # 3) A genuinely stalled stream still times out promptly at idle_timeout_s.
        stall_ws = _FakeVoiceSocket(first_audio_delay_s=0.5, chunk_delay_s=0.01, chunks_per_turn=1)
        vc_stall = QwenVoiceChannel(
            ws_factory=lambda: asyncio.sleep(0, result=stall_ws),
            idle_timeout_s=0.12,
            max_total_timeout_s=2.0,
        )
        await vc_stall.prewarm()
        vc_stall.begin_turn(1, goal_hint="卡死测试")
        vc_stall.speak_reply(1, "测试超时。", kind="qa", is_action_task=False)
        await vc_stall.wait_idle(timeout=2.0)
        await vc_stall.close()
        assert vc_stall.stats.errors == 1

    asyncio.run(run())


def test_dual_channel_busy_stop_speaks_stopped_and_swallows_on_immediate_barge_in(monkeypatch):
    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)

    async def run():
        # 1) Busy abort: `_interrupt_for_voice(stop=True)` sets `_cancel_event`, yet stop confirmation still speaks.
        holder: list[Session | None] = [None]
        s, ws = _make_session(holder, monkeypatch)
        sockets: list[_FakeVoiceSocket] = []

        async def _dial():
            sock = _FakeVoiceSocket(first_audio_delay_s=0.01, chunk_delay_s=0.01, chunks_per_turn=1)
            sockets.append(sock)
            return sock

        vc = QwenVoiceChannel(ws_factory=_dial)
        exec_adapter = _ScriptedExecAdapter(["done 已完成\n"])
        agent = s.live = QwenDirectLiveAgent(
            s,
            adapter=exec_adapter,
            speak=True,
            native_audio_out=True,
            voice_channel=vc,
            stream_dsl_deltas=False,
        )
        await agent.start()
        try:
            agent._interrupt_for_voice(stop=True)
            assert agent._cancel_event.is_set()
            await agent._emit_reply("已停止", text_input=False, kind="stop")
            await vc.wait_idle(timeout=3.0)
            voice_frames = [p for kind, p in ws.media if kind == 3]
            assert len(voice_frames) >= 1, "busy stop must still speak stop confirmation when user stays quiet"
            assert any("[停止确认]" in p for sock in sockets for p in sock.user_prompts)

            # 2) If user immediately barges in with a new task BEFORE "已停止" starts audio, swallow "已停止"!
            ws.media.clear()
            slow_sockets: list[_FakeVoiceSocket] = []

            async def _dial_slow():
                delay = 0.35 if not slow_sockets else 0.01
                sock = _FakeVoiceSocket(first_audio_delay_s=delay, chunk_delay_s=0.01, chunks_per_turn=1)
                slow_sockets.append(sock)
                return sock

            await vc.close()
            vc2 = QwenVoiceChannel(ws_factory=_dial_slow)
            vc2.on_audio_delta = agent._on_dual_voice_audio_delta
            vc2.on_spoken_text = agent._note_spoken_text
            vc2.on_trace = agent._emit_dual_voice_trace
            agent._voice_channel = vc2
            await vc2.prewarm()

            agent._interrupt_for_voice(stop=True)
            await agent._emit_reply("已停止", text_input=False, kind="stop")
            await asyncio.sleep(0.02)
            # User immediately cuts in with a new task before "已停止" emits any audio!
            agent._cancel_event.clear()
            exec_adapter._replies = ["done 已经打开记事本。\n"]
            await agent._run_utterance(bytes(640), local_transcript="帮我打开记事本")
            await vc2.wait_idle(timeout=3.0)
            # Old slow stop socket was interrupted/closed before emitting audio; new task spoke cleanly!
            assert slow_sockets[0].closed is True
            assert vc2.stats.barge_cancels >= 1
            assert any("已经打开记事本" in p for sock in slow_sockets for p in sock.user_prompts)
        finally:
            await agent.close()

    asyncio.run(run())


def test_dual_channel_live_playback_protocol_toggles_server_voice_mid_call(monkeypatch):
    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)

    async def run():
        holder: list[Session | None] = [None]
        s, ws = _make_session(holder, monkeypatch)
        sockets: list[_FakeVoiceSocket] = []

        async def _dial():
            sock = _FakeVoiceSocket(first_audio_delay_s=0.01, chunk_delay_s=0.01, chunks_per_turn=1)
            sockets.append(sock)
            return sock

        vc = QwenVoiceChannel(ws_factory=_dial)
        exec_adapter = _ScriptedExecAdapter(["done 第一句。\n", "done 第二句静音。\n"])
        agent = s.live = QwenDirectLiveAgent(
            s,
            adapter=exec_adapter,
            speak=True,
            native_audio_out=True,
            voice_channel=vc,
            stream_dsl_deltas=False,
        )
        await agent.start()
        try:
            await agent._run_utterance(bytes(640), local_transcript="你好")
            await vc.wait_idle(timeout=3.0)
            assert len(sockets) == 1
            assert sum(1 for k, _ in ws.media if k == 3) >= 1

            # Client sends `live.playback {speak: false}` mid-call -> server immediately stops voice channel!
            await s.receive(json.dumps({"type": "live.playback", "data": {"speak": False}}))
            assert agent.speak is False
            assert agent._voice_channel is None
            assert sockets[0].closed is True
            assert agent._playback_until == 0.0

            ws.media.clear()
            await agent._run_utterance(bytes(640), local_transcript="再来一句")
            assert sum(1 for k, _ in ws.media if k == 3) == 0, "server must emit zero audio after live.playback(false)"
            assert any(
                e.get("type") == "live.transcript" and "第二句静音" in (e.get("data") or {}).get("text", "")
                for e in ws.events
            )
        finally:
            await agent.close()

    asyncio.run(run())
