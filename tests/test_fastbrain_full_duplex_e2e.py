"""Offline microphone -> actual Qwen JSON -> Session -> desktop receipts."""

import asyncio
import base64
import json
import math
import struct
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("numpy")

from freefall.audio import local_speech  # noqa: E402
from freefall.audio.silero import SileroDetector  # noqa: E402
from freefall.live.base import resample_pcm16  # noqa: E402
from freefall.live.qwen_direct import QwenDirectLiveAgent  # noqa: E402
from freefall.live.qwen_duplex import QwenDuplex  # noqa: E402
from freefall.stardive.adapters import qwen_realtime  # noqa: E402
from freefall.stardive.audio_gate import AudioGate  # noqa: E402
from freefall.stardive.vision import scale_frame  # noqa: E402
from test_mac_speaker_lock import OWNER, OTHER, make_lock  # noqa: E402
from test_qwen_live_control import Client  # noqa: E402
from test_stardive_private_replay import read_index  # noqa: E402
from test_stardive_ws_window import _Peer, _Turn, _created  # noqa: E402


def tone(level):
    return struct.pack("<480h", *(int(level * math.sin(i * math.pi / 30)) for i in range(480)))


VOICE = tone(3000)
SILENCE = bytes(960)


def uploaded(peer):
    return b"".join(base64.b64decode(e["audio"]) for e in peer.sent if e["type"] == "input_audio_buffer.append")


async def until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0)


class Mic:
    def __init__(self, agent):
        self.agent = agent
        self.now = 0
        self.text = None

    async def transcribe(self, pcm, rate):
        assert rate == 16000
        return self.text

    async def feed(self, n, packet=VOICE):
        for _ in range(n):
            self.now += 0.02
            self.agent.feed_audio_packet(packet, round(self.now * 50), self.now)
            await asyncio.sleep(0)
        await self.agent.duplex.events.join()

    async def say(self, text, n=12):
        self.text = text
        await self.feed(n)
        self.agent.flush_audio()
        await self.agent.duplex.events.join()


@asynccontextmanager
async def live(monkeypatch, peers, lock=None, client=None, *, record_replay=False):
    dial = AsyncMock(side_effect=peers)
    monkeypatch.setattr(qwen_realtime, "ws_connect", dial)
    client = client or Client("success")
    gate = AudioGate(SileroDetector(probability=lambda samples: 1), clock=lambda: mic.now)
    adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
    a = client.session.live = QwenDirectLiveAgent(
        client.session,
        adapter=adapter,
        db_path=":memory:",
        audio_gate=gate,
        speaker_lock=lock,
        stream_audio_live=True,
        heartbeat_s=0.1,
        record_replay=record_replay,
    )
    mic = a.duplex.recognizer = Mic(a)
    await a.start()
    client.frame(1)
    try:
        async with asyncio.timeout(40):
            yield a, client, mic, dial
    finally:
        await a.close()


def test_idle_noise_speech_and_warm_tail(monkeypatch):
    from freefall.stardive import lazy_transport

    async def run():
        # Advance only the transport's idle wait. Moving the whole event loop
        # forward 31 s also consumes the surrounding 40 s test deadline.
        expires = asyncio.Event()
        idle_delays = {}

        async def wait_for_idle(delay):
            idle_delays[asyncio.current_task()] = delay
            await expires.wait()

        transport_asyncio = SimpleNamespace(**vars(asyncio))
        transport_asyncio.sleep = wait_for_idle
        monkeypatch.setattr(lazy_transport, "asyncio", transport_asyncio)
        peer = _Peer([_Turn("click 500 500", "打开文件"), _Turn("ask 继续吗")])
        async with live(monkeypatch, [peer]) as (a, client, mic, dial):
            assert a.speaker_lock.state.status == "disabled"
            await mic.feed(3000, SILENCE)
            # Also exercise the energy-only fallback above its RMS threshold.
            detector = a.duplex.gate.detector
            a.duplex.gate.detector = SileroDetector("/dev/null")
            await mic.feed(50, tone(1100))
            await mic.feed(20, SILENCE)
            a.duplex.gate.detector = detector
            await mic.feed(4)
            await mic.feed(20, SILENCE)
            assert not dial.called and not peer.sent and not a.stats["turns"]
            # The simulated minute of idle audio must not leave the first
            # command targeting the screen from before that idle period.
            client.frame(2)
            await mic.feed(8)
            await until(lambda: uploaded(peer))
            assert dial.call_count == 1 and not client.commands
            await mic.feed(22)
            await mic.feed(30, SILENCE)
            await until(lambda: a.turn and a.turn.done())
            assert client.commands == ["click 320 200"]
            assert client.session.ring.seq == 3  # receipt followed by a distinct screen update
            # The second (visual-only) step seeds exactly 40 ms of silence.
            assert sum(e["type"] == "input_audio_buffer.commit" for e in peer.sent) == 2
            assert uploaded(peer) == bytes(4800) + resample_pcm16(VOICE, 24000, 16000) * 30 + bytes(640 * 15 + 1280)
            session_upd = next(e["session"] for e in peer.sent if e["type"] == "session.update")
            assert "input_audio_transcription" not in session_upd
            assert client.answers == ["继续吗"]
            await until(lambda: a.duplex.transport._idle in idle_delays)
            assert idle_delays[a.duplex.transport._idle] == 30
            assert not peer.closed and a.adapter._ws is not None
            expires.set()
            await until(lambda: peer.closed)
            assert a.adapter._ws is None

    asyncio.run(run())


