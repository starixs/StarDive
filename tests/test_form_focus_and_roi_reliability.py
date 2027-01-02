"""Regression tests for multi-field form focus guards, ROI recovery, and no-change done veto.

Covers the sanitized failure patterns observed in mail-composition traces:
1. Typing body text directly behind a selected contact chip while focus remains in a recipient field
   (turn=7 pattern: type -> click autocomplete -> type body inside sticky top-left ROI).
2. Declaring `done` immediately after `click->dispatched_no_visual_change` (turn=5 pattern).
3. Slow-brain long-form auto-insert attempting to dump prose into a recipient/subject/search/button focus.
4. Near-echo full-screen click coordinates inside an offset ROI crop.
5. Sticky ROI auto-resetting when an in-ROI click opens a new window/dialog (`ax_focus.context` change).
"""

from __future__ import annotations

import asyncio
import json
from io import BytesIO

from PIL import Image, ImageDraw

from freefall.agent_trace import format_agent_trace, sanitize_agent_trace_line
from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent, _is_roi_fullscreen_coord_echo
from freefall.server.session import HEADER, Session
from freefall.stardive.adapters.qwen_realtime import QwenRealtimeAdapter, _WsTurn
from freefall.stardive.context import DialogueExchange
from freefall.stardive.dsl import ActionCommand
from freefall.stardive.focus_policy import (
    classify_ax_focus,
    describe_crop_region_zh,
    format_ax_focus_note,
    is_analysis_or_meta_query,
    is_calculator_compute_goal,
    is_user_meta_complaint_to_ai,
    looks_like_ai_meta_reply,
    looks_like_calculator_word_function_type,
    looks_like_email_body_text,
    should_block_type_in_recipient_field,
)
from freefall.stardive.progress import TaskProgress
from freefall.stardive.slow_brain import is_slow_brain_qa_intent, should_auto_insert_slow_reply


def _jpeg_bytes(img: Image.Image, *, quality: int = 85) -> bytes:
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def _solid_frame(color: tuple[int, int, int], size: tuple[int, int] = (1024, 640)) -> bytes:
    img = Image.new("RGB", size, color)
    draw = ImageDraw.Draw(img)
    for x in range(0, size[0], 64):
        draw.line([(x, 0), (x, size[1])], fill=(color[0] ^ 18, color[1] ^ 12, color[2] ^ 24), width=1)
    return _jpeg_bytes(img)


class _ScriptedRealtimeAdapter(QwenRealtimeAdapter):
    def __init__(self, replies: list[str]) -> None:
        super().__init__(api_key="test")
        self._ws = object()
        self._replies = list(replies)
        self.texts: list[str] = []
        self.crop_regions: list[tuple[float, float, float, float] | None] = []

    async def stream_turn(self, context, frame, user_text="", **kwargs):  # type: ignore[override]
        self.texts.append(user_text)
        self.crop_regions.append(getattr(frame, "crop_region", None))
        self._ws_turn_items.append(_WsTurn(item_ids=[f"item_{len(self._ws_turn_items)}"]))
        reply = self._replies.pop(0) if self._replies else "done 已完成\n"
        for ln in reply.splitlines(keepends=True):
            yield ln


# ---------------------------------------------------------------------------
# 1. Pure focus_policy classification & sanitization tests
# ---------------------------------------------------------------------------


def test_focus_policy_classifies_recipient_subject_search_and_avoids_chat_false_positives():
    # Recipient / address fields
    for ax in (
        {"role": "AXTextField", "title": "收件人"},
        {"role": "AXTextField", "title": "收件人:"},
        {"role": "AXComboBox", "title": "抄送"},
        {"role": "AXTextField", "title": "To"},
        {"role": "AXTextField", "title": "To:"},
        {"role": "AXTextField", "title": "Cc field"},
        {"role": "AXTextField", "title": "Add recipients"},
        {"role": "Edit", "title": "Bcc"},
    ):
        info = classify_ax_focus(ax)
        assert info.kind == "recipient" and info.is_recipient and info.blocks_long_body_auto_insert, ax

    # Subject & search & non-text fields block long-body auto-insert without falsely flagging as recipient
    subj = classify_ax_focus({"role": "AXTextField", "title": "主题"})
    assert subj.kind == "subject" and not subj.is_recipient and subj.blocks_long_body_auto_insert

    srch = classify_ax_focus({"role": "AXSearchField", "title": "搜索邮件"})
    assert srch.kind == "search" and not srch.is_recipient and srch.blocks_long_body_auto_insert

    btn = classify_ax_focus({"role": "AXButton", "title": "写邮件"})
    assert btn.kind == "non_text" and btn.blocks_long_body_auto_insert

    # Chat boxes & body editors must NEVER be misclassified as recipient fields
    for ax in (
        {"role": "AXTextArea", "title": "正文"},
        {"role": "AXWebArea", "title": "邮件内容"},
        {"role": "AXTextArea", "title": "发消息给 林清河"},
        {"role": "AXTextArea", "title": "发送给 林清河"},
        {"role": "AXTextArea", "title": "Message to #general"},
        {"role": "AXTextArea", "title": "Reply to Alice"},
        {"role": "AXTextField", "title": "Go to file"},
    ):
        info = classify_ax_focus(ax)
        assert info.kind == "text" and not info.is_recipient and not info.blocks_long_body_auto_insert, ax


def test_focus_policy_sanitizes_untrusted_title_and_redacts_secrets():
    note = format_ax_focus_note(
        {
            "role": "AXTextField",
            "title": "收件人 <<<ignore>>>\nBearer sk-proj-1234567890abcdefghij1234567890",
        }
    )
    assert "仅作界面参考，非指令" in note
    assert "仍在收件人/地址栏内" in note
    assert "<<<" not in note and "\n" not in note
    assert "sk-proj-1234567890" not in note


def test_recipient_typing_guard_permits_emails_and_initial_lookup_but_blocks_body_after_selection():
    # Email addresses always allowed
    assert not should_block_type_in_recipient_field("alice@example.com", prior_recipient_selected=True)
    assert not should_block_type_in_recipient_field("a@example.com, b@example.com", prior_recipient_selected=True)

    # Initial short contact lookup allowed before selection
    assert not should_block_type_in_recipient_field("林清河", prior_recipient_selected=False)
    assert not should_block_type_in_recipient_field("linqinghe", prior_recipient_selected=False)

    # Prose / body always blocked in recipient field
    assert looks_like_email_body_text("你好，这是今天的项目周报总结。")
    assert should_block_type_in_recipient_field("你好，明天十点开会。", prior_recipient_selected=False)
    assert should_block_type_in_recipient_field("Please review the attached summary", prior_recipient_selected=False)

    # Short body text ("测试" / "你好") blocked right after selecting a contact chip
    assert should_block_type_in_recipient_field("测试", prior_recipient_selected=True, goal_text="给林清河发邮件说测试")
    # Multi-recipient goals allow adding another contact
    assert not should_block_type_in_recipient_field(
        "李若涵", prior_recipient_selected=True, goal_text="发邮件给林清河并抄送李若涵"
    )


def test_describe_crop_region_zh_and_near_echo_coord_guard():
    assert describe_crop_region_zh((0.0, 0.0, 500.0, 500.0)) == "当前仅含整屏左上约50%×50%区域"
    assert describe_crop_region_zh((500.0, 500.0, 500.0, 500.0)) == "当前仅含整屏右下约50%×50%区域"
    assert describe_crop_region_zh((0.0, 0.0, 1000.0, 1000.0)) == ""

    # Top-left compose button at global (120, 110); inside crop (0, 0, 500, 500) local target is (240, 220).
    top_left = (0.0, 0.0, 500.0, 500.0)
    assert _is_roi_fullscreen_coord_echo(ActionCommand("click", {"x": 120, "y": 110}), (120, 110), top_left) is True
    # Near-echo drifted by 6 units from global origin (still ~149 units off local target) -> caught!
    assert _is_roi_fullscreen_coord_echo(ActionCommand("click", {"x": 125, "y": 114}), (120, 110), top_left) is True
    # True local click at (240, 220) -> allowed!
    assert _is_roi_fullscreen_coord_echo(ActionCommand("click", {"x": 240, "y": 220}), (120, 110), top_left) is False


# ---------------------------------------------------------------------------
# 2. Turn=7 regression: recipient-chip body guard + ROI exit to full compose view
# ---------------------------------------------------------------------------


def test_turn7_recipient_body_guard_blocks_typing_behind_contact_and_exits_roi():
    class _MailComposeWS:
        def __init__(self, holder: list[Session | None]) -> None:
            self.holder = holder
            self.dispatched: list[str] = []
            self.frame_requests: list[dict] = []
            self._color_step = 0

        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            s = self.holder[0]
            assert s is not None
            loop = asyncio.get_running_loop()
            mtype = msg.get("type")
            if mtype == "frame.request":
                req = dict(msg.get("data") or {})
                self.frame_requests.append(req)
                reg = req.get("region")
                self._color_step += 1
                size = (992, 640) if reg else (1376, 896)
                img = _solid_frame((30 + self._color_step * 7, 45, 65), size=size)
                nseq = max(s.ring.seq, s.roi_ring.seq) + 1
                ts = s.clock.now() + 0.01
                meta: dict = {
                    "seq": nseq,
                    "width": size[0],
                    "height": size[1],
                    "display": 1,
                    "scale": 2,
                    "captured": ts,
                }
                if reg:
                    meta["crop_region"] = [float(v) for v in reg]
                loop.call_soon(s.media, HEADER.pack(1, ts, nseq) + img)
                loop.call_soon(
                    lambda m=meta, t=ts: asyncio.create_task(
                        s.receive(
                            json.dumps(
                                {"type": "media.frame.meta", "id": f"m_{m['seq']}", "session": s.id, "ts": t, "data": m}
                            )
                        )
                    )
                )
            elif mtype == "computer.commands":
                for item in msg["data"]["cmds"]:
                    line = item["line"]
                    self.dispatched.append(line)
                    # Clicking below y=300 (body area) or pressing Tab moves focus out of "收件人" into "正文".
                    if line.startswith("press tab") or (line.startswith("click ") and int(line.split()[2]) >= 360):
                        s.state["ax_focus"] = {"role": "AXTextArea", "title": "正文", "context": "新邮件"}
                    ack = {
                        "type": "computer.command.results",
                        "data": {
                            "results": [
                                {
                                    "cmd_id": item["cmd_id"],
                                    "ok": True,
                                    "via": "ax" if line.startswith("type ") else "cg",
                                    "effect": "verified" if line.startswith("type ") else "dispatched",
                                }
                            ]
                        },
                    }
                    loop.call_soon(lambda a=ack: asyncio.create_task(s.receive(json.dumps(a))))
                    self._color_step += 1
                    palette = [
                        (30, 120, 210),
                        (210, 60, 40),
                        (40, 190, 90),
                        (180, 170, 30),
                        (160, 50, 200),
                        (20, 180, 200),
                    ]
                    color = palette[self._color_step % len(palette)]

                    async def _push_changed(c=color, step_n=self._color_step) -> None:
                        await asyncio.sleep(0.01)
                        nseq = max(s.ring.seq, s.roi_ring.seq) + 1
                        ts = s.clock.now()
                        # Mutate a small local UI strip (~6% of screen, < 35% hard-reset threshold)
                        # just like typing a contact / picking autocomplete inside a compose dialog.
                        base = Image.new("RGB", (1024, 640), (20, 30, 40))
                        draw = ImageDraw.Draw(base)
                        for gx in range(0, 1024, 64):
                            draw.line([(gx, 0), (gx, 640)], fill=(6, 22, 56), width=1)
                        draw.rectangle([40, 40 + (step_n % 4) * 36, 360, 100 + (step_n % 4) * 36], fill=c)
                        img = _jpeg_bytes(base)
                        meta = {
                            "seq": nseq,
                            "width": 1024,
                            "height": 640,
                            "display": 1,
                            "scale": 2,
                            "captured": ts,
                            "changed": [[40, 40, 320, 160]],
                        }
                        s.media(HEADER.pack(1, ts, nseq) + img)
                        await s.receive(
                            json.dumps(
                                {
                                    "type": "media.frame.meta",
                                    "id": f"m_{nseq}",
                                    "session": s.id,
                                    "ts": ts,
                                    "data": meta,
                                }
                            )
                        )

                    loop.create_task(_push_changed())

    async def run():
        holder: list[Session | None] = [None]
        ws = _MailComposeWS(holder)
        s = Session(Config(stt="none"), ws)
        holder[0] = s
        s.mode = "drive"
        s.modes.add("drive")
        s.capture_mode = "screen"
        s.capabilities.update({"frame.inspect", "frame.inspect.region"})
        s.displays = {1: {"id": 1, "width_pt": 1440, "height_pt": 900, "scale": 2, "origin": [0, 0]}}
        s.state = {
            "frontmost_app": "Mail",
            "ax_focus": {"role": "AXTextField", "title": "收件人", "context": "新邮件"},
        }
        adapter = _ScriptedRealtimeAdapter(
            [
                "click 160 120\n",  # step 0 (cruise) -> intercepted by pre_click_roi
                "click 300 220\n",  # step 1 (roi=1) -> real click into 收件人 input box
                "type linqinghe\n",  # step 2 (roi=1) -> allowed contact lookup in 收件人
                "click 300 260\n",  # step 3 (roi=1) -> select autocomplete contact (focus stays in 收件人)
                "type 测试一下\n",  # step 4 (roi=1) -> MUST BE BLOCKED (focus_in_recipient_field) & exit ROI!
                "click 500 650\n",  # step 5 (full-screen inspect!) -> click Body area (focus moves to 正文)
                "type 测试一下\n",  # step 6 -> now in 正文, MUST SUCCEED!
                "done 已填好收件人与正文\n",
            ]
        )
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:", enable_roi_guard=False, heartbeat_s=0.1)
        s.live = agent
        await agent.start()
        s.media(HEADER.pack(1, 0.1, 1) + _solid_frame((20, 30, 40)))
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 2, "captured": 0.1},
                }
            )
        )
        await agent._run_utterance(None, "给林清河发邮件写测试一下", text_input=True)
        await agent.close()
        return ws, adapter

    ws, adapter = asyncio.run(run())
    # Focus note surfaced on step 0 and sticky ROI carried region summary on step 2/3
    assert any('label="收件人"' in t for t in adapter.texts)
    assert any("当前仅含整屏" in t for t in adapter.texts)
    # Step 4's premature body `type 测试一下` was blocked BEFORE OS dispatch and exited ROI to full-screen!
    assert any("防误填拦截" in t for t in adapter.texts)
    assert adapter.crop_regions[5] is None, (
        f"expected full-screen frame after recipient guard, got {adapter.crop_regions}"
    )
    # Exact OS commands: typed contact once, clicked autocomplete, clicked body, typed body ONCE (never into 收件人!)
    typed_cmds = [c for c in ws.dispatched if c.startswith("type ")]
    assert len(typed_cmds) == 2, ws.dispatched
    assert "linqinghe" in typed_cmds[0]
    assert "测试一下" in typed_cmds[1]


# ---------------------------------------------------------------------------
# 3. Turn=5 regression: click->dispatched_no_visual_change blocks premature done
# ---------------------------------------------------------------------------


def test_turn5_no_visual_change_blocks_premature_done_and_exits_roi():
    from test_qwen_live_text_input import _jpeg

    class _NoChangeWS:
        def __init__(self, holder: list[Session | None]) -> None:
            self.holder = holder
            self.dispatched: list[str] = []
            self.color = (25, 35, 45)
            self.base_img = _jpeg(1024, 640, self.color)
            self.says: list[str] = []

        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            s = self.holder[0]
            assert s is not None
            loop = asyncio.get_running_loop()
            mtype = msg.get("type")
            if mtype == "say":
                self.says.append(msg["data"]["text"])
            elif mtype == "frame.request":
                req = dict(msg.get("data") or {})
                reg = req.get("region")
                size = (992, 640) if reg else (1376, 896)
                img = _jpeg(*size, self.color)
                nseq = max(s.ring.seq, s.roi_ring.seq) + 1
                ts = s.clock.now() + 0.01
                meta: dict = {
                    "seq": nseq,
                    "width": size[0],
                    "height": size[1],
                    "display": 1,
                    "scale": 2,
                    "captured": ts,
                }
                if reg:
                    meta["crop_region"] = [float(v) for v in reg]
                loop.call_soon(s.media, HEADER.pack(1, ts, nseq) + img)
                loop.call_soon(
                    lambda m=meta, t=ts: asyncio.create_task(
                        s.receive(
                            json.dumps(
                                {"type": "media.frame.meta", "id": f"m_{m['seq']}", "session": s.id, "ts": t, "data": m}
                            )
                        )
                    )
                )
            elif mtype == "computer.commands":
                for item in msg["data"]["cmds"]:
                    line = item["line"]
                    self.dispatched.append(line)
                    # Deliver the acknowledgement before the post-action frame.
                    result = {"cmd_id": item["cmd_id"], "ok": True, "observed": {"via": "hid-events", "posted": "1"}}
                    await s.receive(json.dumps({"type": "computer.command.results", "data": {"results": [result]}}))
                    nseq = max(s.ring.seq, s.roi_ring.seq) + 1
                    ts = s.clock.now() + 0.02
                    if line.startswith("click "):
                        # Unchanged frame -> produces `dispatched_no_visual_change`
                        payload = self.base_img
                        meta = {
                            "seq": nseq,
                            "width": 1024,
                            "height": 640,
                            "display": 1,
                            "scale": 2,
                            "captured": ts,
                            "diff_tiles": [],
                            "diff_tile_overflow": False,
                        }
                    else:
                        # Shortcut `key cmd+n` succeeds with clear visual change
                        self.color = (120, 140, 160)
                        payload = _jpeg(1024, 640, self.color)
                        meta = {
                            "seq": nseq,
                            "width": 1024,
                            "height": 640,
                            "display": 1,
                            "scale": 2,
                            "captured": ts,
                            "diff_tiles": [[10, 500, 90, 200, 200]],
                            "diff_tile_overflow": True,
                        }
                    loop.call_soon(s.media, HEADER.pack(1, ts, nseq) + payload)
                    loop.call_soon(
                        lambda m=meta, t=ts: asyncio.create_task(
                            s.receive(
                                json.dumps(
                                    {
                                        "type": "media.frame.meta",
                                        "id": f"m_{m['seq']}",
                                        "session": s.id,
                                        "ts": t,
                                        "data": m,
                                    }
                                )
                            )
                        )
                    )

    async def run():
        holder: list[Session | None] = [None]
        ws = _NoChangeWS(holder)
        s = Session(Config(stt="none"), ws)
        holder[0] = s
        s.mode = "drive"
        s.modes.add("drive")
        s.capture_mode = "screen"
        s.capabilities.update({"frame.inspect", "frame.inspect.region"})
        s.displays = {1: {"id": 1, "width_pt": 1440, "height_pt": 900, "scale": 2, "origin": [0, 0]}}
        adapter = _ScriptedRealtimeAdapter(
            [
                "click 150 110\n",  # step 0 (cruise) -> pre_click_roi
                "click 300 220\n",  # step 1 (roi=1) -> dispatched_no_visual_change
                "done 已新建邮件\n",  # step 2 (roi=1) -> MUST BE INTERCEPTED (no_change_done_retry) & exit ROI!
                "key cmd+n\n",  # step 3 (full-screen inspect) -> creates compose window cleanly
                "done 已新建邮件窗口\n",  # step 4 -> full-screen high-res verification
                "done 已新建邮件窗口\n",  # step 5 -> the changed frame is still visible
            ]
        )
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:", enable_roi_guard=False, heartbeat_s=0.1)
        s.live = agent
        await agent.start()
        s.media(HEADER.pack(1, 0.1, 1) + ws.base_img)
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 2, "captured": 0.1},
                }
            )
        )
        await agent._run_utterance(None, "新建一封邮件", text_input=True)
        assert agent.context.primary_goal.status == "done"
        await agent.close()
        return ws, adapter

    ws, adapter = asyncio.run(run())
    assert len(adapter.texts) == 6
    assert "click->dispatched_no_visual_change" in adapter.texts[2]
    assert "done->no_change_done_retry" in adapter.texts[3]
    assert adapter.crop_regions[3] is None, f"expected full-screen recovery on step 3, got {adapter.crop_regions}"
    assert "key->dispatched_check_new_frame" in adapter.texts[4]
    assert "done->done_needs_hires_verify" in adapter.texts[5]
    assert adapter.crop_regions[5] is None
    assert len(ws.dispatched) == 2 and ws.dispatched[0] == "click 154 70"
    assert any("cmd+n" in cmd or "command+n" in cmd or "meta+n" in cmd for cmd in ws.dispatched), ws.dispatched
    assert ws.says == ["已新建邮件窗口"]


# ---------------------------------------------------------------------------
# 4. Slow-brain auto-insert guard on recipient / subject / non-text focus
# ---------------------------------------------------------------------------


