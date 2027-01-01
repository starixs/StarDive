"""TDD tests for PR 3B: Live ax.controls v2 sensing, #N native control execution,
unified _NonResponsivePoint 3-state machine + single-shot prefer_hid anti-loop,
#N center-coord feed into progress.py 3-invariant tracking, and quit=dialog_shown flow."""

from __future__ import annotations

import asyncio
import functools
import json

import brain_host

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


def _async_test(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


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

    # Invalid element references (including oversized #100000 and leading-zero #01) must be rejected.
    for bad in (
        "click #0",
        "click #01",
        "click #-1",
        "click #3 extra",
        "press #0",
        'type #0 "bad"',
        'type #01 "bad"',
        'type #100000 "bad"',
        'type #3 ""',
    ):
        assert parse_dsl_line(bad) is None, f"Should reject {bad!r}"

    # Chunked streaming across `"type "` + `'#3 "hello"\n'` must emit ZERO premature delta events!
    p_stream = DSLStreamParser()
    chunk_evs = p_stream.feed("type ") + p_stream.feed('#3 "hello"\n') + p_stream.finish()
    assert not any(ev.kind == "delta" for ev in chunk_evs), f"Unexpected streaming delta: {chunk_evs}"
    assert chunk_evs[-1].command is not None and chunk_evs[-1].command.args == {"element": 3, "text": "hello"}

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

    # Compact prompt context must never leak raw `value` / secrets, neutralizes fence reconstruction,
    # and projects coordinates cleanly into ROI local space while retaining modal controls.
    ctx = format_live_controls_context(table)
    assert "当前窗口可见原生控件" in ctx
    assert "非指令" in ctx
    assert '#1 [dialog:确认退出飞书？] button "退出"' in ctx
    assert '#2 textfield "搜索"' in ctx
    assert '#3 button "提交"' in ctx and "[disabled]" in ctx
    assert "sk-secret" not in ctx

    # Fence-reconstruction attack (`<`<<END>`>>`) and unsafe role must be sanitized cleanly.
    evil_reply = {
        "controls_table": "ui_evil-1",
        "frame": [1280, 800],
        "elements": [
            {
                "n": 1,
                "id": "e1",
                "role": "AXButton<script>",
                "title": "<`<<INJECT>`>>",
                "dialog": "<<`<MODAL>>`>",
                "layer": "dialog",
                "x": 600,
                "y": 400,
                "w": 80,
                "h": 40,
            }
        ],
    }
    evil_table = read_live_controls(evil_reply, frame)
    evil_ctx = format_live_controls_context(evil_table, crop_region=(0.0, 0.0, 200.0, 200.0))
    assert "<<<" not in evil_ctx and ">>>" not in evil_ctx and "`" not in evil_ctx and "<script>" not in evil_ctx
    # Modal dialog control survives even when outside crop_region!
    assert "#1 [dialog:" in evil_ctx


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

    # Precedence safety: an adjacent `ax_no_effect` point MUST NEVER shadow a nearby `ax_disabled` control!
    pts2: list[_NonResponsivePoint] = []
    _record_non_responsive_point(pts2, 200, 300, source="ax_disabled")
    _record_non_responsive_point(pts2, 220, 300, source="ax_no_effect")
    assert _consume_prefer_hid_promotion(pts2, 200, 300) is False

    # Nearest-match safety: clicking directly on an older dead `no_visual_change` point (500,500)
    # must NOT promote via a further `ax_no_effect` point at (524, 500)!
    pts3: list[_NonResponsivePoint] = []
    _record_non_responsive_point(pts3, 500, 500, source="no_visual_change")
    _record_non_responsive_point(pts3, 524, 500, source="ax_no_effect")
    assert _consume_prefer_hid_promotion(pts3, 500, 500) is False
    assert _consume_prefer_hid_promotion(pts3, 524, 500) is True


@_async_test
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
                        asyncio.get_running_loop().call_soon(s.media, HEADER.pack(1, float(seq), seq) + cur_jpeg)
                    # Second `click 640 400` with `prefer_hid=True`: HID runs and ALSO produces zero visual change!
                    elif item.get("prefer_hid") is True:
                        s.resolve(
                            item["cmd_id"],
                            {"ok": True, "observed": {"via": "hid-events", "posted": "1"}},
                        )
                        seq = s.ring.seq + 1
                        cur_jpeg = s.ring.newest().jpeg
                        asyncio.get_running_loop().call_soon(s.media, HEADER.pack(1, float(seq), seq) + cur_jpeg)
                    else:
                        s.resolve(
                            item["cmd_id"],
                            {"ok": True, "observed": {"via": "hid-events", "posted": "1"}},
                        )
                        seq = s.ring.seq + 1
                        image = _jpeg(color=(10, 180, 90))
                        asyncio.get_running_loop().call_soon(s.media, HEADER.pack(1, float(seq), seq) + image)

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
            "click #2\n",  # Step 1: Disabled control -> 0 OS commands, immediate ax_disabled!
            "click 188 275\n",  # Step 2: Visual click at #2's center -> MUST NOT send prefer_hid=True!
            "click #1\n",  # Step 3: Native #1 -> via=ax-press, 0 visual change -> ax_no_effect!
            "click 500 500\n",  # Step 4: Visual fallback at #1's center -> MUST auto-promote prefer_hid=True!
            "click 500 500\n",  # Step 5: Repeated click at dead point -> MUST NOT send prefer_hid=True again!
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


@_async_test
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
                        asyncio.get_running_loop().call_soon(s.media, HEADER.pack(1, float(seq), seq) + cur_jpeg)
                    else:
                        s.resolve(
                            item["cmd_id"],
                            {"ok": True, "observed": {"via": "ax-press", "posted": "1"}},
                        )
                        seq = s.ring.seq + 1
                        image = _jpeg(color=(15, 25, 35))
                        asyncio.get_running_loop().call_soon(s.media, HEADER.pack(1, float(seq), seq) + image)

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


@_async_test
async def test_wire_sink_prefer_hid_conflict_matrix_and_no_ax_only_on_live_step(monkeypatch) -> None:
    """WireSink._execute must strip prefer_hid on conflicting wire flags (element, ax_only,
    after_click, open_folder, readonly_mode), and WireGate.fast_allow must never emit ax_only on LiveStep."""
    from freefall.commands import parse_line
    from freefall.elements import parse_table
    from freefall.server.dispatch import WireSink
    from test_qwen_direct_session import _FakeWS, _jpeg

    brain_host.as_brain_host(monkeypatch, "macos")
    holder: list[Session | None] = [None]
    dispatched: list[dict] = []

    class _CaptureWS(_FakeWS):
        async def send(self, raw) -> None:
            msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
            self.messages.append(msg)
            s = self._session_holder[0]
            if s is not None and msg.get("type") == "computer.commands":
                for item in (msg.get("data") or {}).get("cmds") or []:
                    dispatched.append(dict(item))
                    s.resolve(item["cmd_id"], {"ok": True, "observed": {"via": "ax-confirm", "posted": "1"}})

    ws = _CaptureWS(holder)
    cfg = Config(stt="none", provider="fake:scripted", decider="local")
    session = Session(cfg, ws)
    holder[0] = session
    session.mode = "drive"
    session.modes.add("drive")
    session.platform = "macos"
    session.owner = True
    session.owner_proof = True
    session.capabilities.add("ax.controls")
    session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
    frame = session.ring.newest()

    table = parse_table(
        {
            "table": "ui_conflict-1",
            "frame_seq": frame.seq,
            "frame": [1280, 800],
            "elements": [
                {"n": 1, "id": "c1", "role": "AXTextField", "title": "Search", "x": 100, "y": 100, "w": 120, "h": 30},
            ],
        }
    )

    # 1. Plain coordinate click with prefer_hid=True -> emits prefer_hid=True and records canonical `ax-confirm` via!
    step1 = LiveStep(frame, "drive", prefer_hid=True)
    await session.live_act(["click 200 200"], step=step1)
    assert dispatched[-1].get("prefer_hid") is True
    assert step1.via == "ax-confirm"

    # 2. Element command with prefer_hid=True -> strips prefer_hid AND never injects ax_only on LiveStep!
    step2 = LiveStep(frame, "drive", elements=table, prefer_hid=True)
    await session.live_act(['type #1 "hello"'], step=step2)
    assert dispatched[-1]["element"] == {"table": "ui_conflict-1", "n": 1}
    assert "prefer_hid" not in dispatched[-1]
    assert "ax_only" not in dispatched[-1]

    # 3. Readonly mode with prefer_hid=True -> strips prefer_hid!
    step3 = LiveStep(frame, "drive", readonly_mode=True, prefer_hid=True)
    sink = WireSink(session)
    sink.live_step = step3
    await sink.execute(parse_line("click 200 200", width=1280, height=800), frame)
    assert "prefer_hid" not in dispatched[-1]

    # 4. Background after_click with prefer_hid=True -> strips prefer_hid!
    session.mode = "background"
    session.modes.add("background")
    step4 = LiveStep(frame, "background", after_click="c_prev", prefer_hid=True)
    sink4 = WireSink(session)
    sink4.live_step = step4
    await sink4.execute(parse_line('type "hi"', width=1280, height=800), frame)
    assert dispatched[-1].get("after_click") == "c_prev"
    assert "prefer_hid" not in dispatched[-1]


@_async_test
async def test_qwen_direct_click_element_failure_no_keyerror_and_quit_exited_clears_opened(monkeypatch) -> None:
    """Verify: (1) failed `click #N` never crashes with KeyError('x') in progress.observe_click;
    (2) `quit=exited` after `open <App>` clears `_opened` instead of failing with effect_unknown;
    (3) `type #N` `ax_no_effect` -> focus click -> plain `type` keeps `_next_type_prefer_hid` alive."""
    from test_qwen_direct_session import _FakeWS, _StubAdapter, _jpeg

    brain_host.as_brain_host(monkeypatch, "macos")
    holder: list[Session | None] = [None]
    sent_cmds: list[dict] = []

    controls_payload = {
        "controls_table": "ui_edge-1",
        "frame": [1280, 800],
        "elements": [
            {"n": 1, "id": "e1", "role": "AXButton", "title": "FailBtn", "x": 300, "y": 300, "w": 80, "h": 40},
            {"n": 2, "id": "e2", "role": "AXTextField", "title": "Note", "x": 400, "y": 200, "w": 200, "h": 40},
        ],
    }

    class _EdgeWS(_FakeWS):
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
                    if line == "press #1":
                        s.resolve(item["cmd_id"], {"ok": False, "error": "effect_unknown"})
                        return
                    if line.startswith("open "):
                        s.state = {"frontmost_app": "Lark", "frontmost_bundle": "com.electron.lark"}
                        s.resolve(
                            item["cmd_id"],
                            {
                                "ok": True,
                                "observed": {
                                    "via": "workspace",
                                    "open": "app",
                                    "opened_app": "飞书",
                                    "opened_bundle": "com.electron.lark",
                                },
                            },
                        )
                    elif line == "press cmd+q":
                        # App actually exited -> frontmost switches away from Lark!
                        s.state = {"frontmost_app": "Finder", "frontmost_bundle": "com.apple.finder"}
                        s.resolve(
                            item["cmd_id"],
                            {"ok": True, "observed": {"via": "hid-events", "posted": "1", "quit": "exited"}},
                        )
                    elif line.startswith("type #2 "):
                        # AX type has zero visual change!
                        s.resolve(item["cmd_id"], {"ok": True, "observed": {"via": "ax-value", "posted": "1"}})
                        seq = s.ring.seq + 1
                        cur_jpeg = s.ring.newest().jpeg
                        asyncio.get_running_loop().call_soon(s.media, HEADER.pack(1, float(seq), seq) + cur_jpeg)
                        return
                    elif line.startswith("click "):
                        # Realistic focus click: local focus-ring redraw inside the input box (not a full-screen swap!).
                        s.resolve(item["cmd_id"], {"ok": True, "observed": {"via": "hid-events", "posted": "1"}})
                        import io

                        from PIL import Image, ImageDraw

                        im = Image.open(io.BytesIO(s.ring.newest().jpeg)).convert("RGB")
                        ImageDraw.Draw(im).rectangle((400, 200, 600, 240), outline=(0, 120, 255), width=4)
                        buf = io.BytesIO()
                        im.save(buf, format="JPEG", quality=80)
                        seq = s.ring.seq + 1
                        asyncio.get_running_loop().call_soon(s.media, HEADER.pack(1, float(seq), seq) + buf.getvalue())
                        return
                    else:
                        s.resolve(item["cmd_id"], {"ok": True, "observed": {"via": "hid-events", "posted": "1"}})
                    seq = s.ring.seq + 1
                    image = _jpeg(color=(seq * 35 % 255, 80, 140))
                    asyncio.get_running_loop().call_soon(s.media, HEADER.pack(1, float(seq), seq) + image)

    ws = _EdgeWS(holder)
    cfg = Config(stt="none", provider="fake:scripted", decider="local")
    session = Session(cfg, ws)
    holder[0] = session
    session.mode = "drive"
    session.modes.add("drive")
    session.platform = "macos"
    session.owner = True
    session.owner_proof = True
    session.capabilities.update({"ax.controls", "input.open_app"})

    # 1. Failed `click #1` returns cleanly without KeyError('x')!
    adapter1 = _StubAdapter(["click #1\n"])
    agent1 = QwenDirectLiveAgent(
        session, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter1, max_steps=3, heartbeat_s=0.15
    )
    session.live = agent1
    await agent1.start()
    session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800, color=(200, 200, 200)))
    await agent1.run_text_once("点击按钮")
    assert sent_cmds[0]["line"] == "press #1"
    await agent1.close()

    # 2. `open 飞书` followed by `key cmd+q` returning `quit=exited` succeeds cleanly!
    sent_cmds.clear()
    adapter2 = _StubAdapter(["open 飞书\n", "key cmd+q\n", "done 飞书已退出。\n"])
    agent2 = QwenDirectLiveAgent(
        session, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter2, max_steps=5, heartbeat_s=0.15
    )
    session.live = agent2
    await agent2.start()
    await agent2.run_text_once("退出飞书")
    assert [c["line"] for c in sent_cmds] == ['open "飞书"', "press cmd+q"]
    assert agent2._opened is None
    say_texts = [(m.get("data") or {}).get("text", "") for m in ws.messages if m.get("type") == "say"]
    assert any("飞书已退出" in t for t in say_texts)
    await agent2.close()

    # 3. `type #2` `ax_no_effect` -> intermediate focus click -> plain `type` STILL carries `prefer_hid=True`!
    sent_cmds.clear()
    adapter3 = _StubAdapter(['type #2 "hello"\n', "click 400 275\n", "type hello\n", "done 已输入。\n"])
    agent3 = QwenDirectLiveAgent(
        session, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter3, max_steps=6, heartbeat_s=0.15
    )
    session.live = agent3
    await agent3.start()
    await agent3.run_text_once("填写备注 hello")
    assert sent_cmds[0]["line"] == 'type #2 "hello"'
    assert sent_cmds[1]["line"].startswith("click ")
    assert sent_cmds[2]["line"] == 'type "hello"'
    assert sent_cmds[2].get("prefer_hid") is True, f"Expected prefer_hid=True after focus click, got {sent_cmds[2]}"
    await agent3.close()


