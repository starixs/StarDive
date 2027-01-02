//! Cross-platform Brain<->Client contract verification against `protocol/client-contract/`.
//!
//! Consumes `gate1_cases.json`, `arbiter_cases.json`, `keys_cases.json`, `error_codes.json`,
//! `plan_cases.json`, `ax_guard_cases.json`, `client_state_cases.json`, `parity_matrix.json`,
//! `budget_params.json`, `platform_params.json`, and `pending_rust.json` using only
//! `freefall_client_core` public exports. Enforces the same bidirectional differential invariant
//! as `freefall-gate`: unlisted divergences fail immediately, and listed `pending_rust.json`
//! entries MUST still diverge (failing once fixed so stale entries are promptly removed).

use std::collections::{BTreeMap, BTreeSet};
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use freefall_client_core::ax_guard::{self, AxReadOutcome, AxTargetSnapshot, LocalRiskDecision};
use freefall_client_core::backend::{Accessibility, AxAction};
use freefall_client_core::fakes;
use freefall_client_core::final_gate::{ActionReviewContext, FinalReviewGate, FinalReviewStats, FinalReviewVerdict};
use freefall_client_core::lines::{self, Line};
use freefall_client_core::plan::{self, Mapping, PlannedEvent};
use freefall_client_core::privacy::{AxNode, ProcessProbe, TargetBinding};
use freefall_client_core::protocol::{AxElement, ClientState, Envelope, Mode, Point, brain, ev};
use freefall_client_core::safety::{
    Decision, EVENT_TAG, InputArbiter, KillSwitch, PointerTolerance, UserEvent, UserEventKind,
};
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
    platform_adaptations: PlatformAdaptations,
}

#[derive(Deserialize)]
struct PlatformAdaptations {
    ax_query_budget_ms: AxQueryBudgetByPlatform,
    dialog_hint_ttl_s: DialogHintTtl,
}

#[derive(Deserialize)]
struct DialogHintTtl {
    macos_focus_hint_s: f64,
    windows_dialog_ttl_s: f64,
}

#[derive(Deserialize)]
struct AxQueryBudgetByPlatform {
    windows: AxQueryBudgetWindows,
}

