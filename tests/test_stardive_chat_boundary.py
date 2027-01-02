"""A chat stream may report usage after stop but cannot keep appending text."""

import asyncio
import json

import httpx
import pytest
from test_stardive_core import _FakeEnv

from freefall.stardive.adapters import DeepSeekVLMAdapter, QwenOmniHttpAdapter
from freefall.stardive.runtime import StarDiveRuntime


@pytest.mark.parametrize("factory", [DeepSeekVLMAdapter, QwenOmniHttpAdapter])
@pytest.mark.parametrize(
    "tail",
    [
        "usage",
        "usage_null_choices",
        "usage_omitted_choices",
        "output_after_stop",
        "wrong_choice",
        "multiple_choices",
        "bad_json",
        "non_object",
        "bad_choice",
        "bad_delta",
        "bad_content",
    ],
)
def test_chat_stream_has_one_terminal_choice(factory, tail):
    async def run():
        choice = {"index": 0, "delta": {"content": "click 500 5"}}
        events = [{"choices": [choice]}]
        stop = {"index": 0, "finish_reason": "stop"}
        events.append({"choices": [stop]})
        if tail == "output_after_stop":
            events.append({"choices": [{"delta": {"content": "0"}}]})
        elif tail == "wrong_choice":
            stop["index"] = 1
        elif tail == "multiple_choices":
            events[0]["choices"].append({"index": 1, "delta": {"content": "ignored"}})
        elif tail == "non_object":
            events.insert(1, [])
        elif tail == "bad_choice":
            events.insert(1, {"choices": [None]})
        elif tail == "bad_delta":
            events.insert(1, {"choices": [{"delta": 1}]})
        elif tail == "bad_content":
            choice["delta"]["content"] = [1]
        events.append({"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 4}})
        if tail == "usage_null_choices":
            events[-1]["choices"] = None
        if tail == "usage_omitted_choices":
            del events[-1]["choices"]
        frames = [json.dumps(e) for e in events]
        if tail == "bad_json":
            frames.insert(1, "{")
        body = "".join(f"data: {frame}\n\n" for frame in frames) + "data: [DONE]\n\n"
        adapter = factory("offline")
        adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=body)))
        env = _FakeEnv()
        runtime = StarDiveRuntime(adapter, env, max_steps=1, enable_roi_guard=False, settle_delay_s=0)
        try:
            result = await runtime.run_episode(user_text="offline")
            if tail.startswith("usage"):
                assert [cmd[0] for cmd in env.executed] == ["click"]
                assert not adapter.last_telemetry.error
                assert adapter.last_telemetry.input_tokens == 20
            else:
                assert not env.executed
                assert result.final_status == "error"
                assert adapter.last_telemetry.error == "chat_invalid_event"
        finally:
            await adapter.close()
            runtime.context.store.close()

    asyncio.run(run())
