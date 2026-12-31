import AppKit
import ApplicationServices
import FreefallCore

/// Thin, fail-soft wrapper over the Accessibility API. Every call returns nil
/// or false instead of throwing, so the executor can fall back to events.
public struct AXNode: CustomStringConvertible {
    public let element: AXUIElement

    public init(_ element: AXUIElement) { self.element = element }

    public static func application(pid: pid_t) -> AXNode { AXNode(AXUIElementCreateApplication(pid)) }
    public static var systemWide: AXNode { AXNode(AXUIElementCreateSystemWide()) }

    public func attr(_ name: String) -> CFTypeRef? {
        var value: CFTypeRef?
        let err = AXUIElementCopyAttributeValue(element, name as CFString, &value)
        return err == .success ? value : nil
    }

    /// A fresh, bounded set of read-only attributes, never a node cache.
    func attributes(_ names: [String]) -> AXAttributes {
        attributes(names, beforeRead: { true })
    }

    func attributes(_ names: [String], beforeRead: () -> Bool) -> AXAttributes {
        Self.readAttributes(names, copyMultiple: { names in
            var values: CFArray?
            let err = AXUIElementCopyMultipleAttributeValues(element, names as CFArray, [], &values)
            return err == .success ? values as? [CFTypeRef] : nil
        }, copySingle: attr, beforeRead: beforeRead)
    }

    static func readAttributes(_ names: [String], copyMultiple: ([String]) -> [CFTypeRef]?,
                               copySingle: (String) -> CFTypeRef?,
                               beforeRead: () -> Bool = { true }) -> AXAttributes {
        let values: [CFTypeRef?]
        if names.count > 1, beforeRead(), let batch = copyMultiple(names), batch.count == names.count {
            values = batch.map { $0 }
        } else {
            // Older providers may not support the batch call. Each fallback
            // IPC must fit the caller's remaining budget independently.
            values = names.map { beforeRead() ? copySingle($0) : nil }
        }
        var out: [String: CFTypeRef] = [:]
        for (name, slot) in zip(names, values) {
            guard let value = slot, CFGetTypeID(value) != CFNullGetTypeID() else { continue }
            if CFGetTypeID(value) == AXValueGetTypeID(), AXValueGetType(value as! AXValue) == .axError { continue }
            out[name] = value
        }
        return AXAttributes(values: out)
    }

    public func string(_ name: String) -> String? {
        guard let v = attr(name) else { return nil }
        if let s = v as? String { return s }
        if let n = v as? NSNumber { return n.stringValue }
        return nil
    }

    public var role: String { string(kAXRoleAttribute) ?? "" }
    public var subrole: String { string(kAXSubroleAttribute) ?? "" }
    public var title: String { string(kAXTitleAttribute) ?? "" }
    public var identifier: String { string(kAXIdentifierAttribute) ?? "" }
    public var label: String { string(kAXDescriptionAttribute) ?? "" }
    public var value: String? { string(kAXValueAttribute) }
    public var enabled: Bool { (attr(kAXEnabledAttribute) as? Bool) ?? true }
    public var pid: pid_t {
        var p: pid_t = 0
        AXUIElementGetPid(element, &p)
        return p
    }

    public var children: [AXNode] {
        guard let arr = attr(kAXChildrenAttribute) as? [AXUIElement] else { return [] }
        return arr.map(AXNode.init)
    }

    public var parent: AXNode? {
        guard let v = attr(kAXParentAttribute), CFGetTypeID(v) == AXUIElementGetTypeID() else { return nil }
        return AXNode(v as! AXUIElement)
    }

    public var focused: AXNode? {
        guard let v = attr(kAXFocusedUIElementAttribute), CFGetTypeID(v) == AXUIElementGetTypeID() else { return nil }
        return AXNode(v as! AXUIElement)
    }

    public var windows: [AXNode] {
        guard let arr = attr(kAXWindowsAttribute) as? [AXUIElement] else { return [] }
        return arr.map(AXNode.init)
    }

