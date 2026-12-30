//! @contract: docs/design/client-contract.md (§4.2 R-HOLD) & protocol/client-contract/parity_matrix.json — keep Windows/macOS symmetric
//! Local confirmation evidence, capture-time secure-field geometry masking,
//! and bounded content-free foreground drive typing readback.
use super::probe;
use crate::draw::RectF;
use crate::drive_readback::{
    DRIVE_TYPE_AFTER_EXTRA_CHARS, DRIVE_TYPE_MAX_AX_CHARS, DRIVE_TYPE_READBACK_STEP, DRIVE_TYPE_READBACK_TIMEOUT,
    text_insertion_verified,
};
use freefall_client_core::privacy::TargetBinding;
use std::collections::{HashMap, HashSet};
use std::ffi::c_void;
use std::sync::{Arc, Mutex, OnceLock, mpsc};
use std::time::{Duration, Instant};
use windows::Win32::{
    Foundation::{HWND, POINT, RECT},
    Graphics::Dwm::{DWMWA_EXTENDED_FRAME_BOUNDS, DwmGetWindowAttribute},
    System::{
        Com::{CLSCTX_INPROC_SERVER, CoCreateInstance},
        Ole::{SafeArrayDestroy, SafeArrayGetElement, SafeArrayGetLBound, SafeArrayGetUBound},
        Variant::VARIANT,
    },
    UI::{
        Accessibility::{
            CUIAutomation, IUIAutomation, IUIAutomationElement, IUIAutomationTextPattern, IUIAutomationValuePattern,
            TreeScope_Subtree, UIA_ComboBoxControlTypeId, UIA_DocumentControlTypeId, UIA_EditControlTypeId,
            UIA_IsPasswordPropertyId, UIA_TextPatternId, UIA_ValuePatternId,
        },
        WindowsAndMessaging::{
            GA_ROOT, GUITHREADINFO, GetAncestor, GetForegroundWindow, GetGUIThreadInfo, GetWindowRect,
            GetWindowThreadProcessId, WindowFromPoint,
        },
    },
};

type Job = Box<dyn FnOnce(&IUIAutomation) + Send>;
fn worker(slot: &OnceLock<mpsc::SyncSender<Job>>) -> &mpsc::SyncSender<Job> {
    slot.get_or_init(|| {
        let (tx, rx) = mpsc::sync_channel::<Job>(1);
        std::thread::spawn(move || {
            let Ok(_com) = super::initialize_com() else { return };
            // SAFETY: this MTA owns the client and all returned elements.
            let Ok(uia) = (unsafe { CoCreateInstance::<_, IUIAutomation>(&CUIAutomation, None, CLSCTX_INPROC_SERVER) })
            else {
                return;
            };
            for job in rx {
                job(&uia)
            }
        });
        tx
    })
}
fn query_on<T: Send + 'static>(
    slot: &OnceLock<mpsc::SyncSender<Job>>,
    ms: u64,
    f: impl FnOnce(&IUIAutomation) -> Option<T> + Send + 'static,
) -> Option<T> {
    // A hung provider must neither block the input loop indefinitely nor create unbounded workers.
    let worker = worker(slot);
    let (tx, rx) = mpsc::sync_channel(1);
    let budget = Duration::from_millis(ms);
    let start = Instant::now();
    worker
        .try_send(Box::new(move |uia| {
            if start.elapsed() < budget {
                let _ = tx.send(f(uia));
            }
        }))
        .ok()?;
    rx.recv_timeout(budget).ok()?
}

fn query<T: Send + 'static>(ms: u64, f: impl FnOnce(&IUIAutomation) -> Option<T> + Send + 'static) -> Option<T> {
    static WORKER: OnceLock<mpsc::SyncSender<Job>> = OnceLock::new();
    query_on(&WORKER, ms, f)
}

pub(super) fn focus(point: Option<(i32, i32)>, display_spec: Option<String>) -> Option<(Vec<u8>, (i32, i32))> {
    // SAFETY: read-only queries, with owned runtime ID array released on every outcome.
    query(150, move |uia| unsafe {
        if let Some(spec) = display_spec.as_deref()
            && let Some((px, py)) = point
            && super::input::selected_monitor_for(HWND::default(), Some(POINT { x: px, y: py }), Some(spec)).is_none()
        {
            return None;
        }
        let front = GetForegroundWindow();
        if front.is_invalid() {
            return None;
        }
        if let Some(spec) = display_spec.as_deref() {
            let root = GetAncestor(front, GA_ROOT);
            let target_hwnd = if root.0.is_null() { front } else { root };
            super::input::selected_monitor_for(target_hwnd, None, Some(spec))?;
        }
        let pid = probe::pid_of(front);
        let thread = GetWindowThreadProcessId(front, None);
        let mut info = GUITHREADINFO {
            cbSize: size_of::<GUITHREADINFO>() as u32,
            ..Default::default()
        };
        GetGUIThreadInfo(thread, &mut info).ok()?;
        if info.hwndFocus.is_invalid() || info.hwndActive != front {
            return None;
        }
        let mut rect = RECT::default();
        GetWindowRect(front, &mut rect).ok()?;
        let el = uia.GetFocusedElement().ok()?;
        let r = el.CurrentBoundingRectangle().ok()?;
        let middle = |a: i32, b: i32| ((i64::from(a) + i64::from(b)) / 2) as i32;
        let xy = point.unwrap_or((middle(r.left, r.right), middle(r.top, r.bottom)));
        let hit = WindowFromPoint(POINT { x: xy.0, y: xy.1 });
        if hit.is_invalid() {
            return None;
        }
        let mut stamp = Vec::new();
        for n in [
            front.0 as usize,
            info.hwndFocus.0 as usize,
            hit.0 as usize,
            pid as usize,
            probe::pid_of(hit) as usize,
        ] {
            stamp.extend(n.to_le_bytes());
        }
        stamp.extend(probe::start_time(pid)?.to_le_bytes());
        for n in [
            rect.left,
            rect.top,
            rect.right,
            rect.bottom,
            r.left,
            r.top,
            r.right,
            r.bottom,
        ] {
            stamp.extend(n.to_le_bytes());
        }
        let hit_element = point
            .map(|_| uia.ElementFromPoint(POINT { x: xy.0, y: xy.1 }))
            .transpose()
            .ok()?;
        for element in std::iter::once(el).chain(hit_element) {
            let ids = element.GetRuntimeId().ok()?;
            if ids.is_null() {
                return None;
            }
            let valid = (|| {
                let lo = SafeArrayGetLBound(ids, 1).ok()?;
                let hi = SafeArrayGetUBound(ids, 1).ok()?;
                if !(0..128).contains(&hi.checked_sub(lo)?) {
                    return None;
                }
                stamp.extend((hi - lo + 1).to_le_bytes());
                for i in lo..=hi {
                    let mut id = 0i32;
                    SafeArrayGetElement(ids, &i, (&raw mut id).cast()).ok()?;
                    stamp.extend(id.to_le_bytes());
                }
                Some(())
            })();
            let _ = SafeArrayDestroy(ids);
            valid?;
        }
        (GetForegroundWindow() == front).then_some((stamp, xy))
    })
}

