import Foundation
import FreefallCore
import Testing

@Suite("Brain<->Client Shared Contract Fixtures")
struct ClientContractTests {
    // MARK: - Fixture Models

    private struct PendingFile: Decodable {
        let schema: Int
        let about: [String]
        let cases: [PendingEntry]
    }

    private struct PendingEntry: Decodable, Equatable {
        let suite: String
        let id: String
        let rule: String
        let reason: String
    }

    private struct Gate1File: Decodable {
        let schema: Int
        let description: String
        let cases: [Gate1Case]
    }

    private struct Gate1Case: Decodable {
        let id: String
        let rule: String
        let cooldown_s: Double
        let steps: [Gate1Step]
        let expect_stats: Gate1ExpectedStats
    }

    private struct Gate1Step: Decodable {
        let op: String
        let ts: Double?
        let advance_epoch: Bool?
        let physical_takeover: Bool?
        let cooldown_s: Double?
        let frame_ts: Double?
        let captured_ts: Double?
        let epoch: Int?
        let record_epoch: Bool?
        let now_ts: Double?
        let readonly_mode: Bool?
        let is_mutating: Bool?
        let target_valid: Bool?
        let target_refusal_error: String?
        let surface_mutated: Bool?
        let high_risk_error: String?
        let wait_ms: Int?
        let elapsed_credit_ms: Double?
        let expect: Gate1ExpectedVerdict?
        let expect_epoch_floor: Int?
        let expect_state: Gate1ExpectedState?
    }

    private struct Gate1ExpectedVerdict: Decodable {
        let verdict: String
        let gate: String?
        let error: String?
        let detail: String?
        let remaining_wait_ms: Int?
    }

    private struct Gate1CooldownCheck: Decodable {
        let ts: Double
        let expected: Bool
    }

    private struct Gate1ExpectedState: Decodable {
        let min_accepted_epoch: Int?
        let last_interrupt_ts: Double?
        let has_observed_epoch: Bool?
        let in_cooldown_at: Gate1CooldownCheck?
    }

    private struct Gate1ExpectedStats: Decodable, Equatable {
        let total_actions_evaluated: Int
        let actions_allowed: Int
        let vetoed_gate1_temporal_epoch: Int
        let vetoed_gate2_readonly_or_target: Int
        let vetoed_gate3_surface_mutation: Int
        let vetoed_gate4_high_risk: Int
        let annotations_evaluated: Int
        let annotations_vetoed: Int
        let wait_credits_applied: Int
        let interrupts_recorded: Int
    }

    private struct ArbiterFile: Decodable {
        let schema: Int
        let description: String
        let cases: [ArbiterCase]
    }

    private struct ArbiterCase: Decodable {
        let id: String
        let rule: String
        let tolerance: String
        let events: [ArbiterEvent]
        let expect_decisions: [String]
        let expect_stopped: Bool
    }

    private struct ArbiterEvent: Decodable {
        let kind: String
        let t: Double
        let x: Int?
        let y: Int?
        let busy: Bool
        let ours: Bool
    }

    private struct KeysFile: Decodable {
        let schema: Int
        let description: String
        let cases: [KeysCase]
    }

    private struct KeysCase: Decodable {
        let id: String
        let rule: String
        let kind: String
        let input: String
        let expect_key: String?
        let expect_combo: [String]?
    }

    private struct ErrorCodesFile: Decodable {
        let schema: Int
        let description: String
        let codes: [ErrorCodeEntry]
        let rust_client_probes: [ClientReceiptProbe]
    }

    private struct ErrorCodeEntry: Decodable {
        let code: String
        let origin: String
        let delivery: String
        let in_seed_trace_errors: Bool
        let in_protocol_x_client_errors: Bool
        let requires_confirm_token: Bool
        let summary: String
    }

    private struct ClientReceiptProbe: Decodable {
        let id: String
        let rule: String
        let setup_cmd: WireCommand?
        let cmd: WireCommand
    }

    private struct PlatformParamsFile: Decodable {
        struct SharedInvariants: Decodable {
            let max_type_chars: Int
            let max_wait_ms: Int
            let max_open_chars: Int
            let scroll_px_per_line: Int
            let double_esc_window_s: Double
            let roi_patch_radius_px: Int
            let frame_stale_ms: Double
            let min_frame_ring_capacity: Int
            let drag_min_steps: Int
            let drag_max_steps: Int
            let drag_px_per_step: Int
            let drag_drive_settle_ms: Int
            let drag_drive_step_ms: Int
            let drag_drive_long_step_ms: Int
            let drag_background_settle_ms: Int
            let drag_background_step_ms: Int
            let timed_keys_min_ms: Int
            let timed_keys_max_key_ms: Int
            let timed_keys_max_total_ms: Int
            let timed_keys_max_concurrent: Int
            let timed_keys_max_segments: Int
            let timed_keys_whitelist: [String]
        }
        struct TypingMac: Decodable {
            let chunk_size: Int
        }
        struct TypingGroup: Decodable {
            let macos: TypingMac
        }
        struct Adaptations: Decodable {
            let typing: TypingGroup
        }
        let schema: Int
        let description: String
        let shared_invariants: SharedInvariants
        let platform_adaptations: Adaptations
    }

