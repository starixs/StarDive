"""Offline tests for per-step Raixis retry idempotency headers and stable turn numbers."""

from __future__ import annotations

import asyncio
from io import BytesIO
import threading
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from freefall import raixis_auth
from freefall.act.executor import Executor
from freefall.act.quartz import RecordingBackend
from freefall.brain import Brain, BrainConfig
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.providers.base import ProviderError
from freefall.providers.raixis import RaixisProvider, step_request_context
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.types import DisplayGeometry, Frame

DISPLAY = DisplayGeometry(1, 0, 0, 1280, 800, 2.0)


def _blank_jpeg() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (320, 200), (240, 240, 240)).save(buf, format="JPEG", quality=70)
    return buf.getvalue()


def test_raixis_step_context_keeps_same_turn_and_idempotency_key_across_retries(monkeypatch):
    monkeypatch.setenv("RAIXIS_ACCESS_TOKEN", "tok-test-123")
    seen_headers: list[dict[str, str]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(
            {
                "session": request.headers.get("X-SeedDive-Session-Id", ""),
                "turn": request.headers.get("X-SeedDive-Turn", ""),
                "req_id": request.headers.get("X-SeedDive-Request-Id", ""),
                "idem": request.headers.get("Idempotency-Key", ""),
                "attempt": request.headers.get("X-SeedDive-Attempt", ""),
            }
        )
        body = (
            'data: {"type":"response.output_text.delta","delta":"done ok"}\n\n'
            'data: {"type":"response.completed","response":{"status":"completed"}}\n\n'
        ).encode("utf-8")
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    transport = httpx.MockTransport(_handler)
    orig_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: orig_client(transport=transport))

    provider = RaixisProvider("doubao-seed-2-2-turbo", Config())

    async def _run():
        with step_request_context("req-step-aaaa1111bbbb2222", attempt=0):
            _ = [c async for c in provider.responses([{"role": "user", "content": "hi"}], 64)]
        with step_request_context("req-step-aaaa1111bbbb2222", attempt=1):
            _ = [c async for c in provider.responses([{"role": "user", "content": "hi"}], 64)]
        with step_request_context("req-step-cccc3333dddd4444", attempt=0):
            _ = [c async for c in provider.responses([{"role": "user", "content": "next"}], 64)]

    asyncio.run(_run())

    assert len(seen_headers) == 3
    # Same step retry reuses exact session_id, turn=0, request_id, Idempotency-Key; attempt increments 0 -> 1.
    assert seen_headers[0]["session"] == seen_headers[1]["session"]
    assert seen_headers[0]["turn"] == "0"
    assert seen_headers[1]["turn"] == "0"
    assert seen_headers[0]["req_id"] == "req-step-aaaa1111bbbb2222"
    assert seen_headers[1]["req_id"] == "req-step-aaaa1111bbbb2222"
    assert seen_headers[0]["idem"] == "req-step-aaaa1111bbbb2222"
    assert seen_headers[1]["idem"] == "req-step-aaaa1111bbbb2222"
    assert seen_headers[0]["attempt"] == "0"
    assert seen_headers[1]["attempt"] == "1"
    # Next step advances turn=1 with a new idempotency key.
    assert seen_headers[2]["turn"] == "1"
    assert seen_headers[2]["req_id"] == "req-step-cccc3333dddd4444"
    assert seen_headers[2]["attempt"] == "0"


