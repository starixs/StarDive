//! The desktop receiving input must still be ours. Never open or switch to
//! another desktop, request elevation, or infer hook health from user activity.
//!
//! Aligned 1:1 with macOS `SecureFieldMask` + `Capture.swift` + PR #699
//! (`TransientFocusPolicy` / `Executor.waitFrontmost`):
//! - Confirmed desktop/hook loss (`Desktop`, `Monitor`) latches an immediate emergency stop.
//! - Elevated foreground windows (`Elevated`, including `SecurityPrompt` and
//!   `ERROR_ACCESS_DENIED`) and transient empty foreground (`Unknown`) never tear down a
//!   live voice session: capture and outbound transport hold video frames without
//!   latching stop, and OS input dispatch fails closed per step (`post_permission_denied`
//!   for `Elevated`, `focus_unverified` for `Unknown`, 1:1 with macOS `securityPrompt`).
use std::mem::size_of_val;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use freefall_client_core::backpressure::MediaGuardVerdict;
use freefall_client_core::transient_focus::{self, FocusOwnerKind};
use windows::Win32::Foundation::{CloseHandle, E_ACCESSDENIED, ERROR_ACCESS_DENIED, HANDLE, HWND};
use windows::Win32::Security::{
    GetSidSubAuthority, GetSidSubAuthorityCount, GetTokenInformation, IsValidSid, TOKEN_MANDATORY_LABEL, TOKEN_QUERY,
    TokenIntegrityLevel,
};
use windows::Win32::System::StationsAndDesktops::{GetThreadDesktop, GetUserObjectInformationW, UOI_IO};
use windows::Win32::System::Threading::{
    GetCurrentProcess, GetCurrentThreadId, OpenProcess, OpenProcessToken, PROCESS_QUERY_LIMITED_INFORMATION,
};
use windows::Win32::UI::WindowsAndMessaging::{GetClassNameW, GetForegroundWindow};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Reason {
    Desktop,
    Elevated,
    Unknown,
    Monitor,
}

impl Reason {
    pub fn message(self) -> &'static str {
        match self {
            Self::Desktop => "已停止：桌面切换或锁定，返回后重新提交",
            Self::Elevated => "已停止：权限较高，切回普通窗口后重新提交",
            Self::Unknown => "已停止：权限未知，切回普通窗口后重新提交",
            Self::Monitor => "已停止：监听失效，请重试或重启应用",
        }
    }
}

type Sample = Result<(), Reason>;

/// Outcome of a screen-capture permission check (1:1 with macOS `SecureFieldMask`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum CaptureVerdict {
    Allow,
    Hold,
    Stop(Reason),
}

/// Outcome of an input-dispatch permission check.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum DispatchBlock {
    Stopped(Reason),
    ElevatedForeground,
    TransientUnknown,
}

fn is_access_denied(err: &windows::core::Error) -> bool {
    let code = err.code();
    code == E_ACCESSDENIED || code == windows::core::HRESULT::from_win32(ERROR_ACCESS_DENIED.0)
}

enum IntegrityRead {
    Level(u32),
    AccessDenied,
    Unknown,
}

fn integrity_read(process: HANDLE) -> IntegrityRead {
    // SAFETY: query-only token. The aligned buffer holds the label and its
    // variable-sized SID. Windows returns an error if it doesn't fit.
    unsafe {
        let mut token = HANDLE::default();
        if let Err(err) = OpenProcessToken(process, TOKEN_QUERY, &mut token) {
            return if is_access_denied(&err) {
                IntegrityRead::AccessDenied
            } else {
                IntegrityRead::Unknown
            };
        }
        let mut buf = [0usize; 32];
        let mut len = 0;
        let result = GetTokenInformation(
            token,
            TokenIntegrityLevel,
            Some(buf.as_mut_ptr().cast()),
            size_of_val(&buf) as u32,
            &mut len,
        );
        let _ = CloseHandle(token);
        if let Err(err) = result {
            return if is_access_denied(&err) {
                IntegrityRead::AccessDenied
            } else {
                IntegrityRead::Unknown
            };
        }
        let sid = (*buf.as_ptr().cast::<TOKEN_MANDATORY_LABEL>()).Label.Sid;
        if !IsValidSid(sid).as_bool() {
            return IntegrityRead::Unknown;
        }
        let Some(index) = (*GetSidSubAuthorityCount(sid)).checked_sub(1) else {
            return IntegrityRead::Unknown;
        };
        IntegrityRead::Level(*GetSidSubAuthority(sid, index.into()))
    }
}