#[derive(Deserialize)]
struct AxQueryBudgetWindows {
    normal: u64,
    sensitive: u64,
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

fn drain_text_envelopes(peer: &mut MemTransport) -> Vec<Envelope> {
    let mut out = Vec::new();
    while let Some(msg) = peer.recv(Duration::ZERO).unwrap() {
        match msg {
            Incoming::Text(raw) => {
                out.push(serde_json::from_str::<Envelope>(&raw).unwrap());
            }
            Incoming::Binary(_) => continue,
            Incoming::Closed => panic!("transport unexpectedly closed"),
        }
    }
    out
}

fn drain_receipts_and_nacks(peer: &mut MemTransport) -> (Vec<(String, Value)>, Vec<String>) {
    let mut receipts = Vec::new();
    let mut nacks = Vec::new();
    for env in drain_text_envelopes(peer) {
        if env.kind == ev::COMMAND_RESULTS
            && let Some(arr) = env.data.get("results").and_then(Value::as_array)
        {
            for item in arr {
                let cmd_id = item.get("cmd_id").and_then(Value::as_str).unwrap_or("").to_string();
                receipts.push((cmd_id, item.clone()));
            }
        } else if env.kind == ev::INPUT_NACK
            && let Some(arr) = env.data.get("cmd_ids").and_then(Value::as_array)
        {
            for id in arr {
                if let Some(s) = id.as_str() {
                    nacks.push(s.to_string());
                }
            }
        }
    }
    (receipts, nacks)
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
    let _ = drain_text_envelopes(&mut peer);

    if let Some(setup) = &probe.setup_cmd {
        let setup_id = setup.get("cmd_id").and_then(Value::as_str).unwrap_or("");
        send_brain_event(&mut peer, ev::COMMANDS, json!({ "cmds": [setup] }));
        client.pump(Duration::from_millis(200)).unwrap();
        let (setup_receipts, setup_nacks) = drain_receipts_and_nacks(&mut peer);
        let setup_count = setup_receipts.iter().filter(|(id, _)| id == setup_id).count();
        if setup_count != 1 || setup_nacks.iter().any(|id| id == setup_id) {
            return Some(format!(
                "setup_cmd {setup_id:?} expected 1 receipt and 0 NACKs, got {setup_count} receipts / {setup_nacks:?} NACKs"
            ));
        }
    }

    let probe_cmd_id = probe.cmd.get("cmd_id").and_then(Value::as_str).unwrap_or("");
    send_brain_event(&mut peer, ev::COMMANDS, json!({ "cmds": [probe.cmd] }));
    client.pump(Duration::from_millis(200)).unwrap();
    let (receipts, nacks) = drain_receipts_and_nacks(&mut peer);

    let receipt_ids: BTreeSet<&str> = receipts.iter().map(|(id, _)| id.as_str()).collect();
    let nack_ids: BTreeSet<&str> = nacks.iter().map(String::as_str).collect();
    let overlap: Vec<&str> = receipt_ids.intersection(&nack_ids).copied().collect();
    if !overlap.is_empty() {
        return Some(format!(
            "receipt/NACK mutual exclusion violated for cmd_id(s): {overlap:?}"
        ));
    }

    let matching_receipts: Vec<&Value> = receipts
        .iter()
        .filter(|(id, _)| id == probe_cmd_id)
        .map(|(_, v)| v)
        .collect();
    let matching_nack_count = nacks.iter().filter(|id| id.as_str() == probe_cmd_id).count();
    if matching_nack_count > 0 {
        return Some(format!(
            "expected 0 NACKs for {probe_cmd_id:?}, got {matching_nack_count}"
        ));
    }
    if matching_receipts.len() != 1 {
        return Some(format!(
            "expected exactly 1 CommandResult for {probe_cmd_id:?}, got {}",
            matching_receipts.len()
        ));
    }
    let res = matching_receipts[0];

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

#[derive(Deserialize)]
struct PlanFile {
    schema: u32,
    description: String,
    mapping: PlanMapping,
    cases: Vec<PlanCase>,
}

#[derive(Deserialize)]
struct PlanMapping {
    shot_w: u32,
    shot_h: u32,
    display_x: f64,
    display_y: f64,
    display_w: f64,
    display_h: f64,
}

#[derive(Deserialize)]
struct PlanCase {
    id: String,
    #[allow(dead_code)]
    rule: String,
    mode: String,
    utf16_chunk_only: Option<bool>,
    lines: Option<Vec<String>>,
    expect_events: Option<Vec<ExpectedPlanEvent>>,
    expect_drag: Option<ExpectedDrag>,
}

#[derive(Deserialize)]
struct ExpectedPlanEvent {
    kind: String,
    x: Option<f64>,
    y: Option<f64>,
    button: Option<String>,
    key: Option<String>,
    dx: Option<i64>,
    dy: Option<i64>,
    ms: Option<u64>,
}

#[derive(Deserialize)]
struct ExpectedDrag {
    settle_ms: u64,
    move_steps: usize,
    step_ms: u64,
    start: [f64; 2],
    waypoints: Option<Vec<[f64; 2]>>,
    end: [f64; 2],
}

#[derive(Deserialize)]
struct AxGuardFile {
    schema: u32,
    description: String,
    cases: Vec<AxGuardCase>,
}

#[derive(Deserialize)]
struct AxGuardSnapshotFixture {
    role: Option<String>,
    title: Option<String>,
    label: Option<String>,
    value: Option<String>,
    help: Option<String>,
    identifier: Option<String>,
    dialog: Option<String>,
    default_button: Option<String>,
}

#[derive(Deserialize)]
struct AxGuardCase {
    id: String,
    #[allow(dead_code)]
    rule: String,
    kind: String,
    snapshot: Option<AxGuardSnapshotFixture>,
    for_return_submit: Option<bool>,
    keys: Option<Vec<String>>,
    held: Option<Vec<String>>,
    sensitive_intent: Option<bool>,
    outcome: Option<String>,
    expect_risk: Option<bool>,
    expect_send_chord: Option<bool>,
    expect_review: Option<bool>,
}

#[derive(Deserialize)]
struct ClientStateFile {
    schema: u32,
    cases: Vec<ClientStateCase>,
}

#[derive(Deserialize)]
struct ClientStateCase {
    id: String,
    #[allow(dead_code)]
    rule: String,
    platform: String,
    client_state: ClientState,
}

#[derive(Deserialize)]
struct ParityMatrixFile {
    schema: u32,
    capabilities: Vec<Value>,
}

#[derive(Deserialize)]
struct BudgetParamsFile {
    schema: u32,
    token_budget: Value,
}

fn evaluate_plan_case(c: &PlanCase, map: &Mapping) -> Option<String> {
    if c.utf16_chunk_only == Some(true) {
        // Rust core passes unchunked Unicode to WindowsBackend pace_typing (tested separately).
        return None;
    }
    let Some(raw_lines) = c.lines.as_ref() else {
        return Some("missing lines".into());
    };
    let mut events = Vec::new();
    let mut held = plan::Held::default();
    let opts = plan::PlanOptions {
        background: c.mode == "background",
        scale: 1.0,
    };
    for raw in raw_lines {
        let parsed = match lines::parse(raw) {
            Ok(line) => line,
            Err(err) => return Some(format!("lines::parse({raw:?}) failed: {err}")),
        };
        match plan::plan_with(&parsed, map, Some(&mut held), opts) {
            Ok(evs) => events.extend(evs),
            Err(e) => return Some(format!("plan::plan_with({raw:?}) failed: {e}")),
        }
    }

    if let Some(exp) = &c.expect_drag {
        if events.len() < 4 {
            return Some(format!("too few drag events: {}", events.len()));
        }
        match events[0] {
            PlannedEvent::MouseMove { x, y } if (x - exp.start[0]).abs() < 1e-6 && (y - exp.start[1]).abs() < 1e-6 => {}
            ref other => return Some(format!("drag start mismatch: {other:?}")),
        }
        if !matches!(events[1], PlannedEvent::MouseDown { .. }) {
            return Some(format!("expected MouseDown at 1, got {:?}", events[1]));
        }
        if !matches!(events[2], PlannedEvent::Sleep { ms } if ms == exp.settle_ms) {
            return Some(format!("expected settle_ms={}, got {:?}", exp.settle_ms, events[2]));
        }
        if !matches!(events.last(), Some(PlannedEvent::MouseUp { .. })) {
            return Some(format!("expected MouseUp at end, got {:?}", events.last()));
        }
        let mid = &events[3..events.len() - 1];
        let mut moves = Vec::new();
        let mut sleeps = Vec::new();
        for ev in mid {
            match ev {
                PlannedEvent::MouseMove { x, y } => moves.push((*x, *y)),
                PlannedEvent::Sleep { ms } => sleeps.push(*ms),
                _ => {}
            }
        }
        if moves.len() != exp.move_steps || sleeps.len() != exp.move_steps {
            return Some(format!(
                "expected {} drag steps, got {} moves / {} sleeps",
                exp.move_steps,
                moves.len(),
                sleeps.len()
            ));
        }
        if let Some(&(ex, ey)) = moves.last()
            && ((ex - exp.end[0]).abs() > 1e-6 || (ey - exp.end[1]).abs() > 1e-6)
        {
            return Some(format!("drag end mismatch: expected {:?}, got ({ex}, {ey})", exp.end));
        }
        if let Some(waypoints) = &exp.waypoints {
            for wp in waypoints {
                let hit = moves
                    .iter()
                    .any(|&(mx, my)| (mx - wp[0]).abs() <= 1e-6 && (my - wp[1]).abs() <= 1e-6);
                if !hit {
                    return Some(format!("drag polyline missing waypoint {wp:?} in moves {moves:?}"));
                }
            }
        }
        let bad: Vec<u64> = sleeps.into_iter().filter(|&ms| ms != exp.step_ms).collect();
        if !bad.is_empty() {
            return Some(format!("expected step_ms={}, got {:?}", exp.step_ms, bad));
        }
        return None;
    }

    let Some(expected) = &c.expect_events else {
        return Some("plan case missing expectation".into());
    };
    if events.len() != expected.len() {
        return Some(format!(
            "expected {} events, got {}: {:?}",
            expected.len(),
            events.len(),
            events
        ));
    }
    for (actual, exp) in events.iter().zip(expected.iter()) {
        let (kind, x, y, btn, key, dx, dy, ms) = match actual {
            PlannedEvent::MouseMove { x, y } => ("mouse_move", Some(*x), Some(*y), None, None, None, None, None),
            PlannedEvent::MouseDown { button } => (
                "mouse_down",
                None,
                None,
                Some(format!("{button:?}").to_lowercase()),
                None,
                None,
                None,
                None,
            ),
            PlannedEvent::MouseUp { button } => (
                "mouse_up",
                None,
                None,
                Some(format!("{button:?}").to_lowercase()),
                None,
                None,
                None,
                None,
            ),
            PlannedEvent::Scroll { dx, dy } => ("scroll", None, None, None, None, Some(*dx), Some(*dy), None),
            PlannedEvent::KeyDown { key } => ("key_down", None, None, None, Some(key.as_str()), None, None, None),
            PlannedEvent::KeyUp { key } => ("key_up", None, None, None, Some(key.as_str()), None, None, None),
            PlannedEvent::Unicode { .. } => ("unicode", None, None, None, None, None, None, None),
            PlannedEvent::Sleep { ms } => ("sleep", None, None, None, None, None, None, Some(*ms)),
        };
        if kind != exp.kind {
            return Some(format!("expected kind {}, got {kind}", exp.kind));
        }
        if let Some(ex) = exp.x
            && x.is_none_or(|v| (v - ex).abs() > 1e-6)
        {
            return Some(format!("expected x={ex}, got {x:?}"));
        }
        if let Some(ey) = exp.y
            && y.is_none_or(|v| (v - ey).abs() > 1e-6)
        {
            return Some(format!("expected y={ey}, got {y:?}"));
        }
        if let Some(eb) = &exp.button
            && btn.as_deref() != Some(eb.as_str())
        {
            return Some(format!("expected button={eb}, got {btn:?}"));
        }
        if let Some(ek) = &exp.key
            && key != Some(ek.as_str())
        {
            return Some(format!("expected key={ek}, got {key:?}"));
        }
        if let Some(edx) = exp.dx
            && dx != Some(edx)
        {
            return Some(format!("expected dx={edx}, got {dx:?}"));
        }
        if let Some(edy) = exp.dy
            && dy != Some(edy)
        {
            return Some(format!("expected dy={edy}, got {dy:?}"));
        }
        if let Some(ems) = exp.ms
            && ms != Some(ems)
        {
            return Some(format!("expected ms={ems}, got {ms:?}"));
        }
    }
    None
}

fn evaluate_ax_guard_case(c: &AxGuardCase) -> Option<String> {
    match c.kind.as_str() {
        "target" => {
            let Some(s) = c.snapshot.as_ref() else {
                return Some("missing snapshot".into());
            };
            let Some(expected) = c.expect_risk else {
                return Some("missing expect_risk".into());
            };
            let snap = AxTargetSnapshot {
                role: s.role.clone().unwrap_or_default(),
                title: s.title.clone().unwrap_or_default(),
                label: s.label.clone().unwrap_or_default(),
                value: s.value.clone().unwrap_or_default(),
                help: s.help.clone().unwrap_or_default(),
                identifier: s.identifier.clone().unwrap_or_default(),
                dialog: s.dialog.clone().unwrap_or_default(),
                default_button: s.default_button.clone().unwrap_or_default(),
            };
            let matched = ax_guard::match_risk_keyword(&snap, c.for_return_submit.unwrap_or(false));
            let actual = matched.is_some();
            if actual != expected {
                return Some(format!("expected risk={expected}, got {actual} (matched={matched:?})"));
            }
            None
        }
        "chord" => {
            let Some(keys) = c.keys.as_deref() else {
                return Some("missing keys".into());
            };
            let Some(expected) = c.expect_risk else {
                return Some("missing expect_risk".into());
            };
            let held = c.held.as_deref().unwrap_or(&[]);
            let matched = ax_guard::match_risk_key_chord(keys, held);
            let actual = matched.is_some();
            if actual != expected {
                return Some(format!(
                    "expected chord risk={expected}, got {actual} (matched={matched:?})"
                ));
            }
            None
        }
        "send_chord" => {
            let Some(keys) = c.keys.clone() else {
                return Some("missing keys".into());
            };
            let Some(expected) = c.expect_send_chord else {
                return Some("missing expect_send_chord".into());
            };
            let held = c.held.clone().unwrap_or_default();
            let actual = ax_guard::match_send_key_chord(&keys, &held).is_some();
            if actual != expected {
                return Some(format!("expected send_chord={expected}, got {actual}"));
            }
            None
        }
        "outcome" => {
            let Some(raw_outcome) = c.outcome.as_deref() else {
                return Some("missing outcome".into());
            };
            let Some(expected) = c.expect_review else {
                return Some("missing expect_review".into());
            };
            let outcome = match raw_outcome {
                "timed_out" => AxReadOutcome::TimedOut,
                _ => AxReadOutcome::Unavailable(-1),
            };
            let decision = ax_guard::evaluate_outcome(&outcome, true, false, c.sensitive_intent.unwrap_or(false));
            let actual = !matches!(decision, LocalRiskDecision::Allow);
            if actual != expected {
                return Some(format!("expected review={expected}, got decision={decision:?}"));
            }
            None
        }
        other => Some(format!("unknown ax_guard_cases kind {other}")),
    }
}

#[test]
fn command_text_limits_count_unicode_scalars() {
    #[derive(Deserialize)]
    struct TextCase {
        prefix: String,
        unit: String,
        count: usize,
    }
    #[derive(Deserialize)]
    struct TextCases {
        cases: Vec<TextCase>,
    }
    let fixture: TextCases = load_contract_json("command_text_cases.json");
    assert!(!fixture.cases.is_empty());
    for case in fixture.cases {
        let prefix = case.prefix;
        let text = case.unit.repeat(case.count);
        assert!(lines::parse(&format!(r#"{prefix} "{text}""#)).is_ok(), "{prefix}");
        assert!(lines::parse(&format!(r#"{prefix} "{text}x""#)).is_err(), "{prefix}");
    }
}

#[test]
fn rust_client_core_matches_shared_contract_fixtures_and_pending_discipline() {
    let pending: PendingFile = load_contract_json("pending_rust.json");
    let gate1: Gate1File = load_contract_json("gate1_cases.json");
    let arbiter: ArbiterFile = load_contract_json("arbiter_cases.json");
    let keys: KeysFile = load_contract_json("keys_cases.json");
    let plan_file: PlanFile = load_contract_json("plan_cases.json");
    let ax_file: AxGuardFile = load_contract_json("ax_guard_cases.json");
    let state_file: ClientStateFile = load_contract_json("client_state_cases.json");
    let parity_matrix: ParityMatrixFile = load_contract_json("parity_matrix.json");
    let budget_file: BudgetParamsFile = load_contract_json("budget_params.json");
    let error_codes: ErrorCodesFile = load_contract_json("error_codes.json");
    let params: PlatformParamsFile = load_contract_json("platform_params.json");

    assert_eq!(gate1.schema, 1);
    assert_eq!(arbiter.schema, 1);
    assert_eq!(keys.schema, 1);
    assert_eq!(plan_file.schema, 1);
    assert_eq!(ax_file.schema, 1);
    assert_eq!(state_file.schema, 1);
    assert_eq!(parity_matrix.schema, 1);
    assert_eq!(budget_file.schema, 1);
    assert_eq!(error_codes.schema, 1);
    assert_eq!(params.schema, 1);
    assert!(!gate1.description.is_empty() && !arbiter.description.is_empty());
    assert!(!keys.description.is_empty() && !plan_file.description.is_empty() && !ax_file.description.is_empty());
    assert!(!error_codes.description.is_empty() && !params.description.is_empty());
    assert!(gate1.cases.len() >= 12);
    assert!(arbiter.cases.len() >= 10);
    assert!(keys.cases.len() >= 20);
    assert!(plan_file.cases.len() >= 12);
    assert!(ax_file.cases.len() >= 10);
    assert!(state_file.cases.len() >= 6);
    assert!(parity_matrix.capabilities.len() >= 15);
    assert_eq!(budget_file.token_budget["default_max_tokens"], 0);
    for sc in &state_file.cases {
        assert!(!sc.id.is_empty());
        let _ = &sc.client_state;
    }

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
    assert_eq!(
        ax_guard::QUERY_BUDGET_MS,
        params.platform_adaptations.ax_query_budget_ms.windows.normal
    );
    assert_eq!(
        ax_guard::APPROVED_QUERY_BUDGET_MS,
        params.platform_adaptations.ax_query_budget_ms.windows.sensitive
    );
    assert_eq!(
        freefall_client_core::session::DIALOG_HINT_TTL,
        Duration::from_millis(
            (params.platform_adaptations.dialog_hint_ttl_s.windows_dialog_ttl_s * 1000.0).round() as u64
        )
    );
    assert!(
        (params.platform_adaptations.dialog_hint_ttl_s.windows_dialog_ttl_s
            - params.platform_adaptations.dialog_hint_ttl_s.macos_focus_hint_s)
            .abs()
            < 1e-9
    );
    let mut ks = KillSwitch::new();
    assert!(!ks.on_escape(0.0));
    assert!(ks.on_escape(1.0));

    // Cross-check error_codes.json against protocol/freefall-protocol.v1.json x-client-errors & x-observed-via.
    let spec_path = repo_root().join("protocol/freefall-protocol.v1.json");
    let spec: Value = serde_json::from_str(&std::fs::read_to_string(spec_path).unwrap()).unwrap();
    let spec_client_errors: BTreeSet<String> = spec["x-client-errors"]
        .as_array()
        .unwrap()
        .iter()
        .map(|v| v.as_str().unwrap().to_string())
        .collect();
    let spec_observed_via: BTreeSet<String> = spec["x-observed-via"]
        .as_array()
        .unwrap()
        .iter()
        .map(|v| v.as_str().unwrap().to_string())
        .collect();
    assert_eq!(spec_observed_via.len(), 14);
    for ch in ["none", "clipboard", "workspace", "ax-read", "ax-select-all"] {
        assert!(spec_observed_via.contains(ch), "x-observed-via missing {ch}");
    }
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

    let mut tracker = PendingTracker::new(
        pending,
        &[
            "gate1_cases",
            "arbiter_cases",
            "keys_cases",
            "error_codes",
            "plan_cases",
            "ax_guard_cases",
        ],
    );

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
    let pm = &plan_file.mapping;
    let plan_map = Mapping {
        region: [pm.display_x, pm.display_y, pm.display_w, pm.display_h],
        frame: [pm.shot_w, pm.shot_h],
    };
    for c in &plan_file.cases {
        tracker.record("plan_cases", &c.id, evaluate_plan_case(c, &plan_map));
    }
    for c in &ax_file.cases {
        tracker.record("ax_guard_cases", &c.id, evaluate_ax_guard_case(c));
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

#[test]
fn rust_client_enforces_strict_receipt_vs_nack_mutual_exclusion() {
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
    let _ = drain_text_envelopes(&mut peer);

    send_brain_event(
        &mut peer,
        ev::COMMANDS,
        json!({
            "cmds": [
                { "cmd_id": "c_done", "line": "wait 0", "mode": "drive" },
                { "cmd_id": "c_nack", "line": "wait 5000", "mode": "drive" }
            ]
        }),
    );
    client.pump(Duration::from_millis(50)).unwrap();
    let decision = client
        .on_user_event(UserEvent {
            kind: UserEventKind::MouseDown,
            tag: 0,
            t: 5.0,
        })
        .unwrap();
    assert_eq!(decision, Decision::Interrupt);

    let (receipts, nacks) = drain_receipts_and_nacks(&mut peer);
    let done_receipts = receipts.iter().filter(|(id, _)| id == "c_done").count();
    let done_nacks = nacks.iter().filter(|id| id.as_str() == "c_done").count();
    let nack_receipts = receipts.iter().filter(|(id, _)| id == "c_nack").count();
    let nack_entries = nacks.iter().filter(|id| id.as_str() == "c_nack").count();

    assert_eq!(done_receipts, 1, "completed c_done must emit exactly 1 receipt");
    assert_eq!(done_nacks, 0, "completed c_done must emit 0 NACKs");
    assert_eq!(nack_receipts, 0, "NACK-only c_nack must emit 0 receipts");
    assert_eq!(nack_entries, 1, "interrupted c_nack must emit exactly 1 NACK");

    let receipt_ids: BTreeSet<&str> = receipts.iter().map(|(id, _)| id.as_str()).collect();
    let nack_ids: BTreeSet<&str> = nacks.iter().map(String::as_str).collect();
    assert!(
        receipt_ids.is_disjoint(&nack_ids),
        "receipt and NACK cmd_id sets must be strictly disjoint: receipts={receipt_ids:?}, nacks={nack_ids:?}"
    );
}

#[test]
fn rust_client_live_sync_state_produces_all_client_state_contract_cases() {
    struct ContractStateProbe {
        binding: TargetBinding,
        bundle: Option<String>,
    }

    impl ProcessProbe for ContractStateProbe {
        fn start_time(&self, pid: u32) -> Option<u64> {
            (pid == self.binding.pid).then_some(self.binding.start_time)
        }
        fn frontmost(&self) -> Option<Option<TargetBinding>> {
            Some(Some(self.binding))
        }
        fn pointer(&self) -> Option<Point> {
            None
        }
        fn frontmost_bundle(&self, binding: TargetBinding) -> Option<String> {
            if binding == self.binding {
                self.bundle.clone()
            } else {
                None
            }
        }
    }

    struct ContractStateAx {
        focus: Option<AxTargetSnapshot>,
    }

    impl Accessibility for ContractStateAx {
        fn tree(&mut self, _t: TargetBinding, _r: [f64; 4], _f: [u32; 2]) -> Result<Vec<AxNode>, String> {
            Ok(Vec::new())
        }
        fn act(&mut self, _t: TargetBinding, _e: &AxElement, _a: &AxAction) -> Result<&'static str, String> {
            Ok("ax-press")
        }
        fn review_focused(&mut self, _target: Option<TargetBinding>) -> AxReadOutcome {
            match &self.focus {
                Some(snap) => AxReadOutcome::Resolved(snap.clone()),
                None => AxReadOutcome::Empty,
            }
        }
    }

    let state_file: ClientStateFile = load_contract_json("client_state_cases.json");
    assert_eq!(state_file.schema, 1);
    assert_eq!(state_file.cases.len(), 6);

    for (idx, sc) in state_file.cases.iter().enumerate() {
        let binding = TargetBinding {
            pid: 100 + idx as u32,
            start_time: 1000 + idx as u64,
        };
        let focus_snap = sc.client_state.ax_focus.as_ref().map(|f| {
            // Exercise Windows UIA ControlType -> wire role normalization on Windows cases.
            let raw_role = if sc.platform == "windows" {
                match f.role.as_str() {
                    "document" => "Document",
                    "field" => "Edit",
                    other => other,
                }
            } else {
                f.role.as_str()
            };
            AxTargetSnapshot {
                role: raw_role.into(),
                title: f.title.clone(),
                dialog: f.context.clone().unwrap_or_default(),
                ..Default::default()
            }
        });

        let (mut backends, _handles) = fakes::backends();
        backends.probe = Box::new(ContractStateProbe {
            binding,
            bundle: sc.client_state.frontmost_bundle.clone(),
        });
        backends.ax = Box::new(ContractStateAx { focus: focus_snap });

        let mut cfg = ClientConfig::new("stardive-windows/0.1");
        cfg.mode = Mode::Drive;
        let (client_end, mut peer) = mem_pair();
        let mut client = Client::new(cfg, client_end, backends);
        send_brain_event(
            &mut peer,
            ev::SESSION_CREATED,
            json!({ "session": "s_contract", "brain": "freefall/0.2" }),
        );
        client.start(Duration::from_secs(1)).unwrap();
        let _ = drain_text_envelopes(&mut peer);

        let cmd_id = format!("c_state_{idx}");
        send_brain_event(
            &mut peer,
            ev::COMMANDS,
            json!({ "cmds": [{ "cmd_id": cmd_id, "line": "wait 0", "mode": "drive" }] }),
        );
        client.pump(Duration::from_millis(200)).unwrap();

        let state_envs: Vec<Envelope> = drain_text_envelopes(&mut peer)
            .into_iter()
            .filter(|e| e.kind == ev::CLIENT_STATE)
            .collect();
        assert_eq!(
            state_envs.len(),
            1,
            "{}: expected exactly 1 outgoing client.state envelope after command",
            sc.id
        );
        let data = &state_envs[0].data;

        assert_eq!(data["held"], json!(sc.client_state.held), "{}: held mismatch", sc.id);
        assert_eq!(
            data["frontmost_app"],
            Value::Null,
            "{}: Rust single-screen client must never leak frontmost_app",
            sc.id
        );
        assert_eq!(
            data["frontmost_bundle"],
            json!(sc.client_state.frontmost_bundle),
            "{}: frontmost_bundle mismatch",
            sc.id
        );
        assert!(data.get("pointer").is_none(), "{}: unexpected pointer", sc.id);
        assert!(data.get("frames_held").is_none(), "{}: unexpected frames_held", sc.id);

        if let Some(exp_focus) = &sc.client_state.ax_focus {
            let got_focus = data
                .get("ax_focus")
                .unwrap_or_else(|| panic!("{}: missing ax_focus in wire client.state", sc.id));
            let exp_role = if sc.platform == "windows" {
                exp_focus.role.clone()
            } else {
                exp_focus.role.to_ascii_lowercase()
            };
            assert_eq!(got_focus["role"], json!(exp_role), "{}: ax_focus.role mismatch", sc.id);
            assert_eq!(
                got_focus["title"],
                json!(exp_focus.title),
                "{}: ax_focus.title mismatch",
                sc.id
            );
            assert_eq!(
                got_focus.get("context").and_then(Value::as_str),
                exp_focus.context.as_deref(),
                "{}: ax_focus.context mismatch",
                sc.id
            );
            assert_eq!(
                got_focus["after_cmd"],
                json!(cmd_id),
                "{}: ax_focus.after_cmd mismatch",
                sc.id
            );
        } else {
            assert!(data.get("ax_focus").is_none(), "{}: unexpected ax_focus", sc.id);
        }

        // Strict brain-side wire schema validation (`#[serde(deny_unknown_fields)]`).
        let brain_state: brain::ClientState = serde_json::from_value(data.clone())
            .unwrap_or_else(|e| panic!("{}: wire client.state failed brain::ClientState decode: {e}", sc.id));
        assert_eq!(brain_state.frontmost_bundle, sc.client_state.frontmost_bundle);
        assert_eq!(brain_state.frontmost_app, None);

        // Deduplication: immediate sync_state() with unchanged state must not re-emit.
        client.sync_state().unwrap();
        let dup_states: Vec<Envelope> = drain_text_envelopes(&mut peer)
            .into_iter()
            .filter(|e| e.kind == ev::CLIENT_STATE)
            .collect();
        assert!(
            dup_states.is_empty(),
            "{}: duplicate unchanged client.state must be suppressed",
            sc.id
        );
    }
}

#[test]
fn windows_open_app_emits_canonical_workspace_receipt_and_run_interrupt_uses_canonical_code() {
    // RunInterrupt::check() must return canonical `mode_unavailable` (zero legacy `input: stopped`).
    let run = freefall_client_core::final_gate::RunInterrupt::default();
    assert!(run.check().is_ok());
    run.stop();
    let err = run.check().unwrap_err();
    assert!(
        err.starts_with("mode_unavailable"),
        "RunInterrupt::check() must emit canonical mode_unavailable, got {err:?}"
    );

    // Windows owner-authorized Drive `open "Notepad"` must emit canonical `via: "workspace"`
    // (never legacy `windows-app`) and retain `open_cmd_id` for `ax.query`.
    let spec: Value =
        serde_json::from_str(&std::fs::read_to_string(repo_root().join("protocol/freefall-protocol.v1.json")).unwrap())
            .unwrap();
    let allowed_vias: std::collections::BTreeSet<&str> = spec["x-observed-via"]
        .as_array()
        .unwrap()
        .iter()
        .filter_map(Value::as_str)
        .collect();

    struct OpenAppInput;
    impl freefall_client_core::backend::Input for OpenAppInput {
        fn name(&self) -> &'static str {
            "win32"
        }
        fn supports_open_app(&self) -> bool {
            true
        }
        fn open_app(&mut self, name: &str) -> Result<(), String> {
            if name == "Notepad" {
                Ok(())
            } else {
                Err("open_not_found".into())
            }
        }
        fn open_state(&self) -> &'static str {
            "foreground"
        }
        fn post(
            &mut self,
            _events: &[PlannedEvent],
            _mode: Mode,
            _target: Option<TargetBinding>,
        ) -> Result<&'static str, String> {
            Ok("hid-events")
        }
        fn held(&self) -> Vec<String> {
            vec![]
        }
        fn release_all(&mut self) -> Result<Vec<String>, String> {
            Ok(vec![])
        }
    }

    let (client_tx2, mut peer2) = mem_pair();
    let (mut backends2, _) = fakes::backends();
    backends2.input = Box::new(OpenAppInput);
    let token = "0123456789abcdef0123456789abcdef";
    let mut cfg2 = ClientConfig::new("stardive-windows/0.1");
    cfg2.mode = Mode::Drive;
    cfg2.platform = Some("windows".into());
    cfg2.owner_token = Some(token.into());
    let mut client2 = Client::new(cfg2, client_tx2, backends2);

    let peer_handle = std::thread::spawn(move || {
        // Read session.create from peer2 to get owner_nonce and reply with valid owner_proof.
        let mut nonce = None;
        let deadline = Instant::now() + Duration::from_secs(2);
        while nonce.is_none() && Instant::now() < deadline {
            for env in drain_text_envelopes(&mut peer2) {
                if env.kind == ev::SESSION_CREATE {
                    nonce = env.data["owner_nonce"].as_str().map(String::from);
                }
            }
            if nonce.is_none() {
                std::thread::sleep(Duration::from_millis(5));
            }
        }
        let nonce = nonce.expect("expected session.create with owner_nonce");
        let proof = freefall_client_core::owner::proof(token, freefall_client_core::owner::Role::Brain, &nonce);
        send_brain_event(
            &mut peer2,
            ev::SESSION_CREATED,
            json!({ "session": "s_open", "brain": "freefall/0.2", "owner_proof": proof }),
        );
        peer2
    });
    client2.start(Duration::from_secs(2)).unwrap();
    let mut peer2 = peer_handle.join().unwrap();
    let _ = drain_text_envelopes(&mut peer2);

    send_brain_event(
        &mut peer2,
        ev::COMMANDS,
        json!({ "cmds": [{ "cmd_id": "c_open_1", "line": "open \"Notepad\"", "mode": "drive" }] }),
    );
    client2.pump(Duration::from_millis(200)).unwrap();

    let mut receipts = Vec::new();
    for env in drain_text_envelopes(&mut peer2) {
        if env.kind == ev::COMMAND_RESULTS {
            if let Some(arr) = env.data["results"].as_array() {
                receipts.extend(arr.iter().cloned());
            }
        }
    }
    assert_eq!(receipts.len(), 1, "expected 1 open receipt, got {receipts:?}");
    let r = &receipts[0];
    assert_eq!(r["cmd_id"], "c_open_1");
    assert_eq!(r["ok"], true);
    let via = r["observed"]["via"].as_str().expect("observed.via must be string");
    assert_eq!(via, "workspace", "Windows open_app must emit canonical via=workspace");
    assert!(allowed_vias.contains(via), "via={via:?} must be in x-observed-via");
    assert_eq!(r["observed"]["open"], "app");
    assert_eq!(r["observed"]["opened_app"], "Notepad");

    // Follow-up ax.query(open_cmd_id) must still match last_open_id after workspace migration.
    send_brain_event(
        &mut peer2,
        ev::AX_QUERY,
        json!({ "query_id": "ax_open_1", "open_cmd_id": "c_open_1" }),
    );
    client2.pump(Duration::from_millis(200)).unwrap();
    let ax_res = drain_text_envelopes(&mut peer2)
        .into_iter()
        .find(|e| e.kind == ev::AX_RESULT)
        .expect("expected ax.result for open_cmd_id");
    assert_eq!(ax_res.data["query_id"], "ax_open_1");
    assert_eq!(ax_res.data["open_state"], "foreground");
}

#[test]
fn windows_open_app_emits_opened_bundle_and_forces_client_state_sync() {
    struct StaticFrontProbe;
    impl freefall_client_core::privacy::ProcessProbe for StaticFrontProbe {
        fn start_time(&self, _pid: u32) -> Option<u64> {
            Some(1)
        }
        fn frontmost(&self) -> Option<Option<TargetBinding>> {
            Some(Some(TargetBinding { pid: 42, start_time: 1 }))
        }
        fn frontmost_bundle(&self, _binding: TargetBinding) -> Option<String> {
            Some("chrome.exe".into())
        }
        fn pointer(&self) -> Option<freefall_client_core::protocol::Point> {
            Some(freefall_client_core::protocol::Point { x: 100.0, y: 100.0 })
        }
    }

    struct OpenBundleInput {
        via: Option<&'static str>,
        bundle: Option<String>,
    }
    impl freefall_client_core::backend::Input for OpenBundleInput {
        fn name(&self) -> &'static str {
            "win32"
        }
        fn supports_open_app(&self) -> bool {
            true
        }
        fn open_app(&mut self, name: &str) -> Result<(), String> {
            self.via = None;
            self.bundle = None;
            match name {
                "Chrome" => {
                    self.via = Some("workspace:app");
                    self.bundle = Some("chrome.exe".into());
                    Ok(())
                }
                "https://example.org" => {
                    self.via = Some("workspace:url");
                    self.bundle = Some("chrome.exe".into());
                    Ok(())
                }
                _ => Err("open_not_found".into()),
            }
        }
        fn take_posted_via(&mut self) -> Option<&'static str> {
            self.via.take()
        }
        fn take_opened_bundle(&mut self) -> Option<String> {
            self.bundle.take()
        }
        fn post(
            &mut self,
            _events: &[PlannedEvent],
            _mode: Mode,
            _target: Option<TargetBinding>,
        ) -> Result<&'static str, String> {
            Ok("hid-events")
        }
        fn held(&self) -> Vec<String> {
            vec![]
        }
        fn release_all(&mut self) -> Result<Vec<String>, String> {
            Ok(vec![])
        }
    }

    let (client_tx, mut peer) = mem_pair();
    let (mut backends, _) = fakes::backends();
    backends.input = Box::new(OpenBundleInput {
        via: None,
        bundle: None,
    });
    backends.probe = Box::new(StaticFrontProbe);
    let token = "0123456789abcdef0123456789abcdef";
    let mut cfg = ClientConfig::new("stardive-windows/0.1");
    cfg.mode = Mode::Drive;
    cfg.platform = Some("windows".into());
    cfg.owner_token = Some(token.into());
    let mut client = Client::new(cfg, client_tx, backends);

    let peer_handle = std::thread::spawn(move || {
        let mut nonce = None;
        let deadline = Instant::now() + Duration::from_secs(2);
        while nonce.is_none() && Instant::now() < deadline {
            for env in drain_text_envelopes(&mut peer) {
                if env.kind == ev::SESSION_CREATE {
                    nonce = env.data["owner_nonce"].as_str().map(String::from);
                }
            }
            if nonce.is_none() {
                std::thread::sleep(Duration::from_millis(5));
            }
        }
        let nonce = nonce.expect("expected session.create with owner_nonce");
        let proof = freefall_client_core::owner::proof(token, freefall_client_core::owner::Role::Brain, &nonce);
        send_brain_event(
            &mut peer,
            ev::SESSION_CREATED,
            json!({ "session": "s_open_bundle", "brain": "freefall/0.2", "owner_proof": proof }),
        );
        peer
    });
    client.start(Duration::from_secs(2)).unwrap();
    let mut peer = peer_handle.join().unwrap();
    let _ = drain_text_envelopes(&mut peer);

    // Pre-sync identical state so deduplicating sync_state() would otherwise suppress emission.
    client.sync_state().unwrap();
    let pre_states: Vec<Envelope> = drain_text_envelopes(&mut peer)
        .into_iter()
        .filter(|e| e.kind == ev::CLIENT_STATE)
        .collect();
    assert_eq!(pre_states.len(), 1);

    send_brain_event(
        &mut peer,
        ev::COMMANDS,
        json!({ "cmds": [{ "cmd_id": "c_open_bundle", "line": "open \"Chrome\"", "mode": "drive" }] }),
    );
    client.pump(Duration::from_millis(200)).unwrap();

    let envelopes = drain_text_envelopes(&mut peer);
    let receipt = envelopes
        .iter()
        .find(|e| e.kind == ev::COMMAND_RESULTS)
        .and_then(|e| e.data["results"].as_array())
        .and_then(|a| a.first())
        .expect("expected command.results for open Chrome");
    assert_eq!(receipt["ok"], true);
    assert_eq!(receipt["observed"]["via"], "workspace");
    assert_eq!(receipt["observed"]["open"], "app");
    assert_eq!(receipt["observed"]["opened_app"], "Chrome");
    assert_eq!(receipt["observed"]["opened_bundle"], "chrome.exe");

    let post_states: Vec<&Envelope> = envelopes.iter().filter(|e| e.kind == ev::CLIENT_STATE).collect();
    assert_eq!(
        post_states.len(),
        1,
        "successful open(app) must force-publish client.state even when frontmost_bundle is unchanged"
    );
    assert_eq!(post_states[0].data["frontmost_bundle"], "chrome.exe");

    // Non-app URL open must NOT leak opened_bundle into receipt.
    send_brain_event(
        &mut peer,
        ev::COMMANDS,
        json!({ "cmds": [{ "cmd_id": "c_open_url", "line": "open \"https://example.org\"", "mode": "drive" }] }),
    );
    client.pump(Duration::from_millis(200)).unwrap();
    let url_receipt = drain_text_envelopes(&mut peer)
        .into_iter()
        .find(|e| e.kind == ev::COMMAND_RESULTS)
        .and_then(|e| e.data["results"].as_array().cloned())
        .and_then(|a| a.into_iter().next())
        .expect("expected command.results for open url");
    assert_eq!(url_receipt["observed"]["open"], "url");
    assert!(url_receipt["observed"].get("opened_bundle").is_none());
}

#[test]
fn error_feedback_and_command_result_schema_cases_match_rust_protocol() {
    use freefall_protocol::{BrainEvent, brain::ClientEvent};

    // 1. Validate all shared error_feedback_cases.json fixtures decode via BrainEvent::parse.
    let fb: Value = serde_json::from_str(
        &std::fs::read_to_string(repo_root().join("protocol/client-contract/error_feedback_cases.json")).unwrap(),
    )
    .unwrap();
    let allowed_cats: std::collections::BTreeSet<&str> = fb["categories"]
        .as_array()
        .unwrap()
        .iter()
        .filter_map(Value::as_str)
        .collect();
    let cases = fb["cases"].as_array().unwrap();
    assert!(cases.len() >= 12);
    for c in cases {
        let cid = c["id"].as_str().unwrap();
        let envelope = json!({ "type": "error", "data": c["event"] }).to_string();
        let parsed = BrainEvent::parse(&envelope).unwrap_or_else(|e| panic!("{cid}: BrainEvent::parse failed: {e}"));
        let BrainEvent::Error(ev) = parsed else {
            panic!("{cid}: expected BrainEvent::Error, got {parsed:?}");
        };
        assert_eq!(ev.code, c["event"]["code"].as_str().unwrap(), "{cid}");
        assert_eq!(ev.message, c["event"]["message"].as_str().unwrap(), "{cid}");
        assert_eq!(
            ev.terminal,
            c["event"].get("terminal").and_then(Value::as_bool),
            "{cid}"
        );
        if let Some(cat) = ev.category.as_deref() {
            assert!(allowed_cats.contains(cat), "{cid}: invalid category {cat:?}");
        }
        match c["event"].get("task_id") {
            Some(Value::Number(n)) => assert_eq!(
                ev.task_id,
                Some(freefall_protocol::brain::TaskId::Int(n.as_i64().unwrap())),
                "{cid}"
            ),
            Some(Value::String(s)) => assert_eq!(
                ev.task_id,
                Some(freefall_protocol::brain::TaskId::Str(s.clone())),
                "{cid}"
            ),
            None | Some(Value::Null) => assert_eq!(ev.task_id, None, "{cid}"),
            other => panic!("{cid}: unexpected task_id {other:?}"),
        }
    }

    // 2. Validate all command_result_schema_cases in error_codes.json through Rust ClientEvent::decode.
    let err_codes: Value = serde_json::from_str(
        &std::fs::read_to_string(repo_root().join("protocol/client-contract/error_codes.json")).unwrap(),
    )
    .unwrap();
    let schema_cases = err_codes["command_result_schema_cases"].as_array().unwrap();
    assert!(schema_cases.len() >= 10);
    for sc in schema_cases {
        let scid = sc["id"].as_str().unwrap();
        let expect_valid = sc["expect_valid"].as_bool().unwrap();
        let decoded = ClientEvent::decode("computer.command.results", json!({ "results": [sc["result"]] }));
        assert_eq!(
            decoded.is_ok(),
            expect_valid,
            "{scid}: Rust ClientEvent::decode mismatch: {decoded:?}"
        );
    }
}

#[test]
fn open_resolution_contract_fixture_and_sanitized_open_diagnostics() {
    // 1. Validate protocol/client-contract/open_resolution.json schema and coverage.
    let doc: Value = load_contract_json("open_resolution.json");
    assert_eq!(doc["schema"], 1);
    let url_cases = doc["url_cases"].as_array().expect("url_cases must be array");
    let folder_cases = doc["folder_cases"].as_array().expect("folder_cases must be array");
    let app_cases = doc["app_cases"].as_array().expect("app_cases must be array");
    assert!(url_cases.len() >= 8);
    assert!(folder_cases.len() >= 5);
    assert!(app_cases.len() >= 7);

    let browser_queries = doc["default_browser_queries"]
        .as_array()
        .expect("default_browser_queries array");
    assert!(browser_queries.len() >= 7);
    let mut seen_ids = BTreeSet::new();
    for c in url_cases
        .iter()
        .chain(folder_cases.iter())
        .chain(browser_queries.iter())
        .chain(app_cases.iter())
    {
        let cid = c["id"].as_str().expect("case id").to_string();
        assert!(seen_ids.insert(cid.clone()), "duplicate open_resolution id {cid}");
        assert!(
            c["rule"].as_str().is_some_and(|r| r.starts_with("R-OPEN-")),
            "{cid}: rule must start with R-OPEN-"
        );
    }

    // 2. Verify CAP-OPEN-01 and CAP-PRIM-04 are registered as implemented on both macOS and Windows.
    let matrix: ParityMatrixFile = load_contract_json("parity_matrix.json");
    for cap_id in ["CAP-OPEN-01", "CAP-PRIM-04"] {
        let cap = matrix
            .capabilities
            .iter()
            .find(|c| c["id"].as_str() == Some(cap_id))
            .unwrap_or_else(|| panic!("parity_matrix.json missing {cap_id}"));
        for side in ["macos", "windows"] {
            assert_eq!(cap[side]["status"].as_str(), Some("implemented"), "{cap_id}.{side}");
            for field in ["code", "tests"] {
                let paths = cap[side][field]
                    .as_array()
                    .unwrap_or_else(|| panic!("{cap_id}.{side}.{field} missing"));
                assert!(!paths.is_empty(), "{cap_id}.{side}.{field} must not be empty");
                for p in paths {
                    let rel = p.as_str().expect("path string");
                    assert!(repo_root().join(rel).exists(), "{cap_id}.{side}.{field}: missing {rel}");
                }
            }
        }
    }

    // 3. Exercise Client `open` receipts (app / url / draft / folder), task-ID scoping, and secret-free open_diag logs.
    let task_id_events: Arc<Mutex<Vec<Option<String>>>> = Arc::new(Mutex::new(Vec::new()));
    struct OpenContractInput {
        last_via: Option<&'static str>,
        task_id_events: Arc<Mutex<Vec<Option<String>>>>,
    }
    impl freefall_client_core::backend::Input for OpenContractInput {
        fn set_task_id(&mut self, task_id: Option<&str>) {
            self.task_id_events.lock().unwrap().push(task_id.map(str::to_owned));
        }
        fn name(&self) -> &'static str {
            "win32"
        }
        fn supports_open_app(&self) -> bool {
            true
        }
        fn open_app(&mut self, name: &str) -> Result<(), String> {
            self.last_via = None;
            match name {
                "Notepad" => Ok(()),
                // Query "Music" matches a folder alias name, but backend resolves it as an app (`workspace:app`).
                "Music" => {
                    self.last_via = Some("workspace:app");
                    Ok(())
                }
                "https://example.com" => {
                    self.last_via = Some("workspace:url");
                    Ok(())
                }
                "mailto:user@example.com?subject=hi" => {
                    self.last_via = Some("workspace:draft");
                    Ok(())
                }
                "desktop" => {
                    self.last_via = Some("workspace:folder");
                    Ok(())
                }
                "SecretMissingApp123" => Err("open_not_found".into()),
                "SecretAmbiguousApp456" => Err("ambiguous_app".into()),
                "file:///etc/passwd" => Err("open_scheme_refused".into()),
                "https://user:pass@example.com" => Err("open_invalid_url".into()),
                _ => Err("open_not_found".into()),
            }
        }
        fn open_state(&self) -> &'static str {
            "foreground"
        }
        fn take_posted_via(&mut self) -> Option<&'static str> {
            self.last_via.take()
        }
        fn post(
            &mut self,
            _events: &[PlannedEvent],
            _mode: Mode,
            _target: Option<TargetBinding>,
        ) -> Result<&'static str, String> {
            Ok("hid-events")
        }
        fn held(&self) -> Vec<String> {
            vec![]
        }
        fn release_all(&mut self) -> Result<Vec<String>, String> {
            Ok(vec![])
        }
    }

    let (client_tx, mut peer) = mem_pair();
    let (mut backends, _) = fakes::backends();
    backends.input = Box::new(OpenContractInput {
        last_via: None,
        task_id_events: Arc::clone(&task_id_events),
    });
    let token = "fedcba9876543210fedcba9876543210";
    let mut cfg = ClientConfig::new("stardive-windows/0.1");
    cfg.mode = Mode::Drive;
    cfg.platform = Some("windows".into());
    cfg.owner_token = Some(token.into());
    let mut client = Client::new(cfg, client_tx, backends);

    let peer_handle = std::thread::spawn(move || {
        let mut nonce = None;
        let deadline = Instant::now() + Duration::from_secs(2);
        while nonce.is_none() && Instant::now() < deadline {
            for env in drain_text_envelopes(&mut peer) {
                if env.kind == ev::SESSION_CREATE {
                    nonce = env.data["owner_nonce"].as_str().map(String::from);
                }
            }
            if nonce.is_none() {
                std::thread::sleep(Duration::from_millis(5));
            }
        }
        let nonce = nonce.expect("expected session.create with owner_nonce");
        let proof = freefall_client_core::owner::proof(token, freefall_client_core::owner::Role::Brain, &nonce);
        send_brain_event(
            &mut peer,
            ev::SESSION_CREATED,
            json!({ "session": "s_open_contract", "brain": "freefall/0.2", "owner_proof": proof }),
        );
        peer
    });
    client.start(Duration::from_secs(2)).unwrap();
    let mut peer = peer_handle.join().unwrap();
    let _ = drain_text_envelopes(&mut peer);

    let cases = [
        ("o_app", "open \"Notepad\"", true, Some("app"), Some("Notepad"), None),
        // Backend-reported `workspace:app` for "Music" MUST emit `open: "app"` (never guess "folder"),
        // and internal `"workspace:app"` MUST never leak onto wire `via`.
        ("o_music_app", "open \"Music\"", true, Some("app"), Some("Music"), None),
        ("o_url", "open \"https://example.com\"", true, Some("url"), None, None),
        (
            "o_draft",
            "open \"mailto:user@example.com?subject=hi\"",
            true,
            Some("draft"),
            None,
            None,
        ),
        ("o_dir", "open \"desktop\"", true, Some("folder"), None, None),
        (
            "o_miss",
            "open \"SecretMissingApp123\"",
            false,
            None,
            None,
            Some("open_not_found"),
        ),
        (
            "o_ambig",
            "open \"SecretAmbiguousApp456\"",
            false,
            None,
            None,
            Some("ambiguous_app"),
        ),
        (
            "o_scheme",
            "open \"file:///etc/passwd\"",
            false,
            None,
            None,
            Some("open_scheme_refused"),
        ),
        (
            "o_invalid",
            "open \"https://user:pass@example.com\"",
            false,
            None,
            None,
            Some("open_invalid_url"),
        ),
    ];

    for (cmd_id, line, expect_ok, expect_open, expect_app, expect_err) in cases {
        send_brain_event(
            &mut peer,
            ev::COMMANDS,
            json!({ "cmds": [{ "cmd_id": cmd_id, "line": line, "mode": "drive" }] }),
        );
        client.pump(Duration::from_millis(200)).unwrap();
        let (receipts, nacks) = drain_receipts_and_nacks(&mut peer);
        assert!(nacks.is_empty(), "{cmd_id}: unexpected NACKs {nacks:?}");
        assert_eq!(receipts.len(), 1, "{cmd_id}: expected 1 receipt");
        let r = &receipts[0].1;
        assert_eq!(r["ok"], expect_ok, "{cmd_id}: {r}");
        if expect_ok {
            assert_eq!(r["observed"]["via"], "workspace", "{cmd_id}");
            assert_eq!(r["observed"]["open"].as_str(), expect_open, "{cmd_id}");
            assert_eq!(
                r["observed"].get("opened_app").and_then(Value::as_str),
                expect_app,
                "{cmd_id}"
            );
        } else {
            assert_eq!(r["error"].as_str(), expect_err, "{cmd_id}");
            assert_eq!(r["observed"]["via"], "none", "{cmd_id}");
            assert_eq!(r["observed"]["posted"], "0", "{cmd_id}");
        }
    }

    // Verify sanitized open_diag records were logged WITHOUT leaking raw queries, credentials, or paths.
    let joined_log = client.log.join("\n");
    for expected in [
        "open_diag code=open_not_found query_kind=app",
        "open_diag code=ambiguous_app query_kind=app",
        "open_diag code=open_scheme_refused query_kind=url",
        "open_diag code=open_invalid_url query_kind=url",
    ] {
        assert!(
            joined_log.contains(expected),
            "client.log missing sanitized diagnostic {expected:?}; log=\n{joined_log}"
        );
    }
    for secret in [
        "SecretMissingApp123",
        "SecretAmbiguousApp456",
        "/etc/passwd",
        "user:pass",
    ] {
        assert!(
            !joined_log.contains(secret),
            "client.log leaked sensitive open query token {secret:?}; log=\n{joined_log}"
        );
    }

    // 4. Verify `task.updated` drives `Input::set_task_id` strictly at task boundaries (1:1 with macOS).
    send_brain_event(
        &mut peer,
        ev::TASK_UPDATED,
        json!({ "task_id": "t-1", "state": "active", "title": "open browser" }),
    );
    client.pump(Duration::from_millis(100)).unwrap();
    // Stale completion for a different task must not clear active task t-1.
    send_brain_event(
        &mut peer,
        ev::TASK_UPDATED,
        json!({ "task_id": "t-old", "state": "done", "title": "old" }),
    );
    client.pump(Duration::from_millis(100)).unwrap();
    // Switching directly to t-2 and then finishing t-2 updates and clears task ID.
    send_brain_event(
        &mut peer,
        ev::TASK_UPDATED,
        json!({ "task_id": "t-2", "state": "active", "title": "next" }),
    );
    client.pump(Duration::from_millis(100)).unwrap();
    send_brain_event(
        &mut peer,
        ev::TASK_UPDATED,
        json!({ "task_id": "t-2", "state": "done", "title": "next" }),
    );
    client.pump(Duration::from_millis(100)).unwrap();
    assert_eq!(
        *task_id_events.lock().unwrap(),
        vec![Some("t-1".to_string()), Some("t-2".to_string()), None]
    );
}

