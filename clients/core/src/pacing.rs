//! Pure, OS-neutral local change detection ([`FrameGate`]) and encoding pacer
//! ([`FramePacer`]) for high-frequency (~30 FPS) local screen sampling with
//! capped (4 FPS) JPEG encoding and trailing recapture.
//!
//! Modeled after macOS PR #350:
//! - Sample locally at ~30 FPS (`LOCAL_SAMPLE_INTERVAL = 33 ms`) using a cheap
//!   256x160 3-plane color grid (`diff` without advancing baseline).
//! - Pace JPEG encoding and uploads to at most 4 FPS (`min_interval = 250 ms`),
//!   so continuous 30–60 FPS video/animations never saturate CPU or bandwidth.
//! - Record only a trailing recapture *intent* (`has_pending`) during cooldown
//!   (never cache unmasked raw pixels across callbacks); when cooldown expires,
//!   re-capture fresh pixels through current window filters and privacy guards.
//! - Separate post-action verification (`action_boundary`, allows unchanged
//!   frames once `captured_at > posted_at`) from user/voice turn boundaries
//!   (`change_boundary`, flushes changed frames immediately).
//! - Heartbeats (`1.0 s`) never reset the `FrameGate` baseline so slow gradual
//!   changes accumulate and are eventually detected.

use std::time::{Duration, Instant};

/// Target local sampling period (~30 FPS) when high-frequency sampling is active.
pub const LOCAL_SAMPLE_INTERVAL: Duration = Duration::from_millis(33);
/// Minimum interval between encoded/uploaded frames (4 FPS max).
pub const DEFAULT_MIN_INTERVAL: Duration = Duration::from_millis(250);
/// Minimum spacing between successive changed frames during post-action
/// verification (1:1 with macOS `FramePacer.verificationMinInterval = 0.06` / #717)
/// so multi-stage UI transitions upload promptly without waiting for 250 ms
/// cruise cadence while staying above backend settle-step (45 ms).
pub const DEFAULT_VERIFICATION_MIN_INTERVAL: Duration = Duration::from_millis(60);
/// Maximum duration post-action verification stays armed before auto-expiring
/// back to cruise pacing if a turn stalls or disconnects (1:1 with macOS `3.5 s`).
pub const DEFAULT_VERIFICATION_WINDOW: Duration = Duration::from_millis(3500);
/// Maximum time between frames on a completely static screen (1 Hz heartbeat).
pub const DEFAULT_HEARTBEAT: Duration = Duration::from_secs(1);

/// Dense 256x160 sample grid (roughly 1 point every ~5 px on a 1280 px frame),
/// storing all three BGR/RGB color planes so isoluminant status changes
/// (e.g. red -> green indicator) are still detected.
#[derive(Debug, Clone)]
pub struct FrameGate {
    threshold: i16,
    last: Option<Vec<u8>>,
}

impl Default for FrameGate {
    fn default() -> Self {
        Self::new(Self::DEFAULT_THRESHOLD)
    }
}

impl FrameGate {
    pub const COLS: usize = 256;
    pub const ROWS: usize = 160;
    pub const DEFAULT_THRESHOLD: i16 = 6;

    pub fn new(threshold: i16) -> Self {
        Self {
            threshold: threshold.max(0),
            last: None,
        }
    }

    /// Sample a 3-plane color grid (`3 * COLS * ROWS` bytes) from packed 8-bit
    /// BGRA (or RGBA) pixels at cell centers. Alpha is ignored.
    pub fn sample_bgra(bgra: &[u8], width: u32, height: u32) -> Vec<u8> {
        Self::sample_bgra_region(bgra, width, height, [0, 0, width, height])
    }

    /// Zero-copy regional sampling directly from a full-size BGRA surface
    /// without allocating a cropped copy or downscaling. `region` is
    /// `[x, y, w, h]` clamped to `width x height`.
    pub fn sample_bgra_region(bgra: &[u8], width: u32, height: u32, region: [u32; 4]) -> Vec<u8> {
        let w = width as usize;
        let h = height as usize;
        let cells = Self::COLS * Self::ROWS;
        let mut out = vec![0u8; cells * 3];
        if w == 0 || h == 0 || bgra.len() < w * h * 4 {
            return out;
        }
        let rx = (region[0] as usize).min(w.saturating_sub(1));
        let ry = (region[1] as usize).min(h.saturating_sub(1));
        let rw = (region[2] as usize).min(w - rx);
        let rh = (region[3] as usize).min(h - ry);
        if rw == 0 || rh == 0 {
            return out;
        }
        let mut xs = [0usize; Self::COLS];
        for (c, slot) in xs.iter_mut().enumerate() {
            let px = rx + ((c * rw + rw / 2) / Self::COLS).min(rw - 1);
            *slot = px * 4;
        }
        let row_stride = w * 4;
        for r in 0..Self::ROWS {
            let py = ry + ((r * rh + rh / 2) / Self::ROWS).min(rh - 1);
            let row_base = py * row_stride;
            let cell_row = r * Self::COLS;
            for (c, &ox) in xs.iter().enumerate() {
                let off = row_base + ox;
                let idx = cell_row + c;
                out[idx] = bgra[off];
                out[idx + cells] = bgra[off + 1];
                out[idx + cells * 2] = bgra[off + 2];
            }
        }
        out
    }

