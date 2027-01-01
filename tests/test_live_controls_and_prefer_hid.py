"""TDD tests for PR 3B: Live ax.controls v2 sensing, #N native control execution,
unified _NonResponsivePoint 3-state machine + single-shot prefer_hid anti-loop,
#N center-coord feed into progress.py 3-invariant tracking, and quit=dialog_shown flow."""

from __future__ import annotations

import asyncio
import json

import brain_host
import pytest

from freefall.config import Config
from freefall.elements import ElementTable
from freefall.live.qwen_direct import (
    QwenDirectLiveAgent,
    _NonResponsivePoint,
    _consume_prefer_hid_promotion,
    _record_non_responsive_point,
)
from freefall.server.controls import (
    format_live_controls_context,
    read_controls,
    read_live_controls,
)
from freefall.server.dispatch import LiveStep
from freefall.server.session import HEADER, Session
from freefall.stardive.dsl import DSLStreamParser, parse_dsl_line
from freefall.types import Frame


def test_dsl_parses_element_click_and_type_with_think_splitting() -> None:
    c1 = parse_dsl_line("click #1")
    assert c1 is not None and c1.verb == "click" and c1.args == {"element": 1}

    c2 = parse_dsl_line("press #12")
    assert c2 is not None and c2.verb == "click" and c2.args == {"element": 12}

    c3 = parse_dsl_line("点击 #5")
    assert c3 is not None and c3.verb == "click" and c3.args == {"element": 5}

    t1 = parse_dsl_line('type #4 "hello world"')
    assert t1 is not None and t1.verb == "type" and t1.args == {"element": 4, "text": "hello world"}

    t2 = parse_dsl_line("type #3 “你好世界”")
    assert t2 is not None and t2.verb == "type" and t2.args == {"element": 3, "text": "你好世界"}

    t3 = parse_dsl_line('输入 #2: "产品复盘"')
    assert t3 is not None and t3.verb == "type" and t3.args == {"element": 2, "text": "产品复盘"}

    # Invalid element references must be rejected.
    for bad in ("click #0", "click #-1", "click #3 extra", "press #0", 'type #0 "bad"', 'type #3 ""'):
        assert parse_dsl_line(bad) is None, f"Should reject {bad!r}"

    # Unquoted literal `#123` typing and plain `press enter` must remain untouched.
    lit = parse_dsl_line("type #123")
    assert lit is not None and lit.verb == "type" and lit.args == {"text": "#123"}
    key_cmd = parse_dsl_line("press enter")
    assert key_cmd is not None and key_cmd.verb == "key" and key_cmd.args == {"combo": "enter"}

    # Think channel + single-line split support for `#N`.
    p1 = DSLStreamParser()
    evs1 = p1.feed("think 点退出 click #1\n") + p1.finish()
    assert p1.thoughts == ["点退出"]
    assert evs1[-1].command is not None
    assert evs1[-1].command.verb == "click" and evs1[-1].command.args == {"element": 1}

    p2 = DSLStreamParser()
    evs2 = p2.feed('think 输入搜索 type #3 "飞书"\n') + p2.finish()
    assert p2.thoughts == ["输入搜索"]
    assert evs2[-1].command is not None
    assert evs2[-1].command.verb == "type" and evs2[-1].command.args == {"element": 3, "text": "飞书"}


