"""Tests for cross-platform visible AX/UIA control lookup and content-free native type verification."""

from __future__ import annotations

from io import BytesIO

import pytest
from PIL import Image

from freefall.server.controls import match_unique_control, read_controls
from freefall.server.dispatch import _drive_text_verified
from freefall.types import Frame


def _frame(seq: int = 1, w: int = 1280, h: int = 800) -> Frame:
    buf = BytesIO()
    Image.new("RGB", (w, h), "white").save(buf, "JPEG")
    return Frame(buf.getvalue(), w, h, 1.0, seq=seq, meta={"captured": 1.0, "client_ts": 1.0, "display": 1})


@pytest.mark.parametrize(
    "utterance,elements,expected_line",
    [
        # macOS AX roles
        (
            "点击设置",
            [
                {
                    "n": 1,
                    "id": "u1|btn_settings",
                    "role": "AXButton",
                    "title": "设置",
                    "x": 100,
                    "y": 40,
                    "w": 60,
                    "h": 28,
                }
            ],
            "press #1",
        ),
        (
            "勾选自动登录",
            [
                {
                    "n": 2,
                    "id": "u2|chk_auto",
                    "role": "AXCheckBox",
                    "title": "自动登录",
                    "value": "0",
                    "x": 80,
                    "y": 120,
                    "w": 90,
                    "h": 24,
                }
            ],
            "press #2",
        ),
        (
            "取消勾选自动登录",
            [
                {
                    "n": 2,
                    "id": "u2|chk_auto",
                    "role": "checkbox",
                    "title": "自动登录",
                    "value": "1",
                    "x": 80,
                    "y": 120,
                    "w": 90,
                    "h": 24,
                }
            ],
            "press #2",
        ),
        (
            "点击Wi-Fi开关",
            [{"n": 3, "id": "u3|sw_wifi", "role": "AXSwitch", "title": "Wi-Fi", "x": 200, "y": 90, "w": 48, "h": 24}],
            "press #3",
        ),
        # Literal title containing a stripped role suffix ("新建标签页", "主菜单")
        (
            "点击新建标签页",
            [
                {
                    "n": 6,
                    "id": "u6|newTabBtn",
                    "role": "button",
                    "title": "新建标签页",
                    "x": 260,
                    "y": 16,
                    "w": 28,
                    "h": 28,
                }
            ],
            "press #6",
        ),
        (
            "点击主菜单",
            [{"n": 7, "id": "u7|mainMenu", "role": "button", "title": "主菜单", "x": 16, "y": 16, "w": 48, "h": 28}],
            "press #7",
        ),
        # Windows UIA roles
        (
            "点击确定按钮",
            [{"n": 1, "id": "u1|okBtn", "role": "button", "title": "确定", "x": 400, "y": 500, "w": 80, "h": 32}],
            "press #1",
        ),
        (
            "切换到常规标签",
            [{"n": 4, "id": "u4|tabGeneral", "role": "tab", "title": "常规", "x": 120, "y": 60, "w": 72, "h": 28}],
            "press #4",
        ),
        (
            "在搜索框里输入 StarDive",
            [{"n": 5, "id": "u5|searchEdit", "role": "field", "title": "搜索", "x": 300, "y": 40, "w": 240, "h": 32}],
            'type #5 "StarDive"',
        ),
        # Directional disambiguation across duplicate labels
        (
            "点击右边的下载",
            [
                {"n": 1, "id": "u1|dl_left", "role": "link", "title": "下载", "x": 100, "y": 200, "w": 60, "h": 24},
                {"n": 2, "id": "u2|dl_right", "role": "link", "title": "下载", "x": 420, "y": 200, "w": 60, "h": 24},
            ],
            "press #2",
        ),
    ],
)
def test_match_unique_control_supports_macos_ax_and_windows_uia_roles(utterance, elements, expected_line):
    frame = _frame()
    table = read_controls({"controls_table": "ui_test123", "frame": [1280, 800], "elements": elements}, frame)
    assert table is not None
    matched = match_unique_control(utterance, table)
    assert matched is not None
    choice, line = matched
    assert line == expected_line
    assert choice.n == int(expected_line.split("#", 1)[1].split()[0])


