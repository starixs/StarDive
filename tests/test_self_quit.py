"""TDD tests for StarDive self-quit (always confirm in Corner Answer, then silent immediate exit)."""

from __future__ import annotations

import asyncio
import json
import time
from io import BytesIO
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from freefall.config import Config
from freefall.live import spoken_decision
from freefall.live.qwen_direct import (
    _SELF_QUIT_CONFIRM_TTL_S,
    QwenDirectLiveAgent,
)
from freefall.server.app_quit import APP_QUIT_REASON_USER, CAP_APP_QUIT
from freefall.server.session import Session
from freefall.stardive.adapters.base import ModelSessionAdapter, TurnTelemetry
from freefall.stardive.dsl import parse_dsl_line
from freefall.stardive.intent import is_readonly_intent, is_self_quit_intent
from freefall.types import Frame


def _jpeg_bytes(w: int = 320, h: int = 200) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (w, h), "white").save(buf, "JPEG")
    return buf.getvalue()


class _FakeAdapter(ModelSessionAdapter):
    name = "fake-self-quit"
    arch = "multimodal_http"
    model = "fake"

    def __init__(self, responses: list[str] | None = None):
        super().__init__()
        self.responses = list(responses or [])
        self.opened = 0
        self.calls = 0

    async def open(self, system_prompt: str) -> None:
        self.opened += 1

    async def stream_turn(self, *, context, frame, user_text, **kwargs):
        self.calls += 1
        text = self.responses.pop(0) if self.responses else "done ok"
        self.last_telemetry = TurnTelemetry(
            model=self.model,
            arch=self.arch,
            audio_mode="text",
            raw_text=text,
            input_tokens=10,
            output_tokens=5,
            total_ms=5.0,
        )
        yield text + "\n"

    async def close(self) -> None:
        pass


class _FakeRing:
    def __init__(self, frame: Frame | None = None):
        self._frame = frame

    def newest(self) -> Frame | None:
        return self._frame

    async def wait_for(self, pred, timeout_s: float):
        if self._frame is not None and pred(self._frame):
            return self._frame
        return None


class _FakeSession:
    def __init__(
        self,
        *,
        owner: bool = True,
        owner_proof: str | None = "a" * 64,
        capabilities: set[str] | None = None,
        platform: str = "macos",
        frame: Frame | None = None,
        frames_held: str | None = None,
    ):
        self.id = "s_test"
        self.cfg = Config()
        self.mode = "drive"
        self.platform = platform
        self.owner = owner
        self.owner_proof = owner_proof
        self.capabilities = set(capabilities) if capabilities is not None else {CAP_APP_QUIT, "live", "seed.direct"}
        self.direct_live_client = True
        self.dialogue_confirm_client = True
        self._closed = False
        self.stopping = False
        self.memory_on = False
        self.displays = {1: {"id": 1, "width_pt": 1280, "height_pt": 800, "scale": 1.0, "origin": [0, 0]}}
        self.display = 1
        self.state: dict[str, Any] = {"held": [], "frontmost_app": "Safari"}
        self.state_t = 0.0
        self.state_seq = 0
        self.ring = _FakeRing(frame)
        self.frames_held = (frames_held, 0.0) if frames_held else None
        self._frames_held = frames_held
        self._frame_generation = 0
        self.clock = SimpleNamespace(now=lambda: 1.0)
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.labels: list[str] = []
        self.live_act_calls: list[list[str]] = []

    def guard_tripped(self) -> bool:
        return False

    def frame_hold(self, _frame=None):
        return self._frames_held

    async def emit(self, event_type: str, /, **data):
        self.events.append((event_type, data))

    async def label(self, text: str):
        self.labels.append(text)

    async def live_act(self, lines, *, step=None):
        self.live_act_calls.append(list(lines))
        if step is not None:
            step.sent = True
            step.acknowledged_at = time.monotonic()
        return ["ok"]


def _make_agent(session: _FakeSession, responses: list[str] | None = None) -> tuple[QwenDirectLiveAgent, _FakeAdapter]:
    adapter = _FakeAdapter(responses=responses)
    agent = QwenDirectLiveAgent(session, adapter=adapter, spec="qwen-direct:fake", db_path=":memory:")
    return agent, adapter


# ------------------------------------------------------------------ DSL & Intent


