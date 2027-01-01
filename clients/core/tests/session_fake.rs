//! A whole client session against a scripted brain in memory, with the fake
//! OS backends. Nothing on this machine is captured or touched.

use std::time::{Duration, Instant};

use freefall_client_core::backend::Input;
use freefall_client_core::fakes::{self, FakeHandles};
use freefall_client_core::media;
use freefall_client_core::plan::PlannedEvent;
use freefall_client_core::privacy::{AxNode, CaptureScope, TargetBinding};
use freefall_client_core::protocol::*;
use freefall_client_core::safety::{ConfirmPolicy, Decision, UserEvent, UserEventKind};
use freefall_client_core::transport::{Incoming, MemTransport, Transport, mem_pair};
use freefall_client_core::{Client, ClientConfig};
use serde_json::{Value, json};

const APP: TargetBinding = TargetBinding {
    pid: 4242,
    start_time: 1,
};
const T: Duration = Duration::from_millis(200);

struct Brain(MemTransport);

impl Brain {
    fn say(&mut self, kind: &str, data: Value) {
        let env = json!({"type": kind, "id": "evt_b", "session": "s_1", "ts": 1.0, "data": data});
        self.0.send_text(env.to_string()).unwrap();
    }
    /// The next text event from the client (binary frames are returned as `media`).
    fn next(&mut self) -> (String, Value) {
        match self.0.recv(T).unwrap().expect("client sent nothing") {
            Incoming::Text(t) => {
                let v: Value = serde_json::from_str(&t).unwrap();
                (v["type"].as_str().unwrap().to_string(), v["data"].clone())
            }
            Incoming::Binary(b) => {
                let (kind, ts, seq, _) = media::decode(&b).unwrap();
                ("media".into(), json!({"kind": kind as u8, "ts": ts, "seq": seq}))
            }
            Incoming::Closed => panic!("closed"),
        }
    }
    fn expect(&mut self, kind: &str) -> Value {
        let (k, d) = self.next();
        assert_eq!(k, kind, "{d}");
        d
    }
    fn idle(&mut self) -> bool {
        self.0.recv(Duration::from_millis(20)).unwrap().is_none()
    }
}

/// Input wrapper that opts into single-screen Background mode (like `WinInput`).
struct ScreenBackgroundInput(Box<dyn Input>);

impl Input for ScreenBackgroundInput {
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

fn session(mode: Mode) -> (Client<MemTransport>, Brain, FakeHandles) {
    let (client_end, brain_end) = mem_pair();
    let (mut backends, handles) = fakes::backends();
    let mut cfg = ClientConfig::new("freefall-test/0.1");
    cfg.mode = mode;
    if mode == Mode::Background {
        backends.input = Box::new(ScreenBackgroundInput(backends.input));
        cfg.owner_token = Some("owner-secret".into());
    }
    let mut brain = Brain(brain_end);
    let token = cfg.owner_token.clone();
    let mut c = Client::new(cfg, client_end, backends);
    let handle = std::thread::spawn(move || {
        let create = brain.expect("session.create");
        let mut created = json!({"session": "s_1", "brain": "freefall/0.2"});
        if let (Some(tok), Some(nonce)) = (token.as_deref(), create["owner_nonce"].as_str()) {
            created["owner_proof"] = json!(freefall_client_core::owner::proof(
                tok,
                freefall_client_core::owner::Role::Brain,
                nonce
            ));
        }
        brain.say("session.created", created);
        (brain, create)
    });
    c.start(Duration::from_secs(1)).unwrap();
    let (brain, create) = handle.join().unwrap();
    assert_eq!(create["mode"], json!(mode.as_str()));
    (c, brain, handles)
}

fn command(brain: &mut Brain, c: &mut Client<MemTransport>, cmds: Value) -> Vec<Value> {
    brain.say("computer.commands", json!({ "cmds": cmds }));
    c.pump(T).unwrap();
    brain.expect("computer.command.results")["results"]
        .as_array()
        .unwrap()
        .clone()
}

fn button(title: &str, rect: [i64; 4], enabled: bool) -> AxNode {
    AxNode {
        role: "button".into(),
        title: Some(title.into()),
        enabled,
        owner: Some(APP),
        rect,
        ..Default::default()
    }
}

#[test]
fn windows_click_receipt_uses_the_pixel_containing_the_mapped_point() {
    for (line, point, planned) in [
        ("click 10 20", ["10", "20"], "mouse_move 10.5 20.5"),
        ("double 1279 799", ["1279", "799"], "mouse_move 1279.5 799.5"),
    ] {
        let (mut c, mut brain, h) = session(Mode::Drive);
        c.cfg.platform = Some("windows".into());
        assert!(c.capture_once().unwrap());
        brain.expect("media");
        brain.expect(ev::FRAME_META);
        let results = command(
            &mut brain,
            &mut c,
            json!([{"cmd_id": "c1", "line": line, "frame_seq": 1}]),
        );
        assert_eq!(results[0]["ok"], true, "{results:?}");
        assert_eq!(h.posted.borrow()[0].1.to_string(), planned);
        let observed = &results[0]["observed"];
        assert_eq!(observed["screen_x"], point[0]);
        assert_eq!(observed["screen_y"], point[1]);
    }
}

#[test]
fn frames_say_they_were_captured_after_the_inputs_before_them() {
    // The brain's settle counts a frame captured after a command's `at` as
    // showing that command, even when the frame beats the acknowledgement.
    let (mut c, mut brain, _h) = session(Mode::Drive);
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    let first = brain.expect("media.frame.meta")["captured"].as_f64().unwrap();
    let r = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "c1", "line": "click 640 360", "frame_seq": 1, "mode": "drive"}]),
    );
    let at = r[0]["at"].as_f64().unwrap();
    assert!(first <= at);
    std::thread::sleep(Duration::from_millis(2));
    assert!(c.capture_once().unwrap());
    let ts = brain.expect("media")["ts"].as_f64().unwrap();
    let captured = brain.expect("media.frame.meta")["captured"].as_f64().unwrap();
    assert!(at < captured && captured <= ts, "{at} < {captured} <= {ts}");
}

#[test]
fn commands_inherit_the_batch_frame_unless_they_name_their_own() {
    let (mut c, mut brain, h) = session(Mode::Drive);
    assert!(c.capture_once().unwrap());
    assert_eq!(brain.expect("media")["seq"], 1);
    brain.expect(ev::FRAME_META);
    let mut send = |batch| {
        brain.say(ev::COMMANDS, batch);
        c.pump(T).unwrap();
        brain.expect(ev::COMMAND_RESULTS)["results"].take()
    };

    let results = send(json!({"frame_seq": 1, "cmds": [
        {"cmd_id": "batch", "line": "click 10 20"},
        {"cmd_id": "legacy", "line": "click 10 20", "seq": 99},
        {"cmd_id": "own", "line": "click 10 20", "frame_seq": 0, "seq": 1}
    ]}));
    assert_eq!(results[0]["ok"], true, "{results}");
    assert_eq!(h.posted.borrow()[0].1.to_string(), "mouse_move 10.5 20.5");
    assert_eq!(results[1]["ok"], true);
    assert_eq!(results[2]["error"], "stale_target");

    let results = send(json!({"frame_seq": 99, "cmds": [
        {"cmd_id": "override", "line": "click 10 20", "frame_seq": 1},
        {"cmd_id": "unavailable", "line": "click 10 20", "seq": 1}
    ]}));
    assert_eq!(results[0]["ok"], true);
    assert_eq!(results[1]["error"], "stale_target");

    let results = send(json!({"cmds": [
        {"cmd_id": "legacy_2", "line": "click 10 20", "seq": 1},
        {"cmd_id": "missing", "line": "click 10 20"}
    ]}));
    assert_eq!(results[0]["ok"], true);
    assert_eq!(results[1]["error"], "no_frame_mapping");
    assert!(!h.posted.borrow().is_empty());
}

#[test]
fn full_screen_drive_dispatches_and_validates_modes() {
    let (mut c, mut brain, h) = session(Mode::Drive);
    assert!(c.capture_once().unwrap());
    assert_eq!(brain.expect("media")["seq"], json!(1));
    let meta = brain.expect("media.frame.meta");
    assert_eq!((meta["width"].clone(), meta.get("region")), (json!(1280), None));
    assert!(brain.idle(), "no element table without a bound target");
    brain.say("ax.query", json!({"query_id":"after-frame"}));
    c.pump(T).unwrap();
    let answer = brain.expect("ax.result");
    assert_eq!(answer["frame"], json!([meta["width"], meta["height"]]));
    assert_eq!(answer["elements"], json!([]));
    let r = command(
        &mut brain,
        &mut c,
        json!([
            {"cmd_id": "c1", "line": "click 640 360", "frame_seq": 1, "mode": "drive"},
            {"cmd_id": "c2", "line": "type \"hello\"", "frame_seq": 1, "mode": "drive"},
            {"cmd_id": "c3", "line": "say \"hi\"", "frame_seq": 1, "mode": "drive"},
            {"cmd_id": "c4", "line": "click 640 360", "frame_seq": 99, "mode": "drive"},
            {"cmd_id": "c5", "line": "click 640 360", "frame_seq": 1, "mode": "background"},
            {"cmd_id": "c6", "line": "press #1", "frame_seq": 1, "mode": "drive", "element": {"table": "t1", "n": 1}},
        ]),
    );
    assert_eq!(r[0]["observed"]["via"], json!("hid-events"));
    assert_eq!(r[1]["ok"], json!(true));
    assert_eq!(r[2]["observed"]["via"], json!("noop"));
    assert_eq!(r[3]["error"], json!("stale_target"));
    assert_eq!(r[4]["error"], json!("mode_unavailable"));
    assert_eq!(r[5]["error"], json!("no_target_app"));
    assert!(!h.posted.borrow().is_empty());
    assert!(h.ax_reads.borrow().is_empty(), "no app is read without a target");
}

#[test]
fn confirmations_are_denied_and_queries_never_read_other_apps() {
    let (mut c, mut brain, h) = session(Mode::Drive);
    assert_eq!(c.cfg.confirm, ConfirmPolicy::Deny);
    brain.say(
        "confirm.request",
        json!({"confirm_id": "k1", "cmd_id": "c1", "summary": "press return (send)", "countdown_s": 60}),
    );
    c.pump(T).unwrap();
    assert_eq!(
        brain.expect("confirm.reply"),
        json!({"confirm_id": "k1", "approved": false})
    );
    brain.say("ax.query", json!({"query_id": "q1"}));
    c.pump(T).unwrap();
    assert_eq!(
        brain.expect("ax.result"),
        json!({"query_id": "q1", "app": null, "elements": []})
    );
    assert!(h.ax_reads.borrow().is_empty());
}

fn item_row(id: Option<&str>) -> AxNode {
    let mut remove = button("Remove", [450, 120, 100, 26], true);
    remove.id = Some("remove".into());
    AxNode {
        role: "row".into(),
        owner: Some(APP),
        enabled: true,
        title: Some("Item".into()),
        id: id.map(str::to_owned),
        rect: [20, 100, 550, 60],
        children: vec![remove],
        ..Default::default()
    }
}

#[test]
fn a_private_row_id_never_crosses_the_wire() {
    let mut row = item_row(Some("offscreen-row"));
    row.rect[2] = 4000;
    let (elements, _) = freefall_client_core::privacy::element_table(&[row], APP, [640, 400]);
    assert_eq!(elements.len(), 1);
    let button = &elements[0];
    assert!(button.local_row.is_some());
    assert!(!format!("{button:?}").contains("offscreen-row"));
    let mut wire = json!(button);
    assert!(wire.get("local_row").is_none());
    wire["local_row"] = json!("foreign-row");
    let decoded: AxElement = serde_json::from_value(wire).unwrap();
    assert!(decoded.local_row.is_none());
}

#[test]
fn stop_during_a_refresh_discards_only_what_has_not_been_sent() {
    for stage in ["before", "grab"] {
        let (mut c, mut brain, h) = session(Mode::Drive);
        assert!(c.capture_once().unwrap());
        brain.expect("media");
        brain.expect("media.frame.meta");

        let grabs = h.grabs.clone();
        let mut stop = vec![esc(1.0), esc(1.1)];
        c.set_user_monitor(Box::new(move || {
            if stage == "before" || (stage == "grab" && *grabs.borrow() == 2) {
                std::mem::take(&mut stop)
            } else {
                vec![]
            }
        }));
        let sent = c.capture_once().unwrap();
        assert!(c.stopped(), "{stage}");
        assert!(!sent);
        assert_eq!(*h.grabs.borrow(), if stage == "before" { 1 } else { 2 });
        assert_eq!(brain.expect("computer.input.nack")["scope"], "escape");
        assert!(!c.capture_once().unwrap());
        assert!(brain.0.recv(Duration::ZERO).unwrap().is_none());
    }
}