@pytest.mark.parametrize(
    "utterance,elements",
    [
        # Not in AX tree -> None (falls back to vision model + mouse)
        (
            "点击画布中央的红色圆圈",
            [{"n": 1, "id": "u1|save", "role": "button", "title": "保存", "x": 40, "y": 40, "w": 60, "h": 28}],
        ),
        # Ambiguous duplicate controls without directional qualifier -> None (no blind guess)
        (
            "点击下载",
            [
                {"n": 1, "id": "u1|dl1", "role": "button", "title": "下载", "x": 100, "y": 200, "w": 60, "h": 24},
                {"n": 2, "id": "u2|dl2", "role": "button", "title": "下载", "x": 100, "y": 320, "w": 60, "h": 24},
            ],
        ),
        # Fuzzy-only partial match -> None (let vision model verify rather than blind pressing)
        (
            "点击高级安全设置",
            [{"n": 1, "id": "u1|sec", "role": "button", "title": "安全设置", "x": 100, "y": 200, "w": 80, "h": 28}],
        ),
        # Multi-step instruction -> None
        (
            "点击设置然后打开通用",
            [{"n": 1, "id": "u1|set", "role": "button", "title": "设置", "x": 100, "y": 200, "w": 60, "h": 28}],
        ),
        # Multi-step typing instruction -> None (must not type trailing action clause)
        (
            "在搜索框里输入苹果，点击搜索",
            [{"n": 1, "id": "u1|searchEdit", "role": "field", "title": "搜索", "x": 100, "y": 40, "w": 200, "h": 30}],
        ),
        (
            "在搜索框里输入苹果后点击确定",
            [{"n": 1, "id": "u1|searchEdit", "role": "field", "title": "搜索", "x": 100, "y": 40, "w": 200, "h": 30}],
        ),
        # Destructive / spending / credential targets -> None (must go through safety/confirmation gate)
        (
            "点击删除",
            [{"n": 1, "id": "u1|btn_delete", "role": "button", "title": "删除", "x": 100, "y": 200, "w": 60, "h": 28}],
        ),
        (
            "点击确认付款",
            [{"n": 1, "id": "u1|pay", "role": "AXButton", "title": "确认付款", "x": 100, "y": 200, "w": 80, "h": 28}],
        ),
        (
            "在验证码输入框里输入 123456",
            [{"n": 1, "id": "u1|otp", "role": "field", "title": "验证码", "x": 100, "y": 200, "w": 120, "h": 28}],
        ),
        # State-directed toggle when value is unknown or already in desired state -> None
        (
            "勾选自动登录",
            [{"n": 1, "id": "u1|chk", "role": "checkbox", "title": "自动登录", "x": 80, "y": 120, "w": 90, "h": 24}],
        ),
        (
            "勾选自动登录",
            [
                {
                    "n": 1,
                    "id": "u1|chk",
                    "role": "checkbox",
                    "title": "自动登录",
                    "value": "1",
                    "x": 80,
                    "y": 120,
                    "w": 90,
                    "h": 24,
                }
            ],
        ),
        (
            "取消勾选自动登录",
            [
                {
                    "n": 1,
                    "id": "u1|chk",
                    "role": "checkbox",
                    "title": "自动登录",
                    "value": "0",
                    "x": 80,
                    "y": 120,
                    "w": 90,
                    "h": 24,
                }
            ],
        ),
        # Wildcard chat/dialog typing must NOT hijack search bars or combobox dropdowns
        (
            "在聊天框里输入你好",
            [{"n": 1, "id": "u1|searchEdit", "role": "field", "title": "搜索", "x": 100, "y": 40, "w": 200, "h": 30}],
        ),
        (
            "在输入框里输入你好",
            [{"n": 1, "id": "u1|fontSize", "role": "combobox", "title": "字号", "x": 100, "y": 40, "w": 80, "h": 30}],
        ),
        # Search query must NOT match "Research" substring
        (
            "在搜索框里输入 AI",
            [
                {
                    "n": 1,
                    "id": "u1|research_input",
                    "role": "field",
                    "title": "Research Topic",
                    "x": 100,
                    "y": 40,
                    "w": 200,
                    "h": 30,
                }
            ],
        ),
        # Ambiguity between open tab "新建" and button "新建标签页" -> None
        (
            "点击新建标签页",
            [
                {"n": 1, "id": "u1|tab_new", "role": "tab", "title": "新建", "x": 80, "y": 16, "w": 80, "h": 28},
                {
                    "n": 2,
                    "id": "u2|btn_new_tab",
                    "role": "button",
                    "title": "新建标签页",
                    "x": 180,
                    "y": 16,
                    "w": 28,
                    "h": 28,
                },
            ],
        ),
        # Keyboard command "press delete" must not match UI button "Delete"
        (
            "press delete",
            [{"n": 1, "id": "u1|del", "role": "button", "title": "Delete", "x": 100, "y": 40, "w": 60, "h": 28}],
        ),
    ],
)
def test_match_unique_control_returns_none_when_missing_ambiguous_or_multistep(utterance, elements):
    frame = _frame()
    table = read_controls({"controls_table": "ui_test456", "frame": [1280, 800], "elements": elements}, frame)
    assert table is not None
    assert match_unique_control(utterance, table) is None


def test_drive_text_verified_accepts_native_ax_insert_and_ax_value_without_leaking_value():
    # Existing HID / PID readback proofs continue to pass
    assert _drive_text_verified({"via": "hid-events", "ax_result": "insertion_verified"}) is True
    assert _drive_text_verified({"via": "pid-events", "ax_result": "insertion_verified", "posted": "4"}) is True

    # Native AX/UIA direct writes in Drive mode pass strictly when schema-valid & content-free (R-RCPT-06)
    assert _drive_text_verified({"via": "ax-insert", "ax_result": "insertion_verified"}) is True
    assert _drive_text_verified({"via": "ax-value", "ax_result": "insertion_verified"}) is True

    # R-RCPT-06 & freefall-protocol.v1.json: any extra metadata/field text or missing insertion_verified is rejected
    assert _drive_text_verified({"via": "ax-insert", "ax_result": "insertion_verified", "value": "secret"}) is False
    assert _drive_text_verified({"via": "ax-value", "ax_result": "insertion_verified", "role": "field"}) is False
    assert _drive_text_verified({"via": "ax-value", "ax_result": "insertion_verified", "title": "draft"}) is False
    assert _drive_text_verified({"via": "ax-value"}) is False
    assert _drive_text_verified({"via": "none", "ax_result": "insertion_verified"}) is False


