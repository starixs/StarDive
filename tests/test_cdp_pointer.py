"""CDP pointer dispatch against a synthetic viewport only."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from freefall.stardive.dsl import parse_dsl_line
from freefall.stardive.eval import chrome_cdp_env as chrome


@pytest.fixture
def viewport(monkeypatch, tmp_path):
    monkeypatch.setattr(chrome, "_free_port", lambda: 1234)
    env = chrome.ChromeCDPEnv(tmp_path / "fixture.html", width=384, height=448)
    env._cdp = AsyncMock(return_value={})
    env.refresh_control_boxes = AsyncMock()
    try:
        yield env
    finally:
        asyncio.run(env.close())


@pytest.mark.parametrize("verb", ["move", "click", "right_click", "double_click"])
@pytest.mark.parametrize(
    "x, y, expected", [(0, 0, (0, 0)), (500, 500, (192, 224)), (1000, 1000, (383, 447)), (999, 999, (383, 447))]
)
def test_pointer_stays_inside_css_viewport(viewport, verb, x, y, expected):
    cmd = parse_dsl_line(f"{verb} {x} {y}")
    assert cmd is not None
    result = asyncio.run(viewport.execute(cmd, x_norm=x, y_norm=y))
    assert result.ok
    assert viewport.current_cursor_norm() == (x, y)
    assert viewport._cdp.await_count == {"move": 1, "double_click": 5}.get(verb, 3)
    for call in viewport._cdp.await_args_list:
        method, payload = call.args
        assert method == "Input.dispatchMouseEvent"
        assert (payload["x"], payload["y"]) == expected


@pytest.mark.parametrize("point, position", [("", (192, 224)), ("1000 0", (383, 0)), ("250 1000", (96, 447))])
def test_scroll_dispatches_one_wheel_with_signed_pixel_deltas(viewport, point, position):
    cmd = parse_dsl_line(f"scroll {point} -90 360")
    assert cmd is not None
    result = asyncio.run(viewport.execute(cmd))
    assert result.ok
    viewport._cdp.assert_awaited_once_with(
        "Input.dispatchMouseEvent",
        {
            "type": "mouseWheel",
            "x": position[0],
            "y": position[1],
            "deltaX": -90,
            "deltaY": 360,
        },
    )
    viewport.refresh_control_boxes.assert_awaited_once()


def test_unsupported_command_is_not_a_successful_dispatch(viewport):
    cmd = parse_dsl_line("open Browser")
    assert cmd is not None
    assert not asyncio.run(viewport.execute(cmd)).ok
    viewport._cdp.assert_not_awaited()
    wait = parse_dsl_line("wait 50")
    assert wait is not None and asyncio.run(viewport.execute(wait)).ok
    viewport._cdp.assert_not_awaited()
