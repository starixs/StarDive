"""A failed write or revoked read must never substitute a different set of rules."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from freefall.stardive.agent_os.context_view import ContextViewBuilder
from freefall.stardive.agent_os.conversation import ConversationCoordinator
from freefall.stardive.agent_os.models import RuleScope, TaskRecord
from freefall.stardive.agent_os.store import AgentOSStore

_CASES = Path(__file__).resolve().parents[1] / "protocol/client-contract/matter_context_cases.json"
_EDITS = json.loads(_CASES.read_text(encoding="utf-8"))["rule_edits"]


def _view(views, route, task=None):
    if route == "fast":
        return views.build_fast_brain_view(query_text="current")
    if route == "long":
        return views.build_longform_view(query_text="current")
    task = task or TaskRecord("T", "A", "current", "queued")
    return views.build_slow_brain_view(task=task, raw_utterance="current", intent_hint="")


def _reject_write(store, stage):
    if stage == "commit":
        store.db.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE valid_change (id INTEGER PRIMARY KEY);
            CREATE TABLE changes (id INTEGER REFERENCES valid_change(id) DEFERRABLE INITIALLY DEFERRED);
            CREATE TRIGGER reject_change AFTER UPDATE ON os_memory_rules
            BEGIN INSERT INTO changes VALUES (1); END;
        """)
    else:
        store.db.executescript("""
            CREATE TRIGGER reject_change AFTER INSERT ON os_memory_rules
            WHEN NEW.rule_id = 'replacement'
            BEGIN SELECT RAISE(ABORT, 'rejected rule'); END;
        """)


@pytest.mark.parametrize("operation", ["same", "replacement", "revoke", "abort"])
def test_failed_rule_change_keeps_original_task_and_binding(operation):
    with closing(AgentOSStore()) as store:
        coord = ConversationCoordinator(store)
        coord.set_current_matter("A")
        task = store.upsert_task(TaskRecord("T", "A", "current", "running", run_id="now"))
        views = ContextViewBuilder(coord, can_read_history=lambda: False, current_access=lambda: "task")
        args = dict(scope_kind=RuleScope.TASK, scope_id="T", rule_key="format")
        old = store.upsert_rule(rule_id="old", value="keep current", **args)
        other = AgentOSStore(store.cold_store)
        peer = other.upsert_rule(scope_kind=RuleScope.TASK, scope_id="T", rule_key="peer", value="different binding")
        _reject_write(store, "abort" if operation == "abort" else "commit")

        def change():
            if operation == "revoke":
                return store.revoke_rule("old")
            return store.upsert_rule(rule_id="old" if operation == "same" else "replacement", value="new", **args)

        with pytest.raises(sqlite3.IntegrityError):
            change()
        assert store.get_rule("old") == old and store.get_rule("replacement") is None
        assert _view(views, "file", task).effective_rules == (old,)
        assert other.list_rules(current_only=True) == [peer]
        store.db.execute("DROP TRIGGER reject_change")
        updated = change()
        assert _view(views, "file", task).effective_rules == (() if operation == "revoke" else (updated,))


def test_same_rule_id_and_clock_on_a_different_binding_never_authorize_new_text(tmp_path, monkeypatch):
    db = tmp_path / "local.db"
    with closing(AgentOSStore(db_path=db)) as first, closing(AgentOSStore(db_path=db)) as second:
        shared = AgentOSStore(first.cold_store)
        args = dict(rule_id="stable", scope_kind=RuleScope.GLOBAL, scope_id="global", rule_key="format")
        with monkeypatch.context() as patch:
            patch.setattr("freefall.stardive.agent_os.store.time.time", lambda: 100.0)
            first.upsert_rule(value="first", **args)
            current = shared.upsert_rule(value="second", **args)
            assert not first.list_rules(current_only=True)
            assert shared.list_rules(current_only=True) == [current]
            second.upsert_rule(value="foreign", **args)
            assert not shared.list_rules(current_only=True)
        assert not first.db.execute(
            "SELECT name FROM main.sqlite_master WHERE name='os_active_rule_versions'"
        ).fetchone()
    with closing(AgentOSStore(db_path=db)) as reopened:
        assert not reopened.list_rules(current_only=True)


