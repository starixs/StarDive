"""Offline Windows StarDive delivery through the native mapping and UI boundaries."""

import asyncio
import json
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from brain_host import as_brain_host

from freefall.config import RAIXIS_STARDIVE
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server import windows_click
from freefall.server.dispatch import LiveStep
from freefall.server.session import NoModel
from freefall.types import Frame
from test_qwen_live_control import Client
from test_windows_click_history import jpeg


def desktop():
    s = Client("success").session
    s.platform, s.owner, s.desktop = "windows", True, SimpleNamespace()
    s.brain = partial(s.brain, model=NoModel())
    s.cfg.provider = "raixis:test"
    s.voice_session_id = "offline"
    s.live = QwenDirectLiveAgent(s, RAIXIS_STARDIVE)
    s.ws.send = AsyncMock()
    return s


@pytest.mark.parametrize("case", ["blink", "evicted", "both", "focus", "covered"])
def test_windows_live_click(monkeypatch, case):
    as_brain_host(monkeypatch, "windows")

    async def run():
        s = desktop()
        monkeypatch.setattr(windows_click, "foreground", lambda point=None: 2 if point and case == "focus" else 1)
        s.request = AsyncMock(return_value={"ok": False, "error": "stale_target"})
        count = 2 if case == "blink" else 20
        for seq in range(1, count + 1):
            x = 8 if seq == count and case != "evicted" else None
            if case == "covered" and seq == 3:
                x = 150
            f = s.ring.push(Frame(jpeg(x), 640, 360, s.clock.now()))
            if seq == 1:
                source = f
            data = dict(seq=seq, display=1, scale=1, mapping_floor=max(0, seq - 15))
            await s.receive(json.dumps(dict(type="media.frame.meta", data=data)))
        assert not s.direct_live_client
        step = LiveStep(source, "drive")
        await s.live_act(["click 150 95"], step=step)
        if case in ("focus", "covered"):
            assert not step.sent
            s.request.assert_not_awaited()
        else:
            s.request.assert_awaited_once()
            item = s.request.await_args.kwargs["cmds"][0]
            assert item["frame_seq"] == item["seq"] == (1 if count == 2 else 20)
            assert item["line"] == "click 150 95"

    asyncio.run(run())


@pytest.mark.parametrize(
    "line,fg_changes,expect_sent",
    [
        ('open "计算器"', False, True),
        ('open "计算器"', True, True),
        ("press ArrowLeft", False, True),
        ('type "2048"', False, True),
        ("press ArrowLeft", True, False),
        ('type "2048"', True, False),
    ],
)
def test_windows_live_open_and_drive_input_survive_pixel_blink(monkeypatch, line, fg_changes, expect_sent):
    as_brain_host(monkeypatch, "windows")

    async def run():
        s = desktop()
        if line.startswith("open "):
            s.owner_proof = "verified"
            s.capabilities.add("input.open_app")
            if not fg_changes:
                s.desktop = None
        fg_state = [1]
        monkeypatch.setattr(windows_click, "foreground", lambda point=None: fg_state[0])
        s.request = AsyncMock(
            return_value={
                "ok": True,
                "observed": {"via": "windows-app", "open": "app", "opened_app": "计算器"}
                if line.startswith("open ")
                else {"via": "hid-events"},
            }
        )
        source = s.ring.push(Frame(jpeg(None), 640, 360, s.clock.now()))
        await s.receive(
            json.dumps(
                dict(
                    type="media.frame.meta",
                    data=dict(seq=1, display=1, scale=1, region=[0, 0, 640, 360], mapping_floor=0),
                )
            )
        )
        if fg_changes:
            fg_state[0] = 2
        s.ring.push(Frame(jpeg(8), 640, 360, s.clock.now()))
        await s.receive(
            json.dumps(
                dict(
                    type="media.frame.meta",
                    data=dict(seq=2, display=1, scale=1, region=[0, 0, 640, 360], mapping_floor=0),
                )
            )
        )
        step = LiveStep(source, "drive")
        await s.live_act([line], step=step)
        assert step.sent is expect_sent
        if expect_sent:
            s.request.assert_awaited_once()
        else:
            s.request.assert_not_awaited()

    asyncio.run(run())