#[test]
fn a_single_escape_between_frames_keeps_sharing() {
    let (mut c, mut brain, _) = session(Mode::Drive);
    c.set_user_monitor(monitor(vec![vec![esc(1.0)]]));
    assert!(c.capture_once().unwrap());
    assert!(!c.stopped());
    brain.expect("media");
    brain.expect("media.frame.meta");
    assert!(brain.0.recv(Duration::ZERO).unwrap().is_none());
}

#[test]
fn escape_twice_nacks_and_stops_every_later_command() {
    let (mut c, mut brain, h) = session(Mode::Drive);
    c.capture_once().unwrap();
    while !brain.idle() {}
    let esc = |t| UserEvent {
        kind: UserEventKind::KeyDown { escape: true },
        tag: 0,
        t,
    };
    assert_eq!(c.on_user_event(esc(1.0)).unwrap(), Decision::Ignore);
    assert_eq!(c.on_user_event(esc(1.4)).unwrap(), Decision::KillAll);
    assert_eq!(
        brain.expect("computer.input.nack"),
        json!({"scope": "escape", "cmd_ids": [], "released": []})
    );
    assert!(c.stopped());
    let r = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "c1", "line": "click 10 10", "frame_seq": 1, "mode": "drive"}]),
    );
    assert_eq!(r[0]["ok"], json!(false));
    assert!(h.posted.borrow().is_empty());
    assert!(!c.capture_once().unwrap());
}

#[test]
fn windows_session_announces_only_the_selected_display_before_the_first_frame() {
    use freefall_client_core::backend::{Capture, Frame};
    use freefall_client_core::privacy::CapturePlan;

    struct Screens(fakes::FakeCapture);

    impl Capture for Screens {
        fn displays(&self) -> Vec<DisplayInfo> {
            let screen = |id, origin| DisplayInfo {
                id,
                origin,
                ..self.0.display.clone()
            };
            vec![
                screen(1, [0.0, 0.0]),
                screen(3, [1280.0, 0.0]),
                screen(7, [-1280.0, -200.0]),
            ]
        }
        fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
            let d = self.displays().into_iter().find(|d| d.id == display)?;
            Some([d.origin[0], d.origin[1], d.width_pt, d.height_pt])
        }
        fn grab(&mut self, display: u32, plan: &CapturePlan) -> Result<Frame, String> {
            self.0.grab(display, plan)
        }
    }

    let (client_end, brain_end) = mem_pair();
    let mut brain = Brain(brain_end);
    brain.say("session.created", json!({"session": "s_1", "brain": "test"}));
    let (mut backends, h) = fakes::backends();
    backends.capture = Box::new(Screens(fakes::FakeCapture::new()));
    let mut cfg = ClientConfig::new("stardive-windows/0.1");
    cfg.scope = CaptureScope::FullScreen { display: 7 };
    let mut c = Client::new(cfg, client_end, backends);
    c.start(T).unwrap();
    let create: SessionCreate = serde_json::from_value(brain.expect("session.create")).unwrap();
    assert_eq!(create.displays.iter().map(|d| d.id).collect::<Vec<_>>(), [7]);
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    let meta = brain.expect("media.frame.meta");
    assert_eq!(meta["display"], 7);
    assert!(meta.get("region").is_none());
    let r = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "p", "line": "click 10 10", "frame_seq": 1, "mode": "drive"}]),
    );
    assert_eq!(r[0]["ok"], true);
    assert_eq!(h.posted.borrow()[0].1.to_string(), "mouse_move -1269.5 -189.5");
}

#[test]
fn each_capture_cycle_reads_the_live_display_layout() {
    // Public #748: a monitor moved after startup. The session refreshes the
    // layout before it reads bounds, so pointer coordinates follow the monitor
    // instead of startup coordinates.
    use freefall_client_core::backend::{Capture, Frame};
    use freefall_client_core::privacy::CapturePlan;
    use std::cell::Cell;
    use std::rc::Rc;

    struct Moving {
        inner: fakes::FakeCapture,
        /// Where the OS has the monitor now; `live` catches up on refresh.
        os: Rc<Cell<[f64; 2]>>,
        live: [f64; 2],
    }

    impl Capture for Moving {
        fn refresh(&mut self) {
            self.live = self.os.get();
        }
        fn displays(&self) -> Vec<DisplayInfo> {
            vec![DisplayInfo {
                origin: self.live,
                ..self.inner.display.clone()
            }]
        }
        fn display_bounds(&self, _display: u32) -> Option<[f64; 4]> {
            let d = &self.inner.display;
            Some([self.live[0], self.live[1], d.width_pt, d.height_pt])
        }
        fn grab(&mut self, display: u32, plan: &CapturePlan) -> Result<Frame, String> {
            self.inner.grab(display, plan)
        }
    }

    let os = Rc::new(Cell::new([0.0, 0.0]));
    let (client_end, brain_end) = mem_pair();
    let mut brain = Brain(brain_end);
    brain.say("session.created", json!({"session": "s_1", "brain": "test"}));
    let (mut backends, h) = fakes::backends();
    backends.capture = Box::new(Moving {
        inner: fakes::FakeCapture::new(),
        os: os.clone(),
        live: [0.0, 0.0],
    });
    let cfg = ClientConfig::new("stardive-windows/0.1");
    let mut c = Client::new(cfg, client_end, backends);
    c.start(T).unwrap();
    brain.expect("session.create");
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect("media.frame.meta");

    // The user moves the monitor 1280 points right and 200 down.
    os.set([1280.0, 200.0]);
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect("media.frame.meta");
    let r = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "p", "line": "click 10 10", "frame_seq": 2, "mode": "drive"}]),
    );
    assert_eq!(r[0]["ok"], true);
    assert_eq!(h.posted.borrow()[0].1.to_string(), "mouse_move 1290.5 210.5");
}

#[test]
fn session_create_carries_the_platform() {
    let (client_end, brain_end) = mem_pair();
    let mut brain = Brain(brain_end);
    brain.say("session.created", json!({"session": "s_1", "brain": "freefall/0.2"}));
    let mut c = Client::new(
        ClientConfig::new("stardive-windows/0.1"),
        client_end,
        fakes::backends().0,
    );
    c.start(Duration::from_secs(1)).unwrap();
    assert_eq!(brain.expect("session.create")["platform"], json!("windows"));
    let (_, mut brain2) = {
        let (client_end, brain_end) = mem_pair();
        let mut b = Brain(brain_end);
        b.say("session.created", json!({"session": "s_2", "brain": "freefall/0.2"}));
        let mut c = Client::new(ClientConfig::new("freefall-test/0.1"), client_end, fakes::backends().0);
        c.start(Duration::from_secs(1)).unwrap();
        (c, b)
    };
    assert_eq!(
        brain2.expect("session.create").get("platform"),
        None,
        "absent means macos"
    );
}

fn drive_session() -> (Client<MemTransport>, Brain, FakeHandles) {
    drive_session_with(std::convert::identity)
}

fn drive_session_with(
    wrap: impl FnOnce(Box<dyn Input>) -> Box<dyn Input>,
) -> (Client<MemTransport>, Brain, FakeHandles) {
    let (client_end, brain_end) = mem_pair();
    let (mut backends, handles) = fakes::backends();
    backends.input = wrap(backends.input);
    let mut cfg = ClientConfig::new("freefall-test/0.1");
    cfg.mode = Mode::Drive;
    let mut brain = Brain(brain_end);
    brain.say("session.created", json!({"session": "s_1", "brain": "freefall/0.2"}));
    let mut c = Client::new(cfg, client_end, backends);
    c.start(Duration::from_secs(1)).unwrap();
    brain.expect("session.create");
    assert!(c.capture_once().unwrap());
    while !brain.idle() {}
    (c, brain, handles)
}

fn cmd(id: &str, line: &str) -> Value {
    json!({"cmd_id": id, "line": line, "frame_seq": 1, "mode": "drive"})
}

/// A monitor that hands out one batch of user events per poll, in order.
fn monitor(polls: Vec<Vec<UserEvent>>) -> Box<dyn FnMut() -> Vec<UserEvent>> {
    let mut polls = polls.into_iter();
    Box::new(move || polls.next().unwrap_or_default())
}

const CLICK: UserEvent = UserEvent {
    kind: UserEventKind::MouseDown,
    tag: 0,
    t: 1.0,
};

fn esc(t: f64) -> UserEvent {
    UserEvent {
        kind: UserEventKind::KeyDown { escape: true },
        tag: 0,
        t,
    }
}

#[test]
fn bare_mouse_release_uses_the_held_button_across_batches() {
    for button in ["left", "right", "middle"] {
        let (mut c, mut brain, h) = drive_session();
        let down = cmd("down", &format!("hold mouse {button}"));
        let start = json!([cmd("key", "hold shift"), cmd("start", "move 10 70"), down]);
        assert!(command(&mut brain, &mut c, start).iter().all(|r| r["ok"] == true));
        let end = json!([cmd("end", "move 20 80"), cmd("up", "release mouse")]);
        let r = command(&mut brain, &mut c, end);
        assert_eq!(r[1]["cmd_id"], "up");
        assert_eq!(r[1]["observed"]["via"], "hid-events");
        let up = h.posted.borrow().last().unwrap().1.to_string();
        assert_eq!(up, format!("mouse_up {button}"));
        assert_eq!(h.held.borrow().names(), ["shift"]);
        assert_eq!(c.release_input(), ["shift"]);
    }
}

#[test]
fn bare_mouse_release_does_not_post_an_unheld_button() {
    let (mut c, mut brain, h) = drive_session();
    let batch = json!([cmd("key", "hold shift"), cmd("none", "release mouse")]);
    let r = command(&mut brain, &mut c, batch);
    assert_eq!(r[1]["ok"], true);
    assert_eq!(r[1]["observed"]["via"], "noop");
    assert_eq!(h.posted.borrow().len(), 1);
    assert_eq!(h.held.borrow().names(), ["shift"]);
}

#[test]
fn bare_mouse_release_never_guesses_between_buttons() {
    let (mut c, mut brain, h) = drive_session();
    let batch = json!([
        cmd("a", "hold mouse middle"),
        cmd("b", "hold mouse right"),
        cmd("unknown", "release mouse"),
        cmd("right", "release mouse right"),
        cmd("middle", "release mouse")
    ]);
    let r = command(&mut brain, &mut c, batch);
    assert_eq!(r[2]["ok"], false);
    assert!(r[2]["error"].as_str().unwrap().starts_with("bad_command:"));
    let posts: Vec<_> = h.posted.borrow().iter().map(|(_, e)| e.to_string()).collect();
    assert_eq!(
        posts,
        [
            "mouse_down middle",
            "mouse_down right",
            "mouse_up right",
            "mouse_up middle"
        ]
    );
    assert!(h.held.borrow().is_empty());
}

/// A backend with either no report or only the generic "mouse" name.
struct NoNamedButtons(Box<dyn Input>, bool);

impl Input for NoNamedButtons {
    fn name(&self) -> &'static str {
        "unreported"
    }

    fn held(&self) -> Vec<String> {
        if self.1 && self.0.held().iter().any(|s| s.starts_with("mouse_")) {
            vec!["mouse".into()]
        } else {
            Vec::new()
        }
    }

    fn post(
        &mut self,
        events: &[PlannedEvent],
        mode: Mode,
        target: Option<TargetBinding>,
    ) -> Result<&'static str, String> {
        self.0.post(events, mode, target)
    }
}

#[test]
fn bare_mouse_release_without_a_report_needs_a_successful_hold_in_this_session() {
    for generic in [false, true] {
        let (mut c, mut brain, h) = drive_session_with(|input| Box::new(NoNamedButtons(input, generic)));
        for button in ["left", "middle", "right"] {
            let down = cmd(&format!("down_{button}"), &format!("hold mouse {button}"));
            command(&mut brain, &mut c, json!([down]));
            let up = json!([
                cmd(&format!("up_{button}"), "release mouse"),
                cmd(&format!("again_{button}"), "release mouse")
            ]);
            let r = command(&mut brain, &mut c, up);
            assert_eq!(r[0]["observed"]["via"], "hid-events");
            assert_eq!(r[1]["observed"]["via"], "noop");
            let last = h.posted.borrow().last().unwrap().1.to_string();
            assert_eq!(last, format!("mouse_up {button}"));
            assert!(h.held.borrow().is_empty());
        }
        *h.fail_after.borrow_mut() = Some(0);
        let failed = json!([cmd("failed", "hold mouse right"), cmd("none", "release mouse")]);
        let r = command(&mut brain, &mut c, failed);
        assert_eq!(r[0]["ok"], false);
        assert_eq!(r[1]["observed"]["via"], "noop");
        assert_eq!(h.posted.borrow().len(), 6);
    }
}

