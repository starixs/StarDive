import Accelerate
import CoreImage
import CoreMedia
import Foundation
import FreefallCore
import ImageIO
import ScreenCaptureKit
import UniformTypeIdentifiers

/// One encoded screen frame, ready for the wire.
public struct CapturedFrame: Sendable {
    public var jpeg: Data
    public var seq: UInt32
    public var ts: Double
    public var width: Int
    public var height: Int
    /// The screen area this frame shows: the whole display, or (when cropped
    /// to the target app) the app's windows, as a display-like geometry so
    /// `Mapping` works unchanged.
    public var display: DisplayGeometry
    public var changedRect: [Int]?
    public var cropped = false
    /// Target-app capture: how many of the app's windows the frame shows.
    public var windows: Int?
    /// When ScreenCaptureKit captured the pixels (session clock, at most `ts`);
    /// nil when unknown, e.g. the gray placeholder frame.
    public var captured: Double?
    /// Derived from the already masked image on the capture worker. Never
    /// used to map input or included in single-screen/app capture.
    var preview: (jpeg: Data, width: Int, height: Int)?
    /// Local luma grid for target-patch freshness checks (never leaves the client).
    public var lumaGrid: FrameLumaGrid? = nil
    /// Privacy-masked 32x32 RGB tile grid (base64 of 3072 bytes) computed on Metal.
    public var tileGrid: String? = nil
    public var tileDiffRatio: Double? = nil
    public var tileRGBDiffRatio: Double? = nil
    /// Sparse lossless 32x32 changed tile summaries (`[tile_idx, changed_px, max_delta, span_w, span_h]`).
    public var diffTiles: [[Int]]? = nil
    public var diffTileOverflow: Bool? = nil
    /// Exact `[x, y, w, h]` normalized `0..1000` sub-region captured for an
    /// on-demand native ROI frame; nil on full-surface frames.
    public var cropRegion: [Double]? = nil
    public var inspectID: UInt32? = nil

    public var mapping: Mapping { Mapping(shotW: width, shotH: height, display: display) }
    public var meta: FrameMeta {
        FrameMeta(seq: seq, width: width, height: height, display: display.id, scale: display.scale, changedRect: changedRect,
                  region: cropped ? [display.x, display.y, display.widthPt, display.heightPt] : nil, windows: windows,
                  captured: captured.map { min($0, ts) }, tileGrid: tileGrid,
                  tileDiffRatio: tileDiffRatio, tileRGBDiffRatio: tileRGBDiffRatio,
                  diffTiles: diffTiles, diffTileOverflow: diffTileOverflow,
                  cropRegion: cropRegion, inspectID: inspectID)
    }
}

public struct CaptureOptions: Sendable {
    public var maxFPS: Double = 4
    public var maxEdge: Int = 1280
    public var jpegQuality: Double = 0.7
    public var inspectJPEGQuality: Double = 0.9
    /// Send at least one frame this often even when nothing changed (s).
    public var heartbeat: Double = 1.0
    /// Let the model see StarDive's own windows (overlay, popover).
    public var includeOwnWindows = false
    /// `screen`: the whole display, every window. `app` (Private mode): only
    /// `targetApp`'s windows, masked; nothing at all without a target app.
    public var mode: CaptureMode = .defaultMode
    /// The app input is aimed at (name, bundle id or pid). In `app` mode
    /// only its windows are captured, at their screen positions.
    public var targetApp: String?
    /// A local recording recovery must not bind to a reused PID.
    var requiredProcess: ProcessIdentity?
    /// Private mode with a target app: mask, crop and bind to its process.
    public var guardsFrames: Bool { mode.guardsFrames(targetApp: targetApp) }
    /// How long a just-launched target app gets to appear on screen.
    public var targetWait: Double = 5
    /// With a target app, crop frames to the bounding box of its windows
    /// instead of sending the whole display with everything else black.
    /// Fewer pixels to encode and upload, fewer image tokens, and larger
    /// targets for the model to point at. The window mask still applies.
    public var cropToTarget = true
    public var displayID: CGDirectDisplayID = CGMainDisplayID()
    /// Compute and attach privacy-masked 32x32 Metal tile summaries on emitted frames.
    /// Disabled on multi-display segmented streams to keep headers <= 2048 bytes.
    public var emitTileGrid = true
    var makePreview = false
    var preflight: @Sendable () -> Bool = { ScreenCapturer.hasPermission }
    var discover: @Sendable () async throws -> SCShareableContent = {
        try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
    }

    // Full discovery itself can request consent, before a stream even exists.
    // Check each new acquisition, never interrupt a working stream on a poll.
    func checkedContent() async throws -> SCShareableContent {
        guard preflight() else { throw ScreenCaptureInterruption.permission }
        return try await discover()
    }

    public init() {}
}

/// These require user action, unlike a sleeping or disconnected display.
public enum ScreenCaptureInterruption: Error, Equatable {
    case permission, stopped

    static func reason(for error: Error) -> Self? {
        if let reason = error as? Self { return reason }
        guard let stream = error as? SCStreamError else { return nil }
        switch stream.code {
        case .userDeclined: return .permission
        case .userStopped: return .stopped
        default: return nil
        }
    }

    var message: String { self == .permission ? ScreenCapturer.needsScreenRecording : ScreenCapturer.sharingStopped }
    var sharingCode: String { self == .permission ? "screen_recording" : "sharing_stopped" }
}

/// Continuous ScreenCaptureKit capture of one display, change-gated by
/// SCFrameStatus plus a cheap luma diff, downscaled, JPEG, session-clock
/// timestamped, with strictly increasing sequence numbers.
public final class ScreenCapturer: NSObject, SCStreamOutput, SCStreamDelegate {
    public let options: CaptureOptions
    let clock: SessionClock
    let onFrame: (CapturedFrame) -> Void
    public var onError: ((String) -> Void)?
    /// The system stopped the stream (its display slept, was unplugged or
    /// replaced). Not called for `stop()`.
    public var onStop: ((Error) -> Void)?
    /// Diagnostics (target window changes, region switches), logged only,
    /// never sent to the brain.
    public var onLog: ((String) -> Void)?
    /// Called once before retargeting the stream to a different display.
    var willMoveCapture: (() -> Void)?
    private var _stream: SCStream?
    var stream: SCStream? {
        get { stopLock.withLock { _stream } }
        set { stopLock.withLock { _stream = newValue } }
    }
    public static let stardiveSamplingFPS: Double = 30

    let queue = DispatchQueue(label: "com.starixs.StarDive.capture")
    var gate = FrameGate()
    // Point samples are comparable only within the cruise stream. A snapshot
    // can also show a transient popup that disappears back to the cruise baseline.
    var lastSurfaceGrid: FrameLumaGrid?
    var awaitingCruise = false
    let tileDiffer = MetalTileDiffer()
    var pacer = FramePacer(minInterval: 0.25)
    var seq: UInt32 = 0
    var lastSent: Double = -1 {
        didSet { if lastSent < lastEmitAttempt { lastEmitAttempt = lastSent } }
    }
    // Capture and callback order can differ between the stream and a snapshot.
    // Only an actual capture time can satisfy a delayed action receipt.
    private var newestProvenCapture = -1.0
    private var deliveryFloor = -1.0
    private var lastEmitAttempt: Double = -1
    private var lastLosslessProbeAt: Double = -1
    let ci = CIContext(options: [.cacheIntermediates: false])
    var display: DisplayGeometry
    /// Session-clock read for capture pacing and timestamps. Replaceable in tests.
    var now: () -> Double
    public private(set) var framesSeen = 0
    public private(set) var framesSent = 0
    private(set) var framesEncoded = 0

    /// Applies an updated stream configuration on a live SCStream and reports
    /// completion (`nil` error on success). Replaceable in tests.
    lazy var updateStreamConfiguration: (SCStreamConfiguration, @escaping (Error?) -> Void) -> Void = { [weak self] cfg, done in
        guard let self, !self.stopped, let s = self.stream else {
            done(Self.stoppedError)
            return
        }
        s.updateConfiguration(cfg, completionHandler: done)
    }

    public init(options: CaptureOptions, clock: SessionClock, onFrame: @escaping (CapturedFrame) -> Void) {
        self.options = options
        self.clock = clock
        self.now = { clock.now() }
        self.onFrame = onFrame
        self.display = Displays.geometry(for: options.displayID)
        self.fullDisplay = display
        let byFPS = 1.0 / max(1.0, options.maxFPS)
        self.pacer = FramePacer(minInterval: options.heartbeat > 0 ? min(byFPS, options.heartbeat) : byFPS)
    }

    public static var hasPermission: Bool { CGPreflightScreenCaptureAccess() }
    public static let needsScreenRecording = "Check Screen Recording permission"
    public static let sharingStopped = "Screen sharing stopped. Reconnect to resume."

    /// The running process for `targetApp`: a pid, or the same lookup the
    /// executor uses (bundle id, then name), so capture and input agree on
    /// one process even when a second instance of the app is running.
    static func targetProcess(_ target: String) -> NSRunningApplication? {
        if let pid = Int32(target) { return NSRunningApplication(processIdentifier: pid) }
        return Apps.find(target)
    }

    /// The target's SCRunningApplication, matched by pid, when that process
    /// has a normal window on screen (all of its windows are searched).
    static func capturableApp(pid: pid_t, in content: SCShareableContent) -> SCRunningApplication? {
        let wins = content.windows.compactMap { w in
            w.owningApplication.map { CaptureSource.Window(pid: $0.processID, onScreen: w.isOnScreen, layer: w.windowLayer) }
        }
        guard CaptureSource.capturable(pid: pid, windows: wins) else { return nil }
        return content.applications.first { $0.processID == pid }
    }

    public func start() async throws {
        guard !stopped else { throw Self.stoppedError }
        let content = try await options.checkedContent()
        try await start(content: content)
    }

    /// Linked streams share one discovery call. Identity, geometry and
    /// masking are still checked independently for each running source.
    func start(content initial: SCShareableContent) async throws {
        guard !stopped else { throw Self.stoppedError }
        wireMaskLog()
        var content = initial
        // A just-launched app can take a moment to appear in the shareable
        // content. Wait for it; never fall back to the whole display, or the
        // model would see everything else on screen.
        var targetApp: SCRunningApplication?
        var running: NSRunningApplication?
        if options.mode == .app, let target = options.targetApp {
            let deadline = Date().addingTimeInterval(options.targetWait)
            while true {
                running = Self.targetProcess(target)
                if let pid = running?.processIdentifier { targetApp = Self.capturableApp(pid: pid, in: content) }
                if targetApp != nil || !(Date() < deadline) { break }  // `<` only: see #1167
                try await Task.sleep(nanoseconds: 250_000_000)
                guard !stopped else { throw Self.stoppedError }
                content = try await options.checkedContent()
            }
        }
        if stopped { throw Self.stoppedError }  // stop() during the startup wait
        let plan = CaptureSource.choose(mode: options.mode, targetApp: options.targetApp, appCapturable: targetApp != nil)
        if plan == .refuse {
            let why = options.targetApp.map { "target app '\($0)' has no capturable window; not capturing anything else" }
                ?? "Private mode needs an app to share; not capturing anything"
            throw NSError(domain: "StarDive", code: 2, userInfo: [NSLocalizedDescriptionKey: why])
        }
        // After a reconnect ScreenCaptureKit can briefly list a stale window.
        // Check current Quartz windows and never substitute an unrelated screen.
        guard let layout = Displays.inventory() else { throw Self.stoppedError }
        let displayID: UInt32
        if let app = targetApp {
            guard let owner = Self.viewOwner(displays: layout.geometries, windows: Self.windowBounds(pid: app.processID)) else {
                throw NSError(domain: "StarDive", code: 2, userInfo: [NSLocalizedDescriptionKey: "No display contains the target window"])
            }
            displayID = owner
        } else {
            guard layout.roots[options.displayID] == options.displayID else { throw Self.stoppedError }
            displayID = options.displayID
        }
        guard let scDisplay = content.displays.first(where: { $0.displayID == displayID }) else {
            throw NSError(domain: "StarDive", code: 1, userInfo: [NSLocalizedDescriptionKey: "no display to capture"])
        }
        fullDisplay = Displays.geometry(for: scDisplay.displayID)
        display = fullDisplay
        let me = ProcessInfo.processInfo.processIdentifier
        let filter: SCContentFilter
        switch plan {
        case .targetApp:
            // Bind to this process instance (pid + start time) for the whole
            // capture; a later owner of the same pid is never captured.
            guard let app = targetApp, let id = ProcessIdentity.of(app.processID) else { throw Self.stoppedError }
            if let required = options.requiredProcess, required != id { throw Self.stoppedError }
            filter = Self.appFilter(scDisplay, app: app)
            bound = id
            // Crop only here, to the process matched and bound above.
            if options.cropToTarget {
                targetPID = id.pid
                if let r = Self.appRegion(pid: id.pid, in: fullDisplay) { display = r }
                onLog?("capture region \(Self.describe(display)); windows: \(Self.regionWindows(pid: id.pid))")
            }
        case .display:
            // Whole display: only in screen mode, never in Private mode.
            guard options.mode == .screen else { throw Self.stoppedError }
            filter = Self.displayFilter(scDisplay, content: content, includeOwn: options.includeOwnWindows, me: me)
            followDrawLayer(scDisplay)
        case .refuse:
            throw Self.stoppedError  // handled above; never capture on refuse
        }
        let active = stardiveSampling
        let s = SCStream(filter: filter, configuration: configuration(for: display, stardive: active), delegate: self)
        try s.addStreamOutput(self, type: .screen, sampleHandlerQueue: queue)
        if stopped { throw Self.stoppedError }
        // Linked displays share discovery but their starts are staggered.
        guard options.preflight() else { throw ScreenCaptureInterruption.permission }
        // Synchronously initialize queue-owned state and publish `_stream` atomically
        // with the `_stopped` check BEFORE `startCapture()` begins delivering frames.
        let startedAt = now()
        queue.sync {
            lastRegionCheck = startedAt
            snapshotFilter = filter
            appliedStarDive = active
        }
        let published: Bool = stopLock.withLock {
            guard !_stopped else { return false }
            _stream = s
            return true
        }
        guard published else { throw Self.stoppedError }
        do {
            try await s.startCapture()
        } catch {
            stopLock.withLock {
                if _stream === s { _stream = nil }
            }
            throw error
        }
        queue.async { [self] in
            if !stopped {
                startWatchdog()
                applyStreamRateIfNeeded()
            }
        }
        if stopped {
            stop()
            try? await s.stopCapture()
        }  // stop() raced the asynchronous start
    }

