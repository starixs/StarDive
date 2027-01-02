import asyncio
from unittest.mock import patch

import httpx

from freefall.providers import _http
from freefall.providers.base import Message
from freefall.providers.openai_compatible import OpenAICompatibleProvider
from freefall.providers.openai_responses import OpenAIResponses

LS = chr(0x2028)  # line separator
PS = chr(0x2029)  # paragraph separator


def _client(monkeypatch, chunks: list[bytes]):
    transport = httpx.MockTransport(lambda _: httpx.Response(200, content=b"".join(chunks)))
    client = httpx.AsyncClient(transport=transport)
    monkeypatch.setattr(_http, "client", lambda base_url: client)
    return client


def collect(monkeypatch, chunks: list[bytes]) -> list[str]:
    async def stream():
        _client(monkeypatch, chunks)
        provider = OpenAICompatibleProvider("test", None, "https://example.invalid")
        return [s async for s in provider.stream([Message("user", "hello")])]

    return asyncio.run(stream())


def collect_responses(monkeypatch, chunks: list[bytes]) -> list[str]:
    async def stream():
        client = _client(monkeypatch, chunks)
        with patch("httpx.AsyncClient", return_value=client):
            provider = OpenAIResponses(api_key="test")
            return [s async for s in provider.stream([Message("user", "hello")])]

    return asyncio.run(stream())


def test_json_string_with_raw_line_separator_survives_one_event(monkeypatch):
    # A raw U+2028 inside a JSON string is not an SSE line ending; the event
    # must arrive whole instead of being split (and dropped) at the separator.
    body = (
        'data: {"choices": [{"delta": {"content": "caf%safter"}}]}' % LS
        + "\n"
        + 'data: {"choices": [{"delta": {"content": "ok"}}]}\n'
        + "data: [DONE]\n"
    ).encode("utf-8")
    assert collect(monkeypatch, [body]) == ["caf" + LS + "after", "ok"]


def test_line_separator_and_paragraph_separator_both_survive(monkeypatch):
    body = ('data: {"choices": [{"delta": {"content": "a%sb%sc"}}]}' % (LS, PS) + "\n" + "data: [DONE]\n").encode(
        "utf-8"
    )
    assert collect(monkeypatch, [body]) == ["a" + LS + "b" + PS + "c"]


def test_cr_and_lf_across_chunk_boundaries_stay_field_separators(monkeypatch):
    # A CRLF split across transport chunks must still end the event, and the
    # next event stays intact.
    assert collect(
        monkeypatch,
        [
            b'data: {"choices": [{"delta": {"content": "x"}}]}\r',
            b"\ndata: [DONE]\r\n",
        ],
    ) == ["x"]


def test_responses_delta_with_raw_line_separator_arrives_whole(monkeypatch):
    body = (
        'data: {"type": "response.output_text.delta", "delta": "caf%safter"}' % LS
        + "\n"
        + 'data: {"type": "response.completed", "response": {}}\n'
    ).encode("utf-8")
    assert collect_responses(monkeypatch, [body]) == ["caf" + LS + "after"]


class _CountingStream(httpx.AsyncByteStream):
    """Counts reads; the sentinel comment chunk after the event must never be
    needed to dispatch a complete CR-only event."""

    def __init__(self, chunks: list[bytes]):
        self.chunks = list(chunks) + [b"# sentinel-comment"]
        self.reads = 0

    async def __aiter__(self):
        for chunk in self.chunks:
            self.reads += 1
            yield chunk


