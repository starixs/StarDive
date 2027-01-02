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
        Some(vec![0])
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
fn retired_legacy_local_review_never_mints_local_card_or_retries_same_cmd_id() {
    // Non-Live commands (seed_live=false, epoch=None) must NOT enter the retired
    // legacy `local-` review / same-cmd_id retry path even if `confirm_handoff` is set.
    for (line, expected_err) in [
        ("click 10 20", "local_ax_guard_cancelled"),
        ("click 100 40", "local_ax_guard_timeout"),
        ("press shift+forwarddelete", "local_ax_guard_cancelled"),
    ] {
        let (mut c, _peer, _, h) = fixture();
        assert!(
            c.local_review_enabled(),
            "input.local_confirm capability remains enabled for Dialogue Consent"
        );
        let mut a = cmd(line);
        a.confirm_handoff = Some(true);
        a.sensitive_intent = Some(true);
        let refusal = c.execute(&a);
        assert!(!refusal.ok, "{line}");
        assert_eq!(refusal.error.as_deref(), Some(expected_err), "{line}");
        assert_eq!(refusal.observed, json!({"via": "none", "posted": "0"}), "{line}");
        assert!(c.dialogue_confirm.is_none());
        assert!(h.posted.borrow().is_empty());
    }
}

#[test]
fn seen_commands_unlimited_monotonic_intervals_and_non_canonical_dedup() {
    let mut seen = SeenCommands::new();

    // 1. 600 monotonic canonical IDs compress into a single interval and never evict #1.
    for n in 1u64..=600 {
        assert!(seen.take(&format!("c_{n:012}")));
    }
    assert_eq!(seen.intervals, vec![(1, 600)]);
    assert!(!seen.take("c_000000000001"));
    assert!(!seen.take("c_000000000300"));
    assert!(!seen.take("c_000000000600"));

    // 2. Arbitrary string IDs past 512 ("first" + "2".."513") do not evict at 512.
    assert!(seen.take("first"));
    for n in 2..=513 {
        assert!(seen.take(&n.to_string()));
    }
    assert!(!seen.take("first"));
    assert!(!seen.take("2"));
    assert!(!seen.take("513"));

    // 3. Non-canonical variants never collide with canonical c_000000000001.
    for variant in ["c_1", "c_0000000000001", "c_000000000000"] {
        assert!(
            seen.take(variant),
            "{variant} must not collide with canonical c_000000000001"
        );
        assert!(!seen.take(variant), "replay of {variant} must be rejected");
    }

    // 4. Out-of-order + gap + u64::MAX boundary.
    let mut ooo = SeenCommands::new();
    assert!(ooo.take("c_000000000003"));
    assert!(ooo.take("c_000000000001"));
    assert!(ooo.take("c_000000000002"));
    assert_eq!(ooo.intervals, vec![(1, 3)]);
    assert!(!ooo.take("c_000000000001"));
    assert!(!ooo.take("c_000000000002"));
    assert!(!ooo.take("c_000000000003"));

    let mut gapped = SeenCommands::new();
    assert!(gapped.take("c_000000000001"));
    for n in 3u64..=605 {
        assert!(gapped.take(&format!("c_{n:012}")));
    }
    assert_eq!(gapped.intervals, vec![(1, 1), (3, 605)]);
    assert!(!gapped.take("c_000000000001"));
    assert!(gapped.take("c_000000000002"));
    assert_eq!(gapped.intervals, vec![(1, 605)]);
    assert!(!gapped.take("c_000000000002"));

    let max_id = format!("c_{}", u64::MAX);
    let prev_max_id = format!("c_{}", u64::MAX - 1);
    assert!(gapped.take(&max_id));
    assert!(gapped.take(&prev_max_id));
    assert!(!gapped.take(&max_id));
    assert!(!gapped.take(&prev_max_id));

    // 5. Clear starts fresh from c_000000000001; defensive cap applies only to non-canonical IDs.
    gapped.clear();
    assert!(gapped.take("c_000000000001"));

    let mut capped = SeenCommands::with_other_capacity(2);
    for n in 1u64..=10 {
        assert!(capped.take(&format!("c_{n:012}")));
    }
    assert!(!capped.take("c_000000000001"));
    let taken: Vec<bool> = ["a", "b", "c", "c", "b", "a"]
        .into_iter()
        .map(|s| capped.take(s))
        .collect();
    assert_eq!(taken, vec![true, true, true, false, false, true]);
}

