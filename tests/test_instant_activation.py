"""macOS Drive app activation with a synthetic client and no model."""

import asyncio

import pytest

from brain_host import as_brain_host
from test_instant import NoNetwork, client, send, until


@pytest.mark.parametrize(
    "evidence,front,expected",
    [
        ({"front": "1"}, None, True),  # Native process verification, even with private client.state.
        ({"front": "0"}, "Canvas", False),
        ({}, None, False),  # Only the initial report, from before this open.
        ({}, "Finder", False),  # Older client accepted the launch, but Finder stayed in front.
        ({}, "Canvas", True),
        ({}, "Canvas Helper", False),
    ],
)
def test_instant_drive_app_needs_activation_evidence(monkeypatch, evidence, front, expected):
    as_brain_host(monkeypatch, "macos")
    net = NoNetwork(monkeypatch)

    async def run():
        async with client("drive", platform="macos", decider="fake") as (ws, s):
            await send(ws, "client.state", held=[], frontmost_app="Canvas")
            await send(ws, "input.text.append", text="open Canvas")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            observed = dict(via="workspace", open="app", opened_app="Canvas", **evidence)
            await send(
                ws, "computer.command.results", results=[dict(cmd_id=c["cmd_id"], at=1, ok=True, observed=observed)]
            )
            if front:
                await send(
                    ws,
                    "client.state",
                    held=[],
                    frontmost_app=front,
                    ax_focus=dict(role="AXOutline", title="list", after_cmd=c["cmd_id"]),
                )
            await until(ws, "computer.label.updated", label="Listening")
            await asyncio.wait_for(s.job, 3)
            task = s.observed_tasks()["tasks"][0]
            assert task["state"] == ("done" if expected else "stopped")
            assert s.serial == 1

    asyncio.run(run())
    assert net.calls == []


def test_legacy_activation_waits_past_a_transient_previous_app(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    net = NoNetwork(monkeypatch)

    async def run():
        async with client("drive", platform="macos", decider="fake") as (ws, s):
            await send(ws, "input.text.append", text="open Canvas")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            focus = dict(role="AXWindow", after_cmd=c["cmd_id"])
            await send(ws, "client.state", held=[], frontmost_app="Finder", ax_focus=focus)
            observed = dict(via="workspace", open="app", opened_app="Canvas")
            result = dict(cmd_id=c["cmd_id"], at=1, ok=True, observed=observed)
            await send(ws, "computer.command.results", results=[result])
            async with asyncio.timeout(2):
                while s._activation_report is None and not s.job.done():
                    await asyncio.sleep(0)
            assert not s.job.done()
            await send(ws, "client.state", held=[], frontmost_app="Canvas", ax_focus=focus)
            await until(ws, "computer.label.updated", label="Listening")
            assert s.observed_tasks()["tasks"][0]["state"] == "done"
            assert s.serial == 1 and s._activation_report is None

    asyncio.run(run())
    assert net.calls == []


def test_native_unconfirmed_launch_is_not_retried_or_reported_as_unsent(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    net = NoNetwork(monkeypatch)

    async def run():
        async with client("drive", platform="macos", decider="fake") as (ws, s):
            await send(ws, "input.text.append", text="open Canvas")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            result = dict(
                cmd_id=c["cmd_id"], at=1, ok=False, error="effect_unknown", observed=dict(via="workspace", open="app")
            )
            await send(ws, "computer.command.results", results=[result])
            await until(ws, "error", code="unverified")
            await until(ws, "computer.label.updated", label="Listening")
            assert s.observed_tasks()["tasks"][0]["state"] == "stopped"
            assert s.serial == 1 and s._activation_report is None

    asyncio.run(run())
    assert net.calls == []
