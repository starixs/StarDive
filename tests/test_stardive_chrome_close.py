"""Chrome shutdown must not hold up unrelated tasks on the event loop."""

import asyncio
import subprocess
import threading
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call

import pytest

from freefall.stardive.eval import chrome_cdp_env as chrome


@pytest.fixture
def browser(tmp_path, monkeypatch):
    monkeypatch.setattr(chrome, "_free_port", lambda: 1234)
    monkeypatch.setattr(chrome.tempfile, "tempdir", str(tmp_path))
    env = chrome.ChromeCDPEnv(tmp_path / "fixture.html", chrome_bin="mock")
    proc = env._proc = Mock()
    return env, proc


@pytest.mark.parametrize("slow", [False, True])
def test_wait_and_kill_do_not_block_the_loop(browser, slow):
    env, proc = browser
    threads = []

    def wait(timeout=None):
        threads.append(threading.get_ident())
        if slow and timeout is not None:
            raise subprocess.TimeoutExpired("mock", timeout)
        return 0

    proc.wait.side_effect = wait
    asyncio.run(env.close())
    proc.terminate.assert_called_once()
    assert proc.wait.call_args_list == ([call(timeout=3), call()] if slow else [call(timeout=3)])
    assert proc.kill.call_count == int(slow)
    assert threading.get_ident() not in threads
    assert env._proc is None
    assert not Path(env._user_data_dir).exists()


def test_concurrent_close_owns_socket_once(browser):
    env, proc = browser

    async def close():
        await asyncio.sleep(0)

    ws = env._ws = AsyncMock()
    ws.close.side_effect = close

    async def run():
        await asyncio.gather(env.close(), env.close())

    asyncio.run(run())
    ws.close.assert_awaited_once()
    proc.terminate.assert_called_once()
    assert not Path(env._user_data_dir).exists()


def test_shutdown_error_still_cleans_profile(browser):
    env, proc = browser
    proc.terminate.side_effect = OSError("mock terminate failure")
    with pytest.raises(OSError, match="mock terminate failure"):
        asyncio.run(env.close())
    assert not Path(env._user_data_dir).exists()
    assert env._proc is proc
    proc.terminate.side_effect = None
    asyncio.run(env.close())
    proc.wait.assert_called_once()


def test_cancelling_during_wait_keeps_ownership_until_cleanup(browser):
    env, proc = browser

    async def run():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()

        def wait(timeout):
            loop.call_soon_threadsafe(started.set)
            assert release.wait(timeout=5)

        proc.wait.side_effect = wait
        closing = asyncio.create_task(env.close())
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            closing.cancel()
            await asyncio.sleep(0)
            assert not closing.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert env._proc is None
        assert not Path(env._user_data_dir).exists()

    asyncio.run(run())
