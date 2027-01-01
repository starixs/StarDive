"""Regression tests for queue multi-step fighting and action-vs-write conflicts."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from contextlib import closing
from types import SimpleNamespace

import pytest

from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import HEADER, Session
from freefall.stardive.adapters.qwen_realtime import QwenRealtimeAdapter
from freefall.stardive.context import ColdMemoryStore
from brain_host import as_brain_host
from test_qwen_direct_session import _FakeWS, _StubAdapter, _jpeg
from test_seed_control import desktop
from test_seed_stream import control, until
from test_server import frame


def test_seed_multistep_batch_does_not_emit_listening_between_lines(monkeypatch):
    """P0 #1: Multi-line LiveAgent.tool_act must not emit Listening between lines of one batch."""
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with desktop(monkeypatch, "background") as d:
            d.ack = False
            # Simulate a real macOS ClientSession: click binds a one-shot clickedField,
            # and any Listening label triggers halt(nack: nil) -> releaseAll() -> clickedField = nil.
            clicked_field: list[str | None] = [None]
            orig_receive = d.receive

            async def mac_like_receive(raw):
                await orig_receive(raw)
                if isinstance(raw, bytes):
                    return
                ev = json.loads(raw)
                if ev["type"] == "computer.label.updated" and ev["data"]["label"] == "Listening":
                    clicked_field[0] = None

            d.s.ws = SimpleNamespace(send=mac_like_receive)
            d.call("input", view=1, lines=["click 30 40", 'type "synthetic-text"', "press tab"])
            await until(lambda: len(d.commands) == 1)
            click_id = d.commands[0]["cmd_id"]
            clicked_field[0] = click_id
            d.s.resolve(click_id, {"ok": True, "at": 0.4, "observed": {"text_target": "bound"}})
            await until(lambda: d.s.live._click)

            # Frame arrives after click -> SeedRealtimeAgent dispatches line 2 with after_click.
            d.s.media(frame(2, "blue"))
            await d.s.receive(control("media.frame.meta", seq=2, display=0, scale=1.0, captured=0.5))
            await until(lambda: len(d.commands) == 2)
            assert d.commands[1]["after_click"] == click_id
            # Before the fix, Listening was emitted right after line 1 and wiped clicked_field[0]!
            assert clicked_field[0] == click_id, "Listening was emitted between click and type in the same batch"

            d.ack = True
            d.s.resolve(d.commands[1]["cmd_id"], {"ok": True})
            result = await d.result("input")
            assert result["ok"] is True
            # After the entire batch finishes, Listening IS emitted once so leftover bindings clear.
            assert clicked_field[0] is None

    asyncio.run(run())


