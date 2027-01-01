//! @contract: docs/design/client-contract.md (§2,§3.3,§4.1) & protocol/client-contract/error_codes.json,parity_matrix.json — keep Windows/macOS symmetric
//! Input. Background mode: window messages posted to the bound target only
//! (the window under the point, or the target's focused window), checked
//! against the target's pid and start time; the pointer never moves.
//! Drive mode: SendInput records tagged with EVENT_TAG in dwExtraInfo,
//! refused while the user holds a modifier (keys the agent holds aside), kept
//! on the target's window in Private mode; what the agent holds is tracked
//! and released (`keys::drive`, `Input::release_all`).

use std::io::Write;
use std::sync::Mutex;
use std::time::{Duration, Instant};

use freefall_client_core::backend::Input;
use freefall_client_core::lines::CloseChord;
use freefall_client_core::plan::{Held, PlannedEvent};
use freefall_client_core::privacy::TargetBinding;
use freefall_client_core::protocol::Mode;
use windows::Win32::Foundation::{HWND, LPARAM, POINT, WPARAM};
use windows::Win32::Graphics::Gdi::ScreenToClient;
use windows::Win32::System::Threading::{AttachThreadInput, GetCurrentThreadId};
use windows::Win32::UI::Input::KeyboardAndMouse::{
    GetAsyncKeyState, GetKeyboardLayout, GetKeyboardState, HKL, INPUT, INPUT_0, INPUT_KEYBOARD, INPUT_MOUSE,
    KEYBD_EVENT_FLAGS, KEYBDINPUT, MAPVK_VK_TO_VSC, MOUSE_EVENT_FLAGS, MOUSEINPUT, MapVirtualKeyExW, MapVirtualKeyW,
    SendInput, SetKeyboardState, VIRTUAL_KEY, VkKeyScanExW,
};
use windows::Win32::UI::WindowsAndMessaging::{
    GUITHREADINFO, GetForegroundWindow, GetGUIThreadInfo, GetSystemMetrics, GetWindowThreadProcessId, IsWindow,
    IsWindowVisible, PostMessageW, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN, SM_SWAPBUTTON, SM_XVIRTUALSCREEN,
    SM_YVIRTUALSCREEN, SMTO_ABORTIFHUNG, SMTO_NORMAL, SendMessageTimeoutW, WM_NULL, WindowFromPoint,
};

use super::{monitor, probe};
use crate::background::{self, Msg};
use crate::drive_readback;
use crate::keys::{self, EXTRA_INFO, Record};
use crate::winlist;
use windows::Win32::UI::HiDpi::{
    DPI_AWARENESS_CONTEXT, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2, SetThreadDpiAwarenessContext,
};
use windows::Win32::UI::WindowsAndMessaging::{GetPhysicalCursorPos, WindowFromPhysicalPoint};

#[derive(Default, Clone, Debug, PartialEq, Eq)]
enum DisplayFilter {
    /// CLI fallback: resolve from `STARDIVE_DISPLAY` environment variable.
    #[default]
    FromEnv,
    /// Embedded desktop host: explicit monitor specification (never mutates process env).
    Explicit(Option<String>),
}

impl DisplayFilter {
    fn resolve(&self) -> Option<String> {
        match self {
            Self::FromEnv => std::env::var("STARDIVE_DISPLAY").ok(),
            Self::Explicit(spec) => spec.clone(),
        }
    }
}

/// Holds what the agent holds down in drive mode, so the modifier guard
/// skips it and `release_all` lets go of it.
#[derive(Default)]
pub struct WinInput {
    desktop: bool,
    display_filter: DisplayFilter,
    held: Held,
    /// Keys held via background `WM_KEYDOWN` messages (kept separate from global Drive `held`
    /// so `modifier_guard` and `SendInput` release never confuse background and hardware state).
    bg_held: Held,
    /// Per-key background targets `(canonical_key, target_binding, hwnd)` recorded when
    /// a modifier goes down via `WM_KEYDOWN` in background mode, so clicks/scrolls on other
    /// windows never overwrite where a held modifier must be released.
    bg_key_targets: Vec<(String, TargetBinding, Option<isize>)>,
    activated: Option<super::launch::Activation>,
    /// Active task ID synced via `Input::set_task_id` (1:1 with macOS `ClientSession.activeTaskID`).
    /// `last_opened_exe` is only populated while a task is active and resets strictly when `active_task_id` changes.
    active_task_id: Option<String>,
    /// Verified local `.exe` path of the last desktop app opened in the active task
    /// (for routing subsequent `http`/`https` URLs to a browser the task just opened, 1:1 with macOS).
    last_opened_exe: Option<String>,
    // Full-screen background typing stays bound to the last successful click.
    clicked: Option<(TargetBinding, isize)>,
    /// Structural executable identity `(exe_name, stem)` of the bound background target.
    last_bg_target: Option<(String, String)>,
    /// The layout the keys in `held` went down with (public #1561).
    held_layout: keys::HeldLayout<HKL>,
    /// The button mapping for any presses still held in drive mode.
    swapped: bool,
    posted_at: Option<Instant>,
    posted_via: Option<&'static str>,
    opened_bundle: Option<String>,
    /// True only when the last foreground Drive `type` passed bounded content-free
    /// UIA value readback (`#721`). Cleared on every subsequent command or take.
    drive_type_verified: bool,
    /// Quit outcome (`"exited"` or `"dialog_shown"`) from the last foreground Drive
    /// `Alt+F4` quit chord. Cleared on every subsequent command or take.
    quit_outcome: Option<&'static str>,
}

fn err(what: &'static str) -> impl Fn(windows::core::Error) -> String {
    move |e| format!("event_creation_failed: {what}: {e}")
}

/// The window is the bound instance's (same pid, same start time).
pub(super) fn owned_by(h: HWND, target: TargetBinding) -> bool {
    !h.0.is_null() && probe::pid_of(h) == target.pid && probe::start_time(target.pid) == Some(target.start_time)
}

/// The target's control that takes keys: the thread's focus window; when
/// that is null (the app is in the background, so Windows reports no
/// focus), the caret's window, then the thread's active window, then the
/// topmost window. Each candidate must belong to the target.
fn focus_window(target: TargetBinding) -> Result<HWND, String> {
    let windows = probe::windows();
    let top = winlist::paint_order(&windows, target)
        .last()
        .map(|(h, _)| probe::hwnd(*h))
        .ok_or("off_target_window")?;
    // A Store app's input thread is its CoreWindow's, not the frame host's.
    let top = probe::hwnd(probe::owner_of(top).1);
    // SAFETY: plain queries on a window of the target.
    unsafe {
        let thread = GetWindowThreadProcessId(top, None);
        let mut gui = GUITHREADINFO {
            cbSize: size_of::<GUITHREADINFO>() as u32,
            ..Default::default()
        };
        let candidates = if GetGUIThreadInfo(thread, &mut gui).is_ok() {
            [gui.hwndFocus, gui.hwndCaret, gui.hwndActive].map(|h| h.0 as isize)
        } else {
            [0; 3]
        };
        let h = probe::hwnd(winlist::first_window(&candidates, top.0 as isize));
        if !owned_by(h, target) {
            return Err("off_target_window".into());
        }
        Ok(h)
    }
}

fn post(target: TargetBinding, h: HWND, msg: u32, wparam: usize, lparam: isize) -> Result<Instant, String> {
    super::desktop_guard::require_dispatch()?;
    super::interrupt::post(target, h, msg, wparam, lparam, || post_raw(h, msg, wparam, lparam))
}

pub(super) fn post_raw(h: HWND, msg: u32, wparam: usize, lparam: isize) -> Result<Instant, String> {
    let at = Instant::now();
    // SAFETY: PostMessageW copies the values; the window was checked to be the target's.
    unsafe { PostMessageW(Some(h), msg, WPARAM(wparam), LPARAM(lparam)) }.map_err(err("post"))?;
    Ok(at)
}

fn resolve_foreground_for_keys<H, FRead, FValid, FStopped, FNow, FSleep>(
    budget: Duration,
    step: Duration,
    mut read: FRead,
    mut is_valid: FValid,
    mut stopped: FStopped,
    mut now: FNow,
    mut sleep: FSleep,
) -> (H, bool)
where
    FRead: FnMut() -> H,
    FValid: FnMut(&H) -> bool,
    FStopped: FnMut() -> bool,
    FNow: FnMut() -> Instant,
    FSleep: FnMut(Duration),
{
    let mut front = read();
    if is_valid(&front) || budget.is_zero() {
        return (front, false);
    }
    let deadline = now() + budget;
    let mut retried = false;
    loop {
        if stopped() {
            return (front, retried);
        }
        let remaining = deadline.saturating_duration_since(now());
        if remaining.is_zero() {
            return (front, retried);
        }
        let wait = if step.is_zero() { remaining } else { remaining.min(step) };
        sleep(wait);
        retried = true;
        if stopped() {
            return (front, retried);
        }
        front = read();
        if is_valid(&front) {
            return (front, true);
        }
    }
}

pub(super) fn in_scope_for(h: HWND, display_spec: Option<&str>) -> bool {
    scoped_for(h, None, display_spec)
}

pub(super) fn is_own_window_pid(pid: u32, self_pid: u32, image_path: Option<&str>) -> bool {
    pid != 0
        && (pid == self_pid
            || image_path.is_some_and(|path| path.to_ascii_lowercase().ends_with("\\stardivedesktop.exe")))
}

pub(super) fn is_own_window_hwnd(h: HWND) -> bool {
    use windows::Win32::UI::WindowsAndMessaging::{GA_ROOT, GetAncestor, IsWindowVisible};
    // SAFETY: read-only window queries. A destroyed window fails closed.
    let root = unsafe { GetAncestor(h, GA_ROOT) };
    if root.0.is_null() || !unsafe { IsWindowVisible(h) }.as_bool() {
        return false;
    }
    let pid = probe::pid_of(root);
    is_own_window_pid(pid, std::process::id(), probe::image_path(pid).as_deref())
}

fn is_own_window_on_display(h: HWND, point: Option<POINT>, display_spec: Option<&str>) -> bool {
    use windows::Win32::UI::WindowsAndMessaging::{GA_ROOT, GetAncestor, IsWindowVisible};
    // SAFETY: read-only window queries.
    let root = unsafe { GetAncestor(h, GA_ROOT) };
    if root.0.is_null() || !unsafe { IsWindowVisible(h) }.as_bool() {
        return false;
    }
    let pid = probe::pid_of(root);
    is_own_window_pid(pid, std::process::id(), probe::image_path(pid).as_deref())
        && on_selected_display_for(root, point, display_spec)
}

fn is_blocking_own_window_hit(is_own_window: bool, is_pass_through_overlay: bool) -> bool {
    is_own_window && !is_pass_through_overlay
}

// For clicks check the actual pixel. MonitorFromWindow only identifies the
// largest intersection, which can be on the other side of a monitor seam.
pub(super) fn scoped_for(h: HWND, point: Option<POINT>, display_spec: Option<&str>) -> bool {
    use windows::Win32::UI::WindowsAndMessaging::{GA_ROOT, GetAncestor, IsWindowVisible};
    // SAFETY: read-only window queries. A destroyed window fails closed.
    let root = unsafe { GetAncestor(h, GA_ROOT) };
    if root.0.is_null() || !unsafe { IsWindowVisible(h) }.as_bool() {
        return false;
    }
    let pid = probe::pid_of(root);
    if is_own_window_pid(pid, std::process::id(), probe::image_path(pid).as_deref()) {
        return false;
    }
    on_selected_display_for(root, point, display_spec)
}

pub(super) fn selected_monitor_for(
    root: HWND,
    point: Option<POINT>,
    display_spec: Option<&str>,
) -> Option<(isize, [i32; 4])> {
    use windows::Win32::Graphics::Gdi::{
        GetMonitorInfoW, MONITOR_DEFAULTTONULL, MONITORINFO, MonitorFromPoint, MonitorFromWindow,
    };
    // SAFETY: read-only monitor lookup and sized MONITORINFO buffer.
    let actual = unsafe {
        match point {
            Some(p) => MonitorFromPoint(p, MONITOR_DEFAULTTONULL),
            None => MonitorFromWindow(root, MONITOR_DEFAULTTONULL),
        }
    };
    if actual.0.is_null() {
        return None;
    }
    let mut info = MONITORINFO {
        cbSize: size_of::<MONITORINFO>() as u32,
        ..Default::default()
    };
    // SAFETY: valid monitor handle and properly sized MONITORINFO buffer.
    if !unsafe { GetMonitorInfoW(actual, &mut info) }.as_bool() {
        return None;
    }
    let r = info.rcMonitor;
    let monitor = (actual.0 as isize, [r.left, r.top, r.right, r.bottom]);
    winlist::monitor_matches_spec(monitor, display_spec).then_some(monitor)
}

