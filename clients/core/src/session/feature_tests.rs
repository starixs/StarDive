use super::*;
use crate::ax_guard::{AxReadOutcome, AxTargetSnapshot};
use crate::backend::{Accessibility, AxAction, Capture, Frame, Overlay};
use crate::fakes::{self, FakeHandles};
use crate::transport::{MemTransport, mem_pair};
use std::{
    cell::{Cell, RefCell},
    rc::Rc,
};

#[derive(Clone, Default)]
struct Desktop {
    evidence: Rc<Cell<u8>>,
    copied: Rc<Cell<Option<[u32; 4]>>>,
    copied_png: Rc<RefCell<Option<String>>>,
    drawn: Rc<RefCell<Vec<String>>>,
    secure: Rc<Cell<bool>>,
}
impl Capture for Desktop {
    fn displays(&self) -> Vec<DisplayInfo> {
        vec![]
    }
    fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
        (display == 1).then_some([0., 0., 800., 600.])
    }
    fn grab(&mut self, _: u32, _: &privacy::CapturePlan) -> Result<Frame, String> {
        unreachable!()
    }
    fn review_stamp(&mut self, _: u32, _: Option<(i32, i32)>) -> Option<Vec<u8>> {
        Some(vec![self.evidence.get()])
    }
    fn copy_region(&mut self, seq: u32, r: [u32; 4]) -> Result<(), String> {
        assert_eq!(seq, 1);
        self.copied.set(Some(r));
        Ok(())
    }
    fn copy_image(&mut self, png_base64: &str) -> Result<(), String> {
        *self.copied_png.borrow_mut() = Some(png_base64.to_owned());
        Ok(())
    }
}
impl Accessibility for Desktop {
    fn tree(&mut self, _: TargetBinding, _: [f64; 4], _: [u32; 2]) -> Result<Vec<privacy::AxNode>, String> {
        unreachable!()
    }
    fn act(&mut self, _: TargetBinding, _: &AxElement, _: &AxAction) -> Result<&'static str, String> {
        unreachable!()
    }
    fn review_point(&mut self, x: f64, _: f64, _: Option<TargetBinding>) -> AxReadOutcome {
        if x > 50. {
            return AxReadOutcome::TimedOut;
        }
        AxReadOutcome::Resolved(AxTargetSnapshot {
            role: "Button".into(),
            title: "删除 secret".into(),
            value: "draft".into(),
            ..Default::default()
        })
    }
}
impl Overlay for Desktop {
    fn dismiss_latest(&mut self) -> Option<Vec<String>> {
        Some(vec!["foo".into()])
    }
    fn supports_draw(&self) -> bool {
        true
    }
    fn check_area(&mut self, _: &str, _: &Value, _: Mapping) -> Result<(), String> {
        if self.secure.get() {
            Err("secure_input".into())
        } else {
            Ok(())
        }
    }
    fn annotate(&mut self, shape: &str, args: Value, m: Mapping) -> Result<(), String> {
        self.check_area(shape, &args, m)?;
        self.drawn.borrow_mut().push(shape.into());
        Ok(())
    }
    fn draw(&mut self, _: &InkDraw, _: [f64; 4], _: Option<[u32; 2]>) {}
    fn clear(&mut self) {
        self.drawn.borrow_mut().push("clear".into());
    }
}

fn fixture() -> (Client<MemTransport>, MemTransport, Desktop, FakeHandles) {
    let (tx, rx) = mem_pair();
    let (mut b, h) = fakes::backends();
    let d = Desktop::default();
    b.capture = Box::new(d.clone());
    b.ax = Box::new(d.clone());
    b.overlay = Some(Box::new(d.clone()));
    let mut cfg = ClientConfig::new("windows");
    cfg.platform = Some("windows".into());
    cfg.owner_token = Some("owner".into());
    cfg.confirm = ConfirmPolicy::Defer;
    let mut c = Client::new(cfg, tx, b);
    c.session = Some("test".into());
    c.frames.push_back((
        1,
        Mapping {
            frame: [800, 600],
            region: [0., 0., 800., 600.],
        },
    ));
    c.seq = 1;
    (c, rx, d, h)
}

fn cmd(line: &str) -> WireCommand {
    serde_json::from_value(json!({"cmd_id":"c1","line":line,"seq":1,"frame_seq":1,"mode":"drive"})).unwrap()
}

#[test]
fn emergency_revokes_local_card_before_worker_cleanup() {
    use crate::final_gate::RunInterrupt;

    let (mut c, _peer, _, h) = fixture();
    let run = RunInterrupt::default();
    c.final_gate().bind_run(run.clone());
    let mut action = cmd("click 10 20");
    action.confirm_handoff = Some(true);
    action.sensitive_intent = Some(true);
    let obs = c.execute(&action).observed.unwrap();
    let id = "local-c1";
    c.handle(&BrainEvent::ConfirmRequest(ConfirmRequest {
        confirm_id: id.into(),
        cmd_id: Some("c1".into()),
        summary: obs["confirm_summary"].as_str().unwrap().into(),
        countdown_s: 30.,
        voice: None,
    }))
    .unwrap();
    assert!(c.review_active(id));
    run.stop();
    assert!(!c.review_active(id));
    assert!(c.send_confirm_reply(id, true).is_err());
    c.send_user_stop().unwrap();
    c.reset_stopped_for_new_run();
    c.final_gate().bind_run(RunInterrupt::default());
    assert!(!c.review_active(id));
    assert!(!c.stopped());
    assert!(h.posted.borrow().is_empty());
}

#[test]
fn local_gate_only_releases_the_exact_approved_action_once() {
    for line in ["click 10 20", "click 100 40", "press shift+delete"] {
        for case in [
            "accept",
            "deny",
            "timeout",
            "no_decision",
            "drift",
            "restored",
            "mismatch",
            "token",
            "missing",
            "wrong_id",
            "interrupt",
            "epoch",
            "read_only",
            "stop",
        ] {
            let (mut c, _peer, d, h) = fixture();
            let mut a = cmd(line);
            a.confirm_handoff = Some(true);
            a.sensitive_intent = Some(true);
            let refusal = c.execute(&a);
            assert_eq!(refusal.error.as_deref(), Some("local_ax_guard_confirm"), "{line}");
            let obs = refusal.observed.unwrap();
            assert_eq!(obs["posted"], "0");
            assert_eq!(obs["via"], "none");
            assert!(!obs.to_string().contains("secret") && !obs.to_string().contains("draft"));
            assert!(h.posted.borrow().is_empty());
            let id = "local-c1";
            c.handle(&BrainEvent::ConfirmRequest(ConfirmRequest {
                confirm_id: id.into(),
                cmd_id: Some("c1".into()),
                summary: obs["confirm_summary"].as_str().unwrap().into(),
                countdown_s: 30.,
                voice: None,
            }))
            .unwrap();
            if case == "timeout" {
                c.review.as_mut().unwrap().deadline = Instant::now();
            }
            if case != "no_decision" {
                c.send_confirm_reply(id, case != "deny").unwrap();
            }
            a.confirm_token = Some(obs["confirm_token"].as_str().unwrap().into());
            a.confirm_handoff = None;
            match case {
                "drift" => d.evidence.set(1),
                "restored" => {
                    d.evidence.set(1);
                    c.review.as_mut().unwrap().checked -= Duration::from_secs(1);
                    c.poll_user().unwrap();
                    d.evidence.set(0);
                }
                "mismatch" => a.line = "click 7 8".into(),
                "missing" => {
                    a.confirm_token = None;
                    a.sensitive_intent = None;
                }
                "wrong_id" => a.cmd_id = "another".into(),
                "interrupt" => {
                    c.final_gate.record_interrupt(1., true);
                }
                "token" => a.confirm_token = Some("wrong".into()),
                "epoch" => a.epoch = Some(9),
                "read_only" => a.readonly_mode = Some(true),
                "stop" => {
                    c.release_input();
                }
                _ => {}
            }
            let result = c.execute(&a);
            assert_eq!(result.ok, case == "accept", "{line} {case} {result:?}");
            let count = h.posted.borrow().len();
            assert_eq!(count > 0, case == "accept");
            a.confirm_token = Some(obs["confirm_token"].as_str().unwrap().into());
            assert!(!c.execute(&a).ok);
            assert_eq!(h.posted.borrow().len(), count);
        }
    }
}

#[test]
fn a_cancelled_live_turn_retires_its_card_before_the_next_poll() {
    for (activity, keep) in [
        (json!({"who":"agent","active":false,"cancel_actions":true}), false),
        (json!({"who":"agent","active":false,"interrupted":true}), false),
        (
            json!({"who":"agent","active":false,"interrupted":true,"cancel_actions":false}),
            true,
        ),
    ] {
        let (mut c, _peer, _, h) = fixture();
        let mut offer = cmd("click 10 20");
        offer.confirm_handoff = Some(true);
        offer.sensitive_intent = Some(true);
        assert_eq!(c.execute(&offer).error.as_deref(), Some("local_ax_guard_confirm"));
        let id = "local-c1";
        let summary = c.review.as_ref().unwrap().summary.to_owned();
        c.handle(&BrainEvent::ConfirmRequest(ConfirmRequest {
            confirm_id: id.into(),
            cmd_id: Some("c1".into()),
            summary,
            countdown_s: 30.,
            voice: None,
        }))
        .unwrap();
        assert!(c.review_active(id));

        let event = BrainEvent::parse(&json!({"type":"live.activity","data":activity}).to_string()).unwrap();
        c.handle(&event).unwrap();
        assert_eq!(c.review_active(id), keep);
        assert!(h.posted.borrow().is_empty());
    }
}

