"""A line no model request produced (an instant command, MCP or Live act,
Insert, a routine replay, a pointer sub-line, a release) reports transport,
inference and line as not measured: None in its clocks and null in
clock.report, as the protocol says, never a measured-looking 0 ms.
Synthetic only: no capture, input, model service or network."""

import asyncio

from freefall.clock import ActionTiming
from brain_host import as_brain_host
from test_pointer import ScriptedPointer, brain_with

NOT_MEASURED = ("transport", "inference", "line")


def test_an_unplanned_timing_measures_only_what_happened():
    c = ActionTiming.unplanned(1, 0, "scroll 64 48 0 360", 10.0, 10.25)
    c.dispatched_t = 10.5
    clocks = c.clocks()
    assert all(clocks[k] is None for k in NOT_MEASURED)
    assert clocks["observation"] == 250.0 and clocks["dispatch"] == 250.0 and clocks["total"] == 500.0
    assert "net=- inf=- line=-" in c.format()
    # Control: a model that answered at once is a measured zero, still distinct.
    measured = ActionTiming(1, 0, "click 1 1", 10.0, 10.25, 10.25, 10.25, 10.25).clocks()
    assert measured["transport"] == measured["inference"] == measured["line"] == 0.0


def test_pointer_sub_lines_report_no_model_time_and_the_planned_line_still_does(monkeypatch):
    from freefall.types import Frame
    from test_pointer import H, W, masked_jpeg

    as_brain_host(monkeypatch, "macos")
    pointer = ScriptedPointer(["move 150 100", "click 200 150"])
    brain, _, _ = brain_with(pointer, 'point "Click the Search button"\ndone "ok"\n')
    orig = brain.executor.execute

    async def execute(cmd, frame):
        res = await orig(cmd, frame)
        if cmd.verb == "click":
            brain.ring.push(Frame(masked_jpeg(outside=True), W, H, brain.clock.now()))
        return res

    brain.executor.execute = execute
    result = asyncio.run(brain.run("search"))
    subs = [t for t in result.timings if "  [point " in t.command]
    assert len(subs) == 2
    for t in subs:
        clocks = t.clocks()
        assert all(clocks[k] is None for k in NOT_MEASURED), (t.command, clocks)
        assert clocks["observation"] is not None
    planned = [t for t in brain.timings if t.command.startswith("point ")]
    assert planned and all(t.clocks()["inference"] is not None for t in planned)
