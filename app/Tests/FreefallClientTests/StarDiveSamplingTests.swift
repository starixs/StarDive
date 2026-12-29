import CoreMedia
import CoreVideo
import Foundation
import ScreenCaptureKit
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Behavioral contrast, trace proofs, and lifecycle regressions for StarDive
/// 30 fps local sampling with event-driven throttling (`capture/stardive-sampling`).
@Suite struct StarDiveSamplingTests {
    static func buffer(fill bgra: UInt32, stardive: Bool = true) throws -> CVPixelBuffer {
        let pb = try stardive ? SecureFieldMaskTests.white(width: 256, height: 192) : SecureFieldMaskTests.white()
        CVPixelBufferLockBaseAddress(pb, [])
        let base = CVPixelBufferGetBaseAddress(pb)!
        let bpr = CVPixelBufferGetBytesPerRow(pb)
        for y in 40..<80 {
            let row = base.advanced(by: y * bpr).assumingMemoryBound(to: UInt32.self)
            for x in 60..<100 { row[x] = bgra }
        }
        CVPixelBufferUnlockBaseAddress(pb, [])
        return pb
    }

    static func grayBGRA(_ v: UInt8) -> UInt32 {
        let x = UInt32(v)
        return 0xFF000000 | (x << 16) | (x << 8) | x
    }

    final class TraceBox: @unchecked Sendable {
        private let lock = NSLock()
        private var _frames: [CapturedFrame] = []
        private var waiters: [(count: Int, cont: CheckedContinuation<Void, Never>)] = []

        var frames: [CapturedFrame] { lock.withLock { _frames } }

        func append(_ f: CapturedFrame) {
            let ready: [CheckedContinuation<Void, Never>] = lock.withLock {
                _frames.append(f)
                let count = _frames.count
                var done: [CheckedContinuation<Void, Never>] = []
                waiters.removeAll { item in
                    if count >= item.count {
                        done.append(item.cont)
                        return true
                    }
                    return false
                }
                return done
            }
            ready.forEach { $0.resume() }
        }

        func waitForCount(_ count: Int) async {
            await withCheckedContinuation { cont in
                let satisfied: Bool = lock.withLock {
                    if _frames.count >= count { return true }
                    waiters.append((count, cont))
                    return false
                }
                if satisfied { cont.resume() }
            }
        }
    }

    static func emptyCallback(_ c: ScreenCapturer) throws {
        var sample: CMSampleBuffer?
        let status = CMSampleBufferCreate(
            allocator: kCFAllocatorDefault, dataBuffer: nil, dataReady: true, makeDataReadyCallback: nil,
            refcon: nil, formatDescription: nil, sampleCount: 0, sampleTimingEntryCount: 0,
            sampleTimingArray: nil, sampleSizeEntryCount: 0, sampleSizeArray: nil, sampleBufferOut: &sample)
        try #require(status == noErr)
        let sb = try #require(sample)
        try #require(sb.isValid && sb.imageBuffer == nil)
        let stream = SCStream(filter: SCContentFilter(), configuration: SCStreamConfiguration(), delegate: nil)
        c.stream(stream, didOutputSampleBuffer: sb, of: .screen)
    }

    static func makeCapturer(maxFPS: Double = 4, heartbeat: Double = 1.0, stardive: Bool,
                             clockNow: @escaping () -> Double,
                             box: TraceBox,
                             snapshot: (@Sendable () -> CVPixelBuffer?)? = nil) -> ScreenCapturer {
        var opts = CaptureOptions()
        opts.maxFPS = maxFPS
        opts.heartbeat = heartbeat
        let c = ScreenCapturer(options: opts, clock: SessionClock()) { box.append($0) }
        c.updateStreamConfiguration = { _, done in done(nil) }
        c.now = clockNow
        c.display = SecureFieldMaskTests.area
        c.fullDisplay = SecureFieldMaskTests.area
        c.secureFields = { _ in .mask([]) }
        if let snapshot {
            c.snapshot = { _, done in done(snapshot()) }
        }
        if stardive {
            c.setStarDiveSampling(true)
            c.queue.sync {}
        }
        return c
    }

    @Test func onlyStarDiveCruiseUsesAlignedJPEGsEvenAtSameFPS() throws {
        let box = TraceBox()
        let c = Self.makeCapturer(maxFPS: 30, stardive: false, clockNow: { 1 }, box: box)
        defer { c.stop() }
        let area = DisplayGeometry(id: 1, x: -1512, y: 0, widthPt: 1512, heightPt: 982, scale: 2)
        c.display = area
        c.fullDisplay = area
        var widths: [Int] = []
        c.updateStreamConfiguration = { cfg, done in widths.append(cfg.width); done(nil) }
        c.setStarDiveSampling(true)
        try c.queue.sync {
            let cfg = c.configuration(for: area)
            #expect(cfg.width == 1088 && cfg.height == 704 && !cfg.preservesAspectRatio)
            let inspect = c.configuration(for: area, maxEdge: 2048)
            #expect(inspect.width == 2048 && inspect.height == 1330)
            let pb = try SecureFieldMaskTests.white(width: cfg.width, height: cfg.height)
            c.process(pb, status: .complete, displayTime: nil, captured: 1)
            let frame = try #require(box.frames.first)
            let decoded = MaskTests.luma(frame.jpeg)
            #expect(decoded.w == 1088 && decoded.h == 704)
            let point = frame.mapping.toGlobal(1087, 703)
            let shot = frame.mapping.toShot(point.x, point.y)
            #expect(shot?.x == 1087 && shot?.y == 703)
        }
        c.setStarDiveSampling(false)
        c.queue.sync {
            let cfg = c.configuration(for: area)
            #expect(cfg.width == 1280 && cfg.height == 831)
            #expect(widths == [1088, 1280])
        }
    }

    // MARK: - Pure FramePacer deterministic trace

    @Test func pacerLimitsRapid30FPSBurstAndPreservesStaticHeartbeat() {
        var pacer = FramePacer(minInterval: 0.25)
        var lastSent = -1.0
        var sends = 0
        var defers = 0
        for i in 0..<30 {
            let t = Double(i) / 30.0
            switch pacer.onSample(changed: true, now: t, lastSent: lastSent, heartbeat: 1.0, captured: t, afterHold: false) {
            case .sendNow:
                sends += 1
                lastSent = t
            case .deferUntil:
                defers += 1
            case .skip:
                Issue.record("changed frame must never skip")
            }
        }
        // 30 changed samples over 1s at 4 fps encode cap: 4 immediate sends + 1 pending trailing frame = 5 max.
        #expect(sends == 4)
        #expect(defers == 26)
        #expect(pacer.hasPending)
        pacer.clearPending()

        // Static screen for 1.0s at 30 fps: 0 sends until heartbeat at +1.0s.
        var staticSends = 0
        var staticSkips = 0
        let base = lastSent
        for i in 1...30 {
            let t = base + Double(i) / 30.0
            switch pacer.onSample(changed: false, now: t, lastSent: lastSent, heartbeat: 1.0, captured: t, afterHold: false) {
            case .sendNow:
                staticSends += 1
                lastSent = t
            case .skip:
                staticSkips += 1
            case .deferUntil:
                Issue.record("static frame must never defer")
            }
        }
        #expect(staticSends == 1)
        #expect(staticSkips == 29)
    }

    // MARK: - Behavioral contrast: naive 30 fps vs StarDive throttled 30 fps

    @Test func continuousRapid30FPSChangesEncodeOnlyNecessaryFramesAndDeliverFinalFrame() async throws {
        // 1) Baseline contrast: naive maxFPS = 30 encodes and sends every single frame (30/30).
        let naiveBox = TraceBox()
        var naiveTime = 0.0
        let naive = Self.makeCapturer(maxFPS: 30, heartbeat: 1.0, stardive: false, clockNow: { naiveTime }, box: naiveBox)
        defer { naive.stop() }
        naive.queue.sync {
            for i in 0..<30 {
                naiveTime = Double(i) / 30.0
                let pb = try! Self.buffer(fill: Self.grayBGRA(UInt8(i * 8)), stardive: false)
                naive.process(pb, status: .complete, displayTime: nil, captured: naiveTime)
            }
        }
        #expect(naive.framesSeen == 30)
        #expect(naive.framesEncoded == 30)
        #expect(naive.framesSent == 30)

        // 2) StarDive sampling: 30 fps local inspection with 4 fps encode/upload pacing.
        //    Fast-running synthetic clock over 1.0s; real trailing timer triggers a fresh snapshot.
        let skyBox = TraceBox()
        var skyTime = 0.0
        let finalShade: UInt8 = 232
        let finalScreen = try Self.buffer(fill: Self.grayBGRA(finalShade))
        var snapshotCalls = 0
        let sky = Self.makeCapturer(maxFPS: 4, heartbeat: 1.0, stardive: true, clockNow: { skyTime }, box: skyBox)
        sky.snapshot = { cfg, done in
            snapshotCalls += 1
            #expect(cfg.width == 256 && cfg.height == 192)
            done(finalScreen)
        }
        defer { sky.stop() }
        sky.queue.sync {
            for i in 0..<30 {
                skyTime = Double(i) / 30.0
                let shade = i == 29 ? finalShade : UInt8(i * 8)
                let pb = try! Self.buffer(fill: Self.grayBGRA(shade))
                sky.process(pb, status: .complete, displayTime: nil, captured: skyTime)
            }
        }
        // During the 1s burst, only 4 frames encoded immediately; recapture intent stays armed without caching pixels.
        #expect(sky.framesSeen == 30)
        #expect(sky.framesEncoded == 4)
        #expect(sky.framesSent == 4)
        #expect(snapshotCalls == 0)
        #expect(sky.queue.sync { sky.hasPending })

        // Advance synthetic clock and wait for the real trailing timer to recapture the fresh screen.
        skyTime = 1.1
        await skyBox.waitForCount(5)
        #expect(snapshotCalls == 1)
        #expect(sky.framesEncoded == 5)
        #expect(sky.framesSent == 5)
        #expect(!sky.queue.sync { sky.hasPending })

        let finalFrame = try #require(skyBox.frames.last)
        let luma = MaskTests.luma(finalFrame.jpeg)
        // Center of changed block (60..<100, 40..<80) matches fresh final screen, not an earlier frame.
        #expect(abs(Int(luma.px[60 * luma.w + 80]) - Int(finalShade)) <= 4)
        #expect(try #require(finalFrame.captured) == 1.1)
        #expect(finalFrame.lumaGrid != nil)
        #expect(finalFrame.changedRect?.isEmpty == false)

        // 3) Priority 1: when the next actual complete frame arrives after cooldown before any timer fires,
        //    it fulfills the recapture intent directly with zero snapshot calls.
        let p1Box = TraceBox()
        var p1Time = 0.0
        var p1Snapshots = 0
        let p1 = Self.makeCapturer(maxFPS: 4, heartbeat: 1.0, stardive: true, clockNow: { p1Time }, box: p1Box)
        p1.snapshot = { _, done in p1Snapshots += 1; done(finalScreen) }
        defer { p1.stop() }
        p1.queue.sync {
            p1.process(try! Self.buffer(fill: Self.grayBGRA(20)), status: .complete, displayTime: nil, captured: 0.0)
            p1Time = 0.05
            p1.process(try! Self.buffer(fill: Self.grayBGRA(120)), status: .complete, displayTime: nil, captured: 0.05)
            #expect(p1.hasPending)
            p1Time = 0.26
            p1.process(try! Self.buffer(fill: Self.grayBGRA(210)), status: .complete, displayTime: nil, captured: 0.26)
            #expect(!p1.hasPending)
        }
        #expect(p1.framesSent == 2 && p1Snapshots == 0)
        #expect(p1Box.frames.last?.captured == 0.26)
    }

    // MARK: - Static screen: no encode spike, local heartbeat preserved

    @Test func staticScreenAt30FPSDoesNotInflateEncodesAndKeepsHeartbeat() throws {
        let box = TraceBox()
        var now = 0.0
        let c = Self.makeCapturer(maxFPS: 4, heartbeat: 1.0, stardive: true, clockNow: { now }, box: box)
        defer { c.stop() }
        let staticPB = try Self.buffer(fill: Self.grayBGRA(120))

        c.queue.sync {
            for i in 0..<30 {
                now = Double(i) / 30.0
                c.process(staticPB, status: .complete, displayTime: nil, captured: now)
            }
        }
        // Only the initial frame encoded across 30 identical samples in < 1.0s.
        #expect(c.framesSeen == 30)
        #expect(c.framesEncoded == 1)
        #expect(c.framesSent == 1)
        #expect(!c.queue.sync { c.hasPending })

        // At +1.0s, local heartbeat fires once with changedRect == [].
        c.queue.sync {
            now = 1.0
            c.process(staticPB, status: .complete, displayTime: nil, captured: now)
        }
        #expect(c.framesSeen == 31)
        #expect(c.framesEncoded == 2)
        #expect(c.framesSent == 2)
        #expect(box.frames.last?.changedRect == [])

        // 30 idle callbacks during < 1.0s encode 0 frames; 1 heartbeat at +2.0s.
        c.queue.sync {
            for i in 1..<30 {
                now = 1.0 + Double(i) / 30.0
                c.process(staticPB, status: .idle, displayTime: nil, captured: now)
            }
        }
        #expect(c.framesEncoded == 2 && c.framesSent == 2)
        c.queue.sync {
            now = 2.0
            c.process(staticPB, status: .idle, displayTime: nil, captured: now)
        }
        #expect(c.framesEncoded == 3 && c.framesSent == 3)
        #expect(box.frames.last?.changedRect == [])
    }

    // MARK: - Transient revert drops stale pending

    @Test func transientFlashBackToBaselineDropsStalePendingFrame() async throws {
        let box = TraceBox()
        var now = 0.0
        let c = Self.makeCapturer(maxFPS: 10, heartbeat: 1.0, stardive: true, clockNow: { now }, box: box)
        defer { c.stop() }
        let basePB = try Self.buffer(fill: Self.grayBGRA(200))
        let flashPB = try Self.buffer(fill: Self.grayBGRA(20))

        c.queue.sync {
            now = 0.0
            c.process(basePB, status: .complete, displayTime: nil, captured: now)
            now = 0.03
            c.process(flashPB, status: .complete, displayTime: nil, captured: now)
            #expect(c.hasPending)
            now = 0.06
            c.process(basePB, status: .complete, displayTime: nil, captured: now)
            #expect(!c.hasPending)
        }
        try await Task.sleep(nanoseconds: 140_000_000)
        #expect(c.framesEncoded == 1 && c.framesSent == 1)
    }