#[test]
fn command_stream_draws_copies_and_clears_without_injecting_input() {
    let (mut c, mut peer, d, h) = fixture();
    for line in [
        "box 1 2 80 40 @foo keep",
        "circle 8 9 3",
        "ellipse 1 2 30 40",
        "line 0 1 2 3",
        "arrow 1 2 3 4",
        "stroke 1 2 3 4",
        "pen 1 2 3 4",
        "step 2 20 30",
        "label 20 30 \"hi\"",
        "card 20 30 \"hi\"",
        "text 20 30 \"hi\"",
        "marker 20 30 1 2",
        "highlight 1 2 3 4",
        "erase @foo",
        "erase 1 2 3 4",
        "clear",
        "answer \"ok\"",
    ] {
        let result = c.execute(&cmd(line));
        assert!(result.ok, "{line}: {result:?}");
        assert_eq!(
            d.drawn.borrow().last().unwrap(),
            line.split_whitespace().next().unwrap()
        );
    }
    let mut copy = cmd("copy 1 2 40 30");
    copy.readonly_mode = Some(true);
    assert!(!c.execute(&copy).ok);
    copy.readonly_mode = None;
    d.secure.set(true);
    assert!(!c.execute(&copy).ok);
    assert!(!c.execute(&cmd("box 1 2 40 30")).ok);
    d.secure.set(false);
    for bad in [
        "box 790 5 50 50",
        "copy -1 0 8 8",
        "copy 1 2 900 50",
        "step 100 5 5",
        "stroke 1 1",
    ] {
        assert!(!c.execute(&cmd(bad)).ok, "{bad}");
    }
    assert!(d.copied.get().is_none());
    let receipt = c.execute(&copy).observed.unwrap();
    assert_eq!(receipt["copied"], "picture");
    assert_eq!(receipt["highlighted"], true);
    assert_eq!(d.copied.get(), Some([1, 2, 40, 30]));
    // Brain-supplied `image.png` takes precedence over `copy_region` and works without an overlay.
    d.copied.set(None);
    c.b.overlay = None;
    let mut copy_with_img = cmd("copy 1 2 40 30");
    copy_with_img.image = Some(CommandImage {
        png: "iVBORw0KGgo=".into(),
        width: Some(40),
        height: Some(30),
    });
    let img_receipt = c.execute(&copy_with_img).observed.unwrap();
    assert_eq!(img_receipt["copied"], "picture");
    assert_eq!(img_receipt["highlighted"], false);
    assert!(d.copied.get().is_none());
    assert_eq!(d.copied_png.borrow().as_deref(), Some("iVBORw0KGgo="));
    c.b.overlay = Some(Box::new(d.clone()));
    // Brain-supplied `image.png` also succeeds on native ROI inspect `frame_seq` (absent from
    // `c.frames`) and right/bottom edge-clipped crops, while still failing closed on secure fields;
    // local `copy` without `image` returns `stale_target` on evicted `frame_seq`.
    let mut roi_copy = cmd("copy 12 18 40 30");
    roi_copy.seq = None;
    roi_copy.frame_seq = Some(42);
    assert_eq!(c.execute(&roi_copy).error.as_deref(), Some("stale_target"));
    roi_copy.image = Some(CommandImage {
        png: "Uk9J".into(),
        width: Some(40),
        height: Some(30),
    });
    d.secure.set(true);
    assert_eq!(c.execute(&roi_copy).error.as_deref(), Some("secure_input"));
    d.secure.set(false);
    let roi_receipt = c.execute(&roi_copy).observed.unwrap();
    assert_eq!(roi_receipt["copied"], "picture");
    assert_eq!(roi_receipt["highlighted"], false);
    assert_eq!(d.copied_png.borrow().as_deref(), Some("Uk9J"));
    let mut edge_copy = cmd("copy 780 580 50 50");
    edge_copy.image = Some(CommandImage {
        png: "RURHRQ==".into(),
        width: Some(20),
        height: Some(20),
    });
    let edge_receipt = c.execute(&edge_copy).observed.unwrap();
    assert_eq!(edge_receipt["copied"], "picture");
    assert_eq!(edge_receipt["highlighted"], true);
    assert_eq!(d.copied_png.borrow().as_deref(), Some("RURHRQ=="));
    c.on_user_event(UserEvent {
        kind: safety::UserEventKind::KeyDown { escape: true },
        tag: 0,
        t: 1.,
    })
    .unwrap();
    assert_eq!(d.drawn.borrow().last().unwrap(), "clear");
    let Some(Incoming::Text(msg)) = peer.recv(Duration::ZERO).unwrap() else {
        panic!()
    };
    assert!(msg.contains("draw.event") && msg.contains("cleared"));
    c.dismiss_latest().unwrap();
    let Some(Incoming::Text(msg)) = peer.recv(Duration::ZERO).unwrap() else {
        panic!()
    };
    assert!(msg.contains("dismissed") && msg.contains("foo"));
    assert!(h.posted.borrow().is_empty());
}

#[derive(Clone)]
struct InspectCap {
    requests: Rc<RefCell<Vec<Option<u32>>>>,
    display_scale: f64,
}

impl Capture for InspectCap {
    fn displays(&self) -> Vec<DisplayInfo> {
        vec![DisplayInfo {
            id: 1,
            width_pt: 3840.0,
            height_pt: 2160.0,
            scale: self.display_scale,
            origin: [0.0, 0.0],
        }]
    }
    fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
        (display == 1).then_some([0.0, 0.0, 3840.0, 2160.0])
    }
    fn grab(&mut self, _: u32, _: &privacy::CapturePlan) -> Result<Frame, String> {
        self.grab_with_options(
            1,
            &privacy::CapturePlan {
                region: [0.0, 0.0, 3840.0, 2160.0],
            },
            crate::backend::GrabOptions::default(),
        )
        .map(|(f, _)| f)
    }
    fn supports_frame_inspect(&self) -> bool {
        true
    }
    fn grab_with_options(
        &mut self,
        _: u32,
        _: &privacy::CapturePlan,
        opts: crate::backend::GrabOptions,
    ) -> Result<(Frame, crate::backend::FrameCaptureTime), String> {
        self.requests.borrow_mut().push(opts.inspect_max_edge);
        let (width, height) = match opts.inspect_max_edge {
            Some(edge) => (edge, (edge * 9) / 16),
            None => (1920, 1080),
        };
        Ok((
            Frame {
                jpeg: fakes::FIXTURE_JPEG.to_vec(),
                width,
                height,
            },
            crate::backend::FrameCaptureTime::Unsupported,
        ))
    }
}

#[test]
fn frame_inspect_advertises_capability_coalesces_requests_and_keeps_display_scale_constant() {
    let (tx, mut peer) = mem_pair();
    let (mut b, _) = fakes::backends();
    let requests = Rc::new(RefCell::new(Vec::new()));
    b.capture = Box::new(InspectCap {
        requests: Rc::clone(&requests),
        display_scale: 1.0,
    });
    let mut cfg = ClientConfig::new("stardive-windows/0.1");
    cfg.mode = Mode::Drive;
    let mut c = Client::new(cfg, tx, b);

    peer.send_text(
        json!({
            "type": "session.created",
            "id": "b1",
            "session": "s1",
            "ts": 0.1,
            "data": {"session": "s1", "brain": "test", "mode": "drive", "modes": ["drive"]}
        })
        .to_string(),
    )
    .unwrap();
    c.start(Duration::from_secs(1)).unwrap();

    let created = match peer.recv(Duration::ZERO).unwrap().unwrap() {
        Incoming::Text(t) => serde_json::from_str::<Value>(&t).unwrap(),
        _ => panic!("expected session.create"),
    };
    let caps = created["data"]["capabilities"].as_array().unwrap();
    assert!(caps.iter().any(|v| v == "frame.inspect"));

    // Send cruise frame first.
    assert!(c.capture_once().unwrap());
    let mut metas = Vec::new();
    while let Some(inc) = peer.recv(Duration::ZERO).unwrap() {
        if let Incoming::Text(t) = inc {
            let v: Value = serde_json::from_str(&t).unwrap();
            if v["type"] == ev::FRAME_META {
                metas.push(v["data"].clone());
            }
        }
    }
    assert_eq!(metas.len(), 1);
    assert_eq!(metas[0]["width"], 1920);
    assert_eq!(metas[0]["height"], 1080);
    assert_eq!(metas[0]["scale"], 1.0);

    // Out-of-range max_edge is ignored; valid requests coalesce to max().
    for edge in [640u32, 2048, 2560, 8192] {
        peer.send_text(
            json!({
                "type": "frame.request",
                "id": "r",
                "session": "s1",
                "ts": 0.2,
                "data": {"max_edge": edge}
            })
            .to_string(),
        )
        .unwrap();
        let _ = c.pump(Duration::ZERO).unwrap();
    }
    assert_eq!(c.take_pending_inspect(), Some(2560));
    assert_eq!(c.take_pending_inspect(), None);

    // High-res inspect frame keeps DisplayInfo.scale constant (1.0) so brain's
    // `same_surface_geometry` matches cruise <-> inspect seamlessly.
    assert!(c.capture_inspect(2560).unwrap());
    while let Some(inc) = peer.recv(Duration::ZERO).unwrap() {
        if let Incoming::Text(t) = inc {
            let v: Value = serde_json::from_str(&t).unwrap();
            if v["type"] == ev::FRAME_META {
                metas.push(v["data"].clone());
            }
        }
    }
    assert_eq!(metas.len(), 2);
    assert_eq!(metas[1]["width"], 2560);
    assert_eq!(metas[1]["height"], 1440);
    assert_eq!(metas[1]["scale"], 1.0);
    assert_eq!(*requests.borrow(), vec![None, Some(2560)]);

    // Stale `pending_inspect_max_edge` MUST be cleared on interrupt, Paused/Listening,
    // stop_live(false), send_user_stop, and Esc-twice KillAll.
    let queue_inspect = |peer: &mut MemTransport, c: &mut Client<MemTransport>| {
        peer.send_text(
            json!({
                "type": "frame.request",
                "id": "r_clear",
                "session": "s1",
                "ts": 0.3,
                "data": {"max_edge": 2048}
            })
            .to_string(),
        )
        .unwrap();
        let _ = c.pump(Duration::ZERO).unwrap();
        assert!(c.has_pending_inspect());
    };

    queue_inspect(&mut peer, &mut c);
    peer.send_text(
        json!({
            "type": "live.activity",
            "id": "la1",
            "session": "s1",
            "ts": 0.35,
            "data": {"interrupted": true, "cancel_actions": true}
        })
        .to_string(),
    )
    .unwrap();
    let _ = c.pump(Duration::ZERO).unwrap();
    assert!(!c.has_pending_inspect(), "cancel_actions must clear pending inspect");

    for label in ["Paused", "Listening"] {
        queue_inspect(&mut peer, &mut c);
        peer.send_text(
            json!({
                "type": "computer.label.updated",
                "id": "lbl",
                "session": "s1",
                "ts": 0.4,
                "data": {"label": label}
            })
            .to_string(),
        )
        .unwrap();
        let _ = c.pump(Duration::ZERO).unwrap();
        assert!(!c.has_pending_inspect(), "{label} must clear pending inspect");
    }

    queue_inspect(&mut peer, &mut c);
    c.stop_live(false).unwrap();
    assert!(!c.has_pending_inspect(), "stop_live(false) must clear pending inspect");

    queue_inspect(&mut peer, &mut c);
    c.send_user_stop().unwrap();
    assert!(!c.has_pending_inspect(), "send_user_stop must clear pending inspect");

    c.reset_stopped_for_new_run();
    queue_inspect(&mut peer, &mut c);
    c.on_user_event(safety::UserEvent {
        kind: safety::UserEventKind::KeyDown { escape: true },
        tag: 0,
        t: 1.0,
    })
    .unwrap();
    c.on_user_event(safety::UserEvent {
        kind: safety::UserEventKind::KeyDown { escape: true },
        tag: 0,
        t: 1.2,
    })
    .unwrap();
    assert!(c.stopped());
    assert!(!c.has_pending_inspect(), "Esc twice KillAll must clear pending inspect");
}