def test_brain_blip_timeout_retry_preserves_raixis_idempotency_key_and_turn(monkeypatch):
    monkeypatch.setenv("RAIXIS_ACCESS_TOKEN", "tok-test-456")
    seen_headers: list[dict[str, str]] = []
    calls = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        seen_headers.append(
            {
                "session": request.headers.get("X-SeedDive-Session-Id", ""),
                "turn": request.headers.get("X-SeedDive-Turn", ""),
                "req_id": request.headers.get("X-SeedDive-Request-Id", ""),
                "idem": request.headers.get("Idempotency-Key", ""),
                "attempt": request.headers.get("X-SeedDive-Attempt", ""),
            }
        )
        if calls == 1:
            raise httpx.ReadTimeout("simulated 15s read timeout")
        body = (
            'data: {"type":"response.output_text.delta","delta":"done \\"finished\\""}\n\n'
            'data: {"type":"response.completed","response":{"status":"completed"}}\n\n'
        ).encode("utf-8")
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    transport = httpx.MockTransport(_handler)
    orig_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: orig_client(transport=transport))
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: True)

    cfg = Config(provider="raixis:doubao-seed-2-2-turbo", max_turns=2)
    provider = RaixisProvider("doubao-seed-2-2-turbo", cfg)
    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(_blank_jpeg(), 320, 200, clock.now(), display=DISPLAY))
    decider = FakeDecider({"risk": 0, "step_done": 0.9})
    ks = KillSwitch()
    brain = Brain(
        provider=provider,
        decider=decider,
        ring=ring,
        executor=Executor(RecordingBackend(), clock, ks),
        gate=SafetyGate(decider),
        clock=clock,
        killswitch=ks,
        config=BrainConfig(max_turns=2, app_response_timeout_s=0.01),
        printer=lambda msg: None,
    )

    async def _fast_sleep(_delay: float) -> None:
        return None

    brain._blip_sleep = _fast_sleep  # type: ignore[method-assign]

    res = asyncio.run(brain.run("check screen"))
    assert res.status == "done"
    assert len(seen_headers) == 2
    assert seen_headers[0]["session"] == seen_headers[1]["session"]
    assert seen_headers[0]["turn"] == seen_headers[1]["turn"] == "0"
    assert seen_headers[0]["req_id"] == seen_headers[1]["req_id"]
    assert len(seen_headers[0]["req_id"]) == 32
    assert seen_headers[0]["idem"] == seen_headers[1]["idem"] == seen_headers[0]["req_id"]
    assert seen_headers[0]["attempt"] == "0"
    assert seen_headers[1]["attempt"] == "1"


def test_raixis_401_refresh_retry_increments_attempt_and_keeps_idempotency_headers(monkeypatch):
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(raixis_auth, "get_access_token", lambda: "tok-expired-001")
    refreshed_calls: list[str] = []

    def _refresh(*, failed_access_token: str | None = None):
        refreshed_calls.append(failed_access_token or "")
        return SimpleNamespace(access_token=f"tok-fresh-{len(refreshed_calls):03d}")

    monkeypatch.setattr(raixis_auth, "refresh_saved_session", _refresh)

    seen: list[dict[str, str]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization", "")
        seen.append(
            {
                "auth": auth,
                "session": request.headers.get("X-SeedDive-Session-Id", ""),
                "turn": request.headers.get("X-SeedDive-Turn", ""),
                "req_id": request.headers.get("X-SeedDive-Request-Id", ""),
                "idem": request.headers.get("Idempotency-Key", ""),
                "attempt": request.headers.get("X-SeedDive-Attempt", ""),
            }
        )
        if auth == "Bearer tok-expired-001":
            return httpx.Response(401, json={"error": "token_expired"})
        body = (
            'data: {"type":"response.output_text.delta","delta":"done ok"}\n\n'
            'data: {"type":"response.completed","response":{"status":"completed"}}\n\n'
        ).encode("utf-8")
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    transport = httpx.MockTransport(_handler)
    orig_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: orig_client(transport=transport))

    provider = RaixisProvider("doubao-seed-2-2-turbo", Config())

    async def _run():
        # 1) Inside step_request_context(attempt=0): 401 refresh must send attempt 0 -> 1.
        with step_request_context("req-auth-401-a", attempt=0):
            _ = [c async for c in provider.responses([{"role": "user", "content": "hi"}], 64)]
        # 2) Outside step_request_context: 401 refresh must still send attempt 0 -> 1 with same request_id & turn.
        _ = [c async for c in provider.responses([{"role": "user", "content": "hi2"}], 64)]
        # 3) Inside step_request_context(attempt=2): 401 refresh must send attempt 2 -> 3.
        with step_request_context("req-auth-401-b", attempt=2):
            _ = [c async for c in provider.responses([{"role": "user", "content": "hi3"}], 64)]

    asyncio.run(_run())

    assert len(seen) == 6
    assert len(refreshed_calls) == 3

    # Case 1
    assert seen[0]["session"] == seen[1]["session"]
    assert seen[0]["turn"] == seen[1]["turn"] == "0"
    assert seen[0]["req_id"] == seen[1]["req_id"] == "req-auth-401-a"
    assert seen[0]["idem"] == seen[1]["idem"] == "req-auth-401-a"
    assert seen[0]["attempt"] == "0"
    assert seen[1]["attempt"] == "1"

    # Case 2 (no step_request_context)
    assert seen[2]["session"] == seen[3]["session"]
    assert seen[2]["turn"] == seen[3]["turn"] == "1"
    assert seen[2]["req_id"] == seen[3]["req_id"]
    assert len(seen[2]["req_id"]) == 32
    assert seen[2]["idem"] == seen[3]["idem"] == seen[2]["req_id"]
    assert seen[2]["attempt"] == "0"
    assert seen[3]["attempt"] == "1"

    # Case 3 (non-zero starting attempt)
    assert seen[4]["session"] == seen[5]["session"]
    assert seen[4]["turn"] == seen[5]["turn"] == "2"
    assert seen[4]["req_id"] == seen[5]["req_id"] == "req-auth-401-b"
    assert seen[4]["idem"] == seen[5]["idem"] == "req-auth-401-b"
    assert seen[4]["attempt"] == "2"
    assert seen[5]["attempt"] == "3"


