"""Tests for Realtime WS assistant-output rollback on pre_click_roi interception."""

from __future__ import annotations

import asyncio
import json
from collections import deque
from pathlib import Path
from typing import Any

import pytest

from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import HEADER, Session
from freefall.stardive.adapters.qwen_realtime import QwenRealtimeAdapter
from freefall.stardive.context import ContextManager
from freefall.stardive.private_replay import replay_root
from test_qwen_direct_session import _jpeg


class _ScriptedDashScopeWs:
    """Minimal DashScope Realtime WS stub recording every sent JSON message."""

    def __init__(self, batches: list[list[dict[str, Any]]]) -> None:
        self.sent: list[dict[str, Any]] = []
        self._batches = deque(batches)
        self._inbox: deque[str] = deque()

    async def send(self, raw: str | bytes) -> None:
        msg = json.loads(raw if isinstance(raw, str) else raw.decode("utf-8"))
        self.sent.append(msg)
        if msg.get("type") == "session.update":
            self._inbox.append(json.dumps({"type": "session.updated"}))
        elif msg.get("type") == "response.create" and self._batches:
            for ev in self._batches.popleft():
                self._inbox.append(json.dumps(ev))

    async def recv(self) -> str:
        if not self._inbox:
            raise AssertionError("ScriptedDashScopeWs inbox exhausted")
        return self._inbox.popleft()

    async def close(self) -> None:
        pass


def test_discard_last_output_deletes_only_assistant_item_and_tolerates_item_not_found() -> None:
    async def _run() -> None:
        ws = _ScriptedDashScopeWs(
            [
                [
                    {"type": "input_audio_buffer.committed", "item_id": "item_audio_1"},
                    {"type": "conversation.item.created", "item": {"id": "item_user_1", "role": "user", "content": []}},
                    {"type": "response.output_item.added", "item": {"id": "item_asst_1", "role": "assistant"}},
                    {"type": "response.text.delta", "delta": "click 520 651\n"},
                    {
                        "type": "response.done",
                        "response": {
                            "status": "completed",
                            "output": [{"id": "item_asst_1", "role": "assistant"}],
                            "usage": {"input_tokens": 200, "output_tokens": 10},
                        },
                    },
                ],
                [
                    # Simulate DashScope replying async item_not_found for the already-evicted item_asst_1
                    {"type": "error", "error": {"code": "item_not_found", "item_id": "item_asst_1"}},
                    {"type": "conversation.item.created", "item": {"id": "item_user_2", "role": "user", "content": []}},
                    {"type": "response.output_item.added", "item": {"id": "item_asst_2", "role": "assistant"}},
                    {"type": "response.text.delta", "delta": "click 268 742\n"},
                    {
                        "type": "response.done",
                        "response": {
                            "status": "completed",
                            "output": [{"id": "item_asst_2", "role": "assistant"}],
                            "usage": {"input_tokens": 240, "output_tokens": 10},
                        },
                    },
                ],
            ]
        )
        adapter = QwenRealtimeAdapter(api_key="test-key", model="qwen3.8-omni-flash-realtime", max_hot_ws_turns=8)
        adapter._ws = ws
        adapter._system_prompt = "sys"
        adapter._acked_system_prompt = "sys"
        ctx = ContextManager(system_prompt="sys")

        out1 = "".join(
            [
                d
                async for d in adapter.stream_turn(
                    context=ctx,
                    user_text="用计算器算15×18",
                    frame=None,
                    audio_pcm=b"\x01\x02" * 1600,
                )
            ]
        )
        assert out1.strip() == "click 520 651"

        deleted = await adapter.discard_last_output()
        assert deleted == ["item_asst_1"]
        # Second call on same turn is idempotent (no double-delete).
        assert await adapter.discard_last_output() == []

        del_msgs = [m for m in ws.sent if m.get("type") == "conversation.item.delete"]
        assert [m["item_id"] for m in del_msgs] == ["item_asst_1"]
        # Voice goal audio item & user item MUST remain untouched!
        summary = adapter.ws_history_summary()
        assert summary["assistant_output_items"] == 0
        assert summary["last_output_item_ids"] == []
        assert summary["item_count"] == 2
        assert adapter._ws_turn_items[-1].audio_item_id == "item_audio_1"

        # Next turn tolerates async item_not_found for item_asst_1 cleanly with zero error.
        out2 = "".join(
            [
                d
                async for d in adapter.stream_turn(
                    context=ctx,
                    user_text="continue",
                    frame=None,
                    audio_pcm=None,
                )
            ]
        )
        assert out2.strip() == "click 268 742"
        assert adapter.last_telemetry.error == ""

    asyncio.run(_run())


