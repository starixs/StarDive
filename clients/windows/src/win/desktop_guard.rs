//! The desktop receiving input must still be ours. Never open or switch to
//! another desktop, request elevation, or infer hook health from user activity.
use std::mem::size_of_val;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use windows::Win32::Foundation::{CloseHandle, HANDLE};
use windows::Win32::Security::{
    GetSidSubAuthority, GetSidSubAuthorityCount, GetTokenInformation, IsValidSid, TOKEN_MANDATORY_LABEL, TOKEN_QUERY,
    TokenIntegrityLevel,
};
use windows::Win32::System::StationsAndDesktops::{GetThreadDesktop, GetUserObjectInformationW, UOI_IO};
use windows::Win32::System::Threading::{
    GetCurrentProcess, GetCurrentThreadId, OpenProcess, OpenProcessToken, PROCESS_QUERY_LIMITED_INFORMATION,
};
use windows::Win32::UI::WindowsAndMessaging::GetForegroundWindow;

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

fn integrity(process: HANDLE) -> Option<u32> {
    // SAFETY: query-only token. The aligned buffer holds the label and its
    // variable-sized SID. Windows returns an error if it doesn't fit.
    unsafe {
        let mut token = HANDLE::default();
        OpenProcessToken(process, TOKEN_QUERY, &mut token).ok()?;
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
        result.ok()?;
        let sid = (*buf.as_ptr().cast::<TOKEN_MANDATORY_LABEL>()).Label.Sid;
        if !IsValidSid(sid).as_bool() {
            return None;
        }
        let index = (*GetSidSubAuthorityCount(sid)).checked_sub(1)?;
        Some(*GetSidSubAuthority(sid, index.into()))
    }
}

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
        classify(interactive, || {
            let hwnd = GetForegroundWindow();
            let pid = super::probe::pid_of(hwnd);
            if pid == 0 {
                return None;
            }
            let ours = integrity(GetCurrentProcess())?;
            let process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid).ok()?;
            let front = integrity(process);
            let unchanged = GetForegroundWindow() == hwnd && super::probe::pid_of(hwnd) == pid;
            let _ = CloseHandle(process);
            unchanged.then_some((ours, front?))
        })
    }
}

// A brief absence of a foreground HWND is normal during Alt+Tab. Idle
// observation tolerates it, but no input or upload gets a grace period.
const UNKNOWN_LIMIT: Duration = Duration::from_millis(200);
const PUMP_LIMIT: Duration = Duration::from_millis(500);
pub(super) const TICK_MS: u32 = 50;

struct State {
    heartbeat: Instant,
    unknown: Option<Instant>,
    stopped: Option<Reason>,
    retired: bool,
}

impl State {
    fn observe(&mut self, now: Instant, sample: Sample, dispatch: bool) -> Sample {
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
            Ok(()) => self.unknown = None,
            Err(Reason::Unknown)
                if !dispatch && now.saturating_duration_since(*self.unknown.get_or_insert(now)) < UNKNOWN_LIMIT => {}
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
                unknown: None,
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

    /// Passive sampling never grants permission for a later dispatch.
    pub fn poll(&self) -> Sample {
        self.observe(false)
    }

    pub fn check(&self) -> Sample {
        self.observe(true)
    }

    fn observe(&self, dispatch: bool) -> Sample {
        if let Some(reason) = self.reason() {
            return Err(reason);
        }
        let sample = (self.sample)();
        self.update(|state| state.observe(Instant::now(), sample, dispatch))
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
    fn brief_focus_gap_never_grants_dispatch_and_persistent_failure_stops() {
        let start = Instant::now();
        let mut state = State {
            heartbeat: start,
            unknown: None,
            stopped: None,
            retired: false,
        };
        let gap = Err(Reason::Unknown);
        assert_eq!(state.observe(start, gap, false), gap);
        assert_eq!(state.stopped, None);
        assert_eq!(state.observe(start, Ok(()), false), Ok(()));
        assert_eq!(state.observe(start, gap, false), gap);
        assert_eq!(state.observe(start + UNKNOWN_LIMIT, gap, false), gap);
        assert_eq!(state.observe(start + UNKNOWN_LIMIT, Ok(()), true), gap);
    }

    #[test]
    fn stalled_message_pump_is_distinct_from_an_idle_keyboard() {
        let now = Instant::now();
        let mut state = State {
            heartbeat: now,
            unknown: None,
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
                sample: || Err(Reason::Elevated),
                ..DesktopGuard::new()
            };
            match source {
                "writer" => assert_eq!(guard.check(), Err(Reason::Elevated)),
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
}