pub(super) fn on_selected_display_for(root: HWND, point: Option<POINT>, display_spec: Option<&str>) -> bool {
    display_spec.is_none() || selected_monitor_for(root, point, display_spec).is_some()
}

// Keep the sender in physical pixels all the way to PostMessageW. Windows
// virtualizes mouse messages for legacy receivers. Pre-scaling the point
// as well moves it twice on a scaled display.
fn message_point(h: HWND, mut point: POINT, client: bool) -> Result<isize, String> {
    // SAFETY: hit-tested HWND and writable stack storage.
    if client && !unsafe { ScreenToClient(h, &mut point) }.as_bool() {
        return Err("off_target_window".into());
    }
    background::checked_point(point.x, point.y)
}

/// Temporarily applies `mods` to the bound target window's thread keyboard
/// state, posts the chord key transitions, waits briefly for the target
/// message loop to dequeue them while the modifier state is active, and
/// unconditionally restores the prior 256-byte keyboard state and detaches
/// via an RAII guard (including on error or panic unwind).
/// Never falls back to foreground `SendInput`.
fn post_background_chord(
    h: HWND,
    target: TargetBinding,
    mods: background::Modifiers,
    steps: &[background::ChordStep],
    posted_at: &mut Option<Instant>,
    posted_via: &mut Option<&'static str>,
) -> Result<(), String> {
    if !owned_by(h, target) {
        return Err("off_target_window".into());
    }
    if let Some(path) = probe::image_path(target.pid)
        && winlist::refusal(&path).is_some()
    {
        return Err(
            "background_shortcut_refused: background shortcuts are not supported for multi-host windows; switch to drive mode"
                .into(),
        );
    }
    // SAFETY: read-only thread ID queries on a verified target HWND.
    let target_tid = unsafe { GetWindowThreadProcessId(h, None) };
    let current_tid = unsafe { GetCurrentThreadId() };
    if target_tid == 0 || target_tid == current_tid {
        return Err("background_shortcut_failed: target input thread unavailable".into());
    }
    // Probe responsiveness before attaching so we do not block on a hung window.
    let mut probe_result = 0usize;
    // SAFETY: WM_NULL is a no-op with bounded timeout.
    let alive = unsafe {
        SendMessageTimeoutW(
            h,
            WM_NULL,
            WPARAM(0),
            LPARAM(0),
            SMTO_ABORTIFHUNG | SMTO_NORMAL,
            200,
            Some(&mut probe_result),
        )
    };
    if alive.0 == 0 {
        return Err("background_shortcut_failed: target window is unresponsive".into());
    }

    super::interrupt::check()?;
    // SAFETY: attaches only this background thread to the verified target
    // thread; never touches unrelated foreground windows or steals focus.
    if !unsafe { AttachThreadInput(current_tid, target_tid, true) }.as_bool() {
        return Err("background_shortcut_failed: cannot attach target input thread".into());
    }
    let mut saved = [0u8; 256];
    // SAFETY: stack buffer of 256 bytes, attached to target_tid.
    if let Err(e) = unsafe { GetKeyboardState(&mut saved) } {
        // SAFETY: always detach on failure before returning.
        unsafe {
            let _ = AttachThreadInput(current_tid, target_tid, false);
        }
        return Err(format!("background_shortcut_failed: read keyboard state: {e}"));
    }

    let mut next = saved;
    mods.apply_to_keyboard_state(&mut next);
    if let Err(e) = super::interrupt::check() {
        // SAFETY: detach the two threads attached above.
        unsafe {
            let _ = AttachThreadInput(current_tid, target_tid, false);
        }
        return Err(e);
    }
    // SAFETY: applies modifier mask only while attached; unconditionally
    // restored by `_guard` on every exit path.
    if let Err(e) = unsafe { SetKeyboardState(&next) } {
        unsafe {
            let _ = AttachThreadInput(current_tid, target_tid, false);
        }
        return Err(format!("background_shortcut_failed: set keyboard state: {e}"));
    }
    let _guard = background::KeyboardStateGuard::new(saved, move |orig| {
        // SAFETY: best-effort restoration + detach on drop (including unwind).
        unsafe {
            let _ = SetKeyboardState(orig);
            let _ = AttachThreadInput(current_tid, target_tid, false);
        }
    });

    let mod_vks = mods.non_alt_vks();
    for &mvk in &mod_vks {
        // SAFETY: pure virtual-key scan mapping.
        let scan = unsafe { MapVirtualKeyW(mvk as u32, MAPVK_VK_TO_VSC) };
        let extended = keys::EXTENDED_VKS.contains(&mvk);
        let at = post(
            target,
            h,
            background::WM_KEYDOWN,
            mvk as usize,
            background::key_lparam(background::WM_KEYDOWN, scan, extended),
        )?;
        *posted_at = Some(at);
        *posted_via = Some("pid-events");
    }
    for step in steps {
        // SAFETY: pure virtual-key scan mapping.
        let scan = unsafe { MapVirtualKeyW(step.vk as u32, MAPVK_VK_TO_VSC) };
        let extended = keys::EXTENDED_VKS.contains(&step.vk);
        let at = post(
            target,
            h,
            step.msg,
            step.vk as usize,
            background::chord_key_lparam(step.msg, scan, extended, step.alt_down),
        )?;
        *posted_at = Some(at);
        *posted_via = Some("pid-events");
    }
    for &mvk in mod_vks.iter().rev() {
        // SAFETY: pure virtual-key scan mapping.
        let scan = unsafe { MapVirtualKeyW(mvk as u32, MAPVK_VK_TO_VSC) };
        let extended = keys::EXTENDED_VKS.contains(&mvk);
        let at = post(
            target,
            h,
            background::WM_KEYUP,
            mvk as usize,
            background::key_lparam(background::WM_KEYUP, scan, extended),
        )?;
        *posted_at = Some(at);
        *posted_via = Some("pid-events");
    }

    // Give the target thread's message loop a short bounded window to dequeue
    // the posted WM_KEYDOWN / TranslateAccelerator / TranslateMessage while
    // `SetKeyboardState` holds the chord modifiers active, before `_guard`
    // restores the keyboard state and detaches.
    super::interrupt::pause(Duration::from_millis(25));
    super::interrupt::check()?;
    Ok(())
}

fn background(
    events: &[PlannedEvent],
    target: TargetBinding,
    clicked: Option<isize>,
    display_spec: Option<&str>,
    posted_at: &mut Option<Instant>,
    posted_via: &mut Option<&'static str>,
) -> Result<&'static str, String> {
    // An optional, restrictive allow-list for local fixture runs. It cannot
    // authorize input, change a binding or relax the normal ownership checks.
    if let Some(allowed) = std::env::var_os("STARDIVE_BACKGROUND_LIMIT") {
        let id = format!("{}:{}", target.pid, target.start_time);
        if !allowed.to_string_lossy().split(',').any(|item| item == id) {
            return Err("off_target_window".into());
        }
    }
    if let [
        PlannedEvent::MouseMove { x, y },
        PlannedEvent::MouseDown {
            button: freefall_client_core::lines::Button::Left,
        },
        PlannedEvent::MouseUp {
            button: freefall_client_core::lines::Button::Left,
        },
    ] = events
    {
        let point = POINT {
            x: x.floor() as i32,
            y: y.floor() as i32,
        };
        // SAFETY: read-only hit test. Revalidate the exact receiver before Invoke.
        let receiver = unsafe { WindowFromPoint(point) };
        let base_matches = || {
            (unsafe { WindowFromPoint(point) } == receiver)
                && owned_by(receiver, target)
                && clicked.is_none_or(|id| receiver.0 as isize == id && scoped_for(receiver, Some(point), display_spec))
        };
        if !base_matches() {
            return Err("off_target_window".into());
        }
        if let Some((via, _)) = super::ax::background_press(point, target, base_matches, posted_at, posted_via)? {
            return Ok(via);
        }
    }
    let mut focus = clicked.map(probe::hwnd);
    if let Some(h) = focus
        && (!owned_by(h, target) || !in_scope_for(h, display_spec))
    {
        return Err("off_target_window".into());
    }
    let needs_key_layout = events
        .iter()
        .any(|e| matches!(e, PlannedEvent::KeyDown { .. } | PlannedEvent::KeyUp { .. }));
    let msgs = if needs_key_layout {
        let h = match focus {
            Some(h) => h,
            None => *focus.insert(focus_window(target)?),
        };
        // SAFETY: read-only keyboard layout lookup for the target's thread.
        let layout = unsafe { GetKeyboardLayout(GetWindowThreadProcessId(h, None)) };
        background::messages_with(events, &layout_fn(layout))?
    } else {
        background::messages(events)?
    };
    run_background_msgs(
        &msgs,
        |x, y, client| {
            let screen = POINT {
                x: x.floor() as i32,
                y: y.floor() as i32,
            };
            // SAFETY: plain queries; the result is checked before use.
            let h = unsafe { WindowFromPoint(screen) };
            if !owned_by(h, target)
                || clicked.is_some_and(|id| h.0 as isize != id || !scoped_for(h, Some(screen), display_spec))
            {
                return Err("off_target_window".into());
            }
            let lp = message_point(h, screen, client)?;
            Ok((h, lp))
        },
        super::interrupt::check,
        |m, resolved| match m {
            &Msg::Mouse { msg, wparam, .. } => {
                let (h, lp) = resolved.ok_or("off_target_window")?;
                let at = post(target, h, msg, wparam, lp)?;
                *posted_at = Some(at);
                *posted_via = Some("pid-events");
                Ok(())
            }
            &Msg::Wheel { msg, delta, .. } => {
                let (h, lp) = resolved.ok_or("off_target_window")?;
                let at = post(target, h, msg, ((delta as u16) as usize) << 16, lp)?;
                *posted_at = Some(at);
                *posted_via = Some("pid-events");
                Ok(())
            }
            &Msg::Key { msg, vk } => {
                let h = match focus {
                    Some(h) => h,
                    None => *focus.insert(focus_window(target)?),
                };
                if !owned_by(h, target) || (clicked.is_some() && !in_scope_for(h, display_spec)) {
                    return Err("off_target_window".into());
                }
                // SAFETY: a pure mapping call.
                let scan = unsafe { MapVirtualKeyW(vk as u32, MAPVK_VK_TO_VSC) };
                let extended = keys::EXTENDED_VKS.contains(&vk);
                let at = post(target, h, msg, vk as usize, background::key_lparam(msg, scan, extended))?;
                *posted_at = Some(at);
                *posted_via = Some("pid-events");
                Ok(())
            }
            Msg::Chord { mods, steps } => {
                let h = match focus {
                    Some(h) => h,
                    None => *focus.insert(focus_window(target)?),
                };
                if !owned_by(h, target) || (clicked.is_some() && !in_scope_for(h, display_spec)) {
                    return Err("off_target_window".into());
                }
                post_background_chord(h, target, *mods, steps, posted_at, posted_via)
            }
            &Msg::Char { unit } => {
                let h = match focus {
                    Some(h) => h,
                    None => *focus.insert(focus_window(target)?),
                };
                if !owned_by(h, target) || (clicked.is_some() && !in_scope_for(h, display_spec)) {
                    return Err("off_target_window".into());
                }
                let at = post(target, h, background::WM_CHAR, unit as usize, 1)?;
                *posted_at = Some(at);
                *posted_via = Some("pid-events");
                Ok(())
            }
            &Msg::Sleep { ms } => {
                super::interrupt::pause(Duration::from_millis(ms));
                Ok(())
            }
        },
        |h_down, up_msg, start_lp| {
            if super::interrupt::token_stopped() {
                // The independent InputRun release path owns posting PendingUp for this button-down.
                return;
            }
            if post(target, h_down, up_msg, 0, start_lp).is_err() && owned_by(h_down, target) {
                let _ = post_raw(h_down, up_msg, 0, start_lp);
            }
        },
    )?;
    Ok("pid-events")
}