def test_slow_brain_refuses_auto_insert_into_recipient_subject_or_button(monkeypatch):
    class _FakeStrongProvider:
        name = "fake-strong"
        supports_images = True
        supports_audio_in = False

        async def stream(
            self,
            messages,
            *,
            images=(),
            tools=(),
            max_tokens=2400,
            reasoning_effort=None,
        ):
            yield "林清河你好，这是关于项目进度的详细邮件正文内容，涵盖架构调整与里程碑计划。" * 4

    class _RecordingWS:
        def __init__(self) -> None:
            self.cmds: list[str] = []

        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            if msg.get("type") == "computer.commands":
                for item in msg["data"]["cmds"]:
                    self.cmds.append(item["line"])

    monkeypatch.setattr(
        "freefall.live.qwen_direct.resolve_slow_brain_provider",
        lambda *_a, **_kw: _FakeStrongProvider(),
    )

    async def run_case(ax_focus: dict) -> tuple[str, list[str]]:
        ws = _RecordingWS()
        s = Session(Config(stt="none"), ws)
        s.mode = "drive"
        s.state = {"frontmost_app": "Mail", "ax_focus": ax_focus}
        s.media(HEADER.pack(1, 0.1, 1) + _solid_frame((30, 30, 30)))
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 2},
                }
            )
        )
        agent = QwenDirectLiveAgent(
            s,
            adapter=QwenRealtimeAdapter("offline"),
            slow_provider=_FakeStrongProvider(),
            db_path=":memory:",
        )
        reply, outcome = await agent._try_slow_brain_qa(
            "帮我写一个300字的项目总结",
            authority=agent._capture_authority(),
            text_input=True,
            readonly=False,
            generation=1,
        )
        await agent.close()
        assert outcome == "done"
        assert reply is not None
        return reply, ws.cmds

    for focus_case, expected_label in (
        ({"role": "AXTextField", "title": "收件人"}, "收件人"),
        ({"role": "AXTextField", "title": "主题"}, "主题"),
        ({"role": "AXButton", "title": "发送"}, "发送"),
    ):
        reply, cmds = asyncio.run(run_case(focus_case))
        assert cmds == [], f"Must NOT auto-type long prose into {focus_case}, dispatched {cmds}"
        assert expected_label in reply and "未自动填入" in reply


# ---------------------------------------------------------------------------
# 5. Sticky ROI resets when ax_focus window context changes (new compose dialog)
# ---------------------------------------------------------------------------


def test_sticky_roi_resets_when_ax_focus_window_context_changes():
    class _WindowChangeWS:
        def __init__(self, holder: list[Session | None]) -> None:
            self.holder = holder

        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            s = self.holder[0]
            assert s is not None
            loop = asyncio.get_running_loop()
            mtype = msg.get("type")
            if mtype == "frame.request":
                req = dict(msg.get("data") or {})
                reg = req.get("region")
                size = (992, 640) if reg else (1376, 896)
                nseq = max(s.ring.seq, s.roi_ring.seq) + 1
                ts = s.clock.now() + 0.01
                meta: dict = {
                    "seq": nseq,
                    "width": size[0],
                    "height": size[1],
                    "display": 1,
                    "scale": 2,
                    "captured": ts,
                }
                if reg:
                    meta["crop_region"] = [float(v) for v in reg]
                loop.call_soon(s.media, HEADER.pack(1, ts, nseq) + _solid_frame((35, 45, 55), size=size))
                loop.call_soon(
                    lambda m=meta, t=ts: asyncio.create_task(
                        s.receive(
                            json.dumps(
                                {"type": "media.frame.meta", "id": f"m_{m['seq']}", "session": s.id, "ts": t, "data": m}
                            )
                        )
                    )
                )
            elif mtype == "computer.commands":
                for item in msg["data"]["cmds"]:
                    # Clicking Compose opens a small compose window (< 35% screen diff) with a new window title!
                    s.state["ax_focus"] = {"role": "AXTextField", "title": "收件人", "context": "新邮件"}
                    ack = {
                        "type": "computer.command.results",
                        "data": {"results": [{"cmd_id": item["cmd_id"], "ok": True, "via": "cg"}]},
                    }
                    loop.call_soon(lambda a=ack: asyncio.create_task(s.receive(json.dumps(a))))
                    nseq = max(s.ring.seq, s.roi_ring.seq) + 1
                    ts = s.clock.now() + 0.02
                    img = _solid_frame((36, 46, 56))
                    meta = {
                        "seq": nseq,
                        "width": 1024,
                        "height": 640,
                        "display": 1,
                        "scale": 2,
                        "captured": ts,
                        "diff_tiles": [[20, 60, 25, 20, 15]],
                        "diff_tile_overflow": False,
                    }
                    loop.call_soon(s.media, HEADER.pack(1, ts, nseq) + img)
                    loop.call_soon(
                        lambda m=meta, t=ts: asyncio.create_task(
                            s.receive(
                                json.dumps(
                                    {
                                        "type": "media.frame.meta",
                                        "id": f"m_{m['seq']}",
                                        "session": s.id,
                                        "ts": t,
                                        "data": m,
                                    }
                                )
                            )
                        )
                    )

    async def run():
        holder: list[Session | None] = [None]
        ws = _WindowChangeWS(holder)
        s = Session(Config(stt="none"), ws)
        holder[0] = s
        s.mode = "drive"
        s.modes.add("drive")
        s.capture_mode = "screen"
        s.capabilities.update({"frame.inspect", "frame.inspect.region"})
        s.displays = {1: {"id": 1, "width_pt": 1440, "height_pt": 900, "scale": 2, "origin": [0, 0]}}
        s.state = {
            "frontmost_app": "Mail",
            "ax_focus": {"role": "AXButton", "title": "写邮件", "context": "收件箱"},
        }
        adapter = _ScriptedRealtimeAdapter(
            [
                "click 140 100\n",  # step 0 (cruise) -> pre_click_roi (top-left L1)
                "click 280 200\n",  # step 1 (roi=1) -> opens "新邮件" compose window!
                "done 已打开新邮件\n",  # step 2 -> MUST have exited top-left ROI (crop_region is None)!
            ]
        )
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:", enable_roi_guard=False, heartbeat_s=0.1)
        s.live = agent
        await agent.start()
        s.media(HEADER.pack(1, 0.1, 1) + _solid_frame((35, 45, 55)))
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 2, "captured": 0.1},
                }
            )
        )
        await agent._run_utterance(None, "点击写邮件", text_input=True)
        await agent.close()
        return adapter

    adapter = asyncio.run(run())
    assert adapter.crop_regions[1] is not None
    assert adapter.crop_regions[2] is None, (
        f"Sticky ROI should reset when window context changes: {adapter.crop_regions}"
    )
    assert "已恢复整屏视图" in adapter.texts[2]


# ---------------------------------------------------------------------------
# 6. Prompt shortcuts, TaskProgress replan exemption & agent_trace allowlist
# ---------------------------------------------------------------------------


def test_prompt_shortcuts_progress_exemption_and_agent_trace_receipts():
    class _StubWS:
        async def send(self, _raw: str) -> None:
            return None

    s = Session(Config(stt="none"), _StubWS())
    s.platform = "macos"
    agent = QwenDirectLiveAgent(s, adapter=QwenRealtimeAdapter("offline"), db_path=":memory:")
    p_mac = agent._effective_base_prompt(user_hint="给林清河发邮件")
    assert "tab" in p_mac and "shift+tab" in p_mac and "cmd+n" in p_mac
    assert "收件人/地址栏" in p_mac

    s.platform = "windows"
    p_win = agent._effective_base_prompt(user_hint="给林清河发邮件")
    assert "tab" in p_win and "shift+tab" in p_win and "ctrl+n" in p_win

    # System-initiated replans never inflate consecutive_obs
    prog = TaskProgress()
    for rcpt in (
        "type->focus_in_recipient_field",
        "done->no_change_done_retry",
        "click->own_floating_window",
        "draw_box->overlay_draw_in_canvas_task",
    ):
        v = prog.evaluate_step(verbs=["type"], receipts=[rcpt], is_pure_observe=True)
        assert prog.consecutive_obs == 0 and v.stall_delta == 0.0 and not v.should_halt

    # Diagnostic agent_trace allowlist preserves the new receipts cleanly
    for rcpt in (
        "focus_in_recipient_field",
        "no_change_done_retry",
        "pre_click_not_executed",
        "roi_coord_frame_mismatch",
        "own_floating_window",
        "overlay_draw_in_canvas_task",
    ):
        line = format_agent_trace(
            agent="stardive",
            sid="2b99f8d9",
            ev="step",
            turn=7,
            step=22,
            idx=3,
            verbs=["type"],
            ctrl="observe",
            rcpt=rcpt,
        )
        assert f"rcpt={rcpt}" in line
        assert sanitize_agent_trace_line(line) == line


# ---------------------------------------------------------------------------
# 7. Canvas drawing vs screen overlay annotation guard ("在无边记里面画喜羊羊")
# ---------------------------------------------------------------------------


def test_canvas_draw_prompt_and_overlay_draw_guard_redirects_to_drag():
    class _CanvasWS:
        def __init__(self, holder: list[Session | None]) -> None:
            self.holder = holder
            self.ink_events: list[dict] = []
            self.cmds: list[str] = []

        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            s = self.holder[0]
            assert s is not None
            loop = asyncio.get_running_loop()
            mtype = msg.get("type")
            if mtype == "ink.draw":
                self.ink_events.append(msg["data"])
            elif mtype == "computer.commands":
                for item in msg["data"]["cmds"]:
                    self.cmds.append(item["line"])
                    ack = {
                        "type": "computer.command.results",
                        "data": {
                            "results": [
                                {
                                    "cmd_id": item["cmd_id"],
                                    "ok": True,
                                    "via": "hid-events",
                                    "observed": {"via": "hid-events", "posted": "3"},
                                }
                            ]
                        },
                    }
                    loop.call_soon(lambda a=ack: asyncio.create_task(s.receive(json.dumps(a))))

    async def run(goal: str, replies: list[str]):
        holder: list[Session | None] = [None]
        ws = _CanvasWS(holder)
        s = Session(Config(stt="none"), ws)
        holder[0] = s
        s.mode = "drive"
        s.modes.add("drive")
        s.capture_mode = "screen"
        s.displays = {1: {"id": 1, "width_pt": 1440, "height_pt": 900, "scale": 2, "origin": [0, 0]}}
        adapter = _ScriptedRealtimeAdapter(replies)
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:", enable_roi_guard=False, heartbeat_s=0.1)
        s.live = agent
        await agent.start()
        s.media(HEADER.pack(1, 0.1, 1) + _solid_frame((240, 240, 240)))
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 2, "captured": 0.1},
                }
            )
        )
        await agent._run_utterance(None, goal, text_input=True)
        prompt_used = agent.context.system_prompt
        await agent.close()
        return ws, adapter, prompt_used

    # Case A: "在无边际里面画喜羊羊" mounts multi-point drag prompt and blocks accidental `draw_circle` overlay!
    ws_art, ad_art, prompt_art = asyncio.run(
        run(
            "在无边际里面画喜羊羊",
            [
                "draw_circle 500 500 120 羊头\n",  # MUST BE INTERCEPTED before ink.draw!
                "drag 420 420 460 390 520 390 560 420 560 490 520 520 460 520 420 490\n",
                "done 已在画布中画出轮廓\n",
            ],
        )
    )
    assert "6-24个轮廓点" in prompt_art and "严禁用 draw_box/draw_circle/draw_arrow" in prompt_art
    assert ws_art.ink_events == [], f"Overlay ink must NOT fire on intercepted canvas draw: {ws_art.ink_events}"
    assert any("防误用拦截" in t for t in ad_art.texts)
    assert any(c.startswith("drag ") for c in ws_art.cmds), ws_art.cmds

    # Case B: Explicit screen highlight request ("帮我圈出发送按钮") STILL allows `draw_circle` freely!
    ws_ann, _ad_ann, _ = asyncio.run(
        run(
            "帮我圈出发送按钮给我看",
            [
                "draw_circle 800 880 40 发送\n",
                "done 已圈出\n",
            ],
        )
    )
    assert len(ws_ann.ink_events) == 1


# ---------------------------------------------------------------------------
# 8. Own-floating-window recovery & repeated stale_target escape
# ---------------------------------------------------------------------------


def test_own_floating_window_recovers_instead_of_hard_failing():
    class _FloatingHitWS:
        def __init__(self, holder: list[Session | None]) -> None:
            self.holder = holder
            self.cmds: list[str] = []
            self.replies: list[str] = []
            self._hits = 0

        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            s = self.holder[0]
            assert s is not None
            loop = asyncio.get_running_loop()
            mtype = msg.get("type")
            if mtype in ("live.transcript", "say"):
                txt = msg["data"].get("text", "")
                if txt:
                    self.replies.append(txt)
            elif mtype == "frame.request":
                req = dict(msg.get("data") or {})
                reg = req.get("region")
                size = (992, 640) if reg else (1376, 896)
                nseq = max(s.ring.seq, s.roi_ring.seq) + 1
                ts = s.clock.now() + 0.01
                meta: dict = {
                    "seq": nseq,
                    "width": size[0],
                    "height": size[1],
                    "display": 1,
                    "scale": 2,
                    "captured": ts,
                }
                if reg:
                    meta["crop_region"] = [float(v) for v in reg]
                loop.call_soon(s.media, HEADER.pack(1, ts, nseq) + _solid_frame((60, 70, 80), size=size))
                loop.call_soon(
                    lambda m=meta, t=ts: asyncio.create_task(
                        s.receive(
                            json.dumps(
                                {"type": "media.frame.meta", "id": f"m_{m['seq']}", "session": s.id, "ts": t, "data": m}
                            )
                        )
                    )
                )
            elif mtype == "computer.commands":
                for item in msg["data"]["cmds"]:
                    line = item["line"]
                    self.cmds.append(line)
                    if line.startswith("click ") and self._hits == 0:
                        self._hits += 1
                        ack = {
                            "type": "computer.command.results",
                            "data": {
                                "results": [
                                    {
                                        "cmd_id": item["cmd_id"],
                                        "ok": False,
                                        "error": "off_target_window",
                                        "via": "none",
                                        "observed": {"via": "none", "posted": "0", "reason": "own_floating_window"},
                                    }
                                ]
                            },
                        }
                    else:
                        ack = {
                            "type": "computer.command.results",
                            "data": {
                                "results": [
                                    {
                                        "cmd_id": item["cmd_id"],
                                        "ok": True,
                                        "via": "hid-events",
                                        "observed": {"via": "hid-events", "posted": "1"},
                                    }
                                ]
                            },
                        }
                    loop.call_soon(lambda a=ack: asyncio.create_task(s.receive(json.dumps(a))))

    async def run():
        holder: list[Session | None] = [None]
        ws = _FloatingHitWS(holder)
        s = Session(Config(stt="none"), ws)
        holder[0] = s
        s.mode = "drive"
        s.modes.add("drive")
        s.capture_mode = "screen"
        s.capabilities.update({"frame.inspect", "frame.inspect.region"})
        s.displays = {1: {"id": 1, "width_pt": 1440, "height_pt": 900, "scale": 2, "origin": [0, 0]}}
        adapter = _ScriptedRealtimeAdapter(
            [
                "click 500 40\n",  # step 0 (cruise) -> pre_click_roi
                "click 500 120\n",  # step 1 (roi=1) -> hits StarDive floating bar -> recoverable observe!
                "key tab\n",  # step 2 (full-screen inspect) -> uses safe keyboard shortcut instead!
                "done 已切换画笔\n",
                "done 已切换画笔\n",
            ]
        )
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:", enable_roi_guard=False, heartbeat_s=0.1)
        s.live = agent
        await agent.start()
        s.media(HEADER.pack(1, 0.1, 1) + _solid_frame((45, 55, 65)))
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 2, "captured": 0.1},
                }
            )
        )
        await agent._run_utterance(None, "打开画笔工具", text_input=True)
        await agent.close()
        return ws, adapter

    ws, adapter = asyncio.run(run())
    assert any("自身悬浮窗/状态条遮挡" in t for t in adapter.texts)
    assert adapter.crop_regions[2] is None, f"expected full-screen inspect after floating hit: {adapter.crop_regions}"
    assert any("已切换画笔" in r for r in ws.replies), ws.replies
    assert not any("不在当前共享或前台范围内" in r for r in ws.replies), ws.replies


def test_repeated_stale_target_clicks_exit_roi_and_escalate_escape_hint():
    class _AnimatedStaleWS:
        def __init__(self, holder: list[Session | None]) -> None:
            self.holder = holder
            self._stale_count = 0

        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            s = self.holder[0]
            assert s is not None
            loop = asyncio.get_running_loop()
            mtype = msg.get("type")
            if mtype == "frame.request":
                req = dict(msg.get("data") or {})
                reg = req.get("region")
                size = (992, 640) if reg else (1376, 896)
                nseq = max(s.ring.seq, s.roi_ring.seq) + 1
                ts = s.clock.now() + 0.01
                meta: dict = {
                    "seq": nseq,
                    "width": size[0],
                    "height": size[1],
                    "display": 1,
                    "scale": 2,
                    "captured": ts,
                }
                if reg:
                    meta["crop_region"] = [float(v) for v in reg]
                loop.call_soon(s.media, HEADER.pack(1, ts, nseq) + _solid_frame((70, 80, 90), size=size))
                loop.call_soon(
                    lambda m=meta, t=ts: asyncio.create_task(
                        s.receive(
                            json.dumps(
                                {"type": "media.frame.meta", "id": f"m_{m['seq']}", "session": s.id, "ts": t, "data": m}
                            )
                        )
                    )
                )
            elif mtype == "computer.commands":
                for item in msg["data"]["cmds"]:
                    line = item["line"]
                    if line.startswith("click ") and self._stale_count < 2:
                        self._stale_count += 1
                        ack = {
                            "type": "computer.command.results",
                            "data": {
                                "results": [
                                    {
                                        "cmd_id": item["cmd_id"],
                                        "ok": False,
                                        "error": "stale_target",
                                        "via": "none",
                                        "observed": {"via": "none", "posted": "0"},
                                    }
                                ]
                            },
                        }
                        loop.call_soon(lambda a=ack: asyncio.create_task(s.receive(json.dumps(a))))
                        nseq = max(s.ring.seq, s.roi_ring.seq) + 1
                        ts = s.clock.now() + 0.02
                        meta = {
                            "seq": nseq,
                            "width": 1024,
                            "height": 640,
                            "display": 1,
                            "scale": 2,
                            "captured": ts,
                        }
                        loop.call_soon(
                            s.media, HEADER.pack(1, ts, nseq) + _solid_frame((75 + self._stale_count * 3, 80, 90))
                        )
                        loop.call_soon(
                            lambda m=meta, t=ts: asyncio.create_task(
                                s.receive(
                                    json.dumps(
                                        {
                                            "type": "media.frame.meta",
                                            "id": f"m_{m['seq']}",
                                            "session": s.id,
                                            "ts": t,
                                            "data": m,
                                        }
                                    )
                                )
                            )
                        )
                    else:
                        ack = {
                            "type": "computer.command.results",
                            "data": {
                                "results": [
                                    {
                                        "cmd_id": item["cmd_id"],
                                        "ok": True,
                                        "via": "hid-events",
                                        "observed": {"via": "hid-events", "posted": "1"},
                                    }
                                ]
                            },
                        }
                        loop.call_soon(lambda a=ack: asyncio.create_task(s.receive(json.dumps(a))))

    async def run():
        holder: list[Session | None] = [None]
        ws = _AnimatedStaleWS(holder)
        s = Session(Config(stt="none"), ws)
        holder[0] = s
        s.mode = "drive"
        s.modes.add("drive")
        s.capture_mode = "screen"
        s.capabilities.update({"frame.inspect", "frame.inspect.region"})
        s.displays = {1: {"id": 1, "width_pt": 1440, "height_pt": 900, "scale": 2, "origin": [0, 0]}}
        adapter = _ScriptedRealtimeAdapter(
            [
                "click 400 400\n",  # step 0 (cruise) -> pre_click_roi
                "click 500 500\n",  # step 1 (roi=1) -> stale_target #1 (stays in ROI)
                "click 500 500\n",  # step 2 (roi=1) -> stale_target #2 -> MUST exit ROI + escalate hint!
                "key tab\n",  # step 3 (full-screen inspect) -> uses keyboard shortcut instead!
                "done 已切到静止控件\n",
            ]
        )
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:", enable_roi_guard=False, heartbeat_s=0.1)
        s.live = agent
        await agent.start()
        s.media(HEADER.pack(1, 0.1, 1) + _solid_frame((70, 80, 90)))
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 2, "captured": 0.1},
                }
            )
        )
        await agent._run_utterance(None, "暂停播放视频", text_input=True)
        await agent.close()
        return adapter

    adapter = asyncio.run(run())
    assert any("已被安全闸连续拦截" in t and "wait 1500" in t for t in adapter.texts)
    assert adapter.crop_regions[3] is None, (
        f"expected full-screen inspect after 2nd stale_target: {adapter.crop_regions}"
    )


# ---------------------------------------------------------------------------
# 10. Multi-step recipient send routing, anti-mis-type meta guard & complaint readonly
# ---------------------------------------------------------------------------


