"""Offline tests for DeepSeek native ASR bridge and its benchmark label (#339)."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

import httpx
import pytest

from freefall.audio import stt as stt_mod
from freefall.audio.stt import DeepSeekTranscription
from freefall.stardive.adapters import DeepSeekStreamASR, DeepSeekVLMAdapter
from freefall.stardive.audio import SAMPLE_RATE, ASRResult, QwenRealtimeASR
from freefall.stardive.eval import runner


class _FakeSTT:
    name = "deepseek:asr"
    key_missing = False

    def __init__(self, text: str = "打开记事本") -> None:
        self.text = text
        self.rates: list[int] = []

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        self.rates.append(rate)
        return self.text


def _chat_sse(text: str) -> str:
    events = [
        {"choices": [{"delta": {"content": text}}]},
        {"choices": [{"finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 3}},
    ]
    return "".join(f"data: {json.dumps(ev)}\n\n" for ev in events) + "data: [DONE]\n\n"


def test_bridge_returns_asr_result_with_16k_rate() -> None:
    stt = _FakeSTT("打开记事本")
    bridge = DeepSeekStreamASR(stt)  # type: ignore[arg-type]

    async def run() -> ASRResult:
        return await bridge.transcribe_stream(bytes(3200))

    res = asyncio.run(run())
    assert stt.rates == [SAMPLE_RATE] and SAMPLE_RATE == 16_000
    assert res.transcript == "打开记事本"
    assert res.first_partial_ms is None and res.partials == []
    assert res.final_ms >= 0.0


def test_bridge_wraps_real_deepseek_transcription_offline() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"text": "打开第三行"})

    rec = DeepSeekTranscription("offline-key", "https://api.deepseek.com")
    bridge = DeepSeekStreamASR(rec)
    pcm = b"\x00\x01" * 1600

    async def run() -> ASRResult:
        with patch.object(stt_mod, "client") as mk_client:
            mk_client.return_value.__aenter__.return_value = None
            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            mk_client.return_value = client
            return await bridge.transcribe_stream(pcm)

    res = asyncio.run(run())
    assert res.transcript == "打开第三行"
    assert len(seen) == 1 and str(seen[0].url) == "https://api.deepseek.com/v1/tools/asr"
    assert seen[0].headers["authorization"] == "Bearer offline-key"


def test_deepseek_vlm_adapter_streams_with_bridge_offline() -> None:
    bodies: list[dict] = []

    def chat_handler(req: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(200, text=_chat_sse("done ok\n"))

    stt = _FakeSTT("帮我打开记事本")
    adapter = DeepSeekVLMAdapter("offline-key", asr=DeepSeekStreamASR(stt))  # type: ignore[arg-type]
    adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(chat_handler))

    from freefall.stardive.context import ContextManager

    async def run() -> str:
        ctx = ContextManager()
        ctx.start_turn(user_text="", frame=None)
        out = [
            tok
            async for tok in adapter.stream_turn(context=ctx, frame=None, user_text="", audio_pcm=b"\x00\x01" * 1600)
        ]
        return "".join(out)

    text = asyncio.run(run())
    assert text == "done ok\n"
    assert stt.rates == [SAMPLE_RATE]
    assert adapter.last_telemetry.transcript == "帮我打开记事本"
    assert adapter.last_telemetry.audio_mode == "asr_stream"
    payload_text = json.dumps(bodies[0], ensure_ascii=False)
    assert "User said: 帮我打开记事本" in payload_text
    asyncio.run(adapter.close())


@pytest.fixture
def clean_keys(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in ("DEEPSEEK_API_KEY", "QWEN_API_KEY", "DASHSCOPE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("FREEFALL_DEEPSEEK_BASE_URL", raising=False)
    return monkeypatch


def test_new_label_runs_with_deepseek_key_only(clean_keys: pytest.MonkeyPatch) -> None:
    clean_keys.setenv("DEEPSEEK_API_KEY", "ds-test")
    selected = dict(runner.build_orthogonal_adapters("C_deepseek_flash_ds_asr"))
    assert list(selected) == ["C_deepseek_flash_ds_asr"]
    adapter = selected["C_deepseek_flash_ds_asr"]
    assert isinstance(adapter, DeepSeekVLMAdapter)
    assert isinstance(adapter.asr, DeepSeekStreamASR)
    assert adapter.asr.key_missing is False
    # Original label still requires its own recognizer.
    assert not runner.build_orthogonal_adapters("C_deepseek_flash_asr")


def test_original_label_keeps_qwen_recognizer_when_both_keys_present(clean_keys: pytest.MonkeyPatch) -> None:
    clean_keys.setenv("DEEPSEEK_API_KEY", "ds-test")
    clean_keys.setenv("DASHSCOPE_API_KEY", "qwen-test")
    specs = dict(runner.build_orthogonal_adapters("C_deepseek_flash_asr,C_deepseek_flash_ds_asr"))
    assert set(specs) == {"C_deepseek_flash_asr", "C_deepseek_flash_ds_asr"}
    assert isinstance(specs["C_deepseek_flash_asr"].asr, QwenRealtimeASR)
    assert isinstance(specs["C_deepseek_flash_ds_asr"].asr, DeepSeekStreamASR)
