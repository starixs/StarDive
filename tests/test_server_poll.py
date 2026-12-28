"""A ready loop must still observe sockets, timers, cancellations and cross-thread input."""

import asyncio
import json
import select
import selectors
import socket
import sys

import pytest

from freefall import cli, raixis_auth, server
from freefall.config import Config


def run_cli(monkeypatch, serve):
    monkeypatch.setattr(server, "serve", serve)
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: True)
    monkeypatch.setattr(cli, "_config_from_args", lambda args: Config(decider="local", stt="off"))
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [])
    monkeypatch.delenv("FREEFALL_EXIT_WITH_APP", raising=False)
    assert cli.main(["serve", "--host", "127.0.0.1", "--port", "0"]) == 0


def test_buffered_state_reports_leave_room_for_ready_write_callbacks(tmp_path):
    """A WebSocket may have a whole read buffer ready without ever suspending."""
    from types import SimpleNamespace

    from freefall.server.event_loop import run_server

    hub = server.Hub(Config(data_dir=str(tmp_path), provider="fake", decider="fake", stt="off"))
    observed = []
    received = []

    class Buffered:
        request = SimpleNamespace(path="/v1/session")

        async def recv(self):
            return json.dumps({"type": "session.create", "data": {"mode": "drive"}})

        async def send(self, msg):
            assert json.loads(msg)["type"] not in ("computer.commands", "error")

        async def __aiter__(self):
            session = next(iter(hub.sessions))
            for number in range(1, 98):
                if number % 8 == 1:
                    asyncio.get_running_loop().call_soon(lambda: observed.append(len(received)))
                yield json.dumps({"type": "client.state", "data": {"pointer": {"x": number, "y": 1}}})
                received.append(session.state["pointer"]["x"])

    run_server(hub.websocket(Buffered()))
    assert not hub.sessions
    assert received == list(range(1, 98))
    # The iterator records each value only after receive() returns. A
    # callback in the middle of the eighth delivery therefore sees seven.
    assert len(observed) == 13
    assert all(i * 8 <= value < (i + 1) * 8 for i, value in enumerate(observed)), observed


