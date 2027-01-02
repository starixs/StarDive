//! Process identity (OpenProcess plus GetProcessTimes) and the top-level
//! window list (EnumWindows, visible, not cloaked). The decisions are in
//! [`crate::winlist`]; this only reads the raw values.

use std::ffi::c_void;

use freefall_client_core::privacy::{ProcessProbe, TargetBinding, WindowInfo};
use freefall_client_core::protocol::Point;
use windows::Win32::Foundation::{CloseHandle, FILETIME, HANDLE, HWND, LPARAM, POINT, RECT, WAIT_TIMEOUT};
use windows::Win32::Graphics::Dwm::{DWMWA_CLOAKED, DWMWA_EXTENDED_FRAME_BOUNDS, DwmGetWindowAttribute};
use windows::Win32::System::Threading::{
    GetProcessTimes, OpenProcess, PROCESS_NAME_WIN32, PROCESS_QUERY_LIMITED_INFORMATION, PROCESS_SYNCHRONIZE,
    QueryFullProcessImageNameW, WaitForSingleObject,
};
use windows::Win32::UI::WindowsAndMessaging::{
    EnumChildWindows, EnumWindows, GA_ROOT, GWL_EXSTYLE, GetAncestor, GetClassNameW, GetCursorPos, GetForegroundWindow,
    GetWindowLongPtrW, GetWindowRect, GetWindowTextW, GetWindowThreadProcessId, IsIconic, IsWindowVisible,
    WS_EX_APPWINDOW, WS_EX_TOOLWINDOW, WindowFromPhysicalPoint,
};
use windows::core::{BOOL, PWSTR};

use crate::winlist::{self, RawWindow};

// The pure module's ex-style bits are the SDK's: checked when this compiles for Windows.
const _: () = {
    assert!(WS_EX_TOOLWINDOW.0 == winlist::WS_EX_TOOLWINDOW_BIT);
    assert!(WS_EX_APPWINDOW.0 == winlist::WS_EX_APPWINDOW_BIT);
};

struct Process(HANDLE);

impl Drop for Process {
    fn drop(&mut self) {
        // SAFETY: the handle came from OpenProcess and is closed once.
        unsafe {
            let _ = CloseHandle(self.0);
        }
    }
}

fn open(pid: u32) -> Option<Process> {
    if pid == 0 {
        return None;
    }
    // SAFETY: query access plus SYNCHRONIZE (to tell a live process from an
    // exited one); the handle is owned by Process.
    unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_SYNCHRONIZE, false, pid) }
        .ok()
        .map(Process)
}

pub(super) fn package_app_id(pid: u32) -> Option<String> {
    use windows::Win32::Storage::Packaging::Appx::GetApplicationUserModelId;
    let process = open(pid)?;
    let mut buf = [0u16; 256];
    let mut len = buf.len() as u32;
    // SAFETY: caller-owned writable buffer, length in UTF-16 units including the NUL.
    let status =
        unsafe { GetApplicationUserModelId(process.0, &mut len, Some(windows::core::PWSTR(buf.as_mut_ptr()))) };
    if status.is_err() || len < 2 || len as usize > buf.len() {
        return None;
    }
    String::from_utf16(&buf[..len as usize - 1]).ok()
}

/// The creation time of a running process (FILETIME ticks), None when the
/// pid is gone, has exited, or cannot be opened.
pub fn start_time(pid: u32) -> Option<u64> {
    let p = open(pid)?;
    // A process object outlives its process while anyone holds a handle.
    // Signalled means exited. (GetProcessTimes' exit time is undefined while
    // the process runs, so it cannot answer this.)
    // SAFETY: a zero timeout wait on a handle we own.
    if unsafe { WaitForSingleObject(p.0, 0) } != WAIT_TIMEOUT {
        return None;
    }
    let (mut created, mut exited, mut kernel, mut user) = (
        FILETIME::default(),
        FILETIME::default(),
        FILETIME::default(),
        FILETIME::default(),
    );
    // SAFETY: four valid out pointers for the duration of the call.
    unsafe { GetProcessTimes(p.0, &mut created, &mut exited, &mut kernel, &mut user) }.ok()?;
    let t = winlist::filetime(created.dwLowDateTime, created.dwHighDateTime);
    (t != 0).then_some(t)
}

/// [`start_time`] remembered per pid for one read (a tree has thousands of
/// nodes from a handful of processes).
pub fn memo_start_time() -> impl Fn(u32) -> Option<u64> {
    let seen = std::cell::RefCell::new(std::collections::HashMap::new());
    move |pid| *seen.borrow_mut().entry(pid).or_insert_with(|| start_time(pid))
}

