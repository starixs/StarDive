//! The brain side of the protocol against `protocol/freefall-protocol.v1.json`:
//! every client-to-brain example decodes through `ClientEvent::decode` (for
//! each of its events) and round-trips, each received type accepts an object
//! with every property of its schema (the types reject unknown fields, so a
//! missing field fails here), and the brain-to-client types do the same.

use std::path::PathBuf;

use freefall_protocol::brain::*;
use freefall_protocol::{BRAIN_TO_CLIENT, BrainEvent, CLIENT_TO_BRAIN};
use serde::Serialize;
use serde::de::DeserializeOwned;
use serde_json::{Map, Value, json};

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

fn strip_nulls(v: &Value) -> Value {
    match v {
        Value::Object(m) => Value::Object(
            m.iter()
                .filter(|(_, v)| !v.is_null())
                .map(|(k, v)| (k.clone(), strip_nulls(v)))
                .collect(),
        ),
        Value::Array(a) => Value::Array(a.iter().map(strip_nulls).collect()),
        other => other.clone(),
    }
}

/// Numbers compare by value: 1 and 1.0 are the same field value.
fn same(a: &Value, b: &Value) -> bool {
    match (a, b) {
        (Value::Number(x), Value::Number(y)) => x.as_f64() == y.as_f64(),
        (Value::Object(x), Value::Object(y)) => {
            x.len() == y.len() && x.iter().all(|(k, v)| y.get(k).is_some_and(|w| same(v, w)))
        }
        (Value::Array(x), Value::Array(y)) => x.len() == y.len() && x.iter().zip(y).all(|(v, w)| same(v, w)),
        _ => a == b,
    }
}

fn resolve<'a>(spec: &'a Value, schema: &'a Value) -> &'a Value {
    match schema.get("$ref").and_then(Value::as_str) {
        Some(r) => spec
            .pointer(r.strip_prefix('#').expect("local schema reference"))
            .unwrap_or_else(|| panic!("unresolved reference {r}")),
        None => schema,
    }
}

/// A value with every property of `schema` set: the first enum value, the
/// first non-null type, arrays at their minimum length (at least one item).
fn full(spec: &Value, schema: &Value) -> Value {
    let s = resolve(spec, schema);
    if let Some(value) = s.get("const") {
        return value.clone();
    }
    if let Some(e) = s.get("enum").and_then(Value::as_array) {
        return e[0].clone();
    }
    let ty = match &s["type"] {
        Value::String(t) => t.clone(),
        Value::Array(ts) => ts
            .iter()
            .filter_map(Value::as_str)
            .find(|t| *t != "null")
            .unwrap()
            .to_string(),
        _ if s.get("properties").is_some() => "object".into(),
        other => panic!("no type in {s} ({other})"),
    };
    match ty.as_str() {
        "string" if s["pattern"] == "^[0-9a-f]{32}$" => json!("a".repeat(32)),
        "string" => json!("x"),
        "integer" => json!(s.get("minimum").and_then(Value::as_i64).unwrap_or(0).max(1)),
        "number" => json!(1.0),
        "boolean" => json!(true),
        "array" => {
            let n = s.get("minItems").and_then(Value::as_u64).unwrap_or(1).max(1);
            Value::Array((0..n).map(|_| full(spec, &s["items"])).collect())
        }
        "object" => Value::Object(
            s.get("properties")
                .and_then(Value::as_object)
                .map(|p| p.iter().map(|(k, v)| (k.clone(), full(spec, v))).collect())
                .unwrap_or_default(),
        ),
        other => panic!("type {other}"),
    }
}

fn roundtrip<T: DeserializeOwned + Serialize>(def: &str, example: &Value) {
    let t: T = serde_json::from_value(example.clone()).unwrap_or_else(|e| panic!("{def} {example}: {e}"));
    let back = serde_json::to_value(&t).unwrap();
    assert!(
        same(&strip_nulls(&back), &strip_nulls(example)),
        "{def}: {example} came back as {back}"
    );
}

fn props(spec: &Value, def: &str) -> Vec<String> {
    spec["$defs"][def]["properties"]
        .as_object()
        .unwrap()
        .keys()
        .cloned()
        .collect()
}