fn rect([x, y, right, bottom]: [i32; 4]) -> RectF {
    RectF::new(x as f32, y as f32, right as f32 - x as f32, bottom as f32 - y as f32)
}

pub(super) fn safe_area(area: RectF) -> bool {
    // SAFETY: inspect only the password flag and physical rectangle of matching controls.
    query(2000, move |uia| {
        secure_fields(uia, &[area]).map(|fields| !fields.iter().any(|r| r.intersects(area)))
    }) == Some(true)
}

fn secure_fields(uia: &IUIAutomation, areas: &[RectF]) -> Option<Vec<RectF>> {
    let mut result = Vec::new();
    // SAFETY: all elements stay on the owning COM worker. Only bounds leave this function.
    unsafe {
        let condition = uia
            .CreatePropertyCondition(UIA_IsPasswordPropertyId, &VARIANT::from(true))
            .ok()?;
        let windows = probe::raw_windows();
        if windows.is_empty() {
            return None;
        }
        for w in windows {
            if !w.visible || w.cloaked || w.iconic || !areas.iter().any(|a| rect(w.bounds).intersects(*a)) {
                continue;
            }
            if w.tool && w.pid == std::process::id() {
                continue;
            }
            let root = uia.ElementFromHandle(probe::hwnd(w.hwnd)).ok()?;
            let fields = root.FindAll(TreeScope_Subtree, &condition).ok()?;
            for i in 0..fields.Length().ok()? {
                let r = fields.GetElement(i).ok()?.CurrentBoundingRectangle().ok()?;
                result.push(rect([r.left, r.top, r.right, r.bottom]));
            }
        }
        Some(result)
    }
}

// Keep watching previously accepted annotations when the user changes windows.
// Never wait for UIA on the GPU thread or queue work behind the focus probe.
type FieldScan = (Instant, u64, mpsc::Receiver<Option<Vec<RectF>>>);

#[derive(Default)]
pub(super) struct SecureWatch {
    next: Option<Instant>,
    flight: Option<FieldScan>,
}
impl SecureWatch {
    pub fn refresh(&mut self, board: &mut crate::draw::DrawBoard) -> bool {
        static WATCH: OnceLock<mpsc::SyncSender<Job>> = OnceLock::new();
        let now = Instant::now();
        if let Some((deadline, last, rx)) = &self.flight {
            let fields = match rx.try_recv() {
                Ok(fields) => fields,
                Err(mpsc::TryRecvError::Empty) if now < *deadline => return false,
                _ => None,
            };
            let before = board.items.len();
            board.items.retain(|item| {
                item.seq > *last
                    || fields
                        .as_ref()
                        .is_some_and(|rs| !rs.iter().any(|r| r.intersects(item.protected_bounds(board.region))))
            });
            self.flight = None;
            self.next = Some(now + Duration::from_millis(500));
            return board.items.len() != before;
        }
        if let Some(item) = board.items.last()
            && self.next.is_none_or(|t| now >= t)
        {
            let areas: Vec<_> = board.items.iter().map(|v| v.protected_bounds(board.region)).collect();
            let (tx, rx) = mpsc::sync_channel(1);
            let _ = worker(&WATCH).try_send(Box::new(move |uia| {
                let _ = tx.send(secure_fields(uia, &areas));
            }));
            self.flight = Some((now + Duration::from_secs(2), item.seq, rx));
        }
        false
    }
}

/// Capture-time password-field masking verdict (1:1 with macOS `SecureFieldMask.Verdict`).
#[derive(Debug, Clone, PartialEq)]
pub(super) enum SecureMaskVerdict {
    /// Black out these global physical `[x, y, w, h]` rectangles before tiling & JPEG encode.
    Mask(Vec<[f64; 4]>),
    /// A focused password field has missing/invalid bounds: fail closed and withhold the frame.
    Hold,
}

#[derive(Debug, Clone, Copy, PartialEq)]
enum FocusedPasswordCheck {
    None,
    Rect([f64; 4]),
    Hold,
}

