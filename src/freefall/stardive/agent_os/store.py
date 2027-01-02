"""Authoritative managed SQLite store + bidirectional readable Markdown views for Agent OS v2."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
import uuid
from collections.abc import Callable, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, Iterator

from freefall.stardive.agent_os.models import (
    ArtifactRecord,
    EngineRunRecord,
    EventRecord,
    EvidenceState,
    MatterRecord,
    MemoryRule,
    RuleScope,
    RuleStatus,
    TaskRecord,
)
from freefall.stardive.context import (
    ColdMemoryStore,
    contains_sensitive_secret,
    redact_memory_text,
)
from freefall.stardive.long_term_memory import _INJECTION_RE

_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9\u4e00-\u9fff._-]+")
_MD_RULE_LINE_RE = re.compile(
    r"^\s*[-*]\s*`(?P<rule_id>[A-Za-z0-9_-]+)`\s*\[(?P<key>[^\]]+)\]"
    r"(?:\s*\(条件[:：]\s*(?P<cond>[^)]+)\))?\s*[:：]\s*(?P<val>.+?)\s*$"
)
_MD_KEYED_BULLET_RE = re.compile(
    r"^\s*[-*]\s*\[(?P<key>[^\]]+)\]"
    r"(?:\s*\(条件[:：]\s*(?P<cond>[^)]+)\))?\s*[:：]\s*(?P<val>.+?)\s*$"
)
_MD_PLAIN_BULLET_RE = re.compile(r"^\s*[-*]\s+(?P<val>.+?)\s*$")
_ACTIVE_TASK_STATUSES = ("running", "queued", "awaiting_approval", "pending_verification")


def _slugify(name: str, fallback: str) -> str:
    cleaned = _SAFE_SLUG_RE.sub("-", (name or "").strip()).strip("-.")
    return (cleaned[:48] or fallback).strip("-.") or fallback


def _is_unsafe_memory_text(text: str) -> bool:
    raw = (text or "").strip()
    if not raw:
        return False
    return bool(_INJECTION_RE.search(raw) or contains_sensitive_secret(raw))


class _RuleAccessRevoked(Exception):
    """Abort the entire manual edit if the requesting view loses its grant."""


def _check_rule_access(can_continue: Callable[[], bool] | None) -> None:
    if can_continue is not None and not can_continue():
        raise _RuleAccessRevoked


def _atomic_write_text(path: Path, text: str, *, can_continue: Callable[[], bool] | None = None) -> None:
    _check_rule_access(can_continue)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        _check_rule_access(can_continue)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            with suppress(OSError):
                tmp.unlink()


class AgentOSStore:
    """Single transactional source of truth built on StarDive's encrypted ColdMemoryStore.

    All `os_*` tables share the managed database's encryption key and WAL locking, while keeping
    their own lifecycle separate from cache TTL eviction. Every write and read respects
    `privacy_epoch`, eliminating memory resurrection from delayed async callbacks or restarts.
    """

    def __init__(
        self,
        cold_store: ColdMemoryStore | None = None,
        *,
        db_path: str | Path = ":memory:",
        encrypt: bool = False,
        encryption_key: bytes | None = None,
        markdown_dir: str | Path | None = None,
    ) -> None:
        self._owns_cold_store = cold_store is None
        # Identify only writes made through this binding. Do not cache rule text or task contents.
        self._rule_binding: str | None = None
        self._task_binding: str | None = None
        self.cold_store = cold_store or ColdMemoryStore(
            db_path,
            encrypt=encrypt,
            encryption_key=encryption_key,
        )
        self.markdown_dir = Path(markdown_dir).expanduser() if markdown_dir is not None else None
        self._init_schema()
        self._complete_pending_purge_if_needed()

    @property
    def db(self):
        return self.cold_store.db

    @property
    def _lock(self):
        return self.cold_store._lock

    def close(self) -> None:
        if self._owns_cold_store:
            self.cold_store.close()

    def _seal(self, text: str) -> str:
        return self.cold_store._seal_text(text)

    def _open(self, stored: str) -> str:
        return self.cold_store._open_text(stored)

    def _init_schema(self) -> None:
        with self._lock, self.db:
            self.db.executescript(
                """
                CREATE TABLE IF NOT EXISTS os_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS os_matters (
                    matter_id TEXT PRIMARY KEY,
                    title_enc TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active',
                    aliases_enc TEXT NOT NULL DEFAULT '[]',
                    document_ids_enc TEXT NOT NULL DEFAULT '[]',
                    summary_md_enc TEXT NOT NULL DEFAULT '',
                    summary_covered_seq INTEGER NOT NULL DEFAULT 0,
                    md_hash TEXT NOT NULL DEFAULT '',
                    privacy_epoch INTEGER NOT NULL DEFAULT 1,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS os_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE,
                    conversation_id TEXT NOT NULL,
                    matter_id TEXT,
                    task_id TEXT,
                    kind TEXT NOT NULL,
                    source TEXT NOT NULL,
                    payload_enc TEXT NOT NULL,
                    privacy_epoch INTEGER NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_os_events_matter_seq
                    ON os_events(matter_id, seq);
                CREATE INDEX IF NOT EXISTS idx_os_action_evidence
                    ON os_events(matter_id, seq) WHERE kind = 'action_evidence';
                CREATE INDEX IF NOT EXISTS idx_os_events_conv_seq
                    ON os_events(conversation_id, seq);
                CREATE TABLE IF NOT EXISTS os_tasks (
                    task_id TEXT PRIMARY KEY,
                    matter_id TEXT,
                    goal_enc TEXT NOT NULL,
                    status TEXT NOT NULL,
                    evidence_state TEXT NOT NULL DEFAULT 'planned',
                    run_id TEXT NOT NULL DEFAULT '',
                    revision INTEGER NOT NULL DEFAULT 1,
                    engine_kind TEXT NOT NULL DEFAULT '',
                    engine_thread_id TEXT NOT NULL DEFAULT '',
                    target_id TEXT NOT NULL DEFAULT 'screen:main',
                    target_generation INTEGER NOT NULL DEFAULT 1,
                    milestone_enc TEXT NOT NULL DEFAULT '',
                    needs_input INTEGER NOT NULL DEFAULT 0,
                    question_enc TEXT NOT NULL DEFAULT '',
                    privacy_epoch INTEGER NOT NULL,
                    updated_at REAL NOT NULL
                );
                -- Only version identifiers live on the connection. The same
                -- transaction publishes or rolls back the task and its binding.
                CREATE TEMP TABLE IF NOT EXISTS os_active_task_versions (
                    task_id TEXT PRIMARY KEY,
                    binding TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    updated_at REAL NOT NULL,
                    privacy_epoch INTEGER NOT NULL
                );
                CREATE TEMP TRIGGER IF NOT EXISTS os_drop_active_task AFTER DELETE ON main.os_tasks
                BEGIN
                    DELETE FROM os_active_task_versions WHERE task_id = OLD.task_id;
                END;
                CREATE TABLE IF NOT EXISTS os_artifacts (
                    artifact_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    matter_id TEXT,
                    task_id TEXT,
                    artifact_type TEXT NOT NULL,
                    title_enc TEXT NOT NULL,
                    location_enc TEXT NOT NULL DEFAULT '',
                    content_hash TEXT NOT NULL DEFAULT '',
                    derived_from TEXT NOT NULL DEFAULT '',
                    verification_status TEXT NOT NULL DEFAULT 'unverified',
                    summary_enc TEXT NOT NULL DEFAULT '',
                    capabilities_json TEXT NOT NULL DEFAULT '[]',
                    privacy_epoch INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (artifact_id, version)
                );
                CREATE INDEX IF NOT EXISTS idx_os_artifacts_matter
                    ON os_artifacts(matter_id, created_at);
                CREATE TABLE IF NOT EXISTS os_memory_rules (
                    rule_id TEXT PRIMARY KEY,
                    scope_kind TEXT NOT NULL,
                    scope_id TEXT NOT NULL,
                    rule_key TEXT NOT NULL,
                    value_enc TEXT NOT NULL,
                    condition_enc TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    source_event_id TEXT NOT NULL DEFAULT '',
                    source_kind TEXT NOT NULL DEFAULT 'user_spoken',
                    supersedes_rule_id TEXT NOT NULL DEFAULT '',
                    expires_at REAL,
                    privacy_epoch INTEGER NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_os_rules_scope
                    ON os_memory_rules(scope_kind, scope_id, status);
                CREATE TEMP TABLE IF NOT EXISTS os_active_rule_versions (
                    rule_id TEXT PRIMARY KEY,
                    binding TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    privacy_epoch INTEGER NOT NULL
                );
                CREATE TEMP TRIGGER IF NOT EXISTS os_replace_active_rule AFTER UPDATE ON main.os_memory_rules
                BEGIN
                    DELETE FROM os_active_rule_versions WHERE rule_id = OLD.rule_id;
                END;
                CREATE TEMP TRIGGER IF NOT EXISTS os_drop_active_rule AFTER DELETE ON main.os_memory_rules
                BEGIN
                    DELETE FROM os_active_rule_versions WHERE rule_id = OLD.rule_id;
                END;
                CREATE TABLE IF NOT EXISTS os_engine_runs (
                    run_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    matter_id TEXT,
                    engine_kind TEXT NOT NULL,
                    thread_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    transcript_enc TEXT NOT NULL DEFAULT '[]',
                    revoked INTEGER NOT NULL DEFAULT 0,
                    privacy_epoch INTEGER NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_os_engine_runs_thread
                    ON os_engine_runs(engine_kind, thread_id);
                """
            )
            self.db.execute("INSERT OR IGNORE INTO os_meta (key, value) VALUES ('privacy_epoch', '1')")
            self.db.execute("INSERT OR IGNORE INTO os_meta (key, value) VALUES ('pending_purge_epoch', '0')")

    def privacy_epoch(self) -> int:
        with self._lock:
            row = self.db.execute("SELECT value FROM os_meta WHERE key = 'privacy_epoch'").fetchone()
            return int(row[0]) if row else 1

    def context_epoch(self) -> int:
        """No view or summary can use a store in the middle of a clear."""
        with self._lock:
            values = dict(
                self.db.execute("SELECT key, value FROM os_meta WHERE key IN ('privacy_epoch', 'pending_purge_epoch')")
            )
            return int(values.get("privacy_epoch", 0)) if values.get("pending_purge_epoch") == "0" else 0

    def file_task_epoch(self, matter_id: str | None) -> int:
        """Validate the current file-task scope without loading historical text."""
        with self._lock:
            epoch = self.privacy_epoch()
            if epoch <= 0 or epoch != self.context_epoch():
                raise sqlite3.OperationalError("file task context unavailable")
            if matter_id:
                status = self.db.execute("SELECT status FROM os_matters WHERE matter_id = ?", (matter_id,)).fetchone()
                # A first task may predate its matter row. A missing parent
                # with surviving records cannot be treated as a new matter.
                if status is None:
                    orphaned = self.db.execute(
                        """SELECT EXISTS(SELECT 1 FROM os_tasks WHERE matter_id = ?1)
                               OR EXISTS(SELECT 1 FROM os_events WHERE matter_id = ?1)
                               OR EXISTS(SELECT 1 FROM os_artifacts WHERE matter_id = ?1)
                               OR EXISTS(SELECT 1 FROM os_engine_runs WHERE matter_id = ?1)""",
                        (matter_id,),
                    ).fetchone()
                    if orphaned and orphaned[0]:
                        raise sqlite3.OperationalError("file task context incomplete")
                elif status[0] != "active":
                    raise sqlite3.OperationalError("file task context inactive")
            return epoch

    def _bump_privacy_epoch_locked(self) -> int:
        row = self.db.execute("SELECT value FROM os_meta WHERE key = 'privacy_epoch'").fetchone()
        next_epoch = (int(row[0]) if row else 1) + 1
        self.db.execute(
            "INSERT INTO os_meta (key, value) VALUES ('privacy_epoch', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(next_epoch),),
        )
        return next_epoch

    def _epoch_valid_locked(self, expected_privacy_epoch: int | None) -> bool:
        if expected_privacy_epoch is None:
            return True
        row = self.db.execute("SELECT value FROM os_meta WHERE key = 'privacy_epoch'").fetchone()
        cur = int(row[0]) if row else 1
        return int(expected_privacy_epoch) == cur

    def _complete_pending_purge_if_needed(self) -> None:
        with self._lock:
            row = self.db.execute("SELECT value FROM os_meta WHERE key = 'pending_purge_epoch'").fetchone()
            pending = int(row[0]) if row else 0
        if pending > 0:
            self.purge_all(purge_cold_store=False)

    # ------------------------------------------------------------------
    # Matters
    # ------------------------------------------------------------------

    def upsert_matter(
        self,
        *,
        matter_id: str | None = None,
        title: str,
        aliases: Sequence[str] = (),
        document_ids: Sequence[str] = (),
        status: str = "active",
        expected_privacy_epoch: int | None = None,
    ) -> MatterRecord | None:
        safe_title = redact_memory_text(title.strip(), limit=120)
        if not safe_title:
            raise ValueError("matter title cannot be empty")
        mid = (matter_id or f"M-{uuid.uuid4().hex[:10]}").strip()
        now = time.time()
        with self._lock, self.db:
            if not self._epoch_valid_locked(expected_privacy_epoch):
                return None
            epoch = self.privacy_epoch()
            existing = self.get_matter(mid)
            merged_aliases = tuple(
                dict.fromkeys(
                    [*(existing.aliases if existing else ()), *(a.strip() for a in aliases if a and a.strip())]
                )
            )
            merged_docs = tuple(
                dict.fromkeys(
                    [
                        *(existing.document_ids if existing else ()),
                        *(d.strip() for d in document_ids if d and d.strip()),
                    ]
                )
            )
            summary_md = existing.summary_md if existing else ""
            covered_seq = existing.summary_covered_seq if existing else 0
            md_hash = existing.md_hash if existing else ""
            self.db.execute(
                """
                INSERT INTO os_matters (
                    matter_id, title_enc, status, aliases_enc, document_ids_enc,
                    summary_md_enc, summary_covered_seq, md_hash, privacy_epoch, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(matter_id) DO UPDATE SET
                    title_enc = excluded.title_enc,
                    status = excluded.status,
                    aliases_enc = excluded.aliases_enc,
                    document_ids_enc = excluded.document_ids_enc,
                    privacy_epoch = excluded.privacy_epoch,
                    updated_at = excluded.updated_at
                """,
                (
                    mid,
                    self._seal(safe_title),
                    status,
                    self._seal(json.dumps(list(merged_aliases), ensure_ascii=False)),
                    self._seal(json.dumps(list(merged_docs), ensure_ascii=False)),
                    self._seal(summary_md),
                    covered_seq,
                    md_hash,
                    epoch,
                    now,
                ),
            )
        rec = self.get_matter(mid)
        if rec is not None:
            self.sync_matter_markdown(mid)
        return rec

    def _row_to_matter(self, row: tuple[Any, ...]) -> MatterRecord:
        aliases_raw = self._open(row[3])
        docs_raw = self._open(row[4])
        try:
            aliases = tuple(str(x) for x in json.loads(aliases_raw) if str(x).strip())
        except ValueError:
            aliases = ()
        try:
            docs = tuple(str(x) for x in json.loads(docs_raw) if str(x).strip())
        except ValueError:
            docs = ()
        return MatterRecord(
            matter_id=str(row[0]),
            title=self._open(row[1]),
            status=str(row[2]),
            aliases=aliases,
            document_ids=docs,
            summary_md=self._open(row[5]),
            summary_covered_seq=int(row[6] or 0),
            md_hash=str(row[7] or ""),
            privacy_epoch=int(row[8] or 1),
            updated_at=float(row[9] or 0.0),
        )

    def get_matter(self, matter_id: str) -> MatterRecord | None:
        with self._lock:
            row = self.db.execute(
                """
                SELECT matter_id, title_enc, status, aliases_enc, document_ids_enc,
                       summary_md_enc, summary_covered_seq, md_hash, privacy_epoch, updated_at
                FROM os_matters WHERE matter_id = ?
                """,
                (matter_id,),
            ).fetchone()
            return self._row_to_matter(row) if row else None

    def list_matters(self, *, status: str | None = "active") -> list[MatterRecord]:
        with self._lock:
            if status is None:
                rows = self.db.execute(
                    """
                    SELECT matter_id, title_enc, status, aliases_enc, document_ids_enc,
                           summary_md_enc, summary_covered_seq, md_hash, privacy_epoch, updated_at
                    FROM os_matters ORDER BY updated_at DESC
                    """
                ).fetchall()
            else:
                rows = self.db.execute(
                    """
                    SELECT matter_id, title_enc, status, aliases_enc, document_ids_enc,
                           summary_md_enc, summary_covered_seq, md_hash, privacy_epoch, updated_at
                    FROM os_matters WHERE status = ? ORDER BY updated_at DESC
                    """,
                    (status,),
                ).fetchall()
            return [self._row_to_matter(r) for r in rows]

    def update_matter_summary(
        self,
        matter_id: str,
        summary_md: str,
        *,
        covered_seq: int,
        expected_privacy_epoch: int,
        expected_covered_seq: int | None = None,
    ) -> bool:
        """Update async matter summary only if privacy_epoch matches and covered_seq advances."""
        if _is_unsafe_memory_text(summary_md):
            return False
        safe_summary = redact_memory_text(summary_md.strip(), limit=8000, preserve_newlines=True)
        now = time.time()
        with self._lock, self.db:
            if not self._epoch_valid_locked(expected_privacy_epoch):
                return False
            row = self.db.execute(
                "SELECT summary_covered_seq FROM os_matters WHERE matter_id = ? AND status = 'active'",
                (matter_id,),
            ).fetchone()
            if row is None:
                return False
            cur_covered = int(row[0] or 0)
            if covered_seq < cur_covered or (expected_covered_seq is not None and cur_covered != expected_covered_seq):
                return False
            updated = self.db.execute(
                """
                UPDATE os_matters
                SET summary_md_enc = ?, summary_covered_seq = ?, updated_at = ?
                WHERE matter_id = ? AND status = 'active' AND summary_covered_seq = ?
                  AND (SELECT value FROM os_meta WHERE key = 'privacy_epoch') = ?
                  AND (SELECT value FROM os_meta WHERE key = 'pending_purge_epoch') = '0'
                """,
                (self._seal(safe_summary), int(covered_seq), now, matter_id, cur_covered, str(expected_privacy_epoch)),
            )
            if not updated.rowcount:
                return False
        self.sync_matter_markdown(matter_id)
        return True

    # ------------------------------------------------------------------
    # Events (authoritative append-only sequence)
    # ------------------------------------------------------------------

    def append_event(
        self,
        *,
        conversation_id: str,
        matter_id: str | None,
        task_id: str | None,
        kind: str,
        source: str,
        payload: dict[str, Any],
        event_id: str | None = None,
        expected_privacy_epoch: int | None = None,
    ) -> EventRecord | None:
        eid = (event_id or f"ev-{uuid.uuid4().hex}").strip()
        sanitized_payload = self._sanitize_payload(payload)
        now = time.time()
        with self._lock, self.db:
            if not self._epoch_valid_locked(expected_privacy_epoch):
                return None
            existing = self.db.execute(
                """
                SELECT seq, event_id, conversation_id, matter_id, task_id, kind, source,
                       payload_enc, privacy_epoch, created_at
                FROM os_events WHERE event_id = ?
                """,
                (eid,),
            ).fetchone()
            if existing is not None:
                return self._row_to_event(existing)
            epoch = self.privacy_epoch()
            cur = self.db.execute(
                """
                INSERT INTO os_events (
                    event_id, conversation_id, matter_id, task_id, kind, source,
                    payload_enc, privacy_epoch, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    eid,
                    conversation_id,
                    matter_id,
                    task_id,
                    kind,
                    source,
                    self._seal(json.dumps(sanitized_payload, ensure_ascii=False)),
                    epoch,
                    now,
                ),
            )
            seq = int(cur.lastrowid or 0)
        return EventRecord(
            seq=seq,
            event_id=eid,
            conversation_id=conversation_id,
            matter_id=matter_id,
            task_id=task_id,
            kind=kind,
            source=source,
            payload=sanitized_payload,
            privacy_epoch=epoch,
            created_at=now,
        )

    def _sanitize_payload(self, value: Any) -> Any:
        if isinstance(value, str):
            if contains_sensitive_secret(value):
                return "[redacted_secret]"
            return redact_memory_text(value, limit=4000, preserve_newlines=True)
        if isinstance(value, dict):
            return {str(k): self._sanitize_payload(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._sanitize_payload(v) for v in value]
        return value

    def _row_to_event(self, row: tuple[Any, ...], *, strict: bool = True) -> EventRecord:
        try:
            if not isinstance(row[7], str):
                raise ValueError("invalid event storage")
            payload = json.loads(self._open(row[7]))
            if not isinstance(payload, dict):
                raise ValueError("invalid event payload")
        except (ValueError, RecursionError):
            if strict:
                raise ValueError("unreadable event") from None
            payload = {}
        return EventRecord(
            seq=int(row[0]),
            event_id=str(row[1]),
            conversation_id=str(row[2]),
            matter_id=str(row[3]) if row[3] is not None else None,
            task_id=str(row[4]) if row[4] is not None else None,
            kind=str(row[5]),
            source=str(row[6]),
            payload=payload,
            privacy_epoch=int(row[8] or 1),
            created_at=float(row[9] or 0.0),
        )

    def list_events(
        self,
        *,
        conversation_id: str | None = None,
        matter_id: str | None = None,
        after_seq: int = 0,
        kinds: Sequence[str] = (),
        limit: int = 200,
        strict: bool = False,
        through_seq: int | None = None,
    ) -> list[EventRecord]:
        clauses = ["seq > ?"]
        params: list[Any] = [int(after_seq)]
        if through_seq is not None:
            clauses.append("seq <= ?")
            params.append(through_seq)
        if conversation_id is not None:
            clauses.append("conversation_id = ?")
            params.append(conversation_id)
        if matter_id is not None:
            clauses.append("matter_id = ?")
            params.append(matter_id)
        if kinds:
            placeholders = ",".join("?" for _ in kinds)
            clauses.append(f"kind IN ({placeholders})")
            params.extend(kinds)
        sql = (
            "SELECT seq, event_id, conversation_id, matter_id, task_id, kind, source, "
            "payload_enc, privacy_epoch, created_at FROM os_events "
            f"WHERE {' AND '.join(clauses)} ORDER BY seq ASC LIMIT ?"
        )
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self.db.execute(sql, tuple(params)).fetchall()
            return [self._row_to_event(r, strict=strict) for r in rows]

    def list_recent_events(
        self,
        *,
        matter_id: str | None,
        through_seq: int,
        kinds: Sequence[str],
        limit: int,
        conversation_id: str | None = None,
        after_seq: int = 0,
    ) -> list[EventRecord]:
        """Return the scoped tail in chronological order. None means unbound, never all matters."""
        if limit <= 0 or not kinds or (matter_id is None and not conversation_id):
            return []
        placeholders = ",".join("?" for _ in kinds)
        sql = (
            "SELECT seq, event_id, conversation_id, matter_id, task_id, kind, source, "
            "payload_enc, privacy_epoch, created_at FROM os_events "
            f"WHERE matter_id IS ? AND seq > ? AND seq <= ? AND kind IN ({placeholders})"
        )
        params: list[Any] = [matter_id, int(after_seq), int(through_seq), *kinds]
        if conversation_id is not None:
            sql += " AND conversation_id = ?"
            params.append(conversation_id)
        events: list[EventRecord] = []
        with self._lock:
            for row in self.db.execute(sql + " ORDER BY seq DESC", tuple(params)):
                event = self._row_to_event(row)
                if event.payload:  # A valid empty object consumes no slot in the live tail.
                    events.append(event)
                    if len(events) == limit:
                        break
        return events[::-1]

    def latest_action_evidence(self, matter_id: str, through_seq: int) -> list[EventRecord]:
        """Read the newest valid receipt per action independently of summary coverage.

        Keys are inside the protected payload. Preserve unresolved outcomes ahead of
        settled ones and never equate two actions merely because their labels match.
        """
        pending: list[EventRecord] = []
        other: dict[tuple[bool, str], EventRecord] = {}
        seen: set[str] = set()
        with self._lock:
            rows = self.db.execute(
                """
                SELECT seq, event_id, conversation_id, matter_id, task_id, kind, source,
                       payload_enc, privacy_epoch, created_at FROM os_events
                WHERE matter_id = ? AND kind = 'action_evidence' AND seq <= ? ORDER BY seq DESC
                """,
                (matter_id, through_seq),
            )
            for row in rows:
                event = self._row_to_event(row)
                payload = event.payload
                try:
                    state = EvidenceState(payload.get("evidence_state"))
                except ValueError:
                    continue
                raw_key = payload.get("action_key")
                keyed = isinstance(raw_key, str) and bool(raw_key.strip()) and raw_key != "[redacted_secret]"
                key = (keyed, str(raw_key) if keyed else event.event_id)
                if keyed and key[1] in seen:
                    continue
                # A later unstarted attempt cannot clear a previous effect or refusal.
                # Only an actual outcome updates ConversationCoordinator's replay guard.
                if state in (EvidenceState.PLANNED, EvidenceState.NOT_EXECUTED):
                    if len(other) < 2:
                        other.setdefault(key, event)
                    continue
                if keyed:
                    seen.add(key[1])
                other.pop(key, None)
                if state == EvidenceState.VERIFIED:
                    if len(other) < 2:
                        other[key] = event
                else:
                    pending.append(event)
                    if len(pending) == 6:
                        break
        return [*pending, *other.values()]

    def latest_seq(self, *, matter_id: str | None = None) -> int:
        with self._lock:
            if matter_id is None:
                row = self.db.execute("SELECT COALESCE(MAX(seq), 0) FROM os_events").fetchone()
            else:
                row = self.db.execute(
                    "SELECT COALESCE(MAX(seq), 0) FROM os_events WHERE matter_id = ?",
                    (matter_id,),
                ).fetchone()
            return int(row[0] or 0) if row else 0

    # ------------------------------------------------------------------
    # Tasks
    # ------------------------------------------------------------------

    def upsert_task(
        self,
        task: TaskRecord,
        *,
        expected_privacy_epoch: int | None = None,
        min_revision: int | None = None,
    ) -> TaskRecord | None:
        now = time.time()
        with self._lock, self.db:
            if not self._epoch_valid_locked(expected_privacy_epoch):
                return None
            existing = self.db.execute(
                "SELECT revision, matter_id, run_id FROM os_tasks WHERE task_id = ?",
                (task.task_id,),
            ).fetchone()
            cur_rev = int(existing[0]) if existing else 0
            if min_revision is not None and cur_rev > min_revision:
                return None
            next_rev = max(cur_rev + 1, int(task.revision or 1))
            epoch = self.privacy_epoch()
            safe_goal = redact_memory_text(task.goal, limit=1200)
            safe_milestone = redact_memory_text(task.milestone, limit=600)
            safe_question = redact_memory_text(task.question, limit=600)
            self.db.execute(
                """
                INSERT INTO os_tasks (
                    task_id, matter_id, goal_enc, status, evidence_state, run_id, revision,
                    engine_kind, engine_thread_id, target_id, target_generation,
                    milestone_enc, needs_input, question_enc, privacy_epoch, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    matter_id = excluded.matter_id,
                    goal_enc = excluded.goal_enc,
                    status = excluded.status,
                    evidence_state = excluded.evidence_state,
                    run_id = excluded.run_id,
                    revision = excluded.revision,
                    engine_kind = excluded.engine_kind,
                    engine_thread_id = excluded.engine_thread_id,
                    target_id = excluded.target_id,
                    target_generation = excluded.target_generation,
                    milestone_enc = excluded.milestone_enc,
                    needs_input = excluded.needs_input,
                    question_enc = excluded.question_enc,
                    privacy_epoch = excluded.privacy_epoch,
                    updated_at = excluded.updated_at
                """,
                (
                    task.task_id,
                    task.matter_id,
                    self._seal(safe_goal),
                    task.status,
                    task.evidence_state.value,
                    task.run_id,
                    next_rev,
                    task.engine_kind,
                    task.engine_thread_id,
                    task.target_id,
                    int(task.target_generation or 1),
                    self._seal(safe_milestone),
                    1 if task.needs_input else 0,
                    self._seal(safe_question),
                    epoch,
                    now,
                ),
            )
            if task.status not in _ACTIVE_TASK_STATUSES or (existing and existing[1:] != (task.matter_id, task.run_id)):
                # The same task may pass through approval and verification.
                # A different run must not inherit its temporary constraints.
                self.db.execute(
                    "DELETE FROM temp.os_active_rule_versions WHERE rule_id IN "
                    "(SELECT rule_id FROM os_memory_rules WHERE scope_kind = 'task' AND scope_id = ?)",
                    (task.task_id,),
                )
            if task.status in _ACTIVE_TASK_STATUSES:
                if self._task_binding is None:
                    self._task_binding = uuid.uuid4().hex
                self.db.execute(
                    "INSERT OR REPLACE INTO temp.os_active_task_versions "
                    "(task_id, binding, revision, updated_at, privacy_epoch) VALUES (?, ?, ?, ?, ?)",
                    (task.task_id, self._task_binding, next_rev, now, epoch),
                )
            else:
                self.db.execute("DELETE FROM temp.os_active_task_versions WHERE task_id = ?", (task.task_id,))
        return self.get_task(task.task_id)

    def current_tasks(self, matter_id: str | None) -> list[TaskRecord]:
        """Only decode active revisions published by this binding in this matter."""
        with self._lock:
            # No local task was issued. Even a separate read-only connection
            # can establish this without looking for work in persisted history.
            if self._task_binding is None:
                return []
            if self.db is not self.cold_store.db:
                # A WAL reader cannot see the binding table. It can establish
                # absence from status alone, never by reading the writer.
                if self.db.execute(
                    "SELECT 1 FROM os_tasks WHERE matter_id IS ? AND status IN (?, ?, ?, ?) LIMIT 1",
                    (matter_id, *_ACTIVE_TASK_STATUSES),
                ).fetchone():
                    raise sqlite3.OperationalError("current task versions unavailable")
                return []
            rows = self.db.execute(
                """
                SELECT t.task_id, t.matter_id, t.goal_enc, t.status, t.evidence_state, t.run_id, t.revision,
                       t.engine_kind, t.engine_thread_id, t.target_id, t.target_generation,
                       t.milestone_enc, t.needs_input, t.question_enc, t.privacy_epoch, t.updated_at
                FROM temp.os_active_task_versions AS v JOIN os_tasks AS t
                  USING (task_id, revision, updated_at, privacy_epoch)
                WHERE v.binding = ? AND t.matter_id IS ? ORDER BY t.updated_at DESC
                """,
                (self._task_binding, matter_id),
            )
            return [self._row_to_task(row) for row in rows if row[3] in _ACTIVE_TASK_STATUSES]

    def _row_to_task(self, row: tuple[Any, ...]) -> TaskRecord:
        try:
            ev_state = EvidenceState(str(row[4]))
        except ValueError:
            ev_state = EvidenceState.UNKNOWN
        return TaskRecord(
            task_id=str(row[0]),
            matter_id=str(row[1]) if row[1] is not None else None,
            goal=self._open(row[2]),
            status=str(row[3]),
            evidence_state=ev_state,
            run_id=str(row[5] or ""),
            revision=int(row[6] or 1),
            engine_kind=str(row[7] or ""),
            engine_thread_id=str(row[8] or ""),
            target_id=str(row[9] or "screen:main"),
            target_generation=int(row[10] or 1),
            milestone=self._open(row[11]),
            needs_input=bool(row[12]),
            question=self._open(row[13]),
            privacy_epoch=int(row[14] or 0),
            updated_at=float(row[15] or 0.0),
        )

    def get_task(self, task_id: str) -> TaskRecord | None:
        with self._lock:
            row = self.db.execute(
                """
                SELECT task_id, matter_id, goal_enc, status, evidence_state, run_id, revision,
                       engine_kind, engine_thread_id, target_id, target_generation,
                       milestone_enc, needs_input, question_enc, privacy_epoch, updated_at
                FROM os_tasks WHERE task_id = ?
                """,
                (task_id,),
            ).fetchone()
            return self._row_to_task(row) if row else None

    def list_tasks(
        self,
        *,
        matter_id: str | None = None,
        statuses: Sequence[str] = (),
        limit: int = 50,
    ) -> list[TaskRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if matter_id is not None:
            clauses.append("matter_id = ?")
            params.append(matter_id)
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            params.extend(statuses)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            "SELECT task_id, matter_id, goal_enc, status, evidence_state, run_id, revision, "
            "engine_kind, engine_thread_id, target_id, target_generation, "
            "milestone_enc, needs_input, question_enc, privacy_epoch, updated_at "
            f"FROM os_tasks {where} ORDER BY updated_at DESC LIMIT ?"
        )
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self.db.execute(sql, tuple(params)).fetchall()
            return [self._row_to_task(r) for r in rows]

    def mark_incomplete_tasks_interrupted(self) -> list[TaskRecord]:
        """On restart, mark any previously running tasks as interrupted/pending confirmation."""
        now = time.time()
        with self._lock, self.db:
            rows = self.db.execute(
                "SELECT task_id FROM os_tasks WHERE status IN ('running', 'queued', 'awaiting_approval')"
            ).fetchall()
            ids = [str(r[0]) for r in rows]
            if ids:
                placeholders = ",".join("?" for _ in ids)
                self.db.execute(
                    f"""
                    UPDATE os_tasks
                    SET status = 'interrupted_pending_confirm',
                        needs_input = 1,
                        updated_at = ?
                    WHERE task_id IN ({placeholders})
                    """,
                    (now, *ids),
                )
        return [t for tid in ids if (t := self.get_task(tid)) is not None]

    # ------------------------------------------------------------------
    # Artifacts (immutable versioned objects `artifact_id@version`)
    # ------------------------------------------------------------------

    def register_artifact(
        self,
        *,
        artifact_id: str | None = None,
        matter_id: str | None,
        task_id: str | None,
        artifact_type: str,
        title: str,
        location: str = "",
        content_hash: str = "",
        derived_from: str = "",
        verification_status: str = "verified",
        summary: str = "",
        capabilities: Sequence[str] = (),
        expected_privacy_epoch: int | None = None,
    ) -> ArtifactRecord | None:
        aid = (artifact_id or f"A-{uuid.uuid4().hex[:8]}").strip()
        safe_title = redact_memory_text(title.strip(), limit=160)
        safe_summary = redact_memory_text(summary.strip(), limit=3000, preserve_newlines=True)
        now = time.time()
        caps = tuple(dict.fromkeys(str(c).strip().lower() for c in capabilities if str(c).strip()))
        if not caps and artifact_type.lower() in ("pptx", "ppt", "slides", "pdf", "docx"):
            caps = ("pages",)
        with self._lock, self.db:
            if not self._epoch_valid_locked(expected_privacy_epoch):
                return None
            row = self.db.execute(
                "SELECT COALESCE(MAX(version), 0) FROM os_artifacts WHERE artifact_id = ?",
                (aid,),
            ).fetchone()
            next_ver = int(row[0] or 0) + 1
            epoch = self.privacy_epoch()
            self.db.execute(
                """
                INSERT INTO os_artifacts (
                    artifact_id, version, matter_id, task_id, artifact_type, title_enc,
                    location_enc, content_hash, derived_from, verification_status,
                    summary_enc, capabilities_json, privacy_epoch, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    aid,
                    next_ver,
                    matter_id,
                    task_id,
                    artifact_type.lower(),
                    self._seal(safe_title),
                    self._seal(location),
                    content_hash,
                    derived_from,
                    verification_status,
                    self._seal(safe_summary),
                    json.dumps(list(caps), ensure_ascii=False),
                    epoch,
                    now,
                ),
            )
        rec = self.get_artifact(aid, version=next_ver)
        if matter_id:
            self.sync_matter_markdown(matter_id)
        return rec

    def _row_to_artifact(self, row: tuple[Any, ...]) -> ArtifactRecord:
        try:
            caps = tuple(str(x) for x in json.loads(row[11] or "[]"))
        except ValueError:
            caps = ()
        return ArtifactRecord(
            artifact_id=str(row[0]),
            version=int(row[1]),
            matter_id=str(row[2]) if row[2] is not None else None,
            task_id=str(row[3]) if row[3] is not None else None,
            artifact_type=str(row[4]),
            title=self._open(row[5]),
            location=self._open(row[6]),
            content_hash=str(row[7] or ""),
            derived_from=str(row[8] or ""),
            verification_status=str(row[9] or "unverified"),
            summary=self._open(row[10]),
            capabilities=caps,
            privacy_epoch=int(row[12] or 1),
            created_at=float(row[13] or 0.0),
        )

    def get_artifact(self, artifact_id: str, *, version: int | None = None) -> ArtifactRecord | None:
        with self._lock:
            if version is None:
                row = self.db.execute(
                    """
                    SELECT artifact_id, version, matter_id, task_id, artifact_type, title_enc,
                           location_enc, content_hash, derived_from, verification_status,
                           summary_enc, capabilities_json, privacy_epoch, created_at
                    FROM os_artifacts WHERE artifact_id = ? ORDER BY version DESC LIMIT 1
                    """,
                    (artifact_id,),
                ).fetchone()
            else:
                row = self.db.execute(
                    """
                    SELECT artifact_id, version, matter_id, task_id, artifact_type, title_enc,
                           location_enc, content_hash, derived_from, verification_status,
                           summary_enc, capabilities_json, privacy_epoch, created_at
                    FROM os_artifacts WHERE artifact_id = ? AND version = ?
                    """,
                    (artifact_id, int(version)),
                ).fetchone()
            return self._row_to_artifact(row) if row else None

    def get_artifact_by_ref(self, ref: str) -> ArtifactRecord | None:
        raw = (ref or "").strip()
        if not raw:
            return None
        if "@" in raw:
            aid, ver_str = raw.rsplit("@", 1)
            try:
                return self.get_artifact(aid, version=int(ver_str))
            except ValueError:
                return None
        return self.get_artifact(raw)

    def list_artifacts(
        self,
        *,
        matter_id: str | None = None,
        latest_only: bool = True,
        limit: int = 30,
    ) -> list[ArtifactRecord]:
        with self._lock:
            if matter_id is not None:
                rows = self.db.execute(
                    """
                    SELECT artifact_id, version, matter_id, task_id, artifact_type, title_enc,
                           location_enc, content_hash, derived_from, verification_status,
                           summary_enc, capabilities_json, privacy_epoch, created_at
                    FROM os_artifacts WHERE matter_id = ? ORDER BY created_at DESC, version DESC
                    """,
                    (matter_id,),
                ).fetchall()
            else:
                rows = self.db.execute(
                    """
                    SELECT artifact_id, version, matter_id, task_id, artifact_type, title_enc,
                           location_enc, content_hash, derived_from, verification_status,
                           summary_enc, capabilities_json, privacy_epoch, created_at
                    FROM os_artifacts ORDER BY created_at DESC, version DESC
                    """
                ).fetchall()
            items = [self._row_to_artifact(r) for r in rows]
        if not latest_only:
            return items[:limit]
        seen: set[str] = set()
        deduped: list[ArtifactRecord] = []
        for item in items:
            if item.artifact_id not in seen:
                seen.add(item.artifact_id)
                deduped.append(item)
                if len(deduped) >= limit:
                    break
        return deduped

    # ------------------------------------------------------------------
    # Structured memory rules
    # ------------------------------------------------------------------

    @contextmanager
    def _rule_transaction(self) -> Iterator[bool]:
        """A Markdown edit publishes all changes together and renders only after commit."""
        with self._lock:
            if not self.db.in_transaction:
                with self.db:
                    self.db.execute("BEGIN")
                    yield True
                return
            # A caller may already own a delivery transaction. Undo only this
            # edit if a later line fails or authorization is withdrawn.
            self.db.execute("SAVEPOINT os_rule_change")
            try:
                yield False
            except BaseException:
                if self.db.in_transaction:
                    self.db.execute("ROLLBACK TO os_rule_change")
                    self.db.execute("RELEASE os_rule_change")
                raise
            else:
                self.db.execute("RELEASE os_rule_change")

    def upsert_rule(
        self,
        *,
        rule_id: str | None = None,
        scope_kind: RuleScope,
        scope_id: str,
        rule_key: str,
        value: str,
        condition: str = "",
        status: RuleStatus = RuleStatus.ACTIVE,
        source_event_id: str = "",
        source_kind: str = "user_spoken",
        supersedes_rule_id: str = "",
        expires_at: float | None = None,
        expected_privacy_epoch: int | None = None,
        can_continue: Callable[[], bool] | None = None,
    ) -> MemoryRule | None:
        if _is_unsafe_memory_text(value) or _is_unsafe_memory_text(condition):
            return None
        rid = (rule_id or f"R-{uuid.uuid4().hex[:8]}").strip()
        safe_val = redact_memory_text(value.strip(), limit=400)
        safe_cond = redact_memory_text(condition.strip(), limit=160)
        norm_key = rule_key.strip().lower()
        if not safe_val or not norm_key:
            return None
        now = time.time()
        with self._rule_transaction() as publish:
            _check_rule_access(can_continue)
            if not self._epoch_valid_locked(expected_privacy_epoch):
                return None
            epoch = self.privacy_epoch()
            # Automatically supersede active rules with identical (scope_kind, scope_id, rule_key, condition)
            effective_supersedes = supersedes_rule_id
            if status == RuleStatus.ACTIVE:
                _check_rule_access(can_continue)
                existing_rows = self.db.execute(
                    """
                    SELECT rule_id, condition_enc FROM os_memory_rules
                    WHERE scope_kind = ? AND scope_id = ? AND rule_key = ? AND status = 'active'
                      AND rule_id != ?
                    """,
                    (scope_kind.value, scope_id, norm_key, rid),
                ).fetchall()
                for old_rid, old_cond_enc in existing_rows:
                    old_cond = self._open(old_cond_enc).strip().lower()
                    if old_cond == safe_cond.strip().lower():
                        _check_rule_access(can_continue)
                        self.db.execute(
                            "UPDATE os_memory_rules SET status = 'superseded', "
                            "updated_at = MAX(?, updated_at + 0.000001) WHERE rule_id = ?",
                            (now, old_rid),
                        )
                        if not effective_supersedes:
                            effective_supersedes = str(old_rid)
            _check_rule_access(can_continue)
            self.db.execute(
                """
                INSERT INTO os_memory_rules (
                    rule_id, scope_kind, scope_id, rule_key, value_enc, condition_enc,
                    status, source_event_id, source_kind, supersedes_rule_id,
                    expires_at, privacy_epoch, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(rule_id) DO UPDATE SET
                    scope_kind = excluded.scope_kind,
                    scope_id = excluded.scope_id,
                    rule_key = excluded.rule_key,
                    value_enc = excluded.value_enc,
                    condition_enc = excluded.condition_enc,
                    status = excluded.status,
                    source_event_id = excluded.source_event_id,
                    source_kind = excluded.source_kind,
                    supersedes_rule_id = excluded.supersedes_rule_id,
                    expires_at = excluded.expires_at,
                    privacy_epoch = excluded.privacy_epoch,
                    -- A second connection can replace the same id in the same clock tick.
                    updated_at = MAX(excluded.updated_at, os_memory_rules.updated_at + 0.000001)
                """,
                (
                    rid,
                    scope_kind.value,
                    scope_id,
                    norm_key,
                    self._seal(safe_val),
                    self._seal(safe_cond),
                    status.value,
                    source_event_id,
                    source_kind,
                    effective_supersedes,
                    expires_at,
                    epoch,
                    now,
                ),
            )
            if status == RuleStatus.ACTIVE:
                if self._rule_binding is None:
                    self._rule_binding = uuid.uuid4().hex
                self.db.execute(
                    "INSERT OR REPLACE INTO temp.os_active_rule_versions (rule_id, binding, updated_at, privacy_epoch) "
                    "SELECT rule_id, ?, updated_at, privacy_epoch FROM os_memory_rules WHERE rule_id = ?",
                    (self._rule_binding, rid),
                )
            _check_rule_access(can_continue)
            rec = self.get_rule(rid)
            _check_rule_access(can_continue)
        if publish and scope_kind == RuleScope.MATTER and scope_id:
            self.sync_matter_markdown(scope_id, can_continue=can_continue)
        return rec

    def revoke_rule(
        self,
        rule_id: str,
        *,
        expected_privacy_epoch: int | None = None,
        can_continue: Callable[[], bool] | None = None,
    ) -> bool:
        now = time.time()
        matter_id: str | None = None
        with self._rule_transaction() as publish:
            _check_rule_access(can_continue)
            if not self._epoch_valid_locked(expected_privacy_epoch):
                return False
            _check_rule_access(can_continue)
            row = self.db.execute(
                "SELECT scope_kind, scope_id FROM os_memory_rules WHERE rule_id = ?",
                (rule_id,),
            ).fetchone()
            if row is None:
                return False
            if str(row[0]) == RuleScope.MATTER.value:
                matter_id = str(row[1])
            _check_rule_access(can_continue)
            self.db.execute(
                "UPDATE os_memory_rules SET status = 'revoked', updated_at = MAX(?, updated_at + 0.000001) "
                "WHERE rule_id = ?",
                (now, rule_id),
            )
            _check_rule_access(can_continue)
        if publish and matter_id:
            self.sync_matter_markdown(matter_id, can_continue=can_continue)
        return True

    def _row_to_rule(self, row: tuple[Any, ...]) -> MemoryRule:
        return MemoryRule(
            rule_id=str(row[0]),
            scope_kind=RuleScope(str(row[1])),
            scope_id=str(row[2]),
            rule_key=str(row[3]),
            value=self._open(row[4]),
            condition=self._open(row[5]),
            status=RuleStatus(str(row[6])),
            source_event_id=str(row[7] or ""),
            source_kind=str(row[8] or "user_spoken"),
            supersedes_rule_id=str(row[9] or ""),
            expires_at=float(row[10]) if row[10] is not None else None,
            privacy_epoch=int(row[11] or 1),
            updated_at=float(row[12] or 0.0),
        )

    def get_rule(self, rule_id: str) -> MemoryRule | None:
        with self._lock:
            row = self.db.execute(
                """
                SELECT rule_id, scope_kind, scope_id, rule_key, value_enc, condition_enc,
                       status, source_event_id, source_kind, supersedes_rule_id,
                       expires_at, privacy_epoch, updated_at
                FROM os_memory_rules WHERE rule_id = ?
                """,
                (rule_id,),
            ).fetchone()
            return self._row_to_rule(row) if row else None

    def list_rules(
        self,
        *,
        scope_kind: RuleScope | None = None,
        scope_id: str | None = None,
        active_only: bool = True,
        now: float | None = None,
        current_only: bool = False,
    ) -> list[MemoryRule]:
        clauses: list[str] = []
        params: list[Any] = []
        if scope_kind is not None:
            clauses.append("scope_kind = ?")
            params.append(scope_kind.value)
        if scope_id is not None:
            clauses.append("scope_id = ?")
            params.append(scope_id)
        if active_only:
            clauses.extend(("status = 'active'", "(expires_at IS NULL OR expires_at > ?)"))
            params.append(time.time() if now is None else now)
        source = "os_memory_rules"
        with self._lock:
            if current_only:
                if self._rule_binding is None:
                    return []
                if self.db is not self.cold_store.db:
                    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
                    if self.db.execute(f"SELECT 1 FROM os_memory_rules {where} LIMIT 1", params).fetchone():
                        raise sqlite3.OperationalError("current rule versions unavailable")
                    return []
                source += " JOIN temp.os_active_rule_versions USING (rule_id, updated_at, privacy_epoch)"
                clauses.append("binding = ?")
                params.append(self._rule_binding)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = self.db.execute(
                "SELECT rule_id, scope_kind, scope_id, rule_key, value_enc, condition_enc, "
                "status, source_event_id, source_kind, supersedes_rule_id, expires_at, privacy_epoch, updated_at "
                f"FROM {source} {where} ORDER BY updated_at ASC",
                params,
            )
            return [self._row_to_rule(row) for row in rows]

    # ------------------------------------------------------------------
    # Engine runs (StarDive-managed mirror of authorized Codex/ACP threads)
    # ------------------------------------------------------------------

    def save_engine_run(
        self,
        run: EngineRunRecord,
        *,
        expected_privacy_epoch: int | None = None,
    ) -> EngineRunRecord | None:
        now = time.time()
        safe_transcript = self._sanitize_payload(run.transcript)
        with self._lock, self.db:
            if not self._epoch_valid_locked(expected_privacy_epoch):
                return None
            epoch = self.privacy_epoch()
            self.db.execute(
                """
                INSERT INTO os_engine_runs (
                    run_id, task_id, matter_id, engine_kind, thread_id,
                    status, transcript_enc, revoked, privacy_epoch, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    task_id = excluded.task_id,
                    matter_id = excluded.matter_id,
                    engine_kind = excluded.engine_kind,
                    thread_id = excluded.thread_id,
                    status = excluded.status,
                    transcript_enc = excluded.transcript_enc,
                    revoked = excluded.revoked,
                    privacy_epoch = excluded.privacy_epoch,
                    updated_at = excluded.updated_at
                """,
                (
                    run.run_id,
                    run.task_id,
                    run.matter_id,
                    run.engine_kind,
                    run.thread_id,
                    run.status,
                    self._seal(json.dumps(safe_transcript, ensure_ascii=False)),
                    1 if run.revoked else 0,
                    epoch,
                    now,
                ),
            )
        return self.get_engine_run(run.run_id)

    def _row_to_engine_run(self, row: tuple[Any, ...]) -> EngineRunRecord:
        try:
            transcript = json.loads(self._open(row[6]))
            if not isinstance(transcript, list):
                transcript = []
        except ValueError:
            transcript = []
        return EngineRunRecord(
            run_id=str(row[0]),
            task_id=str(row[1]),
            matter_id=str(row[2]) if row[2] is not None else None,
            engine_kind=str(row[3]),
            thread_id=str(row[4]),
            status=str(row[5]),
            transcript=transcript,
            revoked=bool(row[7]),
            privacy_epoch=int(row[8] or 0),
            updated_at=float(row[9] or 0.0),
        )

    def get_engine_run(self, run_id: str) -> EngineRunRecord | None:
        with self._lock:
            row = self.db.execute(
                """
                SELECT run_id, task_id, matter_id, engine_kind, thread_id,
                       status, transcript_enc, revoked, privacy_epoch, updated_at
                FROM os_engine_runs WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
            return self._row_to_engine_run(row) if row else None

    def is_authorized_engine_thread(
        self,
        *,
        engine_kind: str,
        thread_id: str,
        matter_id: str | None = None,
    ) -> bool:
        """True only for StarDive-created, unrevoked threads matching the requested matter."""
        with self._lock:
            row = self.db.execute(
                """
                SELECT matter_id, revoked FROM os_engine_runs
                WHERE engine_kind = ? AND thread_id = ?
                ORDER BY updated_at DESC LIMIT 1
                """,
                (engine_kind, thread_id),
            ).fetchone()
            if row is None or bool(row[1]):
                return False
            if matter_id is not None and row[0] != matter_id:
                return False
            return True

    def list_authorized_engine_runs(
        self,
        *,
        matter_id: str | None = None,
        engine_kind: str | None = None,
    ) -> list[EngineRunRecord]:
        clauses = ["revoked = 0"]
        params: list[Any] = []
        if matter_id is not None:
            clauses.append("matter_id = ?")
            params.append(matter_id)
        if engine_kind is not None:
            clauses.append("engine_kind = ?")
            params.append(engine_kind)
        sql = (
            "SELECT run_id, task_id, matter_id, engine_kind, thread_id, "
            "status, transcript_enc, revoked, privacy_epoch, updated_at "
            f"FROM os_engine_runs WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC"
        )
        with self._lock:
            rows = self.db.execute(sql, tuple(params)).fetchall()
            return [self._row_to_engine_run(r) for r in rows]

    # ------------------------------------------------------------------
    # Bidirectional readable Markdown views per matter
    # ------------------------------------------------------------------

    def matter_markdown_dir(self, matter: MatterRecord) -> Path | None:
        if self.markdown_dir is None:
            return None
        slug = _slugify(matter.title, matter.matter_id)
        return self.markdown_dir / "matters" / f"{slug}-{matter.matter_id}"

    def sync_matter_markdown(self, matter_id: str, *, can_continue: Callable[[], bool] | None = None) -> Path | None:
        """Render readable/editable `background.md` and `rules.md` for a matter."""
        if self.markdown_dir is None:
            return None
        _check_rule_access(can_continue)
        matter = self.get_matter(matter_id)
        if matter is None or matter.status != "active":
            return None
        mdir = self.matter_markdown_dir(matter)
        assert mdir is not None
        _check_rule_access(can_continue)
        artifacts = self.list_artifacts(matter_id=matter_id, latest_only=False, limit=30)
        _check_rule_access(can_continue)
        rules = self.list_rules(scope_kind=RuleScope.MATTER, scope_id=matter_id, active_only=True)
        _check_rule_access(can_continue)

        bg_lines = [
            f"# 事项：{matter.title}",
            "",
            f"- 事项 ID：`{matter.matter_id}`",
            f"- 摘要已覆盖事件序号：`{matter.summary_covered_seq}`",
            "",
            "## 背景摘要",
            matter.summary_md or "（暂无异步摘要，当前依赖实时事件流。）",
            "",
            "## 产出物版本",
        ]
        if artifacts:
            for art in artifacts:
                bg_lines.append(
                    f"- `{art.ref}` [{art.artifact_type}] {art.title} ({art.verification_status})"
                )
        else:
            bg_lines.append("- （暂无产出物）")
        bg_text = "\n".join(bg_lines).rstrip() + "\n"

        rule_lines = [
            f"# 有效规则：{matter.title}",
            "",
            "<!-- 可直接修改下方规则内容；StarDive 会通过文件哈希回读更新规则。 -->",
            "",
        ]
        for rule in rules:
            cond_part = f" (条件: {rule.condition})" if rule.condition else ""
            rule_lines.append(f"- `{rule.rule_id}` [{rule.rule_key}]{cond_part}: {rule.value}")
        rules_text = "\n".join(rule_lines).rstrip() + "\n"

        _atomic_write_text(mdir / "background.md", bg_text, can_continue=can_continue)
        _atomic_write_text(mdir / "rules.md", rules_text, can_continue=can_continue)
        digest = hashlib.sha256(rules_text.encode("utf-8")).hexdigest()[:24]
        with self._lock, self.db:
            _check_rule_access(can_continue)
            self.db.execute("UPDATE os_matters SET md_hash = ? WHERE matter_id = ?", (digest, matter_id))
        return mdir

    def import_edited_matter_rules(
        self, matter_id: str, *, can_continue: Callable[[], bool] | None = None
    ) -> list[MemoryRule]:
        """Read a user edit once. A lost grant must not publish even a partial edit."""
        if self.markdown_dir is None or (can_continue is not None and not can_continue()):
            return []
        epoch = self.context_epoch()
        if not epoch or (can_continue is not None and not can_continue()):
            return []
        matter = self.get_matter(matter_id)
        if matter is None or matter.status != "active":
            return []
        mdir = self.matter_markdown_dir(matter)
        if mdir is None:
            return []
        rules_file = mdir / "rules.md"
        try:
            _check_rule_access(can_continue)
            if not rules_file.exists():
                return []
            _check_rule_access(can_continue)
            raw = rules_file.read_text(encoding="utf-8")
            _check_rule_access(can_continue)
            digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
            if digest == matter.md_hash:
                return []

            with self._rule_transaction() as publish:
                _check_rule_access(can_continue)
                if self.context_epoch() != epoch:
                    return []
                _check_rule_access(can_continue)
                source = self.db.execute(
                    "SELECT updated_at, md_hash FROM os_matters WHERE matter_id = ? AND status = 'active'",
                    (matter_id,),
                ).fetchone()
                if source != (matter.updated_at, matter.md_hash):
                    raise sqlite3.OperationalError("matter changed during rule import")
                updated = self._apply_rule_edits(matter_id, raw, epoch, can_continue)
                _check_rule_access(can_continue)
            if publish:
                _check_rule_access(can_continue)
                self.sync_matter_markdown(matter_id, can_continue=can_continue)
            return updated
        except _RuleAccessRevoked:
            return []

    def _apply_rule_edits(
        self, matter_id: str, raw: str, epoch: int, can_continue: Callable[[], bool] | None
    ) -> list[MemoryRule]:
        parsed_ids: set[str] = set()
        updated: list[MemoryRule] = []
        for line in raw.splitlines():
            m = _MD_RULE_LINE_RE.match(line)
            if m:
                rid = m.group("rule_id").strip()
                key = m.group("key").strip()
                cond = (m.group("cond") or "").strip()
                val = m.group("val").strip()
            else:
                km = _MD_KEYED_BULLET_RE.match(line)
                if km:
                    key = km.group("key").strip()
                    cond = (km.group("cond") or "").strip()
                    val = km.group("val").strip()
                    rid = f"R-md-{hashlib.sha256(f'{matter_id}:{key}:{cond}:{val}'.encode('utf-8')).hexdigest()[:8]}"
                else:
                    pm = _MD_PLAIN_BULLET_RE.match(line)
                    if not pm:
                        continue
                    val = pm.group("val").strip()
                    if not val or val.startswith("<!--"):
                        continue
                    key = "custom"
                    cond = ""
                    rid = f"R-md-{hashlib.sha256(f'{matter_id}:{val}'.encode('utf-8')).hexdigest()[:8]}"
            parsed_ids.add(rid)
            _check_rule_access(can_continue)
            owner = self.db.execute(
                "SELECT scope_kind, scope_id FROM os_memory_rules WHERE rule_id = ?", (rid,)
            ).fetchone()
            _check_rule_access(can_continue)
            if owner and owner != (RuleScope.MATTER.value, matter_id):
                raise ValueError("rule belongs to a different scope")
            existing = self.get_rule(rid) if owner else None
            _check_rule_access(can_continue)
            if existing is None or existing.value != val or existing.condition != cond or existing.rule_key != key:
                rec = self.upsert_rule(
                    rule_id=rid,
                    scope_kind=RuleScope.MATTER,
                    scope_id=matter_id,
                    rule_key=key,
                    value=val,
                    condition=cond,
                    status=RuleStatus.ACTIVE,
                    source_kind="user_edit",
                    expected_privacy_epoch=epoch,
                    can_continue=can_continue,
                )
                if rec is not None:
                    updated.append(rec)

        _check_rule_access(can_continue)
        for existing in self.list_rules(scope_kind=RuleScope.MATTER, scope_id=matter_id, active_only=True):
            if existing.rule_id not in parsed_ids:
                _check_rule_access(can_continue)
                self.revoke_rule(existing.rule_id, expected_privacy_epoch=epoch, can_continue=can_continue)
        return updated

    # ------------------------------------------------------------------
    # Authoritative forgetting and full purge (zero resurrection)
    # ------------------------------------------------------------------

    def forget_matter(self, matter_id: str) -> int:
        """Forget a single matter completely and bump privacy_epoch so late callbacks cannot revive it."""
        matter = self.get_matter(matter_id)
        with self._lock, self.db:
            new_epoch = self._bump_privacy_epoch_locked()
            self.db.execute(
                """
                DELETE FROM os_memory_rules
                WHERE scope_kind = 'task'
                  AND scope_id IN (SELECT task_id FROM os_tasks WHERE matter_id = ?)
                """,
                (matter_id,),
            )
            self.db.execute("DELETE FROM os_events WHERE matter_id = ?", (matter_id,))
            self.db.execute("DELETE FROM os_tasks WHERE matter_id = ?", (matter_id,))
            self.db.execute("DELETE FROM os_artifacts WHERE matter_id = ?", (matter_id,))
            self.db.execute(
                "DELETE FROM os_memory_rules WHERE scope_kind = 'matter' AND scope_id = ?",
                (matter_id,),
            )
            self.db.execute("DELETE FROM os_engine_runs WHERE matter_id = ?", (matter_id,))
            self.db.execute("DELETE FROM os_matters WHERE matter_id = ?", (matter_id,))
        if matter is not None:
            mdir = self.matter_markdown_dir(matter)
            if mdir is not None and mdir.exists():
                shutil.rmtree(mdir, ignore_errors=True)
        return new_epoch

    def purge_all(self, *, purge_cold_store: bool = True) -> int:
        """Crash-safe full memory purge across all Agent OS tables, Markdown exports, and ColdMemoryStore."""
        with self._lock, self.db:
            new_epoch = self._bump_privacy_epoch_locked()
            self.db.execute(
                "INSERT INTO os_meta (key, value) VALUES ('pending_purge_epoch', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(new_epoch),),
            )
        with self._lock, self.db:
            for tbl in (
                "os_events",
                "os_tasks",
                "os_artifacts",
                "os_memory_rules",
                "os_engine_runs",
                "os_matters",
            ):
                self.db.execute(f"DELETE FROM {tbl}")
            self.db.execute(
                "INSERT INTO os_meta (key, value) VALUES ('pending_purge_epoch', '0') "
                "ON CONFLICT(key) DO UPDATE SET value = '0'"
            )
        if self.markdown_dir is not None:
            matters_root = self.markdown_dir / "matters"
            if matters_root.exists():
                shutil.rmtree(matters_root, ignore_errors=True)
        if purge_cold_store:
            self.cold_store.purge_scope("", vacuum=False)
        return new_epoch