/// Every property decodes, and what the type writes back is in the schema.
fn every_field<T: DeserializeOwned + Serialize>(spec: &Value, def: &str) {
    let obj = full(spec, &spec["$defs"][def]);
    let t: T = serde_json::from_value(obj.clone()).unwrap_or_else(|e| panic!("{def} with every field {obj}: {e}"));
    let back = serde_json::to_value(&t).unwrap();
    let keys: Vec<&String> = back.as_object().unwrap().keys().collect();
    let allowed = props(spec, def);
    for k in &keys {
        assert!(allowed.contains(k), "{def}: writes {k}, not in the spec");
    }
    assert_eq!(keys.len(), allowed.len(), "{def}: {keys:?} vs {allowed:?}");
}

fn check<T: DeserializeOwned + Serialize>(spec: &Value, def: &str) {
    for ex in spec["$defs"][def]["examples"].as_array().into_iter().flatten() {
        roundtrip::<T>(def, ex);
    }
    every_field::<T>(spec, def);
}

#[test]
fn every_client_example_decodes_for_each_of_its_events() {
    let s = spec();
    let mut seen = vec![];
    for (def, d) in s["$defs"].as_object().unwrap() {
        if d["x-direction"] != "client-to-brain" {
            continue;
        }
        for name in d["x-events"].as_array().into_iter().flatten() {
            let name = name.as_str().unwrap();
            seen.push(name.to_string());
            let examples = d["examples"].as_array().unwrap();
            assert!(!examples.is_empty(), "{def} has no example");
            for ex in examples {
                let e = ClientEvent::decode(name, ex.clone()).unwrap_or_else(|e| panic!("{def} as {name}: {e}"));
                assert_eq!(e.kind(), name);
            }
            // Every property at once, as one event — except when the schema's
            // own conditional `if/then` caps `maxProperties` at 1 (e.g.
            // `InputAudioEnd.transcribe_only`).
            let mut obj = full(&s, d);
            if d.pointer("/then/maxProperties").and_then(Value::as_u64) == Some(1)
                && let Some(req) = d.pointer("/if/required").and_then(Value::as_array)
            {
                assert!(
                    ClientEvent::decode(name, obj.clone()).is_err(),
                    "{def} as {name} with {obj} must fail maxProperties: 1"
                );
                if let Some(map) = obj.as_object_mut() {
                    for key in req.iter().filter_map(Value::as_str) {
                        map.remove(key);
                    }
                }
            }
            ClientEvent::decode(name, obj.clone()).unwrap_or_else(|e| panic!("{def} as {name} with {obj}: {e}"));
        }
    }
    seen.sort();
    let mut all: Vec<String> = CLIENT_TO_BRAIN.iter().map(|e| e.to_string()).collect();
    all.sort();
    assert_eq!(seen, all);
}

#[test]
fn client_payloads_round_trip_with_every_field() {
    let s = spec();
    check::<SessionCreate>(&s, "SessionCreate");
    check::<Display>(&s, "Display");
    check::<InputAudioEnd>(&s, "InputAudioEnd");
    check::<InputTextAppend>(&s, "InputTextAppend");
    check::<LiveStop>(&s, "LiveStop");
    check::<CommandResults>(&s, "CommandResults");
    check::<CommandResult>(&s, "CommandResult");
    check::<InputNack>(&s, "InputNack");
    check::<TaskAction>(&s, "TaskAction");
    check::<TaskStopRequest>(&s, "TaskStopRequest");
    check::<ConfirmReply>(&s, "ConfirmReply");
    check::<ClientState>(&s, "ClientState");
    check::<FrameMeta>(&s, "FrameMeta");
    check::<LiveStart>(&s, "LiveStart");
    check::<AxElement>(&s, "AXElement");
    check::<AxResult>(&s, "AXResult");
    check::<MemorySet>(&s, "MemorySet");
    check::<RoutinesSet>(&s, "RoutinesSet");
    check::<RoutinePlan>(&s, "RoutinePlan");
    check::<RoutineStep>(&s, "RoutineStep");
    check::<AnswerInsert>(&s, "AnswerInsert");
    check::<DrawEvent>(&s, "DrawEvent");
    check::<UiAction>(&s, "UIAction");
}

