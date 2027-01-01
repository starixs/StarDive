//! End to end on a real Windows desktop (the windows-latest runner): the real
//! backends against the Win32 fixture app. Single-screen full-screen capture,
//! desktop guard, native UIA inspection/actions, and the hooks seeing Esc twice.
//!
//! These inject input and capture the screen, so they only run when
//! FREEFALL_WINDOWS_E2E=1 (CI sets it); elsewhere they return at once.
#![cfg(windows)]

use std::io::{BufRead, BufReader};
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{Receiver, channel};
use std::time::{Duration, Instant};

use freefall_client_core::backend::{Accessibility, AxAction, CAPTURE_FRAME_HELD, Capture, Frame};
use freefall_client_core::privacy::{self, CaptureScope, TargetBinding};
use freefall_client_core::protocol::{AxElement, Mode};
use freefall_client_core::safety::{Decision, InputArbiter};
use freefall_windows::win;

const SECRET: &str = "fixture-secret-7f3a";

fn enabled() -> bool {
    if std::env::var("FREEFALL_WINDOWS_E2E").as_deref() != Ok("1") {
        eprintln!("skipped: set FREEFALL_WINDOWS_E2E=1 on a Windows desktop you can give to the test");
        return false;
    }
    true
}

struct Proc(Child);

