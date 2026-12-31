"""Cross-platform 9-step AX tree pruning and session-scoped incremental diff engine.

Parity contract: Python (`ax_diff.py`), Swift (`AXDiff.swift`), and Rust (`ax_diff.rs`)
share identical pruning rules, stable ID assignment, and incremental diff formatting,
verified against `tests/fixtures/ax_diff_parity.json`.

Security & ADR compliance:
- Unconditionally strips `AXSecureTextField` (and subrole/password/secure variants) plus all descendants.
- Emits only `0..1000` normalized coordinates (ADR 0002), never raw pixel dimensions.
- Never leaks raw link URLs (links collapse to `[label](link)` and URL-like labels are stripped).
"""

from __future__ import annotations

import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .. import redact
from .context import _contains_sensitive_intent, contains_sensitive_secret, sanitize_memory_text

DEFAULT_MAX_NODES = 60
DEFAULT_MOVE_THRESHOLD_NORM = 12
MAX_FIELD_CHARS = 60

_CONTAINER_ROLES = frozenset(
    {
        "AXWindow",
        "AXApplication",
        "AXGroup",
        "AXScrollArea",
        "AXSplitGroup",
        "AXLayoutArea",
        "AXGenericElement",
        "AXWebArea",
        "AXList",
        "AXOutline",
        "AXTable",
        "AXToolbar",
        "AXTabGroup",
        "Pane",
        "Group",
        "Window",
        "Document",
    }
)

_LAYER_ROLES: dict[str, str] = {
    "AXMenu": "menu",
    "AXPopover": "popover",
    "AXSheet": "sheet",
    "AXDialog": "dialog",
}

_LAYER_SUBROLES: dict[str, str] = {
    "AXDialog": "dialog",
    "AXSystemDialog": "dialog",
    "AXApplicationDialog": "dialog",
    "AXApplicationAlertDialog": "dialog",
}

_ROLE_MAP: dict[str, str] = {
    "AXButton": "button",
    "Button": "button",
    "AXCheckBox": "checkbox",
    "CheckBox": "checkbox",
    "AXRadioButton": "radio",
    "RadioButton": "radio",
    "AXMenuItem": "menuitem",
    "MenuItem": "menuitem",
    "AXMenuButton": "menubutton",
    "AXPopUpButton": "popup",
    "ComboBox": "combobox",
    "AXComboBox": "combobox",
    "AXLink": "link",
    "Hyperlink": "link",
    "AXTab": "tab",
    "TabItem": "tab",
    "AXTextField": "textfield",
    "Edit": "textfield",
    "field": "textfield",
    "AXTextArea": "textarea",
    "AXSearchField": "search",
    "AXSlider": "slider",
    "Slider": "slider",
    "AXSwitch": "switch",
    "AXDisclosureTriangle": "disclosure",
    "AXCell": "cell",
    "AXRow": "row",
    "AXStaticText": "text",
    "Text": "text",
}

_INTERACTIVE_ROLES = frozenset(
    {
        "button",
        "checkbox",
        "radio",
        "menuitem",
        "menubutton",
        "popup",
        "combobox",
        "link",
        "tab",
        "textfield",
        "textarea",
        "search",
        "slider",
        "switch",
        "disclosure",
        "cell",
        "row",
    }
)

_LABEL_TARGET_ROLES = frozenset(
    {
        "textfield",
        "textarea",
        "search",
        "combobox",
        "checkbox",
        "radio",
        "switch",
        "slider",
        "popup",
    }
)

_STATIC_TEXT_ROLES = frozenset({"AXStaticText", "Text"})


def _clean_text(raw: Any, *, limit: int = MAX_FIELD_CHARS) -> str:
    if not isinstance(raw, str):
        return ""
    chars: list[str] = []
    for ch in raw:
        if ch.isprintable():
            chars.append(ch)
        elif unicodedata.category(ch) != "Cf":
            chars.append(" ")
    return " ".join("".join(chars).split())[:limit]


