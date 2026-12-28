"""Mac press failures must close a whole write request, not just one DSL line."""

import asyncio
import time

import brain_host
import pytest

from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.dispatch import _uncertain_press_receipt
from freefall.stardive.dsl import parse_dsl_line
from test_stardive_gate_convergence import _FakeMacWS, _ScriptedAdapter, _jpeg, _make_mac_session, _push_frame


@pytest.mark.parametrize(
    "receipt,uncertain",
    [
        (None, True),
        ({"ok": False, "error": "press_unverified"}, True),
        ({"ok": False, "observed": {"via": "ax-press", "posted": "0"}}, True),
        ({"ok": False, "error": "stale_target", "observed": {"via": "none", "posted": "0"}}, False),
        ({"ok": False, "error": "local_ax_guard_confirm", "observed": {"via": "none", "posted": "0"}}, False),
        ({"ok": False, "error": "press_unverified", "observed": {"via": "ax-confirm"}}, False),
        ({"ok": False, "observed": {"via": "ax-press", "ax_action": "AXPressMenu"}}, False),
        ({"ok": True, "observed": {"via": "ax-press"}}, False),
        ({"ok": True, "observed": {"via": "ax-press", "ax_code": "0", "ax_result": "success"}}, False),
        ({"ok": True, "observed": {"via": "ax-press", "ax_code": "-25204"}}, True),
        ({"ok": True, "observed": {"via": "ax-press", "ax_result": "cannot_complete"}}, True),
    ],
)
def test_press_classification(receipt, uncertain):
    assert _uncertain_press_receipt(receipt) is uncertain


def mac_client(monkeypatch, on_cmd):
    brain_host.as_brain_host(monkeypatch, "macos")
    holder = []
    ws = _FakeMacWS(holder, on_command=on_cmd)
    s = _make_mac_session(ws)
    holder.append(s)
    s.displays = {1: {"id": 1, "origin": [0, 0], "width_pt": 640, "height_pt": 400, "scale": 1}}
    s.pointer_trail.record_pointer(320.0, 200.0, ts=time.monotonic(), from_client_state=True)
    agent = s.live = QwenDirectLiveAgent(s, adapter=_ScriptedAdapter([]), heartbeat_s=0.05, db_path=":memory:")
    f = _push_frame(s, 1, 640, 400, _jpeg(640, 400, (20, 20, 20)))
    return ws, s, agent, f


@pytest.mark.parametrize("fast", [False, True])
@pytest.mark.parametrize("fault", ["cannot_complete", "missing", "cancelled", "contradiction", "false_preflight"])
def test_unknown_press_blocks_changed_coordinates_key_and_fast_lane_until_new_request(monkeypatch, fast, fault):
    async def run():
        effects = []

        def on_cmd(ws, s, item):
            effects.append(item["cmd_id"])
            if fault == "cancelled":
                raise asyncio.CancelledError()
            observed = {"via": "ax-press", "ax_code": "-25204", "posted": "0"}
            reply = {"ok": False, "error": "press_unverified", "observed": observed}
            if fault == "contradiction":
                reply = {"ok": True, "observed": observed}
            if fault == "false_preflight":
                reply["error"] = "stale_target"
            s.resolve(item["cmd_id"], None if fault == "missing" else reply)

        ws, s, agent, frame = mac_client(monkeypatch, on_cmd)

        async def dispatch(line, source, **options):
            return await agent._dispatch_dsl(parse_dsl_line(line), source, time.monotonic(), **options)

        try:
            first = (
                agent._try_local_fast_lane("点一下", text_input=True, pointer=(320, 200))
                if fast
                else dispatch("click 500 500", frame)
            )
            if fault == "cancelled":
                with pytest.raises(asyncio.CancelledError):
                    await first
            elif fast:
                assert await first
            else:
                assert (await first)[1] == "failed"
            assert len(effects) == 1 and not s.action_times
            # Late ACK, new frame, inspect and clearing the feedback string do not reopen writes.
            s.resolve(effects[0], {"ok": True, "at": 2.0})
            fresh = _push_frame(s, 2, 640, 400, _jpeg(640, 400, (40, 40, 40)))
            agent._replay_lock.clear_unconfirmed()
            assert (await dispatch("inspect", fresh))[1] == "inspect"
            for line in ("click 501 500", "key Enter", "type next"):
                assert await dispatch(line, fresh) == ("effect_unknown", "failed")
            assert await dispatch("click 501 500", fresh, confirm_token="old") == ("effect_unknown", "failed")
            assert await agent._try_local_fast_lane("点一下", text_input=True, pointer=(320, 200))
            assert len(ws.commands) == len(effects) == 1
            assert not ws.confirm_requests
            # A genuinely new user turn owns its own replay state.
            ws.on_command = lambda ws, session, item: session.resolve(item["cmd_id"], {"ok": True})
            await agent.run_text_once("点一下", pointer=(320, 200))
            assert len(ws.commands) == 2 and ws.commands[0]["cmd_id"] != ws.commands[1]["cmd_id"]
        finally:
            await agent.close()

    asyncio.run(run())