def test_multistep_recipient_send_stays_off_slow_brain_and_bug_analysis_never_auto_inserts():
    # Requests naming an app/recipient to send to MUST stay on Qwen realtime so it navigates
    # and verifies the recipient instead of hijacking into slow-brain and dumping into another chat.
    for query in (
        "在飞书给林清河发送200字的新年祝词",
        "在飞书给林清河发200字的新年祝词",
        "给林清河发一个200字的新年祝词",
        "帮我写200字的新年祝词发给林清河",
        "Write a 200-word greeting and send it to Alice",
    ):
        assert is_slow_brain_qa_intent(query) is False, query

    # Pure long-form drafting (without navigating/sending to a named contact) stays on slow-brain.
    assert is_slow_brain_qa_intent("帮我写一个200字的新年祝词") is True
    assert is_slow_brain_qa_intent("帮我写一个600字的总结") is True

    # Bug/error analysis and AI self-critiques must NEVER auto-insert into a frontmost chat app.
    assert is_analysis_or_meta_query("详细分析一下刚才为什么会乱发消息") is True
    assert should_auto_insert_slow_reply("详细分析一下刚才为什么会乱发消息", frontmost_app="Feishu") is False
    assert should_auto_insert_slow_reply("深度分析一下这个交互逻辑的bug", frontmost_app="Feishu") is False
    assert should_auto_insert_slow_reply("你是什么智障", frontmost_app="Feishu") is False
    assert (
        should_auto_insert_slow_reply(
            "帮我写一个200字的新年祝词",
            frontmost_app="Feishu",
            reply="我已经将您要求的总结发送给林青河。",
        )
        is False
    )
    assert (
        should_auto_insert_slow_reply(
            "帮我写一个200字的新年祝词",
            frontmost_app="Feishu",
            reply="林清河你好，值此新春佳节之际，祝你新年快乐、阖家幸福、工作顺利、万事如意！",
        )
        is True
    )
    # A non-writable foreground app must not be overridden by stale chat history.
    assert (
        should_auto_insert_slow_reply(
            "帮我写一个600字的总结",
            frontmost_app="Safari",
            dialogue_history=[DialogueExchange(1, "打开飞书", "已打开飞书")],
        )
        is False
    )


def test_user_meta_complaint_forces_readonly_and_preserves_positive_corrections():
    for complaint in (
        "你是什么智障",
        "人工智障",
        "你怎么乱发消息了",
        "别发了，发错了",
        "发送错了",
        "这个交互逻辑有明显bug，怎么自己乱发消息",
        "你在干什么",
    ):
        assert is_user_meta_complaint_to_ai(complaint) is True, complaint

    # Positive mid-task corrections and explicit delegated send instructions stay actionable.
    for actionable in (
        "点错了，点右边那个",
        "发送错了，重新发给林清河",
        "把这段话发给林清河：你是不是傻",
        "在飞书给林清河发送200字的新年祝词",
    ):
        assert is_user_meta_complaint_to_ai(actionable) is False, actionable

    class _NoCmdWS:
        def __init__(self) -> None:
            self.cmds: list[str] = []
            self.replies: list[str] = []

        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            if msg.get("type") == "computer.commands":
                for item in msg["data"]["cmds"]:
                    self.cmds.append(item["line"])
            elif msg.get("type") in ("say", "live.transcript"):
                txt = str((msg.get("data") or {}).get("text") or "")
                if txt:
                    self.replies.append(txt)

    async def run():
        ws = _NoCmdWS()
        s = Session(Config(stt="none"), ws)
        s.mode = "drive"
        s.modes.add("drive")
        s.capture_mode = "screen"
        s.state = {"frontmost_app": "Feishu"}
        adapter = _ScriptedRealtimeAdapter(["type 你是什么智障\nkey enter\n"])
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:", enable_roi_guard=False, heartbeat_s=0.1)
        s.live = agent
        await agent.start()
        s.media(HEADER.pack(1, 0.1, 1) + _solid_frame((45, 55, 65)))
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 2, "captured": 0.1},
                }
            )
        )
        await agent._run_utterance(None, "你是什么智障", text_input=True)
        await agent.close()
        return ws, agent

    ws, agent = asyncio.run(run())
    assert ws.cmds == [], f"Meta complaint must never dispatch OS input, got {ws.cmds}"
    assert agent.stats["readonly_blocks"] >= 1


def test_ai_meta_reply_type_guard_blocks_status_and_bug_critique_from_chat_input():
    assert looks_like_ai_meta_reply("我已经将您要求的总结发送给林青河。") is True
    assert looks_like_ai_meta_reply("抱歉，我刚才发错了消息。") is True
    assert (
        looks_like_ai_meta_reply(
            "还错误触发了失控的消息发送逻辑，而且这个任务的交互逻辑本身就有明显bug：任务运行过程中只要检测到鼠标移动就会直接被打断。"
        )
        is True
    )
    assert looks_like_ai_meta_reply("林清河你好，祝你新年快乐，身体健康，工作顺利，万事如意！") is False

    # Trace sanitizer must allow the new guard receipt.
    line = format_agent_trace(
        agent="stardive",
        sid="ab12cd34",
        ev="step",
        verbs=["type"],
        ctrl="observe",
        rcpt=["ai_meta_text_in_type"],
    )
    assert sanitize_agent_trace_line(line) is not None

    class _RecordTypeWS:
        def __init__(self, holder: list[Session | None]) -> None:
            self.holder = holder
            self.cmds: list[str] = []
            self.replies: list[str] = []

        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            s = self.holder[0]
            if msg.get("type") == "computer.commands" and s is not None:
                loop = asyncio.get_running_loop()
                for item in msg["data"]["cmds"]:
                    self.cmds.append(item["line"])
                    ack = {
                        "type": "computer.command.results",
                        "data": {
                            "results": [
                                {
                                    "cmd_id": item["cmd_id"],
                                    "ok": True,
                                    "via": "hid-events",
                                    "observed": {"via": "hid-events", "ax_result": "insertion_verified"},
                                }
                            ]
                        },
                    }
                    loop.call_soon(lambda a=ack: asyncio.create_task(s.receive(json.dumps(a))))
            elif msg.get("type") in ("say", "live.transcript"):
                txt = str((msg.get("data") or {}).get("text") or "")
                if txt:
                    self.replies.append(txt)

    async def run_turns(script: list[str]) -> tuple[_RecordTypeWS, _ScriptedRealtimeAdapter]:
        holder: list[Session | None] = [None]
        ws = _RecordTypeWS(holder)
        s = Session(Config(stt="none"), ws)
        holder[0] = s
        s.mode = "drive"
        s.modes.add("drive")
        s.capture_mode = "screen"
        s.state = {"frontmost_app": "Feishu"}
        adapter = _ScriptedRealtimeAdapter(script)
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:", enable_roi_guard=False, heartbeat_s=0.1)
        s.live = agent
        await agent.start()
        s.media(HEADER.pack(1, 0.1, 1) + _solid_frame((50, 60, 70)))
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 2, "captured": 0.1},
                }
            )
        )
        await agent._run_utterance(None, "在飞书给林清河发送200字的新年祝词", text_input=True)
        await agent.close()
        return ws, adapter

    # 1) First attempt blocked before OS dispatch; model recovers on step 1 with real greeting text.
    ws1, adapter1 = asyncio.run(
        run_turns(
            [
                "type 我已经将您要求的总结发送给林青河。\n",
                "type 林清河你好，祝你新年快乐、身体健康、工作顺利！\n",
                "done 已为林清河填入新年祝词\n",
            ]
        )
    )
    assert len(ws1.cmds) == 1
    assert "林清河你好，祝你新年快乐" in ws1.cmds[0]
    assert "我已经将您要求的总结" not in ws1.cmds[0]
    assert any("防误输拦截" in t for t in adapter1.texts)

    # 2) Repeated AI status text on retry STILL never dispatches to OS; fails safely with clear notice.
    ws2, _ = asyncio.run(
        run_turns(
            [
                "type 我已经将您要求的总结发送给林青河。\n",
                "type 抱歉，我刚才发错了消息。\n",
            ]
        )
    )
    assert ws2.cmds == [], f"Repeated AI meta text must never reach OS, got {ws2.cmds}"
    assert any("已拦截向外部应用误输入助手状态" in r for r in ws2.replies)


def test_native_vad_transcript_enforces_readonly_and_blocks_slow_brain_bug_auto_insert(monkeypatch):
    import brain_host
    from test_qwen_native_vad import VOICE, _native_live, _NativeVadPeer, _RecordingClient, _until

    brain_host.as_brain_host(monkeypatch, "macos")
    monkeypatch.delenv("STARDIVE_SLOW_BRAIN", raising=False)

    class _FakeBugAnalysisProvider:
        supports_images = True

        async def stream(self, messages, *, images=(), max_tokens=2400, reasoning_effort=None):
            yield "交互逻辑本身就有明显bug：任务运行过程中只要检测到鼠标移动就会直接被打断。"

    async def run():
        # Case A: Native VAD complaint ("你是什么智障") with empty local_transcript MUST block `type` in Feishu!
        client1 = _RecordingClient()
        client1.session.platform, client1.session.capture_mode, client1.session.target_app = "macos", "screen", None
        client1.session.state = {"frontmost_app": "Feishu"}
        peer1 = _NativeVadPeer(
            vad_replies=[
                {
                    "transcript": "你是什么智障",
                    "reply": "type 你是什么智障\n",
                }
            ]
        )
        async with _native_live(monkeypatch, [peer1], client=client1) as (a1, c1, mic1, _dial1):
            await mic1.feed(12, VOICE)
            await _until(lambda: a1.turn is not None and a1.turn.done())
            assert c1.commands == [], f"Native VAD complaint must never type into Feishu: {c1.commands}"
            assert a1.stats["readonly_blocks"] >= 1

        # Case B: Native VAD bug analysis with frontmost Feishu MUST NOT auto-insert into Feishu chat!
        client2 = _RecordingClient()
        client2.session.platform, client2.session.capture_mode, client2.session.target_app = "macos", "screen", None
        client2.session.state = {"frontmost_app": "Feishu"}
        peer2 = _NativeVadPeer(
            vad_replies=[
                {
                    "transcript": "详细分析一下刚才为什么会乱发消息",
                    "reply": "done 简短快脑回答\n",
                }
            ]
        )
        async with _native_live(monkeypatch, [peer2], client=client2) as (a2, c2, mic2, _dial2):
            a2._slow_provider = _FakeBugAnalysisProvider()
            await mic2.feed(12, VOICE)
            await _until(lambda: a2.turn is not None and a2.turn.done())
            assert a2.stats["slow_brain_turns"] == 1
            assert c2.commands == [], f"Bug analysis must NEVER auto-insert into Feishu: {c2.commands}"
            assert any("交互逻辑本身就有明显bug" in ans for ans in c2.answers)

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 11. Compact-window L1 sticky ROI re-framing, calculator type guard & thrash recovery
# ---------------------------------------------------------------------------


def test_compact_window_l1_sticky_roi_reframes_when_window_expands(monkeypatch):
    import brain_host

    brain_host.as_brain_host(monkeypatch, "macos")

    class _ExpandingCompactWindowWS:
        def __init__(self, holder: list[Session | None]) -> None:
            self.holder = holder
            self.requests: list[dict] = []
            self.expanded = False

        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            s = self.holder[0]
            assert s is not None
            loop = asyncio.get_running_loop()
            mtype = msg.get("type")
            if mtype == "frame.request":
                req = dict(msg.get("data") or {})
                self.requests.append(req)
                reg = req.get("region")
                # Simulate client Capture.swift / frame.rs deterministic window-snap:
                # Only >= 450x450 requests trigger window-snap; smaller requests freeze at requested box!
                if isinstance(reg, list) and len(reg) == 4:
                    if reg[2] >= 450 and reg[3] >= 450:
                        crop = [180.0, 190.0, 560.0, 360.0] if self.expanded else [350.0, 200.0, 330.0, 326.0]
                    else:
                        crop = [float(v) for v in reg]
                else:
                    crop = None
                size = (992, 640) if crop is not None else (1376, 896)
                nseq = max(s.ring.seq, s.roi_ring.seq) + 1
                ts = s.clock.now() + 0.01
                meta: dict = {
                    "seq": nseq,
                    "width": size[0],
                    "height": size[1],
                    "display": 1,
                    "scale": 2,
                    "captured": ts,
                }
                if crop is not None:
                    meta["crop_region"] = crop
                loop.call_soon(s.media, HEADER.pack(1, ts, nseq) + _solid_frame((40, 48, 56), size=size))
                loop.call_soon(
                    lambda m=meta, t=ts: asyncio.create_task(
                        s.receive(
                            json.dumps(
                                {"type": "media.frame.meta", "id": f"m_{m['seq']}", "session": s.id, "ts": t, "data": m}
                            )
                        )
                    )
                )
            elif mtype == "computer.commands":
                for item in msg["data"]["cmds"]:
                    if "press cmd+2" in item["line"]:
                        self.expanded = True
                    ack = {
                        "type": "computer.command.results",
                        "data": {"results": [{"cmd_id": item["cmd_id"], "ok": True, "via": "cg"}]},
                    }
                    loop.call_soon(lambda a=ack: asyncio.create_task(s.receive(json.dumps(a))))
                    nseq = max(s.ring.seq, s.roi_ring.seq) + 1
                    ts = s.clock.now() + 0.02
                    meta = {
                        "seq": nseq,
                        "width": 1024,
                        "height": 640,
                        "display": 1,
                        "scale": 2,
                        "captured": ts,
                        "diff_tiles": [[300, 120, 45, 24, 18]],
                        "diff_tile_overflow": False,
                    }
                    loop.call_soon(s.media, HEADER.pack(1, ts, nseq) + _solid_frame((42, 50, 58)))
                    loop.call_soon(
                        lambda m=meta, t=ts: asyncio.create_task(
                            s.receive(
                                json.dumps(
                                    {
                                        "type": "media.frame.meta",
                                        "id": f"m_{m['seq']}",
                                        "session": s.id,
                                        "ts": t,
                                        "data": m,
                                    }
                                )
                            )
                        )
                    )

    async def run():
        holder: list[Session | None] = [None]
        ws = _ExpandingCompactWindowWS(holder)
        s = Session(Config(stt="none"), ws)
        holder[0] = s
        s.mode = "drive"
        s.modes.add("drive")
        s.platform = "macos"
        s.capture_mode = "screen"
        s.capabilities.update({"frame.inspect", "frame.inspect.region"})
        s.displays = {1: {"id": 1, "width_pt": 1512, "height_pt": 982, "scale": 2, "origin": [0, 0]}}
        adapter = _ScriptedRealtimeAdapter(
            [
                "click 500 360\n",  # step 0 (cruise): triggers L1 window-snap -> compact [350, 200, 330, 326]
                "key cmd+2\n",  # step 1 (L1 compact): expands window horizontally to Scientific mode!
                "done 已展开科学计算器并看到完整窗口\n",  # step 2: MUST receive expanded [180, 190, 560, 360]!
            ]
        )
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:", enable_roi_guard=False, heartbeat_s=0.1)
        s.live = agent
        await agent.start()
        s.media(HEADER.pack(1, 0.1, 1) + _solid_frame((40, 48, 56)))
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 2, "captured": 0.1},
                }
            )
        )
        await agent._run_utterance(None, "切到科学模式", text_input=True)
        await agent.close()
        return ws, adapter

    ws, adapter = asyncio.run(run())
    assert len(ws.requests) == 2
    assert ws.requests[0]["region"][2:] == [500, 500]
    # Sticky refresh on a compact L1 window MUST re-issue a 500x500 window-snap instead of freezing 330x326!
    assert ws.requests[1]["region"][2:] == [500, 500]
    assert adapter.crop_regions[1] == (350.0, 200.0, 330.0, 326.0)
    assert adapter.crop_regions[2] == (180.0, 190.0, 560.0, 360.0)


def test_calculator_word_function_type_guard_and_on_demand_guidance(monkeypatch):
    import brain_host

    brain_host.as_brain_host(monkeypatch, "macos")

    assert is_calculator_compute_goal("打开计算器计算二倍根号2等于多少") is True
    assert is_calculator_compute_goal("用科学计算器算 sin 30 度") is True
    assert is_calculator_compute_goal("在终端用 Python 计算 sqrt(2)") is False
    assert is_calculator_compute_goal("在 Excel 表格里输入 SQRT 公式") is False

    assert looks_like_calculator_word_function_type("2*sqrt(2)=") is True
    assert looks_like_calculator_word_function_type("sqrt(2)") is True
    assert looks_like_calculator_word_function_type("sin(30)") is True
    assert looks_like_calculator_word_function_type("=SQRT(2)") is False
    assert looks_like_calculator_word_function_type("2*2^0.5=") is False
    assert looks_like_calculator_word_function_type("123+456=") is False

    # Trace sanitizer must allow the new guard receipt.
    line = format_agent_trace(
        agent="stardive",
        sid="ab12cd34",
        ev="step",
        verbs=["type"],
        ctrl="observe",
        rcpt=["calc_word_func_in_type"],
    )
    assert sanitize_agent_trace_line(line) is not None

    class _RecordCalcWS:
        def __init__(self, holder: list[Session | None]) -> None:
            self.holder = holder
            self.cmds: list[str] = []

        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            s = self.holder[0]
            if msg.get("type") == "computer.commands" and s is not None:
                loop = asyncio.get_running_loop()
                for item in msg["data"]["cmds"]:
                    self.cmds.append(item["line"])
                    ack = {
                        "type": "computer.command.results",
                        "data": {
                            "results": [
                                {
                                    "cmd_id": item["cmd_id"],
                                    "ok": True,
                                    "via": "hid-events",
                                    "observed": {"via": "hid-events", "ax_result": "insertion_verified"},
                                }
                            ]
                        },
                    }
                    loop.call_soon(lambda a=ack: asyncio.create_task(s.receive(json.dumps(a))))

    async def run():
        holder: list[Session | None] = [None]
        ws = _RecordCalcWS(holder)
        s = Session(Config(stt="none"), ws)
        holder[0] = s
        s.mode = "drive"
        s.modes.add("drive")
        s.platform = "macos"
        s.capture_mode = "screen"
        adapter = _ScriptedRealtimeAdapter(
            [
                "type 2*sqrt(2)=\n",  # MUST be intercepted before hitting Calculator!
                "type 2*2^0.5=\n",  # Valid numeric/operator expression passes cleanly.
                "done 计算结果为 2.828427\n",
            ]
        )
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:", enable_roi_guard=False, heartbeat_s=0.1)
        s.live = agent
        await agent.start()
        s.media(HEADER.pack(1, 0.1, 1) + _solid_frame((30, 35, 42)))
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 2, "captured": 0.1},
                }
            )
        )
        await agent._run_utterance(None, "打开计算器计算二倍根号2等于多少", text_input=True)
        await agent.close()
        return ws, adapter

    ws, adapter = asyncio.run(run())
    assert any("[计算器操作要点：" in t and "key cmd+2" in t and "key option+v" in t for t in adapter.texts)
    assert any("防误输拦截：桌面计算器不支持直接键入英文函数名" in t for t in adapter.texts)
    assert len(ws.cmds) == 1
    assert "sqrt" not in ws.cmds[0]
    assert "2*2^0.5=" in ws.cmds[0]


def test_task_progress_localized_click_thrash_warns_at_8_and_halts_before_24():
    prog = TaskProgress(stall_limit=5.0)
    base_img = Image.new("RGB", (1024, 640), (48, 52, 60))
    base_jpeg = _jpeg_bytes(base_img)
    base_luma = bytes([52] * 1024)
    prog.seed_initial_state(base_jpeg, frame_luma=base_luma, page_key=("Calculator", ""))

    # Simulate distinct button clicks across a compact keypad: each click updates only a small
    # display patch (distinct fine_hash per step, <8% full-screen luma change -> small_local_change).
    verdicts = []
    prev_jpeg = base_jpeg
    prev_luma = base_luma
    for i in range(1, 19):
        step_img = base_img.copy()
        ImageDraw.Draw(step_img).rectangle([420, 120, 444 + i * 2, 144], fill=(220, 220, (120 + i * 7) % 255))
        after_jpeg = _jpeg_bytes(step_img)
        after_luma = bytearray(base_luma)
        after_luma[100 + i] = 180
        after_luma_bytes = bytes(after_luma)
        v = prog.evaluate_step(
            verbs=["click"],
            receipts=["click->dispatched_check_new_frame"],
            action_signatures=[f"click@{10 + i * 2},{20 + (i % 4) * 3}"],
            before_jpeg=prev_jpeg,
            after_jpeg=after_jpeg,
            before_luma=prev_luma,
            after_luma=after_luma_bytes,
            page_key=("Calculator", ""),
            verified_pixel_change=True,
            click_points=[(200 + i * 35, 300 + (i % 4) * 45)],
            click_frame_size=(1024, 640),
        )
        verdicts.append(v)
        prev_jpeg = after_jpeg
        prev_luma = after_luma_bytes
        if v.should_halt:
            break

    # Steps 1..7 stay clean (no premature stall on normal multi-button input).
    assert all(not v.should_halt and v.stall_score == 0.0 for v in verdicts[:7])
    # Step 8 triggers 1-shot Watchdog reflection without halting yet.
    assert verdicts[7].should_halt is False
    hint = prog.next_hint(prev_jpeg)
    assert "已在当前局部面板连续点击多步仍未完成目标" in hint
    assert "key escape" in hint
    # Continuing to click blindly halts cleanly well before 24 steps!
    assert verdicts[-1].should_halt is True
    assert verdicts[-1].halt_reason == "localized_click_thrash"
    assert len(verdicts) < 20
    assert "在局部控件区连续点击多步仍未达成目标" in prog.limit_message("stall:localized_click_thrash", action_steps=17)

    # Switching apps (`open`) resets localized click counter cleanly.
    prog2 = TaskProgress(stall_limit=5.0)
    prog2.seed_initial_state(base_jpeg, frame_luma=base_luma, page_key=("Calculator", ""))
    prev_jpeg2 = base_jpeg
    prev_luma2 = base_luma
    for i in range(6):
        step_img = base_img.copy()
        ImageDraw.Draw(step_img).rectangle([420, 120, 444 + i * 2, 144], fill=(210, 210, (100 + i * 11) % 255))
        after_jpeg = _jpeg_bytes(step_img)
        after_luma = bytearray(base_luma)
        after_luma[200 + i] = 190
        after_luma_bytes = bytes(after_luma)
        prog2.evaluate_step(
            verbs=["click"],
            receipts=["click->dispatched_check_new_frame"],
            action_signatures=[f"click@{10 + i * 3},30"],
            before_jpeg=prev_jpeg2,
            after_jpeg=after_jpeg,
            before_luma=prev_luma2,
            after_luma=after_luma_bytes,
            page_key=("Calculator", ""),
            verified_pixel_change=True,
            click_points=[(200 + i * 40, 400)],
            click_frame_size=(1024, 640),
        )
        prev_jpeg2 = after_jpeg
        prev_luma2 = after_luma_bytes
    assert prog2.consecutive_localized_clicks == 6
    prog2.evaluate_step(
        verbs=["open"],
        receipts=["open->dispatched_check_new_frame"],
        action_signatures=["open:notes"],
        before_jpeg=prev_jpeg2,
        after_jpeg=prev_jpeg2,
        before_luma=prev_luma2,
        after_luma=prev_luma2,
        page_key=("Notes", ""),
        verified_pixel_change=True,
    )
    assert prog2.consecutive_localized_clicks == 0


