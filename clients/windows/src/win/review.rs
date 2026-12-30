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
            GetWindowThreadProcessId, IsWindow, WindowFromPoint,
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

/// Classify a focused password control's physical `[left, top, right, bottom]`
/// bounding rectangle against the shared capture `region`:
/// - Valid intersecting bounds -> `FocusedPasswordCheck::Rect` (0 ms black-out mask)
/// - Valid bounds disjoint from `region` -> `FocusedPasswordCheck::None`
/// - Missing/empty/inverted bounds on an unshared display -> `FocusedPasswordCheck::None`
/// - Missing/empty/inverted bounds on the shared display -> `FocusedPasswordCheck::Hold` (0 ms full-frame hold)
fn classify_focused_password_bounds(
    bounds: Option<[i32; 4]>,
    region: [f64; 4],
    enclosing_disjoint: impl FnOnce() -> bool,
) -> FocusedPasswordCheck {
    match bounds {
        Some([left, top, right, bottom]) if right > left && bottom > top => {
            let rect = [
                f64::from(left),
                f64::from(top),
                f64::from(right) - f64::from(left),
                f64::from(bottom) - f64::from(top),
            ];
            if crate::winlist::rect_intersects_region(rect, region) {
                FocusedPasswordCheck::Rect(rect)
            } else {
                FocusedPasswordCheck::None
            }
        }
        _ if enclosing_disjoint() => FocusedPasswordCheck::None,
        _ => FocusedPasswordCheck::Hold,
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
        let rect_or_hold = |el: &IUIAutomationElement| {
            let bounds = el
                .CurrentBoundingRectangle()
                .ok()
                .map(|r| [r.left, r.top, r.right, r.bottom]);
            classify_focused_password_bounds(bounds, region, || enclosing_disjoint(el))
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
/// Returns `None` when UI Automation errors on a still-existing window so callers
/// never cache an empty mask (`[]`) on a failed scan.
fn scan_window_roots_secure_fields(uia: &IUIAutomation, roots: &[isize], region: [f64; 4]) -> Option<Vec<[f64; 4]>> {
    let mut rects: Vec<[f64; 4]> = Vec::new();
    if roots.is_empty() {
        return Some(rects);
    }
    // SAFETY: read-only UIA queries scoped to one process's shared-display windows on the background MTA worker.
    unsafe {
        let Ok(condition) = uia.CreatePropertyCondition(UIA_IsPasswordPropertyId, &VARIANT::from(true)) else {
            return None;
        };
        for &root_hwnd in roots {
            let hwnd = probe::hwnd(root_hwnd);
            let Ok(root) = uia.ElementFromHandle(hwnd) else {
                if !IsWindow(Some(hwnd)).as_bool() {
                    continue;
                }
                return None;
            };
            let Ok(fields) = root.FindAll(TreeScope_Subtree, &condition) else {
                if !IsWindow(Some(hwnd)).as_bool() {
                    continue;
                }
                return None;
            };
            let Ok(len) = fields.Length() else {
                if !IsWindow(Some(hwnd)).as_bool() {
                    continue;
                }
                return None;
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
    Some(rects)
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
type CaptureMaskFlight = (Instant, mpsc::Receiver<Option<Vec<[f64; 4]>>>);

#[derive(Default)]
pub(super) struct CaptureSecureMask {
    by_pid: HashMap<u32, (Instant, Vec<[f64; 4]>)>,
    last_roots_by_pid: HashMap<u32, HashSet<isize>>,
    unseen_first_seen: HashMap<u32, Instant>,
    scan_failed_since: HashMap<u32, Instant>,
    flights: HashMap<u32, CaptureMaskFlight>,
    active_worker_pids: Arc<Mutex<HashSet<u32>>>,
}

impl CaptureSecureMask {
    pub fn reset(&mut self) {
        self.by_pid.clear();
        self.last_roots_by_pid.clear();
        self.unseen_first_seen.clear();
        self.scan_failed_since.clear();
        self.flights.clear();
    }

    fn invalidate_on_new_windows(
        &mut self,
        target_pids: &[u32],
        self_pid: u32,
        roots_by_pid: &HashMap<u32, Vec<isize>>,
    ) {
        let target_set: HashSet<u32> = target_pids
            .iter()
            .copied()
            .filter(|&pid| pid != 0 && pid != self_pid)
            .collect();
        self.last_roots_by_pid
            .retain(|pid, _| target_set.contains(pid) || self.by_pid.contains_key(pid));
        for &pid in target_pids {
            if pid == 0 || pid == self_pid {
                continue;
            }
            let Some(roots) = roots_by_pid.get(&pid) else {
                continue;
            };
            let current: HashSet<isize> = roots.iter().copied().collect();
            let prev = self.last_roots_by_pid.insert(pid, current.clone());
            if let Some(prev) = prev
                && !current.is_subset(&prev)
            {
                // An already-open app opened a new window/dialog: drop its stale clean cache
                // so frame #1 waits/holds for a fresh scan of the new window.
                self.by_pid.remove(&pid);
                self.flights.remove(&pid);
                self.scan_failed_since.remove(&pid);
            }
        }
    }

    fn harvest_flights(&mut self, now: Instant) {
        let mut completed: Vec<(u32, Vec<[f64; 4]>)> = Vec::new();
        let mut errored: Vec<u32> = Vec::new();
        let mut dropped: Vec<u32> = Vec::new();
        for (&pid, (deadline, rx)) in &self.flights {
            match rx.try_recv() {
                Ok(Some(rects)) => completed.push((pid, rects)),
                Ok(None) => errored.push(pid),
                Err(mpsc::TryRecvError::Empty) if now < *deadline => {}
                _ => dropped.push(pid),
            }
        }
        for (pid, rects) in completed {
            self.flights.remove(&pid);
            self.unseen_first_seen.remove(&pid);
            self.scan_failed_since.remove(&pid);
            self.by_pid.insert(pid, (now, rects));
        }
        for pid in errored {
            self.flights.remove(&pid);
            self.scan_failed_since.entry(pid).or_insert(now);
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
        F: FnMut(u32) -> Option<mpsc::Receiver<Option<Vec<[f64; 4]>>>>,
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
        self.scan_failed_since.retain(|pid, _| target_set.contains(pid));

        let actual_grab = !initial_wait.is_zero();
        let mut unseen_within_grace: Vec<u32> = Vec::new();
        for &pid in target_pids {
            if pid == 0 || pid == self_pid {
                continue;
            }
            let due = match self.by_pid.get(&pid) {
                Some((at, _)) => {
                    self.scan_failed_since.contains_key(&pid) || now.saturating_duration_since(*at) >= CAPTURE_MASK_TTL
                }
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
                    Some(Ok(Some(rects))) => {
                        self.flights.remove(&pid);
                        self.unseen_first_seen.remove(&pid);
                        self.scan_failed_since.remove(&pid);
                        self.by_pid.insert(pid, (Instant::now(), rects));
                    }
                    Some(Ok(None)) => {
                        self.flights.remove(&pid);
                        self.scan_failed_since.entry(pid).or_insert_with(Instant::now);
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

        // Fail closed within the bounded grace window whenever a visible PID's UIA scan
        // returned an error (`Ok(None)`) and we do not have prior non-empty masks covering it.
        if actual_grab {
            let after_check = Instant::now();
            let hold_for_scan_error = target_pids.iter().any(|pid| {
                *pid != 0
                    && *pid != self_pid
                    && self.by_pid.get(pid).is_none_or(|(_, r)| r.is_empty())
                    && self.scan_failed_since.get(pid).is_some_and(|started| {
                        after_check.saturating_duration_since(*started) < CAPTURE_MASK_INITIAL_GRACE
                    })
            });
            if hold_for_scan_error {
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
        let mut roots_by_pid: HashMap<u32, Vec<isize>> = HashMap::new();
        for &scan_pid in &target_pids {
            if scan_pid != 0 && scan_pid != self_pid {
                roots_by_pid.insert(
                    scan_pid,
                    crate::winlist::secure_scan_window_roots(&raws, self_pid, scan_pid, region),
                );
            }
        }
        self.invalidate_on_new_windows(&target_pids, self_pid, &roots_by_pid);
        let initial_wait = if blocking_budget_ms > 0 {
            CAPTURE_MASK_INITIAL_WAIT
        } else {
            Duration::ZERO
        };
        let active_pids = Arc::clone(&self.active_worker_pids);
        self.evaluate_multi_pid(now, focused, &target_pids, self_pid, initial_wait, |scan_pid| {
            let roots = roots_by_pid.get(&scan_pid).cloned().unwrap_or_default();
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
fn focused_password_bounds_mask_known_and_hold_missing_or_invalid() {
    let region = [0.0, 0.0, 1920.0, 1080.0];
    // Known intersecting bounds -> 0 ms pixel black-out mask (never full-frame hold).
    assert_eq!(
        classify_focused_password_bounds(Some([100, 120, 300, 150]), region, || false),
        FocusedPasswordCheck::Rect([100.0, 120.0, 200.0, 30.0])
    );
    // Known bounds completely on an unshared display -> ignored.
    assert_eq!(
        classify_focused_password_bounds(Some([2100, 120, 2300, 150]), region, || false),
        FocusedPasswordCheck::None
    );
    // Missing, zero-sized, or inverted bounds on the shared display -> 0 ms full-frame hold.
    for bad in [
        None,
        Some([100, 120, 100, 150]),
        Some([100, 120, 300, 120]),
        Some([300, 150, 100, 120]),
    ] {
        assert_eq!(
            classify_focused_password_bounds(bad, region, || false),
            FocusedPasswordCheck::Hold
        );
    }
    // Missing bounds when enclosing window is provably on an unshared display -> ignored.
    assert_eq!(
        classify_focused_password_bounds(None, region, || true),
        FocusedPasswordCheck::None
    );
    // Negative-coordinate secondary monitor (left of primary) intersects and masks accurately.
    let left_monitor = [-1920.0, 0.0, 1920.0, 1080.0];
    assert_eq!(
        classify_focused_password_bounds(Some([-1800, 200, -1560, 232]), left_monitor, || false),
        FocusedPasswordCheck::Rect([-1800.0, 200.0, 240.0, 32.0])
    );
    assert_eq!(
        classify_focused_password_bounds(Some([100, 200, 300, 232]), left_monitor, || false),
        FocusedPasswordCheck::None
    );
}

#[test]
fn focus_leave_and_multi_window_switch_recover_hold_and_retain_up_to_six_pids() {
    assert_eq!(crate::winlist::MAX_VISIBLE_SECURE_SCAN_PIDS, 6);
    let mut mask = CaptureSecureMask::default();
    let t0 = Instant::now();
    let pids = [11_u32, 12, 13, 14, 15, 16];
    let focused_pw = [25.0, 35.0, 160.0, 26.0];
    let rect_for = |pid: u32| [f64::from(pid) * 10.0, 120.0, 140.0, 24.0];

    // 1. Known-bounds focused password + 6 visible window owners -> 0 ms mask with all 7 rects.
    let v_masked = mask.evaluate_multi_pid(
        t0,
        FocusedPasswordCheck::Rect(focused_pw),
        &pids,
        999,
        Duration::from_millis(20),
        |pid| {
            let (tx, rx) = mpsc::sync_channel(1);
            let _ = tx.send(vec![rect_for(pid)]);
            Some(rx)
        },
    );
    let expected_all: Vec<[f64; 4]> = std::iter::once(focused_pw)
        .chain(pids.iter().copied().map(rect_for))
        .collect();
    assert_eq!(v_masked, SecureMaskVerdict::Mask(expected_all));

    // 2. Missing-bounds / fail-closed focus probe -> 0 ms full-frame hold without scanning.
    let mut dispatched_on_hold = false;
    let v_hold = mask.evaluate_multi_pid(
        t0 + Duration::from_millis(50),
        FocusedPasswordCheck::Hold,
        &pids,
        999,
        Duration::from_millis(20),
        |_| {
            dispatched_on_hold = true;
            None
        },
    );
    assert_eq!(v_hold, SecureMaskVerdict::Hold);
    assert!(!dispatched_on_hold);

    // 3. Focus leaves the uncheckable password field onto another window -> hold clears
    //    immediately while all 6 visible background password rects remain masked.
    let reordered = [14_u32, 11, 12, 13, 15, 16];
    let v_recovered = mask.evaluate_multi_pid(
        t0 + Duration::from_millis(100),
        FocusedPasswordCheck::None,
        &reordered,
        999,
        Duration::from_millis(20),
        |_| None,
    );
    let expected_reordered: Vec<[f64; 4]> = reordered.iter().copied().map(rect_for).collect();
    assert_eq!(v_recovered, SecureMaskVerdict::Mask(expected_reordered));
}

#[test]
fn roi_cropped_frame_masks_password_pixels_and_holds_on_unbounded_focus() {
    let surface_region = [1920.0, 0.0, 160.0, 120.0];
    let focused_pw = [1940.0, 10.0, 40.0, 20.0];
    let mut mask = CaptureSecureMask::default();

    // 1. Known-bounds focused password overlapping ROI [0, 0, 500, 500] (top-left 80x60 px):
    //    redacts password pixels to black before cropping while preserving surrounding ROI pixels.
    let verdict = mask.evaluate_multi_pid(
        Instant::now(),
        FocusedPasswordCheck::Rect(focused_pw),
        &[10],
        999,
        Duration::from_millis(20),
        |_| {
            let (tx, rx) = mpsc::sync_channel(1);
            let _ = tx.send(Vec::new());
            Some(rx)
        },
    );
    let SecureMaskVerdict::Mask(rects) = verdict else {
        panic!("expected mask verdict for known-bounds focused password, got {verdict:?}");
    };
    let mut img = crate::frame::Bgra {
        width: 160,
        height: 120,
        data: vec![255; 160 * 120 * 4],
    };
    let masked_count = crate::frame::redact_bgra_rects(&mut img, [surface_region[0], surface_region[1]], &rects);
    assert_eq!(masked_count, 1);

    let (px, crop_region) =
        crate::frame::resolve_roi_pixel_bounds(160, 120, surface_region, 96, [0, 0, 500, 500], &[], None).unwrap();
    assert_eq!(px, [0, 0, 80, 60]);
    assert_eq!(crop_region, [0.0, 0.0, 500.0, 500.0]);
    let roi = crate::frame::crop(
        &img,
        [surface_region[0], surface_region[1]],
        [
            surface_region[0] + px[0] as f64,
            surface_region[1] + px[1] as f64,
            px[2] as f64,
            px[3] as f64,
        ],
    )
    .unwrap();
    let pixel = |b: &crate::frame::Bgra, x: u32, y: u32| -> [u8; 4] {
        let i = (y as usize * b.width as usize + x as usize) * 4;
        [b.data[i], b.data[i + 1], b.data[i + 2], b.data[i + 3]]
    };
    assert_eq!(pixel(&roi, 30, 20), [0, 0, 0, 255]);
    assert_eq!(pixel(&roi, 5, 50), [255, 255, 255, 255]);

    // 2. Unknown/missing bounds on focused password -> 0 ms full-frame hold before ROI encode.
    let held = mask.evaluate_multi_pid(
        Instant::now(),
        FocusedPasswordCheck::Hold,
        &[10],
        999,
        Duration::from_millis(20),
        |_| None,
    );
    assert_eq!(held, SecureMaskVerdict::Hold);
}

#[test]
fn session_frames_held_debounces_two_seconds_and_omits_field_on_recovery_including_roi() {
    use freefall_client_core::backend::{Backends, CAPTURE_FRAME_HELD, Capture, Frame, FrameCaptureTime, GrabOptions};
    use freefall_client_core::fakes::{FIXTURE_JPEG, FIXTURE_SIZE, FakeAccessibility, FakeInput, FakeProbe};
    use freefall_client_core::privacy::CapturePlan;
    use freefall_client_core::protocol::{DisplayInfo, Envelope, Mode, ev};
    use freefall_client_core::session::{Client, ClientConfig};
    use freefall_client_core::transport::{Incoming, MemTransport, Transport, mem_pair};
    use std::cell::RefCell;
    use std::rc::Rc;

    struct MaskDrivenCapture {
        focused: Rc<RefCell<FocusedPasswordCheck>>,
        mask: CaptureSecureMask,
        last_crop_region: Option<[f64; 4]>,
        last_masked_rects: Rc<RefCell<Vec<[f64; 4]>>>,
    }

    impl Capture for MaskDrivenCapture {
        fn selected_display(&self) -> Option<u32> {
            Some(1)
        }

        fn displays(&self) -> Vec<DisplayInfo> {
            vec![DisplayInfo {
                id: 1,
                width_pt: 1280.0,
                height_pt: 800.0,
                scale: 1.0,
                origin: [0.0, 0.0],
            }]
        }

        fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
            (display == 1).then_some([0.0, 0.0, 1280.0, 800.0])
        }

        fn supports_frame_inspect(&self) -> bool {
            true
        }

        fn supports_frame_inspect_region(&self) -> bool {
            true
        }

        fn take_last_crop_region(&mut self) -> Option<[f64; 4]> {
            self.last_crop_region.take()
        }

        fn grab(&mut self, display: u32, plan: &CapturePlan) -> Result<Frame, String> {
            self.grab_with_options(display, plan, GrabOptions::default())
                .map(|(frame, _)| frame)
        }

        fn grab_with_options(
            &mut self,
            _display: u32,
            _plan: &CapturePlan,
            opts: GrabOptions,
        ) -> Result<(Frame, FrameCaptureTime), String> {
            self.last_crop_region = None;
            let focused = *self.focused.borrow();
            let verdict =
                self.mask
                    .evaluate_multi_pid(Instant::now(), focused, &[10], 999, Duration::from_millis(20), |_| {
                        let (tx, rx) = mpsc::sync_channel(1);
                        let _ = tx.send(Vec::new());
                        Some(rx)
                    });
            match verdict {
                SecureMaskVerdict::Hold => Err(CAPTURE_FRAME_HELD.into()),
                SecureMaskVerdict::Mask(rects) => {
                    *self.last_masked_rects.borrow_mut() = rects;
                    if let Some([x, y, w, h]) = opts.inspect_region {
                        self.last_crop_region = Some([x as f64, y as f64, w as f64, h as f64]);
                    }
                    Ok((
                        Frame {
                            jpeg: FIXTURE_JPEG.to_vec(),
                            width: FIXTURE_SIZE[0],
                            height: FIXTURE_SIZE[1],
                        },
                        FrameCaptureTime::Unsupported,
                    ))
                }
            }
        }
    }

    fn drain_all(peer: &mut MemTransport) -> (usize, Vec<Envelope>) {
        let mut binaries = 0;
        let mut texts = Vec::new();
        while let Ok(Some(msg)) = peer.recv(Duration::ZERO) {
            match msg {
                Incoming::Binary(_) => binaries += 1,
                Incoming::Text(text) => texts.push(serde_json::from_str(&text).unwrap()),
                Incoming::Closed => break,
            }
        }
        (binaries, texts)
    }

    let (client_end, mut peer) = mem_pair();
    let focused = Rc::new(RefCell::new(FocusedPasswordCheck::Rect([40.0, 50.0, 180.0, 28.0])));
    let last_masked_rects = Rc::new(RefCell::new(Vec::new()));
    let backends = Backends {
        capture: Box::new(MaskDrivenCapture {
            focused: Rc::clone(&focused),
            mask: CaptureSecureMask::default(),
            last_crop_region: None,
            last_masked_rects: Rc::clone(&last_masked_rects),
        }),
        ax: Box::new(FakeAccessibility::default()),
        input: Box::new(FakeInput::default()),
        probe: Box::new(FakeProbe::default()),
        overlay: None,
    };
    let mut cfg = ClientConfig::new("stardive-windows/0.2");
    cfg.mode = Mode::Drive;
    let mut client = Client::new(cfg, client_end, backends);
    let created = Envelope {
        kind: ev::SESSION_CREATED.into(),
        id: None,
        session: Some("s_hold".into()),
        ts: 0.0,
        data: serde_json::json!({"session": "s_hold", "brain": "fake", "provider": "local:fake"}),
    };
    peer.send_text(serde_json::to_string(&created).unwrap()).unwrap();
    client.start(Duration::from_secs(1)).unwrap();
    let _ = drain_all(&mut peer);

    // 1. Known-bounds focused password -> 0 ms mask, continues streaming full-screen and ROI.
    assert!(client.capture_once().unwrap());
    assert_eq!(last_masked_rects.borrow().as_slice(), &[[40.0, 50.0, 180.0, 28.0]]);
    let (bin_full, txt_full) = drain_all(&mut peer);
    assert_eq!(bin_full, 1);
    assert!(txt_full.iter().any(|e| e.kind == ev::FRAME_META));
    assert!(
        !txt_full
            .iter()
            .any(|e| e.kind == ev::CLIENT_STATE && e.data.get("frames_held").is_some())
    );

    assert!(client.capture_inspect_region(1280, [0, 0, 500, 500]).unwrap());
    let (bin_roi, txt_roi) = drain_all(&mut peer);
    assert_eq!(bin_roi, 1);
    assert!(
        txt_roi
            .iter()
            .any(|e| e.kind == ev::FRAME_META && e.data.get("crop_region").is_some())
    );

    // 2. Transient (< 2.0 s) unknown/missing-bounds hold: 0 frames emitted for full-screen & ROI,
    //    no `frames_held` published yet, and focus-leave recovers cleanly.
    *focused.borrow_mut() = FocusedPasswordCheck::Hold;
    assert!(!client.capture_once().unwrap());
    assert!(!client.capture_inspect_region(1280, [0, 0, 500, 500]).unwrap());
    let (bin_transient, txt_transient) = drain_all(&mut peer);
    assert_eq!(bin_transient, 0);
    assert!(
        !txt_transient
            .iter()
            .any(|e| e.kind == ev::CLIENT_STATE && e.data.get("frames_held").is_some())
    );

    *focused.borrow_mut() = FocusedPasswordCheck::None;
    assert!(client.capture_once().unwrap());
    let (bin_early_rec, txt_early_rec) = drain_all(&mut peer);
    assert_eq!(bin_early_rec, 1);
    assert!(
        !txt_early_rec
            .iter()
            .any(|e| e.kind == ev::CLIENT_STATE && e.data.get("frames_held").is_some())
    );

    // 3. Sustained (>= 2.0 s) hold publishes `frames_held` + `frames_held_since`, holds ROI at
    //    0 frames, and focus-leave recovery omits both keys from `client.state`.
    *focused.borrow_mut() = FocusedPasswordCheck::Hold;
    assert!(!client.capture_once().unwrap());
    let (bin_start, txt_start) = drain_all(&mut peer);
    assert_eq!(bin_start, 0);
    assert!(
        !txt_start
            .iter()
            .any(|e| e.kind == ev::CLIENT_STATE && e.data.get("frames_held").is_some())
    );

    std::thread::sleep(Duration::from_millis(2050));
    assert!(!client.capture_once().unwrap());
    assert!(!client.capture_inspect_region(1280, [0, 0, 500, 500]).unwrap());
    let (bin_sustained, txt_sustained) = drain_all(&mut peer);
    assert_eq!(bin_sustained, 0);
    let held_state = txt_sustained
        .iter()
        .rev()
        .find(|e| e.kind == ev::CLIENT_STATE)
        .expect("expected client.state after >= 2.0 s hold");
    assert_eq!(held_state.data["frames_held"], "password");
    assert!(held_state.data["frames_held_since"].is_f64());

    *focused.borrow_mut() = FocusedPasswordCheck::None;
    assert!(client.capture_once().unwrap());
    let (bin_after, txt_after) = drain_all(&mut peer);
    assert_eq!(bin_after, 1);
    let recovered_state = txt_after
        .iter()
        .rev()
        .find(|e| e.kind == ev::CLIENT_STATE)
        .expect("expected recovery client.state");
    assert!(recovered_state.data.get("frames_held").is_none());
    assert!(recovered_state.data.get("frames_held_since").is_none());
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
            let _ = tx.send(Some(rects));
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
            let _ = tx.send(Some(vec![]));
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
    let (_hold_tx, hold_rx) = mpsc::sync_channel::<Option<Vec<[f64; 4]>>>(1);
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
fn uia_scan_error_fails_closed_and_new_window_invalidates_open_app_cache() {
    let mut mask = CaptureSecureMask::default();
    let t0 = Instant::now();
    let r_pw = [120.0, 140.0, 220.0, 32.0];

    // 1. UIA scan error (`None`) on a visible PID must NOT cache `[]` and must hold within grace.
    let v_err = mask.evaluate_multi_pid(
        t0,
        FocusedPasswordCheck::None,
        &[50],
        999,
        Duration::from_millis(20),
        |_| {
            let (tx, rx) = mpsc::sync_channel(1);
            let _ = tx.send(None);
            Some(rx)
        },
    );
    assert_eq!(v_err, SecureMaskVerdict::Hold);
    assert!(!mask.by_pid.contains_key(&50), "scan error must never cache empty []");

    // 2. Previously masked PID whose refresh scan fails keeps its cached password rects.
    let v_ok = mask.evaluate_multi_pid(
        t0 + Duration::from_millis(50),
        FocusedPasswordCheck::None,
        &[50],
        999,
        Duration::from_millis(20),
        |_| {
            let (tx, rx) = mpsc::sync_channel(1);
            let _ = tx.send(Some(vec![r_pw]));
            Some(rx)
        },
    );
    assert_eq!(v_ok, SecureMaskVerdict::Mask(vec![r_pw]));
    let v_refresh_err = mask.evaluate_multi_pid(
        t0 + Duration::from_secs(1),
        FocusedPasswordCheck::None,
        &[50],
        999,
        Duration::from_millis(20),
        |_| {
            let (tx, rx) = mpsc::sync_channel(1);
            let _ = tx.send(None);
            Some(rx)
        },
    );
    // Harvested on next tick: must retain `r_pw` instead of overwriting with `[]`.
    assert_eq!(v_refresh_err, SecureMaskVerdict::Mask(vec![r_pw]));
    let v_after_harvest = mask.evaluate_multi_pid(
        t0 + Duration::from_millis(1050),
        FocusedPasswordCheck::None,
        &[50],
        999,
        Duration::from_millis(20),
        |_| None,
    );
    assert_eq!(v_after_harvest, SecureMaskVerdict::Mask(vec![r_pw]));

    // 3. Already-open app cached clean (`[]`) opens a new window HWND: invalidates cache and
    //    waits/masks on frame #1 instead of leaking stale `[]`.
    let mut roots_initial = HashMap::new();
    roots_initial.insert(60u32, vec![1001isize]);
    mask.invalidate_on_new_windows(&[60], 999, &roots_initial);
    let v_clean = mask.evaluate_multi_pid(
        t0,
        FocusedPasswordCheck::None,
        &[60],
        999,
        Duration::from_millis(20),
        |_| {
            let (tx, rx) = mpsc::sync_channel(1);
            let _ = tx.send(Some(vec![]));
            Some(rx)
        },
    );
    assert_eq!(v_clean, SecureMaskVerdict::Mask(vec![]));

    let mut roots_with_dialog = HashMap::new();
    roots_with_dialog.insert(60u32, vec![1001isize, 2002isize]);
    mask.invalidate_on_new_windows(&[60], 999, &roots_with_dialog);
    let v_dialog = mask.evaluate_multi_pid(
        t0 + Duration::from_millis(50),
        FocusedPasswordCheck::None,
        &[60],
        999,
        Duration::from_millis(20),
        |_| {
            let (tx, rx) = mpsc::sync_channel(1);
            let _ = tx.send(Some(vec![r_pw]));
            Some(rx)
        },
    );
    assert_eq!(v_dialog, SecureMaskVerdict::Mask(vec![r_pw]));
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
