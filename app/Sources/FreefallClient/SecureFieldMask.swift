// @contract: docs/design/client-contract.md (§4.2 R-HOLD) & protocol/client-contract/parity_matrix.json — keep macOS/Windows symmetric
import AppKit
import ApplicationServices
import Carbon
import Foundation
import FreefallCore

/// Password fields to black out of frames before they are encoded: their
/// bounds only, never their values.
///
/// - **The focused field fails closed.** Every frame asks Accessibility for
///   the focused element of the focused application, scoped to the shared
///   display (so a password prompt in another process's panel on that display
///   counts, while apps on unshared displays do not hold frames). The
///   timeout before it is asked. When that element is a password field the
///   frame is masked there.
///   When it cannot tell (an AX error other than "no value", a timeout, an
///   unreadable role, bounds that are missing, empty or not finite) or
///   Accessibility is off, the frame is held: not sent at all.
/// - **Other password fields are best effort.** A scan of the front app's
///   (or the shared app's) windows, bounded by node count, a per-element
///   messaging timeout and a deadline, refreshes asynchronously at most
///   every `ttl` seconds; frames use the last scan of the same app.
///
/// Limits: apps that do not report their fields to Accessibility, custom
/// controls, a field past the scan's budget or moved since the last scan.
/// Electron apps and Chromium browsers are asked to expose their tree
/// (AXManualAccessibility) while capture runs, and set back afterwards.
/// When a browser reports the page (AXWebArea) as the focused element, the
/// page is asked for its own focused element, then for the element at the
/// caret (the start of its selected text marker range). Web pages fail
/// closed: the frame is held when the page shows no content to
/// Accessibility (its app is then asked for AXManualAccessibility, whatever
/// it is), when any read on the way fails, and when neither answers, until a
/// check of that page alone (`checkPage`, in the background, cached clean
/// for `pageTTL`) finds no password field in it.
public final class SecureFieldMask: @unchecked Sendable {
    public static let shared = SecureFieldMask()

    /// What to do with one frame.
    public enum Verdict: Equatable, Sendable {
        case mask([CGRect])  // black these out (Quartz global points), then send
        case hold(Hold)  // send nothing
    }

    public enum Hold: String, Equatable, Sendable, CaseIterable {
        case focusedUnknown = "frame held: the focused element may be a password field and could not be checked"
        case noBounds = "frame held: focused password field has no bounds"
        case noAccess = "frame held: Accessibility is off, so password fields cannot be hidden"
        case webFieldUnknown = "frame held: the focused field in a web page could not be checked"
        case webPageTooLarge = "frame held: the web page is too large to check for password fields"
        case webPageHidden = "frame held: the web page shows no content to Accessibility"
        case windowScanPending = "frame held: scanning a newly visible window for password fields"

        /// What the overlay says: "a password field" only when one is focused.
        public var overlayText: String {
            switch self {
            case .noAccess: return "Allow Accessibility to share the screen"
            case .noBounds: return "Screen paused: a password field is focused"
            case .focusedUnknown: return "StarDive can't check the focused field for a password. Click into the app to continue."
            case .webFieldUnknown: return "StarDive can't check this page for password fields. Click into the page to continue."
            case .webPageTooLarge: return "This page is too large to check for password fields. Click into a field to continue."
            case .webPageHidden: return "StarDive can't see this page's content, so it can't check it for password fields."
            case .windowScanPending: return "Checking a newly visible window for password fields…"
            }
        }

        /// True when `text` matches any fitted overlay label emitted for a screen hold
        /// (localized `CompanionNotice.screenHold(_:).short` or raw `overlayText`).
        public static func isScreenHoldOverlayLabel(_ text: String) -> Bool {
            if CompanionNotice.isScreenHoldOverlayLabel(text) { return true }
            return allCases.contains {
                CompanionNotice.fit(CompanionNotice.screenHold($0.rawValue).short) == text
                    || CompanionNotice.fit($0.overlayText) == text
            }
        }
    }

    /// Content-free diagnostic sub-reason for the latest frame hold (never carries app names or text).
    public enum HoldDetail: String, Equatable, Sendable {
        case none = "none"
        case proberAdmissionTimeout = "prober_admission_timeout"
        case proberBusy = "prober_busy"
        case proberTimeout = "prober_timeout"
        case proberCooldown = "prober_cooldown"
        case focusedAppErr = "focused_app_err"
        case focusedElemErr = "focused_elem_err"
        case fallbackNotOnTop = "fallback_not_on_top"
        case fallbackAbsent = "fallback_absent"
        case secureInput = "secure_input"
        case roleReadErr = "role_read_err"
        case webChildCountErr = "web_child_count_err"
        case webFocusErr = "web_focus_err"
        case webCaretErr = "web_caret_err"
        case webParentErr = "web_parent_err"
        case webDepthExceeded = "web_depth_exceeded"
        case webEmptyPage = "web_empty_page"
        case webPageUnchecked = "web_page_unchecked"
        case webPageFound = "web_page_found"
        case webPageFailed = "web_page_failed"
        case webPageCapped = "web_page_capped"
        case webPageExpired = "web_page_expired"
        case boundsMissing = "bounds_missing"
        case apiDisabled = "api_disabled"
        case windowScanPending = "window_scan_pending"
        case unknown = "unknown"
    }

    /// Where the frame comes from: the single shared screen.
    public enum Scope: Equatable, Sendable {
        case screen(front: pid_t?, display: CGRect? = nil)
    }

    var trusted: () -> Bool = { AXIsProcessTrusted() }
    var isSecureInput: () -> Bool = { IsSecureEventInputEnabled() }
    var focused: (Scope) -> FocusedField = { SecureFieldMask.probeFocused($0) }
    var scan: (pid_t) -> Scan = { SecureFieldMask.scanSecure(pid: $0) }
    var pidOnDisplay: (pid_t, CGRect) -> Bool = { SecureFieldMask.pidHasWindowOnDisplay($0, $1) }
    private var customTopWindowPID = false
    var topWindowPID: (CGRect) -> pid_t? = { SecureFieldMask.topWindowOnDisplay($0) } {
        didSet { customTopWindowPID = true }
    }
    /// Visible window owners on the shared display (front-to-back, bounded).
    /// When nil, defaults to `visibleWindowsOnDisplay` unless a test overrode `topWindowPID`.
    var visibleWindowPIDs: ((CGRect) -> [pid_t])?
    /// A check of one web page (by `identity`) for password fields.
    var checkPage: (Int) -> PageCheck = { SecureFieldMask.checkRememberedPage($0) }
    /// Local log lines (the client log, never the brain).
    private var logger: ((String) -> Void)?
    public var onLog: ((String) -> Void)? {
        get { lock.withLock { logger } }
        set { lock.withLock { logger = newValue } }
    }
    private var cappedLogged = Set<pid_t>()
    var now: () -> Double = { ProcessInfo.processInfo.systemUptime }
    private var customBackground = false
    var background: (@escaping () -> Void) -> Void = { DispatchQueue.global(qos: .utility).async(execute: $0) } {
        didSet { customBackground = true }
    }
    /// Bounded wait on frame #1 of a newly visible non-own app so password fields are masked
    /// before the first frame leaves the host. Deferred-queue unit tests automatically skip
    /// synchronous waiting unless they opt in via `waitForUnseen = true`.
    var initialScanWait: TimeInterval = 0.08
    /// Maximum initial-scan hold window per newly seen PID so hung apps never stall capture.
    var initialScanGrace: TimeInterval = 0.35
    var waitForUnseen: Bool? = nil
    let ttl = 0.5
    /// Maximum distinct visible window owners scanned per shared display.
    static let maxVisibleScanPIDs = 6
    /// Retention window for cached per-PID scans while not currently listed.
    static let visibleScanRetention = 30.0
    /// A verified-clean page check counts for `pageTTL` seconds and is redone after
    /// `pageRefresh`, so a clean page keeps flowing while it is checked again.
    /// Any `secureInput` activation or focus leaving the page invalidates immediately.
    let pageTTL = 12.0
    let pageRefresh = 4.0
    /// Reduced background scan cadence on the front browser PID while its active
    /// `.webArea` page check is already covering the page.
    static let webAreaScanTTL = 2.0
    /// Backoff window to defer redundant background `scan(pid)` after a transient
    /// prober timeout so background scans do not pile onto a busy AX server.
    static let proberScanBackoff = 2.0
    /// Minimum pause before retrying a background page refresh after a transient
    /// `.failed` refresh while an unexpired `.clean` entry keeps frames flowing.
    static let pageFailedRefreshRetry = 1.5

    private let lock = NSLock()
    /// The last scans keyed by process id so visible background windows keep
    /// their masked password fields when focus moves across apps.
    private var lastByPID: [pid_t: (at: Double, rects: [CGRect])] = [:]
    private var unseenFirstSeenByPID: [pid_t: Double] = [:]
    private var scanningPIDs = Set<pid_t>()
    private var pageChecks: [Int: (at: Double, result: PageCheck)] = [:]
    private var pageChecking = Set<Int>()
    private var pageCheckingOwnerByPage: [Int: pid_t] = [:]
    private var pageRefreshFailedAt: [Int: Double] = [:]
    private var proberBackoffUntilByPID: [pid_t: Double] = [:]
    private var deferredInitialScanPIDs = Set<pid_t>()
    private var activeWebPage: Int?
    private var trust: (at: Double, ok: Bool)?
    private var _lastHoldDetail: HoldDetail = .none
    public var lastHoldDetail: HoldDetail {
        get { lock.withLock { _lastHoldDetail } }
        set { lock.withLock { _lastHoldDetail = newValue } }
    }

    private func setHoldDetail(_ detail: HoldDetail) {
        lock.withLock { _lastHoldDetail = detail }
    }

    static func isTransientProberDetail(_ detail: HoldDetail) -> Bool {
        switch detail {
        case .proberTimeout, .proberBusy, .proberCooldown, .proberAdmissionTimeout:
            return true
        default:
            return false
        }
    }