    func node(_ name: String) -> AXNode? {
        guard let v = attr(name), CFGetTypeID(v) == AXUIElementGetTypeID() else { return nil }
        return AXNode(v as! AXUIElement)
    }

    /// Every window we can reach. `AXWindows` can come back empty (for example
    /// while the app's windows sit on another Space), so also try the main and
    /// focused window, the focused element's window, and window children.
    public var allWindows: [AXNode] {
        var out = windows
        let extra = [node(kAXMainWindowAttribute), node(kAXFocusedWindowAttribute), focused?.node(kAXWindowAttribute),
                     focused.flatMap { $0.role == "AXWindow" ? $0 : nil }]
        for case let w? in extra where !out.contains(where: { CFEqual($0.element, w.element) }) { out.append(w) }
        for c in children where c.role == "AXWindow" && !out.contains(where: { CFEqual($0.element, c.element) }) { out.append(c) }
        return out
    }

    /// Frame in Quartz global points (top-left origin).
    public var frame: CGRect? {
        Self.readFrame(copyMultiple: { names in
            var values: CFArray?
            let err = AXUIElementCopyMultipleAttributeValues(element, names as CFArray, [], &values)
            return err == .success ? values as? [CFTypeRef] : nil
        }, copySingle: attr)
    }

    /// One read instead of two IPC round trips on the tree walk and stale
    /// check paths. No cache: every frame re-reads the target. Older AX
    /// providers that cannot answer the batch keep the single-read path.
    /// The closures let tests exercise failures without reading the desktop.
    static func readFrame(copyMultiple: ([String]) -> [CFTypeRef]?, copySingle: (String) -> CFTypeRef?) -> CGRect? {
        let names = [kAXPositionAttribute, kAXSizeAttribute]
        let values: [CFTypeRef]
        if let batch = copyMultiple(names), batch.count == names.count {
            values = batch
        } else {
            guard let p = copySingle(names[0]), let s = copySingle(names[1]) else { return nil }
            values = [p, s]
        }
        return decodeFrame(position: values[0], size: values[1])
    }

    static func decodeFrame(position: CFTypeRef?, size: CFTypeRef?) -> CGRect? {
        guard let p = position, let s = size else { return nil }
        var point = CGPoint.zero
        var size = CGSize.zero
        // A batch may succeed but contain AXError or CFNull slots. Reject
        // those in place; never shift an attribute into its neighbour's slot.
        guard CFGetTypeID(p) == AXValueGetTypeID(), CFGetTypeID(s) == AXValueGetTypeID(),
              AXValueGetValue(p as! AXValue, .cgPoint, &point),
              AXValueGetValue(s as! AXValue, .cgSize, &size) else { return nil }
        return CGRect(origin: point, size: size)
    }

    public var actions: [String] {
        var names: CFArray?
        guard AXUIElementCopyActionNames(element, &names) == .success, let arr = names as? [String] else { return [] }
        return arr
    }

    public func isSettable(_ name: String) -> Bool {
        var settable = DarwinBoolean(false)
        return AXUIElementIsAttributeSettable(element, name as CFString, &settable) == .success && settable.boolValue
    }

    @discardableResult
    public func perform(_ action: String) -> Bool {
        AXUIElementPerformAction(element, action as CFString) == .success
    }

    @discardableResult
    public func set(_ name: String, _ value: CFTypeRef) -> Bool {
        AXUIElementSetAttributeValue(element, name as CFString, value) == .success
    }

    /// Hit test. On an application element the app itself answers, so this
    /// works even when other windows cover the point.
    public func element(at point: CGPoint) -> AXNode? {
        var out: AXUIElement?
        guard AXUIElementCopyElementAtPosition(element, Float(point.x), Float(point.y), &out) == .success, let e = out else {
            return nil
        }
        return AXNode(e)
    }

