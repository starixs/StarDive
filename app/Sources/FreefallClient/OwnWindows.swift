import CoreGraphics
import Foundation

/// StarDive's own windows as the drive-mode click check sees them. AppKit
/// state lives on the main thread, but commands run on the input queue, and
/// `ClientSession.halt` waits on that queue from main, so the check cannot
/// ask main synchronously while holding locks. The floating panels publish
/// geometry and click-through handlers here instead.
public enum OwnWindows {
    private static let lock = NSLock()
    private static var clickThrough: Set<Int> = []
    private static var takingClicks: [String: [CGRect]] = [:]

    /// A non-activating floating UI panel (Agent Island, Corner Answer, Pinned Surfaces)
    /// that can temporarily become click-through (`ignoresMouseEvents = true`) while
    /// StarDive dispatches Drive-mode pointer events to the underlying window.
    public struct PassThroughPanel: Sendable {
        public let key: String
        public let owner: UInt
        public let windowNumber: Int
        public let frame: CGRect
        public let isDragging: Bool
        public let setPassThrough: @Sendable (Bool, CGPoint?) -> Bool
        /// Optional main-thread check verifying WindowServer's live hit-test table no longer
        /// hits this window after `ignoresMouseEvents = true`.
        public let isCommitted: (@Sendable (CGPoint?) -> Bool)?

        public init(
            key: String,
            owner: UInt = 0,
            windowNumber: Int,
            frame: CGRect,
            isDragging: Bool = false,
            setPassThrough: @escaping @Sendable (Bool, CGPoint?) -> Bool,
            isCommitted: (@Sendable (CGPoint?) -> Bool)? = nil
        ) {
            self.key = key
            self.owner = owner
            self.windowNumber = windowNumber
            self.frame = frame
            self.isDragging = isDragging
            self.setPassThrough = setPassThrough
            self.isCommitted = isCommitted
        }
    }

    private static var passThroughPanels: [String: PassThroughPanel] = [:]

    /// Record whether window `number` ignores mouse events right now.
    public static func set(_ number: Int, ignoresMouseEvents: Bool) {
        guard number > 0 else { return }
        lock.lock()
        defer { lock.unlock() }
        if ignoresMouseEvents { clickThrough.insert(number) } else { clickThrough.remove(number) }
    }

    /// Parts of click-through windows that still take clicks (Quartz global
    /// points), e.g. the overlay's pill, which turns mouse events on as soon
    /// as the pointer reaches it. Each `source` (the pill, the drawings,
    /// `corner_answer`, `pinned_surfaces`) keeps its own list.
    public static func setTakingClicks(_ rects: [CGRect], source: String = "pill") {
        lock.lock()
        defer { lock.unlock() }
        takingClicks[source] = rects
    }

    public static func snapshot() -> (clickThrough: Set<Int>, takingClicks: [CGRect]) {
        lock.lock()
        defer { lock.unlock() }
        return (clickThrough, takingClicks.keys.sorted().flatMap { takingClicks[$0] ?? [] })
    }

    /// Register or refresh a floating panel that supports temporary click-through
    /// during StarDive's Drive-mode pointer dispatch.
    public static func registerPassThrough(
        key: String,
        owner: UInt = 0,
        windowNumber: Int,
        frame: CGRect,
        isDragging: Bool = false,
        isCommitted: (@Sendable (CGPoint?) -> Bool)? = nil,
        setPassThrough: @escaping @Sendable (Bool, CGPoint?) -> Bool
    ) {
        lock.lock()
        defer { lock.unlock() }
        passThroughPanels[key] = PassThroughPanel(
            key: key,
            owner: owner,
            windowNumber: windowNumber,
            frame: frame,
            isDragging: isDragging,
            setPassThrough: setPassThrough,
            isCommitted: isCommitted
        )
    }

