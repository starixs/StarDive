"""Explicit all, omitted models and an empty selection mean different things."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from freefall.stardive import __main__ as cli
from freefall.stardive.eval import osworld_bench as bench

DEFAULT = {"A_qwen_realtime", "C_deepseek_flash_asr"}
ALL = DEFAULT | {
    "A1_qwen35_omni_plus_rt",
    "B_qwen_omni_http",
    "B_qwen35_omni_plus",
    "C_qwen4_max_asr",
    "C_qwen38_max_asr",
}


@pytest.mark.parametrize(
    "selection, expected", [(None, DEFAULT), ("all", ALL), ("C_qwen4_max_asr", {"C_qwen4_max_asr"})]
)
def test_osworld_cli_reports_every_selected_adapter(monkeypatch, tmp_path, selection, expected):
    monkeypatch.setattr(bench.os, "environ", {"QWEN_API_KEY": "fake", "DEEPSEEK_API_KEY": "fake"})
    monkeypatch.setattr(cli, "load_env_file", lambda _: {})
    monkeypatch.setattr(bench.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(bench, "_find_browser_bin", lambda: "mock")
    chrome = AsyncMock()
    chrome.eval_js.return_value = {}
    monkeypatch.setattr(bench, "ChromeCDPEnv", lambda *a, **kw: chrome)
    monkeypatch.setattr(bench, "synthesize_mandarin_pcm", lambda *a, **kw: bytes(640))
    monkeypatch.setattr(bench, "OSWORLD_TASKS", bench.OSWORLD_TASKS[:1])
    monkeypatch.setattr(bench, "ContextManager", lambda **kw: SimpleNamespace(compactions=0, store=Mock()))
    rt = AsyncMock()
    rt.run_episode.return_value = SimpleNamespace(steps=[], total_ms=1, final_status="error")
    monkeypatch.setattr(bench, "StarDiveRuntime", lambda *a, **kw: rt)
    for cls in ("QwenRealtimeAdapter", "QwenOmniHttpAdapter", "DeepSeekVLMAdapter", "QwenRealtimeASR"):
        monkeypatch.setattr(bench, cls, lambda *a, **kw: AsyncMock())

    out = tmp_path / "report.json"
    args = ["osworld-bench", "--allow-paid", "--out", str(out)]
    if selection is not None:
        args += ["--models", selection]
    assert cli.main(args) == 0
    rows = json.loads(out.read_text(encoding="utf-8"))["summaries"]
    assert {row["adapter"] for row in rows} == expected
    assert rt.run_episode.await_count == len(expected)


def test_osworld_explicit_empty_list_does_not_start_defaults(monkeypatch, tmp_path):
    monkeypatch.setattr(bench.os, "environ", {"QWEN_API_KEY": "fake"})
    monkeypatch.setattr(bench.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(bench, "_find_browser_bin", lambda: pytest.fail("unexpected browser lookup"))
    assert asyncio.run(bench.run_osworld_bench(models=[])) == {}
