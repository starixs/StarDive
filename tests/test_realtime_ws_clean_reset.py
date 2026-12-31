"""TDD & regression tests for clean WS reset on server-retained image tokens,
speech-time 1fps image deduplication/cap, and tightened noise-resistant barge-in (PR 3)."""

from __future__ import annotations

import asyncio
import json
import time

import brain_host
from freefall.live.qwen_direct import _PendingConfirm
from freefall.server.session import HEADER
from freefall.stardive.vision import TILE_GRID_LUMA_BYTES, TILE_GRID_RGB_BYTES
from test_qwen_direct_session import _jpeg
from test_qwen_native_vad import SILENCE, VOICE, _native_live, _NativeVadPeer, _RecordingClient, _until


def _client(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")
    client = _RecordingClient()
    s = client.session
    s.platform, s.capture_mode, s.target_app = "macos", "screen", None
    s.set_memory("Stated preferences: CompactStyle", enabled=True)
    return client


class _DashScopeImageUsagePeer(_NativeVadPeer):
    """Simulates DashScope Realtime reporting retained `video_tokens` in response.done usage."""

    def __init__(self, *args, video_tokens_on_manual: int = 620, video_tokens_on_vad: int = 0, **kwargs):
        super().__init__(*args, **kwargs)
        self._video_tokens_on_manual = video_tokens_on_manual
        self._video_tokens_on_vad = video_tokens_on_vad

    def _emit_vad_completion(self, spec):
        super()._emit_vad_completion(spec)
        if self._video_tokens_on_vad > 0:
            events = [json.loads(self.inbox.get_nowait()) for _ in range(self.inbox.qsize())]
            for ev in events:
                if ev.get("type") == "response.done":
                    usage = ev.setdefault("response", {}).setdefault("usage", {})
                    usage["input_tokens_details"] = {"video_tokens": self._video_tokens_on_vad}
            for ev in events:
                self.inbox.put_nowait(json.dumps(ev))

    def _emit_manual_response(self, reply: str) -> None:
        super()._emit_manual_response(reply)
        if self._video_tokens_on_manual > 0:
            events = [json.loads(self.inbox.get_nowait()) for _ in range(self.inbox.qsize())]
            for ev in events:
                if ev.get("type") == "response.done":
                    usage = ev.setdefault("response", {}).setdefault("usage", {})
                    usage["input_tokens_details"] = {"video_tokens": self._video_tokens_on_manual}
            for ev in events:
                self.inbox.put_nowait(json.dumps(ev))


def test_independent_voice_turn_resets_polluted_ws_after_server_retained_image_tokens(monkeypatch):
    """When DashScope reports non-zero retained video/image tokens on a socket (including from
    `read_native_vad_turn` Step 0), the next independent voice turn must retire and redial a clean
    fresh WS (`dial.call_count == 2`) with zero stale recovery packet, while preserving preferences,
    recent dialogue memory (#1013), and long-term memory (#1017)."""

    async def run():
        client = _client(monkeypatch)
        peer1 = _DashScopeImageUsagePeer(
            vad_replies=[{"transcript": "点中间按钮", "reply": "done 第一轮完成\n"}],
            video_tokens_on_vad=620,
            video_tokens_on_manual=0,
            vad_trigger_audio_bytes=3200,
        )
        peer2 = _DashScopeImageUsagePeer(
            vad_replies=[{"transcript": "打开计算器算15乘18", "reply": "done 270\n"}],
            video_tokens_on_vad=0,
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer1, peer2], client=client) as (agent, _, mic, dial):
            # Seed a durable long-term memory item (#1017) before Turn 1.
            agent.context.apply_llm_ltm_items(
                [
                    {
                        "category": "preference",
                        "key": "units",
                        "summary": "Always prefer metric units in replies",
                        "confidence": 0.95,
                    }
                ],
                persist=False,
            )
            # Turn 1 completes in 1 step with DashScope reporting video_tokens=620 in read_native_vad_turn.
            await mic.feed(12, VOICE)
            await _until(lambda: agent.turn is not None and agent.turn.done() and agent.stats["steps"] >= 1)
            assert dial.call_count == 1
            assert agent.adapter._ws_observed_image_tokens == 620

            # Turn 2 is an independent voice turn -> must retire polluted peer1 and dial fresh peer2!
            await mic.feed(12, VOICE)
            await _until(lambda: agent.stats["turns"] >= 2 and agent.turn.done())

            assert dial.call_count == 2
            assert peer1.closed >= 1
            assert agent.adapter._ws_observed_image_tokens == 0
            p2_wire = json.dumps(peer2.sent, ensure_ascii=False)
            assert "CompactStyle" in p2_wire
            assert "第一轮完成" in p2_wire  # #1013 recent_dialogue_block preserved on fresh WS
            assert "metric units" in p2_wire  # #1017 long_term_memory_block preserved on fresh WS
            assert "MEMORY SNAPSHOT" not in p2_wire
            assert "Earlier voice goal" not in p2_wire

    asyncio.run(run())


