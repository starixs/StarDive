//! The user-input monitor: WH_KEYBOARD_LL and WH_MOUSE_LL on a thread of its
//! own with a message loop. Every event is passed on (CallNextHookEx); a copy
//! goes to the session through a channel, via [`crate::hooks`]. Esc twice
//! stops everything; other user input while the agent works takes over.

use std::collections::HashMap;
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::mpsc::{Receiver, Sender, channel};
use std::sync::{Arc, Condvar, Mutex, OnceLock};
use std::time::{Duration, Instant};

use freefall_client_core::final_gate::FinalReviewGate;
use freefall_client_core::safety::{KillSwitch, UserEvent, UserEventKind};
use windows::Win32::Foundation::{HINSTANCE, HWND, LPARAM, LRESULT, POINT, RECT, WPARAM};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::System::Threading::GetCurrentThreadId;
use windows::Win32::UI::Accessibility::{HWINEVENTHOOK, SetWinEventHook, UnhookWinEvent};
use windows::Win32::UI::WindowsAndMessaging::{
    CallNextHookEx, DispatchMessageW, GetMessageW, GetWindowThreadProcessId, HC_ACTION, KBDLLHOOKSTRUCT, MSG,
    MSLLHOOKSTRUCT, PostThreadMessageW, SetWindowsHookExW, TranslateMessage, UnhookWindowsHookEx, WH_KEYBOARD_LL,
    WH_MOUSE_LL, WM_QUIT,
};
use windows::Win32::UI::WindowsAndMessaging::{EVENT_SYSTEM_DESKTOPSWITCH, WINEVENT_OUTOFCONTEXT};

use super::desktop_guard::{self, CURRENT, DesktopGuard, Reason};
use crate::hooks::{self, Pumped};

type FinalGateHook = (Arc<FinalReviewGate>, Instant, bool);
// A hook that is still winding down can only signal its original run.
struct HookSink {
    tx: Sender<UserEvent>,
    background: bool,
    kill: KillSwitch,
    emergency: Option<Arc<dyn Fn() + Send + Sync>>,
}
thread_local! {
    static SINK: std::cell::RefCell<Option<HookSink>> = const { std::cell::RefCell::new(None) };
}
/// Optional synchronous Gate 1 fence updated directly on the low-level hook thread.
static FINAL_GATE: OnceLock<Mutex<Option<FinalGateHook>>> = OnceLock::new();

static CLOCK: OnceLock<Instant> = OnceLock::new();

pub fn attach_final_gate(gate: Arc<FinalReviewGate>, started: Instant, interrupts_on_input: bool) {
    let slot = FINAL_GATE.get_or_init(|| Mutex::new(None));
    if let Ok(mut g) = slot.lock() {
        *g = Some((gate, started, interrupts_on_input));
    }
}

pub fn detach_final_gate() {
    if let Some(slot) = FINAL_GATE.get()
        && let Ok(mut g) = slot.lock()
    {
        *g = None;
    }
}

fn now() -> f64 {
    CLOCK.get_or_init(Instant::now).elapsed().as_secs_f64()
}

/// Key or button presses and scrolls by the user (not the agent's own
/// tagged input), counted on the hook thread. Drive mode reads it between
/// typed characters to stop a long line at once (`keys::TypingWatch`); the
/// events still go to the session, which decides Esc twice or a takeover.
static USER_INPUT: AtomicU64 = AtomicU64::new(0);
// A user move interrupts a glide even though it doesn't interrupt typing.
static USER_MOTION: AtomicU64 = AtomicU64::new(0);
static PIPE_CLOSED: AtomicBool = AtomicBool::new(false);

pub fn pipe_closed() {
    PIPE_CLOSED.store(true, Ordering::SeqCst);
}

pub(super) fn motion_epoch() -> Option<(u64, u64)> {
    let input = user_input_count();
    (input != u64::MAX && !PIPE_CLOSED.load(Ordering::SeqCst)).then(|| (input, USER_MOTION.load(Ordering::SeqCst)))
}

/// The user-input count; `u64::MAX` once the hooks are lost (Esc twice can
/// no longer be seen, so typing stops).
pub fn user_input_count() -> u64 {
    if CURRENT
        .lock()
        .map_or(true, |g| g.as_ref().is_some_and(|g| g.reason().is_some()))
    {
        return u64::MAX;
    }
    USER_INPUT.load(Ordering::SeqCst)
}

impl HookSink {
    fn forward(&mut self, e: UserEvent) {
        if hooks::counts_as_user_input(&e) {
            let is_kill = matches!(e.kind, UserEventKind::KeyDown { escape: true }) && self.kill.on_escape(e.t);
            if is_kill && let Some(stop) = &self.emergency {
                stop();
            }
            USER_INPUT.fetch_add(1, Ordering::SeqCst);
            if let Some(slot) = FINAL_GATE.get()
                && let Ok(guard) = slot.try_lock()
                && let Some((gate, started, interrupts_on_input)) = guard.as_ref()
            {
                let now_secs = started.elapsed().as_secs_f64();
                if is_kill || (!self.background && *interrupts_on_input && gate.is_agent_busy()) {
                    // Match macOS ClientSession.swift (#699): record the hardware timestamp
                    // and arm the physical takeover cooldown synchronously only on actual
                    // takeover (Drive + busy) or double-Esc kill-switch, never while
                    // idle/inferring, and never speculatively advancing min_accepted_epoch.
                    gate.record_interrupt_with_takeover(now_secs, false, true);
                } else if !self.background && *interrupts_on_input && gate.in_takeover_cooldown(now_secs) {
                    // Match macOS InputTap.onPhysicalActivity -> handlePhysicalActivity:
                    // extend the quiescent cooldown window while the user keeps typing/clicking.
                    gate.record_physical_activity(now_secs);
                }
            }
        }
        let _ = self.tx.send(e);
    }
}

fn forward(e: Option<UserEvent>) {
    if let Some(e) = e {
        SINK.with_borrow_mut(|slot| {
            if let Some(sink) = slot {
                sink.forward(e);
            }
        });
    }
}

thread_local! {
    static DESKTOP: std::cell::OnceCell<Arc<DesktopGuard>> = const { std::cell::OnceCell::new() };
}

// Even a switch back between two samples invalidates the previous run.
// OUTOFCONTEXT delivers the notification on the installing thread.
unsafe extern "system" fn switched(
    _: HWINEVENTHOOK,
    _: u32,
    _: windows::Win32::Foundation::HWND,
    _: i32,
    _: i32,
    _: u32,
    _: u32,
) {
    DESKTOP.with(|slot| {
        if let Some(guard) = slot.get() {
            guard.stop(Reason::Desktop);
        }
    });
}

unsafe extern "system" fn keyboard(code: i32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    if code == HC_ACTION as i32 {
        use windows::Win32::UI::WindowsAndMessaging::{
            LLKHF_INJECTED, LLKHF_LOWER_IL_INJECTED, WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP,
        };
        // SAFETY: for HC_ACTION, lparam points to a KBDLLHOOKSTRUCT.
        let k = unsafe { &*(lparam.0 as *const KBDLLHOOKSTRUCT) };
        let msg = wparam.0 as u32;
        let injected = (k.flags.0 & (LLKHF_INJECTED.0 | LLKHF_LOWER_IL_INJECTED.0)) != 0;
        let is_down = matches!(msg, WM_KEYDOWN | WM_SYSKEYDOWN);
        let is_up = matches!(msg, WM_KEYUP | WM_SYSKEYUP);
        // Exempt StarDive's own global voice/task shortcut prefix (350 ms) and release (800 ms)
        // from triggering Drive takeover (1:1 with macOS ClientSession.exemptShortcuts).
        let exempt =
            !injected && (is_down || is_up) && crate::voice_shortcut::should_exempt_drive_key(k.vkCode, is_down);
        if !exempt {
            forward(hooks::keyboard(msg, k.vkCode, k.dwExtraInfo, now()));
        }
    }
    // SAFETY: always pass the event on; the monitor never swallows input.
    unsafe { CallNextHookEx(None, code, wparam, lparam) }
}

