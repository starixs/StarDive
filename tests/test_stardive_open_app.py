"""Synthetic voice and both wire boundaries, with no desktop or model connection."""

import asyncio
import json
from pathlib import Path

import pytest

from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import HEADER
from freefall.stardive.dsl import parse_dsl_line
from test_qwen_direct_session import _jpeg, _pcm24k_tone
from test_stardive_private_replay import isolate_replays as isolate_replays
from test_stardive_private_replay import setup


def _assert_open_policy(instructions):
    # Bind the safety clauses to the open rule rather than matching unrelated text.
    [rule] = [line for line in instructions.splitlines() if "open 应用名" in line]
    assert "单独输出" in rule
    assert "新画面" in rule and "核实目标" in rule
    assert "结果未知不要重试" in rule


def test_live_open_prompt_contract(monkeypatch):
    fixture = Path(__file__).resolve().parents[1] / "protocol/client-contract/open_resolution.json"
    cases = json.loads(fixture.read_text(encoding="utf-8"))["live_app_prompt"]
    assert {(c["platform"], c["mode"]) for c in cases} == {
        (platform, mode) for platform in ("macos", "windows") for mode in ("drive", "background")
    }
    for case in cases:
        session, _, _ = setup(monkeypatch)
        session.platform = case["platform"]
        session.mode = case["mode"]
        session.modes.add(session.mode)
        session.capabilities.add("input.open_app")
        agent = QwenDirectLiveAgent(session, db_path=":memory:")
        try:
            prompt = agent._effective_base_prompt()
            assert ("- open APP_NAME" in prompt) is case["offer"], case
            if case["offer"]:
                _assert_open_policy(prompt)
            else:
                assert "open 应用名" not in prompt
        finally:
            agent.context.store.close()


def test_application_name_only():
    for bad in (
        "打开 Quartz Finch",
        "please open Quartz Finch",
        "Open the window",
        "open",
        "open ~/Library",
        "open /tmp",
        "open https://example.org",
        "open example.org",
        "open file:foo",
        "open Downloads",
        'open "Downloads "',
        "open Desktop.exe",
        "open home folder",
        "open foo.sh",
        "open foo.bar.exe",
        "open .exe",
        r"open C:\Windows\cmd.exe",
        r"open \\attacker\share\evil.exe",
        "open $(id)",
        'open "X"; echo Y',
        "open ..",
    ):
        assert parse_dsl_line(bad) is None
    assert parse_dsl_line('open "Quartz Finch"') is not None
    assert parse_dsl_line("open Quartz Finch").args == {"text": "Quartz Finch"}
    assert parse_dsl_line("open chrome.exe").args == {"text": "chrome"}
    assert parse_dsl_line('open "msedge.exe"').args == {"text": "msedge"}
    assert parse_dsl_line("1. open Quartz Finch").args == {"text": "Quartz Finch"}
    assert parse_dsl_line("`open Quartz Finch`").args == {"text": "Quartz Finch"}
    assert parse_dsl_line('Open "Quartz Finch"').args == {"text": "Quartz Finch"}


