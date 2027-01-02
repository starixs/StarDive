//! The WebView paints the whole surface. Only switch mouse routing when the
//! pointer crosses the visible bar. No native window region clips the pixels.
//! The floating island stays non-activating unless the user opens text input.
use serde_json::Value;
use std::{
    sync::{
        Mutex, OnceLock,
        atomic::{AtomicBool, AtomicU32, Ordering},
    },
    thread::JoinHandle,
    time::Duration,
};
use tauri::{AppHandle, Emitter, Manager, State, WebviewWindow};
use windows::Win32::{
    Foundation::{HWND, LPARAM, LRESULT, POINT, RECT, WPARAM},
    Graphics::Gdi::{
        GetMonitorInfoW, HMONITOR, MONITOR_DEFAULTTONULL, MONITORINFO, MonitorFromPoint, MonitorFromWindow,
    },
    UI::{
        Shell::{DefSubclassProc, RemoveWindowSubclass, SetWindowSubclass},
        WindowsAndMessaging::{
            GA_ROOT, GW_CHILD, GW_HWNDNEXT, GWL_EXSTYLE, GWL_STYLE, GetAncestor, GetClientRect, GetCursorPos,
            GetForegroundWindow, GetShellWindow, GetTopWindow, GetWindow, GetWindowLongPtrW, GetWindowRect,
            GetWindowThreadProcessId, HWND_TOPMOST, IsIconic, IsWindow, IsWindowVisible, STYLESTRUCT, SW_HIDE, SW_SHOW,
            SW_SHOWNA, SW_SHOWNOACTIVATE, SWP_FRAMECHANGED, SWP_HIDEWINDOW, SWP_NOACTIVATE, SWP_NOMOVE, SWP_NOSIZE,
            SWP_NOZORDER, SWP_SHOWWINDOW, SetForegroundWindow, SetWindowLongPtrW, SetWindowPos, ShowWindow, WINDOWPOS,
            WM_NCDESTROY, WM_SHOWWINDOW, WM_STYLECHANGING, WM_WINDOWPOSCHANGING, WS_EX_LAYERED, WS_EX_NOACTIVATE,
            WS_EX_TOOLWINDOW, WS_EX_TRANSPARENT, WS_VISIBLE,
        },
    },
};

#[derive(Clone, Copy)]
struct Shape {
    bounds: [f64; 4],
    radius: f64,
}

impl Shape {
    fn contains(self, rect: RECT, point: POINT) -> bool {
        let w = f64::from(rect.right - rect.left);
        let h = f64::from(rect.bottom - rect.top);
        let [left, top, right, bottom] = self.bounds;
        let (l, t, r, b) = (left * w, top * h, right * w, bottom * h);
        let x = f64::from(point.x - rect.left) + 0.5;
        let y = f64::from(point.y - rect.top) + 0.5;
        if x < l || y < t || x >= r || y >= b {
            return false;
        }
        let radius = (self.radius * h).min((r - l) / 2.).min((b - t) / 2.);
        let dx = (radius - (x - l).min(r - x)).max(0.);
        let dy = (radius - (y - t).min(b - y)).max(0.);
        dx * dx + dy * dy <= radius * radius
    }
}

#[derive(Default)]
pub(crate) struct HitArea(Mutex<Option<(Shape, Option<Shape>)>>);

impl HitArea {
    // Only the visible pill can overlap a reply, not the transparent WebView margins.
    pub(crate) fn pill_rect(&self, frame: [i32; 4]) -> [i32; 4] {
        let Some((pill, _)) = self.0.lock().ok().and_then(|area| *area) else {
            return frame;
        };
        let [x, y, w, h] = frame;
        let [l, t, r, b] = pill.bounds;
        let px = |v: f64, base: i32| (v * f64::from(base)).round() as i32;
        [x + px(l, w), y + px(t, h), px(r - l, w), px(b - t, h)]
    }
}

#[derive(Default)]
pub(crate) struct FocusTracker(Mutex<Option<isize>>);

fn apply_no_activate_style(style: isize, no_activate: bool) -> isize {
    let bit = WS_EX_NOACTIVATE.0 as isize;
    if no_activate { style | bit } else { style & !bit }
}

fn should_remember_style(ex_style: isize) -> bool {
    let skip = (WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW).0 as isize;
    ex_style & skip == 0
}

/// Returns `Some(None)` for single-screen scope, or `None` when focus handback
/// should be skipped.
pub(crate) fn restore_target_pid(req: &Value) -> Option<Option<u32>> {
    match req["scope"].as_str()? {
        "screen" => Some(None),
        _ => None,
    }
}

fn window_pid(hwnd: HWND) -> u32 {
    let mut pid = 0u32;
    // SAFETY: read-only Win32 query on a window handle.
    unsafe {
        GetWindowThreadProcessId(hwnd, Some(&mut pid));
    }
    pid
}

fn is_valid_external_window(hwnd: HWND, required_pid: Option<u32>) -> bool {
    if hwnd.0.is_null() {
        return false;
    }
    // SAFETY: read-only Win32 window queries.
    unsafe {
        if !IsWindow(Some(hwnd)).as_bool()
            || !IsWindowVisible(hwnd).as_bool()
            || IsIconic(hwnd).as_bool()
            || GetAncestor(hwnd, GA_ROOT) != hwnd
        {
            return false;
        }
        let pid = window_pid(hwnd);
        if pid == 0 || pid == std::process::id() {
            return false;
        }
        if required_pid.is_some_and(|want| want != pid) {
            return false;
        }
        let ex_style = GetWindowLongPtrW(hwnd, GWL_EXSTYLE);
        if !should_remember_style(ex_style) {
            return false;
        }
        let mut rect = RECT::default();
        GetWindowRect(hwnd, &mut rect).is_ok() && rect.right > rect.left && rect.bottom > rect.top
    }
}

fn foreground_needs_handback(required_pid: Option<u32>) -> bool {
    // SAFETY: read-only foreground query.
    let front = unsafe { GetForegroundWindow() };
    if front.0.is_null() {
        return true;
    }
    // SAFETY: read-only root/visibility query.
    let root = unsafe { GetAncestor(front, GA_ROOT) };
    if root.0.is_null() || unsafe { !IsWindowVisible(front).as_bool() } {
        return true;
    }
    let pid = window_pid(root);
    if pid == 0 || pid == std::process::id() {
        return true;
    }
    required_pid.is_some_and(|want| want != pid)
}

