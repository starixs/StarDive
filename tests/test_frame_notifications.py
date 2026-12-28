"""Frame delivery from both the server loop and the CLI capture thread."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

from freefall.capture.ring import FrameRing
from freefall.types import Frame


def test_default_wait_wakes_on_push_without_a_poll_timer(monkeypatch):
    async def no_poll(*args):
        pytest.fail("a frame should wake its reader without a polling sleep")

    async def run():
        ring = FrameRing()
        frame = Frame(b"", 1, 1, 1)
        reader = asyncio.create_task(ring.wait_first(60))
        asyncio.get_running_loop().call_soon(ring.push, frame)
        # A final scan at the reader's own deadline would mask a missed wakeup.
        assert await asyncio.wait_for(reader, 5) is frame
        assert await ring.wait_first(0) is frame

    monkeypatch.setattr(asyncio, "sleep", no_poll)
    asyncio.run(run())


def test_capture_thread_wakes_readers_and_each_rechecks_its_predicate():
    async def run():
        ring = FrameRing()
        seen = asyncio.Event()

        def changed(frame):
            seen.set()
            return frame.changed

        first = asyncio.create_task(ring.wait_first(60))
        change = asyncio.create_task(ring.wait_for(changed, 60))
        await asyncio.sleep(0)
        with ThreadPoolExecutor(max_workers=1) as worker:
            heartbeat = worker.submit(ring.push, Frame(b"", 1, 1, 1, changed=False))
            assert await asyncio.wait_for(first, 5) is heartbeat.result()
            await asyncio.wait_for(seen.wait(), 5)
            assert not change.done()
            new = worker.submit(ring.push, Frame(b"", 1, 1, 2))
            assert await asyncio.wait_for(change, 5) is new.result()
        assert ring.changes == 1

    asyncio.run(run())


def test_cancel_and_timeout_detach_waiters(monkeypatch):
    async def run():
        ring = FrameRing()
        assert await ring.wait_first(0.01) is None
        pending = asyncio.create_task(ring.wait_first())
        await asyncio.sleep(0)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert await ring.wait_first(0) is None
        with monkeypatch.context() as patch:
            patch.setattr(asyncio.get_running_loop(), "call_soon_threadsafe", lambda *_: pytest.fail("stale reader"))
            ring.push(Frame(b"", 1, 1, 1))

    asyncio.run(run())


def test_push_wakes_waiters_on_separate_event_loops():
    ring = FrameRing()
    ready = threading.Barrier(3, timeout=5)

    async def read():
        # The callback runs once wait_first has yielded to its event loop.
        asyncio.get_running_loop().call_soon(ready.wait)
        return await ring.wait_first()

    with ThreadPoolExecutor(max_workers=2) as worker:
        readers = [worker.submit(asyncio.run, read()) for _ in range(2)]
        ready.wait()
        frame = ring.push(Frame(b"", 1, 1, 1))
        assert all(reader.result() is frame for reader in readers)


@pytest.mark.parametrize("metadata", [False, True])
def test_one_deferred_wakeup_for_all_local_frame_readers(metadata):
    async def run():
        loop = asyncio.get_running_loop()
        ring = FrameRing()
        frame = Frame(b"", 1, 1, 1)
        if metadata:
            ring.push(frame)
        order = []

        async def read():
            result = await ring.wait_for(lambda f: not metadata or "captured" in f.meta, 60)
            order.append("read")
            return result

        readers = [asyncio.create_task(read()) for _ in range(4)]
        await asyncio.sleep(0)  # All readers have scanned the ring and registered.
        with patch.object(loop, "call_soon_threadsafe", wraps=loop.call_soon_threadsafe) as post:
            if metadata:
                frame.meta["captured"] = 1.0
                ring.notify()
            else:
                ring.push(frame)
            loop.call_soon(order.append, "queued")
            readers[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await readers[0]
            results = await asyncio.wait_for(asyncio.gather(*readers[1:]), 5)
            assert all(result is frame for result in results)
            assert order == ["queued", "read", "read", "read"]
            post.assert_called_once()

    asyncio.run(run())


def test_readers_rearm_once_for_metadata_without_spurious_wakeups():
    async def run():
        loop = asyncio.get_running_loop()
        ring = FrameRing()
        rescanned = asyncio.Event()
        seen = set()

        async def read(index):
            def matches(frame):
                if "captured" in frame.meta:
                    return True
                seen.add(index)
                if len(seen) == 4:
                    rescanned.set()
                return False

            return await ring.wait_for(matches, 60)

        readers = [asyncio.create_task(read(i)) for i in range(4)]
        await asyncio.sleep(0)
        with patch.object(loop, "call_soon_threadsafe", wraps=loop.call_soon_threadsafe) as post:
            frame = ring.push(Frame(b"", 1, 1, 1))
            await asyncio.wait_for(rescanned.wait(), 5)
            assert not any(reader.done() for reader in readers)
            post.assert_called_once()
            frame.meta["captured"] = 1.0
            ring.notify()
            ring.notify()  # No reader has re-registered between these calls.
            results = await asyncio.wait_for(asyncio.gather(*readers), 5)
            assert all(result is frame for result in results)
            assert post.call_count == 2
            assert not ring._waiters

    asyncio.run(run())


@pytest.mark.parametrize("from_loop", [False, True])
def test_one_cross_thread_notification_per_receiving_loop(from_loop):
    ring = FrameRing()
    ready = threading.Barrier(3, timeout=5)

    async def read():
        loop = asyncio.get_running_loop()
        readers = [asyncio.create_task(ring.wait_first(60)) for _ in range(4)]
        await asyncio.sleep(0)
        with patch.object(loop, "call_soon_threadsafe", wraps=loop.call_soon_threadsafe) as post:
            ready.wait()
            results = await asyncio.wait_for(asyncio.gather(*readers), 5)
            return results, post.call_count

    async def publish():
        return ring.push(Frame(b"", 1, 1, 1))

    with ThreadPoolExecutor(max_workers=2) as worker:
        groups = [worker.submit(asyncio.run, read()) for _ in range(2)]
        ready.wait()
        frame = asyncio.run(publish()) if from_loop else ring.push(Frame(b"", 1, 1, 1))
        for group in groups:
            results, count = group.result(timeout=10)
            assert all(result is frame for result in results)
            assert count == 1


def test_departing_readers_do_not_unsubscribe_their_peers():
    async def run():
        ring = FrameRing()
        loop = asyncio.get_running_loop()
        deadline = loop.create_future()

        async def short_read():
            async with asyncio.timeout(None) as limit:
                deadline.set_result(limit)
                await ring.wait_first(60)

        survivor = asyncio.create_task(ring.wait_first(60))
        cancelled = asyncio.create_task(ring.wait_first(60))
        expired = asyncio.create_task(short_read())
        limit = await deadline
        cancelled.cancel()
        limit.reschedule(loop.time())
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        with pytest.raises(TimeoutError):
            await expired
        assert not survivor.done()
        frame = ring.push(Frame(b"", 1, 1, 1))
        assert await asyncio.wait_for(survivor, 5) is frame
        assert not ring._waiters

    asyncio.run(run())


def test_removing_a_crop_frame_rearms_every_reader_once():
    async def run():
        loop = asyncio.get_running_loop()
        ring = FrameRing()
        kept = ring.push(Frame(b"screen", 1, 1, 1))
        crop = ring.push(Frame(b"crop", 1, 1, 2))
        scanned = set()
        waiting = asyncio.Event()

        async def read(index):
            def after_crop(frame):
                if frame is kept and ring.changes == 1:
                    scanned.add(index)
                    if len(scanned) == 4:
                        waiting.set()
                return frame.seq > crop.seq

            return await ring.wait_for(after_crop, 60)

        readers = [asyncio.create_task(read(i)) for i in range(4)]
        await asyncio.sleep(0)
        with patch.object(loop, "call_soon_threadsafe", wraps=loop.call_soon_threadsafe) as post:
            assert ring.pop_seq(99) is None
            post.assert_not_called()
            assert ring.pop_seq(crop.seq) is crop
            await asyncio.wait_for(waiting.wait(), 5)
            assert ring.seq == crop.seq and ring.last_changed_t == kept.t
            assert not any(t.done() for t in readers)
            post.assert_called_once()
            next_frame = ring.push(Frame(b"next", 1, 1, 3))
            results = await asyncio.wait_for(asyncio.gather(*readers), 5)
            assert all(f is next_frame for f in results)
            assert post.call_count == 2
            assert not ring._waiters

    asyncio.run(run())


def test_old_reader_cleanup_does_not_detach_the_next_frame():
    async def run():
        ring = FrameRing()
        first = asyncio.create_task(ring.wait_first(60))
        await asyncio.sleep(0)
        one = ring.push(Frame(b"", 1, 1, 1))
        # The first reader is queued but has not run its cleanup yet.
        second = asyncio.create_task(ring.wait_for(lambda frame: frame.seq == 2, 60))
        assert await asyncio.wait_for(first, 5) is one
        assert not second.done()
        two = ring.push(Frame(b"", 1, 1, 2))
        assert await asyncio.wait_for(second, 5) is two
        assert not ring._waiters

    asyncio.run(run())


@pytest.mark.parametrize("another_loop", [False, True])
def test_same_thread_does_not_imply_same_running_loop(another_loop):
    ring = FrameRing()
    owner = asyncio.new_event_loop()
    frame = Frame(b"", 1, 1, 1)

    async def publish():
        ring.push(frame)

    try:
        reader = owner.create_task(ring.wait_first(60))
        owner.run_until_complete(asyncio.sleep(0))
        with patch.object(owner, "call_soon_threadsafe", wraps=owner.call_soon_threadsafe) as post:
            if another_loop:
                asyncio.run(publish())
            else:
                ring.push(frame)
            post.assert_called_once()
        assert owner.run_until_complete(asyncio.wait_for(reader, 5)) is frame
    finally:
        owner.close()


def test_explicit_poll_rechecks_a_predicate_that_changes_without_a_push():
    async def run():
        ring = FrameRing()
        frame = ring.push(Frame(b"", 1, 1, 1))
        ready = asyncio.Event()
        asyncio.get_running_loop().call_soon(ready.set)
        assert await ring.wait_for(lambda _: ready.is_set(), timeout=1, poll=0.001) is frame

    asyncio.run(run())


def test_notify_wakes_a_reader_whose_frame_changed_in_place(monkeypatch):
    async def no_poll(*args):
        pytest.fail("an in-place update should wake its reader without a polling sleep")

    async def run():
        ring = FrameRing()
        frame = ring.push(Frame(b"", 1, 1, 1))
        scanned = asyncio.Event()

        def captured(f):
            scanned.set()
            return f.meta.get("captured") == 2.0

        reader = asyncio.create_task(ring.wait_for(captured, 60))
        await scanned.wait()
        assert not reader.done()
        frame.meta["captured"] = 2.0
        ring.notify()
        assert await asyncio.wait_for(reader, 5) is frame

    monkeypatch.setattr(asyncio, "sleep", no_poll)
    asyncio.run(run())
