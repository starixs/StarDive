import AVFoundation
import AppKit
import FreefallCore

extension AXNode: ContextNode {}

/// Answers `ax.query`: the actionable elements of the target app (or, only
/// in a session without a target, the frontmost app) with their frames in
/// screenshot pixels. The brain matches spoken targets ("the search field",
/// "the second result") against these before it pays for a grounding model.
public enum AXSearch {
    static let roles: Set<String> = AXNode.textRoles.union(AXNode.pressRoles).union([
        "AXStaticText", "AXCell", "AXRow", "AXImage", "AXLink", "AXDisclosureTriangle",
    ])

    /// The app AX may read. With a target set, only that target: the process
    /// instance the capture is bound to (pid plus start time) when there is
    /// one, else the target by name, bundle id or pid; nil when it is not
    /// running. Never another app then, not even the frontmost one. Only a
    /// session without a target falls back to the frontmost app.
    public static func app(target: String?, bound: ProcessIdentity? = nil) -> NSRunningApplication? {
        if let t = target {
            if let b = bound {
                guard ProcessIdentity.stillBound(b, current: ProcessIdentity.of(b.pid)) else { return nil }
                return NSRunningApplication(processIdentifier: b.pid)
            }
            if let pid = Int32(t) { return NSRunningApplication(processIdentifier: pid) }
            return Apps.find(t)
        }
        let own = ProcessInfo.processInfo.processIdentifier
        if let f = Apps.frontmost, f.processIdentifier != own { return f }
        return nil
    }

    /// Password fields (NSSecureTextField reports role AXTextField with
    /// subrole AXSecureTextField) are never listed, so their values never leave.
    public static func isSecure(role: String, subrole: String) -> Bool {
        ElementContext.isSecure(role: role, subrole: subrole)
    }

    /// The role the brain sees. A search field is a text field with subrole
    /// AXSearchField and is reported as AXSearchField: the safety gate lets
    /// Return there search without asking, and never trusts a field's label
    /// for that ("Email address" is a form field).
    public static func reportedRole(role: String, subrole: String) -> String {
        if role == "AXTextField" && subrole == "AXSearchField" { return "AXSearchField" }
        if role == "AXCheckBox" && subrole == "AXSwitch" { return "AXSwitch" }
        return role
    }

    public static func elements(of a: NSRunningApplication?, mapping: Mapping?, limit: Int = 300, maxNodes: Int = 4000) -> (String?, [AXElementInfo]) {
        let (name, found) = collect(of: a, mapping: mapping, limit: limit, maxNodes: maxNodes)
        return (name, found.map(\.1))
    }