    // MARK: - Stop / disable / stream stop cancel pending with zero tail frames

    @Test func stopDisableAndStreamStopCancelPendingWithZeroTailFrames() async throws {
        // 1) stop() cancels pending trailing frame.
        do {
            let box = TraceBox()
            var now = 0.0
            let c = Self.makeCapturer(maxFPS: 10, heartbeat: 1.0, stardive: true, clockNow: { now }, box: box)
            c.queue.sync {
                c.process(try! Self.buffer(fill: Self.grayBGRA(40)), status: .complete, displayTime: nil, captured: 0.0)
                now = 0.03
                c.process(try! Self.buffer(fill: Self.grayBGRA(200)), status: .complete, displayTime: nil, captured: 0.03)
                #expect(c.hasPending)
            }
            c.stop()
            try await Task.sleep(nanoseconds: 150_000_000)
            #expect(c.framesSent == 1 && c.framesEncoded == 1)
            #expect(!c.queue.sync { c.hasPending })
        }

        // 2) Disabling StarDive sampling cancels pending trailing frame.
        do {
            let box = TraceBox()
            var now = 0.0
            let c = Self.makeCapturer(maxFPS: 10, heartbeat: 1.0, stardive: true, clockNow: { now }, box: box)
            defer { c.stop() }
            c.queue.sync {
                c.process(try! Self.buffer(fill: Self.grayBGRA(40)), status: .complete, displayTime: nil, captured: 0.0)
                now = 0.03
                c.process(try! Self.buffer(fill: Self.grayBGRA(200)), status: .complete, displayTime: nil, captured: 0.03)
                #expect(c.hasPending)
            }
            c.setStarDiveSampling(false)
            try await Task.sleep(nanoseconds: 150_000_000)
            #expect(c.framesSent == 1 && c.framesEncoded == 1)
            #expect(!c.queue.sync { c.hasPending })
        }

        // 3) System streamStopped cancels pending trailing frame.
        do {
            let box = TraceBox()
            var now = 0.0
            let c = Self.makeCapturer(maxFPS: 10, heartbeat: 1.0, stardive: true, clockNow: { now }, box: box)
            defer { c.stop() }
            c.queue.sync {
                c.process(try! Self.buffer(fill: Self.grayBGRA(40)), status: .complete, displayTime: nil, captured: 0.0)
                now = 0.03
                c.process(try! Self.buffer(fill: Self.grayBGRA(200)), status: .complete, displayTime: nil, captured: 0.03)
                #expect(c.hasPending)
            }
            c.streamStopped(NSError(domain: "SCStreamErrorDomain", code: -3815))
            try await Task.sleep(nanoseconds: 150_000_000)
            #expect(c.framesSent == 1 && c.framesEncoded == 1)
            #expect(!c.queue.sync { c.hasPending })
        }
    }

    // MARK: - Private masking, password hold, and display move safety

    @Test func privateMaskingAndPasswordHoldApplyToPendingTrailingFrameWithout30HzAXPolling() throws {
        let box = TraceBox()
        var now = 0.0
        var opts = CaptureOptions()
        opts.mode = .app
        opts.targetApp = String(getpid())
        opts.cropToTarget = false
        opts.maxFPS = 10
        opts.heartbeat = 1.0
        let c = ScreenCapturer(options: opts, clock: SessionClock()) { box.append($0) }
        c.updateStreamConfiguration = { _, done in done(nil) }
        defer { c.stop() }
        c.now = { now }
        c.bound = ProcessIdentity.of(getpid())
        c.display = SecureFieldMaskTests.area
        c.fullDisplay = SecureFieldMaskTests.area
        c.appWindows = { _ in [(-230, 50, 40, 30)] }
        var verdict: SecureFieldMask.Verdict = .mask([])
        var maskChecks = 0
        c.secureFields = { _ in
            maskChecks += 1
            return verdict
        }
        let changedScreen = try Self.buffer(fill: Self.grayBGRA(180))
        var snapshotCalls = 0
        c.snapshot = { _, done in
            snapshotCalls += 1
            done(changedScreen)
        }
        c.setStarDiveSampling(true)
        c.queue.sync {}

        // Initial frame sent and masked to the target app window.
        c.queue.sync {
            c.process(try! Self.buffer(fill: Self.grayBGRA(60)), status: .complete, displayTime: nil, captured: 0.0)
        }
        #expect(c.framesSent == 1 && box.frames.first?.windows == 1 && box.frames.first?.lumaGrid != nil)

        // Frame #1 changes inside cooldown, then password hold activates before trailing recapture fires.
        c.queue.sync {
            now = 0.02
            c.process(changedScreen, status: .complete, displayTime: nil, captured: 0.02)
            #expect(c.hasPending)
            // Advance the synthetic clock and fire the pending flush on the
            // capture queue. The real timer is covered by the burst test.
            verdict = .hold(.noBounds)
            now = 0.12
            c.flushPending()
        }
        c.queue.sync {
            #expect(snapshotCalls == 1)
            #expect(c.framesSent == 1)
            #expect(!c.hasPending)
        }

        // While held, 30 fps samples must NOT hammer SecureFieldMask at 30 Hz and must retain no pending buffer.
        let checksBeforeHoldBurst = maskChecks
        c.queue.sync {
            for i in 1...15 {
                now = 0.12 + Double(i) / 30.0  // 0.5s window at 10 fps cap -> at most ~5 checks, never 15.
                c.process(try! Self.buffer(fill: Self.grayBGRA(UInt8(100 + i * 5))), status: .complete, displayTime: nil, captured: now)
                #expect(!c.hasPending)
            }
        }
        let burstChecks = maskChecks - checksBeforeHoldBurst
        #expect(burstChecks <= 6 && burstChecks >= 4)
        #expect(c.framesSent == 1)
    }

    @Test func displayMoveCancelsPendingFrameFromOldDisplay() async throws {
        let box = TraceBox()
        var now = 0.0
        var opts = CaptureOptions()
        opts.mode = .app
        opts.targetApp = String(getpid())
        opts.cropToTarget = false
        opts.maxFPS = 10
        let c = ScreenCapturer(options: opts, clock: SessionClock()) { box.append($0) }
        c.updateStreamConfiguration = { _, done in done(nil) }
        defer { c.stop() }
        c.now = { now }
        c.bound = ProcessIdentity.of(getpid())
        c.display = DisplayMoveTests.first
        c.fullDisplay = DisplayMoveTests.first
        c.secureFields = { _ in .mask([]) }
        var windows = [DisplayMoveTests.onFirst]
        c.appWindows = { _ in windows }
        c.displays = { [DisplayMoveTests.first, DisplayMoveTests.second] }
        c.retarget = { _, _, _ in }  // move stays in flight
        c.setStarDiveSampling(true)
        c.queue.sync {}

        c.queue.sync {
            c.process(try! Self.buffer(fill: Self.grayBGRA(50)), status: .complete, displayTime: nil, captured: 0.0)
            now = 0.03
            c.process(try! Self.buffer(fill: Self.grayBGRA(180)), status: .complete, displayTime: nil, captured: 0.03)
            #expect(c.hasPending)
            // App moves to display 2: pending old-display frame must be cancelled immediately.
            windows = [DisplayMoveTests.onSecond]
            now = 1.1
            c.refreshRegionIfDue()
            #expect(!c.hasPending)
        }
        try await Task.sleep(nanoseconds: 140_000_000)
        #expect(c.framesSent == 1)
    }

    // MARK: - Both StarDive voice entrypoints + action/voice boundaries + non-StarDive isolation

    @MainActor
    @Test(arguments: [LiveProviders.qwenDirect, LiveProviders.raixisStarDive])
    func stardiveVoiceOpenCloseLifecycleBothProviders(provider: String) {
        var config = SessionConfig()
        config.captureEnabled = false
        config.inputTap = false
        let session = ClientSession(config: config)
        defer { session.close() }
        let capturer = session.newCapturer()
        session.capturer = capturer
        var appliedIntervals: [CMTime] = []
        capturer.updateStreamConfiguration = { cfg, done in
            appliedIntervals.append(cfg.minimumFrameInterval)
            done(nil)
        }

        // Baseline: 4 fps, queueDepth 3.
        #expect(!capturer.stardiveSampling)
        let before = capturer.configuration(for: SecureFieldMaskTests.area)
        #expect(before.minimumFrameInterval == CMTime(value: 1, timescale: 4))
        #expect(before.queueDepth == 3)

        // startLive alone does not prematurely flip to 30 fps before live.state(on: true).
        session.startLive(provider: provider)
        capturer.queue.sync {}
        #expect(!capturer.stardiveSampling && appliedIntervals.isEmpty)

        // Confirmed on -> 30 fps, queueDepth 4.
        session.handle(Envelope(type: EventType.liveState, ts: 0, data: [
            "on": true, "provider": .string(provider),
        ]))
        capturer.queue.sync {}
        #expect(capturer.stardiveSampling)
        let active = capturer.configuration(for: SecureFieldMaskTests.area)
        #expect(active.minimumFrameInterval == CMTime(value: 1, timescale: 30))
        #expect(active.queueDepth == 4)
        #expect(appliedIntervals == [CMTime(value: 1, timescale: 30)])

        // A capture restart while StarDive is active starts directly at 30 fps.
        let restarted = session.newCapturer()
        #expect(restarted.stardiveSampling)
        #expect(restarted.configuration(for: SecureFieldMaskTests.area).minimumFrameInterval == CMTime(value: 1, timescale: 30))
        restarted.stop()

        // Client stopLive() -> immediately returns to 4 fps.
        session.stopLive()
        capturer.queue.sync {}
        #expect(!capturer.stardiveSampling)
        #expect(capturer.configuration(for: SecureFieldMaskTests.area).minimumFrameInterval == CMTime(value: 1, timescale: 4))
        #expect(appliedIntervals == [CMTime(value: 1, timescale: 30), CMTime(value: 1, timescale: 4)])

        // Late live.state(on: true) from the stopped run is ignored.
        session.handle(Envelope(type: EventType.liveState, ts: 1, data: ["on": true, "provider": .string(provider)]))
        session.handle(Envelope(type: EventType.liveState, ts: 2, data: ["on": false, "provider": .string(provider)]))
        capturer.queue.sync {}
        #expect(!capturer.stardiveSampling)

        // Re-enable then remote stop (live.state on: false) -> returns to 4 fps.
        session.startLive(provider: provider)
        session.handle(Envelope(type: EventType.liveState, ts: 3, data: ["on": true, "provider": .string(provider)]))
        capturer.queue.sync {}
        #expect(capturer.stardiveSampling)
        session.handle(Envelope(type: EventType.liveState, ts: 4, data: ["on": false, "provider": .string(provider)]))
        capturer.queue.sync {}
        #expect(!capturer.stardiveSampling)
        #expect(appliedIntervals.last == CMTime(value: 1, timescale: 4))
    }

    @MainActor
    @Test func voiceAndActionBoundariesFlushLatestFrameImmediately() async throws {
        var config = SessionConfig()
        config.captureEnabled = false
        config.inputTap = false
        let overlay = OverlayController()
        let session = ClientSession(config: config, overlay: overlay)
        defer { session.close() }
        let box = TraceBox()
        var now = 0.0
        var currentScreen = try Self.buffer(fill: Self.grayBGRA(30))
        var snapshotCalls = 0
        let capturer = Self.makeCapturer(maxFPS: 4, heartbeat: 1.0, stardive: false, clockNow: { now }, box: box)
        capturer.snapshot = { _, done in
            snapshotCalls += 1
            done(currentScreen)
        }
        session.capturer = capturer
        session.startLive(provider: LiveProviders.qwenDirect)
        session.handle(Envelope(type: EventType.liveState, ts: 0, data: [
            "on": true, "provider": .string(LiveProviders.qwenDirect),
        ]))
        capturer.queue.sync {}
        #expect(capturer.stardiveSampling)

        // Frame 0 sent at t = 0.00; Frame 1 changed at t = 0.03 (deferred inside 250ms cooldown).
        capturer.queue.sync {
            capturer.process(currentScreen, status: .complete, displayTime: nil, captured: 0.0)
            now = 0.03
            currentScreen = try! Self.buffer(fill: Self.grayBGRA(170))
            capturer.process(currentScreen, status: .complete, displayTime: nil, captured: 0.03)
        }
        #expect(capturer.framesSent == 1 && capturer.queue.sync { capturer.hasPending })

        // Voice transcript boundary recaptures and sends fresh frame immediately (no 250ms wait).
        now = 0.04
        session.handle(Envelope(type: EventType.liveTranscript, ts: 0.04, data: [
            "role": "user", "text": "点这里", "final": true,
        ]))
        await box.waitForCount(2)
        #expect(snapshotCalls == 1)
        #expect(capturer.framesSent == 2 && !capturer.queue.sync { capturer.hasPending })
        #expect(box.frames.last?.captured == 0.04)

        // Voice boundary on static screen does NOT force an unchanged encode.
        session.handle(Envelope(type: EventType.liveActivity, ts: 0.05, data: [
            "who": "user", "active": false,
        ]))
        capturer.queue.sync {
            now = 0.06
            capturer.process(currentScreen, status: .complete, displayTime: nil, captured: 0.06)
        }
        #expect(capturer.framesSent == 2 && snapshotCalls == 1)

        // Action boundary: real executed command at postedAt = 0.08 allows next 30fps sample
        // (at 0.09, still inside 250ms cooldown) to send immediately even if pixels look unchanged.
        let cmd = WireCommand(cmdID: "c1", line: "click 10 10", frameSeq: 2, mode: "background")
        session.inFlight = cmd
        session.finish(cmd, ExecOutcome(ok: true, via: "ax", postedAt: 0.08))
        capturer.queue.sync {
            now = 0.09
            capturer.process(currentScreen, status: .complete, displayTime: nil, captured: 0.09)
        }
        #expect(capturer.framesSent == 3)
        #expect(box.frames.last?.captured == 0.09)

        // Subsequent unchanged samples return to normal silence (0 extra encodes).
        capturer.queue.sync {
            now = 0.12
            capturer.process(currentScreen, status: .complete, displayTime: nil, captured: 0.12)
        }
        #expect(capturer.framesSent == 3)

        // Ending the action turn returns capture pacing from verification burst to cruise.
        session.handle(Envelope(type: EventType.labelUpdated, ts: 0.125, data: ["label": "Listening"]))
        capturer.queue.sync {}

        // Push-to-talk endAudio / text input / NACK boundaries also trigger immediate recapture.
        capturer.queue.sync {
            now = 0.13
            currentScreen = try! Self.buffer(fill: Self.grayBGRA(240))
            capturer.process(currentScreen, status: .complete, displayTime: nil, captured: 0.13)
        }
        #expect(capturer.framesSent == 3 && capturer.queue.sync { capturer.hasPending })
        now = 0.14
        #expect(session.endAudio())
        await box.waitForCount(4)
        #expect(snapshotCalls == 2)
        #expect(capturer.framesSent == 4)
        #expect(box.frames.last?.captured == 0.14)

        // Same-turn delayed user transcript (`after_reply: true`) must neither overwrite the
        // agent reply bubble nor trigger a redundant capture boundary.
        session.handle(Envelope(type: EventType.liveTranscript, ts: 0.15, data: [
            "role": "agent", "text": "已完成回复。", "final": true,
        ]))
        #expect(overlay.model.bubble?.text == "已完成回复。")
        capturer.queue.sync {
            now = 0.16
            currentScreen = try! Self.buffer(fill: Self.grayBGRA(90))
            capturer.process(currentScreen, status: .complete, displayTime: nil, captured: 0.16)
        }
        #expect(capturer.framesSent == 4 && capturer.queue.sync { capturer.hasPending })
        now = 0.17
        session.handle(Envelope(type: EventType.liveTranscript, ts: 0.17, data: [
            "role": "user", "text": "延迟转写文本", "final": true, "after_reply": true,
        ]))
        capturer.queue.sync {}
        #expect(overlay.model.bubble?.text == "已完成回复。")
        #expect(snapshotCalls == 2)
        #expect(capturer.framesSent == 4)
    }