    /// Hit test with a fallback: when the app does not answer the hit test
    /// (seen right after launch), walk its windows for the smallest element
    /// whose frame holds the point.
    public func elementOrDeepest(at p: CGPoint) -> AXNode? {
        // Inactive apps can answer with an element that does not hold the point
        // (often their menu bar); ignore such hits.
        let hit = element(at: p).flatMap { h -> AXNode? in
            guard h.role != "AXApplication" else { return h }
            return (h.frame?.contains(p) ?? false) ? h : nil
        }
        // A hit on a leaf is final; a hit on a container (window, group) is
        // refined by walking down, because some apps answer coarse hit tests
        // when their window is not on the current Space.
        let containers: Set<String> = ["AXApplication", "AXWindow", "AXGroup", "AXScrollArea", "AXSplitGroup", "AXLayoutArea"]
        if let h = hit, !containers.contains(h.role) { return h }
        var best: (AXNode, CGFloat)?
        let roots = hit.map { $0.role == "AXApplication" ? allWindows : [$0] } ?? allWindows
        var stack = roots.filter { $0.frame?.contains(p) ?? false }
        var seen = 0
        while let n = stack.popLast(), seen < 3000 {
            seen += 1
            guard let f = n.frame, f.contains(p) else { continue }
            let area = f.width * f.height
            if best == nil || area <= best!.1 { best = (n, area) }
            stack.append(contentsOf: n.children)
        }
        return best?.0
    }

    /// Depth-first search, bounded so a huge tree cannot stall the executor.
    public func first(maxNodes: Int = 4000, where match: (AXNode) -> Bool) -> AXNode? {
        var stack = [self]
        var seen = 0
        while let n = stack.popLast(), seen < maxNodes {
            seen += 1
            if match(n) { return n }
            stack.append(contentsOf: n.children.reversed())
        }
        return nil
    }

    static let coarseContainerRoles: Set<String> = [
        "AXApplication", "AXWindow", "AXGroup", "AXScrollArea", "AXSplitGroup", "AXLayoutArea",
        "AXSheet", "AXDialog", "AXPopover", "AXWebArea", "AXToolbar",
    ]

    /// True when `axFrame` matches the topmost on-screen WindowServer window of
    /// the same app at `point` (within `tolerance` pt), ensuring `kAXWindowsAttribute`
    /// fallback never pierces an open `NSMenu`, `_NSPopoverWindow`, or floating panel
    /// composited above the main `AXWindow`.
    static func windowFrameMatchesTopWindow(
        _ axFrame: CGRect,
        topWindowBounds: CGRect?,
        tolerance: CGFloat = 4
    ) -> Bool {
        guard let top = topWindowBounds else { return true }
        return abs(axFrame.minX - top.minX) <= tolerance
            && abs(axFrame.minY - top.minY) <= tolerance
            && abs(axFrame.width - top.width) <= tolerance
            && abs(axFrame.height - top.height) <= tolerance
    }

    /// Filter `AXWindow` direct children for modal sheets and overlay layers:
    /// - If any direct child is modal (`AXSheet` or `AXModal == true`), only
    ///   covering overlay children are returned (empty when `point` lies outside
    ///   the sheet, preventing `AXPress` from firing on the blocked parent window).
    /// - Otherwise, if any overlay layer (`ElementContext.layer`) covers `point`,
    ///   descent is restricted to those overlays.
    static func filterWindowChildren<Node>(
        _ children: [(node: Node, role: String, subrole: String, frame: CGRect?, isModal: Bool)],
        at point: CGPoint
    ) -> [Node] {
        var overlays: [Node] = []
        var hasModal = false
        for child in children {
            if child.role == "AXSheet" || child.isModal {
                hasModal = true
            }
            if (ElementContext.layer(role: child.role, subrole: child.subrole) != nil || child.isModal),
               child.frame?.contains(point) == true {
                overlays.append(child.node)
            }
        }
        if hasModal || !overlays.isEmpty {
            return overlays
        }
        return children.map(\.node)
    }

