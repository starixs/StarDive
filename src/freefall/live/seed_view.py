import base64
import math
from dataclasses import astuple, dataclass, field
from functools import lru_cache
from io import BytesIO
from typing import cast

from PIL import Image, ImageChops

from ..capture.gate import draft
from ..commands import GRID, Command, format_command, grid_to_frame, parse_line
from ..types import Frame

_MAX_EDGE = 2560
_UINT32 = 0xFFFFFFFF


def _rect(values) -> tuple:
    if not isinstance(values, (list, tuple)) or len(values) != 4:
        raise ValueError("invalid rectangle")
    x, y, w, h = values
    if not all(type(v) in (int, float) and math.isfinite(v) for v in values) or w <= 0 or h <= 0:
        raise ValueError("invalid rectangle")
    return x, y, w, h


@dataclass(frozen=True)
class _Geometry:
    width: int
    height: int
    local: tuple | None
    display: int | None
    region: tuple | None
    scale: float | None
    windows: int | None
    generation: int | None

    @classmethod
    def snapshot(cls, frame: Frame) -> "_Geometry":
        meta = frame.meta.copy()
        local = astuple(frame.display) if frame.display is not None else None
        display = meta.get("display", local[0] if local else None)
        if ("display" in meta or local) and (type(display) is not int or not 0 <= display <= _UINT32):
            raise ValueError("invalid display")
        if local and display != local[0]:
            raise ValueError("conflicting displays")
        scale = meta.get("scale")
        if "scale" in meta and (
            (type(scale) is not float and type(scale) is not int) or not math.isfinite(scale) or scale <= 0
        ):
            raise ValueError("invalid scale")
        for key in ("windows", "hold_generation"):
            if key in meta and (type(meta[key]) is not int or meta[key] < 0):
                raise ValueError("invalid window count or held frame")
        if any(type(d) is not int or d <= 0 for d in (frame.width, frame.height)):
            raise ValueError("invalid frame dimensions")
        region = _rect(meta["region"]) if "region" in meta else None
        return cls(
            frame.width, frame.height, local, display, region, scale, meta.get("windows"), meta.get("hold_generation")
        )


@dataclass(frozen=True, slots=True)
class SeedView:
    seq: int
    width: int
    height: int
    image: str = field(repr=False)
    _source: _Geometry
    _jpeg: bytes = field(repr=False)

    @classmethod
    def native_size(cls, frame: Frame) -> "SeedView":
        """A local read-only view in capture pixels, with no encoded upload."""
        return cls(frame.seq, frame.width, frame.height, "", _Geometry.snapshot(frame), frame.jpeg)

    @property
    def frame_id(self) -> str:
        return f"frame_{self.seq}"

    def grid_line(self, line: str) -> str | None:
        """Project the grid directly onto the capture, without rounding at the JPEG preview size."""
        cmd = parse_line(line, width=GRID + 1, height=GRID + 1)
        if not isinstance(cmd, Command):
            return None
        w, h = self._source.width, self._source.height
        converted = grid_to_frame(cmd, w, h)
        if not isinstance(converted, Command):
            return None
        if not isinstance(parse_line(converted.raw, width=w, height=h), Command):
            return None
        return converted.raw

    def to_source(self, x: int, y: int) -> tuple[int, int]:
        if type(x) is not int or type(y) is not int or not (0 <= x < self.width and 0 <= y < self.height):
            raise ValueError("outside shared pixels")
        return (
            (2 * x + 1) * self._source.width // (2 * self.width),
            (2 * y + 1) * self._source.height // (2 * self.height),
        )

    def matches(self, frame: Frame) -> bool:
        return self.same_surface(frame) and frame.jpeg == self._jpeg

    def same_surface(self, frame: Frame) -> bool:
        try:
            return (
                type(frame.seq) is int
                and self.seq <= frame.seq <= _UINT32
                and _Geometry.snapshot(frame) == self._source
            )
        except (TypeError, ValueError, OverflowError):
            return False

    def unchanged(
        self,
        frames: list[Frame],
        points: list[tuple[int, int]],
        *,
        include_scene: bool = False,
        base_jpeg: bytes | None = None,
    ) -> bool:
        w, h = self._source.width, self._source.height
        boxes = [(max(0, x - 8), max(0, y - 8), min(w, x + 9), min(h, y + 9)) for x, y in points]
        origin = self._jpeg if base_jpeg is None else base_jpeg

        def regions(jpeg):
            with Image.open(BytesIO(jpeg), formats=["JPEG"]) as image:
                patches = [image.crop(box).convert("RGB") for box in boxes]
                if not boxes or include_scene:
                    patches.append(image.resize((16, 12), Image.Resampling.BOX).convert("RGB"))
                return patches

        base = regions(origin)
        prev = origin
        for frame in frames:
            if frame.jpeg == origin or frame.jpeg == prev:
                continue
            prev = frame.jpeg
            for a, b in zip(base, regions(frame.jpeg)):
                delta = ImageChops.difference(a, b)
                # Both inputs are RGB, so Pillow returns one pair per channel.
                extrema = cast(tuple[tuple[int, int], ...], delta.getextrema())
                if any(hi > 12 for _, hi in extrema):
                    return False
        return True