#[test]
fn dialogue_consent_end_to_end_through_real_command_queue_enforces_once_and_drops_replay() {
    use crate::transport::{Incoming, Transport};

    fn parse_cmds(cmds: Value) -> BrainEvent {
        BrainEvent::parse(
            &json!({"type": ev::COMMANDS, "id": "e", "session": "dialogue", "ts": 1.0, "data": {"cmds": cmds}})
                .to_string(),
        )
        .unwrap()
    }

    fn take_results(rx: &mut MemTransport) -> Option<Vec<Value>> {
        let mut results = Vec::new();
        while let Some(Incoming::Text(raw)) = rx.recv(Duration::from_millis(20)).unwrap() {
            let env: Value = serde_json::from_str(&raw).unwrap();
            if env["type"] == ev::COMMAND_RESULTS {
                results.extend(env["data"]["results"].as_array().unwrap().iter().cloned());
            }
        }
        (!results.is_empty()).then_some(results)
    }

    for case in ["approve", "reject", "timeout", "takeover"] {
        let (tx, mut rx) = mem_pair();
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
        b.probe = Box::new(probe);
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
        c.seq = 1;

        let first = json!({
            "cmd_id": "c_000000000001",
            "line": "click 500 500",
            "seq": 1,
            "frame_seq": 1,
            "mode": "drive",
            "epoch": 1,
            "confirm_handoff": true,
            "sensitive_intent": true
        });
        c.handle(&parse_cmds(json!([&first]))).unwrap();
        let ask_results = take_results(&mut rx).expect("expected initial confirm handoff receipt");
        assert_eq!(ask_results.len(), 1);
        assert_eq!(ask_results[0]["ok"], false);
        assert_eq!(ask_results[0]["error"], "local_ax_guard_confirm");
        assert_eq!(ask_results[0]["observed"]["via"], "none");
        assert_eq!(ask_results[0]["observed"]["posted"], "0");
        let token = ask_results[0]["observed"]["confirm_token"]
            .as_str()
            .expect("cfm_ token")
            .to_string();
        assert!(token.starts_with("cfm_"));
        assert!(h.posted.borrow().is_empty());

        // Replaying the original cmd_id through the real queue must be silently dropped by seen_cmd_ids.
        c.handle(&parse_cmds(json!([&first]))).unwrap();
        assert!(
            take_results(&mut rx).is_none(),
            "replayed cmd_id must emit no duplicate receipt"
        );
        assert!(h.posted.borrow().is_empty());

        let mut retry = json!({
            "cmd_id": "c_000000000002",
            "line": "click 500 500",
            "seq": 1,
            "frame_seq": 1,
            "mode": "drive",
            "epoch": 2,
            "confirm_token": &token,
            "sensitive_intent": true
        });
        match case {
            "reject" => {
                retry["confirm_token"] = json!("cfm_rejected_wrong");
            }
            "timeout" => {
                c.dialogue_confirm.as_mut().unwrap().deadline = Instant::now()
                    .checked_sub(Duration::from_secs(1))
                    .unwrap_or_else(Instant::now);
            }
            "takeover" => {
                c.final_gate.record_interrupt_with_takeover(c.now() + 0.1, false, true);
            }
            _ => {}
        }
        c.handle(&parse_cmds(json!([&retry]))).unwrap();
        let retry_results = take_results(&mut rx).expect("expected retry receipt");
        assert_eq!(retry_results.len(), 1);
        assert_eq!(retry_results[0]["ok"], case == "approve", "{case}: {retry_results:?}");
        let posted_after_retry = h.posted.borrow().len();
        assert_eq!(posted_after_retry > 0, case == "approve", "{case}");

        // Duplicate approve with a fresh cmd_id and the same single-use token must deliver zero times.
        let dup_approve = json!({
            "cmd_id": "c_000000000003",
            "line": "click 500 500",
            "seq": 1,
            "frame_seq": 1,
            "mode": "drive",
            "epoch": 3,
            "confirm_token": &token,
            "sensitive_intent": true
        });
        c.handle(&parse_cmds(json!([dup_approve]))).unwrap();
        let dup_results = take_results(&mut rx).expect("expected duplicate approve refusal");
        assert_eq!(dup_results[0]["ok"], false);
        assert_eq!(dup_results[0]["error"], "stale_target");
        assert_eq!(dup_results[0]["observed"], json!({"via": "none", "posted": "0"}));
        assert_eq!(h.posted.borrow().len(), posted_after_retry);

        // Replaying the retry cmd_id itself must be silently dropped by seen_cmd_ids.
        c.handle(&parse_cmds(json!([&retry]))).unwrap();
        assert!(take_results(&mut rx).is_none());
        assert_eq!(h.posted.borrow().len(), posted_after_retry);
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
    let receipt = c.execute(&copy).observed;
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
    let img_receipt = c.execute(&copy_with_img).observed;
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
    let roi_receipt = c.execute(&roi_copy).observed;
    assert_eq!(roi_receipt["copied"], "picture");
    assert_eq!(roi_receipt["highlighted"], false);
    assert_eq!(d.copied_png.borrow().as_deref(), Some("Uk9J"));
    let mut edge_copy = cmd("copy 780 580 50 50");
    edge_copy.image = Some(CommandImage {
        png: "RURHRQ==".into(),
        width: Some(20),
        height: Some(20),
    });
    let edge_receipt = c.execute(&edge_copy).observed;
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
    assert_eq!(stale_res.observed.get("posted").and_then(|v| v.as_str()), Some("0"));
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
            json!({"via": "none", "posted": "0"}),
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
    let obs = refusal.observed;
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

    // Per R-G4-07 / AXG-11: plain Backspace / Delete and Ctrl+Delete inside a Document
    // execute without client Gate 4 veto even when sensitive_intent is true.
    let mut epoch = 0u64;
    for (line, sensitive) in [
        ("press backspace", false),
        ("press backspace", true),
        ("press delete", true),
        ("press ctrl+delete", true),
        ("press ctrl+backspace", true),
    ] {
        epoch += 1;
        let before = h.posted.borrow().len();
        let mut key_cmd = cmd(line);
        key_cmd.cmd_id = format!("exempt-{epoch}");
        key_cmd.epoch = Some(epoch);
        key_cmd.confirm_handoff = Some(true);
        key_cmd.sensitive_intent = Some(sensitive);
        let res = c.execute(&key_cmd);
        assert!(res.ok, "{line} (sensitive={sensitive}) should execute: {res:?}");
        assert!(h.posted.borrow().len() > before, "{line} should post");
    }

    // Genuine destructive delete chord (Shift+ForwardDelete) triggers Dialogue Consent handoff.
    let posted_before_chord = h.posted.borrow().len();
    epoch += 1;
    let mut chord = cmd("press shift+forwarddelete");
    chord.cmd_id = "del-chord-1".into();
    chord.epoch = Some(epoch);
    chord.confirm_handoff = Some(true);
    chord.sensitive_intent = Some(true);
    let ask = c.execute(&chord);
    assert!(!ask.ok);
    assert_eq!(ask.error.as_deref(), Some("local_ax_guard_confirm"));
    let obs = ask.observed;
    assert_eq!(obs["via"], "none");
    assert_eq!(obs["posted"], "0");
    let token = obs["confirm_token"].as_str().unwrap().to_string();
    let summary = obs["confirm_summary"].as_str().unwrap();
    assert!(summary.contains("Shift+Delete"), "unexpected summary: {summary}");
    assert_eq!(h.posted.borrow().len(), posted_before_chord);

    // Retry after spoken approval with new cmd_id and higher epoch executes cleanly.
    epoch += 1;
    let mut retry = cmd("press shift+forwarddelete");
    retry.cmd_id = "del-chord-2".into();
    retry.epoch = Some(epoch);
    retry.confirm_token = Some(token);
    retry.confirm_handoff = None;
    retry.sensitive_intent = Some(true);
    let res = c.execute(&retry);
    assert!(res.ok, "approved destructive delete chord should execute: {res:?}");
    assert!(h.posted.borrow().len() > posted_before_chord);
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
        let token = ask.observed["confirm_token"].as_str().unwrap().to_string();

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
    let token = ask_res.observed["confirm_token"].as_str().unwrap().to_string();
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
    let token2 = ask_res2.observed["confirm_token"].as_str().unwrap().to_string();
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
        res.observed["confirm_token"].as_str().unwrap().to_string()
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
    c.preempt_stale_queue_for_epoch(2, 1);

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
        error_code: None,
        error_category: None,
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
    let tok = res.observed["confirm_token"].as_str().unwrap().to_string();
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
fn gate3_continuous_animation_reobservation_allows_identical_non_risky_click_and_keeps_boundaries_strict() {
    use crate::ax_guard::{AxReadOutcome, AxTargetSnapshot};
    use crate::backend::{Accessibility, AxAction};

    struct MutatingCap {
        seq: u32,
        mutated: Rc<Cell<bool>>,
    }
    impl crate::backend::Capture for MutatingCap {
        fn displays(&self) -> Vec<DisplayInfo> {
            vec![DisplayInfo {
                id: 1,
                width_pt: 1280.0,
                height_pt: 800.0,
                scale: 1.0,
                origin: [0.0, 0.0],
            }]
        }
        fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
            (display == 1).then_some([0.0, 0.0, 1280.0, 800.0])
        }
        fn grab(&mut self, _: u32, _: &crate::privacy::CapturePlan) -> Result<crate::backend::Frame, String> {
            self.seq += 1;
            Ok(crate::backend::Frame {
                jpeg: vec![0xff, 0xd8, self.seq as u8, 0xff, 0xd9],
                width: 1280,
                height: 800,
            })
        }
        fn check_roi_mutated(&mut self, _: u32, _: i32, _: i32, _: u32) -> bool {
            self.mutated.get()
        }
    }

    struct DynamicAx {
        outcome: Rc<RefCell<AxReadOutcome>>,
    }
    impl Accessibility for DynamicAx {
        fn tree(&mut self, _: TargetBinding, _: [f64; 4], _: [u32; 2]) -> Result<Vec<privacy::AxNode>, String> {
            Ok(Vec::new())
        }
        fn act(&mut self, _: TargetBinding, _: &AxElement, _: &AxAction) -> Result<&'static str, String> {
            Ok("ax")
        }
        fn review_point_with_budget(&mut self, _: f64, _: f64, _: Option<TargetBinding>, _: u64) -> AxReadOutcome {
            self.outcome.borrow().clone()
        }
    }

    let mutated = Rc::new(Cell::new(true));
    let outcome = Rc::new(RefCell::new(AxReadOutcome::Resolved(AxTargetSnapshot {
        role: "Button".into(),
        title: "播放".into(),
        ..Default::default()
    })));
    let (tx, _peer) = mem_pair();
    let (mut b, _h) = fakes::backends();
    b.capture = Box::new(MutatingCap {
        seq: 0,
        mutated: Rc::clone(&mutated),
    });
    b.ax = Box::new(DynamicAx {
        outcome: Rc::clone(&outcome),
    });
    let mut cfg = ClientConfig::new("stardive-windows/0.1");
    cfg.platform = Some("windows".into());
    cfg.mode = Mode::Drive;
    let mut c = Client::new(cfg, tx, b);
    assert!(c.capture_once().unwrap()); // seq 1
    assert!(c.capture_once().unwrap()); // seq 2
    assert!(c.capture_once().unwrap()); // seq 3

    let run_click = |c: &mut Client<_>, id: &str, line: &str, seq: u32, sensitive: bool| {
        let cmd = serde_json::from_value::<crate::protocol::WireCommand>(json!({
            "cmd_id": id,
            "line": line,
            "mode": "drive",
            "seq": seq,
            "frame_seq": seq,
            "epoch": 0,
            "sensitive_intent": sensitive
        }))
        .unwrap();
        c.execute(&cmd)
    };

    // 1) First click on animated non-risky button MUST veto (anti-clickjacking).
    let first = run_click(&mut c, "a1", "click 400 300", 1, false);
    assert!(!first.ok && first.error.as_deref() == Some("stale_target"));

    // 2) Replaying same frame_seq=1 MUST still veto.
    let replay = run_click(&mut c, "a2", "click 400 300", 1, false);
    assert!(!replay.ok && replay.error.as_deref() == Some("stale_target"));

    // 3) Strictly newer frame_seq=2 on identical non-risky control passes Gate 3!
    let second = run_click(&mut c, "a3", "click 400 300", 2, false);
    assert!(
        second.ok,
        "expected re-observed click on identical animated button to pass, got {second:?}"
    );

    // 4) High-risk button ("永久删除") NEVER bypasses Gate 3.
    *outcome.borrow_mut() = AxReadOutcome::Resolved(AxTargetSnapshot {
        role: "Button".into(),
        title: "永久删除".into(),
        ..Default::default()
    });
    let r1 = run_click(&mut c, "a4", "click 400 300", 1, false);
    let r2 = run_click(&mut c, "a5", "click 400 300", 2, false);
    assert!(!r1.ok && r1.error.as_deref() == Some("stale_target"));
    assert!(!r2.ok && r2.error.as_deref() == Some("stale_target"));

    // 5) Sensitive intent stays strict even on identical non-risky button.
    *outcome.borrow_mut() = AxReadOutcome::Resolved(AxTargetSnapshot {
        role: "Button".into(),
        title: "播放".into(),
        ..Default::default()
    });
    let s1 = run_click(&mut c, "a6", "click 400 300", 1, false);
    let s2 = run_click(&mut c, "a7", "click 400 300", 2, true);
    assert!(!s1.ok && s1.error.as_deref() == Some("stale_target"));
    assert!(!s2.ok && s2.error.as_deref() == Some("stale_target"));

    // 6) Control swap ("播放" -> "取消") between clicks still vetoes.
    let w1 = run_click(&mut c, "a8", "click 400 300", 1, false);
    *outcome.borrow_mut() = AxReadOutcome::Resolved(AxTargetSnapshot {
        role: "Button".into(),
        title: "取消".into(),
        ..Default::default()
    });
    let w2 = run_click(&mut c, "a9", "click 400 300", 2, false);
    assert!(!w1.ok && w1.error.as_deref() == Some("stale_target"));
    assert!(!w2.ok && w2.error.as_deref() == Some("stale_target"));

    // 7) Container role (`Document`) stays fail-closed when process/top-window identity cannot be verified.
    *outcome.borrow_mut() = AxReadOutcome::Resolved(AxTargetSnapshot {
        role: "Document".into(),
        title: "Canvas".into(),
        ..Default::default()
    });
    let d1 = run_click(&mut c, "a10", "click 400 300", 1, false);
    let d2 = run_click(&mut c, "a11", "click 400 300", 2, false);
    assert!(!d1.ok && d1.error.as_deref() == Some("stale_target"));
    assert!(!d2.ok && d2.error.as_deref() == Some("stale_target"));
}

