"""Time where a scheduled callback waited. These observations cannot change the wall-clock verdict."""

from __future__ import annotations

import gc
import time
from contextlib import contextmanager


class LoopWaits:
    """Observe the loop's existing poller without adding more scheduled work."""

    def __init__(self):
        self.polls = []
        self.collections = []
        self.available = False

    @contextmanager
    def observe(self, loop):
        # CPython's standard selector and proactor loops use this interface.
        # Other implementations may have no writable poll method.
        selector = getattr(loop, "_selector", None)
        poll = getattr(selector, "select", None)

        def record_poll(timeout=None):
            start = time.perf_counter()
            try:
                return poll(timeout)
            finally:
                self.polls.append((start, time.perf_counter(), timeout))

        def record_gc(phase, _info):
            if phase == "start":
                self.collections.append(time.perf_counter())

        installed = False
        if callable(poll) and hasattr(selector, "__dict__"):
            original = vars(selector).get("select")
            try:
                selector.select = record_poll
            except (AttributeError, TypeError):
                pass
            else:
                installed = self.available = True
        gc.callbacks.append(record_gc)
        try:
            yield
        finally:
            gc.callbacks.remove(record_gc)
            if installed:
                if original is None:
                    del selector.select
                else:
                    selector.select = original

    def describe(self, start, end):
        # Compute this only after measuring. Duration includes reacquiring
        # the interpreter and any time off CPU. It cannot identify a culprit.
        polls = [(b - a, delay) for a, b, delay in self.polls if start <= a <= b <= end]
        wall = f"{sum(dt for dt, _ in polls) * 1000:.3f}" if self.available else "na"
        zero = sum(delay == 0 for _, delay in polls)
        collections = sum(start <= t <= end for t in self.collections)
        return f"poll_ms={wall} polls={len(polls)} zero_timeout={zero} gc_starts={collections}"