    static func sanitizedDiagnosticToken(_ raw: String) -> String {
        guard !raw.isEmpty, raw.count <= 32, raw.allSatisfy({
            $0.isASCII && ($0.isLetter || $0.isNumber || $0 == "_" || $0 == "-" || $0 == ".")
        }) else {
            return raw.isEmpty ? "-" : "other"
        }
        return raw
    }

    static func sanitizedAXActionNames(_ actions: [String]) -> String {
        let standard = actions.filter {
            $0.hasPrefix("AX") && $0.count <= 24 && $0.allSatisfy({ $0.isASCII && ($0.isLetter || $0.isNumber) })
        }
        if standard.isEmpty { return actions.isEmpty ? "-" : "nonstd:\(actions.count)" }
        return standard.prefix(4).joined(separator: ",")
    }

    /// Bounded leaf refinement when `AXUIElementCopyElementAtPosition` answers
    /// with a coarse container (`AXApplication`/`AXWindow`/`AXGroup`), returns nil,
    /// or returns an off-point element on an inactive app: delegates to
    /// `LocalAXGuard.refineHit` within `budgetSeconds` (max 160 nodes, max depth 10,
    /// per-node remaining IPC timeout), descends only the topmost non-minimized
    /// `AXWindow` matching WindowServer z-order at `point` (never piercing open
    /// menus/popovers), and enforces attached modal `AXSheet` / overlay blocking.
    func refinedHit(
        at point: CGPoint,
        initial: AXNode?,
        budgetSeconds: Double = 0.05,
        topWindowBounds: (pid_t, CGPoint) -> CGRect? = Apps.topWindowBounds(for:at:),
        onDiagnostic: ((String) -> Void)? = nil
    ) -> AXNode? {
        let budgetNanos = UInt64(max(0.001, budgetSeconds) * 1_000_000_000)
        let deadline = DispatchTime.now().uptimeNanoseconds &+ budgetNanos
        let ownerPID = self.pid
        var visited = 0
        var lastRole = "-"
        var bestArea = CGFloat.greatestFiniteMagnitude
        var bestRole = "-"
        var winCount = -1
        var winErr: Int32 = 0
        var winMatch = "-"
        var winDelta = "-"
        var windowChildCount = -1
        var filteredChildCount = -1
        var childLimitHit = 0
        func refineFrom(_ start: AXNode, source: String) -> AXNode? {
            let out = LocalAXGuard.refineHit(
                start,
                at: point,
                timeLeft: { DispatchTime.now().uptimeNanoseconds < deadline },
                limit: 160,
                maxDepth: 10,
                inspect: { node in
                    visited += 1
                    guard node.pid == ownerPID else { return nil }
                    let attrs = node.attributes(
                        [kAXRoleAttribute, kAXPositionAttribute, kAXSizeAttribute],
                        beforeRead: { LocalAXGuard.prepare(node, until: deadline) }
                    )
                    let r = attrs.string(kAXRoleAttribute) ?? ""
                    let f = attrs.frame
                    if !r.isEmpty {
                        lastRole = Self.sanitizedDiagnosticToken(r)
                        if r != "AXApplication", let f, f.contains(point) {
                            let area = f.width * f.height
                            if area <= bestArea {
                                bestArea = area
                                bestRole = lastRole
                            }
                        }
                    }
                    return (r, f)
                },
                children: { node, role, count in
                    guard LocalAXGuard.prepare(node, until: deadline) else { return [] }
                    if role == "AXApplication" {
                        var wins: [AXNode] = []
                        var rawVal: CFTypeRef?
                        let wErr = AXUIElementCopyAttributeValue(node.element, kAXWindowsAttribute as CFString, &rawVal)
                        winErr = wErr.rawValue
                        if wErr == .success, let arr = rawVal as? [AXUIElement] {
                            wins = arr.prefix(64).map(AXNode.init)
                        }
                        if wins.isEmpty {
                            for attrName in [kAXFocusedWindowAttribute, kAXMainWindowAttribute] {
                                guard LocalAXGuard.prepare(node, until: deadline) else { break }
                                if let w = node.node(attrName), !wins.contains(where: { CFEqual($0.element, w.element) }) {
                                    wins.append(w)
                                }
                            }
                            if wins.isEmpty, LocalAXGuard.prepare(node, until: deadline), let focused = node.focused {
                                if LocalAXGuard.prepare(focused, until: deadline),
                                   let w = focused.node(kAXWindowAttribute) ?? (focused.role == "AXWindow" ? focused : nil) {
                                    wins.append(w)
                                }
                            }
                        }
                        winCount = wins.count
                        let topBounds = topWindowBounds(ownerPID, point)
                        for win in wins {
                            guard LocalAXGuard.prepare(win, until: deadline), win.pid == ownerPID else { return [] }
                            let wAttrs = win.attributes(
                                [kAXPositionAttribute, kAXSizeAttribute, kAXMinimizedAttribute],
                                beforeRead: { LocalAXGuard.prepare(win, until: deadline) }
                            )
                            guard (wAttrs.values[kAXMinimizedAttribute] as? Bool) != true else { continue }
                            if let wFrame = wAttrs.frame, wFrame.contains(point) {
                                let matched = Self.windowFrameMatchesTopWindow(wFrame, topWindowBounds: topBounds)
                                winMatch = matched ? "1" : "0"
                                if let top = topBounds {
                                    winDelta = "\(Int((wFrame.minX - top.minX).rounded())),\(Int((wFrame.minY - top.minY).rounded())),\(Int((wFrame.width - top.width).rounded())),\(Int((wFrame.height - top.height).rounded()))"
                                } else {
                                    winDelta = "notop"
                                }
                                return matched ? [win] : []
                            }
                        }
                        winMatch = "none"
                        return []
                    }
                    var raw: CFArray?
                    let cErr = AXUIElementCopyAttributeValues(
                        node.element,
                        kAXChildrenAttribute as CFString,
                        0,
                        count,
                        &raw
                    )
                    let elements: [AXUIElement]
                    if cErr == .success, let arr = raw as? [AXUIElement] {
                        elements = arr
                    } else if cErr == .attributeUnsupported || cErr == .illegalArgument || cErr == .notImplemented || cErr == .noValue,
                              LocalAXGuard.prepare(node, until: deadline),
                              let arr = node.attr(kAXChildrenAttribute) as? [AXUIElement] {
                        elements = Array(arr.prefix(count))
                    } else {
                        return []
                    }
                    if elements.count >= count {
                        childLimitHit = 1
                    }
                    let kids = elements.map(AXNode.init)
                    if role == "AXWindow" {
                        windowChildCount = kids.count
                        var inspected: [(node: AXNode, role: String, subrole: String, frame: CGRect?, isModal: Bool)] = []
                        inspected.reserveCapacity(kids.count)
                        for child in kids {
                            guard LocalAXGuard.prepare(child, until: deadline) else { return [] }
                            let cAttrs = child.attributes(
                                [kAXRoleAttribute, kAXSubroleAttribute, kAXPositionAttribute, kAXSizeAttribute, kAXModalAttribute],
                                beforeRead: { LocalAXGuard.prepare(child, until: deadline) }
                            )
                            let cRole = cAttrs.string(kAXRoleAttribute) ?? ""
                            let cSubrole = cAttrs.string(kAXSubroleAttribute) ?? ""
                            let cModal = (cAttrs.values[kAXModalAttribute] as? Bool) == true
                            inspected.append((child, cRole, cSubrole, cAttrs.frame, cModal))
                        }
                        let kept = Self.filterWindowChildren(inspected, at: point)
                        filteredChildCount = kept.count
                        return kept
                    }
                    return kids
                }
            )
            if out == nil {
                let expired = DispatchTime.now().uptimeNanoseconds >= deadline ? 1 : 0
                onDiagnostic?(
                    "refine_nil src=\(source) vis=\(visited) exp=\(expired) clim=\(childLimitHit) best=\(bestRole) last=\(lastRole) werr=\(winErr) wcnt=\(winCount) wmat=\(winMatch) wd=\(winDelta) wc=\(windowChildCount)/\(filteredChildCount)"
                )
            }
            return out
        }
        let resolved: AXNode?
        if let initial {
            guard LocalAXGuard.prepare(initial, until: deadline), initial.pid == ownerPID else {
                onDiagnostic?("init_prep_or_pid")
                return nil
            }
            let initialAttrs = initial.attributes(
                [kAXRoleAttribute, kAXPositionAttribute, kAXSizeAttribute],
                beforeRead: { LocalAXGuard.prepare(initial, until: deadline) }
            )
            let initialRole = initialAttrs.string(kAXRoleAttribute) ?? ""
            if initialRole.isEmpty {
                onDiagnostic?("init_role_empty")
                return nil
            }
            let safeInit = Self.sanitizedDiagnosticToken(initialRole)
            if !Self.coarseContainerRoles.contains(initialRole) {
                if initialAttrs.frame?.contains(point) != false {
                    AXUIElementSetMessagingTimeout(initial.element, Float(max(0.05, budgetSeconds)))
                    return initial
                }
                guard LocalAXGuard.prepare(self, until: deadline) else {
                    onDiagnostic?("deadline_before_app_offpt init=\(safeInit)")
                    return nil
                }
                resolved = refineFrom(self, source: "app_offpt:\(safeInit)")
            } else if initialRole != "AXApplication", initialAttrs.frame?.contains(point) == false {
                guard LocalAXGuard.prepare(self, until: deadline) else {
                    onDiagnostic?("deadline_before_app_coarse_offpt init=\(safeInit)")
                    return nil
                }
                resolved = refineFrom(self, source: "app_coarse_offpt:\(safeInit)")
            } else {
                resolved = refineFrom(initial, source: "init:\(safeInit)")
            }
        } else {
            guard LocalAXGuard.prepare(self, until: deadline) else {
                onDiagnostic?("deadline_before_app_nil")
                return nil
            }
            resolved = refineFrom(self, source: "app_nil")
        }
        if let resolved {
            AXUIElementSetMessagingTimeout(resolved.element, Float(max(0.05, budgetSeconds)))
        }
        return resolved
    }

