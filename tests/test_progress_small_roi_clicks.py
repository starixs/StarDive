"""Regression tests for small-area UI multi-click progression & Watchdog recovery in TaskProgress.

Covers generic small-window interactive controls (calculators, keypads, steppers,
dense high-DPI toolbars) without any app-specific special cases:
1. Single legitimate micro-display revisit (e.g. `1 -> 5 -> × -> 1 -> 8 -> =` or `11 × 11`)
   must not falsely fire `oscillation` Watchdog.
2. Single typo clear (`0 -> 2 -> C`) is allowed once, while repeated clear loops
   (including >4-step loops returning to initial state) are still caught via `page_revisit`.
3. Lossless `diff_tiles`-verified updates whose lossy cruise JPEG is byte-identical
   must not falsely trip `oscillation`/`page_revisit` across distinct buttons/keys,
   while true click/key cycles still trigger Watchdog and halt.
4. Genuine Watchdog recovery (`progressed=True` after `click_cycle` Watchdog) performs a
   one-shot trim of stale pre-Watchdog click trails so post-recovery clicks do not stitch onto
   pre-Watchdog history and immediately bounce back out of ROI, while unrecovered and
   Watchdog-cheese loops continue to halt promptly.
5. Small-click cycle proximity respects physical `AVOID_RADIUS_PX` when `click_frame_size`
   is known, avoiding false `click_cycle` merges on adjacent dense high-DPI buttons.
"""

from __future__ import annotations

from freefall.stardive.progress import TaskProgress
from freefall.stardive.vision import TILE_GRID_LUMA_BYTES, TILE_GRID_RGB_BYTES


def _flat_grid(value: int = 40) -> tuple[bytes, bytes]:
    return bytes([value] * TILE_GRID_LUMA_BYTES), bytes([value] * TILE_GRID_RGB_BYTES)


def test_small_roi_progressive_clicks_allow_single_micro_display_revisit():
    """Sequential keypad input like `15 × 18` or `11 × 11` where the second operand
    briefly renders the same single-line micro-display (`1` or `11`) must not fire Watchdog."""
    luma, rgb = _flat_grid(50)
    j0 = b"calc_display_0"
    j1 = b"calc_display_1"
    j15 = b"calc_display_15"
    j15x = b"calc_display_15_mul"
    j18 = b"calc_display_18"
    j270 = b"calc_display_270"

    # Case A: 1 -> 5 -> × -> 1 -> 8 -> = (display returns to `1` once on step 4)
    prog = TaskProgress()
    prog.seed_initial_state(j0, frame_luma=luma, frame_rgb=rgb, page_key=("SmallKeypad", "Main"))
    steps_15x18 = [
        ((300, 600), j0, j1),
        ((400, 500), j1, j15),
        ((600, 400), j15, j15x),
        ((300, 600), j15x, j1),  # returns to j1 once!
        ((400, 400), j1, j18),
        ((600, 700), j18, j270),
    ]
    for i, (pt, before_j, after_j) in enumerate(steps_15x18):
        verdict = prog.evaluate_step(
            verbs=["click"],
            receipts=["click->dispatched_check_new_frame"],
            before_jpeg=before_j,
            after_jpeg=after_j,
            before_luma=luma,
            after_luma=luma,
            before_rgb=rgb,
            after_rgb=rgb,
            page_key=("SmallKeypad", "Main"),
            verified_pixel_change=True,
            click_points=[pt],
            click_frame_size=(1088, 704),
        )
        assert verdict.progressed is True, f"step {i} failed to progress: {verdict}"
        assert verdict.is_cycle is False, f"step {i} falsely flagged cycle: {verdict}"
        assert verdict.watchdog_hint == ""
        assert prog.consume_inspect_flag() is None

    # Case B: 1 -> 1 -> × -> 1 -> 1 -> = (display revisits both `1` and `11` once)
    j11 = b"calc_display_11"
    j11x = b"calc_display_11_mul"
    j121 = b"calc_display_121"
    prog_11 = TaskProgress()
    prog_11.seed_initial_state(j0, frame_luma=luma, frame_rgb=rgb, page_key=("SmallKeypad", "Main"))
    steps_11x11 = [
        ((300, 600), j0, j1),
        ((300, 600), j1, j11),
        ((600, 400), j11, j11x),
        ((300, 600), j11x, j1),
        ((300, 600), j1, j11),
        ((600, 700), j11, j121),
    ]
    for i, (pt, before_j, after_j) in enumerate(steps_11x11):
        verdict = prog_11.evaluate_step(
            verbs=["click"],
            receipts=["click->dispatched_check_new_frame"],
            before_jpeg=before_j,
            after_jpeg=after_j,
            before_luma=luma,
            after_luma=luma,
            before_rgb=rgb,
            after_rgb=rgb,
            page_key=("SmallKeypad", "Main"),
            verified_pixel_change=True,
            click_points=[pt],
            click_frame_size=(1088, 704),
        )
        assert verdict.progressed is True, f"11x11 step {i} failed: {verdict}"
        assert verdict.is_cycle is False
        assert prog_11.consume_inspect_flag() is None


