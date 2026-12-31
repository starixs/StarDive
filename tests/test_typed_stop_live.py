"""Targeted stop on the two desktop Qwen paths, with an in-memory adapter."""

import asyncio

import pytest
from test_qwen_live_text_input import _jpeg, _make_session, _send, _StubAdapter

from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import HEADER


@pytest.mark.parametrize("live", [False, True])
def test_stop_names_one_turn_without_interrupting_its_successor(monkeypatch, live):
    async def run():
        s, ws = _make_session(monkeypatch, mode="background")
        ws.remote_address = ("127.0.0.1", 4000)
        s.owner_proof = "paired"
        s.capabilities.add("task.typed_stop")
        entered = asyncio.Event()
        release = asyncio.Event()
        adapter = _StubAdapter([])
        spec = "qwen-direct:qwen3.8-omni-flash-realtime"

        async def stream(**kwargs):
            entered.set()
            await release.wait()
            yield "done ok\n"

        adapter.stream_turn = stream
        if live:
            s.live = QwenDirectLiveAgent(s, spec, adapter=adapter)
            await s.live.start()
        else:
            init = QwenDirectLiveAgent.__init__

            def create(self, session, target, **kw):
                init(self, session, target, adapter=adapter, **kw)

            monkeypatch.setattr(QwenDirectLiveAgent, "__init__", create)

        def targets():
            return [m["data"] for m in ws.messages if m.get("type") == "task.stop_target"]

        try:
            async with asyncio.timeout(5):
                old = None
                for turn in (1, 2):
                    entered.clear()
                    s.media(HEADER.pack(1, float(turn + 1), turn + 1) + _jpeg(color=(turn, 1, 1)))
                    await _send(s, "input.text.append", text=f"describe the selected note {turn}", live_provider=spec)
                    await entered.wait()
                    agent = s.live if live else s._qwen_text_agent
                    job = agent._active_turn
                    assert len(targets()) == turn
                    target = targets()[-1]
                    assert set(target) == {"stop_ref"} and target != old
                    if old:
                        await _send(s, "task.stop_request", **old)
                        assert not job.done() and not job.cancelling()
                    await _send(s, "task.stop_request", **target)
                    assert job.done() and agent._cancel_event.is_set()
                    assert not any(m.get("type") == "computer.commands" for m in ws.messages)
                    assert s.status == "Listening"
                    if live:
                        assert s.live is agent and not agent._closed
                    old = target
        finally:
            release.set()
            await s.close()

    asyncio.run(run())