// Pointer moves and clicks over our own non-activating floating windows
// (Agent Island, CornerAnswer, Pinned widgets, confirmation surface) belong to
// StarDive's UI controls and must never trigger a Drive physical takeover
// (1:1 parity with macOS ClientSession.isOwnIslandInteraction).
static ISLAND_HWND: std::sync::atomic::AtomicIsize = std::sync::atomic::AtomicIsize::new(0);
static CONFIRM_HWND: std::sync::atomic::AtomicIsize = std::sync::atomic::AtomicIsize::new(0);
static ANSWER_HWND: std::sync::atomic::AtomicIsize = std::sync::atomic::AtomicIsize::new(0);
static ISLAND_DRAGGING: AtomicBool = AtomicBool::new(false);
static AGENT_PASS_THROUGH_DEPTH: AtomicUsize = AtomicUsize::new(0);
static PINNED_HWNDS: [std::sync::atomic::AtomicIsize; 8] = [
    std::sync::atomic::AtomicIsize::new(0),
    std::sync::atomic::AtomicIsize::new(0),
    std::sync::atomic::AtomicIsize::new(0),
    std::sync::atomic::AtomicIsize::new(0),
    std::sync::atomic::AtomicIsize::new(0),
    std::sync::atomic::AtomicIsize::new(0),
    std::sync::atomic::AtomicIsize::new(0),
    std::sync::atomic::AtomicIsize::new(0),
];
pub fn set_island_window(hwnd: isize) {
    ISLAND_HWND.store(hwnd, Ordering::Release);
}
pub fn set_island_dragging(active: bool) {
    ISLAND_DRAGGING.store(active, Ordering::Release);
}
pub fn set_confirm_window(hwnd: isize) {
    CONFIRM_HWND.store(hwnd, Ordering::Release);
}
pub fn set_answer_window(hwnd: isize) {
    let prev = ANSWER_HWND.swap(hwnd, Ordering::AcqRel);
    if hwnd == 0 && prev != 0 {
        forget_overlay_if_idle(prev);
    }
}
pub fn is_agent_pass_through_active() -> bool {
    AGENT_PASS_THROUGH_DEPTH.load(Ordering::Acquire) > 0
}
pub fn set_pinned_window(hwnd: isize) {
    let prev = PINNED_HWNDS[0].swap(hwnd, Ordering::AcqRel);
    if hwnd == 0 && prev != 0 {
        forget_overlay_if_idle(prev);
    }
}
pub fn add_pinned_window(hwnd: isize) {
    if hwnd == 0 {
        return;
    }
    for slot in &PINNED_HWNDS {
        if slot.load(Ordering::Acquire) == hwnd {
            return;
        }
    }
    for slot in &PINNED_HWNDS {
        if slot
            .compare_exchange(0, hwnd, Ordering::AcqRel, Ordering::Acquire)
            .is_ok()
        {
            return;
        }
    }
}
pub fn remove_pinned_window(hwnd: isize) {
    if hwnd == 0 {
        return;
    }
    for slot in &PINNED_HWNDS {
        let _ = slot.compare_exchange(hwnd, 0, Ordering::AcqRel, Ordering::Acquire);
    }
    forget_overlay_if_idle(hwnd);
}

/// Callback registered by the Tauri desktop host so `SetWindowLongPtrW(GWL_EXSTYLE)`
/// for overlay HWNDs always runs exclusively on the HWND's owning UI thread (zero
/// cross-thread Win32 `WM_STYLECHANGING` blocking / deadlock).
pub type OverlayStyleDispatcher = Arc<dyn Fn(Vec<isize>, Option<Arc<dyn Fn() + Send + Sync>>) + Send + Sync>;

static OVERLAY_STYLE_DISPATCHER: OnceLock<Mutex<Option<OverlayStyleDispatcher>>> = OnceLock::new();

fn overlay_style_dispatcher() -> &'static Mutex<Option<OverlayStyleDispatcher>> {
    OVERLAY_STYLE_DISPATCHER.get_or_init(|| Mutex::new(None))
}

pub fn register_overlay_style_dispatcher(dispatcher: OverlayStyleDispatcher) {
    let mut slot = overlay_style_dispatcher().lock().unwrap_or_else(|e| e.into_inner());
    *slot = Some(dispatcher);
}

#[derive(Default, Clone, Debug)]
struct PassThroughEntry {
    lease_count: usize,
    /// Explicitly managed UI click-through preference (true = ignore cursor events,
    /// false = interactive). Set by the Tauri shell for `island`, `answer`, `pinned`.
    desired_click_through: Option<bool>,
    /// True when the HWND is managed by the Tauri shell (`island`/`answer`/`pinned`),
    /// which pairs `WS_EX_TRANSPARENT | WS_EX_LAYERED` when toggling click-through.
    managed_by_tauri: bool,
    /// Fallback pre-lease click-through state for unmanaged overlays (when
    /// `desired_click_through` is `None`).
    pre_lease_captured: bool,
    pre_lease_had_click_through: bool,
    /// True if pass-through itself added `WS_EX_LAYERED` onto an unmanaged window so
    /// restoring interactivity never strips a pre-existing `WS_EX_LAYERED` bit.
    added_layered_by_pass_through: bool,
}

impl PassThroughEntry {
    fn effective_click_through(&self) -> bool {
        self.lease_count > 0 || self.desired_click_through.unwrap_or(self.pre_lease_had_click_through)
    }

    fn should_clear_layered_on_restore(&self) -> bool {
        self.managed_by_tauri || self.added_layered_by_pass_through
    }
}

#[derive(Default)]
struct PassThroughTracker {
    entries: HashMap<isize, PassThroughEntry>,
}

impl PassThroughTracker {
    fn set_desired_click_through(&mut self, hwnd: isize, ignore: bool) -> (bool, bool) {
        let entry = self.entries.entry(hwnd).or_default();
        entry.desired_click_through = Some(ignore);
        entry.managed_by_tauri = true;
        (entry.effective_click_through(), entry.should_clear_layered_on_restore())
    }

    fn acquire_lease(&mut self, hwnd: isize) {
        let entry = self.entries.entry(hwnd).or_default();
        entry.lease_count += 1;
    }

    fn release_lease(&mut self, hwnd: isize) {
        if let Some(entry) = self.entries.get_mut(&hwnd) {
            entry.lease_count = entry.lease_count.saturating_sub(1);
        }
    }

    fn style_plan(
        &mut self,
        hwnd: isize,
        current_ex_style: isize,
        transparent_bit: isize,
        layered_bit: isize,
    ) -> Option<(bool, bool)> {
        let entry = self.entries.entry(hwnd).or_default();
        let both = transparent_bit | layered_bit;
        if !entry.managed_by_tauri
            && entry.desired_click_through.is_none()
            && entry.lease_count == 0
            && !entry.pre_lease_captured
        {
            // Lease was acquired and rolled back before the owner thread ever touched this window: no-op.
            self.entries.remove(&hwnd);
            return None;
        }
        if !entry.managed_by_tauri
            && entry.desired_click_through.is_none()
            && entry.lease_count > 0
            && !entry.pre_lease_captured
        {
            // Capture pre-lease state once on the first owning-thread sync while a lease is active.
            entry.pre_lease_captured = true;
            entry.pre_lease_had_click_through = (current_ex_style & both) == both;
            entry.added_layered_by_pass_through =
                !entry.pre_lease_had_click_through && (current_ex_style & layered_bit) == 0;
        }
        let ignore = entry.effective_click_through();
        let clear_layered = entry.should_clear_layered_on_restore();
        if entry.lease_count == 0 {
            entry.pre_lease_captured = false;
            entry.added_layered_by_pass_through = false;
            if !entry.managed_by_tauri {
                self.entries.remove(&hwnd);
            }
        }
        Some((ignore, clear_layered))
    }

    fn forget_if_idle(&mut self, hwnd: isize) {
        if self.entries.get(&hwnd).is_some_and(|e| e.lease_count == 0) {
            self.entries.remove(&hwnd);
        }
    }
}

static PASS_THROUGH_TRACKER: OnceLock<Mutex<PassThroughTracker>> = OnceLock::new();

fn pass_through_tracker() -> &'static Mutex<PassThroughTracker> {
    PASS_THROUGH_TRACKER.get_or_init(|| Mutex::new(PassThroughTracker::default()))
}

