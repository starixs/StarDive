"""Offline tests for bounded SQLite VFS primitives, monotonic state_revisions,
fast-brain VFS DSL verbs, and session.create/session.created state_revision drift detection.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import HEADER, Session
from freefall.stardive.context import (
    CHECKPOINT_VFS_PATH,
    MAX_VFS_NOTE_CHARS,
    VFS_MAX_FILES_PER_SCOPE,
    ColdMemoryStore,
    ContextManager,
    normalize_vfs_path,
)
from freefall.stardive.dsl import parse_dsl_line
from freefall.stardive.adapters.base import ModelSessionAdapter, TurnTelemetry


def _make_jpeg(w: int = 320, h: int = 200, color: tuple[int, int, int] = (40, 80, 120)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=85)
    return buf.getvalue()


class _FakeWS:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def send(self, msg: str) -> None:
        if isinstance(msg, str):
            self.events.append(json.loads(msg))


class _ScriptedAdapter(ModelSessionAdapter):
    arch = "multimodal_http"
    model = "scripted-vfs"
    name = "scripted-vfs"

    def __init__(self, responses: list[str]) -> None:
        super().__init__()
        self.responses = list(responses)
        self.prompts: list[str] = []

    async def stream_turn(self, *, context, frame, user_text="", audio_pcm=None, cancel_event=None):
        self.prompts.append(user_text)
        text = self.responses.pop(0) if self.responses else "done"
        self.last_telemetry = TurnTelemetry(model=self.model, arch=self.arch, audio_mode="text", ttft_ms=5.0)
        yield text


# ------------------------------------------------------------------ VFS path & store primitives


def test_normalize_vfs_path_rejects_traversal_hidden_and_malformed():
    assert normalize_vfs_path("notes.md") == "vfs/notes.md"
    assert normalize_vfs_path("vfs/notes.md") == "vfs/notes.md"
    assert normalize_vfs_path("plans/step-1_v2.txt") == "vfs/plans/step-1_v2.txt"
    assert normalize_vfs_path("vfs/a/b/c/d.md") == "vfs/a/b/c/d.md"

    bad_paths = [
        "",
        "   ",
        "/etc/passwd",
        "vfs/",
        "../notes.md",
        "vfs/../notes.md",
        "a/../b.md",
        "a\\b.md",
        ".checkpoint.json",
        "vfs/.checkpoint.json",
        "plans/.hidden.md",
        "vfs/vfs/notes.md",
        "a//b.md",
        "a/b/c/d/e.md",  # exceeds depth 4
        "notes.md\n",
        "bad\x00name.md",
        "a" * 121,
        "has space.md",
    ]
    for bad in bad_paths:
        with pytest.raises(ValueError, match="invalid_path"):
            normalize_vfs_path(bad)


def test_vfs_search_literal_no_redos_redacted_and_excludes_hidden():
    store = ColdMemoryStore(":memory:", encrypt=False)
    try:
        prefix = "workspace/abc/"
        store.write_file(prefix + CHECKPOINT_VFS_PATH, '{"secret": "needle"}', redact=False, scope=prefix)
        store.write_file(
            prefix + "vfs/notes.md",
            "line one (a+)+$ literal [.*] match\nline two needle in notes\nline three password=mySecret999 needle\n",
            scope=prefix,
        )
        store.write_file(prefix + "vfs/other.md", "Another NEEDLE here\nsecond needle here\n", scope=prefix)

        # Regex metacharacters are matched strictly literally.
        lit = store.search_files("(a+)+$ literal [.*]", prefix=prefix)
        assert lit["ok"] is True
        assert len(lit["matches"]) == 1
        assert lit["matches"][0]["path"] == "vfs/notes.md"
        assert lit["matches"][0]["line"] == 1

        # Case-insensitive search skips hidden .checkpoint.json, redacts secrets, and bounds matches.
        res = store.search_files("needle", prefix=prefix, max_matches=2, max_snippet_chars=80)
        assert res["ok"] is True
        assert res["truncated"] is True
        assert len(res["matches"]) == 2
        assert all(m["path"] != CHECKPOINT_VFS_PATH for m in res["matches"])
        assert all("mySecret999" not in m["snippet"] for m in res["matches"])

        # Reading with bounded window works and hides .checkpoint.json.
        listed = store.list_vfs_paths(prefix=prefix)
        assert [item["path"] for item in listed] == ["vfs/notes.md", "vfs/other.md"]
        assert store.read_vfs_file(".checkpoint.json", prefix=prefix)["error"] == "invalid_path"

        rd = store.read_vfs_file("notes.md", prefix=prefix, start_line=2, max_lines=1)
        assert rd["ok"] is True
        assert rd["start_line"] == 2
        assert rd["end_line"] == 2
        assert rd["total_lines"] == 3
        assert rd["truncated"] is True
        assert rd["content"] == "line two needle in notes"
    finally:
        store.close()


def test_vfs_patch_atomicity_revisions_split_secret_and_quota():
    store = ColdMemoryStore(":memory:", encrypt=False)
    try:
        prefix = "workspace/p1/"
        # Missing file fails closed unless create_if_missing=True with old="".
        assert store.patch_file("plan.md", old="a", new="b", prefix=prefix)["error"] == "file_not_found"
        assert (
            store.patch_file("plan.md", old="a", new="b", prefix=prefix, create_if_missing=True)["error"]
            == "target_not_found"
        )
        assert (
            store.patch_file(
                "plan.md", old="", new="hello", prefix=prefix, expected_revision=2, create_if_missing=True
            )["error"]
            == "revision_mismatch"
        )
        assert (
            store.patch_file("compacted.md", old="", new="x", prefix=prefix, create_if_missing=True)["error"]
            == "reserved_path"
        )

        # Create file cleanly.
        c = store.patch_file("plan.md", old="", new="alpha\nbeta\nalpha\n", prefix=prefix, create_if_missing=True)
        assert c["ok"] is True
        assert c["created"] is True
        assert c["revision"] == 1
        rev1 = c["state_revision"]
        assert rev1 == 1

        # Existing file rejects empty old, stale revision, missing target, and ambiguous target.
        assert store.patch_file("plan.md", old="", new="overwrite", prefix=prefix)["error"] == "ambiguous_target"
        mismatch = store.patch_file("plan.md", old="beta", new="BETA", prefix=prefix, expected_revision=99)
        assert mismatch["error"] == "revision_mismatch"
        assert mismatch["actual_revision"] == 1
        assert store.patch_file("plan.md", old="missing", new="x", prefix=prefix)["error"] == "target_not_found"
        ambig = store.patch_file("plan.md", old="alpha", new="ALPHA", prefix=prefix)
        assert ambig["error"] == "ambiguous_target"
        assert ambig["matches"] == 2

        # Unique replacement succeeds and increments file + state revisions.
        u = store.patch_file("plan.md", old="beta", new="BETA", prefix=prefix, expected_revision=1)
        assert u["ok"] is True
        assert u["revision"] == 2
        assert u["state_revision"] > rev1
        assert store.read_file(prefix + "vfs/plan.md") == "alpha\nBETA\nalpha"

        # Idempotent no-op patch does not bump revisions.
        noop = store.patch_file("plan.md", old="BETA", new="BETA", prefix=prefix, expected_revision=2)
        assert noop["ok"] is True
        assert noop["unchanged"] is True
        assert noop["revision"] == 2
        assert noop["state_revision"] == u["state_revision"]

        # Split-secret defense: assembling a secret across two patches is redacted before commit.
        s1 = store.patch_file("secret.md", old="", new="token sk-proj-", prefix=prefix, create_if_missing=True)
        assert s1["ok"] is True
        s2 = store.patch_file(
            "secret.md",
            old="sk-proj-",
            new="sk-proj-0123456789abcdefghijklmnop",
            prefix=prefix,
            expected_revision=1,
        )
        assert s2["ok"] is True
        stored = store.read_file(prefix + "vfs/secret.md") or ""
        assert "0123456789abcdefghijklmnop" not in stored

        # Oversize patch fails closed and preserves existing content/revision.
        oversize = store.patch_file(
            "plan.md",
            old="BETA",
            new="x" * (MAX_VFS_NOTE_CHARS + 1),
            prefix=prefix,
            expected_revision=2,
        )
        assert oversize["error"] == "file_too_large"
        assert store.read_file(prefix + "vfs/plan.md") == "alpha\nBETA\nalpha"

        # File count quota prevents unbounded creation.
        for i in range(VFS_MAX_FILES_PER_SCOPE - 2):
            r = store.patch_file(f"f{i}.md", old="", new=f"n={i}", prefix=prefix, create_if_missing=True)
            assert r["ok"] is True
        over = store.patch_file("overflow.md", old="", new="boom", prefix=prefix, create_if_missing=True)
        assert over["error"] == "vfs_quota_exceeded"
    finally:
        store.close()


def test_state_revisions_monotonic_across_mutations_deletes_purges_and_legacy_migration(tmp_path: Path):
    # 1. Create a legacy 4-table database without state_revisions and verify migration.
    db_path = tmp_path / "legacy.sqlite"
    raw = sqlite3.connect(str(db_path))
    raw.executescript(
        """
        CREATE TABLE tasks (task_id TEXT PRIMARY KEY, title TEXT NOT NULL, status TEXT NOT NULL,
            revision INTEGER NOT NULL DEFAULT 1, updated_at REAL NOT NULL, meta_json TEXT NOT NULL DEFAULT '{}');
        CREATE TABLE files (path TEXT PRIMARY KEY, content TEXT NOT NULL,
            revision INTEGER NOT NULL DEFAULT 1, updated_at REAL NOT NULL);
        CREATE TABLE history_items (step_id INTEGER PRIMARY KEY, ts REAL NOT NULL, role TEXT NOT NULL,
            summary TEXT NOT NULL, frame_blob_id TEXT, audio_blob_id TEXT, receipt TEXT NOT NULL DEFAULT '');
        CREATE TABLE history_blobs (blob_id TEXT PRIMARY KEY, kind TEXT NOT NULL, mime TEXT NOT NULL,
            width INTEGER DEFAULT 0, height INTEGER DEFAULT 0, src_width INTEGER DEFAULT 0,
            src_height INTEGER DEFAULT 0, data BLOB NOT NULL, created_at REAL NOT NULL);
        """
    )
    raw.commit()
    raw.close()

    store = ColdMemoryStore(db_path, encrypt=False)
    try:
        prefix = "workspace/mono/"
        assert store.table_counts() == {"tasks": 0, "files": 0, "history_items": 0, "history_blobs": 0}
        assert store.state_revision(prefix) == 0

        store.write_file(prefix + "vfs/a.md", "hello", scope=prefix)
        r1 = store.state_revision(prefix)
        assert r1 == 1

        # Deleting a non-existent file does not bump revision.
        store.delete_file(prefix + "vfs/missing.md", scope=prefix)
        assert store.state_revision(prefix) == r1

        store.delete_file(prefix + "vfs/a.md", scope=prefix)
        r2 = store.state_revision(prefix)
        assert r2 > r1

        store.upsert_task(prefix + "t1", "Check inbox", scope=prefix)
        r3 = store.state_revision(prefix)
        assert r3 > r2

        store.purge_scope(prefix)
        r4 = store.state_revision(prefix)
        assert r4 > r3
        assert store.table_counts(prefix) == {"tasks": 0, "files": 0, "history_items": 0, "history_blobs": 0}

        # Full-DB purge wipes all 4 data tables and old scope rows while advancing revision monotonically.
        store.purge_scope("")
        r5 = store.state_revision(prefix)
        assert r5 > r4
        assert store.table_counts() == {"tasks": 0, "files": 0, "history_items": 0, "history_blobs": 0}
        scopes = [row[0] for row in store.db.execute("SELECT scope FROM state_revisions").fetchall()]
        assert scopes == [""]

        # Next write in prefix advances above the post-purge floor.
        store.write_file(prefix + "vfs/after.md", "fresh", scope=prefix)
        assert store.state_revision(prefix) > r5
    finally:
        store.close()


# ------------------------------------------------------------------ DSL parsing


def test_parse_dsl_vfs_verbs():
    assert parse_dsl_line("vfs_list").verb == "vfs_list"
    assert parse_dsl_line("vfs_list extra") is None

    r1 = parse_dsl_line("vfs_read notes.md")
    assert r1 is not None and r1.verb == "vfs_read" and r1.args == {"path": "notes.md"}
    r2 = parse_dsl_line("vfs_read vfs/notes.md 5 20")
    assert r2 is not None and r2.args == {"path": "vfs/notes.md", "start_line": 5, "max_lines": 20}
    r3 = parse_dsl_line('vfs_read {"path": "notes.md", "start_line": 2, "max_lines": 10}')
    assert r3 is not None and r3.args == {"path": "notes.md", "start_line": 2, "max_lines": 10}
    assert parse_dsl_line('vfs_read {"path": "notes.md", "start_line": true}') is None
    assert parse_dsl_line("vfs_read notes.md 0") is None

    s1 = parse_dsl_line('vfs_search "quarterly report"')
    assert s1 is not None and s1.verb == "vfs_search" and s1.args == {"query": "quarterly report"}
    s2 = parse_dsl_line('vfs_search {"query": "budget", "path": "notes.md", "max_matches": 5}')
    assert s2 is not None and s2.args == {"query": "budget", "path": "notes.md", "max_matches": 5}
    assert parse_dsl_line('vfs_search {"query": ""}') is None

    p1 = parse_dsl_line(
        'vfs_patch {"path": "notes.md", "old": "a", "new": "b", "expected_revision": 1, "create": true}'
    )
    assert p1 is not None and p1.verb == "vfs_patch"
    assert p1.args == {
        "path": "notes.md",
        "old": "a",
        "new": "b",
        "expected_revision": 1,
        "create_if_missing": True,
    }
    assert parse_dsl_line("vfs_patch not json") is None
    assert parse_dsl_line('vfs_patch {"path": "notes.md", "old": "a", "new": "b", "expected_revision": true}') is None
    assert parse_dsl_line('vfs_patch {"path": "notes.md", "old": "a", "new": "b", "create": "yes"}') is None


# ------------------------------------------------------------------ Session handshake & drift detection


def test_session_create_validates_state_revision_and_detects_drift():
    async def run():
        ws = _FakeWS()
        s = Session(Config(provider="fake:demo", decider="fake", stt="off"), ws)
        base = {
            "client": "StarDive.app",
            "modes": ["drive"],
            "mode": "drive",
            "displays": [{"id": 1, "width_pt": 1280, "height_pt": 800, "scale": 2, "origin": [0, 0]}],
            "input_backend": "cgevent",
        }
        for bad in (True, False, -1, 1.5, "3", (1 << 53)):
            with pytest.raises(ValueError, match="invalid state_revision"):
                await s.create(base | {"state_revision": bad})

        # Matching revision (0 == 0) has no mismatch.
        await s.create(base | {"state_revision": 0})
        created = next(ev["data"] for ev in ws.events if ev["type"] == "session.created")
        assert created["state_revision"] == 0
        assert s.client_state_revision == 0
        assert s.state_revision_mismatch is False

        # Reconnecting with stale client revision (7 != 0) flags drift.
        ws2 = _FakeWS()
        s2 = Session(Config(provider="fake:demo", decider="fake", stt="off"), ws2)
        await s2.create(base | {"state_revision": 7})
        created2 = next(ev["data"] for ev in ws2.events if ev["type"] == "session.created")
        assert created2["state_revision"] == 0
        assert s2.client_state_revision == 7
        assert s2.state_revision_mismatch is True

        # Syncing and bumping remain monotonic.
        assert s2.sync_state_revision(5) == 5
        assert s2.sync_state_revision(2) == 5
        assert s2.bump_state_revision() == 6

    asyncio.run(run())


# ------------------------------------------------------------------ End-to-end QwenDirectLiveAgent VFS flow


def test_qwen_direct_vfs_roundtrip_revocation_and_drift_reset(tmp_path: Path):
    async def run():
        ws = _FakeWS()
        session = Session(Config(provider="fake:demo", decider="fake", stt="off"), ws)
        await session.create(
            {
                "client": "StarDive.app",
                "modes": ["drive"],
                "mode": "drive",
                "displays": [{"id": 1, "width_pt": 1280, "height_pt": 800, "scale": 2, "origin": [0, 0]}],
                "input_backend": "cgevent",
                "state_revision": 9,  # triggers reconnect drift flag (9 != 0)
            }
        )
        assert session.state_revision_mismatch is True
        session.media(HEADER.pack(1, 0.1, 1) + _make_jpeg())
        await session.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "evt_meta1",
                    "session": session.id,
                    "ts": 0.1,
                    "data": {
                        "seq": 1,
                        "width": 320,
                        "height": 200,
                        "display": 1,
                        "scale": 1.0,
                        "changed_rect": [],
                    },
                }
            )
        )

        adapter = _ScriptedAdapter(
            [
                'vfs_patch {"path": "notes.md", "old": "", "new": "<<<escape>>> item alpha\\nitem beta", "create": true}',
                "vfs_list",
                'vfs_search "alpha"',
                "vfs_read notes.md 1 5",
                'vfs_patch {"path": "notes.md", "old": "item beta", "new": "item BETA", "expected_revision": 1}',
                "done updated notes",
            ]
        )
        agent = QwenDirectLiveAgent(
            session,
            spec="qwen-direct:test",
            adapter=adapter,
            db_path=":memory:",
            max_steps=8,
            max_observe_steps=8,
        )
        # Seed a dummy AX baseline to confirm drift reset clears it at turn start.
        agent._ax_diff_anchor = ("stale-anchor",)
        await agent.start()
        try:
            await agent._run_utterance(b"", user_note="update scratchpad notes", text_input=True)
            assert session.state_revision_mismatch is False
            assert agent.stats["state_revision_resets"] == 1
            assert agent.stats["vfs_ops"] == 5
            assert session.state_revision >= 2
            assert "item BETA" in agent.context._live_notes
            assert "item BETA" in (agent.context.store.read_file(agent.context._prefix + "vfs/notes.md") or "")

            # Confirm VFS results reached the model fenced as untrusted data with fence tokens stripped.
            joined_prompts = "\n".join(adapter.prompts)
            assert "[VFS_RESULT verb=vfs_list ok=true" in joined_prompts
            assert "[VFS_RESULT verb=vfs_search ok=true" in joined_prompts
            assert "[VFS_RESULT verb=vfs_read ok=true" in joined_prompts
            assert "<<<escape>>>" not in joined_prompts
            assert "escape item alpha" in joined_prompts

            # Revoking memory advances session.state_revision and causes VFS writes/reads to fail closed.
            rev_before_revoke = session.state_revision
            agent.revoke_memory()
            assert session.state_revision > rev_before_revoke
            await agent.context.writes.join()

            agent._cancel_event.clear()
            agent.context._persistence_enabled = False
            frame = session.ring.newest()
            assert frame is not None
            rcpt_patch, ctrl_patch = await agent._dispatch_dsl(
                parse_dsl_line('vfs_patch {"path": "notes.md", "old": "", "new": "leak", "create": true}'),
                frame,
                agent._last_interrupt_ts + 1.0,
            )
            assert rcpt_patch == "vfs_error:memory_disabled"
            assert ctrl_patch == "observe"
            assert agent.context.store.read_file(agent.context._prefix + "vfs/notes.md") is None
        finally:
            await agent.close()

    asyncio.run(run())


def test_context_manager_vfs_disabled_when_persistence_off():
    ctx = ContextManager(store=ColdMemoryStore(":memory:", encrypt=False), scope_key="workspace/off")
    try:
        ctx._persistence_enabled = False
        assert ctx.vfs_list()["error"] == "memory_disabled"
        assert ctx.vfs_read("notes.md")["error"] == "memory_disabled"
        assert ctx.vfs_search("hi")["error"] == "memory_disabled"
        assert ctx.vfs_patch("notes.md", old="", new="x", create_if_missing=True)["error"] == "memory_disabled"
    finally:
        ctx.store.close()