#[test]
fn cap_vision_01_aligned_cruise_size_matches_shared_tile_grid_parity_fixture() {
    use freefall_client_core::tile_diff::{aligned_cruise_size, matches_capture_sizes};

    #[derive(Deserialize)]
    struct GridCase {
        #[serde(rename = "widthPt")]
        width_pt: f64,
        #[serde(rename = "heightPt")]
        height_pt: f64,
        scale: f64,
        width: u32,
        height: u32,
    }

    let fixture_path = repo_root().join("tests/fixtures/tile_grid_parity.json");
    let cases: Vec<GridCase> = serde_json::from_str(
        &std::fs::read_to_string(&fixture_path)
            .unwrap_or_else(|e| panic!("failed to read {}: {e}", fixture_path.display())),
    )
    .expect("valid tile_grid_parity.json");
    assert!(cases.len() >= 25, "expected >=25 tile grid parity cases");

    for case in &cases {
        let phys_w = (case.width_pt * case.scale).trunc().max(0.0) as u32;
        let phys_h = (case.height_pt * case.scale).trunc().max(0.0) as u32;
        let got = aligned_cruise_size(phys_w, phys_h);
        assert_eq!(
            got,
            (case.width, case.height),
            "aligned_cruise_size mismatch for {}x{} @{}x (phys {}x{})",
            case.width_pt,
            case.height_pt,
            case.scale,
            phys_w,
            phys_h
        );
    }

    // Verify cross-scale Gate 3 size matching across common Windows/macOS cruise <-> inspect pairs.
    for (inspect, cruise) in [
        ((2048, 1152), (1152, 640)),
        ((2560, 1440), (1152, 640)),
        ((1920, 1080), (1152, 640)),
        ((2048, 857), (1312, 544)),
        ((1152, 2048), (640, 1152)),
        ((2048, 1330), (1088, 704)),
        ((2048, 1122), (1152, 640)),
    ] {
        assert!(
            matches_capture_sizes(inspect.0, inspect.1, cruise.0, cruise.1),
            "expected inspect {inspect:?} to match cruise {cruise:?}"
        );
        assert!(
            matches_capture_sizes(cruise.0, cruise.1, inspect.0, inspect.1),
            "expected cruise {cruise:?} to match inspect {inspect:?}"
        );
    }
    assert!(!matches_capture_sizes(1184, 640, 1152, 640));
    assert!(!matches_capture_sizes(1280, 720, 1024, 1024));

    // Verify CAP-VISION-01 is registered as implemented on both macOS and Windows in parity_matrix.json.
    let matrix: Value = load_contract_json("parity_matrix.json");
    let cap = matrix["capabilities"]
        .as_array()
        .unwrap()
        .iter()
        .find(|c| c["id"] == "CAP-VISION-01")
        .expect("parity_matrix.json missing CAP-VISION-01");
    assert_eq!(cap["rule"], "R-TIME-11");
    assert_eq!(cap["macos"]["status"], "implemented");
    assert_eq!(cap["windows"]["status"], "implemented");
}