def test_task_rule_survives_approval_but_does_not_follow_a_reused_task_id():
    with closing(AgentOSStore()) as store:
        coord = ConversationCoordinator(store)
        coord.set_current_matter("A")
        task = store.upsert_task(TaskRecord("T", "A", "current", "running", run_id="first"))
        rule = store.upsert_rule(scope_kind=RuleScope.TASK, scope_id="T", rule_key="format", value="first run")
        views = ContextViewBuilder(coord, can_read_history=lambda: False, current_access=lambda: "task")
        approval = store.upsert_task(replace(task, status="awaiting_approval"))
        assert _view(views, "file", approval).effective_rules == (rule,)
        other = store.upsert_task(replace(task, run_id="second", status="queued"))
        assert not _view(views, "file", other).effective_rules
        assert not _view(views, "file", task).effective_rules


@pytest.mark.parametrize("route", ["fast", "long", "file"])
@pytest.mark.parametrize("case", _EDITS, ids=lambda case: case["change"])
def test_edit_requires_permission_and_original_binding_through_read(tmp_path, monkeypatch, route, case):
    db = tmp_path / "local.db"
    root = tmp_path / "views"
    change = case["change"]
    with closing(AgentOSStore(db_path=db, markdown_dir=root)) as store:
        matter = store.upsert_matter(matter_id="A", title="Alpha")
        store.upsert_matter(matter_id="B", title="Beta")
        coord = ConversationCoordinator(store)
        coord.set_current_matter("A")
        store.upsert_rule(scope_kind=RuleScope.MATTER, scope_id="A", rule_key="format", value="initial")
        path = store.matter_markdown_dir(matter) / "rules.md"
        path.write_text("- [format]: revised\n", encoding="utf-8")
        before = path.read_bytes()
        enabled, generation = change != "denied", "old"
        views = ContextViewBuilder(coord, can_read_history=lambda: enabled, session_generation=lambda: generation)
        read_text = Path.read_text
        reads = []

        def read(file, *args, **kwargs):
            nonlocal enabled, generation
            text = read_text(file, *args, **kwargs)
            if file == path:
                reads.append(file)
                if change == "revoked":
                    enabled = False
                if change == "matter":
                    coord.set_current_matter("B")
                if change == "session":
                    generation = "new"
            return text

        with monkeypatch.context() as patch:
            patch.setattr(Path, "read_text", read)
            result = _view(views, route)
        assert len(reads) == case["reads"]
        assert bool(result.privacy_epoch) is case["import"]
        assert (before != path.read_bytes()) is case["import"]
        expected = ["revised" if case["import"] else "initial"]
        assert [r.value for r in store.list_rules(scope_id="A")] == expected
    with closing(AgentOSStore(db_path=db, markdown_dir=root)) as reopened:
        assert [r.value for r in reopened.list_rules(scope_id="A")] == expected


@pytest.mark.parametrize("route", ["fast", "long", "file"])
@pytest.mark.parametrize("history", [False, True])
def test_revoke_during_global_rules_stops_before_the_next_scope(monkeypatch, route, history):
    with closing(AgentOSStore()) as store:
        store.upsert_matter(matter_id="A", title="Alpha")
        coord = ConversationCoordinator(store)
        coord.set_current_matter("A")
        enabled = True
        views = ContextViewBuilder(
            coord,
            can_read_history=lambda: enabled and history,
            current_access=lambda: "session" if enabled else "",
        )
        original = store.list_rules
        reads = []

        def revoke(**kwargs):
            nonlocal enabled
            reads.append(kwargs["scope_kind"])
            result = original(**kwargs)
            enabled = False
            return result

        monkeypatch.setattr(store, "list_rules", revoke)
        assert not _view(views, route).privacy_epoch
        assert reads == [RuleScope.GLOBAL]