def test_dsl_parses_bare_quit_self_and_rejects_args():
    cmd = parse_dsl_line("quit_self")
    assert cmd is not None and cmd.verb == "quit_self" and cmd.args == {}
    assert parse_dsl_line("quit_self now") is None
    assert parse_dsl_line("quit_self StarDive") is None


@pytest.mark.parametrize(
    "phrase",
    [
        "退出 StarDive",
        "退出StarDive",
        "请退出 StarDive",
        "帮我退出 StarDive",
        "关闭 StarDive",
        "关掉 StarDive",
        "彻底退出 StarDive",
        "退出自己",
        "退出你自己",
        "你自己退出",
        "你自己退出吧",
        "请你自己退出",
        "把你自己关掉",
        "把你自己退了",
        "关掉你自己",
        "关闭你自己",
        "StarDive 退出你自己",
        "StarDive，退出吧",
        "StarDive 退出",
        "quit stardive",
        "exit stardive",
        "close stardive",
        "quit yourself",
        "exit yourself",
        "shut down stardive",
        "please quit stardive",
        "StarDive, quit",
        "StarDive exit yourself",
    ],
)
def test_self_quit_intent_positive_cases(phrase: str):
    assert is_self_quit_intent(phrase) is True
    assert is_readonly_intent(phrase) is False


@pytest.mark.parametrize(
    "phrase",
    [
        "退出",
        "退出吧",
        "关了吧",
        "退出微信",
        "退出 Safari",
        "关闭浏览器",
        "退出当前应用",
        "退出这个软件",
        "退出登录",
        "退出账号",
        "退出 StarDive 账号",
        "退出 StarDive 登录",
        "sign out of StarDive",
        "log out stardive",
        "怎么退出 StarDive",
        "如何退出 StarDive",
        "不要退出 StarDive",
        "别退出你自己",
        "how to quit StarDive",
        "don't quit StarDive",
        "退出 StarDive？",
        "你能退出自己吗？",
        "先保存文件然后退出 StarDive",
        "帮我关闭浏览器再退出你自己",
        "save the file and quit stardive",
    ],
)
def test_self_quit_intent_negative_cases(phrase: str):
    assert is_self_quit_intent(phrase) is False


def test_readonly_intent_catches_quit_howto_and_negation():
    for phrase in (
        "怎么退出 StarDive",
        "如何退出 StarDive",
        "不要退出 StarDive",
        "别退出你自己",
        "how to quit StarDive",
        "don't quit StarDive",
    ):
        assert is_readonly_intent(phrase) is True, phrase


def test_spoken_decision_quit_phrases_scoped_strictly_to_quit_summary():
    for ok_reply in ("确定", "确认", "确认退出", "确定退出", "退出吧", "退出", "quit"):
        assert spoken_decision.agrees_with(ok_reply, "退出 StarDive") is True, ok_reply
        assert spoken_decision.decide_confirmation(ok_reply, "退出 StarDive") is True, ok_reply

    # Quit phrases must NEVER widen non-quit confirmations (payment / deletion / terminal).
    for quit_only in ("确认退出", "确定退出", "退出吧", "退出", "quit", "exit"):
        assert spoken_decision.agrees_with(quit_only, "要付款吗？") is False, quit_only
        assert spoken_decision.agrees_with(quit_only, "要删除这个文件吗？") is False, quit_only
        assert spoken_decision.decide_confirmation(quit_only, "要付款吗？") is None, quit_only

    for deny_reply in ("取消", "不退了", "别退了", "算了", "don't quit"):
        assert spoken_decision.declined(deny_reply) is True, deny_reply
        assert spoken_decision.decide_confirmation(deny_reply, "退出 StarDive") is False, deny_reply


# ------------------------------------------------------------------ QwenDirect Typed & Voice Flows