    public static let textRoles: Set<String> = ["AXTextField", "AXTextArea", "AXSearchField", "AXComboBox"]
    public static let pressRoles: Set<String> = [
        "AXButton", "AXCheckBox", "AXRadioButton", "AXMenuItem", "AXMenuButton", "AXPopUpButton",
        "AXLink", "AXDisclosureTriangle", "AXMenuBarItem", "AXTab", "AXSwitch",
    ]

    public var isText: Bool { Self.textRoles.contains(role) }
    public var isPressable: Bool { Self.pressRoles.contains(role) || actions.contains(kAXPressAction) && role != "AXWindow" }

    /// A password field (NSSecureTextField reports role AXTextField with
    /// subrole AXSecureTextField). Its value is never read back or reported.
    public var isSecure: Bool { AXSearch.isSecure(role: role, subrole: subrole) }

    public var summary: [String: String] {
        var d = ["role": role]
        if !title.isEmpty { d["title"] = title }
        if !identifier.isEmpty { d["id"] = identifier }
        if !label.isEmpty { d["label"] = label }
        if !isSecure, let v = value, !v.isEmpty { d["value"] = String(v.prefix(200)) }
        return d
    }

    public var description: String {
        Self.formatDescription(
            role: role,
            subrole: subrole,
            title: title,
            label: label,
            identifier: identifier,
            readValue: { value }
        )
    }