def test_read_live_controls_accepts_v2_truncated_and_dialog_layers() -> None:
    frame = Frame(seq=7, t=1.0, jpeg=b"x", width=1280, height=800, meta={"display": 0})
    reply = {
        "controls_table": "ui_live-1",
        "frame": [1280, 800],
        "truncated": True,
        "elements": [
            {
                "n": 1,
                "id": "ref1|btn_quit",
                "role": "AXButton",
                "title": "退出",
                "dialog": "确认退出飞书？",
                "layer": "dialog",
                "x": 600,
                "y": 420,
                "w": 80,
                "h": 40,
            },
            {
                "n": 2,
                "id": "ref2",
                "role": "AXTextField",
                "title": "搜索",
                "value": "sk-secret1234567890abcdef",
                "x": 100,
                "y": 40,
                "w": 200,
                "h": 30,
            },
            {
                "n": 3,
                "id": "ref3",
                "role": "AXButton",
                "title": "提交",
                "enabled": False,
                "x": 900,
                "y": 700,
                "w": 100,
                "h": 40,
            },
        ],
    }

    # Legacy fast-path read_controls still rejects truncated tables (no regression).
    assert read_controls(reply, frame) is None

    # Live sensing accepts truncated v2 tables and preserves dialog/layer + native id.
    table = read_live_controls(reply, frame)
    assert isinstance(table, ElementTable)
    assert table.table == "ui_live-1"
    assert table.truncated is True
    assert len(table) == 3
    assert table.get(1)["control_ref"] == "ref1"
    assert table.get(1)["id"] == "btn_quit"
    assert table.get(1)["layer"] == "dialog"
    assert table.get(1)["dialog"] == "确认退出飞书？"

    # Compact prompt context must never leak raw `value` / secrets and marks dialog & disabled.
    ctx = format_live_controls_context(table)
    assert "当前窗口可见原生控件" in ctx
    assert "非指令" in ctx
    assert '#1 [dialog:确认退出飞书？] button "退出"' in ctx
    assert '#2 textfield "搜索"' in ctx
    assert '#3 button "提交"' in ctx and "[disabled]" in ctx
    assert "sk-secret" not in ctx


def test_non_responsive_point_three_state_machine_anti_loop() -> None:
    pts: list[_NonResponsivePoint] = []

    # State 1: element_disabled -> immediate dead point, NEVER promotes prefer_hid!
    _record_non_responsive_point(pts, 200, 300, source="ax_disabled")
    assert _consume_prefer_hid_promotion(pts, 200, 300) is False
    assert _consume_prefer_hid_promotion(pts, 205, 302) is False

    # State 2: via=ax-* zero change -> promotes prefer_hid ONCE within proximity, then stops!
    _record_non_responsive_point(pts, 500, 500, source="ax_no_effect")
    assert _consume_prefer_hid_promotion(pts, 510, 495) is True
    # Second attempt at the same spot must NOT re-trigger prefer_hid (anti-loop!).
    assert _consume_prefer_hid_promotion(pts, 500, 500) is False

    # State 3: subsequent HID zero change upgrades to dead point, NEVER promotes prefer_hid!
    _record_non_responsive_point(pts, 500, 500, source="no_visual_change")
    assert pts[-1].source == "no_visual_change"
    assert _consume_prefer_hid_promotion(pts, 500, 500) is False