fn button_down_to_up(msg: u32) -> Option<u32> {
    match msg {
        background::WM_LBUTTONDOWN => Some(background::WM_LBUTTONUP),
        background::WM_RBUTTONDOWN => Some(background::WM_RBUTTONUP),
        background::WM_MBUTTONDOWN => Some(background::WM_MBUTTONUP),
        _ => None,
    }
}

/// Pre-validate every `Msg::Mouse` / `Msg::Wheel` target point before posting any
/// message (preserving zero-delivery `off_target_window`), then dispatch messages
/// while tracking any active posted button-down `(hwnd, up_msg, start_lp)` so any
/// mid-drag error or interrupt posts a compensating `WM_*BUTTONUP` before returning.
fn run_background_msgs<H: Copy>(
    msgs: &[Msg],
    mut resolve_point: impl FnMut(f64, f64, bool) -> Result<(H, isize), String>,
    mut check_interrupt: impl FnMut() -> Result<(), String>,
    mut dispatch: impl FnMut(&Msg, Option<(H, isize)>) -> Result<(), String>,
    mut compensate_up: impl FnMut(H, u32, isize),
) -> Result<(), String> {
    for m in msgs {
        match *m {
            Msg::Mouse { x, y, .. } => {
                resolve_point(x, y, true)?;
            }
            Msg::Wheel { x, y, .. } => {
                resolve_point(x, y, false)?;
            }
            _ => {}
        }
    }
    let mut active_down: Option<(H, u32, isize)> = None;
    let res = (|| -> Result<(), String> {
        for m in msgs {
            check_interrupt()?;
            match *m {
                Msg::Mouse { msg, x, y, .. } => {
                    let (h, lp) = resolve_point(x, y, true)?;
                    dispatch(m, Some((h, lp)))?;
                    if let Some(up_msg) = button_down_to_up(msg) {
                        active_down = Some((h, up_msg, lp));
                    } else if active_down.is_some_and(|(_, up_msg, _)| msg == up_msg) {
                        active_down = None;
                    }
                }
                Msg::Wheel { x, y, .. } => {
                    let (h, lp) = resolve_point(x, y, false)?;
                    dispatch(m, Some((h, lp)))?;
                }
                _ => dispatch(m, None)?,
            }
        }
        Ok(())
    })();
    if res.is_err()
        && let Some((h_down, up_msg, start_lp)) = active_down.take()
    {
        compensate_up(h_down, up_msg, start_lp);
    }
    res
}

fn input(r: &Record, swapped: bool) -> Option<INPUT> {
    Some(match *r {
        Record::Mouse { dx, dy, data, flags } => INPUT {
            r#type: INPUT_MOUSE,
            Anonymous: INPUT_0 {
                mi: MOUSEINPUT {
                    dx,
                    dy,
                    mouseData: data as u32,
                    dwFlags: MOUSE_EVENT_FLAGS(if swapped { keys::swap_buttons(flags) } else { flags }),
                    time: 0,
                    dwExtraInfo: EXTRA_INFO,
                },
            },
        },
        Record::Key { vk, scan, flags } => INPUT {
            r#type: INPUT_KEYBOARD,
            Anonymous: INPUT_0 {
                ki: KEYBDINPUT {
                    wVk: VIRTUAL_KEY(vk),
                    wScan: scan,
                    dwFlags: KEYBD_EVENT_FLAGS(flags),
                    time: 0,
                    dwExtraInfo: EXTRA_INFO,
                },
            },
        },
        Record::Sleep { .. } => return None,
    })
}

fn is_release_only(records: &[Record]) -> bool {
    !records.is_empty()
        && records.iter().all(|r| match *r {
            Record::Key { flags, .. } => flags & keys::KEYEVENTF_KEYUP != 0,
            Record::Mouse { flags, .. } => {
                const UP: u32 = 0x04 | 0x10 | 0x40;
                flags != 0 && (flags & !UP) == 0
            }
            Record::Sleep { .. } => false,
        })
}

fn is_drag_sequence(events: &[PlannedEvent]) -> bool {
    let mut saw_down = false;
    let mut saw_move_after_down = false;
    for e in events {
        match e {
            PlannedEvent::MouseDown { .. } => saw_down = true,
            PlannedEvent::MouseMove { .. } if saw_down => saw_move_after_down = true,
            PlannedEvent::MouseUp { .. } if saw_move_after_down => return true,
            _ => {}
        }
    }
    false
}

/// Unconditional release path (1:1 with macOS #699 `Executor.releaseAll`):
/// never gated by `desktop_guard` or `RunInterrupt` so held keys/buttons are
/// always released on stop or focus shift.
pub(super) fn send_release_raw(records: &[Record], swapped: bool) -> usize {
    let inputs: Vec<INPUT> = records.iter().filter_map(|r| input(r, swapped)).collect();
    if inputs.is_empty() {
        return records.len();
    }
    // SAFETY: a slice of fully initialized INPUT records.
    unsafe { SendInput(&inputs, size_of::<INPUT>() as i32) as usize }
}

pub(super) fn send_raw(records: &[Record], swapped: bool) -> usize {
    let inputs: Vec<INPUT> = records.iter().filter_map(|r| input(r, swapped)).collect();
    if inputs.is_empty() {
        return records.len();
    }
    if super::interrupt::check().is_err() {
        return 0;
    }
    // SAFETY: a slice of fully initialized INPUT records.
    unsafe { SendInput(&inputs, size_of::<INPUT>() as i32) as usize }
}

/// The virtual screen and the foreground thread's keyboard layout.
fn screen_and_layout() -> (keys::VirtualScreen, HKL) {
    // SAFETY: system metrics and the foreground thread's layout are plain reads.
    unsafe {
        let screen = [
            GetSystemMetrics(SM_XVIRTUALSCREEN),
            GetSystemMetrics(SM_YVIRTUALSCREEN),
            GetSystemMetrics(SM_CXVIRTUALSCREEN),
            GetSystemMetrics(SM_CYVIRTUALSCREEN),
        ];
        let thread = GetWindowThreadProcessId(GetForegroundWindow(), None);
        (screen, GetKeyboardLayout(thread))
    }
}

fn layout_fn(layout: HKL) -> impl Fn(char) -> Option<i16> {
    move |c| {
        let mut units = [0u16; 2];
        // SAFETY: VkKeyScanExW is a pure lookup in the layout.
        (c.encode_utf16(&mut units).len() == 1).then(|| unsafe { VkKeyScanExW(units[0], layout) })
    }
}

fn scan_fn(layout: HKL) -> impl Fn(u16) -> u16 {
    move |vk| {
        // SAFETY: pure virtual-key to hardware scan-code translation (`CAP-PRIM-04`).
        let mut code = unsafe { MapVirtualKeyExW(u32::from(vk), MAPVK_VK_TO_VSC, Some(layout)) };
        if code == 0 {
            code = unsafe { MapVirtualKeyW(u32::from(vk), MAPVK_VK_TO_VSC) };
        }
        let scan = (code & 0xFF) as u16;
        if scan != 0 { scan } else { keys::set1_fallback_scan(vk) }
    }
}

fn diag_log_dir() -> Option<std::path::PathBuf> {
    if let Some(local_app_data) = std::env::var_os("LOCALAPPDATA") {
        let service_logs = std::path::PathBuf::from(local_app_data)
            .join("StarDive")
            .join("Service")
            .join(".stardive")
            .join("logs");
        if service_logs.is_dir() {
            return Some(service_logs);
        }
    }
    if let Some(profile) = std::env::var_os("USERPROFILE") {
        let legacy_logs = std::path::PathBuf::from(profile).join(".stardive").join("logs");
        if legacy_logs.is_dir() {
            return Some(legacy_logs);
        }
    }
    None
}

/// Emit a secret/PII-free structured diagnostic line (`CAP-PRIM-04`) to stderr and,
/// when StarDive's desktop log directory exists (`%LOCALAPPDATA%\StarDive\Service\.stardive\logs`,
/// falling back to `%USERPROFILE%\.stardive\logs`), best-effort append it to a dedicated
/// size-capped `desktop-input.log` (avoiding sharing contention with `desktop-bridge.log`).
pub(super) fn record_diag_line(line: &str) {
    static DIAG_LOG_LOCK: Mutex<()> = Mutex::new(());
    let clean = line.replace(['\r', '\n'], " ");
    eprintln!("{clean}");
    let Some(dir) = diag_log_dir() else {
        return;
    };
    let _guard = DIAG_LOG_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let log = dir.join("desktop-input.log");
    if let Ok(meta) = std::fs::metadata(&log)
        && meta.len() > 262_144
    {
        let backup = dir.join("desktop-input.1.log");
        let _ = std::fs::remove_file(&backup);
        let _ = std::fs::rename(&log, &backup);
    }
    if let Ok(mut file) = std::fs::OpenOptions::new().create(true).append(true).open(&log) {
        let _ = writeln!(file, "{clean}");
    }
}

struct Physical(DPI_AWARENESS_CONTEXT);
impl Physical {
    fn enter() -> Result<Self, String> {
        // SAFETY: the previous context is restored on every return path.
        let old = unsafe { SetThreadDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2) };
        if old.0.is_null() {
            return Err("event_creation_failed: dpi".into());
        }
        Ok(Self(old))
    }
}
impl Drop for Physical {
    fn drop(&mut self) {
        // SAFETY: a non-null previous context on the same input thread.
        unsafe {
            let _ = SetThreadDpiAwarenessContext(self.0);
        }
    }
}

type BgReleaseEntry = (PlannedEvent, TargetBinding, Option<isize>);
type BgReleasePlan = (Vec<String>, Vec<BgReleaseEntry>);

fn physical_cursor() -> Result<POINT, String> {
    let mut point = POINT::default();
    // SAFETY: writable local buffer.
    unsafe { GetPhysicalCursorPos(&mut point) }.map_err(err("physical cursor"))?;
    Ok(point)
}

fn has_held_mouse_button(held: &Held) -> bool {
    use freefall_client_core::lines::Button;
    held.has_button(Button::Left) || held.has_button(Button::Right) || held.has_button(Button::Middle)
}

fn drive_pointer_geometry(
    events: &[PlannedEvent],
    start_cursor: POINT,
    initially_down: bool,
) -> (Vec<POINT>, Vec<(POINT, POINT)>) {
    let mut points = Vec::new();
    let mut segments = Vec::new();
    let mut cur = start_cursor;
    let mut button_down = initially_down;
    for e in events {
        match e {
            PlannedEvent::MouseMove { x, y } => {
                let next = POINT {
                    x: x.floor() as i32,
                    y: y.floor() as i32,
                };
                if button_down {
                    if points.is_empty() {
                        points.push(cur);
                    }
                    segments.push((cur, next));
                }
                points.push(next);
                cur = next;
            }
            PlannedEvent::MouseDown { .. } => {
                points.push(cur);
                button_down = true;
            }
            PlannedEvent::MouseUp { .. } => {
                points.push(cur);
                button_down = false;
            }
            PlannedEvent::Scroll { .. } => {
                points.push(cur);
            }
            _ => {}
        }
    }
    (points, segments)
}

fn hit_at(point: POINT, target: Option<TargetBinding>, display_spec: Option<&str>) -> Result<HWND, String> {
    // SAFETY: the hit handle is queried, never retained as authority.
    let h = unsafe { WindowFromPhysicalPoint(point) };
    if h.0.is_null() {
        return Err("off_target_window: hit".into());
    }
    if let Some(t) = target {
        if !owned_by(h, t) {
            return Err("off_target_window: hit".into());
        }
        return Ok(h);
    }
    if scoped_for(h, Some(point), display_spec) {
        return Ok(h);
    }
    if is_own_window_on_display(h, Some(point), display_spec) {
        return Err(freefall_client_core::backend::OFF_TARGET_OWN_FLOATING_WINDOW.into());
    }
    Err("off_target_window: hit".into())
}

