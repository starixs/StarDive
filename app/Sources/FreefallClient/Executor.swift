import AppKit
import ApplicationServices
import Carbon
import Foundation
import FreefallCore

/// What happened when one command ran.
public struct ExecOutcome: Sendable {
    public var ok: Bool
    public var error: String?
    /// How it was done: "ax-press", "ax-focus", "ax-insert", "ax-value", "ax-confirm", "pid-events",
    /// "hid-events", "virtual", "noop".
    public var via: String
    /// Session-clock time when the OS event (or AX call) was issued.
    public var postedAt: Double?
    /// AX read-back and other facts for `computer.command.results.observed`.
    public var observed: [String: String]
    /// The OS events this command maps to.
    public var planned: [OSEvent]
    /// Global target point, when the command has one.
    public var cursor: CGPoint?
    /// For the user only (client log, pill), never sent to the brain: may
    /// name other apps, e.g. "Blocked by Slack".
    public var localNote: String?
    /// `point #N`: the element's frame now (global points), for the overlay.
    /// Local only, never sent.
    public var area: CGRect?

    public init(ok: Bool, error: String? = nil, via: String, postedAt: Double? = nil, observed: [String: String] = [:],
                planned: [OSEvent] = [], cursor: CGPoint? = nil)
    {
        self.ok = ok
        self.error = error
        self.via = via
        self.postedAt = postedAt
        self.observed = observed
        self.planned = planned
        self.cursor = cursor
    }

    public var observedJSON: JSONValue {
        var o: [String: JSONValue] = ["via": .string(via)]
        for (k, v) in observed { o[k] = .string(v) }
        if !ok && via != "none" && via != "noop" && via != "overlay" && o["posted"] == nil {
            o["posted"] = .string("unknown")
        }
        return .object(o)
    }
}

/// Runs parsed commands in one of two modes.
///
/// * drive (default): real `CGEventPost` to the HID stream (moves the pointer).
/// * background: AX first (press, focus, insert text, confirm), else
///   `CGEventPostToPid` to the target app; the real pointer never moves.
///
/// Tracks held keys and buttons and releases them on stop, NACK or crash.
/// Every posted event carries `StarDive.eventTag`.
public final class Executor {
    public var mode: InputMode
    private var _sharedDisplay: DisplayGeometry?
    var sharedDisplay: DisplayGeometry? {
        get { stateLock.withLock { _sharedDisplay } }
        set { stateLock.withLock { _sharedDisplay = newValue } }
    }
    /// Fail closed when a shared display is required (live capture enabled) but not resolved.
    private var _requireSharedDisplay = false
    var requireSharedDisplay: Bool {
        get { stateLock.withLock { _requireSharedDisplay } }
        set { stateLock.withLock { _requireSharedDisplay = newValue } }
    }
    /// Test hook: explicit focused-window bounds override for a PID (Quartz global points).
    var focusedBounds: (pid_t) -> CGRect? = { _ in nil } {
        didSet { hasCustomFocusedBounds = true }
    }
    private var hasCustomFocusedBounds = false
    /// Active displays (replaceable in tests). Empty on non-live posters unless injected.
    var activeDisplays: () -> [DisplayGeometry]
    /// On-screen window bounds for one PID (Quartz global points, replaceable in tests).
    var windowBoundsForPID: (pid_t) -> [CGRect]
    /// System-wide AX keyboard-focused PID (catches non-activating panels like Spotlight/Raycast/1Password).
    var systemFocusedPID: () -> pid_t? {
        didSet { hasCustomSystemFocusedPID = true }
    }
    private(set) var hasCustomSystemFocusedPID = false
    /// Test hook: explicit window owner PID lookup at a global Quartz point.
    var pidAtPoint: (CGPoint) -> pid_t? = { _ in nil } {
        didSet { hasCustomPidAtPoint = true }
    }
    private var hasCustomPidAtPoint = false
    /// Replaceable folder-gesture hooks (default to live AX/CGWindowList checks).
    var resolveBoundFolderHit: (ElementEntry<AXNode>, pid_t, CGPoint) -> FileRowHit? = { Executor.boundFolderHit($0, pid: $1, point: $2) }
    var resolveFolderReceiver: (CGPoint, pid_t) -> Int? = { Executor.folderReceiver($0, target: $1) }
    var areFolderModifiersClear: () -> Bool = { FolderMenu.modifiersClear() }

    /// Default check for whether a Quartz global point lands on StarDive's own interactive floating UI
    /// (such as the Agent Island or Corner Answer).
    static func defaultHitsOwnFloatingWindow(_ pt: CGPoint) -> Bool {
        if let island = OwnWindows.islandFrameSnapshot, island.contains(pt) { return true }
        return OwnWindows.snapshot().takingClicks.contains(where: { $0.contains(pt) })
    }

    /// Checks whether a Quartz global point lands on StarDive's own interactive floating UI.
    /// Replaceable in tests for isolation; wired by `ClientSession` to its own-island check
    /// (used for user-takeover exemption and fallback non-pass-through safety).
    var hitsOwnFloatingWindow: (CGPoint) -> Bool = Executor.defaultHitsOwnFloatingWindow

    /// Replaceable test hook for detecting a non-pass-through StarDive window (such as
    /// Settings, Onboarding, History, or Feedback) at a Quartz global point.
    /// When `nil` and using a live `CGEventPoster`, queries WindowServer skipping
    /// pass-through floating panels (`IslandPanel`, `CornerAnswerPanel`, `PinnedSurfacePanel`).
    var nonPassThroughOwnWindowAtPoint: ((CGPoint) -> Bool)?

    /// Delay (ms) before restoring `ignoresMouseEvents = false` on pass-through floating
    /// panels after posting HID mouse events, giving macOS WindowServer time to route the
    /// queued events through the transparent panel to the underlying app. Tests may set `0`.
    var floatingPassThroughRestoreDelayMs: Int = 35

    private func pointerGeometry(for cmd: Command, cursor: CGPoint?, mapping: Mapping?) -> (points: [CGPoint], segments: [(CGPoint, CGPoint)]) {
        switch cmd {
        case .holdMouse, .releaseMouse:
            let current = pointerLocation()
            let pt = CGPoint(x: current.x, y: current.y)
            return ([pt], [])
        case .release(let key) where key == "all":
            guard held.button != nil else { return ([], []) }
            let current = pointerLocation()
            let pt = CGPoint(x: current.x, y: current.y)
            return ([pt], [])
        case .move:
            guard let dest = cursor else { return ([], []) }
            if held.button != nil {
                let current = pointerLocation()
                let origin = CGPoint(x: current.x, y: current.y)
                return ([origin, dest], [(origin, dest)])
            }
            return ([dest], [])
        case .click, .double, .scroll:
            return (cursor.map { [$0] } ?? [], [])
        case .drag(_, _, let x2, let y2, let waypoints):
            var pts: [CGPoint] = []
            if let cursor { pts.append(cursor) }
            if let m = mapping {
                for wp in waypoints {
                    let g = m.toGlobal(Double(wp.x), Double(wp.y))
                    pts.append(CGPoint(x: g.x, y: g.y))
                }
                let drop = m.toGlobal(Double(x2), Double(y2))
                pts.append(CGPoint(x: drop.x, y: drop.y))
            }
            var segs: [(CGPoint, CGPoint)] = []
            if pts.count >= 2 {
                for i in 0..<(pts.count - 1) {
                    segs.append((pts[i], pts[i + 1]))
                }
            }
            return (pts, segs)
        default:
            return ([], [])
        }
    }

    private func isBlockingNonPassThroughOwnWindow(_ pt: CGPoint) -> Bool {
        if let custom = nonPassThroughOwnWindowAtPoint {
            if custom(pt) { return true }
        } else if poster is CGEventPoster {
            if Apps.pidAt(pt, excludingWindowNumbers: OwnWindows.passThroughWindowNumbers()) == ownPID {
                return true
            }
        }
        let passMatch = OwnWindows.matchingPassThroughPanels(points: [pt])
        if !passMatch.panels.isEmpty {
            return passMatch.blockedByDrag || OwnWindows.hasNonPassThroughTakingClicks(at: pt)
        }
        return hitsOwnFloatingWindow(pt)
    }

    /// True only when a Drive pointer command would hit a blocking StarDive window that
    /// cannot be passed through (a normal StarDive window like Settings, an actively
    /// user-dragged Island, or an unregistered non-pass-through floating control).
    /// Registered floating UI (`IslandPanel`, `CornerAnswerPanel`, `PinnedSurfacePanel`)
    /// is NOT blocking — `execute()` temporarily makes it click-through during HID dispatch.
    func driveHitsBlockingOwnWindow(_ cmd: Command, cursor: CGPoint?, mapping: Mapping?) -> Bool {
        switch cmd {
        case .holdMouse, .click, .double, .scroll, .drag:
            break
        case .move where held.button != nil:
            break
        default:
            return false
        }
        let geom = pointerGeometry(for: cmd, cursor: cursor, mapping: mapping)
        guard !geom.points.isEmpty else { return false }
        let match = OwnWindows.matchingPassThroughPanels(points: geom.points, segments: geom.segments)
        if match.blockedByDrag { return true }
        return geom.points.contains(where: isBlockingNonPassThroughOwnWindow)
    }

    static func isValidBounds(_ rect: CGRect) -> Bool {
        [rect.origin.x, rect.origin.y, rect.size.width, rect.size.height].allSatisfy(\.isFinite)
            && !rect.isEmpty && !rect.isInfinite && !rect.isNull
    }