def test_qwen_typed_self_quit_confirms_then_exits_silently_without_cloud_or_frame():
    async def run():
        # Intentionally pass NO frame and active password frame_hold: self-quit still works.
        s = _FakeSession(frame=None, frames_held="password")
        agent, adapter = _make_agent(s)
        try:
            await agent.run_text_once("退出 StarDive")
            assert adapter.opened == 0
            assert adapter.calls == 0
            assert not any(k == "app.quit" for k, _ in s.events)
            says = [d for k, d in s.events if k == "say"]
            assert len(says) == 1
            assert says[0]["text"] == "确定要退出 StarDive 吗？"
            assert says[0]["kind"] == "question"
            assert "options" not in says[0]

            s.events.clear()
            await agent.run_text_once("确定")
            # Silent immediate exit: only app.quit emitted, zero say/transcript, zero cloud dial.
            assert adapter.opened == 0
            assert adapter.calls == 0
            assert [k for k, _ in s.events if k in ("say", "live.transcript")] == []
            quits = [d for k, d in s.events if k == "app.quit"]
            assert quits == [{"reason": APP_QUIT_REASON_USER}]
        finally:
            await agent.close()

    asyncio.run(run())


def test_qwen_typed_self_quit_cancel_and_unrelated_followup_never_quit():
    async def run():
        s = _FakeSession(frame=None)
        agent, _ = _make_agent(s)
        try:
            await agent.run_text_once("退出你自己")
            s.events.clear()
            await agent.run_text_once("不退了")
            assert not any(k == "app.quit" for k, _ in s.events)
            assert any(k == "say" and "取消" in d["text"] for k, d in s.events)

            # Expired pending confirmation must not quit.
            await agent.run_text_once("退出 StarDive")
            assert agent._pending_confirm is not None
            agent._pending_confirm.created_at -= _SELF_QUIT_CONFIRM_TTL_S + 5.0
            s.events.clear()
            await agent.run_text_once("确定")
            assert not any(k == "app.quit" for k, _ in s.events)
        finally:
            await agent.close()

    asyncio.run(run())


def test_qwen_model_dsl_quit_self_always_confirms_then_silent_exit_on_voice_confirm_allow():
    async def run():
        frame = Frame(_jpeg_bytes(), 320, 200, 1.0, meta={"display": 1, "meta_received": True})
        s = _FakeSession(frame=frame)
        # Turn 1: model emits quit_self -> must ask confirmation, never quit directly.
        # Turn 2: pure-audio confirm step -> model emits confirm_allow -> silent app.quit.
        agent, _ = _make_agent(s, responses=["quit_self", "confirm_allow"])
        try:
            await agent._run_utterance(
                b"\x01\x00" * 1600,
                "",
                prestreamed_audio=False,
                local_transcript="",
                text_input=False,
            )
            assert not any(k == "app.quit" for k, _ in s.events)
            qs = [d for k, d in s.events if k == "live.transcript" and d.get("role") == "agent"]
            assert len(qs) == 1
            assert qs[0]["text"] == "确定要退出 StarDive 吗？"
            assert qs[0]["kind"] == "question"
            assert agent._pending_confirm is not None
            assert agent._pending_confirm.cmd.verb == "quit_self"

            # Stale utterance that started BEFORE prompt was shown must be ignored.
            s.events.clear()
            stale_ts = agent._pending_confirm.created_at - 1.0
            await agent._run_utterance(
                b"\x01\x00" * 1600,
                "",
                prestreamed_audio=False,
                local_transcript="确定",
                text_input=False,
                utterance_started_at=stale_ts,
            )
            assert not any(k == "app.quit" for k, _ in s.events)
            assert agent._pending_confirm is not None

            # Genuine pure-audio confirmation -> confirm_allow -> silent app.quit!
            s.events.clear()
            await agent._run_utterance(
                b"\x01\x00" * 1600,
                "",
                prestreamed_audio=False,
                local_transcript="",
                text_input=False,
                utterance_started_at=time.monotonic(),
            )
            assert [k for k, _ in s.events if k in ("say", "live.transcript")] == []
            assert [d for k, d in s.events if k == "app.quit"] == [{"reason": APP_QUIT_REASON_USER}]
        finally:
            await agent.close()

    asyncio.run(run())