@pytest.mark.parametrize(
    "case",
    [
        "drive",
        "background",
        "local",
        "windows",
        "linux",
        "unknown",
        "bypass",
        "wrong_front",
        "correct",
        "retry",
        "missing",
        "folder",
        "frozen",
        "takeover",
        "invalid",
        "late",
        "lost",
        "repeat",
    ],
)
def test_open_wire(case, monkeypatch):
    async def run():
        s, app, peer = setup(monkeypatch)
        s.platform = case if case in ("windows", "linux") else "macos"
        if case == "drive":
            s.platform, s.live_mac_client = None, True
        if case == "unknown":
            s.platform = None
        if case == "background":
            s.mode = case
            s.modes.add(case)
        if case == "local":
            s.local = True
        peer.answers = iter(["open Quartz Finch\nclick 900 900\ndone stale", "click 500 500", "done checked"])
        if case == "invalid":
            peer.answers = iter(["open ~/Library\nclick 900 900"])
        if case == "repeat":
            peer.answers = iter(["open Quartz Finch", "open QUARTZ FINCH"])
        if case == "lost":
            deliver = peer.send

            async def switch_focus(raw):
                if commands and json.loads(raw)["type"] == "response.create":
                    await s.receive(
                        json.dumps({"type": "client.state", "data": {"frontmost_bundle": "org.test.Other"}})
                    )
                await deliver(raw)

            monkeypatch.setattr(peer, "send", switch_focus)
        commands = []
        sent = asyncio.Event()
        original = app.send

        def frame(seq):
            s.media(HEADER.pack(1, float(seq), seq) + _jpeg(640, 400, (seq * 30, 0, 0)))

        async def send(raw):
            msg = json.loads(raw)
            if msg["type"] != "computer.commands":
                return await original(raw)
            (item,) = msg["data"]["cmds"]
            assert item["frame_seq"] == len(commands) + 1
            commands.append(item["line"])
            sent.set()
            if case == "takeover":
                return
            observed = {"open": "app"} if len(commands) == 1 else {}
            if observed and case != "background":
                observed.update(opened_bundle="org.test.Finch", opened_app="Quartz Finch")
            if case == "correct" and len(commands) == 2:
                observed.update(open="app", opened_bundle="org.test.Other", opened_app="Other")
            if case == "folder":
                observed["open"] = "folder"
            if case == "missing":
                observed.clear()
            result = dict(cmd_id=item["cmd_id"], ok=True, observed=observed)
            await s.receive(json.dumps({"type": "computer.command.results", "data": {"results": [result]}}))
            bundle = "org.test.Other" if case in ("wrong_front", "background", "correct", "retry") else "org.test.Finch"
            if case == "late" and len(commands) == 1:

                async def later():
                    frame(2)
                    await asyncio.sleep(0)
                    await s.receive(json.dumps({"type": "client.state", "data": {"frontmost_bundle": bundle}}))

                asyncio.create_task(later())
                return
            await s.receive(
                json.dumps(
                    {"type": "client.state", "data": {"frontmost_bundle": bundle, "frontmost_app": "Quartz Finch"}}
                )
            )
            if case != "frozen":
                asyncio.get_running_loop().call_soon(frame, len(commands) + 1)

        monkeypatch.setattr(app, "send", send)
        agent = s.live = QwenDirectLiveAgent(s, heartbeat_s=0.1, bypass_gate=case == "bypass")
        await agent.start()
        try:
            # The first request, not start(), sends session.update.
            assert not peer.sent
            frame(1)
            async with asyncio.timeout(3):
                agent._queue.put_nowait(("utterance", (_pcm24k_tone(), False)))
                while agent.turn is None:
                    await asyncio.sleep(0)
                if case == "takeover":
                    await sent.wait()
                    await s.receive(
                        json.dumps(
                            {"type": "computer.input.nack", "data": {"scope": "user-input", "cmd_ids": [s.cmd_id]}}
                        )
                    )
                await asyncio.gather(agent.turn, return_exceptions=case == "takeover")
            instructions = peer.sent[0]["session"]["instructions"]
            allowed = case in (
                "drive",
                "background",
                "wrong_front",
                "correct",
                "retry",
                "missing",
                "folder",
                "frozen",
                "takeover",
                "invalid",
                "late",
                "lost",
                "repeat",
            )
            assert ("- open " in instructions) == allowed
            assert any(m["type"] == "input_audio_buffer.append" for m in peer.sent)
            expected = ['open "Quartz Finch"'] if allowed and case != "invalid" else []
            if case in ("drive", "background", "late"):
                expected.append("click 320 200")
            assert commands == expected
            assert not s.pending and not s.acting
            if case in ("wrong_front", "missing", "folder", "frozen", "correct", "retry"):
                assert agent.stats["last_error"] == "effect_unknown"
                assert sum(m["type"] == "response.create" for m in peer.sent) == 1
            if case in ("correct", "retry"):
                peer.answers = iter(["open Other" if case == "correct" else "open QUARTZ FINCH", "done checked"])
                await agent._run_utterance(_pcm24k_tone(), interrupted=True)
                expected.append('open "Other"' if case == "correct" else 'open "QUARTZ FINCH"')
                if case == "retry":
                    assert agent.stats["last_error"] == "effect_unknown"
                assert commands == expected
                assert sum(m["type"] == "response.create" for m in peer.sent) == (3 if case == "correct" else 2)
            if allowed:
                _assert_open_policy(instructions)
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "case",
    [
        "drive_ok",
        "phase2",
        "lost",
        "wrong_front",
        "frozen",
        "not_found_fallback",
        "background_denied",
        "non_desktop_denied",
    ],
)
def test_windows_desktop_open_wire(case, monkeypatch):
    import brain_host

    async def run():
        s, app, peer = setup(monkeypatch)
        brain_host.as_brain_host(monkeypatch, "windows")
        s.platform = "windows"
        s.desktop = None
        if case != "non_desktop_denied":
            s.capabilities.add("input.open_app")
        s.capabilities.add("ax.query")
        if case == "background_denied":
            s.mode = "background"
            s.modes.add("background")

        if case == "not_found_fallback":
            peer.answers = iter(["open Douyin", "click 500 500", "done fallback"])
        else:
            peer.answers = iter(["open Quartz Finch\nclick 900 900\ndone stale", "click 500 500", "done checked"])

        if case == "lost":
            deliver = peer.send

            async def switch_focus(raw):
                if commands and json.loads(raw)["type"] == "response.create":
                    await s.receive(json.dumps({"type": "client.state", "data": {"frontmost_bundle": "other.exe"}}))
                await deliver(raw)

            monkeypatch.setattr(peer, "send", switch_focus)

        commands = []
        original = app.send

        def frame(seq):
            s.media(HEADER.pack(1, float(seq), seq) + _jpeg(640, 400, (seq * 30, 0, 0)))

        async def send(raw):
            msg = json.loads(raw)
            if msg["type"] == "ax.query":
                state = "background" if case == "wrong_front" else "foreground"
                await s.receive(
                    json.dumps(
                        {
                            "type": "ax.result",
                            "data": {"query_id": msg["data"]["query_id"], "open_state": state},
                        }
                    )
                )
                return
            if msg["type"] != "computer.commands":
                return await original(raw)
            (item,) = msg["data"]["cmds"]
            commands.append(item["line"])
            if case == "not_found_fallback" and len(commands) == 1:
                result = dict(cmd_id=item["cmd_id"], ok=False, error="open_not_found")
                await s.receive(json.dumps({"type": "computer.command.results", "data": {"results": [result]}}))
                return
            observed = (
                {"via": "windows-app", "open": "app", "opened_app": "Quartz Finch"}
                if item["line"].startswith("open ")
                else {"via": "hid-events"}
            )
            result = dict(cmd_id=item["cmd_id"], ok=True, observed=observed)
            await s.receive(json.dumps({"type": "computer.command.results", "data": {"results": [result]}}))
            bundle = "other.exe" if case == "wrong_front" else "finch.exe"
            await s.receive(json.dumps({"type": "client.state", "data": {"frontmost_bundle": bundle}}))
            if case != "frozen":
                asyncio.get_running_loop().call_soon(frame, len(commands) + 1)

        monkeypatch.setattr(app, "send", send)
        agent = s.live = QwenDirectLiveAgent(s, heartbeat_s=0.15)
        await agent.start()
        try:
            # The first request, not start(), sends session.update.
            assert not peer.sent
            frame(1)
            async with asyncio.timeout(3):
                agent._queue.put_nowait(("utterance", (_pcm24k_tone(), False)))
                while agent.turn is None:
                    await asyncio.sleep(0)
                await agent.turn
            instructions = peer.sent[0]["session"]["instructions"]
            allowed = case not in ("background_denied", "private_denied", "non_desktop_denied")
            assert ("- open " in instructions) == allowed
            if not allowed:
                assert commands == []
            elif case in ("drive_ok", "phase2"):
                assert commands == ['open "Quartz Finch"', "click 320 200"]
            elif case == "not_found_fallback":
                assert commands == ['open "Douyin"', "click 320 200"]
                assert agent.stats["last_error"] == ""
            elif case == "lost":
                assert commands == ['open "Quartz Finch"']
            else:
                assert commands == ['open "Quartz Finch"']
                assert agent.stats["last_error"] == "effect_unknown"
            if allowed:
                _assert_open_policy(instructions)
        finally:
            await agent.close()

    asyncio.run(run())