fn require_drive_on_target(
    events: &[PlannedEvent],
    cursor: (f64, f64),
    on_target: &dyn Fn(f64, f64) -> Result<(), String>,
    keys_on_target: bool,
) -> Result<(), String> {
    let pointer_err = std::cell::RefCell::new(None::<String>);
    let check = |x: f64, y: f64| match on_target(x, y) {
        Ok(()) => true,
        Err(e) => {
            *pointer_err.borrow_mut() = Some(e);
            false
        }
    };
    match keys::require_on_target(events, cursor, &check, keys_on_target) {
        Ok(()) => Ok(()),
        Err(err) => Err(pointer_err.into_inner().unwrap_or(err)),
    }
}

// Split at each down, including the second half of double click. Return the
// precise accepted prefix so keys::drive can release even a partial drag.
fn guarded_send(
    records: &[Record],
    mut post: impl FnMut(&[Record]) -> usize,
    mut check: impl FnMut() -> Result<(), String>,
    reason: &mut Option<String>,
) -> usize {
    let mut start = 0;
    for (i, r) in records.iter().enumerate() {
        const BUTTON_DOWN: u32 = 0x02 | 0x08 | 0x20; // left, right, middle
        if !matches!(r, Record::Mouse { flags, .. } if flags & BUTTON_DOWN != 0) {
            continue;
        }
        if i > start {
            let sent = post(&records[start..i]);
            if sent != i - start {
                return start + sent;
            }
        }
        if let Err(e) = check() {
            *reason = Some(e);
            return i;
        }
        start = i;
    }
    start + post(&records[start..])
}

/// Wait briefly while an exempted global shortcut (`LeftShift+Z` / `LeftShift+X`)
/// holds its prefix/release grace window so toggling mute never aborts an active step
/// with `user_modifier_held` (1:1 with macOS `muteModifierHoldActive`).
fn wait_exempt_shortcut_grace() -> Result<(), String> {
    let cap = Duration::from_millis(crate::voice_shortcut::DRIVE_EXEMPT_TRIGGER_CAP_MS + 50);
    let start = Instant::now();
    while crate::voice_shortcut::exempt_modifier_held() && start.elapsed() < cap {
        super::interrupt::check()?;
        super::interrupt::pause(Duration::from_millis(10));
    }
    Ok(())
}

impl WinInput {
    pub fn desktop() -> Self {
        Self {
            desktop: true,
            ..Self::default()
        }
    }

    pub fn with_display(display: Option<String>) -> Self {
        Self {
            display_filter: DisplayFilter::Explicit(display),
            ..Self::default()
        }
    }

    pub fn desktop_with_display(display: Option<String>) -> Self {
        Self {
            desktop: true,
            display_filter: DisplayFilter::Explicit(display),
            ..Self::default()
        }
    }

    fn drive(&mut self, events: &[PlannedEvent], target: Option<TargetBinding>) -> Result<&'static str, String> {
        self.drive_type_verified = false;
        self.quit_outcome = None;
        self.posted_at = None;
        self.posted_via = None;
        let display_spec = self.display_filter.resolve();
        let spec = display_spec.as_deref();
        let has_non_release = events.iter().any(|e| {
            !matches!(
                e,
                PlannedEvent::KeyUp { .. } | PlannedEvent::MouseUp { .. } | PlannedEvent::Sleep { .. }
            )
        });
        if has_non_release {
            super::desktop_guard::require_dispatch()?;
            wait_exempt_shortcut_grace()?;
            // SAFETY: GetAsyncKeyState only reads key state.
            keys::modifier_guard(
                &|vk| unsafe { GetAsyncKeyState(vk as i32) } < 0,
                &keys::held_vks(&self.held),
            )?;
        }
        let _physical = Physical::enter()?;
        let _ = monitor::motion_epoch().ok_or("mode_unavailable: stopped")?;
        let cursor = physical_cursor()?;
        let (pt_points, pt_segments) = drive_pointer_geometry(events, cursor, has_held_mouse_button(&self.held));
        let mut pass_through = if has_non_release {
            Some(monitor::OwnOverlayPassThroughGuard::acquire_for_points(
                &pt_points,
                &pt_segments,
                25,
            )?)
        } else {
            // Release-only commands (`release mouse`) must never abort and leave held OS
            // mouse buttons stuck down if overlay pass-through cannot be acquired.
            monitor::OwnOverlayPassThroughGuard::acquire_for_points(&pt_points, &pt_segments, 25).ok()
        };
        let mut at = cursor;
        let mut down = None;
        for e in events {
            match e {
                PlannedEvent::MouseMove { x, y } => {
                    at = POINT {
                        x: x.floor() as i32,
                        y: y.floor() as i32,
                    }
                }
                PlannedEvent::MouseDown { .. } if down.is_none() => down = Some((at, hit_at(at, target, spec)?)),
                _ => {}
            }
        }
        // Bound target mode keeps both pointer and keys on the bound app;
        // full-screen single-screen Drive enforces own-UI and shared-display
        // isolation on both pointer and keyboard while allowing same-display
        // IME/popup windows (1:1 with macOS `acceptsSharedDisplayKey`).
        let has_key_event = events
            .iter()
            .any(|e| matches!(e, PlannedEvent::KeyDown { .. } | PlannedEvent::Unicode { .. }));
        // SAFETY: plain foreground query.
        let front = if has_key_event {
            let (h, retried) = resolve_foreground_for_keys(
                super::desktop_guard::DISPATCH_TRANSIENT_FOCUS_RETRY_WINDOW,
                super::desktop_guard::DISPATCH_TRANSIENT_FOCUS_POLL_STEP,
                || unsafe { GetForegroundWindow() },
                |h| !h.0.is_null() && probe::pid_of(*h) != 0,
                super::interrupt::token_stopped,
                Instant::now,
                std::thread::sleep,
            );
            if retried && !h.0.is_null() {
                super::desktop_guard::require_dispatch()?;
            }
            h
        } else {
            unsafe { GetForegroundWindow() }
        };
        let on_target = |x: f64, y: f64| {
            hit_at(
                POINT {
                    x: x.floor() as i32,
                    y: y.floor() as i32,
                },
                target,
                spec,
            )
            .map(|_| ())
        };
        require_drive_on_target(
            events,
            (cursor.x as f64, cursor.y as f64),
            &on_target,
            target.map_or_else(|| in_scope_for(front, spec), |t| owned_by(front, t)),
        )?;
        // #632: refuse split close chords (e.g. `hold alt` then `press f4`) and
        // snapshot foreground HWND/owner PID/start_time before Alt+F4 so we can
        // verify whether the window/app actually closed or stayed open (e.g. Save dialog).
        let detected_close = drive_readback::windows_close_chord(events, &self.held.names());
        if detected_close.is_some() && !self.held.is_empty() {
            let _ = self.release_all();
            return Err("bad_command: use a single close chord".into());
        }
        let quit_target = if detected_close == Some(CloseChord::Quit) {
            // SAFETY: plain read-only foreground query.
            let front_hwnd = unsafe { GetForegroundWindow() };
            let (pid, _) = probe::owner_of(front_hwnd);
            if front_hwnd.is_invalid() || pid == 0 || pid == std::process::id() {
                return Err("stale_target".into());
            }
            let Some(start_time) = probe::start_time(pid) else {
                return Err("stale_target".into());
            };
            // Snapshot all pre-existing top-level HWNDs of `pid` (including minimized or
            // hidden sibling windows) so restoring a sibling window after Alt+F4 is never
            // misclassified as a newly opened confirmation modal (`dialog_shown`).
            let mut pre_existing_windows = probe::all_owned_hwnds(pid);
            pre_existing_windows.insert(front_hwnd.0 as isize);
            Some((front_hwnd, pid, start_time, pre_existing_windows))
        } else {
            None
        };
        // #721: bounded pre-type UIA focused-field snapshot (never touches passwords).
        let drive_text_check = if self.held.is_empty()
            && let Some(typed) = drive_readback::typed_text_from_events(events)
        {
            // SAFETY: plain foreground query.
            let front_hwnd = unsafe { GetForegroundWindow() };
            let (pid, _) = probe::owner_of(front_hwnd);
            super::review::drive_focused_text_snapshot(pid).map(|snap| (typed, snap))
        } else {
            None
        };
        #[cfg(test)]
        if let (Some((_, h)), Ok(pid)) = (down, std::env::var("STARDIVE_TEST_PID")) {
            assert_eq!(probe::pid_of(h).to_string(), pid);
        }
        let (screen, front_layout) = screen_and_layout();
        let layout = self.held_layout.for_batch(front_layout);
        // Checked again before each typed character after the first (#939
        // review): Esc, a takeover, or a non-exempt held modifier stops the line within one pause.
        let user_input = monitor::user_input_count;
        // SAFETY: GetAsyncKeyState only reads key state.
        let modifiers = |held: &Held| {
            wait_exempt_shortcut_grace()?;
            keys::modifier_guard(&|vk| unsafe { GetAsyncKeyState(vk as i32) } < 0, &keys::held_vks(held))
        };
        // SAFETY: a plain read.
        let front = || unsafe { GetForegroundWindow() }.0 as isize;
        let on_target = |w: isize| {
            target.map_or_else(
                || in_scope_for(HWND(w as *mut _), spec),
                |t| owned_by(HWND(w as *mut _), t),
            )
        };
        let mut watch =
            keys::TypingWatch::with_window_lock(&user_input, &modifiers, &front, &on_target, target.is_some());
        let mut refused = None;
        let mut dispatch_err = None;
        let check = || {
            let (point, expected) = down.ok_or("bad_command: no click point")?;
            super::interrupt::check()?;
            if screen_and_layout().0 != screen {
                return Err("stale_target".into());
            }
            let current = hit_at(point, target, spec)?;
            if target.is_some() && current != expected {
                return Err("off_target_window: changed".into());
            }
            Ok(())
        };
        // A partial send can need a second call to release the same button.
        self.swapped = keys::swap_for_batch(&self.held, events, self.swapped, || {
            // SAFETY: a plain system metric read.
            unsafe { GetSystemMetrics(SM_SWAPBUTTON) != 0 }
        });
        // Record the exact pre-dispatch instant only once Windows actually accepts
        // at least one non-release record (`sent > 0`), so blocked/UIPI SendInput(0)
        // never masquerades as posted input for post-action verification.
        // For drags, update `drop_posted_at` when the final mouse-up completes
        // (matching macOS `Executor.swift` postAll `droppedAt`).
        let is_drag = is_drag_sequence(events);
        let mut first_posted_at: Option<Instant> = None;
        let mut drop_posted_at: Option<Instant> = None;
        let mut any_mouse_posted = false;
        let mut key_stats = keys::KeyboardDispatchStats::default();
        let driven = keys::drive_checked_with_scan(
            events,
            screen,
            &layout_fn(layout),
            &scan_fn(layout),
            &mut self.held,
            &mut |batch| {
                guarded_send(
                    batch,
                    |records| {
                        if is_release_only(records) {
                            let sent = super::interrupt::send(records, self.swapped, send_release_raw);
                            if sent > 0
                                && records[..sent.min(records.len())]
                                    .iter()
                                    .any(|r| matches!(r, Record::Mouse { .. }))
                            {
                                any_mouse_posted = true;
                            }
                            if is_drag
                                && sent > 0
                                && first_posted_at.is_some()
                                && records.iter().any(
                                    |r| matches!(r, Record::Mouse { flags, .. } if flags & (0x04 | 0x10 | 0x40) != 0),
                                )
                            {
                                drop_posted_at = Some(Instant::now());
                            }
                            return sent;
                        }
                        if let Err(err) = super::desktop_guard::require_dispatch() {
                            if dispatch_err.is_none() {
                                dispatch_err = Some(err);
                            }
                            return 0;
                        }
                        let pre = Instant::now();
                        let sent = super::interrupt::send(records, self.swapped, send_raw);
                        if sent > 0 {
                            key_stats.record(&records[..sent.min(records.len())]);
                            if records[..sent.min(records.len())]
                                .iter()
                                .any(|r| matches!(r, Record::Mouse { .. }))
                            {
                                any_mouse_posted = true;
                            }
                            if first_posted_at.is_none() {
                                first_posted_at = Some(pre);
                            }
                        }
                        if is_drag
                            && sent > 0
                            && records
                                .iter()
                                .any(|r| matches!(r, Record::Mouse { flags, .. } if flags & (0x04 | 0x10 | 0x40) != 0))
                        {
                            drop_posted_at = Some(Instant::now());
                        }
                        sent
                    },
                    check,
                    &mut refused,
                )
            },
            &mut |ms| super::interrupt::pause(Duration::from_millis(ms)),
            &mut |ms, held| {
                super::interrupt::pause(Duration::from_millis(ms));
                super::interrupt::check()?;
                watch.check(held)
            },
            &super::interrupt::check,
        );
        if any_mouse_posted && let Some(guard) = pass_through.as_mut() {
            guard.mark_posted();
        }
        drop(pass_through);
        if key_stats.vk_count > 0 || key_stats.unicode_count > 0 {
            // SAFETY: read-only foreground window class name for sanitized diagnostics (`CAP-PRIM-04`).
            let fg_class = probe::class_name(unsafe { GetForegroundWindow() });
            record_diag_line(&keys::format_keyboard_diag(key_stats, &fg_class));
        }
        self.posted_at = if driven.is_ok() {
            drop_posted_at.or(first_posted_at)
        } else {
            first_posted_at
        };
        if self.posted_at.is_some() {
            self.posted_via = Some("hid-events");
        }
        self.held_layout.after_batch(&self.held, layout);
        if let Some(reason) = refused.or(dispatch_err) {
            return Err(reason);
        }
        driven?;
        if let Some((front_hwnd, pid, start_time, pre_existing_windows)) = quit_target {
            let quit_user_input = monitor::user_input_count();
            let outcome = settle_quit_outcome(
                drive_readback::QUIT_SETTLE_TIMEOUT,
                drive_readback::QUIT_MODAL_EARLY_DETECT,
                drive_readback::QUIT_POLL_STEP,
                || monitor::user_input_count() != quit_user_input,
                || {
                    // SAFETY: plain read-only HWND/process liveness checks.
                    probe::start_time(pid) != Some(start_time)
                        || unsafe { !IsWindow(Some(front_hwnd)).as_bool() || !IsWindowVisible(front_hwnd).as_bool() }
                },
                || {
                    // SAFETY: plain read-only foreground check for a newly shown visible
                    // non-cloaked non-toolwindow same-PID confirmation modal inside the
                    // shared display while the original window stays open and visible.
                    let now_front = unsafe { GetForegroundWindow() };
                    let now_raw = now_front.0 as isize;
                    if now_front.is_invalid() || now_front == front_hwnd {
                        return false;
                    }
                    let owner_pid = probe::owner_of(now_front).0;
                    let in_scope = target.map_or_else(
                        || in_scope_for(now_front, spec),
                        |t| owned_by(now_front, t) && in_scope_for(now_front, spec),
                    );
                    let modal_candidate = in_scope && probe::is_visible_modal_candidate(now_front);
                    let class = probe::class_name(now_front);
                    is_newly_shown_same_pid_modal(
                        now_raw,
                        front_hwnd.0 as isize,
                        owner_pid,
                        pid,
                        &pre_existing_windows,
                        modal_candidate,
                        &class,
                    )
                },
                Instant::now,
                super::interrupt::pause,
                super::interrupt::check,
            )?;
            self.quit_outcome = Some(outcome);
            return Ok("hid-events");
        }
        if let Some((typed, snapshot)) = drive_text_check {
            self.drive_type_verified = super::review::verify_drive_type_readback(&typed, snapshot);
        }
        Ok("hid-events")
    }
}