def test_continuation_or_paused_goal_keeps_warm_ws_even_with_observed_image_tokens(monkeypatch):
    """Paused-goal continuation must NOT wipe the warm socket prematurely."""

    async def run():
        client = _client(monkeypatch)
        peer = _DashScopeImageUsagePeer(
            vad_replies=[
                {"transcript": "先点这里", "reply": "click 500 500\n"},
                {"transcript": "继续", "reply": "done 已继续完成\n"},
            ],
            manual_replies=["click 600 600\n"],
            video_tokens_on_manual=1240,
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer], client=client) as (agent, _, mic, dial):
            agent.max_steps = 2
            await mic.feed(12, VOICE)
            await _until(lambda: agent.turn is not None and agent.turn.done() and agent._checkpoint_paused)
            assert dial.call_count == 1
            assert agent.adapter._ws_observed_image_tokens == 1240

            peer._vad_triggered = False
            await mic.feed(12, VOICE)
            await _until(lambda: agent.stats["turns"] >= 2 and agent.turn.done())
            assert dial.call_count == 1

    asyncio.run(run())


def test_unrelated_text_and_fast_lane_reset_polluted_ws_preserving_new_text_goal(monkeypatch):
    """An unrelated text turn after a polluted voice socket must reset to a fresh WS while
    preserving its own new text goal, and fast-lane must retire the polluted socket cleanly."""

    async def run():
        # Case A: Unrelated text task after polluted voice socket -> clean fresh WS + preserved text goal.
        client = _client(monkeypatch)
        peer1 = _DashScopeImageUsagePeer(
            vad_replies=[{"transcript": "点一下", "reply": "click 500 500\n"}],
            manual_replies=["done 语音完成\n"],
            video_tokens_on_manual=1860,
            vad_trigger_audio_bytes=3200,
        )
        peer2 = _DashScopeImageUsagePeer(
            manual_replies=["click 400 400\n", "done 新文字任务完成\n"],
            video_tokens_on_manual=0,
        )
        async with _native_live(monkeypatch, [peer1, peer2], client=client) as (agent, _, mic, dial):
            await mic.feed(12, VOICE)
            await _until(lambda: agent.turn is not None and agent.turn.done() and agent.stats["steps"] >= 2)
            assert dial.call_count == 1
            assert agent.adapter._ws_observed_image_tokens == 1860

            await agent._run_utterance(None, "帮我点一下右下角的保存按钮", text_input=True)
            assert dial.call_count == 2
            assert peer1.closed >= 1
            p2_wire = json.dumps(peer2.sent, ensure_ascii=False)
            assert "帮我点一下右下角的保存按钮" in p2_wire
            assert "[Active text goal]: 帮我点一下右下角的保存按钮" in p2_wire

        # Case B: Fast-lane text task after polluted voice socket -> retires polluted socket.
        client_fl = _client(monkeypatch)
        peer_fl = _DashScopeImageUsagePeer(
            vad_replies=[{"transcript": "点一下", "reply": "click 500 500\n"}],
            manual_replies=["done 语音完成\n"],
            video_tokens_on_manual=1240,
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer_fl], client=client_fl) as (agent, _, mic, _dial):
            await mic.feed(12, VOICE)
            await _until(lambda: agent.turn is not None and agent.turn.done() and agent.stats["steps"] >= 2)
            assert agent.adapter._ws is not None
            await agent._run_utterance(None, "打开计算器", text_input=True)
            assert peer_fl.closed >= 1
            assert agent.adapter._ws is None

    asyncio.run(run())


