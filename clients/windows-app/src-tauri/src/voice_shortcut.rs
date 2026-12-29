//! Global low-level Windows keyboard hook for the customizable continuous-voice toggle shortcut.
//!
//! Default binding is `LeftShift+Z` (matching macOS). Users can customize or clear it in
//! Settings -> Shortcuts (`set_voice_shortcut`), and recording temporarily suspends global
//! interception (`set_voice_shortcut_suspended`) so the newly pressed combo reaches the UI.
//!
//! Why `WH_KEYBOARD_LL` instead of `RegisterHotKey`:
//! - Win32 `RegisterHotKey` cannot distinguish Left Shift from Right Shift, so binding
//!   `LeftShift+Z` would break typing uppercase `Z` with Right Shift.
//! - Checking `VK_LSHIFT` specifically swallows `LeftShift+Z` while passing through
//!   `Right Shift + Z`, `Ctrl + Shift + Z`, `Alt + Shift + Z`, `Win + Shift + Z`, and
//!   all synthesized (`LLKHF_INJECTED`) input untouched.

use std::sync::{
    Mutex, OnceLock,
    atomic::{AtomicBool, AtomicU32, Ordering},
    mpsc::{self, Sender},
};
use std::thread::JoinHandle;

pub use freefall_windows::voice_shortcut::{
    MultiHookAction, PendingShortcutConfig, ShortcutBinding, ShortcutMatcher, TriggerKind, note_drive_exempt_triggered,
    set_drive_exempt_bindings,
};
use windows::Win32::{
    Foundation::{LPARAM, LRESULT, WPARAM},
    System::Threading::GetCurrentThreadId,
    UI::WindowsAndMessaging::{
        CallNextHookEx, DispatchMessageW, GetMessageW, KBDLLHOOKSTRUCT, LLKHF_INJECTED, LLKHF_LOWER_IL_INJECTED, MSG,
        PM_NOREMOVE, PeekMessageW, PostThreadMessageW, SetWindowsHookExW, TranslateMessage, UnhookWindowsHookEx,
        WH_KEYBOARD_LL, WM_KEYDOWN, WM_KEYUP, WM_QUIT, WM_SYSKEYDOWN, WM_SYSKEYUP,
    },
};

#[link(name = "user32")]
unsafe extern "system" {
    fn GetAsyncKeyState(vkey: i32) -> i16;
}

fn async_key_down(vk: u32) -> bool {
    // SAFETY: GetAsyncKeyState is a read-only Win32 key state query.
    unsafe { GetAsyncKeyState(vk as i32) < 0 }
}

struct HookState {
    matcher: ShortcutMatcher,
    tx: Sender<TriggerKind>,
}

static HOOK_STATE: OnceLock<Mutex<HookState>> = OnceLock::new();
/// Tracks effective voice/task bindings across both pre-start staged configuration and live hook
/// state under a single lock so conflict checks work unconditionally before and after `start()`.
static BINDING_REGISTRY: OnceLock<Mutex<(Option<ShortcutBinding>, Option<ShortcutBinding>)>> = OnceLock::new();
/// Stages `set_binding` / `set_task_binding` / `set_suspended` calls arriving before
/// `start()` installs `HOOK_STATE` so startup IPC races never drop user shortcuts.
static PENDING_CONFIG: PendingShortcutConfig = PendingShortcutConfig::new();

fn binding_registry() -> &'static Mutex<(Option<ShortcutBinding>, Option<ShortcutBinding>)> {
    BINDING_REGISTRY.get_or_init(|| {
        Mutex::new((
            Some(ShortcutBinding::default()),
            Some(ShortcutBinding::default_stop_task()),
        ))
    })
}
static HOOK_SHUTDOWN: AtomicBool = AtomicBool::new(false);
static HOOK_THREAD_ID: AtomicU32 = AtomicU32::new(0);
static HOOK_THREAD: Mutex<Option<JoinHandle<()>>> = Mutex::new(None);