def test_state_processing_budget_excludes_time_between_messages(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from freefall.server import session as session_module

    async def run():
        s = session_module.Session(Config(data_dir=str(tmp_path), provider="fake", decider="fake", stt="off"))
        # Three handlers take 100, 100 and 300 microseconds. The long
        # gaps between them are not time spent handling the reports.
        times = iter((0, 100_000, 10_000_000, 10_100_000, 20_000_000, 20_300_000))
        timesource = SimpleNamespace(**vars(session_module.time))
        timesource.perf_counter_ns = lambda: next(times)
        seen = []
        try:
            with monkeypatch.context() as patch:
                patch.setattr(session_module, "time", timesource)
                asyncio.get_running_loop().call_soon(lambda: seen.append(s.state["pointer"]["x"]))
                for x in (1, 2, 3):
                    await s.receive(json.dumps({"type": "client.state", "data": {"pointer": {"x": x, "y": 1}}}))
                assert seen == [3]
        finally:
            await s.close()

    asyncio.run(run())


def test_state_burst_does_not_split_adjacent_confirmation_stop_and_revoke(tmp_path, monkeypatch):
    from freefall.server.session import Session

    async def run():
        session = Session(Config(data_dir=str(tmp_path), provider="fake", decider="fake", stt="off"))
        events = []

        original_stop = session.stop

        async def stop(notify=True):
            if not notify:
                return await original_stop(False)
            events.append("stop")

        def revoke(text, *, enabled, clear):
            assert enabled is False and clear is True
            events.append("revoke")

        monkeypatch.setattr(session, "stop", stop)
        monkeypatch.setattr(session, "set_memory", revoke)
        reply = session.pending["confirm"] = asyncio.get_running_loop().create_future()
        reply.add_done_callback(lambda _: events.append("resume"))

        async def receive(kind, **data):
            await session.receive(json.dumps({"type": kind, "data": data}))

        try:
            for _ in range(7):
                await receive("client.state", held=[])
            await receive("confirm.reply", confirm_id="confirm", approved=True)
            await receive("client.state", held=[])
            await receive("computer.input.nack", scope="input")
            await receive("memory.set", enabled=False, clear=True)
            assert reply.result() is True
            await asyncio.sleep(0)
            assert events == ["stop", "revoke", "resume"]
        finally:
            session.pending.clear()
            await session.close()

    asyncio.run(run())


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS kqueue scheduling")
def test_brain_does_not_enter_an_empty_kevent_when_callbacks_are_ready(monkeypatch):
    calls = []
    original = selectors.KqueueSelector.select

    def record(selector, timeout=None):
        events = original(selector, timeout)
        calls.append((timeout, len(events)))
        return events

    async def listen(*args, **kwargs):
        calls.clear()
        for _ in range(25):
            await asyncio.sleep(0)
        assert not calls, "an empty zero-timeout kevent can deschedule the macOS event-loop thread"

    monkeypatch.setattr(selectors.KqueueSelector, "select", record)
    run_cli(monkeypatch, listen)
    # An unrelated embedding application still owns its default selector.
    calls.clear()
    asyncio.run(asyncio.sleep(0))
    assert (0, 0) in calls


def test_brain_observes_ready_io_workers_and_timers_under_continuous_work(monkeypatch):
    async def listen(*args, **kwargs):
        loop = asyncio.get_running_loop()
        reader, writer = socket.socketpair()
        results = []
        reader.setblocking(False)
        writer.setblocking(False)
        try:
            for i in range(64):
                received = loop.create_future()
                job = loop.create_future()
                timer = loop.create_future()
                loop.call_later(0, timer.set_result, i)
                assert writer.send(bytes([i])) == 1
                loop.call_soon(received.set_result, i)
                worker = loop.run_in_executor(None, loop.call_soon_threadsafe, job.set_result, i)
                async with asyncio.timeout(2):
                    assert await received == await job == await timer == i
                    await worker
                    assert await loop.sock_recv(reader, 1) == bytes([i])
                results.append(i)
            writer.shutdown(socket.SHUT_WR)
            assert await loop.sock_recv(reader, 1) == b""
            assert results == list(range(64))
        finally:
            reader.close()
            writer.close()

    run_cli(monkeypatch, listen)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS kqueue scheduling")
def test_nonblocking_probe_preserves_read_write_eof_and_rearm():
    from freefall.server.event_loop import _ServerKqueue

    read, write = selectors.EVENT_READ, selectors.EVENT_WRITE
    source, peer = socket.socketpair()
    with source, peer, _ServerKqueue() as poll, selectors.KqueueSelector() as reference:
        key = poll.register(source, read, "input")
        assert poll.select(0) == []
        peer.sendall(b"ab")
        assert poll.select(0) == [(key, read)]
        assert source.recv(1) == b"a"
        assert poll.select(0) == [(key, read)]
        key = poll.modify(source, read | write, "both")
        reference.register(source, read | write, "both")
        # CPython can return the read and write filters as separate pairs.
        # Preserve the actual platform's delivery, including multiplicity.
        events = poll.select(0)
        assert sorted(events, key=lambda pair: pair[1]) == sorted(reference.select(0), key=lambda pair: pair[1])
        assert sum(mask for handle, mask in events if handle == key) == read | write
        assert source.recv(1) == b"b"
        assert poll.select(0) == [(key, write)]
        poll.unregister(source)
        assert poll.select(0) == []
        key = poll.register(source, read, "eof")
        peer.shutdown(socket.SHUT_WR)
        assert poll.select(0) == [(key, read)]
        assert source.recv(1) == b""


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS kqueue scheduling")
def test_drained_wakeup_socket_does_not_trigger_a_second_empty_kevent(monkeypatch):
    from freefall.server.event_loop import _ServerKqueue

    calls = []
    original = selectors.KqueueSelector.select

    def record(selector, timeout=None):
        events = original(selector, timeout)
        calls.append((timeout, len(events)))
        return events

    monkeypatch.setattr(selectors.KqueueSelector, "select", record)
    source, peer = socket.socketpair()
    with source, peer, _ServerKqueue() as poll:
        key = poll.register(source, selectors.EVENT_READ)
        for number in range(16):
            peer.sendall(bytes([number]))
            assert poll.select(0) == [(key, selectors.EVENT_READ)]
            assert source.recv(1) == bytes([number])
            assert poll.select(0) == []
        assert calls == [(0, 1)] * 16


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS kqueue scheduling")
@pytest.mark.parametrize("error", [ValueError, OSError])
@pytest.mark.parametrize("extra_readers", [0, 16])
def test_probe_is_not_used_for_waits_and_failure_never_hides_input(monkeypatch, error, extra_readers):
    from contextlib import ExitStack

    from freefall.server.event_loop import _ServerKqueue

    attempts = []

    def unsupported(r, w, x, deadline):
        attempts.append((tuple(r), tuple(w), tuple(x), deadline))
        raise error("unavailable")

    source, peer = socket.socketpair()
    with source, peer, ExitStack() as stack, _ServerKqueue() as poll:
        key = poll.register(source, selectors.EVENT_READ)
        for _ in range(extra_readers):
            reader, writer = socket.socketpair()
            stack.enter_context(reader)
            stack.enter_context(writer)
            poll.register(reader, selectors.EVENT_READ)
        monkeypatch.setattr(select, "select", unsupported)
        peer.sendall(b"x")
        for timeout in (None, 0.25):
            assert poll.select(timeout) == [(key, selectors.EVENT_READ)]
        assert not attempts
        for _ in range(2):
            assert poll.select(0) == [(key, selectors.EVENT_READ)]
        expected = poll.fileno() if extra_readers else source.fileno()
        assert attempts == [((expected,), (), (), 0)]


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS kqueue scheduling")
def test_busy_callback_queue_still_delivers_socket_input_and_cancellation():
    from freefall.server.event_loop import run_server

    async def busy():
        loop = asyncio.get_running_loop()
        tick_count = 0
        ready = loop.create_future()
        reader, writer = socket.socketpair()

        def receive():
            loop.remove_reader(reader)
            ready.set_result(reader.recv(1))

        def tick():
            nonlocal tick_count
            tick_count += 1
            if tick_count == 10:
                writer.sendall(b"!")
            if not ready.done():
                loop.call_soon(tick)

        try:
            loop.add_reader(reader, receive)
            loop.call_soon(tick)
            async with asyncio.timeout(2):
                assert await ready == b"!"
                parked = asyncio.create_task(asyncio.sleep(60))
                await asyncio.sleep(0)
                loop.call_soon(parked.cancel)
                with pytest.raises(asyncio.CancelledError):
                    await parked
            return tick_count, loop
        finally:
            loop.remove_reader(reader)
            reader.close()
            writer.close()

    count, closed = run_server(busy())
    assert 10 <= count <= 12
    assert closed.is_closed()


def test_ordinary_runner_fallback_and_exception_cleanup(monkeypatch):
    from freefall.server import event_loop

    seen = []

    async def fail():
        seen.append(asyncio.get_running_loop())
        raise RuntimeError("synthetic serve error")

    with pytest.raises(RuntimeError, match="synthetic serve error"):
        event_loop.run_server(fail())
    monkeypatch.setattr(event_loop, "_server_loop", None)
    with pytest.raises(RuntimeError, match="synthetic serve error"):
        event_loop.run_server(fail())
    assert len(seen) == 2 and all(loop.is_closed() for loop in seen)


def test_nested_server_start_cannot_replace_an_embedding_loop(monkeypatch):
    from freefall.server.event_loop import run_server

    async def embedding():
        current = asyncio.get_running_loop()
        changed = []
        original = asyncio.set_event_loop

        def track(loop):
            changed.append(loop)
            original(loop)

        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "set_event_loop", track)
            nested = asyncio.sleep(0)
            try:
                with pytest.raises(RuntimeError, match="running event loop"):
                    run_server(nested)
            finally:
                nested.close()
        assert changed == []
        assert asyncio.get_running_loop() is current
        await asyncio.sleep(0)

    asyncio.run(embedding())


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS kqueue scheduling")
def test_bursts_and_registration_changes_match_the_standard_selector():
    from contextlib import ExitStack

    from freefall.server.event_loop import _ServerKqueue

    read, write = selectors.EVENT_READ, selectors.EVENT_WRITE
    with ExitStack() as stack, selectors.KqueueSelector() as reference, _ServerKqueue() as poll:
        pairs = [socket.socketpair() for _ in range(24)]
        for index, (source, peer) in enumerate(pairs):
            stack.enter_context(source)
            stack.enter_context(peer)
            for selector in (reference, poll):
                selector.register(source, read, index)

        def snapshot(selector):
            return sorted((key.fd, key.data, mask) for key, mask in selector.select(0))

        for turn in range(32):
            for index, (source, peer) in enumerate(pairs):
                if (index + turn) % 3:
                    peer.sendall(bytes([turn]))
                for selector in (reference, poll):
                    selector.modify(source, read | write if (index + turn) % 2 else read, (turn, index))
            assert snapshot(poll) == snapshot(reference)
            for index, (source, _) in enumerate(pairs):
                if (index + turn) % 3:
                    assert source.recv(1) == bytes([turn])
                for selector in (reference, poll):
                    selector.unregister(source)
                    selector.register(source, read, index)
            assert snapshot(poll) == snapshot(reference) == []
        for _, peer in pairs:
            peer.shutdown(socket.SHUT_WR)
        ready = snapshot(poll)
        assert len(ready) == len(pairs)
        assert ready == snapshot(reference)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS kqueue scheduling")
