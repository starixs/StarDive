"""Event loop owned by the desktop brain's serve command."""

from __future__ import annotations

import asyncio
import select
import selectors
import sys
from collections.abc import Callable, Coroutine
from typing import Any, TypeVar

_T = TypeVar("_T")
_server_loop: Callable[[], asyncio.AbstractEventLoop] | None = None


if sys.platform == "darwin" and hasattr(selectors, "KqueueSelector"):

    class _ServerKqueue(selectors.KqueueSelector):
        """Keep kqueue for delivery and waits, including the thread-safe wakeup pipe."""

        _can_probe = True
        _interests: tuple[tuple[int, ...], tuple[int, ...]] | None = None

        def _reset_probe(self) -> None:
            # A descriptor above FD_SETSIZE must not force all future
            # connections onto empty kevent calls after it goes away.
            self._can_probe = True
            self._interests = None

        def register(self, fileobj, events, data=None):
            self._reset_probe()
            return super().register(fileobj, events, data)

        def unregister(self, fileobj):
            self._reset_probe()
            return super().unregister(fileobj)

        def modify(self, fileobj, events, data=None):
            self._reset_probe()
            return super().modify(fileobj, events, data)

        def close(self):
            self._reset_probe()
            super().close()

        def _subscriptions(self) -> tuple[tuple[int, ...], tuple[int, ...]]:
            # A level-triggered event can leave the kqueue descriptor readable
            # after asyncio has drained the wakeup socket. Check the actual
            # interests for the desktop server's small set of connections.
            entries = self.get_map()
            if entries is None or len(entries) > 16:
                # Bound the scan even for a large server. A stale notification
                # here costs an ordinary kevent, never a discarded event.
                return (self.fileno(),), ()
            reads, writes = [], []
            for key in entries.values():
                if key.events & selectors.EVENT_READ:
                    reads.append(key.fd)
                if key.events & selectors.EVENT_WRITE:
                    writes.append(key.fd)
            return tuple(reads), tuple(writes)

        def _pending(self) -> bool:
            # Only cache the bounded set of fd numbers, never readiness,
            # application callbacks or the socket objects themselves.
            if self._interests is None:
                self._interests = self._subscriptions()
            reads, writes = self._interests
            if not reads and not writes:
                return False
            readable, writable, _ = select.select(reads, writes, (), 0)
            return bool(readable or writable)

        def select(self, timeout: float | None = None) -> list[tuple[selectors.SelectorKey, int]]:
            # A zero-timeout kevent on an empty queue can deschedule the
            # event-loop thread for milliseconds on Darwin.
            if timeout == 0 and self._can_probe:
                try:
                    if not self._pending():
                        return []
                except (OSError, ValueError):
                    # For example a descriptor can exceed FD_SETSIZE.
                    # Stay on kqueue until the registrations change.
                    self._can_probe = False
            return super().select(timeout)

    def _make_server_loop() -> asyncio.AbstractEventLoop:
        loop = asyncio.SelectorEventLoop(_ServerKqueue())
        asyncio.set_event_loop(loop)
        return loop

    _server_loop = _make_server_loop


def run_server(coro: Coroutine[Any, Any, _T]) -> _T:
    """Never replace the process policy or an embedding application's running loop."""
    if _server_loop is None:
        return asyncio.run(coro)
    # Runner.__enter__ invokes the factory before Runner.run checks for
    # nesting. Reject early, as asyncio.run does, before installing a loop.
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise RuntimeError("run_server() cannot be called from a running event loop")

    try:
        with asyncio.Runner(loop_factory=_server_loop) as runner:
            return runner.run(coro)
    finally:
        # Runner only clears the current loop itself when it created it
        # without an explicit factory (including on Python 3.11).
        asyncio.set_event_loop(None)
