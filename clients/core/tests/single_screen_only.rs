//! TDD regression tests for single-screen-only cleanup & strict cross-display isolation.

use std::time::Duration;

use freefall_client_core::backend::{Backends, Capture, Frame};
use freefall_client_core::fakes::{FIXTURE_JPEG, FIXTURE_SIZE, FakeAccessibility, FakeInput, FakeProbe};
use freefall_client_core::media;
use freefall_client_core::privacy::{CapturePlan, CaptureScope};
use freefall_client_core::protocol::{DisplayInfo, Envelope, Mode, Point, ev};
use freefall_client_core::runner;
use freefall_client_core::session::{Client, ClientConfig};
use freefall_client_core::transport::{Incoming, MemTransport, Transport, mem_pair};
use serde_json::{Value, json};

struct TwoDisplayCapture {
    displays: Vec<DisplayInfo>,
    selected: u32,
}

impl TwoDisplayCapture {
    fn new(selected: u32) -> Self {
        Self {
            displays: vec![
                DisplayInfo {
                    id: 1,
                    width_pt: 1920.0,
                    height_pt: 1080.0,
                    scale: 1.0,
                    origin: [0.0, 0.0],
                },
                DisplayInfo {
                    id: 2,
                    width_pt: 1920.0,
                    height_pt: 1080.0,
                    scale: 1.0,
                    origin: [1920.0, 0.0],
                },
            ],
            selected,
        }
    }
}

impl Capture for TwoDisplayCapture {
    fn selected_display(&self) -> Option<u32> {
        Some(self.selected)
    }

    fn displays(&self) -> Vec<DisplayInfo> {
        self.displays.clone()
    }

    fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
        self.displays
            .iter()
            .find(|d| d.id == display)
            .map(|d| [d.origin[0], d.origin[1], d.width_pt, d.height_pt])
    }

    fn grab(&mut self, _display: u32, _plan: &CapturePlan) -> Result<Frame, String> {
        Ok(Frame {
            jpeg: FIXTURE_JPEG.to_vec(),
            width: FIXTURE_SIZE[0],
            height: FIXTURE_SIZE[1],
        })
    }
}

fn recv_json(peer: &mut MemTransport) -> Envelope {
    match peer.recv(Duration::from_secs(1)).unwrap().unwrap() {
        Incoming::Text(t) => serde_json::from_str(&t).unwrap(),
        other => panic!("expected text envelope, got {other:?}"),
    }
}

fn send_created(peer: &mut MemTransport) {
    let created = Envelope {
        kind: ev::SESSION_CREATED.into(),
        id: None,
        session: Some("s1".into()),
        ts: 0.0,
        data: json!({"session": "s1", "brain": "fake", "provider": "local:fake"}),
    };
    peer.send_text(serde_json::to_string(&created).unwrap()).unwrap();
}

fn start_two_display(selected: u32, mode: Mode) -> (Client<MemTransport>, MemTransport, Value) {
    let (client_t, mut peer) = mem_pair();
    let backends = Backends {
        capture: Box::new(TwoDisplayCapture::new(selected)),
        ax: Box::new(FakeAccessibility::default()),
        input: Box::new(FakeInput::default()),
        probe: Box::new(FakeProbe::default()),
        overlay: None,
    };
    let mut cfg = ClientConfig::new("stardive-windows/0.1");
    cfg.mode = mode;
    cfg.scope = CaptureScope::FullScreen { display: selected };
    let mut client = Client::new(cfg, client_t, backends);
    send_created(&mut peer);
    client.start(Duration::from_secs(1)).unwrap();
    let create = recv_json(&mut peer);
    assert_eq!(create.kind, ev::SESSION_CREATE);
    (client, peer, create.data)
}

#[test]
fn two_display_setup_reports_only_selected_display_and_no_forbidden_capabilities() {
    for selected in [1_u32, 2_u32] {
        for mode in [Mode::Drive, Mode::Background] {
            let (_client, _peer, create) = start_two_display(selected, mode);
            let displays = create["displays"].as_array().expect("displays array");
            assert_eq!(
                displays.len(),
                1,
                "selecting display {selected} must report ONLY 1 display, got: {displays:?}"
            );
            assert_eq!(displays[0]["id"], json!(selected));
            assert!(create.get("target_app").is_none() || create["target_app"].is_null());
            assert!(create.get("capture").is_none() || create["capture"].is_null());
            let caps: Vec<&str> = create["capabilities"]
                .as_array()
                .unwrap()
                .iter()
                .filter_map(|v| v.as_str())
                .collect();
            for forbidden in [
                "live.shared-displays",
                "screen.segments.v1",
                "ax.elements",
                "input.single_window",
                "input.private_click",
                "input.bound_type",
            ] {
                assert!(
                    !caps.contains(&forbidden),
                    "forbidden capability {forbidden} advertised: {caps:?}"
                );
            }
        }
    }
}