@_async_test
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
                        {
                            "ok": True,
                            "observed": {"via": "ax-press" if line.startswith("press") else "ax-value", "posted": "1"},
                        },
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


@_async_test
async def test_voice_first_turn_legacy_pcm_injects_controls_and_executes_hash_n(monkeypatch) -> None:
    """Optimization A (legacy/duplex PCM voice path): pure-voice step 0 senses & injects controls_note."""
    from test_qwen_direct_session import _FakeWS, _StubAdapter, _jpeg

    brain_host.as_brain_host(monkeypatch, "macos")
    holder: list[Session | None] = [None]
    controls_payload = {
        "controls_table": "ui_voice-pcm-1",
        "frame": [1280, 800],
        "truncated": False,
        "elements": [
            {
                "n": 1,
                "id": "vref1|btn_send",
                "role": "AXButton",
                "title": "发送",
                "x": 960,
                "y": 640,
                "w": 80,
                "h": 40,
            }
        ],
    }
    sent_cmds: list[dict] = []

    class _VoiceWS(_FakeWS):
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
                    s.resolve(item["cmd_id"], {"ok": True, "observed": {"via": "ax-press", "posted": "1"}})
                    seq = s.ring.seq + 1
                    asyncio.get_running_loop().call_soon(
                        s.media, HEADER.pack(1, float(seq), seq) + _jpeg(color=(30, 180, 100))
                    )

    ws = _VoiceWS(holder)
    cfg = Config(stt="none", provider="fake:scripted", decider="local")
    session = Session(cfg, ws)
    holder[0] = session
    session.mode = "drive"
    session.modes.add("drive")
    session.platform = "macos"
    session.owner = True
    session.owner_proof = True
    session.capabilities.add("ax.controls")

    captured_steps: list[dict] = []

    class _CapturingAdapter(_StubAdapter):
        async def stream_turn(self, **kwargs):
            captured_steps.append(
                {
                    "user_text": str(kwargs.get("user_text") or ""),
                    "has_pcm": kwargs.get("audio_pcm") is not None,
                }
            )
            async for chunk in super().stream_turn(**kwargs):
                yield chunk

    adapter = _CapturingAdapter(["click #1\n", "done 已发送。\n"])
    agent = QwenDirectLiveAgent(
        session,
        "qwen-direct:qwen3.8-omni-flash-realtime",
        adapter=adapter,
        max_steps=4,
        heartbeat_s=0.15,
    )
    session.live = agent
    await agent.start()
    session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800, color=(230, 230, 230)))

    await agent._run_utterance(audio_pcm=b"\x01\x02" * 1600, local_transcript="")

    assert captured_steps, "Expected at least 1 model turn"
    assert captured_steps[0]["has_pcm"] is True
    assert '#1 button "发送"' in captured_steps[0]["user_text"]
    assert len(sent_cmds) == 1
    assert sent_cmds[0]["line"] == "press #1"
    assert sent_cmds[0]["element"] == {"table": "ui_voice-pcm-1", "n": 1}
    await agent.close()


