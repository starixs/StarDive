//! The WebView paints the whole surface. Only switch mouse routing when the
//! pointer crosses the visible bar. No native window region clips the pixels.
//! The floating island stays non-activating unless the user opens text input.
use serde_json::Value;
use std::{
    sync::{
        Mutex,
        atomic::{AtomicBool, Ordering},
    },
    thread::JoinHandle,
    time::Duration,
};
use tauri::{Emitter, Manager, State, WebviewWindow};
use windows::Win32::{
    Foundation::{HWND, POINT, RECT},
    UI::WindowsAndMessaging::{
        GA_ROOT, GW_HWNDNEXT, GWL_EXSTYLE, GetAncestor, GetCursorPos, GetForegroundWindow, GetShellWindow,
        GetTopWindow, GetWindow, GetWindowLongPtrW, GetWindowRect, GetWindowThreadProcessId, IsIconic, IsWindow,
        IsWindowVisible, SW_SHOWNOACTIVATE, SWP_FRAMECHANGED, SWP_NOACTIVATE, SWP_NOMOVE, SWP_NOSIZE, SWP_NOZORDER,
        SetForegroundWindow, SetWindowLongPtrW, SetWindowPos, ShowWindow, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW,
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

/// Returns `Some(None)` for full-screen scope, `Some(Some(pid))` for a valid
/// single-app target, or `None` when focus handback should be skipped.
pub(crate) fn restore_target_pid(req: &Value) -> Option<Option<u32>> {
    match req["scope"].as_str()? {
        "screen" => Some(None),
        "app" => {
            let pid = req["target"].as_str()?.split(',').next()?.trim().parse::<u32>().ok()?;
            (pid > 0).then_some(Some(pid))
        }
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

pub(crate) fn show_no_activate(window: &WebviewWindow) -> Result<(), String> {
    set_no_activate(window, true);
    let raw = window.hwnd().map_err(|e| e.to_string())?;
    let hwnd = HWND(raw.0 as _);
    // SAFETY: shows our own WS_EX_NOACTIVATE floating window without stealing foreground focus.
    unsafe {
        let _ = ShowWindow(hwnd, SW_SHOWNOACTIVATE);
    }
    Ok(())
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
    if focusable {
        tracker.observe_foreground();
        set_no_activate(&window, false);
        let _ = window.set_focus();
    } else {
        set_no_activate(&window, true);
        if let Ok(raw) = window.hwnd() {
            let hwnd = HWND(raw.0 as _);
            // Only hand back focus if the island itself still owns foreground.
            if unsafe { GetForegroundWindow() } == hwnd {
                tracker.restore_external_focus(None);
            }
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
    ISLAND_HIT_STOP.store(false, Ordering::Release);
    let handle = window.hwnd()?.0 as usize;
    let worker = std::thread::Builder::new().name("island-hit".into()).spawn(move || {
        let hwnd = HWND(handle as _);
        let area = window.state::<HitArea>();
        let tracker = window.state::<FocusTracker>();
        let mut previous = None;
        let mut last_cursor: Option<POINT> = None;
        loop {
            if ISLAND_HIT_STOP.load(Ordering::Acquire) {
                break;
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
            if previous != Some(inside) && window.set_ignore_cursor_events(!inside).is_ok() {
                let _ = window.emit_to("island", "island-hover", inside);
                previous = Some(inside);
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
            CreateWindowExW, DestroyWindow, GWL_EXSTYLE, GetWindowLongPtrW, SetWindowLongPtrW, WS_EX_LAYERED,
            WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW, WS_EX_TOPMOST, WS_EX_TRANSPARENT, WS_POPUP, WS_VISIBLE,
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
    fn external_window_style_filter_skips_overlays() {
        assert!(should_remember_style(0));
        assert!(should_remember_style(WS_EX_TOPMOST.0 as isize));
        assert!(!should_remember_style(WS_EX_NOACTIVATE.0 as isize));
        assert!(!should_remember_style(WS_EX_TOOLWINDOW.0 as isize));
    }

    #[test]
    fn restore_target_pid_parses_scopes_safely() {
        assert_eq!(
            restore_target_pid(&json!({"scope":"screen","target":"pointer"})),
            Some(None)
        );
        assert_eq!(
            restore_target_pid(&json!({"scope":"app","target":"1234,56789"})),
            Some(Some(1234))
        );
        assert_eq!(restore_target_pid(&json!({"scope":"app","target":"0,56789"})), None);
        assert_eq!(restore_target_pid(&json!({"scope":"app","target":"bad"})), None);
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