    /// The walk behind `elements` and the element table (`ElementReader`):
    /// each listed element with its AX handle.
    static func collect(of a: NSRunningApplication?, mapping: Mapping?, limit: Int, maxNodes: Int,
                        trackRows: Bool = false, deadline: TimeInterval? = nil,
                        allowedRoles: Set<String>? = nil,
                        now: () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }) -> (String?, [(AXNode, AXElementInfo, String?)]) {
        guard let a, let m = mapping else { return (nil, []) }
        let root = AXNode.application(pid: a.processIdentifier)
        let bounded = deadline != nil
        func timed<T>(_ node: AXNode, _ body: () -> T) -> T {
            guard let deadline else { return body() }
            let timeout = Float(min(0.05, max(0.005, deadline - now())))
            return node.withMessagingTimeout(timeout, body)
        }
        func inheritedContext(_ node: AXNode) -> (dialog: String, row: String?) {
            var row: String?
            if let deadline, now() >= deadline { return ("", nil) }
            if !bounded {
                let dialog = ElementContext.inheritedDialogText(node) { parent in
                    if trackRows, row == nil, parent.pid == a.processIdentifier {
                        row = parent.identifier.nilIfEmpty
                    }
                }
                return (dialog, row)
            }
            var dialog = ""
            var p = timed(node) { node.parent }
            for _ in 0..<32 {
                if let deadline, now() >= deadline { break }
                guard let cur = p else { break }
                let attrs = timed(cur) { cur.attributes([kAXRoleAttribute, kAXSubroleAttribute, kAXTitleAttribute, kAXDescriptionAttribute, kAXIdentifierAttribute]) }
                let role = attrs.string(kAXRoleAttribute) ?? ""
                let subrole = attrs.string(kAXSubroleAttribute) ?? ""
                if isSecure(role: role, subrole: subrole) { break }
                if trackRows, row == nil, role == "AXRow", timed(cur, { cur.pid == a.processIdentifier }) {
                    row = attrs.string(kAXIdentifierAttribute)?.nilIfEmpty
                }
                if dialog.isEmpty {
                    let title = attrs.string(kAXTitleAttribute) ?? ""
                    let own = title.isEmpty ? (attrs.string(kAXDescriptionAttribute) ?? "") : title
                    if ElementContext.isDialog(role: role, subrole: subrole, title: own) {
                        let kids = timed(cur) { cur.children }
                        dialog = dialogText(
                            roots: kids,
                            title: own,
                            deadline: deadline,
                            now: now,
                            read: { n, names in timed(n) { n.attributes(names) } },
                            children: { n in
                                if let deadline, now() >= deadline { return [] }
                                return timed(n) { n.children }
                            }
                        )
                    }
                }
                if (!trackRows || row != nil) && !dialog.isEmpty { break }
                if role == "AXWindow" || role == "AXApplication" { break }
                p = timed(cur) { cur.parent }
            }
            return (dialog, row)
        }
        let sharedArea = CGRect(x: m.display.x, y: m.display.y, width: m.display.widthPt, height: m.display.heightPt)
        var windows = timed(root) { root.allWindows }.filter { win in
            if let deadline, now() >= deadline { return false }
            guard let f = timed(win, { win.frame }), !f.isEmpty, !f.isNull, !f.isInfinite else { return true }
            return f.intersects(sharedArea)
        }
        // Keep `orderedWindows` strictly front-to-back (focused -> main -> remaining)
        // for `transientRoots`, then pass `roots` reversed to LIFO `collect` so
        // focused-window sheets/dialogs and the focused window pop first.
        let orderedWindows: [AXNode]
        if bounded, windows.count > 1 {
            var prioritized: [AXNode] = []
            let preferred = timed(root) {
                [root.node(kAXFocusedWindowAttribute), root.node(kAXMainWindowAttribute)].compactMap { $0 }
            }
            for pref in preferred {
                if let idx = windows.firstIndex(where: { CFEqual($0.element, pref.element) }) {
                    prioritized.append(windows.remove(at: idx))
                }
            }
            orderedWindows = prioritized + windows
        } else {
            orderedWindows = windows
        }
        let transient = transientRoots(root, windows: orderedWindows, deadline: deadline, now: now).map {
            let context = inheritedContext($0.node)
            return (node: $0.node, layer: $0.layer, dialog: context.dialog, row: context.row)
        }
        let walkRoots = bounded ? Array(orderedWindows.reversed()) : orderedWindows
        let found = collect(roots: walkRoots, transient: transient, mapping: m, limit: limit, maxNodes: maxNodes,
                            deadline: deadline, allowedRoles: allowedRoles, now: now,
                            read: { node, names in timed(node) { node.attributes(names) } },
                            children: { node in
                                if let deadline, now() >= deadline { return [] }
                                return timed(node) { node.children }
                            },
                            isSame: { CFEqual($0.element, $1.element) },
                            rowIdentifier: { node, listed in
                                guard trackRows, timed(node, { node.pid == a.processIdentifier }) else { return nil }
                                return (listed ?? timed(node, { node.identifier })).nilIfEmpty
                            })
        return (a.localizedName, found)
    }

    /// The same bounded walk for native AX handles and offline fixture nodes.
    static func collect<Node>(roots: [Node], transient: [(node: Node, layer: String, dialog: String, row: String?)] = [],
                              mapping m: Mapping, limit: Int, maxNodes: Int,
                              deadline: TimeInterval? = nil,
                              allowedRoles: Set<String>? = nil,
                              now: () -> TimeInterval = { ProcessInfo.processInfo.systemUptime },
                              read: (Node, [String]) -> AXAttributes, children: (Node) -> [Node],
                              isSame: (Node, Node) -> Bool = { _, _ in false },
                              rowIdentifier: (Node, String?) -> String? = { _, _ in nil }) -> [(Node, AXElementInfo, String?)] {
        var out: [(Node, AXElementInfo, String?)] = []
        // Preserve open-container priority, inherited safety context and the
        // original walk caps. An open container is not walked twice.
        var stack: [(Node, String, String, String?, Bool, String?)] = roots.map { ($0, "", "", nil, false, nil) }
        stack += transient.reversed().map { ($0.node, "", $0.dialog, $0.layer, true, $0.row) }
        var seen = 0
        while let (n, ancestor, dialog, inherited, isRoot, rowID) = stack.popLast(), seen < maxNodes, out.count < limit {
            if let deadline, now() >= deadline { break }
            seen += 1
            if !isRoot, transient.contains(where: { isSame($0.node, n) }) { continue }
            let identity = read(n, [kAXRoleAttribute, kAXSubroleAttribute])
            let role = identity.string(kAXRoleAttribute) ?? "", subrole = identity.string(kAXSubroleAttribute) ?? ""
            if isSecure(role: role, subrole: subrole) { continue }  // and nothing under it
            let layer = ElementContext.layer(role: role, subrole: subrole) ?? inherited
            let normalizedRole = reportedRole(role: role, subrole: subrole)
            let matchesRole = roles.contains(role) && (allowedRoles?.contains(normalizedRole) ?? true)
            let names = matchesRole ? [kAXTitleAttribute, kAXDescriptionAttribute, kAXPositionAttribute, kAXSizeAttribute]
                                    : [kAXTitleAttribute, kAXDescriptionAttribute]
            let display = read(n, names)
            let title = display.string(kAXTitleAttribute) ?? "", label = display.string(kAXDescriptionAttribute) ?? ""
            var listedID: String?
            if matchesRole, let f = display.frame, f.width > 1, f.height > 1,
               let p0 = m.toShot(f.minX, f.minY), let p1 = m.toShot(min(f.maxX, m.display.x + m.display.widthPt - 0.5),
                                                                     min(f.maxY, m.display.y + m.display.heightPt - 0.5))
            {
                let detail = read(n, [kAXIdentifierAttribute, "AXPlaceholderValue", kAXHelpAttribute, kAXValueAttribute])
                let id = detail.string(kAXIdentifierAttribute) ?? ""
                listedID = id
                let placeholder = detail.string("AXPlaceholderValue") ?? ""
                let help = String((detail.string(kAXHelpAttribute) ?? "").prefix(ElementContext.nameLimit))
                let value = String((detail.string(kAXValueAttribute) ?? "").prefix(120))
                let named = !(title.isEmpty && label.isEmpty && id.isEmpty && placeholder.isEmpty && value.isEmpty)
                if named || ElementContext.listsUnnamed(pressable: AXNode.pressRoles.contains(normalizedRole), help: help, ancestor: ancestor) {
                    let unnamed = title.isEmpty && label.isEmpty && placeholder.isEmpty && help.isEmpty && id.isEmpty
                    out.append((n, AXElementInfo(role: normalizedRole, title: title.nilIfEmpty, label: label.nilIfEmpty, placeholder: placeholder.nilIfEmpty,
                                                 id: id.nilIfEmpty, value: value.nilIfEmpty,
                                                 x: p0.x, y: p0.y, w: max(1, p1.x - p0.x), h: max(1, p1.y - p0.y),
                                                 help: help.nilIfEmpty, ancestor: unnamed ? ancestor.nilIfEmpty : nil,
                                                 dialog: dialog.nilIfEmpty, layer: layer), rowID))
                }
            }
            // Text fields and buttons rarely hold more actionable children.
            if !AXNode.textRoles.contains(role) {
                if let deadline, now() >= deadline { break }
                let descendants = children(n)
                guard !descendants.isEmpty else { continue }
                let own = title.isEmpty ? label : title
                let childAncestor = ElementContext.ancestor(role: role, ownName: own, inherited: ancestor)
                let childDialog = ElementContext.isDialog(role: role, subrole: subrole, title: own)
                    ? dialogText(roots: descendants, title: own, deadline: deadline, now: now, read: read, children: children) : dialog
                let childRow = role == "AXRow" ? rowIdentifier(n, listedID) ?? rowID : rowID
                stack.append(contentsOf: descendants.reversed().map { ($0, childAncestor, childDialog, layer, false, childRow) })
            }
        }
        return out
    }

    /// The app's open menus, popovers, sheets and dialogs, found cheaply
    /// (a few attribute reads, no tree walk): dialog windows, sheets and
    /// popovers directly in a window, menus and popovers hanging off the
    /// app (context and pop-up menus), the open menu of the menu bar, and
    /// the container the focused element sits in. Closed menus have no
    /// frame and are left out. Never another app: everything comes from `root`.
    static func transientRoots(_ root: AXNode, windows: [AXNode], deadline: TimeInterval? = nil,
                               now: () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }) -> [(node: AXNode, layer: String)] {
        func timed<T>(_ node: AXNode, _ body: () -> T) -> T {
            guard let deadline else { return body() }
            let timeout = Float(min(0.05, max(0.005, deadline - now())))
            return node.withMessagingTimeout(timeout, body)
        }
        func expired() -> Bool { deadline.map { now() >= $0 } ?? false }
        var out: [(node: AXNode, layer: String)] = []
        func add(_ n: AXNode) {
            guard !expired() else { return }
            let attrs = timed(n) { n.attributes([kAXRoleAttribute, kAXSubroleAttribute, kAXPositionAttribute, kAXSizeAttribute]) }
            let role = attrs.string(kAXRoleAttribute) ?? ""
            let subrole = attrs.string(kAXSubroleAttribute) ?? ""
            guard let layer = ElementContext.layer(role: role, subrole: subrole) else { return }
            guard let f = attrs.frame, f.width > 1, f.height > 1 else { return }
            if out.contains(where: { CFEqual($0.node.element, n.element) }) { return }
            out.append((n, layer))
        }
        guard !expired() else { return out }
        timed(root) { root.children }.forEach(add)  // context and pop-up menus
        for w in windows {
            if expired() { return out }
            add(w)  // a dialog or alert window
            timed(w) { w.children }.forEach(add)  // its sheet or popover
        }
        // An open menu bar menu hangs off its selected item.
        if !expired(), let bar = timed(root, { root.node(kAXMenuBarAttribute) }) {
            for item in timed(bar, { bar.children }) {
                if expired() { return out }
                if timed(item, { (item.attr(kAXSelectedAttribute) as? Bool) == true }) {
                    timed(item) { item.children }.forEach(add)
                }
            }
        }
        // Focus sits in what just opened (a menu item, a popover's field).
        var p = expired() ? nil : timed(root) { root.focused }
        for _ in 0..<16 {
            guard !expired(), let n = p else { break }
            let info = timed(n) { (n.role, n.subrole, n.parent) }
            if ElementContext.layer(role: info.0, subrole: info.1) != nil {
                add(n)
                break
            }
            if info.0 == "AXApplication" || info.0 == "AXWindow" { break }
            p = info.2
        }
        return out
    }

    /// A dialog's title and the text in it (static texts, a bounded walk,
    /// never under a password field), for the gate: "Delete “Report 12”?
    /// This cannot be undone."
    static func dialogText(_ d: AXNode, title: String, maxNodes: Int = 80) -> String {
        dialogText(roots: d.children, title: title, maxNodes: maxNodes, read: { $0.attributes($1) }, children: { $0.children })
    }

    static func dialogText<Node>(roots: [Node], title: String, maxNodes: Int = 80,
                                 deadline: TimeInterval? = nil,
                                 now: () -> TimeInterval = { ProcessInfo.processInfo.systemUptime },
                                 read: (Node, [String]) -> AXAttributes, children: (Node) -> [Node]) -> String {
        var texts: [String] = []
        var stack = Array(roots.reversed())
        var seen = 0
        while let n = stack.popLast(), seen < maxNodes {
            if let deadline, now() >= deadline { break }
            seen += 1
            let identity = read(n, [kAXRoleAttribute, kAXSubroleAttribute])
            let role = identity.string(kAXRoleAttribute) ?? ""
            if isSecure(role: role, subrole: identity.string(kAXSubroleAttribute) ?? "") { continue }
            if role == "AXStaticText", let v = read(n, [kAXValueAttribute]).string(kAXValueAttribute), !v.isEmpty { texts.append(v) }
            stack.append(contentsOf: children(n).reversed())
        }
        return ElementContext.dialogText(title: title, texts: texts)
    }

    private static func linkedTitle(of node: AXNode) -> String {
        guard let titleEl = node.node(kAXTitleUIElementAttribute) else { return "" }
        let r = titleEl.role
        let sr = titleEl.subrole
        let v = r == "AXStaticText" ? titleEl.string(kAXValueAttribute) : nil
        return ElementContext.titleFromLabelElement(role: r, subrole: sr, title: titleEl.title, label: titleEl.label, value: v)
    }

    /// The focused element of the app AX may read (`app(target:bound:)`):
    /// its role, name (title, description, placeholder, help, linked
    /// `AXTitleUIElement`, nearest named ancestor, or allowlisted field
    /// identifier) and the dialog around it. Never reads user text values.
    /// Call it off the main thread: an app that hangs answers late.
    public static func focus(of a: NSRunningApplication?) -> (role: String, title: String, context: String)? {
        guard let a else { return nil }
        let root = AXNode.application(pid: a.processIdentifier)
        AXUIElementSetMessagingTimeout(root.element, 0.1)
        guard let f = root.focused else { return nil }
        let role = isSecure(role: f.role, subrole: f.subrole) ? "AXSecureTextField" : reportedRole(role: f.role, subrole: f.subrole)
        var title = ElementContext.name(title: f.title, label: f.label, placeholder: f.string("AXPlaceholderValue") ?? "",
                                        help: f.string(kAXHelpAttribute) ?? "")
        if title.isEmpty {
            title = linkedTitle(of: f)
        }
        var context = ""
        var p = f.parent
        var depth = 0
        while let n = p, depth < 12, n.role != "AXApplication" {
            depth += 1
            let own = n.title.isEmpty ? n.label : n.title
            if title.isEmpty, n.role != "AXWindow" {
                if !own.isEmpty {
                    title = String(own.prefix(ElementContext.nameLimit))
                } else {
                    title = linkedTitle(of: n)
                }
            }
            if context.isEmpty, ElementContext.isDialog(role: n.role, subrole: n.subrole, title: own) {
                context = dialogText(n, title: own)
            }
            if !title.isEmpty && !context.isEmpty { break }
            p = n.parent
        }
        if title.isEmpty {
            title = ElementContext.semanticFieldIdentifier(f.identifier)
        }
        return (role, title, context)
    }

    /// The app's on-screen window rectangles in frame pixels (the same
    /// rectangles the capture mask keeps), so the brain can check that a
    /// frame shows nothing outside them.
    public static func windowRects(of a: NSRunningApplication?, mapping: Mapping?) -> [[Int]] {
        guard let a, let m = mapping else { return [] }
        return CaptureSource.maskRects(windows: ScreenCapturer.windowBounds(pid: a.processIdentifier), mapping: m)
    }
}

