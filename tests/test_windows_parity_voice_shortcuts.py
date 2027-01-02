"""Wave 3 parity tests: per-mic Windows voiceprint isolation and Windows SQLite ACL hardening."""

from __future__ import annotations

import asyncio
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from freefall.audio.speaker_profile import (
    WINDOWS_PROFILE_NAME,
    DpapiProfileBackend,
    SpeakerProfileError,
    default_windows_profile_path,
)
from freefall.stardive.context import (
    _WINDOWS_SID_RE,
    ColdMemoryStore,
    _current_windows_user_sid,
    _windows_owner_sddl,
)


def _fake_dpapi(data: bytes, *, protect: bool) -> bytes:
    prefix = b"DPAPI:"
    if protect:
        return prefix + data
    assert data.startswith(prefix)
    return data[len(prefix) :]


def test_windows_speaker_profile_isolates_per_mic_uid_with_legacy_fallback(tmp_path):
    """Windows DPAPI speaker profiles isolate per mic_uid while falling back cleanly to legacy single file."""
    legacy = default_windows_profile_path(tmp_path)
    assert legacy == tmp_path / WINDOWS_PROFILE_NAME

    mic_a = default_windows_profile_path(tmp_path, mic_uid="usb-mic-alpha")
    mic_b = default_windows_profile_path(tmp_path, mic_uid="bt-mic-beta")
    assert mic_a != legacy
    assert mic_b != legacy
    assert mic_a != mic_b
    assert mic_a.name.startswith("speaker-eres2netv2-v1-")
    assert mic_a.name.endswith(".bin")

    # Save legacy template first; mic-a should read it as seamless fallback before re-enrollment.
    legacy_backend = DpapiProfileBackend(legacy, protect_fn=_fake_dpapi)
    legacy_backend.write(b"legacy-owner-template")

    backend_a = DpapiProfileBackend(mic_a, fallback_path=legacy, protect_fn=_fake_dpapi)
    assert backend_a.read() == b"legacy-owner-template"

    # Enrolling on mic-a writes only to mic-a's isolated path, leaving legacy and mic-b untouched.
    backend_a.write(b"mic-a-owner-template")
    assert mic_a.is_file()
    assert not mic_b.is_file()
    assert backend_a.read() == b"mic-a-owner-template"

    backend_b = DpapiProfileBackend(mic_b, fallback_path=legacy, protect_fn=_fake_dpapi)
    assert backend_b.read() == b"legacy-owner-template"

    # Deleting mic-a clears both mic-a and its legacy fallback so delete never resurrects the legacy voiceprint.
    backend_a.delete()
    assert not mic_a.exists()
    assert not legacy.exists()
    assert backend_a.read() is None

    # Deleting when only the legacy fallback exists also removes it cleanly.
    legacy_backend.write(b"legacy-only-template")
    assert backend_b.read() == b"legacy-only-template"
    backend_b.delete()
    assert not legacy.exists()
    assert backend_b.read() is None


def test_windows_dpapi_delete_rejects_symlinks_non_regular_and_never_resurrects_on_error(tmp_path, monkeypatch):
    """DpapiProfileBackend.delete() validates both paths before any unlink and deletes fallback first."""
    legacy = default_windows_profile_path(tmp_path)
    mic_a = default_windows_profile_path(tmp_path, mic_uid="usb-mic-alpha")

    # 1. Non-regular fallback (directory) must fail BEFORE touching primary.
    legacy.mkdir()
    backend = DpapiProfileBackend(mic_a, fallback_path=legacy, protect_fn=_fake_dpapi)
    backend.write(b"primary-data")
    with pytest.raises(SpeakerProfileError, match="non-regular|symlink"):
        backend.delete()
    assert mic_a.is_file()
    legacy.rmdir()

    # 2. Symlink fallback (when supported) must fail BEFORE touching primary.
    victim = tmp_path / "victim.bin"
    victim.write_bytes(b"keep")
    try:
        legacy.symlink_to(victim)
    except OSError:
        legacy.write_bytes(b"DPAPI:legacy")
    else:
        with pytest.raises(SpeakerProfileError, match="symlink"):
            backend.delete()
        assert mic_a.is_file()
        assert victim.read_bytes() == b"keep"
        legacy.unlink()
        legacy.write_bytes(b"DPAPI:legacy")

    # 3. Fallback unlink OSError aborts before deleting primary (never resurrects legacy!).
    orig_unlink = Path.unlink

    def fail_on_fallback(self, *args, **kwargs):
        if self == legacy:
            raise PermissionError("locked fallback")
        return orig_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_on_fallback)
    with pytest.raises(SpeakerProfileError, match="Cannot delete"):
        backend.delete()
    assert mic_a.is_file()
    assert backend.read() == b"primary-data"