/// Full image path of a process (for `--private NAME`).
pub fn image_path(pid: u32) -> Option<String> {
    let p = open(pid)?;
    let mut buf = vec![0u16; 1024];
    let mut len = buf.len() as u32;
    // SAFETY: buf holds len u16s; len is updated to the written length.
    unsafe { QueryFullProcessImageNameW(p.0, PROCESS_NAME_WIN32, PWSTR(buf.as_mut_ptr()), &mut len) }.ok()?;
    Some(String::from_utf16_lossy(&buf[..len as usize]))
}

pub fn hwnd(raw: isize) -> HWND {
    HWND(raw as *mut c_void)
}

pub fn pid_of(h: HWND) -> u32 {
    let mut pid = 0u32;
    // SAFETY: valid out pointer; an invalid hwnd yields pid 0.
    unsafe { GetWindowThreadProcessId(h, Some(&mut pid)) };
    pid
}

unsafe extern "system" fn collect(h: HWND, lparam: LPARAM) -> BOOL {
    // SAFETY: lparam is the &mut Vec<HWND> passed to EnumWindows or
    // EnumChildWindows below, alive for the call.
    let out = unsafe { &mut *(lparam.0 as *mut Vec<HWND>) };
    out.push(h);
    BOOL(1)
}

/// Every top-level window, topmost first.
pub fn raw_windows() -> Vec<RawWindow> {
    let mut hwnds: Vec<HWND> = Vec::new();
    // SAFETY: the callback only pushes into `hwnds`, which outlives the call.
    if unsafe { EnumWindows(Some(collect), LPARAM(&mut hwnds as *mut Vec<HWND> as isize)) }.is_err() {
        return Vec::new();
    }
    hwnds.into_iter().map(raw_window).collect()
}

/// Visible, non-minimized top-level windows, topmost first.
/// Fast-paths away hidden/minimized HWNDs before invoking DWM IPC (`DwmGetWindowAttribute`).
pub fn visible_raw_windows() -> Vec<RawWindow> {
    let mut hwnds: Vec<HWND> = Vec::new();
    // SAFETY: the callback only pushes into `hwnds`, which outlives the call.
    if unsafe { EnumWindows(Some(collect), LPARAM(&mut hwnds as *mut Vec<HWND> as isize)) }.is_err() {
        return Vec::new();
    }
    hwnds
        .into_iter()
        .filter(|&h| {
            // SAFETY: plain read-only HWND visibility/minimized checks before DWM IPC.
            unsafe { IsWindowVisible(h).as_bool() && !IsIconic(h).as_bool() }
        })
        .map(raw_window)
        .filter(|w| w.visible && !w.iconic)
        .collect()
}

pub fn class_name(h: HWND) -> String {
    let mut buf = [0u16; 256];
    // SAFETY: buf is a valid out buffer; a stale handle yields 0 characters.
    let n = unsafe { GetClassNameW(h, &mut buf) };
    String::from_utf16_lossy(&buf[..n.max(0) as usize])
}

/// A window's title (only read to list the windows `--private NAME`
/// considered when none matched).
pub fn title(raw: isize) -> String {
    let mut buf = [0u16; 256];
    // SAFETY: buf is a valid out buffer; a stale handle yields 0 characters.
    let n = unsafe { GetWindowTextW(hwnd(raw), &mut buf) };
    String::from_utf16_lossy(&buf[..n.max(0) as usize])
}

/// A Store app frame's child windows as (class, pid, hwnd); empty for any
/// other window (only the frame is ever re-attributed, see winlist::owner).
fn hosted(h: HWND, class: &str) -> Vec<(String, u32, isize)> {
    if class != winlist::FRAME_HOST_CLASS {
        return Vec::new();
    }
    let mut children: Vec<HWND> = Vec::new();
    // SAFETY: the callback only pushes into `children`, which outlives the call.
    let _ = unsafe { EnumChildWindows(Some(h), Some(collect), LPARAM(&mut children as *mut Vec<HWND> as isize)) };
    children
        .into_iter()
        .map(|c| (class_name(c), pid_of(c), c.0 as isize))
        .collect()
}

/// The app process a top-level window belongs to, and the window UI
/// Automation starts from (a Store app's CoreWindow, else the window).
pub fn owner_of(h: HWND) -> (u32, isize) {
    let class = class_name(h);
    let pid = pid_of(h);
    let raw = RawWindow {
        hwnd: h.0 as isize,
        pid,
        hosted: hosted(h, &class),
        frame_host: frame_host(pid, &class),
        class,
        ..Default::default()
    };
    winlist::owner(&raw)
}

