//! Keep monitor pixels and their grid together. Local change detection can
//! accumulate drift, but wire ratios always compare adjacent emitted grids.

use std::sync::Arc;
use std::time::Instant;

use freefall_client_core::tile_diff::{
    CpuTileDiffer, DEFAULT_LUMA_THRESHOLD, DEFAULT_RGB_THRESHOLD, TILE_GRID_TILES, TileDiffSummary, TilePixelRect,
    compute_cpu_tile_diff,
};

use crate::frame::{self, Bgra};

#[derive(Clone)]
pub(crate) struct CachedFrame {
    pub(crate) image: Bgra,
    pub(crate) captured_at: Option<Instant>,
    grid: Option<(Vec<TilePixelRect>, Arc<TileDiffSummary>)>,
}

impl CachedFrame {
    pub(crate) fn new(
        image: Bgra,
        captured_at: Option<Instant>,
        grid: Option<(Vec<TilePixelRect>, TileDiffSummary)>,
    ) -> Self {
        Self {
            image,
            captured_at,
            grid: grid.map(|(mask, summary)| (mask, Arc::new(summary))),
        }
    }

    pub(crate) fn has_grid_for(&self, redacted: &[TilePixelRect]) -> bool {
        self.grid
            .as_ref()
            .is_some_and(|(cached_mask, _)| cached_mask.as_slice() == redacted)
    }

    pub(crate) fn monitor_view(
        &mut self,
        origin: [f64; 2],
        region: [f64; 4],
        redacted_global: &[[f64; 4]],
        cpu: Option<&mut CpuTileDiffer>,
    ) -> Result<(Bgra, Arc<TileDiffSummary>), String> {
        let mut image = frame::crop(&self.image, origin, region)?;
        let tile_redacted =
            frame::tile_redacted_rects([region[0], region[1]], image.width, image.height, redacted_global);
        if !tile_redacted.is_empty() {
            frame::redact_bgra_rects(&mut image, [region[0], region[1]], redacted_global);
        }
        // Reducing an already-polled CPU image must not stage a new local
        // baseline. Reuse the cached grid whenever the full frame and exact
        // redaction mask match so Arc::ptr_eq preserves static heartbeats
        // without ever leaking an outdated mask.
        let full = (image.width, image.height) == (self.image.width, self.image.height);
        let grid = if let Some(cpu) = cpu {
            cpu.evaluate(&image.data, image.width, image.height, &tile_redacted, None)
        } else if full
            && let Some((cached_mask, grid)) = &self.grid
            && cached_mask.as_slice() == tile_redacted.as_slice()
        {
            return Ok((image, Arc::clone(grid)));
        } else {
            compute_cpu_tile_diff(
                &image.data,
                image.width,
                image.height,
                &tile_redacted,
                None,
                None,
                None,
                None,
            )
        };
        let grid = Arc::new(grid);
        if full {
            self.grid = Some((tile_redacted, Arc::clone(&grid)));
        }
        Ok((image, grid))
    }
}

#[derive(Default)]
pub(crate) struct SentTiles {
    previous: Option<Arc<TileDiffSummary>>,
    previous_source: Option<Arc<TileDiffSummary>>,
    pending: Option<Arc<TileDiffSummary>>,
    pending_source: Option<Arc<TileDiffSummary>>,
}

impl SentTiles {
    #[cfg(test)]
    pub(crate) fn stage(&mut self, grid: Arc<TileDiffSummary>) {
        let source = Arc::clone(&grid);
        self.stage_with_source(grid, source);
    }

    pub(crate) fn stage_with_source(&mut self, grid: Arc<TileDiffSummary>, source: Arc<TileDiffSummary>) {
        self.pending = Some(grid);
        self.pending_source = Some(source);
    }

    pub(crate) fn summary(&self) -> Option<TileDiffSummary> {
        let grid = self.pending.as_ref()?;
        let same_frame = self.previous.as_ref().is_some_and(|prev| Arc::ptr_eq(prev, grid))
            || self
                .previous_source
                .as_ref()
                .zip(self.pending_source.as_ref())
                .is_some_and(|(prev, cur)| Arc::ptr_eq(prev, cur));
        if same_frame {
            return Some(grid.as_unchanged());
        }
        let mut out = (**grid).clone();
        if let Some(prev) = &self.previous {
            let rgb = grid
                .rgb
                .chunks_exact(3)
                .zip(prev.rgb.chunks_exact(3))
                .filter(|(a, b)| (0..3).any(|c| a[c].abs_diff(b[c]) >= DEFAULT_RGB_THRESHOLD))
                .count();
            let luma = grid
                .luma
                .iter()
                .zip(&prev.luma)
                .filter(|(a, b)| a.abs_diff(**b) >= DEFAULT_LUMA_THRESHOLD)
                .count();
            out.rgb_change_ratio = rgb as f64 / TILE_GRID_TILES as f64;
            out.luma_change_ratio = luma as f64 / TILE_GRID_TILES as f64;
            // Local drift baseline may still match an earlier frame while adjacent
            // emitted grids clearly differ (e.g. 140 -> 151 -> 131). Preserve the
            // change signal so downstream never treats an empty local diff as static.
            if (rgb > 0 || luma > 0) && out.diff_tiles.is_empty() && !out.diff_tile_overflow {
                out.changed = true;
                out.diff_tile_overflow = true;
            }
        } else {
            out.rgb_change_ratio = 1.0;
            out.luma_change_ratio = 1.0;
            if out.diff_tiles.is_empty() {
                out.diff_tile_overflow = true;
            }
        }
        Some(out)
    }

