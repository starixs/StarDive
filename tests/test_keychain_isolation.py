"""Regression tests for macOS Keychain test isolation and fail-closed default-keychain guards.

Ensures:
1. Offline pytest runs never invoke `/usr/bin/security` or touch host Keychain/DPAPI/home key files.
2. When macOS has no default Keychain (e.g. ephemeral HOME, sandbox, or headless environment),
   memory-key custody, Raixis Keychain writes, and speaker-profile Keychain writes fail closed
   before invoking `/usr/bin/security -i` or `SecKeychainAddGenericPassword`, preventing blocking
   SecurityAgent "A keychain cannot be found to store ..." dialogs.
3. When `FREEFALL_KEYCHAIN_OWNER=app` is set without an injected `memory_key`, the brain process
   refuses to fall back to `/usr/bin/security`.
"""

from __future__ import annotations

import asyncio
import ctypes as ct
import subprocess
import sys
from pathlib import Path

import pytest

from freefall import raixis_auth
from freefall.audio.speaker_profile import KeychainProfileBackend, SpeakerProfileError
from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import Session
from freefall.stardive.adapters import qwen_realtime
from freefall.stardive import context as sd_context
from freefall.stardive.context import ColdMemoryStore, KeychainUnavailableError, load_or_create_local_key


class _NoopWS:
    async def send(self, raw) -> None:
        return None


def _forbid_security_popen(monkeypatch: pytest.MonkeyPatch) -> None:
    real_popen = subprocess.Popen

    def guarded(args, *a, **kw):
        first = args[0] if isinstance(args, (list, tuple)) and args else str(args)
        if "security" in str(first):
            raise AssertionError(f"must not invoke security CLI: {args!r}")
        return real_popen(args, *a, **kw)

    monkeypatch.setattr(subprocess, "Popen", guarded)


def test_conftest_isolates_encrypted_cold_memory_store_from_host_keychain(tmp_path, monkeypatch):
    """Default pytest fixture keeps encrypted ColdMemoryStore completely offline even under an empty HOME."""
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    monkeypatch.setenv("HOME", str(empty_home))
    monkeypatch.setenv("USERPROFILE", str(empty_home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: empty_home))
    _forbid_security_popen(monkeypatch)

    db_path = tmp_path / "isolated.sqlite"
    store = ColdMemoryStore(db_path, encrypt=True)
    store.upsert_task("scope/voice_goal", "Offline isolated goal", "active")
    store.close()

    reopened = ColdMemoryStore(db_path, encrypt=True)
    tasks = reopened.list_tasks(prefix="scope/")
    reopened.close()
    assert len(tasks) == 1
    assert tasks[0]["title"] == "Offline isolated goal"
    assert not (empty_home / ".local" / "share" / "stardive" / ".stardive_mem.key").exists()
    assert not (empty_home / ".stardive" / ".stardive_mem.dpapi").exists()


def test_memory_key_fails_closed_without_default_keychain_and_degrades_agent_to_ram(tmp_path, monkeypatch):
    """Without a default macOS Keychain, memory key lookup/save fails closed without invoking security -i."""
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    monkeypatch.delenv("STARDIVE_MEMORY_KEY", raising=False)
    monkeypatch.setenv("HOME", str(empty_home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: empty_home))
    _forbid_security_popen(monkeypatch)

    if sys.platform == "darwin":
        # Real macOS probe under an empty HOME must detect missing default Keychain non-interactively.
        assert raixis_auth.has_macos_default_keychain() is False
    else:
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr(raixis_auth, "has_macos_default_keychain", lambda: False)

    with pytest.raises(KeychainUnavailableError) as exc_info:
        load_or_create_local_key(use_keychain=True, keychain_service="com.starixs.TestNoDefault")
    assert exc_info.value.returncode == -25307
    assert not (empty_home / ".local" / "share" / "stardive" / ".stardive_mem.key").exists()

    assert sd_context._save_keychain_key("com.starixs.TestNoDefault", "stardive-memory-key", b"K" * 32) is False

    # Live agent must catch KeychainUnavailableError and degrade cleanly to `:memory:` without blocking.
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    session = Session(Config(provider="fake:scripted", decider="local", stt="none", data_dir=str(data_dir)), _NoopWS())
    try:
        session.owner = True
        session.set_memory("偏好：简洁", enabled=True)
        agent = QwenDirectLiveAgent(session, adapter=qwen_realtime.QwenRealtimeAdapter("offline"))
        try:
            assert agent._managed_disk_db is False
            assert agent.context.store.path == ":memory:"
            assert not (data_dir / "stardive-memory.sqlite").exists()
        finally:
            asyncio.run(agent.close())
    finally:
        session.tasks.close()


