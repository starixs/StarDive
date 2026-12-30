"""Tests for unified configurable task token limit and removal of fixed step/time caps."""

from __future__ import annotations

import asyncio
import json
import time as real_time
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

import brain_host
from freefall.config import (
    LIVE_DEFAULT_CHECKPOINT_SECONDS,
    LIVE_DEFAULT_CHECKPOINT_TOKENS,
    LIVE_DEFAULT_MAX_SECONDS,
    LIVE_DEFAULT_MAX_STEPS,
    LIVE_DEFAULT_MAX_TOKENS,
    Config,
    load_config,
)
import freefall.live.qwen_direct as qwen_direct_mod
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import HEADER, Session
from freefall.stardive.adapters.base import ModelSessionAdapter, TurnTelemetry


def _distinct_jpeg(page_idx: int, w: int = 640, h: int = 400) -> bytes:
    im = Image.new("RGB", (w, h), ((page_idx * 47 + 30) % 230, (page_idx * 73 + 50) % 230, (page_idx * 29 + 90) % 230))
    d = ImageDraw.Draw(im)
    x0 = 30 + (page_idx % 8) * 65
    y0 = 30 + ((page_idx // 8) % 5) * 60
    d.rectangle((x0, y0, x0 + 110, y0 + 70), fill=(250, 250, 250))
    d.rectangle((x0 + 15, y0 + 15, x0 + 85, y0 + 50), fill=(20, 20, 20))
    buf = BytesIO()
    im.save(buf, format="JPEG", quality=80)
    return buf.getvalue()


class _TokenStepAdapter(ModelSessionAdapter):
    arch = "realtime_ws"
    model = "qwen3.8-omni-flash-realtime"
    name = "stub:token_budget"

    def __init__(
        self,
        replies: list[str],
        *,
        input_tokens: int = 1000,
        output_tokens: int = 50,
        on_step=None,
    ) -> None:
        super().__init__()
        self._replies = list(replies)
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self._on_step = on_step
        self.calls = 0

    async def open(self, system_prompt: str) -> None:
        pass

    async def stream_turn(self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None):
        self.calls += 1
        if self._on_step is not None:
            self._on_step(self.calls)
        txt = self._replies.pop(0) if self._replies else "done 完成\n"
        self.last_telemetry = TurnTelemetry(
            model=self.model,
            arch=self.arch,
            audio_mode="text",
            raw_text=txt,
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
        )
        yield txt


class _SteppingWS:
    def __init__(self, frame_factory) -> None:
        self.messages: list[dict] = []
        self.commands: list[str] = []
        self.session: Session | None = None
        self._frame_factory = frame_factory
        self._step = 0

    async def send(self, raw) -> None:
        msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
        self.messages.append(msg)
        if msg.get("type") == "computer.commands" and self.session is not None:
            for item in (msg.get("data") or {}).get("cmds") or []:
                self.commands.append(item["line"])
                await self.session.receive(
                    json.dumps(
                        {
                            "type": "computer.command.results",
                            "data": {
                                "results": [{"cmd_id": item["cmd_id"], "ok": True, "observed": {"via": "hid-events"}}]
                            },
                        }
                    )
                )
                self._step += 1
                jpeg = self._frame_factory(self._step)
                sess = self.session

                def _deliver(img=jpeg, s=sess) -> None:
                    seq = s.ring.seq + 1
                    s.media(HEADER.pack(1, float(seq), seq) + img)

                asyncio.get_running_loop().call_soon(_deliver)


def _make_session(ws: _SteppingWS, cfg: Config) -> Session:
    s = Session(cfg, ws)
    ws.session = s
    s.owner = True
    s.mode = "drive"
    s.modes.add("drive")
    s.platform = "macos"
    s.capabilities = {"frame.inspect"}
    s.displays = {1: {"id": 1, "width": 640, "height": 400, "x": 0, "y": 0, "scale": 1.0}}
    s.media(HEADER.pack(1, 1.0, 1) + _distinct_jpeg(0))
    return s


def test_default_config_is_unlimited_with_no_fixed_step_time_or_token_cap():
    cfg = Config()
    assert LIVE_DEFAULT_MAX_TOKENS == 0
    assert LIVE_DEFAULT_MAX_STEPS == 0
    assert LIVE_DEFAULT_MAX_SECONDS == 0.0
    assert LIVE_DEFAULT_CHECKPOINT_TOKENS == 0
    assert LIVE_DEFAULT_CHECKPOINT_SECONDS == 0.0
    assert cfg.live_max_tokens == 0
    assert cfg.live_max_steps == 0
    assert cfg.live_max_seconds == 0.0
    assert cfg.live_checkpoint_tokens == 0
    assert cfg.live_checkpoint_seconds == 0.0


def test_cwd_untrusted_config_cannot_override_live_token_or_step_limits(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "stardive.toml").write_text(
        "live_max_tokens = 12345\nlive_max_steps = 9999\nlive_max_seconds = 99999\n",
        encoding="utf-8",
    )
    cfg = load_config()
    assert cfg.live_max_tokens == 0
    assert cfg.live_max_steps == 0
    assert cfg.live_max_seconds == 0.0
    err = capsys.readouterr().err
    assert "live_max_tokens" in err


def test_long_75_step_task_runs_past_old_64_step_and_250k_token_limits_by_default(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        ws = _SteppingWS(_distinct_jpeg)
        s = _make_session(ws, Config(stt="off"))
        replies = [f"note 进展 {i + 1}\nclick {80 + (i % 10) * 50} {80 + ((i // 10) % 5) * 55}\n" for i in range(74)]
        replies.append("done 已完成 74 步长程任务。\n")
        # 75 * 10,050 = 753,750 total tokens (> old 250K cap & > old 64 step cap) completes seamlessly by default
        adapter = _TokenStepAdapter(replies, input_tokens=10_000, output_tokens=50)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, milestone_interval=0)
        assert agent.max_steps == 0
        assert agent.max_turn_seconds == 0.0
        assert agent.max_turn_tokens == 0
        await agent.start()
        try:
            await agent._run_utterance(None, "连续处理 74 步长程整理任务", text_input=True)
            assert len(ws.commands) == 74
            say_texts = [m["data"]["text"] for m in ws.messages if m.get("type") == "say"]
            assert any("已完成 74 步长程任务" in t for t in say_texts)
        finally:
            await agent.close()

    asyncio.run(run())


def test_token_limit_halts_at_configured_budget_and_unlimited_zero_runs_beyond_250k(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run_capped():
        ws = _SteppingWS(_distinct_jpeg)
        s = _make_session(ws, Config(stt="off", live_max_tokens=250_000))
        replies = [f"note 步骤 {i + 1}\nclick {80 + (i % 10) * 50} 150\n" for i in range(10)]
        # Each step consumes 90,000 tokens -> hits 250,000 ceiling after 3 steps (270,000 >= 250,000)
        adapter = _TokenStepAdapter(replies, input_tokens=89_000, output_tokens=1_000)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, milestone_interval=0)
        await agent.start()
        try:
            await agent._run_utterance(None, "高消耗任务", text_input=True)
            assert len(ws.commands) == 3
            say_msgs = [m["data"] for m in ws.messages if m.get("type") == "say"]
            assert len(say_msgs) == 1
            assert "说「继续」" in say_msgs[0]["text"]
            assert "tokens" in say_msgs[0]["text"]
        finally:
            await agent.close()

    async def run_unlimited():
        ws = _SteppingWS(_distinct_jpeg)
        s = _make_session(ws, Config(stt="off", live_max_tokens=0))
        replies = [f"note 步骤 {i + 1}\nclick {80 + (i % 10) * 50} 150\n" for i in range(6)]
        replies.append("done 无限制长任务完成\n")
        # 7 * 90,000 = 630,000 tokens (> 250,000 & > 500,000), completes without stopping
        adapter = _TokenStepAdapter(replies, input_tokens=89_000, output_tokens=1_000)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, milestone_interval=0)
        await agent.start()
        try:
            await agent._run_utterance(None, "无限制测试任务", text_input=True)
            assert len(ws.commands) == 6
            say_texts = [m["data"]["text"] for m in ws.messages if m.get("type") == "say"]
            assert any("无限制长任务完成" in t for t in say_texts)
        finally:
            await agent.close()

    asyncio.run(run_capped())
    asyncio.run(run_unlimited())


def test_unlimited_token_budget_still_halts_real_stuck_loop(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        # Empty A <-> B oscillation without novel notes must still trip stall_limit halt even under Unlimited tokens.
        ws = _SteppingWS(lambda step: _distinct_jpeg(step % 2))
        s = _make_session(ws, Config(stt="off", live_max_tokens=0))
        replies = ["click 200 200\n" if i % 2 == 0 else "click 60 60\n" for i in range(25)]
        adapter = _TokenStepAdapter(replies, input_tokens=5000, output_tokens=50)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, milestone_interval=0)
        await agent.start()
        try:
            await agent._run_utterance(None, "无限额度下往返循环卡死测试", text_input=True)
            assert agent.stats["stall_halts"] == 1
            assert len(ws.commands) < 15
        finally:
            await agent.close()

    asyncio.run(run())


def test_zero_usage_adapter_uses_conservative_token_estimate_unless_unlimited(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run_capped():
        ws = _SteppingWS(_distinct_jpeg)
        # Modest finite cap with an adapter that omits usage telemetry (0/0 tokens per step).
        s = _make_session(ws, Config(stt="off", live_max_tokens=4_000))
        replies = [f"note 进展 {i + 1}\nclick {80 + (i % 8) * 50} 150\n" for i in range(15)]
        adapter = _TokenStepAdapter(replies, input_tokens=0, output_tokens=0)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, milestone_interval=0)
        await agent.start()
        try:
            await agent._run_utterance(None, "无 usage 回报适配器预算兜底测试", text_input=True)
            assert 1 <= len(ws.commands) < 15
            say_msgs = [m["data"] for m in ws.messages if m.get("type") == "say"]
            assert len(say_msgs) == 1
            assert "说「继续」" in say_msgs[0]["text"]
            assert "tokens" in say_msgs[0]["text"]
        finally:
            await agent.close()

    async def run_unlimited():
        ws = _SteppingWS(_distinct_jpeg)
        s = _make_session(ws, Config(stt="off", live_max_tokens=0))
        replies = [f"note 进展 {i + 1}\nclick {80 + (i % 8) * 50} 150\n" for i in range(6)]
        replies.append("done 无 usage 适配器无限制完赛\n")
        adapter = _TokenStepAdapter(replies, input_tokens=0, output_tokens=0)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, milestone_interval=0)
        await agent.start()
        try:
            await agent._run_utterance(None, "无 usage 适配器无限制测试", text_input=True)
            assert len(ws.commands) == 6
            say_texts = [m["data"]["text"] for m in ws.messages if m.get("type") == "say"]
            assert any("无 usage 适配器无限制完赛" in t for t in say_texts)
        finally:
            await agent.close()

    asyncio.run(run_capped())
    asyncio.run(run_unlimited())


