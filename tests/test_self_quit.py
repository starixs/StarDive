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
        "StarDive退出",
        "StarDive，请退出",
        "把 StarDive 关掉",
        "把 StarDive 退出",
        "你退出吧",
        "退出 StarDive 了",
        "quit stardive",
        "exit stardive",
        "close stardive",
        "quit yourself",
        "exit yourself",
        "shut down stardive",
        "please quit stardive",
        "StarDive, quit",
        "StarDive, please quit",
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
        "怎么彻底退出 StarDive",
        "怎么把 StarDive 关掉",
        "不要退出 StarDive",
        "不要彻底退出 StarDive",
        "不要把你自己退出",
        "别把 StarDive 关掉",
        "别退出你自己",
        "how to quit StarDive",
        "don't quit StarDive",
        "don't shut down StarDive",
        "don't terminate StarDive",
        "close itself",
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
        "怎么彻底退出 StarDive",
        "怎么把 StarDive 关掉",
        "不要退出 StarDive",
        "不要彻底退出 StarDive",
        "不要把你自己退出",
        "别把 StarDive 关掉",
        "别退出你自己",
        "how to quit StarDive",
        "don't quit StarDive",
        "don't shut down StarDive",
        "don't terminate StarDive",
    ):
        assert is_readonly_intent(phrase) is True, phrase


def test_spoken_decision_quit_phrases_scoped_strictly_to_quit_summary():
    for ok_reply in (
        "确定",
        "确认",
        "确认退出",
        "确定退出",
        "退出吧",
        "退出",
        "退出你自己",
        "退出 StarDive 吧",
        "quit",
        "quit stardive",
    ):
        assert spoken_decision.agrees_with_self_quit(ok_reply, "退出 StarDive") is True, ok_reply
        assert spoken_decision.decide_self_quit_confirmation(ok_reply, "退出 StarDive") is True, ok_reply

    for typed_ok in ("是", "是的", "好", "行", "okay"):
        assert spoken_decision.decide_self_quit_confirmation(typed_ok, "退出 StarDive") is True, typed_ok

    # Quit-specific phrases must NEVER be accepted by global affirmative / agrees_with / decide_confirmation,
    # even when a non-self-quit confirmation summary happens to contain "退出", "quit", or "exit".
    for quit_only in ("确认退出", "确定退出", "退出吧", "退出", "quit", "exit"):
        assert spoken_decision.affirmative(quit_only) is None, quit_only
        for non_quit_summary in (
            "要付款吗？",
            "要删除这个文件吗？",
            "Buy equity $10,000",
            "Acquit invoice #42",
            "向全员发送消息：退出项目组",
            "删除「退出登录脚本.sh」",
            "Send email: I quit?",
        ):
            assert spoken_decision.agrees_with(quit_only, non_quit_summary) is False, (quit_only, non_quit_summary)
            assert spoken_decision.decide_confirmation(quit_only, non_quit_summary) is None, (
                quit_only,
                non_quit_summary,
            )
            assert spoken_decision.agrees_with_self_quit(quit_only, non_quit_summary) is False, (
                quit_only,
                non_quit_summary,
            )
            assert spoken_decision.decide_self_quit_confirmation(quit_only, non_quit_summary) is None, (
                quit_only,
                non_quit_summary,
            )

    for deny_reply in (
        "取消",
        "不退了",
        "别退了",
        "不要退出",
        "别退出",
        "不退出",
        "不要退出 StarDive",
        "不是",
        "算了",
        "don't quit",
        "don't quit StarDive",
    ):
        assert spoken_decision.declined(deny_reply) is True, deny_reply
        assert spoken_decision.decide_confirmation(deny_reply, "退出 StarDive") is False, deny_reply
        assert spoken_decision.decide_self_quit_confirmation(deny_reply, "退出 StarDive") is False, deny_reply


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
                utterance_started_at=agent._pending_confirm.created_at + 1.0,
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

        # Typed self-quit asks confirmation first, bracketed with Working -> Say -> Listening.
        await s.receive(json.dumps({"type": "input.text.append", "data": {"text": "退出 StarDive"}}))
        assert s._pending_self_quit_at is not None
        assert not any(e["type"] == "app.quit" for e in ws.sent)
        says = [e["data"] for e in ws.sent if e["type"] == "say"]
        assert says == [{"text": "确定要退出 StarDive 吗？", "kind": "question"}]
        labels = [e["data"]["label"] for e in ws.sent if e["type"] == "computer.label.updated"]
        assert labels == ["Working", "Listening"]

        # Even when interrupting an active classic task (self.status already "Working"),
        # _reply_say still emits a fresh Working -> Say -> Listening boundary on the wire.
        await s.stop()
        s.status = "Working"
        ws.sent.clear()
        await s.receive(json.dumps({"type": "input.text.append", "data": {"text": "退出 StarDive"}}))
        assert [e["data"]["label"] for e in ws.sent if e["type"] == "computer.label.updated"] == [
            "Working",
            "Listening",
        ]
        assert [e["data"] for e in ws.sent if e["type"] == "say"] == [
            {"text": "确定要退出 StarDive 吗？", "kind": "question"}
        ]

        # Stop clears pending self-quit.
        await s.stop()
        assert s._pending_self_quit_at is None
        ws.sent.clear()

        # Typed self-quit -> typed confirmation -> immediate silent app.quit (no say, no Listening)!
        await s.receive(json.dumps({"type": "input.text.append", "data": {"text": "退出你自己"}}))
        ws.sent.clear()
        await s.receive(json.dumps({"type": "input.text.append", "data": {"text": "确认退出"}}))
        assert [e for e in ws.sent if e["type"] == "say"] == []
        assert [e for e in ws.sent if e["type"] == "computer.label.updated"] == []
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


