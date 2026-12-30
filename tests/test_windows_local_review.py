"""Windows resident WS: verify retired legacy `local-` retry and intact Live Dialogue Consent."""

import asyncio

import pytest

from freefall.config import Config
from freefall.server.session import HEADER, Session
from test_protocol_spec import DEFS, FakeWS, client_says, errors, jpeg


def test_windows_non_live_act_never_emits_legacy_local_confirm_card_or_retries_same_cmd_id(monkeypatch):
    """Legacy `local-` card / same-cmd_id retry is retired (A3): non-Live `act` without
    `step.confirm_handoff` must not set `confirm_handoff`, emit `confirm.request`, or reuse `cmd_id`."""
    from brain_host import as_brain_host

    as_brain_host(monkeypatch, "windows")

    async def run():
        ws = FakeWS()
        s = Session(Config(provider="fake:demo", decider="fake"), ws)
        s.owner = True
        s.owner_proof = "1" * 64
        create = DEFS["SessionCreate"]["examples"][0] | {
            "platform": "windows",
            "capabilities": ["input.local_confirm", "draw"],
            "capture": "screen",
            "mode": "drive",
            "modes": ["drive"],
        }
        create.pop("target_app", None)
        sent = []
        await s.create(create)
        assert s.desktop is None and not s.direct_live_client
        s.media(HEADER.pack(1, 0.5, 17) + jpeg())
        await client_says(
            s, "media.frame.meta", sent, seq=17, width=128, height=96, display=1, scale=2.0, changed_rect=[]
        )
        commands = []
        cards = []

        async def dispatch():
            return await s.call("act", lines=["click 12 10"])

        work = asyncio.create_task(dispatch())
        try:
            async with asyncio.timeout(6):
                while not work.done():
                    get = asyncio.create_task(ws.queue.get())
                    await asyncio.wait((get, work), return_when=asyncio.FIRST_COMPLETED)
                    if not get.done():
                        get.cancel()
                        break
                    ev = get.result()
                    data = ev["data"]
                    if ev["type"] == "computer.commands":
                        assert not errors(ev)
                        (item,) = data["cmds"]
                        commands.append(item)
                        result = dict(
                            cmd_id=item["cmd_id"],
                            at=0.51,
                            ok=False,
                            error="local_ax_guard_confirm",
                            observed={
                                "via": "none",
                                "posted": "0",
                                "confirm_token": "a" * 64,
                                "confirm_summary": "高风险操作，请确认",
                            },
                        )
                        await client_says(s, "computer.command.results", sent, results=[result])
                    elif ev["type"] == "confirm.request":
                        cards.append(data)
                        await client_says(s, "confirm.reply", sent, confirm_id=data["confirm_id"], approved=True)
                await work
            assert len(commands) == 1
            assert "confirm_handoff" not in commands[0]
            assert cards == []
        finally:
            work.cancel()
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("phrase", ["确认", "取消", "不确认"])
def test_local_voice_never_approves_retired_local_prefix_on_server(phrase):
    from freefall.live.qwen_direct import QwenDirectLiveAgent
    from freefall.stardive.adapters import qwen_realtime
    from test_qwen_direct_session import _pcm24k_tone
    from test_qwen_live_control import Client, speech_gate

    async def run():
        import json as _json

        client = Client("success")
        emitted = []
        orig_send = client.send

        async def _capture_send(raw):
            emitted.append(_json.loads(raw))
            await orig_send(raw)

        client.send = _capture_send
        s = client.session
        s.ws = client
        agent = s.live = QwenDirectLiveAgent(
            s, adapter=qwen_realtime.QwenRealtimeAdapter("offline"), stream_audio_live=True
        )
        agent.duplex.gate = speech_gate()

        async def transcribe(pcm, **kwargs):
            assert pcm
            return phrase

        agent.duplex.transcribe = transcribe
        key = "local-c1"
        s.pending[key] = asyncio.get_running_loop().create_future()
        await agent.start()
        try:
            client.frame(1)
            agent.feed_audio(_pcm24k_tone(600), seq=60)
            await agent.duplex.events.join()
            agent.flush_audio()
            await agent.duplex.events.join()
            assert not s.pending[key].done()
            # Retired legacy `local-` cards must NOT hijack live audio into `confirm_id="local-..."` transcripts.
            assert not any(
                ev.get("type") == "live.transcript" and (ev.get("data") or {}).get("confirm_id") == key
                for ev in emitted
            )
        finally:
            s.pending.pop(key, None)
            await agent.close()

    asyncio.run(run())