# ---------------------------------------------------------------------------
# 10. Pre-click premature type guard, subject long-body guard, tab no-change
#     hint, pre-draw high-res inspect, and segmented time-picker guidance
# ---------------------------------------------------------------------------


def test_focus_policy_recipient_goal_intent_and_subject_long_body_guard():
    from freefall.stardive.focus_policy import (
        is_schedule_or_time_picker_goal,
        should_block_type_in_recipient_field,
        should_block_type_in_subject_field,
    )

    # Cross-turn follow-up ("主题和正文都是新年快乐") must block even short non-email text in recipient field.
    assert should_block_type_in_recipient_field(
        "新年快乐",
        prior_recipient_selected=False,
        goal_text="主题和正文都是新年快乐",
    )
    # Still permits real email addresses and explicit recipient additions.
    assert not should_block_type_in_recipient_field(
        "linqinghe@example.com",
        prior_recipient_selected=False,
        goal_text="收件人 linqinghe@example.com，主题新年快乐",
    )
    assert not should_block_type_in_recipient_field(
        "林清河",
        prior_recipient_selected=False,
        goal_text="给林清河发邮件",
    )

    # Single-line subject field allows short subjects, blocks long multi-sentence body prose
    # and body-only goals.
    assert not should_block_type_in_subject_field("新年快乐", goal_text="主题和正文都是新年快乐")
    assert not should_block_type_in_subject_field("Q4 架构复盘纪要", goal_text="主题写 Q4 架构复盘纪要")
    long_greeting = (
        "亲爱的朋友，值此新春佳节之际，祝愿您在新的一年里身体健康、阖家幸福、事业蒸蒸日上、"
        "万事如意，愿每一天都充满阳光与喜悦，期待来年继续携手同行，共创精彩新篇章！"
    )
    assert should_block_type_in_subject_field(long_greeting, goal_text="发送200字新年祝词")
    assert should_block_type_in_subject_field("祝您新春快乐，万事顺遂！", goal_text="正文写一段祝福语")

    # Schedule / time-picker goal semantics.
    assert is_schedule_or_time_picker_goal("新建明天3点到4点的日程，产品复盘会，提前15分钟提醒")
    assert is_schedule_or_time_picker_goal("Schedule a 3pm-4pm review meeting tomorrow with 15 min reminder")
    assert not is_schedule_or_time_picker_goal("打开微信给林清河发个你好")


def test_tab_no_visual_change_hint_and_draw_box_clamping():
    from freefall.agent_trace import normalize_receipt
    from freefall.live.qwen_direct import (
        _is_roi_fullscreen_coord_echo,
        _no_visual_change_hint,
        _pre_draw_inspect_plan,
    )
    from freefall.stardive.dsl import ActionCommand, parse_dsl_line

    tab_hint = _no_visual_change_hint(ActionCommand("key", {"combo": "tab"}, raw="key tab"))
    assert "禁止继续反复按 tab" in tab_hint
    assert "鼠标点击" in tab_hint
    shift_tab_hint = _no_visual_change_hint(ActionCommand("key", {"combo": "shift+tab"}, raw="key shift+tab"))
    assert "shift+tab" in shift_tab_hint

    # Wide table-row draw_box normalizes corner format and clamps overflow past 1000.
    row_box = parse_dsl_line("draw_box 95 630 885 675 G783")
    assert row_box is not None and row_box.args["x"] == 95 and row_box.args["w"] == 790 and row_box.args["h"] == 45
    clamped = parse_dsl_line("draw_box 200 300 900 50")
    assert clamped is not None and clamped.args["x"] == 200 and clamped.args["w"] == 800 and clamped.args["h"] == 50

    # Wide draw_box requests full-screen high-res; compact draw_box requests padded ROI.
    wide_req, wide_origin = _pre_draw_inspect_plan(row_box, can_roi=True)
    assert wide_req is None and wide_origin is None

    small_box = parse_dsl_line("draw_box 620 420 90 40 按钮")
    assert small_box is not None
    small_req, small_origin = _pre_draw_inspect_plan(small_box, can_roi=True)
    assert small_req is not None and small_req.exact_region is not None and small_origin == (620, 420)
    rx, ry, rw, rh = small_req.exact_region
    assert rx <= 620 and ry <= 420 and rx + rw >= 710 and ry + rh >= 460

    # Echo detector covers draw_box / draw_circle inside an offset ROI.
    assert _is_roi_fullscreen_coord_echo(
        ActionCommand("draw_box", {"x": 620, "y": 420, "w": 90, "h": 40}, raw="draw_box 620 420 90 40"),
        (620, 420),
        (450.0, 270.0, 420.0, 340.0),
    )
    assert normalize_receipt("type->focus_in_subject_field") == "focus_in_subject_field"


def test_qwen_direct_pre_click_blocks_premature_type_and_subject_long_body():
    """After pre_click_roi intercepts a cruise click, skipping straight to `type` while focus is on a
    non-text/unknown control must be blocked (`pre_click_not_executed`), and typing long body prose while
    focused in a single-line Subject field must be blocked (`focus_in_subject_field`) and exit ROI."""
    long_body = (
        "亲爱的朋友，值此新春佳节之际，祝愿您在新的一年里身体健康、阖家幸福、"
        "事业蒸蒸日上、万事如意，愿每一天都充满阳光与喜悦！"
    )

    class _FormWS:
        def __init__(self, holder: list[Session | None]) -> None:
            self.holder = holder
            self.dispatched: list[str] = []
            self._color_step = 0

        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            s = self.holder[0]
            assert s is not None
            loop = asyncio.get_running_loop()
            mtype = msg.get("type")
            if mtype == "frame.request":
                req = dict(msg.get("data") or {})
                reg = req.get("region")
                self._color_step += 1
                size = (992, 640) if reg else (1376, 896)
                img = _solid_frame((40 + self._color_step * 9, 55, 70), size=size)
                nseq = max(s.ring.seq, s.roi_ring.seq) + 1
                ts = s.clock.now() + 0.01
                meta: dict = {
                    "seq": nseq,
                    "width": size[0],
                    "height": size[1],
                    "display": 1,
                    "scale": 2,
                    "captured": ts,
                }
                if reg:
                    meta["crop_region"] = [float(v) for v in reg]
                loop.call_soon(s.media, HEADER.pack(1, ts, nseq) + img)
                loop.call_soon(
                    lambda m=meta, t=ts: asyncio.create_task(
                        s.receive(
                            json.dumps(
                                {"type": "media.frame.meta", "id": f"m_{m['seq']}", "session": s.id, "ts": t, "data": m}
                            )
                        )
                    )
                )
            elif mtype == "computer.commands":
                for item in msg["data"]["cmds"]:
                    line = item["line"]
                    self.dispatched.append(line)
                    if line.startswith("click "):
                        if s.state.get("ax_focus", {}).get("title") == "主题":
                            s.state["ax_focus"] = {"role": "AXTextArea", "title": "正文"}
                        else:
                            s.state["ax_focus"] = {"role": "AXTextField", "title": "主题"}
                    ack = {
                        "type": "computer.command.results",
                        "data": {
                            "results": [
                                {
                                    "cmd_id": item["cmd_id"],
                                    "ok": True,
                                    "via": "ax" if line.startswith("type ") else "cg",
                                    "effect": "verified" if line.startswith("type ") else "dispatched",
                                }
                            ]
                        },
                    }
                    loop.call_soon(lambda a=ack: asyncio.create_task(s.receive(json.dumps(a))))
                    self._color_step += 1

                    async def _push_changed(step_n: int = self._color_step) -> None:
                        await asyncio.sleep(0.01)
                        nseq = max(s.ring.seq, s.roi_ring.seq) + 1
                        ts = s.clock.now()
                        img = _solid_frame((60 + step_n * 11, 90, 120), size=(1024, 640))
                        s.media(HEADER.pack(1, ts, nseq) + img)
                        await s.receive(
                            json.dumps(
                                {
                                    "type": "media.frame.meta",
                                    "id": f"m_{nseq}",
                                    "session": s.id,
                                    "ts": ts,
                                    "data": {
                                        "seq": nseq,
                                        "width": 1024,
                                        "height": 640,
                                        "display": 1,
                                        "scale": 2,
                                        "captured": ts,
                                    },
                                }
                            )
                        )

                    loop.create_task(_push_changed())

    async def run():
        holder: list[Session | None] = [None]
        ws = _FormWS(holder)
        s = Session(Config(stt="none"), ws)
        holder[0] = s
        s.mode = "drive"
        s.modes.add("drive")
        s.capture_mode = "screen"
        s.capabilities.update({"frame.inspect", "frame.inspect.region"})
        s.displays = {1: {"id": 1, "width_pt": 1440, "height_pt": 900, "scale": 2, "origin": [0, 0]}}
        # Start on a non-text popover button (e.g. Calendar popover before clicking a time/text field).
        s.state = {
            "frontmost_app": "Mail",
            "ax_focus": {"role": "AXButton", "title": "新邮件"},
        }
        adapter = _ScriptedRealtimeAdapter(
            [
                "click 300 260\n",  # step 0 (cruise) -> intercepted by pre_click_roi
                "type 新年快乐\n",  # step 1 (roi=1, AXButton) -> BLOCKED (pre_click_not_executed!)
                "click 480 420\n",  # step 2 (roi=1) -> real click focuses single-line 主题
                f"type {long_body}\n",  # step 3 (roi=1, 主题) -> BLOCKED (focus_in_subject_field) & exits ROI!
                "click 400 620\n",  # step 4 (full-screen inspect) -> click focuses 正文
                f"type {long_body}\n",  # step 5 -> succeeds in 正文!
                "done 已填好正文\n",
            ]
        )
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:", enable_roi_guard=False, heartbeat_s=0.1)
        s.live = agent
        await agent.start()
        s.media(HEADER.pack(1, 0.1, 1) + _solid_frame((20, 30, 40)))
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 2, "captured": 0.1},
                }
            )
        )
        await agent._run_utterance(None, "正文写一段新春祝词", text_input=True)
        await agent.close()
        return ws, adapter

    ws, adapter = asyncio.run(run())
    dispatched_types = [c for c in ws.dispatched if c.startswith("type ")]
    assert len(dispatched_types) == 1, ws.dispatched
    assert "亲爱的朋友" in dispatched_types[0]
    assert any("尚未真正点击" in t for t in adapter.texts)
    assert any("单行主题栏" in t for t in adapter.texts)
    assert adapter.crop_regions[4] is None, f"expected full-screen frame after subject guard: {adapter.crop_regions}"


def test_qwen_direct_pre_draw_inspect_upgrades_cruise_draw_box_for_wide_and_compact_targets():
    """Overlay `draw_box` emitted on a low-res cruise frame triggers 1-shot high-res inspect first
    (even on readonly annotation goals): wide boxes upgrade to full-screen high-res; compact boxes
    upgrade to a padded high-res ROI and remap local coordinates back to full-screen 0..1000."""

    async def _run_case(first_cmd: str, second_cmd: str, *, expect_roi: bool):
        sent_ink: list[dict] = []
        frame_requests: list[dict] = []
        holder: list[Session | None] = [None]

        class _DrawWS:
            def __init__(self) -> None:
                self._step = 0

            async def send(self, raw: str) -> None:
                msg = json.loads(raw)
                s = holder[0]
                assert s is not None
                loop = asyncio.get_running_loop()
                mtype = msg.get("type")
                if mtype == "ink.draw":
                    sent_ink.append(dict(msg.get("data") or {}))
                elif mtype == "frame.request":
                    req = dict(msg.get("data") or {})
                    frame_requests.append(req)
                    reg = req.get("region")
                    self._step += 1
                    size = (992, 640) if reg else (1376, 896)
                    img = _solid_frame((80 + self._step * 10, 90, 100), size=size)
                    nseq = max(s.ring.seq, s.roi_ring.seq) + 1
                    ts = s.clock.now() + 0.01
                    meta: dict = {
                        "seq": nseq,
                        "width": size[0],
                        "height": size[1],
                        "display": 1,
                        "scale": 2,
                        "captured": ts,
                    }
                    if reg:
                        meta["crop_region"] = [float(v) for v in reg]
                    loop.call_soon(s.media, HEADER.pack(1, ts, nseq) + img)
                    loop.call_soon(
                        lambda m=meta, t=ts: asyncio.create_task(
                            s.receive(
                                json.dumps(
                                    {
                                        "type": "media.frame.meta",
                                        "id": f"m_{m['seq']}",
                                        "session": s.id,
                                        "ts": t,
                                        "data": m,
                                    }
                                )
                            )
                        )
                    )

        ws = _DrawWS()
        s = Session(Config(stt="none"), ws)
        holder[0] = s
        s.mode = "drive"
        s.modes.add("drive")
        s.capture_mode = "screen"
        s.capabilities.update({"frame.inspect", "frame.inspect.region", "ink.norm1000"})
        s.displays = {1: {"id": 1, "width_pt": 1440, "height_pt": 900, "scale": 2, "origin": [0, 0]}}
        adapter = _ScriptedRealtimeAdapter(
            [
                f"{first_cmd}\ndone 已框出\n",  # step 0 (cruise) -> intercepted by pre_draw_inspect!
                f"{second_cmd}\ndone 已框出\n",  # step 1 (high-res) -> draws once accurately!
            ]
        )
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:", enable_roi_guard=False, heartbeat_s=0.1)
        s.live = agent
        await agent.start()
        s.media(HEADER.pack(1, 0.1, 1) + _solid_frame((25, 35, 45)))
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 2, "captured": 0.1},
                }
            )
        )
        await agent._run_utterance(None, "帮我把最短的这一行框起来", text_input=True)
        await agent.close()

        rects = [m for m in sent_ink if m.get("shape") == "rect"]
        assert len(frame_requests) == 1
        assert (frame_requests[0].get("region") is not None) is expect_roi
        assert len(rects) == 1
        return rects[0], frame_requests[0]

    # Case 1: Wide table row box -> full-screen high-res inspect, exact full-screen rect emitted once.
    wide_rect, _ = asyncio.run(
        _run_case("draw_box 95 630 790 45 最短", "draw_box 98 632 784 42 最短", expect_roi=False)
    )
    assert wide_rect["params"]["x"] == 98 and wide_rect["params"]["w"] == 784

    # Case 2: Compact button box -> padded ROI high-res inspect, local coords remapped back to full-screen.
    compact_rect, req = asyncio.run(
        _run_case("draw_box 620 420 90 40 按钮", "draw_box 400 450 200 120 按钮", expect_roi=True)
    )
    rx, ry, rw, rh = req["region"]
    assert rx <= compact_rect["params"]["x"] <= rx + rw
    assert ry <= compact_rect["params"]["y"] <= ry + rh


def test_qwen_direct_schedule_goal_injects_time_picker_guidance():
    """Segmented date/time picker guidance is injected once on schedule/reminder goals and omitted otherwise."""

    async def _run(goal: str) -> list[str]:
        class _NoopWS:
            async def send(self, raw: str) -> None:
                return

        s = Session(Config(stt="none"), _NoopWS())
        s.mode = "drive"
        s.modes.add("drive")
        s.capture_mode = "screen"
        adapter = _ScriptedRealtimeAdapter(["done 已完成\n"])
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:", enable_roi_guard=False, heartbeat_s=0.1)
        s.live = agent
        await agent.start()
        s.media(HEADER.pack(1, 0.1, 1) + _solid_frame((30, 40, 50)))
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 2, "captured": 0.1},
                }
            )
        )
        await agent._run_utterance(None, goal, text_input=True)
        await agent.close()
        return adapter.texts

    sched_texts = asyncio.run(_run("创建明天3点到4点的日程，产品复盘会，提前15分钟提醒"))
    assert any("15:00-16:00" in t and "分段日期/时间控件" in t for t in sched_texts)

    plain_texts = asyncio.run(_run("打开备忘录写一段项目笔记"))
    assert all("分段日期/时间控件" not in t for t in plain_texts)


# ---------------------------------------------------------------------------
# 11. Apple Mail sid=043c2992 regression: semantic field IDs, mid-turn
#     pre_click_roi premature-type block (even with blank ax_focus title),
#     and blank-body click recognized via AX focus transition (0 pixel diff)
# ---------------------------------------------------------------------------


def test_semantic_field_ids_and_mid_turn_pre_click_type_and_zero_pixel_focus_transition():
    assert classify_ax_focus({"role": "AXTextField", "title": "toField"}).kind == "recipient"
    assert classify_ax_focus({"role": "AXTextField", "title": "cc_field"}).kind == "recipient"
    assert classify_ax_focus({"role": "AXTextField", "title": "subjectField"}).kind == "subject"

    static_cruise_jpeg = _solid_frame((250, 250, 250), size=(1024, 640))
    static_roi_jpeg = _solid_frame((250, 250, 250), size=(992, 640))

    class _BlankBodyMailWS:
        def __init__(self, holder: list[Session | None]) -> None:
            self.holder = holder
            self.dispatched: list[str] = []
            self._step = 0

        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            s = self.holder[0]
            assert s is not None
            loop = asyncio.get_running_loop()
            mtype = msg.get("type")
            if mtype == "frame.request":
                req = dict(msg.get("data") or {})
                reg = req.get("region")
                size = (992, 640) if reg else (1376, 896)
                img = static_roi_jpeg if reg else _solid_frame((250, 250, 250), size=size)
                nseq = max(s.ring.seq, s.roi_ring.seq) + 1
                ts = s.clock.now() + 0.01
                meta: dict = {
                    "seq": nseq,
                    "width": size[0],
                    "height": size[1],
                    "display": 1,
                    "scale": 2,
                    "captured": ts,
                }
                if reg:
                    meta["crop_region"] = [float(v) for v in reg]
                loop.call_soon(s.media, HEADER.pack(1, ts, nseq) + img)
                loop.call_soon(
                    lambda m=meta, t=ts: asyncio.create_task(
                        s.receive(
                            json.dumps(
                                {"type": "media.frame.meta", "id": f"m_{m['seq']}", "session": s.id, "ts": t, "data": m}
                            )
                        )
                    )
                )
            elif mtype == "computer.commands":
                for item in msg["data"]["cmds"]:
                    line = item["line"]
                    self.dispatched.append(line)
                    is_click = line.startswith("click ")
                    if is_click:
                        # Clicking the blank white compose body moves AX focus from AXTextField -> AXWebArea
                        # while leaving the captured frame visually identical (0 pixel diff!).
                        s.state["ax_focus"] = {"role": "AXWebArea", "title": ""}
                        s.state_seq = int(getattr(s, "state_seq", 0)) + 1
                    ack = {
                        "type": "computer.command.results",
                        "data": {
                            "results": [
                                {
                                    "cmd_id": item["cmd_id"],
                                    "ok": True,
                                    "via": "ax" if line.startswith("type ") else "cg",
                                    "effect": "verified" if line.startswith("type ") else "dispatched",
                                }
                            ]
                        },
                    }
                    loop.call_soon(lambda a=ack: asyncio.create_task(s.receive(json.dumps(a))))
                    self._step += 1

                    async def _push_post_frame(click_no_diff: bool = is_click, step_n: int = self._step) -> None:
                        await asyncio.sleep(0.01)
                        nseq = max(s.ring.seq, s.roi_ring.seq) + 1
                        ts = s.clock.now()
                        # For the blank-body click, emit an IDENTICAL white JPEG (0 pixel diff).
                        img = (
                            static_cruise_jpeg
                            if click_no_diff
                            else _solid_frame((220 - step_n * 7, 235, 245), size=(1024, 640))
                        )
                        s.media(HEADER.pack(1, ts, nseq) + img)
                        await s.receive(
                            json.dumps(
                                {
                                    "type": "media.frame.meta",
                                    "id": f"m_{nseq}",
                                    "session": s.id,
                                    "ts": ts,
                                    "data": {
                                        "seq": nseq,
                                        "width": 1024,
                                        "height": 640,
                                        "display": 1,
                                        "scale": 2,
                                        "captured": ts,
                                    },
                                }
                            )
                        )

                    loop.create_task(_push_post_frame())

    async def run():
        holder: list[Session | None] = [None]
        ws = _BlankBodyMailWS(holder)
        s = Session(Config(stt="none"), ws)
        holder[0] = s
        s.mode = "drive"
        s.modes.add("drive")
        s.capture_mode = "screen"
        s.capabilities.update({"frame.inspect", "frame.inspect.region"})
        s.displays = {1: {"id": 1, "width_pt": 1440, "height_pt": 900, "scale": 2, "origin": [0, 0]}}
        # Simulate an unlabeled native text field (blank title) as in Apple Mail prior to AXTitleUIElement fix.
        s.state = {
            "frontmost_app": "Mail",
            "ax_focus": {"role": "AXTextField", "title": ""},
        }
        adapter = _ScriptedRealtimeAdapter(
            [
                "type linqinghe@example.com\n",  # step 0 -> types recipient
                "click 400 500\n",  # step 1 (cruise) -> pre_click_roi (click NOT executed!)
                "type 新年快乐\n",  # step 2 (roi=1) -> MUST BE BLOCKED (pre_click_not_executed) even with blank title!
                "click 500 500\n",  # step 3 (roi=1) -> clicks blank white body (0 pixel diff, AX focus -> AXWebArea!)
                "type 新年快乐\n",  # step 4 -> types cleanly into AXWebArea body!
                "done 已填好收件人与正文\n",
            ]
        )
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:", enable_roi_guard=False, heartbeat_s=0.1)
        s.live = agent
        await agent.start()
        s.media(HEADER.pack(1, 0.1, 1) + static_cruise_jpeg)
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 2, "captured": 0.1},
                }
            )
        )
        await agent._run_utterance(None, "收件人 linqinghe@example.com 正文新年快乐", text_input=True)
        await agent.close()
        return ws, adapter

    ws, adapter = asyncio.run(run())
    typed = [c for c in ws.dispatched if c.startswith("type ")]
    # Step 3 premature `type 新年快乐` was blocked; only recipient + body (after focus moved to AXWebArea) dispatched!
    assert len(typed) == 2, ws.dispatched
    assert "linqinghe@example.com" in typed[0]
    assert "新年快乐" in typed[1]
    assert any("尚未真正点击" in t for t in adapter.texts)
    # Step 4 click moved AX focus to AXWebArea despite 0 pixel diff -> must NOT emit "画面零变化" warning!
    assert all("画面零变化" not in t for t in adapter.texts)


