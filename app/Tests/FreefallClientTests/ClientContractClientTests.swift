import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// End-to-end Swift `FreefallClient` contract suite executing:
/// 1. All `error_codes.json` `rust_client_probes` directly against offline `ClientSession` (not just JSON decode).
/// 2. All `ax_guard_cases.json` Gate 4 semantic safety rules directly against `LocalAXGuard`.
@Suite("Swift FreefallClient End-to-End Contract Probes & Gate 4 Fixtures")
struct ClientContractClientTests {
    private struct PendingFile: Decodable {
        let schema: Int
        let cases: [PendingEntry]
    }
    private struct PendingEntry: Decodable {
        let suite: String
        let id: String
    }

    private struct ErrorCodesFile: Decodable {
        struct ExpectedReceipt: Decodable {
            let ok: Bool
            let code: String?
            let via: String?
            let posted: String?
        }
        struct Probe: Decodable {
            let id: String
            let rule: String
            let capture_initial_frame: Bool
            let setup_cmd: WireCommand?
            let cmd: WireCommand
            let expect: ExpectedReceipt
        }
        let schema: Int
        let rust_client_probes: [Probe]
    }

    private struct AxGuardFile: Decodable {
        struct Snapshot: Decodable {
            let role: String?
            let title: String?
            let label: String?
            let value: String?
            let help: String?
            let identifier: String?
            let dialog: String?
            let default_button: String?
        }
        struct Case: Decodable {
            let id: String
            let rule: String
            let kind: String
            let snapshot: Snapshot?
            let for_return_submit: Bool?
            let keys: [String]?
            let held: [String]?
            let sensitive_intent: Bool?
            let outcome: String?
            let expect_risk: Bool?
            let expect_send_chord: Bool?
            let expect_review: Bool?
        }
        let schema: Int
        let cases: [Case]
    }

    private static var contractDir: URL {
        URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .appendingPathComponent("protocol/client-contract")
    }

    private static func load<T: Decodable>(_ filename: String, as type: T.Type = T.self) throws -> T {
        let data = try Data(contentsOf: contractDir.appendingPathComponent(filename))
        return try JSONDecoder().decode(T.self, from: data)
    }

    private static func errorCodePrefix(_ raw: String?) -> String? {
        guard let raw, !raw.isEmpty else { return nil }
        return raw.split(separator: ":", maxSplits: 1).first.map { String($0).trimmingCharacters(in: .whitespaces) }
    }

    private static func toJSONValue(_ cmd: WireCommand) throws -> JSONValue {
        let data = try JSONEncoder().encode(cmd)
        return try JSONDecoder().decode(JSONValue.self, from: data)
    }

    @MainActor
    private func runProbe(_ probe: ErrorCodesFile.Probe) async throws -> String? {
        var config = SessionConfig()
        config.mode = .drive
        config.captureEnabled = false
        config.inputTap = false
        config.confirmations = false
        let poster = RecordingPoster()
        let session = ClientSession(config: config, overlay: nil, poster: poster)
        if let driveExec = session.backend(for: WireCommand(cmdID: "init", line: "wait 0", frameSeq: nil, mode: "drive")) {
            driveExec.writeClipboard = { _ in false }
        }
        if probe.capture_initial_frame {
            let display = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1000, heightPt: 1000, scale: 1)
            let map = Mapping(shotW: 1000, shotH: 1000, display: display)
            session.latest = map
            session.frames[1] = map
            session.history.record(seq: 1, ts: 1.0, changedRect: nil, captured: 0.99)
        }

        var receipts: [String: CommandResult] = [:]
        session.events.commandDone = { wire, out in
            receipts[wire.cmd_id] = session.commandResult(wire, out)
        }

        if let setup = probe.setup_cmd {
            let env = Envelope(type: EventType.commands, ts: 2.0, data: ["cmds": .array([try Self.toJSONValue(setup)])])
            session.handle(env)
            let deadline = ContinuousClock.now + .seconds(2)
            while session.inputUnfinished && ContinuousClock.now < deadline { await Task.yield() }
        }

        let env = Envelope(type: EventType.commands, ts: 2.1, data: ["cmds": .array([try Self.toJSONValue(probe.cmd)])])
        session.handle(env)
        let deadline = ContinuousClock.now + .seconds(2)
        while session.inputUnfinished && ContinuousClock.now < deadline { await Task.yield() }

        guard let res = receipts[probe.cmd.cmd_id] else {
            return "no CommandResult emitted for \(probe.cmd.cmd_id)"
        }
        let gotCode = Self.errorCodePrefix(res.error)
        let gotVia: String?
        let gotPosted: String?
        if case .object(let obs)? = res.observed {
            if case .string(let v)? = obs["via"] { gotVia = v } else { gotVia = nil }
            if case .string(let p)? = obs["posted"] { gotPosted = p } else { gotPosted = nil }
        } else {
            gotVia = nil
            gotPosted = nil
        }