def test_round1_review_regressions_p0_p1_p2(monkeypatch):
    import brain_host
    from freefall.stardive import context as stardive_context
    from freefall.stardive.arbiter import BargeInArbiter

    brain_host.as_brain_host(monkeypatch, "macos")

    # P2-4: Duplex arbiter immediately interrupts active task on explicit self-quit request.
    arb = BargeInArbiter()
    dec = arb.decide("退出 StarDive", is_busy=True, has_active_goal=True, epoch=1, speech_ts=1.0, frame_ts=1.0)
    assert dec.cancel_inflight_step is True
    assert dec.enqueue_mailbox is False

    # Nit-4: Dynamic prompt injection honors _can_quit_self() and optional context constants.
    monkeypatch.setattr(stardive_context, "SELF_QUIT_PROMPT_COMMAND", "- quit_self (test)", raising=False)
    monkeypatch.setattr(stardive_context, "SELF_QUIT_PROMPT_RULE", "{next_rule}. self-quit rule.\n", raising=False)
    s_yes = _FakeSession(frame=None)
    s_no = _FakeSession(frame=None, capabilities={"live", "seed.direct"})
    ag_yes, _ = _make_agent(s_yes)
    ag_no, _ = _make_agent(s_no)
    assert "quit_self" in ag_yes._effective_base_prompt()
    assert "quit_self" not in ag_no._effective_base_prompt()

    async def run():
        # P0-1: Classic pending confirm.request (payment) MUST NOT be hijacked by spoken/typed self-quit!
        ws = _CapturingWS()
        s = Session(Config(provider="fake:demo", decider="fake", stt="fake:ok"), ws)
        s.owner = True
        s.owner_proof = "c" * 64
        await s.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "platform": "macos",
                "capabilities": ["live", CAP_APP_QUIT],
                "displays": [{"id": 1, "width_pt": 1280, "height_pt": 800, "scale": 1, "origin": [0, 0]}],
            }
        )
        pay_fut = asyncio.get_running_loop().create_future()
        s.pending["c_pay"] = pay_fut
        s._pending_confirms["c_pay"] = "点击「支付 ¥999」"
        ws.sent.clear()
        await s.listen(b"", transcript="退出 StarDive")
        assert pay_fut.done() and pay_fut.result() is False
        assert not s._pending_confirms
        assert s._pending_self_quit_at is not None

        # Stale PTT captured BEFORE prompt was shown cannot confirm self-quit.
        ws.sent.clear()
        await s.listen(b"", transcript="确定", audio_started_at=s._pending_self_quit_at - 1.0)
        assert not any(e["type"] == "app.quit" for e in ws.sent)
        assert s._pending_self_quit_at is not None

        # Typed confirmation now triggers silent app.quit (and never approves payment).
        ws.sent.clear()
        await s.receive(json.dumps({"type": "input.text.append", "data": {"text": "是"}}))
        assert [e["data"] for e in ws.sent if e["type"] == "app.quit"] == [{"reason": APP_QUIT_REASON_USER}]

        # Unrelated Session.start() clears stale _pending_self_quit_at.
        s._pending_self_quit_at = time.monotonic()
        await s.receive(json.dumps({"type": "input.text.append", "data": {"text": "open Safari", "replay": True}}))
        assert s._pending_self_quit_at is None
        await s.close()

        # P1-1 + P1-3 + P2-4:
        # - Non-macOS/Windows platform still emits ZERO buttons/options on self-quit ask.
        # - Confirmed quit never marks prior paused goal as done or records "确定" to task history or emits Listening.
        # - Closing an agent on mic mute preserves Session._pending_self_quit_at for handoff!
        recorded_tasks: list[tuple[str, str]] = []
        s_q = _FakeSession(frame=None, frames_held="password", platform="linux")
        s_q._pending_self_quit_at = None

        async def _rec(title: str, *, outcome: str):
            recorded_tasks.append((title, outcome))

        s_q.record_fastbrain_task = _rec
        agent_q, _ = _make_agent(s_q)
        try:
            agent_q.context.queue_goal("帮我发周报", "paused", source="text")
            await agent_q.run_text_once("退出 StarDive")
            says = [d for k, d in s_q.events if k == "say"]
            assert says == [{"text": "确定要退出 StarDive 吗？", "kind": "question"}]
            assert s_q._pending_self_quit_at is not None
            # Simulate mic-off handoff: stop_stream closes agent without erasing Session._pending_self_quit_at.
            await agent_q.stop_stream()
            assert s_q._pending_self_quit_at is not None
        finally:
            await agent_q.close()

        agent_q2, _ = _make_agent(s_q)
        try:
            agent_q2.context.queue_goal("帮我发周报", "active", source="text")
            agent_q2.context.queue_goal("帮我发周报", "paused", source="text")
            agent_q2.restore_pending_self_quit(s_q._pending_self_quit_at)
            s_q.events.clear()
            s_q.labels.clear()
            await agent_q2.run_text_once("确定")
            assert [d for k, d in s_q.events if k == "app.quit"] == [{"reason": APP_QUIT_REASON_USER}]
            assert [k for k, _ in s_q.events if k in ("say", "live.transcript")] == []
            assert recorded_tasks == []
            assert agent_q2.context.primary_goal is not None
            assert agent_q2.context.primary_goal.status == "paused"
            assert agent_q2.context.primary_goal.text == "帮我发周报"
            assert "Listening" not in s_q.labels
        finally:
            await agent_q2.close()

        # P1-2:
        # 1) Lazy-expiring _pending_confirm clears expired quit_self before native_vad/duplex sees it.
        # 2) Pure-audio confirm_allow works even when frames_held="password" & latest frame is discarded.
        # 3) Synthetic confirm frame never leaks into desktop key/type/open dispatch on unrelated voice turn.
        discarded = Frame(_jpeg_bytes(), 320, 200, 1.0, meta={"display": 1, "discarded": True})
        s_voice = _FakeSession(frame=discarded, frames_held="password")
        ag_v, _ = _make_agent(s_voice, responses=["confirm_allow", "key enter"])
        try:
            ag_v._pending_confirm = ag_v._pending_confirm  # None initially
            await ag_v._request_self_quit_confirmation(text_input=False)
            assert ag_v._pending_confirm is not None
            # Expire -> property lazily returns None.
            ag_v._pending_confirm_state.created_at -= _SELF_QUIT_CONFIRM_TTL_S + 5.0
            assert ag_v._pending_confirm is None

            # Fresh confirm with password frame_held + discarded frame -> confirm_allow STILL quits silently!
            await ag_v._request_self_quit_confirmation(text_input=False)
            s_voice.events.clear()
            await ag_v._run_utterance(
                b"\x01\x00" * 1600,
                "",
                prestreamed_audio=False,
                local_transcript="",
                text_input=False,
                utterance_started_at=ag_v._pending_confirm.created_at + 1.0,
            )
            assert [d for k, d in s_voice.events if k == "app.quit"] == [{"reason": APP_QUIT_REASON_USER}]
            assert [k for k, _ in s_voice.events if k in ("say", "live.transcript")] == []

            # Unrelated model command (`key enter`) on synthetic frame is refused and NEVER calls live_act!
            await ag_v._request_self_quit_confirmation(text_input=False)
            s_voice.events.clear()
            s_voice.live_act_calls.clear()
            await ag_v._run_utterance(
                b"\x01\x00" * 1600,
                "",
                prestreamed_audio=False,
                local_transcript="",
                text_input=False,
                utterance_started_at=ag_v._pending_confirm.created_at + 1.0,
            )
            assert s_voice.live_act_calls == []
            assert not any(k == "app.quit" for k, _ in s_voice.events)
        finally:
            await ag_v.close()

    asyncio.run(run())