def _quote(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _strip_link_url(name: str) -> str:
    """Never emit raw URLs or mailto URIs as link labels."""
    if not name:
        return ""
    low = name.lower()
    if "://" in low or low.startswith("mailto:"):
        return ""
    return name


def _is_secure(node: Mapping[str, Any]) -> bool:
    role = str(node.get("role") or "")
    subrole = str(node.get("subrole") or "")
    if role == "AXSecureTextField" or subrole == "AXSecureTextField":
        return True
    return node.get("secure") is True or node.get("is_secure") is True or node.get("password") is True


def _layer_of(node: Mapping[str, Any]) -> str:
    explicit = node.get("layer")
    if isinstance(explicit, str) and explicit in ("menu", "popover", "sheet", "dialog"):
        return explicit
    role = str(node.get("role") or "")
    if role in _LAYER_ROLES:
        return _LAYER_ROLES[role]
    subrole = str(node.get("subrole") or "")
    return _LAYER_SUBROLES.get(subrole, "")


def _canonical_role(raw_role: str) -> str:
    return _ROLE_MAP.get(raw_role, raw_role.removeprefix("AX").lower() or "control")


def _rect_center_norm(rect: Any, frame_w: int, frame_h: int) -> tuple[int, int] | None:
    if not isinstance(rect, (list, tuple)) or len(rect) != 4:
        return None
    vals: list[float] = []
    for v in rect:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        vals.append(float(v))
    x, y, w, h = vals
    if w <= 0 or h <= 0 or frame_w <= 0 or frame_h <= 0:
        return None
    cx = x + w / 2.0
    cy = y + h / 2.0
    if not (0.0 <= cx <= frame_w and 0.0 <= cy <= frame_h):
        return None
    nx = max(0, min(1000, int(round(cx * 1000.0 / frame_w))))
    ny = max(0, min(1000, int(round(cy * 1000.0 / frame_h))))
    return nx, ny


def _own_name(node: Mapping[str, Any]) -> str:
    for key in ("title", "label", "placeholder", "help"):
        cleaned = _clean_text(node.get(key))
        if cleaned:
            return cleaned
    return ""


@dataclass(frozen=True)
class PrunedNode:
    """Canonical privacy-safe, 0..1000-normalized AX node."""

    role: str
    name: str
    value: str
    enabled: bool
    layer: str
    x: int
    y: int

    def fingerprint(self) -> str:
        return f"{self.role}|{self.layer}|{self.name.lower()}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "name": self.name,
            "value": self.value,
            "enabled": self.enabled,
            "layer": self.layer,
            "x": self.x,
            "y": self.y,
        }

    def format_line(self, prefix: str, cid: str) -> str:
        parts = [f"{prefix}{cid}", self.role]
        if self.name:
            parts.append(_quote(self.name))
        if self.value:
            parts.append(f"= {_quote(self.value)}")
        if not self.enabled:
            parts.append("(disabled)")
        if self.layer:
            parts.append(f"(in {self.layer})")
        parts.append(f"@{self.x},{self.y}")
        return " ".join(parts)