def test_speech_frame_sync_skips_visually_unchanged_grids_and_caps_per_utterance(monkeypatch):
    """1fps speech-time `input_image_buffer.append` must skip visually unchanged frames (<5 coarse
    tiles), STILL upload a steady `changed=False` frame whose screen differs from the last-uploaded
    frame after an earlier rate-limited change (P1 #1), and cap total images per utterance."""

    async def run():
        fake_now = [100.0]
        client = _client(monkeypatch)
        peer = _NativeVadPeer(
            vad_replies=[{"transcript": "长语音测试", "reply": "done 好的\n", "trigger_on_silence_bytes": 38_400}],
            vad_trigger_audio_bytes=3200,
        )

        def _push_frame_with_grid(
            seq: int, color: tuple[int, int, int], *, changed_tiles: dict[int, int], changed=True
        ):
            jpeg = _jpeg(640, 400, color)
            client.session.media(HEADER.pack(1, float(seq), seq) + jpeg)
            luma = bytearray([80] * TILE_GRID_LUMA_BYTES)
            rgb = bytearray([80] * TILE_GRID_RGB_BYTES)
            for idx, val in changed_tiles.items():
                luma[idx] = val
                rgb[idx * 3 : idx * 3 + 3] = bytes((val, val, val))
            f = client.session.ring.newest()
            assert f is not None and f.seq == seq
            f.changed = changed
            f.meta.update(
                meta_received=True,
                display=1,
                tile_grid_luma=bytes(luma),
                tile_grid_rgb=bytes(rgb),
            )
            client.session.live.native_vad.on_frame(f)

        async with _native_live(
            monkeypatch, [peer], client=client, frame_sync_interval_s=1.0, clock=lambda: fake_now[0]
        ) as (
            agent,
            _,
            mic,
            _dial,
        ):
            # Seed initial frame (screen A) before speech onset -> uploaded as frame #1 at t=100.0.
            _push_frame_with_grid(2, (80, 80, 80), changed_tiles={})
            await mic.feed(10, VOICE)
            await _until(lambda: sum(1 for e in peer.sent if e["type"] == "input_image_buffer.append") == 1)

            # +1.5s: different JPEG bytes, only 1 clock-corner tile changed (<5 tiles) -> MUST skip.
            fake_now[0] = 101.5
            _push_frame_with_grid(3, (82, 80, 80), changed_tiles={31: 220}, changed=True)
            await asyncio.sleep(0.03)
            assert sum(1 for e in peer.sent if e["type"] == "input_image_buffer.append") == 1

            # P1 #1 regression: at +0.3s (t=100.3 relative to t=100.0 -> simulate rate limit by setting
            # t=100.4), screen changes A -> B (12 tiles, changed=True) and is dropped by 1fps rate limit.
            fake_now[0] = 100.4
            screen_b_tiles = {i: 210 for i in range(100, 112)}
            _push_frame_with_grid(4, (140, 140, 140), changed_tiles=screen_b_tiles, changed=True)
            await asyncio.sleep(0.03)
            assert sum(1 for e in peer.sent if e["type"] == "input_image_buffer.append") == 1

            # At t=101.6s (>1fps), client sends steady screen B frame marked `changed=False` (adjacent to seq=4).
            # Because tile grids differ vs last-uploaded seq=2 (screen A), seq=5 MUST be uploaded (count = 2)!
            fake_now[0] = 101.6
            _push_frame_with_grid(5, (141, 140, 140), changed_tiles=screen_b_tiles, changed=False)
            await _until(lambda: sum(1 for e in peer.sent if e["type"] == "input_image_buffer.append") == 2)

            # +3.2s: another real UI change (screen C) -> MUST upload (count = 3, reaches cap).
            fake_now[0] = 103.2
            _push_frame_with_grid(6, (200, 140, 140), changed_tiles={i: 30 for i in range(200, 212)}, changed=True)
            await _until(lambda: sum(1 for e in peer.sent if e["type"] == "input_image_buffer.append") == 3)

            # +5.0s & +7.0s: further video changes exceed MAX_SPEECH_SYNC_FRAMES (3) -> MUST skip.
            fake_now[0] = 105.0
            _push_frame_with_grid(7, (20, 200, 140), changed_tiles={i: 240 for i in range(300, 320)}, changed=True)
            await asyncio.sleep(0.03)
            fake_now[0] = 107.0
            _push_frame_with_grid(8, (20, 40, 220), changed_tiles={i: 15 for i in range(400, 420)}, changed=True)
            await asyncio.sleep(0.03)
            assert sum(1 for e in peer.sent if e["type"] == "input_image_buffer.append") == 3

            # Finish utterance cleanly.
            await mic.feed(70, SILENCE)
            await _until(lambda: agent.turn is not None and agent.turn.done())

    asyncio.run(run())


