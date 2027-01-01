"""Exercise the actual product transforms against the external application's recorded targets."""

import math

from freefall.stardive import vision
from scripts.ci import benchmark_gate


def test_actual_control_centres_survive_the_current_display_pipeline():
    doc = benchmark_gate.load_contract()
    profiles = {m["id"]: m["raster"] for m in doc["display_profiles"]}
    checked = 0
    for key, (x, y, w, h), measured, dpr, _visibility, _receipt, _reflow in doc["screens"]:
        width, height = profiles[key.split(".")[0]]
        # Browser DPR can include page zoom. Native controls use the toolkit scale.
        columns, rows = width / dpr, height / dpr
        u, v = x + w // 2, y + h // 2
        point = vision.logical_to_norm(u / dpr, v / dpr, columns, rows)
        restored = vision.norm_to_logical(*point, columns, rows)
        assert all(math.isclose(a * dpr, b, abs_tol=0.0001) for a, b in zip(restored, measured, strict=True)), key
        assert x <= restored[0] * dpr < x + w and y <= restored[1] * dpr < y + h, key
        outer = vision.compute_funnel_l1_region_norm(width, height, point)
        inner = vision.compute_funnel_drill_region_norm(width, height, point, outer)
        assert 0 < inner[2] < outer[2] and 0 < inner[3] < outer[3], key
        for box in (outer, inner):
            bx, by, bw, bh = box
            assert 0 <= bx <= point[0] <= bx + bw <= 1000 and 0 <= by <= point[1] <= by + bh <= 1000, key
            cu, cv = vision.logical_to_norm(*point, bw, bh, bx, by)
            assert vision.map_crop_region_norm_to_global_norm(cu, cv, box) == point, key
        checked += 1
    assert checked == 4080


def test_actual_modes_preserve_offsets_when_an_external_screen_is_left_or_above():
    doc = benchmark_gate.load_contract()
    for mode in doc["display_profiles"]:
        width, height = mode["raster"]
        ratio = mode["browser_dpr"]
        logical = width / ratio, height / ratio
        for origin in [(-logical[0], 0), (0, -logical[1]), (112, 71)]:
            for point in ((0, 0), (1, 1), (500, 500), (999, 999), (1000, 1000)):
                value = vision.norm_to_logical(*point, *logical, *origin)
                assert vision.logical_to_norm(*value, *logical, *origin) == point