    deinit {
        let observer: NSObjectProtocol? = stopLock.withLock {
            let o = _drawObserver
            _drawObserver = nil
            return o
        }
        if let observer { NotificationCenter.default.removeObserver(observer) }
        watchdog?.cancel()
        trailingTimer?.cancel()
        actionFallbackTimer?.cancel()
    }

    static let stoppedError = NSError(domain: "StarDive", code: 3, userInfo: [NSLocalizedDescriptionKey: "capture stopped"])

    /// Set once by stop() (or when the bound process goes away); no frame is
    /// emitted afterwards.
    private let stopLock = NSLock()
    private var _stopped = false
    var stopped: Bool {
        stopLock.lock(); defer { stopLock.unlock() }
        return _stopped
    }
    private var _stardiveSampling = false
    /// Active only during single-stream StarDive live sessions: samples locally at
    /// 30 fps while keeping JPEG encoding/uploading paced to `options.maxFPS`.
    public var stardiveSampling: Bool {
        stopLock.withLock { _stardiveSampling }
    }
    private var _pendingToken: UInt64 = 0
    private var pendingToken: UInt64 {
        stopLock.withLock { _pendingToken }
    }
    func samplingFPS(for stardive: Bool) -> Double {
        let base = max(1, options.maxFPS.rounded())
        return stardive ? max(Self.stardiveSamplingFPS, base) : base
    }
    var stardiveMinSendInterval: Double {
        let byFPS = 1.0 / max(1.0, options.maxFPS)
        return options.heartbeat > 0 ? min(byFPS, options.heartbeat) : byFPS
    }
    // The two modes can have the same FPS but different output dimensions.
    private var appliedStarDive: Bool? = false
    private var pendingStarDive: Bool?
    private var rateUpdatePending: Bool { pendingStarDive != nil }
    private var rateUpdateGeneration: UInt64 = 0

    /// Recapture intent for StarDive trailing flush: never caches raw pixels
    /// across frames, so masking and AX always evaluate on fresh pixels.
    private struct TrailingIntent {
        var observedAt: Double?
        var snapshotQueued = false
        var bypassPace = false
    }
    private var trailing: TrailingIntent?
    private var trailingTimer: DispatchSourceTimer?
    private var actionFallbackTimer: DispatchSourceTimer?
    private var actionSnapshotQueued = false
    var actionQuietDelay: Double = 0.15
    private var completeGeneration: UInt64 = 0
    var hasPending: Bool { trailing != nil }
    var hasActionFallback: Bool { actionFallbackTimer != nil || actionSnapshotQueued }

    func setStarDiveSampling(_ enabled: Bool) {
        let changed: Bool = stopLock.withLock {
            guard _stardiveSampling != enabled else { return false }
            _stardiveSampling = enabled
            if !enabled { _pendingToken &+= 1 }
            return true
        }
        guard changed else { return }
        queue.async { [weak self] in
            guard let self else { return }
            if !enabled {
                self.cancelPending(resetPacer: true, clearInspect: false)
            } else {
                self.pacer.endVerification()
                self.pacer.minInterval = self.stardiveMinSendInterval
            }
            self.applyStreamRateIfNeeded()
        }
    }

    func noteStarDiveBoundary(after: Double? = nil, allowUnchanged: Bool = false,
                              armVerification: Bool = false,
                              allowOutsideStarDive: Bool = false) {
        let allowed = stardiveSampling || (allowOutsideStarDive && allowUnchanged)
        guard !stopped, allowed else { return }
        let token = pendingToken
        queue.async { [weak self] in
            guard let self, !self.stopped, self.pendingToken == token,
                  self.stardiveSampling || (allowOutsideStarDive && allowUnchanged) else { return }
            let shouldArmVerification = armVerification && self.stardiveSampling
            if allowUnchanged, let after, self.newestProvenCapture > after {
                if shouldArmVerification { self.pacer.noteVerification(after: after) }
                return
            }
            let flush = self.pacer.noteBoundary(after: after, allowUnchanged: allowUnchanged,
                                                armVerification: shouldArmVerification,
                                                pendingCaptured: self.trailing?.observedAt)
            if allowUnchanged { self.scheduleActionFallback(token: token) }
            if flush, self.stardiveSampling { self.flushPending(token: token, bypassPace: true) }
        }
    }

    func endStarDiveVerification() {
        guard !stopped else { return }
        queue.async { [weak self] in
            self?.pacer.endVerification()
        }
    }

    private func applyStreamRateIfNeeded(retryDecrease: Bool = true) {
        guard !stopped, !regionPending, movingTo == nil, !rateUpdatePending else { return }
        let active = stardiveSampling
        guard appliedStarDive != active else { return }
        let cfg = configuration(for: display, stardive: active)
        let gen = rateUpdateGeneration
        let area = display
        pendingStarDive = active
        updateStreamConfiguration(cfg) { [weak self] error in
            guard let self else { return }
            self.queue.async {
                self.pendingStarDive = nil
                guard !self.stopped else { return }
                if error == nil {
                    if self.rateUpdateGeneration == gen, self.display == area {
                        self.appliedStarDive = active
                    }
                    self.applyStreamRateIfNeeded()
                } else if self.stardiveSampling != active {
                    self.applyStreamRateIfNeeded()
                } else if !active, retryDecrease {
                    self.applyStreamRateIfNeeded(retryDecrease: false)
                }
                if !self.rateUpdatePending {
                    self.refreshRegionIfDue()
                }
            }
        }
    }

    private func cancelPending(resetPacer: Bool = false, clearInspect: Bool = true) {
        trailingTimer?.cancel()
        trailingTimer = nil
        trailing = nil
        if resetPacer {
            newestProvenCapture = -1
            deliveryFloor = -1
            lastLosslessProbeAt = -1
            if clearInspect { pendingInspect = nil }
            pacer.reset()
            cancelActionFallback()
        } else {
            pacer.clearPending()
            if !pacer.hasActionBoundary { cancelActionFallback() }
        }
    }

    private func cancelActionFallback() {
        actionFallbackTimer?.cancel()
        actionFallbackTimer = nil
        actionSnapshotQueued = false
    }

    private func scheduleActionFallback(token: UInt64) {
        actionFallbackTimer?.cancel()
        actionSnapshotQueued = false
        let t = DispatchSource.makeTimerSource(queue: queue)
        t.schedule(deadline: .now() + max(0.001, actionQuietDelay))
        t.setEventHandler { [weak self] in self?.flushActionBoundary(token: token) }
        actionFallbackTimer = t
        t.resume()
    }

    func flushActionBoundary(token: UInt64? = nil) {
        if let token, pendingToken != token {
            cancelActionFallback()
            return
        }
        guard !stopped, pacer.hasActionBoundary, lastHold == nil else {
            cancelActionFallback()
            return
        }
        actionFallbackTimer?.cancel()
        actionFallbackTimer = nil
        refreshRegionIfDue()
        guard !stopped, pacer.hasActionBoundary, !regionPending, movingTo == nil else { return }
        requestSnapshot(.actionBoundary)
    }

    private func schedulePendingFlush(after delay: Double) {
        guard trailingTimer == nil else { return }
        let token = pendingToken
        let t = DispatchSource.makeTimerSource(queue: queue)
        t.schedule(deadline: .now() + max(0.001, delay))
        t.setEventHandler { [weak self] in self?.flushPending(token: token, bypassPace: true) }
        trailingTimer = t
        t.resume()
    }

    func flushPending(token: UInt64? = nil, bypassPace: Bool = true) {
        if let token, pendingToken != token {
            cancelPending()
            return
        }
        guard !stopped, stardiveSampling, var intent = trailing else {
            cancelPending()
            return
        }
        trailingTimer?.cancel()
        trailingTimer = nil
        intent.bypassPace = intent.bypassPace || bypassPace
        trailing = intent
        refreshRegionIfDue()
        guard !stopped, stardiveSampling, trailing != nil, !regionPending, movingTo == nil else { return }
        requestSnapshot(.trailing(bypassPace: intent.bypassPace))
    }

    var fullDisplay: DisplayGeometry
    var targetPID: pid_t?
    var lastRegionCheck: Double = 0

    private func frameSize(for area: DisplayGeometry, stardive: Bool, maxEdge: Int?) -> (Int, Int) {
        if stardive && maxEdge == nil {
            return Mapping.alignedFrameSize(widthPt: area.widthPt, heightPt: area.heightPt, scale: area.scale)
        }
        return Mapping.frameSize(widthPt: area.widthPt, heightPt: area.heightPt, scale: area.scale,
                                 maxEdge: maxEdge ?? options.maxEdge)
    }