def test_raixis_401_refresh_then_outer_retry_keeps_attempt_monotonic(monkeypatch):
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)
    tokens = iter(["tok-stale", "tok-fresh"])
    monkeypatch.setattr(raixis_auth, "get_access_token", lambda: next(tokens))
    monkeypatch.setattr(
        raixis_auth,
        "refresh_saved_session",
        lambda *, failed_access_token=None: SimpleNamespace(access_token="tok-fresh"),
    )

    seen: list[dict[str, str]] = []
    call_idx = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        seen.append(
            {
                "session": request.headers.get("X-SeedDive-Session-Id", ""),
                "turn": request.headers.get("X-SeedDive-Turn", ""),
                "req_id": request.headers.get("X-SeedDive-Request-Id", ""),
                "idem": request.headers.get("Idempotency-Key", ""),
                "attempt": request.headers.get("X-SeedDive-Attempt", ""),
            }
        )
        if call_idx == 1:
            return httpx.Response(401, json={"error": "token_expired"})
        if call_idx == 2:
            raise httpx.ReadTimeout("simulated timeout right after 401 refresh")
        body = (
            'data: {"type":"response.output_text.delta","delta":"done ok"}\n\n'
            'data: {"type":"response.completed","response":{"status":"completed"}}\n\n'
        ).encode("utf-8")
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    transport = httpx.MockTransport(_handler)
    orig_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: orig_client(transport=transport))

    provider = RaixisProvider("doubao-seed-2-2-turbo", Config())

    async def _run():
        with pytest.raises(ProviderError):
            with step_request_context("req-401-then-timeout", attempt=0):
                _ = [c async for c in provider.responses([{"role": "user", "content": "hi"}], 64)]
        with step_request_context("req-401-then-timeout", attempt=1):
            _ = [c async for c in provider.responses([{"role": "user", "content": "hi"}], 64)]

    asyncio.run(_run())

    assert len(seen) == 3
    assert len({row["session"] for row in seen}) == 1
    assert [row["turn"] for row in seen] == ["0", "0", "0"]
    assert [row["req_id"] for row in seen] == ["req-401-then-timeout"] * 3
    assert [row["idem"] for row in seen] == ["req-401-then-timeout"] * 3
    assert [row["attempt"] for row in seen] == ["0", "1", "2"]


