import Darwin
import Foundation
import Testing
@preconcurrency @testable import FreefallClient
@testable import FreefallCore

@Suite(.serialized) struct AuditConcurrencyStabilityTests {
    /// `[M-2]` When `work` is blocked inside `Executor.execute` holding `postLock`,
    /// a non-`.killAll` `halt(nack: .userInput)` must NOT deadlock the main thread
    /// by calling `executor.releaseAll()` synchronously; it must snapshot held state
    /// via `takeHeldForRelease()`, dispatch release onto `emergencyReleaseQueue`,
    /// and return promptly on the main thread.
    @Test @MainActor func haltNonKillAllDoesNotBlockMainThreadWhenWorkHoldsPostLock() throws {
        final class SlowPostLockPoster: EventPoster, @unchecked Sendable {
            let lock = NSLock()
            let moveEntered = DispatchSemaphore(value: 0)
            let allowMoveFinish = DispatchSemaphore(value: 0)
            let keyUpPosted = DispatchSemaphore(value: 0)
            var blockFirstMove = false
            var posted: [OSEvent] = []

            func post(_ e: OSEvent, to target: PostTarget) throws {
                let shouldBlock = lock.withLock { () -> Bool in
                    posted.append(e)
                    if blockFirstMove && e.kind == .mouseMove {
                        blockFirstMove = false
                        return true
                    }
                    return false
                }
                if shouldBlock {
                    moveEntered.signal()
                    _ = allowMoveFinish.wait(timeout: .now() + 2.0)
                }
                if e.kind == .keyUp {
                    keyUpPosted.signal()
                }
            }
        }

        let poster = SlowPostLockPoster()
        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.captureEnabled = false
        cfg.inputTap = false
        let s = ClientSession(config: cfg, overlay: nil, poster: poster)
        defer {
            poster.allowMoveFinish.signal()
            s.close()
        }

        let sentLock = NSLock()
        var sentEvents: [Envelope] = []
        s.connection.sentTap = { env in sentLock.withLock { sentEvents.append(env) } }

        let map = Mapping(
            shotW: 1000,
            shotH: 800,
            display: DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1000, heightPt: 800, scale: 1)
        )
        _ = s.executor.execute(.hold(key: "shift"), mapping: map)
        try #require(s.executor.held.keys.contains("shift"))

        // Occupy `s.work` AND `Executor.postLock` with a slow mouseMove so `halt()`'s
        // 150 ms `work.async` wait times out and enters the fallback path.
        poster.lock.withLock { poster.blockFirstMove = true }
        let exec = s.executor
        s.work.async {
            _ = exec.execute(.move(x: 100, y: 100), mapping: map)
        }
        try #require(poster.moveEntered.wait(timeout: .now() + 2.0) == .success)

        let started = Date()
        s.halt(nack: .userInput, forceNack: true)
        let elapsed = Date().timeIntervalSince(started)

        // 150ms work wait + 50ms bounded emergency release wait << 2.0s blocked poster.
        #expect(elapsed < 0.8, "main-thread halt() stalled \(elapsed)s on contended postLock")
        #expect(s.executor.held.isEmpty, "held keys must be cleared atomically in memory")

        let nacks = sentLock.withLock { sentEvents.filter { $0.type == EventType.inputNack } }
        #expect(nacks.count == 1)
        let releasedNames: [String]
        if case .array(let items) = nacks.first?.data["released"] {
            releasedNames = items.compactMap { if case .string(let s) = $0 { return s } else { return nil } }
        } else {
            releasedNames = []
        }
        // The post is still blocked. A cleared in-memory plan is not a release receipt.
        #expect(releasedNames.isEmpty)