def test_discard_last_output_never_deletes_previous_turn_when_current_turn_has_no_item_id() -> None:
    """Regression (#1081 review): if Turn 2 emits no item_id (so nothing is appended to _ws_turn_items),
    discard_last_output() MUST NOT fall back to _ws_turn_items[-1] and delete Turn 1's output!"""

    async def _run() -> None:
        ws = _ScriptedDashScopeWs(
            [
                [
                    {"type": "conversation.item.created", "item": {"id": "item_u1", "role": "user", "content": []}},
                    {"type": "response.output_item.added", "item": {"id": "item_asst_1", "role": "assistant"}},
                    {"type": "response.text.delta", "delta": "inspect 500 500\n"},
                    {
                        "type": "response.done",
                        "response": {
                            "status": "completed",
                            "output": [{"id": "item_asst_1", "role": "assistant"}],
                            "usage": {"input_tokens": 200, "output_tokens": 10},
                        },
                    },
                ],
                [
                    # Turn 2 returns NO item_ids at all (neither user nor output)
                    {"type": "response.text.delta", "delta": "think 只思考\n"},
                    {
                        "type": "response.done",
                        "response": {
                            "status": "completed",
                            "output": [],
                            "usage": {"input_tokens": 220, "output_tokens": 6},
                        },
                    },
                ],
            ]
        )
        adapter = QwenRealtimeAdapter(api_key="test-key", model="qwen3.8-omni-flash-realtime", max_hot_ws_turns=8)
        adapter._ws = ws
        adapter._system_prompt = "sys"
        adapter._acked_system_prompt = "sys"
        ctx = ContextManager(system_prompt="sys")

        out1 = "".join([d async for d in adapter.stream_turn(context=ctx, user_text="step1", frame=None)])
        assert out1.strip() == "inspect 500 500"
        assert adapter.ws_history_summary()["last_output_item_ids"] == ["item_asst_1"]

        out2 = "".join([d async for d in adapter.stream_turn(context=ctx, user_text="step2", frame=None)])
        assert out2.strip() == "think 只思考"

        # Current turn emitted NO output item_id: last_output_item_ids must be empty and discard must be a no-op!
        assert adapter.ws_history_summary()["last_output_item_ids"] == []
        deleted = await adapter.discard_last_output()
        assert deleted == [], f"Wrongly deleted previous turn's output: {deleted}"
        assert [m for m in ws.sent if m.get("type") == "conversation.item.delete"] == []
        assert adapter._ws_turn_items[0].output_item_ids == ["item_asst_1"]

    asyncio.run(_run())


def test_discard_last_output_after_failed_turn_does_not_delete_previous() -> None:
    """A failed turn must clear _last_output_item_ids so discard_last_output never deletes Turn 1."""

    async def _run() -> None:
        ws = _ScriptedDashScopeWs(
            [
                [
                    {"type": "conversation.item.created", "item": {"id": "item_u1", "role": "user", "content": []}},
                    {"type": "response.output_item.added", "item": {"id": "item_asst_1", "role": "assistant"}},
                    {"type": "response.text.delta", "delta": "click 500 500\n"},
                    {
                        "type": "response.done",
                        "response": {
                            "status": "completed",
                            "output": [{"id": "item_asst_1", "role": "assistant"}],
                            "usage": {"input_tokens": 180, "output_tokens": 8},
                        },
                    },
                ],
                [
                    {"type": "response.done", "response": {"status": "failed", "output": []}},
                ],
            ]
        )
        adapter = QwenRealtimeAdapter(api_key="test-key", model="qwen3.8-omni-flash-realtime", max_hot_ws_turns=8)
        adapter._ws = ws
        adapter._system_prompt = "sys"
        adapter._acked_system_prompt = "sys"
        ctx = ContextManager(system_prompt="sys")

        _ = "".join([d async for d in adapter.stream_turn(context=ctx, user_text="step1", frame=None)])
        assert adapter.ws_history_summary()["last_output_item_ids"] == ["item_asst_1"]

        # Turn 2 fails before emitting output items -> previous turn's output must NOT be deleted!
        _ = "".join([d async for d in adapter.stream_turn(context=ctx, user_text="step2", frame=None)])
        assert adapter.last_telemetry.error == "response_failed"
        assert adapter.ws_history_summary()["last_output_item_ids"] == []
        assert await adapter.discard_last_output() == []
        assert [m for m in ws.sent if m.get("type") == "conversation.item.delete"] == []

    asyncio.run(_run())