struct InspectRegionCap {
    regions: Rc<RefCell<Vec<Option<[u32; 4]>>>>,
    last_crop: Option<[f64; 4]>,
}

impl Capture for InspectRegionCap {
    fn displays(&self) -> Vec<DisplayInfo> {
        vec![DisplayInfo {
            id: 1,
            width_pt: 3840.0,
            height_pt: 2160.0,
            scale: 1.0,
            origin: [0.0, 0.0],
        }]
    }
    fn display_bounds(&self, id: u32) -> Option<[f64; 4]> {
        (id == 1).then_some([0.0, 0.0, 3840.0, 2160.0])
    }
    fn grab(&mut self, d: u32, plan: &privacy::CapturePlan) -> Result<Frame, String> {
        self.grab_with_options(d, plan, crate::backend::GrabOptions::default())
            .map(|(f, _)| f)
    }
    fn supports_frame_inspect(&self) -> bool {
        true
    }
    fn supports_frame_inspect_region(&self) -> bool {
        true
    }
    fn take_last_crop_region(&mut self) -> Option<[f64; 4]> {
        self.last_crop.take()
    }
    fn grab_with_options(
        &mut self,
        _: u32,
        _: &privacy::CapturePlan,
        opts: crate::backend::GrabOptions,
    ) -> Result<(Frame, crate::backend::FrameCaptureTime), String> {
        self.regions.borrow_mut().push(opts.inspect_region);
        let (width, height) = if let Some([rx, ry, rw, rh]) = opts.inspect_region {
            self.last_crop = Some([rx as f64, ry as f64, rw as f64, rh as f64]);
            (992, 640)
        } else {
            self.last_crop = None;
            (1920, 1080)
        };
        Ok((
            Frame {
                jpeg: fakes::FIXTURE_JPEG.to_vec(),
                width,
                height,
            },
            crate::backend::FrameCaptureTime::Unsupported,
        ))
    }
}

#[test]
fn frame_inspect_region_advertises_capability_emits_crop_region_and_preserves_full_surface_mappings() {
    let (tx, mut peer) = mem_pair();
    let (mut b, _) = fakes::backends();
    let regions = Rc::new(RefCell::new(Vec::new()));
    b.capture = Box::new(InspectRegionCap {
        regions: Rc::clone(&regions),
        last_crop: None,
    });
    let mut cfg = ClientConfig::new("stardive-windows/0.1");
    cfg.mode = Mode::Drive;
    let mut c = Client::new(cfg, tx, b);

    peer.send_text(
        json!({
            "type": "session.created",
            "id": "b1",
            "session": "s1",
            "ts": 0.1,
            "data": {"session": "s1", "brain": "test", "mode": "drive", "modes": ["drive"]}
        })
        .to_string(),
    )
    .unwrap();
    c.start(Duration::from_secs(1)).unwrap();

    let created = match peer.recv(Duration::ZERO).unwrap().unwrap() {
        Incoming::Text(t) => serde_json::from_str::<Value>(&t).unwrap(),
        _ => panic!("expected session.create"),
    };
    let caps = created["data"]["capabilities"].as_array().unwrap();
    assert!(caps.iter().any(|v| v == "frame.inspect"));
    assert!(caps.iter().any(|v| v == "frame.inspect.region"));
    assert!(caps.iter().any(|v| v == "frame.inspect.id"));

    // Baseline full-surface frame (seq 1).
    assert!(c.capture_once().unwrap());
    let mut metas = Vec::new();
    while let Some(inc) = peer.recv(Duration::ZERO).unwrap() {
        if let Incoming::Text(t) = inc {
            let v: Value = serde_json::from_str(&t).unwrap();
            if v["type"] == ev::FRAME_META {
                metas.push(v["data"].clone());
            }
        }
    }
    assert_eq!(metas.len(), 1);
    assert!(metas[0].get("crop_region").is_none());
    assert!(metas[0].get("inspect_id").is_none());

    // Invalid region is ignored cleanly.
    peer.send_text(
        json!({
            "type": "frame.request",
            "id": "r_bad",
            "session": "s1",
            "ts": 0.2,
            "data": {"max_edge": 1280, "region": [100, 100, 0, 100]}
        })
        .to_string(),
    )
    .unwrap();
    let _ = c.pump(Duration::ZERO).unwrap();
    assert!(!c.has_pending_inspect());

    // Superseding a queued crop must replace its ID too, even for the same region.
    c.handle(&BrainEvent::FrameRequest(FrameRequest {
        max_edge: 1280,
        region: Some([120, 380, 330, 326]),
        inspect_id: std::num::NonZeroU32::new(20),
    }))
    .unwrap();
    // Valid region request flows through take_pending_inspect -> capture_inspect and emits crop_region.
    peer.send_text(
        json!({
            "type": "frame.request",
            "id": "r_roi",
            "session": "s1",
            "ts": 0.3,
            "data": {"max_edge": 1280, "region": [120, 380, 330, 326], "inspect_id": 21}
        })
        .to_string(),
    )
    .unwrap();
    let _ = c.pump(Duration::ZERO).unwrap();
    let edge = c.take_pending_inspect().unwrap();
    assert_eq!(edge, 1280);
    assert!(c.capture_inspect(edge).unwrap());
    assert!(c.last_inspect_was_roi());

    while let Some(inc) = peer.recv(Duration::ZERO).unwrap() {
        if let Incoming::Text(t) = inc {
            let v: Value = serde_json::from_str(&t).unwrap();
            if v["type"] == ev::FRAME_META {
                metas.push(v["data"].clone());
            }
        }
    }
    assert_eq!(metas.len(), 2);
    assert_eq!(metas[1]["inspect_id"], 21);
    assert_eq!(metas[1]["width"], 992);
    assert_eq!(metas[1]["height"], 640);
    assert_eq!(metas[1]["crop_region"], json!([120.0, 380.0, 330.0, 326.0]));
    assert!(metas[1].get("tile_grid").is_none());
    assert!(metas[1].get("diff_tiles").is_none());
    assert_eq!(*regions.borrow(), vec![None, Some([120, 380, 330, 326])]);

    // A newer full-surface frame.request (region: None) supersedes a queued ROI request instead of
    // keeping the stale ROI region.
    peer.send_text(
        json!({
            "type": "frame.request",
            "id": "r_roi2",
            "session": "s1",
            "ts": 0.4,
            "data": {"max_edge": 1280, "region": [200, 200, 400, 400], "inspect_id": 22}
        })
        .to_string(),
    )
    .unwrap();
    peer.send_text(
        json!({
            "type": "frame.request",
            "id": "r_full",
            "session": "s1",
            "ts": 0.5,
            "data": {"max_edge": 2048}
        })
        .to_string(),
    )
    .unwrap();
    let _ = c.pump(Duration::ZERO).unwrap();
    let _ = c.pump(Duration::ZERO).unwrap();
    let full_edge = c.take_pending_inspect().unwrap();
    assert_eq!(full_edge, 2048);
    assert!(c.capture_inspect(full_edge).unwrap());
    assert!(!c.last_inspect_was_roi());
    assert_eq!(*regions.borrow(), vec![None, Some([120, 380, 330, 326]), None]);
    while let Some(inc) = peer.recv(Duration::ZERO).unwrap() {
        if let Incoming::Text(t) = inc {
            let v: Value = serde_json::from_str(&t).unwrap();
            if v["type"] == ev::FRAME_META {
                metas.push(v["data"].clone());
            }
        }
    }
    assert_eq!(metas.len(), 3);
    assert!(metas[2].get("inspect_id").is_none());
}