fn forget_overlay_if_idle(hwnd: isize) {
    let mut tracker = pass_through_tracker().lock().unwrap_or_else(|e| e.into_inner());
    tracker.forget_if_idle(hwnd);
}

fn compute_updated_ex_style(
    current: isize,
    ignore: bool,
    clear_layered: bool,
    transparent_bit: isize,
    layered_bit: isize,
) -> isize {
    if ignore {
        current | transparent_bit | layered_bit
    } else if clear_layered {
        current & !(transparent_bit | layered_bit)
    } else {
        current & !transparent_bit
    }
}

/// Apply the latest effective click-through state for `hwnd`.
/// MUST be invoked only on `hwnd`'s owning UI thread (never holds any mutex across
/// `SetWindowLongPtrW`).
pub fn sync_overlay_click_through_on_owner_thread(hwnd_raw: isize) {
    if hwnd_raw == 0 {
        return;
    }
    use windows::Win32::UI::WindowsAndMessaging::{
        GWL_EXSTYLE, GetWindowLongPtrW, IsWindow, SetWindowLongPtrW, WS_EX_LAYERED, WS_EX_TRANSPARENT,
    };
    let hwnd = HWND(hwnd_raw as *mut _);
    // SAFETY: read-only window validity & style query on the HWND's owning thread.
    let current = unsafe {
        if !IsWindow(Some(hwnd)).as_bool() {
            return;
        }
        GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
    };
    let transparent_bit = WS_EX_TRANSPARENT.0 as isize;
    let layered_bit = WS_EX_LAYERED.0 as isize;
    let plan = {
        let mut tracker = pass_through_tracker().lock().unwrap_or_else(|e| e.into_inner());
        tracker.style_plan(hwnd_raw, current, transparent_bit, layered_bit)
    };
    let Some((ignore, clear_layered)) = plan else {
        return;
    };
    let updated = compute_updated_ex_style(current, ignore, clear_layered, transparent_bit, layered_bit);
    if updated != current {
        // SAFETY: toggling only WS_EX_TRANSPARENT / WS_EX_LAYERED on our own overlay HWND
        // on its owning UI thread with zero locks held.
        unsafe {
            SetWindowLongPtrW(hwnd, GWL_EXSTYLE, updated);
        }
    }
}

/// Called by the Tauri shell (`island.rs`, `answer.rs`, `main.rs`) on the UI thread to
/// update an overlay window's desired click-through state without ever racing or
/// overriding an active `OwnOverlayPassThroughGuard` lease.
pub fn set_overlay_desired_click_through(hwnd_raw: isize, ignore: bool) {
    if hwnd_raw == 0 {
        return;
    }
    {
        let mut tracker = pass_through_tracker().lock().unwrap_or_else(|e| e.into_inner());
        tracker.set_desired_click_through(hwnd_raw, ignore);
    }
    dispatch_sync_async(&[hwnd_raw]);
}

fn rect_contains_point(rect: RECT, pt: POINT) -> bool {
    rect.right > rect.left
        && rect.bottom > rect.top
        && pt.x >= rect.left
        && pt.x < rect.right
        && pt.y >= rect.top
        && pt.y < rect.bottom
}

/// Exact Liang-Barsky test for whether closed segment `a -> b` intersects `rect`
/// (1:1 with macOS `OwnWindows.segmentIntersectsRect`).
pub(crate) fn segment_intersects_rect(a: POINT, b: POINT, rect: RECT) -> bool {
    if rect.right <= rect.left || rect.bottom <= rect.top {
        return false;
    }
    if rect_contains_point(rect, a) || rect_contains_point(rect, b) {
        return true;
    }
    let dx = (b.x - a.x) as f64;
    let dy = (b.y - a.y) as f64;
    let mut t0 = 0.0_f64;
    let mut t1 = 1.0_f64;
    let edges = [
        (-dx, (a.x - rect.left) as f64),
        (dx, (rect.right - 1 - a.x) as f64),
        (-dy, (a.y - rect.top) as f64),
        (dy, (rect.bottom - 1 - a.y) as f64),
    ];
    for (p, q) in edges {
        if p == 0.0 {
            if q < 0.0 {
                return false;
            }
        } else {
            let r = q / p;
            if p < 0.0 {
                if r > t1 {
                    return false;
                }
                if r > t0 {
                    t0 = r;
                }
            } else {
                if r < t0 {
                    return false;
                }
                if r < t1 {
                    t1 = r;
                }
            }
        }
    }
    t0 <= t1
}

fn rect_intersects_pointer_geometry(rect: RECT, points: &[POINT], segments: &[(POINT, POINT)]) -> bool {
    points.iter().any(|&p| rect_contains_point(rect, p))
        || segments.iter().any(|&(a, b)| segment_intersects_rect(a, b, rect))
}

fn overlay_hit_is_blocking(
    is_island: bool,
    island_dragging: bool,
    owned_by_current_thread: bool,
    has_dispatcher: bool,
) -> bool {
    (is_island && island_dragging) || (!owned_by_current_thread && !has_dispatcher)
}

fn has_overlay_style_dispatcher() -> bool {
    overlay_style_dispatcher()
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .is_some()
}

pub(crate) fn is_pass_through_overlay_hwnd(hwnd: isize) -> bool {
    if hwnd == 0 {
        return false;
    }
    hwnd == ISLAND_HWND.load(Ordering::Acquire)
        || hwnd == CONFIRM_HWND.load(Ordering::Acquire)
        || hwnd == ANSWER_HWND.load(Ordering::Acquire)
        || PINNED_HWNDS.iter().any(|s| s.load(Ordering::Acquire) == hwnd)
}

/// True when `points`/`segments` intersect a registered floating overlay that
/// cannot be made click-through right now (actively user-dragged Island, or a
/// cross-thread overlay with no registered UI-thread style dispatcher).
pub(crate) fn hits_blocking_own_overlay(points: &[POINT], segments: &[(POINT, POINT)]) -> bool {
    if points.is_empty() && segments.is_empty() {
        return false;
    }
    use windows::Win32::UI::WindowsAndMessaging::{GetWindowRect, IsWindow, IsWindowVisible};
    let island = ISLAND_HWND.load(Ordering::Acquire);
    let dragging = ISLAND_DRAGGING.load(Ordering::Acquire);
    let has_dispatcher = has_overlay_style_dispatcher();
    for raw in own_floating_hwnds() {
        let hwnd = HWND(raw as *mut _);
        let mut rect = RECT::default();
        // SAFETY: read-only window state/geometry query on our own overlay HWND.
        let visible = unsafe {
            IsWindow(Some(hwnd)).as_bool() && IsWindowVisible(hwnd).as_bool() && GetWindowRect(hwnd, &mut rect).is_ok()
        };
        if !visible || !rect_intersects_pointer_geometry(rect, points, segments) {
            continue;
        }
        if overlay_hit_is_blocking(
            raw == island,
            dragging,
            hwnd_owned_by_current_thread(raw),
            has_dispatcher,
        ) {
            return true;
        }
    }
    false
}

fn own_floating_hwnds() -> Vec<isize> {
    let mut out = Vec::with_capacity(11);
    for raw in [
        ISLAND_HWND.load(Ordering::Acquire),
        CONFIRM_HWND.load(Ordering::Acquire),
        ANSWER_HWND.load(Ordering::Acquire),
    ] {
        if raw != 0 && !out.contains(&raw) {
            out.push(raw);
        }
    }
    for slot in &PINNED_HWNDS {
        let raw = slot.load(Ordering::Acquire);
        if raw != 0 && !out.contains(&raw) {
            out.push(raw);
        }
    }
    out
}

fn hwnd_owned_by_current_thread(hwnd_raw: isize) -> bool {
    let hwnd = HWND(hwnd_raw as *mut _);
    // SAFETY: read-only thread ID queries on a window handle.
    let owner_tid = unsafe { GetWindowThreadProcessId(hwnd, None) };
    let current_tid = unsafe { GetCurrentThreadId() };
    owner_tid != 0 && owner_tid == current_tid
}

fn dispatch_sync_and_wait(hwnds: &[isize], timeout_ms: u64) -> Result<(), &'static str> {
    let dispatcher = overlay_style_dispatcher()
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .clone();
    dispatch_sync_and_wait_with(hwnds, timeout_ms, dispatcher)
}