    static func formatDescription(
        role: String,
        subrole: String,
        title: String,
        label: String,
        identifier: String,
        readValue: () -> String?
    ) -> String {
        let name = [title, label, identifier].first(where: { !$0.isEmpty }) ?? ""
        let valueSuffix: String
        if AXSearch.isSecure(role: role, subrole: subrole) {
            valueSuffix = " value='<redacted>'"
        } else {
            valueSuffix = readValue().map { " value='\($0.prefix(60))'" } ?? ""
        }
        return "\(role)\(name.isEmpty ? "" : " '\(name)'")\(valueSuffix)"
    }
}

/// Values from one explicit read. Missing/error slots stay absent, preserving
/// the single-attribute reader's string conversion and enabled default.
struct AXAttributes {
    var values: [String: CFTypeRef]

    func string(_ name: String) -> String? {
        guard let value = values[name] else { return nil }
        if let s = value as? String { return s }
        return (value as? NSNumber)?.stringValue
    }

    var frame: CGRect? { AXNode.decodeFrame(position: values[kAXPositionAttribute], size: values[kAXSizeAttribute]) }
    var enabled: Bool { (values[kAXEnabledAttribute] as? Bool) ?? true }
}

public enum AXPermission {
    public static var trusted: Bool { AXIsProcessTrusted() }