fn find_fallback_external_window(required_pid: Option<u32>) -> Option<HWND> {
    // SAFETY: read-only Z-order traversal bounded to 256 top-level windows.
    unsafe {
        let mut cur = GetTopWindow(None).ok();
        for _ in 0..256 {
            let Some(h) = cur else { break };
            if h.0.is_null() {
                break;
            }
            if is_valid_external_window(h, required_pid) {
                return Some(h);
            }
            cur = GetWindow(h, GW_HWNDNEXT).ok();
        }
        if required_pid.is_none() {
            let shell = GetShellWindow();
            if !shell.0.is_null()
                && IsWindow(Some(shell)).as_bool()
                && IsWindowVisible(shell).as_bool()
                && window_pid(shell) != std::process::id()
            {
                return Some(shell);
            }
        }
    }
    None
}

impl FocusTracker {
    pub(crate) fn observe_foreground(&self) {
        // SAFETY: read-only foreground query.
        let front = unsafe { GetForegroundWindow() };
        if front.0.is_null() {
            return;
        }
        let root = unsafe { GetAncestor(front, GA_ROOT) };
        if is_valid_external_window(root, None)
            && let Ok(mut guard) = self.0.lock()
        {
            *guard = Some(root.0 as isize);
        }
    }

    pub(crate) fn restore_external_focus(&self, required_pid: Option<u32>) -> bool {
        if !foreground_needs_handback(required_pid) {
            return false;
        }
        let saved = self.0.lock().ok().and_then(|g| *g).map(|raw| HWND(raw as _));
        let candidate = saved
            .filter(|&h| is_valid_external_window(h, required_pid))
            .or_else(|| find_fallback_external_window(required_pid));
        let Some(target) = candidate else {
            return false;
        };
        // SAFETY: foreground handback to a verified visible external window.
        unsafe { SetForegroundWindow(target).as_bool() }
    }
}

pub(crate) fn set_no_activate(window: &WebviewWindow, no_activate: bool) {
    let Ok(raw) = window.hwnd() else { return };
    let hwnd = HWND(raw.0 as _);
    // SAFETY: updating our own window's WS_EX_NOACTIVATE style bit.
    unsafe {
        let current = GetWindowLongPtrW(hwnd, GWL_EXSTYLE);
        let updated = apply_no_activate_style(current, no_activate);
        if updated != current {
            SetWindowLongPtrW(hwnd, GWL_EXSTYLE, updated);
            let _ = SetWindowPos(
                hwnd,
                None,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
            );
        }
    }
}

fn apply_click_through_style(style: isize, ignore: bool) -> isize {
    let bits = (WS_EX_TRANSPARENT | WS_EX_LAYERED).0 as isize;
    if ignore { style | bits } else { style & !bits }
}

pub(crate) fn is_hwnd_visible(window: &WebviewWindow) -> bool {
    let Ok(raw) = window.hwnd() else { return false };
    // SAFETY: read-only Win32 visibility query on our own window handle.
    unsafe { IsWindowVisible(HWND(raw.0 as _)).as_bool() }
}

/// Toggle Win32 click-through (`WS_EX_TRANSPARENT | WS_EX_LAYERED`) directly on
/// `GWL_EXSTYLE` without going through `tao::Window::set_ignore_cursor_events`.
///
/// Why this is mandatory: `tao-0.38`'s `WindowFlags::apply_diff` calls
/// `ShowWindow(hwnd, SW_HIDE)` whenever `WindowFlags::VISIBLE` is `false` (which
/// is true for every window created with `visible: false` and shown via Win32
/// `SW_SHOWNOACTIVATE`), and overwrites `GWL_EXSTYLE` from `WindowFlags`. Direct
/// Win32 bit toggling preserves `WS_VISIBLE` and `WS_EX_NOACTIVATE` intact.
pub(crate) fn set_click_through(window: &WebviewWindow, ignore: bool) -> Result<(), String> {
    let raw = window.hwnd().map_err(|e| e.to_string())?;
    let hwnd = HWND(raw.0 as _);
    // SAFETY: toggles only WS_EX_TRANSPARENT | WS_EX_LAYERED on our own overlay HWND.
    unsafe {
        let current = GetWindowLongPtrW(hwnd, GWL_EXSTYLE);
        let updated = apply_click_through_style(current, ignore);
        if updated != current {
            SetWindowLongPtrW(hwnd, GWL_EXSTYLE, updated);
        }
    }
    Ok(())
}

fn sync_webview_bounds(window: &WebviewWindow, hwnd: HWND) {
    let mut cr = RECT::default();
    // SAFETY: read-only client-rect query on our own overlay HWND.
    if unsafe { GetClientRect(hwnd, &mut cr) }.is_err() {
        return;
    }
    let w = (cr.right - cr.left).max(1);
    let h = (cr.bottom - cr.top).max(1);
    // Resize wry's child container HWND(s) and WebView2 controller to match the
    // outer overlay client rect even when the window was resized while hidden or
    // shown without a size delta.
    unsafe {
        let mut child = GetWindow(hwnd, GW_CHILD).ok();
        let mut steps = 0usize;
        while let Some(ch) = child {
            if ch.0.is_null() || steps >= 32 {
                break;
            }
            let _ = SetWindowPos(ch, None, 0, 0, w, h, SWP_NOZORDER | SWP_NOACTIVATE);
            child = GetWindow(ch, GW_HWNDNEXT).ok();
            steps += 1;
        }
    }
    let _ = window.with_webview(move |wv| {
        // SAFETY: updates bounds on our own owned WebView2 controller.
        unsafe {
            let _ = wv.controller().SetBounds(RECT {
                left: 0,
                top: 0,
                right: w,
                bottom: h,
            });
        }
    });
}