def test_small_roi_single_clear_allowed_while_repeated_clear_loop_still_halts():
    """Fixing one typo (`0 -> 2 -> C -> 1 -> 5 -> × -> 1 -> 8 -> =`) must not bounce out of ROI,
    but repeating a clear loop back to initial state (`0 -> 2 -> C -> 3 -> C` or a 5-step clear loop)
    must still be caught by `page_revisit`."""
    luma, rgb = _flat_grid(60)
    j0 = b"state_0"
    j2 = b"state_2"
    j3 = b"state_3"
    j1 = b"state_1"
    j15 = b"state_15"
    j15x = b"state_15x"
    j18 = b"state_18"
    j270 = b"state_270"

    # Single mistake cleared once, then valid entry succeeds cleanly:
    prog = TaskProgress()
    prog.seed_initial_state(j0, frame_luma=luma, frame_rgb=rgb, page_key=("SmallKeypad", "Main"))
    seq = [
        ((350, 600), j0, j2),
        ((600, 300), j2, j0),  # single clear back to initial state -> allowed
        ((300, 600), j0, j1),
        ((400, 500), j1, j15),
        ((600, 400), j15, j15x),
        ((300, 600), j15x, j1),
        ((400, 400), j1, j18),
        ((600, 700), j18, j270),
    ]
    for i, (pt, before_j, after_j) in enumerate(seq):
        v = prog.evaluate_step(
            verbs=["click"],
            receipts=["click->dispatched_check_new_frame"],
            before_jpeg=before_j,
            after_jpeg=after_j,
            before_luma=luma,
            after_luma=luma,
            before_rgb=rgb,
            after_rgb=rgb,
            page_key=("SmallKeypad", "Main"),
            verified_pixel_change=True,
            click_points=[pt],
            click_frame_size=(1088, 704),
        )
        assert v.progressed and not v.is_cycle and not v.watchdog_hint, f"step {i}: {v}"
        assert prog.consume_inspect_flag() is None

    # Repeatedly clearing back to initial state (3rd total visit to j0) MUST trigger page_revisit:
    loop_prog = TaskProgress()
    loop_prog.seed_initial_state(j0, frame_luma=luma, frame_rgb=rgb, page_key=("SmallKeypad", "Main"))
    loop_seq = [
        ((350, 600), j0, j2),
        ((600, 300), j2, j0),  # 2nd visit to j0 (allowed)
        ((450, 600), j0, j3),
        ((600, 300), j3, j0),  # 3rd visit to j0 -> caught!
    ]
    verdicts = []
    for pt, before_j, after_j in loop_seq:
        verdicts.append(
            loop_prog.evaluate_step(
                verbs=["click"],
                receipts=["click->dispatched_check_new_frame"],
                before_jpeg=before_j,
                after_jpeg=after_j,
                before_luma=luma,
                after_luma=luma,
                before_rgb=rgb,
                after_rgb=rgb,
                page_key=("SmallKeypad", "Main"),
                verified_pixel_change=True,
                click_points=[pt],
                click_frame_size=(1088, 704),
            )
        )
    assert verdicts[1].progressed and not verdicts[1].is_cycle
    assert verdicts[-1].is_cycle and verdicts[-1].stall_reason == "page_revisit"
    assert loop_prog.consume_inspect_flag() == ("watchdog", None)

    # 5-step misclick-and-clear loop (period > 4, beyond click_cycle k<=4) triggers Watchdog and halts via page_revisit:
    long_loop = TaskProgress(stall_limit=5.0)
    long_loop.seed_initial_state(j0, frame_luma=luma, frame_rgb=rgb, page_key=("SmallKeypad", "Main"))
    five_step = [
        ((300, 600), j0, j1),
        ((400, 500), j1, j15),
        ((600, 400), j15, j15x),
        ((400, 400), j15x, j18),
        ((600, 300), j18, j0),
    ]
    watchdog_seen = False
    halted_v = None
    for pt, before_j, after_j in five_step * 4:
        v = long_loop.evaluate_step(
            verbs=["click"],
            receipts=["click->dispatched_check_new_frame"],
            before_jpeg=before_j,
            after_jpeg=after_j,
            before_luma=luma,
            after_luma=luma,
            before_rgb=rgb,
            after_rgb=rgb,
            page_key=("SmallKeypad", "Main"),
            verified_pixel_change=True,
            click_points=[pt],
            click_frame_size=(1088, 704),
        )
        if v.is_cycle and v.stall_reason == "page_revisit" and long_loop.consume_inspect_flag() == ("watchdog", None):
            watchdog_seen = True
        if v.should_halt:
            halted_v = v
            break
    assert watchdog_seen is True
    assert halted_v is not None and halted_v.should_halt and halted_v.halt_reason == "page_revisit"


