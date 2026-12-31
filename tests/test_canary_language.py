"""Use the configured language for each utterance, including on a warm model."""

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from freefall import cli
from freefall.audio import local_speech
from freefall.audio.stt import make_stt
from freefall.config import Config

SENSEVOICE = "sensevoice:small"
QWEN3 = "qwen3-asr:1.7b"
PCM = bytes(6400)


@pytest.fixture
def runtime(monkeypatch, tmp_path):
    numpy = MagicMock()
    wave = numpy.frombuffer.return_value.astype.return_value.__truediv__.return_value
    wave.__len__.return_value = len(PCM) // 2

    created = []

    def from_sense_voice(**kwargs):
        rec = MagicMock()
        rec.kwargs = kwargs
        stream = MagicMock()
        stream.result = SimpleNamespace(text=f"sv:{kwargs['language']}")
        rec.create_stream.return_value = stream
        created.append(kwargs["language"])
        return rec

    sherpa = SimpleNamespace(OfflineRecognizer=SimpleNamespace(from_sense_voice=from_sense_voice))

    mlx_core = SimpleNamespace(float16="fp16")
    mlx_pkg = SimpleNamespace(core=mlx_core)
    mlx_calls = []

    class FakeHolder:
        @staticmethod
        def get(path, dtype=None):
            return ("model", path, dtype)

    mlx_qwen = SimpleNamespace(
        transcribe=lambda wave, model, language=None: (
            mlx_calls.append((model, language)) or SimpleNamespace(text=f"qwen:{language}")
        )
    )
    mlx_qwen_load = SimpleNamespace(_ModelHolder=FakeHolder)

    monkeypatch.setitem(sys.modules, "numpy", numpy)
    monkeypatch.setitem(sys.modules, "sherpa_onnx", sherpa)
    monkeypatch.setitem(sys.modules, "mlx", mlx_pkg)
    monkeypatch.setitem(sys.modules, "mlx.core", mlx_core)
    monkeypatch.setitem(sys.modules, "mlx_qwen3_asr", mlx_qwen)
    monkeypatch.setitem(sys.modules, "mlx_qwen3_asr.load_models", mlx_qwen_load)
    monkeypatch.setattr(local_speech, "_model", None)
    monkeypatch.setattr(local_speech, "problem", lambda _: None)
    monkeypatch.setattr(local_speech, "resolved_model_dir", lambda _: tmp_path)
    yield created, mlx_calls
    if local_speech._model is not None:
        local_speech._model.close()
        local_speech._model = None


def recognize(spec, code):
    stt = make_stt(spec, Config(stt_language=code))
    return asyncio.run(stt.transcribe(PCM, local_speech.RATE))


@pytest.mark.parametrize(
    "code,expected", [("zh-CN", "zh"), ("EN", "en"), ("ja", "ja"), ("auto", "auto"), ("fr", "auto")]
)
def test_sensevoice_uses_supported_language_or_auto(runtime, code, expected):
    assert recognize(SENSEVOICE, code) == f"sv:{expected}"


@pytest.mark.parametrize(
    "spec,hint,language,transcript",
    [
        (SENSEVOICE, "fr", "French", "sv:auto"),
        (SENSEVOICE, "fr-CA", "French", "sv:auto"),
        (QWEN3, "uk-UA", "Ukrainian", "qwen:None"),
    ],
)
def test_local_diagnostics_report_automatic_fallback(runtime, spec, hint, language, transcript):
    cfg = Config(provider="fake:demo", decider="local", stt=spec, stt_language=hint)
    line, fix = cli.voice_check(cfg)
    notes = cli.serve_notes(cfg)
    assert fix is None and "language auto" in line and language in line
    assert any(note.startswith("spoken language: auto") and language in note for note in notes)
    assert (cfg.stt, cfg.stt_language) == (spec, hint)
    assert runtime == ([], [])
    assert recognize(spec, hint) == transcript


@pytest.mark.parametrize("hint,warning", [("fr-CA", True), ("zh-CN", False), ("auto", False)])
def test_voice_run_reports_language_fallback_before_capture(runtime, monkeypatch, capsys, tmp_path, hint, warning):
    from freefall.safety import terminal

    # Stop at the normal confirmation prompt, before starting any input or capture.
    monkeypatch.setattr(terminal, "ask_line", lambda _: "cancel")
    args = ["run", "--provider", "ollama:scripted", "--decider", "local", "--voice-file", "synthetic.wav"]
    config = tmp_path / "empty.toml"
    config.touch()
    assert cli.main([*args, "--config", str(config), "--stt", SENSEVOICE, "--stt-language", hint]) == 2
    out, err = capsys.readouterr()
    assert "aborted" in out
    if warning:
        assert "language: auto" in err and "French" in err
    else:
        assert "language:" not in err
    assert not runtime[0]


def test_sensevoice_fallback_keeps_the_runtime_error(monkeypatch):
    monkeypatch.setattr(local_speech, "problem", lambda _: local_speech.NO_RUNTIME)
    line, fix = cli.voice_check(Config(stt=SENSEVOICE, stt_language="it"))
    assert "not ready" in line and "language auto" in line and "Italian" in line
    assert fix == local_speech.NO_RUNTIME


@pytest.mark.parametrize(
    "spec,hint,label",
    [
        (SENSEVOICE, "zh-CN", "Chinese"),
        (SENSEVOICE, "auto", "auto"),
        (SENSEVOICE, "", "auto"),
        (QWEN3, "fr", "French"),
        (QWEN3, "detect", "auto"),
    ],
)
def test_language_diagnostics_preserve_supported_and_automatic_modes(runtime, spec, hint, label):
    cfg = Config(provider="fake:demo", decider="local", stt=spec, stt_language=hint)
    line, fix = cli.voice_check(cfg)
    assert fix is None and line.endswith(f"language {label}")
    expected = label if label == "auto" else f"{label} ({hint})"
    notes = cli.serve_notes(cfg)
    if hint:
        assert f"spoken language: {expected}" in notes
    else:
        assert not any(note.startswith("spoken language:") for note in notes)
    assert runtime == ([], [])


def test_preloaded_sensevoice_does_not_keep_another_requests_language(runtime):
    created, _ = runtime
    local_speech._run(SENSEVOICE, None)
    results = [recognize(SENSEVOICE, code) for code in ("zh", "en", "", "zh")]
    assert results == ["sv:zh", "sv:en", "sv:auto", "sv:zh"]
    # Cached per language: auto (warm) + zh + en = 3 recognizers, reused on repeat.
    assert created == ["auto", "zh", "en"]


@pytest.mark.parametrize("code,expected", [("zh-CN", "Chinese"), ("en", "English"), ("", None), ("auto", None)])
def test_qwen3_maps_language_hint_per_utterance(runtime, code, expected):
    _, mlx_calls = runtime
    assert recognize(QWEN3, code) == f"qwen:{expected}"
    assert mlx_calls[-1][1] == expected