#[test]
fn cap_quit_01_rust_client_matches_self_quit_cases() {
    use freefall_client_core::owner;
    use freefall_client_core::protocol::BrainEvent;
    use freefall_client_core::session::VoiceOutput;
    use std::sync::atomic::{AtomicUsize, Ordering};

    #[derive(Deserialize)]
    struct SelfQuitWireCase {
        id: String,
        rule: String,
        data: Value,
        expect_valid: bool,
    }
    #[derive(Deserialize)]
    struct SelfQuitCapCase {
        id: String,
        rule: String,
        allows_app_quit: bool,
        has_owner_token: bool,
        #[serde(default)]
        blank_owner_token: bool,
        expect_advertised: bool,
    }
    #[derive(Deserialize)]
    struct SelfQuitGateCase {
        id: String,
        rule: String,
        allows_app_quit: bool,
        #[serde(default)]
        has_owner_token: Option<bool>,
        owner_verified: bool,
        stopped: bool,
        screens_asleep: bool,
        takeover_active: bool,
        data: Value,
        expect_accept: bool,
        expect_voice_flushed: bool,
        expect_input_released: bool,
        expect_nack_sent: bool,
    }
    #[derive(Deserialize)]
    struct SelfQuitFile {
        schema: u32,
        wire_cases: Vec<SelfQuitWireCase>,
        capability_cases: Vec<SelfQuitCapCase>,
        client_gate_cases: Vec<SelfQuitGateCase>,
    }

    struct FlushCounter {
        pushed: Arc<AtomicUsize>,
        flushed: Arc<AtomicUsize>,
    }
    impl VoiceOutput for FlushCounter {
        fn push_pcm16(&mut self, _ts: f64, _seq: u32, _pcm: &[u8]) {
            self.pushed.fetch_add(1, Ordering::Relaxed);
        }
        fn flush(&mut self) {
            self.flushed.fetch_add(1, Ordering::Relaxed);
        }
    }

    let fixture: SelfQuitFile =
        serde_json::from_value(load_contract_json("self_quit_cases.json")).expect("valid self_quit_cases.json");
    assert_eq!(fixture.schema, 1);

    // 1. Wire cases
    for c in &fixture.wire_cases {
        assert_eq!(c.rule, "R-QUIT-01", "{}", c.id);
        let raw = json!({
            "type": ev::APP_QUIT,
            "id": "evt_quit",
            "session": "s_quit",
            "ts": 1.0,
            "data": c.data,
        })
        .to_string();
        let parsed = BrainEvent::parse(&raw);
        assert_eq!(
            matches!(parsed, Ok(BrainEvent::AppQuit(_))),
            c.expect_valid,
            "{}: parsed={parsed:?}",
            c.id
        );
    }

    // Helper: perform real start() handshake (with optional HMAC owner proof).
    fn start_client(
        allows_app_quit: bool,
        owner_token: Option<&str>,
        answer_owner_proof: bool,
    ) -> (
        Client<MemTransport>,
        MemTransport,
        fakes::FakeHandles,
        Vec<String>,
        Arc<AtomicUsize>,
        Arc<AtomicUsize>,
    ) {
        let (client_end, peer) = mem_pair();
        let (backends, handles) = fakes::backends();
        let mut cfg = ClientConfig::new("stardive-windows/0.1");
        cfg.mode = Mode::Drive;
        cfg.allows_app_quit = allows_app_quit;
        cfg.takeover_cooldown_secs = 0.05;
        cfg.owner_token = owner_token.map(str::to_string);
        let mut client = Client::new(cfg, client_end, backends);
        let push_count = Arc::new(AtomicUsize::new(0));
        let flush_count = Arc::new(AtomicUsize::new(0));
        client.set_voice_output(Box::new(FlushCounter {
            pushed: Arc::clone(&push_count),
            flushed: Arc::clone(&flush_count),
        }));

        let token_owned = owner_token.map(str::to_string);
        let mut peer_bg = peer;
        let handle = std::thread::spawn(move || {
            let Some(Incoming::Text(raw)) = peer_bg.recv(Duration::from_secs(2)).unwrap() else {
                panic!("missing session.create");
            };
            let env: Envelope = serde_json::from_str(&raw).unwrap();
            assert_eq!(env.kind, ev::SESSION_CREATE);
            let caps: Vec<String> = env.data["capabilities"]
                .as_array()
                .unwrap()
                .iter()
                .filter_map(|v| v.as_str().map(str::to_string))
                .collect();
            let mut created = json!({ "session": "s_quit", "brain": "freefall/0.2" });
            if answer_owner_proof
                && let (Some(tok), Some(nonce)) = (token_owned.as_deref(), env.data["owner_nonce"].as_str())
            {
                created["owner_proof"] = json!(owner::proof(tok, owner::Role::Brain, nonce));
            }
            send_brain_event(&mut peer_bg, ev::SESSION_CREATED, created);
            (peer_bg, caps)
        });
        let start_res = client.start(Duration::from_secs(2));
        if owner_token.is_some() && !answer_owner_proof {
            assert!(start_res.is_err(), "unverified owner handshake must fail start()");
        } else {
            start_res.unwrap();
        }
        let (peer_back, caps) = handle.join().unwrap();
        (client, peer_back, handles, caps, push_count, flush_count)
    }

    // 2. Capability cases
    for c in &fixture.capability_cases {
        assert_eq!(c.rule, "R-QUIT-01", "{}", c.id);
        let tok = if !c.has_owner_token {
            None
        } else if c.blank_owner_token {
            Some("   ")
        } else {
            Some("owner-contract-token")
        };
        let (_client, _peer, _handles, caps, _pushes, _flushes) = start_client(c.allows_app_quit, tok, tok.is_some());
        assert_eq!(
            caps.iter().any(|cap| cap == ev::APP_QUIT),
            c.expect_advertised,
            "{}: caps={caps:?}",
            c.id
        );
    }

    // 3. Fail-closed client gate cases
    for c in &fixture.client_gate_cases {
        assert_eq!(c.rule, "R-QUIT-01", "{}", c.id);
        let has_token = c.has_owner_token.unwrap_or(c.owner_verified);
        let tok = if has_token { Some("owner-contract-token") } else { None };
        let (mut client, mut peer, handles, _caps, _push_count, flush_count) =
            start_client(c.allows_app_quit, tok, c.owner_verified);
        let _ = drain_text_envelopes(&mut peer);

        // Pre-hold a key so we verify silent release only on accepted app.quit.
        let hold_shift = PlannedEvent::KeyDown { key: "shift".into() };
        handles.held.borrow_mut().apply(&hold_shift);
        if c.stopped {
            client.send_user_stop().unwrap();
            let _ = drain_text_envelopes(&mut peer);
            flush_count.store(0, Ordering::Relaxed);
            handles.held.borrow_mut().apply(&hold_shift);
        }
        if c.screens_asleep {
            client.set_display_asleep(true);
            let _ = drain_text_envelopes(&mut peer);
            flush_count.store(0, Ordering::Relaxed);
            handles.held.borrow_mut().apply(&hold_shift);
        }
        if c.takeover_active {
            client
                .final_gate()
                .record_interrupt_with_takeover(client.now(), false, true);
        }

        send_brain_event(&mut peer, ev::APP_QUIT, c.data.clone());
        let ev = client.pump(Duration::from_millis(200)).unwrap();
        let accepted = matches!(ev, Some(BrainEvent::AppQuit(_)));
        assert_eq!(accepted, c.expect_accept, "{}: got {ev:?}", c.id);

        let flushed = flush_count.load(Ordering::Relaxed) > 0;
        assert_eq!(flushed, c.expect_voice_flushed, "{}: flush mismatch", c.id);

        let released = handles.held.borrow().is_empty();
        // When `screens_asleep` is true, `R-LIFE-01` (`on_screen_unavailable_transition`)
        // independently releases held keys during `pump()` even though `app.quit` is rejected.
        if !c.screens_asleep {
            assert_eq!(released, c.expect_input_released, "{}: held release mismatch", c.id);
        }

        let (_receipts, nacks) = drain_receipts_and_nacks(&mut peer);
        assert_eq!(!nacks.is_empty(), c.expect_nack_sent, "{}: nacks={nacks:?}", c.id);

        // Duplicate back-to-back app.quit frame on an already-accepted session must coalesce (dropped).
        if c.expect_accept {
            send_brain_event(&mut peer, ev::APP_QUIT, c.data.clone());
            let dup = client.pump(Duration::from_millis(100)).unwrap();
            assert!(dup.is_none(), "{}: duplicate app.quit must be coalesced", c.id);
        }
    }

    // 4. Takeover recovery & post-app.quit audio/command fencing & start() state reset.
    {
        let (mut client, mut peer, _handles, _caps, push_count, _flush_count) =
            start_client(true, Some("owner-contract-token"), true);
        let _ = drain_text_envelopes(&mut peer);

        // stop_live_task() sets both sticky `interrupted` (for runner.rs) and transient `takeover_pending`.
        client.stop_live_task().unwrap();
        let _ = drain_text_envelopes(&mut peer);
        assert!(client.interrupted());

        // Even after cooldown expires, `takeover_pending` still blocks app.quit until a new turn/Listening boundary.
        std::thread::sleep(Duration::from_millis(80));
        send_brain_event(&mut peer, ev::APP_QUIT, json!({ "reason": "user_request" }));
        assert!(
            client.pump(Duration::from_millis(100)).unwrap().is_none(),
            "app.quit must fail closed while takeover_pending is still set"
        );

        // Brain returns to Listening -> clears takeover_pending while preserving sticky `interrupted`.
        send_brain_event(&mut peer, ev::LABEL_UPDATED, json!({ "label": "Listening" }));
        assert!(matches!(
            client.pump(Duration::from_millis(100)).unwrap(),
            Some(BrainEvent::Label(_))
        ));
        assert!(client.interrupted(), "sticky interrupted must stay true for runner.rs");

        // Now app.quit succeeds cleanly on the same Live session!
        send_brain_event(&mut peer, ev::APP_QUIT, json!({ "reason": "user_request" }));
        assert!(matches!(
            client.pump(Duration::from_millis(100)).unwrap(),
            Some(BrainEvent::AppQuit(_))
        ));

        // After app.quit is accepted, trailing VoiceOut frames and Commands must be ignored silently.
        let voice_frame = freefall_client_core::media::encode(
            freefall_client_core::media::MediaKind::VoiceOut,
            1.0,
            1,
            &[1, 2, 3, 4],
        );
        peer.send_binary(voice_frame).unwrap();
        assert!(client.pump(Duration::from_millis(50)).unwrap().is_none());
        assert_eq!(push_count.load(Ordering::Relaxed), 0);
        assert_eq!(client.voice_frames_received(), 0);

        send_brain_event(
            &mut peer,
            ev::COMMANDS,
            json!({ "cmds": [{ "cmd_id": "c_post_quit", "line": "wait 10" }] }),
        );
        let _ = client.pump(Duration::from_millis(50)).unwrap();
        let (receipts, nacks) = drain_receipts_and_nacks(&mut peer);
        assert!(
            receipts.is_empty() && nacks.is_empty(),
            "post-quit commands must not run"
        );

        // A fresh start() resets brain_verified, app_quit_dispatched, and takeover_pending cleanly.
        let mut peer_bg = peer;
        let handle = std::thread::spawn(move || {
            let Some(Incoming::Text(raw)) = peer_bg.recv(Duration::from_secs(2)).unwrap() else {
                panic!("missing second session.create");
            };
            let env: Envelope = serde_json::from_str(&raw).unwrap();
            let nonce = env.data["owner_nonce"].as_str().unwrap();
            let proof = owner::proof("owner-contract-token", owner::Role::Brain, nonce);
            send_brain_event(
                &mut peer_bg,
                ev::SESSION_CREATED,
                json!({ "session": "s_quit_2", "brain": "freefall/0.2", "owner_proof": proof }),
            );
            peer_bg
        });
        client.start(Duration::from_secs(2)).unwrap();
        let mut peer = handle.join().unwrap();
        send_brain_event(&mut peer, ev::APP_QUIT, json!({ "reason": "user_request" }));
        assert!(
            matches!(
                client.pump(Duration::from_millis(100)).unwrap(),
                Some(BrainEvent::AppQuit(_))
            ),
            "fresh start() must reset app_quit_dispatched"
        );
    }

    // 5. parity_matrix.json must register CAP-QUIT-01 as implemented on both macOS and Windows.
    let matrix: Value = load_contract_json("parity_matrix.json");
    let cap = matrix["capabilities"]
        .as_array()
        .unwrap()
        .iter()
        .find(|c| c["id"] == "CAP-QUIT-01")
        .expect("parity_matrix.json missing CAP-QUIT-01");
    assert_eq!(cap["rule"], "R-QUIT-01");
    assert_eq!(cap["macos"]["status"], "implemented");
    assert_eq!(cap["windows"]["status"], "implemented");
}

