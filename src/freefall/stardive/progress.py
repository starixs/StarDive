"""Per-utterance observations, progress-driven stall budget, and anti-loop guards.

Never synthesizes desktop input. Replaces blind fixed-step truncation with:
- Zero-decode 32x32 luma state-ring cycle/oscillation detection (allowing
  hub-and-spoke research when genuine deduplicated artifacts/notes are added).
- Anti-pseudo-progress defenses: monotonic scroll decay, deduplicated
  note/internal-step anti-spam, slow-cycle page revisit tracking, and
  separation of pure observation steps (`inspect`/`load_history`/re-observe).
- Graded response: Watchdog reflection + auto-`inspect` on yellow light, clean
  stall halt / checkpoint suspend on red light.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field

from freefall.stardive.dsl import ActionCommand
from freefall.stardive.vision import (
    TILE_GRID_COLS,
    TILE_GRID_LUMA_BYTES,
    TILE_GRID_RGB_BYTES,
    TILE_GRID_ROWS,
    TileDiffDetector,
)

AVOID_RADIUS_PX = 16
AVOID_RADIUS_SQ = AVOID_RADIUS_PX * AVOID_RADIUS_PX
_CLICK_CYCLE_NORM_RADIUS = 16
_CLICK_CYCLE_NORM_RADIUS_SQ = _CLICK_CYCLE_NORM_RADIUS * _CLICK_CYCLE_NORM_RADIUS
_CLICK_TRAIL_LIMIT = 16
_TOGGLE_CLUSTER_NORM_RADIUS = 45
_TOGGLE_CLUSTER_NORM_RADIUS_SQ = _TOGGLE_CLUSTER_NORM_RADIUS * _TOGGLE_CLUSTER_NORM_RADIUS
_RECENT_CLICK_WINDOW = 4
_TOGGLE_EXHAUSTED_LIMIT = 6
TOGGLE_LOOP_WATCHDOG = (
    "[Watchdog] 检测到反复点击同一组切换按钮且页面未向前推进："
    "先核对当前画面是否已处于该目标状态（如视图/开关已切换完成）；"
    "若已达成，严禁再重复点击该按钮，立即推进下一个子目标！"
)
_ACTION_SIG_TRAIL_LIMIT = 32
_SAME_SCREEN_RATIO_LIMIT = 0.08
_CYCLE_MEAN_LUMA_LIMIT = 2.0
_STATE_RING_LIMIT = 16
_NOTE_HISTORY_LIMIT = 24
_NOTE_DUP_JACCARD = 0.75
_PAGE_VISIT_LIMIT = 64
_VISIT_QUANTIZATION = bytes(b >> 2 for b in range(256))

_CLICK_VERBS = frozenset({"click", "double_click", "right_click"})
_INTERNAL_VERBS = frozenset({"note", "task", "vfs_patch", "think"})
_PURE_OBSERVE_VERBS = frozenset({"inspect", "load_history"})
_INTERACTIVE_CONTROL_KEYS = frozenset(
    {
        "left",
        "right",
        "up",
        "down",
        "arrowleft",
        "arrowright",
        "arrowup",
        "arrowdown",
        "w",
        "a",
        "s",
        "d",
        "space",
        "j",
        "k",
        "l",
        "z",
        "x",
        "c",
    }
)
_NON_INTERACTIVE_KEY_MODIFIERS = frozenset(
    {"cmd", "command", "meta", "super", "win", "ctrl", "control", "alt", "option"}
)

DEFAULT_STALL_LIMIT = 5.0
DEFAULT_WATCHDOG_THRESHOLD = 3.0
DEFAULT_MAX_PRODUCTIVE_SCROLLS = 12
DEFAULT_MAX_CONSECUTIVE_OBS = 2
DEFAULT_MAX_CONSECUTIVE_WAITS = 5
DEFAULT_MAX_ACTIVE_WAITS = 15
DEFAULT_MAX_CONSECUTIVE_REPLANS = 10
DEFAULT_MAX_SAME_ACTION_REPEATS = 6
DEFAULT_MAX_SAME_ACTION_PROGRESS_REPEATS = 24
DEFAULT_MAX_INTERACTIVE_SAME_ACTION_REPEATS = 48
DEFAULT_MAX_ACTION_CYCLES = 5
DEFAULT_MAX_STALLED_ACTION_CYCLES = 3
DEFAULT_MAX_INTERACTIVE_ACTION_CYCLES = 12
DEFAULT_MAX_CONSECUTIVE_VFS_WRITES = 3
DEFAULT_MAX_REVISITS_WITHOUT_ARTIFACT = 3
DEFAULT_LOCALIZED_CLICK_WARN_STEPS = 8
DEFAULT_LOCALIZED_CLICK_STALL_STEPS = 14


def action_command_signature(cmd: ActionCommand) -> str:
    """Build a privacy-safe, argument-preserving signature for one DSL command."""
    verb = cmd.verb
    if (
        verb in _INTERNAL_VERBS
        or verb in _PURE_OBSERVE_VERBS
        or verb in ("wait", "ui", "done", "ask", "confirm_allow", "confirm_deny", "callout", "clear")
        or verb.startswith("draw_")
    ):
        return ""
    if verb in _CLICK_VERBS or verb == "move":
        if "x" in cmd.args and "y" in cmd.args:
            return f"{verb}@{int(cmd.args['x']) // 16},{int(cmd.args['y']) // 16}"
        return ""
    if verb == "drag":
        if all(k in cmd.args for k in ("x1", "y1", "x2", "y2")):
            return (
                f"drag@{int(cmd.args['x1']) // 16},{int(cmd.args['y1']) // 16}"
                f"->{int(cmd.args['x2']) // 16},{int(cmd.args['y2']) // 16}"
            )
        return ""
    if verb == "scroll":
        dx = int(cmd.args.get("dx", 0))
        dy = int(cmd.args.get("dy", 0))
        return f"scroll:{(dx > 0) - (dx < 0)},{(dy > 0) - (dy < 0)}"
    if verb == "key":
        combo = "+".join(p.strip().casefold() for p in str(cmd.args.get("combo", "")).split("+") if p.strip())
        return f"key:{combo}" if combo else ""
    if verb in ("hold_key", "release_key"):
        key_name = str(cmd.args.get("key", "")).strip().casefold()
        return f"{verb}:{key_name}" if key_name else ""
    if verb == "timed_keys":
        segs = cmd.args.get("segments")
        if isinstance(segs, (list, tuple)) and segs:
            return "timed_keys:" + ",".join(f"{s[0]}:{s[1]}:{s[2]}" for s in segs)
        return ""
    if verb == "combo":
        acts = cmd.args.get("actions")
        if isinstance(acts, (list, tuple)) and acts:
            parts = [action_command_signature(a) for a in acts]
            return "combo:" + ";".join(p for p in parts if p)
        return ""
    if verb == "type":
        text = str(cmd.args.get("text", ""))
        if not text:
            return ""
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
        return f"type:{digest}:{len(text)}"
    if verb == "open":
        target = " ".join(str(cmd.args.get("text", "")).split()).casefold()[:80]
        return f"open:{target}" if target else ""
    if verb == "copy":
        if all(k in cmd.args for k in ("x", "y", "w", "h")):
            return (
                f"copy@{int(cmd.args['x']) // 16},{int(cmd.args['y']) // 16},"
                f"{int(cmd.args['w']) // 16},{int(cmd.args['h']) // 16}"
            )
        return ""
    return ""


@dataclass
class ClickZoneState:
    """Tracked click cluster anchored on the first hit within a 16px pixel radius."""

    x_px: int
    y_px: int
    x_norm: int
    y_norm: int
    frame_w: int = 0
    frame_h: int = 0
    hits: int = 1
    failed_hits: int = 0
    last_reason: str = ""
    anchor_jpeg: bytes | None = None
    anchor_luma: bytes | None = None
    anchor_hash: str = ""
    prompted: bool = False
    first_hit_charged: float = 0.0


@dataclass(frozen=True)
class StateFingerprint:
    """Lightweight, privacy-free state snapshot for zero-decode cycle detection."""

    step_id: int
    luma: bytes | None
    page_key: tuple[str, str]
    artifact_rev: int
    rgb: bytes | None = None
    fine_hash: str = ""


@dataclass(frozen=True)
class _RecentClickEntry:
    """Compact click history record for 2-step alternating toggle-button loop detection."""

    x_norm: int
    y_norm: int
    no_visual_change: bool
    stalled: bool
    artifact_rev: int


@dataclass(frozen=True)
class StepOutcomeVerdict:
    """Result of evaluating one step's real forward progress vs stall budget."""

    progressed: bool
    stall_delta: float
    stall_score: float
    stall_reason: str = ""
    watchdog_hint: str = ""
    should_halt: bool = False
    halt_reason: str = ""
    is_cycle: bool = False
    is_observe_only: bool = False
    toggle_loop_detected: bool = False


def _norm_to_px(x_norm: int, y_norm: int, width: int, height: int) -> tuple[int, int]:
    px = max(0, min(max(0, width - 1), round(x_norm * width / 1000.0)))
    py = max(0, min(max(0, height - 1), round(y_norm * height / 1000.0)))
    return px, py


def _within_click_radius(a: tuple[int, int], b: tuple[int, int], size: tuple[int, int] | None) -> bool:
    if size is None:
        return a == b
    ax, ay = _norm_to_px(*a, *size)
    bx, by = _norm_to_px(*b, *size)
    return (ax - bx) ** 2 + (ay - by) ** 2 <= AVOID_RADIUS_SQ


def _receipt_status(receipt: str) -> str:
    return receipt.rsplit("->", 1)[-1]


def _frame_stalled(
    before: bytes | None,
    after: bytes | None,
    *,
    before_luma: bytes | None = None,
    after_luma: bytes | None = None,
    before_rgb: bytes | None = None,
    after_rgb: bytes | None = None,
) -> bool:
    """True when `after` shows no substantial screen progression compared to `before`."""
    if (
        before_rgb is not None
        and after_rgb is not None
        and len(before_rgb) == TILE_GRID_RGB_BYTES
        and len(after_rgb) == TILE_GRID_RGB_BYTES
    ):
        if before_rgb != after_rgb:
            changed_rgb = 0
            for i in range(0, TILE_GRID_RGB_BYTES, 3):
                if (
                    max(
                        abs(before_rgb[i] - after_rgb[i]),
                        abs(before_rgb[i + 1] - after_rgb[i + 1]),
                        abs(before_rgb[i + 2] - after_rgb[i + 2]),
                    )
                    >= 12
                ):
                    changed_rgb += 1
            if (changed_rgb / TILE_GRID_LUMA_BYTES) >= _SAME_SCREEN_RATIO_LIMIT:
                return False
    if (
        before_luma is not None
        and after_luma is not None
        and len(before_luma) == TILE_GRID_LUMA_BYTES
        and len(after_luma) == TILE_GRID_LUMA_BYTES
    ):
        if before_luma == after_luma:
            return True
        return TileDiffDetector()._change_ratio(before_luma, after_luma) < _SAME_SCREEN_RATIO_LIMIT
    if before is None or after is None:
        return True
    if before == after:
        return True
    detector = TileDiffDetector()
    detector.feed(before, 0)
    _, ratio, _ = detector.feed(after, 0)
    return ratio < _SAME_SCREEN_RATIO_LIMIT


