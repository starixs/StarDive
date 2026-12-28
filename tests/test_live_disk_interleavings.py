"""Independent connections must serialize even when append_note reads before it writes."""

from contextlib import closing
import sqlite3

import pytest

from freefall.stardive.context import ColdMemoryStore


@pytest.mark.parametrize("change", ["append", "patch", "purge", "clear"])
def test_note_read_and_write_share_a_reservation(tmp_path, monkeypatch, change):
    path = tmp_path / "memory.sqlite"
    scope = "workspace/shared/"
    note = scope + "vfs/notes.md"
    with (
        closing(ColdMemoryStore(path, encryption_key=bytes(range(32)))) as first,
        closing(ColdMemoryStore(path, encryption_key=bytes(range(32)))) as other,
    ):
        first.append_note(note, "previous", scope=scope)
        other.db.execute("PRAGMA busy_timeout=0")
        seal = first._seal_text
        entered = []

        def before_publish(text):
            # The first connection has already read the old note. A second
            # writer cannot be allowed to commit a clear or edit in this gap.
            entered.append(True)
            with pytest.raises(sqlite3.OperationalError) as busy:
                other.db.execute("BEGIN IMMEDIATE")
            assert busy.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
            return seal(text)

        monkeypatch.setattr(first, "_seal_text", before_publish)
        first.append_note(note, "first", scope=scope)
        assert entered == [True]
        assert not first.db.in_transaction
        if change == "append":
            other.append_note(note, "second", scope=scope)
            expected = "previous\nfirst\nsecond"
        elif change == "patch":
            result = other.patch_file("notes.md", prefix=scope, old="previous", new="edited")
            assert result["ok"]
            expected = "edited\nfirst"
        else:
            other.purge_scope(scope if change == "purge" else "")
            expected = None
        assert first.read_file(note) == expected
        assert first.state_revision(scope) == other.state_revision(scope) == 3


def test_note_failure_releases_reservation_without_publishing_a_revision(tmp_path, monkeypatch):
    path = tmp_path / "memory.sqlite"
    note = "vfs/notes.md"
    with closing(ColdMemoryStore(path)) as store, closing(ColdMemoryStore(path)) as other:
        store.append_note(note, "previous")
        other.db.execute("PRAGMA busy_timeout=0")

        def reject(_):
            assert store.db.in_transaction
            raise OSError("synthetic storage failure")

        monkeypatch.setattr(store, "_seal_text", reject)
        with pytest.raises(OSError, match="synthetic storage failure"):
            store.append_note(note, "failed")
        assert not store.db.in_transaction
        other.append_note(note, "after")
        assert store.read_file(note) == "previous\nafter"
        assert store.state_revision() == 2