    /// Compare `grid` against the last committed baseline WITHOUT advancing
    /// `last`. Returns `None` when unchanged, or `Some([x, y, w, h])` in
    /// `width x height` frame pixels when at least one cell moved by more than
    /// `threshold`.
    pub fn diff(&self, grid: &[u8], width: u32, height: u32) -> Option<[i64; 4]> {
        let Some(prev) = self.last.as_deref() else {
            return Some([0, 0, i64::from(width), i64::from(height)]);
        };
        if prev.len() != grid.len() || grid.is_empty() {
            return Some([0, 0, i64::from(width), i64::from(height)]);
        }
        let limit = self.threshold;
        let cols = Self::COLS;
        let rows = Self::ROWS;
        let cells = cols * rows;
        let mut min_c = usize::MAX;
        let mut min_r = usize::MAX;
        let mut max_c: isize = -1;
        let mut max_r: isize = -1;

        for (i, (&cur, &old)) in grid.iter().zip(prev.iter()).enumerate() {
            let delta = i16::from(cur) - i16::from(old);
            if delta > limit || delta < -limit {
                let cell = i % cells;
                let r = cell / cols;
                let c = cell % cols;
                if c < min_c {
                    min_c = c;
                }
                if c as isize > max_c {
                    max_c = c as isize;
                }
                if r < min_r {
                    min_r = r;
                }
                if r as isize > max_r {
                    max_r = r as isize;
                }
            }
        }
        if max_c < 0 || max_r < 0 {
            return None;
        }
        // The right/bottom edges are exclusive. Round outwards so fractional
        // cells always include the pixel sampled by sample_bgra_region.
        let x = (min_c as u64 * u64::from(width) / cols as u64) as i64;
        let y = (min_r as u64 * u64::from(height) / rows as u64) as i64;
        let right = ((max_c as u64 + 1) * u64::from(width)).div_ceil(cols as u64) as i64;
        let bottom = ((max_r as u64 + 1) * u64::from(height)).div_ceil(rows as u64) as i64;
        Some([x, y, (right - x).max(1), (bottom - y).max(1)])
    }

    /// Commit `grid` as the new baseline ONLY after a changed/initial frame
    /// has actually been sent. Never call on unchanged heartbeats.
    pub fn commit(&mut self, grid: Vec<u8>) {
        self.last = Some(grid);
    }

    /// Convenience helper: `diff` and immediately `commit` when changed.
    pub fn feed(&mut self, grid: Vec<u8>, width: u32, height: u32) -> Option<[i64; 4]> {
        let rect = self.diff(&grid, width, height)?;
        self.commit(grid);
        Some(rect)
    }

    pub fn has_baseline(&self) -> bool {
        self.last.is_some()
    }

    pub fn reset(&mut self) {
        self.last = None;
    }
}

/// Decision returned by [`FramePacer::on_sample`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Decision {
    /// Encode and send a freshly captured frame immediately.
    SendNow,
    /// Skip encoding now, remember a trailing recapture intent, and wake after
    /// the given remaining cooldown delay.
    DeferUntil(Duration),
    /// Skip encoding now; `clear_pending` indicates an earlier pending change
    /// has been superseded (e.g. pixels reverted back to baseline).
    Skip { clear_pending: bool },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct Boundary {
    after: Option<Instant>,
}

impl Boundary {
    fn satisfied(self, captured: Option<Instant>) -> bool {
        match (self.after, captured) {
            (None, _) => true,
            (Some(_), None) => false,
            (Some(after), Some(time)) => time > after,
        }
    }
}

/// Pure pacing state machine for 30 FPS local sampling + 4 FPS max encoding +
/// trailing recapture + dual action/change VIP boundaries + 60 ms post-action
/// verification capture window (#717).
#[derive(Debug, Clone)]
pub struct FramePacer {
    pub min_interval: Duration,
    pub verification_min_interval: Duration,
    pub verification_window: Duration,
    pub heartbeat: Duration,
    change_boundary: Option<Boundary>,
    action_boundary: Option<Boundary>,
    /// Armed when a real action completes and kept active across unchanged
    /// quiet proof frames so subsequent multi-stage UI repaints emit `SendNow`
    /// at `verification_min_interval` (60 ms) up to `verification_window` (3.5 s).
    verification_boundary: Option<Boundary>,
    verification_expires_at: Option<Instant>,
    last_verification_change_at: Option<Instant>,
    has_pending: bool,
    pending_captured: Option<Instant>,
    last_sent: Option<Instant>,
    last_attempt: Option<Instant>,
}

impl Default for FramePacer {
    fn default() -> Self {
        Self::new(DEFAULT_MIN_INTERVAL, DEFAULT_HEARTBEAT)
    }
}

