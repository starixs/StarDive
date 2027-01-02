"""Closing a full recorder must not count as another input record."""

import asyncio
import json

import pytest

from freefall.stardive.flywheel import FlywheelRecorder


@pytest.mark.parametrize("capacity, extra", [(1, 0), (4, 0), (4, 3), (64, 0), (65, 0), (129, 2)])
def test_close_preserves_every_remaining_record(tmp_path, capacity, extra):
    async def run():
        rec = FlywheelRecorder(tmp_path, max_queue_size=capacity)
        for i in range(capacity + extra):
            rec.record_event("tick", {"i": i})
        assert rec.dropped_records == extra
        # No sleep or manual drain before close. Exercise the worker batch boundary.
        first, second = await asyncio.gather(rec.close(), rec.close())
        assert first == second
        assert first["dropped_records"] == extra
        assert first["events"] == capacity
        rows = rec.trajectory_path.read_text(encoding="utf-8").splitlines()
        assert [json.loads(row)["payload"]["i"] for row in rows] == list(range(extra, extra + capacity))

    asyncio.run(asyncio.wait_for(run(), timeout=5))


@pytest.mark.parametrize("size", [0, 1, 64, 65])
def test_last_batch_always_contains_one_close_marker(tmp_path, size):
    class Recording(FlywheelRecorder):
        def _write_batch(self, batch):
            # PrivateReplay uses the marker to finalize buffered audio.
            kinds.extend(item[0] for item in batch)
            super()._write_batch(batch)

    kinds = []

    async def run():
        rec = Recording(tmp_path, max_queue_size=max(1, size))
        rec.start()
        for _ in range(size):
            rec.record_audio(0.0, bytes(64))
        manifest = await rec.close()
        assert manifest["audio_bytes"] == size * 64
        assert kinds == ["audio"] * size + ["close"]

    asyncio.run(asyncio.wait_for(run(), timeout=5))