#[test]
fn escape_twice_releases_what_the_agent_holds() {
    let (mut c, mut brain, h) = drive_session();
    let r = command(
        &mut brain,
        &mut c,
        json!([cmd("c1", "hold control"), cmd("c2", "hold mouse")]),
    );
    assert!(r.iter().all(|r| r["ok"] == json!(true)), "{r:?}");
    assert_eq!(h.held.borrow().names(), ["control", "mouse_left"]);
    c.on_user_event(esc(1.0)).unwrap();
    // The first Esc while the agent holds keys is already a takeover: it lets go.
    let first = brain.expect("computer.input.nack");
    assert_eq!(first["scope"], json!("user-input"));
    assert_eq!(first["released"], json!(["control", "mouse_left"]));
    assert_eq!(c.on_user_event(esc(1.3)).unwrap(), Decision::KillAll);
    assert_eq!(brain.expect("computer.input.nack")["scope"], json!("escape"));
    assert!(h.held.borrow().is_empty());
    let posted = h.posted.borrow();
    let tail: Vec<String> = posted.iter().rev().take(2).map(|(_, e)| e.to_string()).collect();
    assert_eq!(
        tail,
        ["key_up control", "mouse_up left"],
        "button up, then the key, actually posted"
    );
}

#[test]
fn a_stop_mid_drag_lets_go_where_the_button_went_down() {
    // Esc twice, a takeover or exit while the agent drags: letting go over
    // whatever the pointer was dragged onto would fire it.
    let lines = ["move 10 72", "hold mouse", "move 640 360"];
    for stop in ["esc", "exit"] {
        let (mut c, mut brain, h) = drive_session();
        let batch: Vec<Value> = lines
            .iter()
            .enumerate()
            .map(|(i, l)| cmd(&format!("c{i}"), l))
            .collect();
        let r = command(&mut brain, &mut c, json!(batch));
        assert!(r.iter().all(|r| r["ok"] == json!(true)), "{r:?}");
        let down = h.posted.borrow()[0].1.to_string(); // the move before the button went down
        if stop == "esc" {
            c.on_user_event(esc(1.0)).unwrap();
        } else {
            drop(c);
        }
        let posted = h.posted.borrow();
        let tail: Vec<String> = posted.iter().rev().take(2).rev().map(|(_, e)| e.to_string()).collect();
        assert_eq!(tail, [down.as_str(), "mouse_up left"], "{stop}");
        assert!(h.held.borrow().is_empty());
    }
    // The brain's own `release all` ends the drag where the pointer is.
    let (mut c, mut brain, h) = drive_session();
    let mut batch: Vec<Value> = lines
        .iter()
        .enumerate()
        .map(|(i, l)| cmd(&format!("c{i}"), l))
        .collect();
    batch.push(cmd("c9", "release all"));
    command(&mut brain, &mut c, json!(batch));
    let posted: Vec<String> = h.posted.borrow().iter().map(|(_, e)| e.to_string()).collect();
    assert_eq!(posted.len(), 4, "{posted:?}"); // no move back
    assert_eq!(posted[3], "mouse_up left");
}

#[test]
fn takeover_fires_while_a_batch_runs_and_the_rest_never_runs() {
    let (mut c, mut brain, h) = drive_session();
    // Nothing before c1; the user clicks before c2.
    c.set_user_monitor(monitor(vec![vec![], vec![CLICK]]));
    brain.say(
        "computer.commands",
        json!({"cmds": [cmd("c1", "hold shift"), cmd("c2", "press a"), cmd("c3", "press b")]}),
    );
    c.pump(T).unwrap();
    let nack = brain.expect("computer.input.nack");
    assert_eq!(
        nack,
        json!({"scope": "user-input", "cmd_ids": ["c2", "c3"], "released": ["shift"]})
    );
    let results = brain.expect("computer.command.results")["results"]
        .as_array()
        .unwrap()
        .clone();
    assert_eq!(results.len(), 1, "unexecuted c2/c3 report exclusively via input.nack");
    assert_eq!(results[0]["ok"], json!(true));
    let keys: Vec<String> = h.posted.borrow().iter().map(|(_, e)| e.to_string()).collect();
    assert_eq!(
        keys,
        ["key_down shift", "key_up shift"],
        "c2 and c3 never posted, shift let go"
    );
}

#[test]
fn escape_twice_mid_batch_stops_before_the_next_command_in_any_mode() {
    // Background: takeover is off, Esc twice still stops the batch at once.
    let (mut c, mut brain, h) = session(Mode::Background);
    c.capture_once().unwrap();
    while !brain.idle() {}
    c.set_user_monitor(monitor(vec![vec![], vec![esc(1.0), esc(1.2)]]));
    let bg = |id: &str, n: u32| json!({"cmd_id": id, "line": format!("click {n} {n}"), "frame_seq": 1, "mode": "background"});
    brain.say(
        "computer.commands",
        json!({"cmds": [bg("c1", 10), bg("c2", 20), bg("c3", 30)]}),
    );
    c.pump(T).unwrap();
    assert_eq!(
        brain.expect("computer.input.nack"),
        json!({"scope": "escape", "cmd_ids": ["c2", "c3"], "released": []})
    );
    let results = brain.expect("computer.command.results")["results"]
        .as_array()
        .unwrap()
        .clone();
    assert_eq!(
        results.iter().map(|r| r["ok"].as_bool().unwrap()).collect::<Vec<_>>(),
        [true]
    );
    assert!(c.stopped());
    assert_eq!(h.posted.borrow().len(), 3, "only c1's move, down and up");
    // Every later batch is refused with mode_unavailable + zero-delivery observed.
    let r = command(&mut brain, &mut c, json!([bg("c4", 40)]));
    assert_eq!(r[0]["error"], json!("mode_unavailable"));
    assert_eq!(r[0]["observed"], json!({"via": "none", "posted": "0"}));
    assert_eq!(h.posted.borrow().len(), 3);
}

#[test]
fn the_runner_loop_sees_takeover_while_the_agent_holds_a_key() {
    // Between brain messages nothing is in flight; a held key still makes the agent busy.
    let (mut c, mut brain, h) = drive_session();
    command(&mut brain, &mut c, json!([cmd("c1", "hold control")]));
    c.set_user_monitor(monitor(vec![vec![CLICK]]));
    assert_eq!(c.poll_user().unwrap(), Decision::Interrupt);
    assert_eq!(brain.expect("computer.input.nack")["released"], json!(["control"]));
    assert!(h.held.borrow().is_empty());
    // Nothing held, nothing in flight: a click is the user's own business.
    c.set_user_monitor(monitor(vec![vec![CLICK]]));
    assert_eq!(c.poll_user().unwrap(), Decision::Ignore);
}

#[test]
fn background_mode_never_takes_over_but_esc_twice_still_stops() {
    let (mut c, mut brain, h) = session(Mode::Background);
    c.capture_once().unwrap();
    while !brain.idle() {}
    c.set_user_monitor(monitor(vec![vec![], vec![CLICK], vec![CLICK]]));
    let bg = |id: &str, line: &str| json!({"cmd_id": id, "line": line, "frame_seq": 1, "mode": "background"});
    let r = command(
        &mut brain,
        &mut c,
        json!([bg("c1", "click 10 10"), bg("c2", "click 20 20")]),
    );
    assert!(
        r.iter().all(|r| r["ok"] == json!(true)),
        "the user keeps working elsewhere: {r:?}"
    );
    assert_eq!(h.posted.borrow().len(), 6);
    c.set_user_monitor(monitor(vec![vec![esc(2.0), esc(2.2)]]));
    assert_eq!(c.poll_user().unwrap(), Decision::KillAll);
    assert!(c.stopped());
}

#[test]
fn a_failed_post_releases_and_so_do_release_all_and_exit() {
    let (mut c, mut brain, h) = drive_session();
    // Windows cuts the post short after the first event of `press control+c`.
    *h.fail_after.borrow_mut() = Some(1);
    let r = command(&mut brain, &mut c, json!([cmd("c1", "press control+c")]));
    assert_eq!(r[0]["ok"], json!(false));
    assert!(h.held.borrow().is_empty(), "control was let go");
    assert!(
        h.released.borrow().contains(&vec!["control".to_string()]),
        "{:?}",
        h.released.borrow()
    );
    assert_eq!(h.posted.borrow().last().unwrap().1.to_string(), "key_up control");
    // `release all` lets go of everything.
    command(&mut brain, &mut c, json!([cmd("c2", "hold shift")]));
    let r = command(&mut brain, &mut c, json!([cmd("c3", "release all")]));
    assert_eq!(r[0]["observed"]["released"], json!(["shift"]));
    // Exit (or an error unwinding the client) lets go too.
    command(&mut brain, &mut c, json!([cmd("c4", "hold option")]));
    drop(c);
    assert_eq!(h.released.borrow().last().unwrap(), &vec!["option".to_string()]);
    assert!(h.held.borrow().is_empty());
}

#[test]
fn windows_open_capability_requires_native_input_and_owner_full_screen_drive() {
    for (mode, owner, native, offered) in [
        (Mode::Drive, true, true, true),
        (Mode::Background, true, true, false),
        (Mode::Drive, false, true, false),
        (Mode::Drive, true, false, false),
    ] {
        let mut cfg = ClientConfig::new("stardive-windows/test");
        cfg.mode = mode;
        cfg.owner_token = owner.then(|| "owner-secret".into());
        let (mut b, _) = fakes::backends();
        if native {
            b.input = Box::new(OffTargetInput {
                inner: b.input,
                error: "off_target_window",
            });
        }
        let (_, _, create) = start_with_owner(cfg, b);
        assert_eq!(
            create["capabilities"]
                .as_array()
                .unwrap()
                .contains(&json!("input.open_app")),
            offered
        );
    }
}

#[test]
fn windows_open_only_reaches_backend_for_owner_drive_on_full_display() {
    for (owner, reaches_backend) in [(true, true), (false, false)] {
        let (mut c, mut brain, h) = session(Mode::Drive);
        c.cfg.platform = Some("windows".into());
        c.cfg.owner_token = owner.then(|| "test".into());
        let open = json!([{"cmd_id":"c1","line":"open \"FixtureApp\"","frame_seq":1,"mode":"drive"}]);
        let result = command(&mut brain, &mut c, open);
        // FakeInput uses the trait default. Reaching it is distinct from
        // being refused by the mode/scope checks before app resolution.
        assert_eq!(result[0]["error"] == "unsupported_app", reaches_backend);
        assert_eq!(result[0]["ok"], false);
        assert!(h.posted.borrow().is_empty());
    }
}

#[test]
fn client_state_never_names_another_app() {
    let (mut c, mut brain, _) = session(Mode::Drive);
    let other = TargetBinding { pid: 7, start_time: 7 };
    c.send_state(vec![], Point { x: 1.0, y: 2.0 }, Some(other)).unwrap();
    assert_eq!(brain.expect("client.state")["frontmost_app"], Value::Null);
    c.send_state(vec![], Point { x: 1.0, y: 2.0 }, Some(APP)).unwrap();
    assert_eq!(brain.expect("client.state")["frontmost_app"], Value::Null);
}

#[test]
fn a_wait_holds_back_later_commands_and_the_session_stays_responsive() {
    let (mut c, mut brain, _) = session(Mode::Drive);
    let ids = |v: Value| -> Vec<Value> {
        let results = v["results"].as_array().unwrap();
        results.iter().map(|r| r["cmd_id"].clone()).collect()
    };
    let start = Instant::now();
    let line = |id: &str, line: &str| json!({"cmd_id": id, "line": line});
    brain.say(
        "computer.commands",
        json!({"cmds": [line("c1", "say \"a\""), line("c2", "wait 150"), line("c3", "say \"b\"")]}),
    );
    c.pump(T).unwrap();
    assert_eq!(ids(brain.expect("computer.command.results")), ["c1"]);
    // Frames, queries and more commands are handled while it waits.
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect("media.frame.meta");
    brain.say("ax.query", json!({"query_id": "q1"}));
    c.pump(T).unwrap();
    brain.expect("ax.result");
    brain.say("computer.commands", json!({"cmds": [line("c4", "say \"c\"")]}));
    c.pump(T).unwrap();
    assert!(brain.idle(), "c4 keeps its place in the queue");
    while c.results.len() < 4 {
        c.pump(Duration::from_secs(5)).unwrap(); // returns when the wait is over, not after 5 s
    }
    let took = start.elapsed();
    assert!(
        took >= Duration::from_millis(150) && took < Duration::from_secs(3),
        "{took:?}"
    );
    assert_eq!(ids(brain.expect("computer.command.results")), ["c2", "c3", "c4"]);
}