#[test]
fn off_display_pointer_is_suppressed_in_both_directions() {
    // Selecting display 1 [0..1920, 0..1080]: display 1 pointer passes, display 2 pointer suppressed.
    {
        let (mut client, mut peer, _) = start_two_display(1, Mode::Drive);
        client
            .send_state(vec![], Point { x: 500.0, y: 500.0 }, None)
            .unwrap();
        let on_screen = recv_json(&mut peer);
        assert_eq!(on_screen.kind, ev::CLIENT_STATE);
        assert_eq!(on_screen.data["pointer"], json!({"x": 500.0, "y": 500.0}));

        client
            .send_state(vec![], Point { x: 2400.0, y: 500.0 }, None)
            .unwrap();
        let off_screen = recv_json(&mut peer);
        assert_eq!(off_screen.kind, ev::CLIENT_STATE);
        assert!(
            off_screen.data.get("pointer").is_none() || off_screen.data["pointer"].is_null(),
            "pointer on unshared display 2 must be suppressed, got: {}",
            off_screen.data
        );
    }

    // Opposite direction: selecting display 2 [1920..3840, 0..1080]: display 2 passes, display 1 suppressed.
    {
        let (mut client, mut peer, _) = start_two_display(2, Mode::Drive);
        client
            .send_state(vec![], Point { x: 2400.0, y: 500.0 }, None)
            .unwrap();
        let on_screen = recv_json(&mut peer);
        assert_eq!(on_screen.kind, ev::CLIENT_STATE);
        assert_eq!(on_screen.data["pointer"], json!({"x": 2400.0, "y": 500.0}));

        client
            .send_state(vec![], Point { x: 500.0, y: 500.0 }, None)
            .unwrap();
        let off_screen = recv_json(&mut peer);
        assert_eq!(off_screen.kind, ev::CLIENT_STATE);
        assert!(
            off_screen.data.get("pointer").is_none() || off_screen.data["pointer"].is_null(),
            "pointer on unshared display 1 must be suppressed, got: {}",
            off_screen.data
        );
    }
}

#[test]
fn media_decode_rejects_display_segment_kind_4() {
    let mut raw = Vec::new();
    raw.push(4_u8);
    raw.extend_from_slice(&0.5_f64.to_be_bytes());
    raw.extend_from_slice(&1_u32.to_be_bytes());
    raw.extend_from_slice(&[0_u8; 64]);
    assert!(
        media::decode(&raw).is_err(),
        "kind 4 (DisplaySegment) must be rejected"
    );
}

#[test]
fn cli_rejects_private_flag() {
    let args: Vec<String> = ["--private", "Notepad"].iter().map(|s| s.to_string()).collect();
    assert!(
        runner::parse_args(&args).is_err(),
        "--private must be rejected in single-screen-only mode"
    );
}

#[test]
fn rejected_unsupported_guarded_and_element_commands_post_zero_events() {
    let (client_t, mut peer) = mem_pair();
    let (backends, h) = freefall_client_core::fakes::backends();
    let mut cfg = ClientConfig::new("stardive-windows/0.1");
    cfg.mode = Mode::Drive;
    let mut client = Client::new(cfg, client_t, backends);
    send_created(&mut peer);
    client.start(Duration::from_secs(1)).unwrap();
    let _ = recv_json(&mut peer);
    assert!(client.capture_once().unwrap());
    // Drain binary frame + frame.meta
    let _ = peer.recv(Duration::from_secs(1)).unwrap();
    let _ = recv_json(&mut peer);

    let cmds = Envelope {
        kind: ev::COMMANDS.into(),
        id: None,
        session: Some("s1".into()),
        ts: 1.0,
        data: json!({
            "cmds": [
                {"cmd_id": "ac", "line": "type \"hi\"", "seq": 1, "frame_seq": 1, "after_click": "c0", "mode": "drive"},
                {"cmd_id": "of", "line": "press #1", "seq": 1, "frame_seq": 1, "open_folder": {"table": "t1", "n": 1}, "mode": "drive"},
                {"cmd_id": "el", "line": "press #1", "seq": 1, "frame_seq": 1, "mode": "drive", "element": {"table": "t1", "n": 1}}
            ]
        }),
    };
    peer.send_text(serde_json::to_string(&cmds).unwrap()).unwrap();
    client.pump(Duration::from_millis(200)).unwrap();
    let res = recv_json(&mut peer);
    assert_eq!(res.kind, ev::COMMAND_RESULTS);
    let rows = res.data["results"].as_array().unwrap();
    assert_eq!(rows.len(), 3);
    assert_eq!(rows[0]["error"], "stale_target");
    assert_eq!(rows[1]["error"], "stale_target");
    assert_eq!(rows[2]["error"], "no_target_app");
    assert!(h.posted.borrow().is_empty());
}

