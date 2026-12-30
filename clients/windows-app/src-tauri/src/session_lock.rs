//! Windows session-lock (`WTS_SESSION_LOCK` / `WTS_CONSOLE_DISCONNECT`),
//! system-suspend (`WM_POWERBROADCAST` / `PBT_APMSUSPEND`), and display-off
//! (`GUID_CONSOLE_DISPLAY_STATE` / `PBT_POWERSETTINGCHANGE`, `#416`) listener.
//!
//! Automatically halts active live listening / microphone capture when the user
//! locks their screen, turns off the display, disconnects the console/RDP session,
//! or suspends the PC, preventing unintended background audio capture and quota consumption.

use std::sync::{
    Mutex, OnceLock,
    atomic::{AtomicBool, AtomicIsize, Ordering},
    mpsc::{self, Sender},
};
use std::thread::JoinHandle;

use windows::Win32::Foundation::{HINSTANCE, HWND, LPARAM, LRESULT, WPARAM};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::System::Power::{
    HPOWERNOTIFY, POWERBROADCAST_SETTING, RegisterPowerSettingNotification, UnregisterPowerSettingNotification,
};
use windows::Win32::System::RemoteDesktop::{
    NOTIFY_FOR_THIS_SESSION, WTSRegisterSessionNotification, WTSUnRegisterSessionNotification,
};
use windows::Win32::UI::WindowsAndMessaging::{
    CreateWindowExW, DEVICE_NOTIFY_WINDOW_HANDLE, DefWindowProcW, DestroyWindow, DispatchMessageW, GetMessageW, MSG,
    PBT_APMRESUMEAUTOMATIC, PBT_APMRESUMESUSPEND, PBT_APMSUSPEND, PBT_POWERSETTINGCHANGE, PostMessageW,
    PostQuitMessage, RegisterClassW, TranslateMessage, WINDOW_EX_STYLE, WM_CLOSE, WM_DESTROY, WM_POWERBROADCAST,
    WM_WTSSESSION_CHANGE, WNDCLASSW, WS_POPUP, WTS_CONSOLE_CONNECT, WTS_CONSOLE_DISCONNECT, WTS_REMOTE_CONNECT,
    WTS_REMOTE_DISCONNECT, WTS_SESSION_LOCK, WTS_SESSION_UNLOCK,
};
use windows::core::{GUID, w};

/// Standard Win32 `GUID_CONSOLE_DISPLAY_STATE` (`{6FE69556-704A-47A0-8F24-C28D936FDA47}`).
const GUID_CONSOLE_DISPLAY_STATE: GUID = GUID::from_u128(0x6fe69556_704a_47a0_8f24_c28d936fda47);

/// Symmetric OS screen/session availability transitions (`CAP-LIFE-01`, mirroring
/// macOS `ClientSession` `displayAsleep` / `screenLocked` / `sessionInactive`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum SystemAvailabilityEvent {
    /// Display turned off, system suspended, screen locked, or session disconnected.
    Unavailable(&'static str),
    /// Matching wake / display-on / unlock / session-reconnect event.
    Available(&'static str),
}

static WATCHER_TX: OnceLock<Sender<SystemAvailabilityEvent>> = OnceLock::new();
static WATCHER_HWND: AtomicIsize = AtomicIsize::new(0);
static DISPLAY_NOTIFY: AtomicIsize = AtomicIsize::new(0);
static WATCHER_STOPPING: AtomicBool = AtomicBool::new(false);
static WATCHER_THREADS: Mutex<Option<(JoinHandle<()>, JoinHandle<()>)>> = Mutex::new(None);

/// Classify a `PBT_POWERSETTINGCHANGE` payload (`#416` display-off / display-on).
/// `GUID_CONSOLE_DISPLAY_STATE` data values: `0` = Off, `1` = On, `2` = Dimmed.
pub(crate) fn classify_power_setting_event(setting: &GUID, data: &[u8]) -> Option<SystemAvailabilityEvent> {
    if *setting == GUID_CONSOLE_DISPLAY_STATE && data.len() >= 4 {
        let state = u32::from_le_bytes([data[0], data[1], data[2], data[3]]);
        return match state {
            0 => Some(SystemAvailabilityEvent::Unavailable("display_off")),
            1 | 2 => Some(SystemAvailabilityEvent::Available("display_on")),
            _ => None,
        };
    }
    None
}

/// Classify a `PBT_POWERSETTINGCHANGE` payload for display-off auto-pause.
#[cfg(test)]
pub(crate) fn classify_power_setting(setting: &GUID, data: &[u8]) -> Option<&'static str> {
    match classify_power_setting_event(setting, data) {
        Some(SystemAvailabilityEvent::Unavailable(reason)) => Some(reason),
        _ => None,
    }
}

