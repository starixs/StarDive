//! Cross-platform `32x32` privacy-masked tile grid downsampler, fine-grained change
//! detector (Plan A: pure Rust CPU), and Gate 3 `64x64` ROI patch mutation guard.
//!
//! Pixel & tile semantics align 1:1 with macOS `MetalTileDiffer` (PR #434) and
//! Python `src/freefall/stardive/vision.py`:
//! - Exact `32x32` RGB grid (`3072` raw bytes, `4096`-char Base64) + BT.601 luma
//!   `(r * 299 + g * 587 + b * 114 + 500) / 1000`.
//! - Coarse tile thresholds: luma delta >= 12, RGB max-channel delta >= 12.
//! - Fine-grained per-tile `max_delta` & `changed_pixels` against the committed
//!   baseline frame so tiny UI updates (calculator digits, checkboxes) are never
//!   washed out by a `32x32` tile mean.

/// Fixed StarDive tile grid columns (aligned with `vision.py` & `MetalTileDiff.swift`).
pub const TILE_GRID_COLS: usize = 32;
/// Fixed StarDive tile grid rows.
pub const TILE_GRID_ROWS: usize = 32;
/// Total tiles (`32 * 32 = 1024`).
pub const TILE_GRID_TILES: usize = TILE_GRID_COLS * TILE_GRID_ROWS;
/// Tightly packed RGB payload size (`1024 * 3 = 3072` bytes).
pub const TILE_GRID_RGB_BYTES: usize = TILE_GRID_TILES * 3;
/// Tightly packed BT.601 luma size (`1024` bytes).
pub const TILE_GRID_LUMA_BYTES: usize = TILE_GRID_TILES;

pub const DEFAULT_LUMA_THRESHOLD: u8 = 12;
pub const DEFAULT_RGB_THRESHOLD: u8 = 12;
/// Per-pixel channel delta counted toward fine-grained small-change detection.
pub const FINE_PIXEL_DELTA_THRESHOLD: u8 = 12;
/// Minimum per-tile peak pixel delta to flag a small UI change (e.g. calculator digit).
pub const FINE_TILE_MAX_DELTA_THRESHOLD: u8 = 24;
/// Minimum changed pixels inside a tile to avoid 1-2px subpixel/cursor noise.
pub const FINE_TILE_MIN_PIXELS: u32 = 4;
/// Maximum number of sparse fine-changed tile entries sent over the wire per frame.
pub const MAX_DIFF_TILES: usize = 32;
/// Protocol cap on per-tile changed bounding-box span width/height.
const MAX_DIFF_TILE_SPAN: u32 = 16_384;
/// StarDive cruise frame ViT tile side length in pixels (`vision.py::TILE_SIZE`).
pub const TILE_SIZE: u32 = 32;
/// StarDive cruise frame ViT token budget (`vision.py::CRUISE_TOKEN_BUDGET`).
pub const CRUISE_TOKEN_BUDGET: u32 = 768;
/// Minimum area ratio below which tiny surfaces are gently lifted up to 1.5x (`vision.py::MIN_LIFT_RATIO`).
pub const CRUISE_MIN_LIFT_RATIO: f64 = 0.41;
/// Protocol full-screen inspect long-edge cap (`vision.py::INSPECT_CAPTURE_MAX_EDGE`).
pub const INSPECT_CAPTURE_MAX_EDGE: u32 = 2048;

/// Compute `(width, height)` aligned to `tile_size` within `budget_tokens`.
///
/// Mirrors `src/freefall/stardive/vision.py::compute_tile_dimensions` and macOS
/// `app/Sources/FreefallCore/Mapping.swift::Mapping.alignedFrameSize` 1:1,
/// including ties-to-even (`round_ties_even`) rounding so client-encoded cruise
/// JPEGs pass through Brain's `passthrough_jpeg` with zero decode/re-encode.
pub fn aligned_frame_size(src_w: u32, src_h: u32, budget_tokens: u32, tile_size: u32) -> (u32, u32) {
    if budget_tokens == 0 || tile_size == 0 {
        return (src_w.max(1), src_h.max(1));
    }
    let tile = f64::from(tile_size);
    let w = f64::from(src_w.max(tile_size));
    let h = f64::from(src_h.max(tile_size));
    let pixels = w * h;
    let target = f64::from(budget_tokens) * tile * tile;
    let minimum = target * (CRUISE_MIN_LIFT_RATIO * CRUISE_MIN_LIFT_RATIO);
    let factor = if pixels > target {
        (target / pixels).sqrt()
    } else if pixels < minimum {
        1.5_f64.min((minimum / pixels).sqrt())
    } else {
        1.0
    };

    let cols = (w * factor) / tile;
    let rows = (h * factor) / tile;
    let src_ar = w / h;
    let ideal = ((cols * rows).round_ties_even().max(1.0) as u32).min(budget_tokens);
    let min_tiles = ((f64::from(ideal) * 0.88).floor() as u32).max(1);
    let c_lo = (cols.floor() as i64 - 3).clamp(1, i64::from(u32::MAX)) as u32;
    let c_hi = (cols.ceil() as i64 + 2).clamp(1, i64::from(u32::MAX)) as u32;
    let r_lo = (rows.floor() as i64 - 3).clamp(1, i64::from(u32::MAX)) as u32;
    let r_hi = (rows.ceil() as i64 + 2).clamp(1, i64::from(u32::MAX)) as u32;

    let mut best: Option<(f64, u32, u32, u32)> = None;
    for c in c_lo..=c_hi {
        for r in r_lo..=r_hi {
            let Some(tiles) = c.checked_mul(r) else {
                continue;
            };
            if tiles > budget_tokens || tiles < min_tiles {
                continue;
            }
            let distort = ((f64::from(c) / f64::from(r)) / src_ar - 1.0).abs();
            let better = match best {
                None => true,
                Some((b_dist, b_tiles, b_c, b_r)) => distort
                    .total_cmp(&b_dist)
                    .then_with(|| b_tiles.cmp(&tiles))
                    .then_with(|| c.cmp(&b_c))
                    .then_with(|| r.cmp(&b_r))
                    .is_lt(),
            };
            if better {
                best = Some((distort, tiles, c, r));
            }
        }
    }
    if let Some((_, _, c, r)) = best {
        return (c.saturating_mul(tile_size), r.saturating_mul(tile_size));
    }

    let mut c = cols.round_ties_even().max(1.0) as u32;
    let mut r = rows.round_ties_even().max(1.0) as u32;
    // Strict O(1) reduction (<= 2 iterations) bit-for-bit identical to
    // decrementing the larger axis by 1 until `c * r <= budget_tokens`.
    while u64::from(c) * u64::from(r) > u64::from(budget_tokens) {
        if c > r {
            c = (budget_tokens / r).max(r);
        } else if r > c {
            r = (budget_tokens / c).max(c);
        } else {
            let s = budget_tokens.isqrt().max(1);
            if u64::from(s) * u64::from(s.saturating_add(1)) <= u64::from(budget_tokens) && s < c {
                c = s;
                r = s + 1;
            } else {
                c = s;
                r = s;
            }
        }
    }
    (c.saturating_mul(tile_size), r.saturating_mul(tile_size))
}

/// StarDive default 32x32-aligned cruise resolution (`CRUISE_TOKEN_BUDGET = 768`).
pub fn aligned_cruise_size(src_w: u32, src_h: u32) -> (u32, u32) {
    aligned_frame_size(src_w, src_h, CRUISE_TOKEN_BUDGET, TILE_SIZE)
}

/// True when `(w1, h1)` and `(w2, h2)` can represent the same shared surface
/// across either proportional scaling (`same_scaled_surface`, 1-pixel rounding
/// tolerance) or StarDive `32x32` tile-aligned cruise vs full-res inspect
/// scaling (`same_tiled_surface`, matching `src/freefall/stardive/vision.py`).
pub fn matches_capture_sizes(w1: u32, h1: u32, w2: u32, h2: u32) -> bool {
    if w1 == 0 || h1 == 0 || w2 == 0 || h2 == 0 {
        return false;
    }
    let cross_diff = (u64::from(w1) * u64::from(h2)).abs_diff(u64::from(w2) * u64::from(h1));
    let max_dim = u64::from(w1.max(w2).max(h1).max(h2));
    if cross_diff <= max_dim {
        return true;
    }
    for ((w, h), (cw, ch)) in [((w1, h1), (w2, h2)), ((w2, h2), (w1, h1))] {
        if cw % TILE_SIZE != 0 || ch % TILE_SIZE != 0 {
            continue;
        }
        if aligned_cruise_size(w, h) == (cw, ch) {
            return true;
        }
        if w.max(h) == INSPECT_CAPTURE_MAX_EDGE {
            for delta in [-1i64, 1i64] {
                let (cand_w, cand_h) = if w > h {
                    (u64::from(w) * 2, (i64::from(h) * 2 + delta).max(1) as u64)
                } else {
                    ((i64::from(w) * 2 + delta).max(1) as u64, u64::from(h) * 2)
                };
                if let (Ok(uw), Ok(uh)) = (u32::try_from(cand_w), u32::try_from(cand_h))
                    && aligned_cruise_size(uw, uh) == (cw, ch)
                {
                    return true;
                }
            }
        }
    }
    false
}

