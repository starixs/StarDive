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
            let roi_patch_radius_px: Int
            let frame_stale_ms: Double
        }
        let schema: Int
        let description: String
        let shared_invariants: SharedInvariants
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
                #expect(allowedSuites.contains(entry.suite), "Unknown suite in pending_swift.json: \(entry.suite)")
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

    // MARK: - Tests

    @Test("Swift FreefallCore matches gate1_cases, arbiter_cases, keys_cases, and pending_swift.json")
    func swiftMatchesSharedClientContractFixtures() throws {
        let pendingFile: PendingFile = try Self.load("pending_swift.json")
        let gate1File: Gate1File = try Self.load("gate1_cases.json")
        let arbiterFile: ArbiterFile = try Self.load("arbiter_cases.json")
        let keysFile: KeysFile = try Self.load("keys_cases.json")
        let errorCodesFile: ErrorCodesFile = try Self.load("error_codes.json")
        let paramsFile: PlatformParamsFile = try Self.load("platform_params.json")

        #expect(gate1File.schema == 1 && !gate1File.description.isEmpty)
        #expect(arbiterFile.schema == 1 && !arbiterFile.description.isEmpty)
        #expect(keysFile.schema == 1 && !keysFile.description.isEmpty)
        #expect(errorCodesFile.schema == 1 && !errorCodesFile.description.isEmpty)
        #expect(paramsFile.schema == 1 && !paramsFile.description.isEmpty)
        #expect(gate1File.cases.count >= 12)
        #expect(arbiterFile.cases.count >= 10)
        #expect(keysFile.cases.count >= 20)

        let specURL = Self.repoRoot.appendingPathComponent("protocol/freefall-protocol.v1.json")
        let specObj = try JSONSerialization.jsonObject(with: Data(contentsOf: specURL)) as? [String: Any]
        let specClientErrors = Set(specObj?["x-client-errors"] as? [String] ?? [])
        #expect(!specClientErrors.isEmpty)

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
        for probe in errorCodesFile.rust_client_probes {
            #expect(!probe.id.isEmpty && !probe.rule.isEmpty && !probe.cmd.cmd_id.isEmpty)
        }

        let inv = paramsFile.shared_invariants
        #expect(CommandParser.maxTypeChars == inv.max_type_chars)
        #expect(CommandParser.maxWaitMs == inv.max_wait_ms)
        #expect(CommandParser.maxOpenChars == inv.max_open_chars)
        #expect(EventPlanner.scrollPxPerLine == inv.scroll_px_per_line)
        #expect(FinalReviewGate.defaultROIPatchRadius == inv.roi_patch_radius_px)
        #expect(FrameHistory().staleMs == inv.frame_stale_ms)

        let allowedSuites: Set<String> = ["gate1_cases", "arbiter_cases", "keys_cases"]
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

        let unknown = tracker.unknownPendingKeys()
        #expect(unknown.isEmpty, "pending_swift.json references nonexistent fixture IDs: \(unknown)")
        #expect(tracker.stalePendingEntries.isEmpty, "Stale pending_swift.json entries:\n\(tracker.stalePendingEntries.joined(separator: "\n"))")
        #expect(tracker.unlistedDivergences.isEmpty, "Unlisted Swift contract divergences:\n\(tracker.unlistedDivergences.joined(separator: "\n"))")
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
}