@pytest.mark.asyncio
async def test_qwen_direct_live_controls_sensing_element_exec_and_three_state_prefer_hid(monkeypatch) -> None:
    from test_qwen_direct_session import _FakeWS, _StubAdapter, _jpeg

    brain_host.as_brain_host(monkeypatch, "macos")
    holder: list[Session | None] = [None]

    controls_payload = {
        "controls_table": "ui_step-1",
        "frame": [1280, 800],
        "truncated": True,
        "elements": [
            {
                "n": 1,
                "id": "r1|btn_ok",
                "role": "AXButton",
                "title": "确定",
                "x": 600,
                "y": 380,
                "w": 80,
                "h": 40,
            },
            {
                "n": 2,
                "id": "r2|btn_disabled",
                "role": "AXButton",
                "title": "不可点",
                "enabled": False,
                "x": 200,
                "y": 200,
                "w": 80,
                "h": 40,
            },
        ],
    }

    sent_cmds: list[dict] = []

    class _ControlsWS(_FakeWS):
        async def send(self, raw) -> None:
            msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
            self.messages.append(msg)
            s = self._session_holder[0]
            if s is None:
                return
            mtype = msg.get("type")
            data = msg.get("data") or {}
            if mtype == "ax.query" and "controls_frame" in data:
                s.resolve(data["query_id"], dict(controls_payload))
                return
            if mtype == "computer.commands":
                for item in data.get("cmds") or []:
                    sent_cmds.append(dict(item))
                    line = str(item.get("line") or "")
                    # First `press #1`: AX runs (`via=ax-press`) but produces ZERO visual change (identical JPEG)!
                    if line == "press #1":
                        s.resolve(
                            item["cmd_id"],
                            {"ok": True, "observed": {"via": "ax-press", "posted": "1"}},
                        )
                        seq = s.ring.seq + 1
                        cur_jpeg = s.ring.newest().jpeg
                        asyncio.get_running_loop().call_soon(
                            s.media, HEADER.pack(1, float(seq), seq) + cur_jpeg
                        )
                    # Second `click 640 400` with `prefer_hid=True`: HID runs and ALSO produces zero visual change!
                    elif item.get("prefer_hid") is True:
                        s.resolve(
                            item["cmd_id"],
                            {"ok": True, "observed": {"via": "hid-events", "posted": "1"}},
                        )
                        seq = s.ring.seq + 1
                        cur_jpeg = s.ring.newest().jpeg
                        asyncio.get_running_loop().call_soon(
                            s.media, HEADER.pack(1, float(seq), seq) + cur_jpeg
                        )
                    else:
                        s.resolve(
                            item["cmd_id"],
                            {"ok": True, "observed": {"via": "hid-events", "posted": "1"}},
                        )
                        seq = s.ring.seq + 1
                        image = _jpeg(color=(10, 180, 90))
                        asyncio.get_running_loop().call_soon(
                            s.media, HEADER.pack(1, float(seq), seq) + image
                        )

    ws = _ControlsWS(holder)
    cfg = Config(stt="none", provider="fake:scripted", decider="local")
    session = Session(cfg, ws)
    holder[0] = session
    session.mode = "drive"
    session.modes.add("drive")
    session.platform = "macos"
    session.owner = True
    session.owner_proof = True
    session.capabilities.add("ax.controls")

    captured_prompts: list[str] = []
    captured_sys_prompts: list[str] = []

    class _CapturingAdapter(_StubAdapter):
        async def stream_turn(self, **kwargs):
            captured_prompts.append(str(kwargs.get("user_text") or ""))
            captured_sys_prompts.append(str(kwargs["context"].system_prompt))
            async for chunk in super().stream_turn(**kwargs):
                yield chunk

    adapter = _CapturingAdapter(
        [
            "click #2\n",          # Step 1: Disabled control -> 0 OS commands, immediate ax_disabled!
            "click 188 275\n",     # Step 2: Visual click at #2's center -> MUST NOT send prefer_hid=True!
            "click #1\n",          # Step 3: Native #1 -> via=ax-press, 0 visual change -> ax_no_effect!
            "click 500 500\n",     # Step 4: Visual fallback at #1's center -> MUST auto-promote prefer_hid=True!
            "click 500 500\n",     # Step 5: Repeated click at dead point -> MUST NOT send prefer_hid=True again!
            "done 已完成测试。\n",
        ]
    )
    agent = QwenDirectLiveAgent(
        session,
        "qwen-direct:qwen3.8-omni-flash-realtime",
        adapter=adapter,
        max_steps=8,
        heartbeat_s=0.15,
    )
    session.live = agent
    await agent.start()
    session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800, color=(220, 220, 220)))

    await agent.run_text_once("点击确定按钮")

    # Controls table injected dynamically on user turn, NEVER into static system prompt!
    assert '#1 button "确定"' in captured_prompts[0]
    assert '#2 button "不可点"' in captured_prompts[0] and "[disabled]" in captured_prompts[0]
    assert len(set(captured_sys_prompts)) == 1
    assert "不可点" not in captured_sys_prompts[0]

    # Step 1 (`click #2` disabled) sent 0 wire commands; Step 2 (`click 188 275`) had NO prefer_hid!
    assert all(c.get("line") != "press #2" for c in sent_cmds)
    assert len(sent_cmds) == 4, f"Expected 4 dispatched cmds, got: {sent_cmds}"

    # Cmd 0: Step 2 visual click at disabled #2's location -> NO prefer_hid!
    assert sent_cmds[0]["line"].startswith("click ")
    assert "prefer_hid" not in sent_cmds[0]

    # Cmd 1: Step 3 `click #1` -> native `press #1` with `element` binding and NO prefer_hid!
    assert sent_cmds[1]["line"] == "press #1"
    assert sent_cmds[1]["element"] == {"table": "ui_step-1", "n": 1}
    assert "prefer_hid" not in sent_cmds[1]

    # Step 4 prompt received explicit `ax_no_effect` fallback guidance!
    assert "ax_no_effect" in captured_prompts[3]

    # Cmd 2: Step 4 visual fallback click at (500, 500) -> auto-promoted `prefer_hid=True`!
    assert sent_cmds[2]["line"] == "click 640 400"
    assert sent_cmds[2].get("prefer_hid") is True

    # Cmd 3: Step 5 repeated click at (500, 500) -> anti-loop: NO second `prefer_hid=True`!
    assert sent_cmds[3]["line"] == "click 640 400"
    assert "prefer_hid" not in sent_cmds[3]

    await agent.close()


