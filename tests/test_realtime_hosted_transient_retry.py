"""Offline regression tests for hosted realtime fatal-status classification and pre-audio dial retries."""

from __future__ import annotations

import asyncio
import base64
import json
import math
import struct
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from websockets.exceptions import ConnectionClosedError, InvalidStatus
from websockets.frames import Close

from freefall import raixis_auth
from freefall.audio import local_speech
from freefall.audio.silero import SileroDetector
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.live.qwen_native_vad import QwenNativeVadDuplex
from freefall.config import RAIXIS_STARDIVE
from freefall.stardive.adapters import qwen_realtime
from freefall.stardive.adapters.qwen_realtime import (
    HostedError,
    QwenRealtimeAdapter,
    fatal_hosted_status,
    hosted_error,
    is_fatal_hosted_error,
)
from freefall.stardive.audio_gate import AudioGate
from test_qwen_live_control import Client


def _tagged_voice_packet(freq_hz: int, level: int = 3200) -> bytes:
    """Create a 20 ms 24 kHz mono PCM16 tone packet with a distinct waveform."""
    return struct.pack(
        "<480h",
        *(int(level * math.sin(2.0 * math.pi * freq_hz * i / 24000.0)) for i in range(480)),
    )


VOICE = _tagged_voice_packet(400, level=3000)


async def _until(predicate, *, timeout_s: float = 4.0) -> None:
    async with asyncio.timeout(timeout_s):
        while not predicate():
            await asyncio.sleep(0.005)


class _NativeVadPeer:
    """Minimal fake realtime WebSocket speaking DashScope native VAD handshake + reply."""

    def __init__(
        self,
        *,
        vad_replies: list[dict[str, object]] | None = None,
        vad_trigger_audio_bytes: int = 3200,
    ) -> None:
        self.vad_replies = list(vad_replies or [])
        self.vad_trigger_audio_bytes = vad_trigger_audio_bytes
        self.sent: list[dict] = []
        self.closed = 0
        self.inbox: asyncio.Queue[str] = asyncio.Queue()
        self.inbox.put_nowait(json.dumps({"type": "session.created"}))
        self.turn_detection: dict | None = None
        self._buf_bytes = 0
        self._vad_triggered = False
        self._item_seq = 0

    def _next_item_id(self, prefix: str = "item") -> str:
        self._item_seq += 1
        return f"{prefix}_{self._item_seq}"

    async def send(self, raw: str | bytes) -> None:
        ev = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        self.sent.append(ev)
        et = ev.get("type")
        if et == "session.update":
            sess = ev.get("session") or {}
            self.turn_detection = sess.get("turn_detection")
            self._buf_bytes = 0
            self._vad_triggered = False
            self.inbox.put_nowait(json.dumps({"type": "session.updated", "session": sess}))
        elif et == "input_audio_buffer.clear":
            self._buf_bytes = 0
            self._vad_triggered = False
        elif et == "input_audio_buffer.append":
            chunk = base64.b64decode(ev["audio"])
            self._buf_bytes += len(chunk)
            if (
                self.turn_detection is not None
                and not self._vad_triggered
                and self._buf_bytes >= self.vad_trigger_audio_bytes
            ):
                self._vad_triggered = True
                iid = self._next_item_id("vad_audio")
                out_id = self._next_item_id("vad_out")
                spec = self.vad_replies.pop(0) if self.vad_replies else {"reply": "done ok\n"}
                self.inbox.put_nowait(json.dumps({"type": "input_audio_buffer.speech_started"}))
                self.inbox.put_nowait(json.dumps({"type": "input_audio_buffer.speech_stopped"}))
                self.inbox.put_nowait(json.dumps({"type": "input_audio_buffer.committed", "item_id": iid}))
                self.inbox.put_nowait(
                    json.dumps({"type": "conversation.item.created", "item": {"id": iid, "role": "user"}})
                )
                self.inbox.put_nowait(json.dumps({"type": "response.created"}))
                reply = str(spec.get("reply") or "")
                if reply:
                    self.inbox.put_nowait(json.dumps({"type": "response.text.delta", "delta": reply}))
                self.inbox.put_nowait(
                    json.dumps(
                        {
                            "type": "response.done",
                            "response": {
                                "status": "completed",
                                "output": [{"id": out_id}],
                                "usage": {"input_tokens": 120, "output_tokens": 12},
                            },
                        }
                    )
                )

    async def recv(self) -> str:
        return await self.inbox.get()

    async def close(self) -> None:
        self.closed += 1