fn integrity(process: HANDLE) -> Option<u32> {
    match integrity_read(process) {
        IntegrityRead::Level(level) => Some(level),
        IntegrityRead::AccessDenied | IntegrityRead::Unknown => None,
    }
}

fn window_class(hwnd: HWND) -> Option<String> {
    let mut buf = [0u16; 128];
    // SAFETY: read-only class name query into stack buffer.
    let len = unsafe { GetClassNameW(hwnd, &mut buf) };
    if len <= 0 {
        return None;
    }
    String::from_utf16(&buf[..len as usize]).ok()
}

/// Classify the current foreground Windows owner (1:1 with macOS `TransientFocusPolicy`).
pub fn foreground_owner_kind() -> FocusOwnerKind {
    // SAFETY: read-only foreground query.
    let hwnd = unsafe { GetForegroundWindow() };
    let pid = super::probe::pid_of(hwnd);
    if pid == 0 {
        return FocusOwnerKind::Application;
    }
    let image = super::probe::image_path(pid);
    let class = window_class(hwnd);
    transient_focus::classify_windows(image.as_deref(), class.as_deref())
}

#[cfg(test)]
fn classify(interactive: Option<bool>, levels: impl FnOnce() -> Option<(u32, u32)>) -> Sample {
    match interactive {
        Some(false) => Err(Reason::Desktop),
        None => Err(Reason::Unknown),
        Some(true) => match levels() {
            Some((ours, front)) if front > ours => Err(Reason::Elevated),
            Some(_) => Ok(()),
            None => Err(Reason::Unknown),
        },
    }
}

fn probe() -> Sample {
    // SAFETY: the thread desktop is borrowed. UOI_IO reads a BOOL even
    // when the secure input desktop itself is inaccessible to this process.
    unsafe {
        let desktop = GetThreadDesktop(GetCurrentThreadId()).map_err(|_| Reason::Unknown)?;
        let mut active = 0i32;
        let interactive = GetUserObjectInformationW(
            HANDLE(desktop.0),
            UOI_IO,
            Some((&raw mut active).cast()),
            size_of_val(&active) as u32,
            None,
        )
        .ok()
        .map(|_| active != 0);
        match interactive {
            Some(false) => return Err(Reason::Desktop),
            None => return Err(Reason::Unknown),
            Some(true) => {}
        }

        let hwnd = GetForegroundWindow();
        let pid = super::probe::pid_of(hwnd);
        if pid == 0 {
            return Err(Reason::Unknown);
        }
        if pid == std::process::id() {
            let unchanged = GetForegroundWindow() == hwnd && super::probe::pid_of(hwnd) == pid;
            return if unchanged { Ok(()) } else { Err(Reason::Unknown) };
        }
        // Fail closed immediately on Windows security/credential prompts (1:1 with macOS #699).
        let image = super::probe::image_path(pid);
        let class = window_class(hwnd);
        if transient_focus::classify_windows(image.as_deref(), class.as_deref()) == FocusOwnerKind::SecurityPrompt {
            return Err(Reason::Elevated);
        }
        let Some(ours) = integrity(GetCurrentProcess()) else {
            return Err(Reason::Unknown);
        };
        let process = match OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid) {
            Ok(h) => h,
            Err(err) => {
                let same = GetForegroundWindow() == hwnd && super::probe::pid_of(hwnd) == pid;
                return if same && is_access_denied(&err) {
                    Err(Reason::Elevated)
                } else {
                    Err(Reason::Unknown)
                };
            }
        };
        let front = integrity_read(process);
        let unchanged = GetForegroundWindow() == hwnd && super::probe::pid_of(hwnd) == pid;
        let _ = CloseHandle(process);
        if !unchanged {
            return Err(Reason::Unknown);
        }
        match front {
            IntegrityRead::Level(level) if level > ours => Err(Reason::Elevated),
            IntegrityRead::Level(_) => Ok(()),
            IntegrityRead::AccessDenied => Err(Reason::Elevated),
            IntegrityRead::Unknown => Err(Reason::Unknown),
        }
    }
}

