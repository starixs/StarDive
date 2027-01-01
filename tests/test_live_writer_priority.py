"""The scheduling hint belongs to the storage worker alone and is optional."""

import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from freefall.live import worker_priority


@pytest.mark.parametrize("priority", [0x15, 0x19, 0x21])
def test_only_the_storage_thread_receives_the_utility_hint(monkeypatch, priority):
    calls = []

    def record(value, relative):
        calls.append((threading.get_ident(), value, relative))
        return 0

    api = SimpleNamespace(
        qos_class_self=Mock(return_value=priority), pthread_set_qos_class_self_np=Mock(side_effect=record)
    )
    monkeypatch.setattr(worker_priority.ctypes, "CDLL", lambda *_: api)
    with ThreadPoolExecutor(max_workers=1, initializer=worker_priority.configure_disk_worker) as pool:
        a = pool.submit(threading.get_ident).result(timeout=5)
        b = pool.submit(threading.get_ident).result(timeout=5)
    assert a == b != threading.get_ident()
    assert calls == [(a, 0x11, 0)]


@pytest.mark.parametrize("priority", [0, 0x09, 0x11, 1234])
def test_never_promote_background_or_unknown_priorities(monkeypatch, priority):
    api = SimpleNamespace(qos_class_self=Mock(return_value=priority), pthread_set_qos_class_self_np=Mock())
    monkeypatch.setattr(worker_priority.ctypes, "CDLL", lambda *_: api)
    worker_priority.configure_disk_worker()
    api.pthread_set_qos_class_self_np.assert_not_called()


@pytest.mark.parametrize("failure", [OSError(), AttributeError(), TypeError(), None])
def test_unsupported_host_or_refused_hint_still_executes_writes(monkeypatch, failure):
    api = SimpleNamespace(qos_class_self=Mock(return_value=0x21), pthread_set_qos_class_self_np=Mock(return_value=1))
    monkeypatch.setattr(worker_priority.ctypes, "CDLL", Mock(side_effect=failure, return_value=api))
    with ThreadPoolExecutor(max_workers=1, initializer=worker_priority.configure_disk_worker) as pool:
        assert pool.submit(lambda: "persisted").result(timeout=5) == "persisted"
