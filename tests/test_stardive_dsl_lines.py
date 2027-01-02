import pytest

from freefall.stardive.dsl import DSLStreamParser, parse_dsl_line


@pytest.mark.parametrize(
    "line",
    [
        "Click option 1 or 2",
        "点击 2026-12-23 报告",
        "double_click 12 34 56",
        "右击 12 34 报告",
        "move -1 500",
        "click 1001 0",
        "click 1.2 3",
        "drag 1 2 to 3 4",
        "scroll 1 2 3",
        "draw_line 1 2 3 4 5",
        "draw_box item 1 2 3 4",
        "draw_ink 1 2 3 4 5",
        '<click x="1001" y="2" />',
        "<click>option 1 or 2</click>",
        "Click option <｜｜point｜｜>[[1,2]]<｜｜/point｜｜>",
    ],
)
def test_reject_invalid_coordinates(line):
    assert parse_dsl_line(line) is None


def test_only_valid_pointer_lines_become_ready():
    parser = DSLStreamParser()
    events = parser.feed("Click option 1") + parser.feed(" or 2\n点击 2026-12-23 报告\n点击 0, 1000")
    events += parser.finish()
    assert [e.command.args for e in events if e.kind == "ready"] == [{"x": 0, "y": 1000}]


def test_scroll_deltas_and_numeric_labels():
    assert parse_dsl_line("scroll 0 -120").args == {"x": 500, "y": 500, "dx": 0, "dy": -120}
    assert parse_dsl_line("scroll 1 2 -3 4").args == {"x": 1, "y": 2, "dx": -3, "dy": 4}
    assert parse_dsl_line("draw_label 1 2 2026-12-23 报告").args["text"] == "2026-12-23 报告"


def test_multi_point_commands_preserve_order():
    assert parse_dsl_line("拖动 10 20 30 40").args == {"x1": 10, "y1": 20, "x2": 30, "y2": 40}
    assert parse_dsl_line("ink 10,20 30,40 50,60").args["points"] == [(10, 20), (30, 40), (50, 60)]


def test_ask_parses_structured_options_and_falls_back_cleanly():
    cmd = parse_dsl_line("ask 你要操作哪个页面？ | 微信 | 浏览器")
    assert cmd is not None and cmd.verb == "ask"
    assert cmd.args == {"text": "你要操作哪个页面？", "options": ["微信", "浏览器"]}

    # Full-width separator, deduplication, and 4-option cap.
    capped = parse_dsl_line("ask 选哪一个？｜微信｜浏览器｜微信｜飞书｜钉钉｜备忘录")
    assert capped is not None
    assert capped.args == {"text": "选哪一个？", "options": ["微信", "浏览器", "飞书", "钉钉"]}

    # Single option after pipe falls back to plain question without options.
    plain = parse_dsl_line("ask 只需要确认一下吗？ | 好的")
    assert plain is not None
    assert plain.args == {"text": "只需要确认一下吗？ | 好的"}
    assert "options" not in plain.args

    # Plain question without separator stays plain.
    simple = parse_dsl_line("ask 要发给谁？")
    assert simple is not None
    assert simple.args == {"text": "要发给谁？"}