const PUMP_LIMIT: Duration = Duration::from_millis(500);
pub(super) const TICK_MS: u32 = 50;

struct State {
    heartbeat: Instant,
    stopped: Option<Reason>,
    retired: bool,
}

impl State {
    fn observe(&mut self, now: Instant, sample: Sample, latch_unknown: bool) -> Sample {
        if let Some(reason) = self.stopped {
            return Err(reason);
        }
        if self.retired {
            return Err(Reason::Monitor);
        }
        let sample = if now.saturating_duration_since(self.heartbeat) >= PUMP_LIMIT {
            Err(Reason::Monitor)
        } else {
            sample
        };
        match sample {
            Ok(()) => {}
            // Desktop loss and hook loss always latch immediately; passive Unknown
            // and Elevated foreground windows never latch a permanent session teardown
            // (1:1 with macOS SecureFieldMask + securityPrompt step refusal).
            Err(Reason::Unknown | Reason::Elevated) if !latch_unknown => {}
            Err(reason) => self.stopped = Some(reason),
        }
        sample
    }
}

/// Shared only by this monitor, its session and the corresponding WS writer.
/// Recovery always gets a new monitor. A late callback cannot rearm this one.
pub struct DesktopGuard {
    state: Mutex<State>,
    sample: fn() -> Sample,
    pub(super) emergency: Option<Arc<dyn Fn() + Send + Sync>>,
}

impl DesktopGuard {
    pub(super) fn new() -> Self {
        Self {
            state: Mutex::new(State {
                heartbeat: Instant::now(),
                stopped: None,
                retired: false,
            }),
            sample: probe,
            emergency: None,
        }
    }

    #[cfg(test)]
    pub(super) fn simulated() -> Self {
        Self {
            sample: || Ok(()),
            ..Self::new()
        }
    }

    pub(super) fn tick(&self) {
        let sample = (self.sample)();
        let _ = self.update(|state| {
            let now = Instant::now();
            let result = state.observe(now, sample, false);
            state.heartbeat = now;
            result
        });
    }

    // Normal teardown must fence stale callbacks without reporting a hook
    // failure to the asynchronous cancellation notifier.
    pub(super) fn retire(&self) {
        if let Ok(mut state) = self.state.lock() {
            state.retired = true;
        }
    }

    pub(super) fn finished(&self) -> bool {
        self.state
            .lock()
            .map_or(true, |state| state.retired || state.stopped.is_some())
    }

    pub(super) fn lost(&self) {
        self.stop(Reason::Monitor);
    }

    pub(super) fn stop(&self, reason: Reason) {
        let _ = self.update(|state| {
            if !state.retired {
                state.stopped.get_or_insert(reason);
            }
            Err(reason)
        });
    }

    // The first observer may be a writer, native dispatcher or desktop
    // callback. Wake PR02 immediately, even when the hook pump is stalled.
    fn update(&self, apply: impl FnOnce(&mut State) -> Sample) -> Sample {
        let mut state = self.state.lock().map_err(|_| Reason::Monitor)?;
        let running = state.stopped.is_none() && !state.retired;
        let result = apply(&mut state);
        let notify = running && state.stopped.is_some();
        drop(state);
        if notify && let Some(stop) = &self.emergency {
            stop();
        }
        result
    }

    pub fn reason(&self) -> Option<Reason> {
        self.state.lock().map_or(Some(Reason::Monitor), |s| s.stopped)
    }

