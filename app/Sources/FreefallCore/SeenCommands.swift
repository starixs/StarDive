import Foundation

/// Session-local command IDs. Outstanding work cannot age out before its
/// receipt. Traffic on the ordinary FIFO cannot evict an uncertain press.
public struct SeenCommands: Sendable {
    public let capacity: Int
    private var pending = Set<String>()
    private var completed = History()
    private var uncertain = History()
    public private(set) var repeats = 0

    public init(capacity: Int = 512) { self.capacity = max(1, capacity) }

    /// O(1) eviction even while draining a long cancelled batch.
    private struct History: Sendable {
        var ids = Set<String>()
        var order: [String] = []
        var oldest = 0

        mutating func insert(_ id: String, capacity: Int) {
            guard ids.insert(id).inserted else { return }
            if order.count == capacity {
                ids.remove(order[oldest])
                order[oldest] = id
                oldest = (oldest + 1) % capacity
            } else {
                order.append(id)
            }
        }
    }

    /// Use for commands whose disposition is known at admission.
    public mutating func take(_ id: String) -> Bool {
        guard reserve(id) else { return false }
        finish(id)
        return true
    }

    /// Keep one ID per queued or executing command until finish or halt.
    public mutating func reserve(_ id: String) -> Bool {
        guard !completed.ids.contains(id), !uncertain.ids.contains(id), pending.insert(id).inserted else {
            repeats += 1
            return false
        }
        return true
    }

    public mutating func finish(_ id: String, uncertainPress: Bool = false) {
        pending.remove(id)
        if pending.isEmpty && pending.capacity > capacity { pending.removeAll() }
        if uncertainPress {
            uncertain.insert(id, capacity: capacity)
        } else {
            completed.insert(id, capacity: capacity)
        }
    }

    public func isUncertainPress(_ id: String) -> Bool { uncertain.ids.contains(id) }

    /// IDs restart at one only on a new session, never on input takeover.
    public mutating func reset() {
        pending.removeAll()
        completed = History()
        uncertain = History()
    }
}
