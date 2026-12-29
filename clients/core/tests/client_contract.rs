//! Cross-platform Brain<->Client contract verification against `protocol/client-contract/`.
//!
//! Consumes `gate1_cases.json`, `arbiter_cases.json`, `keys_cases.json`, `error_codes.json`,
//! `platform_params.json`, and `pending_rust.json` using only `freefall_client_core` public
//! exports. Enforces the same bidirectional differential invariant as `freefall-gate`:
//! unlisted divergences fail immediately, and listed `pending_rust.json` entries MUST still
//! diverge (failing once fixed so stale entries are promptly removed).

use std::collections::{BTreeMap, BTreeSet};
use std::path::PathBuf;
use std::time::Duration;

use freefall_client_core::fakes;
use freefall_client_core::final_gate::{ActionReviewContext, FinalReviewGate, FinalReviewStats, FinalReviewVerdict};
use freefall_client_core::lines::{self, Line};
use freefall_client_core::plan;
use freefall_client_core::protocol::{Envelope, Mode, ev};
use freefall_client_core::safety::{Decision, EVENT_TAG, InputArbiter, PointerTolerance, UserEvent, UserEventKind};
use freefall_client_core::transport::{Incoming, MemTransport, Transport, mem_pair};
use freefall_client_core::{Client, ClientConfig};
use serde::Deserialize;
use serde_json::{Value, json};

#[derive(Deserialize)]
struct PendingFile {
    schema: u32,
    about: Vec<String>,
    cases: Vec<PendingEntry>,
}

#[derive(Deserialize)]
struct PendingEntry {
    suite: String,
    id: String,
    rule: String,
    reason: String,
}

#[derive(Deserialize)]
struct Gate1File {
    schema: u32,
    description: String,
    cases: Vec<Gate1Case>,
}

#[derive(Deserialize)]
struct Gate1Case {
    id: String,
    rule: String,
    cooldown_s: f64,
    steps: Vec<Gate1Step>,
    expect_stats: Gate1ExpectedStats,
}

#[derive(Deserialize)]
struct Gate1Step {
    op: String,
    ts: Option<f64>,
    advance_epoch: Option<bool>,
    physical_takeover: Option<bool>,
    cooldown_s: Option<f64>,
    frame_ts: Option<f64>,
    captured_ts: Option<f64>,
    epoch: Option<u64>,
    record_epoch: Option<bool>,
    now_ts: Option<f64>,
    readonly_mode: Option<bool>,
    is_mutating: Option<bool>,
    target_valid: Option<bool>,
    target_refusal_error: Option<String>,
    surface_mutated: Option<bool>,
    high_risk_error: Option<String>,
    wait_ms: Option<u64>,
    elapsed_credit_ms: Option<f64>,
    expect: Option<Gate1ExpectedVerdict>,
    expect_epoch_floor: Option<u64>,
    expect_state: Option<Gate1ExpectedState>,
}

#[derive(Deserialize)]
struct Gate1ExpectedVerdict {
    verdict: String,
    gate: Option<String>,
    error: Option<String>,
    detail: Option<String>,
    remaining_wait_ms: Option<u64>,
}

#[derive(Deserialize)]
struct Gate1CooldownCheck {
    ts: f64,
    expected: bool,
}

#[derive(Deserialize)]
struct Gate1ExpectedState {
    min_accepted_epoch: Option<u64>,
    last_interrupt_ts: Option<f64>,
    has_observed_epoch: Option<bool>,
    in_cooldown_at: Option<Gate1CooldownCheck>,
}

#[derive(Deserialize, Debug, PartialEq, Eq)]
struct Gate1ExpectedStats {
    total_actions_evaluated: u64,
    actions_allowed: u64,
    vetoed_gate1_temporal_epoch: u64,
    vetoed_gate2_readonly_or_target: u64,
    vetoed_gate3_surface_mutation: u64,
    vetoed_gate4_high_risk: u64,
    annotations_evaluated: u64,
    annotations_vetoed: u64,
    wait_credits_applied: u64,
    interrupts_recorded: u64,
}