/// Deterministically sort sparse `diff_tiles` by `(changed_px DESC, max_delta DESC, tile_idx ASC)`
/// and truncate to `MAX_DIFF_TILES`, returning `true` if more than `MAX_DIFF_TILES` tiles changed.
pub fn finalize_diff_tiles(raw: &mut Vec<[u32; 5]>) -> bool {
    raw.sort_unstable_by(|a, b| {
        b[1].cmp(&a[1])
            .then_with(|| b[2].cmp(&a[2]))
            .then_with(|| a[0].cmp(&b[0]))
    });
    let overflow = raw.len() > MAX_DIFF_TILES;
    if overflow {
        raw.truncate(MAX_DIFF_TILES);
    }
    overflow
}

/// Half-open pixel rectangle `[x0, x1) x [y0, y1)` in top-left frame pixel space.
#[repr(C)]
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct TilePixelRect {
    pub x0: i32,
    pub y0: i32,
    pub x1: i32,
    pub y1: i32,
}

impl TilePixelRect {
    pub const fn new(x0: i32, y0: i32, x1: i32, y1: i32) -> Self {
        Self { x0, y0, x1, y1 }
    }

    #[inline]
    pub const fn contains(&self, x: i32, y: i32) -> bool {
        x >= self.x0 && x < self.x1 && y >= self.y0 && y < self.y1
    }

    pub fn from_xywh(rect: [i32; 4], width: u32, height: u32) -> Option<Self> {
        let w = width as i32;
        let h = height as i32;
        let x0 = rect[0].clamp(0, w);
        let y0 = rect[1].clamp(0, h);
        let x1 = rect[0].saturating_add(rect[2]).clamp(0, w);
        let y1 = rect[1].saturating_add(rect[3]).clamp(0, h);
        (x1 > x0 && y1 > y0).then_some(Self { x0, y0, x1, y1 })
    }
}

/// Which backend computed a [`TileDiffSummary`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TileDiffBackendKind {
    Cpu,
    D3d11Gpu,
}

impl TileDiffBackendKind {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Cpu => "cpu",
            Self::D3d11Gpu => "gpu",
        }
    }
}

/// Output of one privacy-masked `32x32` tile reduction + coarse & fine frame diff pass.
#[derive(Debug, Clone, PartialEq)]
pub struct TileDiffSummary {
    /// Tightly packed `32x32` RGB bytes (`3072` bytes).
    pub rgb: Vec<u8>,
    /// BT.601 luma bytes (`1024` bytes), matching Pillow `convert("L")` and Swift Metal.
    pub luma: Vec<u8>,
    /// Per-tile peak pixel channel delta (`1024` bytes) against committed baseline.
    pub tile_max_delta: Vec<u8>,
    /// Fraction of `32x32` luma tiles differing by >= `DEFAULT_LUMA_THRESHOLD` (`0.0..=1.0`).
    pub luma_change_ratio: f64,
    /// Fraction of `32x32` RGB tiles with max channel delta >= `DEFAULT_RGB_THRESHOLD` (`0.0..=1.0`).
    pub rgb_change_ratio: f64,
    /// Global maximum pixel channel delta across all unmasked pixels.
    pub max_delta: u8,
    /// Number of tiles that triggered the fine-grained small-change detector.
    pub fine_changed_tiles: u32,
    /// True when initial frame, coarse tile diff, or fine-grained small-change triggered.
    pub changed: bool,
    /// Tight `[x, y, w, h]` pixel bounding box of changed tiles, or `None` when unchanged.
    pub changed_rect: Option<[i64; 4]>,
    /// Up to `MAX_DIFF_TILES` sparse changed 32x32 tile summaries sorted by `changed_px` descending:
    /// `[tile_idx, changed_px, max_delta, span_w, span_h]`.
    pub diff_tiles: Vec<[u32; 5]>,
    /// True when more than `MAX_DIFF_TILES` tiles changed (or on initial/resized frame).
    pub diff_tile_overflow: bool,
    pub backend: TileDiffBackendKind,
}

impl TileDiffSummary {
    /// Standard RFC 4648 Base64 of the `3072`-byte RGB grid (exact `4096` ASCII chars).
    pub fn base64_rgb(&self) -> String {
        encode_base64(&self.rgb)
    }

    /// Clone the `32x32` RGB/Luma payload as an unchanged heartbeat frame (`0.0` diff ratios).
    pub fn as_unchanged(&self) -> Self {
        Self {
            rgb: self.rgb.clone(),
            luma: self.luma.clone(),
            tile_max_delta: vec![0u8; TILE_GRID_TILES],
            luma_change_ratio: 0.0,
            rgb_change_ratio: 0.0,
            max_delta: 0,
            fine_changed_tiles: 0,
            changed: false,
            changed_rect: None,
            diff_tiles: Vec::new(),
            diff_tile_overflow: false,
            backend: self.backend,
        }
    }
}

/// Pure-Rust standard Base64 encoder (avoids extra workspace crates).
pub fn encode_base64(bytes: &[u8]) -> String {
    const TABLE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(bytes.len().div_ceil(3) * 4);
    let mut i = 0;
    while i + 3 <= bytes.len() {
        let n = ((bytes[i] as u32) << 16) | ((bytes[i + 1] as u32) << 8) | (bytes[i + 2] as u32);
        out.push(TABLE[((n >> 18) & 0x3F) as usize] as char);
        out.push(TABLE[((n >> 12) & 0x3F) as usize] as char);
        out.push(TABLE[((n >> 6) & 0x3F) as usize] as char);
        out.push(TABLE[(n & 0x3F) as usize] as char);
        i += 3;
    }
    let rem = bytes.len() - i;
    if rem == 1 {
        let n = (bytes[i] as u32) << 16;
        out.push(TABLE[((n >> 18) & 0x3F) as usize] as char);
        out.push(TABLE[((n >> 12) & 0x3F) as usize] as char);
        out.push('=');
        out.push('=');
    } else if rem == 2 {
        let n = ((bytes[i] as u32) << 16) | ((bytes[i + 1] as u32) << 8);
        out.push(TABLE[((n >> 18) & 0x3F) as usize] as char);
        out.push(TABLE[((n >> 12) & 0x3F) as usize] as char);
        out.push(TABLE[((n >> 6) & 0x3F) as usize] as char);
        out.push('=');
    }
    out
}

#[inline]
pub const fn rgb_to_bt601_luma(r: u8, g: u8, b: u8) -> u8 {
    (((r as u32) * 299 + (g as u32) * 587 + (b as u32) * 114 + 500) / 1000) as u8
}

#[inline]
fn pixel_masked(x: i32, y: i32, redacted: &[TilePixelRect], allowed: Option<&[TilePixelRect]>) -> bool {
    if let Some(allow) = allowed
        && !allow.iter().any(|r| r.contains(x, y))
    {
        return true;
    }
    redacted.iter().any(|r| r.contains(x, y))
}