#[test]
fn ending_a_live_turn_clears_queued_and_taken_inspect_regions() {
    let roi = [120, 380, 330, 326];
    let cancel = BrainEvent::parse(r#"{"type":"live.activity","data":{"cancel_actions":true}}"#).unwrap();
    for (via_stop, id) in [(false, None), (true, None), (false, Some(21)), (true, Some(22))] {
        let mut data = json!({"max_edge":2048, "region":roi});
        if let Some(id) = id {
            data["inspect_id"] = json!(id);
        }
        let request = BrainEvent::parse(&json!({"type":"frame.request", "data":data}).to_string()).unwrap();
        let BrainEvent::FrameRequest(expected) = &request else {
            panic!("expected a region request");
        };
        assert_eq!(expected.region, Some(roi));
        assert_eq!(expected.inspect_id.map(|tag| tag.get()), id);
        let (mut c, _peer, _, _) = fixture();
        c.b.capture = Box::new(InspectRegionCap {
            regions: Default::default(),
            last_crop: None,
        });
        c.start_live(Some("raixis-realtime:qwen3.8-omni-flash-realtime"), false)
            .unwrap();
        c.handle(&request).unwrap();
        c.stop_live(true).unwrap();
        assert_eq!(c.pending_inspect.as_ref(), Some(expected));
        assert_eq!(c.take_pending_inspect(), Some(2048));
        assert_eq!(c.active_inspect.as_ref(), Some(expected));
        c.handle(&request).unwrap();
        assert_eq!(c.pending_inspect.as_ref(), Some(expected));

        if via_stop {
            c.stop_live(false).unwrap();
        } else {
            c.handle(&cancel).unwrap();
        }
        assert!(!c.has_pending_inspect());
        assert!(c.pending_inspect.is_none());
        assert!(c.active_inspect.is_none());
    }
}

#[test]
fn gate1_epoch_floor_advances_only_when_live_or_epoch_observed_and_nack_sent() {
    let (tx, _peer) = mem_pair();
    let (b, h) = fakes::backends();
    let mut cfg = ClientConfig::new("stardive-windows/0.1");
    cfg.platform = Some("windows".into());
    cfg.mode = Mode::Drive;
    let mut c = Client::new(cfg, tx, b);

    // 1. User stop before any live/qwen run or observed epoch must NOT bump
    // min_accepted_epoch from 0 to 1, so the subsequent first text task (epoch=0) succeeds.
    c.send_user_stop().unwrap();
    assert!(c.final_gate().last_interrupt_ts() > 0.0);
    assert_eq!(c.final_gate().min_accepted_epoch(), 0);

    // Start fresh run, capture a post-stop frame, and submit a hosted Qwen text task.
    c.reset_stopped_for_new_run();
    assert!(c.capture_once().unwrap());
    c.send_text_with_live_provider("sum column L", Some("raixis-realtime:qwen3.8-omni-flash-realtime"))
        .unwrap();
    let fresh_ts = c.final_gate().last_interrupt_ts() + 1.0;
    let mut cmd = serde_json::from_value::<crate::protocol::WireCommand>(json!({
        "cmd_id": "t1",
        "line": "click 10 20",
        "mode": "drive",
        "seq": 1,
        "frame_seq": 1,
        "frame_ts": fresh_ts,
        "epoch": 0
    }))
    .unwrap();
    let ok_res = c.execute(&cmd);
    assert!(ok_res.ok, "first epoch=0 command must succeed: {ok_res:?}");
    assert_eq!(c.final_gate().min_accepted_epoch(), 0);
    assert!(c.final_gate().has_observed_epoch());
    let posted_after_t1 = h.posted.borrow().len();
    assert!(posted_after_t1 > 0);

    // 2. Now that hosted_qwen_text is active and epoch=0 was observed, a user stop
    // emits `input.nack` AND advances `min_accepted_epoch` to 1, vetoing stale epoch=0
    // commands while accepting epoch=1 commands on a fresh frame.
    c.send_user_stop().unwrap();
    assert_eq!(c.final_gate().min_accepted_epoch(), 1);
    c.reset_stopped_for_new_run();
    assert!(c.capture_once().unwrap());
    let post_stop_ts = c.final_gate().last_interrupt_ts() + 1.0;
    cmd.cmd_id = "t2_stale".into();
    cmd.seq = Some(2);
    cmd.frame_seq = Some(2);
    cmd.frame_ts = Some(post_stop_ts);
    cmd.epoch = Some(0);
    let stale_res = c.execute(&cmd);
    assert!(!stale_res.ok);
    assert_eq!(stale_res.error.as_deref(), Some("stale_context"));
    assert_eq!(
        stale_res
            .observed
            .as_ref()
            .and_then(|v| v.get("posted"))
            .and_then(|v| v.as_str()),
        Some("0")
    );
    assert_eq!(h.posted.borrow().len(), posted_after_t1);

    cmd.cmd_id = "t3_ok".into();
    cmd.epoch = Some(1);
    let next_res = c.execute(&cmd);
    assert!(next_res.ok, "epoch=1 command after stop must succeed: {next_res:?}");
    assert!(h.posted.borrow().len() > posted_after_t1);
}

#[test]
fn send_text_live_provider_followed_immediately_by_user_stop_does_not_poison_epoch_zero() {
    let (tx, _peer) = mem_pair();
    let (b, h) = fakes::backends();
    let mut cfg = ClientConfig::new("stardive-windows/0.1");
    cfg.platform = Some("windows".into());
    cfg.mode = Mode::Drive;
    let mut c = Client::new(cfg, tx, b);

    // Client sends hosted Qwen text request and user hits Stop BEFORE server creates
    // `_qwen_text_agent` or sends any epoch-bearing command.
    c.send_text_with_live_provider("open calc", Some("raixis-realtime:qwen3.8-omni-flash-realtime"))
        .unwrap();
    c.send_user_stop().unwrap();
    assert_eq!(
        c.final_gate().min_accepted_epoch(),
        0,
        "stopping before any epoch was observed must not raise min_accepted_epoch above 0"
    );

    // Next text task on the same persistent session starts at epoch=0 on a fresh frame.
    c.reset_stopped_for_new_run();
    assert!(c.capture_once().unwrap());
    c.send_text_with_live_provider("open notepad", Some("raixis-realtime:qwen3.8-omni-flash-realtime"))
        .unwrap();
    let fresh_ts = c.final_gate().last_interrupt_ts() + 1.0;
    let cmd = serde_json::from_value::<crate::protocol::WireCommand>(json!({
        "cmd_id": "after_early_stop",
        "line": "click 10 20",
        "mode": "drive",
        "seq": 1,
        "frame_seq": 1,
        "frame_ts": fresh_ts,
        "epoch": 0
    }))
    .unwrap();
    let res = c.execute(&cmd);
    assert!(res.ok, "subsequent epoch=0 command must not be poisoned: {res:?}");
    assert!(!h.posted.borrow().is_empty());
}

struct RecordingRoiCap {
    checked: Rc<RefCell<Vec<(u32, i32, i32)>>>,
    mutate_point: Rc<RefCell<Option<(i32, i32)>>>,
}

impl crate::backend::Capture for RecordingRoiCap {
    fn displays(&self) -> Vec<DisplayInfo> {
        vec![DisplayInfo {
            id: 1,
            width_pt: 1280.0,
            height_pt: 720.0,
            scale: 1.0,
            origin: [0.0, 0.0],
        }]
    }
    fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
        (display == 1).then_some([0.0, 0.0, 1280.0, 720.0])
    }
    fn grab(&mut self, _: u32, _: &crate::privacy::CapturePlan) -> Result<crate::backend::Frame, String> {
        Ok(crate::backend::Frame {
            jpeg: vec![0xFF, 0xD8, 0xFF, 0xD9],
            width: 1280,
            height: 720,
        })
    }
    fn check_roi_mutated(&mut self, source_seq: u32, x: i32, y: i32, _radius: u32) -> bool {
        self.checked.borrow_mut().push((source_seq, x, y));
        *self.mutate_point.borrow() == Some((x, y))
    }
}

