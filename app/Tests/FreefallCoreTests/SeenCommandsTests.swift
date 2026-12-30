import Foundation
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

    @Test func longSessionNeverEvictsCanonicalOrArbitraryIDsPast512() {
        var seen = SeenCommands()
        for i in 1...600 {
            let id = String(format: "c_%012llu", UInt64(i))
            let ok = seen.take(id)
            #expect(ok, "first delivery of \(id) must succeed")
        }
        // Replay c_000000000001 after 600 unique canonical IDs: MUST be rejected.
        let r1 = seen.take("c_000000000001")
        let r2 = seen.take("c_000000000300")
        let r3 = seen.take("c_000000000600")
        #expect(!r1 && !r2 && !r3)
        #expect(seen.repeats == 3)

        // Arbitrary string IDs past 512 ("first" + "2".."513") must also not evict at 512.
        let first = seen.take("first")
        #expect(first)
        for i in 2...513 {
            let ok = seen.take(String(i))
            #expect(ok)
        }
        let a1 = seen.take("first")
        let a2 = seen.take("2")
        let a3 = seen.take("513")
        #expect(!a1 && !a2 && !a3)
    }

    @Test func outOfOrderGapsAndNonCollidingVariants() {
        var seen = SeenCommands()
        let seq = [
            "c_000000000003", "c_000000000001", "c_000000000002",
            "c_000000000001", "c_000000000002", "c_000000000003",
        ].map { seen.take($0) }
        #expect(seq == [true, true, true, false, false, false])

        // Non-canonical "c_1", "c_0000000000001", and "c_000000000000" must never collide with canonical "c_000000000001".
        let variants = [
            "c_1", "c_0000000000001", "c_000000000000",
            "c_1", "c_0000000000001", "c_000000000000",
        ].map { seen.take($0) }
        #expect(variants == [true, true, true, false, false, false])

        // Skip gap c_000000000002 across 600 commands, then replay c_000000000001 and fill gap.
        var gapped = SeenCommands()
        let first = gapped.take("c_000000000001")
        #expect(first)
        for i in 3...605 {
            let ok = gapped.take(String(format: "c_%012llu", UInt64(i)))
            #expect(ok)
        }
        let replayFirst = gapped.take("c_000000000001")
        let fillGap = gapped.take("c_000000000002")
        let replayGap = gapped.take("c_000000000002")
        #expect(!replayFirst && fillGap && !replayGap)

        // Boundary near UInt64.max must never overflow.
        let maxID = "c_\(UInt64.max)"
        let prevMaxID = "c_\(UInt64.max - 1)"
        let bounds = [maxID, prevMaxID, maxID, prevMaxID].map { gapped.take($0) }
        #expect(bounds == [true, true, false, false])
    }

    @Test func defensiveCapAppliesOnlyToNonCanonicalIDs() {
        var seen = SeenCommands(capacity: 2)
        // Canonical IDs are never evicted even when defensive non-canonical capacity is 2.
        for i in 1...10 {
            let ok = seen.take(String(format: "c_%012llu", UInt64(i)))
            #expect(ok)
        }
        let replayCanon = seen.take("c_000000000001")
        #expect(!replayCanon)

        // Arbitrary non-canonical strings respect explicit defensive cap.
        let taken = ["a", "b", "c", "c", "b", "a"].map { seen.take($0) }
        #expect(taken == [true, true, true, false, false, true])
    }
}