impl FramePacer {
    pub fn new(min_interval: Duration, heartbeat: Duration) -> Self {
        Self {
            min_interval,
            verification_min_interval: DEFAULT_VERIFICATION_MIN_INTERVAL,
            verification_window: DEFAULT_VERIFICATION_WINDOW,
            heartbeat,
            change_boundary: None,
            action_boundary: None,
            verification_boundary: None,
            verification_expires_at: None,
            last_verification_change_at: None,
            has_pending: false,
            pending_captured: None,
            last_sent: None,
            last_attempt: None,
        }
    }

    pub fn has_pending(&self) -> bool {
        self.has_pending
    }

    pub fn has_action_boundary(&self) -> bool {
        self.action_boundary.is_some()
    }

    pub fn has_verification_boundary(&self) -> bool {
        self.verification_boundary.is_some()
    }

    /// Arm post-action verification change capture without requesting a quiet fallback frame.
    pub fn note_verification(&mut self, after: Option<Instant>) {
        let prev = self.verification_boundary.and_then(|b| b.after);
        self.verification_boundary = Some(Boundary {
            after: later(prev, after),
        });
        self.verification_expires_at = None;
        self.last_verification_change_at = None;
    }

    /// Exit post-action verification mode (new turn idle, task ended, or stopped).
    pub fn end_verification(&mut self) {
        self.verification_boundary = None;
        self.verification_expires_at = None;
        self.last_verification_change_at = None;
    }

    /// Record a post-action boundary (`allow_unchanged = true`) or a user/voice
    /// boundary (`allow_unchanged = false`). Returns `true` when an already
    /// pending cooled-down change already satisfies the boundary and should be
    /// flushed immediately via a fresh recapture.
    pub fn note_boundary(&mut self, after: Option<Instant>, allow_unchanged: bool) -> bool {
        self.note_boundary_with_verification(after, allow_unchanged, false)
    }

    /// Record a boundary and optionally arm the 60 ms post-action verification
    /// capture window (1:1 with macOS `FramePacer.noteBoundary(armVerification:)`).
    pub fn note_boundary_with_verification(
        &mut self,
        after: Option<Instant>,
        allow_unchanged: bool,
        arm_verification: bool,
    ) -> bool {
        let incoming = Boundary { after };
        // A pending recapture is not a delivered frame: keep action_boundary
        // armed until note_sent confirms a delivered frame strictly after `after`.
        if allow_unchanged {
            let prev = self.action_boundary.and_then(|b| b.after);
            self.action_boundary = Some(Boundary {
                after: later(prev, after),
            });
        }
        if arm_verification {
            self.note_verification(after);
        }
        if self.has_pending && incoming.satisfied(self.pending_captured) {
            if self.change_boundary.is_some_and(|b| b.satisfied(self.pending_captured)) {
                self.change_boundary = None;
            }
            self.has_pending = false;
            self.pending_captured = None;
            return true;
        }
        if !allow_unchanged {
            let prev = self.change_boundary.and_then(|b| b.after);
            self.change_boundary = Some(Boundary {
                after: later(prev, after),
            });
        }
        false
    }

    fn expire_verification_if_needed(&mut self, now: Instant) {
        if self.verification_boundary.is_some() {
            if let Some(expires) = self.verification_expires_at {
                if now >= expires {
                    self.end_verification();
                }
            } else {
                self.verification_expires_at = Some(now + self.verification_window);
            }
        }
    }

    /// Decide whether a freshly sampled frame at `now` should be encoded/sent
    /// immediately, deferred for trailing recapture, or skipped.
    pub fn on_sample(&mut self, changed: bool, now: Instant, captured: Option<Instant>, after_hold: bool) -> Decision {
        if after_hold {
            self.change_boundary = None;
            self.action_boundary = None;
            self.end_verification();
            self.has_pending = false;
            self.pending_captured = None;
            return Decision::SendNow;
        }
        self.expire_verification_if_needed(now);
        let hit_action = self.action_boundary.is_some_and(|b| b.satisfied(captured));
        let hit_change = changed && self.change_boundary.is_some_and(|b| b.satisfied(captured));
        if hit_action || hit_change {
            self.clear_satisfied_change_boundary(captured);
            if changed && self.verification_boundary.is_some_and(|b| b.satisfied(captured)) {
                self.last_verification_change_at = Some(now);
            }
            self.has_pending = false;
            self.pending_captured = None;
            return Decision::SendNow;
        }
        if changed && self.verification_boundary.is_some_and(|b| b.satisfied(captured)) {
            let floor = self.min_interval.min(self.verification_min_interval);
            let elapsed = self
                .last_verification_change_at
                .map_or(Duration::MAX, |t| now.saturating_duration_since(t));
            if elapsed >= floor {
                self.clear_satisfied_change_boundary(captured);
                self.last_verification_change_at = Some(now);
                self.has_pending = false;
                self.pending_captured = None;
                return Decision::SendNow;
            }
            self.has_pending = true;
            self.pending_captured = later(self.pending_captured, captured);
            let delay = floor.saturating_sub(elapsed).max(Duration::from_millis(1));
            return Decision::DeferUntil(delay);
        }
        let sent_elapsed = self
            .last_sent
            .map_or(Duration::MAX, |t| now.saturating_duration_since(t));
        let recent_attempt = later(self.last_sent, self.last_attempt);
        let pace_elapsed = recent_attempt.map_or(Duration::MAX, |t| now.saturating_duration_since(t));

        if changed {
            if pace_elapsed >= self.min_interval {
                self.clear_satisfied_change_boundary(captured);
                self.has_pending = false;
                self.pending_captured = None;
                return Decision::SendNow;
            }
            self.has_pending = true;
            self.pending_captured = later(self.pending_captured, captured);
            let delay = self
                .min_interval
                .saturating_sub(pace_elapsed)
                .max(Duration::from_millis(1));
            return Decision::DeferUntil(delay);
        }

        if sent_elapsed >= self.heartbeat && pace_elapsed >= self.min_interval {
            self.clear_satisfied_change_boundary(captured);
            self.has_pending = false;
            self.pending_captured = None;
            return Decision::SendNow;
        }

        let clear = self.has_pending;
        self.has_pending = false;
        self.pending_captured = None;
        Decision::Skip { clear_pending: clear }
    }

