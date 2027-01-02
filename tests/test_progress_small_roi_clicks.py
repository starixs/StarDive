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
        if i < 7:
            assert prog.consume_inspect_flag() is None, f"step {i}: unexpected inspect flag"
        else:
            # Step 8 reaches #1037's `DEFAULT_LOCALIZED_CLICK_WARN_STEPS = 8` 1-shot reflection
            # while still progressing (`stall_score == 0.0`, no cycle / no false page_revisit).
            assert v.stall_score == 0.0
            assert prog.consume_inspect_flag() == ("watchdog", None)
            hint = prog.next_hint(after_j, frame_luma=luma)
            assert "局部控件区" in hint or "改用键盘" in hint or "Watchdog" in hint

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


def test_same_zone_no_visual_change_clicks_fire_watchdog_by_hit4_and_halt_by_hit9():
    """Repeated `dispatched_no_visual_change` empty clicks in the same zone must NOT delay
    Watchdog until hit #14 / halt until hit #16: allow 1 post-inspect retry at hit #3, fire
    dedicated `same_zone_click` Watchdog (advising keyboard shortcuts / tighter inspect) at
    hit #4, allow legitimate <=8-click stepper controls, and hard-halt deterministically at hit #9."""
    from freefall.stardive.dsl import parse_dsl_line

    luma, rgb = _flat_grid(90)
    frame = b"static_modal_frame"
    prog = TaskProgress(stall_limit=5.0)
    prog.seed_initial_state(frame, frame_luma=luma, frame_rgb=rgb, page_key=("App", "Modal"))

    verdicts = []
    for _ in range(9):
        prog.observe_click(
            parse_dsl_line("click 500 500"),
            frame_jpeg=frame,
            frame_w=1088,
            frame_h=704,
            receipt="dispatched_no_visual_change",
            failed=False,
            after_jpeg=frame,
            frame_luma=luma,
            after_luma=luma,
            verified_pixel_change=False,
        )
        verdicts.append(
            prog.evaluate_step(
                verbs=["click"],
                receipts=["click->dispatched_no_visual_change"],
                before_jpeg=frame,
                after_jpeg=frame,
                before_luma=luma,
                after_luma=luma,
                before_rgb=rgb,
                after_rgb=rgb,
                page_key=("App", "Modal"),
                verified_pixel_change=False,
                click_points=[(500, 500)],
                click_frame_size=(1088, 704),
            )
        )

    assert verdicts[0].stall_reason == "no_progress" and verdicts[0].stall_score == 1.0
    assert verdicts[1].stall_reason == "same_zone_click" and verdicts[1].stall_score == 0.0
    assert verdicts[2].stall_reason == "same_zone_click" and verdicts[2].stall_score == 0.0
    assert verdicts[3].stall_reason == "same_zone_click"
    assert verdicts[3].stall_score == 3.0
    assert not verdicts[3].should_halt
    assert "快捷键" in verdicts[3].watchdog_hint and "inspect" in verdicts[3].watchdog_hint
    assert all(not v.should_halt for v in verdicts[:8])
    assert verdicts[8].should_halt is True
    assert verdicts[8].halt_reason == "same_zone_click"
    assert verdicts[8].stall_score == 5.0


def test_same_zone_click_with_prior_stall_debt_halts_cleanly_by_hit8():
    """When prior stall debt already exists (3.0), empty same-zone clicks must preserve that
    debt through hit #2/#3 and hard-halt by hit #8 instead of spinning past hit #12."""
    from freefall.stardive.dsl import parse_dsl_line

    luma, rgb = _flat_grid(95)
    frame = b"static_modal_debt"
    prog = TaskProgress(stall_limit=5.0)
    for _ in range(2):
        v = prog.evaluate_step(verbs=["click"], had_failure=True)
    assert v.stall_score == 3.0

    verdicts = []
    for _ in range(8):
        prog.observe_click(
            parse_dsl_line("click 500 500"),
            frame_jpeg=frame,
            frame_w=1088,
            frame_h=704,
            receipt="dispatched_no_visual_change",
            failed=False,
            after_jpeg=frame,
            frame_luma=luma,
            after_luma=luma,
        )
        verdicts.append(
            prog.evaluate_step(
                verbs=["click"],
                receipts=["click->dispatched_no_visual_change"],
                before_jpeg=frame,
                after_jpeg=frame,
                before_luma=luma,
                after_luma=luma,
                before_rgb=rgb,
                after_rgb=rgb,
                click_points=[(500, 500)],
                click_frame_size=(1088, 704),
            )
        )

    assert verdicts[1].stall_reason == "same_zone_click" and verdicts[1].stall_score == 3.0
    assert verdicts[2].stall_reason == "same_zone_click" and verdicts[2].stall_score == 3.0
    assert verdicts[7].should_halt is True and verdicts[7].halt_reason == "same_zone_click"