def test_multipoint_drag_dsl_wire_remap_and_events():
    from freefall.act.events import HeldState, plan_events
    from freefall.act.mapping import Mapping
    from freefall.commands import parse_line
    from freefall.live.qwen_direct import _replay_norm_key, dsl_to_stardive_line
    from freefall.stardive.vision import remap_dsl_command_from_crop_region

    # Two-point drag preserves legacy args shape (no points key).
    two = parse_dsl_line("drag 100 200 300 400")
    assert two is not None and two.args == {"x1": 100, "y1": 200, "x2": 300, "y2": 400}

    # Multi-point curve drag parses cleanly and preserves x1/y1/x2/y2 + full points.
    curve = parse_dsl_line("drag 500 300 560 350 540 430 460 430 440 350 500 300")
    assert curve is not None
    assert curve.verb == "drag"
    assert curve.args["x1"] == 500 and curve.args["y1"] == 300
    assert curve.args["x2"] == 500 and curve.args["y2"] == 300
    assert len(curve.args["points"]) == 6

    # Invalid counts rejected (odd number of coords, >40 waypoints).
    assert parse_dsl_line("drag 100 200 300 400 500") is None
    assert parse_dsl_line("drag " + " ".join(["100 200"] * 41)) is None

    # Replay keys distinguish two different closed curves with identical start/end.
    curve_b = parse_dsl_line("drag 500 300 440 350 460 430 540 430 560 350 500 300")
    assert _replay_norm_key(curve) != _replay_norm_key(curve_b)

    # Crop remapping maps every waypoint into full-screen normalized space.
    remapped = remap_dsl_command_from_crop_region(curve, (200.0, 100.0, 500.0, 500.0))
    assert remapped.args["points"][0] == [450, 250]
    assert remapped.args["points"][1] == [480, 275]
    assert remapped.args["x1"] == 450 and remapped.args["y1"] == 250

    # Wire line translation -> commands.parse_line -> act.events.plan_events.
    wire = dsl_to_stardive_line(curve, 1000, 1000)
    assert wire == "drag 500 300 560 350 540 430 460 430 440 350 500 300"
    parsed = parse_line(wire, width=1000, height=1000)
    assert parsed.verb == "drag" and len(parsed.args["points"]) == 6
    evs = plan_events(parsed, Mapping(1000, 1000, 0.0, 0.0, 1000.0, 1000.0), HeldState())
    kinds = [e.kind for e in evs]
    assert kinds[0] == "mouse_move" and kinds[1] == "mouse_down" and kinds[-1] == "mouse_up"
    drags = [e for e in evs if e.kind == "mouse_drag"]
    assert len(drags) == 10  # 5 segments * 2 substeps
    assert (drags[1].x, drags[1].y) == (560.5, 350.5)
    assert (drags[-1].x, drags[-1].y) == (500.5, 300.5)


def test_hold_key_release_key_dsl_and_wire_translation():
    from freefall.commands import parse_line
    from freefall.live.qwen_direct import dsl_to_stardive_line
    from freefall.stardive.dsl import ActionCommand

    # Valid modifier keys canonicalize cleanly across aliases.
    assert parse_dsl_line("hold_key ctrl") == ActionCommand("hold_key", {"key": "control"}, raw="hold_key ctrl")
    assert parse_dsl_line("release_key ctrl") == ActionCommand(
        "release_key", {"key": "control"}, raw="release_key ctrl"
    )
    assert parse_dsl_line("hold shift") == ActionCommand("hold_key", {"key": "shift"}, raw="hold shift")
    assert parse_dsl_line("release alt") == ActionCommand("release_key", {"key": "option"}, raw="release alt")
    assert parse_dsl_line("按住 cmd") == ActionCommand("hold_key", {"key": "cmd"}, raw="按住 cmd")
    assert parse_dsl_line("松开 shift") == ActionCommand("release_key", {"key": "shift"}, raw="松开 shift")

    # Reject non-modifier keys, mouse, and multi-token garbage.
    assert parse_dsl_line("hold_key mouse") is None
    assert parse_dsl_line("hold mouse left") is None
    assert parse_dsl_line("hold_key a") is None
    assert parse_dsl_line("hold_key enter") is None
    assert parse_dsl_line("hold_key ctrl shift") is None
    assert parse_dsl_line("release_key") is None

    # Wire translation round-trips cleanly through commands.parse_line.
    h = parse_dsl_line("hold_key ctrl")
    r = parse_dsl_line("release_key ctrl")
    assert h is not None and r is not None
    w_h = dsl_to_stardive_line(h, 1000, 1000)
    w_r = dsl_to_stardive_line(r, 1000, 1000)
    assert w_h == "hold control"
    assert w_r == "release control"
    assert parse_line(w_h, width=1000, height=1000).verb == "hold"
    assert parse_line(w_r, width=1000, height=1000).verb == "release"