def test_read_native_vad_turn_no_item_id_does_not_delete_previous_turn() -> None:
    """When native-VAD Turn 2 emits no item_id while Turn 1 is still in _ws_turn_items,
    discard_last_output() must be a no-op and leave Turn 1's output intact."""

    async def _run() -> None:
        ws = _ScriptedDashScopeWs([])
        adapter = QwenRealtimeAdapter(api_key="test-key", model="qwen3.8-omni-flash-realtime", max_hot_ws_turns=8)
        adapter._ws = ws
        adapter._system_prompt = "sys"
        adapter._acked_system_prompt = "sys"
        ctx = ContextManager(system_prompt="sys")

        def _prep() -> dict[str, Any]:
            return {
                "ws": ws,
                "window_enabled": True,
                "deleting": set(),
                "sent_snapshot_key": "",
                "sent_live_key": None,
                "sent_dialogue_key": None,
                "sent_ltm_key": None,
                "urgent_keys": frozenset(),
                "steering": False,
                "hydrated_recover": False,
            }

        # Turn 1: succeeds with item_vad_asst_1 recorded in _ws_turn_items.
        for ev in [
            {"type": "input_audio_buffer.committed", "item_id": "item_vad_audio_1"},
            {"type": "response.output_item.added", "item": {"id": "item_vad_asst_1"}},
            {"type": "response.text.delta", "delta": "inspect 500 500\n"},
            {
                "type": "response.done",
                "response": {"status": "completed", "output": [{"id": "item_vad_asst_1"}]},
            },
        ]:
            ws._inbox.append(json.dumps(ev))
        tel1 = await adapter.read_native_vad_turn(context=ctx, prep=_prep())
        assert tel1.raw_text == "inspect 500 500\n"
        assert adapter.ws_history_summary()["last_output_item_ids"] == ["item_vad_asst_1"]

        # Turn 2: emits NO item_ids at all -> _ws_turn_items still holds Turn 1 ONLY!
        for ev in [
            {"type": "response.text.delta", "delta": "think 空\n"},
            {"type": "response.done", "response": {"status": "completed", "output": []}},
        ]:
            ws._inbox.append(json.dumps(ev))
        tel2 = await adapter.read_native_vad_turn(context=ctx, prep=_prep())
        assert tel2.raw_text == "think 空\n"
        assert adapter.ws_history_summary()["last_output_item_ids"] == []
        assert await adapter.discard_last_output() == []
        assert [m for m in ws.sent if m.get("type") == "conversation.item.delete"] == []
        assert len(adapter._ws_turn_items) == 1
        assert adapter._ws_turn_items[0].output_item_ids == ["item_vad_asst_1"]

    asyncio.run(_run())