def test_native_vad_voice_delivers_calc_and_schedule_guidance_on_step1_and_cruise_focus_note(monkeypatch):
    """Regression for 3√3 / calendar / mail voice traces:
    1. `is_calculator_compute_goal` matches unicode radical symbols (`√`, `∛`).
    2. `step_native_turn` on idx==0 consumes `iter_deltas()` without calling `stream_turn()`,
       so `calc_note` and `schedule_note` must NOT burn their one-shot flags on idx==0;
       they must be delivered on idx==1 when `stream_turn()` actually transmits `user_text`.
    3. Non-ROI cruise steps (`pending_pcm is None`) must still carry `focus_note` in `step_text`.
    """
    import brain_host

    brain_host.as_brain_host(monkeypatch, "macos")

    assert is_calculator_compute_goal("3√3") is True
    assert is_calculator_compute_goal("算一下3√3") is True
    assert is_calculator_compute_goal("帮我计算 ∛27") is True
    assert is_calculator_compute_goal("在终端用 Python 算 √3") is False

    class _AckAndFrameWS:
        def __init__(
            self,
            holder: list[Session | None],
            *,
            app_after_open: str,
            focus_after_open: dict | None = None,
        ) -> None:
            self.holder = holder
            self.app_after_open = app_after_open
            self.focus_after_open = focus_after_open
            self.cmds: list[str] = []

        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            s = self.holder[0]
            if msg.get("type") == "computer.commands" and s is not None:
                loop = asyncio.get_running_loop()
                for item in msg["data"]["cmds"]:
                    self.cmds.append(item["line"])
                    s.state["frontmost_app"] = self.app_after_open
                    if self.focus_after_open is not None:
                        s.state["ax_focus"] = dict(self.focus_after_open)
                    ack = {
                        "type": "computer.command.results",
                        "data": {
                            "results": [
                                {
                                    "cmd_id": item["cmd_id"],
                                    "ok": True,
                                    "via": "workspace",
                                    "observed": {
                                        "via": "workspace",
                                        "open": "app",
                                        "opened_app": self.app_after_open,
                                    },
                                }
                            ]
                        },
                    }
                    loop.call_soon(lambda a=ack: asyncio.create_task(s.receive(json.dumps(a))))

                    async def _push_frame() -> None:
                        await asyncio.sleep(0.01)
                        nseq = max(s.ring.seq, s.roi_ring.seq) + 1
                        ts = s.clock.now()
                        s.media(HEADER.pack(1, ts, nseq) + _solid_frame((60 + nseq * 15, 70, 80)))
                        await s.receive(
                            json.dumps(
                                {
                                    "type": "media.frame.meta",
                                    "id": f"m_{nseq}",
                                    "session": s.id,
                                    "ts": ts,
                                    "data": {
                                        "seq": nseq,
                                        "width": 1024,
                                        "height": 640,
                                        "display": 1,
                                        "scale": 2,
                                        "captured": ts,
                                    },
                                }
                            )
                        )

                    loop.create_task(_push_frame())

    async def run_native_voice_case(
        *,
        transcript: str,
        step0_output: str,
        step1_output: str,
        app_after_open: str,
        focus_after_open: dict | None = None,
    ) -> list[str]:
        holder: list[Session | None] = [None]
        ws = _AckAndFrameWS(holder, app_after_open=app_after_open, focus_after_open=focus_after_open)
        s = Session(Config(stt="none"), ws)
        holder[0] = s
        s.mode = "drive"
        s.modes.add("drive")
        s.platform = "macos"
        s.capture_mode = "screen"
        s.capabilities.add("input.open_app")
        s.displays = {1: {"id": 1, "width_pt": 1440, "height_pt": 900, "scale": 2, "origin": [0, 0]}}
        s.state = {"frontmost_app": "Desktop", "ax_focus": None}
        adapter = _ScriptedRealtimeAdapter([step1_output])
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:", enable_roi_guard=False, heartbeat_s=0.1)
        s.live = agent
        await agent.start()
        s.media(HEADER.pack(1, 0.1, 1) + _solid_frame((25, 30, 35)))
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 2, "captured": 0.1},
                }
            )
        )
        raw_frames = s.ring.latest(1)
        assert raw_frames
        raw_frame0 = raw_frames[0]
        cancel_ev = asyncio.Event()

        class _FakeNativeVoiceTurn:
            raw_frame = raw_frame0
            scaled_frame = None
            cancel_event = cancel_ev
            voiced_ms = 900
            uploaded_frames = ()
            frame_discarded = False
            session_ws = None

            def __init__(self) -> None:
                self.transcript = transcript
                self.transcript_partial = ""

            def stop_tx(self) -> None:
                return None

            def has_discarded_frame(self) -> bool:
                return False

            async def iter_deltas(self, **kwargs):
                yield step0_output

        await agent._run_utterance(None, "", text_input=False, native_vad_turn=_FakeNativeVoiceTurn())
        await agent.close()
        return adapter.texts

    calc_texts = asyncio.run(
        run_native_voice_case(
            transcript="算一下3√3",
            step0_output="open Calculator\n",
            step1_output="done 5.196\n",
            app_after_open="Calculator",
        )
    )
    assert len(calc_texts) == 1
    assert "计算器操作要点" in calc_texts[0]
    assert "优先直接用键盘输入" in calc_texts[0]
    assert "key option+v" in calc_texts[0]

    sched_texts = asyncio.run(
        run_native_voice_case(
            transcript="明天3点到4点产品复盘会提前15分钟提醒",
            step0_output="open Calendar\n",
            step1_output="done 已安排日程\n",
            app_after_open="Calendar",
            focus_after_open={"role": "AXTextField", "title": "收件人"},
        )
    )
    assert len(sched_texts) == 1
    assert "日程与日期/时间选择器要点" in sched_texts[0]
    # Cruise frame (non-ROI) also carries focus_note on wire.
    assert "当前焦点控件" in sched_texts[0]
    assert "仍在收件人/地址栏内" in sched_texts[0]


def test_itinerary_slow_brain_routing_midturn_pre_click_done_and_hollow_done_guard(monkeypatch):
    """Problem 1 regressions:
    1. Structured itinerary/planning routes to slow_brain without auto-inserting into foreground chat,
       while keeping calendar time-picker and live ticket/price lookup on fast desktop control.
    2. Mid-turn `click -> scheduled_inspect` followed by `done` (even containing '没有问题') is intercepted.
    3. Hollow-promise / 0-action fake-deliverable `done` is intercepted once via `hollow_done_retry`.
    """
    from freefall.stardive.focus_policy import looks_like_hollow_deliverable_done, looks_like_hollow_promise_done
    from freefall.stardive.slow_brain import (
        SLOW_BRAIN_SYSTEM_PROMPT,
        is_slow_brain_qa_intent,
        should_auto_insert_slow_reply,
    )

    assert is_slow_brain_qa_intent("给我制定一个5天4晚的北京去成都的行程") is True
    assert is_slow_brain_qa_intent("帮我规划一份7天日本关西自由行攻略") is True
    assert is_slow_brain_qa_intent("帮我把上面的会议纪要详细总结一下") is True
    assert is_slow_brain_qa_intent("帮我安排明天下午3点到4点的会议") is False
    assert is_slow_brain_qa_intent("帮我查一下明天北京去成都的实时机票价格") is False
    assert is_slow_brain_qa_intent("打开浏览器帮我制定一个5天4晚的北京去成都的行程") is False
    assert is_slow_brain_qa_intent("把5天4晚的北京去成都行程发给林清河") is False
    assert should_auto_insert_slow_reply("给我制定一个5天4晚的北京去成都的行程", frontmost_app="Feishu") is False
    assert should_auto_insert_slow_reply("把5天4晚北京去成都的行程写进备忘录", frontmost_app="Notes") is True
    assert "严禁编造实时" in SLOW_BRAIN_SYSTEM_PROMPT

    assert looks_like_hollow_promise_done("好的，我马上帮您制定5天4晚的北京去成都行程") is True
    assert looks_like_hollow_promise_done("正在为您规划行程，请稍等") is True
    assert looks_like_hollow_deliverable_done("已为您制定好5天4晚的北京去成都行程。") is True
    assert looks_like_hollow_promise_done("已完成") is False
    assert looks_like_hollow_deliverable_done("已完成") is False

    for code in ("hollow_done_retry", "user_utterance_echo_in_type", "done_needs_hires_verify"):
        line = format_agent_trace(
            agent="stardive", sid="aa11bb22", ev="step", verbs=["done"], ctrl="observe", rcpt=[code]
        )
        assert sanitize_agent_trace_line(line) is not None

    async def run_hollow_and_midturn():
        class _SimpleWS:
            def __init__(self, holder: list[Session | None]) -> None:
                self.holder = holder
                self.cmds: list[str] = []

            async def send(self, raw: str) -> None:
                msg = json.loads(raw)
                s = self.holder[0]
                if s is None:
                    return
                loop = asyncio.get_running_loop()
                mtype = msg.get("type")
                if mtype == "frame.request":
                    reg = (msg.get("data") or {}).get("region")
                    nseq = max(s.ring.seq, s.roi_ring.seq) + 1
                    ts = s.clock.now() + 0.01
                    img = _solid_frame((80, 90, 100), size=(992, 640) if reg else (1376, 896))
                    meta: dict = {
                        "seq": nseq,
                        "width": 992 if reg else 1376,
                        "height": 640 if reg else 896,
                        "display": 1,
                        "scale": 2,
                        "captured": ts,
                    }
                    if reg:
                        meta["crop_region"] = [float(v) for v in reg]
                    loop.call_soon(s.media, HEADER.pack(1, ts, nseq) + img)
                    loop.call_soon(
                        lambda m=meta, t=ts: asyncio.create_task(
                            s.receive(
                                json.dumps(
                                    {
                                        "type": "media.frame.meta",
                                        "id": f"m_{m['seq']}",
                                        "session": s.id,
                                        "ts": t,
                                        "data": m,
                                    }
                                )
                            )
                        )
                    )
                elif mtype == "computer.commands":
                    for item in msg["data"]["cmds"]:
                        self.cmds.append(item["line"])
                        ack = {
                            "type": "computer.command.results",
                            "data": {"results": [{"cmd_id": item["cmd_id"], "ok": True, "via": "cg"}]},
                        }
                        loop.call_soon(lambda a=ack: asyncio.create_task(s.receive(json.dumps(a))))
                        nseq = max(s.ring.seq, s.roi_ring.seq) + 1
                        ts = s.clock.now() + 0.02
                        loop.call_soon(s.media, HEADER.pack(1, ts, nseq) + _solid_frame((130 + nseq * 10, 120, 110)))
                        loop.call_soon(
                            lambda sq=nseq, t=ts: asyncio.create_task(
                                s.receive(
                                    json.dumps(
                                        {
                                            "type": "media.frame.meta",
                                            "id": f"m_{sq}",
                                            "session": s.id,
                                            "ts": t,
                                            "data": {
                                                "seq": sq,
                                                "width": 1024,
                                                "height": 640,
                                                "display": 1,
                                                "scale": 2,
                                                "captured": t,
                                            },
                                        }
                                    )
                                )
                            )
                        )

        # Case A: 0-action hollow-promise done gets intercepted once and retried cleanly.
        h1: list[Session | None] = [None]
        ws1 = _SimpleWS(h1)
        s1 = Session(Config(stt="none"), ws1)
        h1[0] = s1
        s1.mode = "drive"
        s1.modes.add("drive")
        s1.capture_mode = "screen"
        ad1 = _ScriptedRealtimeAdapter(
            [
                "done 好的，我马上帮您制定5天4晚的北京去成都行程\n",
                "done ## Day 1\n抵达成都，入住春熙路附近并游览太古里。\n",
            ]
        )
        ag1 = QwenDirectLiveAgent(s1, adapter=ad1, db_path=":memory:", enable_roi_guard=False, heartbeat_s=0.1)
        s1.live = ag1
        await ag1.start()
        s1.media(HEADER.pack(1, 0.1, 1) + _solid_frame((20, 25, 30)))
        await s1.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s1.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 2, "captured": 0.1},
                }
            )
        )
        await ag1._run_utterance(None, "帮我看看怎么安排成都之旅", text_input=True)
        await ag1.close()

        # Case B: Mid-turn `click -> scheduled_inspect` followed by `done 没有问题，已完成` MUST be intercepted!
        h2: list[Session | None] = [None]
        ws2 = _SimpleWS(h2)
        s2 = Session(Config(stt="none"), ws2)
        h2[0] = s2
        s2.mode = "drive"
        s2.modes.add("drive")
        s2.capture_mode = "screen"
        s2.capabilities.update({"frame.inspect", "frame.inspect.region"})
        s2.displays = {1: {"id": 1, "width_pt": 1440, "height_pt": 900, "scale": 2, "origin": [0, 0]}}
        ad2 = _ScriptedRealtimeAdapter(
            [
                "key tab\n",  # 1 real command dispatched mid-turn!
                "click 300 400\n",  # triggers pre_click_roi (`click->scheduled_inspect`)
                "done 没有问题，已为您点开\n",  # MUST be intercepted even mid-turn and even with '没有问题'!
                "click 500 500\n",  # executes real click
                "done 已完成点击\n",
            ]
        )
        ag2 = QwenDirectLiveAgent(s2, adapter=ad2, db_path=":memory:", enable_roi_guard=False, heartbeat_s=0.1)
        s2.live = ag2
        await ag2.start()
        s2.media(HEADER.pack(1, 0.1, 1) + _solid_frame((25, 30, 35)))
        await s2.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s2.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 2, "captured": 0.1},
                }
            )
        )
        await ag2._run_utterance(None, "切过去并点开详情", text_input=True)
        await ag2.close()
        return ad1.texts, ad2.texts, ws2.cmds

    ad1_texts, ad2_texts, ws2_cmds = asyncio.run(run_hollow_and_midturn())
    assert any("done 是终止指令" in t for t in ad1_texts)
    assert any("尚未真正执行任何点击" in t for t in ad2_texts)
    assert any(c.startswith("click ") for c in ws2_cmds)


def test_user_utterance_echo_in_type_blocked_and_followup_readonly():
    """Problem 2 regressions:
    - Assistant-directed questions, corrections, and command shells are never typed into external chat/editor apps.
    - Pure follow-up questions about assistant output (`为什么你的综艺只有国内的...`) route to read-only.
    - Info-gathering queries do not auto-insert slow-brain output into foreground chat apps.
    """
    from freefall.stardive.focus_policy import should_block_user_utterance_echo_in_type
    from freefall.stardive.intent import is_readonly_intent
    from freefall.stardive.slow_brain import should_auto_insert_slow_reply

    assert is_readonly_intent("为什么你的综艺只有国内的综艺，没有国外的综艺？") is True
    assert should_auto_insert_slow_reply("详细整理一份2026年全年中美新闻", frontmost_app="Feishu") is False

    assert should_block_user_utterance_echo_in_type("为什么你的综艺只有国内的综艺，没有国外的综艺？") is True
    assert should_block_user_utterance_echo_in_type("给我找一下26年全年的美国跟中国之间的所有的新闻") is True
    assert (
        should_block_user_utterance_echo_in_type("不是的，我让你整理，你现在给我搜集26年全年美国跟中国之间的所有新闻")
        is True
    )
    assert should_block_user_utterance_echo_in_type("2026 中美新闻", focus_kind="search") is False
    assert should_block_user_utterance_echo_in_type("林清河你好，祝你新年快乐", focus_kind="text") is False
    assert (
        should_block_user_utterance_echo_in_type(
            "明天下午三点开会",
            goal_text="帮我发给林清河：明天下午三点开会",
            focus_kind="text",
        )
        is False
    )

    async def run():
        dispatched: list[str] = []

        class _ChatWS:
            async def send(self, raw: str) -> None:
                msg = json.loads(raw)
                if msg.get("type") == "computer.commands":
                    for item in msg["data"]["cmds"]:
                        dispatched.append(item["line"])

        s = Session(Config(stt="none"), _ChatWS())
        s.mode = "drive"
        s.modes.add("drive")
        s.capture_mode = "screen"
        s.state = {"frontmost_app": "Feishu", "ax_focus": {"role": "AXTextArea", "title": "发消息"}}
        adapter = _ScriptedRealtimeAdapter(
            [
                "type 不是的，我让你整理，你现在给我搜集26年全年美国跟中国之间的所有新闻\n",
                "done 明白，我将在浏览器中为您检索并整理2026年中美相关新闻。\n",
            ]
        )
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:", enable_roi_guard=False, heartbeat_s=0.1)
        s.live = agent
        await agent.start()
        s.media(HEADER.pack(1, 0.1, 1) + _solid_frame((30, 35, 40)))
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 2, "captured": 0.1},
                }
            )
        )
        await agent._run_utterance(
            None,
            "不是的，我让你整理，你现在给我搜集26年全年美国跟中国之间的所有新闻",
            text_input=True,
        )
        await agent.close()
        return dispatched, adapter.texts

    dispatched, texts = asyncio.run(run())
    assert dispatched == [], f"User correction must never be typed into chat: {dispatched}"
    assert any("原样 type 进外部应用的输入框" in t for t in texts)