/// Move an overlay window directly via Win32 `SetWindowPos` without going
/// through `tao::Window::set_outer_position`.
///
/// Why this is mandatory: `tao-0.38`'s `set_outer_position` and `set_inner_size`
/// enqueue an async `WindowState::set_window_flags(..., MAXIMIZED = false)` closure
/// whose `apply_diff()` unconditionally executes `ShowWindow(hwnd, SW_HIDE)` when
/// `WindowFlags::VISIBLE` is `false` — immediately hiding every `visible: false`
/// overlay window (`island`, `answer`, `pinned`) shown via `show_no_activate`.
pub(crate) fn set_pos_no_activate(window: &WebviewWindow, x: i32, y: i32) -> Result<(), String> {
    let raw = window.hwnd().map_err(|e| e.to_string())?;
    let hwnd = HWND(raw.0 as _);
    // SAFETY: moves our own overlay HWND without activating or invoking tao WindowFlags.
    unsafe {
        SetWindowPos(hwnd, None, x, y, 0, 0, SWP_NOZORDER | SWP_NOSIZE | SWP_NOACTIVATE).map_err(|e| e.to_string())
    }
}

/// Resize an overlay window directly via Win32 `SetWindowPos` and sync its
/// WebView2 controller bounds without invoking `tao::Window::set_inner_size`.
pub(crate) fn set_size_no_activate(window: &WebviewWindow, w: i32, h: i32) -> Result<(), String> {
    let raw = window.hwnd().map_err(|e| e.to_string())?;
    let hwnd = HWND(raw.0 as _);
    let (w, h) = (w.max(1), h.max(1));
    // SAFETY: resizes our own overlay HWND without activating or invoking tao WindowFlags.
    unsafe {
        SetWindowPos(hwnd, None, 0, 0, w, h, SWP_NOZORDER | SWP_NOMOVE | SWP_NOACTIVATE).map_err(|e| e.to_string())?;
    }
    sync_webview_bounds(window, hwnd);
    Ok(())
}

/// Atomically move and resize an overlay window directly via Win32 `SetWindowPos`
/// and sync its WebView2 controller bounds without invoking `tao` WindowFlags.
pub(crate) fn set_bounds_no_activate(window: &WebviewWindow, x: i32, y: i32, w: i32, h: i32) -> Result<(), String> {
    let raw = window.hwnd().map_err(|e| e.to_string())?;
    let hwnd = HWND(raw.0 as _);
    let (w, h) = (w.max(1), h.max(1));
    // SAFETY: moves and resizes our own overlay HWND without activating or invoking tao WindowFlags.
    unsafe {
        SetWindowPos(hwnd, None, x, y, w, h, SWP_NOZORDER | SWP_NOACTIVATE).map_err(|e| e.to_string())?;
    }
    sync_webview_bounds(window, hwnd);
    Ok(())
}

/// Wake wry's child container HWND(s) and WebView2's `ICoreWebView2Controller`
/// and synchronize bounds to the outer client rect. Windows created with
/// `visible: false` or previously hidden can otherwise render blank white when
/// revealed.
pub(crate) fn wake_webview(window: &WebviewWindow) {
    let Ok(raw) = window.hwnd() else { return };
    let hwnd = HWND(raw.0 as _);
    unsafe {
        let mut child = GetWindow(hwnd, GW_CHILD).ok();
        let mut steps = 0usize;
        while let Some(ch) = child {
            if ch.0.is_null() || steps >= 32 {
                break;
            }
            let _ = ShowWindow(ch, SW_SHOWNA);
            let _ = SetWindowPos(
                ch,
                None,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_SHOWWINDOW,
            );
            child = GetWindow(ch, GW_HWNDNEXT).ok();
            steps += 1;
        }
    }
    sync_webview_bounds(window, hwnd);
    let _ = window.with_webview(|wv| {
        // SAFETY: ensures visibility on our own owned WebView2 controller.
        unsafe {
            let _ = wv.controller().SetIsVisible(true);
        }
    });
}

static MAIN_SHOW_ALLOWED: AtomicBool = AtomicBool::new(false);
static MAIN_BLOCK_LOG_COUNT: AtomicU32 = AtomicU32::new(0);
// Distinct from wry's PARENT_SUBCLASS_ID (WM_USER + 0x64) and MAIN_THREAD_DISPATCHER_SUBCLASS_ID (WM_USER + 0x66).
const MAIN_VISIBILITY_GUARD_SUBCLASS_ID: usize = 0x5354_4456;

unsafe extern "system" fn visibility_guard_subclass_proc(
    hwnd: HWND,
    msg: u32,
    wparam: WPARAM,
    lparam: LPARAM,
    uid: usize,
    ref_data: usize,
) -> LRESULT {
    if msg == WM_NCDESTROY {
        // SAFETY: detaches our own subclass on window teardown.
        unsafe {
            let _ = RemoveWindowSubclass(hwnd, Some(visibility_guard_subclass_proc), uid);
            return DefSubclassProc(hwnd, msg, wparam, lparam);
        }
    }
    let allowed = if ref_data != 0 {
        // SAFETY: `ref_data` points to a `'static AtomicBool` installed by `install_visibility_guard_for_hwnd`.
        unsafe { (&*(ref_data as *const AtomicBool)).load(Ordering::Acquire) }
    } else {
        true
    };
    let is_main_guard = ref_data == (&raw const MAIN_SHOW_ALLOWED as usize);
    if !allowed {
        match msg {
            WM_WINDOWPOSCHANGING if lparam.0 != 0 => {
                // SAFETY: `lparam` is a valid mutable `WINDOWPOS` pointer during `WM_WINDOWPOSCHANGING`.
                let wp = unsafe { &mut *(lparam.0 as *mut WINDOWPOS) };
                if (wp.flags & SWP_SHOWWINDOW).0 != 0 {
                    let old_flags = wp.flags.0;
                    wp.flags = (wp.flags & !SWP_SHOWWINDOW) | SWP_HIDEWINDOW;
                    if is_main_guard && MAIN_BLOCK_LOG_COUNT.fetch_add(1, Ordering::Relaxed) < 8 {
                        crate::log_bridge_note(
                            "INFO",
                            "main_show_blocked",
                            Some("swp"),
                            None,
                            Some(i64::from(old_flags)),
                        );
                    }
                }
            }
            WM_STYLECHANGING if wparam.0 == GWL_STYLE.0 as usize && lparam.0 != 0 => {
                // SAFETY: `lparam` is a valid mutable `STYLESTRUCT` pointer during `WM_STYLECHANGING`.
                let ss = unsafe { &mut *(lparam.0 as *mut STYLESTRUCT) };
                if (ss.styleNew & WS_VISIBLE.0) != 0 {
                    let old_new = ss.styleNew;
                    ss.styleNew &= !WS_VISIBLE.0;
                    if is_main_guard && MAIN_BLOCK_LOG_COUNT.fetch_add(1, Ordering::Relaxed) < 8 {
                        crate::log_bridge_note(
                            "INFO",
                            "main_show_blocked",
                            Some("style"),
                            None,
                            Some(i64::from(old_new)),
                        );
                    }
                }
            }
            WM_SHOWWINDOW if wparam.0 != 0 => {
                if is_main_guard && MAIN_BLOCK_LOG_COUNT.fetch_add(1, Ordering::Relaxed) < 8 {
                    crate::log_bridge_note(
                        "INFO",
                        "main_show_blocked",
                        Some("wm_show"),
                        None,
                        Some(lparam.0 as i64),
                    );
                }
                return LRESULT(0);
            }
            _ => {}
        }
    }
    // SAFETY: chains unhandled messages to the previous window subclass/proc.
    unsafe { DefSubclassProc(hwnd, msg, wparam, lparam) }
}

