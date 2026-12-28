"""A receipt can include provider messages, local document names and UI errors."""

from contextlib import closing
from pathlib import Path
import sqlite3

import pytest

from freefall.stardive.context import ColdMemoryStore, TurnRecord


@pytest.mark.parametrize(
    "detail",
    [
        "error:HTTP 409: 项目资料",
        "open->ui_error:本机文档",
        "wait->ok; click->ui_error:辅助功能",
        "Unstructured report",
        "lowercaseproject",
        "step-21",
    ],
)
def test_encrypted_receipt_is_private_in_database_and_wal(tmp_path, detail):
    path = tmp_path / "memory.sqlite"
    scope = "workspace/test/"
    key = bytes(range(32))
    marker = detail.encode()
    with closing(ColdMemoryStore(path, encryption_key=key)) as store:
        row_id = store._archive_turn(TurnRecord(1, 1.0, "turn", receipt=detail), scope)
        (raw,) = store.db.execute("SELECT receipt FROM history_items WHERE step_id = ?", (row_id,)).fetchone()
        assert detail not in raw
        assert marker not in Path(f"{path}-wal").read_bytes()
        assert store.list_history(prefix=scope, limit=1)[0]["receipt"] == detail
    assert marker not in path.read_bytes()
    with closing(ColdMemoryStore(path, encryption_key=key)) as reopened:
        assert reopened.list_history()[0]["receipt"] == detail
        assert reopened.list_history(limit=1)[0]["receipt"] == detail
        assert reopened.list_history(prefix=scope)[0]["receipt"] == detail


def test_receipt_stays_redacted_after_decrypt_and_legacy_records_survive(tmp_path, monkeypatch):
    path = tmp_path / "memory.sqlite"
    key = bytes(range(32))
    with closing(ColdMemoryStore(path)) as legacy:
        legacy.archive_turn(TurnRecord(1, 1.0, "first", receipt="old action: ok"))
    monkeypatch.setenv("JITTER_API_KEY", "synthetic-value-for-receipts")
    with closing(ColdMemoryStore(path, encryption_key=key)) as store:
        detail = "error: synthetic-value-for-receipts"
        store.archive_turn(TurnRecord(2, 2.0, "second", receipt=detail))
        rows = store.list_history()
        assert [row["receipt"] for row in rows] == ["old action: ok", "error: [redacted]"]
        raw = store.db.execute("SELECT receipt FROM history_items WHERE step_id=2").fetchone()[0]
        assert "redacted" not in raw and "error" not in raw
    with closing(sqlite3.connect(path)) as db:
        db.execute("UPDATE history_items SET summary='legacy' WHERE step_id=2")
        db.commit()
    with closing(ColdMemoryStore(path, encryption_key=bytes(reversed(range(32))))) as wrong:
        with pytest.raises(ValueError):
            wrong.list_history()


def test_encrypted_db_can_read_a_preexisting_plain_receipt_beginning_with_enc(tmp_path):
    """Receipt used to be free text, even when summary was encrypted."""
    with closing(ColdMemoryStore(tmp_path / "legacy.sqlite", encryption_key=bytes(range(32)))) as db:
        db.archive_turn(TurnRecord(1, 1.0, "task"))
        with db.db:
            db.db.execute("UPDATE history_items SET receipt = 'ENC: pending review'")
        assert db.list_history()[0]["receipt"] == "ENC: pending review"
