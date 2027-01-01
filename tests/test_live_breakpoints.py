"""Tests for minimal breakpoint telemetry across QwenRealtimeAdapter and PrivateReplay."""

from __future__ import annotations

import json
from collections import deque
from pathlib import Path
from typing import Any

import pytest

from freefall.stardive.adapters.qwen_realtime import QwenRealtimeAdapter
from freefall.stardive.context import ContextManager
from freefall.stardive.private_replay import PrivateReplay


class _FakeWs:
    def __init__(self, responses: list[list[dict[str, Any]]]) -> None:
        self.sent: list[dict[str, Any]] = []
        self._batches = deque(responses)
        self._inbox: deque[str] = deque()

    async def send(self, raw: str | bytes) -> None:
        msg = json.loads(raw if isinstance(raw, str) else raw.decode("utf-8"))
        self.sent.append(msg)
        if msg.get("type") == "response.create" and self._batches:
            for ev in self._batches.popleft():
                self._inbox.append(json.dumps(ev))

    async def recv(self) -> str:
        if not self._inbox:
            raise AssertionError("FakeWs inbox exhausted")
        return self._inbox.popleft()

    async def close(self) -> None:
        pass


@pytest.mark.asyncio
async def test_qwen_realtime_ws_history_summary_separates_output_items_from_user_items() -> None:
    adapter = QwenRealtimeAdapter(api_key="test-key", model="qwen3.8-omni-flash-realtime", max_hot_ws_turns=6)
    fake_ws = _FakeWs(
        [
            [
                {"type": "input_audio_buffer.committed", "item_id": "item_audio_1"},
                {"type": "conversation.item.created", "item": {"id": "item_user_1", "role": "user", "content": []}},
                {"type": "response.output_item.added", "item": {"id": "item_asst_1", "role": "assistant"}},
                {"type": "response.text.delta", "delta": "click 520 651"},
                {
                    "type": "response.done",
                    "response": {
                        "status": "completed",
                        "output": [{"id": "item_asst_1", "role": "assistant"}],
                        "usage": {"input_tokens": 120, "output_tokens": 10},
                    },
                },
            ]
        ]
    )
    adapter._ws = fake_ws
    adapter._system_prompt = "sys"
    adapter._acked_system_prompt = "sys"
    ctx = ContextManager(system_prompt="sys")

    chunks = [
        delta
        async for delta in adapter.stream_turn(
            context=ctx,
            user_text="用计算器算15×18",
            frame=None,
            audio_pcm=b"\x01\x02" * 1600,
        )
    ]
    assert "".join(chunks) == "click 520 651"

    summary = adapter.ws_history_summary()
    assert summary["turn_count"] == 1
    assert summary["item_count"] == 3
    assert summary["assistant_output_items"] == 1
    assert summary["last_output_item_ids"] == ["item_asst_1"]
    assert "item_audio_1" not in summary["last_output_item_ids"]
    assert "item_user_1" not in summary["last_output_item_ids"]

    await adapter.discard_native_output({"item_asst_1"})
    after_discard = adapter.ws_history_summary()
    assert after_discard["assistant_output_items"] == 0
    assert after_discard["last_output_item_ids"] == []
    assert after_discard["item_count"] == 2
    assert after_discard["pruned_items"] == 1

    adapter._reset_socket_state()
    reset_summary = adapter.ws_history_summary()
    assert reset_summary["turn_count"] == 0
    assert reset_summary["last_output_item_ids"] == []


@pytest.mark.asyncio
async def test_qwen_realtime_read_native_vad_tracks_output_item_ids() -> None:
    adapter = QwenRealtimeAdapter(api_key="test-key", model="qwen3.8-omni-flash-realtime", max_hot_ws_turns=6)
    fake_ws = _FakeWs([])
    for ev in [
        {"type": "input_audio_buffer.committed", "item_id": "item_vad_audio"},
        {"type": "response.output_item.added", "item": {"id": "item_vad_asst"}},
        {"type": "response.text.delta", "delta": "click 100 200"},
        {
            "type": "response.done",
            "response": {
                "status": "completed",
                "output": [{"id": "item_vad_asst"}],
                "usage": {"input_tokens": 90, "output_tokens": 8},
            },
        },
    ]:
        fake_ws._inbox.append(json.dumps(ev))
    adapter._ws = fake_ws
    ctx = ContextManager(system_prompt="sys")
    out_ids: set[str] = set()
    prep = {
        "ws": fake_ws,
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

    tel = await adapter.read_native_vad_turn(context=ctx, prep=prep, output_ids=out_ids)
    assert tel.raw_text == "click 100 200"
    assert out_ids == {"item_vad_asst"}
    summary = adapter.ws_history_summary()
    assert summary["assistant_output_items"] == 1
    assert summary["last_output_item_ids"] == ["item_vad_asst"]


@pytest.mark.asyncio
async def test_private_replay_preserves_breakpoint_telemetry_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("freefall.stardive.private_replay.replay_root", lambda: tmp_path)
    rec = PrivateReplay(model="qwen3.8-omni-flash-realtime", mode="drive", capture="screen")
    rec.start()
    rec.detail(
        "context",
        mode="drive",
        tier="inspect",
        inspect_src="pre_click_roi",
        crop_region=[312.5, 180.0, 382.0, 560.0],
        ws_history={
            "turn_count": 1,
            "item_count": 3,
            "assistant_output_items": 1,
            "last_output_item_ids": ["item_asst_1"],
            "pruned_items": 0,
        },
    )
    rec.detail(
        "model_end",
        output="click 268 742",
        error="",
        ttft_ms=412.5,
        decode_ms=34.2,
        total_ms=446.7,
        input_tokens=120,
        output_tokens=10,
        audio_tokens=0,
        image_tokens=600,
        cached_tokens=80,
        cancelled=False,
    )
    await rec.close()

    index_files = list(tmp_path.rglob("index.html"))
    assert index_files
    html = index_files[0].read_text(encoding="utf-8")
    raw = html.split('<script id="trace" type="application/json">', 1)[1].split("</script>", 1)[0]
    rows = json.loads(raw)["events"]
    ctx_row = next(r for r in rows if r.get("kind") == "context")
    assert ctx_row["inspect_src"] == "pre_click_roi"
    assert ctx_row["crop_region"] == [312.5, 180.0, 382.0, 560.0]
    assert ctx_row["ws_history"]["last_output_item_ids"] == ["item_asst_1"]

    end_row = next(r for r in rows if r.get("kind") == "model_end")
    assert end_row["ttft_ms"] == 412.5
    assert end_row["decode_ms"] == 34.2
    assert end_row["total_ms"] == 446.7
