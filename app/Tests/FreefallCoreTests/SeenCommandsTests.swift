import Testing
@testable import FreefallCore

@Suite struct SeenCommandsTests {
    @Test func aCommandDeliveredAgainIsNotTakenTwice() {
        var seen = SeenCommands()
        let taken = ["c_000000000001", "c_000000000002", "c_000000000001", "c_000000000002"].map { seen.take($0) }
        #expect(taken == [true, true, false, false])  // the last two: a resent envelope
        #expect(seen.repeats == 2)
    }

    @Test func aNewSessionNumbersFromOneAgain() {
        var seen = SeenCommands()
        let first = seen.take("c_000000000001")
        seen.reset()
        let again = seen.take("c_000000000001")
        #expect(first && again)
    }

    @Test func memoryIsBoundedOldestFirst() {
        var seen = SeenCommands(capacity: 2)
        let taken = ["a", "b", "c", "c", "b", "a"].map { seen.take($0) }
        // "a" was forgotten when "c" came in: the oldest id left the window.
        #expect(taken == [true, true, true, false, false, true])
    }

    @Test func outstandingCommandsAndUncertainPressSurviveOrdinaryChurn() {
        var seen = SeenCommands()
        let accepted = ["active", "pending"].map { seen.reserve($0) }
        #expect(accepted == [true, true])
        for i in 0...512 { _ = seen.take("ordinary-\(i)") }
        let repeated = ["active", "pending"].map { seen.reserve($0) }
        #expect(repeated == [false, false])
        seen.finish("active", uncertainPress: true)
        seen.finish("pending")
        let repeatedAfterFinish = seen.reserve("pending")
        #expect(!repeatedAfterFinish)
        for i in 0...512 { _ = seen.take("another-\(i)") }
        let uncertainRepeat = seen.take("active")
        #expect(!uncertainRepeat && seen.isUncertainPress("active"))
        let expired = seen.reserve("pending")
        #expect(expired)
        seen.reset()
        let restarted = ["active", "pending"].map { seen.reserve($0) }
        #expect(restarted == [true, true])
    }

    @Test func independentPressHistoryIsAlsoBounded() {
        var seen = SeenCommands(capacity: 2)
        for id in ["a", "b", "c"] {
            let first = seen.reserve(id)
            #expect(first)
            seen.finish(id, uncertainPress: true)
        }
        #expect(!seen.isUncertainPress("a"))
        let taken = ["b", "c", "a"].map { seen.reserve($0) }
        #expect(taken == [false, false, true])
    }
}
