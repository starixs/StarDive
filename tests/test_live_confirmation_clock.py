"""Prove temporal consent and failure reporting without sleeping or controlling a real desktop."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from freefall.stardive.audio_gate import ONSET_PACKETS, PromptAtOnset
from test_fastbrain_full_duplex_e2e import OWNER, VOICE, live, make_lock, until, uploaded
from test_fastbrain_voice_dial_perf import pending_click
from test_qwen_native_vad import _native_live, _NativeVadPeer
from test_stardive_ws_window import _Peer, _Turn

DATA = json.loads(
    (Path(__file__).resolve().parents[1] / "protocol/client-contract/live_confirmation_cases.json").read_bytes()
)


def test_reply_binding_does_not_count_silent_preroll_or_a_previous_capture_epoch():
    recent = PromptAtOnset()
    assert ONSET_PACKETS == DATA["onset_packets"] == 5
    assert recent.observe(0, 7) == 7
    assert [recent.observe(0, 8) for _ in range(5)] == [7, 7, 7, 7, 8]
    assert recent.observe(1, 9) == 9


@pytest.mark.parametrize("case", DATA["cases"], ids=lambda r: r["id"])
def test_only_a_reply_for_the_current_prompt_can_authorize(monkeypatch, case):
    async def run():
        question = pending_click()
        peer = _Peer([_Turn("done 完成")])
        async with live(monkeypatch, [peer], make_lock(lambda _: OWNER)) as (a, client, mic, _dial):
            if case["initial_prompt"]:
                a._pending_confirm = question
            mic.text = case["reply"]
            count = case["new_prompt_after"]
            if count is not None:
                await mic.feed(count)
                question = pending_click()
                a._pending_confirm = question
            if count != 30:
                await mic.feed(30 - (count or 0))
            candidate = a.duplex.current
            assert candidate is not None
            # Same monotonic clock reading, opposite real event order.
            question.created_at = candidate.created_mono
            a.flush_audio()
            await a.duplex.events.join()
            if case["id"] == "deny_current_prompt":
                await until(lambda: client.answers and (not a.turn or a.turn.done()))
                assert client.answers == ["已取消该操作。"]
            else:
                await until(lambda: a.turn and a.turn.done())
            assert (a._pending_confirm is question) == case["pending"]
            assert client.commands == ["click 320 200"] * case["clicks"]
            if case["pending"]:
                assert not uploaded(peer) and not client.answers

    asyncio.run(run())


def test_queued_text_cannot_answer_a_new_question(monkeypatch):
    async def run():
        peer = _Peer([_Turn("done unexpected")])
        async with live(monkeypatch, [peer]) as (a, client, _mic, _dial):
            assert a.submit_text("确认")
            new = pending_click()
            a._pending_confirm = new
            await until(lambda: a.turn and a.turn.done())
            assert a._pending_confirm is new and not client.commands and not client.answers

    asyncio.run(run())


def test_native_vad_does_not_reassign_an_onset_to_a_later_prompt(monkeypatch):
    async def run():
        peer = _NativeVadPeer(vad_replies=[{"reply": "confirm_deny\n"}], vad_trigger_audio_bytes=3200)
        async with _native_live(monkeypatch, [peer]) as (agent, client, mic, dial):
            await mic.feed(3, VOICE)
            prompt = pending_click()
            agent._pending_confirm = prompt
            await mic.feed(16, VOICE)
            assert agent._pending_confirm is prompt and not client.commands
            assert not dial.called and not uploaded(peer)
            # The remaining speech must not reopen as a second reply, and the
            # next genuine answer after a boundary must still be accepted.
            agent.flush_audio()
            await agent.native_vad.events.join()
            await mic.feed(12, VOICE)
            await until(lambda: agent.turn and agent.turn.done())
            assert agent._pending_confirm is None and not client.commands
            assert dial.call_count == 1

    asyncio.run(run())


@pytest.mark.parametrize("following_packet", ["none", "packet", "flush"])
def test_a_failed_final_packet_has_one_sanitized_diagnostic(monkeypatch, capsys, caplog, following_packet):
    marker = "private-close-reason-test-marker"
    cfg = DATA["upload"]

    async def run():
        started = asyncio.Event()
        release = asyncio.Event()

        class FailedAppend(_Peer):
            async def send(self, raw):
                await super().send(raw)
                if self.sent[-1]["type"] == "input_audio_buffer.append":
                    started.set()
                    await release.wait()
                    raise ConnectionClosedError(Close(cfg["close_code"], marker), None, None)

        async with live(monkeypatch, [FailedAppend([_Turn("done unexpected")])], make_lock(lambda _: OWNER)) as (
            a,
            client,
            mic,
            _,
        ):
            await mic.feed(56)
            await started.wait()
            turn = a.duplex.transport._turn
            release.set()
            await turn.task
            assert isinstance(turn.failure, ConnectionClosedError)
            if following_packet == "packet":
                await mic.feed(1)
            elif following_packet == "flush":
                a.flush_audio()
                await a.duplex.events.join()
                await until(lambda: a.turn and a.turn.done())
            assert not client.commands

    asyncio.run(run())
    err = capsys.readouterr().err
    traces = [
        r
        for r in err.splitlines()
        if r.startswith("agent.trace ") and "err=ConnectionClosedError" in r and f"code={cfg['close_code']}" in r
    ]
    assert len(traces) == cfg["diagnostics"] == 1
    assert not cfg["allow_raw_reason"] and marker not in err + caplog.text


def test_an_async_onset_in_flight_cannot_bind_a_new_prompt(monkeypatch):
    async def run():
        peer = _Peer([_Turn("done unexpected")])
        async with live(monkeypatch, [peer], make_lock(lambda _: OWNER)) as (a, client, mic, _dial):
            mic.text = "确认"
            await mic.feed(3)
            prompt = pending_click()
            a._pending_confirm = prompt
            for _ in range(27):
                mic.now += 0.02
                await a.duplex.feed_async(VOICE, round(mic.now * 50), mic.now)
            await a.duplex.events.join()
            a.flush_audio()
            await a.duplex.events.join()
            await until(lambda: a.turn and a.turn.done())
            assert a._pending_confirm is prompt and not client.commands and not uploaded(peer)

    asyncio.run(run())
