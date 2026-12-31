"""End-to-end offline regression tests for the 4 smart-memory & slow-brain improvements:

1. Multi-line Markdown reply channel (`done` / `answer`, `plain_reply`) & 2048 default max_tokens.
2. Media/dialogue separation, 10-turn persistent conversation continuity (`vfs/.dialogue.json`),
   Memory toggle / Clear semantics, secret redaction, and non-disruptive `voice_session_id`.
3. Fast-brain vs slow-brain strong-model routing for read-only QA / analysis / summarization / drafting
   (high-res frame, true multi-turn history, `reasoning_effort="medium"`, Fail-Closed `frame_hold`,
   native VAD post-stream upgrade without double reply, graceful fallback on provider failure).
4. System prompt slimming & on-demand mounting of low-frequency rules (canvas, browse, copy, contact pinyin).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from io import BytesIO
from typing import Any

import pytest
from PIL import Image

import brain_host
from freefall.brain.loop import BrainConfig
from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.providers.ark import ArkProvider
from freefall.providers.base import Message, ProviderError
from freefall.providers.raixis import RaixisProvider
from freefall.server.session import Session
from freefall.stardive.adapters.base import ModelSessionAdapter, TurnTelemetry
from freefall.stardive.adapters.qwen_realtime import QwenRealtimeAdapter
from freefall.stardive.context import (
    DIALOGUE_VFS_PATH,
    ColdMemoryStore,
    ContextManager,
)
from freefall.stardive.dsl import (
    extract_multiline_terminal_text,
    parse_dsl_line,
    plain_reply,
)
from freefall.stardive.slow_brain import (
    is_slow_brain_qa_intent,
    needs_hires_screen_for_qa,
    resolve_slow_brain_provider,
)
from freefall.types import Frame
from test_memory_protocol_convergence import _FakeWS
from test_qwen_native_vad import VOICE, _native_live, _NativeVadPeer, _RecordingClient, _until


def _jpeg(w: int = 1280, h: int = 800, color: tuple[int, int, int] = (232, 236, 240)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def _frame(seq: int = 1, t: float = 10.0, w: int = 1280, h: int = 800) -> Frame:
    return Frame(
        seq=seq,
        t=t,
        jpeg=_jpeg(w, h),
        width=w,
        height=h,
        meta={"display": 1, "scale": 1, "meta_received": True},
    )


class _ScriptedFastAdapter(ModelSessionAdapter):
    arch = "realtime_ws"
    model = "qwen3.8-omni-flash-realtime"
    name = "stub:fast"

    def __init__(self, turns: list[tuple[str, str]]) -> None:
        super().__init__()
        self._turns = list(turns)
        self.calls: list[dict[str, Any]] = []

    async def stream_turn(
        self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None, **_extra
    ):
        self.calls.append(
            {
                "user_text": user_text,
                "dialogue_block": context.recent_dialogue_block(),
                "has_frame": frame is not None,
            }
        )
        text, transcript = self._turns.pop(0) if self._turns else ("done ok\n", "")
        self.last_telemetry = TurnTelemetry(
            model=self.model,
            arch=self.arch,
            audio_mode="pcm_stream" if audio_pcm else "text",
            raw_text=text,
            transcript=transcript,
        )
        if text:
            yield text


class _RecordingWS:
    def __init__(self, *, hires_on_request: bool = False) -> None:
        self.messages: list[dict[str, Any]] = []
        self.session: Session | None = None
        self._hires_on_request = hires_on_request

    async def send(self, raw: str | bytes) -> None:
        msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
        self.messages.append(msg)
        if self._hires_on_request and msg.get("type") == "frame.request" and self.session is not None:
            prev = self.session.ring.newest()
            seq = self.session.ring.seq + 1
            now = (prev.t if prev is not None else 10.0) + 0.05
            self.session.ring.push(_frame(seq=seq, t=now, w=2560, h=1600))

    def replies(self) -> list[str]:
        out: list[str] = []
        for m in self.messages:
            t = m.get("type")
            d = m.get("data") or {}
            if t == "say":
                out.append(str(d.get("text", "")))
            elif t == "live.transcript" and d.get("role") == "agent" and d.get("final", True):
                out.append(str(d.get("text", "")))
        return out


class _FakeSlowProvider:
    supports_images = True

    def __init__(self, reply: str = "", *, chunks: Sequence[str] | None = None, error: Exception | None = None) -> None:
        self.reply = reply
        self.chunks = list(chunks) if chunks is not None else ([reply] if reply else [])
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def stream(
        self,
        messages: list[Message],
        *,
        images: tuple[Frame, ...] = (),
        max_tokens: int = 2400,
        reasoning_effort: str | None = None,
    ):
        self.calls.append(
            {
                "messages": list(messages),
                "images": tuple(images),
                "max_tokens": max_tokens,
                "reasoning_effort": reasoning_effort,
            }
        )
        if self.error is not None:
            raise self.error
        for chunk in self.chunks:
            if chunk:
                yield chunk


def _make_live_client(monkeypatch: pytest.MonkeyPatch) -> _RecordingClient:
    brain_host.as_brain_host(monkeypatch, "macos")
    client = _RecordingClient()
    s = client.session
    s.platform, s.capture_mode, s.target_app = "macos", "screen", None
    s.set_memory("Stated preferences: 中文详细回答", enabled=True)
    return client


# ---------------------------------------------------------------------------
# Cut 1: Multi-line Markdown channel + max_tokens raised to 2048
# ---------------------------------------------------------------------------


def test_default_max_tokens_raised_to_2048():
    assert Config().max_tokens == 2048
    assert BrainConfig().max_tokens == 2048


def test_extract_multiline_terminal_text_for_done_and_answer_without_swallowing_dsl():
    raw_done = "done ## 报错原因分析\n1. 连接池耗尽\n2. 建议调整超时配置：\n```python\ntimeout = 30\n```\n"
    cmd_done = parse_dsl_line(raw_done.splitlines()[0])
    assert cmd_done is not None and cmd_done.verb == "done"
    expanded = extract_multiline_terminal_text(raw_done, cmd_done)
    assert "## 报错原因分析" in expanded
    assert "1. 连接池耗尽" in expanded
    assert "```python\ntimeout = 30\n```" in expanded

    raw_answer = "answer 总结如下：\n- 第一点：内存稳定\n- 第二点：延迟下降\n"
    cmd_answer = parse_dsl_line(raw_answer.splitlines()[0])
    assert cmd_answer is not None and cmd_answer.verb == "answer"
    expanded_ans = extract_multiline_terminal_text(raw_answer, cmd_answer)
    assert "- 第一点：内存稳定" in expanded_ans
    assert "- 第二点：延迟下降" in expanded_ans

    # Chinese prose paragraphs starting with words like "完成"/"打开"/"记录"/"回复"
    # inside a 600-word summary must NOT be mistaken for DSL commands or truncated.
    raw_zh_prose = (
        "done ## 项目阶段总结\n"
        "完成 第一阶段改造后，整体延迟显著下降。\n"
        "打开 监控面板可以看到缓存命中率保持高位。\n"
        "回复 客户反馈也更加及时准确。\n"
        "记录 本次迭代的三个核心改进点如上。\n"
    )
    cmd_zh = parse_dsl_line(raw_zh_prose.splitlines()[0])
    assert cmd_zh is not None
    expanded_zh = extract_multiline_terminal_text(raw_zh_prose, cmd_zh)
    assert "完成 第一阶段改造后" in expanded_zh
    assert "打开 监控面板" in expanded_zh
    assert "回复 客户反馈" in expanded_zh
    assert "记录 本次迭代" in expanded_zh

    # A trailing ASCII DSL action after `done` must stop expansion and never be swallowed into prose.
    raw_mixed = "done 第一行\n第二行说明\nclick 500 500\n"
    cmd_mixed = parse_dsl_line("done 第一行")
    assert cmd_mixed is not None
    expanded_mixed = extract_multiline_terminal_text(raw_mixed, cmd_mixed)
    assert "第二行说明" in expanded_mixed
    assert "click 500 500" not in expanded_mixed


def test_plain_reply_accepts_multiline_markdown_and_rejects_idle_or_bare_code():
    rich_md = "## 诊断结论\n\n原因如下：\n1. 超时过短\n```python\nretry = 3\n```\n"
    assert plain_reply(rich_md) == rich_md.strip()

    assert plain_reply("# idle\n") == ""
    assert plain_reply("```json\n{}\n```") == ""
    assert plain_reply("```click 1200 500```") == ""
    assert plain_reply("click 500 500") == ""


def test_qwen_direct_emits_full_multiline_markdown_from_done_and_answer(tmp_path):
    async def run():
        ws = _RecordingWS()
        s = Session(Config(data_dir=str(tmp_path), stt="none", provider="fake:scripted"), ws)
        ws.session = s
        s.owner = True
        s.platform, s.capture_mode = "macos", "screen"
        s.ring.push(_frame(seq=1, t=10.0))

        markdown_turn_1 = "answer ## 报错排查\n1. 端口被占用\n2. 释放命令：\n```bash\nlsof -i :8080\n```\n"
        markdown_turn_2 = "done ### 补充建议\n- 检查环境变量\n- 重启服务\n"
        adapter = _ScriptedFastAdapter([(markdown_turn_1, ""), (markdown_turn_2, "")])
        agent = QwenDirectLiveAgent(s, adapter=adapter)
        await agent.start()
        try:
            await agent.run_text_once("如何处理这个端口问题")
            await agent.run_text_once("还有补充建议吗")
        finally:
            await agent.close()

        replies = ws.replies()
        assert len(replies) == 2
        assert "## 报错排查" in replies[0]
        assert "```bash\nlsof -i :8080\n```" in replies[0]
        assert "### 补充建议" in replies[1]
        assert "- 重启服务" in replies[1]

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Cut 2: Media/dialogue separation + persistent 10-turn dialogue + voice_session_id
# ---------------------------------------------------------------------------


def test_native_vad_retires_raw_media_while_preserving_dialogue_context(monkeypatch):
    async def run():
        peer = _NativeVadPeer(
            vad_replies=[
                {
                    "transcript": "帮我看看这段报错",
                    "reply": "done 报错原因：\n1. 连接超时\n2. 证书过期\n",
                },
                {
                    "transcript": "第二点再详细说说",
                    "reply": "done 证书过期需要更新 TLS 证书链。\n",
                },
            ]
        )
        async with _native_live(monkeypatch, [peer], client=_make_live_client(monkeypatch)) as (a, client, mic, dial):
            await mic.feed(12, VOICE)
            await _until(lambda: a.turn is not None and a.turn.done())
            assert len(a.context.dialogue_history) == 1
            assert "证书过期" in a.context.dialogue_history[0].assistant_text

            before = len(peer.sent)
            peer._vad_triggered = False
            old_ids = set(a.adapter._ws_turn_items[-1].item_ids)

            await mic.feed(12, VOICE)
            await _until(lambda: a.stats["turns"] == 2 and a.turn.done())

            events = peer.sent[before:]
            audio_idx = next(i for i, e in enumerate(events) if e["type"] == "input_audio_buffer.append")
            deleted_ids = {e["item_id"] for e in events[:audio_idx] if e["type"] == "conversation.item.delete"}
            assert old_ids and old_ids <= deleted_ids

            injected_before_audio = json.dumps(
                [e["item"] for e in events[:audio_idx] if e["type"] == "conversation.item.create"],
                ensure_ascii=False,
            )
            assert "[Recent conversation" in injected_before_audio
            assert "必须以当前最新屏幕画面为准立即执行" in injected_before_audio
            assert "NEVER automatically replay past desktop actions" not in injected_before_audio
            assert "帮我看看这段报错" in injected_before_audio
            assert "证书过期" in injected_before_audio
            assert dial.call_count == 1
            assert len(a.context.dialogue_history) == 2

    asyncio.run(run())


def test_standalone_send_is_complete_and_not_missing_object():
    from freefall.stardive.eou import evaluate_semantic_closure
    from freefall.stardive.intent import voice_clarification

    for phrase in ("发送", "帮我发送", "请发送", "点击发送", "send", "please send"):
        closure = evaluate_semantic_closure(phrase)
        assert closure.tier == "complete", f"{phrase!r} got {closure}"
        assert voice_clarification(phrase) == "", f"{phrase!r} was unexpectedly blocked"

    for incomplete in ("发送给", "帮我发送给", "转发给", "复制到", "please send to"):
        closure = evaluate_semantic_closure(incomplete)
        assert closure.reason == "missing_object", f"{incomplete!r} got {closure}"
        assert voice_clarification(incomplete) == "missing_object"


def test_pre_click_roi_guards_against_premature_zero_action_done(monkeypatch, tmp_path):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        from freefall.stardive.adapters.qwen_realtime import QwenRealtimeAdapter

        class _RoiStubAdapter(_ScriptedFastAdapter, QwenRealtimeAdapter):
            def __init__(self, turns):
                QwenRealtimeAdapter.__init__(self, api_key="test-key", model="test-model")
                self._turns = list(turns)
                self.calls = []
                self._ws = object()

            async def open(self, system_prompt: str = "") -> None:
                return None

            async def close(self, *, abort: bool = False) -> None:
                return None

            async def disconnect_idle(self) -> None:
                return None

        ws = _RecordingWS()

        async def send_with_roi(raw):
            msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
            ws.messages.append(msg)
            s_ref = ws.session
            if s_ref is None:
                return
            if msg.get("type") == "frame.request":
                d = msg.get("data") or {}
                region = d.get("region")
                prev = s_ref.ring.newest()
                seq = max(s_ref.ring.seq, s_ref.roi_ring.seq) + 1
                now = max(s_ref.clock.now(), (prev.t if prev else 10.0)) + 0.05
                f = Frame(
                    seq=seq,
                    t=now,
                    jpeg=_jpeg(1024, 576, (210, 225, 240)),
                    width=1024,
                    height=576,
                    meta={
                        "display": 1,
                        "scale": 2,
                        "meta_received": True,
                        **({"crop_region": region} if region else {}),
                    },
                )
                if region:
                    s_ref.roi_ring.push(f)
                else:
                    s_ref.ring.push(f)
            elif msg.get("type") == "computer.commands":
                for item in (msg.get("data") or {}).get("cmds") or []:
                    now = s_ref.clock.now()
                    s_ref.resolve(item["cmd_id"], {"ok": True, "at": now})
                    seq = s_ref.ring.seq + 1
                    s_ref.ring.push(
                        Frame(
                            seq=seq,
                            t=now + 0.05,
                            jpeg=_jpeg(1152, 640, (190, 210, 230)),
                            width=1152,
                            height=640,
                            meta={"display": 1, "scale": 2, "meta_received": True},
                        )
                    )

        ws.send = send_with_roi
        s = Session(Config(data_dir=str(tmp_path), stt="none", provider="fake:scripted"), ws)
        ws.session = s
        s.owner = True
        s.platform, s.capture_mode = "macos", "screen"
        s.capabilities.update({"frame.inspect", "frame.inspect.region"})
        s.displays = {1: {"id": 1, "x": 0, "y": 0, "w": 1440, "h": 900, "width": 1440, "height": 900, "scale": 2}}
        s.ring.push(
            Frame(
                seq=1,
                t=10.0,
                jpeg=_jpeg(1152, 640),
                width=1152,
                height=640,
                meta={"display": 1, "region": [0, 0, 1440, 900], "scale": 2, "meta_received": True},
            )
        )

        # Step 0: click triggers scheduled_inspect (0 clicks dispatched).
        # Step 1: model falsely emits `done 已发送` -> MUST be intercepted!
        # Step 2: model actually clicks button -> dispatched!
        # Step 3: model emits `done 已发送给孙宏明`.
        adapter = _RoiStubAdapter(
            [
                ("click 793 986\n", ""),
                ("done 已发送\n", ""),
                ("click 500 500\n", ""),
                ("done 已发送给孙宏明\n", ""),
            ]
        )
        agent = QwenDirectLiveAgent(s, adapter=adapter, enable_roi_guard=False)
        await agent.start()
        try:
            await agent.run_text_once("点击发送")
        finally:
            await agent.close()

        assert agent.stats["commands_dispatched"] == 1
        assert len(adapter.calls) == 4
        assert "尚未真正执行任何点击或按键" in adapter.calls[2]["user_text"]
        assert ws.replies() == ["已发送给孙宏明"]
        # Raw click coordinates are NOT recorded in dialogue history to avoid click-repeat paralysis.
        assert len(agent.context.dialogue_history) == 1
        assert all(not a.startswith("click ") for a in agent.context.dialogue_history[0].actions)

    asyncio.run(run())


def test_voice_followup_preserves_spoken_goal_across_multistep_roi_inspect(tmp_path):
    async def run():
        ws = _RecordingWS()
        s = Session(Config(data_dir=str(tmp_path), stt="none", provider="fake:scripted"), ws)
        ws.session = s
        s.owner = True
        s.platform, s.capture_mode = "macos", "screen"
        s.ring.push(_frame(seq=1, t=10.0))

        # Step 0 triggers wait/observe, Step 1 receives the follow-up frame with reminded voice goal.
        adapter = _ScriptedFastAdapter(
            [
                ("wait 10\n", "继续给他发我们在修改了"),
                ("done 已继续发送给李若涵\n", ""),
            ]
        )
        agent = QwenDirectLiveAgent(s, adapter=adapter)
        await agent.start()
        try:
            agent.context.record_dialogue_turn(
                user_text="给李若涵发消息，今天架构不对",
                assistant_text="已发送给李若涵",
                actions=["type 今天架构不对", "key enter"],
                source="voice",
                persist=False,
            )
            await agent._run_utterance(
                b"\x00\x01" * 1600,
                "",
                local_transcript="继续给他发我们在修改了",
                text_input=False,
                skip_fast_lane=True,
            )
        finally:
            await agent.close()

        assert len(adapter.calls) == 2
        assert "[当前用户语音指令：继续给他发我们在修改了]" in adapter.calls[1]["user_text"]
        assert "给李若涵发消息，今天架构不对" in adapter.calls[0]["dialogue_block"]
        assert ws.replies() == ["已继续发送给李若涵"]

    asyncio.run(run())


def test_dialogue_persistence_hydration_secret_redaction_and_memory_controls(tmp_path):
    db_path = tmp_path / "memory.sqlite"
    store1 = ColdMemoryStore(db_path, encrypt=True)
    ctx1 = ContextManager(store=store1, scope_key="user-scope")

    for i in range(1, 13):
        ctx1.record_dialogue_turn(
            user_text=f"第 {i} 轮问题，密钥 sk-1234567890abcdefghijklmnop",
            assistant_text=f"第 {i} 轮回复内容",
            actions=[f"open App{i}"],
            source="voice",
            persist=True,
        )
    # Keeps only the latest 10 turns and redacts secrets.
    assert len(ctx1.dialogue_history) == 10
    assert ctx1.dialogue_history[0].turn_id == 3
    assert "sk-1234567890" not in ctx1.dialogue_history[-1].user_text
    assert store1.read_file(ctx1._prefix + DIALOGUE_VFS_PATH) is not None
    store1.close()

    # Re-open in a fresh ContextManager (simulating app restart / idle disconnect) and hydrate.
    store2 = ColdMemoryStore(db_path, encrypt=True)
    ctx2 = ContextManager(store=store2, scope_key="user-scope")
    assert ctx2.hydrated is True
    assert len(ctx2.dialogue_history) == 10
    assert ctx2.dialogue_history[-1].turn_id == 12
    block = ctx2.recent_dialogue_block()
    assert "第 12 轮回复内容" in block
    assert "sk-1234567890" not in block
    store2.close()

    # Verify live agent Memory OFF suspends dialogue injection & Clear wipes encrypted disk storage.
    async def run_memory_controls():
        s = Session(Config(data_dir=str(tmp_path), stt="none", provider="fake:scripted"), _FakeWS())
        s.owner = True
        s.set_memory("", enabled=True)
        agent = s.live = QwenDirectLiveAgent(s, adapter=QwenRealtimeAdapter("offline"))
        await agent.start()
        try:
            agent.context.queue_dialogue_turn(user_text="上轮提问", assistant_text="上轮回答")
            await agent.context.writes.join()
            assert "上轮回答" in agent.context.recent_dialogue_block()

            # Memory OFF: immediately stops exposing dialogue & clears in-memory turns.
            s.set_memory("", enabled=False)
            await agent.context.writes.join()
            assert agent.context.recent_dialogue_block() == ""
            assert len(agent.context.dialogue_history) == 0

            # Memory ON again: restores persisted dialogue from disk.
            s.set_memory("", enabled=True)
            assert "上轮回答" in agent.context.recent_dialogue_block()

            # Explicit Clear: permanently erases persisted dialogue from disk.
            s.set_memory("", enabled=False, clear=True)
            await agent.context.writes.join()
            assert agent.context.store.read_file(agent.context._prefix + DIALOGUE_VFS_PATH) is None
        finally:
            await agent.close()

    asyncio.run(run_memory_controls())


def test_set_memory_does_not_rotate_voice_session_id_on_additive_recent_task(tmp_path):
    s = Session(Config(data_dir=str(tmp_path), stt="none", provider="fake:scripted"), _FakeWS())
    s.owner = True
    s.set_memory("Stated preferences: 中文回复\nRecent tasks (newest first): 打开飞书", enabled=True)
    sid_initial = s.voice_session_id

    # Appending a newly completed task keeps the voice session continuous across 5s standby reconnects.
    s.set_memory(
        "Stated preferences: 中文回复\nRecent tasks (newest first): 分析构建报错 | 打开飞书",
        enabled=True,
    )
    assert s.voice_session_id == sid_initial

    # Modifying preferences or deleting a remembered task rotates voice_session_id immediately.
    s.set_memory("Stated preferences: 英文回复\nRecent tasks (newest first): 分析构建报错 | 打开飞书", enabled=True)
    assert s.voice_session_id != sid_initial
    sid_after_pref = s.voice_session_id

    s.set_memory("", enabled=False)
    assert s.voice_session_id != sid_after_pref


# ---------------------------------------------------------------------------
# Cut 3: Slow-brain strong-model routing for QA / analysis / summarization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        # Option B ultra-narrow long-form writing / word-count / deep summary / drafting -> strong model
        ("帮我写一个600字的总结", True),
        ("写一篇500字左右的项目复盘", True),
        ("帮我起草一封回复客户的邮件", True),
        ("把上面的会议纪要详细总结一下", True),
        ("帮我深度分析一下这份架构方案", True),
        ("帮我整理一份本周工作周报", True),
        ("Write a 600-word summary of this report", True),
        ("Draft an email replying to the client", True),
        # Everyday short QA, chat, translation & follow-ups -> stay 100% on Qwen realtime
        ("屏幕上有什么", False),
        ("这个报错什么意思", False),
        ("为什么这里一直超时？", False),
        ("把刚才那句话翻译成英文", False),
        ("第二点再说说", False),
        ("现在几点了", False),
        # All desktop actions, follow-up actions, annotations, widgets & confirmations -> stay on Qwen realtime
        ("给李若涵发消息", False),
        ("继续给他发我们在修改了", False),
        ("把600字总结写进右侧备忘录", True),
        ("帮我打开飞书", False),
        ("点击右上角的提交按钮", False),
        ("把这段话发给张三", False),
        ("把保存按钮圈出来", False),
        ("帮我设一个5分钟倒计时", False),
        ("允许", False),
        ("取消", False),
        ("继续", False),
    ],
)
def test_slow_brain_intent_classification_boundaries(query: str, expected: bool):
    assert is_slow_brain_qa_intent(query) is expected


def test_needs_hires_screen_for_qa():
    assert needs_hires_screen_for_qa("帮我看看屏幕上的这段报错") is True
    assert needs_hires_screen_for_qa("帮我写一个600字的总结") is True
    assert needs_hires_screen_for_qa("帮我写一封给客户的感谢信") is False


def test_slow_brain_ignores_mouse_takeover_while_streaming_and_auto_inserts_in_chat(monkeypatch, tmp_path):
    brain_host.as_brain_host(monkeypatch, "macos")
    monkeypatch.delenv("STARDIVE_SLOW_BRAIN", raising=False)

    async def run():
        from freefall.stardive.slow_brain import format_text_for_input_insert, should_auto_insert_slow_reply

        # Newlines must be flattened so chat apps never interpret \n as Enter/Send,
        # and Chinese paragraphs avoid inserting stray ASCII spaces (SafetyGate presses_focus).
        flat = format_text_for_input_insert("## 总结标题\n\n第一段**重点**。\n第二段内容。")
        assert "\n" not in flat and "**" not in flat and "##" not in flat and " " not in flat
        assert flat == "总结标题：第一段重点。第二段内容。"

        assert should_auto_insert_slow_reply("写一个600字的总结", frontmost_app="Feishu") is True
        assert should_auto_insert_slow_reply("写一个600字的总结", frontmost_app="Safari") is False

        ws = _RecordingWS()
        dispatched_lines: list[str] = []

        async def send_and_ack(raw):
            msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
            ws.messages.append(msg)
            s_ref = ws.session
            if s_ref is not None and msg.get("type") == "computer.commands":
                for item in (msg.get("data") or {}).get("cmds") or []:
                    dispatched_lines.append(str(item.get("line", "")))
                    now = s_ref.clock.now()
                    s_ref.resolve(
                        item["cmd_id"],
                        {
                            "ok": True,
                            "at": now,
                            "observed": {"via": "hid-events", "ax_result": "insertion_verified"},
                        },
                    )
                    seq = s_ref.ring.seq + 1
                    post_f = _frame(seq=seq, t=now + 0.05)
                    post_f.meta["meta_received"] = True
                    post_f.meta["captured"] = now + 0.05
                    s_ref.ring.push(post_f)

        ws.send = send_and_ack
        s = Session(Config(data_dir=str(tmp_path), stt="none", provider="fake:scripted"), ws)
        ws.session = s
        s.owner = True
        s.capabilities.add("seed.direct")
        s.platform, s.capture_mode = "macos", "screen"
        s.state = {"frontmost_app": "Feishu"}
        s.ring.push(_frame(seq=1, t=10.0))

        # 1) Normal Feishu turn (no takeover): generates full text and auto-inserts via gated `type`, NEVER sends.
        fast_adapter = _ScriptedFastAdapter([("done should not run\n", "")])
        agent = QwenDirectLiveAgent(
            s,
            adapter=fast_adapter,
            slow_provider=_FakeSlowProvider(reply="## 阶段总结\n\n第一部分内容。\n第二部分完整收尾。"),
        )
        await agent.start()
        try:
            await agent.run_text_once("写一个600字的总结")
        finally:
            await agent.close()

        assert len(ws.replies()) == 1
        assert "已填入当前输入框（未自动发送" in ws.replies()[0]
        assert "第二部分完整收尾。" in ws.replies()[0]
        assert len(dispatched_lines) == 1
        assert dispatched_lines[0].startswith("type ")
        assert "\n" not in dispatched_lines[0]
        assert not any("enter" in ln.lower() or "return" in ln.lower() for ln in dispatched_lines)

        # 2) Mid-stream `computer.input.nack` (mouse move / scroll) MUST NOT abort slow-brain streaming,
        # advances Gate 1 epoch, and skips auto-insert to respect user takeover.
        dispatched_lines.clear()
        ws.messages.clear()

        class _TakeoverDuringStreamProvider:
            supports_images = True

            async def stream(self, messages, *, images=(), max_tokens=2400, reasoning_effort=None):
                yield "## 阶段总结\n\n第一部分内容。"
                await s.receive(json.dumps({"type": "computer.input.nack", "data": {"scope": "input"}}))
                yield "\n第二部分完整收尾。"

        agent_tk = QwenDirectLiveAgent(s, adapter=fast_adapter, slow_provider=_TakeoverDuringStreamProvider())
        s.live = agent_tk
        epoch_before = agent_tk._interrupt_seq
        await agent_tk.start()
        try:
            await agent_tk.run_text_once("写一个600字的总结")
            epoch_after_nack = agent_tk._interrupt_seq
        finally:
            s.live = None
            await agent_tk.close()

        assert epoch_after_nack == epoch_before + 1
        assert len(ws.replies()) == 1
        assert "第二部分完整收尾。" in ws.replies()[0]
        assert dispatched_lines == []

        # 3) In readonly_mode, NEVER auto-insert even when Feishu is frontmost!
        dispatched_lines.clear()
        s.readonly_mode = True
        agent2 = QwenDirectLiveAgent(
            s,
            adapter=_ScriptedFastAdapter([]),
            slow_provider=_FakeSlowProvider(reply="## 只读总结\n内容"),
        )
        await agent2.start()
        try:
            await agent2.run_text_once("写一个600字的总结")
        finally:
            await agent2.close()
        assert dispatched_lines == []

    asyncio.run(run())


def test_text_qa_routes_to_slow_brain_with_hires_frame_history_and_effort(monkeypatch, tmp_path):
    brain_host.as_brain_host(monkeypatch, "macos")
    monkeypatch.delenv("STARDIVE_SLOW_BRAIN", raising=False)

    async def run():
        ws = _RecordingWS(hires_on_request=True)
        s = Session(Config(data_dir=str(tmp_path), stt="none", provider="fake:scripted"), ws)
        ws.session = s
        s.owner = True
        s.platform, s.capture_mode = "macos", "screen"
        s.capabilities.add("frame.inspect")
        s.ring.push(_frame(seq=1, t=10.0, w=1280, h=800))

        fast_adapter = _ScriptedFastAdapter([("click 500 500\ndone 已点击\n", "")])
        slow_reply_md = "## 600字项目架构总结\n\n1. TLS 证书已过期\n2. 建议执行：\n```bash\ncertbot renew\n```"
        slow_provider = _FakeSlowProvider(reply=slow_reply_md)

        agent = QwenDirectLiveAgent(s, adapter=fast_adapter, slow_provider=slow_provider)
        await agent.start()
        try:
            # Seed prior turn so slow brain receives genuine multi-turn history.
            agent.context.record_dialogue_turn(
                user_text="昨天部署完服务还能连",
                assistant_text="好的，如果出现报错可以把日志打开我帮你看。",
                source="text",
                persist=False,
            )
            await agent.run_text_once("帮我写一个600字的总结")

            assert len(slow_provider.calls) == 1
            assert len(fast_adapter.calls) == 0
            call = slow_provider.calls[0]
            assert call["reasoning_effort"] == "low"
            assert call["max_tokens"] >= 2400
            assert len(call["images"]) == 1
            # Upgraded from 1280x800 cruise frame to 2560x1600 high-res inspect frame.
            assert (call["images"][0].width, call["images"][0].height) == (2560, 1600)
            roles = [m.role for m in call["messages"]]
            assert roles == ["system", "user", "assistant", "user"]
            assert "昨天部署完服务还能连" in call["messages"][1].content
            assert agent.stats["slow_brain_turns"] == 1
            assert ws.replies() == [slow_reply_md]

            # Follow-up desktop action runs on fast-brain AND sees the slow-brain answer in dialogue history.
            await agent.run_text_once("点击重启按钮")
            assert len(fast_adapter.calls) == 1
            assert "TLS 证书已过期" in fast_adapter.calls[0]["dialogue_block"]
        finally:
            await agent.close()

    asyncio.run(run())


def test_slow_brain_respects_frame_hold_fail_closed(monkeypatch, tmp_path):
    monkeypatch.delenv("STARDIVE_SLOW_BRAIN", raising=False)

    async def run():
        ws = _RecordingWS()
        s = Session(Config(data_dir=str(tmp_path), stt="none", provider="fake:scripted"), ws)
        ws.session = s
        s.owner = True
        s.platform, s.capture_mode = "macos", "screen"
        s.ring.push(_frame(seq=1, t=10.0))
        s.frames_held = "password"

        fast_adapter = _ScriptedFastAdapter([("done should not run\n", "")])
        slow_provider = _FakeSlowProvider(reply="绝不应泄露的回答")
        agent = QwenDirectLiveAgent(s, adapter=fast_adapter, slow_provider=slow_provider)
        await agent.start()
        try:
            await agent.run_text_once("帮我写一个600字的总结")
        finally:
            await agent.close()

        assert len(slow_provider.calls) == 0
        assert len(fast_adapter.calls) == 0
        assert any("暂停" in r for r in ws.replies())

    asyncio.run(run())


def test_native_vad_longform_streams_partials_and_final_without_double_reply(monkeypatch):
    monkeypatch.delenv("STARDIVE_SLOW_BRAIN", raising=False)

    async def run():
        peer = _NativeVadPeer(
            vad_replies=[
                {
                    "transcript": "帮我写一个600字的总结",
                    "reply": "done 简短的快脑回答\n",
                }
            ]
        )
        chunks = [
            "## 项目总结\n\n第一部分：核心背景与现状梳理，说明本次迭代面临的主要瓶颈与目标。",
            "\n\n第二部分：具体改造方案与线上收益评估，覆盖架构、稳定性与体验优化。",
        ]
        rich_slow_reply = "".join(chunks)
        slow_provider = _FakeSlowProvider(chunks=chunks)

        async with _native_live(monkeypatch, [peer], client=_make_live_client(monkeypatch)) as (a, client, mic, _dial):
            a._slow_provider = slow_provider
            partials: list[str] = []
            finals: list[str] = []
            orig_send = client.session.ws.send

            async def tap_send(raw):
                msg = json.loads(raw) if isinstance(raw, str) else {}
                if msg.get("type") == "live.transcript":
                    d = msg.get("data") or {}
                    if d.get("role") == "agent":
                        if d.get("final") is False:
                            partials.append(str(d.get("text", "")))
                        else:
                            finals.append(str(d.get("text", "")))
                return await orig_send(raw)

            client.session.ws.send = tap_send
            await mic.feed(12, VOICE)
            await _until(lambda: a.turn is not None and a.turn.done())

            assert len(slow_provider.calls) == 1
            assert slow_provider.calls[0]["reasoning_effort"] == "low"
            assert a.stats["slow_brain_turns"] == 1
            # Live typewriter partial updates were streamed before final completion.
            assert len(partials) >= 2
            assert partials[0].startswith("## 项目总结")
            assert partials[-1] == rich_slow_reply
            # Exactly one final reply emitted — the rich slow-brain Markdown answer, NOT the fast stub.
            assert finals == [rich_slow_reply]
            assert client.answers[-1] == rich_slow_reply
            assert len(a.context.dialogue_history) == 1
            assert a.context.dialogue_history[0].assistant_text == rich_slow_reply

    asyncio.run(run())


def test_slow_brain_provider_error_falls_back_cleanly_to_fast_brain(monkeypatch, tmp_path):
    monkeypatch.delenv("STARDIVE_SLOW_BRAIN", raising=False)

    async def run():
        ws = _RecordingWS()
        s = Session(Config(data_dir=str(tmp_path), stt="none", provider="fake:scripted"), ws)
        ws.session = s
        s.owner = True
        s.platform, s.capture_mode = "macos", "screen"
        s.ring.push(_frame(seq=1, t=10.0))

        fast_adapter = _ScriptedFastAdapter([("done 快脑兜底回答\n", "")])
        failing_slow = _FakeSlowProvider(error=ProviderError("upstream 503"))
        agent = QwenDirectLiveAgent(s, adapter=fast_adapter, slow_provider=failing_slow)
        await agent.start()
        try:
            await agent.run_text_once("帮我详细总结一下这份文档")
        finally:
            await agent.close()

        assert len(failing_slow.calls) == 1
        assert len(fast_adapter.calls) == 1
        assert agent.stats["slow_brain_turns"] == 0
        assert ws.replies() == ["快脑兜底回答"]

    asyncio.run(run())


def test_ark_and_raixis_reasoning_effort_default_and_override(monkeypatch):
    seen_payloads: list[dict[str, Any]] = []

    async def fake_stream_responses_once(self, *, payload, **kwargs):
        seen_payloads.append(payload)
        yield "ok"

    monkeypatch.setattr(ArkProvider, "_stream_responses_once", fake_stream_responses_once)

    async def run():
        monkeypatch.setenv("ARK_API_KEY", "sk-test-dummy")
        ark = ArkProvider("doubao-seed-2-2-turbo", Config())
        chunks = [c async for c in ark.responses([{"role": "user", "content": "hi"}], 600)]
        assert chunks == ["ok"]
        chunks2 = [c async for c in ark.responses([{"role": "user", "content": "hi"}], 2048, reasoning_effort="medium")]
        assert chunks2 == ["ok"]

        monkeypatch.setenv("RAIXIS_ACCESS_TOKEN", "tok-test-dummy")
        raixis = RaixisProvider("doubao-seed-2-2-turbo", Config())
        chunks3 = [c async for c in raixis.responses([{"role": "user", "content": "hi"}], 600)]
        assert chunks3 == ["ok"]
        chunks4 = [
            c async for c in raixis.responses([{"role": "user", "content": "hi"}], 2048, reasoning_effort="high")
        ]
        assert chunks4 == ["ok"]

    asyncio.run(run())
    assert [p["reasoning"]["effort"] for p in seen_payloads] == ["minimal", "medium", "minimal", "high"]
    assert [p["max_output_tokens"] for p in seen_payloads] == [600, 2048, 600, 2048]


def test_resolve_slow_brain_provider_enabled_by_default_and_disableable(monkeypatch, tmp_path):
    s = Session(Config(data_dir=str(tmp_path), stt="none", provider="fake:scripted"), _FakeWS())
    dummy = _FakeSlowProvider("ok")
    monkeypatch.delenv("STARDIVE_SLOW_BRAIN", raising=False)
    # Option B narrow long-form mode is enabled by default and cleanly disableable via STARDIVE_SLOW_BRAIN=0.
    assert resolve_slow_brain_provider(s, explicit_provider=dummy) is dummy
    monkeypatch.setenv("STARDIVE_SLOW_BRAIN", "0")
    assert resolve_slow_brain_provider(s, explicit_provider=dummy) is None
    monkeypatch.setenv("STARDIVE_SLOW_BRAIN", "1")
    assert resolve_slow_brain_provider(s, explicit_provider=dummy) is dummy


def test_everyday_short_qa_stays_on_qwen_realtime_under_option_b(monkeypatch, tmp_path):
    monkeypatch.delenv("STARDIVE_SLOW_BRAIN", raising=False)

    async def run():
        ws = _RecordingWS()
        s = Session(Config(data_dir=str(tmp_path), stt="none", provider="fake:scripted"), ws)
        ws.session = s
        s.owner = True
        s.platform, s.capture_mode = "macos", "screen"
        s.ring.push(_frame(seq=1, t=10.0))

        qwen_md = "done ## 千问实时流直接回答\n1. 日常短问答零额外 HTTP 延迟\n2. 保持完整多行 Markdown"
        fast_adapter = _ScriptedFastAdapter([(qwen_md, "")])
        slow_provider = _FakeSlowProvider(reply="不应拦截普通短问答")
        agent = QwenDirectLiveAgent(s, adapter=fast_adapter, slow_provider=slow_provider)
        await agent.start()
        try:
            await agent.run_text_once("这个报错什么意思")
        finally:
            await agent.close()

        assert len(slow_provider.calls) == 0
        assert len(fast_adapter.calls) == 1
        assert agent.stats["slow_brain_turns"] == 0
        assert ws.replies() == ["## 千问实时流直接回答\n1. 日常短问答零额外 HTTP 延迟\n2. 保持完整多行 Markdown"]

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Cut 4: System prompt slimming & on-demand mounting
# ---------------------------------------------------------------------------


def test_prompt_slimmed_by_default_and_mounts_specialized_rules_on_demand(tmp_path):
    s = Session(Config(data_dir=str(tmp_path), stt="none", provider="fake:scripted"), _FakeWS())
    s.platform = "macos"
    agent = QwenDirectLiveAgent(s, adapter=QwenRealtimeAdapter("offline"))

    ordinary = agent._effective_base_prompt(user_hint="帮我打开 Safari 查一下天气")
    assert "- answer TEXT" not in ordinary
    assert "不要刻意压缩成一句话" in ordinary
    assert "发消息防误发与连续承接" in ordinary
    assert "6-24个轮廓点" not in ordinary
    assert "scroll 500 500 0 800" not in ordinary
    assert "copy X Y W H" not in ordinary
    assert "For voice-spoken Chinese person/contact lookup" not in ordinary

    # Blank hint (voice standby before transcript) retains voice contact homophone rule.
    standby = agent._effective_base_prompt(user_hint="")
    assert "For voice-spoken Chinese person/contact lookup" in standby
    assert "6-24个轮廓点" not in standby
    assert "copy X Y W H" not in standby
    # Audio already appended on the standby session must not be cleared simply
    # because an ordinary transcript or a local denial became available.
    for text in ("拒绝", "打开文件", "帮我把"):
        assert agent._effective_base_prompt(user_hint=text, voice_turn=True) == standby
    voice_copy = agent._effective_base_prompt(user_hint="把这张卡片截图", voice_turn=True)
    assert "copy X Y W H" in voice_copy and "For voice-spoken Chinese person/contact lookup" in voice_copy

    # On-demand triggers mount only the relevant rule block.
    canvas_prompt = agent._effective_base_prompt(user_hint="在白板上画一个圆")
    assert "6-24个轮廓点" in canvas_prompt
    assert "copy X Y W H" not in canvas_prompt

    browse_prompt = agent._effective_base_prompt(user_hint="帮我往下滚动逐条审查这份文档")
    assert "scroll 500 500 0 800" in browse_prompt
    assert "6-24个轮廓点" not in browse_prompt

    copy_prompt = agent._effective_base_prompt(user_hint="把这张卡片截图复制到剪贴板")
    assert "copy X Y W H" in copy_prompt
    assert "6-24个轮廓点" not in copy_prompt

    contact_prompt = agent._effective_base_prompt(user_hint="在微信里给王洪波发消息")
    assert "For voice-spoken Chinese person/contact lookup" in contact_prompt

    # Switching frontmost_app must keep system prompt byte-identical to preserve WS KV-cache.
    s.state = {"frontmost_app": "Mail"}
    prompt_mail = agent._effective_base_prompt(user_hint="检查当前画面")
    s.state = {"frontmost_app": "Notes"}
    prompt_notes = agent._effective_base_prompt(user_hint="检查当前画面")
    assert prompt_mail == prompt_notes
