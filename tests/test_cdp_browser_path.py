"""Exercise browser discovery with a fake launcher and no CDP traffic."""

import asyncio
from pathlib import Path

import pytest

from freefall.stardive.eval import chrome_cdp_env as chrome

MAC = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
WIN = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"


@pytest.mark.parametrize(
    "installed, override, expected",
    [
        ({WIN, EDGE}, None, WIN),
        ({EDGE}, None, EDGE),
        ({MAC}, None, MAC),
        ({WIN}, "custom-browser", "custom-browser"),
        (set(), None, None),
    ],
)
def test_cdp_launch_uses_available_browser(monkeypatch, tmp_path, installed, override, expected):
    monkeypatch.setattr(chrome, "_free_port", lambda: 1234)
    calls = []
    kwargs = {"chrome_bin": override} if override is not None else {}
    env = chrome.ChromeCDPEnv(tmp_path / "fixture.html", **kwargs)

    def capture(cmd, **kwargs):
        calls.append(cmd[0])
        raise FileNotFoundError("stop before starting any real process")

    monkeypatch.setattr(chrome.subprocess, "Popen", capture)
    with monkeypatch.context() as patch:
        patch.setattr(
            Path, "is_file", lambda path: str(path).replace("\\", "/") in {p.replace("\\", "/") for p in installed}
        )
        with pytest.raises(FileNotFoundError):
            asyncio.run(env.start())
    assert calls == ([] if expected is None else [expected])
    assert not Path(env._user_data_dir).exists()
