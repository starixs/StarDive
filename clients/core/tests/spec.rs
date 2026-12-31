//! The Rust protocol against protocol/freefall-protocol.v1.json: the same
//! events in each direction, client payloads with only spec keys and every
//! required key, and every brain example parses.

use std::collections::BTreeSet;
use std::path::PathBuf;

use freefall_client_core::media::HEADER_BYTES;
use freefall_client_core::privacy::{AxNode, CaptureScope, TargetBinding, element_table};
use freefall_client_core::protocol::*;
use serde_json::{Value, json};

fn spec() -> Value {
    let mut dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    loop {
        let p = dir.join("protocol/freefall-protocol.v1.json");
        if p.is_file() {
            return serde_json::from_str(&std::fs::read_to_string(p).unwrap()).unwrap();
        }
        assert!(dir.pop(), "protocol/freefall-protocol.v1.json not found");
    }
}

fn events(spec: &Value, direction: &str) -> BTreeSet<String> {
    spec["$defs"]
        .as_object()
        .unwrap()
        .values()
        .filter(|d| d["x-direction"] == direction)
        .flat_map(|d| d["x-events"].as_array().cloned().unwrap_or_default())
        .map(|e| e.as_str().unwrap().to_string())
        .collect()
}

fn keys_fit(spec: &Value, def: &str, payload: &impl serde::Serialize) {
    let v = serde_json::to_value(payload).unwrap();
    let schema = &spec["$defs"][def];
    let props: BTreeSet<&str> = schema["properties"]
        .as_object()
        .unwrap()
        .keys()
        .map(String::as_str)
        .collect();
    let keys: BTreeSet<&str> = v.as_object().unwrap().keys().map(String::as_str).collect();
    assert!(
        keys.is_subset(&props),
        "{def}: {:?} not in the spec",
        keys.difference(&props).collect::<Vec<_>>()
    );
    for r in schema["required"].as_array().into_iter().flatten() {
        assert!(keys.contains(r.as_str().unwrap()), "{def}: missing required {r}");
    }
}

#[test]
fn same_events_media_header_and_modes() {
    let s = spec();
    let c2b: BTreeSet<String> = CLIENT_TO_BRAIN.iter().map(|e| e.to_string()).collect();
    let b2c: BTreeSet<String> = BRAIN_TO_CLIENT.iter().map(|e| e.to_string()).collect();
    assert_eq!(c2b, events(&s, "client-to-brain"));
    assert_eq!(b2c, events(&s, "brain-to-client"));
    assert_eq!(s["x-media"]["header_bytes"], json!(HEADER_BYTES));
    assert_eq!(s["x-default-mode"], json!(Mode::default().as_str()));
    let modes: Vec<String> = [Mode::Drive, Mode::Background]
        .iter()
        .map(|m| m.as_str().into())
        .collect();
    assert_eq!(s["x-modes"], json!(modes));
    assert_eq!(s["x-endpoint"]["default_url"], json!(DEFAULT_BRAIN_URL));
    for cap in CAPABILITIES {
        assert!(s["x-capabilities"].as_array().unwrap().contains(&json!(cap)));
    }
}