@pytest.mark.parametrize("platform", [None, "macos", "windows"])
@pytest.mark.parametrize("via", ["ax-insert", "ax-value"])
@pytest.mark.parametrize("use_element", [False, True])
def test_wiresink_drive_type_and_el_type_verify_content_free_native_ax_receipts(platform, via, use_element):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from freefall.capture.ring import FrameRing
    from freefall.clock import SessionClock
    from freefall.commands import parse_line
    from freefall.server.dispatch import LiveStep, WireSink

    async def run():
        clock = SessionClock()
        frame = _frame(seq=7)
        frame.meta["meta_received"] = True
        ring = FrameRing()
        ring.push(frame)

        table = read_controls(
            {
                "controls_table": "ui_field7",
                "frame": [1280, 800],
                "elements": [
                    {"n": 1, "id": "u1|search", "role": "field", "title": "搜索", "x": 100, "y": 80, "w": 200, "h": 32}
                ],
            },
            frame,
        )
        assert table is not None

        session = SimpleNamespace(
            clock=clock,
            local=False,
            mode="drive",
            platform=platform,
            validate_mode=lambda _m: None,
            elements=SimpleNamespace(received=0, for_frame=lambda _w, _h: None),
            cmd_id="cmd_ax_1",
            sent_cmd_id=None,
            serial=1,
            ring=ring,
            direct_live_client=True,
            direct_ws_drive_client=False,
            stopping=False,
            frame_hold=lambda _f: None,
            acted=[],
            action_times=[],
            last_scroll=None,
            state={},
            label=AsyncMock(),
            request=AsyncMock(
                return_value={
                    "ok": True,
                    "observed": {"via": via, "ax_result": "insertion_verified"},
                    "at": 1.25,
                }
            ),
        )

        sink = WireSink(session)
        step = LiveStep(source=frame, mode="drive")
        sink.live_step = step

        cmd = parse_line('type #1 "StarDive"', elements=table) if use_element else parse_line('type "StarDive"')
        res = await sink.execute(cmd, frame)
        assert res.error is None
        assert step.text_verified is True

    asyncio.run(run())


@pytest.mark.parametrize("direct_mode", [False, True])
def test_wiregate_never_delegates_or_skips_confirmation_for_destructive_element_press(monkeypatch, direct_mode):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from brain_host import as_brain_host

    from freefall.commands import parse_line
    from freefall.decide.local import LocalDecider
    from freefall.server.dispatch import LiveStep, WireGate

    as_brain_host(monkeypatch, "windows")

    async def run():
        frame = _frame(seq=9)
        table = read_controls(
            {
                "controls_table": "ui_del9",
                "frame": [1280, 800],
                "elements": [
                    {"n": 1, "id": "u1|btn_del", "role": "button", "title": "删除", "x": 100, "y": 80, "w": 80, "h": 30}
                ],
            },
            frame,
        )
        assert table is not None
        cmd = parse_line("press #1", elements=table)

        asked = []

        async def fake_request(_key, kind, _timeout, **data):
            if kind == "confirm.request":
                asked.append(data)
                return False
            return {"ok": True}

        session = SimpleNamespace(
            cfg=SimpleNamespace(risk_threshold=0.7, risk_timeout_s=2.0, risk_fast_path=True),
            held=set(),
            typed_line="",
            confirmations=True,
            platform="windows",
            mode="drive",
            owner=True,
            owner_proof="verified",
            capabilities={"ax.controls", "ax.query", "input.local_confirm"},
            dialogue_confirm_client=True,
            current=1,
            user_tasks={1},
            stopping=False,
            _closed=False,
            state={},
            cmd_id="c_del_1",
            label=AsyncMock(),
            emit=AsyncMock(),
            request=fake_request,
        )
        step = LiveStep(source=frame, mode="drive", confirm_handoff=True)
        gate = WireGate(session, LocalDecider(), direct=direct_mode, live_step=step)
        verdict = await gate.assess(cmd, frame, "点击删除", "", [cmd.args["element"]])
        final_v = await gate.finalize(cmd, verdict)
        assert final_v.action == "deny"
        assert len(asked) == 1

    asyncio.run(run())


def test_wrong_typed_field_detects_windows_uia_field_mismatch():
    from freefall.commands import parse_line
    from freefall.elements import parse_table
    from freefall.server.dispatch import _wrong_typed_field

    table = parse_table(
        {
            "table": "ax_win_1",
            "frame_seq": 1,
            "frame": [1280, 800],
            "elements": [
                {"n": 1, "id": "search_box", "role": "field", "title": "搜索", "x": 10, "y": 10, "w": 120, "h": 28},
                {"n": 2, "id": "chat_box", "role": "field", "title": "消息", "x": 10, "y": 300, "w": 300, "h": 60},
            ],
        }
    )
    cmd = parse_line('type #1 "hello"', elements=table)
    assert _wrong_typed_field(cmd, table, {"via": "ax-value", "role": "field", "id": "chat_box"}) is True
    assert _wrong_typed_field(cmd, table, {"via": "ax-value", "role": "field", "id": "search_box"}) is False


