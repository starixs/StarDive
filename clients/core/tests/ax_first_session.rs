//! Session-level offline contract tests for UIA/AX-first execution and `ui_<uuid>`
//! visible controls table queries, single-use tokens, safety Gates 1-4, and mouse/keyboard fallback.

use std::time::Duration;

use freefall_client_core::ax_guard::{AxReadOutcome, AxTargetSnapshot};
use freefall_client_core::backend::{AxAction, VisibleControlsTable};
use freefall_client_core::fakes::{self, FakeHandles};
use freefall_client_core::media;
use freefall_client_core::privacy::TargetBinding;
use freefall_client_core::protocol::*;
use freefall_client_core::safety::ConfirmPolicy;
use freefall_client_core::transport::{Incoming, MemTransport, Transport, mem_pair};
use freefall_client_core::{Client, ClientConfig};
use serde_json::{Value, json};

const T: Duration = Duration::from_millis(200);

struct Brain(MemTransport);

impl Brain {
    fn say(&mut self, kind: &str, data: Value) {
        let env = json!({"type": kind, "id": "evt_b", "session": "s_1", "ts": 1.0, "data": data});
        self.0.send_text(env.to_string()).unwrap();
    }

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
        loop {
            let (k, d) = self.next();
            if k == "client.state" && kind != "client.state" {
                continue;
            }
            assert_eq!(k, kind, "{d}");
            return d;
        }
    }
}

fn sample_visible_table(token: &str) -> VisibleControlsTable {
    VisibleControlsTable {
        token: token.into(),
        elements: vec![
            AxElement {
                local_row: None,
                n: Some(1),
                role: "button".into(),
                title: Some("设置".into()),
                label: None,
                placeholder: None,
                id: Some("0123456789abcdef0123456789abcdef|btn_settings".into()),
                value: None,
                help: None,
                ancestor: None,
                dialog: None,
                layer: None,
                enabled: None,
                can_type: None,
                window: Some(1),
                x: 100,
                y: 200,
                w: 80,
                h: 30,
            },
            AxElement {
                local_row: None,
                n: Some(2),
                role: "field".into(),
                title: Some("搜索".into()),
                label: None,
                placeholder: Some("搜索内容".into()),
                id: Some("fedcba9876543210fedcba9876543210|search_box".into()),
                value: None,
                help: None,
                ancestor: None,
                dialog: None,
                layer: None,
                enabled: None,
                can_type: Some(true),
                window: Some(1),
                x: 300,
                y: 120,
                w: 200,
                h: 32,
            },
        ],
    }
}

fn start_session(owner: bool, with_visible: bool) -> (Client<MemTransport>, Brain, FakeHandles, Value) {
    let (client_end, brain_end) = mem_pair();
    let (backends, handles) = fakes::backends();
    if with_visible {
        *handles.visible_table.borrow_mut() = Some(sample_visible_table("ui_0123456789abcdef0123456789abcdef"));
    }
    handles.alive.borrow_mut().insert(4242, 1);
    *handles.frontmost.borrow_mut() = Some(Some(TargetBinding {
        pid: 4242,
        start_time: 1,
    }));
    let mut cfg = ClientConfig::new("stardive-windows/0.2");
    cfg.mode = Mode::Drive;
    cfg.confirm = ConfirmPolicy::Defer;
    cfg.confirm_risky = true;
    if owner {
        cfg.owner_token = Some("owner-secret".into());
    }
    let token = cfg.owner_token.clone();
    let mut brain = Brain(brain_end);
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
    (c, brain, handles, create)
}

fn grab_frame(c: &mut Client<MemTransport>, brain: &mut Brain) -> u32 {
    assert!(c.capture_once().unwrap());
    let media_ev = brain.expect("media");
    let meta = brain.expect("media.frame.meta");
    assert_eq!(media_ev["seq"], meta["seq"]);
    meta["seq"].as_u64().unwrap() as u32
}

fn run_cmds(brain: &mut Brain, c: &mut Client<MemTransport>, cmds: Value) -> Vec<Value> {
    brain.say("computer.commands", json!({ "cmds": cmds }));
    c.pump(T).unwrap();
    brain.expect("computer.command.results")["results"]
        .as_array()
        .unwrap()
        .clone()
}