    /// Passive sampling never grants permission for a later dispatch and never
    /// tears down the live session on `Reason::Unknown`.
    pub fn poll(&self) -> Sample {
        self.observe(false)
    }

    /// Session-liveness check: only confirmed desktop/hook loss (`Desktop`,
    /// `Monitor`) terminates the live session; `Unknown` and `Elevated` keep
    /// the session alive while frames are held (1:1 with macOS `SecureFieldMask`).
    pub fn session_ok(&self) -> Sample {
        match self.poll() {
            Ok(()) => Ok(()),
            Err(Reason::Unknown | Reason::Elevated) if self.reason().is_none() => Ok(()),
            Err(reason) => Err(reason),
        }
    }

    /// Screen-capture verdict (1:1 with macOS `SecureFieldMask` + `Capture.swift`):
    /// holds frames while foreground privilege is `Unknown` or `Elevated`, stops
    /// immediately on `Desktop` or `Monitor`.
    pub fn capture_verdict(&self) -> CaptureVerdict {
        match self.poll() {
            Ok(()) => CaptureVerdict::Allow,
            Err(Reason::Unknown | Reason::Elevated) if self.reason().is_none() => CaptureVerdict::Hold,
            Err(reason) => CaptureVerdict::Stop(reason),
        }
    }

    /// Outbound transport verdict: holds video frames while `Unknown` without
    /// latching socket revocation; denies all traffic immediately on confirmed
    /// restrictions.
    pub fn media_verdict(&self) -> MediaGuardVerdict {
        match self.capture_verdict() {
            CaptureVerdict::Allow => MediaGuardVerdict::Allow,
            CaptureVerdict::Hold => MediaGuardVerdict::HoldVideo,
            CaptureVerdict::Stop(_) => MediaGuardVerdict::Deny,
        }
    }

    /// Execution-boundary check for OS input / UIA actions:
    /// - Confirmed desktop/hook loss -> `Stopped(reason)` (session stop).
    /// - `Elevated` -> single-step refusal (`ElevatedForeground` -> `post_permission_denied`)
    ///   without posting input and without killing the live voice session.
    /// - `Unknown` -> single-step refusal (`TransientUnknown` -> `focus_unverified`)
    ///   without posting input and without killing the live voice session.
    pub fn dispatch_ok(&self) -> Result<(), DispatchBlock> {
        match self.poll() {
            Ok(()) => Ok(()),
            Err(Reason::Elevated) if self.reason().is_none() => Err(DispatchBlock::ElevatedForeground),
            Err(Reason::Unknown) if self.reason().is_none() => Err(DispatchBlock::TransientUnknown),
            Err(reason) => Err(DispatchBlock::Stopped(reason)),
        }
    }

    pub fn check(&self) -> Sample {
        self.observe(true)
    }

    fn observe(&self, latch_unknown: bool) -> Sample {
        if let Some(reason) = self.reason() {
            return Err(reason);
        }
        let sample = (self.sample)();
        self.update(|state| state.observe(Instant::now(), sample, latch_unknown))
    }
}

// The native backend already supports one active pair of hooks per process.
pub(super) static CURRENT: Mutex<Option<Arc<DesktopGuard>>> = Mutex::new(None);

pub fn check_active() -> Result<(), String> {
    let guard = CURRENT.lock().map_err(|_| Reason::Monitor.message())?.clone();
    if let Some(guard) = guard {
        guard.check().map_err(|r| r.message())?;
    }
    Ok(())
}

/// Non-latching liveness check for in-flight session/wait loops. Confirmed
/// restrictions (`Desktop`, `Elevated`, `Monitor`) still abort immediately.
pub fn check_active_session() -> Result<(), String> {
    let guard = CURRENT.lock().map_err(|_| Reason::Monitor.message())?.clone();
    if let Some(guard) = guard {
        guard.session_ok().map_err(|r| r.message())?;
    }
    Ok(())
}