def test_animated_screen_halts_repeated_wait_and_repeated_key_loops(monkeypatch):
    """动态画面下反复 wait、同按键或交替动作循环在有限步内熔断，但不误停正常翻页与进度条等待。"""
    from freefall.stardive.progress import TaskProgress

    frames = [_distinct_jpeg(i) for i in range(30)]

    # 1a) 静止画面或循环转圈（A <-> B 震荡）等待在第 5 步触发熔断
    prog_spin = TaskProgress(stall_limit=5.0)
    prog_spin.seed_initial_state(frames[0])
    halted_spin = None
    for i in range(10):
        v = prog_spin.evaluate_step(
            verbs=["wait"],
            receipts=["wait 300->waited(300ms)"],
            before_jpeg=frames[i % 2],
            after_jpeg=frames[(i + 1) % 2],
            had_failure=False,
        )
        if v.should_halt:
            halted_spin = (i + 1, v.halt_reason)
            break
    assert halted_spin == (5, "wait_loop")

    # 1b) 持续推进的新画面（下载/构建进度条）可越过 5 步，但最终在 15 步兜底熔断
    prog_wait = TaskProgress(stall_limit=5.0)
    halted_at = None
    for i in range(20):
        v = prog_wait.evaluate_step(
            verbs=["wait"],
            receipts=["wait 300->waited(300ms)"],
            before_jpeg=frames[i],
            after_jpeg=frames[i + 1],
            had_failure=False,
        )
        if v.should_halt:
            halted_at = (i + 1, v.halt_reason)
            break
    assert halted_at == (15, "wait_loop")

    # 2a) 背景动画下点击同一处且动作未生效（dispatched_no_visual_change），第 6 步快速触发 repeat_action_loop
    prog_bg_click = TaskProgress(stall_limit=5.0)
    halted_bg_click = None
    for i in range(10):
        v = prog_bg_click.evaluate_step(
            verbs=["click"],
            receipts=["click->dispatched_no_visual_change"],
            click_points=[(300, 300)],
            click_frame_size=(640, 400),
            before_jpeg=frames[i],
            after_jpeg=frames[i + 1],
            had_failure=False,
        )
        if v.should_halt:
            halted_bg_click = (i + 1, v.halt_reason)
            break
    assert halted_bg_click == (6, "repeat_action_loop")

    # 2b) 每页画面确实不同时，20 页翻页可顺利完成，无限重复则在 24 步兜底熔断
    prog_key = TaskProgress(stall_limit=5.0)
    halted_key = None
    for i in range(28):
        v = prog_key.evaluate_step(
            verbs=["key"],
            receipts=["key pagedown->ok"],
            before_jpeg=frames[i],
            after_jpeg=frames[i + 1],
            had_failure=False,
        )
        if v.should_halt:
            halted_key = (i + 1, v.halt_reason)
            break
    assert halted_key == (24, "repeat_action_loop")

    # 3) 连续 replan（如 skipped_roi_mutated）不能无限清零，第 10 步触发 replan_loop
    prog_replan = TaskProgress(stall_limit=5.0)
    halted_replan = None
    for i in range(12):
        v = prog_replan.evaluate_step(
            verbs=["click"],
            receipts=["click 100 100->skipped_roi_mutated"],
            before_jpeg=frames[i % len(frames)],
            after_jpeg=frames[(i + 1) % len(frames)],
            had_failure=False,
        )
        if v.should_halt:
            halted_replan = (i + 1, v.halt_reason)
            break
    assert halted_replan == (10, "replan_loop")