    public func verdict(_ scope: Scope) -> Verdict {
        guard isTrusted() else {
            invalidateActiveWebPage()
            setHoldDetail(.apiDisabled)
            return .hold(.noAccess)
        }
        let frontPID: pid_t? = {
            switch scope {
            case .screen(let front, _): return front
            }
        }()
        var out: [CGRect]
        var webPage: Int?
        let beforeProbeGen = Self.lastProbedHoldDetail.generation
        let focusedResult = focused(scope)
        let probedDetail = Self.lastProbedHoldDetail
        let focusDetail: HoldDetail = (probedDetail.generation != beforeProbeGen) ? probedDetail.detail : .unknown
        switch focusedResult {
        case .none:
            invalidateActiveWebPage()
            out = []
        case .webArea(let page):
            updateActiveWebPage(page)
            if isSecureInput() {
                invalidateWebPage(page)
                setHoldDetail(.secureInput)
                return .hold(.webFieldUnknown)
            }
            out = []
            webPage = page
        case .secure(let f):
            invalidateActiveWebPage()
            out = [f]
        case .noBounds:
            invalidateActiveWebPage()
            setHoldDetail(.boundsMissing)
            return .hold(.noBounds)
        case .unknown:
            let effectiveDetail = focusDetail == .none ? .unknown : focusDetail
            if isSecureInput() {
                invalidateActiveWebPage()
                setHoldDetail(.secureInput)
                return .hold(.focusedUnknown)
            }
            if Self.isTransientProberDetail(effectiveDetail), let frontPID, frontPID > 0 {
                lock.withLock {
                    proberBackoffUntilByPID[frontPID] = now() + Self.proberScanBackoff
                }
            }
            // Fail-open when Secure Event Input is NOT active and Accessibility is trusted:
            // never freeze the whole screen on transient AX timeouts or non-AX apps/games,
            // while still applying all cached per-PID password masks and running background scans.
            out = []
        case .hiddenPage:
            if isSecureInput() {
                invalidateActiveWebPage()
                setHoldDetail(.secureInput)
                return .hold(.webPageHidden)
            }
            // Canvas / empty AXWebArea without Secure Event Input: keep background scans running
            // and apply cached masks instead of freezing the entire shared display.
            out = []
        case .noAccess:
            invalidateActiveWebPage()
            let trustedNow = isTrusted(fresh: true)
            setHoldDetail(trustedNow ? (focusDetail == .none ? .apiDisabled : focusDetail) : .apiDisabled)
            if !trustedNow {
                return .hold(.noAccess)
            }
            if isSecureInput() {
                setHoldDetail(.secureInput)
                return .hold(.focusedUnknown)
            }
            out = []
        }
        var targetPIDs: [pid_t] = []
        func appendUnique(_ candidate: pid_t) {
            if candidate > 0 && !targetPIDs.contains(candidate) && targetPIDs.count < Self.maxVisibleScanPIDs {
                targetPIDs.append(candidate)
            }
        }
        switch scope {
        case .screen(let front, let display):
            if let display {
                if let front, pidOnDisplay(front, display) {
                    appendUnique(front)
                }
                if let visibleWindowPIDs {
                    for pid in visibleWindowPIDs(display) { appendUnique(pid) }
                } else if !customTopWindowPID {
                    for pid in Self.visibleWindowsOnDisplay(display) { appendUnique(pid) }
                }
                if targetPIDs.isEmpty, let top = topWindowPID(display) {
                    appendUnique(top)
                }
            } else if let front {
                appendUnique(front)
            }
        }
        // A page that would not say where its focus is: only once a check of
        // that page alone found no password field in it.
        let pageHold = webPage.flatMap { self.pageHold($0, ownerPID: frontPID) }
        guard !targetPIDs.isEmpty else {
            if let hold = pageHold { return .hold(hold) }
            setHoldDetail(.none)
            return .mask(out)
        }
        let targetSet = Set(targetPIDs)
        let ownPID = getpid()
        var known: [CGRect] = []
        var duePIDs: [pid_t] = []
        var unseenPIDs: [pid_t] = []
        lock.lock()
        let t = now()
        lastByPID = lastByPID.filter { targetSet.contains($0.key) || t - $0.value.at < Self.visibleScanRetention }
        unseenFirstSeenByPID = unseenFirstSeenByPID.filter { targetSet.contains($0.key) && lastByPID[$0.key] == nil }
        proberBackoffUntilByPID = proberBackoffUntilByPID.filter { $0.value > t }
        deferredInitialScanPIDs = deferredInitialScanPIDs.filter { lastByPID[$0] == nil && targetSet.contains($0) }
        let activePageCheckPIDs = Set(pageCheckingOwnerByPage.values)
        for pid in targetPIDs {
            let pidPageChecking = activePageCheckPIDs.contains(pid)
            let pidInProberBackoff = (proberBackoffUntilByPID[pid] ?? -.infinity) > t
            if let cached = lastByPID[pid] {
                known += cached.rects
                let effectiveTTL = (webPage != nil && pid == frontPID) ? Self.webAreaScanTTL : ttl
                if !scanningPIDs.contains(pid), !pidPageChecking, !pidInProberBackoff, t - cached.at >= effectiveTTL {
                    scanningPIDs.insert(pid)
                    duePIDs.append(pid)
                }
            } else if pidPageChecking {
                // Avoid overlapping initial `scan(pid)` with an active `checkPage` on the same
                // browser PID; it runs sequentially once `checkPage` completes `.clean`.
                deferredInitialScanPIDs.insert(pid)
            } else {
                if pid != ownPID {
                    if unseenFirstSeenByPID[pid] == nil { unseenFirstSeenByPID[pid] = t }
                    unseenPIDs.append(pid)
                }
                if !scanningPIDs.contains(pid) {
                    scanningPIDs.insert(pid)
                    duePIDs.append(pid)
                }
            }
        }
        lock.unlock()
        for pid in duePIDs {
            scheduleBackgroundScan(pid: pid, initialGroup: nil)
        }
        if let pageHold { return .hold(pageHold) }
        setHoldDetail(.none)
        out += known
        return .mask(out)
    }

    private func scheduleBackgroundScan(pid: pid_t, initialGroup: DispatchGroup?) {
        let ownPID = getpid()
        if let initialGroup { initialGroup.enter() }
        let refresh: @Sendable () -> Void = { [self] in
            defer { initialGroup?.leave() }
            let found = scan(pid)
            lock.lock()
            lastByPID[pid] = (now(), found.rects)
            unseenFirstSeenByPID.removeValue(forKey: pid)
            deferredInitialScanPIDs.remove(pid)
            scanningPIDs.remove(pid)
            let first = found.capped && cappedLogged.insert(pid).inserted
            lock.unlock()
            if first {
                onLog?("password scan of pid \(pid) stopped at its limit (1500 elements or 0.3 s): "
                    + "password fields past it are not hidden")
            }
        }
        // Public #1280: walking our own SwiftUI children from a worker can
        // wait for main while holding the Accessibility lock the next focus
        // check needs, so capture stalled on "may be a password field".
        // Our own windows are scanned on main; other apps stay in the
        // background. The focus check, the mask and every hold are unchanged.
        if pid == ownPID {
            DispatchQueue.main.async(execute: refresh)
        } else if initialGroup != nil && !customBackground {
            // Avoid QoS priority inversion while the caller is synchronously waiting
            // up to `initialScanWait` on frame #1 of a newly visible window.
            DispatchQueue.global(qos: .userInitiated).async(execute: refresh)
        } else {
            background(refresh)
        }
    }

    private func invalidateActiveWebPage() {
        lock.lock()
        if let prev = activeWebPage {
            pageChecks.removeValue(forKey: prev)
            pageRefreshFailedAt.removeValue(forKey: prev)
            activeWebPage = nil
        }
        lock.unlock()
    }

    private func updateActiveWebPage(_ page: Int) {
        lock.lock()
        if let prev = activeWebPage, prev != page {
            pageChecks.removeValue(forKey: prev)
            pageRefreshFailedAt.removeValue(forKey: prev)
        }
        activeWebPage = page
        lock.unlock()
    }

    private func invalidateWebPage(_ page: Int) {
        lock.lock()
        pageChecks.removeValue(forKey: page)
        pageRefreshFailedAt.removeValue(forKey: page)
        if activeWebPage == page { activeWebPage = nil }
        lock.unlock()
    }

    /// Focus is somewhere in this page and the page would not say where. Held
    /// unless a check of the page under `pageTTL` old found no password field;
    /// a page check is started when none is under `pageRefresh` old. Held on
    /// the first frames of a page, while a check fails or times out, and
    /// with its own reason when even the page check stops at its limit.
    private func pageHold(_ page: Int, ownerPID: pid_t? = nil) -> Hold? {
        if isSecureInput() {
            invalidateWebPage(page)
            setHoldDetail(.secureInput)
            return .webFieldUnknown
        }
        lock.lock()
        let tNow = now()
        let cached = pageChecks[page]
        let age = cached.map { tNow - $0.at } ?? .infinity
        let refresh: Double
        if cached?.result == .clean {
            if let failedAt = pageRefreshFailedAt[page], tNow - failedAt < Self.pageFailedRefreshRetry {
                refresh = .infinity
            } else {
                refresh = pageRefresh
            }
        } else {
            refresh = 0.5
        }
        let due = !pageChecking.contains(page) && age >= refresh
        if due {
            pageChecking.insert(page)
            if let ownerPID, ownerPID > 0 {
                pageCheckingOwnerByPage[page] = ownerPID
            }
        }
        lock.unlock()
        if due {
            background { [self] in
                let result = checkPage(page)
                let secureNow = isSecureInput()
                var deferredPIDToScan: pid_t?
                lock.lock()
                let t = now()
                let owner = pageCheckingOwnerByPage.removeValue(forKey: page)
                pageChecking.remove(page)
                let retention = max(10.0, pageTTL * 2.0)
                pageChecks = pageChecks.filter { t - $0.value.at < retention }
                pageRefreshFailedAt = pageRefreshFailedAt.filter { pageChecks[$0.key] != nil }
                if secureNow {
                    pageChecks.removeValue(forKey: page)
                    pageRefreshFailedAt.removeValue(forKey: page)
                    if activeWebPage == page { activeWebPage = nil }
                } else if result == .found || result == .capped {
                    // Fail closed immediately whenever a password field or scan cap is observed.
                    pageChecks[page] = (t, result)
                    pageRefreshFailedAt.removeValue(forKey: page)
                } else if result == .failed {
                    if activeWebPage == page,
                       let prev = pageChecks[page],
                       prev.result == .clean,
                       t - prev.at < pageTTL {
                        // Keep the existing unexpired `.clean` timestamp (never extend its expiry)
                        // while pacing background retries during transient AX stalls.
                        pageRefreshFailedAt[page] = t
                    } else {
                        pageChecks[page] = (t, .failed)
                        pageRefreshFailedAt.removeValue(forKey: page)
                    }
                } else {
                    // Only cache `.clean` while this page is still focused; transient prober
                    // timeouts leave `activeWebPage` intact so in-flight `.clean` checks land.
                    if activeWebPage == page {
                        pageChecks[page] = (t, .clean)
                        pageRefreshFailedAt.removeValue(forKey: page)
                        if let owner,
                           deferredInitialScanPIDs.remove(owner) != nil,
                           lastByPID[owner] == nil,
                           !scanningPIDs.contains(owner),
                           (proberBackoffUntilByPID[owner] ?? -.infinity) <= t {
                            scanningPIDs.insert(owner)
                            deferredPIDToScan = owner
                        }
                    }
                }
                lock.unlock()
                if let pid = deferredPIDToScan {
                    scheduleBackgroundScan(pid: pid, initialGroup: nil)
                }
            }
        }
        guard let cached else {
            // Background page check was just scheduled; never freeze the whole screen
            // while waiting for the first scan when Secure Event Input is not active.
            setHoldDetail(.none)
            return nil
        }
        switch cached.result {
        case .found:
            // Confirmed password field on this web page with unknown focus: hold fail-closed.
            setHoldDetail(.webPageFound)
            return .webFieldUnknown
        case .clean, .capped, .failed:
            // Never freeze the entire screen solely because a web DOM is large, expired, or
            // transiently failed AX traversal when Secure Event Input is not active.
            setHoldDetail(.none)
            return nil
        }
    }