#[test]
fn gate3_web_canvas_animated_surface_allows_reobserved_click_and_enforces_all_hard_guards() {
    use crate::ax_guard::{AxReadOutcome, AxTargetSnapshot};
    use crate::backend::{Accessibility, AxAction};
    use crate::privacy::ProcessProbe;

    fn make_review_stamp(front_hwnd: usize, hit_hwnd: usize, owner: TargetBinding, bounds: [i32; 4]) -> Vec<u8> {
        let mut stamp = Vec::new();
        for n in [front_hwnd, front_hwnd, hit_hwnd, owner.pid as usize, owner.pid as usize] {
            stamp.extend(n.to_le_bytes());
        }
        stamp.extend(owner.start_time.to_le_bytes());
        for n in bounds {
            stamp.extend(n.to_le_bytes());
        }
        stamp
    }

    struct CanvasCap {
        seq: u32,
        mutated: Rc<Cell<bool>>,
        stamp: Rc<RefCell<Option<Vec<u8>>>>,
    }
    impl crate::backend::Capture for CanvasCap {
        fn displays(&self) -> Vec<DisplayInfo> {
            vec![DisplayInfo {
                id: 1,
                width_pt: 1280.0,
                height_pt: 800.0,
                scale: 1.0,
                origin: [0.0, 0.0],
            }]
        }
        fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
            (display == 1).then_some([0.0, 0.0, 1280.0, 800.0])
        }
        fn grab(&mut self, _: u32, _: &crate::privacy::CapturePlan) -> Result<crate::backend::Frame, String> {
            self.seq += 1;
            Ok(crate::backend::Frame {
                jpeg: vec![0xff, 0xd8, self.seq as u8, 0xff, 0xd9],
                width: 1280,
                height: 800,
            })
        }
        fn check_roi_mutated(&mut self, _: u32, _: i32, _: i32, _: u32) -> bool {
            self.mutated.get()
        }
        fn review_stamp(&mut self, _: u32, _: Option<(i32, i32)>) -> Option<Vec<u8>> {
            self.stamp.borrow().clone()
        }
    }

    struct DynamicAx {
        outcome: Rc<RefCell<AxReadOutcome>>,
    }
    impl Accessibility for DynamicAx {
        fn tree(&mut self, _: TargetBinding, _: [f64; 4], _: [u32; 2]) -> Result<Vec<privacy::AxNode>, String> {
            Ok(Vec::new())
        }
        fn act(&mut self, _: TargetBinding, _: &AxElement, _: &AxAction) -> Result<&'static str, String> {
            Ok("ax")
        }
        fn review_point_with_budget(&mut self, _: f64, _: f64, _: Option<TargetBinding>, _: u64) -> AxReadOutcome {
            self.outcome.borrow().clone()
        }
    }

    struct DynamicProbe {
        owner: Rc<RefCell<Option<TargetBinding>>>,
        frontmost: Rc<RefCell<Option<TargetBinding>>>,
        bundle: Rc<RefCell<Option<String>>>,
    }
    impl ProcessProbe for DynamicProbe {
        fn start_time(&self, pid: u32) -> Option<u64> {
            self.owner.borrow().filter(|b| b.pid == pid).map(|b| b.start_time)
        }
        fn frontmost(&self) -> Option<Option<TargetBinding>> {
            Some(*self.frontmost.borrow())
        }
        fn process_at(&self, _: i32, _: i32) -> Option<Option<TargetBinding>> {
            Some(*self.owner.borrow())
        }
        fn frontmost_bundle(&self, _: TargetBinding) -> Option<String> {
            self.bundle.borrow().clone()
        }
    }

    let browser = TargetBinding {
        pid: 4242,
        start_time: 99_001,
    };
    let other_proc = TargetBinding {
        pid: 4343,
        start_time: 99_002,
    };
    let base_bounds = [0, 0, 1280, 800];
    let base_stamp = make_review_stamp(0x1001, 0x1001, browser, base_bounds);

    let mutated = Rc::new(Cell::new(true));
    let stamp = Rc::new(RefCell::new(Some(base_stamp.clone())));
    let outcome = Rc::new(RefCell::new(AxReadOutcome::Resolved(AxTargetSnapshot {
        role: "Document".into(),
        title: "植物大战僵尸".into(),
        ..Default::default()
    })));
    let owner = Rc::new(RefCell::new(Some(browser)));
    let frontmost = Rc::new(RefCell::new(Some(browser)));
    let bundle = Rc::new(RefCell::new(Some("chrome.exe".into())));

    let (tx, _peer) = mem_pair();
    let (mut b, _h) = fakes::backends();
    b.capture = Box::new(CanvasCap {
        seq: 0,
        mutated: Rc::clone(&mutated),
        stamp: Rc::clone(&stamp),
    });
    b.ax = Box::new(DynamicAx {
        outcome: Rc::clone(&outcome),
    });
    b.probe = Box::new(DynamicProbe {
        owner: Rc::clone(&owner),
        frontmost: Rc::clone(&frontmost),
        bundle: Rc::clone(&bundle),
    });
    let mut cfg = ClientConfig::new("stardive-windows/0.1");
    cfg.platform = Some("windows".into());
    cfg.mode = Mode::Drive;
    let mut c = Client::new(cfg, tx, b);
    for _ in 0..4 {
        assert!(c.capture_once().unwrap());
    }

    let run_cmd = |c: &mut Client<_>, id: &str, line: &str, seq: u32, sensitive: bool| {
        let cmd = serde_json::from_value::<crate::protocol::WireCommand>(json!({
            "cmd_id": id,
            "line": line,
            "mode": "drive",
            "seq": seq,
            "frame_seq": seq,
            "epoch": 0,
            "sensitive_intent": sensitive
        }))
        .unwrap();
        c.execute(&cmd)
    };

    // 1) All 6 Windows web/canvas roles (`Document`, `Pane`, `Group`, `Image`, `Custom`, `Control`):
    //    First click vetoes (R-G3-11), same seq replay vetoes, strictly newer seq <= 24px passes
    //    and consumes the 1-shot memo (3rd click vetoes again).
    for role in ["Document", "Pane", "Group", "Image", "Custom", "Control"] {
        *outcome.borrow_mut() = AxReadOutcome::Resolved(AxTargetSnapshot {
            role: role.into(),
            title: if role == "Document" {
                "植物大战僵尸".into()
            } else {
                String::new()
            },
            ..Default::default()
        });
        let first = run_cmd(&mut c, &format!("wc_{role}_1"), "click 400 300", 1, false);
        assert!(!first.ok && first.error.as_deref() == Some("stale_target"));

        let same_seq = run_cmd(&mut c, &format!("wc_{role}_same"), "click 400 300", 1, false);
        assert!(!same_seq.ok && same_seq.error.as_deref() == Some("stale_target"));

        let second = run_cmd(&mut c, &format!("wc_{role}_2"), "click 412 300", 2, false);
        assert!(
            second.ok,
            "expected re-observed click on animated {role} canvas to pass, got {second:?}"
        );

        let third = run_cmd(&mut c, &format!("wc_{role}_3"), "click 412 300", 3, false);
        assert!(!third.ok && third.error.as_deref() == Some("stale_target"));
    }

    // 2) `double` works; `right_click` and `drag` ALWAYS stay fail-closed.
    *outcome.borrow_mut() = AxReadOutcome::Resolved(AxTargetSnapshot {
        role: "Document".into(),
        title: "植物大战僵尸".into(),
        ..Default::default()
    });
    let dbl1 = run_cmd(&mut c, "wc_dbl_1", "double 400 300", 1, false);
    assert!(!dbl1.ok && dbl1.error.as_deref() == Some("stale_target"));
    let dbl2 = run_cmd(&mut c, "wc_dbl_2", "double 400 300", 2, false);
    assert!(dbl2.ok);

    let rc1 = run_cmd(&mut c, "wc_rc_1", "click 400 300 right", 1, false);
    let rc2 = run_cmd(&mut c, "wc_rc_2", "click 400 300 right", 2, false);
    assert!(!rc1.ok && rc1.error.as_deref() == Some("stale_target"));
    assert!(!rc2.ok && rc2.error.as_deref() == Some("stale_target"));

    let dr1 = run_cmd(&mut c, "wc_dr_1", "drag 400 300 450 300", 1, false);
    let dr2 = run_cmd(&mut c, "wc_dr_2", "drag 400 300 450 300", 2, false);
    assert!(!dr1.ok && dr1.error.as_deref() == Some("stale_target"));
    assert!(!dr2.ok && dr2.error.as_deref() == Some("stale_target"));

    // 3) Guard 2 & 3: sensitive_intent, risk keyword, non-empty dialog, and AX timeout stay vetoed.
    let _ = run_cmd(&mut c, "wc_sens_1", "click 400 300", 1, false);
    let sens2 = run_cmd(&mut c, "wc_sens_2", "click 400 300", 2, true);
    assert!(!sens2.ok && sens2.error.as_deref() == Some("stale_target"));

    *outcome.borrow_mut() = AxReadOutcome::Resolved(AxTargetSnapshot {
        role: "Document".into(),
        title: "确认支付".into(),
        ..Default::default()
    });
    let _ = run_cmd(&mut c, "wc_risk_1", "click 400 300", 1, false);
    let risk2 = run_cmd(&mut c, "wc_risk_2", "click 400 300", 2, false);
    assert!(!risk2.ok && risk2.error.as_deref() == Some("stale_target"));

    *outcome.borrow_mut() = AxReadOutcome::Resolved(AxTargetSnapshot {
        role: "Control".into(),
        dialog: "提示框".into(),
        ..Default::default()
    });
    let _ = run_cmd(&mut c, "wc_dlg_1", "click 400 300", 1, false);
    let dlg2 = run_cmd(&mut c, "wc_dlg_2", "click 400 300", 2, false);
    assert!(!dlg2.ok && dlg2.error.as_deref() == Some("stale_target"));

    *outcome.borrow_mut() = AxReadOutcome::TimedOut;
    let _ = run_cmd(&mut c, "wc_to_1", "click 400 300", 1, false);
    let to2 = run_cmd(&mut c, "wc_to_2", "click 400 300", 2, false);
    assert!(!to2.ok && to2.error.as_deref() == Some("stale_target"));

    // 4) Guard 4: HWND popup, geometry change, title change, process change, and surface_epoch bump veto!
    *outcome.borrow_mut() = AxReadOutcome::Resolved(AxTargetSnapshot {
        role: "Document".into(),
        title: "植物大战僵尸".into(),
        ..Default::default()
    });
    let _ = run_cmd(&mut c, "wc_hwnd_1", "click 400 300", 1, false);
    *stamp.borrow_mut() = Some(make_review_stamp(0x1001, 0x2002, browser, base_bounds));
    let hwnd2 = run_cmd(&mut c, "wc_hwnd_2", "click 400 300", 2, false);
    assert!(!hwnd2.ok && hwnd2.error.as_deref() == Some("stale_target"));

    *stamp.borrow_mut() = Some(base_stamp.clone());
    let _ = run_cmd(&mut c, "wc_geo_1", "click 400 300", 1, false);
    *stamp.borrow_mut() = Some(make_review_stamp(0x1001, 0x1001, browser, [100, 100, 600, 500]));
    let geo2 = run_cmd(&mut c, "wc_geo_2", "click 400 300", 2, false);
    assert!(!geo2.ok && geo2.error.as_deref() == Some("stale_target"));

    *stamp.borrow_mut() = Some(base_stamp.clone());
    let _ = run_cmd(&mut c, "wc_title_1", "click 400 300", 1, false);
    *outcome.borrow_mut() = AxReadOutcome::Resolved(AxTargetSnapshot {
        role: "Document".into(),
        title: "新标签页".into(),
        ..Default::default()
    });
    let title2 = run_cmd(&mut c, "wc_title_2", "click 400 300", 2, false);
    assert!(!title2.ok && title2.error.as_deref() == Some("stale_target"));

    // Process change vetoes.
    *outcome.borrow_mut() = AxReadOutcome::Resolved(AxTargetSnapshot {
        role: "Document".into(),
        title: "植物大战僵尸".into(),
        ..Default::default()
    });
    let _ = run_cmd(&mut c, "wc_proc_1", "click 400 300", 1, false);
    *owner.borrow_mut() = Some(other_proc);
    *frontmost.borrow_mut() = Some(other_proc);
    *stamp.borrow_mut() = Some(make_review_stamp(0x1001, 0x1001, other_proc, base_bounds));
    let proc2 = run_cmd(&mut c, "wc_proc_2", "click 400 300", 2, false);
    assert!(!proc2.ok && proc2.error.as_deref() == Some("stale_target"));

    // Distance > 48px vetoes (while <= 48px ROI jitter passes).
    *owner.borrow_mut() = Some(browser);
    *frontmost.borrow_mut() = Some(browser);
    *stamp.borrow_mut() = Some(base_stamp.clone());
    let _ = run_cmd(&mut c, "wc_dist_1", "click 400 300", 1, false);
    let dist2 = run_cmd(&mut c, "wc_dist_2", "click 460 300", 2, false);
    assert!(!dist2.ok && dist2.error.as_deref() == Some("stale_target"));

    // surface_epoch change vetoes.
    let _ = run_cmd(&mut c, "wc_ep_1", "click 400 300", 1, false);
    c.bump_surface_epoch_for_test();
    let ep2 = run_cmd(&mut c, "wc_ep_2", "click 400 300", 2, false);
    assert!(!ep2.ok && ep2.error.as_deref() == Some("stale_target"));

    // 5) Live-stream symmetry with macOS: `wait` + ROI inspect + 10s elapsed (<= 15s TTL)
    //    + 36px jitter + `Unknown`/unlabeled `Button` overlay role shift + live `card_context` churn
    //    passes 1-shot Gate-3 re-observation, while >15s TTL, generic "确定", tipping card_context,
    //    and dialog/HWND swaps stay strictly vetoed!
    assert_eq!(ANIMATED_GATE3_TTL, Duration::from_secs(15));
    assert_eq!(ANIMATED_GATE3_MAX_DISTANCE_PX, 48.0);
    *outcome.borrow_mut() = AxReadOutcome::Resolved(AxTargetSnapshot {
        role: "Unknown".into(),
        card_context: "01:40".into(),
        ..Default::default()
    });
    let ls1 = run_cmd(&mut c, "wc_ls_1", "click 400 300", 1, false);
    assert!(!ls1.ok && ls1.error.as_deref() == Some("stale_target"));
    let wait_res = run_cmd(&mut c, "wc_ls_wait", "wait 0", 1, false);
    assert!(wait_res.ok);
    // Simulate 10s elapsed across wait + scheduled_inspect + slow advisor (> old 6s, <= 15s TTL).
    if let Some(memo) = c.gate3_animated_memo.as_mut() {
        memo.recorded_at -= Duration::from_secs(10);
    }
    *outcome.borrow_mut() = AxReadOutcome::Resolved(AxTargetSnapshot {
        role: "Button".into(),
        card_context: "01:50 在线 1.2万".into(),
        ..Default::default()
    });
    let ls2 = run_cmd(&mut c, "wc_ls_2", "click 436 300", 2, false);
    assert!(
        ls2.ok,
        "expected re-observed live-stream click after wait+10s+36px+unlabeled Button to pass, got {ls2:?}"
    );
    // 1-shot consumed -> 3rd click vetoes again.
    let ls3 = run_cmd(&mut c, "wc_ls_3", "click 436 300", 3, false);
    assert!(!ls3.ok && ls3.error.as_deref() == Some("stale_target"));

    // Named control with live `card_context` churn passes 1-shot!
    *outcome.borrow_mut() = AxReadOutcome::Resolved(AxTargetSnapshot {
        role: "Button".into(),
        title: "暂停".into(),
        card_context: "02:01".into(),
        ..Default::default()
    });
    let n1 = run_cmd(&mut c, "wc_named_cc_1", "click 400 300", 1, false);
    assert!(!n1.ok && n1.error.as_deref() == Some("stale_target"));
    *outcome.borrow_mut() = AxReadOutcome::Resolved(AxTargetSnapshot {
        role: "Button".into(),
        title: "暂停".into(),
        card_context: "02:09".into(),
        ..Default::default()
    });
    let n2 = run_cmd(&mut c, "wc_named_cc_2", "click 418 300", 2, false);
    assert!(n2.ok, "named control must survive live card_context churn: {n2:?}");

    // Past 15s TTL strictly expires and vetoes!
    *outcome.borrow_mut() = AxReadOutcome::Resolved(AxTargetSnapshot {
        role: "Unknown".into(),
        ..Default::default()
    });
    let _ = run_cmd(&mut c, "wc_ttl_1", "click 400 300", 1, false);
    if let Some(memo) = c.gate3_animated_memo.as_mut() {
        memo.recorded_at -= Duration::from_secs(16);
    }
    let ttl2 = run_cmd(&mut c, "wc_ttl_2", "click 400 300", 2, false);
    assert!(!ttl2.ok && ttl2.error.as_deref() == Some("stale_target"));

    // Generic confirmation caption ("确定") & tipping card_context ("100钻") strictly stay fail-closed!
    for (tag, bad_snap) in [
        (
            "generic_ok",
            AxTargetSnapshot {
                role: "Button".into(),
                title: "确定".into(),
                ..Default::default()
            },
        ),
        (
            "tipping_card",
            AxTargetSnapshot {
                role: "Button".into(),
                card_context: "嘉年华 100钻".into(),
                ..Default::default()
            },
        ),
    ] {
        *outcome.borrow_mut() = AxReadOutcome::Resolved(AxTargetSnapshot {
            role: "Unknown".into(),
            ..Default::default()
        });
        let _ = run_cmd(&mut c, &format!("wc_{tag}_1"), "click 400 300", 1, false);
        *outcome.borrow_mut() = AxReadOutcome::Resolved(bad_snap);
        let u2 = run_cmd(&mut c, &format!("wc_{tag}_2"), "click 400 300", 2, false);
        assert!(
            !u2.ok && u2.error.as_deref() == Some("stale_target"),
            "expected strict veto for {tag}, got {u2:?}"
        );
    }
}

