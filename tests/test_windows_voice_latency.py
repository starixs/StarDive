"""Removed legacy STARDIVE_WINDOWS_ASR env branch no longer blocks live_start."""

import asyncio
from unittest.mock import AsyncMock

from freefall.config import Config
from freefall.server.session import Session


def test_legacy_windows_asr_env_does_not_block_live_start(monkeypatch):
    monkeypatch.setenv("STARDIVE_LIVE", "1")
    monkeypatch.setenv("STARDIVE_WINDOWS_ASR", "sensevoice:small")

    async def run():
        s = Session(Config(provider="fake", decider="fake"))
        try:
            s.emit = AsyncMock()
            s.live = object()
            await s.live_start()
            s.emit.assert_awaited_once()
            assert s.emit.await_args.args == ("live.state",)
            assert s.emit.await_args.kwargs["on"] is True
        finally:
            s.live = None
            await s.close()

    asyncio.run(run())