#[test]
fn windows_drive_post_own_floating_window_emits_structured_reason_only_on_zero_delivery() {
    use std::cell::RefCell;
    use std::collections::VecDeque;
    use std::rc::Rc;

    type ScriptedPostOutcome = (bool, Result<&'static str, String>);

    struct ScriptedPostInput {
        outcomes: Rc<RefCell<VecDeque<ScriptedPostOutcome>>>,
        posted_at: Option<Instant>,
        posted_via: Option<&'static str>,
    }

    impl freefall_client_core::backend::Input for ScriptedPostInput {
        fn name(&self) -> &'static str {
            "win32"
        }

        fn post(
            &mut self,
            _events: &[PlannedEvent],
            _mode: Mode,
            _target: Option<TargetBinding>,
        ) -> Result<&'static str, String> {
            self.posted_at = None;
            self.posted_via = None;
            let (mark_posted, res) = self
                .outcomes
                .borrow_mut()
                .pop_front()
                .expect("unexpected extra Input::post call");
            if mark_posted {
                self.posted_at = Some(Instant::now());
                self.posted_via = Some("hid-events");
            }
            res
        }

        fn take_posted_at(&mut self) -> Option<Instant> {
            self.posted_at.take()
        }

        fn take_posted_via(&mut self) -> Option<&'static str> {
            self.posted_via.take()
        }
    }

    let outcomes = Rc::new(RefCell::new(VecDeque::from([
        (false, Err("off_target_window: own_floating_window".into())),
        (false, Err("off_target_window: hit".into())),
        (true, Err("off_target_window: own_floating_window".into())),
    ])));

    let (client_tx, mut peer) = mem_pair();
    let (mut backends, _handles) = fakes::backends();
    backends.input = Box::new(ScriptedPostInput {
        outcomes: Rc::clone(&outcomes),
        posted_at: None,
        posted_via: None,
    });
    let mut cfg = ClientConfig::new("stardive-windows/0.1");
    cfg.mode = Mode::Drive;
    cfg.platform = Some("windows".into());
    cfg.confirm_risky = false;
    let mut client = Client::new(cfg, client_tx, backends);

    let peer_handle = std::thread::spawn(move || {
        let Some(Incoming::Text(_)) = peer.recv(Duration::from_secs(2)).unwrap() else {
            panic!("expected session.create");
        };
        send_brain_event(
            &mut peer,
            ev::SESSION_CREATED,
            json!({ "session": "s_own_float_post", "brain": "freefall/0.2" }),
        );
        peer
    });
    client.start(Duration::from_secs(2)).unwrap();
    let mut peer = peer_handle.join().unwrap();
    assert!(client.capture_once().unwrap());
    let _ = drain_text_envelopes(&mut peer);

    // 1. Zero-delivery own_floating_window sentinel normalizes error to "off_target_window"
    // and emits observed.reason = "own_floating_window" (1:1 with macOS).
    send_brain_event(
        &mut peer,
        ev::COMMANDS,
        json!({ "cmds": [{ "cmd_id": "c_own_zero", "line": "click 100 100", "frame_seq": 1, "mode": "drive" }] }),
    );
    client.pump(Duration::from_millis(200)).unwrap();
    let (receipts, _) = drain_receipts_and_nacks(&mut peer);
    assert_eq!(receipts.len(), 1);
    let r = &receipts[0].1;
    assert_eq!(r["ok"], false);
    assert_eq!(r["error"], "off_target_window");
    assert_eq!(r["observed"]["via"], "none");
    assert_eq!(r["observed"]["posted"], "0");
    assert_eq!(r["observed"]["reason"], "own_floating_window");

    // 2. Ordinary off_target_window refusal does NOT attach own_floating_window reason.
    send_brain_event(
        &mut peer,
        ev::COMMANDS,
        json!({ "cmds": [{ "cmd_id": "c_plain_off", "line": "click 100 100", "frame_seq": 1, "mode": "drive" }] }),
    );
    client.pump(Duration::from_millis(200)).unwrap();
    let (receipts, _) = drain_receipts_and_nacks(&mut peer);
    assert_eq!(receipts.len(), 1);
    let r = &receipts[0].1;
    assert_eq!(r["ok"], false);
    assert_eq!(r["error"], "off_target_window: hit");
    assert_eq!(r["observed"]["via"], "none");
    assert_eq!(r["observed"]["posted"], "0");
    assert!(r["observed"].get("reason").is_none());

    // 3. Partial delivery (at least one OS event posted before failure) must NEVER
    // emit via="none", posted="0", or reason="own_floating_window".
    send_brain_event(
        &mut peer,
        ev::COMMANDS,
        json!({ "cmds": [{ "cmd_id": "c_own_partial", "line": "click 100 100", "frame_seq": 1, "mode": "drive" }] }),
    );
    client.pump(Duration::from_millis(200)).unwrap();
    let (receipts, _) = drain_receipts_and_nacks(&mut peer);
    assert_eq!(receipts.len(), 1);
    let r = &receipts[0].1;
    assert_eq!(r["ok"], false);
    assert_eq!(r["observed"]["via"], "hid-events");
    assert_eq!(r["observed"]["posted"], "unknown");
    assert!(r["observed"].get("reason").is_none());
}