const CAPTURE_MASK_TTL: Duration = Duration::from_millis(500);
const CAPTURE_MASK_FLIGHT_TIMEOUT: Duration = Duration::from_millis(1200);
const CAPTURE_MASK_MAX_FIELDS: i32 = 128;
/// Retention window for cached per-PID password masks when focus switches away
/// (1:1 with macOS `SecureFieldMask.visibleScanRetention`).
const CAPTURE_MASK_RETENTION: Duration = Duration::from_secs(30);
/// Bounded wait on frame #1 of a newly visible external app so visible password fields
/// are masked before the first frame leaves the host (1:1 with macOS `initialScanWait`).
const CAPTURE_MASK_INITIAL_WAIT: Duration = Duration::from_millis(80);
/// Maximum initial-scan hold window per newly seen PID so hung apps never stall capture
/// indefinitely (1:1 with macOS `initialScanGrace`).
const CAPTURE_MASK_INITIAL_GRACE: Duration = Duration::from_millis(350);
const CAPTURE_MASK_WORKER_QUEUE: usize = 16;
const CAPTURE_MASK_WORKER_THREADS: usize = 3;

fn worker_pool(slot: &OnceLock<mpsc::SyncSender<Job>>, cap: usize, threads: usize) -> &mpsc::SyncSender<Job> {
    slot.get_or_init(|| {
        let (tx, rx) = mpsc::sync_channel::<Job>(cap.max(1));
        let shared_rx = Arc::new(Mutex::new(rx));
        for idx in 0..threads.max(1) {
            let rx_clone = Arc::clone(&shared_rx);
            let _ = std::thread::Builder::new()
                .name(format!("secure-mask-uia-{idx}"))
                .spawn(move || {
                    let Ok(_com) = super::initialize_com() else { return };
                    // SAFETY: each MTA worker thread owns its COM apartment and UIA client.
                    let Ok(uia) =
                        (unsafe { CoCreateInstance::<_, IUIAutomation>(&CUIAutomation, None, CLSCTX_INPROC_SERVER) })
                    else {
                        return;
                    };
                    loop {
                        let job = {
                            let Ok(guard) = rx_clone.lock() else { break };
                            guard.recv()
                        };
                        match job {
                            Ok(job) => job(&uia),
                            Err(_) => break,
                        }
                    }
                });
        }
        tx
    })
}

struct ActiveScanGuard {
    active: Arc<Mutex<HashSet<u32>>>,
    pid: u32,
}

impl Drop for ActiveScanGuard {
    fn drop(&mut self) {
        if let Ok(mut guard) = self.active.lock() {
            guard.remove(&self.pid);
        }
    }
}

unsafe fn hwnd_bounds_f64(h: HWND) -> Option<[f64; 4]> {
    if h.is_invalid() {
        return None;
    }
    let mut r = RECT::default();
    // SAFETY: read-only DWM / Win32 bounds query on a top-level HWND.
    unsafe {
        if DwmGetWindowAttribute(
            h,
            DWMWA_EXTENDED_FRAME_BOUNDS,
            &mut r as *mut RECT as *mut c_void,
            size_of::<RECT>() as u32,
        )
        .is_err()
        {
            GetWindowRect(h, &mut r).ok()?;
        }
    }
    (r.right > r.left && r.bottom > r.top).then_some([
        r.left as f64,
        r.top as f64,
        (r.right - r.left) as f64,
        (r.bottom - r.top) as f64,
    ])
}

/// Caller-thread fast pre-check before dispatching to `FOCUSED_MASK_WORKER`:
/// returns `(front_pid, skip_focus_uia)` where `skip_focus_uia == true` when the
/// focused/foreground window is provably self, a non-target PID, or completely
/// disjoint from `region` (preventing hung apps on unshared displays from stalling
/// capture while still probing straddling windows that intersect `region`).
unsafe fn foreground_disjoint_from_region(
    raws: &[crate::winlist::RawWindow],
    self_pid: u32,
    target: Option<TargetBinding>,
    region: [f64; 4],
) -> (u32, bool) {
    // SAFETY: read-only foreground/focus HWND inspection.
    unsafe {
        let front = GetForegroundWindow();
        if front.is_invalid() {
            return (0, false);
        }
        let front_pid = probe::owner_of(front).0;
        if front_pid == self_pid {
            return (front_pid, true);
        }
        if let Some(t) = target
            && front_pid != 0
            && front_pid != t.pid
        {
            return (front_pid, true);
        }
        let root = GetAncestor(front, GA_ROOT);
        let front_root = if root.0.is_null() { front } else { root };
        let front_disjoint =
            hwnd_bounds_f64(front_root).is_some_and(|b| !crate::winlist::rect_intersects_region(b, region));
        if !front_disjoint {
            return (front_pid, false);
        }
        let thread = GetWindowThreadProcessId(front, None);
        let mut info = GUITHREADINFO {
            cbSize: size_of::<GUITHREADINFO>() as u32,
            ..Default::default()
        };
        if GetGUIThreadInfo(thread, &mut info).is_ok() && !info.hwndFocus.is_invalid() {
            let froot = GetAncestor(info.hwndFocus, GA_ROOT);
            let focus_root = if froot.0.is_null() { info.hwndFocus } else { froot };
            let focus_disjoint =
                hwnd_bounds_f64(focus_root).is_some_and(|b| !crate::winlist::rect_intersects_region(b, region));
            return (front_pid, focus_disjoint);
        }
        (
            front_pid,
            !crate::winlist::pid_has_window_on_region(raws, self_pid, front_pid, region),
        )
    }
}

