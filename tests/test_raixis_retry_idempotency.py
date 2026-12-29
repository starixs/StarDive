"""Offline tests for per-step Raixis retry idempotency headers and stable turn numbers."""

from __future__ import annotations

import asyncio
from io import BytesIO

import httpx
from PIL import Image

from freefall import raixis_auth
from freefall.act.executor import Executor
from freefall.act.quartz import RecordingBackend
from freefall.brain import Brain, BrainConfig
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.config import Config
from freefall.decide.fake import FakeDecider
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