impl From<FinalReviewStats> for Gate1ExpectedStats {
    fn from(s: FinalReviewStats) -> Self {
        Self {
            total_actions_evaluated: s.total_actions_evaluated,
            actions_allowed: s.actions_allowed,
            vetoed_gate1_temporal_epoch: s.vetoed_gate1_temporal_epoch,
            vetoed_gate2_readonly_or_target: s.vetoed_gate2_readonly_or_target,
            vetoed_gate3_surface_mutation: s.vetoed_gate3_surface_mutation,
            vetoed_gate4_high_risk: s.vetoed_gate4_high_risk,
            annotations_evaluated: s.annotations_evaluated,
            annotations_vetoed: s.annotations_vetoed,
            wait_credits_applied: s.wait_credits_applied,
            interrupts_recorded: s.interrupts_recorded,
        }
    }
}

#[derive(Deserialize)]
struct ArbiterFile {
    schema: u32,
    description: String,
    cases: Vec<ArbiterCase>,
}

#[derive(Deserialize)]
struct ArbiterCase {
    id: String,
    rule: String,
    tolerance: String,
    events: Vec<ArbiterEvent>,
    expect_decisions: Vec<String>,
    expect_stopped: bool,
}

#[derive(Deserialize)]
struct ArbiterEvent {
    kind: String,
    t: f64,
    x: Option<i32>,
    y: Option<i32>,
    busy: bool,
    ours: bool,
}

#[derive(Deserialize)]
struct KeysFile {
    schema: u32,
    description: String,
    cases: Vec<KeysCase>,
}

#[derive(Deserialize)]
struct KeysCase {
    id: String,
    rule: String,
    kind: String,
    input: String,
    expect_key: Option<String>,
    expect_combo: Option<Vec<String>>,
}

#[derive(Deserialize)]
struct ErrorCodesFile {
    schema: u32,
    description: String,
    codes: Vec<ErrorCodeEntry>,
    rust_client_probes: Vec<RustClientProbe>,
}

#[derive(Deserialize)]
struct ErrorCodeEntry {
    code: String,
    origin: String,
    delivery: String,
    in_seed_trace_errors: bool,
    in_protocol_x_client_errors: bool,
    requires_confirm_token: bool,
    summary: String,
}

#[derive(Deserialize)]
struct RustClientProbe {
    id: String,
    rule: String,
    capture_initial_frame: bool,
    setup_cmd: Option<Value>,
    cmd: Value,
    expect: ExpectedReceipt,
}

#[derive(Deserialize)]
struct ExpectedReceipt {
    ok: bool,
    code: Option<String>,
    via: Option<String>,
    posted: Option<String>,
}

#[derive(Deserialize)]
struct PlatformParamsFile {
    schema: u32,
    description: String,
    shared_invariants: SharedInvariants,
}

#[derive(Deserialize)]
struct SharedInvariants {
    max_type_chars: usize,
    max_wait_ms: u64,
    max_open_chars: usize,
    scroll_px_per_line: i64,
    lines_per_notch: i64,
    roi_patch_radius_px: u32,
}

struct PendingTracker {
    entries: BTreeMap<(String, String), PendingEntry>,
    seen: BTreeSet<(String, String)>,
    unlisted_divergences: Vec<String>,
    stale_pending: Vec<String>,
}

impl PendingTracker {
    fn new(pending: PendingFile, allowed_suites: &[&str]) -> Self {
        assert_eq!(pending.schema, 1);
        assert!(!pending.about.is_empty());
        let allowed: BTreeSet<&str> = allowed_suites.iter().copied().collect();
        let mut entries = BTreeMap::new();
        for entry in pending.cases {
            assert!(
                allowed.contains(entry.suite.as_str()),
                "unknown suite in pending_rust.json: {}",
                entry.suite
            );
            assert!(!entry.rule.is_empty() && !entry.reason.is_empty());
            let key = (entry.suite.clone(), entry.id.clone());
            assert!(
                entries.insert(key.clone(), entry).is_none(),
                "duplicate pending_rust.json entry: {key:?}"
            );
        }
        Self {
            entries,
            seen: BTreeSet::new(),
            unlisted_divergences: Vec::new(),
            stale_pending: Vec::new(),
        }
    }