def test_round2_review_regressions_p0_p1_p2(monkeypatch):
    import brain_host
    from freefall.live.qwen_duplex import QwenDuplex
    from freefall.live.qwen_native_vad import NativeVoiceTurn, QwenNativeVadDuplex

    brain_host.as_brain_host(monkeypatch, "macos")

    # P2-1: Non-greedy clause-bounded 把/让 in is_readonly_intent never swallows the next positive clause.
    assert is_readonly_intent("不要把那个删了，保存一下") is False
    assert is_readonly_intent("别让微信通知弹出，帮我打开设置") is False
    assert is_readonly_intent("不要把草稿发出去，点保存") is False
    assert is_readonly_intent("不要把 StarDive 关掉") is True
    assert is_readonly_intent("怎么把 StarDive 退出") is True
    # Contrast corrections replacing a negated quit with another app quit remain actionable (not read-only).
    assert is_readonly_intent("不要退出StarDive，退出微信") is False
    assert is_readonly_intent("不要退出Safari，退出微信") is False
    assert is_readonly_intent("don't quit StarDive, quit WeChat") is False
    assert is_readonly_intent("don't quit Safari, quit Chrome") is False
    # Read-only questions, error inquiries, and translations containing quit/exit remain read-only.
    for ro in (
        "只看不动，不要退出StarDive，退出微信",
        "为什么会自动退出",
        "为什么会突然退出",
        "为什么退出报错",
        "解释一下退出码是什么",
        "帮我翻译一下：exit code 1",
        "Why did it quit?",
        "Why did Safari quit unexpectedly?",
        "Why did Chrome exit with code 1?",
        "What does exit mean?",
        "What does terminate do?",
        "Explain what quit does",
        "Translate exit to Chinese",
        "Why does my Mac shut down randomly?",
    ):
        assert is_readonly_intent(ro) is True, ro

    async def run():
        # P0-1: Cancelling mic-off typed self-quit clears both Session._pending_self_quit_at AND
        # _qwen_text_agent._pending_confirm so a subsequent casual "好的" NEVER quits StarDive!
        ws = _CapturingWS()
        s = Session(Config(provider="fake:demo", decider="fake", stt="fake:ok"), ws)
        s.owner = True
        s.owner_proof = "d" * 64
        await s.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "platform": "macos",
                "capabilities": ["live", CAP_APP_QUIT],
                "displays": [{"id": 1, "width_pt": 1280, "height_pt": 800, "scale": 1, "origin": [0, 0]}],
            }
        )
        fake_text_agent, _ = _make_agent(s, responses=["done 好的"])
        s._qwen_text_agent = fake_text_agent
        s._qwen_text_scope = ("qwen:direct", s.mode, s.voice_session_id, s.memory)
        monkeypatch.setattr(s, "_resolve_qwen_text_spec", lambda _p=None: "qwen:direct")
        try:
            await fake_text_agent.run_text_once("退出 StarDive")
            assert s._pending_self_quit_at is not None
            assert fake_text_agent._pending_confirm is not None

            # User explicitly cancels via typed input -> clears both Session and _qwen_text_agent.
            ws.sent.clear()
            await s.receive(json.dumps({"type": "input.text.append", "data": {"text": "不退了"}}))
            assert s._pending_self_quit_at is None
            assert fake_text_agent._pending_confirm is None
            assert any(e["type"] == "say" and "已取消" in e["data"]["text"] for e in ws.sent)

            # Even if _pending_self_quit_at is cleared independently, _pending_confirm getter drops zombie quit_self.
            await fake_text_agent._request_self_quit_confirmation(text_input=True)
            assert fake_text_agent._pending_confirm is not None
            s._pending_self_quit_at = None
            assert fake_text_agent._pending_confirm is None

            # Next casual "好的" MUST NOT emit app.quit.
            ws.sent.clear()
            await fake_text_agent.run_text_once("好的")
            assert not any(e["type"] == "app.quit" for e in ws.sent)
        finally:
            await fake_text_agent.close()
            s._qwen_text_agent = None

        # P2-2 + Nit-2: Session.heard() cleans noise tags, honors stop, enforces stale PTT & strict voice confirm;
        # active _pending_confirms + QwenDirectLiveAgent syncs self-quit onto live agent.
        live_agent, _ = _make_agent(s, responses=["done ok"])
        s.live = live_agent
        try:
            ws.sent.clear()
            await s.heard("[BLANK_AUDIO]")
            assert any(e["type"] == "error" and e["data"]["code"] == "audio" for e in ws.sent)
            assert live_agent._queue.empty()

            # Nit-2: classic _pending_confirms + live QwenDirectLiveAgent -> typed "退出 StarDive" syncs live!
            pay_fut = asyncio.get_running_loop().create_future()
            s.pending["c_pay2"] = pay_fut
            s._pending_confirms["c_pay2"] = "点击「支付」"
            ws.sent.clear()
            await s.receive(json.dumps({"type": "input.text.append", "data": {"text": "退出 StarDive"}}))
            assert pay_fut.done() and pay_fut.result() is False
            assert live_agent._pending_confirm is not None
            assert live_agent._pending_confirm.cmd.verb == "quit_self"

            # Stale speech-fallback clip recorded BEFORE prompt is ignored.
            s._last_talk_started_mono = live_agent._pending_confirm.created_at - 2.0
            await s.heard("确定")
            assert live_agent._queue.empty()
            assert live_agent._pending_confirm is not None

            # Fresh speech-fallback with casual "好的" uses strict voice confirm (never quits!).
            s._last_talk_started_mono = time.monotonic()
            await s.heard("好的")
            assert not live_agent._queue.empty()
            kind, payload = live_agent._queue.get_nowait()
            assert kind == "text" and payload[3] is True  # spoken_fallback=True
            live_agent._cancel_event.clear()
            ws.sent.clear()
            await live_agent._run_utterance(
                None,
                payload[0],
                text_input=True,
                spoken_fallback=True,
                utterance_started_at=payload[4],
            )
            assert not any(e["type"] == "app.quit" for e in ws.sent)

            # Fresh speech-fallback with explicit "确定" DOES quit silently.
            await live_agent._request_self_quit_confirmation(text_input=False)
            s._last_talk_started_mono = time.monotonic()
            await s.heard("确定")
            kind, payload = live_agent._queue.get_nowait()
            live_agent._cancel_event.clear()
            ws.sent.clear()
            await live_agent._run_utterance(
                None,
                payload[0],
                text_input=True,
                spoken_fallback=True,
                utterance_started_at=payload[4],
            )
            assert [e["data"] for e in ws.sent if e["type"] == "app.quit"] == [{"reason": APP_QUIT_REASON_USER}]
        finally:
            await live_agent.close()
            s.live = None
            await s.close()

        # P1-1: Production voice engines (QwenNativeVAD & QwenDuplex) allow audio-only quit_self confirm
        # while frames_held="password" (uploading zero frames) while still enforcing scope_changed & non-confirm blocks!
        good_frame = Frame(_jpeg_bytes(), 320, 200, 1.0, meta={"display": 1, "meta_received": True})
        s_held = _FakeSession(frame=good_frame, frames_held="password")
        ag_h, _ = _make_agent(s_held, responses=["confirm_allow"])
        try:
            await ag_h._request_self_quit_confirmation(text_input=False)
            auth = ag_h._capture_authority()
            assert auth[2] is True  # held_at_start=True
            # Native VAD / Duplex authority check allows audio-only self-quit confirmation while frame_held.
            assert ag_h._authority_block_reason(auth) is None
            # Turn-level action dispatch check STILL enforces frame_held!
            assert ag_h._turn_block_reason(auth) == "frame_held"

            # QwenNativeVadDuplex._can_upload_turn allows audio (frame=None) and strictly forbids video (frame=good_frame).
            nvad = QwenNativeVadDuplex(ag_h, object(), None)
            turn = NativeVoiceTurn(authority=auth, key=(1, "u1"), onset_ts=time.monotonic(), barge_in=False, seq=1)
            turn.audio_only_confirm = True
            turn.permit = type("_P", (), {"can_dispatch_action": lambda self, *_a, **_k: True})()
            assert nvad._can_upload_turn(turn) is True
            assert nvad._can_upload_turn(turn, frame=good_frame) is False

            # QwenDuplex.allowed permits audio and preview() uploads zero frames while quit_self pending.
            ag_h.adapter._ws = None
            dup = QwenDuplex(ag_h, object(), None, None)
            dup.authority = auth
            dup.wire_epoch = 1
            assert dup.allowed(1, 1) is True

            # Scope change is NEVER bypassed even during pending quit_self!
            s_held.mode = "guide"
            assert ag_h._authority_block_reason(auth) == "scope_changed"
            assert nvad._can_upload_turn(turn) is False
            assert dup.allowed(1, 1) is False
        finally:
            await ag_h.close()

        # Rebase guard (#1013/#1017): confirmed self-quit must NOT write dialogue/LTM records or launch distillation.
        s_mem = _FakeSession(frame=good_frame)
        s_mem._client_memory_enabled = True
        ag_mem, _ = _make_agent(s_mem, responses=["confirm_allow"])
        dialogue_calls: list[tuple] = []
        ltm_local_calls: list[tuple] = []
        ltm_distill_calls: list[tuple] = []
        ag_mem.context.queue_dialogue_turn = lambda *a, **k: dialogue_calls.append((a, k))
        ag_mem.context.queue_ltm_local_update = lambda *a, **k: ltm_local_calls.append((a, k))
        ag_mem._schedule_ltm_distillation = lambda *a, **k: ltm_distill_calls.append((a, k))
        try:
            await ag_mem._request_self_quit_confirmation(text_input=True)
            s_mem.events.clear()
            await ag_mem._run_utterance(None, "确定", text_input=True)
            assert [d for t, d in s_mem.events if t == "app.quit"] == [{"reason": APP_QUIT_REASON_USER}]
            assert dialogue_calls == []
            assert ltm_local_calls == []
            assert ltm_distill_calls == []
        finally:
            await ag_mem.close()

        # Round 5 P2-1: synthetic_confirm_frame allows the #1013 `answer` terminal verb without no_frame failure.
        s_ans = _FakeSession(frame=None)
        ag_ans, _ = _make_agent(s_ans, responses=["answer 今天北京晴"])
        try:
            await ag_ans._request_self_quit_confirmation(text_input=False)
            s_ans.events.clear()
            await ag_ans._run_utterance(b"\x00" * 320, "今天北京天气怎么样", text_input=False)
            assert not any(t == "app.quit" for t, _ in s_ans.events)
            assert any(t in ("say", "live.transcript") and "今天北京晴" in d.get("text", "") for t, d in s_ans.events)
            assert not any(t == "error" for t, _ in s_ans.events)
        finally:
            await ag_ans.close()

    asyncio.run(run())


