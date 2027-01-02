"""Reject empty MCP work before the bridge can open a local desktop session.

Adapted from walidboulanouar/freefall#3330 by jiangjiangshishi123 (MIT).
"""

import asyncio
from unittest.mock import AsyncMock, Mock, call

import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult, TextContent

from freefall import mcp
from freefall.config import Config
from freefall.server.session import Session


@pytest.fixture(autouse=True)
def source_edition(monkeypatch):
    monkeypatch.setattr(mcp.raixis_auth, "is_official_build", lambda: False)


CASES: list[tuple[str, dict[str, object], str | None]] = [
    ("freefall_run_task", {"text": ""}, "empty task"),
    ("freefall_run_task", {"text": "\n \t\u3000"}, "empty task"),
    ("freefall_act", {"lines": []}, "one command"),
    ("freefall_act", {"lines": ["\u3000"]}, "line 1"),
    ("freefall_act", {"lines": ["  "]}, "line 1"),
    ("freefall_act", {"lines": ['say "sample"', "\t"]}, "line 2"),
    ("freefall_act", {"lines": ['say "sample"\npress return']}, "line 1"),
    ("freefall_act", {"lines": ['say "sample"\r']}, "line 1"),
    ("freefall_decide", {"questions": []}, None),
]


def error_text(reply: CallToolResult) -> str:
    assert reply.isError and reply.content
    messages = []
    for part in reply.content:
        assert isinstance(part, TextContent)
        messages.append(part.text)
    return " ".join(messages)


@pytest.mark.parametrize(("tool", "args", "reason"), CASES)
def test_empty_or_malformed_work_never_reaches_the_bridge(tool, args, reason):
    async def run():
        bridge = AsyncMock()
        bridge.call.side_effect = AssertionError("unnecessary control request")
        async with create_connected_server_and_client_session(mcp.build(bridge)) as client:
            result = await client.call_tool(tool, args)
        bridge.call.assert_not_awaited()
        if reason is None:
            assert not result.isError and not result.content
        else:
            message = error_text(result)
            assert reason in message
            assert "sample" not in message and "Traceback" not in message

    asyncio.run(run())


def test_invalid_calls_never_request_local_capture(monkeypatch, tmp_path):
    start = Mock(side_effect=ValueError("unexpected local capture"))
    monkeypatch.setattr(Session, "_start_local_capture", start)

    async def run():
        cfg = Config(data_dir=str(tmp_path), provider="fake", decider="fake", stt="off", log_sessions=False)
        session = Session(cfg)
        assert session.local
        async with create_connected_server_and_client_session(mcp.build(session)) as client:
            outcomes = []
            for tool, args, _ in CASES:
                result = await client.call_tool(tool, args)
                outcomes.append(result.isError)
            start.assert_not_called()
            assert outcomes == [reason is not None for _, _, reason in CASES]
            assert session.capture is None and session.ring.newest() is None
            assert session.job is None and not session.tasks.list()

    asyncio.run(run())


@pytest.mark.parametrize(
    "tool,args",
    [
        ("freefall_run_task", {"text": " ", "provider": "fake", "decider": "fake"}),
        ("freefall_act", {"lines": []}),
        ("freefall_decide", {"questions": []}),
    ],
)
def test_official_login_is_checked_before_local_validation(monkeypatch, tool, args):
    monkeypatch.setattr(mcp.raixis_auth, "is_official_build", lambda: True)
    login = Mock(side_effect=ValueError("login required"))
    monkeypatch.setattr(mcp.raixis_auth, "require_official_operation", login)

    async def run():
        bridge = AsyncMock()
        async with create_connected_server_and_client_session(mcp.build(bridge)) as client:
            reply = await client.call_tool(tool, args)
        assert "login required" in error_text(reply)
        bridge.call.assert_not_awaited()
        login.assert_called_once_with(args.get("provider"), args.get("decider"))

    asyncio.run(run())


def test_nonempty_work_keeps_its_arguments_and_uses_the_bridge_once():
    async def run():
        task = "  Compare these rows\nand summarize the result.  "
        # This bridge has no Live-specific batch limit. Keep valid input intact.
        commands = ['say "sample"'] * 13
        question = {"name": "present", "kind": "predicate", "instructions": "Is the task visible?"}
        bridge = AsyncMock()
        bridge.call.side_effect = [{"task_id": 7}, ["ok"], [{"name": "present"}]]
        async with create_connected_server_and_client_session(mcp.build(bridge)) as client:
            for name, args in (
                ("freefall_run_task", {"text": task, "mode": "background"}),
                ("freefall_act", {"lines": commands}),
                ("freefall_decide", {"questions": [question]}),
            ):
                result = await client.call_tool(name, args)
                assert not result.isError
        assert bridge.call.await_args_list == [
            call("run_task", text=task, mode="background", provider=None, decider=None),
            call("act", lines=commands),
            call("decide", questions=[mcp.Decision.model_validate(question).model_dump()]),
        ]

    asyncio.run(run())