    fn record(&mut self, suite: &str, id: &str, mismatch: Option<String>) {
        let key = (suite.to_string(), id.to_string());
        self.seen.insert(key.clone());
        if self.entries.contains_key(&key) {
            if mismatch.is_none() {
                self.stale_pending.push(format!(
                    "{suite}::{id} now matches contract; remove it from pending_rust.json"
                ));
            }
        } else if let Some(why) = mismatch {
            self.unlisted_divergences.push(format!("{suite}::{id}: {why}"));
        }
    }

    fn unknown_keys(&self) -> Vec<(String, String)> {
        self.entries
            .keys()
            .filter(|k| !self.seen.contains(*k))
            .cloned()
            .collect()
    }
}

fn repo_root() -> PathBuf {
    let mut dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    loop {
        if dir.join("protocol/freefall-protocol.v1.json").is_file() {
            return dir;
        }
        assert!(dir.pop(), "repo root containing protocol/ not found");
    }
}

fn load_contract_json<T: for<'de> Deserialize<'de>>(filename: &str) -> T {
    let path = repo_root().join("protocol/client-contract").join(filename);
    let raw = std::fs::read_to_string(&path).unwrap_or_else(|e| panic!("failed to read {}: {e}", path.display()));
    serde_json::from_str(&raw).unwrap_or_else(|e| panic!("invalid json in {}: {e}", path.display()))
}

fn compare_verdict(actual: &FinalReviewVerdict, expected: &Gate1ExpectedVerdict) -> Option<String> {
    match (actual, expected.verdict.as_str()) {
        (FinalReviewVerdict::Allow { remaining_wait_ms }, "allow") => {
            if *remaining_wait_ms != expected.remaining_wait_ms {
                return Some(format!(
                    "expected remaining_wait_ms={:?}, got {:?}",
                    expected.remaining_wait_ms, remaining_wait_ms
                ));
            }
            None
        }
        (FinalReviewVerdict::Veto { gate, error, detail }, "veto") => {
            if let Some(exp_gate) = expected.gate.as_deref()
                && gate.as_str() != exp_gate
            {
                return Some(format!("expected gate {exp_gate}, got {}", gate.as_str()));
            }
            if let Some(exp_err) = expected.error.as_deref()
                && error != exp_err
            {
                return Some(format!("expected error {exp_err}, got {error}"));
            }
            if let Some(exp_detail) = expected.detail.as_deref()
                && *detail != exp_detail
            {
                return Some(format!("expected detail {exp_detail}, got {detail}"));
            }
            None
        }
        _ => Some(format!("expected verdict {}, got {actual:?}", expected.verdict)),
    }
}

fn compare_gate_state(gate: &FinalReviewGate, expected: &Gate1ExpectedState) -> Option<String> {
    if let Some(exp_epoch) = expected.min_accepted_epoch
        && gate.min_accepted_epoch() != exp_epoch
    {
        return Some(format!(
            "expected min_accepted_epoch={exp_epoch}, got {}",
            gate.min_accepted_epoch()
        ));
    }
    if let Some(exp_ts) = expected.last_interrupt_ts
        && (gate.last_interrupt_ts() - exp_ts).abs() > 1e-9
    {
        return Some(format!(
            "expected last_interrupt_ts={exp_ts}, got {}",
            gate.last_interrupt_ts()
        ));
    }
    if let Some(exp_obs) = expected.has_observed_epoch
        && gate.has_observed_epoch() != exp_obs
    {
        return Some(format!(
            "expected has_observed_epoch={exp_obs}, got {}",
            gate.has_observed_epoch()
        ));
    }
    if let Some(cd) = &expected.in_cooldown_at
        && gate.in_takeover_cooldown(cd.ts) != cd.expected
    {
        return Some(format!("expected in_takeover_cooldown({}) == {}", cd.ts, cd.expected));
    }
    None
}