# ------------------------------------------------------------------ Live-Voice Native-VAD Real-Device Regressions


def _make_native_turn(
    agent: QwenDirectLiveAgent,
    *,
    transcript: str = "",
    transcript_partial: str = "",
    deltas: tuple[str, ...] = (),
    audio_only_confirm: bool = False,
    pending_confirm_summary: str = "",
    pending_confirm_verb: str = "",
    created_mono: float | None = None,
    on_before_deltas: Any = None,
):
    from freefall.live.qwen_native_vad import NativeVoiceTurn

    turn = NativeVoiceTurn(
        authority=agent._capture_authority(),
        key=(1, "7"),
        onset_ts=time.monotonic(),
        barge_in=False,
        seq=1,
        created_mono=time.monotonic() if created_mono is None else created_mono,
        transcript=transcript,
        transcript_partial=transcript_partial,
        audio_only_confirm=audio_only_confirm,
        pending_confirm_summary=pending_confirm_summary,
    )
    if hasattr(turn, "pending_confirm_verb"):
        turn.pending_confirm_verb = pending_confirm_verb
    turn.permit = SimpleNamespace(can_dispatch_action=lambda *_a, **_k: True)

    async def _feed():
        if callable(on_before_deltas):
            on_before_deltas(turn)
        for d in deltas:
            await turn.delta_queue.put(d)
        await turn.delta_queue.put(None)
        turn.response_ready.set()

    turn.session_task = asyncio.create_task(_feed())
    return turn


def test_native_vad_self_quit_deterministic_intercept_when_model_emits_bare_done():
    async def run():
        from freefall.live.qwen_native_vad import QwenNativeVadDuplex

        frame = Frame(_jpeg_bytes(), 320, 200, 1.0, meta={"display": 1, "meta_received": True})
        s = _FakeSession(frame=frame)
        agent, _ = _make_agent(s)
        nvad = QwenNativeVadDuplex(agent, SimpleNamespace(), None, enable_transcription=True)
        aborted: list[str] = []

        async def _fake_abort(turn, reason="aborted"):
            aborted.append(reason)
            turn.cancel_event.set()
            turn.stop_tx()
            if turn.session_task is not None:
                await asyncio.gather(turn.session_task, return_exceptions=True)

        nvad.abort_turn = _fake_abort
        agent.native_vad = nvad
        try:
            # 1) Entry-time final transcript "退出你自己" with speculative bare "done" from Qwen.
            turn1 = _make_native_turn(agent, transcript="退出你自己", deltas=("done\n",))
            turn1.raw_frame = frame
            await agent._run_utterance(
                b"\x01\x00" * 1600,
                "",
                local_transcript="",
                text_input=False,
                prestreamed_audio=True,
                native_vad_turn=turn1,
            )
            assert not any(k == "app.quit" for k, _ in s.events)
            assert agent._pending_confirm is not None
            assert agent._pending_confirm.cmd.verb == "quit_self"
            qs = [d for k, d in s.events if k == "live.transcript" and d.get("role") == "agent"]
            assert any(q["text"] == "确定要退出 StarDive 吗？" and q.get("kind") == "question" for q in qs)
            assert aborted

            # 2) Post-stream final transcript arriving during iter_deltas while model streams bare "done".
            agent._pending_confirm = None
            s.events.clear()

            def _set_late_tx(t):
                t.transcript = "退出你自己"

            turn2 = _make_native_turn(agent, transcript="", deltas=("done\n",), on_before_deltas=_set_late_tx)
            turn2.raw_frame = frame
            await agent._run_utterance(
                b"\x01\x00" * 1600,
                "",
                local_transcript="",
                text_input=False,
                prestreamed_audio=True,
                native_vad_turn=turn2,
            )
            assert not any(k == "app.quit" for k, _ in s.events)
            assert agent._pending_confirm is not None
            assert agent._pending_confirm.cmd.verb == "quit_self"
            qs2 = [d for k, d in s.events if k == "live.transcript" and d.get("role") == "agent"]
            assert any(q["text"] == "确定要退出 StarDive 吗？" and q.get("kind") == "question" for q in qs2)

            # 3) Non-self-quit voice phrases ("退出微信", "怎么退出 StarDive") must NOT be intercepted.
            for non_self_quit in ("退出微信", "怎么退出 StarDive", "先保存再退出 StarDive"):
                agent._pending_confirm = None
                s.events.clear()
                t_other = _make_native_turn(agent, transcript=non_self_quit, deltas=("done 好的\n",))
                t_other.raw_frame = frame
                await agent._run_utterance(
                    b"\x01\x00" * 1600,
                    "",
                    local_transcript="",
                    text_input=False,
                    prestreamed_audio=True,
                    native_vad_turn=t_other,
                )
                assert agent._pending_confirm is None, non_self_quit
                assert not any(k == "app.quit" for k, _ in s.events), non_self_quit
        finally:
            agent.native_vad = None
            await agent.close()

    asyncio.run(run())