def test_on_demand_prompt_slimming():
    import asyncio
    from freefall.config import Config
    from freefall.live.qwen_direct import QwenDirectLiveAgent
    from freefall.server.session import Session
    from freefall.stardive.context import DEFAULT_SYSTEM_PROMPT
    from freefall.ui_surface import CAP_UI_SURFACE

    # Default prompt trims redundant overlay verbs that pollute canvas drawing while exposing hold_key/release_key.
    assert "- hold_key MOD" in DEFAULT_SYSTEM_PROMPT
    assert "- release_key MOD" in DEFAULT_SYSTEM_PROMPT
    for noisy in ("- draw_ink ", "- draw_arrow ", "- draw_line "):
        assert noisy not in DEFAULT_SYSTEM_PROMPT

    class _NoopWS:
        async def send(self, text: str) -> None:
            return None

    class _NoopAdapter:
        arch = "realtime"
        model = "test"

        async def open(self, system_prompt: str) -> None:
            return None

        async def close(self) -> None:
            return None

    async def run():
        s = Session(Config(stt="none"), _NoopWS())
        s.mode = "drive"
        s.capture_mode = "screen"
        s.capabilities = {CAP_UI_SURFACE}

        agent = QwenDirectLiveAgent(s, spec="qwen-direct:test", adapter=_NoopAdapter(), db_path=":memory:")
        try:
            # Ordinary desktop prompt omits bloated ui JSON, vfs_patch, and callout instructions.
            ordinary = agent._effective_base_prompt(user_hint="点击保存按钮并关闭弹窗")
            assert "vfs_patch" not in ordinary
            assert '"preset":"countdown"' not in ordinary
            assert "callout X Y" not in ordinary

            # Timer/widget intent activates ui JSON rule on-demand.
            timer_p = agent._effective_base_prompt(user_hint="帮我设一个 10 秒倒计时")
            assert '"preset":"countdown"' in timer_p
            assert "vfs_patch" not in timer_p

            # Notes/draft intent activates VFS rule on-demand.
            notes_p = agent._effective_base_prompt(user_hint="把要点记到草稿笔记里")
            assert "vfs_patch" in notes_p
            assert '"preset":"countdown"' not in notes_p
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("platform", ["windows", "macos"])
@pytest.mark.parametrize("channel", ["voice", "text"])
@pytest.mark.parametrize(
    "case,expected",
    [
        ("end", ["release shift", "release control"]),
        ("close", ["release shift", "release control"]),
        ("partial", ["release shift"]),
        ("late_held", ["release shift"]),
        ("preexisting", ["release shift"]),
        ("held_at_send", ["release shift"]),
        ("client_noop", ["release shift"]),
        ("unknown_delivery", ["release shift"]),
        ("held_again", ["release shift"]),
        ("report_gap", []),
        ("no_initial_state", ["release shift"]),
        ("switched_during_release", ["release shift"]),
        ("unverified", []),
        ("detached_close", []),
        ("stopping", []),
        ("changed_before_send", []),
        ("ended_before_send", []),
        ("paused_before_send", []),
        ("cleared_before_send", []),
    ],
)
def test_only_release_this_turns_acknowledged_modifiers(monkeypatch, platform, channel, case, expected):
    import asyncio
    import json
    import time
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from brain_host import as_brain_host
    from freefall.config import Config
    from freefall.live.qwen_direct import QwenDirectLiveAgent
    from freefall.server.session import Session
    from freefall.types import Frame

    as_brain_host(monkeypatch, platform)

    async def run():
        sent = []
        held = ["control"] if case == "preexisting" else []

        class Client:
            async def send(self, raw):
                event = json.loads(raw)
                if case == "held_at_send" and event["type"] == "computer.label.updated" and not held:
                    held.append("control")
                    await s.receive(json.dumps({"type": "client.state", "data": {"held": held}}))
                if event["type"] != "computer.commands":
                    return
                (item,) = event["data"]["cmds"]
                sent.append(item["line"])
                verb, key = item["line"].split()
                if verb == "hold" and key not in held:
                    held.append(key)
                if verb == "release":
                    held.remove(key)
                    if case == "late_held":
                        s.held.add("control")
                    if case == "switched_during_release":
                        agent._interrupt_seq += 1
                result = {"cmd_id": item["cmd_id"], "ok": True, "at": s.clock.now(), "observed": {"via": "hid-events"}}
                if item["line"] == "hold control":
                    if case == "client_noop":
                        result["observed"] = {"via": "noop"}
                    elif case == "unknown_delivery":
                        result.pop("observed")
                await s.receive(json.dumps({"type": "computer.command.results", "data": {"results": [result]}}))
                await s.receive(json.dumps({"type": "client.state", "data": {"held": held}}))

        s = Session(Config(provider="fake", decider="fake", stt="none"), Client())
        s.owner, s.owner_proof = True, "fixture"
        s.mode, s.modes = "drive", {"drive"}
        s.platform = platform
        s.capabilities = {"seed.direct"}
        frame = s.ring.push(Frame(b"", 1000, 1000, s.clock.now(), meta={"meta_received": True, "display": 1}))
        agent = QwenDirectLiveAgent(s, adapter=SimpleNamespace(close=AsyncMock()), db_path=":memory:", native_vad=False)
        agent._active_turn = asyncio.current_task()
        if channel == "text":
            s._qwen_text_agent, s.job = agent, asyncio.current_task()
        else:
            s.live = agent
        try:
            if case != "no_initial_state":
                await s.receive(json.dumps({"type": "client.state", "data": {"held": held}}))
            for key in ("control", "shift"):
                cmd = parse_dsl_line("hold_key " + key)
                assert await agent._dispatch_dsl(cmd, frame, time.monotonic()) == ("held", "continue")
            # The page-progress check needs to see even a modifier we did not acquire.
            assert agent._held_keys == ["control", "shift"]
            if case in ("held_again", "report_gap"):
                interrupted = {"held": ["shift"]} if case == "held_again" else {}
                await s.receive(json.dumps({"type": "client.state", "data": interrupted}))
                await s.receive(json.dumps({"type": "client.state", "data": {"held": held}}))
            if case == "partial":
                await s.receive(json.dumps({"type": "client.state", "data": {"held": ["shift"]}}))
            elif case == "late_held":
                # The first release can race a late state update for the second modifier.
                s.held.discard("control")
            elif case == "detached_close":
                s.live = s._qwen_text_agent = None
            elif case == "unverified":
                s.state.pop("held", None)
            elif case == "stopping":
                s.stopping = True
            elif case.endswith("_before_send"):
                fresh = s.fresh

                async def replace_turn():
                    await fresh()
                    if case == "changed_before_send":
                        agent._interrupt_seq += 1
                    elif case == "cleared_before_send":
                        s.held.clear()
                    else:
                        await s.label("Listening" if case == "ended_before_send" else "Paused")

                s.fresh = replace_turn
            if case in ("close", "detached_close"):
                await agent.close()
            else:
                await agent._release_held_keys()
                await agent._release_held_keys()
            assert sent == ["hold control", "hold shift", *expected]
            assert not agent._held_keys
        finally:
            s.job = s.live = s._qwen_text_agent = None
            agent._active_turn = None
            if not agent._closed:
                await agent.close()
            await s.close()

    asyncio.run(run())


def test_two_point_drag_steps_scale_with_distance():
    from freefall.act.events import HeldState, plan_events
    from freefall.act.mapping import Mapping
    from freefall.commands import parse_line

    m = Mapping(1000, 1000, 0.0, 0.0, 1000.0, 1000.0, 1)
    short_evs = plan_events(parse_line("drag 0 0 100 100", width=1000, height=1000), m, HeldState())
    assert sum(1 for e in short_evs if e.kind == "mouse_drag") == 8
    assert any(e.kind == "sleep" and e.ms == 12 for e in short_evs)

    med_evs = plan_events(parse_line("drag 0 500 600 500", width=1000, height=1000), m, HeldState())
    assert sum(1 for e in med_evs if e.kind == "mouse_drag") == 25
    assert any(e.kind == "sleep" and e.ms == 8 for e in med_evs)

    long_evs = plan_events(parse_line("drag 0 0 999 999", width=1000, height=1000), m, HeldState())
    assert sum(1 for e in long_evs if e.kind == "mouse_drag") == 32
    assert any(e.kind == "sleep" and e.ms == 8 for e in long_evs)