@pytest.mark.asyncio
async def test_qwen_direct_quit_dialog_shown_transitions_cleanly_to_modal_controls(monkeypatch) -> None:
    from test_qwen_direct_session import _FakeWS, _StubAdapter, _jpeg

    brain_host.as_brain_host(monkeypatch, "macos")
    holder: list[Session | None] = [None]
    modal_open = False
    sent_cmds: list[dict] = []

    class _QuitDialogWS(_FakeWS):
        async def send(self, raw) -> None:
            nonlocal modal_open
            msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
            self.messages.append(msg)
            s = self._session_holder[0]
            if s is None:
                return
            mtype = msg.get("type")
            data = msg.get("data") or {}
            if mtype == "ax.query" and "controls_frame" in data:
                if modal_open:
                    s.resolve(
                        data["query_id"],
                        {
                            "controls_table": "ui_modal-2",
                            "frame": [1280, 800],
                            "truncated": False,
                            "elements": [
                                {
                                    "n": 1,
                                    "id": "m1|quit_confirm",
                                    "role": "AXButton",
                                    "title": "退出",
                                    "dialog": "确定要退出飞书吗？",
                                    "layer": "dialog",
                                    "x": 680,
                                    "y": 460,
                                    "w": 80,
                                    "h": 36,
                                },
                                {
                                    "n": 2,
                                    "id": "m2|quit_cancel",
                                    "role": "AXButton",
                                    "title": "取消",
                                    "dialog": "确定要退出飞书吗？",
                                    "layer": "dialog",
                                    "x": 560,
                                    "y": 460,
                                    "w": 80,
                                    "h": 36,
                                },
                            ],
                        },
                    )
                else:
                    s.resolve(data["query_id"], {"controls_table": "ui_base-1", "frame": [1280, 800], "elements": []})
                return
            if mtype == "computer.commands":
                for item in data.get("cmds") or []:
                    sent_cmds.append(dict(item))
                    line = str(item.get("line") or "")
                    if line == "press cmd+q":
                        modal_open = True
                        s.resolve(
                            item["cmd_id"],
                            {
                                "ok": True,
                                "observed": {
                                    "via": "hid-events",
                                    "posted": "1",
                                    "quit": "dialog_shown",
                                },
                            },
                        )
                        # Deliberately send unchanged JPEG to prove quit="dialog_shown" alone
                        # advances cleanly without ever reporting effect_unknown!
                        seq = s.ring.seq + 1
                        cur_jpeg = s.ring.newest().jpeg
                        asyncio.get_running_loop().call_soon(
                            s.media, HEADER.pack(1, float(seq), seq) + cur_jpeg
                        )
                    else:
                        s.resolve(
                            item["cmd_id"],
                            {"ok": True, "observed": {"via": "ax-press", "posted": "1"}},
                        )
                        seq = s.ring.seq + 1
                        image = _jpeg(color=(15, 25, 35))
                        asyncio.get_running_loop().call_soon(
                            s.media, HEADER.pack(1, float(seq), seq) + image
                        )

    ws = _QuitDialogWS(holder)
    cfg = Config(stt="none", provider="fake:scripted", decider="local")
    session = Session(cfg, ws)
    holder[0] = session
    session.mode = "drive"
    session.modes.add("drive")
    session.platform = "macos"
    session.owner = True
    session.owner_proof = True
    session.capabilities.add("ax.controls")
    session.state = {"frontmost_app": "飞书", "frontmost_bundle": "com.electron.lark"}

    captured_prompts: list[str] = []

    class _CapturingAdapter(_StubAdapter):
        async def stream_turn(self, **kwargs):
            captured_prompts.append(str(kwargs.get("user_text") or ""))
            async for chunk in super().stream_turn(**kwargs):
                yield chunk

    adapter = _CapturingAdapter(
        [
            "key cmd+q\n",
            "click #1\n",
            "done 已确认退出飞书。\n",
        ]
    )
    agent = QwenDirectLiveAgent(
        session,
        "qwen-direct:qwen3.8-omni-flash-realtime",
        adapter=adapter,
        max_steps=6,
        heartbeat_s=0.15,
    )
    session.live = agent
    await agent.start()
    session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800, color=(200, 200, 200)))

    await agent.run_text_once("退出飞书")

    assert [c["line"] for c in sent_cmds] == ["press cmd+q", "press #1"]
    assert sent_cmds[1]["element"] == {"table": "ui_modal-2", "n": 1}
    assert "quit=dialog_shown" in captured_prompts[1]
    assert '#1 [dialog:确定要退出飞书吗？] button "退出"' in captured_prompts[1]
    say_texts = [(m.get("data") or {}).get("text", "") for m in ws.messages if m.get("type") == "say"]
    assert any("已确认退出飞书" in t for t in say_texts)

    await agent.close()