def test_short_noise_burst_while_busy_discarded_cleanly_and_explicit_flush_stop_preserved(monkeypatch):
    """A brief 120ms noise burst while busy must be discarded locally without interrupting Turn 1,
    leaving AudioGate cleanly closed for subsequent utterances; explicit `flush_audio()` of a short
    stop command ('停') while busy must still interrupt (P2 #6 & #7.5)."""

    async def run():
        hold_step1 = asyncio.Event()
        client = _client(monkeypatch)
        peer = _NativeVadPeer(
            vad_replies=[
                {"transcript": "点击两个按钮", "reply": "click 500 500\n"},
                {"transcript": "再点一下", "reply": "done 下一轮正常\n"},
            ],
            manual_replies=["click 900 900\n", "done 两个都点完了\n"],
            hold_manual_event=hold_step1,
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer], client=client) as (agent, _, mic, dial):
            # Start Turn 1 -> Step 0 clicks, Step 1 waits on hold_step1 (agent._busy == True).
            await mic.feed(12, VOICE)
            await _until(lambda: any(e["type"] == "response.create" for e in peer.sent))
            assert agent._busy is True
            assert client.commands == ["click 320 200"]

            # Brief 120ms noise spike (6 x 20ms) followed by 300ms silence while busy.
            await mic.feed(6, VOICE)
            await mic.feed(15, SILENCE)
            await asyncio.sleep(0.03)

            # Must NOT interrupt Turn 1, and local AudioGate must be cleanly closed afterwards.
            assert agent.stats["barge_ins"] == 0
            assert agent.native_vad.current is None
            assert agent.native_vad.gate.state == "closed"
            assert dial.call_count == 1

            # Release Step 1 -> original task completes cleanly!
            hold_step1.set()
            await _until(lambda: agent.turn is not None and agent.turn.done() and not agent._busy)
            assert client.commands == ["click 320 200", "click 576 360"]
            assert client.answers == ["两个都点完了"]

            # Verify a subsequent real utterance opens and executes cleanly after the discard.
            peer._vad_triggered = False
            await mic.feed(12, VOICE)
            await _until(lambda: agent.stats["turns"] >= 2 and agent.turn.done())
            assert client.answers[-1] == "下一轮正常"

        # Part 2 (P2 #6): Explicit `flush_audio()` of a crisp 120ms stop ("停") while busy MUST interrupt!
        hold_b = asyncio.Event()
        client_b = _client(monkeypatch)
        peer_b1 = _NativeVadPeer(
            vad_replies=[{"transcript": "点击两个按钮", "reply": "click 500 500\n"}],
            manual_replies=["click 900 900\n"],
            hold_manual_event=hold_b,
            vad_trigger_audio_bytes=3200,
        )
        peer_b2 = _NativeVadPeer(
            vad_replies=[{"transcript": "停", "reply": "done 已停止\n"}],
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer_b1, peer_b2], client=client_b) as (agent, _, mic, _dial):
            await mic.feed(12, VOICE)
            await _until(lambda: any(e["type"] == "response.create" for e in peer_b1.sent))
            assert agent._busy is True
            # 6 frames = 120ms (< 160ms noise threshold), followed by explicit flush_audio().
            await mic.feed(6, VOICE)
            agent.flush_audio()
            await _until(lambda: agent.stats["barge_ins"] >= 1 and agent.stats["turns"] >= 2 and agent.turn.done())
            assert client_b.answers[-1] == "已停止"

    asyncio.run(run())