#[test]
fn gate3_covers_all_pointer_verbs_and_drag_drop_target_with_zero_delivery_receipt() {
    let checked = Rc::new(RefCell::new(Vec::new()));
    let mutate_point = Rc::new(RefCell::new(None));
    let (tx, _peer) = mem_pair();
    let (mut b, h) = fakes::backends();
    b.capture = Box::new(RecordingRoiCap {
        checked: Rc::clone(&checked),
        mutate_point: Rc::clone(&mutate_point),
    });
    let mut cfg = ClientConfig::new("stardive-windows/0.1");
    cfg.platform = Some("windows".into());
    cfg.mode = Mode::Drive;
    let mut c = Client::new(cfg, tx, b);
    assert!(c.capture_once().unwrap());

    // Every pointer verb delegated to Windows Gate 3 (click, double, scroll, move,
    // and drag start + drop target) must invoke check_roi_mutated and emit a
    // zero-delivery receipt `{"via":"none","posted":"0"}` when vetoed.
    let cases = [
        ("c1", "click 100 200", (100, 200), vec![(1, 100, 200)]),
        ("c2", "double 150 250", (150, 250), vec![(1, 150, 250)]),
        ("c3", "scroll 300 400 0 -120", (300, 400), vec![(1, 300, 400)]),
        ("c4", "move 350 450", (350, 450), vec![(1, 350, 450)]),
        // Drag start (50, 60) is unchanged, drop target (500, 600) mutated -> must veto!
        ("c5", "drag 50 60 500 600", (500, 600), vec![(1, 50, 60), (1, 500, 600)]),
    ];

    for (id, line, bad_pt, expected_checks) in cases {
        checked.borrow_mut().clear();
        *mutate_point.borrow_mut() = Some(bad_pt);
        let cmd = serde_json::from_value::<crate::protocol::WireCommand>(json!({
            "cmd_id": id,
            "line": line,
            "mode": "drive",
            "seq": 1,
            "frame_seq": 1,
            "epoch": 0
        }))
        .unwrap();
        let res = c.execute(&cmd);
        assert!(!res.ok, "{line} should be vetoed by Gate 3");
        assert_eq!(res.error.as_deref(), Some("stale_target"), "{line}");
        assert_eq!(
            res.observed,
            Some(json!({"via": "none", "posted": "0"})),
            "{line} must include zero-delivery proof so fastbrain can replan"
        );
        assert_eq!(*checked.borrow(), expected_checks, "{line} ROI check points");
    }
    assert!(
        h.posted.borrow().is_empty(),
        "zero OS events must be posted on Gate 3 veto"
    );
}

#[test]
fn drive_mode_tracks_agent_busy_only_while_queued_or_holding_input() {
    let (tx, mut peer) = mem_pair();
    let (b, _) = fakes::backends();
    let mut cfg = ClientConfig::new("stardive-windows/0.1");
    cfg.platform = Some("windows".into());
    cfg.mode = Mode::Drive;
    let mut c = Client::new(cfg, tx, b);
    assert!(c.capture_once().unwrap());
    assert!(
        !c.final_gate().is_agent_busy(),
        "idle Drive session must not mark agent_busy"
    );

    // Queue a long wait so the session stays busy while queued.
    peer.send_text(
        json!({
            "type": "computer.commands",
            "id": "b1",
            "session": "s1",
            "ts": 0.1,
            "data": {"cmds": [{"cmd_id": "w1", "line": "wait 5000", "mode": "drive", "seq": 1, "frame_seq": 1}]}
        })
        .to_string(),
    )
    .unwrap();
    let _ = c.pump(Duration::ZERO).unwrap();
    assert!(
        c.final_gate().is_agent_busy(),
        "queued Drive command must mark agent_busy"
    );

    // Cancelling via Paused clears queue and drops agent_busy back to false.
    peer.send_text(
        json!({
            "type": "computer.label.updated",
            "id": "b2",
            "session": "s1",
            "ts": 0.2,
            "data": {"label": "Paused"}
        })
        .to_string(),
    )
    .unwrap();
    let _ = c.pump(Duration::ZERO).unwrap();
    assert!(
        !c.final_gate().is_agent_busy(),
        "clearing queue must reset agent_busy to false"
    );
}

#[test]
fn capture_once_preserves_stale_and_unavailable_timestamps_while_idle_confirm_advances() {
    struct TimedMonitorCap {
        reported: Rc<RefCell<crate::backend::FrameCaptureTime>>,
        idle_flags: Rc<RefCell<Vec<bool>>>,
    }
    impl crate::backend::Capture for TimedMonitorCap {
        fn displays(&self) -> Vec<DisplayInfo> {
            vec![DisplayInfo {
                id: 1,
                width_pt: 1920.0,
                height_pt: 1080.0,
                scale: 1.0,
                origin: [0.0, 0.0],
            }]
        }
        fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
            (display == 1).then_some([0.0, 0.0, 1920.0, 1080.0])
        }
        fn grab(&mut self, _: u32, _: &privacy::CapturePlan) -> Result<Frame, String> {
            Ok(Frame {
                jpeg: fakes::FIXTURE_JPEG.to_vec(),
                width: 1920,
                height: 1080,
            })
        }
        fn grab_with_options(
            &mut self,
            _: u32,
            _: &privacy::CapturePlan,
            opts: crate::backend::GrabOptions,
        ) -> Result<(Frame, crate::backend::FrameCaptureTime), String> {
            self.idle_flags.borrow_mut().push(opts.idle_confirm);
            let time = if opts.idle_confirm {
                crate::backend::FrameCaptureTime::Unsupported
            } else {
                *self.reported.borrow()
            };
            Ok((
                Frame {
                    jpeg: fakes::FIXTURE_JPEG.to_vec(),
                    width: 1920,
                    height: 1080,
                },
                time,
            ))
        }
    }

    fn drain_last_meta(peer: &mut crate::transport::MemTransport) -> Value {
        let mut last = None;
        while let Some(inc) = peer.recv(Duration::ZERO).unwrap() {
            if let Incoming::Text(t) = inc {
                let v: Value = serde_json::from_str(&t).unwrap();
                if v["type"] == ev::FRAME_META {
                    last = Some(v["data"].clone());
                }
            }
        }
        last.expect("expected frame.meta")
    }

    let (tx, mut peer) = mem_pair();
    let (mut b, _) = fakes::backends();
    let started = Instant::now() - Duration::from_secs(2);
    let stale = started + Duration::from_millis(250);
    let reported = Rc::new(RefCell::new(crate::backend::FrameCaptureTime::Known(stale)));
    let idle_flags = Rc::new(RefCell::new(Vec::new()));
    b.capture = Box::new(TimedMonitorCap {
        reported: Rc::clone(&reported),
        idle_flags: Rc::clone(&idle_flags),
    });
    let mut cfg = ClientConfig::new("stardive-windows/0.1");
    cfg.mode = Mode::Drive;
    let mut c = Client::new(cfg, tx, b);
    c.started = started;

    // 1) Normal capture returns stale WGC timestamp without forging grab_started.
    assert!(c.capture_once().unwrap());
    assert_eq!(c.last_frame_captured_at(), Some(stale));
    assert!((drain_last_meta(&mut peer)["captured"].as_f64().unwrap() - 0.25).abs() < 1e-6);

    // 2) Unavailable timestamp produces meta.captured == 0.0 and last_frame_captured_at() == None.
    *reported.borrow_mut() = crate::backend::FrameCaptureTime::Unavailable;
    assert!(c.capture_once().unwrap());
    assert_eq!(c.last_frame_captured_at(), None);
    assert_eq!(drain_last_meta(&mut peer)["captured"].as_f64().unwrap(), 0.0);

    // 3) Explicit idle confirmation advances to grab_started (> stale).
    assert!(c.capture_idle_confirm().unwrap());
    assert!(c.last_frame_captured_at().is_some_and(|at| at > stale));
    assert!(drain_last_meta(&mut peer)["captured"].as_f64().unwrap() >= 1.9);
    assert_eq!(*idle_flags.borrow(), vec![false, false, true]);
}

#[derive(Clone)]
struct DialogueProbe {
    front: Rc<Cell<Option<TargetBinding>>>,
    at_point: Rc<Cell<Option<TargetBinding>>>,
}

impl Default for DialogueProbe {
    fn default() -> Self {
        let binding = Some(TargetBinding {
            pid: 4242,
            start_time: 100,
        });
        Self {
            front: Rc::new(Cell::new(binding)),
            at_point: Rc::new(Cell::new(binding)),
        }
    }
}

impl privacy::ProcessProbe for DialogueProbe {
    fn start_time(&self, pid: u32) -> Option<u64> {
        self.front
            .get()
            .filter(|b| b.pid == pid)
            .or_else(|| self.at_point.get().filter(|b| b.pid == pid))
            .map(|b| b.start_time)
    }

    fn frontmost(&self) -> Option<Option<TargetBinding>> {
        Some(self.front.get())
    }

    fn process_at(&self, _x: i32, _y: i32) -> Option<Option<TargetBinding>> {
        Some(self.at_point.get())
    }
}

#[derive(Clone)]
struct NoStampDesktop {
    snap: Rc<RefCell<AxReadOutcome>>,
}

impl Capture for NoStampDesktop {
    fn displays(&self) -> Vec<DisplayInfo> {
        vec![]
    }
    fn display_bounds(&self, _: u32) -> Option<[f64; 4]> {
        Some([0., 0., 1920., 1080.])
    }
    fn grab(&mut self, _: u32, _: &privacy::CapturePlan) -> Result<Frame, String> {
        unreachable!()
    }
    // Intentionally returns None (just like Windows UWP/WinUI3/Electron where GetGUIThreadInfo fails).
    fn review_stamp(&mut self, _: u32, _: Option<(i32, i32)>) -> Option<Vec<u8>> {
        None
    }
}

impl Accessibility for NoStampDesktop {
    fn tree(&mut self, _: TargetBinding, _: [f64; 4], _: [u32; 2]) -> Result<Vec<privacy::AxNode>, String> {
        unreachable!()
    }
    fn act(&mut self, _: TargetBinding, _: &AxElement, _: &AxAction) -> Result<&'static str, String> {
        unreachable!()
    }
    fn review_point(&mut self, _: f64, _: f64, _: Option<TargetBinding>) -> AxReadOutcome {
        self.snap.borrow().clone()
    }
    fn review_focused(&mut self, _: Option<TargetBinding>) -> AxReadOutcome {
        self.snap.borrow().clone()
    }
}