def test_discard_native_output_partial_failure_retire_pending_and_bounded_deleted_ids() -> None:
    """Regression (P1-4, P2-5):
    1) Partial failure inside discard_native_output must still prune already-sent IDs.
    2) retire_pending_items must clear _last_output_item_ids and track retired deletions.
    3) Early stream_turn prefix error must clear _last_output_item_ids before raising.
    4) _pending_deleted_ids must remain bounded (<= 256) on long-lived sockets.
    """

    async def _run() -> None:
        class _FailSecondDeleteWs(_ScriptedDashScopeWs):
            def __init__(self, batches: list[list[dict[str, Any]]]) -> None:
                super().__init__(batches)
                self.fail_on_delete_id: str | None = None

            async def send(self, raw: str | bytes) -> None:
                msg = json.loads(raw if isinstance(raw, str) else raw.decode("utf-8"))
                if msg.get("type") == "conversation.item.delete" and msg.get("item_id") == self.fail_on_delete_id:
                    raise RuntimeError("transient send failure")
                await super().send(raw)

        ws = _FailSecondDeleteWs(
            [
                [
                    {"type": "conversation.item.created", "item": {"id": "item_u1", "role": "user", "content": []}},
                    {"type": "response.output_item.added", "item": {"id": "item_out_1", "role": "assistant"}},
                    {"type": "response.output_item.added", "item": {"id": "item_out_2", "role": "assistant"}},
                    {"type": "response.text.delta", "delta": "click 100 100\n"},
                    {
                        "type": "response.done",
                        "response": {
                            "status": "completed",
                            "output": [{"id": "item_out_1"}, {"id": "item_out_2"}],
                        },
                    },
                ]
            ]
        )
        adapter = QwenRealtimeAdapter(api_key="test-key", model="qwen3.8-omni-flash-realtime", max_hot_ws_turns=8)
        adapter._ws = ws
        adapter._system_prompt = "sys"
        adapter._acked_system_prompt = "sys"
        ctx = ContextManager(system_prompt="sys")

        _ = "".join([d async for d in adapter.stream_turn(context=ctx, user_text="step1", frame=None)])
        assert adapter.ws_history_summary()["last_output_item_ids"] == ["item_out_1", "item_out_2"]

        # 1) Partial delete failure on item_out_2 still prunes item_out_1 from local state.
        ws.fail_on_delete_id = "item_out_2"
        with pytest.raises(RuntimeError, match="transient send failure"):
            await adapter.discard_last_output()
        assert adapter.ws_history_summary()["last_output_item_ids"] == ["item_out_2"]
        assert adapter._ws_turn_items[0].output_item_ids == ["item_out_2"]
        assert "item_out_1" in adapter._pending_deleted_ids

        # 2) retire_pending_items clears _last_output_item_ids and records pending deletions.
        ws.fail_on_delete_id = None
        ctx.retire_previous_items = True
        await adapter.retire_pending_items(ctx)
        assert adapter.ws_history_summary()["turn_count"] == 0
        assert adapter.ws_history_summary()["last_output_item_ids"] == []
        assert "item_out_2" in adapter._pending_deleted_ids

        # 3) Early stream_turn error clears _last_output_item_ids before raising.
        adapter._last_output_item_ids = ["stale_out"]
        with pytest.raises(ConnectionError, match="audio prefix retired"):
            async for _ in adapter.stream_turn(
                context=ctx, user_text="step2", frame=None, required_prefix_bytes=999
            ):
                pass
        assert adapter.ws_history_summary()["last_output_item_ids"] == []

        # 4) _pending_deleted_ids stays bounded at 256 entries.
        for i in range(300):
            adapter._remember_pending_deleted(f"del_{i}")
        assert len(adapter._pending_deleted_ids) == 256
        assert "del_0" not in adapter._pending_deleted_ids
        assert "del_299" in adapter._pending_deleted_ids

    asyncio.run(_run())


class _RetinaClientBridgeWS:
    def __init__(self, holder: list[Session | None]) -> None:
        self._holder = holder
        self.messages: list[dict[str, Any]] = []
        self.executed_lines: list[str] = []
        self._seq = 1

    async def send(self, raw: str | bytes) -> None:
        msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
        self.messages.append(msg)
        s = self._holder[0]
        assert s is not None
        if msg.get("type") == "frame.request":
            self._seq += 1
            seq = self._seq
            ts = s.clock.now() + 0.01
            img = _jpeg(992, 640, color=(210, 220, 230))
            req_crop = msg["data"].get("region")
            crop_region = (
                [float(v) for v in req_crop]
                if isinstance(req_crop, (list, tuple)) and len(req_crop) == 4
                else [400.0, 200.0, 500.0, 500.0]
            )
            meta: dict[str, Any] = {
                "seq": seq,
                "width": 992,
                "height": 640,
                "display": 1,
                "scale": 2,
                "region": [0, 0, 1470, 956],
                "crop_region": crop_region,
            }
            if msg["data"].get("inspect_id") is not None:
                meta["inspect_id"] = msg["data"]["inspect_id"]
            s.media(HEADER.pack(1, ts, seq) + img)
            await s.receive(
                json.dumps({"type": "media.frame.meta", "id": f"m_{seq}", "session": s.id, "ts": ts, "data": meta})
            )
        elif msg.get("type") == "computer.commands":
            results = []
            for item in msg["data"]["cmds"]:
                self.executed_lines.append(item["line"])
                results.append(
                    {"cmd_id": item["cmd_id"], "ok": True, "at": s.clock.now(), "observed": {"via": "hid-events"}}
                )
            await s.receive(json.dumps({"type": "computer.command.results", "data": {"results": results}}))
            self._seq += 1
            seq = self._seq
            ts = s.clock.now() + 0.02
            from io import BytesIO
            from PIL import Image, ImageDraw

            im = Image.new("RGB", (1120, 728), (230, 230, 230))
            ImageDraw.Draw(im).rectangle((680, 240, 780, 320), fill=(30, 140, 220))
            b = BytesIO()
            im.save(b, format="JPEG", quality=80)
            s.media(HEADER.pack(1, ts, seq) + b.getvalue())
            await s.receive(
                json.dumps(
                    {
                        "type": "media.frame.meta",
                        "id": f"m_{seq}",
                        "session": s.id,
                        "ts": ts,
                        "data": {
                            "seq": seq,
                            "width": 1120,
                            "height": 728,
                            "display": 1,
                            "scale": 2,
                            "region": [0, 0, 1470, 956],
                        },
                    }
                )
            )