    private struct PlanFile: Decodable {
        struct PlanMapping: Decodable {
            let shot_w: Int
            let shot_h: Int
            let display_x: Double
            let display_y: Double
            let display_w: Double
            let display_h: Double
        }
        struct ExpectedEvent: Decodable {
            let kind: String
            let x: Double?
            let y: Double?
            let button: String?
            let key: String?
            let dx: Int?
            let dy: Int?
            let ms: Int?
        }
        struct ExpectedDrag: Decodable {
            let settle_ms: Int
            let move_steps: Int
            let step_ms: Int
            let start: [Double]
            let waypoints: [[Double]]?
            let end: [Double]
        }
        struct PlanCase: Decodable {
            let id: String
            let rule: String
            let mode: String
            let lines: [String]?
            let type_text: String?
            let expect_events: [ExpectedEvent]?
            let expect_drag: ExpectedDrag?
            let expect_type_chunks: [String]?
        }
        let schema: Int
        let description: String
        let mapping: PlanMapping
        let cases: [PlanCase]
    }

    private struct ClientStateFile: Decodable {
        struct StateCase: Decodable {
            let id: String
            let client_state: ClientState
        }
        let schema: Int
        let cases: [StateCase]
    }

    private struct ParityMatrixFile: Decodable {
        struct Side: Decodable {
            let status: String
        }
        struct Capability: Decodable {
            let id: String
            let macos: Side
            let windows: Side
        }
        let schema: Int
        let capabilities: [Capability]
    }

    private struct BudgetParamsFile: Decodable {
        struct Budget: Decodable {
            let default_max_tokens: Int
            let allowed_presets: [Int]
        }
        let schema: Int
        let token_budget: Budget
    }

    // MARK: - Pending Discipline Tracker

    private struct CaseKey: Hashable, CustomStringConvertible {
        let suite: String
        let id: String
        var description: String { "\(suite)::\(id)" }
    }

    private struct PendingTracker {
        private let entries: [CaseKey: PendingEntry]
        private var seen: Set<CaseKey> = []
        private(set) var unlistedDivergences: [String] = []
        private(set) var stalePendingEntries: [String] = []

        init(pending: PendingFile, allowedSuites: Set<String>) throws {
            #expect(pending.schema == 1)
            #expect(!pending.about.isEmpty)
            var map: [CaseKey: PendingEntry] = [:]
            for entry in pending.cases {
                guard allowedSuites.contains(entry.suite) else { continue }
                #expect(!entry.rule.isEmpty && !entry.reason.isEmpty)
                let key = CaseKey(suite: entry.suite, id: entry.id)
                #expect(map[key] == nil, "Duplicate entry in pending_swift.json: \(key)")
                map[key] = entry
            }
            self.entries = map
        }

        mutating func record(suite: String, id: String, mismatch: String?) {
            let key = CaseKey(suite: suite, id: id)
            seen.insert(key)
            if entries[key] != nil {
                if mismatch == nil {
                    stalePendingEntries.append("\(key) now matches contract; remove it from pending_swift.json")
                }
            } else if let mismatch {
                unlistedDivergences.append("\(key): \(mismatch)")
            }
        }

        func unknownPendingKeys() -> [CaseKey] {
            entries.keys.filter { !seen.contains($0) }.sorted { $0.description < $1.description }
        }
    }

    // MARK: - Helpers

    private static var repoRoot: URL {
        URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
    }

    private static var contractDir: URL {
        repoRoot.appendingPathComponent("protocol/client-contract")
    }

    private static func load<T: Decodable>(_ filename: String, as type: T.Type = T.self) throws -> T {
        let url = contractDir.appendingPathComponent(filename)
        let data = try Data(contentsOf: url)
        return try JSONDecoder().decode(T.self, from: data)
    }

    private static func compareVerdict(_ actual: FinalReviewVerdict, _ expected: Gate1ExpectedVerdict) -> String? {
        switch (actual, expected.verdict) {
        case (.allow(let remaining), "allow"):
            guard remaining == expected.remaining_wait_ms else {
                return "expected allow(remaining_wait_ms=\(String(describing: expected.remaining_wait_ms))), got \(String(describing: remaining))"
            }
            return nil
        case (.veto(let gate, let error, let detail), "veto"):
            if let expGate = expected.gate, gate.rawValue != expGate {
                return "expected gate \(expGate), got \(gate.rawValue)"
            }
            if let expError = expected.error, error != expError {
                return "expected error \(expError), got \(error)"
            }
            if let expDetail = expected.detail, detail != expDetail {
                return "expected detail \(expDetail), got \(detail)"
            }
            return nil
        default:
            return "expected verdict \(expected.verdict), got \(actual)"
        }
    }

    private static func compareGateState(_ gate: FinalReviewGate, _ expected: Gate1ExpectedState) -> String? {
        if let expEpoch = expected.min_accepted_epoch, gate.minAcceptedEpoch != expEpoch {
            return "expected minAcceptedEpoch=\(expEpoch), got \(gate.minAcceptedEpoch)"
        }
        if let expTs = expected.last_interrupt_ts, abs(gate.lastInterruptTs - expTs) > 1e-9 {
            return "expected lastInterruptTs=\(expTs), got \(gate.lastInterruptTs)"
        }
        if let expObs = expected.has_observed_epoch, gate.hasObservedEpoch != expObs {
            return "expected hasObservedEpoch=\(expObs), got \(gate.hasObservedEpoch)"
        }
        if let cd = expected.in_cooldown_at, gate.inTakeoverCooldown(at: cd.ts) != cd.expected {
            return "expected inTakeoverCooldown(at: \(cd.ts)) == \(cd.expected)"
        }
        return nil
    }