def test_qwen_inter_step_window_blocks_concurrent_session_work():
    """P0 #2: Session.turn_busy() must stay True between Step 1 and Step 2 of QwenDirectLiveAgent."""

    class TwoStepAdapter:
        arch = "realtime_ws"
        max_hot_ws_turns = 4

        def __init__(self):
            self.step1_done = asyncio.Event()
            self.allow_step2 = asyncio.Event()
            self.calls = 0
            self.last_telemetry = SimpleNamespace(
                error="",
                cancelled=False,
                transcript="",
                input_tokens=10,
                output_tokens=5,
                audio_tokens=0,
                image_tokens=10,
                cached_tokens=0,
                ttft_ms=10.0,
                extra={},
            )

        async def open(self, system_prompt: str):
            return None

        async def close(self, *, abort: bool = False):
            return None

        async def retire_socket(self, *, abort: bool = False, preserve_goal: bool = True):
            return None

        async def stream_turn(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                yield "click 500 500\n"
                return
            self.step1_done.set()
            await self.allow_step2.wait()
            yield "done finished\n"

    async def run():
        messages: list[dict] = []

        class AckWS:
            def __init__(self):
                self.session: Session | None = None
                self.seq = 1

            async def send(self, raw):
                if isinstance(raw, bytes):
                    return
                ev = json.loads(raw)
                messages.append(ev)
                if ev["type"] == "computer.commands" and self.session is not None:
                    s_ref = self.session
                    for cmd in ev["data"]["cmds"]:
                        t_post = s_ref.clock.now()
                        s_ref.resolve(cmd["cmd_id"], {"ok": True, "at": t_post})
                    self.seq += 1
                    t_cap = s_ref.clock.now() + 0.05
                    s_ref.media(HEADER.pack(1, t_cap, self.seq) + _jpeg(640, 400, (10, 200, 30)))
                    await s_ref.receive(control("media.frame.meta", seq=self.seq, display=0, scale=1.0, captured=t_cap))

        ws = AckWS()
        s = ws.session = Session(Config(stt="none", provider="fake:scripted", decider="local"), ws)
        s.owner = True
        s.mode = "drive"
        s.modes.add("drive")
        adapter = TwoStepAdapter()
        agent = s.live = QwenDirectLiveAgent(
            s, adapter=adapter, max_steps=4, heartbeat_s=0.3, idle_disconnect_s=None, db_path=":memory:"
        )
        await agent.start()
        try:
            s.media(HEADER.pack(1, 0.01, 1) + _jpeg(640, 400))
            await s.receive(control("media.frame.meta", seq=1, display=0, scale=1.0, captured=0.01))
            assert agent.submit_text("执行两步任务")
            await asyncio.wait_for(adapter.step1_done.wait(), timeout=2.0)

            # We are now in the inter-step gap: Step 1 live_act finished (s.acting is False),
            # Step 2 is awaiting LLM inference, and s.job is None.
            assert s.acting is False
            assert s.job is None
            assert s.turn_busy() is True
            with pytest.raises(ValueError, match="busy"):
                await s.call("act", lines=["wait 0"])
            with pytest.raises(ValueError, match="busy"):
                await s.insert_answer("conflict")
            with pytest.raises(ValueError, match="busy"):
                await s.start("competing task", user=False)

            adapter.allow_step2.set()
            await until(lambda: not agent.is_running_task())
            assert s.turn_busy() is False
        finally:
            await agent.close()

    asyncio.run(run())


def test_start_qwen_text_rechecks_idle_after_closing_previous_agent():
    """P1 #3: Concurrent task arriving during _close_qwen_text_agent await must not be overwritten."""

    async def run():
        holder: list[Session | None] = [None]
        s = holder[0] = Session(Config(stt="none", provider="fake:scripted", decider="local"), _FakeWS(holder))
        s.owner = True
        s.mode = "background"
        s.modes.add("background")

        closing_entered = asyncio.Event()
        release_close = asyncio.Event()

        class DummyAgent:
            async def stop_stream(self, writes):
                closing_entered.set()
                await release_close.wait()

        s._qwen_text_agent = DummyAgent()
        s._qwen_text_scope = ("old", "scope")

        first = asyncio.create_task(s.start_qwen_text("task A", "qwen-direct:qwen3.8-omni-flash-realtime"))
        await asyncio.wait_for(closing_entered.wait(), timeout=1.0)

        # Meanwhile another caller legitimately claims s.job while start_qwen_text is awaiting close.
        blocker_done = asyncio.Event()
        existing_job = asyncio.create_task(blocker_done.wait())
        s.job = existing_job
        release_close.set()

        with pytest.raises(ValueError, match="busy"):
            await first
        assert s.job is existing_job
        blocker_done.set()
        await existing_job

    asyncio.run(run())


def test_mid_session_memory_upgrade_preserves_in_flight_writes_without_errors(tmp_path, monkeypatch):
    """P0 #6: Upgrading `:memory:` -> managed disk while writes are queued must not fail on closed DB."""
    monkeypatch.setattr("freefall.stardive.context.load_or_create_local_key", lambda: b"U" * 32)

    async def run():
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        s = holder[0] = Session(
            Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), ws
        )
        s.owner = True
        s.mode = "background"
        s.modes.add("background")

        agent = s.live = QwenDirectLiveAgent(
            s, adapter=_StubAdapter(["done first\n", "done second\n"]), idle_disconnect_s=None
        )
        await agent.start()
        try:
            assert agent.context.store.path == ":memory:"
            entered, release = threading.Event(), threading.Event()
            old_store = agent.context.store
            orig_archive = old_store._archive_turn

            def slow_archive(*args):
                entered.set()
                assert release.wait(5)
                return orig_archive(*args)

            old_store._archive_turn = slow_archive
            s.media(HEADER.pack(1, 1.0, 1) + _jpeg(320, 200))
            await agent._run_utterance(None, "第一句", text_input=True)
            # Queue one more old_store write while the first is blocked/pending.
            agent.context.queue_note("旧内存笔记")

            # Upgrade from :memory: to disk while old_store writes are still queued/in-flight.
            s.set_memory("开启持久化记忆")
            assert agent.context.store.path == str(tmp_path / "stardive-memory.sqlite")
            release.set()
            await agent._write_queue.join()

            assert agent.stats["write_failures"] == 0, f"unexpected write error: {agent.stats['last_error']}"
            errors = [
                m["data"]["text"]
                for m in ws.messages
                if m["type"] == "live.transcript" and "未能完整保存" in m["data"].get("text", "")
            ]
            assert errors == []

            # Subsequent turn writes cleanly to the upgraded disk store.
            s.media(HEADER.pack(1, 2.0, 2) + _jpeg(320, 200, (0, 180, 90)))
            await agent._run_utterance(None, "第二句落盘", text_input=True)
            await agent._write_queue.join()
            assert agent.stats["write_failures"] == 0
            with closing(
                ColdMemoryStore(tmp_path / "stardive-memory.sqlite", encrypt=True, encryption_key=b"U" * 32)
            ) as chk:
                assert chk.table_counts()["history_items"] >= 1
        finally:
            release.set()
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("write_kind", ["turn", "note", "checkpoint", "goal"])
@pytest.mark.parametrize("backlog", [0, 2])
def test_ready_memory_disable_precedes_disk_write_dispatch(tmp_path, monkeypatch, backlog, write_kind):
    """A ready disable must precede the next disk submission, even after earlier writes drain."""
    from freefall.stardive.vision import scale_frame

    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "X" * 32)

    async def run():
        loop = asyncio.get_running_loop()
        holder: list[Session | None] = [None]
        s = holder[0] = Session(Config(stt="none", provider="fake:scripted", data_dir=str(tmp_path)), _FakeWS(holder))
        s.owner = True
        s.set_memory("", enabled=True)
        agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter([]), idle_disconnect_s=None)
        await agent.start()
        try:
            context = agent.context
            assert context.store.path != ":memory:"
            await asyncio.wait_for(context.writes.join(), timeout=5.0)
            generation = context.generation
            events = []
            submit = loop.run_in_executor

            def disable():
                events.append("disable")
                s.set_memory("", enabled=False)

            def observe_submit(*args):
                if asyncio.current_task() is not agent._write_worker:
                    return submit(*args)
                events.append("submit")
                future = submit(*args)
                if len(events) == backlog:
                    # Queue the action immediately after the writer's wakeup.
                    future.add_done_callback(lambda _: loop.call_soon(disable))
                return future

            with monkeypatch.context() as patch:
                patch.setattr(loop, "run_in_executor", observe_submit)
                for i in range(backlog):
                    context.queue_note(f"earlier {i}")
                if write_kind == "turn":
                    frame = scale_frame(_jpeg(320, 200), frame_ts=1.0, seq=1, tier="cruise")
                    record = context.start_turn(user_text="last turn", frame=frame)
                    context.queue_turn(record, "click 200 300", "click->ok")
                elif write_kind == "note":
                    context.queue_note("last note")
                elif write_kind == "checkpoint":
                    context._queue_checkpoint()
                else:
                    context.queue_goal("last goal", "active")
                assert context.writes.qsize() > backlog
                if not backlog:
                    loop.call_soon(disable)
                await asyncio.wait_for(context.writes.join(), timeout=5.0)

            assert events == ["submit"] * backlog + ["disable"]
            assert context.generation > generation
            assert not context._pending
            counts = context.store.table_counts()
            assert counts["history_items"] == counts["history_blobs"] == counts["tasks"] == 0
            assert counts["files"] == (1 if backlog else 0)
            if backlog:
                notes = context.store.read_file(context._prefix + "vfs/notes.md")
                assert notes and "earlier 0" in notes and "earlier 1" in notes and "last note" not in notes
            assert agent.stats["write_failures"] == 0
        finally:
            await agent.close()

    asyncio.run(run())