def test_failed_probe_recovers_after_the_problem_descriptor_is_retired(monkeypatch):
    from freefall.server.event_loop import _ServerKqueue

    with _ServerKqueue() as poll:
        source, peer = socket.socketpair()
        extra, remote = socket.socketpair()
        with source, peer, extra, remote:
            original = select.select
            attempts = []

            def checked(reads, writes, errors, timeout):
                attempts.append(tuple(reads))
                if extra.fileno() in reads:
                    raise ValueError("descriptor outside select range")
                return original(reads, writes, errors, timeout)

            monkeypatch.setattr(select, "select", checked)
            key = poll.register(source, selectors.EVENT_READ)
            poll.register(extra, selectors.EVENT_READ)
            peer.sendall(b"!")
            for _ in range(2):
                assert poll.select(0) == [(key, selectors.EVENT_READ)]
            assert source.recv(1) == b"!"
            assert len(attempts) == 1
            poll.unregister(extra)
            assert poll.select(0) == []
            assert attempts[-1] == (source.fileno(),)
            assert len(attempts) == 2
            peer.sendall(b"?")
            assert poll.select(0) == [(key, selectors.EVENT_READ)]
            assert source.recv(1) == b"?"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS kqueue scheduling")
def test_unchanged_subscriptions_are_reused_but_readiness_is_always_fresh(monkeypatch):
    from freefall.server.event_loop import _ServerKqueue

    with _ServerKqueue() as poll:
        source, peer = socket.socketpair()
        with source, peer:
            key = poll.register(source, selectors.EVENT_READ)
            snapshots = 0
            original = poll.get_map

            def interests():
                nonlocal snapshots
                snapshots += 1
                return original()

            monkeypatch.setattr(poll, "get_map", interests)
            for i in range(25):
                assert poll.select(0) == []
                peer.sendall(bytes([i]))
                assert poll.select(0) == [(key, selectors.EVENT_READ)]
                assert source.recv(1) == bytes([i])
            assert snapshots <= 1
            key = poll.modify(source, selectors.EVENT_WRITE, "next")
            assert poll.select(0) == [(key, selectors.EVENT_WRITE)]
            key = poll.modify(source, selectors.EVENT_READ, "again")
            assert not poll.select(0)
            peer.shutdown(socket.SHUT_WR)
            assert poll.select(0) == [(key, selectors.EVENT_READ)]
            assert source.recv(1) == b""