def test_verified_pixel_change_keypad_sequence_with_observe_click_never_trips_same_zone_watchdog():
    """Legitimate small-area multi-clicks (`1 -> 5 -> × -> 1 -> 8 -> =`) with `verified_pixel_change=True`
    clear `click_zones` on every hit and must never falsely trigger `same_zone_click` Watchdog."""
    from freefall.stardive.dsl import parse_dsl_line

    luma, rgb = _flat_grid(55)
    prog = TaskProgress(stall_limit=5.0)
    seq = [
        ((300, 600), b"k0", b"k1"),
        ((400, 500), b"k1", b"k15"),
        ((600, 400), b"k15", b"k15x"),
        ((300, 600), b"k15x", b"k1"),
        ((400, 400), b"k1", b"k18"),
        ((600, 700), b"k18", b"k270"),
    ]
    prog.seed_initial_state(b"k0", frame_luma=luma, frame_rgb=rgb, page_key=("Keypad", "Main"))
    for pt, before_j, after_j in seq:
        zone = prog.observe_click(
            parse_dsl_line(f"click {pt[0]} {pt[1]}"),
            frame_jpeg=before_j,
            frame_w=1088,
            frame_h=704,
            receipt="dispatched_check_new_frame",
            failed=False,
            after_jpeg=after_j,
            frame_luma=luma,
            after_luma=luma,
            verified_pixel_change=True,
        )
        assert zone is None and not prog.click_zones
        v = prog.evaluate_step(
            verbs=["click"],
            receipts=["click->dispatched_check_new_frame"],
            before_jpeg=before_j,
            after_jpeg=after_j,
            before_luma=luma,
            after_luma=luma,
            before_rgb=rgb,
            after_rgb=rgb,
            page_key=("Keypad", "Main"),
            verified_pixel_change=True,
            click_points=[pt],
            click_frame_size=(1088, 704),
        )
        assert v.progressed is True and not v.watchdog_hint and not v.should_halt


def test_same_zone_click_rearms_watchdog_after_intervening_note_and_skipped_hit4():
    """Review P1-1 regression: a standalone `note` after Hit #4 Watchdog (or `note+click` on Hit #4)
    resets `stall_score=0.0` while preserving `zone.hits >= 4`. The very next empty click must jump
    immediately back to `watchdog_threshold` and hard-halt within 5 more empty clicks."""
    from freefall.stardive.dsl import parse_dsl_line

    luma, rgb = _flat_grid(88)
    frame = b"static_note_frame"

    def _empty_click(prog: TaskProgress):
        prog.observe_click(
            parse_dsl_line("click 500 500"),
            frame_jpeg=frame,
            frame_w=1088,
            frame_h=704,
            receipt="dispatched_no_visual_change",
            failed=False,
            after_jpeg=frame,
            frame_luma=luma,
            after_luma=luma,
        )
        return prog.evaluate_step(
            verbs=["click"],
            receipts=["click->dispatched_no_visual_change"],
            before_jpeg=frame,
            after_jpeg=frame,
            before_luma=luma,
            after_luma=luma,
            before_rgb=rgb,
            after_rgb=rgb,
            click_points=[(500, 500)],
            click_frame_size=(1088, 704),
        )

    # Case A: Standalone `note` right after Hit #4 Watchdog.
    p_a = TaskProgress(stall_limit=5.0, watchdog_threshold=3.0)
    for _ in range(4):
        v = _empty_click(p_a)
    assert v.stall_score == 3.0 and v.watchdog_hint
    note_v = p_a.evaluate_step(verbs=["note"], novel_note_written=True)
    assert note_v.progressed and note_v.stall_score == 0.0
    # Hit #5 immediately re-fires Watchdog at 3.0, and Hit #10 hard-halts!
    v5 = _empty_click(p_a)
    assert v5.stall_score == 3.0 and v5.watchdog_hint and not v5.should_halt
    halted_at = None
    for hit in range(6, 12):
        vh = _empty_click(p_a)
        if vh.should_halt:
            halted_at = hit
            assert vh.halt_reason == "same_zone_click"
            break
    assert halted_at == 10

    # Case B: `note + click` skips Hit #4 `no_progress` -> Hit #5 must immediately fire Watchdog and halt at #10.
    p_b = TaskProgress(stall_limit=5.0, watchdog_threshold=3.0)
    for _ in range(3):
        _empty_click(p_b)
    p_b.observe_click(
        parse_dsl_line("click 500 500"),
        frame_jpeg=frame,
        frame_w=1088,
        frame_h=704,
        receipt="dispatched_no_visual_change",
        failed=False,
        after_jpeg=frame,
        frame_luma=luma,
        after_luma=luma,
    )
    skip_v = p_b.evaluate_step(
        verbs=["note", "click"],
        receipts=["note->ok", "click->dispatched_no_visual_change"],
        novel_note_written=True,
        before_jpeg=frame,
        after_jpeg=frame,
        before_luma=luma,
        after_luma=luma,
        before_rgb=rgb,
        after_rgb=rgb,
        click_points=[(500, 500)],
        click_frame_size=(1088, 704),
    )
    assert skip_v.progressed and skip_v.stall_score == 0.0
    v5_b = _empty_click(p_b)
    assert v5_b.stall_score == 3.0 and v5_b.watchdog_hint and not v5_b.should_halt
    halted_at = None
    for hit in range(6, 12):
        vh = _empty_click(p_b)
        if vh.should_halt:
            halted_at = hit
            assert vh.halt_reason == "same_zone_click"
            break
    assert halted_at == 10