/// Fast single-element focused password probe (1:1 with macOS `SecureFieldMask.focusedField`).
/// Walks up to 4 same-PID ancestors so Chromium/Electron/XAML inner text nodes inside a
/// password control never leak, uses rectangle intersection against `region` so straddling
/// windows are covered while off-display controls are ignored, and fails closed (`Hold`) when
/// an intersecting foreground UIA query errors or a password control lacks valid bounds.
fn probe_focused_password(
    uia: &IUIAutomation,
    target: Option<TargetBinding>,
    region: [f64; 4],
) -> FocusedPasswordCheck {
    // SAFETY: read-only single-element UIA query on its own fast MTA worker. Only bounds leave.
    unsafe {
        let front = GetForegroundWindow();
        let front_root = if front.is_invalid() {
            HWND::default()
        } else {
            let root = GetAncestor(front, GA_ROOT);
            if root.0.is_null() { front } else { root }
        };
        let front_disjoint = !front_root.is_invalid()
            && hwnd_bounds_f64(front_root).is_some_and(|b| !crate::winlist::rect_intersects_region(b, region));
        let front_pid = if front.is_invalid() {
            0
        } else {
            probe::owner_of(front).0
        };
        if front_pid == std::process::id() {
            return FocusedPasswordCheck::None;
        }
        if let Some(t) = target
            && front_pid != 0
            && front_pid != t.pid
        {
            return FocusedPasswordCheck::None;
        }
        let focused = match uia.GetFocusedElement() {
            Ok(el) => el,
            Err(_) => {
                // Fail closed when a real external foreground window intersecting `region` is present;
                // allow empty focus when there is no foreground window or it is disjoint from `region`.
                return if front_pid != 0 && !front_disjoint {
                    FocusedPasswordCheck::Hold
                } else {
                    FocusedPasswordCheck::None
                };
            }
        };
        let focused_pid = match focused.CurrentProcessId() {
            Ok(p) if p > 0 => p as u32,
            _ => {
                return if front_disjoint {
                    FocusedPasswordCheck::None
                } else {
                    FocusedPasswordCheck::Hold
                };
            }
        };
        if focused_pid == std::process::id() {
            return FocusedPasswordCheck::None;
        }
        if let Some(t) = target
            && focused_pid != t.pid
        {
            return FocusedPasswordCheck::None;
        }
        let enclosing_disjoint = |el: &IUIAutomationElement| {
            if let Ok(native) = el.CurrentNativeWindowHandle()
                && !native.0.is_null()
            {
                let h = HWND(native.0);
                let r = GetAncestor(h, GA_ROOT);
                let root = if r.0.is_null() { h } else { r };
                if hwnd_bounds_f64(root).is_some_and(|b| !crate::winlist::rect_intersects_region(b, region)) {
                    return true;
                }
            }
            front_disjoint && focused_pid == front_pid
        };
        let rect_or_hold = |el: &IUIAutomationElement| match el.CurrentBoundingRectangle() {
            Ok(r) if r.right > r.left && r.bottom > r.top => {
                let rect = [
                    r.left as f64,
                    r.top as f64,
                    (r.right - r.left) as f64,
                    (r.bottom - r.top) as f64,
                ];
                if crate::winlist::rect_intersects_region(rect, region) {
                    FocusedPasswordCheck::Rect(rect)
                } else {
                    FocusedPasswordCheck::None
                }
            }
            _ if enclosing_disjoint(el) => FocusedPasswordCheck::None,
            _ => FocusedPasswordCheck::Hold,
        };
        match focused.CurrentIsPassword() {
            Ok(b) if b.as_bool() => return rect_or_hold(&focused),
            Ok(_) => {}
            Err(_) if enclosing_disjoint(&focused) => return FocusedPasswordCheck::None,
            Err(_) => return FocusedPasswordCheck::Hold,
        }
        // Walk up to 4 same-PID ancestors to catch inner text/caret nodes inside password boxes.
        if let Ok(walker) = uia.RawViewWalker() {
            let mut cur = focused;
            for _ in 0..4 {
                let Ok(parent) = walker.GetParentElement(&cur) else {
                    break;
                };
                let Ok(p_pid) = parent.CurrentProcessId() else {
                    break;
                };
                if p_pid as u32 != focused_pid {
                    break;
                }
                match parent.CurrentIsPassword() {
                    Ok(b) if b.as_bool() => return rect_or_hold(&parent),
                    Ok(_) => {}
                    Err(_) if enclosing_disjoint(&parent) => return FocusedPasswordCheck::None,
                    Err(_) => return FocusedPasswordCheck::Hold,
                }
                cur = parent;
            }
        }
        FocusedPasswordCheck::None
    }
}

/// Best-effort async scan of one visible application's shared-display windows
/// intersecting `region` (1:1 with macOS `SecureFieldMask.scan`), using pre-resolved
/// `winlist::secure_scan_window_roots` so Store/UWP apps are covered and off-display
/// windows are skipped without re-enumerating `EnumWindows` for every PID.
fn scan_window_roots_secure_fields(uia: &IUIAutomation, roots: &[isize], region: [f64; 4]) -> Vec<[f64; 4]> {
    let mut rects: Vec<[f64; 4]> = Vec::new();
    if roots.is_empty() {
        return rects;
    }
    // SAFETY: read-only UIA queries scoped to one process's shared-display windows on the background MTA worker.
    unsafe {
        let Ok(condition) = uia.CreatePropertyCondition(UIA_IsPasswordPropertyId, &VARIANT::from(true)) else {
            return rects;
        };
        for &root_hwnd in roots {
            let Ok(root) = uia.ElementFromHandle(probe::hwnd(root_hwnd)) else {
                continue;
            };
            let Ok(fields) = root.FindAll(TreeScope_Subtree, &condition) else {
                continue;
            };
            let Ok(len) = fields.Length() else {
                continue;
            };
            for i in 0..len.min(CAPTURE_MASK_MAX_FIELDS) {
                if let Ok(el) = fields.GetElement(i)
                    && let Ok(r) = el.CurrentBoundingRectangle()
                    && r.right > r.left
                    && r.bottom > r.top
                {
                    let rect = [
                        r.left as f64,
                        r.top as f64,
                        (r.right - r.left) as f64,
                        (r.bottom - r.top) as f64,
                    ];
                    if crate::winlist::rect_intersects_region(rect, region) {
                        rects.push(rect);
                    }
                }
            }
        }
    }
    rects
}