def test_one_utf8_bom_is_stream_framing_even_across_empty_chunks():
    async def read(prefix: str, *, content_type: str = "text/event-stream", multiline: bool = False):
        first = 'data: {"weather":"晴\ufeff天"}'
        if multiline:
            first = 'data: {\r\ndata: "weather": "晴\ufeff天"}'
        payload = (prefix + first + '\r\n\r\ndata: {"weather":"雨"}\r\n\r\n').encode()
        chunks = [b"", payload[:1], b"", payload[1:2], b"", payload[2:3], payload[3:]]
        stream = _CountingStream(chunks)
        headers = {"content-type": content_type}
        transport = httpx.MockTransport(lambda _: httpx.Response(200, headers=headers, stream=stream))
        async with httpx.AsyncClient(transport=transport) as client:
            with patch.object(_http, "client", return_value=client):
                events = _http.sse_json("https://example.invalid/weather", headers={}, payload={})
                return [event["weather"] async for event in events]

    async def check():
        assert await read("\ufeff") == ["晴\ufeff天", "雨"]
        mime = "Text/Event-Stream; charset=UTF-8"
        assert await read("\ufeff", content_type=mime, multiline=True) == ["晴\ufeff天", "雨"]
        for prefix in ("\ufeff\ufeff", "\r\n\ufeff", ": weather\n\ufeff"):
            assert await read(prefix) == ["雨"]
        assert await read("\ufeff", content_type="text/plain") == ["雨"]
        assert await read("\ufeff\ufeff", content_type="text/event-stream; charset=utf-8-sig") == ["雨"]

    asyncio.run(check())


async def _first_event_reads(stream: _CountingStream) -> tuple[dict, int]:
    transport = httpx.MockTransport(lambda _: httpx.Response(200, stream=stream))
    with patch("freefall.providers._http.client", lambda base_url: httpx.AsyncClient(transport=transport)):
        gen = _http.sse_json("https://example.invalid/v1/chat/completions", headers={}, payload={})
        try:
            event = await gen.__anext__()
            return event, stream.reads
        finally:
            await gen.aclose()


async def _drain_lines(resp: httpx.Response) -> list[str]:
    return [line async for line in _http._sse_lines(resp)]


def test_cr_only_event_dispatches_without_an_extra_read():
    # A CR-only event ending in a blank line is complete on its own: dispatch
    # must not wait for another read that a still-open connection may never
    # send (regression: the trailing CR was held for a possible LF, so the
    # blank line never yielded and a pending multi-line event hung until the
    # next chunk — the sentinel read below). The first data line is an
    # incomplete JSON prefix, so the event stays pending until the blank line.
    payload = b'data: {"x":\rdata: "ok"}\r\r'
    for cut in range(len(payload) + 1):  # every two-chunk split
        stream = _CountingStream([payload[:cut], payload[cut:]])
        event, reads = asyncio.run(_first_event_reads(stream))
        assert event == {"x": "ok"}, f"split at {cut}: {event}"
        # The sentinel comment after the event must never be read: a
        # still-open connection that sends nothing further still delivers.
        assert reads <= 2, f"split at {cut}: {reads} reads to dispatch"


def test_drained_stream_still_closes_lines_on_a_trailing_cr():
    payload = b'data: {"x": "ok"}\r\r'
    stream = _CountingStream([payload])
    lines = asyncio.run(_drain_lines(httpx.Response(200, stream=stream)))
    # the trailing non-empty chunk becomes a final partial line, as before
    assert lines == ['data: {"x": "ok"}', "", "# sentinel-comment"]


def test_lf_is_skipped_only_immediately_after_cr():
    class TextChunks(httpx.Response):
        async def aiter_text(self, chunk_size=None):
            for text in ("a\r", "b", "\n", "c\r", "", "\n", "\n", "tail"):
                yield text

    assert asyncio.run(_drain_lines(TextChunks(200))) == ["a", "b", "c", "", "tail"]


def test_unicode_sse_lines_survive_every_byte_split():
    line = "data: 甲\u0085乙\u2028丙\u2029📝"
    payload = (line + "\r\n\r\ndata: 后续\n").encode()

    async def check():
        for split in range(len(payload) + 1):
            stream = _CountingStream([payload[:split], payload[split:]])
            response = httpx.Response(200, stream=stream)
            assert await _drain_lines(response) == [line, "", "data: 后续", "# sentinel-comment"], split

    asyncio.run(check())