/// Session-level check: keeps the live session alive on `Unknown` and `Elevated`
/// while frames are held; stops immediately on `Desktop` or `Monitor`.
pub fn require_session() -> Result<(), String> {
    let guard = CURRENT.lock().map_err(|_| Reason::Monitor.message())?.clone();
    match guard {
        Some(guard) => guard.session_ok().map_err(|r| r.message().to_owned()),
        None => match probe() {
            Ok(()) | Err(Reason::Unknown | Reason::Elevated) => Ok(()),
            Err(reason) => Err(reason.message().to_owned()),
        },
    }
}

/// Screen-capture verdict: allows ordinary windows, holds frames while `Unknown`
/// or `Elevated`, and stops immediately on `Desktop` or `Monitor`.
pub fn capture_verdict() -> CaptureVerdict {
    let Ok(guard) = CURRENT.lock().map(|g| g.clone()) else {
        return CaptureVerdict::Stop(Reason::Monitor);
    };
    match guard {
        Some(guard) => guard.capture_verdict(),
        None => match probe() {
            Ok(()) => CaptureVerdict::Allow,
            Err(Reason::Unknown | Reason::Elevated) => CaptureVerdict::Hold,
            Err(reason) => CaptureVerdict::Stop(reason),
        },
    }
}

/// Outbound WebSocket media guard verdict for `PrioritizedWsTransport`.
pub fn media_verdict() -> MediaGuardVerdict {
    match capture_verdict() {
        CaptureVerdict::Allow => MediaGuardVerdict::Allow,
        CaptureVerdict::Hold => MediaGuardVerdict::HoldVideo,
        CaptureVerdict::Stop(_) => MediaGuardVerdict::Deny,
    }
}

/// Bounded retry window for transient `GetForegroundWindow() == NULL` / focus-handoff
/// gaps during input dispatch (aligned with `capture.rs`'s 15 ms foreground-null retry).
pub(super) const DISPATCH_TRANSIENT_FOCUS_RETRY_WINDOW: Duration = Duration::from_millis(15);
pub(super) const DISPATCH_TRANSIENT_FOCUS_POLL_STEP: Duration = Duration::from_millis(5);

pub(super) fn retry_transient_dispatch<FCheck, FStopped, FNow, FSleep>(
    budget: Duration,
    step: Duration,
    mut check: FCheck,
    mut stopped: FStopped,
    mut now: FNow,
    mut sleep: FSleep,
) -> Result<(), DispatchBlock>
where
    FCheck: FnMut() -> Result<(), DispatchBlock>,
    FStopped: FnMut() -> bool,
    FNow: FnMut() -> Instant,
    FSleep: FnMut(Duration),
{
    match check() {
        Err(DispatchBlock::TransientUnknown) if !budget.is_zero() => {}
        other => return other,
    }
    let deadline = now() + budget;
    loop {
        if stopped() {
            return Err(DispatchBlock::TransientUnknown);
        }
        let remaining = deadline.saturating_duration_since(now());
        if remaining.is_zero() {
            return Err(DispatchBlock::TransientUnknown);
        }
        let wait = if step.is_zero() { remaining } else { remaining.min(step) };
        sleep(wait);
        if stopped() {
            return Err(DispatchBlock::TransientUnknown);
        }
        match check() {
            Err(DispatchBlock::TransientUnknown) => continue,
            other => return other,
        }
    }
}

/// Execution-boundary guard for native input / UIA actions: fail-closed with
/// single-step `"post_permission_denied"` on `Elevated` and `"focus_unverified"`
/// on `Unknown` (never kills live voice), immediate stop on `Desktop` or `Monitor`.
pub fn require_dispatch() -> Result<(), String> {
    let guard = CURRENT.lock().map_err(|_| Reason::Monitor.message())?.clone();
    let single_check = || match guard.as_ref() {
        Some(guard) => guard.dispatch_ok(),
        None => match probe() {
            Ok(()) => Ok(()),
            Err(Reason::Elevated) => Err(DispatchBlock::ElevatedForeground),
            Err(Reason::Unknown) => Err(DispatchBlock::TransientUnknown),
            Err(reason) => Err(DispatchBlock::Stopped(reason)),
        },
    };
    retry_transient_dispatch(
        DISPATCH_TRANSIENT_FOCUS_RETRY_WINDOW,
        DISPATCH_TRANSIENT_FOCUS_POLL_STEP,
        single_check,
        super::interrupt::token_stopped,
        Instant::now,
        std::thread::sleep,
    )
    .map_err(|block| match block {
        DispatchBlock::Stopped(reason) => reason.message().to_owned(),
        DispatchBlock::ElevatedForeground => "post_permission_denied".to_owned(),
        DispatchBlock::TransientUnknown => "focus_unverified".to_owned(),
    })
}