    public static func updatePassThroughDragging(key: String, owner: UInt = 0, isDragging: Bool) {
        lock.lock()
        defer { lock.unlock() }
        guard let existing = passThroughPanels[key],
              owner == 0 || existing.owner == 0 || existing.owner == owner else { return }
        passThroughPanels[key] = PassThroughPanel(
            key: existing.key,
            owner: existing.owner,
            windowNumber: existing.windowNumber,
            frame: existing.frame,
            isDragging: isDragging,
            setPassThrough: existing.setPassThrough,
            isCommitted: existing.isCommitted
        )
    }

    public static func unregisterPassThrough(key: String, owner: UInt = 0) {
        lock.lock()
        defer { lock.unlock() }
        if owner != 0, let existing = passThroughPanels[key], existing.owner != 0, existing.owner != owner {
            return
        }
        passThroughPanels.removeValue(forKey: key)
    }

    public static func passThroughSnapshot() -> [PassThroughPanel] {
        lock.lock()
        defer { lock.unlock() }
        return passThroughPanels.keys.sorted().compactMap { passThroughPanels[$0] }
    }

    /// Window numbers that belong to StarDive's pass-through floating UI or
    /// permanently click-through overlays (excluded when checking whether a
    /// non-pass-through StarDive window such as Settings sits at a target point).
    public static func passThroughWindowNumbers() -> Set<Int> {
        lock.lock()
        defer { lock.unlock() }
        var nums = clickThrough
        for panel in passThroughPanels.values where panel.windowNumber > 0 {
            nums.insert(panel.windowNumber)
        }
        return nums
    }

    /// Rects of `takingClicks` sources that do NOT have a registered pass-through
    /// floating panel (e.g. drawings or legacy non-pass-through controls).
    public static func nonPassThroughTakingClicksSnapshot() -> [CGRect] {
        lock.lock()
        defer { lock.unlock() }
        return takingClicks.keys.sorted()
            .filter { passThroughPanels[$0] == nil }
            .flatMap { takingClicks[$0] ?? [] }
    }

    /// True if `pt` lands inside a `takingClicks` region whose source does NOT
    /// have a registered pass-through floating panel.
    public static func hasNonPassThroughTakingClicks(at pt: CGPoint) -> Bool {
        nonPassThroughTakingClicksSnapshot().contains(where: { $0.contains(pt) })
    }

    /// Exact Liang-Barsky test for whether closed segment `a -> b` intersects `rect`.
    public static func segmentIntersectsRect(_ a: CGPoint, _ b: CGPoint, _ rect: CGRect) -> Bool {
        guard !rect.isNull, !rect.isEmpty,
              rect.minX.isFinite, rect.minY.isFinite, rect.maxX.isFinite, rect.maxY.isFinite,
              a.x.isFinite, a.y.isFinite, b.x.isFinite, b.y.isFinite else {
            return false
        }
        if rect.contains(a) || rect.contains(b) { return true }
        let dx = b.x - a.x
        let dy = b.y - a.y
        var t0: CGFloat = 0
        var t1: CGFloat = 1
        let edges: [(CGFloat, CGFloat)] = [
            (-dx, a.x - rect.minX),
            (dx, rect.maxX - a.x),
            (-dy, a.y - rect.minY),
            (dy, rect.maxY - a.y),
        ]
        for (p, q) in edges {
            if p == 0 {
                if q < 0 { return false }
            } else {
                let r = q / p
                if p < 0 {
                    if r > t1 { return false }
                    if r > t0 { t0 = r }
                } else {
                    if r < t0 { return false }
                    if r < t1 { t1 = r }
                }
            }
        }
        return t0 <= t1
    }

    /// Returns registered pass-through panels intersecting any target point or
    /// drag segment, plus whether any intersecting panel is currently being
    /// actively dragged by the user.
    public static func matchingPassThroughPanels(
        points: [CGPoint],
        segments: [(CGPoint, CGPoint)] = []
    ) -> (panels: [PassThroughPanel], blockedByDrag: Bool) {
        let all = passThroughSnapshot()
        guard !all.isEmpty, !points.isEmpty || !segments.isEmpty else { return ([], false) }
        var matched: [PassThroughPanel] = []
        var blockedByDrag = false
        for panel in all {
            let hitPoint = points.contains { panel.frame.contains($0) }
            let hitSegment = !hitPoint && segments.contains { segmentIntersectsRect($0.0, $0.1, panel.frame) }
            if hitPoint || hitSegment {
                if panel.isDragging { blockedByDrag = true }
                matched.append(panel)
            }
        }
        return (matched, blockedByDrag)
    }

