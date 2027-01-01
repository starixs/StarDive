import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// End-to-end Swift `FreefallClient` contract suite executing:
/// 1. All `error_codes.json` `rust_client_probes` directly against offline `ClientSession` (not just JSON decode),
///    enforcing exact receipt cardinality (list-based, catching duplicates/drops) and strict receipt-vs-NACK exclusivity.
/// 2. Live `client.state` producer serialization for all 6 cases in `client_state_cases.json` plus `frames_held`.
/// 3. All `ax_guard_cases.json` Gate 4 semantic safety rules directly against `LocalAXGuard`.
@Suite("Swift FreefallClient End-to-End Contract Probes & Gate 4 Fixtures")
struct ClientContractClientTests {
    private final class WireProbeRecorder: @unchecked Sendable {
        private let lock = NSLock()
        private var _receipts: [(cmdId: String, result: CommandResult)] = []
        private var _nacks: [String] = []
        private var _doneCounts: [String: Int] = [:]
        private var _decodeErrors: [String] = []

        func recordEnvelope(_ env: Envelope) {
            if env.type == EventType.commandResults {
                do {
                    let batch = try env.payload(CommandResults.self)
                    lock.withLock {
                        for res in batch.results {
                            _receipts.append((cmdId: res.cmd_id, result: res))
                        }
                    }
                } catch {
                    lock.withLock { _decodeErrors.append("commandResults decode failed: \(error)") }
                }
            } else if env.type == EventType.inputNack {
                do {
                    let nack = try env.payload(InputNack.self)
                    lock.withLock {
                        _nacks.append(contentsOf: nack.cmd_ids)
                    }
                } catch {
                    lock.withLock { _decodeErrors.append("inputNack decode failed: \(error)") }
                }
            }
        }

        func recordCommandDone(_ cmdId: String) {
            lock.withLock {
                _doneCounts[cmdId, default: 0] += 1
            }
        }

        func snapshot() -> (
            receipts: [(cmdId: String, result: CommandResult)],
            nacks: [String],
            doneCounts: [String: Int],
            decodeErrors: [String]
        ) {
            lock.withLock { (receipts: _receipts, nacks: _nacks, doneCounts: _doneCounts, decodeErrors: _decodeErrors) }
        }
    }

    private struct ClientStateCasesFile: Decodable {
        struct Case: Decodable {
            let id: String
            let rule: String
            let platform: String
            let client_state: ClientState
            let expect_terminal_context: Bool
        }
        let schema: Int
        let cases: [Case]
    }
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

        let recorder = WireProbeRecorder()
        session.connection.sentTap = { env in
            recorder.recordEnvelope(env)
        }
        session.events.commandDone = { wire, _ in
            recorder.recordCommandDone(wire.cmd_id)
        }

        if let setup = probe.setup_cmd {
            let env = Envelope(type: EventType.commands, ts: 2.0, data: ["cmds": .array([try Self.toJSONValue(setup)])])
            session.handle(env)
            let deadline = ContinuousClock.now + .seconds(2)
            while session.inputUnfinished && ContinuousClock.now < deadline { await Task.yield() }
            let setupSnap = recorder.snapshot()
            let setupReceipts = setupSnap.receipts.filter { $0.cmdId == setup.cmd_id }
            let setupNacks = setupSnap.nacks.filter { $0 == setup.cmd_id }
            if setupReceipts.count != 1 || !setupNacks.isEmpty {
                return "setup_cmd \(setup.cmd_id) expected 1 receipt and 0 NACKs, got \(setupReceipts.count) receipts / \(setupNacks.count) NACKs"
            }
        }

        let env = Envelope(type: EventType.commands, ts: 2.1, data: ["cmds": .array([try Self.toJSONValue(probe.cmd)])])
        session.handle(env)
        let deadline = ContinuousClock.now + .seconds(2)
        while session.inputUnfinished && ContinuousClock.now < deadline { await Task.yield() }

        let snap = recorder.snapshot()
        if !snap.decodeErrors.isEmpty {
            return "wire envelope decode errors: \(snap.decodeErrors.joined(separator: "; "))"
        }
        let receiptIds = Set(snap.receipts.map(\.cmdId))
        let nackIds = Set(snap.nacks)
        let overlap = receiptIds.intersection(nackIds).sorted()
        if !overlap.isEmpty {
            return "receipt/NACK mutual exclusion violated for cmd_id(s): \(overlap)"
        }