#[test]
fn emergency_latches_before_poll_rejects_late_actions_and_allows_a_fresh_run() {
    use freefall_client_core::final_gate::RunInterrupt;
    let (mut c, mut brain, h) = drive_session();
    let old = RunInterrupt::default();
    c.final_gate().bind_run(old.clone());
    brain.say(
        "computer.commands",
        json!({"cmds":[cmd("held","hold shift"),cmd("delay","wait 5000"), cmd("late","press a")]}),
    );
    c.pump(T).unwrap();
    brain.expect("computer.command.results");
    assert!(old.stop());
    assert!(c.stopped());
    assert!(
        !c.final_gate()
            .check_temporal_and_epoch(None, None, None, false)
            .is_allowed()
    );
    assert!(c.send_confirm_reply("old", true).is_err());
    assert_eq!(c.poll_user().unwrap(), Decision::KillAll);
    let nack = brain.expect("computer.input.nack");
    assert_eq!(nack["scope"], "escape");
    assert_eq!(nack["cmd_ids"], json!(["delay", "late"]));
    assert_eq!(nack["released"], json!(["shift"]));
    assert!(h.held.borrow().is_empty());
    assert!(c.last_frame_captured_at().is_none());
    let n = h.posted.borrow().len();
    brain.say("computer.commands", json!({"cmds":[cmd("late","press a")]}));
    c.pump(T).unwrap();
    assert_eq!(h.posted.borrow().len(), n);
    assert!(brain.idle());
    c.reset_stopped_for_new_run();
    assert!(c.stopped());
    let next = RunInterrupt::default();
    c.final_gate().bind_run(next.clone());
    assert!(!old.stop());
    assert!(!c.stopped());
    assert!(c.capture_once().unwrap());
    while !brain.idle() {}
    let result = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id":"fresh","line":"press b","mode":"drive","frame_seq":2}]),
    );
    assert_eq!(result[0]["ok"], true, "{result:?}");
    assert!(h.posted.borrow().len() > n);
}

#[test]
fn explicit_task_stop_nacks_even_in_idle_background_and_leaves_audio_alone() {
    let (mut c, mut brain, _) = session(Mode::Background);
    c.stop_live_task().unwrap();
    assert_eq!(brain.expect("computer.input.nack")["scope"], "user-input");
    assert!(brain.idle());
    assert!(!c.stopped());
}

#[test]
fn stop_cuts_a_wait_short_and_drops_what_follows() {
    let batch = json!({"cmds": [cmd("c1", "hold shift"), cmd("c2", "wait 60"), cmd("c3", "press a")]});
    let (mut c, mut brain, h) = drive_session();
    brain.say("computer.commands", batch.clone());
    c.pump(T).unwrap();
    brain.expect("computer.command.results");
    assert_eq!(c.on_user_event(CLICK).unwrap(), Decision::Interrupt);
    assert_eq!(
        brain.expect("computer.input.nack"),
        json!({"scope": "user-input", "cmd_ids": ["c2", "c3"], "released": ["shift"]})
    );
    assert!(brain.idle(), "nack is the sole receipt for c2/c3");

    // The brain ends the task: nothing is sent back, and Shift comes up.
    let batch2 = json!({"cmds": [cmd("c4", "hold shift"), cmd("c5", "wait 60"), cmd("c6", "press a")]});
    brain.say("computer.commands", batch2);
    c.pump(T).unwrap();
    brain.expect("computer.command.results");
    brain.say("computer.label.updated", json!({"label": "Paused"}));
    std::thread::sleep(Duration::from_millis(80)); // the wait is over too, but the task ended first
    c.pump(T).unwrap();
    c.pump(Duration::ZERO).unwrap();
    assert!(brain.idle());
    let posted: Vec<String> = h.posted.borrow().iter().map(|(_, e)| e.to_string()).collect();
    let once = ["key_down shift", "key_up shift"];
    assert_eq!(posted, [once, once].concat(), "never `press a`");
}

/// Accept a move between refusals. Leave input classification to the session.
struct OffTargetInput {
    inner: Box<dyn Input>,
    error: &'static str,
}

impl Input for OffTargetInput {
    fn screen_background(&self) -> bool {
        true
    }

    fn supports_open_app(&self) -> bool {
        true
    }

    fn open_app(&mut self, name: &str) -> Result<(), String> {
        if name == "FixtureApp" {
            Ok(())
        } else {
            Err("unsupported_app".into())
        }
    }

    fn open_state(&self) -> &'static str {
        "foreground"
    }

    fn name(&self) -> &'static str {
        self.inner.name()
    }

    fn post(
        &mut self,
        events: &[PlannedEvent],
        mode: Mode,
        target: Option<TargetBinding>,
    ) -> Result<&'static str, String> {
        if matches!(events, [PlannedEvent::MouseMove { .. }]) {
            self.inner.post(events, mode, target)
        } else {
            Err(self.error.into())
        }
    }

    fn release_all(&mut self) -> Result<Vec<String>, String> {
        self.inner.release_all()
    }
}

#[test]
fn foreground_readback_binds_latest_activation_and_never_returns_controls() {
    let (mut c, mut brain, _) = off_target_session("fixture", Mode::Drive, "off_target_window");
    c.cfg.platform = Some("windows".into());
    c.cfg.owner_token = Some("test".into());
    c.cfg.scope = CaptureScope::FullScreen { display: 1 };
    let check = |c: &mut Client<MemTransport>, brain: &mut Brain, id: &str, expected: &str| {
        brain.say("ax.query", json!({"query_id":"q", "open_cmd_id":id}));
        c.pump(T).unwrap();
        assert_eq!(
            brain.expect("ax.result"),
            json!({"query_id":"q","open_state":expected,"app":null,"elements":[]})
        );
    };
    check(&mut c, &mut brain, "c1", "unknown");
    let open = json!([{"cmd_id":"c1","line":"open \"FixtureApp\"","frame_seq":1,"mode":"drive"}]);
    assert_eq!(command(&mut brain, &mut c, open)[0]["ok"], true);
    check(&mut c, &mut brain, "stale", "unknown");
    check(&mut c, &mut brain, "c1", "foreground");
    let bad = json!([{"cmd_id":"c2","line":"open \"Missing\"","frame_seq":1,"mode":"drive"}]);
    assert_eq!(command(&mut brain, &mut c, bad)[0]["ok"], false);
    check(&mut c, &mut brain, "c1", "unknown");
}

fn off_target_session(client: &str, mode: Mode, error: &'static str) -> (Client<MemTransport>, Brain, FakeHandles) {
    let (mut backends, h) = fakes::backends();
    backends.input = Box::new(OffTargetInput {
        inner: backends.input,
        error,
    });
    let mut cfg = ClientConfig::new(client);
    cfg.mode = mode;
    cfg.owner_token = Some("owner-secret".into());
    let (mut c, mut brain, _) = start_with_owner(cfg, backends);
    assert!(c.capture_once().unwrap());
    while !brain.idle() {}
    (c, brain, h)
}

#[test]
fn background_off_target_window_refusals_get_distinct_local_hints() {
    let (mut c, mut brain, h) = off_target_session("stardive-windows/0.1", Mode::Background, "off_target_window");
    let bg = |id: &str, line: &str| json!({"cmd_id": id, "line": line, "frame_seq": 1, "mode": "background"});
    let r = command(
        &mut brain,
        &mut c,
        json!([
            bg("p1", "click 10 20"),
            bg("ok", "move 30 40"),
            bg("k1", r#"type "search words""#),
            bg("k2", "press return"),
            bg("p2", "scroll 20 30 0 1"),
        ]),
    );
    assert_eq!(r.len(), 5);
    for (res, id) in r.iter().zip(["p1", "ok", "k1", "k2", "p2"]) {
        assert_eq!(res["cmd_id"], id);
        assert_eq!(res["ok"], id == "ok");
        if id == "ok" {
            assert_eq!(res["observed"]["via"], "hid-events");
        } else {
            assert_eq!(res["error"], "off_target_window");
            assert_eq!(res["observed"], json!({"via": "none", "posted": "0"}));
        }
    }
    let pointer = "Background pointer input refused. Check that the requested point is inside the target window and unobstructed.";
    let keyboard = "Background keyboard/text input refused. Check that the target window is still open and the intended field is selected.";
    assert_eq!(
        c.refusal_hints().collect::<Vec<_>>(),
        [
            format!("p1: {pointer}"),
            format!("k1: {keyboard}"),
            format!("k2: {keyboard}"),
            format!("p2: {pointer}")
        ]
    );
    assert!(c.log.is_empty() && c.said.is_empty());
    assert_eq!(h.posted.borrow().len(), 1);
    assert_eq!(h.released.borrow().len(), 4);
}

#[test]
fn off_target_window_hints_stay_gated_to_exact_windows_background_post_failures() {
    let windows = "stardive-windows/0.1";
    for (client, mode, error) in [
        ("stardive-linux/0.1", Mode::Background, "off_target_window"),
        (windows, Mode::Drive, "off_target_window"),
        (
            windows,
            Mode::Background,
            "off_target_window: the target app is not in front",
        ),
        (
            windows,
            Mode::Background,
            "post_permission_denied: blocked part way (fake)",
        ),
    ] {
        let (mut c, mut brain, _) = off_target_session(client, mode, error);
        let r = command(
            &mut brain,
            &mut c,
            json!([{"cmd_id": "c1", "line": "click 10 10", "frame_seq": 1}]),
        );
        assert_eq!(r[0]["error"], error);
        assert!(c.refusal_hints().next().is_none());
    }

    let (mut c, mut brain, _) = off_target_session(windows, Mode::Background, "off_target_window");
    let r = command(
        &mut brain,
        &mut c,
        json!([
            {"cmd_id": "c1", "line": "click 10 10", "frame_seq": 99},
            {"cmd_id": "c2", "line": "press #1", "frame_seq": 1, "element": {"table": "t9", "n": 1}},
        ]),
    );
    assert_eq!(r[0]["error"], "stale_target");
    assert_eq!(r[1]["error"], "no_target_app");
    assert!(c.refusal_hints().next().is_none());

    c.cfg.owner_token = None;
    let r = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "c3", "line": "press return", "frame_seq": 1}]),
    );
    assert_eq!(r[0]["error"], "no_target_app");
    assert!(c.refusal_hints().next().is_none());
}

#[test]
fn unsupported_directory_queries_do_not_expand_to_a_tree() {
    assert!(!CAPABILITIES.contains(&"ax.directory"));
    let (mut c, mut brain, h) = session(Mode::Drive);
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect(ev::FRAME_META);
    let count = h.ax_reads.borrow().len();
    for query in [
        json!({"query_id":"q3", "directory_side":"right"}),
        json!({"query_id":"q4", "directory_app":"Files"}),
        json!({"query_id":"q2", "directory_frame":1, "directory_names":["Folder"], "directory_gesture":"open"}),
    ] {
        brain.say("ax.query", query);
        c.pump(T).unwrap();
        let reply = brain.expect("ax.result");
        assert_eq!(reply["elements"], json!([]));
        assert_eq!(h.ax_reads.borrow().len(), count);
    }
}

fn start_with_owner(
    cfg: ClientConfig,
    backends: freefall_client_core::backend::Backends,
) -> (Client<MemTransport>, Brain, Value) {
    let (client_end, brain_end) = mem_pair();
    let mut brain = Brain(brain_end);
    let token = cfg.owner_token.clone();
    let mut c = Client::new(cfg, client_end, backends);
    let handle = std::thread::spawn(move || {
        let create = brain.expect("session.create");
        let mut created = json!({"session": "s_1", "brain": "freefall/0.2"});
        if let (Some(tok), Some(nonce)) = (token.as_deref(), create["owner_nonce"].as_str()) {
            created["owner_proof"] = json!(freefall_client_core::owner::proof(
                tok,
                freefall_client_core::owner::Role::Brain,
                nonce
            ));
        }
        brain.say("session.created", created);
        (brain, create)
    });
    c.start(Duration::from_secs(1)).unwrap();
    let (brain, create) = handle.join().unwrap();
    (c, brain, create)
}

#[test]
fn readonly_mode_refuses_mutating_and_move_commands_but_allows_noop() {
    let (backends, h) = fakes::backends();
    let mut cfg = ClientConfig::new("freefall-test/0.1");
    cfg.mode = Mode::Drive;
    let (mut c, mut brain, _) = start_with_owner(cfg, backends);
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect(ev::FRAME_META);

    let r = command(
        &mut brain,
        &mut c,
        json!([
            {"cmd_id": "ro_click", "line": "click 100 100", "frame_seq": 1, "mode": "drive", "readonly_mode": true},
            {"cmd_id": "ro_type", "line": "type \"hi\"", "frame_seq": 1, "mode": "drive", "readonly_mode": true},
            {"cmd_id": "ro_move", "line": "move 120 120", "frame_seq": 1, "mode": "drive", "readonly_mode": true},
            {"cmd_id": "ro_wait", "line": "wait 1", "frame_seq": 1, "mode": "drive", "readonly_mode": true, "elapsed_credit_ms": 50.0}
        ]),
    );
    assert_eq!(r[0]["ok"], false);
    assert_eq!(r[0]["error"], "readonly_mode");
    assert_eq!(r[0]["observed"]["via"], "none");
    assert_eq!(r[1]["ok"], false);
    assert_eq!(r[1]["error"], "readonly_mode");
    assert_eq!(r[1]["observed"]["via"], "none");
    assert_eq!(r[2]["ok"], false);
    assert_eq!(r[2]["error"], "readonly_mode");
    assert_eq!(r[2]["observed"]["via"], "none");
    assert_eq!(r[3]["ok"], true);
    assert!(h.posted.borrow().is_empty(), "readonly_mode must never post input");
}