def test_same_zone_click_custom_thresholds_precision_and_stepper_allowance():
    """Review P1-2 & P2-1 regressions: custom `(stall_limit, watchdog_threshold)` pairs must fire
    Watchdog at Hit #4 (when `0 < wd < limit`), preserve <=8-click stepper allowance, halt
    deterministically at Hit #9 without float undershoot, and keep rounded `stall_delta`."""
    from freefall.stardive.dsl import parse_dsl_line

    luma, rgb = _flat_grid(77)
    frame = b"static_custom_thresholds"

    def _run_sequence(limit: float, wd: float, *, hits: int = 9, bg_anim: bool = False):
        prog = TaskProgress(stall_limit=limit, watchdog_threshold=wd)
        alt_luma = bytes([180] * TILE_GRID_LUMA_BYTES)
        alt_rgb = bytes([180] * TILE_GRID_RGB_BYTES)
        verdicts = []
        for i in range(hits):
            after_j = b"static_custom_alt" if (bg_anim and i == 0) else frame
            after_l = alt_luma if (bg_anim and i == 0) else luma
            after_r = alt_rgb if (bg_anim and i == 0) else rgb
            prog.observe_click(
                parse_dsl_line("click 500 500"),
                frame_jpeg=frame,
                frame_w=1088,
                frame_h=704,
                receipt="dispatched_no_visual_change",
                failed=False,
                after_jpeg=frame,
                frame_luma=luma,
                after_luma=luma,
            )
            verdicts.append(
                prog.evaluate_step(
                    verbs=["click"],
                    receipts=["click->dispatched_no_visual_change"],
                    before_jpeg=frame,
                    after_jpeg=after_j,
                    before_luma=luma,
                    after_luma=after_l,
                    before_rgb=rgb,
                    after_rgb=after_r,
                    click_points=[(500, 500)],
                    click_frame_size=(1088, 704),
                )
            )
        return verdicts

    # Tight Watchdog/limit gaps & fine decimals: Watchdog fires at Hit #4, <=8 allowed, halts at Hit #9!
    for limit, wd, bg_anim in [
        (4.0, 3.0, False),
        (3.4, 3.0, False),
        (3.1, 3.05, False),
        (0.5, 0.2, True),
        (5.0, 2.33333, False),
        (5.0002, 3.0, False),
    ]:
        vs = _run_sequence(limit, wd, hits=9, bg_anim=bg_anim)
        assert vs[3].stall_score == wd, f"({limit}, {wd}): hit 4 score={vs[3].stall_score}"
        assert vs[3].watchdog_hint and not vs[3].should_halt, f"({limit}, {wd}): hit 4 should warn not halt"
        assert all(not v.should_halt for v in vs[:8]), f"({limit}, {wd}): halted early before hit 9"
        assert vs[8].should_halt and vs[8].halt_reason == "same_zone_click", f"({limit}, {wd}): missed hit 9 halt"

    # When `watchdog_threshold >= stall_limit`, <=8-click allowance is preserved and Hit #9 halts cleanly.
    for limit, wd in [(5.0, 5.0), (5.0, 6.0), (3.0, 3.0)]:
        vs = _run_sequence(limit, wd, hits=9)
        assert all(not v.should_halt for v in vs[:8]), f"({limit}, {wd}): halted early before hit 9"
        assert vs[8].should_halt and vs[8].halt_reason == "same_zone_click"

    # Prior debt 1.2 -> Hit #4 jump `stall_delta` is cleanly rounded (no `1.7999999999999998` noise).
    prog_round = TaskProgress(stall_limit=5.0, watchdog_threshold=3.0)
    prog_round.stall_score = 1.2
    for _ in range(4):
        prog_round.observe_click(
            parse_dsl_line("click 500 500"),
            frame_jpeg=frame,
            frame_w=1088,
            frame_h=704,
            receipt="dispatched_no_visual_change",
            failed=False,
            after_jpeg=frame,
            frame_luma=luma,
            after_luma=luma,
        )
        v = prog_round.evaluate_step(
            verbs=["click"],
            receipts=["click->dispatched_no_visual_change"],
            before_jpeg=frame,
            after_jpeg=frame,
            before_luma=luma,
            after_luma=luma,
            before_rgb=rgb,
            after_rgb=rgb,
            click_points=[(500, 500)],
            click_frame_size=(1088, 704),
        )
    assert v.stall_delta == 1.8 and v.stall_score == 3.0