def test_lossless_same_jpeg_distinct_small_actions_progress_while_cycles_still_catch():
    """When lossless diff_tiles confirms a tiny edit (`verified_pixel_change=True`) whose
    downscaled cruise JPEG is byte-identical to `before_jpeg`, distinct clicks/keys must
    not falsely trip `oscillation`/`page_revisit`, while real click/key loops still catch."""
    luma, rgb = _flat_grid(70)
    same_jpeg = b"identical_lossy_cruise_jpeg"

    # Distinct sequential clicks all producing identical lossy JPEG bytes:
    prog = TaskProgress()
    prog.seed_initial_state(same_jpeg, frame_luma=luma, frame_rgb=rgb, page_key=("SmallKeypad", "Main"))
    distinct_pts = [(300, 600), (400, 500), (600, 400), (300, 600), (400, 400), (600, 700)]
    for i, pt in enumerate(distinct_pts):
        v = prog.evaluate_step(
            verbs=["click"],
            receipts=["click->dispatched_check_new_frame"],
            before_jpeg=same_jpeg,
            after_jpeg=same_jpeg,
            before_luma=luma,
            after_luma=luma,
            before_rgb=rgb,
            after_rgb=rgb,
            page_key=("SmallKeypad", "Main"),
            verified_pixel_change=True,
            click_points=[pt],
            click_frame_size=(1088, 704),
        )
        assert v.progressed and not v.is_cycle and not v.watchdog_hint, f"step {i}: {v}"
        assert prog.consume_inspect_flag() is None

    # Real click loop (`A -> B -> A -> B -> A -> B`) on identical-JPEG frames STILL halts:
    click_loop = TaskProgress(stall_limit=5.0)
    click_loop.seed_initial_state(same_jpeg, frame_luma=luma, frame_rgb=rgb, page_key=("SmallKeypad", "Main"))
    verdict = None
    for pt in [(300, 600), (400, 600)] * 3:
        verdict = click_loop.evaluate_step(
            verbs=["click"],
            receipts=["click->dispatched_check_new_frame"],
            before_jpeg=same_jpeg,
            after_jpeg=same_jpeg,
            before_luma=luma,
            after_luma=luma,
            before_rgb=rgb,
            after_rgb=rgb,
            page_key=("SmallKeypad", "Main"),
            verified_pixel_change=True,
            click_points=[pt],
            click_frame_size=(1088, 704),
        )
        if verdict.should_halt:
            break
    assert verdict is not None and verdict.should_halt and verdict.halt_reason == "click_cycle"

    # Real repeated key spam on identical-JPEG frames STILL halts via repeat_action_loop:
    key_loop = TaskProgress(stall_limit=5.0)
    key_loop.seed_initial_state(same_jpeg, frame_luma=luma, frame_rgb=rgb, page_key=("SmallKeypad", "Main"))
    verdict = None
    for _ in range(8):
        verdict = key_loop.evaluate_step(
            verbs=["key"],
            receipts=["key->dispatched_check_new_frame"],
            action_signatures=["key:right"],
            before_jpeg=same_jpeg,
            after_jpeg=same_jpeg,
            before_luma=luma,
            after_luma=luma,
            before_rgb=rgb,
            after_rgb=rgb,
            page_key=("SmallKeypad", "Main"),
            verified_pixel_change=True,
        )
        if verdict.should_halt:
            break
    assert verdict is not None and verdict.should_halt and verdict.halt_reason == "repeat_action_loop"