#[test]
fn missing_selected_display_never_leaks_unshared_display_in_session_create() {
    let (client_t, mut peer) = mem_pair();
    let backends = Backends {
        capture: Box::new(TwoDisplayCapture::new(99)),
        ax: Box::new(FakeAccessibility::default()),
        input: Box::new(FakeInput::default()),
        probe: Box::new(FakeProbe::default()),
        overlay: None,
    };
    let mut cfg = ClientConfig::new("stardive-windows/0.1");
    cfg.mode = Mode::Drive;
    cfg.scope = CaptureScope::FullScreen { display: 99 };
    let mut client = Client::new(cfg, client_t, backends);
    send_created(&mut peer);
    client.start(Duration::from_secs(1)).unwrap();
    let create = recv_json(&mut peer);
    assert_eq!(create.kind, ev::SESSION_CREATE);
    assert_eq!(
        create.data["displays"].as_array().unwrap().len(),
        0,
        "missing selected display must NOT announce an unshared display: {}",
        create.data
    );
}

#[test]
fn command_targeting_unshared_display_or_stale_region_posts_zero_events() {
    use std::cell::RefCell;
    use std::rc::Rc;

    struct ShiftableCapture {
        bounds: Rc<RefCell<[f64; 4]>>,
    }

    impl Capture for ShiftableCapture {
        fn selected_display(&self) -> Option<u32> {
            Some(1)
        }
        fn displays(&self) -> Vec<DisplayInfo> {
            let b = *self.bounds.borrow();
            vec![DisplayInfo {
                id: 1,
                width_pt: b[2],
                height_pt: b[3],
                scale: 1.0,
                origin: [b[0], b[1]],
            }]
        }
        fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
            (display == 1).then(|| *self.bounds.borrow())
        }
        fn grab(&mut self, _display: u32, _plan: &CapturePlan) -> Result<Frame, String> {
            Ok(Frame {
                jpeg: FIXTURE_JPEG.to_vec(),
                width: FIXTURE_SIZE[0],
                height: FIXTURE_SIZE[1],
            })
        }
    }

    let bounds = Rc::new(RefCell::new([0.0, 0.0, 1920.0, 1080.0]));
    let input = FakeInput::default();
    let posted = input.posted.clone();
    let (client_t, mut peer) = mem_pair();
    let backends = Backends {
        capture: Box::new(ShiftableCapture { bounds: bounds.clone() }),
        ax: Box::new(FakeAccessibility::default()),
        input: Box::new(input),
        probe: Box::new(FakeProbe::default()),
        overlay: None,
    };
    let mut cfg = ClientConfig::new("stardive-windows/0.1");
    cfg.mode = Mode::Drive;
    cfg.scope = CaptureScope::FullScreen { display: 1 };
    let mut client = Client::new(cfg, client_t, backends);
    send_created(&mut peer);
    client.start(Duration::from_secs(1)).unwrap();
    let _ = recv_json(&mut peer);
    assert!(client.capture_once().unwrap());
    let _ = peer.recv(Duration::from_secs(1)).unwrap();
    let _ = recv_json(&mut peer);

    // 1. Explicit target.display != selected display must be rejected with stale_target.
    let bad_display = Envelope {
        kind: ev::COMMANDS.into(),
        id: None,
        session: Some("s1".into()),
        ts: 1.0,
        data: json!({
            "cmds": [{
                "cmd_id": "d2",
                "line": "click 10 10",
                "seq": 1,
                "frame_seq": 1,
                "mode": "drive",
                "target": {"x": 10.0, "y": 10.0, "display": 2}
            }]
        }),
    };
    peer.send_text(serde_json::to_string(&bad_display).unwrap()).unwrap();
    client.pump(Duration::from_millis(200)).unwrap();
    let res = recv_json(&mut peer);
    assert_eq!(res.data["results"][0]["error"], "stale_target");
    assert!(posted.borrow().is_empty());

    // 2. Layout shift after frame capture makes mapping.region stale -> stale_target.
    *bounds.borrow_mut() = [1920.0, 0.0, 1920.0, 1080.0];
    let shifted = Envelope {
        kind: ev::COMMANDS.into(),
        id: None,
        session: Some("s1".into()),
        ts: 2.0,
        data: json!({
            "cmds": [{
                "cmd_id": "shift",
                "line": "click 10 10",
                "seq": 1,
                "frame_seq": 1,
                "mode": "drive"
            }]
        }),
    };
    peer.send_text(serde_json::to_string(&shifted).unwrap()).unwrap();
    client.pump(Duration::from_millis(200)).unwrap();
    let res = recv_json(&mut peer);
    assert_eq!(res.data["results"][0]["error"], "stale_target");
    assert!(posted.borrow().is_empty());
}
