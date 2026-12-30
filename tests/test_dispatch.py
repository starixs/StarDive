"""Tests for server dispatch freshness (`stale`) on polyline and closed-loop drags."""

from __future__ import annotations

from io import BytesIO

from PIL import Image

from freefall.commands import parse_line
from freefall.server.dispatch import stale
from freefall.types import Frame


def _frame(img: Image.Image, seq: int, t: float) -> Frame:
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return Frame(buf.getvalue(), img.width, img.height, t, seq=seq, meta={"display": 1, "scale": 2.0})


def test_stale_drag_polyline_detects_intermediate_waypoint_mutation():
    base = Image.new("RGB", (400, 400), (255, 255, 255))
    mutated = base.copy()
    # Mutate only around intermediate waypoint (280, 260); start (50, 50) and end (50, 80) stay untouched.
    mutated.paste((20, 20, 20), (274, 254, 286, 266))

    f1 = _frame(base, seq=1, t=1.0)
    f2 = _frame(mutated, seq=2, t=3.5)
    cmd = parse_line("drag 50 50 280 260 50 80", width=400, height=400)
    assert stale(cmd, f1, f2, now=3.6) is True


def test_stale_closed_loop_drag_does_not_exempt_narrow_caret_change():
    base = Image.new("RGB", (400, 400), (255, 255, 255))
    mutated = base.copy()
    # Narrow 2x14 vertical stroke right at (100, 100) — would trigger caret-blink exemption if single_point=True.
    for y in range(93, 107):
        mutated.putpixel((100, y), (10, 10, 10))
        mutated.putpixel((101, y), (10, 10, 10))

    f1 = _frame(base, seq=1, t=1.0)
    f2 = _frame(mutated, seq=2, t=3.5)
    assert stale(parse_line("drag 100 100 100 100", width=400, height=400), f1, f2, now=3.6) is True
    assert stale(parse_line("drag 100 100 140 140 100 100", width=400, height=400), f1, f2, now=3.6) is True


def test_stale_drag_polyline_ignores_unrelated_mutation_outside_bbox():
    base = Image.new("RGB", (400, 400), (255, 255, 255))
    mutated = base.copy()
    # Mutation far away from polyline bounding box (50..180, 50..160).
    mutated.paste((0, 0, 0), (320, 320, 360, 360))

    f1 = _frame(base, seq=1, t=1.0)
    f2 = _frame(mutated, seq=2, t=3.5)
    cmd = parse_line("drag 50 50 180 160 80 120", width=400, height=400)
    assert stale(cmd, f1, f2, now=3.6) is False