#[test]
fn owner_session_advertises_ax_controls_and_isolates_visible_controls_queries() {
    let (mut unowned_c, mut unowned_brain, _, unowned_create) = start_session(false, true);
    let unowned_caps = unowned_create["capabilities"].as_array().unwrap();
    assert!(!unowned_caps.contains(&json!("ax.controls")));

    // Even if an unowned brain claims `task.updated(origin: "user")`, visible controls remain blocked.
    let unowned_seq = grab_frame(&mut unowned_c, &mut unowned_brain);
    unowned_brain.say(
        "task.updated",
        json!({"task_id": "t_spoof", "state": "active", "title": "spoof", "origin": "user"}),
    );
    unowned_c.pump(T).unwrap();
    unowned_brain.say(
        "ax.query",
        json!({"query_id": "q_unowned", "controls_frame": unowned_seq}),
    );
    unowned_c.pump(T).unwrap();
    let unowned_ans = unowned_brain.expect("ax.result");
    assert!(unowned_ans.get("controls_table").is_none());
    assert!(unowned_ans["elements"].as_array().unwrap().is_empty());

    let (mut c, mut brain, _h, owner_create) = start_session(true, true);
    let owner_caps = owner_create["capabilities"].as_array().unwrap();
    assert!(owner_caps.contains(&json!("ax.query")));
    assert!(owner_caps.contains(&json!("ax.controls")));

    let seq1 = grab_frame(&mut c, &mut brain);

    // Model-origin (MCP) task blocks visible controls table even on owner session.
    brain.say(
        "task.updated",
        json!({"task_id": "mcp_1", "state": "active", "title": "mcp", "origin": "model"}),
    );
    c.pump(T).unwrap();
    brain.say("ax.query", json!({"query_id": "q_mcp", "controls_frame": seq1}));
    c.pump(T).unwrap();
    let mcp_ans = brain.expect("ax.result");
    assert!(mcp_ans.get("controls_table").is_none());
    assert!(mcp_ans["elements"].as_array().unwrap().is_empty());

    // Finish model task -> owner Live session can query latest frame's visible controls.
    brain.say(
        "task.updated",
        json!({"task_id": "mcp_1", "state": "done", "title": "mcp", "origin": "model"}),
    );
    c.pump(T).unwrap();
    brain.say("ax.query", json!({"query_id": "q_live", "controls_frame": seq1}));
    c.pump(T).unwrap();
    let live_ans = brain.expect("ax.result");
    assert_eq!(live_ans["controls_table"], json!("ui_0123456789abcdef0123456789abcdef"));
    assert_eq!(live_ans["elements"].as_array().unwrap().len(), 2);

    // Stale controls_frame after a newer frame is rejected cleanly.
    let _seq2 = grab_frame(&mut c, &mut brain);
    brain.say("ax.query", json!({"query_id": "q_stale", "controls_frame": seq1}));
    c.pump(T).unwrap();
    let stale_ans = brain.expect("ax.result");
    assert!(stale_ans.get("controls_table").is_none());
}

