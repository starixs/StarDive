"""Keep editable matter views tied to their database, directory and generated files."""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
import stat
from collections.abc import Callable
from pathlib import Path

_log = logging.getLogger(__name__)
_METADATA = {".DS_Store", "desktop.ini", "Thumbs.db"}
_FILES = ("background.md", "rules.md")


class UnverifiedExport(OSError):
    """Files were retained. Repeating a deletion by pathname is unsafe."""


class RetainedExport(UnverifiedExport):
    """The database purge committed, but residual files require user review, not a retry."""


class ReplacedExport(UnverifiedExport):
    """A previously bound database or directory was replaced."""


def _identity(path: Path, *, directory: bool = False) -> str:
    info = path.lstat()
    expected = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not expected or not info.st_ino or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise UnverifiedExport("invalid memory export location")
    return f"{info.st_dev}-{info.st_ino}"


def _metadata(path: Path) -> bool:
    if path.name not in _METADATA:
        return False
    try:
        _identity(path)
    except UnverifiedExport:
        return False
    return True


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _key(folder: Path) -> str:
    # Never store readable titles, paths, rule bodies or summaries in os_meta.
    return "export_view:" + _digest(folder.name)


def _stamp(path: Path) -> str:
    identity = _identity(path)
    info = path.lstat()
    return f"{identity}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"


def _fingerprint(path: Path) -> str:
    stamp = _stamp(path)
    with path.open("rb") as fh:
        digest = hashlib.file_digest(fh, "sha256").hexdigest()
    if stamp != _stamp(path):
        raise UnverifiedExport("memory export changed during verification")
    return f"{stamp}:{digest}"


def _same_file(actual: str, expected: str) -> bool:
    # A permission change can advance ctime during a lock. Never accept
    # a changed modification time, even if the bytes have been restored.
    return (
        actual.rsplit(":", 2)[0] == expected.rsplit(":", 2)[0]
        and actual.rpartition(":")[2] == expected.rpartition(":")[2]
    )


def _only_metadata(directory: Path) -> bool:
    return all(_metadata(item) for item in directory.iterdir())