/// Guard a hidden window against unsolicited Win32 visibility transitions.
fn install_visibility_guard_for_hwnd(hwnd: HWND, allowed: &'static AtomicBool) -> bool {
    // SAFETY: attaches a ComCtl32 subclass on our own window with a `'static AtomicBool` ref pointer.
    unsafe {
        SetWindowSubclass(
            hwnd,
            Some(visibility_guard_subclass_proc),
            MAIN_VISIBILITY_GUARD_SUBCLASS_ID,
            (&raw const *allowed) as usize,
        )
        .as_bool()
    }
}

pub(crate) fn install_main_visibility_guard(window: &WebviewWindow) -> bool {
    let Ok(raw) = window.hwnd() else { return false };
    install_visibility_guard_for_hwnd(HWND(raw.0 as _), &MAIN_SHOW_ALLOWED)
}

pub(crate) fn main_show_allowed() -> bool {
    MAIN_SHOW_ALLOWED.load(Ordering::Acquire)
}

/// Hide the `"main"` Settings window cleanly at both Tauri (`tao`) and Win32/WebView2 layers.
///
/// Direct Win32 `ShowWindow(SW_HIDE)` is mandatory because `tao-0.38`'s `apply_diff()`
/// early-returns whenever `WindowFlags::VISIBLE` is already `false`, which otherwise makes
/// an externally surfaced `"main"` window unclosable via its title-bar `X` button.
/// WebView2 `SetIsVisible(false)` stops blank surface compositing while keeping JS/IPC running.
pub(crate) fn hide_main_window(window: &WebviewWindow) {
    MAIN_SHOW_ALLOWED.store(false, Ordering::Release);
    let _ = window.hide();
    let _ = window.with_webview(|wv| {
        // SAFETY: suspends visual compositing on our own WebView2 controller while hidden.
        unsafe {
            let _ = wv.controller().SetIsVisible(false);
        }
    });
    if let Ok(raw) = window.hwnd() {
        let hwnd = HWND(raw.0 as _);
        // SAFETY: hides child container HWND(s) and our own main outer HWND directly.
        unsafe {
            let mut child = GetWindow(hwnd, GW_CHILD).ok();
            let mut steps = 0usize;
            while let Some(ch) = child {
                if ch.0.is_null() || steps >= 32 {
                    break;
                }
                let _ = ShowWindow(ch, SW_HIDE);
                child = GetWindow(ch, GW_HWNDNEXT).ok();
                steps += 1;
            }
            let _ = ShowWindow(hwnd, SW_HIDE);
        }
    }
}

/// Explicitly reveal the `"main"` Settings window and wake its WebView2 compositor.
pub(crate) fn show_main_window(window: &WebviewWindow) {
    MAIN_SHOW_ALLOWED.store(true, Ordering::Release);
    let _ = window.unminimize();
    let _ = window.show();
    if !is_hwnd_visible(window)
        && let Ok(raw) = window.hwnd()
    {
        // SAFETY: ensures our own main outer HWND is visible even if tao skipped apply_diff.
        unsafe {
            let _ = ShowWindow(HWND(raw.0 as _), SW_SHOW);
        }
    }
    wake_webview(window);
    if let Ok(raw) = window.hwnd() {
        // SAFETY: brings our own explicitly opened main window to the foreground.
        unsafe {
            let _ = SetForegroundWindow(HWND(raw.0 as _));
        }
    }
    let _ = window.set_focus();
}

static ISLAND_HIT_GEN: AtomicU32 = AtomicU32::new(0);
static ISLAND_TYPING_ACTIVE: AtomicBool = AtomicBool::new(false);
static ISLAND_DRAGGING: AtomicBool = AtomicBool::new(false);
static ISLAND_APP_HANDLE: OnceLock<AppHandle> = OnceLock::new();
// Distinct from wry's subclass IDs and MAIN_VISIBILITY_GUARD_SUBCLASS_ID (0x5354_4456).
const ISLAND_DRAG_GUARD_SUBCLASS_ID: usize = 0x5354_4457;
const WM_SETTINGCHANGE: u32 = 0x001A;
const SPI_SETWORKAREA: usize = 0x002F;
const WM_DISPLAYCHANGE: u32 = 0x007E;
const WM_MOVING: u32 = 0x0216;
const WM_ENTERSIZEMOVE: u32 = 0x0231;
const WM_EXITSIZEMOVE: u32 = 0x0232;

pub(crate) fn is_typing_active() -> bool {
    ISLAND_TYPING_ACTIVE.load(Ordering::Acquire)
}

pub(crate) fn is_dragging() -> bool {
    ISLAND_DRAGGING.load(Ordering::Acquire)
}

fn set_island_dragging_state(active: bool) {
    ISLAND_DRAGGING.store(active, Ordering::Release);
    freefall_windows::win::monitor::set_island_dragging(active);
}

fn clamp_rect_bounds(rect: RECT, work: RECT) -> RECT {
    let w = (rect.right - rect.left).max(0);
    let h = (rect.bottom - rect.top).max(0);
    let min_x = work.left;
    let max_x = (work.right - w).max(min_x);
    let min_y = work.top;
    let max_y = (work.bottom - h).max(min_y);
    let x = rect.left.clamp(min_x, max_x);
    let y = rect.top.clamp(min_y, max_y);
    RECT {
        left: x,
        top: y,
        right: x + w,
        bottom: y + h,
    }
}