def test_no_ack_stops_dependent_lines_in_the_same_direct_request(monkeypatch):
    async def run():
        ws, s, agent, frame = mac_client(monkeypatch, lambda ws, session, cmd: session.resolve(cmd["cmd_id"], None))
        try:
            brain = s.brain(direct=True)
            await brain.raw(["click 120 80", "click 121 80", "press tab"], frame=frame)
            assert brain.executor.press_uncertain
            assert [c["line"] for c in ws.commands] == ["click 120 80"]
        finally:
            await agent.close()

    asyncio.run(run())


def test_same_sink_cannot_send_a_new_write_after_lost_click(monkeypatch):
    from freefall.brain.loop import Brain
    from freefall.commands import parse_line
    from freefall.server.dispatch import WireSink

    async def run():
        ws, s, agent, frame = mac_client(monkeypatch, lambda ws, session, item: session.resolve(item["cmd_id"], None))
        try:
            sink = WireSink(s)
            s.cmd_id = "attempt-1"
            first = await sink.execute(parse_line("click 320 200", width=640, height=400), frame)
            assert first.press_uncertain and first.error == "no acknowledgement"
            assert not Brain._command_not_dispatched(first, None)
            for line in ('open "Safari"', "press tab", "click 321 200"):
                next_action = await sink.execute(parse_line(line, width=640, height=400), frame)
                assert next_action.press_uncertain and next_action.error == "effect_unknown"
            assert len(ws.commands) == 1
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("verb", ["el_focus", "el_type"])
def test_field_fallback_can_attempt_press_but_ax_only_cannot(verb):
    from types import SimpleNamespace

    from freefall.commands import Command
    from freefall.server.dispatch import _may_press

    cmd = Command(verb, {}, "field")
    s = SimpleNamespace(mode="background", platform="macos")
    assert _may_press(cmd, {}, s)
    assert not _may_press(cmd, {"ax_only": True}, s)
    assert not _uncertain_press_receipt({"ok": False, "error": "ax_focus_failed", "observed": {"via": "none"}})
    s.mode = "drive"
    assert not _may_press(cmd, {}, s)
    s.mode = "background"
    s.platform = "windows"
    assert not _may_press(cmd, {}, s)


@pytest.mark.parametrize("text", ["嗯？", "嗯嗯嗯", "啊", "uh", "Um!", "hm...", "[BLANK_AUDIO]"])
def test_backchannel_does_not_authorize_another_seed_request(text):
    from freefall.audio.utterance import has_request_words
    from freefall.live.seed_realtime import _ASR, _Replies

    r = _Replies()
    r.require_input = True
    assert not has_request_words(text)
    assert not r.input_boundary({"type": _ASR + "completed", "transcript": text, "event_id": "e1", "item_id": "i1"})
    assert r.trigger != "speech"
    assert r.input_boundary(
        {"type": _ASR + "completed", "transcript": "嗯，点下一项", "event_id": "e2", "item_id": "i2"}
    )
    assert r.trigger == "speech"