#[test]
fn brain_payloads_round_trip_with_every_field() {
    let s = spec();
    check::<SafetyEvent>(&s, "SafetyEvent");
    check::<TaskStopTarget>(&s, "TaskStopTarget");
    check::<ClockReport>(&s, "ClockReport");
    check::<InkDraw>(&s, "InkDraw");
    check::<LiveState>(&s, "LiveState");
    check::<LiveTranscript>(&s, "LiveTranscript");
    check::<LiveActivity>(&s, "LiveActivity");
    check::<UiSurface>(&s, "UISurface");
    check::<UiSurfaceClose>(&s, "UISurfaceClose");
}

#[test]
fn speech_fallback_correlation_is_optional() {
    check::<freefall_protocol::ErrorEvent>(&spec(), "Error");
    check::<freefall_protocol::LabelUpdated>(&spec(), "LabelUpdated");
    let created = r#"{"type":"session.created","data":{"session":"s","brain":"fixture","speech_fallback_id":true}}"#;
    assert!(
        matches!(BrainEvent::parse(created), Ok(BrainEvent::SessionCreated(v)) if v.speech_fallback_id == Some(true))
    );
    let old = r#"{"type":"error","data":{"code":"audio","message":"fixture","speech_fallback":true}}"#;
    assert!(matches!(
        BrainEvent::parse(old),
        Ok(BrainEvent::Error(e))
            if e.audio_end_id.is_none()
                && e.terminal.is_none()
                && e.task_id.is_none()
                && e.category.is_none()
    ));
    let structured_int = r#"{"type":"error","data":{"code":"task","message":"stopped","terminal":true,"task_id":7,"category":"network"}}"#;
    assert!(matches!(
        BrainEvent::parse(structured_int),
        Ok(BrainEvent::Error(e))
            if e.terminal == Some(true)
                && e.task_id == Some(TaskId::Int(7))
                && e.category.as_deref() == Some("network")
    ));
    let structured_str = r#"{"type":"error","data":{"code":"step_failed","message":"retrying","terminal":false,"task_id":"7","category":"task"}}"#;
    assert!(matches!(
        BrainEvent::parse(structured_str),
        Ok(BrainEvent::Error(e))
            if e.terminal == Some(false)
                && e.task_id == Some(TaskId::Str("7".into()))
                && e.category.as_deref() == Some("task")
    ));
    let live_err = r#"{"type":"live.state","data":{"on":false,"error":"out of credits","error_code":"insufficient_credits","error_category":"credits"}}"#;
    assert!(matches!(
        BrainEvent::parse(live_err),
        Ok(BrainEvent::LiveState(st))
            if st.error_code.as_deref() == Some("insufficient_credits")
                && st.error_category.as_deref() == Some("credits")
    ));
}