    @MainActor
    @Test func nonStarDiveMultiDisplayAndStandaloneCapturersKeepOriginalOverhead() {
        // 1) Non-StarDive live providers keep 4 fps baseline.
        for provider in [LiveProviders.appDefault, LiveProviders.doubao, LiveProviders.seedRealtime, LiveProviders.raixisRealtime] {
            var config = SessionConfig()
            config.captureEnabled = false
            config.inputTap = false
            let session = ClientSession(config: config)
            defer { session.close() }
            let capturer = session.newCapturer()
            session.capturer = capturer
            session.startLive(provider: provider)
            session.handle(Envelope(type: EventType.liveState, ts: 0, data: ["on": true, "provider": .string(provider)]))
            capturer.queue.sync {}
            #expect(!capturer.stardiveSampling)
            #expect(capturer.configuration(for: SecureFieldMaskTests.area).minimumFrameInterval == CMTime(value: 1, timescale: 4))
        }

        // 2) Multi-display linked session never enables 30 fps StarDive sampling.
        do {
            var config = SessionConfig()
            config.captureEnabled = false
            config.inputTap = false
            config.sharedDisplayID = LinkedDisplayTests.selection.foreground
            config.linkedDisplays = LinkedDisplayTests.selection
            let session = ClientSession(config: config)
            defer { session.close() }
            let capturer = ScreenCapturer(options: CaptureOptions(), clock: session.clock) { _ in }
            session.capturer = capturer
            session.startLive(provider: LiveProviders.qwenDirect)
            session.handle(Envelope(type: EventType.liveState, ts: 0, data: [
                "on": true, "provider": .string(LiveProviders.qwenDirect),
            ]))
            capturer.queue.sync {}
            #expect(!capturer.stardiveSampling)
            #expect(capturer.configuration(for: SecureFieldMaskTests.area).minimumFrameInterval == CMTime(value: 1, timescale: 4))
            capturer.stop()
        }

        // 3) Standalone ScreenCapturer (e.g. LocalTestCapture / probe) defaults to 4 fps.
        let standalone = ScreenCapturer(options: CaptureOptions(), clock: SessionClock()) { _ in }
        defer { standalone.stop() }
        #expect(!standalone.stardiveSampling)
        #expect(standalone.configuration(for: SecureFieldMaskTests.area).minimumFrameInterval == CMTime(value: 1, timescale: 4))
        #expect(standalone.configuration(for: SecureFieldMaskTests.area).queueDepth == 3)
    }

    // MARK: - Regressions CE1..CE6

    @Test func trailingRecaptureNeverReusesStalePixelsWhenPasswordFieldOrHoldChanges() async throws {
        // CE1a: password field visible at t=0.02 (white pixels), gone by t=0.05 (dark screen).
        // Recapture must send fresh t=0.05 pixels masked with t=0.05 AX, never t=0.02 unmasked pixels.
        do {
            let box = TraceBox()
            var now = 0.0
            let c = Self.makeCapturer(maxFPS: 4, heartbeat: 1.0, stardive: true, clockNow: { now }, box: box)
            defer { c.stop() }
            var verdict: SecureFieldMask.Verdict = .mask([])
            c.secureFields = { _ in verdict }
            let postPasswordScreen = try Self.buffer(fill: Self.grayBGRA(10))
            CVPixelBufferLockBaseAddress(postPasswordScreen, [])
            let base = CVPixelBufferGetBaseAddress(postPasswordScreen)!
            let bpr = CVPixelBufferGetBytesPerRow(postPasswordScreen)
            let dark = Self.grayBGRA(20)
            for y in 0..<CVPixelBufferGetHeight(postPasswordScreen) {
                let row = base.advanced(by: y * bpr).assumingMemoryBound(to: UInt32.self)
                for x in 0..<CVPixelBufferGetWidth(postPasswordScreen) { row[x] = dark }
            }
            CVPixelBufferUnlockBaseAddress(postPasswordScreen, [])
            c.snapshot = { _, done in done(postPasswordScreen) }

            c.queue.sync {
                c.process(try! Self.buffer(fill: Self.grayBGRA(40)), status: .complete, displayTime: nil, captured: 0.0)
            }
            verdict = .mask([SecureFieldMaskTests.field])
            c.queue.sync {
                now = 0.02
                // White password region + changed block: deferred without caching pixels.
                c.process(try! Self.buffer(fill: Self.grayBGRA(200)), status: .complete, displayTime: nil, captured: 0.02)
            }
            // Password field disappears before boundary flush -> fresh snapshot at 0.05 has cleared screen.
            verdict = .mask([])
            now = 0.05
            c.noteStarDiveBoundary()
            await box.waitForCount(2)
            let sent = try #require(box.frames.last)
            #expect(sent.captured == 0.05)
            #expect(MaskTests.luma(sent.jpeg).px[32 * 256 + 96] < 35)
        }

        // CE1a (still visible at flush): fresh snapshot is re-masked with current AX bounds.
        do {
            let box = TraceBox()
            var now = 0.0
            let c = Self.makeCapturer(maxFPS: 4, heartbeat: 1.0, stardive: true, clockNow: { now }, box: box)
            defer { c.stop() }
            var verdict: SecureFieldMask.Verdict = .mask([])
            c.secureFields = { _ in verdict }
            let passwordScreen = try Self.buffer(fill: Self.grayBGRA(200))
            c.snapshot = { _, done in done(passwordScreen) }

            c.queue.sync {
                c.process(try! Self.buffer(fill: Self.grayBGRA(40)), status: .complete, displayTime: nil, captured: 0.0)
            }
            verdict = .mask([SecureFieldMaskTests.field])
            c.queue.sync {
                now = 0.02
                c.process(passwordScreen, status: .complete, displayTime: nil, captured: 0.02)
            }
            now = 0.05
            c.noteStarDiveBoundary()
            await box.waitForCount(2)
            let sent = try #require(box.frames.last)
            #expect(sent.captured == 0.05)
            #expect(MaskTests.luma(sent.jpeg).px[32 * 256 + 96] < 10)
        }

        // CE1b: held-era t=0.02 frame (.hold(.noBounds)) is never retained or leaked when hold clears at t=0.05.
        do {
            let box = TraceBox()
            var now = 0.0
            let c = Self.makeCapturer(maxFPS: 4, heartbeat: 1.0, stardive: true, clockNow: { now }, box: box)
            defer { c.stop() }
            var verdict: SecureFieldMask.Verdict = .mask([])
            c.secureFields = { _ in verdict }
            // Without snapshot source (fail-closed), no stale frame can ever be emitted.
            c.queue.sync {
                c.process(try! Self.buffer(fill: Self.grayBGRA(40)), status: .complete, displayTime: nil, captured: 0.0)
            }
            verdict = .hold(.noBounds)
            c.queue.sync {
                now = 0.02
                c.process(try! Self.buffer(fill: Self.grayBGRA(200)), status: .complete, displayTime: nil, captured: 0.02)
            }
            verdict = .mask([])
            now = 0.05
            c.noteStarDiveBoundary()
            c.queue.sync {}
            c.queue.sync {}
            #expect(box.frames.count == 1)
            #expect(!c.queue.sync { c.hasPending })
        }
    }

    @Test(arguments: [false, true])
    func heartbeatPreservesGradualDriftBaseline(stardive: Bool) throws {
        // CE2: +4 drift at heartbeat (<= threshold 6) must not advance gate baseline;
        // another +4 drift (+8 total) must trigger a changed frame.
        let box = TraceBox()
        var now = 0.0
        let c = Self.makeCapturer(maxFPS: 4, heartbeat: 1.0, stardive: stardive, clockNow: { now }, box: box)
        defer { c.stop() }

        func uniformBlock(_ shade: UInt8) throws -> CVPixelBuffer {
            let pb = try Self.buffer(fill: Self.grayBGRA(shade), stardive: stardive)
            CVPixelBufferLockBaseAddress(pb, [])
            let base = CVPixelBufferGetBaseAddress(pb)!
            let bpr = CVPixelBufferGetBytesPerRow(pb)
            let bg = Self.grayBGRA(80)
            let val = Self.grayBGRA(shade)
            for y in 0..<CVPixelBufferGetHeight(pb) {
                let row = base.advanced(by: y * bpr).assumingMemoryBound(to: UInt32.self)
                for x in 0..<CVPixelBufferGetWidth(pb) { row[x] = (y >= 40 && y < 80 && x >= 60 && x < 100) ? val : bg }
            }
            CVPixelBufferUnlockBaseAddress(pb, [])
            return pb
        }

        c.queue.sync {
            now = 0.0
            c.process(try! uniformBlock(80), status: .complete, displayTime: nil, captured: 0.0)
            now = 1.0
            c.process(try! uniformBlock(84), status: .complete, displayTime: nil, captured: 1.0)
            now = 1.3
            c.process(try! uniformBlock(88), status: .complete, displayTime: nil, captured: 1.3)
        }
        #expect(box.frames.count == 3)
        #expect(box.frames[1].changedRect == [])
        #expect(box.frames[2].changedRect?.isEmpty == false)
    }

    @Test func postActionIdleUpdatesBaselineAndPacerPreservesArmedActionBoundary() throws {
        // CE3a: post-action .idle while change B is pending sends non-empty changedRect,
        // lumaGrid, commits B to gate, and detects revert B -> A.
        let box = TraceBox()
        var now = 0.0
        let c = Self.makeCapturer(maxFPS: 4, heartbeat: 1.0, stardive: true, clockNow: { now }, box: box)
        defer { c.stop() }
        let bufA = try Self.buffer(fill: Self.grayBGRA(40))
        let bufB = try Self.buffer(fill: Self.grayBGRA(200))

        c.queue.sync {
            now = 0.00
            c.process(bufA, status: .complete, displayTime: nil, captured: 0.00)
            now = 0.03
            c.process(bufB, status: .complete, displayTime: nil, captured: 0.03)
        }
        c.noteStarDiveBoundary(after: 0.05, allowUnchanged: true)
        c.queue.sync {}
        #expect(c.queue.sync { c.hasPending })

        c.queue.sync {
            now = 0.06
            c.process(bufB, status: .idle, displayTime: nil, captured: 0.06)
        }
        #expect(!c.queue.sync { c.hasPending })
        let f2 = try #require(box.frames.count == 2 ? box.frames[1] : nil)
        #expect(f2.changedRect?.isEmpty == false)
        #expect(f2.lumaGrid != nil)

        c.queue.sync {
            now = 0.40
            c.process(bufA, status: .complete, displayTime: nil, captured: 0.40)
        }
        #expect(box.frames.count == 3)
        #expect(box.frames[2].changedRect?.isEmpty == false)

        // CE3b: voice boundary flushing older pending(0.03) must not wipe armed action boundary(after: 0.05),
        // and nil pendingCaptured must not satisfy after: 10.0.
        var p = FramePacer(minInterval: 0.25)
        _ = p.onSample(changed: true, now: 0.0, lastSent: -1, heartbeat: 1.0, captured: 0.0, afterHold: false)
        _ = p.onSample(changed: true, now: 0.03, lastSent: 0.0, heartbeat: 1.0, captured: 0.03, afterHold: false)
        let actionFlush = p.noteBoundary(after: 0.05, allowUnchanged: true, pendingCaptured: 0.03)
        let voiceFlush = p.noteBoundary(after: nil, allowUnchanged: false, pendingCaptured: 0.03)
        #expect(!actionFlush && voiceFlush)
        p.clearPending()
        let postAction = p.onSample(changed: false, now: 0.06, lastSent: 0.05, heartbeat: 1.0, captured: 0.06, afterHold: false)
        #expect(postAction == .sendNow)

        var p2 = FramePacer(minInterval: 0.25)
        _ = p2.onSample(changed: true, now: 0.0, lastSent: -1, heartbeat: 1.0, captured: nil, afterHold: false)
        _ = p2.onSample(changed: true, now: 0.03, lastSent: 0.0, heartbeat: 1.0, captured: nil, afterHold: false)
        let nilSatisfied = p2.noteBoundary(after: 10.0, allowUnchanged: true, pendingCaptured: nil)
        #expect(!nilSatisfied)
    }