def test_recall_handles_sqlite_lock_gracefully_and_disk_store_sets_busy_timeout(tmp_path, monkeypatch):
    """P1 #7: Disk store configures busy_timeout, and recall() degrades cleanly under EXCLUSIVE lock."""
    monkeypatch.setattr("freefall.stardive.context.load_or_create_local_key", lambda: b"B" * 32)
    db_path = tmp_path / "locked.sqlite"

    async def run():
        holder: list[Session | None] = [None]
        s = holder[0] = Session(Config(stt="none", provider="fake:scripted", decider="local"), _FakeWS(holder))
        agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter([]), db_path=db_path, idle_disconnect_s=None)
        await agent.start()
        try:
            busy_ms = agent.context.store.db.execute("PRAGMA busy_timeout;").fetchone()[0]
            assert busy_ms >= 5000

            # Force load_scope_frame / recall_frame to hit sqlite3.OperationalError (as during VACUUM).
            monkeypatch.setattr(
                agent.context.store,
                "load_committed_frame",
                lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")),
            )
            monkeypatch.setattr(
                agent.context.store,
                "load_step_frame",
                lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")),
            )
            agent.context._archive_ids[1] = -1
            assert await agent.context.recall(1) is None
            agent.context._archive_ids.clear()
            assert await agent.context.recall(1) is None
        finally:
            await agent.close()

    asyncio.run(run())