    /// Deadlock-free, cancellation-aware temporary click-through lease for
    /// StarDive's floating panels during Drive-mode HID mouse dispatch.
    /// Waits for WindowServer to commit `ignoresMouseEvents = true` (~6-8 ms on a
    /// live display, 0 ms when offscreen/mocked) without blocking the main RunLoop.
    public final class PassThroughLease: @unchecked Sendable {
        public enum AcquireResult {
            case acquired(PassThroughLease)
            case cancelled
            case failed
        }

        private final class State: @unchecked Sendable {
            let lock = NSLock()
            var cancelled = false
            var mainDone = false
            var ok = true
            var released = false
            var enabled: [PassThroughPanel] = []
        }

        private let state: State
        private let restoreDelayMs: Int

        private init(state: State, restoreDelayMs: Int) {
            self.state = state
            self.restoreDelayMs = restoreDelayMs
        }

        deinit {
            release(eventsPosted: false)
        }

        public static func acquire(
            panels: [PassThroughPanel],
            probePoint: CGPoint?,
            isCancelled: () -> Bool,
            restoreDelayMs: Int = 35,
            timeoutMs: Int = 150
        ) -> AcquireResult {
            let state = State()
            guard !panels.isEmpty else {
                return .acquired(PassThroughLease(state: state, restoreDelayMs: restoreDelayMs))
            }
            if isCancelled() { return .cancelled }

            let enableAll: () -> (Bool, [PassThroughPanel]) = {
                var enabled: [PassThroughPanel] = []
                for panel in panels {
                    if panel.setPassThrough(true, probePoint) {
                        enabled.append(panel)
                    } else {
                        for prev in enabled.reversed() { _ = prev.setPassThrough(false, nil) }
                        return (false, [])
                    }
                }
                return (true, enabled)
            }

            if Thread.isMainThread {
                let (ok, enabled) = enableAll()
                guard ok else { return .failed }
                state.lock.withLock {
                    state.enabled = enabled
                    state.mainDone = true
                }
                return .acquired(PassThroughLease(state: state, restoreDelayMs: restoreDelayMs))
            }

            let sem = DispatchSemaphore(value: 0)
            let overallDeadline = DispatchTime.now() + .milliseconds(timeoutMs)

            func pollCommit(enabled: [PassThroughPanel], commitDeadline: DispatchTime) {
                let cancelled = state.lock.withLock { state.cancelled }
                if cancelled {
                    for panel in enabled.reversed() { _ = panel.setPassThrough(false, nil) }
                    sem.signal()
                    return
                }
                let committed = enabled.allSatisfy { $0.isCommitted?(probePoint) ?? true }
                if committed {
                    let rollback: [PassThroughPanel] = state.lock.withLock {
                        state.mainDone = true
                        if state.cancelled { return enabled }
                        state.ok = true
                        state.enabled = enabled
                        return []
                    }
                    for panel in rollback.reversed() { _ = panel.setPassThrough(false, nil) }
                    sem.signal()
                    return
                }
                if DispatchTime.now() >= commitDeadline {
                    // Fail closed: WindowServer still reports our floating window as
                    // hit-testing at the target; roll back rather than letting a click be swallowed.
                    for panel in enabled.reversed() { _ = panel.setPassThrough(false, nil) }
                    state.lock.withLock {
                        state.mainDone = true
                        state.ok = false
                    }
                    sem.signal()
                    return
                }
                DispatchQueue.main.asyncAfter(deadline: .now() + .milliseconds(3)) {
                    pollCommit(enabled: enabled, commitDeadline: commitDeadline)
                }
            }

            DispatchQueue.main.async {
                let alreadyCancelled = state.lock.withLock { state.cancelled }
                if alreadyCancelled {
                    sem.signal()
                    return
                }
                let (ok, enabled) = enableAll()
                if !ok {
                    state.lock.withLock {
                        state.mainDone = true
                        state.ok = false
                    }
                    sem.signal()
                    return
                }
                let commitDeadline = min(DispatchTime.now() + .milliseconds(min(60, timeoutMs)), overallDeadline)
                pollCommit(enabled: enabled, commitDeadline: commitDeadline)
            }

            let sliceMs = 4
            var waited = 0
            var signalled = false
            while waited < timeoutMs {
                if sem.wait(timeout: .now() + .milliseconds(sliceMs)) == .success {
                    signalled = true
                    break
                }
                waited += sliceMs
                if isCancelled() {
                    let toRollback: [PassThroughPanel] = state.lock.withLock {
                        state.cancelled = true
                        let list = state.enabled
                        state.enabled = []
                        return list
                    }
                    if !toRollback.isEmpty {
                        DispatchQueue.main.async {
                            for panel in toRollback.reversed() { _ = panel.setPassThrough(false, nil) }
                        }
                    }
                    return .cancelled
                }
            }

            if !signalled {
                let toRollback: [PassThroughPanel] = state.lock.withLock {
                    state.cancelled = true
                    let list = state.enabled
                    state.enabled = []
                    return list
                }
                if !toRollback.isEmpty {
                    DispatchQueue.main.async {
                        for panel in toRollback.reversed() { _ = panel.setPassThrough(false, nil) }
                    }
                }
                return .failed
            }

            let succeeded = state.lock.withLock { state.ok && !state.cancelled }
            guard succeeded else { return .failed }
            return .acquired(PassThroughLease(state: state, restoreDelayMs: restoreDelayMs))
        }