def test_toggle_without_opposite_value_yields_no_choices_and_prompts_once_for_direct_el_type_chord(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from brain_host import as_brain_host

    from freefall.commands import parse_line
    from freefall.decide.local import LocalDecider
    from freefall.safety.gate import TypedLine
    from freefall.server.controls import Request, choices, resolve
    from freefall.server.dispatch import LiveStep, WireGate

    # 1. Omitted or already-checked toggle yields 0 choices/options (clean visual fallback, no dead-end prompt)
    frame = _frame(seq=11)
    table = read_controls(
        {
            "controls_table": "ui_tog11",
            "frame": [1280, 800],
            "elements": [
                {"n": 1, "id": "u1|chk", "role": "checkbox", "title": "自动登录", "x": 80, "y": 120, "w": 90, "h": 24},
                {
                    "n": 2,
                    "id": "u2|search",
                    "role": "AXSearchField",
                    "title": "搜索",
                    "x": 100,
                    "y": 40,
                    "w": 200,
                    "h": 30,
                },
            ],
        },
        frame,
    )
    assert table is not None
    req = Request.parse("勾选自动登录")
    assert req is not None
    assert list(choices(req, table)) == []
    assert resolve(req, table).options == ()

    # 2. Direct mode el_type forming a close chord under held Cmd prompts exactly once (never twice)
    as_brain_host(monkeypatch, "macos")

    async def run():
        cmd = parse_line('type #2 "q"', elements=table)
        prompts = 0

        async def approve_once(_key, kind, _timeout, **_data):
            nonlocal prompts
            if kind == "confirm.request":
                prompts += 1
                return True
            return {"ok": True}

        session = SimpleNamespace(
            cfg=SimpleNamespace(risk_threshold=0.7, risk_timeout_s=2.0, risk_fast_path=True),
            held={"cmd"},
            typed_line=TypedLine(),
            confirmations=True,
            platform="macos",
            mode="drive",
            owner=True,
            capabilities={"ax.controls", "ax.query"},
            dialogue_confirm_client=True,
            current=1,
            user_tasks={1},
            stopping=False,
            _closed=False,
            state={},
            cmd_id="c_chord_1",
            label=AsyncMock(),
            emit=AsyncMock(),
            request=approve_once,
        )
        gate = WireGate(session, LocalDecider(), direct=True, live_step=LiveStep(source=frame, mode="drive"))
        verdict = await gate.assess(cmd, frame, "", "", [cmd.args["element"]])
        final_v = await gate.finalize(cmd, verdict)
        assert final_v.action == "allow"
        assert prompts == 1

    asyncio.run(run())


def test_plan_live_visible_control_zero_ipc_on_non_control_and_safe_hit_on_unique_match():
    import asyncio
    from types import SimpleNamespace

    from freefall.server.controls import plan_live_visible_control

    frame = SimpleNamespace(seq=7, width=1280, height=800)

    async def run():
        queries = []

        async def fake_request(key, ev, timeout, **kwargs):
            queries.append((ev, kwargs))
            return {
                "query_id": kwargs["query_id"],
                "controls_table": "ui_0123456789abcdef0123456789abcdef",
                "frame": [1280, 800],
                "elements": [
                    {
                        "n": 1,
                        "role": "button",
                        "title": "设置",
                        "id": "0123456789abcdef0123456789abcdef|btn_settings",
                        "x": 100,
                        "y": 120,
                        "w": 80,
                        "h": 30,
                    },
                    {
                        "n": 2,
                        "role": "field",
                        "title": "搜索",
                        "id": "fedcba9876543210fedcba9876543210|search_input",
                        "can_type": True,
                        "x": 300,
                        "y": 80,
                        "w": 220,
                        "h": 32,
                    },
                ],
            }

        s = SimpleNamespace(
            owner=True,
            local=False,
            stopping=False,
            _closed=False,
            mode="drive",
            capabilities={"ax.controls", "ax.query"},
            frame_hold=lambda _f: None,
            request=fake_request,
        )

        # 1. Open-ended / multi-step / sensitive utterances issue ZERO ax.query calls.
        assert await plan_live_visible_control(s, frame, "帮我总结一下当前页面的内容") is None
        assert await plan_live_visible_control(s, frame, "点击设置然后切换到通用") is None
        assert await plan_live_visible_control(s, frame, "点击确认支付") is None
        assert queries == []

        # 2. Missing capability or unowned session issues ZERO ax.query calls.
        unowned = SimpleNamespace(**{**s.__dict__, "owner": False})
        assert await plan_live_visible_control(unowned, frame, "点击设置") is None
        no_cap = SimpleNamespace(**{**s.__dict__, "capabilities": {"ax.query"}})
        assert await plan_live_visible_control(no_cap, frame, "点击设置") is None
        assert queries == []

        # 3. Unique exact safe button match returns (table, choice, cmd) with ax_only=False.
        hit = await plan_live_visible_control(s, frame, "点击设置")
        assert hit is not None
        table, choice, cmd = hit
        assert table.table == "ui_0123456789abcdef0123456789abcdef"
        assert choice.n == 1
        assert cmd.verb == "el_press"
        assert cmd.args["table"] == "ui_0123456789abcdef0123456789abcdef"
        assert cmd.args["el"] == 1
        assert cmd.args["ax_only"] is False
        assert len(queries) == 1

        # 4. Unique safe search input match returns el_type with ax_only=False.
        type_hit = await plan_live_visible_control(s, frame, "在搜索框里输入 StarDive")
        assert type_hit is not None
        _, type_choice, type_cmd = type_hit
        assert type_choice.n == 2
        assert type_cmd.verb == "el_type"
        assert type_cmd.args["text"] == "StarDive"
        assert type_cmd.args["ax_only"] is False

        # 5. Held keys/buttons or discarded frames block plan_live_visible_control with zero additional IPC.
        before_q = len(queries)
        held_s = SimpleNamespace(**{**s.__dict__, "held": {"shift"}})
        assert await plan_live_visible_control(held_s, frame, "点击设置") is None
        state_held_s = SimpleNamespace(**{**s.__dict__, "state": {"held": ["mouse"]}})
        assert await plan_live_visible_control(state_held_s, frame, "点击设置") is None
        discarded_frame = SimpleNamespace(seq=7, width=1280, height=800, meta={"discarded": True})
        assert await plan_live_visible_control(s, discarded_frame, "点击设置") is None
        assert len(queries) == before_q

        # 6. WireSink.execute serializes explicit `"ax_only": False` onto the outgoing WireCommand.
        from unittest.mock import AsyncMock

        from freefall.clock import SessionClock
        from freefall.server.dispatch import LiveStep, WireSink

        sent_cmds = []

        async def capture_cmd(cid, ev, timeout, **kwargs):
            sent_cmds.extend(kwargs["cmds"])
            return {"ok": True, "at": 1.0, "observed": {"via": "ax-press"}}

        wire_frame = SimpleNamespace(
            seq=7,
            width=1280,
            height=800,
            t=0.5,
            jpeg=b"",
            meta={"meta_received": True, "display": 1},
        )
        wire_session = SimpleNamespace(
            local=False,
            mode="drive",
            platform="windows",
            owner=True,
            owner_proof="proof",
            capabilities={"ax.controls", "ax.query"},
            direct_live_client=True,
            direct_ws_drive_client=True,
            stopping=False,
            _closed=False,
            state={},
            acted=[],
            action_times=[],
            last_scroll=None,
            current=None,
            tasks=SimpleNamespace(current=None),
            clock=SessionClock(),
            cmd_id="c_000000000088",
            serial=1,
            sent_cmd_id=None,
            job=None,
            live=None,
            ring=SimpleNamespace(newest=lambda: wire_frame, seq=7),
            elements=SimpleNamespace(received=0, for_frame=lambda _w, _h: None),
            validate_mode=lambda _m: None,
            frame_hold=lambda _f: None,
            held_message=lambda: "held",
            label=AsyncMock(),
            emit=AsyncMock(),
            request=capture_cmd,
        )
        sink = WireSink(wire_session)
        sink.live_step = LiveStep(source=wire_frame, mode="drive")
        res = await sink.execute(cmd, wire_frame)
        assert res.error is None
        assert len(sent_cmds) == 1
        assert sent_cmds[0]["element"] == {"table": "ui_0123456789abcdef0123456789abcdef", "n": 1}
        assert sent_cmds[0]["ax_only"] is False

    asyncio.run(run())


def test_session_live_act_and_qwen_direct_visible_control_lane_end_to_end(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from brain_host import as_brain_host

    from freefall.config import Config
    from freefall.live.qwen_direct import QwenDirectLiveAgent
    from freefall.server.dispatch import LiveStep
    from freefall.server.session import Session
    from freefall.types import Frame

    as_brain_host(monkeypatch, "macos")

    async def run():
        session = Session(Config(provider="fake:demo"))
        session.mode = "drive"
        session.local = False
        session.owner = True
        session.owner_proof = "verified"
        session.platform = "macos"
        session.capabilities = {"ax.controls", "ax.query", "seed.direct", "input.local_confirm", "live"}
        session.displays = {1: {"id": 1, "width_pt": 1280, "height_pt": 800, "scale": 1.0}}
        session.emit = AsyncMock()

        frame = Frame(
            b"\xff\xd8\xff\xd9",
            1280,
            800,
            session.clock.now(),
            seq=3,
            meta={"meta_received": True, "display": 1, "region": [0, 0, 1280, 800]},
        )
        session.ring.push(frame)

        sent_wire_cmds: list[dict] = []
        next_cmd_reply: dict = {
            "ok": True,
            "at": 1.0,
            "observed": {"via": "ax-insert", "ax_result": "insertion_verified"},
        }

        async def fake_request(_key, kind, _timeout, **kwargs):
            if kind == "ax.query":
                return {
                    "query_id": kwargs["query_id"],
                    "controls_table": "ui_abcdef0123456789abcdef0123456789",
                    "frame": [1280, 800],
                    "elements": [
                        {
                            "n": 1,
                            "id": "u1|search_input",
                            "role": "AXSearchField",
                            "title": "搜索",
                            "x": 200,
                            "y": 60,
                            "w": 240,
                            "h": 32,
                        },
                        {
                            "n": 2,
                            "id": "u2|btn_settings",
                            "role": "AXButton",
                            "title": "设置",
                            "x": 500,
                            "y": 60,
                            "w": 80,
                            "h": 32,
                        },
                    ],
                }
            if kind == "computer.commands":
                sent_wire_cmds.extend(kwargs["cmds"])
                return dict(next_cmd_reply)
            return {"ok": True}

        session.request = fake_request

        try:
            # 1. Direct Session.live_act with elements + ax_only=False must NOT let fast_allow flip ax_only to True
            from freefall.server.controls import plan_live_visible_control

            planned = await plan_live_visible_control(session, frame, "在搜索框里输入 StarDive")
            assert planned is not None
            table, _choice, cmd = planned
            step = LiveStep(source=frame, mode="drive", frame_ts=frame.t, epoch=0)
            out = await session.live_act([cmd.raw], step=step, elements=table, ax_only=False)
            assert out and out[0].endswith("(ok)")
            assert len(sent_wire_cmds) == 1
            assert sent_wire_cmds[0]["ax_only"] is False
            assert sent_wire_cmds[0]["element"] == {"table": "ui_abcdef0123456789abcdef0123456789", "n": 1}
            assert step.text_verified is True

            # 2. QwenDirectLiveAgent.run_text_once hits Layer-1 visible control with 0 cloud adapter opens
            sent_wire_cmds.clear()
            next_cmd_reply = {"ok": True, "at": 2.0, "observed": {"via": "ax-press"}}
            from types import SimpleNamespace

            fake_adapter = SimpleNamespace(
                open=AsyncMock(side_effect=AssertionError("cloud adapter must not be dialed on Layer-1 hit")),
                close=AsyncMock(),
            )
            agent = QwenDirectLiveAgent(session, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=fake_adapter)
            await agent.run_text_once("点击设置")
            assert len(sent_wire_cmds) == 1
            assert sent_wire_cmds[0]["line"] == "press #2"
            assert sent_wire_cmds[0]["ax_only"] is False
            assert agent.stats["visible_control_lane_hits"] == 1

            # 3. Zero-delivery refusal (e.g. stale_target / ax_focus_failed) returns False so caller falls back to visual model,
            #    even when user-typed text itself contains the word "denied" ("access denied")
            sent_wire_cmds.clear()
            next_cmd_reply = {
                "ok": False,
                "at": 3.0,
                "error": "stale_target",
                "observed": {"via": "none", "posted": "0"},
            }
            handled_zero = await agent._try_visible_control_lane("点击设置", text_input=True)
            assert handled_zero is False
            assert not agent._replay_lock.is_locked("press #2")
            handled_denied_word = await agent._try_visible_control_lane(
                "在搜索框里输入 access denied",
                text_input=True,
            )
            assert handled_denied_word is False

            # 4. Partial/ambiguous delivery failure (press_unverified, posted="1") locks replay
            #    across BOTH element line and normalized pixel coordinates & stops without falling back
            sent_wire_cmds.clear()
            next_cmd_reply = {
                "ok": False,
                "at": 4.0,
                "error": "press_unverified",
                "observed": {"via": "ax-press", "posted": "1"},
            }
            handled_ambiguous = await agent._try_visible_control_lane("点击设置", text_input=True)
            assert handled_ambiguous is True
            assert agent._replay_lock.is_locked("press #2")
            from freefall.live.qwen_direct import logical_to_norm

            xn, yn = logical_to_norm(540.0, 76.0, 1280, 800)
            assert agent._replay_lock.is_locked("click 540 76", f"norm:click:{xn},{yn}")

            # 5. Hard OS zero-delivery refusal (post_permission_denied) does NOT dial cloud visual model
            agent._replay_lock.reset()
            sent_wire_cmds.clear()
            next_cmd_reply = {
                "ok": False,
                "at": 5.0,
                "error": "post_permission_denied",
                "observed": {"via": "none", "posted": "0"},
            }
            handled_perm = await agent._try_visible_control_lane("点击设置", text_input=True)
            assert handled_perm is True

            # 5b. Explicit SafetyGate denial (press #2 (denied: ...)) does NOT dial cloud visual model
            orig_live_act = session.live_act

            async def denied_live_act(lines, **kw):
                return [f"{lines[0]} (denied: policy test)"]

            session.live_act = denied_live_act
            handled_gate_deny = await agent._try_visible_control_lane("点击设置", text_input=True)
            assert handled_gate_deny is True
            session.live_act = orig_live_act

            # 6. Unverified el_type (hid-events fallback without AX insertion_verified) emits unverified warning
            sent_wire_cmds.clear()
            next_cmd_reply = {
                "ok": True,
                "at": 6.0,
                "observed": {"via": "hid-events"},
            }
            replies: list[str] = []
            orig_emit_reply = agent._emit_reply

            async def capture_reply(msg, **kw):
                replies.append(msg)
                return await orig_emit_reply(msg, **kw)

            agent._emit_reply = capture_reply
            handled_unverified_type = await agent._try_visible_control_lane(
                "在搜索框里输入 StarDive",
                text_input=True,
            )
            assert handled_unverified_type is True
            assert any("未能核实文字是否写入目标输入框" in r for r in replies)

            # 7. Background mode el_type with ax_result="insertion_verified" sets step.text_verified = True
            from freefall.server.session import parse_mode

            session.mode = "background"
            session.modes = set(session.modes) | {parse_mode("background")}
            next_cmd_reply = {
                "ok": True,
                "at": 7.0,
                "observed": {"via": "ax-value", "ax_result": "insertion_verified"},
            }
            bg_planned = await plan_live_visible_control(session, frame, "在搜索框里输入 StarDive")
            assert bg_planned is not None
            bg_table, _, bg_cmd = bg_planned
            bg_step = LiveStep(source=frame, mode="background", frame_ts=frame.t, epoch=0)
            await session.live_act([bg_cmd.raw], step=bg_step, elements=bg_table, ax_only=False)
            assert bg_step.text_verified is True
            assert bg_step.via == "ax-value"
            assert bg_step.vias == ["ax-value"]

            await agent.close()
        finally:
            await session.close()

    asyncio.run(run())


def test_live_step_and_agent_trace_report_execution_via_channel(monkeypatch, capsys):
    """Both Layer-1 visible-control lane and Layer-2 visual click emit content-free via= in brain.log."""
    import asyncio
    from unittest.mock import AsyncMock

    from brain_host import as_brain_host

    from freefall.agent_trace import sanitize_agent_trace_line
    from freefall.config import Config
    from freefall.live.qwen_direct import QwenDirectLiveAgent
    from freefall.server.dispatch import LiveStep
    from freefall.server.session import Session
    from freefall.stardive.dsl import parse_dsl_line
    from freefall.types import Frame

    as_brain_host(monkeypatch, "macos")

    async def run():
        session = Session(Config(provider="fake:demo"))
        session.mode = "drive"
        session.local = False
        session.owner = True
        session.owner_proof = "verified"
        session.platform = "macos"
        session.capabilities = {"ax.controls", "ax.query", "seed.direct", "input.local_confirm", "live"}
        session.displays = {1: {"id": 1, "width_pt": 1280, "height_pt": 800, "scale": 1.0}}
        session.emit = AsyncMock()

        from io import BytesIO

        from PIL import Image

        buf = BytesIO()
        Image.new("RGB", (64, 64), (20, 30, 40)).save(buf, format="JPEG")
        valid_jpeg = buf.getvalue()

        frame = Frame(
            valid_jpeg,
            1280,
            800,
            session.clock.now(),
            seq=10,
            meta={"meta_received": True, "display": 1, "region": [0, 0, 1280, 800]},
        )
        session.ring.push(frame)

        next_reply: dict = {
            "ok": True,
            "at": 10.1,
            "observed": {"via": "ax-press", "role": "AXButton"},
        }

        async def fake_request(cmd_id, kind, timeout, **payload):
            if kind == "ax.query":
                return {
                    "controls_table": "ui_0123456789abcdef0123456789abcdef",
                    "frame": [1280, 800],
                    "elements": [
                        {
                            "n": 1,
                            "id": "u1|settings",
                            "role": "AXButton",
                            "title": "设置",
                            "x": 100,
                            "y": 100,
                            "w": 60,
                            "h": 40,
                        },
                    ],
                }
            if kind == "computer.commands":
                return dict(next_reply)
            return {}

        session.request = fake_request

        class _SingleClickAdapter:
            arch = "realtime_ws"
            model = "qwen3.8-omni-flash-realtime"
            max_hot_ws_turns = 1

            def __init__(self):
                self._ws = object()
                self.calls = 0
                self.last_telemetry = type(
                    "Tel",
                    (),
                    {
                        "error": None,
                        "cancelled": False,
                        "ttft_ms": 10.0,
                        "input_tokens": 10,
                        "output_tokens": 2,
                        "image_tokens": 0,
                        "cached_tokens": 0,
                    },
                )()

            async def open(self, system_prompt):
                pass

            async def close(self, **kw):
                pass

            async def retire_socket(self, **kw):
                pass

            async def stream_turn(self, **kw):
                self.calls += 1
                if self.calls == 2:
                    yield "click 500 500\n"
                else:
                    yield "done 已点击\n"

        agent = QwenDirectLiveAgent(
            session,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=_SingleClickAdapter(),
            record_replay=False,
            bypass_gate=False,
        )
        try:
            # 1. Layer-1 visible-control hit emits ev=step with via=ax-press
            handled = await agent._try_visible_control_lane("点击设置", text_input=True)
            assert handled is True

            # 2. Failed press_unverified still records step.via = "ax-press";
            #    unallowlisted wire via is normalized to "other" (never leaks arbitrary strings)
            next_reply = {
                "ok": False,
                "at": 10.2,
                "error": "press_unverified",
                "observed": {"via": "ax-press", "posted": "1"},
            }
            step_err = LiveStep(source=frame, mode="drive", frame_ts=frame.t, epoch=0)
            await session.live_act(["click 120 120"], step=step_err)
            assert step_err.via == "ax-press"
            assert step_err.vias == ["ax-press"]

            next_reply = {
                "ok": True,
                "at": 10.25,
                "observed": {"via": "untrusted-secret-channel"},
            }
            step_bad_via = LiveStep(source=frame, mode="drive", frame_ts=frame.t, epoch=0)
            await session.live_act(["click 121 121"], step=step_bad_via)
            assert step_bad_via.via == "other"
            assert step_bad_via.vias == ["other"]

            # 2b. Unverified Layer-1 el_type (hid-events fallback) emits rcpt=dispatched (not rcpt=ok),
            #     and failed Layer-1 dispatch emits err=
            async def fake_request_with_search(cmd_id, kind, timeout, **payload):
                if kind == "ax.query":
                    return {
                        "controls_table": "ui_0123456789abcdef0123456789abcdef",
                        "frame": [1280, 800],
                        "elements": [
                            {
                                "n": 1,
                                "id": "u1|settings",
                                "role": "AXButton",
                                "title": "设置",
                                "x": 100,
                                "y": 100,
                                "w": 60,
                                "h": 40,
                            },
                            {
                                "n": 2,
                                "id": "u2|search",
                                "role": "AXSearchField",
                                "title": "搜索",
                                "x": 200,
                                "y": 100,
                                "w": 200,
                                "h": 32,
                            },
                        ],
                    }
                if kind == "computer.commands":
                    return dict(next_reply)
                return {}

            session.request = fake_request_with_search
            next_reply = {
                "ok": True,
                "at": 10.26,
                "observed": {"via": "hid-events"},
            }
            handled_unver = await agent._try_visible_control_lane("在搜索框里输入 hello", text_input=True)
            assert handled_unver is True

            next_reply = {
                "ok": False,
                "at": 10.27,
                "error": "press_unverified",
                "observed": {"via": "ax-press", "posted": "1"},
            }
            handled_fail = await agent._try_visible_control_lane("点击设置", text_input=True)
            assert handled_fail is True

            # 2c. Approved Gate 4 confirmation success branch emits ev=step with confirm via=
            from freefall.live.qwen_direct import _PendingConfirm

            confirm_cmd = parse_dsl_line("click 500 500")
            assert confirm_cmd is not None
            agent._reset_replay_state()
            agent._pending_confirm = _PendingConfirm(
                token="cfm_test_via_1",
                summary="发送消息",
                cmd=confirm_cmd,
                line="click 500 500",
                mode="drive",
                sensitive_intent=True,
                goal_text="发送消息",
                created_at=0.0,
            )
            next_reply = {
                "ok": True,
                "at": 10.28,
                "observed": {"via": "ax-press", "screen_x": "640.5", "screen_y": "400.5"},
            }
            orig_req = session.request

            async def fake_request_confirm(cmd_id, kind, timeout, **payload):
                res = await orig_req(cmd_id, kind, timeout, **payload)
                if kind == "computer.commands":
                    buf_after = BytesIO()
                    Image.new("RGB", (64, 64), (120, 130, 140)).save(buf_after, format="JPEG")
                    session.ring.push(
                        Frame(
                            buf_after.getvalue(),
                            1280,
                            800,
                            session.clock.now() + 0.05,
                            seq=session.ring.seq + 1,
                            meta={"meta_received": True, "display": 1, "region": [0, 0, 1280, 800]},
                        )
                    )
                return res

            session.request = fake_request_confirm
            await agent.run_text_once("确认")
            assert agent._pending_confirm is None
            session.request = orig_req
            agent._reset_replay_state()

            # 3. Layer-2 visual click records via=ax-press via _dispatch_dsl -> _last_action_via
            next_reply = {
                "ok": True,
                "at": 10.3,
                "observed": {"via": "ax-press", "screen_x": "640.5", "screen_y": "400.5"},
            }
            click_cmd = parse_dsl_line("click 500 500")
            assert click_cmd is not None
            latest_frame = session.ring.newest()
            assert latest_frame is not None
            rcpt, ctrl = await agent._dispatch_dsl(click_cmd, latest_frame, latest_frame.t)
            assert ctrl in ("observe", "continue")
            assert agent._last_action_via == "ax-press"

            # 4. End-to-end visual turn emits agent.trace ev=step with verbs=click via=ax-press
            next_reply = {
                "ok": True,
                "at": 10.4,
                "observed": {"via": "ax-press", "screen_x": "640.5", "screen_y": "400.5"},
            }
            frame2 = Frame(
                valid_jpeg,
                1280,
                800,
                session.clock.now(),
                seq=11,
                meta={"meta_received": True, "display": 1, "region": [0, 0, 1280, 800]},
            )
            session.ring.push(frame2)
            # Clear replay lock from step 3 and run visual turn (misses Layer-1 because prompt is not single control)
            agent._reset_replay_state()
            await agent.run_text_once("帮我算 15 乘以 18")
            await agent.close()
        finally:
            await session.close()

    asyncio.run(run())
    err = capsys.readouterr().err
    step_lines = [ln for ln in err.splitlines() if ln.startswith("agent.trace ") and "ev=step" in ln]
    assert any("verbs=el_press" in ln and "via=ax-press" in ln and "rcpt=ok" in ln for ln in step_lines), step_lines
    assert any("verbs=el_type" in ln and "via=hid-events" in ln and "rcpt=dispatched" in ln for ln in step_lines), (
        step_lines
    )
    assert any(
        "verbs=el_press" in ln and "via=ax-press" in ln and "ctrl=failed" in ln and "err=press_unverified" in ln
        for ln in step_lines
    ), step_lines
    assert sum(1 for ln in step_lines if "verbs=click" in ln and "via=ax-press" in ln) >= 2, step_lines
    for ln in step_lines:
        assert sanitize_agent_trace_line(ln) == ln, ln