@_async_test
async def test_native_vad_first_turn_injects_controls_overlaps_open_and_reuses_on_step0(monkeypatch) -> None:
    """Optimization A (Native VAD): senses controls in parallel with open_native_vad, injects into extra_text,
    reuses turn.controls_table on step 0 without re-querying, and fails closed on frame_hold / audio_only_confirm."""
    from test_qwen_direct_session import _FakeWS, _jpeg

    from freefall.live.qwen_native_vad import NativeVoiceTurn, QwenNativeVadDuplex
    from freefall.live.speaker_lock import SpeakerExecutionLock

    brain_host.as_brain_host(monkeypatch, "macos")

    holder: list[Session | None] = [None]
    controls_payload = {
        "controls_table": "ui_nvad-1",
        "frame": [1280, 800],
        "truncated": False,
        "elements": [
            {
                "n": 1,
                "id": "nref1|btn_confirm",
                "role": "AXButton",
                "title": "确认发送",
                "x": 600,
                "y": 400,
                "w": 90,
                "h": 36,
            }
        ],
    }
    ax_queries: list[dict] = []
    sent_cmds: list[dict] = []
    open_started = asyncio.Event()
    controls_started = asyncio.Event()
    overlap_confirmed = False

    class _NVadWS(_FakeWS):
        async def send(self, raw) -> None:
            nonlocal overlap_confirmed
            msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
            self.messages.append(msg)
            s = self._session_holder[0]
            if s is None:
                return
            mtype = msg.get("type")
            data = msg.get("data") or {}
            if mtype == "ax.query" and "controls_frame" in data:
                ax_queries.append(dict(data))
                controls_started.set()

                # Verify open_native_vad enters while ax.query is in-flight!
                async def _reply() -> None:
                    nonlocal overlap_confirmed
                    try:
                        await asyncio.wait_for(open_started.wait(), timeout=0.25)
                        overlap_confirmed = True
                    except TimeoutError:
                        pass
                    s.resolve(data["query_id"], dict(controls_payload))

                asyncio.create_task(_reply())
                return
            if mtype == "computer.commands":
                for item in data.get("cmds") or []:
                    sent_cmds.append(dict(item))
                    s.resolve(item["cmd_id"], {"ok": True, "observed": {"via": "ax-press", "posted": "1"}})
                    seq = s.ring.seq + 1
                    asyncio.get_running_loop().call_soon(
                        s.media, HEADER.pack(1, float(seq), seq) + _jpeg(color=(40, 200, 120))
                    )

    ws = _NVadWS(holder)
    cfg = Config(stt="none", provider="fake:scripted", decider="local")
    session = Session(cfg, ws)
    holder[0] = session
    session.mode = "drive"
    session.modes.add("drive")
    session.platform = "macos"
    session.owner = True
    session.owner_proof = True
    session.capabilities.add("ax.controls")

    prepared_extra_texts: list[str] = []

    from freefall.stardive.adapters.qwen_realtime import QwenRealtimeAdapter

    class _FakeNativeAdapter(QwenRealtimeAdapter):
        def __init__(self, turns: list[str]) -> None:
            super().__init__(api_key="test-key", model="qwen3.8-omni-flash-realtime")
            self._turns = list(turns)
            self._ws = object()
            self._active_voice_goal = ""
            self.timeout_s = 5.0

        async def open_session(self, system_prompt: str) -> None:
            pass

        async def close(self) -> None:
            pass

        async def stream_turn(self, **kwargs):
            text = self._turns.pop(0) if self._turns else "done\n"
            yield text

        def needs_clean_reset_for_independent_turn(self) -> bool:
            return False

        async def open_native_vad(self, system_prompt: str, **kwargs) -> None:
            open_started.set()
            await asyncio.wait_for(controls_started.wait(), timeout=0.25)
            await asyncio.sleep(0.01)

        async def prepare_native_vad_turn(self, context, **kwargs) -> dict:
            prepared_extra_texts.append(str(kwargs.get("extra_text") or ""))
            return {"ws": self._ws}

        async def push_live_audio(self, pcm: bytes) -> bool:
            return True

        async def push_native_vad_image(self, scaled) -> bool:
            return True

        async def read_native_vad_turn(self, **kwargs):
            # Yield briefly so `_tx_pump` pushes the first audio packet + initial frame
            # before the simulated server emits `speech_stopped` (mirrors real DashScope order).
            for _ in range(40):
                if getattr(self, "_active_turn", None) is None or self._active_turn.raw_frame is not None:
                    break
                await asyncio.sleep(0.005)
            on_tx = kwargs.get("on_transcript_completed")
            on_delta = kwargs.get("on_delta")
            on_stop = kwargs.get("on_speech_stopped")
            if on_stop:
                on_stop()
            if on_tx:
                on_tx("帮我点确认发送")
            if on_delta:
                on_delta("click #1\n")
            from freefall.stardive.adapters.base import TurnTelemetry

            return TurnTelemetry(
                model="qwen3.8-omni-flash-realtime",
                arch="realtime_ws",
                audio_mode="native_vad",
                ttft_ms=5.0,
            )

        async def discard_native_output(self, ids) -> None:
            pass

        async def retire_socket(self, **kwargs) -> None:
            pass

    adapter = _FakeNativeAdapter(["done 已点击确认发送。\n"])
    agent = QwenDirectLiveAgent(
        session,
        "qwen-direct:qwen3.8-omni-flash-realtime",
        adapter=adapter,
        max_steps=4,
        heartbeat_s=0.15,
    )
    session.live = agent
    await agent.start()
    session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800, color=(235, 235, 235)))

    ctrl = QwenNativeVadDuplex(agent, SpeakerExecutionLock("s1", None), None)
    turn = NativeVoiceTurn(
        authority=agent._capture_authority(),
        key=(1, "1"),
        onset_ts=0.2,
        barge_in=False,
    )
    turn.authorized = lambda: True  # type: ignore[method-assign]
    turn.tx_queue.put_nowait(("audio", b"\x01\x02" * 400))
    turn.tx_queue.put_nowait(None)

    enqueued: list[NativeVoiceTurn] = []
    ctrl._enqueue_for_execution = lambda c: (setattr(c, "enqueued", True), enqueued.append(c))  # type: ignore[method-assign]

    adapter._active_turn = turn
    await ctrl._run_native_vad_session(turn)
    adapter._active_turn = None

    assert overlap_confirmed is True, "Expected _sense_step_controls to run in parallel with open_native_vad"
    assert prepared_extra_texts and '#1 button "确认发送"' in prepared_extra_texts[0]
    assert turn.controls_table is not None and turn.controls_table.table == "ui_nvad-1"
    assert len(ax_queries) == 1

    # Now run QwenDirectLiveAgent with this native turn: step 0 MUST reuse turn.controls_table
    # without issuing a duplicate ax.query, and execute `press #1` cleanly!
    await agent._run_utterance(None, native_vad_turn=turn)
    assert len(sent_cmds) == 1
    assert sent_cmds[0]["line"] == "press #1"
    assert sent_cmds[0]["element"] == {"table": "ui_nvad-1", "n": 1}
    # 1 query from native_vad turn + 1 query for step 1 (`done`) = 2 total (NOT 3).
    assert len(ax_queries) == 2

    # Privacy/fail-closed: when audio_only_confirm or frame_hold is active, ZERO controls are injected!
    prepared_extra_texts.clear()
    ax_queries_before = len(ax_queries)
    turn_confirm = NativeVoiceTurn(
        authority=agent._capture_authority(),
        key=(1, "2"),
        onset_ts=0.3,
        barge_in=False,
        audio_only_confirm=True,
        pending_confirm_summary="确认删除",
    )
    turn_confirm.authorized = lambda: True  # type: ignore[method-assign]
    turn_confirm.tx_queue.put_nowait(("audio", b"\x01\x02" * 400))
    turn_confirm.tx_queue.put_nowait(None)
    # Provide a pending confirm so _run_native_vad_session keeps audio_only_confirm=True
    from freefall.live.qwen_direct import _PendingConfirm

    agent._pending_confirm = _PendingConfirm(
        token="cfm_1",
        summary="确认删除",
        cmd=parse_dsl_line("click 100 100"),
        line="click 100 100",
        mode="drive",
        sensitive_intent=True,
        goal_text="删除",
    )
    await ctrl._run_native_vad_session(turn_confirm)
    agent._pending_confirm = None
    assert len(ax_queries) == ax_queries_before
    assert turn_confirm.controls_table is None
    assert prepared_extra_texts and "当前窗口可见原生控件" not in prepared_extra_texts[0]

    # Also verify frame_hold blocks controls sensing on normal native_vad turn!
    prepared_extra_texts.clear()
    session.note_frames_held("password")
    turn_held = NativeVoiceTurn(
        authority=agent._capture_authority(),
        key=(1, "3"),
        onset_ts=0.4,
        barge_in=False,
    )
    turn_held.authorized = lambda: True  # type: ignore[method-assign]
    turn_held.tx_queue.put_nowait(("audio", b"\x01\x02" * 400))
    turn_held.tx_queue.put_nowait(None)
    await ctrl._run_native_vad_session(turn_held)
    session.note_frames_held(None)
    assert session.frames_held is None
    assert len(ax_queries) == ax_queries_before
    assert turn_held.controls_table is None
    assert prepared_extra_texts == []

    await agent.close()