        let matchingReceipts = snap.receipts.filter { $0.cmdId == probe.cmd.cmd_id }
        let matchingNacks = snap.nacks.filter { $0 == probe.cmd.cmd_id }
        if !matchingNacks.isEmpty {
            return "expected 0 NACKs for \(probe.cmd.cmd_id), got \(matchingNacks.count)"
        }
        guard matchingReceipts.count == 1 else {
            return "expected exactly 1 CommandResult for \(probe.cmd.cmd_id), got \(matchingReceipts.count)"
        }
        if let doneCount = snap.doneCounts[probe.cmd.cmd_id], doneCount != 1 {
            return "expected commandDone count <= 1 for \(probe.cmd.cmd_id), got \(doneCount)"
        }
        let res = matchingReceipts[0].result
        let gotCode = Self.errorCodePrefix(res.error)
        let gotVia: String?
        let gotPosted: String?
        if case .object(let obs) = res.observed {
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

    @MainActor
    @Test("Swift ClientSession enforces strict receipt-vs-NACK mutual exclusion on interrupted commands")
    func swiftClientSessionEnforcesStrictReceiptVsNackExclusivity() async throws {
        var config = SessionConfig()
        config.mode = .drive
        config.captureEnabled = false
        config.inputTap = false
        config.confirmations = false
        let session = ClientSession(config: config, overlay: nil, poster: RecordingPoster())

        let recorder = WireProbeRecorder()
        session.connection.sentTap = { env in
            recorder.recordEnvelope(env)
        }

        let doneCmd = WireCommand(cmdID: "c_done", line: "wait 0", frameSeq: nil, mode: "drive")
        let nackCmd = WireCommand(cmdID: "c_nack", line: "wait 5000", frameSeq: nil, mode: "drive")
        let env = Envelope(
            type: EventType.commands,
            ts: 3.0,
            data: ["cmds": .array([try Self.toJSONValue(doneCmd), try Self.toJSONValue(nackCmd)])]
        )
        session.handle(env)

        let waitStart = ContinuousClock.now + .seconds(2)
        while session.inFlight?.cmd_id != "c_nack" && ContinuousClock.now < waitStart {
            await Task.yield()
        }
        #expect(session.inFlight?.cmd_id == "c_nack", "expected c_nack to be in-flight before halt")

        session.halt(nack: .userInput)
        let settle = ContinuousClock.now + .seconds(2)
        while session.inputUnfinished && ContinuousClock.now < settle {
            await Task.yield()
        }
        // Drain `session.work` then `DispatchQueue.main` so any late receipt emitted by
        // the cancelled `wait 5000` async `onMainIfCurrent` callback would be observed.
        await withCheckedContinuation { (cont: CheckedContinuation<Void, Never>) in
            session.work.async {
                DispatchQueue.main.async {
                    cont.resume()
                }
            }
        }

        let snap = recorder.snapshot()
        #expect(snap.decodeErrors.isEmpty, "unexpected wire decode errors: \(snap.decodeErrors)")
        let doneReceipts = snap.receipts.filter { $0.cmdId == "c_done" }
        let doneNacks = snap.nacks.filter { $0 == "c_done" }
        let nackReceipts = snap.receipts.filter { $0.cmdId == "c_nack" }
        let nackEntries = snap.nacks.filter { $0 == "c_nack" }

        #expect(doneReceipts.count == 1, "completed c_done must emit exactly 1 receipt")
        #expect(doneNacks.isEmpty, "completed c_done must emit 0 NACKs")
        #expect(nackReceipts.isEmpty, "NACK-only c_nack must emit 0 receipts")
        #expect(nackEntries.count == 1, "interrupted c_nack must emit exactly 1 NACK")
        #expect(Set(snap.receipts.map(\.cmdId)).isDisjoint(with: Set(snap.nacks)),
                "receipt and NACK cmd_id sets must be strictly disjoint")
    }