    private func isTrusted(fresh: Bool = false) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        let t = now()
        if !fresh, let trust, t - trust.at < 1 { return trust.ok }
        let ok = trusted()
        trust = (t, ok)
        return ok
    }

    // MARK: - The focused element

    /// What the focused element is, for masking.
    public enum FocusedField: Equatable, Sendable {
        case none  // nothing focused, or not a password field
        case webArea(page: Int)  // a web page (its identity) whose focused element could not be found
        case hiddenPage  // a web page with no children: its content is not shown to Accessibility
        case secure(CGRect)
        case noBounds  // a password field whose bounds are missing, empty or not finite
        case unknown  // an AX error, a timeout or an unreadable role: cannot tell
        case noAccess  // kAXErrorAPIDisabled: no Accessibility permission
    }

    /// One attribute read. `absent` is only kAXErrorNoValue or
    /// kAXErrorAttributeUnsupported; every other error is `failed`.
    public enum AXRead<T> {
        case value(T)
        case absent
        case failed(AXError)

        init(_ err: AXError, _ value: T?) {
            switch err {
            case .success: self = value.map { .value($0) } ?? .failed(.failure)
            case .noValue, .attributeUnsupported: self = .absent
            default: self = .failed(err)
            }
        }
    }

    /// The decision from the answers, kept pure so every error class is tested.
    public static func classify<E>(focus: AXRead<E>, role: (E) -> AXRead<String>, subrole: (E) -> AXRead<String>,
                                   frame: (E) -> AXRead<CGRect>) -> FocusedField {
        func failed(_ e: AXError) -> FocusedField { e == .apiDisabled ? .noAccess : .unknown }
        let element: E
        switch focus {
        case .value(let e): element = e
        case .absent: return .none
        case .failed(let e): return failed(e)
        }
        var names = [String]()
        for read in [role(element), subrole(element)] {
            switch read {
            case .value(let s): names.append(s)
            case .absent: names.append("")
            case .failed(let e): return failed(e)
            }
        }
        guard ElementContext.isSecure(role: names[0], subrole: names[1]) else { return .none }
        switch frame(element) {
        case .value(let f):
            let parts = [f.origin.x, f.origin.y, f.size.width, f.size.height]
            guard parts.allSatisfy(\.isFinite), f.size.width > 0, f.size.height > 0 else { return .noBounds }
            return .secure(f)
        case .absent: return .noBounds
        case .failed(let e): return e == .apiDisabled ? .noAccess : .noBounds
        }
    }

    /// AX messaging timeout for every element these checks touch, so a hung
    /// app cannot stall capture. Never set on the system-wide element: that
    /// would change it for every AX call in the app.
    static let messagingTimeout: Float = 0.12
    /// The longest a frame waits for the focused-element answer.
    static let focusWait = 0.2
    private static let prober = Prober()

    /// The Accessibility reads the probe makes, as closures so every answer
    /// (and every error) can be stubbed in tests.
    struct AXOps<E> {
        var focusedApp: () -> AXRead<E>  // the system-wide element's focused application
        /// Whether `front` owns the frontmost on-screen window at any level,
        /// apart from windows that never take focus (`frontIsOnTop`), for the
        /// fallback below. False (hold) unless stubbed or live.
        var frontOnTop: (pid_t) -> Bool = { _ in false }
        /// Secure Input is on (`IsSecureEventInputEnabled`): some process is
        /// taking a password or other secret right now.
        var secureInput: () -> Bool = { false }
        var app: (pid_t) -> E
        var setTimeout: (E) -> Void
        var focused: (E) -> AXRead<E>  // kAXFocusedUIElementAttribute
        var role: (E) -> AXRead<String>
        var subrole: (E) -> AXRead<String>
        /// Batched `(role, subrole)` read (`AXUIElementCopyMultipleAttributeValues` in live AX).
        /// Nil in unit-test stubs, falling back cleanly to `(role(e), subrole(e))`.
        var roleAndSubrole: ((E) -> (AXRead<String>, AXRead<String>))? = nil
        var frame: (E) -> AXRead<CGRect>
        /// Enclosing window frame of an app or focused element (for multi-monitor isolation).
        var windowFrame: (E) -> AXRead<CGRect> = { _ in .absent }
        /// Total connected displays (`<= 1` skips redundant multi-monitor window/frame IPCs).
        /// Defaults to `2` in unit-test stubs so cross-display isolation tests keep running unchanged.
        var displayCount: () -> Int = { 2 }
        /// Process identifier of an AX application element (nil in unit-test stubs).
        var appPID: (E) -> pid_t? = { _ in nil }
        /// Whether `pid` has any non-status-item on-screen window intersecting `display`.
        var pidHasWindowOnDisplay: (pid_t, CGRect) -> Bool = { _, _ in true }
        var caret: (E) -> AXRead<E>  // a web area's element at the start of its selection
        var parent: (E) -> AXRead<E>
        var childCount: (E) -> AXRead<Int>
        var loaded: (E) -> AXRead<Bool> = { _ in .absent }
        var editable: (E) -> AXRead<Bool> = { _ in .absent }
        var same: (E, E) -> Bool
        var identity: (E) -> Int  // the same for the same element across reads (page ids)
        var onPage: (E) -> Void  // a page that would not say where its focus is (kept for `checkPage`)
        var emptyPage: (E) -> Void  // the app element, when its focused page shows no content
        var children: (E) -> AXRead<[E]>
        var search: (E) -> AXRead<[E]>  // text fields under a page; absent when the browser does not support it
        var now: () -> Double
        /// Optional diagnostic detail sink for sanitized `frames held detail=...` logging.
        var onHoldDetail: ((HoldDetail) -> Void)? = nil

        func readRoleAndSubrole(_ element: E) -> (role: AXRead<String>, subrole: AXRead<String>) {
            if let batch = roleAndSubrole { return batch(element) }
            return (role(element), subrole(element))
        }
    }

    /// The focused field for `scope`. The whole screen asks the focused
    /// application, never the system-wide element for the focused element:
    /// the application element gets the messaging timeout first, so a hung
    /// app answers within it (the system-wide element keeps the default).
    ///
    /// Fallback (public #1217): on some Macs the system-wide focused-application
    /// read fails with kAXErrorCannotComplete every time while each app answers
    /// for itself. Then the frontmost app is asked instead, but only when no
    /// other process has a window above that app's top window, at any level
    /// (`frontIsOnTop`): a password manager's quick panel, a launcher or an
    /// authentication dialog can take focus without its app becoming
    /// frontmost, and keeps the frame held. In the fallback the frame is also
    /// held when the frontmost app names no focused element (the focus may be
    /// in another process) and, unless a password field was found, while
    /// Secure Input is on (some process is taking a secret; this also holds
    /// under Terminal's Secure Keyboard Entry). Every other failure still holds.
    static func isValidBounds(_ rect: CGRect) -> Bool {
        [rect.origin.x, rect.origin.y, rect.size.width, rect.size.height].allSatisfy(\.isFinite)
            && rect.size.width > 0 && rect.size.height > 0
    }

    static func isDisjointFromDisplay(_ rect: CGRect, _ display: CGRect) -> Bool {
        isValidBounds(rect) && !rect.intersects(display)
    }

    static func isMenuBarStatusItem(
        layer: Int,
        rect: CGRect,
        menuBars: [CGRect] = MenuBars.shared.current,
        displays: [DisplayGeometry] = Displays.all()
    ) -> Bool {
        guard layer == Int(CGWindowLevelForKey(.statusWindow)) else { return false }
        let slack: CGFloat = 0.5
        if menuBars.contains(where: { bar in
            bar.height > 0 && rect.height <= bar.height + slack
                && rect.minY >= bar.minY - slack && rect.maxY <= bar.maxY + slack
                && rect.minX >= bar.minX - slack && rect.maxX <= bar.maxX + slack
        }) {
            return true
        }
        // On displays omitted from menuBarStrips (e.g. screensHaveSeparateSpaces == false,
        // fullscreen Spaces, or auto-hidden menu bar), macOS still renders layer-25 status
        // icons inside the top 44pt strip of that display. Popovers start below or exceed 44pt.
        guard rect.height <= 44 else { return false }
        if !displays.isEmpty {
            return displays.contains { d in
                rect.minY >= d.y - slack && rect.maxY <= d.y + 44 + slack
                    && rect.minX >= d.x - slack && rect.maxX <= d.x + d.widthPt + slack
            }
        }
        return menuBars.isEmpty
    }

    static func pidHasWindowOnDisplay(
        _ pid: pid_t,
        _ display: CGRect,
        menuBars: [CGRect] = MenuBars.shared.current
    ) -> Bool {
        guard let info = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
            return false
        }
        return pidHasWindowOnDisplay(info, pid: pid, display: display, ownPID: getpid(), menuBars: menuBars, path: processPath)
    }

    static func pidHasWindowOnDisplay(
        _ info: [[String: Any]],
        pid: pid_t,
        display: CGRect,
        ownPID: pid_t = getpid(),
        menuBars: [CGRect] = MenuBars.shared.current,
        path: (pid_t) -> String? = processPath
    ) -> Bool {
        let cursorLayer = Int(CGWindowLevelForKey(.cursorWindow))
        let ownOverlayLayer = Int(CGWindowLevelForKey(.screenSaverWindow)) - 1
        return info.contains { w in
            let owner = (w[kCGWindowOwnerPID as String] as? pid_t) ?? (w[kCGWindowOwnerPID as String] as? Int).map(pid_t.init)
            guard owner == pid else { return false }
            if isSystemNonFocusOwner(name: w[kCGWindowOwnerName as String] as? String, pid: pid, path: path) {
                return false
            }
            let layer = (w[kCGWindowLayer as String] as? Int) ?? 0
            guard layer >= 0 && layer < cursorLayer else { return false }
            if pid == ownPID && layer >= ownOverlayLayer { return false }
            if let alpha = w[kCGWindowAlpha as String] as? Double, alpha <= 0.01 { return false }
            guard let b = w[kCGWindowBounds as String] as? [String: CGFloat] else { return false }
            let rect = CGRect(x: b["X"] ?? 0, y: b["Y"] ?? 0, width: b["Width"] ?? 0, height: b["Height"] ?? 0)
            guard rect.width >= 16, rect.height >= 16 else { return false }
            guard !isMenuBarStatusItem(layer: layer, rect: rect, menuBars: menuBars) else { return false }
            return rect.intersects(display)
        }
    }

    static func visibleWindowsOnDisplay(
        _ display: CGRect,
        maxCount: Int = maxVisibleScanPIDs,
        excludingPID: pid_t = getpid(),
        menuBars: [CGRect] = MenuBars.shared.current
    ) -> [pid_t] {
        guard let info = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
            return []
        }
        return visibleWindowsOnDisplay(
            info,
            display: display,
            maxCount: maxCount,
            excludingPID: excludingPID,
            menuBars: menuBars,
            path: processPath
        )
    }

    static func visibleWindowsOnDisplay(
        _ info: [[String: Any]],
        display: CGRect,
        maxCount: Int = maxVisibleScanPIDs,
        excludingPID: pid_t = getpid(),
        menuBars: [CGRect] = MenuBars.shared.current,
        path: (pid_t) -> String? = processPath
    ) -> [pid_t] {
        guard maxCount > 0 else { return [] }
        let cursorLayer = Int(CGWindowLevelForKey(.cursorWindow))
        var out: [pid_t] = []
        for w in info {
            let owner = (w[kCGWindowOwnerPID as String] as? pid_t) ?? (w[kCGWindowOwnerPID as String] as? Int).map(pid_t.init)
            guard let owner, owner > 0, owner != excludingPID, !out.contains(owner) else { continue }
            if isSystemNonFocusOwner(name: w[kCGWindowOwnerName as String] as? String, pid: owner, path: path) {
                continue
            }
            let layer = (w[kCGWindowLayer as String] as? Int) ?? 0
            guard layer >= 0 && layer < cursorLayer else { continue }
            if let alpha = w[kCGWindowAlpha as String] as? Double, alpha <= 0.01 { continue }
            guard let b = w[kCGWindowBounds as String] as? [String: CGFloat] else { continue }
            let rect = CGRect(x: b["X"] ?? 0, y: b["Y"] ?? 0, width: b["Width"] ?? 0, height: b["Height"] ?? 0)
            guard rect.width >= 64, rect.height >= 64, rect.intersects(display) else { continue }
            guard !isMenuBarStatusItem(layer: layer, rect: rect, menuBars: menuBars) else { continue }
            out.append(owner)
            if out.count >= maxCount { break }
        }
        return out
    }

    static func topWindowOnDisplay(_ display: CGRect, excludingPID: pid_t = getpid()) -> pid_t? {
        guard let info = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
            return nil
        }
        for w in info {
            let owner = (w[kCGWindowOwnerPID as String] as? pid_t) ?? (w[kCGWindowOwnerPID as String] as? Int).map(pid_t.init)
            guard let owner, owner > 0, owner != excludingPID else { continue }
            guard (w[kCGWindowLayer as String] as? Int) == 0 else { continue }
            if let alpha = w[kCGWindowAlpha as String] as? Double, alpha <= 0.01 { continue }
            guard let b = w[kCGWindowBounds as String] as? [String: CGFloat] else { continue }
            let rect = CGRect(x: b["X"] ?? 0, y: b["Y"] ?? 0, width: b["Width"] ?? 0, height: b["Height"] ?? 0)
            guard rect.width >= 64, rect.height >= 64, rect.intersects(display) else { continue }
            return owner
        }
        return nil
    }

    static func focusedField<E>(_ scope: Scope, _ ax: AXOps<E>) -> FocusedField {
        func note(_ d: HoldDetail) { ax.onHoldDetail?(d) }
        var app: AXRead<E>
        var fallback = false
        let sharedDisplay: CGRect?
        switch scope {
        case .screen(let front, let display):
            sharedDisplay = display
            app = ax.focusedApp()
            if case .failed(.cannotComplete) = app {
                if let front, ax.frontOnTop(front) {
                    if let display, !ax.pidHasWindowOnDisplay(front, display) {
                        if ax.secureInput() {
                            note(.secureInput)
                            return .unknown
                        }
                        return .none
                    }
                    app = .value(ax.app(front))
                    fallback = true
                } else {
                    note(.fallbackNotOnTop)
                }
            } else if case .failed(let e) = app {
                note(e == .apiDisabled ? .apiDisabled : .focusedAppErr)
            }
        }
        // Short-circuit BEFORE sending any AX IPC to a focused app that has zero non-status-item
        // windows on the shared display (prevents hung Display 2 apps from stalling Display 1).
        // Under #1217 fallback with Secure Input active, never short-circuit to .none (must hold).
        if let display = sharedDisplay, !(fallback && ax.secureInput()),
           case .value(let a) = app, let pid = ax.appPID(a),
           !ax.pidHasWindowOnDisplay(pid, display) {
            return .none
        }
        let focus: AXRead<E>
        switch app {
        case .value(let a):
            ax.setTimeout(a)
            focus = ax.focused(a)
            if case .failed(let e) = focus {
                note(e == .apiDisabled ? .apiDisabled : .focusedElemErr)
            }
        case .absent: focus = .absent
        case .failed(let e): focus = .failed(e)
        }
        // Strict single-screen isolation: if the focused element's enclosing window (or the
        // focused element itself) is provably disjoint from the shared display, never hold or
        // leak frames_held. Once the focused element is proven to intersect the shared display
        // (e.g. a Display 1 popover/sheet owned by an app whose main window is on Display 2),
        // stop immediately and NEVER fall through to the app's main window frame.
        // On single-display Macs (`displayCount() <= 1`), skip these redundant cross-display
        // synchronous IPCs to keep the hot focus probe within 2–3 IPCs.
        if let display = sharedDisplay, !(fallback && ax.secureInput()), ax.displayCount() > 1 {
            var provenOnShared = false
            if case .value(let f) = focus {
                ax.setTimeout(f)
                if case .value(let winRect) = ax.windowFrame(f), isValidBounds(winRect) {
                    if !winRect.intersects(display) { return .none }
                    provenOnShared = true
                }
                if !provenOnShared, case .value(let fRect) = ax.frame(f), isValidBounds(fRect) {
                    if !fRect.intersects(display) { return .none }
                    provenOnShared = true
                }
            }
            if !provenOnShared, case .value(let a) = app, case .value(let winRect) = ax.windowFrame(a),
               isDisjointFromDisplay(winRect, display) {
                return .none
            }
        }
        if fallback, case .absent = focus {
            note(.fallbackAbsent)
            return .unknown
        }
        if case .value(let e) = focus { ax.setTimeout(e) }
        // Read `(role, subrole)` once in a single batched IPC when focus resolved so non-web
        // elements never pay a duplicate `role` read between `webFocus` and `classify`.
        let field: FocusedField
        if case .value(let top) = focus {
            let (topRole, topSubrole) = ax.readRoleAndSubrole(top)
            if case .value("AXWebArea") = topRole {
                switch webFocus(area: top, ax) {
                case .element(let resolved):
                    field = classifyBatched(focus: resolved, ax: ax, onDetail: note)
                case .page(let page):
                    ax.onPage(page)
                    field = .webArea(page: ax.identity(page))
                case .emptyPage:
                    // Its web content is not exposed: ask that app for its tree,
                    // whatever it is (a browser this app does not list).
                    if case .value(let a) = app { ax.emptyPage(a) }
                    note(.webEmptyPage)
                    field = .hiddenPage
                case .failed(let e, let detail):
                    note(e == .apiDisabled ? .apiDisabled : detail)
                    field = e == .apiDisabled ? .noAccess : .unknown
                }
            } else {
                field = classifyKnown(element: top, role: topRole, subrole: topSubrole, frame: ax.frame, onDetail: note)
            }
        } else {
            field = classifyBatched(focus: focus, ax: ax, onDetail: note)
        }
        // Fallback under Secure Input: a secret is being typed somewhere, and
        // the frontmost app found no password field, so it may be elsewhere.
        if fallback, ax.secureInput() {
            switch field {
            case .none, .webArea:
                note(.secureInput)
                return .unknown
            default: break
            }
        }
        return field
    }

    private static func classifyKnown<E>(element: E, role: AXRead<String>, subrole: AXRead<String>,
                                         frame: (E) -> AXRead<CGRect>,
                                         onDetail: (HoldDetail) -> Void) -> FocusedField {
        func failed(_ e: AXError) -> FocusedField {
            onDetail(e == .apiDisabled ? .apiDisabled : .roleReadErr)
            return e == .apiDisabled ? .noAccess : .unknown
        }
        let r: String
        switch role {
        case .value(let s): r = s
        case .absent: r = ""
        case .failed(let e): return failed(e)
        }
        let sr: String
        switch subrole {
        case .value(let s): sr = s
        case .absent: sr = ""
        case .failed(let e): return failed(e)
        }
        guard ElementContext.isSecure(role: r, subrole: sr) else { return .none }
        switch frame(element) {
        case .value(let f):
            let parts = [f.origin.x, f.origin.y, f.size.width, f.size.height]
            guard parts.allSatisfy(\.isFinite), f.size.width > 0, f.size.height > 0 else {
                onDetail(.boundsMissing)
                return .noBounds
            }
            return .secure(f)
        case .absent:
            onDetail(.boundsMissing)
            return .noBounds
        case .failed(let e):
            onDetail(e == .apiDisabled ? .apiDisabled : .boundsMissing)
            return e == .apiDisabled ? .noAccess : .noBounds
        }
    }

    private static func classifyBatched<E>(focus: AXRead<E>, ax: AXOps<E>,
                                           onDetail: (HoldDetail) -> Void) -> FocusedField {
        switch focus {
        case .value(let e):
            let (r, sr) = ax.readRoleAndSubrole(e)
            return classifyKnown(element: e, role: r, subrole: sr, frame: ax.frame, onDetail: onDetail)
        case .absent:
            return .none
        case .failed(let e):
            return e == .apiDisabled ? .noAccess : .unknown
        }
    }

    /// What the web path found: an element to classify, a page that would
    /// not say where its focus is, a page with no children, or a failure
    /// (both held as unknown).
    enum WebFocus<E> {
        case element(AXRead<E>)
        case page(E)
        case emptyPage
        case failed(AXError, HoldDetail)
    }
    struct WebReadFailed: Error {
        let error: AXError
        let detail: HoldDetail
    }

    /// A browser may report the page (AXWebArea) as the focused element. Ask
    /// the page for its focused element (a frame's page is asked in turn), then
    /// for the element at the caret. A caret element inside a password field
    /// counts as that field. When `!ax.secureInput()`, canvas/WebGL/cross-origin
    /// iframe read degradations on `focused(area)` / `caret(area)` or deep iframe
    /// nesting (`>= 4`) fall back to `.page(area)` so `checkPage` verifies the
    /// whole page has no password fields before releasing frames.
    static func webFocus<E>(_ focus: AXRead<E>, _ ax: AXOps<E>) -> WebFocus<E> {
        guard case .value(let top) = focus, case .value("AXWebArea") = ax.role(top) else { return .element(focus) }
        return webFocus(area: top, ax)
    }

    private static func webFocus<E>(area top: E, _ ax: AXOps<E>) -> WebFocus<E> {
        func get<T>(_ r: AXRead<T>, detail: HoldDetail) throws -> T? {
            switch r {
            case .value(let v): return v
            case .absent: return nil
            case .failed(let e): throw WebReadFailed(error: e, detail: detail)
            }
        }
        func isWebArea(_ e: E, detail: HoldDetail) throws -> Bool {
            try get(ax.role(e), detail: detail) == "AXWebArea"
        }
        func isSecure(_ e: E) throws -> Bool {
            let (r, sr) = ax.readRoleAndSubrole(e)
            return ElementContext.isSecure(
                role: try get(r, detail: .webParentErr) ?? "",
                subrole: try get(sr, detail: .webParentErr) ?? ""
            )
        }
        // The caret may sit in a part of the field (its text): up to three parents.
        func field(_ e: E) throws -> E {
            var cur = e
            for _ in 0..<3 {
                guard let p = try get(ax.parent(cur), detail: .webParentErr) else { break }
                ax.setTimeout(p)
                if try isWebArea(p, detail: .webParentErr) { break }
                if try isSecure(p) { return p }
                cur = p
            }
            return e
        }
        do {
            var area = top
            for _ in 0..<4 {  // nested frames
                guard let n = try get(ax.childCount(area), detail: .webChildCountErr) else { return .emptyPage }
                if n == 0 {
                    if try get(ax.loaded(area), detail: .webChildCountErr) == true,
                       try get(ax.editable(area), detail: .webChildCountErr) == true,
                       !ax.secureInput() {
                        return .element(.absent)
                    }
                    return .emptyPage
                }
                guard n > 0 else { return .emptyPage }
                var inner: E?
                switch ax.focused(area) {
                case .value(let f) where !ax.same(f, area):
                    ax.setTimeout(f)
                    if try !isWebArea(f, detail: .webFocusErr) { return .element(.value(try field(f))) }
                    inner = f
                case .value, .absent:
                    break
                case .failed(let e):
                    if e == .apiDisabled { throw WebReadFailed(error: e, detail: .apiDisabled) }
                    if (e == .notImplemented || e == .cannotComplete || e == .invalidUIElement), !ax.secureInput() {
                        break  // canvas/WebGL/cross-origin iframe: try caret, else degrade to whole-page checkPage
                    }
                    throw WebReadFailed(error: e, detail: ax.secureInput() ? .secureInput : .webFocusErr)
                }
                switch ax.caret(area) {
                case .value(let c) where !ax.same(c, area):
                    ax.setTimeout(c)
                    if try !isWebArea(c, detail: .webCaretErr) { return .element(.value(try field(c))) }
                case .value, .absent:
                    break
                case .failed(let e):
                    if e == .apiDisabled { throw WebReadFailed(error: e, detail: .apiDisabled) }
                    if (e == .parameterizedAttributeUnsupported || e == .attributeUnsupported
                        || e == .notImplemented || e == .noValue || e == .illegalArgument), !ax.secureInput() {
                        break  // canvas/WebGL/cross-origin iframe: degrade to whole-page checkPage
                    }
                    throw WebReadFailed(error: e, detail: ax.secureInput() ? .secureInput : .webCaretErr)
                }
                guard let next = inner else { return .page(area) }
                area = next
            }
            if !ax.secureInput() { return .page(area) }
            return .failed(.failure, .webDepthExceeded)
        } catch let f as WebReadFailed {
            return .failed(f.error, f.detail)
        } catch {
            return .failed(.failure, .unknown)
        }
    }

    /// System processes whose windows never take keyboard focus: the Dock,
    /// the menu bar and its system items. Any other process's window above
    /// the frontmost app's keeps the fallback off.
    /// Each name with the exact executables it may run from: the sealed
    /// system volume, never /System/Volumes/ (the writable data volume).
    static let nonFocusOwners: [String: Set<String>] = {
        let windowServer: Set<String> = [
            "/System/Library/PrivateFrameworks/SkyLight.framework/Versions/A/Resources/WindowServer",
            "/System/Library/PrivateFrameworks/SkyLight.framework/Resources/WindowServer",
        ]
        return [
            "Dock": ["/System/Library/CoreServices/Dock.app/Contents/MacOS/Dock"],
            "SystemUIServer": ["/System/Library/CoreServices/SystemUIServer.app/Contents/MacOS/SystemUIServer"],
            "Control Center": ["/System/Library/CoreServices/ControlCenter.app/Contents/MacOS/ControlCenter"],
            "Window Server": windowServer,
            "WindowServer": windowServer,
        ]
    }()

    /// The executable of a process (proc_pidpath); nil when it cannot be read.
    static func processPath(_ pid: pid_t) -> String? {
        var buf = [CChar](repeating: 0, count: 4 * Int(MAXPATHLEN))
        guard proc_pidpath(pid, &buf, UInt32(buf.count)) > 0 else { return nil }
        return String(cString: buf)
    }

    /// One of `nonFocusOwners`, checked by its executable too: any app can
    /// give itself one of those names, so only that name's exact system
    /// binary counts. A path that cannot be read, any other path, and anything
    /// under /System/Volumes/ do not count (the window then holds).
    static func isSystemNonFocusOwner(name: String?, pid: pid_t, path: (pid_t) -> String?) -> Bool {
        guard let name, let allowed = nonFocusOwners[name], let p = path(pid) else { return false }
        return !p.hasPrefix("/System/Volumes/") && allowed.contains(p)
    }

    /// True when `front` owns the frontmost on-screen window, at any level
    /// (CGWindowList order, front to back): no window of another process sits
    /// above that app's top window. Skipped: our own windows (the overlay),
    /// invisible or empty windows, `nonFocusOwners` running from their exact
    /// system binary, and any app's menu bar item (`isStatusItem`). False when
    /// `front` has no window on screen. `menuBars`: each screen's menu bar
    /// strip, Quartz global points. `path`: a process's executable.
    static func frontIsOnTop(_ windows: [[String: Any]], front: pid_t, excluding own: pid_t,
                             menuBars: [CGRect] = [], path: (pid_t) -> String? = processPath) -> Bool {
        for w in windows {
            guard let pid = w[kCGWindowOwnerPID as String] as? pid_t, pid != own else { continue }
            if let alpha = w[kCGWindowAlpha as String] as? Double, alpha <= 0 { continue }
            guard let b = w[kCGWindowBounds as String] as? [String: CGFloat],
                  (b["Width"] ?? 0) > 1, (b["Height"] ?? 0) > 1 else { continue }
            if pid == front { return true }
            if isSystemNonFocusOwner(name: w[kCGWindowOwnerName as String] as? String, pid: pid, path: path) { continue }
            let rect = CGRect(x: b["X"] ?? 0, y: b["Y"] ?? 0, width: b["Width"] ?? 0, height: b["Height"] ?? 0)
            if isStatusItem(layer: w[kCGWindowLayer as String] as? Int, rect: rect, menuBars: menuBars) { continue }
            return false
        }
        return false
    }

    /// A menu bar item of any app: a window at exactly the status-item level,
    /// at the top of a screen and no taller than that screen's menu bar. It
    /// does not take keyboard focus. Its dropdown or popover, and any taller
    /// or lower window at that level, is not one.
    static func isStatusItem(layer: Int?, rect: CGRect, menuBars: [CGRect]) -> Bool {
        guard layer == Int(CGWindowLevelForKey(.statusWindow)) else { return false }
        let slack: CGFloat = 0.5
        return menuBars.contains { bar in
            bar.height > 0 && rect.height <= bar.height + slack && abs(rect.minY - bar.minY) <= slack
                && rect.minX >= bar.minX - slack && rect.maxX <= bar.maxX + slack
        }
    }

    /// Each screen's menu bar strip in Quartz global points (origin at the
    /// top left of the main screen): the band between the screen's top and
    /// its visible frame. A hidden menu bar has none.
    @MainActor static func menuBarStrips() -> [CGRect] {
        guard let main = NSScreen.screens.first else { return [] }
        let top = main.frame.maxY
        return NSScreen.screens.compactMap { s in
            let height = s.frame.maxY - s.visibleFrame.maxY
            guard height > 0 else { return nil }
            return CGRect(x: s.frame.minX, y: top - s.frame.maxY, width: s.frame.width, height: height)
        }
    }

    /// `menuBarStrips()` read on the main thread and kept, so the capture
    /// thread never touches NSScreen. Refreshed when the screens change.
    /// Before the first read it is empty, so no menu bar item is skipped yet
    /// (the frame holds).
    final class MenuBars: @unchecked Sendable {
        static let shared = MenuBars()
        private let lock = NSLock()
        private var strips: [CGRect] = []
        private var watching = false

        var current: [CGRect] {
            lock.lock()
            defer { lock.unlock() }
            if !watching {
                watching = true
                Task { @MainActor in self.watch() }
            }
            return strips
        }

        @MainActor private func watch() {
            refresh()
            NotificationCenter.default.addObserver(forName: NSApplication.didChangeScreenParametersNotification,
                                                   object: nil, queue: .main) { _ in
                MainActor.assumeIsolated { self.refresh() }
            }
        }

        @MainActor private func refresh() {
            let read = SecureFieldMask.menuBarStrips()
            lock.lock()
            strips = read
            lock.unlock()
        }
    }

    static func activeDisplayCount() -> Int {
        var count: UInt32 = 0
        guard CGGetActiveDisplayList(0, nil, &count) == .success else { return 2 }
        return Int(count)
    }

    static func roleAndSubrole(_ el: AXUIElement) -> (role: AXRead<String>, subrole: AXRead<String>) {
        var raw: CFArray?
        let names = [kAXRoleAttribute, kAXSubroleAttribute] as CFArray
        let err = AXUIElementCopyMultipleAttributeValues(el, names, [], &raw)
        guard err == .success, let arr = raw as? [CFTypeRef], arr.count == 2 else {
            switch err {
            case .notImplemented, .attributeUnsupported, .illegalArgument:
                return (string(el, kAXRoleAttribute), string(el, kAXSubroleAttribute))
            default:
                let fail: AXRead<String> = .failed(err == .success ? .failure : err)
                return (fail, fail)
            }
        }
        func decode(_ slot: CFTypeRef) -> AXRead<String> {
            if let s = slot as? String { return .value(s) }
            if CFGetTypeID(slot) == AXValueGetTypeID(), AXValueGetType(slot as! AXValue) == .axError {
                var code = AXError.failure
                if AXValueGetValue(slot as! AXValue, .axError, &code) {
                    return AXRead(code, nil)
                }
                return .failed(.failure)
            }
            if CFGetTypeID(slot) == CFNullGetTypeID() { return .absent }
            return .failed(.illegalArgument)
        }
        return (decode(arr[0]), decode(arr[1]))
    }

    static let liveAX = AXOps<AXUIElement>(
        focusedApp: { element(AXUIElementCreateSystemWide(), kAXFocusedApplicationAttribute) },
        frontOnTop: { front in
            let info = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID)
            return frontIsOnTop(info as? [[String: Any]] ?? [], front: front,
                                excluding: ProcessInfo.processInfo.processIdentifier, menuBars: MenuBars.shared.current)
        },
        secureInput: { IsSecureEventInputEnabled() },
        app: { AXUIElementCreateApplication($0) },
        setTimeout: { AXUIElementSetMessagingTimeout($0, messagingTimeout) },
        focused: { element($0, kAXFocusedUIElementAttribute) },
        role: { string($0, kAXRoleAttribute) },
        subrole: { string($0, kAXSubroleAttribute) },
        roleAndSubrole: { roleAndSubrole($0) },
        frame: { frame($0) },
        windowFrame: { el in
            if case .value(let w) = element(el, kAXWindowAttribute) {
                AXUIElementSetMessagingTimeout(w, messagingTimeout)
                if case .value(let r) = frame(w) { return .value(r) }
            }
            if case .value(let w) = element(el, kAXFocusedWindowAttribute) {
                AXUIElementSetMessagingTimeout(w, messagingTimeout)
                if case .value(let r) = frame(w) { return .value(r) }
            }
            return .absent
        },
        displayCount: { activeDisplayCount() },
        appPID: { el in
            var pid: pid_t = 0
            return AXUIElementGetPid(el, &pid) == .success && pid > 0 ? pid : nil
        },
        pidHasWindowOnDisplay: { pidHasWindowOnDisplay($0, $1) },
        caret: { caretElement($0) },
        parent: { element($0, kAXParentAttribute) },
        childCount: { el in
            var n: CFIndex = 0
            let err = AXUIElementGetAttributeValueCount(el, kAXChildrenAttribute as CFString, &n)
            return AXRead(err, err == .success ? Int(n) : nil)
        },
        loaded: { bool($0, "AXLoaded") },
        editable: { isEditable($0) },
        same: { CFEqual($0, $1) },
        identity: { identity($0) },
        onPage: { rememberPage($0) },
        emptyPage: { app in
            var pid: pid_t = 0
            if AXUIElementGetPid(app, &pid) == .success, pid != getpid() {
                manualEnableQueue.async { enableManualAccessibility(pid: pid, force: true) }
            }
        },
        children: { el in
            var v: CFTypeRef?
            let err = AXUIElementCopyAttributeValue(el, kAXChildrenAttribute as CFString, &v)
            guard err == .success else { return AXRead(err, nil) }
            guard let arr = v as? [AXUIElement] else { return .failed(.illegalArgument) }
            return .value(arr)
        },
        search: { searchTextFields($0) },
        now: { ProcessInfo.processInfo.systemUptime })

    // MARK: - One web page

    /// What a check of one page found.
    public enum PageCheck: Equatable, Sendable {
        case clean  // no password field in the page
        case found  // a password field in the page
        case capped  // stopped at its limit: fields past it are not known
        case failed  // a read failed or timed out
    }

    /// Text fields at most: a search that returns this many may have more.
    static let searchLimit = 1000

    private enum PageNodeSecureRead { case secure, plain, invalidElement, failed }

    /// Password fields in one page: one AXUIElementsForSearchPredicate call
    /// for its text fields, then each one's role and subrole. When the
    /// browser does not support the search, only that page's subtree is
    /// walked, with its own budget. Single destroyed transient DOM child nodes
    /// (`kAXErrorInvalidUIElement`) are skipped without failing the whole page;
    /// root invalidation, timeouts (`cannotComplete`), and `apiDisabled` remain `.failed`.
    static func checkPage<E>(_ page: E, _ ax: AXOps<E>, maxNodes: Int = 3000, deadline: Double = 0.3) -> PageCheck {
        ax.setTimeout(page)
        func secure(_ e: E) -> PageNodeSecureRead {
            ax.setTimeout(e)
            let (roleRead, subroleRead) = ax.readRoleAndSubrole(e)
            let r: String
            switch roleRead {
            case .value(let v): r = v
            case .absent: return .plain
            case .failed(.invalidUIElement): return .invalidElement
            case .failed: return .failed
            }
            switch subroleRead {
            case .value(let sr): return ElementContext.isSecure(role: r, subrole: sr) ? .secure : .plain
            case .absent: return ElementContext.isSecure(role: r, subrole: "") ? .secure : .plain
            case .failed(.invalidUIElement): return .invalidElement
            case .failed: return .failed
            }
        }
        switch ax.search(page) {
        case .value(let fields):
            if fields.count >= searchLimit { return .capped }
            for f in fields {
                switch secure(f) {
                case .secure: return .found
                case .plain, .invalidElement: continue
                case .failed: return .failed
                }
            }
            return .clean
        case .failed:
            return .failed
        case .absent:
            break  // not supported: walk the page
        }
        let end = ax.now() + deadline
        var stack: [(el: E, isRoot: Bool)] = [(page, true)]
        var seen = 0
        while let item = stack.popLast() {
            guard seen < maxNodes, ax.now() < end else { return .capped }
            seen += 1
            switch secure(item.el) {
            case .secure: return .found  // nothing under a password field is read
            case .plain: break
            case .invalidElement:
                if item.isRoot { return .failed }
                continue
            case .failed:
                return .failed
            }
            switch ax.children(item.el) {
            case .value(let kids):
                for kid in kids { stack.append((kid, false)) }
            case .absent:
                break
            case .failed(.invalidUIElement) where !item.isRoot:
                continue
            case .failed:
                return .failed
            }
        }
        return .clean
    }

    /// AXUIElementsForSearchPredicate with the text-field search key, from
    /// the start of the page. Absent when the browser does not support it.
    static func searchTextFields(_ page: AXUIElement) -> AXRead<[AXUIElement]> {
        let predicate: [String: Any] = [
            "AXSearchKey": "AXTextFieldSearchKey", "AXResultsLimit": searchLimit, "AXDirection": "AXDirectionNext",
            "AXVisibleOnly": false, "AXImmediateDescendantsOnly": false,
        ]
        var v: CFTypeRef?
        let err = AXUIElementCopyParameterizedAttributeValue(page, "AXUIElementsForSearchPredicate" as CFString,
                                                             predicate as CFDictionary, &v)
        switch err {
        case .success:
            guard let arr = v as? [AXUIElement] else { return .absent }  // an answer it cannot give: walk
            return .value(arr)
        case .parameterizedAttributeUnsupported, .attributeUnsupported, .illegalArgument, .noValue:
            return .absent
        default:
            return .failed(err)
        }
    }

    /// Bounded LRU cache for remembered web-page AX elements so capacity pressure
    /// evicts only the single oldest entry instead of wiping all active pages.
    struct PageLRU<Value> {
        let capacity: Int
        private var storage: [Int: Value] = [:]
        private var order: [Int] = []  // oldest at index 0, most recently used at end

        init(capacity: Int = 16) {
            self.capacity = max(1, capacity)
        }

        var count: Int { storage.count }

        mutating func put(_ id: Int, value: Value) {
            if storage[id] != nil {
                storage[id] = value
                touch(id)
                return
            }
            if storage.count >= capacity, let oldest = order.first {
                order.removeFirst()
                storage.removeValue(forKey: oldest)
            }
            storage[id] = value
            order.append(id)
        }

        mutating func get(_ id: Int) -> Value? {
            guard let value = storage[id] else { return nil }
            touch(id)
            return value
        }

        private mutating func touch(_ id: Int) {
            if let idx = order.firstIndex(of: id) {
                order.remove(at: idx)
            }
            order.append(id)
        }
    }

    // The pages the probe could not see into, for `checkPage` by identity.
    private static let pagesLock = NSLock()
    nonisolated(unsafe) private static var pages = PageLRU<AXUIElement>(capacity: 16)

    static func rememberPage(_ page: AXUIElement) {
        pagesLock.lock()
        defer { pagesLock.unlock() }
        pages.put(identity(page), value: page)
    }

    static func checkRememberedPage(_ id: Int) -> PageCheck {
        pagesLock.lock()
        let page = pages.get(id)
        pagesLock.unlock()
        guard let page else { return .failed }
        return checkPage(page, liveAX)
    }

    /// An element's identity across reads: CFHash agrees with CFEqual.
    static func identity(_ el: AXUIElement) -> Int { Int(truncatingIfNeeded: CFHash(el)) }

    private static let lastFocusedPIDLock = NSLock()
    nonisolated(unsafe) private static var _lastProbedFocusedPID: (pid: pid_t?, generation: UInt64) = (nil, 0)
    nonisolated(unsafe) private static var _lastProbedHoldDetail: (detail: HoldDetail, generation: UInt64) = (.none, 0)

    /// Latest system-focused PID observed off-main by `probeFocused`, paired with
    /// a monotonic generation so capture can tell whether a fresh probe ran.
    static var lastProbedFocusedPID: (pid: pid_t?, generation: UInt64) {
        lastFocusedPIDLock.withLock { _lastProbedFocusedPID }
    }

    static var lastProbedHoldDetail: (detail: HoldDetail, generation: UInt64) {
        lastFocusedPIDLock.withLock { _lastProbedHoldDetail }
    }

    static func recordProbedHoldDetail(_ detail: HoldDetail) {
        lastFocusedPIDLock.withLock {
            _lastProbedHoldDetail = (detail, _lastProbedHoldDetail.generation &+ 1)
        }
    }

    /// Background queue for non-blocking `AXManualAccessibility` probing so it never
    /// competes with the 100 ms synchronous `Prober.run` hot path.
    private static let manualEnableQueue = DispatchQueue(label: "com.starixs.StarDive.manual-accessibility-enable", qos: .utility)

    /// The live probe: the focused application's focus scoped to the shared display,
    /// at most `focusWait` seconds.
    static func probeFocused(_ scope: Scope) -> FocusedField {
        switch scope {
        case .screen(let front, let display):
            if let front, front != getpid() {
                manualEnableQueue.async {
                    if display == nil || pidHasWindowOnDisplay(front, display!) {
                        enableManualAccessibility(pid: front)
                    }
                }
            }
        }
        final class ProbeOutcomeBox: @unchecked Sendable {
            let lock = NSLock()
            var observedPID: pid_t?
            var detail: HoldDetail = .none
        }
        let outcomeBox = ProbeOutcomeBox()
        var proberDetail: HoldDetail?
        let result = prober.run(limit: focusWait, scope: scope, onHoldDetail: { proberDetail = $0 }) {
            var observedPID: pid_t?
            var detail: HoldDetail = .none
            var ops = liveAX
            let baseFocusedApp = ops.focusedApp
            ops.focusedApp = {
                let r = baseFocusedApp()
                if case .value(let el) = r { observedPID = liveAX.appPID(el) }
                return r
            }
            ops.onHoldDetail = { detail = $0 }
            let field = focusedField(scope, ops)
            if observedPID == nil, case .screen(let front, _) = scope { observedPID = front }
            outcomeBox.lock.withLock {
                outcomeBox.observedPID = observedPID
                outcomeBox.detail = detail
            }
            return field
        }
        if let proberDetail {
            recordProbedHoldDetail(proberDetail)
        } else {
            let (observedPID, detail) = outcomeBox.lock.withLock { (outcomeBox.observedPID, outcomeBox.detail) }
            lastFocusedPIDLock.withLock {
                _lastProbedFocusedPID = (observedPID, _lastProbedFocusedPID.generation &+ 1)
                _lastProbedHoldDetail = (detail, _lastProbedHoldDetail.generation &+ 1)
            }
        }
        return result
    }

    static func caretRead<T>(_ err: AXError, _ value: T?) -> AXRead<T> {
        if err == .parameterizedAttributeUnsupported { return .absent }
        return AXRead(err, value)
    }

    /// The element at the start of a web area's selection (the caret):
    /// AXSelectedTextMarkerRange, then AXUIElementForTextMarker on its start.
    static func caretElement(_ area: AXUIElement) -> AXRead<AXUIElement> {
        var range: CFTypeRef?
        let err = AXUIElementCopyAttributeValue(area, "AXSelectedTextMarkerRange" as CFString, &range)
        guard err == .success, let range else { return AXRead(err, nil) }
        guard CFGetTypeID(range) == AXTextMarkerRangeGetTypeID() else { return .failed(.illegalArgument) }
        let start = AXTextMarkerRangeCopyStartMarker(range as! AXTextMarkerRange)
        var el: CFTypeRef?
        let e2 = AXUIElementCopyParameterizedAttributeValue(area, "AXUIElementForTextMarker" as CFString, start, &el)
        guard e2 == .success, let el else { return caretRead(e2, nil) }
        guard CFGetTypeID(el) == AXUIElementGetTypeID() else { return .failed(.illegalArgument) }
        return .value(el as! AXUIElement)
    }

    static func bool(_ el: AXUIElement, _ name: String) -> AXRead<Bool> {
        var v: CFTypeRef?
        let err = AXUIElementCopyAttributeValue(el, name as CFString, &v)
        guard err == .success else { return AXRead(err, nil) }
        guard let b = v as? Bool else { return .failed(.illegalArgument) }
        return .value(b)
    }

    static func isEditable(_ el: AXUIElement) -> AXRead<Bool> {
        let read = bool(el, "AXEditable")
        guard case .absent = read else { return read }
        var settable: DarwinBoolean = false
        let err = AXUIElementIsAttributeSettable(el, kAXValueAttribute as CFString, &settable)
        guard err == .success else { return AXRead(err, nil) }
        return .value(settable.boolValue)
    }

    static func element(_ el: AXUIElement, _ name: String) -> AXRead<AXUIElement> {
        var v: CFTypeRef?
        let err = AXUIElementCopyAttributeValue(el, name as CFString, &v)
        guard err == .success, let v else { return AXRead(err, nil) }
        guard CFGetTypeID(v) == AXUIElementGetTypeID() else { return .failed(.illegalArgument) }
        return .value(v as! AXUIElement)
    }

    static func string(_ el: AXUIElement, _ name: String) -> AXRead<String> {
        var v: CFTypeRef?
        let err = AXUIElementCopyAttributeValue(el, name as CFString, &v)
        guard err == .success else { return AXRead(err, nil) }
        guard let s = v as? String else { return .failed(.illegalArgument) }  // an unreadable role
        return .value(s)
    }

    static func frame(_ el: AXUIElement) -> AXRead<CGRect> {
        var p: CFTypeRef?, s: CFTypeRef?
        let pe = AXUIElementCopyAttributeValue(el, kAXPositionAttribute as CFString, &p)
        guard pe == .success else { return AXRead(pe, nil) }
        let se = AXUIElementCopyAttributeValue(el, kAXSizeAttribute as CFString, &s)
        guard se == .success else { return AXRead(se, nil) }
        guard let p, let s, CFGetTypeID(p) == AXValueGetTypeID(), CFGetTypeID(s) == AXValueGetTypeID() else {
            return .failed(.illegalArgument)
        }
        var point = CGPoint.zero, size = CGSize.zero
        guard AXValueGetValue(p as! AXValue, .cgPoint, &point), AXValueGetValue(s as! AXValue, .cgSize, &size) else {
            return .failed(.illegalArgument)
        }
        return .value(CGRect(origin: point, size: size))
    }

    // MARK: - The scan (best effort)

    /// Secure fields in `pid`'s windows: bounds only, never values. Every
    /// element gets the messaging timeout, and the walk stops at `maxNodes`
    /// or after `deadline` seconds, so a hung app cannot stall later scans.
    public struct Scan: Equatable, Sendable {
        public var rects: [CGRect]
        public var capped = false  // stopped at maxNodes or the deadline: fields past it are not found
    }

    static func scanSecure(pid: pid_t, maxNodes: Int = 1500, deadline: Double = 0.3) -> Scan {
        // Our native windows need no Chromium flag, and main (where our own
        // scan runs, #1280) stays off the lock held while setting it.
        if pid != getpid() { enableManualAccessibility(pid: pid) }
        let app = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(app, messagingTimeout)
        let end = ProcessInfo.processInfo.systemUptime + deadline
        func late() -> Bool { ProcessInfo.processInfo.systemUptime >= end }
        func text(_ r: AXRead<String>) -> String { if case .value(let s) = r { return s }; return "" }
        var out = Scan(rects: [])
        // (element, role): the role is read when an element is pushed, so web
        // areas can go on top and be walked before their siblings.
        func tagged(_ els: [AXUIElement]) -> [(AXUIElement, String)] {
            var tagged: [(AXUIElement, String)] = []
            for el in els {
                if late() { out.capped = true; break }
                AXUIElementSetMessagingTimeout(el, messagingTimeout)
                tagged.append((el, text(string(el, kAXRoleAttribute))))
            }
            return tagged.filter { $0.1 != "AXWebArea" } + tagged.filter { $0.1 == "AXWebArea" }
        }
        var stack = tagged(elements(app, kAXWindowsAttribute))
        var seen = 0
        while let (el, role) = stack.popLast() {
            guard seen < maxNodes, !late() else { out.capped = true; break }
            seen += 1
            if ElementContext.isSecure(role: role, subrole: text(string(el, kAXSubroleAttribute))) {
                if case .value(let f) = frame(el), [f.origin.x, f.origin.y, f.size.width, f.size.height].allSatisfy(\.isFinite),
                   f.size.width > 0, f.size.height > 0 { out.rects.append(f) }
                continue  // nothing under a password field is read
            }
            stack += tagged(elements(el, kAXChildrenAttribute))
        }
        return out
    }

    static func elements(_ el: AXUIElement, _ name: String) -> [AXUIElement] {
        var v: CFTypeRef?
        guard AXUIElementCopyAttributeValue(el, name as CFString, &v) == .success, let arr = v as? [AXUIElement] else { return [] }
        return arr
    }

    // MARK: - Electron apps and Chromium browsers

    private static let manualLock = NSLock()
    nonisolated(unsafe) private static var manual = ManualLedger()
    /// Writes the flipped list in order, off the probe's lock.
    private static let saveQueue = DispatchQueue(label: "com.starixs.StarDive.manual-accessibility-save")
    /// Where the flipped list is kept, so a crash or a forced quit cannot
    /// leave apps changed: set back at the next launch. Set by the app; nil
    /// (tests, tools) keeps the list in memory only.
    nonisolated(unsafe) public static var manualStateFile: URL?

    /// What became of asking one process for the flag.
    enum FlagOutcome: Equatable {
        case flipped  // it was off and this app turned it on: ours to set back
        case alreadyOn  // another assistive app, or the user: not ours to turn off
        case unsupported  // the process does not implement AXManualAccessibility
        case failed  // transient failure: asked again later
    }

    /// Which processes (by process instance, not pid: a process that reuses a
    /// pid is asked again) were asked, reported unsupported, failed transiently,
    /// or had the flag turned on by this app. Kept apart from AX so its rules are tested.
    struct ManualLedger {
        var asked = Set<ProcessIdentity>()
        /// Returned attributeUnsupported / notImplemented on initial probe.
        /// Not retried during routine scans; an empty web area may trigger one forced re-probe.
        var unsupported = Set<ProcessIdentity>()
        var forceTried = Set<ProcessIdentity>()
        var failedAt: [ProcessIdentity: Double] = [:]
        /// Turned on by this app: set back when capture stops and when the app quits.
        var flipped: [ProcessIdentity] = []
        /// A process whose set failed transiently is asked again after this many seconds.
        static let retryAfter = 2.0

        func due(_ id: ProcessIdentity, now: Double, force: Bool = false) -> Bool {
            guard !asked.contains(id) else { return false }
            if unsupported.contains(id) { return force && !forceTried.contains(id) }
            return failedAt[id].map { now - $0 >= Self.retryAfter } ?? true
        }

        /// Record an answer. True when the flipped list changed.
        mutating func record(_ id: ProcessIdentity, _ outcome: FlagOutcome, now: Double, force: Bool = false) -> Bool {
            switch outcome {
            case .flipped, .alreadyOn:
                asked.insert(id)
                unsupported.remove(id)
                failedAt[id] = nil
                guard outcome == .flipped else { return false }
                flipped.append(id)
                return true
            case .unsupported:
                failedAt[id] = nil
                if force || unsupported.contains(id) {
                    forceTried.insert(id)
                    asked.insert(id)
                } else {
                    unsupported.insert(id)
                }
                return false
            case .failed:
                failedAt[id] = now
                return false
            }
        }
    }

    /// Turn the flag on unless it already is. Processes that do not support
    /// AXManualAccessibility answer attributeUnsupported / notImplemented and
    /// are recorded without side effects.
    static func turnOn<E>(_ app: E, read: (E) -> AXRead<Bool>, set: (E) -> AXError) -> FlagOutcome {
        if case .value(true) = read(app) { return .alreadyOn }
        switch set(app) {
        case .success: return .flipped
        case .attributeUnsupported, .notImplemented, .actionUnsupported: return .unsupported
        default: return .failed
        }
    }

    /// Chromium-based browsers, Electron apps, CEF shells, and other embedded
    /// web runtimes build their accessibility tree only when asked, through
    /// AXManualAccessibility. Probe by capability rather than bundle allowlist:
    /// native apps answer unsupported once and are cached; supporting apps have
    /// the flag read first, set only when off, and restored afterwards
    /// (`restoreManualAccessibility`). (AXEnhancedUserInterface is never set:
    /// it changes window behaviour.)
    /// `force`: retry once even if an earlier probe returned unsupported (e.g.
    /// an app whose embedded web view loaded lazily and showed an empty page).
    static func enableManualAccessibility(pid: pid_t, force: Bool = false) {
        guard pid != getpid() else { return }
        manualLock.lock()
        defer { manualLock.unlock() }
        let now = ProcessInfo.processInfo.systemUptime
        guard let id = ProcessIdentity.of(pid), manual.due(id, now: now, force: force) else { return }
        let app = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(app, messagingTimeout)
        let outcome = turnOn(app, read: { el in
            var current: CFTypeRef?
            let err = AXUIElementCopyAttributeValue(el, manualAccessibility, &current)
            return AXRead(err, current as? Bool)
        }, set: { AXUIElementSetAttributeValue($0, manualAccessibility, kCFBooleanTrue) })
        if manual.record(id, outcome, now: now, force: force), let file = manualStateFile {
            let list = manual.flipped
            saveQueue.async { saveFlipped(list, to: file) }  // enqueued in order; written off the lock
        }
    }

    /// Turn AXManualAccessibility back off in every process this app turned
    /// it on for, and forget them. Called when the session closes and when
    /// the app quits, never on a capture restart inside a session (a restart
    /// would race the next capture's check). Synchronous and under the lock,
    /// so no check interleaves. A process that restarted under the same pid
    /// is left alone. After a crash or SIGKILL of StarDive the saved list is
    /// set back at the next launch (`restoreAfterCrash`).
    public static func restoreManualAccessibility() {
        manualLock.lock()
        for id in manual.flipped where ProcessIdentity.stillBound(id, current: ProcessIdentity.of(id.pid)) {
            let app = AXUIElementCreateApplication(id.pid)
            AXUIElementSetMessagingTimeout(app, messagingTimeout)
            AXUIElementSetAttributeValue(app, manualAccessibility, kCFBooleanFalse)
        }
        manual = ManualLedger()
        manualLock.unlock()
        // After any write still queued, and before returning: the app may be quitting.
        if let file = manualStateFile { saveQueue.sync { saveFlipped([], to: file) } }
    }

    /// The most rows the file keeps (the newest): enough for every app a
    /// session touches, small enough to read at launch.
    static let maxSavedRows = 64

    /// The flipped list on disk: [pid, start seconds, start microseconds]
    /// rows, the newest `maxSavedRows`; no file when empty.
    static func saveFlipped(_ ids: [ProcessIdentity], to file: URL) {
        guard !ids.isEmpty else {
            try? FileManager.default.removeItem(at: file)
            return
        }
        let rows = ids.suffix(maxSavedRows).map { [Int($0.pid), $0.startSec, $0.startUsec] }
        if let data = try? JSONEncoder().encode(rows) { try? data.write(to: file, options: .atomic) }
    }

    static func loadFlipped(from file: URL) -> [ProcessIdentity] {
        guard let data = try? Data(contentsOf: file), let rows = try? JSONDecoder().decode([[Int]].self, from: data) else { return [] }
        return rows.compactMap { r in
            r.count == 3 ? ProcessIdentity(pid: Int32(truncatingIfNeeded: r[0]), startSec: r[1], startUsec: r[2]) : nil
        }
    }

    /// At launch, before any capture: a previous run that crashed or was
    /// killed left these processes with AXManualAccessibility on. Each one
    /// still running as the same process instance is set back; the list is
    /// then forgotten.
    public static func restoreAfterCrash() {
        guard let file = manualStateFile else { return }
        restoreAfterCrash(file: file, current: { ProcessIdentity.of($0) }, setOff: { pid in
            let app = AXUIElementCreateApplication(pid)
            AXUIElementSetMessagingTimeout(app, messagingTimeout)
            AXUIElementSetAttributeValue(app, manualAccessibility, kCFBooleanFalse)
        })
    }

    static func restoreAfterCrash(file: URL, current: (pid_t) -> ProcessIdentity?, setOff: (pid_t) -> Void) {
        for id in loadFlipped(from: file) where ProcessIdentity.stillBound(id, current: current(id.pid)) {
            setOff(id.pid)
        }
        try? FileManager.default.removeItem(at: file)
    }

    static let manualAccessibility = "AXManualAccessibility" as CFString
}