/// Compute `32x32` privacy-masked RGB/luma tile grid and fine-grained per-pixel diff
/// directly over a tightly packed top-down BGRA buffer (`width * height * 4` bytes).
#[allow(clippy::too_many_arguments)]
pub fn compute_cpu_tile_diff(
    bgra: &[u8],
    width: u32,
    height: u32,
    redacted: &[TilePixelRect],
    allowed: Option<&[TilePixelRect]>,
    prev_bgra: Option<&[u8]>,
    baseline_rgb: Option<&[u8]>,
    baseline_luma: Option<&[u8]>,
) -> TileDiffSummary {
    let w = width as usize;
    let h = height as usize;
    let mut rgb = vec![0u8; TILE_GRID_RGB_BYTES];
    let mut luma = vec![0u8; TILE_GRID_LUMA_BYTES];
    let mut tile_max_delta = vec![0u8; TILE_GRID_TILES];

    if w == 0 || h == 0 || bgra.len() < w * h * 4 {
        return TileDiffSummary {
            rgb,
            luma,
            tile_max_delta,
            luma_change_ratio: 1.0,
            rgb_change_ratio: 1.0,
            max_delta: 255,
            fine_changed_tiles: TILE_GRID_TILES as u32,
            changed: true,
            changed_rect: (width > 0 && height > 0).then_some([0, 0, i64::from(width), i64::from(height)]),
            diff_tiles: Vec::new(),
            diff_tile_overflow: true,
            backend: TileDiffBackendKind::Cpu,
        };
    }

    let has_baseline = baseline_rgb.is_some_and(|b| b.len() == TILE_GRID_RGB_BYTES)
        && baseline_luma.is_some_and(|b| b.len() == TILE_GRID_LUMA_BYTES);
    let prev_pixels = prev_bgra.filter(|p| p.len() >= w * h * 4);
    let has_masks = !redacted.is_empty() || allowed.is_some();
    let stride = w * 4;

    let mut luma_changed = 0u32;
    let mut rgb_changed = 0u32;
    let mut fine_changed_tiles = 0u32;
    let mut global_max_delta = 0u8;
    let mut raw_diff_tiles: Vec<[u32; 5]> = Vec::new();

    let mut min_gx = usize::MAX;
    let mut min_gy = usize::MAX;
    let mut max_gx = 0usize;
    let mut max_gy = 0usize;
    let mut any_tile_changed = false;

    for gy in 0..TILE_GRID_ROWS {
        let y0 = (gy * h) / TILE_GRID_ROWS;
        let y1 = (((gy + 1) * h) / TILE_GRID_ROWS).max(y0 + 1).min(h);
        for gx in 0..TILE_GRID_COLS {
            let x0 = (gx * w) / TILE_GRID_COLS;
            let x1 = (((gx + 1) * w) / TILE_GRID_COLS).max(x0 + 1).min(w);

            let mut sr = 0u64;
            let mut sg = 0u64;
            let mut sb = 0u64;
            let mut peak_delta = 0u8;
            let mut fine_pixels = 0u32;
            let mut min_px = usize::MAX;
            let mut max_px = 0usize;
            let mut min_py = usize::MAX;
            let mut max_py = 0usize;

            if !has_masks {
                for py in y0..y1 {
                    let row = py * stride;
                    let span = row + x0 * 4..row + x1 * 4;
                    let current = &bgra[span.clone()];
                    let previous = prev_pixels.map(|p| &p[span]);
                    // Identical rows still contribute to the tile mean, but all pixel deltas are zero.
                    if let Some(previous) = previous.filter(|&p| p != current) {
                        for (i, (now, old)) in current.chunks_exact(4).zip(previous.chunks_exact(4)).enumerate() {
                            let px = x0 + i;
                            sb += u64::from(now[0]);
                            sg += u64::from(now[1]);
                            sr += u64::from(now[2]);
                            let d = now[0]
                                .abs_diff(old[0])
                                .max(now[1].abs_diff(old[1]))
                                .max(now[2].abs_diff(old[2]));
                            peak_delta = peak_delta.max(d);
                            if d >= FINE_PIXEL_DELTA_THRESHOLD {
                                fine_pixels += 1;
                                min_px = min_px.min(px);
                                max_px = max_px.max(px);
                                min_py = min_py.min(py);
                                max_py = max_py.max(py);
                            }
                        }
                    } else {
                        for pixel in current.chunks_exact(4) {
                            sb += u64::from(pixel[0]);
                            sg += u64::from(pixel[1]);
                            sr += u64::from(pixel[2]);
                        }
                    }
                }
            } else {
                for py in y0..y1 {
                    let row = py * stride;
                    let py_i = py as i32;
                    for px in x0..x1 {
                        if pixel_masked(px as i32, py_i, redacted, allowed) {
                            continue;
                        }
                        let o = row + px * 4;
                        let cb = bgra[o];
                        let cg = bgra[o + 1];
                        let cr = bgra[o + 2];
                        sb += cb as u64;
                        sg += cg as u64;
                        sr += cr as u64;

                        if let Some(prev) = prev_pixels {
                            let db = cb.abs_diff(prev[o]);
                            let dg = cg.abs_diff(prev[o + 1]);
                            let dr = cr.abs_diff(prev[o + 2]);
                            let d = dr.max(dg).max(db);
                            if d > peak_delta {
                                peak_delta = d;
                            }
                            if d >= FINE_PIXEL_DELTA_THRESHOLD {
                                fine_pixels += 1;
                                if px < min_px {
                                    min_px = px;
                                }
                                if px > max_px {
                                    max_px = px;
                                }
                                if py < min_py {
                                    min_py = py;
                                }
                                if py > max_py {
                                    max_py = py;
                                }
                            }
                        }
                    }
                }
            }

            let count = ((x1 - x0) * (y1 - y0)) as u64;
            let half = count / 2;
            let r = ((sr + half) / count).min(255) as u8;
            let g = ((sg + half) / count).min(255) as u8;
            let b = ((sb + half) / count).min(255) as u8;
            let l = rgb_to_bt601_luma(r, g, b);

            let idx = gy * TILE_GRID_COLS + gx;
            let o = idx * 3;
            rgb[o] = r;
            rgb[o + 1] = g;
            rgb[o + 2] = b;
            luma[idx] = l;
            tile_max_delta[idx] = peak_delta;
            if peak_delta > global_max_delta {
                global_max_delta = peak_delta;
            }

            if has_baseline {
                let bl = baseline_luma.unwrap()[idx];
                let brgb = baseline_rgb.unwrap();
                let l_diff = l.abs_diff(bl) >= DEFAULT_LUMA_THRESHOLD;
                let c_diff = r
                    .abs_diff(brgb[o])
                    .max(g.abs_diff(brgb[o + 1]))
                    .max(b.abs_diff(brgb[o + 2]))
                    >= DEFAULT_RGB_THRESHOLD;
                let fine_diff = peak_delta >= FINE_TILE_MAX_DELTA_THRESHOLD && fine_pixels >= FINE_TILE_MIN_PIXELS;

                if l_diff {
                    luma_changed += 1;
                }
                if c_diff {
                    rgb_changed += 1;
                }
                if fine_diff {
                    fine_changed_tiles += 1;
                }
                if l_diff || c_diff || fine_diff {
                    any_tile_changed = true;
                    min_gx = min_gx.min(gx);
                    min_gy = min_gy.min(gy);
                    max_gx = max_gx.max(gx);
                    max_gy = max_gy.max(gy);
                    if fine_pixels > 0 && max_px >= min_px && max_py >= min_py {
                        let span_w = ((max_px - min_px + 1) as u32).clamp(1, MAX_DIFF_TILE_SPAN);
                        let span_h = ((max_py - min_py + 1) as u32).clamp(1, MAX_DIFF_TILE_SPAN);
                        raw_diff_tiles.push([idx as u32, fine_pixels, u32::from(peak_delta), span_w, span_h]);
                    }
                }
            }
        }
    }

    if !has_baseline {
        return TileDiffSummary {
            rgb,
            luma,
            tile_max_delta,
            luma_change_ratio: 1.0,
            rgb_change_ratio: 1.0,
            max_delta: 255,
            fine_changed_tiles: TILE_GRID_TILES as u32,
            changed: true,
            changed_rect: Some([0, 0, i64::from(width), i64::from(height)]),
            diff_tiles: Vec::new(),
            diff_tile_overflow: true,
            backend: TileDiffBackendKind::Cpu,
        };
    }

    let diff_tile_overflow = finalize_diff_tiles(&mut raw_diff_tiles);

    let changed_rect = if any_tile_changed {
        let rx0 = ((min_gx * w) / TILE_GRID_COLS) as i64;
        let ry0 = ((min_gy * h) / TILE_GRID_ROWS) as i64;
        let rx1 = (((max_gx + 1) * w) / TILE_GRID_COLS).min(w) as i64;
        let ry1 = (((max_gy + 1) * h) / TILE_GRID_ROWS).min(h) as i64;
        Some([rx0, ry0, (rx1 - rx0).max(1), (ry1 - ry0).max(1)])
    } else {
        None
    };

    TileDiffSummary {
        rgb,
        luma,
        tile_max_delta,
        luma_change_ratio: f64::from(luma_changed) / TILE_GRID_TILES as f64,
        rgb_change_ratio: f64::from(rgb_changed) / TILE_GRID_TILES as f64,
        max_delta: global_max_delta,
        fine_changed_tiles,
        changed: any_tile_changed,
        changed_rect,
        diff_tiles: raw_diff_tiles,
        diff_tile_overflow,
        backend: TileDiffBackendKind::Cpu,
    }
}

/// Stateful Plan A (CPU) `32x32` tile differ with explicit baseline commit semantics
/// (heartbeats never advance the committed baseline).
#[derive(Default)]
pub struct CpuTileDiffer {
    baseline_dims: Option<(u32, u32)>,
    baseline_bgra: Option<Vec<u8>>,
    baseline_rgb: Option<Vec<u8>>,
    baseline_luma: Option<Vec<u8>>,
    pending_bgra: Option<(u32, u32, Vec<u8>)>,
    pending_summary: Option<TileDiffSummary>,
}

impl CpuTileDiffer {
    pub fn new() -> Self {
        Self::default()
    }