class _MicFeeder:
    def __init__(self, agent: QwenDirectLiveAgent) -> None:
        self.agent = agent
        self.now = 0.0

    async def feed(self, count: int, packet: bytes = VOICE) -> None:
        for _ in range(count):
            self.now += 0.02
            self.agent.feed_audio_packet(packet, round(self.now * 50), self.now)
            await asyncio.sleep(0)
        assert self.agent.native_vad is not None
        await self.agent.native_vad.events.join()


class _RecordingClient(Client):
    async def send(self, raw: str) -> None:
        msg = json.loads(raw)
        d = msg["data"]
        if msg["type"] == "live.state":
            self.states.append(d)
        if msg["type"] == "live.transcript":
            self.answers.append(d["text"])
        if msg["type"] != "computer.commands":
            return
        for item in d["cmds"]:
            self.commands.append(item["line"])
            self.sent.set()
            result = {"cmd_id": item["cmd_id"], "ok": True}
            await self.session.receive(json.dumps({"type": "computer.command.results", "data": {"results": [result]}}))
            next_seq = max(self.session.ring.seq + 1, len(self.commands) + 1)
            asyncio.get_running_loop().call_soon(self.frame, next_seq)


@asynccontextmanager
async def _hosted_native_live(
    monkeypatch,
    dial_side_effects,
    *,
    refresh_side_effect=None,
    client=None,
):
    dial = AsyncMock(side_effect=dial_side_effects)
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(raixis_auth, "api_base", lambda *a: "https://gateway.invalid")
    monkeypatch.setattr(raixis_auth, "get_access_token", lambda **kw: "saved-token")
    if refresh_side_effect is not None:
        monkeypatch.setattr(raixis_auth, "refresh_saved_session", refresh_side_effect)
    monkeypatch.setattr(qwen_realtime, "_authorize", lambda *a, **kw: None)
    monkeypatch.setattr(qwen_realtime, "hosted_connect", dial)
    monkeypatch.setattr(
        local_speech,
        "LocalTranscription",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("local SenseVoice must not run in native VAD mode")),
    )
    client = client or _RecordingClient("success")
    mic_holder: list[_MicFeeder | None] = [None]
    gate = AudioGate(
        SileroDetector(probability=lambda pcm: 1.0 if any(pcm) else 0.0),
        clock=lambda: mic_holder[0].now if mic_holder[0] else 0.0,
    )
    adapter = QwenRealtimeAdapter("", hosted_session="hosted-test", max_hot_ws_turns=4)
    agent = client.session.live = QwenDirectLiveAgent(
        client.session,
        spec=RAIXIS_STARDIVE,
        adapter=adapter,
        db_path=":memory:",
        audio_gate=gate,
        stream_audio_live=True,
        heartbeat_s=0.1,
        native_vad="semantic_vad_ec",
    )
    assert isinstance(agent.native_vad, QwenNativeVadDuplex)
    mic = _MicFeeder(agent)
    mic_holder[0] = mic
    await agent.start()
    client.frame(1)
    try:
        async with asyncio.timeout(20):
            yield agent, client, mic, dial
    finally:
        await agent.close()