def test_watchdog_recovery_trims_stale_click_trail_without_weakening_unrecovered_loops():
    """Breaking out of a Watchdog-flagged `click_cycle` by clicking a new button must trim
    pre-Watchdog trail entries so normal follow-up clicks do not bounce again in 2 steps,
    while ignoring Watchdog and continuing the loop must still halt promptly."""
    luma, rgb = _flat_grid(80)
    jpegs = [f"step_frame_{i}".encode() for i in range(20)]

    # Part A: `[A, A, A]` triggers Watchdog -> recovery click `B` -> follow-up `A -> B` must NOT false-bounce:
    prog = TaskProgress(stall_limit=5.0)
    prog.seed_initial_state(jpegs[0], frame_luma=luma, frame_rgb=rgb)
    pt_a, pt_b = (300, 600), (450, 500)
    idx = 0
    for _ in range(3):
        v = prog.evaluate_step(
            verbs=["click"],
            before_jpeg=jpegs[idx],
            after_jpeg=jpegs[idx + 1],
            before_luma=luma,
            after_luma=luma,
            before_rgb=rgb,
            after_rgb=rgb,
            verified_pixel_change=True,
            click_points=[pt_a],
            click_frame_size=(1088, 704),
        )
        idx += 1
    assert v.is_cycle and v.stall_reason == "click_cycle" and v.watchdog_hint
    assert prog.consume_inspect_flag() == ("watchdog", None)

    # Recovery click B breaks out -> progressed=True, stale pre-Watchdog [A, A, A] trimmed to [B]:
    v_rec = prog.evaluate_step(
        verbs=["click"],
        before_jpeg=jpegs[idx],
        after_jpeg=jpegs[idx + 1],
        before_luma=luma,
        after_luma=luma,
        before_rgb=rgb,
        after_rgb=rgb,
        verified_pixel_change=True,
        click_points=[pt_b],
        click_frame_size=(2048, 1332),
    )
    idx += 1
    assert v_rec.progressed and not v_rec.is_cycle and prog.stall_score == 0.0

    # Next 2 clicks `A`, `B` must NOT stitch pre-Watchdog `A` to form `[A, B, A, B]`:
    for pt in (pt_a, pt_b):
        v_next = prog.evaluate_step(
            verbs=["click"],
            before_jpeg=jpegs[idx],
            after_jpeg=jpegs[idx + 1],
            before_luma=luma,
            after_luma=luma,
            before_rgb=rgb,
            after_rgb=rgb,
            verified_pixel_change=True,
            click_points=[pt],
            click_frame_size=(1088, 704),
        )
        idx += 1
        assert v_next.progressed and not v_next.is_cycle and not v_next.watchdog_hint
        assert prog.consume_inspect_flag() is None

    # Part B: A genuine NEW post-recovery loop `[B, A, B, A]` IS caught on the next `A`:
    v_new_cycle = prog.evaluate_step(
        verbs=["click"],
        before_jpeg=jpegs[idx],
        after_jpeg=jpegs[idx + 1],
        before_luma=luma,
        after_luma=luma,
        before_rgb=rgb,
        after_rgb=rgb,
        verified_pixel_change=True,
        click_points=[pt_a],
        click_frame_size=(1088, 704),
    )
    assert v_new_cycle.is_cycle and v_new_cycle.stall_reason == "click_cycle"

    # Part C: Ignoring Watchdog on `A -> B -> A -> B -> A -> B` still halts at step 6:
    stuck = TaskProgress(stall_limit=5.0)
    stuck.seed_initial_state(jpegs[0], frame_luma=luma, frame_rgb=rgb)
    verdict = None
    for i, pt in enumerate([pt_a, pt_b] * 3):
        verdict = stuck.evaluate_step(
            verbs=["click"],
            before_jpeg=jpegs[i],
            after_jpeg=jpegs[i + 1],
            before_luma=luma,
            after_luma=luma,
            before_rgb=rgb,
            after_rgb=rgb,
            verified_pixel_change=True,
            click_points=[pt],
            click_frame_size=(1088, 704),
        )
        if verdict.should_halt:
            break
    assert verdict is not None and verdict.should_halt and verdict.halt_reason == "click_cycle"