extension String {
    var nilIfEmpty: String? { isEmpty ? nil : self }
}

/// Abstraction over `AVAudioEngine` playback so `VoicePlayer` route-change
/// recovery and error logging can be tested offline without audio hardware.
protocol VoicePlaybackBackend: AnyObject {
    var isRunning: Bool { get }
    var onConfigurationChange: (() -> Void)? { get set }
    func startObservingConfigurationChanges()
    func stopObservingConfigurationChanges()
    func reconnectAndStart(format: AVAudioFormat) throws
    func schedule(_ buffer: AVAudioPCMBuffer) throws
    func flush() throws
    func stop() throws
}

final class AVAudioEngineVoiceBackend: VoicePlaybackBackend {
    private let engine = AVAudioEngine()
    private let node = AVAudioPlayerNode()
    private var attached = false
    private let configQueue: OperationQueue = {
        let q = OperationQueue()
        q.name = "com.starixs.StarDive.voice-player-config"
        q.maxConcurrentOperationCount = 1
        q.qualityOfService = .userInitiated
        return q
    }()
    private let observerLock = NSLock()
    private var configObserver: NSObjectProtocol?
    private var _onConfigurationChange: (() -> Void)?

    var isRunning: Bool { engine.isRunning }

    var onConfigurationChange: (() -> Void)? {
        get { observerLock.withLock { _onConfigurationChange } }
        set { observerLock.withLock { _onConfigurationChange = newValue } }
    }