#[test]
fn newer_epoch_command_preempts_queued_wait_and_releases_held_shift() {
    let (mut c, mut brain, h) = drive_session();
    // Turn 2: hold shift, wait 5000ms, press b, release shift.
    brain.say(
        "computer.commands",
        json!({
            "cmds": [
                {"cmd_id": "e2_hold", "line": "hold shift", "frame_seq": 1, "mode": "drive", "epoch": 2},
                {"cmd_id": "e2_wait", "line": "wait 5000", "frame_seq": 1, "mode": "drive", "epoch": 2},
                {"cmd_id": "e2_b", "line": "press b", "frame_seq": 1, "mode": "drive", "epoch": 2},
                {"cmd_id": "e2_rel", "line": "release shift", "frame_seq": 1, "mode": "drive", "epoch": 2}
            ]
        }),
    );
    c.pump(T).unwrap();
    let r1 = brain.expect("computer.command.results")["results"].clone();
    assert_eq!(r1.as_array().unwrap().len(), 1);
    assert_eq!(r1[0]["cmd_id"], "e2_hold");
    assert_eq!(r1[0]["ok"], true);

    // While Turn 2 is paused in `wait 5000`, Turn 3 arrives with `press a`.
    brain.say(
        "computer.commands",
        json!({
            "cmds": [
                {"cmd_id": "e3_a", "line": "press a", "frame_seq": 1, "mode": "drive", "epoch": 3}
            ]
        }),
    );
    c.pump(T).unwrap();
    let r2 = brain.expect("computer.command.results")["results"].clone();
    let rows = r2.as_array().unwrap();
    assert_eq!(rows.len(), 4);
    for (idx, id) in [(0, "e2_wait"), (1, "e2_b"), (2, "e2_rel")] {
        assert_eq!(rows[idx]["cmd_id"], id);
        assert_eq!(rows[idx]["ok"], false);
        assert_eq!(rows[idx]["error"], "stale_context");
        assert_eq!(rows[idx]["observed"]["via"], "none");
    }
    assert_eq!(rows[3]["cmd_id"], "e3_a");
    assert_eq!(rows[3]["ok"], true);

    let posted: Vec<String> = h.posted.borrow().iter().map(|(_, e)| e.to_string()).collect();
    assert_eq!(
        posted,
        vec!["key_down shift", "key_up shift", "key_down a", "key_up a"],
        "stale Shift+B must never run and Shift must be released before Turn 3 runs"
    );
}

#[test]
fn newer_epoch_ink_draw_preempts_queued_wait_and_releases_held_shift() {
    let (mut c, mut brain, h) = drive_session();
    brain.say(
        "computer.commands",
        json!({
            "cmds": [
                {"cmd_id": "e2_hold", "line": "hold shift", "frame_seq": 1, "mode": "drive", "epoch": 2},
                {"cmd_id": "e2_wait", "line": "wait 5000", "frame_seq": 1, "mode": "drive", "epoch": 2},
                {"cmd_id": "e2_b", "line": "press b", "frame_seq": 1, "mode": "drive", "epoch": 2},
                {"cmd_id": "e2_rel", "line": "release shift", "frame_seq": 1, "mode": "drive", "epoch": 2}
            ]
        }),
    );
    c.pump(T).unwrap();
    let _ = brain.expect("computer.command.results");

    // Turn 3 sends an annotation (`ink.draw`) advancing epoch to 3 while Turn 2 waits with Shift held.
    brain.say(
        "ink.draw",
        json!({
            "shape": "box",
            "coord_space": "norm_1000",
            "frame_seq": 1,
            "params": {"x": 100, "y": 100, "w": 200, "h": 100},
            "epoch": 3
        }),
    );
    c.pump(T).unwrap();
    let r2 = brain.expect("computer.command.results")["results"].clone();
    let rows = r2.as_array().unwrap();
    assert_eq!(rows.len(), 3);
    for (idx, id) in [(0, "e2_wait"), (1, "e2_b"), (2, "e2_rel")] {
        assert_eq!(rows[idx]["cmd_id"], id);
        assert_eq!(rows[idx]["ok"], false);
        assert_eq!(rows[idx]["error"], "stale_context");
        assert_eq!(rows[idx]["observed"]["via"], "none");
    }

    let posted: Vec<String> = h.posted.borrow().iter().map(|(_, e)| e.to_string()).collect();
    assert_eq!(
        posted,
        vec!["key_down shift", "key_up shift"],
        "advancing epoch via ink.draw must veto stale actions AND release held Shift"
    );
}

#[test]
fn wait_deducts_elapsed_credit_ms() {
    let (backends, _) = fakes::backends();
    let mut cfg = ClientConfig::new("freefall-test/0.1");
    cfg.mode = Mode::Drive;
    let (mut c, mut brain, _) = start_with_owner(cfg, backends);
    let t0 = std::time::Instant::now();
    let r = command(
        &mut brain,
        &mut c,
        json!([
            {"cmd_id": "w_credit", "line": "wait 5000", "mode": "drive", "elapsed_credit_ms": 5000.0}
        ]),
    );
    assert_eq!(r[0]["ok"], true);
    assert!(t0.elapsed() < std::time::Duration::from_secs(1));
}

#[test]
fn final_review_gate_vetoes_stale_epoch_and_annotations_and_respects_confirm_risky() {
    use freefall_client_core::ax_guard::{AxReadOutcome, AxTargetSnapshot};
    use freefall_client_core::backend::{Accessibility, Backends, Capture, Overlay};
    use freefall_client_core::privacy::{AxNode, CapturePlan, TargetBinding};
    use freefall_client_core::protocol::{AxElement, DisplayInfo, InkDraw};
    use freefall_client_core::tile_diff::{TileDiffBackendKind, TileDiffSummary};
    use std::cell::RefCell;
    use std::rc::Rc;

    struct TestOverlay {
        pointer: Rc<RefCell<Vec<String>>>,
        drawn: Rc<RefCell<Vec<String>>>,
        cleared: Rc<RefCell<u32>>,
    }
    impl Overlay for TestOverlay {
        fn supports_draw(&self) -> bool {
            true
        }
        fn supports_norm1000(&self) -> bool {
            true
        }
        fn draw(&mut self, ink: &InkDraw, _region: [f64; 4], _frame: Option<[u32; 2]>) {
            self.drawn.borrow_mut().push(ink.shape.clone());
        }
        fn begin_pointer(
            &mut self,
            _serial: u64,
            _region: [f64; 4],
            _frame: [u32; 2],
            _x: f64,
            _y: f64,
            verb: &str,
            live: bool,
        ) {
            assert!(live);
            self.pointer.borrow_mut().push(format!("pointer:{verb}"));
        }
        fn finish_pointer(&mut self, _serial: u64, ok: bool, verb: &str) {
            if ok && verb == "click" {
                self.pointer.borrow_mut().push("ripple".into());
            }
        }
        fn clear(&mut self) {
            *self.cleared.borrow_mut() += 1;
        }
    }

    struct TileRoiCapture {
        inner: Box<dyn Capture>,
        mutated: Rc<RefCell<bool>>,
    }
    impl Capture for TileRoiCapture {
        fn displays(&self) -> Vec<DisplayInfo> {
            self.inner.displays()
        }
        fn display_bounds(&self, d: u32) -> Option<[f64; 4]> {
            self.inner.display_bounds(d)
        }
        fn grab(&mut self, d: u32, p: &CapturePlan) -> Result<freefall_client_core::backend::Frame, String> {
            self.inner.grab(d, p)
        }
        fn supports_tile_grid(&self) -> bool {
            true
        }
        fn last_tile_diff(&self) -> Option<TileDiffSummary> {
            Some(TileDiffSummary {
                rgb: vec![64u8; 3072],
                luma: vec![64u8; 1024],
                tile_max_delta: vec![20u8; 1024],
                luma_change_ratio: 0.125,
                rgb_change_ratio: 0.125,
                max_delta: 20,
                fine_changed_tiles: 1,
                changed: true,
                changed_rect: Some([10, 20, 60, 34]),
                diff_tiles: vec![[34, 64, 20, 8, 8]],
                diff_tile_overflow: false,
                backend: TileDiffBackendKind::Cpu,
            })
        }
        fn check_roi_mutated(&mut self, _source_seq: u32, _x: i32, _y: i32, _radius: u32) -> bool {
            *self.mutated.borrow()
        }
    }

    struct RiskyAx {
        inner: Box<dyn Accessibility>,
        outcome: Rc<RefCell<AxReadOutcome>>,
    }
    impl Accessibility for RiskyAx {
        fn tree(&mut self, t: TargetBinding, r: [f64; 4], f: [u32; 2]) -> Result<Vec<AxNode>, String> {
            self.inner.tree(t, r, f)
        }
        fn act(
            &mut self,
            t: TargetBinding,
            e: &AxElement,
            a: &freefall_client_core::backend::AxAction,
        ) -> Result<&'static str, String> {
            self.inner.act(t, e, a)
        }
        fn review_point(&mut self, _x: f64, _y: f64, _t: Option<TargetBinding>) -> AxReadOutcome {
            self.outcome.borrow().clone()
        }
    }

    let (mut b, h) = fakes::backends();
    let drawn = Rc::new(RefCell::new(Vec::new()));
    let pointer = Rc::new(RefCell::new(Vec::new()));
    let cleared = Rc::new(RefCell::new(0));
    let mutated = Rc::new(RefCell::new(false));
    let risk_outcome = Rc::new(RefCell::new(AxReadOutcome::Resolved(AxTargetSnapshot {
        role: "Button".into(),
        title: "立即支付".into(),
        ..Default::default()
    })));
    b = Backends {
        capture: Box::new(TileRoiCapture {
            inner: b.capture,
            mutated: mutated.clone(),
        }),
        ax: Box::new(RiskyAx {
            inner: b.ax,
            outcome: risk_outcome.clone(),
        }),
        input: b.input,
        probe: b.probe,
        overlay: Some(Box::new(TestOverlay {
            pointer: pointer.clone(),
            drawn: drawn.clone(),
            cleared: cleared.clone(),
        })),
    };

    let mut cfg = ClientConfig::new("stardive-windows/0.2");
    cfg.mode = Mode::Drive;
    cfg.confirm_risky = true;
    let (mut c, mut brain, create) = start_with_owner(cfg, b);
    let caps = create["capabilities"].as_array().unwrap();
    assert!(caps.contains(&json!("vision.tile_grid")));
    assert!(caps.contains(&json!("ink.norm1000")));
    assert!(caps.contains(&json!("draw")));
    assert!(!caps.contains(&json!("input.open_app")));

    // Capture populates FrameMeta.tile_grid (4096 base64 chars = 3072 RGB bytes), ratios & changed_rect.
    assert!(c.capture_once().unwrap());
    let _jpeg = brain.0.recv(std::time::Duration::from_secs(1)).unwrap();
    let meta_raw = match brain.0.recv(std::time::Duration::from_secs(1)).unwrap().unwrap() {
        freefall_client_core::transport::Incoming::Text(t) => serde_json::from_str::<Value>(&t).unwrap(),
        other => panic!("expected frame meta, got {other:?}"),
    };
    assert_eq!(meta_raw["type"], "media.frame.meta");
    assert_eq!(meta_raw["data"]["tile_grid"].as_str().unwrap().len(), 4096);
    assert_eq!(meta_raw["data"]["tile_diff_ratio"], 0.125);
    assert_eq!(meta_raw["data"]["changed_rect"], json!([10, 20, 60, 34]));
    assert_eq!(meta_raw["data"]["diff_tiles"], json!([[34, 64, 20, 8, 8]]));
    assert_eq!(meta_raw["data"]["diff_tile_overflow"], json!(false));

    // Gate 4 with confirm_risky = true blocks click on "立即支付" (epoch present -> direct review).
    let r = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "pay1", "line": "click 100 100", "frame_seq": 1, "mode": "drive", "epoch": 1}]),
    );
    assert_eq!(r[0]["ok"], false);
    assert_eq!(r[0]["error"], "local_ax_guard_cancelled");
    assert!(h.posted.borrow().is_empty());

    // Gate 3 blocks click when 64x64 ROI mutated.
    *risk_outcome.borrow_mut() = AxReadOutcome::Empty;
    *mutated.borrow_mut() = true;
    let r = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "roi1", "line": "click 100 100", "frame_seq": 1, "mode": "drive", "epoch": 1}]),
    );
    assert_eq!(r[0]["ok"], false);
    assert_eq!(r[0]["error"], "stale_target");
    *mutated.borrow_mut() = false;

    // Local cursor and click feedback do not require the draw command vocabulary.
    c.cfg.pointer_visual = true;
    let r = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "click1", "line": "click 100 100", "frame_seq": 1, "mode": "drive", "epoch": 1}]),
    );
    assert_eq!(r[0]["ok"], true);
    assert_eq!(*pointer.borrow(), ["pointer:click", "ripple"]);

    // Gate 1: interrupt advances epoch floor to 2 and watermarks ts -> stale command & ink vetoed.
    c.final_gate().record_interrupt(50.0, true);
    let r = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "old1", "line": "click 100 100", "frame_seq": 1, "mode": "drive", "frame_ts": 49.0, "epoch": 1}]),
    );
    assert_eq!(r[0]["ok"], false);
    assert_eq!(r[0]["error"], "stale_context");

    assert_eq!(pointer.borrow().iter().filter(|e| *e == "ripple").count(), 1);

    // Stale ink.draw is dropped; fresh ink.norm1000 renders.
    let stale_ink = json!({
        "type": "ink.draw",
        "data": {"shape": "rect", "params": {"x": 100, "y": 100, "w": 200, "h": 100}, "coord_space": "norm_1000", "frame_ts": 49.0, "epoch": 1}
    });
    brain.0.send_text(stale_ink.to_string()).unwrap();
    c.pump(std::time::Duration::from_millis(50)).unwrap();
    assert!(drawn.borrow().is_empty());

    let fresh_ink = json!({
        "type": "ink.draw",
        "data": {"shape": "rect", "params": {"x": 100, "y": 100, "w": 200, "h": 100}, "coord_space": "norm_1000", "frame_ts": 55.0, "epoch": 2}
    });
    brain.0.send_text(fresh_ink.to_string()).unwrap();
    c.pump(std::time::Duration::from_millis(50)).unwrap();
    assert_eq!(*drawn.borrow(), vec!["rect".to_string()]);
}