/// Classify a Win32 session/power message into an availability transition.
pub(crate) fn classify_system_event(msg: u32, wparam: usize) -> Option<SystemAvailabilityEvent> {
    match msg {
        WM_WTSSESSION_CHANGE => match wparam as u32 {
            WTS_SESSION_LOCK => Some(SystemAvailabilityEvent::Unavailable("screen_lock")),
            WTS_SESSION_UNLOCK => Some(SystemAvailabilityEvent::Available("screen_unlock")),
            WTS_CONSOLE_DISCONNECT | WTS_REMOTE_DISCONNECT => {
                Some(SystemAvailabilityEvent::Unavailable("session_disconnect"))
            }
            WTS_CONSOLE_CONNECT | WTS_REMOTE_CONNECT => Some(SystemAvailabilityEvent::Available("session_connect")),
            _ => None,
        },
        WM_POWERBROADCAST => match wparam as u32 {
            PBT_APMSUSPEND => Some(SystemAvailabilityEvent::Unavailable("system_suspend")),
            PBT_APMRESUMEAUTOMATIC | PBT_APMRESUMESUSPEND => Some(SystemAvailabilityEvent::Available("system_resume")),
            _ => None,
        },
        _ => None,
    }
}

/// Classify a Win32 session/power message into a stop reason when the user
/// locks the screen, disconnects the session, or suspends the system.
#[cfg(test)]
pub(crate) fn should_stop_on_system_event(msg: u32, wparam: usize) -> Option<&'static str> {
    match classify_system_event(msg, wparam) {
        Some(SystemAvailabilityEvent::Unavailable(reason)) => Some(reason),
        _ => None,
    }
}

unsafe extern "system" fn wnd_proc(hwnd: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    let event = classify_system_event(msg, wparam.0).or_else(|| {
        if msg == WM_POWERBROADCAST && wparam.0 as u32 == PBT_POWERSETTINGCHANGE && lparam.0 != 0 {
            // SAFETY: Windows guarantees lparam points to a valid POWERBROADCAST_SETTING
            // whose trailing flexible-array Data field has `DataLength` bytes for this message.
            // Keep raw pointers and `addr_of!` so we never form a reference over `[u8; 1]`.
            unsafe {
                let pbs = lparam.0 as *const POWERBROADCAST_SETTING;
                let setting = std::ptr::addr_of!((*pbs).PowerSetting).read_unaligned();
                let len = (std::ptr::addr_of!((*pbs).DataLength).read_unaligned() as usize).min(64);
                let data_ptr = std::ptr::addr_of!((*pbs).Data).cast::<u8>();
                let bytes = std::slice::from_raw_parts(data_ptr, len);
                classify_power_setting_event(&setting, bytes)
            }
        } else {
            None
        }
    });
    if let Some(event) = event
        && let Some(tx) = WATCHER_TX.get()
    {
        let _ = tx.send(event);
    }
    match msg {
        WM_CLOSE => {
            // SAFETY: destroys our own hidden notification window on its owning thread.
            let _ = unsafe { DestroyWindow(hwnd) };
            LRESULT(0)
        }
        WM_DESTROY => {
            // SAFETY: unregisters our own session/power notifications and exits the thread loop.
            unsafe {
                let notify = DISPLAY_NOTIFY.swap(0, Ordering::AcqRel);
                if notify != 0 {
                    let _ = UnregisterPowerSettingNotification(HPOWERNOTIFY(notify as _));
                }
                let _ = WTSUnRegisterSessionNotification(hwnd);
                PostQuitMessage(0);
            }
            LRESULT(0)
        }
        _ => unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) },
    }
}