pub fn require() -> Result<(), String> {
    let guard = CURRENT.lock().map_err(|_| Reason::Monitor.message())?.clone();
    // Target preparation also runs before the hooks have been installed.
    guard
        .map_or_else(probe, |guard| guard.check())
        .map_err(|r| r.message().to_owned())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn desktops_and_integrity_must_both_be_known() {
        assert_eq!(classify(Some(false), || panic!("secure desktop")), Err(Reason::Desktop));
        assert_eq!(classify(None, || panic!("no desktop")), Err(Reason::Unknown));
        assert_eq!(classify(Some(true), || None), Err(Reason::Unknown));
        assert_eq!(classify(Some(true), || Some((8192, 12288))), Err(Reason::Elevated));
        for front in [4096, 8192, 8192] {
            assert!(classify(Some(true), || Some((8192, front))).is_ok());
        }
    }

    #[test]
    fn unknown_foreground_holds_frames_and_refuses_dispatch_without_killing_session() {
        let (tx, rx) = std::sync::mpsc::channel();
        let guard = DesktopGuard {
            emergency: Some(Arc::new(move || tx.send(()).unwrap())),
            sample: || Err(Reason::Unknown),
            ..DesktopGuard::new()
        };
        // Repeated Unknown samples (even sustained) never kill the live voice session;
        // capture/media hold video frames and OS input dispatch fails closed per step.
        for _ in 0..5 {
            assert_eq!(guard.session_ok(), Ok(()));
            assert_eq!(guard.capture_verdict(), CaptureVerdict::Hold);
            assert_eq!(guard.media_verdict(), MediaGuardVerdict::HoldVideo);
            assert_eq!(guard.dispatch_ok(), Err(DispatchBlock::TransientUnknown));
            assert_eq!(guard.reason(), None);
        }
        assert!(
            rx.try_recv().is_err(),
            "unknown foreground must not latch emergency stop"
        );
    }

    #[test]
    fn stalled_message_pump_is_distinct_from_an_idle_keyboard() {
        let now = Instant::now();
        let mut state = State {
            heartbeat: now,
            stopped: None,
            retired: false,
        };
        assert!(state.observe(now, Ok(()), false).is_ok());
        assert_eq!(state.observe(now + PUMP_LIMIT, Ok(()), true), Err(Reason::Monitor));
    }

    #[test]
    fn normal_retirement_rejects_late_checks_without_fabricating_a_failure() {
        let guard = DesktopGuard::simulated();
        guard.retire();
        guard.lost();
        guard.tick();
        assert!(guard.finished());
        assert!(guard.check().is_err());
        assert_eq!(guard.reason(), None);
    }

    #[test]
    fn first_failure_signals_pr02_once_without_waiting_for_the_pump() {
        for source in ["writer", "switch", "timer", "stall", "retire"] {
            let (tx, rx) = std::sync::mpsc::channel();
            let guard = DesktopGuard {
                emergency: Some(Arc::new(move || tx.send(()).unwrap())),
                sample: || Err(Reason::Desktop),
                ..DesktopGuard::new()
            };
            match source {
                "writer" => assert_eq!(guard.check(), Err(Reason::Desktop)),
                "switch" => guard.stop(Reason::Desktop),
                "timer" => guard.tick(),
                "stall" => {
                    guard.state.lock().unwrap().heartbeat = Instant::now() - PUMP_LIMIT;
                    assert_eq!(guard.check(), Err(Reason::Monitor));
                }
                _ => guard.retire(),
            }
            assert_eq!(rx.try_recv().is_ok(), source != "retire", "{source}");
            guard.lost();
            assert!(guard.check().is_err());
            assert!(rx.try_recv().is_err());
        }
    }

    #[test]
    fn confirmed_desktop_stops_immediately_without_grace() {
        let (tx, rx) = std::sync::mpsc::channel();
        let guard = DesktopGuard {
            emergency: Some(Arc::new(move || tx.send(()).unwrap())),
            sample: || Err(Reason::Desktop),
            ..DesktopGuard::new()
        };
        assert_eq!(guard.session_ok(), Err(Reason::Desktop));
        assert_eq!(guard.capture_verdict(), CaptureVerdict::Stop(Reason::Desktop));
        assert_eq!(guard.media_verdict(), MediaGuardVerdict::Deny);
        assert_eq!(guard.dispatch_ok(), Err(DispatchBlock::Stopped(Reason::Desktop)));
        assert_eq!(guard.reason(), Some(Reason::Desktop));
        assert!(
            rx.try_recv().is_ok(),
            "Desktop loss must trigger emergency stop immediately"
        );
    }

    #[test]
    fn restriction_is_sticky_until_a_new_monitor() {
        for reason in [Reason::Elevated, Reason::Desktop, Reason::Monitor, Reason::Unknown] {
            let guard = DesktopGuard::simulated();
            assert!(guard.check().is_ok());
            let _ = guard.state.lock().unwrap().observe(Instant::now(), Err(reason), true);
            guard.tick();
            assert_eq!(guard.check(), Err(reason));
            assert_eq!(guard.poll(), Err(reason));
            let fresh = DesktopGuard::simulated();
            assert!(fresh.check().is_ok());
        }
    }

    #[test]
    fn tdd_elevated_foreground_refuses_step_without_latching_session_kill() {
        let (tx, rx) = std::sync::mpsc::channel();
        let guard = DesktopGuard {
            emergency: Some(Arc::new(move || tx.send(()).unwrap())),
            sample: || Err(Reason::Elevated),
            ..DesktopGuard::new()
        };
        assert_eq!(guard.session_ok(), Ok(()));
        assert_eq!(guard.capture_verdict(), CaptureVerdict::Hold);
        assert_eq!(guard.media_verdict(), MediaGuardVerdict::HoldVideo);
        assert_eq!(guard.dispatch_ok(), Err(DispatchBlock::ElevatedForeground));
        assert_eq!(guard.reason(), None);
        assert!(
            rx.try_recv().is_err(),
            "elevated foreground must never latch permanent session kill"
        );
    }

    #[test]
    fn transient_unknown_dispatch_recovers_within_15ms_budget() {
        use std::cell::Cell;

        let base = Instant::now();
        let clock = Cell::new(base);
        let mut sleeps = Vec::new();
        let mut calls = 0usize;
        let res = retry_transient_dispatch(
            DISPATCH_TRANSIENT_FOCUS_RETRY_WINDOW,
            DISPATCH_TRANSIENT_FOCUS_POLL_STEP,
            || {
                calls += 1;
                if clock.get().saturating_duration_since(base) >= Duration::from_millis(10) {
                    Ok(())
                } else {
                    Err(DispatchBlock::TransientUnknown)
                }
            },
            || false,
            || clock.get(),
            |d| {
                sleeps.push(d);
                clock.set(clock.get() + d);
            },
        );
        assert_eq!(res, Ok(()));
        assert_eq!(calls, 3);
        assert_eq!(sleeps, vec![Duration::from_millis(5), Duration::from_millis(5)]);
    }

    #[test]
    fn transient_unknown_dispatch_fails_closed_after_15ms_budget() {
        use std::cell::Cell;

        let base = Instant::now();
        let clock = Cell::new(base);
        let mut sleeps = Vec::new();
        let mut calls = 0usize;
        let res = retry_transient_dispatch(
            DISPATCH_TRANSIENT_FOCUS_RETRY_WINDOW,
            DISPATCH_TRANSIENT_FOCUS_POLL_STEP,
            || {
                calls += 1;
                Err(DispatchBlock::TransientUnknown)
            },
            || false,
            || clock.get(),
            |d| {
                sleeps.push(d);
                clock.set(clock.get() + d);
            },
        );
        assert_eq!(res, Err(DispatchBlock::TransientUnknown));
        assert_eq!(calls, 4);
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
    fn elevated_and_stopped_dispatch_never_retry_or_sleep() {
        for block in [
            DispatchBlock::ElevatedForeground,
            DispatchBlock::Stopped(Reason::Desktop),
            DispatchBlock::Stopped(Reason::Monitor),
        ] {
            let mut sleeps = 0usize;
            let mut calls = 0usize;
            let res = retry_transient_dispatch(
                DISPATCH_TRANSIENT_FOCUS_RETRY_WINDOW,
                DISPATCH_TRANSIENT_FOCUS_POLL_STEP,
                || {
                    calls += 1;
                    Err(block)
                },
                || false,
                Instant::now,
                |_| sleeps += 1,
            );
            assert_eq!(res, Err(block));
            assert_eq!(calls, 1);
            assert_eq!(sleeps, 0);
        }
    }

    #[test]
    fn transient_unknown_escalating_to_elevated_or_desktop_aborts_immediately() {
        use std::cell::Cell;

        for escalated in [
            DispatchBlock::ElevatedForeground,
            DispatchBlock::Stopped(Reason::Desktop),
        ] {
            let base = Instant::now();
            let clock = Cell::new(base);
            let mut sleeps = 0usize;
            let mut calls = 0usize;
            let res = retry_transient_dispatch(
                DISPATCH_TRANSIENT_FOCUS_RETRY_WINDOW,
                DISPATCH_TRANSIENT_FOCUS_POLL_STEP,
                || {
                    calls += 1;
                    if calls == 1 {
                        Err(DispatchBlock::TransientUnknown)
                    } else {
                        Err(escalated)
                    }
                },
                || false,
                || clock.get(),
                |d| {
                    sleeps += 1;
                    clock.set(clock.get() + d);
                },
            );
            assert_eq!(res, Err(escalated));
            assert_eq!(calls, 2);
            assert_eq!(sleeps, 1);
        }
    }

    #[test]
    fn transient_unknown_retry_stops_immediately_when_token_stopped() {
        use std::cell::Cell;

        let base = Instant::now();
        let clock = Cell::new(base);
        let mut sleeps = 0usize;
        let res = retry_transient_dispatch(
            DISPATCH_TRANSIENT_FOCUS_RETRY_WINDOW,
            DISPATCH_TRANSIENT_FOCUS_POLL_STEP,
            || Err(DispatchBlock::TransientUnknown),
            || true,
            || clock.get(),
            |d| {
                sleeps += 1;
                clock.set(clock.get() + d);
            },
        );
        assert_eq!(res, Err(DispatchBlock::TransientUnknown));
        assert_eq!(sleeps, 0);
    }

    #[test]
    fn transient_unknown_retry_caps_sleeps_under_coarse_windows_timer() {
        use std::cell::Cell;

        // Default Windows timer granularity (~15.6 ms) can turn a 5 ms sleep into ~16 ms.
        // Wall-clock deadline bounding guarantees only one sleep + one final recheck occurs.
        let base = Instant::now();
        let clock = Cell::new(base);
        let mut sleeps = 0usize;
        let mut calls = 0usize;
        let res = retry_transient_dispatch(
            DISPATCH_TRANSIENT_FOCUS_RETRY_WINDOW,
            DISPATCH_TRANSIENT_FOCUS_POLL_STEP,
            || {
                calls += 1;
                Err(DispatchBlock::TransientUnknown)
            },
            || false,
            || clock.get(),
            |_| {
                sleeps += 1;
                clock.set(clock.get() + Duration::from_millis(16));
            },
        );
        assert_eq!(res, Err(DispatchBlock::TransientUnknown));
        assert_eq!(sleeps, 1);
        assert_eq!(calls, 2);
    }
}