#[test]
fn fullscreen_drive_syncs_real_pointer_in_client_state_and_audio_end() {
    let (mut c, mut brain, h) = session(Mode::Drive);
    *h.pointer.borrow_mut() = Some(Point { x: 420.0, y: 315.0 });
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect("media.frame.meta");
    let st = brain.expect("client.state");
    assert_eq!(st["pointer"], json!({"x": 420.0, "y": 315.0}));
    assert_eq!(st["frontmost_app"], Value::Null);

    // Unchanged pointer within 1 s does not spam duplicate client.state.
    c.sync_state().unwrap();
    assert!(brain.idle());

    // Moving the pointer immediately publishes the updated coordinate.
    *h.pointer.borrow_mut() = Some(Point { x: 640.0, y: 500.0 });
    c.sync_state().unwrap();
    let st2 = brain.expect("client.state");
    assert_eq!(st2["pointer"], json!({"x": 640.0, "y": 500.0}));

    // Standalone ASR (`transcribe_only`) must NEVER attach `pointer` (schema `maxProperties: 1`),
    // while `send_text` (`input.text.append`) carries the shared-display-filtered `pointer`
    // and suppresses off-display / negative-subpixel-rounded cursors.
    c.request_transcript("sensevoice:small".into()).unwrap();
    let audio_end = brain.expect("input.audio.end");
    assert_eq!(audio_end, json!({"transcribe_only": "sensevoice:small"}));

    c.send_text("click here").unwrap();
    let text_in = brain.expect("input.text.append");
    assert_eq!(text_in["pointer"], json!({"x": 640.0, "y": 500.0}));

    // Sub-pixel negative coordinate on left-adjacent unshared display (-0.4 rounds to 0.0)
    // must still be suppressed as off-display.
    *h.pointer.borrow_mut() = Some(Point { x: -0.4, y: 200.0 });
    c.send_text("off display").unwrap();
    let text_off = brain.expect("input.text.append");
    assert!(text_off.get("pointer").is_none());
}

#[test]
fn draw_visible_capability_matches_overlay_visibility_and_scope() {
    struct DrawCapOverlay;
    impl freefall_client_core::backend::Overlay for DrawCapOverlay {
        fn supports_draw(&self) -> bool {
            true
        }
        fn supports_norm1000(&self) -> bool {
            true
        }
        fn draw(&mut self, _ink: &InkDraw, _region: [f64; 4], _frame: Option<[u32; 2]>) {}
        fn clear(&mut self) {}
    }

    let make = |draw_visible: bool| -> Vec<String> {
        let (a, b) = mem_pair();
        let (mut back, _) = fakes::backends();
        back.overlay = Some(Box::new(DrawCapOverlay));
        let mut cfg = ClientConfig::new("stardive-windows/0.2");
        cfg.mode = Mode::Drive;
        cfg.draw_visible = draw_visible;
        cfg.scope = CaptureScope::FullScreen { display: 1 };
        let mut c = Client::new(cfg, a, back);
        let mut brain = Brain(b);
        brain.say("session.created", json!({"session": "s_1", "brain": "test"}));
        c.start(T).unwrap();
        let created = brain.expect("session.create");
        created["capabilities"]
            .as_array()
            .unwrap()
            .iter()
            .filter_map(Value::as_str)
            .map(str::to_string)
            .collect()
    };

    assert!(make(true).iter().any(|c| c == "draw.visible"));
    assert!(!make(false).iter().any(|c| c == "draw.visible"));
}

#[test]
fn element_table_propagates_help_ancestor_and_layer() {
    use freefall_client_core::privacy::{AxNode, element_table};

    let btn = AxNode {
        role: "button".into(),
        title: Some("Save".into()),
        help: Some("Save current file".into()),
        enabled: true,
        owner: Some(APP),
        rect: [40, 50, 80, 30],
        ..Default::default()
    };
    let menu_item = AxNode {
        role: "menuitem".into(),
        title: Some("Export PDF".into()),
        enabled: true,
        owner: Some(APP),
        rect: [100, 120, 120, 24],
        ..Default::default()
    };
    let menu = AxNode {
        role: "group".into(),
        title: Some("File Menu".into()),
        layer: Some("menu".into()),
        enabled: true,
        owner: Some(APP),
        rect: [90, 100, 160, 80],
        children: vec![menu_item],
        ..Default::default()
    };
    let unnamed_btn = AxNode {
        role: "button".into(),
        enabled: true,
        owner: Some(APP),
        rect: [120, 20, 32, 32],
        ..Default::default()
    };
    let toolbar = AxNode {
        role: "group".into(),
        title: Some("Main Toolbar".into()),
        enabled: true,
        owner: Some(APP),
        rect: [0, 0, 400, 80],
        children: vec![btn, unnamed_btn],
        ..Default::default()
    };
    let root = AxNode {
        role: "window".into(),
        title: Some("Editor".into()),
        enabled: true,
        owner: Some(APP),
        rect: [0, 0, 400, 300],
        children: vec![toolbar, menu],
        ..Default::default()
    };

    let (table, _) = element_table(&[root], APP, [400, 300]);
    // Layer controls ("menu") sort before background controls so >150 truncation never drops them.
    assert_eq!(table[0].title.as_deref(), Some("Export PDF"));
    assert_eq!(table[0].layer.as_deref(), Some("menu"));
    // Named controls omit redundant ancestor; unnamed controls inherit nearest named ancestor.
    assert_eq!(table[0].ancestor, None);

    let save = table.iter().find(|e| e.title.as_deref() == Some("Save")).unwrap();
    assert_eq!(save.help.as_deref(), Some("Save current file"));
    assert_eq!(save.ancestor, None);
    assert_eq!(save.layer, None);

    let unnamed = table.iter().find(|e| e.title.is_none() && e.role == "button").unwrap();
    assert_eq!(unnamed.ancestor.as_deref(), Some("Main Toolbar"));
}

#[test]
fn tdd_zero_delivery_always_populates_observed_and_keyboard_runs_without_frame() {
    // 1. Before any frame is captured, pure keyboard commands execute cleanly without frame_seq,
    // while pointer commands return `no_frame_mapping` with explicit zero-delivery `observed`.
    let (mut c, mut brain, h) = session(Mode::Drive);
    let r_key = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "k1", "line": "press return", "mode": "drive"}]),
    );
    assert_eq!(r_key[0]["ok"], json!(true), "{r_key:?}");
    assert_eq!(h.posted.borrow().len(), 2);

    let r_ptr = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "p1", "line": "click 10 20", "mode": "drive"}]),
    );
    assert_eq!(r_ptr[0]["ok"], json!(false));
    assert_eq!(r_ptr[0]["error"], json!("no_frame_mapping"));
    assert_eq!(r_ptr[0]["observed"], json!({"via": "none", "posted": "0"}));

    // 2. Evicted explicit `frame_seq` returns `stale_target` with zero-delivery `observed`
    // (allowing the brain to re-observe instead of terminal `no_frame_mapping`).
    for _ in 0..130 {
        c.capture_once().unwrap();
    }
    while !brain.idle() {}
    let r_evicted = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "ev1", "line": "press a", "frame_seq": 1, "mode": "drive"}]),
    );
    assert_eq!(r_evicted[0]["ok"], json!(false));
    assert_eq!(r_evicted[0]["error"], json!("stale_target"));
    assert_eq!(r_evicted[0]["observed"], json!({"via": "none", "posted": "0"}));

    // 3. Mode mismatch and malformed command also carry zero-delivery `observed`.
    let r_bad = command(
        &mut brain,
        &mut c,
        json!([
            {"cmd_id": "m1", "line": "press a", "mode": "background"},
            {"cmd_id": "b1", "line": "unknown_verb_xyz", "mode": "drive"}
        ]),
    );
    assert_eq!(r_bad[0]["observed"], json!({"via": "none", "posted": "0"}));
    assert_eq!(r_bad[1]["observed"], json!({"via": "none", "posted": "0"}));
}

#[test]
fn tdd_confirm_handoff_retry_with_handoff_flag_and_without_owner_token_succeeds() {
    let (client_end, brain_end) = mem_pair();
    let (backends, h) = fakes::backends();
    let mut cfg = ClientConfig::new("stardive-oss/0.1");
    cfg.mode = Mode::Drive;
    cfg.confirm = ConfirmPolicy::Defer;
    cfg.owner_token = None; // OSS direct live session has no owner_token
    let mut c = Client::new(cfg, client_end, backends);
    let mut brain = Brain(brain_end);
    c.capture_once().unwrap();
    while !brain.idle() {}

    // Ctrl+Return triggers Gate 4 send-chord review and issues a `cfm_` token even without owner_token.
    let first = command(
        &mut brain,
        &mut c,
        json!([{
            "cmd_id": "send1",
            "line": "press ctrl+return",
            "frame_seq": 1,
            "mode": "drive",
            "epoch": 1,
            "confirm_handoff": true
        }]),
    );
    assert_eq!(first[0]["ok"], json!(false));
    assert_eq!(first[0]["error"], json!("local_ax_guard_confirm"));
    let token = first[0]["observed"]["confirm_token"].as_str().unwrap().to_string();
    assert!(token.starts_with("cfm_"));
    assert!(h.posted.borrow().is_empty());

    // Brain retries the approved command WITH `confirm_handoff: true` still set alongside `confirm_token`.
    let retry = command(
        &mut brain,
        &mut c,
        json!([{
            "cmd_id": "send2",
            "line": "press ctrl+return",
            "frame_seq": 1,
            "mode": "drive",
            "epoch": 2,
            "confirm_handoff": true,
            "confirm_token": token
        }]),
    );
    assert_eq!(retry[0]["ok"], json!(true), "{retry:?}");
    assert_eq!(h.posted.borrow().len(), 4);
}

#[test]
fn tdd_takeover_emits_nack_only_without_duplicate_bad_command_or_wiping_frames() {
    let (mut c, mut brain, _h) = drive_session();
    c.set_user_monitor(monitor(vec![vec![], vec![CLICK]]));
    brain.say(
        "computer.commands",
        json!({"cmds": [cmd("c1", "hold shift"), cmd("c2", "press a")]}),
    );
    c.pump(T).unwrap();
    let (k1, d1) = brain.next();
    let (_k2, d2) = brain.next();
    let (nack, results) = if k1 == "computer.input.nack" {
        (d1, d2)
    } else {
        (d2, d1)
    };
    assert_eq!(nack["cmd_ids"], json!(["c2"]));
    // Only c1 (which executed before takeover) appears in command.results; c2 is ONLY in input.nack!
    let res_arr = results["results"].as_array().unwrap();
    assert_eq!(res_arr.len(), 1, "{res_arr:?}");
    assert_eq!(res_arr[0]["cmd_id"], json!("c1"));
    assert_eq!(res_arr[0]["ok"], json!(true));
}

