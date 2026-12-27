"""A legacy Windows local-only request cannot start or fall through to a hosted call."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from freefall.server.session import LiveStartError, Session


def test_refuse_legacy_local_live_before_provider_selection(monkeypatch):
    monkeypatch.setenv("STARDIVE_LIVE", "1")
    monkeypatch.setenv("STARDIVE_WINDOWS_ASR", "sensevoice:small")
    session = SimpleNamespace(emit=AsyncMock())
    with pytest.raises(LiveStartError, match="本机转写不支持连续语音"):
        asyncio.run(Session.live_start(session))
    assert session.emit.await_args.args == ("live.state",)
    assert session.emit.await_args.kwargs["on"] is False