    @Test func staleQuietSnapshotDoesNotCancelNewerPendingIntentOrRegressTime() async throws {
        // CE4: quietTick snapshot asked at 1.00 is superseded by a newer complete frame at 1.02
        // even when 1.02 was deferred; trailing recapture subsequently delivers fresh shade 220.
        let box = TraceBox()
        var now = 0.0
        var opts = CaptureOptions()
        opts.mode = .app
        opts.targetApp = String(getpid())
        opts.cropToTarget = false
        opts.maxFPS = 4
        opts.heartbeat = 1.0
        let c = ScreenCapturer(options: opts, clock: SessionClock()) { box.append($0) }
        c.updateStreamConfiguration = { _, done in done(nil) }
        defer { c.stop() }
        c.now = { now }
        c.bound = ProcessIdentity.of(getpid())
        c.display = SecureFieldMaskTests.area
        c.fullDisplay = SecureFieldMaskTests.area
        c.secureFields = { _ in .mask([]) }
        var windows: [(x: Double, y: Double, w: Double, h: Double)] = [(-230, 50, 40, 30)]
        // At 1.02 the display poll must see the same geometry as the synthetic windows.
        c.displays = { [SecureFieldMaskTests.area] }
        c.appWindows = { _ in windows }
        var snapCallbacks: [(CVPixelBuffer?) -> Void] = []
        c.snapshot = { _, done in snapCallbacks.append(done) }
        c.setStarDiveSampling(true)
        c.queue.sync {}

        c.queue.sync {
            c.process(try! Self.buffer(fill: Self.grayBGRA(40)), status: .complete, displayTime: nil, captured: 0.00)
        }
        windows = []
        c.queue.sync {
            now = 0.90
            c.process(try! Self.buffer(fill: Self.grayBGRA(100)), status: .complete, displayTime: nil, captured: 0.90)
        }
        c.queue.sync {
            now = 1.00
            c.quietTick()
        }
        try #require(snapCallbacks.count == 1)

        // Newer complete frame arrives at 1.02 -> deferred recapture intent.
        windows = [(-230, 50, 40, 30)]
        c.queue.sync {
            now = 1.02
            c.process(try! Self.buffer(fill: Self.grayBGRA(220)), status: .complete, displayTime: nil, captured: 1.02)
        }
        #expect(c.queue.sync { c.hasPending })

        // Older snapshot (1.00, shade 40) finishes -> dropped, pending intent preserved.
        now = 1.03
        snapCallbacks[0](try Self.buffer(fill: Self.grayBGRA(40)))
        c.queue.sync {}
        #expect(c.queue.sync { c.hasPending })
        #expect(box.frames.count == 1)

        // Boundary flush requests fresh snapshot #2 -> delivers fresh shade 220 without time regression.
        now = 1.05
        c.noteStarDiveBoundary()
        c.queue.sync {}
        try #require(snapCallbacks.count == 2)
        snapCallbacks[1](try Self.buffer(fill: Self.grayBGRA(220)))
        await box.waitForCount(2)
        let last = try #require(box.frames.last)
        #expect(try #require(last.captured) == 1.05)
        let luma = MaskTests.luma(last.jpeg)
        #expect(abs(Int(luma.px[60 * luma.w + 80]) - 220) <= 4)
    }

    @Test func heldStreamDoesNotPollAXAt30HzOnCompleteOrIdleFrames() throws {
        // CE5: while held >= heartbeat at 30 fps, AX checks stay capped at maxFPS (<= 4/s).
        let box = TraceBox()
        var now = 0.0
        let c = Self.makeCapturer(maxFPS: 4, heartbeat: 1.0, stardive: true, clockNow: { now }, box: box)
        defer { c.stop() }
        var verdict: SecureFieldMask.Verdict = .mask([])
        var checks = 0
        c.secureFields = { _ in checks += 1; return verdict }

        let staticPB = try Self.buffer(fill: Self.grayBGRA(120))
        c.queue.sync {
            c.process(staticPB, status: .complete, displayTime: nil, captured: 0.0)
        }
        verdict = .hold(.noBounds)
        let beforeComplete = checks
        c.queue.sync {
            for i in 0..<30 {
                now = 1.0 + Double(i) / 30.0
                c.process(staticPB, status: .complete, displayTime: nil, captured: now)
            }
        }
        let completeChecks = checks - beforeComplete

        let beforeIdle = checks
        c.queue.sync {
            for i in 0..<30 {
                now = 2.0 + Double(i) / 30.0
                c.process(staticPB, status: .idle, displayTime: nil, captured: now)
            }
        }
        let idleChecks = checks - beforeIdle
        #expect(completeChecks <= 4 && completeChecks >= 1)
        #expect(idleChecks <= 4 && idleChecks >= 1)
        #expect(box.frames.count == 1)
    }

    @Test func failedRateIncreaseKeepsOrdinaryStreamFrames() throws {
        var now = 0.0
        let box = TraceBox()
        let c = Self.makeCapturer(stardive: false, clockNow: { now }, box: box)
        defer { c.stop() }
        c.updateStreamConfiguration = { _, done in done(NSError(domain: "test", code: 1)) }
        c.setStarDiveSampling(true)
        c.queue.sync {}
        try c.queue.sync {
            for shade: UInt8 in [40, 220, 40, 220] {
                let pb = try Self.buffer(fill: Self.grayBGRA(shade), stardive: false)
                c.process(pb, status: .complete, displayTime: nil, captured: now)
                now += 0.25
            }
            #expect(box.frames.map(\.width) == [160, 160, 160, 160])
            let aligned = try Self.buffer(fill: Self.grayBGRA(40))
            #expect(c.geometry(of: aligned, displayTime: nil) == nil)
            // A one-shot snapshot has its own configuration, independent of the stream.
            c.process(aligned, status: nil, displayTime: nil, captured: now, fromSnapshot: true)
            #expect(box.frames.last?.width == 256)
        }
    }

    @Test func streamAcceptsBothSizesOnlyUntilConfigurationAck() throws {
        let c = Self.makeCapturer(stardive: false, clockNow: { 1 }, box: TraceBox())
        defer { c.stop() }
        let ordinary = try Self.buffer(fill: Self.grayBGRA(40), stardive: false)
        let aligned = try Self.buffer(fill: Self.grayBGRA(220))
        var ack: ((Error?) -> Void)?
        c.updateStreamConfiguration = { _, done in ack = done }
        c.setStarDiveSampling(true)
        try c.queue.sync {
            #expect(c.geometry(of: ordinary, displayTime: nil) != nil)
            #expect(c.geometry(of: aligned, displayTime: nil) != nil)
            #expect(c.geometry(of: aligned, displayTime: nil, maxEdge: 2048) == nil)
            let done = try #require(ack)
            done(nil)
        }
        c.queue.sync {
            #expect(c.geometry(of: ordinary, displayTime: nil) == nil)
            #expect(c.geometry(of: aligned, displayTime: nil) != nil)
        }
    }

    @Test func failedRateDecreaseCannotFloodOrdinaryCapture() throws {
        var now = 0.0
        let box = TraceBox()
        let c = Self.makeCapturer(stardive: false, clockNow: { now }, box: box)
        defer { c.stop() }
        var rates: [CMTimeScale] = []
        c.updateStreamConfiguration = { cfg, done in
            let fps = cfg.minimumFrameInterval.timescale
            rates.append(fps)
            done(fps == 4 ? NSError(domain: "test", code: 1) : nil)
        }
        c.setStarDiveSampling(true)
        c.queue.sync {}
        c.queue.sync {}
        c.setStarDiveSampling(false)
        c.queue.sync {}
        c.queue.sync {}
        let bright = try Self.buffer(fill: Self.grayBGRA(220), stardive: true)
        let dark = try Self.buffer(fill: Self.grayBGRA(40), stardive: true)
        c.queue.sync {
            for i in 0..<30 {
                now = Double(i) / 30
                c.process(i.isMultiple(of: 2) ? bright : dark, status: .complete, displayTime: nil, captured: now)
            }
            #expect(!c.hasPending)
            #expect((1...4).contains(c.framesEncoded))
            #expect((1...4).contains(box.frames.count))
            #expect(rates == [30, 4, 4])
            var checks = 0
            c.secureFields = { _ in checks += 1; return .hold(.noBounds) }
            for i in 0..<30 {
                now = 2.0 + Double(i) / 30
                c.process(bright, status: .idle, displayTime: nil, captured: now)
            }
            #expect((1...4).contains(checks))
        }
    }

    @Test func streamRateUpdatesSerializeWithAckAndReconcileAfterDisplayMoveAndStop() {
        // CE6a: followDisplay TOCTOU — StarDive toggles ON during retarget then OFF before completion.
        do {
            var now = 0.0
            var opts = CaptureOptions()
            opts.mode = .app
            opts.targetApp = String(getpid())
            opts.cropToTarget = false
            opts.maxFPS = 4
            let c = ScreenCapturer(options: opts, clock: SessionClock()) { _ in }
            defer { c.stop() }
            c.now = { now }
            c.bound = ProcessIdentity.of(getpid())
            let d1 = DisplayMoveTests.first
            let d2 = DisplayMoveTests.second
            c.display = d1
            c.fullDisplay = d1
            c.displays = { [d1, d2] }
            c.appWindows = { _ in [DisplayMoveTests.onSecond] }
            var applied: [CMTime] = []
            c.updateStreamConfiguration = { cfg, done in
                applied.append(cfg.minimumFrameInterval)
                done(nil)
            }
            var retargetDone: ((ScreenCapturer.DisplayMove?) -> Void)?
            c.retarget = { _, _, done in retargetDone = done }

            c.queue.sync {
                now = 1.5
                c.refreshRegionIfDue()
            }
            c.setStarDiveSampling(true)
            let retargetApplied = c.configuration(for: d2, full: d2).minimumFrameInterval
            #expect(retargetApplied == CMTime(value: 1, timescale: 30))
            c.setStarDiveSampling(false)
            c.queue.sync {}
            applied.removeAll()

            // Retarget completes with unknown sampling mode (nil, as in CE6) -> must reconcile to 4 fps.
            retargetDone?(ScreenCapturer.DisplayMove(full: d2, area: d2, filter: nil))
            c.queue.sync {}
            c.queue.sync {}
            #expect(!c.stardiveSampling)
            #expect(applied == [CMTime(value: 1, timescale: 4)])

            // Retarget completes with StarDive active while stardiveSampling == false -> must reconcile to 4 fps.
            applied.removeAll()
            c.appWindows = { _ in [DisplayMoveTests.onFirst] }
            c.queue.sync {
                now = 3.0
                c.refreshRegionIfDue()
            }
            retargetDone?(ScreenCapturer.DisplayMove(full: d1, area: d1, filter: nil, appliedStarDive: true))
            c.queue.sync {}
            c.queue.sync {}
            #expect(applied == [CMTime(value: 1, timescale: 4)])
        }

        // CE6b: real ack serialization, error truthfulness, and stop() race safety.
        do {
            let c = ScreenCapturer(options: CaptureOptions(), clock: SessionClock()) { _ in }
            var pendingUpdates: [(fps: CMTimeScale, done: (Error?) -> Void)] = []
            c.updateStreamConfiguration = { cfg, done in
                pendingUpdates.append((cfg.minimumFrameInterval.timescale, done))
            }

            // Rapid ON -> OFF while first update is still in flight: strictly serialized.
            c.setStarDiveSampling(true)
            c.queue.sync {}
            #expect(pendingUpdates.count == 1 && pendingUpdates[0].fps == 30)

            c.setStarDiveSampling(false)
            c.queue.sync {}
            #expect(pendingUpdates.count == 1)  // must wait for first ack

            // Ack first update -> immediately dispatches reconciled 4 fps update.
            pendingUpdates[0].done(nil)
            c.queue.sync {}
            c.queue.sync {}
            #expect(pendingUpdates.count == 2 && pendingUpdates[1].fps == 4)

            // Ack second update -> settled.
            pendingUpdates[1].done(nil)
            c.queue.sync {}
            c.queue.sync {}
            #expect(pendingUpdates.count == 2)

            // Failed update does not falsely claim applied; toggling while stopped emits nothing.
            c.setStarDiveSampling(true)
            c.queue.sync {}
            #expect(pendingUpdates.count == 3 && pendingUpdates[2].fps == 30)
            c.stop()
            pendingUpdates[2].done(NSError(domain: "test", code: 1))
            c.queue.sync {}
            c.queue.sync {}
            #expect(pendingUpdates.count == 3)
        }
    }

    // MARK: - Post-action quiet / empty-callback / early-heartbeat fallback

    @MainActor
    @Test func realActionFollowedByPreActionFrameAndEmptyCallbacksTakesOneFreshSnapshot() async throws {
        // Real ClientSession.finish and capture timer: frame 1 at 1.60486, click at 1.62739,
        // second frame captured before click (1.620), then empty SC callbacks with trailing == nil.
        var config = SessionConfig()
        config.captureEnabled = false
        config.inputTap = false
        let session = ClientSession(config: config)
        defer { session.close() }
        let box = TraceBox()
        var now = 1.60486
        var snapshotCalls = 0
        let staticPB = try Self.buffer(fill: Self.grayBGRA(120))
        let c = Self.makeCapturer(maxFPS: 4, heartbeat: 1.0, stardive: false, clockNow: { now }, box: box)
        c.actionQuietDelay = 0.01
        c.snapshot = { cfg, done in
            snapshotCalls += 1
            #expect(cfg.width == 256 && cfg.height == 192)
            done(staticPB)
        }
        session.capturer = c
        session.startLive(provider: LiveProviders.qwenDirect)
        session.handle(Envelope(type: EventType.liveState, ts: 0, data: [
            "on": true, "provider": .string(LiveProviders.qwenDirect),
        ]))
        c.queue.sync {
            c.process(staticPB, status: .complete, displayTime: nil, captured: 1.60486)
        }
        #expect(box.frames.count == 1)

        now = 1.80
        let cmd = WireCommand(cmdID: "c1", line: "click 10 10", frameSeq: 1, mode: "background")
        session.inFlight = cmd
        session.finish(cmd, ExecOutcome(ok: true, via: "ax", postedAt: 1.62739))
        c.queue.sync {
            c.process(staticPB, status: .complete, displayTime: nil, captured: 1.620)
        }
        try Self.emptyCallback(c)
        #expect(!c.queue.sync { c.hasPending })

        await box.waitForCount(2)
        let post = try #require(box.frames.last)
        #expect(snapshotCalls == 1)
        #expect(try #require(post.captured) > 1.62739)
        #expect(post.changedRect == [])
        #expect(post.lumaGrid != nil)

        try Self.emptyCallback(c)
        c.queue.sync {}
        #expect(snapshotCalls == 1 && box.frames.count == 2 && !c.queue.sync { c.hasActionFallback })
    }

