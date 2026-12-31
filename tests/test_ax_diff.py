"""Cross-platform parity and behavior tests for 9-step AX pruning and incremental diff."""

from __future__ import annotations

import json
from pathlib import Path

from freefall.elements import ElementTable
from freefall.stardive.ax_diff import AXDiffTracker, PrunedNode, prune_ax_tree, prune_element_table

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "ax_diff_parity.json"


def test_ax_diff_matches_cross_platform_golden_fixture():
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    fw, fh = data["frame"]
    max_nodes = data["max_nodes"]

    pruned_1 = prune_ax_tree(data["snapshot_1"], frame_width=fw, frame_height=fh, max_nodes=max_nodes)
    assert [n.to_dict() for n in pruned_1] == data["expected_pruned_1"]

    rendered_1 = json.dumps([n.to_dict() for n in pruned_1])
    for forbidden in ("SuperSecret123", "HiddenChild", "Password", "token=abc", "Hidden Offscreen", "Invisible Zero"):
        assert forbidden not in rendered_1

    tracker = AXDiffTracker(move_threshold_norm=data["move_threshold_norm"])
    diff_1 = tracker.update(pruned_1)
    assert diff_1 == data["expected_diff_1"]
    assert tracker.update(pruned_1) == []

    pruned_2 = prune_ax_tree(data["snapshot_2"], frame_width=fw, frame_height=fh, max_nodes=max_nodes)
    diff_2 = tracker.update(pruned_2)
    assert diff_2 == data["expected_diff_2"]


def test_ax_diff_tree_hardening_hidden_offscreen_links_secure_field_drift_and_unicode():
    # C3 + S2 + M3: hidden/offscreen/zero-area text never binds or absorbs;
    # link URL in label is stripped; secure=True strips subtree; Windows "field" -> "textfield".
    root = {
        "role": "AXWindow",
        "rect": [0, 0, 100, 100],
        "children": [
            {"role": "AXStaticText", "title": "OffscreenLabel", "rect": [140, 10, 10, 10]},
            {"role": "field", "rect": [10, 10, 20, 10]},
            {
                "role": "AXButton",
                "rect": [10, 30, 20, 10],
                "children": [
                    {"role": "AXStaticText", "title": "HiddenLabel", "visible": False, "rect": [10, 30, 10, 10]},
                    {"role": "AXStaticText", "title": "ZeroLabel", "rect": [10, 30, 0, 10]},
                    {"role": "AXLink", "value": "https://example.invalid/?token=secret", "rect": [10, 30, 10, 10]},
                ],
            },
            {"role": "AXLink", "label": "https://example.invalid/?token=demo", "rect": [40, 30, 20, 10]},
            {"role": "AXTextField", "secure": True, "title": "Secret", "value": "TopSecret", "rect": [10, 50, 20, 10]},
        ],
    }
    pruned = prune_ax_tree(root, frame_width=100, frame_height=100)
    rendered = json.dumps([n.to_dict() for n in pruned])
    for forbidden in ("OffscreenLabel", "HiddenLabel", "ZeroLabel", "example.invalid", "TopSecret"):
        assert forbidden not in rendered
    assert any(n.role == "textfield" and n.name == "" for n in pruned)
    assert any(n.role == "button" and n.name == "" for n in pruned)
    assert any(n.role == "link" and n.name == "" for n in pruned)

    # C4: cumulative 10-unit moves exceed threshold 12 on step 2 (total delta 20) instead of drifting forever.
    tracker = AXDiffTracker(move_threshold_norm=12)
    outputs = []
    for x in (10, 20, 30, 40):
        outputs.append(tracker.update([PrunedNode("button", "Go", "", True, "", x, 50)]))
    assert outputs[0] == ['+c1 button "Go" @10,50']
    assert outputs[1] == []
    assert outputs[2] == ['~c1 button "Go" @30,50']
    assert outputs[3] == []

    # C5: lower() matches Swift/Rust fingerprint parity on sharp-s.
    ut = AXDiffTracker()
    ut.update([PrunedNode("button", "Straße", "", True, "", 50, 50)])
    u2 = ut.update([PrunedNode("button", "STRASSE", "", True, "", 50, 50)])
    assert u2 == ['+c2 button "STRASSE" @50,50', "-c1"]