def test_progress_cross_step_clicks_and_stale_recovery_do_not_false_stall():
    from freefall.stardive.dsl import ActionCommand
    from freefall.stardive.progress import TaskProgress

    img_a = jpeg(10)
    img_b = jpeg(11)
    progress = TaskProgress()

    click_1 = ActionCommand("click", {"x": 480, "y": 730}, raw="click 480 730")
    click_5 = ActionCommand("click", {"x": 530, "y": 660}, raw="click 530 660")

    # Transient pre-send stale_target followed by a successful click on the same key resets the streak.
    progress.observe_click(click_1, frame_jpeg=img_a, frame_w=1920, frame_h=1080, receipt="stale_target", failed=True)
    z = progress.observe_click(
        click_1,
        frame_jpeg=img_a,
        frame_w=1920,
        frame_h=1080,
        receipt="dispatched_check_new_frame",
        failed=False,
        after_jpeg=img_b,
    )
    assert z is not None and z.hits == 1 and z.failed_hits == 0

    # Clicking a different key clears prior non-failed zones so returning to key 1 later is never blocked.
    progress.observe_click(
        click_5,
        frame_jpeg=img_b,
        frame_w=1920,
        frame_h=1080,
        receipt="dispatched_check_new_frame",
        failed=False,
        after_jpeg=img_b,
    )
    progress.observe_click(click_1, frame_jpeg=img_b, frame_w=1920, frame_h=1080, receipt="ok", failed=False)
    assert progress.next_hint(img_b) == "" and progress.consume_inspect_flag() is None


def test_scale_frame_hosted_max_bytes_caps_inspect_below_gateway_limit():
    import random

    from PIL import Image

    from freefall.stardive.vision import HOSTED_REALTIME_MAX_IMAGE_BYTES, scale_frame

    rng = random.Random(7)
    raw = bytes(rng.getrandbits(8) for _ in range(1920 * 1080 * 3))
    im = Image.frombytes("RGB", (1920, 1080), raw)
    scaled = scale_frame(im, frame_ts=1.0, seq=1, tier="inspect", max_bytes=HOSTED_REALTIME_MAX_IMAGE_BYTES)
    assert len(scaled.jpeg) <= HOSTED_REALTIME_MAX_IMAGE_BYTES


def test_context_drops_stale_live_actions_and_failures_across_finished_or_new_goals(tmp_path):
    from freefall.stardive.context import ColdMemoryStore, ContextManager

    db = tmp_path / "mem.sqlite"
    store1 = ColdMemoryStore(db)
    ctx1 = ContextManager(store=store1, scope_key="win-test")
    ctx1.record_user_intent("打开计算器计算15乘18", source="voice", force_new_goal=True)
    ctx1.remember_action("click 480 730", "dispatched_check_new_frame")
    ctx1.remember_failure("click", "click 480 730", "stale_target", x_norm=480, y_norm=730)
    ctx1.set_primary_goal_status("done")
    store1.close()

    # Re-hydrating after a finished goal must drop old live_actions and avoid-zone failures.
    store2 = ColdMemoryStore(db)
    ctx2 = ContextManager(store=store2, scope_key="win-test")
    assert list(ctx2._live_actions) == []
    assert list(ctx2.failures) == []

    # Starting a brand-new goal clears prior live_actions as well.
    ctx2.record_user_intent("打开浏览器", source="voice", force_new_goal=True)
    ctx2.remember_action("open 浏览器", "dispatched_check_new_frame")
    ctx2.record_user_intent("打开记事本", source="voice", force_new_goal=True)
    assert list(ctx2._live_actions) == []
    store2.close()