    @Test(arguments: [1.60486, 1.62739, 1.65])
    func quietSnapshotMustBeCapturedStrictlyAfterTheAction(asked: Double) throws {
        let base = try Self.buffer(fill: Self.grayBGRA(90))
        let box = TraceBox()
        var now = 0.50
        var snaps: [(CVPixelBuffer?) -> Void] = []
        let c = Self.makeCapturer(stardive: true, clockNow: { now }, box: box)
        defer { c.stop() }
        c.actionQuietDelay = 10
        c.snapshot = { _, done in snaps.append(done) }
        c.queue.sync {
            c.process(base, status: .complete, displayTime: nil, captured: now)
            now = asked
            c.quietTick()
        }
        try #require(snaps.count == 1 && c.queue.sync { c.snapshotPending && !c.hasPending })
        let posted = 1.62739
        c.noteStarDiveBoundary(after: posted, allowUnchanged: true)
        try Self.emptyCallback(c)
        c.queue.sync {
            now = 1.80
            c.flushActionBoundary()
            #expect(snaps.count == 1 && c.hasActionFallback && !c.hasPending)
        }
        snaps[0](base)
        c.queue.sync {}
        try #require(box.frames.count == 2)
        #expect(box.frames[1].captured == asked)
        if asked <= posted {
            // Reuse the same clock tick as the delivery of the old heartbeat.
            try #require(snaps.count == 2)
            snaps[1](base)
            c.queue.sync {}
            #expect(box.frames.count == 3)
            #expect(box.frames.last?.captured == 1.80 && box.frames.last?.changedRect == [])
        } else {
            #expect(snaps.count == 1)
        }
        #expect(!c.queue.sync { c.hasActionFallback })
    }

    @Test func lateDeliveryOfAnEarlyHeartbeatKeepsFallbackArmed() throws {
        let base = try Self.buffer(fill: Self.grayBGRA(90))
        let post = try Self.buffer(fill: Self.grayBGRA(190))
        let box = TraceBox()
        var snaps: [(CVPixelBuffer?) -> Void] = []
        var now = 0.50
        let c = Self.makeCapturer(stardive: true, clockNow: { now }, box: box)
        defer { c.stop() }
        c.actionQuietDelay = 10
        c.snapshot = { _, done in snaps.append(done) }
        c.queue.sync {
            c.process(base, status: .complete, displayTime: nil, captured: now)
            now = 1.60486
            c.quietTick()
        }
        try #require(snaps.count == 1)
        c.noteStarDiveBoundary(after: 1.62739, allowUnchanged: true)
        c.queue.sync { now = 1.64 }
        snaps[0](base)
        c.queue.sync {
            #expect(box.frames.count == 2 && box.frames.last?.captured == 1.60486 && c.hasActionFallback)
            now = 1.80
            c.flushActionBoundary()
        }
        try #require(snaps.count == 2)
        snaps[1](post)
        c.queue.sync {}
        #expect(box.frames.count == 3 && box.frames.last?.captured == 1.80)
        #expect(box.frames.last?.changedRect?.isEmpty == false && !c.queue.sync { c.hasActionFallback })
    }

    @Test func postActionSatisfiedByCompleteOrIdleTakesZeroSnapshots() throws {
        let basePB = try Self.buffer(fill: Self.grayBGRA(100))
        for status in [SCFrameStatus.complete, .idle] {
            let box = TraceBox()
            var now = 1.60
            var snapshots = 0
            let c = Self.makeCapturer(stardive: true, clockNow: { now }, box: box)
            c.actionQuietDelay = 10
            c.snapshot = { _, done in snapshots += 1; done(basePB) }
            defer { c.stop() }

            c.queue.sync { c.process(basePB, status: .complete, displayTime: nil, captured: 1.60) }
            c.noteStarDiveBoundary(after: 1.62739, allowUnchanged: true)
            c.queue.sync {
                #expect(c.hasActionFallback)
                now = 1.65
                c.process(basePB, status: status, displayTime: nil, captured: 1.65)
                #expect(!c.hasActionFallback)
                now = 1.80
                c.flushActionBoundary()
            }
            #expect(snapshots == 0 && box.frames.count == 2 && c.framesEncoded == 2)
            #expect(box.frames[1].captured == 1.65)
        }
    }

