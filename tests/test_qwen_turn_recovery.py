"""Client-visible live turn failures, confirmation cancellation and manual mute."""

import asyncio
import json

import pytest

import brain_host
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.stardive.audio import VADUtterance
from test_qwen_direct_session import _StubAdapter
from test_qwen_live_control import Client


class _Client(Client):
    def __init__(self, platform="macos"):
        super().__init__("frozen")
        self.session.owner = True
        self.session.platform = platform
        if platform == "macos":
            self.session.capabilities.add("seed.direct")
        self.events = []
        self.off = asyncio.Event()
        self.confirm = False

    async def send(self, raw):
        msg = json.loads(raw)
        self.events.append(msg)
        if self.confirm and msg["type"] == "computer.commands":
            (cmd,) = msg["data"]["cmds"]
            assert cmd["confirm_handoff"] and not cmd.get("confirm_token")
            self.commands.append(cmd["line"])
            await self.emit(
                "computer.command.results",
                results=[
                    {
                        "cmd_id": cmd["cmd_id"],
                        "ok": False,
                        "error": "local_ax_guard_confirm",
                        "observed": {
                            "via": "none",
                            "posted": "0",
                            "confirm_token": "cfm_test",
                            "confirm_summary": "确认示例",
                        },
                    }
                ],
            )
            return
        if msg["type"] == "live.state" and not msg["data"]["on"] and not msg["data"].get("task_active"):
            self.off.set()
        await super().send(raw)

    async def emit(self, kind, **data):
        await self.session.receive(json.dumps({"type": kind, "data": data}))

    async def turn(self, text, *, spoken=False):
        a = self.session.live
        previous = a.turn
        if spoken:
            a._queue.put_nowait(("utterance", (bytes(640), False, 1, None, None, a._capture_authority(), text)))
        else:
            await self.emit("input.text.append", text=text)
        async with asyncio.timeout(2):
            while a.turn is previous:
                await asyncio.sleep(0)
            await a.turn

    def data(self, kind):
        return [msg["data"] for msg in self.events if msg["type"] == kind]


@pytest.mark.parametrize("platform", ["macos", "windows"])
@pytest.mark.parametrize("source", ["text", "speech", "model", "mic_off"])
def test_takeover_frame_wait_timeout_stops_just_one_turn(monkeypatch, platform, source):
    brain_host.as_brain_host(monkeypatch, platform)

    async def run():
        client = _Client(platform)
        s = client.session
        adapter = _StubAdapter(["key left\n"] if source == "model" else [])
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:")
        if source == "mic_off":
            s._qwen_text_agent = agent
        else:
            s.live = agent
            await agent.start()
        try:
            client.frame(1)
            await client.emit("computer.input.nack", scope="user-input", cmd_ids=[], released=[])
            with monkeypatch.context() as patch:
                # Expire the real Session.fresh predicate without sleeping through its whole timeout.
                async def expire(predicate, timeout):
                    assert timeout == 5 and not predicate(s.ring.newest())
                    return None

                patch.setattr(s.ring, "wait_for", expire)
                if source == "mic_off":
                    await agent.run_text_once("向下滚动")
                else:
                    await client.turn("执行示例" if source == "model" else "向下滚动", spoken=source == "speech")
            assert not client.commands and not s.acting and not s.pending
            assert s.fresh_after is not None and s.status == "Listening"
            assert agent.stats["last_error"] == "no_frame"
            if source == "mic_off":
                # A task-only Windows host returns when it sees Working -> Listening.
                # The error must reach the caller before it can finish that request.
                events = [
                    (msg["type"], msg["data"].get("label", msg["data"].get("code")))
                    for msg in client.events
                    if msg["type"] in ("computer.label.updated", "error")
                ]
                assert events[-3:] == [
                    ("computer.label.updated", "Working"),
                    ("error", "task"),
                    ("computer.label.updated", "Listening"),
                ]
                assert "新画面" in client.data("error")[-1]["message"]
                assert not client.data("say")
            else:
                assert "新画面" in (client.answers[-1] if source == "speech" else client.data("say")[-1]["text"])
            assert len(adapter.turn_texts) == int(source == "model")
            client.frame(2)
            if source == "mic_off":
                await agent.run_text_once("向下滚动")
            else:
                assert not agent._worker.done()
                await client.turn("向下滚动")
            assert len(client.commands) == 1 and client.commands[0].startswith("scroll ")
            assert s.fresh_after is None and not s.acting and not s.pending
        finally:
            await agent.close()

    asyncio.run(run())


def test_hold_during_post_takeover_wait_cannot_release_stale_input(monkeypatch):
    from test_frame_hold_recovery import frame_wait

    async def run():
        client = _Client()
        s = client.session
        a = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter([]), db_path=":memory:")
        await a.start()
        try:
            client.frame(1)
            await client.emit("computer.input.nack", scope="user-input")
            waiting = frame_wait(monkeypatch, s)
            await client.emit("input.text.append", text="向下滚动")
            await asyncio.wait_for(waiting.wait(), 2)
            await client.emit("client.state", frames_held="paused")
            await client.emit("client.state")
            client.frame(2)
            await asyncio.wait_for(a.turn, 2)
            assert a.stats["last_error"] == "frame_held"
            assert not client.commands and not a._worker.done() and not s.acting
        finally:
            await a.close()

    asyncio.run(run())