    /// Shows the system prompt only when `prompt` is true.
    public static func check(prompt: Bool) -> Bool {
        let key = kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String
        return AXIsProcessTrustedWithOptions([key: prompt] as CFDictionary)
    }
}

/// Finding running apps by name or bundle id.
public enum Apps {
    public static func find(_ nameOrBundle: String) -> NSRunningApplication? {
        let q = nameOrBundle.lowercased()
        let apps = NSWorkspace.shared.runningApplications
        return apps.first { $0.bundleIdentifier?.lowercased() == q }
            ?? apps.first { $0.localizedName?.lowercased() == q }
            ?? apps.first { $0.executableURL?.lastPathComponent.lowercased() == q }
    }

    public static var frontmost: NSRunningApplication? { NSWorkspace.shared.frontmostApplication }

    struct WindowHitInfo {
        let pid: pid_t
        let layer: Int
        let alpha: Double
        let bounds: CGRect
    }

    static func resolveClickReceivingPID(
        excluding: Set<pid_t>,
        maxLayer: Int = Int(CGWindowLevelForKey(.popUpMenuWindow)),
        windowAt: (Int) -> Int,
        windowInfo: (Int) -> WindowHitInfo?,
        fallbackCG: () -> pid_t?
    ) -> pid_t? {
        var below = 0
        var seen: Set<Int> = []
        var exhausted = true
        for _ in 0..<16 {
            let wn = windowAt(below)
            guard wn > 0, seen.insert(wn).inserted else {
                exhausted = false
                break
            }
            guard let info = windowInfo(wn) else {
                below = wn
                continue
            }
            if info.layer < 0 {
                return nil
            }
            if info.layer > maxLayer || info.alpha <= 0 || excluding.contains(info.pid) {
                below = wn
                continue
            }
            return info.pid
        }
        return (seen.isEmpty || exhausted) ? fallbackCG() : nil
    }

    static func resolveTopWindowBounds(
        for targetPID: pid_t,
        at p: CGPoint,
        maxLayer: Int = Int(CGWindowLevelForKey(.popUpMenuWindow)),
        windowAt: (Int) -> Int,
        windowInfo: (Int) -> WindowHitInfo?,
        fallbackCG: () -> CGRect?
    ) -> CGRect? {
        var below = 0
        var seen: Set<Int> = []
        var exhausted = true
        for _ in 0..<16 {
            let wn = windowAt(below)
            guard wn > 0, seen.insert(wn).inserted else {
                exhausted = false
                break
            }
            guard let info = windowInfo(wn) else {
                below = wn
                continue
            }
            if info.layer < 0 {
                return nil
            }
            if info.layer > maxLayer || info.alpha <= 0 || info.pid != targetPID {
                below = wn
                continue
            }
            if info.bounds.width >= 1, info.bounds.height >= 1, info.bounds.contains(p) {
                return info.bounds
            }
            below = wn
        }
        return (seen.isEmpty || exhausted) ? fallbackCG() : nil
    }

