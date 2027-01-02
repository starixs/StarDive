"""A cancelled background screen check can still own a response after the planner exits."""

import asyncio

import httpx
import pytest

from freefall.providers import _http
from test_brain import DISPLAY, Frame, make


@pytest.mark.parametrize("stalled", [False, True])
def test_cancelled_replan_closes_before_the_pool_without_holding_up_stop(monkeypatch, stalled):
    async def run():
        brain, planner, recorder, decider = make([])
        started = asyncio.Event()
        hang = asyncio.Event()
        closed = []
        checks = []
        url = "http://127.0.0.1"

        class Body(httpx.AsyncByteStream):
            async def __aiter__(self):
                started.set()
                yield b"{}"
                await asyncio.Future()

            async def aclose(self):
                try:
                    if stalled:
                        await hang.wait()
                    await asyncio.sleep(0)  # The transport yields while releasing the connection.
                except asyncio.CancelledError:
                    closed.append("cancelled")
                    raise
                closed.append("released")

        async def forecast(*args, **kwargs):
            brain.ring.push(Frame(b"forecast", 1280, 831, brain.clock.now() + 0.01, display=DISPLAY))
            await started.wait()
            if stalled:
                brain.killswitch.trigger("stop")
            else:
                yield 'say "Which day?"\n'

        async def check(questions, **kwargs):
            assert [q.name for q in questions] == ["needs_replan"]
            checks.append(asyncio.current_task())
            await _http.client(url).post(url)
            raise AssertionError("the question is still in flight")

        transport = httpx.MockTransport(lambda _: httpx.Response(200, stream=Body()))
        http = httpx.AsyncClient(transport=transport)
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: http)
        monkeypatch.setattr(planner, "stream", forecast)
        monkeypatch.setattr(decider, "decide", check)
        try:
            async with asyncio.timeout(3):
                result = await brain.run("Check the forecast")
                assert result.status == ("stopped" if stalled else "asked")
                assert closed == (["cancelled"] if stalled else ["released"])
                await _http.aclose_all()
                assert http.is_closed
                assert not recorder.posted
        finally:
            hang.set()
            await asyncio.gather(*checks, return_exceptions=True)
            await _http.aclose_all()

    asyncio.run(run())
