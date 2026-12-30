import Foundation

/// The command ids this client has taken in this session, so a command the
/// brain's message delivers again (a resent envelope after a reconnect, the
/// same batch twice) never runs a second time. Ids restart with each session
/// (`c_000000000001` again), so the set is cleared when a session starts.
///
/// Canonical brain IDs (`c_{:012}` for `n >= 1`, exact round-trip equality so
/// `"c_1"` and `"c_000000000001"` never collide) are stored in sorted disjoint
/// inclusive intervals and are never evicted during a session.
/// Non-canonical / arbitrary string IDs are stored in a set with a generous
/// defensive FIFO cap (default `65_536`).
public struct SeenCommands: Sendable {
    public static let defaultCapacity = 65_536
    public let capacity: Int
    private var intervals: [(lo: UInt64, hi: UInt64)] = []
    private var otherIDs = Set<String>()
    private var otherOrder: [String] = []
    private var otherHead = 0
    public private(set) var repeats = 0

    public init(capacity: Int = SeenCommands.defaultCapacity) {
        self.capacity = max(1, capacity)
    }

    static func parseCanonicalID(_ id: String) -> UInt64? {
        let utf8 = id.utf8
        guard utf8.count >= 14 else { return nil } // "c_" + at least 12 digits
        var idx = utf8.startIndex
        guard utf8[idx] == UInt8(ascii: "c") else { return nil }
        idx = utf8.index(after: idx)
        guard utf8[idx] == UInt8(ascii: "_") else { return nil }
        idx = utf8.index(after: idx)
        let digitCount = utf8.distance(from: idx, to: utf8.endIndex)
        if digitCount > 12 && utf8[idx] == UInt8(ascii: "0") { return nil }
        var value: UInt64 = 0
        while idx < utf8.endIndex {
            let b = utf8[idx]
            guard b >= UInt8(ascii: "0") && b <= UInt8(ascii: "9") else { return nil }
            let (mul, o1) = value.multipliedReportingOverflow(by: 10)
            if o1 { return nil }
            let (sum, o2) = mul.addingReportingOverflow(UInt64(b - UInt8(ascii: "0")))
            if o2 { return nil }
            value = sum
            idx = utf8.index(after: idx)
        }
        return value >= 1 ? value : nil
    }

    /// True the first time an id is seen; false for a repeat.
    public mutating func take(_ id: String) -> Bool {
        if let n = Self.parseCanonicalID(id) {
            if takeCanonical(n) { return true }
            repeats += 1
            return false
        }
        guard otherIDs.insert(id).inserted else {
            repeats += 1
            return false
        }
        otherOrder.append(id)
        if otherOrder.count - otherHead > capacity {
            let evicted = otherOrder[otherHead]
            otherHead += 1
            otherIDs.remove(evicted)
            if otherHead >= 1024 && otherHead * 2 >= otherOrder.count {
                otherOrder.removeFirst(otherHead)
                otherHead = 0
            }
        }
        return true
    }

    private mutating func takeCanonical(_ n: UInt64) -> Bool {
        if let lastIndex = intervals.indices.last {
            let last = intervals[lastIndex]
            if n >= last.lo && n <= last.hi { return false }
            if last.hi < UInt64.max && n == last.hi + 1 {
                intervals[lastIndex].hi = n
                return true
            }
            if n > last.hi {
                intervals.append((n, n))
                return true
            }
        }
        // Binary search: first index with lo > n.
        var loIdx = 0
        var hiIdx = intervals.count
        while loIdx < hiIdx {
            let mid = loIdx + (hiIdx - loIdx) / 2
            if intervals[mid].lo <= n {
                loIdx = mid + 1
            } else {
                hiIdx = mid
            }
        }
        let idx = loIdx
        let mergeLeft: Bool
        if idx > 0 {
            let lHi = intervals[idx - 1].hi
            if n <= lHi { return false }
            mergeLeft = lHi < UInt64.max && n == lHi + 1
        } else {
            mergeLeft = false
        }
        let mergeRight: Bool
        if idx < intervals.count {
            let rLo = intervals[idx].lo
            mergeRight = n < UInt64.max && n + 1 == rLo
        } else {
            mergeRight = false
        }
        switch (mergeLeft, mergeRight) {
        case (true, true):
            intervals[idx - 1].hi = intervals[idx].hi
            intervals.remove(at: idx)
        case (true, false):
            intervals[idx - 1].hi = n
        case (false, true):
            intervals[idx].lo = n
        case (false, false):
            intervals.insert((n, n), at: idx)
        }
        return true
    }

    public mutating func reset() {
        intervals.removeAll()
        otherIDs.removeAll()
        otherOrder.removeAll()
        otherHead = 0
    }
}