def test_pre_click_roi_rolls_back_intercepted_assistant_output_and_keeps_proactive_inspect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        assert replay_root().is_relative_to(tmp_path)

        holder: list[Session | None] = [None]
        client_ws = _RetinaClientBridgeWS(holder)
        cfg = Config(stt="none", provider="fake:scripted", decider="local")
        session = Session(cfg, client_ws)
        holder[0] = session
        session.mode = "drive"
        session.modes.add("drive")
        session.capabilities.update({"live", "frame.inspect", "frame.inspect.region", "frame.inspect.id"})
        session.displays = {1: {"id": 1, "width_pt": 1470, "height_pt": 956, "scale": 2, "origin": [0, 0]}}
        session.active_display = 1

        dash_ws = _ScriptedDashScopeWs(
            [
                [
                    {"type": "conversation.item.created", "item": {"id": "item_u1", "role": "user", "content": []}},
                    {"type": "response.output_item.added", "item": {"id": "item_asst_s1", "role": "assistant"}},
                    {"type": "response.text.delta", "delta": "think 点1\nclick 650 550\n"},
                    {
                        "type": "response.done",
                        "response": {
                            "status": "completed",
                            "output": [{"id": "item_asst_s1", "role": "assistant"}],
                            "usage": {"input_tokens": 300, "output_tokens": 15},
                        },
                    },
                ],
                [
                    {"type": "conversation.item.created", "item": {"id": "item_u2", "role": "user", "content": []}},
                    {"type": "response.output_item.added", "item": {"id": "item_asst_s2", "role": "assistant"}},
                    {"type": "response.text.delta", "delta": "think 点1\nclick 500 500\n"},
                    {
                        "type": "response.done",
                        "response": {
                            "status": "completed",
                            "output": [{"id": "item_asst_s2", "role": "assistant"}],
                            "usage": {"input_tokens": 400, "output_tokens": 15},
                        },
                    },
                ],
                [
                    {"type": "conversation.item.created", "item": {"id": "item_u3", "role": "user", "content": []}},
                    {"type": "response.output_item.added", "item": {"id": "item_asst_s3", "role": "assistant"}},
                    {"type": "response.text.delta", "delta": "think 见1\ndone 已点击1。\n"},
                    {
                        "type": "response.done",
                        "response": {
                            "status": "completed",
                            "output": [{"id": "item_asst_s3", "role": "assistant"}],
                            "usage": {"input_tokens": 480, "output_tokens": 16},
                        },
                    },
                ],
            ]
        )
        adapter = QwenRealtimeAdapter(api_key="test-key", model="qwen3.8-omni-flash-realtime", max_hot_ws_turns=8)
        agent = QwenDirectLiveAgent(
            session,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=5,
            heartbeat_s=0.1,
            enable_roi_guard=False,
            record_replay=True,
        )
        session.live = agent
        base_prompt = agent._effective_base_prompt()
        adapter._ws = dash_ws
        adapter._system_prompt = base_prompt
        adapter._acked_system_prompt = base_prompt

        async def _noop_open(_prompt: str) -> None:
            return None

        adapter.open = _noop_open  # type: ignore[method-assign]
        await agent.start()

        session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1120, 728, color=(230, 230, 230)))
        await session.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": session.id,
                    "ts": 0.1,
                    "data": {
                        "seq": 1,
                        "width": 1120,
                        "height": 728,
                        "display": 1,
                        "scale": 2,
                        "region": [0, 0, 1470, 956],
                    },
                }
            )
        )

        await agent.run_text_once("点击计算器的1")
        await agent.close()

        assert len(client_ws.executed_lines) == 1

        delete_indices = [
            (i, m["item_id"]) for i, m in enumerate(dash_ws.sent) if m.get("type") == "conversation.item.delete"
        ]
        resp_create_indices = [i for i, m in enumerate(dash_ws.sent) if m.get("type") == "response.create"]
        assert [iid for _, iid in delete_indices] == ["item_asst_s1"]
        assert len(resp_create_indices) == 3
        assert resp_create_indices[0] < delete_indices[0][0] < resp_create_indices[1]

        snap = agent.context.live_snapshot(include_compacted=True, include_history_index=True)
        assert "[step 1]" not in snap
        assert "[step 2] click 650 550 -> dispatched_check_new_frame" in snap

        index_files = list(tmp_path.rglob("index.html"))
        assert index_files
        html = index_files[0].read_text(encoding="utf-8")
        raw = html.split('<script id="trace" type="application/json">', 1)[1].split("</script>", 1)[0]
        rows = json.loads(raw)["events"]
        end_rows = [r for r in rows if r.get("kind") == "model_end"]
        ctx_rows = [r for r in rows if r.get("kind") == "context"]
        assert end_rows[0].get("ws_rollback_ids") == ["item_asst_s1"]
        assert ctx_rows[1]["inspect_src"] == "pre_click_roi"
        assert ctx_rows[2]["inspect_src"] == "sticky_roi"
        assert ctx_rows[1]["ws_history"]["assistant_output_items"] == 0
        assert ctx_rows[1]["ws_history"]["last_output_item_ids"] == []

    asyncio.run(_run())