#[derive(Clone)]
struct QuestionDesktop {
    editor: Rc<Cell<bool>>,
    front: Rc<Cell<Option<TargetBinding>>>,
    stamp: Rc<Cell<Option<u8>>>,
    title: Rc<Cell<&'static str>>,
    reads: Rc<Cell<u32>>,
    changed_during_read: Rc<Cell<bool>>,
    renewals: Rc<Cell<u32>>,
}

impl privacy::ProcessProbe for QuestionDesktop {
    fn editing_reply(&self, stamp: &[u8]) -> bool {
        self.editor.get() && stamp == [1] && self.front.get().is_some_and(|t| t.pid == 10)
    }
    fn question_focus_stamp(&self, target: TargetBinding) -> Option<Vec<u8>> {
        assert_eq!(self.front.get(), Some(target));
        self.stamp.get().map(|n| vec![n])
    }
    fn start_time(&self, pid: u32) -> Option<u64> {
        self.front.get().filter(|t| t.pid == pid).map(|t| t.start_time)
    }
    fn frontmost(&self) -> Option<Option<TargetBinding>> {
        Some(self.front.get())
    }
    fn frontmost_bundle(&self, target: TargetBinding) -> Option<String> {
        (self.front.get() == Some(target)).then(|| if target.pid == 10 { "stardive.exe" } else { "notes.exe" }.into())
    }
}