    private static func liveWindowHitInfo(_ number: Int) -> WindowHitInfo? {
        guard number > 0, let id = CGWindowID(exactly: number),
              let info = CGWindowListCopyWindowInfo(.optionIncludingWindow, id) as? [[String: Any]],
              let row = info.first(where: { ($0[kCGWindowNumber as String] as? Int) == number }),
              let pid = (row[kCGWindowOwnerPID as String] as? pid_t)
                  ?? (row[kCGWindowOwnerPID as String] as? Int).map(pid_t.init),
              let layer = row[kCGWindowLayer as String] as? Int,
              let b = row[kCGWindowBounds as String] as? [String: CGFloat] else {
            return nil
        }
        let alpha = (row[kCGWindowAlpha as String] as? Double) ?? 1.0
        let rect = CGRect(x: b["X"] ?? 0, y: b["Y"] ?? 0, width: b["Width"] ?? 0, height: b["Height"] ?? 0)
        return WindowHitInfo(pid: pid, layer: layer, alpha: alpha, bounds: rect)
    }

    /// The app that owns the topmost click-receiving on-screen window under a
    /// global Quartz point (including sheets, popovers, modals and menus up to
    /// popup-menu level). Queries WindowServer hit-testing first so full-screen
    /// click-through system overlays (Notification Center / Dock) are skipped,
    /// falling back to `CGWindowListCopyWindowInfo` when headless.
    public static func pidAt(_ p: CGPoint, excluding: Set<pid_t> = []) -> pid_t? {
        let appKitPoint = Displays.toAppKit(p)
        return resolveClickReceivingPID(
            excluding: excluding,
            windowAt: { below in NSWindow.windowNumber(at: appKitPoint, belowWindowWithWindowNumber: below) },
            windowInfo: liveWindowHitInfo,
            fallbackCG: {
                guard let info = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
                    return nil
                }
                let maxLayer = Int(CGWindowLevelForKey(.popUpMenuWindow))
                for w in info {
                    guard let layer = w[kCGWindowLayer as String] as? Int, layer >= 0, layer <= maxLayer,
                        ((w[kCGWindowAlpha as String] as? Double) ?? 1.0) > 0,
                        let pid = w[kCGWindowOwnerPID as String] as? pid_t, !excluding.contains(pid),
                        let b = w[kCGWindowBounds as String] as? [String: CGFloat]
                    else { continue }
                    let r = CGRect(x: b["X"] ?? 0, y: b["Y"] ?? 0, width: b["Width"] ?? 0, height: b["Height"] ?? 0)
                    if r.width >= 1, r.height >= 1, r.contains(p) { return pid }
                }
                return nil
            }
        )
    }

    /// The bounds of the topmost on-screen WindowServer window owned by `pid`
    /// covering `p` (up to `popUpMenuWindow` layer, including menus and popovers).
    public static func topWindowBounds(for targetPID: pid_t, at p: CGPoint) -> CGRect? {
        let appKitPoint = Displays.toAppKit(p)
        let maxLayer = Int(CGWindowLevelForKey(.popUpMenuWindow))
        return resolveTopWindowBounds(
            for: targetPID,
            at: p,
            maxLayer: maxLayer,
            windowAt: { below in NSWindow.windowNumber(at: appKitPoint, belowWindowWithWindowNumber: below) },
            windowInfo: liveWindowHitInfo,
            fallbackCG: {
                guard let info = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
                    return nil
                }
                for w in info {
                    guard let layer = w[kCGWindowLayer as String] as? Int, layer >= 0, layer <= maxLayer,
                        ((w[kCGWindowAlpha as String] as? Double) ?? 1.0) > 0,
                        let pid = w[kCGWindowOwnerPID as String] as? pid_t, pid == targetPID,
                        let b = w[kCGWindowBounds as String] as? [String: CGFloat]
                    else { continue }
                    let r = CGRect(x: b["X"] ?? 0, y: b["Y"] ?? 0, width: b["Width"] ?? 0, height: b["Height"] ?? 0)
                    if r.width >= 1, r.height >= 1, r.contains(p) { return r }
                }
                return nil
            }
        )
    }
}