@pytest.mark.parametrize(
    "line",
    ["click 500 500", "press ArrowLeft", 'type "sum"', "scroll 500 500 0 -120"],
)
def test_windows_direct_ws_drive_survives_pixel_blink_and_scaled_inspect(monkeypatch, line):
    """Owner-proof Windows direct-WS Drive sessions delegate pixel/ROI checks to native Gate 3."""
    from freefall.server.dispatch import WireGate

    as_brain_host(monkeypatch, "windows")

    async def run():
        s = Client("success").session
        s.platform, s.owner, s.owner_proof, s.desktop = "windows", True, "a" * 64, None
        s.mode = "drive"
        s.cfg.provider = "raixis:test"
        s.brain = partial(s.brain, model=NoModel())
        s.live = QwenDirectLiveAgent(s, RAIXIS_STARDIVE)
        s.request = AsyncMock(return_value={"ok": True, "observed": {"via": "hid-events"}})

        # WireGate remains non-direct on Windows while direct-WS Drive is enabled.
        assert s.direct_live_client is False
        assert s.windows_direct_ws_drive_client is True
        b = s.brain(planning=False, live_step=1)
        assert isinstance(b.gate, WireGate) and b.gate.direct is False

        # 1. Same-resolution pixel blink (caret / clock / island animation) must not reject.
        source = s.ring.push(Frame(jpeg(None), 1920, 1080, s.clock.now()))
        await s.receive(json.dumps(dict(type="media.frame.meta", data=dict(seq=1, display=1, scale=1.0))))
        s.ring.push(Frame(jpeg(8), 1920, 1080, s.clock.now()))
        await s.receive(json.dumps(dict(type="media.frame.meta", data=dict(seq=2, display=1, scale=1.0))))
        step = LiveStep(source, "drive")
        await s.live_act([line], step=step)
        assert step.sent is True
        s.request.assert_awaited_once()
        item = s.request.await_args.kwargs["cmds"][0]
        assert item["seq"] == item["frame_seq"] == source.seq

        # 2. Cross-resolution frame.inspect (2048x1152) -> cruise (1920x1080) on same surface
        # must also dispatch with source.seq so Windows Gate 3 validates scaled ROI.
        s.request.reset_mock()
        inspect_src = s.ring.push(Frame(jpeg(None), 2048, 1152, s.clock.now()))
        await s.receive(json.dumps(dict(type="media.frame.meta", data=dict(seq=3, display=1, scale=1.0))))
        s.ring.push(Frame(jpeg(8), 1920, 1080, s.clock.now()))
        await s.receive(json.dumps(dict(type="media.frame.meta", data=dict(seq=4, display=1, scale=1.0))))
        step2 = LiveStep(inspect_src, "drive")
        await s.live_act([line], step=step2)
        assert step2.sent is True
        s.request.assert_awaited_once()
        item2 = s.request.await_args.kwargs["cmds"][0]
        assert item2["seq"] == item2["frame_seq"] == inspect_src.seq

    asyncio.run(run())


@pytest.mark.parametrize("case", ["no_owner_proof", "background", "display_changed", "held"])
def test_windows_direct_ws_drive_fails_closed_on_security_boundaries(monkeypatch, case):
    as_brain_host(monkeypatch, "windows")

    async def run():
        s = Client("success").session
        s.platform, s.owner, s.desktop = "windows", True, None
        s.owner_proof = None if case == "no_owner_proof" else "a" * 64
        s.mode = "background" if case == "background" else "drive"
        s.cfg.provider = "raixis:test"
        s.brain = partial(s.brain, model=NoModel())
        s.live = QwenDirectLiveAgent(s, RAIXIS_STARDIVE)
        s.request = AsyncMock(return_value={"ok": True, "observed": {"via": "hid-events"}})

        if case in ("no_owner_proof", "background"):
            assert s.windows_direct_ws_drive_client is False
        else:
            assert s.windows_direct_ws_drive_client is True

        source = s.ring.push(Frame(jpeg(None), 1920, 1080, s.clock.now()))
        await s.receive(json.dumps(dict(type="media.frame.meta", data=dict(seq=1, display=1, scale=1.0))))
        if case == "held":
            s.note_frames_held("paused")
        next_display = 2 if case == "display_changed" else 1
        s.ring.push(Frame(jpeg(8), 1920, 1080, s.clock.now()))
        await s.receive(json.dumps(dict(type="media.frame.meta", data=dict(seq=2, display=next_display, scale=1.0))))

        step = LiveStep(source, s.mode)
        await s.live_act(["click 500 500"], step=step)
        assert step.sent is False
        s.request.assert_not_awaited()

    asyncio.run(run())