impl Accessibility for QuestionDesktop {
    fn tree(&mut self, _: TargetBinding, _: [f64; 4], _: [u32; 2]) -> Result<Vec<privacy::AxNode>, String> {
        unreachable!()
    }
    fn act(&mut self, _: TargetBinding, _: &AxElement, _: &AxAction) -> Result<&'static str, String> {
        unreachable!()
    }
    fn review_focused(&mut self, target: Option<TargetBinding>) -> AxReadOutcome {
        if let Some(target) = target {
            assert_eq!(self.front.get(), Some(target));
            self.renewals.set(self.renewals.get() + 1);
        }
        self.reads.set(self.reads.get() + 1);
        if self.changed_during_read.get() {
            self.stamp.set(Some(9));
        }
        AxReadOutcome::Resolved(AxTargetSnapshot {
            role: "Edit".into(),
            title: self.title.get().into(),
            dialog: "Document".into(),
            ..Default::default()
        })
    }
}

fn question_client() -> (Client<MemTransport>, MemTransport, QuestionDesktop, Value) {
    let (mut client, peer, _, _) = fixture();
    let desk = QuestionDesktop {
        editor: Rc::new(Cell::new(false)),
        front: Rc::new(Cell::new(Some(TargetBinding { pid: 5, start_time: 17 }))),
        stamp: Rc::new(Cell::new(Some(1))),
        title: Rc::new(Cell::new("Page")),
        reads: Rc::new(Cell::new(0)),
        changed_during_read: Rc::new(Cell::new(false)),
        renewals: Rc::new(Cell::new(0)),
    };
    client.b.probe = Box::new(desk.clone());
    client.b.ax = Box::new(desk.clone());
    client.last_finished_cmd_id = Some("c_000000000001".into());
    client.sync_state().unwrap();
    assert_eq!(desk.reads.get(), 1);
    let cases = serde_json::from_str(include_str!(
        "../../../../protocol/client-contract/clarification_cases.json"
    ))
    .unwrap();
    (client, peer, desk, cases)
}