def test_proactive_model_inspect_is_not_rolled_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run() -> None:
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))

        holder: list[Session | None] = [None]
        client_ws = _RetinaClientBridgeWS(holder)
        cfg = Config(stt="none", provider="fake:scripted", decider="local")
        session = Session(cfg, client_ws)
        holder[0] = session
        session.mode = "drive"
        session.modes.add("drive")
        session.capabilities.update({"live", "frame.inspect", "frame.inspect.region", "frame.inspect.id"})
        session.displays = {1: {"id": 1, "width_pt": 1470, "height_pt": 956, "scale": 2, "origin": [0, 0]}}
        session.active_display = 1

        dash_ws = _ScriptedDashScopeWs(
            [
                [
                    {"type": "conversation.item.created", "item": {"id": "item_u1", "role": "user", "content": []}},
                    {"type": "response.output_item.added", "item": {"id": "item_asst_insp", "role": "assistant"}},
                    {"type": "response.text.delta", "delta": "think 聚计算器\ninspect 650 550\n"},
                    {
                        "type": "response.done",
                        "response": {
                            "status": "completed",
                            "output": [{"id": "item_asst_insp", "role": "assistant"}],
                            "usage": {"input_tokens": 300, "output_tokens": 15},
                        },
                    },
                ],
                [
                    {"type": "conversation.item.created", "item": {"id": "item_u2", "role": "user", "content": []}},
                    {"type": "response.output_item.added", "item": {"id": "item_asst_done", "role": "assistant"}},
                    {"type": "response.text.delta", "delta": "think 见0\ndone 已看到计算器。\n"},
                    {
                        "type": "response.done",
                        "response": {
                            "status": "completed",
                            "output": [{"id": "item_asst_done", "role": "assistant"}],
                            "usage": {"input_tokens": 380, "output_tokens": 15},
                        },
                    },
                ],
            ]
        )
        adapter = QwenRealtimeAdapter(api_key="test-key", model="qwen3.8-omni-flash-realtime", max_hot_ws_turns=8)
        agent = QwenDirectLiveAgent(
            session,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=4,
            heartbeat_s=0.1,
            enable_roi_guard=False,
        )
        session.live = agent
        base_prompt = agent._effective_base_prompt()
        adapter._ws = dash_ws
        adapter._system_prompt = base_prompt
        adapter._acked_system_prompt = base_prompt

        async def _noop_open(_prompt: str) -> None:
            return None

        adapter.open = _noop_open  # type: ignore[method-assign]
        await agent.start()

        session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1120, 728, color=(230, 230, 230)))
        await session.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": session.id,
                    "ts": 0.1,
                    "data": {
                        "seq": 1,
                        "width": 1120,
                        "height": 728,
                        "display": 1,
                        "scale": 2,
                        "region": [0, 0, 1470, 956],
                    },
                }
            )
        )

        await agent.run_text_once("看看计算器")
        await agent.close()

        assert len([m for m in dash_ws.sent if m.get("type") == "response.create"]) == 2
        assert [m for m in dash_ws.sent if m.get("type") == "conversation.item.delete"] == []

    asyncio.run(_run())
