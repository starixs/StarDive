"""Exercise ACP over real pipes without a Google account."""

import asyncio
import sys

import pytest

from freefall.cli import _key_vendor
from freefall.providers import Frame, Message, ProviderError, get_provider
from freefall.providers import antigravity as agy


def test_registry():
    assert get_provider("antigravity:").name == "agy:default"
    assert get_provider("agy:flash").model == "flash"
    assert _key_vendor("agy:default") is None
    assert _key_vendor("antigravity:") is None


@pytest.mark.parametrize("stop", ["end_turn", "cancelled"])
def test_acp(tmp_path, monkeypatch, stop):
    exe = tmp_path / "agy"
    exe.write_text(
        f"#!{sys.executable}\n"
        + """
import json, os, sys
assert sys.argv[1:] == ["acp"]
assert "GEMINI_API_KEY" not in os.environ
assert "AGY_AUTO_APPROVE" not in os.environ
def read():
    return json.loads(sys.stdin.readline())
def send(**kwargs):
    print(json.dumps(dict(jsonrpc="2.0", **kwargs)), flush=True)
def expect(method, result):
    msg = read()
    assert msg["method"] == method
    send(id=msg["id"], result=result)
    return msg["params"]
expect("initialize", {"protocolVersion": 1, "agentCapabilities": {"promptCapabilities": {"image": True}}})
session = expect("session/new", {"sessionId": "s"})
assert os.path.samefile(session["cwd"], os.getcwd()) and session["mcpServers"] == []
assert expect("session/set_model", {})["modelId"] == "flash"
prompt = read()
assert prompt["method"] == "session/prompt"
blocks = prompt["params"]["prompt"]
assert "hello" in blocks[0]["text"]
assert blocks[1]["data"] == "YWJj"
send(id=80, method="session/request_permission", params={})
assert read()["result"]["outcome"]["outcome"] == "cancelled"
send(id=81, method="fs/read_text_file", params={})
assert read()["error"]["code"] == -32601
for text in ["cli", "ck 1 2"]:
    update = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}
    send(method="session/update", params={"sessionId": "s", "update": update})
send(id=prompt["id"], result={"stopReason": STOP})
""".replace("STOP", repr(stop))
    )
    exe.chmod(0o700)
    monkeypatch.setenv("GEMINI_API_KEY", "fake")
    monkeypatch.setenv("AGY_AUTO_APPROVE", "true")
    monkeypatch.setattr(agy.accounts, "check", lambda cli: agy.accounts.SIGNED_IN)
    monkeypatch.setattr(agy.accounts, "find", lambda cli: str(exe))

    async def run():
        stream = get_provider("agy:flash").stream([Message("user", "hello")], images=[Frame(b"abc", 2, 2, 0)])
        return [part async for part in stream]

    if stop == "end_turn":
        assert asyncio.run(run()) == ["click 1 2"]
    else:
        with pytest.raises(ProviderError, match="complete plan"):
            asyncio.run(run())


@pytest.mark.parametrize("state", [agy.accounts.MISSING, agy.accounts.SIGNED_OUT, agy.accounts.TIMED_OUT])
def test_unavailable_account(monkeypatch, state):
    monkeypatch.setattr(agy.accounts, "check", lambda cli: state)
    monkeypatch.setattr(agy.accounts, "find", lambda cli: pytest.fail("unexpected ACP launch"))
    with pytest.raises(ProviderError, match="agy login"):
        asyncio.run(anext(get_provider("agy:").stream([])))