def test_fatal_hosted_status_ignores_generic_network_fallback_but_preserves_real_auth_and_billing():
    generic_net = HostedError(hosted_error(ConnectionResetError("proxy reset")), status_code=None)
    timeout_err = HostedError(hosted_error(TimeoutError("handshake timeout")), status_code=None)
    upstream_503 = HostedError(hosted_error(ConnectionClosedError(Close(4503, "tmp"), None, None)), status_code=4503)

    assert "登录" in str(generic_net)
    assert fatal_hosted_status(generic_net) is None
    assert is_fatal_hosted_error(generic_net) is False
    assert fatal_hosted_status(timeout_err) is None
    assert is_fatal_hosted_error(timeout_err) is False
    assert fatal_hosted_status(upstream_503) is None
    assert is_fatal_hosted_error(upstream_503) is False

    # Genuine auth, billing, entitlement, and safety errors must remain fatal.
    assert fatal_hosted_status(HostedError("请先登录锐识账号。", status_code=401)) == 401
    assert fatal_hosted_status(HostedError("请先登录锐识账号。")) == 401
    assert fatal_hosted_status(HostedError("锐识登录已过期，请重新登录。")) == 401
    assert fatal_hosted_status(HostedError("锐识积分不足，请充值后恢复监听。")) == 402
    assert fatal_hosted_status(HostedError("当前锐识账号未开通千问实时语音。")) == 403
    assert fatal_hosted_status(HostedError("请确认锐识账号已开通千问实时语音。")) == 403
    assert fatal_hosted_status(HostedError("当前画面或内容未通过安全审核，请切换窗口或换一种说法重试。")) == 422
    assert fatal_hosted_status(InvalidStatus(SimpleNamespace(status_code=401))) == 401
    assert fatal_hosted_status(InvalidStatus(SimpleNamespace(status_code=402))) == 402
    assert fatal_hosted_status(ConnectionClosedError(Close(4401, "expired"), None, None)) == 401
    assert fatal_hosted_status(ConnectionClosedError(Close(4402, "quota"), None, None)) == 402


def test_connected_native_vad_does_not_stop_mic_on_generic_network_hosted_error(monkeypatch):
    async def run():
        async with _hosted_native_live(monkeypatch, [_NativeVadPeer()]) as (agent, client, _mic, _dial):
            nv = agent.native_vad
            assert nv is not None
            nv.connected = True

            generic_net = HostedError(hosted_error(ConnectionResetError("proxy reset")), status_code=None)
            nv.report_dial_failure(generic_net)
            assert nv.disconnect is None
            assert client.session.live is agent

            real_401 = HostedError("锐识登录已过期，请重新登录。", status_code=401)
            nv.report_dial_failure(real_401)
            assert nv.disconnect is not None
            await asyncio.wait_for(nv.disconnect, 2.0)
            assert client.session.live is None
            assert client.states[-1]["on"] is False
            assert "登录已过期" in (client.states[-1].get("error") or "")

    asyncio.run(run())


def test_native_vad_dial_retries_transient_error_before_first_audio_and_preserves_fifo_order(monkeypatch):
    async def run():
        peer = _NativeVadPeer(vad_replies=[{"reply": "done 重连后执行成功\n"}], vad_trigger_audio_bytes=6400)
        effects = [
            ConnectionResetError("proxy handshake reset 1"),
            ConnectionResetError("proxy handshake reset 2"),
            peer,
        ]
        async with _hosted_native_live(monkeypatch, effects) as (agent, client, mic, dial):
            nv = agent.native_vad
            assert nv is not None
            nv.connected = True

            # Feed distinct frequency packets so we can verify FIFO order and zero lost onset audio.
            p_low = _tagged_voice_packet(300)
            p_mid = _tagged_voice_packet(900)
            p_high = _tagged_voice_packet(1800)
            await mic.feed(5, p_low)
            await mic.feed(5, p_mid)
            await mic.feed(5, p_high)

            await _until(lambda: agent.turn is not None and agent.turn.done() and agent.stats["turns"] == 1)
            assert dial.call_count == 3
            assert nv.disconnect is None
            assert client.session.live is agent
            assert any("重连后执行成功" in ans for ans in client.answers)
            assert all("锐识实时连接失败" not in ans for ans in client.answers)

            # Audio must be sent before image, with exact FIFO packet order preserved.
            types = [ev["type"] for ev in peer.sent]
            first_audio_idx = types.index("input_audio_buffer.append")
            first_image_idx = types.index("input_image_buffer.append")
            assert first_audio_idx < first_image_idx

            sent_pcm = b"".join(
                base64.b64decode(ev["audio"]) for ev in peer.sent if ev["type"] == "input_audio_buffer.append"
            )
            assert len(sent_pcm) >= 6400

            # Measure zero-crossing rate across 3 equal chronological slices: 300 Hz < 900 Hz < 1800 Hz.
            samples = struct.unpack(f"<{len(sent_pcm) // 2}h", sent_pcm)
            voiced_start = next(i for i, s in enumerate(samples) if abs(s) > 100)
            voiced = samples[voiced_start:]
            third = len(voiced) // 3
            assert third > 200

            def zcr(seg):
                return sum((seg[i] >= 0) != (seg[i + 1] >= 0) for i in range(len(seg) - 1))

            assert zcr(voiced[:third]) < zcr(voiced[third : 2 * third]) < zcr(voiced[2 * third : 3 * third])

    asyncio.run(run())


