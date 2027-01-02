"""A new image after a stale refusal is context for replanning, not proof of a write."""

import asyncio
import json
from pathlib import Path

import pytest

from freefall.live.qwen_direct import QwenDirectLiveAgent
from test_qwen_direct_session import _StubAdapter
from test_qwen_live_control import Client


_CONTRACT = Path(__file__).resolve().parents[1] / "protocol" / "client-contract" / "error_codes.json"
_REFUSALS = {
    case["id"].split("/")[0]: case["reply"]
    for case in json.loads(_CONTRACT.read_text(encoding="utf-8"))["zero_delivery_receipt_cases"]
}


class _Peer(Client):
    def __init__(self, receipts):
        super().__init__("scripted")
        self.receipts = receipts
        self.outcomes = []
        self.updates = []

    async def send(self, raw):
        packet = json.loads(raw)
        kind, data = packet["type"], packet["data"]
        if kind == "task.updated":
            self.updates.append(data["state"])
        if kind in ("say", "error"):
            self.answers.append(data.get("text") or data.get("message"))
        if kind != "computer.commands":
            return await super().send(raw)
        (cmd,) = data["cmds"]
        self.commands.append(cmd["line"].split()[0])
        n = len(self.commands)
        refusal = self.receipts[n - 1]
        if refusal:
            result = {**_REFUSALS[refusal], "cmd_id": cmd["cmd_id"]}
        else:
            via = "pid-events" if self.session.mode == "background" else "hid-events"
            result = {"cmd_id": cmd["cmd_id"], "ok": True, "at": float(n), "observed": {"via": via, "posted": "2"}}
        await self.session.receive(json.dumps({"type": "computer.command.results", "data": {"results": [result]}}))
        # A repaint or a manual edit can change the image even after zero delivery.
        asyncio.get_running_loop().call_soon(self.frame, n + 1)


async def _exercise(lines, receipts, *, voice=False, mode="drive", next_request=False):
    peer = _Peer(receipts)
    session = peer.session
    session.mode = mode
    adapter = _StubAdapter([line + "\n" for line in lines])

    class Agent(QwenDirectLiveAgent):
        def _trace(self, kind, **fields):
            if kind == "turn_end":
                peer.outcomes.append(fields["status"])
            super()._trace(kind, **fields)

    agent = Agent(session, adapter=adapter, heartbeat_s=0.1, db_path=":memory:")
    try:
        if voice:
            session.live = agent
            await agent.start()
        else:
            session._qwen_text_agent = agent
        peer.frame(1)
        if voice:
            await agent._run_utterance(bytes(640))
        else:
            await agent.run_text_once("Fill in the example field.")
            if next_request:
                await agent.run_text_once("I filled it in myself. Describe the current screen.")
        assert len(adapter.turn_texts) == len(lines)
        assert len(peer.commands) == len(receipts)
        assert not session.pending
        return peer
    finally:
        await session.close()


@pytest.mark.parametrize(
    ("prefix", "receipts", "mode", "voice"),
    [
        (["type sample"], ["RCPT-01"], "drive", False),
        (["type sample", "wait 0"], ["RCPT-03"], "drive", False),
        (["click 500 500", "type sample"], [None, "RCPT-01"], "drive", False),
        (["type draft", "type sample"], [None, "RCPT-01"], "drive", False),
        (["type sample"], ["RCPT-01b"], "background", True),
        (["type sample", "type other"], ["RCPT-01", None], "drive", False),
    ],
    ids=["fresh-pixels", "wait", "prior-click", "prior-type", "voice-background", "different-text"],
)
def test_rejected_type_cannot_be_reported_as_completed(prefix, receipts, mode, voice):
    peer = asyncio.run(_exercise([*prefix, "done entered"], receipts, mode=mode, voice=voice))
    assert peer.commands == [line.split()[0] for line in prefix if not line.startswith("wait ")]
    assert "done" not in peer.updates
    assert peer.outcomes == ["unknown"]
    assert len(peer.answers) == 1 and peer.answers[0].startswith("未能核实文字")


@pytest.mark.parametrize(
    ("lines", "receipts", "outcome", "reply"),
    [
        (["type sample", "type sample", "done entered"], ["RCPT-01", None], "done", "entered"),
        (["type sample", "done entered"], [None], "done", "entered"),
        (["done already"], [], "done", "already"),
        (["type sample", "wait 0", "type sample", "done entered"], ["RCPT-01", None], "done", "entered"),
        (["type sample", "ask Which field?"], ["RCPT-01"], "asked", "Which field?"),
    ],
)
def test_rejected_type_preserves_recovery_and_questions(lines, receipts, outcome, reply):
    peer = asyncio.run(_exercise(lines, receipts))
    assert peer.commands == ["type"] * len(receipts)
    assert peer.outcomes == [outcome]
    assert peer.answers == [reply]
    assert peer.updates == (["active", "done"] if outcome == "done" else [])


def test_user_edit_does_not_credit_a_stale_write_or_taint_the_next_request():
    peer = asyncio.run(_exercise(["type sample", "done entered", "done visible"], ["RCPT-01"], next_request=True))
    assert peer.commands == ["type"]
    assert peer.outcomes == ["unknown", "done"]
    assert len(peer.answers) == 2 and peer.answers[0] != "entered" and peer.answers[1] == "visible"
    assert peer.updates == ["active", "done"]


def test_plain_summary_cannot_clear_a_stale_write():
    peer = asyncio.run(_exercise(["type sample", "The field is populated."], ["RCPT-01"]))
    assert peer.commands == ["type"]
    assert peer.outcomes == ["unknown"] and "done" not in peer.updates
    assert len(peer.answers) == 1 and peer.answers[0].startswith("未能核实文字")