def test_qwen_quit_self_blocks_screen_wake_readonly_and_non_owner():
    async def run():
        frame = Frame(_jpeg_bytes(), 320, 200, 1.0, meta={"display": 1, "meta_received": True})

        # 1. Screen wake (untrusted on-screen prompt injection) cannot trigger quit_self or prompt.
        s_wake = _FakeSession(frame=frame)
        agent_wake, _ = _make_agent(s_wake, responses=["quit_self"])
        try:
            await agent_wake._run_utterance(
                None,
                "[SCREEN EVENT: popup changed_ratio=0.50; inspect latest frame and act if needed.]",
                prestreamed_audio=False,
                text_input=False,
            )
            assert not any(k == "app.quit" for k, _ in s_wake.events)
            assert agent_wake._pending_confirm is None
        finally:
            await agent_wake.close()

        # 2. Read-only intent cannot trigger quit_self.
        s_ro = _FakeSession(frame=frame)
        agent_ro, _ = _make_agent(s_ro, responses=["quit_self"])
        try:
            await agent_ro.run_text_once("怎么退出 StarDive")
            assert not any(k == "app.quit" for k, _ in s_ro.events)
            assert agent_ro._pending_confirm is None
            assert agent_ro.stats["readonly_blocks"] >= 1
        finally:
            await agent_ro.close()

        # 3. Non-owner or missing app.quit capability fails closed with clear message.
        s_no_cap = _FakeSession(frame=frame, capabilities={"live", "seed.direct"})
        agent_no_cap, _ = _make_agent(s_no_cap)
        try:
            await agent_no_cap.run_text_once("退出 StarDive")
            assert not any(k == "app.quit" for k, _ in s_no_cap.events)
            assert agent_no_cap._pending_confirm is None
            assert any(k == "say" and "不支持" in d["text"] for k, d in s_no_cap.events)
        finally:
            await agent_no_cap.close()

    asyncio.run(run())


# ------------------------------------------------------------------ Non-Qwen Classic Session Path


class _CapturingWS:
    def __init__(self):
        self.sent: list[dict[str, Any]] = []

    async def send(self, msg):
        if isinstance(msg, str):
            self.sent.append(json.loads(msg))


def test_classic_session_text_and_voice_self_quit_with_mandatory_confirm_and_replay_guard(monkeypatch):
    import brain_host

    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        ws = _CapturingWS()
        s = Session(Config(provider="fake:demo", decider="fake", stt="fake:ok"), ws)
        s.owner = True
        s.owner_proof = "b" * 64
        await s.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "platform": "macos",
                "capabilities": ["live", CAP_APP_QUIT],
                "displays": [{"id": 1, "width_pt": 1280, "height_pt": 800, "scale": 1, "origin": [0, 0]}],
            }
        )
        ws.sent.clear()

        # Replay must NEVER trigger self-quit.
        await s.receive(json.dumps({"type": "input.text.append", "data": {"text": "退出 StarDive", "replay": True}}))
        assert s._pending_self_quit_at is None
        assert not any(e["type"] == "app.quit" for e in ws.sent)
        await s.stop()
        ws.sent.clear()

        # Typed self-quit asks confirmation first.
        await s.receive(json.dumps({"type": "input.text.append", "data": {"text": "退出 StarDive"}}))
        assert s._pending_self_quit_at is not None
        assert not any(e["type"] == "app.quit" for e in ws.sent)
        says = [e["data"] for e in ws.sent if e["type"] == "say"]
        assert says == [{"text": "确定要退出 StarDive 吗？", "kind": "question"}]

        # Stop clears pending self-quit.
        await s.stop()
        assert s._pending_self_quit_at is None
        ws.sent.clear()

        # Typed self-quit -> typed confirmation -> immediate silent app.quit!
        await s.receive(json.dumps({"type": "input.text.append", "data": {"text": "退出你自己"}}))
        ws.sent.clear()
        await s.receive(json.dumps({"type": "input.text.append", "data": {"text": "确认退出"}}))
        assert [e for e in ws.sent if e["type"] == "say"] == []
        quits = [e["data"] for e in ws.sent if e["type"] == "app.quit"]
        assert quits == [{"reason": APP_QUIT_REASON_USER}]

        # Push-to-talk voice path (`listen`) -> confirm -> silent app.quit!
        ws.sent.clear()
        await s.listen(b"", transcript="请退出 StarDive")
        assert s._pending_self_quit_at is not None
        assert not any(e["type"] == "app.quit" for e in ws.sent)
        ws.sent.clear()
        await s.listen(b"", transcript="退出吧")
        assert [e for e in ws.sent if e["type"] == "say"] == []
        assert [e["data"] for e in ws.sent if e["type"] == "app.quit"] == [{"reason": APP_QUIT_REASON_USER}]
        await s.close()

    asyncio.run(run())