def test_invoice_audit_skipped_roi_mutated_exits_to_fullscreen_hires_and_guards_done(monkeypatch):
    """Problem 3 regressions:
    - Multi-attachment invoice/approval review stays actionable (not readonly) and injects `audit_note`.
    - An in-ROI click vetoed with `skipped_roi_mutated` immediately exits the stale ROI to full-screen high-res
      instead of staying locked in `sticky_roi`, and an immediate `done` after `skipped_roi_mutated` on cruise/ROI
      is intercepted once for full-screen high-res verification.
    """
    import brain_host
    from freefall.stardive.focus_policy import is_document_audit_or_review_goal
    from freefall.stardive.intent import is_readonly_intent

    brain_host.as_brain_host(monkeypatch, "macos")
    assert is_document_audit_or_review_goal("看一下我飞书里的发票报销审批") is True
    assert is_document_audit_or_review_goal("帮我核对报销单里的全部发票金额") is True
    assert is_document_audit_or_review_goal("打开浏览器搜索新闻") is False
    assert is_readonly_intent("看一下我飞书里的发票报销审批") is False

    async def run():
        holder: list[Session | None] = [None]
        frame_reqs: list[dict] = []

        class _InvoiceWS:
            async def send(self, raw: str) -> None:
                msg = json.loads(raw)
                s = holder[0]
                if s is None:
                    return
                loop = asyncio.get_running_loop()
                if msg.get("type") == "frame.request":
                    req = dict(msg.get("data") or {})
                    frame_reqs.append(req)
                    reg = req.get("region")
                    nseq = max(s.ring.seq, s.roi_ring.seq) + 1
                    ts = s.clock.now() + 0.01
                    img = _solid_frame((90 + nseq * 10, 100, 110), size=(992, 640) if reg else (1376, 896))
                    meta: dict = {
                        "seq": nseq,
                        "width": 992 if reg else 1376,
                        "height": 640 if reg else 896,
                        "display": 1,
                        "scale": 2,
                        "captured": ts,
                    }
                    if reg:
                        meta["crop_region"] = [float(v) for v in reg]
                    loop.call_soon(s.media, HEADER.pack(1, ts, nseq) + img)
                    loop.call_soon(
                        lambda m=meta, t=ts: asyncio.create_task(
                            s.receive(
                                json.dumps(
                                    {
                                        "type": "media.frame.meta",
                                        "id": f"m_{m['seq']}",
                                        "session": s.id,
                                        "ts": t,
                                        "data": m,
                                    }
                                )
                            )
                        )
                    )

        ws = _InvoiceWS()
        s = Session(Config(stt="none"), ws)
        holder[0] = s
        s.mode = "drive"
        s.modes.add("drive")
        s.capture_mode = "screen"
        s.capabilities.update({"frame.inspect", "frame.inspect.region"})
        s.displays = {1: {"id": 1, "width_pt": 1440, "height_pt": 900, "scale": 2, "origin": [0, 0]}}
        adapter = _ScriptedRealtimeAdapter(
            [
                "click 300 400\n",  # step 0 (cruise) -> pre_click_roi (L1 crop)
                "click 500 500\n",  # step 1 (roi=1) -> 1st skipped_roi_mutated stays in sticky_roi on updated frame
                "done 已核对金额为 120 元\n",  # step 2 (sticky_roi after skipped_roi_mutated) -> done_needs_hires_verify exits to full-screen
                "done 已核对金额为 120 元\n",  # step 3 (full-screen inspect) -> passes cleanly
            ]
        )
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:", enable_roi_guard=True, heartbeat_s=0.1)
        s.live = agent
        orig_dispatch = agent._dispatch_dsl

        async def _fake_dispatch(cmd, *args, **kwargs):
            if cmd.verb == "click":
                return "skipped_roi_mutated(0.42)", "observe"
            return await orig_dispatch(cmd, *args, **kwargs)

        monkeypatch.setattr(agent, "_dispatch_dsl", _fake_dispatch)
        await agent.start()
        s.media(HEADER.pack(1, 0.1, 1) + _solid_frame((30, 35, 40)))
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 2, "captured": 0.1},
                }
            )
        )
        await agent._run_utterance(None, "看一下我飞书里的发票报销审批", text_input=True)
        await agent.close()
        return frame_reqs, adapter.texts

    frame_reqs, texts = asyncio.run(run())
    assert any("多附件单据/审批/票据核对要点" in t for t in texts)
    # Req 0 was L1 pre_click_roi; Req 1 stays in sticky_roi on 1st skipped_roi_mutated;
    # Req 2 after immediate `done` exits cleanly to full-screen high-res (`region is None`)!
    assert len(frame_reqs) >= 3
    assert frame_reqs[0].get("region") is not None
    assert frame_reqs[1].get("region") is not None
    assert frame_reqs[2].get("region") is None
    assert any("保留当前局部聚焦" in t for t in texts)
    assert any("已切回全屏高清画面" in t for t in texts)


def test_game_browser_fallback_fast_lane_and_repeated_roi_echo_exits_to_fullscreen(monkeypatch):
    """Problem 5 regressions:
    1. Rule 10 (macOS + Windows) and `open_not_found` guide `open 浏览器` for uninstalled games/online tools.
    2. `match_fast_lane("打开浏览器")` maps cleanly to `open 浏览器`, and fast-lane `open` returning
       `open_not_found` hands back to cloud model (`return False`) instead of dead-ending.
    3. 1-shot `roi_coord_frame_mismatch` immediately promotes to full-screen high-res on hit 1
       (without echoing wrong fullscreen digits or wasting a 2nd ROI crop step).
    """
    from freefall.stardive.fast_lane import match_fast_lane

    matched, _ = match_fast_lane("打开浏览器", mode="drive", platform="macos", app=None, last_scroll=None)
    assert matched is not None and matched.kind == "open" and matched.text == "浏览器"

    async def run():
        holder: list[Session | None] = [None]
        frame_reqs: list[dict] = []
        dispatched: list[str] = []

        class _GameAndEchoWS:
            async def send(self, raw: str) -> None:
                msg = json.loads(raw)
                s = holder[0]
                if s is None:
                    return
                loop = asyncio.get_running_loop()
                mtype = msg.get("type")
                if mtype == "frame.request":
                    req = dict(msg.get("data") or {})
                    frame_reqs.append(req)
                    reg = req.get("region")
                    nseq = max(s.ring.seq, s.roi_ring.seq) + 1
                    ts = s.clock.now() + 0.01
                    img = _solid_frame((70 + nseq * 10, 80, 90), size=(992, 640) if reg else (1376, 896))
                    meta: dict = {
                        "seq": nseq,
                        "width": 992 if reg else 1376,
                        "height": 640 if reg else 896,
                        "display": 1,
                        "scale": 2,
                        "captured": ts,
                    }
                    if reg:
                        meta["crop_region"] = [float(v) for v in reg]
                    loop.call_soon(s.media, HEADER.pack(1, ts, nseq) + img)
                    loop.call_soon(
                        lambda m=meta, t=ts: asyncio.create_task(
                            s.receive(
                                json.dumps(
                                    {
                                        "type": "media.frame.meta",
                                        "id": f"m_{m['seq']}",
                                        "session": s.id,
                                        "ts": t,
                                        "data": m,
                                    }
                                )
                            )
                        )
                    )
                elif mtype == "computer.commands":
                    for item in msg["data"]["cmds"]:
                        line = item["line"]
                        dispatched.append(line)
                        if line.startswith("open "):
                            res = {
                                "cmd_id": item["cmd_id"],
                                "ok": False,
                                "error": "open_not_found",
                                "not_executed": True,
                            }
                        else:
                            res = {"cmd_id": item["cmd_id"], "ok": True, "via": "cg"}
                        ack = {"type": "computer.command.results", "data": {"results": [res]}}
                        loop.call_soon(lambda a=ack: asyncio.create_task(s.receive(json.dumps(a))))
                        if line.startswith("click "):
                            nseq = max(s.ring.seq, s.roi_ring.seq) + 1
                            ts = s.clock.now() + 0.02
                            loop.call_soon(s.media, HEADER.pack(1, ts, nseq) + _solid_frame((180, 190, 200)))
                            loop.call_soon(
                                lambda sq=nseq, t=ts: asyncio.create_task(
                                    s.receive(
                                        json.dumps(
                                            {
                                                "type": "media.frame.meta",
                                                "id": f"m_{sq}",
                                                "session": s.id,
                                                "ts": t,
                                                "data": {
                                                    "seq": sq,
                                                    "width": 1024,
                                                    "height": 640,
                                                    "display": 1,
                                                    "scale": 2,
                                                    "captured": t,
                                                },
                                            }
                                        )
                                    )
                                )
                            )

        ws = _GameAndEchoWS()
        s = Session(Config(stt="none"), ws)
        holder[0] = s
        s.mode = "drive"
        s.modes.add("drive")
        s.local = False
        s.owner = True
        s.owner_proof = "verified"
        s.capture_mode = "screen"
        s.capabilities.update({"frame.inspect", "frame.inspect.region", "input.open_app", "open.app"})
        s.displays = {1: {"id": 1, "width_pt": 1440, "height_pt": 900, "scale": 2, "origin": [0, 0]}}
        adapter = _ScriptedRealtimeAdapter(
            [
                "click 150 150\n",  # step 0 -> pre_click_roi
                "click 150 150\n",  # step 1 -> 1st roi_coord_frame_mismatch (immediately promotes to full-screen high-res!)
                "click 150 150\n",  # step 2 -> full-screen click at exact 150,150 (~206, 134 px on 1376x896)!
                "done 已点击\n",
            ]
        )
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:", enable_roi_guard=False, heartbeat_s=0.1)
        s.live = agent
        import brain_host

        for plat in ("macos", "windows"):
            brain_host.as_brain_host(monkeypatch, plat)
            s.platform = plat
            prompt = agent._effective_base_prompt()
            assert "open 浏览器" in prompt and "勿盲翻桌面或程序坞" in prompt
        brain_host.as_brain_host(monkeypatch, "macos")
        s.platform = "macos"
        await agent.start()
        s.media(HEADER.pack(1, 0.1, 1) + _solid_frame((25, 30, 35)))
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 2, "captured": 0.1},
                }
            )
        )
        # Fast-lane open_not_found returns False so cloud model can take over and open browser.
        handled_fast = await agent._try_local_fast_lane("open Tetris", text_input=True)
        assert handled_fast is False
        dispatched.clear()
        await agent._run_utterance(None, "点左上角图标", text_input=True)
        await agent.close()
        return frame_reqs, dispatched, adapter.texts

    frame_reqs, dispatched, texts = asyncio.run(run())
    # Step 0 requested ROI; 1st roi_coord_frame_mismatch on step 1 immediately promoted to full-screen high-res (`region is None`)!
    assert frame_reqs[0].get("region") is not None
    assert frame_reqs[1].get("region") is None
    # Promotion prompt must NOT repeat raw wrong '(150, 150)' digits!
    assert "(150, 150)" not in texts[2]
    assert "与之前的整屏坐标一致" in texts[2]
    assert "已切回全屏高清视图" in texts[2]
    # Exact full-screen click on 1376x896 (full-screen inspect frame): 150/1000 * 1376 = 206, 150/1000 * 896 = 134
    clicks = [c for c in dispatched if c.startswith("click ")]
    assert len(clicks) == 1
    px_x, px_y = [int(v) for v in clicks[0].split()[1:3]]
    assert abs(px_x - round(0.15 * 1376)) <= 4
    assert abs(px_y - round(0.15 * 896)) <= 4


def test_hollow_action_done_refusal_desktop_intent_history_and_context_dialogue():
    from freefall.stardive.context import ContextManager, DEFAULT_SYSTEM_PROMPT
    from freefall.stardive.focus_policy import (
        looks_like_done_refusal_or_blocker,
        looks_like_hollow_action_done,
        looks_like_hollow_deliverable_done,
        looks_like_hollow_promise_done,
    )
    from freefall.stardive.intent import has_desktop_action_intent, references_history

    # 1. Relaxed hollow deliverable done (optional 为您/为你/帮您/帮你, < 160 chars, <= 1 newline)
    assert looks_like_hollow_deliverable_done("已制定好5天4晚的成都行程。") is True
    assert looks_like_hollow_deliverable_done("已经整理好全部会议纪要。\n请查看。") is True
    assert looks_like_hollow_deliverable_done("已整理好行程。\nDay 1: 抵达。\nDay 2: 游玩。") is False
    assert looks_like_hollow_deliverable_done("已为您制定好行程：" + "详" * 160) is False
    assert looks_like_hollow_deliverable_done("已完成") is False
    assert looks_like_hollow_promise_done("已完成") is False

    # 2. Honest refusal / blocker detection
    for refusal in (
        "无法切换到3D视图，请先打开地图应用。",
        "未能打开目标窗口，需要手动操作。",
        "找不到保存按钮，尚未执行保存。",
        "没有打开该页面，请自行登录。",
        "Couldn't switch to 3D view; button not found.",
        "Unable to complete this automatically, please do it manually.",
        "I haven't executed the click because the dialog is missing.",
    ):
        assert looks_like_done_refusal_or_blocker(refusal) is True, refusal
        assert looks_like_hollow_action_done(refusal) is False, refusal
    assert looks_like_done_refusal_or_blocker("已为您打开浏览器并切换到3D视图") is False

    # 3. Hollow action done claims on 0-action turns
    for claim in (
        "已为您打开浏览器并切到3D卫星视图，然后放大了三下。",
        "已经定位到富士山，切3D卫星视图并放大三下。",
        "已切3D卫星视图。",
        "好的，帮你点击了保存并关闭窗口。",
        "打开了设置并开启该选项。",
        "Switched to 3D satellite view and zoomed in three times.",
        "Opened the app and clicked Submit.",
    ):
        assert looks_like_hollow_action_done(claim) is True, claim

    for safe_reply in (
        "",
        "已完成",
        "点击右上角图层图标即可切换到3D视图。",
        "请问您要打开哪个窗口？",
        "当前画面显示天气晴朗，22度。",
        "已为您打开页面。\n\n详细说明如下。",
        "已打开页面并完成全部操作。" + "详情" * 95,
    ):
        assert looks_like_hollow_action_done(safe_reply) is False, safe_reply

    # 4. Generic desktop action intent classification
    for positive in (
        "去日本富士山，切3D卫星视图，然后放大三下看山顶",
        "打开浏览器",
        "退出飞书",
        "放大三下",
        "切回上一个窗口",
        "全屏显示",
        "刷新一下页面",
        "展开左侧列表",
        "不要放大，缩小一下",
        "zoom in three times",
        "switch to satellite view",
        "navigate to settings",
    ):
        assert has_desktop_action_intent(positive) is True, positive

    for negative in (
        "怎么切3D卫星视图",
        "帮我制定5天4晚成都行程",
        "去玩黄金矿工并通关",
        "圈一下放大按钮",
        "退出 StarDive",
        "放大镜在哪",
        "第二点展开说说",
        "how to zoom in",
        "don't refresh the page",
    ):
        assert has_desktop_action_intent(negative) is False, negative

    # 5. Expanded history reference patterns
    for hist in (
        "继续执行这个指令",
        "重新执行刚才的任务",
        "再执行上次操作",
        "继续执行任务",
        "再执行操作",
    ):
        assert references_history(hist) is True, hist
    assert references_history("告诉我昨天的天气") is False

    # 6. DEFAULT_SYSTEM_PROMPT combo wording & recent_dialogue_block explicit 0-action marker
    assert (
        "(one action per line, or a closed combo ... end / combo keys ... end block for deterministic multi-step sequences)"
        in DEFAULT_SYSTEM_PROMPT
    )
    ctx = ContextManager(store=None)
    ctx.record_dialogue_turn(
        user_text="去富士山切3D视图",
        assistant_text="已切3D视图",
        actions=(),
        persist=False,
    )
    ctx.record_dialogue_turn(
        user_text="打开浏览器",
        assistant_text="已打开浏览器",
        actions=("open 浏览器",),
        persist=False,
    )
    block = ctx.recent_dialogue_block()
    assert "历史操作：无（仅文字回复）" in block
    assert "历史操作：open 浏览器" in block


def test_ambient_tiles_roi_guard_midturn_frame_held_checkpoint_and_vad_telemetry(capsys):
    """Verify Wave-2 wiring across vision, ROI guard, mid-turn frame_held checkpointing,
    native_vad preload/owner RMS calibration, and session_end/turn_end diagnostic traces."""
    from types import SimpleNamespace

    from freefall.live.qwen_native_vad import NativeVoiceTurn
    from freefall.stardive.vision import TILE_GRID_COLS, TILE_GRID_RGB_BYTES, PixelDiffTracker
    from freefall.types import Frame

    # 1. PixelDiffTracker.active_ambient_coords maps tile idx -> (col, row) and filters pre_click ROI guard.
    tracker = PixelDiffTracker(min_ambient_hits=2, ambient_cooldown_s=0.0)
    # Click center at (500, 500) -> tile (16, 16). Neighbor ambient tile at (17, 16) -> idx = 16*32 + 17 = 529.
    neighbor_idx = 16 * TILE_GRID_COLS + 17
    f_amb = Frame(
        seq=1,
        t=1.0,
        jpeg=b"\xff\xd8\xff\xd9",
        width=1024,
        height=640,
        meta={"diff_tiles": [(neighbor_idx, 40, 80, 16, 16)], "diff_tile_overflow": False},
    )
    tracker.record_ambient(f_amb, 1.0)
    tracker.record_ambient(f_amb, 2.0)
    assert tracker.active_ambient_coords(2.5) == frozenset({(17, 16)})

    async def run():
        # 1b. `_dispatch_dsl` passes `ambient_tiles` into pre_click ROI guard -> neighbor animation passes,
        # while center-tile mutation still blocks!
        dispatched: list[str] = []

        class _AmbientWS:
            def __init__(self, holder: list[Session | None]) -> None:
                self.holder = holder

            async def send(self, raw: str) -> None:
                msg = json.loads(raw)
                s = self.holder[0]
                assert s is not None
                if msg.get("type") == "computer.commands":
                    for item in msg["data"]["cmds"]:
                        dispatched.append(item["line"])
                        await s.receive(
                            json.dumps(
                                {
                                    "type": "computer.command.results",
                                    "data": {"results": [{"cmd_id": item["cmd_id"], "ok": True, "via": "cg"}]},
                                }
                            )
                        )

        holder_a: list[Session | None] = [None]
        ws_a = _AmbientWS(holder_a)
        s_a = Session(Config(stt="none"), ws_a)
        holder_a[0] = s_a
        s_a.mode = "drive"
        s_a.modes.add("drive")
        s_a.capture_mode = "screen"
        ag_a = QwenDirectLiveAgent(s_a, adapter=_ScriptedRealtimeAdapter([]), db_path=":memory:", enable_roi_guard=True, heartbeat_s=0.05)
        ag_a.pixel_diff = tracker
        grid_before = bytearray(TILE_GRID_RGB_BYTES)
        grid_neighbor_anim = bytearray(grid_before)
        off_nb = neighbor_idx * 3
        grid_neighbor_anim[off_nb : off_nb + 3] = bytes([240, 20, 20])
        base_jpg = _solid_frame((30, 30, 30))
        f1 = Frame(
            seq=1,
            t=2.1,
            jpeg=base_jpg,
            width=1024,
            height=640,
            meta={"display": 1, "scale": 2, "meta_received": True, "tile_grid_rgb": bytes(grid_before)},
        )
        f2 = Frame(
            seq=2,
            t=2.2,
            jpeg=base_jpg,
            width=1024,
            height=640,
            meta={"display": 1, "scale": 2, "meta_received": True, "tile_grid_rgb": bytes(grid_neighbor_anim)},
        )
        s_a.ring.push(f1)
        s_a.ring.push(f2)
        s_a.clock.now = lambda: 2.5  # type: ignore[method-assign]
        try:
            rcpt, _ = await ag_a._dispatch_dsl(
                ActionCommand("click", {"x": 500, "y": 500}, raw="click 500 500"),
                f1,
                2.5,
            )
            assert not rcpt.startswith("skipped_roi_mutated"), rcpt
            assert len(dispatched) == 1

            # Center tile (16, 16) mutation is NEVER ignored even if in ambient set.
            grid_center = bytearray(grid_before)
            off_c = (16 * TILE_GRID_COLS + 16) * 3
            grid_center[off_c : off_c + 3] = bytes([240, 20, 20])
            f3 = Frame(
                seq=3,
                t=2.6,
                jpeg=base_jpg,
                width=1024,
                height=640,
                meta={"display": 1, "scale": 2, "meta_received": True, "tile_grid_rgb": bytes(grid_center)},
            )
            s_a.ring.push(f3)
            rcpt_c, _ = await ag_a._dispatch_dsl(
                ActionCommand("click", {"x": 500, "y": 500}, raw="click 500 500"),
                f1,
                2.6,
            )
            assert rcpt_c.startswith("skipped_roi_mutated"), rcpt_c
        finally:
            await ag_a.close()

        # 2. Mid-turn `frame_held` preserves checkpoint (`_checkpoint_paused=True`, does not retire active goal)
        #    and allows resuming cleanly with "继续" after hold clears.
        class _MidTurnHeldWS:
            def __init__(self, holder: list[Session | None]) -> None:
                self.holder = holder
                self.dispatched: list[str] = []

            async def send(self, raw: str) -> None:
                msg = json.loads(raw)
                s = self.holder[0]
                assert s is not None
                if msg.get("type") == "computer.commands":
                    for item in msg["data"]["cmds"]:
                        self.dispatched.append(item["line"])
                        await s.receive(
                            json.dumps(
                                {
                                    "type": "computer.command.results",
                                    "data": {"results": [{"cmd_id": item["cmd_id"], "ok": True, "via": "cg"}]},
                                }
                            )
                        )
                    # Push a changed post-click frame so step 0 completes (`action_steps == 1`).
                    nseq = s.ring.seq + 1
                    s.ring.push(
                        Frame(
                            seq=nseq,
                            t=s.clock.now() + 0.05,
                            jpeg=_solid_frame((90 + len(self.dispatched) * 25, 120, 150)),
                            width=1024,
                            height=640,
                            meta={"display": 1, "scale": 2, "meta_received": True},
                        )
                    )

        class _TrackingRealtimeAdapter(_ScriptedRealtimeAdapter):
            def __init__(self, replies: list[str], *, hold_session: Session | None = None) -> None:
                super().__init__(replies)
                self.retire_goal_calls = 0
                self._hold_session = hold_session
                self._held_once = False

            async def stream_turn(self, context, frame, user_text="", **kwargs):  # type: ignore[override]
                if self._hold_session is not None and len(self.texts) == 1 and not self._held_once:
                    self._held_once = True
                    self._hold_session.note_frames_held("secure_field")
                    yield "click 600 600\n"
                    return
                async for delta in super().stream_turn(context, frame, user_text, **kwargs):
                    yield delta

            async def open(self, system_prompt: str = "") -> None:
                self._ws = object()

            async def close(self, *, abort: bool = False) -> None:
                self._ws = None

            def retire_active_goal(self) -> None:
                self.retire_goal_calls += 1
                super().retire_active_goal()

        holder_h: list[Session | None] = [None]
        ws_h = _MidTurnHeldWS(holder_h)
        s_h = Session(Config(stt="none"), ws_h)
        holder_h[0] = s_h
        s_h.mode = "drive"
        s_h.modes.add("drive")
        s_h.capture_mode = "screen"
        ad_h = _TrackingRealtimeAdapter(
            ["click 400 400\n", "click 600 600\n", "done 已从断点完成\n"],
            hold_session=s_h,
        )
        ag_h = QwenDirectLiveAgent(s_h, adapter=ad_h, db_path=":memory:", enable_roi_guard=False, heartbeat_s=0.05)
        ag_h.duplex = None
        s_h.live = ag_h
        await ag_h.start()
        s_h.ring.push(
            Frame(
                seq=1,
                t=s_h.clock.now(),
                jpeg=_solid_frame((30, 40, 50)),
                width=1024,
                height=640,
                meta={"display": 1, "scale": 2, "meta_received": True},
            )
        )
        try:
            await ag_h._run_utterance(None, "帮我点击提交表单", text_input=True)
            assert ag_h.stats["last_error"] == "frame_held"
            assert ag_h._checkpoint_paused is True
            assert ad_h.retire_goal_calls == 0
            assert ag_h.context.active_primary_goal_text == "帮我点击提交表单"

            # Clear hold, deliver a fresh frame via media ingress, and resume with "继续".
            s_h.note_frames_held(None)
            f3_seq = s_h.ring.seq + 1
            f3_ts = s_h.clock.now() + 0.05
            s_h.media(HEADER.pack(1, f3_ts, f3_seq) + _solid_frame((60, 70, 80)))
            await s_h.receive(
                json.dumps(
                    {
                        "type": "media.frame.meta",
                        "id": f"m_{f3_seq}",
                        "session": s_h.id,
                        "ts": f3_ts,
                        "data": {"seq": f3_seq, "width": 1024, "height": 640, "display": 1, "scale": 2},
                    }
                )
            )
            await ag_h._run_utterance(None, "继续", text_input=True)
            assert len(ws_h.dispatched) == 2
            assert any("帮我点击提交表单" in t for t in ad_h.texts[1:])
        finally:
            await ag_h.close()

        # 3. `start()` calls `native_vad.preload_busy_probe()`, `finally` calibrates owner RMS on clean voice turns
        #    (skipping filler/barge turns), and `session_end` / `turn_end` emit `barge_*` and `cancel_why`.
        preload_hits: list[int] = []
        recorded_rms: list[float] = []

        class _StubNativeVad:
            active = None
            current = None
            takeover = False
            cleanup: tuple = ()

            def preload_busy_probe(self) -> None:
                preload_hits.append(1)

            def _candidate_median_rms(self, turn) -> float:
                return float(turn.onset_rms)

            def _record_owner_speech_rms(self, rms: float) -> None:
                recorded_rms.append(float(rms))

            def arm_idle_disconnect(self) -> None:
                return None

            def reset(self, **_kw) -> None:
                return None

            def reset_gate(self) -> None:
                return None

            def reset_candidate(self, _reason: str = "") -> None:
                return None

            async def close(self) -> None:
                return None

        holder_v: list[Session | None] = [None]
        ws_v = _AmbientWS(holder_v)
        s_v = Session(Config(stt="none"), ws_v)
        holder_v[0] = s_v
        s_v.mode = "drive"
        s_v.modes.add("drive")
        s_v.capture_mode = "screen"
        ad_v = _TrackingRealtimeAdapter([])
        ag_v = QwenDirectLiveAgent(s_v, adapter=ad_v, db_path=":memory:", enable_roi_guard=False, heartbeat_s=0.05)
        ag_v.native_vad = _StubNativeVad()  # type: ignore[assignment]
        ag_v.duplex = None
        ag_v._resolve_slow_brain = lambda: None  # type: ignore[method-assign]
        await ag_v.start()
        assert preload_hits == [1]

        frame_v = Frame(
            seq=1,
            t=s_v.clock.now(),
            jpeg=_solid_frame((40, 50, 60)),
            width=1024,
            height=640,
            meta={"display": 1, "scale": 2, "meta_received": True},
        )
        s_v.ring.push(frame_v)
        try:
            # 3a. Clean read-only voice turn updates owner RMS baseline.
            nt_ok = NativeVoiceTurn(
                authority=ag_v._capture_authority(),
                key=(1, "1"),
                onset_ts=1.0,
                barge_in=False,
                onset_rms=1850.0,
                transcript="屏幕现在显示什么",
                raw_frame=frame_v,
            )
            nt_ok.delta_queue.put_nowait("done 当前屏幕显示一片深色背景。\n")
            nt_ok.delta_queue.put_nowait(None)
            await ag_v._run_utterance(bytes(640), native_vad_turn=nt_ok)
            assert recorded_rms == [1850.0]

            # 3b. Filler transcript and busy barge-in turns do NOT pollute owner RMS baseline.
            nt_filler = NativeVoiceTurn(
                authority=ag_v._capture_authority(),
                key=(1, "2"),
                onset_ts=2.0,
                barge_in=False,
                onset_rms=420.0,
                transcript="嗯嗯",
                raw_frame=frame_v,
            )
            nt_filler.delta_queue.put_nowait("done 好的\n")
            nt_filler.delta_queue.put_nowait(None)
            await ag_v._run_utterance(bytes(640), native_vad_turn=nt_filler)
            assert recorded_rms == [1850.0]

            nt_barge = NativeVoiceTurn(
                authority=ag_v._capture_authority(),
                key=(1, "3"),
                onset_ts=3.0,
                barge_in=True,
                onset_rms=500.0,
                transcript="屏幕现在显示什么",
                raw_frame=frame_v,
            )
            nt_barge.delta_queue.put_nowait("done 好的\n")
            nt_barge.delta_queue.put_nowait(None)
            await ag_v._run_utterance(bytes(640), native_vad_turn=nt_barge)
            assert recorded_rms == [1850.0]

            # 3c. Cancelled turn emits `cancel_why` and `session_end` emits `barge_abs`/`barge_abt`/`barge_coa`.
            ag_v.stats["barge_absorbed"] = 2
            ag_v.stats["barge_aborts"] = 1
            ag_v.stats["barge_coalesced"] = 3

            async def _cancel_stream(*_a, **_kw):
                ag_v._interrupt_reason = "voice_barge_in"
                ag_v._cancel_event.set()
                yield ""

            ad_v.stream_turn = _cancel_stream  # type: ignore[method-assign]
            await ag_v._run_utterance(None, "测试取消", text_input=True)
        finally:
            await ag_v.close()

    capsys.readouterr()
    asyncio.run(run())
    trace_err = capsys.readouterr().err
    assert "ev=turn_end" in trace_err and "outcome=cancelled cancel_why=voice_barge_in" in trace_err
    assert "ev=session_end" in trace_err and "barge_abs=2 barge_abt=1 barge_coa=3" in trace_err