    /// Evaluate `bgra` against the committed baseline without advancing it.
    pub fn evaluate(
        &mut self,
        bgra: &[u8],
        width: u32,
        height: u32,
        redacted: &[TilePixelRect],
        allowed: Option<&[TilePixelRect]>,
    ) -> TileDiffSummary {
        let same_dims = self.baseline_dims == Some((width, height));
        let prev_bgra = if same_dims { self.baseline_bgra.as_deref() } else { None };
        let prev_rgb = if same_dims { self.baseline_rgb.as_deref() } else { None };
        let prev_luma = if same_dims { self.baseline_luma.as_deref() } else { None };
        let summary = compute_cpu_tile_diff(bgra, width, height, redacted, allowed, prev_bgra, prev_rgb, prev_luma);
        if summary.changed || self.baseline_rgb.is_none() {
            self.pending_bgra = Some((width, height, bgra.to_vec()));
            self.pending_summary = Some(summary.clone());
        } else {
            self.pending_bgra = None;
            self.pending_summary = None;
        }
        summary
    }

    /// Seed baseline from an externally computed summary (e.g. seamless GPU -> CPU fallback).
    pub fn seed_baseline(&mut self, width: u32, height: u32, bgra: Vec<u8>, rgb: Vec<u8>, luma: Vec<u8>) {
        self.baseline_dims = Some((width, height));
        self.baseline_bgra = Some(bgra);
        self.baseline_rgb = Some(rgb);
        self.baseline_luma = Some(luma);
        self.pending_bgra = None;
        self.pending_summary = None;
    }

    /// Commit the most recent changed evaluation as the new baseline.
    pub fn commit(&mut self) {
        if let Some(summary) = self.pending_summary.take() {
            self.baseline_rgb = Some(summary.rgb);
            self.baseline_luma = Some(summary.luma);
        }
        if let Some((w, h, bgra)) = self.pending_bgra.take() {
            self.baseline_dims = Some((w, h));
            self.baseline_bgra = Some(bgra);
        }
    }

    pub fn reset(&mut self) {
        self.baseline_dims = None;
        self.baseline_bgra = None;
        self.baseline_rgb = None;
        self.baseline_luma = None;
        self.pending_bgra = None;
        self.pending_summary = None;
    }
}

/// Gate 3 (`<0.5 ms`): compare a `64x64` (`radius = 32`) BGRA patch centered at `(cx, cy)`
/// between the source frame and the latest live frame, with blinking text-caret immunity.
///
/// Returns `true` when the target region materially mutated (e.g. popup appeared or
/// layout shifted underneath the target point).
pub fn roi_patch_mutated(
    source_bgra: &[u8],
    latest_bgra: &[u8],
    width: u32,
    height: u32,
    cx: i32,
    cy: i32,
    radius: u32,
) -> bool {
    let w = width as usize;
    let h = height as usize;
    if w == 0 || h == 0 || source_bgra.len() < w * h * 4 || latest_bgra.len() < w * h * 4 {
        return false;
    }
    let r = radius.max(1) as i32;
    let x0 = (cx - r).clamp(0, width as i32 - 1) as usize;
    let y0 = (cy - r).clamp(0, height as i32 - 1) as usize;
    let x1 = (cx + r).clamp(1, width as i32) as usize;
    let y1 = (cy + r).clamp(1, height as i32) as usize;
    if x1 <= x0 || y1 <= y0 {
        return false;
    }

    let stride = w * 4;
    let total = ((x1 - x0) * (y1 - y0)) as u64;
    let mut changed = 0u64;
    let mut sum_delta = 0u64;
    let mut min_x = usize::MAX;
    let mut max_x = 0usize;
    let mut min_y = usize::MAX;
    let mut max_y = 0usize;

    for py in y0..y1 {
        let row = py * stride;
        for px in x0..x1 {
            let o = row + px * 4;
            let l1 = rgb_to_bt601_luma(source_bgra[o + 2], source_bgra[o + 1], source_bgra[o]);
            let l2 = rgb_to_bt601_luma(latest_bgra[o + 2], latest_bgra[o + 1], latest_bgra[o]);
            let db = source_bgra[o].abs_diff(latest_bgra[o]);
            let dg = source_bgra[o + 1].abs_diff(latest_bgra[o + 1]);
            let dr = source_bgra[o + 2].abs_diff(latest_bgra[o + 2]);
            let dl = l1.abs_diff(l2);
            let d = u64::from(dl.max(dr).max(dg).max(db));
            sum_delta += d;
            if d >= 16 {
                changed += 1;
                min_x = min_x.min(px);
                max_x = max_x.max(px);
                min_y = min_y.min(py);
                max_y = max_y.max(py);
            }
        }
    }

    if changed == 0 {
        return false;
    }
    // Blinking text-caret immunity: a narrow vertical bar (<= 4 px wide, <= 36 px tall)
    // inside a text field should never veto a click.
    let span_w = max_x - min_x + 1;
    let span_h = max_y - min_y + 1;
    if span_w <= 4 && span_h <= 36 && changed <= 144 {
        return false;
    }
    let ratio = changed as f64 / total as f64;
    let mean_delta = sum_delta as f64 / total as f64;
    ratio >= 0.08 || mean_delta >= 12.0
}

/// Exact area-weighted mean BGR over a continuous rectangle `[x0, x1) x [y0, y1)`
/// in a packed top-down BGRA image (`width x height`). Fractional edge coverage
/// eliminates 1-pixel rounding phase jitter across non-integer scales (`1920 <-> 2048`).
#[inline]
fn area_mean_bgr(bgra: &[u8], w: usize, h: usize, x0: f64, y0: f64, x1: f64, y1: f64) -> [u8; 3] {
    let x0 = x0.clamp(0.0, w as f64);
    let x1 = x1.clamp(x0, w as f64);
    let y0 = y0.clamp(0.0, h as f64);
    let y1 = y1.clamp(y0, h as f64);
    let px0 = (x0.floor() as usize).min(w.saturating_sub(1));
    let px1 = (x1.ceil() as usize).min(w).max(px0 + 1);
    let py0 = (y0.floor() as usize).min(h.saturating_sub(1));
    let py1 = (y1.ceil() as usize).min(h).max(py0 + 1);
    let stride = w * 4;
    let mut sb = 0.0f64;
    let mut sg = 0.0f64;
    let mut sr = 0.0f64;
    let mut weight = 0.0f64;
    for py in py0..py1 {
        let wy = ((py + 1) as f64).min(y1) - (py as f64).max(y0);
        if wy <= 0.0 {
            continue;
        }
        let row = py * stride;
        for px in px0..px1 {
            let wx = ((px + 1) as f64).min(x1) - (px as f64).max(x0);
            if wx <= 0.0 {
                continue;
            }
            let a = wx * wy;
            let o = row + px * 4;
            sb += f64::from(bgra[o]) * a;
            sg += f64::from(bgra[o + 1]) * a;
            sr += f64::from(bgra[o + 2]) * a;
            weight += a;
        }
    }
    if weight <= 0.0 {
        return [0, 0, 0];
    }
    [
        (sb / weight).round().clamp(0.0, 255.0) as u8,
        (sg / weight).round().clamp(0.0, 255.0) as u8,
        (sr / weight).round().clamp(0.0, 255.0) as u8,
    ]
}