fn combine_secure_mask(focused: FocusedPasswordCheck, cached_rects: &[[f64; 4]]) -> SecureMaskVerdict {
    match focused {
        FocusedPasswordCheck::Hold => SecureMaskVerdict::Hold,
        FocusedPasswordCheck::Rect(r) => {
            let mut out = Vec::with_capacity(cached_rects.len() + 1);
            out.push(r);
            out.extend_from_slice(cached_rects);
            SecureMaskVerdict::Mask(out)
        }
        FocusedPasswordCheck::None => SecureMaskVerdict::Mask(cached_rects.to_vec()),
    }
}

/// Non-blocking capture-time password-field tracker (`#699` / `#899` / `#966` `SecureFieldMask` parity).
///
/// Mirrors macOS `SecureFieldMask.swift` 1:1:
/// - **Focused element check** runs on a dedicated fast MTA worker (single element, never
///   blocked behind subtree walks) and fails closed (`Hold`) when an intersecting foreground
///   focus check errors or a focused password field lacks valid bounds.
/// - **Multi-window background scan** scans up to 6 visible window owner PIDs on the shared
///   display (`winlist::MAX_VISIBLE_SECURE_SCAN_PIDS`) asynchronously every 500 ms and retains
///   per-PID cached masks for 30 s (`CAPTURE_MASK_RETENTION`) so focus switches never unmask
///   visible background password fields.
/// - **First-frame initial scan hold** (`#966`): on frame #1 of a newly visible external PID
///   during an actual frame grab (`blocking_budget_ms > 0`), waits up to 80 ms for the scan
///   and holds up to 350 ms grace (`CAPTURE_MASK_INITIAL_GRACE`) so password fields in newly
///   opened windows are masked before the first frame leaves the host without stalling hung apps.
type CaptureMaskFlight = (Instant, mpsc::Receiver<Vec<[f64; 4]>>);

#[derive(Default)]
pub(super) struct CaptureSecureMask {
    by_pid: HashMap<u32, (Instant, Vec<[f64; 4]>)>,
    unseen_first_seen: HashMap<u32, Instant>,
    flights: HashMap<u32, CaptureMaskFlight>,
    active_worker_pids: Arc<Mutex<HashSet<u32>>>,
}

impl CaptureSecureMask {
    pub fn reset(&mut self) {
        self.by_pid.clear();
        self.unseen_first_seen.clear();
        self.flights.clear();
    }

    fn harvest_flights(&mut self, now: Instant) {
        let mut completed: Vec<(u32, Vec<[f64; 4]>)> = Vec::new();
        let mut dropped: Vec<u32> = Vec::new();
        for (&pid, (deadline, rx)) in &self.flights {
            match rx.try_recv() {
                Ok(rects) => completed.push((pid, rects)),
                Err(mpsc::TryRecvError::Empty) if now < *deadline => {}
                _ => dropped.push(pid),
            }
        }
        for (pid, rects) in completed {
            self.flights.remove(&pid);
            self.unseen_first_seen.remove(&pid);
            self.by_pid.insert(pid, (now, rects));
        }
        for pid in dropped {
            self.flights.remove(&pid);
        }
    }

    fn evaluate_multi_pid<F>(
        &mut self,
        now: Instant,
        focused: FocusedPasswordCheck,
        target_pids: &[u32],
        self_pid: u32,
        initial_wait: Duration,
        mut dispatch: F,
    ) -> SecureMaskVerdict
    where
        F: FnMut(u32) -> Option<mpsc::Receiver<Vec<[f64; 4]>>>,
    {
        if focused == FocusedPasswordCheck::Hold {
            return SecureMaskVerdict::Hold;
        }
        self.harvest_flights(now);

        let target_set: HashSet<u32> = target_pids
            .iter()
            .copied()
            .filter(|&pid| pid != 0 && pid != self_pid)
            .collect();
        self.by_pid.retain(|pid, (at, _)| {
            target_set.contains(pid) || now.saturating_duration_since(*at) < CAPTURE_MASK_RETENTION
        });
        self.unseen_first_seen
            .retain(|pid, _| target_set.contains(pid) && !self.by_pid.contains_key(pid));

        let actual_grab = !initial_wait.is_zero();
        let mut unseen_within_grace: Vec<u32> = Vec::new();
        for &pid in target_pids {
            if pid == 0 || pid == self_pid {
                continue;
            }
            let due = match self.by_pid.get(&pid) {
                Some((at, _)) => now.saturating_duration_since(*at) >= CAPTURE_MASK_TTL,
                None => {
                    // Only start the 350 ms first-frame hold clock on an actual frame grab
                    // (`grab_planned`), never during 30 FPS `sample_change` pre-warming, so
                    // FramePacer cooldown cannot burn the first-frame grace before frame #1.
                    if actual_grab {
                        let started = *self.unseen_first_seen.entry(pid).or_insert(now);
                        if now.saturating_duration_since(started) < CAPTURE_MASK_INITIAL_GRACE {
                            unseen_within_grace.push(pid);
                        }
                    }
                    true
                }
            };
            let worker_busy = self
                .active_worker_pids
                .lock()
                .ok()
                .is_some_and(|set| set.contains(&pid));
            if due
                && !worker_busy
                && !self.flights.contains_key(&pid)
                && let Some(rx) = dispatch(pid)
            {
                self.flights.insert(pid, (now + CAPTURE_MASK_FLIGHT_TIMEOUT, rx));
            }
        }

        // Bounded wait ONLY for newly visible unseen PIDs still within their 350 ms first-frame
        // grace window (never blocking 80 ms/frame once grace has expired for a hung app).
        if actual_grab && !unseen_within_grace.is_empty() {
            let wait_deadline = Instant::now() + initial_wait;
            for &pid in &unseen_within_grace {
                if self.by_pid.contains_key(&pid) {
                    continue;
                }
                let rem = wait_deadline.saturating_duration_since(Instant::now());
                let recv_result = self.flights.get(&pid).map(|(_, rx)| {
                    if rem.is_zero() {
                        rx.try_recv().map_err(|e| match e {
                            mpsc::TryRecvError::Empty => mpsc::RecvTimeoutError::Timeout,
                            mpsc::TryRecvError::Disconnected => mpsc::RecvTimeoutError::Disconnected,
                        })
                    } else {
                        rx.recv_timeout(rem)
                    }
                });
                match recv_result {
                    Some(Ok(rects)) => {
                        self.flights.remove(&pid);
                        self.unseen_first_seen.remove(&pid);
                        self.by_pid.insert(pid, (Instant::now(), rects));
                    }
                    Some(Err(mpsc::RecvTimeoutError::Disconnected)) => {
                        self.flights.remove(&pid);
                    }
                    Some(Err(mpsc::RecvTimeoutError::Timeout)) | None => {}
                }
            }
            let after_wait = Instant::now();
            let hold_for_unseen = unseen_within_grace.iter().any(|pid| {
                !self.by_pid.contains_key(pid)
                    && self.unseen_first_seen.get(pid).is_some_and(|started| {
                        after_wait.saturating_duration_since(*started) < CAPTURE_MASK_INITIAL_GRACE
                    })
            });
            if hold_for_unseen {
                return SecureMaskVerdict::Hold;
            }
        }

        let mut known: Vec<[f64; 4]> = Vec::new();
        for &pid in target_pids {
            if let Some((_, rects)) = self.by_pid.get(&pid) {
                known.extend_from_slice(rects);
            }
        }
        combine_secure_mask(focused, &known)
    }