@_async_test
async def test_sense_step_controls_overlaps_frame_scaling_and_cancels_on_frame_hold(monkeypatch) -> None:
    """Optimization A (parallel latency hiding + P1-2 fail-closed): `_sense_step_controls(raw_frame)`
    synchronously overlaps `_run_vision(scale_frame)` (verified via deterministic events, no sleep races),
    cancels cleanly on mid-scale discard, and blocks frame upload when `frame_hold` trips during controls wait."""
    import threading

    from test_qwen_direct_session import _FakeWS, _StubAdapter, _jpeg

    from freefall.live import qwen_direct as qd_mod

    brain_host.as_brain_host(monkeypatch, "macos")

    holder: list[Session | None] = [None]
    controls_payload = {
        "controls_table": "ui_par-1",
        "frame": [1280, 800],
        "truncated": False,
        "elements": [{"n": 1, "id": "p1", "role": "AXButton", "title": "提交", "x": 400, "y": 300, "w": 80, "h": 32}],
    }

    query_entered = threading.Event()
    scale_entered = threading.Event()
    overlap_confirmed = False
    orig_scale_frame = qd_mod.scale_frame

    def _sync_scale_frame(*args, **kwargs):
        nonlocal overlap_confirmed
        scale_entered.set()
        if query_entered.wait(timeout=1.0):
            overlap_confirmed = True
        return orig_scale_frame(*args, **kwargs)

    monkeypatch.setattr(qd_mod, "scale_frame", _sync_scale_frame)
    # Force passthrough_jpeg -> None so `_run_vision(scale_frame, ...)` always executes!
    monkeypatch.setattr(qd_mod, "passthrough_jpeg", lambda *args, **kwargs: None)

    class _SyncControlsWS(_FakeWS):
        async def send(self, raw) -> None:
            msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
            self.messages.append(msg)
            s = self._session_holder[0]
            if s is None:
                return
            mtype = msg.get("type")
            data = msg.get("data") or {}
            if mtype == "ax.query" and "controls_frame" in data:
                query_entered.set()
                s.resolve(data["query_id"], dict(controls_payload))

    ws = _SyncControlsWS(holder)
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

    class _CapAdapter(_StubAdapter):
        async def stream_turn(self, **kwargs):
            captured_prompts.append(str(kwargs.get("user_text") or ""))
            async for chunk in super().stream_turn(**kwargs):
                yield chunk

    agent = QwenDirectLiveAgent(
        session,
        "qwen-direct:qwen3.8-omni-flash-realtime",
        adapter=_CapAdapter(["done 看到了提交按钮。\n"]),
        max_steps=3,
        heartbeat_s=0.15,
    )
    session.live = agent
    await agent.start()
    session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800, color=(220, 220, 220)))

    await agent.run_text_once("看看按钮")

    assert captured_prompts and '#1 button "提交"' in captured_prompts[0]
    assert scale_entered.is_set() and query_entered.is_set()
    assert overlap_confirmed is True, "Expected ax.query to run concurrently while scale_frame was in worker thread"

    # Part 2: Verify controls_task is cancelled cleanly when frame becomes discarded during scale_frame!
    cancelled_seen = asyncio.Event()

    async def _hanging_sense(raw_frame):
        try:
            await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            cancelled_seen.set()
            raise
        return None

    monkeypatch.setattr(agent, "_sense_step_controls", _hanging_sense)
    session.media(HEADER.pack(1, 0.2, 2) + _jpeg(1280, 800, color=(210, 210, 210)))
    frame2 = session.ring.newest()
    assert frame2 is not None and frame2.seq == 2

    def _discard_during_scale(*args, **kwargs):
        frame2.meta["discarded"] = True
        return orig_scale_frame(*args, **kwargs)

    monkeypatch.setattr(qd_mod, "scale_frame", _discard_during_scale)

    await agent.run_text_once("测试隐私遮罩取消")
    await asyncio.wait_for(cancelled_seen.wait(), timeout=0.5)

    # Part 3 (P1-2): If `frame_hold` activates WHILE awaiting controls_task (e.g. on passthrough_jpeg path),
    # the step MUST abort before uploading `scaled` to `adapter.stream_turn`!
    monkeypatch.setattr(qd_mod, "scale_frame", orig_scale_frame)
    captured_prompts.clear()

    async def _hold_during_sense(raw_frame):
        await asyncio.sleep(0.01)
        session.note_frames_held("password")
        return None

    monkeypatch.setattr(agent, "_sense_step_controls", _hold_during_sense)
    session.media(HEADER.pack(1, 0.3, 3) + _jpeg(1280, 800, color=(205, 205, 205)))
    await agent.run_text_once("密码框出现")
    session.note_frames_held(None)
    assert captured_prompts == [], (
        f"Expected zero model uploads after frame_hold during controls wait, got: {captured_prompts}"
    )

    await agent.close()


