"""Offline tests for content-free Agent invocation traces and Windows diagnostic reports."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from typing import AsyncIterator

from PIL import Image

from freefall.agent_trace import (
    DEFAULT_REPORT_CHAR_BUDGET,
    MAX_LINE_LEN,
    filter_diagnostic_log_lines,
    format_agent_trace,
    format_diagnostic_log_sections,
    normalize_receipt,
    sanitize_agent_trace_line,
)
from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import HEADER, Session
from freefall.stardive.adapters.base import ModelSessionAdapter, TurnTelemetry


def _jpeg(w: int = 1280, h: int = 800, color=(230, 230, 230)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


class _InspectStubAdapter(ModelSessionAdapter):
    arch = "realtime_ws"
    model = "qwen3.8-omni-flash-realtime"
    name = "stub:qwen-inspect"

    def __init__(self, replies: list[str]) -> None:
        super().__init__()
        self._replies = list(replies)
        self.frames_seen: list[tuple[int, int, str]] = []

    async def stream_turn(
        self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None
    ) -> AsyncIterator[str]:
        self.frames_seen.append((frame.width, frame.height, frame.tier))
        txt = self._replies.pop(0) if self._replies else "done secret summary about Dana\n"
        self.last_telemetry = TurnTelemetry(
            model=self.model,
            arch=self.arch,
            audio_mode="text",
            ttft_ms=18.4,
            input_tokens=1420,
            output_tokens=16,
            image_tokens=frame.tiles,
            cached_tokens=512,
            raw_text=txt,
        )
        for ch in txt:
            yield ch


class _InspectFakeWS:
    def __init__(self, holder: list[Session | None], *, deliver_hires: bool = True) -> None:
        self.messages: list[dict] = []
        self._holder = holder
        self._deliver_hires = deliver_hires

    async def send(self, raw) -> None:
        msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
        self.messages.append(msg)
        s = self._holder[0]
        if s is None:
            return
        if msg.get("type") == "frame.request" and self._deliver_hires:
            edge = int((msg.get("data") or {}).get("max_edge") or 2048)
            seq = s.ring.seq + 1
            w, h = edge, round(edge * 800 / 1280)
            img = _jpeg(w, h, color=(20, 120, 200))

            async def _push_hires():
                s.media(HEADER.pack(1, float(seq), seq) + img)
                await s.receive(
                    json.dumps(
                        {
                            "type": "media.frame.meta",
                            "id": f"m_{seq}",
                            "session": s.id,
                            "ts": float(seq),
                            "data": {"seq": seq, "width": w, "height": h, "display": 1, "scale": 2},
                        }
                    )
                )

            asyncio.get_running_loop().create_task(_push_hires())
        elif msg.get("type") == "computer.commands":
            for item in (msg.get("data") or {}).get("cmds") or []:
                s.resolve(item["cmd_id"], {"ok": True})
                seq = s.ring.seq + 1
                img = _jpeg(1280, 800, color=(seq * 30 % 255, 80, 40))

                async def _push_after(seq=seq, img=img):
                    s.media(HEADER.pack(1, float(seq), seq) + img)
                    await s.receive(
                        json.dumps(
                            {
                                "type": "media.frame.meta",
                                "id": f"m_{seq}",
                                "session": s.id,
                                "ts": float(seq),
                                "data": {"seq": seq, "width": 1280, "height": 800, "display": 1, "scale": 2},
                            }
                        )
                    )

                asyncio.get_running_loop().create_task(_push_after())


def test_format_and_sanitize_enforce_strict_allowlist():
    line = format_agent_trace(
        ts="2026-12-25T06:35:12Z",
        agent="stardive",
        sid="a1b2c3d4",
        turn=2,
        step=5,
        idx=1,
        ev="step",
        **{"in": "voice"},
        mode="drive",
        tier="inspect",
        inspect_src="model",
        hires="ok",
        src="2048x1280",
        sent="1792x1120",
        tiles=1960,
        verbs=["inspect", "click", "evil_verb_with_Dana"],
        ctrl="observe",
        rcpt=["click->dispatched_check_new_frame", "type->field_value_verified"],
        ttft_ms=19,
        dur_ms=420,
        in_tok=2400,
        out_tok=18,
    )
    assert len(line) <= MAX_LINE_LEN
    assert "Dana" not in line
    assert "verbs=inspect,click,other" in line
    assert "rcpt=dispatched,verified" in line
    assert sanitize_agent_trace_line(line) == line

    # Tampered/untrusted lines must be rejected by sanitize_agent_trace_line.
    rejected = [
        'agent.trace ts=2026-12-25T06:35:12Z agent=stardive ev=step note="private text"',
        "agent.trace ts=2026-12-25T06:35:12Z agent=stardive ev=step unknown=123",
        "agent.trace ts=2026-12-25T06:35:12Z agent=stardive ev=step model=https://evil.example/v1",
        "agent.trace ts=2026-12-25T06:35:12Z agent=stardive ev=step model=/var/private/secret",
        "agent.trace ts=2026-12-25T06:35:12Z agent=stardive ev=step model=sk-proj-1234567890abcdef",
        "agent.trace ts=2026-12-25T06:35:12Z agent=stardive ev=step verbs=click,pay_dana",
        "agent.trace ts=2026-12-25T06:35:12Z agent=stardive ev=step err=DanaPasswordRejected",
        "agent.trace ts=2026-12-25T06:35:12Z agent=stardive ev=step turn=notanint",
        "agent.trace ts=2026-12-25T06:35:12Z agent=stardive ev=step agent=stardive",
        "agent.trace ts=2026-12-25T06:35:12Z agent=stardive",
    ]
    for bad in rejected:
        assert sanitize_agent_trace_line(bad) is None, bad

    assert normalize_receipt("wait->waited(312ms,changed)") == "waited"
    assert normalize_receipt("click->skipped_roi_mutated(diff=18.4)") == "skipped_roi_mutated"
    assert normalize_receipt("load_history->recalled(7)") == "recalled"
    assert normalize_receipt("type->secret payload") == "other"


def test_qwen_direct_emits_per_step_inspect_and_2048_traces_without_private_text(capsys):
    secret_user_text = "把机密密码 S3cr3tPass99 填给张三"
    secret_typed = "MyBankPin8842"
    secret_label = "秘密按钮标签"

    async def _run():
        holder: list[Session | None] = [None]
        ws = _InspectFakeWS(holder, deliver_hires=True)
        cfg = Config(stt="none")
        s = Session(cfg, ws)
        holder[0] = s
        s.mode = "drive"
        s.modes.add("drive")
        s.capabilities.add("frame.inspect")
        s.capabilities.add("vision.tile_grid")

        adapter = _InspectStubAdapter(
            [
                "inspect\n",
                "click 500 500\n",
                f"type {secret_typed}\n",
                f"draw_box 100 100 50 50 {secret_label}\ndone 已帮张三完成机密提交\n",
            ]
        )
        agent = QwenDirectLiveAgent(
            s,
            "raixis:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=6,
            heartbeat_s=0.1,
        )
        s.live = agent
        await agent.start()

        s.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1280, "height": 800, "display": 1, "scale": 2},
                }
            )
        )

        await agent._run_utterance(None, secret_user_text, text_input=True)
        await agent.close()

    asyncio.run(_run())
    err = capsys.readouterr().err
    trace_lines = [ln for ln in err.splitlines() if ln.startswith("agent.trace ")]

    # Nothing private may appear anywhere in emitted traces.
    for forbidden in (secret_user_text, secret_typed, secret_label, "张三", "机密", "S3cr3tPass99"):
        assert forbidden not in err

    # Every trace line must pass strict validation.
    assert len(trace_lines) >= 6
    for ln in trace_lines:
        assert sanitize_agent_trace_line(ln) == ln, ln

    session_start = [ln for ln in trace_lines if "ev=session_start" in ln]
    step_lines = [ln for ln in trace_lines if "ev=step" in ln]
    turn_ends = [ln for ln in trace_lines if "ev=turn_end" in ln]
    session_ends = [ln for ln in trace_lines if "ev=session_end" in ln]

    assert len(session_start) == 1
    assert "caps=frame_inspect,tile_grid" in session_start[0]
    assert "model=raixis:qwen3.8-omni-flash-realtime" in session_start[0]

    timing_lines = [ln for ln in trace_lines if "ev=timing" in ln]
    assert "step_cause=initial" in timing_lines[0]
    assert "step_cause=inspect" in timing_lines[1]
    assert all("step_cause=" not in ln for ln in step_lines)
    assert len(step_lines) == 4
    # Step 1: cruise frame, model outputs inspect
    assert "tier=cruise" in step_lines[0]
    assert "inspect_src=none" in step_lines[0]
    assert "hires=none" in step_lines[0]
    assert "src=1280x800" in step_lines[0]
    assert "verbs=inspect" in step_lines[0]
    assert "ctrl=inspect" in step_lines[0]
    assert "rcpt=scheduled_inspect" in step_lines[0]

    # Step 2: inspect frame escalated by model with 2048px hi-res capture succeeded
    assert "tier=inspect" in step_lines[1]
    assert "inspect_src=model" in step_lines[1]
    assert "hires=ok" in step_lines[1]
    assert "src=2048x1280" in step_lines[1]
    assert "verbs=click" in step_lines[1]

    # Turn end and session end carry exact inspect/hires counters.
    assert len(turn_ends) == 1
    assert "cruise=3 inspect=1 model_inspect=1 auto_inspect=0 hires_ok=1 hires_miss=0" in turn_ends[0]
    assert len(session_ends) == 1
    assert "cruise=3 inspect=1 model_inspect=1 auto_inspect=0 hires_ok=1 hires_miss=0" in session_ends[0]


def test_trace_keeps_step_and_cancellation_reasons_independent():
    line = format_agent_trace(agent="stardive", ev="timing", step_cause="post_input", cancel_why="voice_barge_in")
    assert "step_cause=post_input" in line and "cancel_why=voice_barge_in" in line
    assert len(line) <= MAX_LINE_LEN
    assert sanitize_agent_trace_line(line) == line

    for cause, reason in (("voice_barge_in", "post_input"), ("private_step", "private_reason")):
        redacted = format_agent_trace(agent="stardive", ev="timing", step_cause=cause, cancel_why=reason)
        assert "step_cause=" not in redacted and "cancel_why=other" in redacted
        assert cause not in redacted and reason not in redacted
        assert sanitize_agent_trace_line(line.replace("post_input", cause)) is None
        assert sanitize_agent_trace_line(line.replace("voice_barge_in", reason)) is None


def test_qwen_direct_traces_hires_no_cap_when_client_lacks_frame_inspect(capsys):
    async def _run():
        holder: list[Session | None] = [None]
        ws = _InspectFakeWS(holder, deliver_hires=False)
        cfg = Config(stt="none")
        s = Session(cfg, ws)
        holder[0] = s
        s.mode = "drive"
        s.modes.add("drive")
        # No "frame.inspect" capability advertised (e.g. Windows / multi-display).

        adapter = _InspectStubAdapter(["inspect\n", "done ok\n"])
        agent = QwenDirectLiveAgent(
            s,
            "raixis:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=4,
            heartbeat_s=0.1,
        )
        s.live = agent
        await agent.start()
        s.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1280, "height": 800, "display": 1, "scale": 2},
                }
            )
        )

        await agent._run_utterance(None, "check small text", text_input=True)
        await agent.close()

    asyncio.run(_run())
    err = capsys.readouterr().err
    step_lines = [ln for ln in err.splitlines() if ln.startswith("agent.trace ") and "ev=step" in ln]
    assert len(step_lines) == 2
    assert "tier=inspect" in step_lines[1]
    assert "inspect_src=model" in step_lines[1]
    assert "hires=no_cap" in step_lines[1]
    assert "src=1280x800" in step_lines[1]


def test_windows_diagnostic_report_includes_sanitized_service_traces(monkeypatch, tmp_path):
    import importlib.util
    import sys
    import types

    # Stub Windows-only `native` module when running this test on macOS/Linux.
    fake_native = types.ModuleType("native")
    for fn in (
        "apps",
        "dismissible_dialog",
        "focus_bound_app",
        "prepare_bound_app",
        "screens",
        "u",
        "unhide_window",
        "windows",
    ):
        setattr(fake_native, fn, lambda *a, **kw: None)
    monkeypatch.setitem(sys.modules, "native", fake_native)

    bridge_path = Path(__file__).resolve().parents[1] / "clients" / "windows-app" / "bridge.py"
    spec = importlib.util.spec_from_file_location("stardive_win_bridge_test", bridge_path)
    assert spec and spec.loader
    bridge = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, bridge)
    spec.loader.exec_module(bridge)

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    log_dir = tmp_path / ".stardive" / "logs"
    log_dir.mkdir(parents=True)
    valid_trace = format_agent_trace(
        ts="2026-12-25T06:40:00Z",
        agent="stardive",
        sid="deadbeef",
        turn=1,
        step=2,
        idx=1,
        ev="step",
        **{"in": "voice"},
        mode="drive",
        tier="inspect",
        inspect_src="model",
        hires="ok",
        src="2048x1280",
        sent="1792x1120",
        tiles=1960,
        verbs=["click"],
        ctrl="observe",
        rcpt=["dispatched"],
        ttft_ms=25,
        dur_ms=110,
    )
    secret = "sk-proj-" + "winsecret1234567890"
    (log_dir / "desktop-service.log").write_text(
        "\n".join(
            [
                "brain listening on ws://127.0.0.1:8765/v1/session",
                "private line with Dana and " + secret,
                valid_trace,
                "agent.trace agent=stardive ev=timing step_cause=verify_done",
                "agent.trace agent=stardive ev=timing step_cause=leaked",
                'agent.trace ts=2026-12-25T06:40:01Z agent=stardive ev=step note="leaked"',
                f"ERROR provider refused key {secret}",
                "task 3 done: Paid Dana 999 dollars",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(bridge, "_saved_secrets_for_redaction", lambda: [secret])

    res = bridge.build_diagnostic_report({"mode": "drive", "provider": "raixis", "scope": "screen"})
    report = res["report"]
    assert "StarDive Diagnostic Report (Windows)" in report
    assert "--- desktop-service.log: 5 lines kept, 3 left out ---" in report
    assert "agent.trace agent=stardive ev=timing step_cause=verify_done" in report
    assert valid_trace in report
    assert "ERROR provider refused key [redacted]" in report
    assert "task 3 done" in report
    assert "Dana" not in report
    assert secret not in report
    assert "leaked" not in report

    fixture = bridge_path.parents[2] / "protocol/client-contract/realtime_connection_cases.json"
    cases = json.loads(fixture.read_text(encoding="utf-8"))
    logs = "\n".join(cases["accepted"] + cases["rejected"])
    (log_dir / "desktop-service.log").write_text(logs, encoding="utf-8")
    report = bridge.build_diagnostic_report({})["report"]
    assert [line for line in report.splitlines() if line.startswith("agent.trace ")] == cases["accepted"]


def test_filter_diagnostic_log_lines_keeps_valid_traces_and_drops_tampered():
    valid = format_agent_trace(
        ts="2026-12-25T06:45:00Z",
        agent="planner",
        task="7",
        turn=2,
        ev="step",
        mode="background",
        src="1280x800",
        zooms=1,
        verbs=["inspect", "click"],
        cmds=2,
        dur_ms=340,
    )
    kept, left = filter_diagnostic_log_lines(
        "\n".join(
            [
                valid,
                "agent.trace ts=2026-12-25T06:45:01Z agent=planner ev=step src=/var/private/a.png",
                "random unallowlisted debug line",
            ]
        ),
        secrets=["sk-test-secret-0001"],
        home="/var/private",
    )
    assert kept == [valid]
    assert left == 2


def test_planner_brain_emits_sanitized_per_turn_and_end_traces():
    from freefall.types import Frame
    from test_brain import DISPLAY, make

    traces: list[str] = []
    brain, _, _, _ = make(
        ["inspect 10 10 200 120\n", 'type "SecretPassword99"\ndone "Paid Dana 420"\n'],
        max_turns=4,
    )
    brain.ring.push(Frame(_jpeg(1280, 800), 1280, 800, brain.clock.now(), display=DISPLAY))
    brain.agent_trace_sink = traces.append
    brain._trace_task_id = "12"
    result = asyncio.run(brain.run("pay Dana 420 with SecretPassword99"))

    assert result.status == "done"
    assert len(traces) == 3  # turn 1 (inspect), turn 2 (type+done, zooms=1), turn_end
    for ln in traces:
        assert sanitize_agent_trace_line(ln) == ln, ln
        assert "Dana" not in ln
        assert "SecretPassword99" not in ln
    assert "agent=planner" in traces[0] and "task=12" in traces[0] and "turn=1" in traces[0]
    assert "verbs=inspect" in traces[0] and "zooms=0" in traces[0]
    assert "turn=2" in traces[1] and "zooms=1" in traces[1] and "done" in traces[1] and "type" in traces[1]
    assert "ev=turn_end" in traces[2] and "outcome=done" in traces[2] and "turns=2" in traces[2]


def test_agent_trace_preserves_ws_code_and_speaker_rejected_fields():
    err_line = format_agent_trace(
        ts="2026-12-26T05:00:00Z",
        agent="stardive",
        sid="abcd1234",
        turn=1,
        step=1,
        idx=0,
        ev="step",
        **{"in": "voice"},
        mode="drive",
        ctrl="failed",
        rcpt=["error"],
        err="ConnectionClosedError",
        code=4400,
    )
    assert "err=ConnectionClosedError code=4400" in err_line
    assert sanitize_agent_trace_line(err_line) == err_line

    spk_line = format_agent_trace(
        ts="2026-12-26T05:00:01Z",
        agent="stardive",
        sid="abcd1234",
        ev="speaker_rejected",
        **{"in": "voice"},
        mode="drive",
        voiced_ms=600,
        speaker_reason="mismatch",
        speaker_similarity=0.25,
    )
    assert "ev=speaker_rejected" in spk_line
    assert "voiced_ms=600 speaker_reason=mismatch speaker_similarity=0.250" in spk_line
    assert sanitize_agent_trace_line(spk_line) == spk_line

    kept, left = filter_diagnostic_log_lines("\n".join([err_line, spk_line]))
    assert kept == [err_line, spk_line] and left == 0

    for bad in (
        "agent.trace ts=2026-12-26T05:00:00Z agent=stardive ev=step code=abc",
        "agent.trace ts=2026-12-26T05:00:00Z agent=stardive ev=speaker_rejected speaker_reason=secret",
        "agent.trace ts=2026-12-26T05:00:00Z agent=stardive ev=speaker_rejected speaker_similarity=1.500",
    ):
        assert sanitize_agent_trace_line(bad) is None, bad


def test_duplex_emits_sanitized_stderr_traces_for_speaker_rejected_and_live_4400(monkeypatch, capsys):
    from websockets.exceptions import ConnectionClosedError
    from websockets.frames import Close
    from test_fastbrain_full_duplex_e2e import OTHER, OWNER, VOICE, _Peer, _Turn, live, make_lock

    async def run():
        # 1. Speaker rejection emits sanitized ev=speaker_rejected to stderr (brain.log) even without flywheel.
        bystander = OWNER * 0.25 + OTHER * (1 - 0.25**2) ** 0.5
        async with live(monkeypatch, [], make_lock(lambda _: bystander)) as (a, _c, mic, _d):
            assert a.flywheel is None
            await mic.say(None, 30)

        # 2. Live push_live_audio 4400 error emits sanitized ev=step err=ConnectionClosedError code=4400 to stderr.
        class _FailAppendPeer(_Peer):
            async def send(self, raw):
                await super().send(raw)
                if self.sent[-1].get("type") == "input_audio_buffer.append":
                    raise ConnectionClosedError(Close(4400, "private-secret-marker"), None, None)

        async with live(monkeypatch, [_FailAppendPeer([_Turn("done ok")])], make_lock(lambda _: OWNER)) as (
            a2,
            _c2,
            mic2,
            _d2,
        ):
            for _ in range(56):
                mic2.now += 0.02
                a2.feed_audio_packet(VOICE, round(mic2.now * 50), mic2.now)
                await asyncio.sleep(0.005)
            await a2.duplex.events.join()

    asyncio.run(run())
    err = capsys.readouterr().err
    traces = [ln for ln in err.splitlines() if ln.startswith("agent.trace ")]
    spk = [ln for ln in traces if "ev=speaker_rejected" in ln]
    ws4400 = [ln for ln in traces if "err=ConnectionClosedError" in ln and "code=4400" in ln]
    assert spk and "speaker_reason=mismatch" in spk[0] and "speaker_similarity=0.250" in spk[0]
    assert ws4400
    for ln in (*spk, *ws4400):
        assert sanitize_agent_trace_line(ln) == ln, ln
        assert "private-secret-marker" not in ln


def test_agent_trace_supports_roi_combo_timed_keys_cancel_why_and_barge_counters():
    from freefall.agent_trace import CANCEL_REASONS, CAPS, INSPECT_SOURCES, RECEIPTS, VERBS

    for src in ("pre_click_roi", "sticky_roi", "roi_coord_echo", "done_hires_verify", "watchdog"):
        assert src in INSPECT_SOURCES
        line = format_agent_trace(
            ts="2026-12-26T06:00:00Z",
            agent="stardive",
            sid="a1b2c3d4",
            ev="step",
            tier="inspect",
            inspect_src=src,
            verbs=["combo", "timed_keys", "hold_key", "release_key", "hold", "release"],
            ctrl="observe",
            rcpt=["combo->combo_dispatched(3/3)", "timed_keys->timed_keys_unsupported"],
        )
        assert f"inspect_src={src}" in line
        assert "verbs=combo,timed_keys,hold_key,release_key,hold,release" in line
        assert "rcpt=combo_dispatched,timed_keys_unsupported" in line
        assert sanitize_agent_trace_line(line) == line

    assert "timed_keys" in CAPS
    start_line = format_agent_trace(
        ts="2026-12-26T06:00:01Z",
        agent="stardive",
        sid="a1b2c3d4",
        ev="session_start",
        caps=["frame_inspect", "tile_grid", "timed_keys"],
    )
    assert "caps=frame_inspect,tile_grid,timed_keys" in start_line
    assert sanitize_agent_trace_line(start_line) == start_line

    for why in CANCEL_REASONS:
        turn_line = format_agent_trace(
            ts="2026-12-26T06:00:02Z",
            agent="stardive",
            sid="a1b2c3d4",
            ev="turn_end",
            outcome="cancelled",
            cancel_why=why,
            barge=3,
            barge_abs=1,
            barge_abt=2,
            barge_coa=0,
        )
        assert f"cancel_why={why}" in turn_line
        assert "barge=3 barge_abs=1 barge_abt=2 barge_coa=0" in turn_line
        assert sanitize_agent_trace_line(turn_line) == turn_line

    session_end_line = format_agent_trace(
        ts="2026-12-26T06:00:03Z",
        agent="stardive",
        sid="a1b2c3d4",
        ev="session_end",
        mode="drive",
        turns=2,
        steps=4,
        barge=1,
        barge_abs=3,
        barge_abt=1,
        barge_coa=0,
        idle_ff=5,
        ws_roll=1,
    )
    assert "barge_coa=0 idle_ff=5 ws_roll=1" in session_end_line
    assert sanitize_agent_trace_line(session_end_line) == session_end_line

    for verb in ("combo", "timed_keys", "hold_key", "release_key", "hold", "release"):
        assert verb in VERBS
    for rcpt in (
        "combo_dispatched",
        "combo_aborted",
        "combo_aborted_unknown",
        "empty_combo",
        "timed_keys_unsupported",
        "mode_unavailable",
        "combo_rejected",
    ):
        assert rcpt in RECEIPTS

    assert normalize_receipt("combo->combo_dispatched(4/4)") == "combo_dispatched"
    assert normalize_receipt("combo->combo_aborted(1/3:focus_in_recipient_field)") == "combo_aborted"
    assert normalize_receipt("combo->combo_aborted_unknown(2/3:no_ack)") == "combo_aborted_unknown"
    assert normalize_receipt("combo->empty_combo") == "empty_combo"
    assert normalize_receipt("timed_keys->timed_keys_unsupported") == "timed_keys_unsupported"
    assert normalize_receipt("combo->mode_unavailable") == "mode_unavailable"
    for rejected_raw in (
        "combo->truncated_combo",
        "combo->invalid_combo",
        "combo->invalid_combo_header",
        "combo->invalid_combo_line",
        "combo->invalid_combo_key",
        "combo->invalid_combo_wait",
        "combo->combo_wait_exceeded",
        "combo->combo_clicks_exceeded",
        "combo->combo_actions_exceeded",
        "combo->combo_keys_span_exceeded",
        "timed_keys->invalid_timed_keys",
        "timed_keys->timed_keys_concurrency_exceeded",
        "timed_keys->timed_keys_duration_out_of_range",
    ):
        assert normalize_receipt(rejected_raw) == "combo_rejected", rejected_raw

    for bad in (
        "agent.trace ts=2026-12-26T06:00:02Z agent=stardive ev=turn_end cancel_why=secret_reason",
        "agent.trace ts=2026-12-26T06:00:02Z agent=stardive ev=turn_end barge_abs=notanint",
        "agent.trace ts=2026-12-26T06:00:02Z agent=stardive ev=turn_end barge_abt=-1",
        "agent.trace ts=2026-12-26T06:00:02Z agent=stardive ev=turn_end barge_coa=abc",
        "agent.trace ts=2026-12-26T06:00:03Z agent=stardive ev=session_end idle_ff=-1",
        "agent.trace ts=2026-12-26T06:00:03Z agent=stardive ev=session_end idle_ff=notanint",
    ):
        assert sanitize_agent_trace_line(bad) is None, bad


def _load_windows_bridge_module(monkeypatch):
    import importlib.util
    import sys
    import types

    fake_native = types.ModuleType("native")
    for fn in (
        "apps",
        "dismissible_dialog",
        "focus_bound_app",
        "prepare_bound_app",
        "screens",
        "u",
        "unhide_window",
        "windows",
    ):
        setattr(fake_native, fn, lambda *a, **kw: None)
    monkeypatch.setitem(sys.modules, "native", fake_native)

    bridge_path = Path(__file__).resolve().parents[1] / "clients" / "windows-app" / "bridge.py"
    spec = importlib.util.spec_from_file_location("stardive_win_bridge_budget_test", bridge_path)
    assert spec and spec.loader
    bridge = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, bridge)
    spec.loader.exec_module(bridge)
    return bridge


def test_format_diagnostic_log_sections_active_session_budget_and_client_early_errors():
    brain_lines = [
        format_agent_trace(
            ts="2026-12-29T08:00:00Z",
            agent="stardive",
            sid="a1b2c3d4",
            turn=1,
            step=i,
            idx=i,
            ev="step",
            **{"in": "voice"},
            mode="drive",
            tier="inspect",
            inspect_src="model",
            hires="ok",
            src="2048x1280",
            sent="1792x1120",
            tiles=1960,
            wire_b=210000,
            verbs=["click"],
            ctrl="observe",
            rcpt=["dispatched"],
            ttft_ms=24,
            dur_ms=145,
            in_tok=1800,
            out_tok=16,
        )
        for i in range(1, 301)
    ]
    rotated_brain = [f"ERROR old_brain1_line_{i} " + ("b" * 90) for i in range(1, 181)]
    client_lines = []
    for i in range(1, 201):
        if i == 12:
            client_lines.append("ERROR stardive early_client_err_12 hook_failed=1")
        elif i == 35:
            client_lines.append("WARNING stardive early_client_warn_35 audio_reset=1")
        else:
            client_lines.append(f"stardive client_info_seq_{i} " + ("x" * 70))
    rotated_client = [f"stardive old_client1_seq_{i} " + ("y" * 70) for i in range(1, 121)]

    header = "StarDive Diagnostic Report (Windows)\nmode: drive"
    extra = format_diagnostic_log_sections(
        [
            ("stardive-brain.log", "\n".join(brain_lines) + "\n"),
            ("stardive-brain.1.log", "\n".join(rotated_brain) + "\n"),
            ("desktop-client.log", "\n".join(client_lines) + "\n"),
            ("desktop-client.1.log", "\n".join(rotated_client) + "\n"),
        ],
        header_chars=len(header),
        max_chars=DEFAULT_REPORT_CHAR_BUDGET,
    )
    report = "\n".join([header, *extra])

    assert len(report) <= DEFAULT_REPORT_CHAR_BUDGET
    assert "--- stardive-brain.log: " in report
    assert "left out (newest tail) ---" in report
    assert "step=300 idx=300" in report
    assert "step=299 idx=299" in report
    assert "step=1 idx=1" not in report
    assert report.index("step=299 idx=299") < report.index("step=300 idx=300")

    assert "--- desktop-client.log: " in report
    assert "early_client_err_12" in report
    assert "early_client_warn_35" in report
    assert "…(earlier info lines omitted)…" in report
    assert "client_info_seq_200" in report
    assert report.index("early_client_err_12") < report.index("early_client_warn_35") < report.index("client_info_seq_200")

    assert "--- stardive-brain.1.log:" not in report
    assert "--- desktop-client.1.log:" not in report
    assert "old_brain1_line_" not in report
    assert "--- omitted older logs (size cap): stardive-brain.1.log, desktop-client.1.log ---" in report


def test_windows_build_diagnostic_report_budget_active_and_crash_restart(monkeypatch, tmp_path):
    bridge = _load_windows_bridge_module(monkeypatch)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(bridge, "_saved_secrets_for_redaction", lambda: [])

    log_dir = tmp_path / ".stardive" / "logs"
    log_dir.mkdir(parents=True)

    # 1. Crash & restart: 1-line stardive-brain.log + 200-line stardive-brain.1.log with Traceback + 200-line desktop-client.log.
    (log_dir / "stardive-brain.log").write_text("brain listening on ws://127.0.0.1:8765/v1/session\n", encoding="utf-8")
    crash_lines = [f"ERROR pre_crash_event_{i} " + ("p" * 80) for i in range(1, 196)] + [
        "Traceback (most recent call last):",
        f'  File "{tmp_path}/brain/session.py", line 211, in step',
        "    raise RuntimeError()",
        "RuntimeError: win_brain_crash_traceback_marker",
    ]
    (log_dir / "stardive-brain.1.log").write_text("\n".join(crash_lines) + "\n", encoding="utf-8")
    client_lines = [f"stardive win_client_hb_{i} " + ("z" * 70) for i in range(1, 201)]
    (log_dir / "desktop-client.log").write_text("\n".join(client_lines) + "\n", encoding="utf-8")

    report = bridge.build_diagnostic_report({"mode": "drive", "provider": "raixis", "scope": "screen"})["report"]
    assert len(report) <= DEFAULT_REPORT_CHAR_BUDGET
    assert "StarDive Diagnostic Report (Windows)" in report
    assert "--- stardive-brain.log: 1 lines kept, 0 left out ---" in report
    assert "--- stardive-brain.1.log: " in report
    assert "Traceback (most recent call last):" in report
    assert "RuntimeError: win_brain_crash_traceback_marker" in report
    assert report.index("Traceback (most recent call last):") < report.index("RuntimeError: win_brain_crash_traceback_marker")
    assert "--- desktop-client.log: " in report
    assert "win_client_hb_200" in report
    assert str(tmp_path) not in report

    compact = bridge.compact_diagnostic_report(report, max_chars=1900)
    assert len(compact) <= 1900
    assert "StarDive Diagnostic Report (Windows)" in compact
    assert "RuntimeError: win_brain_crash_traceback_marker" in compact
