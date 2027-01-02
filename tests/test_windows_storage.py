"""Offline Windows storage regression tests with disposable profiles."""

import importlib.util
import json
import os
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from freefall.server import windows_memory as wm


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    if sys.platform != "win32":
        monkeypatch.setattr(wm, "_windows_session_bytes", lambda data, **kw: data[::-1])
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setitem(
        sys.modules,
        "native",
        SimpleNamespace(
            apps=None,
            dismissible_dialog=None,
            focus_bound_app=None,
            prepare_bound_app=None,
            screens=None,
            u=None,
        ),
    )
    src = Path(__file__).resolve().parents[1] / "clients/windows-app/bridge.py"
    spec = importlib.util.spec_from_file_location("storage_bridge", src)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def append(bridge, text="new", *, status="done", result="ok", started=None):
    started_ts = time.time() if started is None else started
    entry = dict(
        id=uuid.uuid4().hex,
        title=text,
        status=status,
        mode="drive",
        provider="raixis",
        scope="",
        result=result,
        startedAt=int(started_ts * 1000),
        durationMs=max(0, int((time.time() - started_ts) * 1000)),
    )
    try:
        bridge._history_transaction("append", entry)
    except (OSError, ValueError, RecursionError):
        bridge._stage_history(entry)


def seed(bridge, n=50):
    path = bridge._history_path()
    bridge._save_history([dict(id=str(i), title="old", status="done", startedAt=n - i) for i in range(n)])
    return path


def test_permission_failure_preserves_50_and_recovers_once(bridge, monkeypatch):
    path = seed(bridge)
    before = path.read_bytes()
    with monkeypatch.context() as mp:
        original = Path.open

        def deny(self, mode="r", *args, **kwargs):
            if self == path and "r" in mode:
                raise PermissionError
            return original(self, mode, *args, **kwargs)

        mp.setattr(Path, "open", deny)
        append(bridge)
        with pytest.raises(bridge.Failure):
            bridge.handle_history({"action": "list"})
        with pytest.raises(bridge.Failure):
            bridge.handle_history({"action": "clear"})
    assert path.read_bytes() == before
    for _ in range(2):
        items = bridge.handle_history({"action": "list"})["items"]
        assert len(items) == 51
        assert items[0]["title"] == "new"
        assert items[1:] == json.loads(before)


@pytest.mark.parametrize("bad", [b"", b"{", b"{}", b"[null]", b"[{}]"])
def test_bad_history_is_not_empty(bridge, bad):
    path = seed(bridge)
    path.write_bytes(bad)
    append(bridge)
    assert path.read_bytes() == bad


@pytest.mark.parametrize(
    "change",
    [
        dict(action="add", text="use blue"),
        dict(action="edit", old_text="use red", text="use blue"),
        dict(action="remove", kind="preferences", text="use red"),
        dict(action="toggle", enabled=False),
        dict(action="clear"),
    ],
)
def test_bridge_memory_write_uses_one_locked_snapshot(bridge, monkeypatch, change):
    monkeypatch.setattr(bridge, "is_official_build", lambda: False)
    store = wm.Memory("ark")
    store.update(dict(action="add", text="use red"))
    before = store.path.read_bytes()
    with (
        patch.object(wm.storage, "locked", wraps=wm.storage.locked) as locked,
        patch.object(wm, "_windows_session_bytes", wraps=wm._windows_session_bytes) as crypt,
        patch.object(wm.storage, "replace", wraps=wm.storage.replace) as replace,
    ):
        result = bridge.run(dict(op="memory", provider="ark", **change))
        locked.assert_called_once_with(store.path)
        assert [call.kwargs["protect"] for call in crypt.call_args_list] == [False, True]
        replace.assert_called_once_with(store.path, store.path.read_bytes(), before)
    assert result == wm.Memory("ark").snapshot()


def test_stale_memory_cannot_lose_preferences_or_override_opt_out(bridge):
    session = wm.Memory("ark")
    settings = wm.Memory("ark")
    settings.update(dict(action="add", text="use blue"))
    session.record("report")
    assert wm.Memory("ark").preferences == ["use blue"]
    settings.update(dict(action="toggle", enabled=False))
    session.record("ignored")
    reopened = wm.Memory("ark")
    assert not reopened.enabled and reopened.tasks == ["report"]


def test_retention(bridge):
    path = seed(bridge, 200)
    append(bridge)
    assert len(json.loads(path.read_bytes())) == 200