def test_native_vad_self_quit_confirm_allow_requires_verified_transcript():
    async def run():
        from freefall.live.qwen_native_vad import QwenNativeVadDuplex

        frame = Frame(_jpeg_bytes(), 320, 200, 1.0, meta={"display": 1, "meta_received": True})
        s = _FakeSession(frame=frame)
        agent, _ = _make_agent(s)
        nvad = QwenNativeVadDuplex(agent, SimpleNamespace(), None, enable_transcription=True)

        async def _fake_abort(turn, reason="aborted"):
            turn.cancel_event.set()
            turn.stop_tx()
            if turn.session_task is not None:
                await asyncio.gather(turn.session_task, return_exceptions=True)

        nvad.abort_turn = _fake_abort
        agent.native_vad = nvad
        try:
            await agent._request_self_quit_confirmation(text_input=False)
            assert agent._pending_confirm is not None
            orig_created = agent._pending_confirm.created_at

            # Unverified transcripts (empty noise, filler, partial-only, casual "好的", unrelated) must NEVER quit!
            for bad_tx, bad_partial in (
                ("", ""),
                ("[BLANK_AUDIO]", ""),
                ("嗯", ""),
                ("啊", ""),
                ("", "确定"),
                ("好的", ""),
                ("帮我打开计算器", ""),
                ("确定要退出 StarDive 吗", ""),
            ):
                s.events.clear()
                t = _make_native_turn(
                    agent,
                    transcript=bad_tx,
                    transcript_partial=bad_partial,
                    deltas=("confirm_allow\n",),
                    audio_only_confirm=True,
                    pending_confirm_summary="退出 StarDive",
                    pending_confirm_verb="quit_self",
                    created_mono=orig_created + 1.5,
                )
                await agent._run_utterance(
                    b"\x01\x00" * 1600,
                    "",
                    local_transcript="",
                    text_input=False,
                    prestreamed_audio=True,
                    utterance_started_at=orig_created + 1.5,
                    native_vad_turn=t,
                )
                assert not any(k == "app.quit" for k, _ in s.events), (bad_tx, bad_partial)
                assert agent._pending_confirm is not None, (bad_tx, bad_partial)
                assert agent._pending_confirm.created_at == orig_created
                qs = [d for k, d in s.events if k == "live.transcript" and d.get("role") == "agent"]
                assert any(q["text"] == "确定要退出 StarDive 吗？" and q.get("kind") == "question" for q in qs)

            # Explicit cancellation transcript overrides hallucinated confirm_allow.
            s.events.clear()
            t_cancel = _make_native_turn(
                agent,
                transcript="不退了",
                deltas=("confirm_allow\n",),
                audio_only_confirm=True,
                pending_confirm_summary="退出 StarDive",
                pending_confirm_verb="quit_self",
                created_mono=orig_created + 2.0,
            )
            await agent._run_utterance(
                b"\x01\x00" * 1600,
                "",
                local_transcript="",
                text_input=False,
                prestreamed_audio=True,
                utterance_started_at=orig_created + 2.0,
                native_vad_turn=t_cancel,
            )
            assert not any(k == "app.quit" for k, _ in s.events)
            assert agent._pending_confirm is None
            assert any(k == "live.transcript" and "取消" in d.get("text", "") for k, d in s.events)

            # Genuine explicit affirmative transcripts ("确定", "是的", "嗯，确定", "嗯，是的") DO exit silently!
            for ok_tx in ("确定", "是的", "嗯，确定", "嗯，是的"):
                await agent._request_self_quit_confirmation(text_input=False)
                created = agent._pending_confirm.created_at
                s.events.clear()
                t_ok = _make_native_turn(
                    agent,
                    transcript=ok_tx,
                    deltas=("confirm_allow\n",),
                    audio_only_confirm=True,
                    pending_confirm_summary="退出 StarDive",
                    pending_confirm_verb="quit_self",
                    created_mono=created + 1.5,
                )
                await agent._run_utterance(
                    b"\x01\x00" * 1600,
                    "",
                    local_transcript="",
                    text_input=False,
                    prestreamed_audio=True,
                    utterance_started_at=created + 1.5,
                    native_vad_turn=t_ok,
                )
                assert [d for k, d in s.events if k == "app.quit"] == [{"reason": APP_QUIT_REASON_USER}], ok_tx
                assert [k for k, _ in s.events if k in ("say", "live.transcript")] == [], ok_tx
                assert agent._pending_confirm is None
        finally:
            agent.native_vad = None
            await agent.close()

    asyncio.run(run())


def test_native_vad_self_quit_settle_guard_gate_reset_and_cancelled_turn_preservation():
    async def run():
        from freefall.live.qwen_native_vad import QwenNativeVadDuplex

        frame = Frame(_jpeg_bytes(), 320, 200, 1.0, meta={"display": 1, "meta_received": True})
        s = _FakeSession(frame=frame)
        agent, _ = _make_agent(s)
        nvad = QwenNativeVadDuplex(agent, SimpleNamespace(), None, enable_transcription=True)
        gate_resets = 0
        cand_resets: list[str] = []
        orig_reset_gate = nvad.reset_gate
        orig_reset_cand = nvad.reset_candidate

        def _spy_reset_gate():
            nonlocal gate_resets
            gate_resets += 1
            orig_reset_gate()

        def _spy_reset_cand(reason, **kw):
            cand_resets.append(reason)
            orig_reset_cand(reason, **kw)

        async def _fake_abort(turn, reason="aborted"):
            turn.cancel_event.set()
            turn.stop_tx()
            if turn.session_task is not None:
                await asyncio.gather(turn.session_task, return_exceptions=True)

        nvad.reset_gate = _spy_reset_gate
        nvad.reset_candidate = _spy_reset_cand
        nvad.abort_turn = _fake_abort
        agent.native_vad = nvad
        try:
            # 1) Asking self-quit confirmation resets BOTH local VAD gate and candidate.
            await agent._request_self_quit_confirmation(text_input=False)
            assert gate_resets >= 1
            assert "superseded" in cand_resets
            orig_created = agent._pending_confirm.created_at

            # 2) Trailing audio within 600ms settle window is dropped as stale_confirm without live.activity wipe.
            s.events.clear()
            t_trail = _make_native_turn(
                agent,
                transcript="确定",
                deltas=("confirm_allow\n",),
                audio_only_confirm=True,
                pending_confirm_summary="退出 StarDive",
                pending_confirm_verb="quit_self",
                created_mono=orig_created + 0.2,
            )
            await agent._run_utterance(
                b"\x01\x00" * 1600,
                "",
                local_transcript="",
                text_input=False,
                prestreamed_audio=True,
                utterance_started_at=orig_created + 0.2,
                native_vad_turn=t_trail,
            )
            assert not any(k == "app.quit" for k, _ in s.events)
            assert not any(k == "live.activity" for k, _ in s.events)
            assert agent._pending_confirm is not None
            assert agent._pending_confirm.created_at == orig_created

            # 3) Model obeying prompt and emitting bare `done` on noise keeps pending confirm & re-shows card.
            s.events.clear()
            t_noise_done = _make_native_turn(
                agent,
                transcript="",
                deltas=("done\n",),
                audio_only_confirm=True,
                pending_confirm_summary="退出 StarDive",
                pending_confirm_verb="quit_self",
                created_mono=orig_created + 1.5,
            )
            await agent._run_utterance(
                b"\x01\x00" * 1600,
                "",
                local_transcript="",
                text_input=False,
                prestreamed_audio=True,
                utterance_started_at=orig_created + 1.5,
                native_vad_turn=t_noise_done,
            )
            assert not any(k == "app.quit" for k, _ in s.events)
            assert agent._pending_confirm is not None
            assert agent._pending_confirm.created_at == orig_created
            assert any(
                k == "live.transcript" and d.get("text") == "确定要退出 StarDive 吗？" and d.get("kind") == "question"
                for k, d in s.events
            )

            # 4) Mid-flight transient voice barge-in cancel (reproducing brain.log 10:28:46Z) preserves confirm!
            s.events.clear()

            def _cancel_mid_turn(_t):
                agent._interrupt_reason = "voice_barge_in"
                agent._last_barge_was_stop = False
                agent._cancel_event.set()

            t_cancelled = _make_native_turn(
                agent,
                transcript="",
                deltas=(),
                audio_only_confirm=True,
                pending_confirm_summary="退出 StarDive",
                pending_confirm_verb="quit_self",
                created_mono=orig_created + 2.0,
                on_before_deltas=_cancel_mid_turn,
            )
            agent._cancel_event.clear()
            await agent._run_utterance(
                b"\x01\x00" * 1600,
                "",
                local_transcript="",
                text_input=False,
                prestreamed_audio=True,
                utterance_started_at=orig_created + 2.0,
                native_vad_turn=t_cancelled,
            )
            agent._cancel_event.clear()
            assert not any(k == "app.quit" for k, _ in s.events)
            assert agent._pending_confirm is not None
            assert agent._pending_confirm.created_at == orig_created
            assert any(
                k == "live.transcript" and d.get("text") == "确定要退出 StarDive 吗？" and d.get("kind") == "question"
                for k, d in s.events
            )

            # 5) Explicit stop cancel MUST clear pending confirm and NOT re-prompt.
            s.events.clear()

            def _stop_mid_turn(_t):
                agent._interrupt_reason = "voice_barge_in"
                agent._last_barge_was_stop = True
                agent._cancel_event.set()

            t_stopped = _make_native_turn(
                agent,
                transcript="",
                deltas=(),
                audio_only_confirm=True,
                pending_confirm_summary="退出 StarDive",
                pending_confirm_verb="quit_self",
                created_mono=orig_created + 2.5,
                on_before_deltas=_stop_mid_turn,
            )
            await agent._run_utterance(
                b"\x01\x00" * 1600,
                "",
                local_transcript="",
                text_input=False,
                prestreamed_audio=True,
                utterance_started_at=orig_created + 2.5,
                native_vad_turn=t_stopped,
            )
            agent._cancel_event.clear()
            assert agent._pending_confirm is None
            assert not any(k == "live.transcript" and d.get("text") == "确定要退出 StarDive 吗？" for k, d in s.events)
        finally:
            agent.native_vad = None
            await agent.close()

    asyncio.run(run())


