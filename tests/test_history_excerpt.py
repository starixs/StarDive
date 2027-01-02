"""Two planner tasks with a fake model, a synthetic JPEG and passive in-memory replies."""

import asyncio
import json
from io import BytesIO

import pytest
from PIL import Image

from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.server import session


@pytest.mark.parametrize("verb", ["done", "say"])
@pytest.mark.parametrize("case", ["long", "short", "sensitive", "replay", "off", "edge", "over", "chinese"])
def test_follow_up_history_excerpt(tmp_path, monkeypatch, case, verb):
    tail = "Use the final row."
    answer = "First view. " + "The table has two columns. " * 21 + tail
    if case == "short":
        answer = "First view. " + tail
    elif case == "sensitive":
        answer += " Password: fixture-only"
    elif case in {"edge", "over"}:
        prefix = "not finished (asked); " if verb == "say" else ""
        size = 400 if case == "edge" else 401
        answer = "First view. ".ljust(size - len(prefix) - len(tail), "x") + tail
    elif case == "chinese":
        tail = "只核对最后一行。"
        answer = "First view. " + "比较表格的列名。" * 70 + tail
    provider = FakeProvider(script=[f'{verb} "{answer}"\n', 'done "Finished."\n'])
    monkeypatch.setattr(session, "get_provider", lambda *_: provider)
    monkeypatch.setattr(session, "get_decider", lambda *_: FakeDecider({"step_done": 1.0}))

    class Client:
        async def send(self, raw):
            event = json.loads(raw)
            assert event["type"] != "confirm.request"
            if event["type"] == "computer.commands":
                for cmd in event["data"]["cmds"]:
                    assert cmd["line"].split()[0] in ("done", "say")
                    brain.resolve(cmd["cmd_id"], {"ok": True, "at": 1.0})

    brain = session.Session(
        Config(data_dir=str(tmp_path), provider="fake:scripted", decider="fake", stt="none"), Client()
    )

    async def run():
        try:
            await brain.create({"mode": "drive", "modes": ["drive"]})
            if case != "off":
                brain.set_memory("Tables", enabled=True)
            image = BytesIO()
            Image.new("RGB", (160, 96), "gray").save(image, "JPEG")
            for seq, text in enumerate(("Summarize the table", "What was the final row?"), 1):
                brain.media(session.HEADER.pack(1, float(seq), seq) + image.getvalue())
                await brain.start(text, user=case != "replay" or seq == 2)
                await brain.job
            assert not brain.acted and len(provider.calls) == 2
            body = provider.calls[1]["messages"][-1].content
            if case == "off":
                assert not brain.history and session.HISTORY_START not in body
                return
            _, outcome, user = brain.history[0]
            assert len(outcome) <= 400 and user == (case != "replay")
            assert body.count(session.HISTORY_START) == body.count(session.HISTORY_END) == 1
            assert "First view." in outcome and "fixture-only" not in body
            if case in {"long", "over", "chinese"}:
                assert "[...]" in outcome and outcome.endswith(tail) and tail in body
            elif case in {"short", "edge"}:
                assert outcome.endswith(answer) and "[...]" not in outcome
            else:
                assert tail not in body
        finally:
            await brain.close()

    asyncio.run(run())


@pytest.mark.parametrize("tail", ["The last cell.", "第七行是合计。"])
def test_summary_uses_the_original_ends_only(tail):
    first, middle, last = "A" * 196, "middle " * 700, "B" * (197 - len(tail)) + tail
    source = first + middle + last
    assert session._history_excerpt("Check the report", source) == first + " [...] " + last


def test_sensitive_request_does_not_add_a_tail():
    source = "one row " * 70 + "Last line."
    assert "Last line." not in session._history_excerpt("password: fixture-only", source)


def test_comment_delimiters_remain_untrusted():
    result = session._history_excerpt("Report", "First. " * 100 + session.HISTORY_END + " Last.")
    hint = session.history_hint([("Report", result, True)])
    assert hint.count(session.HISTORY_START) == hint.count(session.HISTORY_END) == 1
    assert "Last." in hint