def test_windows_invalid_open_recovers_and_marks_acting_transcript(monkeypatch):
    import brain_host

    async def run():
        s, app, peer = setup(monkeypatch)
        brain_host.as_brain_host(monkeypatch, "windows")
        s.platform = "windows"
        s.desktop = None
        s.capabilities.update({"ax.query", "input.open_app"})
        peer.answers = iter(["open https://example.org\nclick 900 900", "open 浏览器", "done 已打开浏览器"])

        commands = []
        original = app.send

        def frame(seq):
            s.media(HEADER.pack(1, float(seq), seq) + _jpeg(640, 400, (seq * 30, 0, 0)))

        async def send(raw):
            msg = json.loads(raw)
            if msg["type"] == "ax.query":
                await s.receive(
                    json.dumps(
                        {
                            "type": "ax.result",
                            "data": {"query_id": msg["data"]["query_id"], "open_state": "foreground"},
                        }
                    )
                )
                return
            if msg["type"] != "computer.commands":
                return await original(raw)
            (item,) = msg["data"]["cmds"]
            commands.append(item["line"])
            result = dict(
                cmd_id=item["cmd_id"],
                ok=True,
                observed={"via": "windows-app", "open": "app", "opened_app": "浏览器"},
            )
            await s.receive(json.dumps({"type": "computer.command.results", "data": {"results": [result]}}))
            asyncio.get_running_loop().call_soon(frame, len(commands) + 1)

        monkeypatch.setattr(app, "send", send)
        agent = s.live = QwenDirectLiveAgent(s, heartbeat_s=0.15)
        await agent.start()
        try:
            frame(1)
            async with asyncio.timeout(3):
                agent._queue.put_nowait(("utterance", (_pcm24k_tone(), False)))
                while agent.turn is None:
                    await asyncio.sleep(0)
                await agent.turn
            # Invalid URL open never dispatched trailing click, then recovered to `open "浏览器"`.
            assert commands == ['open "浏览器"']
            transcripts = [
                m["data"] for m in app.messages if m.get("type") == "live.transcript" and m["data"]["role"] == "user"
            ]
            assert transcripts == []
            assert any(
                m.get("type") == "live.activity" and m["data"] == {"who": "user", "active": False} for m in app.messages
            )
            assert any(
                m.get("type") == "computer.label.updated" and m["data"] == {"label": "Listening"} for m in app.messages
            )
        finally:
            await agent.close()

    asyncio.run(run())