def test_native_vad_waits_for_late_transcript_on_self_quit_confirm():
    async def run():
        from freefall.live.qwen_native_vad import NativeVoiceTurn, QwenNativeVadDuplex
        from freefall.stardive.adapters.qwen_realtime import QwenRealtimeAdapter
        from freefall.stardive.context import ColdMemoryStore, ContextManager

        # 1) read_native_vad_turn with wait_for_transcript_s collects transcription arriving right after response.done,
        #    and strictly ignores stale transcripts belonging to an earlier audio item_id on the same warm WS.
        class _LateTranscriptWS:
            def __init__(self):
                self._msgs = [
                    json.dumps({"type": "input_audio_buffer.committed", "item_id": "item_q1"}),
                    json.dumps(
                        {
                            "type": "conversation.item.input_audio_transcription.completed",
                            "item_id": "item_prev",
                            "transcript": "退出 StarDive",
                        }
                    ),
                    json.dumps({"type": "response.text.delta", "delta": "confirm_allow\n"}),
                    json.dumps({"type": "response.done", "response": {"status": "completed", "usage": {}}}),
                    json.dumps(
                        {
                            "type": "conversation.item.input_audio_transcription.completed",
                            "item_id": "item_q1",
                            "transcript": "确定",
                        }
                    ),
                ]

            async def recv(self):
                if not self._msgs:
                    await asyncio.sleep(5)
                msg = self._msgs.pop(0)
                if "transcription.completed" in msg:
                    await asyncio.sleep(0.02)
                return msg

            async def send(self, _data):
                pass

        adapter = QwenRealtimeAdapter("offline")
        ws_late = _LateTranscriptWS()
        adapter._ws = ws_late
        store = ColdMemoryStore(":memory:")
        ctx = ContextManager("sys", store=store)
        transcripts: list[str] = []
        deltas: list[str] = []
        tel = await adapter.read_native_vad_turn(
            context=ctx,
            prep={
                "ws": ws_late,
                "deleting": set(),
                "sent_snapshot_key": "",
                "sent_live_key": None,
                "urgent_keys": frozenset(),
                "hydrated_recover": False,
                "steering": False,
            },
            on_transcript_completed=lambda tx: transcripts.append(tx),
            on_delta=lambda d: deltas.append(d),
            wait_for_transcript_s=0.45,
        )
        store.close()
        assert not tel.error
        assert "".join(deltas).strip() == "confirm_allow"
        assert transcripts == ["确定"]

        # 2) QwenNativeVadDuplex.run() awaits c.response_ready for quit_self audio_only_confirm when ASR is enabled.
        s = _FakeSession(frame=None)
        agent, _ = _make_agent(s)
        nvad = QwenNativeVadDuplex(agent, SimpleNamespace(), None, enable_transcription=True)
        ran_utterance = False

        async def _spy_run_utterance(*_a, **_k):
            nonlocal ran_utterance
            ran_utterance = True

        agent._run_utterance = _spy_run_utterance
        await agent._request_self_quit_confirmation(text_input=False)
        turn = NativeVoiceTurn(
            authority=agent._capture_authority(),
            key=(1, "8"),
            onset_ts=time.monotonic(),
            barge_in=False,
            seq=1,
            audio_only_confirm=True,
            pending_confirm_summary="退出 StarDive",
        )
        assert hasattr(turn, "pending_confirm_verb")
        turn.pending_confirm_verb = "quit_self"
        turn.permit = SimpleNamespace(can_dispatch_action=lambda *_a, **_k: True)
        gate_ev = asyncio.Event()

        async def _park():
            await gate_ev.wait()
            turn.response_ready.set()

        turn.session_task = asyncio.create_task(_park())
        run_task = asyncio.create_task(nvad.run(turn))
        try:
            await asyncio.sleep(0.03)
            assert not ran_utterance, "run() must await response_ready before entering _run_utterance for quit_self"
            gate_ev.set()
            await asyncio.wait_for(run_task, timeout=2.0)
            assert ran_utterance
        finally:
            gate_ev.set()
            if not run_task.done():
                run_task.cancel()
                await asyncio.gather(run_task, return_exceptions=True)
            await agent.close()

    asyncio.run(run())