def test_same_zone_click_watchdog_allows_refined_recovery_click_once_and_halts_repeat_cheese():
    """After Hit #4 `same_zone_click` Watchdog, obeying `inspect` and landing a refined click within
    16px (`verified_pixel_change=True`) must succeed once instead of falsely hard-halting on
    `click_cycle` or `repeat_action_loop`; repeating dead-zone misses + small change a 2nd time still halts."""
    from freefall.stardive.dsl import parse_dsl_line

    luma, rgb = _flat_grid(72)
    f0 = b"empty_frame_0"
    f1 = b"refined_ok_1"
    f2 = b"refined_ok_2"
    prog = TaskProgress(stall_limit=5.0, watchdog_threshold=3.0)
    sig = "click@31,31"

    # 4 empty misses at (500, 500) -> Hit #4 fires `same_zone_click` Watchdog (`stall_score=3.0`).
    for i in range(4):
        prog.observe_click(
            parse_dsl_line("click 500 500"),
            frame_jpeg=f0,
            frame_w=1088,
            frame_h=704,
            receipt="dispatched_no_visual_change",
            failed=False,
            after_jpeg=f0,
            frame_luma=luma,
            after_luma=luma,
        )
        v = prog.evaluate_step(
            verbs=["click"],
            receipts=["click->dispatched_no_visual_change"],
            action_signatures=[sig],
            before_jpeg=f0,
            after_jpeg=f0,
            before_luma=luma,
            after_luma=luma,
            before_rgb=rgb,
            after_rgb=rgb,
            click_points=[(500, 500)],
            click_frame_size=(1088, 704),
        )
        if i == 3:
            assert v.stall_score == 3.0 and v.watchdog_hint and not v.should_halt

    # Model obeys Watchdog: `inspect` then refines aim 6px to (506, 502) (same 16px bucket) and succeeds!
    v_obs = prog.evaluate_step(
        verbs=["inspect"],
        receipts=["inspect->scheduled_inspect"],
        is_pure_observe=True,
    )
    assert not v_obs.should_halt
    prog.observe_click(
        parse_dsl_line("click 506 502"),
        frame_jpeg=f0,
        frame_w=1088,
        frame_h=704,
        receipt="dispatched_check_new_frame",
        failed=False,
        after_jpeg=f1,
        frame_luma=luma,
        after_luma=luma,
    )
    v_ok = prog.evaluate_step(
        verbs=["click"],
        receipts=["click->dispatched_check_new_frame"],
        action_signatures=[sig],
        before_jpeg=f0,
        after_jpeg=f1,
        before_luma=luma,
        after_luma=luma,
        before_rgb=rgb,
        after_rgb=rgb,
        verified_pixel_change=True,
        click_points=[(506, 502)],
        click_frame_size=(1088, 704),
    )
    assert v_ok.progressed and not v_ok.is_cycle and not v_ok.should_halt and v_ok.stall_score == 0.0

    # A 2nd dead-zone cycle + refined click MUST NOT get another free pass (anti-cheese bound):
    for _ in range(4):
        prog.observe_click(
            parse_dsl_line("click 500 500"),
            frame_jpeg=f1,
            frame_w=1088,
            frame_h=704,
            receipt="dispatched_no_visual_change",
            failed=False,
            after_jpeg=f1,
            frame_luma=luma,
            after_luma=luma,
        )
        prog.evaluate_step(
            verbs=["click"],
            receipts=["click->dispatched_no_visual_change"],
            action_signatures=[sig],
            before_jpeg=f1,
            after_jpeg=f1,
            before_luma=luma,
            after_luma=luma,
            before_rgb=rgb,
            after_rgb=rgb,
            click_points=[(500, 500)],
            click_frame_size=(1088, 704),
        )
    v_cheese = prog.evaluate_step(
        verbs=["click"],
        receipts=["click->dispatched_check_new_frame"],
        action_signatures=[sig],
        before_jpeg=f1,
        after_jpeg=f2,
        before_luma=luma,
        after_luma=luma,
        before_rgb=rgb,
        after_rgb=rgb,
        verified_pixel_change=True,
        click_points=[(506, 502)],
        click_frame_size=(1088, 704),
    )
    assert v_cheese.should_halt