@pytest.mark.parametrize("policy", ["strict_zero_upload", "speculative_lock"])
def test_speaker_reject_and_unlock(monkeypatch, policy):
    async def run():
        peer = _Peer([_Turn("click 500 500", "点击确认"), _Turn("done 好")])
        other = _Peer()
        answers = iter([OTHER, OWNER])
        lock = make_lock(lambda _: next(answers), upload_policy=policy)
        strict = policy == "strict_zero_upload"
        async with live(monkeypatch, [peer] if strict else [other, peer], lock) as (a, client, mic, dial):
            await mic.feed(50)
            assert lock.state.status == "rejected" and not client.commands
            assert dial.call_count == int(not strict)
            assert bool(uploaded(other)) == (not strict)
            await mic.feed(49)
            assert bool(uploaded(peer)) == (not strict)
            await mic.feed(2)
            a.flush_audio()
            await until(lambda: a.turn and a.turn.done())
            assert lock.state.verified and client.commands == ["click 320 200"]
            assert uploaded(peer) == resample_pcm16(VOICE, 24000, 16000) * 51 + bytes(1280)

    asyncio.run(run())


@pytest.mark.parametrize("resume", [False, True])
def test_speculation_holds_until_commit_or_merges(monkeypatch, resume):
    async def run():
        old = _Peer([_Turn("click 500 500", "原指令"), _Turn("done 好")])
        new = _Peer([_Turn("click 250 500", "合并指令"), _Turn("done 好")])
        async with live(monkeypatch, [old, new]) as (a, client, mic, dial):
            mic.text = "原指令"
            await mic.feed(12)
            await mic.feed(15, SILENCE)
            c = a.duplex.current
            await until(lambda: c.preview and c.preview.done())
            assert not client.commands and not a.context.primary_goal
            if resume:
                mic.text = "打开文件"
                await mic.feed(10)
                assert c.preview is None and not client.commands
                await mic.feed(15, SILENCE)
            else:
                await mic.feed(15, SILENCE)
            await until(lambda: a.turn and a.turn.done())
            assert client.commands == ["click 160 200" if resume else "click 320 200"]
            assert dial.call_count == 1 + int(resume)
            if resume:
                voice = resample_pcm16(VOICE, 24000, 16000)
                assert uploaded(new) == voice * 12 + bytes(640 * 15) + voice * 10 + bytes(640 * 15 + 1280)
                assert sum(e["type"] == "input_audio_buffer.commit" for e in new.sent) == 2

    asyncio.run(run())


class BusyClient(Client):
    def __init__(self):
        super().__init__("success")
        self.release = asyncio.Event()
        self.waiting = asyncio.Event()

    async def send(self, raw):
        if "computer.commands" in raw and not self.commands:
            self.waiting.set()
            await self.release.wait()
        await super().send(raw)