#[test]
fn clarification_refreshes_before_expiry_only_for_the_same_target() {
    for index in [0, 1] {
        let (mut client, _peer, desk, cases) = question_client();
        let prompt = BrainEvent::parse(&cases["questions"][index].to_string()).unwrap();
        client.handle(&prompt).unwrap();
        let reads = desk.reads.get();
        client.sync_state().unwrap();
        assert_eq!(desk.reads.get(), reads, "no polling on pointer updates");
        for _ in 0..26 {
            client.last_ax_focus.as_mut().unwrap().2 = Instant::now() - Duration::from_millis(4300);
            client.sync_state().unwrap();
            let (focus, _, at) = client.last_ax_focus.as_ref().expect("verified focus");
            assert!(at.elapsed() < Duration::from_secs(4));
            assert_eq!(
                serde_json::to_value(focus).unwrap(),
                cases["states"]["original"]["ax_focus"]
            );
        }
        assert_eq!(desk.reads.get(), reads + 26);
    }
}

#[test]
fn clarification_never_recovers_a_lost_target_or_reuses_a_same_named_process() {
    for change in [
        "process",
        "pid_reuse",
        "window",
        "missing",
        "changed",
        "field",
        "hold",
        "switch",
        "ttl",
    ] {
        let (mut client, _peer, desk, cases) = question_client();
        client
            .handle(&BrainEvent::parse(&cases["questions"][0].to_string()).unwrap())
            .unwrap();
        let original = desk.front.get();
        client.last_ax_focus.as_mut().unwrap().2 = Instant::now() - Duration::from_millis(4300);
        match change {
            "process" => desk.front.set(Some(TargetBinding { pid: 7, start_time: 17 })),
            "pid_reuse" => desk.front.set(Some(TargetBinding { pid: 5, start_time: 18 })),
            "window" => desk.stamp.set(Some(2)),
            "missing" => desk.stamp.set(None),
            "changed" => desk.changed_during_read.set(true),
            "field" => desk.title.set("Name"),
            "hold" => client.frames_held_pending_since = Some(client.now()),
            "switch" => desk.front.set(None),
            "ttl" => client.last_ax_focus.as_mut().unwrap().2 = Instant::now() - Duration::from_secs(5),
            _ => unreachable!(),
        }
        client.sync_state().unwrap();
        desk.front.set(original);
        desk.stamp.set(Some(1));
        desk.title.set("Page");
        client.frames_held_pending_since = None;
        client.sync_state().unwrap();
        assert!(client.active_ax_focus(Some(original)).is_none(), "{change}");
    }
}