#[test]
fn windows_drive_blocking_own_window_vetoes_before_gate4_and_scopes_to_drive_pointer() {
    use std::cell::{Cell, RefCell};
    use std::rc::Rc;

    use freefall_client_core::ax_guard::AxReadOutcome;
    use freefall_client_core::safety::ConfirmPolicy;

    struct UnavailableAx {
        review_calls: Rc<Cell<usize>>,
    }

    impl freefall_client_core::backend::Accessibility for UnavailableAx {
        fn tree(
            &mut self,
            _target: TargetBinding,
            _region: [f64; 4],
            _frame: [u32; 2],
        ) -> Result<Vec<freefall_client_core::privacy::AxNode>, String> {
            Ok(vec![])
        }

        fn act(
            &mut self,
            _target: TargetBinding,
            _element: &freefall_client_core::protocol::AxElement,
            _action: &freefall_client_core::backend::AxAction,
        ) -> Result<&'static str, String> {
            Ok("ax-press")
        }

        fn review_point(&mut self, _x: f64, _y: f64, _target: Option<TargetBinding>) -> AxReadOutcome {
            self.review_calls.set(self.review_calls.get() + 1);
            // Mirrors ax_guard.rs pass_through_failure_outcome() when Island is dragged.
            AxReadOutcome::Unavailable(-2)
        }
    }

    struct BlockingOwnInput {
        blocking: Rc<Cell<bool>>,
        posted: Rc<RefCell<Vec<PlannedEvent>>>,
        held: freefall_client_core::plan::Held,
        allow_bg: bool,
    }

    impl freefall_client_core::backend::Input for BlockingOwnInput {
        fn name(&self) -> &'static str {
            "win32"
        }

        fn screen_background(&self) -> bool {
            self.allow_bg
        }

        fn hits_blocking_own_window(&self, _events: &[PlannedEvent]) -> bool {
            self.blocking.get()
        }

        fn post(
            &mut self,
            events: &[PlannedEvent],
            mode: Mode,
            _target: Option<TargetBinding>,
        ) -> Result<&'static str, String> {
            for e in events {
                self.posted.borrow_mut().push(e.clone());
                self.held.apply(e);
            }
            Ok(if mode == Mode::Background {
                "pid-events"
            } else {
                "hid-events"
            })
        }

        fn held(&self) -> Vec<String> {
            self.held.names()
        }

        fn release_all(&mut self) -> Result<Vec<String>, String> {
            let names = self.held.names();
            self.held.clear();
            Ok(names)
        }
    }

    // Part 1: Drive mode with Gate 4 confirm_handoff enabled — blocking own window MUST veto
    // BEFORE Gate 4 so dragged Island / Settings never triggers a false confirmation modal.
    let review_calls = Rc::new(Cell::new(0));
    let blocking = Rc::new(Cell::new(true));
    let posted = Rc::new(RefCell::new(Vec::new()));
    let (client_tx, mut peer) = mem_pair();
    let (mut backends, _handles) = fakes::backends();
    backends.ax = Box::new(UnavailableAx {
        review_calls: Rc::clone(&review_calls),
    });
    backends.input = Box::new(BlockingOwnInput {
        blocking: Rc::clone(&blocking),
        posted: Rc::clone(&posted),
        held: Default::default(),
        allow_bg: false,
    });
    let mut cfg = ClientConfig::new("stardive-windows/0.1");
    cfg.mode = Mode::Drive;
    cfg.platform = Some("windows".into());
    cfg.confirm_risky = true;
    cfg.confirm = ConfirmPolicy::Defer;
    let mut client = Client::new(cfg, client_tx, backends);
    let peer_handle = std::thread::spawn(move || {
        let Some(Incoming::Text(_)) = peer.recv(Duration::from_secs(2)).unwrap() else {
            panic!("expected session.create");
        };
        send_brain_event(
            &mut peer,
            ev::SESSION_CREATED,
            json!({ "session": "s_pre_g4_own", "brain": "freefall/0.2" }),
        );
        peer
    });
    client.start(Duration::from_secs(2)).unwrap();
    let mut peer = peer_handle.join().unwrap();
    assert!(client.capture_once().unwrap());
    let _ = drain_text_envelopes(&mut peer);

    send_brain_event(
        &mut peer,
        ev::COMMANDS,
        json!({
            "cmds": [{
                "cmd_id": "c_dragged_island_click",
                "line": "click 200 40",
                "frame_seq": 1,
                "epoch": 0,
                "sensitive_intent": true,
                "confirm_handoff": true,
                "mode": "drive"
            }]
        }),
    );
    client.pump(Duration::from_millis(200)).unwrap();
    let (receipts, _) = drain_receipts_and_nacks(&mut peer);
    assert_eq!(receipts.len(), 1);
    let r = &receipts[0].1;
    assert_eq!(r["ok"], false);
    assert_eq!(r["error"], "off_target_window");
    assert_eq!(r["observed"]["via"], "none");
    assert_eq!(r["observed"]["posted"], "0");
    assert_eq!(r["observed"]["reason"], "own_floating_window");
    assert_eq!(
        review_calls.get(),
        0,
        "blocking own window must veto before Gate 4 so UIA Unavailable(-2) never raises a confirm modal"
    );
    assert!(posted.borrow().is_empty(), "zero OS input must be posted");

    // Keyboard commands in Drive mode must NOT be rejected by hits_blocking_own_window.
    send_brain_event(
        &mut peer,
        ev::COMMANDS,
        json!({ "cmds": [{ "cmd_id": "c_drive_key", "line": "press a", "mode": "drive" }] }),
    );
    client.pump(Duration::from_millis(200)).unwrap();
    let (receipts, _) = drain_receipts_and_nacks(&mut peer);
    assert_eq!(receipts.len(), 1);
    assert_eq!(receipts[0].1["ok"], true);
    assert!(!posted.borrow().is_empty());

    // Part 2: Background mode must NOT trigger Drive own_floating_window pre-Gate-4 fence.
    let bg_posted = Rc::new(RefCell::new(Vec::new()));
    let (bg_tx, mut bg_peer) = mem_pair();
    let (mut bg_backends, _bg_handles) = fakes::backends();
    bg_backends.input = Box::new(BlockingOwnInput {
        blocking: Rc::new(Cell::new(true)),
        posted: Rc::clone(&bg_posted),
        held: Default::default(),
        allow_bg: true,
    });
    let tok = "bg-owner-token-0123456789abcdef";
    let mut bg_cfg = ClientConfig::new("stardive-windows/0.1");
    bg_cfg.mode = Mode::Background;
    bg_cfg.platform = Some("windows".into());
    bg_cfg.owner_token = Some(tok.into());
    bg_cfg.confirm_risky = false;
    let mut bg_client = Client::new(bg_cfg, bg_tx, bg_backends);
    let bg_peer_handle = std::thread::spawn(move || {
        let Some(Incoming::Text(raw)) = bg_peer.recv(Duration::from_secs(2)).unwrap() else {
            panic!("expected session.create");
        };
        let env: Envelope = serde_json::from_str(&raw).unwrap();
        let nonce = env.data["owner_nonce"].as_str().unwrap();
        let proof = freefall_client_core::owner::proof(tok, freefall_client_core::owner::Role::Brain, nonce);
        send_brain_event(
            &mut bg_peer,
            ev::SESSION_CREATED,
            json!({ "session": "s_bg_own", "brain": "freefall/0.2", "owner_proof": proof }),
        );
        bg_peer
    });
    bg_client.start(Duration::from_secs(2)).unwrap();
    let mut bg_peer = bg_peer_handle.join().unwrap();
    assert!(bg_client.capture_once().unwrap());
    let _ = drain_text_envelopes(&mut bg_peer);

    send_brain_event(
        &mut bg_peer,
        ev::COMMANDS,
        json!({ "cmds": [{ "cmd_id": "c_bg_click", "line": "click 200 40", "frame_seq": 1, "mode": "background" }] }),
    );
    bg_client.pump(Duration::from_millis(200)).unwrap();
    let (receipts, _) = drain_receipts_and_nacks(&mut bg_peer);
    assert_eq!(receipts.len(), 1);
    assert_eq!(receipts[0].1["ok"], true);
    assert!(!bg_posted.borrow().is_empty());
}