def test_failed_replace_and_decrypt_keep_memory(bridge, monkeypatch):
    store = wm.Memory("ark")
    store.record("first")
    before = store.path.read_bytes()
    with monkeypatch.context() as mp:

        def fail(*args):
            raise PermissionError

        mp.setattr(wm.storage, "_publish", fail)
        with pytest.raises(PermissionError):
            store.update(dict(action="clear"))
    assert store.tasks == ["first"]
    assert store.path.read_bytes() == before
    assert not list(store.path.parent.glob("*.tmp"))
    store.path.write_bytes(b"invalid")
    with pytest.raises((ValueError, OSError)):
        store.record("second")
    monkeypatch.setattr(bridge, "is_official_build", lambda: False)
    with pytest.raises(bridge.Failure, match="读取或解密失败"):
        bridge.run(dict(op="memory", provider="ark", action="clear"))
    assert store.path.read_bytes() == b"invalid"


def test_timeout_preserves_data_and_pending_is_not_replayed_after_clear(bridge, monkeypatch):
    path = seed(bridge)
    before = path.read_bytes()
    with wm.storage.locked(path), monkeypatch.context() as mp:
        ticks = iter([0, 3])
        mp.setattr(wm.storage, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
        append(bridge)
    assert path.read_bytes() == before
    assert len(bridge.handle_history({})["items"]) == 51
    bridge.handle_history({"action": "clear"})
    assert not bridge.handle_history({})["items"]


def test_old_byte_thresholds_do_not_discard_valid_records(bridge):
    memory = wm.Memory("ark")
    data = dict(enabled=True, tasks=["first"], preferences=[])
    raw = memory.tag + b" " * (256 * 1024) + json.dumps(data).encode()
    memory.path.write_bytes(wm._windows_session_bytes(raw, protect=True))
    assert wm.Memory("ark").tasks == ["first"]
    path = seed(bridge)
    path.write_bytes(b" " * (512 * 1024) + path.read_bytes())
    append(bridge)
    assert len(bridge.handle_history({})["items"]) == 51


@pytest.mark.skipif(os.name != "nt", reason="Windows security descriptor")
def test_windows_private_acl_and_shared_directory_rejected(bridge):
    import win32security as sec

    path = seed(bridge)
    before = path.read_bytes()
    assert len(bridge.handle_history({})["items"]) == 50
    for target in (path, path.parent, path.with_suffix(".lock")):
        sd = sec.GetFileSecurity(str(target), sec.OWNER_SECURITY_INFORMATION | sec.DACL_SECURITY_INFORMATION)
        acl = sd.GetSecurityDescriptorDacl()
        assert acl.GetAceCount() == 1
        assert acl.GetAce(0)[2] == sd.GetSecurityDescriptorOwner()
    directory = str(path.parent)
    original = sec.GetFileSecurity(directory, sec.DACL_SECURITY_INFORMATION)
    try:
        acl = original.GetSecurityDescriptorDacl()
        acl.AddAccessAllowedAce(sec.ACL_REVISION, 2, sec.CreateWellKnownSid(sec.WinWorldSid))
        modified = sec.SECURITY_DESCRIPTOR()
        modified.SetSecurityDescriptorDacl(True, acl, False)
        sec.SetFileSecurity(directory, sec.DACL_SECURITY_INFORMATION, modified)
        with pytest.raises(PermissionError):
            wm.Memory("ark")
        with pytest.raises(bridge.Failure):
            bridge.handle_history({"action": "clear"})
        assert path.read_bytes() == before
    finally:
        sec.SetFileSecurity(directory, sec.DACL_SECURITY_INFORMATION, original)


def test_vanishing_file_cannot_reset_opt_out_or_history(bridge, monkeypatch):
    path = seed(bridge)
    memory = wm.Memory("ark")
    memory.update(dict(action="add", text="original"))
    memory.update(dict(action="toggle", enabled=False))
    old = {file: file.read_bytes() for file in (path, memory.path)}
    calls = dict.fromkeys(old, 0)
    original = Path.lstat

    def temporarily_missing(file):
        if file in calls:
            calls[file] += 1
            if calls[file] == 2:
                moved = file.rename(file.with_suffix(".away"))
                try:
                    return original(file)
                finally:
                    moved.rename(file)
        return original(file)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "lstat", temporarily_missing)
        append(bridge)
        with pytest.raises(OSError):
            memory.record("blocked")
    for file, data in old.items():
        assert file.read_bytes() == data
    assert not wm.Memory("ark").enabled
    assert len(bridge.handle_history({})["items"]) == 51


@pytest.mark.parametrize("initial", [0, 50])
def test_external_write_before_publish_is_not_overwritten(bridge, monkeypatch, initial):
    path = seed(bridge, initial) if initial else bridge._history_path()
    original = os.fsync
    injected = False

    def change(fd):
        nonlocal injected
        original(fd)
        if not injected:
            injected = True
            rows = json.loads(path.read_bytes()) if initial else []
            rows.append(dict(id="other", title="external"))
            path.write_text(json.dumps(rows), encoding="utf-8")

    with monkeypatch.context() as mp:
        mp.setattr(os, "fsync", change)
        append(bridge)
    assert injected
    rows = bridge.handle_history({})["items"]
    assert len(rows) == initial + 2
    assert {"external", "new"} <= {row["title"] for row in rows}