#[test]
fn clarification_does_not_extend_ordinary_focus_or_resurrect_a_gap() {
    for kind in ["ordinary", "expired", "unnamed", "unsupported", "background"] {
        let (mut client, _peer, desk, cases) = question_client();
        match kind {
            "ordinary" => {}
            "expired" => client.last_ax_focus.as_mut().unwrap().2 = Instant::now() - Duration::from_secs(5),
            "unnamed" => client.last_ax_focus.as_mut().unwrap().0.title.clear(),
            "unsupported" => desk.stamp.set(None),
            "background" => client.cfg.mode = Mode::Background,
            _ => unreachable!(),
        }
        if kind != "ordinary" {
            client
                .handle(&BrainEvent::parse(&cases["questions"][0].to_string()).unwrap())
                .unwrap();
        }
        if let Some((_, _, at)) = client.last_ax_focus.as_mut() {
            *at = Instant::now() - Duration::from_secs(5);
        }
        client.sync_state().unwrap();
        assert!(client.active_ax_focus(Some(desk.front.get())).is_none(), "{kind}");
        assert_eq!(desk.reads.get(), 1, "{kind}");
    }
}

#[test]
fn clarification_checks_the_real_foreground_before_forwarding_text() {
    fn take(peer: &mut MemTransport) -> Value {
        let Some(Incoming::Text(raw)) = peer.recv(Duration::ZERO).unwrap() else {
            panic!("expected an outgoing envelope");
        };
        serde_json::from_str(&raw).unwrap()
    }

    for change in ["same", "field", "window", "process", "island", "display"] {
        let (mut client, mut peer, desk, cases) = question_client();
        let sent = take(&mut peer);
        assert_eq!(sent["data"]["ax_focus"], cases["states"]["original"]["ax_focus"]);
        client
            .handle(&BrainEvent::parse(&cases["questions"][0].to_string()).unwrap())
            .unwrap();
        match change {
            "same" => {}
            "field" => desk.title.set("Name"),
            "window" => desk.stamp.set(Some(3)),
            "process" => desk.front.set(Some(TargetBinding { pid: 6, start_time: 77 })),
            "island" => desk.front.set(Some(TargetBinding {
                pid: 10,
                start_time: 42,
            })),
            "display" => client.cfg.scope = CaptureScope::FullScreen { display: 2 },
            _ => unreachable!(),
        }
        client.send_text("2").unwrap();
        if change != "same" {
            let state = take(&mut peer);
            assert_eq!(state["type"], ev::CLIENT_STATE, "{change}");
            assert!(state["data"].get("ax_focus").is_none(), "{change}");
            if change == "island" {
                assert_eq!(state["data"]["frontmost_bundle"], "stardive.exe");
            }
            assert!(client.question_focus.is_none());
        }
        let input = take(&mut peer);
        assert_eq!(input["type"], ev::INPUT_TEXT_APPEND);
        assert_eq!(input["data"], json!({"text":"2"}));
        assert!(peer.recv(Duration::ZERO).unwrap().is_none());
    }
}