fn dispatch_sync_and_wait_with(
    hwnds: &[isize],
    timeout_ms: u64,
    dispatcher: Option<OverlayStyleDispatcher>,
) -> Result<(), &'static str> {
    let mut remote = Vec::new();
    for &raw in hwnds {
        if hwnd_owned_by_current_thread(raw) {
            sync_overlay_click_through_on_owner_thread(raw);
        } else {
            remote.push(raw);
        }
    }
    if remote.is_empty() {
        return Ok(());
    }
    let Some(dispatch) = dispatcher else {
        // Fail closed rather than issuing a blocking cross-thread SetWindowLongPtrW.
        return Err(freefall_client_core::backend::OFF_TARGET_OWN_FLOATING_WINDOW);
    };
    let done = Arc::new((Mutex::new(false), Condvar::new()));
    let done_clone = Arc::clone(&done);
    let notify: Arc<dyn Fn() + Send + Sync> = Arc::new(move || {
        let (lock, cv) = &*done_clone;
        let mut finished = lock.lock().unwrap_or_else(|e| e.into_inner());
        *finished = true;
        cv.notify_all();
    });
    dispatch(remote, Some(notify));
    let deadline = Instant::now() + Duration::from_millis(timeout_ms);
    let (lock, cv) = &*done;
    let mut finished = lock.lock().unwrap_or_else(|e| e.into_inner());
    while !*finished {
        if super::interrupt::token_stopped() {
            return Err("stale_context");
        }
        let now = Instant::now();
        if now >= deadline {
            return Err(freefall_client_core::backend::OFF_TARGET_OWN_FLOATING_WINDOW);
        }
        let slice = (deadline - now).min(Duration::from_millis(4));
        let (guard, _) = cv.wait_timeout(finished, slice).unwrap_or_else(|e| e.into_inner());
        finished = guard;
    }
    Ok(())
}

fn dispatch_sync_async(hwnds: &[isize]) {
    let mut remote = Vec::new();
    for &raw in hwnds {
        if hwnd_owned_by_current_thread(raw) {
            sync_overlay_click_through_on_owner_thread(raw);
        } else {
            remote.push(raw);
        }
    }
    if remote.is_empty() {
        return;
    }
    let dispatcher = overlay_style_dispatcher()
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .clone();
    if let Some(dispatch) = dispatcher {
        dispatch(remote, None);
    }
}

/// Temporarily applies `WS_EX_TRANSPARENT | WS_EX_LAYERED` to StarDive's own
/// floating overlay windows (`island`, `answer`, `confirm`, `pinned`) that
/// intersect a Drive pointer command or UIA probe, marshaled exclusively onto the
/// owning UI thread so `SetWindowLongPtrW` never deadlocks or races with the shell
/// (1:1 with macOS `OwnWindows.PassThroughLease`).
pub(crate) struct OwnOverlayPassThroughGuard {
    hwnds: Vec<isize>,
    settle_ms: u64,
    events_posted: bool,
}

impl OwnOverlayPassThroughGuard {
    pub(crate) fn acquire_for_points(
        points: &[POINT],
        segments: &[(POINT, POINT)],
        settle_ms: u64,
    ) -> Result<Self, &'static str> {
        Self::acquire_for_points_with_timeout(points, segments, settle_ms, 120)
    }

    pub(crate) fn acquire_for_points_with_timeout(
        points: &[POINT],
        segments: &[(POINT, POINT)],
        settle_ms: u64,
        wait_timeout_ms: u64,
    ) -> Result<Self, &'static str> {
        if points.is_empty() && segments.is_empty() {
            return Ok(Self {
                hwnds: Vec::new(),
                settle_ms,
                events_posted: false,
            });
        }
        use windows::Win32::UI::WindowsAndMessaging::{GetWindowRect, IsWindow, IsWindowVisible};
        let island = ISLAND_HWND.load(Ordering::Acquire);
        let dragging = ISLAND_DRAGGING.load(Ordering::Acquire);
        let mut matched = Vec::new();
        for raw in own_floating_hwnds() {
            let hwnd = HWND(raw as *mut _);
            let mut rect = RECT::default();
            // SAFETY: read-only window state/geometry query on our own overlay HWND.
            let visible = unsafe {
                IsWindow(Some(hwnd)).as_bool()
                    && IsWindowVisible(hwnd).as_bool()
                    && GetWindowRect(hwnd, &mut rect).is_ok()
            };
            if !visible {
                continue;
            }
            if rect_intersects_pointer_geometry(rect, points, segments) {
                if raw == island && dragging {
                    return Err(freefall_client_core::backend::OFF_TARGET_OWN_FLOATING_WINDOW);
                }
                matched.push(raw);
            }
        }
        Self::engage(matched, settle_ms, wait_timeout_ms)
    }

    fn engage(matched: Vec<isize>, settle_ms: u64, wait_timeout_ms: u64) -> Result<Self, &'static str> {
        if matched.is_empty() {
            return Ok(Self {
                hwnds: Vec::new(),
                settle_ms,
                events_posted: false,
            });
        }
        {
            let mut tracker = pass_through_tracker().lock().unwrap_or_else(|e| e.into_inner());
            AGENT_PASS_THROUGH_DEPTH.fetch_add(1, Ordering::AcqRel);
            for &raw in &matched {
                tracker.acquire_lease(raw);
            }
        }
        if let Err(err) = dispatch_sync_and_wait(&matched, wait_timeout_ms) {
            {
                let mut tracker = pass_through_tracker().lock().unwrap_or_else(|e| e.into_inner());
                for &raw in &matched {
                    tracker.release_lease(raw);
                }
                AGENT_PASS_THROUGH_DEPTH.fetch_sub(1, Ordering::AcqRel);
            }
            dispatch_sync_async(&matched);
            return Err(err);
        }
        Ok(Self {
            hwnds: matched,
            settle_ms,
            events_posted: false,
        })
    }

    pub(crate) fn mark_posted(&mut self) {
        self.events_posted = true;
    }
}

impl Drop for OwnOverlayPassThroughGuard {
    fn drop(&mut self) {
        if self.hwnds.is_empty() {
            return;
        }
        if self.events_posted && self.settle_ms > 0 {
            std::thread::sleep(Duration::from_millis(self.settle_ms));
        }
        {
            let mut tracker = pass_through_tracker().lock().unwrap_or_else(|e| e.into_inner());
            for &raw in &self.hwnds {
                tracker.release_lease(raw);
            }
            AGENT_PASS_THROUGH_DEPTH.fetch_sub(1, Ordering::AcqRel);
        }
        dispatch_sync_async(&self.hwnds);
    }
}

fn is_own_overlay_point(pt: windows::Win32::Foundation::POINT) -> bool {
    let island = ISLAND_HWND.load(Ordering::Acquire);
    let confirm = CONFIRM_HWND.load(Ordering::Acquire);
    let answer = ANSWER_HWND.load(Ordering::Acquire);
    let any_pinned = PINNED_HWNDS.iter().any(|s| s.load(Ordering::Acquire) != 0);
    if island == 0 && confirm == 0 && answer == 0 && !any_pinned {
        return false;
    }
    use windows::Win32::UI::WindowsAndMessaging::{GA_ROOT, GetAncestor, WindowFromPoint};
    // SAFETY: read-only Win32 hit-test on the cursor coordinate from MSLLHOOKSTRUCT.
    let root = unsafe { GetAncestor(WindowFromPoint(pt), GA_ROOT) }.0 as isize;
    is_pass_through_overlay_hwnd(root)
}

fn should_exempt_own_mouse_event(msg: u32, extra_info: usize, island_dragging: bool, over_own_overlay: bool) -> bool {
    let is_own_ui_msg = matches!(
        msg,
        hooks::WM_MOUSEMOVE
            | hooks::WM_LBUTTONDOWN
            | hooks::WM_LBUTTONUP
            | hooks::WM_RBUTTONDOWN
            | hooks::WM_RBUTTONUP
            | hooks::WM_MOUSEWHEEL
            | hooks::WM_MOUSEHWHEEL
    );
    is_own_ui_msg && extra_info != crate::keys::EXTRA_INFO && (island_dragging || over_own_overlay)
}