#[test]
fn client_envelope_must_be_an_object() {
    assert!(Incoming::parse(r#"  {"type":"live.stop","data":{}}"#).is_ok());
    assert!(Incoming::parse(r#"  ["live.stop",null,null,0,{}]"#).is_err());
}

#[test]
fn brain_envelope_must_be_an_object() {
    assert!(BrainEvent::parse(r#" {"type":"computer.label.updated","data":{"label":"Ready"}}"#).is_ok());
    assert!(BrainEvent::parse(r#" ["computer.label.updated",null,null,0,{"label":"Ready"}]"#).is_err());
}

#[test]
fn unknown_fields_and_wrong_directions_are_refused() {
    let bad = ClientEvent::decode(
        "confirm.reply",
        json!({"confirm_id": "1", "approved": true, "extra": 1}),
    );
    assert!(bad.is_err());
    assert!(ClientEvent::decode("say", json!({"text": "hi"})).is_err());
    assert!(ClientEvent::decode("no.such.event", json!({})).is_err());
    assert!(ClientEvent::decode("live.stop", json!({"x": 1})).is_err());
    // Single-screen-only protocol constraints: removed event and removed fields fail decoding.
    assert!(ClientEvent::decode("ax.elements", json!({"table": "t1", "frame_seq": 1, "frame": [10, 10]})).is_err());
    assert!(
        ClientEvent::decode(
            "session.create",
            json!({"mode": "drive", "modes": ["drive"], "capture": "app"})
        )
        .is_err()
    );
    assert!(
        ClientEvent::decode(
            "session.create",
            json!({"mode": "drive", "modes": ["drive"], "target_app": "Notes"})
        )
        .is_err()
    );
    let off_display_state = ClientEvent::decode("client.state", json!({"held": [], "frontmost_app": null})).unwrap();
    assert!(matches!(off_display_state, ClientEvent::ClientState(st) if st.pointer.is_none()));
    let null_ptr_state = ClientEvent::decode("client.state", json!({"held": [], "pointer": null})).unwrap();
    assert!(matches!(null_ptr_state, ClientEvent::ClientState(st) if st.pointer.is_none()));
    let task = ClientEvent::decode("task.finish", json!({"task_id": "7"})).unwrap();
    assert_eq!(
        task,
        ClientEvent::TaskFinish(TaskAction {
            task_id: TaskId::Str("7".into())
        })
    );
}

#[test]
fn brain_event_data_must_be_an_object() {
    let label = r#"{"type":"computer.label.updated","data":{"label":"Listening"}}"#;
    assert!(matches!(BrainEvent::parse(label), Ok(BrainEvent::Label(v)) if v.label == "Listening"));
    assert!(BrainEvent::parse(r#"{"type":"computer.label.updated","data":["Listening"]}"#).is_err());
}

#[test]
fn other_brain_events_still_require_object_data() {
    assert!(matches!(
        BrainEvent::parse(r#"{"type":"clock.report","data":{"cmd_id":"0001"}}"#).unwrap(),
        BrainEvent::ClockReport(r) if r.cmd_id == "0001"
    ));
    assert!(BrainEvent::parse(r#"{"type":"clock.report","data":[]}"#).is_err());
}

#[test]
fn an_unknown_event_keeps_its_diagnostic_even_with_array_data() {
    let text = r#"{"type":"future.event","data":[]}"#;
    assert_eq!(BrainEvent::parse(text).unwrap_err(), "unknown event future.event");
    assert_eq!(Incoming::parse(text).unwrap_err(), "not a client event: future.event");
}

#[test]
fn client_event_data_must_be_an_object() {
    assert_eq!(
        ClientEvent::decode("live.stop", json!({})).unwrap(),
        ClientEvent::LiveStop(LiveStop { keep_task: None })
    );
    assert_eq!(
        ClientEvent::decode("live.stop", json!({"keep_task": true})).unwrap(),
        ClientEvent::LiveStop(LiveStop { keep_task: Some(true) })
    );
    assert!(ClientEvent::decode("live.stop", json!([])).is_err());

    let frame = Incoming::parse(r#"{"type":"media.frame.meta","data":{"seq":1}}"#).unwrap();
    assert!(matches!(frame.event, ClientEvent::FrameMeta(meta) if meta.seq == 1));
    assert!(Incoming::parse(r#"{"type":"media.frame.meta","data":[1]}"#).is_err());
}

#[test]
fn frames_parse_and_encode() {
    let text = r#"{"type":"input.text.append","id":"evt_1","session":null,"ts":1.5,"data":{"text":"hi"}}"#;
    let inc = Incoming::parse(text).unwrap();
    assert_eq!(inc.id.as_deref(), Some("evt_1"));
    assert_eq!(inc.ts, 1.5);
    assert!(matches!(inc.event, ClientEvent::InputTextAppend(ref t) if t.text == "hi"));
    assert!(Incoming::parse(r#"{"type":"say","data":{"text":"x"}}"#).is_err());

    let out = encode_brain(
        "computer.safety.finished",
        "evt_2",
        "s1",
        2.0,
        &SafetyEvent {
            cmd_id: "0001".into(),
            risk: Some(0.1),
            outcome: Some(SafetyOutcome::Allow),
            reason: None,
            target: None,
            frame_seq: None,
            withdrawn: None,
        },
    )
    .unwrap();
    let v: Value = serde_json::from_str(&out).unwrap();
    let mut want = Map::new();
    want.insert("cmd_id".into(), json!("0001"));
    want.insert("risk".into(), json!(0.1));
    want.insert("outcome".into(), json!("allow"));
    assert_eq!(v["data"], Value::Object(want));
    assert_eq!(v["session"], "s1");
    for kind in BRAIN_TO_CLIENT {
        assert!(encode_brain(kind, "i", "s", 0.0, &json!({})).is_ok());
    }
    assert!(encode_brain("session.create", "i", "s", 0.0, &json!({})).is_err());
}

#[test]
fn single_screen_protocol_decode_constraints() {
    let d1 = json!({"id": 1, "width_pt": 1920.0, "height_pt": 1080.0, "scale": 1.0, "origin": [0.0, 0.0]});
    let d2 = json!({"id": 2, "width_pt": 1920.0, "height_pt": 1080.0, "scale": 1.0, "origin": [1920.0, 0.0]});
    assert!(
        ClientEvent::decode(
            "session.create",
            json!({"mode": "drive", "modes": ["drive"], "displays": [d1.clone()]})
        )
        .is_ok()
    );
    assert!(
        ClientEvent::decode(
            "session.create",
            json!({"mode": "drive", "modes": ["drive"], "displays": [d1, d2]})
        )
        .is_err()
    );
    for forbidden in [
        "live.shared-displays",
        "screen.segments.v1",
        "ax.elements",
        "input.single_window",
        "input.private_click",
        "input.bound_type",
    ] {
        assert!(
            ClientEvent::decode(
                "session.create",
                json!({"mode": "drive", "modes": ["drive"], "capabilities": [forbidden]})
            )
            .is_err(),
            "forbidden capability {forbidden} must be rejected"
        );
    }
    assert!(
        ClientEvent::decode(
            "client.state",
            json!({"held": [], "frontmost_app": null, "pointer": null, "ax_focus": null})
        )
        .is_ok()
    );
    // InputAudioEnd `if required: ["transcribe_only"] then maxProperties: 1` enforcement.
    assert!(ClientEvent::decode("input.audio.end", json!({"transcribe_only": "sensevoice:small"})).is_ok());
    for extra in [
        json!({"transcribe_only": "sensevoice:small", "pointer": {"x": 100.0, "y": 200.0}}),
        json!({"transcribe_only": "sensevoice:small", "pointer": null}),
        json!({"transcribe_only": "sensevoice:small", "discard": true}),
    ] {
        assert!(
            ClientEvent::decode("input.audio.end", extra.clone()).is_err(),
            "transcribe_only with extra properties must be rejected: {extra}"
        );
    }
}

#[test]
fn tagged_frame_metadata_is_only_for_crops() {
    let decode = |v| ClientEvent::decode("media.frame.meta", v);
    assert!(decode(json!({"seq": 7, "inspect_id": 1})).is_err());
    for invalid in [json!(null), json!(0), json!(-1), json!(true), json!(4294967296u64)] {
        assert!(decode(json!({"seq": 7, "inspect_id": invalid, "crop_region":[10,10,100,100]})).is_err());
    }
}

#[test]
fn client_types_match_mac_protocol_parity() {
    let s = spec();
    // Client-side ClientState supports full macOS parity fields and round-trips through brain::ClientState.
    let state = freefall_protocol::ClientState {
        held: vec!["shift".into()],
        frontmost_app: Some("Notepad".into()),
        frontmost_bundle: Some("notepad.exe".into()),
        pointer: Some(freefall_protocol::Point { x: 420.0, y: 315.0 }),
        ax_focus: Some(freefall_protocol::AxFocus {
            role: "button".into(),
            title: "Send".into(),
            context: Some("Chat".into()),
            after_cmd: Some("c1".into()),
        }),
        frames_held: Some("password".into()),
        frames_held_since: Some(12.5),
    };
    let encoded_state = serde_json::to_value(&state).unwrap();
    let decoded_brain_state: ClientState = serde_json::from_value(encoded_state.clone()).unwrap();
    assert_eq!(decoded_brain_state.frontmost_bundle.as_deref(), Some("notepad.exe"));
    assert_eq!(decoded_brain_state.frames_held.as_deref(), Some("password"));
    assert_eq!(decoded_brain_state.ax_focus.as_ref().unwrap().title, "Send");

    // Client-side AxElement supports help, ancestor, and layer matching brain::AxElement.
    let el = freefall_protocol::AxElement {
        role: "button".into(),
        title: Some("OK".into()),
        help: Some("Confirm deletion".into()),
        ancestor: Some("Toolbar".into()),
        layer: Some("dialog".into()),
        x: 10,
        y: 20,
        w: 80,
        h: 30,
        ..Default::default()
    };
    let encoded_el = serde_json::to_value(&el).unwrap();
    let decoded_brain_el: AxElement = serde_json::from_value(encoded_el).unwrap();
    assert_eq!(decoded_brain_el.help.as_deref(), Some("Confirm deletion"));
    assert_eq!(decoded_brain_el.ancestor.as_deref(), Some("Toolbar"));
    assert_eq!(decoded_brain_el.layer.as_deref(), Some("dialog"));

    // Client-side TaskUpdated parses notes (list or single string), needs_input, routine (object or string).
    let task_ev = BrainEvent::parse(
        r#"{"type":"task.updated","data":{"task_id":"t1","state":"done","title":"Check","origin":"user","notes":["step 1"],"needs_input":true,"routine":"daily"}}"#,
    )
    .unwrap();
    match task_ev {
        BrainEvent::TaskUpdated(t) => {
            assert_eq!(t.needs_input, Some(true));
            assert_eq!(t.notes, Some(vec!["step 1".to_string()]));
            assert_eq!(t.routine, Some(freefall_protocol::TaskRoutine::Name("daily".into())));
        }
        other => panic!("expected TaskUpdated, got {other:?}"),
    }
    let task_plan_ev = BrainEvent::parse(
        r#"{"type":"task.updated","data":{"task_id":42,"state":"done","title":"Mail","notes":"single note","routine":{"request":"open mail","target":"Mail","steps":[{"action":"press","role":"button","label":"Send"}]}}}"#,
    )
    .unwrap();
    match task_plan_ev {
        BrainEvent::TaskUpdated(t) => {
            assert_eq!(t.notes, Some(vec!["single note".to_string()]));
            assert!(matches!(
                t.routine,
                Some(freefall_protocol::TaskRoutine::Plan(ref p)) if p.target == "Mail" && p.steps.len() == 1
            ));
        }
        other => panic!("expected TaskUpdated with RoutinePlan, got {other:?}"),
    }

    // BrainEvent decodes safety started/finished and clock.report instead of Other.
    let started = BrainEvent::parse(
        r#"{"type":"computer.safety.started","data":{"cmd_id":"c1","target":{"x":100.0,"y":200.0,"display":1},"frame_seq":4}}"#,
    )
    .unwrap();
    assert!(matches!(started, BrainEvent::SafetyStarted(ev) if ev.cmd_id == "c1" && ev.frame_seq == Some(4)));

    let finished = BrainEvent::parse(
        r#"{"type":"computer.safety.finished","data":{"cmd_id":"c1","risk":0.1,"outcome":"allow","withdrawn":false}}"#,
    )
    .unwrap();
    assert!(matches!(
        finished,
        BrainEvent::SafetyFinished(ev) if ev.cmd_id == "c1" && ev.outcome.as_deref() == Some("allow")
    ));

    let clock = BrainEvent::parse(r#"{"type":"clock.report","data":{"cmd_id":"c1","obs":12.0,"net":34.0,"inf":56.0}}"#)
        .unwrap();
    assert!(matches!(clock, BrainEvent::ClockReport(r) if r.cmd_id == "c1" && r.obs == Some(12.0)));

    // OBSERVED_VIA stays aligned 1:1 with protocol/freefall-protocol.v1.json x-observed-via.
    let spec_vias: Vec<&str> = s["x-observed-via"]
        .as_array()
        .unwrap()
        .iter()
        .filter_map(Value::as_str)
        .collect();
    assert_eq!(OBSERVED_VIA, spec_vias.as_slice());

    // ClientEvent::decode enforces tightened CommandResult schema constraints.
    assert!(
        ClientEvent::decode(
            "computer.command.results",
            json!({"results": [{"cmd_id": "c1", "ok": true, "at": 1.0, "observed": {"via": "workspace", "open": "app", "opened_app": "Notepad"}}]})
        )
        .is_ok()
    );
    assert!(
        ClientEvent::decode(
            "computer.command.results",
            json!({"results": [{"cmd_id": "c2", "ok": false, "at": 1.0, "error": "stale_target", "observed": {"via": "none", "posted": "0"}}]})
        )
        .is_ok()
    );
    assert!(
        ClientEvent::decode(
            "computer.command.results",
            json!({"results": [{"cmd_id": "c3", "ok": false, "at": 1.0, "error": "stale_target", "observed": {"via": "none"}}]})
        )
        .is_ok()
    );
    // Reject missing observed, legacy windows-app via, or via=none with non-"0" posted.
    for bad in [
        json!({"results": [{"cmd_id": "b1", "ok": true, "at": 1.0}]}),
        json!({"results": [{"cmd_id": "b2", "ok": true, "at": 1.0, "observed": {"via": "windows-app"}}]}),
        json!({"results": [{"cmd_id": "b3", "ok": false, "at": 1.0, "observed": {"via": "none", "posted": "1"}}]}),
        json!({"results": [{"cmd_id": "b4", "ok": false, "at": 1.0, "observed": {"via": "none", "posted": "unknown"}}]}),
        json!({"results": [{"cmd_id": "b5", "ok": false, "at": 1.0, "observed": {"via": "none", "posted": 0}}]}),
        json!({"results": [{"cmd_id": "b6", "ok": false, "at": 1.0, "observed": {"via": "none", "posted": null}}]}),
    ] {
        assert!(
            ClientEvent::decode("computer.command.results", bad.clone()).is_err(),
            "expected decode rejection for {bad}"
        );
    }
}

#[test]
fn typed_stop_wire_is_directional_strict_and_redacted() {
    let contract = spec();
    let token = contract["$defs"]["TaskStopRequest"]["examples"][0]["stop_ref"]
        .as_str()
        .unwrap();
    let request = |data: Value| ClientEvent::decode("task.stop_request", data);
    let target = |data: Value| BrainEvent::parse(&json!({"type":"task.stop_target","data":data}).to_string());
    let no_id = json!({"stop_ref":token});
    let decoded = request(no_id.clone()).unwrap();
    assert_eq!(decoded.kind(), "task.stop_request");
    assert!(!format!("{decoded:?}").contains(token));
    for data in [no_id.clone(), json!({"stop_ref":token,"task_id":i64::MAX})] {
        let event = target(data.clone()).unwrap();
        assert!(!format!("{event:?}").contains(token));
        let BrainEvent::TaskStopTarget(t) = event else {
            panic!("target payload expected")
        };
        assert_eq!(serde_json::to_value(t).unwrap(), data);
    }
    assert!(ClientEvent::decode("task.stop_target", no_id).is_err());
    assert!(BrainEvent::parse(&json!({"type":"task.stop_request","data":{"stop_ref":token}}).to_string()).is_err());
    assert!(request(json!({"stop_ref":token,"task_id":7})).is_err());
    for data in [
        json!({}),
        json!([token]),
        json!({"stop_ref":null}),
        json!({"stop_ref":"a".repeat(31)}),
        json!({"stop_ref":"0".repeat(33)}),
        json!({"stop_ref":"g".repeat(32)}),
        json!({"stop_ref":"A".repeat(32)}),
        json!({"stop_ref":"０".repeat(32)}),
        json!({"stop_ref":token,"extra":true}),
    ] {
        assert!(!request(data.clone()).unwrap_err().contains(token));
        assert!(!target(data).unwrap_err().contains(token));
    }
    for id in [
        json!(null),
        json!(0),
        json!(-1),
        json!("1"),
        json!(true),
        json!(1.0),
        json!(u64::MAX),
    ] {
        assert!(target(json!({"stop_ref":token,"task_id":id})).is_err());
    }
}