fn evaluate_gate1_case(c: &Gate1Case) -> Option<String> {
    assert!(!c.rule.is_empty());
    let gate = FinalReviewGate::with_takeover_cooldown(c.cooldown_s);
    for (idx, step) in c.steps.iter().enumerate() {
        match step.op.as_str() {
            "action" => {
                let ctx = ActionReviewContext {
                    frame_ts: step.frame_ts,
                    captured_ts: step.captured_ts,
                    epoch: step.epoch,
                    now_ts: step.now_ts,
                    readonly_mode: step.readonly_mode.unwrap_or(false),
                    is_mutating: step.is_mutating.unwrap_or(true),
                    target_valid: step.target_valid.unwrap_or(true),
                    target_refusal_error: step
                        .target_refusal_error
                        .clone()
                        .unwrap_or_else(|| "stale_target".into()),
                    surface_mutated: step.surface_mutated.unwrap_or(false),
                    high_risk_error: step.high_risk_error.clone(),
                    wait_ms: step.wait_ms,
                    elapsed_credit_ms: step.elapsed_credit_ms,
                };
                let verdict = gate.evaluate_action(&ctx);
                if let Some(exp) = &step.expect
                    && let Some(err) = compare_verdict(&verdict, exp)
                {
                    return Some(format!("step[{idx}] action: {err}"));
                }
            }
            "annotation" => {
                let verdict = gate.evaluate_annotation(step.frame_ts, step.captured_ts, step.epoch);
                if let Some(exp) = &step.expect
                    && let Some(err) = compare_verdict(&verdict, exp)
                {
                    return Some(format!("step[{idx}] annotation: {err}"));
                }
            }
            "check_gate1" => {
                let verdict = gate.check_temporal_and_epoch(
                    step.frame_ts,
                    step.captured_ts,
                    step.epoch,
                    step.record_epoch.unwrap_or(true),
                );
                if let Some(exp) = &step.expect
                    && let Some(err) = compare_verdict(&verdict, exp)
                {
                    return Some(format!("step[{idx}] check_gate1: {err}"));
                }
            }
            "interrupt" => {
                let Some(ts) = step.ts else {
                    return Some(format!("step[{idx}] interrupt missing ts"));
                };
                let _ = gate.record_interrupt_with_takeover(
                    ts,
                    step.advance_epoch.unwrap_or(true),
                    step.physical_takeover.unwrap_or(false),
                );
            }
            "physical_activity" => {
                let Some(ts) = step.ts else {
                    return Some(format!("step[{idx}] physical_activity missing ts"));
                };
                gate.record_physical_activity(ts);
            }
            "advance_epoch_floor" => {
                let floor = gate.advance_epoch_floor();
                if let Some(exp_floor) = step.expect_epoch_floor
                    && floor != exp_floor
                {
                    return Some(format!(
                        "step[{idx}] advance_epoch_floor expected {exp_floor}, got {floor}"
                    ));
                }
            }
            "reset_live" => {
                gate.reset_epoch_for_new_live_run();
            }
            "set_cooldown" => {
                let Some(cd) = step.cooldown_s else {
                    return Some(format!("step[{idx}] set_cooldown missing cooldown_s"));
                };
                gate.set_takeover_cooldown(cd);
            }
            other => return Some(format!("step[{idx}] unknown op {other}")),
        }
        if let Some(exp_state) = &step.expect_state
            && let Some(err) = compare_gate_state(&gate, exp_state)
        {
            return Some(format!("step[{idx}] state: {err}"));
        }
    }
    let actual_stats = Gate1ExpectedStats::from(gate.stats());
    if actual_stats != c.expect_stats {
        return Some(format!(
            "stats mismatch: expected {:?}, got {:?}",
            c.expect_stats, actual_stats
        ));
    }
    None
}

fn decision_name(d: Decision) -> &'static str {
    match d {
        Decision::Ignore => "ignore",
        Decision::Interrupt => "interrupt",
        Decision::KillAll => "kill_all",
    }
}