def test_windows_gate3_stale_target_zero_delivery_sets_not_executed_for_replan(monkeypatch):
    """Gate 3 `stale_target` with zero-delivery receipt marks `step.not_executed` so fastbrain replans."""
    as_brain_host(monkeypatch, "windows")

    async def run():
        s = Client("success").session
        s.platform, s.owner, s.owner_proof, s.desktop = "windows", True, "a" * 64, None
        s.mode = "drive"
        s.cfg.provider = "raixis:test"
        s.brain = partial(s.brain, model=NoModel())
        agent = QwenDirectLiveAgent(s, RAIXIS_STARDIVE)
        s.live = agent
        s.request = AsyncMock(
            return_value={
                "ok": False,
                "error": "stale_target",
                "observed": {"via": "none", "posted": "0"},
            }
        )

        source = s.ring.push(Frame(jpeg(None), 1920, 1080, s.clock.now()))
        await s.receive(json.dumps(dict(type="media.frame.meta", data=dict(seq=1, display=1, scale=1.0))))
        # Push a newer frame so replan wait_for resolves immediately.
        s.ring.push(Frame(jpeg(8), 1920, 1080, s.clock.now()))
        await s.receive(json.dumps(dict(type="media.frame.meta", data=dict(seq=2, display=1, scale=1.0))))

        # 1. Dispatch layer marks step.not_executed = True on zero-delivery stale_target.
        step = LiveStep(source, "drive")
        await s.live_act(["click 500 500"], step=step)
        assert step.sent is True
        assert step.not_executed is True
        assert step.error == "stale_target"

        # 2. QwenDirectLiveAgent enters `observe` to replan instead of failing the task
        # and does not lock the line into `_unknown_lines`.
        import time
        from freefall.stardive.dsl import ActionCommand

        agent.enable_roi_guard = False
        cmd = ActionCommand("click", {"x": 500, "y": 500})
        reason, status = await agent._dispatch_dsl(
            cmd,
            source,
            time.monotonic(),
            generation=0,
        )
        assert (reason, status) == ("stale_target", "observe")
        assert agent._unknown_lines == set()
        assert agent._unknown_norm_keys == set()

        # 3. With confirm_token, client stale_target still fails closed as confirm_target_changed.
        reason_cfm, status_cfm = await agent._dispatch_dsl(
            cmd,
            source,
            time.monotonic(),
            generation=0,
            confirm_token="a" * 64,
        )
        assert (reason_cfm, status_cfm) == ("confirm_target_changed", "failed")

    asyncio.run(run())


def test_computer_input_nack_before_qwen_text_agent_advances_server_text_epoch(monkeypatch):
    """Receiving `computer.input.nack` before `_qwen_text_agent` exists still advances `_stardive_text_epoch`."""
    as_brain_host(monkeypatch, "windows")

    async def run():
        s = Client("success").session
        s.platform, s.owner, s.owner_proof, s.desktop = "windows", True, "a" * 64, None
        s.mode = "drive"
        assert s.live is None
        assert s._qwen_text_agent is None
        assert s._stardive_text_epoch == 0

        await s.receive(
            json.dumps(
                dict(
                    type="computer.input.nack",
                    id="n1",
                    session=s.id,
                    ts=1.0,
                    data=dict(scope="escape", cmd_ids=[], released=[]),
                )
            )
        )
        assert s._stardive_text_epoch == 1

    asyncio.run(run())