impl Input for WinInput {
    fn supports_open_app(&self) -> bool {
        self.desktop || std::env::var("STARDIVE_DESKTOP_UI").as_deref() == Ok("1")
    }

    fn open_app(&mut self, name: &str) -> Result<(), String> {
        self.posted_at = None;
        self.posted_via = None;
        self.quit_outcome = None;
        self.opened_bundle = None;
        self.activated = None;
        let started = Instant::now();
        let display_spec = self.display_filter.resolve();
        let outcome = super::launch::activate(
            name,
            self.supports_open_app(),
            display_spec.as_deref(),
            self.last_opened_exe.as_deref(),
        )?;
        self.activated = outcome.activation;
        self.opened_bundle = outcome.opened_bundle;
        self.apply_last_browser_update(outcome.last_browser_update);
        self.posted_at = Some(started);
        self.posted_via = Some(match outcome.kind {
            super::launch::OpenKind::App => "workspace:app",
            super::launch::OpenKind::Url => "workspace:url",
            super::launch::OpenKind::Draft => "workspace:draft",
            super::launch::OpenKind::Folder => "workspace:folder",
        });
        Ok(())
    }

    fn open_state(&self) -> &'static str {
        self.activated.as_ref().map_or("unknown", |a| a.state())
    }

    fn set_task_id(&mut self, task_id: Option<&str>) {
        let next = task_id.map(str::to_owned);
        if self.active_task_id != next {
            self.active_task_id = next;
            self.last_opened_exe = None;
        }
    }

    fn screen_background(&self) -> bool {
        true
    }

    fn name(&self) -> &'static str {
        "win32"
    }

    fn post(
        &mut self,
        events: &[PlannedEvent],
        mode: Mode,
        target: Option<TargetBinding>,
    ) -> Result<&'static str, String> {
        self.posted_at = None;
        self.posted_via = None;
        self.quit_outcome = None;
        if let (Mode::Background, Some(target)) = (mode, target) {
            let display_spec = self.display_filter.resolve();
            let res = background(
                events,
                target,
                None,
                display_spec.as_deref(),
                &mut self.posted_at,
                &mut self.posted_via,
            )?;
            self.record_background_target(target.pid);
            self.note_bg_held(events, target, None);
            return Ok(res);
        }
        match mode {
            Mode::Background => {
                let display_spec = self.display_filter.resolve();
                let Some(spec) = display_spec.as_deref() else {
                    return Err("no_target_app".into());
                };
                let previous = self.clicked.take();
                let mut at: Option<(f64, f64)> = None;
                let mut first_point: Option<(f64, f64, bool)> = None;
                for e in events {
                    match e {
                        PlannedEvent::MouseMove { x, y } => at = Some((*x, *y)),
                        PlannedEvent::MouseDown { .. } | PlannedEvent::MouseUp { .. } => {
                            if let Some((x, y)) = at {
                                first_point = Some((x, y, false));
                            }
                            break;
                        }
                        PlannedEvent::Scroll { .. } => {
                            if let Some((x, y)) = at {
                                first_point = Some((x, y, true));
                            }
                            break;
                        }
                        PlannedEvent::Sleep { .. } => {}
                        _ => break,
                    }
                }
                let (binding, clicked_hwnd, is_wheel, routed_release) = match first_point {
                    Some((x, y, wheel)) => {
                        let point = POINT {
                            x: x.floor() as i32,
                            y: y.floor() as i32,
                        };
                        // SAFETY: hit test only. background rechecks scope and owner before posting.
                        let h = unsafe { WindowFromPoint(point) };
                        if !scoped_for(h, Some(point), Some(spec)) {
                            return Err("off_target_window".into());
                        }
                        let (pid, owner_hwnd) = probe::owner_of(h);
                        let path = probe::image_path(pid).ok_or("off_target_window")?;
                        if winlist::refusal(&path).is_some() {
                            return Err("off_target_window".into());
                        }
                        let start_time = probe::start_time(pid).ok_or("off_target_window")?;
                        (TargetBinding { pid, start_time }, Some(owner_hwnd), wheel, false)
                    }
                    None => {
                        if let Some((b, hwnd)) = self.bg_target_for_key_up(events) {
                            (b, hwnd, false, true)
                        } else {
                            let (b, id) = previous.ok_or("off_target_window")?;
                            (b, Some(id), false, false)
                        }
                    }
                };
                let result = background(
                    events,
                    binding,
                    clicked_hwnd,
                    Some(spec),
                    &mut self.posted_at,
                    &mut self.posted_via,
                )?;
                self.note_bg_held(events, binding, clicked_hwnd);
                if routed_release {
                    self.clicked = previous;
                } else if !is_wheel && let Some(id) = clicked_hwnd {
                    self.clicked = Some((binding, id));
                }
                self.record_background_target(binding.pid);
                Ok(result)
            }
            Mode::Drive => self.drive(events, target),
        }
    }

    fn held(&self) -> Vec<String> {
        let mut names = self.held.names();
        for name in self.bg_held.names() {
            if !names.contains(&name) {
                names.push(name);
            }
        }
        names
    }

    fn release_all(&mut self) -> Result<Vec<String>, String> {
        self.release_with(keys::release_records_with_scan)
    }

    fn let_go(&mut self) -> Result<Vec<String>, String> {
        self.release_with(keys::let_go_records_with_scan)
    }

    fn take_posted_at(&mut self) -> Option<Instant> {
        self.posted_at.take()
    }

    fn take_posted_via(&mut self) -> Option<&'static str> {
        self.posted_via.take()
    }

    fn take_opened_bundle(&mut self) -> Option<String> {
        self.opened_bundle.take()
    }

    fn take_drive_type_verified(&mut self) -> bool {
        std::mem::take(&mut self.drive_type_verified)
    }

    fn take_quit_outcome(&mut self) -> Option<&'static str> {
        self.quit_outcome.take()
    }

    fn last_background_target(&self) -> Option<(String, String)> {
        self.last_bg_target.clone()
    }

    fn hits_blocking_own_window(&self, events: &[PlannedEvent]) -> bool {
        let Ok(cursor) = physical_cursor() else {
            return false;
        };
        let (points, segments) = drive_pointer_geometry(events, cursor, has_held_mouse_button(&self.held));
        if points.is_empty() && segments.is_empty() {
            return false;
        }
        let display_spec = self.display_filter.resolve();
        let spec = display_spec.as_deref();
        if let Some(spec) = spec
            && points
                .iter()
                .any(|&p| selected_monitor_for(HWND::default(), Some(p), Some(spec)).is_none())
        {
            return false;
        }
        if monitor::hits_blocking_own_overlay(&points, &segments) {
            return true;
        }
        use windows::Win32::UI::WindowsAndMessaging::{GA_ROOT, GetAncestor};
        for &pt in &points {
            // SAFETY: read-only window hit-test and root-ancestor query.
            let h = unsafe { WindowFromPhysicalPoint(pt) };
            if h.0.is_null() {
                continue;
            }
            let root = unsafe { GetAncestor(h, GA_ROOT) };
            if root.0.is_null() {
                continue;
            }
            if is_blocking_own_window_hit(
                is_own_window_hwnd(h),
                monitor::is_pass_through_overlay_hwnd(root.0 as isize),
            ) {
                return true;
            }
        }
        false
    }
}

type Records = fn(&Held, keys::VirtualScreen, &dyn Fn(char) -> Option<i16>, &dyn Fn(u16) -> u16) -> Vec<keys::Record>;

impl WinInput {
    fn apply_last_browser_update(&mut self, update: super::launch::LastBrowserUpdate) {
        match update {
            super::launch::LastBrowserUpdate::Keep => {}
            super::launch::LastBrowserUpdate::Set(path) => {
                // Only an active task remembers its last opened app (1:1 with macOS `taskOpens?.lastApp`).
                if self.active_task_id.is_some() {
                    self.last_opened_exe = Some(path);
                } else {
                    self.last_opened_exe = None;
                }
            }
            super::launch::LastBrowserUpdate::Clear => self.last_opened_exe = None,
        }
    }

    fn record_background_target(&mut self, pid: u32) {
        self.last_bg_target = probe::image_path(pid).and_then(|path| {
            let file = std::path::Path::new(&path).file_name()?.to_string_lossy().into_owned();
            if file.is_empty() {
                return None;
            }
            let stem = std::path::Path::new(&file)
                .file_stem()
                .map(|s| s.to_string_lossy().into_owned())
                .unwrap_or_default();
            Some((file, stem))
        });
    }