#[test]
fn visible_control_element_commands_enforce_single_use_safety_gates_and_fallback() {
    let (mut c, mut brain, h, _) = start_session(true, true);
    let seq1 = grab_frame(&mut c, &mut brain);
    let token = "ui_0123456789abcdef0123456789abcdef";

    // 1. Gate 4 high-risk keyword at element center vetoes ui_ command with zero delivery.
    brain.say("ax.query", json!({"query_id": "q_1", "controls_frame": seq1}));
    c.pump(T).unwrap();
    assert_eq!(brain.expect("ax.result")["controls_table"], json!(token));

    *h.review_outcome.borrow_mut() = Some(AxReadOutcome::Resolved(AxTargetSnapshot {
        role: "Button".into(),
        title: "设置".into(),
        help: "确认支付".into(),
        ..Default::default()
    }));
    let r1 = run_cmds(
        &mut brain,
        &mut c,
        json!([{
            "cmd_id": "c_000000000001",
            "line": "press #1",
            "mode": "drive",
            "frame_seq": seq1,
            "epoch": 1,
            "element": {"table": token, "n": 1}
        }]),
    );
    assert_eq!(r1[0]["ok"], json!(false));
    assert_eq!(r1[0]["error"], json!("local_ax_guard_cancelled"));
    assert_eq!(r1[0]["observed"], json!({"via": "none", "posted": "0"}));
    assert!(h.visible_acted.borrow().is_empty());

    // Single-use token was consumed -> replay is rejected as stale_target.
    *h.review_outcome.borrow_mut() = None;
    let r2 = run_cmds(
        &mut brain,
        &mut c,
        json!([{
            "cmd_id": "c_000000000002",
            "line": "press #1",
            "mode": "drive",
            "frame_seq": seq1,
            "epoch": 1,
            "element": {"table": token, "n": 1}
        }]),
    );
    assert_eq!(r2[0]["ok"], json!(false));
    assert_eq!(r2[0]["error"], json!("stale_target"));

    // 2. Gate 3 ROI mutation vetoes ui_ command before dispatch.
    brain.say("ax.query", json!({"query_id": "q_2", "controls_frame": seq1}));
    c.pump(T).unwrap();
    assert_eq!(brain.expect("ax.result")["controls_table"], json!(token));
    *h.roi_mutated.borrow_mut() = true;
    let r3 = run_cmds(
        &mut brain,
        &mut c,
        json!([{
            "cmd_id": "c_000000000003",
            "line": "press #1",
            "mode": "drive",
            "frame_seq": seq1,
            "epoch": 1,
            "element": {"table": token, "n": 1}
        }]),
    );
    assert_eq!(r3[0]["error"], json!("stale_target"));
    assert!(h.visible_acted.borrow().is_empty());
    *h.roi_mutated.borrow_mut() = false;

    // 3. Valid `type #2 "StarDive"` dispatches natively and returns strict 2-key `insertion_verified`.
    brain.say("ax.query", json!({"query_id": "q_3", "controls_frame": seq1}));
    c.pump(T).unwrap();
    assert_eq!(brain.expect("ax.result")["controls_table"], json!(token));
    let r4 = run_cmds(
        &mut brain,
        &mut c,
        json!([{
            "cmd_id": "c_000000000004",
            "line": "type #2 \"StarDive\"",
            "mode": "drive",
            "frame_seq": seq1,
            "epoch": 2,
            "element": {"table": token, "n": 2}
        }]),
    );
    assert_eq!(r4[0]["ok"], json!(true));
    assert_eq!(
        r4[0]["observed"],
        json!({"via": "ax-value", "ax_result": "insertion_verified"})
    );
    assert!(h.posted.borrow().is_empty());
    assert_eq!(
        h.visible_acted.borrow().as_slice(),
        &[(token.to_string(), 2, AxAction::Insert("StarDive".into()), true)]
    );

    // 4. `ax_only: false` falls back to center click via FakeInput when native UIA action is unsupported.
    *h.visible_fallback.borrow_mut() = true;
    brain.say("ax.query", json!({"query_id": "q_4", "controls_frame": seq1}));
    c.pump(T).unwrap();
    assert_eq!(brain.expect("ax.result")["controls_table"], json!(token));
    let r5 = run_cmds(
        &mut brain,
        &mut c,
        json!([{
            "cmd_id": "c_000000000005",
            "line": "press #1",
            "mode": "drive",
            "frame_seq": seq1,
            "epoch": 3,
            "ax_only": false,
            "element": {"table": token, "n": 1}
        }]),
    );
    assert_eq!(r5[0]["ok"], json!(true));
    assert_eq!(r5[0]["observed"]["via"], json!("hid-events"));
    assert_eq!(r5[0]["observed"]["screen_x"], json!("140"));
    assert_eq!(r5[0]["observed"]["screen_y"], json!("215"));
    assert!(!h.posted.borrow().is_empty());

    // 4b. `type #2 "StarDive"` with `ax_only: false` and fallback clicks center + types via SendInput.
    h.posted.borrow_mut().clear();
    brain.say("ax.query", json!({"query_id": "q_4b", "controls_frame": seq1}));
    c.pump(T).unwrap();
    assert_eq!(brain.expect("ax.result")["controls_table"], json!(token));
    let r5b = run_cmds(
        &mut brain,
        &mut c,
        json!([{
            "cmd_id": "c_000000000055",
            "line": "type #2 \"StarDive\"",
            "mode": "drive",
            "frame_seq": seq1,
            "epoch": 3,
            "ax_only": false,
            "element": {"table": token, "n": 2}
        }]),
    );
    assert_eq!(r5b[0]["ok"], json!(true));
    assert_eq!(r5b[0]["observed"]["via"], json!("hid-events"));
    assert!(!h.posted.borrow().is_empty());

    // 5. Early `readonly_mode` veto on a `ui_` command consumes the single-use token,
    //    and held keys block `ui_` dispatch.
    *h.visible_fallback.borrow_mut() = false;
    brain.say("ax.query", json!({"query_id": "q_5", "controls_frame": seq1}));
    c.pump(T).unwrap();
    assert_eq!(brain.expect("ax.result")["controls_table"], json!(token));
    let r6 = run_cmds(
        &mut brain,
        &mut c,
        json!([{
            "cmd_id": "c_000000000006",
            "line": "press #1",
            "mode": "drive",
            "frame_seq": seq1,
            "epoch": 3,
            "readonly_mode": true,
            "element": {"table": token, "n": 1}
        }]),
    );
    assert_eq!(r6[0]["error"], json!("readonly_mode"));
    let r7 = run_cmds(
        &mut brain,
        &mut c,
        json!([{
            "cmd_id": "c_000000000007",
            "line": "press #1",
            "mode": "drive",
            "frame_seq": seq1,
            "epoch": 3,
            "element": {"table": token, "n": 1}
        }]),
    );
    assert_eq!(r7[0]["error"], json!("stale_target"));

    // 6. Wire-lowercase `role: "field"` maps to `Edit` for Gate 4:
    //    (a) non-Enter draft typing on "发送消息" succeeds without false-positive button veto;
    //    (b) `type #2 "hello\n"` on an outbound composer ("发送消息") triggers Gate 4 return-submit veto;
    //    (c) `type #2 "hello\n"` on a placeholder chat composer (help="发给 林清河", no "发送" title)
    //        also triggers Gate 4 return-submit veto even if `review_point` returns Empty.
    let mut composer_tbl = sample_visible_table(token);
    composer_tbl.elements[1].title = Some("发送消息".into());
    *h.visible_table.borrow_mut() = Some(composer_tbl.clone());
    *h.act_visible.borrow_mut() = Some(Ok(Some("ax-value")));
    brain.say("ax.query", json!({"query_id": "q_6a", "controls_frame": seq1}));
    c.pump(T).unwrap();
    assert_eq!(brain.expect("ax.result")["controls_table"], json!(token));
    let r8a = run_cmds(
        &mut brain,
        &mut c,
        json!([{
            "cmd_id": "c_000000000008a",
            "line": "type #2 \"hello\"",
            "mode": "drive",
            "frame_seq": seq1,
            "epoch": 3,
            "ax_only": false,
            "element": {"table": token, "n": 2}
        }]),
    );
    assert_eq!(r8a[0]["ok"], json!(true));
    assert_eq!(r8a[0]["observed"]["via"], json!("ax-value"));

    *h.visible_table.borrow_mut() = Some(composer_tbl);
    brain.say("ax.query", json!({"query_id": "q_6", "controls_frame": seq1}));
    c.pump(T).unwrap();
    assert_eq!(brain.expect("ax.result")["controls_table"], json!(token));
    let r8 = run_cmds(
        &mut brain,
        &mut c,
        json!([{
            "cmd_id": "c_000000000008",
            "line": "type #2 \"hello\\n\"",
            "mode": "drive",
            "frame_seq": seq1,
            "epoch": 3,
            "ax_only": false,
            "element": {"table": token, "n": 2}
        }]),
    );
    assert_eq!(r8[0]["ok"], json!(false));
    assert_eq!(r8[0]["error"], json!("local_ax_guard_cancelled"));
    assert_eq!(r8[0]["observed"], json!({"via": "none", "posted": "0"}));

    let mut placeholder_tbl = sample_visible_table(token);
    placeholder_tbl.elements[1].title = None;
    placeholder_tbl.elements[1].help = Some("发给 林清河".into());
    *h.visible_table.borrow_mut() = Some(placeholder_tbl);
    brain.say("ax.query", json!({"query_id": "q_6b", "controls_frame": seq1}));
    c.pump(T).unwrap();
    assert_eq!(brain.expect("ax.result")["controls_table"], json!(token));
    let r8b = run_cmds(
        &mut brain,
        &mut c,
        json!([{
            "cmd_id": "c_000000000008b",
            "line": "type #2 \"你好\\n\"",
            "mode": "drive",
            "frame_seq": seq1,
            "epoch": 3,
            "ax_only": false,
            "element": {"table": token, "n": 2}
        }]),
    );
    assert_eq!(r8b[0]["ok"], json!(false));
    assert_eq!(r8b[0]["error"], json!("local_ax_guard_cancelled"));
    assert_eq!(r8b[0]["observed"], json!({"via": "none", "posted": "0"}));

    // 7. `stop_capture()` clears any armed `visible_controls_token` so stale tokens fail closed.
    *h.visible_table.borrow_mut() = Some(sample_visible_table(token));
    brain.say("ax.query", json!({"query_id": "q_7", "controls_frame": seq1}));
    c.pump(T).unwrap();
    assert_eq!(brain.expect("ax.result")["controls_table"], json!(token));
    c.stop_capture();
    let r9 = run_cmds(
        &mut brain,
        &mut c,
        json!([{
            "cmd_id": "c_000000000009",
            "line": "press #1",
            "mode": "drive",
            "frame_seq": seq1,
            "epoch": 3,
            "element": {"table": token, "n": 1}
        }]),
    );
    assert_eq!(r9[0]["ok"], json!(false));
    assert_eq!(r9[0]["error"], json!("stale_target"));

    // 8. `reset_stopped_for_new_run()` / `sync_active_task(None)` clears stale non-user `active_user_task`
    //    so subsequent owner `seed_live` pre-task visible-control queries are not poisoned.
    brain.say(
        "task.updated",
        json!({"task_id": "mcp_task_1", "state": "running", "origin": "mcp"}),
    );
    c.pump(T).unwrap();
    brain.say("ax.query", json!({"query_id": "q_8_blocked", "controls_frame": seq1}));
    c.pump(T).unwrap();
    assert!(brain.expect("ax.result")["controls_table"].is_null());
    c.reset_stopped_for_new_run();
    let seq2 = grab_frame(&mut c, &mut brain);
    *h.visible_table.borrow_mut() = Some(sample_visible_table(token));
    brain.say("ax.query", json!({"query_id": "q_8_restored", "controls_frame": seq2}));
    c.pump(T).unwrap();
    assert_eq!(brain.expect("ax.result")["controls_table"], json!(token));
}