        // Once the blocked poster finishes, emergencyReleaseQueue completes keyUp off-main.
        poster.allowMoveFinish.signal()
        #expect(poster.keyUpPosted.wait(timeout: .now() + 2.0) == .success)
    }

    /// `[M-3]` Dropping a `BrainConnection` after `connect()` without calling `close()`
    /// must NOT leak via a `URLSession -> delegate` strong retain cycle, and `deinit`
    /// must invalidate the underlying session cleanly.
    @Test func brainConnectionDeallocatesWithoutExplicitClose() async throws {
        weak var weakConn: BrainConnection?
        weak var weakSession: URLSession?
        do {
            let url = try #require(URL(string: "ws://127.0.0.1:1/v1/session"))
            let conn = BrainConnection(url: url)
            weakConn = conn
            conn.connect()
            weakSession = conn.session
            #expect(conn.session != nil && conn.task != nil)
            // Deliberately drop `conn` without calling `close()`.
        }
        for _ in 0..<200 where weakConn != nil || weakSession != nil {
            try await Task.sleep(for: .milliseconds(10))
        }
        #expect(weakConn == nil, "BrainConnection leaked without close() due to URLSession delegate cycle")
        #expect(weakSession == nil, "URLSession must be invalidated in BrainConnection.deinit")
    }

    /// `[M-3]` Concurrent reads/writes to callbacks and backpressure caps must be lock-safe.
    @Test func brainConnectionCallbacksAndCapsAreThreadSafe() async throws {
        let conn = BrainConnection(url: try #require(URL(string: "ws://127.0.0.1:1/v1/session")))
        let frame = MediaFrame(kind: .jpeg, ts: 1.0, seq: 1, payload: Data([0xFF, 0xD8, 0xFF, 0xD9]))
        let group = DispatchGroup()
        for i in 0..<8 {
            group.enter()
            DispatchQueue.global().async {
                defer { group.leave() }
                for j in 0..<50 {
                    conn.maxInFlightVideo = (i + j) % 8 + 1
                    conn.maxInFlightAudio = (i + j) % 16 + 1
                    conn.onEvent = { _ in }
                    conn.onClose = { _ in }
                    conn.mediaTap = { _ in }
                    _ = conn.send(media: frame)
                }
            }
        }
        await withCheckedContinuation { cont in
            group.notify(queue: .global()) { cont.resume() }
        }
        #expect(conn.sentFrames > 0)
    }

    /// `[M-4]` `BrainProcess.stop()` must wake an in-flight `probe()` semaphore immediately
    /// and abort `nextFreePort()` scanning instead of blocking main-thread shutdown for seconds.
    @Test func brainProcessStopCancelsInFlightProbeAndPortScanPromptly() throws {
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        try #require(fd >= 0)
        defer { close(fd) }
        var yes: Int32 = 1
        setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &yes, socklen_t(MemoryLayout<Int32>.size))
        var addr = sockaddr_in()
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = 0
        addr.sin_addr.s_addr = inet_addr("127.0.0.1")
        let bindRes = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                bind(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        try #require(bindRes == 0)
        try #require(listen(fd, 4) == 0)
        var bound = sockaddr_in()
        var boundLen = socklen_t(MemoryLayout<sockaddr_in>.size)
        _ = withUnsafeMutablePointer(to: &bound) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                getsockname(fd, $0, &boundLen)
            }
        }
        let port = Int(UInt16(bigEndian: bound.sin_port))

        // 1. Direct cancellable probe with 5s timeout wakes in <0.5s when cancel closure fires.
        let registered = DispatchSemaphore(value: 0)
        let wakeLock = NSLock()
        var wakeFn: (() -> Void)?
        let probeDone = DispatchSemaphore(value: 0)
        var probeResult = true
        DispatchQueue.global().async {
            probeResult = BrainProcess.probe(host: "127.0.0.1", port: port, timeout: 5.0) { wake in
                wakeLock.withLock { wakeFn = wake }
                registered.signal()
                return { wakeLock.withLock { wakeFn = nil } }
            }
            probeDone.signal()
        }
        try #require(registered.wait(timeout: .now() + 2.0) == .success)
        let cancelStart = Date()
        wakeLock.withLock { wakeFn }?()
        #expect(probeDone.wait(timeout: .now() + 1.0) == .success)
        #expect(Date().timeIntervalSince(cancelStart) < 0.8, "probe() ignored cancellation wakeup")
        #expect(!probeResult)

        // 2. `nextFreePort` stops immediately when `isCancelled` becomes true.
        var scanned = 0
        var cancelled = false
        let found = BrainProcess.nextFreePort(after: 20000, count: 10, isCancelled: { cancelled }) { _ in
            scanned += 1
            if scanned == 2 { cancelled = true }
            return false
        }
        #expect(found == nil)
        #expect(scanned == 2, "nextFreePort must abort remaining ports once cancelled")

        // 3. `BrainProcess.stop()` while `ensure()` is probing the hanging TCP port returns quickly.
        let b = BrainProcess()
        b.install = BrainLaunch.Install(python: "/nonexistent/python", root: "/nonexistent")
        b.bundlePath = "/nonexistent/StarDive.app"
        let ensureStarted = DispatchSemaphore(value: 0)
        let origProbe = b.isFreefallBrain
        b.isFreefallBrain = { host, p in
            ensureStarted.signal()
            return origProbe(host, p)
        }
        b.ensure(brainURL: "ws://127.0.0.1:\(port)/v1/session", providerSpec: "fake:demo", keys: { [:] }) { _ in }
        try #require(ensureStarted.wait(timeout: .now() + 2.0) == .success)
        let stopStart = Date()
        b.stop()
        #expect(Date().timeIntervalSince(stopStart) < 0.8, "stop() stalled waiting on probe/nextFreePort")
    }
}