def test_small_click_cycle_respects_physical_pixel_radius_on_high_res_displays():
    """Distinct adjacent controls >16px apart on 2048x1332 / 3840x2160 displays must not
    falsely merge into `k=1` `click_cycle`, while jitter <=16px on the same control still does."""
    luma, rgb = _flat_grid(90)
    jpegs = [f"hires_{i}".encode() for i in range(10)]

    # 3 distinct buttons spaced 8 norm units apart on 2048x1332 (span = 16 norm = 33px > 16px):
    prog_2k = TaskProgress()
    prog_2k.seed_initial_state(jpegs[0], frame_luma=luma, frame_rgb=rgb)
    for i, pt in enumerate([(500, 500), (508, 500), (516, 500)]):
        v = prog_2k.evaluate_step(
            verbs=["click"],
            before_jpeg=jpegs[i],
            after_jpeg=jpegs[i + 1],
            before_luma=luma,
            after_luma=luma,
            before_rgb=rgb,
            after_rgb=rgb,
            verified_pixel_change=True,
            click_points=[pt],
            click_frame_size=(2048, 1332),
        )
        assert v.progressed and not v.is_cycle, f"2K distinct button step {i}: {v}"

    # Exact 16px boundary on 2048x1332: 9 norm units = 18px > 16px (distinct), while 8 norm = 16px (same spot):
    prog_boundary = TaskProgress()
    prog_boundary.seed_initial_state(jpegs[0], frame_luma=luma, frame_rgb=rgb)
    for i, pt in enumerate([(500, 500), (509, 500), (500, 500)]):
        v = prog_boundary.evaluate_step(
            verbs=["click"],
            before_jpeg=jpegs[i],
            after_jpeg=jpegs[i + 1],
            before_luma=luma,
            after_luma=luma,
            before_rgb=rgb,
            after_rgb=rgb,
            verified_pixel_change=True,
            click_points=[pt],
            click_frame_size=(2048, 1332),
        )
        assert v.progressed and not v.is_cycle, f"2K >16px boundary step {i}: {v}"

    prog_inside = TaskProgress()
    prog_inside.seed_initial_state(jpegs[0], frame_luma=luma, frame_rgb=rgb)
    inside_verdicts = []
    for i, pt in enumerate([(500, 500), (508, 500), (500, 500)]):
        inside_verdicts.append(
            prog_inside.evaluate_step(
                verbs=["click"],
                before_jpeg=jpegs[i],
                after_jpeg=jpegs[i + 1],
                before_luma=luma,
                after_luma=luma,
                before_rgb=rgb,
                after_rgb=rgb,
                verified_pixel_change=True,
                click_points=[pt],
                click_frame_size=(2048, 1332),
            )
        )
    assert inside_verdicts[0].progressed and inside_verdicts[1].progressed
    assert inside_verdicts[2].is_cycle and inside_verdicts[2].stall_reason == "click_cycle"

    # 3 distinct dense buttons ~23px apart on 3840x2160 (6 norm units = 23px > 16px):
    prog_4k = TaskProgress()
    prog_4k.seed_initial_state(jpegs[0], frame_luma=luma, frame_rgb=rgb)
    for i, pt in enumerate([(500, 500), (506, 500), (512, 500)]):
        v = prog_4k.evaluate_step(
            verbs=["click"],
            before_jpeg=jpegs[i],
            after_jpeg=jpegs[i + 1],
            before_luma=luma,
            after_luma=luma,
            before_rgb=rgb,
            after_rgb=rgb,
            verified_pixel_change=True,
            click_points=[pt],
            click_frame_size=(3840, 2160),
        )
        assert v.progressed and not v.is_cycle, f"4K distinct button step {i}: {v}"

    # Same-button jitter <=16px across cruise (1088x704) & inspect (2048x1332) STILL triggers click_cycle:
    jitter = TaskProgress()
    jitter.seed_initial_state(jpegs[0], frame_luma=luma, frame_rgb=rgb)
    samples = [
        ((500, 500), (1088, 704)),
        ((504, 502), (2048, 1332)),
        ((502, 499), (1088, 704)),
    ]
    verdicts = []
    for i, (pt, sz) in enumerate(samples):
        verdicts.append(
            jitter.evaluate_step(
                verbs=["click"],
                before_jpeg=jpegs[i],
                after_jpeg=jpegs[i + 1],
                before_luma=luma,
                after_luma=luma,
                before_rgb=rgb,
                after_rgb=rgb,
                verified_pixel_change=True,
                click_points=[pt],
                click_frame_size=sz,
            )
        )
    assert verdicts[0].progressed and verdicts[1].progressed
    assert verdicts[2].is_cycle and verdicts[2].stall_reason == "click_cycle"

    # Incompatible aspect ratios (landscape -> portrait) are not falsely merged:
    aspect = TaskProgress()
    aspect.seed_initial_state(jpegs[0], frame_luma=luma, frame_rgb=rgb)
    for i, sz in enumerate([(1920, 1080), (600, 1200), (1920, 1080)]):
        v = aspect.evaluate_step(
            verbs=["click"],
            before_jpeg=jpegs[i],
            after_jpeg=jpegs[i + 1],
            before_luma=luma,
            after_luma=luma,
            before_rgb=rgb,
            after_rgb=rgb,
            verified_pixel_change=True,
            click_points=[(500, 500)],
            click_frame_size=sz,
        )
        assert v.progressed and not v.is_cycle