unsafe extern "system" fn island_drag_subclass_proc(
    hwnd: HWND,
    msg: u32,
    wparam: WPARAM,
    lparam: LPARAM,
    uid: usize,
    _ref_data: usize,
) -> LRESULT {
    if msg == WM_NCDESTROY {
        freefall_windows::win::probe::set_reply_editor(None);
        set_island_dragging_state(false);
        // SAFETY: detaches our own subclass on island window teardown.
        unsafe {
            let _ = RemoveWindowSubclass(hwnd, Some(island_drag_subclass_proc), uid);
            return DefSubclassProc(hwnd, msg, wparam, lparam);
        }
    }
    if msg == WM_ENTERSIZEMOVE {
        if !ISLAND_TYPING_ACTIVE.load(Ordering::Acquire) {
            set_island_dragging_state(true);
        }
        // SAFETY: chains `WM_ENTERSIZEMOVE` to default subclass proc.
        return unsafe { DefSubclassProc(hwnd, msg, wparam, lparam) };
    }
    if msg == WM_MOVING && lparam.0 != 0 {
        // SAFETY: `lparam` points to Windows's mutable proposed drag `RECT` during `WM_MOVING`.
        let proposed = unsafe { &mut *(lparam.0 as *mut RECT) };
        if ISLAND_TYPING_ACTIVE.load(Ordering::Acquire) {
            let mut cur = RECT::default();
            // SAFETY: read-only rect query on our own island HWND.
            if unsafe { GetWindowRect(hwnd, &mut cur) }.is_ok() {
                *proposed = cur;
            }
        } else {
            let mut pt = POINT::default();
            // SAFETY: read-only cursor & monitor queries (mirrors macOS `displayForPoint(mouse)`).
            let hmon = unsafe {
                let mut m = if GetCursorPos(&mut pt).is_ok() {
                    MonitorFromPoint(pt, MONITOR_DEFAULTTONULL)
                } else {
                    HMONITOR::default()
                };
                if m.0.is_null() {
                    m = MonitorFromWindow(hwnd, MONITOR_DEFAULTTONULL);
                }
                m
            };
            if !hmon.0.is_null() {
                let mut mi = MONITORINFO {
                    cbSize: std::mem::size_of::<MONITORINFO>() as u32,
                    ..Default::default()
                };
                // SAFETY: valid monitor handle and properly sized `MONITORINFO` buffer.
                if unsafe { GetMonitorInfoW(hmon, &mut mi) }.as_bool() {
                    *proposed = clamp_rect_bounds(*proposed, mi.rcWork);
                }
            }
        }
        // Win32 `WM_MOVING` contract: return `TRUE` (1) when handling/mutating `*proposed`.
        return LRESULT(1);
    }
    if msg == WM_EXITSIZEMOVE {
        // SAFETY: let default processing finish the sizing/moving modal loop first.
        let res = unsafe { DefSubclassProc(hwnd, msg, wparam, lparam) };
        let was_dragging = ISLAND_DRAGGING.swap(false, Ordering::AcqRel);
        freefall_windows::win::monitor::set_island_dragging(false);
        if was_dragging && let Some(app) = ISLAND_APP_HANDLE.get() {
            let handle = app.clone();
            let _ = app.run_on_main_thread(move || {
                crate::finalize_island_drag(&handle);
            });
        }
        return res;
    }
    if msg == WM_DISPLAYCHANGE || (msg == WM_SETTINGCHANGE && wparam.0 == SPI_SETWORKAREA) {
        let res = unsafe { DefSubclassProc(hwnd, msg, wparam, lparam) };
        if !ISLAND_DRAGGING.load(Ordering::Acquire)
            && let Some(app) = ISLAND_APP_HANDLE.get()
        {
            let handle = app.clone();
            let _ = app.run_on_main_thread(move || {
                crate::reapply_island_placement(&handle);
            });
        }
        return res;
    }
    // SAFETY: chains unhandled messages to the previous window subclass/proc.
    unsafe { DefSubclassProc(hwnd, msg, wparam, lparam) }
}

fn install_island_drag_guard(window: &WebviewWindow) {
    let _ = ISLAND_APP_HANDLE.set(window.app_handle().clone());
    let Ok(raw) = window.hwnd() else { return };
    // SAFETY: attaches a ComCtl32 subclass on our own island HWND for live work-area clamp & drag finalize.
    unsafe {
        let _ = SetWindowSubclass(
            HWND(raw.0 as _),
            Some(island_drag_subclass_proc),
            ISLAND_DRAG_GUARD_SUBCLASS_ID,
            0,
        );
    }
}

pub(crate) fn show_no_activate(window: &WebviewWindow) -> Result<(), String> {
    set_no_activate(window, true);
    let raw = window.hwnd().map_err(|e| e.to_string())?;
    let hwnd = HWND(raw.0 as _);
    wake_webview(window);
    // SAFETY: shows our own WS_EX_NOACTIVATE floating topmost window without stealing foreground focus.
    unsafe {
        let _ = ShowWindow(hwnd, SW_SHOWNOACTIVATE);
        let _ = SetWindowPos(
            hwnd,
            Some(HWND_TOPMOST),
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
        );
    }
    if window.label() == "island" {
        ISLAND_HIT_GEN.fetch_add(1, Ordering::AcqRel);
    }
    Ok(())
}

pub(crate) fn hide_no_activate(window: &WebviewWindow) {
    if window.label() == "island" {
        freefall_windows::win::probe::set_reply_editor(None);
        ISLAND_TYPING_ACTIVE.store(false, Ordering::Release);
        set_island_dragging_state(false);
        ISLAND_HIT_GEN.fetch_add(1, Ordering::AcqRel);
    }
    let _ = window.with_webview(|wv| {
        // SAFETY: suspends our own owned WebView2 controller while hidden.
        unsafe {
            let _ = wv.controller().SetIsVisible(false);
        }
    });
    if let Ok(raw) = window.hwnd() {
        // SAFETY: hides our own floating overlay HWND directly without disturbing tao WindowFlags.
        unsafe {
            let _ = ShowWindow(HWND(raw.0 as _), SW_HIDE);
        }
    }
}