    fn note_bg_held(&mut self, events: &[PlannedEvent], target: TargetBinding, clicked: Option<isize>) {
        // Only standalone single-event hold/release batches mutate held modifier state
        // (matching `background::messages_with`); balanced multi-event `press` chords
        // (e.g. `press shift+a` on another window or `press option+a`) must not overwrite
        // or wipe an active standalone held modifier.
        match events {
            [e @ PlannedEvent::KeyDown { key }] => {
                let canon = freefall_client_core::plan::canonical_plan_key(key);
                self.bg_held.apply(e);
                if let Some(entry) = self.bg_key_targets.iter_mut().find(|(k, _, _)| k == &canon) {
                    entry.1 = target;
                    entry.2 = clicked;
                } else {
                    self.bg_key_targets.push((canon, target, clicked));
                }
            }
            [e @ PlannedEvent::KeyUp { key }] => {
                let canon = freefall_client_core::plan::canonical_plan_key(key);
                self.bg_held.apply(e);
                self.bg_key_targets.retain(|(k, _, _)| k != &canon);
            }
            _ => {}
        }
    }

    fn bg_target_for_key_up(&self, events: &[PlannedEvent]) -> Option<(TargetBinding, Option<isize>)> {
        let [PlannedEvent::KeyUp { key }] = events else {
            return None;
        };
        let canon = freefall_client_core::plan::canonical_plan_key(key);
        self.bg_key_targets
            .iter()
            .rev()
            .find(|(k, _, _)| k == &canon)
            .map(|&(_, target, hwnd)| (target, hwnd))
    }

    fn drain_bg_release_plan(&mut self) -> BgReleasePlan {
        if self.bg_held.is_empty() {
            self.bg_key_targets.clear();
            return (Vec::new(), Vec::new());
        }
        let names = self.bg_held.names();
        let mut plan = Vec::with_capacity(self.bg_key_targets.len());
        while let Some((key, target, clicked)) = self.bg_key_targets.pop() {
            plan.push((PlannedEvent::KeyUp { key }, target, clicked));
        }
        self.bg_held.clear();
        (names, plan)
    }

    fn release_bg_held(&mut self) -> Vec<String> {
        let (names, plan) = self.drain_bg_release_plan();
        if plan.is_empty() {
            return names;
        }
        let display_spec = self.display_filter.resolve();
        let mut at = None;
        let mut via = None;
        for (up, target, clicked) in &plan {
            let _ = background(
                std::slice::from_ref(up),
                *target,
                *clicked,
                display_spec.as_deref(),
                &mut at,
                &mut via,
            );
        }
        names
    }

    fn release_with(&mut self, records_for: Records) -> Result<Vec<String>, String> {
        self.quit_outcome = None;
        if super::interrupt::token_stopped() {
            // The independent release path owns the accepted records.
            let mut names = self.held.names();
            for n in self.bg_held.names() {
                if !names.contains(&n) {
                    names.push(n);
                }
            }
            self.held.clear();
            self.bg_held.clear();
            self.bg_key_targets.clear();
            self.held_layout = Default::default();
            self.clicked = None;
            self.last_bg_target = None;
            return Ok(names);
        }
        let bg_released = self.release_bg_held();
        if self.held.is_empty() {
            return Ok(bg_released);
        }
        let mut names = self.held.names();
        let held_mouse = has_held_mouse_button(&self.held);
        let let_go_pts: Vec<POINT> = if held_mouse {
            let mut pts = Vec::new();
            if let Ok(_phys) = Physical::enter()
                && let Ok(cur) = physical_cursor()
            {
                pts.push(cur);
            }
            for ev in self.held.let_go_events() {
                if let PlannedEvent::MouseMove { x, y } = ev {
                    pts.push(POINT {
                        x: x.floor() as i32,
                        y: y.floor() as i32,
                    });
                }
            }
            pts
        } else {
            Vec::new()
        };
        let (screen, front_layout) = screen_and_layout();
        let layout = self.held_layout.for_release(front_layout);
        let records = records_for(&self.held, screen, &layout_fn(layout), &scan_fn(layout));
        // Forget them either way: retrying a blocked release would only repeat.
        self.held.clear();
        // Best-effort pass-through so releasing a held mouse button (`release all` / `let_go`)
        // under Island or Corner Answer reaches the underlying window without blocking release.
        let mut release_pass_through = if !let_go_pts.is_empty() {
            monitor::OwnOverlayPassThroughGuard::acquire_for_points(&let_go_pts, &[], 25).ok()
        } else {
            None
        };
        // Release unconditionally (1:1 with macOS #699 Executor.releaseAll):
        // never block key-up/button-up on desktop_guard.
        let sent = super::interrupt::send(&records, self.swapped, send_release_raw);
        if sent > 0
            && records[..sent.min(records.len())]
                .iter()
                .any(|r| matches!(r, Record::Mouse { .. }))
            && let Some(guard) = release_pass_through.as_mut()
        {
            guard.mark_posted();
        }
        drop(release_pass_through);
        if sent < records.len() {
            if super::interrupt::token_stopped() {
                for n in bg_released {
                    if !names.contains(&n) {
                        names.push(n);
                    }
                }
                return Ok(names);
            }
            return Err(format!(
                "post_permission_denied: Windows blocked releasing {}",
                names.join(", ")
            ));
        }
        for n in bg_released {
            if !names.contains(&n) {
                names.push(n);
            }
        }
        Ok(names)
    }
}

/// Pure classifier deciding whether a foreground HWND observed during quit
/// settle is a **newly shown** visible same-PID confirmation modal inside the
/// shared display (excluding pre-existing sibling windows, off-display windows,
/// and auxiliary IME tool overlays).
fn is_newly_shown_same_pid_modal(
    now_front: isize,
    front_hwnd: isize,
    owner_pid: u32,
    target_pid: u32,
    pre_existing_visible: &std::collections::HashSet<isize>,
    in_scope: bool,
    class_name: &str,
) -> bool {
    now_front != 0
        && now_front != front_hwnd
        && owner_pid == target_pid
        && !pre_existing_visible.contains(&now_front)
        && in_scope
        && !winlist::IME_TOOL_OVERLAY_CLASSES.contains(&class_name)
}

/// Poll after a foreground Drive quit chord (`Alt+F4`) to distinguish:
/// - `"exited"`: target process exited or original window closed/hid;
/// - `"dialog_shown"`: a new visible same-PID confirmation modal took foreground
///   focus while the original window remains open and visible;
/// - `Err("stale_context: ...")`: user input arrived during settle;
/// - `Err("effect_unknown")`: settle deadline elapsed with neither exit nor modal.
#[allow(clippy::too_many_arguments)]
fn settle_quit_outcome(
    timeout: Duration,
    modal_early_detect: Duration,
    poll_step: Duration,
    mut user_input_changed: impl FnMut() -> bool,
    mut is_closed: impl FnMut() -> bool,
    mut is_same_pid_modal_visible: impl FnMut() -> bool,
    mut now: impl FnMut() -> Instant,
    mut sleep: impl FnMut(Duration),
    mut check_interrupt: impl FnMut() -> Result<(), String>,
) -> Result<&'static str, String> {
    let started = now();
    let deadline = started + timeout;
    let mut modal_hits = 0usize;
    loop {
        if user_input_changed() {
            return Err("stale_context: user input during quit settle".into());
        }
        if is_closed() {
            return Ok("exited");
        }
        let elapsed = now().saturating_duration_since(started);
        if elapsed >= modal_early_detect {
            if is_same_pid_modal_visible() {
                modal_hits += 1;
                if modal_hits >= 2 {
                    // Re-check closure to avoid misclassifying a close-to-sibling race as a modal.
                    return Ok(if is_closed() { "exited" } else { "dialog_shown" });
                }
            } else {
                modal_hits = 0;
            }
        }
        if now() >= deadline {
            return Err("effect_unknown".into());
        }
        sleep(poll_step);
        check_interrupt()?;
    }
}

#[cfg(test)]
mod motion_tests {
    use super::*;

    #[test]
    fn drive_pointer_geometry_covers_clicks_crossings_split_drags_and_release() {
        use freefall_client_core::lines::Button;

        let start = POINT { x: 200, y: 40 };

        // Regular click
        let click = [
            PlannedEvent::MouseMove { x: 600.0, y: 40.0 },
            PlannedEvent::MouseDown { button: Button::Left },
            PlannedEvent::MouseUp { button: Button::Left },
        ];
        let (pts, segs) = drive_pointer_geometry(&click, start, false);
        assert!(pts.contains(&POINT { x: 600, y: 40 }));
        assert!(segs.is_empty());

        // 2-point drag crossing an overlay between endpoints
        let drag = [
            PlannedEvent::MouseMove { x: 200.0, y: 40.0 },
            PlannedEvent::MouseDown { button: Button::Left },
            PlannedEvent::MouseMove { x: 950.0, y: 40.0 },
            PlannedEvent::MouseUp { button: Button::Left },
        ];
        let (_, drag_segs) = drive_pointer_geometry(&drag, start, false);
        assert_eq!(drag_segs, vec![(POINT { x: 200, y: 40 }, POINT { x: 950, y: 40 })]);

        // Split drag: `hold mouse` already active, then `move 950 40` crosses overlay
        let split_move = [PlannedEvent::MouseMove { x: 950.0, y: 40.0 }];
        let (split_pts, split_segs) = drive_pointer_geometry(&split_move, start, true);
        assert_eq!(split_pts, vec![POINT { x: 200, y: 40 }, POINT { x: 950, y: 40 }]);
        assert_eq!(split_segs, vec![(POINT { x: 200, y: 40 }, POINT { x: 950, y: 40 })]);

        // Standalone `release mouse` captures current cursor
        let release = [PlannedEvent::MouseUp { button: Button::Left }];
        let (rel_pts, rel_segs) = drive_pointer_geometry(&release, POINT { x: 600, y: 40 }, true);
        assert_eq!(rel_pts, vec![POINT { x: 600, y: 40 }]);
        assert!(rel_segs.is_empty());
    }

    #[test]
    fn task_scoped_last_opened_exe_survives_release_and_let_go_until_task_changes() {
        let mut input = WinInput {
            active_task_id: Some("t1".into()),
            last_opened_exe: Some(r"C:\Program Files\SampleBrowser\sbrowser.exe".into()),
            ..WinInput::default()
        };
        // Mid-task `release_all` and recoverable `let_go` preserve the current task's opened browser.
        assert_eq!(input.release_all(), Ok(Vec::new()));
        assert_eq!(input.let_go(), Ok(Vec::new()));
        assert_eq!(
            input.last_opened_exe.as_deref(),
            Some(r"C:\Program Files\SampleBrowser\sbrowser.exe")
        );
        // Task end / task switch via `set_task_id` clears `last_opened_exe` (1:1 with macOS `activeTaskID`).
        input.set_task_id(None);
        assert_eq!(input.last_opened_exe, None);
    }

    #[test]
    fn is_drag_sequence_distinguishes_drags_from_clicks() {
        use freefall_client_core::lines::Button;
        assert!(!is_drag_sequence(&[
            PlannedEvent::MouseMove { x: 10.0, y: 10.0 },
            PlannedEvent::MouseDown { button: Button::Left },
            PlannedEvent::MouseUp { button: Button::Left },
        ]));
        assert!(is_drag_sequence(&[
            PlannedEvent::MouseMove { x: 10.0, y: 10.0 },
            PlannedEvent::MouseDown { button: Button::Left },
            PlannedEvent::Sleep { ms: 50 },
            PlannedEvent::MouseMove { x: 50.0, y: 10.0 },
            PlannedEvent::MouseUp { button: Button::Left },
        ]));
    }

