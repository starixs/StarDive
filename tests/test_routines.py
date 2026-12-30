"""A synthetic app drives real session jobs. No WebSocket, capture, input or model service."""

import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.server.session import HEADER, Session
from test_protocol_spec import client_says, errors, jpeg
from test_routine_steps import BUTTON, FIELD, SEND, search, table


class App:
    def __init__(self, tmp_path):
        self.events = []
        self.sent = []
        self.commands = []
        self.approve = True
        self.reply = {"ok": True}
        self.after = None
        self.auto_frame = False
        self.blocked = asyncio.Event()
        self.session = Session(
            Config(
                provider="fake",
                decider="fake",
                data_dir=str(tmp_path),
                app_response_timeout_s=0.1,
                log_sessions=True,
                runs_dir=str(tmp_path / "logs"),
                stt="fake:Run weekly report.",
            ),
            self,
        )

    async def receive(self, kind, **data):
        await client_says(self.session, kind, self.sent, **data)

    async def send(self, message):
        event = json.loads(message)
        self.events.append(event)
        data = event["data"]
        if event["type"] == "computer.commands":
            cmd = data["cmds"][0]
            self.commands.append(cmd)
            if self.after:
                self.after = self.after(self)
            elif self.auto_frame and cmd["line"].startswith(("press ", "type ", "click ")):
                seq = self.session.ring.seq + 1
                self.session.media(HEADER.pack(1, 0.1 + seq * 0.05, seq) + jpeg(color="gray" if seq % 2 else "silver"))
                if (latest := self.session.elements.latest) is not None:
                    self.session.elements.receive(
                        dict(table=latest.table, frame_seq=seq, frame=[latest.width, latest.height], unchanged=True)
                    )
            if self.reply is None:
                self.blocked.set()
                return
            reply, self.reply = self.reply, {"ok": True}
            observed = {"via": "hid-events"} if reply.get("ok", True) else {"via": "none"}
            await self.receive(
                "computer.command.results",
                results=[dict(cmd_id=cmd["cmd_id"], at=0.5, observed=observed, **reply)],
            )
        elif event["type"] == "confirm.request":
            if self.approve is None:
                self.blocked.set()
                return
            await self.receive("confirm.reply", confirm_id=data["confirm_id"], approved=self.approve)

    def frame(self, *elements):
        seq = self.session.ring.seq + 1
        # A post-Esc frame must be strictly later, even on a coarse Windows clock.
        self.session.clock.t0_mono -= 0.05
        self.session.media(HEADER.pack(1, 0.1, seq) + jpeg())
        self.session.elements.put(table(*elements, seq=seq))

    def data(self, kind):
        return [e["data"] for e in self.events if e["type"] == kind]

    @property
    def lines(self):
        return [c["line"] for c in self.commands]

    async def register(self, plan=None, name="weekly report"):
        plan = plan or search().candidate("done").payload()
        await self.receive("routines.set", routines=[dict(name=name, plan=plan)])

    async def ask(self, text="run weekly report", **kwargs):
        await self.receive("input.text.append", text=text, **kwargs)
        await asyncio.wait_for(self.session.job, timeout=4)
        return self.data("task.updated")[-1]


@asynccontextmanager
async def app(tmp_path, monkeypatch, *, mode="drive", enabled=True):
    def unexpected(*args):
        pytest.fail("a clean replay must not construct a planner")

    monkeypatch.setattr("freefall.server.session.get_provider", unexpected)
    monkeypatch.setattr("freefall.server.session.get_decider", lambda *_: FakeDecider({"step_done": 1.0}))
    client = App(tmp_path)
    client.auto_frame = True
    try:
        await client.session.create(dict(mode=mode, modes=[mode], capabilities=["routines"] if enabled else []))
        client.frame(FIELD, BUTTON, SEND)
        yield client
        for event in client.events:
            assert not errors(event), errors(event)
    finally:
        await client.session.close()


def test_saved_routines_are_refused_in_single_screen_mode(tmp_path, monkeypatch):
    async def run():
        async with app(tmp_path, monkeypatch) as client:
            created = client.data("session.created")[0]
            assert "routines" not in created
            with pytest.raises(ValueError, match="single-screen"):
                await client.register()
            assert not client.commands

    asyncio.run(run())
