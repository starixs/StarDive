"""Deterministic engine races and desktop evidence with no server or external process."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest

from freefall.stardive.agent_os.context_view import ContextViewBuilder
from freefall.stardive.agent_os.conversation import ConversationCoordinator
from freefall.stardive.agent_os.models import EvidenceState, TaskRecord
from freefall.stardive.agent_os.store import AgentOSStore
from freefall.stardive.engines import codex


@pytest.fixture
def coord():
    store = AgentOSStore()
    try:
        yield ConversationCoordinator(store)
    finally:
        store.close()


class Peer:
    def __init__(self, delay=""):
        self.delay = delay
        self.ready = asyncio.Event()
        self.release = asyncio.Event()
        self.queue = asyncio.Queue()
        self.requests = []
        self.closes = 0
        self.bridge = None

    async def start(self):
        if self.delay == "opening":
            self.ready.set()
            await self.release.wait()

    def subscribe(self, thread_id):
        return self.queue

    async def request(self, method, params, *, timeout):
        self.requests.append(method)
        if method == "turn/start":
            self.ready.set()
        if method == self.delay:
            self.ready.set()
            await self.release.wait()
        if method == "thread/start":
            return {"thread": {"id": "thread"}}
        if method == "turn/start":
            return {"turn": {"id": "turn"}}
        return {}

    def finish(self, **overrides):
        turn = {"id": "turn", "status": "completed", **overrides}
        self.queue.put_nowait({"method": "turn/completed", "params": {"turn": turn}})
        self.queue.put_nowait(None)

    async def close(self):
        self.closes += 1


def _view(coord, task):
    return ContextViewBuilder(coord).build_slow_brain_view(task=task, raw_utterance=task.goal, intent_hint=task.goal)


def _queue(coord, run, goal="用 Codex 打开浏览器"):
    return coord.store.upsert_task(TaskRecord("T", None, goal, "queued", run_id=run, engine_kind="codex"))


@pytest.fixture
def hooks(monkeypatch):
    from freefall.stardive.engines.desktop_mcp import (
        DesktopActionResult,
        DesktopBridgeHooks,
        DesktopMcpBridge,
        DesktopObservation,
    )

    async def start(bridge):
        return "memory"

    async def observe(include_ax, include_image):
        return DesktopObservation(True, frame_seq=1, width=640, height=480, window_identity="test")

    async def execute(command, line, observation):
        return DesktopActionResult(True, "open_verified")

    monkeypatch.setattr(DesktopMcpBridge, "start", start)
    return DesktopBridgeHooks(observe, execute)


@pytest.mark.parametrize("delay", ["opening", "thread/start", "turn/start", ""])
@pytest.mark.parametrize("desktop", [False, True], ids=["files", "desktop"])
def test_late_run_cannot_take_or_close_its_successor(coord, tmp_path, request, delay, desktop):
    options = {"desktop_hooks": request.getfixturevalue("hooks")} if desktop else {}

    async def run():
        peers = {"old": Peer(delay), "current": Peer()}

        def factory(wd, desktop_bridge=None):
            peer = peers[wd.name]
            peer.bridge = desktop_bridge
            return peer

        engine = codex.CodexSlowBrainEngine(coord, client_factory=factory)
        jobs = {}
        for name, peer in peers.items():
            task = _queue(coord, name)
            jobs[name] = asyncio.create_task(
                engine.start_task(task, _view(coord, task), workdir=tmp_path / name, **options)
            )
            await asyncio.wait_for(peer.ready.wait(), 3)
        old, current = peers.values()
        old.release.set()
        old.finish()
        assert (await jobs["old"]).status == "interrupted"
        assert old.closes == 1 and current.closes == 0
        assert coord.store.get_task("T").run_id == "current"
        if desktop:
            assert old.bridge._closed and not current.bridge._closed
            assert engine.active_desktop_bridge("T") is current.bridge
        stale = replace(task, run_id="old")
        assert not await engine.steer_task(stale, "旧要求")
        assert not await engine.interrupt_task(stale)
        assert not engine.tool_gate.is_run_revoked("current")
        assert await engine.steer_task(task, "新要求")
        assert await engine.interrupt_task(task)
        current.finish()
        assert (await jobs["current"]).status == "interrupted"
        assert current.requests == [
            "thread/start",
            "turn/start",
            "turn/steer",
            "turn/interrupt",
            "thread/backgroundTerminals/clean",
        ]
        assert current.closes == 1
        if desktop:
            assert current.bridge._closed and engine.active_desktop_bridge("T") is None

    asyncio.run(run())


@pytest.mark.parametrize("field", ["task_id", "matter_id", "privacy_epoch"])
def test_foreign_view_cannot_start_a_task(coord, tmp_path, field):
    peer = Peer()
    peer.finish()
    engine = codex.CodexSlowBrainEngine(coord, client_factory=lambda wd: peer)
    task = _queue(coord, "one")
    view = replace(_view(coord, task), **{field: 42 if field == "privacy_epoch" else "foreign"})
    result = asyncio.run(engine.start_task(task, view, workdir=tmp_path))
    assert result.status == "interrupted" and not peer.requests


def test_stop_before_client_is_ready_revokes_bridge(coord, tmp_path, hooks):
    async def run():
        peer = Peer("opening")
        peer.finish()
        engine = codex.CodexSlowBrainEngine(coord, client_factory=lambda wd: peer)
        task = _queue(coord, "current")
        pending = asyncio.create_task(
            engine.start_task(task, _view(coord, task), workdir=tmp_path, desktop_hooks=hooks)
        )
        await asyncio.wait_for(peer.ready.wait(), 3)
        bridge = engine.active_desktop_bridge("T")
        assert bridge is not None
        assert not await engine.interrupt_task(replace(task, run_id="old"))
        assert not engine.tool_gate.is_run_revoked("current")
        assert await engine.interrupt_task(task)
        assert engine.tool_gate.is_run_revoked("current")
        peer.release.set()
        assert (await pending).status == "interrupted"
        assert not peer.requests and peer.closes == 1 and bridge._closed

    asyncio.run(run())


async def _act(bridge, key):
    observed = await bridge._call_tool("observe_screen", {"include_image": False})
    obs_id = json.loads(observed["content"][0]["text"])["observation_id"]
    if key:
        result = await bridge._call_tool(
            "act_desktop", {"observation_id": obs_id, "dsl_line": "open Safari", "action_key": key}
        )
        return json.loads(result["content"][0]["text"])


@pytest.mark.parametrize(
    "kind",
    [
        "verified",
        "progress",
        "observe",
        "dispatched",
        "later-error",
        "failed-call",
        "failed-command",
        "file",
        "mixed",
        "missing-id",
        "turn-error",
    ],
)
def test_only_a_verified_desktop_task_may_finish_without_files(coord, tmp_path, hooks, kind):
    from freefall.stardive.engines.desktop_mcp import DesktopActionResult

    async def run():
        peer = Peer()
        goal = {"file": "用 Codex 制作季度 PDF", "mixed": "用 Codex 打开浏览器并保存为 PDF"}.get(
            kind, "用 Codex 打开浏览器"
        )
        task = _queue(coord, "one", goal)
        progress = []
        replies = [
            DesktopActionResult(True, "dispatched" if kind == "dispatched" else "open_verified"),
            DesktopActionResult(False, "effect_unknown"),
        ]

        async def execute(*_):
            return replies.pop(0)

        engine = codex.CodexSlowBrainEngine(coord, client_factory=lambda wd: peer)
        job = asyncio.create_task(
            engine.start_task(
                task,
                _view(coord, task),
                workdir=tmp_path,
                desktop_hooks=replace(hooks, execute=execute),
                progress_callback=progress.append,
            )
        )
        await asyncio.wait_for(peer.ready.wait(), 3)
        bridge = engine.active_desktop_bridge("T")
        peer.queue.put_nowait({"method": "item/started", "params": {"turnId": "turn", "item": {"type": "mcpToolCall"}}})
        if kind != "progress":
            await _act(bridge, "" if kind == "observe" else "one")
        if kind == "later-error":
            await _act(bridge, "two")
        if kind in ("failed-call", "failed-command"):
            item = (
                {"type": "mcpToolCall", "status": "failed"}
                if kind == "failed-call"
                else {"type": "commandExecution", "status": "completed", "exitCode": 1}
            )
            peer.queue.put_nowait({"method": "item/completed", "params": {"turnId": "turn", "item": item}})
        peer.finish(**{"missing-id": {"id": None}, "turn-error": {"error": "failed"}}.get(kind, {}))
        result = await job
        assert progress and progress[0]["stage"] == "mcpToolCall"
        assert not result.artifacts and not coord.store.list_artifacts()
        assert coord.store.get_task("T").status == coord.store.get_engine_run("one").status == result.status
        assert (result.status == "completed") is (kind == "verified")
        assert (result.evidence_state == EvidenceState.VERIFIED) is (kind == "verified")
        assert result.desktop_verified is (kind == "verified")

    asyncio.run(run())


def test_cancel_during_client_start_releases_exactly_its_resources(coord, tmp_path, hooks):
    async def run():
        peer = Peer("opening")
        task = _queue(coord, "one")
        engine = codex.CodexSlowBrainEngine(coord, client_factory=lambda wd: peer)
        job = asyncio.create_task(engine.start_task(task, _view(coord, task), workdir=tmp_path, desktop_hooks=hooks))
        await asyncio.wait_for(peer.ready.wait(), 3)
        bridge = engine.active_desktop_bridge("T")
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        assert peer.closes == 1 and bridge._closed
        assert not peer.requests and engine.active_desktop_bridge("T") is None
        assert coord.store.get_engine_run("one").status == coord.store.get_task("T").status == "interrupted"
        assert tmp_path.resolve() not in codex._BUSY_WORKSPACES

    asyncio.run(run())


def test_outstanding_action_prevents_an_earlier_success_from_finishing(coord, tmp_path, hooks):
    async def run():
        peer = Peer()
        task = _queue(coord, "one")
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def execute(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                started.set()
                await release.wait()
            return await hooks.execute(*args)

        engine = codex.CodexSlowBrainEngine(coord, client_factory=lambda wd: peer)
        job = asyncio.create_task(
            engine.start_task(task, _view(coord, task), workdir=tmp_path, desktop_hooks=replace(hooks, execute=execute))
        )
        await asyncio.wait_for(peer.ready.wait(), 3)
        bridge = engine.active_desktop_bridge("T")
        assert (await _act(bridge, "one"))["ok"]
        pending = asyncio.create_task(_act(bridge, "two"))
        await asyncio.wait_for(started.wait(), 3)
        peer.finish()
        result = await job
        release.set()
        assert not (await pending)["ok"]
        assert result.status != "completed" and not result.desktop_verified
        assert not coord.store.list_artifacts() and coord.store.get_task("T").status != "completed"

    asyncio.run(run())


@pytest.mark.parametrize("field", ["target_generation", "target_id", "matter_id"])
def test_retargeted_task_is_not_rewritten_or_controlled(coord, tmp_path, field):
    async def run():
        task = _queue(coord, "one")
        peer = Peer()
        engine = codex.CodexSlowBrainEngine(coord, client_factory=lambda wd: peer)
        job = asyncio.create_task(engine.start_task(task, _view(coord, task), workdir=tmp_path))
        await asyncio.wait_for(peer.ready.wait(), 3)
        current = coord.store.get_task("T")
        successor = coord.store.upsert_task(replace(current, **{field: 2 if field == "target_generation" else "new"}))
        assert not await engine.steer_task(task, "旧要求")
        assert not await engine.interrupt_task(task)
        peer.finish()
        assert (await job).status == "interrupted"
        assert coord.store.get_task("T") == successor

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["desktop", "mixed", "mixed-invalid"])
def test_desktop_receipt_and_file_declaration_cannot_substitute_for_each_other(coord, tmp_path, hooks, mode):
    from deliverable_files import document_bytes

    async def run():
        peer = Peer("turn/start")
        goal = "用 Codex 打开浏览器" + ("" if mode == "desktop" else "并制作简报 PPT")
        task = _queue(coord, "one", goal)
        engine = codex.CodexSlowBrainEngine(coord, client_factory=lambda wd: peer)
        job = asyncio.create_task(engine.start_task(task, _view(coord, task), workdir=tmp_path, desktop_hooks=hooks))
        await asyncio.wait_for(peer.ready.wait(), 3)
        if mode != "desktop":
            assert (await _act(engine.active_desktop_bridge("T"), "open"))["ok"]
        (tmp_path / "deck.pptx").write_bytes(b"invalid" if mode == "mixed-invalid" else document_bytes(".pptx"))
        item = {"type": "artifactDelivered", "path": "deck.pptx"}
        peer.queue.put_nowait({"method": "item/completed", "params": {"turnId": "turn", "item": item}})
        peer.finish()
        peer.release.set()
        result = await job
        assert (result.status == "completed") is (mode == "mixed")
        assert not result.desktop_verified
        assert len(result.artifacts) == len(coord.store.list_artifacts()) == int(mode == "mixed")

    asyncio.run(run())