def test_revoke_memory_cancels_active_turn_and_never_closes_replacement_socket(tmp_path, monkeypatch):
    """P1 #8: revoke_memory cancels in-flight turn cleanly and detaches only the old WS."""
    monkeypatch.setattr("freefall.stardive.context.load_or_create_local_key", lambda: b"R" * 32)

    class FakeWS:
        def __init__(self, name: str):
            self.name = name
            self.closed = False
            self.transport = None

        async def close(self):
            await asyncio.sleep(0.02)
            self.closed = True

    async def run():
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        s = holder[0] = Session(
            Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), ws
        )
        s.owner = True
        s.mode = "background"
        s.modes.add("background")
        s.set_memory("旧偏好")

        in_stream = asyncio.Event()
        adapter = QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        old_ws = FakeWS("old")
        adapter._ws = old_ws

        async def blocked_stream(**kwargs):
            in_stream.set()
            await asyncio.Future()
            yield ""

        monkeypatch.setattr(adapter, "stream_turn", blocked_stream)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, idle_disconnect_s=None)
        await agent.start()
        try:
            s.media(HEADER.pack(1, 1.0, 1) + _jpeg(320, 200))
            assert agent.submit_text("进行中的长任务")
            await asyncio.wait_for(in_stream.wait(), timeout=2.0)

            s.set_memory("")
            # Immediately attach a brand-new WS as if a fresh turn opened one.
            new_ws = FakeWS("new")
            adapter._ws = new_ws
            await asyncio.sleep(0.06)

            assert old_ws.closed is True
            assert new_ws.closed is False, "stale revoke close task must not close replacement socket"
            assert agent._active_turn is None or agent._active_turn.done()
            err_replies = [
                m["data"]["text"]
                for m in ws.messages
                if m["type"] in ("say", "live.transcript") and "操作中断" in m["data"].get("text", "")
            ]
            assert err_replies == []
        finally:
            await agent.close()

    asyncio.run(run())


def test_discard_queued_turns_keeps_shutdown_in_order():
    """P2 #5: _discard_queued_turns must not move items queued after shutdown ahead of it."""
    holder: list[Session | None] = [None]
    s = holder[0] = Session(Config(stt="none", provider="fake:scripted", decider="local"), _FakeWS(holder))
    agent = QwenDirectLiveAgent(s, adapter=_StubAdapter([]), db_path=":memory:", idle_disconnect_s=None)
    agent._queue.put_nowait(("text", ("first", None, None)))
    agent._queue.put_nowait(("shutdown", None))
    agent._queue.put_nowait(("text", ("after_shutdown", None, None)))

    agent._discard_queued_turns("cancelled", keep_text=True)
    drained = []
    while not agent._queue.empty():
        drained.append(agent._queue.get_nowait()[0])
    assert drained == ["text", "shutdown"]


def test_windows_bridge_history_concurrent_writes_never_collide(tmp_path, monkeypatch):
    """P2 #9: bridge.py history save uses unique temp files and a lock across concurrent writers."""
    import importlib.util
    import sys
    from pathlib import Path

    fake_native = SimpleNamespace(
        apps=lambda: [],
        dismissible_dialog=lambda *a, **k: None,
        focus_bound_app=lambda *a, **k: "target_ready",
        prepare_bound_app=lambda *a, **k: "target_restored",
        screens=lambda: [],
        u=SimpleNamespace(),
    )
    monkeypatch.setitem(sys.modules, "native", fake_native)
    bridge_path = Path(__file__).resolve().parents[1] / "clients" / "windows-app" / "bridge.py"
    spec = importlib.util.spec_from_file_location("stardive_test_bridge", bridge_path)
    bridge = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(bridge)
    monkeypatch.setattr(bridge, "_history_path", lambda: tmp_path / ".stardive" / "task-history.json")

    errors: list[Exception] = []

    def worker(idx: int) -> None:
        import uuid

        try:
            for n in range(10):
                started = time.time()
                entry = dict(
                    id=uuid.uuid4().hex,
                    title=f"task-{idx}-{n}",
                    status="done",
                    mode="drive",
                    provider="raixis",
                    scope="",
                    result="ok",
                    startedAt=int(started * 1000),
                    durationMs=0,
                )
                try:
                    bridge._history_transaction("append", entry)
                except (OSError, ValueError, RecursionError):
                    bridge._stage_history(entry)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert errors == []
    items = bridge.handle_history({"action": "list"})["items"]
    assert len(items) == 40
    assert list((tmp_path / ".stardive").glob("*.tmp")) == []