#[test]
fn clarification_reports_the_editor_and_only_rebinds_after_verification() {
    fn take(peer: &mut MemTransport) -> Value {
        let Some(Incoming::Text(raw)) = peer.recv(Duration::ZERO).unwrap() else {
            panic!("expected a state or a reply");
        };
        serde_json::from_str(&raw).unwrap()
    }

    for end in [
        "same", "window", "field", "process", "race", "lost", "other", "expired", "hold", "active",
    ] {
        let (mut client, mut peer, desk, cases) = question_client();
        let original = desk.front.get();
        assert_eq!(
            take(&mut peer)["data"]["ax_focus"],
            cases["states"]["original"]["ax_focus"]
        );
        client
            .handle(&BrainEvent::parse(&cases["questions"][1].to_string()).unwrap())
            .unwrap();
        desk.front.set(Some(TargetBinding {
            pid: 10,
            start_time: 42,
        }));
        desk.editor.set(true);
        let reads = desk.reads.get();
        client.sync_state().unwrap();
        let editing = take(&mut peer);
        assert_eq!(editing["type"], ev::CLIENT_STATE);
        assert_eq!(
            editing["data"]["frontmost_bundle"],
            cases["states"]["editing"]["frontmost_bundle"]
        );
        assert_eq!(editing["data"]["editing_reply"], true);
        assert!(editing["data"].get("ax_focus").is_none());
        // No read of the input field while the user spends more than five seconds typing.
        client.last_ax_focus.as_mut().unwrap().2 = Instant::now() - Duration::from_secs(20);
        client.sync_state().unwrap();
        assert_eq!(reads, desk.reads.get());
        match end {
            "lost" | "other" | "hold" => {
                match end {
                    "lost" => desk.editor.set(false),
                    "other" => desk.front.set(Some(TargetBinding {
                        pid: 13,
                        start_time: 22,
                    })),
                    _ => client.frames_held_pending_since = Some(client.now()),
                }
                client.sync_state().unwrap();
                assert!(client.question_focus.is_none());
                assert!(take(&mut peer)["data"].get("editing_reply").is_none());
                client.frames_held_pending_since = None;
            }
            "expired" => client.question_focus.as_mut().unwrap().deadline = Instant::now(),
            "field" => desk.title.set("Other"),
            "window" => desk.stamp.set(Some(2)),
            "race" => desk.changed_during_read.set(true),
            _ => {}
        }
        if end != "active" {
            desk.editor.set(false);
            desk.front.set(if end == "process" {
                Some(TargetBinding { pid: 5, start_time: 19 })
            } else {
                original
            });
        }
        client.send_text("2").unwrap();
        if !matches!(end, "lost" | "other" | "hold") {
            let state = take(&mut peer);
            assert_eq!(state["type"], ev::CLIENT_STATE, "{end}");
            if end == "same" {
                assert_eq!(state["data"]["editing_reply"], false);
                assert_eq!(state["data"]["ax_focus"], cases["states"]["restored"]["ax_focus"]);
                assert!(desk.reads.get() > reads);
            } else {
                assert!(state["data"].get("editing_reply").is_none(), "{end}");
                assert!(state["data"].get("ax_focus").is_none(), "{end}");
                assert!(client.question_focus.is_none(), "{end}");
            }
        }
        let input = take(&mut peer);
        assert_eq!(input["type"], ev::INPUT_TEXT_APPEND);
        assert_eq!(input["data"], json!({"text":"2"}));
    }
}

#[test]
fn clarification_lifetime_only_follows_a_current_question() {
    for end in [
        "free_form",
        "ordinary",
        "stop",
        "cancel",
        "memory",
        "expired",
        "reset",
        "takeover",
    ] {
        let (mut client, _peer, desk, cases) = question_client();
        let followup = BrainEvent::parse(&cases["followups"][1].to_string()).unwrap();
        client.handle(&followup).unwrap();
        assert!(
            client.question_focus.is_none(),
            "an unrelated question cannot start renewal"
        );
        client
            .handle(&BrainEvent::parse(&cases["questions"][0].to_string()).unwrap())
            .unwrap();
        assert!(client.question_focus.is_some());
        match end {
            "free_form" => client.handle(&followup).unwrap(),
            "ordinary" => client
                .handle(&BrainEvent::Say(Say {
                    text: "ok".into(),
                    kind: None,
                    options: None,
                }))
                .unwrap(),
            "stop" => client.stop_live_task().unwrap(),
            "cancel" => client.stop_live(false).unwrap(),
            "memory" => client.send_memory_set("", None, Some(true)).unwrap(),
            "expired" => client.question_focus.as_mut().unwrap().deadline = Instant::now(),
            "reset" => client.reset_stopped_for_new_run(),
            "takeover" => client
                .halt(NackScope::UserInput, Some(NackReason::UserTakeover))
                .unwrap(),
            _ => unreachable!(),
        }
        // A reset can trigger a regular, unbound AX observation. Only target-bound
        // rechecks count as renewals of the unanswered question.
        let reads = desk.renewals.get();
        if let Some((_, _, at)) = client.last_ax_focus.as_mut() {
            *at = Instant::now() - Duration::from_millis(4300);
        }
        client.sync_state().unwrap();
        assert_eq!(client.question_focus.is_some(), end == "free_form", "{end}");
        assert_eq!(desk.renewals.get() > reads, end == "free_form", "{end}");
    }
}