/// Start the hidden top-level notification window listening for lock/disconnect/suspend
/// as well as their symmetric wake/unlock/reconnect transitions (`CAP-LIFE-01`).
///
/// Uses a regular hidden `WS_POPUP` window (not `HWND_MESSAGE`) so Windows delivers
/// broadcast `WM_POWERBROADCAST` notifications alongside `WM_WTSSESSION_CHANGE`.
pub(crate) fn start<F>(on_event: F)
where
    F: Fn(SystemAvailabilityEvent) + Send + 'static,
{
    let (tx, rx) = mpsc::channel::<SystemAvailabilityEvent>();
    if WATCHER_TX.set(tx).is_err() {
        return;
    }
    WATCHER_STOPPING.store(false, Ordering::Release);

    let Ok(dispatch) = std::thread::Builder::new()
        .name("stardive-session-lock-dispatch".into())
        .spawn(move || {
            while let Ok(event) = rx.recv() {
                if WATCHER_STOPPING.load(Ordering::Acquire) {
                    break;
                }
                on_event(event);
            }
        })
    else {
        return;
    };

    let Ok(pump) = std::thread::Builder::new()
        .name("stardive-session-lock-watch".into())
        .spawn(move || {
            if WATCHER_STOPPING.load(Ordering::Acquire) {
                return;
            }
            // SAFETY: registers a private window class, creates a hidden top-level
            // notification window owned by this thread, registers WTS notifications,
            // and runs its message loop until `shutdown()` posts `WM_CLOSE`.
            unsafe {
                let hinstance: HINSTANCE = GetModuleHandleW(None).ok().map(Into::into).unwrap_or_default();
                let class_name = w!("StarDiveSessionLockWatcher");
                let wc = WNDCLASSW {
                    lpfnWndProc: Some(wnd_proc),
                    hInstance: hinstance,
                    lpszClassName: class_name,
                    ..Default::default()
                };
                let _ = RegisterClassW(&wc);
                let Ok(hwnd) = CreateWindowExW(
                    WINDOW_EX_STYLE(0),
                    class_name,
                    w!(""),
                    WS_POPUP,
                    0,
                    0,
                    0,
                    0,
                    None,
                    None,
                    Some(hinstance),
                    None,
                ) else {
                    crate::log_bridge_error(
                        "session_lock_create_window",
                        None,
                        std::io::Error::last_os_error().raw_os_error(),
                        None,
                    );
                    return;
                };
                if WTSRegisterSessionNotification(hwnd, NOTIFY_FOR_THIS_SESSION).is_err() {
                    crate::log_bridge_note(
                        "WARNING",
                        "session_lock_wts_register",
                        None,
                        std::io::Error::last_os_error().raw_os_error(),
                        None,
                    );
                }
                match RegisterPowerSettingNotification(
                    windows::Win32::Foundation::HANDLE(hwnd.0),
                    &GUID_CONSOLE_DISPLAY_STATE,
                    DEVICE_NOTIFY_WINDOW_HANDLE,
                ) {
                    Ok(handle) => DISPLAY_NOTIFY.store(handle.0, Ordering::Release),
                    Err(_) => crate::log_bridge_note(
                        "WARNING",
                        "session_lock_display_power_register",
                        None,
                        std::io::Error::last_os_error().raw_os_error(),
                        None,
                    ),
                }
                WATCHER_HWND.store(hwnd.0 as isize, Ordering::Release);
                if WATCHER_STOPPING.load(Ordering::Acquire) {
                    let _ = PostMessageW(Some(hwnd), WM_CLOSE, WPARAM(0), LPARAM(0));
                }
                let mut msg = MSG::default();
                while GetMessageW(&mut msg, None, 0, 0).0 > 0 {
                    let _ = TranslateMessage(&msg);
                    DispatchMessageW(&msg);
                }
                WATCHER_HWND.store(0, Ordering::Release);
            }
        })
    else {
        return;
    };

    if let Ok(mut guard) = WATCHER_THREADS.lock() {
        *guard = Some((pump, dispatch));
    }
}