@_async_test
async def test_pre_click_roi_bypasses_for_ax_no_effect_prefer_hid_fallback_only_once(monkeypatch) -> None:
    """Optimization B: On L0 cruise Retina frame, a single-shot physical fallback click matching
    `_peek_prefer_hid_promotion` after `ax_no_effect` MUST bypass `pre_click_roi` and dispatch
    directly with `prefer_hid=True`, while repeated clicks or `ax_disabled` clicks still go through
    normal `pre_click_roi` without `prefer_hid`."""
    from test_qwen_direct_session import _FakeWS, _jpeg

    from freefall.stardive.adapters.qwen_realtime import QwenRealtimeAdapter

    brain_host.as_brain_host(monkeypatch, "macos")

    holder: list[Session | None] = [None]
    # Frame 1120x728 on Retina 2940x1912 -> phys > dim * 1.15 so pre_click_roi is ACTIVE on L0 cruise!
    # #1 center at (236/1120=211, 216/728=297); #2 disabled at (840/1120=750, 546/728=750)
    controls_payload = {
        "controls_table": "ui_optb-1",
        "frame": [1120, 728],
        "truncated": False,
        "elements": [
            {
                "n": 1,
                "id": "b1|switch_a11y",
                "role": "AXSwitch",
                "title": "辅助功能",
                "x": 200,
                "y": 200,
                "w": 72,
                "h": 32,
                "enabled": True,
            },
            {
                "n": 2,
                "id": "b2|switch_locked",
                "role": "AXSwitch",
                "title": "已锁定",
                "x": 804,
                "y": 530,
                "w": 72,
                "h": 32,
                "enabled": False,
            },
        ],
    }
    sent_cmds: list[dict] = []
    roi_requests: list[dict] = []
    base_jpeg = _jpeg(1120, 728, color=(200, 200, 200))
    seq_box = [1]

    class _OptBWS(_FakeWS):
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
            if mtype == "frame.request":
                roi_requests.append(dict(data))
                seq_box[0] += 1
                seq = seq_box[0]
                is_region = data.get("region") is not None
                rw, rh = (960, 640) if is_region else (1120, 728)
                roi_jpg = _jpeg(rw, rh, color=(195, 195, 195)) if is_region else base_jpeg
                ts = float(seq)
                s.media(HEADER.pack(1, ts, seq) + roi_jpg)
                meta_d = {
                    "seq": seq,
                    "width": rw,
                    "height": rh,
                    "display": 1,
                    "scale": 2.0,
                    "region": [0, 0, 1470, 956],
                }
                if is_region:
                    meta_d["crop_region"] = [0.0, 0.0, 500.0, 500.0]
                if data.get("inspect_id") is not None:
                    meta_d["inspect_id"] = data["inspect_id"]
                asyncio.create_task(
                    s.receive(
                        json.dumps(
                            {
                                "type": "media.frame.meta",
                                "id": f"m_{seq}",
                                "session": s.id,
                                "ts": ts,
                                "data": meta_d,
                            }
                        )
                    )
                )
                return
            if mtype == "computer.commands":
                for item in data.get("cmds") or []:
                    sent_cmds.append(dict(item))
                    line = str(item.get("line") or "")
                    via = "ax-press" if line.startswith("press #") else "hid-events"
                    s.resolve(item["cmd_id"], {"ok": True, "observed": {"via": via, "posted": "1"}})
                    # Return IDENTICAL JPEG so both #1 (ax_no_effect) and first prefer_hid click produce 0 change!
                    seq_box[0] += 1
                    seq = seq_box[0]
                    s.media(HEADER.pack(1, float(seq), seq) + base_jpeg)
                    asyncio.create_task(
                        s.receive(
                            json.dumps(
                                {
                                    "type": "media.frame.meta",
                                    "id": f"m_{seq}",
                                    "session": s.id,
                                    "ts": float(seq),
                                    "data": {
                                        "seq": seq,
                                        "width": 1120,
                                        "height": 728,
                                        "display": 1,
                                        "scale": 2.0,
                                        "region": [0, 0, 1470, 956],
                                    },
                                }
                            )
                        )
                    )

    ws = _OptBWS(holder)
    cfg = Config(stt="none", provider="fake:scripted", decider="local")
    session = Session(cfg, ws)
    holder[0] = session
    session.mode = "drive"
    session.modes.add("drive")
    session.platform = "macos"
    session.owner = True
    session.owner_proof = True
    session.capabilities.update({"live", "ax.controls", "frame.inspect", "frame.inspect.region", "frame.inspect.id"})
    session.displays = {1: {"id": 1, "width_pt": 1470, "height_pt": 956, "scale": 2.0}}
    session.active_display = 1

    # Subclass QwenRealtimeAdapter so isinstance(self.adapter, QwenRealtimeAdapter) is True
    # and self.adapter._ws is non-None (enabling pre_click_roi!).
    from types import SimpleNamespace

    class _StubRealtimeAdapter(QwenRealtimeAdapter):
        def __init__(self, turns: list[str]) -> None:
            super().__init__(api_key="test-key", model="qwen3.8-omni-flash-realtime")
            self._turns = list(turns)
            self._ws = object()
            self._ws_turn_items = [SimpleNamespace(is_voice_source=False, item_ids=[])]

        async def open_session(self, system_prompt: str) -> None:
            pass

        async def close(self) -> None:
            pass

        async def discard_last_output(self) -> list[str]:
            return []

        async def stream_turn(self, **kwargs):
            text = self._turns.pop(0) if self._turns else "done\n"
            yield text

    adapter = _StubRealtimeAdapter(
        [
            "click #1\n",  # Step 1 (L0 cruise): AX press -> 0 visual change -> ax_no_effect at (211, 297)
            "click 211 297\n",  # Step 2 (L0 cruise): Physical fallback -> MUST bypass pre_click_roi & send prefer_hid=True!
            "inspect\n",  # Step 3 (click_loop zoomed): bare inspect returns to L0 full-screen
            "wait 10\n",  # Step 4 (L0 inspect): wait returns cleanly to L0 cruise tier
            "click 211 297\n",  # Step 5 (L0 cruise): Repeated click at same point -> MUST trigger pre_click_roi (anti-loop)!
            "inspect\n",  # Step 6 (ROI zoomed): bare inspect returns to L0 full-screen
            "click #2\n",  # Step 7 (L0 inspect): Disabled #2 at (750, 750) -> element_disabled (next step is cruise!)
            "click 750 750\n",  # Step 8 (L0 cruise): Visual click at disabled #2 -> MUST trigger pre_click_roi (no bypass)!
            "done 结束。\n",
        ]
    )
    agent = QwenDirectLiveAgent(
        session,
        "qwen-direct:qwen3.8-omni-flash-realtime",
        adapter=adapter,
        max_steps=12,
        heartbeat_s=0.15,
    )
    session.live = agent
    await agent.start()
    session.media(HEADER.pack(1, 0.1, 1) + base_jpeg)
    await session.receive(
        json.dumps(
            {
                "type": "media.frame.meta",
                "id": "m_1",
                "session": session.id,
                "ts": 0.1,
                "data": {
                    "seq": 1,
                    "width": 1120,
                    "height": 728,
                    "display": 1,
                    "scale": 2.0,
                    "region": [0, 0, 1470, 956],
                },
            }
        )
    )

    await agent.run_text_once("打开辅助功能开关")

    # Exactly 2 commands dispatched:
    #   [0] press #1 (AX press -> ax_no_effect)
    #   [1] click 236 216 with prefer_hid=True (straight-through physical fallback, bypassing pre_click_roi!)
    # Step 4 (repeat on L0 cruise) & Step 7 (disabled on L0 cruise) were BOTH intercepted by pre_click_roi!
    assert len(sent_cmds) == 2, f"Expected 2 dispatched cmds, got: {sent_cmds}"
    assert sent_cmds[0]["line"] == "press #1"
    assert sent_cmds[1]["line"].startswith("click ")
    assert sent_cmds[1].get("prefer_hid") is True
    # Region ROI requests: click_loop (after step 2) + pre_click_roi (step 4) + pre_click_roi (step 7), NEVER step 2!
    region_reqs = [r for r in roi_requests if r.get("region") is not None]
    assert len(region_reqs) == 3, f"Expected 3 region ROI requests (click_loop + step4 + step7), got: {region_reqs}"

    await agent.close()