def test_small_keyboard_entry_allows_single_micro_revisit_while_catching_toggle_loop():
    """Sub-coarse (`<5` tiles) verified keyboard entry (`1 -> 5 -> * -> 1 -> 8 -> enter`)
    allows a single micro-display revisit, while repeating `1 -> backspace -> 1 -> backspace`
    back to initial state a 3rd time still triggers `page_revisit`."""
    luma, rgb = _flat_grid(100)
    j0, j1, j15, j15x, j18, j270 = (b"k0", b"k1", b"k15", b"k15x", b"k18", b"k270")

    prog = TaskProgress()
    prog.seed_initial_state(j0, frame_luma=luma, frame_rgb=rgb, page_key=("SmallKeypad", "Main"))
    key_steps = [
        ("key:1", j0, j1),
        ("key:5", j1, j15),
        ("key:multiply", j15, j15x),
        ("key:1", j15x, j1),
        ("key:8", j1, j18),
        ("key:return", j18, j270),
    ]
    for i, (sig, before_j, after_j) in enumerate(key_steps):
        v = prog.evaluate_step(
            verbs=["key"],
            receipts=["key->dispatched_check_new_frame"],
            action_signatures=[sig],
            before_jpeg=before_j,
            after_jpeg=after_j,
            before_luma=luma,
            after_luma=luma,
            before_rgb=rgb,
            after_rgb=rgb,
            page_key=("SmallKeypad", "Main"),
            verified_pixel_change=True,
        )
        assert v.progressed and not v.is_cycle and not v.watchdog_hint, f"key step {i}: {v}"

    # Repeatedly toggling back to initial state (`0 -> 1 -> bs -> 1 -> bs`) triggers page_revisit on 3rd visit to k0:
    toggle = TaskProgress()
    toggle.seed_initial_state(j0, frame_luma=luma, frame_rgb=rgb, page_key=("SmallKeypad", "Main"))
    toggle_steps = [
        ("key:1", j0, j1),
        ("key:backspace", j1, j0),  # 2nd visit to k0 (single typo fix)
        ("key:1", j0, j1),
        ("key:backspace", j1, j0),  # 3rd visit to k0 -> caught!
    ]
    verdicts = []
    for sig, before_j, after_j in toggle_steps:
        verdicts.append(
            toggle.evaluate_step(
                verbs=["key"],
                receipts=["key->dispatched_check_new_frame"],
                action_signatures=[sig],
                before_jpeg=before_j,
                after_jpeg=after_j,
                before_luma=luma,
                after_luma=luma,
                before_rgb=rgb,
                after_rgb=rgb,
                page_key=("SmallKeypad", "Main"),
                verified_pixel_change=True,
            )
        )
    assert verdicts[1].progressed and not verdicts[1].is_cycle
    assert verdicts[-1].is_cycle and verdicts[-1].stall_reason == "page_revisit"
    assert toggle.consume_inspect_flag() == ("watchdog", None)


