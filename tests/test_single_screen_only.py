"""TDD tests verifying the Python brain & server enforce single-screen-only sessions.

Multi-display linked streaming (display_segments / live.shared-displays / mosaic /
read-only reference screens) and single-app Private capture (capture="app" /
target_app / private_click / bound_type / single_window / ax.elements) are all
removed cleanly from the brain & server.
"""

import asyncio
import importlib
import json
from io import BytesIO

import pytest
from PIL import Image

from freefall.config import Config
from freefall.server.session import HEADER, Session


class FakeWS:
    def __init__(self):
        self.sent: list[dict] = []

    async def send(self, msg):
        if isinstance(msg, str):
            self.sent.append(json.loads(msg))


def _jpeg(w: int = 64, h: int = 48) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (w, h), "white").save(buf, "JPEG")
    return buf.getvalue()


def _display(display_id: int, origin: list[int] | None = None) -> dict:
    return {
        "id": display_id,
        "width_pt": 1440,
        "height_pt": 900,
        "scale": 2.0,
        "origin": origin if origin is not None else [0, 0],
    }


def test_display_stream_module_and_mosaic_helpers_are_removed():
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("freefall.server.display_stream")

    from freefall.live import qwen_direct
    from freefall.stardive import vision

    assert not hasattr(vision, "remap_dsl_command_from_mosaic")
    assert not hasattr(qwen_direct.QwenDirectLiveAgent, "_build_linked_mosaic")
    assert not hasattr(qwen_direct.QwenDirectLiveAgent, "_mosaic_prompt_hint")
    assert not hasattr(qwen_direct.QwenDirectLiveAgent, "_frame_is_readonly_display")


@pytest.mark.parametrize(
    "bad_create",
    [
        # More than one display in session.create
        {
            "mode": "drive",
            "modes": ["drive"],
            "displays": [_display(1, [0, 0]), _display(2, [1440, 0])],
        },
        # Multi-display capabilities
        {
            "mode": "drive",
            "modes": ["drive"],
            "displays": [_display(1)],
            "capabilities": ["live", "live.shared-displays"],
        },
        {
            "mode": "drive",
            "modes": ["drive"],
            "displays": [_display(1)],
            "capabilities": ["live", "screen.segments.v1"],
        },
        # Single-app / Private capture mode
        {
            "mode": "drive",
            "modes": ["drive"],
            "displays": [_display(1)],
            "capture": "app",
        },
        {
            "mode": "background",
            "modes": ["background"],
            "displays": [_display(1)],
            "target_app": "Notes",
        },
        {
            "mode": "background",
            "modes": ["background"],
            "displays": [_display(1)],
            "capture": "app",
            "target_app": "Notes",
        },
        # Single-app private capabilities
        {
            "mode": "background",
            "modes": ["background"],
            "displays": [_display(1)],
            "capabilities": ["input.single_window"],
        },
        {
            "mode": "background",
            "modes": ["background"],
            "displays": [_display(1)],
            "capabilities": ["input.private_click"],
        },
        {
            "mode": "background",
            "modes": ["background"],
            "displays": [_display(1)],
            "capabilities": ["input.bound_type"],
        },
        {
            "mode": "background",
            "modes": ["background"],
            "displays": [_display(1)],
            "capabilities": ["ax.elements"],
        },
    ],
)
def test_session_create_rejects_multi_display_and_app_scope(bad_create):
    async def run():
        s = Session(Config(provider="fake:demo", decider="local"), FakeWS())
        with pytest.raises(ValueError):
            await s.create(bad_create)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("display_id", "origin", "mode"),
    [
        (1, [0, 0], "drive"),
        (2, [-1920, 0], "drive"),
        (2, [1512, 0], "background"),
    ],
)
def test_session_create_accepts_single_chosen_display_only(display_id, origin, mode):
    async def run():
        ws = FakeWS()
        s = Session(Config(provider="fake:demo", decider="local"), ws)
        await s.create(
            {
                "mode": mode,
                "modes": [mode],
                "displays": [_display(display_id, origin)],
                "capabilities": ["ax.query", "live", "voice.out"],
            }
        )
        assert s.display == display_id
        assert list(s.displays.keys()) == [display_id]
        assert not hasattr(s, "display_inbox")
        assert getattr(s, "private_capture", False) is False
        created = [m["data"] for m in ws.sent if m["type"] == "session.created"][0]
        assert "display_segments" not in created

    asyncio.run(run())


def test_session_ignores_other_display_pointer_and_rejects_display_segment_media():
    async def run():
        ws = FakeWS()
        s = Session(Config(provider="fake:demo", decider="local"), ws)
        await s.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "displays": [_display(2, [1440, 0])],
            }
        )
        # Kind 4 (display_segment) binary media must be rejected and not accepted as a frame.
        with pytest.raises(ValueError):
            s.media(HEADER.pack(4, 0.5, 1) + _jpeg())
        assert s.ring.newest() is None

        # Normal kind 1 frame on the shared display works.
        s.media(HEADER.pack(1, 0.5, 2) + _jpeg())
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m1",
                    "session": s.id,
                    "ts": 0.5,
                    "data": {"seq": 2, "width": 64, "height": 48, "display": 2, "scale": 2.0, "changed_rect": []},
                }
            )
        )
        frame = s.ring.newest()
        assert frame is not None
        # pointer_px(frame, None) never reads unguarded self.state["pointer"].
        s.state["pointer"] = {"x": 2160, "y": 450}
        assert s.pointer_px(frame) is None
        # Pointer on unshared display (x=200 < 1440) maps to None.
        assert s.pointer_px(frame, {"x": 200, "y": 300}) is None
        # Pointer inside shared display (x=1440+720, y=450) maps inside frame.
        assert s.pointer_px(frame, {"x": 2160, "y": 450}) == (32, 24)

        # media.frame.meta with an unshared display ID must be rejected and dropped.
        s.media(HEADER.pack(1, 0.6, 3) + _jpeg())
        with pytest.raises(ValueError, match="outside shared scope"):
            await s.receive(
                json.dumps(
                    {
                        "type": "media.frame.meta",
                        "id": "m2",
                        "session": s.id,
                        "ts": 0.6,
                        "data": {"seq": 3, "width": 64, "height": 48, "display": 1, "scale": 2.0, "changed_rect": []},
                    }
                )
            )
        assert s.ring.newest().seq == 2

    asyncio.run(run())


def test_client_state_clears_omitted_frontmost_app_and_rejects_off_display_pointer():
    async def run():
        ws = FakeWS()
        s = Session(Config(provider="fake:demo", decider="local"), ws)
        await s.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "displays": [_display(1, [0, 0])],
            }
        )
        # First state: Safari active and cursor inside Display 1 [0..1440, 0..900].
        await s.receive(
            json.dumps(
                {
                    "type": "client.state",
                    "id": "cs1",
                    "session": s.id,
                    "ts": 1.0,
                    "data": {
                        "held": [],
                        "frontmost_app": "Safari",
                        "frontmost_bundle": "com.apple.Safari",
                        "pointer": {"x": 500, "y": 400},
                    },
                }
            )
        )
        assert s.state["frontmost_app"] == "Safari"
        assert s.state["pointer"] == {"x": 500.0, "y": 400.0}
        # Record an AI resting point to verify off-display pointer does NOT wipe the AI barrier.
        s.pointer_trail.mark_ai_pointer_action(500.0, 400.0, ts=1.1)
        assert s.pointer_trail._ai_resting_pt == (500.0, 400.0)

        # Second state: user switches to unshared Display 2 -> frontmost_app omitted, pointer off-display.
        await s.receive(
            json.dumps(
                {
                    "type": "client.state",
                    "id": "cs2",
                    "session": s.id,
                    "ts": 1.5,
                    "data": {"held": [], "pointer": {"x": 2200, "y": 400}},
                }
            )
        )
        assert "frontmost_app" not in s.state
        assert "frontmost_bundle" not in s.state
        assert "pointer" not in s.state
        assert s.pointer_trail._ai_resting_pt == (500.0, 400.0)

        # Non-list capabilities must raise ValueError (not TypeError).
        s2 = Session(Config(provider="fake:demo", decider="local"), FakeWS())
        with pytest.raises(ValueError, match="capabilities"):
            await s2.create({"mode": "drive", "modes": ["drive"], "capabilities": None})

        # Explicit `"pointer": null` on input.text.append must clear stale s.state["pointer"] & pointer_trail.
        await s.receive(
            json.dumps(
                {
                    "type": "client.state",
                    "id": "cs3",
                    "session": s.id,
                    "ts": 2.0,
                    "data": {"held": [], "pointer": {"x": 300, "y": 200}},
                }
            )
        )
        assert s.state["pointer"] == {"x": 300.0, "y": 200.0}
        await s.receive(
            json.dumps(
                {
                    "type": "input.text.append",
                    "id": "it1",
                    "session": s.id,
                    "ts": 2.1,
                    "data": {"text": "点这里", "pointer": None},
                }
            )
        )
        assert "pointer" not in s.state
        assert s.pointer_trail.latest_human_pointer(now=2.2) is None
        if s.job is not None:
            s.job.cancel()
            with pytest.raises((asyncio.CancelledError, Exception)):
                await s.job

        # _pointer_on_shared_display must fail closed on missing, non-positive, or infinite display bounds.
        s3 = Session(Config(provider="fake:demo", decider="local"), FakeWS())
        await s3.create({"mode": "drive", "modes": ["drive"], "displays": [{"id": 1}]})
        assert s3._pointer_on_shared_display({"x": 100, "y": 100}) is None
        s3.displays[1] = {"id": 1, "origin": [0, 0], "width_pt": 0, "height_pt": 900, "scale": 1}
        assert s3._pointer_on_shared_display({"x": 100, "y": 100}) is None
        s3.displays[1] = {"id": 1, "origin": [0, 0], "width_pt": float("inf"), "height_pt": 900, "scale": 1}
        assert s3._pointer_on_shared_display({"x": 100, "y": 100}) is None

    asyncio.run(run())