def test_spectral_vad_caps_continuous_speech():
    import struct
    from freefall.stardive.audio import CHUNK_BYTES, SpectralSileroVAD

    vad = SpectralSileroVAD(max_speech_ms=200)
    # 500 Hz tone chunk: passes spectral speech band & ZCR checks with high RMS.
    import math

    samples = [int(4000 * math.sin(2 * math.pi * 500 * i / 16000)) for i in range(CHUNK_BYTES // 2)]
    chunk = struct.pack(f"<{len(samples)}h", *samples)
    utt = None
    for _ in range(25):
        utt = vad.feed(chunk)
        if utt is not None:
            break
    assert utt is not None
    assert utt.duration_ms >= 200


def test_windows_open_needs_location_preserved_and_recovers(monkeypatch):
    import brain_host
    from freefall.live.seed_trace import error_code

    assert error_code("open_needs_location") == "open_needs_location"
    assert error_code("ambiguous_app") == "ambiguous_app"
    assert error_code("unsupported_app") == "unsupported_app"

    async def run():
        s, app, peer = setup(monkeypatch)
        brain_host.as_brain_host(monkeypatch, "windows")
        s.platform = "windows"
        s.desktop = None
        s.capabilities.update({"ax.query", "input.open_app"})
        peer.answers = iter(["open Microsoft Edge", "done 已切到任务栏图标打开。"])
        commands: list[str] = []
        original = app.send

        def frame(seq):
            s.media(HEADER.pack(1, float(seq), seq) + _jpeg(640, 400, (seq * 30, 0, 0)))

        async def send(raw: str):
            msg = json.loads(raw)
            if msg["type"] != "computer.commands":
                return await original(raw)
            (item,) = msg["data"]["cmds"]
            commands.append(item["line"])
            result = dict(cmd_id=item["cmd_id"], ok=False, error="open_needs_location")
            await s.receive(json.dumps({"type": "computer.command.results", "data": {"results": [result]}}))

        monkeypatch.setattr(app, "send", send)
        agent = s.live = QwenDirectLiveAgent(s, heartbeat_s=0.15)
        await agent.start()
        try:
            frame(1)
            async with asyncio.timeout(3):
                agent._queue.put_nowait(("utterance", (_pcm24k_tone(), False)))
                while agent.turn is None:
                    await asyncio.sleep(0)
                await agent.turn
            assert commands == ['open "Microsoft Edge"']
            assert agent.stats["last_error"] == ""
            sent_texts = [
                part.get("text", "")
                for ev in peer.sent
                if ev.get("type") == "conversation.item.create"
                for part in ev.get("item", {}).get("content", [])
                if part.get("type") == "input_text"
            ]
            assert any("任务栏或托盘" in t for t in sent_texts)
            replies = [
                m["data"]["text"]
                for m in app.messages
                if m.get("type") == "live.transcript" and m["data"]["role"] == "agent"
            ]
            assert replies == ["已切到任务栏图标打开。"]
        finally:
            await agent.close()

    asyncio.run(run())


def test_windows_roi_mutation_reobserves_then_dispatches_once(monkeypatch):
    import brain_host

    async def run():
        s, app, peer = setup(monkeypatch)
        brain_host.as_brain_host(monkeypatch, "windows")
        s.platform = "windows"
        s.desktop = None
        s.capabilities.add("ax.query")
        peer.answers = iter(["click 500 500", "click 500 500", "done 已点击目标。"])
        commands: list[str] = []
        original = app.send

        def frame(seq, color):
            s.media(HEADER.pack(1, float(seq), seq) + _jpeg(640, 400, color))

        step_calls = 0
        orig_stream = QwenDirectLiveAgent._dispatch_dsl

        async def send(raw: str):
            msg = json.loads(raw)
            if msg["type"] != "computer.commands":
                return await original(raw)
            (item,) = msg["data"]["cmds"]
            commands.append(item["line"])
            result = dict(cmd_id=item["cmd_id"], ok=True, observed={"via": "hid-events"})
            await s.receive(json.dumps({"type": "computer.command.results", "data": {"results": [result]}}))
            asyncio.get_running_loop().call_soon(frame, 3, (10, 200, 10))

        # Push a mutated newer frame right before the first click dispatch to trigger ROI guard.
        async def wrapped_dispatch(self, cmd, raw_frame, frame_ts, **kw):
            nonlocal step_calls
            if cmd.verb == "click":
                step_calls += 1
                if step_calls == 1:
                    frame(2, (240, 240, 240))
            return await orig_stream(self, cmd, raw_frame, frame_ts, **kw)

        monkeypatch.setattr(app, "send", send)
        monkeypatch.setattr(QwenDirectLiveAgent, "_dispatch_dsl", wrapped_dispatch)
        agent = s.live = QwenDirectLiveAgent(s, heartbeat_s=0.15)
        await agent.start()
        try:
            frame(1, (20, 20, 20))
            async with asyncio.timeout(3):
                agent._queue.put_nowait(("utterance", (_pcm24k_tone(), False)))
                while agent.turn is None:
                    await asyncio.sleep(0)
                await agent.turn
            assert agent.stats["roi_blocks"] == 1
            assert commands == ["click 320 200"]
            assert step_calls == 2
            replies = [
                m["data"]["text"]
                for m in app.messages
                if m.get("type") == "live.transcript" and m["data"]["role"] == "agent"
            ]
            assert replies == ["已点击目标。"]
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("via", ["workspace", "windows-app"])
def test_windows_open_app_accepts_canonical_workspace_and_legacy_windows_app_and_traces_workspace(monkeypatch, via):
    """A6: canonical workspace open receipt and legacy windows-app compatibility both record open_cmd_id and trace workspace."""
    import brain_host
    from freefall.commands import parse_line
    from freefall.server.dispatch import LiveStep, WireSink
    from freefall.types import DisplayGeometry, Frame

    brain_host.as_brain_host(monkeypatch, "windows")

    async def run():
        s, app, _peer = setup(monkeypatch)
        s.platform = "windows"
        s.desktop = None
        s.capabilities.update({"ax.query", "input.open_app"})
        s.owner = True
        geom = DisplayGeometry(display_id=1, x=0.0, y=0.0, width_pt=640.0, height_pt=400.0, scale=1.0)
        raw_frame = Frame(jpeg=_jpeg(640, 400, (10, 20, 30)), width=640, height=400, t=1.0, seq=1, display=geom)
        raw_frame.meta.update({"meta_received": True, "display": 1, "region": [0, 0, 640, 400]})
        s.ring.push(raw_frame)
        s.cmd_id = "c_open_1"

        traces: list[dict] = []

        async def fake_request(cmd_id, ev, timeout, *, cmds):
            assert ev == "computer.commands" and len(cmds) == 1
            return {
                "cmd_id": cmd_id,
                "ok": True,
                "at": 1.1,
                "observed": {"via": via, "open": "app", "opened_app": "Notepad"},
            }

        monkeypatch.setattr(s, "request", fake_request)
        sink = WireSink(s)
        sink.trace_receipt = lambda **kw: traces.append(kw)
        step = LiveStep(raw_frame, "drive")
        sink.live_step = step

        res = await sink.execute(parse_line('open "Notepad"'), raw_frame)
        assert res.error is None
        assert sink.open_receipt is not None
        assert step.opened == ("Notepad", None)
        assert step.open_cmd_id == sink.open_receipt
        assert traces and traces[-1]["via"] == "workspace"

        # Mismatched opened_app still fails closed with focus_unverified.
        async def bad_request(cmd_id, ev, timeout, *, cmds):
            return {
                "cmd_id": cmd_id,
                "ok": True,
                "at": 1.2,
                "observed": {"via": via, "open": "app", "opened_app": "OtherApp"},
            }

        monkeypatch.setattr(s, "request", bad_request)
        step2 = LiveStep(raw_frame, "drive")
        sink.live_step = step2
        res2 = await sink.execute(parse_line('open "Notepad"'), raw_frame)
        assert res2.error == "focus_unverified"

        # SeedAction.trace_command also normalizes legacy windows-app -> workspace.
        from types import SimpleNamespace
        from freefall.live.seed_agent import SeedAction

        recorded: list[tuple[str, dict]] = []
        fake_agent = SimpleNamespace(_record=lambda phase, **kw: recorded.append((phase, kw)))
        fake_sent = SimpleNamespace(frame=raw_frame, view=SimpleNamespace(seq=1))
        action = SeedAction(fake_agent, fake_sent, reply="r1", step=1)
        action.trace_command(
            "ack",
            parse_line('open "Notepad"'),
            reply={"ok": True, "observed": {"via": via, "open": "app", "opened_app": "Notepad"}},
            serial=1,
        )
        assert recorded and recorded[-1][1]["via"] == "workspace"

    asyncio.run(run())


def test_dispatch_handles_suffixed_canonical_rust_errors(monkeypatch):
    """P1-5: suffixed ax_focus_failed and mode_unavailable errors trigger exact canonical branches."""
    from types import SimpleNamespace
    from freefall.brain.loop import Brain
    from freefall.clock import SessionClock
    from freefall.commands import Command, parse_line
    from freefall.decide.fake import FakeDecider
    from freefall.providers.fake import FakeProvider
    from freefall.safety.killswitch import KillSwitch
    from freefall.server.dispatch import SessionBrain, WireGate, WireSink
    from freefall.types import DisplayGeometry, Frame

    async def run():
        s, _app, _peer = setup(monkeypatch)
        geom = DisplayGeometry(display_id=1, x=0.0, y=0.0, width_pt=640.0, height_pt=400.0, scale=1.0)
        raw_frame = Frame(jpeg=_jpeg(640, 400, (10, 20, 30)), width=640, height=400, t=1.0, seq=1, display=geom)
        raw_frame.meta.update({"meta_received": True, "display": 1, "region": [0, 0, 640, 400]})
        s.ring.push(raw_frame)

        def make_brain(err_text: str) -> SessionBrain:
            decider = FakeDecider()
            brain = SessionBrain(
                provider=FakeProvider(script=[]),
                decider=decider,
                ring=s.ring,
                executor=WireSink(s),
                gate=WireGate(s, decider),
                clock=SessionClock(),
                killswitch=KillSwitch(),
                printer=lambda msg: None,
            )
            brain.task = "test"
            brain._err_text = err_text
            return brain

        async def fake_super_dispatch(self, cmd, timing, frame, assessment=None, plan=None):
            timing.extra["error"] = self._err_text

        monkeypatch.setattr(Brain, "_dispatch", fake_super_dispatch)

        def make_timing():
            return SimpleNamespace(
                extra={},
                clocks=lambda: {
                    "observation": 0.0,
                    "transport": 0.0,
                    "inference": 0.0,
                    "line": 0.0,
                    "dispatch": 0.0,
                    "app_response": 0.0,
                    "feedback": 0.0,
                },
            )

        # 1. Suffixed ax_focus_failed on ui_ visible control recovers visually instead of killing task.
        b1 = make_brain("ax_focus_failed: uia focus: access denied")
        el_cmd = Command(
            "el_press",
            {"table": "ui_1", "id": 1, "element": {"x": 100, "y": 100, "w": 40, "h": 20}},
            "el_press ui_1 1",
        )
        b1.gate.control_table = "ui_1"
        b1.gate.control_command = el_cmd
        await b1._dispatch(el_cmd, make_timing(), raw_frame)
        assert not b1.killswitch.stopped
        assert b1._recoveries == 1
        assert b1.feedback and "ax_focus_failed" in b1.feedback[-1]

        # 2. Suffixed mode_unavailable triggers dedicated paused/mode-mismatch killswitch message.
        for err in ("mode_unavailable: stopped", "mode_unavailable: input hooks are lost"):
            b2 = make_brain(err)
            await b2._dispatch(parse_line("click 100 100"), make_timing(), raw_frame)
            assert b2.killswitch.stopped
            assert "客户端已暂停" in (b2.killswitch.reason or "") or "paused or in a different mode" in (
                b2.killswitch.reason or ""
            ), b2.killswitch.reason

        # 3. Brain-internal approval_stale still triggers "approved target changed" (not swallowed by seed_trace.ERRORS).
        b3 = make_brain("approval_stale")
        await b3._dispatch(parse_line("click 100 100"), make_timing(), raw_frame)
        assert b3.killswitch.stopped
        assert b3.killswitch.reason == "approved target changed", b3.killswitch.reason

    asyncio.run(run())


def test_windows_open_with_opened_bundle_uses_macos_4s_cold_start_and_case_insensitive_bundle(monkeypatch):
    """Windows `open` emitting `opened_bundle` aligns 1:1 with macOS 4s observation loop (zero ax.query)
    and matches `frontmost_bundle` case-insensitively."""
    import time
    import brain_host
    from freefall.config import RAIXIS_STARDIVE, Config
    from freefall.server.session import Session

    brain_host.as_brain_host(monkeypatch, "windows")

    async def run():
        holder: list[Session] = []
        ax_queries: list[dict] = []
        sent_cmds: list[str] = []

        class FakeWS:
            request = None

            async def send(self, raw: str) -> None:
                msg = json.loads(raw)
                s = holder[0]
                if msg["type"] == "ax.query":
                    ax_queries.append(msg["data"])
                    await s.receive(
                        json.dumps(
                            {
                                "type": "ax.result",
                                "data": {"query_id": msg["data"]["query_id"], "open_state": "unknown"},
                            }
                        )
                    )
                    return
                if msg["type"] == "computer.commands":
                    (item,) = msg["data"]["cmds"]
                    sent_cmds.append(item["line"])
                    at = s.clock.now()
                    observed = {
                        "via": "workspace",
                        "open": "app",
                        "opened_app": "Chrome",
                        "opened_bundle": "chrome.exe",
                    }
                    # Cold start exceeded client 5s wait: client returns ok=True with opened_bundle
                    # while explorer.exe is still frontmost.
                    await s.receive(
                        json.dumps(
                            {
                                "type": "computer.command.results",
                                "data": {
                                    "results": [{"cmd_id": item["cmd_id"], "ok": True, "at": at, "observed": observed}]
                                },
                            }
                        )
                    )
                    await s.receive(json.dumps({"type": "client.state", "data": {"frontmost_bundle": "explorer.exe"}}))

                    async def delayed_chrome_appear() -> None:
                        # Taskbar flash arrives BEFORE Chrome takes foreground.
                        await asyncio.sleep(0.03)
                        t2 = s.clock.now()
                        s.media(HEADER.pack(1, t2, 2) + _jpeg(640, 400, (90, 90, 90)))
                        await s.receive(
                            json.dumps(
                                {
                                    "type": "media.frame.meta",
                                    "data": {"seq": 2, "display": 1, "scale": 1.0, "captured": t2},
                                }
                            )
                        )
                        # 80ms later, Chrome finishes cold-starting and client.state reports CHROME.EXE.
                        await asyncio.sleep(0.08)
                        t3 = s.clock.now()
                        await s.receive(
                            json.dumps({"type": "client.state", "data": {"frontmost_bundle": "CHROME.EXE"}})
                        )
                        s.media(HEADER.pack(1, t3, 3) + _jpeg(640, 400, (200, 210, 220)))
                        await s.receive(
                            json.dumps(
                                {
                                    "type": "media.frame.meta",
                                    "data": {"seq": 3, "display": 1, "scale": 1.0, "captured": t3},
                                }
                            )
                        )

                    asyncio.create_task(delayed_chrome_appear())

        s = Session(Config(stt="none", provider="fake", decider="local"), FakeWS())
        holder.append(s)
        s.local = False
        s.platform = "windows"
        s.owner = True
        s.owner_proof = "a" * 64
        s.mode = "drive"
        s.modes = {"drive"}
        s.capabilities.update({"live", "ax.query", "input.open_app", "input.local_confirm"})

        class IdleAdapter:
            async def close(self) -> None:
                return None

        agent = s.live = QwenDirectLiveAgent(s, RAIXIS_STARDIVE, adapter=IdleAdapter(), heartbeat_s=0.5)
        try:
            await s.receive(json.dumps({"type": "client.state", "data": {"frontmost_bundle": "explorer.exe"}}))
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg(640, 400, (10, 20, 30)))
            await s.receive(json.dumps({"type": "media.frame.meta", "data": {"seq": 1, "display": 1, "scale": 1.0}}))

            rcpt, status = await agent._dispatch_dsl(
                parse_dsl_line("open Chrome"),
                s.ring.newest(),
                time.monotonic(),
            )
            assert (rcpt, status) == ("dispatched_check_new_frame", "observe")
            assert ax_queries == [], "Windows open with opened_bundle must align with macOS and skip ax.query"
            assert agent._opened == ("Chrome", "chrome.exe")
            assert agent._target_valid() is True

            # Switching focus away invalidates _target_valid() immediately via client.state.
            await s.receive(json.dumps({"type": "client.state", "data": {"frontmost_bundle": "explorer.exe"}}))
            assert agent._target_valid() is False
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_windows_fast_lane_open_with_opened_bundle_matches_macos_without_ax_query(monkeypatch):
    """Vulnerability 1 parity: Windows Instant fast-lane `open` emitting `opened_bundle` aligns 1:1 with macOS
    (no `_verify_windows_open` / `ax.query` false failure during slow cold start)."""
    import brain_host
    from freefall.config import RAIXIS_STARDIVE, Config
    from freefall.server.session import Session

    brain_host.as_brain_host(monkeypatch, "windows")

    async def run():
        holder: list[Session] = []
        ax_queries: list[dict] = []

        class FakeWS:
            request = None

            async def send(self, raw: str) -> None:
                msg = json.loads(raw)
                s = holder[0]
                if msg["type"] == "ax.query":
                    ax_queries.append(msg["data"])
                    await s.receive(
                        json.dumps(
                            {
                                "type": "ax.result",
                                "data": {"query_id": msg["data"]["query_id"], "open_state": "unknown"},
                            }
                        )
                    )
                    return
                if msg["type"] == "computer.commands":
                    (item,) = msg["data"]["cmds"]
                    at = s.clock.now()
                    await s.receive(
                        json.dumps(
                            {
                                "type": "computer.command.results",
                                "data": {
                                    "results": [
                                        {
                                            "cmd_id": item["cmd_id"],
                                            "ok": True,
                                            "at": at,
                                            "observed": {
                                                "via": "workspace",
                                                "open": "app",
                                                "opened_app": "Chrome",
                                                "opened_bundle": "chrome.exe",
                                            },
                                        }
                                    ]
                                },
                            }
                        )
                    )

        s = Session(Config(stt="none", provider="fake", decider="local"), FakeWS())
        holder.append(s)
        s.local = False
        s.platform = "windows"
        s.owner = True
        s.owner_proof = "a" * 64
        s.mode = "drive"
        s.modes = {"drive"}
        s.capabilities.update({"live", "ax.query", "input.open_app", "input.local_confirm"})

        class IdleAdapter:
            async def close(self) -> None:
                return None

        agent = s.live = QwenDirectLiveAgent(s, RAIXIS_STARDIVE, adapter=IdleAdapter(), heartbeat_s=0.2)
        try:
            await s.receive(json.dumps({"type": "client.state", "data": {"frontmost_bundle": "explorer.exe"}}))
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg(640, 400, (10, 20, 30)))
            await s.receive(json.dumps({"type": "media.frame.meta", "data": {"seq": 1, "display": 1, "scale": 1.0}}))

            handled = await agent._try_local_fast_lane("打开 Chrome", text_input=True)
            assert handled is True
            assert ax_queries == [], "Instant fast-lane open with opened_bundle must match macOS and skip ax.query"
            assert agent.stats["last_error"] == ""
            assert agent._opened == ("Chrome", "chrome.exe")

            # Follow-up foreground check uses client.state frontmost_bundle case-insensitively.
            assert agent._target_valid() is False
            await s.receive(json.dumps({"type": "client.state", "data": {"frontmost_bundle": "Chrome.exe"}}))
            assert agent._target_valid() is True
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())