    private static func evaluateGate1Case(_ c: Gate1Case) -> String? {
        #expect(!c.rule.isEmpty)
        let gate = FinalReviewGate(takeoverCooldownSeconds: c.cooldown_s)
        for (idx, step) in c.steps.enumerated() {
            switch step.op {
            case "action":
                let ctx = ActionReviewContext(
                    frameTs: step.frame_ts,
                    capturedTs: step.captured_ts,
                    epoch: step.epoch,
                    nowTs: step.now_ts,
                    readonlyMode: step.readonly_mode ?? false,
                    isMutating: step.is_mutating ?? true,
                    targetValid: step.target_valid ?? true,
                    targetRefusalError: step.target_refusal_error ?? "stale_target",
                    surfaceMutated: step.surface_mutated ?? false,
                    highRiskError: step.high_risk_error,
                    waitMs: step.wait_ms,
                    elapsedCreditMs: step.elapsed_credit_ms
                )
                let verdict = gate.evaluateAction(ctx)
                if let exp = step.expect, let err = compareVerdict(verdict, exp) {
                    return "step[\(idx)] action: \(err)"
                }
            case "annotation":
                let verdict = gate.evaluateAnnotation(
                    frameTs: step.frame_ts,
                    capturedTs: step.captured_ts,
                    epoch: step.epoch
                )
                if let exp = step.expect, let err = compareVerdict(verdict, exp) {
                    return "step[\(idx)] annotation: \(err)"
                }
            case "check_gate1":
                let verdict = gate.checkTemporalAndEpoch(
                    frameTs: step.frame_ts,
                    capturedTs: step.captured_ts,
                    epoch: step.epoch,
                    recordEpoch: step.record_epoch ?? true
                )
                if let exp = step.expect, let err = compareVerdict(verdict, exp) {
                    return "step[\(idx)] check_gate1: \(err)"
                }
            case "interrupt":
                guard let ts = step.ts else { return "step[\(idx)] interrupt missing ts" }
                _ = gate.recordInterrupt(
                    at: ts,
                    advanceEpoch: step.advance_epoch ?? true,
                    physicalTakeover: step.physical_takeover ?? false
                )
            case "physical_activity":
                guard let ts = step.ts else { return "step[\(idx)] physical_activity missing ts" }
                gate.recordPhysicalActivity(at: ts)
            case "advance_epoch_floor":
                let floor = gate.advanceEpochFloor()
                if let expFloor = step.expect_epoch_floor, floor != expFloor {
                    return "step[\(idx)] advanceEpochFloor expected \(expFloor), got \(floor)"
                }
            case "reset_live":
                gate.resetEpochForNewLiveRun()
            case "set_cooldown":
                guard let cd = step.cooldown_s else { return "step[\(idx)] set_cooldown missing cooldown_s" }
                gate.setTakeoverCooldown(cd)
            default:
                return "step[\(idx)] unknown op \(step.op)"
            }
            if let expState = step.expect_state, let err = compareGateState(gate, expState) {
                return "step[\(idx)] state: \(err)"
            }
        }
        let s = gate.stats
        let actualStats = Gate1ExpectedStats(
            total_actions_evaluated: s.totalActionsEvaluated,
            actions_allowed: s.actionsAllowed,
            vetoed_gate1_temporal_epoch: s.vetoedGate1TemporalEpoch,
            vetoed_gate2_readonly_or_target: s.vetoedGate2ReadOnlyOrTarget,
            vetoed_gate3_surface_mutation: s.vetoedGate3SurfaceMutation,
            vetoed_gate4_high_risk: s.vetoedGate4HighRisk,
            annotations_evaluated: s.annotationsEvaluated,
            annotations_vetoed: s.annotationsVetoed,
            wait_credits_applied: s.waitCreditsApplied,
            interrupts_recorded: s.interruptsRecorded
        )
        if actualStats != c.expect_stats {
            return "stats mismatch: expected \(c.expect_stats), got \(actualStats)"
        }
        return nil
    }

    private static func decisionName(_ d: InputArbiter.Decision) -> String {
        switch d {
        case .ignore: return "ignore"
        case .interrupt: return "interrupt"
        case .killAll: return "kill_all"
        }
    }