def test_normal_20_page_pagination_and_form_filling_do_not_false_stop(monkeypatch):
    """连续翻页 20 页、连点「下一页」20 次、连续填表 10 字段均不得在第 6 步误停。"""
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run_case(replies: list[str], expected_cmds: int, done_marker: str) -> None:
        ws = _SteppingWS(_distinct_jpeg)
        s = _make_session(ws, Config(stt="off", live_max_tokens=0))
        adapter = _TokenStepAdapter(replies, input_tokens=2000, output_tokens=40)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, milestone_interval=0)
        await agent.start()
        try:
            await agent._run_utterance(None, "执行正常多步任务", text_input=True)
            assert agent.stats["stall_halts"] == 0
            assert len(ws.commands) == expected_cmds
            say_texts = [m["data"]["text"] for m in ws.messages if m.get("type") == "say"]
            assert any(done_marker in t for t in say_texts)
        finally:
            await agent.close()

    # 1) 连续 20 次 key pagedown 翻页
    asyncio.run(run_case(["key pagedown\n"] * 20 + ["done 翻完20页\n"], 20, "翻完20页"))
    # 2) 连续 20 次点击同一「下一页」按钮
    asyncio.run(run_case(["click 820 500\n"] * 20 + ["done 点完20页\n"], 20, "点完20页"))
    # 3) 连续填表（10 个不同字段，key tab + type 不同内容交替）
    form_replies: list[str] = []
    for i in range(10):
        form_replies.append(f'type "field-value-{i}"\n')
        form_replies.append("key tab\n")
    form_replies.append("done 填表完成\n")
    asyncio.run(run_case(form_replies, 20, "填表完成"))


