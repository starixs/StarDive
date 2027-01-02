"""End-to-end offline tests for Progress-Driven Bounded Autonomy & Fast-Brain 2048 Strategy Handoff.

Covers:
1. Prompt countdown hiding (no `Turn N of M` / `最后一步` horizon anxiety leaks).
2. Long-horizon 24-step research & production workflow exceeding old 16-step cap with milestone checkpoints.
3. Hub-and-spoke research (revisiting hub after novel VFS notes) allowed vs empty A->B->A oscillation halted.
4. Anti-pseudo-progress defenses: monotonic scroll decay, duplicate/spam internal `note` loop,
   slow-cycle page revisit frequency, and pure-observation (`inspect`/`load_history`) loop vs budget separation.
5. Resource guardrails (token budget & wall-clock timeout) -> graceful Checkpoint Suspend + `"继续"` resume.
6. `Brain.run` early A->B->A oscillation circuit breaker when `max_turns` is configured high (e.g. 40).
7. Fast-brain (`QwenDirectLiveAgent`) typed-text & live-voice handoff of `"帮我玩到2048"` to `merge_2048`
   (strictly preserving ADR 0001 text-only Raixis confirmation and `single_window=True` local execution).
8. `StarDiveRuntime` opt-in `stall_limit` early halt.
"""

from __future__ import annotations

import asyncio
import json
from io import BytesIO

import pytest
from PIL import Image, ImageDraw

import brain_host
from freefall.brain.prompt import build_context
from freefall.config import LIVE_DEFAULT_MAX_STEPS, Config
from freefall.decide.fake import FakeDecider
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import HEADER, Session
from freefall.stardive.adapters.base import ModelSessionAdapter, TurnTelemetry
from freefall.stardive.dsl import ActionCommand
from freefall.stardive.progress import TaskProgress
from freefall.stardive.runtime import ExecReceipt, StarDiveRuntime
from freefall.stardive.vision import ScaledFrame
from freefall.types import Frame
from test_brain import _live


def _distinct_jpeg(page_idx: int, w: int = 640, h: int = 400) -> bytes:
    """Create visually distinct frames whose 32x32 luma grids differ cleanly."""
    im = Image.new("RGB", (w, h), ((page_idx * 47 + 30) % 230, (page_idx * 73 + 50) % 230, (page_idx * 29 + 90) % 230))
    d = ImageDraw.Draw(im)
    x0 = 40 + (page_idx % 6) * 80
    y0 = 40 + ((page_idx // 6) % 4) * 70
    d.rectangle((x0, y0, x0 + 140, y0 + 90), fill=(250, 250, 250))
    d.rectangle((x0 + 20, y0 + 20, x0 + 100, y0 + 60), fill=(20, 20, 20))
    buf = BytesIO()
    im.save(buf, format="JPEG", quality=80)
    return buf.getvalue()


class _ScriptedAdapter(ModelSessionAdapter):
    arch = "realtime_ws"
    model = "qwen3.8-omni-flash-realtime"
    name = "stub:autonomy"

    def __init__(
        self,
        replies: list[str],
        *,
        tokens_per_step: int = 120,
        transcript_on_audio: str = "",
        delay_s: float = 0.0,
    ) -> None:
        super().__init__()
        self._replies = list(replies)
        self.tokens_per_step = tokens_per_step
        self.transcript_on_audio = transcript_on_audio
        self.delay_s = delay_s
        self.open_calls = 0
        self.seen_texts: list[str] = []
        self.seen_tiers: list[str] = []

    async def open(self, system_prompt: str) -> None:
        self.open_calls += 1

    async def stream_turn(self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None):
        if self.delay_s > 0:
            await asyncio.sleep(self.delay_s)
        self.seen_texts.append(user_text)
        self.seen_tiers.append(frame.tier if frame else "none")
        txt = self._replies.pop(0) if self._replies else "done ok\n"
        tel = TurnTelemetry(
            model=self.model,
            arch=self.arch,
            audio_mode="pcm_stream" if audio_pcm else "text",
            raw_text=txt,
            input_tokens=self.tokens_per_step,
            output_tokens=20,
            transcript=self.transcript_on_audio if audio_pcm else "",
        )
        if audio_pcm:
            tel.extra["transcript_received"] = True
        self.last_telemetry = tel
        yield txt


class _SteppingWS:
    """Simulated client WS that pushes a supplied frame sequence after each command."""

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
                            "data": {"results": [{"cmd_id": item["cmd_id"], "ok": True}]},
                        }
                    )
                )
                self._step += 1
                img_bytes = self._frame_factory(self._step, item["line"])
                if img_bytes is not None:
                    sess = self.session

                    def _deliver(img=img_bytes, s=sess) -> None:
                        seq = s.ring.seq + 1
                        s.media(HEADER.pack(1, float(seq), seq) + img)

                    asyncio.get_running_loop().call_soon(_deliver)