fn dialogue_fixture(initial_ax: AxReadOutcome) -> (Client<MemTransport>, NoStampDesktop, DialogueProbe, FakeHandles) {
    let (tx, _rx) = mem_pair();
    let (mut b, h) = fakes::backends();
    let d = NoStampDesktop {
        snap: Rc::new(RefCell::new(initial_ax)),
    };
    let probe = DialogueProbe::default();
    b.capture = Box::new(d.clone());
    b.ax = Box::new(d.clone());
    b.probe = Box::new(probe.clone());
    let mut cfg = ClientConfig::new("windows");
    cfg.platform = Some("windows".into());
    cfg.owner_token = Some("owner".into());
    cfg.confirm = ConfirmPolicy::Defer;
    let mut c = Client::new(cfg, tx, b);
    c.session = Some("dialogue".into());
    c.seed_live = true;
    c.frames.push_back((
        1,
        Mapping {
            frame: [1000, 1000],
            region: [0., 0., 1920., 1080.],
        },
    ));
    c.frames.push_back((
        2,
        Mapping {
            frame: [2000, 2000],
            region: [0., 0., 1920., 1080.],
        },
    ));
    c.seq = 2;
    (c, d, probe, h)
}

#[test]
fn dialogue_consent_handoff_survives_missing_review_stamp_new_cmd_id_epoch_and_scaled_frame() {
    let (mut c, _d, _probe, h) = dialogue_fixture(AxReadOutcome::Resolved(AxTargetSnapshot {
        role: "Button".into(),
        title: "删除".into(),
        ..Default::default()
    }));

    // 1. Initial live attempt with confirm_handoff=true, epoch=1 on cruise frame 1.
    // Even though review_stamp() returns None (WinUI3/Electron/UWP), Dialogue Consent issues cfm_ token.
    let mut first = cmd("click 500 500");
    first.cmd_id = "cmd-ask-1".into();
    first.seq = Some(1);
    first.frame_seq = Some(1);
    first.epoch = Some(1);
    first.confirm_handoff = Some(true);
    first.sensitive_intent = Some(true);

    let refusal = c.execute(&first);
    assert!(!refusal.ok);
    assert_eq!(refusal.error.as_deref(), Some("local_ax_guard_confirm"));
    let obs = refusal.observed.expect("confirm handoff receipt");
    assert_eq!(obs["via"], "none");
    assert_eq!(obs["posted"], "0");
    let token = obs["confirm_token"].as_str().expect("confirm_token");
    assert!(token.starts_with("cfm_"), "expected cfm_ token, got {token}");
    assert!(h.posted.borrow().is_empty());

    // 2. Polling user (80ms heartbeat while waiting for user to speak "授权") must NOT clear pending consent.
    c.poll_user().unwrap();

    // 3. Playback-only LiveActivity (interrupted=true, cancel_actions=false) must NOT invalidate consent.
    c.handle(&BrainEvent::LiveActivity(crate::protocol::LiveActivity {
        who: Some("agent".into()),
        active: Some(false),
        interrupted: Some(true),
        cancel_actions: Some(false),
        manual_input: None,
        epoch: Some(2),
    }))
    .unwrap();

    // 4. Retry from qwen_direct.py after user says "授权":
    //    - NEW cmd_id ("cmd-retry-2")
    //    - NEW epoch (2 > 1)
    //    - NEW scaled frame_seq (2, 2000x2000 -> same global desktop point 960, 540!)
    //    - NO confirm.reply was sent
    //    - confirm_token = token, confirm_handoff = None
    let mut retry = cmd("click 1000 1000");
    retry.cmd_id = "cmd-retry-2".into();
    retry.seq = Some(2);
    retry.frame_seq = Some(2);
    retry.epoch = Some(2);
    retry.confirm_token = Some(token.to_string());
    retry.confirm_handoff = None;
    retry.sensitive_intent = Some(true);

    let ok = c.execute(&retry);
    assert!(ok.ok, "approved retry should execute cleanly: {ok:?}");
    assert!(!h.posted.borrow().is_empty());

    // 5. Single-use token: replaying the exact same token must fail closed.
    let replay = c.execute(&retry);
    assert!(!replay.ok);
    assert_eq!(replay.error.as_deref(), Some("stale_target"));
}

#[test]
fn dialogue_consent_sensitive_delete_key_prompts_then_executes_with_token() {
    let (mut c, _d, _probe, h) = dialogue_fixture(AxReadOutcome::Resolved(AxTargetSnapshot {
        role: "Document".into(),
        title: "文本编辑器".into(),
        ..Default::default()
    }));

    // Non-sensitive backspace (e.g. typo fix) executes immediately without nagging.
    let mut typo = cmd("press backspace");
    typo.cmd_id = "typo-1".into();
    typo.epoch = Some(1);
    typo.confirm_handoff = Some(true);
    typo.sensitive_intent = Some(false);
    assert!(c.execute(&typo).ok);
    let posted_after_typo = h.posted.borrow().len();
    assert!(posted_after_typo > 0);

    // Sensitive backspace ("把文档里这句话删掉") triggers Dialogue Consent handoff.
    let mut del = cmd("press backspace");
    del.cmd_id = "del-1".into();
    del.epoch = Some(2);
    del.confirm_handoff = Some(true);
    del.sensitive_intent = Some(true);
    let ask = c.execute(&del);
    assert!(!ask.ok);
    assert_eq!(ask.error.as_deref(), Some("local_ax_guard_confirm"));
    let obs = ask.observed.expect("confirm handoff receipt");
    let token = obs["confirm_token"].as_str().unwrap().to_string();
    let summary = obs["confirm_summary"].as_str().unwrap();
    assert!(summary.contains("删除"), "summary should mention deletion: {summary}");
    assert_eq!(h.posted.borrow().len(), posted_after_typo);

    // Retry after spoken "授权" with new cmd_id and epoch=3 executes cleanly.
    let mut retry = cmd("press backspace");
    retry.cmd_id = "del-2".into();
    retry.epoch = Some(3);
    retry.confirm_token = Some(token);
    retry.confirm_handoff = None;
    retry.sensitive_intent = Some(true);
    let res = c.execute(&retry);
    assert!(res.ok, "approved sensitive delete should execute: {res:?}");
    assert!(h.posted.borrow().len() > posted_after_typo);
}

#[test]
fn dialogue_consent_rejects_process_switch_ax_mutation_takeover_and_wrong_token() {
    for case in [
        "wrong_token",
        "process_switched",
        "ax_morphed",
        "unseen_high_risk_after_timeout",
        "physical_takeover",
        "coord_shifted",
        "readonly_mode",
    ] {
        let initial_ax = if case == "unseen_high_risk_after_timeout" {
            AxReadOutcome::TimedOut
        } else {
            AxReadOutcome::Resolved(AxTargetSnapshot {
                role: "Button".into(),
                title: "删除".into(),
                ..Default::default()
            })
        };
        let (mut c, d, probe, h) = dialogue_fixture(initial_ax);
        let mut first = cmd("click 500 500");
        first.cmd_id = "c-ask".into();
        first.epoch = Some(1);
        first.confirm_handoff = Some(true);
        first.sensitive_intent = Some(true);
        let ask = c.execute(&first);
        assert_eq!(ask.error.as_deref(), Some("local_ax_guard_confirm"), "{case}");
        let token = ask.observed.unwrap()["confirm_token"].as_str().unwrap().to_string();

        let mut retry = cmd("click 500 500");
        retry.cmd_id = "c-retry".into();
        retry.epoch = Some(2);
        retry.confirm_token = Some(token);
        retry.confirm_handoff = None;
        retry.sensitive_intent = Some(true);

        match case {
            "wrong_token" => retry.confirm_token = Some("cfm_wrong".into()),
            "process_switched" => probe.at_point.set(Some(TargetBinding {
                pid: 9999,
                start_time: 200,
            })),
            "ax_morphed" => {
                *d.snap.borrow_mut() = AxReadOutcome::Resolved(AxTargetSnapshot {
                    role: "Button".into(),
                    title: "立即支付".into(),
                    ..Default::default()
                });
            }
            "unseen_high_risk_after_timeout" => {
                *d.snap.borrow_mut() = AxReadOutcome::Resolved(AxTargetSnapshot {
                    role: "Button".into(),
                    title: "永久删除".into(),
                    ..Default::default()
                });
            }
            "physical_takeover" => {
                c.final_gate.record_interrupt_with_takeover(5.0, false, true);
            }
            "coord_shifted" => retry.line = "click 550 550".into(),
            "readonly_mode" => retry.readonly_mode = Some(true),
            _ => unreachable!(),
        }

        let res = c.execute(&retry);
        assert!(!res.ok, "{case} must fail closed: {res:?}");
        assert!(h.posted.borrow().is_empty(), "{case} must never post input");
    }
}