def test_qwen_paused_queued_turn_skips_intermediate_listening_and_emits_explicit_retirement():
    """Scheme A: Audio-paused Qwen with queued Turn 2 omits inter-turn Listening and emits task_active=False on finish."""

    async def run():
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        s = holder[0] = Session(Config(stt="none", provider="fake:scripted", decider="local"), ws)
        s.owner = True
        s.mode = "background"
        s.modes.add("background")

        t1_entered = asyncio.Event()
        t1_release = asyncio.Event()

        class TwoTurnAdapter:
            arch = "realtime_ws"
            max_hot_ws_turns = 4

            def __init__(self):
                self.n = 0
                self.last_telemetry = SimpleNamespace(
                    error="",
                    cancelled=False,
                    transcript="",
                    input_tokens=1,
                    output_tokens=1,
                    audio_tokens=0,
                    image_tokens=1,
                    cached_tokens=0,
                    ttft_ms=1.0,
                    extra={},
                )

            async def open(self, system_prompt: str):
                return None

            async def close(self, *, abort: bool = False):
                return None

            async def retire_socket(self, *, abort: bool = False, preserve_goal: bool = True):
                return None

            async def stream_turn(self, **kwargs):
                self.n += 1
                if self.n == 1:
                    t1_entered.set()
                    await t1_release.wait()
                    yield "done first\n"
                else:
                    yield "done second\n"

        agent = s.live = QwenDirectLiveAgent(
            s, adapter=TwoTurnAdapter(), max_steps=1, heartbeat_s=0.1, idle_disconnect_s=None, db_path=":memory:"
        )
        await agent.start()
        try:
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg(320, 200))
            agent._queue.put_nowait(("utterance", (bytes(640), False, 1, None, None, agent._capture_authority())))
            await asyncio.wait_for(t1_entered.wait(), timeout=2.0)
            agent._queue.put_nowait(("text", ("second turn", None, agent._capture_authority())))
            await s.live_stop(keep_task=True, explicit=True)
            t1_release.set()
            async with asyncio.timeout(2.0):
                while s.live is not None:
                    await asyncio.sleep(0.01)

            labels = [m["data"]["label"] for m in ws.messages if m["type"] == "computer.label.updated"]
            assert labels.count("Listening") == 1, f"unexpected intermediate Listening: {labels}"
            states = [m["data"] for m in ws.messages if m["type"] == "live.state"]
            assert states == [
                {"on": False, "audio_on": False, "task_active": True, "provider": agent.backend.name},
                {"on": False, "audio_on": False, "task_active": False, "provider": agent.backend.name},
            ]
        finally:
            await s.close()

    asyncio.run(run())


def test_qwen_set_mode_dynamically_enables_open_and_refreshes_system_prompt(monkeypatch):
    """Scheme A: QwenDirectLiveAgent computes open capability dynamically on mode changes."""
    import brain_host

    brain_host.as_brain_host(monkeypatch, "windows")

    async def run():
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        s = holder[0] = Session(Config(stt="none", provider="fake:scripted", decider="local"), ws)
        s.owner = True
        s.owner_proof = "verified"
        s.platform = "windows"
        s.capabilities.add("input.open_app")
        s.modes.update({"drive", "background"})
        s.mode = "background"
        prompts: list[str] = []

        class PromptTrackingAdapter(_StubAdapter):
            async def open(self, system_prompt: str):
                prompts.append(system_prompt)
                await super().open(system_prompt)

            async def update_system_prompt(self, system_prompt: str):
                prompts.append(system_prompt)

        adapter = PromptTrackingAdapter(['open "Notepad"\n', "done ok\n"])
        agent = s.live = QwenDirectLiveAgent(
            s, adapter=adapter, max_steps=2, heartbeat_s=0.1, idle_disconnect_s=None, db_path=":memory:"
        )
        await agent.start()
        try:
            assert agent._can_open() is False
            await s.call("set_mode", mode="drive")
            assert s.mode == "drive"
            assert agent._can_open() is True
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg(320, 200))
            await agent._run_utterance(None, "打开 Notepad", text_input=True)
            assert agent.stats["last_error"] != "open_unavailable"
            assert agent.stats["commands_dispatched"] >= 1
            assert len(prompts) >= 2 and prompts[-1] != prompts[0]
            assert "- open APP_NAME" in prompts[-1]
        finally:
            await agent.close()

    asyncio.run(run())