#[test]
fn post_input_frame_receipt_contract() {
    let file: Value = load_contract_json("post_input_frame_cases.json");
    assert_eq!(file["schema"], 1);
    let grace = file["grace_ms"].as_u64().unwrap();
    assert_eq!(grace, 50);
    let posted = file["posted_ms"].as_u64().unwrap();
    let cases = file["cases"].as_array().unwrap();
    let mut ids = BTreeSet::new();
    assert_eq!(cases.len(), 13);
    for row in cases {
        let id = row["id"].as_str().unwrap();
        assert!(ids.insert(id));
        let age = row["age_ms"].as_u64().unwrap();
        let timely = row["meta_ms"].as_u64().is_some_and(|t| (age..=grace).contains(&t));
        let after_input = row["captured_ms"].as_u64().is_some_and(|t| t >= posted);
        let same_frame = row["invalidate"].is_null() && age < grace;
        assert_eq!(row["ready"], timely && after_input && same_frame, "{id}");
    }
}

#[test]
fn live_confirmation_ordering_contract() {
    let file: Value = load_contract_json("live_confirmation_cases.json");
    assert_eq!(file["schema"], 1);
    assert_eq!(file["onset_packets"], 5);
    let cases = file["cases"].as_array().expect("reply cases");
    let mut ids = BTreeSet::new();
    for row in cases {
        assert!(ids.insert(row["id"].as_str().expect("case id")));
        let same_question = row["initial_prompt"] == true && row["new_prompt_after"].is_null();
        assert_eq!(
            row["clicks"],
            if same_question && row["reply"] == "确认" {
                1
            } else {
                0
            }
        );
        assert_eq!(row["pending"], !same_question);
    }
    assert_eq!(ids.len(), 7);
    assert_eq!(file["upload"]["close_code"], 4400);
    assert_eq!(file["upload"]["diagnostics"], 1);
    assert_eq!(file["upload"]["allow_raw_reason"], false);
}
