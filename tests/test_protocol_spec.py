"""The machine-readable protocol (protocol/freefall-protocol.v1.json) against
the Python brain and the Swift client. No sockets, no models, no OS input.

- the schema is valid and every example validates;
- the brain receives exactly the client-to-brain events and emits exactly the
  brain-to-client events, with keyword fields the spec knows;
- every text frame a fake dry-run session emits validates;
- Protocol.swift declares the same events, and its Codable fields agree with
  the spec (names, JSON types, and what may be missing or null).
"""

import ast
import asyncio
import json
import re
from io import BytesIO
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from PIL import Image

import freefall
from freefall.config import Config
from freefall.server import session as session_mod
from freefall.server.session import HEADER, MODES, Session

SPEC_NAME = "protocol/freefall-protocol.v1.json"
C2B, B2C = "client-to-brain", "brain-to-client"


def repo_root() -> Path:
    for p in Path(__file__).resolve().parents:
        if (p / SPEC_NAME).is_file():
            return p
    raise AssertionError(f"{SPEC_NAME} not found above {__file__}")


ROOT = repo_root()
SPEC = json.loads((ROOT / SPEC_NAME).read_text(encoding="utf-8"))
DEFS = SPEC["$defs"]
VALIDATOR = Draft202012Validator(SPEC)
PKG = Path(freefall.__file__).resolve().parent


def events(direction: str) -> dict[str, str]:
    """event name -> $defs name, for one direction."""
    out = {}
    for name, d in DEFS.items():
        if d.get("x-direction") == direction:
            for ev in d.get("x-events", []):
                out[ev] = name
    return out


def envelope(kind: str, data: dict) -> dict:
    env = {"type": kind, "data": data}
    if kind in events(B2C):
        env.update(id="evt_1", session="s_1", ts=0.5)
    return env


def errors(env: dict) -> list[str]:
    return [f"{'/'.join(map(str, e.absolute_path))}: {e.message}" for e in VALIDATOR.iter_errors(env)]


# ------------------------------------------------------------------ the spec itself
def test_verified_insertion_receipt_is_ax_only_and_contains_no_field_data():
    observed = {"via": "ax-value", "ax_result": "insertion_verified"}
    result = {"cmd_id": "c_5", "ok": True, "at": 1.5, "observed": observed}
    msg = envelope("computer.command.results", {"results": [result]})
    assert not errors(msg)
    for invalid in ({"value": "draft"}, {"title": "draft"}, {"via": "hid-events"}):
        result["observed"] = observed | invalid
        assert errors(msg)


def test_single_screen_only_protocol_constraints():
    assert "4" not in SPEC["x-media"]["kinds"]
    assert "x-display-segments" not in SPEC
    assert "x-shared-displays" not in SPEC
    for forbidden_cap in (
        "live.shared-displays",
        "screen.segments.v1",
        "ax.elements",
        "input.single_window",
        "input.private_click",
        "input.bound_type",
    ):
        assert forbidden_cap not in SPEC["x-capabilities"]
    assert "AXElements" not in DEFS
    assert "ax.elements" not in DEFS["Envelope"]["properties"]["type"]["enum"]
    # SessionCreate accepts at most 1 display and rejects capture / target_app / removed capabilities.
    d1 = {"id": 1, "width_pt": 1920, "height_pt": 1080, "scale": 1, "origin": [0, 0]}
    d2 = {"id": 2, "width_pt": 1920, "height_pt": 1080, "scale": 1, "origin": [1920, 0]}
    assert not errors(envelope("session.create", {"mode": "drive", "modes": ["drive"], "displays": [d1]}))
    assert errors(envelope("session.create", {"mode": "drive", "modes": ["drive"], "displays": [d1, d2]}))
    assert errors(envelope("session.create", {"mode": "drive", "modes": ["drive"], "capture": "app"}))
    assert errors(envelope("session.create", {"mode": "drive", "modes": ["drive"], "target_app": "Safari"}))
    for forbidden_cap in (
        "live.shared-displays",
        "screen.segments.v1",
        "ax.elements",
        "input.single_window",
        "input.private_click",
        "input.bound_type",
    ):
        assert errors(
            envelope("session.create", {"mode": "drive", "modes": ["drive"], "capabilities": [forbidden_cap]})
        ), forbidden_cap
    # ClientState allows omitted or null pointer and null ax_focus.
    assert not errors(envelope("client.state", {"held": [], "frontmost_app": None}))
    assert not errors(envelope("client.state", {"held": [], "frontmost_app": None, "pointer": None, "ax_focus": None}))
    # SessionCreated rejects display_segments; FrameMeta rejects windows.
    assert errors(envelope("session.created", {"session": "s_1", "brain": "freefall/0.2", "display_segments": True}))
    assert errors(envelope("media.frame.meta", {"seq": 1, "windows": 1}))
    # WireCommand rejects removed single_window and private_click_seq fields.
    assert errors(
        envelope(
            "computer.commands",
            {"cmds": [{"cmd_id": "c", "line": "click 10 20", "seq": 1, "frame_seq": 1, "private_click_seq": 2}]},
        )
    )
    assert errors(
        envelope(
            "computer.commands",
            {"cmds": [{"cmd_id": "c", "line": "press left", "frame_seq": 1, "single_window": True}]},
        )
    )