#[test]
fn client_payloads_fit_the_spec() {
    let s = spec();
    let display = DisplayInfo {
        id: 1,
        width_pt: 1280.0,
        height_pt: 800.0,
        scale: 1.0,
        origin: [0.0, 0.0],
    };
    keys_fit(&s, "Display", &display);
    keys_fit(
        &s,
        "SessionCreate",
        &SessionCreate {
            client: "stardive-windows/0.1".into(),
            displays: vec![display],
            modes: vec![Mode::Background],
            mode: Mode::Background,
            input_backend: "uia".into(),
            capabilities: CAPABILITIES.iter().map(|c| c.to_string()).collect(),
            confirmations: Some(true),
            platform: Some("windows".into()),
            app_notes: None,
            owner_nonce: Some("0123456789abcdef".repeat(4)),
            owner_proof: Some("414478ee5e3b3849c5c20943ae231d5df63f434a806eda17eb925f534425b349".into()),
        },
    );
    let platforms: Vec<&str> = s["$defs"]["SessionCreate"]["properties"]["platform"]["enum"]
        .as_array()
        .unwrap()
        .iter()
        .map(|p| p.as_str().unwrap())
        .collect();
    assert_eq!(platforms, PLATFORMS);
    keys_fit(
        &s,
        "FrameMeta",
        &FrameMeta {
            seq: 1,
            width: 2,
            height: 3,
            display: 1,
            scale: 1.0,
            changed_rect: Some(vec![]),
            region: Some([0.0; 4]),
            captured: Some(0.5),
            mapping_floor: Some(1),
            tile_grid: Some("AAAA".into()),
            tile_diff_ratio: Some(0.03125),
            tile_rgb_diff_ratio: Some(0.046875),
            diff_tiles: Some(vec![[34, 142, 210, 14, 36]]),
            diff_tile_overflow: Some(false),
            crop_region: Some([121.0, 383.5, 589.5, 325.9]),
            inspect_id: std::num::NonZeroU32::new(21),
        },
    );
    keys_fit(&s, "CommandResults", &CommandResults { results: vec![] });
    keys_fit(
        &s,
        "CommandResult",
        &CommandResult {
            cmd_id: "c".into(),
            ok: false,
            at: 1.0,
            error: Some("stale_target".into()),
            observed: json!({"via": "none", "posted": "0"}),
        },
    );
    keys_fit(
        &s,
        "InputNack",
        &InputNack {
            scope: NackScope::Escape,
            cmd_ids: vec![],
            released: vec![],
        },
    );
    keys_fit(
        &s,
        "ConfirmReply",
        &ConfirmReply {
            confirm_id: "c".into(),
            approved: false,
        },
    );
    keys_fit(
        &s,
        "ClientState",
        &ClientState {
            held: vec![],
            frontmost_app: None,
            frontmost_bundle: None,
            pointer: Some(Point { x: 1.0, y: 2.0 }),
            ax_focus: None,
            frames_held: None,
            frames_held_since: None,
        },
    );
    keys_fit(
        &s,
        "ClientState",
        &ClientState {
            held: vec![],
            frontmost_app: None,
            frontmost_bundle: None,
            pointer: None,
            ax_focus: None,
            frames_held: None,
            frames_held_since: None,
        },
    );
    keys_fit(
        &s,
        "UIAction",
        &UiAction {
            surface_id: "countdown_1".into(),
            action: "timer_done".into(),
            epoch: Some(3),
            context: Some(serde_json::Map::new()),
        },
    );
    let me = TargetBinding { pid: 1, start_time: 2 };
    let node = AxNode {
        role: "button".into(),
        title: Some("Go".into()),
        enabled: false,
        owner: Some(me),
        rect: [1, 1, 4, 4],
        ..Default::default()
    };
    let (els, _) = element_table(&[node], me, [10, 10]);
    keys_fit(&s, "AXElement", &els[0]);
    let (els, _) = element_table(&dialog_tree(), me, [128, 96]);
    assert!(els.iter().any(|e| e.dialog.is_some()));
    for e in &els {
        keys_fit(&s, "AXElement", e);
    }
    keys_fit(
        &s,
        "AXResult",
        &AxResult {
            controls_table: None,
            directory_options: None,
            directory_status: None,
            directory_token: None,
            open_state: Some("foreground".into()),
            windows: vec![[0, 0, 10, 10]],
            query_id: "q".into(),
            app: None,
            elements: els,
            frame: Some([10, 10]),
        },
    );
    assert_eq!(serde_json::to_value(NackScope::UserInput).unwrap(), json!("user-input"));
    let _ = CaptureScope::FullScreen { display: 1 };
}