fn try_handle_hook_key<F>(
    lock: &Mutex<HookState>,
    vk: u32,
    is_down: bool,
    injected: bool,
    query_async: F,
) -> MultiHookAction
where
    F: Fn(u32) -> Option<bool>,
{
    // Never block inside a Win32 WH_KEYBOARD_LL callback: blocking causes Windows
    // to silently uninstall the hook after LowLevelHooksTimeout (~300 ms).
    let Ok(mut st) = lock.try_lock() else {
        return MultiHookAction::PassThrough;
    };
    let action = st
        .matcher
        .handle_multi_with_async_state(vk, is_down, injected, query_async);
    if let MultiHookAction::TriggerAndSwallow(kind) = action {
        // Arm Drive takeover exemption synchronously inside the hook callback so
        // releasing LeftShift after LeftShift+Z / LeftShift+X never NACKs Drive.
        note_drive_exempt_triggered();
        let _ = st.tx.send(kind);
    }
    action
}

unsafe extern "system" fn ll_keyboard_proc(code: i32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    if code >= 0 {
        let msg = wparam.0 as u32;
        let is_down = matches!(msg, WM_KEYDOWN | WM_SYSKEYDOWN);
        let is_up = matches!(msg, WM_KEYUP | WM_SYSKEYUP);
        if is_down || is_up {
            let kb = unsafe { &*(lparam.0 as *const KBDLLHOOKSTRUCT) };
            let injected = (kb.flags.0 & (LLKHF_INJECTED.0 | LLKHF_LOWER_IL_INJECTED.0)) != 0;
            if let Some(lock) = HOOK_STATE.get() {
                match try_handle_hook_key(lock, kb.vkCode, is_down, injected, |vk| Some(async_key_down(vk))) {
                    MultiHookAction::TriggerAndSwallow(_) | MultiHookAction::Swallow => return LRESULT(1),
                    MultiHookAction::PassThrough => {}
                }
            }
        }
    }
    unsafe { CallNextHookEx(None, code, wparam, lparam) }
}

/// Update the active global continuous-voice shortcut binding at runtime
/// (or stage it atomically if `start()` has not yet installed `HOOK_STATE`).
pub fn set_binding(spec: &str) -> Result<String, String> {
    let parsed = ShortcutBinding::parse(spec)?;
    let mut reg = binding_registry().lock().unwrap_or_else(|e| e.into_inner());
    let peer_task = HOOK_STATE
        .get()
        .and_then(|lock| lock.lock().ok().map(|st| st.matcher.task_binding()))
        .unwrap_or(reg.1);
    if let Some(target) = parsed
        && peer_task == Some(target)
    {
        return Err("与「停止当前任务」快捷键冲突".into());
    }
    let normalized = parsed.map(|b| b.canonical()).unwrap_or_default();
    reg.0 = parsed;
    PENDING_CONFIG.set_or_stage_binding(parsed, |binding| {
        if let Some(lock) = HOOK_STATE.get()
            && let Ok(mut st) = lock.lock()
        {
            st.matcher.set_binding(binding);
            set_drive_exempt_bindings(st.matcher.binding(), st.matcher.task_binding());
            true
        } else {
            false
        }
    });
    Ok(normalized)
}

/// Update the active global task-stop shortcut binding (`LeftShift+X` by default).
pub fn set_task_binding(spec: &str) -> Result<String, String> {
    let parsed = ShortcutBinding::parse(spec)?;
    let mut reg = binding_registry().lock().unwrap_or_else(|e| e.into_inner());
    let peer_voice = HOOK_STATE
        .get()
        .and_then(|lock| lock.lock().ok().map(|st| st.matcher.binding()))
        .unwrap_or(reg.0);
    if let Some(target) = parsed
        && peer_voice == Some(target)
    {
        return Err("与「连续语音开关」快捷键冲突".into());
    }
    let normalized = parsed.map(|b| b.canonical()).unwrap_or_default();
    reg.1 = parsed;
    PENDING_CONFIG.set_or_stage_task_binding(parsed, |binding| {
        if let Some(lock) = HOOK_STATE.get()
            && let Ok(mut st) = lock.lock()
        {
            st.matcher.set_task_binding(binding);
            set_drive_exempt_bindings(st.matcher.binding(), st.matcher.task_binding());
            true
        } else {
            false
        }
    });
    Ok(normalized)
}