unsafe extern "system" fn mouse(code: i32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    if code == HC_ACTION as i32 {
        // SAFETY: for HC_ACTION, lparam points to an MSLLHOOKSTRUCT.
        let m = unsafe { &*(lparam.0 as *const MSLLHOOKSTRUCT) };
        let msg = wparam.0 as u32;
        let dragging = ISLAND_DRAGGING.load(Ordering::Acquire);
        if should_exempt_own_mouse_event(msg, m.dwExtraInfo, dragging, false)
            || (!dragging && should_exempt_own_mouse_event(msg, m.dwExtraInfo, false, is_own_overlay_point(m.pt)))
        {
            return unsafe { CallNextHookEx(None, code, wparam, lparam) };
        }
        let mut event = hooks::mouse(msg, m.dwExtraInfo, now());
        if msg == hooks::WM_MOUSEMOVE
            && let Some(e) = &mut event
        {
            e.kind = freefall_client_core::safety::UserEventKind::PointerMove { x: m.pt.x, y: m.pt.y };
            if m.dwExtraInfo != crate::keys::EXTRA_INFO {
                USER_MOTION.fetch_add(1, Ordering::SeqCst);
            }
        }
        forward(event);
    }
    // SAFETY: as above.
    unsafe { CallNextHookEx(None, code, wparam, lparam) }
}

pub struct Monitor {
    rx: Receiver<UserEvent>,
    thread: u32,
    worker: Option<std::thread::JoinHandle<()>>,
    guard: Arc<DesktopGuard>,
    reported: std::cell::Cell<bool>,
}

impl Monitor {
    /// Install both hooks. One monitor per process.
    pub fn start() -> Result<Monitor, String> {
        Self::start_inner(false, None, None)
    }

    pub fn start_for_run(background: bool, emergency: impl Fn() + Send + Sync + 'static) -> Result<Monitor, String> {
        Self::start_inner(background, Some(Arc::new(emergency)), None)
    }

    /// Give the cancellation notifier this run's guard before the worker can report a stop.
    pub fn start_for_run_with_guard(
        background: bool,
        report: &OnceLock<Arc<DesktopGuard>>,
        emergency: impl Fn() + Send + Sync + 'static,
    ) -> Result<Monitor, String> {
        Self::start_inner(background, Some(Arc::new(emergency)), Some(report))
    }

    fn prepare_guard(
        emergency: Option<Arc<dyn Fn() + Send + Sync>>,
        report: Option<&OnceLock<Arc<DesktopGuard>>>,
    ) -> Result<Arc<DesktopGuard>, String> {
        let mut guard = DesktopGuard::new();
        guard.emergency = emergency;
        let guard = Arc::new(guard);
        if let Some(report) = report {
            report.set(guard.clone()).map_err(|_| Reason::Monitor.message())?;
        }
        Ok(guard)
    }

    fn start_inner(
        background: bool,
        emergency: Option<Arc<dyn Fn() + Send + Sync>>,
        report: Option<&OnceLock<Arc<DesktopGuard>>>,
    ) -> Result<Monitor, String> {
        let (tx, rx) = channel();
        let mut current = CURRENT.lock().map_err(|_| Reason::Monitor.message())?;
        if current.is_some() {
            return Err(Reason::Monitor.message().into());
        }
        let guard = Self::prepare_guard(emergency.clone(), report)?;
        let worker = guard.clone();
        now();
        let (ready_tx, ready_rx) = channel::<Result<u32, String>>();
        let handle = std::thread::Builder::new()
            .name("freefall-input-monitor".into())
            .spawn(move || {
                use windows::Win32::UI::WindowsAndMessaging::{KillTimer, SetTimer, WM_TIMER};
                SINK.replace(Some(HookSink {
                    tx,
                    background,
                    emergency,
                    kill: freefall_client_core::safety::KillSwitch::new(),
                }));
                // SAFETY: hooks are installed and removed on this thread, which
                // runs the message loop they need.
                unsafe {
                    let module = GetModuleHandleW(None).ok().map(|m| HINSTANCE(m.0));
                    let kb = SetWindowsHookExW(WH_KEYBOARD_LL, Some(keyboard), module, 0);
                    let ms = SetWindowsHookExW(WH_MOUSE_LL, Some(mouse), module, 0);
                    let (kb, ms) = match (kb, ms) {
                        (Ok(kb), Ok(ms)) => (kb, ms),
                        (kb, ms) => {
                            if let Ok(h) = kb {
                                let _ = UnhookWindowsHookEx(h);
                            }
                            if let Ok(h) = ms {
                                let _ = UnhookWindowsHookEx(h);
                            }
                            let _ = ready_tx.send(Err("monitor: cannot install the low-level hooks".into()));
                            return;
                        }
                    };
                    DESKTOP.with(|slot| {
                        let _ = slot.set(worker.clone());
                    });
                    let switches = SetWinEventHook(
                        EVENT_SYSTEM_DESKTOPSWITCH,
                        EVENT_SYSTEM_DESKTOPSWITCH,
                        None,
                        Some(switched),
                        0,
                        0,
                        WINEVENT_OUTOFCONTEXT,
                    );
                    // Force creation of the message queue before publishing the thread ID.
                    let timer = SetTimer(None, 0, desktop_guard::TICK_MS, None);
                    if switches.is_invalid() || timer == 0 || ready_tx.send(Ok(GetCurrentThreadId())).is_err() {
                        if !switches.is_invalid() {
                            let _ = UnhookWinEvent(switches);
                        }
                        let _ = UnhookWindowsHookEx(kb);
                        let _ = UnhookWindowsHookEx(ms);
                        return;
                    }
                    let mut msg = MSG::default();
                    loop {
                        match hooks::pumped(GetMessageW(&mut msg, None, 0, 0).0) {
                            Pumped::Message if msg.message == WM_TIMER && msg.wParam.0 == timer => {
                                worker.tick();
                                if worker.finished() {
                                    break;
                                }
                            }
                            Pumped::Message => {
                                let _ = TranslateMessage(&msg);
                                DispatchMessageW(&msg);
                            }
                            Pumped::Quit | Pumped::Failed => break,
                        }
                    }
                    worker.lost();
                    let _ = UnhookWinEvent(switches);
                    let _ = KillTimer(None, timer);
                    let _ = UnhookWindowsHookEx(kb);
                    let _ = UnhookWindowsHookEx(ms);
                }
            })
            .map_err(|e| format!("monitor: {e}"))?;
        let thread = ready_rx
            .recv_timeout(Duration::from_secs(5))
            .map_err(|_| "monitor: hook thread did not start")??;
        *current = Some(guard.clone());
        Ok(Monitor {
            rx,
            thread,
            worker: Some(handle),
            guard,
            reported: Default::default(),
        })
    }

    pub fn guard(&self) -> Arc<DesktopGuard> {
        self.guard.clone()
    }

    /// Everything the user did since the last call. If the hook thread died,
    /// Esc twice can no longer be seen: report it as pressed (fail-safe).
    pub fn drain(&self) -> Vec<UserEvent> {
        self.drain_with_status().0
    }

    pub fn drain_with_status(&self) -> (Vec<UserEvent>, bool) {
        let mut events = Vec::new();
        loop {
            match self.rx.try_recv() {
                Ok(event) => events.push(event),
                Err(std::sync::mpsc::TryRecvError::Empty) => break,
                Err(std::sync::mpsc::TryRecvError::Disconnected) => {
                    self.guard.lost();
                    break;
                }
            }
        }
        let lost = self.guard.session_ok().is_err();
        if lost && !self.reported.replace(true) {
            events.extend(hooks::hooks_lost(now()));
        }
        (events, lost)
    }
}

impl Drop for Monitor {
    fn drop(&mut self) {
        set_confirm_window(0);
        let Some(worker) = self.worker.take() else {
            return;
        };
        detach_final_gate();
        self.guard.retire();
        // Finish retiring the old hooks before the next session can install
        // its final gate. The timer also exits on the latched stop.
        // SAFETY: only our worker's message queue receives WM_QUIT.
        if worker.is_finished() || unsafe { PostThreadMessageW(self.thread, WM_QUIT, WPARAM(0), LPARAM(0)) }.is_ok() {
            let _ = worker.join();
        }
        if let Ok(mut current) = CURRENT.lock()
            && current.as_ref().is_some_and(|g| Arc::ptr_eq(g, &self.guard))
        {
            *current = None;
        }
    }
}