#[test]
fn every_brain_example_parses() {
    let s = spec();
    let mut parsed = 0;
    for (name, def) in s["$defs"].as_object().unwrap() {
        if def["x-direction"] != "brain-to-client" {
            continue;
        }
        for kind in def["x-events"].as_array().into_iter().flatten() {
            for example in def["examples"].as_array().into_iter().flatten() {
                let env = json!({"type": kind, "id": "e", "session": "s", "ts": 1.0, "data": example});
                BrainEvent::parse(&env.to_string()).unwrap_or_else(|e| panic!("{name} {kind}: {e}"));
                parsed += 1;
            }
        }
    }
    assert!(parsed >= 15);
    // Explicitly verify `frame.request` decodes into `BrainEvent::FrameRequest`
    // (not `BrainEvent::Other`), forward-compatibly ignores unknown optional
    // fields without dropping the session, and rejects missing `max_edge`.
    let req_env = json!({"type": "frame.request", "id": "e", "session": "s", "ts": 1.0, "data": {"max_edge": 2048}});
    assert_eq!(
        BrainEvent::parse(&req_env.to_string()).unwrap(),
        BrainEvent::FrameRequest(FrameRequest {
            max_edge: 2048,
            region: None,
            inspect_id: None,
            focus: None,
        })
    );
    let roi_env = json!({"type": "frame.request", "id": "e", "session": "s", "ts": 1.0, "data": {"max_edge": 1280, "region": [120, 380, 560, 340]}});
    assert_eq!(
        BrainEvent::parse(&roi_env.to_string()).unwrap(),
        BrainEvent::FrameRequest(FrameRequest {
            max_edge: 1280,
            region: Some([120, 380, 560, 340]),
            inspect_id: None,
            focus: None,
        })
    );
    let focused = json!({"type":"frame.request","data":{"max_edge":2048,"region":[0,0,500,500],"focus":[20,30]}});
    assert_eq!(
        BrainEvent::parse(&focused.to_string()).unwrap(),
        BrainEvent::FrameRequest(FrameRequest {
            max_edge: 2048,
            region: Some([0, 0, 500, 500]),
            inspect_id: None,
            focus: Some([20, 30]),
        })
    );
    let mut tagged = roi_env.clone();
    tagged["data"]["inspect_id"] = json!(21);
    let BrainEvent::FrameRequest(request) = BrainEvent::parse(&tagged.to_string()).unwrap() else {
        panic!()
    };
    assert_eq!(request.inspect_id.unwrap().get(), 21);
    for bad in [json!(0), json!(-1), json!(true), json!(null), json!(4294967296u64)] {
        tagged["data"]["inspect_id"] = bad;
        assert!(BrainEvent::parse(&tagged.to_string()).is_err());
    }
    let mut full = req_env.clone();
    full["data"]["inspect_id"] = json!(21);
    assert!(BrainEvent::parse(&full.to_string()).is_err());
    let fwd_env = json!({"type": "frame.request", "id": "e", "session": "s", "ts": 1.0, "data": {"max_edge": 2048, "reason": "small_text"}});
    assert_eq!(
        BrainEvent::parse(&fwd_env.to_string()).unwrap(),
        BrainEvent::FrameRequest(FrameRequest {
            max_edge: 2048,
            region: None,
            inspect_id: None,
            focus: None,
        })
    );
    let bad_env = json!({"type": "frame.request", "id": "e", "session": "s", "ts": 1.0, "data": {}});
    assert!(BrainEvent::parse(&bad_env.to_string()).is_err());
}

/// A window with a "Delete report?" dialog, as the Windows and Linux
/// mappings hand it to the core (owner pid 1, start time 2), in a 128x96
/// frame (the Python brain tests' screen).
fn dialog_tree() -> Vec<AxNode> {
    let me = TargetBinding { pid: 1, start_time: 2 };
    let node = |role: &str, title: &str, rect: [i64; 4], children: Vec<AxNode>| AxNode {
        role: role.into(),
        title: Some(title.into()),
        enabled: true,
        owner: Some(me),
        rect,
        children,
        ..Default::default()
    };
    let mut dialog = node(
        "window",
        "Delete report?",
        [20, 20, 90, 60],
        vec![
            node(
                "text",
                "Report 12 will be deleted. This cannot be undone.",
                [24, 28, 80, 8],
                vec![],
            ),
            node("button", "OK", [30, 60, 24, 8], vec![]),
            node("button", "Cancel", [60, 60, 24, 8], vec![]),
        ],
    );
    dialog.dialog = true;
    vec![node(
        "window",
        "Reports",
        [0, 0, 128, 96],
        vec![node("button", "New report", [2, 2, 30, 8], vec![]), dialog],
    )]
}

/// The element table the Windows and Linux clients send for `dialog_tree`
/// is the one the Python brain's tests feed the safety gate and routine
/// replay (tests/test_gate_rust_dialog.py): the two sides agree on the
/// `dialog` field.
#[test]
fn dialog_elements_match_the_shared_fixture() {
    let mut dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    dir.push("fixtures/dialog_elements.json");
    let me = TargetBinding { pid: 1, start_time: 2 };
    let (els, truncated) = element_table(&dialog_tree(), me, [128, 96]);
    let got = json!({ "frame": [128, 96], "truncated": truncated, "elements": els });
    let want: Value = serde_json::from_str(&std::fs::read_to_string(&dir).unwrap()).unwrap();
    assert_eq!(got, want, "regenerate {} from this test's output", dir.display());
}