        if res.ok != probe.expect.ok || gotCode != probe.expect.code || gotVia != probe.expect.via {
            return "expected ok=\(probe.expect.ok) code=\(String(describing: probe.expect.code)) via=\(String(describing: probe.expect.via)), got ok=\(res.ok) code=\(String(describing: gotCode)) via=\(String(describing: gotVia)) err=\(String(describing: res.error))"
        }
        // Per R-RCPT-02/03: macOS omits posted on non-confirm zero-delivery while Rust sends "0";
        // never allow a non-zero posted count when contract expects "0".
        if probe.expect.posted == "0" {
            if let gotPosted, gotPosted != "0" {
                return "expected zero posted events, got posted=\(gotPosted)"
            }
        }
        return nil
    }

    @MainActor
    @Test("Swift ClientSession executes all shared error_codes.json client receipt probes")
    func swiftClientSessionExecutesAllReceiptProbes() async throws {
        let errorCodes = try Self.load("error_codes.json", as: ErrorCodesFile.self)
        let pending = try Self.load("pending_swift.json", as: PendingFile.self)
        var pendingErrorProbes: Set<String> = []
        for entry in pending.cases where entry.suite == "error_codes" {
            #expect(pendingErrorProbes.insert(entry.id).inserted, "Duplicate pending_swift error_codes entry: \(entry.id)")
        }

        var seenIds: Set<String> = []
        var failures: [String] = []
        var stale: [String] = []
        for probe in errorCodes.rust_client_probes {
            seenIds.insert(probe.id)
            let mismatch = try await runProbe(probe)
            if pendingErrorProbes.contains(probe.id) {
                if mismatch == nil { stale.append(probe.id) }
            } else if let mismatch {
                failures.append("\(probe.id): \(mismatch)")
            }
        }
        let unknown = pendingErrorProbes.subtracting(seenIds).sorted()
        #expect(unknown.isEmpty, "Unknown error_codes pending_swift entries: \(unknown)")
        #expect(stale.isEmpty, "Stale error_codes pending_swift entries: \(stale)")
        #expect(failures.isEmpty, "Swift ClientSession receipt probe failures:\n\(failures.joined(separator: "\n"))")
    }

    @Test("Swift LocalAXGuard matches all shared ax_guard_cases.json fixtures")
    func swiftLocalAXGuardMatchesSharedCases() throws {
        let axFile = try Self.load("ax_guard_cases.json", as: AxGuardFile.self)
        let pending = try Self.load("pending_swift.json", as: PendingFile.self)
        var pendingAx: Set<String> = []
        for entry in pending.cases where entry.suite == "ax_guard_cases" {
            #expect(pendingAx.insert(entry.id).inserted, "Duplicate pending_swift ax_guard_cases entry: \(entry.id)")
        }

        let guardImpl = LocalAXGuard(prompt: { _ in .cancelled("test") })
        var seenIds: Set<String> = []
        var failures: [String] = []
        var stale: [String] = []

        for c in axFile.cases {
            seenIds.insert(c.id)
            var mismatch: String?
            switch c.kind {
            case "target":
                guard let s = c.snapshot, let expectedRisk = c.expect_risk else {
                    mismatch = "target case missing required snapshot or expect_risk"
                    break
                }
                let snap = AXTargetSnapshot(
                    role: s.role ?? "",
                    title: s.title ?? "",
                    label: s.label ?? "",
                    value: s.value ?? "",
                    help: s.help ?? "",
                    identifier: s.identifier ?? "",
                    dialog: s.dialog ?? "",
                    defaultButton: s.default_button ?? ""
                )
                let matched = guardImpl.matchRiskKeyword(in: snap, forReturnSubmit: c.for_return_submit ?? false)
                let actualRisk = matched != nil
                if actualRisk != expectedRisk {
                    mismatch = "expected risk=\(expectedRisk), got \(actualRisk) (matched=\(String(describing: matched)))"
                }
            case "chord":
                guard let keys = c.keys, let expectedRisk = c.expect_risk else {
                    mismatch = "chord case missing required keys or expect_risk"
                    break
                }
                let matched = LocalAXGuard.matchRiskKeyChord(keys: keys, held: Set(c.held ?? []))
                let actualRisk = matched != nil
                if actualRisk != expectedRisk {
                    mismatch = "expected chord risk=\(expectedRisk), got \(actualRisk) (matched=\(String(describing: matched)))"
                }
            case "send_chord":
                guard let keys = c.keys, let expectedSend = c.expect_send_chord else {
                    mismatch = "send_chord case missing required keys or expect_send_chord"
                    break
                }
                let matched = LocalAXGuard.matchSendKeyChord(keys: keys, held: Set(c.held ?? []))
                let actualSend = matched != nil
                if actualSend != expectedSend {
                    mismatch = "expected send_chord=\(expectedSend), got \(actualSend)"
                }
            case "outcome":
                guard let rawOutcome = c.outcome, let expectedReview = c.expect_review else {
                    mismatch = "outcome case missing required outcome or expect_review"
                    break
                }
                let outcome: AXReadOutcome = rawOutcome == "timed_out" ? .timedOut : .unavailable(-25204)
                let decision = guardImpl.reviewOutcome(
                    outcome,
                    point: CGPoint(x: 10, y: 10),
                    verb: "click",
                    sensitiveIntent: c.sensitive_intent ?? false
                )
                let actualReview = decision != .proceed
                if actualReview != expectedReview {
                    mismatch = "expected review=\(expectedReview), got decision=\(decision)"
                }
            default:
                mismatch = "unknown ax_guard_cases kind \(c.kind)"
            }

            if pendingAx.contains(c.id) {
                if mismatch == nil { stale.append(c.id) }
            } else if let mismatch {
                failures.append("\(c.id): \(mismatch)")
            }
        }
        let unknown = pendingAx.subtracting(seenIds).sorted()
        #expect(unknown.isEmpty, "Unknown ax_guard_cases pending_swift entries: \(unknown)")
        #expect(stale.isEmpty, "Stale ax_guard_cases pending_swift entries: \(stale)")
        #expect(failures.isEmpty, "Swift LocalAXGuard contract failures:\n\(failures.joined(separator: "\n"))")
    }
}