    /// Decide what to do on an idle poll (no new OS frame arrived from WGC).
    /// Unlike `on_sample(changed: false)`, an idle poll does NOT clear a
    /// pending trailing recapture intent — instead it flushes the trailing
    /// recapture once `min_interval` (or `verification_min_interval` while
    /// post-action verification is armed) elapses.
    pub fn on_idle(&mut self, now: Instant, last_captured: Option<Instant>) -> Decision {
        self.expire_verification_if_needed(now);
        let sent_elapsed = self
            .last_sent
            .map_or(Duration::MAX, |t| now.saturating_duration_since(t));
        let recent_attempt = later(self.last_sent, self.last_attempt);
        let pace_elapsed = recent_attempt.map_or(Duration::MAX, |t| now.saturating_duration_since(t));

        // 1) Trailing recapture due: an earlier change occurred during cooldown
        //    and the screen then went still -> recapture fresh pixels now.
        if self.has_pending {
            let cap = later(self.pending_captured, last_captured);
            if self.verification_boundary.is_some_and(|b| b.satisfied(cap)) {
                let floor = self.min_interval.min(self.verification_min_interval);
                let ver_elapsed = self
                    .last_verification_change_at
                    .map_or(Duration::MAX, |t| now.saturating_duration_since(t));
                if ver_elapsed >= floor {
                    self.clear_satisfied_change_boundary(cap);
                    self.last_verification_change_at = Some(now);
                    self.has_pending = false;
                    self.pending_captured = None;
                    return Decision::SendNow;
                }
                let delay = floor.saturating_sub(ver_elapsed).max(Duration::from_millis(1));
                return Decision::DeferUntil(delay);
            }
            if pace_elapsed >= self.min_interval {
                self.clear_satisfied_change_boundary(cap);
                self.has_pending = false;
                self.pending_captured = None;
                return Decision::SendNow;
            }
            let delay = self
                .min_interval
                .saturating_sub(pace_elapsed)
                .max(Duration::from_millis(1));
            return Decision::DeferUntil(delay);
        }

        // 2) Post-action boundary satisfied by an unchanged idle window once
        //    its capture timestamp (or bounded post-action fallback) confirms
        //    no visual change occurred after the action. Leave `action_boundary`
        //    armed until `note_sent` confirms the actually sent frame timestamp.
        if let Some(b) = self.action_boundary
            && b.satisfied(last_captured)
        {
            self.clear_satisfied_change_boundary(last_captured);
            return Decision::SendNow;
        }

        // 3) Regular heartbeat on a quiet screen.
        if sent_elapsed >= self.heartbeat && pace_elapsed >= self.min_interval {
            return Decision::SendNow;
        }

        Decision::Skip { clear_pending: false }
    }

    /// Time until the next scheduled flush (pending trailing recapture or
    /// heartbeat), used to bound the event loop's sleep timeout cleanly.
    pub fn next_due_in(&self, now: Instant) -> Option<Duration> {
        let recent_attempt = later(self.last_sent, self.last_attempt);
        let pace_elapsed = recent_attempt.map_or(Duration::MAX, |t| now.saturating_duration_since(t));
        if self.has_pending {
            let ver_active = self.verification_boundary.is_some_and(|b| {
                b.satisfied(self.pending_captured) && self.verification_expires_at.is_none_or(|exp| now < exp)
            });
            if ver_active {
                let floor = self.min_interval.min(self.verification_min_interval);
                let ver_elapsed = self
                    .last_verification_change_at
                    .map_or(Duration::MAX, |t| now.saturating_duration_since(t));
                return Some(floor.saturating_sub(ver_elapsed));
            }
            return Some(self.min_interval.saturating_sub(pace_elapsed));
        }
        let sent_elapsed = self
            .last_sent
            .map_or(Duration::MAX, |t| now.saturating_duration_since(t));
        let hb_left = self.heartbeat.saturating_sub(sent_elapsed);
        let pace_left = self.min_interval.saturating_sub(pace_elapsed);
        Some(hb_left.max(pace_left))
    }