def test_watchdog_cheese_loops_still_halt_after_one_shot_recovery_cap():
    """Review P1-1 regressions: bounded one-shot click_cycle recovery must never allow
    repeating Watchdog-cheese patterns (small-ROI or coarse) to evade `should_halt`."""
    luma, rgb = _flat_grid(110)

    # 1. Small-ROI period-4 `[A, A, A, B]` even with `// 16` cell-boundary jitter on A (303 vs 304):
    p1 = TaskProgress(stall_limit=5.0)
    p1.seed_initial_state(b"p1_0", frame_luma=luma, frame_rgb=rgb)
    pts_1 = [(303, 600), (304, 600), (303, 600), (500, 500)]
    halted = None
    for i in range(24):
        pt = pts_1[i % 4]
        v = p1.evaluate_step(
            verbs=["click"],
            before_jpeg=f"p1_{i}".encode(),
            after_jpeg=f"p1_{i + 1}".encode(),
            before_luma=luma,
            after_luma=luma,
            before_rgb=rgb,
            after_rgb=rgb,
            verified_pixel_change=True,
            click_points=[pt],
            click_frame_size=(1088, 704),
        )
        if v.should_halt:
            halted = v
            break
    assert halted is not None and halted.halt_reason in {"click_cycle", "action_cycle_loop"}

    # 2. Coarse non-small-ROI `[scroll(no_displacement) x 2, click C]` must still halt via action_cycle_loop:
    p2 = TaskProgress(stall_limit=5.0)
    grids = [bytes([(20 + (i * 23)) % 240] * TILE_GRID_LUMA_BYTES) for i in range(30)]
    p2.seed_initial_state(b"p2_0", frame_luma=grids[0])
    cur = 0
    halted = None
    for step in range(24):
        if step % 3 < 2:
            v = p2.evaluate_step(
                verbs=["scroll"],
                action_signatures=["scroll:0,1"],
                before_luma=grids[cur],
                after_luma=grids[cur],
            )
        else:
            nxt = cur + 1
            v = p2.evaluate_step(
                verbs=["click"],
                action_signatures=["click@20,20"],
                before_luma=grids[cur],
                after_luma=grids[nxt],
                click_points=[(320, 320)],
            )
            cur = nxt
        if v.should_halt:
            halted = v
            break
    assert halted is not None and halted.halt_reason == "action_cycle_loop"

    # 3. Small click cycle interleaved with animated wait `[A, B, A, B, wait(anim)]` must still halt:
    p3 = TaskProgress(stall_limit=5.0)
    p3.seed_initial_state(b"p3_0", frame_luma=grids[0])
    cur = 0
    halted = None
    for step in range(20):
        slot = step % 5
        if slot < 4:
            pt = (300, 600) if slot % 2 == 0 else (450, 600)
            v = p3.evaluate_step(
                verbs=["click"],
                before_jpeg=f"p3_{step}".encode(),
                after_jpeg=f"p3_{step + 1}".encode(),
                before_luma=grids[cur],
                after_luma=grids[cur],
                verified_pixel_change=True,
                click_points=[pt],
                click_frame_size=(1088, 704),
            )
        else:
            nxt = cur + 1
            v = p3.evaluate_step(
                verbs=["wait"],
                before_luma=grids[cur],
                after_luma=grids[nxt],
            )
            cur = nxt
        if v.should_halt:
            halted = v
            break
    assert halted is not None and halted.halt_reason in {"click_cycle", "action_cycle_loop"}

    # 4. Mixed `[A(small), B(no_prog), C(no_prog), D(no_prog)]` (non-click_cycle Watchdog) must still halt:
    p4 = TaskProgress(stall_limit=5.0)
    p4.seed_initial_state(b"p4_0", frame_luma=luma, frame_rgb=rgb)
    pts_4 = [(200, 500), (350, 500), (500, 500), (650, 500)]
    halted = None
    for step in range(20):
        slot = step % 4
        v = p4.evaluate_step(
            verbs=["click"],
            receipts=["click->dispatched_check_new_frame" if slot == 0 else "click->dispatched_no_visual_change"],
            before_jpeg=f"p4_{step}".encode(),
            after_jpeg=f"p4_{step + 1}".encode(),
            before_luma=luma,
            after_luma=luma,
            before_rgb=rgb,
            after_rgb=rgb,
            verified_pixel_change=(slot == 0),
            click_points=[pts_4[slot]],
            click_frame_size=(1088, 704),
        )
        if v.should_halt:
            halted = v
            break
    assert halted is not None and halted.halt_reason in {"click_cycle", "no_progress"}