    @MainActor
    @Test("Swift ClientSession live client.state publisher matches all 6 client_state_cases.json wire shapes")
    func swiftClientSessionProducesAllClientStateCases() throws {
        let stateFile = try Self.load("client_state_cases.json", as: ClientStateCasesFile.self)
        #expect(stateFile.schema == 1)
        #expect(stateFile.cases.count == 6)

        // Verify bundle scoping rules mirror publishState (same PID + <= 255 chars).
        #expect(ClientSession.reportedBundle("com.apple.Terminal", frontPID: 42, keysPID: 42) == "com.apple.Terminal")
        #expect(ClientSession.reportedBundle("com.apple.Terminal", frontPID: 42, keysPID: 99) == nil)
        #expect(ClientSession.reportedBundle(String(repeating: "a", count: 256), frontPID: 42, keysPID: 42) == nil)

        for (idx, c) in stateFile.cases.enumerated() {
            var config = SessionConfig()
            config.mode = .drive
            config.captureEnabled = false
            config.inputTap = false
            config.confirmations = false
            let session = ClientSession(config: config, overlay: nil, poster: RecordingPoster())

            var encodedEnvelopes: [String] = []
            session.connection.sentTap = { env in
                if env.type == EventType.clientState, let raw = try? env.encoded() {
                    encodedEnvelopes.append(raw)
                }
            }

            let exp = c.client_state
            let bundle = ClientSession.reportedBundle(exp.frontmost_bundle, frontPID: 500 + Int32(idx), keysPID: 500 + Int32(idx))
            var state = ClientState(
                held: exp.held,
                frontmostApp: exp.frontmost_app,
                pointer: exp.pointer,
                axFocus: exp.ax_focus.map { ($0.role, $0.title) },
                focusContext: exp.ax_focus?.context,
                focusAfterCmd: exp.ax_focus?.after_cmd
            )
            state.frontmost_bundle = bundle
            state.frames_held = exp.frames_held
            state.frames_held_since = exp.frames_held_since

            session.sendState(state, pointer: exp.pointer, rawPointer: .zero, at: Double(idx + 1), focusApp: nil)
            #expect(encodedEnvelopes.count == 1, "\(c.id): expected exactly 1 outgoing client.state wire envelope")

            // Deduplication: re-sending identical state must not emit a duplicate wire event.
            session.sendState(state, pointer: exp.pointer, rawPointer: .zero, at: Double(idx + 1) + 0.1, focusApp: nil)
            #expect(encodedEnvelopes.count == 1, "\(c.id): duplicate unchanged client.state must be suppressed")

            let rawJSON = try #require(encodedEnvelopes.first)
            let wireObj = try #require(try JSONSerialization.jsonObject(with: Data(rawJSON.utf8)) as? [String: Any])
            #expect(wireObj["type"] as? String == EventType.clientState, "\(c.id): wrong envelope type")
            let data = try #require(wireObj["data"] as? [String: Any], "\(c.id): missing client.state data object")

            #expect(data["held"] as? [String] == exp.held, "\(c.id): held mismatch")
            #expect(data["frontmost_app"] as? String == exp.frontmost_app, "\(c.id): frontmost_app mismatch")
            #expect(data["frontmost_bundle"] as? String == exp.frontmost_bundle, "\(c.id): frontmost_bundle mismatch")
            #expect(data["frames_held"] as? String == exp.frames_held, "\(c.id): frames_held mismatch")

            if let expFocus = exp.ax_focus {
                let focusObj = try #require(data["ax_focus"] as? [String: Any], "\(c.id): missing ax_focus")
                #expect(focusObj["role"] as? String == expFocus.role, "\(c.id): ax_focus.role mismatch")
                #expect(focusObj["title"] as? String == expFocus.title, "\(c.id): ax_focus.title mismatch")
                #expect(focusObj["context"] as? String == expFocus.context, "\(c.id): ax_focus.context mismatch")
            } else {
                #expect(data["ax_focus"] == nil, "\(c.id): unexpected ax_focus")
            }

            // Round-trip wire decode confirms full schema compatibility.
            let decodedEnv = try Envelope.decode(rawJSON)
            let decodedState = try decodedEnv.payload(ClientState.self)
            #expect(decodedState == exp, "\(c.id): round-trip decoded ClientState mismatch")
        }

        // Verify live publishState(force: true) path on frames_held suppresses non-nil ax_focus & frontmost_bundle.
        var holdCfg = SessionConfig()
        holdCfg.mode = .drive
        holdCfg.captureEnabled = false
        holdCfg.inputTap = false
        let holdSession = ClientSession(config: holdCfg, overlay: nil, poster: RecordingPoster())
        // Suppress live background AX probing so seeded `lastFocus` stays deterministic.
        holdSession.readingFocus = true
        holdSession.lastFocus = (role: "AXTextField", title: "Secret", context: "Login")
        var holdPayloads: [[String: Any]] = []
        holdSession.connection.sentTap = { env in
            if env.type == EventType.clientState,
               let raw = try? env.encoded(),
               let obj = try? JSONSerialization.jsonObject(with: Data(raw.utf8)) as? [String: Any],
               let data = obj["data"] as? [String: Any]
            {
                holdPayloads.append(data)
            }
        }

        // Before frames_held (unscoped session): seeded non-nil `lastFocus` IS serialized on the wire.
        holdSession.publishState(force: true)
        let beforeHoldData = try #require(holdPayloads.last)
        let beforeFocus = try #require(beforeHoldData["ax_focus"] as? [String: Any],
                                       "expected seeded non-nil ax_focus to be published prior to frames_held")
        #expect(beforeFocus["role"] as? String == "AXTextField")
        #expect(beforeFocus["title"] as? String == "Secret")
        #expect(beforeFocus["context"] as? String == "Login")
        #expect(beforeHoldData["frames_held"] == nil)

