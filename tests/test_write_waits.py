"""Engineering controls for the write-latency evidence. No thresholds depend on these diagnostics."""

import asyncio
import gc
import threading
import time
from types import SimpleNamespace

import pytest
from test_ci_gate import load_script
from test_lane_c_readonly_and_memory import _new_hosted_agent, _RecordingWS
from write_waits import LoopWaits

from freefall.config import Config
from freefall.server.session import Session


def test_counts_only_polls_inside_the_peak():
    recorder = LoopWaits()
    recorder.available = True
    recorder.polls = [(1, 1.002, 0), (2, 2.021, 0), (2.025, 2.026, None), (3, 3.125, 0)]
    recorder.collections = [1.5, 2.012, 3]
    assert recorder.describe(2, 2.04) == "poll_ms=22.000 polls=2 zero_timeout=1 gc_starts=1"


def test_poller_keeps_values_and_exceptions_and_restores_existing_observers():
    recorder = LoopWaits()
    before = list(gc.callbacks)
    calls = []

    def poll(timeout):
        calls.append(timeout)
        if timeout:
            raise OSError("interrupted")
        return ["ready"]

    selector = SimpleNamespace(select=poll)
    with pytest.raises(OSError, match="interrupted"), recorder.observe(SimpleNamespace(_selector=selector)):
        assert selector.select(0) == ["ready"]
        selector.select(1)
    assert selector.select is poll and calls == [0, 1]
    assert gc.callbacks == before and len(recorder.polls) == 2


def test_does_not_replace_a_missing_poll_interface_with_zero_elapsed_time():
    recorder = LoopWaits()
    with recorder.observe(object()):
        assert recorder.describe(0, 1).startswith("poll_ms=na ")


def test_only_numeric_timing_output_is_forwarded():
    runner = load_script("run_python_tests")
    sample = (
        "writes=76 callbacks=177 max_enqueue_frame=17 peak=after_write #58 wall_ms=21.267 "
        "loop_cpu_ms=0.125 enqueue_ms=0.930 poll_ms=na polls=0 zero_timeout=0 gc_starts=0"
    )
    assert runner._latency_line("unrelated output\n" + sample + "\nmore text") == sample
    assert runner._latency_line(sample.replace("poll_ms=na", "poll_ms=21.200"))
    for invalid in [sample + " unrelated", sample.replace("after_write", "unknown"), "prefix " + sample]:
        assert not runner._latency_line(invalid)


def test_slow_synchronous_enqueue_still_fails(tmp_path, monkeypatch):
    import test_lane_c_write_latency as gate
    from freefall.live.qwen_direct import _LiveContext

    queue_turn = _LiveContext.queue_turn
    seen = 0

    def delayed(*args, **kwargs):
        nonlocal seen
        seen += 1
        if seen == 17:
            time.sleep(0.021)
        return queue_turn(*args, **kwargs)

    monkeypatch.setattr(_LiveContext, "queue_turn", delayed)
    with pytest.raises(AssertionError, match="synchronous enqueue"):
        gate.test_25_frame_encrypted_async_write_event_loop_jitter_under_2ms(tmp_path, monkeypatch)
    assert seen == 25


def test_pending_io_does_not_block_control_callbacks(tmp_path, monkeypatch):
    """Force the disk transaction to stay in flight until the real event loop responds."""
    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "q" * 32)

    async def run():
        ws = _RecordingWS()
        session = ws.session = Session(Config(data_dir=str(tmp_path), stt="none"), ws)
        session.owner, session.memory, session.platform = True, "fixture", "macos"
        agent = session.live = _new_hosted_agent(session)
        await agent.start()
        loop = asyncio.get_running_loop()
        thread = threading.get_ident()
        writer_entered = asyncio.Event()
        release = threading.Event()
        completed = threading.Event()
        observed = []
        try:
            ctx = agent.context
            await ctx.writes.join()
            assert ctx.store.path != ":memory:"
            write = ctx.store.write_checkpoint

            def hold(*args, **kwargs):
                observed.append(threading.get_ident())
                loop.call_soon_threadsafe(writer_entered.set)
                if observed[-1] != thread:
                    assert release.wait(10)
                result = write(*args, **kwargs)
                completed.set()
                return result

            monkeypatch.setattr(ctx.store, "write_checkpoint", hold)
            ctx.queue_goal("observe pending checkpoint", "active")
            await asyncio.wait_for(writer_entered.wait(), timeout=5)
            answered = asyncio.Event()
            loop.call_soon(answered.set)
            await asyncio.wait_for(answered.wait(), timeout=5)
            assert len(observed) == 1 and observed[0] != thread
            assert not completed.is_set()
            release.set()
            await asyncio.wait_for(ctx.writes.join(), timeout=5)
            assert completed.is_set() and not agent.stats["write_failures"]
        finally:
            release.set()
            await agent.close()

    asyncio.run(run())


def test_pause_queued_after_an_actual_write_remains_in_the_wall_maximum(tmp_path, monkeypatch):
    from test_lane_c_readonly_and_memory import _exercise_25_frame_writes

    from freefall.live.qwen_direct import _LiveContext

    persist = _LiveContext.persist
    delayed = 0

    async def pause_after_write(self, rev, step, *args, **kwargs):
        nonlocal delayed
        result = await persist(self, rev, step, *args, **kwargs)
        # Queue one pause while draining the actual turn backlog. This runs
        # before the post-write probe, with no extra CPU work in the callback.
        if not delayed and step is not None:
            asyncio.get_running_loop().call_soon(time.sleep, 0.021)
            delayed += 1
        return result

    monkeypatch.setattr(_LiveContext, "persist", pause_after_write)
    _, maximum = _exercise_25_frame_writes(tmp_path, monkeypatch)
    assert delayed == 1 and maximum >= 20.0
