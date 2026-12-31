"""Mandatory wall-clock gate. The CI runner runs this module alone, without coverage instrumentation."""

from test_lane_c_readonly_and_memory import _exercise_25_frame_writes


def test_25_frame_encrypted_async_write_event_loop_jitter_under_2ms(tmp_path, monkeypatch):
    enqueue_max_ms, max_callback_jitter_ms = _exercise_25_frame_writes(tmp_path, monkeypatch)
    assert enqueue_max_ms < 2.0, f"synchronous enqueue step blocked event loop: {enqueue_max_ms:.3f} ms"
    assert max_callback_jitter_ms < 2.0, f"event-loop callback jitter exceeded 2 ms: {max_callback_jitter_ms:.3f} ms"