def test_ark_detached_voice_job_emits_explicit_states_and_cancels_on_hard_live_stop(monkeypatch):
    """Scheme A: Detached Ark voice job emits task_active=True -> False and obeys subsequent hard live.stop."""
    from freefall.config import ARK_SEED
    from freefall.live.ark import ArkConversation

    async def run():
        monkeypatch.setenv("ARK_API_KEY", "offline")
        # Part A: hard live.stop(keep_task=False) cancels detached job and emits task_active=False.
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        s = holder[0] = Session(Config(stt="none", provider=ARK_SEED, decider="local"), ws)
        s.owner = True
        gate = asyncio.Event()
        job = asyncio.create_task(gate.wait())
        s.job = job
        s.current = 1
        ark = ArkConversation(s, ARK_SEED, speak=False)
        ark.job = job
        ark.task_id = 1
        s.live = ark
        try:
            await s.live_stop(keep_task=True, explicit=True)
            assert s.live is None
            assert not job.done()
            assert [m["data"] for m in ws.messages if m["type"] == "live.state"] == [
                {"on": False, "audio_on": False, "task_active": True, "provider": ark.backend.name}
            ]

            await s.live_stop(keep_task=False, explicit=True)
            assert job.cancelled() or job.done()
            assert [m["data"] for m in ws.messages if m["type"] == "live.state"][-1] == {
                "on": False,
                "audio_on": False,
                "task_active": False,
                "provider": ark.backend.name,
            }
        finally:
            await s.close()

        # Part B: natural completion of detached job emits task_active=False.
        holder2: list[Session | None] = [None]
        ws2 = _FakeWS(holder2)
        s2 = holder2[0] = Session(Config(stt="none", provider=ARK_SEED, decider="local"), ws2)
        s2.owner = True
        gate2 = asyncio.Event()
        job2 = asyncio.create_task(gate2.wait())
        s2.job = job2
        s2.current = 2
        ark2 = ArkConversation(s2, ARK_SEED, speak=False)
        ark2.job = job2
        ark2.task_id = 2
        s2.live = ark2
        try:
            await s2.live_stop(keep_task=True, explicit=True)
            gate2.set()
            await job2
            await asyncio.sleep(0.02)
            assert [m["data"] for m in ws2.messages if m["type"] == "live.state"] == [
                {"on": False, "audio_on": False, "task_active": True, "provider": ark2.backend.name},
                {"on": False, "audio_on": False, "task_active": False, "provider": ark2.backend.name},
            ]
        finally:
            await s2.close()

    asyncio.run(run())


def test_active_turn_scans_its_full_prompt_once_on_enqueue(monkeypatch):
    from freefall.live.qwen_direct import _LiveContext
    from freefall.stardive import context as memory

    store = ColdMemoryStore()
    ctx = _LiveContext(store=store)
    try:
        turn = ctx.start_turn(user_text="步骤 27", frame=None, cursor_norm=(500, 500))
        searches = []
        pattern = memory._SENSITIVE_INTENT_RE

        class Capture:
            def search(self, text):
                searches.append(text)
                return pattern.search(text)

        with monkeypatch.context() as m:
            m.setattr(memory, "_SENSITIVE_INTENT_RE", Capture())
            ctx.queue_turn(turn, "click 11 12", "ok")
        assert searches.count(turn.user_text) == 1
        assert "步骤 27" in searches
    finally:
        store.close()


def test_updated_transcript_on_same_turn_is_rechecked(monkeypatch):
    from freefall.live.qwen_direct import _LiveContext
    from freefall.stardive import context as memory

    store = ColdMemoryStore()
    ctx = _LiveContext(store=store)
    try:
        turn = ctx.start_turn(user_text="继续", frame=None)
        original = turn.user_text
        pattern = memory._SENSITIVE_INTENT_RE

        class LateTranscript:
            def search(self, text):
                if text is original:
                    turn.user_text = original + "\n输入密码"
                return pattern.search(text)

        monkeypatch.setattr(memory, "_SENSITIVE_INTENT_RE", LateTranscript())
        ctx.queue_turn(turn, "type fixture-input", "ok")
        assert turn.user_text != original
        assert "fixture-input" not in turn.assistant_text
    finally:
        store.close()