#[test]
fn dialogue_consent_uses_extended_uia_budget_and_emits_zero_pii_diagnostics() {
    #[derive(Clone)]
    struct BudgetDesktop {
        snap: Rc<RefCell<AxReadOutcome>>,
        last_budget_ms: Rc<Cell<u64>>,
        roi_mutated: Rc<Cell<bool>>,
    }

    impl Capture for BudgetDesktop {
        fn displays(&self) -> Vec<DisplayInfo> {
            vec![]
        }
        fn display_bounds(&self, _: u32) -> Option<[f64; 4]> {
            Some([0., 0., 1920., 1080.])
        }
        fn grab(&mut self, _: u32, _: &privacy::CapturePlan) -> Result<Frame, String> {
            unreachable!()
        }
        fn check_roi_mutated(&mut self, _: u32, _: i32, _: i32, _: u32) -> bool {
            self.roi_mutated.get()
        }
    }

    impl Accessibility for BudgetDesktop {
        fn tree(&mut self, _: TargetBinding, _: [f64; 4], _: [u32; 2]) -> Result<Vec<privacy::AxNode>, String> {
            unreachable!()
        }
        fn act(&mut self, _: TargetBinding, _: &AxElement, _: &AxAction) -> Result<&'static str, String> {
            unreachable!()
        }
        fn review_point_with_budget(
            &mut self,
            _: f64,
            _: f64,
            _: Option<TargetBinding>,
            budget_ms: u64,
        ) -> AxReadOutcome {
            self.last_budget_ms.set(budget_ms);
            if budget_ms < ax_guard::APPROVED_QUERY_BUDGET_MS {
                return AxReadOutcome::TimedOut;
            }
            self.snap.borrow().clone()
        }
    }

    let (tx, _rx) = mem_pair();
    let (mut b, _h) = fakes::backends();
    let d = BudgetDesktop {
        snap: Rc::new(RefCell::new(AxReadOutcome::Resolved(AxTargetSnapshot {
            role: "Document".into(),
            ..Default::default()
        }))),
        last_budget_ms: Rc::new(Cell::new(0)),
        roi_mutated: Rc::new(Cell::new(false)),
    };
    let probe = DialogueProbe::default();
    b.capture = Box::new(d.clone());
    b.ax = Box::new(d.clone());
    b.probe = Box::new(probe);
    let mut cfg = ClientConfig::new("windows");
    cfg.platform = Some("windows".into());
    cfg.owner_token = Some("owner".into());
    cfg.confirm = ConfirmPolicy::Defer;
    let mut c = Client::new(cfg, tx, b);
    c.session = Some("diag".into());
    c.seed_live = true;
    c.frames.push_back((
        1,
        Mapping {
            frame: [1000, 1000],
            region: [0., 0., 1920., 1080.],
        },
    ));
    c.seq = 1;

    // 1. Ordinary non-sensitive click keeps crisp 50 ms budget.
    let mut normal = cmd("click 500 500");
    normal.epoch = Some(1);
    normal.sensitive_intent = Some(false);
    assert!(c.execute(&normal).ok);
    assert_eq!(d.last_budget_ms.get(), ax_guard::QUERY_BUDGET_MS);

    // 2. Sensitive click uses extended 200 ms budget and emits dialogue_confirm_issued.
    let mut ask = cmd("click 500 500");
    ask.cmd_id = "ask-1".into();
    ask.epoch = Some(2);
    ask.confirm_handoff = Some(true);
    ask.sensitive_intent = Some(true);
    let ask_res = c.execute(&ask);
    assert_eq!(ask_res.error.as_deref(), Some("local_ax_guard_confirm"));
    assert_eq!(d.last_budget_ms.get(), ax_guard::APPROVED_QUERY_BUDGET_MS);
    let token = ask_res.observed.unwrap()["confirm_token"].as_str().unwrap().to_string();
    let diag1 = c.drain_dialogue_diagnostics();
    assert_eq!(diag1, vec![("dialogue_confirm_issued", Some("click"), Some(11))]);

    // 3. Approved retry also uses extended 200 ms budget (avoiding 50 ms timeout cliff) and succeeds.
    d.last_budget_ms.set(0);
    let mut retry = cmd("click 500 500");
    retry.cmd_id = "retry-1".into();
    retry.epoch = Some(3);
    retry.confirm_token = Some(token);
    retry.sensitive_intent = Some(true);
    assert!(c.execute(&retry).ok);
    assert_eq!(d.last_budget_ms.get(), ax_guard::APPROVED_QUERY_BUDGET_MS);
    assert_eq!(
        c.drain_dialogue_diagnostics(),
        vec![("dialogue_retry_ok", Some("click"), None)]
    );

    // 4. Gate 3 ROI mutation during approved retry emits exact "gate3_roi" reject reason.
    ask.cmd_id = "ask-2".into();
    ask.epoch = Some(4);
    let ask_res2 = c.execute(&ask);
    let token2 = ask_res2.observed.unwrap()["confirm_token"]
        .as_str()
        .unwrap()
        .to_string();
    let _ = c.drain_dialogue_diagnostics();
    d.roi_mutated.set(true);
    retry.cmd_id = "retry-2".into();
    retry.epoch = Some(5);
    retry.confirm_token = Some(token2);
    assert_eq!(c.execute(&retry).error.as_deref(), Some("stale_target"));
    assert_eq!(
        c.drain_dialogue_diagnostics(),
        vec![("dialogue_retry_reject", Some("gate3_roi"), None)]
    );
}

#[test]
fn dialogue_consent_survives_listening_label_and_clears_on_paused_or_confirm_request() {
    let issue_token = |c: &mut Client<MemTransport>, id: &str, epoch: u64| -> String {
        let mut ask = cmd("click 500 500");
        ask.cmd_id = id.into();
        ask.seq = Some(1);
        ask.frame_seq = Some(1);
        ask.epoch = Some(epoch);
        ask.confirm_handoff = Some(true);
        ask.sensitive_intent = Some(true);
        let res = c.execute(&ask);
        assert_eq!(res.error.as_deref(), Some("local_ax_guard_confirm"));
        let _ = c.drain_dialogue_diagnostics();
        res.observed.unwrap()["confirm_token"].as_str().unwrap().to_string()
    };

    // 1. Live turn returns to "Listening" while waiting for user's spoken "确认",
    //    then transitions back to "Working" when user confirms: dialogue_confirm MUST survive!
    let (mut c, _d, _probe, h) = dialogue_fixture(AxReadOutcome::Resolved(AxTargetSnapshot {
        role: "Button".into(),
        title: "删除".into(),
        ..Default::default()
    }));
    let token = issue_token(&mut c, "ask-listen", 1);
    c.handle(&BrainEvent::Label(LabelUpdated {
        label: "Listening".into(),
        detail: None,
        nack_id: None,
    }))
    .unwrap();
    c.handle(&BrainEvent::Label(LabelUpdated {
        label: "Working".into(),
        detail: None,
        nack_id: None,
    }))
    .unwrap();

    // Even if a stale button hold triggers release during epoch advance, the approved retry
    // must still carry its dialogue_confirm token into execute().
    c.unreported_buttons.apply(&plan::PlannedEvent::MouseDown {
        button: crate::lines::Button::Left,
    });
    c.preempt_stale_queue_for_epoch(2, Some(1), c.queue.len()).unwrap();

    let mut retry = cmd("click 500 500");
    retry.cmd_id = "retry-listen".into();
    retry.seq = Some(1);
    retry.frame_seq = Some(1);
    retry.epoch = Some(2);
    retry.confirm_token = Some(token);
    retry.sensitive_intent = Some(true);
    let ok = c.execute(&retry);
    assert!(ok.ok, "Label(Listening) must preserve Dialogue Consent: {ok:?}");
    assert!(!h.posted.borrow().is_empty());
    assert_eq!(
        c.drain_dialogue_diagnostics(),
        vec![("dialogue_retry_ok", Some("click"), None)]
    );

    // 2. Label("Paused") MUST clear pending dialogue_confirm (1:1 Mac halt(preservePendingConfirm: false)).
    let token_paused = issue_token(&mut c, "ask-pause", 3);
    c.handle(&BrainEvent::Label(LabelUpdated {
        label: "Paused".into(),
        detail: None,
        nack_id: None,
    }))
    .unwrap();
    retry.cmd_id = "retry-pause".into();
    retry.epoch = Some(4);
    retry.confirm_token = Some(token_paused);
    assert_eq!(c.execute(&retry).error.as_deref(), Some("stale_target"));
    assert_eq!(
        c.drain_dialogue_diagnostics(),
        vec![("dialogue_retry_reject", Some("no_pending"), None)]
    );

    // 3. New BrainEvent::ConfirmRequest MUST supersede/clear pending dialogue_confirm (1:1 Mac ClientSession.swift:2499).
    let token_superseded = issue_token(&mut c, "ask-confirm-req", 5);
    c.handle(&BrainEvent::ConfirmRequest(ConfirmRequest {
        confirm_id: "srv-confirm-1".into(),
        cmd_id: Some("other-cmd".into()),
        summary: "其他确认".into(),
        countdown_s: 30.,
        voice: None,
    }))
    .unwrap();
    retry.cmd_id = "retry-confirm-req".into();
    retry.epoch = Some(6);
    retry.confirm_token = Some(token_superseded);
    assert_eq!(c.execute(&retry).error.as_deref(), Some("stale_target"));
    assert_eq!(
        c.drain_dialogue_diagnostics(),
        vec![("dialogue_retry_reject", Some("no_pending"), None)]
    );

    // 4. Direct release_input() (stop/takeover/disconnect) STILL clears dialogue_confirm.
    let token_released = issue_token(&mut c, "ask-release", 7);
    let _ = c.release_input();
    retry.cmd_id = "retry-release".into();
    retry.epoch = Some(8);
    retry.confirm_token = Some(token_released);
    assert_eq!(c.execute(&retry).error.as_deref(), Some("stale_target"));
    assert_eq!(
        c.drain_dialogue_diagnostics(),
        vec![("dialogue_retry_reject", Some("no_pending"), None)]
    );

    // 5. Non-acting commands (wait, say, release all) MUST preserve pending dialogue_confirm,
    //    while LiveState(on=false) MUST clear it, and multi-command batch failure flushes tail.
    let token_wait = issue_token(&mut c, "ask-wait-keep", 9);
    for non_acting in ["wait 100", "say 请确认", "release all"] {
        let mut na = cmd(non_acting);
        na.cmd_id = format!("na-{non_acting}");
        na.epoch = Some(9);
        assert!(c.execute(&na).ok);
    }
    retry.cmd_id = "retry-after-wait".into();
    retry.epoch = Some(10);
    retry.confirm_token = Some(token_wait);
    assert!(
        c.execute(&retry).ok,
        "non-acting commands must preserve Dialogue Consent"
    );

    let token_live_off = issue_token(&mut c, "ask-live-off", 11);
    c.handle(&BrainEvent::LiveState(crate::protocol::brain::LiveState {
        on: false,
        audio_on: None,
        task_active: Some(false),
        provider: None,
        fps: None,
        audio_rate: None,
        replay_id: None,
        error: None,
    }))
    .unwrap();
    retry.cmd_id = "retry-after-live-off".into();
    retry.epoch = Some(12);
    retry.confirm_token = Some(token_live_off);
    assert_eq!(c.execute(&retry).error.as_deref(), Some("stale_target"));
}