def _resolve_luma(jpeg: bytes | None, luma: bytes | None) -> bytes | None:
    if luma is not None and len(luma) == TILE_GRID_LUMA_BYTES:
        return luma
    if jpeg:
        try:
            return TileDiffDetector()._luma_grid(jpeg)
        except Exception:
            return None
    return None


def _rgb_changed(before_rgb: bytes | None, after_rgb: bytes | None) -> bool:
    if (
        before_rgb is None
        or after_rgb is None
        or len(before_rgb) != TILE_GRID_RGB_BYTES
        or len(after_rgb) != TILE_GRID_RGB_BYTES
    ):
        return False
    if before_rgb == after_rgb:
        return False
    changed = 0
    for i in range(0, TILE_GRID_RGB_BYTES, 3):
        dr = abs(before_rgb[i] - after_rgb[i])
        dg = abs(before_rgb[i + 1] - after_rgb[i + 1])
        db = abs(before_rgb[i + 2] - after_rgb[i + 2])
        if max(dr, dg, db) >= 8:
            changed += 1
            if changed >= 5:
                return True
    return False


def _screen_changed(
    before_jpeg: bytes | None,
    after_jpeg: bytes | None,
    *,
    before_luma: bytes | None = None,
    after_luma: bytes | None = None,
    before_rgb: bytes | None = None,
    after_rgb: bytes | None = None,
) -> bool:
    """True when the settled frame meaningfully changed from `before`."""
    if _rgb_changed(before_rgb, after_rgb):
        return True
    la = _resolve_luma(before_jpeg, before_luma)
    lb = _resolve_luma(after_jpeg, after_luma)
    if la is not None and lb is not None:
        if la == lb:
            return False
        # Match the RGB path's five-tile floor for small local edits. A caret
        # or a lone noisy tile is insufficient evidence of forward progress.
        total = changed = 0
        for x, y in zip(la, lb):
            delta = abs(x - y)
            total += delta
            if delta >= 8:
                changed += 1
                if changed >= 5:
                    return True
        return total > _CYCLE_MEAN_LUMA_LIMIT * TILE_GRID_LUMA_BYTES
    if before_jpeg is None or after_jpeg is None:
        return False
    return before_jpeg != after_jpeg


def _fine_frame_hash(jpeg: bytes | None) -> str:
    """Zero-decode fine-grained frame digest for distinguishing small progressive UI edits."""
    if not jpeg:
        return ""
    return hashlib.sha256(jpeg).hexdigest()[:16]


def _is_clock_corner_tile(tile_idx: int) -> bool:
    row = tile_idx // TILE_GRID_COLS
    col = tile_idx % TILE_GRID_COLS
    return (row == 0 or row == TILE_GRID_ROWS - 1) and (col < 4 or col >= TILE_GRID_COLS - 4)


def _local_grid_delta(
    before_luma: bytes | None,
    after_luma: bytes | None,
    before_rgb: bytes | None = None,
    after_rgb: bytes | None = None,
    *,
    threshold: int = 8,
) -> bool:
    """True when at least one non-clock-corner tile changed by >= `threshold` in RGB or luma."""
    if (
        before_rgb is not None
        and after_rgb is not None
        and len(before_rgb) == TILE_GRID_RGB_BYTES
        and len(after_rgb) == TILE_GRID_RGB_BYTES
        and before_rgb != after_rgb
    ):
        for tile_idx in range(TILE_GRID_LUMA_BYTES):
            if _is_clock_corner_tile(tile_idx):
                continue
            o = tile_idx * 3
            if (
                max(
                    abs(before_rgb[o] - after_rgb[o]),
                    abs(before_rgb[o + 1] - after_rgb[o + 1]),
                    abs(before_rgb[o + 2] - after_rgb[o + 2]),
                )
                >= threshold
            ):
                return True
    if (
        before_luma is not None
        and after_luma is not None
        and len(before_luma) == TILE_GRID_LUMA_BYTES
        and len(after_luma) == TILE_GRID_LUMA_BYTES
        and before_luma != after_luma
    ):
        for tile_idx in range(TILE_GRID_LUMA_BYTES):
            if _is_clock_corner_tile(tile_idx):
                continue
            if abs(before_luma[tile_idx] - after_luma[tile_idx]) >= threshold:
                return True
    return False


def _only_clock_corner_changed(
    before_luma: bytes | None,
    after_luma: bytes | None,
    before_rgb: bytes | None = None,
    after_rgb: bytes | None = None,
) -> bool:
    """True when a tile grid differs solely in masked clock/dock corners (all non-corner tiles identical)."""
    if (
        before_rgb is not None
        and after_rgb is not None
        and len(before_rgb) == TILE_GRID_RGB_BYTES
        and len(after_rgb) == TILE_GRID_RGB_BYTES
        and before_rgb != after_rgb
    ):
        if _local_grid_delta(None, None, before_rgb, after_rgb, threshold=1):
            return False
        return True
    if (
        before_luma is not None
        and after_luma is not None
        and len(before_luma) == TILE_GRID_LUMA_BYTES
        and len(after_luma) == TILE_GRID_LUMA_BYTES
        and before_luma != after_luma
    ):
        if _local_grid_delta(before_luma, after_luma, threshold=1):
            return False
        return True
    return False


def _is_interactive_key_combo(combo: str) -> bool:
    parts = [p.strip().casefold() for p in combo.split("+") if p.strip()]
    if not parts:
        return False
    if any(p in _NON_INTERACTIVE_KEY_MODIFIERS for p in parts):
        return False
    return all(p in _INTERACTIVE_CONTROL_KEYS or p == "shift" for p in parts) and any(
        p in _INTERACTIVE_CONTROL_KEYS for p in parts
    )


def _is_interactive_control_step(
    norm_verbs: Sequence[str],
    action_signatures: Sequence[str] = (),
    receipts: Sequence[str] = (),
) -> bool:
    """True for continuous interactive control steps (`timed_keys`, `combo`, or directional/game `key`)."""
    if any(v in ("timed_keys", "combo") for v in norm_verbs):
        return True
    if not any(v in ("key", "hold_key", "release_key") for v in norm_verbs):
        return False
    for sig in action_signatures:
        s = (sig or "").strip().casefold()
        if s.startswith(("timed_keys:", "combo:")):
            return True
        for prefix in ("key:", "hold_key:", "release_key:"):
            if s.startswith(prefix) and _is_interactive_key_combo(s[len(prefix) :]):
                return True
    for receipt in receipts:
        head = (receipt or "").partition("->")[0].strip().casefold()
        if head.startswith(("timed_keys", "combo")):
            return True
        for prefix in ("key ", "hold_key ", "release_key "):
            if head.startswith(prefix) and _is_interactive_key_combo(head[len(prefix) :]):
                return True
    return False


def _valid_frame_size(size: tuple[int, int] | None) -> tuple[int, int] | None:
    if size is None or len(size) != 2:
        return None
    w, h = int(size[0]), int(size[1])
    return (w, h) if w > 0 and h > 0 else None


def _shared_click_surface(
    size_a: tuple[int, int] | None,
    size_b: tuple[int, int] | None,
) -> tuple[int, int] | None | bool:
    """Resolve a shared physical surface for comparing two normalized click points.

    Returns `(w, h)` when physical pixel distance applies, `None` when neither point
    has a valid frame size (fall back to normalized radius), or `False` when aspect
    ratios differ by more than 10%.
    """
    a = _valid_frame_size(size_a)
    b = _valid_frame_size(size_b)
    if a is None:
        return b
    if b is None or a == b:
        return a
    aspect_ratio = (a[0] * b[1]) / (a[1] * b[0])
    if not 1 / 1.1 <= aspect_ratio <= 1.1:
        return False
    return (min(a[0], b[0]), min(a[1], b[1]))


def _click_pts_near(
    a: tuple[int, int],
    b: tuple[int, int],
    size_a: tuple[int, int] | None = None,
    size_b: tuple[int, int] | None = None,
) -> bool:
    dx = a[0] - b[0]
    dy = a[1] - b[1]
    if dx * dx + dy * dy > _CLICK_CYCLE_NORM_RADIUS_SQ:
        return False
    surface = _shared_click_surface(size_a, size_b)
    if surface is False:
        return False
    if isinstance(surface, tuple):
        return _within_click_radius(a, b, surface)
    return True


def _normalize_page_key(page_key: tuple[str, str] | None) -> tuple[str, str]:
    if not page_key:
        return ("", "")
    app = " ".join(str(page_key[0] or "").split()).strip().casefold()[:80]
    ctx = " ".join(str(page_key[1] or "").split()).strip().casefold()[:120]
    return (app, ctx)


def _note_tokens(text: str) -> frozenset[str]:
    """Build normalized word/2-gram tokens for language-agnostic duplicate-note detection."""
    cleaned = re.sub(r"[\s,.;:!?()\[\]{}\"'`~，。；：！？、（）【】《》“”‘’]+", " ", (text or "").casefold()).strip()
    if not cleaned:
        return frozenset()
    tokens: set[str] = set()
    for part in cleaned.split(" "):
        if not part:
            continue
        if len(part) <= 3:
            tokens.add(part)
        else:
            tokens.add(part)
            for i in range(len(part) - 1):
                tokens.add(part[i : i + 2])
    return frozenset(tokens)