#[tauri::command]
pub(crate) fn island_focus(
    window: WebviewWindow,
    tracker: State<'_, FocusTracker>,
    focusable: bool,
) -> Result<(), &'static str> {
    if window.label() != "island" {
        return Err("Island only");
    }
    ISLAND_TYPING_ACTIVE.store(focusable, Ordering::Release);
    if focusable {
        set_island_dragging_state(false);
        tracker.observe_foreground();
        freefall_windows::win::probe::set_reply_editor(window.hwnd().ok().map(|raw| HWND(raw.0 as _)));
        set_no_activate(&window, false);
        if let Ok(raw) = window.hwnd() {
            // SAFETY: explicitly focus our own island HWND when user opens text input.
            // Direct Win32 SetForegroundWindow is required because tao::Window::set_focus
            // silently no-ops whenever WindowFlags::VISIBLE is false.
            unsafe {
                let _ = SetForegroundWindow(HWND(raw.0 as _));
            }
        }
    } else {
        set_no_activate(&window, true);
        let handed_back = window.hwnd().is_ok_and(|raw| {
            let hwnd = HWND(raw.0 as _);
            // Only hand back focus if the island itself still owns foreground.
            if unsafe { GetForegroundWindow() } == hwnd {
                tracker.restore_external_focus(None);
            }
            let front = unsafe { GetForegroundWindow() };
            let pid = window_pid(front);
            !front.is_invalid() && pid != 0 && pid != std::process::id()
        });
        freefall_windows::win::probe::set_reply_editor(None);
        if !handed_back {
            return Err("Could not restore foreground focus");
        }
    }
    Ok(())
}

#[tauri::command]
pub(crate) fn island_shape(
    window: WebviewWindow,
    area: State<'_, HitArea>,
    bounds: [f64; 4],
    radius: f64,
    popup: Option<[f64; 4]>,
) -> Result<(), &'static str> {
    if window.label() != "island" {
        return Err("Island only");
    }
    if !bounds.iter().all(|v| v.is_finite())
        || bounds[0] >= bounds[2]
        || bounds[1] >= bounds[3]
        || !(0.0..=0.5).contains(&radius)
    {
        return Err("Invalid island geometry");
    }
    // The gap between the menu and the pill stays click-through.
    let menu = popup.map(|bounds| Shape { bounds, radius: 0. });
    *area.0.lock().map_err(|_| "Island unavailable")? = Some((Shape { bounds, radius }, menu));
    Ok(())
}

const NEAR_ISLAND_MARGIN_PX: i32 = 80;
static ISLAND_HIT_STOP: AtomicBool = AtomicBool::new(false);
static ISLAND_HIT_THREAD: Mutex<Option<JoinHandle<()>>> = Mutex::new(None);

fn cursor_near_rect(rect: RECT, point: POINT, margin: i32) -> bool {
    point.x >= rect.left.saturating_sub(margin)
        && point.x <= rect.right.saturating_add(margin)
        && point.y >= rect.top.saturating_sub(margin)
        && point.y <= rect.bottom.saturating_add(margin)
}

fn poll_interval(visible: bool, inside: bool, cursor_moved: bool, near: bool) -> Duration {
    if !visible {
        Duration::from_millis(100)
    } else if inside || near {
        Duration::from_millis(16)
    } else if cursor_moved {
        Duration::from_millis(32)
    } else {
        Duration::from_millis(80)
    }
}

pub(crate) fn shutdown() {
    ISLAND_HIT_STOP.store(true, Ordering::Release);
    if let Ok(mut slot) = ISLAND_HIT_THREAD.lock()
        && let Some(handle) = slot.take()
    {
        let _ = handle.join();
    }
}