@pytest.mark.parametrize("line", ["press backspace", "press delete", "click 500 500"])
def test_windows_direct_ws_drive_delegates_deletion_confirm_to_client_dialogue_consent(monkeypatch, line):
    """Windows live Drive sessions hand ordinary delete/sensitive-click confirms to client Gate 4,
    never triggering legacy WireGate.ask() or overwriting confirm_token retries with confirm_handoff."""
    from freefall.server.dispatch import WireGate

    as_brain_host(monkeypatch, "windows")

    async def run():
        s = Client("success").session
        s.platform, s.owner, s.owner_proof, s.desktop = "windows", True, "a" * 64, None
        s.mode = "drive"
        s.capabilities = {"live", "input.local_confirm"}
        s.cfg.provider = "raixis:test"
        s.brain = partial(s.brain, model=NoModel())
        s.live = QwenDirectLiveAgent(s, RAIXIS_STARDIVE)

        # Keep direct_live_client / WireGate.direct False on Windows while delegating confirm handoff.
        assert s.direct_live_client is False
        assert s.windows_direct_ws_drive_client is True
        assert s.stream_audio_live_client is True

        source = s.ring.push(Frame(jpeg(None), 1920, 1080, s.clock.now()))
        await s.receive(json.dumps(dict(type="media.frame.meta", data=dict(seq=1, display=1, scale=1.0))))

        # 1. First attempt: confirm_handoff=True, sensitive_intent=True.
        # Must NOT send confirm.request; must reach computer.commands and record step.confirm_pending.
        wire_calls = []

        async def fake_request(key, kind, timeout, **payload):
            wire_calls.append((kind, payload))
            assert kind == "computer.commands", f"unexpected legacy request: {kind}"
            return {
                "ok": False,
                "error": "local_ax_guard_confirm",
                "observed": {
                    "via": "none",
                    "posted": "0",
                    "confirm_token": "cfm_test_tok_1",
                    "confirm_summary": "即将执行删除操作，确认仅执行本次操作？",
                },
            }

        s.request = fake_request
        step1 = LiveStep(source, "drive", epoch=1, sensitive_intent=True, confirm_handoff=True)
        b1 = s.brain(planning=False, live_step=step1)
        assert isinstance(b1.gate, WireGate) and b1.gate.direct is False
        await s.live_act([line], step=step1)

        assert len(wire_calls) == 1
        kind1, payload1 = wire_calls[0]
        assert kind1 == "computer.commands"
        cmd1 = payload1["cmds"][0]
        assert cmd1["confirm_handoff"] is True
        assert "confirm_token" not in cmd1
        assert step1.sent is True
        assert step1.not_executed is True
        assert step1.error == "local_ax_guard_confirm"
        assert step1.confirm_pending == ("cfm_test_tok_1", "即将执行删除操作，确认仅执行本次操作？")

        # 2. Retry after spoken approval: confirm_token set, confirm_handoff=None.
        # Must pass WireGate without legacy confirm.request AND must NOT inject confirm_handoff=True.
        wire_calls.clear()

        async def fake_retry(key, kind, timeout, **payload):
            wire_calls.append((kind, payload))
            assert kind == "computer.commands", f"unexpected legacy request on retry: {kind}"
            return {"ok": True, "observed": {"via": "hid-events"}}

        s.request = fake_retry
        step2 = LiveStep(
            source, "drive", epoch=2, sensitive_intent=True, confirm_handoff=None, confirm_token="cfm_test_tok_1"
        )
        await s.live_act([line], step=step2)

        assert len(wire_calls) == 1
        cmd2 = wire_calls[0][1]["cmds"][0]
        assert cmd2["confirm_token"] == "cfm_test_tok_1"
        assert "confirm_handoff" not in cmd2
        assert step2.sent is True
        assert step2.acknowledged_at is not None

    asyncio.run(run())