    private static func evaluateArbiterCase(_ c: ArbiterCase) -> String? {
        #expect(!c.rule.isEmpty)
        guard let tolerance = PointerTolerance(rawValue: c.tolerance) else {
            return "unknown PointerTolerance \(c.tolerance)"
        }
        var arbiter = InputArbiter(tolerance: tolerance)
        var decisions: [String] = []
        for (idx, ev) in c.events.enumerated() {
            let tag: Int64 = ev.ours ? StarDive.eventTag : 0
            let input: ObservedInput
            switch ev.kind {
            case "escape":
                input = ObservedInput(kind: .keyDown, keyCode: Keys.escapeKeyCode, userData: tag, time: ev.t)
            case "key_down":
                input = ObservedInput(kind: .keyDown, keyCode: 0, userData: tag, time: ev.t)
            case "key_up":
                input = ObservedInput(kind: .keyUp, keyCode: 0, userData: tag, time: ev.t)
            case "mouse_down":
                input = ObservedInput(
                    kind: .mouseDown, userData: tag, time: ev.t,
                    x: ev.x.map(Double.init), y: ev.y.map(Double.init)
                )
            case "mouse_up":
                input = ObservedInput(
                    kind: .mouseUp, userData: tag, time: ev.t,
                    x: ev.x.map(Double.init), y: ev.y.map(Double.init)
                )
            case "scroll":
                input = ObservedInput(
                    kind: .scroll, userData: tag, time: ev.t,
                    x: ev.x.map(Double.init), y: ev.y.map(Double.init)
                )
            case "mouse_move":
                input = ObservedInput(
                    kind: .mouseMove, userData: tag, time: ev.t,
                    x: ev.x.map(Double.init), y: ev.y.map(Double.init)
                )
            default:
                return "event[\(idx)] unknown kind \(ev.kind)"
            }
            decisions.append(decisionName(arbiter.observe(input, agentBusy: ev.busy)))
        }
        if decisions != c.expect_decisions {
            return "decisions expected \(c.expect_decisions), got \(decisions)"
        }
        if arbiter.killSwitch.stopped != c.expect_stopped {
            return "killSwitch.stopped expected \(c.expect_stopped), got \(arbiter.killSwitch.stopped)"
        }
        return nil
    }

    private static func evaluateKeysCase(_ c: KeysCase) -> String? {
        #expect(!c.rule.isEmpty)
        switch c.kind {
        case "normalize":
            let actual = Keys.normalize(c.input)
            if actual != c.expect_key {
                return "Keys.normalize(\(c.input.debugDescription)) expected \(String(describing: c.expect_key)), got \(String(describing: actual))"
            }
            for verb in ["press", "hold", "release"] {
                let parsed = CommandParser.parse("\(verb) \(c.input)")
                let cmdKey: String?
                switch (verb, parsed?.result) {
                case ("press", .command(.press(let keys))) where keys.count == 1:
                    cmdKey = keys[0]
                case ("hold", .command(.hold(let key))):
                    cmdKey = key
                case ("release", .command(.release(let key))):
                    cmdKey = key
                default:
                    cmdKey = nil
                }
                if cmdKey != c.expect_key {
                    return "CommandParser.parse(\"\(verb) \(c.input)\") expected \(String(describing: c.expect_key)), got \(String(describing: cmdKey))"
                }
            }
            return nil
        case "combo":
            let actual = Keys.parseCombo(c.input)
            if actual != c.expect_combo {
                return "Keys.parseCombo(\(c.input.debugDescription)) expected \(String(describing: c.expect_combo)), got \(String(describing: actual))"
            }
            let parsed = CommandParser.parse("press \(c.input)")
            let cmdCombo: [String]?
            if case .command(.press(let keys)) = parsed?.result {
                cmdCombo = keys
            } else {
                cmdCombo = nil
            }
            if cmdCombo != c.expect_combo {
                return "CommandParser.parse(\"press \(c.input)\") expected \(String(describing: c.expect_combo)), got \(String(describing: cmdCombo))"
            }
            return nil
        default:
            return "unknown keys_cases kind \(c.kind)"
        }
    }

    private static func swiftEventKind(_ kind: OSEvent.Kind) -> String {
        switch kind {
        case .mouseMove: return "mouse_move"
        case .mouseDrag: return "mouse_drag"
        case .mouseDown: return "mouse_down"
        case .mouseUp: return "mouse_up"
        case .scroll: return "scroll"
        case .keyDown: return "key_down"
        case .keyUp: return "key_up"
        case .unicode: return "unicode"
        case .sleep: return "sleep"
        }
    }

