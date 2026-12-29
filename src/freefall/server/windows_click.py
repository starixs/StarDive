"""Short-lived, local-only evidence for a Windows desktop click whose pixel mapping aged out."""

from __future__ import annotations

import asyncio
from collections import deque
from functools import lru_cache
from io import BytesIO
import re
import sys
from typing import TYPE_CHECKING

from PIL import Image, ImageChops

from ..live.seed_view import SeedView

if TYPE_CHECKING:
    from ..commands import Command
    from ..types import Frame

# Gateway planning can take longer than a native realtime view. Never extend
# Seed-Realtime's deadline or the Rust client's mapping/approval lifetimes.
MAX_SECONDS = 15
MAX_FRAMES = 48
MAX_BYTES = 32 * 1024 * 1024

_PLAIN_LEFT_CLICK = re.compile(r"click (?:0|[1-9][0-9]*) (?:0|[1-9][0-9]*)")


def is_plain_left_click_line(line: object) -> bool:
    return isinstance(line, str) and bool(_PLAIN_LEFT_CLICK.fullmatch(line))


def is_single_left_click(cmd: Command) -> bool:
    return cmd.verb == "click" and cmd.args.get("button") == "left" and cmd.args.get("count") == 1


class _ClickBaseline:
    """Single-pass full-decode verifier matching `SeedView.unchanged` + `same_scene` exactly.

    PR #280 intentionally keeps full-resolution JPEG decoding for `same_scene` so
    16x12 threshold boundaries never drift; reusing one decoded image per frame
    preserves identical pixel decisions while avoiding decoding `origin` N+1
    times and each intermediate frame twice.
    """

    def __init__(self, source: Frame, x: int, y: int):
        self.origin = source.jpeg
        self.box = (
            max(0, x - 8),
            max(0, y - 8),
            min(source.width, x + 9),
            min(source.height, y + 9),
        )
        self.base_patch: Image.Image | None = None
        self.base_scene: Image.Image | None = None
        self.seen_jpegs: set[bytes] = {self.origin}

    def _ensure_base(self) -> None:
        if self.base_patch is not None:
            return
        with Image.open(BytesIO(self.origin), formats=["JPEG"]) as image:
            self.base_patch = image.crop(self.box).convert("RGB")
            self.base_scene = image.resize((16, 12), Image.Resampling.BOX).convert("RGB")

    def check_frames(self, frames: list[Frame]) -> bool:
        pending = []
        for f in frames:
            if f.jpeg in self.seen_jpegs:
                continue
            pending.append(f.jpeg)
            self.seen_jpegs.add(f.jpeg)
        if not pending:
            return True
        try:
            self._ensure_base()
            assert self.base_patch is not None and self.base_scene is not None
            for jpeg in pending:
                with Image.open(BytesIO(jpeg), formats=["JPEG"]) as image:
                    patch = image.crop(self.box).convert("RGB")
                    patch_delta = ImageChops.difference(self.base_patch, patch)
                    if any(hi > 12 for _, hi in patch_delta.getextrema()):
                        return False
                    scene = image.resize((16, 12), Image.Resampling.BOX).convert("RGB")
                    scene_delta = ImageChops.difference(self.base_scene, scene)
                    raw = scene_delta.tobytes()
                    if (sum(raw) / len(raw)) > 6.0:
                        return False
                    changed = sum(1 for i in range(0, len(raw), 3) if max(raw[i], raw[i + 1], raw[i + 2]) > 24)
                    if changed > 6:
                        return False
        except (OSError, Image.DecompressionBombError, ValueError, TypeError):
            return False
        return True


def _unchanged(view, chain, x, y):
    baseline = _ClickBaseline(chain[0][0], x, y)
    return baseline.check_frames([f for f, _, _ in chain[1:]])


_TASKBAR_CLASSES = frozenset({"Shell_TrayWnd", "Shell_SecondaryTrayWnd"})


def foreground_key(value):
    """Opaque window/process identity from `foreground()`, tolerant of test stubs."""
    if value is None:
        return None
    if isinstance(value, tuple) and len(value) >= 2:
        return value[:2]
    return value


@lru_cache(maxsize=1)
def _user32():
    import ctypes as c
    from ctypes import wintypes as w

    # Private prototypes. Avoid changing any other module's shared ctypes.windll.
    user = c.WinDLL("user32")
    # Match stardive-windows (Per-Monitor V2 DPI-aware) so GetWindowRect and
    # WindowFromPhysicalPoint share the same physical pixel space on scaled displays.
    try:
        user.SetProcessDpiAwarenessContext.argtypes = [c.c_void_p]
        user.SetProcessDpiAwarenessContext.restype = w.BOOL
        user.SetProcessDpiAwarenessContext(c.c_void_p(-4))
    except (AttributeError, OSError):
        try:
            user.SetProcessDPIAware()
        except (AttributeError, OSError):
            pass
    user.GetForegroundWindow.restype = w.HWND
    user.GetShellWindow.restype = w.HWND
    user.WindowFromPhysicalPoint.restype = w.HWND
    user.GetAncestor.restype = w.HWND
    return user


def _is_shell_taskbar(user, root) -> bool:
    """True only when `root` is a taskbar top-level window owned by the live Explorer shell."""
    import ctypes as c
    from ctypes import wintypes as w

    buf = c.create_unicode_buffer(64)
    n = user.GetClassNameW(w.HWND(root), buf, len(buf))
    if n <= 0 or buf.value[:n] not in _TASKBAR_CLASSES:
        return False
    shell = user.GetShellWindow()
    if not shell:
        return False
    shell_pid, root_pid = w.DWORD(), w.DWORD()
    if not user.GetWindowThreadProcessId(w.HWND(shell), c.byref(shell_pid)):
        return False
    if not user.GetWindowThreadProcessId(w.HWND(root), c.byref(root_pid)):
        return False
    return root_pid.value != 0 and root_pid.value == shell_pid.value


