"""Cross-platform parity and behavior tests for 9-step AX pruning and incremental diff."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from typing import AsyncIterator

from PIL import Image

from freefall.config import Config
from freefall.elements import ElementTable
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import HEADER, Session
from freefall.stardive.adapters.base import ModelSessionAdapter, TurnTelemetry
from freefall.stardive.ax_diff import AXDiffTracker, PrunedNode, prune_ax_tree, prune_element_table
from freefall.stardive.context import CompactionPolicy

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


def _jpeg(w: int = 1000, h: int = 500, color=(200, 200, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


async def _push_frame_and_table(s: Session, seq: int, elements: list[dict] | None, *, color=(200, 200, 200)) -> None:
    s.media(HEADER.pack(1, float(seq), seq) + _jpeg(1000, 500, color=color))
    await s.receive(
        json.dumps(
            {
                "type": "media.frame.meta",
                "id": f"m_{seq}",
                "session": s.id,
                "ts": float(seq),
                "data": {"seq": seq, "width": 1000, "height": 500, "display": 1, "scale": 1},
            }
        )
    )
    if elements is not None:
        await s.receive(
            json.dumps(
                {
                    "type": "ax.elements",
                    "id": f"e_{seq}",
                    "session": s.id,
                    "ts": float(seq),
                    "data": {"table": f"t_{seq}", "frame_seq": seq, "frame": [1000, 500], "elements": elements},
                }
            )
        )


class _AXStubAdapter(ModelSessionAdapter):
    arch = "realtime_ws"
    model = "qwen3.8-omni-flash-realtime"
    name = "stub:ax"

    def __init__(self, replies: list[tuple[str, str]], *, arch: str = "realtime_ws") -> None:
        super().__init__()
        self.arch = arch
        self._replies = list(replies)
        self.seen_texts: list[str] = []
        self._ws = object() if arch == "realtime_ws" else None

    async def disconnect_idle(self) -> None:
        self._ws = None

    async def stream_turn(
        self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None
    ) -> AsyncIterator[str]:
        if self.arch == "realtime_ws" and self._ws is None:
            self._ws = object()
        self.seen_texts.append(user_text)
        txt, err = self._replies.pop(0) if self._replies else ("done ok\n", "")
        self.last_telemetry = TurnTelemetry(
            model=self.model,
            arch=self.arch,
            audio_mode="text",
            ttft_ms=10.0,
            error=err,
            raw_text=txt,
        )
        for ch in txt:
            yield ch


class _AXFakeWS:
    def __init__(self, holder: list[Session | None]) -> None:
        self._holder = holder

    async def send(self, raw) -> None:
        msg = json.loads(raw) if isinstance(raw, str) else {}
        s = self._holder[0]
        if s is None or msg.get("type") != "computer.commands":
            return
        for item in (msg.get("data") or {}).get("cmds") or []:
            s.resolve(item["cmd_id"], {"ok": True, "at": 1.5, "observed": {"via": "pid-events"}})
            seq = s.ring.seq + 1

            async def _push_next(seq=seq):
                await _push_frame_and_table(
                    s,
                    seq,
                    [
                        {
                            "n": 1,
                            "role": "AXButton",
                            "title": "Save",
                            "x": 200,
                            "y": 100,
                            "w": 100,
                            "h": 40,
                            "enabled": False,
                        },
                        {"n": 2, "role": "AXButton", "title": "Done", "x": 400, "y": 100, "w": 100, "h": 40},
                    ],
                    color=(40 * seq % 255, 100, 180),
                )

            asyncio.get_running_loop().create_task(_push_next())


def test_qwen_direct_attaches_incremental_ax_diff_and_respects_all_boundaries():
    async def _run():
        holder: list[Session | None] = [None]
        s = Session(Config(stt="none"), _AXFakeWS(holder))
        holder[0] = s
        s.owner = True
        s.mode = "background"
        s.modes.add("background")
        s.capture_mode = "app"
        s.target_app = "FixtureApp"

        # M1: first turn fails with realtime_timeout -> must NOT commit baseline -> second turn still gets snapshot.
        adapter = _AXStubAdapter(
            [
                ("", "realtime_timeout"),
                ("click 250 240\n", ""),
                ("done saved\n", ""),
                ("done after hold\n", ""),
                ("done after reconnect\n", ""),
            ]
        )
        agent = QwenDirectLiveAgent(
            s, "raixis:qwen3.8-omni-flash-realtime", adapter=adapter, max_steps=4, heartbeat_s=0.15
        )
        s.live = agent
        await agent.start()

        await _push_frame_and_table(
            s,
            1,
            [
                {"n": 1, "role": "AXButton", "title": "Save", "x": 200, "y": 100, "w": 100, "h": 40},
                {
                    "n": 2,
                    "role": "AXSecureTextField",
                    "title": "Secret",
                    "value": "PW999",
                    "x": 10,
                    "y": 10,
                    "w": 50,
                    "h": 20,
                },
            ],
        )

        # Turn 1 fails -> snapshot sent, NOT committed.
        await agent._run_utterance(None, "try once", text_input=True)
        # Turn 2 succeeds -> MUST still emit full snapshot, then diff on step 2.
        await agent._run_utterance(None, "click save", text_input=True)

        # S1: hold -> resume with frame 3 and NO new element table -> tables_from=3 blocks stale table (frame_seq=2).
        s.note_frames_held("secure")
        s.note_frames_held(None)
        await _push_frame_and_table(s, 3, None, color=(150, 150, 150))
        await agent._run_utterance(None, "describe after hold", text_input=True)

        # C1 + M2: after new table arrives + WS idle disconnect, next turn MUST emit fresh snapshot (not unchanged).
        await _push_frame_and_table(
            s,
            4,
            [{"n": 1, "role": "AXButton", "title": "Fresh", "x": 200, "y": 100, "w": 100, "h": 40}],
            color=(180, 180, 180),
        )
        await adapter.disconnect_idle()
        await agent._run_utterance(None, "after reconnect", text_input=True)

        # S3: capture_mode="screen" even with target_app set -> private_capture is False -> NO AX snapshot.
        s.capture_mode = "screen"
        await agent._run_utterance(None, "screen mode check", text_input=True)

        await agent.close()
        return adapter.seen_texts

    seen = asyncio.run(_run())
    assert "[AX snapshot (0..1000)]" in seen[0]
    assert "[AX snapshot (0..1000)]" in seen[1]  # M1: failed turn 1 did not advance baseline
    assert '+c1 button "Save" @250,240' in seen[1]
    assert "PW999" not in seen[1]
    assert "[AX diff (0..1000)]" in seen[2]
    assert '~c1 button "Save" (disabled) @250,240' in seen[2]
    assert '+c2 button "Done" @450,240' in seen[2]
    assert "[AX " not in seen[3]  # S1: stale pre-hold table blocked by tables_from
    assert "[AX snapshot (0..1000)]" in seen[4]  # C1/M2: reconnect emits fresh snapshot
    assert '+c1 button "Fresh" @250,240' in seen[4]
    assert "[AX " not in seen[5]  # S3: capture_mode="screen" blocked


def test_qwen_direct_http_compaction_resets_ax_diff_on_same_turn():
    """C1 + M2: compaction on non-WS HTTP adapter resets tracker before generating that turn's AX block."""

    async def _run():
        holder: list[Session | None] = [None]
        s = Session(Config(stt="none"), _AXFakeWS(holder))
        holder[0] = s
        s.owner = True
        s.mode = "background"
        s.modes.add("background")
        s.capture_mode = "app"
        s.target_app = "FixtureApp"

        adapter = _AXStubAdapter([("done 1\n", ""), ("done 2\n", ""), ("done 3\n", "")], arch="multimodal_http")
        agent = QwenDirectLiveAgent(
            s,
            "raixis:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=2,
            heartbeat_s=0.15,
        )
        agent.context.policy = CompactionPolicy(max_turns_before_compact=2)
        s.live = agent
        await agent.start()
        await _push_frame_and_table(
            s, 1, [{"n": 1, "role": "AXButton", "title": "Save", "x": 200, "y": 100, "w": 100, "h": 40}]
        )

        await agent._run_utterance(None, "turn 1", text_input=True)
        await agent._run_utterance(None, "turn 2", text_input=True)
        await agent._run_utterance(None, "turn 3 triggers compaction", text_input=True)
        await agent.close()
        return adapter.seen_texts, agent.context.compactions

    seen, compactions = asyncio.run(_run())
    assert compactions >= 1
    assert "[AX snapshot (0..1000)]" in seen[0]
    assert "[AX: unchanged]" in seen[1]
    assert "[AX snapshot (0..1000)]" in seen[2]