@pytest.mark.parametrize("sensitive", ["queued", "latest", "goal", "none"])
@pytest.mark.parametrize("live", [True, False])
def test_delayed_turn_still_checks_queued_prompt_latest_prompt_and_goal(sensitive, live):
    from freefall.live.qwen_direct import _LiveContext
    from freefall.stardive.context import ContextManager

    store = ColdMemoryStore()
    ctx = _LiveContext(store=store) if live else ContextManager(store=store)
    try:
        first = ctx.start_turn(user_text="输入密码" if sensitive == "queued" else "先打开", frame=None)
        ctx.start_turn(user_text="确认 PIN" if sensitive == "latest" else "稍后", frame=None)
        # Vary the goal independently from the visible latest prompt.
        ctx._record_goal(3, user_text="verification code" if sensitive == "goal" else "继续")
        if live:
            ctx.queue_turn(first, "type fixture-input", "ok")
        else:
            ctx.finish_turn(first, "type fixture-input", "ok")
        assert ("fixture-input" in first.assistant_text) == (sensitive == "none")
    finally:
        store.close()


def test_unscoped_notes_do_not_build_a_second_task_history():
    from freefall.live.qwen_direct import _LiveContext

    async def run():
        ctx = _LiveContext(hydrate=False)

        async def flush_note():
            op = ctx.writes.get_nowait()
            assert op is not None
            try:
                await ctx.persist(*op)
            finally:
                ctx.writes.task_done()
            assert ctx.writes.empty()

        try:
            assert ctx.voice_floor is None
            ctx.add_note("earlier sync")
            ctx.queue_note("earlier queued")
            await flush_note()
            for text in ("earlier sync", "earlier queued"):
                assert text in ctx._visible_live_notes()
                assert text in ctx.store.read_file(ctx._prefix + "vfs/notes.md")
            assert not ctx._scoped_note_lines
            assert not ctx._scoped_notes

            ctx.begin_voice(continuing=False)
            assert ctx.voice_floor == 0
            assert ctx._visible_live_notes() == ""
            ctx.queue_note("current queued")
            await flush_note()
            ctx.add_note("current sync")
            ctx.begin_voice(continuing=True)
            visible = ctx._visible_live_notes()
            assert "current queued" in visible and "current sync" in visible
            assert "earlier" not in visible
            ctx.begin_isolated_task()
            assert ctx._visible_live_notes() == ""
        finally:
            ctx.store.close()

    asyncio.run(run())


def test_live_disk_writer_completes_while_shared_executor_is_busy(tmp_path, monkeypatch):
    """A busy general worker must not strand memory, its callbacks or shutdown."""
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import ContextVar

    from freefall.stardive.vision import scale_frame

    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "X" * 32)
    marker = ContextVar("test_writer_context", default=None)
    initialized = []
    monkeypatch.setattr(
        "freefall.live.qwen_direct.configure_disk_worker", lambda: initialized.append(threading.get_ident())
    )

    async def run():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        holder: list[Session | None] = [None]
        s = holder[0] = Session(Config(stt="none", provider="fake:scripted", data_dir=str(tmp_path)), _FakeWS(holder))
        s.owner = True
        s.set_memory("", enabled=True)
        agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter([]), idle_disconnect_s=None)
        marker.set("writer")
        await agent.start()
        ctx = agent.context
        assert ctx.store.path != ":memory:"
        await ctx.writes.join()
        entered = asyncio.Event()
        release = threading.Event()
        seen = []
        worker = threading.get_ident()

        def occupy_shared_worker():
            loop.call_soon_threadsafe(entered.set)
            release.wait(10)

        def remember(label):
            def write():
                seen.append((label, threading.get_ident(), marker.get()))

            return write

        occupied = loop.run_in_executor(None, occupy_shared_worker)
        try:
            async with asyncio.timeout(3):
                await entered.wait()
                ctx._enqueue_write(None, remember("before"))
                ctx.queue_goal("local task", "active")
                frame = scale_frame(_jpeg(320, 200), frame_ts=1.0, seq=1, tier="cruise")
                turn = ctx.start_turn(user_text="local request", frame=frame)
                ctx.queue_turn(turn, "click 100 100", "click->ok")
                ctx.queue_note("local note")
                ctx._enqueue_write(None, remember("after"))
                await ctx.writes.join()
                assert not occupied.done()
                assert [r[0] for r in seen] == ["before", "after"]
                assert len({r[1] for r in seen}) == 1 and seen[0][1] != worker
                assert all(r[2] == "writer" for r in seen)
                assert initialized == [seen[0][1]]
                assert agent.stats["write_failures"] == 0
                assert ctx.store.table_counts()["history_items"] == 1
                assert "local note" in ctx.store.read_file(ctx._prefix + "vfs/notes.md")
                await agent.close()
                assert agent._write_worker.done() and not occupied.done()
        finally:
            release.set()
            await occupied
            if not agent._write_worker.done():
                await agent.close()

    asyncio.run(run())