@pytest.mark.parametrize(
    "exc_factory,expect_stop",
    [
        (lambda: InvalidStatus(SimpleNamespace(status_code=401, headers={})), True),
        (lambda: InvalidStatus(SimpleNamespace(status_code=402, headers={})), True),
        (lambda: ConnectionClosedError(Close(4401, "expired"), None, None), True),
        (lambda: ConnectionClosedError(Close(4402, "quota"), None, None), True),
        (lambda: InvalidStatus(SimpleNamespace(status_code=429, headers={"Retry-After": "5"})), False),
    ],
)
def test_native_vad_dial_does_not_retry_fatal_auth_billing_or_refusal(monkeypatch, exc_factory, expect_stop):
    async def run():
        def fail_refresh(**_kw):
            raise raixis_auth.RaixisAuthError("session expired", status_code=401)

        effects = [exc_factory(), _NativeVadPeer(vad_replies=[{"reply": "done 不应重试\n"}])]
        async with _hosted_native_live(monkeypatch, effects, refresh_side_effect=fail_refresh) as (
            agent,
            client,
            mic,
            dial,
        ):
            nv = agent.native_vad
            assert nv is not None
            nv.connected = True

            await mic.feed(6, VOICE)
            await _until(lambda: nv._last_session_task is not None and nv._last_session_task.done())

            assert dial.call_count == 1
            if expect_stop:
                if nv.disconnect is not None:
                    await asyncio.wait_for(nv.disconnect, 2.0)
                await _until(lambda: client.session.live is None)
                assert client.session.live is None
                assert client.states and client.states[-1]["on"] is False
            else:
                assert nv.disconnect is None
                assert client.session.live is agent

    asyncio.run(run())


def test_native_vad_connected_dial_exhaustion_is_bounded_and_keeps_mic_live(monkeypatch):
    async def run():
        peer1 = _NativeVadPeer(vad_replies=[{"reply": "done 第一轮\n"}], vad_trigger_audio_bytes=3200)
        peer3 = _NativeVadPeer(vad_replies=[{"reply": "done 恢复成功\n"}], vad_trigger_audio_bytes=3200)
        effects = [
            peer1,
            ConnectionResetError("drop 1"),
            ConnectionResetError("drop 2"),
            ConnectionResetError("drop 3"),
            peer3,
        ]
        async with _hosted_native_live(monkeypatch, effects) as (agent, client, mic, dial):
            nv = agent.native_vad
            assert nv is not None

            # Turn 1 connects normally.
            await mic.feed(12, VOICE)
            await _until(lambda: agent.turn is not None and agent.turn.done() and agent.stats["turns"] == 1)
            assert dial.call_count == 1
            assert nv.connected is True

            # Simulate warm socket gone; Turn 2 hits persistent transient dial errors.
            await agent.adapter.retire_socket(abort=True, preserve_goal=True)
            await mic.feed(8, VOICE)
            await _until(lambda: nv._last_session_task is not None and nv._last_session_task.done())

            # Strictly bounded: 1 initial + 2 retries = 3 dials for Turn 2 (total 4).
            assert dial.call_count == 4
            assert nv.disconnect is None
            assert client.session.live is agent

            # Turn 3 recovers immediately once network is back without manual reconnect.
            await mic.feed(12, VOICE)
            await _until(lambda: agent.turn is not None and agent.turn.done() and agent.stats["turns"] == 2)
            assert dial.call_count == 5
            assert any("恢复成功" in ans for ans in client.answers)

    asyncio.run(run())