    /// `full`: the display the stream captures (default: the current one).
    func configuration(for area: DisplayGeometry, full: DisplayGeometry? = nil, stardive: Bool? = nil, maxEdge: Int? = nil) -> SCStreamConfiguration {
        let full = full ?? fullDisplay
        let active = stardive ?? stardiveSampling
        let cfg = SCStreamConfiguration()
        let (w, h) = frameSize(for: area, stardive: active, maxEdge: maxEdge)
        if (active && maxEdge == nil) || area != full || maxEdge != nil {
            // Mapping, privacy masks, and high-res/ROI snapshots must fill the buffer without letterboxing.
            cfg.preservesAspectRatio = false
            cfg.scalesToFit = true
        }
        if #available(macOS 14.0, *), maxEdge != nil {
            cfg.captureResolution = .best
        }
        cfg.width = w
        cfg.height = h
        if area != full {
            cfg.sourceRect = CGRect(x: area.x - full.x, y: area.y - full.y, width: area.widthPt, height: area.heightPt)
        }
        cfg.minimumFrameInterval = CMTime(value: 1, timescale: CMTimeScale(samplingFPS(for: active)))
        cfg.pixelFormat = kCVPixelFormatType_32BGRA
        // Live pointer coordinates travel separately. Keep the composited
        // pointer out of both sides of the move-to-down freshness check.
        cfg.showsCursor = !active
        cfg.queueDepth = active ? 4 : 3
        return cfg
    }

    /// The crop for `pid`: the bounding box of exactly the windows the mask
    /// keeps (on-screen, layer 0; `windowBounds`), padded and clipped to the
    /// display. Nil when the app shows no such window there.
    ///
    /// It used to take every window of the process in any state and most
    /// layers, so a popup opened by typing, the capture indicator or a window
    /// on another Space could stretch the crop (872x776, 1280x439 seen live)
    /// while the mask still blacked those windows out.
    public static func appRegion(pid: pid_t, in display: DisplayGeometry, pad: Double = 8) -> DisplayGeometry? {
        CaptureSource.cropRegion(windows: windowBounds(pid: pid), display: display, pad: pad)
    }

    /// Private mode's filter: only the bound app's windows on `d`.
    static func appFilter(_ d: SCDisplay, app: SCRunningApplication) -> SCContentFilter {
        SCContentFilter(display: d, including: [app], exceptingWindows: [])
    }

    static func viewOwner(displays: [DisplayGeometry], windows: [(x: Double, y: Double, w: Double, h: Double)]) -> UInt32? {
        for w in windows where w.w >= 8 && w.h >= 8 && [w.x, w.y, w.w, w.h].allSatisfy(\.isFinite) {
            let hits = displays.filter { $0.contains(w.x + w.w / 2, w.y + w.h / 2) }
            guard hits.count <= 1 else { return nil }
            if let first = hits.first { return first.id }
        }
        return nil
    }

    static func validRegion(_ r: DisplayGeometry, capturedOn source: DisplayGeometry, active: [DisplayGeometry]) -> Bool {
        guard r.id == source.id, r.scale == source.scale, active.contains(source),
              r.widthPt > 0, r.heightPt > 0, [r.x, r.y, r.widthPt, r.heightPt].allSatisfy(\.isFinite) else { return false }
        return CGRect(x: source.x, y: source.y, width: source.widthPt, height: source.heightPt)
            .contains(CGRect(x: r.x, y: r.y, width: r.widthPt, height: r.heightPt))
    }

    /// The display the shared app moved to, or nil. A move only when every
    /// normal window has left the original display and all of them fit on
    /// one other display: a hidden, straddling or split app is not a move.
    /// (From public #852 by jiangjiangshishi123.)
    static func movedDisplay(from original: UInt32, displays: [DisplayGeometry],
                             windows: [(x: Double, y: Double, w: Double, h: Double)]) -> UInt32? {
        let rects = windows.filter { $0.w >= 8 && $0.h >= 8 }.map { CGRect(x: $0.x, y: $0.y, width: $0.w, height: $0.h) }
        guard !rects.isEmpty else { return nil }
        var destination: UInt32?
        for display in displays {
            let area = CGRect(x: display.x, y: display.y, width: display.widthPt, height: display.heightPt)
            if display.id == original && rects.contains(where: { area.intersects($0) }) { return nil }
            if rects.allSatisfy({ area.contains($0) }) {
                guard destination == nil else { return nil }
                destination = display.id
            }
        }
        return destination
    }

    // MARK: Display moves (public #844)

    /// A finished move: the new display, the area frames show, the filter now
    /// on the stream, and the sampling mode applied (nil when unknown).
    struct DisplayMove {
        var full: DisplayGeometry
        var area: DisplayGeometry
        var filter: SCContentFilter?
        var appliedStarDive: Bool? = nil
    }

    /// On-screen normal-layer window in Quartz global points (front-to-back Z-order).
    public struct VisibleWindow: Equatable, Sendable {
        public var pid: pid_t
        public var x: Double
        public var y: Double
        public var w: Double
        public var h: Double

        public init(pid: pid_t, x: Double, y: Double, w: Double, h: Double) {
            self.pid = pid
            self.x = x
            self.y = y
            self.w = w
            self.h = h
        }
    }

    /// The bound app's on-screen normal windows (Quartz points). Replaceable in tests.
    var appWindows: (pid_t) -> [(x: Double, y: Double, w: Double, h: Double)] = { ScreenCapturer.windowBounds(pid: $0) }
    /// All on-screen normal-layer windows in front-to-back Z-order (excluding StarDive itself). Replaceable in tests.
    var onScreenWindows: () -> [VisibleWindow] = { ScreenCapturer.visibleWindows() }
    /// Frontmost application PID for window-aware ROI framing. Replaceable in tests.
    var frontmostAppPID: () -> pid_t? = { Apps.frontmost?.processIdentifier }
    /// Every connected display. Replaceable in tests.
    var displays: () -> [DisplayGeometry] = { Displays.all() }
    /// The display a move is waiting for; every frame is dropped meanwhile.
    var movingTo: UInt32?
    var moveFailReported: UInt32?
    /// Bumped whenever the filter changes: a snapshot asked for before is dropped.
    var filterGeneration = 0

    /// Point the running stream at display `dest` with the same Private-mode
    /// filter (only the bound process instance) and crop rule, then answer
    /// with the new geometry, or nil when it could not. Replaceable in tests.
    lazy var retarget: (UInt32, ProcessIdentity, @escaping (DisplayMove?) -> Void) -> Void = { [weak self] dest, id, done in
        guard let self, let s = self.stream else { return done(nil) }
        let crop = self.options.cropToTarget
        Task {
            guard !self.stopped, let content = try? await self.options.checkedContent(),
                  let d = content.displays.first(where: { $0.displayID == dest }),
                  ProcessIdentity.stillBound(id, current: ProcessIdentity.of(id.pid)),
                  let app = ScreenCapturer.capturableApp(pid: id.pid, in: content) else { return done(nil) }
            let full = Displays.geometry(for: dest)
            let area = crop ? (ScreenCapturer.appRegion(pid: id.pid, in: full) ?? full) : full
            let filter = ScreenCapturer.appFilter(d, app: app)
            let active = self.stardiveSampling
            let cfg = self.configuration(for: area, full: full, stardive: active)
            do {
                try await s.updateContentFilter(filter)
                try await s.updateConfiguration(cfg)
            } catch {
                let ns = error as NSError
                ClientLogs.shared.log(.capture, level: .error,
                                      "updateContentFilter/updateConfiguration failed during display move domain=\(ns.domain) code=\(ns.code)")
                return done(nil)
            }
            done(DisplayMove(full: full, area: area, filter: filter, appliedStarDive: active))
        }
    }

    /// The shared app's windows all moved to another display: the stream's
    /// filter stays on the display capture started on, so frames there show
    /// no window and the view stalls. Move the filter to the new display.
    /// From the moment the move is seen until the new filter and
    /// configuration are live, every frame is dropped, so nothing of the old
    /// display (or mapped with its geometry) goes out after the move. A failed
    /// move keeps dropping and is tried again a second later.
    /// Returns true while a move is in progress. Runs on the capture queue.
    func followDisplay(_ id: ProcessIdentity) -> Bool {
        guard let dest = Self.movedDisplay(from: fullDisplay.id, displays: displays(), windows: appWindows(id.pid)) else {
            let wasMoving = movingTo != nil
            movingTo = nil  // back on (or partly on) the capture display, or hidden: no move
            if wasMoving { applyStreamRateIfNeeded() }
            return false
        }
        if movingTo != dest { willMoveCapture?() }
        if movingTo != dest { onLog?("capture display \(fullDisplay.id) -> \(dest): the shared app moved") }
        movingTo = dest
        regionPending = true
        filterGeneration &+= 1
        rateUpdateGeneration &+= 1
        cancelPending(resetPacer: true)
        retarget(dest, id) { [weak self] move in
            guard let self else { return }
            let applied = mach_absolute_time()
            self.queue.async {
                self.regionPending = false
                guard let move, !self.stopped, self.movingTo == dest else {
                    if move == nil, self.moveFailReported != dest {
                        self.moveFailReported = dest
                        self.onError?("capture could not follow the shared app to another display; retrying, reconnect if it stays blank")
                    }
                    return
                }
                self.fullDisplay = move.full
                self.display = move.area
                if let filter = move.filter { self.snapshotFilter = filter }
                self.filterGeneration &+= 1
                self.regionSince = applied
                self.resetSurfaceDiffState()
                self.movingTo = nil
                self.moveFailReported = nil
                self.appliedStarDive = move.appliedStarDive
                self.applyStreamRateIfNeeded()
                self.onLog?("capture region \(Self.describe(move.area)) on display \(move.full.id)")
            }
        }
        return true
    }

    private func resetSurfaceDiffState() {
        gate.reset()
        lastSurfaceGrid = nil
        awaitingCruise = false
        tileDiffer.reset()
        cancelPending(resetPacer: true)
    }

    /// Follow the target app's windows (moved to another display, moved,
    /// resized, a dialog opened). Runs on the capture queue at most once a second.
    func refreshRegionIfDue() {
        guard !stopped, let id = bound, !regionPending, !rateUpdatePending, now() - lastRegionCheck >= 1 else { return }
        lastRegionCheck = now()
        if followDisplay(id) { return }
        guard let pid = targetPID, let s = stream else { return }
        if let onLog {
            // Diagnostics: every change in the process's windows (any layer,
            // on screen or not), even when the crop does not move.
            let wins = Self.regionWindows(pid: pid)
            if wins != lastWindowsLogged {
                lastWindowsLogged = wins
                onLog("capture windows: \(wins)")
            }
        }
        // No window to crop to (closed, minimised, screen locked): keep the
        // current crop instead of widening to the whole display. The mask
        // drops frames that show no window anyway.
        guard let next = Self.appRegion(pid: pid, in: fullDisplay), next != display else { return }
        onLog?("capture region \(Self.describe(display)) -> \(Self.describe(next))")
        // Until the new configuration is live, frames are dropped; afterwards
        // only frames captured after the switch (and of the new size) are
        // used, so no frame is masked or mapped with the other geometry.
        regionPending = true
        filterGeneration &+= 1
        rateUpdateGeneration &+= 1
        cancelPending(resetPacer: true)
        let active = stardiveSampling
        s.updateConfiguration(configuration(for: next, stardive: active)) { [weak self] error in
            guard let self else { return }
            if let error {
                let ns = error as NSError
                ClientLogs.shared.log(.capture, level: .warning,
                                      "updateConfiguration failed for crop region domain=\(ns.domain) code=\(ns.code)")
            }
            let applied = mach_absolute_time()
            self.queue.async {
                if error == nil {
                    self.display = next
                    self.regionSince = applied
                    self.resetSurfaceDiffState()
                    self.appliedStarDive = active
                }
                self.regionPending = false
                self.applyStreamRateIfNeeded()
            }
        }
    }

    static func describe(_ g: DisplayGeometry) -> String {
        "\(Int(g.x)),\(Int(g.y)) \(Int(g.widthPt))x\(Int(g.heightPt))pt"
    }

    var lastWindowsLogged = ""

    /// Diagnostics: every window of `pid` (any layer, on screen or not), with
    /// the fields that decide whether the mask and crop (windowBounds) count it.
    static func regionWindows(pid: pid_t) -> String {
        guard let list = CGWindowListCopyWindowInfo([.optionAll, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]]
        else { return "?" }
        return list.compactMap { w -> String? in
            guard (w[kCGWindowOwnerPID as String] as? Int).map(pid_t.init) == pid,
                  let b = w[kCGWindowBounds as String] as? NSDictionary,
                  let r = CGRect(dictionaryRepresentation: b as CFDictionary), r.width >= 8, r.height >= 8 else { return nil }
            let layer = w[kCGWindowLayer as String] as? Int ?? -1
            let on = w[kCGWindowIsOnscreen as String] as? Bool ?? false
            let alpha = w[kCGWindowAlpha as String] as? Double ?? 1
            return "[layer \(layer) onscreen \(on) alpha \(alpha) \(Int(r.minX)),\(Int(r.minY)) \(Int(r.width))x\(Int(r.height))]"
        }.joined(separator: " ")
    }

    /// Capture-queue state for region switches (see refreshRegionIfDue).
    var regionPending = false
    var regionSince: UInt64 = 0

    /// The geometry `pb` was captured with, or nil when the frame may belong
    /// to a configuration other than the current one.
    func geometry(of pb: CVPixelBuffer, displayTime: UInt64?, maxEdge: Int? = nil,
                  fromSnapshot: Bool = false) -> DisplayGeometry? {
        if regionPending || movingTo != nil { return nil }
        if let t = displayTime, t < regionSince { return nil }
        let size = (CVPixelBufferGetWidth(pb), CVPixelBufferGetHeight(pb))
        // Snapshots have their own configuration. A display move can also
        // leave the stream mode unknown until the next update completes.
        let active = fromSnapshot ? stardiveSampling : (appliedStarDive ?? stardiveSampling)
        if size == frameSize(for: display, stardive: active, maxEdge: maxEdge) { return display }
        // SCStream can deliver the requested size before its completion handler.
        // On failure the last acknowledged size remains valid in either direction.
        if !fromSnapshot, maxEdge == nil, let pendingStarDive,
           size == frameSize(for: display, stardive: pendingStarDive, maxEdge: nil) {
            return display
        }
        return nil
    }

    /// The whole display, with StarDive's own windows left out except the
    /// drawing layer while the model may see its drawings (OwnWindowFilter).
    static func displayFilter(_ d: SCDisplay, content: SCShareableContent, includeOwn: Bool, me: pid_t) -> SCContentFilter {
        let layer = OwnWindows.drawLayer()
        let choice = OwnWindowFilter.choose(includeOwn: includeOwn, drawVisible: layer.visible, drawWindows: layer.ids)
        switch choice {
        case .excludeApp(let except):
            let own = content.applications.filter { $0.processID == me }
            let keep = content.windows.filter { except.contains($0.windowID) }
            return SCContentFilter(display: d, excludingApplications: own, exceptingWindows: keep)
        case .excludeWindows(let ids):
            return SCContentFilter(display: d, excludingWindows: content.windows.filter { ids.contains($0.windowID) })
        }
    }

    private var _drawObserver: NSObjectProtocol?
    var drawObserver: NSObjectProtocol? {
        get { stopLock.withLock { _drawObserver } }
        set { stopLock.withLock { _drawObserver = newValue } }
    }

    /// The drawing panels were rebuilt or the user hid or showed them to the
    /// model: rebuild the filter of a running full-display capture.
    func followDrawLayer(_ d: SCDisplay) {
        guard !stopped, drawObserver == nil else { return }
        let includeOwn = options.includeOwnWindows
        let observer = NotificationCenter.default.addObserver(forName: DrawOverlayController.windowsChanged, object: nil,
                                                              queue: .main) { [weak self] _ in
            guard let self, !self.stopped, let s = self.stream else { return }
            Task {
                guard !self.stopped, let content = try? await self.options.checkedContent()
                else { return }
                let me = ProcessInfo.processInfo.processIdentifier
                let filter = Self.displayFilter(d, content: content, includeOwn: includeOwn, me: me)
                do {
                    try await s.updateContentFilter(filter)
                } catch {
                    let ns = error as NSError
                    ClientLogs.shared.log(.capture, level: .error,
                                          "updateContentFilter failed for draw layer domain=\(ns.domain) code=\(ns.code)")
                    return
                }
                self.queue.async {
                    guard !self.stopped else { return }
                    self.snapshotFilter = filter
                    self.filterGeneration &+= 1
                    self.cancelPending()
                }  // quiet-stream snapshots see the same windows
            }
        }
        let installed: Bool = stopLock.withLock {
            guard !_stopped, _drawObserver == nil else { return false }
            _drawObserver = observer
            return true
        }
        if !installed { NotificationCenter.default.removeObserver(observer) }
    }

    public func stop() {
        let (observer, s): (NSObjectProtocol?, SCStream?) = stopLock.withLock {
            _stopped = true
            _pendingToken &+= 1
            let o = _drawObserver
            _drawObserver = nil
            let st = _stream
            _stream = nil
            return (o, st)
        }
        if let o = observer { NotificationCenter.default.removeObserver(o) }
        stopWatchdog()
        queue.async { [self] in
            rateUpdateGeneration &+= 1
            cancelPending(resetPacer: true)
        }
        Task { try? await s?.stopCapture() }
    }

    /// The target process instance this capture is bound to (nil without a target app).
    private var _bound: ProcessIdentity?
    var bound: ProcessIdentity? {
        get { stopLock.withLock { _bound } }
        set { stopLock.withLock { _bound = newValue } }
    }

    /// Password fields to black out of every frame (SecureFieldMask): the
    /// shared app's in Private mode, the whole screen's otherwise. A held
    /// verdict sends nothing. Replaceable in tests.
    var secureFields: (SecureFieldMask.Scope) -> SecureFieldMask.Verdict = { SecureFieldMask.shared.verdict($0) }
    /// The last reason frames were held, so the log says it once per change.
    var lastHold: SecureFieldMask.Hold?
    /// When the current hold began (session clock), and whether it was
    /// reported: after `holdReportAfter` s of holding, `onHold` tells the
    /// session (reason, since), and again with nil once frames flow.
    var holdSince: Double?
    var holdReported: SecureFieldMask.Hold?
    var holdReportAfter = 2.0
    public var onHold: ((SecureFieldMask.Hold?, Double) -> Void)?
    /// The mask's own log lines go to this capturer's log.
    func wireMaskLog() {
        SecureFieldMask.shared.onLog = { [weak self] in self?.onLog?($0) }
    }
    public static let needsAccessibility = "StarDive needs Accessibility access to hide password fields, so no screen is sent until it is allowed in System Settings > Privacy & Security > Accessibility."

    /// The fields to mask, or nil when this frame is held.
    func maskFields(_ scope: SecureFieldMask.Scope) -> [CGRect]? {
        switch secureFields(scope) {
        case .mask(let fields):
            if lastHold != nil { onLog?("frames resumed: password fields can be hidden again") }
            lastHold = nil
            if holdReported != nil { onHold?(nil, holdSince ?? 0) }
            holdSince = nil
            holdReported = nil
            return fields
        case .hold(let why):
            cancelPending()
            cancelActionFallback()
            let now = self.now()
            let since = holdSince ?? now
            holdSince = since
            if now - since >= holdReportAfter, holdReported != why {
                holdReported = why
                onHold?(why, since)
            }
            if lastHold != why {
                lastHold = why
                onLog?(why.rawValue)
                if why == .noAccess { onError?(Self.needsAccessibility) }
            }
            return nil
        }
    }

    public func stream(_ stream: SCStream, didStopWithError error: Error) { streamStopped(error) }

    /// The system stopped the stream. The session starts a new capture; until
    /// then the watchdog must not take the dead stream's silence for a quiet
    /// screen and send pictures of its old display.
    func streamStopped(_ error: Error) {
        stopLock.withLock { _pendingToken &+= 1 }
        stopWatchdog()
        queue.async { [self] in
            filterGeneration &+= 1
            rateUpdateGeneration &+= 1
            cancelPending(resetPacer: true)
        }
        guard !stopped else { return }
        if let reason = ScreenCaptureInterruption.reason(for: error) {
            if onStop == nil { onError?(reason.message) }
        } else {
            onError?("capture stopped: \(error.localizedDescription)")
        }
        onStop?(error)
    }

    public func stream(_ stream: SCStream, didOutputSampleBuffer sb: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .screen else { return }
        guard sb.isValid, let pb = sb.imageBuffer else { return }
        let info = (CMSampleBufferGetSampleAttachmentsArray(sb, createIfNecessary: false) as? [[SCStreamFrameInfo: Any]])?.first
        let displayTime = (info?[.displayTime] as? NSNumber)?.uint64Value
        // When these pixels were on screen (an idle frame: nothing changed
        // since), so the brain can place the frame after an input it saw
        // posted even when the frame beats that input's acknowledgement.
        let captured = displayTime.flatMap { clock.at(hostTicks: $0) }
        let status = (info?[.status] as? Int).flatMap { SCFrameStatus(rawValue: $0) }
        process(pb, status: status, displayTime: displayTime, captured: captured)
    }

    // MARK: Quiet streams (public #1307)

    var snapshotPending = false
    private var lastRecovery: Double?
    var watchdog: DispatchSourceTimer?
    /// The stream's current content filter, for `snapshot`.
    var snapshotFilter: SCContentFilter?
    /// One fresh picture with the stream's own filter and `cfg`, or nil.
    /// Replaceable in tests.
    lazy var snapshot: (SCStreamConfiguration, @escaping (CVPixelBuffer?) -> Void) -> Void = { [weak self] cfg, done in
        guard let self, !self.stopped, let filter = self.snapshotFilter, self.options.preflight() else { return done(nil) }
        SCScreenshotManager.captureSampleBuffer(contentFilter: filter, configuration: cfg) { [weak self] sb, error in
            if let error {
                self?.handleSnapshotError(error)
            }
            done(sb?.imageBuffer)
        }
    }

    var captureLogger: ClientLogStore = .shared

    func handleSnapshotError(_ error: Error) {
        let ns = error as NSError
        if let interruption = ScreenCaptureInterruption.reason(for: error) {
            captureLogger.log(.capture, level: .error,
                              "screenshot capture interrupted kind=\(interruption.sharingCode) domain=\(ns.domain) code=\(ns.code)")
            onLog?("screenshot interrupted: \(interruption.sharingCode) (\(ns.domain) \(ns.code))")
            if !stopped {
                streamStopped(error)
            }
        } else {
            captureLogger.log(.capture, level: .error,
                              "screenshot capture failed domain=\(ns.domain) code=\(ns.code)")
            onLog?("screenshot failed: \(ns.domain) (\(ns.code))")
        }
    }

    private struct PendingInspect {
        var maxEdge: Int
        var region: [Int]?
        var inspectID: UInt32? = nil
    }

    private var pendingInspect: PendingInspect?

    private enum SnapshotKind {
        case quiet(afterHold: Bool)
        case trailing(bypassPace: Bool)
        case actionBoundary
        case inspect(PendingInspect)
    }

    /// Resolve a `0..1000` normalized `[x, y, w, h]` sub-region inside `area` into
    /// pixel-aligned top-left pixel bounds of a `(fullWidth, fullHeight)` capture buffer,
    /// Quartz point `subArea`, and authoritative normalized `cropRegion`.
    ///
    /// Implements Funnel-style hierarchical ROI framing:
    /// - For Funnel L0 -> L1 window-discovery requests (`reqW >= 45% && reqH >= 45%` of `area`),
    ///   resolves the topmost visible on-screen window in Z-order containing the focus center
    ///   (with edge-miss rescue for a preferred compact window or desktop near-miss). Non-fullscreen
    ///   windows (`< 72%` area) are framed deterministically as the complete window + uniform padding
    ///   (32px tile-aligned when fitting the 640-tile 1:1 budget so Brain can pass through zero-reencode),
    ///   guaranteeing identical coordinate mappings across consecutive steps. Maximized windows keep
    ///   the generous ~50% regional crop biased inside the window bounds.
    /// - For Funnel L1 -> L2 deep sub-region requests (`< 45%` on either axis), never re-expands back
    ///   out to the full window; preserves the requested sub-region size while trimming off-window waste.
    public static func resolveROIPixelBounds(
        fullWidth: Int,
        fullHeight: Int,
        area: DisplayGeometry,
        normRegion: [Int],
        windowBounds: [(x: Double, y: Double, w: Double, h: Double)] = [],
        visibleWindows: [VisibleWindow] = [],
        preferredPID: pid_t? = nil
    ) -> (pixelRect: CGRect, subArea: DisplayGeometry, cropRegion: [Double])? {
        guard normRegion.count == 4, fullWidth > 0, fullHeight > 0, area.widthPt > 0, area.heightPt > 0 else { return nil }
        let rx = normRegion[0], ry = normRegion[1], rw = normRegion[2], rh = normRegion[3]
        guard rx >= 0, ry >= 0, rx < 1000, ry < 1000, rw > 0, rh > 0, rw <= 1000, rh <= 1000 else { return nil }

        let areaWPx = Double(fullWidth)
        let areaHPx = Double(fullHeight)
        let nx1 = Double(rx)
        let ny1 = Double(ry)
        let nx2 = Double(min(1000, rx + rw))
        let ny2 = Double(min(1000, ry + rh))
        guard nx2 > nx1, ny2 > ny1 else { return nil }

        var px1 = floor((nx1 / 1000.0) * areaWPx)
        var py1 = floor((ny1 / 1000.0) * areaHPx)
        var px2 = ceil((nx2 / 1000.0) * areaWPx)
        var py2 = ceil((ny2 / 1000.0) * areaHPx)

        let minW = min(areaWPx, 32.0)
        let minH = min(areaHPx, 32.0)
        if px2 - px1 < minW {
            let cx = (px1 + px2) / 2.0
            px1 = floor(cx - minW / 2.0)
            px2 = px1 + minW
        }
        if py2 - py1 < minH {
            let cy = (py1 + py2) / 2.0
            py1 = floor(cy - minH / 2.0)
            py2 = py1 + minH
        }
        if px1 < 0 { px2 -= px1; px1 = 0 }
        if py1 < 0 { py2 -= py1; py1 = 0 }
        if px2 > areaWPx { px1 -= (px2 - areaWPx); px2 = areaWPx }
        if py2 > areaHPx { py1 -= (py2 - areaHPx); py2 = areaHPx }
        px1 = max(0, px1)
        py1 = max(0, py1)
        px2 = min(areaWPx, max(px1 + 1, px2))
        py2 = min(areaHPx, max(py1 + 1, py2))

        let allWindows: [VisibleWindow] = !visibleWindows.isEmpty
            ? visibleWindows
            : windowBounds.map { VisibleWindow(pid: 0, x: $0.x, y: $0.y, w: $0.w, h: $0.h) }

        if !allWindows.isEmpty {
            let centerX = (px1 + px2) / 2.0
            let centerY = (py1 + py2) / 2.0
            let scaleX = areaWPx / area.widthPt
            let scaleY = areaHPx / area.heightPt
            let totalArea = max(1.0, areaWPx * areaHPx)

            struct ClippedWin {
                let pid: pid_t
                let x1: Double
                let y1: Double
                let x2: Double
                let y2: Double
                var w: Double { x2 - x1 }
                var h: Double { y2 - y1 }
                let areaFrac: Double
            }

            let clipped: [ClippedWin] = allWindows.compactMap { win in
                guard win.w > 0, win.h > 0,
                      [win.x, win.y, win.w, win.h].allSatisfy(\.isFinite) else { return nil }
                let wx1 = max(0.0, floor((win.x - area.x) * scaleX))
                let wy1 = max(0.0, floor((win.y - area.y) * scaleY))
                let wx2 = min(areaWPx, ceil((win.x + win.w - area.x) * scaleX))
                let wy2 = min(areaHPx, ceil((win.y + win.h - area.y) * scaleY))
                guard wx2 - wx1 >= 32.0, wy2 - wy1 >= 32.0 else { return nil }
                return ClippedWin(
                    pid: win.pid, x1: wx1, y1: wy1, x2: wx2, y2: wy2,
                    areaFrac: ((wx2 - wx1) * (wy2 - wy1)) / totalArea
                )
            }

            func biasAxis(_ lo: inout Double, _ hi: inout Double, winLo: Double, winHi: Double, limit: Double) {
                let roiLen = hi - lo
                let winLen = winHi - winLo
                if winLen <= roiLen {
                    let pad = min(12.0, floor((roiLen - winLen) / 2.0))
                    let targetLo = max(0.0, winLo - pad)
                    let targetHi = min(limit, winHi + pad)
                    if lo > targetLo {
                        lo = targetLo
                        hi = lo + roiLen
                    } else if hi < targetHi {
                        hi = targetHi
                        lo = hi - roiLen
                    }
                } else {
                    if lo < winLo {
                        lo = winLo
                        hi = lo + roiLen
                    } else if hi > winHi {
                        hi = winHi
                        lo = hi - roiLen
                    }
                }
                if lo < 0.0 { hi -= lo; lo = 0.0 }
                if hi > limit { lo -= (hi - limit); hi = limit }
                lo = max(0.0, floor(lo))
                hi = min(limit, max(lo + 1.0, ceil(hi)))
            }

            func isNonFullscreen(_ w: ClippedWin) -> Bool {
                w.areaFrac < 0.72 && !(w.w >= areaWPx * 0.88 && w.h >= areaHPx * 0.85)
            }

            func distancePt(_ x: Double, _ y: Double, to w: ClippedWin) -> Double {
                let dx = max(0.0, max(w.x1 - x, x - w.x2)) / max(1e-6, scaleX)
                let dy = max(0.0, max(w.y1 - y, y - w.y2)) / max(1e-6, scaleY)
                return hypot(dx, dy)
            }

            // Compare before pixel rounding so a narrow request stays narrow.
            let isWindowSnapRequest = nx2 - nx1 >= 450 && ny2 - ny1 >= 450

            if isWindowSnapRequest {
                let directIdx = clipped.firstIndex {
                    centerX >= $0.x1 && centerX <= $0.x2 && centerY >= $0.y1 && centerY <= $0.y2
                }
                var chosen: ClippedWin? = directIdx.map { clipped[$0] }
                let edgeClamped = (px1 <= 0.0) || (px2 >= areaWPx) || (py1 <= 0.0) || (py2 >= areaHPx)

                if let idx = directIdx {
                    if !isNonFullscreen(clipped[idx]), let pref = preferredPID, pref > 0 {
                        // Rough click missed a preferred (frontmost/opened) compact window's edge onto
                        // the maximized background window behind it: rescue to the foreground compact window.
                        let foregroundCompact = clipped[0..<idx].filter { $0.pid == pref && $0.areaFrac < 0.50 }
                        if let near = foregroundCompact.first(where: { distancePt(centerX, centerY, to: $0) <= 48.0 }) {
                            chosen = near
                        } else if edgeClamped,
                                  let inside = foregroundCompact.first(where: {
                                      let wcx = ($0.x1 + $0.x2) / 2.0
                                      let wcy = ($0.y1 + $0.y2) / 2.0
                                      return wcx >= px1 && wcx <= px2 && wcy >= py1 && wcy <= py2
                                  }) {
                            chosen = inside
                        }
                    }
                } else {
                    // Rough click landed on desktop: rescue to nearest non-fullscreen window within 48pt.
                    if let near = clipped
                        .filter({ isNonFullscreen($0) && distancePt(centerX, centerY, to: $0) <= 48.0 })
                        .min(by: { distancePt(centerX, centerY, to: $0) < distancePt(centerX, centerY, to: $1) }) {
                        chosen = near
                    }
                }

                if let win = chosen {
                    if isNonFullscreen(win) {
                        let padPx = min(24.0, max(12.0, (8.0 * max(scaleX, scaleY)).rounded()))
                        let winPadX1 = max(0.0, floor(win.x1 - padPx))
                        let winPadY1 = max(0.0, floor(win.y1 - padPx))
                        let winPadX2 = min(areaWPx, ceil(win.x2 + padPx))
                        let winPadY2 = min(areaHPx, ceil(win.y2 + padPx))
                        let paddedW = max(32.0, winPadX2 - winPadX1)
                        let paddedH = max(32.0, winPadY2 - winPadY1)

                        // Preserve the shared display's aspect ratio (e.g. ~1.54:1 on 16:10, ~1.78:1 on 16:9)
                        // with a 620-tile 1:1 minimum floor so Realtime video streams locked to the initial
                        // landscape cruise grid never center-crop, pillarbox, or stretch portrait windows,
                        // while still enclosing 100% of the window deterministically with zero clipping.
                        let screenAR = areaWPx / max(1.0, areaHPx)
                        let minNativePixels = 620.0 * 1024.0
                        let floorW = min(areaWPx, ceil(sqrt(minNativePixels * screenAR)))
                        let floorH = min(areaHPx, ceil(sqrt(minNativePixels / max(0.1, screenAR))))
                        let targetW = min(areaWPx, max(floorW, max(paddedW, ceil(paddedH * screenAR))))
                        let targetH = min(areaHPx, max(floorH, max(paddedH, ceil(paddedW / max(0.1, screenAR)))))
                        let wcx = (winPadX1 + winPadX2) / 2.0
                        let wcy = (winPadY1 + winPadY2) / 2.0
                        var fx1 = floor(wcx - targetW / 2.0)
                        var fx2 = fx1 + targetW
                        if fx1 < 0.0 { fx2 -= fx1; fx1 = 0.0 }
                        if fx2 > areaWPx { fx1 -= (fx2 - areaWPx); fx2 = areaWPx }
                        var fy1 = floor(wcy - targetH / 2.0)
                        var fy2 = fy1 + targetH
                        if fy1 < 0.0 { fy2 -= fy1; fy1 = 0.0 }
                        if fy2 > areaHPx { fy1 -= (fy2 - areaHPx); fy2 = areaHPx }

                        px1 = max(0.0, floor(fx1))
                        py1 = max(0.0, floor(fy1))
                        px2 = min(areaWPx, max(px1 + 1.0, ceil(fx2)))
                        py2 = min(areaHPx, max(py1 + 1.0, ceil(fy2)))
                    } else {
                        biasAxis(&px1, &px2, winLo: win.x1, winHi: win.x2, limit: areaWPx)
                        biasAxis(&py1, &py2, winLo: win.y1, winHi: win.y2, limit: areaHPx)
                    }
                }
            } else if let win = clipped.first(where: {
                centerX >= $0.x1 && centerX <= $0.x2 && centerY >= $0.y1 && centerY <= $0.y2
            }) {
                // Funnel L1 -> L2 sub-region or explicit narrow inspect box: never re-expand to full window;
                // only trim off-window waste while keeping exact requested sub-region size.
                biasAxis(&px1, &px2, winLo: win.x1, winHi: win.x2, limit: areaWPx)
                biasAxis(&py1, &py2, winLo: win.y1, winHi: win.y2, limit: areaHPx)
            }
        }

        let subArea = DisplayGeometry(
            id: area.id,
            x: area.x + (px1 * area.widthPt) / areaWPx,
            y: area.y + (py1 * area.heightPt) / areaHPx,
            widthPt: ((px2 - px1) * area.widthPt) / areaWPx,
            heightPt: ((py2 - py1) * area.heightPt) / areaHPx,
            scale: area.scale
        )
        let cropRegion: [Double] = [
            (px1 / areaWPx) * 1000.0,
            (py1 / areaHPx) * 1000.0,
            ((px2 - px1) / areaWPx) * 1000.0,
            ((py2 - py1) / areaHPx) * 1000.0,
        ]
        return (CGRect(x: px1, y: py1, width: px2 - px1, height: py2 - py1), subArea, cropRegion)
    }

    /// Resolve a `0..1000` normalized `[x, y, w, h]` sub-region inside `area` into
    /// pixel-aligned screen points and the authoritative normalized `cropRegion`
    /// actually captured. Never widens beyond `area`.
    public static func resolveROISubrect(
        area: DisplayGeometry,
        normRegion: [Int]
    ) -> (subArea: DisplayGeometry, cropRegion: [Double])? {
        let scale = max(1.0, area.scale)
        let fullW = max(1, Int((area.widthPt * scale).rounded()))
        let fullH = max(1, Int((area.heightPt * scale).rounded()))
        guard let resolved = resolveROIPixelBounds(fullWidth: fullW, fullHeight: fullH, area: area, normRegion: normRegion) else {
            return nil
        }
        return (resolved.subArea, resolved.cropRegion)
    }

    /// Capture one fresh frame at up to `maxEdge` pixels on its long edge
    /// (or native physical pixels of `region` when supplied) through the current
    /// content filter, mask and geometry checks.
    func requestInspectSnapshot(maxEdge: Int, region: [Int]? = nil, inspectID: UInt32? = nil) {
        let clamped = min(max(maxEdge, options.maxEdge), 4096)
        queue.async { [weak self] in
            guard let self, !self.stopped, self.lastHold == nil else { return }
            self.refreshRegionIfDue()
            self.requestSnapshot(.inspect(PendingInspect(maxEdge: clamped, region: region, inspectID: inspectID)))
        }
    }

    /// A quiet stream can go silent or keep delivering empty samples. Only a
    /// frame actually sent satisfies the heartbeat. Take a fresh snapshot
    /// through the same filter, geometry checks and mask on the capture queue.
    func quietTick(afterHold: Bool = false) {
        if !afterHold, movingTo != nil {
            refreshRegionIfDue()
            return
        }
        requestSnapshot(.quiet(afterHold: afterHold))
    }

    private func requestSnapshot(_ kind: SnapshotKind) {
        guard !stopped, !snapshotPending, !regionPending, movingTo == nil else {
            if snapshotPending, !stopped, !regionPending, movingTo == nil {
                switch kind {
                case .inspect(var request):
                    if let region = request.region {
                        guard Self.resolveROISubrect(area: display, normRegion: region) != nil else { return }
                    } else if let existing = pendingInspect, existing.region == nil {
                        request.maxEdge = max(existing.maxEdge, request.maxEdge)
                    }
                    // The ID travels with the selected request, never with the latest callback.
                    pendingInspect = request
                case .trailing(let bypassPace) where stardiveSampling:
                    if var intent = trailing {
                        intent.snapshotQueued = true
                        intent.bypassPace = intent.bypassPace || bypassPace
                        trailing = intent
                    }
                case .actionBoundary:
                    actionSnapshotQueued = pacer.hasActionBoundary
                case .quiet, .trailing:
                    break
                }
            }
            return
        }
        let asked = now()
        let inspectMaxEdge: Int?
        let captureArea = display
        var resolvedROI: (surfaceArea: DisplayGeometry, normRegion: [Int], nativeEdge: Int, outputMaxEdge: Int)? = nil
        switch kind {
        case .quiet(let afterHold):
            inspectMaxEdge = nil
            if afterHold {
                // The frame that cleared the hold was captured before the new
                // grant. Request fresh pixels, without a loop on a flapping hold.
                if let lastRecovery, asked - lastRecovery < max(1, options.heartbeat) { return }
                lastRecovery = asked
            } else {
                guard trailing == nil, asked - lastSent >= options.heartbeat else { return }
            }
        case .trailing:
            inspectMaxEdge = nil
            guard stardiveSampling, trailing != nil else { return }
        case .actionBoundary:
            inspectMaxEdge = nil
            guard pacer.actionBoundarySatisfied(by: asked) else { return }
        case .inspect(let request):
            guard lastHold == nil else { return }
            let maxEdge = request.maxEdge
            if let region = request.region {
                guard Self.resolveROISubrect(area: display, normRegion: region) != nil else { return }
                // Capture the full shared surface at native physical resolution (.best) and
                // crop exact pixels on GPU via CIImage, avoiding ScreenCaptureKit sourceRect
                // scaling/letterbox/offset discrepancies across macOS versions.
                let nativeEdge = min(8192, max(maxEdge, Int(ceil(max(display.widthPt, display.heightPt) * max(1.0, display.scale)))))
                inspectMaxEdge = nativeEdge
                resolvedROI = (display, region, nativeEdge, maxEdge)
            } else {
                inspectMaxEdge = maxEdge
            }
        }
        snapshotPending = true
        let generation = filterGeneration
        let sampleGen = completeGeneration
        let sentSeq = seq
        let token = pendingToken
        snapshot(configuration(for: captureArea, maxEdge: inspectMaxEdge)) { [weak self] pb in
            guard let self else { return }
            self.queue.async {
                self.snapshotPending = false
                let retryInspect = self.pendingInspect
                self.pendingInspect = nil
                let retryTrailing = self.trailing?.snapshotQueued == true
                let retryBypass = self.trailing?.bypassPace == true
                if retryTrailing {
                    self.trailing?.snapshotQueued = false
                }
                let retryAction = self.actionSnapshotQueued
                self.actionSnapshotQueued = false
                defer {
                    if !self.stopped, !self.snapshotPending, !self.regionPending, self.movingTo == nil {
                        if let req = retryInspect, self.lastHold == nil {
                            self.requestSnapshot(.inspect(req))
                            if self.snapshotPending {
                                if retryAction, self.pacer.hasActionBoundary {
                                    self.actionSnapshotQueued = true
                                }
                                if self.stardiveSampling, retryTrailing, self.trailing != nil {
                                    self.trailing?.snapshotQueued = true
                                }
                            }
                        } else if retryAction, self.pacer.hasActionBoundary, self.lastHold == nil {
                            self.requestSnapshot(.actionBoundary)
                            if self.snapshotPending, self.stardiveSampling, retryTrailing, self.trailing != nil {
                                self.trailing?.snapshotQueued = true
                            }
                        } else if self.stardiveSampling, retryTrailing, self.trailing != nil {
                            self.requestSnapshot(.trailing(bypassPace: retryBypass))
                        }
                    }
                }
                guard let pb else {
                    if case .trailing = kind, self.completeGeneration == sampleGen, !retryTrailing {
                        self.cancelPending()
                    }
                    return
                }
                guard !self.stopped, self.filterGeneration == generation else { return }
                // An older stream callback may arrive while a snapshot is in flight.
                // Unknown timing can veto a late snapshot but cannot prove freshness.
                switch kind {
                case .inspect(let request):
                    guard self.lastHold == nil else { return }
                    if let roi = resolvedROI {
                        guard !self.regionPending, self.movingTo == nil, self.display == roi.surfaceArea else { return }
                        let fullW = CVPixelBufferGetWidth(pb), fullH = CVPixelBufferGetHeight(pb)
                        let expected = self.frameSize(for: roi.surfaceArea, stardive: self.stardiveSampling, maxEdge: roi.nativeEdge)
                        guard (fullW, fullH) == expected else { return }
                        let preferredPID: pid_t? = self.bound?.pid ?? self.frontmostAppPID()
                        let roiWindows: [VisibleWindow] = {
                            if let id = self.bound {
                                return self.appWindows(id.pid).map {
                                    VisibleWindow(pid: id.pid, x: $0.x, y: $0.y, w: $0.w, h: $0.h)
                                }
                            }
                            let visible = self.onScreenWindows()
                            if !visible.isEmpty { return visible }
                            if let pid = preferredPID {
                                return self.appWindows(pid).map {
                                    VisibleWindow(pid: pid, x: $0.x, y: $0.y, w: $0.w, h: $0.h)
                                }
                            }
                            return []
                        }()
                        guard let bounds = Self.resolveROIPixelBounds(
                            fullWidth: fullW, fullHeight: fullH, area: roi.surfaceArea, normRegion: roi.normRegion,
                            visibleWindows: roiWindows, preferredPID: preferredPID
                        ) else { return }
                        self.emitROISnapshot(pb, fullWidth: fullW, fullHeight: fullH,
                                             pixelRect: bounds.pixelRect, outputMaxEdge: roi.outputMaxEdge,
                                             surfaceArea: roi.surfaceArea, subArea: bounds.subArea,
                                             cropRegion: bounds.cropRegion, captured: asked, inspectID: request.inspectID)
                    } else {
                        self.process(pb, status: nil, displayTime: nil, captured: asked,
                                     afterHold: false, fromSnapshot: true, bypassPace: true, maxEdge: request.maxEdge)
                    }
                case .actionBoundary:
                    guard self.pendingToken == token, self.lastHold == nil,
                          self.seq == sentSeq || self.deliveryFloor < asked,
                          self.pacer.actionBoundarySatisfied(by: asked) else { return }
                    self.process(pb, status: nil, displayTime: nil, captured: asked, fromSnapshot: true)
                case .quiet(let afterHold):
                    guard self.lastSent < asked, self.completeGeneration == sampleGen else { return }
                    self.process(pb, status: nil, displayTime: nil, captured: asked, afterHold: afterHold, fromSnapshot: true)
                case .trailing(let bypassPace):
                    guard self.lastSent < asked, self.completeGeneration == sampleGen else { return }
                    guard self.stardiveSampling, self.pendingToken == token, self.trailing != nil else { return }
                    self.cancelPending()
                    self.process(pb, status: nil, displayTime: nil, captured: asked,
                                 afterHold: false, fromSnapshot: true, bypassPace: bypassPace)
                }
            }
        }
    }

    /// Crop and emit one on-demand native physical-pixel ROI snapshot on GPU without
    /// altering the full-surface frame gate, tile-diff baseline, or causal action pacing.
    private func emitROISnapshot(_ pb: CVPixelBuffer, fullWidth: Int, fullHeight: Int,
                                 pixelRect: CGRect, outputMaxEdge: Int,
                                 surfaceArea: DisplayGeometry, subArea: DisplayGeometry,
                                 cropRegion: [Double], captured: Double, inspectID: UInt32?) {
        guard !stopped else { return }
        let cropW = max(1, Int(pixelRect.width.rounded()))
        let cropH = max(1, Int(pixelRect.height.rounded()))
        // CoreImage origin is bottom-left; pixelRect uses top-left screen pixel coordinates.
        let ciRect = CGRect(
            x: pixelRect.minX,
            y: Double(fullHeight) - pixelRect.maxY,
            width: Double(cropW),
            height: Double(cropH)
        )
        var cropped = CIImage(cvPixelBuffer: pb)
            .cropped(to: ciRect)
            .transformed(by: CGAffineTransform(translationX: -ciRect.minX, y: -ciRect.minY))
        let longEdge = max(cropW, cropH)
        let outW: Int
        let outH: Int
        if longEdge > outputMaxEdge {
            let k = Double(outputMaxEdge) / Double(longEdge)
            outW = max(1, Int((Double(cropW) * k).rounded()))
            outH = max(1, Int((Double(cropH) * k).rounded()))
            cropped = cropped
                .transformed(by: CGAffineTransform(scaleX: Double(outW) / Double(cropW),
                                                   y: Double(outH) / Double(cropH)))
                .cropped(to: CGRect(x: 0, y: 0, width: outW, height: outH))
        } else {
            outW = cropW
            outH = cropH
        }
        let jpegQuality = max(options.jpegQuality, options.inspectJPEGQuality)
        let jpeg: Data?
        var windows: Int?
        if options.guardsFrames {
            guard let id = bound, boundAlive(id), let fields = maskFields(.app(id.pid)) else { return }
            let rects = CaptureSource.maskRects(windows: appWindows(id.pid), mapping: Mapping(shotW: outW, shotH: outH, display: subArea))
            guard !rects.isEmpty else { return }
            framesEncoded += 1
            let image = Self.redacted(cropped, fields: fields, width: outW, height: outH, area: subArea)
            guard let out = Self.jpeg(Self.masked(image, rects: rects, height: outH), quality: jpegQuality, context: ci) else { return }
            windows = rects.count
            jpeg = out
            guard boundAlive(id) else { return }
        } else {
            guard let fields = maskFields(.screen(front: Apps.frontmost?.processIdentifier)) else { return }
            framesEncoded += 1
            let image = Self.redacted(cropped, fields: fields, width: outW, height: outH, area: subArea)
            jpeg = Self.jpeg(image, quality: jpegQuality, context: ci)
        }
        guard let jpeg, !stopped else { return }
        seq &+= 1
        let ts = now()
        framesSent += 1
        onFrame(CapturedFrame(jpeg: jpeg, seq: seq, ts: ts, width: outW, height: outH,
                              display: surfaceArea, changedRect: nil,
                              cropped: surfaceArea != fullDisplay, windows: windows,
                              captured: captured, cropRegion: cropRegion, inspectID: inspectID))
    }

    func startWatchdog() {
        let t = DispatchSource.makeTimerSource(queue: queue)
        t.schedule(deadline: .now() + options.heartbeat, repeating: max(0.1, options.heartbeat / 2))
        t.setEventHandler { [weak self] in self?.quietTick() }
        t.resume()
        watchdog = t
    }

    func stopWatchdog() {
        queue.async { [self] in
            watchdog?.cancel()
            watchdog = nil
        }
    }

    private func sampleGrid(_ pb: CVPixelBuffer, width: Int, height: Int) -> [UInt8]? {
        CVPixelBufferLockBaseAddress(pb, .readOnly)
        defer { CVPixelBufferUnlockBaseAddress(pb, .readOnly) }
        return CVPixelBufferGetBaseAddress(pb).map {
            FrameGate.grid(bytes: $0, width: width, height: height, bytesPerRow: CVPixelBufferGetBytesPerRow(pb), color: true)
        }
    }

    /// Resample the whole cell footprint, not a single pixel whose phase
    /// changes with capture size. Keep the dense RGB lattice for small icons.
    private func filteredGrid(_ pb: CVPixelBuffer) -> [UInt8]? {
        guard CVPixelBufferLockBaseAddress(pb, .readOnly) == kCVReturnSuccess else { return nil }
        defer { CVPixelBufferUnlockBaseAddress(pb, .readOnly) }
        guard let base = CVPixelBufferGetBaseAddress(pb) else { return nil }
        var src = vImage_Buffer(data: base, height: vImagePixelCount(CVPixelBufferGetHeight(pb)),
                                width: vImagePixelCount(CVPixelBufferGetWidth(pb)), rowBytes: CVPixelBufferGetBytesPerRow(pb))
        let w = FrameGate.cols, h = FrameGate.rows
        var pixels = [UInt32](repeating: 0, count: w * h)
        return pixels.withUnsafeMutableBytes { bytes in
            var dst = vImage_Buffer(data: bytes.baseAddress, height: vImagePixelCount(h),
                                    width: vImagePixelCount(w), rowBytes: w * 4)
            let scaleFlags = vImage_Flags(kvImageHighQualityResampling | kvImageDoNotTile)
            guard vImageScale_ARGB8888(&src, &dst, nil, scaleFlags) == kvImageNoError else { return nil }
            // A one-pixel edge rounding difference can shift a cell mean by
            // ~40/255 at 5 px per cell. Average adjacent cells only across scales.
            var smoothed = [UInt32](repeating: 0, count: w * h)
            return smoothed.withUnsafeMutableBytes { output in
                var box = vImage_Buffer(data: output.baseAddress, height: dst.height, width: dst.width, rowBytes: dst.rowBytes)
                let flags = vImage_Flags(kvImageEdgeExtend | kvImageDoNotTile)
                guard vImageBoxConvolve_ARGB8888(&dst, &box, nil, 0, 0, 3, 3, nil, flags) == kvImageNoError,
                      let data = box.data else { return nil }
                return FrameGate.grid(bytes: data, width: w, height: h, bytesPerRow: box.rowBytes, color: true)
            }
        }
    }

    /// One picture from the stream or a quiet-stream snapshot. `status` nil:
    /// a complete frame.
    func process(_ pb: CVPixelBuffer, status: SCFrameStatus?, displayTime: UInt64?, captured: Double?,
                 afterHold: Bool = false, fromSnapshot: Bool = false, bypassPace: Bool = false,
                 maxEdge: Int? = nil) {
        guard !stopped else { return }
        refreshRegionIfDue()
        // This frame's own geometry: masking and mapping never use another config's.
        guard let area = geometry(of: pb, displayTime: displayTime, maxEdge: maxEdge, fromSnapshot: fromSnapshot) else { return }
        if (stardiveSampling || pacer.hasActionBoundary), maxEdge == nil, let captured, captured < deliveryFloor { return }
        // A rejected or in-flight rate decrease can leave a 30 Hz stream
        // feeding ordinary capture. Cap work locally until the change lands.
        if !stardiveSampling, maxEdge == nil, !afterHold, !pacer.actionBoundarySatisfied(by: captured),
           rateUpdatePending || appliedStarDive != false,
           now() - max(lastSent, lastEmitAttempt) < stardiveMinSendInterval { return }
        // Idle means unchanged from the stream, which may differ from a snapshot.
        if let status, status != .complete, !(status == .idle && awaitingCruise) {
            if status != .idle { return }
            heartbeatIfDue(pb, area: area, captured: captured)
            return
        }
        if !fromSnapshot && status != .idle { completeGeneration &+= 1 }
        framesSeen += 1
        let w = CVPixelBufferGetWidth(pb), h = CVPixelBufferGetHeight(pb)
        guard let grid = sampleGrid(pb, width: w, height: h) else { return }
        let inspect = maxEdge != nil
        var transitionGrid: [UInt8]?
        var changed: [Int]?
        if (inspect || awaitingCruise), let previous = lastSurfaceGrid {
            var transition = FrameGate()
            if previous.width != w || previous.height != h {
                if let before = previous.filtered, let filtered = filteredGrid(pb) {
                    transitionGrid = filtered
                    transition.threshold = 16
                    transition.commit(before)
                    changed = transition.diff(filtered, width: w, height: h)
                } else {
                    transitionGrid = filteredGrid(pb)
                    changed = [0, 0, w, h]
                }
            } else {
                transition.commit(previous.samples)
                changed = transition.diff(grid, width: w, height: h)
            }
        }
        var precomputedTileDiff: TileDiffResult?
        var precomputedFields: [CGRect]?
        var precomputedRects: [[Int]]?
        if inspect && lastSurfaceGrid == nil {
            changed = [0, 0, w, h]
        } else if !inspect && changed == nil {
            // A snapshot may be the first image showing a real change. Compare
            // with the cruise baseline too, so a later revert cannot be lost.
            changed = gate.diff(grid, width: w, height: h)
            let recentProbe = max(lastSent, max(lastEmitAttempt, lastLosslessProbeAt))
            let canProbeLosslessDiff = !stardiveSampling
                || pacer.hasActionBoundary
                || (recentProbe < 0)
                || (now() - recentProbe >= stardiveMinSendInterval)
            if changed == nil && canProbeLosslessDiff && lastHold == nil && options.emitTileGrid {
                lastLosslessProbeAt = now()
                if let probed = computeTileDiffIfAllowed(pb, width: w, height: h, area: area) {
                    precomputedTileDiff = probed.diff
                    precomputedFields = probed.fields
                    precomputedRects = probed.rects
                    if let rect = probed.diff.changedRect {
                        changed = rect
                    }
                } else if lastHold != nil {
                    // maskFields just entered hold on this sample; avoid polling AX a second
                    // time on the same frame via emit().
                    lastEmitAttempt = now()
                    return
                }
            }
            if awaitingCruise && changed == nil {
                awaitingCruise = false
                // Idle heartbeats must carry the returning cruise geometry.
                if let transitionGrid {
                    lastSurfaceGrid = FrameLumaGrid(cols: FrameGate.cols, rows: FrameGate.rows, width: w, height: h,
                                                   samples: grid, filtered: transitionGrid)
                }
            }
        }
        if inspect {
            cancelPending()
            emitCommitted(pb, width: w, height: h, changed: changed ?? [], area: area, captured: captured,
                          grid: grid, filtered: transitionGrid, inspect: true)
            return
        }
        let currentTime = now()
        if !stardiveSampling {
            let hitAction = pacer.actionBoundarySatisfied(by: captured)
            if afterHold || hitAction || changed != nil || currentTime - lastSent >= options.heartbeat {
                if afterHold {
                    pacer.reset()
                    cancelActionFallback()
                } else if pacer.hasActionBoundary {
                    pacer.noteSent(captured: captured)
                    if !pacer.hasActionBoundary { cancelActionFallback() }
                }
                // An empty rect marks a heartbeat: same picture, nothing to re-check.
                emitCommitted(pb, width: w, height: h, changed: changed ?? [], area: area, captured: captured, grid: grid,
                              filtered: transitionGrid, precomputedTileDiff: precomputedTileDiff,
                              precomputedFields: precomputedFields, precomputedRects: precomputedRects)
            }
            return
        }
        pacer.minInterval = stardiveMinSendInterval
        let flushNow = bypassPace || (trailing?.bypassPace == true)
        if flushNow, let changed {
            pacer.noteSent(captured: captured, changedAt: currentTime)
            cancelPending()
            emitCommitted(pb, width: w, height: h, changed: changed, area: area, captured: captured,
                          grid: grid, filtered: transitionGrid, precomputedTileDiff: precomputedTileDiff,
                          precomputedFields: precomputedFields, precomputedRects: precomputedRects)
            return
        }
        switch pacer.onSample(changed: changed != nil, now: currentTime, lastSent: lastSent,
                              lastAttempt: lastEmitAttempt, heartbeat: options.heartbeat,
                              captured: captured, afterHold: afterHold) {
        case .sendNow:
            cancelPending()
            emitCommitted(pb, width: w, height: h, changed: changed ?? [], area: area, captured: captured,
                          grid: grid, filtered: transitionGrid, precomputedTileDiff: precomputedTileDiff,
                          precomputedFields: precomputedFields, precomputedRects: precomputedRects)
        case .deferUntil(let delay):
            // Never retain an unmasked pixel buffer across frames; only record a
            // recapture intent, and do not arm one while frames are held.
            if lastHold != nil {
                cancelPending()
                return
            }
            if var existing = trailing {
                existing.observedAt = captured
                trailing = existing
            } else {
                trailing = TrailingIntent(observedAt: captured)
            }
            schedulePendingFlush(after: delay)
        case .skip(let clearPending):
            if clearPending { cancelPending() }
        }
    }

    /// True when normal cruise, StarDive tile-aligned cruise, and inspect snapshots
    /// can emit different pixel dimensions for `area`.
    func canChangeScale(for area: DisplayGeometry) -> Bool {
        let normal = Mapping.frameSize(widthPt: area.widthPt, heightPt: area.heightPt,
                                       scale: area.scale, maxEdge: options.maxEdge)
        let maxInspect = Mapping.frameSize(widthPt: area.widthPt, heightPt: area.heightPt,
                                           scale: area.scale, maxEdge: max(options.maxEdge, 4096))
        if normal != maxInspect { return true }
        let stardive = Mapping.alignedFrameSize(widthPt: area.widthPt, heightPt: area.heightPt, scale: area.scale)
        return stardive != normal
    }

    private func computeTileDiffIfAllowed(
        _ pb: CVPixelBuffer,
        width: Int,
        height: Int,
        area: DisplayGeometry
    ) -> (diff: TileDiffResult, fields: [CGRect], rects: [[Int]]?)? {
        guard options.emitTileGrid, lastHold == nil else { return nil }
        if options.guardsFrames {
            guard let id = bound, boundAlive(id), let fields = maskFields(.app(id.pid)) else { return nil }
            let rects = CaptureSource.maskRects(
                windows: appWindows(id.pid),
                mapping: Mapping(shotW: width, shotH: height, display: area)
            )
            guard !rects.isEmpty else { return nil }
            let redacted = TilePixelRect.redactedRects(fields: fields, width: width, height: height, area: area)
            let allowed = TilePixelRect.allowedRects(rects: rects, width: width, height: height)
            guard let diff = tileDiffer.compute(pb, width: width, height: height, redacted: redacted, allowed: allowed) else {
                return nil
            }
            return (diff, fields, rects)
        } else {
            guard let fields = maskFields(.screen(front: Apps.frontmost?.processIdentifier)) else { return nil }
            let redacted = TilePixelRect.redactedRects(fields: fields, width: width, height: height, area: area)
            guard let diff = tileDiffer.compute(pb, width: width, height: height, redacted: redacted, allowed: nil) else {
                return nil
            }
            return (diff, fields, nil)
        }
    }

    private func emitCommitted(_ pb: CVPixelBuffer, width: Int, height: Int, changed: [Int],
                               area: DisplayGeometry, captured: Double?, grid: [UInt8],
                               filtered: [UInt8]? = nil, inspect: Bool = false,
                               precomputedTileDiff: TileDiffResult? = nil,
                               precomputedFields: [CGRect]? = nil,
                               precomputedRects: [[Int]]? = nil) {
        let canScale = canChangeScale(for: area)
        let filtered = filtered ?? (canScale ? filteredGrid(pb) : nil)
        guard !canScale || filtered != nil else { return }
        let quality = inspect ? max(options.jpegQuality, options.inspectJPEGQuality) : options.jpegQuality
        let before = seq
        lastEmitAttempt = now()
        let lumaGrid = FrameLumaGrid(cols: FrameGate.cols, rows: FrameGate.rows, width: width, height: height,
                                     samples: grid, filtered: filtered)
        emit(pb, width: width, height: height, changed: changed, area: area, captured: captured,
             lumaGrid: lumaGrid, quality: quality, precomputedTileDiff: precomputedTileDiff,
             precomputedFields: precomputedFields, precomputedRects: precomputedRects,
             commitTileDiff: !inspect)
        guard seq != before else { return }
        awaitingCruise = inspect
        lastSurfaceGrid = lumaGrid
        // Only a successfully sent cruise change can advance the point baseline.
        if !inspect && !changed.isEmpty { gate.commit(grid) }
    }

    func heartbeatIfDue(_ pb: CVPixelBuffer, area: DisplayGeometry, captured: Double? = nil) {
        let currentTime = now()
        let w = CVPixelBufferGetWidth(pb), h = CVPixelBufferGetHeight(pb)
        let matchingGrid = lastSurfaceGrid.flatMap { $0.width == w && $0.height == h ? $0 : nil }
        if pacer.consumeIdleBoundary(now: currentTime, captured: captured) {
            cancelPending()
            if let grid = sampleGrid(pb, width: w, height: h) {
                var changed = gate.diff(grid, width: w, height: h)
                var precomputed: TileDiffResult?
                var fields: [CGRect]?
                var rects: [[Int]]?
                let wasHeld = lastHold != nil
                if changed == nil, !wasHeld, options.emitTileGrid {
                    if let probed = computeTileDiffIfAllowed(pb, width: w, height: h, area: area) {
                        precomputed = probed.diff
                        fields = probed.fields
                        rects = probed.rects
                        if let rect = probed.diff.changedRect { changed = rect }
                    } else if lastHold != nil {
                        lastEmitAttempt = currentTime
                        return
                    }
                }
                emitCommitted(pb, width: w, height: h, changed: changed ?? [], area: area, captured: captured,
                              grid: grid, precomputedTileDiff: precomputed,
                              precomputedFields: fields, precomputedRects: rects)
            } else {
                lastEmitAttempt = currentTime
                emit(pb, width: w, height: h, changed: [], area: area, captured: captured, lumaGrid: matchingGrid)
            }
            return
        }
        if !stardiveSampling {
            guard currentTime - lastSent >= options.heartbeat else { return }
            lastEmitAttempt = currentTime
            emit(pb, width: w, height: h, changed: [], area: area, captured: captured, lumaGrid: matchingGrid)
            return
        }
        let recentAttempt = max(lastSent, lastEmitAttempt)
        let paceElapsed = recentAttempt < 0 ? Double.infinity : max(0, currentTime - recentAttempt)
        guard paceElapsed >= stardiveMinSendInterval else { return }
        if trailing != nil {
            cancelPending()
            if let grid = sampleGrid(pb, width: w, height: h) {
                var changed = gate.diff(grid, width: w, height: h)
                var precomputed: TileDiffResult?
                var fields: [CGRect]?
                var rects: [[Int]]?
                let wasHeld = lastHold != nil
                if changed == nil, !wasHeld, options.emitTileGrid {
                    if let probed = computeTileDiffIfAllowed(pb, width: w, height: h, area: area) {
                        precomputed = probed.diff
                        fields = probed.fields
                        rects = probed.rects
                        if let rect = probed.diff.changedRect { changed = rect }
                    } else if lastHold != nil {
                        lastEmitAttempt = currentTime
                        return
                    }
                }
                if let changed {
                    pacer.noteSent(captured: captured, changedAt: currentTime)
                    if !pacer.hasActionBoundary { cancelActionFallback() }
                    emitCommitted(pb, width: w, height: h, changed: changed, area: area, captured: captured,
                                  grid: grid, precomputedTileDiff: precomputed,
                                  precomputedFields: fields, precomputedRects: rects)
                    return
                }
                if currentTime - lastSent >= options.heartbeat {
                    emitCommitted(pb, width: w, height: h, changed: [], area: area, captured: captured,
                                  grid: grid, precomputedTileDiff: precomputed,
                                  precomputedFields: fields, precomputedRects: rects)
                }
                return
            }
        }
        guard currentTime - lastSent >= options.heartbeat else { return }
        lastEmitAttempt = currentTime
        emit(pb, width: w, height: h, changed: [], area: area, captured: captured, lumaGrid: matchingGrid)
    }

    func emit(_ pb: CVPixelBuffer, width: Int, height: Int, changed: [Int]?, area: DisplayGeometry, captured: Double? = nil,
              lumaGrid: FrameLumaGrid? = nil, quality: Double? = nil, precomputedTileDiff: TileDiffResult? = nil,
              precomputedFields: [CGRect]? = nil, precomputedRects: [[Int]]? = nil, commitTileDiff: Bool = true) {
        guard !stopped else { return }
        let jpegQuality = quality ?? options.jpegQuality
        let jpeg: Data?
        var windows: Int?
        var tileDiff: TileDiffResult? = precomputedTileDiff
        if options.guardsFrames {
            // Private mode: only while the bound process instance is
            // alive, and only the pixels inside its own window rectangles,
            // whatever the capture filter returned. No window here: send nothing.
            guard let id = bound, boundAlive(id),
                  let fields = precomputedFields ?? maskFields(.app(id.pid)) else { return }
            let rects = precomputedRects ?? CaptureSource.maskRects(
                windows: appWindows(id.pid), mapping: Mapping(shotW: width, shotH: height, display: area)
            )
            guard !rects.isEmpty else { return }
            framesEncoded += 1
            let image = Self.redacted(CIImage(cvPixelBuffer: pb), fields: fields, width: width, height: height, area: area)
            guard let out = Self.jpeg(Self.masked(image, rects: rects, height: height), quality: jpegQuality, context: ci) else { return }
            windows = rects.count
            jpeg = out
            // The process may have exited while encoding: drop the frame.
            guard boundAlive(id) else { return }
            if options.emitTileGrid, tileDiff == nil {
                let redacted = TilePixelRect.redactedRects(fields: fields, width: width, height: height, area: area)
                let allowed = TilePixelRect.allowedRects(rects: rects, width: width, height: height)
                tileDiff = tileDiffer.compute(pb, width: width, height: height, redacted: redacted, allowed: allowed)
            }
        } else {
            guard let fields = precomputedFields ?? maskFields(.screen(front: Apps.frontmost?.processIdentifier)) else { return }
            framesEncoded += 1
            let image = Self.redacted(CIImage(cvPixelBuffer: pb), fields: fields, width: width, height: height, area: area)
            jpeg = Self.jpeg(image, quality: jpegQuality, context: ci)
            if options.emitTileGrid, tileDiff == nil, jpeg != nil, !stopped {
                let redacted = TilePixelRect.redactedRects(fields: fields, width: width, height: height, area: area)
                tileDiff = tileDiffer.compute(pb, width: width, height: height, redacted: redacted, allowed: nil)
            }
            if options.makePreview, let jpeg, !stopped {
                let ratio = min(1, 480 / Double(max(width, height)))
                let small = image.transformed(by: CGAffineTransform(scaleX: ratio, y: ratio))
                var preview: (Data, Int, Int)?
                if ratio < 1, let cg = ci.createCGImage(small, from: small.extent.integral),
                   let data = Self.jpeg(cg, quality: 0.55), data.count < jpeg.count {
                    preview = (data, cg.width, cg.height)
                }
                send(jpeg, width: width, height: height, changed: changed, area: area, windows: windows,
                     captured: captured, preview: preview, lumaGrid: lumaGrid, tileDiff: tileDiff,
                     commitTileDiff: commitTileDiff)
                return
            }
        }
        guard let jpeg, !stopped else { return }
        send(jpeg, width: width, height: height, changed: changed, area: area, windows: windows, captured: captured,
             lumaGrid: lumaGrid, tileDiff: tileDiff, commitTileDiff: commitTileDiff)
    }

    /// True while the bound process still runs under its pid. Once it exits
    /// (or the pid now belongs to another process) capture stops for good:
    /// a relaunch needs an explicit new session.
    func boundAlive(_ id: ProcessIdentity) -> Bool {
        if ProcessIdentity.stillBound(id, current: ProcessIdentity.of(id.pid)) { return true }
        stop()
        onError?("capture stopped: the target app exited")
        return false
    }

    /// On-screen normal windows of one process, Quartz global points.
    static func windowBounds(pid: pid_t) -> [(x: Double, y: Double, w: Double, h: Double)] {
        guard let info = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
            return []
        }
        return info.compactMap { w in
            guard (w[kCGWindowOwnerPID as String] as? pid_t) == pid, (w[kCGWindowLayer as String] as? Int) == 0,
                  let b = w[kCGWindowBounds as String] as? [String: CGFloat] else { return nil }
            return (Double(b["X"] ?? 0), Double(b["Y"] ?? 0), Double(b["Width"] ?? 0), Double(b["Height"] ?? 0))
        }
    }

    /// All on-screen normal-layer windows across processes in front-to-back Z-order,
    /// excluding StarDive itself and tiny chrome fragments (`< 64x64 pt`).
    static func visibleWindows(excludingPID: pid_t = getpid()) -> [VisibleWindow] {
        guard let info = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
            return []
        }
        return info.compactMap { w in
            guard let pid = (w[kCGWindowOwnerPID as String] as? pid_t) ?? (w[kCGWindowOwnerPID as String] as? Int).map(pid_t.init),
                  pid != excludingPID,
                  (w[kCGWindowLayer as String] as? Int) == 0,
                  let b = w[kCGWindowBounds as String] as? [String: CGFloat] else { return nil }
            if let alpha = w[kCGWindowAlpha as String] as? Double, alpha <= 0.01 { return nil }
            let x = Double(b["X"] ?? 0), y = Double(b["Y"] ?? 0)
            let width = Double(b["Width"] ?? 0), height = Double(b["Height"] ?? 0)
            guard [x, y, width, height].allSatisfy(\.isFinite), width >= 64.0, height >= 64.0 else { return nil }
            return VisibleWindow(pid: pid, x: x, y: y, w: width, h: height)
        }
    }

    /// The pure part of emit() for target-app capture: black out everything
    /// outside the app's window rectangles (Quartz points) in a frame showing
    /// `area`, then encode. Nil when no window is in the frame (send nothing).
    static func maskedJPEG(_ img: CIImage, windows: [(x: Double, y: Double, w: Double, h: Double)], width: Int, height: Int,
                           area: DisplayGeometry, quality: Double, context: CIContext) -> (jpeg: Data, windows: Int)? {
        let rects = CaptureSource.maskRects(windows: windows, mapping: Mapping(shotW: width, shotH: height, display: area))
        guard !rects.isEmpty, let data = jpeg(masked(img, rects: rects, height: height), quality: quality, context: context) else {
            return nil
        }
        return (data, rects.count)
    }

    /// Black out `fields` (Quartz global points) in a frame showing `area`,
    /// rounded outward with a 2 px margin; fields off this frame are ignored.
    static func redacted(_ img: CIImage, fields: [CGRect], width: Int, height: Int, area: DisplayGeometry) -> CIImage {
        guard !fields.isEmpty, area.widthPt > 0, area.heightPt > 0 else { return img }
        let sx = Double(width) / area.widthPt, sy = Double(height) / area.heightPt
        var out = img
        for f in fields where [f.origin.x, f.origin.y, f.size.width, f.size.height].allSatisfy(\.isFinite) && f.size.width > 0 && f.size.height > 0 {
            let top = (Double(f.minY) - area.y) * sy
            let px = CGRect(x: (Double(f.minX) - area.x) * sx, y: Double(height) - top - Double(f.height) * sy,
                            width: Double(f.width) * sx, height: Double(f.height) * sy)  // CI is bottom-left
            let r = px.insetBy(dx: -2, dy: -2).integral.intersection(img.extent)
            if !r.isNull && !r.isEmpty { out = CIImage(color: .black).cropped(to: r).composited(over: out) }
        }
        return out
    }

    /// Black frame with only `rects` (frame pixels, top-left origin) copied in.
    static func masked(_ img: CIImage, rects: [[Int]], height: Int) -> CIImage {
        var out = CIImage(color: .black).cropped(to: img.extent)
        for r in rects {
            let ci = CGRect(x: r[0], y: height - r[1] - r[3], width: r[2], height: r[3])  // CI is bottom-left
            out = img.cropped(to: ci).composited(over: out)
        }
        return out
    }

    func send(_ jpeg: Data, width: Int, height: Int, changed: [Int]?, area: DisplayGeometry, windows: Int?, captured: Double? = nil,
              preview: (Data, Int, Int)? = nil, lumaGrid: FrameLumaGrid? = nil, tileDiff: TileDiffResult? = nil,
              commitTileDiff: Bool = true) {
        seq &+= 1
        let ts = now()
        lastSent = ts
        if let captured { newestProvenCapture = max(newestProvenCapture, captured) }
        deliveryFloor = max(deliveryFloor, captured ?? ts)
        framesSent += 1
        if commitTileDiff, let tileDiff { tileDiffer.commit(tileDiff) }
        onFrame(CapturedFrame(jpeg: jpeg, seq: seq, ts: ts, width: width, height: height, display: area, changedRect: changed,
                              cropped: area != fullDisplay, windows: windows, captured: captured, preview: preview,
                              lumaGrid: lumaGrid, tileGrid: tileDiff?.base64RGB,
                              tileDiffRatio: tileDiff?.lumaChangeRatio, tileRGBDiffRatio: tileDiff?.rgbChangeRatio,
                              diffTiles: tileDiff?.diffTiles, diffTileOverflow: tileDiff?.diffTileOverflow))
    }

    static func jpeg(_ pb: CVPixelBuffer, quality: Double, context: CIContext) -> Data? {
        jpeg(CIImage(cvPixelBuffer: pb), quality: quality, context: context)
    }

    static func jpeg(_ img: CIImage, quality: Double, context: CIContext) -> Data? {
        guard let cg = context.createCGImage(img, from: img.extent) else { return nil }
        return jpeg(cg, quality: quality)
    }

    static func jpeg(_ cg: CGImage, quality: Double) -> Data? {
        let data = NSMutableData()
        guard let dest = CGImageDestinationCreateWithData(data, UTType.jpeg.identifier as CFString, 1, nil) else { return nil }
        CGImageDestinationAddImage(dest, cg, [kCGImageDestinationLossyCompressionQuality: quality] as CFDictionary)
        return CGImageDestinationFinalize(dest) ? data as Data : nil
    }
}