def test_stale_onset_barge_in_after_previous_turn_finished_runs_as_independent(monkeypatch):
    """If a turn opened with `barge_in=True` while Turn 1 was winding down, and Turn 1 finishes
    before `_maybe_start_upload` fires, Turn 2 must NOT force `steering=True` / `_BARGE_IN_ANCHOR`
    and must reset a polluted WS cleanly as an independent turn."""

    async def run():
        hold_step1 = asyncio.Event()
        client = _client(monkeypatch)
        peer1 = _DashScopeImageUsagePeer(
            vad_replies=[{"transcript": "点击按钮", "reply": "click 500 500\n"}],
            manual_replies=["done 第一轮完成\n"],
            hold_manual_event=hold_step1,
            video_tokens_on_manual=620,
            vad_trigger_audio_bytes=3200,
        )
        peer2 = _DashScopeImageUsagePeer(
            vad_replies=[{"transcript": "算一下15乘18", "reply": "done 270\n"}],
            video_tokens_on_vad=0,
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer1, peer2], client=client) as (agent, _, mic, dial):
            # Start Turn 1, pause right before Step 1 completes.
            await mic.feed(12, VOICE)
            await _until(lambda: any(e["type"] == "response.create" for e in peer1.sent))
            assert agent._busy is True

            # User starts speaking (6 frames = 120ms onset -> `barge_in=True` stamped at onset, held <160ms).
            await mic.feed(6, VOICE)
            assert agent.native_vad.current is not None and agent.native_vad.current.barge_in is True

            # Turn 1 finishes cleanly BEFORE Turn 2 reaches 160ms / starts upload!
            hold_step1.set()
            await _until(lambda: not agent._busy and agent.turn is not None and agent.turn.done())

            # User continues speaking (6 more frames -> now 240ms voiced while idle!).
            await mic.feed(6, VOICE)
            await _until(lambda: agent.stats["turns"] >= 2 and agent.turn.done())

            assert agent.stats["barge_ins"] == 0
            assert dial.call_count == 2
            p2_wire = json.dumps(peer2.sent, ensure_ascii=False)
            assert "VOICE BARGE-IN" not in p2_wire

    asyncio.run(run())