#[test]
fn drive_click_and_type_prefer_uia_and_fall_back_to_mouse_keyboard_after_gates() {
    let (mut c, mut brain, h, _) = start_session(true, true);
    let seq1 = grab_frame(&mut c, &mut brain);

    // 1. Layer 2 UIA-first `click`: native `ax-press` succeeds with zero mouse movement/events.
    *h.point_press.borrow_mut() = Some(Ok(Some("ax-press")));
    let r1 = run_cmds(
        &mut brain,
        &mut c,
        json!([{
            "cmd_id": "c_000000000010",
            "line": "click 140 215",
            "mode": "drive",
            "frame_seq": seq1,
            "epoch": 1
        }]),
    );
    assert_eq!(r1[0]["ok"], json!(true));
    assert_eq!(
        r1[0]["observed"],
        json!({"via": "ax-press", "screen_x": "140", "screen_y": "215"})
    );
    assert!(h.posted.borrow().is_empty());
    assert!(c.take_action_posted_at().is_some());

    // 2. Layer 2 R-ERR-05 fallback: `Ok(None)` (disabled/canvas/unsupported) falls back to mouse.
    *h.point_press.borrow_mut() = Some(Ok(None));
    let r2 = run_cmds(
        &mut brain,
        &mut c,
        json!([{
            "cmd_id": "c_000000000011",
            "line": "click 140 215",
            "mode": "drive",
            "frame_seq": seq1,
            "epoch": 1
        }]),
    );
    assert_eq!(r2[0]["ok"], json!(true));
    assert_eq!(
        r2[0]["observed"],
        json!({"via": "hid-events", "screen_x": "140", "screen_y": "215"})
    );
    assert!(!h.posted.borrow().is_empty());
    h.posted.borrow_mut().clear();

    // 3. Layer 2 UIA-first `type`: native `ax-value` returns strict 2-key `insertion_verified`,
    //    and `Ok(None)` falls back to keyboard events.
    *h.focused_insert.borrow_mut() = Some(Ok(Some("ax-value")));
    let r3 = run_cmds(
        &mut brain,
        &mut c,
        json!([{
            "cmd_id": "c_000000000012",
            "line": "type \"StarDive\"",
            "mode": "drive",
            "frame_seq": seq1,
            "epoch": 1
        }]),
    );
    assert_eq!(r3[0]["ok"], json!(true));
    assert_eq!(
        r3[0]["observed"],
        json!({"via": "ax-value", "ax_result": "insertion_verified"})
    );
    assert!(h.posted.borrow().is_empty());

    *h.focused_insert.borrow_mut() = Some(Ok(None));
    let r4 = run_cmds(
        &mut brain,
        &mut c,
        json!([{
            "cmd_id": "c_000000000013",
            "line": "type \"StarDive\"",
            "mode": "drive",
            "frame_seq": seq1,
            "epoch": 1
        }]),
    );
    assert_eq!(r4[0]["ok"], json!(true));
    assert_eq!(r4[0]["observed"], json!({"via": "hid-events"}));
    assert!(!h.posted.borrow().is_empty());
    h.posted.borrow_mut().clear();

    // 3b. Partial-delivery `insertion_unverified` failure reports `via: "ax-value"` (not `"ax-press"`).
    *h.focused_insert.borrow_mut() = Some(Err("insertion_unverified".into()));
    let r4_err = run_cmds(
        &mut brain,
        &mut c,
        json!([{
            "cmd_id": "c_000000000019",
            "line": "type \"StarDive\"",
            "mode": "drive",
            "frame_seq": seq1,
            "epoch": 1
        }]),
    );
    assert_eq!(r4_err[0]["ok"], json!(false));
    assert_eq!(r4_err[0]["error"], json!("insertion_unverified"));
    assert_eq!(r4_err[0]["observed"], json!({"via": "ax-value", "posted": "unknown"}));
    *h.focused_insert.borrow_mut() = None;

    // 4. Gate 4 Dialogue Consent (`confirm_handoff`) fires BEFORE `try_point_press`,
    //    and once approved with `confirm_token`, executes via `try_point_press`.
    h.point_press_calls.borrow_mut().clear();
    *h.point_press.borrow_mut() = Some(Ok(Some("ax-press")));
    *h.review_outcome.borrow_mut() = Some(AxReadOutcome::Resolved(AxTargetSnapshot {
        role: "Button".into(),
        title: "永久删除".into(),
        ..Default::default()
    }));
    let r5 = run_cmds(
        &mut brain,
        &mut c,
        json!([{
            "cmd_id": "c_000000000014",
            "line": "click 140 215",
            "mode": "drive",
            "frame_seq": seq1,
            "epoch": 2,
            "confirm_handoff": true
        }]),
    );
    assert_eq!(r5[0]["ok"], json!(false));
    assert_eq!(r5[0]["error"], json!("local_ax_guard_confirm"));
    assert_eq!(r5[0]["observed"]["via"], json!("none"));
    assert_eq!(r5[0]["observed"]["posted"], json!("0"));
    assert!(
        h.point_press_calls.borrow().is_empty(),
        "try_point_press must not run before Gate 4 confirmation"
    );
    let cfm_token = r5[0]["observed"]["confirm_token"].as_str().unwrap().to_string();

    let r6 = run_cmds(
        &mut brain,
        &mut c,
        json!([{
            "cmd_id": "c_000000000015",
            "line": "click 140 215",
            "mode": "drive",
            "frame_seq": seq1,
            "epoch": 2,
            "confirm_token": cfm_token
        }]),
    );
    assert_eq!(r6[0]["ok"], json!(true));
    assert_eq!(
        r6[0]["observed"],
        json!({"via": "ax-press", "screen_x": "140", "screen_y": "215"})
    );
    assert_eq!(h.point_press_calls.borrow().len(), 1);
    assert!(h.posted.borrow().is_empty());
}
