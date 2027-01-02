"""One private SQLite store per benchmark case, closed even on failure."""

import asyncio
import sqlite3

import pytest
from PIL import Image
from test_stardive_core import _FakeAdapter

from freefall.stardive.eval import grounding_bench, runner


@pytest.mark.parametrize("benchmark", ["eval", "grounding"])
@pytest.mark.parametrize("outcome", ["success", "reset_error", "cancelled"])
def test_owned_store_closes_after_each_case(monkeypatch, benchmark, outcome):
    module = runner if benchmark == "eval" else grounding_bench
    create = module.ContextManager
    connections = []

    def track(**kwargs):
        ctx = create(**kwargs)
        connections.append(ctx.store.db)
        return ctx

    class Adapter(_FakeAdapter):
        arch = "realtime_ws"

        async def reset_session(self, system_prompt):
            if outcome == "reset_error":
                raise RuntimeError("reset failed")
            await super().reset_session(system_prompt)

        async def stream_turn(self, **kwargs):
            if outcome == "cancelled":
                raise asyncio.CancelledError
            yield "ask which one?\n"

    monkeypatch.setattr(module, "ContextManager", track)
    adapter = Adapter([])
    if benchmark == "eval":
        case = runner.build_eval_cases("feishu")[0]
        run = runner.run_case_for_adapter("probe", adapter, case, bytes(640))
    else:
        target = grounding_bench.GroundingTarget("test", "center", "center", (490, 490, 510, 510))
        run = grounding_bench.benchmark_model_grounding(adapter, Image.new("RGB", (320, 240)), [target])

    try:
        if outcome == "success":
            asyncio.run(run)
        else:
            with pytest.raises(RuntimeError if outcome == "reset_error" else asyncio.CancelledError):
                asyncio.run(run)
        assert len(connections) == 1
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connections[0].execute("SELECT 1")
    finally:
        for conn in connections:
            conn.close()