#[cfg(test)]
mod channel_tests {
    use super::*;

    #[test]
    fn first_stop_can_report_its_reason_before_start_returns() {
        let report = Arc::new(OnceLock::<Arc<DesktopGuard>>::new());
        let observer = Arc::downgrade(&report);
        let (tx, rx) = channel();
        let guard = Monitor::prepare_guard(
            Some(Arc::new(move || {
                let report = observer.upgrade().unwrap();
                tx.send(report.get().and_then(|guard| guard.reason())).unwrap();
            })),
            Some(&report),
        )
        .unwrap();
        guard.lost();
        assert_eq!(rx.try_recv(), Ok(Some(Reason::Monitor)));
    }

    #[test]
    fn a_filled_report_slot_cannot_describe_a_new_run() {
        let report = OnceLock::new();
        let first = Monitor::prepare_guard(None, Some(&report)).unwrap();
        let next = Monitor::prepare_guard(None, Some(&report));
        assert_eq!(next.err().as_deref(), Some(Reason::Monitor.message()));
        assert!(Arc::ptr_eq(report.get().unwrap(), &first));
    }

    #[test]
    fn restriction_ends_both_modes_including_late_commands_and_frames() {
        use freefall_client_core::{
            Client, ClientConfig,
            backend::Input,
            fakes, owner,
            plan::PlannedEvent,
            privacy::TargetBinding,
            protocol::Mode,
            transport::{Incoming, Transport, mem_pair},
        };
        use serde_json::json;

        struct BgInput(Box<dyn Input>);
        impl Input for BgInput {
            fn screen_background(&self) -> bool {
                true
            }
            fn name(&self) -> &'static str {
                self.0.name()
            }
            fn post(
                &mut self,
                events: &[PlannedEvent],
                mode: Mode,
                target: Option<TargetBinding>,
            ) -> Result<&'static str, String> {
                self.0.post(events, mode, target)
            }
            fn held(&self) -> Vec<String> {
                self.0.held()
            }
            fn release_all(&mut self) -> Result<Vec<String>, String> {
                self.0.release_all()
            }
            fn let_go(&mut self) -> Result<Vec<String>, String> {
                self.0.let_go()
            }
        }

        for mode in [Mode::Drive, Mode::Background] {
            for reason in [Reason::Desktop, Reason::Elevated, Reason::Unknown, Reason::Monitor] {
                let (_tx, rx) = channel();
                let guard = Arc::new(DesktopGuard::simulated());
                let monitor = Monitor {
                    rx,
                    thread: 0,
                    worker: None,
                    guard: guard.clone(),
                    reported: Default::default(),
                };
                let (client_end, mut peer) = mem_pair();
                let (mut backends, h) = fakes::backends();
                let mut cfg = ClientConfig::new("guard-test/0.1");
                cfg.mode = mode;
                let token = (mode == Mode::Background).then(|| "guard-owner-token".to_string());
                if mode == Mode::Background {
                    backends.input = Box::new(BgInput(backends.input));
                    cfg.owner_token = token.clone();
                }
                let mut client = Client::new(cfg, client_end, backends);
                client.set_user_monitor(Box::new(move || monitor.drain()));
                let timeout = Duration::from_secs(1);
                let peer_handle = std::thread::spawn(move || {
                    let msg = loop {
                        match peer.recv(timeout).unwrap() {
                            Some(Incoming::Text(t)) => break serde_json::from_str::<serde_json::Value>(&t).unwrap(),
                            Some(Incoming::Binary(_)) => continue,
                            Some(Incoming::Closed) | None => panic!("expected session.create"),
                        }
                    };
                    let mut created = json!({"session":"s_1","brain":"freefall/0.2"});
                    if let (Some(tok), Some(nonce)) = (token.as_deref(), msg["data"]["owner_nonce"].as_str()) {
                        created["owner_proof"] = json!(owner::proof(tok, owner::Role::Brain, nonce));
                    }
                    peer.send_text(
                        json!({"type":"session.created","id":"evt_b","session":"s_1","ts":1.0,"data":created})
                            .to_string(),
                    )
                    .unwrap();
                    peer
                });
                client.start(timeout).unwrap();
                let mut peer = peer_handle.join().unwrap();
                let mut say = |kind: &str, data: serde_json::Value| {
                    peer.send_text(json!({"type":kind,"id":"evt_b","session":"s_1","ts":1.0,"data":data}).to_string())
                        .unwrap()
                };
                assert!(client.capture_once().unwrap());
                let command = |id: &str| json!({"cmds":[{"cmd_id":id,"line": if mode == Mode::Background {"click 10 10"} else {"hold control"},"frame_seq":1,"mode":mode.as_str()}]});
                say("computer.commands", command("normal"));
                client.pump(timeout).unwrap();
                assert!(!h.posted.borrow().is_empty());
                guard.stop(reason);
                client.poll_user().unwrap();
                assert!(client.stopped());
                assert!(h.held.borrow().is_empty());
                let posted = h.posted.borrow().len();
                for id in ["restricted", "recovered"] {
                    say("computer.commands", command(id));
                    client.pump(timeout).unwrap();
                    assert_eq!(h.posted.borrow().len(), posted);
                    assert!(h.acted.borrow().is_empty());
                    assert!(!client.capture_once().unwrap());
                    assert_eq!(*h.grabs.borrow(), 1);
                    guard.tick(); // ordinary desktop again
                }
                assert_eq!(guard.reason(), Some(reason));
            }
        }
    }

    #[test]
    #[ignore = "installs the normal hooks on an interactive Windows desktop"]
    fn native_monitor_exit_stops_and_only_a_new_monitor_recovers() {
        let (stop, stopped) = channel();
        let monitor = Monitor::start_for_run(true, move || stop.send(()).unwrap()).unwrap();
        let guard = monitor.guard();
        guard.check().unwrap();
        // SAFETY: quit only our own test worker. Never inject input.
        unsafe {
            PostThreadMessageW(monitor.thread, WM_QUIT, WPARAM(0), LPARAM(0)).unwrap();
        }
        let deadline = Instant::now() + Duration::from_secs(3);
        while guard.reason().is_none() && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(10));
        }
        assert_eq!(guard.reason(), Some(Reason::Monitor));
        stopped.recv_timeout(Duration::from_secs(2)).unwrap();
        assert!(monitor.drain_with_status().1);
        drop(monitor);
        let fresh = Monitor::start().unwrap();
        fresh.guard().check().unwrap();
        assert_eq!(guard.check(), Err(Reason::Monitor));
    }

    #[test]
    fn closed_hook_channel_cannot_pass_as_idle() {
        let (tx, rx) = channel();
        drop(tx);
        let monitor = Monitor {
            rx,
            thread: 0,
            worker: None,
            guard: Arc::new(DesktopGuard::new()),
            reported: Default::default(),
        };
        let (events, lost) = monitor.drain_with_status();
        assert!(lost, "a dead monitor was considered healthy");
        assert_eq!(events.len(), 2);
        assert_eq!(monitor.guard.reason(), Some(Reason::Monitor));
        assert!(monitor.drain().is_empty());
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Serializes unit tests that mutate the process-global `FINAL_GATE` hook slot.
    static FINAL_GATE_TEST_LOCK: Mutex<()> = Mutex::new(());

    struct DetachOnDrop;
    impl Drop for DetachOnDrop {
        fn drop(&mut self) {
            detach_final_gate();
        }
    }

    #[test]
    fn background_input_and_tagged_esc_do_not_stop_but_physical_double_escape_does() {
        let (tx, _rx) = channel();
        let token = freefall_client_core::final_gate::RunInterrupt::default();
        let run = token.clone();
        let mut sink = HookSink {
            tx,
            background: true,
            kill: KillSwitch::new(),
            emergency: Some(Arc::new(move || {
                run.stop();
            })),
        };
        sink.forward(hooks::mouse(hooks::WM_LBUTTONDOWN, 0, 0.1).unwrap());
        for (vk, tag, t) in [(65, 0, 0.2), (27, crate::keys::EXTRA_INFO, 0.3), (27, 0, 0.4)] {
            sink.forward(hooks::keyboard(hooks::WM_KEYDOWN, vk, tag, t).unwrap());
            assert!(!token.stopped());
        }
        sink.forward(hooks::keyboard(hooks::WM_KEYDOWN, 27, 0, 0.8).unwrap());
        assert!(token.stopped());
    }

    #[test]
    fn forward_records_timestamp_only_when_busy_in_drive_or_double_esc_and_never_advances_epoch_floor() {
        let _lock = FINAL_GATE_TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        let _detach = DetachOnDrop;
        let key_down = UserEvent {
            kind: UserEventKind::KeyDown { escape: false },
            tag: 0,
            t: 1.0,
        };
        let esc = |t| UserEvent {
            kind: UserEventKind::KeyDown { escape: true },
            tag: 0,
            t,
        };
        let started = Instant::now() - Duration::from_millis(50);

        // Drive mode while IDLE (`agent_busy == false`): user pressing Enter to submit
        // a prompt or scrolling during model inference must NOT poison `last_interrupt_ts`.
        let (tx, _rx) = channel();
        let mut drive_sink = HookSink {
            tx,
            background: false,
            kill: KillSwitch::new(),
            emergency: None,
        };
        let drive_gate = Arc::new(FinalReviewGate::new());
        attach_final_gate(Arc::clone(&drive_gate), started, true);
        drive_sink.forward(key_down);
        drive_sink.forward(UserEvent {
            kind: UserEventKind::Scroll,
            tag: 0,
            t: 1.1,
        });
        drive_sink.forward(esc(2.0)); // single Esc while idle is ignored
        assert_eq!(
            drive_gate.last_interrupt_ts(),
            0.0,
            "idle Drive input must not advance last_interrupt_ts"
        );
        assert_eq!(drive_gate.min_accepted_epoch(), 0);

        // Drive mode while BUSY (`agent_busy == true`): updates `last_interrupt_ts`
        // synchronously without advancing `min_accepted_epoch` (aligned with macOS).
        drive_gate.set_agent_busy(true);
        drive_sink.forward(key_down);
        detach_final_gate();

        let ts = drive_gate.last_interrupt_ts();
        assert!(ts > 0.0, "busy drive hook must record hardware interrupt timestamp");
        assert_eq!(
            drive_gate.min_accepted_epoch(),
            0,
            "raw hook input must never speculatively advance min_accepted_epoch"
        );
        // Pre-input frame is vetoed; fresh post-input frame at epoch 0 is allowed.
        assert_eq!(
            drive_gate
                .check_temporal_and_epoch(Some((ts - 0.01).max(0.0)), None, Some(0), false)
                .error_code(),
            Some("stale_context")
        );
        assert!(
            drive_gate
                .check_temporal_and_epoch(Some(ts + 0.05), None, Some(0), false)
                .is_allowed()
        );

        // Double-Esc kill-switch records `last_interrupt_ts` synchronously even when idle
        // in Background mode (`background = true`, `interrupts_on_input = false`).
        let (tx2, _rx2) = channel();
        let mut bg_sink = HookSink {
            tx: tx2,
            background: true,
            kill: KillSwitch::new(),
            emergency: None,
        };
        let bg_gate = Arc::new(FinalReviewGate::new());
        attach_final_gate(Arc::clone(&bg_gate), started, false);
        bg_sink.forward(key_down);
        assert_eq!(bg_gate.last_interrupt_ts(), 0.0);
        bg_sink.forward(esc(10.0));
        assert_eq!(bg_gate.last_interrupt_ts(), 0.0);
        bg_sink.forward(esc(10.3));
        detach_final_gate();

        assert!(
            bg_gate.last_interrupt_ts() > 0.0,
            "double-Esc must record interrupt timestamp even in Background/idle"
        );
        assert_eq!(bg_gate.min_accepted_epoch(), 0);
    }

    #[test]
    fn forward_arms_and_extends_physical_takeover_cooldown_in_drive_mode() {
        let _lock = FINAL_GATE_TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        let _detach = DetachOnDrop;
        let key_down = UserEvent {
            kind: UserEventKind::KeyDown { escape: false },
            tag: 0,
            t: 1.0,
        };
        let started = Instant::now() - Duration::from_millis(50);
        let (tx, _rx) = channel();
        let mut drive_sink = HookSink {
            tx,
            background: false,
            kill: KillSwitch::new(),
            emergency: None,
        };
        let gate = Arc::new(FinalReviewGate::with_takeover_cooldown(0.45));
        attach_final_gate(Arc::clone(&gate), started, true);

        // Idle physical input does not arm cooldown.
        drive_sink.forward(key_down);
        assert!(!gate.in_takeover_cooldown(started.elapsed().as_secs_f64()));

        // Busy Drive physical input arms cooldown.
        gate.set_agent_busy(true);
        drive_sink.forward(key_down);
        let first_ts = gate.last_interrupt_ts();
        assert!(gate.in_takeover_cooldown(first_ts + 0.10));

        // Even after busy drops back to false, further physical input within cooldown
        // extends the quiescent window (1:1 with macOS InputTap.onPhysicalActivity).
        gate.set_agent_busy(false);
        std::thread::sleep(Duration::from_millis(30));
        drive_sink.forward(key_down);
        let after_second = started.elapsed().as_secs_f64();
        detach_final_gate();

        assert!(gate.in_takeover_cooldown(first_ts + 0.45));
        assert!(!gate.in_takeover_cooldown(after_second + 0.46));
    }

    #[test]
    fn island_drag_exempts_mouse_events_even_outside_overlay_bounds() {
        struct ResetDragOnDrop;
        impl Drop for ResetDragOnDrop {
            fn drop(&mut self) {
                set_island_dragging(false);
            }
        }
        let _reset = ResetDragOnDrop;

        set_island_dragging(true);
        assert!(ISLAND_DRAGGING.load(Ordering::Acquire));
        assert!(should_exempt_own_mouse_event(hooks::WM_MOUSEMOVE, 0, true, false));
        assert!(should_exempt_own_mouse_event(hooks::WM_LBUTTONUP, 0, true, false));
        assert!(!should_exempt_own_mouse_event(
            hooks::WM_MOUSEMOVE,
            crate::keys::EXTRA_INFO,
            true,
            true
        ));

        set_island_dragging(false);
        assert!(!ISLAND_DRAGGING.load(Ordering::Acquire));
        assert!(!should_exempt_own_mouse_event(hooks::WM_MOUSEMOVE, 0, false, false));
        assert!(should_exempt_own_mouse_event(hooks::WM_MOUSEMOVE, 0, false, true));
    }

    #[test]
    fn segment_intersects_rect_catches_crossings_and_ignores_misses() {
        let rect = RECT {
            left: 400,
            top: 10,
            right: 800,
            bottom: 70,
        };
        assert!(segment_intersects_rect(
            POINT { x: 100, y: 40 },
            POINT { x: 1000, y: 40 },
            rect
        ));
        assert!(segment_intersects_rect(
            POINT { x: 350, y: 0 },
            POINT { x: 450, y: 80 },
            rect
        ));
        assert!(!segment_intersects_rect(
            POINT { x: 100, y: 120 },
            POINT { x: 1000, y: 120 },
            rect
        ));
        assert!(!segment_intersects_rect(
            POINT { x: 100, y: 0 },
            POINT { x: 350, y: 100 },
            rect
        ));
    }

    #[test]
    fn pass_through_tracker_coordinates_desired_state_nested_leases_and_layered_bit() {
        let transparent = 0x20_isize;
        let layered = 0x80000_isize;
        let mut tracker = PassThroughTracker::default();

        // Tauri-managed CornerAnswer: interactive (desired_click_through = false).
        assert_eq!(tracker.set_desired_click_through(100, false), (false, true));
        // Nested pass-through leases force effective click-through = true.
        tracker.acquire_lease(100);
        assert_eq!(tracker.style_plan(100, 0, transparent, layered), Some((true, true)));
        // UI attempting to mark answer interactive mid-lease stays click-through!
        assert_eq!(tracker.set_desired_click_through(100, false), (true, true));
        tracker.acquire_lease(100);
        tracker.release_lease(100);
        assert_eq!(
            tracker.style_plan(100, transparent | layered, transparent, layered),
            Some((true, true))
        );
        tracker.release_lease(100);
        assert_eq!(
            tracker.style_plan(100, transparent | layered, transparent, layered),
            Some((false, true))
        );

        // Card 1 replaced by unmeasured Card 2 (`desired_click_through = true`) while Card 1 lease active:
        // dropping Card 1 lease MUST keep Card 2 click-through until layout clears desired_click_through.
        tracker.acquire_lease(100);
        assert_eq!(tracker.set_desired_click_through(100, true), (true, true));
        tracker.release_lease(100);
        assert_eq!(
            tracker.style_plan(100, transparent | layered, transparent, layered),
            Some((true, true))
        );

        // Unmanaged window that already had WS_EX_LAYERED (without WS_EX_TRANSPARENT):
        // pass-through adds WS_EX_TRANSPARENT and MUST NOT strip pre-existing WS_EX_LAYERED on restore.
        tracker.acquire_lease(200);
        let (ignore, clear_layered) = tracker.style_plan(200, layered, transparent, layered).unwrap();
        assert!(ignore);
        assert!(!clear_layered);
        let during = compute_updated_ex_style(layered, ignore, clear_layered, transparent, layered);
        assert_eq!(during, layered | transparent);
        tracker.release_lease(200);
        let (ignore_after, clear_layered_after) = tracker.style_plan(200, during, transparent, layered).unwrap();
        assert!(!ignore_after);
        assert!(!clear_layered_after);
        let restored = compute_updated_ex_style(during, ignore_after, clear_layered_after, transparent, layered);
        assert_eq!(restored, layered);

        // Unmanaged window with WS_EX_TRANSPARENT alone (missing WS_EX_LAYERED) gets both bits added.
        tracker.acquire_lease(300);
        let (ignore3, clear_layered3) = tracker.style_plan(300, transparent, transparent, layered).unwrap();
        assert!(ignore3);
        assert!(clear_layered3);
        let during3 = compute_updated_ex_style(transparent, ignore3, clear_layered3, transparent, layered);
        assert_eq!(during3, transparent | layered);

        // Nested leases on an unmanaged WS_EX_LAYERED window (acquire -> sync -> acquire -> release -> sync -> release -> sync)
        // must NOT overwrite pre_lease_had_click_through or strip WS_EX_LAYERED.
        tracker.acquire_lease(400);
        let (ign, clr) = tracker.style_plan(400, layered, transparent, layered).unwrap();
        assert!(ign && !clr);
        let style = compute_updated_ex_style(layered, ign, clr, transparent, layered);
        assert_eq!(style, layered | transparent);
        tracker.acquire_lease(400);
        tracker.release_lease(400);
        let (ign_mid, clr_mid) = tracker.style_plan(400, style, transparent, layered).unwrap();
        assert!(ign_mid && !clr_mid);
        tracker.release_lease(400);
        let (ign_end, clr_end) = tracker.style_plan(400, style, transparent, layered).unwrap();
        assert!(!ign_end && !clr_end);
        assert_eq!(
            compute_updated_ex_style(style, ign_end, clr_end, transparent, layered),
            layered
        );
        assert!(!tracker.entries.contains_key(&400));

        // Two leases acquired before first sync on an unmanaged non-layered window
        // (acquire -> acquire -> sync -> release -> sync -> release -> sync) must restore to 0.
        tracker.acquire_lease(500);
        tracker.acquire_lease(500);
        let (ign5, clr5) = tracker.style_plan(500, 0, transparent, layered).unwrap();
        assert!(ign5 && clr5);
        let style5 = compute_updated_ex_style(0, ign5, clr5, transparent, layered);
        assert_eq!(style5, transparent | layered);
        tracker.release_lease(500);
        let (ign5_mid, clr5_mid) = tracker.style_plan(500, style5, transparent, layered).unwrap();
        assert!(ign5_mid && clr5_mid);
        tracker.release_lease(500);
        let (ign5_end, clr5_end) = tracker.style_plan(500, style5, transparent, layered).unwrap();
        assert!(!ign5_end && clr5_end);
        assert_eq!(
            compute_updated_ex_style(style5, ign5_end, clr5_end, transparent, layered),
            0
        );
        assert!(!tracker.entries.contains_key(&500));

        // Unmanaged window that was already click-through cleans up its entry on lease_count == 0.
        tracker.acquire_lease(600);
        let (ign6, clr6) = tracker
            .style_plan(600, transparent | layered, transparent, layered)
            .unwrap();
        assert!(ign6 && !clr6);
        tracker.release_lease(600);
        let (ign6_end, _) = tracker
            .style_plan(600, transparent | layered, transparent, layered)
            .unwrap();
        assert!(ign6_end);
        assert!(!tracker.entries.contains_key(&600));

        // Cancelled/timed-out lease before first UI-thread sync must be a clean no-op without stripping WS_EX_TRANSPARENT.
        tracker.acquire_lease(700);
        tracker.release_lease(700);
        assert_eq!(
            tracker.style_plan(700, transparent | layered, transparent, layered),
            None
        );
        assert!(!tracker.entries.contains_key(&700));
    }

    #[test]
    fn dispatch_sync_and_wait_without_dispatcher_returns_own_floating_window_sentinel() {
        // Synthetic non-local HWND triggers the remote dispatcher path; without a
        // registered UI-thread dispatcher, pass-through fails closed with the
        // structured own_floating_window sentinel (1:1 with macOS PassThroughLease.failed).
        assert_eq!(
            dispatch_sync_and_wait_with(&[0x1234], 10, None),
            Err(freefall_client_core::backend::OFF_TARGET_OWN_FLOATING_WINDOW)
        );
    }

    #[test]
    fn dispatch_sync_and_wait_timeout_returns_own_floating_window_sentinel() {
        let stalled_dispatcher: OverlayStyleDispatcher = Arc::new(|_hwnds, _notify| {
            // Intentionally never invokes `notify` to simulate a stalled UI thread.
        });
        assert_eq!(
            dispatch_sync_and_wait_with(&[0x1234], 8, Some(stalled_dispatcher)),
            Err(freefall_client_core::backend::OFF_TARGET_OWN_FLOATING_WINDOW)
        );
    }

    #[test]
    fn overlay_hit_is_blocking_allows_non_dragging_pass_through_and_blocks_drag_or_missing_dispatcher() {
        // Normal Tauri floating Island/Answer with dispatcher: NOT blocking (click-through stays intact).
        assert!(!overlay_hit_is_blocking(true, false, false, true));
        assert!(!overlay_hit_is_blocking(false, true, false, true));
        // Actively user-dragged Island: ALWAYS blocking even when dispatcher is present or on same thread.
        assert!(overlay_hit_is_blocking(true, true, false, true));
        assert!(overlay_hit_is_blocking(true, true, true, true));
        // Remote overlay with no UI-thread dispatcher: blocking so Gate 4 never false-triggers confirm modal.
        assert!(overlay_hit_is_blocking(true, false, false, false));
        assert!(overlay_hit_is_blocking(false, false, false, false));
        // Same-thread non-dragging overlay without dispatcher can sync inline.
        assert!(!overlay_hit_is_blocking(true, false, true, false));
    }

    #[test]
    fn is_pass_through_overlay_hwnd_tracks_registered_floating_surfaces() {
        struct RestoreOnDrop(isize, isize);
        impl Drop for RestoreOnDrop {
            fn drop(&mut self) {
                set_answer_window(self.0);
                remove_pinned_window(self.1);
            }
        }
        let prev_answer = ANSWER_HWND.load(Ordering::Acquire);
        let pinned_id = 0x55AA_isize;
        let _restore = RestoreOnDrop(prev_answer, pinned_id);

        assert!(!is_pass_through_overlay_hwnd(0));
        assert!(!is_pass_through_overlay_hwnd(0x4444));
        set_answer_window(0x4444);
        add_pinned_window(pinned_id);
        assert!(is_pass_through_overlay_hwnd(0x4444));
        assert!(is_pass_through_overlay_hwnd(pinned_id));
        assert!(!is_pass_through_overlay_hwnd(0x9999));
    }
}