#[test]
fn screens_asleep_rejects_late_commands_with_screen_unavailable_and_zero_delivery() {
    use std::sync::Arc;
    use std::sync::atomic::{AtomicBool, Ordering};

    let (mut c, mut brain, h) = session(Mode::Drive);
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect(ev::FRAME_META);

    // 1. Multi-gate OR semantics (display_asleep || screen_locked || session_inactive):
    //    both display_asleep and screen_locked set -> clearing only display_asleep keeps gate active.
    c.set_display_asleep(true);
    c.set_screen_locked(true);
    assert!(c.screens_asleep());
    assert!(!c.capture_once().unwrap(), "capture must drop late frames while asleep");

    let r1 = command(
        &mut brain,
        &mut c,
        json!([
            {"cmd_id": "s1", "line": "click 100 100", "frame_seq": 1, "mode": "drive"},
            {"cmd_id": "s1", "line": "click 100 100", "frame_seq": 1, "mode": "drive"}
        ]),
    );
    assert_eq!(
        r1.len(),
        1,
        "duplicate cmd_id must be deduped even while asleep: {r1:?}"
    );
    assert_eq!(r1[0]["ok"], json!(false));
    assert_eq!(r1[0]["error"], json!("screen_unavailable"));
    assert_eq!(r1[0]["observed"], json!({"via": "none", "posted": "0"}));
    assert!(h.posted.borrow().is_empty());

    // Clearing display_asleep while still screen_locked keeps rejecting.
    c.set_display_asleep(false);
    assert!(c.screens_asleep());
    let r2 = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "s2", "line": "press a", "frame_seq": 1, "mode": "drive"}]),
    );
    assert_eq!(r2[0]["error"], json!("screen_unavailable"));
    assert!(h.posted.borrow().is_empty());

    // Clearing screen_locked restores execution & capture.
    c.set_screen_locked(false);
    assert!(!c.screens_asleep());
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect(ev::FRAME_META);
    let r3 = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "s3", "line": "hold shift", "frame_seq": 2, "mode": "drive"}]),
    );
    assert_eq!(r3[0]["ok"], json!(true), "{r3:?}");
    assert!(!h.held.borrow().is_empty());

    // 2. Async cross-thread host flag (`bind_screen_unavailable`) firing during a queued wait
    //    releases held keys and drains queued commands with `screen_unavailable` + zero delivery!
    let external = Arc::new(AtomicBool::new(false));
    c.bind_screen_unavailable(Arc::clone(&external));
    brain.say(
        "computer.commands",
        json!({"cmds": [
            {"cmd_id": "w1", "line": "wait 25", "frame_seq": 2, "mode": "drive"},
            {"cmd_id": "s4", "line": "click 200 200", "frame_seq": 2, "mode": "drive"}
        ]}),
    );
    c.pump(Duration::from_millis(10)).unwrap();
    let posted_before = h.posted.borrow().len();
    external.store(true, Ordering::Release);
    c.pump(Duration::from_millis(10)).unwrap();
    let drained = brain.expect("computer.command.results")["results"]
        .as_array()
        .unwrap()
        .clone();
    assert_eq!(drained.len(), 2, "{drained:?}");
    assert_eq!(drained[0]["cmd_id"], json!("w1"));
    assert_eq!(drained[0]["error"], json!("screen_unavailable"));
    assert_eq!(drained[1]["cmd_id"], json!("s4"));
    assert_eq!(drained[1]["error"], json!("screen_unavailable"));
    assert_eq!(drained[1]["observed"], json!({"via": "none", "posted": "0"}));
    assert!(
        h.held.borrow().is_empty(),
        "held keys must be released on screen_unavailable"
    );
    // Only the compensating KeyUp for the held Shift key may be posted; `click 200 200` must never post!
    let new_events: Vec<String> = h.posted.borrow()[posted_before..]
        .iter()
        .map(|(_, ev)| ev.to_string())
        .collect();
    assert_eq!(new_events, vec!["key_up shift".to_string()]);

    // 3. Clearing external flag restores normal execution; queuing `[wait 5000, click]` and
    //    flickering `set_screen_locked(true)` -> `set_screen_locked(false)` MUST drain the
    //    pre-lock queue immediately so stale clicks NEVER execute after unlock!
    external.store(false, Ordering::Release);
    brain.say(
        "computer.commands",
        json!({"cmds": [
            {"cmd_id": "pre_w", "line": "wait 5000", "frame_seq": 2, "mode": "drive"},
            {"cmd_id": "pre_click", "line": "click 300 300", "frame_seq": 2, "mode": "drive"}
        ]}),
    );
    c.pump(Duration::from_millis(10)).unwrap();
    let posted_before_flicker = h.posted.borrow().len();
    c.set_screen_locked(true);
    c.set_screen_locked(false);
    c.pump(Duration::from_millis(10)).unwrap();
    let flicker_drained = brain.expect("computer.command.results")["results"]
        .as_array()
        .unwrap()
        .clone();
    assert_eq!(flicker_drained.len(), 2, "{flicker_drained:?}");
    assert_eq!(flicker_drained[0]["cmd_id"], json!("pre_w"));
    assert_eq!(flicker_drained[0]["error"], json!("screen_unavailable"));
    assert_eq!(flicker_drained[1]["cmd_id"], json!("pre_click"));
    assert_eq!(flicker_drained[1]["error"], json!("screen_unavailable"));
    assert_eq!(h.posted.borrow().len(), posted_before_flicker);

    // 4. Side channels (AxQuery, FrameRequest, sync_state, VoiceOut) are gated while asleep.
    c.set_display_asleep(true);
    brain.say("ax.query", json!({"query_id": "q_asleep"}));
    c.pump(Duration::from_millis(10)).unwrap();
    brain.say(ev::FRAME_REQUEST, json!({"max_edge": 1920}));
    c.pump(Duration::from_millis(10)).unwrap();
    assert!(!c.has_pending_inspect());
    c.sync_state().unwrap();
    let voice_frame = media::encode(media::MediaKind::VoiceOut, 1.0, 1, &[1u8; 32]);
    brain.0.send_binary(voice_frame).unwrap();
    c.pump(Duration::from_millis(10)).unwrap();
    assert_eq!(c.voice_frames_received(), 0);
    assert!(brain.idle(), "no ax.result or client.state while asleep");

    // 5. Race between `screens_asleep` and `final_gate.stopped()` (Tauri `session_lock` stop):
    //    buffered late `computer.commands` STILL emit canonical `screen_unavailable` before NACK!
    let token = freefall_client_core::final_gate::RunInterrupt::default();
    c.final_gate().bind_run(token.clone());
    brain.say(
        "computer.commands",
        json!({"cmds": [{"cmd_id": "late_race", "line": "click 50 50", "frame_seq": 2, "mode": "drive"}]}),
    );
    token.stop();
    c.pump(Duration::from_millis(10)).unwrap();
    let (k1, d1) = brain.next();
    assert_eq!(k1, "computer.command.results");
    assert_eq!(d1["results"][0]["cmd_id"], json!("late_race"));
    assert_eq!(d1["results"][0]["error"], json!("screen_unavailable"));
    assert_eq!(d1["results"][0]["observed"], json!({"via": "none", "posted": "0"}));
    assert_eq!(h.posted.borrow().len(), posted_before_flicker);
}

#[test]
fn dialog_hint_ttl_matches_macos_750ms_focus_hint_lifetime() {
    assert_eq!(
        freefall_client_core::session::DIALOG_HINT_TTL,
        Duration::from_millis(750)
    );
}

#[test]
fn seen_cmd_ids_never_evict_past_512_handles_out_of_order_nack_and_new_session() {
    let (mut c, mut brain, h) = drive_session();

    // 1. 520 unique canonical IDs (c_000000000001..c_000000000520) + arbitrary IDs ("first", "2".."513").
    let first_res = command(&mut brain, &mut c, json!([cmd("c_000000000001", "press a")]));
    assert_eq!(first_res[0]["ok"], true);
    let posted_after_first = h.posted.borrow().len();
    assert!(posted_after_first > 0);

    let batch_canon: Vec<Value> = (2u64..=520).map(|n| cmd(&format!("c_{n:012}"), "say \"ok\"")).collect();
    let batch_res = command(&mut brain, &mut c, Value::Array(batch_canon));
    assert_eq!(batch_res.len(), 519);

    // Replay c_000000000001 after 520 unique canonical commands -> dropped (no exec, no receipt).
    brain.say("computer.commands", json!({"cmds": [cmd("c_000000000001", "press a")]}));
    c.pump(T).unwrap();
    assert!(brain.idle(), "replayed c_000000000001 must emit no duplicate receipt");
    assert_eq!(h.posted.borrow().len(), posted_after_first);

    // Arbitrary string IDs past 512 ("first" + "2".."513").
    let arb_first = command(&mut brain, &mut c, json!([cmd("first", "press b")]));
    assert_eq!(arb_first[0]["ok"], true);
    let posted_after_arb = h.posted.borrow().len();
    assert!(posted_after_arb > posted_after_first);

    let batch_arb: Vec<Value> = (2..=513).map(|n| cmd(&n.to_string(), "say \"ok\"")).collect();
    let arb_res = command(&mut brain, &mut c, Value::Array(batch_arb));
    assert_eq!(arb_res.len(), 512);

    brain.say("computer.commands", json!({"cmds": [cmd("first", "press b")]}));
    c.pump(T).unwrap();
    assert!(
        brain.idle(),
        "replayed arbitrary 'first' must emit no duplicate receipt"
    );
    assert_eq!(h.posted.borrow().len(), posted_after_arb);

    // 2. Out-of-order canonical IDs and skipped gaps across 600 commands.
    let ooo_res = command(
        &mut brain,
        &mut c,
        json!([
            cmd("c_000000000903", "say \"3\""),
            cmd("c_000000000901", "say \"1\""),
            cmd("c_000000000902", "say \"2\"")
        ]),
    );
    assert_eq!(ooo_res.len(), 3);
    brain.say(
        "computer.commands",
        json!({"cmds": [
            cmd("c_000000000901", "press c"),
            cmd("c_000000000902", "press c"),
            cmd("c_000000000903", "press c")
        ]}),
    );
    c.pump(T).unwrap();
    assert!(brain.idle());
    assert_eq!(h.posted.borrow().len(), posted_after_arb);

    let gap_start = command(&mut brain, &mut c, json!([cmd("c_000000001001", "say \"g1\"")]));
    assert_eq!(gap_start.len(), 1);
    let gap_after: Vec<Value> = (1003u64..=1602)
        .map(|n| cmd(&format!("c_{n:012}"), "say \"g\""))
        .collect();
    assert_eq!(command(&mut brain, &mut c, Value::Array(gap_after)).len(), 600);
    brain.say("computer.commands", json!({"cmds": [cmd("c_000000001001", "press c")]}));
    c.pump(T).unwrap();
    assert!(brain.idle());
    assert_eq!(h.posted.borrow().len(), posted_after_arb);

    // 3. Replay of a cancelled (LiveActivity cancel_actions) or NACKed cmd_id is rejected.
    brain.say(
        "computer.commands",
        json!({"cmds": [
            cmd("c_000000002001", "wait 5000"),
            cmd("c_000000002002", "press d")
        ]}),
    );
    c.pump(T).unwrap();
    brain.say(
        "live.activity",
        json!({"who": "user", "active": true, "interrupted": true, "cancel_actions": true}),
    );
    c.pump(T).unwrap();
    while !brain.idle() {}
    let posted_after_cancel = h.posted.borrow().len();
    brain.say("computer.commands", json!({"cmds": [cmd("c_000000002002", "press d")]}));
    c.pump(T).unwrap();
    assert!(brain.idle(), "replayed cancelled cmd_id must emit no receipt");
    assert_eq!(h.posted.borrow().len(), posted_after_cancel);

    brain.say(
        "computer.commands",
        json!({"cmds": [
            cmd("c_000000002003", "hold shift"),
            cmd("c_000000002004", "wait 5000"),
            cmd("c_000000002005", "press e")
        ]}),
    );
    c.pump(T).unwrap();
    brain.expect("computer.command.results");
    assert_eq!(c.on_user_event(CLICK).unwrap(), Decision::Interrupt);
    let nack = brain.expect("computer.input.nack");
    assert_eq!(nack["cmd_ids"], json!(["c_000000002004", "c_000000002005"]));
    let posted_after_nack = h.posted.borrow().len();
    brain.say("computer.commands", json!({"cmds": [cmd("c_000000002005", "press e")]}));
    c.pump(T).unwrap();
    assert!(brain.idle(), "replayed NACKed cmd_id must emit no receipt");
    assert_eq!(h.posted.borrow().len(), posted_after_nack);

    // 4. New session starts fresh from c_000000000001 cleanly.
    brain.say("session.created", json!({"session": "s_2", "brain": "freefall/0.2"}));
    c.pump(T).unwrap();
    let fresh_res = command(&mut brain, &mut c, json!([cmd("c_000000000001", "press f")]));
    assert_eq!(fresh_res.len(), 1);
    assert_eq!(fresh_res[0]["ok"], true);
    assert!(h.posted.borrow().len() > posted_after_nack);
}