/// Gate 3 (`<0.5 ms`): compare a `64x64` (`radius = 32`) BGRA patch centered at
/// `(cx, cy)` in `source` frame pixels against `latest`, supporting both equal
/// resolutions and cross-resolution cruise <-> inspect frames of the same shared
/// surface (ADR 0001 / macOS `Safety.swift`).
///
/// - Invalid dimensions or truncated buffers **fail closed** (`true`).
/// - Equal dimensions delegate to per-pixel [`roi_patch_mutated`].
/// - Cross-resolution frames require proportional aspect agreement (1 px rounding
///   tolerance, failing closed otherwise) and compare all 3 BGR channels across
///   exact area-weighted `8x8`-pixel cells (~macOS `256x160` grid scale).
/// - Blinking text-caret immunity matches macOS `Safety.swift`: strictly one
///   column, vertically contiguous, `2..=4` cells, and never on small edge-clipped
///   ROIs (`total < 16`). Any other cell change (status light, checkbox, icon,
///   isoluminant red/green flip, or popup) immediately vetoes (`true`).
#[allow(clippy::too_many_arguments)]
pub fn roi_patch_mutated_scaled(
    source_bgra: &[u8],
    source_w: u32,
    source_h: u32,
    latest_bgra: &[u8],
    latest_w: u32,
    latest_h: u32,
    cx: i32,
    cy: i32,
    radius: u32,
) -> bool {
    let (sw, sh) = (source_w as usize, source_h as usize);
    let (lw, lh) = (latest_w as usize, latest_h as usize);
    let Some(src_bytes) = sw.checked_mul(sh).and_then(|n| n.checked_mul(4)) else {
        return true;
    };
    let Some(lat_bytes) = lw.checked_mul(lh).and_then(|n| n.checked_mul(4)) else {
        return true;
    };
    if sw == 0 || sh == 0 || lw == 0 || lh == 0 || source_bgra.len() < src_bytes || latest_bgra.len() < lat_bytes {
        return true;
    }
    if source_w == latest_w && source_h == latest_h {
        let clamped_r = radius.clamp(1, source_w.max(source_h));
        let cx_safe = cx.clamp(0, (source_w as i32).saturating_sub(1));
        let cy_safe = cy.clamp(0, (source_h as i32).saturating_sub(1));
        return roi_patch_mutated(
            source_bgra,
            latest_bgra,
            source_w,
            source_h,
            cx_safe,
            cy_safe,
            clamped_r,
        );
    }
    // Same-surface aspect check (proportional 1-pixel rounding or StarDive
    // 32x32 tile-aligned cruise vs inspect, matching Python
    // `vision.py::matches_capture_sizes`). Unrelated geometry fails closed.
    if !matches_capture_sizes(source_w, source_h, latest_w, latest_h) {
        return true;
    }

    let r = i64::from(radius.max(1));
    let cx64 = i64::from(cx);
    let cy64 = i64::from(cy);
    let sw64 = i64::from(source_w);
    let sh64 = i64::from(source_h);
    let x0 = cx64.saturating_sub(r).clamp(0, sw64 - 1) as usize;
    let y0 = cy64.saturating_sub(r).clamp(0, sh64 - 1) as usize;
    let x1 = cx64.saturating_add(r).clamp(1, sw64) as usize;
    let y1 = cy64.saturating_add(r).clamp(1, sh64) as usize;
    let roi_w = x1.saturating_sub(x0);
    let roi_h = y1.saturating_sub(y0);
    if roi_w == 0 || roi_h == 0 {
        return true;
    }

    // Partition the ROI into ~8x8-pixel cells (at most 8x8 = 64 cells for a 64x64 patch).
    let cols = roi_w.div_ceil(8).clamp(1, 8);
    let rows = roi_h.div_ceil(8).clamp(1, 8);
    let total = cols * rows;

    let sx_scale = lw as f64 / sw as f64;
    let sy_scale = lh as f64 / sh as f64;

    let mut changed = 0usize;
    let mut caret_col: Option<usize> = None;
    let mut prev_row: Option<usize> = None;

    for gy in 0..rows {
        let sy0 = y0 + (gy * roi_h) / rows;
        let sy1 = (y0 + ((gy + 1) * roi_h) / rows).max(sy0 + 1).min(y1);
        let ly0 = sy0 as f64 * sy_scale;
        let ly1 = sy1 as f64 * sy_scale;

        for gx in 0..cols {
            let sx0 = x0 + (gx * roi_w) / cols;
            let sx1 = (x0 + ((gx + 1) * roi_w) / cols).max(sx0 + 1).min(x1);
            let lx0 = sx0 as f64 * sx_scale;
            let lx1 = sx1 as f64 * sx_scale;

            let c1 = area_mean_bgr(source_bgra, sw, sh, sx0 as f64, sy0 as f64, sx1 as f64, sy1 as f64);
            let c2 = area_mean_bgr(latest_bgra, lw, lh, lx0, ly0, lx1, ly1);
            let d = c1[0]
                .abs_diff(c2[0])
                .max(c1[1].abs_diff(c2[1]))
                .max(c1[2].abs_diff(c2[2]));
            if d > 16 {
                // Match macOS `Safety.swift::targetChanged`: only a single-column,
                // vertically contiguous 2..=4-cell caret stroke on a full-size ROI
                // may be exempted. Any other change vetoes immediately.
                let contiguous_caret = total >= 16
                    && changed < 4
                    && match (caret_col, prev_row) {
                        (None, _) => true,
                        (Some(col), Some(pr)) => col == gx && gy == pr + 1,
                        _ => false,
                    };
                if !contiguous_caret {
                    return true;
                }
                changed += 1;
                caret_col = Some(gx);
                prev_row = Some(gy);
            }
        }
    }

    // A single changed cell may be a status light or small icon; never exempt.
    changed == 1
}

/// Rescale `changed_rect` and `diff_tiles` pixel spans/counts from pre-fit
/// capture coordinates `(src_w, src_h)` to post-fit wire frame coordinates
/// `(dst_w, dst_h)` after `frame::fit()`.
pub fn scale_tile_diff_coords(summary: &mut TileDiffSummary, src_w: u32, src_h: u32, dst_w: u32, dst_h: u32) {
    if src_w == 0 || src_h == 0 || dst_w == 0 || dst_h == 0 || (src_w == dst_w && src_h == dst_h) {
        return;
    }
    let sx = f64::from(dst_w) / f64::from(src_w);
    let sy = f64::from(dst_h) / f64::from(src_h);
    let area_scale = sx * sy;
    if let Some([x, y, w, h]) = summary.changed_rect {
        let nx0 = ((x as f64) * sx).floor().clamp(0.0, f64::from(dst_w.saturating_sub(1))) as i64;
        let ny0 = ((y as f64) * sy).floor().clamp(0.0, f64::from(dst_h.saturating_sub(1))) as i64;
        let nx1 = (((x + w) as f64) * sx).ceil().clamp(1.0, f64::from(dst_w)) as i64;
        let ny1 = (((y + h) as f64) * sy).ceil().clamp(1.0, f64::from(dst_h)) as i64;
        summary.changed_rect = Some([nx0, ny0, (nx1 - nx0).max(1), (ny1 - ny0).max(1)]);
    }
    for tile in &mut summary.diff_tiles {
        let scaled_px = ((f64::from(tile[1]) * area_scale).round() as u32).max(1);
        let scaled_w = ((f64::from(tile[3]) * sx).round() as u32).clamp(1, MAX_DIFF_TILE_SPAN);
        let scaled_h = ((f64::from(tile[4]) * sy).round() as u32).clamp(1, MAX_DIFF_TILE_SPAN);
        tile[1] = scaled_px;
        tile[3] = scaled_w;
        tile[4] = scaled_h;
    }
}

fn smooth_roi_grid_3x3(grid: &[u8], cols: usize, rows: usize) -> Vec<u8> {
    let cells = cols * rows;
    let mut out = vec![0u8; cells * 3];
    for plane in 0..3 {
        let src = &grid[plane * cells..(plane + 1) * cells];
        let dst = &mut out[plane * cells..(plane + 1) * cells];
        for r in 0..rows {
            let r_prev = r.saturating_sub(1);
            let r_next = (r + 1).min(rows - 1);
            for c in 0..cols {
                let c_prev = c.saturating_sub(1);
                let c_next = (c + 1).min(cols - 1);
                let sum = u32::from(src[r_prev * cols + c_prev])
                    + u32::from(src[r_prev * cols + c])
                    + u32::from(src[r_prev * cols + c_next])
                    + u32::from(src[r * cols + c_prev])
                    + u32::from(src[r * cols + c])
                    + u32::from(src[r * cols + c_next])
                    + u32::from(src[r_next * cols + c_prev])
                    + u32::from(src[r_next * cols + c])
                    + u32::from(src[r_next * cols + c_next]);
                dst[r * cols + c] = ((sum + 4) / 9) as u8;
            }
        }
    }
    out
}