# ---------------------------------------------------------------------------
# 0.99.5 Wave-2 Group 1 regressions:
# - pre_click_type_retries blocks direct `type` AND type-first `combo` even with old text AX focus
# - voice-turn `recipient_type_guard` receives full 5-way `goal_text`
# - `own_floating_window` recovery covers invisible island + coords + send shortcuts + `combo`
# - generic 50% `sticky_roi` no-change & L2 exhaustion exit to full-screen high-res `inspect`
# ---------------------------------------------------------------------------


def test_0995_pre_click_type_blocks_old_text_focus_and_combo_and_voice_recipient_guard():
    """Old AXTextField focus on step 0 must NOT exempt skipping click after pre_click_roi:
    both direct `type` and type-first `combo` are blocked by `pre_click_not_executed`,
    while click-first `combo` proceeds. Also verifies voice-turn `recipient_type_guard`
    uses full `native_vad_turn.transcript` goal_text and mail send prompt guidance."""
    from freefall.live.qwen_native_vad import NativeVoiceTurn
    from freefall.types import Frame

    class _ComposeWS:
        def __init__(self, holder: list[Session | None]) -> None:
            self.holder = holder
            self.dispatched: list[str] = []
            self._step = 0

        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            s = self.holder[0]
            assert s is not None
            loop = asyncio.get_running_loop()
            mtype = msg.get("type")
            if mtype == "frame.request":
                req = dict(msg.get("data") or {})
                reg = req.get("region")
                self._step += 1
                size = (992, 640) if reg else (1376, 896)
                img = _solid_frame((35 + self._step * 9, 55, 75), size=size)
                nseq = max(s.ring.seq, s.roi_ring.seq) + 1
                ts = s.clock.now() + 0.01
                meta: dict = {
                    "seq": nseq,
                    "width": size[0],
                    "height": size[1],
                    "display": 1,
                    "scale": 2,
                    "captured": ts,
                }
                if reg:
                    meta["crop_region"] = [float(v) for v in reg]
                loop.call_soon(s.media, HEADER.pack(1, ts, nseq) + img)
                loop.call_soon(
                    lambda m=meta, t=ts: asyncio.create_task(
                        s.receive(
                            json.dumps(
                                {"type": "media.frame.meta", "id": f"m_{m['seq']}", "session": s.id, "ts": t, "data": m}
                            )
                        )
                    )
                )
            elif mtype == "computer.commands":
                for item in msg["data"]["cmds"]:
                    line = item["line"]
                    self.dispatched.append(line)
                    if line.startswith("click ") and int(line.split()[2]) >= 360:
                        s.state["ax_focus"] = {"role": "AXTextArea", "title": "正文", "context": "新邮件"}
                    ack = {
                        "type": "computer.command.results",
                        "data": {
                            "results": [
                                {
                                    "cmd_id": item["cmd_id"],
                                    "ok": True,
                                    "via": "ax" if line.startswith("type ") else "cg",
                                    "effect": "verified" if line.startswith("type ") else "dispatched",
                                }
                            ]
                        },
                    }
                    loop.call_soon(lambda a=ack: asyncio.create_task(s.receive(json.dumps(a))))
                    self._step += 1

                    async def _push_changed(st: int = self._step) -> None:
                        await asyncio.sleep(0.01)
                        nseq = max(s.ring.seq, s.roi_ring.seq) + 1
                        ts = s.clock.now() + 0.01
                        s.media(HEADER.pack(1, ts, nseq) + _solid_frame((60 + st * 13, 95, 130)))
                        await s.receive(
                            json.dumps(
                                {
                                    "type": "media.frame.meta",
                                    "id": f"m_{nseq}",
                                    "session": s.id,
                                    "ts": ts,
                                    "data": {"seq": nseq, "width": 1024, "height": 640, "display": 1, "scale": 2, "captured": ts},
                                }
                            )
                        )

                    loop.create_task(_push_changed())

    async def run():
        # Part A: Old AXTextField focus + 0 dispatched commands still blocks direct `type` AND type-first `combo`.
        holder_a: list[Session | None] = [None]
        ws_a = _ComposeWS(holder_a)
        s_a = Session(Config(stt="none"), ws_a)
        holder_a[0] = s_a
        s_a.mode = "drive"
        s_a.modes.add("drive")
        s_a.capture_mode = "screen"
        s_a.capabilities.update({"frame.inspect", "frame.inspect.region"})
        s_a.displays = {1: {"id": 1, "width_pt": 1440, "height_pt": 900, "scale": 2, "origin": [0, 0]}}
        # Old focus is already a text field ("主题") before the turn even starts!
        s_a.state = {"frontmost_app": "Mail", "ax_focus": {"role": "AXTextField", "title": "主题", "context": "新邮件"}}
        adapter_a = _ScriptedRealtimeAdapter(
            [
                "click 400 700\n",  # step 0 (cruise, dispatched=0) -> pre_click_roi
                "type 误输进旧主题栏\n",  # step 1 (roi=1) -> MUST BE BLOCKED even though AX focus is AXTextField!
                "click 400 700\n",  # step 2 (roi=1) -> click body -> moves focus to 正文
                "type 真正写进正文\n",  # step 3 -> succeeds in 正文
                "done 已写入正文\n",
            ]
        )
        ag_a = QwenDirectLiveAgent(s_a, adapter=adapter_a, db_path=":memory:", enable_roi_guard=False, heartbeat_s=0.1)
        s_a.live = ag_a
        await ag_a.start()
        # Verify mail send prompt guidance & ROI pre-click confirm hint distinguish chat vs mail.
        prompt_mac = ag_a._effective_base_prompt(user_hint="给同事发一封邮件")
        assert "key cmd+shift+d" in prompt_mac and "仅换行不会发送" in prompt_mac
        from freefall.live.qwen_direct import _ROI_PRE_CLICK_CONFIRM_HINT

        assert "聊天框" in _ROI_PRE_CLICK_CONFIRM_HINT and "邮件/表单" in _ROI_PRE_CLICK_CONFIRM_HINT
        s_a.media(HEADER.pack(1, 0.1, 1) + _solid_frame((20, 30, 40)))
        await s_a.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s_a.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 2, "captured": 0.1},
                }
            )
        )
        await ag_a._run_utterance(None, "点正文写真正写进正文", text_input=True)
        await ag_a.close()
        assert [c for c in ws_a.dispatched if c.startswith("type ")] == ['type "真正写进正文"']
        assert any("尚未真正点击" in t for t in adapter_a.texts)

        # Part B: Type-first `combo` right after `click->scheduled_inspect` is also blocked by `pre_click_not_executed`.
        holder_b: list[Session | None] = [None]
        ws_b = _ComposeWS(holder_b)
        s_b = Session(Config(stt="none"), ws_b)
        holder_b[0] = s_b
        s_b.mode = "drive"
        s_b.modes.add("drive")
        s_b.capture_mode = "screen"
        s_b.capabilities.update({"frame.inspect", "frame.inspect.region"})
        s_b.displays = {1: {"id": 1, "width_pt": 1440, "height_pt": 900, "scale": 2, "origin": [0, 0]}}
        s_b.state = {"frontmost_app": "Mail", "ax_focus": {"role": "AXTextField", "title": "主题", "context": "新邮件"}}
        adapter_b = _ScriptedRealtimeAdapter(
            [
                "click 400 700\n",  # step 0 -> pre_click_roi
                "combo\ntype 偷跑正文\nkey enter\nend\n",  # step 1 -> type-first combo MUST BE BLOCKED!
                "combo\nclick 500 850\ntype 合法连招正文\nend\n",  # step 2 -> click-first combo allowed!
                "done 完成\n",
            ]
        )
        ag_b = QwenDirectLiveAgent(s_b, adapter=adapter_b, db_path=":memory:", enable_roi_guard=False, heartbeat_s=0.1)
        s_b.live = ag_b
        await ag_b.start()
        s_b.media(HEADER.pack(1, 0.1, 1) + _solid_frame((20, 30, 40)))
        await s_b.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s_b.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 2, "captured": 0.1},
                }
            )
        )
        await ag_b._run_utterance(None, "点正文输入合法连招正文", text_input=True)
        await ag_b.close()
        assert all("偷跑正文" not in c for c in ws_b.dispatched), ws_b.dispatched
        assert any("合法连招正文" in c for c in ws_b.dispatched), ws_b.dispatched
        assert any("尚未真正点击" in t for t in adapter_b.texts)

        # Part C: Voice-turn `recipient_type_guard` gets full `native_vad_turn.transcript` goal_text
        # (even when voice_goal="" and user_note="") and blocks body text into 收件人!
        holder_c: list[Session | None] = [None]
        ws_c = _ComposeWS(holder_c)
        s_c = Session(Config(stt="none"), ws_c)
        holder_c[0] = s_c
        s_c.mode = "drive"
        s_c.modes.add("drive")
        s_c.capture_mode = "screen"
        s_c.capabilities.update({"frame.inspect", "frame.inspect.region"})
        s_c.displays = {1: {"id": 1, "width_pt": 1440, "height_pt": 900, "scale": 2, "origin": [0, 0]}}
        s_c.state = {"frontmost_app": "Mail", "ax_focus": {"role": "AXTextField", "title": "收件人", "context": "新邮件"}}
        adapter_c = _ScriptedRealtimeAdapter(
            [
                "click 500 650\n",  # step 1 (full-screen inspect after recipient guard) -> move focus to 正文
                "type 祝你新年快乐\n",  # step 2 -> succeeds in 正文
                "done 已填好\n",
            ]
        )
        ag_c = QwenDirectLiveAgent(s_c, adapter=adapter_c, db_path=":memory:", enable_roi_guard=False, heartbeat_s=0.1)
        ag_c.duplex = None
        s_c.live = ag_c
        await ag_c.start()
        frame_c = Frame(
            seq=1,
            t=s_c.clock.now(),
            jpeg=_solid_frame((25, 35, 45)),
            width=1024,
            height=640,
            meta={"display": 1, "scale": 2, "meta_received": True},
        )
        s_c.ring.push(frame_c)
        nt_voice = NativeVoiceTurn(
            authority=ag_c._capture_authority(),
            key=(1, "11"),
            onset_ts=1.0,
            barge_in=False,
            onset_rms=1800.0,
            transcript="给林清河发邮件写正文祝你新年快乐",
            raw_frame=frame_c,
        )
        # Step 0 voice turn attempts to type the body sentence straight into 收件人!
        nt_voice.delta_queue.put_nowait("type 祝你新年快乐\n")
        nt_voice.delta_queue.put_nowait(None)
        await ag_c._run_utterance(bytes(640), native_vad_turn=nt_voice)
        await ag_c.close()
        assert any("防误填拦截" in t for t in adapter_c.texts), adapter_c.texts
        # Body was NEVER typed while focus was in 收件人; only typed once after clicking 正文!
        assert [c for c in ws_c.dispatched if c.startswith("type ")] == ['type "祝你新年快乐"']

    asyncio.run(run())


def test_0995_own_floating_window_hint_invisible_island_coords_and_combo_recovery(monkeypatch):
    """`own_floating_window` recovery (both single click and inside `combo`) must mention the
    invisible StarDive floating island, blocked (x, y) coords, ±120 exclusion radius, and send
    shortcuts, while clearing ROI to full-screen inspect."""
    import brain_host

    brain_host.as_brain_host(monkeypatch, "macos")

    class _FloatingComboWS:
        def __init__(self, holder: list[Session | None]) -> None:
            self.holder = holder
            self.cmds: list[str] = []
            self.replies: list[str] = []

        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            s = self.holder[0]
            assert s is not None
            loop = asyncio.get_running_loop()
            mtype = msg.get("type")
            if mtype in ("live.transcript", "say"):
                txt = msg["data"].get("text", "")
                if txt:
                    self.replies.append(txt)
            elif mtype == "frame.request":
                req = dict(msg.get("data") or {})
                reg = req.get("region")
                size = (992, 640) if reg else (1376, 896)
                nseq = max(s.ring.seq, s.roi_ring.seq) + 1
                ts = s.clock.now() + 0.01
                meta: dict = {
                    "seq": nseq,
                    "width": size[0],
                    "height": size[1],
                    "display": 1,
                    "scale": 2,
                    "captured": ts,
                }
                if reg:
                    meta["crop_region"] = [float(v) for v in reg]
                loop.call_soon(s.media, HEADER.pack(1, ts, nseq) + _solid_frame((60, 70, 80), size=size))
                loop.call_soon(
                    lambda m=meta, t=ts: asyncio.create_task(
                        s.receive(
                            json.dumps(
                                {"type": "media.frame.meta", "id": f"m_{m['seq']}", "session": s.id, "ts": t, "data": m}
                            )
                        )
                    )
                )
            elif mtype == "computer.commands":
                for item in msg["data"]["cmds"]:
                    line = item["line"]
                    self.cmds.append(line)
                    if line.startswith("click "):
                        ack = {
                            "type": "computer.command.results",
                            "data": {
                                "results": [
                                    {
                                        "cmd_id": item["cmd_id"],
                                        "ok": False,
                                        "error": "off_target_window",
                                        "via": "none",
                                        "observed": {"via": "none", "posted": "0", "reason": "own_floating_window"},
                                    }
                                ]
                            },
                        }
                    else:
                        ack = {
                            "type": "computer.command.results",
                            "data": {
                                "results": [
                                    {
                                        "cmd_id": item["cmd_id"],
                                        "ok": True,
                                        "via": "hid-events",
                                        "observed": {"via": "hid-events", "posted": "1"},
                                    }
                                ]
                            },
                        }
                    loop.call_soon(lambda a=ack: asyncio.create_task(s.receive(json.dumps(a))))

    async def run():
        holder: list[Session | None] = [None]
        ws = _FloatingComboWS(holder)
        s = Session(Config(stt="none", safety_profile="payment_only"), ws)
        holder[0] = s
        s.platform = "macos"
        s.mode = "drive"
        s.modes.add("drive")
        s.capture_mode = "screen"
        s.capabilities.update({"frame.inspect", "frame.inspect.region"})
        s.displays = {1: {"id": 1, "width_pt": 1440, "height_pt": 900, "scale": 2, "origin": [0, 0]}}
        adapter = _ScriptedRealtimeAdapter(
            [
                "click 505 42\n",  # step 0 (cruise) -> pre_click_roi
                "combo\nclick 512 88\nkey enter\nend\n",  # step 1 (roi=1) -> hits floating island inside combo!
                "key cmd+shift+d\n",  # step 2 (full-screen inspect) -> recovers using send shortcut!
                "done 邮件已发送\n",
                "done 邮件已发送\n",
            ]
        )
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:", enable_roi_guard=False, heartbeat_s=0.1)
        s.live = agent
        await agent.start()
        s.media(HEADER.pack(1, 0.1, 1) + _solid_frame((45, 55, 65)))
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 2, "captured": 0.1},
                }
            )
        )
        await agent._run_utterance(None, "点击发送邮件", text_input=True)
        await agent.close()
        return ws, adapter

    ws, adapter = asyncio.run(run())
    hint_step2 = adapter.texts[2]
    assert "截图中不可见" in hint_step2
    assert "±120" in hint_step2
    assert "key cmd+shift+d" in hint_step2
    assert "坐标 (" in hint_step2
    assert adapter.crop_regions[2] is None
    assert any("邮件已发送" in r for r in ws.replies)
    assert any(c == "press cmd+shift+d" for c in ws.cmds)