@pytest.mark.parametrize("branch", ["abort", "steer", "follow_up", "fast_stop"])
def test_busy_arbitration(monkeypatch, branch):
    async def run():
        peer = _Peer(
            [
                _Turn("click 500 500"),
                _Turn("done 完成", "改成右边" if branch == "steer" else None),
                _Turn("done 保存", "顺便保存新版"),
                _Turn("done 打开", "顺便打开文件"),
            ]
        )
        lock = make_lock(lambda _: OTHER) if branch == "fast_stop" else None
        async with live(monkeypatch, [peer], lock, BusyClient()) as (a, client, mic, dial):
            a.submit_text("整理清单")
            await client.waiting.wait()
            main = a.turn
            if lock:
                await mic.feed(50)
                assert not main.done() and lock.state.status == "rejected"
                await mic.say("停")
                assert lock.state.status == "fast_stop" and not lock.state.verified
            else:
                await mic.say("嗯")
                assert not client.answers and not main.done()
                await mic.say("进度怎么样了")
                assert len(client.answers) == 1 and "正在处理" in client.answers[0] and not main.done()
                await mic.say("顺便保存旧版")
                await mic.say("顺便保存新版", n=17)
                assert not main.done() and uploaded(peer) == bytes(1280)
                if branch == "follow_up":
                    await mic.say("顺便打开文件")
                    client.release.set()
                    await until(lambda: peer._turn == 4 and a.turn.done())
                    assert client.commands == ["click 320 200"]
                    assert a.stats["turns"] == 3
                elif branch == "steer":
                    await mic.say("改成右边")
                    await until(lambda: a.turn is not main and a.turn.done())
                    assert "改成右边" in "\n".join(_created(peer))
                    assert a.context.primary_goal.text == "整理清单"
                    assert not peer.closed and not client.commands
                    await until(lambda: peer._turn == 3 and a.turn.done())
                    assert a.duplex.mailbox.pop_next(a.duplex.epoch) is None
                else:
                    await mic.say("停")
                if branch in ("steer", "follow_up"):
                    # The replacement save has 17 packets, the correction and open have 12.
                    commits = []
                    size = 0
                    for event in peer.sent:
                        if event["type"] == "input_audio_buffer.append":
                            size += len(base64.b64decode(event["audio"]))
                        if event["type"] == "input_audio_buffer.commit":
                            commits.append(size)
                            size = 0
                    if branch == "steer":
                        assert commits == [1280, 12 * 640, 17 * 640]
                    else:
                        assert commits == [1280, 1280, 17 * 640, 12 * 640]
            if branch in ("abort", "fast_stop"):
                await until(main.done)
                assert not client.commands and not a.s.pending
                assert a.duplex.mailbox.pop_next(a.duplex.epoch) is None
            assert dial.call_count == 1

    asyncio.run(run())


@pytest.mark.parametrize("busy", [False, True])
def test_blocked_packets_count_once_at_endpoint(monkeypatch, tmp_path, busy):
    async def run():
        monkeypatch.setenv("HOME", str(tmp_path))
        client = Client("success")
        session = client.session
        async with live(monkeypatch, [], client=client, record_replay=True) as (a, client, mic, dial):
            session.note_frames_held("SECRET_BANK_WINDOW")
            a._busy = busy
            await mic.feed(30)
            assert not client.answers
            await mic.feed(35, SILENCE)
            a._busy = False
            assert len(client.answers) == (0 if busy else 1)
            dial.assert_not_called()
        index = read_index(a.replay.dir)
        assert sum(e["kind"] == "voice" for e in index["events"]) == 1
        assert [e["reason"] for e in index["events"] if e["kind"] == "speech_skip"] == ["frame_held"]
        assert "SECRET_BANK_WINDOW" not in json.dumps([index, client.answers])

    asyncio.run(run())