/// Gate 3 fallback on `256x160` 3-plane color grids (aligned 1:1 with macOS
/// `Safety.swift::FrameLumaGrid.targetChanged`), enabling long-window ROI
/// checks across `KEEP_FRAMES = 128` after full-resolution BGRA frames rotate
/// out of the short-term ring. Invalid inputs and surface aspect mismatches
/// fail closed (`true`).
#[allow(clippy::too_many_arguments)]
pub fn roi_grid_mutated(
    source_grid: &[u8],
    source_w: u32,
    source_h: u32,
    latest_grid: &[u8],
    latest_w: u32,
    latest_h: u32,
    cols: usize,
    rows: usize,
    cx: i32,
    cy: i32,
    radius: u32,
) -> bool {
    let cells = cols.saturating_mul(rows);
    let expected = cells.saturating_mul(3);
    if cols == 0
        || rows == 0
        || expected == 0
        || source_w == 0
        || source_h == 0
        || latest_w == 0
        || latest_h == 0
        || source_grid.len() != expected
        || latest_grid.len() != expected
    {
        return true;
    }
    let cross_scale = source_w != latest_w || source_h != latest_h;
    if cross_scale && !matches_capture_sizes(source_w, source_h, latest_w, latest_h) {
        return true;
    }
    // Match macOS `Capture.swift::filteredGrid`: a 1-px edge rounding shift across
    // cruise vs inspect scales can perturb single cells; 3x3 box-average across scales.
    let (src_smoothed, lat_smoothed);
    let (src_cmp, lat_cmp): (&[u8], &[u8]) = if cross_scale {
        src_smoothed = smooth_roi_grid_3x3(source_grid, cols, rows);
        lat_smoothed = smooth_roi_grid_3x3(latest_grid, cols, rows);
        (&src_smoothed, &lat_smoothed)
    } else {
        (source_grid, latest_grid)
    };
    let r = i64::from(radius.max(1));
    let sw = i64::from(source_w);
    let sh = i64::from(source_h);
    let x0 = i64::from(cx).saturating_sub(r).clamp(0, sw - 1) as usize;
    let x1 = i64::from(cx).saturating_add(r).clamp(0, sw - 1) as usize;
    let y0 = i64::from(cy).saturating_sub(r).clamp(0, sh - 1) as usize;
    let y1 = i64::from(cy).saturating_add(r).clamp(0, sh - 1) as usize;
    let c0 = (x0 * cols / source_w as usize).min(cols - 1);
    let c1 = (x1 * cols / source_w as usize).min(cols - 1);
    let r0 = (y0 * rows / source_h as usize).min(rows - 1);
    let r1 = (y1 * rows / source_h as usize).min(rows - 1);
    let total = (c1 - c0 + 1) * (r1 - r0 + 1);

    let mut changed = 0usize;
    let mut caret_col: Option<usize> = None;
    let mut prev_row: Option<usize> = None;
    for row in r0..=r1 {
        let row_offset = row * cols;
        for col in c0..=c1 {
            let idx = row_offset + col;
            let d = src_cmp[idx]
                .abs_diff(lat_cmp[idx])
                .max(src_cmp[cells + idx].abs_diff(lat_cmp[cells + idx]))
                .max(src_cmp[2 * cells + idx].abs_diff(lat_cmp[2 * cells + idx]));
            if d > 16 {
                let contiguous_caret = total >= 16
                    && changed < 4
                    && match (caret_col, prev_row) {
                        (None, _) => true,
                        (Some(cc), Some(pr)) => cc == col && row == pr + 1,
                        _ => false,
                    };
                if !contiguous_caret {
                    return true;
                }
                changed += 1;
                caret_col = Some(col);
                prev_row = Some(row);
            }
        }
    }
    changed == 1
}

#[cfg(test)]
mod tests {
    use super::*;

    fn solid_bgra(w: u32, h: u32, r: u8, g: u8, b: u8) -> Vec<u8> {
        let mut buf = vec![0u8; (w * h * 4) as usize];
        for px in buf.chunks_exact_mut(4) {
            px[0] = b;
            px[1] = g;
            px[2] = r;
            px[3] = 255;
        }
        buf
    }

    #[test]
    fn cpu_tile_differ_matches_bt601_base64_and_detects_tiny_calculator_change() {
        let (w, h) = (1920u32, 1080u32);
        let base = solid_bgra(w, h, 40, 80, 120);
        let mut differ = CpuTileDiffer::new();

        let first = differ.evaluate(&base, w, h, &[], None);
        assert!(first.changed);
        assert!(first.diff_tile_overflow);
        assert!(first.diff_tiles.is_empty());
        assert_eq!(first.rgb.len(), TILE_GRID_RGB_BYTES);
        assert_eq!(first.luma.len(), TILE_GRID_LUMA_BYTES);
        assert_eq!(first.base64_rgb().len(), 4096);
        assert_eq!(first.luma[0], rgb_to_bt601_luma(40, 80, 120));
        differ.commit();

        // Identical frame is strictly unchanged.
        let same = differ.evaluate(&base, w, h, &[], None);
        assert!(!same.changed);
        assert!(!same.diff_tile_overflow);
        assert!(same.diff_tiles.is_empty());
        assert_eq!(same.luma_change_ratio, 0.0);
        assert_eq!(same.rgb_change_ratio, 0.0);
        assert_eq!(same.max_delta, 0);
        assert_eq!(same.changed_rect, None);

        // Paint a tiny 6x6 bright digit stroke strictly inside one 60x33 tile (mean shifts < 4,
        // so coarse 32x32 mean is washed out, yet fine_changed_tiles & diff_tiles catch it cleanly!).
        let mut tiny = base.clone();
        for py in 110..116 {
            for px in 200..206 {
                let o = (py * w as usize + px) * 4;
                tiny[o] = 250;
                tiny[o + 1] = 250;
                tiny[o + 2] = 250;
            }
        }
        let small = differ.evaluate(&tiny, w, h, &[], None);
        assert!(small.changed);
        assert_eq!(small.luma_change_ratio, 0.0, "coarse mean was washed out");
        assert!(small.max_delta >= 130);
        assert_eq!(small.fine_changed_tiles, 1);
        assert!(small.changed_rect.is_some());
        assert!(!small.diff_tile_overflow);
        assert_eq!(small.diff_tiles.len(), 1);
        let [tidx, px_cnt, delta, sw, sh] = small.diff_tiles[0];
        assert_eq!(tidx, 3 * 32 + 3); // x=200..206 -> col 3, y=110..116 -> row 3
        assert_eq!(px_cnt, 36);
        assert_eq!(delta, 210);
        assert_eq!((sw, sh), (6, 6));

        // Sub-threshold 2px noise (below FINE_TILE_MIN_PIXELS=4) must keep changed==false
        // AND emit empty diff_tiles so baseline-commit and wire diff_tiles never diverge.
        let mut sub_noise = base.clone();
        for px in 200..202 {
            let o = (110 * w as usize + px) * 4;
            sub_noise[o] = 250;
            sub_noise[o + 1] = 250;
            sub_noise[o + 2] = 250;
        }
        let noise_res = differ.evaluate(&sub_noise, w, h, &[], None);
        assert!(!noise_res.changed);
        assert!(noise_res.diff_tiles.is_empty());
        assert!(!noise_res.diff_tile_overflow);
    }

    #[test]
    fn unmasked_tile_rows_match_a_full_allow_rect_for_odd_and_small_frames() {
        for (w, h) in [(7u32, 5u32), (133, 99)] {
            let mut plain = CpuTileDiffer::new();
            let mut allowed = CpuTileDiffer::new();
            let full = [TilePixelRect::new(0, 0, w as i32, h as i32)];
            let base = solid_bgra(w, h, 23, 114, 87);
            let mut patch = base.clone();
            for px in patch.chunks_exact_mut(4).rev().take(4) {
                px[1] += FINE_TILE_MAX_DELTA_THRESHOLD;
            }
            let mut alpha = patch.clone();
            for px in alpha.chunks_exact_mut(4) {
                px[3] = 0;
            }
            for image in [&base, &base, &patch, &alpha, &base] {
                assert_eq!(
                    plain.evaluate(image, w, h, &[], None),
                    allowed.evaluate(image, w, h, &[], Some(&full))
                );
                plain.commit();
                allowed.commit();
            }
        }
    }

    #[test]
    fn privacy_redaction_masks_secure_fields_out_of_tile_grid() {
        let (w, h) = (320u32, 320u32);
        let frame = solid_bgra(w, h, 200, 100, 50);
        let redact = [TilePixelRect::new(0, 0, 10, 10)];
        let res = compute_cpu_tile_diff(&frame, w, h, &redact, None, None, None, None);
        // Tile (0,0) covers [0,10)x[0,10), completely redacted -> strictly black (0,0,0).
        assert_eq!(&res.rgb[0..3], &[0, 0, 0]);
        assert_eq!(res.luma[0], 0);
        // Tile (1,0) is unmasked -> (200, 100, 50).
        assert_eq!(&res.rgb[3..6], &[200, 100, 50]);
    }

    #[test]
    fn roi_patch_mutated_vetoes_popup_and_ignores_blinking_caret() {
        let (w, h) = (200u32, 200u32);
        let base = solid_bgra(w, h, 240, 240, 240);

        // Blinking 2x18 text caret at center (100,100) must NOT veto.
        let mut caret = base.clone();
        for py in 91..109 {
            for px in 100..102 {
                let o = (py * w as usize + px) * 4;
                caret[o] = 10;
                caret[o + 1] = 10;
                caret[o + 2] = 10;
            }
        }
        assert!(!roi_patch_mutated(&base, &caret, w, h, 100, 100, 32));

        // Popup dialog covering 40x40 around (100,100) MUST veto.
        let mut popup = base.clone();
        for py in 80..120 {
            for px in 80..120 {
                let o = (py * w as usize + px) * 4;
                popup[o] = 20;
                popup[o + 1] = 20;
                popup[o + 2] = 20;
            }
        }
        assert!(roi_patch_mutated(&base, &popup, w, h, 100, 100, 32));
    }

