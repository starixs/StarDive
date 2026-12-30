//! The user-input monitor: WH_KEYBOARD_LL and WH_MOUSE_LL on a thread of its
//! own with a message loop. Every event is passed on (CallNextHookEx); a copy
//! goes to the session through a channel, via [`crate::hooks`]. Esc twice
//! stops everything; other user input while the agent works takes over.

use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc::{Receiver, Sender, channel};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

use freefall_client_core::final_gate::FinalReviewGate;
use freefall_client_core::safety::{KillSwitch, UserEvent, UserEventKind};
use windows::Win32::Foundation::{HINSTANCE, LPARAM, LRESULT, WPARAM};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::System::Threading::GetCurrentThreadId;
use windows::Win32::UI::Accessibility::{HWINEVENTHOOK, SetWinEventHook, UnhookWinEvent};
use windows::Win32::UI::WindowsAndMessaging::{
    CallNextHookEx, DispatchMessageW, GetMessageW, HC_ACTION, KBDLLHOOKSTRUCT, MSG, MSLLHOOKSTRUCT, PostThreadMessageW,
    SetWindowsHookExW, TranslateMessage, UnhookWindowsHookEx, WH_KEYBOARD_LL, WH_MOUSE_LL, WM_QUIT,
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
    ANSWER_HWND.store(hwnd, Ordering::Release);
}
pub fn set_pinned_window(hwnd: isize) {
    PINNED_HWNDS[0].store(hwnd, Ordering::Release);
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
    root != 0
        && (root == island
            || root == confirm
            || root == answer
            || PINNED_HWNDS.iter().any(|s| s.load(Ordering::Acquire) == root))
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
        Self::start_inner(false, None)
    }

    pub fn start_for_run(background: bool, emergency: impl Fn() + Send + Sync + 'static) -> Result<Monitor, String> {
        Self::start_inner(background, Some(Arc::new(emergency)))
    }

    fn start_inner(background: bool, emergency: Option<Arc<dyn Fn() + Send + Sync>>) -> Result<Monitor, String> {
        let (tx, rx) = channel();
        let mut current = CURRENT.lock().map_err(|_| Reason::Monitor.message())?;
        if current.is_some() {
            return Err(Reason::Monitor.message().into());
        }
        let mut guard = DesktopGuard::new();
        guard.emergency = emergency.clone();
        let guard = Arc::new(guard);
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
}