def test_native_vad_dial_retry_aborts_immediately_when_closed_or_cancelled_during_backoff(monkeypatch):
    from freefall.live import qwen_native_vad

    async def run():
        monkeypatch.setattr(qwen_native_vad, "_NATIVE_VAD_DIAL_RETRY_DELAYS_S", (5.0,))
        first_attempt = asyncio.Event()
        calls = 0

        async def flaky(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                first_attempt.set()
                raise ConnectionResetError("transient reset")
            return _NativeVadPeer()

        async with _hosted_native_live(monkeypatch, flaky) as (agent, _client, mic, _dial):
            nv = agent.native_vad
            assert nv is not None
            nv.connected = True

            await mic.feed(6, VOICE)
            await asyncio.wait_for(first_attempt.wait(), 2.0)
            # Cancel the active turn during the 5s backoff and verify instant wake-up + zero 2nd dial.
            assert nv.current is not None
            t0 = asyncio.get_running_loop().time()
            nv.current.cancel_event.set()
            await asyncio.wait_for(nv._last_session_task, 1.0)
            assert (asyncio.get_running_loop().time() - t0) < 0.5
            assert calls == 1

    asyncio.run(run())


def test_qwen_direct_classifies_transient_hosted_error_as_retryable_and_fatal_as_non_retryable():
    generic_net = HostedError(hosted_error(ConnectionResetError("reset")), status_code=None)
    timeout_err = HostedError(hosted_error(TimeoutError("timeout")), status_code=None)
    upstream_503 = HostedError("锐识实时服务暂不可用，请稍后重试。", status_code=503)
    upstream_4503 = HostedError("锐识实时服务暂不可用，请稍后重试。", status_code=4503)

    assert QwenDirectLiveAgent._is_transient_ws_exception(generic_net) is True
    assert QwenDirectLiveAgent._is_transient_ws_exception(timeout_err) is True
    assert QwenDirectLiveAgent._is_transient_ws_exception(upstream_503) is True
    assert QwenDirectLiveAgent._is_transient_ws_exception(upstream_4503) is True

    # Fatal and client/rate-limit/permission HostedErrors must NOT be retried.
    assert (
        QwenDirectLiveAgent._is_transient_ws_exception(HostedError("锐识登录已过期，请重新登录。", status_code=401))
        is False
    )
    assert QwenDirectLiveAgent._is_transient_ws_exception(HostedError("请先登录锐识账号。")) is False
    assert (
        QwenDirectLiveAgent._is_transient_ws_exception(HostedError("锐识积分不足，请充值后恢复监听。", status_code=402))
        is False
    )
    assert (
        QwenDirectLiveAgent._is_transient_ws_exception(
            HostedError("锐识实时请求过于频繁，请稍后重试。", status_code=429)
        )
        is False
    )
    assert (
        QwenDirectLiveAgent._is_transient_ws_exception(
            HostedError("锐识实时语音请求无效，请更新客户端或稍后重试。", status_code=400)
        )
        is False
    )
    assert (
        QwenDirectLiveAgent._is_transient_ws_exception(
            HostedError("锐识实时服务拒绝了请求，请检查模型权限。", status_code=4510)
        )
        is False
    )