def same_scene(
    a_jpeg: bytes,
    b_jpeg: bytes,
    *,
    mean_limit: float = 6.0,
    cell_threshold: int = 24,
    max_changed_cells: int = 6,
) -> bool:
    """Coarse 16x12 scene check: tolerates cursor blinks, clock ticks, and small badges while catching UI transitions."""
    if a_jpeg == b_jpeg:
        return True
    try:
        with (
            Image.open(BytesIO(a_jpeg), formats=["JPEG"]) as ia,
            Image.open(BytesIO(b_jpeg), formats=["JPEG"]) as ib,
        ):
            ta = ia.resize((16, 12), Image.Resampling.BOX).convert("RGB")
            tb = ib.resize((16, 12), Image.Resampling.BOX).convert("RGB")
    except (OSError, Image.DecompressionBombError):
        return False
    delta = ImageChops.difference(ta, tb)
    raw = delta.tobytes()
    if (sum(raw) / len(raw)) > mean_limit:
        return False
    changed = sum(1 for i in range(0, len(raw), 3) if max(raw[i], raw[i + 1], raw[i + 2]) > cell_threshold)
    return changed <= max_changed_cells


def _scaled_pixels(jpeg: bytes, source: _Geometry, size: tuple[int, int]) -> Image.Image:
    try:
        with Image.open(BytesIO(jpeg), formats=["JPEG"]) as image:
            if image.size != (source.width, source.height):
                raise ValueError("JPEG dimensions disagree with frame")
            if image.size != size:
                box = draft(image, size)
                if image.size == size:
                    return image.copy()
                return image.resize(size, Image.Resampling.LANCZOS, box=box)
            return image.copy()
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError("invalid JPEG") from exc


def _preview(jpeg: bytes) -> Image.Image:
    with Image.open(BytesIO(jpeg), formats=["JPEG"]) as image:
        box = draft(image, (64, 64))
        return image.convert("RGB").resize((64, 64), Image.Resampling.BOX, box=box)


def _majority(image: Image.Image):
    count, color = max(image.getcolors(4096))
    return list(color) if count > 2048 else None


def majority_rgb(jpeg: bytes) -> list[int] | None:
    """Local evidence for a readback, only if more than half the grid is uniform."""
    try:
        return _majority(_preview(jpeg))
    except (ValueError, OSError):
        return None


