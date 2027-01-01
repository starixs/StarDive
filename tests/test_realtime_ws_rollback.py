"""Tests for Breakpoint 2: WS assistant-output rollback on pre_click_roi interception."""

from __future__ import annotations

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


@pytest.mark.asyncio
async def test_discard_last_output_deletes_only_assistant_item_and_tolerates_item_not_found() -> None:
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
            meta: dict[str, Any] = {
                "seq": seq,
                "width": 992,
                "height": 640,
                "display": 1,
                "scale": 2,
                "region": [0, 0, 1470, 956],
                "crop_region": [400.0, 200.0, 500.0, 500.0],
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
            s.media(HEADER.pack(1, ts, seq) + _jpeg(1120, 728, color=(140, 160, 180)))
            await s.receive(
                json.dumps(
                    {
                        "type": "media.frame.meta",
                        "id": f"m_{seq}",
                        "session": s.id,
                        "ts": ts,
                        "data": {"seq": seq, "width": 1120, "height": 728, "display": 1, "scale": 2},
                    }
                )
            )


@pytest.mark.asyncio
async def test_pre_click_roi_rolls_back_intercepted_assistant_output_and_keeps_proactive_inspect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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

    # Step 1 emits click on downscaled Retina cruise -> intercepted by pre_click_roi -> MUST delete item_asst_s1!
    # Step 2 emits click in L1 ROI -> executes directly -> MUST NOT delete item_asst_s2!
    # Step 3 emits done -> finishes cleanly.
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

    # Avoid dialing remote endpoint during agent.start()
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
                "data": {"seq": 1, "width": 1120, "height": 728, "display": 1, "scale": 2},
            }
        )
    )

    await agent.run_text_once("点击计算器的1")
    await agent.close()

    # Exactly ONE click dispatched (from Step 2 in L1 ROI; Step 1 blind click was intercepted).
    assert len(client_ws.executed_lines) == 1

    # Step 1's intercepted assistant output `item_asst_s1` MUST be deleted BEFORE Step 2's response.create!
    delete_indices = [
        (i, m["item_id"]) for i, m in enumerate(dash_ws.sent) if m.get("type") == "conversation.item.delete"
    ]
    resp_create_indices = [i for i, m in enumerate(dash_ws.sent) if m.get("type") == "response.create"]
    assert [iid for _, iid in delete_indices] == ["item_asst_s1"]
    assert len(resp_create_indices) == 3
    assert resp_create_indices[0] < delete_indices[0][0] < resp_create_indices[1]

    # Local context history/recovery snapshot must NOT retain a fake executed `click 650 550` on Step 1.
    snap = agent.context.live_snapshot(include_compacted=True, include_history_index=True)
    assert "click 650 550" not in snap

    # PrivateReplay breakpoint telemetry proves rollback happened on Step 1 and Step 2 entered with 0 assistant items!
    index_files = list(tmp_path.rglob("index.html"))
    assert index_files
    html = index_files[0].read_text(encoding="utf-8")
    raw = html.split('<script id="trace" type="application/json">', 1)[1].split("</script>", 1)[0]
    rows = json.loads(raw)["events"]
    end_rows = [r for r in rows if r.get("kind") == "model_end"]
    ctx_rows = [r for r in rows if r.get("kind") == "context"]
    assert end_rows[0].get("ws_rollback_ids") == ["item_asst_s1"]
    assert ctx_rows[1]["ws_history"]["assistant_output_items"] == 0
    assert ctx_rows[1]["ws_history"]["last_output_item_ids"] == []


@pytest.mark.asyncio
async def test_proactive_model_inspect_is_not_rolled_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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
                "data": {"seq": 1, "width": 1120, "height": 728, "display": 1, "scale": 2},
            }
        )
    )

    await agent.run_text_once("看看计算器")
    await agent.close()

    # Model-initiated `inspect` is legitimate and MUST NOT be rolled back.
    assert len([m for m in dash_ws.sent if m.get("type") == "response.create"]) == 2
    assert [m for m in dash_ws.sent if m.get("type") == "conversation.item.delete"] == []