def test_memory_key_refuses_security_cli_when_app_owns_keychain(tmp_path, monkeypatch):
    """When FREEFALL_KEYCHAIN_OWNER=app and no memory_key arrived over stdin, never shell out to security."""
    monkeypatch.delenv("STARDIVE_MEMORY_KEY", raising=False)
    monkeypatch.setenv("FREEFALL_KEYCHAIN_OWNER", "app")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(sys, "platform", "darwin")
    _forbid_security_popen(monkeypatch)

    with pytest.raises(KeychainUnavailableError, match="StarDive.app"):
        load_or_create_local_key(use_keychain=True, keychain_service="com.starixs.TestAppOwned")
    assert sd_context._save_keychain_key("com.starixs.TestAppOwned", "stardive-memory-key", b"K" * 32) is False
    assert not (tmp_path / ".local" / "share" / "stardive" / ".stardive_mem.key").exists()


def test_macos_keychain_store_save_fails_closed_without_default_keychain(tmp_path, monkeypatch):
    """MacOSKeychainStore.save() must refuse to invoke `/usr/bin/security -i` when no default Keychain exists."""
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    monkeypatch.setenv("HOME", str(empty_home))
    _forbid_security_popen(monkeypatch)

    if sys.platform != "darwin":
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr(raixis_auth, "has_macos_default_keychain", lambda: False)

    store = raixis_auth.MacOSKeychainStore(service="com.starixs.TestNoDefault", account="RAIXIS_TEST_SESSION")
    session = raixis_auth.RaixisSession(
        access_token="tok-access-1234",
        refresh_token="tok-refresh-5678",
        expires_at=4_102_444_800.0,
    )
    with pytest.raises(raixis_auth.RaixisAuthError, match="default Keychain"):
        store.save(session)


