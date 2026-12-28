"""An uncertain macOS press outlives a tool call, only for its user request."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from freefall.live.agent import LiveAgent
from freefall.live.base import LiveEvent
from freefall.live.seed_agent import current_action
from freefall.live.seed_realtime import _ASR
from brain_host import as_brain_host
from test_seed_control import desktop
from test_seed_stream import until


@pytest.mark.parametrize("missing", [False, True])
def test_uncertain_click_blocks_before_tool_reply_through_continuation(monkeypatch, missing):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with desktop(monkeypatch, "background", capabilities={"seed.direct"}, platform="macos") as d:
            agent = d.s.live
            original_reply = agent._reply
            blocked, release = asyncio.Event(), asyncio.Event()
            captured = []
            original_act = d.s.live_act

            async def capture(*args, **kwargs):
                captured.append(replace(current_action.get()))
                return await original_act(*args, **kwargs)

            async def hold_reply(ev, result):
                if ev.call_id == "first":
                    blocked.set()
                    await release.wait()
                return await original_reply(ev, result)

            monkeypatch.setattr(d.s, "live_act", capture)
            monkeypatch.setattr(agent, "_reply", hold_reply)
            start = AsyncMock(side_effect=ValueError("unexpected delegation"))
            monkeypatch.setattr(d.s, "start", start)
            d.ack = False
            d.call("first", "cua_run_code", view=1, code='cua.click(400,400); cua.press("enter");')
            await until(lambda: d.commands)
            result = (
                None
                if missing
                else {
                    "ok": False,
                    "error": "press_unverified",
                    "observed": {"via": "ax-press", "posted": "0"},
                }
            )
            d.s.resolve(d.commands[0]["cmd_id"], result)
            d.ack = True
            try:
                await until(blocked.is_set)
                # The command lock is already free; the model result has not been sent yet.
                assert not (await agent.tool_act(view=1, line="press tab"))["ok"]
                assert not (await agent.tool_task("delegate", "合成任务"))["ok"]
                start.assert_not_awaited()
                assert len(d.commands) == 1
            finally:
                release.set()
            assert not (await d.result("first"))["ok"]
            d.peer.push("response.created", response_id="more")
            d.call("inspect", "inspect", rid="more")
            assert (await d.result("inspect"))["ok"]
            d.call("different", rid="more", view=1, line="click 80 60")
            assert not (await d.result("different"))["ok"]
            d.call("delegate", "task", rid="more", op="delegate", text="合成任务")
            assert not (await d.result("delegate"))["ok"]
            start.assert_not_awaited()
            assert len(d.commands) == 1

            d.peer.push(_ASR + "completed", transcript="按制表键")
            d.peer.push("response.created", response_id="new")
            d.call("ready", "inspect", rid="new")
            assert (await d.result("ready"))["ok"]
            captured[0].mark_press_uncertain()  # A late result belongs to the previous request.
            d.call("fresh", rid="new", view=1, line="press tab")
            assert (await d.result("fresh"))["ok"]
            assert len(d.commands) == 2 and d.commands[-1]["line"] == "press tab"

    asyncio.run(run())


def test_seed_preflight_and_duplicate_suppression_do_not_mark_an_uncertain_press(monkeypatch):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with desktop(monkeypatch, "background", capabilities={"seed.direct"}, platform="macos") as d:
            d.call("invalid", view=99, line="click 20 20")
            assert not (await d.result("invalid"))["ok"] and not d.commands
            d.call("accepted", view=1, line="click 20 20")
            assert (await d.result("accepted"))["ok"]
            d.call("duplicate", view=1, line="click 20 20")
            assert (await d.result("duplicate"))["not_repeated"]
            d.call("other", view=1, line="click 80 60")
            assert (await d.result("other"))["ok"]
            assert [cmd["line"] for cmd in d.commands] == ["click 20 20 left", "click 80 60 left"]

    asyncio.run(run())


def test_live_press_guard_requires_fresh_speech_and_ignores_stale_callback():
    async def run():
        from test_live import local_session

        session, _ = local_session()
        agent = LiveAgent(session, SimpleNamespace(), None, None)
        session.live = agent
        session.live_act = AsyncMock(return_value=["press tab (ok)"])
        session.start = AsyncMock(side_effect=ValueError("unexpected delegation"))
        try:
            await agent._on_event(LiveEvent("activity", active=True))
            mark = agent.press_uncertain_callback()
            mark()
            for event in (
                LiveEvent("transcript_in", final=True, text="上一次录音的迟到文字"),
                LiveEvent("response_started"),
                LiveEvent("activity", active=True),
                LiveEvent("transcript_in", final=True, text="[BLANK_AUDIO]"),
                LiveEvent("transcript_in", final=True, text="嗯"),
                LiveEvent("activity", active=True),
                LiveEvent("transcript_in", final=True, text="停止"),
            ):
                await agent._on_event(event)
                assert not (await agent.tool_act("press tab"))["ok"]
            assert not (await agent.tool_task("delegate", "合成任务"))["ok"]
            session.start.assert_not_awaited()
            session.live_act.assert_not_awaited()

            await agent._on_event(LiveEvent("activity", active=True))
            await agent._on_event(LiveEvent("transcript_in", final=True, text="按制表键"))
            mark()
            assert (await agent.tool_act("press tab"))["ok"]
            session.live_act.assert_awaited_once_with(["press tab"])
        finally:
            session.live = None
            await session.close()

    asyncio.run(run())


def test_seed_delegated_planner_press_blocks_parent_until_new_speech(monkeypatch):
    from freefall.providers.fake import FakeProvider

    as_brain_host(monkeypatch, "macos")

    async def run():
        async with desktop(monkeypatch, "background", capabilities={"seed.direct"}, platform="macos") as d:
            original_start = d.s.start
            callbacks = []

            async def start(text, *, user, on_uncertain_press):
                assert user is False
                callbacks.append(on_uncertain_press)
                return await original_start(
                    text, user=user, provider="fake:scripted", on_uncertain_press=on_uncertain_press
                )

            monkeypatch.setattr(d.s, "start", start)
            monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: FakeProvider(script="click 20 20\n"))
            d.ack = False
            d.call("delegate", "task", op="delegate", text="合成任务")
            await until(lambda: d.commands)
            d.s.resolve(
                d.commands[0]["cmd_id"], {"ok": False, "error": "press_unverified", "observed": {"via": "ax-press"}}
            )
            d.ack = True
            assert not (await d.result("delegate"))["ok"]
            d.peer.push("response.created", response_id="more")
            d.call("claim", "say", rid="more", text="已完成")
            assert (await d.result("claim"))["error"] == "action_result_unconfirmed"
            d.call("inspect", "inspect", rid="more")
            assert (await d.result("inspect"))["ok"]
            d.call("other", rid="more", view=1, line="press tab")
            assert not (await d.result("other"))["ok"]
            d.call("retry", "task", rid="more", op="delegate", text="再试一次")
            assert not (await d.result("retry"))["ok"]
            assert len(callbacks) == len(d.commands) == 1
            d.peer.push(_ASR + "completed", transcript="按制表键")
            d.peer.push("response.created", response_id="new")
            d.call("ready", "inspect", rid="new")
            assert (await d.result("ready"))["ok"]
            callbacks[0]()
            d.call("fresh", rid="new", view=1, line="press tab")
            assert (await d.result("fresh"))["ok"]
            assert len(d.commands) == 2 and d.commands[-1]["line"] == "press tab"

    asyncio.run(run())


def test_live_delegated_press_stops_parent_actions(monkeypatch):
    from test_live_delegate_note import delegated

    as_brain_host(monkeypatch, "macos")

    async def run():
        session, agent, _, _, watcher, sent = await delegated(monkeypatch, "click 20 20\n")
        try:
            await asyncio.wait_for(sent.wait(), 2)
            session.resolve(session.cmd_id, {"ok": False, "error": "press_unverified", "observed": {"via": "ax-press"}})
            await asyncio.wait_for(watcher, 2)
            session.live_act = AsyncMock(return_value=["press tab (ok)"])
            assert not (await agent.tool_act("press tab"))["ok"]
            session.live_act.assert_not_awaited()
            await agent._on_event(LiveEvent("activity", active=True))
            await agent._on_event(LiveEvent("transcript_in", final=True, text="按制表键"))
            assert (await agent.tool_act("press tab"))["ok"]
        finally:
            await session.close()

    asyncio.run(run())