    func startObservingConfigurationChanges() {
        observerLock.withLock {
            guard configObserver == nil else { return }
            configObserver = NotificationCenter.default.addObserver(
                forName: .AVAudioEngineConfigurationChange,
                object: engine,
                queue: configQueue
            ) { [weak self] _ in
                self?.onConfigurationChange?()
            }
        }
    }

    func stopObservingConfigurationChanges() {
        let observer: NSObjectProtocol? = observerLock.withLock {
            defer { configObserver = nil }
            return configObserver
        }
        if let observer {
            NotificationCenter.default.removeObserver(observer)
        }
        configQueue.cancelAllOperations()
    }

    func reconnectAndStart(format: AVAudioFormat) throws {
        var swiftError: Error?
        try tryObjC {
            if self.attached {
                self.node.stop()
                self.engine.stop()
            } else {
                self.engine.attach(self.node)
                self.attached = true
            }
            self.engine.connect(self.node, to: self.engine.mainMixerNode, format: format)
            do {
                try self.engine.start()
            } catch {
                swiftError = error
                return
            }
            self.node.play()
        }
        if let swiftError { throw swiftError }
    }

    func schedule(_ buffer: AVAudioPCMBuffer) throws {
        try tryObjC {
            self.node.scheduleBuffer(buffer)
        }
    }