fn evaluate_arbiter_case(c: &ArbiterCase) -> Option<String> {
    assert!(!c.rule.is_empty());
    let tolerance = match c.tolerance.as_str() {
        "sensitive" => PointerTolerance::Sensitive,
        "standard" => PointerTolerance::Standard,
        "assistive" => PointerTolerance::Assistive,
        other => return Some(format!("unknown tolerance {other}")),
    };
    let mut arbiter = InputArbiter::new();
    arbiter.set_tolerance(tolerance);
    let mut decisions = Vec::with_capacity(c.events.len());
    for (idx, ev) in c.events.iter().enumerate() {
        let kind = match ev.kind.as_str() {
            "escape" => UserEventKind::KeyDown { escape: true },
            "key_down" => UserEventKind::KeyDown { escape: false },
            "key_up" => UserEventKind::KeyUp,
            "mouse_down" => UserEventKind::MouseDown,
            "mouse_up" => UserEventKind::MouseUp,
            "scroll" => UserEventKind::Scroll,
            "mouse_move" => match (ev.x, ev.y) {
                (Some(x), Some(y)) => UserEventKind::PointerMove { x, y },
                _ => UserEventKind::MouseMove,
            },
            other => return Some(format!("event[{idx}] unknown kind {other}")),
        };
        let user_ev = UserEvent {
            kind,
            tag: if ev.ours { EVENT_TAG } else { 0 },
            t: ev.t,
        };
        decisions.push(decision_name(arbiter.observe(user_ev, ev.busy)).to_string());
    }
    if decisions != c.expect_decisions {
        return Some(format!(
            "decisions expected {:?}, got {:?}",
            c.expect_decisions, decisions
        ));
    }
    if arbiter.kill.stopped() != c.expect_stopped {
        return Some(format!(
            "kill.stopped() expected {}, got {}",
            c.expect_stopped,
            arbiter.kill.stopped()
        ));
    }
    None
}

fn evaluate_keys_case(c: &KeysCase) -> Option<String> {
    assert!(!c.rule.is_empty());
    match c.kind.as_str() {
        "normalize" => {
            for verb in ["press", "hold", "release"] {
                let parsed = lines::parse(&format!("{verb} {}", c.input));
                let actual = match (verb, parsed) {
                    ("press", Ok(Line::Press { keys })) if keys.len() == 1 => Some(keys[0].clone()),
                    ("hold", Ok(Line::Hold { key })) => Some(key),
                    ("release", Ok(Line::Release { key })) => Some(key),
                    _ => None,
                };
                if actual != c.expect_key {
                    return Some(format!(
                        "lines::parse(\"{verb} {}\") expected {:?}, got {:?}",
                        c.input, c.expect_key, actual
                    ));
                }
            }
            None
        }
        "combo" => {
            let actual = match lines::parse(&format!("press {}", c.input)) {
                Ok(Line::Press { keys }) => Some(keys),
                _ => None,
            };
            if actual != c.expect_combo {
                return Some(format!(
                    "lines::parse(\"press {}\") expected {:?}, got {:?}",
                    c.input, c.expect_combo, actual
                ));
            }
            None
        }
        other => Some(format!("unknown keys_cases kind {other}")),
    }
}

fn send_brain_event(peer: &mut MemTransport, kind: &str, data: Value) {
    let env = Envelope {
        kind: kind.into(),
        id: Some("evt_contract".into()),
        session: Some("s_contract".into()),
        ts: 1.0,
        data,
    };
    peer.send_text(serde_json::to_string(&env).unwrap()).unwrap();
}

fn recv_command_result(peer: &mut MemTransport) -> Value {
    let timeout = Duration::from_millis(250);
    for _ in 0..32 {
        match peer.recv(timeout).unwrap() {
            Some(Incoming::Text(raw)) => {
                let env: Envelope = serde_json::from_str(&raw).unwrap();
                if env.kind == ev::COMMAND_RESULTS {
                    return env.data["results"][0].clone();
                }
            }
            Some(Incoming::Binary(_)) => continue,
            Some(Incoming::Closed) => panic!("transport unexpectedly closed"),
            None => break,
        }
    }
    panic!("did not receive computer.command.results from client");
}