    private static func evaluatePlanCase(_ c: PlanFile.PlanCase, mapping: Mapping) -> String? {
        var held = HeldState()
        var events: [OSEvent] = []
        let bg = c.mode == "background"
        do {
            if let text = c.type_text {
                events.append(contentsOf: try EventPlanner.plan(.type(text: text), mapping: mapping, held: &held, backgroundPixels: bg))
            } else if let lines = c.lines {
                for raw in lines {
                    guard case .command(let cmd)? = CommandParser.parse(raw)?.result else {
                        return "CommandParser failed to parse \(raw.debugDescription)"
                    }
                    events.append(contentsOf: try EventPlanner.plan(cmd, mapping: mapping, held: &held, backgroundPixels: bg))
                }
            }
        } catch {
            return "EventPlanner threw \(error)"
        }

        if let expectedChunks = c.expect_type_chunks {
            let actualChunks = events.filter { $0.kind == .unicode }.compactMap(\.text)
            if actualChunks != expectedChunks {
                return "expected chunks \(expectedChunks), got \(actualChunks)"
            }
            return nil
        }

        if let exp = c.expect_drag {
            guard events.count >= 4 else { return "too few drag events: \(events.count)" }
            guard events[0].kind == .mouseMove, let sx = events[0].x, let sy = events[0].y,
                  abs(sx - exp.start[0]) <= 1e-6, abs(sy - exp.start[1]) <= 1e-6 else {
                return "drag start mismatch: \(events[0])"
            }
            if events[1].kind != .mouseDown { return "expected mouse_down at index 1" }
            if events[2].kind != .sleep || events[2].ms != exp.settle_ms {
                return "expected settle_ms=\(exp.settle_ms), got \(events[2].ms)"
            }
            guard let last = events.last, last.kind == .mouseUp, let ex = last.x, let ey = last.y,
                  abs(ex - exp.end[0]) <= 1e-6, abs(ey - exp.end[1]) <= 1e-6 else {
                return "drag end mismatch: \(String(describing: events.last))"
            }
            let mid = Array(events[3..<(events.count - 1)])
            let moves = mid.filter { $0.kind == .mouseDrag || $0.kind == .mouseMove }
            let sleeps = mid.filter { $0.kind == .sleep }
            if moves.count != exp.move_steps || sleeps.count != exp.move_steps {
                return "expected \(exp.move_steps) drag steps, got \(moves.count) moves / \(sleeps.count) sleeps"
            }
            let badSleeps = sleeps.map(\.ms).filter { $0 != exp.step_ms }
            if !badSleeps.isEmpty {
                return "expected step_ms=\(exp.step_ms), got \(badSleeps)"
            }
            if let waypoints = exp.waypoints {
                for wp in waypoints {
                    let hit = moves.contains { m in
                        guard let mx = m.x, let my = m.y else { return false }
                        return abs(mx - wp[0]) <= 1e-6 && abs(my - wp[1]) <= 1e-6
                    }
                    if !hit {
                        return "drag polyline missing waypoint \(wp)"
                    }
                }
            }
            return nil
        }

        if let expected = c.expect_events {
            guard events.count == expected.count else {
                return "expected \(expected.count) events, got \(events.count)"
            }
            for (actual, exp) in zip(events, expected) {
                let actualKind = Self.swiftEventKind(actual.kind)
                if actualKind != exp.kind { return "expected kind \(exp.kind), got \(actualKind)" }
                if let x = exp.x {
                    guard let ax = actual.x, abs(ax - x) <= 1e-6 else { return "expected x=\(x), got \(String(describing: actual.x))" }
                }
                if let y = exp.y {
                    guard let ay = actual.y, abs(ay - y) <= 1e-6 else { return "expected y=\(y), got \(String(describing: actual.y))" }
                }
                if let btn = exp.button, actual.button.rawValue != btn { return "expected button=\(btn), got \(actual.button.rawValue)" }
                if let key = exp.key, actual.key != key { return "expected key=\(key), got \(String(describing: actual.key))" }
                if let dx = exp.dx, actual.dx != dx { return "expected dx=\(dx), got \(actual.dx)" }
                if let dy = exp.dy, actual.dy != dy { return "expected dy=\(dy), got \(actual.dy)" }
                if let ms = exp.ms, actual.ms != ms { return "expected ms=\(ms), got \(actual.ms)" }
            }
            return nil
        }
        return "plan case \(c.id) missing expectation"
    }

    // MARK: - Tests

