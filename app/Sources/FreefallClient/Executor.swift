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
    /// Replaceable in tests for isolation; wired by `ClientSession` to its own-island check.
    var hitsOwnFloatingWindow: (CGPoint) -> Bool = Executor.defaultHitsOwnFloatingWindow
    /// Resolves the owner PID of the topmost click-receiving window at a Quartz global point
    /// (catches StarDive's non-floating interactive windows such as Settings, PermissionGuide, Update, and NSAlert).
    var clickReceivingWindowOwnerPID: (CGPoint) -> pid_t?

    static func liveClickReceivingWindowOwnerPID(at pt: CGPoint) -> pid_t? {
        let number = NSWindow.windowNumber(at: Displays.toAppKit(pt), belowWindowWithWindowNumber: 0)
        guard number > 0, let id = CGWindowID(exactly: number),
              let info = CGWindowListCopyWindowInfo(.optionIncludingWindow, id) as? [[String: Any]],
              let row = info.first(where: { ($0[kCGWindowNumber as String] as? Int) == number }),
              let owner = (row[kCGWindowOwnerPID as String] as? pid_t)
                  ?? (row[kCGWindowOwnerPID as String] as? Int).map(pid_t.init) else {
            return nil
        }
        return owner
    }

    private func hitsOwnInteractiveWindow(_ pt: CGPoint) -> Bool {
        hitsOwnFloatingWindow(pt) || clickReceivingWindowOwnerPID(pt) == ownPID
    }

    private func driveHitsOwnFloatingWindow(_ cmd: Command, cursor: CGPoint?, mapping: Mapping?) -> Bool {
        switch cmd {
        case .holdMouse:
            let current = pointerLocation()
            return hitsOwnInteractiveWindow(CGPoint(x: current.x, y: current.y))
        case .click, .double, .scroll:
            return cursor.map(hitsOwnInteractiveWindow) == true
        case .drag(_, _, let x2, let y2, let waypoints):
            if let cursor, hitsOwnInteractiveWindow(cursor) { return true }
            if let m = mapping {
                for wp in waypoints {
                    let g = m.toGlobal(Double(wp.x), Double(wp.y))
                    if hitsOwnInteractiveWindow(CGPoint(x: g.x, y: g.y)) { return true }
                }
                let drop = m.toGlobal(Double(x2), Double(y2))
                if hitsOwnInteractiveWindow(CGPoint(x: drop.x, y: drop.y)) { return true }
            }
            return false
        default:
            return false
        }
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

    var screenClickProcess: (CGPoint) -> ProcessIdentity?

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
    // during navigation. Check the focused window and attached sheets instead.
    var quitWindow: (pid_t) -> QuitWindow = { pid in
        let deadline = DispatchTime.now().uptimeNanoseconds + 50_000_000
        let app = AXNode.application(pid: pid)
        guard LocalAXGuard.prepare(app, until: deadline),
              let window = app.node(kAXFocusedWindowAttribute), window.pid == pid else { return .unavailable }
        let attrs = window.attributes([kAXRoleAttribute, kAXSubroleAttribute, kAXModalAttribute, kAXChildrenAttribute],
                                      beforeRead: { LocalAXGuard.prepare(window, until: deadline) })
        guard let role = attrs.string(kAXRoleAttribute), let subrole = attrs.string(kAXSubroleAttribute)
        else { return .unavailable }
        guard role == kAXWindowRole, subrole == kAXStandardWindowSubrole,
              attrs.values[kAXModalAttribute] as? Bool != true else { return .blocked }
        guard let children = attrs.values[kAXChildrenAttribute] as? [AXUIElement] else { return .unavailable }
        for child in children {
            let node = AXNode(child)
            let info = node.attributes([kAXRoleAttribute, kAXSubroleAttribute],
                                       beforeRead: { LocalAXGuard.prepare(node, until: deadline) })
            guard let role = info.string(kAXRoleAttribute) else { return .unavailable }
            if ElementContext.layer(role: role, subrole: info.string(kAXSubroleAttribute) ?? "") != nil {
                return .blocked
            }
        }
        guard DispatchTime.now().uptimeNanoseconds < deadline else { return .unavailable }
        return .standard(.init(pid: pid, element: window.element))
    }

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
                             planned: [OSEvent]) -> ExecOutcome {
        let deadline = clock.now() + quitSettleTimeout
        repeat {
            if hasExited(target) {
                return ExecOutcome(ok: true, via: "pid-events", postedAt: postedAt,
                                   observed: ["quit": "exited"], planned: planned)
            }
        } while clock.now() < deadline && waitCancelable(ms: 40)
        // An application can be waiting for confirmation or unsaved work.
        // Report a delivered, unresolved effect. Never replay or force quit.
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
    /// Activates a non-frontmost process before invoking foreground `drive` native AXPress.
    var activateProcess: (pid_t) -> Bool
    /// Resolves the focused writable AX text field in foreground `drive` mode for native `ax-insert` / `ax-value`.
    var driveFocusedTextField: (pid_t) -> AXTextField?
    /// True when an AX node sits inside a WebKit/Chromium/Electron DOM subtree (`AXWebArea` / `AXDOMClassList`).
    var isWebDOMNode: (AXNode, pid_t) -> Bool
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
        let own = self.ownPID
        self.clickReceivingWindowOwnerPID = isLivePoster
            ? { Self.liveClickReceivingWindowOwnerPID(at: $0) }
            : { _ in nil }
        self.screenClickProcess = isLivePoster
            ? { point in Apps.pidAt(point, excluding: [own]).flatMap { ProcessIdentity.of($0) } }
            : { _ in nil }
        self.readDriveFocusedText = isLivePoster
            ? { pid in Self.defaultReadDriveFocusedText(pid: pid, isSecureInputEnabled: secureCheck) }
            : { _ in nil }
        self.activateProcess = isLivePoster
            ? { Self.defaultActivateProcess($0) }
            : { _ in false }
        self.driveFocusedTextField = isLivePoster
            ? { pid in Self.defaultDriveFocusedTextField(pid: pid, isSecureInputEnabled: secureCheck) }
            : { _ in nil }
        self.isWebDOMNode = isLivePoster
            ? { node, pid in
                Self.isWebDOMTextInput(node, pid: pid, deadline: DispatchTime.now().uptimeNanoseconds &+ 50_000_000)
            }
            : { _, _ in false }
    }

    private static func defaultActivateProcess(_ pid: pid_t) -> Bool {
        guard pid > 0, let app = NSRunningApplication(processIdentifier: pid), !app.isTerminated else {
            return false
        }
        return app.activate()
    }

    private static func defaultDriveFocusedTextField(
        pid: pid_t,
        isSecureInputEnabled: @escaping () -> Bool
    ) -> AXTextField? {
        guard AXPermission.trusted, !isSecureInputEnabled() else { return nil }
        let deadline = DispatchTime.now().uptimeNanoseconds &+ 50_000_000
        let app = AXNode.application(pid: pid)
        guard LocalAXGuard.prepare(app, until: deadline),
              let focused = app.focused,
              focused.pid == pid,
              LocalAXGuard.prepare(focused, until: deadline) else { return nil }
        let meta = focused.attributes(
            [kAXRoleAttribute, kAXSubroleAttribute, kAXEnabledAttribute, kAXNumberOfCharactersAttribute],
            beforeRead: { LocalAXGuard.prepare(focused, until: deadline) }
        )
        let role = meta.string(kAXRoleAttribute) ?? ""
        let subrole = meta.string(kAXSubroleAttribute) ?? ""
        guard AXNode.textRoles.contains(role),
              meta.enabled,
              !AXSearch.isSecure(role: role, subrole: subrole) else { return nil }
        if let count = (meta.values[kAXNumberOfCharactersAttribute] as? NSNumber)?.intValue,
           count > driveTypeMaxAXChars {
            return nil
        }
        // Exclude WebKit / Chromium DOM inputs (AXWebArea descendants / AXDOMClassList):
        // web DOM fields can accept AXSelectedText without firing JS input events or editing state.
        if isWebDOMTextInput(focused, pid: pid, deadline: deadline) {
            return nil
        }
        guard LocalAXGuard.prepare(focused, until: deadline),
              !isSecureInputEnabled(),
              let current = focused.value,
              current.utf16.count <= driveTypeMaxAXChars else { return nil }
        var field = AXTextField(focused)
        let baseRead = field.readValue
        field.readValue = {
            guard !isSecureInputEnabled() else { return nil }
            return baseRead()
        }
        guard field.readRange() != nil else { return nil }
        AXUIElementSetMessagingTimeout(focused.element, 0.1)
        return field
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
            if mode == .drive, let p, hitsOwnInteractiveWindow(p) {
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
        // Drive own-floating-window safety (`CAP-UX-04` / #419): refuse Drive pointer actions
        // landing on StarDive's own floating UI (including a dragged Agent Island) with
        // zero-delivery `off_target_window` rather than letting `IslandPanel.sendEvent` swallow them.
        if mode == .drive, driveHitsOwnFloatingWindow(cmd, cursor: cursor, mapping: mapping) {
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
            if folder == nil,
               case .click(_, _, .left, 1) = cmd,
               preferAX, held.isEmpty,
               (poster is CGEventPoster || hasCustomPixelHit),
               let cursor,
               let axOutcome = tryDriveAXClick(at: cursor, planned: planned, commandID: commandID) {
                return axOutcome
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
                if let axOutcome = tryDriveAXType(text, pid: pid, planned: planned) {
                    return axOutcome
                }
                driveTextSnapshot = readDriveFocusedText(pid)
            } else {
                driveTextSnapshot = nil
            }
            let sentBefore = postedCount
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
                let result = quitReceipt(quitTarget, postedAt: t, since: sentBefore, planned: planned)
                if let secondTap {
                    ClientLogs.log(.input, "quit gesture second=\(secondTap) posted=\(count) exited=\(result.ok)")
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
        var sameTarget: ((PixelHit) -> Bool)? = nil
        var raiseWindow: (() -> Void)? = nil
        var elementRef: AXUIElement? = nil
        /// Strictly content-free structural summary (AX roles & standard AX action names only)
        /// used solely for local `client.log` fallback diagnosis.
        var diagnostic: String? = nil
    }

    /// Pure resolution for `pixelHit`: presses a pressable control at the exact
    /// hit or up to 3 levels above passive `AXStaticText`/`AXImage` or non-pressable
    /// `AXGroup` wrappers (e.g., SwiftUI button templates) whose enclosing bounds
    /// contain `point`. Returns `nil` for plain text, interactive groups, secure
    /// subtrees, windows, or canvas so those fall through to exact coordinate events.
    static func resolvePixelHitChain(
        pid: pid_t,
        point: CGPoint,
        chain: [AXClickCandidate]
    ) -> PixelHit? {
        for (depth, node) in chain.prefix(4).enumerated() {
            if node.pid != pid {
                return depth == 0 ? PixelHit(pid: node.pid, frame: nil, enabled: false, press: nil) : nil
            }
            if node.isSecure {
                return nil
            }
            let pressable = (AXNode.pressRoles.contains(node.role) || node.role == "AXGroup") && node.canPress()
            if AXNode.pressRoles.contains(node.role), pressable {
                let frame = node.frame()
                if depth > 0, frame?.contains(point) != true { return nil }
                return PixelHit(
                    pid: node.pid,
                    frame: frame,
                    enabled: node.enabled(),
                    press: node.press,
                    sameTarget: node.elementRef.map { expected in
                        { other in
                            guard let actual = other.elementRef else { return false }
                            return CFEqual(expected, actual)
                        }
                    },
                    raiseWindow: node.raiseWindow,
                    elementRef: node.elementRef
                )
            }
            if node.role == "AXGroup", node.frame()?.contains(point) == false {
                return nil
            }
            guard Self.isPassivePressWrapper(
                role: node.role,
                isSecure: node.isSecure,
                canPress: pressable,
                isWebDOM: node.isWebDOM
            ) else {
                return nil
            }
        }
        return nil
    }

    private var hasCustomPixelHit = false
    var pixelHit: (pid_t, CGPoint) -> PixelHit? = Executor.livePixelHit {
        didSet { hasCustomPixelHit = true }
    }
    var logger: ClientLogStore = .shared
    /// Test hook for strictly content-free structural AX fallback diagnostics.
    var onAXFallback: ((String) -> Void)?

    private func recordAXFallback(commandID: String?, detail: String) {
        let safeID: String
        if let raw = commandID, !raw.isEmpty, raw.count <= 32,
           raw.allSatisfy({ $0.isASCII && ($0.isLetter || $0.isNumber || $0 == "_" || $0 == "-") }) {
            safeID = raw
        } else {
            safeID = "-"
        }
        let line = "ax_fb cmd=\(safeID) \(detail)"
        onAXFallback?(line)
        if poster is CGEventPoster {
            logger.log(.input, line)
        }
    }

    private static func makeRaiseWindow(_ node: AXNode) -> (() -> Void)? {
        guard let win = node.node(kAXWindowAttribute) else { return nil }
        return {
            AXUIElementSetMessagingTimeout(win.element, 0.05)
            _ = win.perform(kAXRaiseAction)
            _ = win.set(kAXMainAttribute, kCFBooleanTrue)
        }
    }

    private static func livePixelHit(pid: pid_t, point: CGPoint) -> PixelHit? {
        livePixelHit(pid: pid, point: point, onDiagnostic: nil)
    }

    /// Single-slot bounded runner for `AXUIElementCreateSystemWide()` hit-test fallback
    /// when app-scoped `AXUIElementCopyElementAtPosition` returns `kAXErrorNoValue`
    /// (`-25212`). Enforces a 40 ms deadline without mutating `systemWide`'s global timeout.
    private final class BoundedSystemWideHit: @unchecked Sendable {
        private let queue = DispatchQueue(label: "com.starixs.StarDive.ax-pixel-syswide", qos: .userInitiated)
        private let lock = NSLock()
        private var busy = false

        func probe(at point: CGPoint, budgetNanos: UInt64 = 40_000_000) -> (node: AXNode?, error: AXError, timedOut: Bool) {
            lock.lock()
            if busy {
                lock.unlock()
                return (nil, .cannotComplete, true)
            }
            busy = true
            lock.unlock()

            final class Box: @unchecked Sendable {
                var node: AXNode?
                var err: AXError = .cannotComplete
            }
            let box = Box()
            let done = DispatchSemaphore(value: 0)
            let deadline = DispatchTime.now().uptimeNanoseconds &+ budgetNanos
            queue.async { [self] in
                var raw: AXUIElement?
                let err = AXUIElementCopyElementAtPosition(
                    AXNode.systemWide.element,
                    Float(point.x),
                    Float(point.y),
                    &raw
                )
                lock.lock()
                box.err = err
                if err == .success, let el = raw { box.node = AXNode(el) }
                busy = false
                lock.unlock()
                done.signal()
            }
            guard done.wait(timeout: DispatchTime(uptimeNanoseconds: deadline)) == .success else {
                return (nil, .cannotComplete, true)
            }
            lock.lock()
            defer { lock.unlock() }
            return (box.node, box.err, false)
        }
    }

    enum SystemWideHitDisposition: Equatable {
        case useNode
        case ignoreOwnOverlay
        case failClosedOtherPID(pid_t)
        case ignoreUnknown
    }

    static func classifySystemWideHit(sysPID: pid_t, targetPID: pid_t, ownPID: pid_t) -> SystemWideHitDisposition {
        if sysPID == targetPID { return .useNode }
        if sysPID == ownPID { return .ignoreOwnOverlay }
        if sysPID > 0 { return .failClosedOtherPID(sysPID) }
        return .ignoreUnknown
    }

    private static let systemWideHitProbe = BoundedSystemWideHit()

    private static func livePixelHit(
        pid: pid_t,
        point: CGPoint,
        onDiagnostic: ((String) -> Void)?
    ) -> PixelHit? {
        let app = AXNode.application(pid: pid)
        AXUIElementSetMessagingTimeout(app.element, 0.1)
        let initialStart = DispatchTime.now().uptimeNanoseconds
        var rawInitial: AXUIElement?
        let initErr = AXUIElementCopyElementAtPosition(app.element, Float(point.x), Float(point.y), &rawInitial)
        var initial: AXNode? = (initErr == .success && rawInitial != nil) ? AXNode(rawInitial!) : nil
        let initialElapsed = DispatchTime.now().uptimeNanoseconds &- initialStart
        if initial == nil, initialElapsed >= 80_000_000 {
            // Avoid double-stalling a hung process that already exhausted the 100 ms hit-test IPC timeout.
            onDiagnostic?("init_timeout err=\(initErr.rawValue) ms=\(initialElapsed / 1_000_000)")
            return nil
        }
        var sysDiag = ""
        if initial == nil {
            let sys = systemWideHitProbe.probe(at: point)
            if let sysNode = sys.node {
                let sysPID = sysNode.pid
                switch classifySystemWideHit(
                    sysPID: sysPID,
                    targetPID: pid,
                    ownPID: ProcessInfo.processInfo.processIdentifier
                ) {
                case .useNode:
                    AXUIElementSetMessagingTimeout(sysNode.element, 0.1)
                    initial = sysNode
                    sysDiag = " sys=hit"
                case .ignoreOwnOverlay:
                    // Ignore StarDive's own floating UI (e.g. Agent Island in .background mode)
                    // so app-scoped refinement or pid-event fallback can proceed cleanly.
                    sysDiag = " sys=own"
                case .failClosedOtherPID(let otherPID):
                    // Fail closed: another process owns the topmost AX element at `point`;
                    // never walk `pid`'s windows behind it.
                    onDiagnostic?("init_err=\(initErr.rawValue) sys=pid_diff")
                    return PixelHit(pid: otherPID, frame: nil, enabled: false, press: nil, diagnostic: "sys_pid_diff")
                case .ignoreUnknown:
                    sysDiag = " sys=pid_zero"
                }
            } else {
                sysDiag = sys.timedOut ? " sys=timeout" : " sys_err=\(sys.error.rawValue)"
            }
        }
        if let initial, initial.pid != pid {
            onDiagnostic?("init_pid_mismatch\(sysDiag)")
            return PixelHit(pid: initial.pid, frame: nil, enabled: false, press: nil, diagnostic: "init_pid_mismatch\(sysDiag)")
        }
        var refineDiag: String?
        guard let hit = app.refinedHit(at: point, initial: initial, onDiagnostic: { refineDiag = $0 }) else {
            onDiagnostic?("init_err=\(initErr.rawValue)\(sysDiag) \(refineDiag ?? "refine_nil")")
            return nil
        }
        let owner = hit.pid
        guard owner == pid else {
            onDiagnostic?("hit_pid_mismatch")
            return PixelHit(pid: owner, frame: nil, enabled: false, press: nil, diagnostic: "hit_pid_mismatch")
        }
        AXUIElementSetMessagingTimeout(hit.element, 0.1)
        let attrs = hit.attributes([
            kAXRoleAttribute, kAXSubroleAttribute, kAXPositionAttribute, kAXSizeAttribute, kAXEnabledAttribute,
        ])
        guard let role = attrs.string(kAXRoleAttribute) else {
            onDiagnostic?("hit_role_nil init_err=\(initErr.rawValue)")
            return nil
        }
        let hitSubrole = attrs.string(kAXSubroleAttribute) ?? ""
        let hitSecure = AXSearch.isSecure(role: role, subrole: hitSubrole)
        if AXNode.textRoles.contains(role), !hitSecure, let window = hit.node(kAXWindowAttribute) {
            onDiagnostic?("text_role role=\(AXNode.sanitizedDiagnosticToken(role))")
            return PixelHit(pid: owner, frame: attrs.frame, enabled: attrs.enabled, insert: { executor, text in
                guard !executor.cancelled, hit.pid == owner, !hit.isSecure, hit.enabled,
                      hit.frame?.contains(point) == true, let current = hit.node(kAXWindowAttribute),
                      CFEqual(current.element, window.element),
                      let atPoint = app.element(at: point), CFEqual(atPoint.element, hit.element) else { return nil }
                return executor.axType(text, app: app, planned: [], expected: hit, bound: true)
            }, press: nil, elementRef: hit.element, diagnostic: "text_role:\(AXNode.sanitizedDiagnosticToken(role))")
        }
        let hitActions = hit.actions
        let hitCanPress = (AXNode.pressRoles.contains(role) || role == "AXGroup")
            && hitActions.contains(kAXPressAction)
        let hitIsWebDOM = role == "AXGroup" && hit.attr("AXDOMClassList") != nil
        func hopSummary(role: String, subrole: String, frame: CGRect?, enabled: Bool, actions: [String], dom: Bool, pidMatch: Bool) -> String {
            let sr = subrole.isEmpty ? "" : "/\(AXNode.sanitizedDiagnosticToken(subrole))"
            let inFlag = frame.map { $0.contains(point) ? "1" : "0" } ?? "-"
            let acts = AXNode.sanitizedAXActionNames(actions)
            let pFlag = pidMatch ? "" : ",pid=0"
            let dFlag = dom ? ",dom=1" : ""
            return "\(AXNode.sanitizedDiagnosticToken(role))\(sr)[en=\(enabled ? 1 : 0),in=\(inFlag),acts=\(acts)\(dFlag)\(pFlag)]"
        }
        var chainDiag: [String] = [
            hopSummary(role: role, subrole: hitSubrole, frame: attrs.frame, enabled: attrs.enabled, actions: hitActions, dom: hitIsWebDOM, pidMatch: true)
        ]
        var chain: [AXClickCandidate] = [
            AXClickCandidate(
                pid: owner,
                role: role,
                isSecure: hitSecure,
                isWebDOM: hitIsWebDOM,
                frame: { attrs.frame },
                enabled: { attrs.enabled },
                canPress: { hitCanPress },
                summary: { [:] },
                press: { AXUIElementPerformAction(hit.element, kAXPressAction as CFString) },
                elementRef: hit.element,
                raiseWindow: makeRaiseWindow(hit)
            )
        ]
        if Executor.isPassivePressWrapper(role: role, isSecure: hitSecure, canPress: hitCanPress, isWebDOM: hitIsWebDOM) {
            var parent = hit.parent
            for _ in 0..<3 {
                guard let n = parent else { break }
                AXUIElementSetMessagingTimeout(n.element, 0.1)
                let pAttrs = n.attributes([
                    kAXRoleAttribute, kAXSubroleAttribute, kAXPositionAttribute, kAXSizeAttribute, kAXEnabledAttribute,
                ])
                guard let pRole = pAttrs.string(kAXRoleAttribute) else {
                    chainDiag.append("parent_role_nil")
                    break
                }
                let pSubrole = pAttrs.string(kAXSubroleAttribute) ?? ""
                let pSecure = AXSearch.isSecure(role: pRole, subrole: pSubrole)
                let pActions = n.actions
                let pCanPress = (AXNode.pressRoles.contains(pRole) || pRole == "AXGroup")
                    && pActions.contains(kAXPressAction)
                let pIsWebDOM = pRole == "AXGroup" && n.attr("AXDOMClassList") != nil
                chainDiag.append(
                    hopSummary(role: pRole, subrole: pSubrole, frame: pAttrs.frame, enabled: pAttrs.enabled, actions: pActions, dom: pIsWebDOM, pidMatch: n.pid == pid)
                )
                chain.append(AXClickCandidate(
                    pid: n.pid,
                    role: pRole,
                    isSecure: pSecure,
                    isWebDOM: pIsWebDOM,
                    frame: { pAttrs.frame },
                    enabled: { pAttrs.enabled },
                    canPress: { pCanPress },
                    summary: { [:] },
                    press: { AXUIElementPerformAction(n.element, kAXPressAction as CFString) },
                    elementRef: n.element,
                    raiseWindow: makeRaiseWindow(n)
                ))
                guard Executor.isPassivePressWrapper(
                    role: pRole,
                    isSecure: pSecure,
                    canPress: pCanPress,
                    isWebDOM: pIsWebDOM
                ) else { break }
                parent = n.parent
            }
        }
        let summary = "init_err=\(initErr.rawValue)\(sysDiag) chain=\(chainDiag.joined(separator: ">"))"
        guard var resolved = Executor.resolvePixelHitChain(pid: pid, point: point, chain: chain) else {
            onDiagnostic?("chain_nil \(summary)")
            return nil
        }
        resolved.diagnostic = summary
        return resolved
    }

    private static func pixelHitsMatch(_ before: PixelHit, _ after: PixelHit) -> Bool {
        if let custom = before.sameTarget {
            return custom(after)
        }
        if let a = before.elementRef, let b = after.elementRef {
            return CFEqual(a, b)
        }
        return before.pid == after.pid && before.frame == after.frame
    }

    private func resolveDrivePixelHit(pid: pid_t, cursor: CGPoint, onDiagnostic: ((String) -> Void)?) -> PixelHit? {
        if hasCustomPixelHit {
            return pixelHit(pid, cursor)
        }
        return Self.livePixelHit(pid: pid, point: cursor, onDiagnostic: onDiagnostic)
    }

    private func tryDriveAXClick(at cursor: CGPoint, planned: [OSEvent], commandID: String?) -> ExecOutcome? {
        guard let target = clickProcess(at: cursor) else {
            recordAXFallback(commandID: commandID, detail: "no_pid trusted=\(AXPermission.trusted ? 1 : 0)")
            return nil
        }
        let isFront = frontmostPID() == target.pid ? 1 : 0
        var liveDiag: String?
        guard var hit = resolveDrivePixelHit(pid: target.pid, cursor: cursor, onDiagnostic: { liveDiag = $0 }) else {
            recordAXFallback(commandID: commandID, detail: "front=\(isFront) \(liveDiag ?? "pixel_hit_nil")")
            return nil
        }
        guard hit.pid == target.pid,
              hit.enabled,
              hit.frame?.contains(cursor) == true,
              hit.press != nil else {
            // R-ERR-05: foreground Drive coordinate clicks never refuse disabled,
            // non-pressable, or missing AX controls; fall back to physical mouse.
            let reason = hit.pid != target.pid ? "pid_mismatch"
                : !hit.enabled ? "disabled"
                : hit.frame?.contains(cursor) != true ? "frame_miss(has=\(hit.frame != nil ? 1 : 0))"
                : "no_press"
            recordAXFallback(commandID: commandID, detail: "\(reason) \(hit.diagnostic ?? liveDiag ?? "-")")
            return nil
        }
        if let veto = activePreDispatchCheck?() {
            return ExecOutcome(ok: false, error: veto, via: "none", planned: planned, cursor: cursor)
        }
        if cancelled {
            return ExecOutcome(ok: false, error: "stale_context", via: "none", planned: planned, cursor: cursor)
        }
        if !targetAlive(target) {
            return ExecOutcome(ok: false, error: "stale_target", via: "none", planned: planned, cursor: cursor)
        }
        if frontmostPID() != target.pid {
            let activated = activateProcess(target.pid)
            if cancelled {
                return ExecOutcome(ok: false, error: "stale_context", via: "none", planned: planned, cursor: cursor)
            }
            if let veto = activePreDispatchCheck?() {
                return ExecOutcome(ok: false, error: veto, via: "none", planned: planned, cursor: cursor)
            }
            if !targetAlive(target)
                || TransientFocusPolicy.classify(bundleID: frontmostBundleID()) == .securityPrompt
                || clickProcess(at: cursor) != target {
                return ExecOutcome(ok: false, error: "stale_target", via: "none", planned: planned, cursor: cursor)
            }
            if !activated {
                guard let unactivated = resolveDrivePixelHit(pid: target.pid, cursor: cursor, onDiagnostic: nil),
                      Self.pixelHitsMatch(hit, unactivated) else {
                    return ExecOutcome(ok: false, error: "stale_target", via: "none", planned: planned, cursor: cursor)
                }
                recordAXFallback(commandID: commandID, detail: "activate_false \(hit.diagnostic ?? "-")")
                return nil
            }
            hit.raiseWindow?()
            let becameFront = waitFrontmost(target.pid, timeout: min(frontmostWait, 0.35))
            if cancelled {
                return ExecOutcome(ok: false, error: "stale_context", via: "none", planned: planned, cursor: cursor)
            }
            if let veto = activePreDispatchCheck?() {
                return ExecOutcome(ok: false, error: veto, via: "none", planned: planned, cursor: cursor)
            }
            if !targetAlive(target)
                || TransientFocusPolicy.classify(bundleID: frontmostBundleID()) == .securityPrompt
                || clickProcess(at: cursor) != target {
                return ExecOutcome(ok: false, error: "stale_target", via: "none", planned: planned, cursor: cursor)
            }
            guard let refreshed = resolveDrivePixelHit(pid: target.pid, cursor: cursor, onDiagnostic: nil),
                  refreshed.pid == target.pid,
                  refreshed.enabled,
                  refreshed.frame?.contains(cursor) == true,
                  refreshed.press != nil,
                  Self.pixelHitsMatch(hit, refreshed) else {
                return ExecOutcome(ok: false, error: "stale_target", via: "none", planned: planned, cursor: cursor)
            }
            if !becameFront {
                recordAXFallback(commandID: commandID, detail: "not_front \(refreshed.diagnostic ?? "-")")
                return nil
            }
            hit = refreshed
        }
        guard let press = hit.press else {
            recordAXFallback(commandID: commandID, detail: "no_press_after_front \(hit.diagnostic ?? "-")")
            return nil
        }
        if let veto = activePreDispatchCheck?() {
            return ExecOutcome(ok: false, error: veto, via: "none", planned: planned, cursor: cursor)
        }
        if cancelled {
            return ExecOutcome(ok: false, error: "stale_context", via: "none", planned: planned, cursor: cursor)
        }
        if !targetAlive(target) {
            return ExecOutcome(ok: false, error: "stale_target", via: "none", planned: planned, cursor: cursor)
        }
        let t = clock.now()
        let result = press()
        if result == .actionUnsupported || result == .notImplemented {
            recordAXFallback(commandID: commandID, detail: "press_err=\(result.rawValue) \(hit.diagnostic ?? "-")")
            return nil
        }
        if result != .success {
            return ExecOutcome(ok: false, error: "press_unverified", via: "ax-press", postedAt: t,
                               observed: ["posted": "1"], planned: planned, cursor: cursor)
        }
        lastPID = target.pid
        launchingPath = nil
        var observed: [String: String] = [:]
        if commandID != nil {
            let down = planned.first(where: { $0.kind == .mouseDown })
            let sx = down?.x ?? Double(cursor.x)
            let sy = down?.y ?? Double(cursor.y)
            observed["screen_x"] = String(sx)
            observed["screen_y"] = String(sy)
        }
        return ExecOutcome(ok: true, via: "ax-press", postedAt: t, observed: observed,
                           planned: planned, cursor: cursor)
    }

    private func tryDriveAXType(_ text: String, pid: pid_t, planned: [OSEvent]) -> ExecOutcome? {
        guard !isSecureInputEnabled(),
              !text.contains(where: { $0 == "\n" || $0 == "\r" || $0 == "\t" }),
              let field = driveFocusedTextField(pid),
              !field.isSecure,
              field.readRange() != nil,
              field.readValue() != nil else {
            return nil
        }
        return axType(text, field: field, planned: planned, bound: true,
                      contentFreeObserved: true, allowZeroChangeFallback: true)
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
    private func backgroundTargetMetadata(for pid: pid_t) -> [String: String] {
        guard let running = NSRunningApplication(processIdentifier: pid) else { return [:] }
        var meta: [String: String] = [:]
        if let bundle = running.bundleIdentifier, !bundle.isEmpty {
            meta["target_bundle"] = bundle
        }
        if let name = running.localizedName, !name.isEmpty {
            meta["target_app"] = name
        }
        return meta
    }

    /// Passive leaf content inside a button/link/menu item whose hit may safely
    /// resolve to its enclosing pressable control when its bounds match `cursor`.
    static let passiveLeafRoles: Set<String> = ["AXStaticText", "AXImage"]

    /// True when a hit node is passive content (`AXStaticText`/`AXImage`) or a
    /// non-pressable native `AXGroup` layout wrapper (as emitted by SwiftUI
    /// button templates) that may walk up to an enclosing pressable control.
    /// Excludes Web DOM `AXGroup`s (`AXDOMClassList != nil`) so nested web
    /// widgets (`onclick="stopPropagation()"`) never hijack an outer card.
    static func isPassivePressWrapper(
        role: String,
        isSecure: Bool = false,
        canPress: Bool = false,
        isWebDOM: Bool = false
    ) -> Bool {
        guard !isSecure else { return false }
        if passiveLeafRoles.contains(role) { return true }
        return role == "AXGroup" && !canPress && !isWebDOM
    }

    struct AXClickCandidate {
        let pid: pid_t
        let role: String
        var isSecure: Bool = false
        var isWebDOM: Bool = false
        let frame: () -> CGRect?
        let enabled: () -> Bool
        let canPress: () -> Bool
        let summary: () -> [String: String]
        let press: () -> AXError
        var elementRef: AXUIElement? = nil
        var raiseWindow: (() -> Void)? = nil
    }

    /// Press a button-like element only when the hit itself (or an enclosing
    /// pressable control up to 3 hops above passive native text/image/group
    /// wrappers) contains `cursor`. Never replace a coordinate click with
    /// `AXFocus` on a text field or walk past Web DOM groups, interactive
    /// groups, secure nodes, or windows.
    func axClick(_ hit: AXNode, planned: [OSEvent], cursor: CGPoint) -> ExecOutcome? {
        var chain: [AXClickCandidate] = []
        var node: AXNode? = hit
        for _ in 0..<4 {
            guard let n = node else { break }
            AXUIElementSetMessagingTimeout(n.element, 0.1)
            let pid = n.pid
            if pid == ownPID { return refuseOwnInput(planned, cursor: cursor) }
            let role = n.role
            let secure = n.isSecure
            let pressable = (AXNode.pressRoles.contains(role) || role == "AXGroup")
                && n.actions.contains(kAXPressAction)
            let isWebDOM = role == "AXGroup" && n.attr("AXDOMClassList") != nil
            chain.append(AXClickCandidate(
                pid: pid,
                role: role,
                isSecure: secure,
                isWebDOM: isWebDOM,
                frame: { n.frame },
                enabled: { n.enabled },
                canPress: { pressable },
                summary: { n.summary },
                press: { AXUIElementPerformAction(n.element, kAXPressAction as CFString) }
            ))
            guard Self.isPassivePressWrapper(
                role: role,
                isSecure: secure,
                canPress: pressable,
                isWebDOM: isWebDOM
            ) else { break }
            node = n.parent
        }
        return resolveAXClick(chain, planned: planned, cursor: cursor)
    }

    func resolveAXClick(_ chain: [AXClickCandidate], planned: [OSEvent], cursor: CGPoint) -> ExecOutcome? {
        for n in chain.prefix(4) {
            if n.pid == ownPID { return refuseOwnInput(planned, cursor: cursor) }
            guard n.pid == lastPID, !cancelled else {
                return ExecOutcome(ok: false, error: "stale_target", via: "none", planned: planned, cursor: cursor)
            }
            if n.isSecure { return nil }
            let pressable = (AXNode.pressRoles.contains(n.role) || n.role == "AXGroup") && n.canPress()
            if AXNode.pressRoles.contains(n.role), pressable {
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
            if n.role == "AXGroup", n.frame()?.contains(cursor) == false { break }
            guard Self.isPassivePressWrapper(
                role: n.role,
                isSecure: n.isSecure,
                canPress: pressable,
                isWebDOM: n.isWebDOM
            ) else { break }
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

    func waitForAXValue(
        _ field: AXTextField,
        abortOnSecureInput: Bool = false,
        matching accept: (String) -> Bool
    ) -> String? {
        let stepUs: useconds_t = 10_000  // 10 ms
        let maxPolls = max(0, Int((axTypeSettleTimeout * 1000 / 10).rounded()))
        for attempt in 0...maxPolls {
            if cancelled || (abortOnSecureInput && isSecureInputEnabled()) { return nil }
            if let after = field.readValue(), accept(after) { return after }
            if attempt < maxPolls { axTypeSleep(stepUs) }
        }
        return nil
    }

    /// Insert text into the focused text element of the app.
    func axType(
        _ text: String,
        app: AXNode,
        planned: [OSEvent],
        expected: AXNode? = nil,
        bound: Bool = false,
        contentFreeObserved: Bool = false,
        allowZeroChangeFallback: Bool = false
    ) -> ExecOutcome? {
        let focus = app.focused
        if let expected, focus.map({ CFEqual($0.element, expected.element) }) != true {
            return ExecOutcome(ok: false, error: "focus_unverified", via: "none")
        }
        guard let node = focus else { return nil }
        guard node.pid == app.pid else { return ExecOutcome(ok: false, error: "stale_target", via: "none") }
        guard node.isText else { return nil }
        guard node.enabled else { return ExecOutcome(ok: false, error: "element_disabled", via: "none") }
        return axType(text, field: AXTextField(node), planned: planned, bound: bound,
                      contentFreeObserved: contentFreeObserved,
                      allowZeroChangeFallback: allowZeroChangeFallback)
    }

    func axType(
        _ text: String,
        field: AXTextField,
        planned: [OSEvent],
        bound: Bool = false,
        contentFreeObserved: Bool = false,
        allowZeroChangeFallback: Bool = false
    ) -> ExecOutcome? {
        guard !text.isEmpty else { return nil }
        let original = field.isSecure ? nil : field.readValue()
        let initialRange = field.isSecure ? nil : field.readRange()
        let attribute: String
        let value: String
        var expected: String?
        if field.isSettable(kAXSelectedTextAttribute) {
            attribute = kAXSelectedTextAttribute
            value = text
            if bound, let original {
                // AX ranges use UTF-16 offsets. A substring that was already
                // elsewhere in the draft cannot prove this particular edit.
                if let range = initialRange {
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
            if let range = initialRange {
                if range.length != 0 || range.location != original.utf16.count {
                    return nil
                }
            } else if contentFreeObserved {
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
        if !field.set(attribute, value) {
            if allowZeroChangeFallback, let original, field.readValue() == original {
                return nil
            }
            return unverified
        }
        if let original, let expected {
            let before = Self.normalizeAXText(original)
            let edit = Self.normalizeAXText(expected)
            let hadSelection = (initialRange?.length ?? 0) > 0
            let matched = waitForAXValue(field, abortOnSecureInput: contentFreeObserved) { after in
                let result = Self.normalizeAXText(after)
                if result != before {
                    return result == edit || ((before.isEmpty || before == "\n") && result == edit + "\n")
                }
                // Replacing a non-empty selection with identical text leaves value equal while collapsing selection.
                return hadSelection && result == edit && (field.readRange()?.length ?? 1) == 0
            }
            guard matched != nil else { return unverified }
            return ExecOutcome(ok: true, via: via, postedAt: t,
                               observed: ["ax_result": "insertion_verified"], planned: planned)
        }
        if field.isSecure {
            return ExecOutcome(ok: true, via: via, postedAt: t,
                               observed: contentFreeObserved ? [:] : field.summary(), planned: planned)
        }
        // Without the original value, a match could be text that was already there.
        guard let original,
              let after = waitForAXInsert(text, before: original, field: field, requireCountIncrease: append)
        else { return unverified }
        if contentFreeObserved {
            return ExecOutcome(ok: true, via: via, postedAt: t,
                               observed: ["ax_result": "insertion_verified"], planned: planned)
        }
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
            if let pid = runningPID(path), let app = NSRunningApplication(processIdentifier: pid), app.bundleURL?.path == path {
                observed["opened_app"] = app.localizedName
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
        let url = URL(fileURLWithPath: path).standardizedFileURL
        return NSWorkspace.shared.runningApplications.first { $0.bundleURL?.standardizedFileURL == url }?.processIdentifier
    }

    var processIdentity: (pid_t) -> ProcessIdentity? = ProcessIdentity.of
    private var openedLive: (path: String, instance: ProcessIdentity?)?

    private func matchesLiveOpen(_ pid: pid_t, commandID: String?) -> Bool {
        guard commandID != nil, let opened = stateLock.withLock({ openedLive }) else { return true }
        guard runningPID(opened.path) == pid, let current = processIdentity(pid) else { return false }
        // A cold launch may first appear on the command following open.
        return stateLock.withLock {
            guard openedLive?.path == opened.path else { return false }
            if openedLive?.instance == nil { openedLive?.instance = current }
            return openedLive?.instance == current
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
        let outerCheck = activePreDispatchCheck
        let elementCheck: () -> String? = { isCurrent() ? outerCheck?() : "stale_target" }
        if let veto = elementCheck() {
            return ExecOutcome(ok: false, error: veto, via: "none")
        }
        cancelled = false
        activePreDispatchCheck = elementCheck
        defer { activePreDispatchCheck = outerCheck }
        if !CFEqual(node.element, AXNode.systemWide.element) {
            AXUIElementSetMessagingTimeout(node.element, 0.25)
        }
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
        let resolvedFrontPID = hasCustomFrontmostPID ? frontmostPID() : Apps.frontmost?.processIdentifier
        if visibleOnly {
            guard held.isEmpty, selection == nil, isCurrent(), !node.isSecure else { return fail("stale_target") }
            guard let frontPID = resolvedFrontPID else { return fail("stale_target") }
            pid = frontPID
        } else {
            guard let frontPID = resolvedFrontPID else { return fail("no_target_app") }
            pid = frontPID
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
        let contentFree = mode == .drive || visibleOnly
        let elementObserved: () -> [String: String] = {
            contentFree ? ["role": now.role] : node.summary
        }
        if cmd.isShow {
            // Re-read and checked like any element line; then only shown.
            var out = ExecOutcome(ok: true, via: "overlay", postedAt: clock.now(), observed: elementObserved(), cursor: center)
            if now.frame.count == 4 { out.area = CGRect(x: now.frame[0], y: now.frame[1], width: now.frame[2], height: now.frame[3]) }
            return out
        }
        lastPID = pid
        let app = AXNode.application(pid: pid)
        AXUIElementSetMessagingTimeout(app.element, 0.25)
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
                if focus() { return ExecOutcome(ok: true, via: "ax-focus", postedAt: t, observed: elementObserved(), cursor: center) }
            } else if node.actions.contains(kAXPressAction) {
                guard isCurrent(), !cancelled else { return fail("stale_target") }
                guard node.perform(kAXPressAction) else {
                    return ExecOutcome(ok: false, error: "press_unverified", via: "ax-press", postedAt: t,
                                       observed: ["posted": "1"], cursor: center)
                }
                return ExecOutcome(ok: true, via: "ax-press", postedAt: t, observed: elementObserved(), cursor: center)
            }
            return atCenter(.click(x: 0, y: 0, button: .left, count: 1))
        case .focusElement:
            if focus() { return ExecOutcome(ok: true, via: "ax-focus", postedAt: t, observed: elementObserved(), cursor: center) }
            return atCenter(.click(x: 0, y: 0, button: .left, count: 1))
        case .typeElement(_, let text):
            guard !isSecureInputEnabled() else {
                return ExecOutcome(ok: false, error: "stale_target", via: "none",
                                   observed: ["reason": "secure_input_active"])
            }
            if let selection {
                var out = replaceSelection(selection, text: text, pid: pid, requested: node, planned: [])
                if out.ok { out.cursor = center }
                return out
            }
            let allowZeroChange = mode == .drive || !axOnly
            var out = typeIntoElement(text, pid: pid, mapping: mapping, focus: focus, axOnly: axOnly,
                                      axInsert: {
                                          guard self.shouldAllowElementAXInsert(
                                              text: text,
                                              axOnly: axOnly,
                                              isWebDOM: self.mode == .drive && self.isWebDOMNode(node, pid)
                                          ) else {
                                              return nil
                                          }
                                          return self.axType(text, app: app, planned: [], expected: node,
                                                             bound: contentFree,
                                                             contentFreeObserved: contentFree,
                                                             allowZeroChangeFallback: allowZeroChange)
                                      },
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
    static func isWebDOMRoleChain(hasDOMClassList: Bool, ancestorRoles: [String]) -> Bool {
        if hasDOMClassList { return true }
        for role in ancestorRoles.prefix(12) {
            if role == "AXWebArea" { return true }
            if role == "AXWindow" || role == "AXApplication" { return false }
        }
        return false
    }

    static func isWebDOMTextInput(_ node: AXNode, pid: pid_t, deadline: UInt64) -> Bool {
        if LocalAXGuard.prepare(node, until: deadline), node.attr("AXDOMClassList") != nil {
            return true
        }
        var roles: [String] = []
        var ancestor = node.parent
        for _ in 0..<12 {
            guard let cur = ancestor else { break }
            guard cur.pid == pid, LocalAXGuard.prepare(cur, until: deadline) else { return true }
            let aRole = cur.role
            roles.append(aRole)
            if aRole == "AXWebArea" || aRole == "AXWindow" || aRole == "AXApplication" { break }
            ancestor = cur.parent
        }
        return isWebDOMRoleChain(hasDOMClassList: false, ancestorRoles: roles)
    }

    func shouldAllowElementAXInsert(text: String, axOnly: Bool, isWebDOM: Bool) -> Bool {
        if (mode == .drive || !axOnly), text.contains(where: { $0 == "\n" || $0 == "\r" || $0 == "\t" }) {
            return false
        }
        if mode == .drive && isWebDOM {
            return false
        }
        return true
    }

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

    func waitFrontmost(_ pid: pid_t, timeout: Double? = nil) -> Bool {
        let limit = timeout ?? frontmostWait
        var deadline = waitNow().addingTimeInterval(limit)
        var extendedForHelper = false
        while true {
            if cancelled { return false }
            if frontmostPID() == pid { return true }
            switch TransientFocusPolicy.classify(bundleID: frontmostBundleID()) {
            case .securityPrompt:
                return false
            case .benignHelper where !extendedForHelper && limit > 0:
                extendedForHelper = true
                deadline = deadline.addingTimeInterval(min(limit, 0.25))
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