def test_case1_note_vfs_and_case3_page_change_clear_small_click_trail_and_localized_counter():
    """Standalone novel `note` / `vfs_patch` and `wait` with `page_changed=True` must clear
    `_small_click_trail` and `consecutive_localized_clicks` cleanly."""
    luma, rgb = _flat_grid(80)
    prog = TaskProgress()
    for i in range(3):
        prog.evaluate_step(
            verbs=["click"],
            receipts=["click->dispatched_check_new_frame"],
            before_jpeg=f"a{i}".encode(),
            after_jpeg=f"a{i + 1}".encode(),
            before_luma=luma,
            after_luma=luma,
            before_rgb=rgb,
            after_rgb=rgb,
            page_key=("AppA", "Main"),
            verified_pixel_change=True,
            click_points=[(500, 500)],
            click_frame_size=(1088, 704),
        )
    assert len(prog._small_click_trail) == 3 and prog.consecutive_localized_clicks == 3
    # Standalone novel note (Case 1) clears both trail and localized counter:
    assert prog.record_note_output("recorded partial subtotal") is True
    v_note = prog.evaluate_step(verbs=["note"], receipts=["note->note_in_session"], novel_note_written=True)
    assert v_note.progressed
    assert len(prog._small_click_trail) == 0 and prog.consecutive_localized_clicks == 0

    # Repopulate trail and verify Case 3 wait with `page_changed=True` clears both:
    prog.evaluate_step(
        verbs=["click"],
        receipts=["click->dispatched_check_new_frame"],
        before_jpeg=b"b0",
        after_jpeg=b"b1",
        before_luma=luma,
        after_luma=luma,
        before_rgb=rgb,
        after_rgb=rgb,
        page_key=("AppA", "Main"),
        verified_pixel_change=True,
        click_points=[(500, 500)],
        click_frame_size=(1088, 704),
    )
    assert len(prog._small_click_trail) == 1 and prog.consecutive_localized_clicks == 1
    v_wait = prog.evaluate_step(
        verbs=["wait"],
        receipts=["wait->waited"],
        before_jpeg=b"b1",
        after_jpeg=b"b2",
        before_luma=luma,
        after_luma=luma,
        before_rgb=rgb,
        after_rgb=rgb,
        page_key=("AppB", "Loaded"),
    )
    assert v_wait.progressed
    assert len(prog._small_click_trail) == 0 and prog.consecutive_localized_clicks == 0