def test_rewind_and_conflicting_pending_id(bridge):
    path = seed(bridge, 200)
    old = json.loads(path.read_bytes())
    old[0]["id"] = "a" * 32
    path.write_text(json.dumps(old), encoding="utf-8")
    pending = path.with_name(".task-pending-" + "a" * 32 + ".json")
    pending.write_text(json.dumps(dict(old[0], title="different", startedAt=0)), encoding="utf-8")
    append(bridge, "after rollback", status="done", result="", started=0)
    for _ in range(2):
        items = bridge.handle_history({})["items"]
        assert [x["title"] for x in items[:2]] == ["after rollback", "different"]
        assert items[2:] == old[:198]
        assert len({x["id"] for x in items}) == 200
    assert not pending.exists()


@pytest.mark.parametrize("action", ["recover", "read", "clear", "disable"])
def test_encrypted_retry_respects_privacy_and_unknown_fields(bridge, monkeypatch, action):
    store = wm.Memory("ark")
    data = dict(store.snapshot(), future={"value": [1, "test"]})
    store.path.write_bytes(wm._windows_session_bytes(store.tag + json.dumps(data).encode(), protect=True))
    original = wm.storage._publish

    def fail(src, dst):
        if dst == store.path:
            raise PermissionError
        original(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(wm.storage, "_publish", fail)
        with pytest.raises(OSError):
            store.record("remember that I prefer tea")
        assert all(b"I prefer tea" not in p.read_bytes() for p in store.path.parent.glob("*.bin"))
    monkeypatch.setattr(bridge, "is_official_build", lambda: False)
    if action == "read":
        result = bridge.run(dict(op="memory", provider="ark", action="read"))
        assert result["preferences"] == ["I prefer tea"]
        assert not store.pending.exists()
    elif action == "clear":
        bridge.run(dict(op="memory", provider="ark", action="clear"))
    elif action == "disable":
        bridge.run(dict(op="memory", provider="ark", action="toggle", enabled=False))
        store.update(dict(action="toggle", enabled=True))
    store.record("next")
    saved = wm.Memory("ark")
    assert saved.preferences == (["I prefer tea"] if action in ("read", "recover") else [])
    assert saved.tasks == (["next", "remember that I prefer tea"] if action in ("read", "recover") else ["next"])
    raw = wm._windows_session_bytes(store.path.read_bytes(), protect=False)
    assert json.loads(raw[len(store.tag) :])["future"] == data["future"]


def test_failed_add_then_disabled_with_orphaned_retry(bridge, monkeypatch):
    mem = wm.Memory("ark")
    mem.record("kept")
    with monkeypatch.context() as mp:

        def fail(*args):
            raise PermissionError

        mp.setattr(wm.storage, "_publish", fail)
        with pytest.raises(OSError):
            mem.update({"action": "add", "text": "private preference"})
    pending = mem.pending.read_bytes()
    assert b"private preference" not in pending
    mem.update({"action": "toggle", "enabled": False})
    # A leftover temporary file cannot override a disable/re-enable cycle.
    mem.pending.write_bytes(pending)
    mem.update({"action": "toggle", "enabled": True})
    assert wm.Memory("ark").snapshot() == dict(enabled=True, tasks=["kept"], preferences=[])


@pytest.mark.parametrize("oldest_committed", [False, True])
def test_history_cleanup_before_eviction_preserves_uncommitted_records(bridge, monkeypatch, oldest_committed):
    path = seed(bridge, 200)
    before = json.loads(path.read_bytes())
    if oldest_committed:
        # A prior recovery committed this row, but its file is still in use.
        pending = [before[-1]]
    else:
        pending = [dict(id=f"p{i}", title="pending", startedAt=0) for i in range(201)]
    for seq, row in enumerate(pending, 1):
        file = path.parent / f".task-pending-v2-{seq:020}-{row['id']}.json"
        file.write_text(json.dumps(row), encoding="utf-8")
    oldest = min(path.parent.glob(".task-pending-*.json"))
    unlink = Path.unlink

    def busy(file, *args, **kwargs):
        if file == oldest:
            raise PermissionError("still in use")
        return unlink(file, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "unlink", busy)
        append(bridge, "latest", status="done", result="", started=0)
        with pytest.raises(bridge.Failure):
            bridge.handle_history({"action": "clear"})

    for _ in range(2):
        rows = bridge.handle_history({})["items"]
        assert len(rows) == 200 and rows[0]["title"] == "latest"
        assert rows[1:] == (before[:199] if oldest_committed else pending[::-1][:199])
    assert not list(path.parent.glob(".task-pending-*.json"))
    assert bridge.handle_history({"action": "clear"}) == {"items": []}
    assert bridge.handle_history({}) == {"items": []}


@pytest.mark.parametrize("committed", [False, True])
def test_history_keeps_the_arriving_task_across_interrupted_eviction(bridge, monkeypatch, committed):
    path = seed(bridge, 200)
    before = json.loads(path.read_bytes())
    pending = [before[-1]] if committed else [dict(id=f"p{i}", title=f"item {i}") for i in range(200)]
    for row in pending:
        bridge._stage_history(row)

    class Interrupted(BaseException):
        pass

    unlink = Path.unlink

    def interrupt_after_removal(file, *args, **kwargs):
        unlink(file, *args, **kwargs)
        if file.name.startswith(".task-pending-"):
            raise Interrupted

    with monkeypatch.context() as mp:
        mp.setattr(Path, "unlink", interrupt_after_removal)
        with pytest.raises(Interrupted):
            append(bridge, "latest")

    for _ in range(2):
        rows = bridge.handle_history({})["items"]
        assert rows[0]["title"] == "latest"
        assert rows[1:] == (before[:199] if committed else pending[::-1][:199])
    assert not bridge._pending_history(path.parent)


@pytest.mark.parametrize("action", ["append", "list"])
@pytest.mark.parametrize("blocked", ["main", "pending", "unlink"])
def test_history_cleanup_after_publication(bridge, monkeypatch, action, blocked):
    path = seed(bridge, 2)
    pending = path.parent / ".task-pending-1.json"
    pending.write_text(json.dumps(dict(id="resume", title="resume")), encoding="utf-8")
    save, read, remove = bridge._save_history, wm.storage.read_existing, Path.unlink

    def busy_read(target):
        if (blocked == "main" and target == path) or (blocked == "pending" and target == pending):
            raise PermissionError("busy")
        return read(target)

    def busy_delete(target, *args, **kwargs):
        if blocked == "unlink" and target == pending:
            raise PermissionError("busy")
        return remove(target, *args, **kwargs)

    def publish(*args, **kwargs):
        result = save(*args, **kwargs)
        mp.setattr(wm.storage, "read_existing", busy_read)
        mp.setattr(Path, "unlink", busy_delete)
        return result

    with monkeypatch.context() as mp:
        mp.setattr(bridge, "_save_history", publish)
        if action == "append":
            result = bridge._history_transaction("append", dict(id="latest", title="latest", startedAt=0))
            assert result is not None and result[0]["title"] == "latest"
        else:
            with pytest.raises(bridge.Failure):
                bridge.handle_history({"action": "list"})

    assert bridge._pending_history(path.parent) == [pending]
    with pytest.raises(bridge.Failure):
        bridge.handle_history({"action": "clear"})
    expected = (["latest"] if action == "append" else []) + ["resume", "old", "old"]
    for _ in range(2):
        assert [r["title"] for r in bridge.handle_history({})["items"]] == expected
    assert not bridge._pending_history(path.parent)
    assert bridge.handle_history({"action": "clear"}) == {"items": []}
    assert bridge.handle_history({}) == {"items": []}


def test_history_eviction_does_not_remove_a_new_retry_with_the_same_id(bridge, monkeypatch):
    path = seed(bridge, 200)
    old = json.loads(path.read_bytes())[-1]
    bridge._stage_history(old)

    def busy(*args):
        raise PermissionError("busy")

    with monkeypatch.context() as mp:
        mp.setattr(bridge, "_save_history", busy)
        bridge._history_transaction("append", dict(old, title="latest"))
    for _ in range(2):
        items = bridge.handle_history({})["items"]
        assert len(items) == 200 and items[0]["title"] == "latest"
    assert not bridge._pending_history(path.parent)


def test_interrupted_cleanup_is_idempotent(bridge):
    path = seed(bridge)
    entry = dict(id="0", title="changed", startedAt=0)
    file = path.parent / ".task-pending-0.json"
    for _ in range(2):
        file.write_text(json.dumps(entry), encoding="utf-8")
        items = bridge.handle_history({})["items"]
        assert len(items) == 51
        assert items[0]["title"] == "changed"
        assert len({i["id"] for i in items}) == 51


def test_in_place_writer_during_publication(bridge, monkeypatch):
    path = seed(bridge)
    if os.name != "nt":
        pytest.skip("Windows share modes")
    publish = wm.storage._publish
    blocked = []

    def attempt(tmp, dst):
        if dst == path:
            with pytest.raises(PermissionError):
                path.write_bytes(b"[]")
            blocked.append(True)
        publish(tmp, dst)

    monkeypatch.setattr(wm.storage, "_publish", attempt)
    append(bridge)
    assert blocked == [True]
    assert len(bridge.handle_history({})["items"]) == 51