def test_windows_direct_ws_drive_still_enforces_hard_system_combos_and_deny(monkeypatch):
    """Delegating ordinary delete/payment confirms to Windows Gate 4 must never weaken
    hard deny rules or hard system-combo confirms (e.g. Win+R)."""
    as_brain_host(monkeypatch, "windows")

    async def run():
        s = Client("success").session
        s.platform, s.owner, s.owner_proof, s.desktop = "windows", True, "a" * 64, None
        s.mode = "drive"
        s.capabilities = {"live", "input.local_confirm"}
        s.cfg.provider = "raixis:test"
        s.brain = partial(s.brain, model=NoModel())
        s.live = QwenDirectLiveAgent(s, RAIXIS_STARDIVE)

        source = s.ring.push(Frame(jpeg(None), 1920, 1080, s.clock.now()))
        await s.receive(json.dumps(dict(type="media.frame.meta", data=dict(seq=1, display=1, scale=1.0))))

        seen_kinds = []

        async def deny_confirm(key, kind, timeout, **payload):
            seen_kinds.append(kind)
            return False

        s.request = deny_confirm
        step = LiveStep(source, "drive", epoch=1, sensitive_intent=True, confirm_handoff=True)
        await s.live_act(["press win+r"], step=step)

        assert "computer.commands" not in seen_kinds
        assert step.sent is False

    asyncio.run(run())


def test_windows_direct_ws_drive_without_local_confirm_keeps_server_confirm_request(monkeypatch):
    """P0 regression: owner-proof Windows Drive clients lacking `input.local_confirm` MUST NOT
    bypass server-side WireGate confirmation for deletion/payment actions."""
    as_brain_host(monkeypatch, "windows")

    async def run():
        s = Client("success").session
        s.platform, s.owner, s.owner_proof, s.desktop = "windows", True, "a" * 64, None
        s.mode = "drive"
        s.capabilities = {"live"}  # deliberately missing "input.local_confirm"
        s.cfg.provider = "raixis:test"
        s.brain = partial(s.brain, model=NoModel())
        s.live = QwenDirectLiveAgent(s, RAIXIS_STARDIVE)

        assert s.windows_direct_ws_drive_client is True
        assert s.windows_dialogue_confirm_client is False

        source = s.ring.push(Frame(jpeg(None), 1920, 1080, s.clock.now()))
        await s.receive(json.dumps(dict(type="media.frame.meta", data=dict(seq=1, display=1, scale=1.0))))

        seen_kinds = []

        async def deny_confirm(key, kind, timeout, **payload):
            seen_kinds.append(kind)
            return False

        s.request = deny_confirm
        step = LiveStep(source, "drive", epoch=1, sensitive_intent=True, confirm_handoff=True)
        await s.live_act(["press delete"], step=step)

        assert "confirm.request" in seen_kinds
        assert "computer.commands" not in seen_kinds
        assert step.sent is False

    asyncio.run(run())


def test_windows_dialogue_confirm_client_covers_oss_qwen_and_excludes_background(monkeypatch):
    """Canonical `windows_dialogue_confirm_client` aligns OSS BYOK `qwen-direct` in Drive mode
    (including `stream_audio_live_client` + `semantic_vad_ec` parity) and stays synchronized
    with `dispatch._local_review_enabled`, while keeping Background sessions on single
    server-side confirmation."""
    from freefall.server.dispatch import _local_review_enabled

    as_brain_host(monkeypatch, "windows")

    s = Client("success").session
    s.platform, s.owner, s.owner_proof, s.desktop = "windows", True, "a" * 64, None
    s.cfg.provider = "bailian:qwen3.5-plus"
    s.capabilities = {"live", "input.local_confirm"}
    s.mode = "drive"
    assert s.stream_audio_live_client is True
    assert s.windows_dialogue_confirm_client is True
    assert _local_review_enabled(s) is True

    # Embedded desktop handle must never desynchronize WireGate and WireSink handoff.
    s.desktop = object()
    assert s.windows_dialogue_confirm_client is True
    assert _local_review_enabled(s) is True

    # Switching to Background keeps streaming audio but disables client Gate 4 dialogue handoff.
    s.mode = "background"
    assert s.stream_audio_live_client is True
    assert s.windows_dialogue_confirm_client is False
    assert _local_review_enabled(s) is False