    /// Record that a frame was actually sent at `now` (captured at `captured`).
    pub fn note_sent(&mut self, now: Instant, captured: Option<Instant>) {
        self.note_sent_changed(now, captured, None);
    }

    /// Record a sent frame, optionally noting when a changed frame was sent so
    /// verification spacing measures from the last real visual update.
    pub fn note_sent_changed(&mut self, now: Instant, captured: Option<Instant>, changed_at: Option<Instant>) {
        self.last_sent = Some(now);
        self.last_attempt = Some(now);
        self.clear_satisfied_boundaries(captured);
        if let Some(at) = changed_at
            && self.verification_boundary.is_some_and(|b| b.satisfied(captured))
        {
            self.last_verification_change_at = Some(at);
        }
        self.has_pending = false;
        self.pending_captured = None;
    }

    /// Record a capture/encode attempt (even if it failed or sent no frame)
    /// so we never spin in a tight loop on persistent errors.
    pub fn note_attempt(&mut self, now: Instant) {
        self.last_attempt = Some(now);
    }

    pub fn consume_idle_boundary(&mut self, captured: Option<Instant>) -> bool {
        if let Some(b) = self.action_boundary
            && b.satisfied(captured)
        {
            self.clear_satisfied_boundaries(captured);
            return true;
        }
        false
    }

    pub fn clear_pending(&mut self) {
        self.has_pending = false;
        self.pending_captured = None;
    }

    pub fn reset(&mut self) {
        self.change_boundary = None;
        self.action_boundary = None;
        self.end_verification();
        self.has_pending = false;
        self.pending_captured = None;
        self.last_sent = None;
        self.last_attempt = None;
    }

    fn clear_satisfied_change_boundary(&mut self, captured: Option<Instant>) {
        if self.change_boundary.is_some_and(|b| b.satisfied(captured)) {
            self.change_boundary = None;
        }
    }

    fn clear_satisfied_boundaries(&mut self, captured: Option<Instant>) {
        if self.action_boundary.is_some_and(|b| b.satisfied(captured)) {
            self.action_boundary = None;
        }
        self.clear_satisfied_change_boundary(captured);
    }
}