#[test]
fn round1_pr1_batch_flush_dedup_and_send_chord_guards() {
    let (tx, _peer) = mem_pair();
    let (mut b, h) = fakes::backends();
    let d = NoStampDesktop {
        snap: Rc::new(RefCell::new(AxReadOutcome::Resolved(AxTargetSnapshot {
            role: "Button".into(),
            title: "删除".into(),
            ..Default::default()
        }))),
    };
    let probe = DialogueProbe::default();
    b.capture = Box::new(d.clone());
    b.ax = Box::new(d.clone());
    b.probe = Box::new(probe.clone());
    let mut cfg = ClientConfig::new("windows");
    cfg.platform = Some("windows".into());
    cfg.owner_token = Some("owner".into());
    cfg.confirm = ConfirmPolicy::Defer;
    let mut c = Client::new(cfg, tx, b);
    c.session = Some("dialogue".into());
    c.seed_live = true;
    c.frames.push_back((
        1,
        Mapping {
            region: [0., 0., 1920., 1080.],
            frame: [1000, 1000],
        },
    ));
    c.frame_times.push_back((1, 0.0));
    // Multi-command direct_review batch: first command asks for Dialogue Consent,
    // second command is flushed immediately as stale_target without running.
    let mut c1 = cmd("click 500 500");
    c1.cmd_id = "batch-del-1".into();
    c1.seq = Some(1);
    c1.frame_seq = Some(1);
    c1.epoch = Some(1);
    c1.confirm_handoff = Some(true);
    let mut c2 = cmd("type oops");
    c2.cmd_id = "batch-del-2".into();
    c2.seq = Some(1);
    c2.frame_seq = Some(1);
    c2.epoch = Some(1);
    c.handle(&BrainEvent::Commands(Commands {
        cmds: vec![c1.clone(), c2],
        turn: None,
        frame_seq: Some(1),
        frame_ts: None,
        epoch: Some(1),
        readonly_mode: None,
        sensitive_intent: None,
    }))
    .unwrap();
    assert!(
        h.posted.borrow().is_empty(),
        "tail command must not run after Gate 4 confirm"
    );
    assert_eq!(c.results.len(), 2);
    assert_eq!(c.results[0].error.as_deref(), Some("local_ax_guard_confirm"));
    assert_eq!(c.results[1].error.as_deref(), Some("stale_target"));

    // Duplicate cmd_id is dropped by SeenCommands dedup.
    let before = c.results.len();
    c.handle(&BrainEvent::Commands(Commands {
        cmds: vec![c1],
        turn: None,
        frame_seq: Some(1),
        frame_ts: None,
        epoch: Some(1),
        readonly_mode: None,
        sensitive_intent: None,
    }))
    .unwrap();
    assert_eq!(c.results.len(), before, "duplicate cmd_id must be ignored");

    // Ctrl+Return unconditionally requires review even on search/Cancel focus.
    let (mut c_send, _d2, _p2, _h2) = dialogue_fixture(AxReadOutcome::Resolved(AxTargetSnapshot {
        role: "Edit".into(),
        title: "Search".into(),
        ..Default::default()
    }));
    let mut sc = cmd("press ctrl+return");
    sc.cmd_id = "send-chord-1".into();
    sc.epoch = Some(1);
    sc.confirm_handoff = Some(true);
    let res = c_send.execute(&sc);
    assert_eq!(res.error.as_deref(), Some("local_ax_guard_confirm"));

    // Real draw verbs (box, circle, answer, clear, copy) MUST preserve Dialogue Consent.
    for line in [
        "box 400 300 80 30 \"删除\"",
        "circle 500 500 30",
        "answer \"确认删除？\"",
        "clear",
        "copy 10 10 100 100",
    ] {
        assert!(
            preserves_dialogue_confirm(line),
            "annotation `{line}` must preserve pending dialogue_confirm"
        );
    }
    assert!(!preserves_dialogue_confirm("click 500 500"));
    assert!(!preserves_dialogue_confirm("open \"Notepad\""));

    // Confirm token minted for `click 500 500` MUST NOT authorize an unrelated `open "App"` or `wait`.
    let tok = res.observed.unwrap()["confirm_token"].as_str().unwrap().to_string();
    let mut hijack = cmd("open \"Notepad\"");
    hijack.cmd_id = "hijack-open".into();
    hijack.epoch = Some(2);
    hijack.confirm_token = Some(tok);
    let hijack_res = c_send.execute(&hijack);
    assert_eq!(hijack_res.error.as_deref(), Some("stale_target"));
    assert_eq!(
        c_send.drain_dialogue_diagnostics(),
        vec![
            ("dialogue_confirm_issued", Some("key"), Some(11)),
            ("dialogue_retry_reject", Some("cmd_mismatch"), None)
        ]
    );
}

#[test]
fn owner_drive_live_sessions_advertise_seed_direct_but_never_implicit_jev() {
    for (mode, owner, live, host_enables, expect_seed_direct) in [
        (Mode::Drive, Some("tok"), true, true, true),
        // The host decides (macOS rule); the core never advertises it on its own.
        (Mode::Drive, Some("tok"), true, false, false),
        (Mode::Background, Some("tok"), true, true, false),
        (Mode::Drive, None, true, true, false),
        (Mode::Drive, Some("tok"), false, true, false),
    ] {
        let (tx, mut rx) = mem_pair();
        let (b, _) = fakes::backends();
        let mut cfg = ClientConfig::new("stardive-windows/0.2");
        cfg.mode = mode;
        cfg.advertise_live = live;
        cfg.advertise_seed_direct = host_enables;
        cfg.owner_token = owner.map(str::to_string);
        let mut c = Client::new(cfg, tx, b);
        if let Some(tok) = owner {
            // Send dummy reply solely to inspect the outgoing session.create capabilities.
            let _ = tok;
            rx.send_text(encode(
                ev::SESSION_CREATED,
                Some("s1"),
                0.0,
                1,
                &json!({"session":"s1","brain":"freefall/0.2"}),
            ))
            .unwrap();
            let _ = c.start(Duration::from_millis(10));
        } else {
            rx.send_text(encode(
                ev::SESSION_CREATED,
                Some("s1"),
                0.0,
                1,
                &json!({"session":"s1","brain":"freefall/0.2"}),
            ))
            .unwrap();
            c.start(Duration::from_millis(10)).unwrap();
        }
        let Some(Incoming::Text(raw)) = rx.recv(Duration::ZERO).unwrap() else {
            panic!("expected session.create");
        };
        let msg: Value = serde_json::from_str(&raw).unwrap();
        let caps = msg["data"]["capabilities"].as_array().unwrap();
        assert_eq!(caps.contains(&json!("seed.direct")), expect_seed_direct);
        // Jev sends data to a third party: never advertised without explicit opt-in.
        assert!(!caps.contains(&json!("seed.jev")));
    }
}

#[test]
fn a_live_hold_without_queued_commands_keeps_inspect_on_pause_and_clears_busy_when_cancelled() {
    for via_stop in [false, true] {
        let (tx, _peer) = mem_pair();
        let (mut b, h) = fakes::backends();
        b.capture = Box::new(InspectCap {
            requests: Rc::new(RefCell::new(Vec::new())),
            display_scale: 1.0,
        });
        let mut cfg = ClientConfig::new("stardive-windows/0.1");
        cfg.platform = Some("windows".into());
        cfg.mode = Mode::Drive;
        let mut c = Client::new(cfg, tx, b);
        c.start_live(Some("raixis-realtime:qwen3.8-omni-flash-realtime"), false)
            .unwrap();
        assert!(c.capture_once().unwrap());
        let commands = json!({"type": "computer.commands", "data": {"epoch": 0, "cmds": [
            {"cmd_id": "held", "line": "hold shift", "mode": "drive", "seq": 1, "frame_seq": 1}
        ]}});
        c.handle(&BrainEvent::parse(&commands.to_string()).unwrap()).unwrap();
        let inspect = r#"{"type":"frame.request","data":{"max_edge":2048}}"#;
        c.handle(&BrainEvent::parse(inspect).unwrap()).unwrap();
        assert!(c.queue.is_empty());
        c.stop_live(true).unwrap();
        assert!(c.has_pending_inspect());
        assert!(c.final_gate().is_agent_busy());
        assert_eq!(h.held.borrow().names(), ["shift"]);

        if via_stop {
            c.stop_live(false).unwrap();
        } else {
            let event = r#"{"type":"live.activity","data":{"cancel_actions":true,"epoch":1}}"#;
            c.handle(&BrainEvent::parse(event).unwrap()).unwrap();
        }
        assert!(h.held.borrow().is_empty());
        assert!(!c.has_pending_inspect());
        assert!(!c.final_gate().is_agent_busy());
    }
}