    #[test]
    fn roi_patch_mutated_scaled_handles_cruise_and_inspect_transitions() {
        let (sw, sh) = (320u32, 180u32);
        let (lw, lh) = (640u32, 360u32);
        let src = solid_bgra(sw, sh, 240, 240, 240);
        let latest_same = solid_bgra(lw, lh, 240, 240, 240);
        // Identical content at 2x inspect resolution must NOT false-veto.
        assert!(!roi_patch_mutated_scaled(
            &src,
            sw,
            sh,
            &latest_same,
            lw,
            lh,
            160,
            90,
            32
        ));

        // Blinking narrow vertical caret strictly inside one 8px cell column
        // (src ROI x=[128..192) -> col 4 is [160..168); in 2x latest [320..336))
        // spanning 3 contiguous rows keeps caret immunity.
        let mut latest_caret = latest_same.clone();
        for py in 164..204 {
            for px in 324..328 {
                let o = (py * lw as usize + px) * 4;
                latest_caret[o] = 10;
                latest_caret[o + 1] = 10;
                latest_caret[o + 2] = 10;
            }
        }
        assert!(!roi_patch_mutated_scaled(
            &src,
            sw,
            sh,
            &latest_caret,
            lw,
            lh,
            160,
            90,
            32
        ));

        // Single 8x8 status light / small icon flip (1 cell) MUST veto.
        let mut latest_dot = latest_same.clone();
        for py in 180..196 {
            for px in 320..336 {
                let o = (py * lw as usize + px) * 4;
                latest_dot[o] = 10;
                latest_dot[o + 1] = 10;
                latest_dot[o + 2] = 10;
            }
        }
        assert!(
            roi_patch_mutated_scaled(&src, sw, sh, &latest_dot, lw, lh, 160, 90, 32),
            "single status light / small icon must veto"
        );

        // 16x24 small checkbox / button flip (2x3 cells) MUST veto.
        let mut latest_btn = latest_same.clone();
        for py in 164..212 {
            for px in 320..352 {
                let o = (py * lw as usize + px) * 4;
                latest_btn[o] = 20;
                latest_btn[o + 1] = 20;
                latest_btn[o + 2] = 20;
            }
        }
        assert!(
            roi_patch_mutated_scaled(&src, sw, sh, &latest_btn, lw, lh, 160, 90, 32),
            "16x24 small button/checkbox flip must veto"
        );

        // Isoluminant red <-> green indicator flip (same BT.601 luma ~76, opposite BGR) MUST veto.
        let src_red = solid_bgra(sw, sh, 255, 0, 0);
        let mut lat_green = solid_bgra(lw, lh, 255, 0, 0);
        for py in 164..196 {
            for px in 320..352 {
                let o = (py * lw as usize + px) * 4;
                lat_green[o] = 0;
                lat_green[o + 1] = 129;
                lat_green[o + 2] = 0;
            }
        }
        assert!(
            roi_patch_mutated_scaled(&src_red, sw, sh, &lat_green, lw, lh, 160, 90, 32),
            "isoluminant red->green flip must veto via 3-channel BGR check"
        );

        // Edge-clipped tiny ROI (2x3 cells) 100% black/white flip MUST veto (never exempt as caret).
        let tiny_src = solid_bgra(16, 24, 240, 240, 240);
        let tiny_lat = solid_bgra(32, 48, 10, 10, 10);
        assert!(
            roi_patch_mutated_scaled(&tiny_src, 16, 24, &tiny_lat, 32, 48, 8, 12, 32),
            "small edge-clipped ROI 100% flip must veto"
        );

        // Popup appearing over target area in the scaled latest frame MUST veto.
        let mut latest_popup = latest_same.clone();
        for py in 140..220 {
            for px in 280..360 {
                let o = (py * lw as usize + px) * 4;
                latest_popup[o] = 20;
                latest_popup[o + 1] = 20;
                latest_popup[o + 2] = 20;
            }
        }
        assert!(roi_patch_mutated_scaled(
            &src,
            sw,
            sh,
            &latest_popup,
            lw,
            lh,
            160,
            90,
            32
        ));

        // Invalid dimensions, truncated buffers, and aspect mismatch MUST fail closed (`true`).
        assert!(roi_patch_mutated_scaled(&[], 0, 0, &latest_same, lw, lh, 0, 0, 32));
        assert!(roi_patch_mutated_scaled(
            &src[..16],
            sw,
            sh,
            &latest_same,
            lw,
            lh,
            160,
            90,
            32
        ));
        assert!(roi_patch_mutated_scaled(
            &src,
            sw,
            sh,
            &latest_same[..16],
            lw,
            lh,
            160,
            90,
            32
        ));
        assert!(roi_patch_mutated_scaled(&src[..16], sw, sh, &src, sw, sh, 160, 90, 32));
        let portrait = solid_bgra(180, 320, 240, 240, 240);
        assert!(roi_patch_mutated_scaled(&src, sw, sh, &portrait, 180, 320, 160, 90, 32));

        // Extreme coordinates and radii must never overflow or panic.
        assert!(!roi_patch_mutated_scaled(
            &src,
            sw,
            sh,
            &latest_same,
            lw,
            lh,
            i32::MIN,
            i32::MAX,
            u32::MAX
        ));
        assert!(!roi_patch_mutated_scaled(
            &src,
            sw,
            sh,
            &src,
            sw,
            sh,
            i32::MAX,
            i32::MIN,
            u32::MAX
        ));

        // High-frequency dense small-text pattern downscaled by a non-integer ratio
        // (1920x1080 cruise <-> 2048x1152 inspect, 1.067x) must NOT false-veto due
        // to 1-pixel stroke phase jitter.
        let (nw, nh) = (384u32, 216u32);
        let mut native = solid_bgra(nw, nh, 250, 250, 250);
        for py in 72..144 {
            if py % 4 < 2 {
                for px in 128..256 {
                    if px % 3 != 0 {
                        let o = (py * nw as usize + px) * 4;
                        native[o] = 20;
                        native[o + 1] = 20;
                        native[o + 2] = 20;
                    }
                }
            }
        }
        let resample = |tw: u32, th: u32| -> Vec<u8> {
            let mut out = vec![0u8; (tw * th * 4) as usize];
            for y in 0..th {
                let sy0 = (y * nh) / th;
                let sy1 = ((y + 1) * nh).div_ceil(th).min(nh).max(sy0 + 1);
                for x in 0..tw {
                    let sx0 = (x * nw) / tw;
                    let sx1 = ((x + 1) * nw).div_ceil(tw).min(nw).max(sx0 + 1);
                    let mut acc = [0u64; 4];
                    let mut n = 0u64;
                    for sy in sy0..sy1 {
                        for sx in sx0..sx1 {
                            let o = ((sy * nw + sx) * 4) as usize;
                            for c in 0..4 {
                                acc[c] += native[o + c] as u64;
                            }
                            n += 1;
                        }
                    }
                    let d = ((y * tw + x) * 4) as usize;
                    for c in 0..4 {
                        out[d + c] = (acc[c] / n) as u8;
                    }
                }
            }
            out
        };
        let cruise = resample(192, 108);
        let inspect = resample(205, 115);
        assert!(
            !roi_patch_mutated_scaled(&cruise, 192, 108, &inspect, 205, 115, 96, 54, 32),
            "dense small text at 1.067x scale must not false-veto"
        );
    }

    #[test]
    fn roi_grid_mutated_handles_caret_blink_cross_scale_and_fails_closed() {
        let (cols, rows) = (256usize, 160usize);
        let cells = cols * rows;
        let base = vec![100u8; cells * 3];

        // Identical grid passes (same and scaled proportional resolutions).
        assert!(!roi_grid_mutated(
            &base, 1280, 720, &base, 1280, 720, cols, rows, 640, 360, 32
        ));
        assert!(!roi_grid_mutated(
            &base, 1280, 720, &base, 2048, 1152, cols, rows, 640, 360, 32
        ));

        // Aspect ratio mismatch or malformed buffer fails closed.
        assert!(roi_grid_mutated(
            &base, 1280, 720, &base, 1024, 1024, cols, rows, 640, 360, 32
        ));
        assert!(roi_grid_mutated(
            &base[..10],
            1280,
            720,
            &base,
            1280,
            720,
            cols,
            rows,
            640,
            360,
            32
        ));

        // 3-cell single-column vertical caret inside ROI is exempted.
        let mut caret = base.clone();
        for r in 79..=81 {
            let idx = r * cols + 128;
            caret[idx] = 240;
            caret[cells + idx] = 240;
            caret[2 * cells + idx] = 240;
        }
        assert!(!roi_grid_mutated(
            &base, 1280, 720, &caret, 1280, 720, cols, rows, 640, 360, 32
        ));

        // Single-cell status light flip fails closed.
        let mut dot = base.clone();
        let idx = 80 * cols + 128;
        dot[2 * cells + idx] = 240;
        assert!(roi_grid_mutated(
            &base, 1280, 720, &dot, 1280, 720, cols, rows, 640, 360, 32
        ));

        // Wider UI change (2 columns) fails closed.
        let mut wide = caret;
        for r in 79..=81 {
            let idx = r * cols + 129;
            wide[idx] = 240;
        }
        assert!(roi_grid_mutated(
            &base, 1280, 720, &wide, 1280, 720, cols, rows, 640, 360, 32
        ));

        // Edge-clipped tiny ROI (`total < 16`) must never exempt a vertical stroke as a caret.
        let mut edge = base.clone();
        for r in 0..=2 {
            let idx = r * cols;
            edge[idx] = 240;
        }
        assert!(roi_grid_mutated(
            &base, 1280, 720, &edge, 1280, 720, cols, rows, -31, 0, 32
        ));
    }

