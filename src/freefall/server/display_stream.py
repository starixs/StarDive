"""Bounded receiver for explicitly shared displays on one authenticated socket."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import struct
import unicodedata
import weakref
from dataclasses import dataclass, field
from io import BytesIO

from PIL import Image, ImageChops, ImageDraw, ImageFont

from ..types import Frame

CAPABILITY = "screen.segments.v1"
SEGMENT = struct.Struct(">IIIBI")
MAX_FRAME = 4 << 20
MAX_BUFFER = 32 << 20
FOREGROUND, REFERENCE, PREVIEW = 2, 3, 4
TTL = 1.5
_INDEX = re.compile(
    r"第([0-9]+|[一二两三四五六七八九十]{1,3})(?:个|块|台)?(?:屏|显示器)|"
    r"([0-9]+|[一二两三四五六七八九十]{1,3})号(?:屏|显示器)|"
    r"(?:屏幕|screen)([0-9]+)|(?:显示器|display)([0-9]+)"
)
_DIRECTIONS = (
    ("左", "left", 0, 1),
    ("右", "right", 0, -1),
    ("上", "top", 1, 1),
    ("下", "bottom", 1, -1),
)
_ALL = re.compile(r"(?:所有|全部|每[一1]?[块台个]?|各[块台个]?)(?:已?共享的?|的)?(?:屏幕?|显示器)")


def _ordinal(value):
    if value.isascii():
        return int(value)
    if value == "两":
        return 2
    digits = "一二三四五六七八九"
    if value in digits and len(value) == 1:
        return digits.index(value) + 1
    tens, sep, ones = value.partition("十")
    if not sep or len(tens) > 1 or len(ones) > 1 or tens not in digits or ones not in digits:
        return 0
    return 10 * (digits.index(tens) + 1 if tens else 1) + (digits.index(ones) + 1 if ones else 0)


@dataclass(frozen=True)
class DisplayRequest:
    sources: frozenset[int] = frozenset()
    read_only: bool = False
    unresolved: bool = False
    all_views: bool = False


NO_REQUEST = DisplayRequest()


@dataclass(frozen=True)
class AnswerView:
    """Only a pending model turn may still own the original masked pixels."""

    digest: bytes
    source: weakref.ReferenceType[Frame] = field(compare=False, repr=False)


def _same_for_reading(pairs: list[tuple[Frame, Frame]]) -> bool:
    """For plain replies only. Compare the whole image, including menu bars.

    A quiet desktop can have tiny, low-contrast JPEG variations when moving
    between a stream and a fresh snapshot. Bound both magnitude (as in
    SeedView.unchanged) and area. A single high-contrast pixel fails.
    """
    for old, new in pairs:
        if old.jpeg == new.jpeg:
            continue
        pixels = old.width * old.height
        if pixels > 2_097_152 or (old.width, old.height) != (new.width, new.height):
            return False
        with Image.open(BytesIO(old.jpeg), formats=["JPEG"]) as a, Image.open(BytesIO(new.jpeg), formats=["JPEG"]) as b:
            difference = ImageChops.difference(a.convert("RGB"), b.convert("RGB"))
        red, green, blue = difference.split()
        strongest = ImageChops.lighter(ImageChops.lighter(red, green), blue)
        counts = strongest.histogram()
        if any(counts[13:]) or pixels - counts[0] > min(1024, pixels // 1000):
            return False
    return True


@dataclass
class _Partial:
    seq: int
    source_seq: int
    stamp: float
    length: int
    priority: int
    started: float
    digest: bytes
    body: bytearray = field(default_factory=bytearray)


def _number(x):
    return type(x) in (int, float) and math.isfinite(x) and abs(x) < 1e8


def _valid_display(d):
    if not isinstance(d, dict) or type(d.get("id")) is not int or not 0 < d["id"] <= 0xFFFFFFFF:
        return False
    origin = d.get("origin")
    return (
        isinstance(origin, list)
        and len(origin) == 2
        and all(_number(x) for x in origin)
        and all(_number(d.get(k)) and d[k] > 0 for k in ("scale", "width_pt", "height_pt"))
    )


class DisplayInbox:
    """Only complete foreground frames can enter FrameRing. Other screens
    have one expiring read-only slot each and no command/element mapping.
    """

    def __init__(self, displays: list):
        if not 2 <= len(displays) <= 64 or not all(map(_valid_display, displays)):
            raise ValueError("invalid shared display set")
        self.displays = {d["id"]: d for d in displays}
        if len(self.displays) != len(displays):
            raise ValueError("duplicate display")
        self.foreground = displays[0]["id"]
        self.pending: dict[int, _Partial] = {}
        self.references: dict[int, Frame] = {}
        self._seen: dict[int, int] = {}
        self._capture: dict[int, int] = {}
        self._high = 0
        self._ids: set[int] = set()
        self._served: dict[int, int] = {}
        self._order = 0
        self._live_sent: dict[int, tuple[int, float, int]] = {}
        self._updated = asyncio.Event()
        self._clear_epoch = 0
        self.live_request = DisplayRequest()

    def route(self, text: str) -> DisplayRequest:
        """Screen N uses the selection order. Display N names a Quartz ID.
        A location can narrow a request. It cannot grant control of a screen.
        """
        normalized = unicodedata.normalize("NFKC", text[:512]).casefold()
        query = "".join(normalized.split())
        ids = list(self.displays)
        found = set()
        unresolved = False
        for match in _INDEX.finditer(query):
            ordinal, number, screen, fixed = match.groups()
            source: int | None
            if fixed:
                source = int(fixed)
            else:
                value = ordinal or number or screen
                index = _ordinal(value)
                source = ids[index - 1] if 1 <= index <= len(ids) else None
            if source is not None and source in self.displays:
                found.add(source)
            else:
                unresolved = True
        for cn, en, axis, sign in _DIRECTIONS:
            # "看一下屏幕" and "屏幕右上角" describe no monitor direction.
            modifier = "[侧边面方]?" if axis == 0 else "[方边面]"
            direction = rf"{cn}{modifier}的?(?:那[一1]?[块台个])?(?:屏|显示器)"
            if axis == 1:
                direction += rf"|(?<!一){cn}屏(?!幕)"
            if not re.search(direction, query) and not re.search(rf"\b{en}\s*(?:screen|display|monitor)\b", normalized):
                continue
            rank = {i: sign * d["origin"][axis] for i, d in self.displays.items()}
            hits = {i for i, pos in rank.items() if pos == min(rank.values())}
            if len(hits) > 1:
                unresolved = True
            found.update(hits)
        if "操作屏" in query or "inputscreen" in query:
            found.add(self.foreground)
        if not found and re.search(r"第.{1,3}(?:屏|显示器)|[块台]屏幕", query):
            unresolved = True
        all_views = bool(
            _ALL.search(query)
            or re.search(r"\b(?:all|each|every)\s+(?:shared\s+)?(?:screens?|displays?|monitors?)\b", normalized)
        )
        read_only = unresolved or bool((found or all_views) and self.foreground not in found)
        if all_views:
            found.update(ids)
        return DisplayRequest(frozenset(found), read_only, unresolved, all_views)

    def contains_pointer(self, point):
        if not isinstance(point, dict) or not all(_number(point.get(k)) for k in ("x", "y")):
            return False
        return any(
            d["origin"][0] <= point["x"] < d["origin"][0] + d["width_pt"]
            and d["origin"][1] <= point["y"] < d["origin"][1] + d["height_pt"]
            for d in self.displays.values()
        )

    def clear(self, *, new_session=False):
        self._clear_epoch += 1
        self.pending.clear()
        self.references.clear()
        self._served.clear()
        self._live_sent.clear()
        # Forget the pixels, not a pending user's screen restriction. A
        # correction, private-field hold or app switch can interrupt a reply.
        if new_session:
            self.live_request = DisplayRequest()
        self._updated.set()
        # Keep sequence fences. No late tail or old complete message can
        # repopulate the cache just because a hold was lifted.

    def _expire(self, now):
        for source, p in list(self.pending.items()):
            if now - p.started >= TTL:
                del self.pending[source]
        for source, frame in list(self.references.items()):
            if not 0 <= self.age(frame, now) <= 5:
                del self.references[source]

    @staticmethod
    def age(frame, now):
        return now - frame.t + frame.meta["client_ts"] - frame.meta.get("captured", frame.meta["client_ts"])

    def assemble(self, payload: bytes, seq: int, stamp: float, now: float) -> tuple[int, _Partial] | None:
        """Reassemble contiguous fragments per source without running SHA-256 or Pillow decode."""
        self._expire(now)
        if len(payload) < SEGMENT.size:
            raise ValueError("missing display header")
        source, offset, length, priority, source_seq = SEGMENT.unpack_from(payload)
        part = payload[SEGMENT.size :]
        if (
            source not in self.displays
            or (source == self.foreground) != (priority == FOREGROUND)
            or priority not in (FOREGROUND, REFERENCE, PREVIEW)
            or not 0 < length <= MAX_FRAME
            or source_seq == 0
        ):
            self.pending.pop(source, None)
            raise ValueError("invalid display or priority")
        p: _Partial | None
        if offset == 0:
            if (
                seq <= self._seen.get(source, 0)
                or source_seq <= self._capture.get(source, 0)
                or seq in self._ids
                or seq <= self._high - 1024
            ):
                raise ValueError("repeated display frame")
            self._seen[source] = seq
            self._capture[source] = source_seq
            self._high = max(seq, self._high)
            self._ids.add(seq)
            if len(self._ids) > 2048:
                self._ids = {i for i in self._ids if i > self._high - 1024}
            self.pending.pop(source, None)
            if sum(x.length for x in self.pending.values()) + length > MAX_BUFFER:
                raise ValueError("display buffer full")
            p = _Partial(seq, source_seq, stamp, length, priority, now, part[:32])
            part = part[32:]
        else:
            p = self.pending.pop(source, None)
            if p is None:  # late tail after a hold, revocation or timeout
                return None
        if (
            (p.seq, p.source_seq, p.stamp, p.length, p.priority) != (seq, source_seq, stamp, length, priority)
            or offset != len(p.body)
            or not 0 < len(part) <= min(8192, length - offset)
        ):
            raise ValueError("out of order display segment")
        p.body.extend(part)
        if len(p.body) < length:
            self.pending[source] = p
            return None
        return source, p

    def _verify_and_decode(self, p: _Partial, source: int, generation: int) -> Frame:
        """Pure CPU verification (SHA-256 + metadata + Pillow JPEG decode), safe for worker threads."""
        if hashlib.sha256(p.body).digest() != p.digest:
            raise ValueError("damaged display payload")
        return self._decode(p, source, generation)

    def commit_frame(self, frame: Frame, source: int, source_seq: int, seq: int, now: float) -> Frame | None:
        """Commit a verified display frame on the event loop, enforcing TTL and bounded reference buffers."""
        self._expire(now)
        if not 0 <= self.age(frame, now) <= TTL:
            return None
        if source == self.foreground:
            self._updated.set()
            return frame
        prior = self.references.pop(source, None)
        # ABA matters: a source changing away and back during a confirmation
        # is different from receiving identical heartbeat frames throughout.
        continuous = prior is not None and prior.meta["source_seq"] + 1 == source_seq
        frame.meta["revision"] = prior.meta["revision"] if prior and continuous and prior.jpeg == frame.jpeg else seq
        while sum(len(f.jpeg) for f in self.references.values()) + len(frame.jpeg) > MAX_BUFFER:
            del self.references[next(iter(self.references))]
        self.references[source] = frame
        self._updated.set()
        return None

    def receive(self, payload: bytes, seq: int, stamp: float, now: float, generation: int) -> Frame | None:
        """Reassemble contiguous fragments per source. Media/controls can interleave."""
        assembled = self.assemble(payload, seq, stamp, now)
        if assembled is None:
            return None
        source, p = assembled
        frame = self._verify_and_decode(p, source, generation)
        return self.commit_frame(frame, source, p.source_seq, seq, now)

    def _decode(self, p: _Partial, source: int, generation: int) -> Frame:
        n = int.from_bytes(p.body[:2], "big")
        if not 0 < n <= 2048 or 2 + n >= p.length:
            raise ValueError("invalid display metadata length")
        meta = json.loads(p.body[2 : 2 + n])
        if (
            not isinstance(meta, dict)
            or not meta.keys() <= {"seq", "display", "width", "height", "scale", "captured", "changed_rect"}
            or any(type(meta.get(k)) is not int for k in ("seq", "display", "width", "height"))
            or meta["seq"] != p.seq
            or meta["display"] != source
            or not _number(meta.get("scale"))
            or meta["scale"] != self.displays[source]["scale"]
            or ("captured" in meta and (not _number(meta["captured"]) or not 0 <= meta["captured"] <= p.stamp))
        ):
            raise ValueError("invalid display metadata")
        w, h = meta["width"], meta["height"]
        if w <= 0 or h <= 0 or w * h > 16_000_000:
            raise ValueError("invalid display dimensions")
        jpeg = bytes(p.body[n + 2 :])
        try:
            with Image.open(BytesIO(jpeg), formats=["JPEG"]) as im:
                if im.size != (w, h):
                    raise ValueError("wrong display dimensions")
                im.load()
        except (OSError, Image.DecompressionBombError) as exc:
            raise ValueError("invalid display image") from exc
        # A dropped intermediate frame could have changed another area.
        meta.pop("changed_rect", None)
        meta.update(
            client_ts=p.stamp,
            meta_received=True,
            hold_generation=generation,
            priority=p.priority,
            source_seq=p.source_seq,
        )
        meta.update(ordinal=list(self.displays).index(source) + 1, origin=self.displays[source]["origin"])
        return Frame(jpeg, w, h, p.started, seq=p.seq, meta=meta)

    def candidates(self, now, *, after=0, request=NO_REQUEST) -> list[Frame]:
        self._expire(now)
        frames = [f for f in self.references.values() if f.seq > after]

        def rank(f):
            source = f.meta["display"]
            return (source not in request.sources, f.meta["priority"], self._served.get(source, 0), f.seq)

        return sorted(frames, key=rank)

    def live_candidate(self, now, after) -> Frame | None:
        for f in self.candidates(now, after=after, request=self.live_request):
            previous = self._live_sent.get(f.meta["display"])
            if previous is None:
                return f
            revision, sent_t, priority = previous
            if f.t - sent_t >= 4 or f.meta["priority"] != priority or f.meta["revision"] != revision:
                return f
        return None

    def sent_live(self, frame):
        source = frame.meta["display"]
        if self.references.get(source) is frame:
            self._live_sent[source] = (frame.meta["revision"], frame.t, frame.meta["priority"])
            self.served(frame)

    def served(self, frame):
        self._order += 1
        self._served[frame.meta["display"]] = self._order

    async def wait_for_references(self, request: DisplayRequest):
        """Only an explicitly named source can delay the first planner turn."""
        required = request.sources - {self.foreground}
        try:
            async with asyncio.timeout(TTL):
                while not required.issubset(self.references):
                    self._updated.clear()
                    await self._updated.wait()
        except TimeoutError:
            pass  # The planner can ask. A missing source still prevents writes.

    def read_set(self, request: DisplayRequest, frames: list[Frame]) -> dict[int, int]:
        versions = {f.meta["display"]: f.meta["revision"] for f in frames}
        return {source: versions.get(source, -1) for source in request.sources if source != self.foreground}

    @staticmethod
    def answer_views(frames: list[Frame]) -> dict[int, AnswerView]:
        # Include every supplied reference, also the source of each thumbnail.
        # Keep no second set of screen buffers while a model is thinking.
        return {f.meta["display"]: AnswerView(hashlib.sha256(f.jpeg).digest(), weakref.ref(f)) for f in frames}

    async def recheck_answer(self, session, original: Frame, views: dict[int, AnswerView], cutoff) -> Frame | None:
        """After a privacy hold, only an unchanged, independently recaptured
        set can support a text-only reply. Never update command versions here.
        """
        if not views or original.meta.get("display") != self.foreground:
            return None
        try:
            async with asyncio.timeout(TTL):
                while not session._closed and not session.stopping and not session.guard_tripped():
                    if session.display_inbox is not self or session._fresh_cutoff != cutoff:
                        return None
                    now = session.clock.now()
                    self._expire(now)
                    active = session.ring.newest()
                    if active and views.keys() <= self.references.keys():
                        refs = [self.references[source] for source in views]
                        if all(
                            session._frame_ready(f, cutoff) and 0 <= self.age(f, now) <= TTL for f in [active, *refs]
                        ):
                            break
                    self._updated.clear()
                    await self._updated.wait()
                else:
                    return None
                if active.meta.get("display") != self.foreground:
                    return None
                pairs = [(original, active)] if original.jpeg != active.jpeg else []
                for f in refs:
                    proof = views[f.meta["display"]]
                    if hashlib.sha256(f.jpeg).digest() != proof.digest:
                        prior = proof.source()
                        if not prior or hashlib.sha256(prior.jpeg).digest() != proof.digest:
                            return None
                        pairs.append((prior, f))
                if pairs:
                    # No approximate matches for a thumbnail overview, or
                    # for more than the input and three individual views.
                    if len(views) > 3 or not await asyncio.to_thread(_same_for_reading, pairs):
                        return None
                # A completed executor future can return without yielding.
                # Let already queued holds and stops run before the final
                # synchronous checks, even when all JPEGs matched exactly.
                await asyncio.sleep(0)
                if (
                    session._closed
                    or session.stopping
                    or session.guard_tripped()
                    or session.display_inbox is not self
                    or session._fresh_cutoff != cutoff
                    or session.ring.newest() is not active
                    or any(self.references.get(f.meta["display"]) is not f for f in refs)
                    or not all(
                        session._frame_ready(f, cutoff) and 0 <= self.age(f, session.clock.now()) <= TTL
                        for f in [active, *refs]
                    )
                ):
                    return None
                return active
        except TimeoutError:
            return None

    def live_snapshot(self) -> dict[int, int]:
        """Pin what was visible when the model began a response, before any tool calls."""
        return {source: value[0] for source, value in self._live_sent.items()}

    def live_read_set(self, snapshot: dict[int, int] | None = None) -> dict[int, int]:
        if snapshot is None:
            snapshot = self.live_snapshot()
        return {source: snapshot.get(source, -1) for source in self.live_request.sources if source != self.foreground}

    def still_current(self, versions: dict[int, int], now: float) -> bool:
        self._expire(now)
        return all(
            source in self.references and self.references[source].meta["revision"] == revision
            for source, revision in versions.items()
        )


def overview(frames: list[Frame]) -> Frame:
    """A bounded read-only index for finding a target on a large desktop.
    No command sequence, click geometry or OCR text is attached to this image.
    """
    if not 1 <= len(frames) < 64:
        raise ValueError("invalid overview size")
    columns = math.ceil(math.sqrt(len(frames)))
    rows = math.ceil(len(frames) / columns)
    w, h = min(480, 1600 // columns), min(330, 1280 // rows)
    canvas = Image.new("RGB", (w * columns, h * rows), "#121c28")
    draw = ImageDraw.Draw(canvas)
    font = ImageFont.load_default(size=14)
    for i, frame in enumerate(frames):
        x, y = (i % columns) * w, (i // columns) * h
        with Image.open(BytesIO(frame.jpeg), formats=["JPEG"]) as image:
            image.thumbnail((w - 6, h - 28), Image.Resampling.BILINEAR)
            canvas.paste(image, (x + (w - image.width) // 2, y + (h - 24 - image.height) // 2))
        draw.text((x + 6, y + h - 21), f"SCREEN {frame.meta['ordinal']}  READ ONLY", fill="white", font=font)
    out = BytesIO()
    canvas.save(out, "JPEG", quality=76)
    return Frame(
        out.getvalue(),
        canvas.width,
        canvas.height,
        min(f.t for f in frames),
        meta={"overview": [f.meta["ordinal"] for f in frames]},
    )


_MAX_JPEG_DIM = 65_500


@dataclass(frozen=True)
class MosaicThumb:
    """Pixel-space slot rectangle of one read-only reference display thumbnail."""

    display_id: int
    ordinal: int
    x0_px: int
    y0_px: int
    x1_px: int
    y1_px: int


@dataclass(frozen=True)
class MosaicHit:
    kind: str  # "active" | "thumbnail" | "gutter"
    x_norm: int | None = None
    y_norm: int | None = None
    display_id: int | None = None
    ordinal: int | None = None


@dataclass(frozen=True)
class MosaicComposition:
    """Single composite read-only view: active display on left + approved reference thumbnails on right.

    Stores exact pixel dimensions as ground truth so active-pane remapping rounds only once
    and gutter pixels between the active pane and thumbnail strip never bleed into active input.
    """

    image: Image.Image
    active_display_id: int
    main_width: int
    main_height: int
    canvas_width: int
    canvas_height: int
    thumbnails: tuple[MosaicThumb, ...]
    shown_references: tuple[Frame, ...]
    total_candidates: int

    def map_point(self, x_norm: int, y_norm: int) -> MosaicHit:
        px = float(x_norm) * self.canvas_width / 1000.0
        py = float(y_norm) * self.canvas_height / 1000.0
        if (
            0.0 <= px < self.main_width
            and 0.0 <= py <= self.canvas_height
            and self.main_width > 0
            and self.main_height > 0
        ):
            rx = max(0, min(1000, round(px * 1000.0 / self.main_width)))
            ry = max(0, min(1000, round(py * 1000.0 / self.main_height)))
            return MosaicHit(kind="active", x_norm=rx, y_norm=ry, display_id=self.active_display_id)
        for thumb in self.thumbnails:
            if thumb.x0_px <= px <= thumb.x1_px and thumb.y0_px <= py <= thumb.y1_px:
                return MosaicHit(kind="thumbnail", display_id=thumb.display_id, ordinal=thumb.ordinal)
        return MosaicHit(kind="gutter")

    def map_active_point(self, x_norm: int, y_norm: int) -> tuple[int, int]:
        """Project an active-display 0..1000 point (e.g. cursor) into mosaic 0..1000 coordinates."""
        if self.canvas_width <= 0 or self.main_width <= 0:
            return x_norm, y_norm
        mx = max(0, min(1000, round(float(x_norm) * self.main_width / self.canvas_width)))
        my = max(0, min(1000, int(y_norm)))
        return mx, my


def compose_linked_mosaic(
    active: Frame,
    references: list[Frame],
    *,
    max_thumbs: int = 4,
) -> MosaicComposition:
    """Compose active display (left pane) + priority-selected read-only reference thumbnails (right strip).

    Returns an in-memory `PIL.Image` (avoiding redundant intermediate JPEG encode/decode)
    suitable for direct `scale_frame()` ingestion off the asyncio event loop.
    """
    if not references:
        raise ValueError("mosaic requires at least one reference display")
    with Image.open(BytesIO(active.jpeg), formats=["JPEG"]) as raw_active:
        act_img = raw_active.convert("RGB")
        main_w, main_h = act_img.size

    gap = 8
    strip_w = max(180, min(320, round(main_w * 0.24)))
    canvas_w = main_w + gap + strip_w
    canvas_h = main_h
    if canvas_w > _MAX_JPEG_DIM or canvas_h > _MAX_JPEG_DIM:
        raise ValueError(f"mosaic canvas {canvas_w}x{canvas_h} exceeds JPEG dimension limit")

    min_slot_h = 48
    max_fit = (canvas_h - gap) // (min_slot_h + gap)
    if max_fit < 1:
        raise ValueError(f"active display height {canvas_h} too small for reference strip")

    # Select priority-ordered references FIRST (honoring explicit user mentions & rotation),
    # then arrange the chosen subset by display ordinal for stable visual layout.
    cap = min(max(1, max_thumbs), max_fit)
    selected = list(references[:cap])
    shown = sorted(selected, key=lambda f: int(f.meta.get("ordinal", 999)))

    canvas = Image.new("RGB", (canvas_w, canvas_h), "#0f172a")
    canvas.paste(act_img, (0, 0))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((0, 0, main_w - 1, main_h - 1), outline="#ef4444", width=3)
    font = ImageFont.load_default(size=13)

    n = len(shown)
    slot_h = (canvas_h - gap * (n + 1)) // n
    thumbs: list[MosaicThumb] = []
    strip_x = main_w + gap
    for idx, ref in enumerate(shown):
        y0_px = gap + idx * (slot_h + gap)
        y1_px = y0_px + slot_h
        header_h = 20
        img_h = max(16, slot_h - header_h - 4)
        img_w = max(24, strip_w - 8)
        with Image.open(BytesIO(ref.jpeg), formats=["JPEG"]) as raw_ref:
            thumb_img = raw_ref.convert("RGB")
            thumb_img.thumbnail((img_w, img_h), Image.Resampling.BILINEAR)
            px = strip_x + (strip_w - thumb_img.width) // 2
            py = y0_px + header_h + (img_h - thumb_img.height) // 2
            canvas.paste(thumb_img, (px, py))
        ordinal = int(ref.meta.get("ordinal", idx + 2))
        draw.rectangle((strip_x, y0_px, strip_x + strip_w - 1, y1_px - 1), outline="#64748b", width=1)
        draw.text((strip_x + 6, y0_px + 3), f"SCREEN {ordinal} RO", fill="#f8fafc", font=font)
        thumbs.append(
            MosaicThumb(
                display_id=int(ref.meta["display"]),
                ordinal=ordinal,
                x0_px=strip_x,
                y0_px=y0_px,
                x1_px=strip_x + strip_w,
                y1_px=y1_px,
            )
        )

    return MosaicComposition(
        image=canvas,
        active_display_id=int(active.meta.get("display", 0)),
        main_width=main_w,
        main_height=main_h,
        canvas_width=canvas_w,
        canvas_height=canvas_h,
        thumbnails=tuple(thumbs),
        shown_references=tuple(shown),
        total_candidates=len(references),
    )