        // Under active single-screen sharing + frames_held: non-nil `lastFocus` and `frontmost_bundle` MUST be suppressed.
        holdSession.pinnedDisplay = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1280, heightPt: 800, scale: 1)
        holdSession.executor.requireSharedDisplay = true
        #expect(holdSession.lastFocus != nil, "lastFocus must still be seeded before testing frames_held suppression")
        holdSession.heldFrames(.noBounds, since: 12.5)
        let heldData = try #require(holdPayloads.last)
        #expect(heldData["frames_held"] as? String == SecureFieldMask.Hold.noBounds.rawValue)
        #expect(heldData["frames_held_since"] as? Double == 12.5)
        #expect(heldData["frontmost_bundle"] == nil)
        #expect(heldData["ax_focus"] == nil)

        // Clearing frames_held drops `frames_held` from wire state.
        holdSession.heldFrames(nil, since: 0)
        let afterClearData = try #require(holdPayloads.last)
        #expect(afterClearData["frames_held"] == nil)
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

    @MainActor
    @Test("Swift ClientSession suppresses overlay error on non-terminal ErrorEvent and surfaces terminal errors")
    func swiftClientSessionRespectsStructuredTerminalErrorFlag() throws {
        var config = SessionConfig()
        config.mode = .drive
        config.captureEnabled = false
        config.inputTap = false
        config.confirmations = false
        let overlay = OverlayController()
        let session = ClientSession(config: config, overlay: overlay, poster: RecordingPoster())

        var received: [ErrorEvent] = []
        session.events.error = { received.append($0) }

        // Non-terminal step/retry error must NEVER flash the Island overlay error state.
        let nonTerm = ErrorEvent(code: "task", message: "Retrying step 1", terminal: false, task_id: "7", category: "task")
        session.handle(try Envelope(type: EventType.error, ts: 1, data: JSONValue.from(nonTerm)))
        #expect(received.count == 1 && received[0].terminal == false && received[0].task_id == "7")
        #expect(overlay.model.state != .error)

        // Explicit terminal error DOES update overlay and passes structured fields through.
        let term = ErrorEvent(code: "stopped", message: "Task stopped: command failed or denied", terminal: true, task_id: "7", category: "task")
        session.handle(try Envelope(type: EventType.error, ts: 2, data: JSONValue.from(term)))
        #expect(received.count == 2 && received[1].terminal == true && received[1].category == "task")
        #expect(overlay.model.state == .error)
    }

    private struct OpenResolutionFile: Decodable {
        struct URLCase: Decodable {
            let id: String
            let rule: String
            let input: String
            let expect: String
            let expect_scheme: String?
            let expect_error: String?
        }
        struct FolderCase: Decodable {
            let id: String
            let rule: String
            let input: String
            let expect_subpath: String?
        }
        struct BrowserQueryCase: Decodable {
            let id: String
            let rule: String
            let query: String
            let expect_is_default_browser: Bool
        }
        struct CatalogApp: Decodable {
            let id: String
            let display_name: String
            let bundle_id: String?
            let bundle_name: String
            let localized_display_names: [String: String]
        }
        struct AppCase: Decodable {
            let id: String
            let rule: String
            let query: String
            let macos_query: String?
            let catalog: [CatalogApp]
            let expect_outcome: String
            let expect_winner_id: String?
        }
        let schema: Int
        let url_cases: [URLCase]
        let folder_cases: [FolderCase]
        let default_browser_queries: [BrowserQueryCase]
        let app_cases: [AppCase]
    }

    private struct StubRunningApp: ApplicationNames.Running {
        let bundleIdentifier: String?
        let localizedName: String?
        let executableURL: URL?
        let bundleURL: URL?
    }

    private static func makeSyntheticAppBundle(in dir: URL, app: OpenResolutionFile.CatalogApp) throws -> URL {
        let fm = FileManager.default
        let bundleURL = dir.appendingPathComponent("\(app.id).app", isDirectory: true)
        let contents = bundleURL.appendingPathComponent("Contents", isDirectory: true)
        let resources = contents.appendingPathComponent("Resources", isDirectory: true)
        try fm.createDirectory(at: resources, withIntermediateDirectories: true)

        var plist: [String: Any] = [
            "CFBundleName": app.bundle_name,
            "CFBundlePackageType": "APPL",
            "CFBundleExecutable": app.id,
        ]
        if let bid = app.bundle_id {
            plist["CFBundleIdentifier"] = bid
        }
        if !app.localized_display_names.isEmpty {
            plist["CFBundleLocalizations"] = Array(app.localized_display_names.keys).sorted()
        }
        let plistData = try PropertyListSerialization.data(fromPropertyList: plist, format: .xml, options: 0)
        try plistData.write(to: contents.appendingPathComponent("Info.plist"))

        for (lang, localized) in app.localized_display_names {
            let lproj = resources.appendingPathComponent("\(lang).lproj", isDirectory: true)
            try fm.createDirectory(at: lproj, withIntermediateDirectories: true)
            let escaped = localized.replacingOccurrences(of: "\"", with: "\\\"")
            let strings = "\"CFBundleDisplayName\" = \"\(escaped)\";\n"
            try Data(strings.utf8).write(to: lproj.appendingPathComponent("InfoPlist.strings"))
        }
        return bundleURL
    }

    @Test("Swift OpenTarget and ApplicationNames match all shared open_resolution.json fixtures (CAP-OPEN-01)")
    func swiftOpenResolutionMatchesSharedFixtures() throws {
        let fixture = try Self.load("open_resolution.json", as: OpenResolutionFile.self)
        #expect(fixture.schema == 1)
        #expect(fixture.url_cases.count >= 8)
        #expect(fixture.folder_cases.count >= 10)
        #expect(fixture.default_browser_queries.count >= 7)
        #expect(fixture.app_cases.count >= 7)

        // 1. URL validation cases against OpenTarget.linkURL
        for c in fixture.url_cases {
            switch c.expect {
            case "url", "draft":
                let url = try OpenTarget.linkURL(c.input)
                let unwrapped = try #require(url, "\(c.id): expected URL for \(c.input)")
                #expect(unwrapped.scheme?.lowercased() == c.expect_scheme, "\(c.id): scheme mismatch")
            case "not_url":
                let url = try OpenTarget.linkURL(c.input)
                #expect(url == nil, "\(c.id): expected nil URL for plain name \(c.input)")
            case "error":
                do {
                    let unexpected = try OpenTarget.linkURL(c.input)
                    Issue.record("\(c.id): expected error \(c.expect_error ?? ""), got \(String(describing: unexpected))")
                } catch let err as OpenTarget.LinkError {
                    #expect(err.rawValue == c.expect_error, "\(c.id): expected \(c.expect_error ?? ""), got \(err.rawValue)")
                }
            default:
                Issue.record("\(c.id): unknown url expect \(c.expect)")
            }
        }
        // Single-letter Windows drive-letter paths must never trigger open_scheme_refused on macOS;
        // they pass through linkURL as nil and fail closed as nil (open_not_found) in resolve.
        #expect(try OpenTarget.linkURL(#"C:\Fixtures\Demo\Desktop"#) == nil)
        #expect(try OpenTarget.linkURL("D:/Projects") == nil)
        #expect(OpenTarget.resolve(#"C:\Fixtures\Demo\Desktop"#, home: "/SyntheticHome/tester", isFolder: { _ in true }, list: { _ in [] }) == nil)
        #expect(throws: OpenTarget.LinkError.scheme) { try OpenTarget.linkURL("x:foo") }

        // 2. Folder resolution cases against OpenTarget.resolve
        let syntheticHome = "/SyntheticHome/tester"
        let knownDirs: Set<String> = [
            syntheticHome,
            "\(syntheticHome)/Desktop",
            "\(syntheticHome)/Downloads",
            "\(syntheticHome)/Documents",
            "\(syntheticHome)/Pictures",
            "\(syntheticHome)/Music",
            "\(syntheticHome)/Movies",
            "\(syntheticHome)/Public",
        ]
        for c in fixture.folder_cases {
            let resolved = OpenTarget.resolve(
                c.input,
                home: syntheticHome,
                isFolder: { knownDirs.contains($0) },
                list: { _ in [] }
            )
            if let sub = c.expect_subpath {
                let expectedPath = sub.isEmpty ? syntheticHome : "\(syntheticHome)/\(sub)"
                #expect(resolved == .folder(path: expectedPath), "\(c.id): folder resolution mismatch")
            } else {
                #expect(resolved == nil, "\(c.id): expected nil for rejected folder \(c.input)")
            }
        }
        // Symmetric videos / 视频 alias resolves to macOS Movies directory.
        for alias in ["videos", "视频", " 视频 "] {
            #expect(
                OpenTarget.resolve(alias, home: syntheticHome, isFolder: { knownDirs.contains($0) }, list: { _ in [] })
                    == .folder(path: "\(syntheticHome)/Movies"),
                "expected \(alias) -> Movies on macOS"
            )
        }

        // 2b. System default-browser queries (CAP-OPEN-01) via OpenTarget + Executor.open
        let browserApp = URL(fileURLWithPath: "/Applications/SampleBrowser.app")
        for c in fixture.default_browser_queries {
            #expect(
                OpenTarget.isDefaultBrowserQuery(c.query) == c.expect_is_default_browser,
                "\(c.id): default browser classification mismatch for \(c.query)"
            )
            if c.expect_is_default_browser {
                #expect(
                    OpenTarget.resolveDefaultBrowser(c.query, defaultHandler: { _ in browserApp })
                        == .app(path: browserApp.path),
                    "\(c.id): expected default browser app target"
                )
                #expect(
                    OpenTarget.resolveDefaultBrowser(c.query, defaultHandler: { _ in nil }) == nil,
                    "\(c.id): missing default browser must fail closed as nil"
                )
            }
        }
        let executor = Executor(mode: .drive, poster: RecordingPoster())
        var openedTargets: [OpenTarget] = []
        executor.defaultHandler = { _ in browserApp }
        executor.resolveOpen = { _ in nil }
        executor.performOpen = { target, _ in
            openedTargets.append(target)
            return nil
        }
        executor.taskOpens = Executor.TaskOpens()
        let okRes = executor.open("浏览器")
        #expect(okRes.ok, "Executor.open(\"浏览器\") must open the system default browser")
        #expect(openedTargets == [.app(path: browserApp.path)])
        #expect(executor.taskOpens?.lastApp == browserApp)

        executor.defaultHandler = { _ in nil }
        let missRes = executor.open(" Default Browser ")
        #expect(!missRes.ok && missRes.error == "open_not_found")

        // 3. App multi-ID matching cases against ApplicationNames.installed (real Bundle metadata in temp dirs)
        let fm = FileManager.default
        for c in fixture.app_cases {
            let dir = fm.temporaryDirectory
                .resolvingSymlinksInPath()
                .appendingPathComponent("stardive-open-\(UUID().uuidString)", isDirectory: true)
            try fm.createDirectory(at: dir, withIntermediateDirectories: true)
            defer { try? fm.removeItem(at: dir) }

            var bundlePaths: [String: String] = [:]
            for app in c.catalog {
                let url = try Self.makeSyntheticAppBundle(in: dir, app: app)
                bundlePaths[app.id] = url.path
            }

            let query = c.macos_query ?? c.query
            let result = ApplicationNames.installed(query, directories: [dir.path])
            switch c.expect_outcome {
            case "found":
                let winner = try #require(c.expect_winner_id)
                let expectedPath = try #require(bundlePaths[winner])
                guard case .app(let gotPath) = result else {
                    Issue.record("\(c.id): expected .app for winner \(winner), got \(String(describing: result))")
                    continue
                }
                let gotNorm = URL(fileURLWithPath: gotPath).resolvingSymlinksInPath().path
                let expNorm = URL(fileURLWithPath: expectedPath).resolvingSymlinksInPath().path
                #expect(gotNorm == expNorm, "\(c.id): expected winner \(winner) at \(expNorm), got \(gotNorm)")
            case "ambiguous", "not_found":
                #expect(result == nil, "\(c.id): expected nil for \(c.expect_outcome), got \(String(describing: result))")
            default:
                Issue.record("\(c.id): unknown app expect_outcome \(c.expect_outcome)")
            }
        }

        // 4. Running-app resolution via ApplicationNames.running (bundle ID priority, same-bundle dedup, tie fails closed).
        let chatURL = URL(fileURLWithPath: "/Applications/SampleChat.app")
        let altURL = URL(fileURLWithPath: "/Applications/AltChat.app")
        let running = [
            StubRunningApp(
                bundleIdentifier: "com.example.samplechat",
                localizedName: "样例聊天",
                executableURL: chatURL.appendingPathComponent("Contents/MacOS/SampleChat"),
                bundleURL: chatURL
            ),
            StubRunningApp(
                bundleIdentifier: "com.example.samplechat",
                localizedName: "样例聊天",
                executableURL: chatURL.appendingPathComponent("Contents/MacOS/SampleChatHelper"),
                bundleURL: chatURL
            ),
        ]
        #expect(
            ApplicationNames.running("com.example.samplechat", in: running, otherwise: { nil })
                == .app(path: chatURL.path)
        )
        #expect(
            ApplicationNames.running("样例聊天", in: running, otherwise: { nil })
                == .app(path: chatURL.path)
        )
        let tiedRunning = [
            StubRunningApp(bundleIdentifier: "com.example.a", localizedName: "工具", executableURL: nil, bundleURL: chatURL),
            StubRunningApp(bundleIdentifier: "com.example.b", localizedName: "工具", executableURL: nil, bundleURL: altURL),
        ]
        var fellBackOnTie = false
        let tieResult = ApplicationNames.running("工具", in: tiedRunning) {
            fellBackOnTie = true
            return .app(path: chatURL.path)
        }
        #expect(tieResult == nil, "tie between distinct running apps must fail closed")
        #expect(!fellBackOnTie, "tie at running-app level must never fall through to installed fallback")
    }

    private struct SelfQuitCasesFile: Decodable {
        struct WireCase: Decodable {
            let id: String
            let rule: String
            let data: JSONValue
            let expect_valid: Bool
        }
        struct CapabilityCase: Decodable {
            let id: String
            let rule: String
            let allows_app_quit: Bool
            let has_owner_token: Bool
            let blank_owner_token: Bool?
            let expect_advertised: Bool
        }
        struct ClientGateCase: Decodable {
            let id: String
            let rule: String
            let allows_app_quit: Bool
            let has_owner_token: Bool?
            let owner_verified: Bool
            let stopped: Bool
            let screens_asleep: Bool
            let takeover_active: Bool
            let data: JSONValue
            let expect_accept: Bool
            let expect_voice_flushed: Bool
            let expect_input_released: Bool
            let expect_nack_sent: Bool
        }
        let schema: Int
        let wire_cases: [WireCase]
        let capability_cases: [CapabilityCase]
        let client_gate_cases: [ClientGateCase]
    }

    private final class RecordingVoiceOutput: LiveVoiceOutput {
        var flushes = 0
        func play(_ pcm: Data) {}
        func flush() { flushes += 1 }
    }

    @MainActor
    @Test("CAP-QUIT-01: Swift ClientSession matches shared self_quit_cases.json contract")
    func swiftClientMatchesSelfQuitCases() async throws {
        let fixture = try Self.load("self_quit_cases.json", as: SelfQuitCasesFile.self)
        #expect(fixture.schema == 1)

        // 1. Wire cases: strict AppQuitEvent decode (unknown keys & non-user_request rejected directly)
        for c in fixture.wire_cases {
            #expect(c.rule == "R-QUIT-01")
            let env = Envelope(type: EventType.appQuit, ts: 1.0, data: c.data)
            let parsed = try? env.payload(AppQuitEvent.self)
            let valid = (parsed != nil)
            #expect(valid == c.expect_valid, "\(c.id): expected valid=\(c.expect_valid), got \(valid)")
        }

        // 2. Capability cases
        for c in fixture.capability_cases {
            #expect(c.rule == "R-QUIT-01")
            var cfg = SessionConfig()
            cfg.captureEnabled = false
            cfg.inputTap = false
            cfg.allowsAppQuit = c.allows_app_quit
            if c.has_owner_token {
                cfg.ownerToken = (c.blank_owner_token == true) ? "   " : "owner-contract-token"
            }
            let s = ClientSession(config: cfg, overlay: nil, poster: RecordingPoster())
            defer { s.close() }
            #expect(s.capabilities.contains("app.quit") == c.expect_advertised, "\(c.id)")
        }

        // 3. Client gate cases against real ClientSession
        for c in fixture.client_gate_cases {
            #expect(c.rule == "R-QUIT-01")
            let hasToken = c.has_owner_token ?? c.owner_verified
            var cfg = SessionConfig()
            cfg.mode = .drive
            cfg.captureEnabled = false
            cfg.inputTap = false
            cfg.allowsAppQuit = c.allows_app_quit
            cfg.ownerToken = hasToken ? "owner-contract-token" : nil
            let poster = RecordingPoster()
            let voice = RecordingVoiceOutput()
            let s = ClientSession(config: cfg, overlay: nil, poster: poster)
            s.voice = voice
            defer { s.close() }

            var nonce = ""
            var nacksSent = 0
            s.connection.sentTap = { env in
                if env.type == EventType.sessionCreate,
                   case .object(let obj) = env.data,
                   case .string(let n)? = obj["owner_nonce"] {
                    nonce = n
                } else if env.type == EventType.inputNack {
                    nacksSent += 1
                }
            }
            s.opened()
            if c.owner_verified {
                let proof = BrainLaunch.ownerProof(token: "owner-contract-token", role: .brain, nonce: nonce)
                s.handle(Envelope(
                    type: EventType.sessionCreated,
                    ts: 0.1,
                    data: ["session": "s_quit", "brain": "freefall/0.2", "owner_proof": .string(proof)]
                ))
            } else {
                s.handle(Envelope(
                    type: EventType.sessionCreated,
                    ts: 0.1,
                    data: ["session": "s_unverified", "brain": "freefall/0.2"]
                ))
            }

            if c.stopped { s.userStop() }
            if c.screens_asleep { s.screensAsleep = true }
            if c.takeover_active {
                s.executor.held.keys.append("shift")
                s.halt(nack: .userInput)
            }

            nacksSent = 0
            voice.flushes = 0
            s.executor.held.keys = ["shift"]
            var quitReceived = false
            s.events.appQuit = { _ in quitReceived = true }
            s.handle(Envelope(type: EventType.appQuit, ts: 1.0, data: c.data))

            let deadline = ContinuousClock.now + .milliseconds(150)
            while !quitReceived && ContinuousClock.now < deadline { await Task.yield() }

            #expect(quitReceived == c.expect_accept, "\(c.id): expected accept=\(c.expect_accept), got \(quitReceived)")
            #expect((voice.flushes > 0) == c.expect_voice_flushed, "\(c.id): voice flush mismatch")
            #expect(s.executor.held.isEmpty == c.expect_input_released, "\(c.id): held release mismatch")
            #expect((nacksSent > 0) == c.expect_nack_sent, "\(c.id): unexpected nack count \(nacksSent)")
        }
    }

    @MainActor
    @Test("CAP-PROTO-04 & CAP-UX-07: NackReason disambiguation, 7-state aura wake, and label edge clamping")
    func swiftCapProto04AndCapUx07Parity() async throws {
        #expect(BuddyModel.MainCursorAuraState.allCases.count == 7)

        let model = BuddyModel(initialPointer: CGPoint(x: 200, y: 200))
        model.islandMode = true
        #expect(model.isIdleStatic == true)
        model.setMainCursorAura(.init(state: .clicking, label: "点击", point: CGPoint(x: 200, y: 200), rippleStart: 1.0, expiresAt: 1.5))
        #expect(model.isIdleStatic == false)
        // Auto-expiry in advance() guarantees action aura never stays stuck on screen.
        model.advance(pointer: CGPoint(x: 200, y: 200), now: 1.2)
        #expect(model.mainCursorAura != nil)
        model.advance(pointer: CGPoint(x: 200, y: 200), now: 1.6)
        #expect(model.mainCursorAura == nil)
        #expect(model.isIdleStatic == true)
        // Transitioning to .idle / .listening / .done clears non-yielding aura immediately.
        model.setMainCursorAura(.init(state: .acting, label: "操作中", point: CGPoint(x: 200, y: 200)))
        model.set(state: .listening)
        #expect(model.mainCursorAura == nil)
        // Answering a confirmation clears .asking aura immediately.
        model.requestConfirm(id: "cf1", summary: "确认支付", countdown: 10)
        model.setMainCursorAura(.init(state: .asking, label: "请确认", point: CGPoint(x: 200, y: 200)))
        model.answerConfirm(false)
        #expect(model.mainCursorAura == nil)

        let safe = CGRect(x: 0, y: 0, width: 1280, height: 800)
        let labelSize = CGSize(width: 140, height: 24)
        for pt in [
            CGPoint(x: 1275, y: 5),
            CGPoint(x: 5, y: 5),
            CGPoint(x: 1275, y: 795),
            CGPoint(x: 640, y: 400),
        ] {
            let c = BuddyModel.MainCursorAuraLayout.labelCenter(for: pt, in: safe, labelSize: labelSize)
            #expect(c.x - labelSize.width / 2 >= safe.minX)
            #expect(c.x + labelSize.width / 2 <= safe.maxX)
            #expect(c.y - labelSize.height / 2 >= safe.minY)
            #expect(c.y + labelSize.height / 2 <= safe.maxY)
        }

        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.captureEnabled = false
        cfg.inputTap = false
        cfg.confirmations = false
        cfg.mainCursorAuraEnabled = true
        let overlay = OverlayController(model: BuddyModel(initialPointer: CGPoint(x: 200, y: 200)))
        let session = ClientSession(config: cfg, overlay: overlay, poster: RecordingPoster())
        defer { session.close() }

        var reasons: [(NackScope, NackReason?)] = []
        session.connection.sentTap = { env in
            if env.type == EventType.inputNack, let nack = try? env.payload(InputNack.self) {
                reasons.append((nack.scope, nack.reason))
            }
        }
        session.halt(nack: .userInput, reason: .userTakeover, forceNack: true)
        #expect(overlay.model.mainCursorAura?.state == .yielding)
        session.stopLiveTask()
        #expect(overlay.model.mainCursorAura == nil)
        session.halt(nack: .userInput, reason: .sleep, forceNack: true)
        session.halt(nack: .userInput, reason: nil, forceNack: true)
        session.userStop()

        #expect(reasons.count >= 5)
        #expect(reasons[0].0 == .userInput && reasons[0].1 == .userTakeover)
        #expect(reasons[1].0 == .userInput && reasons[1].1 == .explicitStop)
        #expect(reasons[2].0 == .userInput && reasons[2].1 == .sleep)
        #expect(reasons[3].0 == .userInput && reasons[3].1 == .explicitStop)
        #expect(reasons[4].0 == .escape && reasons[4].1 == .escape)
    }
}