    func flush() throws {
        try tryObjC {
            self.node.stop()
            self.node.play()
        }
    }

    func stop() throws {
        try tryObjC {
            self.node.stop()
            self.engine.stop()
        }
        stopObservingConfigurationChanges()
    }

    deinit {
        stopObservingConfigurationChanges()
    }
}

/// Plays the live agent's voice (PCM16 24 kHz mono chunks) as it streams in.
/// Observes `.AVAudioEngineConfigurationChange` on a dedicated serial queue and
/// reconnects/restarts the engine automatically after output route changes.
public final class VoicePlayer {
    private let backend: any VoicePlaybackBackend
    private let lock = NSLock()
    private let logger: ClientLogStore
    let format = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 24_000, channels: 1, interleaved: false)!
    private var _started = false
    var started: Bool {
        get { lock.withLock { _started } }
        set { lock.withLock { _started = newValue } }
    }
    private var _onLevel: ((Double) -> Void)?
    public var onLevel: ((Double) -> Void)? {
        get { lock.withLock { _onLevel } }
        set { lock.withLock { _onLevel = newValue } }
    }

    public convenience init() {
        self.init(backend: AVAudioEngineVoiceBackend(), logger: .shared)
    }

    init(backend: any VoicePlaybackBackend, logger: ClientLogStore = .shared) {
        self.backend = backend
        self.logger = logger
        self.backend.onConfigurationChange = { [weak self] in
            self?.handleConfigurationChange()
        }
    }

    deinit {
        backend.onConfigurationChange = nil
        backend.stopObservingConfigurationChanges()
    }

    func handleConfigurationChange() {
        lock.withLock {
            _started = false
        }
        logger.log(.audio, "voice player audio configuration changed; resetting playback engine")
    }

    public func play(_ pcm: Data) {
        let n = pcm.count / 2
        guard n > 0, let buf = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(n)) else { return }
        buf.frameLength = AVAudioFrameCount(n)
        var samples = [Int16](repeating: 0, count: n)
        _ = samples.withUnsafeMutableBytes { pcm.copyBytes(to: $0) }
        let dst = buf.floatChannelData![0]
        for i in 0..<n { dst[i] = Float(Int16(littleEndian: samples[i])) / 32768 }
        onLevel?(AudioLevel.level(samples))

        lock.lock()
        defer { lock.unlock() }
        if !_started || !backend.isRunning {
            if _started && !backend.isRunning {
                logger.log(.audio, level: .warning, "voice player engine not running; reconnecting")
            }
            _started = false
            backend.startObservingConfigurationChanges()
            do {
                try backend.reconnectAndStart(format: format)
                _started = true
            } catch {
                _started = false
                logger.log(.audio, level: .error, "voice player start failed: \(error.localizedDescription)")
                return
            }
        }
        do {
            try backend.schedule(buf)
        } catch {
            _started = false
            logger.log(.audio, level: .error, "voice player scheduleBuffer failed: \(error.localizedDescription)")
        }
    }

    /// Barge-in: drop whatever is still queued.
    public func flush() {
        lock.lock()
        defer { lock.unlock() }
        guard _started else { return }
        do {
            try backend.flush()
        } catch {
            _started = false
            logger.log(.audio, level: .error, "voice player flush failed: \(error.localizedDescription)")
        }
    }

    public func stop() {
        lock.lock()
        defer { lock.unlock() }
        let shouldStop = _started || backend.isRunning
        _started = false
        guard shouldStop else {
            backend.stopObservingConfigurationChanges()
            return
        }
        do {
            try backend.stop()
        } catch {
            backend.stopObservingConfigurationChanges()
            logger.log(.audio, level: .error, "voice player stop failed: \(error.localizedDescription)")
        }
    }
}