def _finalize_node(
    *,
    role: str,
    name: str,
    raw_val: str,
    enabled: bool,
    layer: str,
    nx: int,
    ny: int,
    redact_secrets: bool = False,
    scrub: Callable[[str], str] = redact.redact,
) -> tuple[int, int, int, int, PrunedNode] | None:
    if redact_secrets:
        name = _clean_text(sanitize_memory_text(name, scrub=scrub)) if name else ""
        if raw_val:
            if _contains_sensitive_intent(name) or contains_sensitive_secret(raw_val, scrub=scrub):
                raw_val = ""
            else:
                raw_val = _clean_text(sanitize_memory_text(raw_val, scrub=scrub))

    if role == "link":
        clean_label = _strip_link_url(name)
        name = f"[{clean_label}](link)" if clean_label else ""
        raw_val = ""
    if raw_val and raw_val == name:
        raw_val = ""
    if role not in _INTERACTIVE_ROLES and not name and not raw_val:
        return None
    node = PrunedNode(
        role=role,
        name=name,
        value=raw_val,
        enabled=enabled,
        layer=layer,
        x=nx,
        y=ny,
    )
    return (0 if layer else 1, 0 if enabled else 1, ny // 8, nx, node)


def prune_ax_tree(
    root: Mapping[str, Any],
    *,
    frame_width: int,
    frame_height: int,
    max_nodes: int = DEFAULT_MAX_NODES,
) -> list[PrunedNode]:
    """Run all 9 deterministic pruning transforms on an AX tree snapshot."""
    if frame_width <= 0 or frame_height <= 0 or max_nodes <= 0:
        return []

    collected: list[tuple[int, int, int, int, PrunedNode]] = []

    def walk(node: Mapping[str, Any], inherited_layer: str, pending_label: str) -> str:
        if _is_secure(node):
            return ""
        if node.get("visible") is False:
            return pending_label

        layer = _layer_of(node) or inherited_layer
        raw_role = str(node.get("role") or "")
        role = _canonical_role(raw_role)
        children = node.get("children")
        child_list = children if isinstance(children, list) else []

        # Rule 4: flatten container nodes and propagate layer/label across children.
        if raw_role in _CONTAINER_ROLES or raw_role in _LAYER_ROLES:
            carry = ""
            for child in child_list:
                if isinstance(child, Mapping):
                    carry = walk(child, layer, carry)
            return ""

        # Rule 3 & 5: only visible on-screen static text can bind to an immediately following control.
        if raw_role in _STATIC_TEXT_ROLES:
            if _rect_center_norm(node.get("rect"), frame_width, frame_height) is None:
                return pending_label
            return _own_name(node) or _clean_text(node.get("value"))

        center = _rect_center_norm(node.get("rect"), frame_width, frame_height)
        if center is None:
            return ""

        name = _own_name(node)
        if not name and role in _LABEL_TARGET_ROLES and pending_label:
            name = pending_label

        # Rule 6: absorb only visible, on-screen static-text child labels (never hidden/offscreen/link children).
        if not name and child_list:
            for child in child_list:
                if (
                    isinstance(child, Mapping)
                    and not _is_secure(child)
                    and child.get("visible") is not False
                    and str(child.get("role") or "") in _STATIC_TEXT_ROLES
                    and _rect_center_norm(child.get("rect"), frame_width, frame_height) is not None
                ):
                    t = _own_name(child) or _clean_text(child.get("value"))
                    if t:
                        name = t
                        break

        raw_name = name
        raw_val = _clean_text(node.get("value"))
        enabled = node.get("enabled") is not False
        nx, ny = center
        entry = _finalize_node(
            role=role,
            name=name,
            raw_val=raw_val,
            enabled=enabled,
            layer=layer,
            nx=nx,
            ny=ny,
            redact_secrets=False,
        )
        if entry is None:
            return ""
        collected.append(entry)

        # Recurse into children only when they are not duplicate static text labels of this control.
        carry = ""
        for child in child_list:
            if not isinstance(child, Mapping) or _is_secure(child):
                continue
            c_role = str(child.get("role") or "")
            c_text = _own_name(child) or _clean_text(child.get("value"))
            if c_role in _STATIC_TEXT_ROLES and c_text and c_text == raw_name:
                continue
            carry = walk(child, layer, carry)
        return ""

    walk(root, "", "")
    collected.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    return [item[4] for item in collected[:max_nodes]]


def prune_element_table(
    elements: Mapping[int, Mapping[str, Any]],
    *,
    frame_width: int,
    frame_height: int,
    max_nodes: int = DEFAULT_MAX_NODES,
) -> list[PrunedNode]:
    """Project an existing flat `ElementTable.elements` dict into canonical redacted `PrunedNode`s."""
    if frame_width <= 0 or frame_height <= 0 or max_nodes <= 0:
        return []
    out: list[tuple[int, int, int, int, PrunedNode]] = []
    # Capture one redaction snapshot per synchronous table, only if it contains text.
    scrub = None
    for el in elements.values():
        if _is_secure(el):
            continue
        raw_role = str(el.get("role") or "")
        role = _canonical_role(raw_role)
        rect = [el.get("x"), el.get("y"), el.get("w"), el.get("h")]
        center = _rect_center_norm(rect, frame_width, frame_height)
        if center is None:
            continue
        name = _own_name(el) or _clean_text(el.get("ancestor"))
        raw_val = _clean_text(el.get("value"))
        if scrub is None and (name or raw_val):
            scrub = redact.batch_redactor()
        nx, ny = center
        entry = _finalize_node(
            role=role,
            name=name,
            raw_val=raw_val,
            enabled=el.get("enabled") is not False,
            layer=_layer_of(el),
            nx=nx,
            ny=ny,
            redact_secrets=True,
            scrub=scrub or redact.redact,
        )
        if entry is not None:
            out.append(entry)
    out.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    return [item[4] for item in out[:max_nodes]]


@dataclass(frozen=True)
class AXDiffPlan:
    """Staged prompt block + next tracker state committed only after delivery succeeds."""

    text: str
    next_id: int
    next_state: dict[str, tuple[str, PrunedNode]]


class AXDiffTracker:
    """Assigns stable IDs (`c1`, `c2`, ...) and computes compact incremental diffs."""

    def __init__(self, *, move_threshold_norm: int = DEFAULT_MOVE_THRESHOLD_NORM) -> None:
        self.move_threshold_norm = max(0, int(move_threshold_norm))
        self._next_id = 1
        self._previous: dict[str, tuple[str, PrunedNode]] = {}

    def reset(self) -> None:
        self._next_id = 1
        self._previous.clear()

    def _keyed(self, nodes: Sequence[PrunedNode]) -> list[tuple[str, PrunedNode]]:
        counts: dict[str, int] = {}
        keyed: list[tuple[str, PrunedNode]] = []
        for node in nodes:
            fp = node.fingerprint()
            idx = counts.get(fp, 0)
            counts[fp] = idx + 1
            keyed.append((f"{fp}#{idx}", node))
        return keyed

    def _changed(self, old: PrunedNode, new: PrunedNode) -> bool:
        if old.name != new.name or old.value != new.value or old.enabled != new.enabled or old.layer != new.layer:
            return True
        return abs(old.x - new.x) > self.move_threshold_norm or abs(old.y - new.y) > self.move_threshold_norm

    def _compute_step(
        self,
        nodes: Sequence[PrunedNode],
        *,
        previous: Mapping[str, tuple[str, PrunedNode]],
        start_id: int,
    ) -> tuple[list[str], dict[str, tuple[str, PrunedNode]], int]:
        keyed = self._keyed(nodes)
        next_state: dict[str, tuple[str, PrunedNode]] = {}
        lines: list[str] = []
        next_id = start_id

        for key, node in keyed:
            prior = previous.get(key)
            if prior is None:
                cid = f"c{next_id}"
                next_id += 1
                next_state[key] = (cid, node)
                lines.append(node.format_line("+", cid))
            else:
                cid, prev_node = prior
                if self._changed(prev_node, node):
                    next_state[key] = (cid, node)
                    lines.append(node.format_line("~", cid))
                else:
                    # Keep the last coordinates actually sent so gradual drift accumulates accurately.
                    next_state[key] = (cid, prev_node)

        for key, (cid, _) in previous.items():
            if key not in next_state:
                lines.append(f"-{cid}")

        return lines, next_state, next_id

    def update(self, nodes: Sequence[PrunedNode]) -> list[str]:
        """Compute diff lines (`+cN ...`, `~cN ...`, `-cN`) against the previous snapshot."""
        lines, next_state, next_id = self._compute_step(nodes, previous=self._previous, start_id=self._next_id)
        self._previous = next_state
        self._next_id = next_id
        return lines

    def plan_prompt_block(self, nodes: Sequence[PrunedNode], *, max_lines: int = 60) -> AXDiffPlan:
        """Build a bounded prompt block without mutating tracker state until delivery succeeds.

        If a snapshot or diff would exceed `max_lines`, falls back to a clean bounded
        snapshot of `nodes[:max_lines]` so committed state strictly matches what the model received.
        """
        limit = max(1, int(max_lines))
        is_initial = not self._previous
        if is_initial:
            bounded = list(nodes[:limit])
            lines, next_state, next_id = self._compute_step(bounded, previous={}, start_id=1)
            if not lines:
                return AXDiffPlan(text="", next_id=1, next_state={})
            return AXDiffPlan(
                text="[AX snapshot (0..1000)]\n" + "\n".join(lines),
                next_id=next_id,
                next_state=next_state,
            )

        diff_lines, next_state, next_id = self._compute_step(nodes, previous=self._previous, start_id=self._next_id)
        if not diff_lines:
            return AXDiffPlan(text="[AX: unchanged]", next_id=next_id, next_state=next_state)
        if len(diff_lines) > limit:
            bounded = list(nodes[:limit])
            snap_lines, snap_state, snap_next_id = self._compute_step(bounded, previous={}, start_id=1)
            if not snap_lines:
                return AXDiffPlan(text="", next_id=1, next_state={})
            return AXDiffPlan(
                text="[AX snapshot (0..1000)]\n" + "\n".join(snap_lines),
                next_id=snap_next_id,
                next_state=snap_state,
            )
        return AXDiffPlan(
            text="[AX diff (0..1000)]\n" + "\n".join(diff_lines),
            next_id=next_id,
            next_state=next_state,
        )

    def commit_plan(self, plan: AXDiffPlan) -> None:
        """Advance tracker baseline only after the planned block was delivered cleanly."""
        self._previous = dict(plan.next_state)
        self._next_id = plan.next_id

    def format_prompt_block(self, nodes: Sequence[PrunedNode], *, max_lines: int = 60) -> str:
        """Plan and immediately commit a bounded prompt block."""
        plan = self.plan_prompt_block(nodes, max_lines=max_lines)
        self.commit_plan(plan)
        return plan.text