/// The window's process is ApplicationFrameHost.exe; only asked for windows
/// of the Store frame class (an image path read per frame, not per window).
fn frame_host(pid: u32, class: &str) -> bool {
    class == winlist::FRAME_HOST_CLASS && image_path(pid).is_some_and(|p| winlist::is_frame_host_image(&p))
}

fn raw_window(h: HWND) -> RawWindow {
    // SAFETY: read-only queries on a window handle; a stale handle fails harmlessly.
    unsafe {
        let mut cloaked = 0u32;
        let cloaked =
            DwmGetWindowAttribute(h, DWMWA_CLOAKED, &mut cloaked as *mut u32 as *mut c_void, 4).is_ok() && cloaked != 0;
        let mut r = RECT::default();
        if DwmGetWindowAttribute(
            h,
            DWMWA_EXTENDED_FRAME_BOUNDS,
            &mut r as *mut RECT as *mut c_void,
            size_of::<RECT>() as u32,
        )
        .is_err()
        {
            let _ = GetWindowRect(h, &mut r);
        }
        let ex = GetWindowLongPtrW(h, GWL_EXSTYLE) as u32;
        let class = class_name(h);
        let pid = pid_of(h);
        RawWindow {
            hwnd: h.0 as isize,
            pid,
            hosted: hosted(h, &class),
            frame_host: frame_host(pid, &class),
            class,
            visible: IsWindowVisible(h).as_bool(),
            cloaked,
            iconic: IsIconic(h).as_bool(),
            tool: winlist::is_tool_ex_style(ex),
            bounds: [r.left, r.top, r.right, r.bottom],
        }
    }
}

/// Visible top-level windows with their app instance, topmost first.
pub fn windows() -> Vec<(isize, WindowInfo)> {
    winlist::window_infos(&raw_windows(), &start_time)
}

/// Foreground window's owning app instance (Store apps resolved via CoreWindow).
pub fn frontmost() -> Option<TargetBinding> {
    // SAFETY: plain read-only query of the current foreground HWND.
    let h = unsafe { GetForegroundWindow() };
    if h.0.is_null() {
        return None;
    }
    let (pid, _) = owner_of(h);
    let start_time = start_time(pid)?;
    Some(TargetBinding { pid, start_time })
}

/// Top-level window owner at global physical `(x, y)` (1:1 with macOS `clickProcess(at:)`).
/// Skips StarDive's own floating/transparent overlay windows so an island or CornerAnswer
/// surface never masquerades as the desktop target process.
pub fn process_at(x: i32, y: i32) -> Option<TargetBinding> {
    let self_pid = std::process::id();
    // SAFETY: plain read-only hit-test in physical desktop coordinates.
    let hit = unsafe { WindowFromPhysicalPoint(POINT { x, y }) };
    if !hit.0.is_null() {
        let root = unsafe { GetAncestor(hit, GA_ROOT) };
        let target = if root.0.is_null() { hit } else { root };
        let (pid, _) = owner_of(target);
        if pid != 0 && pid != self_pid {
            let start_time = start_time(pid)?;
            return Some(TargetBinding { pid, start_time });
        }
    }
    for w in raw_windows() {
        if !w.visible || w.cloaked || w.iconic || winlist::is_ime_tool_overlay(&w) {
            continue;
        }
        let [l, t, r, b] = w.bounds;
        if !(l..r).contains(&x) || !(t..b).contains(&y) {
            continue;
        }
        let (pid, _) = winlist::owner(&w);
        if pid == 0 || pid == self_pid {
            continue;
        }
        // Fail closed on the topmost non-self window under (x, y): never fall
        // through past an elevated/inaccessible window to a lower background app.
        return start_time(pid).map(|st| TargetBinding { pid, start_time: st });
    }
    None
}

// Top-level handles never leave this process. The Tauri island registers
// the exact handoff before activation and clears it after giving focus back.
static REPLY_EDITOR: std::sync::Mutex<Option<(isize, isize)>> = std::sync::Mutex::new(None);

pub fn set_reply_editor(editor: Option<HWND>) {
    if let Ok(mut slot) = REPLY_EDITOR.lock() {
        *slot = editor.and_then(|hwnd| {
            // SAFETY: read-only foreground query immediately before activation.
            let from = unsafe { GetForegroundWindow() };
            (!from.is_invalid()
                && !hwnd.is_invalid()
                && pid_of(hwnd) == std::process::id()
                && pid_of(from) != std::process::id())
            .then_some((hwnd.0 as isize, from.0 as isize))
        });
    }
}