@pytest.mark.asyncio
async def test_live_step_prefer_hid_never_combines_with_element() -> None:
    """LiveStep.prefer_hid must never leak onto element/ax_only/after_click/open_folder wire items."""
    frame = Frame(seq=1, t=0.1, jpeg=b"x", width=1280, height=800, meta={"display": 0})
    step = LiveStep(frame, "drive", prefer_hid=True)
    assert step.prefer_hid is True
    assert step.via == ""
    assert step.quit_outcome == ""


@pytest.mark.asyncio
async def test_qwen_direct_element_type_progress_click_points_and_confirm_handoff_replay(monkeypatch) -> None:
    from test_qwen_direct_session import _FakeWS, _StubAdapter, _jpeg

    brain_host.as_brain_host(monkeypatch, "macos")
    holder: list[Session | None] = [None]
    sent_cmds: list[dict] = []
    confirm_triggered = False

    controls_payload = {
        "controls_table": "ui_form-9",
        "frame": [1280, 800],
        "truncated": False,
        "elements": [
            {
                "n": 1,
                "id": "f1|input_note",
                "role": "AXTextField",
                "title": "备注",
                "x": 200,
                "y": 100,
                "w": 200,
                "h": 40,
            },
            {
                "n": 2,
                "id": "f2|btn_delete",
                "role": "AXButton",
                "title": "永久删除",
                "x": 600,
                "y": 380,
                "w": 80,
                "h": 40,
            },
        ],
    }

    class _FormWS(_FakeWS):
        async def send(self, raw) -> None:
            nonlocal confirm_triggered
            msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
            self.messages.append(msg)
            s = self._session_holder[0]
            if s is None:
                return
            mtype = msg.get("type")
            data = msg.get("data") or {}
            if mtype == "ax.query" and "controls_frame" in data:
                s.resolve(data["query_id"], dict(controls_payload))
                return
            if mtype == "computer.commands":
                for item in data.get("cmds") or []:
                    sent_cmds.append(dict(item))
                    line = str(item.get("line") or "")
                    if line == "press #2" and not item.get("confirm_token") and not confirm_triggered:
                        confirm_triggered = True
                        s.resolve(
                            item["cmd_id"],
                            {
                                "ok": False,
                                "error": "local_ax_guard_confirm",
                                "observed": {
                                    "via": "none",
                                    "posted": "0",
                                    "confirm_token": "cfm_el_2",
                                    "confirm_summary": "永久删除当前记录",
                                },
                            },
                        )
                        return
                    s.resolve(
                        item["cmd_id"],
                        {"ok": True, "observed": {"via": "ax-press" if line.startswith("press") else "ax-value", "posted": "1"}},
                    )
                    seq = s.ring.seq + 1
                    image = _jpeg(color=(seq * 40 % 255, 120, 200))
                    asyncio.get_running_loop().call_soon(s.media, HEADER.pack(1, float(seq), seq) + image)

    ws = _FormWS(holder)
    cfg = Config(stt="none", provider="fake:scripted", decider="local")
    session = Session(cfg, ws)
    holder[0] = session
    session.mode = "drive"
    session.modes.add("drive")
    session.platform = "macos"
    session.owner = True
    session.owner_proof = True
    session.capabilities.update({"ax.controls", "input.local_confirm"})
    monkeypatch.setattr(Session, "direct_live_client", property(lambda self: True))

    recorded_click_points: list[tuple[int, int]] = []
    from freefall.stardive.progress import TaskProgress

    orig_evaluate_step = TaskProgress.evaluate_step

    def _spy_evaluate_step(self, *args, **kwargs):
        for pt in kwargs.get("click_points") or ():
            recorded_click_points.append(tuple(pt))
        return orig_evaluate_step(self, *args, **kwargs)

    monkeypatch.setattr(TaskProgress, "evaluate_step", _spy_evaluate_step)

    adapter = _StubAdapter(
        [
            'type #1 "测试备注"\n',
            "click #2\n",
            "confirm_allow\n",
            "done 已完成。\n",
        ]
    )
    agent = QwenDirectLiveAgent(
        session,
        "qwen-direct:qwen3.8-omni-flash-realtime",
        adapter=adapter,
        max_steps=6,
        heartbeat_s=0.15,
    )
    session.live = agent
    await agent.start()
    session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800, color=(240, 240, 240)))

    await agent.run_text_once("填写备注并删除")
    # Confirm handoff paused waiting for user approval; send user approval text turn!
    assert agent._pending_confirm is not None
    assert agent._pending_confirm.elements is not None
    assert agent._pending_confirm.elements.table == "ui_form-9"
    await agent.run_text_once("确认")

    assert sent_cmds[0]["line"] == 'type #1 "测试备注"'
    assert sent_cmds[0]["element"] == {"table": "ui_form-9", "n": 1}
    assert sent_cmds[1]["line"] == "press #2"
    assert sent_cmds[1]["element"] == {"table": "ui_form-9", "n": 2}
    assert sent_cmds[1].get("confirm_handoff") is True
    # Confirmed replay MUST preserve both `confirm_token` AND the original `ui_form-9` element binding!
    assert sent_cmds[2]["line"] == "press #2"
    assert sent_cmds[2]["element"] == {"table": "ui_form-9", "n": 2}
    assert sent_cmds[2].get("confirm_token") == "cfm_el_2"
    assert "prefer_hid" not in sent_cmds[2]

    await agent.close()

    # Verify `#2` center coordinate (640/1280=500, 400/800=500) also feeds `progress.record_step(click_points=...)`
    # on a direct non-confirm click:
    sent_cmds.clear()
    recorded_click_points.clear()
    confirm_triggered = True
    adapter2 = _StubAdapter(["click #2\n", "done ok\n"])
    agent2 = QwenDirectLiveAgent(
        session,
        "qwen-direct:qwen3.8-omni-flash-realtime",
        adapter=adapter2,
        max_steps=4,
        heartbeat_s=0.15,
    )
    session.live = agent2
    await agent2.start()
    await agent2.run_text_once("点击按钮")
    assert (500, 500) in recorded_click_points, f"Expected #2 center (500,500) in {recorded_click_points}"
    await agent2.close()