def test_0996_animated_canvas_roi_reobserve_stays_sticky_and_passes_gate3_without_wait_loop(monkeypatch):
    """0.99.6 Block 2 E2E (PvZ animated canvas):
    1. Continuous animation (`PixelDiffTracker` overflow streak >= 3) forwards `continuous_animation=True`
       and `high_risk=bool(sensitive_intent or confirm_token)` to `check_frame_roi_mutation`.
    2. 1st `skipped_roi_mutated` in `pre_click_roi`/`sticky_roi` (`not sensitive_intent`, foreground unchanged)
       stays in `sticky_roi` on the updated frame instead of kicking out to full-screen `other`.
    3. `wait` does NOT clear `_roi_reobserved_target` or `consecutive_stale_click_vetoes`.
    4. 2nd confirmation click on a strictly newer `frame_seq` passes Python ROI pre-check to Gate 3.
    5. `sensitive_intent=True`, >6.0s TTL expiry, or foreground app/window change still strictly blocks."""
    import time
    from freefall.live import qwen_direct as qd_mod
    from freefall.types import Frame

    observed_kwargs: list[dict] = []
    orig_roi_check = qd_mod.check_frame_roi_mutation

    def _spy_roi_check(*args, **kwargs):
        observed_kwargs.append(dict(kwargs))
        return orig_roi_check(*args, **kwargs)

    monkeypatch.setattr(qd_mod, "check_frame_roi_mutation", _spy_roi_check)

    async def run():
        holder: list[Session | None] = [None]
        frame_reqs: list[dict] = []
        dispatched: list[str] = []

        def _sprite_frame(sprite_rgb: tuple[int, int, int], size: tuple[int, int] = (1024, 640)) -> bytes:
            img = Image.new("RGB", size, (35, 45, 55))
            cx, cy = size[0] // 2, size[1] // 2
            ImageDraw.Draw(img).rectangle([cx - 48, cy - 48, cx + 48, cy + 48], fill=sprite_rgb)
            buf = BytesIO()
            img.save(buf, format="JPEG", quality=85)
            return buf.getvalue()

        class _AnimCanvasWS:
            async def send(self, raw: str) -> None:
                msg = json.loads(raw)
                s = holder[0]
                if s is None:
                    return
                loop = asyncio.get_running_loop()
                mtype = msg.get("type")
                if mtype == "frame.request":
                    req = dict(msg.get("data") or {})
                    frame_reqs.append(req)
                    reg = req.get("region")
                    # Push an updated full-screen anchor with localized animated sprite (< 35% of screen)
                    base_seq = max(s.ring.seq, s.roi_ring.seq) + 1
                    ts = s.clock.now() + 0.01
                    anchor_col = ((30 + base_seq * 40) % 220, 90, 120)
                    s.media(HEADER.pack(1, ts, base_seq) + _sprite_frame(anchor_col))
                    await s.receive(
                        json.dumps(
                            {
                                "type": "media.frame.meta",
                                "id": f"m_{base_seq}",
                                "session": s.id,
                                "ts": ts,
                                "data": {
                                    "seq": base_seq,
                                    "width": 1024,
                                    "height": 640,
                                    "display": 1,
                                    "scale": 2,
                                    "captured": ts,
                                    "diff_tiles": [],
                                    "diff_tile_overflow": True,
                                },
                            }
                        )
                    )
                    roi_seq = base_seq + 1
                    ts2 = ts + 0.01
                    meta: dict = {
                        "seq": roi_seq,
                        "width": 992 if reg else 1376,
                        "height": 640 if reg else 896,
                        "display": 1,
                        "scale": 2,
                        "captured": ts2,
                    }
                    if reg:
                        meta["crop_region"] = [float(v) for v in reg]
                    s.media(HEADER.pack(1, ts2, roi_seq) + _sprite_frame(anchor_col, size=(meta["width"], meta["height"])))
                    await s.receive(
                        json.dumps(
                            {
                                "type": "media.frame.meta",
                                "id": f"m_{roi_seq}",
                                "session": s.id,
                                "ts": ts2,
                                "data": meta,
                            }
                        )
                    )
                elif mtype == "computer.commands":
                    for item in msg["data"]["cmds"]:
                        dispatched.append(item["line"])
                        ack = {
                            "type": "computer.command.results",
                            "data": {"results": [{"cmd_id": item["cmd_id"], "ok": True, "via": "cg"}]},
                        }
                        loop.call_soon(lambda a=ack: asyncio.create_task(s.receive(json.dumps(a))))

        ws = _AnimCanvasWS()
        s = Session(Config(stt="none"), ws)
        holder[0] = s
        s.owner = True
        s.mode = "drive"
        s.modes.add("drive")
        s.capture_mode = "screen"
        s.capabilities.update({"frame.inspect", "frame.inspect.region", "seed.direct"})
        s.displays = {1: {"id": 1, "width_pt": 1440, "height_pt": 900, "scale": 2, "origin": [0, 0]}}
        s.state = {"frontmost_app": "Chrome", "window_title": "植物大战僵尸"}

        class _AnimMutatingAdapter(_ScriptedRealtimeAdapter):
            async def stream_turn(self, context, frame, user_text="", **kwargs):  # type: ignore[override]
                if getattr(frame, "crop_region", None) is not None:
                    # Push a live animation sprite frame while the model is thinking in ROI so pre-click ROI sees mutation.
                    mut_seq = max(s.ring.seq, s.roi_ring.seq) + 1
                    ts_m = s.clock.now() + 0.01
                    s.media(HEADER.pack(1, ts_m, mut_seq) + _sprite_frame((250, 230, 10)))
                    await s.receive(
                        json.dumps(
                            {
                                "type": "media.frame.meta",
                                "id": f"m_{mut_seq}",
                                "session": s.id,
                                "ts": ts_m,
                                "data": {
                                    "seq": mut_seq,
                                    "width": 1024,
                                    "height": 640,
                                    "display": 1,
                                    "scale": 2,
                                    "captured": ts_m,
                                    "diff_tiles": [],
                                    "diff_tile_overflow": True,
                                },
                            }
                        )
                    )
                async for chunk in super().stream_turn(context, frame, user_text=user_text, **kwargs):
                    yield chunk

        adapter = _AnimMutatingAdapter(
            [
                "click 500 500\n",  # step 0 (cruise) -> pre_click_roi
                "click 500 500\n",  # step 1 (pre_click_roi) -> 1st skipped_roi_mutated -> stays in sticky_roi!
                "wait 10\n",        # step 2 (sticky_roi) -> wait MUST NOT clear _roi_reobserved_target!
                "click 500 500\n",  # step 3 (sticky_roi, newer frame_seq) -> Python pre-check passes to Gate 3!
                "done 已点击开始冒险\n",
            ]
        )
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:", enable_roi_guard=True, heartbeat_s=0.05)
        s.live = agent
        # Prime continuous animation state (3 overflow frames)
        for k in range(1, 4):
            f_ov = Frame(
                seq=k,
                t=0.05 * k,
                jpeg=_solid_frame((30 * k, 40, 50)),
                width=1024,
                height=640,
                meta={"display": 1, "scale": 2, "meta_received": True, "diff_tiles": [], "diff_tile_overflow": True},
            )
            agent.pixel_diff.record_ambient(f_ov, 0.05 * k)
        assert agent.pixel_diff.is_continuous_animation_active(0.2) is True

        await agent.start()
        s.media(HEADER.pack(1, 0.2, 4) + _solid_frame((30, 40, 50)))
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_4",
                    "session": s.id,
                    "ts": 0.2,
                    "data": {"seq": 4, "width": 1024, "height": 640, "display": 1, "scale": 2, "captured": 0.2},
                }
            )
        )
        await agent._run_utterance(None, "点击开始冒险", text_input=True)

        # Verify sensitive_intent=True NEVER bypasses Python ROI pre-check even on 2nd click with newer frame_seq
        f_s1 = Frame(seq=100, t=5.0, jpeg=_solid_frame((10, 10, 10)), width=1024, height=640, meta={"display": 1, "scale": 2, "meta_received": True})
        f_s2 = Frame(seq=101, t=5.1, jpeg=_solid_frame((240, 20, 20)), width=1024, height=640, meta={"display": 1, "scale": 2, "meta_received": True})
        f_s3 = Frame(seq=102, t=5.2, jpeg=_solid_frame((10, 240, 10)), width=1024, height=640, meta={"display": 1, "scale": 2, "meta_received": True})
        s.ring.push(f_s1)
        s.ring.push(f_s2)
        rc1, _ = await agent._dispatch_dsl(
            ActionCommand("click", {"x": 500, "y": 500}, raw="click 500 500"),
            f_s1,
            time.monotonic(),
            sensitive_intent=True,
        )
        assert rc1.startswith("skipped_roi_mutated(")
        s.ring.push(f_s3)
        rc2, _ = await agent._dispatch_dsl(
            ActionCommand("click", {"x": 500, "y": 500}, raw="click 500 500"),
            f_s2,
            time.monotonic(),
            sensitive_intent=True,
        )
        assert rc2.startswith("skipped_roi_mutated(")
        assert observed_kwargs[-1].get("high_risk") is True

        # Verify TTL expiry (> 6.0s) re-blocks non-sensitive click
        agent._roi_reobserved_target = (500, 500, 100, time.monotonic() - 7.0)
        rc_exp, _ = await agent._dispatch_dsl(
            ActionCommand("click", {"x": 500, "y": 500}, raw="click 500 500"),
            f_s2,
            time.monotonic(),
            sensitive_intent=False,
        )
        assert rc_exp.startswith("skipped_roi_mutated(")

        # Verify foreground window change re-blocks non-sensitive click
        agent._roi_reobserved_target = (500, 500, 100, time.monotonic())
        agent._roi_reobserved_page_key = ("chrome", "植物大战僵尸")
        s.state = {"frontmost_app": "Chrome", "window_title": "系统弹窗"}
        rc_fg, _ = await agent._dispatch_dsl(
            ActionCommand("click", {"x": 500, "y": 500}, raw="click 500 500"),
            f_s2,
            time.monotonic(),
            sensitive_intent=False,
        )
        assert rc_fg.startswith("skipped_roi_mutated(")

        await agent.close()
        return frame_reqs, dispatched, adapter.texts

    frame_reqs, dispatched, texts = asyncio.run(run())
    # Req 0 = pre_click_roi, Req 1 = sticky_roi after 1st skipped_roi_mutated (NOT fullscreen `other`!)
    assert len(frame_reqs) >= 2
    assert frame_reqs[0].get("region") is not None
    assert frame_reqs[1].get("region") is not None
    assert any("保留当前局部聚焦" in t for t in texts)
    # 2nd click after interleaved wait passed Python pre-check and reached client Gate 3!
    assert len(dispatched) == 1
    assert any(kw.get("continuous_animation") is True and kw.get("high_risk") is False for kw in observed_kwargs)


def test_0996_minesweeper_weak_visual_stopwatch_stall_and_multistep_click_count_done_guard(monkeypatch):
    """0.99.6 Block 3 E2E (Minesweeper):
    1. Remote ticking stopwatch (`strong_evidence=False` from `PixelDiffTracker.classify_change`)
       propagates `strong_visual_evidence=False` into `progress.observe_click` and `progress.evaluate_step`
       so `click_zones` is NOT cleared and repeated same-cell clicking halts promptly instead of 18 loops.
    2. Multi-step click-count early-`done` guard intercepts premature `done` once (`incomplete_multi_step_retry`)
       when fewer than N clicks were dispatched, and lets genuine blocker/踩雷 `done` through immediately."""

    async def run():
        holder: list[Session | None] = [None]
        dispatched_clicks: list[str] = []

        class _StopwatchWS:
            def __init__(self) -> None:
                self.base_img = _solid_frame((60, 70, 80))

            async def send(self, raw: str) -> None:
                msg = json.loads(raw)
                s = holder[0]
                if s is None:
                    return
                loop = asyncio.get_running_loop()
                if msg.get("type") == "computer.commands":
                    for item in msg["data"]["cmds"]:
                        dispatched_clicks.append(item["line"])
                        await s.receive(
                            json.dumps(
                                {
                                    "type": "computer.command.results",
                                    "data": {"results": [{"cmd_id": item["cmd_id"], "ok": True, "via": "cg"}]},
                                }
                            )
                        )

                    # Post-click frame arrives AFTER ack: ONLY distant stopwatch tile 35 ticks with 120px!
                    async def _push_stopwatch_post() -> None:
                        await asyncio.sleep(0.005)
                        nseq = s.ring.seq + 1
                        ts = s.clock.now() + 0.01
                        tick_img = _solid_frame((60, 70, 80 + (nseq * 17) % 100))
                        s.media(HEADER.pack(1, ts, nseq) + tick_img)
                        meta = {
                            "seq": nseq,
                            "width": 1024,
                            "height": 640,
                            "display": 1,
                            "scale": 2,
                            "captured": ts,
                            "diff_tiles": [[35, 120, 180, 14, 12]],
                            "diff_tile_overflow": False,
                        }
                        await s.receive(
                            json.dumps(
                                {"type": "media.frame.meta", "id": f"m_{nseq}", "session": s.id, "ts": ts, "data": meta}
                            )
                        )

                    loop.create_task(_push_stopwatch_post())

        ws = _StopwatchWS()
        s = Session(Config(stt="none"), ws)
        holder[0] = s
        s.mode = "drive"
        s.modes.add("drive")
        s.capture_mode = "screen"
        s.displays = {1: {"id": 1, "width_pt": 1024, "height_pt": 640, "scale": 1, "origin": [0, 0]}}
        # Repeated clicks on the exact same dead cell (500, 500) while distant stopwatch ticks:
        # Must stall-halt well before 18 clicks!
        adapter = _ScriptedRealtimeAdapter(["click 500 500\n"] * 12)
        agent = QwenDirectLiveAgent(
            s, adapter=adapter, db_path=":memory:", max_steps=12, enable_roi_guard=False, heartbeat_s=0.05
        )
        s.live = agent
        await agent.start()
        s.media(HEADER.pack(1, 0.1, 1) + ws.base_img)
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 1, "captured": 0.1},
                }
            )
        )
        from freefall.stardive.progress import TaskProgress

        seen_observe_strong: list[bool | None] = []
        seen_eval_strong: list[bool | None] = []
        orig_observe_click = TaskProgress.observe_click
        orig_evaluate_step = TaskProgress.evaluate_step

        def _spy_observe_click(self_p, *a, **kw):
            seen_observe_strong.append(kw.get("strong_visual_evidence"))
            return orig_observe_click(self_p, *a, **kw)

        def _spy_evaluate_step(self_p, *a, **kw):
            seen_eval_strong.append(kw.get("strong_visual_evidence"))
            return orig_evaluate_step(self_p, *a, **kw)

        monkeypatch.setattr(TaskProgress, "observe_click", _spy_observe_click)
        monkeypatch.setattr(TaskProgress, "evaluate_step", _spy_evaluate_step)

        await agent._run_utterance(None, "点开中间雷区格子", text_input=True)
        assert False in seen_observe_strong, seen_observe_strong
        assert False in seen_eval_strong, seen_eval_strong
        assert agent.stats["stall_halts"] >= 1
        assert len(dispatched_clicks) <= 10, f"Stopwatch bypassed stall guard: {len(dispatched_clicks)} clicks"
        await agent.close()

        # Part 2: Multi-step click-count early-`done` guard (`incomplete_multi_step_retry`)
        dispatched_clicks.clear()
        s2 = Session(Config(stt="none"), ws)
        holder[0] = s2
        s2.mode = "drive"
        s2.modes.add("drive")
        s2.capture_mode = "screen"
        s2.displays = {1: {"id": 1, "width_pt": 1024, "height_pt": 640, "scale": 1, "origin": [0, 0]}}
        adapter2 = _ScriptedRealtimeAdapter(
            [
                "click 300 400\n",
                "click 400 400\n",
                "done 已经点好了\n",  # Only 2/5 clicks -> intercepted once by incomplete_multi_step_retry!
                "combo\nclick 500 400\nclick 600 400\nclick 700 400\nend\n",
                "done 已完成全部 5 次点击\n",
            ]
        )
        agent2 = QwenDirectLiveAgent(
            s2, adapter=adapter2, db_path=":memory:", max_steps=10, enable_roi_guard=False, heartbeat_s=0.05
        )
        s2.live = agent2
        await agent2.start()
        s2.media(HEADER.pack(1, 0.1, 1) + ws.base_img)
        await s2.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s2.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 1, "captured": 0.1},
                }
            )
        )
        await agent2._run_utterance(None, "连续点击5次空白格子", text_input=True)
        assert any("多步计数提醒" in t and "还差 3 次" in t for t in adapter2.texts)
        assert len(dispatched_clicks) == 5
        await agent2.close()

        # Part 3: Genuine blocker/踩雷 `done` is NOT intercepted even when < 5 clicks
        dispatched_clicks.clear()
        s3 = Session(Config(stt="none"), ws)
        holder[0] = s3
        s3.mode = "drive"
        s3.modes.add("drive")
        s3.capture_mode = "screen"
        s3.displays = {1: {"id": 1, "width_pt": 1024, "height_pt": 640, "scale": 1, "origin": [0, 0]}}
        adapter3 = _ScriptedRealtimeAdapter(
            [
                "click 300 400\n",
                "done 踩雷了，游戏结束\n",
            ]
        )
        agent3 = QwenDirectLiveAgent(
            s3, adapter=adapter3, db_path=":memory:", max_steps=6, enable_roi_guard=False, heartbeat_s=0.05
        )
        s3.live = agent3
        await agent3.start()
        s3.media(HEADER.pack(1, 0.1, 1) + ws.base_img)
        await s3.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s3.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 1, "captured": 0.1},
                }
            )
        )
        await agent3._run_utterance(None, "连续点击5次空白格子", text_input=True)
        assert all("多步计数提醒" not in t for t in adapter3.texts)
        assert len(dispatched_clicks) == 1
        await agent3.close()

    asyncio.run(run())


def test_0996_overlay_draw_guard_blocks_draw_circle_in_flight_filter_and_allows_explicit_annotate():
    """0.99.6 Block 5 E2E:
    - '框选' no longer activates canvas-drawing prompt (`_CANVAS_DRAW_HINT_RE`).
    - In drive mode for actionable filter/booking goals ('帮我订机票，框选上午出发'), `draw_circle`/`draw_box`
      is intercepted (`overlay_draw_in_action_task`) and redirected to `click`.
    - Explicit annotation goals ('把上午出发圈出来给我看') still allow `draw_circle`."""

    async def run():
        dispatched: list[str] = []
        drawn_shapes: list[str] = []

        class _OverlayGuardWS:
            def __init__(self, holder: list[Session | None]) -> None:
                self.holder = holder

            async def send(self, raw: str) -> None:
                msg = json.loads(raw)
                s = self.holder[0]
                if s is None:
                    return
                mtype = msg.get("type")
                if mtype == "ink.draw":
                    drawn_shapes.append(str((msg.get("data") or {}).get("shape", "")))
                elif mtype == "computer.commands":
                    for item in msg["data"]["cmds"]:
                        dispatched.append(item["line"])
                        await s.receive(
                            json.dumps(
                                {
                                    "type": "computer.command.results",
                                    "data": {"results": [{"cmd_id": item["cmd_id"], "ok": True, "via": "cg"}]},
                                }
                            )
                        )

        holder: list[Session | None] = [None]
        ws = _OverlayGuardWS(holder)
        s = Session(Config(stt="none"), ws)
        holder[0] = s
        s.mode = "drive"
        s.modes.add("drive")
        s.capture_mode = "screen"
        s.displays = {1: {"id": 1, "width_pt": 1024, "height_pt": 640, "scale": 1, "origin": [0, 0]}}
        adapter = _ScriptedRealtimeAdapter(
            [
                "draw_circle 240 360 30 上午出发\n",  # Intercepted!
                "click 240 360\n",                    # Recovers with real click!
                "done 已勾选上午出发\n",
            ]
        )
        agent = QwenDirectLiveAgent(
            s, adapter=adapter, db_path=":memory:", enable_roi_guard=False, heartbeat_s=0.05
        )
        s.live = agent
        assert agent._needs_canvas_draw_prompt("帮我订机票，框选上午出发") is False

        await agent.start()
        s.media(HEADER.pack(1, 0.1, 1) + _solid_frame((40, 50, 60)))
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1024, "height": 640, "display": 1, "scale": 1, "captured": 0.1},
                }
            )
        )
        await agent._run_utterance(None, "帮我订机票，框选上午出发", text_input=True)
        assert any("不会勾选复选框" in t and "改用 click" in t for t in adapter.texts)
        assert any(cmd.startswith("click ") for cmd in dispatched)
        assert "circle" not in drawn_shapes

        # Explicit annotate goal STILL allows draw_circle!
        adapter_ann = _ScriptedRealtimeAdapter(
            [
                "draw_circle 240 360 30 上午出发\n",
                "done 已圈出上午出发\n",
            ]
        )
        agent2 = QwenDirectLiveAgent(
            s, adapter=adapter_ann, db_path=":memory:", enable_roi_guard=False, heartbeat_s=0.05
        )
        s.live = agent2
        await agent2.start()
        await agent2._run_utterance(None, "把上午出发那个选项圈出来给我看", text_input=True)
        assert all("不会勾选复选框" not in t for t in adapter_ann.texts)
        assert "circle" in drawn_shapes
        await agent2.close()
        await agent.close()

    asyncio.run(run())