fn later(a: Option<Instant>, b: Option<Instant>) -> Option<Instant> {
    match (a, b) {
        (Some(x), Some(y)) => Some(x.max(y)),
        (Some(x), None) | (None, Some(x)) => Some(x),
        (None, None) => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn solid_bgra(w: u32, h: u32, b: u8, g: u8, r: u8) -> Vec<u8> {
        let mut out = Vec::with_capacity((w * h * 4) as usize);
        for _ in 0..(w * h) {
            out.extend_from_slice(&[b, g, r, 255]);
        }
        out
    }

    fn paint_patch(buf: &mut [u8], w: u32, rect: [u32; 4], bgr: [u8; 3]) {
        for y in rect[1]..(rect[1] + rect[3]) {
            for x in rect[0]..(rect[0] + rect[2]) {
                let off = ((y * w + x) * 4) as usize;
                buf[off] = bgr[0];
                buf[off + 1] = bgr[1];
                buf[off + 2] = bgr[2];
            }
        }
    }

    #[test]
    fn frame_gate_detects_small_and_isoluminant_color_changes_without_advancing_on_diff() {
        let (w, h) = (1280, 800);
        let mut gate = FrameGate::default();
        let base = solid_bgra(w, h, 80, 80, 80);
        let g0 = FrameGate::sample_bgra(&base, w, h);
        // First diff reports full frame but does NOT commit baseline yet.
        assert_eq!(gate.diff(&g0, w, h), Some([0, 0, 1280, 800]));
        assert!(!gate.has_baseline());
        gate.commit(g0);
        assert_eq!(gate.diff(&FrameGate::sample_bgra(&base, w, h), w, h), None);

        // Small 10x10 patch at (600, 300) changes color.
        let mut changed = base.clone();
        paint_patch(&mut changed, w, [600, 300, 10, 10], [20, 180, 20]);
        let g1 = FrameGate::sample_bgra(&changed, w, h);
        let rect = gate.diff(&g1, w, h).expect("small patch must be detected");
        assert!(rect[0] <= 610 && rect[0] + rect[2] >= 600);
        assert!(rect[1] <= 310 && rect[1] + rect[3] >= 300);

        // Isoluminant red vs green status indicator: same approximate luma (~76),
        // completely different RGB channels -> detected by 3-plane grid!
        let red_bg = solid_bgra(w, h, 0, 0, 255);
        gate.commit(FrameGate::sample_bgra(&red_bg, w, h));
        let mut green_patch = red_bg.clone();
        paint_patch(&mut green_patch, w, [100, 100, 16, 16], [0, 129, 0]);
        assert!(
            gate.diff(&FrameGate::sample_bgra(&green_patch, w, h), w, h).is_some(),
            "3-plane grid must catch isoluminant red->green flip"
        );
    }

    #[test]
    fn diff_bounds_contain_changed_sample_in_fractional_cells() {
        let (w, h) = (320, 200);
        let mut gate = FrameGate::default();
        let base = solid_bgra(w, h, 0, 0, 0);
        gate.commit(FrameGate::sample_bgra(&base, w, h));
        for (px, py) in [(3, 3), (13, 3), (3, 13), (319, 199)] {
            let mut changed = base.clone();
            paint_patch(&mut changed, w, [px, py, 1, 1], [255, 0, 0]);
            let grid = FrameGate::sample_bgra(&changed, w, h);
            let [x, y, width, height] = gate.diff(&grid, w, h).unwrap();
            assert!((x..x + width).contains(&i64::from(px)));
            assert!((y..y + height).contains(&i64::from(py)));
            assert!(x + width <= i64::from(w) && y + height <= i64::from(h));
        }
    }

    #[test]
    fn gradual_change_accumulates_across_heartbeats_because_heartbeat_does_not_commit() {
        let (w, h) = (640, 400);
        let mut gate = FrameGate::new(6);
        let base = solid_bgra(w, h, 50, 50, 50);
        gate.commit(FrameGate::sample_bgra(&base, w, h));

        // Frame drifts by +3 per heartbeat (below threshold=6 each step).
        let step1 = solid_bgra(w, h, 53, 53, 53);
        let g1 = FrameGate::sample_bgra(&step1, w, h);
        assert_eq!(gate.diff(&g1, w, h), None);
        // Heartbeat fires here, does NOT call gate.commit(g1)!

        let step2 = solid_bgra(w, h, 56, 56, 56);
        let g2 = FrameGate::sample_bgra(&step2, w, h);
        assert_eq!(gate.diff(&g2, w, h), None); // delta == 6 (not > 6)

        let step3 = solid_bgra(w, h, 59, 59, 59);
        let g3 = FrameGate::sample_bgra(&step3, w, h);
        assert!(
            gate.diff(&g3, w, h).is_some(),
            "cumulative +9 drift must trigger once > threshold"
        );
    }

    #[test]
    fn continuous_30fps_video_encodes_at_most_4_immediate_plus_1_trailing_recapture() {
        let mut pacer = FramePacer::new(Duration::from_millis(250), Duration::from_secs(1));
        let t0 = Instant::now();
        let mut immediate_sends = 0usize;
        let mut trailing_sends = 0usize;

        // Simulate 1 full second of 30 FPS continuous changes (e.g. video playback).
        for i in 0..30u64 {
            let now = t0 + Duration::from_millis(i * 33);
            match pacer.on_sample(true, now, Some(now), false) {
                Decision::SendNow => {
                    immediate_sends += 1;
                    pacer.note_sent(now, Some(now));
                }
                Decision::DeferUntil(_) => {}
                Decision::Skip { .. } => panic!("changed frame must never skip"),
            }
        }
        // Video stops at t=957ms; at cooldown expiry, trailing recapture fires once!
        assert_eq!(immediate_sends, 4, "1s of 30fps video must cap at 4 immediate encodes");
        assert!(
            pacer.has_pending(),
            "last change during final cooldown must remain pending"
        );

        let after_cooldown = t0 + Duration::from_millis(1060);
        assert_eq!(
            pacer.on_idle(after_cooldown, Some(t0 + Duration::from_millis(957))),
            Decision::SendNow
        );
        trailing_sends += 1;
        pacer.note_sent(after_cooldown, Some(after_cooldown));
        assert_eq!(trailing_sends, 1);
        assert!(!pacer.has_pending());
    }

    #[test]
    fn post_action_boundary_bypasses_cooldown_only_for_frames_captured_strictly_after_action() {
        let mut pacer = FramePacer::new(Duration::from_millis(250), Duration::from_secs(1));
        let t0 = Instant::now();

        // Send initial frame at t=0.
        assert_eq!(pacer.on_sample(true, t0, Some(t0), false), Decision::SendNow);
        pacer.note_sent(t0, Some(t0));

        // Action posted at t=40ms (well inside 250ms cooldown).
        let posted = t0 + Duration::from_millis(40);
        assert!(!pacer.note_boundary(Some(posted), true));

        // Pre-action, equal-timestamp, and unknown-timestamp frames must NOT satisfy action boundary.
        for bad_cap in [Some(t0 + Duration::from_millis(30)), Some(posted), None] {
            assert!(matches!(
                pacer.on_sample(false, t0 + Duration::from_millis(45), bad_cap, false),
                Decision::Skip { .. }
            ));
            assert!(pacer.has_action_boundary());
        }

        // Fresh frame captured strictly AFTER action (t=50ms) bypasses 250ms cooldown IMMEDIATELY,
        // even when screen did not visually change (`changed = false`)!
        let fresh_cap = t0 + Duration::from_millis(50);
        assert_eq!(
            pacer.on_sample(false, t0 + Duration::from_millis(60), Some(fresh_cap), false),
            Decision::SendNow
        );
        pacer.note_sent(t0 + Duration::from_millis(60), Some(fresh_cap));
        assert!(!pacer.has_action_boundary());
    }

    #[test]
    fn pending_flush_keeps_action_boundary_armed_until_post_action_frame_is_delivered() {
        let mut pacer = FramePacer::new(Duration::from_millis(250), Duration::from_secs(1));
        let t0 = Instant::now();
        pacer.note_sent(t0, Some(t0));

        // Screen changes at t=80ms -> deferred inside cooldown.
        let t80 = t0 + Duration::from_millis(80);
        assert!(matches!(
            pacer.on_sample(true, t80, Some(t80), false),
            Decision::DeferUntil(_)
        ));
        // Action posted at t=60ms (before pending t=80ms): flushes pending, but
        // keeps action_boundary armed until note_sent confirms captured > 60ms.
        let posted = t0 + Duration::from_millis(60);
        assert!(pacer.note_boundary(Some(posted), true));
        assert!(pacer.has_action_boundary());

        // If the flushed grab actually returned a stale/unavailable timestamp,
        // action_boundary remains armed!
        pacer.note_sent(t0 + Duration::from_millis(90), None);
        assert!(pacer.has_action_boundary());
        pacer.note_sent(t0 + Duration::from_millis(95), Some(posted));
        assert!(pacer.has_action_boundary());

        // Only a delivered frame strictly after `posted` clears it.
        pacer.note_sent(t0 + Duration::from_millis(100), Some(t0 + Duration::from_millis(98)));
        assert!(!pacer.has_action_boundary());
    }

    #[test]
    fn on_sample_and_on_idle_keep_action_boundary_armed_until_note_sent_confirms_post_action_frame() {
        let mut pacer = FramePacer::new(Duration::from_millis(250), Duration::from_secs(1));
        let t0 = Instant::now();
        pacer.note_sent(t0, Some(t0));

        // 1) on_sample returns SendNow, but the actual grab returns None or a stale frame:
        //    action_boundary must remain armed until note_sent confirms captured > posted.
        let posted = t0 + Duration::from_millis(40);
        assert!(!pacer.note_boundary(Some(posted), true));
        assert_eq!(
            pacer.on_sample(
                false,
                t0 + Duration::from_millis(60),
                Some(t0 + Duration::from_millis(55)),
                false
            ),
            Decision::SendNow
        );
        assert!(pacer.has_action_boundary());
        pacer.note_sent(t0 + Duration::from_millis(65), None);
        assert!(pacer.has_action_boundary());
        pacer.note_sent(t0 + Duration::from_millis(70), Some(t0 + Duration::from_millis(35)));
        assert!(pacer.has_action_boundary());

        // 2) on_idle returns SendNow for idle confirmation, yet grab returns a late pre-action frame:
        //    action_boundary still remains armed until a strictly post-action frame is sent.
        assert_eq!(
            pacer.on_idle(t0 + Duration::from_millis(130), Some(t0 + Duration::from_millis(130))),
            Decision::SendNow
        );
        assert!(pacer.has_action_boundary());
        pacer.note_sent(t0 + Duration::from_millis(135), Some(t0 + Duration::from_millis(38)));
        assert!(pacer.has_action_boundary());

        pacer.note_sent(t0 + Duration::from_millis(160), Some(t0 + Duration::from_millis(155)));
        assert!(!pacer.has_action_boundary());
    }

    #[test]
    fn user_boundary_flushes_pending_change_immediately_but_ignores_unchanged_frames() {
        let mut pacer = FramePacer::new(Duration::from_millis(250), Duration::from_secs(1));
        let t0 = Instant::now();
        pacer.note_sent(t0, Some(t0));

        // Screen changes at t=80ms -> deferred inside cooldown.
        let t80 = t0 + Duration::from_millis(80);
        assert!(matches!(
            pacer.on_sample(true, t80, Some(t80), false),
            Decision::DeferUntil(_)
        ));
        assert!(pacer.has_pending());

        // User boundary with `after = None` immediately flushes the already-pending change!
        assert!(pacer.note_boundary(None, false));
        assert!(!pacer.has_pending());

        // A change_boundary armed without pending does NOT fire on unchanged frames.
        assert!(!pacer.note_boundary(Some(t0 + Duration::from_millis(90)), false));
        assert_eq!(
            pacer.on_sample(
                false,
                t0 + Duration::from_millis(100),
                Some(t0 + Duration::from_millis(100)),
                false
            ),
            Decision::Skip { clear_pending: false }
        );
        // Once a changed frame arrives after 90ms, it bypasses cooldown immediately.
        assert_eq!(
            pacer.on_sample(
                true,
                t0 + Duration::from_millis(110),
                Some(t0 + Duration::from_millis(110)),
                false
            ),
            Decision::SendNow
        );
    }

    #[test]
    fn idle_screen_sends_only_1hz_heartbeats() {
        let mut pacer = FramePacer::new(Duration::from_millis(250), Duration::from_secs(1));
        let t0 = Instant::now();
        pacer.note_sent(t0, Some(t0));

        let mut heartbeats = 0usize;
        for step in 1..=90u64 {
            let now = t0 + Duration::from_millis(step * 33);
            if pacer.on_idle(now, Some(t0)) == Decision::SendNow {
                heartbeats += 1;
                pacer.note_sent(now, Some(t0));
            }
        }
        // ~2.97s elapsed -> exactly 2 heartbeats (~1s and ~2s).
        assert_eq!(heartbeats, 2);
    }

    #[test]
    fn verification_boundary_uses_60ms_floor_and_expires_after_window() {
        let mut pacer = FramePacer::new(Duration::from_millis(250), Duration::from_secs(1));
        let t0 = Instant::now();
        pacer.note_sent(t0, Some(t0));

        // Real action posted at t=20ms arms both action and verification boundaries.
        let posted = t0 + Duration::from_millis(20);
        assert!(!pacer.note_boundary_with_verification(Some(posted), true, true));
        assert!(pacer.has_action_boundary());
        assert!(pacer.has_verification_boundary());

        // Quiet proof frame at t=50ms satisfies action_boundary but keeps verification_boundary armed.
        let t50 = t0 + Duration::from_millis(50);
        assert_eq!(pacer.on_sample(false, t50, Some(t50), false), Decision::SendNow);
        pacer.note_sent(t50, Some(t50));
        assert!(!pacer.has_action_boundary());
        assert!(pacer.has_verification_boundary());

        // First real UI repaint at t=90ms (only 40ms after quiet proof, well inside 250ms cruise cooldown)
        // sends immediately because no verification change has been sent yet!
        let t90 = t0 + Duration::from_millis(90);
        assert_eq!(pacer.on_sample(true, t90, Some(t90), false), Decision::SendNow);
        pacer.note_sent_changed(t90, Some(t90), Some(t90));

        // Second change 30ms later (t=120ms) defers to the 60ms verification floor (30ms remaining), NOT 250ms.
        let t120 = t0 + Duration::from_millis(120);
        assert_eq!(
            pacer.on_sample(true, t120, Some(t120), false),
            Decision::DeferUntil(Duration::from_millis(30))
        );
        assert_eq!(pacer.next_due_in(t120), Some(Duration::from_millis(30)));

        // At t=150ms (60ms after t=90ms), multi-stage transition sends immediately.
        let t150 = t0 + Duration::from_millis(150);
        assert_eq!(pacer.on_sample(true, t150, Some(t150), false), Decision::SendNow);
        pacer.note_sent_changed(t150, Some(t150), Some(t150));

        // After 3.5s window expires (t50 + 3500ms = t3550ms), pacing falls back to 250ms cruise cooldown.
        let t3560 = t0 + Duration::from_millis(3560);
        assert_eq!(pacer.on_sample(true, t3560, Some(t3560), false), Decision::SendNow);
        assert!(!pacer.has_verification_boundary());
        pacer.note_sent(t3560, Some(t3560));

        let t3640 = t0 + Duration::from_millis(3640); // 80ms later: would send under 60ms, must defer under 250ms
        assert_eq!(
            pacer.on_sample(true, t3640, Some(t3640), false),
            Decision::DeferUntil(Duration::from_millis(170))
        );
    }

    #[test]
    fn verification_boundary_flushes_deferred_change_on_idle_at_60ms_and_clears_on_end() {
        let mut pacer = FramePacer::new(Duration::from_millis(250), Duration::from_secs(1));
        let t0 = Instant::now();
        pacer.note_sent(t0, Some(t0));
        let posted = t0 + Duration::from_millis(10);
        pacer.note_boundary_with_verification(Some(posted), true, true);

        let t30 = t0 + Duration::from_millis(30);
        assert_eq!(pacer.on_sample(true, t30, Some(t30), false), Decision::SendNow);
        pacer.note_sent_changed(t30, Some(t30), Some(t30));

        // Change arrives 20ms later -> deferred by 40ms.
        let t50 = t0 + Duration::from_millis(50);
        assert_eq!(
            pacer.on_sample(true, t50, Some(t50), false),
            Decision::DeferUntil(Duration::from_millis(40))
        );
        // Screen then goes idle; at t=90ms (60ms since t30) idle poll flushes trailing recapture!
        let t90 = t0 + Duration::from_millis(90);
        assert_eq!(pacer.on_idle(t90, Some(t50)), Decision::SendNow);
        pacer.note_sent_changed(t90, Some(t90), Some(t90));

        // end_verification exits immediately.
        pacer.end_verification();
        assert!(!pacer.has_verification_boundary());
        // after_hold also clears verification.
        pacer.note_verification(Some(t90));
        assert!(pacer.has_verification_boundary());
        assert_eq!(
            pacer.on_sample(false, t90 + Duration::from_millis(10), Some(t90), true),
            Decision::SendNow
        );
        assert!(!pacer.has_verification_boundary());
    }
}