pub(crate) fn start(window: WebviewWindow) -> tauri::Result<()> {
    set_no_activate(&window, true);
    install_island_drag_guard(&window);
    ISLAND_HIT_STOP.store(false, Ordering::Release);
    let handle = window.hwnd()?.0 as usize;
    let worker = std::thread::Builder::new().name("island-hit".into()).spawn(move || {
        let hwnd = HWND(handle as _);
        let area = window.state::<HitArea>();
        let tracker = window.state::<FocusTracker>();
        let mut previous = None;
        let mut last_cursor: Option<POINT> = None;
        let mut last_gen = ISLAND_HIT_GEN.load(Ordering::Acquire);
        loop {
            if ISLAND_HIT_STOP.load(Ordering::Acquire) {
                break;
            }
            let cur_gen = ISLAND_HIT_GEN.load(Ordering::Acquire);
            if cur_gen != last_gen {
                previous = None;
                last_cursor = None;
                last_gen = cur_gen;
            }
            // SAFETY: read-only window validity check; exits promptly if destroyed
            // even before `HitArea` is populated.
            if unsafe { !IsWindow(Some(hwnd)).as_bool() } {
                break;
            }
            tracker.observe_foreground();
            let Ok(snapshot) = area.0.lock().map(|v| *v) else { break };
            let Some((shape, menu)) = snapshot else {
                std::thread::sleep(Duration::from_millis(60));
                continue;
            };
            let mut point = POINT::default();
            let mut rect = RECT::default();
            // SAFETY: these calls only inspect our window and fill stack values.
            let visible = unsafe {
                if GetWindowRect(hwnd, &mut rect).is_err() {
                    break;
                }
                IsWindowVisible(hwnd).as_bool()
            };
            if !visible {
                previous = None;
                last_cursor = None;
                std::thread::sleep(poll_interval(false, false, false, false));
                continue;
            }
            // SAFETY: read-only cursor position query.
            if unsafe { GetCursorPos(&mut point) }.is_err() {
                std::thread::sleep(Duration::from_millis(60));
                continue;
            }
            let cursor_moved = last_cursor.is_none_or(|prev| prev.x != point.x || prev.y != point.y);
            last_cursor = Some(point);
            let inside = shape.contains(rect, point) || menu.is_some_and(|popup| popup.contains(rect, point));
            if previous != Some(inside) {
                let win = window.clone();
                if window
                    .run_on_main_thread(move || {
                        if !ISLAND_HIT_STOP.load(Ordering::Acquire)
                            && ISLAND_HIT_GEN.load(Ordering::Acquire) == cur_gen
                            && is_hwnd_visible(&win)
                            && set_click_through(&win, !inside).is_ok()
                        {
                            let _ = win.emit_to("island", "island-hover", inside);
                        }
                    })
                    .is_ok()
                {
                    previous = Some(inside);
                }
            }
            let near = cursor_near_rect(rect, point, NEAR_ISLAND_MARGIN_PX);
            std::thread::sleep(poll_interval(true, inside, cursor_moved, near));
        }
    })?;
    if let Ok(mut slot) = ISLAND_HIT_THREAD.lock() {
        *slot = Some(worker);
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use windows::{
        Win32::UI::WindowsAndMessaging::{
            CreateWindowExW, DestroyWindow, GWL_EXSTYLE, GWL_STYLE, GetWindowLongPtrW, SetWindowLongPtrW,
            WS_EX_LAYERED, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW, WS_EX_TOPMOST, WS_EX_TRANSPARENT, WS_POPUP, WS_VISIBLE,
            WindowFromPoint,
        },
        core::w,
    };

    #[test]
    fn poll_interval_backs_off_when_hidden_or_cursor_stationary_far_away() {
        let rect = RECT {
            left: 500,
            top: 12,
            right: 1040,
            bottom: 94,
        };
        assert!(cursor_near_rect(rect, POINT { x: 450, y: 50 }, NEAR_ISLAND_MARGIN_PX));
        assert!(!cursor_near_rect(rect, POINT { x: 100, y: 500 }, NEAR_ISLAND_MARGIN_PX));
        assert_eq!(poll_interval(false, false, true, true), Duration::from_millis(100));
        assert_eq!(poll_interval(true, true, false, true), Duration::from_millis(16));
        assert_eq!(poll_interval(true, false, false, true), Duration::from_millis(16));
        assert_eq!(poll_interval(true, false, true, false), Duration::from_millis(32));
        assert_eq!(poll_interval(true, false, false, false), Duration::from_millis(80));
    }

    #[test]
    fn no_activate_style_bit_toggles_cleanly() {
        let base = (WS_EX_TOPMOST | WS_EX_LAYERED).0 as isize;
        let with = apply_no_activate_style(base, true);
        assert_ne!(with & WS_EX_NOACTIVATE.0 as isize, 0);
        assert_eq!(with & base, base);
        let without = apply_no_activate_style(with, false);
        assert_eq!(without, base);
    }

    #[test]
    fn click_through_style_preserves_no_activate_and_topmost() {
        let base = (WS_EX_TOPMOST | WS_EX_NOACTIVATE).0 as isize;
        let ignore = apply_click_through_style(base, true);
        assert_ne!(ignore & WS_EX_TRANSPARENT.0 as isize, 0);
        assert_ne!(ignore & WS_EX_LAYERED.0 as isize, 0);
        assert_ne!(ignore & WS_EX_NOACTIVATE.0 as isize, 0);
        assert_ne!(ignore & WS_EX_TOPMOST.0 as isize, 0);
        let interactive = apply_click_through_style(ignore, false);
        assert_eq!(interactive, base);
    }

    #[test]
    fn external_window_style_filter_skips_overlays() {
        assert!(should_remember_style(0));
        assert!(should_remember_style(WS_EX_TOPMOST.0 as isize));
        assert!(!should_remember_style(WS_EX_NOACTIVATE.0 as isize));
        assert!(!should_remember_style(WS_EX_TOOLWINDOW.0 as isize));
    }

    #[test]
    fn clamp_rect_bounds_keeps_dragged_island_inside_live_work_area() {
        let work = RECT {
            left: 0,
            top: 0,
            right: 1920,
            bottom: 1040,
        };
        // Dragging past top-left or bottom-right clamps strictly inside work area preserving size.
        let top_left = clamp_rect_bounds(
            RECT {
                left: -120,
                top: -40,
                right: 420,
                bottom: 42,
            },
            work,
        );
        assert_eq!(
            (top_left.left, top_left.top, top_left.right, top_left.bottom),
            (0, 0, 540, 82)
        );

        let bottom_right = clamp_rect_bounds(
            RECT {
                left: 1700,
                top: 1010,
                right: 2240,
                bottom: 1092,
            },
            work,
        );
        assert_eq!(
            (
                bottom_right.left,
                bottom_right.top,
                bottom_right.right,
                bottom_right.bottom
            ),
            (1380, 958, 1920, 1040)
        );

        // Secondary monitor with negative coordinates.
        let sec = RECT {
            left: -1280,
            top: 40,
            right: 0,
            bottom: 760,
        };
        let sec_clamped = clamp_rect_bounds(
            RECT {
                left: -1400,
                top: 720,
                right: -860,
                bottom: 802,
            },
            sec,
        );
        assert_eq!(
            (sec_clamped.left, sec_clamped.top, sec_clamped.right, sec_clamped.bottom),
            (-1280, 678, -740, 760)
        );
    }

    #[test]
    fn restore_target_pid_parses_scopes_safely() {
        assert_eq!(
            restore_target_pid(&json!({"scope":"screen","target":"pointer"})),
            Some(None)
        );
        assert_eq!(restore_target_pid(&json!({"scope":"app","target":"1234,56789"})), None);
        assert_eq!(restore_target_pid(&json!({"scope":"unknown"})), None);
    }
    const SMALL: Shape = Shape {
        bounds: [186. / 540., 5. / 82., 354. / 540., 41. / 82.],
        radius: 11. / 82.,
    };
    const LARGE: Shape = Shape {
        bounds: [5. / 540., 5. / 82., 535. / 540., 75. / 82.],
        radius: 16. / 82.,
    };

    #[test]
    fn hit_area_follows_scale_and_negative_origins() {
        for scale in [1.0_f64, 1.25, 1.5, 1.75, 2.] {
            let px = |v: f64| (v * scale).round() as i32;
            let rect = RECT {
                left: -1920,
                top: -120,
                right: -1920 + px(540.),
                bottom: -120 + px(82.),
            };
            let at = |x, y| POINT {
                x: rect.left + px(x),
                y: rect.top + px(y),
            };
            assert!(SMALL.contains(rect, at(270., 23.)));
            assert!(!SMALL.contains(rect, at(186., 5.)));
            assert!(!SMALL.contains(rect, at(90., 23.)));
            assert!(LARGE.contains(rect, at(90., 23.)));
            assert!(!LARGE.contains(rect, at(5., 5.)));
        }
    }

    struct Fixture(HWND);
    impl Fixture {
        fn new(visible: bool) -> Self {
            let style = if visible { WS_POPUP | WS_VISIBLE } else { WS_POPUP };
            // Windows used only by this test. Never activate them or inject input.
            Self(unsafe {
                CreateWindowExW(
                    WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST,
                    w!("BUTTON"),
                    w!("StarDive test"),
                    style,
                    90,
                    120,
                    540,
                    82,
                    None,
                    None,
                    None,
                    None,
                )
                .unwrap()
            })
        }
    }
    impl Drop for Fixture {
        fn drop(&mut self) {
            unsafe {
                let _ = DestroyWindow(self.0);
            }
        }
    }

    #[test]
    fn direct_win32_bounds_preserve_overlay_visibility_and_no_activate() {
        let overlay = Fixture::new(false);
        let has_ws_visible = |hwnd: HWND| unsafe { (GetWindowLongPtrW(hwnd, GWL_STYLE) & WS_VISIBLE.0 as isize) != 0 };
        unsafe {
            assert!(!has_ws_visible(overlay.0));
            let _ = ShowWindow(overlay.0, SW_SHOWNOACTIVATE);
            SetWindowPos(
                overlay.0,
                Some(HWND_TOPMOST),
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
            )
            .unwrap();
            assert!(has_ws_visible(overlay.0));

            SetWindowPos(overlay.0, None, 320, 140, 380, 180, SWP_NOZORDER | SWP_NOACTIVATE).unwrap();
            assert!(has_ws_visible(overlay.0));
            assert_ne!(
                GetWindowLongPtrW(overlay.0, GWL_EXSTYLE) & WS_EX_NOACTIVATE.0 as isize,
                0
            );
            let mut rect = RECT::default();
            GetWindowRect(overlay.0, &mut rect).unwrap();
            assert_eq!(
                (rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top),
                (320, 140, 380, 180)
            );

            SetWindowPos(
                overlay.0,
                None,
                0,
                0,
                456,
                220,
                SWP_NOZORDER | SWP_NOMOVE | SWP_NOACTIVATE,
            )
            .unwrap();
            assert!(has_ws_visible(overlay.0));
            GetWindowRect(overlay.0, &mut rect).unwrap();
            assert_eq!(
                (rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top),
                (320, 140, 456, 220)
            );

            SetWindowPos(
                overlay.0,
                None,
                200,
                60,
                0,
                0,
                SWP_NOZORDER | SWP_NOSIZE | SWP_NOACTIVATE,
            )
            .unwrap();
            assert!(has_ws_visible(overlay.0));
            GetWindowRect(overlay.0, &mut rect).unwrap();
            assert_eq!(
                (rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top),
                (200, 60, 456, 220)
            );

            let _ = ShowWindow(overlay.0, SW_HIDE);
            assert!(!has_ws_visible(overlay.0));
        }
    }

    #[test]
    fn main_visibility_guard_blocks_unsolicited_show_and_allows_explicit_show_and_hide() {
        static TEST_SHOW_ALLOWED: AtomicBool = AtomicBool::new(false);
        TEST_SHOW_ALLOWED.store(false, Ordering::Release);
        let win = Fixture::new(false);
        let has_ws_visible = |hwnd: HWND| unsafe { (GetWindowLongPtrW(hwnd, GWL_STYLE) & WS_VISIBLE.0 as isize) != 0 };
        assert!(install_visibility_guard_for_hwnd(win.0, &TEST_SHOW_ALLOWED));
        unsafe {
            assert!(!has_ws_visible(win.0));
            let _ = ShowWindow(win.0, SW_SHOW);
            assert!(
                !has_ws_visible(win.0),
                "unsolicited ShowWindow(SW_SHOW) must be blocked"
            );
            let _ = SetWindowPos(
                win.0,
                None,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_SHOWWINDOW,
            );
            assert!(
                !has_ws_visible(win.0),
                "unsolicited SetWindowPos(SWP_SHOWWINDOW) must be blocked"
            );
            let style = GetWindowLongPtrW(win.0, GWL_STYLE);
            SetWindowLongPtrW(win.0, GWL_STYLE, style | WS_VISIBLE.0 as isize);
            assert!(
                !has_ws_visible(win.0),
                "unsolicited SetWindowLongPtrW(WS_VISIBLE) must be blocked"
            );

            TEST_SHOW_ALLOWED.store(true, Ordering::Release);
            let _ = ShowWindow(win.0, SW_SHOW);
            assert!(
                has_ws_visible(win.0),
                "explicitly allowed ShowWindow(SW_SHOW) must succeed"
            );

            TEST_SHOW_ALLOWED.store(false, Ordering::Release);
            let _ = ShowWindow(win.0, SW_HIDE);
            assert!(!has_ws_visible(win.0), "explicit hide must clear WS_VISIBLE");
        }
    }

    #[test]
    #[ignore = "requires an interactive Windows desktop"]
    fn transparent_style_routes_to_lower_window() {
        let back = Fixture::new(true);
        let front = Fixture::new(true);
        let mut rect = RECT::default();
        unsafe {
            GetWindowRect(front.0, &mut rect).unwrap();
            let normal = GetWindowLongPtrW(front.0, GWL_EXSTYLE);
            // Mirror Tao’s Windows flags for set_ignore_cursor_events.
            let pass = normal | (WS_EX_TRANSPARENT | WS_EX_LAYERED).0 as isize;
            for (shape, x, y, expected) in [
                (SMALL, 270, 23, front.0),
                (SMALL, 90, 25, back.0),
                (LARGE, 90, 25, front.0),
                (SMALL, 90, 25, back.0),
                (SMALL, 270, 23, front.0),
                (SMALL, 186, 5, back.0),
            ] {
                let point = POINT {
                    x: rect.left + x,
                    y: rect.top + y,
                };
                let style = if shape.contains(rect, point) { normal } else { pass };
                SetWindowLongPtrW(front.0, GWL_EXSTYLE, style);
                assert_eq!(WindowFromPoint(point), expected);
            }
        }
    }
}