    pub fn rects_for_capture(
        &mut self,
        region: [f64; 4],
        target: Option<TargetBinding>,
        blocking_budget_ms: u64,
    ) -> SecureMaskVerdict {
        static FOCUSED_MASK_WORKER: OnceLock<mpsc::SyncSender<Job>> = OnceLock::new();
        static CAPTURE_MASK_WORKER: OnceLock<mpsc::SyncSender<Job>> = OnceLock::new();
        let now = Instant::now();
        let self_pid = std::process::id();
        let raws = probe::raw_windows();

        // 1. Fast single-element focused password probe (never queued behind subtree scans).
        // Short-circuit BEFORE sending any UIA job when focus is provably disjoint from `region`,
        // and fail closed (`Hold`) on timeout/busy/COM failure for intersecting windows.
        let (front_pid, skip_focus_uia) = unsafe { foreground_disjoint_from_region(&raws, self_pid, target, region) };
        let focused = if skip_focus_uia {
            FocusedPasswordCheck::None
        } else {
            let focus_budget = blocking_budget_ms.clamp(25, 80);
            query_on(&FOCUSED_MASK_WORKER, focus_budget, move |uia| {
                Some(probe_focused_password(uia, target, region))
            })
            .unwrap_or(FocusedPasswordCheck::Hold)
        };
        if focused == FocusedPasswordCheck::Hold {
            return SecureMaskVerdict::Hold;
        }

        // 2. Resolve up to 6 visible window owner PIDs intersecting `region` and evaluate
        // cached masks + async background refreshes + frame #1 initial scan hold.
        let target_pids = crate::winlist::resolve_secure_scan_pids(
            &raws,
            self_pid,
            front_pid,
            target,
            region,
            crate::winlist::MAX_VISIBLE_SECURE_SCAN_PIDS,
        );
        let initial_wait = if blocking_budget_ms > 0 {
            CAPTURE_MASK_INITIAL_WAIT
        } else {
            Duration::ZERO
        };
        let active_pids = Arc::clone(&self.active_worker_pids);
        self.evaluate_multi_pid(now, focused, &target_pids, self_pid, initial_wait, |scan_pid| {
            let roots = crate::winlist::secure_scan_window_roots(&raws, self_pid, scan_pid, region);
            {
                let Ok(mut set) = active_pids.lock() else {
                    return None;
                };
                if !set.insert(scan_pid) {
                    return None;
                }
            }
            let guard_set = Arc::clone(&active_pids);
            let job_deadline = now + CAPTURE_MASK_FLIGHT_TIMEOUT;
            let (tx, rx) = mpsc::sync_channel(1);
            let sent = worker_pool(
                &CAPTURE_MASK_WORKER,
                CAPTURE_MASK_WORKER_QUEUE,
                CAPTURE_MASK_WORKER_THREADS,
            )
            .try_send(Box::new(move |uia| {
                let _guard = ActiveScanGuard {
                    active: guard_set,
                    pid: scan_pid,
                };
                if Instant::now() >= job_deadline {
                    return;
                }
                let _ = tx.send(scan_window_roots_secure_fields(uia, &roots, region));
            }));
            if sent.is_err() {
                if let Ok(mut set) = active_pids.lock() {
                    set.remove(&scan_pid);
                }
                return None;
            }
            Some(rx)
        })
    }
}

/// Ephemeral pre-type UIA focused-field text snapshot (`#721`). Never logged or serialized.
pub(super) struct DriveTextSnapshot {
    pid: u32,
    before: String,
}

fn is_non_password_chain(uia: &IUIAutomation, leaf: &IUIAutomationElement, pid: u32) -> bool {
    // SAFETY: read-only ancestor walk checking IsPassword before touching Value/Text patterns.
    unsafe {
        let Ok(walker) = uia.RawViewWalker() else {
            return false;
        };
        let mut current = leaf.clone();
        for _ in 0..32 {
            if !current.CurrentIsPassword().is_ok_and(|b| !b.as_bool()) {
                return false;
            }
            let Ok(parent) = walker.GetParentElement(&current) else {
                break;
            };
            if parent.CurrentProcessId().ok().map(|p| p as u32) != Some(pid) {
                break;
            }
            current = parent;
        }
        true
    }
}