    @Test func postActionFallbackRespectsOrderingStopDisableDisplayMoveAndPrivacyBoundaries() throws {
        let basePB = try Self.buffer(fill: Self.grayBGRA(60))
        let postPB = try Self.buffer(fill: Self.grayBGRA(200))

        // 1) Ordering: never relaxes after-timestamp; newer complete frame supersedes in-flight action snapshot.
        do {
            let box = TraceBox()
            var snaps: [(CVPixelBuffer?) -> Void] = []
            var now = 1.60
            let c = Self.makeCapturer(stardive: true, clockNow: { now }, box: box)
            c.actionQuietDelay = 10
            c.snapshot = { _, done in snaps.append(done) }
            defer { c.stop() }

            c.queue.sync { c.process(basePB, status: .complete, displayTime: nil, captured: 1.60) }
            c.noteStarDiveBoundary(after: 1.62739, allowUnchanged: true)
            c.queue.sync {
                now = 1.620
                c.flushActionBoundary()
                #expect(snaps.isEmpty)

                now = 1.80
                c.flushActionBoundary()
                #expect(snaps.count == 1)
                now = 1.82
                c.process(postPB, status: .complete, displayTime: nil, captured: 1.82)
            }
            #expect(box.frames.count == 2 && box.frames[1].captured == 1.82)
            // The next action was posted before 1.82, but finished its readback later.
            c.noteStarDiveBoundary(after: 1.79, allowUnchanged: true)
            c.queue.sync { #expect(!c.hasActionFallback) }
            snaps[0](basePB)
            c.queue.sync {}
            #expect(box.frames.count == 2 && box.frames[1].captured == 1.82 && !c.snapshotPending)
        }

        // 2) Stop / disable / streamStopped cancel armed fallback and drop in-flight action snapshot.
        for teardown in ["stop", "disable", "streamStopped"] {
            let box = TraceBox()
            var snaps: [(CVPixelBuffer?) -> Void] = []
            var now = 1.60
            let c = Self.makeCapturer(stardive: true, clockNow: { now }, box: box)
            c.actionQuietDelay = 10
            c.snapshot = { _, done in snaps.append(done) }
            defer { c.stop() }

            c.queue.sync { c.process(basePB, status: .complete, displayTime: nil, captured: 1.60) }
            c.noteStarDiveBoundary(after: 1.62739, allowUnchanged: true)
            c.queue.sync {
                now = 1.80
                c.flushActionBoundary()
                #expect(snaps.count == 1)
            }
            switch teardown {
            case "stop": c.stop()
            case "disable": c.setStarDiveSampling(false)
            default: c.streamStopped(NSError(domain: "SCStreamErrorDomain", code: -3815))
            }
            c.queue.sync {}
            #expect(!c.queue.sync { c.hasActionFallback })
            snaps[0](postPB)
            c.queue.sync {}
            #expect(box.frames.count == 1)
        }

        // 3) Display move cancels armed fallback and drops in-flight old-display action snapshot.
        do {
            let box = TraceBox()
            var snaps: [(CVPixelBuffer?) -> Void] = []
            var now = 0.0
            var opts = CaptureOptions()
            opts.mode = .app
            opts.targetApp = String(getpid())
            opts.cropToTarget = false
            opts.maxFPS = 4
            let c = ScreenCapturer(options: opts, clock: SessionClock()) { box.append($0) }
            c.updateStreamConfiguration = { _, done in done(nil) }
            defer { c.stop() }
            c.now = { now }
            c.bound = ProcessIdentity.of(getpid())
            c.display = DisplayMoveTests.first
            c.fullDisplay = DisplayMoveTests.first
            c.secureFields = { _ in .mask([]) }
            var windows = [DisplayMoveTests.onFirst]
            c.appWindows = { _ in windows }
            c.displays = { [DisplayMoveTests.first, DisplayMoveTests.second] }
            c.retarget = { _, _, _ in }
            c.actionQuietDelay = 10
            c.snapshot = { _, done in snaps.append(done) }
            c.setStarDiveSampling(true)
            c.queue.sync { c.process(basePB, status: .complete, displayTime: nil, captured: 0.0) }
            c.noteStarDiveBoundary(after: 0.10, allowUnchanged: true)
            c.queue.sync {
                now = 0.20
                c.flushActionBoundary()
                #expect(snaps.count == 1)
                windows = [DisplayMoveTests.onSecond]
                now = 1.20
                c.refreshRegionIfDue()
                #expect(!c.hasActionFallback)
            }
            snaps[0](postPB)
            c.queue.sync {}
            #expect(box.frames.count == 1)
        }

        // 4) Privacy: password mask redacts fresh post-action snapshot; hold blocks emission and cancels fallback.
        do {
            let box = TraceBox()
            var now = 1.60
            var verdict: SecureFieldMask.Verdict = .mask([])
            let c = Self.makeCapturer(stardive: true, clockNow: { now }, box: box)
            c.actionQuietDelay = 10
            c.secureFields = { _ in verdict }
            c.snapshot = { _, done in done(postPB) }
            defer { c.stop() }

            c.queue.sync { c.process(basePB, status: .complete, displayTime: nil, captured: 1.60) }
            verdict = .mask([SecureFieldMaskTests.field])
            c.noteStarDiveBoundary(after: 1.62739, allowUnchanged: true)
            c.queue.sync {
                now = 1.80
                c.flushActionBoundary()
            }
            c.queue.sync {}
            #expect(box.frames.count == 2)
            #expect(MaskTests.luma(try #require(box.frames.last?.jpeg)).px[32 * 256 + 96] < 10)

            verdict = .hold(.noBounds)
            c.noteStarDiveBoundary(after: 1.90, allowUnchanged: true)
            c.queue.sync {
                now = 2.05
                c.flushActionBoundary()
            }
            c.queue.sync {}
            #expect(box.frames.count == 2 && !c.queue.sync { c.hasActionFallback })

            var askedWhileHeld = 0
            c.snapshot = { _, done in askedWhileHeld += 1; done(postPB) }
            c.noteStarDiveBoundary(after: 2.10, allowUnchanged: true)
            c.queue.sync {
                now = 2.15
                c.process(postPB, status: .complete, displayTime: nil, captured: 2.15)
                #expect(!c.hasActionFallback)
                now = 2.30
                c.flushActionBoundary()
            }
            #expect(askedWhileHeld == 0 && box.frames.count == 2)
        }
    }

    @Test func untimedFrameDoesNotProveFreshnessOrLetAnOldSnapshotOverwriteIt() throws {
        let base = try Self.buffer(fill: Self.grayBGRA(55))
        let updated = try Self.buffer(fill: Self.grayBGRA(215))
        let box = TraceBox()
        var now = 1.60
        var finish: ((CVPixelBuffer?) -> Void)?
        let c = Self.makeCapturer(stardive: true, clockNow: { now }, box: box)
        defer { c.stop() }
        c.actionQuietDelay = 10
        c.snapshot = { _, done in finish = done }
        c.queue.sync { c.process(base, status: .complete, displayTime: nil, captured: now) }
        c.noteStarDiveBoundary(after: 1.63, allowUnchanged: true)
        c.queue.sync {
            now = 1.80
            c.flushActionBoundary()
            now = 1.86
            c.process(updated, status: .complete, displayTime: nil, captured: nil)
        }
        try #require(box.frames.count == 2 && box.frames.last?.captured == nil)
        // A late stream callback cannot erase the untimed frame's veto either.
        c.queue.sync {
            now = 2.15
            c.process(base, status: .complete, displayTime: nil, captured: 1.62)
            #expect(box.frames.count == 2)
        }
        let complete = try #require(finish)
        complete(base)
        c.queue.sync {
            #expect(box.frames.count == 2)
            #expect(c.pacer.hasActionBoundary)
            now = 2.18
            c.process(updated, status: .idle, displayTime: nil, captured: now)
        }
        #expect(box.frames.last?.captured == 2.18)
    }

    @Test func preActionCallbackCannotSupersedeTheNewerFallback() throws {
        let base = try Self.buffer(fill: Self.grayBGRA(75))
        let box = TraceBox()
        var now = 1.60
        var respond: ((CVPixelBuffer?) -> Void)?
        let c = Self.makeCapturer(stardive: true, clockNow: { now }, box: box)
        defer { c.stop() }
        c.actionQuietDelay = 10
        c.snapshot = { _, done in respond = done }
        c.queue.sync { c.process(base, status: .complete, displayTime: nil, captured: now) }
        c.noteStarDiveBoundary(after: 1.63, allowUnchanged: true)
        c.queue.sync {
            now = 1.80
            c.flushActionBoundary()
            // Delayed stream callback was captured before this action.
            c.process(base, status: .complete, displayTime: nil, captured: 1.62)
        }
        let finish = try #require(respond)
        finish(base)
        c.queue.sync {}
        #expect(box.frames.count == 2)
        #expect(box.frames.last?.captured == 1.80)
        // A delayed stream frame must not roll back the newer delivered snapshot either.
        let prior = try Self.buffer(fill: Self.grayBGRA(210))
        c.queue.sync {
            now = 2.10
            c.process(prior, status: .complete, displayTime: nil, captured: 1.74)
        }
        #expect(box.frames.count == 2)
    }

    @Test func pendingFlashIsNotProofOfAPostActionFrame() throws {
        let base = try Self.buffer(fill: Self.grayBGRA(55))
        let flash = try Self.buffer(fill: Self.grayBGRA(155))
        let box = TraceBox()
        var now = 1.60
        let c = Self.makeCapturer(stardive: true, clockNow: { now }, box: box)
        defer { c.stop() }
        c.actionQuietDelay = 10
        c.snapshot = { _, done in done(base) }
        c.queue.sync {
            c.process(base, status: .complete, displayTime: nil, captured: now)
            now = 1.68
            c.process(flash, status: .complete, displayTime: nil, captured: now)
            #expect(c.hasPending)
            c.noteStarDiveBoundary(after: 1.63, allowUnchanged: true)
        }
        c.queue.sync {}
        c.queue.sync {}
        #expect(box.frames.count == 2)
        #expect(box.frames.last?.captured == 1.68)
        #expect(box.frames.last?.changedRect == [])
        #expect(!c.queue.sync { c.hasActionFallback })
    }

    @MainActor
    @Test(arguments: ["stale_target", "stale_context"])
    func zeroDeliveryRefusalArmsFreshSnapshotEvenOnStaticScreen(errorCode: String) async throws {
        var config = SessionConfig()
        config.captureEnabled = false
        config.inputTap = false
        let session = ClientSession(config: config)
        defer { session.close() }
        let box = TraceBox()
        var now = 0.0
        var snapshotCalls = 0
        let staticPB = try Self.buffer(fill: Self.grayBGRA(130))
        let c = Self.makeCapturer(maxFPS: 4, heartbeat: 10.0, stardive: false, clockNow: { now }, box: box)
        c.actionQuietDelay = 0.01
        c.snapshot = { _, done in
            snapshotCalls += 1
            done(staticPB)
        }
        session.capturer = c
        session.startLive(provider: LiveProviders.qwenDirect)
        session.handle(Envelope(type: EventType.liveState, ts: 0, data: [
            "on": true, "provider": .string(LiveProviders.qwenDirect),
        ]))
        c.queue.sync {
            c.process(staticPB, status: .complete, displayTime: nil, captured: 0.0)
        }
        #expect(box.frames.count == 1)

        let refusedAt = session.clock.now()
        now = refusedAt + 0.05
        let cmd = WireCommand(cmdID: "refused", line: "click 10 10", frameSeq: 1, mode: "drive")
        session.inFlight = cmd
        session.finish(cmd, ExecOutcome(ok: false, error: errorCode, via: "none"))

        await box.waitForCount(2)
        let fresh = try #require(box.frames.last)
        #expect(snapshotCalls == 1)
        #expect(try #require(fresh.captured) > refusedAt)
        #expect(fresh.changedRect == [])
        #expect(!c.queue.sync { c.hasActionFallback })
    }

    @MainActor
    @Test func pausedTypedDirectReviewActionTriggersPostActionSnapshotOutsideStarDiveSampling() async throws {
        var config = SessionConfig()
        config.captureEnabled = false
        config.inputTap = false
        let session = ClientSession(config: config)
        defer { session.close() }
        let box = TraceBox()
        var now = 0.20
        var snapshotCalls = 0
        let staticPB = try Self.buffer(fill: Self.grayBGRA(110), stardive: false)
        let c = Self.makeCapturer(maxFPS: 4, heartbeat: 10.0, stardive: false, clockNow: { now }, box: box)
        c.actionQuietDelay = 0.01
        c.snapshot = { _, done in
            snapshotCalls += 1
            done(staticPB)
        }
        session.capturer = c
        #expect(!c.stardiveSampling)
        c.queue.sync {
            c.process(staticPB, status: .complete, displayTime: nil, captured: 0.20)
        }
        #expect(box.frames.count == 1)

        now = 0.45
        let cmd = WireCommand(cmdID: "typed-1", line: "click 10 10", frameSeq: 1, mode: "drive", epoch: 1)
        session.inFlight = cmd
        session.finish(cmd, ExecOutcome(ok: true, via: "ax", postedAt: 0.30))

        await box.waitForCount(2)
        let post = try #require(box.frames.last)
        #expect(snapshotCalls == 1)
        #expect(try #require(post.captured) > 0.30)
        #expect(post.changedRect == [])
        #expect(!c.queue.sync { c.hasActionFallback })
    }

    @MainActor
    @Test func pausedTypedTakeoverAfterObservedEpochTriggersFreshSnapshotOnStaticScreen() async throws {
        var config = SessionConfig()
        config.mode = .drive
        config.recordInputOnly = true
        config.captureEnabled = false
        config.inputTap = false
        let session = ClientSession(config: config)
        defer { session.close() }
        let box = TraceBox()
        var now = 0.0
        var snapshotCalls = 0
        let staticPB = try Self.buffer(fill: Self.grayBGRA(140), stardive: false)
        let c = Self.makeCapturer(maxFPS: 4, heartbeat: 10.0, stardive: false, clockNow: { now }, box: box)
        c.actionQuietDelay = 0.01
        c.snapshot = { _, done in
            snapshotCalls += 1
            done(staticPB)
        }
        session.capturer = c
        #expect(!c.stardiveSampling)
        c.queue.sync {
            c.process(staticPB, status: .complete, displayTime: nil, captured: 0.0)
        }
        #expect(box.frames.count == 1)

        // Observe epoch 1 via a paused typed direct-review command, then interrupt while working.
        session.handle(Envelope(type: EventType.labelUpdated, ts: 0, data: ["label": "Working"]))
        session.handle(Envelope(type: EventType.commands, ts: 0.1, data: [
            "epoch": 1,
            "cmds": [["cmd_id": "typed-wait", "line": "wait 2000", "mode": "drive"]]
        ]))
        let beforeInterrupt = session.clock.now()
        now = beforeInterrupt + 0.05
        session.userInput(.interrupt)

        await box.waitForCount(2)
        let post = try #require(box.frames.last)
        #expect(snapshotCalls == 1)
        #expect(try #require(post.captured) > beforeInterrupt)
        #expect(post.changedRect == [])
        #expect(!c.queue.sync { c.hasActionFallback })
    }

    // MARK: - Native ROI capture (frame.inspect.region)

    @Test func resolveROISubrectComputesPixelAlignedBoundsAndClampsInsideSharedSurface() throws {
        // MacBook Pro 3K Retina: 1512x982pt @2x = 3024x1964px, positioned on a secondary origin.
        let retina = DisplayGeometry(id: 1, x: 100, y: 50, widthPt: 1512, heightPt: 982, scale: 2)
        let roi = try #require(ScreenCapturer.resolveROISubrect(area: retina, normRegion: [120, 380, 330, 326]))
        // Sub-area stays strictly inside `retina` and aligns to physical pixel boundaries.
        #expect(roi.subArea.id == retina.id)
        #expect(roi.subArea.scale == retina.scale)
        #expect(roi.subArea.x >= retina.x && roi.subArea.y >= retina.y)
        #expect(roi.subArea.x + roi.subArea.widthPt <= retina.x + retina.widthPt + 0.001)
        #expect(roi.subArea.y + roi.subArea.heightPt <= retina.y + retina.heightPt + 0.001)
        #expect(roi.cropRegion.count == 4)
        #expect(abs(roi.cropRegion[0] - 120.0) <= 1.0)
        #expect(abs(roi.cropRegion[1] - 380.0) <= 1.0)
        #expect(abs(roi.cropRegion[2] - 330.0) <= 1.5)
        #expect(abs(roi.cropRegion[3] - 326.0) <= 1.5)

        // Corner/overshoot clamping never widens beyond the shared surface and enforces min size.
        let corner = try #require(ScreenCapturer.resolveROISubrect(area: retina, normRegion: [995, 995, 50, 50]))
        #expect(corner.subArea.x >= retina.x)
        #expect(corner.subArea.y >= retina.y)
        #expect(corner.subArea.x + corner.subArea.widthPt <= retina.x + retina.widthPt + 0.001)
        #expect(corner.subArea.y + corner.subArea.heightPt <= retina.y + retina.heightPt + 0.001)
        #expect(corner.subArea.widthPt * corner.subArea.scale >= 32)
        #expect(corner.subArea.heightPt * corner.subArea.scale >= 32)
        #expect(corner.cropRegion[0] + corner.cropRegion[2] <= 1000.001)
        #expect(corner.cropRegion[1] + corner.cropRegion[3] <= 1000.001)

        // Invalid shapes are rejected cleanly.
        #expect(ScreenCapturer.resolveROISubrect(area: retina, normRegion: [100, 100, 0, 100]) == nil)
        #expect(ScreenCapturer.resolveROISubrect(area: retina, normRegion: [100, 100, 200]) == nil)
        #expect(ScreenCapturer.resolveROISubrect(area: retina, normRegion: [-1, 0, 100, 100]) == nil)
    }

    @Test func resolveROIPixelBoundsBiasesInsideContainingWindowWithoutShrinkingOrDroppingFocus() throws {
        // 1470x956pt @2x = 2940x1912px Retina display.
        let retina = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1470, heightPt: 956, scale: 2)
        // Compact utility window (232x322pt = 464x644px at top-left x=410pt, y=140pt -> px [820..1284, 280..924]).
        let compactWin = (x: 410.0, y: 140.0, w: 232.0, h: 322.0)

        // Click near bottom-right of compact window: norm center (~415, 450) -> px (1220, 860).
        // Raw 342x342 norm region [244, 279, 342, 342] -> px [717..1723, 533..1188]:
        // without window clamping, top display bar (y=280..533) is clipped off while y=924..1188 wastes wallpaper.
        let clamped = try #require(
            ScreenCapturer.resolveROIPixelBounds(
                fullWidth: 2940,
                fullHeight: 1912,
                area: retina,
                normRegion: [244, 279, 342, 342],
                windowBounds: [compactWin]
            )
        )
        let r = clamped.pixelRect
        // Keeps exact ROI size (never shrinks) and pulls the entire compact window (including top display bar y=280) inside.
        #expect(abs(r.width - 1006) <= 1.0)
        #expect(abs(r.height - 655) <= 1.0)
        #expect(r.minY <= 281.0 && r.maxY >= 924.0)
        #expect(r.minX <= 820.0 && r.maxX >= 1284.0)
        // Original click center (1220, 860) remains comfortably inside the clamped ROI.
        #expect(r.contains(CGPoint(x: 1220, y: 860)))
        // Authoritative cropRegion matches the actual shifted pixelRect exactly.
        #expect(abs(clamped.cropRegion[1] - (r.minY / 1912.0) * 1000.0) < 0.01)
        #expect(abs(clamped.cropRegion[3] - (r.height / 1912.0) * 1000.0) < 0.01)