    #[test]
    fn scale_tile_diff_coords_rescales_changed_rect_and_diff_tiles_to_wire_frame() {
        let mut summary = TileDiffSummary {
            backend: TileDiffBackendKind::Cpu,
            changed: true,
            luma_change_ratio: 0.1,
            rgb_change_ratio: 0.1,
            max_delta: 200,
            fine_changed_tiles: 1,
            changed_rect: Some([200, 100, 400, 200]),
            diff_tiles: vec![[35, 1600, 200, 60, 40]],
            diff_tile_overflow: false,
            rgb: vec![0; TILE_GRID_RGB_BYTES],
            luma: vec![0; TILE_GRID_LUMA_BYTES],
            tile_max_delta: vec![0; TILE_GRID_LUMA_BYTES],
        };
        scale_tile_diff_coords(&mut summary, 2560, 1440, 1280, 720);
        assert_eq!(summary.changed_rect, Some([100, 50, 200, 100]));
        assert_eq!(summary.diff_tiles, vec![[35, 400, 200, 30, 20]]);
    }

    #[test]
    fn roi_patch_mutated_detects_isoluminant_red_green_flip_and_preserves_caret_immunity() {
        let (w, h) = (128u32, 128u32);
        let mut red = vec![0u8; (w * h * 4) as usize];
        let mut green = vec![0u8; (w * h * 4) as usize];
        // RGB(255, 0, 0) and RGB(0, 130, 0) share identical BT.601 luma (~76).
        for px in red.chunks_exact_mut(4) {
            px.copy_from_slice(&[0, 0, 255, 255]);
        }
        for px in green.chunks_exact_mut(4) {
            px.copy_from_slice(&[0, 130, 0, 255]);
        }
        assert_eq!(rgb_to_bt601_luma(255, 0, 0), rgb_to_bt601_luma(0, 130, 0));
        assert!(roi_patch_mutated(&red, &green, w, h, 64, 64, 32));
        assert!(roi_patch_mutated_scaled(&red, w, h, &green, w, h, 64, 64, 32));

        // A narrow 2x20 blinking caret inside the 64x64 ROI stays exempt.
        let mut caret = red.clone();
        for py in 54..74 {
            for px in 63..65 {
                let o = ((py * w + px) * 4) as usize;
                caret[o..o + 4].copy_from_slice(&[255, 255, 255, 255]);
            }
        }
        assert!(!roi_patch_mutated(&red, &caret, w, h, 64, 64, 32));
    }

    #[test]
    fn gate3_accepts_tile_aligned_cruise_and_inspect_cross_scale_surfaces() {
        // 4K 16:9 inspect (2048x1152) <-> StarDive 32x32-aligned cruise (1152x640)
        // share the same physical monitor with 1.25% tile-grid rounding. Gate 3 must
        // compare pixels across both directions instead of failing closed as a geometry mismatch.
        let cruise_solid = solid_bgra(1152, 640, 80, 120, 160);
        let inspect_solid = solid_bgra(2048, 1152, 80, 120, 160);
        assert!(!roi_patch_mutated_scaled(
            &inspect_solid,
            2048,
            1152,
            &cruise_solid,
            1152,
            640,
            1024,
            576,
            32
        ));
        assert!(!roi_patch_mutated_scaled(
            &cruise_solid,
            1152,
            640,
            &inspect_solid,
            2048,
            1152,
            576,
            320,
            32
        ));
        let inspect_mutated = solid_bgra(2048, 1152, 220, 40, 40);
        assert!(roi_patch_mutated_scaled(
            &inspect_mutated,
            2048,
            1152,
            &cruise_solid,
            1152,
            640,
            1024,
            576,
            32
        ));

        // 256x160 grid fallback ring also accepts tile-aligned cruise <-> inspect.
        let (cols, rows) = (256usize, 160usize);
        let base_grid = vec![100u8; cols * rows * 3];
        assert!(!roi_grid_mutated(
            &base_grid, 2048, 1152, &base_grid, 1152, 640, cols, rows, 1024, 576, 32
        ));
        assert!(!roi_grid_mutated(
            &base_grid, 1152, 640, &base_grid, 2048, 1152, cols, rows, 576, 320, 32
        ));
        // Wrong tile grid (1184x640 vs 1152x640) still fails closed.
        assert!(roi_grid_mutated(
            &base_grid, 1184, 640, &base_grid, 1152, 640, cols, rows, 576, 320, 32
        ));

        // Rounding-compensated inspect (2048x1122 <-> 1152x640) and non-16:9 Retina (2048x1330 <-> 1088x704) pass.
        assert!(matches_capture_sizes(2048, 1122, 1152, 640));
        assert!(matches_capture_sizes(1152, 640, 2048, 1122));
        assert!(matches_capture_sizes(2048, 1330, 1088, 704));
        assert!(matches_capture_sizes(1920, 1080, 1152, 640));
        assert!(!matches_capture_sizes(1184, 640, 1152, 640));
        assert!(!matches_capture_sizes(1280, 720, 1024, 1024));
        assert!(!matches_capture_sizes(0, 640, 1152, 640));

        // Defensive zero-budget/zero-tile and extreme-aspect/u32::MAX bounds do not wrap, panic, or spin.
        assert_eq!(aligned_frame_size(1920, 1080, 0, 32), (1920, 1080));
        assert_eq!(aligned_frame_size(1920, 1080, 768, 0), (1920, 1080));
        assert_eq!(aligned_frame_size(u32::MAX, 1, 768, 1), (768, 1));
        let (max_w, max_h) = aligned_frame_size(u32::MAX, 1, u32::MAX, 1);
        assert!(u64::from(max_w) * u64::from(max_h) <= u64::from(u32::MAX));
        for (sw, sh) in [(u32::MAX, 3), (3, u32::MAX), (u32::MAX, u32::MAX)] {
            let (bw, bh) = aligned_frame_size(sw, sh, u32::MAX, 1);
            assert!(u64::from(bw) * u64::from(bh) <= u64::from(u32::MAX));
        }
        assert_eq!(aligned_cruise_size(3840, 2160), (1152, 640));
        assert_eq!(aligned_cruise_size(3440, 1440), (1312, 544));
        assert_eq!(aligned_cruise_size(2160, 3840), (640, 1152));
        assert_eq!(aligned_cruise_size(320, 240), (512, 384));
        assert_eq!(aligned_cruise_size(31, 29), (128, 128));

        // Unchanged UI button block rendered in normalized coordinates at inspect (2048x1152)
        // vs aligned cruise (1152x640) must not false-veto across the 1.25% tile-grid aspect stretch.
        let (cw, ch) = (1152u32, 640u32);
        let (iw, ih) = (2048u32, 1152u32);
        let make_pattern = |w: u32, h: u32| -> Vec<u8> {
            let mut buf = vec![0u8; (w * h * 4) as usize];
            for y in 0..h {
                let ny = (y as f64 + 0.5) / h as f64;
                for x in 0..w {
                    let nx = (x as f64 + 0.5) / w as f64;
                    let o = ((y * w + x) * 4) as usize;
                    let in_btn = (0.45..0.55).contains(&nx) && (0.45..0.55).contains(&ny);
                    let shade = if in_btn { 210u8 } else { 42u8 };
                    buf[o] = shade;
                    buf[o + 1] = shade;
                    buf[o + 2] = shade;
                    buf[o + 3] = 255;
                }
            }
            buf
        };
        let cruise_ui = make_pattern(cw, ch);
        let inspect_ui = make_pattern(iw, ih);
        assert!(
            !roi_patch_mutated_scaled(&inspect_ui, iw, ih, &cruise_ui, cw, ch, 1024, 576, 32),
            "unchanged UI button must not false-veto between 2048x1152 inspect and 1152x640 cruise"
        );
        assert!(
            !roi_patch_mutated_scaled(&cruise_ui, cw, ch, &inspect_ui, iw, ih, 576, 320, 32),
            "unchanged UI button must not false-veto between 1152x640 cruise and 2048x1152 inspect"
        );
    }
}