    pub(crate) fn commit(&mut self) {
        if let Some(grid) = self.pending.take() {
            self.previous = Some(grid);
            self.previous_source = self.pending_source.take();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn flat(value: u8) -> Bgra {
        let mut image = Bgra::black(64, 64);
        for px in image.data.chunks_exact_mut(4) {
            px[..3].fill(value);
        }
        image
    }

    fn sample(cpu: &mut CpuTileDiffer, image: &Bgra) -> TileDiffSummary {
        cpu.evaluate(&image.data, image.width, image.height, &[], None)
    }

    fn stage(sent: &mut SentTiles, grid: Arc<TileDiffSummary>) -> TileDiffSummary {
        sent.stage(grid);
        sent.summary().unwrap()
    }

    #[test]
    fn cpu_sample_followed_by_an_empty_poll_keeps_the_new_pixels_and_grid_together() {
        let mut cpu = CpuTileDiffer::new();
        let mut sent = SentTiles::default();
        for value in [20, 217] {
            // A local poll has already replaced the WGC image before grab.
            let mut cached = CachedFrame::new(flat(value), None, None);
            let region = [0.0, 0.0, 64.0, 64.0];
            let local = (value == 20).then_some(&mut cpu);
            let (image, grid) = cached.monitor_view([0.0, 0.0], region, &[], local).unwrap();
            assert_eq!(image, flat(value));
            assert_eq!(cached.captured_at, None);
            assert_eq!(grid.rgb, vec![value; 3072]);
            assert_eq!(stage(&mut sent, grid.clone()).rgb_change_ratio, 1.0);
            sent.commit();
            cpu.commit();

            let (_, repeat) = cached.monitor_view([0.0, 0.0], region, &[], None).unwrap();
            assert!(Arc::ptr_eq(&grid, &repeat));
            let heartbeat = stage(&mut sent, repeat);
            assert_eq!((heartbeat.rgb_change_ratio, heartbeat.changed_rect), (0.0, None));
            sent.commit();
        }
    }

    #[test]
    fn full_monitor_gpu_grid_cannot_describe_even_a_one_pixel_crop() {
        let mut image = flat(0);
        for row in image.data.chunks_exact_mut(64 * 4) {
            row[..3].fill(255);
        }
        let gpu = sample(&mut CpuTileDiffer::new(), &image);
        let mut cached = CachedFrame::new(image, None, Some((Vec::new(), gpu)));
        let full = [0.0, 0.0, 64.0, 64.0];
        let (_, first) = cached.monitor_view([0.0, 0.0], full, &[], None).unwrap();
        assert!(first.rgb[0] > 0);
        let (crop, reduced) = cached
            .monitor_view([0.0, 0.0], [1.0, 0.0, 63.0, 64.0], &[], None)
            .unwrap();
        assert_eq!(crop, Bgra::black(63, 64));
        assert_eq!(reduced.rgb, vec![0; 3072]);
        let (_, last) = cached.monitor_view([0.0, 0.0], full, &[], None).unwrap();
        assert!(Arc::ptr_eq(&first, &last));
    }

    #[test]
    fn redacted_monitor_view_blacks_out_pixels_and_bypasses_unredacted_cached_grid() {
        let image = flat(220);
        let gpu = sample(&mut CpuTileDiffer::new(), &image);
        let mut cached = CachedFrame::new(image, None, Some((Vec::new(), gpu)));
        let full = [0.0, 0.0, 64.0, 64.0];
        let (masked, grid) = cached.monitor_view([0.0, 0.0], full, &[full], None).unwrap();
        assert_eq!(masked, Bgra::black(64, 64));
        assert_eq!(grid.rgb, vec![0; 3072]);
    }

    #[test]
    fn wire_ratios_follow_adjacent_emissions_without_rebasing_local_drift() {
        for (values, expected) in [([100, 107, 113], 0.0), ([140, 151, 131], 1.0)] {
            let mut cpu = CpuTileDiffer::new();
            let mut sent = SentTiles::default();
            for value in &values[..2] {
                stage(&mut sent, Arc::new(sample(&mut cpu, &flat(*value))));
                cpu.commit();
                sent.commit();
            }
            let local = sample(&mut cpu, &flat(values[2]));
            assert_eq!(local.rgb_change_ratio, 1.0 - expected);
            let wire = stage(&mut sent, Arc::new(local));
            assert_eq!((wire.rgb_change_ratio, wire.luma_change_ratio), (expected, expected));
            if expected > 0.0 {
                assert!(wire.changed);
                assert!(wire.diff_tile_overflow || !wire.diff_tiles.is_empty());
            }
        }
    }

    #[test]
    fn failed_delivery_and_backend_switch_preserve_the_last_sent_grid() {
        let mut sent = SentTiles::default();
        let grid = |value| Arc::new(sample(&mut CpuTileDiffer::new(), &flat(value)));
        stage(&mut sent, grid(70));
        sent.commit();
        // A fresh grab or GPU fallback supersedes an uncommitted send.
        stage(&mut sent, grid(220));
        let wire = stage(&mut sent, grid(71));
        assert_eq!(wire.rgb_change_ratio, 0.0);
        sent.commit();
        sent.commit();
        let mut red = flat(71);
        for px in red.data.chunks_exact_mut(4) {
            px[2] += 12;
        }
        let rgb = Arc::new(sample(&mut CpuTileDiffer::new(), &red));
        sent.stage(rgb);
        let wire = sent.summary().unwrap();
        assert_eq!((wire.rgb_change_ratio, wire.luma_change_ratio), (1.0, 0.0));
        sent = SentTiles::default();
        assert!(sent.summary().is_none());
        assert_eq!(stage(&mut sent, grid(71)).rgb_change_ratio, 1.0);
    }

    #[test]
    fn downscaled_heartbeat_keeps_unchanged_semantics_via_source_arc_identity() {
        let mut cpu = CpuTileDiffer::new();
        let mut sent = SentTiles::default();
        let first = Arc::new(sample(&mut cpu, &flat(40)));
        cpu.commit();
        sent.stage_with_source(Arc::clone(&first), Arc::clone(&first));
        sent.commit();

        let mut changed = sample(&mut cpu, &flat(200));
        changed.changed = true;
        changed.diff_tile_overflow = true;
        let source_arc = Arc::new(changed);

        // First emission of changed frame (downscaled clone with fresh Arc).
        let scaled_1 = Arc::new((*source_arc).clone());
        sent.stage_with_source(scaled_1, Arc::clone(&source_arc));
        let wire_1 = sent.summary().unwrap();
        assert!(wire_1.changed);
        sent.commit();

        // Static heartbeat re-encodes the exact same CachedFrame source_arc into a new scaled Arc:
        // must report unchanged with cleared diff_tiles/overflow.
        let scaled_2 = Arc::new((*source_arc).clone());
        sent.stage_with_source(scaled_2, Arc::clone(&source_arc));
        let wire_2 = sent.summary().unwrap();
        assert!(!wire_2.changed);
        assert_eq!((wire_2.rgb_change_ratio, wire_2.luma_change_ratio), (0.0, 0.0));
        assert!(wire_2.diff_tiles.is_empty());
        assert!(!wire_2.diff_tile_overflow);
    }

    #[test]
    fn cached_frame_reuses_same_mask_arc_and_invalidates_on_mask_change() {
        let image = flat(180);
        let mask_rect = [10.0, 10.0, 20.0, 12.0];
        let tile_mask = frame::tile_redacted_rects([0.0, 0.0], 64, 64, &[mask_rect]);
        let mut gpu = sample(&mut CpuTileDiffer::new(), &image);
        gpu.changed = true;
        gpu.diff_tile_overflow = true;

        let mut cached = CachedFrame::new(image, None, Some((tile_mask.clone(), gpu)));
        assert!(cached.has_grid_for(&tile_mask));
        assert!(!cached.has_grid_for(&[]));

        let full = [0.0, 0.0, 64.0, 64.0];
        let (_, g1) = cached.monitor_view([0.0, 0.0], full, &[mask_rect], None).unwrap();
        let (_, g2) = cached.monitor_view([0.0, 0.0], full, &[mask_rect], None).unwrap();
        assert!(Arc::ptr_eq(&g1, &g2), "identical mask must reuse exact Arc");

        // Clearing password redaction invalidates cached masked grid and recomputes unredacted grid.
        let (_, g_clear) = cached.monitor_view([0.0, 0.0], full, &[], None).unwrap();
        assert!(!Arc::ptr_eq(&g1, &g_clear));
        assert!(cached.has_grid_for(&[]));
    }
}