impl Drop for Proc {
    fn drop(&mut self) {
        drop(self.0.stdin.take());
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

fn lines(child: &mut Child) -> Receiver<String> {
    let (tx, rx) = channel();
    let out = child.stdout.take().unwrap();
    std::thread::spawn(move || {
        for line in BufReader::new(out).lines().map_while(Result::ok) {
            if tx.send(line).is_err() {
                break;
            }
        }
    });
    rx
}

struct Fixture {
    _proc: Proc,
    pid: u32,
    out: Receiver<String>,
}

#[test]
fn desktop_guard_accepts_switching_between_ordinary_fixtures() {
    if !enabled() {
        return;
    }
    let a = launch_fixture(&["--guard-a"]);
    let b = launch_fixture(&["--guard-b"]);
    let monitor = win::monitor::Monitor::start().unwrap();
    for (label, fx) in [("A", &a), ("B", &b), ("A", &a)] {
        if std::env::var("FREEFALL_MANUAL_FOCUS").as_deref() == Ok("1") {
            // Interactive Windows can refuse a background test process's
            // SetForegroundWindow. Observe real activation without forcing it.
            eprintln!("Activate StarDive Fixture {label} (pid={})", fx.pid);
            let deadline = Instant::now() + Duration::from_secs(60);
            // SAFETY: read only the identity of the active window.
            while win::probe::pid_of(unsafe { windows::Win32::UI::WindowsAndMessaging::GetForegroundWindow() })
                != fx.pid
            {
                assert!(Instant::now() < deadline, "fixture {label} was not activated");
                std::thread::sleep(Duration::from_millis(20));
            }
        } else {
            foreground_fixture(fx, None);
        }
        eprintln!("Foreground {label} pid={}", fx.pid);
        assert_eq!(monitor.guard().check(), Ok(()));
        let output = Command::new(env!("CARGO_BIN_EXE_stardive-fixture"))
            .arg("--desktop-status")
            .output()
            .unwrap();
        assert!(output.status.success());
        assert_eq!(String::from_utf8(output.stdout).unwrap().trim(), "ordinary");
        assert!(!monitor.drain_with_status().1);
    }
}

/// Run the real probe on a fresh thread attached to our own empty,
/// non-input desktop. Never change the user's input desktop or open a
/// protected desktop. The owning monitor stays on the interactive desktop.
fn lose_input_desktop(guard: std::sync::Arc<win::desktop_guard::DesktopGuard>) {
    use windows::Win32::System::StationsAndDesktops::{
        CloseDesktop, CreateDesktopW, DESKTOP_CREATEWINDOW, DESKTOP_READOBJECTS, GetThreadDesktop, SetThreadDesktop,
    };
    use windows::Win32::System::Threading::GetCurrentThreadId;
    use windows::core::{HSTRING, PCWSTR};
    std::thread::spawn(move || {
        // SAFETY: this thread owns no windows or hooks. Restore its borrowed
        // desktop before closing the temporary handle, even if probing fails.
        unsafe {
            let thread = GetCurrentThreadId();
            let original = GetThreadDesktop(thread).unwrap();
            let name = HSTRING::from(format!("StarDiveFixture-{}-{thread}", std::process::id()));
            let owned = CreateDesktopW(
                &name,
                PCWSTR::null(),
                None,
                Default::default(),
                DESKTOP_CREATEWINDOW.0 | DESKTOP_READOBJECTS.0,
                None,
            )
            .unwrap();
            let result = SetThreadDesktop(owned).map(|_| guard.check());
            SetThreadDesktop(original).unwrap();
            CloseDesktop(owned).unwrap();
            assert_eq!(result.unwrap(), Err(win::desktop_guard::Reason::Desktop));
        }
    })
    .join()
    .unwrap();
}

#[test]
fn desktop_guard_blocks_native_writes_and_frames_after_input_desktop_loss_drive() {
    check_desktop_loss(false);
}

#[test]
fn desktop_guard_blocks_native_writes_and_frames_after_input_desktop_loss_background() {
    check_desktop_loss(true);
}

// A healthy guard can temporarily withhold the fixture's first frame.
// Retry only that response on the same monitor. A lost desktop must
// still reject the very first grab in the negative check below.
fn fixture_frame(capture: &mut dyn Capture, plan: &privacy::CapturePlan) -> Result<Frame, String> {
    let deadline = Instant::now() + Duration::from_secs(2);
    loop {
        let result = capture.grab(1, plan);
        if !matches!(&result, Err(reason) if reason == CAPTURE_FRAME_HELD) {
            return result;
        }
        let remaining = deadline.saturating_duration_since(Instant::now());
        std::thread::sleep(remaining.min(Duration::from_millis(16)));
        if Instant::now() >= deadline {
            return result;
        }
    }
}

// A Win32 focus check and a successful screen grab do not establish that
// the UIA provider has published the fixture's controls. Both handles must
// belong to the same read: each call to tree replaces the action cache.
fn fixture_pair(table: &[AxElement]) -> Option<(&AxElement, &AxElement)> {
    let field = table.iter().find(|e| e.role == "field" && e.enabled != Some(false))?;
    let button = table
        .iter()
        .find(|e| e.role == "button" && e.title.as_deref() == Some("Press me") && e.enabled != Some(false))?;
    Some((field, button))
}

fn fixture_controls(
    ax: &mut dyn Accessibility,
    target: TargetBinding,
    region: [f64; 4],
    size: [u32; 2],
    guard: &win::desktop_guard::DesktopGuard,
) -> (AxElement, AxElement) {
    let deadline = Instant::now() + Duration::from_secs(2);
    let mut reads = 0;
    loop {
        // Wait only for fixture readiness, before simulating desktop loss.
        // A real guard or target error ends the test immediately. No input
        // is repeated, and the negative checks below still run exactly once.
        guard.check().expect("desktop lost before reading fixture controls");
        let tree = ax.tree(target, region, size).expect("cannot read fixture controls");
        guard.check().expect("desktop lost while reading fixture controls");
        reads += 1;
        let (table, truncated) = privacy::element_table(&tree, target, size);
        assert!(!truncated, "incomplete fixture control table");
        if let Some((field, button)) = fixture_pair(&table) {
            eprintln!("fixture controls ready after {reads} UIA read(s)");
            return (field.clone(), button.clone());
        }
        let remaining = deadline.saturating_duration_since(Instant::now());
        assert!(
            !remaining.is_zero(),
            "fixture UIA controls not ready after {reads} reads (elements={}, fields={}, buttons={})",
            table.len(),
            table.iter().filter(|e| e.role == "field").count(),
            table.iter().filter(|e| e.role == "button").count(),
        );
        std::thread::sleep(remaining.min(Duration::from_millis(16)));
    }
}

#[test]
fn fixture_requires_both_enabled_controls_from_one_snapshot() {
    let field = AxElement {
        role: "field".into(),
        ..Default::default()
    };
    let mut button = AxElement {
        role: "button".into(),
        title: Some("Press me".into()),
        ..Default::default()
    };
    assert!(fixture_pair(&[]).is_none());
    assert!(fixture_pair(std::slice::from_ref(&field)).is_none());
    assert!(fixture_pair(std::slice::from_ref(&button)).is_none());
    assert!(fixture_pair(&[field.clone(), button.clone()]).is_some());
    button.enabled = Some(false);
    assert!(fixture_pair(&[field, button]).is_none());
}

fn check_desktop_loss(background: bool) {
    if !enabled() {
        return;
    }
    use win::{desktop_guard::Reason, monitor::Monitor};
    let _com = win::init().unwrap();
    // The fixture reports its PID before we know who owns foreground focus.
    // Give the real capture guard a verifiable, ordinary control before the
    // monitor starts. Neither execution mode may activate a window for us.
    const NAME_ID: i32 = 1; // src/bin/fixture.rs
    let fx = launch_fixture(&["--arrow-edit"]);
    foreground_fixture(&fx, Some(NAME_ID));
    let target = TargetBinding {
        pid: fx.pid,
        start_time: win::probe::start_time(fx.pid).unwrap(),
    };
    let mut b = win::backends(background).unwrap();
    let scope = CaptureScope::FullScreen { display: 1 };
    let bounds = b.capture.display_bounds(1).unwrap();
    let plan = privacy::plan_capture(&scope, bounds);
    let monitor = Monitor::start().unwrap();
    let guard = monitor.guard();
    guard.check().unwrap();
    let frame = fixture_frame(b.capture.as_mut(), &plan).unwrap();
    assert_eq!(&frame.jpeg[..2], &[0xFF, 0xD8]);
    let size = [frame.width, frame.height];
    let (ref field, ref button) = fixture_controls(b.ax.as_mut(), target, plan.region, size, &guard);
    let receive = || fx.out.recv_timeout(Duration::from_secs(5)).unwrap();
    b.ax.act(target, field, &AxAction::Insert("safe".into())).unwrap();
    b.ax.act(target, button, &AxAction::Press).unwrap();
    assert_eq!(receive(), "pressed name=safe");

    // Refresh the cached value so a stale-target fence cannot mask a missing stop.
    let (ref field, ref button) = fixture_controls(b.ax.as_mut(), target, plan.region, size, &guard);
    lose_input_desktop(guard.clone());
    // Already back on the normal desktop. The old run must stay stopped.
    assert_eq!(guard.check(), Err(Reason::Desktop));
    let (events, lost) = monitor.drain_with_status();
    assert!(lost && events.len() >= 2);
    for (element, action) in [(field, AxAction::Insert("stale".into())), (button, AxAction::Press)] {
        let error = b.ax.act(target, element, &action).unwrap_err();
        assert!(
            error == "mode_unavailable: stopped" || error == Reason::Desktop.message(),
            "{error}"
        );
    }
    assert_eq!(
        b.capture.grab(1, &plan).err().as_deref(),
        Some(Reason::Desktop.message())
    );
    drop(monitor);

    let fresh = Monitor::start().unwrap();
    fresh.guard().check().unwrap();
    assert_eq!(guard.check(), Err(Reason::Desktop));
    // A new, explicit action on the same real form proves that neither
    // the late insertion nor the late button press reached the receiver.
    b.ax.act(target, field, &AxAction::Insert("-new".into())).unwrap();
    b.ax.act(target, button, &AxAction::Press).unwrap();
    assert_eq!(receive(), "pressed name=safe-new");
    assert!(fx.out.try_recv().is_err());
    let restored = fixture_frame(b.capture.as_mut(), &plan).unwrap();
    assert_eq!(&restored.jpeg[..2], &[0xFF, 0xD8]);
    eprintln!(
        "pid={} background={background} initial=safe stopped=Desktop late_writes=0 late_grabs=0 fresh=safe-new",
        fx.pid
    );
}

fn fixture() -> Fixture {
    launch_fixture(&[])
}

/// Win32 can give an inactive thread a local focus while UI Automation still
/// reports no keyboard focus. Only these tests need an active fixture window.
fn foreground_fixture(fx: &Fixture, focused_control: Option<i32>) {
    use windows::Win32::UI::WindowsAndMessaging::{
        GUITHREADINFO, GetDlgCtrlID, GetForegroundWindow, GetGUIThreadInfo, SetForegroundWindow,
    };

    let window = win::probe::raw_windows()
        .into_iter()
        .find(|w| w.pid == fx.pid && w.visible && w.class == "FreefallFixture")
        .expect("the test window was not created");
    let root = win::probe::hwnd(window.hwnd);
    // SAFETY: only the fixture launched for this test can be brought forward.
    // Do not try to force activation if Windows denies the request.
    unsafe {
        assert_eq!(win::probe::pid_of(root), fx.pid);
        let activated = GetForegroundWindow() == root || SetForegroundWindow(root).as_bool();
        let deadline = Instant::now() + Duration::from_secs(2);
        loop {
            let mut info = GUITHREADINFO {
                cbSize: size_of::<GUITHREADINFO>() as u32,
                ..Default::default()
            };
            if GetForegroundWindow() == root
                && focused_control.is_none_or(|id| {
                    GetGUIThreadInfo(0, &mut info).is_ok()
                        && info.hwndActive == root
                        && win::probe::pid_of(info.hwndFocus) == fx.pid
                        && GetDlgCtrlID(info.hwndFocus) == id
                })
            {
                return;
            }
            assert!(
                Instant::now() < deadline,
                "fixture did not receive foreground focus (requested={activated}, foreground={}, control={focused_control:?})",
                GetForegroundWindow() == root
            );
            std::thread::sleep(Duration::from_millis(16));
        }
    }
}

fn launch_fixture(args: &[&str]) -> Fixture {
    let mut child = Command::new(env!("CARGO_BIN_EXE_stardive-fixture"))
        .args(args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .expect("start the fixture");
    let out = lines(&mut child);
    let ready = out.recv_timeout(Duration::from_secs(10)).expect("fixture not ready");
    let pid = ready
        .strip_prefix("ready pid=")
        .and_then(|p| p.parse().ok())
        .unwrap_or_else(|| panic!("{ready:?}"));
    Fixture {
        _proc: Proc(child),
        pid,
        out,
    }
}

#[test]
fn full_screen_capture_sends_the_primary_display() {
    if !enabled() {
        return;
    }
    // Each step is logged first, so a crash in native code names its call.
    eprintln!("capture e2e: backends");
    let _com_apartment = win::init().unwrap();
    let mut b = win::backends(false).unwrap();
    let bounds = b.capture.display_bounds(1).unwrap();
    eprintln!("capture e2e: display 1 is {bounds:?}, grabbing");
    let plan = privacy::plan_capture(&CaptureScope::FullScreen { display: 1 }, bounds);
    let f = b.capture.grab(1, &plan).unwrap();
    eprintln!("capture e2e: frame {}x{}", f.width, f.height);
    assert_eq!(&f.jpeg[..2], &[0xFF, 0xD8]);
    assert!(f.width as f64 <= bounds[2] && f.width <= 1920 && f.height > 0);
}

/// Use the real full-screen mapping and both input paths. The frame stays in
/// memory. Only the test fixture's Name field and button may receive input.
#[test]
#[ignore = "starts Calculator on the selected display, verifies real foreground and only reads its buttons"]
fn activate_windows_calculator() {
    use windows::Win32::UI::WindowsAndMessaging::GetForegroundWindow;
    assert!(std::env::var_os("STARDIVE_DISPLAY").is_some());
    let _com = win::init().unwrap();
    let mut b = win::backends(false).unwrap();
    let display = b
        .capture
        .displays()
        .into_iter()
        .find(|d| d.origin == [0., 0.])
        .unwrap()
        .id;
    let region = b.capture.display_bounds(display).unwrap();
    b.input.open_app("计算器").unwrap();
    for _ in 0..20 {
        // SAFETY: foreground read-only query. Never inspect any other app.
        let front = unsafe { GetForegroundWindow() };
        let pid = win::probe::owner_of(front).0;
        if win::probe::image_path(pid).is_some_and(|p| p.to_ascii_lowercase().ends_with("\\calculatorapp.exe")) {
            let info = b.ax.inspect(None, region, [1280, 720]).unwrap();
            if info
                .elements
                .iter()
                .any(|e| e.role == "button" && e.title.as_deref().is_some_and(|s| matches!(s, "七" | "7" | "Seven")))
            {
                assert!(info.elements.iter().all(|e| e.n.is_none() && e.value.is_none()));
                eprintln!("activation verified: CalculatorApp in foreground with visible numeral 7");
                return;
            }
        }
        std::thread::sleep(Duration::from_millis(150));
    }
    panic!("no foreground calculator button proof");
}

#[test]
fn inspect_visible_native_controls() {
    if !enabled() {
        return;
    }
    let _com = win::init().unwrap();
    let mut b = win::backends(false).unwrap();
    let display = b
        .capture
        .displays()
        .into_iter()
        .find(|d| d.origin == [0., 0.])
        .unwrap()
        .id;
    let region = b.capture.display_bounds(display).unwrap();
    for _ in 0..2 {
        let fx = fixture();
        let target = TargetBinding {
            pid: fx.pid,
            start_time: win::probe::start_time(fx.pid).unwrap(),
        };
        for scope in [Some(target), None] {
            if scope.is_none() {
                foreground_fixture(&fx, None);
                let foreground = unsafe { windows::Win32::UI::WindowsAndMessaging::GetForegroundWindow() };
                assert_eq!(win::probe::pid_of(foreground), fx.pid, "fixture not foreground");
            }
            let info = b.ax.inspect(scope, region, [1280, 720]).unwrap();
            assert_eq!(info.windows.len(), 1);
            assert!(
                info.elements
                    .iter()
                    .any(|e| e.title.as_deref() == Some("Press me") && e.role == "button")
            );
            assert!(!format!("{:?}", info.elements).contains(SECRET));
            if scope.is_none() {
                assert!(info.elements.iter().all(|e| e.value.is_none() && e.n.is_none()));
            }
            eprintln!(
                "native inspect bound={} controls={} secret=false",
                scope.is_some(),
                info.elements.len()
            );
        }
    }
}

#[test]
fn whole_screen_fixture_clicks() {
    use freefall_client_core::{lines, plan};
    use windows::Win32::Foundation::POINT;
    use windows::Win32::UI::WindowsAndMessaging::{
        GUITHREADINFO, GetCursorPos, GetDlgCtrlID, GetForegroundWindow, GetGUIThreadInfo, GetWindowThreadProcessId,
        SetCursorPos, WindowFromPoint,
    };
    if !enabled() || std::env::var("STARDIVE_FIXTURE_SCREEN").as_deref() != Ok("1") {
        return;
    }
    let _com = win::init().unwrap();
    let mut b = win::backends(false).unwrap();
    let display = b
        .capture
        .displays()
        .into_iter()
        .find(|d| d.origin == [0., 0.])
        .unwrap()
        .id;
    let region = b.capture.display_bounds(display).unwrap();
    let fx = launch_fixture(&["--fullscreen-fixture"]);
    std::thread::sleep(Duration::from_millis(350));
    let scope = CaptureScope::FullScreen { display };
    let capture = privacy::plan_capture(&scope, region);
    let frame = b.capture.grab(display, &capture).unwrap();
    assert!(frame.jpeg.starts_with(&[0xff, 0xd8]));
    let mapping = plan::Mapping {
        region,
        frame: [frame.width, frame.height],
    };
    eprintln!("display={display} frame={:?} region={region:?}", mapping.frame);
    drop(frame);
    let px = (170. * mapping.frame[0] as f64 / region[2]) as i64;
    let py = (127. * mapping.frame[1] as f64 / region[3]) as i64;
    let events = plan::plan(&lines::parse(&format!("click {px} {py}")).unwrap(), &mapping).unwrap();
    let (x, y) = mapping.to_global(px, py).unwrap();
    let at = POINT {
        x: x.floor() as i32,
        y: y.floor() as i32,
    };
    let mut original = POINT::default();
    // SAFETY: the output pointer lives until the call returns.
    unsafe { GetCursorPos(&mut original).unwrap() };
    let field_y = (25. * mapping.frame[1] as f64 / region[3]) as i64;
    let focus = plan::plan(&lines::parse(&format!("click {px} {field_y}")).unwrap(), &mapping).unwrap();
    let field = POINT {
        x: at.x,
        y: mapping.to_global(px, field_y).unwrap().1.floor() as i32,
    };
    let checked_child = |point, expected| {
        let mut pid = 0;
        // SAFETY: queries on the child window under the mapped point.
        unsafe {
            let child = WindowFromPoint(point);
            let thread = GetWindowThreadProcessId(child, Some(&mut pid));
            assert_eq!((pid, GetDlgCtrlID(child)), (fx.pid, expected), "test window obscured");
            (child, thread)
        }
    };
    let mut expected = String::from("pressed name=");
    for (mode, word) in [(Mode::Background, "甲"), (Mode::Drive, "乙")] {
        let (edit, thread) = checked_child(field, 1);
        b.input.post(&focus, mode, None).unwrap();
        std::thread::sleep(Duration::from_millis(100));
        let mut gui = GUITHREADINFO {
            cbSize: std::mem::size_of::<GUITHREADINFO>() as u32,
            ..Default::default()
        };
        // SAFETY: query the test thread and verify focus before typing.
        unsafe {
            GetGUIThreadInfo(thread, &mut gui).unwrap();
            assert_eq!(gui.hwndFocus, edit, "fixture edit lost focus");
            if mode == Mode::Drive {
                assert_eq!(GetWindowThreadProcessId(GetForegroundWindow(), None), thread);
            }
        }
        let typing = plan::plan(&lines::parse(&format!("type \"{word}\"")).unwrap(), &mapping).unwrap();
        b.input.post(&typing, mode, None).unwrap();
        expected.push_str(word);
        checked_child(at, 3);
        let via = b.input.post(&events, mode, None).unwrap();
        assert_eq!(fx.out.recv_timeout(Duration::from_secs(2)).unwrap(), expected);
        eprintln!("{mode:?} via {via}: fixture confirmed Unicode input and button press");
        if mode == Mode::Drive {
            let mut actual = POINT::default();
            // SAFETY: read the physical position after the target independently acknowledged the button.
            unsafe { windows::Win32::UI::WindowsAndMessaging::GetPhysicalCursorPos(&mut actual).unwrap() };
            let error = (actual.x - at.x, actual.y - at.y);
            eprintln!("physical hotspot error={error:?}");
            assert_eq!(error, (0, 0));
        }
        assert!(b.input.held().is_empty());
        let after = b.capture.grab(display, &capture).unwrap();
        assert_eq!([after.width, after.height], mapping.frame);
    }
    // A real overlapping process must not receive events intended for the obscured window.
    let bound = TargetBinding {
        pid: fx.pid,
        start_time: win::probe::start_time(fx.pid).unwrap(),
    };
    let cover = launch_fixture(&["--fullscreen-fixture"]);
    std::thread::sleep(Duration::from_millis(300));
    let mut top = 0;
    // SAFETY: read-only hit-test, both windows belong to this test.
    unsafe { GetWindowThreadProcessId(WindowFromPoint(at), Some(&mut top)) };
    assert_eq!(top, cover.pid);
    assert!(
        b.input
            .post(&events, Mode::Background, Some(bound))
            .unwrap_err()
            .starts_with("off_target_window")
    );
    assert!(cover.out.recv_timeout(Duration::from_millis(100)).is_err());
    assert!(fx.out.recv_timeout(Duration::from_millis(100)).is_err());
    eprintln!("occluded receiver rejected, no button event in either fixture");
    drop(cover);
    // SAFETY: restore only if the user has not moved away from the test button.
    unsafe {
        let mut now = POINT::default();
        GetCursorPos(&mut now).unwrap();
        if (now.x - at.x).abs() <= 1 && (now.y - at.y).abs() <= 1 {
            SetCursorPos(original.x, original.y).unwrap();
        }
    }
}

/// Opening capture on a second thread must not fault: each thread has its own
/// apartment, and the WinRT statics must be activated per call, not through a
/// process-wide cache that holds a pointer one apartment owns. (Regression:
/// `GraphicsCaptureSession::IsSupported()` crashed with c0000005 on the second
/// thread on Windows 11 26200.)
#[test]
fn capture_opens_on_a_second_thread() {
    if !enabled() {
        return;
    }
    let open = || {
        std::thread::spawn(|| {
            let _com_apartment = win::init().unwrap();
            win::backends(false).map(|_| ()).unwrap();
        })
    };
    open().join().unwrap();
    open().join().unwrap();
}

#[test]
fn the_hooks_see_the_users_escape_twice_and_ignore_the_agents() {
    if !enabled() {
        return;
    }
    use windows::Win32::UI::Input::KeyboardAndMouse::{
        INPUT, INPUT_0, INPUT_KEYBOARD, KEYBD_EVENT_FLAGS, KEYBDINPUT, KEYEVENTF_KEYUP, SendInput, VK_ESCAPE,
    };
    let monitor = win::monitor::Monitor::start().unwrap();
    let esc = |extra: usize| {
        let key = |flags| INPUT {
            r#type: INPUT_KEYBOARD,
            Anonymous: INPUT_0 {
                ki: KEYBDINPUT {
                    wVk: VK_ESCAPE,
                    wScan: 0,
                    dwFlags: flags,
                    time: 0,
                    dwExtraInfo: extra,
                },
            },
        };
        let inputs = [key(KEYBD_EVENT_FLAGS(0)), key(KEYEVENTF_KEYUP)];
        // SAFETY: two initialized keyboard records.
        unsafe { SendInput(&inputs, size_of::<INPUT>() as i32) };
        std::thread::sleep(Duration::from_millis(50));
    };
    // The agent's own Esc (tagged) twice: ignored.
    esc(freefall_windows::keys::EXTRA_INFO);
    esc(freefall_windows::keys::EXTRA_INFO);
    std::thread::sleep(Duration::from_millis(200));
    let mut a = InputArbiter::new();
    let decisions: Vec<Decision> = monitor.drain().into_iter().map(|e| a.observe(e, true)).collect();
    assert!(!decisions.is_empty(), "the hooks saw nothing");
    assert!(decisions.iter().all(|d| *d == Decision::Ignore), "{decisions:?}");
    // The same keys untagged (as if the user pressed them): Esc twice stops everything.
    esc(0);
    esc(0);
    std::thread::sleep(Duration::from_millis(200));
    let decisions: Vec<Decision> = monitor.drain().into_iter().map(|e| a.observe(e, true)).collect();
    assert!(decisions.contains(&Decision::KillAll), "{decisions:?}");
}

/// Drive mode is not reachable from the binary yet (runner.rs refuses it);
/// this drives the real input backend directly on the runner's desktop.
#[test]
fn drive_holds_are_tracked_released_and_kept_on_the_target() {
    if !enabled() {
        return;
    }
    use freefall_client_core::plan::PlannedEvent;
    use windows::Win32::UI::Input::KeyboardAndMouse::GetAsyncKeyState;
    let _com_apartment = win::init().unwrap();
    let fx = fixture();
    let target = TargetBinding {
        pid: fx.pid,
        start_time: win::probe::start_time(fx.pid).unwrap(),
    };
    let mut b = win::backends(false).unwrap();
    // SAFETY: reads key state only.
    let lshift_down = || unsafe { GetAsyncKeyState(0xA0) } < 0;

    // Full screen drive: hold shift, then a second post is not blocked by
    // the agent's own shift (the modifier guard leaves it out).
    let hold = [PlannedEvent::KeyDown { key: "shift".into() }];
    assert_eq!(b.input.post(&hold, Mode::Drive, None).unwrap(), "hid-events");
    assert!(lshift_down());
    assert_eq!(b.input.held(), ["shift"]);
    assert!(
        b.input
            .post(&[PlannedEvent::Sleep { ms: 1 }], Mode::Drive, None)
            .is_ok(),
        "own hold is not the user's"
    );
    // Esc twice, takeover and exit all go through release_all.
    assert_eq!(b.input.release_all().unwrap(), ["shift"]);
    assert!(!lshift_down(), "shift is up again");
    assert!(b.input.held().is_empty());

    // Private mode drive: a point far outside the fixture's window is refused
    // before anything is sent (the fixture sits at 120,120, 440x200).
    let away = [
        PlannedEvent::MouseMove { x: 5.0, y: 5.0 },
        PlannedEvent::MouseDown {
            button: freefall_client_core::lines::Button::Left,
        },
    ];
    assert!(
        b.input
            .post(&away, Mode::Drive, Some(target))
            .unwrap_err()
            .contains("off_target_window")
    );
    assert!(b.input.held().is_empty(), "nothing went down");
}

#[test]
#[ignore = "real Windows desktop latency and frame benchmark"]
fn benchmark_frame_edge_placement_and_change_detection() {
    use freefall_windows::{frame, win::jpeg::Jpeg};

    let _com = win::init().unwrap();

    // 1. Compare 1920 vs 1280 downscale + WIC JPEG encode on a real 1920x1080 BGRA frame.
    let mut b_screen = win::backends(false).unwrap();
    let bounds = b_screen.capture.display_bounds(1).unwrap();
    let plan = privacy::plan_capture(&CaptureScope::FullScreen { display: 1 }, bounds);
    let t_grab = Instant::now();
    let f1280 = b_screen.capture.grab(1, &plan).unwrap();
    let grab_ms = t_grab.elapsed().as_secs_f64() * 1000.0;
    assert_eq!(frame::MAX_EDGE, 1280);
    assert!(f1280.width.max(f1280.height) <= 1280);

    // Build a realistic patterned 1920x1080 image to measure exact fit+JPEG encode 1920 vs 1280.
    let mut src = frame::Bgra::black(1920, 1080);
    for y in 0..1080usize {
        for x in 0..1920usize {
            let i = (y * 1920 + x) * 4;
            src.data[i] = ((x * 7 + y * 3) & 255) as u8;
            src.data[i + 1] = ((x * 3 + y * 11) & 255) as u8;
            src.data[i + 2] = (((x ^ y) * 5) & 255) as u8;
        }
    }
    let enc = Jpeg::new().unwrap();
    let mut t1920_ms = 0.0;
    let mut t1280_ms = 0.0;
    let mut bytes_1920 = 0usize;
    let mut bytes_1280 = 0usize;
    for _ in 0..5 {
        let s = Instant::now();
        let fitted = frame::fit(src.clone(), 1920);
        let j = enc.encode(&fitted).unwrap();
        t1920_ms += s.elapsed().as_secs_f64() * 1000.0;
        bytes_1920 = j.len();

        let s = Instant::now();
        let fitted = frame::fit(src.clone(), 1280);
        let j = enc.encode(&fitted).unwrap();
        t1280_ms += s.elapsed().as_secs_f64() * 1000.0;
        bytes_1280 = j.len();
    }
    eprintln!(
        "BENCH_FRAME live_frame={}x{} live_jpeg_kb={:.1} live_grab_ms={:.2} | 1920_encode_ms={:.2} ({:.1} KB) -> 1280_encode_ms={:.2} ({:.1} KB)",
        f1280.width,
        f1280.height,
        f1280.jpeg.len() as f64 / 1024.0,
        grab_ms,
        t1920_ms / 5.0,
        bytes_1920 as f64 / 1024.0,
        t1280_ms / 5.0,
        bytes_1280 as f64 / 1024.0,
    );

    // 2. Real WGC change-gated frame detection latency on full screen after a UIA SetValue paint.
    let fx = launch_fixture(&[]);
    let target = TargetBinding {
        pid: fx.pid,
        start_time: win::probe::start_time(fx.pid).unwrap(),
    };
    let first = b_screen.capture.grab(1, &plan).unwrap();
    let tree = b_screen
        .ax
        .tree(target, plan.region, [first.width, first.height])
        .unwrap();
    let (table, _) = privacy::element_table(&tree, target, [first.width, first.height]);
    let field = table.iter().find(|e| e.role == "field").unwrap();
    // Drain any initial compositor settle frames, then mutate the UI via UIA and time has_pending_frame().
    std::thread::sleep(Duration::from_millis(200));
    let _ = b_screen.capture.grab(1, &plan).unwrap();
    let idle_pending = b_screen.capture.has_pending_frame();

    let t_mutate = Instant::now();
    b_screen
        .ax
        .act(target, field, &AxAction::Insert("fast-frame-check".into()))
        .unwrap();
    let mut detected_ms = None;
    let wait_until = Instant::now() + Duration::from_secs(1);
    while Instant::now() < wait_until {
        if b_screen.capture.has_pending_frame() {
            detected_ms = Some(t_mutate.elapsed().as_secs_f64() * 1000.0);
            break;
        }
        std::thread::sleep(Duration::from_millis(10));
    }
    eprintln!(
        "BENCH_CHANGE_GATE idle_pending={} detected_ms={:?} (vs old 1000ms heartbeat)",
        idle_pending, detected_ms
    );
    assert!(!idle_pending, "idle window should not report pending frame");
    assert!(detected_ms.is_some(), "WGC should detect UI paint within 1s");
}