class MemoryExports:
    """Only verified files can be imported, overwritten or retired. Never recursively delete a user folder."""

    def __init__(
        self,
        database: str,
        directory: Path,
        *,
        legacy_view: Callable[[str], tuple[Path, str] | None] | None = None,
    ) -> None:
        self._database = None if database == ":memory:" else Path(database)
        self._file = _identity(self._database) if self._database else "0-0"
        self.root = directory / "matters"
        self.owner = ""
        self._legacy_view = legacy_view
        self._views: dict[str, tuple[str, ...]] = {}

    @property
    def has_receipts(self) -> bool:
        return bool(self._views)

    def load(self, db: sqlite3.Connection) -> None:
        row = db.execute("SELECT value FROM os_meta WHERE key='export_identity'").fetchone()
        self.owner = row[0] if row else ""
        self._views = {
            key: tuple(value.split("|"))
            for key, value in db.execute("SELECT key, value FROM os_meta WHERE key GLOB 'export_view:*'")
            if value.count("|") in (2, 3)
        }

    def _check_path(self) -> None:
        if self._database is not None:
            try:
                if _identity(self._database) != self._file:
                    raise ReplacedExport("memory database changed")
            except FileNotFoundError as exc:
                raise ReplacedExport("memory database changed") from exc
        _identity(self.root.parent, directory=True)

    def _token(self, root: Path) -> str:
        self._check_path()
        return f"{self._file}-{_identity(root, directory=True)}"

    def _record(self, db: sqlite3.Connection, folder: Path, proof: tuple[str, ...]) -> None:
        key = _key(folder)
        db.execute("INSERT OR REPLACE INTO os_meta(key,value) VALUES (?,?)", (key, "|".join(proof)))
        self._views[key] = proof

    def legacy_owner(self, db: sqlite3.Connection) -> str:
        """Before erasure, match old views to the DB's generated text and saved rule hash."""
        try:
            token = self._token(self.root)
        except FileNotFoundError:
            return ""
        if self.owner and self.owner != token:
            raise ReplacedExport("memory export directory changed")
        # Never adopt a later same-named file after an interrupted clear.
        retained = db.execute(
            "SELECT 1 FROM os_meta WHERE key='export_incomplete' OR key GLOB 'export_forget:*'"
        ).fetchone()
        if self._legacy_view is not None and not self._views and not retained:
            rows = db.execute("SELECT matter_id, md_hash FROM os_matters WHERE md_hash != ''").fetchall()
            for mid, rules_hash in rows:
                rendered = self._legacy_view(mid)
                if rendered is None:
                    continue
                folder, background = rendered
                if folder.parent != self.root:
                    continue
                try:
                    identity = _identity(folder, directory=True)
                    proofs = []
                    for name, expected in zip(_FILES, (_digest(background), rules_hash), strict=True):
                        path = folder / name
                        try:
                            fingerprint = _fingerprint(path)
                            digest = _digest(path.read_text(encoding="utf-8"))
                            matches = digest == expected if name == "background.md" else digest[:24] == expected
                            proofs.append(fingerprint if matches and fingerprint == _fingerprint(path) else "")
                        except (FileNotFoundError, UnicodeError, UnverifiedExport):
                            proofs.append("")
                    if any(proofs):
                        self._record(db, folder, (identity, *proofs, _digest(mid)))
                except (FileNotFoundError, UnverifiedExport):
                    continue
        if self._views:
            return token
        if not self._empty():
            raise UnverifiedExport("unverified legacy memory directory")
        return ""

    def _empty(self) -> bool:
        for path in self.root.iterdir():
            if _metadata(path):
                continue
            try:
                _identity(path, directory=True)
            except UnverifiedExport:
                return False
            if not _only_metadata(path):
                return False
        return True

    def _bound(self, db: sqlite3.Connection, folder: Path, matter_id: str) -> tuple[str, ...] | None:
        if folder.parent != self.root or self.pending(db, matter_id):
            return None
        row = db.execute("SELECT value FROM os_meta WHERE key='export_identity'").fetchone()
        if not row or row[0] != self._token(self.root):
            return None
        entry = db.execute("SELECT value FROM os_meta WHERE key=?", (_key(folder),)).fetchone()
        if entry:
            proof = tuple(entry[0].split("|"))
            if len(proof) == 4 and proof[3] == _digest(matter_id) and proof[0] == _identity(folder, directory=True):
                return proof
        return None

    def can_import(self, db: sqlite3.Connection, folder: Path, matter_id: str) -> bool:
        """Edits to the bound rules file are intentional. A replacement is not an edit."""
        try:
            proof = self._bound(db, folder, matter_id)
            return bool(proof and _identity(folder / "rules.md") == proof[2].partition(":")[0])
        except (FileNotFoundError, UnverifiedExport):
            return False

    def bind(self, db: sqlite3.Connection, folder: Path, matter_id: str, *, edited: str = "") -> bool:
        """A missing root may be recreated. Never take over pre-existing unverified contents."""
        if folder.parent != self.root or self.pending(db, matter_id):
            return False
        try:
            self.root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._check_path()
            self.root.mkdir(mode=0o700, exist_ok=True)
            token = self._token(self.root)
            self.load(db)
            if self.owner != token:
                if not self._empty() and (self.owner or self.legacy_owner(db) != token):
                    return False
                if self.owner:
                    db.execute("DELETE FROM os_meta WHERE key GLOB 'export_view:*'")
                    self._views.clear()
                db.execute("INSERT OR REPLACE INTO os_meta(key,value) VALUES ('export_identity',?)", (token,))
                self.owner = token
            elif not self._views:
                self.legacy_owner(db)
            folder.mkdir(mode=0o700, exist_ok=True)
            _identity(folder, directory=True)
            proof = self._bound(db, folder, matter_id)
            if not proof:
                return _key(folder) not in self._views and _only_metadata(folder)
            for name, expected in zip(_FILES, proof[1:3], strict=True):
                path = folder / name
                try:
                    actual = _fingerprint(path)
                except FileNotFoundError:
                    continue
                if not _same_file(actual, expected) and not (name == "rules.md" and edited and edited == actual):
                    return False
            return True
        except (UnverifiedExport, FileExistsError):
            return False

    def remember(self, db: sqlite3.Connection, folder: Path, matter_id: str) -> None:
        if self.owner != self._token(self.root):
            raise ReplacedExport("memory export directory changed")
        self._record(
            db,
            folder,
            (_identity(folder, directory=True), *(_fingerprint(folder / n) for n in _FILES), _digest(matter_id)),
        )

    def _location(self, token: str) -> Path | None:
        if not re.fullmatch(r"[0-9]+-[0-9]+-[0-9]+-[0-9]+", token) or not token.startswith(self._file + "-"):
            raise UnverifiedExport("invalid memory export owner")
        for path in (self.root.with_name(f".matters-clearing-{token}"), self.root):
            try:
                if self._token(path) != token:
                    raise ReplacedExport("memory export directory changed")
                return path
            except FileNotFoundError:
                continue
        return None

    def detach(self, token: str) -> Path | None:
        """While a writer is still busy, move only a known, unmixed view out of service."""
        root = self._location(token)
        if root is None or root != self.root:
            return root
        for folder in root.iterdir():
            proof = self._views.get(_key(folder))
            if not proof or proof[0] != _identity(folder, directory=True):
                return None
            for path in folder.iterdir():
                # Only stat on the live loop. A changed file keeps the
                # directory in place. Removal still checks the full digest.
                if path.name not in _FILES or _stamp(path) != proof[1 + _FILES.index(path.name)].rpartition(":")[0]:
                    return None
        retired = root.with_name(f".matters-clearing-{token}")
        if token != self._token(root):
            raise ReplacedExport("memory export directory changed")
        root.rename(retired)
        if token != self._token(retired):
            raise ReplacedExport("memory export directory changed")
        return retired

    def suspend_for_clear(self) -> None:
        if self.owner:
            try:
                self.detach(self.owner)
            except OSError as exc:
                _log.warning("memory export retirement deferred err=%s", type(exc).__name__)

    def _remove_view(self, folder: Path, token: str) -> bool:
        """Remove named, unchanged files only. A new file cannot enter a recursive sweep."""
        proof = self._views.get(_key(folder))
        if not proof or token != self._token(folder.parent) or proof[0] != _identity(folder, directory=True):
            return False
        complete = True
        for name, expected in zip(_FILES, proof[1:3], strict=True):
            path = folder / name
            try:
                if not expected or _identity(path) != expected.partition(":")[0]:
                    complete = False
                    continue
                actual = _fingerprint(path)
                if (
                    token != self._token(folder.parent)
                    or proof[0] != _identity(folder, directory=True)
                    or not _same_file(actual, expected)
                    or _stamp(path) != actual.rpartition(":")[0]
                ):
                    complete = False
                    continue
                path.unlink()
            except FileNotFoundError:
                continue
            except UnverifiedExport:
                complete = False
        if token != self._token(folder.parent) or proof[0] != _identity(folder, directory=True):
            return False
        if not any(folder.iterdir()):
            folder.rmdir()
        elif not _only_metadata(folder):
            complete = False
        return complete

    @staticmethod
    def _snapshot(db: sqlite3.Connection, matter: str) -> tuple[set[str], str]:
        """Bind a retry to the original root and exact set of generated files."""
        owner = db.execute("SELECT value FROM os_meta WHERE key='export_identity'").fetchone()
        rows = db.execute(
            "SELECT key,value FROM os_meta WHERE key GLOB 'export_view:*' AND value GLOB ? ORDER BY key",
            ("*|" + matter,),
        ).fetchall()
        keys = {key for key, value in rows if value.count("|") == 3}
        if not owner or not keys or len(keys) != len(rows):
            return keys, ""
        return keys, _digest(owner[0] + "".join(key + value for key, value in rows))

    @staticmethod
    def pending(db: sqlite3.Connection, matter_id: str) -> str:
        key = "export_forget:" + _digest(matter_id)
        return key if db.execute("SELECT 1 FROM os_meta WHERE key=?", (key,)).fetchone() else ""

    @staticmethod
    def queue_forget(db: sqlite3.Connection, matter_id: str, *, exported: bool) -> str:
        """Fence every registered title of this matter in the SQL deletion transaction."""
        matter = _digest(matter_id)
        keys, snapshot = MemoryExports._snapshot(db, matter)
        if not keys and not exported:
            return ""
        key = "export_forget:" + matter
        db.execute("INSERT INTO os_meta(key,value) VALUES (?,?)", (key, snapshot or "unverified"))
        return key

    @staticmethod
    def retire_reused(db: sqlite3.Connection, matter_id: str) -> None:
        """A pending deletion must never follow a later matter with the same ID."""
        if key := MemoryExports.pending(db, matter_id):
            db.execute("UPDATE os_meta SET value='retained' WHERE key=?", (key,))
            db.execute(
                "DELETE FROM os_meta WHERE key GLOB 'export_view:*' AND value GLOB ?",
                ("*|" + _digest(matter_id),),
            )
            db.execute("INSERT OR REPLACE INTO os_meta VALUES ('export_incomplete','1')")

    def forget(self, db: sqlite3.Connection, key: str) -> bool:
        """Retry a committed single-matter deletion. No title or path survives in the marker."""
        row = db.execute("SELECT value FROM os_meta WHERE key=?", (key,)).fetchone()
        if not row:
            return True
        if row[0] == "retained":
            return False
        matter = key.removeprefix("export_forget:")
        keys, snapshot = self._snapshot(db, matter)
        complete = bool(snapshot and snapshot == row[0])
        if complete:
            self.load(db)
            try:
                root = self._location(self.owner)
                if root is not None:
                    for folder in root.iterdir():
                        if _key(folder) in keys and not self._remove_view(folder, self.owner):
                            complete = False
            except UnverifiedExport:
                complete = False
        # A transient I/O error escapes above, retaining the exact receipts for retry.
        db.executemany("DELETE FROM os_meta WHERE key=?", ((k,) for k in keys))
        for k in keys:
            self._views.pop(k, None)
        if complete:
            db.execute("DELETE FROM os_meta WHERE key=?", (key,))
        else:
            db.execute("UPDATE os_meta SET value='retained' WHERE key=?", (key,))
            db.execute("INSERT OR REPLACE INTO os_meta VALUES ('export_incomplete','1')")
        return complete

    def remove(self, token: str) -> None:
        root = self._location(token)
        complete = True
        if root is not None:
            for folder in root.iterdir():
                if _metadata(folder):
                    continue
                try:
                    if not self._remove_view(folder, token):
                        complete = False
                except UnverifiedExport:
                    complete = False
            if not any(root.iterdir()) and self._token(root) == token:
                root.rmdir()
        if not complete:
            raise UnverifiedExport("unverified memory exports retained")
        self.owner = ""