def test_speaker_profile_keychain_write_fails_closed_without_default_keychain(monkeypatch):
    """KeychainProfileBackend.write() must check SecKeychainCopyDefault before SecKeychainAddGenericPassword."""
    calls: list[str] = []

    class FakeFn:
        def __init__(self, impl):
            self._impl = impl
            self.argtypes = None
            self.restype = None

        def __call__(self, *args):
            return self._impl(*args)

    class FakeLib:
        def __init__(self, copy_default_status: int, *, default_handle: int | None = 0x1234):
            self._copy_default_status = copy_default_status
            self._default_handle = default_handle
            self.add_keychain_arg = None
            self.SecKeychainFindGenericPassword = FakeFn(self._find)
            self.SecKeychainAddGenericPassword = FakeFn(self._add)
            self.SecKeychainItemModifyAttributesAndData = FakeFn(lambda *_a: 0)
            self.SecKeychainItemDelete = FakeFn(lambda *_a: 0)
            self.SecKeychainItemFreeContent = FakeFn(lambda *_a: 0)
            self.SecKeychainCopyDefault = FakeFn(self._copy_default)
            self.CFRelease = FakeFn(self._release)

        def _find(self, *args):
            calls.append("find")
            return -25300  # errSecItemNotFound

        def _copy_default(self, out_ptr):
            calls.append("copy_default")
            if self._copy_default_status == 0 and self._default_handle is not None:
                out_ptr._obj.value = self._default_handle
            return self._copy_default_status

        def _add(self, *args):
            calls.append("add")
            self.add_keychain_arg = args[0]
            if self._copy_default_status != 0 or self._default_handle is None:
                raise AssertionError("SecKeychainAddGenericPassword must not be called without a default Keychain")
            return 0

        def _release(self, *args):
            calls.append("release")
            return None

    # 1. Missing default Keychain -> fails closed before SecKeychainAddGenericPassword.
    fake_missing = FakeLib(copy_default_status=-25307)
    monkeypatch.setattr(ct, "CDLL", lambda _path: fake_missing)
    backend = KeychainProfileBackend()
    with pytest.raises(SpeakerProfileError, match="-25307"):
        backend.write(b"synthetic-voiceprint")
    assert calls == ["find", "copy_default"]

    # 2. Zero status with NULL keychain handle -> fails closed without calling CFRelease or Add.
    calls.clear()
    fake_null = FakeLib(copy_default_status=0, default_handle=None)
    monkeypatch.setattr(ct, "CDLL", lambda _path: fake_null)
    with pytest.raises(SpeakerProfileError, match="-25307"):
        KeychainProfileBackend().write(b"synthetic-voiceprint")
    assert calls == ["find", "copy_default"]

    # 3. Default Keychain present -> passes default handle to Add and releases it in finally.
    calls.clear()
    fake_ok = FakeLib(copy_default_status=0, default_handle=0x1234)
    monkeypatch.setattr(ct, "CDLL", lambda _path: fake_ok)
    backend_ok = KeychainProfileBackend()
    backend_ok.write(b"synthetic-voiceprint")
    assert calls == ["find", "copy_default", "add", "release"]
    assert isinstance(fake_ok.add_keychain_arg, ct.c_void_p) and fake_ok.add_keychain_arg.value == 0x1234


def test_has_macos_default_keychain_cdll_fallback_and_no_cache_poisoning(monkeypatch):
    """Monkeypatched ctypes.CDLL never poisons global cache, handles NULL/errors, and falls back to CLI probe."""
    monkeypatch.setattr(sys, "platform", "darwin")

    # 1. CDLL raising OSError falls back to `/usr/bin/security default-keychain` without poisoning global cache.
    cli_calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        cli_calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="no default keychain")

    monkeypatch.setattr(ct, "CDLL", lambda _path: (_ for _ in ()).throw(OSError("dlopen blocked")))
    monkeypatch.setattr(subprocess, "run", fake_run)
    assert raixis_auth.has_macos_default_keychain() is False
    assert cli_calls == [["/usr/bin/security", "default-keychain"]]
    assert raixis_auth._MACOS_KEYCHAIN_LIBS_FAILED is False

    # 2. Zero status with NULL keychain ref returns False without calling CFRelease.
    released: list[object] = []

    class NullRefFn:
        def __init__(self, impl):
            self._impl = impl
            self.argtypes = None
            self.restype = None

        def __call__(self, *args):
            return self._impl(*args)

    class NullRefLib:
        def __init__(self):
            self.SecKeychainCopyDefault = NullRefFn(lambda _out_ptr: 0)
            self.CFRelease = NullRefFn(lambda ref: released.append(ref))

    monkeypatch.setattr(ct, "CDLL", lambda _path: NullRefLib())
    assert raixis_auth.has_macos_default_keychain() is False
    assert released == []

    # 3. SecKeychainCopyDefault raising OSError fails closed to False.
    class RaisingLib:
        def __init__(self):
            self.SecKeychainCopyDefault = NullRefFn(lambda _out_ptr: (_ for _ in ()).throw(OSError("boom")))
            self.CFRelease = NullRefFn(lambda ref: released.append(ref))

    monkeypatch.setattr(ct, "CDLL", lambda _path: RaisingLib())
    assert raixis_auth.has_macos_default_keychain() is False
    assert released == []