/// Tear down the notification window and join the watcher thread cleanly on exit.
pub(crate) fn shutdown() {
    WATCHER_STOPPING.store(true, Ordering::Release);
    let raw = WATCHER_HWND.swap(0, Ordering::AcqRel);
    if raw != 0 {
        // SAFETY: posts WM_CLOSE to our own watcher window to trigger clean teardown.
        unsafe {
            let _ = PostMessageW(Some(HWND(raw as _)), WM_CLOSE, WPARAM(0), LPARAM(0));
        }
    }
    if let Ok(mut guard) = WATCHER_THREADS.lock()
        && let Some((pump, _dispatch)) = guard.take()
    {
        let _ = pump.join();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use windows::Win32::UI::WindowsAndMessaging::{PBT_APMRESUMEAUTOMATIC, WTS_SESSION_UNLOCK};

    #[test]
    fn classifies_lock_disconnect_and_suspend_events_only() {
        assert_eq!(
            should_stop_on_system_event(WM_WTSSESSION_CHANGE, WTS_SESSION_LOCK as usize),
            Some("screen_lock")
        );
        assert_eq!(
            should_stop_on_system_event(WM_WTSSESSION_CHANGE, WTS_CONSOLE_DISCONNECT as usize),
            Some("session_disconnect")
        );
        assert_eq!(
            should_stop_on_system_event(WM_WTSSESSION_CHANGE, WTS_REMOTE_DISCONNECT as usize),
            Some("session_disconnect")
        );
        assert_eq!(
            should_stop_on_system_event(WM_WTSSESSION_CHANGE, WTS_SESSION_UNLOCK as usize),
            None
        );
        assert_eq!(
            should_stop_on_system_event(WM_POWERBROADCAST, PBT_APMSUSPEND as usize),
            Some("system_suspend")
        );
        assert_eq!(
            should_stop_on_system_event(WM_POWERBROADCAST, PBT_APMRESUMEAUTOMATIC as usize),
            None
        );
        assert_eq!(should_stop_on_system_event(WM_CLOSE, 0), None);
    }

    #[test]
    fn classifies_console_display_off_only() {
        assert_eq!(
            classify_power_setting(&GUID_CONSOLE_DISPLAY_STATE, &0u32.to_le_bytes()),
            Some("display_off")
        );
        assert_eq!(
            classify_power_setting(&GUID_CONSOLE_DISPLAY_STATE, &1u32.to_le_bytes()),
            None
        );
        assert_eq!(
            classify_power_setting(&GUID_CONSOLE_DISPLAY_STATE, &2u32.to_le_bytes()),
            None
        );
        assert_eq!(classify_power_setting(&GUID_CONSOLE_DISPLAY_STATE, &[0, 0]), None);
        assert_eq!(classify_power_setting(&GUID::zeroed(), &0u32.to_le_bytes()), None);
    }

    #[test]
    fn classifies_symmetric_wake_unlock_and_reconnect_events() {
        assert_eq!(
            classify_system_event(WM_WTSSESSION_CHANGE, WTS_SESSION_UNLOCK as usize),
            Some(SystemAvailabilityEvent::Available("screen_unlock"))
        );
        assert_eq!(
            classify_system_event(WM_WTSSESSION_CHANGE, WTS_CONSOLE_CONNECT as usize),
            Some(SystemAvailabilityEvent::Available("session_connect"))
        );
        assert_eq!(
            classify_system_event(WM_WTSSESSION_CHANGE, WTS_REMOTE_CONNECT as usize),
            Some(SystemAvailabilityEvent::Available("session_connect"))
        );
        assert_eq!(
            classify_system_event(WM_POWERBROADCAST, PBT_APMRESUMEAUTOMATIC as usize),
            Some(SystemAvailabilityEvent::Available("system_resume"))
        );
        assert_eq!(
            classify_system_event(WM_POWERBROADCAST, PBT_APMRESUMESUSPEND as usize),
            Some(SystemAvailabilityEvent::Available("system_resume"))
        );
        assert_eq!(
            classify_power_setting_event(&GUID_CONSOLE_DISPLAY_STATE, &1u32.to_le_bytes()),
            Some(SystemAvailabilityEvent::Available("display_on"))
        );
        assert_eq!(
            classify_power_setting_event(&GUID_CONSOLE_DISPLAY_STATE, &2u32.to_le_bytes()),
            Some(SystemAvailabilityEvent::Available("display_on"))
        );
    }
}
