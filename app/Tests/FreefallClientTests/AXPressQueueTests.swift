import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

@MainActor @Suite struct AXPressQueueTests {
    private func client(_ poster: RecordingPoster, mode: InputMode = .background) -> ClientSession {
        var config = SessionConfig()
        config.mode = mode
        config.captureEnabled = false
        config.inputTap = false
        return ClientSession(config: config, overlay: nil, poster: poster)
    }

    private func submit(_ cmds: [WireCommand], to session: ClientSession) throws {
        let event = CommandsEvent(cmds: cmds)
        session.handle(Envelope(type: EventType.commands, ts: 1, data: try JSONValue.from(event)))
    }

    @Test(arguments: ["click 10 10", "press #1"])
    func uncertainPressStopsSuffixEvenWithoutDirectReview(_ line: String) throws {
        let poster = RecordingPoster()
        let s = client(poster)
        let first = WireCommand(cmdID: "first", line: line, mode: "background")
        let next = WireCommand(cmdID: "next", line: "click 20 20", mode: "background")
        var completed: [String] = []
        s.events.commandDone = { cmd, out in
            completed.append(cmd.cmd_id)
            #expect(out.error == "press_unverified" && out.postedAt == 1.0)
        }
        _ = s.seenCmds.take("previous")
        let firstAccepted = s.seenCmds.reserve(first.cmd_id)
        #expect(firstAccepted)
        s.inFlight = first
        let churn = (0...512).map { WireCommand(cmdID: "cmd-\($0)", line: "wait 1", mode: "background") }
        try submit([next] + churn + [next, first], to: s)
        #expect(s.queue.count == churn.count + 1)
        #expect(s.seenCmds.repeats == 2)
        s.finish(first, ExecOutcome(ok: false, error: "press_unverified", via: "ax-press", postedAt: 1))
        #expect(!s.inputUnfinished && !s.busy)
        #expect(completed == ["first"])
        // Both sides of the original press can age out of the ordinary history.
        // Delivering it again must not execute either side.
        let previous = WireCommand(cmdID: "previous", line: "press a", mode: "background")
        try submit([previous, first, next], to: s)
        #expect(!s.inputUnfinished && completed == ["first"])
        #expect(poster.log.isEmpty)
    }

    @Test func interruptedPressKeepsItsIDAndLateResultCannotCancelNewWork() throws {
        let poster = RecordingPoster()
        let s = client(poster)
        let old = WireCommand(cmdID: "old", line: "click 10 10", mode: "background")
        let oldAccepted = s.seenCmds.reserve(old.cmd_id)
        #expect(oldAccepted)
        s.inFlight = old
        s.halt(nack: nil)
        for i in 0...512 { _ = s.seenCmds.take("noise-\(i)") }
        try submit([old], to: s)
        #expect(!s.inputUnfinished && s.seenCmds.isUncertainPress("old"))
        let newer = WireCommand(cmdID: "new", line: "click 10 10", mode: "background")
        let newerAccepted = s.seenCmds.reserve(newer.cmd_id)
        #expect(newerAccepted)
        s.inFlight = newer
        let next = WireCommand(cmdID: "tail", line: "wait 1", mode: "background")
        try submit([next], to: s)
        s.finish(old, ExecOutcome(ok: false, error: "press_unverified", via: "ax-press"))
        #expect(s.inFlight == newer && s.queue == [next])
        s.halt(nack: nil)
        #expect(poster.log.isEmpty)
    }

    @Test func unknownAXFailureReleasesOnlyLocalHeldInputs() throws {
        let poster = RecordingPoster()
        let s = client(poster, mode: .drive)
        let first = WireCommand(cmdID: "press", line: "press #1", mode: "drive")
        s.inFlight = first
        s.executor.held.keys = ["shift"]
        try submit([WireCommand(cmdID: "release", line: "release shift", mode: "drive"),
                    WireCommand(cmdID: "edit", line: "press a", mode: "drive")], to: s)
        // Even a missing error code must not reopen input after the AX call.
        s.finish(first, ExecOutcome(ok: false, via: "ax-press"))
        s.work.sync {}
        #expect(!s.inputUnfinished)
        #expect(poster.log.map { $0.0.kind } == [.keyUp])
        #expect(poster.log.first?.0.key == "shift")
    }

    @Test func directoryMenuKeepsItsOwnVerificationPath() throws {
        let s = client(RecordingPoster())
        let first = WireCommand(cmdID: "folder", line: "press cmd+o", mode: "background")
        let next = WireCommand(cmdID: "next", line: "wait 1", mode: "background")
        s.inFlight = first
        try submit([next], to: s)
        s.finish(first, ExecOutcome(ok: false, error: "press_unverified", via: "ax-press",
                                    postedAt: 1, observed: ["ax_action": "AXPressMenu"]))
        #expect(s.queue == [next])
        #expect(!s.seenCmds.isUncertainPress("folder"))
        s.halt(nack: nil)
    }

    @Test func successfulPressKeepsTheOrdinaryQueue() throws {
        let s = client(RecordingPoster())
        let first = WireCommand(cmdID: "press", line: "press #1", mode: "background")
        let next = WireCommand(cmdID: "next", line: "wait 1", mode: "background")
        s.inFlight = first
        try submit([next], to: s)
        s.finish(first, ExecOutcome(ok: true, via: "ax-press", postedAt: 1))
        #expect(s.queue == [next])
        #expect(!s.seenCmds.isUncertainPress("press"))
        s.halt(nack: nil)
    }
}