/// The real process probe for the frame guard.
#[derive(Default)]
pub struct WinProbe {
    display_spec: Option<String>,
}

impl WinProbe {
    pub fn with_display(display_spec: Option<String>) -> Self {
        Self { display_spec }
    }
}

impl ProcessProbe for WinProbe {
    fn start_time(&self, pid: u32) -> Option<u64> {
        start_time(pid)
    }

    fn frontmost(&self) -> Option<Option<TargetBinding>> {
        if let Some(spec) = self.display_spec.as_deref() {
            // SAFETY: read-only foreground window monitor check for single-screen isolation.
            let on_shared = unsafe {
                let front = GetForegroundWindow();
                if front.is_invalid() {
                    false
                } else {
                    let root = GetAncestor(front, GA_ROOT);
                    let target_hwnd = if root.0.is_null() { front } else { root };
                    super::input::selected_monitor_for(target_hwnd, None, Some(spec)).is_some()
                }
            };
            if !on_shared {
                return Some(None);
            }
        }
        Some(frontmost())
    }

    fn editing_reply(&self, stamp: &[u8]) -> bool {
        let Some((editor, from)) = REPLY_EDITOR.lock().ok().and_then(|slot| *slot) else {
            return false;
        };
        // The first word of review::question_focus is the original top-level HWND.
        // SAFETY: the process, display and foreground are all checked locally.
        let front = unsafe { GetForegroundWindow() };
        front.0 as isize == editor
            && pid_of(front) == std::process::id()
            && stamp.starts_with(&from.to_le_bytes())
            && super::input::selected_monitor_for(front, None, self.display_spec.as_deref()).is_some()
    }

    fn question_focus_stamp(&self, target: TargetBinding) -> Option<Vec<u8>> {
        let spec = self.display_spec.as_ref().filter(|s| !s.trim().is_empty())?;
        super::review::question_focus(target, spec.clone())
    }

    fn process_at(&self, x: i32, y: i32) -> Option<Option<TargetBinding>> {
        if let Some(spec) = self.display_spec.as_deref()
            && super::input::selected_monitor_for(HWND::default(), Some(POINT { x, y }), Some(spec)).is_none()
        {
            return Some(None);
        }
        Some(process_at(x, y))
    }

    fn pointer(&self) -> Option<Point> {
        let mut pt = POINT::default();
        // SAFETY: plain read-only cursor position query.
        unsafe { GetCursorPos(&mut pt) }.ok()?;
        Some(Point {
            x: f64::from(pt.x),
            y: f64::from(pt.y),
        })
    }

    fn frontmost_bundle(&self, binding: TargetBinding) -> Option<String> {
        if start_time(binding.pid) != Some(binding.start_time) {
            return None;
        }
        if let Some(aumid) = package_app_id(binding.pid)
            && !aumid.trim().is_empty()
        {
            return Some(aumid);
        }
        image_path(binding.pid).and_then(|p| {
            std::path::Path::new(&p)
                .file_name()
                .and_then(|s| s.to_str())
                .map(|s| s.to_ascii_lowercase())
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_live_process_has_a_stable_start_time_and_an_exited_one_has_none() {
        let me = std::process::id();
        let t = start_time(me).expect("own start time");
        assert_eq!(start_time(me), Some(t), "the same instance answers the same time");
        assert!(image_path(me).unwrap().to_ascii_lowercase().ends_with(".exe"));

        let mut child = std::process::Command::new("cmd")
            .args(["/C", "exit 0"])
            .spawn()
            .unwrap();
        let pid = child.id();
        child.wait().unwrap();
        // `child` still holds its handle, so the pid cannot be reused yet:
        // the exited process must answer None anyway. (From public #75.)
        assert_eq!(start_time(pid), None);
        assert_eq!(start_time(0), None);
    }

    #[test]
    fn an_ordinary_window_is_its_own_owner() {
        for w in raw_windows()
            .into_iter()
            .filter(|w| w.class != winlist::FRAME_HOST_CLASS)
            .take(20)
        {
            assert_eq!(owner_of(hwnd(w.hwnd)), (w.pid, w.hwnd));
        }
    }

    #[test]
    fn visible_raw_windows_skips_hidden_and_minimized_windows() {
        let visible = visible_raw_windows();
        assert!(
            visible.iter().all(|w| w.visible && !w.iconic),
            "visible_raw_windows must only return visible, non-iconic windows"
        );
    }
}
