"""A stalled loopback WebSocket must not pin an evaluation or its browser profile."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from freefall.stardive.eval import chrome_cdp_env as chrome


@pytest.mark.parametrize("operation", ["send", "close"])
def test_cdp_stalled_io_aborts_transport(monkeypatch, tmp_path, operation):
    monkeypatch.setattr(chrome, "_free_port", lambda: 1234)
    monkeypatch.setattr(chrome.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(chrome, "WS_SEND_TIMEOUT_S", 0, raising=False)
    monkeypatch.setattr(chrome, "WS_CLOSE_TIMEOUT_S", 0, raising=False)
    env = chrome.ChromeCDPEnv(tmp_path / "fixture.html", chrome_bin="mock")
    ws = env._ws = AsyncMock()
    ws.transport = Mock()
    proc = env._proc = Mock()

    async def stall(*args):
        await asyncio.Future()

    getattr(ws, operation).side_effect = stall

    async def run():
        try:
            async with asyncio.timeout(1):
                if operation == "send":
                    with pytest.raises(TimeoutError):
                        await env._cdp("Page.enable")
                    ws.recv.assert_not_awaited()
                    assert not env._cdp_lock.locked()
                await env.close()
        finally:
            if env._proc is not None:
                ws.close.side_effect = None
                await env.close()
        ws.transport.abort.assert_called_once()
        proc.wait.assert_called_once()
        assert not Path(env._user_data_dir).exists()

    asyncio.run(run())


def test_cdp_ignores_notifications_and_unrelated_replies(monkeypatch, tmp_path):
    monkeypatch.setattr(chrome, "_free_port", lambda: 1234)
    monkeypatch.setattr(chrome.tempfile, "tempdir", str(tmp_path))
    env = chrome.ChromeCDPEnv(tmp_path / "fixture.html", chrome_bin="mock")
    ws = env._ws = AsyncMock()
    ws.transport = Mock()
    ws.recv.side_effect = ['{"method":"Page.loadEventFired"}', '{"id":0}', '{"id":1,"result":{"ok":true}}']

    async def run():
        try:
            assert await env._cdp("Page.enable") == {"ok": True}
        finally:
            await env.close()
        ws.transport.abort.assert_not_called()
        ws.send.assert_awaited_once()
        ws.close.assert_awaited_once()

    asyncio.run(run())