def test_alternating_action_loop_halts_in_bounded_steps_under_unlimited_tokens(monkeypatch):
    """两步交替动作（click <-> key escape）即使每帧画面变化也必须在有限步内熔断，不再跑满 300 步。"""
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        ws = _SteppingWS(_distinct_jpeg)
        s = _make_session(ws, Config(stt="off", live_max_tokens=0))
        replies = ["click 500 500\n" if i % 2 == 0 else "key escape\n" for i in range(60)]
        adapter = _TokenStepAdapter(replies, input_tokens=2000, output_tokens=40)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, milestone_interval=0)
        await agent.start()
        try:
            await agent._run_utterance(None, "模拟交替死循环", text_input=True)
            assert agent.stats["stall_halts"] == 1
            assert adapter.calls <= 12
            assert len(ws.commands) <= 12
            say_texts = [m["data"]["text"] for m in ws.messages if m.get("type") == "say"]
            assert any("停滞" in t and "交替" in t for t in say_texts)
        finally:
            await agent.close()

    asyncio.run(run())


def test_unlimited_mode_pauses_at_soft_checkpoint_and_can_resume(monkeypatch):
    """无限制模式（live_max_tokens=0）到达分段软检查点时暂停并弹出继续按钮，确认后可接着执行。"""
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        ws = _SteppingWS(_distinct_jpeg)
        s = _make_session(ws, Config(stt="off", live_max_tokens=0, live_checkpoint_tokens=120_000))
        replies = [f"note 进展 {i + 1}\nclick {80 + (i % 8) * 50} 150\n" for i in range(5)]
        replies.append("done 续跑后完成任务\n")
        # 每步 50,000 tokens -> 3 步达到 150,000 >= 120,000 触发分段软暂停
        adapter = _TokenStepAdapter(replies, input_tokens=49_000, output_tokens=1_000)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, milestone_interval=0)
        await agent.start()
        try:
            await agent._run_utterance(None, "长程整理任务", text_input=True)
            assert len(ws.commands) == 3
            assert agent._checkpoint_paused is True
            say_msgs = [m["data"] for m in ws.messages if m.get("type") == "say"]
            assert any(m.get("options") == ["继续"] for m in say_msgs)
            # 确认继续后完成剩余步骤
            await agent._run_utterance(None, "继续", text_input=True)
            assert len(ws.commands) == 5
            all_says = [m["data"]["text"] for m in ws.messages if m.get("type") == "say"]
            assert any("续跑后完成任务" in t for t in all_says)
        finally:
            await agent.close()

    asyncio.run(run())