def _new_session(ws: _SteppingWS, *, cfg: Config | None = None) -> Session:
    s = ws.session = Session(cfg or Config(provider="fake:scripted", decider="local", stt="none"), ws)
    s.owner = True
    s.mode = "drive"
    s.modes.add("drive")
    s.platform = "macos"
    s.media(HEADER.pack(1, 1.0, 1) + _distinct_jpeg(0))
    return s


# ---------------------------------------------------------------------------
# 1. Prompt countdown hiding (no horizon anxiety leaks)
# ---------------------------------------------------------------------------


def test_prompt_hides_turn_ceiling_from_planner_and_fastbrain(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")
    frame = Frame(seq=1, t=1.0, jpeg=b"x", width=640, height=400, meta={})
    ctx = build_context(
        task="调研五个竞品并输出总结",
        frame=frame,
        turn=5,
        max_turns=6,
        held="none",
        confirmed=[],
        feedback=[],
    )
    assert "Turn 5. Reply with command lines only." in ctx
    assert "Turn 5 of 6" not in ctx
    assert " of 6" not in ctx

    # Fast-brain never injects "最后一步" even on the final action step before ceiling.
    async def run():
        ws = _SteppingWS(lambda step, _line: _distinct_jpeg(step))
        s = _new_session(ws)
        adapter = _ScriptedAdapter([f"click {100 + i * 20} 200\n" for i in range(6)])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, max_steps=5, stall_limit=0.0, milestone_interval=0)
        await agent.start()
        try:
            await agent._run_utterance(None, "连续多步调研测试", text_input=True)
            assert len(adapter.seen_texts) == 5
            assert all("最后一步" not in txt for txt in adapter.seen_texts)
            say_msgs = [m["data"] for m in ws.messages if m.get("type") == "say"]
            assert len(say_msgs) == 1
            assert say_msgs[0].get("kind") == "question"
            assert say_msgs[0].get("options") == ["继续"]
            assert "说「继续」" in say_msgs[0]["text"]
            assert "保存" not in say_msgs[0]["text"]
        finally:
            await agent.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 2. Long-horizon 24-step research workflow (> old 16-step ceiling) + milestones
# ---------------------------------------------------------------------------