def test_stale_onset_hold_during_pending_confirm_preserves_warm_ws_and_voice_floor(monkeypatch):
    """P1 #2: If Turn 2 opened while Turn 1 was winding down (`audio_only_confirm=False`, held
    under `BARGE_IN_MIN_VOICED_MS`) and Turn 1 arms `_pending_confirm` before finishing, Turn 2
    must NOT reset Turn 1's warm WS or advance `voice_floor` before being rejected as `stale_confirm`."""

    async def run():
        hold_step1 = asyncio.Event()
        client = _client(monkeypatch)
        peer1 = _DashScopeImageUsagePeer(
            vad_replies=[
                {"transcript": "帮我发邮件给老板", "reply": "click 500 500\n"},
                {"transcript": "杂音提前开口", "reply": "done 不应覆盖\n"},
            ],
            manual_replies=["done 等待确认\n"],
            hold_manual_event=hold_step1,
            video_tokens_on_manual=620,
            vad_trigger_audio_bytes=3200,
        )
        peer2 = _DashScopeImageUsagePeer(
            vad_replies=[{"transcript": "不该拨号", "reply": "done x\n"}],
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer1, peer2], client=client) as (agent, _, mic, dial):
            await mic.feed(12, VOICE)
            await _until(lambda: any(e["type"] == "response.create" for e in peer1.sent))
            assert agent._busy is True

            # Turn 2 opens while Turn 1 is still busy (audio_only_confirm=False, held <160ms).
            await mic.feed(6, VOICE)
            assert agent.native_vad.current is not None and agent.native_vad.current.audio_only_confirm is False

            # Turn 1 finishes and arms `_pending_confirm` right after Turn 2 opened!
            hold_step1.set()
            await _until(lambda: not agent._busy and agent.turn is not None and agent.turn.done())
            floor_before = agent.context.voice_floor
            agent._pending_confirm = _PendingConfirm(
                token="cfm_stale_test",
                summary="发送邮件给老板",
                cmd=None,  # type: ignore[arg-type]
                line="click 500 500",
                mode="drive",
                sensitive_intent=True,
                goal_text="",
                created_at=time.monotonic(),
            )

            # Next audio chunk while idle triggers `_maybe_start_upload` for stale Turn 2 ->
            # must discard cleanly BEFORE touching peer1 or advancing `voice_floor`!
            await mic.feed(1, VOICE)
            await asyncio.sleep(0.03)

            assert dial.call_count == 1
            assert peer1.closed == 0
            assert agent.native_vad.current is None
            assert agent.context.voice_floor == floor_before

    asyncio.run(run())


def test_direct_prepare_native_vad_turn_reset_preserves_resolved_vad_and_sanitizes_pinned_transcript(monkeypatch):
    """P2 #3 & P0-1 defense-in-depth:
    1. Direct `prepare_native_vad_turn` reset after a manual step cleared `active_vad_type` /
       `_acked_transcription` must preserve `_resolved_vad_for` (`vad_type` + ASR enabled).
    2. `read_native_vad_turn` must never store a secret transcript into `_pinned_voice_transcript`."""

    async def run():
        client = _client(monkeypatch)
        peer1 = _DashScopeImageUsagePeer(
            vad_replies=[{"transcript": "输入密码 MyS3cret!99", "reply": "click 500 500\n"}],
            manual_replies=["done 完成\n"],
            video_tokens_on_manual=620,
            vad_trigger_audio_bytes=3200,
        )
        peer2 = _DashScopeImageUsagePeer(
            vad_replies=[{"transcript": "新指令", "reply": "done 好的\n"}],
            vad_trigger_audio_bytes=3200,
        )
        async with _native_live(monkeypatch, [peer1, peer2], client=client, vad_type="semantic_vad") as (
            agent,
            _,
            mic,
            dial,
        ):
            # Step 0 receives secret ASR -> adapter._pinned_voice_transcript must stay empty (defense-in-depth).
            await mic.feed(12, VOICE)
            await _until(lambda: agent.turn is not None and agent.turn.done() and agent.stats["steps"] >= 2)
            assert agent.adapter._pinned_voice_transcript == ""
            assert agent.adapter._ws_observed_image_tokens == 620
            # After manual Step 1, `active_vad_type` and `_acked_transcription` were cleared to None,
            # while `_resolved_vad_for` retained `("semantic_vad", True)`.
            assert agent.adapter.active_vad_type is None
            assert agent.adapter._acked_transcription is None
            assert agent.adapter._resolved_vad_for == ("semantic_vad", True)

            # Call `prepare_native_vad_turn` directly on an independent context -> must redial peer2
            # preserving `semantic_vad` and `input_audio_transcription`!
            agent.context.begin_voice(continuing=False)
            prep = await agent.adapter.prepare_native_vad_turn(
                agent.context, steering=False, preserve_paused_goal=False
            )
            assert dial.call_count == 2
            assert prep["ws"] is peer2
            assert agent.adapter._ws_observed_image_tokens == 0
            p2_updates = [e for e in peer2.sent if e.get("type") == "session.update"]
            assert p2_updates
            sess = p2_updates[-1]["session"]
            assert sess["turn_detection"]["type"] == "semantic_vad"
            assert sess.get("input_audio_transcription") is not None

    asyncio.run(run())