def test_raixis_concurrent_same_request_id_401_refresh_keeps_attempts_unique_and_monotonic(monkeypatch):
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)
    tokens = iter(["tok-stale", "tok-fresh"])
    monkeypatch.setattr(raixis_auth, "get_access_token", lambda: next(tokens))

    refresh_entered = threading.Event()
    allow_refresh_finish = threading.Event()

    def _blocking_refresh(*, failed_access_token: str | None = None):
        refresh_entered.set()
        assert allow_refresh_finish.wait(timeout=5.0)
        return SimpleNamespace(access_token="tok-fresh")

    monkeypatch.setattr(raixis_auth, "refresh_saved_session", _blocking_refresh)

    seen: list[dict[str, str]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization", "")
        seen.append(
            {
                "turn": request.headers.get("X-SeedDive-Turn", ""),
                "req_id": request.headers.get("X-SeedDive-Request-Id", ""),
                "idem": request.headers.get("Idempotency-Key", ""),
                "attempt": request.headers.get("X-SeedDive-Attempt", ""),
                "auth": auth,
            }
        )
        if auth == "Bearer tok-stale":
            return httpx.Response(401, json={"error": "token_expired"})
        body = (
            'data: {"type":"response.output_text.delta","delta":"done ok"}\n\n'
            'data: {"type":"response.completed","response":{"status":"completed"}}\n\n'
        ).encode("utf-8")
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    transport = httpx.MockTransport(_handler)
    orig_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: orig_client(transport=transport))

    provider = RaixisProvider("doubao-seed-2-2-turbo", Config())

    async def _call_once():
        return [c async for c in provider.responses([{"role": "user", "content": "hi"}], 64)]

    async def _run():
        with step_request_context("req-concurrent-401", attempt=0):
            task_a = asyncio.create_task(_call_once())
        await asyncio.to_thread(refresh_entered.wait, 5.0)
        assert refresh_entered.is_set()
        # Call B runs with the exact same request_id while Call A is awaiting 401 refresh.
        with step_request_context("req-concurrent-401", attempt=0):
            _ = await _call_once()
        allow_refresh_finish.set()
        _ = await task_a

    asyncio.run(_run())

    assert len(seen) == 3
    assert [row["turn"] for row in seen] == ["0", "0", "0"]
    assert [row["req_id"] for row in seen] == ["req-concurrent-401"] * 3
    assert [row["idem"] for row in seen] == ["req-concurrent-401"] * 3
    assert [row["attempt"] for row in seen] == ["0", "1", "2"]


def test_raixis_401_refresh_survives_lru_eviction_without_turn_or_attempt_desync(monkeypatch):
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(raixis_auth, "get_access_token", lambda: "tok-stale-evict")

    refresh_entered = threading.Event()
    allow_refresh_finish = threading.Event()

    def _blocking_refresh(*, failed_access_token: str | None = None):
        refresh_entered.set()
        assert allow_refresh_finish.wait(timeout=5.0)
        return SimpleNamespace(access_token="tok-fresh-evict")

    monkeypatch.setattr(raixis_auth, "refresh_saved_session", _blocking_refresh)

    seen_target: list[dict[str, str]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        req_id = request.headers.get("X-SeedDive-Request-Id", "")
        auth = request.headers.get("Authorization", "")
        if req_id == "req-evict-target":
            seen_target.append(
                {
                    "turn": request.headers.get("X-SeedDive-Turn", ""),
                    "req_id": req_id,
                    "idem": request.headers.get("Idempotency-Key", ""),
                    "attempt": request.headers.get("X-SeedDive-Attempt", ""),
                }
            )
            if auth == "Bearer tok-stale-evict":
                return httpx.Response(401, json={"error": "token_expired"})
        body = (
            'data: {"type":"response.output_text.delta","delta":"done ok"}\n\n'
            'data: {"type":"response.completed","response":{"status":"completed"}}\n\n'
        ).encode("utf-8")
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    transport = httpx.MockTransport(_handler)
    orig_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: orig_client(transport=transport))

    provider = RaixisProvider("doubao-seed-2-2-turbo", Config())

    async def _call_once():
        return [c async for c in provider.responses([{"role": "user", "content": "hi"}], 64)]

    async def _run():
        with step_request_context("req-evict-target", attempt=2):
            task_target = asyncio.create_task(_call_once())
        await asyncio.to_thread(refresh_entered.wait, 5.0)
        assert refresh_entered.is_set()
        # Run >64 intervening distinct requests to evict req-evict-target from the LRU cache.
        for i in range(70):
            with step_request_context(f"req-intervening-{i}", attempt=0):
                _ = await _call_once()
        allow_refresh_finish.set()
        _ = await task_target

    asyncio.run(_run())

    assert len(seen_target) == 2
    assert [row["turn"] for row in seen_target] == ["0", "0"]
    assert [row["req_id"] for row in seen_target] == ["req-evict-target", "req-evict-target"]
    assert [row["idem"] for row in seen_target] == ["req-evict-target", "req-evict-target"]
    assert [row["attempt"] for row in seen_target] == ["2", "3"]
    assert len(provider._request_state) <= 64