def test_second_barge_during_listening_releases_transport(monkeypatch):
    async def run():
        monkeypatch.setattr(local_speech, "is_bundled", lambda _: False)
        first = _Peer([_Turn("click 500 500\nclick 600 600\n")])
        next_peer = _Peer([_Turn("done 已恢复", "再点一次")])
        async with live(monkeypatch, [first, next_peer], client=BusyClient()) as (a, client, mic, dial):
            a.duplex.recognizer = None
            listening = asyncio.Event()
            label = client.session.label

            async def slow_label(text):
                if text == "Listening" and client.waiting.is_set() and not listening.is_set():
                    listening.set()
                    await asyncio.Future()
                await label(text)

            monkeypatch.setattr(client.session, "label", slow_label)
            a.submit_text("开始任务")
            await client.waiting.wait()
            a.feed_audio(VOICE * 10)
            a.flush_audio()
            await until(listening.is_set)
            a.feed_audio(VOICE * 10)
            a.flush_audio()
            await until(lambda: client.answers and a.turn.done())
            assert not a.stats["last_error"]
            assert client.answers == ["已恢复"]
            assert uploaded(next_peer) and not client.commands

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["missing", "transcribe", "oserror"])
def test_busy_stop_without_local_transcript(monkeypatch, failure):
    async def run():
        main_peer = _Peer([_Turn("click 100 100"), _Turn("click 200 200"), _Turn("done 好")])
        stop_peer = _Peer([_Turn("click 300 300\n", status="cancelled"), _Turn("done 已停止")])
        async with live(monkeypatch, [main_peer, stop_peer], client=BusyClient()) as (a, client, mic, dial):
            trace = Mock(wraps=a._trace)
            monkeypatch.setattr(a, "_trace", trace)
            missing = failure != "transcribe"
            if missing:
                bundled = Mock(side_effect=OSError("EACCES")) if failure == "oserror" else Mock(return_value=False)
                monkeypatch.setattr(local_speech, "is_bundled", bundled)
                a.duplex.recognizer = None
            else:
                mic.transcribe = AsyncMock(side_effect=RuntimeError("ASR failed"))
            a.submit_text("连续点击两个按钮")
            await client.waiting.wait()
            main = a.turn
            await mic.feed(15)
            assert not a._speech_ready.is_set()
            assert bool(main.cancelling() or main.done()) == missing
            if failure == "oserror":
                trace.assert_any_call("local_transcription_unavailable")
            await mic.feed(35, SILENCE)
            assert main.cancelling() or main.done()
            client.release.set()
            await until(lambda: stop_peer._turn == 1 and a.turn.done())
            assert main.done() and main_peer._turn == 1 and not client.commands
            assert uploaded(stop_peer) and a.stats["last_error"] == "response_cancelled"
            assert a.duplex.mailbox.pop_next(a.duplex.epoch) is None

    asyncio.run(run())


def test_preview_frame_change_recommits_latest(monkeypatch):
    async def run():
        old = _Peer([_Turn("click 500 500", "原指令")])
        new = _Peer([_Turn("click 250 500", "原指令"), _Turn("done 好")])
        async with live(monkeypatch, [old, new]) as (a, client, mic, dial):
            mic.text = "原指令"
            await mic.feed(12)
            await mic.feed(15, SILENCE)
            c = a.duplex.current
            await until(lambda: c.preview and c.preview.done())
            client.frame(2)
            # The receipt must advance beyond the intervening frame.
            monkeypatch.setattr(client, "frame", lambda seq: Client.frame(client, seq + 1))
            frame = a.s.ring.newest()
            expected = scale_frame(
                frame.jpeg, frame_ts=frame.t, seq=frame.seq, tier="cruise", budget_tokens=a.cruise_budget
            )
            await mic.feed(15, SILENCE)
            await until(lambda: a.turn and a.turn.done())
            assert client.commands == ["click 160 200"] and not a.stats["last_error"]
            assert old.transport.abort.called and dial.call_count == 2
            assert next(e["image"] for e in new.sent if "image" in e) == expected.b64()
            assert uploaded(new) == bytes(c.eou.pcm_buf) + bytes(1280)
            assert all("连接失败" not in answer for answer in client.answers)

    asyncio.run(run())


@pytest.mark.parametrize("age_ms", [499, 500, 501])
def test_session_clock_offset(monkeypatch, age_ms):
    async def run():
        async with live(monkeypatch, [_Peer()]) as (a, client, mic, dial):
            gate = a.duplex.gate
            gate.clock = lambda: mic.now + 2.0
            await mic.feed(6)
            assert gate.state == "open" and dial.called
            mic.now = 0.62
            a.feed_audio_packet(VOICE, 7, mic.now - age_ms / 1000)
            assert gate.state == ("closed" if age_ms > 500 else "open")

    asyncio.run(run())


def test_capture_clock():
    frame = SimpleNamespace(meta={"captured": 1.2, "client_ts": 2.3}, t=3.4)
    stamp = QwenDirectLiveAgent._frame_wire_ts
    assert stamp(frame, 3.4) == 2.3
    duplex = SimpleNamespace(
        agent=SimpleNamespace(s=SimpleNamespace(ring=SimpleNamespace(newest=lambda: frame)), _frame_wire_ts=stamp)
    )
    assert QwenDuplex.frame_ts(duplex) == 1.2
    frame.meta.pop("captured")
    assert QwenDuplex.frame_ts(duplex) == 2.3
    frame.meta.clear()
    assert stamp(frame, 3.4) is None
    assert QwenDuplex.frame_ts(duplex) == 3.4


