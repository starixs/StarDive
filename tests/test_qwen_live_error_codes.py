"""Regression tests for granular Qwen Live error code mapping (hosted & direct)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from websockets.exceptions import ConnectionClosedError, InvalidStatus
from websockets.frames import Close

from freefall import raixis_auth as auth
from freefall.live import qianwen
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.stardive.adapters import qwen_realtime as wire
from freefall.stardive.adapters.base import TurnTelemetry
from test_qwen_live_control import Client


@pytest.mark.parametrize(
    "exc,hint",
    [
        (InvalidStatus(SimpleNamespace(status_code=400)), "请求无效"),
        (InvalidStatus(SimpleNamespace(status_code=401)), "登录"),
        (InvalidStatus(SimpleNamespace(status_code=402)), "积分"),
        (InvalidStatus(SimpleNamespace(status_code=403)), "开通"),
        (InvalidStatus(SimpleNamespace(status_code=429)), "频繁"),
        (InvalidStatus(SimpleNamespace(status_code=500)), "暂不可用"),
        (InvalidStatus(SimpleNamespace(status_code=502)), "暂不可用"),
        (InvalidStatus(SimpleNamespace(status_code=503)), "暂不可用"),
        (InvalidStatus(SimpleNamespace(status_code=504)), "暂不可用"),
        (ConnectionClosedError(Close(4400, "secret-token"), None, None), "请求无效"),
        (ConnectionClosedError(Close(4422, "secret-token"), None, None), "安全审核"),
        (ConnectionClosedError(Close(4500, "secret-token"), None, None), "暂不可用"),
        (ConnectionClosedError(Close(4502, "secret-token"), None, None), "暂不可用"),
        (ConnectionClosedError(Close(4504, "secret-token"), None, None), "暂不可用"),
        (auth.RaixisAuthError("bearer leak", status_code=402), "积分"),
        (TimeoutError("secret-host"), "超时"),
    ],
)
def test_hosted_error_covers_http_ws_and_timeout_without_leaking(exc, hint):
    msg = wire.hosted_error(exc)
    assert hint in msg
    assert "secret-token" not in msg
    assert "bearer leak" not in msg
    assert "secret-host" not in msg


@pytest.mark.parametrize(
    "exc,hint",
    [
        (InvalidStatus(SimpleNamespace(status_code=400)), "参数无效"),
        (InvalidStatus(SimpleNamespace(status_code=401)), "密钥"),
        (InvalidStatus(SimpleNamespace(status_code=402)), "欠费"),
        (InvalidStatus(SimpleNamespace(status_code=403)), "无权"),
        (InvalidStatus(SimpleNamespace(status_code=404)), "不存在"),
        (InvalidStatus(SimpleNamespace(status_code=429)), "频繁"),
        (InvalidStatus(SimpleNamespace(status_code=500)), "暂不可用"),
        (InvalidStatus(SimpleNamespace(status_code=502)), "暂不可用"),
        (InvalidStatus(SimpleNamespace(status_code=503)), "暂不可用"),
        (InvalidStatus(SimpleNamespace(status_code=504)), "暂不可用"),
        (TimeoutError("sk-secret"), "超时"),
        (ConnectionClosedError(Close(1006, "sk-secret"), None, None), "断开"),
    ],
)
def test_direct_error_maps_dashscope_status_without_leaking_secrets(exc, hint):
    msg = wire.direct_error(exc)
    assert hint in msg
    assert "sk-secret" not in msg


@pytest.mark.parametrize(
    "code,hosted,hint",
    [
        ("realtime_timeout", False, "超时"),
        ("response_incomplete", False, "未完整"),
        ("response_failed", False, "失败"),
        ("InvalidApiKey", False, "密钥"),
        ("InvalidApiKey", True, "登录"),
        ("Arrearage", False, "欠费"),
        ("Arrearage", True, "积分"),
        ("Throttling.RateQuota", False, "频繁"),
        ("ModelNotFound", False, "模型"),
        ("DataInspectionFailed", False, "安全审核"),
        ("data_inspection_failed", True, "安全审核"),
        ("data_inspection_failed", False, "安全审核"),
        ("InvalidParameter", False, "参数无效"),
        ("AccessDenied", True, "开通"),
        ("InternalError", True, "暂不可用"),
    ],
)
def test_realtime_error_message_granularity(code, hosted, hint):
    msg = wire.realtime_error_message(code, hosted=hosted)
    assert hint in msg


def test_stream_turn_extracts_error_code_without_leaking_vendor_message():
    class FakeWS:
        def __init__(self):
            self.events = [
                json.dumps(
                    {
                        "type": "error",
                        "error": {
                            "code": "InvalidApiKey",
                            "message": "Invalid key sk-top-secret-12345 for prompt hello",
                        },
                    }
                )
            ]

        async def send(self, _raw):
            return None

        async def recv(self):
            return self.events.pop(0)

        async def close(self):
            return None

    async def run():
        adapter = wire.QwenRealtimeAdapter("sk-top-secret-12345")
        adapter._ws = FakeWS()
        ctx = SimpleNamespace(format_prompt_state=lambda: "", latest_recalled_frame=lambda: None)
        frame = SimpleNamespace(b64=lambda: "YWJj")
        chunks = [c async for c in adapter.stream_turn(context=ctx, frame=frame, user_text="hi")]
        assert chunks == []
        assert adapter.last_telemetry.error == "InvalidApiKey"
        assert "sk-top-secret-12345" not in adapter.last_telemetry.error

    asyncio.run(run())


@pytest.mark.parametrize("native_vad", [False, True])
@pytest.mark.parametrize(
    "status, details, expected",
    [
        ("failed", {"error": {"code": "data_inspection_failed", "message": "private"}}, "data_inspection_failed"),
        ("incomplete", {"reason": "content_filter"}, "data_inspection_failed"),
        ("failed", {"error": {"code": "server_error", "message": "old content_filter"}}, "response_failed"),
        ("incomplete", {"reason": "max_output_tokens"}, "response_incomplete"),
    ],
)
def test_response_done_keeps_only_an_explicit_inspection_refusal(native_vad, status, details, expected):
    from test_stardive_hosted import Socket

    async def run():
        class Reply(Socket):
            async def recv(self):
                response = {"status": status, "status_details": details}
                return json.dumps({"type": "response.done", "response": response})

        adapter = wire.QwenRealtimeAdapter("offline")
        adapter._ws = Reply()
        context = SimpleNamespace(format_prompt_state=lambda: "", latest_recalled_frame=lambda: None)
        if native_vad:
            prep = await adapter.prepare_native_vad_turn(context)
            await adapter.read_native_vad_turn(context=context, prep=prep)
        else:
            chunks = [part async for part in adapter.stream_turn(context=context, frame=None, user_text="hi")]
            assert chunks == []
        assert adapter.last_telemetry.error == expected
        assert adapter._ws is None

    asyncio.run(run())


@pytest.mark.parametrize("hosted", [True, False])
@pytest.mark.parametrize("error", ["data_inspection_failed", 4422])
def test_prompt_refresh_stops_on_explicit_refusal(monkeypatch, hosted, error):
    from test_stardive_hosted import Socket

    async def run():
        class Declined(Socket):
            async def recv(self):
                if error == 4422:
                    raise ConnectionClosedError(Close(4422, "private"), None, None)
                return json.dumps({"type": "error", "error": {"code": error, "message": "private"}})

        client = Client("success")
        client.frame(1)
        adapter = wire.QwenRealtimeAdapter("offline", hosted_session="fixture" if hosted else None)
        socket = adapter._ws = Declined()

        async def no_dial():
            pytest.fail("refused update must not reconnect")

        monkeypatch.setattr(adapter, "_dial", no_dial)
        agent = QwenDirectLiveAgent(client.session, adapter=adapter, db_path=":memory:")
        agent.context.system_prompt = "previous"
        try:
            await agent._run_utterance(bytes(640))
            assert not agent._busy and not client.commands and adapter._ws is None
            assert [e["type"] for e in socket.sent] == ["session.update"]
            assert len(client.answers) == 1 and "安全审核" in client.answers[0]
            assert "private" not in client.answers[0]
        finally:
            await agent.stop_stream()

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["open", "turn", "native_vad"])
@pytest.mark.parametrize("closed", [False, True])
def test_deferred_prompt_refusal_stops_before_another_append_or_dial(monkeypatch, stage, closed):
    from test_stardive_hosted import Socket

    class Declined(Socket):
        async def recv(self):
            if closed:
                raise ConnectionClosedError(Close(4422, "private"), None, None)
            return json.dumps({"type": "error", "error": {"code": "data_inspection_failed", "message": "private"}})

    async def run():
        adapter = wire.QwenRealtimeAdapter("offline")
        socket = adapter._ws = Declined()
        adapter._system_prompt = adapter._acked_system_prompt = "initial"
        pcm = bytes(640)

        async def no_dial():
            pytest.fail("refused prompt update must not reconnect")

        monkeypatch.setattr(adapter, "_dial", no_dial)
        try:
            assert await adapter.push_live_audio(pcm)
            await adapter.update_system_prompt("revised")
            with pytest.raises(wire.InspectionRefusal, match="安全审核"):
                if stage == "native_vad":
                    await adapter.open_native_vad("revised")
                elif stage == "open":
                    await adapter.clear_live_audio()
                    await adapter.open("revised")
                else:
                    ctx = SimpleNamespace(system_prompt="revised", latest_recalled_frame=lambda: None)
                    async for _ in adapter.stream_turn(
                        context=ctx, frame=None, user_text="", audio_pcm=pcm, required_prefix_bytes=len(pcm)
                    ):
                        pytest.fail("a refused update cannot yield a response")
            assert [e["type"] for e in socket.sent] == [
                "input_audio_buffer.append",
                "input_audio_buffer.clear",
                "session.update",
            ]
            assert socket.closed and adapter._ws is None
        finally:
            await adapter.close()

    asyncio.run(run())


def test_qwen_direct_emits_specific_error_message_for_telemetry_error():
    class StubAdapter:
        arch = "realtime_ws"
        name = "qwen_realtime:test"

        def __init__(self, err: str):
            self.last_telemetry = TurnTelemetry(
                model="qwen3.8-omni-flash-realtime", arch="realtime_ws", audio_mode="pcm", error=err
            )

        async def open(self, _system: str) -> None:
            return None

        async def close(self, *, abort: bool = False) -> None:
            return None

        async def stream_turn(self, **_kwargs):
            if False:
                yield ""

    async def run():
        client = Client("success")
        client.frame(1)
        agent = QwenDirectLiveAgent(
            client.session,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=StubAdapter("Arrearage"),
            db_path=":memory:",
        )
        await agent._run_utterance(bytes(640))
        assert client.answers and "欠费" in client.answers[-1]
        await agent.stop_stream()

    asyncio.run(run())


@pytest.mark.parametrize(
    "code,expected",
    [
        ("Arrearage", "quota"),
        ("DataInspectionFailed", "safety"),
        ("data_inspection_failed", "safety"),
        ("ModelNotFound", "model"),
        ("InvalidParameter", "parameter"),
    ],
)
def test_qianwen_error_helper_categorizes_without_echoing_message(code, expected):
    msg = qianwen._error({"error": {"code": code, "message": "sk-secret-raw-text"}})
    assert expected in msg.lower()
    assert "sk-secret-raw-text" not in msg


@pytest.mark.parametrize(
    "code,expected_status",
    [
        ("401", 401),
        ("Unauthorized", 401),
        ("403", 403),
        ("AccessDenied", 403),
        ("insufficient_credit", 402),
        ("account_debt_overdue", 402),
        ("402", 402),
        ("429", 429),
    ],
)
def test_refusal_status_recognizes_401_403_credit_and_debt(code, expected_status):
    assert wire._refusal_status(code) == expected_status


def test_hosted_text_input_emits_error_event_instead_of_say_on_hosted_and_telemetry_refusal():
    from freefall.config import RAIXIS_STARDIVE

    class RecordingClient(Client):
        def __init__(self):
            super().__init__("success")
            self.events: list[tuple[str, dict]] = []

        async def send(self, raw):
            msg = json.loads(raw)
            self.events.append((msg["type"], msg["data"]))
            await super().send(raw)

    class RefusingAdapter:
        arch = "realtime_ws"
        name = RAIXIS_STARDIVE

        def __init__(self, *, exc=None, tel_error=""):
            self._exc = exc
            self.last_telemetry = TurnTelemetry(
                model="qwen3.8-omni-flash-realtime",
                arch="realtime_ws",
                audio_mode="text",
                error=tel_error,
            )

        async def open(self, _system: str) -> None:
            return None

        async def close(self, *, abort: bool = False) -> None:
            return None

        async def stream_turn(self, **_kwargs):
            if self._exc is not None:
                raise self._exc
            if False:
                yield ""

    def make_hosted_agent(client: RecordingClient, stub: RefusingAdapter) -> QwenDirectLiveAgent:
        agent = QwenDirectLiveAgent(client.session, RAIXIS_STARDIVE, db_path=":memory:")
        agent.adapter = stub
        if agent.duplex is not None:
            agent.duplex.native_stream = False
        return agent

    async def run():
        # 1. GatewayRefusal 402 on text_input -> emits error(code="insufficient_credits"), NOT say
        client = RecordingClient()
        client.frame(1)
        agent = make_hosted_agent(
            client, RefusingAdapter(exc=wire.GatewayRefusal("锐识积分不足，请充值后恢复监听。", "turn", 402))
        )
        await agent._run_utterance(b"", user_note="帮我点按钮", text_input=True)
        says = [d for kind, d in client.events if kind == "say"]
        errs = [d for kind, d in client.events if kind == "error"]
        assert says == []
        assert len(errs) == 1
        assert errs[0]["code"] == "insufficient_credits"
        assert "积分不足" in errs[0]["message"]
        await agent.stop_stream()

        # 2. HostedError 401 on text_input -> emits error(code="auth_expired"), NOT say
        client2 = RecordingClient()
        client2.frame(1)
        agent2 = make_hosted_agent(
            client2, RefusingAdapter(exc=wire.HostedError("锐识登录已过期，请重新登录。", status_code=401))
        )
        await agent2._run_utterance(b"", user_note="检查页面", text_input=True)
        assert [d for kind, d in client2.events if kind == "say"] == []
        errs2 = [d for kind, d in client2.events if kind == "error"]
        assert len(errs2) == 1
        assert errs2[0]["code"] == "auth_expired"
        assert "登录已过期" in errs2[0]["message"]
        await agent2.stop_stream()

        # 3. Hosted tel.error with credit/debt on voice -> stops listening unconditionally
        client3 = RecordingClient()
        client3.frame(1)
        agent3 = make_hosted_agent(client3, RefusingAdapter(tel_error="account_debt"))
        client3.session.live = agent3
        await agent3._run_utterance(bytes(640))
        if agent3.duplex and agent3.duplex.disconnect is not None:
            await asyncio.wait_for(agent3.duplex.disconnect, 2)
        assert client3.session.live is None
        assert client3.states and client3.states[-1]["on"] is False
        assert "积分不足" in (client3.states[-1].get("error") or "")

    asyncio.run(run())