        // Full-screen maximized window: ROI already strictly inside -> zero shift.
        let fullWin = (x: 0.0, y: 0.0, w: 1470.0, h: 956.0)
        let raw = try #require(
            ScreenCapturer.resolveROIPixelBounds(
                fullWidth: 2940, fullHeight: 1912, area: retina, normRegion: [244, 279, 342, 342]
            )
        )
        let insideFull = try #require(
            ScreenCapturer.resolveROIPixelBounds(
                fullWidth: 2940, fullHeight: 1912, area: retina, normRegion: [244, 279, 342, 342],
                windowBounds: [fullWin]
            )
        )
        #expect(insideFull.pixelRect == raw.pixelRect)

        // Click outside any frontmost window (e.g. desktop wallpaper/Dock) -> zero shift.
        let outsideWin = (x: 10.0, y: 10.0, w: 100.0, h: 100.0)
        let unshifted = try #require(
            ScreenCapturer.resolveROIPixelBounds(
                fullWidth: 2940, fullHeight: 1912, area: retina, normRegion: [244, 279, 342, 342],
                windowBounds: [outsideWin]
            )
        )
        #expect(unshifted.pixelRect == raw.pixelRect)
    }

    @Test func nativeROISnapshotClampsToFrontmostCompactWindowAndReportsAuthoritativeCropRegion() async throws {
        let box = TraceBox()
        let retina = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1470, heightPt: 956, scale: 2)
        var opts = CaptureOptions()
        opts.maxFPS = 4
        opts.heartbeat = 10.0
        opts.maxEdge = 1280
        let c = ScreenCapturer(options: opts, clock: SessionClock()) { box.append($0) }
        c.updateStreamConfiguration = { _, done in done(nil) }
        c.display = retina
        c.fullDisplay = retina
        c.secureFields = { _ in .mask([]) }
        c.onScreenWindows = { [] }
        c.frontmostAppPID = { 4242 }
        // Compact window positioned in top-left quadrant: x=100..332pt, y=50..372pt -> px [200..664, 100..744].
        c.appWindows = { pid in pid == 4242 ? [(x: 100.0, y: 50.0, w: 232.0, h: 322.0)] : [] }
        c.snapshot = { cfg, done in
            let pb = try? Self.makeQuadrantPB(width: cfg.width, height: cfg.height)
            done(pb)
        }
        c.setStarDiveSampling(true)
        c.queue.sync {}
        defer { c.stop() }

        // Request ROI centered near bottom of compact window (px y=700 -> norm y=366; raw ROI [10, 195, 342, 342] -> y=373..1027).
        // Window-aware clamp must shift ROI upward so y=100..744 is fully framed (top-left quadrant luma ~230).
        c.requestInspectSnapshot(maxEdge: 2048, region: [10, 195, 342, 342])
        await box.waitForCount(1)
        let frame = try #require(box.frames.first)
        let crop = try #require(frame.cropRegion)
        // Shifted upward well above raw y=195 (window top y=100px = norm 52.3).
        #expect(crop[1] <= 55.0)
        #expect(crop[1] + crop[3] >= 389.0)
        let luma = MaskTests.luma(frame.jpeg)
        #expect(luma.px[(luma.h / 2) * luma.w + (luma.w / 2)] > 215)
    }

    @Test func resolveROIPixelBoundsFunnelL1SnapsDeterministicallyToCompactWindowFromAnyClickPoint() throws {
        // 1470x956pt @2x = 2940x1912px Retina display.
        let retina = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1470, heightPt: 956, scale: 2)
        // Compact portrait window (230x408pt = 460x816px) floating IN FRONT OF a maximized background window.
        let compactWin = ScreenCapturer.VisibleWindow(pid: 5042, x: 551, y: 137, w: 230, h: 408)
        let bgMaximized = ScreenCapturer.VisibleWindow(pid: 9999, x: 0, y: 37, w: 1470, h: 853)
        let zOrder = [compactWin, bgMaximized]

        // Click #1 near top of compact window (norm center ~450, 200 -> 500x500 funnel L1 request).
        let fromTop = try #require(
            ScreenCapturer.resolveROIPixelBounds(
                fullWidth: 2940, fullHeight: 1912, area: retina,
                normRegion: [200, 0, 500, 500],
                visibleWindows: zOrder, preferredPID: 9999
            )
        )
        // Click #2 near bottom of compact window (norm center ~450, 520 -> 500x500 funnel L1 request).
        let fromBottom = try #require(
            ScreenCapturer.resolveROIPixelBounds(
                fullWidth: 2940, fullHeight: 1912, area: retina,
                normRegion: [200, 270, 500, 500],
                visibleWindows: zOrder, preferredPID: 9999
            )
        )

        // Deterministic coordinate stability: any click inside the same compact window produces the EXACT same ROI box!
        #expect(fromTop.pixelRect == fromBottom.pixelRect)
        #expect(fromTop.cropRegion == fromBottom.cropRegion)
        let r = fromTop.pixelRect
        // Entire window (x: 1102..1562, y: 274..1090) enclosed with uniform padding — zero top/bottom clipping!
        #expect(r.minX <= 1102 - 12 && r.maxX >= 1562 + 12)
        #expect(r.minY <= 274 - 12 && r.maxY >= 1090 + 12)
        // Height hugs the complete padded window (~848px); width matches display aspect ratio (~1.54:1 -> ~1304px)
        // so DashScope Realtime landscape video streams never center-crop/pillarbox a portrait window!
        #expect(abs(r.height - 848) <= 4.0)
        let screenAR = 2940.0 / 1912.0
        #expect(abs((r.width / r.height) - screenAR) < 0.02)
        #expect(r.width > r.height)
    }

    @Test func resolveROIPixelBoundsFunnelL1FramesMediumWindowAndKeepsLocalRegionOnMaximizedWindow() throws {
        let retina = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1470, heightPt: 956, scale: 2)
        // Medium window (Settings-sized: 723x625pt = 1446x1250px, ~32% screen area < 72%).
        let mediumWin = ScreenCapturer.VisibleWindow(pid: 8193, x: 350, y: 120, w: 723, h: 625)
        let mediumRes = try #require(
            ScreenCapturer.resolveROIPixelBounds(
                fullWidth: 2940, fullHeight: 1912, area: retina,
                normRegion: [220, 180, 500, 500],
                visibleWindows: [mediumWin]
            )
        )
        // Complete medium window (x: 700..2146, y: 240..1490) enclosed with padding.
        #expect(mediumRes.pixelRect.minX <= 700 - 12 && mediumRes.pixelRect.maxX >= 2146 + 12)
        #expect(mediumRes.pixelRect.minY <= 240 - 12 && mediumRes.pixelRect.maxY >= 1490 + 12)

        // Maximized window (1470x853pt = 2940x1706px, ~89% screen area >= 72%): must NOT snap to full screen!
        let maxWin = ScreenCapturer.VisibleWindow(pid: 5033, x: 0, y: 37, w: 1470, h: 853)
        let maxRes = try #require(
            ScreenCapturer.resolveROIPixelBounds(
                fullWidth: 2940, fullHeight: 1912, area: retina,
                normRegion: [250, 250, 500, 500],
                visibleWindows: [maxWin]
            )
        )
        #expect(abs(maxRes.pixelRect.width - 1470) <= 2.0)
        #expect(abs(maxRes.pixelRect.height - 956) <= 2.0)
    }

    @Test(arguments: [449, 450])
    func normalizedWindowSnapThresholdSurvivesPixelRounding(height: Int) throws {
        let area = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1280, heightPt: 800, scale: 1)
        let region = [250, 275, 500, height]
        let local = try #require(ScreenCapturer.resolveROIPixelBounds(
            fullWidth: 1280, fullHeight: 800, area: area, normRegion: region
        ))
        let rect = try #require(ScreenCapturer.resolveROIPixelBounds(
            fullWidth: 1280, fullHeight: 800, area: area, normRegion: region,
            windowBounds: [(x: 540, y: 280, w: 200, h: 240)]
        )).pixelRect
        if height == 449 {
            #expect(rect.size == local.pixelRect.size)
        } else {
            #expect(rect.width > local.pixelRect.width && rect.height > local.pixelRect.height)
        }
    }

    @Test func resolveROIPixelBoundsFunnelL2SubRegionNeverReExpandsToFullWindow() throws {
        let retina = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1470, heightPt: 956, scale: 2)
        let mediumWin = ScreenCapturer.VisibleWindow(pid: 8193, x: 350, y: 120, w: 723, h: 625)
        // L1 -> L2 deep sub-region inside Settings (220x240 norm = 647x459px, < 45% screen).
        let l2 = try #require(
            ScreenCapturer.resolveROIPixelBounds(
                fullWidth: 2940, fullHeight: 1912, area: retina,
                normRegion: [360, 260, 220, 240],
                visibleWindows: [mediumWin]
            )
        )
        #expect(abs(l2.pixelRect.width - 647) <= 2.0)
        #expect(abs(l2.pixelRect.height - 459) <= 2.0)

        // L1 -> L2 deep sub-region on bottom row of compact window (160x155 norm = 471x297px).
        let compactWin = ScreenCapturer.VisibleWindow(pid: 5042, x: 551, y: 137, w: 230, h: 408)
        let l2Compact = try #require(
            ScreenCapturer.resolveROIPixelBounds(
                fullWidth: 2940, fullHeight: 1912, area: retina,
                normRegion: [370, 410, 160, 155],
                visibleWindows: [compactWin]
            )
        )
        #expect(abs(l2Compact.pixelRect.height - 297) <= 2.0)
    }

    @Test func resolveROIPixelBoundsFunnelL1EdgeRescueRespectsPreferredCompactWindowOnly() throws {
        let retina = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1470, heightPt: 956, scale: 2)
        let compactWin = ScreenCapturer.VisibleWindow(pid: 5042, x: 551, y: 137, w: 230, h: 408)
        let bgMaximized = ScreenCapturer.VisibleWindow(pid: 9999, x: 0, y: 37, w: 1470, h: 853)
        // Rough click 20pt left of compact window's edge (x=531pt -> norm 361; y=340pt -> norm 356 -> region [111, 106, 500, 500]).
        let rescued = try #require(
            ScreenCapturer.resolveROIPixelBounds(
                fullWidth: 2940, fullHeight: 1912, area: retina,
                normRegion: [111, 106, 500, 500],
                visibleWindows: [compactWin, bgMaximized],
                preferredPID: 5042
            )
        )
        // Compact window was preferred (frontmost/opened) -> edge-miss rescued to screen-aspect complete compact window (~1304x848).
        #expect(abs(rescued.pixelRect.height - 848) <= 4.0)
        #expect(rescued.pixelRect.width < 1400 && rescued.pixelRect.width > rescued.pixelRect.height)
        #expect(rescued.pixelRect.minX <= 1102 - 12 && rescued.pixelRect.maxX >= 1562 + 12)
        #expect(rescued.pixelRect.minY <= 274 - 12 && rescued.pixelRect.maxY >= 1090 + 12)

        // When the background maximized app IS frontmost (preferredPID == 9999), do NOT hijack click onto inactive compact window.
        let notHijacked = try #require(
            ScreenCapturer.resolveROIPixelBounds(
                fullWidth: 2940, fullHeight: 1912, area: retina,
                normRegion: [111, 106, 500, 500],
                visibleWindows: [compactWin, bgMaximized],
                preferredPID: 9999
            )
        )
        #expect(abs(notHijacked.pixelRect.width - 1470) <= 2.0)
        #expect(abs(notHijacked.pixelRect.height - 956) <= 2.0)
    }

    @Test func nativeROISnapshotUsesOnScreenZOrderWindowsWhenTargetWindowIsNotFrontmost() async throws {
        let box = TraceBox()
        let retina = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1470, heightPt: 956, scale: 2)
        var opts = CaptureOptions()
        opts.maxFPS = 4
        opts.heartbeat = 10.0
        opts.maxEdge = 1280
        let c = ScreenCapturer(options: opts, clock: SessionClock()) { box.append($0) }
        c.updateStreamConfiguration = { _, done in done(nil) }
        c.display = retina
        c.fullDisplay = retina
        c.secureFields = { _ in .mask([]) }
        // Frontmost app is a background maximized app (PID 9999), NOT the visible compact window (PID 5042).
        c.frontmostAppPID = { 9999 }
        // Compact window at x=300..530pt (norm 204..360), y=50..458pt (norm 52..479); request [32, 116, 500, 500] centers at (282, 366).
        c.onScreenWindows = {
            [
                ScreenCapturer.VisibleWindow(pid: 5042, x: 300, y: 50, w: 230, h: 408),
                ScreenCapturer.VisibleWindow(pid: 9999, x: 0, y: 37, w: 1470, h: 853),
            ]
        }
        c.snapshot = { cfg, done in
            let pb = try? Self.makeQuadrantPB(width: cfg.width, height: cfg.height)
            done(pb)
        }
        c.setStarDiveSampling(true)
        c.queue.sync {}
        defer { c.stop() }

        c.requestInspectSnapshot(maxEdge: 2048, region: [32, 116, 500, 500])
        await box.waitForCount(1)
        let frame = try #require(box.frames.first)
        let crop = try #require(frame.cropRegion)
        // Snapped to the complete compact window (x: 600..1060px, y: 100..916px) in screen-matched landscape aspect (~1304x848)!
        #expect(abs(Double(frame.height) - 848.0) <= 4.0)
        #expect(abs((Double(frame.width) / Double(frame.height)) - (2940.0 / 1912.0)) < 0.02)
        #expect(crop[0] <= (600.0 - 12.0) / 2940.0 * 1000.0 + 0.5)
        #expect(crop[0] + crop[2] >= (1060.0 + 12.0) / 2940.0 * 1000.0 - 0.5)
        #expect(crop[1] <= (100.0 - 12.0) / 1912.0 * 1000.0 + 0.5)
        #expect(crop[1] + crop[3] >= (916.0 + 12.0) / 1912.0 * 1000.0 - 0.5)
    }

    @Test func nativeROISnapshotCapturesSourceRectPreservesSurfaceBaselineAndHonorsSecureFields() async throws {
        let box = TraceBox()
        var now = 1.0
        let retina = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1512, heightPt: 982, scale: 2)
        var opts = CaptureOptions()
        opts.maxFPS = 4
        opts.heartbeat = 10.0
        opts.maxEdge = 1280
        opts.emitTileGrid = true
        let c = ScreenCapturer(options: opts, clock: SessionClock()) { box.append($0) }
        c.updateStreamConfiguration = { _, done in done(nil) }
        c.display = retina
        c.fullDisplay = retina
        c.secureFields = { _ in .mask([]) }
        c.onScreenWindows = { [] }
        c.appWindows = { _ in [] }
        c.setStarDiveSampling(true)
        c.queue.sync {}
        c.now = { now }
        defer { c.stop() }

        // Establish a full-screen cruise baseline first.
        let (cw, ch) = Mapping.alignedFrameSize(widthPt: retina.widthPt, heightPt: retina.heightPt, scale: retina.scale)
        let cruisePB = try Self.makeSolidPB(width: cw, height: ch, gray: 180)
        c.queue.sync {
            c.process(cruisePB, status: .complete, displayTime: nil, captured: now)
        }
        #expect(box.frames.count == 1)
        let baselineLastSent = c.queue.sync { c.lastSent }

        var capturedCfg: SCStreamConfiguration?
        c.snapshot = { cfg, done in
            capturedCfg = cfg
            let pb = try? Self.makeQuadrantPB(width: cfg.width, height: cfg.height)
            done(pb)
        }

        // 1) Request native 1:1 ROI sub-region in Top-Left quadrant ([50, 50, 330, 326] inside 3024x1964).
        now = 1.4
        c.requestInspectSnapshot(maxEdge: 2048, region: [50, 50, 330, 326])
        await box.waitForCount(2)

        let cfg = try #require(capturedCfg)
        // Captures full shared surface at native physical resolution (immune to sourceRect scaling/offset quirks),
        // then crops exact physical pixels on GPU.
        #expect(cfg.width == 3024 && cfg.height == 1964)
        #expect(cfg.sourceRect == .zero)
        #expect(cfg.scalesToFit == true && cfg.preservesAspectRatio == false)
        if #available(macOS 14.0, *) {
            #expect(cfg.captureResolution == .best)
        }
        #expect(cfg.showsCursor == false)

        let tlFrame = try #require(box.frames.last)
        #expect(tlFrame.width >= 995 && tlFrame.width <= 1002)
        #expect(tlFrame.height >= 638 && tlFrame.height <= 646)
        #expect(tlFrame.display == retina)
        #expect(tlFrame.cropped == false)
        #expect(tlFrame.tileGrid == nil)
        let tlCrop = try #require(tlFrame.cropRegion)
        #expect(tlFrame.meta.crop_region == tlCrop)
        #expect(abs(tlCrop[0] - 50.0) <= 1.0 && abs(tlCrop[1] - 50.0) <= 1.0)
        // Top-Left quadrant was painted luma ~230 (proves zero Y-flip and zero coordinate drift).
        let tlLuma = MaskTests.luma(tlFrame.jpeg)
        #expect(tlLuma.px[(tlLuma.h / 2) * tlLuma.w + (tlLuma.w / 2)] > 215)
        // ROI snapshot must NOT disturb full-screen pacing / causal baseline.
        #expect(c.queue.sync { c.lastSent } == baselineLastSent)

        // 2) Request Bottom-Right quadrant ([600, 600, 300, 300]) -> must decode Bottom-Right luma (~40).
        now = 1.5
        c.requestInspectSnapshot(maxEdge: 2048, region: [600, 600, 300, 300])
        await box.waitForCount(3)
        let brFrame = try #require(box.frames.last)
        let brLuma = MaskTests.luma(brFrame.jpeg)
        #expect(brLuma.px[(brLuma.h / 2) * brLuma.w + (brLuma.w / 2)] < 55)

        // 3) SecureFieldMask.hold must drop the ROI snapshot completely (zero leaked pixels).
        c.secureFields = { _ in .hold(.noBounds) }
        now = 1.6
        c.requestInspectSnapshot(maxEdge: 2048, region: [50, 50, 330, 326])
        c.queue.sync {}
        try await Task.sleep(for: .milliseconds(50))
        #expect(box.frames.count == 3)

        // 4) SecureFieldMask.mask must black out secure field boxes inside the cropped sub-rect.
        c.queue.sync { c.lastHold = nil }
        let subOriginX = (tlCrop[0] / 1000.0) * retina.widthPt
        let subOriginY = (tlCrop[1] / 1000.0) * retina.heightPt
        let secureBox = CGRect(x: subOriginX + 100, y: subOriginY + 100, width: 80, height: 30)
        c.secureFields = { _ in .mask([secureBox]) }
        now = 1.8
        c.requestInspectSnapshot(maxEdge: 2048, region: [50, 50, 330, 326])
        await box.waitForCount(4)
        let maskedFrame = try #require(box.frames.last)
        let luma = MaskTests.luma(maskedFrame.jpeg)
        // Inside masked box (~200..360px, ~200..260px) must be black; unmasked corner remains ~230.
        #expect(luma.px[230 * luma.w + 260] < 16)
        #expect(luma.px[10 * luma.w + 10] > 215)
    }

    @MainActor
    @Test func clientSessionAdvertisesFrameInspectRegionAndKeepsInputMappingUntouchedOnROIFrames() throws {
        var config = SessionConfig()
        config.captureEnabled = true
        config.linkedDisplays = nil
        config.inputTap = false
        let session = ClientSession(config: config)
        defer { session.close() }
        #expect(session.capabilities.contains("frame.inspect"))
        #expect(session.capabilities.contains("frame.inspect.region"))
        #expect(session.capabilities.contains("frame.inspect.id"))

        let display = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1512, heightPt: 982, scale: 2)
        let full = CapturedFrame(jpeg: Data([0xFF, 0xD8, 0xFF, 0xD9]), seq: 1, ts: 1.0, width: 1088, height: 704,
                                 display: display, changedRect: nil)
        session.permissionFrames.reset(at: 0.0)
        session.recordFrame(full)
        session.noteScreenFrame(full)
        #expect(session.latest?.shotW == 1088 && session.latest?.shotH == 704)

        let roi = CapturedFrame(jpeg: Data([0xFF, 0xD8, 0xFF, 0xD9]), seq: 2, ts: 1.2, width: 992, height: 640,
                                display: display, changedRect: nil, cropRegion: [120.0, 380.0, 330.0, 326.0])
        session.recordFrameIfFullSurface(roi)
        session.noteScreenFrame(roi)
        // Full-screen input mapping and history stay strictly anchored to the full-surface frame.
        #expect(session.latest?.shotW == 1088 && session.latest?.shotH == 704)
        #expect(session.frames[2] == nil)
        #expect(session.lastFrameSeq == 2)
        // Exercise ClientSession's real permissionFrames state: ROI frame must not overwrite seq 1,
        // and lookup using history.latest.seq (1) succeeds whereas raw lastFrameSeq (2) would fail.
        let recentAfterROI = session.permissionFrames.recent(
            now: 1.2, date: Date(), connected: true, capturing: true, stopped: false,
            held: false, bound: true, frame: session.history.latest,
            seq: session.history.latest?.seq ?? session.lastFrameSeq,
            display: session.latest?.display.id, foreground: nil, linkedReady: false
        )
        #expect(recentAfterROI != nil)
        let mismatchWithRawLastSeq = session.permissionFrames.recent(
            now: 1.2, date: Date(), connected: true, capturing: true, stopped: false,
            held: false, bound: true, frame: session.history.latest,
            seq: session.lastFrameSeq,
            display: session.latest?.display.id, foreground: nil, linkedReady: false
        )
        #expect(mismatchWithRawLastSeq == nil)

        // Linked multi-display sessions must NOT advertise frame.inspect.region.
        let ep1 = ScreenEndpoint(id: 1, rect: CGRect(x: 0, y: 0, width: 1512, height: 982), scale: 2)
        let ep2 = ScreenEndpoint(id: 2, rect: CGRect(x: 1512, y: 0, width: 1920, height: 1080), scale: 2)
        let layout = try #require(DisplayTopology([ep1, ep2], main: 1))
        var linkedConfig = SessionConfig()
        linkedConfig.captureEnabled = true
        linkedConfig.linkedDisplays = LinkedDisplays(layout: layout, foreground: 1, references: [2])
        linkedConfig.inputTap = false
        let linkedSession = ClientSession(config: linkedConfig)
        defer { linkedSession.close() }
        #expect(!linkedSession.capabilities.contains("frame.inspect.region"))
        #expect(!linkedSession.capabilities.contains("frame.inspect.id"))
    }

    @Test func queuedROIInspectPreservesDisplacedTrailingAndSamplingDisableKeepsInspect() throws {
        // P1 #1 + P2 #4:
        // - When a queued ROI `pendingInspect` wins the snapshot slot ahead of a queued `.trailing`
        //   recapture, `.trailing` is re-armed and fires once the ROI snapshot finishes (no deadlock).
        // - `setStarDiveSampling(false)` keeps an already-queued `pendingInspect` alive.
        var clock = 1.0
        var sent: [CapturedFrame] = []
        var opts = CaptureOptions()
        opts.maxFPS = 4
        opts.maxEdge = 1280
        opts.heartbeat = 1.0
        opts.emitTileGrid = true
        let c = ScreenCapturer(options: opts, clock: SessionClock(), onFrame: { sent.append($0) })
        defer { c.stop() }
        c.updateStreamConfiguration = { _, done in done(nil) }
        c.now = { clock }
        c.secureFields = { _ in .mask([]) }
        let area = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 640, heightPt: 400, scale: 1)
        c.queue.sync {
            c.display = area
            c.fullDisplay = area
        }
        c.setStarDiveSampling(true)
        let cfg = c.queue.sync { c.configuration(for: area) }

        var snapshotCallbacks: [(CVPixelBuffer?) -> Void] = []
        c.snapshot = { _, done in snapshotCallbacks.append(done) }

        // Emit frame 1 at t=1.0, then a changed frame inside cooldown at t=1.05 to arm `trailing`.
        let pb1 = try Self.makeSolidPB(width: cfg.width, height: cfg.height, gray: 40)
        let pb2 = try Self.makeSolidPB(width: cfg.width, height: cfg.height, gray: 200)
        let roiPb = try Self.makeSolidPB(width: 640, height: 400, gray: 200)
        c.queue.sync { c.process(pb1, status: .complete, displayTime: nil, captured: 1.0) }
        #expect(sent.count == 1)
        clock = 1.05
        c.queue.sync { c.process(pb2, status: .complete, displayTime: nil, captured: 1.05) }
        #expect(c.queue.sync { c.hasPending })

        // Start ROI #1, then while it is in flight, queue ROI #2 and trigger trailing flush.
        c.requestInspectSnapshot(maxEdge: 1280, region: [100, 100, 300, 300], inspectID: 10)
        c.queue.sync {}
        #expect(snapshotCallbacks.count == 1)

        c.requestInspectSnapshot(maxEdge: 1280, region: [200, 200, 300, 300], inspectID: 11)
        c.queue.sync { c.flushPending(bypassPace: true) }
        c.queue.sync {}

        // Finish ROI #1 -> dispatches ROI #2 AND preserves trailing retry.
        clock = 1.30
        snapshotCallbacks[0](roiPb)
        c.queue.sync {}
        #expect(snapshotCallbacks.count == 2)

        // Finish ROI #2 -> displaced trailing retry fires immediately instead of deadlocking!
        clock = 1.35
        snapshotCallbacks[1](roiPb)
        c.queue.sync {}
        #expect(snapshotCallbacks.count == 3)
        snapshotCallbacks[2](pb2)
        c.queue.sync {}
        #expect(c.queue.sync { !c.hasPending })
        #expect(sent.filter { $0.cropRegion != nil }.count == 2)
        #expect(sent.compactMap { $0.meta.inspect_id } == [10, 11])
        #expect(sent.filter { $0.cropRegion == nil }.allSatisfy { $0.meta.inspect_id == nil })

        // P2 #4: setStarDiveSampling(false) preserves a queued full-screen inspect snapshot.
        c.requestInspectSnapshot(maxEdge: 1280)
        c.queue.sync {}
        let beforeDisable = snapshotCallbacks.count
        c.requestInspectSnapshot(maxEdge: 2048)
        c.setStarDiveSampling(false)
        c.queue.sync {}
        snapshotCallbacks[beforeDisable - 1](nil)
        c.queue.sync {}
        #expect(snapshotCallbacks.count == beforeDisable + 1)
    }

    @Test func heartbeatIfDueLiftsClearedHoldOnIdleActionBoundaryAndProbingIsThrottled() throws {
        // P1 #2 + P2 #3:
        // - When `lastHold != nil` and the password field closes, `heartbeatIfDue` on an `.idle`
        //   actionBoundary must still run `maskFields`, lift the hold, and emit the frame.
        // - Sub-threshold unchanged `.complete` frames throttle lossless probes to `stardiveMinSendInterval`.
        var clock = 1.0
        var sent: [CapturedFrame] = []
        var probeCount = 0
        var shouldHold = false
        var opts = CaptureOptions()
        opts.maxFPS = 4
        opts.maxEdge = 1280
        opts.heartbeat = 1.0
        opts.emitTileGrid = true
        let c = ScreenCapturer(options: opts, clock: SessionClock(), onFrame: { sent.append($0) })
        defer { c.stop() }
        c.updateStreamConfiguration = { _, done in done(nil) }
        c.now = { clock }
        c.secureFields = { _ in
            probeCount += 1
            return shouldHold ? .hold(.noBounds) : .mask([])
        }
        let area = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 640, heightPt: 400, scale: 1)
        c.queue.sync {
            c.display = area
            c.fullDisplay = area
        }
        c.setStarDiveSampling(true)
        let cfg = c.queue.sync { c.configuration(for: area) }

        let pb = try Self.makeSolidPB(width: cfg.width, height: cfg.height, gray: 80)
        // Frame 1 commits `pb` to `gate` so subsequent identical frames produce `changed == nil`.
        c.queue.sync { c.process(pb, status: .complete, displayTime: nil, captured: 1.0) }
        #expect(sent.count == 1)
        #expect(c.queue.sync { c.lastHold == nil })

        // Frame 2 (heartbeat due at t=2.0) enters hold while keeping `pb` committed in `gate`.
        shouldHold = true
        clock = 2.0
        c.queue.sync { c.process(pb, status: .complete, displayTime: nil, captured: 2.0) }
        #expect(sent.count == 1)
        #expect(c.queue.sync { c.lastHold != nil })

        // Password field closes; action completes; unchanged `.idle` arrives (`changed == nil`, `wasHeld == true`) -> MUST lift hold & emit!
        shouldHold = false
        clock = 2.15
        c.noteStarDiveBoundary(after: 2.1, allowUnchanged: true)
        c.queue.sync {}
        c.queue.sync { c.heartbeatIfDue(pb, area: area, captured: 2.15) }
        #expect(sent.count == 2)
        #expect(sent.last?.changedRect == [])
        #expect(c.queue.sync { c.lastHold == nil })

        // P2 #3: 10 unchanged `.complete` frames at 30 Hz after 0.25s cooldown must probe at ~4 Hz (1-2 times), not 10!
        let probesBefore = probeCount
        for step in 0..<10 {
            clock = 2.45 + Double(step) * 0.033
            c.queue.sync { c.process(pb, status: .complete, displayTime: nil, captured: clock) }
        }
        let probesDelta = probeCount - probesBefore
        #expect(probesDelta >= 1 && probesDelta <= 2, "Expected lossless probe throttled to ~4 Hz, got \(probesDelta) probes in 0.30s")
    }

    private static func makeSolidPB(width: Int, height: Int, gray: UInt8) throws -> CVPixelBuffer {
        var pb: CVPixelBuffer?
        let status = CVPixelBufferCreate(kCFAllocatorDefault, width, height, kCVPixelFormatType_32BGRA, nil, &pb)
        guard status == kCVReturnSuccess, let buf = pb else { throw NSError(domain: "PB", code: Int(status)) }
        CVPixelBufferLockBaseAddress(buf, [])
        defer { CVPixelBufferUnlockBaseAddress(buf, []) }
        let base = CVPixelBufferGetBaseAddress(buf)!.assumingMemoryBound(to: UInt8.self)
        let bpr = CVPixelBufferGetBytesPerRow(buf)
        for y in 0..<height {
            let row = base + y * bpr
            for x in 0..<width {
                row[x * 4] = gray
                row[x * 4 + 1] = gray
                row[x * 4 + 2] = gray
                row[x * 4 + 3] = 255
            }
        }
        return buf
    }

    /// Four-quadrant BGRA buffer (top-left=230, top-right=150, bottom-left=95, bottom-right=40)
    /// to verify pixel-exact, unflipped ROI cropping.
    private static func makeQuadrantPB(width: Int, height: Int) throws -> CVPixelBuffer {
        var pb: CVPixelBuffer?
        let status = CVPixelBufferCreate(kCFAllocatorDefault, width, height, kCVPixelFormatType_32BGRA, nil, &pb)
        guard status == kCVReturnSuccess, let buf = pb else { throw NSError(domain: "PB", code: Int(status)) }
        CVPixelBufferLockBaseAddress(buf, [])
        defer { CVPixelBufferUnlockBaseAddress(buf, []) }
        let base = CVPixelBufferGetBaseAddress(buf)!.assumingMemoryBound(to: UInt8.self)
        let bpr = CVPixelBufferGetBytesPerRow(buf)
        let midX = width / 2
        let midY = height / 2
        for y in 0..<height {
            let row = base + y * bpr
            let isTop = y < midY
            for x in 0..<width {
                let gray: UInt8 = isTop ? (x < midX ? 230 : 150) : (x < midX ? 95 : 40)
                row[x * 4] = gray
                row[x * 4 + 1] = gray
                row[x * 4 + 2] = gray
                row[x * 4 + 3] = 255
            }
        }
        return buf
    }
}