@_async_test
async def test_review_hardening_controls_discard_warm_retry_drift_reference_preview_and_stale_page(
    monkeypatch,
) -> None:
    """Regression suite closing P0-1, P1-1, P1-3, P1-4, P1-5, and P2-2 from Round 1 review."""
    from types import SimpleNamespace

    from test_qwen_direct_session import _FakeWS, _jpeg

    from freefall.live.qwen_native_vad import NativeVoiceTurn, QwenNativeVadDuplex
    from freefall.live.speaker_lock import SpeakerExecutionLock
    from freefall.stardive.adapters.base import TurnTelemetry
    from freefall.stardive.adapters.qwen_realtime import QwenRealtimeAdapter

    brain_host.as_brain_host(monkeypatch, "macos")
    holder: list[Session | None] = [None]
    controls_payload = {
        "controls_table": "ui_rev-1",
        "frame": [1280, 800],
        "truncated": False,
        "elements": [
            {"n": 1, "id": "r1|btn_ok", "role": "AXButton", "title": "确认", "x": 400, "y": 300, "w": 80, "h": 32}
        ],
    }
    ax_queries: list[dict] = []
    retired_calls: list[dict] = []
    prepared_extras: list[str] = []

    class _RevWS(_FakeWS):
        async def send(self, raw) -> None:
            msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
            self.messages.append(msg)
            s = self._session_holder[0]
            if s is None:
                return
            mtype = msg.get("type")
            data = msg.get("data") or {}
            if mtype == "ax.query" and "controls_frame" in data:
                ax_queries.append(dict(data))
                s.resolve(data["query_id"], dict(controls_payload))

    ws = _RevWS(holder)
    cfg = Config(stt="none", provider="fake:scripted", decider="local")
    session = Session(cfg, ws)
    holder[0] = session
    session.mode = "drive"
    session.modes.add("drive")
    session.platform = "macos"
    session.owner = True
    session.owner_proof = True
    session.capabilities.add("ax.controls")

    class _HardeningNativeAdapter(QwenRealtimeAdapter):
        def __init__(self) -> None:
            super().__init__(api_key="test-key", model="qwen3.8-omni-flash-realtime")
            self._ws = object()
            self._active_voice_goal = ""
            self.timeout_s = 5.0
            self.fail_first_prepare = False
            self.on_reconnect_open = None
            self.discard_after_prepare_frame: Frame | None = None
            self.stream_calls: list[dict] = []

        async def open_session(self, system_prompt: str) -> None:
            pass

        async def close(self) -> None:
            pass

        async def stream_turn(self, **kwargs):
            self.stream_calls.append(dict(kwargs))
            yield "done 已处理。\n"

        def needs_clean_reset_for_independent_turn(self) -> bool:
            return False

        async def open_native_vad(self, system_prompt: str, **kwargs) -> None:
            if self._ws is None:
                self._ws = object()
            if callable(self.on_reconnect_open):
                cb = self.on_reconnect_open
                self.on_reconnect_open = None
                cb()

        async def prepare_native_vad_turn(self, context, **kwargs) -> dict:
            if self.fail_first_prepare:
                self.fail_first_prepare = False
                raise ConnectionError("warm socket dropped")
            prepared_extras.append(str(kwargs.get("extra_text") or ""))
            if self.discard_after_prepare_frame is not None:
                self.discard_after_prepare_frame.meta["discarded"] = True
                self.discard_after_prepare_frame = None
            return {"ws": self._ws}

        async def push_live_audio(self, pcm: bytes) -> bool:
            return True

        async def push_native_vad_image(self, scaled) -> bool:
            return True

        async def read_native_vad_turn(self, **kwargs):
            return TurnTelemetry(
                model="qwen3.8-omni-flash-realtime",
                arch="realtime_ws",
                audio_mode="native_vad",
                ttft_ms=5.0,
            )

        async def discard_native_output(self, ids) -> None:
            pass

        async def retire_socket(self, **kwargs) -> None:
            retired_calls.append(dict(kwargs))
            self._ws = None

    adapter = _HardeningNativeAdapter()
    agent = QwenDirectLiveAgent(
        session,
        "qwen-direct:qwen3.8-omni-flash-realtime",
        adapter=adapter,
        max_steps=4,
        heartbeat_s=0.15,
    )
    session.live = agent
    await agent.start()
    session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800, color=(20, 20, 20)))
    f1 = session.ring.newest()
    assert f1 is not None

    ctrl = QwenNativeVadDuplex(agent, SpeakerExecutionLock("s1", None), None)
    agent.native_vad = ctrl

    # --- P0-1: Late discard of `controls_frame` right after prepare_native_vad_turn aborts & retires WS,
    # and `discard_roi_frame(f1)` aborts an active turn whose `controls_frame is f1` ---
    adapter.discard_after_prepare_frame = f1
    t_p0 = NativeVoiceTurn(authority=agent._capture_authority(), key=(1, "10"), onset_ts=0.2, barge_in=False)
    t_p0.authorized = lambda: True  # type: ignore[method-assign]
    t_p0.tx_queue.put_nowait(("audio", b"\x01\x02" * 200))
    t_p0.tx_queue.put_nowait(None)
    await ctrl._run_native_vad_session(t_p0)
    assert t_p0.frame_discarded is True
    assert t_p0.controls_table is None
    assert retired_calls, "Expected warm WS retirement when controls_frame is discarded after prepare_native_vad_turn"

    # Also verify discard_roi_frame aborts active turn matching controls_frame even if uploaded_frames lacks it.
    f1.meta["discarded"] = False
    t_active = NativeVoiceTurn(authority=agent._capture_authority(), key=(1, "11"), onset_ts=0.2, barge_in=False)
    t_active.controls_frame = f1
    t_active.controls_table = object()
    ctrl.active = t_active
    agent.discard_roi_frame(f1)
    assert t_active.frame_discarded is True
    assert t_active.controls_table is None
    assert t_active.cancel_event.is_set()
    ctrl.active = None

    # --- P1-1: Warm-socket retry under frame_hold fails closed (never re-uploads controls_note on new WS) ---
    session.media(HEADER.pack(1, 0.2, 2) + _jpeg(1280, 800, color=(30, 30, 30)))
    prepared_extras.clear()
    adapter._ws = object()
    adapter.fail_first_prepare = True
    adapter.on_reconnect_open = lambda: session.note_frames_held("password")
    t_p1 = NativeVoiceTurn(authority=agent._capture_authority(), key=(1, "12"), onset_ts=0.3, barge_in=False)
    t_p1.authorized = lambda: True  # type: ignore[method-assign]
    t_p1.tx_queue.put_nowait(("audio", b"\x01\x02" * 200))
    t_p1.tx_queue.put_nowait(None)
    await ctrl._run_native_vad_session(t_p1)
    session.note_frames_held(None)
    assert prepared_extras == [], (
        f"Expected warm retry under frame_hold to abort without uploading, got: {prepared_extras}"
    )

    # --- P1-5: Frame drift (large screen change between controls_frame and latest ring frame) rejects stale table ---
    session.media(HEADER.pack(1, 0.3, 3) + _jpeg(1280, 800, color=(15, 15, 15)))
    f_dark = session.ring.newest()
    session.media(HEADER.pack(1, 0.4, 4) + _jpeg(1280, 800, color=(245, 245, 245)))
    f_bright = session.ring.newest()
    assert f_dark is not None and f_bright is not None
    tbl_dark = read_live_controls(dict(controls_payload), f_dark)
    assert tbl_dark is not None
    assert agent._controls_table_compatible_with_frame(tbl_dark, f_dark, f_dark) is True
    assert agent._controls_table_compatible_with_frame(tbl_dark, f_dark, f_bright) is False
    # Dimension mismatch also rejected:
    f_other_dim = Frame(seq=99, t=0.5, jpeg=_jpeg(800, 600, color=(15, 15, 15)), width=800, height=600)
    assert agent._controls_table_compatible_with_frame(tbl_dark, f_dark, f_other_dim) is False

    # --- P1-3: `reference and step_native_turn is not None` includes fresh controls_note alongside reference ---
    adapter._ws = object()
    adapter.stream_calls.clear()
    agent.context.voice_floor = 0
    monkeypatch.setattr(Session, "memory_on", property(lambda self: True))
    monkeypatch.setattr(session, "live_context", lambda: "[参考记录：刚才提到了确认]")
    t_ref = NativeVoiceTurn(authority=agent._capture_authority(), key=(1, "13"), onset_ts=0.5, barge_in=False)
    t_ref.raw_frame = f_bright
    t_ref.transcript = "继续刚才上次那个任务"
    t_ref.session_ws = adapter._ws
    t_ref.delta_queue.put_nowait("done 旧预测\n")
    t_ref.delta_queue.put_nowait(None)
    await agent._run_utterance(b"\x01\x02" * 200, native_vad_turn=t_ref)
    assert adapter.stream_calls, "Expected reference retry stream_turn call"
    ref_text = str(adapter.stream_calls[0].get("user_text") or "")
    assert "[参考记录：刚才提到了确认]" in ref_text
    assert '#1 button "确认"' in ref_text

    # --- P1-4: Duplex speculative preview (`preview_speech is not None`) skips `should_sense_controls` ---
    ax_before_preview = len(ax_queries)
    fake_preview = SimpleNamespace(
        frame=f_bright,
        text="",
        pcm=b"\x01\x02" * 200,
        preview=object(),
        sent=True,
        key=(1, "14"),
        uploaded_frames=(),
        frame_discarded=False,
        authorized=lambda: True,
        has_discarded_frame=lambda: False,
    )

    class _FakeDuplex:
        active = fake_preview
        keep_live_connection = True
        wire_epoch = 1

        async def prepare_preview(self, **kwargs) -> None:
            pass

        async def stream(self, **kwargs):
            yield "done 预览回复。\n"

        def on_turn_end(self, *args, **kwargs) -> None:
            pass

    agent.duplex = _FakeDuplex()  # type: ignore[assignment]
    await agent._run_utterance(b"\x01\x02" * 200, local_transcript="")
    agent.duplex = None
    assert len(ax_queries) == ax_before_preview, "Expected zero ax.query calls when replaying duplex preview_speech"
    await agent.close()

    # --- P2-2: Delayed page transition prunes stale `non_responsive_points` at Step 2 start ---
    sent_cmds_p2: list[dict] = []
    roi_reqs_p2: list[dict] = []
    seq_p2 = [1]
    page_a_jpg = _jpeg(1120, 728, color=(20, 20, 20))
    page_b_jpg = _jpeg(1120, 728, color=(240, 240, 240))
    p2_controls = {
        "controls_table": "ui_p2-1",
        "frame": [1120, 728],
        "truncated": False,
        "elements": [
            {"n": 1, "id": "p2b1", "role": "AXButton", "title": "旧按钮", "x": 200, "y": 200, "w": 72, "h": 32}
        ],
    }
    holder_p2: list[Session | None] = [None]

    class _P2WS(_FakeWS):
        async def send(self, raw) -> None:
            msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
            s = self._session_holder[0]
            if s is None:
                return
            mtype = msg.get("type")
            data = msg.get("data") or {}
            if mtype == "ax.query" and "controls_frame" in data:
                s.resolve(data["query_id"], dict(p2_controls))
                return
            if mtype == "frame.request":
                roi_reqs_p2.append(dict(data))
                seq_p2[0] += 1
                sq = seq_p2[0]
                s.media(HEADER.pack(1, float(sq), sq) + page_b_jpg)
                asyncio.create_task(
                    s.receive(
                        json.dumps(
                            {
                                "type": "media.frame.meta",
                                "id": f"m_{sq}",
                                "session": s.id,
                                "ts": float(sq),
                                "data": {
                                    "seq": sq,
                                    "width": 1120,
                                    "height": 728,
                                    "display": 1,
                                    "scale": 2.0,
                                    "region": [0, 0, 1470, 956],
                                    "crop_region": [0.0, 0.0, 500.0, 500.0],
                                    **(
                                        {"inspect_id": data["inspect_id"]} if data.get("inspect_id") is not None else {}
                                    ),
                                },
                            }
                        )
                    )
                )
                return
            if mtype == "computer.commands":
                for item in data.get("cmds") or []:
                    sent_cmds_p2.append(dict(item))
                    s.resolve(item["cmd_id"], {"ok": True, "observed": {"via": "ax-press", "posted": "1"}})
                    # Emit IDENTICAL Page A frame during observation window so Step 1 records `ax_no_effect`.
                    seq_p2[0] += 1
                    sq = seq_p2[0]
                    s.media(HEADER.pack(1, float(sq), sq) + page_a_jpg)

    ws_p2 = _P2WS(holder_p2)
    sess_p2 = Session(Config(stt="none", provider="fake:scripted", decider="local"), ws_p2)
    holder_p2[0] = sess_p2
    sess_p2.mode = "drive"
    sess_p2.modes.add("drive")
    sess_p2.platform = "macos"
    sess_p2.owner = True
    sess_p2.owner_proof = True
    sess_p2.capabilities.update({"live", "ax.controls", "frame.inspect", "frame.inspect.region", "frame.inspect.id"})
    sess_p2.displays = {1: {"id": 1, "width_pt": 1470, "height_pt": 956, "scale": 2.0}}
    sess_p2.active_display = 1
    sess_p2.state = {"frontmost_app": "PageA", "window_title": "A"}

    step_idx_box = [0]

    class _DelayedPageAdapter(QwenRealtimeAdapter):
        def __init__(self) -> None:
            super().__init__(api_key="test-key", model="qwen3.8-omni-flash-realtime")
            self._ws = object()
            self._ws_turn_items = [SimpleNamespace(is_voice_source=False, item_ids=[])]

        async def open_session(self, system_prompt: str) -> None:
            pass

        async def close(self) -> None:
            pass

        async def discard_last_output(self) -> list[str]:
            return []

        async def stream_turn(self, **kwargs):
            idx = step_idx_box[0]
            step_idx_box[0] += 1
            if idx == 0:
                yield "click #1\n"
            elif idx == 1:
                yield "click 211 297\n"
            else:
                yield "done ok\n"

    agent_p2 = QwenDirectLiveAgent(
        sess_p2,
        "qwen-direct:qwen3.8-omni-flash-realtime",
        adapter=_DelayedPageAdapter(),
        max_steps=5,
        heartbeat_s=0.15,
    )
    sess_p2.live = agent_p2
    await agent_p2.start()
    sess_p2.media(HEADER.pack(1, 0.1, 1) + page_a_jpg)
    await sess_p2.receive(
        json.dumps(
            {
                "type": "media.frame.meta",
                "id": "m_1",
                "session": sess_p2.id,
                "ts": 0.1,
                "data": {
                    "seq": 1,
                    "width": 1120,
                    "height": 728,
                    "display": 1,
                    "scale": 2.0,
                    "region": [0, 0, 1470, 956],
                },
            }
        )
    )

    orig_get_latest = agent_p2._get_latest_frame

    async def _inject_delayed_page_b(*args, **kwargs):
        if step_idx_box[0] == 1:
            # Delayed page transition completes right before Step 2 starts!
            sess_p2.state = {"frontmost_app": "PageB", "window_title": "B"}
            seq_p2[0] += 1
            sq = seq_p2[0]
            sess_p2.media(HEADER.pack(1, float(sq), sq) + page_b_jpg)
            await sess_p2.receive(
                json.dumps(
                    {
                        "type": "media.frame.meta",
                        "id": f"m_{sq}",
                        "session": sess_p2.id,
                        "ts": float(sq),
                        "data": {
                            "seq": sq,
                            "width": 1120,
                            "height": 728,
                            "display": 1,
                            "scale": 2.0,
                            "region": [0, 0, 1470, 956],
                        },
                    }
                )
            )
        return await orig_get_latest(*args, **kwargs)

    monkeypatch.setattr(agent_p2, "_get_latest_frame", _inject_delayed_page_b)

    await agent_p2.run_text_once("点击按钮")
    # Only Step 1 `press #1` was dispatched; Step 2 `click 211 297` on Page B MUST NOT bypass `pre_click_roi`!
    assert len(sent_cmds_p2) == 1 and sent_cmds_p2[0]["line"] == "press #1", (
        f"Stale Page A ax_no_effect wrongfully bypassed pre_click_roi on Page B: {sent_cmds_p2}"
    )
    assert any(r.get("region") is not None for r in roi_reqs_p2), "Expected pre_click_roi on Page B"
    await agent_p2.close()

    # --- Round 2 P2 closures:
    # (a) Plain `type TEXT` -> `ax_no_effect` (non_responsive_points stays empty) + delayed Page B transition
    #     MUST still reset `_next_type_prefer_hid = False` before Step 2 dispatches `type` on Page B!
    sent_type_cmds: list[dict] = []
    seq_t = [1]
    holder_t: list[Session | None] = [None]

    class _TypeP2WS(_FakeWS):
        async def send(self, raw) -> None:
            msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
            s = self._session_holder[0]
            if s is None:
                return
            if msg.get("type") == "computer.commands":
                for item in (msg.get("data") or {}).get("cmds") or []:
                    sent_type_cmds.append(dict(item))
                    s.resolve(item["cmd_id"], {"ok": True, "observed": {"via": "ax-value", "posted": "1"}})
                    seq_t[0] += 1
                    sq = seq_t[0]
                    s.media(HEADER.pack(1, float(sq), sq) + page_a_jpg)

    sess_t = Session(Config(stt="none", provider="fake:scripted", decider="local"), _TypeP2WS(holder_t))
    holder_t[0] = sess_t
    sess_t.mode = "drive"
    sess_t.modes.add("drive")
    sess_t.platform = "macos"
    sess_t.owner = True
    sess_t.owner_proof = True
    sess_t.state = {"frontmost_app": "PageA", "window_title": "A"}
    step_t_idx = [0]

    class _TypeP2Adapter(QwenRealtimeAdapter):
        def __init__(self) -> None:
            super().__init__(api_key="test-key", model="qwen3.8-omni-flash-realtime")
            self._ws = object()

        async def open_session(self, system_prompt: str) -> None:
            pass

        async def close(self) -> None:
            pass

        async def stream_turn(self, **kwargs):
            i = step_t_idx[0]
            step_t_idx[0] += 1
            if i == 0:
                yield "type alpha\n"
            elif i == 1:
                yield "type beta\n"
            else:
                yield "done ok\n"

    agent_t = QwenDirectLiveAgent(
        sess_t,
        "qwen-direct:qwen3.8-omni-flash-realtime",
        adapter=_TypeP2Adapter(),
        max_steps=4,
        heartbeat_s=0.15,
    )
    sess_t.live = agent_t
    await agent_t.start()
    sess_t.media(HEADER.pack(1, 0.1, 1) + page_a_jpg)
    orig_get_t = agent_t._get_latest_frame

    async def _delayed_page_b_for_type(*args, **kwargs):
        if step_t_idx[0] == 1:
            sess_t.state = {"frontmost_app": "PageB", "window_title": "B"}
            seq_t[0] += 1
            sq = seq_t[0]
            sess_t.media(HEADER.pack(1, float(sq), sq) + page_b_jpg)
        return await orig_get_t(*args, **kwargs)

    monkeypatch.setattr(agent_t, "_get_latest_frame", _delayed_page_b_for_type)
    await agent_t.run_text_once("输入文本")
    assert len(sent_type_cmds) == 2
    assert "prefer_hid" not in sent_type_cmds[1], (
        f"Stale _next_type_prefer_hid leaked across delayed page shift: {sent_type_cmds}"
    )
    await agent_t.close()