#[test]
fn command_result_at_uses_posted_timestamp_and_unverified_failures_report_posted() {
    use std::cell::RefCell;
    use std::rc::Rc;

    #[derive(Clone)]
    struct DelayedOutcome {
        result: Result<&'static str, &'static str>,
        via: &'static str,
        delay: Duration,
    }

    struct DelayedPostedInput {
        inner: Box<dyn Input>,
        next: Rc<RefCell<DelayedOutcome>>,
        posted_at: Option<Instant>,
        posted_via: Option<&'static str>,
    }

    impl Input for DelayedPostedInput {
        fn name(&self) -> &'static str {
            self.inner.name()
        }
        fn post(
            &mut self,
            events: &[PlannedEvent],
            mode: Mode,
            target: Option<TargetBinding>,
        ) -> Result<&'static str, String> {
            let spec = self.next.borrow().clone();
            let _ = self.inner.post(events, mode, target);
            self.posted_at = Some(Instant::now());
            self.posted_via = Some(spec.via);
            std::thread::sleep(spec.delay);
            match spec.result {
                Ok(v) => Ok(v),
                Err(e) => Err(e.into()),
            }
        }
        fn held(&self) -> Vec<String> {
            self.inner.held()
        }
        fn release_all(&mut self) -> Result<Vec<String>, String> {
            self.inner.release_all()
        }
        fn let_go(&mut self) -> Result<Vec<String>, String> {
            // Mirror WinInput::release_with wiping posted_at on cleanup; session must preserve pre-let_go facts.
            self.posted_at = None;
            self.posted_via = None;
            self.inner.let_go()
        }
        fn take_posted_at(&mut self) -> Option<Instant> {
            self.posted_at.take()
        }
        fn take_posted_via(&mut self) -> Option<&'static str> {
            self.posted_via.take()
        }
    }

    let outcome = Rc::new(RefCell::new(DelayedOutcome {
        result: Ok("hid-events"),
        via: "hid-events",
        delay: Duration::from_millis(45),
    }));
    let outcome_for_input = Rc::clone(&outcome);
    let (mut c, mut brain, _h) = drive_session_with(move |inner| {
        Box::new(DelayedPostedInput {
            inner,
            next: outcome_for_input,
            posted_at: None,
            posted_via: None,
        })
    });

    // 1. Successful posted command with delayed post-dispatch readback: `at` reflects posted_at, not post_run.
    let before_ok = c.now();
    let ok_res = command(&mut brain, &mut c, json!([cmd("c_000000000001", "press a")]));
    let after_ok = c.now();
    assert_eq!(ok_res[0]["ok"], true);
    let ok_at = ok_res[0]["at"].as_f64().unwrap();
    assert!(
        ok_at >= before_ok && after_ok - ok_at >= 0.030,
        "ok receipt at={ok_at} must reflect posted_at before delayed return (before={before_ok}, after={after_ok})"
    );

    // 2. Unverified AX/post-delivery failure (`press_unverified` via `ax-press`) preserves posted_at and reports posted.
    *outcome.borrow_mut() = DelayedOutcome {
        result: Err("press_unverified"),
        via: "ax-press",
        delay: Duration::from_millis(45),
    };
    let before_press = c.now();
    let press_res = command(&mut brain, &mut c, json!([cmd("c_000000000002", "click 20 30")]));
    let after_press = c.now();
    assert_eq!(press_res[0]["ok"], false);
    assert_eq!(press_res[0]["error"], "press_unverified");
    assert_eq!(
        press_res[0]["observed"],
        json!({"via": "ax-press", "posted": "unknown"})
    );
    let press_at = press_res[0]["at"].as_f64().unwrap();
    assert!(
        press_at >= before_press && after_press - press_at >= 0.030,
        "press_unverified receipt at={press_at} must reflect posted_at (before={before_press}, after={after_press})"
    );
    assert!(c.take_action_posted_at().is_some());

    // 3. `effect_unknown` on Alt+F4 reports `via` + `posted: "unknown"` + `quit: "unverified"`,
    //    uses pre-wait `posted_at` (earlier than flushed `stale_target` receipts), and flushes queue cleanly.
    *outcome.borrow_mut() = DelayedOutcome {
        result: Err("effect_unknown"),
        via: "hid-events",
        delay: Duration::from_millis(45),
    };
    c.cfg.platform = Some("windows".into());
    let flush_res = command(
        &mut brain,
        &mut c,
        json!([
            cmd("c_000000000003", "press alt+f4"),
            cmd("c_000000000004", "click 10 20")
        ]),
    );
    assert_eq!(flush_res.len(), 2);
    assert_eq!(flush_res[0]["ok"], false);
    assert_eq!(flush_res[0]["error"], "effect_unknown");
    assert_eq!(
        flush_res[0]["observed"],
        json!({"via": "hid-events", "posted": "unknown", "quit": "unverified"})
    );
    assert_eq!(flush_res[1]["cmd_id"], "c_000000000004");
    assert_eq!(flush_res[1]["ok"], false);
    assert_eq!(flush_res[1]["error"], "stale_target");
    assert_eq!(flush_res[1]["observed"], json!({"via": "none", "posted": "0"}));
    let close_at = flush_res[0]["at"].as_f64().unwrap();
    let flush_at = flush_res[1]["at"].as_f64().unwrap();
    assert!(
        flush_at - close_at >= 0.030,
        "effect_unknown at={close_at} must reflect posted_at before delayed flush at={flush_at}"
    );
    assert!(c.take_action_posted_at().is_some());
}

#[test]
fn prefer_hid_bypasses_ax_flag_rejects_conflicts_and_keeps_gate4() {
    let (mut c, mut brain, _h) = drive_session();

    // 1. Conflicting combinations with `prefer_hid: true` fail closed with zero-delivery `bad_command`.
    let conflicts = command(
        &mut brain,
        &mut c,
        json!([
            {"cmd_id": "p1", "line": "click 20 30", "frame_seq": 1, "mode": "drive", "ax_only": true, "prefer_hid": true},
            {"cmd_id": "p2", "line": "press #1", "frame_seq": 1, "mode": "drive", "element": {"table": "ui_1", "n": 1}, "prefer_hid": true},
            {"cmd_id": "p3", "line": "press #1", "frame_seq": 1, "mode": "drive", "prefer_hid": true},
            {"cmd_id": "p3b", "line": "point #1", "frame_seq": 1, "mode": "drive", "prefer_hid": true},
            {"cmd_id": "p3c", "line": "box #1", "frame_seq": 1, "mode": "drive", "prefer_hid": true},
            {"cmd_id": "p3d", "line": "ink box #1", "frame_seq": 1, "mode": "drive", "prefer_hid": true},
            {"cmd_id": "p4", "line": "type \"hi\"", "seq": 1, "frame_seq": 1, "mode": "background", "after_click": "c0", "prefer_hid": true},
            {"cmd_id": "p5", "line": "double 20 30", "frame_seq": 1, "mode": "drive", "open_folder": {"table": "dir_1", "n": 1}, "prefer_hid": true}
        ]),
    );
    assert_eq!(conflicts.len(), 8);
    for r in &conflicts {
        assert_eq!(r["ok"], false, "expected conflict rejection: {r}");
        assert!(
            r["error"].as_str().unwrap_or("").starts_with("bad_command:"),
            "expected bad_command, got {r}"
        );
        assert_eq!(r["observed"]["via"], "none", "expected zero delivery: {r}");
    }

    // 1b. `readonly_mode: true` takes precedence over `prefer_hid` conflict (Mac parity),
    // and `prefer_hid: false` does NOT trigger the `prefer_hid` conflict guard.
    let parity_res = command(
        &mut brain,
        &mut c,
        json!([
            {"cmd_id": "p_ro", "line": "click 20 30", "frame_seq": 1, "mode": "drive", "readonly_mode": true, "ax_only": true, "prefer_hid": true},
            {"cmd_id": "p_false", "line": "press #1", "frame_seq": 1, "mode": "drive", "element": {"table": "ui_1", "n": 1}, "ax_only": true, "prefer_hid": false}
        ]),
    );
    assert_eq!(parity_res[0]["error"], "readonly_mode");
    assert_eq!(parity_res[0]["observed"]["via"], "none");
    assert_eq!(parity_res[1]["error"], "no_target_app");
    assert_eq!(parity_res[1]["observed"]["via"], "none");

    // 2. Valid `prefer_hid: true` click executes via `hid-events` and `allows_ax_execution` is false.
    let parsed_hid: WireCommand = serde_json::from_value(json!({
        "cmd_id": "p_ok",
        "line": "click 20 30",
        "frame_seq": 1,
        "mode": "drive",
        "prefer_hid": true
    }))
    .unwrap();
    assert!(!freefall_client_core::session::allows_ax_execution(&parsed_hid));
    let parsed_default: WireCommand = serde_json::from_value(json!({
        "cmd_id": "p_def",
        "line": "click 20 30",
        "frame_seq": 1,
        "mode": "drive"
    }))
    .unwrap();
    assert!(freefall_client_core::session::allows_ax_execution(&parsed_default));

    let ok_res = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "p_ok", "line": "click 20 30", "frame_seq": 1, "mode": "drive", "prefer_hid": true}]),
    );
    assert_eq!(ok_res[0]["ok"], true);
    assert_eq!(ok_res[0]["observed"]["via"], "hid-events");

    // 3. Gate 4 `confirm_handoff` still triggers under `prefer_hid: true` and succeeds on `confirm_token` retry.
    let (client_end, brain_end) = mem_pair();
    let (backends, h2) = fakes::backends();
    let mut cfg = ClientConfig::new("stardive-oss/0.1");
    cfg.mode = Mode::Drive;
    cfg.confirm = ConfirmPolicy::Defer;
    let mut c2 = Client::new(cfg, client_end, backends);
    let mut brain2 = Brain(brain_end);
    c2.capture_once().unwrap();
    while !brain2.idle() {}
    let first = command(
        &mut brain2,
        &mut c2,
        json!([{
            "cmd_id": "ph_send1",
            "line": "press ctrl+return",
            "frame_seq": 1,
            "mode": "drive",
            "epoch": 1,
            "confirm_handoff": true,
            "prefer_hid": true
        }]),
    );
    assert_eq!(first[0]["ok"], json!(false));
    assert_eq!(first[0]["error"], json!("local_ax_guard_confirm"));
    assert_eq!(first[0]["observed"]["via"], json!("none"));
    assert_eq!(first[0]["observed"]["posted"], json!("0"));
    let token = first[0]["observed"]["confirm_token"].as_str().unwrap().to_string();
    assert!(h2.posted.borrow().is_empty());

    let retry = command(
        &mut brain2,
        &mut c2,
        json!([{
            "cmd_id": "ph_send2",
            "line": "press ctrl+return",
            "frame_seq": 1,
            "mode": "drive",
            "epoch": 2,
            "confirm_handoff": true,
            "confirm_token": token,
            "prefer_hid": true
        }]),
    );
    assert_eq!(retry[0]["ok"], json!(true), "{retry:?}");
    assert_eq!(retry[0]["observed"]["via"], json!("hid-events"));
    assert!(!h2.posted.borrow().is_empty());

    // 4. `confirm_token` retry combined with conflicting `prefer_hid` + `element`/`ax_only`
    // fails closed with `bad_command`, zero delivery, and consumes the single-use token (Mac parity).
    let second = command(
        &mut brain2,
        &mut c2,
        json!([{
            "cmd_id": "ph_send3",
            "line": "press ctrl+return",
            "frame_seq": 1,
            "mode": "drive",
            "epoch": 3,
            "confirm_handoff": true,
            "prefer_hid": true
        }]),
    );
    let token2 = second[0]["observed"]["confirm_token"].as_str().unwrap().to_string();
    let bad_retry = command(
        &mut brain2,
        &mut c2,
        json!([{
            "cmd_id": "ph_send4",
            "line": "press ctrl+return",
            "frame_seq": 1,
            "mode": "drive",
            "epoch": 4,
            "confirm_token": token2,
            "element": {"table": "ui_1", "n": 1},
            "prefer_hid": true
        }]),
    );
    assert_eq!(bad_retry[0]["ok"], json!(false));
    assert!(
        bad_retry[0]["error"].as_str().unwrap_or("").starts_with("bad_command:"),
        "expected bad_command, got {bad_retry:?}"
    );
    assert_eq!(bad_retry[0]["observed"]["via"], json!("none"));
    // Replaying the consumed token now fails with stale_target.
    let replay = command(
        &mut brain2,
        &mut c2,
        json!([{
            "cmd_id": "ph_send5",
            "line": "press ctrl+return",
            "frame_seq": 1,
            "mode": "drive",
            "epoch": 5,
            "confirm_token": token2,
            "prefer_hid": true
        }]),
    );
    assert_eq!(replay[0]["ok"], json!(false));
    assert_eq!(replay[0]["error"], json!("stale_target"));
}

#[test]
fn quit_dialog_shown_receipt_flushes_queue_without_effect_unknown() {
    let (mut c, mut brain, h) = session(Mode::Drive);
    c.cfg.platform = Some("windows".into());
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect(ev::FRAME_META);
    *h.next_quit_outcome.borrow_mut() = Some("dialog_shown");
    let res = command(
        &mut brain,
        &mut c,
        json!([
            {"cmd_id": "c_000000000010", "line": "press alt+f4", "frame_seq": 1},
            {"cmd_id": "c_000000000011", "line": "click 10 20", "frame_seq": 1}
        ]),
    );
    assert_eq!(res.len(), 2);
    assert_eq!(res[0]["cmd_id"], "c_000000000010");
    assert_eq!(res[0]["ok"], true);
    assert!(res[0]["error"].is_null());
    assert_eq!(res[0]["observed"], json!({"via": "hid-events", "quit": "dialog_shown"}));
    assert_eq!(res[1]["cmd_id"], "c_000000000011");
    assert_eq!(res[1]["ok"], false);
    assert_eq!(res[1]["error"], "stale_target");
    assert_eq!(res[1]["observed"], json!({"via": "none", "posted": "0"}));
    assert!(c.take_action_posted_at().is_some());
}