def test_2d_localized_progress_abstraction_across_10_diverse_scenarios():
    """Verify the 2D (Spatial Click Novelty x Persistent State Expansion) abstraction across
    10 diverse realistic PIL-rendered scenarios to guarantee zero overfitting:
      - Genuine multi-point persistent progress (Gomoku 35 moves, 24 checkboxes, 25 canvas nodes,
        20 chess piece moves) NEVER falsely triggers `localized_click_thrash`.
      - Non-expanding / repetitive local thrashing (18-row transient highlight wandering,
        fixed-display calculator hammering, same-button stepper bar growth, non-periodic 4-box
        toggling, top-bar clock jitter + transient toast, occupied-stone zero-change clicks)
        ALL continue to trigger Watchdog / halt cleanly.
    """
    from io import BytesIO

    from PIL import Image, ImageDraw

    from freefall.stardive.vision import TileDiffDetector

    _det = TileDiffDetector()

    def _encode_and_grids(im: Image.Image) -> tuple[bytes, bytes, bytes]:
        buf = BytesIO()
        im.save(buf, format="JPEG", quality=80)
        jpeg = buf.getvalue()
        return jpeg, _det._luma_grid(jpeg), _det._rgb_grid(jpeg)

    def _step(
        prog: TaskProgress,
        prev: tuple[bytes, bytes, bytes],
        nxt: tuple[bytes, bytes, bytes],
        pt: tuple[int, int],
        *,
        page_key: tuple[str, str],
        receipt: str = "click->dispatched_check_new_frame",
        verified_pixel_change: bool = True,
    ):
        return prog.evaluate_step(
            verbs=["click"],
            receipts=[receipt],
            before_jpeg=prev[0],
            after_jpeg=nxt[0],
            before_luma=prev[1],
            after_luma=nxt[1],
            before_rgb=prev[2],
            after_rgb=nxt[2],
            page_key=page_key,
            verified_pixel_change=verified_pixel_change,
            click_points=[pt],
            click_frame_size=(1024, 640),
        )

    # --- 1. Gomoku 35-move match (sparse early + dense mid/late game) -> MUST progress 35/35! ---
    board_img = Image.new("RGB", (1024, 640), (218, 178, 114))
    draw = ImageDraw.Draw(board_img)
    for g in range(15):
        gx = 240 + g * 38
        gy = 60 + g * 38
        draw.line([(gx, 60), (gx, 60 + 14 * 38)], fill=(60, 45, 25), width=2)
        draw.line([(240, gy), (240 + 14 * 38, gy)], fill=(60, 45, 25), width=2)
    prog_go = TaskProgress(stall_limit=5.0)
    prev = _encode_and_grids(board_img)
    prog_go.seed_initial_state(prev[0], frame_luma=prev[1], frame_rgb=prev[2], page_key=("Gomoku", "Board"))
    # Generate 35 spiral/grid pairs (black player stone + AI white counter-stone).
    coords = [(r, c) for r in range(1, 14) for c in range(1, 14)]
    for move in range(35):
        r1, c1 = coords[move * 2]
        r2, c2 = coords[move * 2 + 1]
        x1, y1 = 240 + c1 * 38, 60 + r1 * 38
        x2, y2 = 240 + c2 * 38, 60 + r2 * 38
        draw.ellipse([x1 - 15, y1 - 15, x1 + 15, y1 + 15], fill=(18, 18, 22))
        draw.ellipse([x2 - 15, y2 - 15, x2 + 15, y2 + 15], fill=(246, 246, 248), outline=(40, 40, 40))
        nxt = _encode_and_grids(board_img)
        pt_norm = (round(x1 * 1000 / 1024), round(y1 * 1000 / 640))
        v = _step(prog_go, prev, nxt, pt_norm, page_key=("Gomoku", "Board"))
        assert v.progressed and not v.should_halt, f"Gomoku move {move + 1} falsely stalled: {v}"
        prev = nxt

    # --- 2. 24-item multi-column checklist (small 14x14px checkboxes) -> MUST progress 24/24! ---
    chk_img = Image.new("RGB", (1024, 640), (248, 250, 252))
    draw = ImageDraw.Draw(chk_img)
    boxes = [(120 + (i // 12) * 420, 70 + (i % 12) * 44) for i in range(24)]
    for bx, by in boxes:
        draw.rectangle([bx, by, bx + 16, by + 16], outline=(120, 130, 145), width=2)
    prog_chk = TaskProgress(stall_limit=5.0)
    prev = _encode_and_grids(chk_img)
    prog_chk.seed_initial_state(prev[0], frame_luma=prev[1], frame_rgb=prev[2], page_key=("FormApp", "Checklist"))
    for i, (bx, by) in enumerate(boxes):
        draw.rectangle([bx + 1, by + 1, bx + 15, by + 15], fill=(29, 78, 216))
        nxt = _encode_and_grids(chk_img)
        pt_norm = (round((bx + 8) * 1000 / 1024), round((by + 8) * 1000 / 640))
        v = _step(prog_chk, prev, nxt, pt_norm, page_key=("FormApp", "Checklist"))
        assert v.progressed and not v.should_halt, f"Checklist item {i + 1} falsely stalled: {v}"
        prev = nxt

    # --- 3. Diagram canvas placing 25 distinct nodes -> MUST progress 25/25! ---
    cvs_img = Image.new("RGB", (1024, 640), (255, 255, 255))
    draw = ImageDraw.Draw(cvs_img)
    prog_cvs = TaskProgress(stall_limit=5.0)
    prev = _encode_and_grids(cvs_img)
    prog_cvs.seed_initial_state(prev[0], frame_luma=prev[1], frame_rgb=prev[2], page_key=("Canvas", "Diagram"))
    for i in range(25):
        cx = 110 + (i % 5) * 190
        cy = 90 + (i // 5) * 110
        draw.rounded_rectangle(
            [cx - 28, cy - 16, cx + 28, cy + 16], radius=6, fill=(56, 189, 248), outline=(14, 116, 144)
        )
        nxt = _encode_and_grids(cvs_img)
        pt_norm = (round(cx * 1000 / 1024), round(cy * 1000 / 640))
        v = _step(prog_cvs, prev, nxt, pt_norm, page_key=("Canvas", "Diagram"))
        assert v.progressed and not v.should_halt, f"Canvas node {i + 1} falsely stalled: {v}"
        prev = nxt

    # --- 4. Chess/Checkers piece relocation (source clears, dest fills) -> MUST progress 20/20! ---
    ch_img = Image.new("RGB", (1024, 640), (235, 236, 208))
    draw = ImageDraw.Draw(ch_img)
    # Initial pieces on rows 0..1 and 6..7 of an 8x8 board (cell 64px)
    pieces = [(r, c) for r in (0, 1, 6, 7) for c in range(8)]
    for r, c in pieces:
        px, py = 256 + c * 64 + 32, 64 + r * 64 + 32
        col = (30, 30, 35) if r < 2 else (190, 40, 40)
        draw.ellipse([px - 20, py - 20, px + 20, py + 20], fill=col)
    prog_ch = TaskProgress(stall_limit=5.0)
    prev = _encode_and_grids(ch_img)
    prog_ch.seed_initial_state(prev[0], frame_luma=prev[1], frame_rgb=prev[2], page_key=("Chess", "Match"))
    for mv in range(20):
        src_r, src_c = (1 if mv % 2 == 0 else 6), (mv // 2) % 8
        dst_r, dst_c = (2 + (mv // 16) if mv % 2 == 0 else 5 - (mv // 16)), (mv // 2) % 8
        if mv >= 16:
            src_r = 2 if mv % 2 == 0 else 5
            dst_r = 3 if mv % 2 == 0 else 4
        sx, sy = 256 + src_c * 64 + 32, 64 + src_r * 64 + 32
        dx, dy = 256 + dst_c * 64 + 32, 64 + dst_r * 64 + 32
        draw.rectangle([sx - 24, sy - 24, sx + 24, sy + 24], fill=(235, 236, 208))
        col = (30, 30, 35) if mv % 2 == 0 else (190, 40, 40)
        draw.ellipse([dx - 20, dy - 20, dx + 20, dy + 20], fill=col)
        nxt = _encode_and_grids(ch_img)
        pt_norm = (round(dx * 1000 / 1024), round(dy * 1000 / 640))
        v = _step(prog_ch, prev, nxt, pt_norm, page_key=("Chess", "Match"))
        assert v.progressed and not v.should_halt, f"Chess move {mv + 1} falsely stalled: {v}"
        prev = nxt

    # --- 5. NEGATIVE: Transient list-highlight wandering (Row 1 -> Row 18, no persistent change!) -> MUST HALT! ---
    list_base = Image.new("RGB", (1024, 640), (250, 250, 252))
    prog_list = TaskProgress(stall_limit=5.0)
    prev = _encode_and_grids(list_base)
    prog_list.seed_initial_state(prev[0], frame_luma=prev[1], frame_rgb=prev[2], page_key=("ListApp", "Items"))
    halted_list = None
    for i in range(22):
        im = list_base.copy()
        ry = 70 + (i % 11) * 44
        rx = 120 + (i // 11) * 420
        ImageDraw.Draw(im).rectangle([rx, ry, rx + 220, ry + 26], fill=(59, 130, 246))
        nxt = _encode_and_grids(im)
        pt_norm = (round((rx + 80) * 1000 / 1024), round((ry + 13) * 1000 / 640))
        v = _step(prog_list, prev, nxt, pt_norm, page_key=("ListApp", "Items"))
        prev = nxt
        if v.should_halt:
            halted_list = v
            break
    assert halted_list is not None and halted_list.halt_reason == "localized_click_thrash", halted_list

    # --- 6. NEGATIVE: Fixed-display calculator blind hammering (distinct keys, fixed display box) -> MUST HALT! ---
    calc_base = Image.new("RGB", (1024, 640), (42, 44, 50))
    prog_calc = TaskProgress(stall_limit=5.0)
    prev = _encode_and_grids(calc_base)
    prog_calc.seed_initial_state(prev[0], frame_luma=prev[1], frame_rgb=prev[2], page_key=("Calc", "Main"))
    halted_calc = None
    for i in range(24):
        im = calc_base.copy()
        # Display stays strictly inside the same compact 1-line region [400, 140, 520, 170]
        ImageDraw.Draw(im).rectangle([400, 140, 520, 170], fill=(220, (140 + i * 19) % 255, (90 + i * 31) % 255))
        nxt = _encode_and_grids(im)
        kx = 380 + (i % 5) * 48
        ky = 220 + ((i // 5) % 4) * 52
        pt_norm = (round(kx * 1000 / 1024), round(ky * 1000 / 640))
        v = _step(prog_calc, prev, nxt, pt_norm, page_key=("Calc", "Main"))
        prev = nxt
        if v.should_halt:
            halted_calc = v
            break
    assert halted_calc is not None and halted_calc.should_halt, halted_calc

    # --- 7. NEGATIVE: Same-button stepper hammering even while a bar visually expands -> MUST HALT! ---
    bar_img = Image.new("RGB", (1024, 640), (36, 38, 44))
    bar_draw = ImageDraw.Draw(bar_img)
    prog_bar = TaskProgress(stall_limit=5.0)
    prev = _encode_and_grids(bar_img)
    prog_bar.seed_initial_state(prev[0], frame_luma=prev[1], frame_rgb=prev[2], page_key=("Stepper", "Main"))
    halted_bar = None
    for i in range(18):
        bar_draw.rectangle([100 + i * 36, 200, 134 + i * 36, 232], fill=(34, 197, 94))
        nxt = _encode_and_grids(bar_img)
        v = _step(prog_bar, prev, nxt, (500, 500), page_key=("Stepper", "Main"))
        prev = nxt
        if v.should_halt:
            halted_bar = v
            break
    assert halted_bar is not None and halted_bar.should_halt, halted_bar

    # --- 8. NEGATIVE: Non-periodic 4-checkbox toggle thrashing -> MUST HALT! ---
    tog_base = Image.new("RGB", (1024, 640), (245, 245, 248))
    prog_tog = TaskProgress(stall_limit=5.0)
    prev = _encode_and_grids(tog_base)
    prog_tog.seed_initial_state(prev[0], frame_luma=prev[1], frame_rgb=prev[2], page_key=("Toggle", "Prefs"))
    tog_pts = [(200, 200), (200, 280), (200, 360), (200, 440)]
    order = [0, 1, 2, 3, 1, 0, 3, 2, 0, 2, 1, 3, 2, 0, 3, 1, 1, 2, 0, 3, 3, 1]
    states = [False, False, False, False]
    halted_tog = None
    for idx in order:
        states[idx] = not states[idx]
        im = tog_base.copy()
        dr = ImageDraw.Draw(im)
        for j, on in enumerate(states):
            if on:
                tx, ty = tog_pts[j]
                dr.rectangle([tx, ty, tx + 22, ty + 22], fill=(37, 99, 235))
        nxt = _encode_and_grids(im)
        tx, ty = tog_pts[idx]
        v = _step(prog_tog, prev, nxt, (round(tx * 1000 / 1024), round(ty * 1000 / 640)), page_key=("Toggle", "Prefs"))
        prev = nxt
        if v.should_halt:
            halted_tog = v
            break
    assert halted_tog is not None and halted_tog.should_halt, halted_tog

    # --- 9. NEGATIVE: Top-bar clock jitter + transient toast wandering -> MUST HALT! ---
    clk_base = Image.new("RGB", (1024, 640), (240, 242, 246))
    prog_clk = TaskProgress(stall_limit=5.0)
    prev = _encode_and_grids(clk_base)
    prog_clk.seed_initial_state(prev[0], frame_luma=prev[1], frame_rgb=prev[2], page_key=("ClockApp", "Main"))
    halted_clk = None
    for i in range(22):
        im = clk_base.copy()
        dr = ImageDraw.Draw(im)
        # Top-right menu bar clock ticks across top corner (row 0, cols 28..31 -> x in [896..1024], y in [0..20])
        dr.rectangle([900, 0, 900 + min(120, (i + 1) * 6), 18], fill=(20, 20, 25))
        # Fixed transient toast at bottom
        dr.rectangle([420, 560, 520, 588], fill=(30, (60 + i * 23) % 255, 80))
        nxt = _encode_and_grids(im)
        pt_norm = (150 + (i % 7) * 110, 220 + (i // 7) * 120)
        v = _step(prog_clk, prev, nxt, pt_norm, page_key=("ClockApp", "Main"))
        prev = nxt
        if v.should_halt:
            halted_clk = v
            break
    assert halted_clk is not None and halted_clk.should_halt, halted_clk

    # --- 10. NEGATIVE: Clicking occupied Gomoku stones (zero visual change) -> MUST HALT promptly! ---
    prog_dead = TaskProgress(stall_limit=5.0)
    prev = _encode_and_grids(board_img)
    prog_dead.seed_initial_state(prev[0], frame_luma=prev[1], frame_rgb=prev[2], page_key=("Gomoku", "Board"))
    halted_dead = None
    for i in range(8):
        v = _step(
            prog_dead,
            prev,
            prev,
            (300 + i * 60, 300 + (i % 3) * 60),
            page_key=("Gomoku", "Board"),
            receipt="click->dispatched_no_visual_change",
            verified_pixel_change=False,
        )
        if v.should_halt:
            halted_dead = v
            break
    assert halted_dead is not None and halted_dead.should_halt and halted_dead.halt_reason == "no_progress"
