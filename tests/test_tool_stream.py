"""Offline unit tests for unified native Tool-Calling stream adapters and dual-edition routing config."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from freefall import raixis_auth
from freefall.config import (
    CWD_CONFIG_UNTRUSTED,
    RAIXIS_SEED,
    RAIXIS_STAR_SLOW_AUTO,
    Config,
    ConfigError,
    load_config,
)
from freefall.providers.base import ToolSpec
from freefall.providers.tool_stream import (
    AgentMessage,
    AnthropicToolClient,
    ChatCompletionsToolClient,
    LegacyStreamToolClient,
    ReasoningDelta,
    ResponsesToolClient,
    TaskRoutingHint,
    TextDelta,
    ToolCallReady,
    TurnDone,
    resolve_slow_brain_spec,
    resolve_tool_model_client,
)


def _sample_tool() -> ToolSpec:
    return ToolSpec(
        name="workspace_write",
        description="Write a file in workspace",
        parameters={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
    )


def test_responses_client_parses_text_reasoning_tool_call_and_routing_headers() -> None:
    captured: dict[str, Any] = {}

    async def fake_sse(url: str, **kwargs: Any):
        captured["url"] = url
        captured["headers"] = kwargs["headers"]
        captured["payload"] = kwargs["payload"]
        captured["follow_redirects"] = kwargs.get("follow_redirects")
        events = [
            {"type": "response.reasoning_summary_text.delta", "delta": "先规划结构"},
            {"type": "response.output_text.delta", "delta": "正在生成"},
            {
                "type": "response.output_item.added",
                "output_index": 1,
                "item": {"id": "fc_1", "type": "function_call", "call_id": "call_1", "name": "workspace_write", "arguments": ""},
            },
            {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "delta": '{"path": '},
            {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "delta": '"deck.html"}'},
            {
                "type": "response.output_item.done",
                "output_index": 1,
                "item": {"id": "fc_1", "type": "function_call", "call_id": "call_1", "name": "workspace_write"},
            },
            {
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "usage": {
                        "input_tokens": 120,
                        "output_tokens": 45,
                        "input_tokens_details": {"cached_tokens": 80},
                    },
                },
            },
        ]
        for ev in events:
            yield ev

    async def run() -> None:
        cfg = Config(base_urls={"raixis": "https://api.raixis.com"})
        client = ResponsesToolClient(
            vendor="raixis",
            model="star-slow-auto",
            config=cfg,
            sse_fn=fake_sse,
            token_loader=lambda: "raixis-test-token",
        )
        hint = TaskRoutingHint(
            task_kind="deliverable:ppt-deck",
            complexity="hard",
            task_id="T-abc123",
            run_id="run-999",
        )
        out = [
            ev
            async for ev in client.stream_turn(
                [AgentMessage("system", "sys"), AgentMessage("user", "做PPT")],
                tools=[_sample_tool()],
                reasoning_effort="low",
                routing_hint=hint,
            )
        ]
        assert captured["url"] == "https://api.raixis.com/responses"
        assert captured["follow_redirects"] is False
        assert captured["headers"]["X-StarDive-Task-Kind"] == "deliverable:ppt-deck"
        assert captured["headers"]["X-StarDive-Complexity"] == "hard"
        assert captured["headers"]["X-StarDive-Task-Id"] == "T-abc123"
        assert captured["headers"]["X-StarDive-Run-Id"] == "run-999"
        assert captured["payload"]["tools"][0]["type"] == "function"
        assert captured["payload"]["tools"][0]["name"] == "workspace_write"

        assert any(isinstance(e, ReasoningDelta) and e.text == "先规划结构" for e in out)
        assert any(isinstance(e, TextDelta) and e.text == "正在生成" for e in out)
        ready = [e for e in out if isinstance(e, ToolCallReady)]
        assert len(ready) == 1
        assert ready[0].call.call_id == "call_1"
        assert ready[0].call.name == "workspace_write"
        assert ready[0].call.arguments == {"path": "deck.html"}
        done = [e for e in out if isinstance(e, TurnDone)][-1]
        assert done.finish_reason == "tool_calls"
        assert done.usage.input_tokens == 120
        assert done.usage.cached_tokens == 80

    asyncio.run(run())


def test_chat_completions_client_assembles_multi_index_tool_calls() -> None:
    async def fake_sse(url: str, **kwargs: Any):
        assert url.endswith("/chat/completions")
        events = [
            {"choices": [{"delta": {"reasoning_content": "想一下"}, "finish_reason": None}]},
            {"choices": [{"delta": {"content": "好的"}, "finish_reason": None}]},
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {"index": 0, "id": "tc_0", "function": {"name": "workspace_write", "arguments": '{"path":'}},
                                {"index": 1, "id": "tc_1", "function": {"name": "report_progress", "arguments": '{"message":"ok"}'}},
                            ]
                        },
                        "finish_reason": None,
                    }
                ]
            },
            {
                "choices": [
                    {
                        "delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"a.md"}'}}]},
                        "finish_reason": "tool_calls",
                    }
                ]
            },
            {"usage": {"prompt_tokens": 50, "completion_tokens": 20}},
        ]
        for ev in events:
            yield ev

    async def run() -> None:
        cfg = Config(base_urls={"deepseek": "https://api.deepseek.com/v1"})
        client = ChatCompletionsToolClient(
            vendor="deepseek",
            model="deepseek-chat",
            config=cfg,
            api_key="sk-test",
            sse_fn=fake_sse,
        )
        out = [
            ev
            async for ev in client.stream_turn(
                [AgentMessage("user", "写文件")],
                tools=[_sample_tool()],
            )
        ]
        ready = [e for e in out if isinstance(e, ToolCallReady)]
        assert [r.call.name for r in ready] == ["workspace_write", "report_progress"]
        assert ready[0].call.arguments == {"path": "a.md"}
        assert ready[1].call.arguments == {"message": "ok"}
        done = [e for e in out if isinstance(e, TurnDone)][-1]
        assert done.finish_reason == "tool_calls"
        assert done.usage.output_tokens == 20

    asyncio.run(run())


def test_anthropic_client_assembles_tool_use_blocks() -> None:
    async def fake_sse(url: str, **kwargs: Any):
        assert url.endswith("/messages")
        assert kwargs["payload"]["tools"][0]["input_schema"]["type"] == "object"
        events = [
            {"type": "message_start", "message": {"usage": {"input_tokens": 90, "cache_read_input_tokens": 30}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "开始处理"}},
            {"type": "content_block_stop", "index": 0},
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {"type": "tool_use", "id": "toolu_1", "name": "workspace_write", "input": {}},
            },
            {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"path":"x.txt"}'}},
            {"type": "content_block_stop", "index": 1},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 33}},
            {"type": "message_stop"},
        ]
        for ev in events:
            yield ev

    async def run() -> None:
        cfg = Config(base_urls={"anthropic": "https://api.anthropic.com/v1"})
        client = AnthropicToolClient(
            model="claude-sonnet-4-6",
            config=cfg,
            api_key="sk-ant-test",
            sse_fn=fake_sse,
        )
        out = [
            ev
            async for ev in client.stream_turn(
                [AgentMessage("system", "sys"), AgentMessage("user", "hi")],
                tools=[_sample_tool()],
            )
        ]
        assert any(isinstance(e, TextDelta) and e.text == "开始处理" for e in out)
        ready = [e for e in out if isinstance(e, ToolCallReady)]
        assert len(ready) == 1
        assert ready[0].call.call_id == "toolu_1"
        assert ready[0].call.arguments == {"path": "x.txt"}
        done = [e for e in out if isinstance(e, TurnDone)][-1]
        assert done.finish_reason == "tool_calls"
        assert done.usage.cached_tokens == 30

    asyncio.run(run())


def test_official_build_guard_and_cwd_untrusted_for_slow_brain_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "slow_brain_provider" in CWD_CONFIG_UNTRUSTED
    assert RAIXIS_STAR_SLOW_AUTO == "raixis:star-slow-auto"

    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: True)
    cfg = Config(
        provider=RAIXIS_SEED,
        decider="local",
        stt="off",
        live_provider=RAIXIS_SEED,
        grounder=RAIXIS_SEED,
        slow_brain_provider="deepseek:deepseek-chat",
    )
    with pytest.raises(ConfigError):
        raixis_auth.enforce_raixis_config(cfg)

    cfg.slow_brain_provider = RAIXIS_STAR_SLOW_AUTO
    assert raixis_auth.enforce_raixis_config(cfg).slow_brain_provider == RAIXIS_STAR_SLOW_AUTO

    # Fallback resolves cfg.provider when slow_brain_provider is blank
    cfg_blank = Config(provider=RAIXIS_SEED, slow_brain_provider="")
    monkeypatch.delenv("STARDIVE_SLOW_BRAIN_MODEL", raising=False)
    assert resolve_slow_brain_spec(cfg_blank) == RAIXIS_SEED

    # Official build rejects non-raixis override even via env
    monkeypatch.setenv("STARDIVE_SLOW_BRAIN_MODEL", "openai:gpt-5")
    assert resolve_slow_brain_spec(cfg_blank) == RAIXIS_SEED


def test_routing_hint_sanitizes_headers_against_injection() -> None:
    hint = TaskRoutingHint(
        task_kind="deliverable:ppt\r\nX-Evil: 1",
        complexity="normal",
        task_id="T-ok_1",
        run_id="bad id with spaces",
    )
    h = hint.to_headers()
    assert "X-StarDive-Task-Kind" not in h
    assert h["X-StarDive-Task-Id"] == "T-ok_1"
    assert "X-StarDive-Run-Id" not in h


def test_legacy_stream_tool_client_wraps_existing_fake_provider() -> None:
    class _FakeProvider:
        name = "fake:longform"
        supports_images = True

        async def stream(self, messages, *, images=(), max_tokens=800, reasoning_effort=None):
            yield "第一段"
            yield "第二段"

    async def run() -> None:
        wrapped = resolve_tool_model_client(explicit_client=_FakeProvider())
        assert isinstance(wrapped, LegacyStreamToolClient)
        out = [ev async for ev in wrapped.stream_turn([AgentMessage("user", "总结一下")])]
        assert "".join(e.text for e in out if isinstance(e, TextDelta)) == "第一段第二段"

    asyncio.run(run())


def test_load_config_reads_stardive_slow_brain_model_env(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    cfg_file = tmp_path / "empty.toml"
    cfg_file.write_text("", encoding="utf-8")
    monkeypatch.setenv("STARDIVE_SLOW_BRAIN_MODEL", "deepseek:deepseek-chat")
    cfg = load_config(path=cfg_file)
    assert cfg.slow_brain_provider == "deepseek:deepseek-chat"