fn read_focused_text_for_pid(uia: &IUIAutomation, pid: u32, max_chars: usize) -> Option<String> {
    // SAFETY: read-only single-element UIA check on the foreground process's focused text control.
    unsafe {
        let front = GetForegroundWindow();
        if front.is_invalid() || probe::owner_of(front).0 != pid {
            return None;
        }
        let focused = uia.GetFocusedElement().ok()?;
        if focused.CurrentProcessId().ok().map(|p| p as u32) != Some(pid) {
            return None;
        }
        let kind = focused.CurrentControlType().ok()?;
        if kind != UIA_EditControlTypeId && kind != UIA_DocumentControlTypeId && kind != UIA_ComboBoxControlTypeId {
            return None;
        }
        // Check password flag on element and ancestors BEFORE reading any value.
        if !is_non_password_chain(uia, &focused, pid) {
            return None;
        }
        let text = if let Ok(val) = focused.GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId) {
            val.CurrentValue().ok()?.to_string()
        } else if let Ok(tp) = focused.GetCurrentPatternAs::<IUIAutomationTextPattern>(UIA_TextPatternId) {
            let doc = tp.DocumentRange().ok()?;
            doc.GetText((max_chars.saturating_add(1)) as i32).ok()?.to_string()
        } else {
            return None;
        };
        (text.encode_utf16().count() <= max_chars).then_some(text)
    }
}

static DRIVE_TEXT_WORKER: OnceLock<mpsc::SyncSender<Job>> = OnceLock::new();

/// Snapshot the focused non-password text field of `pid` prior to foreground
/// `drive` `type` dispatch (bounded 50 ms, 32K char cap, zero logging).
pub(super) fn drive_focused_text_snapshot(pid: u32) -> Option<DriveTextSnapshot> {
    if pid == 0 || pid == std::process::id() {
        return None;
    }
    let before = query_on(&DRIVE_TEXT_WORKER, 50, move |uia| {
        read_focused_text_for_pid(uia, pid, DRIVE_TYPE_MAX_AX_CHARS)
    })?;
    Some(DriveTextSnapshot { pid, before })
}

/// Poll the focused non-password field for up to 60 ms after foreground `drive`
/// `type` dispatch and confirm insertion without ever returning field contents.
pub(super) fn verify_drive_type_readback(typed: &str, snapshot: DriveTextSnapshot) -> bool {
    if typed.is_empty() || snapshot.before.encode_utf16().count() > DRIVE_TYPE_MAX_AX_CHARS {
        return false;
    }
    let max_after = DRIVE_TYPE_MAX_AX_CHARS.saturating_add(DRIVE_TYPE_AFTER_EXTRA_CHARS);
    let pid = snapshot.pid;
    let deadline = Instant::now() + DRIVE_TYPE_READBACK_TIMEOUT;
    let max_attempts = ((DRIVE_TYPE_READBACK_TIMEOUT.as_millis() / DRIVE_TYPE_READBACK_STEP.as_millis()) + 1) as usize;
    for attempt in 0..max_attempts {
        if super::interrupt::check().is_err() {
            return false;
        }
        let rem_ms = deadline.saturating_duration_since(Instant::now()).as_millis() as u64;
        if attempt > 0 && rem_ms == 0 {
            break;
        }
        if let Some(after) = query_on(&DRIVE_TEXT_WORKER, rem_ms.clamp(1, 40), move |uia| {
            read_focused_text_for_pid(uia, pid, max_after)
        }) && text_insertion_verified(typed, &snapshot.before, &after)
        {
            return true;
        }
        if attempt + 1 >= max_attempts || Instant::now() + DRIVE_TYPE_READBACK_STEP > deadline {
            break;
        }
        super::interrupt::pause(DRIVE_TYPE_READBACK_STEP);
    }
    false
}

#[test]
fn combine_secure_mask_only_holds_on_unbounded_focused_password() {
    let cached = [[10.0, 20.0, 120.0, 30.0]];
    assert_eq!(
        combine_secure_mask(FocusedPasswordCheck::None, &[]),
        SecureMaskVerdict::Mask(vec![])
    );
    assert_eq!(
        combine_secure_mask(FocusedPasswordCheck::None, &cached),
        SecureMaskVerdict::Mask(vec![cached[0]])
    );
    let focused = [50.0, 60.0, 200.0, 28.0];
    assert_eq!(
        combine_secure_mask(FocusedPasswordCheck::Rect(focused), &cached),
        SecureMaskVerdict::Mask(vec![focused, cached[0]])
    );
    assert_eq!(
        combine_secure_mask(FocusedPasswordCheck::Hold, &cached),
        SecureMaskVerdict::Hold
    );
}