def test_prompts_contain_no_multidisplay_or_single_app_instructions():
    from freefall.live import qwen_direct, seed_agent
    from freefall.server.dispatch import RECOVERY_HINTS
    from freefall.stardive.context import DEFAULT_SYSTEM_PROMPT

    assert not hasattr(qwen_direct, "_READONLY_DISPLAY_HINT")
    for forbidden in ("READ ONLY", "只读参考图", "只读参考屏", "只读屏", "其他共享屏", "操作屏", "未共享区域"):
        assert forbidden not in seed_agent._INSTRUCTIONS
        assert forbidden not in DEFAULT_SYSTEM_PROMPT
    for forbidden in ("多屏", "仅一个应用", "单个应用", "Private mode"):
        assert forbidden not in seed_agent._INSTRUCTIONS
        assert forbidden not in DEFAULT_SYSTEM_PROMPT
    off_app_hint = RECOVERY_HINTS.get("off_target_app", "")
    assert "limited to one app" not in off_app_hint
    assert "shared app" not in off_app_hint


def test_qwen_duplex_preview_and_utterance_abort_discarded_off_display_frame():
    """Off-display frames rejected mid-vision-encode must never upload in QwenDuplex or QwenDirect."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from freefall.live.qwen_direct import QwenDirectLiveAgent
    from freefall.live.qwen_duplex import QwenDuplex
    from freefall.stardive.eou import EOUState

    large_jpg = _jpeg(2000, 1200)

    async def run():
        # 1. QwenDuplex.preview: frame rejected while _run_vision is awaiting must NOT commit.
        s = Session(Config(provider="fake:demo", decider="local"), FakeWS())
        await s.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "displays": [{"id": 1, "origin": [0, 0], "width_pt": 1440, "height_pt": 900, "scale": 2}],
            }
        )
        s._accept_frame(1.0, 1, large_jpg, 2000, 1200, received_at=1.0)
        frame = s.ring.newest()
        assert frame is not None

        vision_started = asyncio.Event()
        release_vision = asyncio.Event()
        committed = []

        async def slow_vision(fn, *args, **kwargs):
            vision_started.set()
            await release_vision.wait()
            return SimpleNamespace(jpeg=b"scaled", width=640, height=384)

        agent = SimpleNamespace(
            s=s,
            cruise_budget=256,
            _unconfirmed=False,
            _inspect_next_turn=False,
            _voice_question="",
            _checkpoint_paused=False,
            _takeover_paused=False,
            _pending_ask_options=(),
            _pending_confirm=None,
            _interrupt_seq=0,
            _cancel_event=asyncio.Event(),
            _closed=False,
            context=SimpleNamespace(previewing=False, begin_voice=lambda **_kw: None),
            _run_vision=slow_vision,
        )

        class FakeTransport:
            async def commit(self, *args, **kwargs):
                committed.append((args, kwargs))

        duplex = object.__new__(QwenDuplex)
        duplex.agent = agent
        duplex.wire_epoch = 1
        duplex.native_stream = False
        duplex.current = None
        duplex.finishing = None
        duplex.active = None
        duplex.owner = None
        duplex.transport = FakeTransport()

        c = SimpleNamespace(
            key=(1, 1),
            eou=SimpleNamespace(
                pcm_buf=bytearray(320),
                state=EOUState.SPEAKING,
                hold_mutating_action=lambda _delta: False,
            ),
            frame=None,
            preview=None,
            preview_t0=None,
            preview_session_t=None,
            preview_submit_t=None,
            preview_first_tok_t=None,
            preview_consumed=False,
        )
        duplex.current = c

        duplex.preview(c)
        assert c.preview is not None
        await vision_started.wait()

        # Simulate Session._discard_frame_seq marking the off-display frame discarded mid-encode.
        frame.meta["discarded"] = True
        release_vision.set()
        await c.preview
        assert committed == []
        assert c.frame is None
        assert agent.context.previewing is False

        # Already-discarded frame must not even start a preview.
        c.preview = None
        duplex.preview(c)
        assert c.preview is None

        # 2. QwenDirectLiveAgent.discard_roi_frame cancels active duplex preview on that frame.
        frame2 = SimpleNamespace(seq=2, meta={}, jpeg=large_jpg, width=2000, height=1200, t=2.0)
        pending_task = asyncio.create_task(asyncio.sleep(10))
        c.frame = frame2
        c.preview = pending_task
        q = object.__new__(QwenDirectLiveAgent)
        q.s = s
        q._pending_roi_deferred = {}
        q._pending_tile_meta = {}
        q._latest_frame = frame2
        q.native_vad = None
        q.duplex = duplex
        q.context = SimpleNamespace(previewing=True)
        q.discard_roi_frame(frame2)
        await asyncio.sleep(0)
        assert pending_task.cancelled()
        assert c.frame is None
        assert c.preview is None
        assert q.context.previewing is False

        # 3. _get_latest_frame skips frames marked discarded even if still cached in _latest_frame.
        q._latest_frame = frame
        q.heartbeat_s = 0.02
        q._frame_arrived = asyncio.Event()
        q._turn_block_reason = lambda _auth: None
        q._capture_authority = lambda: None
        s.ring.pop_seq(1)
        got = await q._get_latest_frame(timeout_s=0.02)
        assert got is None

        # 4. _run_utterance aborts before model upload when raw_frame is marked discarded during _run_vision.
        s2 = Session(Config(provider="fake:demo", decider="local"), FakeWS())
        await s2.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "displays": [{"id": 1, "origin": [0, 0], "width_pt": 1440, "height_pt": 900, "scale": 2}],
            }
        )
        s2._accept_frame(1.0, 3, large_jpg, 2000, 1200, received_at=1.0)
        raw_frame = s2.ring.newest()
        assert raw_frame is not None

        model_called = False
        vision_called = False

        class FakeAdapter:
            arch = "realtime_ws"

            async def stream_turn(self, **kwargs):
                nonlocal model_called
                model_called = True
                yield "done ok\n"

            async def close(self):
                pass

        q2 = QwenDirectLiveAgent(s2, adapter=FakeAdapter(), db_path=":memory:")

        async def discard_during_vision(fn, *args, **kwargs):
            nonlocal vision_called
            vision_called = True
            raw_frame.meta["discarded"] = True
            return SimpleNamespace(
                jpeg=b"scaled",
                width=640,
                height=384,
                src_width=2000,
                src_height=1200,
                tier="cruise",
                tiles=1,
                crop_box=None,
                crop_region=None,
            )

        q2._run_vision = discard_during_vision
        q2._reject_blocked = AsyncMock()
        await q2._run_utterance("点这里", text_input=True)
        assert vision_called
        assert not model_called
        q2._reject_blocked.assert_awaited()

    asyncio.run(run())


def test_round5_passthrough_meta_wait_duplex_retire_native_turn_live_agent_and_observe():
    """Cover Round-5 backend findings: zero-await passthrough meta wait, duplex retire on
    committed discard, discarded step_native_turn abort, LiveAgent strict meta_received,
    and Session._frame_ready / MCP observe discard handling."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from freefall.live.agent import LiveAgent
    from freefall.live.qwen_direct import QwenDirectLiveAgent
    from freefall.live.qwen_duplex import QwenDuplex
    from freefall.stardive.eou import EOUState

    # 640x384 is 32-aligned and within cruise budget -> hits zero-await passthrough_jpeg!
    small_jpg = _jpeg(640, 384)

    async def run():
        # 1. Zero-await passthrough_jpeg in QwenDuplex.preview waits for media.frame.meta
        # and aborts without calling transport.commit when display=2 is rejected.
        s = Session(Config(provider="fake:demo", decider="local"), FakeWS())
        await s.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "displays": [{"id": 1, "origin": [0, 0], "width_pt": 1440, "height_pt": 900, "scale": 2}],
            }
        )
        s._accept_frame(1.0, 1, small_jpg, 640, 384, received_at=1.0)
        f1 = s.ring.newest()
        assert f1 is not None and not f1.meta.get("meta_received")

        committed = []
        retired_sockets = []

        class FakeTransport:
            def mark_cancelled(self, epoch):
                pass

            async def cancel(self, epoch, reason):
                pass

            async def commit(self, *args, **kwargs):
                committed.append((args, kwargs))

        class FakeAdapter:
            arch = "realtime_ws"
            _ws = object()

            async def retire_socket(self, *, abort=False, preserve_goal=True):
                retired_sockets.append((abort, preserve_goal))

            async def stream_turn(self, **kwargs):
                yield "done ok\n"

            async def close(self):
                pass

        agent = SimpleNamespace(
            s=s,
            adapter=FakeAdapter(),
            _memory_revoked=False,
            cruise_budget=4096,
            _unconfirmed=False,
            _inspect_next_turn=False,
            _voice_question="",
            _checkpoint_paused=False,
            _takeover_paused=False,
            _pending_ask_options=(),
            _pending_confirm=None,
            _interrupt_seq=0,
            _cancel_event=asyncio.Event(),
            _closed=False,
            context=SimpleNamespace(previewing=False, begin_voice=lambda **_kw: None),
            _run_vision=AsyncMock(),
        )
        duplex = object.__new__(QwenDuplex)
        duplex.agent = agent
        duplex.epoch = 1
        duplex.wire_epoch = 1
        duplex.native_stream = False
        duplex.current = None
        duplex.finishing = None
        duplex.active = None
        duplex.owner = None
        duplex.cleanup = set()
        duplex.transport = FakeTransport()

        c = SimpleNamespace(
            key=(1, 1),
            eou=SimpleNamespace(
                pcm_buf=bytearray(320),
                state=EOUState.SPEAKING,
                hold_mutating_action=lambda _delta: False,
            ),
            frame=None,
            preview=None,
            preview_t0=None,
            preview_session_t=None,
            preview_submit_t=None,
            preview_first_tok_t=None,
            preview_consumed=False,
            sent=320,
            released=("a",),
        )
        duplex.current = c
        duplex.owner = c
        duplex.preview(c)
        assert c.preview is not None

        # Deliver companion media.frame.meta with off-display display=2 on the next tick.
        async def deliver_bad_meta():
            await asyncio.sleep(0.005)
            s._discard_frame_seq(1, None)

        await asyncio.gather(deliver_bad_meta(), c.preview)
        assert committed == []
        assert c.frame is None

        # 2. Committed duplex preview + discard_roi_frame MUST invoke duplex.retire("frame_discarded"),
        # await the preview, retire the hot socket, and reset speech.sent/released.
        done_preview = asyncio.create_task(asyncio.sleep(0))
        await done_preview
        f2 = SimpleNamespace(seq=2, meta={"discarded": True}, jpeg=small_jpg, width=640, height=384, t=2.0)
        c.frame = f2
        c.preview = done_preview
        c.preview_submit_t = 2.0
        c.sent = 640
        c.released = ("click",)
        duplex.owner = c
        duplex.current = c
        q = object.__new__(QwenDirectLiveAgent)
        q.s = s
        q._pending_roi_deferred = {}
        q._pending_tile_meta = {}
        q._latest_frame = f2
        q.native_vad = None
        q.duplex = duplex
        q.context = SimpleNamespace(previewing=True)
        q.discard_roi_frame(f2)
        if duplex.cleanup:
            await asyncio.gather(*list(duplex.cleanup))
        assert retired_sockets == [(True, True)]
        assert c.sent == 0
        assert c.released == ()
        assert c.preview is None
        assert c.frame is None

        # 3. Discarded step_native_turn.raw_frame MUST abort without iterating deltas and retire socket.
        s2 = Session(Config(provider="fake:demo", decider="local"), FakeWS())
        await s2.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "displays": [{"id": 1, "origin": [0, 0], "width_pt": 1440, "height_pt": 900, "scale": 2}],
            }
        )
        s2._accept_frame(1.0, 1, small_jpg, 640, 384, received_at=1.0)
        good_frame = s2.ring.newest()
        good_frame.meta["meta_received"] = True
        good_frame.meta["display"] = 1
        bad_native_frame = SimpleNamespace(
            seq=2, meta={"discarded": True, "display": 2}, jpeg=small_jpg, width=640, height=384, t=2.0
        )

        retire_calls = []
        deltas_iterated = False

        class NativeTestAdapter(FakeAdapter):
            async def retire_socket(self, *, abort=False, preserve_goal=True):
                retire_calls.append((abort, preserve_goal))

        q2 = QwenDirectLiveAgent(s2, adapter=NativeTestAdapter(), db_path=":memory:")
        q2._reject_blocked = AsyncMock()
        cancel_ev = asyncio.Event()
        stopped_tx = []

        class FakeNativeTurn:
            raw_frame = bad_native_frame
            scaled_frame = None
            cancel_event = cancel_ev
            transcript = ""
            transcript_partial = ""
            voiced_ms = 0

            def stop_tx(self):
                stopped_tx.append(True)

            async def iter_deltas(self, **kwargs):
                nonlocal deltas_iterated
                deltas_iterated = True
                yield "click 500 500\n"

        await q2._run_utterance(None, "点这里", text_input=False, native_vad_turn=FakeNativeTurn())
        assert not deltas_iterated
        assert cancel_ev.is_set()
        assert stopped_tx == [True]
        assert retire_calls == [(True, True)]
        q2._reject_blocked.assert_awaited()

        # 4. Zero-await passthrough_jpeg in _run_utterance waits for meta and aborts on off-display reject.
        s3 = Session(Config(provider="fake:demo", decider="local"), FakeWS())
        await s3.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "displays": [{"id": 1, "origin": [0, 0], "width_pt": 1440, "height_pt": 900, "scale": 2}],
            }
        )
        s3._accept_frame(1.0, 1, small_jpg, 640, 384, received_at=1.0)
        streamed = False

        class GuardAdapter(FakeAdapter):
            async def stream_turn(self, **kwargs):
                nonlocal streamed
                streamed = True
                yield "done ok\n"

        q3 = QwenDirectLiveAgent(s3, adapter=GuardAdapter(), db_path=":memory:")
        q3._reject_blocked = AsyncMock()

        async def reject_s3_meta():
            await asyncio.sleep(0.005)
            s3._discard_frame_seq(1, None)

        await asyncio.gather(q3._run_utterance("点这里", text_input=True), reject_s3_meta())
        assert not streamed
        q3._reject_blocked.assert_awaited()

        # 5. LiveAgent._frames fails closed when meta_received times out (never sends unverified frame).
        s4 = Session(Config(provider="fake:demo", decider="local"), FakeWS())
        await s4.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "displays": [{"id": 1, "origin": [0, 0], "width_pt": 1440, "height_pt": 900, "scale": 2}],
            }
        )
        sent_frames = []

        class FakeBackend:
            idle_s = 0.0
            prefers_crops = False

            async def send_frame(self, frame, note):
                sent_frames.append(frame.seq)
                return True

        live = LiveAgent(s4, FakeBackend(), None, None)
        live.frame_gap = lambda: 0.0
        task = asyncio.create_task(live._frames())
        s4._accept_frame(1.0, 1, small_jpg, 640, 384, received_at=1.0)
        await asyncio.sleep(0.16)
        assert sent_frames == []
        # Once media.frame.meta marks display=1 verified, LiveAgent sends it.
        f4 = s4.ring.newest()
        f4.meta["meta_received"] = True
        f4.meta["display"] = 1
        s4.ring.notify()
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert sent_frames == [1]

        # 6. Session._frame_ready rejects discarded/off-display frames; MCP observe fails cleanly if sole frame discarded.
        assert not s4._frame_ready(bad_native_frame, None)
        s5 = Session(Config(provider="fake:demo", decider="local"), FakeWS())
        await s5.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "displays": [{"id": 1, "origin": [0, 0], "width_pt": 1440, "height_pt": 900, "scale": 2}],
            }
        )
        s5._accept_frame(1.0, 1, small_jpg, 640, 384, received_at=1.0)

        async def discard_s5():
            await asyncio.sleep(0.005)
            s5._discard_frame_seq(1, None)

        obs_task = asyncio.create_task(s5._dispatch_call("observe"))
        await discard_s5()
        with pytest.raises(ValueError, match="no screen frame"):
            await obs_task

    asyncio.run(run())