def test_unobservable_jpeg_guard_never_disables_coarse_or_signatureless_loop_halting():
    """Review P1-2 regressions:
    1. 6-tile (<8%, coarse_changed=True) pure-click oscillation with `after_jpeg=None` and
       shifted clicks must still halt via `page_revisit`.
    2. Small-change loop without `click_points` or `action_signatures` (`trail_sig == ""`)
       and identical/missing JPEG must still halt via `page_revisit`."""
    l_a = bytearray([40] * TILE_GRID_LUMA_BYTES)
    r_a = bytearray([40] * TILE_GRID_RGB_BYTES)
    l_b = bytearray(l_a)
    r_b = bytearray(r_a)
    for idx in range(10, 16):  # 6 tiles (< 8% of 1024 -> localized_area_change=True, coarse_changed=True)
        l_b[idx] = 220
        r_b[idx * 3 : idx * 3 + 3] = bytes((220, 220, 220))
    la, ra, lb, rb = bytes(l_a), bytes(r_a), bytes(l_b), bytes(r_b)

    # Case 1: 6-tile click oscillation with after_jpeg=None and distinct shifted clicks:
    p1 = TaskProgress(stall_limit=5.0)
    p1.seed_initial_state(None, frame_luma=la, frame_rgb=ra, page_key=("SmallModal", "Main"))
    halted = None
    for i in range(12):
        before_l, before_r = (la, ra) if i % 2 == 0 else (lb, rb)
        after_l, after_r = (lb, rb) if i % 2 == 0 else (la, ra)
        v = p1.evaluate_step(
            verbs=["click"],
            receipts=["click->dispatched_check_new_frame"],
            before_luma=before_l,
            after_luma=after_l,
            before_rgb=before_r,
            after_rgb=after_r,
            page_key=("SmallModal", "Main"),
            verified_pixel_change=True,
            click_points=[(200 + i * 40, 500)],
            click_frame_size=(1088, 704),
        )
        if v.should_halt:
            halted = v
            break
    assert halted is not None and halted.halt_reason == "page_revisit"

    # Case 2: Signatureless small-change loop (`click_points=[]`, `action_signatures=[]`) with identical JPEG:
    p2 = TaskProgress(stall_limit=5.0)
    same_jpeg = b"same_small_frame"
    p2.seed_initial_state(same_jpeg, frame_luma=la, frame_rgb=ra, page_key=("SmallModal", "Main"))
    halted = None
    for _ in range(10):
        v = p2.evaluate_step(
            verbs=["key"],
            receipts=["key->dispatched_check_new_frame"],
            before_jpeg=same_jpeg,
            after_jpeg=same_jpeg,
            before_luma=la,
            after_luma=la,
            before_rgb=ra,
            after_rgb=ra,
            page_key=("SmallModal", "Main"),
            verified_pixel_change=True,
        )
        if v.should_halt:
            halted = v
            break
    assert halted is not None and halted.halt_reason == "page_revisit"