#[test]
fn multi_pid_capture_secure_mask_retains_background_masks_and_holds_first_frame() {
    let mut mask = CaptureSecureMask::default();
    let t0 = Instant::now();
    let r_browser = [100.0, 100.0, 200.0, 30.0];
    let r_vault = [400.0, 150.0, 180.0, 28.0];

    // 1. Frame #1 for a newly visible PID whose scan finishes within initial_wait masks immediately.
    let v1 = mask.evaluate_multi_pid(
        t0,
        FocusedPasswordCheck::None,
        &[10, 20],
        999,
        Duration::from_millis(20),
        |pid| {
            let (tx, rx) = mpsc::sync_channel(1);
            let rects = match pid {
                10 => vec![r_browser],
                20 => vec![r_vault],
                _ => vec![],
            };
            let _ = tx.send(rects);
            Some(rx)
        },
    );
    assert_eq!(v1, SecureMaskVerdict::Mask(vec![r_browser, r_vault]));

    // 2. Focus switches to PID 30 (non-password notepad) while PID 10 stays visible behind it:
    //    both PID 10's cached mask and PID 30's scan combine without dropping PID 10!
    let t1 = t0 + Duration::from_millis(100);
    let v2 = mask.evaluate_multi_pid(
        t1,
        FocusedPasswordCheck::None,
        &[30, 10],
        999,
        Duration::from_millis(20),
        |_pid| {
            let (tx, rx) = mpsc::sync_channel(1);
            let _ = tx.send(vec![]);
            Some(rx)
        },
    );
    assert_eq!(v2, SecureMaskVerdict::Mask(vec![r_browser]));
    // PID 20 is still retained in cache (< 30 s) even though temporarily occluded/unlisted.
    assert!(mask.by_pid.contains_key(&20));

    // 3. After 31 s without PID 20 visible, retention prunes PID 20 from cache.
    let t2 = t0 + Duration::from_secs(31);
    let _ = mask.evaluate_multi_pid(t2, FocusedPasswordCheck::None, &[30], 999, Duration::ZERO, |_| None);
    assert!(!mask.by_pid.contains_key(&20));

    // 4. Non-blocking sample_change (initial_wait == ZERO) warms scans WITHOUT burning the
    //    350 ms first-frame hold grace before the first actual grab_planned frame!
    let (_hold_tx, hold_rx) = mpsc::sync_channel::<Vec<[f64; 4]>>(1);
    let mut hold_rx_opt = Some(hold_rx);
    let t_sample = Instant::now();
    let _ = mask.evaluate_multi_pid(
        t_sample,
        FocusedPasswordCheck::None,
        &[40],
        999,
        Duration::ZERO,
        |pid| if pid == 40 { hold_rx_opt.take() } else { None },
    );
    assert!(
        !mask.unseen_first_seen.contains_key(&40),
        "sample_change must not start first-frame grace clock"
    );

    // 5. First actual grab_planned for slow PID 40 holds during initial scan grace (<= 350 ms).
    let v_hold = mask.evaluate_multi_pid(
        Instant::now(),
        FocusedPasswordCheck::None,
        &[40],
        999,
        Duration::from_millis(5),
        |_| None,
    );
    assert_eq!(v_hold, SecureMaskVerdict::Hold);

    // 6. Once initial scan grace (> 350 ms) has elapsed for hung PID 40, fail-open on background scan
    //    AND wait 0 ms (never stalling 80 ms/frame after grace expired) + never re-dispatch while worker busy.
    mask.unseen_first_seen.insert(
        40,
        Instant::now() - CAPTURE_MASK_INITIAL_GRACE - Duration::from_millis(10),
    );
    mask.active_worker_pids.lock().unwrap().insert(40);
    let mut redispatched = false;
    let started = Instant::now();
    let v_after_grace = mask.evaluate_multi_pid(
        Instant::now(),
        FocusedPasswordCheck::None,
        &[40],
        999,
        Duration::from_millis(80),
        |_| {
            redispatched = true;
            None
        },
    );
    assert_eq!(v_after_grace, SecureMaskVerdict::Mask(vec![]));
    assert!(!redispatched, "active hung PID must not be re-enqueued");
    assert!(
        started.elapsed() < Duration::from_millis(30),
        "post-grace frame must not block for initial_wait"
    );

    mask.reset();
    assert!(mask.by_pid.is_empty() && mask.unseen_first_seen.is_empty() && mask.flights.is_empty());
}

#[test]
fn newly_protected_area_removes_existing_ink_but_not_a_newer_drawing() {
    let mut board = crate::draw::DrawBoard::new([0., 0., 800., 600.]);
    let ev =
        crate::draw::RawDrawEvent::from_value(&serde_json::json!({"shape":"box","args":{"x":20,"y":20,"w":40,"h":30}}))
            .unwrap();
    board.apply(&ev);
    let (tx, rx) = mpsc::sync_channel(1);
    let mut watch = SecureWatch {
        flight: Some((Instant::now(), board.items[0].seq, rx)),
        next: None,
    };
    board.apply(&ev);
    tx.send(Some(vec![RectF::new(30., 30., 20., 20.)])).unwrap();
    assert!(watch.refresh(&mut board));
    assert_eq!(board.items.len(), 1);
}

#[test]
#[ignore = "requires an interactive Windows desktop with UI Automation"]
fn native_password_control_blocks_ink_without_reading_text() {
    use windows::Win32::UI::WindowsAndMessaging::{
        CreateWindowExW, DestroyWindow, DispatchMessageW, ES_PASSWORD, MSG, PM_REMOVE, PeekMessageW, WINDOW_STYLE,
        WS_EX_NOACTIVATE, WS_POPUP, WS_VISIBLE,
    };
    use windows::core::w;

    // SAFETY: the test owns an empty Edit window, pumps it while the MTA
    // reads geometry, then destroys it on the creating thread.
    unsafe {
        let edit = CreateWindowExW(
            WS_EX_NOACTIVATE,
            w!("EDIT"),
            None,
            WS_POPUP | WS_VISIBLE | WINDOW_STYLE(ES_PASSWORD as u32),
            80,
            80,
            160,
            30,
            None,
            None,
            None,
            None,
        )
        .unwrap();
        let mut r = RECT::default();
        GetWindowRect(edit, &mut r).unwrap();
        let area = rect([r.left, r.top, r.right, r.bottom]);
        let scan = std::thread::spawn(move || {
            query(2000, move |uia| secure_fields(uia, &[area]))
                .is_some_and(|fields| fields.iter().any(|field| field.intersects(area)))
        });
        let mut msg = MSG::default();
        while !scan.is_finished() {
            while PeekMessageW(&mut msg, None, 0, 0, PM_REMOVE).as_bool() {
                DispatchMessageW(&msg);
            }
            std::thread::sleep(Duration::from_millis(5));
        }
        let _ = DestroyWindow(edit);
        assert!(scan.join().unwrap());
    }
}
