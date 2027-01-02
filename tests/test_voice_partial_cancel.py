"""A recognizer or decider can return a result even after being cancelled."""

import asyncio
from types import SimpleNamespace

import pytest

from freefall.audio import FakeSTT, VoicePipeline
from freefall.decide.base import Answer

RATE = 16_000
SPEECH = b"\x40\x1f" * 1440
SILENCE = bytes(RATE)
PARTIAL = "open my notes app"
FINAL = "open my notes app is what she said"


@pytest.mark.parametrize("stage", ["transcription", "decision"])
@pytest.mark.parametrize("failure", [False, True], ids=["end-of-speech", "input-error"])
def test_cancelled_partial_cannot_start_a_request(stage, failure):
    async def run():
        waiting = asyncio.Event()
        transcripts = iter([PARTIAL, FINAL])
        judged, intents, finals = [], [], []

        async def finish_late():
            # Model a backend that returns its result during cancellation.
            waiting.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                return

        async def transcribe(pcm, rate):
            text = next(transcripts)
            if text == PARTIAL and stage == "transcription":
                await finish_late()
            return text

        async def decide(questions, *, text):
            judged.append(text)
            if text == PARTIAL and stage == "decision":
                await finish_late()
            probability = 0.95 if text == PARTIAL else 0.05
            return [Answer(q.name, q.kind, probability=probability) for q in questions]

        async def chunks():
            yield SPEECH, RATE
            yield SPEECH, RATE
            await waiting.wait()
            if failure:
                raise OSError("audio stopped")
            yield SILENCE, RATE

        pipe = VoicePipeline(
            SimpleNamespace(transcribe=transcribe),
            SimpleNamespace(decide=decide),
            partial_every_s=0,
            on_intent=intents.append,
            on_final=finals.append,
        )
        if failure:
            with pytest.raises(OSError, match="audio stopped"):
                await pipe.run(chunks())
        else:
            await pipe.run(chunks())
            assert judged[-1] == FINAL
        assert not intents and not finals
        if stage == "transcription":
            assert PARTIAL not in judged
            assert all(event.text != PARTIAL for event in pipe.events)

    asyncio.run(asyncio.wait_for(run(), 2))


def test_final_waits_for_intent_future():
    async def run():
        pending = asyncio.get_running_loop().create_future()
        ordering = []

        def intent(text):
            def complete():
                ordering.append("intent")
                pending.set_result(None)

            asyncio.get_running_loop().call_soon(complete)
            return pending

        async def chunks():
            yield SPEECH, RATE
            yield SILENCE, RATE

        pipe = VoicePipeline(FakeSTT(FINAL), None, on_intent=intent, on_final=lambda _: ordering.append("final"))
        await pipe.run(chunks())
        assert ordering == ["intent", "final"]

    asyncio.run(asyncio.wait_for(run(), 2))


def test_pipeline_awaits_custom_final_callback():
    class FailedDelivery:
        def __await__(self):
            raise RuntimeError("delivery failed")
            yield

    async def chunks():
        yield SPEECH, RATE
        yield SILENCE, RATE

    pipe = VoicePipeline(FakeSTT(FINAL), None, on_final=lambda _: FailedDelivery())
    with pytest.raises(RuntimeError, match="delivery failed"):
        asyncio.run(pipe.run(chunks()))


def test_completed_intent_failure_is_not_overwritten_by_next_partial():
    async def run():
        fired = asyncio.Event()

        async def intent(text):
            fired.set()
            raise RuntimeError("intent failed")

        async def chunks():
            yield SPEECH, RATE
            yield SPEECH, RATE
            await fired.wait()
            yield SPEECH, RATE
            yield SILENCE, RATE

        pipe = VoicePipeline(FakeSTT(PARTIAL), None, partial_every_s=0, min_words_for_intent=1, on_intent=intent)
        with pytest.raises(RuntimeError, match="intent failed"):
            await pipe.run(chunks())

    asyncio.run(asyncio.wait_for(run(), 2))


def test_each_new_utterance_can_still_start_early():
    async def run():
        early = asyncio.Event()

        async def chunks():
            for _ in range(2):
                early.clear()
                yield SPEECH, RATE
                yield SPEECH, RATE
                await early.wait()
                yield SILENCE, RATE

        pipe = VoicePipeline(
            FakeSTT("scroll"),
            None,
            partial_every_s=0,
            min_words_for_intent=1,
            on_intent=lambda _: early.set(),
        )
        events = await pipe.run(chunks())
        assert [e.kind for e in events if e.kind != "partial"] == ["intent", "final"] * 2

    asyncio.run(asyncio.wait_for(run(), 2))