/// Pause or resume global interception while Settings is recording a new shortcut.
pub fn set_suspended(suspended: bool) {
    PENDING_CONFIG.set_or_stage_suspended(suspended, |flag| {
        if let Some(lock) = HOOK_STATE.get()
            && let Ok(mut st) = lock.lock()
        {
            st.matcher.set_suspended(flag);
            true
        } else {
            false
        }
    });
}

/// Start the background `WH_KEYBOARD_LL` listener and dispatch `on_trigger` off-hook.
pub fn start<F>(on_trigger: F)
where
    F: Fn(TriggerKind) + Send + 'static,
{
    let (tx, rx) = mpsc::channel::<TriggerKind>();
    let installed = PENDING_CONFIG.init_matcher(|matcher| {
        let voice = matcher.binding();
        let task = matcher.task_binding();
        if HOOK_STATE.set(Mutex::new(HookState { matcher, tx })).is_ok() {
            set_drive_exempt_bindings(voice, task);
            true
        } else {
            false
        }
    });
    if !installed {
        return;
    }
    HOOK_SHUTDOWN.store(false, Ordering::Release);

    std::thread::Builder::new()
        .name("stardive-voice-shortcut-dispatch".into())
        .spawn(move || {
            while let Ok(kind) = rx.recv() {
                if HOOK_SHUTDOWN.load(Ordering::Acquire) {
                    break;
                }
                on_trigger(kind);
            }
        })
        .expect("spawn stardive-voice-shortcut-dispatch");

    let hook_handle = std::thread::Builder::new()
        .name("stardive-voice-shortcut-hook".into())
        .spawn(move || unsafe {
            if HOOK_SHUTDOWN.load(Ordering::Acquire) {
                return;
            }
            // Force thread message queue creation before publishing our thread ID
            // so `shutdown()`'s `PostThreadMessageW(WM_QUIT)` is never dropped.
            let mut msg = MSG::default();
            let _ = PeekMessageW(&mut msg, None, 0, 0, PM_NOREMOVE);
            let tid = GetCurrentThreadId();
            let Ok(hook) = SetWindowsHookExW(WH_KEYBOARD_LL, Some(ll_keyboard_proc), None, 0) else {
                return;
            };
            HOOK_THREAD_ID.store(tid, Ordering::Release);
            if !HOOK_SHUTDOWN.load(Ordering::Acquire) {
                loop {
                    let ret = GetMessageW(&mut msg, None, 0, 0);
                    if ret.0 <= 0 {
                        if ret.0 < 0 {
                            crate::log_bridge_error(
                                "voice_shortcut_getmessage",
                                None,
                                std::io::Error::last_os_error().raw_os_error(),
                                None,
                            );
                        }
                        break;
                    }
                    if HOOK_SHUTDOWN.load(Ordering::Acquire) {
                        break;
                    }
                    let _ = TranslateMessage(&msg);
                    DispatchMessageW(&msg);
                }
            }
            HOOK_THREAD_ID.store(0, Ordering::Release);
            let _ = UnhookWindowsHookEx(hook);
        })
        .expect("spawn stardive-voice-shortcut-hook");

    if let Ok(mut slot) = HOOK_THREAD.lock() {
        *slot = Some(hook_handle);
    }
}