def foreground(point=None):
    """Opaque process, root window and bounds. Never read a title or expose handles on the wire."""
    if sys.platform != "win32":
        return None
    import ctypes as c
    from ctypes import wintypes as w

    user = _user32()
    h = user.GetForegroundWindow()
    if not h:
        return None
    if point is not None:
        hit = user.WindowFromPhysicalPoint(w.POINT(*point))
        if not hit:
            return None
        root = user.GetAncestor(w.HWND(hit), 2)  # GA_ROOT
        if root != h and not _is_shell_taskbar(user, root):
            return None
    pid, rect = w.DWORD(), w.RECT()
    if not user.GetWindowThreadProcessId(w.HWND(h), c.byref(pid)) or not user.GetWindowRect(w.HWND(h), c.byref(rect)):
        return None
    if user.GetForegroundWindow() != h:
        return None
    return h, pid.value, rect.left, rect.top, rect.right, rect.bottom


class ClickHistory:
    def __init__(self):
        self.frames = deque()
        self.size = 0

    def record(self, frame, region):
        key = foreground()
        if not key or (self.frames and self.frames[-1][0].seq + 1 != frame.seq):
            self.frames.clear()
            self.size = 0
        if not key:
            return
        self.frames.append((frame, key, tuple(region)))
        self.size += len(frame.jpeg)
        while self.frames and (
            self.size > MAX_BYTES or len(self.frames) > MAX_FRAMES or frame.t - self.frames[0][0].t > MAX_SECONDS
        ):
            self.size -= len(self.frames.popleft()[0].jpeg)

    def same_foreground(self, s, source, latest):
        """Verify continuous foreground identity across frames when only pixels blinked."""
        if latest is None or source is None:
            return False
        chain = [row for row in self.frames if row[0].seq >= source.seq]
        if not chain or chain[0][0] is not source or chain[-1][0] is not latest:
            return False
        _, identity, region = chain[0]
        try:
            view = SeedView.native_size(source)
            for i, (f, key, area) in enumerate(chain):
                if (
                    f.seq != source.seq + i
                    or key != identity
                    or region != area
                    or not f.meta.get("meta_received")
                    or s.frame_hold(f) is not None
                    or not view.same_surface(f)
                ):
                    return False
        except (OSError, ValueError, TypeError, OverflowError):
            return False
        now = s.clock.now()
        return (
            s.ring.newest() is latest
            and 0 <= now - source.t <= MAX_SECONDS
            and 0 <= now - latest.t <= 2.5
            and s.frame_hold(latest) is None
            and foreground() == identity
        )

    async def verify_latest(
        self,
        s,
        source,
        x,
        y,
        *,
        max_catchup: int = 2,
        meta_wait_s: float = 0.05,
    ):
        if not (0 <= x < source.width and 0 <= y < source.height):
            return None
        try:
            view = SeedView.native_size(source)
        except (OSError, ValueError, TypeError, OverflowError):
            return None

        baseline = _ClickBaseline(source, x, y)
        identity = None
        region = None
        point = None
        verified_seq = source.seq

        for _ in range(max_catchup + 1):
            target = s.ring.newest()
            if target is None or target.seq < source.seq:
                return None
            if not target.meta.get("meta_received"):
                wait_for = getattr(s.ring, "wait_for", None)
                if callable(wait_for):
                    await wait_for(
                        lambda f, seq=target.seq: f.seq > seq or (f.seq == seq and bool(f.meta.get("meta_received"))),
                        meta_wait_s,
                    )
                    target = s.ring.newest()
                    if target is None or target.seq < source.seq:
                        return None
            floor = getattr(s, "mapping_floor", None)
            if isinstance(floor, int) and target.seq < floor:
                return None

            chain = [row for row in self.frames if source.seq <= row[0].seq <= target.seq]
            if not chain or chain[0][0] is not source or chain[-1][0] is not target:
                return None
            if identity is None:
                _, identity, region = chain[0]
                left, top, width, height = region
                point = (
                    int(left) + int((x + 0.5) * width / source.width),
                    int(top) + int((y + 0.5) * height / source.height),
                )
            elif chain[0][1] != identity or chain[0][2] != region:
                return None

            try:
                for i, (f, key, area) in enumerate(chain):
                    if (
                        f.seq != source.seq + i
                        or key != identity
                        or area != region
                        or not f.meta.get("meta_received")
                        or s.frame_hold(f) is not None
                        or not view.same_surface(f)
                    ):
                        return None
            except (OSError, ValueError, TypeError, OverflowError):
                return None

            if foreground(point) != identity:
                return None

            new_frames = [f for f, _, _ in chain if f.seq > verified_seq]
            if new_frames:
                # Verify every intervening frame in one full-decode pass per frame;
                # a transient obstruction followed by an identical frame still fails.
                if not await asyncio.to_thread(baseline.check_frames, new_frames):
                    return None
                verified_seq = target.seq

            now = s.clock.now()
            if not (
                0 <= now - source.t <= MAX_SECONDS
                and 0 <= now - target.t <= 2.5
                and s.frame_hold(target) is None
                and foreground(point) == identity
            ):
                return None

            floor_now = getattr(s, "mapping_floor", None)
            if isinstance(floor_now, int) and target.seq < floor_now:
                return None

            if s.ring.newest() is target:
                return target
        return None

    async def verify(self, s, source, latest, x, y):
        if latest is None:
            return False
        verified = await self.verify_latest(s, source, x, y, max_catchup=0, meta_wait_s=0.0)
        return verified is latest