def test_windows_live_start_propagates_resolved_mic_uid_to_speaker_encoder(monkeypatch, tmp_path):
    """Windows live_start resolves MicProfileStore.active_mic_uid before calling _windows_speaker_encoder."""
    from freefall.audio.mic_calibration import MicProfileStore
    from freefall.config import RAIXIS_SEED, Config
    from freefall.server import session as session_mod

    monkeypatch.delenv("STARDIVE_WINDOWS_MIC", raising=False)
    monkeypatch.delenv("FREEFALL_MIC_UID", raising=False)
    store = MicProfileStore(tmp_path)
    store.select_mic("usb-desk-mic-99", "USB Desk Mic")

    seen_mic_uids: list[str | None] = []

    def spy_encoder(speaker_store, *, data_dir=None, use_saved=False, mic_uid=None):
        seen_mic_uids.append(mic_uid)
        return None

    class _FakeQwenDirect:
        def __init__(self, sess, spec, **kwargs):
            self._closed = False
            self._interrupt_seq = 0
            self.backend = SimpleNamespace(name=spec, max_fps=4)

        async def start(self):
            return None

        async def close(self):
            self._closed = True

        def cancel_tools(self):
            return []

    class _FakeGate:
        detector = SimpleNamespace(backend="firered")

    async def _run():
        cfg = Config(provider=RAIXIS_SEED, decider="local", stt="none")
        cfg.data_dir = str(tmp_path)
        s = session_mod.Session(cfg, ws=None)
        s.owner = True
        s.owner_proof = "a" * 64
        s.platform = "windows"
        s.capabilities.update({"live", "voice.out"})
        monkeypatch.setattr("freefall.live.qwen_direct.QwenDirectLiveAgent", _FakeQwenDirect)
        monkeypatch.setattr(session_mod, "_windows_speaker_encoder", spy_encoder)
        monkeypatch.setattr(s, "_make_live_audio_gate", lambda _settings: _FakeGate())
        try:
            await s.live_start("raixis-realtime:qwen3.8-omni-flash-realtime", speak=False)
        finally:
            await s.close()

    asyncio.run(_run())
    assert seen_mic_uids == ["usb-desk-mic-99"]


def test_sqlite_context_windows_acl_sddl_restricts_to_owner_and_system(tmp_path):
    """Windows SQLite store uses protected owner+SYSTEM-only SDDL and applies it on win32."""
    sddl = _windows_owner_sddl("S-1-5-21-100-200-300-1001")
    assert sddl == "D:P(A;;FA;;;S-1-5-21-100-200-300-1001)(A;;FA;;;SY)"
    assert _windows_owner_sddl("") == "D:P(A;;FA;;;OW)(A;;FA;;;SY)"
    assert _windows_owner_sddl("bad-sid;inject") == "D:P(A;;FA;;;OW)(A;;FA;;;SY)"

    db_path = tmp_path / "stardive-memory.sqlite"
    store = ColdMemoryStore(db_path)
    try:
        store.upsert_task("t1", "test")
        if sys.platform == "win32":
            user_sid = _current_windows_user_sid()
            assert _WINDOWS_SID_RE.fullmatch(user_sid), f"expected real Win32 user SID, got {user_sid!r}"
            assert store._wal_hardened is True
            for target in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
                assert target.exists(), f"missing SQLite file {target}"
                # Read the saved DACL, independent of the console code page and localized account names.
                acl = tmp_path / f"{target.name}.acl"
                try:
                    subprocess.run(["icacls", str(target), "/save", str(acl), "/q"], check=True, capture_output=True)
                    _, dacl = acl.read_text(encoding="utf-16-le").splitlines()
                finally:
                    acl.unlink(missing_ok=True)
                assert dacl.startswith("D:P")
                grants = re.findall(r"\([^)]+\)", dacl)
                assert sorted(grants) == sorted([f"(A;;FA;;;{user_sid})", "(A;;FA;;;SY)"])
    finally:
        store.close()

    if sys.platform == "win32":
        # Clean close checkpoints and removes -wal/-shm; reopening must keep _wal_hardened=False
        # until the first write recreates and hardens both sidecars.
        reopened = ColdMemoryStore(db_path)
        try:
            if not Path(f"{db_path}-wal").exists():
                assert reopened._wal_hardened is False
            reopened.upsert_task("t2", "after-reopen")
            assert reopened._wal_hardened is True
        finally:
            reopened.close()