def test_long_horizon_24_step_research_workflow_completes_with_milestones(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        ws = _SteppingWS(lambda step, _line: _distinct_jpeg(step))
        s = _new_session(ws)
        s.set_memory("", enabled=False)
        # 22 real research actions + 1 inspect + 1 final done = 24 steps (> old 16 hard limit!)
        replies = [
            f"note 来源 {i + 1} 核心数据：增长 {10 + i}%\nclick {120 + (i % 8) * 90} {150 + (i // 8) * 80}\n"
            for i in range(11)
        ]
        replies.append("inspect\n")  # pure observe step does not steal action steps
        replies.extend(
            f"note 来源 {i + 12} 竞品定价：{99 + i}元\nclick {120 + (i % 8) * 90} {200 + (i // 8) * 80}\n"
            for i in range(11)
        )
        replies.append("done 已完成 22 个来源的调研并整理输出。\n")

        adapter = _ScriptedAdapter(replies)
        # Production default (max_steps=None -> LIVE_DEFAULT_MAX_STEPS=64, milestone_interval=12)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter)
        assert agent.max_steps == LIVE_DEFAULT_MAX_STEPS
        await agent.start()
        try:
            await agent._run_utterance(None, "搜索调研 22 个竞品来源并汇总报告", text_input=True)
            assert agent.stats["stall_halts"] == 0
            assert agent.stats["observe_steps"] == 1
            assert agent.stats["milestones_saved"] >= 1
            assert len(ws.commands) == 22
            assert all("最后一步" not in txt for txt in adapter.seen_texts)
            # Soft milestone notice emitted as non-final live.transcript
            milestones = [
                m["data"] for m in ws.messages if m.get("type") == "live.transcript" and m["data"].get("final") is False
            ]
            assert len(milestones) >= 1 and "进展同步" in milestones[0]["text"]
            assert "第 12 步" in milestones[0]["text"]
            assert "已保存" not in milestones[0]["text"]
            assert "连按两次 Esc 可停止" in milestones[0]["text"]
            say_msgs = [m["data"]["text"] for m in ws.messages if m.get("type") == "say"]
            assert any("已完成 22 个来源" in t for t in say_msgs)
        finally:
            await agent.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 3. Hub-and-spoke research allowed vs empty A -> B -> A oscillation halted
# ---------------------------------------------------------------------------


def test_hub_and_spoke_research_allowed_when_novel_notes_recorded(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        # Page sequence: Hub(0) -> Art1(1) -> Hub(0) -> Art2(2) -> Hub(0) -> Art3(3) -> Hub(0)
        seq_pages = [1, 0, 2, 0, 3, 0]
        ws = _SteppingWS(lambda step, _line: _distinct_jpeg(seq_pages[step - 1] if step - 1 < len(seq_pages) else step))
        s = _new_session(ws)
        replies = [
            "click 200 200\n",  # open Art1(1)
            "note 文章1结论：A产品采用订阅制年付299元\nclick 50 50\n",  # record finding & back to Hub(0) -> legitimate!
            "click 200 300\n",  # open Art2(2)
            "note 文章2结论：B产品按用量计费每千次5元\nclick 50 50\n",  # record finding & back to Hub(0) -> legitimate!
            "click 200 400\n",  # open Art3(3)
            "note 文章3结论：C产品企业版按席位报价\nclick 50 50\n",  # record finding & back to Hub(0) -> legitimate!
            "done 已完成三篇资料对比总结。\n",
        ]
        adapter = _ScriptedAdapter(replies)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, milestone_interval=0)
        await agent.start()
        try:
            await agent._run_utterance(None, "依次点开三篇资料做对比调研", text_input=True)
            assert agent.stats["stall_halts"] == 0
            assert agent.stats["watchdog_fires"] == 0
            say_msgs = [m["data"]["text"] for m in ws.messages if m.get("type") == "say"]
            assert say_msgs == ["已完成三篇资料对比总结。"]
        finally:
            await agent.close()

    asyncio.run(run())


def test_empty_ab_oscillation_keeps_watchdog_full_screen_then_halts_early(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        # Empty A(0) -> B(1) -> A(0) -> B(1) -> A(0) -> B(1) with ZERO notes/artifacts
        ws = _SteppingWS(lambda step, _line: _distinct_jpeg(step % 2))
        s = _new_session(ws)
        replies = ["click 200 200\n", "click 400 200\n"] * 10
        adapter = _ScriptedAdapter(replies)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, max_steps=64, stall_limit=5.0, milestone_interval=0)
        await agent.start()
        try:
            await agent._run_utterance(None, "找到导出报表页面", text_input=True)
            # Must halt far before 64 steps! (step 1->B ok, step 2->A +2 watchdog, step 3->B +2, step 4->A +2=6>=5 halt)
            assert len(adapter.seen_texts) <= 5
            assert agent.stats["watchdog_fires"] >= 1
            assert agent.stats["stall_halts"] == 1
            assert any("[Watchdog]" in txt and "震荡" in txt for txt in adapter.seen_texts)
            assert adapter.seen_tiers[2] == "inspect"
            assert agent.stats["auto_inspect_steps"] == 1
            say_msgs = [m["data"] for m in ws.messages if m.get("type") == "say"]
            assert len(say_msgs) == 1
            assert "停滞" in say_msgs[0]["text"] and "循环" in say_msgs[0]["text"]
            assert "保存" not in say_msgs[0]["text"]
            assert say_msgs[0].get("options") == ["继续"]
        finally:
            await agent.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 4. Anti-pseudo-progress defenses: scroll decay, note spam, page revisit, observe loop
# ---------------------------------------------------------------------------


def test_anti_pseudo_progress_monotonic_scroll_decay_halts_infinite_feed(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        # Every scroll produces a brand new distinct screen (simulating infinite feed)
        ws = _SteppingWS(lambda step, _line: _distinct_jpeg(step))
        s = _new_session(ws)
        adapter = _ScriptedAdapter(["scroll 500 500 0 360\n"] * 25)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, max_steps=64, stall_limit=5.0, milestone_interval=0)
        await agent.start()
        try:
            await agent._run_utterance(None, "往下找目标条目", text_input=True)
            # 12 productive scrolls plus 5 stalled steps. The watchdog gets a full view before pausing.
            assert len(adapter.seen_texts) == 17
            assert adapter.seen_tiers[15] == "inspect"
            assert agent.stats["stall_halts"] == 1
            assert any("[Watchdog]" in t and "连续滚动" in t for t in adapter.seen_texts)
            say_msgs = [m["data"]["text"] for m in ws.messages if m.get("type") == "say"]
            assert len(say_msgs) == 1 and "停滞" in say_msgs[0] and "滚动" in say_msgs[0]
        finally:
            await agent.close()

    asyncio.run(run())


def test_anti_pseudo_progress_duplicate_and_pure_internal_note_loop_halts():
    progress = TaskProgress(stall_limit=5.0)
    assert progress.record_note_output("调研发现：星跃方案支持本地离线推理与实时语音") is True
    # Near-identical / duplicate note must NOT count as novel artifact!
    assert progress.record_note_output("调研发现：星跃方案支持本地离线推理与实时语音！") is False

    # Pure internal loop: 1st novel note after external observation is allowed; subsequent internal steps stall.
    v1 = progress.evaluate_step(verbs=["note"], novel_note_written=True)
    assert v1.progressed is True and v1.stall_score == 0.0

    v2 = progress.evaluate_step(verbs=["note"], novel_note_written=True)
    assert v2.progressed is False and v2.stall_score == pytest.approx(1.5)

    v3 = progress.evaluate_step(verbs=["note"], novel_note_written=False)
    assert v3.progressed is False and v3.stall_score == pytest.approx(3.0)
    assert "[Watchdog]" in v3.watchdog_hint and "笔记" in v3.watchdog_hint

    progress.evaluate_step(verbs=["note"], novel_note_written=False)
    v5 = progress.evaluate_step(verbs=["note"], novel_note_written=False)
    assert v5.should_halt is True and v5.halt_reason == "internal_loop"


def test_anti_pseudo_progress_slow_cycle_page_revisit_and_observe_separation(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")
    # A. Slow-cycle revisit across distinct pages with same page_key returning 3 times
    p = TaskProgress(stall_limit=4.0, max_revisits_without_artifact=3)
    # Build 4 distinct frames where luma differs; revisit page A via longer path
    f0 = _distinct_jpeg(0)
    f1 = _distinct_jpeg(1)
    f2 = _distinct_jpeg(2)
    f3 = _distinct_jpeg(3)
    p.seed_initial_state(f0, page_key=("Chrome", "SearchHub"))
    assert p.evaluate_step(verbs=["click"], before_jpeg=f0, after_jpeg=f1, page_key=("Chrome", "Doc1")).progressed
    assert p.evaluate_step(verbs=["click"], before_jpeg=f1, after_jpeg=f2, page_key=("Chrome", "Doc2")).progressed
    # Return to f0 -> caught as cycle/oscillation immediately (+2.0)!
    v_cyc = p.evaluate_step(verbs=["click"], before_jpeg=f2, after_jpeg=f0, page_key=("Chrome", "SearchHub"))
    assert v_cyc.is_cycle is True and v_cyc.stall_score == pytest.approx(2.0)
    assert (
        p.evaluate_step(verbs=["click"], before_jpeg=f0, after_jpeg=f3, page_key=("Chrome", "Doc3")).progressed is True
    )

    # B. Pure observe steps (`inspect`, `load_history`) do NOT consume action budget,
    #    but >2 consecutive observe steps penalize stall_score!
    async def run_obs():
        ws = _SteppingWS(lambda step, _line: _distinct_jpeg(step))
        s = _new_session(ws)
        # 5 real actions + 3 interspersed `inspect` steps = 8 total steps with max_steps=5 -> ALL succeed!
        replies = [
            "inspect\n",
            "click 150 150\n",
            "inspect\n",
            "click 250 150\n",
            "click 350 150\n",
            "inspect\n",
            "click 450 150\n",
            "done 全部完成\n",
        ]
        adapter = _ScriptedAdapter(replies)
        agent = s.live = QwenDirectLiveAgent(
            s, adapter=adapter, max_steps=5, max_observe_steps=6, stall_limit=5.0, milestone_interval=0
        )
        await agent.start()
        try:
            await agent._run_utterance(None, "仔细看清再点四处", text_input=True)
            assert agent.stats["observe_steps"] == 3
            assert len(ws.commands) == 4
            assert [m["data"]["text"] for m in ws.messages if m.get("type") == "say"] == ["全部完成"]
        finally:
            await agent.close()

    asyncio.run(run_obs())

    # C. Endless consecutive `inspect` triggers pure_observe_loop stall halt!
    async def run_obs_loop():
        ws = _SteppingWS(lambda step, _line: _distinct_jpeg(step))
        s = _new_session(ws)
        adapter = _ScriptedAdapter(["inspect\n"] * 12)
        agent = s.live = QwenDirectLiveAgent(
            s, adapter=adapter, max_steps=20, max_observe_steps=12, stall_limit=4.5, milestone_interval=0
        )
        await agent.start()
        try:
            await agent._run_utterance(None, "看看这个界面", text_input=True)
            # 2 allowed + 3 penalized (4.5 >= 4.5) -> halts at step 5!
            assert len(adapter.seen_texts) == 5
            assert agent.stats["stall_halts"] == 1
            assert any("[Watchdog]" in t and "inspect" in t for t in adapter.seen_texts)
        finally:
            await agent.close()

    asyncio.run(run_obs_loop())

    # D. Multi-command system intercepts (e.g. note + click->scheduled_inspect / done->done_needs_hires_verify)
    #    and bare click `scheduled_inspect` stay exempt from pure_observe_loop, while model `inspect` still counts,
    #    and already-delivered mutating prefix + trailing `skipped_roi_mutated` still evaluates as Case 4 action.
    p_sys = TaskProgress(stall_limit=4.5)
    p_sys.evaluate_step(verbs=["inspect"], receipts=["inspect->scheduled_inspect"], is_pure_observe=True)
    p_sys.evaluate_step(verbs=["inspect"], receipts=["inspect->scheduled_inspect"], is_pure_observe=True)
    assert p_sys.consecutive_obs == 2
    v_note_click = p_sys.evaluate_step(
        verbs=["note", "click"],
        receipts=["note->note_in_session", "click->scheduled_inspect"],
        is_pure_observe=True,
    )
    assert p_sys.consecutive_obs == 0 and v_note_click.stall_delta == 0.0
    v_note_done = p_sys.evaluate_step(
        verbs=["note", "done"],
        receipts=["note->note_in_session", "done->done_needs_hires_verify"],
        is_pure_observe=True,
    )
    assert p_sys.consecutive_obs == 0 and v_note_done.stall_delta == 0.0
    v_bare_click = p_sys.evaluate_step(verbs=["click"], receipts=["scheduled_inspect"], is_pure_observe=True)
    assert p_sys.consecutive_obs == 0 and v_bare_click.stall_delta == 0.0
    v_note_inspect = p_sys.evaluate_step(
        verbs=["note", "inspect"],
        receipts=["note->note_in_session", "inspect->scheduled_inspect"],
        is_pure_observe=True,
    )
    assert p_sys.consecutive_obs == 1 and v_note_inspect.stall_delta == 0.0
    v_bare_inspect = p_sys.evaluate_step(verbs=["inspect"], receipts=["scheduled_inspect"], is_pure_observe=True)
    assert p_sys.consecutive_obs == 2 and v_bare_inspect.stall_delta == 0.0
    # Delivered first click + trailing skipped_roi_mutated must evaluate through Case 4 (not zero-delivery replan):
    v_partial = p_sys.evaluate_step(
        verbs=["click", "click"],
        receipts=["ok", "skipped_roi_mutated"],
        before_jpeg=f0,
        after_jpeg=f1,
        is_pure_observe=False,
    )
    assert not v_partial.is_observe_only and v_partial.progressed is True


# ---------------------------------------------------------------------------
# 5. Resource guardrails (token & wall-clock) -> Checkpoint Suspend + "继续" resume
# ---------------------------------------------------------------------------


def test_token_guardrail_suspends_at_checkpoint_and_resumes_cleanly_on_continue(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        ws = _SteppingWS(lambda step, _line: _distinct_jpeg(step))
        s = _new_session(ws)
        replies = [
            "note 阶段1完成：收集了首批数据\nclick 150 200\n",
            "note 阶段2完成：完成竞品对比\nclick 250 200\n",
            "note 阶段3完成：撰写结论段落\nclick 350 200\n",
            "done 已从断点续跑并完成整份调研报告。\n",
        ]
        # Each step reports 480 + 20 = 500 tokens -> budget 900 triggers suspend right after step 2!
        adapter = _ScriptedAdapter(replies, tokens_per_step=480)
        agent = s.live = QwenDirectLiveAgent(
            s, adapter=adapter, max_steps=64, max_turn_tokens=900, stall_limit=5.0, milestone_interval=0
        )
        await agent.start()
        try:
            await agent._run_utterance(None, "整理竞品调研长报告", text_input=True)
            assert agent.stats["checkpoint_pauses"] == 1
            assert agent._checkpoint_paused is True
            assert agent.context.active_primary_goal_text == "整理竞品调研长报告"
            say_msgs = [m["data"] for m in ws.messages if m.get("type") == "say"]
            assert len(say_msgs) == 1
            assert "资源护栏" in say_msgs[0]["text"]
            assert "保存" not in say_msgs[0]["text"]
            assert say_msgs[0].get("options") == ["继续"]

            # User clicks or says "继续" -> resumes from checkpoint with fresh token budget & preserved PrimaryGoal!
            await agent._run_utterance(None, "继续", text_input=True)
            assert agent._checkpoint_paused is False
            assert agent.context.primary_goal is not None
            assert agent.context.primary_goal.text == "整理竞品调研长报告"
            assert agent.context.primary_goal.status == "done"
            assert any("从上次检查点续跑" in txt for txt in adapter.seen_texts)
            say_texts = [m["data"]["text"] for m in ws.messages if m.get("type") == "say"]
            assert say_texts[-1] == "已从断点续跑并完成整份调研报告。"
        finally:
            await agent.close()

    asyncio.run(run())


def test_wall_clock_guardrail_suspends_cleanly_at_checkpoint(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        ws = _SteppingWS(lambda step, _line: _distinct_jpeg(step))
        s = _new_session(ws)
        adapter = _ScriptedAdapter([f"click {120 + i * 20} 200\n" for i in range(10)], delay_s=0.03)
        agent = s.live = QwenDirectLiveAgent(
            s, adapter=adapter, max_steps=64, max_turn_seconds=0.05, stall_limit=5.0, milestone_interval=0
        )
        await agent.start()
        try:
            await agent._run_utterance(None, "执行长时间调研任务", text_input=True)
            assert len(adapter.seen_texts) <= 3
            assert agent.stats["checkpoint_pauses"] == 1
            assert agent._checkpoint_paused is True
            say_msgs = [m["data"] for m in ws.messages if m.get("type") == "say"]
            assert len(say_msgs) == 1
            assert "为避免超时已暂停" in say_msgs[0]["text"]
            assert "保存" not in say_msgs[0]["text"]
            assert say_msgs[0].get("options") == ["继续"]
        finally:
            await agent.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 6. Brain.run early oscillation circuit breaker for high max_turns (> 10)
# ---------------------------------------------------------------------------


def test_brain_run_early_oscillation_breaker_halts_long_budget_loop():
    script = ["click 200 200\n", "click 300 200\n"] * 20
    brain, planner, backend, _ = _live(
        script,
        decider=FakeDecider({"risk": 0, "step_done": 0.1}),
        max_turns=40,
        max_turns_hard=None,
        early_done_threshold=None,
    )
    W, H = 640, 400
    f0 = Frame(_distinct_jpeg(0, W, H), W, H, 0.0)
    brain.ring.push(f0)
    orig_exec = brain.executor.execute
    tick = 0

    async def exec_osc(cmd, frame):
        nonlocal tick
        res = await orig_exec(cmd, frame)
        tick += 1
        brain.ring.push(Frame(_distinct_jpeg(tick % 2, W, H), W, H, float(tick)))
        return res

    brain.executor.execute = exec_osc
    try:
        result = asyncio.run(brain.run("完成复杂长程任务"))
    finally:
        brain.tasks.close()

    assert result.status == "stuck"
    assert result.stop_detail == "oscillation"
    # Halted far earlier than max_turns=40!
    assert result.turns <= 6
    assert len(planner.calls) <= 6


# ---------------------------------------------------------------------------
# 8. StarDiveRuntime opt-in stall_limit halts loop early
# ---------------------------------------------------------------------------


def test_stardive_runtime_opt_in_stall_limit_halts_empty_loop():
    static_jpg = _distinct_jpeg(0)

    class _StaticEnv:
        async def capture_frame(self, *, tier: str = "cruise") -> ScaledFrame:
            return ScaledFrame(
                jpeg=static_jpg,
                width=640,
                height=400,
                src_width=640,
                src_height=400,
                frame_ts=1.0,
                seq=1,
                tiles=273,
                tier=tier,
            )

        def current_cursor_norm(self):
            return None

        def visible_control_boxes_norm(self):
            return ()

        async def execute(self, cmd: ActionCommand, *, x_norm=None, y_norm=None) -> ExecReceipt:
            return ExecReceipt(ok=True, status="ok")

        def on_stream_event(self, event) -> None:
            return None

    async def run():
        adapter = _ScriptedAdapter(["wait 0\n"] * 20)
        rt = StarDiveRuntime(adapter, _StaticEnv(), max_steps=20, stall_limit=4.0, settle_delay_s=0.0)
        ep = await rt.run_episode(user_text="等待加载完成")
        assert ep.final_status == "stuck"
        assert len(ep.steps) == 4
        assert "停滞" in ep.final_text

    asyncio.run(run())