def test_default_unlimited_does_not_pause_at_1m_tokens(monkeypatch):
    """Default Unlimited mode (live_max_tokens=0) must never pause at 1M tokens."""
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        ws = _SteppingWS(_distinct_jpeg)
        s = _make_session(ws, Config(stt="off", live_max_tokens=0))
        replies = [f"note 进展 {i + 1}\nclick {80 + (i % 8) * 50} 150\n" for i in range(4)]
        replies.append("done 超过百万Token无暂停完成\n")
        # 5 * 400,000 = 2,000,000 tokens (> 1M) must complete seamlessly with default checkpoint=0.
        adapter = _TokenStepAdapter(replies, input_tokens=399_000, output_tokens=1_000)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, milestone_interval=0)
        assert agent.checkpoint_tokens == 0
        assert agent.checkpoint_seconds == 0.0
        await agent.start()
        try:
            await agent._run_utterance(None, "无限制长程大上下文任务", text_input=True)
            assert len(ws.commands) == 4
            assert agent._checkpoint_paused is False
            assert agent.stats["checkpoint_pauses"] == 0
            say_texts = [m["data"]["text"] for m in ws.messages if m.get("type") == "say"]
            assert any("超过百万Token无暂停完成" in t for t in say_texts)
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("preset_tokens", [0, 1_000_000, 2_000_000, 5_000_000])
def test_default_presets_do_not_trigger_900s_time_pause(monkeypatch, preset_tokens):
    """No preset (0 / 1M / 2M / 5M) may trigger an unadvertised 15-minute (900s) pause by default."""
    brain_host.as_brain_host(monkeypatch, "macos")
    clock = {"now": 1000.0}
    fake_time = SimpleNamespace(
        monotonic=lambda: clock["now"],
        time=real_time.time,
        sleep=real_time.sleep,
        perf_counter=real_time.perf_counter,
    )
    monkeypatch.setattr(qwen_direct_mod, "time", fake_time)

    def _advance_step(_call_idx: int) -> None:
        clock["now"] += 350.0

    async def run():
        ws = _SteppingWS(_distinct_jpeg)
        s = _make_session(ws, Config(stt="off", live_max_tokens=preset_tokens))
        replies = [f"note 进展 {i + 1}\nclick {80 + (i % 8) * 50} 150\n" for i in range(4)]
        replies.append("done 跨越十五分钟无暂停完成\n")
        adapter = _TokenStepAdapter(replies, input_tokens=2_000, output_tokens=100, on_step=_advance_step)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, milestone_interval=0)
        assert agent.checkpoint_seconds == 0.0
        await agent.start()
        try:
            await agent._run_utterance(None, "长耗时整理任务", text_input=True)
            assert len(ws.commands) == 4
            assert agent._checkpoint_paused is False
            assert agent.stats["checkpoint_pauses"] == 0
            say_texts = [m["data"]["text"] for m in ws.messages if m.get("type") == "say"]
            assert any("跨越十五分钟无暂停完成" in t for t in say_texts)
        finally:
            await agent.close()

    asyncio.run(run())


