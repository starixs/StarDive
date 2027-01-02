"""Offline regression tests for Windows Qwen3-ASR caching, PCM bounds and mirror fallback."""

from __future__ import annotations

import asyncio
import hashlib
import os
import sys
import types

import pytest

from freefall.audio import windows_asr


def _install_fake_model(monkeypatch, tmp_path, spec, payload_map=None):
    root = tmp_path / spec.replace(":", "-")
    repo, files = windows_asr.MODELS[spec]
    patched = {}
    for name in files:
        data = (payload_map or {}).get(name, f"{spec}:{name}".encode())
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        patched[name] = (len(data), hashlib.sha256(data).hexdigest())
    new_models = dict(windows_asr.MODELS)
    new_models[spec] = (repo, patched)
    monkeypatch.setattr(windows_asr, "MODELS", new_models)
    orig_folder = windows_asr.folder
    monkeypatch.setattr(windows_asr, "folder", lambda s: root if s == spec else orig_folder(s))
    return root, patched


def _fake_sherpa(monkeypatch, created):
    class FakeStream:
        def __init__(self):
            self.result = types.SimpleNamespace(text="language Chinese<asr_text>你好")

        def accept_waveform(self, rate, samples):
            self.rate = rate
            self.samples = samples

    class FakeRecognizer:
        @classmethod
        def from_qwen3_asr(cls, **kwargs):
            inst = cls()
            created.append(kwargs)
            return inst

        def create_stream(self):
            return FakeStream()

        def decode_stream(self, stream):
            pass

    mod = types.ModuleType("sherpa_onnx")
    mod.OfflineRecognizer = FakeRecognizer
    monkeypatch.setitem(sys.modules, "sherpa_onnx", mod)


def test_qwen_recognizer_reuses_cache_and_invalidates_on_change(monkeypatch, tmp_path):
    created = []
    _fake_sherpa(monkeypatch, created)
    small_root, _ = _install_fake_model(monkeypatch, tmp_path, windows_asr.SMALL)
    _install_fake_model(monkeypatch, tmp_path, windows_asr.LARGE)

    pcm = b"\x00\x00" * 1600
    assert asyncio.run(windows_asr.recognizer(windows_asr.SMALL).transcribe(pcm, 24000)) == "你好"
    assert asyncio.run(windows_asr.recognizer(windows_asr.SMALL).transcribe(pcm, 24000)) == "你好"
    assert len(created) == 1

    # Odd-length PCM must not raise ValueError.
    assert asyncio.run(windows_asr.recognizer(windows_asr.SMALL).transcribe(pcm + b"\x01", 24000)) == "你好"
    assert asyncio.run(windows_asr.recognizer(windows_asr.SMALL).transcribe(b"\x01", 24000)) == ""
    assert len(created) == 1

    # Switching model reloads once; removing model invalidates the cached recognizer.
    assert asyncio.run(windows_asr.recognizer(windows_asr.LARGE).transcribe(pcm, 24000)) == "你好"
    assert len(created) == 2

    target = small_root / "conv_frontend.onnx"
    st = target.stat()
    os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    assert asyncio.run(windows_asr.recognizer(windows_asr.SMALL).transcribe(pcm, 24000)) == "你好"
    assert len(created) == 3

    target.unlink()
    with pytest.raises(windows_asr.ModelError):
        asyncio.run(windows_asr.recognizer(windows_asr.SMALL).transcribe(pcm, 24000))