fn evaluate_rust_client_probe(probe: &RustClientProbe) -> Option<String> {
    assert!(!probe.rule.is_empty());
    let (client_end, mut peer) = mem_pair();
    let (backends, _handles) = fakes::backends();
    let mut cfg = ClientConfig::new("stardive-windows/0.1");
    cfg.mode = Mode::Drive;
    let mut client = Client::new(cfg, client_end, backends);
    send_brain_event(
        &mut peer,
        ev::SESSION_CREATED,
        json!({ "session": "s_contract", "brain": "freefall/0.2" }),
    );
    client.start(Duration::from_secs(1)).unwrap();

    if probe.capture_initial_frame {
        assert!(client.capture_once().unwrap());
    }
    if let Some(setup) = &probe.setup_cmd {
        send_brain_event(&mut peer, ev::COMMANDS, json!({ "cmds": [setup] }));
        client.pump(Duration::from_millis(200)).unwrap();
        let _ = recv_command_result(&mut peer);
    }

    send_brain_event(&mut peer, ev::COMMANDS, json!({ "cmds": [probe.cmd] }));
    client.pump(Duration::from_millis(200)).unwrap();
    let res = recv_command_result(&mut peer);

    let got_ok = res["ok"].as_bool().unwrap_or(false);
    let got_code = res
        .get("error")
        .and_then(Value::as_str)
        .map(|s| s.split(':').next().unwrap_or(s).trim().to_string());
    let got_via = res
        .get("observed")
        .and_then(|o| o.get("via"))
        .and_then(Value::as_str)
        .map(str::to_string);
    let got_posted = res
        .get("observed")
        .and_then(|o| o.get("posted"))
        .and_then(Value::as_str)
        .map(str::to_string);

    if got_ok != probe.expect.ok
        || got_code != probe.expect.code
        || got_via != probe.expect.via
        || got_posted != probe.expect.posted
    {
        return Some(format!(
            "expected ok={} code={:?} via={:?} posted={:?}, got raw receipt {res}",
            probe.expect.ok, probe.expect.code, probe.expect.via, probe.expect.posted
        ));
    }
    None
}