def _watchdog_message(reason: str, *, scrolls: int = 0, waits: int = 0, stall_score: float = 0.0) -> str:
    if reason == "oscillation":
        return (
            "[Watchdog] 检测到界面在最近几步之间来回震荡且未产生新进展。"
            "禁止重复刚才的来回操作，请核对界面状态、换一条路径或关键词，或直接说明卡点。"
        )
    if reason == "click_cycle":
        return (
            "[Watchdog] 检测到正在反复点击同一组按键/区域且未推进目标。"
            "请对照高清画面重新核对目标坐标，或改用键盘直接输入/换一条路径，禁止继续重复相同点击序列。"
        )
    if reason == "toggle_loop":
        return TOGGLE_LOOP_WATCHDOG
    if reason == "page_revisit":
        return (
            "[Watchdog] 检测到当前页面在无新产出的情况下已重复访问多次。"
            "请不要继续原地兜圈：换新关键词/新来源，或汇总已有笔记直接交付。"
        )
    if reason == "scroll_no_displacement":
        return (
            "[Watchdog] 连续滚轮滚动但画面未产生位移（可能已触底或当前控件不响应滚轮）。"
            "请停止机械滚动：核对滚动条或改用点击内容区聚焦 + key pagedown / key down / 页内搜索。"
        )
    if reason == "scroll_no_progress":
        return (
            f"[Watchdog] 已同向连续滚动 {scrolls} 次仍未产生点击、打开或新调研产出。"
            "请停止机械滚动：改用搜索/快捷键/目录导航，或核对当前界面后询问用户。"
        )
    if reason == "internal_loop":
        return (
            "[Watchdog] 连续多步仅记录笔记或重复写相似笔记，未推进实际操作。"
            "请立即执行下一步具体的界面操作，或如果资料已齐备直接 done 汇总交付。"
        )
    if reason == "pure_observe_loop":
        return (
            "[Watchdog] 连续多步仅调用 inspect/load_history 观察而未采取动作。"
            "请基于当前已看到的画面直接决策执行下一步，或用 ask/done 回复用户。"
        )
    if reason == "wait_no_change":
        if stall_score <= DEFAULT_WATCHDOG_THRESHOLD or (waits and waits % 3 == 0):
            # next_hint() already emits the 3-wait reinspection prompt + inspect tier.
            return ""
        return (
            "[Watchdog] 多次等待后画面仍无明显变化。"
            "如无加载迹象，请换一条操作路径、检查是否被弹窗阻挡，或向用户说明现状。"
        )
    if reason == "wait_loop":
        return (
            "[Watchdog] 已连续多步仅执行 wait 等待（即便背景视频或动画在变化）。"
            "请不要继续盲等：立即核对目标并执行具体操作，或向用户说明现状。"
        )
    if reason == "replan_loop":
        return (
            "[Watchdog] 连续多步因画面或区域变动重新规划且未推进目标。"
            "请暂停原地重试，改用快捷键、全屏观察或向用户说明当前状态。"
        )
    if reason == "repeat_action_loop":
        return (
            "[Watchdog] 检测到连续多步重复执行完全相同的操作且未产生实质进展（忽略背景动画变化）。"
            "请停止机械重复，核对界面焦点或换一条路径。"
        )
    if reason == "action_cycle_loop":
        return (
            "[Watchdog] 检测到正在反复交替执行同一组操作循环且未产生实质产出。"
            "禁止继续重复该操作序列，请核对当前界面状态、换一条路径，或直接向用户说明卡点。"
        )
    if reason == "localized_click_thrash":
        return (
            "[Watchdog] 已在当前局部面板连续点击多步仍未完成目标。"
            "请暂停盲目点击，先核对主显示区实际内容：若已输入错误或出现乱码请先按 key escape 或点击清空/AC 重来；"
            "复杂计算或操作请拆成单步核验，密集小按键先用 inspect X Y W H 局部放大看清标签中心后再点，或改用键盘快捷键。"
        )
    if reason == "action_failed":
        return "[Watchdog] 连续操作未生效或被拒。请重新核对当前画面、焦点或权限状态，切勿重复同一失败动作。"
    if reason == "same_zone_click":
        return (
            "[Watchdog] 连续多次点击同一区域且画面未见变化。"
            "严禁继续在原位置盲点：请优先检查目标或弹窗上是否标注了键盘快捷键（如 Esc、Enter 或界面提示的按键）直接用 key 执行；"
            "若仍需点击，请改用更小范围的 inspect X Y W H 局部放大精确定位，或换一条操作路径/向用户说明卡点。"
        )
    return (
        "[Watchdog] 连续多步未见实质进展。"
        "请停下来对照原目标核对当前画面，换一条有依据的路径，或整理已完成内容后询问用户。"
    )