def test_unexpected_worker_exit_ends_its_own_stream(monkeypatch):
    async def run():
        client = _Client()
        s = client.session
        agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter([]), db_path=":memory:")

        async def fail(*args, **kwargs):
            raise RuntimeError("private fixture")

        monkeypatch.setattr(agent, "_run_utterance", fail)
        await agent.start()
        try:
            await client.emit("input.text.append", text="示例")
            await asyncio.wait_for(client.off.wait(), 2)
            assert s.live is None and agent._worker.done() and s.status == "Paused"
            assert client.states[-1]["error"] and "private fixture" not in client.states[-1]["error"]
            assert not agent.submit_text("新的请求")
            assert agent._queue.empty() and not client.commands
        finally:
            await agent.close()

    asyncio.run(run())


def test_failed_worker_cannot_accept_text_or_retire_replacement():
    async def run():
        client = _Client()
        s = client.session
        old = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter([]), db_path=":memory:")
        replacement = QwenDirectLiveAgent(s, adapter=_StubAdapter([]), db_path=":memory:")
        await old.start()
        try:
            async with s._hold_mode_change():
                old._worker.cancel()
                await asyncio.gather(old._worker, return_exceptions=True)
                await client.emit("input.text.append", text="测试")
                assert not client.commands and not s.job and old._queue.empty()
                assert client.data("error")[-1]["code"] == "task"
                # The old disconnect is still waiting for the session lock.
                disconnects = list(old._bg_tasks)
                assert disconnects
                s.live = replacement
                await replacement.start()
            await asyncio.wait_for(asyncio.gather(*disconnects), 2)
            assert s.live is replacement and not replacement._worker.done()
            assert not client.states
        finally:
            await old.close()
            await replacement.close()

    asyncio.run(run())


@pytest.mark.parametrize("source", ["text", "speech", "model", "mic_off"])
def test_confirm_cancel_is_not_a_completed_user_task(monkeypatch, source):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        client = _Client()
        client.confirm = True
        s = client.session
        adapter = _StubAdapter(["key enter\n", "confirm_deny\n"])
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:")
        if source == "mic_off":
            s._qwen_text_agent = agent
        else:
            s.live = agent
            await agent.start()
        outcomes = []

        def trace(**event):
            if event["ev"] == "turn_end":
                outcomes.append(event["outcome"])

        monkeypatch.setattr(agent, "_emit_diag_trace", trace)

        try:
            client.frame(1)
            if source == "mic_off":
                await agent.run_text_once("处理示例")
            else:
                await client.turn("处理示例")
            assert agent._pending_confirm is not None
            if source == "mic_off":

                async def unexpected_dial(*args):
                    pytest.fail("A local refusal should not require a model connection")

                monkeypatch.setattr(adapter, "open", unexpected_dial)
                await agent.run_text_once("取消")
            else:
                await client.turn("" if source == "model" else "取消", spoken=source != "text")
            assert agent._pending_confirm is None and not agent._checkpoint_paused
            assert client.commands == ["press return"]
            assert not client.data("task.updated")
            assert outcomes == ["asked", "cancelled"]
            assert not agent.context.active_primary_goal_text
            assert agent.context.primary_goal is None or agent.context.primary_goal.text == "处理示例"
            assert "已取消" in (client.answers[-1] if source in ("speech", "model") else client.data("say")[-1]["text"])
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("action", ["stop", "mute", "idle_pause"])
@pytest.mark.parametrize("spoken", [False, True])
def test_windows_mute_before_first_task_update(action, spoken):
    async def run():
        second_step, resume = asyncio.Event(), asyncio.Event()

        class Adapter(_StubAdapter):
            async def stream_turn(self, **kwargs):
                if self.turn_texts:
                    second_step.set()
                    await resume.wait()
                async for chunk in super().stream_turn(**kwargs):
                    yield chunk

        client = _Client("windows")
        s = client.session
        agent = s.live = QwenDirectLiveAgent(
            s, adapter=Adapter(["note 示例第一步\n", "done 示例完成\n"]), db_path=":memory:"
        )
        await agent.start()
        try:
            client.frame(1)
            if spoken:
                agent._enqueue_utterance(VADUtterance(bytes(6400), 0, 200, 200), 1)
            else:
                await client.emit("input.text.append", text="分两步处理示例")
            await asyncio.wait_for(second_step.wait(), 2)
            assert s.status == "Working" and agent.is_running_task() and not client.data("task.updated")
            if action == "idle_pause":
                await client.emit("input.audio.end", discard=True)
            # The Windows client omits keep_task when it is false.
            keep = action != "stop"
            await client.emit("live.stop", **({"keep_task": True} if keep else {}))
            assert agent.audio_paused == keep
            if keep:
                assert client.states[-1]["task_active"] and s.live is agent
            resume.set()
            await asyncio.wait_for(client.off.wait(), 2)
            assert s.live is None and agent.turn.cancelled() == (not keep)
            assert any(e["data"].get("text") == "示例完成" for e in client.events) == keep
        finally:
            resume.set()
            await agent.close()

    asyncio.run(run())