def test_round6_brain_empty_ring_duplex_owner_retire_native_active_observe_decide_and_seed():
    """Cover Round-6 backend findings (P0 Brain._turn empty-ring wait, P1 duplex owner &
    back-to-back retire, P1 native_vad.active + iter_deltas self.cancel_event + mid-stream abort,
    P1 MCP observe/decide overlapping unverified frame, P2 SeedRealtimeAgent._frames & _await_pending_meta)."""
    import time
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from freefall.brain.loop import Brain, BrainConfig
    from freefall.capture.ring import FrameRing
    from freefall.clock import SessionClock
    from freefall.live.qwen_direct import QwenDirectLiveAgent
    from freefall.live.qwen_duplex import QwenDuplex
    from freefall.live.qwen_native_vad import NativeVoiceTurn
    from freefall.live.seed_agent import SeedRealtimeAgent
    from freefall.safety import KillSwitch, SafetyGate

    small_jpg = _jpeg(640, 384)

    async def run():
        # 1. P0: Brain._turn() with empty ring MUST yield to event loop (no 100% CPU hang)
        # and terminate cleanly on stop or wake when a valid frame arrives.
        ring = FrameRing()
        ks = KillSwitch()
        b = Brain(
            provider=SimpleNamespace(complete=AsyncMock()),
            decider=None,
            ring=ring,
            executor=AsyncMock(),
            gate=SafetyGate(),
            clock=SessionClock(),
            killswitch=ks,
            config=BrainConfig(frames_held_max_s=0.15),
        )
        b.frames_held = lambda: None
        b.frame_ready = lambda _f: True

        async def stop_soon():
            await asyncio.sleep(0.02)
            ks.trigger("user stopped")

        (cmds1, stopped1), _ = await asyncio.wait_for(
            asyncio.gather(b._turn(1), stop_soon()),
            timeout=1.0,
        )
        assert cmds1 == 0 and stopped1 and ks.stopped

        # Empty ring timeout without frames MUST trigger killswitch cleanly within frames_held_max_s.
        ks2 = KillSwitch()
        b2 = Brain(
            provider=SimpleNamespace(complete=AsyncMock()),
            decider=None,
            ring=FrameRing(),
            executor=AsyncMock(),
            gate=SafetyGate(),
            clock=SessionClock(),
            killswitch=ks2,
            config=BrainConfig(frames_held_max_s=0.05),
        )
        b2.frames_held = lambda: None
        b2.frame_ready = lambda _f: True
        cmds, stopped_early = await asyncio.wait_for(b2._turn(1), timeout=1.0)
        assert cmds == 0 and stopped_early and ks2.stopped

        # 2. P1: discard_roi_frame catches duplex.owner after finish() cleared current/finishing,
        # and back-to-back duplex.retire() calls STILL retire the hot WebSocket.
        s = Session(Config(provider="fake:demo", decider="local"), FakeWS())
        retired = []

        class FakeTransport:
            def mark_cancelled(self, epoch):
                pass

            async def cancel(self, epoch, reason):
                await asyncio.sleep(0.005)

        class FakeAdapter:
            arch = "realtime_ws"
            _ws = object()

            async def retire_socket(self, *, abort=False, preserve_goal=True):
                retired.append((abort, preserve_goal))

        duplex = object.__new__(QwenDuplex)
        duplex.agent = SimpleNamespace(
            s=s,
            adapter=FakeAdapter(),
            _memory_revoked=False,
            context=SimpleNamespace(previewing=True),
        )
        duplex.epoch = 1
        duplex.wire_epoch = 1
        duplex.current = None
        duplex.finishing = None
        duplex.active = None
        duplex.owner = None
        duplex.cleanup = set()
        duplex.transport = FakeTransport()

        done_preview = asyncio.create_task(asyncio.sleep(0))
        await done_preview
        f_bad = SimpleNamespace(seq=9, meta={"discarded": True}, jpeg=small_jpg, width=640, height=384, t=9.0)
        owner_speech = SimpleNamespace(
            frame=f_bad,
            preview=done_preview,
            preview_submit_t=9.0,
            preview_t0=9.0,
            preview_session_t=9.0,
            preview_first_tok_t=None,
            preview_consumed=False,
            sent=640,
            released=("click",),
        )
        # Only reachable via duplex.owner (current/finishing/active are all None)!
        duplex.owner = owner_speech
        q = object.__new__(QwenDirectLiveAgent)
        q.s = s
        q._pending_roi_deferred = {}
        q._pending_tile_meta = {}
        q._latest_frame = f_bad
        q.native_vad = None
        q.duplex = duplex
        q.context = duplex.agent.context
        q.discard_roi_frame(f_bad)
        # Immediately fire a second retire() back-to-back while cancel_1 is still awaiting transport.cancel!
        duplex.retire("speaker_rejected")
        await asyncio.gather(*list(duplex.cleanup))
        assert retired == [(True, True)]
        assert owner_speech.preview is None and owner_speech.sent == 0

        # 3. P1: discard_roi_frame cancels native_vad.active AND NativeVoiceTurn.iter_deltas stops on self.cancel_event.
        turn = NativeVoiceTurn(key=(1, 1), authority=SimpleNamespace(), permit=None, onset_ts=0.0, barge_in=False)
        turn.raw_frame = f_bad
        turn.delta_queue.put_nowait("click 500 500\n")
        q.native_vad = SimpleNamespace(current=None, active=turn)
        q.duplex = None
        q.discard_roi_frame(f_bad)
        assert turn.cancel_event.is_set()
        yielded = []
        async for chunk in turn.iter_deltas():
            yielded.append(chunk)
        assert yielded == []

        # Mid-stream discard while iter_deltas is waiting on delta_queue exits immediately without yielding.
        turn2 = NativeVoiceTurn(key=(1, 2), authority=SimpleNamespace(), permit=None, onset_ts=0.0, barge_in=False)

        async def cancel_turn2():
            await asyncio.sleep(0.01)
            turn2.cancel_event.set()

        yielded2 = []

        async def consume_turn2():
            async for chunk in turn2.iter_deltas():
                yielded2.append(chunk)

        await asyncio.wait_for(asyncio.gather(consume_turn2(), cancel_turn2()), timeout=1.0)
        assert yielded2 == []

        # 4. P1: MCP observe keeps verified f2 when newer unverified f3 arrives during wait_for_frame_meta.
        s4 = Session(Config(provider="fake:demo", decider="local"), FakeWS())
        await s4.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "displays": [{"id": 1, "origin": [0, 0], "width_pt": 1440, "height_pt": 900, "scale": 2}],
            }
        )
        s4._accept_frame(1.0, 2, small_jpg, 640, 384, received_at=1.0)
        f2 = s4.ring.newest()

        async def verify_f2_and_push_unverified_f3():
            await asyncio.sleep(0.005)
            f2.meta["meta_received"] = True
            f2.meta["display"] = 1
            s4._accept_frame(2.0, 3, small_jpg, 640, 384, received_at=2.0)
            s4.ring.notify()

        obs_task = asyncio.create_task(s4._dispatch_call("observe"))
        await verify_f2_and_push_unverified_f3()
        obs_out = await obs_task
        assert obs_out["seq"] == 2

        # MCP decide raises ValueError("no screen frame") if sole frame is discarded mid-wait.
        s5 = Session(Config(provider="fake:demo", decider="local"), FakeWS())
        await s5.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "displays": [{"id": 1, "origin": [0, 0], "width_pt": 1440, "height_pt": 900, "scale": 2}],
            }
        )
        s5._accept_frame(1.0, 1, small_jpg, 640, 384, received_at=1.0)
        dec_task = asyncio.create_task(s5._dispatch_call("decide", questions=[{"id": "q1", "question": "ok?"}]))
        await asyncio.sleep(0.005)
        s5._discard_frame_seq(1, None)
        with pytest.raises(ValueError, match="no screen frame"):
            await dec_task

        # 5. P2: SeedRealtimeAgent._await_pending_meta wakes immediately on discard (<40ms, not 100ms).
        s6 = Session(Config(provider="fake:demo", decider="local"), FakeWS())
        await s6.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "displays": [{"id": 1, "origin": [0, 0], "width_pt": 1440, "height_pt": 900, "scale": 2}],
            }
        )
        s6._accept_frame(1.0, 1, small_jpg, 640, 384, received_at=1.0)
        seed = object.__new__(SeedRealtimeAgent)
        seed.s = s6
        t0 = time.monotonic()

        async def discard_s6():
            await asyncio.sleep(0.005)
            s6._discard_frame_seq(1, None)

        await asyncio.gather(seed._await_pending_meta(), discard_s6())
        assert (time.monotonic() - t0) < 0.06

        # 6. Round-7 P1: NativeVoiceTurn.iter_deltas MUST still propagate self.error when
        # cancel_event fires due to a TX error (not frame discard), while frame_discarded=True
        # returns cleanly without raising.
        turn_err = NativeVoiceTurn(key=(1, 3), authority=SimpleNamespace(), permit=None, onset_ts=0.0, barge_in=False)
        turn_err.error = ConnectionError("tx broken")
        turn_err.cancel_event.set()
        with pytest.raises(ConnectionError, match="tx broken"):
            async for _ in turn_err.iter_deltas():
                pass

        turn_disc = NativeVoiceTurn(key=(1, 4), authority=SimpleNamespace(), permit=None, onset_ts=0.0, barge_in=False)
        turn_disc.error = ConnectionError("should not surface on frame discard")
        turn_disc.frame_discarded = True
        turn_disc.cancel_event.set()
        disc_chunks = [c async for c in turn_disc.iter_deltas()]
        assert disc_chunks == []

        # 7. Round-7 P2: LiveAgent.tool_check() uses Session._verified_frame() and never uploads
        # an off-display frame discarded during wait_for_frame_meta.
        from freefall.live.agent import LiveAgent

        s7 = Session(Config(provider="fake:demo", decider="local"), FakeWS())
        await s7.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "displays": [{"id": 1, "origin": [0, 0], "width_pt": 1440, "height_pt": 900, "scale": 2}],
            }
        )
        s7._accept_frame(1.0, 1, small_jpg, 640, 384, received_at=1.0)
        decider_called = False

        class GuardDecider:
            async def decide(self, questions, images=None):
                nonlocal decider_called
                decider_called = True
                return []

        live7 = LiveAgent(s7, SimpleNamespace(idle_s=0.0, prefers_crops=False), None, GuardDecider())
        check_task = asyncio.create_task(live7.tool_check("done?"))
        await asyncio.sleep(0.005)
        s7._discard_frame_seq(1, None)
        check_res = await check_task
        assert check_res == {"ok": False, "error": "no screen frame"}
        assert not decider_called

        # 8. Post-merge P1-1 + P2-1: QwenNativeVadDuplex.run() blocked on await c.response_ready.wait()
        # with an authorizing permit MUST retire the hot socket and call _reject_blocked("frame_held")
        # when raw_frame is discarded before response_ready fires; an unauthorized/cancelled discarded
        # turn MUST still retire the hot socket WITHOUT calling _reject_blocked("frame_held").
        from freefall.live.qwen_native_vad import QwenNativeVadDuplex

        retired_p1 = []
        rejected_p1 = []

        class P1Adapter:
            arch = "realtime_ws"
            _ws = object()

            async def retire_socket(self, *, abort=False, preserve_goal=True):
                retired_p1.append((abort, preserve_goal))

        async def _rej_p1(reason, **_kw):
            rejected_p1.append(reason)

        allow_permit = SimpleNamespace(can_dispatch_action=lambda *_a: True)
        done_session = asyncio.create_task(asyncio.sleep(0))
        await done_session
        turn_p1 = NativeVoiceTurn(
            key=(1, 9), authority=SimpleNamespace(), permit=allow_permit, onset_ts=0.0, barge_in=False
        )
        turn_p1.session_task = done_session
        f_p1 = SimpleNamespace(seq=9, meta={})
        turn_p1.raw_frame = f_p1
        turn_p1.uploaded_frames.append(f_p1)

        nv_agent = SimpleNamespace(
            s=SimpleNamespace(stopping=False),
            adapter=P1Adapter(),
            _memory_revoked=False,
            _closed=False,
            _cancel_event=asyncio.Event(),
            _pending_confirm=None,
            _authority_block_reason=lambda _auth: None,
            _reject_blocked=_rej_p1,
            _run_utterance=AsyncMock(),
            context=SimpleNamespace(steering=False),
        )
        nv = object.__new__(QwenNativeVadDuplex)
        nv.agent = nv_agent
        nv.active = None
        nv.current = None
        nv.cleanup = set()
        nv._uploaded_ws_frames = []
        nv.arm_idle_disconnect = lambda: None

        run_task = asyncio.create_task(nv.run(turn_p1))
        await asyncio.sleep(0.01)
        assert not run_task.done()  # genuinely parked at await c.response_ready.wait()
        f_p1.meta["discarded"] = True
        turn_p1.frame_discarded = True
        turn_p1.cancel_event.set()
        turn_p1.response_ready.set()
        await run_task
        assert retired_p1 == [(True, True)]
        assert rejected_p1 == ["frame_held"]
        nv_agent._run_utterance.assert_not_awaited()

        # Unauthorized discarded turn retires hot socket silently (no _reject_blocked).
        retired_p1.clear()
        rejected_p1.clear()
        turn_unauth = NativeVoiceTurn(
            key=(1, 11), authority=SimpleNamespace(), permit=None, onset_ts=0.0, barge_in=False
        )
        turn_unauth.session_task = done_session
        turn_unauth.uploaded_frames.append(SimpleNamespace(seq=11, meta={"discarded": True}))
        turn_unauth.raw_frame = SimpleNamespace(seq=12, meta={})  # second frame overwrote raw_frame
        await nv.run(turn_unauth)
        assert retired_p1 == [(True, True)]
        assert rejected_p1 == []

        # Non-active uploaded frame retired via retire_if_uploaded when discard_roi_frame arrives late.
        retired_p1.clear()
        late_f = SimpleNamespace(seq=13, meta={"discarded": True})
        nv._record_uploaded_frame(nv_agent.adapter._ws, late_f)
        nv.retire_if_uploaded(late_f)
        if nv.cleanup:
            await asyncio.gather(*list(nv.cleanup))
        assert retired_p1 == [(True, True)]

        # 9. Post-merge P1-2: _run_utterance with explicit history reference + step_native_turn
        # MUST NOT call stream_turn when raw_frame is discarded during discard_native_output.
        s8 = Session(Config(provider="fake:demo", decider="local"), FakeWS())
        await s8.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "displays": [{"id": 1, "origin": [0, 0], "width_pt": 1440, "height_pt": 900, "scale": 2}],
            }
        )
        s8._client_memory_enabled = True
        s8.live_context = lambda: "Earlier task context"
        s8._accept_frame(1.0, 1, small_jpg, 640, 384, received_at=1.0)
        f8 = s8.ring.newest()
        assert f8 is not None
        f8.meta["meta_received"] = True
        f8.meta["display"] = 1

        retired_p2 = []
        stream_turn_called = False
        ws_sentinel = object()

        class P2Adapter:
            arch = "realtime_ws"
            _ws = ws_sentinel
            last_telemetry = SimpleNamespace(error=None, cancelled=False)

            async def discard_native_output(self, _ids):
                f8.meta["discarded"] = True

            async def retire_socket(self, *, abort=False, preserve_goal=True):
                retired_p2.append((abort, preserve_goal))

            async def stream_turn(self, **_kwargs):
                nonlocal stream_turn_called
                stream_turn_called = True
                yield "done ok\n"

            async def close(self):
                pass

        q8 = QwenDirectLiveAgent(s8, adapter=P2Adapter(), db_path=":memory:")
        q8.context.voice_floor = 0
        q8._reject_blocked = AsyncMock()
        t8 = NativeVoiceTurn(key=(1, 10), authority=SimpleNamespace(), permit=None, onset_ts=0.0, barge_in=False)
        t8.raw_frame = f8
        t8.scaled_frame = SimpleNamespace(
            jpeg=small_jpg,
            width=640,
            height=384,
            src_width=640,
            src_height=384,
            tier="cruise",
            tiles=1,
            crop_box=None,
            crop_region=None,
            frame_ts=1.0,
        )
        t8.transcript = "继续上次那个"
        t8.transcript_partial = ""
        t8.voiced_ms = 500
        t8.output_ids = ["out_1"]
        t8.delta_queue.put_nowait(None)

        await q8._run_utterance(b"\x01\x00" * 1600, "", text_input=False, native_vad_turn=t8)
        assert not stream_turn_called
        assert retired_p2 == [(True, True)]
        q8._reject_blocked.assert_awaited()
        assert q8._reject_blocked.await_args.args[0] == "frame_held"

        # 10. Post-merge P1-3: LiveStep.valid() MUST reject a discarded source frame even when
        # ring.newest() now holds a valid frame with identical surface geometry.
        from freefall.server.dispatch import LiveStep

        s9 = Session(Config(provider="fake:demo", decider="local"), FakeWS())
        await s9.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "displays": [{"id": 1, "origin": [0, 0], "width_pt": 1440, "height_pt": 900, "scale": 2}],
                "capabilities": ["seed.direct"],
            }
        )
        s9._accept_frame(1.0, 1, small_jpg, 640, 384, received_at=1.0)
        f9_bad = s9.ring.newest()
        assert f9_bad is not None
        f9_bad.meta["discarded"] = True
        s9._accept_frame(1.5, 2, small_jpg, 640, 384, received_at=1.5)
        f9_good = s9.ring.newest()
        assert f9_good is not None
        f9_good.meta["meta_received"] = True
        f9_good.meta["display"] = 1
        step = LiveStep(f9_bad, s9.mode)
        assert not step.valid(s9)

        # 11. Post-merge P1-3: mid-consume() discard during wait_for_speech() MUST abort before
        # executing `done` and MUST retire the hot realtime socket.
        s10 = Session(Config(provider="fake:demo", decider="local"), FakeWS())
        await s10.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "displays": [{"id": 1, "origin": [0, 0], "width_pt": 1440, "height_pt": 900, "scale": 2}],
            }
        )
        s10._accept_frame(1.0, 1, small_jpg, 640, 384, received_at=1.0)
        f10 = s10.ring.newest()
        assert f10 is not None
        f10.meta["meta_received"] = True
        f10.meta["display"] = 1
        retired_p3 = []
        replies_p3 = []
        stream_started_p3 = False

        class P3Adapter:
            arch = "realtime_ws"
            _ws = object()
            last_telemetry = SimpleNamespace(error=None, cancelled=False)

            async def retire_socket(self, *, abort=False, preserve_goal=True):
                retired_p3.append((abort, preserve_goal))

            async def stream_turn(self, **_kwargs):
                nonlocal stream_started_p3
                stream_started_p3 = True
                yield 'click 500 500\ndone "should not reply"\n'

            async def close(self):
                pass

        q10 = QwenDirectLiveAgent(s10, adapter=P3Adapter(), db_path=":memory:")
        q10._latest_frame = f10
        q10._reject_blocked = AsyncMock()

        async def _emit_p3(msg, **_kw):
            replies_p3.append(msg)

        q10._emit_reply = _emit_p3

        async def _discard_during_speech():
            if stream_started_p3:
                f10.meta["discarded"] = True

        q10.wait_for_speech = _discard_during_speech
        await q10._run_utterance(None, "点这里", text_input=True)
        assert stream_started_p3
        assert retired_p3 == [(True, True)]
        assert replies_p3 == []
        q10._reject_blocked.assert_awaited()
        assert q10._reject_blocked.await_args.args[0] == "frame_held"

        # 12. Post-merge Round-3 P1-2: discard_roi_frame MUST still retire the hot socket
        # even when native_vad.active matches the turn (e.g. index>=1) AND for tracked text uploads.
        ws_live = object()
        retired_r3 = []

        class R3Adapter:
            arch = "realtime_ws"
            _ws = ws_live

            async def retire_socket(self, *, abort=False, preserve_goal=True):
                self._ws = None
                retired_r3.append((abort, preserve_goal))

        r3_adapter = R3Adapter()
        q11 = object.__new__(QwenDirectLiveAgent)
        q11.s = s10
        q11.adapter = r3_adapter
        q11._memory_revoked = False
        q11._pending_roi_deferred = {}
        q11._pending_tile_meta = {}
        q11._latest_frame = None
        q11._uploaded_ws_frames = []
        q11._bg_tasks = set()
        q11.context = SimpleNamespace(previewing=False)
        q11.duplex = SimpleNamespace(keep_live_connection=True, current=None, finishing=None, active=None, owner=None)
        nv11 = object.__new__(QwenNativeVadDuplex)
        nv11.agent = q11
        nv11.cleanup = set()
        nv11._uploaded_ws_frames = []
        f11 = SimpleNamespace(seq=21, meta={"discarded": True})
        t11 = NativeVoiceTurn(
            key=(1, 21), authority=SimpleNamespace(), permit=allow_permit, onset_ts=0.0, barge_in=False
        )
        t11.uploaded_frames.append(f11)
        nv11.current = None
        nv11.active = t11
        nv11._record_uploaded_frame(ws_live, f11)
        q11.native_vad = nv11
        q11._record_uploaded_frame(ws_live, f11)

        q11.discard_roi_frame(f11)
        assert t11.frame_discarded is True
        assert q11.duplex.keep_live_connection is False
        pending_r3 = list(nv11.cleanup) + list(q11._bg_tasks)
        if pending_r3:
            await asyncio.gather(*pending_r3)
        assert retired_r3 == [(True, True)]

        # 13. Post-merge Round-3 P1-1: Steering barge-in CancelledError with keep_live_connection=True
        # MUST NOT preserve the poisoned hot socket when a turn-uploaded frame is discarded.
        s12 = Session(Config(provider="fake:demo", decider="local"), FakeWS())
        await s12.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "displays": [{"id": 1, "origin": [0, 0], "width_pt": 1440, "height_pt": 900, "scale": 2}],
            }
        )
        s12._accept_frame(1.0, 1, small_jpg, 640, 384, received_at=1.0)
        f12 = s12.ring.newest()
        assert f12 is not None
        f12.meta["meta_received"] = True
        f12.meta["display"] = 1
        retired_r1 = []
        stream_entered = asyncio.Event()

        class R1Adapter:
            arch = "realtime_ws"
            _ws = object()
            last_telemetry = SimpleNamespace(error=None, cancelled=False)

            async def retire_socket(self, *, abort=False, preserve_goal=True):
                retired_r1.append((abort, preserve_goal))

            async def stream_turn(self, **_kwargs):
                stream_entered.set()
                await asyncio.sleep(5)
                yield "done ok\n"

            async def close(self):
                pass

        q12 = QwenDirectLiveAgent(s12, adapter=R1Adapter(), db_path=":memory:")
        q12._latest_frame = f12
        draining_task = asyncio.create_task(asyncio.sleep(5))
        duplex_retire_calls = []
        fake_duplex = SimpleNamespace(
            keep_live_connection=True,
            draining=draining_task,
            active=None,
            current=None,
            finishing=None,
            owner=None,
            prepare_preview=AsyncMock(),
            retire=lambda reason, *, preserve_goal=True: duplex_retire_calls.append((reason, preserve_goal)),
            stream=lambda kwargs, _auth: q12.adapter.stream_turn(**kwargs),
        )
        q12.duplex = fake_duplex

        turn_task = asyncio.create_task(q12._run_utterance(None, "点这里", text_input=True))
        await stream_entered.wait()
        f12.meta["discarded"] = True
        q12._interrupt_reason = "voice_barge_in"
        q12._cancel_event.set()
        turn_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn_task
        assert fake_duplex.keep_live_connection is False
        assert draining_task.cancelled()
        assert duplex_retire_calls == [("frame_discarded", True)]
        assert retired_r1 == [(True, True)]

        # 14. Post-merge Round-4 P1-1: Cold-socket Turn 1 (_ws is None before stream_turn)
        # opens ws1 during stream_turn and finishes; late discard_roi_frame MUST still retire ws1.
        from freefall.stardive.adapters.base import TurnTelemetry

        s14 = Session(Config(provider="fake:demo", decider="local"), FakeWS())
        await s14.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "displays": [{"id": 1, "origin": [0, 0], "width_pt": 1440, "height_pt": 900, "scale": 2}],
            }
        )
        s14._accept_frame(1.0, 1, small_jpg, 640, 384, received_at=1.0)
        f14 = s14.ring.newest()
        assert f14 is not None
        f14.meta["meta_received"] = True
        f14.meta["display"] = 1
        ws_cold = object()
        retired_cold = []

        class ColdSocketAdapter:
            arch = "realtime_ws"
            _ws = None
            last_telemetry = TurnTelemetry(model="qwen", arch="realtime_ws", audio_mode="native")

            async def retire_socket(self, *, abort=False, preserve_goal=True):
                if self._ws is not None:
                    retired_cold.append((self._ws, abort, preserve_goal))
                    self._ws = None

            async def stream_turn(self, **_kwargs):
                self._ws = ws_cold
                yield 'done "完成"\n'

            async def close(self, *, abort=False):
                self._ws = None

        q14 = QwenDirectLiveAgent(s14, adapter=ColdSocketAdapter(), db_path=":memory:")
        q14._latest_frame = f14
        await q14._run_utterance(None, "点这里", text_input=True)
        assert q14.adapter._ws is ws_cold
        f14.meta["discarded"] = True
        q14.discard_roi_frame(f14)
        if q14._bg_tasks:
            await asyncio.gather(*list(q14._bg_tasks))
        assert retired_cold == [(ws_cold, True, True)]
        assert q14.adapter._ws is None

        # 15. Post-merge Round-4 P1-2: In-flight discard_roi_frame aborting active WS causes
        # ConnectionClosedError inside stream_turn -> MUST be handled cleanly as frame_held
        # (no hosted transient retry, no ConnectionClosedError error reply or bogus checkpoint).
        from websockets.exceptions import ConnectionClosedError
        from freefall.stardive.adapters.qwen_realtime import QwenRealtimeAdapter

        s15 = Session(Config(provider="fake:demo", decider="local"), FakeWS())
        await s15.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "displays": [{"id": 1, "origin": [0, 0], "width_pt": 1440, "height_pt": 900, "scale": 2}],
            }
        )
        s15._accept_frame(1.0, 1, small_jpg, 640, 384, received_at=1.0)
        f15 = s15.ring.newest()
        assert f15 is not None
        f15.meta["meta_received"] = True
        f15.meta["display"] = 1
        ws_abort = object()
        recv_aborted = asyncio.Event()
        stream_calls_15 = 0
        replies_15 = []

        class AbortOnDiscardAdapter(QwenRealtimeAdapter):
            arch = "realtime_ws"
            last_telemetry = TurnTelemetry(model="qwen", arch="realtime_ws", audio_mode="native")

            async def retire_socket(self, *, abort=False, preserve_goal=True):
                self._ws = None
                recv_aborted.set()

            async def stream_turn(self, **_kwargs):
                nonlocal stream_calls_15
                stream_calls_15 += 1
                self._ws = ws_abort
                # Simulate late off-scope meta discarding the frame while awaiting ws.recv()
                f15.meta["discarded"] = True
                q15.discard_roi_frame(f15)
                await recv_aborted.wait()
                raise ConnectionClosedError(None, None)
                yield ""  # pragma: no cover

            async def close(self, *, abort=False):
                self._ws = None

        def _make_realtime_adapter(cls, ws=None):
            inst = cls(api_key="test-key", model="qwen3-omni-flash-realtime")
            inst._ws = ws
            return inst

        abort_adapter = _make_realtime_adapter(AbortOnDiscardAdapter, ws=None)
        q15 = QwenDirectLiveAgent(s15, adapter=abort_adapter, db_path=":memory:")
        q15.duplex = None
        q15.native_vad = None
        q15._hosted = True
        q15._latest_frame = f15
        q15._streaming_ink_active = True
        q15._reject_blocked = AsyncMock()

        async def _emit_15(msg, **_kw):
            replies_15.append(msg)

        q15._emit_reply = _emit_15

        await q15._run_utterance(None, "点这里", text_input=True)
        assert stream_calls_15 == 1
        assert q15.stats["transient_retries"] == 0
        assert replies_15 == []
        assert q15._streaming_ink_active is False
        assert q15._checkpoint_paused is False
        q15._reject_blocked.assert_awaited_once()
        assert q15._reject_blocked.await_args.args[0] == "frame_held"

        # 16. Post-merge Round-4 P1-3 & P2-1:
        # (a) _run_native_vad_session finally MUST NOT kill a newer turn's ws2 when session_ws != adapter._ws.
        # (b) After adapter.close(abort=True) sets _ws=None and _recovery_allowed=False,
        #     run(c) finally MUST NOT call retire_socket(preserve_goal=True) and flip _recovery_allowed=True.
        from freefall.stardive.adapters.qwen_realtime import QwenRealtimeAdapter

        ws1_nv = object()
        ws2_nv = object()
        retired_nv_swap = []

        class SwapNvAdapter(QwenRealtimeAdapter):
            arch = "realtime_ws"
            active_vad_type = "semantic_vad_ec"
            timeout_s = 15.0

            async def open_native_vad(self, *_a, **_kw):
                self._ws = ws1_nv

            async def prepare_native_vad_turn(self, *_a, **_kw):
                return SimpleNamespace()

            async def read_native_vad_turn(self, **_kw):
                # Another turn replaces the socket with ws2 before this session unwinds.
                self._ws = ws2_nv
                return SimpleNamespace(raw_text="", error="cancelled", cancelled=True)

            async def retire_socket(self, *, abort=False, preserve_goal=True):
                retired_nv_swap.append((self._ws, abort, preserve_goal))
                self._ws = None

        swap_adapter = object.__new__(SwapNvAdapter)
        swap_adapter._ws = ws1_nv
        nv16_agent = SimpleNamespace(
            s=s14,
            adapter=swap_adapter,
            _memory_revoked=False,
            _closed=False,
            _takeover_paused=False,
            _checkpoint_paused=False,
            _pending_confirm=None,
            _pending_ask_options=(),
            _voice_question="",
            _hosted=False,
            _effective_base_prompt=lambda: "sys",
            _has_resumable_goal=lambda: False,
            _cursor_from_pointer=lambda: None,
            _should_retire_paused=lambda: None,
            _record_uploaded_frame=lambda _ws, _f: None,
            _emit_reply=AsyncMock(),
            _queue=asyncio.Queue(),
            stats={"live_audio_chunks_sent": 0, "last_error": None},
            context=SimpleNamespace(system_prompt="sys", begin_voice=lambda **_kw: None),
        )
        nv16 = object.__new__(QwenNativeVadDuplex)
        nv16.agent = nv16_agent
        nv16.vad_type = "semantic_vad_ec"
        nv16.enable_transcription = True
        nv16.unstarted_silence_ms = 3500
        nv16.frame_sync_interval_s = 1.0
        nv16.connected = False
        nv16._closed = False
        nv16.current = None
        nv16.active = None
        nv16.cleanup = set()
        nv16._uploaded_ws_frames = []
        nv16.audio_eval = None
        nv16._close_local_gate_for = lambda _c: None
        nv16.arm_idle_disconnect = lambda: None
        nv16.has_pending_speech = lambda: False
        nv16._evaluate = lambda *_a, **_kw: None
        nv16.report_dial_failure = lambda *_a, **_kw: None
        nv16.clock = time.monotonic

        c16 = NativeVoiceTurn(
            key=(1, 16), authority=SimpleNamespace(), permit=allow_permit, onset_ts=0.0, barge_in=False
        )
        c16.uploaded_frames.append(SimpleNamespace(seq=16, meta={"discarded": True}))
        c16.stop_tx()
        await nv16._run_native_vad_session(c16, prev_turn_task=None, prev_session_task=None)
        assert nv16_agent.adapter._ws is ws2_nv
        assert retired_nv_swap == []

        # (b) Real QwenRealtimeAdapter._recovery_allowed stays False after _reject_blocked -> close(abort=True)
        real_adapter = object.__new__(QwenRealtimeAdapter)
        real_adapter.arch = "realtime_ws"
        real_adapter._ws = None
        real_adapter._handshake_ws = None
        real_adapter._recovery_allowed = False
        real_adapter._closing_ws = set()
        real_adapter._prestreamed = bytearray()
        real_adapter._acked_system_prompt = None
        real_adapter._acked_turn_detection = None
        real_adapter._session_lock = asyncio.Lock()

        nv16b_agent = SimpleNamespace(
            s=s14,
            adapter=real_adapter,
            _memory_revoked=False,
            _closed=False,
            _cancel_event=asyncio.Event(),
            _pending_confirm=None,
            _authority_block_reason=lambda _auth: None,
            _reject_blocked=AsyncMock(),
            _run_utterance=AsyncMock(),
            context=SimpleNamespace(steering=False),
        )
        nv16b = object.__new__(QwenNativeVadDuplex)
        nv16b.agent = nv16b_agent
        nv16b.active = None
        nv16b.arm_idle_disconnect = lambda: None
        c16b = NativeVoiceTurn(
            key=(1, 17), authority=SimpleNamespace(), permit=allow_permit, onset_ts=0.0, barge_in=False
        )
        c16b.frame_discarded = True
        await nv16b.run(c16b)
        assert real_adapter._recovery_allowed is False

        # 17. Post-merge Round-4 P1-1 (duplex.preview heartbeat mismatch):
        # preview() uploads frame1 on cold socket ws_prev; heartbeat frame2 matches JPEG bytes;
        # after preview completes, late discard_roi_frame(frame1) MUST still retire ws_prev.
        from freefall.stardive.eou import EOUState

        ws_prev = object()
        retired_prev = []

        class PreviewCommitTransport:
            def mark_cancelled(self, epoch, *, clear_audio=False):
                pass

            async def cancel(self, epoch, reason):
                pass

            async def commit(self, epoch, uid, *, audio_pcm=None, frame=None, on_delta=None):
                q17.adapter._ws = ws_prev
                if on_delta is not None:
                    on_delta('done "ok"\n')

        class PreviewColdAdapter:
            arch = "realtime_ws"
            _ws = None

            async def retire_socket(self, *, abort=False, preserve_goal=True):
                if self._ws is not None:
                    retired_prev.append((self._ws, abort, preserve_goal))
                    self._ws = None

        s17 = Session(Config(provider="fake:demo", decider="local"), FakeWS())
        await s17.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "displays": [{"id": 1, "origin": [0, 0], "width_pt": 1440, "height_pt": 900, "scale": 2}],
            }
        )
        s17._accept_frame(1.0, 1, small_jpg, 640, 384, received_at=1.0)
        f17 = s17.ring.newest()
        assert f17 is not None
        f17.meta["meta_received"] = True
        f17.meta["display"] = 1
        q17 = QwenDirectLiveAgent(s17, adapter=PreviewColdAdapter(), db_path=":memory:")
        d17 = object.__new__(QwenDuplex)
        d17.agent = q17
        d17.epoch = 1
        d17.wire_epoch = 1
        d17.native_stream = True
        d17.transport = PreviewCommitTransport()
        d17.current = None
        d17.finishing = None
        d17.active = None
        d17.owner = None
        d17.cleanup = set()
        d17.keep_live_connection = False
        d17.draining = None
        q17.duplex = d17
        c17 = SimpleNamespace(
            key=(1, 17),
            eou=SimpleNamespace(
                state=EOUState.COMMITTED,
                pcm_buf=b"\x00\x01" * 160,
                hold_mutating_action=lambda _d: False,
            ),
            frame=f17,
            preview=None,
            preview_t0=None,
            preview_session_t=None,
            preview_submit_t=None,
            preview_first_tok_t=None,
            preview_consumed=False,
            sent=320,
            released=(),
        )
        d17.owner = c17
        d17.preview(c17)
        assert c17.preview is not None
        await c17.preview
        # Clear all duplex slots (as after Turn 1 completes), then late-discard f17.
        d17.owner = None
        d17.current = None
        d17.active = None
        d17.finishing = None
        f17.meta["discarded"] = True
        q17.discard_roi_frame(f17)
        if q17._bg_tasks:
            await asyncio.gather(*list(q17._bg_tasks))
        assert retired_prev == [(ws_prev, True, True)]
        assert q17.adapter._ws is None

        # 18. Post-merge Round-5 P1-1 Trace A: memory_revoked cancelling stream_turn while Turn 2
        # already opened ws2 MUST NOT overwrite turn_ws, close ws2, or taint _uploaded_ws_frames.
        s18 = Session(Config(provider="fake:demo", decider="local"), FakeWS())
        await s18.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "displays": [{"id": 1, "origin": [0, 0], "width_pt": 1440, "height_pt": 900, "scale": 2}],
            }
        )
        s18._accept_frame(1.0, 1, small_jpg, 640, 384, received_at=1.0)
        f18 = s18.ring.newest()
        assert f18 is not None
        f18.meta["meta_received"] = True
        f18.meta["display"] = 1
        ws1_m = object()
        ws2_m = object()
        closed_m = []
        entered_m = asyncio.Event()

        class MemRevokeAdapter(QwenRealtimeAdapter):
            arch = "realtime_ws"
            last_telemetry = TurnTelemetry(model="qwen", arch="realtime_ws", audio_mode="native")

            async def stream_turn(self, **_kwargs):
                entered_m.set()
                await asyncio.sleep(5)
                yield "done ok\n"

            async def close(self, *, abort=False):
                closed_m.append((self._ws, abort))
                self._ws = None

            async def retire_socket(self, *, abort=False, preserve_goal=True):
                closed_m.append(("retire", self._ws, abort, preserve_goal))
                self._ws = None

        m_adapter = _make_realtime_adapter(MemRevokeAdapter, ws=ws1_m)
        q18 = QwenDirectLiveAgent(s18, adapter=m_adapter, db_path=":memory:")
        q18.duplex = None
        q18.native_vad = None
        q18._latest_frame = f18
        task18 = asyncio.create_task(q18._run_utterance(None, "点这里", text_input=True))
        await entered_m.wait()
        # Simulate revoke_memory detaching ws1_m, bumping _interrupt_seq, and Turn 2 opening ws2_m
        # BEFORE task18 unwinds; late discard_roi_frame(f18) MUST NOT retire Turn 2's ws2_m!
        q18._interrupt_reason = "memory_revoked"
        q18._memory_revoked = True
        q18._interrupt_seq += 1
        q18._cancel_event.set()
        m_adapter._ws = ws2_m
        f18.meta["discarded"] = True
        q18.discard_roi_frame(f18)
        if q18._bg_tasks:
            await asyncio.gather(*list(q18._bg_tasks))
        assert m_adapter._ws is ws2_m
        assert closed_m == []
        task18.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task18
        assert m_adapter._ws is ws2_m
        assert closed_m == []
        assert not any(ws is ws2_m for ws, _f in q18._uploaded_ws_frames)
        assert q18._active_upload_frames == []

        # 19. Post-merge Round-5 P1-1 Trace B & Round-6 P2-2: step_native_turn (c1.session_ws = ws1)
        # ACTUALLY enters iter_deltas() + consume() -> wait_for_speech() (with non-empty transcript
        # so defer_barge_in=False and native_vad set so pre-step wait_for_speech is skipped);
        # unwinding after c2 opened ws2 MUST NOT add f1 to _active_upload_frames or taint/kill ws2.
        s19 = Session(Config(provider="fake:demo", decider="local"), FakeWS())
        await s19.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "displays": [{"id": 1, "origin": [0, 0], "width_pt": 1440, "height_pt": 900, "scale": 2}],
            }
        )
        s19._accept_frame(1.0, 1, small_jpg, 640, 384, received_at=1.0)
        f19 = s19.ring.newest()
        assert f19 is not None
        f19.meta["meta_received"] = True
        f19.meta["display"] = 1
        ws1_b = object()
        ws2_b = object()
        retired_b = []
        speech_entered = asyncio.Event()
        release_speech = asyncio.Event()
        consume_hook_calls = 0

        class BargeSwapAdapter(QwenRealtimeAdapter):
            arch = "realtime_ws"
            last_telemetry = TurnTelemetry(model="qwen", arch="realtime_ws", audio_mode="native")

            async def retire_socket(self, *, abort=False, preserve_goal=True):
                retired_b.append((self._ws, abort, preserve_goal))
                self._ws = None

            async def close(self, *, abort=False):
                self._ws = None

        b_adapter = _make_realtime_adapter(BargeSwapAdapter, ws=ws1_b)
        q19 = QwenDirectLiveAgent(s19, adapter=b_adapter, db_path=":memory:")
        q19.duplex = None
        q19._latest_frame = f19
        q19._reject_blocked = AsyncMock()

        async def _hold_speech():
            nonlocal consume_hook_calls
            consume_hook_calls += 1
            speech_entered.set()
            await release_speech.wait()

        q19.wait_for_speech = _hold_speech
        c19 = NativeVoiceTurn(
            key=(1, 19), authority=SimpleNamespace(), permit=allow_permit, onset_ts=0.0, barge_in=False
        )
        c19.transcript = "点这里"
        c19.raw_frame = f19
        c19.session_ws = ws1_b
        c19.uploaded_frames.append(f19)
        c19.delta_queue.put_nowait("click 500 500\n")
        c19.delta_queue.put_nowait(None)
        q19.native_vad = SimpleNamespace(
            current=None,
            active=c19,
            arm_idle_disconnect=lambda: None,
            retire_if_uploaded=lambda _f: None,
        )

        task19 = asyncio.create_task(
            q19._run_utterance(None, "", text_input=False, local_transcript="点这里", native_vad_turn=c19)
        )
        await speech_entered.wait()
        # Prove we are genuinely suspended MID-STREAM inside consume() after dequeuing
        # "click 500 500\n" from c19.delta_queue (only the trailing None sentinel remains)!
        assert consume_hook_calls == 1
        assert c19.delta_queue.qsize() == 1
        assert q19._active_upload_frames == []
        # Turn 2 swaps socket to ws2_b while Turn 1 is suspended inside consume(); f19 is discarded.
        b_adapter._ws = ws2_b
        f19.meta["discarded"] = True
        q19.discard_roi_frame(f19)
        if q19._bg_tasks:
            await asyncio.gather(*list(q19._bg_tasks))
        release_speech.set()
        await task19
        assert b_adapter._ws is ws2_b
        assert retired_b == []
        assert not any(ws is ws2_b for ws, _f in q19._uploaded_ws_frames)

        # 20. Post-merge Round-5 P2-1 & P2-2:
        # (a) consume() post-wait_for_speech discard path when adapter._ws is None and
        #     _recovery_allowed is False MUST NOT call retire_socket(preserve_goal=True).
        s20a = Session(Config(provider="fake:demo", decider="local"), FakeWS())
        await s20a.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "displays": [{"id": 1, "origin": [0, 0], "width_pt": 1440, "height_pt": 900, "scale": 2}],
            }
        )
        s20a._accept_frame(1.0, 1, small_jpg, 640, 384, received_at=1.0)
        f20a = s20a.ring.newest()
        assert f20a is not None
        f20a.meta["meta_received"] = True
        f20a.meta["display"] = 1

        stream_started_20a = False
        consume_hook_ran = False

        class ConsumeDiscardAdapter(QwenRealtimeAdapter):
            arch = "realtime_ws"
            last_telemetry = TurnTelemetry(model="qwen", arch="realtime_ws", audio_mode="native")

            async def stream_turn(self, **_kwargs):
                nonlocal stream_started_20a
                stream_started_20a = True
                yield "click 500 500\n"

            async def close(self, *, abort=False):
                self._ws = None
                self._recovery_allowed = False

        c20_adapter = _make_realtime_adapter(ConsumeDiscardAdapter, ws=object())
        c20_adapter._recovery_allowed = False

        q20a = QwenDirectLiveAgent(s20a, adapter=c20_adapter, db_path=":memory:")
        q20a.duplex = None
        q20a.native_vad = None
        q20a._latest_frame = f20a

        async def _close_during_consume():
            nonlocal consume_hook_ran
            if not stream_started_20a:
                return
            consume_hook_ran = True
            c20_adapter._ws = None
            c20_adapter._recovery_allowed = False
            f20a.meta["discarded"] = True
            q20a._closed = True

        q20a.wait_for_speech = _close_during_consume
        await q20a._run_utterance(None, "点这里", text_input=True)
        assert stream_started_20a and consume_hook_ran
        assert c20_adapter._recovery_allowed is False

        # (b) Simultaneous discard + cancel with _streaming_ink_active=True MUST emit ink.draw clear.
        ws_sent_20 = FakeWS()
        s20 = Session(Config(provider="fake:demo", decider="local"), ws_sent_20)
        await s20.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "displays": [{"id": 1, "origin": [0, 0], "width_pt": 1440, "height_pt": 900, "scale": 2}],
            }
        )
        s20._accept_frame(1.0, 1, small_jpg, 640, 384, received_at=1.0)
        f20 = s20.ring.newest()
        assert f20 is not None
        f20.meta["meta_received"] = True
        f20.meta["display"] = 1

        class InkAbortAdapter(QwenRealtimeAdapter):
            arch = "realtime_ws"
            last_telemetry = TurnTelemetry(model="qwen", arch="realtime_ws", audio_mode="native")

            async def stream_turn(self, **_kwargs):
                # Discard + cancel simultaneously while streaming ink is active, with _ws already None.
                self._ws = None
                self._recovery_allowed = False
                f20.meta["discarded"] = True
                q20._cancel_event.set()
                raise ConnectionClosedError(None, None)
                yield ""  # pragma: no cover

            async def close(self, *, abort=False):
                self._ws = None
                self._recovery_allowed = False

        ink_adapter = _make_realtime_adapter(InkAbortAdapter, ws=object())
        ink_adapter._recovery_allowed = False

        q20 = QwenDirectLiveAgent(s20, adapter=ink_adapter, db_path=":memory:")
        q20.duplex = None
        q20.native_vad = None
        q20._latest_frame = f20
        q20._streaming_ink_active = True
        await q20._run_utterance(None, "点这里", text_input=True)
        assert ink_adapter._recovery_allowed is False
        assert any(
            msg.get("type") == "ink.draw" and msg.get("data", {}).get("shape") == "clear" for msg in ws_sent_20.sent
        )

        # 21. Post-merge Round-6 P2-1: reference follow-up on index==0 clears step_native_turn &
        # step_native_ws_ref; when stream_turn rotates ws1 -> ws1_b and f is discarded during
        # handshake, _should_retire_for_discard MUST still retire ws1_b!
        s21 = Session(Config(provider="fake:demo", decider="local"), FakeWS())
        await s21.create(
            {
                "mode": "drive",
                "modes": ["drive"],
                "displays": [{"id": 1, "origin": [0, 0], "width_pt": 1440, "height_pt": 900, "scale": 2}],
            }
        )
        s21._accept_frame(1.0, 1, small_jpg, 640, 384, received_at=1.0)
        f21 = s21.ring.newest()
        assert f21 is not None
        f21.meta["meta_received"] = True
        f21.meta["display"] = 1
        ws1_ref = object()
        ws1b_ref = object()
        retired_ref = []
        stream_ran_21 = False

        class RefRotateAdapter(QwenRealtimeAdapter):
            arch = "realtime_ws"
            last_telemetry = TurnTelemetry(model="qwen", arch="realtime_ws", audio_mode="native")

            async def discard_native_output(self, _ids):
                pass

            async def stream_turn(self, **_kwargs):
                nonlocal stream_ran_21
                stream_ran_21 = True
                # Simulate config-sync fallback opening ws1b_ref while f21 is discarded during handshake
                self._ws = None
                f21.meta["discarded"] = True
                self._ws = ws1b_ref
                yield "click 500 500\n"

            async def retire_socket(self, *, abort=False, preserve_goal=True):
                retired_ref.append((self._ws, abort, preserve_goal))
                self._ws = None

            async def close(self, *, abort=False):
                self._ws = None

        ref_adapter = _make_realtime_adapter(RefRotateAdapter, ws=ws1_ref)
        q21 = QwenDirectLiveAgent(s21, adapter=ref_adapter, db_path=":memory:")
        q21.duplex = None
        q21._latest_frame = f21
        q21._reject_blocked = AsyncMock()
        q21._reference_context = lambda *_a, **_kw: "补充上下文"
        c21 = NativeVoiceTurn(
            key=(1, 21), authority=SimpleNamespace(), permit=allow_permit, onset_ts=0.0, barge_in=False
        )
        c21.transcript = "点之前那个"
        c21.raw_frame = f21
        c21.session_ws = ws1_ref
        c21.uploaded_frames.append(f21)
        c21.delta_queue.put_nowait(None)
        q21.native_vad = SimpleNamespace(
            current=None,
            active=c21,
            arm_idle_disconnect=lambda: None,
            retire_if_uploaded=lambda _f: None,
        )

        await q21._run_utterance(None, "", text_input=False, local_transcript="点之前那个", native_vad_turn=c21)
        assert stream_ran_21
        assert retired_ref == [(ws1b_ref, True, True)]
        assert ref_adapter._ws is None

    asyncio.run(run())