@dataclass
class TaskProgress:
    """Track observations, progress-driven stall budget, cycle detection, and anti-loop guards."""

    waits: int = 0
    scrolls: int = 0
    direction: tuple[int, int] | None = None
    last_delta: tuple[int, int] = (0, 0)
    wait_source: bytes | None = None
    wait_source_luma: bytes | None = None
    _pending_inspect: tuple[str, tuple[int, int] | None] | None = None
    click_zones: list[ClickZoneState] = field(default_factory=list)

    # Progress-driven stall budget & anti-pseudo-progress knobs
    stall_limit: float = DEFAULT_STALL_LIMIT
    watchdog_threshold: float = DEFAULT_WATCHDOG_THRESHOLD
    max_productive_scrolls: int = DEFAULT_MAX_PRODUCTIVE_SCROLLS
    max_consecutive_obs: int = DEFAULT_MAX_CONSECUTIVE_OBS
    max_consecutive_waits: int = DEFAULT_MAX_CONSECUTIVE_WAITS
    max_active_waits: int = DEFAULT_MAX_ACTIVE_WAITS
    max_consecutive_replans: int = DEFAULT_MAX_CONSECUTIVE_REPLANS
    max_same_action_repeats: int = DEFAULT_MAX_SAME_ACTION_REPEATS
    max_same_action_progress_repeats: int = DEFAULT_MAX_SAME_ACTION_PROGRESS_REPEATS
    max_action_cycles: int = DEFAULT_MAX_ACTION_CYCLES
    max_stalled_action_cycles: int = DEFAULT_MAX_STALLED_ACTION_CYCLES
    max_revisits_without_artifact: int = DEFAULT_MAX_REVISITS_WITHOUT_ARTIFACT

    # Live counters & state ring
    stall_score: float = 0.0
    stall_reason: str = ""
    watchdog_fires: int = 0
    artifact_rev: int = 0
    action_steps: int = 0
    observe_steps: int = 0
    consecutive_obs: int = 0
    consecutive_waits: int = 0
    consecutive_stalled_waits: int = 0
    consecutive_replans: int = 0
    consecutive_same_action: int = 0
    consecutive_stalled_same_action: int = 0
    consecutive_localized_clicks: int = 0
    _localized_thrash_warned: bool = False
    _last_action_sig: str = ""
    _action_sig_trail: deque[str] = field(default_factory=lambda: deque(maxlen=_ACTION_SIG_TRAIL_LIMIT))
    consecutive_internal: int = 0
    had_external_since_note: bool = True
    _watchdog_fired: bool = False
    _watchdog_reason: str = ""
    _pending_watchdog_hint: str = ""
    _state_ring: deque[StateFingerprint] = field(default_factory=lambda: deque(maxlen=_STATE_RING_LIMIT))
    _last_click_point: tuple[int, int] | None = None
    _small_click_trail: deque[tuple[int, int]] = field(default_factory=lambda: deque(maxlen=_CLICK_TRAIL_LIMIT))
    _small_click_sizes: deque[tuple[int, int] | None] = field(default_factory=lambda: deque(maxlen=_CLICK_TRAIL_LIMIT))
    _recent_clicks: deque[_RecentClickEntry] = field(default_factory=lambda: deque(maxlen=_RECENT_CLICK_WINDOW))
    _toggle_page_key: tuple[str, str] = ("", "")
    _exhausted_toggle_clusters: list[tuple[int, int, int]] = field(default_factory=list)
    toggle_loop_detected: bool = False
    _click_cycle_recovery_trimmed: bool = False
    _page_visits: dict[str, list[int]] = field(default_factory=dict)
    _recent_note_tokens: deque[frozenset[str]] = field(default_factory=lambda: deque(maxlen=_NOTE_HISTORY_LIMIT))
    _last_page_key: tuple[str, str] = ("", "")
    _ring_step_seq: int = 0

    def seed_initial_state(
        self,
        jpeg: bytes | None,
        *,
        frame_luma: bytes | None = None,
        frame_rgb: bytes | None = None,
        page_key: tuple[str, str] | None = None,
    ) -> None:
        """Record the starting screen state so an immediate A -> B -> A return is caught."""
        if self._state_ring:
            return
        luma = _resolve_luma(jpeg, frame_luma)
        pkey = _normalize_page_key(page_key)
        fhash = _fine_frame_hash(jpeg)
        self._last_page_key = pkey
        self._toggle_page_key = pkey
        if luma is None and not pkey[0] and not fhash:
            return
        self._state_ring.append(
            StateFingerprint(
                step_id=0,
                luma=luma,
                page_key=pkey,
                artifact_rev=self.artifact_rev,
                rgb=frame_rgb,
                fine_hash=fhash,
            )
        )
        sig = self._visit_signature(frame_rgb or luma, pkey)
        if sig:
            self._page_visits[sig] = [self.artifact_rev]
        if fhash:
            fine_sig = self._visit_signature(frame_rgb or luma, pkey, fine_hash=fhash, small_local_change=True)
            if fine_sig and fine_sig != sig:
                self._page_visits[fine_sig] = [self.artifact_rev]

    def _visit_signature(
        self,
        grid: bytes | None,
        page_key: tuple[str, str],
        *,
        fine_hash: str = "",
        small_local_change: bool = False,
    ) -> str:
        fingerprint = ""
        if grid:
            # Mask the clock corners but retain the rest of both edge rows:
            # keyboard navigation can make progress entirely within one row.
            stride = 3 if len(grid) == TILE_GRID_RGB_BYTES else 1
            row = TILE_GRID_COLS * stride
            corner = 4 * stride
            body = grid[corner : row - corner] + grid[row:-row] + grid[-row + corner : -corner]
            fingerprint = hashlib.sha256(body.translate(_VISIT_QUANTIZATION)).hexdigest()[:16]
        if small_local_change and fine_hash:
            fingerprint = f"{fingerprint}:{fine_hash}" if fingerprint else fine_hash
        if page_key[0] or page_key[1]:
            return f"{page_key[0]}|{page_key[1]}|{fingerprint}"
        return fingerprint

    def record_artifact_progress(self) -> None:
        """Record verified durable output (e.g. verified field write or completed milestone)."""
        self.artifact_rev += 1
        self._click_cycle_recovery_trimmed = False

    def record_note_output(self, text: str) -> bool:
        """Record a model `note` and return True iff it adds genuinely novel information.

        Prevents self-talk pseudo-progress loops where a model repeatedly writes
        near-identical notes to keep its stall budget reset.
        """
        tokens = _note_tokens(text)
        if not tokens:
            return False
        for prev in self._recent_note_tokens:
            if tokens == prev:
                return False
            inter = len(tokens & prev)
            union = len(tokens | prev)
            if union > 0 and (inter / union) >= _NOTE_DUP_JACCARD:
                return False
            if len(tokens) >= 4 and tokens <= prev:
                return False
        self._recent_note_tokens.append(tokens)
        self.artifact_rev += 1
        self._click_cycle_recovery_trimmed = False
        return True

    def _matches_earlier_cycle(
        self,
        luma: bytes | None,
        rgb: bytes | None,
        page_key: tuple[str, str],
    ) -> bool:
        """True when returning to a state >= 2 steps back with ZERO new artifact output."""
        if len(self._state_ring) < 2:
            return False
        # Exclude the immediate predecessor (caught by unchanged-frame stall check).
        earlier = list(self._state_ring)[:-1]
        for prev in reversed(earlier):
            if prev.artifact_rev != self.artifact_rev:
                # Returning to a hub page after recording new research/output is legitimate!
                continue
            if luma is not None and prev.luma is not None:
                if page_key[0] and prev.page_key[0] and page_key != prev.page_key:
                    continue
                # A difference that counted as progress must also distinguish states here.
                if not _screen_changed(
                    None, None, before_luma=prev.luma, after_luma=luma, before_rgb=prev.rgb, after_rgb=rgb
                ):
                    return True
            elif page_key[0] and page_key[1] and page_key == prev.page_key:
                return True
        return False

    def _matches_earlier_interactive_revert(
        self,
        luma: bytes | None,
        rgb: bytes | None,
        page_key: tuple[str, str],
        *,
        fine_hash: str = "",
        grid_tracks_motion: bool = False,
    ) -> bool:
        """True when an interactive control step reverts to an identical earlier state >= 2 steps back."""
        if len(self._state_ring) < 2:
            return False
        earlier = list(self._state_ring)[:-1]
        for prev in reversed(earlier):
            if prev.artifact_rev != self.artifact_rev:
                continue
            if page_key[0] and prev.page_key[0] and page_key != prev.page_key:
                continue
            if fine_hash and prev.fine_hash and fine_hash == prev.fine_hash:
                return True
            has_grids = (rgb is not None and prev.rgb is not None) or (luma is not None and prev.luma is not None)
            if has_grids and not _local_grid_delta(prev.luma, luma, prev.rgb, rgb):
                if grid_tracks_motion or not (fine_hash and prev.fine_hash):
                    return True
        return False

    def _has_seen_fine_state_this_rev(
        self,
        grid: bytes | None,
        page_key: tuple[str, str],
        *,
        fine_hash: str,
    ) -> bool:
        if not fine_hash:
            return False
        sig = self._visit_signature(grid, page_key, fine_hash=fine_hash, small_local_change=True)
        if not sig:
            return False
        visits = self._page_visits.get(sig)
        return bool(visits and self.artifact_rev in visits)

    def _record_visit_and_check_revisit_loop(
        self,
        grid: bytes | None,
        page_key: tuple[str, str],
        *,
        fine_hash: str = "",
        small_local_change: bool = False,
    ) -> bool:
        sig = self._visit_signature(grid, page_key, fine_hash=fine_hash, small_local_change=small_local_change)
        if not sig:
            return False
        visits = self._page_visits.get(sig)
        if visits is None:
            if len(self._page_visits) >= _PAGE_VISIT_LIMIT:
                self._page_visits.pop(next(iter(self._page_visits)))
            self._page_visits[sig] = [self.artifact_rev]
            return False
        visits.append(self.artifact_rev)
        if len(visits) > 12:
            del visits[:-12]
        same_rev_count = sum(1 for rev in visits if rev == self.artifact_rev)
        return same_rev_count >= self.max_revisits_without_artifact

    def _append_small_clicks(
        self,
        click_points: Sequence[tuple[int, int]],
        frame_size: tuple[int, int] | None = None,
    ) -> None:
        norm_size = _valid_frame_size(frame_size)
        for pt in click_points:
            self._small_click_trail.append((int(pt[0]), int(pt[1])))
            self._small_click_sizes.append(norm_size)

    def _clear_small_click_trail(self) -> None:
        self._small_click_trail.clear()
        self._small_click_sizes.clear()
        self._click_cycle_recovery_trimmed = False

    def observe_toggle_page(self, page_key: tuple[str, str] | None) -> str:
        """Invalidate stale toggle evidence and return the last known app for context pruning."""
        app, title = _normalize_page_key(page_key)
        if not app:
            return self._toggle_page_key[0]
        previous_app, previous_title = self._toggle_page_key
        switched_app = bool(previous_app and previous_app != app)
        if switched_app or (title and previous_title and title != previous_title):
            self._recent_clicks.clear()
            self.toggle_loop_detected = False
            if self._watchdog_reason == "toggle_loop":
                self._watchdog_fired = False
                self._watchdog_reason = ""
                self._pending_watchdog_hint = ""
                if self._pending_inspect == ("watchdog", None):
                    self._pending_inspect = None
        if switched_app:
            self._exhausted_toggle_clusters.clear()
        self._toggle_page_key = (app, title if switched_app else title or previous_title)
        return app

    def _detect_toggle_loop(self, *, allow_single_cluster: bool) -> list[tuple[int, int, int]]:
        """Require two independent rounds with a stalled leg opposite a changing leg."""
        if len(self._recent_clicks) < 4:
            return []
        first, second, third, fourth = self._recent_clicks
        if (
            first.artifact_rev != self.artifact_rev
            or first.stalled == second.stalled
            or first.stalled != third.stalled
            or second.stalled != fourth.stalled
        ):
            return []

        def distance_sq(a: _RecentClickEntry, b: _RecentClickEntry) -> int:
            return (a.x_norm - b.x_norm) ** 2 + (a.y_norm - b.y_norm) ** 2

        def cluster(*clicks: _RecentClickEntry) -> tuple[int, int, int]:
            n = len(clicks)
            return round(sum(c.x_norm for c in clicks) / n), round(sum(c.y_norm for c in clicks) / n), n

        if distance_sq(first, second) <= _TOGGLE_CLUSTER_NORM_RADIUS_SQ:
            # Nearby targets may be one drifting control. Keep the stricter receipt requirement.
            if (
                allow_single_cluster
                and all(distance_sq(first, c) <= _TOGGLE_CLUSTER_NORM_RADIUS_SQ for c in (third, fourth))
                and sum(c.no_visual_change for c in self._recent_clicks) == 2
            ):
                return [cluster(first, second, third, fourth)]
            return []

        # Both returns must match their own anchor, including where the two radii overlap.
        if (
            distance_sq(first, third) <= _TOGGLE_CLUSTER_NORM_RADIUS_SQ
            and distance_sq(second, fourth) <= _TOGGLE_CLUSTER_NORM_RADIUS_SQ
            and distance_sq(first, third) <= distance_sq(second, third)
            and distance_sq(second, fourth) < distance_sq(first, fourth)
        ):
            return [cluster(first, third), cluster(second, fourth)]
        return []

    def _record_exhausted_toggles(self, clusters: Sequence[tuple[int, int, int]]) -> None:
        for cx, cy, hits in clusters:
            merged = False
            for idx, (ex, ey, prev_hits) in enumerate(self._exhausted_toggle_clusters):
                if (cx - ex) ** 2 + (cy - ey) ** 2 <= _TOGGLE_CLUSTER_NORM_RADIUS_SQ:
                    self._exhausted_toggle_clusters[idx] = (cx, cy, max(prev_hits, hits))
                    merged = True
                    break
            if not merged:
                self._exhausted_toggle_clusters.append((cx, cy, hits))
        if len(self._exhausted_toggle_clusters) > _TOGGLE_EXHAUSTED_LIMIT:
            del self._exhausted_toggle_clusters[:-_TOGGLE_EXHAUSTED_LIMIT]

    def avoid_toggles_summary(self) -> str:
        """Compact summary of exhausted toggle-button zones preserved across context pruning."""
        if not self._exhausted_toggle_clusters:
            return ""
        coords = "、".join(f"({x}, {y})" for x, y, _ in self._exhausted_toggle_clusters[:_TOGGLE_EXHAUSTED_LIMIT])
        return f"已反复点击无效的切换区域（严禁再点，先核对目标状态并推进下一步）：{coords}"

    def _trim_small_click_trail(self, keep_last: int) -> None:
        if keep_last <= 0:
            self._clear_small_click_trail()
            return
        if len(self._small_click_trail) > keep_last:
            kept_pts = list(self._small_click_trail)[-keep_last:]
            kept_sizes = list(self._small_click_sizes)[-keep_last:]
            if len(kept_sizes) < len(kept_pts):
                kept_sizes = [None] * (len(kept_pts) - len(kept_sizes)) + kept_sizes
            self._small_click_trail.clear()
            self._small_click_sizes.clear()
            self._small_click_trail.extend(kept_pts)
            self._small_click_sizes.extend(kept_sizes)

    def _record_small_click_and_check_cycle(
        self,
        click_points: Sequence[tuple[int, int]],
        *,
        frame_size: tuple[int, int] | None = None,
        k1_threshold: int = 4,
    ) -> bool:
        """Detect short repeating click coordinate loops (k=1..4) across small local UI updates.

        Full-screen JPEG hashes vary on every live desktop frame due to cursor position,
        clock ticks, or overlay animations; tracking the click trajectory catches both
        single-point repeat hammering (k=1: >=4 consecutive clicks on the same spot when
        strong local evidence is present, or >=3 when strong_visual_evidence is False)
        and multi-button misclick-and-clear loops (k=2..4).
        When frame dimensions are known, physical `AVOID_RADIUS_PX` prevents adjacent dense
        high-DPI controls from being merged as the same button.
        """
        if not click_points:
            return False
        self._append_small_clicks(click_points, frame_size)
        trail = list(self._small_click_trail)
        sizes = list(self._small_click_sizes)
        n = len(trail)
        if len(sizes) != n:
            sizes = [None] * max(0, n - len(sizes)) + sizes[-n:]
        # Period k=1: >=k1_threshold consecutive clicks on the exact same spot without coarse screen progress.
        eff_k1 = max(2, int(k1_threshold))
        if n >= eff_k1 and all(
            _click_pts_near(trail[-1], trail[i], sizes[-1], sizes[i]) for i in range(n - eff_k1, n - 1)
        ):
            return True
        # Period k=2..4: a multi-button sequence repeated twice back-to-back.
        for period in (2, 3, 4):
            if n < period * 2:
                continue
            head_start = n - period * 2
            tail_start = n - period
            if all(
                _click_pts_near(
                    trail[head_start + offset],
                    trail[tail_start + offset],
                    sizes[head_start + offset],
                    sizes[tail_start + offset],
                )
                for offset in range(period)
            ):
                if not all(
                    _click_pts_near(
                        trail[tail_start],
                        trail[tail_start + offset],
                        sizes[tail_start],
                        sizes[tail_start + offset],
                    )
                    for offset in range(1, period)
                ):
                    return True
        return False

    def _action_cycle_repeats(self) -> tuple[int, int]:
        """Return (period, consecutive_cycles) for a repeating suffix of period 2..4 with >=2 distinct actions."""
        trail = list(self._action_sig_trail)
        n = len(trail)
        best_period = 0
        best_repeats = 0
        for period in (2, 3, 4):
            if n < period * 2:
                continue
            unit = trail[n - period : n]
            if len(set(unit)) < 2:
                continue
            repeats = 1
            pos = n - period * 2
            while pos >= 0 and trail[pos : pos + period] == unit:
                repeats += 1
                pos -= period
            if repeats > best_repeats or (repeats == best_repeats and period < best_period):
                best_period = period
                best_repeats = repeats
        return best_period, best_repeats

    def evaluate_step(
        self,
        *,
        verbs: Sequence[str],
        receipts: Sequence[str] = (),
        action_signatures: Sequence[str] = (),
        before_jpeg: bytes | None = None,
        after_jpeg: bytes | None = None,
        before_luma: bytes | None = None,
        after_luma: bytes | None = None,
        before_rgb: bytes | None = None,
        after_rgb: bytes | None = None,
        page_key: tuple[str, str] | None = None,
        novel_note_written: bool = False,
        vfs_write_committed: bool = False,
        verified_write: bool = False,
        verified_pixel_change: bool = False,
        strong_visual_evidence: bool | None = None,
        click_points: Sequence[tuple[int, int]] = (),
        click_frame_size: tuple[int, int] | None = None,
        had_failure: bool = False,
        is_pure_observe: bool = False,
    ) -> StepOutcomeVerdict:
        """Assess one completed step and update progress-driven stall budget."""
        norm_verbs = tuple(v for v in verbs if v)
        effective_verbs = tuple(v for v in norm_verbs if v != "think") or norm_verbs
        weak_visual_only = strong_visual_evidence is False
        pkey = _normalize_page_key(page_key)
        self.observe_toggle_page(page_key)
        self._ring_step_seq += 1

        # Replanning a zero-delivery veto consumes the observation budget,
        # but it is not a model-initiated inspect loop.
        statuses = tuple(_receipt_status(r) for r in receipts)

        def _entry_verb(idx: int, entry: str) -> str:
            if "->" in entry:
                return entry.split("->", 1)[0].strip()
            return norm_verbs[idx] if idx < len(norm_verbs) else ""

        def _is_replan_receipt(idx: int, entry: str, status: str) -> bool:
            if status in (
                "stale_target",
                "stale_context",
                "skipped_roi_mutated",
                "done_needs_hires_verify",
                "focus_in_recipient_field",
                "focus_in_subject_field",
                "no_change_done_retry",
                "pre_click_not_executed",
                "roi_coord_frame_mismatch",
                "own_floating_window",
                "overlay_draw_in_canvas_task",
                "ai_meta_text_in_type",
                "user_utterance_echo_in_type",
                "calc_word_func_in_type",
                "hollow_done_retry",
            ):
                return True
            if status.startswith("skipped_roi_mutated("):
                return True
            if status == "scheduled_inspect":
                # Exempt system-initiated pre_click_roi click intercepts, while
                # keeping model-initiated `inspect->scheduled_inspect` counted.
                return _entry_verb(idx, entry) in _CLICK_VERBS
            return False

        def _is_non_mutating_prefix(idx: int, entry: str, status: str) -> bool:
            if _is_replan_receipt(idx, entry, status):
                return True
            verb = _entry_verb(idx, entry)
            if verb in _PURE_OBSERVE_VERBS:
                return False
            return (
                verb in _INTERNAL_VERBS
                or verb in ("ui", "move", "clear")
                or verb.startswith("draw_")
                or status in ("note_in_session", "note_duplicate", "think_in_session", "ui_ok", "ignored")
            )

        replan = (
            not had_failure
            and bool(statuses)
            and _is_replan_receipt(len(receipts) - 1, receipts[-1], statuses[-1])
            and all(
                _is_non_mutating_prefix(i, entry, status)
                for i, (entry, status) in enumerate(zip(receipts[:-1], statuses[:-1]))
            )
        )
        if replan or is_pure_observe or (norm_verbs and all(v in _PURE_OBSERVE_VERBS for v in norm_verbs)):
            self.observe_steps += 1
            if not self._last_page_key[0] and pkey[0]:
                self._last_page_key = pkey
            if replan:
                self.consecutive_obs = 0
                self.consecutive_replans += 1
            else:
                self.consecutive_replans = 0
                self.consecutive_obs += 1
            stall_delta = 0.0
            if replan and self.max_consecutive_replans > 0 and self.consecutive_replans >= self.max_consecutive_replans:
                stall_delta = max(2.0, self.stall_limit - self.stall_score) if self.stall_limit > 0 else 2.0
                self.stall_score += stall_delta
                self.stall_reason = "replan_loop"
            elif self.consecutive_obs > self.max_consecutive_obs:
                stall_delta = 1.5
                self.stall_score += stall_delta
                self.stall_reason = "pure_observe_loop"
            return self._finalize_verdict(
                progressed=False,
                stall_delta=stall_delta,
                is_cycle=False,
                is_observe_only=True,
            )

        self.action_steps += 1
        self.consecutive_obs = 0

        # Case 1: Pure internal step (`note` / `task` / `vfs_patch` / `think` only, no external desktop action).
        if norm_verbs and all(v in _INTERNAL_VERBS for v in norm_verbs):
            if vfs_write_committed and self.consecutive_internal < DEFAULT_MAX_CONSECUTIVE_VFS_WRITES:
                self.consecutive_replans = 0
                self.consecutive_internal += 1
                self.consecutive_same_action = 0
                self.consecutive_stalled_same_action = 0
                self._last_action_sig = ""
                self._action_sig_trail.clear()
                self._clear_small_click_trail()
                self._recent_clicks.clear()
                self.toggle_loop_detected = False
                self.consecutive_localized_clicks = 0
                self._localized_thrash_warned = False
                self.stall_score = 0.0
                self.stall_reason = ""
                return self._finalize_verdict(progressed=True, stall_delta=0.0, is_cycle=False, is_observe_only=False)
            if novel_note_written and self.consecutive_internal == 0 and self.had_external_since_note:
                self.consecutive_replans = 0
                self.consecutive_internal = 1
                self.had_external_since_note = False
                self.consecutive_same_action = 0
                self.consecutive_stalled_same_action = 0
                self._last_action_sig = ""
                self._action_sig_trail.clear()
                self._clear_small_click_trail()
                self._recent_clicks.clear()
                self.toggle_loop_detected = False
                self.consecutive_localized_clicks = 0
                self._localized_thrash_warned = False
                self.stall_score = 0.0
                self.stall_reason = ""
                return self._finalize_verdict(progressed=True, stall_delta=0.0, is_cycle=False, is_observe_only=False)
            self.consecutive_internal += 1
            stall_delta = 1.5
            self.stall_score += stall_delta
            self.stall_reason = "internal_loop"
            return self._finalize_verdict(
                progressed=False, stall_delta=stall_delta, is_cycle=False, is_observe_only=False
            )

        # Case 2: Failed or empty step.
        if had_failure or not norm_verbs:
            stall_delta = 1.5
            self.stall_score += stall_delta
            self.stall_reason = "action_failed"
            return self._finalize_verdict(
                progressed=False, stall_delta=stall_delta, is_cycle=False, is_observe_only=False
            )

        no_visual_change = "dispatched_no_visual_change" in statuses

        # Case 3: Pure wait step. Interleaved `wait` must NOT clear `consecutive_replans`
        # unless the page genuinely changed, so `replan -> wait -> replan` loops still trip `replan_loop`.
        if all(v in (_INTERNAL_VERBS | {"wait"}) for v in norm_verbs):
            self.consecutive_waits += 1
            self.consecutive_same_action = 0
            self.consecutive_stalled_same_action = 0
            self._last_action_sig = ""
            resolved_after_luma = _resolve_luma(after_jpeg, after_luma)
            changed = _screen_changed(
                before_jpeg,
                after_jpeg,
                before_luma=before_luma,
                after_luma=resolved_after_luma,
                before_rgb=before_rgb,
                after_rgb=after_rgb,
            )
            page_changed = bool(pkey[0] and self._last_page_key[0] and pkey != self._last_page_key)
            if page_changed:
                self.consecutive_replans = 0
                self.consecutive_waits = 0
                self.consecutive_stalled_waits = 0
                self._action_sig_trail.clear()
                self._clear_small_click_trail()
                self.consecutive_localized_clicks = 0
                self._localized_thrash_warned = False
            else:
                self._action_sig_trail.append("wait")

            oscillating_wait = bool(
                changed
                and not no_visual_change
                and not page_changed
                and self._matches_earlier_cycle(
                    resolved_after_luma,
                    after_rgb,
                    pkey,
                )
            )
            if resolved_after_luma is not None or pkey[0]:
                self._state_ring.append(
                    StateFingerprint(
                        step_id=self._ring_step_seq,
                        luma=resolved_after_luma,
                        rgb=after_rgb,
                        page_key=pkey,
                        artifact_rev=self.artifact_rev,
                        fine_hash=_fine_frame_hash(after_jpeg),
                    )
                )

            wait_stalled = (not changed) or no_visual_change or oscillating_wait
            if page_changed:
                self.consecutive_stalled_waits = 0
            elif wait_stalled:
                self.consecutive_stalled_waits += 1
            else:
                self.consecutive_stalled_waits = 0

            _, wait_cycle_repeats = self._action_cycle_repeats()
            wait_cycle_cap = (
                0
                if self.max_action_cycles <= 0
                else (self.max_stalled_action_cycles if wait_stalled else self.max_action_cycles)
            )
            if not page_changed and wait_cycle_cap > 0 and wait_cycle_repeats >= wait_cycle_cap:
                stall_delta = max(2.0, self.stall_limit - self.stall_score) if self.stall_limit > 0 else 2.0
                self.stall_score += stall_delta
                self.stall_reason = "action_cycle_loop"
                return self._finalize_verdict(
                    progressed=False, stall_delta=stall_delta, is_cycle=True, is_observe_only=False
                )

            if (
                not page_changed
                and self.max_consecutive_waits > 0
                and self.consecutive_stalled_waits >= self.max_consecutive_waits
            ):
                # Static or looping-spinner waits halt promptly at max_consecutive_waits.
                stall_delta = max(1.5, self.stall_limit - self.stall_score) if self.stall_limit > 0 else 1.5
                self.stall_score += stall_delta
                self.stall_reason = "wait_loop" if oscillating_wait else "wait_no_change"
                return self._finalize_verdict(
                    progressed=False, stall_delta=stall_delta, is_cycle=oscillating_wait, is_observe_only=False
                )

            active_wait_cap = (
                max(self.max_consecutive_waits, self.max_active_waits) if self.max_consecutive_waits > 0 else 0
            )
            if not page_changed and active_wait_cap > 0 and self.consecutive_waits >= active_wait_cap:
                # Upper ceiling on continuously changing waits (e.g. ambient video) while
                # letting real download/build progress bars finish past 5 waits.
                stall_delta = max(1.5, self.stall_limit - self.stall_score) if self.stall_limit > 0 else 1.5
                self.stall_score += stall_delta
                self.stall_reason = "wait_loop"
                return self._finalize_verdict(
                    progressed=False, stall_delta=stall_delta, is_cycle=False, is_observe_only=False
                )

            if (changed and not no_visual_change and not oscillating_wait) or page_changed:
                if not page_changed and wait_cycle_cap > 0 and wait_cycle_repeats >= max(3, wait_cycle_cap - 1):
                    stall_delta = 2.0
                    self.stall_score += stall_delta
                    self.stall_reason = "action_cycle_loop"
                    return self._finalize_verdict(
                        progressed=False, stall_delta=stall_delta, is_cycle=True, is_observe_only=False
                    )
                self.stall_score = 0.0
                self.stall_reason = ""
                self.consecutive_internal = 0
                self.had_external_since_note = True
                if pkey[0]:
                    self._last_page_key = pkey
                return self._finalize_verdict(progressed=True, stall_delta=0.0, is_cycle=False, is_observe_only=False)

            stall_delta = 1.5 if oscillating_wait else 1.0
            self.stall_score += stall_delta
            self.stall_reason = "wait_loop" if oscillating_wait else "wait_no_change"
            return self._finalize_verdict(
                progressed=False, stall_delta=stall_delta, is_cycle=oscillating_wait, is_observe_only=False
            )

        # Case 4: External acting step (click/type/key/scroll/drag/open/move/overlay).
        self.consecutive_replans = 0
        self.consecutive_waits = 0
        self.consecutive_stalled_waits = 0
        self.consecutive_internal = 0
        self.had_external_since_note = True
        previous_click = self._last_click_point
        self._last_click_point = click_points[-1] if click_points else None
        zone = self._find_zone(self._last_click_point, click_frame_size) if self._last_click_point else None
        resolved_after_luma = _resolve_luma(after_jpeg, after_luma)
        if verified_write:
            self.record_artifact_progress()

        # Track consecutive identical non-scroll actions and multi-step alternating cycles (k=2..4).
        action_sig = self._build_action_signature(
            norm_verbs,
            receipts,
            click_points,
            action_signatures=action_signatures,
            include_scroll=False,
        )
        trail_sig = self._build_action_signature(
            norm_verbs,
            receipts,
            click_points,
            action_signatures=action_signatures,
            include_scroll=True,
        )
        page_changed_early = bool(pkey[0] and self._last_page_key[0] and pkey != self._last_page_key)
        if verified_write or novel_note_written or vfs_write_committed or page_changed_early or not action_sig:
            self.consecutive_same_action = 0
            self.consecutive_stalled_same_action = 0
            self._last_action_sig = ""
        elif action_sig == self._last_action_sig:
            self.consecutive_same_action += 1
        else:
            self._last_action_sig = action_sig
            self.consecutive_same_action = 1
            self.consecutive_stalled_same_action = 0

        if verified_write or novel_note_written or vfs_write_committed or page_changed_early or not trail_sig:
            self._action_sig_trail.clear()
        else:
            self._action_sig_trail.append(trail_sig)

        progressed = False
        stall_delta = 0.0
        is_cycle = False
        small_local_change = False
        toggle_loop_hit = False
        self.toggle_loop_detected = False

        if verified_write:
            self._clear_small_click_trail()
            self._recent_clicks.clear()
            self.consecutive_localized_clicks = 0
            self._localized_thrash_warned = False
            self.stall_score = 0.0
            self.stall_reason = ""
            progressed = True
        else:
            resolved_before_luma = _resolve_luma(before_jpeg, before_luma)
            coarse_changed = _screen_changed(
                before_jpeg,
                after_jpeg,
                before_luma=resolved_before_luma,
                after_luma=resolved_after_luma,
                before_rgb=before_rgb,
                after_rgb=after_rgb,
            )
            # An unrelated repaint can precede dispatch. Only independent evidence can
            # establish progress when the client acknowledged delivery without an effect.
            background_animation = coarse_changed and no_visual_change
            changed = verified_pixel_change or (coarse_changed and not no_visual_change)
            is_pure_click_step = bool(effective_verbs) and all(v in _CLICK_VERBS for v in effective_verbs)
            is_interactive_control = _is_interactive_control_step(effective_verbs, action_signatures, receipts)
            localized_area_change = _frame_stalled(
                before_jpeg,
                after_jpeg,
                before_luma=resolved_before_luma,
                after_luma=resolved_after_luma,
                before_rgb=before_rgb,
                after_rgb=after_rgb,
            )
            fine_hash = _fine_frame_hash(after_jpeg)
            before_fine_hash = _fine_frame_hash(before_jpeg)
            local_grid_changed = _local_grid_delta(
                resolved_before_luma, resolved_after_luma, before_rgb, after_rgb
            )
            only_clock_corner = _only_clock_corner_changed(
                resolved_before_luma, resolved_after_luma, before_rgb, after_rgb
            )
            fine_jpeg_changed = bool(fine_hash and before_fine_hash and fine_hash != before_fine_hash)
            novel_fine_hash = bool(fine_hash and (not before_fine_hash or fine_hash != before_fine_hash))
            has_distinct_local_delta = local_grid_changed or (fine_jpeg_changed and not only_clock_corner)
            interactive_local_delta = bool(
                is_interactive_control
                and verified_pixel_change
                and not no_visual_change
                and not coarse_changed
                and has_distinct_local_delta
            )
            interactive_reverted = bool(
                is_interactive_control
                and not no_visual_change
                and (
                    (
                        interactive_local_delta
                        and self._matches_earlier_interactive_revert(
                            resolved_after_luma,
                            after_rgb,
                            pkey,
                            fine_hash=fine_hash,
                            grid_tracks_motion=local_grid_changed,
                        )
                    )
                    or (
                        coarse_changed
                        and self._matches_earlier_cycle(resolved_after_luma, after_rgb, pkey)
                    )
                )
            )
            interactive_active_progress = bool(
                is_interactive_control
                and not no_visual_change
                and not background_animation
                and not interactive_reverted
                and (coarse_changed or interactive_local_delta)
            )
            small_local_change = bool(
                verified_pixel_change
                and not interactive_local_delta
                and (not coarse_changed or (localized_area_change and is_pure_click_step))
            )
            unobservable_in_jpeg = bool(
                small_local_change
                and not coarse_changed
                and (click_points or trail_sig)
                and (not fine_hash or (before_fine_hash and fine_hash == before_fine_hash))
            )
            page_changed = bool(pkey[0] and self._last_page_key[0] and pkey != self._last_page_key)
            no_progress = not changed and not page_changed and not novel_note_written
            pure_click_reverted = bool(
                is_pure_click_step
                and small_local_change
                and not no_visual_change
                and has_distinct_local_delta
                and (
                    self._matches_earlier_interactive_revert(
                        resolved_after_luma,
                        after_rgb,
                        pkey,
                        fine_hash=fine_hash,
                        grid_tracks_motion=local_grid_changed,
                    )
                    or self._has_seen_fine_state_this_rev(
                        after_rgb or resolved_after_luma,
                        pkey,
                        fine_hash=fine_hash,
                    )
                )
            )
            progressive_click_step = bool(
                is_pure_click_step
                and small_local_change
                and verified_pixel_change
                and not weak_visual_only
                and not no_visual_change
                and not background_animation
                and not no_progress
                and not only_clock_corner
                and has_distinct_local_delta
                and novel_fine_hash
                and not pure_click_reverted
            )
            stalled_or_local = (
                False
                if (interactive_active_progress or progressive_click_step)
                else (no_progress or background_animation or small_local_change)
            )
            if action_sig and self.consecutive_same_action > 0:
                if stalled_or_local:
                    self.consecutive_stalled_same_action += 1
                else:
                    self.consecutive_stalled_same_action = 0
            stalled_same_cap = self.max_same_action_repeats if self.max_same_action_repeats > 0 else 0
            progress_same_cap = (
                max(
                    self.max_same_action_repeats,
                    DEFAULT_MAX_INTERACTIVE_SAME_ACTION_REPEATS
                    if interactive_active_progress
                    else self.max_same_action_progress_repeats,
                )
                if self.max_same_action_repeats > 0
                else 0
            )
            _, cycle_repeats = self._action_cycle_repeats()
            if self.max_action_cycles <= 0:
                cycle_cap = 0
            elif stalled_or_local:
                cycle_cap = self.max_stalled_action_cycles
            elif interactive_active_progress:
                cycle_cap = max(self.max_action_cycles, DEFAULT_MAX_INTERACTIVE_ACTION_CYCLES)
            else:
                cycle_cap = self.max_action_cycles
            if (
                (coarse_changed and not no_visual_change and not small_local_change)
                or interactive_active_progress
                or page_changed
                or novel_note_written
                or vfs_write_committed
                or "open" in norm_verbs
            ):
                self.consecutive_localized_clicks = 0
                self._localized_thrash_warned = False
            elif is_pure_click_step and small_local_change:
                self.consecutive_localized_clicks += 1

            same_zone_recovery = bool(
                not no_progress
                and small_local_change
                and not weak_visual_only
                and click_points
                and self._watchdog_fired
                and self._watchdog_reason == "same_zone_click"
                and not self._click_cycle_recovery_trimmed
            )
            if (
                (coarse_changed and not no_visual_change and not small_local_change)
                or page_changed
                or novel_note_written
                or vfs_write_committed
                or not any(v in _CLICK_VERBS for v in norm_verbs)
            ):
                self._clear_small_click_trail()
            elif same_zone_recovery:
                # One-shot recovery when the model obeys `same_zone_click` Watchdog
                # (e.g., zooms via `inspect` and refines aim within 16px, achieving real change):
                # drop stale pre-Watchdog empty misses and reset the stalled-same-action counter
                # once so the successful recovery click is not immediately halted as `click_cycle`
                # or `repeat_action_loop`. Repeating dead-zone cycles still halts on the 2nd pass.
                self._clear_small_click_trail()
                self._recent_clicks.clear()
                self._click_cycle_recovery_trimmed = True
                if action_sig:
                    self.consecutive_same_action = 1
                    self.consecutive_stalled_same_action = 1 if stalled_or_local else 0
            elif no_progress and click_points:
                self._append_small_clicks(click_points, click_frame_size)

            # Update cross-step recent click history for alternating toggle-button loop detection.
            # Deliberately retained across coarse popup flips so A(popup) <-> B(no_visual_change) is caught.
            toggle_clusters: list[tuple[int, int, int]] = []
            if page_changed or novel_note_written or vfs_write_committed:
                self._recent_clicks.clear()
            elif is_pure_click_step and len(effective_verbs) == len(click_points) == 1:
                self._recent_clicks.append(
                    _RecentClickEntry(
                        *click_points[0],
                        no_visual_change=no_visual_change,
                        stalled=no_visual_change or no_progress or weak_visual_only,
                        artifact_rev=self.artifact_rev,
                    )
                )
                allow_single = not (no_progress and zone is not None and zone.hits >= 2) and not same_zone_recovery
                toggle_clusters = self._detect_toggle_loop(allow_single_cluster=allow_single)
                toggle_loop_hit = bool(toggle_clusters)
            elif click_points or (not no_progress and not background_animation):
                # A batch has only one visual outcome. Never assign that result to several targets.
                self._recent_clicks.clear()

            if effective_verbs == ("scroll",) and no_progress:
                # Zero-displacement scrolling (bottom of page or wheel-ignoring control):
                # fail fast instead of burning full scroll budget.
                stall_delta = 1.5
                self.stall_score += stall_delta
                self.stall_reason = "scroll_no_displacement"
            elif self.scrolls > self.max_productive_scrolls and not novel_note_written:
                # Anti-pseudo-progress Defense A: bounded cap on monotonic infinite scrolling.
                stall_delta = 1.0
                self.stall_score += stall_delta
                self.stall_reason = "scroll_no_progress"
            elif toggle_loop_hit:
                self.toggle_loop_detected = True
                self._record_exhausted_toggles(toggle_clusters)
                stall_delta = 2.0
                self.stall_score += stall_delta
                self.stall_reason = "toggle_loop"
                is_cycle = True
            elif no_progress and zone is not None and zone.hits >= 2:
                # observe_click already requested a full-screen inspection for this button.
                # Refund only hit #1's +1.0 on hit #2 (preserving any unrelated prior stall debt)
                # and allow one post-inspect retry at hit #3. For hits >= 4:
                # - If Watchdog is active (`0 < watchdog_threshold < stall_limit`) and score is
                #   still below `watchdog_threshold` (including after a `note`/intervening reset
                #   or skipped hit #4), jump directly to `watchdog_threshold` so Watchdog fires
                #   immediately; subsequent hits ramp evenly across 5 hits to `stall_limit`
                #   (preserving <=8-click steppers and halting deterministically by hit #9).
                # - Otherwise ramp evenly across 6 hits (`hits 4..9`) to `stall_limit`.
                self.stall_reason = "same_zone_click"
                if zone.hits == 2:
                    self.stall_score = max(0.0, self.stall_score - zone.first_hit_charged)
                    zone.first_hit_charged = 0.0
                elif zone.hits >= 4:
                    if self.stall_limit > 0:
                        if 0.0 < self.watchdog_threshold < self.stall_limit:
                            if self.stall_score < self.watchdog_threshold:
                                stall_delta = round(self.watchdog_threshold - self.stall_score, 6)
                                self.stall_score = self.watchdog_threshold
                            else:
                                gap = self.stall_limit - self.watchdog_threshold
                                stall_delta = max(1e-6, math.ceil((gap / 5.0) * 1_000_000) / 1_000_000)
                                self.stall_score = round(self.stall_score + stall_delta, 6)
                        else:
                            stall_delta = max(1e-6, math.ceil((self.stall_limit / 6.0) * 1_000_000) / 1_000_000)
                            self.stall_score = round(self.stall_score + stall_delta, 6)
                    else:
                        stall_delta = 0.5
                        self.stall_score = round(self.stall_score + stall_delta, 6)
            elif (stalled_same_cap > 0 and self.consecutive_stalled_same_action >= stalled_same_cap) or (
                progress_same_cap > 0 and self.consecutive_same_action >= progress_same_cap
            ):
                # Identical action repeated without verified writes, novel notes, or page switch:
                # fast cap on consecutive stalled/animated repeats, higher ceiling on novel pages.
                stall_delta = max(2.0, self.stall_limit - self.stall_score) if self.stall_limit > 0 else 2.0
                self.stall_score += stall_delta
                self.stall_reason = "repeat_action_loop"
                is_cycle = True
            elif (
                no_progress
                and background_animation
                and click_points
                and (previous_click is None or _within_click_radius(previous_click, click_points[-1], click_frame_size))
            ):
                # Ignore animation on an initial or nearby click, but break alternating cycles if repeated.
                if cycle_cap > 0 and cycle_repeats >= cycle_cap:
                    stall_delta = max(2.0, self.stall_limit - self.stall_score) if self.stall_limit > 0 else 2.0
                    self.stall_score += stall_delta
                    self.stall_reason = "action_cycle_loop"
                    is_cycle = True
                else:
                    self.stall_reason = ""
            elif no_progress:
                stall_delta = 1.0
                self.stall_score += stall_delta
                self.stall_reason = "no_progress"
                if zone is not None and zone.hits == 1:
                    zone.first_hit_charged = stall_delta
            else:
                if small_local_change and self._record_small_click_and_check_cycle(
                    click_points,
                    frame_size=click_frame_size,
                    k1_threshold=3 if weak_visual_only else 4,
                ):
                    stall_delta = 2.0
                    self.stall_score += stall_delta
                    self.stall_reason = "click_cycle"
                    is_cycle = True
                elif interactive_reverted or (
                    not small_local_change
                    and not interactive_local_delta
                    and self._matches_earlier_cycle(
                        resolved_after_luma,
                        after_rgb,
                        pkey,
                    )
                ):
                    stall_delta = 2.0
                    self.stall_score += stall_delta
                    self.stall_reason = "oscillation"
                    is_cycle = True
                elif not unobservable_in_jpeg and self._record_visit_and_check_revisit_loop(
                    after_rgb or resolved_after_luma,
                    pkey,
                    fine_hash=fine_hash,
                    small_local_change=(small_local_change or interactive_local_delta),
                ):
                    stall_delta = 2.0
                    self.stall_score += stall_delta
                    self.stall_reason = "page_revisit"
                    is_cycle = True
                elif cycle_cap > 0 and cycle_repeats >= cycle_cap:
                    # Repeating alternating action cycle (period 2..4, e.g. click <-> esc)
                    # on continuously changing frames without verified writes, notes, or page switch.
                    stall_delta = max(2.0, self.stall_limit - self.stall_score) if self.stall_limit > 0 else 2.0
                    self.stall_score += stall_delta
                    self.stall_reason = "action_cycle_loop"
                    is_cycle = True
                elif cycle_cap > 0 and cycle_repeats >= max(3, cycle_cap - 1):
                    # Approaching alternating-cycle cap: emit Watchdog reflection before hard halt.
                    stall_delta = 2.0
                    self.stall_score += stall_delta
                    self.stall_reason = "action_cycle_loop"
                    is_cycle = True
                elif (
                    stalled_same_cap > 0 and self.consecutive_stalled_same_action >= max(3, stalled_same_cap - 2)
                ) or (progress_same_cap > 0 and self.consecutive_same_action >= max(3, progress_same_cap - 2)):
                    # Approaching repeat-action cap: warn instead of resetting stall score.
                    stall_delta = 1.0
                    self.stall_score += stall_delta
                    self.stall_reason = "repeat_action_loop"
                elif (
                    is_pure_click_step
                    and small_local_change
                    and self.consecutive_localized_clicks >= DEFAULT_LOCALIZED_CLICK_STALL_STEPS
                ):
                    # Prolonged localized keypad/panel thrashing without page progress or notes:
                    # stop resetting stall_score so runaway blind clicking converges cleanly.
                    stall_delta = 1.5
                    self.stall_score += stall_delta
                    self.stall_reason = "localized_click_thrash"
                elif (
                    is_pure_click_step
                    and small_local_change
                    and weak_visual_only
                    and not page_changed
                    and not novel_note_written
                    and not vfs_write_committed
                    and (
                        self._watchdog_fired
                        or (
                            self.stall_score > 0.0
                            and bool(click_points)
                            and previous_click is not None
                            and (click_points[-1][0] - previous_click[0]) ** 2
                            + (click_points[-1][1] - previous_click[1]) ** 2
                            <= 64 * 64
                        )
                    )
                ):
                    # Post-Watchdog (or already-stalled slight coordinate drift) click with only
                    # weak remote visual evidence (e.g. distant timer tick): never clear stall_score.
                    stall_delta = 1.0
                    self.stall_score += stall_delta
                    self.stall_reason = self.stall_reason or "no_progress"
                else:
                    self.stall_score = 0.0
                    self.stall_reason = ""
                    progressed = True
                    if (
                        is_pure_click_step
                        and small_local_change
                        and self.consecutive_localized_clicks >= DEFAULT_LOCALIZED_CLICK_WARN_STEPS
                        and not self._localized_thrash_warned
                    ):
                        self._localized_thrash_warned = True
                        msg = _watchdog_message(
                            "localized_click_thrash",
                            scrolls=self.scrolls,
                            waits=self.waits,
                            stall_score=0.0,
                        )
                        if msg:
                            self.watchdog_fires += 1
                            if self._pending_inspect is None:
                                self._pending_inspect = ("watchdog", None)
                            self._pending_watchdog_hint = msg
                if resolved_after_luma is not None or pkey[0] or fine_hash:
                    self._state_ring.append(
                        StateFingerprint(
                            step_id=self._ring_step_seq,
                            luma=resolved_after_luma,
                            rgb=after_rgb,
                            page_key=pkey,
                            artifact_rev=self.artifact_rev,
                            fine_hash=fine_hash,
                        )
                    )
        if pkey[0]:
            self._last_page_key = pkey

        recovery_click_keep = len(click_points) if (small_local_change and not verified_write) else 0
        return self._finalize_verdict(
            progressed=progressed,
            stall_delta=stall_delta,
            is_cycle=is_cycle,
            is_observe_only=False,
            recovery_click_keep=recovery_click_keep,
            toggle_loop_detected=toggle_loop_hit,
        )

    def _finalize_verdict(
        self,
        *,
        progressed: bool,
        stall_delta: float,
        is_cycle: bool,
        is_observe_only: bool,
        recovery_click_keep: int = 0,
        toggle_loop_detected: bool = False,
    ) -> StepOutcomeVerdict:
        should_halt = False
        halt_reason = ""
        watchdog_hint = ""

        if progressed:
            if (
                self._watchdog_fired
                and self._watchdog_reason in ("click_cycle", "same_zone_click")
                and not self._click_cycle_recovery_trimmed
                and recovery_click_keep > 0
            ):
                self._trim_small_click_trail(recovery_click_keep)
                self._click_cycle_recovery_trimmed = True
            self._watchdog_fired = False
            self._watchdog_reason = ""
            # Animated zones lack a static anchor for next_hint to invalidate.
            self.click_zones = [zone for zone in self.click_zones if zone.anchor_jpeg is not None]
        if is_cycle:
            # A click can open a different page even if most tiles are unchanged.
            self._pending_inspect = None
        if self.stall_limit > 0:
            if self.stall_score >= self.stall_limit:
                should_halt = True
                halt_reason = self.stall_reason or "stalled"
            else:
                # Cycles trigger Watchdog reflection immediately on the 1st cycle;
                # linear stalls fire at `watchdog_threshold` (default 3.0).
                trigger_score = 2.0 if is_cycle else self.watchdog_threshold
                if self.stall_score >= trigger_score and not self._watchdog_fired:
                    msg = _watchdog_message(
                        self.stall_reason,
                        scrolls=self.scrolls,
                        waits=self.waits,
                        stall_score=self.stall_score,
                    )
                    if msg:
                        self.watchdog_fires += 1
                        self._watchdog_fired = True
                        self._watchdog_reason = self.stall_reason
                        if self._pending_inspect is None:
                            self._pending_inspect = ("watchdog", None)
                        self._pending_watchdog_hint = msg
                        watchdog_hint = msg

        return StepOutcomeVerdict(
            progressed=progressed,
            stall_delta=stall_delta,
            stall_score=self.stall_score,
            stall_reason=self.stall_reason,
            watchdog_hint=watchdog_hint,
            should_halt=should_halt,
            halt_reason=halt_reason,
            is_cycle=is_cycle,
            is_observe_only=is_observe_only,
            toggle_loop_detected=toggle_loop_detected,
        )

    def _find_zone(self, point: tuple[int, int], frame_size: tuple[int, int] | None) -> ClickZoneState | None:
        for zone in self.click_zones:
            size = (zone.frame_w, zone.frame_h)
            if frame_size is not None and frame_size != size:
                # Cruise frames are tile-aligned. Allow 10% aspect drift and
                # compare both normalized points on the smaller shared surface.
                w, h = frame_size
                if min(w, h, zone.frame_w, zone.frame_h) <= 0:
                    continue
                aspect_ratio = (w * zone.frame_h) / (h * zone.frame_w)
                if not 1 / 1.1 <= aspect_ratio <= 1.1:
                    continue
                size = (min(w, zone.frame_w), min(h, zone.frame_h))
            if _within_click_radius((zone.x_norm, zone.y_norm), point, size):
                return zone
        return None

    def observe(self, action: ActionCommand | None, jpeg: bytes, *, frame_luma: bytes | None = None) -> None:
        self.wait_source = jpeg if action and action.verb == "wait" else None
        self.wait_source_luma = frame_luma if self.wait_source is not None else None
        if self.wait_source is None:
            self.waits = 0
        if action is None or action.verb != "scroll":
            self.direction = None
            self.scrolls = 0
            return
        dx, dy = action.args["dx"], action.args["dy"]
        direction = ((dx > 0) - (dx < 0), (dy > 0) - (dy < 0))
        self.scrolls = self.scrolls + 1 if direction == self.direction else 1
        self.direction = direction
        self.last_delta = (dx, dy)

    def observe_click(
        self,
        action: ActionCommand,
        *,
        frame_jpeg: bytes,
        frame_w: int,
        frame_h: int,
        receipt: str,
        failed: bool,
        after_jpeg: bytes | None = None,
        frame_luma: bytes | None = None,
        after_luma: bytes | None = None,
        verified_pixel_change: bool = False,
        strong_visual_evidence: bool | None = None,
    ) -> ClickZoneState | None:
        """Track click/double_click/right_click outcomes inside a 16px pixel radius."""
        if action.verb not in _CLICK_VERBS:
            return None

        x_norm = int(action.args["x"])
        y_norm = int(action.args["y"])

        receipt = _receipt_status(receipt)
        if not failed and verified_pixel_change and (strong_visual_evidence is not False):
            self.click_zones.clear()
            return None

        frame_changed = (
            not failed
            and after_jpeg is not None
            and not _frame_stalled(frame_jpeg, after_jpeg, before_luma=frame_luma, after_luma=after_luma)
        )
        if frame_changed and receipt != "dispatched_no_visual_change":
            self.click_zones.clear()
            return None

        # A moving background cannot serve as a stable reference for this button.
        anchor_jpeg = None if frame_changed else frame_jpeg
        anchor_luma = None if frame_changed else frame_luma

        zone = self._find_zone((x_norm, y_norm), (frame_w, frame_h))
        if zone is not None:
            if frame_changed:
                zone.anchor_jpeg = zone.anchor_luma = None
            elif zone.anchor_jpeg is not None and not _frame_stalled(
                zone.anchor_jpeg, frame_jpeg, before_luma=zone.anchor_luma, after_luma=frame_luma
            ):
                # Screen had already changed since the earlier failure: start a fresh zone.
                self.click_zones.remove(zone)
                zone = None
        elif not failed:
            # A successful click in a new region breaks any consecutive same-zone
            # stall streak (e.g. clicking 1 -> 5 -> x -> 1 on a small Calculator
            # whose digit updates change <8% of the full screen). Keep zones that
            # actually failed (e.g. obstructed or refused).
            self.click_zones = [z for z in self.click_zones if z.failed_hits > 0]

        if zone is not None:
            if not failed and zone.last_reason == "stale_target":
                # A successful click after a transient pre-send stale_target proves the
                # region is live; reset its streak instead of escalating to same-zone stall.
                zone.hits = 1
                zone.failed_hits = 0
                zone.first_hit_charged = 0.0
                zone.last_reason = receipt or ""
                zone.anchor_jpeg = anchor_jpeg
                zone.anchor_hash = hashlib.sha256(frame_jpeg).hexdigest()[:16]
                zone.anchor_luma = anchor_luma
                return zone
            zone.hits += 1
            if failed:
                zone.failed_hits += 1
            zone.last_reason = receipt or zone.last_reason
            if zone.hits >= 2:
                self._pending_inspect = ("click_loop", None)
                zone.prompted = False
            return zone

        x_px, y_px = _norm_to_px(x_norm, y_norm, frame_w, frame_h)
        new_zone = ClickZoneState(
            x_px=x_px,
            y_px=y_px,
            x_norm=x_norm,
            y_norm=y_norm,
            frame_w=frame_w,
            frame_h=frame_h,
            hits=1,
            failed_hits=1 if failed else 0,
            last_reason=receipt,
            anchor_jpeg=anchor_jpeg,
            anchor_luma=anchor_luma,
            anchor_hash=hashlib.sha256(frame_jpeg).hexdigest()[:16],
        )
        self.click_zones.append(new_zone)
        if len(self.click_zones) > 8:
            del self.click_zones[:-8]
        return new_zone

    @staticmethod
    def _build_action_signature(
        norm_verbs: tuple[str, ...],
        receipts: Sequence[str],
        click_points: Sequence[tuple[int, int]],
        *,
        action_signatures: Sequence[str] = (),
        include_scroll: bool = False,
    ) -> str:
        """Build a stable action signature for repeat/cycle detection without collapsing bare verbs."""
        if action_signatures:
            sigs = [s.strip().casefold() for s in action_signatures if s and s.strip()]
            if not sigs:
                return ""
            if not include_scroll and any(s.startswith("scroll:") for s in sigs):
                return ""
            return "|".join(sigs)
        if not norm_verbs:
            return ""
        if not include_scroll and any(v == "scroll" for v in norm_verbs):
            return ""
        parts: list[str] = []
        click_idx = 0
        for idx, verb in enumerate(norm_verbs):
            if verb in _INTERNAL_VERBS or verb in _PURE_OBSERVE_VERBS or verb == "wait":
                continue
            if verb in _CLICK_VERBS and click_points:
                px, py = click_points[click_idx] if click_idx < len(click_points) else click_points[-1]
                click_idx += 1
                # Bucket clicks into 16-unit grid cells to catch near-identical repeated clicks.
                parts.append(f"{verb}@{px // 16},{py // 16}")
                continue
            head = ""
            if idx < len(receipts):
                head = receipts[idx].partition("->")[0].strip().casefold()
            # Never collapse argument-free bare verbs (`key`, `type`, `open`) into one signature.
            if head and head != verb and (" " in head or ":" in head or "@" in head):
                parts.append(head[:120])
            else:
                return ""
        return "|".join(parts)

    def consume_inspect_flag(self) -> tuple[str, tuple[int, int] | None] | None:
        request, self._pending_inspect = self._pending_inspect, None
        return request

    def limit_message(
        self,
        pause_reason: str = "max_steps",
        *,
        action_steps: int = 0,
        elapsed_s: float = 0.0,
        total_tokens: int = 0,
    ) -> str:
        """Honest user-facing checkpoint suspend or stall-halt summary."""
        reason = pause_reason or "max_steps"
        steps_note = f"（已执行 {action_steps} 步）" if action_steps > 0 else ""

        if reason.startswith("stall:"):
            sub = reason.split(":", 1)[1]
            cause_map = {
                "oscillation": "界面在历史状态间来回循环且无新产出",
                "click_cycle": "反复点击同一组按键/区域循环未推进目标",
                "toggle_loop": "反复点击同一组切换按钮循环且页面未向前推进",
                "page_revisit": "重复访问同一页面且无新产出",
                "scroll_no_displacement": "连续滚动但画面未产生位移（可能已触底或当前控件不响应滚轮）",
                "scroll_no_progress": f"连续同向滚动 {self.scrolls} 次未产生新进展",
                "wait_no_change": "连续等待画面仍无变化",
                "wait_loop": "连续多步仅等待未推进目标",
                "replan_loop": "连续多次重新规划仍未推进目标",
                "repeat_action_loop": "连续重复相同操作未产生实质进展",
                "action_cycle_loop": "反复交替执行同一组操作循环未产生实质进展",
                "internal_loop": "连续仅记录笔记未推进外部操作",
                "pure_observe_loop": "连续仅观察画面未执行操作",
                "same_zone_click": "连续点击同一区域未见进展",
                "localized_click_thrash": "在局部控件区连续点击多步仍未达成目标",
                "action_failed": "连续操作未生效或被拒",
            }
            cause = cause_map.get(sub, "连续多步未见实质进展")
            return f"检测到任务停滞（{cause}），已自动暂停{steps_note}，尚未确认任务完成。当前进度与笔记已保存，请指示下一步或说「继续」。"

        if reason == "time_budget":
            mins = max(1, round(elapsed_s / 60.0)) if elapsed_s >= 60 else 0
            dur = f"{mins} 分钟" if mins else f"{round(elapsed_s)} 秒"
            return f"本阶段已持续运行 {dur}{steps_note}，为避免超时失控已先保存阶段检查点并暂停，尚未确认任务完成。说「继续」即可从断点接着执行。"

        if reason == "checkpoint_tokens":
            tok_note = f"（本阶段约 {total_tokens:,} tokens）" if total_tokens > 0 else ""
            return f"本阶段已消耗较多模型额度{tok_note}{steps_note}，已自动暂停并保存当前进度与笔记，尚未确认任务完成。说「继续」或点击继续即可接着执行。"

        if reason == "checkpoint_time":
            mins = max(1, round(elapsed_s / 60.0)) if elapsed_s >= 60 else 0
            dur = f"{mins} 分钟" if mins else f"{round(elapsed_s)} 秒"
            return f"本阶段已持续运行 {dur}{steps_note}，已自动暂停并保存当前进度与笔记，尚未确认任务完成。说「继续」或点击继续即可接着执行。"

        if reason == "token_budget":
            tok_note = f"（本阶段约 {total_tokens:,} tokens）" if total_tokens > 0 else ""
            return f"本阶段已达到资源护栏{tok_note}{steps_note}，已保存当前进度与笔记并暂停，尚未确认任务完成。说「继续」即可从断点接着执行。"

        detail = ""
        if self.wait_source is not None:
            detail = "，最后在等待画面更新"
        elif self.scrolls:
            detail = f"，最后连续滚动了 {self.scrolls} 次"
        elif self.stall_reason == "same_zone_click":
            detail = "，最后连续点击同一区域未见进展"
        return f"本轮已到步数上限{detail}{steps_note}，尚未确认任务完成。当前进度与笔记已保存，说「继续」或告诉我接下来要做哪一步。"

    def next_hint(self, jpeg: bytes, *, frame_luma: bytes | None = None) -> str:
        hints: list[str] = []
        before, self.wait_source = self.wait_source, None
        before_luma, self.wait_source_luma = self.wait_source_luma, None
        if before is not None:
            changed = False
            if (
                before_luma is not None
                and frame_luma is not None
                and len(before_luma) == TILE_GRID_LUMA_BYTES
                and len(frame_luma) == TILE_GRID_LUMA_BYTES
            ):
                detector = TileDiffDetector()
                changed = detector._change_ratio(before_luma, frame_luma) >= detector.changed_tile_ratio
            elif before != jpeg:
                # Do not disturb the live detector's pending wait or settling clock.
                detector = TileDiffDetector()
                detector.feed(before, 0)
                changed, _, _ = detector.feed(jpeg, 0)
            self.waits = 0 if changed else self.waits + 1
        if self.waits and self.waits % 3 == 0:
            hints.append(
                f"连续等待 {self.waits} 次，未见明显画面变化。重新查看当前画面，核对原目标。"
                "如无加载迹象，换一条有依据的路径或说明卡点。不要重放结果不明的操作。"
            )
        if self.scrolls and self.scrolls % 3 == 0:
            dx, dy = self.last_delta
            hints.append(
                f"同向连续滚动 {self.scrolls} 次。上次请求 DX={dx} DY={dy} 像素。"
                "对照画面检查实际位移。若需长距离移动且进展很小，调整像素步长。"
                "内容移动不代表已经到底或翻页。核对页码和可见的导航控件，无法判断时请询问用户。"
            )
        for zone in list(self.click_zones):
            if zone.anchor_jpeg is not None and not _frame_stalled(
                zone.anchor_jpeg, jpeg, before_luma=zone.anchor_luma, after_luma=frame_luma
            ):
                self.click_zones.remove(zone)
                continue
            if zone.hits >= 2 and not zone.prompted:
                zone.prompted = True
                reason = f"（原因：{zone.last_reason}）" if zone.last_reason else ""
                hints.append(
                    f"连续 {zone.hits} 次在整屏坐标 ({zone.x_norm}, {zone.y_norm}) 同一区域点击，未见明显变化{reason}；"
                    "请在全屏高清图上核对目标和状态。"
                )
                hints.append(
                    f"提示：同一位置已连续点击 {zone.hits} 次未生效{reason}，若界面标注了快捷键（如 Esc/Enter/提示按键）优先用 key，"
                    "搜索框/输入框多次点击未聚焦时可优先使用通用搜索快捷键（key cmd+k / key cmd+f，Windows 用 key ctrl+k / key ctrl+f），"
                    "否则改用更小范围 inspect X Y W H 精确定位或换路径。"
                )
        if self._pending_watchdog_hint:
            hints.append(self._pending_watchdog_hint)
            self._pending_watchdog_hint = ""
        return "\n".join(hints)