    /// On-screen focusable windows for `pid` in Quartz global points, including overlays
    /// and SecurityAgent dialogs up to cursor level while excluding system non-focus owners,
    /// StarDive's own full-screen overlays, and menu-bar status icons (`layer == 25`).
    static func onScreenWindows(for pid: pid_t) -> [CGRect] {
        guard let info = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
            return []
        }
        return onScreenWindows(from: info, for: pid, ownPID: getpid(),
                               menuBars: SecureFieldMask.MenuBars.shared.current,
                               path: SecureFieldMask.processPath)
    }

    static func onScreenWindows(
        from info: [[String: Any]],
        for pid: pid_t,
        ownPID: pid_t = getpid(),
        menuBars: [CGRect] = SecureFieldMask.MenuBars.shared.current,
        path: (pid_t) -> String? = SecureFieldMask.processPath
    ) -> [CGRect] {
        let cursorLayer = Int(CGWindowLevelForKey(.cursorWindow))
        let ownOverlayLayer = Int(CGWindowLevelForKey(.screenSaverWindow)) - 1
        return info.compactMap { w in
            let owner = (w[kCGWindowOwnerPID as String] as? pid_t) ?? (w[kCGWindowOwnerPID as String] as? Int).map(pid_t.init)
            guard owner == pid else { return nil }
            if SecureFieldMask.isSystemNonFocusOwner(name: w[kCGWindowOwnerName as String] as? String, pid: pid, path: path) {
                return nil
            }
            let layer = (w[kCGWindowLayer as String] as? Int) ?? 0
            guard layer >= 0 && layer < cursorLayer else { return nil }
            if pid == ownPID && layer >= ownOverlayLayer { return nil }
            if let alpha = w[kCGWindowAlpha as String] as? Double, alpha <= 0.01 { return nil }
            guard let b = w[kCGWindowBounds as String] as? [String: CGFloat] else { return nil }
            let rect = CGRect(x: b["X"] ?? 0, y: b["Y"] ?? 0, width: b["Width"] ?? 0, height: b["Height"] ?? 0)
            guard isValidBounds(rect), rect.width >= 16, rect.height >= 16 else { return nil }
            guard !SecureFieldMask.isMenuBarStatusItem(layer: layer, rect: rect, menuBars: menuBars) else { return nil }
            return rect
        }
    }

    /// Evaluates AX focus bounds precedence lazily: enclosing AXWindow -> focused element
    /// frame (catches popovers/panels without AXWindow) -> app focused/main window.
    static func resolveFocusedBoundsOnSharedDisplay(
        sharedArea: CGRect,
        focusedWindow: () -> CGRect?,
        focusedRole: () -> String?,
        focusedElement: () -> CGRect?,
        appFocusedWindow: () -> CGRect?,
        appMainWindow: () -> CGRect?
    ) -> Bool? {
        if let rect = focusedWindow(), isValidBounds(rect) {
            return sharedArea.contains(CGPoint(x: rect.midX, y: rect.midY))
        }
        if focusedRole() != "AXScrollArea", let rect = focusedElement(), isValidBounds(rect),
           rect.width <= sharedArea.width * 1.15 && rect.height <= sharedArea.height * 1.15 {
            return sharedArea.contains(CGPoint(x: rect.midX, y: rect.midY))
        }
        if let rect = appFocusedWindow(), isValidBounds(rect) {
            return sharedArea.contains(CGPoint(x: rect.midX, y: rect.midY))
        }
        if let rect = appMainWindow(), isValidBounds(rect) {
            return sharedArea.contains(CGPoint(x: rect.midX, y: rect.midY))
        }
        return nil
    }

    static func liveSystemFocusedPID() -> pid_t? {
        guard AXPermission.trusted else { return nil }
        var focusedApp: CFTypeRef?
        let err = AXUIElementCopyAttributeValue(AXUIElementCreateSystemWide(), kAXFocusedApplicationAttribute as CFString, &focusedApp)
        guard err == .success, let focusedApp, CFGetTypeID(focusedApp) == AXUIElementGetTypeID() else { return nil }
        var pid: pid_t = 0
        guard AXUIElementGetPid(focusedApp as! AXUIElement, &pid) == .success, pid > 0 else { return nil }
        return pid
    }

    /// Resolves whether `pid`'s keyboard focus lies on `sharedDisplay`.
    /// Verifies `sharedDisplay` is still present in `allDisplays` (by exact ID and bounds),
    /// short-circuits allow on single-display Macs whose sole display matches `sharedDisplay`,
    /// prefers enclosing AX windows, and falls back to `CGWindowList` when AX is unavailable.
    static func resolveWindowOnSharedDisplay(
        pid: pid_t,
        sharedDisplay: DisplayGeometry,
        allDisplays: [DisplayGeometry],
        windowBoundsForPID: (pid_t) -> [CGRect]
    ) -> Bool {
        guard allDisplays.contains(sharedDisplay) else { return false }
        if allDisplays.count == 1 { return true }
        let sharedArea = CGRect(x: sharedDisplay.x, y: sharedDisplay.y, width: sharedDisplay.widthPt, height: sharedDisplay.heightPt)
        if AXPermission.trusted {
            let root = AXNode.application(pid: pid)
            AXUIElementSetMessagingTimeout(root.element, 0.1)
            let focused = root.focused
            if let focused { AXUIElementSetMessagingTimeout(focused.element, 0.1) }
            if let decision = resolveFocusedBoundsOnSharedDisplay(
                sharedArea: sharedArea,
                focusedWindow: {
                    guard let win = focused?.node(kAXWindowAttribute) else { return nil }
                    AXUIElementSetMessagingTimeout(win.element, 0.1)
                    return win.frame
                },
                focusedRole: { focused?.role },
                focusedElement: { focused?.frame },
                appFocusedWindow: {
                    guard let win = root.node(kAXFocusedWindowAttribute) else { return nil }
                    AXUIElementSetMessagingTimeout(win.element, 0.1)
                    return win.frame
                },
                appMainWindow: {
                    guard let win = root.node(kAXMainWindowAttribute) else { return nil }
                    AXUIElementSetMessagingTimeout(win.element, 0.1)
                    return win.frame
                }
            ) {
                return decision
            }
        }
        // Fallback when AX returns nil / times out (background Electron, Web, Qt, Open/Save panels):
        // allow iff the process has on-screen windows on the shared screen and NONE on unshared displays.
        let wins = windowBoundsForPID(pid)
        guard !wins.isEmpty else { return false }
        let hasOnShared = wins.contains { sharedArea.contains(CGPoint(x: $0.midX, y: $0.midY)) }
        let hasOnUnshared = wins.contains { !sharedArea.contains(CGPoint(x: $0.midX, y: $0.midY)) }
        return hasOnShared && !hasOnUnshared
    }

    private func isSharedDisplayActive(_ display: DisplayGeometry) -> Bool {
        let displays = activeDisplays()
        if poster is CGEventPoster || !displays.isEmpty {
            return displays.contains(display)
        }
        return true
    }

    /// Frame coordinates cannot constrain a keystroke. Check its actual
    /// destination on the enclosing window, including two windows of the same
    /// app on different displays.
    func acceptsSharedDisplayKey(_ pid: pid_t?) -> Bool {
        let (display, required) = stateLock.withLock { (_sharedDisplay, _requireSharedDisplay) }
        guard let display else { return !required }
        guard isSharedDisplayActive(display) else { return false }
        guard let pid, pid != ownPID else { return false }
        let area = CGRect(x: display.x, y: display.y, width: display.widthPt, height: display.heightPt)
        if hasCustomFocusedBounds {
            guard let rect = focusedBounds(pid), Self.isValidBounds(rect) else { return false }
            return area.contains(CGPoint(x: rect.midX, y: rect.midY))
        }
        return Self.resolveWindowOnSharedDisplay(
            pid: pid,
            sharedDisplay: display,
            allDisplays: activeDisplays(),
            windowBoundsForPID: windowBoundsForPID
        )
    }

    /// Effective Drive keyboard focus PID: prefers a non-activating panel (`systemFocusedPID`)
    /// when distinct from `frontmostPID`.
    func effectiveDriveFocusPID() -> pid_t? {
        let front = frontmostPID()
        if let sys = systemFocusedPID(), sys != front { return sys }
        return front
    }

    /// For Drive-mode HID keyboard events, also check the system-wide focused PID so
    /// non-activating panels (Spotlight, Raycast, 1Password) on an unshared display are blocked.
    func acceptsSharedDisplayHIDKey() -> Bool {
        let (display, required) = stateLock.withLock { (_sharedDisplay, _requireSharedDisplay) }
        guard display != nil || required else { return true }
        return acceptsSharedDisplayKey(effectiveDriveFocusPID())
    }

    /// Checks whether a global Quartz point sits on the currently active shared display.
    func acceptsSharedDisplayPoint(_ point: CGPoint?) -> Bool {
        let (display, required) = stateLock.withLock { (_sharedDisplay, _requireSharedDisplay) }
        guard let display else { return !required }
        guard isSharedDisplayActive(display) else { return false }
        guard let point, point.x.isFinite && point.y.isFinite else { return false }
        return display.contains(point.x, point.y)
    }

    /// Checks whether a global Quartz rectangle (e.g., an AX element's frame) sits on the shared display.
    func acceptsSharedDisplayRect(_ rect: CGRect?) -> Bool {
        let (display, required) = stateLock.withLock { (_sharedDisplay, _requireSharedDisplay) }
        guard let display else { return !required }
        guard isSharedDisplayActive(display) else { return false }
        guard let rect, Self.isValidBounds(rect) else { return false }
        let area = CGRect(x: display.x, y: display.y, width: display.widthPt, height: display.heightPt)
        return area.contains(CGPoint(x: rect.midX, y: rect.midY))
    }
    /// Optional client-side AX pre-click guard (`ClickPacing` countdown) for zero-server-gate modes.
    public var localAXGuard: LocalAXGuard?
    public let poster: EventPoster
    public let clock: SessionClock
    private let stateLock = NSLock()
    /// Fine-grained lock serializing `postAll` event dispatch + `held` updates
    /// against `releaseAll()`, while keeping `cancel()` strictly on `stateLock`
    /// so `cancel()` can run re-entrantly or from `CGEventTap` without deadlocking.
    private let postLock = NSLock()
    private var _held = HeldState()
    public var held: HeldState {
        get { stateLock.withLock { _held } }
        set { stateLock.withLock { _held = newValue } }
    }
    private var _cancelled = false
    /// Set by `cancel()` on stop/takeover so polling loops abort immediately.
    public var cancelled: Bool {
        get { stateLock.withLock { _cancelled } }
        set { stateLock.withLock { _cancelled = newValue } }
    }
    public func cancel() { cancelled = true }
    /// Where the last posted pointer event went, and where the held mouse
    /// button went down (global points). A stop lets go there, not over
    /// whatever the pointer was dragged onto.
    private var _lastPoint: CGPoint?
    var lastPoint: CGPoint? {
        get { stateLock.withLock { _lastPoint } }
        set { stateLock.withLock { _lastPoint = newValue } }
    }
    private var _pressedAt: CGPoint?
    public var pressedAt: CGPoint? {
        get { stateLock.withLock { _pressedAt } }
        set { stateLock.withLock { _pressedAt = newValue } }
    }
    /// Our own pid, never targeted.
    let ownPID = ProcessInfo.processInfo.processIdentifier
    /// Where the last pid-targeted command went (keyboard follows the last click).
    private var _lastPID: pid_t?
    public var lastPID: pid_t? {
        get { stateLock.withLock { _lastPID } }
        set { stateLock.withLock { _lastPID = newValue } }
    }
    /// Background mode tries AX before events. Off = always CGEventPostToPid.
    public var preferAX = true
    /// OS events actually posted (not planned), for proofs and tests.
    private var _postedCount = 0
    public private(set) var postedCount: Int {
        get { stateLock.withLock { _postedCount } }
        set { stateLock.withLock { _postedCount = newValue } }
    }
    /// Only the next command can use a verified background Cmd+A.
    private var _selectedAll: SelectedAll?
    private(set) var selectedAll: SelectedAll? {
        get { stateLock.withLock { _selectedAll } }
        set { stateLock.withLock { _selectedAll = newValue } }
    }
    /// The real pointer (Quartz points), where a press without a point lands.
    public var pointerLocation: () -> (x: Double, y: Double) = {
        let p = CGEvent(source: nil)?.location ?? .zero
        return (Double(p.x), Double(p.y))
    }

    /// The frontmost app's pid: where drive-mode key events land.
    public var frontmostPID: () -> pid_t? = { Apps.frontmost?.processIdentifier } {
        didSet { hasCustomFrontmostPID = true }
    }
    private var hasCustomFrontmostPID = false
    /// Frontmost app's bundle identifier for classifying security prompts vs transient system helpers.
    public var frontmostBundleID: () -> String?
    /// Checks macOS `IsSecureEventInputEnabled()` right before posting keyboard/unicode events.
    public var isSecureInputEnabled: () -> Bool
    /// Suppresses macOS double-space-to-period substitution while typing consecutive spaces.
    public var periodSubstitutionGuard: PeriodSubstitutionGuard?
    /// The process instance is still the one running under its pid.
    public var targetAlive: (ProcessIdentity) -> Bool = { ProcessIdentity.stillBound($0, current: ProcessIdentity.of($0.pid)) }

    lazy var screenClickProcess: (CGPoint) -> ProcessIdentity? = { [unowned self] point in
        Apps.pidAt(point, excluding: [self.ownPID]).flatMap { ProcessIdentity.of($0) }
    }

    func clickProcess(at point: CGPoint) -> ProcessIdentity? {
        guard let process = screenClickProcess(point), process.pid != ownPID, targetAlive(process) else { return nil }
        return process
    }

    struct TargetLeftFront: Error {}
    struct SecureInputActive: Error {}
    struct FinalReviewVetoed: Error { let error: String }
    /// Keys refused before they are posted; `message` is the outcome's error.
    struct RefusedKeys: Error { let message: String }
    static let sessionChordRefused = "bad_command: system chord (lock, log out or Force Quit) is never sent"
    static let appOnlyChordRefused = "bad_command: system shortcut (app search, app switcher, screenshot, Dock, "
        + "VoiceOver or a focus key) is not sent while keys go only to the shared app"
    static let modifiedTypeRefused = "bad_command: text is not typed while cmd or control is held (it would run "
        + "shortcuts); release them first"
    /// Chords loginwindow handles even when posted to one process (control+cmd+q
    /// posted to one pid locked a Mac): refused in every acting mode.
    static let sessionChords: [Set<String>] = [
        ["control", "cmd", "q"], ["cmd", "shift", "q"], ["cmd", "option", "shift", "q"],
        ["cmd", "option", "escape"], ["cmd", "option", "shift", "escape"],
    ]
    /// System shortcuts refused where keys go only to the shared app (Private
    /// Drive, Background), whether or not posting to a process reaches the
    /// system: app search, the app switcher, screenshots, the Dock, VoiceOver
    /// and the keyboard focus keys (menu bar, Dock, status menus).
    static let appOnlyChords: [Set<String>] = [
        ["cmd", "space"], ["cmd", "option", "space"], ["cmd", "tab"], ["cmd", "shift", "tab"],
        ["cmd", "option", "d"], ["cmd", "f5"], ["cmd", "option", "f5"],
        ["control", "f2"], ["control", "f3"], ["control", "f8"],
    ] + ["3", "4", "5"].flatMap { k -> [Set<String>] in [["cmd", "shift", k], ["cmd", "shift", "control", k]] }
    /// The chord as compared: names normalized, right-hand modifiers as left,
    /// fn and globe dropped (only control, cmd, option, shift and the main key count).
    static func chordKeys(_ keys: [String]) -> Set<String> {
        Set(keys.compactMap { name in
            let k = Keys.normalize(name) ?? name.lowercased()
            let base = k.hasPrefix("right") && k != "right" ? String(k.dropFirst(5)) : k
            return base == "fn" || base == "globe" ? nil : base
        })
    }
    /// System shortcuts such as Spotlight must still travel through HID.
    func isAppShortcut(_ command: Command) -> Bool {
        guard case .press(let stroke) = command else { return false }
        let keys = Self.chordKeys(held.keys + stroke)
        return keys.contains("cmd") && !Self.appOnlyChords.contains(keys) && !Self.sessionChords.contains(keys)
    }

    enum CloseChord { case window, quit }

    func closeChord(_ command: Command) -> CloseChord? {
        let keys: Set<String>
        switch command {
        case .press(let stroke): keys = Self.chordKeys(held.keys + stroke)
        case .hold(let key): keys = Self.chordKeys(held.keys + [key])
        default: return nil
        }
        guard keys.contains("cmd") else { return nil }
        if keys.contains("q") { return .quit }
        return keys.contains("w") ? .window : nil
    }

    // Loss of focus, a closed window or a failed identity read is not proof of exit.
    var hasExited: (ProcessIdentity) -> Bool = { target in
        if let current = ProcessIdentity.of(target.pid) { return target != current }
        return kill(target.pid, 0) == -1 && errno == ESRCH
    }
    var quitSettleTimeout: TimeInterval = 4.0
    enum QuitWindow: Equatable {
        case standard(AXTargetSnapshot.Identity)
        case blocked, unavailable
    }

    // Quit targets the application. A focused child may be absent or replaced
    // during navigation. Check the focused window and attached dialog/sheet modals instead.
    var quitWindow: (pid_t) -> QuitWindow = { pid in
        let deadline = DispatchTime.now().uptimeNanoseconds + 50_000_000
        let app = AXNode.application(pid: pid)
        guard LocalAXGuard.prepare(app, until: deadline),
              let window = app.node(kAXFocusedWindowAttribute), window.pid == pid else { return .unavailable }
        let attrs = window.attributes([kAXRoleAttribute, kAXSubroleAttribute, kAXModalAttribute, kAXChildrenAttribute],
                                      beforeRead: { LocalAXGuard.prepare(window, until: deadline) })
        guard let role = attrs.string(kAXRoleAttribute), let subrole = attrs.string(kAXSubroleAttribute)
        else { return .unavailable }
        let isModal = (attrs.values[kAXModalAttribute] as? Bool) == true
        if ElementContext.isDialog(role: role, subrole: subrole) || isModal {
            return .blocked
        }
        guard role == kAXWindowRole, subrole == kAXStandardWindowSubrole else { return .unavailable }
        guard let children = attrs.values[kAXChildrenAttribute] as? [AXUIElement] else { return .unavailable }
        for child in children {
            let node = AXNode(child)
            let info = node.attributes([kAXRoleAttribute, kAXSubroleAttribute, kAXModalAttribute],
                                       beforeRead: { LocalAXGuard.prepare(node, until: deadline) })
            guard let childRole = info.string(kAXRoleAttribute) else { return .unavailable }
            let childSubrole = info.string(kAXSubroleAttribute) ?? ""
            let childModal = (info.values[kAXModalAttribute] as? Bool) == true
            if ElementContext.isDialog(role: childRole, subrole: childSubrole) || childModal {
                return .blocked
            }
        }
        guard DispatchTime.now().uptimeNanoseconds < deadline else { return .unavailable }
        return .standard(.init(pid: pid, element: window.element))
    }

    /// Release debounce before confirming a post-quit modal (`dialog_shown`), so transient
    /// layers dismissed asynchronously on Cmd keyUp (e.g. Chrome "Hold ⌘Q to Quit" HUD)
    /// are never misclassified as confirmation dialogs.
    var quitModalDebounce: TimeInterval = 0.16

    // A single foreground gesture. The first three events leave only Command
    // down. On every early return release it to the original process.
    private func postQuitGesture(_ target: ProcessIdentity, firstAt: Double, events: [OSEvent],
                                 keyGuard: @escaping () -> Bool) throws -> String {
        let window = quitWindow(target.pid)
        guard case .standard = window else {
            try postAll(events, to: .process(target.pid), beforeKey: keyGuard)
            return window == .blocked ? "initial_dialog" : "initial_window_unavailable"
        }
        try postAll(Array(events.dropLast()), to: .process(target.pid), beforeKey: keyGuard)
        defer { if !held.isEmpty { releaseAll() } }
        let deadline = firstAt + 0.6
        guard waitCancelable(ms: 120) else { return "cancelled" }
        guard !hasExited(target) else { return "exited" }
        guard keyGuard() else { return "target_changed" }
        let current = quitWindow(target.pid)
        guard current == window else {
            switch current {
            case .blocked: return "dialog"
            case .unavailable: return "window_unavailable"
            case .standard: return "window_changed"
            }
        }
        guard clock.now() < deadline else { return "expired" }
        do {
            // Reuse the planned Q down/up including layout flags, then Command up.
            try postAll(Array(events.dropFirst()), to: .process(target.pid), beforeKey: { [self] in
                let keys = held.keys
                return keys.count == 1 && keys.first == events[0].key && keyGuard() && clock.now() < deadline
            })
            return "posted"
        } catch is FinalReviewVetoed {
            return "veto"
        } catch is CancellationError {
            return "cancelled"
        } catch is TargetLeftFront {
            return "target_changed"
        } catch {
            return "post_error"
        }
    }

    private func quitReceipt(_ target: ProcessIdentity, postedAt: Double, since start: Int,
                             planned: [OSEvent], secondTap: String? = nil) -> ExecOutcome {
        // Only detect a newly opened quit confirmation modal/sheet when the gesture
        // began on a standard window (`postQuitGesture` saw `.standard` before tap 1).
        // Never misclassify a pre-existing modal (`initial_dialog`), unreadable initial
        // window, window switch (`window_changed`), cancellation/veto, focus shift,
        // or Background quit.
        let allowDialogDetect = secondTap == "dialog"
            || secondTap == "posted"
            || secondTap == "expired"
            || secondTap == "window_unavailable"
        let debounce = min(quitModalDebounce, quitSettleTimeout)
        let confirmPollInterval: TimeInterval = 0.08
        let requiredPostReleaseHits = secondTap == "dialog" ? 1 : 2
        var modalHits = 0
        var nextModalCheckAt = clock.now() + debounce
        let deadline = clock.now() + quitSettleTimeout
        repeat {
            if hasExited(target) {
                return ExecOutcome(ok: true, via: "pid-events", postedAt: postedAt,
                                   observed: ["quit": "exited"], planned: planned)
            }
            if allowDialogDetect, clock.now() >= nextModalCheckAt {
                nextModalCheckAt = clock.now() + confirmPollInterval
                // Re-verify `.blocked` after Cmd release debounce (and require two
                // consecutive post-release hits when tap 1 did not already see a dialog)
                // so transient HUDs or async exit transitions never falsely report `dialog_shown`.
                if !cancelled, targetAlive(target), frontmostPID() == target.pid,
                   quitWindow(target.pid) == .blocked {
                    if hasExited(target) {
                        return ExecOutcome(ok: true, via: "pid-events", postedAt: postedAt,
                                           observed: ["quit": "exited"], planned: planned)
                    }
                    modalHits += 1
                    if modalHits >= requiredPostReleaseHits {
                        return ExecOutcome(ok: true, via: "pid-events", postedAt: postedAt,
                                           observed: ["quit": "dialog_shown"],
                                           planned: planned)
                    }
                } else {
                    modalHits = 0
                }
            }
        } while clock.now() < deadline && waitCancelable(ms: 40)
        // An application can be waiting for confirmation or unsaved work without
        // exposing a recognizable AX modal/sheet. Report delivered, unresolved effect.
        return ExecOutcome(ok: false, error: "effect_unknown", via: "pid-events", postedAt: postedAt,
                           observed: ["posted": String(postedCount - start), "quit": "unverified"], planned: planned)
    }

    /// Why these keys down together are never sent, or nil.
    static func refusedChord(_ keys: [String], appOnly: Bool) -> String? {
        let set = chordKeys(keys)
        if sessionChords.contains(set) { return sessionChordRefused }
        return appOnly && appOnlyChords.contains(set) ? appOnlyChordRefused : nil
    }
    static func isSessionChord(_ keys: [String]) -> Bool { sessionChords.contains(chordKeys(keys)) }
    /// Keys stay in the receiving app in Background mode.
    var keysStayInApp: Bool { mode == .background }
    /// cmd or control is down, so typed text would run shortcuts.
    var shortcutModifierHeld: Bool { !Self.chordKeys(held.keys).isDisjoint(with: ["cmd", "control"]) }
    static let shortcutFlags = (Keys.modifierFlags["cmd"] ?? 0) | (Keys.modifierFlags["control"] ?? 0)
    /// Drive scoped-shortcut target PID while a shortcut batch is posting.
    private var _keyPID: pid_t?
    var keyPID: pid_t? {
        get { stateLock.withLock { _keyPID } }
        set { stateLock.withLock { _keyPID = newValue } }
    }
    static func isKey(_ e: OSEvent) -> Bool { e.kind == .keyDown || e.kind == .keyUp || e.kind == .unicode }
    static let targetChanged = "target_changed: the front window changed while typing; stopped and released held keys"
    /// How long drive mode waits for the target to come forward after a click.
    public var frontmostWait: Double = 1.5
    /// Allow asynchronous editors time to confirm a write. A timeout is
    /// inconclusive, so the executor must not insert the same text again.
    public var axTypeSettleTimeout: Double = 0.8
    var axTypeSleep: (useconds_t) -> Void = { usleep($0) }
    /// Lightweight single-element read-only AX snapshot for foreground `drive` `type` verification.
    /// Zero tree traversal, bounded 50ms IPC timeout, never reads secure fields, never leaks text.
    struct DriveFocusedTextSnapshot {
        let before: String
        let readAfter: () -> String?
    }
    /// Bounded post-type readback window for foreground `drive` `type` (seconds).
    var driveTypeReadbackTimeout: TimeInterval = 0.06
    /// Character ceiling for foreground `drive` AX text readback to avoid large-document IPC/copy stalls.
    static let driveTypeMaxAXChars = 32_768
    var readDriveFocusedText: (pid_t) -> DriveFocusedTextSnapshot?
    /// Bounded read-only recheck window for Finder's File -> Open (⌘O) menu item
    /// after selecting a row from an initially empty selection (G8). Never replays input.
    public var folderMenuSettleTimeout: Double = 0.8
    var folderMenuSettleStepUs: useconds_t = 15_000
    var folderMenuSleep: (useconds_t) -> Void = { usleep($0) }

    public init(mode: InputMode, poster: EventPoster? = nil, clock: SessionClock = SessionClock()) {
        self.mode = mode
        let resolvedPoster = poster ?? CGEventPoster()
        self.poster = resolvedPoster
        self.clock = clock
        let isLivePoster = resolvedPoster is CGEventPoster
        let secureCheck: () -> Bool = isLivePoster ? { IsSecureEventInputEnabled() } : { false }
        self.frontmostBundleID = isLivePoster ? { Apps.frontmost?.bundleIdentifier } : { nil }
        self.activeDisplays = isLivePoster ? { Displays.all() } : { [] }
        self.windowBoundsForPID = isLivePoster ? { Self.onScreenWindows(for: $0) } : { _ in [] }
        self.systemFocusedPID = isLivePoster ? { Self.liveSystemFocusedPID() } : { nil }
        self.isSecureInputEnabled = secureCheck
        self.periodSubstitutionGuard = isLivePoster ? PeriodSubstitutionGuard.shared : nil
        self.readDriveFocusedText = isLivePoster
            ? { pid in Self.defaultReadDriveFocusedText(pid: pid, isSecureInputEnabled: secureCheck) }
            : { _ in nil }
    }

    /// Reads ONLY role, subrole, and character count BEFORE ever touching `kAXValueAttribute`
    /// so password/secure fields and huge documents never trigger a value IPC read (ADR 0001).
    private static func defaultReadDriveFocusedText(
        pid: pid_t,
        isSecureInputEnabled: @escaping () -> Bool
    ) -> DriveFocusedTextSnapshot? {
        guard AXPermission.trusted, !isSecureInputEnabled() else { return nil }
        let app = AXNode.application(pid: pid)
        AXUIElementSetMessagingTimeout(app.element, 0.05)
        guard let focused = app.focused, focused.pid == pid else { return nil }
        AXUIElementSetMessagingTimeout(focused.element, 0.05)
        let meta = focused.attributes([kAXRoleAttribute, kAXSubroleAttribute, kAXNumberOfCharactersAttribute])
        let role = meta.string(kAXRoleAttribute) ?? ""
        let subrole = meta.string(kAXSubroleAttribute) ?? ""
        guard AXNode.textRoles.contains(role), !AXSearch.isSecure(role: role, subrole: subrole) else { return nil }
        if let count = (meta.values[kAXNumberOfCharactersAttribute] as? NSNumber)?.intValue,
           count > driveTypeMaxAXChars {
            return nil
        }
        guard !isSecureInputEnabled(), let before = focused.value,
              before.utf16.count <= driveTypeMaxAXChars else { return nil }
        return DriveFocusedTextSnapshot(before: before, readAfter: {
            guard !isSecureInputEnabled(), focused.pid == pid else { return nil }
            let postMeta = focused.attributes([kAXRoleAttribute, kAXSubroleAttribute, kAXNumberOfCharactersAttribute])
            let postRole = postMeta.string(kAXRoleAttribute) ?? ""
            let postSubrole = postMeta.string(kAXSubroleAttribute) ?? ""
            guard AXNode.textRoles.contains(postRole),
                  !AXSearch.isSecure(role: postRole, subrole: postSubrole) else { return nil }
            if let count = (postMeta.values[kAXNumberOfCharactersAttribute] as? NSNumber)?.intValue,
               count > driveTypeMaxAXChars + 4096 {
                return nil
            }
            return focused.value
        })
    }

    private func verifyDriveTypeReadback(_ text: String, snapshot: DriveFocusedTextSnapshot) -> Bool {
        guard !isSecureInputEnabled(), snapshot.before.utf16.count <= Self.driveTypeMaxAXChars else { return false }
        let normText = Self.normalizeAXText(text)
        guard !normText.isEmpty else { return false }
        let normBefore = Self.normalizeAXText(snapshot.before)
        let beforeContains = normBefore.contains(normText)
        let beforeCount = beforeContains ? Self.occurrenceCount(of: normText, in: normBefore) : 0
        let maxAfterLen = Self.driveTypeMaxAXChars + text.utf16.count + 256
        let deadline = clock.now() + max(0, driveTypeReadbackTimeout)
        let stepUs: useconds_t = 15_000
        let maxAttempts = max(1, Int((driveTypeReadbackTimeout * 1000 / 15).rounded()) + 1)
        var attempt = 0
        while attempt < maxAttempts {
            if cancelled || isSecureInputEnabled() { return false }
            if attempt > 0 && clock.now() > deadline { break }
            if let after = snapshot.readAfter(), after.utf16.count <= maxAfterLen {
                let normAfter = Self.normalizeAXText(after)
                if normAfter != normBefore, normAfter.contains(normText),
                   (!beforeContains || Self.occurrenceCount(of: normText, in: normAfter) > beforeCount) {
                    return true
                }
            }
            attempt += 1
            if attempt >= maxAttempts || clock.now() + Double(stepUs) / 1_000_000 > deadline { break }
            axTypeSleep(stepUs)
        }
        return false
    }

    public var inputBackend: String {
        switch mode {
        case .background: return "ax+pid"
        case .drive: return "cgevent"
        }
    }

    // MARK: - Target resolution

    public func targetPID(at point: CGPoint?) -> pid_t? {
        targetPID(at: point, waitForLaunch: true)
    }

    /// Only input may wait for a pending Background launch and consume it.
    /// A state report runs on the main thread that updates the running app list.
    func targetPID(at point: CGPoint?, waitForLaunch: Bool) -> pid_t? {
        if let p = point {
            let hit = hasCustomPidAtPoint ? pidAtPoint(p) : Apps.pidAt(p, excluding: [ownPID])
            if let pid = hit { return pid > 0 ? pid : nil }
            // In single-screen mode, never fall back from empty wallpaper / uncovered point
            // on the shared display to an app on an unshared display or an unrelated lastPID.
            if (sharedDisplay != nil || requireSharedDisplay), poster is CGEventPoster || hasCustomPidAtPoint {
                return nil
            }
        }
        if let path = launchingPath {
            // A Background `open` of an app still launching: its keys wait for
            // it, and never go to the app used before or the one in front.
            guard waitForLaunch, let pid = waitRunning(path) else { return nil }
            launchingPath = nil
            lastPID = pid
            return pid > 0 ? pid : nil
        }
        // A present but invalid PID must not fall through to the app in front.
        if let last = lastPID { return last > 0 ? last : nil }
        if hasCustomFrontmostPID {
            if let pid = frontmostPID(), pid > 0, pid != ownPID { return pid }
            return nil
        }
        if let app = Apps.frontmost, !app.isTerminated {
            let pid = app.processIdentifier
            if pid > 0, pid != ownPID { return pid }
        }
        return nil
    }

    // MARK: - Execute

    /// Marks the time this executor acts, so nothing it posts can approve
    /// the confirmation pill.
    var injected = InjectedInput.shared
    private var _activePreDispatchCheck: (() -> String?)?
    var activePreDispatchCheck: (() -> String?)? {
        get { stateLock.withLock { _activePreDispatchCheck } }
        set { stateLock.withLock { _activePreDispatchCheck = newValue } }
    }

    public func execute(_ cmd: Command, mapping: Mapping?, directPixels: Bool = false,
                        commandID: String? = nil, afterClick: String? = nil,
                        afterClickMaxAgeMs: Double = 5000,
                        folder: ElementEntry<AXNode>? = nil, reviewedProcess: ProcessIdentity? = nil,
                        frameRecipient: ProcessIdentity? = nil,
                        sensitiveIntent: Bool = false,
                        hasHighRiskDialog: Bool = false,
                        preDispatchCheck: (() -> String?)? = nil) -> ExecOutcome {
        // Evaluate pre-dispatch fence BEFORE clearing `cancelled`, so a stale command
        // queued before an emergency stop can never overwrite `executor.cancelled = false`.
        let outerCheck = activePreDispatchCheck
        let effectiveCheck = preDispatchCheck ?? outerCheck
        if let veto = effectiveCheck?() {
            return ExecOutcome(ok: false, error: veto, via: "none")
        }
        cancelled = false
        activePreDispatchCheck = effectiveCheck
        defer { activePreDispatchCheck = outerCheck }
        let directory = takeFileRowSelection()
        let (binding, selection): (ClickedField?, SelectedAll?) = stateLock.withLock {
            defer {
                clickedField = nil
                _selectedAll = nil
            }
            return (clickedField, _selectedAll)
        }
        injected.begin()
        defer { injected.end() }
        // Lock, log out and Force Quit chords: never, whatever the mode or the
        // path (AX, pid or HID), including keys held earlier. Where keys go only
        // to the shared app, no system shortcut either. Text typed while cmd or
        // control is held would be shortcuts too.
        if case .holdMouse = cmd {
            let current = pointerLocation()
            let p = mode == .drive ? CGPoint(x: current.x, y: current.y) : lastPoint
            if sharedDisplay != nil || requireSharedDisplay {
                guard acceptsSharedDisplayPoint(p) else {
                    return ExecOutcome(ok: false, error: "off_target_window", via: "none")
                }
            }
            if mode == .drive, let p, driveHitsBlockingOwnWindow(cmd, cursor: p, mapping: mapping) {
                return ExecOutcome(
                    ok: false,
                    error: "off_target_window",
                    via: "none",
                    observed: ["posted": "0", "reason": "own_floating_window"]
                )
            }
        }
        if case .press(let keys) = cmd, let why = Self.refusedChord(held.keys + keys, appOnly: keysStayInApp) {
            return ExecOutcome(ok: false, error: why, via: "none")
        }
        if case .hold(let key) = cmd, let why = Self.refusedChord(held.keys + [key], appOnly: keysStayInApp) {
            releaseAll()
            return ExecOutcome(ok: false, error: why, via: "none")
        }
        let closing = closeChord(cmd)
        // A split chord would mix HID and PID modifier state, or leave a
        // held key bound to a process that no longer exists.
        if closing != nil {
            guard case .press = cmd, held.isEmpty else {
                releaseAll()
                return ExecOutcome(ok: false, error: "bad_command: use a single close chord", via: "none")
            }
        }
        if case .type = cmd, shortcutModifierHeld {
            return ExecOutcome(ok: false, error: Self.modifiedTypeRefused, via: "none")
        }
        if folder != nil && !((mode == .background || mode == .drive) &&
            preferAX && held.isEmpty && !directPixels &&
            commandID == nil && afterClick == nil && Self.isFolderGesture(cmd)) {
            return ExecOutcome(ok: false, error: "stale_target", via: "none")
        }
        if let afterClick {
            guard case .type(let text) = cmd, mode == .background, preferAX, held.isEmpty,
                  let binding, binding.id == afterClick, binding.target.pid == lastPID,
                  targetAlive(binding.target), matchesLiveOpen(binding.target.pid, commandID: commandID),
                  acceptsSharedDisplayKey(binding.target.pid), clock.ms(since: binding.time) <= afterClickMaxAgeMs,
                  let outcome = binding.insert(self, text) else {
                return ExecOutcome(ok: false, error: "focus_unverified", via: "none")
            }
            return outcome
        }
        if cmd.element != nil {  // only executeElement acts on table ids
            return ExecOutcome(ok: false, error: "bad_command: element commands need an element table", via: "none")
        }
        if case .open(let name) = cmd { return open(name, bindLive: commandID != nil) }
        // The picture travels with the wire command; the session calls copyPicture.
        if case .copyRegion = cmd { return copyPicture(nil) }
        var planHeld = held
        let planned: [OSEvent]
        do {
            planned = try EventPlanner.plan(cmd, mapping: mapping, held: &planHeld,
                                            backgroundPixels: mode == .background && directPixels)
        } catch {
            return ExecOutcome(ok: false, error: "no_frame_mapping", via: "none")
        }
        let cursor: CGPoint? = cmd.point.flatMap { p in
            mapping.map { m in let g = m.toGlobal(Double(p.x), Double(p.y)); return CGPoint(x: g.x, y: g.y) }
        }
        if cmd.isShow {  // points and ink: the overlay draws them, in every mode
            return ExecOutcome(ok: true, via: "overlay", postedAt: clock.now(), cursor: cursor)
        }
        // Strict single-screen pointer isolation across all modes (StarDive, planner, drive, background):
        // verify the shared display is still active and all pointer targets stay inside it before any AX guard or dispatch.
        if sharedDisplay != nil || requireSharedDisplay {
            switch cmd {
            case .click, .double, .move, .scroll:
                guard acceptsSharedDisplayPoint(cursor) else {
                    return ExecOutcome(ok: false, error: "off_target_window", via: "none")
                }
            case .drag(_, _, let x2, let y2, let waypoints):
                let drop = mapping.map { m -> CGPoint in
                    let g = m.toGlobal(Double(x2), Double(y2))
                    return CGPoint(x: g.x, y: g.y)
                }
                guard acceptsSharedDisplayPoint(cursor), acceptsSharedDisplayPoint(drop) else {
                    return ExecOutcome(ok: false, error: "off_target_window", via: "none")
                }
                if let m = mapping {
                    for wp in waypoints {
                        let g = m.toGlobal(Double(wp.x), Double(wp.y))
                        guard acceptsSharedDisplayPoint(CGPoint(x: g.x, y: g.y)) else {
                            return ExecOutcome(ok: false, error: "off_target_window", via: "none")
                        }
                    }
                }
            default:
                break
            }
        }
        // Drive own-window safety (`CAP-UX-04`): floating Island & Corner Answer pass
        // StarDive's clicks straight through to the underlying window, while non-pass-through
        // StarDive windows (e.g. Settings) or an actively user-dragged Island refuse cleanly.
        if mode == .drive, driveHitsBlockingOwnWindow(cmd, cursor: cursor, mapping: mapping) {
            return ExecOutcome(
                ok: false,
                error: "off_target_window",
                via: "none",
                observed: ["posted": "0", "reason": "own_floating_window"]
            )
        }
        if case .wait(let ms) = cmd {
            guard waitCancelable(ms: ms) else {
                return ExecOutcome(ok: false, error: "stale_context", via: "none", planned: planned)
            }
            return ExecOutcome(ok: true, via: "noop", postedAt: clock.now(), planned: planned)
        }
        if let guardCheck = localAXGuard, cmd.isMutating || LocalAXGuard.needsPointerReview(cmd) {
            var reviewPoints: [CGPoint] = []
            if case .holdMouse = cmd {
                let current = pointerLocation()
                let pt = mode == .drive ? CGPoint(x: current.x, y: current.y) : lastPoint
                if let pt { reviewPoints.append(pt) }
            } else {
                if let pt = cursor { reviewPoints.append(pt) }
                if case .drag(_, _, let x2, let y2, let waypoints) = cmd, let m = mapping {
                    for wp in waypoints {
                        let g = m.toGlobal(Double(wp.x), Double(wp.y))
                        reviewPoints.append(CGPoint(x: g.x, y: g.y))
                    }
                    let drop = m.toGlobal(Double(x2), Double(y2))
                    reviewPoints.append(CGPoint(x: drop.x, y: drop.y))
                }
            }
            for pt in reviewPoints {
                switch guardCheck.review(point: pt, verb: cmd.verb,
                                         sensitiveIntent: sensitiveIntent,
                                         hasHighRiskDialog: hasHighRiskDialog) {
                case .proceed:
                    continue
                case .cancelled(let reason):
                    return ExecOutcome(ok: false, error: "local_ax_guard_cancelled:\(reason)", via: "none", planned: planned, cursor: cursor)
                case .timedOut:
                    return ExecOutcome(ok: false, error: "local_ax_guard_timeout", via: "none", planned: planned, cursor: cursor)
                }
            }
        }
        switch mode {
        case .drive:
            let sentBefore = postedCount
            let needsMousePassThrough = planned.contains {
                switch $0.kind {
                case .mouseMove, .mouseDown, .mouseUp, .mouseDrag, .scroll: return true
                default: return false
                }
            }
            let isReleaseOnly: Bool = {
                switch cmd {
                case .releaseMouse, .release: return true
                default: return false
                }
            }()
            var passThroughLease: OwnWindows.PassThroughLease?
            if needsMousePassThrough {
                let geom = pointerGeometry(for: cmd, cursor: cursor, mapping: mapping)
                let match = OwnWindows.matchingPassThroughPanels(points: geom.points, segments: geom.segments)
                if match.blockedByDrag {
                    // Release-only commands (`release mouse` / `release all`) must never
                    // abort and leave held OS mouse buttons/keys stuck down.
                    if !isReleaseOnly {
                        return ExecOutcome(
                            ok: false,
                            error: "off_target_window",
                            via: "none",
                            observed: ["posted": "0", "reason": "own_floating_window"],
                            planned: planned,
                            cursor: cursor
                        )
                    }
                } else if !match.panels.isEmpty {
                    switch OwnWindows.PassThroughLease.acquire(
                        panels: match.panels,
                        probePoint: geom.points.first,
                        isCancelled: { [weak self] in self?.cancelled ?? true },
                        restoreDelayMs: floatingPassThroughRestoreDelayMs
                    ) {
                    case .acquired(let lease):
                        passThroughLease = lease
                    case .cancelled:
                        if !isReleaseOnly {
                            return ExecOutcome(ok: false, error: "stale_context", via: "none", planned: planned, cursor: cursor)
                        }
                    case .failed:
                        if !isReleaseOnly {
                            return ExecOutcome(
                                ok: false,
                                error: "off_target_window",
                                via: "none",
                                observed: ["posted": "0", "reason": "own_floating_window"],
                                planned: planned,
                                cursor: cursor
                            )
                        }
                    }
                }
            }
            defer { passThroughLease?.release(eventsPosted: postedCount > sentBefore) }
            // Drive retains the physical gesture. Never use the first click
            // of a bound directory request to activate another application.
            var beforeDown: (() -> Bool)?
            if let folder {
                func refuseFolder(_ reason: String) -> ExecOutcome {
                    ExecOutcome(ok: false, error: "off_target_window", via: "none",
                                observed: ["ax_result": reason], cursor: cursor)
                }
                guard let capture = processIdentity(folder.snapshot.pid), let cursor, capture.pid != ownPID,
                      frontmostPID() == capture.pid, targetAlive(capture) else {
                    return refuseFolder("target_not_front")
                }
                if (sharedDisplay != nil || requireSharedDisplay), !acceptsSharedDisplayKey(capture.pid) {
                    return refuseFolder("target_not_front")
                }
                guard let hit = resolveBoundFolderHit(folder, capture.pid, cursor),
                      hit.listFocused(), hit.stillMatches(), areFolderModifiersClear() else {
                    return refuseFolder("row_changed")
                }
                guard let window = resolveFolderReceiver(cursor, capture.pid) else {
                    return refuseFolder("receiver_blocked")
                }
                beforeDown = { [unowned self] in
                    !self.cancelled && self.targetAlive(capture)
                        && hit.stillMatches() && hit.listFocused() && self.areFolderModifiersClear()
                        && self.resolveFolderReceiver(cursor, capture.pid) == window
                        && self.frontmostPID() == capture.pid && !self.cancelled
                }
            }
            // Whole-display shortcuts use the source frame recipient when known.
            var keyGuard: (() -> Bool)?
            var keysTo: PostTarget?
            var quitTarget: ProcessIdentity?
            let isCmdO: Bool = {
                if case .press(let keys) = cmd { return Self.chordKeys(keys) == ["cmd", "o"] }
                return false
            }()
            let directoryProof: FileRowSelection? = isCmdO ? directory : nil
            let scopedShortcut = !keysStayInApp && (closing != nil || (frameRecipient != nil && isAppShortcut(cmd)))
            defer { if scopedShortcut { keyPID = nil } }
            var keyGuardError = "stale_target"
            if scopedShortcut {
                guard held.isEmpty, let target = frameRecipient, target.pid > 0, target.pid != ownPID,
                      effectiveDriveFocusPID() == target.pid,
                      (closing == nil || frontmostPID() == target.pid),
                      targetAlive(target) else {
                    releaseAll()
                    return ExecOutcome(ok: false, error: "stale_target", via: "none")
                }
                if (sharedDisplay != nil || requireSharedDisplay), !acceptsSharedDisplayKey(target.pid) {
                    releaseAll()
                    return ExecOutcome(ok: false, error: "off_target_window", via: "none")
                }
                if let directoryProof, !directoryProof.valid(target) {
                    releaseAll()
                    return ExecOutcome(ok: false, error: "selection_unverified", via: "none")
                }
                keyGuard = { [unowned self] in
                    self.effectiveDriveFocusPID() == target.pid
                        && (closing == nil || self.frontmostPID() == target.pid)
                        && self.targetAlive(target)
                        && (directoryProof?.valid(target) ?? true)
                }
                keyGuardError = directoryProof != nil ? "selection_unverified" : Self.targetChanged
                if closing == .quit { quitTarget = target }
                keyPID = target.pid
                keysTo = .process(target.pid)
            }
            let via = planned.isEmpty ? "noop"
                : keysTo != nil && planned.allSatisfy({ Self.isKey($0) || $0.kind == .sleep }) ? "pid-events" : "hid-events"
            let driveTextSnapshot: DriveFocusedTextSnapshot?
            if case .type(let text) = cmd, !text.isEmpty, preferAX, held.isEmpty, !isSecureInputEnabled(),
               let pid = keyPID ?? effectiveDriveFocusPID(), pid > 0, pid != ownPID {
                if (sharedDisplay != nil || requireSharedDisplay), !acceptsSharedDisplayKey(pid) {
                    return ExecOutcome(ok: false, error: "off_target_window", via: "none")
                }
                driveTextSnapshot = readDriveFocusedText(pid)
            } else {
                driveTextSnapshot = nil
            }
            var secondTap: String?
            var t = clock.now()
            do {
                if let quitTarget, let keyGuard, case .press(let keys) = cmd,
                   keys.count == 2, Self.chordKeys(keys) == ["cmd", "q"], planned.count == 4 {
                    secondTap = try postQuitGesture(quitTarget, firstAt: t, events: planned, keyGuard: keyGuard)
                } else {
                    t = try postAll(planned, to: .system, keysTo: keysTo, beforeKey: keyGuard, beforeDown: beforeDown) ?? t
                }
            } catch is TargetLeftFront where beforeDown != nil {
                return ExecOutcome(ok: false, error: "press_unverified", via: postedCount > sentBefore ? "hid-events" : "none",
                                   postedAt: t, observed: ["ax_result": "receiver_changed",
                                                           "posted": String(postedCount - sentBefore)],
                                   planned: planned, cursor: cursor)
            } catch {
                return postingFailure(error, since: sentBefore, via: via, at: t, planned: planned, cursor: cursor,
                                      targetError: keyGuardError)
            }
            if let quitTarget {
                let count = postedCount - sentBefore
                let result = quitReceipt(quitTarget, postedAt: t, since: sentBefore, planned: planned,
                                         secondTap: secondTap)
                if let secondTap {
                    let quitState = result.observed["quit"] ?? "unknown"
                    ClientLogs.log(.input, "quit gesture second=\(secondTap) posted=\(count) quit=\(quitState)")
                }
                return result
            }
            var observed: [String: String] = [:]
            if beforeDown != nil { observed = ["front": "1", "posted": String(postedCount - sentBefore)] }
            if commandID != nil, cmd.verb == "click" || cmd.verb == "double",
               let down = planned.first(where: { $0.kind == .mouseDown }), let x = down.x, let y = down.y {
                observed = ["screen_x": String(x), "screen_y": String(y)]
            }
            if let driveTextSnapshot, case .type(let text) = cmd,
               verifyDriveTypeReadback(text, snapshot: driveTextSnapshot) {
                observed["ax_result"] = "insertion_verified"
            }
            return ExecOutcome(ok: true, via: via, postedAt: t, observed: observed, planned: planned, cursor: cursor)
        case .background:
            return background(cmd, planned: planned, planHeld: planHeld, cursor: cursor, selection: selection,
                              directPixels: directPixels && cursor != nil, commandID: commandID, directory: directory,
                              folder: folder, reviewedProcess: reviewedProcess)
        }
    }

    private struct OffSharedDisplay: Error {}

    /// Any event that left the process rules out a zero-delivery refusal,
    /// including cancellation and errors that occur between two events.
    private func postingFailure(_ error: Error, since start: Int, via: String, at time: Double,
                                planned: [OSEvent], cursor: CGPoint?, observed: [String: String] = [:],
                                targetError: String = "stale_target") -> ExecOutcome {
        let reason: String
        var extraObserved = observed
        switch error {
        case let veto as FinalReviewVetoed: reason = veto.error
        case let refused as RefusedKeys: reason = refused.message
        case is SecureInputActive:
            reason = "stale_target"
            extraObserved["reason"] = "secure_input_active"
        case is OffSharedDisplay: reason = "off_target_window"
        case is TargetLeftFront: reason = targetError
        case is CancellationError: reason = "stale_context"
        default: reason = String(describing: error)
        }
        guard postedCount > start else {
            return ExecOutcome(ok: false, error: reason, via: "none", observed: extraObserved, planned: planned, cursor: cursor)
        }
        extraObserved["posted"] = String(postedCount - start)
        return ExecOutcome(ok: false, error: reason, via: via, postedAt: time, observed: extraObserved,
                           planned: planned, cursor: cursor)
    }

    /// Sleeps up to `ms` milliseconds in small 20 ms slices while polling `cancelled`
    /// so `halt()` is never blocked behind a long `.wait(ms)` command.
    @discardableResult
    func waitCancelable(ms: Int) -> Bool {
        var remaining = max(0, ms)
        let stepMs = 20
        while remaining > 0 {
            if cancelled { return false }
            let slice = min(stepMs, remaining)
            usleep(useconds_t(slice) * 1000)
            remaining -= slice
        }
        return !cancelled
    }

    /// `beforeKey`: checked before each key down and unicode chunk; false
    /// stops the batch (held keys are released) with `TargetLeftFront`.
    /// `keysTo`: where key and unicode events go instead of `target`
    /// (Drive scoped shortcuts: the frame recipient's pid).
    /// Returns the drop timestamp for drags. A frame showing motion while
    /// the button is still down cannot show the result of the drop.
    @discardableResult
    func postAll(_ evs: [OSEvent], to target: PostTarget, keysTo: PostTarget? = nil,
                 beforeKey: (() -> Bool)? = nil, beforeDown: (() -> Bool)? = nil) throws -> Double? {
        let typedText = evs.compactMap { $0.kind == .unicode ? $0.text : nil }.joined()
        let activePeriodGuard = (!typedText.isEmpty && PeriodSubstitutionGuard.needsGuard(for: typedText))
            ? periodSubstitutionGuard : nil
        var periodGuardEntered = false
        defer { if periodGuardEntered { activePeriodGuard?.end() } }

        var droppedAt: Double?
        var prevKind: OSEvent.Kind?
        var lastUnicodeScopeCheck: (pid: pid_t?, at: Double)?
        do {
            for e in evs {
                // Let the receiver process the first up before the second
                // down. Cancellation during this gap must suppress that down.
                if case .process = target, e.kind == .mouseDown, e.clickState > 1 {
                    guard waitCancelable(ms: 40) else { throw CancellationError() }
                }
                // Pace consecutive 20-unit UTF-16 chunks slightly so Electron/Chromium
                // and IME queues do not drop or reorder long typed strings.
                if e.kind == .unicode, prevKind == .unicode {
                    usleep(4_000)
                }
                prevKind = e.kind
                if cancelled { throw CancellationError() }
                if sharedDisplay != nil || requireSharedDisplay, e.kind == .keyDown || e.kind == .unicode {
                    let checkNow = clock.now()
                    let ok: Bool
                    switch keysTo ?? target {
                    case .system:
                        let sys = systemFocusedPID()
                        let front = frontmostPID()
                        let effectivePID = (sys != nil && sys != front) ? sys : front
                        if e.kind == .unicode, let prev = lastUnicodeScopeCheck,
                           prev.pid == effectivePID, checkNow - prev.at < 0.15 {
                            ok = true
                        } else {
                            ok = acceptsSharedDisplayKey(effectivePID)
                            if ok && e.kind == .unicode { lastUnicodeScopeCheck = (effectivePID, checkNow) }
                        }
                    case .process(let id):
                        // Background mode does not interrupt on user mouse/keyboard input, so check every
                        // chunk live to prevent mid-typing focus switch to an unshared window of the same app.
                        ok = acceptsSharedDisplayKey(id)
                    }
                    guard ok else { throw OffSharedDisplay() }
                }
                if let beforeDown, e.kind == .mouseDown, !beforeDown() { throw TargetLeftFront() }
                if let beforeKey, e.kind == .keyDown || e.kind == .unicode, !beforeKey() { throw TargetLeftFront() }
                // Lock, log out and Force Quit chords reach loginwindow even when
                // posted to one process: never, in any acting mode, however the
                // keys were held. Nor system shortcuts where keys stay in the
                // app, nor text while cmd or control is down.
                if e.kind == .keyDown, let key = e.key, let why = Self.refusedChord(held.keys + [key], appOnly: keysStayInApp) {
                    throw RefusedKeys(message: why)
                }
                if e.kind == .unicode, shortcutModifierHeld || e.flags & Self.shortcutFlags != 0 {
                    throw RefusedKeys(message: Self.modifiedTypeRefused)
                }
                // Window, focus and AX checks can block. Fence after these
                // reads, including cancellation and Secure Event Input changes.
                if let veto = activePreDispatchCheck?() { throw FinalReviewVetoed(error: veto) }
                if e.kind == .keyDown || e.kind == .unicode, isSecureInputEnabled() {
                    ClientLogs.log(.input, level: .warning, "refused keyboard dispatch: secure event input active")
                    throw SecureInputActive()
                }
                if e.kind == .unicode, !periodGuardEntered, let activePeriodGuard {
                    activePeriodGuard.begin()
                    periodGuardEntered = true
                }
                if e.kind == .sleep {
                    if poster is CGEventPoster {
                        guard waitCancelable(ms: e.ms) else { throw CancellationError() }
                    } else {
                        if cancelled { throw CancellationError() }
                        try poster.post(e, to: target)
                    }
                    continue
                }
                // Atomically check `cancelled`, post the OS event, and register held state
                // under `postLock` so `cancel()` + `releaseAll()` after a halt() timeout
                // can never race a late `keyDown`/`mouseDown` and leave a stuck key.
                try postLock.withLock {
                    if stateLock.withLock({ _cancelled }) { throw CancellationError() }
                    if e.kind == .mouseUp, evs.contains(where: { $0.kind == .mouseDrag }) {
                        droppedAt = clock.now()
                    }
                    try poster.post(e, to: Self.isKey(e) ? keysTo ?? target : target)
                    let at = e.x.flatMap { x in e.y.map { CGPoint(x: x, y: $0) } }
                    stateLock.withLock {
                        _postedCount += 1
                        // Track only events actually posted, including partial chords and drags.
                        switch e.kind {
                        case .keyDown:
                            if let key = e.key, !_held.keys.contains(key) { _held.keys.append(key) }
                        case .keyUp: _held.keys.removeAll { $0 == e.key }
                        case .mouseDown:
                            _held.button = e.button
                            _pressedAt = at ?? _lastPoint  // `hold mouse` goes down where the last move left the pointer
                        case .mouseUp:
                            _held.button = nil
                            _pressedAt = nil
                        default: break
                        }
                        if let at { _lastPoint = at }
                    }
                }
            }
            return droppedAt
        } catch {
            releaseAll()
            throw error
        }
    }

    // AX writes to our own UI can call AppKit on the input queue. Stop
    // waits for that queue, so it cannot synchronously dispatch to main.
    private func refuseOwnInput(_ planned: [OSEvent], cursor: CGPoint? = nil) -> ExecOutcome {
        if !held.isEmpty && lastPID != ownPID {
            releaseAll()
            return ExecOutcome(ok: false, error: "target_changed", via: "none", planned: planned, cursor: cursor)
        }
        let why = tr("StarDive 无法操作自己的控件。请手动打开设置。",
                     "StarDive cannot operate its own controls. Open Settings manually.")
        return ExecOutcome(ok: false, error: "bad_command: " + why, via: "none", planned: planned, cursor: cursor)
    }

    func background(_ cmd: Command, planned: [OSEvent], planHeld: HeldState, cursor: CGPoint?, selection: SelectedAll?,
                    directPixels: Bool, commandID: String? = nil, directory: FileRowSelection? = nil,
                    folder: ElementEntry<AXNode>? = nil, reviewedProcess: ProcessIdentity? = nil) -> ExecOutcome {
        func fail(_ why: String) -> ExecOutcome { ExecOutcome(ok: false, error: why, via: "none", planned: planned, cursor: cursor) }

        switch cmd {
        case .say, .done, .note, .taskAdd, .taskActivate, .taskDone:
            return ExecOutcome(ok: true, via: "noop", postedAt: clock.now(), planned: planned)
        case .wait(let ms):
            guard waitCancelable(ms: ms) else {
                return ExecOutcome(ok: false, error: "stale_context", via: "none", planned: planned)
            }
            return ExecOutcome(ok: true, via: "noop", postedAt: clock.now(), planned: planned)
        case .inspect:
            guard let p = cursor else { return fail("no_target_app") }
            if sharedDisplay != nil || requireSharedDisplay {
                guard acceptsSharedDisplayPoint(p) else { return fail("off_target_window") }
            }
            guard let pid = targetPID(at: p) else { return fail("no_target_app") }
            let node = AXNode.application(pid: pid).element(at: p)
            return ExecOutcome(ok: true, via: "ax-read", postedAt: clock.now(), observed: node?.summary ?? [:], planned: planned, cursor: cursor)
        default:
            break
        }

        let pid: pid_t
        var capture: ProcessIdentity?
        var reviewedProcess = reviewedProcess
        if let reviewedProcess {
            guard let cursor, clickProcess(at: cursor) == reviewedProcess else { return fail("stale_target") }
            pid = reviewedProcess.pid
            capture = reviewedProcess
        } else if let cursor, commandID != nil, stateLock.withLock({ openedLive != nil }) {
            // Never fall back to the last keyboard target for a covered or empty point.
            guard let owner = clickProcess(at: cursor) else { return fail("opened_app_not_at_target") }
            pid = owner.pid
            capture = owner
            reviewedProcess = owner
        } else if directPixels, let cursor {
            guard let instance = clickProcess(at: cursor) else { return fail("stale_target") }
            pid = instance.pid
            capture = instance
        } else {
            guard let target = targetPID(at: cursor) else { return fail("no_target_app") }
            pid = target
        }
        if pid == ownPID { return refuseOwnInput(planned, cursor: cursor) }
        if !matchesLiveOpen(pid, commandID: commandID) {
            return fail("opened_app_not_at_target")
        }
        if !held.isEmpty && lastPID != pid {
            releaseAll()
            return fail("target_changed")
        }
        let isKeyCommand: Bool = {
            switch cmd {
            case .type, .press, .hold: return true
            default: return planned.contains(where: { $0.kind == .keyDown || $0.kind == .unicode })
            }
        }()
        if (sharedDisplay != nil || requireSharedDisplay), isKeyCommand, !acceptsSharedDisplayKey(pid) {
            releaseAll()
            return fail("off_target_window")
        }
        lastPID = pid
        launchingPath = nil  // a click on another app names where keys go now
        if let selection, case .type(let text) = cmd {
            return replaceSelection(selection, text: text, pid: pid, requested: nil, planned: planned)
        }
        if let folder {
            guard let capture = capture ?? processIdentity(pid), let cursor,
                  let hit = Self.boundFolderHit(folder, pid: pid, point: cursor)
            else { return fail("stale_target") }
            return openFolder(hit, at: cursor, target: capture) { FolderMenu.lookup(pid) }
        }
        lazy var app = AXNode.application(pid: pid)
        var textTarget: ClickedField?

        switch cmd {
        // A double click is a gesture. AXOpen can change selection and
        // return an error both when it opens and when it does nothing.
        case .click(_, _, .left, 1) where preferAX && held.isEmpty:
            guard let p = cursor else { return fail("no_frame_mapping") }
            if directPixels || reviewedProcess != nil, let capture {
                let hit = pixelHit(capture.pid, p)
                if let out = axPixelClick(hit, at: p, target: capture, planned: planned) { return out }
                if let insert = hit?.insert, let id = commandID, !id.isEmpty {
                    textTarget = ClickedField(id: id, target: capture, time: clock.now(), insert: insert)
                }
            } else if let hit = app.elementOrDeepest(at: p),
                      let out = axClick(hit, planned: planned, cursor: p) {
                return out
            }
        case .type(let text) where preferAX:
            if let out = axType(text, app: app, planned: planned) { return out }
        case .press(let keys) where preferAX && Self.isSelectAll(keys, held: planHeld):
            if let node = app.focused, node.pid == pid, node.isText, !node.isSecure {
                guard let process = ProcessIdentity.of(pid) else { return fail("stale_target") }
                return selectAll(field: AXTextField(node), pid: pid, planned: planned) { requested in
                    guard ProcessIdentity.stillBound(process, current: ProcessIdentity.of(pid)),
                          let focused = app.focused, focused.pid == pid, CFEqual(focused.element, node.element),
                          focused.isText, !focused.isSecure, focused.enabled else { return false }
                    return requested.map { CFEqual($0.element, focused.element) } ?? true
                }
            }
        case .press(let keys) where preferAX && keys.count == 1:
            if let out = axPress(keys[0], app: app, planned: planned) { return out }
        default:
            break
        }

        // AX discovery can take time. Revalidate before posting the fallback.
        if cancelled || capture.map({ !targetAlive($0) }) == true { return fail("stale_target") }
        if let reviewedProcess {
            guard let cursor, clickProcess(at: cursor) == reviewedProcess else { return fail("stale_target") }
        }
        guard matchesLiveOpen(pid, commandID: commandID) else { return fail("opened_app_not_at_target") }
        var beforeKey: (() -> Bool)?
        var quitTarget: ProcessIdentity?
        if let closing = closeChord(cmd) {
            guard let target = capture ?? processIdentity(pid), target.pid == pid, targetAlive(target) else {
                return fail("stale_target")
            }
            beforeKey = { [unowned self] in self.targetAlive(target) }
            if closing == .quit { quitTarget = target }
        }
        var beforeKeyError = "stale_target"
        if let directory, case .press(let keys) = cmd, Self.chordKeys(keys) == ["cmd", "o"] {
            guard let capture = capture ?? processIdentity(pid), planHeld.isEmpty, commandID == nil else {
                return fail("selection_unverified")
            }
            beforeKey = { directory.valid(capture) }
            beforeKeyError = "selection_unverified"
        }
        // Direct pixel receipts stay scoped to the process. Only
        // planned input needs the additional dispatch diagnostics.
        var observed = ["pid": String(pid)]
        observed.merge(backgroundTargetMetadata(for: pid), uniquingKeysWith: { a, _ in a })
        if !directPixels && reviewedProcess == nil { observed["front"] = frontmostPID() == pid ? "1" : "0" }
        let sentBefore = postedCount
        var t = clock.now()
        do {
            t = try postAll(planned, to: .process(pid), beforeKey: beforeKey) ?? t
        } catch {
            return postingFailure(error, since: sentBefore, via: "pid-events", at: t,
                                  planned: planned, cursor: cursor, observed: observed,
                                  targetError: beforeKeyError)
        }
        if let quitTarget {
            return quitReceipt(quitTarget, postedAt: t, since: sentBefore, planned: planned)
        }
        if !directPixels { observed["posted"] = String(postedCount - sentBefore) }
        if let textTarget, stateLock.withLock({ () -> Bool in
            guard !_cancelled else { return false }
            clickedField = textTarget
            return true
        }) { observed["text_target"] = "bound" }
        if !directPixels, reviewedProcess == nil, let f = app.focused {
            observed.merge(f.summary.mapValues { $0 }, uniquingKeysWith: { a, _ in a })
        }
        return ExecOutcome(ok: true, via: planned.isEmpty ? "noop" : "pid-events", postedAt: t, observed: observed, planned: planned, cursor: cursor)
    }

    /// One shot. Never send an AX handle, window title or text value across the wire.
    private struct ClickedField {
        let id: String
        let target: ProcessIdentity
        let time: Double
        let insert: (Executor, String) -> ExecOutcome?
    }
    private var clickedField: ClickedField?
    private var fileRowSelection: FileRowSelection?

    func bindFileRowSelection(_ proof: FileRowSelection) -> Bool {
        stateLock.withLock {
            guard !_cancelled else { return false }
            fileRowSelection = proof
            return true
        }
    }

    func takeFileRowSelection() -> FileRowSelection? {
        stateLock.withLock {
            defer { fileRowSelection = nil }
            return fileRowSelection
        }
    }

    struct PixelHit {
        let pid: pid_t
        let frame: CGRect?
        let enabled: Bool
        var insert: ((Executor, String) -> ExecOutcome?)? = nil
        let press: (() -> AXError)?
    }

    /// Pure resolution for `pixelHit`: presses a pressable control at the exact
    /// hit or up to 2 levels above a passive `AXStaticText`/`AXImage` leaf whose
    /// enclosing bounds contain `point`. Returns `nil` for plain text, containers,
    /// or canvas so those fall through to exact coordinate events.
    static func resolvePixelHitChain(
        pid: pid_t,
        point: CGPoint,
        chain: [AXClickCandidate]
    ) -> PixelHit? {
        for (depth, node) in chain.prefix(3).enumerated() {
            if node.pid != pid {
                return depth == 0 ? PixelHit(pid: node.pid, frame: nil, enabled: false, press: nil) : nil
            }
            if AXNode.pressRoles.contains(node.role), node.canPress() {
                let frame = node.frame()
                if depth > 0, frame?.contains(point) != true { return nil }
                return PixelHit(pid: node.pid, frame: frame, enabled: node.enabled(), press: node.press)
            }
            guard Self.passiveLeafRoles.contains(node.role) else { return nil }
        }
        return nil
    }

    var pixelHit: (pid_t, CGPoint) -> PixelHit? = { pid, point in
        let app = AXNode.application(pid: pid)
        AXUIElementSetMessagingTimeout(app.element, 0.1)
        guard let hit = app.element(at: point) else { return nil }
        let owner = hit.pid
        guard owner == pid else { return PixelHit(pid: owner, frame: nil, enabled: false, press: nil) }
        AXUIElementSetMessagingTimeout(hit.element, 0.1)
        let attrs = hit.attributes([kAXRoleAttribute, kAXPositionAttribute, kAXSizeAttribute, kAXEnabledAttribute])
        guard let role = attrs.string(kAXRoleAttribute) else { return nil }
        if AXNode.textRoles.contains(role), !hit.isSecure, let window = hit.node(kAXWindowAttribute) {
            return PixelHit(pid: owner, frame: attrs.frame, enabled: attrs.enabled, insert: { executor, text in
                guard !executor.cancelled, hit.pid == owner, !hit.isSecure, hit.enabled,
                      hit.frame?.contains(point) == true, let current = hit.node(kAXWindowAttribute),
                      CFEqual(current.element, window.element),
                      let atPoint = app.element(at: point), CFEqual(atPoint.element, hit.element) else { return nil }
                return executor.axType(text, app: app, planned: [], expected: hit, bound: true)
            }, press: nil)
        }
        var chain: [AXClickCandidate] = [
            AXClickCandidate(
                pid: owner,
                role: role,
                frame: { attrs.frame },
                enabled: { attrs.enabled },
                canPress: { hit.actions.contains(kAXPressAction) },
                summary: { [:] },
                press: { AXUIElementPerformAction(hit.element, kAXPressAction as CFString) }
            )
        ]
        if Executor.passiveLeafRoles.contains(role) {
            var parent = hit.parent
            for _ in 0..<2 {
                guard let n = parent else { break }
                AXUIElementSetMessagingTimeout(n.element, 0.1)
                let pAttrs = n.attributes([kAXRoleAttribute, kAXPositionAttribute, kAXSizeAttribute, kAXEnabledAttribute])
                guard let pRole = pAttrs.string(kAXRoleAttribute) else { break }
                chain.append(AXClickCandidate(
                    pid: n.pid,
                    role: pRole,
                    frame: { pAttrs.frame },
                    enabled: { pAttrs.enabled },
                    canPress: { n.actions.contains(kAXPressAction) },
                    summary: { [:] },
                    press: { AXUIElementPerformAction(n.element, kAXPressAction as CFString) }
                ))
                guard Executor.passiveLeafRoles.contains(pRole) else { break }
                parent = n.parent
            }
        }
        return Executor.resolvePixelHitChain(pid: pid, point: point, chain: chain)
    }

    /// A live frame identifies an exact point. Never walk up to an ancestor
    /// or replace caret placement with field focus. Only nil permits fallback.
    private func axPixelClick(_ hit: PixelHit?, at point: CGPoint, target: ProcessIdentity, planned: [OSEvent]) -> ExecOutcome? {
        guard let hit else { return nil }
        guard hit.pid == target.pid, targetAlive(target), !cancelled, hit.frame?.contains(point) == true else {
            return ExecOutcome(ok: false, error: "stale_target", via: "none", planned: planned, cursor: point)
        }
        guard hit.enabled else { return ExecOutcome(ok: false, error: "element_disabled", via: "none") }
        guard let press = hit.press else { return nil }
        if let veto = activePreDispatchCheck?() {
            return ExecOutcome(ok: false, error: veto, via: "none", planned: planned, cursor: point)
        }
        let t = clock.now()
        let result = press()
        if result == .actionUnsupported { return nil }
        var obs = ["pid": String(target.pid)]
        obs.merge(backgroundTargetMetadata(for: target.pid), uniquingKeysWith: { a, _ in a })
        if result != .success { obs["posted"] = "1" }
        return ExecOutcome(ok: result == .success, error: result == .success ? nil : "press_unverified",
                           via: "ax-press", postedAt: t, observed: obs,
                           planned: planned, cursor: point)
    }

    /// Structural app identity of a background target process (bundle ID + display name, never field contents).
    /// Attributes nested Electron/Chromium helper processes to their enclosing host `.app`, matching `client.state`.
    func backgroundTargetMetadata(for pid: pid_t) -> [String: String] {
        guard let running = NSRunningApplication(processIdentifier: pid) else { return [:] }
        return Self.resolvedBackgroundMetadata(
            appName: running.localizedName,
            bundleID: running.bundleIdentifier,
            bundleURL: running.bundleURL
        )
    }

    static func resolvedBackgroundMetadata(
        appName: String?,
        bundleID: String?,
        bundleURL: URL?,
        hostLookup: (URL) -> (name: String?, bundleID: String?)? = Apps.defaultHostAppIdentity
    ) -> [String: String] {
        let identity = Apps.resolvedAppIdentity(
            appName: appName,
            bundleID: bundleID,
            bundleURL: bundleURL,
            hostLookup: hostLookup
        )
        var meta: [String: String] = [:]
        if let bundle = identity.bundleID { meta["target_bundle"] = bundle }
        if let name = identity.name { meta["target_app"] = name }
        return meta
    }

    /// Passive leaf content inside a button/link/menu item whose hit may safely
    /// resolve to its enclosing pressable control when its bounds match `cursor`.
    static let passiveLeafRoles: Set<String> = ["AXStaticText", "AXImage"]

    struct AXClickCandidate {
        let pid: pid_t
        let role: String
        let frame: () -> CGRect?
        let enabled: () -> Bool
        let canPress: () -> Bool
        let summary: () -> [String: String]
        let press: () -> AXError
    }

    /// Press a button-like element only when the hit itself (or the immediate
    /// pressable parent of a passive text/image leaf) contains `cursor`. Never
    /// replace a coordinate click with `AXFocus` on a text field or walk past
    /// containers to an unrelated ancestor: caret placement, click-triggered
    /// search popovers, and canvas clicks fall through to exact coordinate events.
    func axClick(_ hit: AXNode, planned: [OSEvent], cursor: CGPoint) -> ExecOutcome? {
        var chain: [AXClickCandidate] = []
        var node: AXNode? = hit
        for _ in 0..<3 {
            guard let n = node else { break }
            let pid = n.pid
            if pid == ownPID { return refuseOwnInput(planned, cursor: cursor) }
            let role = n.role
            chain.append(AXClickCandidate(
                pid: pid,
                role: role,
                frame: { n.frame },
                enabled: { n.enabled },
                canPress: { n.actions.contains(kAXPressAction) },
                summary: { n.summary },
                press: { AXUIElementPerformAction(n.element, kAXPressAction as CFString) }
            ))
            guard Self.passiveLeafRoles.contains(role) else { break }
            node = n.parent
        }
        return resolveAXClick(chain, planned: planned, cursor: cursor)
    }

    func resolveAXClick(_ chain: [AXClickCandidate], planned: [OSEvent], cursor: CGPoint) -> ExecOutcome? {
        for n in chain {
            if n.pid == ownPID { return refuseOwnInput(planned, cursor: cursor) }
            guard n.pid == lastPID, !cancelled else {
                return ExecOutcome(ok: false, error: "stale_target", via: "none", planned: planned, cursor: cursor)
            }
            if AXNode.pressRoles.contains(n.role), n.canPress() {
                guard n.frame()?.contains(cursor) == true else { return nil }
                guard n.enabled() else { return ExecOutcome(ok: false, error: "element_disabled", via: "none") }
                if let veto = activePreDispatchCheck?() {
                    return ExecOutcome(ok: false, error: veto, via: "none", planned: planned, cursor: cursor)
                }
                let t = clock.now()
                let result = n.press()
                if result == .actionUnsupported { return nil }
                var obs = n.summary()
                if result != .success { obs["posted"] = "1" }
                return ExecOutcome(ok: result == .success, error: result == .success ? nil : "press_unverified",
                                   via: "ax-press", postedAt: t, observed: obs,
                                   planned: planned, cursor: cursor)
            }
            guard Self.passiveLeafRoles.contains(n.role) else { break }
        }
        return nil
    }

    /// Testable seam for `axType`: wraps the AX attributes of one focused text field.
    struct AXTextField {
        var isSecure: Bool
        var readValue: () -> String?
        var isSettable: (String) -> Bool
        var set: (String, String) -> Bool
        var summary: () -> [String: String]
        var readRange: () -> NSRange? = { nil }
        var setRange: (NSRange) -> Bool = { _ in false }

        init(_ node: AXNode) {
            isSecure = node.isSecure
            readValue = { node.value }
            isSettable = { node.isSettable($0) }
            set = { node.set($0, $1 as CFString) }
            summary = { node.summary }
            readRange = {
                guard let raw = node.attr(kAXSelectedTextRangeAttribute), CFGetTypeID(raw) == AXValueGetTypeID() else { return nil }
                var r = CFRange()
                guard AXValueGetValue(raw as! AXValue, .cfRange, &r) else { return nil }
                return NSRange(location: r.location, length: r.length)
            }
            setRange = { range in
                var r = CFRange(location: range.location, length: range.length)
                guard let value = AXValueCreate(.cfRange, &r) else { return false }
                return node.set(kAXSelectedTextRangeAttribute, value)
            }
        }

        init(isSecure: Bool = false, readValue: @escaping () -> String?, isSettable: @escaping (String) -> Bool,
             set: @escaping (String, String) -> Bool, summary: @escaping () -> [String: String] = { ["role": "AXTextArea"] })
        {
            self.isSecure = isSecure
            self.readValue = readValue
            self.isSettable = isSettable
            self.set = set
            self.summary = summary
        }
    }

    struct SelectedAll {
        let pid: pid_t
        let field: AXTextField
        let matchesFocus: (AXNode?) -> Bool
        let range: NSRange
        let valueHash: Int  // detect edits without retaining the field's text
    }

    static func isSelectAll(_ keys: [String], held: HeldState) -> Bool {
        held.isEmpty && keys.count == 2 && keys.contains("a") && (keys.contains("cmd") || keys.contains("rightcmd"))
    }

    /// A background app can ignore posted shortcuts. Verify the selection
    /// in the field before acknowledging Cmd+A.
    func selectAll(field: AXTextField, pid: pid_t, planned: [OSEvent], matchesFocus: @escaping (AXNode?) -> Bool) -> ExecOutcome {
        selectedAll = nil
        let t = clock.now()
        guard !field.isSecure, matchesFocus(nil), let value = field.readValue() else {
            return ExecOutcome(ok: false, error: "stale_target", via: "none")
        }
        let range = NSRange(location: 0, length: value.utf16.count)
        guard field.isSettable(kAXSelectedTextRangeAttribute) else {
            return ExecOutcome(ok: false, error: "selection_unverified", via: "none")
        }
        if let veto = activePreDispatchCheck?() { return ExecOutcome(ok: false, error: veto, via: "none") }
        guard !cancelled else { return ExecOutcome(ok: false, error: "stale_target", via: "none") }
        guard field.setRange(range), field.readRange() == range, !cancelled else {
            return ExecOutcome(ok: false, error: "selection_unverified", via: "ax-select-all", postedAt: t,
                               observed: ["posted": "1"])
        }
        let newSelection = SelectedAll(pid: pid, field: field, matchesFocus: matchesFocus, range: range, valueHash: value.hashValue)
        let kept = stateLock.withLock { () -> Bool in
            guard !_cancelled else { return false }
            _selectedAll = newSelection
            return true
        }
        guard kept else {
            return ExecOutcome(ok: false, error: "stale_target", via: "ax-select-all", postedAt: t,
                               observed: ["posted": "1"])
        }
        return ExecOutcome(ok: true, via: "ax-select-all", postedAt: t, planned: planned)
    }

    /// Refocusing can collapse the selection. Replace in place and check the
    /// whole result, even when the original text already matched.
    func replaceSelection(_ selection: SelectedAll, text: String, pid: pid_t, requested: AXNode?, planned: [OSEvent]) -> ExecOutcome {
        let field = selection.field
        guard mode == .background, preferAX, held.isEmpty, selection.pid == pid, selection.matchesFocus(requested),
              let value = field.readValue(), value.utf16.count == selection.range.length,
              value.hashValue == selection.valueHash, field.readRange() == selection.range else {
            return ExecOutcome(ok: false, error: "stale_target", via: "none")
        }
        let t = clock.now()
        let expected = Self.normalizeAXText(text)
        // WebKit can accept AXSelectedText without editing the field.
        // The verified selection spans the whole value. Write it once.
        guard let attribute = [kAXValueAttribute, kAXSelectedTextAttribute].first(where: field.isSettable) else {
            return ExecOutcome(ok: false, error: "replacement_unverified", via: "none")
        }
        if let veto = activePreDispatchCheck?() { return ExecOutcome(ok: false, error: veto, via: "none") }
        guard !cancelled else { return ExecOutcome(ok: false, error: "stale_target", via: "none") }
        let via = attribute == kAXSelectedTextAttribute ? "ax-insert" : "ax-value"
        guard field.set(attribute, text), waitForAXValue(field, matching: { Self.normalizeAXText($0) == expected }) != nil else {
            // An ambiguous write must never be retried as an append.
            return ExecOutcome(ok: false, error: "replacement_unverified", via: via, postedAt: t,
                               observed: ["posted": "1"])
        }
        return ExecOutcome(ok: true, via: via, postedAt: t, observed: field.summary(), planned: planned)
    }

    static func normalizeAXText(_ s: String) -> String {
        s.replacingOccurrences(of: "\r\n", with: "\n")
            .replacingOccurrences(of: "\r", with: "\n")
            .replacingOccurrences(of: "\u{00A0}", with: " ")
    }

    static func occurrenceCount(of needle: String, in haystack: String) -> Int {
        guard !needle.isEmpty else { return 0 }
        var count = 0
        var start = haystack.startIndex
        while let range = haystack.range(of: needle, range: start..<haystack.endIndex) {
            count += 1
            start = range.upperBound
        }
        return count
    }

    /// True when `after` reflects inserting `text` into `before`, allowing
    /// editor normalization (e.g. Electron/Chromium `contenteditable` reporting
    /// `"\n"` when empty and `text + "\n"` after insert, or NBSP spaces).
    static func didAXInsert(_ text: String, before: String, after: String, requireCountIncrease: Bool) -> Bool {
        let normText = normalizeAXText(text)
        guard !normText.isEmpty else { return false }
        let normBefore = normalizeAXText(before)
        let normAfter = normalizeAXText(after)
        guard normAfter != normBefore, normAfter.contains(normText) else { return false }
        if requireCountIncrease && normBefore.contains(normText) {
            return occurrenceCount(of: normText, in: normAfter) > occurrenceCount(of: normText, in: normBefore)
        }
        return true
    }

    func waitForAXInsert(_ text: String, before: String, field: AXTextField, requireCountIncrease: Bool) -> String? {
        waitForAXValue(field) { Self.didAXInsert(text, before: before, after: $0, requireCountIncrease: requireCountIncrease) }
    }

    func waitForAXValue(_ field: AXTextField, matching accept: (String) -> Bool) -> String? {
        let stepUs: useconds_t = 10_000  // 10 ms
        let maxPolls = max(0, Int((axTypeSettleTimeout * 1000 / 10).rounded()))
        for attempt in 0...maxPolls {
            if cancelled { return nil }
            if let after = field.readValue(), accept(after) { return after }
            if attempt < maxPolls { axTypeSleep(stepUs) }
        }
        return nil
    }

    /// Insert text into the focused text element of the app.
    func axType(_ text: String, app: AXNode, planned: [OSEvent], expected: AXNode? = nil, bound: Bool = false) -> ExecOutcome? {
        let focus = app.focused
        if let expected, focus.map({ CFEqual($0.element, expected.element) }) != true {
            return ExecOutcome(ok: false, error: "focus_unverified", via: "none")
        }
        guard let node = focus else { return nil }
        guard node.pid == app.pid else { return ExecOutcome(ok: false, error: "stale_target", via: "none") }
        guard node.isText else { return nil }
        guard node.enabled else { return ExecOutcome(ok: false, error: "element_disabled", via: "none") }
        return axType(text, field: AXTextField(node), planned: planned, bound: bound)
    }

    func axType(_ text: String, field: AXTextField, planned: [OSEvent], bound: Bool = false) -> ExecOutcome? {
        guard !text.isEmpty else { return nil }
        let original = field.isSecure ? nil : field.readValue()
        let attribute: String
        let value: String
        var expected: String?
        if field.isSettable(kAXSelectedTextAttribute) {
            attribute = kAXSelectedTextAttribute
            value = text
            if bound, let original {
                // AX ranges use UTF-16 offsets. A substring that was already
                // elsewhere in the draft cannot prove this particular edit.
                if let range = field.readRange() {
                    let count = original.utf16.count
                    guard (0...count).contains(range.location), (0...(count - range.location)).contains(range.length),
                          let selection = Range(range, in: original),
                          selection.lowerBound.samePosition(in: original) != nil,
                          selection.upperBound.samePosition(in: original) != nil else { return nil }
                    expected = original.replacingCharacters(in: selection, with: text)
                } else {
                    expected = original == "\n" || original == "\r\n" ? text : original + text
                }
            }
        } else if let original, field.isSettable(kAXValueAttribute) {
            // An append cannot stand in for typing over a selection or in the middle of a draft.
            if let range = field.readRange(), range.length != 0 || range.location != original.utf16.count {
                return nil
            }
            // Chromium reports an empty editable block as a lone newline.
            attribute = kAXValueAttribute
            let empty = (original == "\n" || original == "\r\n") && !text.hasPrefix("\n")
            value = empty ? text : original + text
            if bound { expected = value }
        } else {
            return nil  // No AX write attempted. Process key events are still safe.
        }
        guard !bound || expected != nil else { return nil }
        if let veto = activePreDispatchCheck?() {
            return ExecOutcome(ok: false, error: veto, via: "none")
        }
        guard !cancelled else { return ExecOutcome(ok: false, error: "stale_target", via: "none") }
        let t = clock.now()
        let append = attribute == kAXValueAttribute
        let via = append ? "ax-value" : "ax-insert"
        let unverified = ExecOutcome(ok: false, error: "insertion_unverified", via: via, postedAt: t,
                                     observed: ["posted": "1"], planned: planned)
        guard field.set(attribute, value) else { return unverified }
        if let original, let expected {
            let before = Self.normalizeAXText(original)
            let edit = Self.normalizeAXText(expected)
            let matched = waitForAXValue(field) { after in
                let result = Self.normalizeAXText(after)
                return result != before && (result == edit ||
                    ((before.isEmpty || before == "\n") && result == edit + "\n"))
            }
            guard matched != nil else { return unverified }
            return ExecOutcome(ok: true, via: via, postedAt: t,
                               observed: ["ax_result": "insertion_verified"], planned: planned)
        }
        if field.isSecure {
            return ExecOutcome(ok: true, via: via, postedAt: t, observed: field.summary(), planned: planned)
        }
        // Without the original value, a match could be text that was already there.
        guard let original,
              let after = waitForAXInsert(text, before: original, field: field, requireCountIncrease: append)
        else { return unverified }
        var obs = field.summary()
        obs["value"] = String(after.prefix(200))
        return ExecOutcome(ok: true, via: via, postedAt: t, observed: obs, planned: planned)
    }

    /// Return confirms and Escape cancels the focused element when it supports it.
    func axPress(_ key: String, app: AXNode, planned: [OSEvent]) -> ExecOutcome? {
        let action: String
        switch key {
        case "return": action = kAXConfirmAction
        case "escape": action = kAXCancelAction
        default: return nil
        }
        guard let f = app.focused else { return nil }
        if f.pid == ownPID { return refuseOwnInput(planned) }
        guard f.actions.contains(action) else { return nil }
        if let veto = activePreDispatchCheck?() {
            return ExecOutcome(ok: false, error: veto, via: "none", planned: planned)
        }
        let t = clock.now()
        guard f.pid == app.pid, !cancelled else { return ExecOutcome(ok: false, error: "stale_target", via: "none") }
        guard f.perform(action) else {
            return ExecOutcome(ok: false, error: "press_unverified", via: "ax-confirm", postedAt: t,
                               observed: ["posted": "1"], planned: planned)
        }
        return ExecOutcome(ok: true, via: "ax-confirm", postedAt: t, observed: f.summary, planned: planned)
    }

    // MARK: - open "name"

    /// Name -> app or folder on this Mac (OpenTarget), else a running app by
    /// name or bundle id. Replaceable in tests.
    public var resolveOpen: (String) -> OpenTarget? = { name in
        let fm = FileManager.default
        let isFolder: (String) -> Bool = { p in
            var dir: ObjCBool = false
            return fm.fileExists(atPath: p, isDirectory: &dir) && dir.boolValue && !NSWorkspace.shared.isFilePackage(atPath: p)
        }
        if let t = OpenTarget.resolve(name, home: fm.homeDirectoryForCurrentUser.path, isFolder: isFolder,
                                      list: { (try? fm.contentsOfDirectory(atPath: $0)) ?? [] }) {
            return t
        }
        guard !name.hasPrefix("/"), !name.hasPrefix("~") else { return nil }
        return ApplicationNames.running(name, in: NSWorkspace.shared.runningApplications) {
            ApplicationNames.installed(name)
        }
    }

    private var hasCustomPerformOpen = false

    /// Opens the app (NSWorkspace) or the folder (in Finder). `activate`:
    /// bring it forward (drive); background opens without taking focus.
    /// Returns an error string or nil. Replaceable in tests.
    public var performOpen: (OpenTarget, Bool) -> String? = { target, activate in
        let ws = NSWorkspace.shared
        let cfg = NSWorkspace.OpenConfiguration()
        cfg.activates = activate
        let done = DispatchSemaphore(value: 0)
        var failed = false
        switch target {
        case .link(let url, let browser):
            if let browser {
                ws.open([url], withApplicationAt: browser, configuration: cfg) { _, e in
                    failed = e != nil
                    done.signal()
                }
            } else {
                ws.open(url, configuration: cfg) { _, e in
                    failed = e != nil
                    done.signal()
                }
            }
        case .app(let path):
            ws.openApplication(at: URL(fileURLWithPath: path), configuration: cfg) { _, e in
                failed = e != nil
                done.signal()
            }
        case .folder(let path):
            // Finder, never the folder's default handler: a folder only ever shows in Finder.
            guard let finder = ws.urlForApplication(withBundleIdentifier: "com.apple.finder") else { return "open_failed" }
            ws.open([URL(fileURLWithPath: path, isDirectory: true)], withApplicationAt: finder, configuration: cfg) { _, e in
                failed = e != nil
                done.signal()
            }
        }
        if done.wait(timeout: .now() + 5) == .timedOut { return "open_timeout" }
        return failed ? "open_failed" : nil
    } {
        didSet { hasCustomPerformOpen = true }
    }

    /// Canonical path string for an app bundle URL, resolving symlinks (such as
    /// `/Applications/Safari.app` -> Cryptex) and normalizing away any trailing
    /// slash difference between directory and non-directory `URL` values.
    static func canonicalAppPath(_ url: URL) -> String {
        url.resolvingSymlinksInPath().standardizedFileURL.path
    }

    static func canonicalAppPath(_ path: String) -> String {
        canonicalAppPath(URL(fileURLWithPath: path))
    }

    static func sameAppPath(_ lhs: String, _ rhs: String) -> Bool {
        canonicalAppPath(lhs).lowercased() == canonicalAppPath(rhs).lowercased()
    }

    static func defaultSecurityPromptActive() -> Bool {
        IsSecureEventInputEnabled() || Apps.frontmost?.bundleIdentifier == "com.apple.SecurityAgent"
    }

    /// Hook to detect an active macOS security/password prompt (Secure Input or SecurityAgent)
    /// so Drive `open` window restoration never steals focus from system authentication dialogs.
    /// Replaceable in tests; defaults to live OS check only when posting real events.
    var isSecurityPromptActive: (() -> Bool)?

    private func securityPromptIsActive() -> Bool {
        if let custom = isSecurityPromptActive { return custom() }
        return poster is CGEventPoster ? Self.defaultSecurityPromptActive() : false
    }

    /// Multi-display fail-closed pre-check before `performOpen`: when an already-running
    /// Drive target app has visible windows exclusively outside `sharedArea` (and none on
    /// `sharedArea`), refuse with `off_target_window` without activating it (1:1 with
    /// Windows `clients/windows/src/win/launch.rs`).
    static func shouldRefuseUnsharedMultiDisplayOpen(
        onScreenWindows: [CGRect],
        sharedArea: CGRect?
    ) -> Bool {
        guard let sharedArea else { return false }
        let valid = onScreenWindows.filter(isValidBounds)
        guard !valid.isEmpty else { return false }
        return !valid.contains { sharedArea.contains(CGPoint(x: $0.midX, y: $0.midY)) }
    }

    /// Test hook overriding post-open Drive window restoration.
    var restoreOpenedApp: ((pid_t) -> Void)?

    struct RestorableWindow {
        let minimized: Bool
        let standard: Bool
        let frame: CGRect?
        let unminimize: () -> Bool
        let raise: () -> Void
    }

    static func classifyRestorableWindow(
        role: String,
        subrole: String,
        minimized: Bool,
        frame: CGRect?
    ) -> (minimized: Bool, standard: Bool, frame: CGRect?)? {
        guard role == kAXWindowRole else { return nil }
        let validFrame = frame.flatMap { isValidBounds($0) ? $0 : nil }
        return (minimized: minimized, standard: subrole == kAXStandardWindowSubrole, frame: validFrame)
    }

    static func sharedAreaForRestore(
        sharedDisplay: DisplayGeometry?,
        requireSharedDisplay: Bool,
        allDisplays: [DisplayGeometry],
        isSharedDisplayActive: Bool
    ) -> (allowed: Bool, sharedArea: CGRect?) {
        if let display = sharedDisplay {
            guard isSharedDisplayActive else { return (false, nil) }
            if !allDisplays.isEmpty && !allDisplays.contains(display) {
                return (false, nil)
            }
            if allDisplays.count == 1 && allDisplays.contains(display) {
                return (true, nil)
            }
            return (true, CGRect(x: display.x, y: display.y, width: display.widthPt, height: display.heightPt))
        }
        return (!requireSharedDisplay, nil)
    }

    /// Brings an already-running Drive-opened app visibly onto the shared display:
    /// unhides hidden apps (`⌘H`), unminimizes a minimized Dock window when no
    /// on-screen window exists on the shared display, raises the chosen window,
    /// and reinforces foreground activation. Preserves multi-display isolation
    /// when `sharedArea` is non-nil (never unhides, unminimizes, or activates
    /// windows that live exclusively on an unshared display).
    static func restoreRunningAppWindow(
        isHidden: Bool,
        isActive: Bool,
        onScreenWindows: [CGRect],
        sharedArea: CGRect?,
        canProceed: () -> Bool = { true },
        axWindows: () -> [RestorableWindow],
        unhide: () -> Void,
        activate: () -> Void
    ) {
        guard canProceed() else { return }

        func inScope(_ rect: CGRect?) -> Bool {
            guard let area = sharedArea else { return true }
            guard let rect, isValidBounds(rect) else { return false }
            return area.contains(CGPoint(x: rect.midX, y: rect.midY))
        }

        let hasVisibleOnShared = onScreenWindows.contains { isValidBounds($0) && inScope($0) }

        // Fast path: app is not hidden, already has an on-screen window on the
        // shared display, and is already frontmost. Zero AX IPC needed.
        if !isHidden && hasVisibleOnShared && isActive {
            return
        }

        // Already has an on-screen window on the shared display, just inactive:
        // reinforce activation and raise a non-minimized window without popping
        // open unrelated minimized windows.
        if !isHidden && hasVisibleOnShared {
            let eligible = axWindows().filter { !$0.minimized && inScope($0.frame) }
            guard canProceed() else { return }
            if let target = eligible.first(where: \.standard) ?? eligible.first {
                target.raise()
                guard canProceed() else { return }
            }
            activate()
            return
        }

        // Single-display hidden app: unhide before inspecting windows so apps
        // that omit AXWindows while hidden can still be raised/unminimized.
        if isHidden && sharedArea == nil {
            guard canProceed() else { return }
            unhide()
            guard canProceed() else { return }
        }

        let eligible = axWindows().filter { inScope($0.frame) }
        guard canProceed() else { return }

        // Multi-display fail-closed guard: when no window is on-screen on the
        // shared display and no AX window is proven to lie on `sharedArea`,
        // do not unhide, unminimize, or activate an unshared/unknown window.
        if sharedArea != nil && !hasVisibleOnShared && eligible.isEmpty {
            return
        }

        // Prefer a non-minimized eligible window (e.g., freshly unhidden or on
        // another Space) over unminimizing a separate Dock-minimized window.
        let nonMinimized = eligible.filter { !$0.minimized }
        if let target = nonMinimized.first(where: \.standard) ?? nonMinimized.first {
            if isHidden && sharedArea != nil {
                guard canProceed() else { return }
                unhide()
                guard canProceed() else { return }
            }
            target.raise()
            guard canProceed() else { return }
            activate()
            return
        }

        // Otherwise unminimize the first eligible minimized window (preferring
        // standard windows), falling through if AX rejects the first candidate.
        // On multi-display hidden apps, unminimize before calling `unhide()` so
        // a rejected unminimize never reveals or focuses an unshared window.
        let minimizedOrdered = eligible.filter { $0.minimized && $0.standard }
            + eligible.filter { $0.minimized && !$0.standard }
        for win in minimizedOrdered {
            guard canProceed() else { return }
            if win.unminimize() {
                guard canProceed() else { return }
                if isHidden && sharedArea != nil {
                    unhide()
                    guard canProceed() else { return }
                }
                win.raise()
                guard canProceed() else { return }
                activate()
                return
            }
        }

        // Cold launch / empty AX / unminimize rejected: only reinforce activation
        // when single-display or already visible on `sharedArea` — never focus an
        // unshared-display window when multi-display unminimize failed.
        if (sharedArea == nil || hasVisibleOnShared) && (isHidden || !isActive) {
            guard canProceed() else { return }
            if isHidden && sharedArea != nil {
                unhide()
                guard canProceed() else { return }
            }
            activate()
        }
    }

    private func defaultRestoreOpenedApp(_ pid: pid_t, expectedPath: String) {
        guard pid > 0, pid != ownPID else { return }
        guard let app = NSRunningApplication(processIdentifier: pid), !app.isTerminated else { return }
        guard let bundleURL = app.bundleURL,
              Self.sameAppPath(bundleURL.path, expectedPath) else { return }
        guard let identity = processIdentity(pid), targetAlive(identity) else { return }

        let (initialDisplay, initialRequired) = stateLock.withLock { (_sharedDisplay, _requireSharedDisplay) }
        let displays = activeDisplays()
        let active = initialDisplay.map {
            (poster is CGEventPoster || !displays.isEmpty) ? displays.contains($0) : true
        } ?? false
        let policy = Self.sharedAreaForRestore(
            sharedDisplay: initialDisplay,
            requireSharedDisplay: initialRequired,
            allDisplays: displays,
            isSharedDisplayActive: active
        )
        guard policy.allowed else { return }

        let canProceed: () -> Bool = { [self] in
            guard !cancelled, activePreDispatchCheck?() == nil,
                  !securityPromptIsActive(),
                  !app.isTerminated, targetAlive(identity) else { return false }
            let (curDisplay, curRequired) = stateLock.withLock { (_sharedDisplay, _requireSharedDisplay) }
            if curDisplay != initialDisplay || curRequired != initialRequired { return false }
            if let curDisplay {
                return isSharedDisplayActive(curDisplay)
            }
            return !curRequired
        }
        guard canProceed() else { return }

        // Separate read enumeration budget (200 ms) from per-write action budgets (120 ms each,
        // capped by a 450 ms hard ceiling) so enumerating a heavy app never starves raise/frontmost.
        let startedAt = DispatchTime.now().uptimeNanoseconds
        let readDeadline = startedAt &+ 200_000_000
        let hardDeadline = startedAt &+ 450_000_000
        let timeoutUntil: (UInt64) -> Float = { limit in
            let now = DispatchTime.now().uptimeNanoseconds
            let capped = min(limit, hardDeadline)
            guard now < capped else { return 0 }
            return Float(min(0.12, Double(capped - now) / 1_000_000_000))
        }
        let readTimeout: () -> Float = { timeoutUntil(readDeadline) }
        let writeTimeout: () -> Float = { timeoutUntil(DispatchTime.now().uptimeNanoseconds &+ 120_000_000) }

        let readAXWindows: () -> [RestorableWindow] = {
            guard canProceed(), AXPermission.trusted else { return [] }
            let t0 = readTimeout()
            guard t0 > 0 else { return [] }
            let axApp = AXNode.application(pid: pid)
            AXUIElementSetMessagingTimeout(axApp.element, t0)
            var rawWindows = Array(axApp.windows.prefix(16))
            if rawWindows.isEmpty {
                for attrName in [kAXMainWindowAttribute, kAXFocusedWindowAttribute] {
                    guard canProceed() else { return [] }
                    let wt = readTimeout()
                    guard wt > 0 else { break }
                    AXUIElementSetMessagingTimeout(axApp.element, wt)
                    if let extra = axApp.node(attrName),
                       !rawWindows.contains(where: { CFEqual($0.element, extra.element) }) {
                        rawWindows.append(extra)
                    }
                }
                if rawWindows.isEmpty, canProceed() {
                    let wt = readTimeout()
                    if wt > 0 {
                        AXUIElementSetMessagingTimeout(axApp.element, wt)
                        if let focusedWin = axApp.focused?.node(kAXWindowAttribute),
                           !rawWindows.contains(where: { CFEqual($0.element, focusedWin.element) }) {
                            rawWindows.append(focusedWin)
                        }
                    }
                }
            }
            var out: [RestorableWindow] = []
            out.reserveCapacity(rawWindows.count)
            for win in rawWindows {
                guard canProceed() else { return [] }
                guard win.pid == pid else { continue }
                let wt = readTimeout()
                guard wt > 0 else { break }
                AXUIElementSetMessagingTimeout(win.element, wt)
                let attrs = win.attributes(
                    [kAXRoleAttribute, kAXSubroleAttribute, kAXMinimizedAttribute, kAXPositionAttribute, kAXSizeAttribute],
                    beforeRead: {
                        guard canProceed() else { return false }
                        let stepTimeout = readTimeout()
                        guard stepTimeout > 0 else { return false }
                        AXUIElementSetMessagingTimeout(win.element, stepTimeout)
                        return true
                    }
                )
                guard let classified = Self.classifyRestorableWindow(
                    role: attrs.string(kAXRoleAttribute) ?? "",
                    subrole: attrs.string(kAXSubroleAttribute) ?? "",
                    minimized: (attrs.values[kAXMinimizedAttribute] as? Bool) == true,
                    frame: attrs.frame
                ) else { continue }
                out.append(RestorableWindow(
                    minimized: classified.minimized,
                    standard: classified.standard,
                    frame: classified.frame,
                    unminimize: {
                        guard canProceed() else { return false }
                        let ut = writeTimeout()
                        guard ut > 0 else { return false }
                        AXUIElementSetMessagingTimeout(win.element, ut)
                        return win.set(kAXMinimizedAttribute, kCFBooleanFalse)
                    },
                    raise: {
                        guard canProceed() else { return }
                        let rt1 = writeTimeout()
                        guard rt1 > 0 else { return }
                        AXUIElementSetMessagingTimeout(win.element, rt1)
                        _ = win.set(kAXMainAttribute, kCFBooleanTrue)
                        guard canProceed() else { return }
                        let rt2 = writeTimeout()
                        guard rt2 > 0 else { return }
                        AXUIElementSetMessagingTimeout(win.element, rt2)
                        _ = win.perform(kAXRaiseAction)
                    }
                ))
            }
            return out
        }

        Self.restoreRunningAppWindow(
            isHidden: app.isHidden,
            isActive: app.isActive,
            onScreenWindows: windowBoundsForPID(pid),
            sharedArea: policy.sharedArea,
            canProceed: canProceed,
            axWindows: readAXWindows,
            unhide: {
                guard canProceed() else { return }
                _ = app.unhide()
            },
            activate: {
                guard canProceed() else { return }
                if AXPermission.trusted {
                    let at = writeTimeout()
                    if at > 0 {
                        let axApp = AXNode.application(pid: pid)
                        AXUIElementSetMessagingTimeout(axApp.element, at)
                        _ = axApp.set(kAXFrontmostAttribute, kCFBooleanTrue)
                    }
                }
                guard canProceed() else { return }
                if !app.activate() || !app.isActive {
                    // On macOS 14+, cooperative `activate()` from a non-activating floating
                    // overlay can be silently ignored; reinforce with ignoring-other-apps bit.
                    _ = app.activate(options: NSApplication.ActivationOptions(rawValue: 1 << 1))
                }
            }
        )
    }

    /// Only an active task can remember its last successful app open.
    /// Direct commands with no task leave the default browser alone.
    struct TaskOpens {
        var lastApp: URL?
    }
    var taskOpens: TaskOpens?

    /// Whether this app can open the web link (a browser). Compared by bundle
    /// id: Safari's real path is in a cryptex, not the /Applications path.
    var isBrowser: (URL, URL) -> Bool = { app, url in
        guard let id = Bundle(url: app)?.bundleIdentifier?.lowercased() else { return false }
        return NSWorkspace.shared.urlsForApplications(toOpen: url)
            .contains { Bundle(url: $0)?.bundleIdentifier?.lowercased() == id }
    }
    public var defaultHandler: (URL) -> URL? = { NSWorkspace.shared.urlForApplication(toOpen: $0) }

    /// `open "name"`: no input events. Background opens without bringing
    /// anything forward; drive brings it forward. Drive reports only the opened
    /// app's display name for verification.
    func open(_ name: String, bindLive: Bool = false) -> ExecOutcome {
        func fail(_ why: String) -> ExecOutcome { ExecOutcome(ok: false, error: why, via: "none") }
        let target: OpenTarget
        do {
            if let url = try OpenTarget.linkURL(name) {
                var browser: URL?
                if let scheme = url.scheme?.lowercased(), scheme == "http" || scheme == "https",
                   let opened = taskOpens?.lastApp, isBrowser(opened, url) {
                    // "open Safari, then the page": the page belongs in the
                    // browser this task just opened. Without one it goes to
                    // the default browser, even when another browser is in front.
                    browser = opened
                }
                target = .link(url: url, browser: browser)
            } else {
                guard let resolved = resolveOpen(name)
                    ?? OpenTarget.resolveDefaultBrowser(name, defaultHandler: defaultHandler)
                else { return fail("open_not_found") }
                target = resolved
            }
        } catch let error as OpenTarget.LinkError {
            return fail(error.rawValue)
        } catch {
            return fail("open_invalid_url")
        }
        let kind: String
        switch target {
        case .link(let url, _):
            kind = url.scheme?.lowercased() == "mailto" ? "draft" : "url"
        case .app:
            kind = "app"
        case .folder:
            kind = "folder"
        }
        if let veto = activePreDispatchCheck?() { return fail(veto) }
        if mode == .drive, case .app(let path) = target,
           let prePID = runningPID(path), prePID > 0, prePID != ownPID {
            let (sharedDisplay, requireShared) = stateLock.withLock { (_sharedDisplay, _requireSharedDisplay) }
            if sharedDisplay != nil {
                let displays = activeDisplays()
                let active = sharedDisplay.map {
                    (poster is CGEventPoster || !displays.isEmpty) ? displays.contains($0) : true
                } ?? false
                let policy = Self.sharedAreaForRestore(
                    sharedDisplay: sharedDisplay,
                    requireSharedDisplay: requireShared,
                    allDisplays: displays,
                    isSharedDisplayActive: active
                )
                if policy.allowed,
                   Self.shouldRefuseUnsharedMultiDisplayOpen(
                       onScreenWindows: windowBoundsForPID(prePID),
                       sharedArea: policy.sharedArea
                   ) {
                    return fail("off_target_window")
                }
            }
        }
        let t = clock.now()
        if let err = performOpen(target, mode == .drive) { return fail(err) }
        switch target {
        case .app(let path): taskOpens?.lastApp = URL(fileURLWithPath: path)
        case .folder: taskOpens?.lastApp = nil
        case .link: break
        }
        if mode == .background, held.isEmpty {
            launchingPath = nil
            switch target {
            case .app(let path):
                let running = runningPID(path)
                if bindLive {
                    let instance = running.flatMap(processIdentity)
                    stateLock.withLock { openedLive = (path, instance) }
                }
                if let pid = running {
                    lastPID = pid
                } else {
                    lastPID = nil
                    launchingPath = path
                }
            case .link(let url, let browser):
                lastPID = (browser ?? defaultHandler(url)).flatMap { runningPID($0.path) }
            case .folder: break
            }
        }
        var observed = ["open": kind]
        if mode == .drive, case .app(let path) = target {
            if bindLive { observed["opened_bundle"] = Bundle(path: path)?.bundleIdentifier }
            if let pid = runningPID(path) {
                if pid > 0, pid != ownPID, !cancelled, activePreDispatchCheck?() == nil, !securityPromptIsActive() {
                    if let customRestore = restoreOpenedApp {
                        customRestore(pid)
                    } else if !hasCustomPerformOpen, poster is CGEventPoster {
                        defaultRestoreOpenedApp(pid, expectedPath: path)
                    }
                }
                if pid > 0, let app = NSRunningApplication(processIdentifier: pid), !app.isTerminated,
                   let bundleURL = app.bundleURL, Self.sameAppPath(bundleURL.path, path) {
                    observed["opened_app"] = app.localizedName
                }
            }
        }
        return ExecOutcome(ok: true, via: "workspace", postedAt: t, observed: observed)
    }

    // MARK: - copy X Y W H

    /// Largest picture accepted for the clipboard (a full 1280 px frame as PNG is well under this).
    public static let maxClipboardPNG = 12 * 1024 * 1024

    /// Puts PNG data on the general pasteboard. Replaceable in tests.
    public var writeClipboard: (Data) -> Bool = { png in
        guard NSImage(data: png) != nil else { return false }
        let pb = NSPasteboard.general
        pb.clearContents()
        return pb.setData(png, forType: .png)
    }

    /// `copy X Y W H`: the picture the brain sent with the command goes to the
    /// clipboard. No input events.
    public func copyPicture(_ png: Data?) -> ExecOutcome {
        func fail(_ why: String) -> ExecOutcome { ExecOutcome(ok: false, error: why, via: "none") }
        guard let png, !png.isEmpty, png.count <= Self.maxClipboardPNG,
              png.starts(with: [0x89, 0x50, 0x4E, 0x47]) else { return fail("bad_command: copy came without a picture") }
        let t = clock.now()
        guard writeClipboard(png) else { return fail("copy_failed") }
        return ExecOutcome(ok: true, via: "clipboard", postedAt: t, observed: ["copied": "picture"])
    }

    /// The running process for an app bundle path. Replaceable in tests.
    public var runningPID: (String) -> pid_t? = { path in
        let standardized = URL(fileURLWithPath: path).standardizedFileURL.path.lowercased()
        let running = NSWorkspace.shared.runningApplications.filter { !$0.isTerminated && $0.processIdentifier > 0 }
        let fastMatches = running.filter {
            $0.bundleURL?.standardizedFileURL.path.lowercased() == standardized
        }
        if !fastMatches.isEmpty {
            return (fastMatches.first { $0.activationPolicy == .regular } ?? fastMatches.first)?.processIdentifier
        }
        let targetPath = Executor.canonicalAppPath(path).lowercased()
        let canonicalMatches = running.filter {
            $0.bundleURL.map { Executor.canonicalAppPath($0).lowercased() } == targetPath
        }
        return (canonicalMatches.first { $0.activationPolicy == .regular } ?? canonicalMatches.first)?.processIdentifier
    }

    var processIdentity: (pid_t) -> ProcessIdentity? = ProcessIdentity.of
    /// Kernel parent PID lookup for verifying Electron/Chromium helper process lineage. Replaceable in tests.
    var parentPID: (pid_t) -> pid_t? = ProcessIdentity.parentPID
    /// Bundle URL lookup for a running PID (for Electron helper host-app attribution). Replaceable in tests.
    var bundleURLForPID: (pid_t) -> URL? = { NSRunningApplication(processIdentifier: $0)?.bundleURL }
    private var openedLive: (path: String, instance: ProcessIdentity?)?

    private static func canonicalBundlePath(_ path: String) -> String {
        URL(fileURLWithPath: path).resolvingSymlinksInPath().standardizedFileURL.path
    }

    private func isDescendant(_ pid: pid_t, of ancestorPID: pid_t, maxDepth: Int = 4) -> Bool {
        var cursor = pid
        for _ in 0..<maxDepth {
            guard let ppid = parentPID(cursor), ppid > 1, ppid != cursor else { return false }
            if ppid == ancestorPID { return true }
            cursor = ppid
        }
        return false
    }

    private func matchesLiveOpen(_ pid: pid_t, commandID: String?) -> Bool {
        guard commandID != nil, let opened = stateLock.withLock({ openedLive }) else { return true }
        guard let hostPID = runningPID(opened.path) else { return false }
        if hostPID == pid {
            guard let current = processIdentity(pid) else { return false }
            // A cold launch may first appear on the command following open.
            return stateLock.withLock {
                guard openedLive?.path == opened.path else { return false }
                if openedLive?.instance == nil { openedLive?.instance = current }
                return openedLive?.instance == current
            }
        }
        // Electron/Chromium helper windows (e.g. `Lark Helper.app` inside
        // `/Applications/Lark.app/Contents/Frameworks/...`) run under a child PID
        // whose bundle lives inside the opened host `.app/Contents/<helper-subdir>/...`.
        // Verify enclosing host bundle path, bounded PPID lineage, and host process identity.
        guard let helperURL = bundleURLForPID(pid),
              let hostURL = Apps.enclosingHostAppURL(for: helperURL),
              Self.canonicalBundlePath(hostURL.path) == Self.canonicalBundlePath(opened.path),
              isDescendant(pid, of: hostPID),
              let hostCurrent = processIdentity(hostPID),
              processIdentity(pid) != nil else {
            return false
        }
        return stateLock.withLock {
            guard openedLive?.path == opened.path else { return false }
            if openedLive?.instance == nil { openedLive?.instance = hostCurrent }
            return openedLive?.instance == hostCurrent
        }
    }

    /// The app a Background `open` launched that was not in the running list
    /// yet (bundle path); nil once found, or after a click names another app.
    private var _launchingPath: String?
    public var launchingPath: String? {
        get { stateLock.withLock { _launchingPath } }
        set { stateLock.withLock { _launchingPath = newValue } }
    }
    /// How long a key line waits for that app to appear. Replaceable in tests.
    public var launchWait: TimeInterval = 2.0

    /// `runningPID(path)`, asked again every 50 ms for up to `launchWait`.
    func waitRunning(_ path: String) -> pid_t? {
        let deadline = Date().addingTimeInterval(launchWait)
        while true {
            if cancelled { return nil }
            if let pid = runningPID(path) { return pid }
            if Date() >= deadline { return nil }
            waitCancelable(ms: 50)
        }
    }

    // MARK: element commands (press #N, type #N "...", focus #N)

    /// Act on an element of an `ax.elements` table. Refuses an element that
    /// is not in the target app (`off_target_element`) and one whose role,
    /// name, frame or dialog changed since the table was sent (`stale_target`).
    /// Dry-run only re-reads it. Otherwise the AX action comes first; when the
    /// element has none, the command falls back to a click or typed keys at
    /// the element (the same path, and checks, as pixel commands).
    /// `axOnly` (the brain's fast safety path): never fall back to a click or
    /// typed keys at the element's centre when AX focus or press fails;
    /// refuse with `ax_focus_failed` instead, so the brain checks the line
    /// the normal way before it is sent again.
    public func executeElement(_ cmd: Command, node: AXNode, expected: ElementSnapshot, mapping: Mapping?,
                               axOnly: Bool = false, visibleOnly: Bool = false, isCurrent: @escaping () -> Bool = { true }) -> ExecOutcome {
        cancelled = false
        let outerCheck = activePreDispatchCheck
        activePreDispatchCheck = { isCurrent() ? outerCheck?() : "stale_target" }
        defer { activePreDispatchCheck = outerCheck }
        _ = takeFileRowSelection()
        injected.begin()
        defer { injected.end() }
        let selection: SelectedAll? = stateLock.withLock {
            defer { _selectedAll = nil }
            return _selectedAll
        }
        func fail(_ why: String, _ detail: String? = nil) -> ExecOutcome {
            ExecOutcome(ok: false, error: why, via: "none", observed: detail.map { ["detail": $0] } ?? [:])
        }
        let pid: pid_t
        if visibleOnly {
            guard axOnly, held.isEmpty, selection == nil, isCurrent(), !node.isSecure else { return fail("stale_target") }
            guard let front = Apps.frontmost else { return fail("stale_target") }
            pid = front.processIdentifier
        } else {
            guard let front = Apps.frontmost else { return fail("no_target_app") }
            pid = front.processIdentifier
        }
        if sharedDisplay != nil || requireSharedDisplay {
            let elementOnShared: Bool
            if let frame = node.frame, Self.isValidBounds(frame) {
                elementOnShared = acceptsSharedDisplayRect(frame)
            } else {
                elementOnShared = acceptsSharedDisplayKey(pid)
            }
            guard elementOnShared else { return fail("off_target_window") }
        }
        guard expected.pid == pid, node.pid == pid else { return fail("off_target_element") }
        if pid == ownPID, !cmd.isShow { return refuseOwnInput([]) }
        if expected.rowID != nil || expected.dialog != nil {
            guard isCurrent(), !cancelled, !node.isSecure else { return fail("stale_target") }
        }
        // A button can keep its name and position while the question changes.
        // Read just the listed dialog, then refresh the control itself.
        var dialogMatches = true
        if let text = expected.dialog, expected.rowID == nil {
            dialogMatches = ElementContext.currentDialogText(from: node.parent) { isCurrent() && !cancelled && $0.pid == pid } == text
        }
        let now = ElementReader.snapshot(node)
        if let why = ElementCheck.changed(expected, now) { return fail("stale_target", why) }
        guard let now else { return fail("stale_target", "element gone") }
        guard isCurrent(), !cancelled else { return fail("stale_target") }
        if !cmd.isShow {
            if case .focusElement = cmd {} else if !now.enabled { return fail("element_disabled") }
            if !held.isEmpty && lastPID != pid {
                releaseAll()
                return fail("target_changed")
            }
        }
        guard dialogMatches else { return fail("stale_target", "dialog changed") }
        // A list can reuse a control in another row. Parent reads can take
        // time, so keep the original control and Stop checks on both sides.
        if let id = expected.rowID {
            let context = ElementContext.currentContext(from: node.parent, readDialog: expected.dialog != nil,
                                                        rowIdentifier: { $0.identifier }) {
                isCurrent() && !cancelled && $0.pid == pid
            }
            guard isCurrent(), !cancelled else { return fail("stale_target") }
            guard context.rowID == id else { return fail("stale_target", "row changed") }
            guard context.dialog == expected.dialog else { return fail("stale_target", "dialog changed") }
            guard ElementReader.snapshot(node) == now, isCurrent(), !cancelled else { return fail("stale_target") }
        }
        if visibleOnly {
            guard VisibleControls.visible(node, expected), isCurrent(), !cancelled else { return fail("stale_target") }
        }
        let center = now.center.map { CGPoint(x: $0.x, y: $0.y) }
        if cmd.isShow {
            // Re-read and checked like any element line; then only shown.
            var out = ExecOutcome(ok: true, via: "overlay", postedAt: clock.now(), observed: node.summary, cursor: center)
            if now.frame.count == 4 { out.area = CGRect(x: now.frame[0], y: now.frame[1], width: now.frame[2], height: now.frame[3]) }
            return out
        }
        lastPID = pid
        let app = AXNode.application(pid: pid)
        let t = clock.now()

        func focus() -> Bool {
            isCurrent() && !cancelled && node.set(kAXFocusedAttribute, kCFBooleanTrue)
        }
        // The pixel path at the element's centre, for elements without the AX action.
        func atCenter(_ c: Command) -> ExecOutcome {
            guard isCurrent(), !cancelled else { return fail("stale_target") }
            if axOnly { return Self.axFocusFailed }
            guard let p = center, let m = mapping, let shot = m.toShot(Double(p.x), Double(p.y)) else {
                return fail("no_frame_mapping")
            }
            switch c {
            case .click: return execute(.click(x: shot.x, y: shot.y, button: .left, count: 1), mapping: m)
            default: return execute(c, mapping: m)
            }
        }

        switch cmd {
        case .pressElement:
            if node.isText {
                if focus() { return ExecOutcome(ok: true, via: "ax-focus", postedAt: t, observed: node.summary, cursor: center) }
            } else if node.actions.contains(kAXPressAction) {
                guard isCurrent(), !cancelled else { return fail("stale_target") }
                guard node.perform(kAXPressAction) else {
                    return ExecOutcome(ok: false, error: "press_unverified", via: "ax-press", postedAt: t,
                                       observed: ["posted": "1"], cursor: center)
                }
                return ExecOutcome(ok: true, via: "ax-press", postedAt: t, observed: node.summary, cursor: center)
            }
            return atCenter(.click(x: 0, y: 0, button: .left, count: 1))
        case .focusElement:
            if focus() { return ExecOutcome(ok: true, via: "ax-focus", postedAt: t, observed: node.summary, cursor: center) }
            return atCenter(.click(x: 0, y: 0, button: .left, count: 1))
        case .typeElement(_, let text):
            if let selection {
                var out = replaceSelection(selection, text: text, pid: pid, requested: node, planned: [])
                if out.ok { out.cursor = center }
                return out
            }
            var out = typeIntoElement(text, pid: pid, mapping: mapping, focus: focus, axOnly: axOnly,
                                      axInsert: { self.axType(text, app: app, planned: [], expected: node) },
                                      clickCenter: { atCenter(.click(x: 0, y: 0, button: .left, count: 1)) })
            if out.ok { out.cursor = center }
            return out
        default:
            return fail("bad_command: not an element command")
        }
    }

    /// `type #N`: focus the field (or click it), insert the text through AX,
    /// else fall back to key events. In drive mode key events go to the
    /// system, that is to the frontmost app, and AX focus does not bring the
    /// target forward, so the fallback runs only while the target is
    /// frontmost: if it is not, the element's centre is clicked (the pixel
    /// path, with its window checks) and the target must then be frontmost,
    /// otherwise nothing is typed (`off_target_element`). Background mode
    /// posts keys to the target's pid, so it needs no such check.
    /// `axOnly`: no click at the centre; a field that refuses AX focus, or a
    /// drive-mode target that is not frontmost, refuses with `ax_focus_failed`.
    static let axFocusFailed = ExecOutcome(ok: false, error: "ax_focus_failed", via: "none",
                                           observed: ["detail": "the field refused AX focus; nothing was clicked or typed"])

    func typeIntoElement(_ text: String, pid: pid_t, mapping: Mapping?, focus: () -> Bool, axOnly: Bool = false,
                         axInsert: () -> ExecOutcome?, clickCenter: () -> ExecOutcome) -> ExecOutcome {
        func refusal() -> ExecOutcome? {
            if let veto = activePreDispatchCheck?() { return ExecOutcome(ok: false, error: veto, via: "none") }
            return cancelled ? ExecOutcome(ok: false, error: "stale_target", via: "none") : nil
        }
        if let refused = refusal() { return refused }
        var clicked = false
        if !focus() {
            if let refused = refusal() { return refused }
            if axOnly { return Self.axFocusFailed }
            let c = clickCenter()
            guard c.ok else { return c }
            clicked = true
        }
        if let refused = refusal() { return refused }
        if let out = axInsert() { return out }
        if mode == .drive && frontmostPID() != pid {
            if !clicked {
                if let refused = refusal() { return refused }
                if axOnly { return Self.axFocusFailed }
                let c = clickCenter()
                guard c.ok else { return c }
            }
            guard waitFrontmost(pid) else {
                return ExecOutcome(ok: false, error: "off_target_element", via: "none",
                                   observed: ["detail": "target app is not frontmost; keys would reach another app"])
            }
        }
        if let refused = refusal() { return refused }
        let prevPreferAX = preferAX
        preferAX = false
        defer { preferAX = prevPreferAX }
        return execute(.type(text: text), mapping: mapping)  // keys to the focused field
    }

    var waitNow: () -> Date = { Date() }
    var waitSleep: (useconds_t) -> Void = { usleep($0) }

    func waitFrontmost(_ pid: pid_t) -> Bool {
        var deadline = waitNow().addingTimeInterval(frontmostWait)
        var extendedForHelper = false
        while true {
            if cancelled { return false }
            if frontmostPID() == pid { return true }
            switch TransientFocusPolicy.classify(bundleID: frontmostBundleID()) {
            case .securityPrompt:
                return false
            case .benignHelper where !extendedForHelper && frontmostWait > 0:
                extendedForHelper = true
                deadline = deadline.addingTimeInterval(min(frontmostWait, 0.25))
            default:
                break
            }
            if !(waitNow() < deadline) { return false }  // `<` only: see #1167
            waitSleep(20_000)
        }
    }

    // MARK: - Stop

    /// Snapshot of held OS inputs cleared atomically in memory so a `CGEventTap`
    /// callback can drain held state synchronously without blocking on `CGEventPost`.
    public struct ReleasePlan: Sendable {
        public let names: [String]
        let events: [OSEvent]
        let keysPID: pid_t?
        let bgPID: pid_t?
    }

    public func takeHeldForRelease() -> ReleasePlan {
        stateLock.withLock {
            _selectedAll = nil
            clickedField = nil
            fileRowSelection = nil
            openedLive = nil
            let names = _held.names
            guard !names.isEmpty else {
                return ReleasePlan(names: [], events: [], keysPID: nil, bgPID: nil)
            }
            // Esc twice, a takeover, a closed connection or a crash: the button
            // goes back to where it went down before it is let go.
            let evs = EventPlanner.releaseAll(&_held, at: _pressedAt.map { (x: Double($0.x), y: Double($0.y)) })
            _pressedAt = nil
            return ReleasePlan(names: names, events: evs, keysPID: _keyPID, bgPID: _lastPID)
        }
    }

    /// A release plan clears the in-memory state before posting. Only successful
    /// keyUp/mouseUp submissions belong in the receipt, in original press order.
    private func postReleaseLocked(_ plan: ReleasePlan) -> [String] {
        guard !plan.names.isEmpty else { return [] }
        var posted = Set<String>()
        for event in plan.events {
            let target: PostTarget
            switch mode {
            case .drive:
                target = Self.isKey(event) ? plan.keysPID.map { .process($0) } ?? .system : .system
            case .background:
                guard let pid = plan.bgPID else { return [] }
                target = .process(pid)
            }
            do {
                try poster.post(event, to: target)
                if event.kind == .keyUp, let key = event.key { posted.insert(key) }
                if event.kind == .mouseUp { posted.insert("mouse_\(event.button.rawValue)") }
            } catch {
                // Keep trying the other held inputs. Do not retry an ambiguous post.
                continue
            }
        }
        return plan.names.filter(posted.contains)
    }

    @discardableResult
    public func postRelease(_ plan: ReleasePlan) -> [String] {
        postLock.withLock { postReleaseLocked(plan) }
    }

    /// Release every held key and button. Returns the names released
    /// (for `computer.input.nack.released`). Thread-safe: serialized against
    /// `postAll` via `postLock` so after `cancel()` no late `keyDown`/`mouseDown`
    /// can be posted after release completes.
    @discardableResult
    public func releaseAll() -> [String] {
        postLock.withLock { postReleaseLocked(takeHeldForRelease()) }
    }
}