def test_nack_rebinds_only_pending_speech_on_resume(monkeypatch):
    async def run():
        first = _Peer([_Turn("click 500 500")])
        resumed = _Peer([_Turn("done 好", "继续"), _Turn("done 已保存", "顺便保存")])
        async with live(monkeypatch, [first, resumed], client=BusyClient()) as (a, client, mic, dial):
            a.submit_text("整理")
            await client.waiting.wait()
            await mic.say("顺便保存")
            await a.takeover()
            assert dial.call_count == 1 and not client.commands
            client.frame(2)
            a.s.ring.newest().meta["captured"] = 1.95
            await mic.say("继续")
            await until(lambda: resumed._turn == 2 and a.turn.done())
            assert "frame_ts=1.95" in "\n".join(_created(resumed))
            assert not client.commands

    asyncio.run(run())


def test_long_pause_and_stale_ingress(monkeypatch):
    async def run():
        peer = _Peer([_Turn("done ok", "帮我把")])
        async with live(monkeypatch, [peer]) as (a, client, mic, dial):
            mic.text = "帮我把"
            await mic.feed(12)
            await mic.feed(44, SILENCE)
            assert a.duplex.gate.state == "open" and not peer._turn
            await mic.feed(1, SILENCE)
            await until(lambda: a.turn and a.turn.done())
            assert uploaded(peer) == resample_pcm16(VOICE, 24000, 16000) * 12 + bytes(640 * 45)
            await mic.feed(6)
            a.feed_audio_packet(VOICE, 64, mic.now - 0.501)
            await until(lambda: a.adapter._ws is None)
            assert not client.commands and peer._turn == 1 and a.duplex.gate.state == "closed"

    asyncio.run(run())


def test_macos_store_mounted_without_dial(monkeypatch):
    from freefall.audio.speaker_profile import MacSpeakerProfileStore, MemoryProfileBackend
    from freefall.audio.speaker_embedding import MODEL_SHA256
    from freefall.config import Config

    async def run():
        client = Client("success")
        s = client.session
        s.owner = True
        s.platform = "macos"
        s.mac_speaker_store = MacSpeakerProfileStore(MemoryProfileBackend())
        s.mac_speaker_store.save_enrollment(OWNER, model_sha256=MODEL_SHA256, enabled=True)
        dial = AsyncMock()
        monkeypatch.setattr(qwen_realtime, "ws_connect", dial)
        monkeypatch.setattr(Config, "api_key", lambda *args: "offline")
        await s.live_start("qwen-direct:qwen3.8-omni-flash-realtime")
        try:
            assert s.live.speaker_lock.state.status == "idle" and not dial.called
            assert not s.live.speaker_lock.can_dispatch_action(0, "1")
        finally:
            await s.live_stop()

    asyncio.run(run())


def test_text_once_without_microphone(monkeypatch):
    async def run():
        client = Client("success")
        peer = _Peer([_Turn("done 已确认")])
        dial = AsyncMock(return_value=peer)
        monkeypatch.setattr(qwen_realtime, "ws_connect", dial)
        a = QwenDirectLiveAgent(
            client.session, adapter=qwen_realtime.QwenRealtimeAdapter("offline"), db_path=":memory:"
        )
        client.frame(1)
        try:
            assert not dial.called
            await a.run_text_once("检查清单")
            assert dial.call_count == 1 and peer.closed == 1
            assert "检查清单" in "\n".join(_created(peer))
            assert a.stats["steps"] == 1 and not a.stats["last_error"]
        finally:
            await a.close()

    asyncio.run(run())