def test_install_falls_back_to_mirror_and_respects_https_hf_endpoint(monkeypatch, tmp_path):
    import httpx

    payload = b"qwen3-asr-test-payload"
    digest = hashlib.sha256(payload).hexdigest()
    repo = "example/qwen3-asr-test/resolve/rev1"
    patched_models = {windows_asr.SMALL: (repo, {"conv_frontend.onnx": (len(payload), digest)})}
    root = tmp_path / "install-mirror"
    monkeypatch.setattr(windows_asr, "MODELS", patched_models)
    monkeypatch.setattr(windows_asr, "folder", lambda spec: root)
    monkeypatch.setattr(windows_asr.time, "sleep", lambda _: None)
    monkeypatch.delenv("HF_ENDPOINT", raising=False)
    monkeypatch.delenv("FREEFALL_HF_ENDPOINT", raising=False)
    monkeypatch.delenv("STARDIVE_BLURT_ASR", raising=False)

    seen_urls = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if request.url.host == "huggingface.co":
            raise httpx.ConnectTimeout("primary unreachable", request=request)
        if request.url.host == "hf-mirror.com":
            return httpx.Response(
                206,
                content=payload,
                headers={"content-range": f"bytes 0-{len(payload) - 1}/{len(payload)}"},
            )
        raise AssertionError(f"unexpected host: {request.url}")

    transport = httpx.MockTransport(handler)
    orig_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: orig_client(transport=transport, **kw))

    progress_events = []
    windows_asr.install(windows_asr.SMALL, lambda d, t: progress_events.append((d, t)))
    assert (root / "conv_frontend.onnx").read_bytes() == payload
    assert any("huggingface.co" in u for u in seen_urls)
    assert any("hf-mirror.com" in u for u in seen_urls)
    assert progress_events[-1] == (len(payload), len(payload))

    # Non-HTTPS HF_ENDPOINT must be ignored; valid HTTPS override comes first.
    monkeypatch.setenv("HF_ENDPOINT", "http://evil.example")
    assert windows_asr._download_hosts() == windows_asr.DOWNLOAD_HOSTS
    monkeypatch.setenv("HF_ENDPOINT", "https://mirror.example/hf/")
    assert windows_asr._download_hosts() == ("https://mirror.example/hf", *windows_asr.DOWNLOAD_HOSTS)