@pytest.mark.parametrize("stage", ["commit", "abort"])
def test_whole_edit_rolls_back_without_overwriting_input(tmp_path, stage):
    with closing(AgentOSStore(db_path=tmp_path / "local.db", markdown_dir=tmp_path / "views")) as store:
        matter = store.upsert_matter(matter_id="A", title="Alpha")
        old = store.upsert_rule(scope_kind=RuleScope.MATTER, scope_id="A", rule_key="format", value="initial")
        path = store.matter_markdown_dir(matter) / "rules.md"
        path.write_text("- [first]: new\n- `replacement` [format]: changed\n", encoding="utf-8")
        before = path.read_bytes()
        _reject_write(store, stage)
        with pytest.raises(sqlite3.IntegrityError):
            store.import_edited_matter_rules("A")
        assert store.list_rules(scope_id="A", active_only=False) == [old]
        assert store.list_rules(current_only=True) == [old]
        assert path.read_bytes() == before
        store.db.execute("DROP TRIGGER reject_change")
        assert {r.value for r in store.import_edited_matter_rules("A")} == {"new", "changed"}


@pytest.mark.parametrize("outer", [False, True])
def test_revocation_while_applying_edits_discards_the_whole_batch(tmp_path, monkeypatch, outer):
    with closing(AgentOSStore(db_path=tmp_path / "local.db", markdown_dir=tmp_path / "views")) as store:
        matter = store.upsert_matter(matter_id="A", title="Alpha")
        old = store.upsert_rule(scope_kind=RuleScope.MATTER, scope_id="A", rule_key="format", value="initial")
        path = store.matter_markdown_dir(matter) / "rules.md"
        path.write_text("- [format]: changed\n- [second]: ignored\n", encoding="utf-8")
        before = path.read_bytes()
        enabled = True
        original = store.upsert_rule

        def revoke(**kwargs):
            nonlocal enabled
            assert enabled
            result = original(**kwargs)
            enabled = False
            return result

        monkeypatch.setattr(store, "upsert_rule", revoke)
        with store.db:
            if outer:
                store.db.execute("INSERT INTO os_meta VALUES ('outer', 'survives')")
            assert not store.import_edited_matter_rules("A", can_continue=lambda: enabled)
        assert not enabled
        assert store.list_rules(active_only=False) == [old]
        assert store.list_rules(current_only=True) == [old]
        assert path.read_bytes() == before
        if outer:
            assert store.db.execute("SELECT value FROM os_meta WHERE key = 'outer'").fetchone() == ("survives",)


def test_edited_id_cannot_read_or_move_a_different_matters_rule(tmp_path, monkeypatch):
    with closing(AgentOSStore(db_path=tmp_path / "local.db", markdown_dir=tmp_path / "views")) as store:
        matter = store.upsert_matter(matter_id="A", title="Alpha")
        store.upsert_matter(matter_id="B", title="Beta")
        other = store.upsert_rule(
            scope_kind=RuleScope.MATTER, scope_id="B", rule_id="other", rule_key="format", value="private"
        )
        path = store.matter_markdown_dir(matter) / "rules.md"
        path.write_text("- [first]: pending\n- `other` [format]: changed\n", encoding="utf-8")
        before = path.read_bytes()
        original = store._open

        def check(value):
            assert value != "private"
            return original(value)

        with monkeypatch.context() as patch:
            patch.setattr(store, "_open", check)
            with pytest.raises(ValueError, match="different scope"):
                store.import_edited_matter_rules("A")
        assert store.list_rules() == [other]
        assert path.read_bytes() == before


def test_import_stops_before_matter_text_if_access_changes_during_epoch_read(tmp_path, monkeypatch):
    with closing(AgentOSStore(markdown_dir=tmp_path / "views")) as store:
        store.upsert_matter(matter_id="A", title="Alpha")
        enabled = True
        original = store.context_epoch

        def revoke():
            nonlocal enabled
            result = original()
            enabled = False
            return result

        monkeypatch.setattr(store, "context_epoch", revoke)
        monkeypatch.setattr(store, "get_matter", lambda _: pytest.fail("opened matter text without permission"))
        assert store.import_edited_matter_rules("A", can_continue=lambda: enabled) == []
        assert not enabled