#[test]
fn rust_client_core_matches_shared_contract_fixtures_and_pending_discipline() {
    let pending: PendingFile = load_contract_json("pending_rust.json");
    let gate1: Gate1File = load_contract_json("gate1_cases.json");
    let arbiter: ArbiterFile = load_contract_json("arbiter_cases.json");
    let keys: KeysFile = load_contract_json("keys_cases.json");
    let error_codes: ErrorCodesFile = load_contract_json("error_codes.json");
    let params: PlatformParamsFile = load_contract_json("platform_params.json");

    assert_eq!(gate1.schema, 1);
    assert_eq!(arbiter.schema, 1);
    assert_eq!(keys.schema, 1);
    assert_eq!(error_codes.schema, 1);
    assert_eq!(params.schema, 1);
    assert!(!gate1.description.is_empty() && !arbiter.description.is_empty());
    assert!(!keys.description.is_empty() && !error_codes.description.is_empty() && !params.description.is_empty());
    assert!(gate1.cases.len() >= 12);
    assert!(arbiter.cases.len() >= 10);
    assert!(keys.cases.len() >= 20);

    // Cross-check shared protocol constants against freefall_client_core public constants.
    assert_eq!(lines::MAX_TYPE_CHARS, params.shared_invariants.max_type_chars);
    assert_eq!(lines::MAX_WAIT_MS, params.shared_invariants.max_wait_ms);
    assert_eq!(lines::MAX_OPEN_CHARS, params.shared_invariants.max_open_chars);
    assert_eq!(plan::SCROLL_PX_PER_LINE, params.shared_invariants.scroll_px_per_line);
    assert_eq!(plan::LINES_PER_NOTCH, params.shared_invariants.lines_per_notch);
    assert_eq!(
        FinalReviewGate::DEFAULT_ROI_PATCH_RADIUS,
        params.shared_invariants.roi_patch_radius_px
    );

    // Cross-check error_codes.json against protocol/freefall-protocol.v1.json x-client-errors.
    let spec_path = repo_root().join("protocol/freefall-protocol.v1.json");
    let spec: Value = serde_json::from_str(&std::fs::read_to_string(spec_path).unwrap()).unwrap();
    let spec_client_errors: BTreeSet<String> = spec["x-client-errors"]
        .as_array()
        .unwrap()
        .iter()
        .map(|v| v.as_str().unwrap().to_string())
        .collect();
    let mut catalog_x_client_errors = BTreeSet::new();
    for entry in &error_codes.codes {
        assert!(
            !entry.code.is_empty()
                && entry
                    .code
                    .chars()
                    .all(|ch| ch.is_ascii_lowercase() || ch.is_ascii_digit() || ch == '_'),
            "error code must be snake_case ASCII without localized copy: {}",
            entry.code
        );
        assert!(matches!(entry.origin.as_str(), "client" | "brain" | "shared"));
        assert!(matches!(
            entry.delivery.as_str(),
            "zero" | "partial_or_posted" | "zero_or_partial" | "brain_internal"
        ));
        assert_eq!(entry.requires_confirm_token, entry.code == "local_ax_guard_confirm");
        assert!(!entry.summary.is_empty());
        let _ = entry.in_seed_trace_errors;
        if entry.in_protocol_x_client_errors {
            catalog_x_client_errors.insert(entry.code.clone());
        }
    }
    assert_eq!(catalog_x_client_errors, spec_client_errors);

    let mut tracker = PendingTracker::new(pending, &["gate1_cases", "arbiter_cases", "keys_cases", "error_codes"]);

    for c in &gate1.cases {
        tracker.record("gate1_cases", &c.id, evaluate_gate1_case(c));
    }
    for c in &arbiter.cases {
        tracker.record("arbiter_cases", &c.id, evaluate_arbiter_case(c));
    }
    for c in &keys.cases {
        tracker.record("keys_cases", &c.id, evaluate_keys_case(c));
    }
    for probe in &error_codes.rust_client_probes {
        tracker.record("error_codes", &probe.id, evaluate_rust_client_probe(probe));
    }

    let unknown = tracker.unknown_keys();
    assert!(
        unknown.is_empty(),
        "pending_rust.json references unknown fixture cases: {unknown:?}"
    );
    assert!(
        tracker.stale_pending.is_empty(),
        "stale pending_rust.json entries (fix landed, remove them):\n{}",
        tracker.stale_pending.join("\n")
    );
    assert!(
        tracker.unlisted_divergences.is_empty(),
        "unlisted Rust contract divergences:\n{}",
        tracker.unlisted_divergences.join("\n")
    );
}

#[test]
fn pending_tracker_enforces_bidirectional_discipline() {
    let synthetic = PendingFile {
        schema: 1,
        about: vec!["synthetic".into()],
        cases: vec![
            PendingEntry {
                suite: "keys_cases".into(),
                id: "still_diverging".into(),
                rule: "R-CMD-07".into(),
                reason: "still pending".into(),
            },
            PendingEntry {
                suite: "keys_cases".into(),
                id: "now_fixed".into(),
                rule: "R-CMD-09".into(),
                reason: "already fixed".into(),
            },
            PendingEntry {
                suite: "keys_cases".into(),
                id: "ghost_case".into(),
                rule: "R-CMD-07".into(),
                reason: "never evaluated".into(),
            },
        ],
    };
    let mut tracker = PendingTracker::new(synthetic, &["keys_cases"]);
    tracker.record("keys_cases", "aligned", None);
    tracker.record("keys_cases", "still_diverging", Some("expected a, got b".into()));
    tracker.record("keys_cases", "now_fixed", None);
    tracker.record("keys_cases", "unlisted_bug", Some("unexpected None".into()));

    let expected_ghost = vec![("keys_cases".into(), "ghost_case".into())];
    assert_eq!(tracker.unknown_keys(), expected_ghost);
    assert_eq!(tracker.stale_pending.len(), 1);
    assert!(tracker.stale_pending[0].contains("now_fixed"));
    assert_eq!(tracker.unlisted_divergences.len(), 1);
    assert!(tracker.unlisted_divergences[0].contains("unlisted_bug"));
}