    #[test]
    fn bg_held_tracks_per_key_targets_across_clicks_and_scrolls_on_other_windows() {
        use freefall_client_core::lines::Button;
        let win_a = TargetBinding {
            pid: 100,
            start_time: 1,
        };
        let win_b = TargetBinding {
            pid: 200,
            start_time: 2,
        };
        let mut input = WinInput::default();

        // Hold shift on Window A.
        input.note_bg_held(&[PlannedEvent::KeyDown { key: "shift".into() }], win_a, Some(101));

        // Click and scroll on Window B must NOT overwrite shift's target Window A.
        input.note_bg_held(
            &[
                PlannedEvent::MouseMove { x: 10.0, y: 20.0 },
                PlannedEvent::MouseDown { button: Button::Left },
                PlannedEvent::MouseUp { button: Button::Left },
            ],
            win_b,
            Some(202),
        );
        input.note_bg_held(
            &[
                PlannedEvent::MouseMove { x: 10.0, y: 20.0 },
                PlannedEvent::Scroll { dx: 0, dy: -3 },
            ],
            win_b,
            Some(202),
        );
        assert_eq!(
            input.bg_target_for_key_up(&[PlannedEvent::KeyUp { key: "shift".into() }]),
            Some((win_a, Some(101)))
        );

        // Hold control on Window B: shift stays on Window A, control targets Window B.
        input.note_bg_held(&[PlannedEvent::KeyDown { key: "control".into() }], win_b, Some(202));
        assert_eq!(
            input.bg_target_for_key_up(&[PlannedEvent::KeyUp { key: "shift".into() }]),
            Some((win_a, Some(101)))
        );
        assert_eq!(
            input.bg_target_for_key_up(&[PlannedEvent::KeyUp { key: "control".into() }]),
            Some((win_b, Some(202)))
        );

        // Balanced multi-event `press shift+a` on Window B must NOT wipe or overwrite
        // the standalone held `shift` tracked on Window A.
        input.note_bg_held(
            &[
                PlannedEvent::KeyDown { key: "shift".into() },
                PlannedEvent::KeyDown { key: "a".into() },
                PlannedEvent::KeyUp { key: "a".into() },
                PlannedEvent::KeyUp { key: "shift".into() },
            ],
            win_b,
            Some(202),
        );
        assert_eq!(
            input.bg_target_for_key_up(&[PlannedEvent::KeyUp { key: "shift".into() }]),
            Some((win_a, Some(101)))
        );

        // Release-all plan releases in LIFO order to each key's original window.
        let (names, plan) = input.drain_bg_release_plan();
        assert_eq!(names, vec!["shift", "control"]);
        assert_eq!(
            plan,
            vec![
                (PlannedEvent::KeyUp { key: "control".into() }, win_b, Some(202)),
                (PlannedEvent::KeyUp { key: "shift".into() }, win_a, Some(101)),
            ]
        );
        assert!(input.held().is_empty());
        assert_eq!(
            input.bg_target_for_key_up(&[PlannedEvent::KeyUp { key: "shift".into() }]),
            None
        );
    }

    #[test]
    fn background_drag_prevalidates_points_and_compensates_button_up_on_mid_drag_failure() {
        let drag_msgs = vec![
            Msg::Mouse {
                msg: background::WM_LBUTTONDOWN,
                x: 10.0,
                y: 10.0,
                wparam: background::MK_LBUTTON,
            },
            Msg::Sleep { ms: 17 },
            Msg::Mouse {
                msg: background::WM_MOUSEMOVE,
                x: 50.0,
                y: 50.0,
                wparam: background::MK_LBUTTON,
            },
            Msg::Sleep { ms: 8 },
            Msg::Mouse {
                msg: background::WM_LBUTTONUP,
                x: 100.0,
                y: 100.0,
                wparam: 0,
            },
        ];

        // 1. Pre-validation rejects an out-of-target drop point BEFORE posting WM_LBUTTONDOWN.
        let mut posted = Vec::new();
        let mut compensated = Vec::new();
        let pre_err = run_background_msgs(
            &drag_msgs,
            |x, _y, _| {
                if x >= 90.0 {
                    Err("off_target_window".into())
                } else {
                    Ok((11isize, x as isize))
                }
            },
            || Ok(()),
            |m, _| {
                posted.push(m.clone());
                Ok(())
            },
            |h, up, lp| compensated.push((h, up, lp)),
        );
        assert_eq!(pre_err.unwrap_err(), "off_target_window");
        assert!(
            posted.is_empty(),
            "pre-validation must block before posting WM_LBUTTONDOWN"
        );
        assert!(compensated.is_empty());

        // 2. Mid-drag window miss after WM_LBUTTONDOWN posts compensating WM_LBUTTONUP to h_down.
        let mut calls = 0usize;
        let mut posted_mid = Vec::new();
        let mut compensated_mid = Vec::new();
        let mid_err = run_background_msgs(
            &drag_msgs,
            |x, _y, _| {
                calls += 1;
                // First 3 calls are pre-validation (all OK); 4th is LBUTTONDOWN (OK); 5th is MOUSEMOVE (fails!).
                if calls == 5 {
                    Err("off_target_window".into())
                } else {
                    Ok((42isize, x as isize))
                }
            },
            || Ok(()),
            |m, _| {
                posted_mid.push(m.clone());
                Ok(())
            },
            |h, up, lp| compensated_mid.push((h, up, lp)),
        );
        assert_eq!(mid_err.unwrap_err(), "off_target_window");
        assert_eq!(
            posted_mid.len(),
            2,
            "only LBUTTONDOWN and Sleep ran before MOUSEMOVE failed"
        );
        assert_eq!(compensated_mid, vec![(42isize, background::WM_LBUTTONUP, 10isize)]);

        // 3. Mid-drag interrupt after WM_LBUTTONDOWN also posts compensating WM_LBUTTONUP.
        let mut ticks = 0usize;
        let mut compensated_int = Vec::new();
        let int_err = run_background_msgs(
            &drag_msgs,
            |x, _y, _| Ok((77isize, x as isize)),
            || {
                ticks += 1;
                if ticks == 3 {
                    Err("stale_context: user input during quit settle".into())
                } else {
                    Ok(())
                }
            },
            |_, _| Ok(()),
            |h, up, lp| compensated_int.push((h, up, lp)),
        );
        assert_eq!(int_err.unwrap_err(), "stale_context: user input during quit settle");
        assert_eq!(compensated_int, vec![(77isize, background::WM_LBUTTONUP, 10isize)]);

        // 4. Complete drag clears active_down on WM_LBUTTONUP and posts NO extra compensating release.
        let mut compensated_ok = Vec::new();
        run_background_msgs(
            &drag_msgs,
            |x, _y, _| Ok((77isize, x as isize)),
            || Ok(()),
            |_, _| Ok(()),
            |h, up, lp| compensated_ok.push((h, up, lp)),
        )
        .unwrap();
        assert!(compensated_ok.is_empty());
    }

    #[test]
    fn release_only_classifier_only_matches_pure_key_and_button_ups() {
        assert!(!is_release_only(&[]));
        assert!(is_release_only(&[
            Record::Key {
                vk: 0x10,
                scan: 0,
                flags: keys::KEYEVENTF_KEYUP,
            },
            Record::Mouse {
                dx: 0,
                dy: 0,
                data: 0,
                flags: 0x04,
            },
        ]));
        assert!(!is_release_only(&[Record::Key {
            vk: 0x41,
            scan: 0,
            flags: 0,
        }]));
        assert!(!is_release_only(&[Record::Mouse {
            dx: 0,
            dy: 0,
            data: 0,
            flags: 0x02,
        }]));
        assert!(!is_release_only(&[Record::Mouse {
            dx: 10,
            dy: 10,
            data: 0,
            flags: 0x04 | keys::MOUSEEVENTF_MOVE,
        }]));
    }

    #[test]
    fn each_press_is_checked_after_the_move_and_before_any_down() {
        use std::cell::Cell;
        let mouse = |flags| Record::Mouse {
            dx: 0,
            dy: 0,
            data: 0,
            flags,
        };
        let records = [mouse(1), mouse(2), mouse(4), mouse(2), mouse(4)];
        for (fail, expected) in [(1, 1), (2, 3), (3, 5)] {
            let posted = Cell::new(0);
            let mut calls = 0;
            let mut refusal = None;
            let sent = guarded_send(
                &records,
                |batch| {
                    posted.set(posted.get() + batch.len());
                    batch.len()
                },
                || {
                    calls += 1;
                    assert_eq!(posted.get(), 2 * calls - 1);
                    if calls == fail {
                        Err("off_target_window: changed".into())
                    } else {
                        Ok(())
                    }
                },
                &mut refusal,
            );
            assert_eq!((sent, posted.get()), (expected, expected));
            assert_eq!(refusal.is_some(), fail <= 2);
        }
        assert_eq!(guarded_send(&records, |_| 1, || Ok(()), &mut None), 2);
        assert_eq!(
            guarded_send(&records[4..], |r| r.len(), || panic!("release"), &mut None),
            1
        );
        assert_eq!(guarded_send(&records, |_| 0, || panic!("failed move"), &mut None), 0);
    }

    #[test]
    #[ignore = "interactive, requires the opt-in foreground FocusLab test fixture"]
    fn physical_fixture() {
        use freefall_client_core::lines::Button;
        use windows::Win32::UI::WindowsAndMessaging::GetWindowRect;
        let _com = super::super::init().unwrap();
        let pid = std::env::var("STARDIVE_TEST_PID").unwrap().parse::<u32>().unwrap();
        let _monitor = monitor::Monitor::start().unwrap();
        // SAFETY: read only handles and rectangle, never choose another window.
        let front = unsafe { GetForegroundWindow() };
        let window = if let Ok(id) = std::env::var("STARDIVE_TEST_BEHIND") {
            assert_eq!(probe::class_name(front), "FocusLab");
            assert_ne!(probe::pid_of(front), pid);
            HWND(id.parse::<isize>().unwrap() as *mut _)
        } else {
            front
        };
        assert_eq!(probe::pid_of(window), pid);
        assert_eq!(probe::class_name(window), "FocusLab");
        assert!(probe::image_path(pid).unwrap().ends_with(r"\FocusLab.exe"));
        let mut r = Default::default();
        // SAFETY: valid local rect.
        unsafe { GetWindowRect(window, &mut r) }.unwrap();
        let point = POINT {
            x: (r.left + r.right) / 2,
            y: (r.top + r.bottom) / 2,
        };
        let mut input = WinInput::default();
        let display = input.display_filter.resolve();
        let spec = display.as_deref();
        let h = hit_at(point, None, spec).unwrap();
        if std::env::var_os("STARDIVE_TEST_OCCLUDED").is_some() {
            assert_eq!(probe::pid_of(h), probe::pid_of(front));
            assert_ne!(probe::pid_of(h), pid);
            let binding = TargetBinding {
                pid,
                start_time: probe::start_time(pid).unwrap(),
            };
            assert_eq!(hit_at(point, Some(binding), spec), Err("off_target_window: hit".into()));
            return;
        }
        assert_eq!(probe::pid_of(h), pid);
        let pressed = [
            PlannedEvent::MouseMove {
                x: point.x as f64 + 0.5,
                y: point.y as f64 + 0.5,
            },
            PlannedEvent::MouseDown { button: Button::Left },
            PlannedEvent::MouseUp { button: Button::Left },
        ];
        let binding = TargetBinding {
            pid,
            start_time: probe::start_time(pid).unwrap(),
        };
        assert_eq!(hit_at(point, Some(binding), spec).unwrap(), h);
        assert!(hit_at(point, Some(TargetBinding { pid, start_time: 0 }), spec).is_err());
        let result = input.drive(&pressed, None);
        // Full-screen Drive always dispatches the physical click even on disabled controls (1:1 with macOS).
        assert_eq!(result, Ok("hid-events"));
        let actual = physical_cursor().unwrap();
        assert_eq!((actual.x, actual.y), (point.x, point.y));
    }

    #[test]
    fn last_opened_exe_is_scoped_to_active_task_and_survives_mid_task_let_go() {
        use crate::win::launch::LastBrowserUpdate;

        let mut input = WinInput::default();
        // Direct command outside any active task must not retain `last_opened_exe`.
        input.apply_last_browser_update(LastBrowserUpdate::Set(r"C:\Program Files\Browser\browser.exe".into()));
        assert_eq!(input.last_opened_exe, None);

        // Entering an active task allows remembering the opened browser.
        input.set_task_id(Some("t1"));
        input.apply_last_browser_update(LastBrowserUpdate::Set(r"C:\Program Files\Browser\browser.exe".into()));
        assert_eq!(
            input.last_opened_exe.as_deref(),
            Some(r"C:\Program Files\Browser\browser.exe")
        );

        // Mid-task recoverable error / confirmation pause (`let_go`) must preserve `last_opened_exe`.
        let _ = input.let_go();
        assert_eq!(
            input.last_opened_exe.as_deref(),
            Some(r"C:\Program Files\Browser\browser.exe")
        );

        // Repeated identical `set_task_id("t1")` preserves state; switching task or ending clears it.
        input.set_task_id(Some("t1"));
        assert_eq!(
            input.last_opened_exe.as_deref(),
            Some(r"C:\Program Files\Browser\browser.exe")
        );
        input.set_task_id(Some("t2"));
        assert_eq!(input.last_opened_exe, None);
        input.apply_last_browser_update(LastBrowserUpdate::Set(r"C:\Program Files\Browser\browser.exe".into()));
        input.set_task_id(None);
        assert_eq!(input.last_opened_exe, None);
    }