def test_explicit_checkpoint_seconds_pauses_and_resumes(monkeypatch):
    """Explicit positive live_checkpoint_seconds still pauses when max_turn_seconds == 0 and resumes cleanly."""
    brain_host.as_brain_host(monkeypatch, "macos")
    clock = {"now": 1000.0}
    fake_time = SimpleNamespace(
        monotonic=lambda: clock["now"],
        time=real_time.time,
        sleep=real_time.sleep,
        perf_counter=real_time.perf_counter,
    )
    monkeypatch.setattr(qwen_direct_mod, "time", fake_time)

    def _advance_step(_call_idx: int) -> None:
        clock["now"] += 35.0

    async def run():
        ws = _SteppingWS(_distinct_jpeg)
        s = _make_session(ws, Config(stt="off", live_max_seconds=0.0, live_checkpoint_seconds=60.0))
        replies = [f"note 进展 {i + 1}\nclick {80 + (i % 8) * 50} 150\n" for i in range(3)]
        replies.append("done 时间检查点续跑完成\n")
        adapter = _TokenStepAdapter(replies, input_tokens=2_000, output_tokens=100, on_step=_advance_step)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, milestone_interval=0)
        await agent.start()
        try:
            await agent._run_utterance(None, "显式时间分段检查点测试", text_input=True)
            assert len(ws.commands) == 2
            assert agent._checkpoint_paused is True
            assert agent.stats["checkpoint_pauses"] == 1
            say_msgs = [m["data"] for m in ws.messages if m.get("type") == "say"]
            assert any(m.get("options") == ["继续"] for m in say_msgs)
            await agent._run_utterance(None, "继续", text_input=True)
            assert len(ws.commands) == 3
            all_says = [m["data"]["text"] for m in ws.messages if m.get("type") == "say"]
            assert any("时间检查点续跑完成" in t for t in all_says)
        finally:
            await agent.close()

    asyncio.run(run())


def test_cwd_untrusted_config_cannot_override_checkpoint_limits(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "stardive.toml").write_text(
        "live_checkpoint_tokens = 12345\nlive_checkpoint_seconds = 60\n",
        encoding="utf-8",
    )
    cfg = load_config()
    assert cfg.live_checkpoint_tokens == 0
    assert cfg.live_checkpoint_seconds == 0.0
    err = capsys.readouterr().err
    assert "live_checkpoint_tokens" in err
    assert "live_checkpoint_seconds" in err
