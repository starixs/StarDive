import importlib.util
import io
import json
import sys
from types import SimpleNamespace

import pytest

np = pytest.importorskip("numpy")

from freefall import cli  # noqa: E402
from freefall.audio import speaker_embedding as emb  # noqa: E402
from freefall.audio import speaker_profile as profiles  # noqa: E402
from freefall.server import session  # noqa: E402


@pytest.fixture
def store(monkeypatch, tmp_path):
    backend = profiles.MemoryProfileBackend()
    monkeypatch.setattr(profiles, "KeychainProfileBackend", lambda: backend)
    monkeypatch.setattr(session, "_default_mac_speaker_store", profiles.MacSpeakerProfileStore)
    monkeypatch.setenv("FREEFALL_MODELS_DIR", str(tmp_path))
    original = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda n: True if n == "sherpa_onnx" else original(n))
    return backend


def test_management(store, monkeypatch, capsys, tmp_path):
    def run(*args):
        assert cli.main(["speaker-profile", *args]) == 0
        return json.loads(capsys.readouterr().out)

    assert not run("status")["models_ready"]
    assert session._mac_speaker_encoder(None) is None
    monkeypatch.setattr(emb, "models_ready", lambda root: root == tmp_path)
    monkeypatch.setattr(emb, "_sherpa", lambda: pytest.fail("disabled profile loaded runtime"))

    def encode(self, pcm):
        assert self.root == tmp_path and len(pcm) == 320000
        return np.ones(emb.DIM, dtype=np.float32) / np.sqrt(emb.DIM)

    monkeypatch.setattr(emb.SpeakerEncoder, "enroll_16k", encode)
    for rate in (24000, 16000):
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(bytes(rate * 20))))
        status = run("enroll", "--rate", str(rate))
        assert status["enrolled"] and not status["enabled"]
        assert session._mac_speaker_encoder(None) is None
        assert run("toggle", "on")["enabled"]
    monkeypatch.setattr(emb, "_sherpa", lambda: None)
    assert session._mac_speaker_encoder(None)[1].root == tmp_path
    monkeypatch.setattr(emb, "models_ready", lambda root: False)
    with pytest.raises(emb.SpeakerModelUnavailableError):
        session._mac_speaker_encoder(None)
    assert not run("toggle", "off")["enabled"]
    assert cli.main(["speaker-profile", "toggle", "on"]) == 1
    assert capsys.readouterr().out.startswith("error ")
    store.write(b"bad")
    status = run("status")
    assert status["broken"] and status["error"]
    assert not run("delete")["enrolled"] and store.read() is None


@pytest.mark.parametrize("size", [10, 480001, 768001])
def test_invalid_pcm(store, monkeypatch, capsys, size):
    monkeypatch.setattr(emb, "models_ready", lambda root: True)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(bytes(size))))
    assert cli.main(["speaker-profile", "enroll"]) == 1
    assert capsys.readouterr().out.startswith("error ") and store.read() is None


def test_prepare(store, monkeypatch, capsys):
    monkeypatch.setattr(emb, "prepare_models", lambda root, progress: progress(0.5))
    assert cli.main(["speaker-profile", "prepare"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[:2] == ["progress 0.50", "ready"]
    assert not json.loads(lines[2])["enrolled"]
    monkeypatch.setattr(importlib.util, "find_spec", lambda n: None)
    assert cli.main(["speaker-profile", "prepare"]) == 1
    assert "sherpa-onnx" in capsys.readouterr().out


def test_per_mic_uid_isolation(monkeypatch, capsys, tmp_path):
    backends: dict[str, profiles.MemoryProfileBackend] = {}

    def make_backend(*, mic_uid=None):
        acct = profiles.speaker_account_for_mic(mic_uid)
        return backends.setdefault(acct, profiles.MemoryProfileBackend())

    monkeypatch.setattr(profiles, "KeychainProfileBackend", make_backend)
    monkeypatch.setattr(
        session,
        "_default_mac_speaker_store",
        lambda mic_uid=None: (
            profiles.MacSpeakerProfileStore(mic_uid=mic_uid) if mic_uid else profiles.MacSpeakerProfileStore()
        ),
    )
    monkeypatch.setenv("FREEFALL_MODELS_DIR", str(tmp_path))
    monkeypatch.setattr(emb, "models_ready", lambda root: root == tmp_path)
    monkeypatch.setattr(emb, "_sherpa", lambda: None)
    original = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda n: True if n == "sherpa_onnx" else original(n))
    monkeypatch.setattr(
        emb.SpeakerEncoder,
        "enroll_16k",
        lambda self, pcm: np.ones(emb.DIM, dtype=np.float32) / np.sqrt(emb.DIM),
    )

    assert profiles.speaker_account_for_mic(None) == "owner-cam-v1"
    assert profiles.speaker_account_for_mic("default") == "owner-cam-v1"
    lav_acct = profiles.speaker_account_for_mic("DJI:Wireless-Mic-Rx:SERIAL123")
    mac_acct = profiles.speaker_account_for_mic("BuiltInMicrophoneDevice")
    assert lav_acct.startswith("owner-v1-") and "SERIAL123" not in lav_acct
    assert mac_acct.startswith("owner-v1-") and mac_acct != lav_acct

    def run(*args):
        assert cli.main(["speaker-profile", *args]) == 0
        return json.loads(capsys.readouterr().out)

    # Enroll & enable on wireless mic only.
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(bytes(24000 * 20))))
    enrolled = run("enroll", "--rate", "24000", "--mic-uid", "DJI:Wireless-Mic-Rx:SERIAL123")
    assert enrolled["enrolled"] and not enrolled["enabled"]
    assert enrolled["mic_uid"] == "DJI:Wireless-Mic-Rx:SERIAL123"
    assert run("toggle", "on", "--mic-uid", "DJI:Wireless-Mic-Rx:SERIAL123")["enabled"]

    # Switching to built-in Mac mic must NOT reuse the wireless mic template.
    mac_status = run("status", "--mic-uid", "BuiltInMicrophoneDevice")
    assert not mac_status["enrolled"] and not mac_status["enabled"]
    assert mac_status["mic_uid"] == "BuiltInMicrophoneDevice"

    # Session loader resolves per-mic slot strictly.
    assert session._mac_speaker_encoder(None, mic_uid="DJI:Wireless-Mic-Rx:SERIAL123") is not None
    assert session._mac_speaker_encoder(None, mic_uid="BuiltInMicrophoneDevice") is None
    assert session._mac_speaker_encoder(None, mic_uid="default") is None

    # Blank --mic-uid is rejected cleanly.
    assert cli.main(["speaker-profile", "status", "--mic-uid", "   "]) == 1
    assert capsys.readouterr().out.startswith("error ")
