"""Unified managed 4-table memory policy for hosted and open-source fast-brain sessions (Lane C / G7).

Ensures startup, mid-session toggle-on (`memory_on: False -> True`), process
restart resume, and full revocation behave symmetrically across both official
hosted (`raixis-realtime:*`) and open-source builds while preserving strict
async write thread isolation.
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
import re
import sqlite3
from typing import Any

from freefall.raixis_auth import _while_shared
from freefall.stardive.context import ColdMemoryStore, ContextManager, ScopeSnapshot

MANAGED_DB_FILENAME = "stardive-memory.sqlite"
_PRE_STARDIVE_DB_FILENAME = "fastbrain-memory.sqlite"


def is_corrupt_sqlite_error(exc: sqlite3.DatabaseError) -> bool:
    # Extended SQLite result codes retain the primary code in the low byte.
    return (getattr(exc, "sqlite_errorcode", 0) & 0xFF) in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)


def _unlink_corrupt_sqlite_files(disk_path: Path) -> None:
    """Remove a corrupt managed SQLite database and its WAL/SHM sidecars safely."""
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(disk_path) + suffix)
        with suppress(OSError):
            if candidate.exists() and not candidate.is_symlink():
                _while_shared(candidate.unlink)


def clear_legacy_store(directory: Path) -> None:
    """Only on explicit clear, remove the pre-rename database and its sidecars."""
    legacy = directory / _PRE_STARDIVE_DB_FILENAME
    if legacy.exists() and not legacy.is_symlink():
        _unlink_corrupt_sqlite_files(legacy)


def open_managed_cold_store(
    disk_path: Path,
    *,
    encrypt: bool = True,
    reuse_frames: bool = True,
) -> ColdMemoryStore:
    """Open the managed encrypted disk SQLite store, quarantining corrupt files cleanly."""
    try:
        return ColdMemoryStore(disk_path, encrypt=encrypt, reuse_frames=reuse_frames)
    except sqlite3.DatabaseError as exc:
        if not is_corrupt_sqlite_error(exc):
            raise
        _unlink_corrupt_sqlite_files(disk_path)
        return ColdMemoryStore(disk_path, encrypt=encrypt, reuse_frames=reuse_frames)


@dataclass(frozen=True)
class ManagedMemoryPolicy:
    """Single source of truth for whether a fast-brain session persists to disk."""

    use_disk: bool
    managed_disk: bool
    db_path: str | Path
    encrypt: bool


def resolve_managed_memory_policy(
    session: Any,
    *,
    explicit_db: str | Path | None = None,
    encrypt_memory: bool = False,
) -> ManagedMemoryPolicy:
    """Resolve storage target identically at startup and on mid-session toggle-on.

    Both official hosted and open-source sessions authorize the encrypted
    managed disk store whenever `session.owner`, `session.memory_on`, and
    `session.cfg.data_dir` are set (and no explicit override DB is supplied).
    """
    if explicit_db is not None:
        return ManagedMemoryPolicy(
            use_disk=str(explicit_db) != ":memory:",
            managed_disk=False,
            db_path=explicit_db,
            encrypt=encrypt_memory or (str(explicit_db) != ":memory:"),
        )

    data_dir = getattr(getattr(session, "cfg", None), "data_dir", "") or ""
    authorized = (
        bool(getattr(session, "owner", False)) and bool(getattr(session, "memory_on", False)) and bool(data_dir)
    )
    # A queued purge would erase writes from a newly enabled disk store.
    # Keep both new agents and mid-session upgrades in RAM until it finishes.
    if authorized and not getattr(session, "_fastbrain_purge_active", False):
        disk_path = Path(data_dir).expanduser() / MANAGED_DB_FILENAME
        return ManagedMemoryPolicy(
            use_disk=True,
            managed_disk=True,
            db_path=disk_path,
            encrypt=True,
        )

    return ManagedMemoryPolicy(
        use_disk=False,
        managed_disk=False,
        db_path=":memory:",
        encrypt=encrypt_memory,
    )


@dataclass(frozen=True)
class PreparedStore:
    store: ColdMemoryStore
    snapshot: ScopeSnapshot | None
    last_step: int


def _ram_vfs_files(context: Any) -> dict[str, str]:
    old_store: ColdMemoryStore = context.store
    old_prefix: str = getattr(context, "_prefix", "")
    # Snapshot any custom user VFS files created in RAM before swapping stores.
    extra_vfs_files: dict[str, str] = {}
    with suppress(Exception):
        for rel_path, content in old_store.list_files(
            prefix=old_prefix, include_internal=False, max_age_s=old_store.ttl_seconds
        ).items():
            if rel_path.startswith("vfs/") and rel_path not in ("vfs/notes.md", "vfs/compacted.md"):
                extra_vfs_files[rel_path] = content
    return extra_vfs_files


def has_ram_state(context: Any, *, files: dict[str, str] | None = None) -> bool:
    return bool(
        context._primary_goal is not None
        or context._live_notes
        or context._window_turns
        or context._compacted_summary
        or (_ram_vfs_files(context) if files is None else files)
    )


def prepare_after_clear(disk_path: Path, scope_key: str, migrate: bool) -> PreparedStore:
    """Prepare only the reads needed by this handoff. No live state escapes the owning loop."""
    prefix = scope_key if scope_key.endswith("/") else scope_key + "/"
    store = ColdMemoryStore(disk_path, encrypt=True, reuse_frames=True)
    try:
        if migrate:
            return PreparedStore(store, None, int(store.max_logical_step(prefix) or 0))
        snapshot = ScopeSnapshot.read(store, prefix)
        if snapshot.checkpoint or snapshot.history or snapshot.tasks or snapshot.files:
            # Validate restored fields in isolation before replacing any active state.
            probe = ContextManager(store=store, scope_key=scope_key, hydrate=False)
            probe._hydrate_from_store(snapshot)
            if probe._hydration_error:
                raise ValueError("unreadable memory snapshot")
        return PreparedStore(store, snapshot, 0)
    except BaseException:
        store.close()
        raise


def upgrade_context_to_managed_disk(
    context: Any,
    *,
    disk_path: Path,
    scope_key: str,
    pending_purge: bool = False,
) -> tuple[ColdMemoryStore, bool]:
    """Safely upgrade a live `:memory:` context onto the encrypted managed SQLite store.

    Drains any queued `:memory:` closures before swapping so `_drain_writes`
    never touches a closed `:memory:` connection, then either hydrates existing
    durable state (if RAM is fresh) or enqueues current RAM goal/notes/turns
    onto the new disk store so restart resume is 100% symmetric with startup-on.

    Returns `(old_store, purged_pending)`.
    """
    new_store = open_managed_cold_store(disk_path, encrypt=True, reuse_frames=True)
    purged = False
    if pending_purge:
        with suppress(Exception):
            new_store.purge_scope("", vacuum=False)
            purged = True

    return attach_managed_store(context, new_store, scope_key), purged


def attach_managed_store(
    context: Any, new_store: ColdMemoryStore, scope_key: str, *, prepared: PreparedStore | None = None
) -> ColdMemoryStore:
    """Adopt on the owning loop, using the current RAM contents even if work arrived during the read."""
    old_store: ColdMemoryStore = context.store
    extra_vfs_files = _ram_vfs_files(context)
    # Drain any pending writes that captured `old_store` (`:memory:` writes run
    # synchronously on the event loop, never in a worker thread, so draining
    # them here eliminates any race before closing `old_store`).
    shutdown_pending = False
    while not context.writes.empty():
        item = context.writes.get_nowait()
        context.writes.task_done()
        if item is None:
            shutdown_pending = True

    # Bump generation so any in-flight closure referencing `old_store` becomes a no-op,
    # and resolve any pending VFS write futures so callers never hang.
    context._rev += 1
    fail_vfs = getattr(context, "_fail_pending_vfs_futures", None)
    if callable(fail_vfs):
        fail_vfs("memory_disabled")
    if hasattr(context, "_pending"):
        context._pending.clear()
    if hasattr(context, "_archive_ids"):
        context._archive_ids.clear()
    context.store = new_store
    context._prefix = scope_key if scope_key.endswith("/") else scope_key + "/"
    context._stable_scope = True
    context._persistence_enabled = True
    context._hydration_error = ""

    if not has_ram_state(context, files=extra_vfs_files):
        if prepared is None:
            context._hydrate_from_store()
        else:
            context._hydrate_from_store(prepared.snapshot)
    else:
        # Prevent logical_step collisions with pre-existing disk history by rebasing
        # RAM step counters strictly above the highest persisted logical_step in this scope.
        disk_max_step = prepared.last_step if prepared else 0
        if prepared is None:
            with suppress(Exception):
                disk_max_step = int(new_store.max_logical_step(context._prefix) or 0)
        if disk_max_step > 0:
            context._step_counter += disk_max_step
            # Keep the current voice task's cutoff and action receipts in the
            # same step space as the rebased steering notes and failures.
            if getattr(context, "voice_floor", None) is not None:
                context.voice_floor += disk_max_step
            for idx, line in enumerate(context._live_actions):
                if match := re.match(r"^\[step (\d+)\]", line):
                    context._live_actions[idx] = f"[step {int(match[1]) + disk_max_step}]" + line[match.end() :]
            if getattr(context, "_header_step", 0) > 0:
                context._header_step += disk_max_step
            if context._primary_goal is not None:
                context._primary_goal = replace(
                    context._primary_goal, step_id=context._primary_goal.step_id + disk_max_step
                )
            if context._goal is not None:
                g_step, g_text, g_wav = context._goal
                context._goal = (g_step + disk_max_step, g_text, g_wav)
            if context._steering_notes:
                rebased_steering = [replace(n, step_id=n.step_id + disk_max_step) for n in context._steering_notes]
                context._steering_notes.clear()
                context._steering_notes.extend(rebased_steering)
            if context._failures:
                rebased_failures = [replace(f, step_id=f.step_id + disk_max_step) for f in context._failures]
                context._failures.clear()
                context._failures.extend(rebased_failures)
            if context._step_index:
                rebased_idx = [replace(s, step_id=s.step_id + disk_max_step) for s in context._step_index]
                context._step_index.clear()
                context._step_index.extend(rebased_idx)
            for turn in context._window_turns:
                turn.step_id += disk_max_step

        gen = context._rev
        if context._primary_goal is not None and context._primary_goal.text:
            context._enqueue_write(
                None,
                partial(
                    new_store.upsert_task,
                    context._prefix + "voice_goal",
                    context._primary_goal.text,
                    context._primary_goal.status,
                    scope=context._prefix,
                ),
                generation=gen,
            )
        notes = context._live_notes.strip()
        if notes:
            context._enqueue_write(
                None,
                partial(new_store.write_file, context._prefix + "vfs/notes.md", notes, scope=context._prefix),
                generation=gen,
            )
        elif context._primary_goal is not None:
            # Avoid Frankenstein context where a new RAM goal inherits stale disk notes.
            context._enqueue_write(
                None,
                partial(new_store.delete_file, context._prefix + "vfs/notes.md", scope=context._prefix),
                generation=gen,
            )
        compacted = context._compacted_summary.strip()
        if compacted:
            context._enqueue_write(
                None,
                partial(new_store.write_file, context._prefix + "vfs/compacted.md", compacted, scope=context._prefix),
                generation=gen,
            )
        elif context._primary_goal is not None:
            context._enqueue_write(
                None,
                partial(new_store.delete_file, context._prefix + "vfs/compacted.md", scope=context._prefix),
                generation=gen,
            )
        for rel_path, content in extra_vfs_files.items():
            context._enqueue_write(
                None,
                partial(new_store.write_file, context._prefix + rel_path, content, redact=True, scope=context._prefix),
                generation=gen,
            )
        for turn in list(context._window_turns):
            if prepared is not None and not turn.completed:
                continue
            if turn.frame is not None and hasattr(context, "_pending"):
                context._pending[turn.step_id] = turn.frame
            record = replace(turn, recalled_frame=None)
            context._enqueue_write(
                turn.step_id,
                partial(new_store._archive_turn, record, context._prefix),
                generation=gen,
            )
        context._queue_checkpoint(generation=gen)

    if shutdown_pending:
        context.writes.put_nowait(None)

    return old_store