def test_checkpoint_serialization_is_off_loop_and_bound_to_enqueue_time(tmp_path, monkeypatch):
    """Capture the original state even if more input arrives before the writer runs."""
    from freefall.stardive import context as memory

    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "X" * 32)

    async def run():
        holder: list[Session | None] = [None]
        s = holder[0] = Session(Config(stt="none", provider="fake:scripted", data_dir=str(tmp_path)), _FakeWS(holder))
        s.owner = True
        s.set_memory("", enabled=True)
        agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter([]), idle_disconnect_s=None)
        await agent.start()
        ctx = agent.context
        try:
            await ctx.writes.join()
            loop_thread = threading.get_ident()
            ctx.record_user_intent("review", step_id=1, persist=False)
            ctx._live_actions.append("before")
            expected = ctx.checkpoint_payload()
            encode = memory.json.dumps
            calls = []

            def record(payload, *args, **kwargs):
                if isinstance(payload, dict) and "steering_notes" in payload and "step_counter" in payload:
                    calls.append(threading.get_ident())
                return encode(payload, *args, **kwargs)

            monkeypatch.setattr(memory.json, "dumps", record)
            ctx._queue_checkpoint()
            assert not calls
            ctx._live_actions.append("after")
            ctx.record_user_intent("revised", step_id=2, persist=False)
            async with asyncio.timeout(3):
                await ctx.writes.join()
            assert len(calls) == 1 and calls[0] != loop_thread
            assert ctx.store.read_file(ctx._prefix + memory.CHECKPOINT_VFS_PATH) == expected
        finally:
            await agent.close()

    asyncio.run(run())


def test_first_disk_handoff_yields_while_real_input_is_still_being_enqueued(tmp_path, monkeypatch):
    """Use actual loop turns and enqueue order, without depending on machine speed."""
    from freefall.live import qwen_direct as live

    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "X" * 32)

    async def run():
        holder: list[Session | None] = [None]
        s = holder[0] = Session(Config(stt="none", provider="fake:scripted", data_dir=str(tmp_path)), _FakeWS(holder))
        s.owner = True
        s.set_memory("", enabled=True)
        agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter([]), idle_disconnect_s=None)
        await agent.start()
        try:
            ctx = agent.context
            await ctx.writes.join()
            assert ctx.store.path != ":memory:"
            pending = []
            original = ctx.submit_disk

            def submit(job):
                pending.append(ctx.writes.qsize())
                return original(job)

            monkeypatch.setattr(ctx, "submit_disk", submit)
            with monkeypatch.context() as patch:
                patch.setattr(live, "time", SimpleNamespace(monotonic=lambda: 1.0))
                for index in range(5):
                    ctx.queue_note(f"ordered {index}")
                    if index > 0:
                        await asyncio.sleep(0)
                async with asyncio.timeout(3):
                    await ctx.writes.join()
            assert pending == [4, 3, 2, 1, 0]
            lines = ctx.store.read_file(ctx._prefix + "vfs/notes.md").splitlines()
            assert [s.split("ordered ")[-1] for s in lines] == list("01234")
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize(("from_idle", "revoke", "ticks"), [(True, False, 3), (True, True, 1), (False, False, 1)])
def test_an_input_burst_cannot_starve_disk_or_ignore_revocation(monkeypatch, from_idle, revoke, ticks):
    from freefall.live import qwen_direct as live

    async def run():
        count = 0
        waiting = asyncio.Queue()
        waiting.put_nowait(1)
        ctx = SimpleNamespace(writes=waiting, _rev=1)
        yield_once = asyncio.sleep

        async def growing(seconds):
            nonlocal count
            assert seconds == 0
            count += 1
            assert count <= 3
            waiting.put_nowait(count)
            if revoke:
                ctx._rev += 1
            await yield_once(0)

        monkeypatch.setattr(live, "time", SimpleNamespace(monotonic=lambda: count * 0.008))
        monkeypatch.setattr(live, "asyncio", SimpleNamespace(sleep=growing))
        await live._LiveContext._yield_to_input(ctx, 1, from_idle)
        assert count == ticks
        assert waiting.qsize() == ticks + 1

    asyncio.run(run())