def test_schema_is_valid_and_examples_validate():
    Draft202012Validator.check_schema(SPEC)
    checked = 0
    for name, d in DEFS.items():
        part = Draft202012Validator({"$defs": DEFS, "$ref": f"#/$defs/{name}"})
        for example in d.get("examples", []):
            assert not list(part.iter_errors(example)), (name, example)
        for ev in d.get("x-events", []):
            for example in d.get("examples", []):
                assert not errors(envelope(ev, example)), (name, ev, errors(envelope(ev, example)))
                checked += 1
    assert checked >= 30


def test_envelope_enum_and_dispatch_cover_every_event_once():
    c2b, b2c = events(C2B), events(B2C)
    assert not set(c2b) & set(b2c)
    names = set(c2b) | set(b2c)
    assert set(DEFS["Envelope"]["properties"]["type"]["enum"]) == names
    routed: dict[str, str] = {}
    for rule in DEFS["Envelope"]["allOf"]:
        cond = rule["if"]["properties"]["type"]
        target = rule["then"]["properties"]["data"]["$ref"].rsplit("/", 1)[-1]
        for ev in cond.get("enum", [cond.get("const")]):
            assert ev not in routed, f"{ev} routed twice"
            routed[ev] = target
            brain = rule["then"].get("$ref") == "#/$defs/BrainEnvelope"
            assert brain == (ev in b2c), f"{ev}: BrainEnvelope only for brain-to-client events"
    assert routed == {**c2b, **b2c}


def test_fastbrain_command_and_ink_control_fields_validate():
    cmd = dict(
        cmd_id="c_fb",
        line="wait 500",
        seq=12,
        frame_seq=12,
        mode="drive",
        frame_ts=12.5,
        epoch=3,
        elapsed_credit_ms=120.5,
        readonly_mode=False,
        sensitive_intent=True,
        prefer_hid=True,
    )
    assert not errors(envelope("computer.commands", {"cmds": [cmd], "frame_seq": 12, "frame_ts": 12.5, "epoch": 3}))
    assert not errors(envelope("computer.commands", {"cmds": [cmd | {"prefer_hid": False}]}))
    for bad in (
        {"frame_ts": -0.1},
        {"epoch": -1},
        {"epoch": 1.5},
        {"elapsed_credit_ms": -1},
        {"readonly_mode": "yes"},
        {"sensitive_intent": "yes"},
        {"prefer_hid": "yes"},
        {"prefer_hid": 1},
        {"prefer_hid": None},
    ):
        assert errors(envelope("computer.commands", {"cmds": [cmd | bad]})), bad
    ink = dict(
        shape="rect",
        params={"x": 100, "y": 200, "w": 300, "h": 150},
        frame_seq=12,
        coord_space="norm_1000",
        frame_ts=12.5,
        epoch=3,
        color="#16a34a",
        ttl_ms=8000,
    )
    assert not errors(envelope("ink.draw", ink))
    assert errors(envelope("ink.draw", ink | {"coord_space": "points"}))

    meta = dict(
        seq=18,
        width=1280,
        height=800,
        display=1,
        scale=2.0,
        changed_rect=[],
        tile_grid="AAAA",
        tile_diff_ratio=0.03125,
        tile_rgb_diff_ratio=0.046875,
        diff_tiles=[[34, 142, 210, 14, 36]],
        diff_tile_overflow=False,
    )
    assert not errors(envelope("media.frame.meta", meta))
    for bad in (
        {"tile_grid": ""},
        {"tile_grid": "A" * 4097},
        {"tile_diff_ratio": -0.01},
        {"tile_diff_ratio": 1.01},
        {"tile_rgb_diff_ratio": -0.5},
        {"tile_rgb_diff_ratio": 1.5},
        {"diff_tiles": [[1, 2, 3, 4]]},
        {"diff_tiles": [[1, 2, 3, 4, 5, 6]]},
        {"diff_tiles": [[-1, 10, 20, 4, 4]]},
        {"diff_tiles": [[1, 10, 20, 4, 4]] * 33},
        {"diff_tile_overflow": "yes"},
    ):
        assert errors(envelope("media.frame.meta", meta | bad)), bad

    for event_type, base in (
        ("say", {"text": "要操作哪个页面？"}),
        ("live.transcript", {"role": "agent", "text": "要操作哪个页面？", "final": True}),
    ):
        assert not errors(envelope(event_type, base | {"kind": "question", "options": ["微信", "浏览器"]}))
        for bad in (
            {"kind": "answer"},
            {"options": []},
            {"options": [""]},
            {"options": ["x" * 65]},
            {"options": ["A", "B", "C", "D", "E"]},
        ):
            assert errors(envelope(event_type, base | bad)), (event_type, bad)