    #[test]
    fn transient_null_foreground_for_keys_recovers_within_15ms_budget() {
        use std::cell::Cell;

        let base = Instant::now();
        let clock = Cell::new(base);
        let mut sleeps = Vec::new();
        let (hwnd, retried) = resolve_foreground_for_keys(
            super::super::desktop_guard::DISPATCH_TRANSIENT_FOCUS_RETRY_WINDOW,
            super::super::desktop_guard::DISPATCH_TRANSIENT_FOCUS_POLL_STEP,
            || {
                if clock.get().saturating_duration_since(base) >= Duration::from_millis(10) {
                    42isize
                } else {
                    0isize
                }
            },
            |&h| h != 0,
            || false,
            || clock.get(),
            |d| {
                sleeps.push(d);
                clock.set(clock.get() + d);
            },
        );
        assert_eq!((hwnd, retried), (42isize, true));
        assert_eq!(sleeps, vec![Duration::from_millis(5), Duration::from_millis(5)]);
    }

    #[test]
    fn persistent_null_foreground_for_keys_fails_after_15ms_budget() {
        use std::cell::Cell;

        let base = Instant::now();
        let clock = Cell::new(base);
        let mut sleeps = Vec::new();
        let (hwnd, retried) = resolve_foreground_for_keys(
            super::super::desktop_guard::DISPATCH_TRANSIENT_FOCUS_RETRY_WINDOW,
            super::super::desktop_guard::DISPATCH_TRANSIENT_FOCUS_POLL_STEP,
            || 0isize,
            |&h| h != 0,
            || false,
            || clock.get(),
            |d| {
                sleeps.push(d);
                clock.set(clock.get() + d);
            },
        );
        assert_eq!((hwnd, retried), (0isize, true));
        assert_eq!(
            sleeps,
            vec![
                Duration::from_millis(5),
                Duration::from_millis(5),
                Duration::from_millis(5),
            ]
        );
    }

    #[test]
    fn non_null_foreground_for_keys_never_retries_or_sleeps() {
        let mut sleeps = 0usize;
        let (hwnd, retried) = resolve_foreground_for_keys(
            super::super::desktop_guard::DISPATCH_TRANSIENT_FOCUS_RETRY_WINDOW,
            super::super::desktop_guard::DISPATCH_TRANSIENT_FOCUS_POLL_STEP,
            || 99isize,
            |&h| h != 0,
            || false,
            Instant::now,
            |_| sleeps += 1,
        );
        assert_eq!((hwnd, retried), (99isize, false));
        assert_eq!(sleeps, 0);
    }

    #[test]
    fn transient_null_foreground_for_keys_aborts_when_token_stopped() {
        let mut sleeps = 0usize;
        let (hwnd, retried) = resolve_foreground_for_keys(
            super::super::desktop_guard::DISPATCH_TRANSIENT_FOCUS_RETRY_WINDOW,
            super::super::desktop_guard::DISPATCH_TRANSIENT_FOCUS_POLL_STEP,
            || 0isize,
            |&h| h != 0,
            || true,
            Instant::now,
            |_| sleeps += 1,
        );
        assert_eq!((hwnd, retried), (0isize, false));
        assert_eq!(sleeps, 0);
    }

    #[test]
    fn is_own_window_pid_matches_self_and_stardive_desktop_exe() {
        assert!(!is_own_window_pid(0, 1234, None));
        assert!(is_own_window_pid(1234, 1234, None));
        assert!(is_own_window_pid(1234, 1234, Some(r"C:\Windows\notepad.exe")));
        assert!(is_own_window_pid(
            5678,
            1234,
            Some(r"C:\Program Files\StarDive\StarDiveDesktop.exe")
        ));
        assert!(is_own_window_pid(5678, 1234, Some(r"D:\app\stardivedesktop.exe")));
        assert!(!is_own_window_pid(5678, 1234, Some(r"C:\fake\notstardivedesktop.exe")));
        assert!(!is_own_window_pid(5678, 1234, Some(r"C:\Windows\notepad.exe")));
        assert!(!is_own_window_pid(5678, 1234, None));
    }

    #[test]
    fn require_drive_on_target_preserves_own_floating_window_for_pointer_and_keeps_keyboard_plain() {
        use freefall_client_core::backend::OFF_TARGET_OWN_FLOATING_WINDOW;
        use freefall_client_core::lines::Button;

        let hit_own = |_x: f64, _y: f64| Err(OFF_TARGET_OWN_FLOATING_WINDOW.into());
        let hit_plain = |_x: f64, _y: f64| Err("off_target_window: hit".into());

        // Move hitting own window preserves OFF_TARGET_OWN_FLOATING_WINDOW.
        let move_ev = [PlannedEvent::MouseMove { x: 100.0, y: 20.0 }];
        assert_eq!(
            require_drive_on_target(&move_ev, (0.0, 0.0), &hit_own, true),
            Err(OFF_TARGET_OWN_FLOATING_WINDOW.into())
        );

        // Scroll hitting own window preserves OFF_TARGET_OWN_FLOATING_WINDOW.
        let scroll_ev = [PlannedEvent::Scroll { dx: 0, dy: -3 }];
        assert_eq!(
            require_drive_on_target(&scroll_ev, (100.0, 20.0), &hit_own, true),
            Err(OFF_TARGET_OWN_FLOATING_WINDOW.into())
        );

        // Drag whose start is valid and drop endpoint hits own window preserves sentinel.
        let drag_ev = [
            PlannedEvent::MouseMove { x: 50.0, y: 50.0 },
            PlannedEvent::MouseDown { button: Button::Left },
            PlannedEvent::MouseMove { x: 200.0, y: 20.0 },
            PlannedEvent::MouseUp { button: Button::Left },
        ];
        let drop_hits_own = |x: f64, y: f64| {
            if (x - 200.0).abs() < 1.0 && (y - 20.0).abs() < 1.0 {
                Err(OFF_TARGET_OWN_FLOATING_WINDOW.into())
            } else {
                Ok(())
            }
        };
        assert_eq!(
            require_drive_on_target(&drag_ev, (0.0, 0.0), &drop_hits_own, true),
            Err(OFF_TARGET_OWN_FLOATING_WINDOW.into())
        );

        // Unshared display hit stays plain off_target_window: hit (never own_floating_window).
        assert_eq!(
            require_drive_on_target(&move_ev, (0.0, 0.0), &hit_plain, true),
            Err("off_target_window: hit".into())
        );

        // Keyboard out-of-scope refusal never inherits own_floating_window.
        let key_ev = [PlannedEvent::KeyDown { key: "a".into() }];
        assert_eq!(
            require_drive_on_target(&key_ev, (0.0, 0.0), &hit_own, false),
            Err("off_target_window: the foreground window is outside the shared screen".into())
        );
    }

    #[test]
    fn blocking_own_window_hit_exempts_registered_pass_through_overlays() {
        // Third-party window: never blocking own window.
        assert!(!is_blocking_own_window_hit(false, false));
        assert!(!is_blocking_own_window_hit(false, true));
        // Registered non-dragging floating Island/Answer: NOT blocking (click-through stays active).
        assert!(!is_blocking_own_window_hit(true, true));
        // Non-pass-through StarDive window (Settings/History): blocking.
        assert!(is_blocking_own_window_hit(true, false));
    }

    #[test]
    fn settle_quit_outcome_reports_dialog_shown_on_visible_same_pid_modal() {
        use std::cell::Cell;
        let base = Instant::now();
        let elapsed_ms = Cell::new(0u64);
        let out = settle_quit_outcome(
            Duration::from_millis(4000),
            Duration::from_millis(120),
            Duration::from_millis(40),
            || false,
            || false,
            || elapsed_ms.get() >= 160,
            || base + Duration::from_millis(elapsed_ms.get()),
            |d| elapsed_ms.set(elapsed_ms.get() + d.as_millis() as u64),
            || Ok(()),
        );
        assert_eq!(out, Ok("dialog_shown"));
        assert_eq!(
            elapsed_ms.get(),
            200,
            "must require two consecutive modal polls before returning dialog_shown"
        );

        // Single-poll transient splash window must not falsely trigger dialog_shown.
        let flash_ms = Cell::new(0u64);
        let flash_out = settle_quit_outcome(
            Duration::from_millis(280),
            Duration::from_millis(120),
            Duration::from_millis(40),
            || false,
            || false,
            || flash_ms.get() == 160,
            || base + Duration::from_millis(flash_ms.get()),
            |d| flash_ms.set(flash_ms.get() + d.as_millis() as u64),
            || Ok(()),
        );
        assert_eq!(flash_out, Err("effect_unknown".into()));
    }

    #[test]
    fn settle_quit_outcome_prefers_exited_on_close_race_and_keeps_effect_unknown_on_timeout() {
        use std::cell::Cell;
        let base = Instant::now();
        let elapsed_ms = Cell::new(0u64);
        let closed_checks = Cell::new(0usize);
        let race = settle_quit_outcome(
            Duration::from_millis(4000),
            Duration::from_millis(120),
            Duration::from_millis(40),
            || false,
            || {
                let n = closed_checks.get() + 1;
                closed_checks.set(n);
                // First two polls after 120ms see window open, re-check on second modal hit sees it closed.
                elapsed_ms.get() >= 160 && n >= 6
            },
            || elapsed_ms.get() >= 120,
            || base + Duration::from_millis(elapsed_ms.get()),
            |d| elapsed_ms.set(elapsed_ms.get() + d.as_millis() as u64),
            || Ok(()),
        );
        assert_eq!(race, Ok("exited"));

        // Timeout with neither close nor modal must still fail with `effect_unknown`.
        let t_ms = Cell::new(0u64);
        let timeout_out = settle_quit_outcome(
            Duration::from_millis(120),
            Duration::from_millis(40),
            Duration::from_millis(40),
            || false,
            || false,
            || false,
            || base + Duration::from_millis(t_ms.get()),
            |d| t_ms.set(t_ms.get() + d.as_millis() as u64),
            || Ok(()),
        );
        assert_eq!(timeout_out, Err("effect_unknown".into()));

        // User input during quit settle must still abort with stale_context.
        let u_ms = Cell::new(0u64);
        let user_out = settle_quit_outcome(
            Duration::from_millis(400),
            Duration::from_millis(120),
            Duration::from_millis(40),
            || u_ms.get() >= 40,
            || false,
            || false,
            || base + Duration::from_millis(u_ms.get()),
            |d| u_ms.set(u_ms.get() + d.as_millis() as u64),
            || Ok(()),
        );
        assert_eq!(user_out, Err("stale_context: user input during quit settle".into()));
    }

    #[test]
    fn newly_shown_modal_classifier_rejects_preexisting_offdisplay_and_ime_windows() {
        let mut pre = std::collections::HashSet::new();
        pre.insert(100isize);
        pre.insert(200isize); // Pre-existing sibling window of the same PID.

        // Newly shown visible same-PID modal in shared display -> accepted.
        assert!(is_newly_shown_same_pid_modal(300, 100, 42, 42, &pre, true, "#32770"));
        // Pre-existing sibling window of the same PID -> rejected.
        assert!(!is_newly_shown_same_pid_modal(
            200,
            100,
            42,
            42,
            &pre,
            true,
            "Chrome_WidgetWin_1"
        ));
        // Off shared display -> rejected.
        assert!(!is_newly_shown_same_pid_modal(300, 100, 42, 42, &pre, false, "#32770"));
        // Auxiliary IME overlay -> rejected.
        assert!(!is_newly_shown_same_pid_modal(
            300,
            100,
            42,
            42,
            &pre,
            true,
            "MSCTFIME UI"
        ));
        // Different PID -> rejected.
        assert!(!is_newly_shown_same_pid_modal(300, 100, 99, 42, &pre, true, "#32770"));
    }
}
