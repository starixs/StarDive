"""A malformed decision answer must be a ValueError, not KeyError/TypeError.

The deciders treat model output as untrusted input: every other bad value
(wrong type, out-of-range number, unknown choice) is already reported as
ValueError, which callers such as the control channel forward verbatim.
Missing or malformed fields escaped as KeyError/TypeError/AttributeError
instead, so the real reason was replaced by a generic failure message.
"""

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from freefall.commands import parse_line
from freefall.decide import openai_decisions
from freefall.decide.base import MalformedDecision, Question
from freefall.decide.jev import JevDecider, RaixisJevDecider
from freefall.decide.structured import StructuredDecider, answers
from freefall.providers.base import ProviderError, blip_delay
from freefall.safety.gate import SafetyGate
from brain_host import as_brain_host

Q = Question("done", "predicate", "Is it done?")


class Reply:
    name = "fixture"

    def __init__(self, raw):
        self.raw = raw

    async def stream(self, messages, *, images=(), max_tokens=0):
        yield self.raw


def decide(reply):
    return asyncio.run(StructuredDecider(Reply(reply)).decide([Q]))


@pytest.mark.parametrize(
    "reply",
    [
        '{"answers": [{"name": "done"}]}',  # no probability
        '{"answers": [{"name": "done", "type": "predicate"}]}',  # no probability
        '{"answers": [{"name": "done", "type": "predicate", "probabilities": "x"}]}',
        '{"answers": [{"name": "done", "type": "predicate", "probabilities": [{"value": "a"}]}]}',
        '{"answers": [42]}',  # a row that is not an object
        '{"answers": {"done": {"type": "predicate", "probability": 0.5}}}',  # not a list
        '{"no_answers": []}',  # no answers key
    ],
)
def test_malformed_decider_reply_is_a_value_error(reply):
    with pytest.raises(ValueError):
        decide(reply)


@pytest.mark.parametrize(
    "rows",
    [
        [{}],
        [{"name": "done"}],
        [{"name": "done", "type": "predicate"}],
        [{"name": "done", "type": "predicate", "probabilities": "x"}],
        [{"name": "done", "type": "predicate", "probabilities": [{"value": "a"}]}],
        ["not a row"],
    ],
)
def test_answers_rejects_malformed_rows_with_value_error(rows):
    with pytest.raises(ValueError):
        answers([Q], rows, "fixture", 0.0)


def test_answers_keeps_a_valid_answer():
    (answer,) = answers([Q], [{"name": "done", "type": "predicate", "probability": 0.25}], "fixture", 0.0)
    assert answer.probability == 0.25


@pytest.fixture(params=["openai", "jev", "openrouter", "raixis"])
def adapter(request, monkeypatch):
    if request.param == "openai":
        return openai_decisions.OpenAIDecisions(api_key="test")
    if request.param == "raixis":
        decider = RaixisJevDecider()
        monkeypatch.setattr(decider, "_access_token", AsyncMock(return_value=("test", False)))
        monkeypatch.setattr(decider, "_refresh_access_token", AsyncMock(return_value="updated"))
        return decider
    return JevDecider(api_key="test", openrouter=request.param == "openrouter")


async def with_reply(adapter, monkeypatch, reply, *, gate=False):
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        adapter.base_url = "https://example.invalid/private-route"
        if isinstance(adapter, JevDecider):
            monkeypatch.setattr(adapter, "_borrow_client", lambda **kw: (client, False))
        else:
            monkeypatch.setattr(openai_decisions, "client", lambda _: client)
        if gate:
            check = SafetyGate(adapter, platform="macos")
            return await check.check(parse_line("click 500 300"), None, "Task: open the weather app")
        return await adapter.decide([Q])


@pytest.mark.parametrize("status", [401, 403, 422])
def test_decision_rejection_requires_confirmation(adapter, monkeypatch, status):
    as_brain_host(monkeypatch, "macos")
    requests = []

    def reject(request):
        requests.append(request)
        return httpx.Response(status, text="private-reply")

    verdict = asyncio.run(with_reply(adapter, monkeypatch, reject, gate=True))
    assert verdict.action == "confirm" and "malformed reply" in verdict.backend
    # Only a first 401 at the signed-in gateway gets the existing one refresh.
    assert len(requests) == (2 if status == 401 and isinstance(adapter, RaixisJevDecider) else 1)


@pytest.mark.parametrize("status", [408, 429, 503])
def test_transient_decision_error_keeps_retry_metadata(adapter, monkeypatch, status):
    def busy(request):
        return httpx.Response(status, text="private-reply", headers={"Retry-After": "2"})

    with pytest.raises(ProviderError) as caught:
        asyncio.run(with_reply(adapter, monkeypatch, busy))
    exc = caught.value
    assert exc.status == status and exc.retry_after == 2
    assert blip_delay(exc) == (None if status == 408 else 2)
    assert "private" not in str(exc)


@pytest.mark.parametrize("body", [b"private-reply", b'{"answers": {}}', b'{"wrong":"private-reply"}'])
def test_unusable_decision_reply_is_not_a_transport_failure(adapter, monkeypatch, body):
    with pytest.raises(MalformedDecision) as caught:
        asyncio.run(with_reply(adapter, monkeypatch, lambda _: httpx.Response(200, content=body)))
    assert "private" not in str(caught.value)