def test_bad_frames_are_rejected():
    assert errors(envelope("session.create", {"mode": "turbo", "modes": []}))
    assert errors(envelope("computer.commands", {"cmds": [{"line": "click 1 2"}]}))  # no cmd_id
    assert errors({"type": "say", "data": {"text": "hi"}})  # brain frames carry id, session, ts
    assert errors(envelope("ax.elements", {"table": "t", "frame_seq": 1, "frame": [1, 1]}))
    assert errors({"type": "unknown.event", "data": {}})


def test_media_header_and_modes_match_the_brain():
    media = SPEC["x-media"]
    assert media["header_struct"] == HEADER.format
    assert media["header_bytes"] == HEADER.size
    assert set(SPEC["x-modes"]) == MODES
    assert SPEC["x-default-mode"] == "drive"


# ------------------------------------------------------------------ Python brain (static)
def _const(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def received_by_brain() -> set[str]:
    tree = ast.parse(Path(session_mod.__file__).read_text(encoding="utf-8"))
    got: set[str] = set()
    for fn in ast.walk(tree):
        if isinstance(fn, ast.AsyncFunctionDef) and fn.name == "receive":
            for node in ast.walk(fn):
                if isinstance(node, ast.MatchValue) and _const(node.value):
                    got.add(node.value.value)
    hub = ast.parse((PKG / "server" / "__init__.py").read_text(encoding="utf-8"))
    for node in ast.walk(hub):
        if isinstance(node, ast.Compare) and any(_const(c) == "session.create" for c in node.comparators):
            got.add("session.create")
    return got


def emitted_by_brain() -> dict[str, list[tuple[str, set[str] | None]]]:
    """event -> [(where, keyword names or None when **kwargs hide them)]."""
    out: dict[str, list] = {}
    for path in sorted(PKG.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            if node.func.attr == "emit" and node.args:
                kind = _const(node.args[0])
            elif node.func.attr == "request" and len(node.args) >= 2:
                kind = _const(node.args[1])
            else:
                continue
            if kind is None:
                continue
            names = None if any(k.arg is None for k in node.keywords) else {k.arg for k in node.keywords}
            out.setdefault(kind, []).append((f"{path.relative_to(PKG)}:{node.lineno}", names))
    return out


def test_brain_receives_exactly_the_client_events():
    assert received_by_brain() == set(events(C2B))


def test_brain_emits_exactly_the_brain_events_with_known_fields():
    emitted = emitted_by_brain()
    assert set(emitted) == set(events(B2C))
    for kind, sites in emitted.items():
        schema = DEFS[events(B2C)[kind]]
        props, required = set(schema["properties"]), set(schema.get("required", []))
        for where, names in sites:
            if names is None:
                continue
            assert names <= props, f"{where}: {kind} sends {sorted(names - props)} not in the spec"
            assert required <= names, f"{where}: {kind} misses required {sorted(required - names)}"


# ------------------------------------------------------------------ Python brain (live, fake provider)
class FakeWS:
    """Collects what the brain sends; no network."""

    def __init__(self):
        self.text: list[dict] = []
        self.queue: asyncio.Queue = asyncio.Queue()

    async def send(self, msg):
        if isinstance(msg, str):
            event = json.loads(msg)
            self.text.append(event)
            await self.queue.put(event)


def jpeg(w=128, h=96, color="white") -> bytes:
    buf = BytesIO()
    Image.new("RGB", (w, h), color).save(buf, "JPEG")
    return buf.getvalue()


async def client_says(s: Session, kind: str, sent: list, **data):
    env = {"type": kind, "id": f"evt_c{len(sent)}", "session": s.id, "ts": 0.1, "data": data}
    assert not errors(env), (kind, errors(env))
    sent.append(env)
    await s.receive(json.dumps(env))


async def drive(s: Session, ws: FakeWS, sent: list, done) -> None:
    """Answer the brain like a fake client until `done(event)`."""
    async with asyncio.timeout(15):
        while True:
            ev = await ws.queue.get()
            d = ev["data"]
            if ev["type"] == "computer.commands":
                results = [
                    dict(cmd_id=c["cmd_id"], ok=True, at=1.0, observed={"via": "hid-events", "planned": []})
                    for c in d["cmds"]
                ]
                await client_says(s, "computer.command.results", sent, results=results)
            elif ev["type"] == "confirm.request":
                await client_says(s, "confirm.reply", sent, confirm_id=d["confirm_id"], approved=False)
            elif ev["type"] == "ax.query":
                await client_says(s, "ax.result", sent, query_id=d["query_id"], app=None, elements=[])
            if done(ev):
                return


# A deleting combo the session's own gate confirms: under R-CMD-09 both OSes
# normalize `delete` -> Backspace (`delete`) and `del` -> Forward Delete
# (`forwarddelete`). Check `shift+del` first so Windows/Linux sessions select
# Windows permanent delete (`WINDOWS_CONFIRM_COMBOS`), while macOS sessions
# skip it and select `cmd+delete` (Move to Trash, `CONFIRM_COMBOS`).
DELETING_COMBOS = ("press shift+del", "press cmd+delete")


def confirmed_combo(session) -> str:
    from freefall.commands import parse_line
    from freefall.server.dispatch import WireGate

    gate = WireGate(session, None)
    for line in DELETING_COMBOS:
        verdict = gate.rule_check(parse_line(line))
        if verdict is not None and verdict.action == "confirm":
            return line
    raise AssertionError(f"the gate confirms none of {DELETING_COMBOS} on {gate.platform}")


@pytest.mark.parametrize("brain_os", ["darwin", "win32"])
def test_every_frame_of_a_fake_session_validates(brain_os, monkeypatch):
    # Both key-name rules run on every host: the Windows one as a brain on
    # Windows sees it (key names and the gate follow the brain's OS when the
    # client names no platform).
    from types import SimpleNamespace

    from freefall import platforms
    from freefall.act import keys
    from freefall.modes import ExecutionMode

    for module in (keys, platforms):
        monkeypatch.setattr(module, "sys", SimpleNamespace(platform=brain_os))
    used = []

    async def run():
        ws = FakeWS()
        s = Session(Config(provider="fake:demo", decider="fake", stt="fake:search"), ws)
        sent: list = []
        create = dict(DEFS["SessionCreate"]["examples"][0])
        create["capabilities"] = [c for c in create.get("capabilities", []) if c != "ax.elements"]
        assert not errors(envelope("session.create", create))
        await s.create(create)
        s.media(HEADER.pack(1, 0.5, 17) + jpeg())
        await client_says(
            s, "media.frame.meta", sent, seq=17, width=128, height=96, display=1, scale=2.0, changed_rect=[]
        )
        await client_says(s, "client.state", sent, held=[], frontmost_app=None, pointer={"x": 10, "y": 10})
        await client_says(s, "input.text.append", sent, text="find the search button")
        await drive(s, ws, sent, lambda ev: ev["type"] == "task.updated" and ev["data"]["state"] in ("done", "stopped"))
        # A gated action in background mode: confirm.request, then denial.
        # (Deleting asks; holding keys no longer does.)
        s.mode, s.modes = (
            ExecutionMode.BACKGROUND,
            {ExecutionMode.DRIVE, ExecutionMode.BACKGROUND},
        )
        used.append(confirmed_combo(s))
        work = asyncio.create_task(s.call("act", lines=[used[-1]]))
        await drive(s, ws, sent, lambda ev: ev["type"] == "confirm.request")
        await asyncio.wait_for(work, 15)
        await client_says(s, "computer.input.nack", sent, scope="escape", cmd_ids=[], released=[])
        await s.close()
        return ws.text

    frames = asyncio.run(run())
    assert "guide_points" not in next(f["data"] for f in frames if f["type"] == "session.created")
    kinds = {f["type"] for f in frames}
    assert {
        "session.created",
        "computer.label.updated",
        "computer.commands",
        "task.updated",
        "say",
        "computer.safety.started",
        "computer.safety.finished",
        "clock.report",
        "confirm.request",
    } <= kinds
    bad = [(f["type"], errors(f)) for f in frames if errors(f)]
    assert not bad, bad
    assert used == [{"darwin": "press cmd+delete", "win32": "press shift+del"}[brain_os]], used


# ------------------------------------------------------------------ Swift client (static)
def swift_source() -> str:
    for rel in ("app/Sources/FreefallCore/Protocol.swift", "clients/macos/Sources/FreefallCore/Protocol.swift"):
        if (ROOT / rel).is_file():
            return (ROOT / rel).read_text(encoding="utf-8")
    pytest.skip("Swift client not in this checkout")


def swift_event_names(src: str) -> dict[str, set[str]]:
    body = src[src.index("public enum EventType") :]
    body = body[: body.index("\n}")]
    out = {C2B: set(), B2C: set()}
    direction = None
    for line in body.splitlines():
        if "// client -> brain" in line:
            direction = C2B
        elif "// brain -> client" in line:
            direction = B2C
        m = re.search(r'static let \w+ = "([^"]+)"', line)
        if m:
            out[direction].add(m.group(1))
    return out


def _blocks(src: str):
    """Yield (struct name, body text with nested blocks reduced to {})."""
    src = re.sub(r"(?m)\s//.*$", "", src)
    for m in re.finditer(r"public struct (\w+)[^{\n]*\{", src):
        i, depth, top = m.end(), 1, []
        while depth:
            ch = src[i]
            if ch == "{":
                depth += 1
                if depth == 2:
                    top.append("{}")
            elif ch == "}":
                depth -= 1
            elif depth == 1:
                top.append(ch)
            i += 1
        yield m.group(1), "".join(top)


def swift_structs(src: str) -> dict[str, dict[str, tuple[str, bool]]]:
    """struct -> field -> (Swift type without '?', optional). Computed properties skipped."""
    out = {}
    for name, body in _blocks(src):
        fields = {}
        for m in re.finditer(r"\bvar\s+(\w+)\s*:\s*([^\n;={]+?)\s*(\{\}|;|\n|$)", body):
            if m.group(3) == "{}":
                continue  # computed
            typ = m.group(2).strip()
            fields[m.group(1)] = (typ.rstrip("?"), typ.endswith("?"))
        out[name] = fields
    return out


SWIFT_JSON = {
    "String": "string",
    "Bool": "boolean",
    "Double": "number",
    "Int": "integer",
    "UInt32": "integer",
    "Int64": "integer",
    "NackScope": "string",
    "JSONValue": None,
}


def spec_types(prop: dict) -> set[str] | None:
    while "$ref" in prop:
        ref = prop["$ref"]
        assert ref.startswith("#/"), ref
        node: dict = SPEC
        for part in ref[2:].split("/"):
            node = node[part]
        prop = node
    if "enum" in prop:
        return {"string" if isinstance(v, str) else "null" for v in prop["enum"]}
    t = prop.get("type")
    if t is None:
        return None
    return {t} if isinstance(t, str) else set(t)


def compatible(swift: str, types: set[str] | None) -> bool:
    if types is None:
        return True
    if swift.startswith("["):
        return "array" in types
    js = SWIFT_JSON.get(swift, "object")
    if js is None:
        return True
    if js == "number":
        return bool({"number", "integer"} & types)
    return js in types


def test_swift_declares_the_same_events():
    names = swift_event_names(swift_source())
    assert names[C2B] == set(events(C2B))
    assert names[B2C] == set(events(B2C))


def test_swift_codable_fields_agree_with_the_spec():
    structs = swift_structs(swift_source())
    mapped = {d["x-swift"]: (n, d) for n, d in DEFS.items() if "x-swift" in d}
    assert len(mapped) >= 25
    for swift_name, (def_name, schema) in mapped.items():
        assert swift_name in structs, f"{swift_name} ({def_name}) missing from Protocol.swift"
        fields = structs[swift_name]
        props, required = schema["properties"], set(schema.get("required", []))
        for field, (typ, optional) in fields.items():
            assert field in props, f"{swift_name}.{field} is not in spec {def_name}"
            types = spec_types(props[field])
            assert compatible(typ, types), f"{swift_name}.{field}: Swift {typ} vs spec {types}"
            if schema["x-direction"] == B2C and not optional:
                # Swift fails to decode when a non-optional field is missing or null.
                assert field in required, f"{swift_name}.{field} is non-optional but optional in the spec"
                assert "null" not in (types or set()), f"{swift_name}.{field} is non-optional but the spec allows null"
        if schema["x-direction"] == C2B:
            always = {f for f, (_, opt) in fields.items() if not opt}
            assert required <= always, f"{swift_name} may omit required {sorted(required - always)}"


def test_recording_transcript_is_separate_from_voice_approval():
    recording = dict(role="user", text="允许本次", final=True, acting=False, recording_seq=42)
    assert not errors(envelope("live.transcript", recording))
    for extra in (dict(acting=True), dict(final=False), dict(confirm_id="c", audio_seq=42)):
        assert errors(envelope("live.transcript", recording | extra))
    for extra in (dict(discard=True), dict(pointer=dict(x=0, y=0))):
        assert errors(envelope("input.audio.end", dict(transcribe_only="raixis") | extra))


def test_live_transcript_after_reply_and_acting_flags_validate_against_spec():
    for payload in (
        {"role": "user", "text": "打开黄金矿工", "final": True, "after_reply": True},
        {"role": "user", "text": "帮我点确定", "final": True, "acting": True},
    ):
        env = {
            "type": "live.transcript",
            "id": "e1",
            "session": "s1",
            "ts": 1.0,
            "data": payload,
        }
        assert not errors(env), errors(env)

    # `after_reply` and `acting` are restricted to final user transcripts.
    for invalid in (
        {"role": "agent", "text": "已回复", "final": True, "after_reply": True},
        {"role": "agent", "text": "正在执行", "final": True, "acting": True},
        {"role": "user", "text": "打开黄金矿工", "final": False, "after_reply": True},
        {"role": "user", "text": "打开黄金矿工", "after_reply": True},
        {"role": "user", "text": "帮我点确定", "final": False, "acting": True},
        {"role": "user", "text": "帮我点确定", "acting": True},
    ):
        env = {
            "type": "live.transcript",
            "id": "e1",
            "session": "s1",
            "ts": 1.0,
            "data": invalid,
        }
        assert errors(env), f"expected schema error for {invalid!r}"


def test_frame_inspect_region_request_and_crop_region_meta_validate():
    assert "frame.inspect.region" in SPEC["x-capabilities"]

    req_valid = envelope("frame.request", {"max_edge": 1280, "region": [120, 380, 560, 340]})
    assert not errors(req_valid), errors(req_valid)
    for bad_region in (
        [-1, 0, 100, 100],
        [0, 0, 1001, 100],
        [0, 0, 0, 0],
        [100, 100, 0, 200],
        [1000, 0, 100, 100],
        [0, 0, 100],
        [0, 0, 100, 100, 1],
        [0.5, 0, 100, 100],
    ):
        assert errors(envelope("frame.request", {"max_edge": 1280, "region": bad_region})), bad_region

    meta_valid = envelope(
        "media.frame.meta",
        {"seq": 19, "width": 992, "height": 640, "display": 1, "scale": 2, "crop_region": [121.0, 383.5, 589.5, 325.9]},
    )
    assert not errors(meta_valid), errors(meta_valid)
    for bad_crop in (
        [-0.1, 0, 100, 100],
        [0, 0, 1000.5, 100],
        [0, 0, 0, 0],
        [1000, 0, 100, 100],
        [100, 100, 0, 50],
        [0, 0, 100],
        [0, 0, 100, 100, 1],
    ):
        assert errors(envelope("media.frame.meta", {"seq": 19, "crop_region": bad_crop})), bad_crop


def test_inspect_id_is_a_positive_uint32_for_region_frames_only():
    assert "frame.inspect.id" in SPEC["x-capabilities"]
    for kind, required, region in (
        ("frame.request", {"max_edge": 1280}, "region"),
        ("media.frame.meta", {"seq": 7}, "crop_region"),
    ):
        assert errors(envelope(kind, {**required, "inspect_id": 42}))
        fields = {**required, region: [100, 200, 300, 400]}
        for valid in (1, 2**32 - 1):
            assert not errors(envelope(kind, {**fields, "inspect_id": valid}))
        for invalid in (0, -1, 2**32, True, "1", None, 1.5):
            assert errors(envelope(kind, {**fields, "inspect_id": invalid}))


def test_command_result_schema_requires_canonical_via_and_forbids_zero_delivery_contradiction():
    # Valid canonical receipts (including Windows workspace open-app and zero-delivery refusals)
    for valid in (
        {
            "cmd_id": "c1",
            "ok": True,
            "at": 1.0,
            "observed": {"via": "workspace", "open": "app", "opened_app": "Notepad"},
        },
        {"cmd_id": "c2", "ok": False, "at": 1.0, "error": "stale_target", "observed": {"via": "none", "posted": "0"}},
        {"cmd_id": "c3", "ok": False, "at": 1.0, "error": "screen_unavailable", "observed": {"via": "none"}},
        {
            "cmd_id": "c4",
            "ok": False,
            "at": 1.0,
            "error": "effect_unknown",
            "observed": {"via": "hid-events", "posted": "unknown"},
        },
    ):
        assert not errors(envelope("computer.command.results", {"results": [valid]})), valid

    # Invalid receipts: missing observed, empty observed, unknown/legacy channel, via=none with non-zero posted.
    for invalid in (
        {"cmd_id": "b1", "ok": False, "at": 1.0, "error": "stale_target"},
        {"cmd_id": "b2", "ok": True, "at": 1.0, "observed": {}},
        {
            "cmd_id": "b3",
            "ok": True,
            "at": 1.0,
            "observed": {"via": "windows-app", "open": "app", "opened_app": "Notepad"},
        },
        {"cmd_id": "b4", "ok": True, "at": 1.0, "observed": {"via": "unknown-channel"}},
        {"cmd_id": "b5", "ok": False, "at": 1.0, "error": "stale_target", "observed": {"via": "none", "posted": "1"}},
        {
            "cmd_id": "b6",
            "ok": False,
            "at": 1.0,
            "error": "effect_unknown",
            "observed": {"via": "none", "posted": "unknown"},
        },
    ):
        assert errors(envelope("computer.command.results", {"results": [invalid]})), invalid


def test_structured_error_and_live_state_fields_validate_against_spec():
    for payload in (
        {"code": "task", "message": "failed", "terminal": True, "task_id": 7, "category": "network"},
        {"code": "step_failed", "message": "retrying", "terminal": False, "task_id": "7", "category": "task"},
        {"code": "insufficient_credits", "message": "out of credits", "terminal": True, "category": "credits"},
    ):
        assert not errors(envelope("error", payload)), payload

    for bad in (
        {"code": "task", "message": "x", "terminal": "yes"},
        {"code": "task", "message": "x", "category": "made_up"},
        {"code": "task", "message": "x", "task_id": {"nested": 1}},
    ):
        assert errors(envelope("error", bad)), bad

    assert not errors(
        envelope(
            "live.state",
            {
                "on": False,
                "provider": "raixis-realtime:qwen3.8-omni-flash-realtime",
                "error": "锐识积分不足，请充值后恢复监听。",
                "error_code": "insufficient_credits",
                "error_category": "credits",
            },
        )
    )
    assert errors(
        envelope("live.state", {"on": False, "error": "x", "error_category": "unknown_category"}),
    )


def test_app_quit_capability_schema_and_owner_gate():
    from types import SimpleNamespace

    from freefall.server.app_quit import APP_QUIT_REASON_USER, CAP_APP_QUIT, can_quit_self, emit_app_quit

    assert CAP_APP_QUIT == "app.quit"
    assert CAP_APP_QUIT in SPEC["x-capabilities"]
    assert "app.quit" in events(B2C)

    for valid in ({}, {"reason": APP_QUIT_REASON_USER}):
        assert not errors(envelope("app.quit", valid)), valid
    for invalid in (
        {"reason": "other"},
        {"reason": ""},
        {"reason": None},
        {"reason": "user_request", "extra": 1},
    ):
        assert errors(envelope("app.quit", invalid)), invalid
    # Client-to-brain envelope without brain metadata is rejected.
    assert errors({"type": "app.quit", "data": {"reason": "user_request"}})

    emitted: list[tuple[str, dict]] = []

    async def fake_emit(kind: str, **data):
        emitted.append((kind, data))

    owner_ok = SimpleNamespace(
        _closed=False,
        owner=True,
        owner_proof="a" * 64,
        capabilities={CAP_APP_QUIT},
        emit=fake_emit,
    )
    assert can_quit_self(owner_ok) is True
    assert asyncio.run(emit_app_quit(owner_ok)) is True
    assert emitted == [("app.quit", {"reason": "user_request"})]

    emitted.clear()
    # Non-owner, missing/blank owner_proof, missing/malformed capabilities, closed, local/ws=None,
    # stopping, or invalid/unhashable reason all fail closed.
    assert can_quit_self(None) is False
    assert asyncio.run(emit_app_quit(None)) is False
    for blocked in (
        SimpleNamespace(_closed=False, owner=False, owner_proof="a" * 64, capabilities={CAP_APP_QUIT}, emit=fake_emit),
        SimpleNamespace(_closed=False, owner=1, owner_proof="a" * 64, capabilities={CAP_APP_QUIT}, emit=fake_emit),
        SimpleNamespace(_closed=False, owner=True, owner_proof=None, capabilities={CAP_APP_QUIT}, emit=fake_emit),
        SimpleNamespace(_closed=False, owner=True, owner_proof="   ", capabilities={CAP_APP_QUIT}, emit=fake_emit),
        SimpleNamespace(_closed=False, owner=True, owner_proof=12345, capabilities={CAP_APP_QUIT}, emit=fake_emit),
        SimpleNamespace(_closed=False, owner=True, owner_proof="a" * 64, capabilities=set(), emit=fake_emit),
        SimpleNamespace(_closed=False, owner=True, owner_proof="a" * 64, capabilities="app.quit", emit=fake_emit),
        SimpleNamespace(_closed=False, owner=True, owner_proof="a" * 64, capabilities=123, emit=fake_emit),
        SimpleNamespace(_closed=True, owner=True, owner_proof="a" * 64, capabilities={CAP_APP_QUIT}, emit=fake_emit),
        SimpleNamespace(
            _closed=False, local=True, owner=True, owner_proof="a" * 64, capabilities={CAP_APP_QUIT}, emit=fake_emit
        ),
        SimpleNamespace(
            _closed=False, ws=None, owner=True, owner_proof="a" * 64, capabilities={CAP_APP_QUIT}, emit=fake_emit
        ),
    ):
        assert can_quit_self(blocked) is False
        assert asyncio.run(emit_app_quit(blocked)) is False
    stopping_owner = SimpleNamespace(
        _closed=False, stopping=True, owner=True, owner_proof="a" * 64, capabilities={CAP_APP_QUIT}, emit=fake_emit
    )
    assert asyncio.run(emit_app_quit(stopping_owner)) is False
    for bad_reason in ("invalid_reason", None, 123, ["user_request"], {"reason": "user_request"}):
        assert asyncio.run(emit_app_quit(owner_ok, reason=bad_reason)) is False  # type: ignore[arg-type]
    assert emitted == []

    # Verify against a real Session wired to FakeWS and validate emitted envelope against SPEC.
    async def run_real_session():
        ws = FakeWS()
        real_s = Session(Config(provider="fake:demo", decider="fake", stt="none"), ws)
        real_s.owner = True
        real_s.owner_proof = "b" * 64
        real_s.capabilities = {CAP_APP_QUIT}
        assert can_quit_self(real_s) is True
        assert await emit_app_quit(real_s) is True
        await real_s.close()
        return ws.text

    frames = asyncio.run(run_real_session())
    assert len(frames) == 1
    assert frames[0]["type"] == "app.quit"
    assert frames[0]["data"] == {"reason": "user_request"}
    assert not errors(frames[0]), errors(frames[0])