def test_cancelled_waiter_skips_model_eviction_and_decode(monkeypatch, tmp_path):
    import threading

    created, decoded = [], []
    _fake_sherpa(monkeypatch, created)
    orig_decode_stream = sys.modules["sherpa_onnx"].OfflineRecognizer.decode_stream

    def tracking_decode_stream(self, stream):
        decoded.append(self)
        return orig_decode_stream(self, stream)

    monkeypatch.setattr(sys.modules["sherpa_onnx"].OfflineRecognizer, "decode_stream", tracking_decode_stream)
    _install_fake_model(monkeypatch, tmp_path, windows_asr.SMALL)
    _install_fake_model(monkeypatch, tmp_path, windows_asr.LARGE)
    windows_asr._clear_cache()

    pcm = b"\x00\x00" * 1600
    assert asyncio.run(windows_asr.recognizer(windows_asr.SMALL).transcribe(pcm, 24000)) == "你好"
    assert len(created) == 1 and len(decoded) == 1

    real_lock = windows_asr._cache_lock
    b_waiting = threading.Event()
    b_finished = threading.Event()

    class ObservingLock:
        def __enter__(self):
            b_waiting.set()
            real_lock.acquire()
            return self

        def __exit__(self, *exc):
            real_lock.release()
            b_finished.set()

    async def scenario():
        real_lock.acquire()
        try:
            monkeypatch.setattr(windows_asr, "_cache_lock", ObservingLock())
            task = asyncio.create_task(windows_asr.recognizer(windows_asr.LARGE).transcribe(pcm, 24000))
            assert await asyncio.to_thread(b_waiting.wait, 2.0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            real_lock.release()
        assert await asyncio.to_thread(b_finished.wait, 2.0)

    asyncio.run(scenario())
    assert len(created) == 1, "cancelled waiter must not evict warm model or load B"
    assert len(decoded) == 1, "cancelled waiter must not decode"
    assert windows_asr._cached_key is not None and windows_asr._cached_key[0] == windows_asr.SMALL


def test_cancelled_during_load_skips_stream_and_decode(monkeypatch, tmp_path):
    import threading

    created, streams, decoded = [], [], []
    _fake_sherpa(monkeypatch, created)
    rec_cls = sys.modules["sherpa_onnx"].OfflineRecognizer
    load_entered = threading.Event()
    allow_load_finish = threading.Event()
    worker_done = threading.Event()
    orig_from = rec_cls.from_qwen3_asr
    orig_create = rec_cls.create_stream

    @classmethod
    def blocking_from(cls, **kwargs):
        load_entered.set()
        assert allow_load_finish.wait(2.0)
        return orig_from.__func__(cls, **kwargs)

    def tracking_create(self):
        streams.append(self)
        return orig_create(self)

    def tracking_decode(self, stream):
        decoded.append(self)

    monkeypatch.setattr(rec_cls, "from_qwen3_asr", blocking_from)
    monkeypatch.setattr(rec_cls, "create_stream", tracking_create)
    monkeypatch.setattr(rec_cls, "decode_stream", tracking_decode)
    _install_fake_model(monkeypatch, tmp_path, windows_asr.SMALL)
    windows_asr._clear_cache()

    orig_decode = windows_asr.QwenTranscription._decode

    def wrapped_decode(self, *args, **kwargs):
        try:
            return orig_decode(self, *args, **kwargs)
        finally:
            worker_done.set()

    monkeypatch.setattr(windows_asr.QwenTranscription, "_decode", wrapped_decode)

    async def scenario():
        task = asyncio.create_task(windows_asr.recognizer(windows_asr.SMALL).transcribe(b"\x00\x00" * 1600, 24000))
        assert await asyncio.to_thread(load_entered.wait, 2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        allow_load_finish.set()
        assert await asyncio.to_thread(worker_done.wait, 2.0)

    asyncio.run(scenario())
    assert len(created) == 1
    assert not streams and not decoded


def test_idle_qwen_transcription_does_not_pin_replaced_or_cleared_recognizer(monkeypatch, tmp_path):
    import gc
    import weakref

    _install_fake_model(monkeypatch, tmp_path, windows_asr.SMALL)
    _install_fake_model(monkeypatch, tmp_path, windows_asr.LARGE)
    refs: list[weakref.ReferenceType] = []
    alive_during_next_init: list[bool] = []

    class FakeStream:
        def __init__(self):
            self.result = types.SimpleNamespace(text="<asr_text>ok")

        def accept_waveform(self, rate, samples):
            pass

    class FakeRecognizer:
        @classmethod
        def from_qwen3_asr(cls, **kwargs):
            if refs:
                gc.collect()
                alive_during_next_init.append(refs[-1]() is not None)
            inst = cls()
            refs.append(weakref.ref(inst))
            return inst

        def create_stream(self):
            return FakeStream()

        def decode_stream(self, stream):
            pass

    mod = types.ModuleType("sherpa_onnx")
    mod.OfflineRecognizer = FakeRecognizer
    monkeypatch.setitem(sys.modules, "sherpa_onnx", mod)
    windows_asr._clear_cache()

    idle_small = windows_asr.recognizer(windows_asr.SMALL)
    pcm = b"\x00\x00" * 1600
    assert asyncio.run(idle_small.transcribe(pcm, 24000)) == "ok"
    assert len(refs) == 1

    # Switching models must free the old 1-2.4 GB recognizer before loading the replacement,
    # even while `idle_small` remains alive.
    idle_large = windows_asr.recognizer(windows_asr.LARGE)
    assert asyncio.run(idle_large.transcribe(pcm, 24000)) == "ok"
    gc.collect()
    assert alive_during_next_init == [False]
    assert refs[0]() is None

    windows_asr._clear_cache()
    gc.collect()
    assert refs[1]() is None

    # Query/fragment HF_ENDPOINT must also be rejected.
    monkeypatch.setenv("HF_ENDPOINT", "https://mirror.example/hf?bad=1")
    assert windows_asr._download_hosts() == windows_asr.DOWNLOAD_HOSTS
