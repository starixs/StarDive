"""A new model request needs the previous action, including at a window rollover."""

import asyncio

import pytest
from test_stardive_core import _FakeAdapter, _FakeEnv

from freefall.stardive.context import CompactionPolicy, ContextManager
from freefall.stardive.runtime import StarDiveRuntime


@pytest.mark.parametrize("compact", [False, True])
def test_zero_delay_turn_sees_completed_action_and_receipt(compact):
    async def run():
        sent = []

        class InspectWindow(ContextManager):
            def start_turn(self, **kwargs):
                turn = super().start_turn(**kwargs)
                sent.append(self.prepare_messages())
                return turn

        ctx = InspectWindow(policy=CompactionPolicy(max_turns_before_compact=1 if compact else 10))
        adapter = _FakeAdapter(["click 100 200\n", 'done "ok"'])
        env = _FakeEnv()
        rt = StarDiveRuntime(adapter, env, context=ctx, enable_roi_guard=False, settle_delay_s=0)
        try:
            result = await rt.run_episode(user_text="test")
            assert result.final_status == "done"
            assert len(env.executed) == 1 and len(sent) == 2
            assert ctx.compactions == int(compact)
            second = sent[1]
            if compact:
                header = second[1]["content"][0]["text"]
                assert "act=click 100 200" in header and "receipt=click->ok" in header
            else:
                assert second[-2]["role"] == "assistant"
                assert second[-2]["content"].strip() == "click 100 200"
            assert "prev_receipt: click->ok" in second[-1]["content"][-1]["text"]
        finally:
            ctx.store.close()

    asyncio.run(run())