def test_round7_review_regressions_p1_and_p2():
    async def run():
        from websockets.exceptions import ConnectionClosedOK

        from freefall.live.qwen_native_vad import NativeVoiceTurn, QwenNativeVadDuplex
        from freefall.stardive.adapters.qwen_realtime import QwenRealtimeAdapter
        from freefall.stardive.context import ColdMemoryStore, ContextManager

        frame = Frame(_jpeg_bytes(), 320, 200, 1.0, meta={"display": 1, "meta_received": True})

        # P1-1: Barge-in during an in-flight noise confirm turn inherits audio_only_confirm + pending_confirm_verb,
        # never leaks screen frames, and awaits response_ready even when _pending_confirm was momentarily cleared.
        s1 = _FakeSession(frame=frame)
        ag1, _ = _make_agent(s1)
        nvad1 = QwenNativeVadDuplex(ag1, SimpleNamespace(), None, enable_transcription=True)
        ag1.native_vad = nvad1
        try:
            await ag1._request_self_quit_confirmation(text_input=False)
            in_flight_pending = ag1._pending_confirm
            assert in_flight_pending is not None
            # Simulate Turn #1 mid-flight: _pending_confirm cleared, _in_flight_self_quit_confirm active.
            ag1._pending_confirm = None
            ag1._in_flight_self_quit_confirm = in_flight_pending
            queued_turns: list[NativeVoiceTurn] = []
            nvad1.put = lambda kind, val: queued_turns.append(val) if kind == "begin" else None
            open_ev = SimpleNamespace(kind="open", utterance_id=9, speech_ts=time.monotonic(), silent_ms=0, pcm16=b"")
            nvad1._handle_gate_events([open_ev], seq=2, ts=1.0)
            assert len(queued_turns) == 1
            barge_turn = queued_turns[0]
            assert barge_turn.audio_only_confirm is True
            assert barge_turn.pending_confirm_verb == "quit_self"
            assert barge_turn.pending_confirm_summary == "退出 StarDive"
            barge_turn.permit = SimpleNamespace(can_dispatch_action=lambda *_a, **_k: True)
            assert nvad1._can_upload_turn(barge_turn, frame=frame) is False
        finally:
            ag1._in_flight_self_quit_confirm = None
            ag1.native_vad = None
            await ag1.close()

        # P1-2: Explicit cancel_tools (even after restore_self_quit_confirm was set!) NEVER resurrects _pending_confirm.
        s2 = _FakeSession(frame=frame)
        ag2, _ = _make_agent(s2)
        nvad2 = QwenNativeVadDuplex(ag2, SimpleNamespace(), None, enable_transcription=True)

        async def _noop_abort(turn, reason="aborted"):
            turn.cancel_event.set()
            turn.stop_tx()
            if turn.session_task is not None:
                await asyncio.gather(turn.session_task, return_exceptions=True)

        nvad2.abort_turn = _noop_abort
        ag2.native_vad = nvad2
        try:
            await ag2._request_self_quit_confirmation(text_input=False)
            created2 = ag2._pending_confirm.created_at
            s2.events.clear()

            def _cancel_tools_mid(_t):
                ag2._interrupt_reason = "cancel_tools"
                ag2._cancel_event.set()

            t_ct = _make_native_turn(
                ag2,
                transcript="",
                deltas=(),
                audio_only_confirm=True,
                pending_confirm_summary="退出 StarDive",
                pending_confirm_verb="quit_self",
                created_mono=created2 + 1.5,
                on_before_deltas=_cancel_tools_mid,
            )
            ag2._cancel_event.clear()
            await ag2._run_utterance(
                b"\x01\x00" * 1600,
                "",
                local_transcript="",
                text_input=False,
                prestreamed_audio=True,
                utterance_started_at=created2 + 1.5,
                native_vad_turn=t_ct,
            )
            ag2._cancel_event.clear()
            assert ag2._pending_confirm is None
            assert not any(k == "live.transcript" and d.get("text") == "确定要退出 StarDive 吗？" for k, d in s2.events)
        finally:
            ag2.native_vad = None
            await ag2.close()

        # P1-3: read_native_vad_turn late-transcript loop retires dead WS on ConnectionClosed, wakes immediately on
        # cancel_event, and blocks stale prior item_id even when max_hot_ws_turns is disabled (None).
        class _ClosingLateWS:
            def __init__(self):
                self._msgs = [
                    json.dumps({"type": "input_audio_buffer.committed", "item_id": "item_c1"}),
                    json.dumps({"type": "response.text.delta", "delta": "confirm_allow\n"}),
                    json.dumps({"type": "response.done", "response": {"status": "completed", "usage": {}}}),
                ]
                self.closed = False

            async def recv(self):
                if self._msgs:
                    return self._msgs.pop(0)
                raise ConnectionClosedOK(None, None)

            async def send(self, _data):
                pass

            async def close(self):
                self.closed = True

        adapter_close = QwenRealtimeAdapter("offline")
        adapter_close.max_hot_ws_turns = None
        ws_close = _ClosingLateWS()
        adapter_close._ws = ws_close
        store3 = ColdMemoryStore(":memory:")
        ctx3 = ContextManager("sys", store=store3)
        try:
            await adapter_close.read_native_vad_turn(
                context=ctx3,
                prep={
                    "ws": ws_close,
                    "deleting": set(),
                    "sent_snapshot_key": "",
                    "sent_live_key": None,
                    "urgent_keys": frozenset(),
                    "hydrated_recover": False,
                    "steering": False,
                },
                wait_for_transcript_s=0.45,
            )
            assert adapter_close._ws is None, "dead WS after late ConnectionClosed must be retired"

            # Cancel wakes immediately (< 0.15s, well below wait_for_transcript_s=2.0s) AND stale item_id from
            # _ws_seen_item_ids is filtered even without max_hot_ws_turns windowing.
            class _SlowCancelWS:
                def __init__(self):
                    self._msgs = [
                        json.dumps(
                            {
                                "type": "conversation.item.input_audio_transcription.completed",
                                "item_id": "old_1",
                                "transcript": "退出 StarDive",
                            }
                        ),
                        json.dumps({"type": "response.text.delta", "delta": "confirm_allow\n"}),
                        json.dumps({"type": "response.done", "response": {"status": "completed", "usage": {}}}),
                    ]

                async def recv(self):
                    if self._msgs:
                        return self._msgs.pop(0)
                    await asyncio.sleep(5)
                    return ""

                async def send(self, _data):
                    pass

                async def close(self):
                    pass

            adapter_cancel = QwenRealtimeAdapter("offline")
            adapter_cancel.max_hot_ws_turns = None
            adapter_cancel._ws_seen_item_ids.add("old_1")
            ws_cancel = _SlowCancelWS()
            adapter_cancel._ws = ws_cancel
            cancel_ev = asyncio.Event()
            tx_seen: list[str] = []

            async def _trigger_cancel():
                await asyncio.sleep(0.03)
                cancel_ev.set()

            c_task = asyncio.create_task(_trigger_cancel())
            t0_cancel = time.monotonic()
            await adapter_cancel.read_native_vad_turn(
                context=ctx3,
                prep={
                    "ws": ws_cancel,
                    "deleting": set(),
                    "sent_snapshot_key": "",
                    "sent_live_key": None,
                    "urgent_keys": frozenset(),
                    "hydrated_recover": False,
                    "steering": False,
                },
                cancel_event=cancel_ev,
                on_transcript_completed=lambda tx: tx_seen.append(tx),
                wait_for_transcript_s=2.0,
            )
            elapsed_cancel = time.monotonic() - t0_cancel
            await c_task
            assert elapsed_cancel < 0.5, f"late-transcript loop failed to wake on cancel ({elapsed_cancel:.2f}s)"
            assert tx_seen == [], "stale prior-turn item_id must be ignored even with max_hot_ws_turns=None"
        finally:
            store3.close()

        # P2-1: Direct voice approval emits app.quit immediately without awaiting slow abort_turn;
        # empty `answer` preserves pending confirm; unauthorized native turn is NOT intercepted;
        # scope_changed blocks direct approval even if audio_only_confirm=False.
        s4 = _FakeSession(frame=frame)
        ag4, _ = _make_agent(s4)
        nvad4 = QwenNativeVadDuplex(ag4, SimpleNamespace(), None, enable_transcription=True)
        abort_gate = asyncio.Event()

        async def _slow_abort(turn, reason="aborted"):
            await abort_gate.wait()
            turn.cancel_event.set()
            turn.stop_tx()

        nvad4.abort_turn = _slow_abort
        ag4.native_vad = nvad4
        try:
            await ag4._request_self_quit_confirmation(text_input=False)
            c4 = ag4._pending_confirm.created_at
            s4.events.clear()
            t_fast_quit = _make_native_turn(
                ag4,
                transcript="确定",
                deltas=("confirm_allow\n",),
                audio_only_confirm=True,
                pending_confirm_summary="退出 StarDive",
                pending_confirm_verb="quit_self",
                created_mono=c4 + 1.5,
            )
            await asyncio.wait_for(
                ag4._run_utterance(
                    b"\x01\x00" * 1600,
                    "",
                    local_transcript="",
                    text_input=False,
                    prestreamed_audio=True,
                    utterance_started_at=c4 + 1.5,
                    native_vad_turn=t_fast_quit,
                ),
                timeout=0.5,
            )
            assert [d for k, d in s4.events if k == "app.quit"] == [{"reason": APP_QUIT_REASON_USER}]
            abort_gate.set()
            await asyncio.gather(*list(nvad4.cleanup), return_exceptions=True)

            # Unauthorized native turn must NEVER trigger self-quit confirmation.
            nvad4.abort_turn = _noop_abort
            ag4._pending_confirm = None
            s4.events.clear()
            t_unauth = _make_native_turn(ag4, transcript="退出你自己", deltas=("done\n",))
            t_unauth.raw_frame = frame
            t_unauth.permit = SimpleNamespace(can_dispatch_action=lambda *_a, **_k: False)
            await ag4._run_utterance(
                b"\x01\x00" * 1600,
                "",
                local_transcript="",
                text_input=False,
                prestreamed_audio=True,
                native_vad_turn=t_unauth,
            )
            assert ag4._pending_confirm is None
            assert not any(k == "app.quit" for k, _ in s4.events)

            # Empty `answer` on noise preserves pending confirm.
            await ag4._request_self_quit_confirmation(text_input=False)
            c4_ans = ag4._pending_confirm.created_at
            s4.events.clear()
            t_empty_ans = _make_native_turn(
                ag4,
                transcript="",
                deltas=("answer\n",),
                audio_only_confirm=True,
                pending_confirm_summary="退出 StarDive",
                pending_confirm_verb="quit_self",
                created_mono=c4_ans + 1.5,
            )
            await ag4._run_utterance(
                b"\x01\x00" * 1600,
                "",
                local_transcript="",
                text_input=False,
                prestreamed_audio=True,
                utterance_started_at=c4_ans + 1.5,
                native_vad_turn=t_empty_ans,
            )
            assert ag4._pending_confirm is not None
            assert ag4._pending_confirm.created_at == c4_ans

            # scope_changed blocks direct approval even when audio_only_confirm=False.
            old_auth = ag4._capture_authority()
            s4.mode = "guide"
            s4.events.clear()
            t_scope = _make_native_turn(
                ag4,
                transcript="确定",
                deltas=("confirm_allow\n",),
                audio_only_confirm=False,
                created_mono=c4_ans + 2.0,
            )
            await ag4._run_utterance(
                b"\x01\x00" * 1600,
                "",
                authority=old_auth,
                local_transcript="",
                text_input=False,
                prestreamed_audio=True,
                utterance_started_at=c4_ans + 2.0,
                native_vad_turn=t_scope,
            )
            assert not any(k == "app.quit" for k, _ in s4.events)
            assert ag4._pending_confirm is None
        finally:
            abort_gate.set()
            ag4.native_vad = None
            await ag4.close()

        # Round 8 P1-1 + P2-1:
        # 1) _effective_pending_confirm honors expiry, Session._pending_self_quit_at=None, and explicit cancel_tools;
        #    _run_native_vad_session bidirectionally downgrades stale audio_only_confirm=True back to False once
        #    quit_self is resolved (and fails closed if frames_held is active).
        s5 = _FakeSession(frame=frame, frames_held="password")
        s5._pending_self_quit_at = None
        ag5, _ = _make_agent(s5)
        nvad5 = QwenNativeVadDuplex(ag5, SimpleNamespace(), None, enable_transcription=True)
        ag5.native_vad = nvad5
        try:
            await ag5._request_self_quit_confirmation(text_input=False)
            assert ag5._is_self_quit_confirm_pending() is True
            pending5 = ag5._pending_confirm
            ag5._in_flight_self_quit_confirm = pending5
            ag5._pending_confirm = None
            # Still pending via _in_flight_self_quit_confirm (and s5._pending_self_quit_at stayed anchored!).
            assert s5._pending_self_quit_at == pending5.created_at
            assert ag5._is_self_quit_confirm_pending() is True

            # Session._clear_pending_self_quit() sets _pending_self_quit_at = None -> immediately invalidates in-flight!
            s5._pending_self_quit_at = None
            assert ag5._effective_pending_confirm() is None
            assert ag5._is_self_quit_confirm_pending() is False

            # Bidirectional downgrade in _run_native_vad_session: a turn opened with audio_only_confirm=True while
            # Turn #1 was declining downgrades to False once Turn #1 finishes, and aborts fail-closed under frame_hold!
            ag5.adapter = QwenRealtimeAdapter("offline")
            turn_down = NativeVoiceTurn(
                authority=ag5._capture_authority(),
                key=(1, "19"),
                onset_ts=time.monotonic(),
                barge_in=True,
                seq=3,
                audio_only_confirm=True,
                pending_confirm_summary="退出 StarDive",
                pending_confirm_verb="quit_self",
            )
            turn_down.permit = SimpleNamespace(can_dispatch_action=lambda *_a, **_k: True)
            await nvad5._run_native_vad_session(turn_down)
            assert turn_down.audio_only_confirm is False
            assert turn_down.pending_confirm_verb == ""
            assert turn_down.cancel_event.is_set() is True
        finally:
            ag5.native_vad = None
            await ag5.close()

        # 2) Round 8 P2-1: retire_late_ws with max_hot_ws_turns=4 leaves _ws=None, _ws_turn_items=[],
        #    _active_voice_source_in_window=False, and has_pinned_voice_goal=False (zero dead-socket residue).
        adapter_win = QwenRealtimeAdapter("offline")
        adapter_win.max_hot_ws_turns = 4
        ws_win = _ClosingLateWS()
        adapter_win._ws = ws_win
        store5 = ColdMemoryStore(":memory:")
        ctx5 = ContextManager("sys", store=store5)
        try:
            await adapter_win.read_native_vad_turn(
                context=ctx5,
                prep={
                    "ws": ws_win,
                    "deleting": set(),
                    "sent_snapshot_key": "snap1",
                    "sent_live_key": None,
                    "urgent_keys": frozenset(),
                    "hydrated_recover": False,
                    "steering": False,
                },
                wait_for_transcript_s=0.45,
            )
            assert adapter_win._ws is None
            assert adapter_win._ws_turn_items == []
            assert adapter_win._ws_seen_item_ids == set()
            assert adapter_win._active_voice_source_in_window is False
            assert adapter_win.has_pinned_voice_goal is False
        finally:
            store5.close()

    asyncio.run(run())
