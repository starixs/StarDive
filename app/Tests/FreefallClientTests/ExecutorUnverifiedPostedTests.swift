import ApplicationServices
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

@Suite struct ExecutorUnverifiedPostedTests {
    final class ManualClock: @unchecked Sendable {
        private let lock = NSLock()
        private var nanos: UInt64 = 1_000_000_000
        lazy var clock = SessionClock(startNanos: 1_000_000_000) { [weak self] in
            guard let self else { return 1_000_000_000 }
            return self.lock.withLock { self.nanos }
        }

        func advance(seconds: Double) {
            lock.withLock { nanos += UInt64((seconds * 1e9).rounded()) }
        }
    }

    @Test func unverifiedAXPressAndInsertOutcomesAlwaysReportPostedAndPostedTimestamp() throws {
        let manual = ManualClock()
        manual.advance(seconds: 1.25)
        let ex = Executor(mode: .background, poster: RecordingPoster(), clock: manual.clock)
        ex.lastPID = 42
        ex.axTypeSettleTimeout = 0

        // 1. resolveAXClick -> press_unverified must include posted="1" and postedAt == pre-call clock (1.25),
        //    NOT the delayed return clock (2.25).
        let pressOut = try #require(ex.resolveAXClick([
            Executor.AXClickCandidate(
                pid: 42,
                role: "AXButton",
                frame: { CGRect(x: 0, y: 0, width: 100, height: 40) },
                enabled: { true },
                canPress: { true },
                summary: { ["role": "AXButton"] },
                press: {
                    manual.advance(seconds: 1.0)
                    return .cannotComplete
                }
            )
        ], planned: [], cursor: CGPoint(x: 10, y: 10)))
        #expect(!pressOut.ok)
        #expect(pressOut.error == "press_unverified")
        #expect(pressOut.via == "ax-press")
        #expect(pressOut.postedAt == 1.25)
        #expect(manual.clock.now() == 2.25)
        #expect(pressOut.observed["posted"] == "1")
        #expect(pressOut.observedJSON.object?["via"] == .string("ax-press"))
        #expect(pressOut.observedJSON.object?["posted"] == .string("1"))

        // 2. axType (ax-insert & ax-value) -> insertion_unverified includes posted="1" and pre-write postedAt.
        for attr in [kAXSelectedTextAttribute, kAXValueAttribute] {
            let expectedAt = manual.clock.now()
            let field = Executor.AXTextField(
                readValue: { "before" },
                isSettable: { $0 == attr },
                set: { _, _ in
                    manual.advance(seconds: 0.75)
                    return false
                },
                summary: { [:] }
            )
            let insertOut = try #require(ex.axType("hello", field: field, planned: [], bound: true))
            #expect(!insertOut.ok)
            #expect(insertOut.error == "insertion_unverified")
            #expect(insertOut.via == (attr == kAXValueAttribute ? "ax-value" : "ax-insert"))
            #expect(insertOut.postedAt == expectedAt)
            #expect(manual.clock.now() > expectedAt)
            #expect(insertOut.observed["posted"] == "1")
            #expect(insertOut.observedJSON.object?["posted"] == .string("1"))
        }

        // 3. selectAll -> selection_unverified includes posted="1" and pre-write postedAt.
        let selAt = manual.clock.now()
        var selField = Executor.AXTextField(
            readValue: { "draft" },
            isSettable: { $0 == kAXSelectedTextRangeAttribute },
            set: { _, _ in true },
            summary: { [:] }
        )
        selField.setRange = { _ in
            manual.advance(seconds: 0.5)
            return false
        }
        let selOut = ex.selectAll(field: selField, pid: 42, planned: []) { _ in true }
        #expect(!selOut.ok)
        #expect(selOut.error == "selection_unverified")
        #expect(selOut.via == "ax-select-all")
        #expect(selOut.postedAt == selAt)
        #expect(selOut.observed["posted"] == "1")
        #expect(selOut.observedJSON.object?["posted"] == .string("1"))

        // 4. replaceSelection -> replacement_unverified includes posted="1" and pre-write postedAt.
        var repField = Executor.AXTextField(
            readValue: { "draft" },
            isSettable: { $0 == kAXSelectedTextRangeAttribute || $0 == kAXValueAttribute },
            set: { _, _ in
                manual.advance(seconds: 0.5)
                return false
            },
            summary: { [:] }
        )
        var currentRange = NSRange(location: 0, length: 0)
        repField.readRange = { currentRange }
        repField.setRange = { r in currentRange = r; return true }
        let okSel = ex.selectAll(field: repField, pid: 42, planned: []) { _ in true }
        #expect(okSel.ok)
        let selection = try #require(ex.selectedAll)
        let repAt = manual.clock.now()
        let repOut = ex.replaceSelection(selection, text: "next", pid: 42, requested: nil, planned: [])
        #expect(!repOut.ok)
        #expect(repOut.error == "replacement_unverified")
        #expect(repOut.via == "ax-value")
        #expect(repOut.postedAt == repAt)
        #expect(repOut.observed["posted"] == "1")
        #expect(repOut.observedJSON.object?["posted"] == .string("1"))

        // 5. openFolder AXPressMenu failure -> press_unverified includes posted="1" and pre-call postedAt.
        let target = ProcessIdentity(pid: 42, startSec: 1, startUsec: 0)
        ex.targetAlive = { $0 == target }
        ex.frontmostPID = { 42 }
        let rowHit = Executor.FileRowHit(
            pid: 42,
            frame: CGRect(x: 0, y: 0, width: 100, height: 24),
            enabled: true,
            stillMatches: { true },
            select: { true },
            readyForKeys: { true },
            listFocused: { true },
            isDirectoryTarget: true,
            windowMain: { true }
        )
        let openAt = manual.clock.now()
        let openOut = ex.openFolder(rowHit, at: CGPoint(x: 10, y: 10), target: target) {
            .available(recheck: { true }, press: {
                manual.advance(seconds: 0.5)
                return .cannotComplete
            })
        }
        #expect(!openOut.ok)
        #expect(openOut.error == "press_unverified")
        #expect(openOut.via == "ax-press")
        #expect(openOut.postedAt == openAt)
        #expect(manual.clock.now() > openAt)
        #expect(openOut.observed["posted"] == "1")
        #expect(openOut.observedJSON.object?["posted"] == .string("1"))
    }

    @Test func quitReceiptEffectUnknownUsesPostedAtAndReportsPostedCount() throws {
        let manual = ManualClock()
        manual.advance(seconds: 2.0)
        let poster = RecordingPoster()
        let ex = Executor(mode: .drive, poster: poster, clock: manual.clock)
        ex.quitSettleTimeout = 1.0

        let target = ProcessIdentity(pid: 77, startSec: 1, startUsec: 0)
        ex.frontmostPID = { 77 }
        ex.targetAlive = { $0 == target }
        ex.quitWindow = ClientTests.quitWindow
        ex.hasExited = { _ in
            manual.advance(seconds: 0.6)
            return false
        }

        let cmd = try #require(CommandParser.parse("press cmd+q")?.command)
        let out = ex.execute(cmd, mapping: nil, frameRecipient: target)
        #expect(!out.ok)
        #expect(out.error == "effect_unknown")
        #expect(out.via == "pid-events")
        #expect(out.postedAt == 2.0)
        #expect(manual.clock.now() >= 3.0)
        #expect(out.observed["quit"] == "unverified")
        #expect(out.observed["posted"] != nil && out.observed["posted"] != "0")
        #expect(out.observedJSON.object?["posted"] == .string(out.observed["posted"]!))
    }

    @Test func observedJSONDefensiveInvariantEnsuresPostedOnNonNoneFailures() {
        let raw = ExecOutcome(ok: false, error: "press_unverified", via: "ax-press", postedAt: 1.5)
        #expect(raw.observedJSON.object?["via"] == .string("ax-press"))
        #expect(raw.observedJSON.object?["posted"] == .string("unknown"))

        let zero = ExecOutcome(ok: false, error: "stale_target", via: "none")
        #expect(zero.observedJSON.object?["via"] == .string("none"))
        #expect(zero.observedJSON.object?["posted"] == nil)
    }

    @MainActor
    @Test func clientSessionFinishPreservesPostedAtAndFlushesQueueWithPostedFacts() throws {
        var cfg = SessionConfig()
        cfg.captureEnabled = false
        cfg.inputTap = false
        let session = ClientSession(config: cfg)
        defer { session.close() }
        var sent: [Envelope] = []
        session.connection.sentTap = { sent.append($0) }

        let closeCmd = WireCommand(cmdID: "c_000000000001", line: "press cmd+q", frameSeq: 1, mode: "drive")
        let queuedCmd = WireCommand(cmdID: "c_000000000002", line: "click 10 20", frameSeq: 1, mode: "drive")
        session.inFlight = closeCmd
        session.queue = [queuedCmd]

        let postedTime = 0.0123
        let out = ExecOutcome(
            ok: false,
            error: "effect_unknown",
            via: "pid-events",
            postedAt: postedTime,
            observed: ["posted": "4", "quit": "unverified"]
        )
        session.finish(closeCmd, out)

        let resultEnvelopes = sent.filter { $0.type == EventType.commandResults }
        let allResults = try resultEnvelopes.flatMap { try $0.payload(CommandResults.self).results }
        let closeRes = try #require(allResults.first(where: { $0.cmd_id == "c_000000000001" }))
        let flushedRes = try #require(allResults.first(where: { $0.cmd_id == "c_000000000002" }))

        #expect(!closeRes.ok)
        #expect(closeRes.error == "effect_unknown")
        #expect(closeRes.at == postedTime)
        #expect(closeRes.observed?.object?["via"] == .string("pid-events"))
        #expect(closeRes.observed?.object?["posted"] == .string("4"))
        #expect(closeRes.observed?.object?["quit"] == .string("unverified"))

        #expect(!flushedRes.ok)
        #expect(flushedRes.error == "stale_target")
        #expect(flushedRes.observed?.object?["via"] == .string("none"))
    }

    @MainActor
    @Test func clientSessionRejectsReplayOfCancelledAndNackedCmdIDsPast512() throws {
        var cfg = SessionConfig()
        cfg.captureEnabled = false
        cfg.inputTap = false
        let session = ClientSession(config: cfg)
        defer { session.close() }
        var sent: [Envelope] = []
        session.connection.sentTap = { sent.append($0) }

        // Deliver c_000000000001 and halt/NACK it.
        session.handle(Envelope(type: EventType.commands, ts: 1, data: [
            "cmds": [["cmd_id": "c_000000000001", "line": "wait 5000", "mode": "drive"]]
        ]))
        session.halt(nack: .escape)
        sent.removeAll()

        // Pump 550 more unique canonical IDs (simulating a long session past 512).
        for i in 2...551 {
            let id = String(format: "c_%012llu", UInt64(i))
            let ok = session.seenCmds.take(id)
            #expect(ok)
        }

        // Replay of the NACKed c_000000000001 must still be dropped with zero execution and zero receipt.
        session.handle(Envelope(type: EventType.commands, ts: 2, data: [
            "cmds": [["cmd_id": "c_000000000001", "line": "wait 5000", "mode": "drive"]]
        ]))
        #expect(sent.filter { $0.type == EventType.commandResults }.isEmpty)
        #expect(session.queue.isEmpty)

        // New session (`session.created`) starts fresh from c_000000000001 cleanly.
        session.handle(Envelope(type: EventType.sessionCreated, ts: 3, data: [
            "session": "s_fresh", "brain": "freefall/0.2"
        ]))
        let acceptedInNewSession = session.seenCmds.take("c_000000000001")
        #expect(acceptedInNewSession)
    }
}