def visible_change(before: SeedView, after: SeedView) -> dict:
    """Describe only pixels in the transmitted views. Never infer task success."""
    if before._source != after._source:
        return {}
    try:
        first = _preview(base64.b64decode(before.image, validate=True))
        last = _preview(base64.b64decode(after.image, validate=True))
        # Summarise substantial channel changes on a coarse grid. No OCR or
        # private metadata. A uniform majority is useful for large state changes.
        delta = ImageChops.difference(first, last)
        changed = sum(n for n, rgb in delta.getcolors(4096) if max(rgb) >= 32)
        summary: dict[str, object] = {"changed_percent": round(100 * changed / 4096)}
        if changed > 2048 and (color := _majority(last)):
            summary["new_majority_rgb"] = color
        return summary
    except (ValueError, OSError):
        return {}


def _validated_view(frame: Frame) -> tuple[int, bytes, _Geometry, tuple[int, int]]:
    seq, jpeg, stamp = frame.seq, frame.jpeg, frame.t
    if type(seq) is not int or not 0 <= seq <= _UINT32:
        raise ValueError("invalid frame sequence")
    if type(stamp) not in (int, float) or not 0 <= stamp * 1000 <= 2**63 - 1:
        raise ValueError("invalid session time")
    source = _Geometry.snapshot(frame)
    w, h = source.width, source.height
    if w * h > 16_000_000:
        raise ValueError("frame exceeds session limit")
    ratio = min(1, max(720 / w, 720 / h), _MAX_EDGE / w, _MAX_EDGE / h)
    width, height = max(1, round(w * ratio)), max(1, round(h * ratio))
    return seq, jpeg, source, (width, height)


def _payload(image: Image.Image) -> str:
    out = BytesIO()
    image.save(out, "JPEG", quality=75, subsampling=0)
    return base64.b64encode(out.getvalue()).decode("ascii")


def _prepared(jpeg, source, size, *, encoded=False):
    # Keep the three-argument pixel hook without caching a second copy on the usual path.
    image = _scaled_pixels(jpeg, source, size)
    return _payload(image) if encoded else image


class ViewEncoder:
    """Three entries per stream. Each capture retains its own VIEW."""

    def __init__(self):
        self.pixels = lru_cache(maxsize=3)(_prepared)

    def encode(self, frame, displays, *, cursor=None):
        del displays, cursor
        seq, jpeg, source, size = _validated_view(frame)
        image = self.pixels(jpeg, source, size, encoded=True)
        return SeedView(seq, *size, image, source, jpeg)


def encode_view(
    frame: Frame,
    displays: dict,
    *,
    cursor: tuple[int, int] | None = None,
    pixels=_scaled_pixels,
) -> SeedView:
    """Encode one shared-screen capture without covering any shared pixels."""
    del displays, cursor
    seq, jpeg, source, size = _validated_view(frame)
    return SeedView(seq, *size, _payload(pixels(jpeg, source, size)), source, jpeg)


def source_line(view: SeedView, cmd) -> str:
    """Convert a parsed pixel command once, before the usual gate and wire path."""
    a = cmd.args.copy()
    for x, y in (("x", "y"), ("x1", "y1"), ("x2", "y2")):
        if x in a:
            a[x], a[y] = view.to_source(a[x], a[y])
    if "w" in a:
        right, bottom = view.to_source(cmd.args["x"] + a["w"] - 1, cmd.args["y"] + a["h"] - 1)
        a.update(w=right - a["x"] + 1, h=bottom - a["y"] + 1)
    if "r" in a:
        a["r"] = max(1, round(a["r"] * view._source.width / view.width))
    if "pts" in a:
        a["pts"] = [view.to_source(x, y) for x, y in a["pts"]]
    if "moves" in a:
        a["moves"] = _source_moves(view, cmd.args)
    return format_command(Command(cmd.verb, a, cmd.raw, cmd.index))


def _source_moves(view, args):
    x, y = args["x"], args["y"]
    px, py = view.to_source(x, y)
    moves = []
    for dx, dy in args["moves"]:
        x, y = x + dx, y + dy
        nx, ny = view.to_source(x, y)
        moves.append((nx - px, ny - py))
        px, py = nx, ny
    return moves