def test_ax_diff_flat_table_redacts_secrets_keeps_labels_and_bounds_large_diffs():
    # S2 + M3: keep "API Key" label, strip secret value and link URL, keep unlabeled Windows "field".
    table = ElementTable(
        table="e1",
        frame_seq=5,
        width=1000,
        height=500,
        elements={
            1: {"role": "AXButton", "title": "Submit", "x": 450, "y": 200, "w": 100, "h": 50},
            2: {
                "role": "AXTextField",
                "title": "API Key",
                "value": "sk-" + "Z" * 30,
                "x": 100,
                "y": 100,
                "w": 100,
                "h": 30,
            },
            3: {
                "role": "AXLink",
                "label": "https://secret.local/?token=demo",
                "x": 10,
                "y": 10,
                "w": 60,
                "h": 20,
            },
            4: {"role": "field", "x": 200, "y": 100, "w": 120, "h": 30},
        },
    )
    pruned = prune_element_table(table.elements, frame_width=table.width, frame_height=table.height)
    api_nodes = [n for n in pruned if n.name == "API Key"]
    assert len(api_nodes) == 1 and api_nodes[0].value == ""
    assert any(n.role == "textfield" and n.name == "" for n in pruned)
    assert all("secret.local" not in n.name and "sk-Z" not in n.value for n in pruned)

    # C2: overflowing initial snapshot or diff falls back to bounded snapshot with consistent IDs.
    def rows(prefix: str, count: int) -> list[PrunedNode]:
        return [PrunedNode("button", f"{prefix}{i}", "", True, "", 20, 20 + i * 5) for i in range(count)]

    tracker = AXDiffTracker()
    b1 = tracker.format_prompt_block(rows("A", 80), max_lines=60)
    assert b1.startswith("[AX snapshot (0..1000)]\n")
    assert len(b1.splitlines()) == 61  # header + 60 nodes, no unsent c61..c80
    assert "+c61 " not in b1

    # Complete replacement of 31 buttons -> 62 diff lines (> 60) -> bounded snapshot fallback, next identical = unchanged.
    tracker2 = AXDiffTracker()
    tracker2.format_prompt_block(rows("A", 31), max_lines=60)
    b2 = tracker2.format_prompt_block(rows("B", 31), max_lines=60)
    assert b2.startswith("[AX snapshot (0..1000)]\n")
    assert "... (+" not in b2
    assert tracker2.format_prompt_block(rows("B", 31), max_lines=60) == "[AX: unchanged]"


def test_flat_ax_case_change_waits_for_successful_delivery():
    from freefall.elements import parse_table

    tracker = AXDiffTracker()

    def plan(title, seq):
        row = {"n": 1, "role": "AXButton", "title": title, "x": 10, "y": 10, "w": 80, "h": 34}
        table = parse_table({"table": f"t{seq}", "frame_seq": seq, "frame": [1000, 1000], "elements": [row]})
        nodes = prune_element_table(table.elements, frame_width=table.width, frame_height=table.height)
        return tracker.plan_prompt_block(nodes)

    tracker.commit_plan(plan("图层 A", 1))
    failed = plan("图层 a", 2)
    assert failed.text == '[AX diff (0..1000)]\n~c1 button "图层 a" @50,27'
    retry = plan("图层 a", 3)
    assert retry.text == failed.text
    tracker.commit_plan(retry)
    assert plan("图层 a", 4).text == "[AX: unchanged]"


def test_flat_ax_reuses_one_redaction_snapshot_per_table(monkeypatch):
    from freefall import redact

    original = redact.batch_redactor
    batches = []

    def tracked(*args, **kwargs):
        batch = original(*args, **kwargs)
        seen = []
        batches.append(seen)

        def scrub(text):
            seen.append(text)
            return batch(text)

        return scrub

    monkeypatch.setattr(redact, "batch_redactor", tracked)
    row = {"role": "AXButton", "x": 10, "y": 10, "w": 40, "h": 20}
    prune_element_table({1: row}, frame_width=200, frame_height=100)
    assert not batches
    elements = {1: {**row, "title": "详情", "value": "甲"}, 2: {**row, "title": "详情", "value": "乙"}}
    for i in range(2):
        result = prune_element_table(elements, frame_width=200, frame_height=100)
        assert [(node.name, node.value) for node in result] == [("详情", "甲"), ("详情", "乙")]
        assert len(batches) == i + 1
        assert batches[i].count("详情") == 2
        assert "甲" in batches[i] and "乙" in batches[i]


def test_flat_ax_refreshes_rules_and_does_not_fall_back_on_failure(monkeypatch):
    import pytest

    from freefall import redact

    original = redact.batch_redactor
    blue, yellow = "合成演示工作区蓝色栏目名称", "合成演示工作区黄色栏目名称"
    row = {"role": "AXButton", "x": 10, "y": 10, "w": 40, "h": 20}
    elements = {1: {**row, "title": blue, "value": yellow}, 2: {**row, "title": yellow, "value": blue}}

    def snapshot(extra=()):
        if rule is None:
            raise RuntimeError("snapshot unavailable")
        return original((*extra, rule))

    monkeypatch.setattr(redact, "batch_redactor", snapshot)
    for rule in (blue, yellow, blue):
        nodes = prune_element_table(elements, frame_width=200, frame_height=100)
        expected = [(redact.MARK, yellow), (yellow, "")] if rule == blue else [(blue, ""), (redact.MARK, blue)]
        assert [(node.name, node.value) for node in nodes] == expected
    rule = None
    with pytest.raises(RuntimeError, match="snapshot unavailable"):
        prune_element_table(elements, frame_width=200, frame_height=100)
