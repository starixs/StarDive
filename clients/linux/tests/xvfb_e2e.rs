//! The real Linux single-screen backends against Xvfb and GTK fixture windows.
//! Run by `clients/linux/scripts/e2e.sh`, which starts Xvfb on a Linux machine
//! (CI: ubuntu-latest). Skipped unless FREEFALL_LINUX_E2E=1, and compiled only
//! on Linux.
//!
//! Everything happens on the virtual X server: nothing on a real screen is
//! captured, and XTest only types into Xvfb.

#![cfg(target_os = "linux")]

use std::io::{BufRead, BufReader};
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use freefall_client_core::backend::{Capture, Input};
use freefall_client_core::plan::PlannedEvent;
use freefall_client_core::privacy::{CaptureScope, plan_capture};
use freefall_client_core::protocol::Mode;
use freefall_client_core::runner::{self, Args, RunHooks};
use freefall_client_core::safety::{EVENT_TAG, UserEventKind};
use freefall_linux::monitor::ChannelMonitor;
use freefall_linux::x11::{X11, X11Capture, XTestInput, start_monitor};

fn enabled() -> bool {
    if std::env::var("FREEFALL_LINUX_E2E").as_deref() == Ok("1") {
        return true;
    }
    eprintln!("skipped: run clients/linux/scripts/e2e.sh (sets FREEFALL_LINUX_E2E=1)");
    false
}

fn wait_for(what: &str, mut ok: impl FnMut() -> bool) {
    let deadline = Instant::now() + Duration::from_secs(5);
    while Instant::now() < deadline {
        if ok() {
            return;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    panic!("timed out waiting for {what}");
}

fn is_red(p: &[u8]) -> bool {
    p[0] > 150 && p[1] < 100 && p[2] < 100
}

#[test]
fn xvfb_end_to_end() {
    if !enabled() {
        return;
    }

    // 1. Single display full screen.
    let mut full = X11Capture::new(X11::connect().unwrap());
    let displays = full.displays();
    assert_eq!(displays.len(), 1);
    let bounds = full.display_bounds(1).unwrap();
    assert_eq!(bounds, [0.0, 0.0, 1280.0, 800.0]);

    // 2. Full screen capture: the whole display, other apps included.
    let plan = plan_capture(&CaptureScope::FullScreen { display: 1 }, bounds);
    let canvas = full.grab_canvas(1, &plan).unwrap();
    assert_eq!((canvas.width, canvas.height), (1280, 800));
    assert!(
        canvas.rgb.chunks(3).any(is_red),
        "the other app shows in a full-screen frame"
    );
    let frame = full.grab(1, &plan).unwrap();
    assert_eq!(&frame.jpeg[..2], &[0xff, 0xd8]);

    // 3. Esc twice monitor: XInput2 raw events arrive, and XTest (agent)
    //    input is tagged so it never counts as the user's.
    let (mut monitor, tx) = ChannelMonitor::new();
    start_monitor(tx).unwrap();
    std::thread::sleep(Duration::from_millis(200));
    let mut xtest = XTestInput::new(X11::connect().unwrap()).unwrap();
    let esc = [
        PlannedEvent::KeyDown { key: "escape".into() },
        PlannedEvent::KeyUp { key: "escape".into() },
    ];
    xtest.post(&esc, Mode::Drive, None).unwrap();
    let mut seen = Vec::new();
    wait_for("the raw Escape", || {
        seen.extend(monitor.drain());
        seen.iter().any(|u| u.kind == UserEventKind::KeyDown { escape: true })
    });
    assert!(
        seen.iter().all(|u| u.tag == EVENT_TAG),
        "XTest input is tagged as the agent's: {seen:?}"
    );

    // 4. The whole client against the real brain (fake model), single-screen mode.
    if let Ok(python) = std::env::var("FREEFALL_PYTHON") {
        let root = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("..").join("..");
        let fixture = PathBuf::from(std::env::var_os("FREEFALL_FIXTURE_STATUS").unwrap());
        let data = fixture.parent().unwrap().join("brain");
        std::fs::create_dir_all(&data).unwrap();
        let script = data.join("linux-e2e-script.txt");
        std::fs::write(&script, "say \"Single screen ready.\"\ndone \"ok\"\n").unwrap();
        let mut brain = Command::new(python)
            .arg(root.join("clients/scripts/fake_brain.py"))
            .args(["--provider", "fake:scripted", "--data-dir"])
            .arg(&data)
            .env("FREEFALL_FAKE_SCRIPT_FILE", &script)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        let mut line = String::new();
        BufReader::new(brain.stdout.take().unwrap())
            .read_line(&mut line)
            .unwrap();
        let port = line.trim().strip_prefix("PORT ").unwrap().to_string();
        let real = freefall_linux::real_backends(Mode::Drive).unwrap();
        let args = Args {
            brain: format!("ws://127.0.0.1:{port}/v1/session"),
            text: Some("describe the screen".into()),
            mode: Mode::Drive,
            fake: false,
            seconds: 20,
            stay: 0,
            yes: false,
        };
        assert!(real.monitor.is_some(), "the XInput2 monitor started");
        let monitor = freefall_linux::require_monitor(Mode::Drive, real.monitor).unwrap();
        let hooks = RunHooks {
            user_events: freefall_linux::user_monitor(monitor),
            // Xvfb: a virtual screen, nothing of this computer.
            consent: None,
            owner_token: None,
        };
        let out = runner::run_with(freefall_linux::CLIENT_NAME, &args, real.backends, hooks).unwrap();
        drop(brain.stdin.take());
        let _ = brain.wait();
        assert!(out[0].starts_with("session "), "{out:?}");
        assert!(!out.iter().any(|l| l.contains("timed out")), "{out:?}");
    }
}