        public func release(eventsPosted: Bool) {
            let toRestore: [PassThroughPanel] = state.lock.withLock {
                guard !state.released else { return [] }
                state.released = true
                let list = state.enabled
                state.enabled = []
                return list
            }
            guard !toRestore.isEmpty else { return }
            let restore: @Sendable () -> Void = {
                for panel in toRestore.reversed() {
                    _ = panel.setPassThrough(false, nil)
                }
            }
            if Thread.isMainThread && (!eventsPosted || restoreDelayMs <= 0) {
                restore()
            } else if eventsPosted && restoreDelayMs > 0 {
                DispatchQueue.main.asyncAfter(deadline: .now() + .milliseconds(restoreDelayMs), execute: restore)
            } else {
                DispatchQueue.main.async(execute: restore)
            }
        }
    }

    /// Cached Quartz-global rectangle of the visible floating Agent Island panel
    /// (nil when hidden). Updated on the main thread on show/hide/move/resize so
    /// `CGEventTap` callbacks never issue synchronous WindowServer IPC.
    private static var islandFrame: CGRect?
    private static var islandFrameOwner: UInt = 0

    public static func setIslandFrame(_ rect: CGRect?, owner: UInt = 0) {
        lock.lock()
        defer { lock.unlock() }
        if rect == nil, owner != 0, islandFrameOwner != 0, islandFrameOwner != owner {
            return
        }
        islandFrame = rect
        islandFrameOwner = rect == nil ? 0 : owner
    }

    public static var islandFrameSnapshot: CGRect? {
        lock.lock()
        defer { lock.unlock() }
        return islandFrame
    }

    /// The drawing layer's windows and whether frames may show them
    /// (Settings > Drawings: "Let the model see its drawings"). Read by the
    /// capture filter.
    private static var drawWindows: [UInt32] = []
    private static var drawVisible = false

    public static func setDrawWindows(_ ids: [UInt32], visible: Bool) {
        lock.lock()
        defer { lock.unlock() }
        drawWindows = ids
        drawVisible = visible
    }

    public static func drawLayer() -> (ids: [UInt32], visible: Bool) {
        lock.lock()
        defer { lock.unlock() }
        return (drawWindows, drawVisible)
    }
}