    @Test("Swift FreefallCore matches gate1_cases, arbiter_cases, keys_cases, plan_cases, and pending_swift.json")
    func swiftMatchesSharedClientContractFixtures() throws {
        let pendingFile: PendingFile = try Self.load("pending_swift.json")
        let gate1File: Gate1File = try Self.load("gate1_cases.json")
        let arbiterFile: ArbiterFile = try Self.load("arbiter_cases.json")
        let keysFile: KeysFile = try Self.load("keys_cases.json")
        let planFile: PlanFile = try Self.load("plan_cases.json")
        let errorCodesFile: ErrorCodesFile = try Self.load("error_codes.json")
        let paramsFile: PlatformParamsFile = try Self.load("platform_params.json")
        let stateFile: ClientStateFile = try Self.load("client_state_cases.json")
        let parityMatrix: ParityMatrixFile = try Self.load("parity_matrix.json")
        let budgetFile: BudgetParamsFile = try Self.load("budget_params.json")

        #expect(gate1File.schema == 1 && !gate1File.description.isEmpty)
        #expect(arbiterFile.schema == 1 && !arbiterFile.description.isEmpty)
        #expect(keysFile.schema == 1 && !keysFile.description.isEmpty)
        #expect(planFile.schema == 1 && !planFile.description.isEmpty)
        #expect(errorCodesFile.schema == 1 && !errorCodesFile.description.isEmpty)
        #expect(paramsFile.schema == 1 && !paramsFile.description.isEmpty)
        #expect(stateFile.schema == 1 && stateFile.cases.count >= 6)
        #expect(parityMatrix.schema == 1 && parityMatrix.capabilities.count >= 15)
        #expect(budgetFile.schema == 1 && budgetFile.token_budget.default_max_tokens == 0)
        #expect(gate1File.cases.count >= 12)
        #expect(arbiterFile.cases.count >= 10)
        #expect(keysFile.cases.count >= 20)
        #expect(planFile.cases.count >= 12)

        // Verify LiveActivity decodes optional epoch consistently with freefall-protocol.v1.json.
        let laData = Data(#"{"who":"agent","active":false,"interrupted":true,"cancel_actions":true,"epoch":7}"#.utf8)
        let la = try JSONDecoder().decode(LiveActivity.self, from: laData)
        #expect(la.epoch == 7 && la.cancel_actions == true)

        let specURL = Self.repoRoot.appendingPathComponent("protocol/freefall-protocol.v1.json")
        let specObj = try JSONSerialization.jsonObject(with: Data(contentsOf: specURL)) as? [String: Any]
        let specClientErrors = Set(specObj?["x-client-errors"] as? [String] ?? [])
        let specObservedVia = Set(specObj?["x-observed-via"] as? [String] ?? [])
        #expect(!specClientErrors.isEmpty)
        #expect(specObservedVia.count == 14)
        #expect(["none", "clipboard", "workspace", "ax-read", "ax-select-all"].allSatisfy { specObservedVia.contains($0) })

        var seenCodes: Set<String> = []
        var catalogXClientErrors: Set<String> = []
        for entry in errorCodesFile.codes {
            let validCode = !entry.code.isEmpty && entry.code.unicodeScalars.allSatisfy {
                ($0.value >= 97 && $0.value <= 122) || ($0.value >= 48 && $0.value <= 57) || $0 == "_"
            }
            #expect(validCode, "Non-canonical error code: \(entry.code)")
            #expect(seenCodes.insert(entry.code).inserted, "Duplicate error code: \(entry.code)")
            #expect(["client", "brain", "shared"].contains(entry.origin))
            #expect(["zero", "partial_or_posted", "zero_or_partial", "brain_internal"].contains(entry.delivery))
            #expect(entry.requires_confirm_token == (entry.code == "local_ax_guard_confirm"))
            #expect(!entry.summary.isEmpty && entry.summary.unicodeScalars.allSatisfy(\.isASCII))
            if entry.in_protocol_x_client_errors {
                catalogXClientErrors.insert(entry.code)
            }
        }
        #expect(catalogXClientErrors == specClientErrors)
        #expect(seenCodes.contains("screen_unavailable"))
        for probe in errorCodesFile.rust_client_probes {
            #expect(!probe.id.isEmpty && !probe.rule.isEmpty && !probe.cmd.cmd_id.isEmpty)
        }

        let inv = paramsFile.shared_invariants
        #expect(CommandParser.maxTypeChars == inv.max_type_chars)
        #expect(CommandParser.maxWaitMs == inv.max_wait_ms)
        #expect(CommandParser.maxOpenChars == inv.max_open_chars)
        #expect(CommandParser.timedKeysMinMs == inv.timed_keys_min_ms)
        #expect(CommandParser.timedKeysMaxKeyMs == inv.timed_keys_max_key_ms)
        #expect(CommandParser.timedKeysMaxTotalMs == inv.timed_keys_max_total_ms)
        #expect(CommandParser.timedKeysMaxConcurrent == inv.timed_keys_max_concurrent)
        #expect(CommandParser.timedKeysMaxSegments == inv.timed_keys_max_segments)
        #expect(CommandParser.timedKeysWhitelist == inv.timed_keys_whitelist)
        #expect(EventPlanner.scrollPxPerLine == inv.scroll_px_per_line)
        #expect(EventPlanner.typeChunk == paramsFile.platform_adaptations.typing.macos.chunk_size)
        #expect(FinalReviewGate.defaultROIPatchRadius == inv.roi_patch_radius_px)
        #expect(FrameHistory().staleMs == inv.frame_stale_ms)
        #expect(FrameHistory().capacity == inv.min_frame_ring_capacity)
        #expect(KillSwitch().window == inv.double_esc_window_s)

        let allowedSuites: Set<String> = ["gate1_cases", "arbiter_cases", "keys_cases", "plan_cases"]
        var tracker = try PendingTracker(pending: pendingFile, allowedSuites: allowedSuites)

        for c in gate1File.cases {
            tracker.record(suite: "gate1_cases", id: c.id, mismatch: Self.evaluateGate1Case(c))
        }
        for c in arbiterFile.cases {
            tracker.record(suite: "arbiter_cases", id: c.id, mismatch: Self.evaluateArbiterCase(c))
        }
        for c in keysFile.cases {
            tracker.record(suite: "keys_cases", id: c.id, mismatch: Self.evaluateKeysCase(c))
        }
        let pm = planFile.mapping
        let planMapping = Mapping(
            shotW: pm.shot_w,
            shotH: pm.shot_h,
            display: DisplayGeometry(id: 1, x: pm.display_x, y: pm.display_y, widthPt: pm.display_w, heightPt: pm.display_h, scale: 1)
        )
        for c in planFile.cases {
            tracker.record(suite: "plan_cases", id: c.id, mismatch: Self.evaluatePlanCase(c, mapping: planMapping))
        }

        let unknown = tracker.unknownPendingKeys()
        #expect(unknown.isEmpty, "pending_swift.json references nonexistent fixture IDs: \(unknown)")
        #expect(tracker.stalePendingEntries.isEmpty, "Stale pending_swift.json entries:\n\(tracker.stalePendingEntries.joined(separator: "\n"))")
        #expect(tracker.unlistedDivergences.isEmpty, "Unlisted Swift contract divergences:\n\(tracker.unlistedDivergences.joined(separator: "\n"))")
    }

    @Test("R-TIME-13 keeps only complete, content-free connection durations")
    func realtimeConnectionDiagnostics() throws {
        struct Cases: Decodable {
            let accepted: [String]
            let rejected: [String]
        }
        let cases: Cases = try Self.load("realtime_connection_cases.json")
        let log = (cases.accepted + cases.rejected).joined(separator: "\n")
        let report = DiagnosticReport.safeLines(log, secrets: [], home: "")
        #expect(report.lines == cases.accepted)
        #expect(report.left == cases.rejected.count)
    }

    @Test("PendingTracker catches unrecorded ghost IDs, unlisted divergences, and resolved stale pending entries")
    func pendingTrackerEnforcesBidirectionalDiscipline() throws {
        let syntheticPending = PendingFile(
            schema: 1,
            about: ["synthetic test"],
            cases: [
                PendingEntry(suite: "keys_cases", id: "case_still_diverging", rule: "R-CMD-07", reason: "still broken"),
                PendingEntry(suite: "keys_cases", id: "case_now_fixed", rule: "R-CMD-09", reason: "already fixed"),
                PendingEntry(suite: "keys_cases", id: "ghost_case", rule: "R-CMD-07", reason: "never evaluated"),
            ]
        )
        var tracker = try PendingTracker(pending: syntheticPending, allowedSuites: ["keys_cases"])
        tracker.record(suite: "keys_cases", id: "case_aligned", mismatch: nil)
        tracker.record(suite: "keys_cases", id: "case_still_diverging", mismatch: "expected a, got b")
        tracker.record(suite: "keys_cases", id: "case_now_fixed", mismatch: nil)
        tracker.record(suite: "keys_cases", id: "case_unlisted_bug", mismatch: "unexpected nil")

        #expect(tracker.unknownPendingKeys() == [CaseKey(suite: "keys_cases", id: "ghost_case")])
        #expect(tracker.stalePendingEntries.count == 1)
        #expect(tracker.stalePendingEntries[0].contains("case_now_fixed"))
        #expect(tracker.unlistedDivergences.count == 1)
        #expect(tracker.unlistedDivergences[0].contains("case_unlisted_bug"))
    }

    @Test("Memory suspension and explicit erasure have distinct wire payloads and a shared task error")
    func memoryLifecycle() throws {
        struct Fixture: Decodable {
            struct Event<Payload: Decodable>: Decodable {
                let type: String
                let data: Payload
            }
            struct Setting: Decodable {
                let text: String
                let enabled: Bool?
                let clear: Bool?
            }
            let pause, resume, erase, legacy_erase: Event<Setting>
            let private_export: [String: String]
            let failure, clear_failure, refresh_failure: Event<ErrorEvent>
        }
        let file = try Self.load("memory_lifecycle_cases.json", as: Fixture.self)
        for event in [file.pause, file.resume, file.erase, file.legacy_erase] {
            #expect(event.type == EventType.memorySet)
            #expect(event.data.text.isEmpty)
        }
        #expect(file.pause.data.enabled == false && file.pause.data.clear == nil)
        #expect(file.resume.data.enabled == true && file.resume.data.clear == nil)
        #expect(file.erase.data.enabled == true && file.erase.data.clear == true)
        #expect(file.legacy_erase.data.enabled == nil && file.legacy_erase.data.clear == nil)
        #expect(file.private_export.count == 3)
        for value in file.private_export.values {
            #expect(!file.clear_failure.data.message.contains(value))
        }
        #expect(file.failure.type == EventType.error)
        #expect(file.failure.data.code == "task" && file.failure.data.category == "task")
        #expect(file.failure.data.terminal == true && !file.failure.data.message.isEmpty)
        for failure in [file.clear_failure, file.refresh_failure] {
            #expect(failure.type == EventType.error)
            #expect(failure.data.code == "task" && failure.data.category == "task")
            #expect(failure.data.terminal == true && !failure.data.message.isEmpty)
            #expect(failure.data.message != file.failure.data.message)
        }
    }

    private struct ErrorFeedbackFile: Decodable {
        struct Case: Decodable {
            let id: String
            let rule: String
            let event: ErrorEvent
            let task_active: Bool
            let followup_task_state: String?
            let expect_show: Bool
            let expect_buffer: Bool
            let expect_pane_class: String
            let expect_passthrough_message: Bool
        }
        let schema: Int
        let categories: [String]
        let cases: [Case]
    }

    @Test("Temporary Live labels respect the annotation epoch and clear only the overlay")
    func liveTemporaryInk() throws {
        struct Fixture: Decodable {
            let events: [Envelope]
            let interrupted_after_label: [String]
        }
        let fixture: Fixture = try Self.load("live_ink_cases.json")
        #expect(fixture.interrupted_after_label == ["text", "clear"])
        try #require(fixture.events.map(\.type) == [EventType.inkDraw, EventType.inkDraw])
        let label = try fixture.events[0].payload(InkDraw.self)
        #expect(label.shape == "text" && label.coord_space == "norm_1000")
        #expect(label.frame_seq == 1 && label.params["text"]?.string == "这里")
        let gate = FinalReviewGate()
        #expect(gate.evaluateAnnotation(frameTs: label.frame_ts, epoch: label.epoch).isAllowed)
        gate.recordInterrupt(at: 2)
        #expect(!gate.evaluateAnnotation(frameTs: label.frame_ts, epoch: label.epoch).isAllowed)
        let clear = try fixture.events[1].payload(InkDraw.self)
        #expect(clear == InkDraw(shape: "clear", params: [:]))
    }

    @Test("Swift structured ErrorEvent classification matches all shared error_feedback_cases.json fixtures")
    func swiftStructuredErrorFeedbackMatchesSharedContract() throws {
        let file = try Self.load("error_feedback_cases.json", as: ErrorFeedbackFile.self)
        #expect(file.schema == 1)
        #expect(file.cases.count >= 12)
        for c in file.cases {
            let dec = CompanionNotice.classify(c.event, taskActive: c.task_active)
            #expect(dec.shouldBuffer == c.expect_buffer, "\(c.id): shouldBuffer mismatch")
            let effectiveShow: Bool
            if dec.shouldBuffer {
                effectiveShow = (c.followup_task_state == "stopped" || c.followup_task_state == "failed")
            } else {
                effectiveShow = dec.showNow
            }
            #expect(effectiveShow == c.expect_show, "\(c.id): effectiveShow mismatch")
            #expect(dec.paneClass.rawValue == c.expect_pane_class, "\(c.id): paneClass mismatch")
            if c.expect_passthrough_message {
                #expect(dec.notice.full == c.event.message.trimmingCharacters(in: .whitespacesAndNewlines),
                        "\(c.id): non-empty brain message must pass through verbatim without rewriting")
            } else {
                #expect(!dec.notice.full.isEmpty && dec.notice.full != c.event.code,
                        "\(c.id): bare-code fallback must produce localized guidance without bare code")
            }
        }
    }

    @Test("Unverified files end a standalone task or display a non-final Live notice")
    func unverifiedFileReply() throws {
        struct Fixture: Decodable {
            struct Event<Payload: Decodable>: Decodable {
                let type: String
                let data: Payload
            }
            let text: Event<ErrorEvent>
            let live: Event<LiveTranscript>
        }
        let file = try Self.load("file_fallback_cases.json", as: Fixture.self)
        #expect(file.text.type == EventType.error)
        #expect(file.text.data.code == "task" && file.text.data.category == "task")
        #expect(file.text.data.terminal == true && file.text.data.message == "未能确认文件已生成。")
        #expect(file.live.type == EventType.liveTranscript)
        #expect(file.live.data.role == "agent" && file.live.data.final == false)
        #expect(file.live.data.text == file.text.data.message && file.live.data.kind == nil)
    }

    private struct TimedInputFile: Decodable {
        struct Case: Decodable {
            let id: String
            let line: String
            let expect_ok: Bool
            let expect_segments: [[JSONValue]]?
        }
        let schema: Int
        let cases: [Case]
    }

    @Test("Swift CommandParser matches all shared timed_input_cases.json fixtures")
    func swiftTimedInputCasesMatchSharedContract() throws {
        let file = try Self.load("timed_input_cases.json", as: TimedInputFile.self)
        #expect(file.schema == 1)
        #expect(file.cases.count >= 15)
        for c in file.cases {
            let parsed = CommandParser.parse(c.line)
            let isOk = parsed?.command != nil
            #expect(isOk == c.expect_ok, "\(c.id): line=\(c.line) parsed=\(String(describing: parsed))")
            if isOk, let cmd = parsed?.command, let expected = c.expect_segments {
                guard case .timedKeys(let segs) = cmd else {
                    Issue.record("\(c.id): expected .timedKeys, got \(cmd)")
                    continue
                }
                #expect(segs.count == expected.count, "\(c.id): segment count mismatch")
                for (seg, want) in zip(segs, expected) {
                    if case .string(let k) = want[0],
                       case .number(let s) = want[1],
                       case .number(let d) = want[2] {
                        #expect(seg.key == k && seg.startMs == Int(s) && seg.durationMs == Int(d), "\(c.id): mismatch")
                    }
                }
            }
        }
        // Int.max start_ms must reject cleanly without arithmetic overflow trap, and commas are rejected.
        #expect(CommandParser.parse("timed_keys w:9223372036854775807:20")?.command == nil)
        #expect(CommandParser.parse("timed_keys right:0:400,d:0:400")?.command == nil)
    }

    @Test("R-TAKE-24: takeover questions and follow-ups decode without approval or options")
    func takeoverQuestions() throws {
        struct Cases: Decodable {
            let questions: [Envelope]
            let followups: [Envelope]
        }
        let cases: Cases = try Self.load("takeover_resume_cases.json")
        for pair in [cases.questions, cases.followups] {
            #expect(pair.map(\.type) == [EventType.say, EventType.liveTranscript])
            for event in pair {
                if event.type == EventType.say {
                    let say = try event.payload(SayEvent.self)
                    #expect(say.kind == "question" && !say.text.isEmpty && say.options == nil)
                } else {
                    let reply = try event.payload(LiveTranscript.self)
                    #expect(reply.kind == "question" && reply.role == "agent" && reply.final == true)
                    #expect(!reply.text.isEmpty && reply.confirm_id == nil && reply.audio_seq == nil && reply.options == nil)
                }
            }
        }
    }
}