def test_verified_long_prompt_survives_pause_and_correction(monkeypatch):
    async def run():
        peer = _Peer([_Turn("ask 继续吗", "第三张照片")])
        lock = make_lock(lambda _: OWNER, upload_policy="strict_zero_upload")
        async with live(monkeypatch, [peer], lock) as (a, client, mic, dial):
            mic.text = "帮我打开第二张，不对"
            await mic.feed(2250)
            await mic.feed(40, SILENCE)
            assert lock.state.verified and uploaded(peer)
            assert not any(e["type"] == "input_audio_buffer.commit" for e in peer.sent)
            mic.text = "帮我打开第二张，不对，第三张照片，先别收藏"
            await mic.feed(50)
            await mic.feed(54, SILENCE)
            assert not any(e["type"] == "input_audio_buffer.commit" for e in peer.sent)
            await mic.feed(1, SILENCE)
            await until(lambda: a.turn and a.turn.done())
            voice = resample_pcm16(VOICE, 24000, 16000)
            assert uploaded(peer) == voice * 2250 + bytes(640 * 40) + voice * 50 + bytes(640 * 55)
            assert sum(e["type"] == "input_audio_buffer.commit" for e in peer.sent) == 1
            assert dial.call_count == 1 and not client.commands

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["failed", "cancelled", "replaced"])
def test_reuse_preview_encoding_releases_only_its_failed_task(monkeypatch, outcome):
    async def run():
        async with live(monkeypatch, [_Peer([])]) as (a, client, mic, _):
            started, release = asyncio.Event(), asyncio.Event()
            failure = OSError("preview encoding")

            async def encode(*args, **kwargs):
                if started.is_set():
                    await asyncio.Future()  # Keep the successor pending until cancelled.
                started.set()
                await release.wait()
                raise failure

            monkeypatch.setattr(a, "_run_vision", encode)
            mic.text = "查看窗口"
            await mic.feed(12)
            await mic.feed(15, SILENCE)
            await until(started.is_set)
            speech = a.duplex.current
            first = speech.preview
            assert a.duplex._preview_image.task is first
            if outcome == "replaced":
                a.duplex.preview(speech)
                assert speech.preview is not first
            if outcome == "cancelled":
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
            else:
                release.set()
                with pytest.raises(OSError) as exc:
                    await first
                assert exc.value is failure
            if outcome == "replaced":
                assert a.duplex._preview_image.task is speech.preview
                speech.preview.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await speech.preview
            assert a.duplex._preview_image is None
            assert not client.commands and not client.answers

    asyncio.run(run())


@pytest.mark.parametrize("change", ["none", "cursor", "budget", "retire"])
def test_reuse_preview_encoding_only_for_identical_settings(monkeypatch, change):
    async def run():
        peer = _Peer([_Turn("done 好", "查看窗口")])
        async with live(monkeypatch, [peer]) as (a, client, mic, dial):
            encode = AsyncMock(wraps=a._run_vision)
            monkeypatch.setattr(a, "_run_vision", encode)
            mic.text = "查看窗口"
            await mic.feed(12)
            await mic.feed(15, SILENCE)
            speech = a.duplex.current
            await until(lambda: speech.preview and speech.preview.done())
            assert sum(call.args[0] is scale_frame for call in encode.await_args_list) == 1
            assert not client.commands and not client.answers
            if change == "retire":
                await a.duplex.discard(speech, "cancelled")
                assert getattr(a.duplex, "_preview_image", None) is None and not client.commands
                return
            queued = a.context.queue_turn
            observed = []

            def on_queue(turn, *args, **kwargs):
                observed.append((turn.frame, getattr(a.duplex, "_preview_image", None) is None))
                return queued(turn, *args, **kwargs)

            monkeypatch.setattr(a.context, "queue_turn", on_queue)
            if change == "cursor":
                frame = a.s.ring.newest()
                cursor = (frame.meta.get("display"), frame.meta.get("region"), (300, 300))
                monkeypatch.setattr(a, "_cursor_from_pointer", lambda: cursor)
            elif change == "budget":
                a.cruise_budget = 256

            await mic.feed(15, SILENCE)
            await until(lambda: a.turn and a.turn.done())
            await a.turn
            assert client.answers == ["好"] and not client.commands
            assert dial.call_count == 1 and sum("image" in e for e in peer.sent) == 1
            calls = [call for call in encode.await_args_list if call.args[0] is scale_frame]
            assert len(calls) == (1 if change == "none" else 2)
            ((archived, released),) = observed
            assert released
            if change == "none":
                assert a.duplex._preview_image is None
                assert archived is not None and archived.b64() == next(e["image"] for e in peer.sent if "image" in e)
            elif change == "cursor":
                assert calls[-1].kwargs["cursor_norm"] == (300, 300)
            elif change == "budget":
                assert calls[-1].kwargs["budget_tokens"] == 256

    asyncio.run(run())