/// Signal the low-level hook thread to quit and unhook cleanly on app exit.
pub fn shutdown() {
    HOOK_SHUTDOWN.store(true, Ordering::Release);
    let tid = HOOK_THREAD_ID.swap(0, Ordering::AcqRel);
    if tid != 0 {
        // SAFETY: sends WM_QUIT only to our own hook message-loop thread.
        unsafe {
            let _ = PostThreadMessageW(tid, WM_QUIT, WPARAM(0), LPARAM(0));
        }
    }
    if let Ok(mut slot) = HOOK_THREAD.lock()
        && let Some(handle) = slot.take()
    {
        let _ = handle.join();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use freefall_windows::voice_shortcut::{
        HookAction, VK_F1, VK_LCONTROL, VK_LMENU, VK_LSHIFT, VK_LWIN, VK_RCONTROL, VK_RSHIFT,
    };

    const VK_Z: u32 = b'Z' as u32;
    const VK_V: u32 = b'V' as u32;

    #[test]
    fn ll_hook_passes_through_without_blocking_when_state_mutex_is_contended() {
        let (tx, rx) = mpsc::channel::<TriggerKind>();
        let lock = Mutex::new(HookState {
            matcher: ShortcutMatcher::default(),
            tx,
        });
        let _held = lock.lock().unwrap();
        let action = try_handle_hook_key(&lock, VK_Z, true, false, |vk| Some(vk == VK_LSHIFT));
        assert_eq!(action, MultiHookAction::PassThrough);
        assert!(rx.try_recv().is_err());
    }

    #[test]
    fn parse_validates_and_normalizes_bindings_and_blocks_reserved_combos() {
        assert_eq!(ShortcutBinding::parse("").unwrap(), None);
        let def = ShortcutBinding::parse("LeftShift+Z").unwrap().unwrap();
        assert_eq!(def, ShortcutBinding::default());
        assert_eq!(def.canonical(), "LeftShift+Z");

        let custom = ShortcutBinding::parse("alt+ctrl+v").unwrap().unwrap();
        assert_eq!(custom.canonical(), "Ctrl+Alt+V");

        let combo = ShortcutBinding::parse("Ctrl+LeftShift+K").unwrap().unwrap();
        assert_eq!(combo.canonical(), "Ctrl+Shift+K");
        assert!(!combo.left_shift_only);
        assert!(combo.shift);

        let fn_key = ShortcutBinding::parse("f8").unwrap().unwrap();
        assert_eq!(fn_key.canonical(), "F8");

        // Unsafe / conflicting / system / virtual-desktop bindings must be rejected.
        for bad in [
            "Z",
            "Shift+Z",
            "Ctrl+Shift+Space",
            "Ctrl+Esc",
            "Ctrl+C",
            "Alt+F4",
            "Win+L",
            "Ctrl+Win+Left",
            "Ctrl+Win+Right",
            "Ctrl+Win+D",
            "Ctrl+Win+F4",
        ] {
            assert!(ShortcutBinding::parse(bad).is_err(), "must reject {bad}");
        }
    }

    #[test]
    fn pre_start_binding_is_staged_and_applied_without_race() {
        let staged = PendingShortcutConfig::new();
        let target = ShortcutBinding::parse("Ctrl+Alt+V").unwrap();
        staged.set_or_stage_binding(target, |_| false);
        let matcher = staged.init_matcher(|m| m);
        assert_eq!(matcher.binding(), target);
    }

    #[test]
    fn left_shift_z_triggers_once_and_swallows_repeat_and_keyup() {
        let mut m = ShortcutMatcher::default();
        assert_eq!(m.handle(VK_LSHIFT, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, true, false), HookAction::TriggerAndSwallow);
        assert_eq!(m.handle(VK_Z, true, false), HookAction::Swallow);
        assert_eq!(m.handle(VK_Z, false, false), HookAction::Swallow);
        assert_eq!(m.handle(VK_LSHIFT, false, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, false, false), HookAction::PassThrough);
    }

    #[test]
    fn right_shift_and_ctrl_shift_z_pass_through() {
        let mut m = ShortcutMatcher::default();
        assert_eq!(m.handle(VK_RSHIFT, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, false, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_RSHIFT, false, false), HookAction::PassThrough);

        assert_eq!(m.handle(VK_LCONTROL, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_LSHIFT, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, false, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_LSHIFT, false, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_LCONTROL, false, false), HookAction::PassThrough);
    }

    #[test]
    fn injected_events_never_trigger_or_mutate_state() {
        let mut m = ShortcutMatcher::default();
        assert_eq!(m.handle(VK_LSHIFT, true, true), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, true, true), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, true, false), HookAction::PassThrough);
    }

    #[test]
    fn left_shift_released_before_z_swallows_autorepeat_and_keyup() {
        let mut m = ShortcutMatcher::default();
        assert_eq!(m.handle(VK_LSHIFT, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, true, false), HookAction::TriggerAndSwallow);
        assert_eq!(m.handle(VK_LSHIFT, false, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, true, false), HookAction::Swallow);
        assert_eq!(m.handle(VK_Z, false, false), HookAction::Swallow);
        assert_eq!(m.handle(VK_Z, true, false), HookAction::PassThrough);
    }

    #[test]
    fn stale_win_modifier_after_secure_desktop_does_not_block_shortcut() {
        let mut m = ShortcutMatcher::default();
        assert_eq!(m.handle(VK_LWIN, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_LSHIFT, true, false), HookAction::PassThrough);
        let action = m.handle_with_async_state(VK_Z, true, false, |vk| Some(vk == VK_LSHIFT));
        assert_eq!(action, HookAction::TriggerAndSwallow);
        assert_eq!(m.handle(VK_Z, false, false), HookAction::Swallow);
        assert_eq!(m.handle(VK_LSHIFT, false, false), HookAction::PassThrough);
    }

    #[test]
    fn custom_binding_function_key_and_clear_work_dynamically() {
        let mut m = ShortcutMatcher::default();
        m.set_binding(ShortcutBinding::parse("Ctrl+Alt+V").unwrap());
        assert_eq!(m.handle(VK_LSHIFT, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_LSHIFT, false, false), HookAction::PassThrough);

        assert_eq!(m.handle(VK_RCONTROL, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_LMENU, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_V, true, false), HookAction::TriggerAndSwallow);
        assert_eq!(m.handle(VK_V, false, false), HookAction::Swallow);
        assert_eq!(m.handle(VK_LMENU, false, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_RCONTROL, false, false), HookAction::PassThrough);

        m.set_binding(ShortcutBinding::parse("F8").unwrap());
        assert_eq!(m.handle(VK_F1 + 7, true, false), HookAction::TriggerAndSwallow);
        assert_eq!(m.handle(VK_F1 + 7, false, false), HookAction::Swallow);
        assert_eq!(m.handle(VK_LCONTROL, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_F1 + 7, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_LCONTROL, false, false), HookAction::PassThrough);

        m.set_binding(None);
        assert_eq!(m.handle(VK_F1 + 7, true, false), HookAction::PassThrough);
    }

    #[test]
    fn suspended_mode_passes_keys_through_for_shortcut_recording() {
        let mut m = ShortcutMatcher::default();
        m.set_suspended(true);
        assert_eq!(m.handle(VK_LSHIFT, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, false, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_LSHIFT, false, false), HookAction::PassThrough);

        m.set_suspended(false);
        assert_eq!(m.handle(VK_LSHIFT, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, true, false), HookAction::TriggerAndSwallow);
        assert_eq!(m.handle(VK_Z, false, false), HookAction::Swallow);
        assert_eq!(m.handle(VK_LSHIFT, false, false), HookAction::PassThrough);
    }

    #[test]
    fn pre_start_conflict_checks_reject_colliding_voice_and_task_bindings() {
        // Default task binding is LeftShift+X; voice binding must reject colliding with it
        // even before `start()` initializes `HOOK_STATE`.
        assert!(set_binding("LeftShift+X").is_err());
        assert!(set_task_binding("LeftShift+Z").is_err());
        // Changing task binding frees LeftShift+X and blocks the new task key.
        assert_eq!(set_task_binding("F9").unwrap(), "F9");
        assert!(set_binding("F9").is_err());
        assert_eq!(set_binding("LeftShift+X").unwrap(), "LeftShift+X");
        // Restore defaults cleanly so sibling tests observe default bindings.
        assert_eq!(set_binding("LeftShift+Z").unwrap(), "LeftShift+Z");
        assert_eq!(set_task_binding("LeftShift+X").unwrap(), "LeftShift+X");
    }
}