/// Runs one focused-element probe at a time on its own queue and waits at
/// most `limit` seconds. A probe still running (a hung app) means the next
/// frames get `unknown` until it returns, so they are held, never sent blind.
/// If a scoped probe exceeds `limit` (including when `DispatchSemaphore.wait`
/// wakes late with `.success`), the late answer is discarded and the same
/// scope keeps returning `unknown` for `limit` seconds.
final class Prober: @unchecked Sendable {
    private let queue = DispatchQueue(label: "com.starixs.StarDive.secure-focus", qos: .userInitiated)
    private let admission = DispatchSemaphore(value: 1)
    private let lock = NSLock()
    private var busy = false
    /// Owned solely by the caller holding `admission`.
    private var timedOut: (scope: SecureFieldMask.Scope, until: DispatchTime)?
    private let now: () -> DispatchTime

    init(now: @escaping () -> DispatchTime = DispatchTime.now) {
        self.now = now
    }

    final class Box: @unchecked Sendable { var value = SecureFieldMask.FocusedField.unknown }

    func run(limit: Double, scope: SecureFieldMask.Scope? = nil,
             onHoldDetail: ((SecureFieldMask.HoldDetail) -> Void)? = nil,
             _ work: @escaping () -> SecureFieldMask.FocusedField) -> SecureFieldMask.FocusedField {
        // Display streams can sample on the same refresh. Give each caller
        // its own probe within one budget, including time in the queue.
        // If the previous probe timed out and is still running, busy keeps
        // rejecting new work immediately. Never reuse a pass verdict: only a
        // same-scope hold after exceeding `limit` is kept for one `limit`.
        let deadline = now() + limit
        guard admission.wait(timeout: deadline) == .success else {
            onHoldDetail?(.proberAdmissionTimeout)
            return .unknown
        }
        defer { admission.signal() }
        let admitted = now()
        guard admitted < deadline else {
            onHoldDetail?(.proberAdmissionTimeout)
            return .unknown
        }
        if let scope, let prev = timedOut, prev.scope == scope, admitted < prev.until {
            onHoldDetail?(.proberCooldown)
            return .unknown
        }
        lock.lock()
        if busy {
            lock.unlock()
            onHoldDetail?(.proberBusy)
            return .unknown
        }
        busy = true
        lock.unlock()
        let done = DispatchSemaphore(value: 0)
        let box = Box()
        queue.async { [self] in
            let r = work()
            lock.lock()
            box.value = r
            busy = false
            lock.unlock()
            done.signal()
        }
        let waited = done.wait(timeout: deadline)
        let finished = now()
        guard waited == .success, finished < deadline else {
            if let scope { timedOut = (scope, finished + limit) }
            onHoldDetail?(.proberTimeout)
            return .unknown
        }
        if let scope, timedOut?.scope == scope { timedOut = nil }
        lock.lock()
        defer { lock.unlock() }
        return box.value
    }
}
