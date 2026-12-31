import Foundation

/// Input node representation for cross-platform 9-step AX tree pruning.
public struct AXTreeNode: Codable, Equatable, Sendable {
    public var role: String
    public var subrole: String?
    public var title: String?
    public var label: String?
    public var placeholder: String?
    public var help: String?
    public var value: String?
    public var layer: String?
    public var enabled: Bool?
    public var visible: Bool?
    public var secure: Bool?
    public var is_secure: Bool?
    public var password: Bool?
    public var rect: [Double]?
    public var children: [AXTreeNode]?

    public init(
        role: String,
        subrole: String? = nil,
        title: String? = nil,
        label: String? = nil,
        placeholder: String? = nil,
        help: String? = nil,
        value: String? = nil,
        layer: String? = nil,
        enabled: Bool? = nil,
        visible: Bool? = nil,
        secure: Bool? = nil,
        is_secure: Bool? = nil,
        password: Bool? = nil,
        rect: [Double]? = nil,
        children: [AXTreeNode]? = nil
    ) {
        self.role = role
        self.subrole = subrole
        self.title = title
        self.label = label
        self.placeholder = placeholder
        self.help = help
        self.value = value
        self.layer = layer
        self.enabled = enabled
        self.visible = visible
        self.secure = secure
        self.is_secure = is_secure
        self.password = password
        self.rect = rect
        self.children = children
    }
}

/// Canonical privacy-safe, 0..1000-normalized AX node.
/// Mirrors `src/freefall/stardive/ax_diff.py` and `clients/core/src/ax_diff.rs`.
public struct PrunedAXNode: Codable, Equatable, Sendable {
    public let role: String
    public let name: String
    public let value: String
    public let enabled: Bool
    public let layer: String
    public let x: Int
    public let y: Int

    public init(role: String, name: String, value: String, enabled: Bool, layer: String, x: Int, y: Int) {
        self.role = role
        self.name = name
        self.value = value
        self.enabled = enabled
        self.layer = layer
        self.x = x
        self.y = y
    }

    public var fingerprint: String {
        "\(role)|\(layer)|\(name.lowercased())"
    }

    public func formatLine(prefix: String, id: String) -> String {
        var parts = ["\(prefix)\(id)", role]
        if !name.isEmpty { parts.append(AXDiff.quote(name)) }
        if !value.isEmpty { parts.append("= \(AXDiff.quote(value))") }
        if !enabled { parts.append("(disabled)") }
        if !layer.isEmpty { parts.append("(in \(layer))") }
        parts.append("@\(x),\(y)")
        return parts.joined(separator: " ")
    }
}

public enum AXDiff {
    public static let defaultMaxNodes = 60
    public static let defaultMoveThresholdNorm = 12
    public static let maxFieldChars = 60

    private static let containerRoles: Set<String> = [
        "AXWindow", "AXApplication", "AXGroup", "AXScrollArea", "AXSplitGroup",
        "AXLayoutArea", "AXGenericElement", "AXWebArea", "AXList", "AXOutline",
        "AXTable", "AXToolbar", "AXTabGroup", "Pane", "Group", "Window", "Document",
    ]
    private static let layerRoles: [String: String] = [
        "AXMenu": "menu", "AXPopover": "popover", "AXSheet": "sheet", "AXDialog": "dialog",
    ]
    private static let layerSubroles: [String: String] = [
        "AXDialog": "dialog", "AXSystemDialog": "dialog",
        "AXApplicationDialog": "dialog", "AXApplicationAlertDialog": "dialog",
    ]
    private static let roleMap: [String: String] = [
        "AXButton": "button", "Button": "button",
        "AXCheckBox": "checkbox", "CheckBox": "checkbox",
        "AXRadioButton": "radio", "RadioButton": "radio",
        "AXMenuItem": "menuitem", "MenuItem": "menuitem",
        "AXMenuButton": "menubutton", "AXPopUpButton": "popup",
        "ComboBox": "combobox", "AXComboBox": "combobox",
        "AXLink": "link", "Hyperlink": "link",
        "AXTab": "tab", "TabItem": "tab",
        "AXTextField": "textfield", "Edit": "textfield", "field": "textfield",
        "AXTextArea": "textarea", "AXSearchField": "search",
        "AXSlider": "slider", "Slider": "slider",
        "AXSwitch": "switch", "AXDisclosureTriangle": "disclosure",
        "AXCell": "cell", "AXRow": "row",
        "AXStaticText": "text", "Text": "text",
    ]
    private static let interactiveRoles: Set<String> = [
        "button", "checkbox", "radio", "menuitem", "menubutton", "popup", "combobox",
        "link", "tab", "textfield", "textarea", "search", "slider", "switch",
        "disclosure", "cell", "row",
    ]
    private static let labelTargetRoles: Set<String> = [
        "textfield", "textarea", "search", "combobox", "checkbox", "radio",
        "switch", "slider", "popup",
    ]
    private static let staticTextRoles: Set<String> = ["AXStaticText", "Text"]

    static func cleanText(_ raw: String?, limit: Int = maxFieldChars) -> String {
        guard let raw, !raw.isEmpty else { return "" }
        var buf = ""
        buf.reserveCapacity(raw.count)
        for scalar in raw.unicodeScalars {
            if scalar.properties.generalCategory == .format { continue }
            if CharacterSet.controlCharacters.contains(scalar) || CharacterSet.newlines.contains(scalar) {
                buf.append(" ")
            } else {
                buf.unicodeScalars.append(scalar)
            }
        }
        let collapsed = buf.split(whereSeparator: \.isWhitespace).joined(separator: " ")
        return String(collapsed.prefix(limit))
    }

    static func quote(_ text: String) -> String {
        let escaped = text.replacingOccurrences(of: "\\", with: "\\\\")
            .replacingOccurrences(of: "\"", with: "\\\"")
        return "\"\(escaped)\""
    }

    private static func stripLinkURL(_ name: String) -> String {
        guard !name.isEmpty else { return "" }
        let low = name.lowercased()
        if low.contains("://") || low.hasPrefix("mailto:") {
            return ""
        }
        return name
    }

    private static func isSecure(_ node: AXTreeNode) -> Bool {
        if node.role == "AXSecureTextField" || node.subrole == "AXSecureTextField" { return true }
        return node.secure == true || node.is_secure == true || node.password == true
    }

    private static func layerOf(_ node: AXTreeNode) -> String {
        if let explicit = node.layer, ["menu", "popover", "sheet", "dialog"].contains(explicit) {
            return explicit
        }
        if let mapped = layerRoles[node.role] { return mapped }
        if let sub = node.subrole, let mapped = layerSubroles[sub] { return mapped }
        return ""
    }

    private static func canonicalRole(_ raw: String) -> String {
        if let mapped = roleMap[raw] { return mapped }
        let stripped = raw.hasPrefix("AX") ? String(raw.dropFirst(2)) : raw
        let lower = stripped.lowercased()
        return lower.isEmpty ? "control" : lower
    }

    private static func ownName(_ node: AXTreeNode) -> String {
        for candidate in [node.title, node.label, node.placeholder, node.help] {
            let cleaned = cleanText(candidate)
            if !cleaned.isEmpty { return cleaned }
        }
        return ""
    }

    private static func rectCenterNorm(_ rect: [Double]?, frameW: Int, frameH: Int) -> (Int, Int)? {
        guard let rect, rect.count == 4, frameW > 0, frameH > 0 else { return nil }
        guard rect.allSatisfy(\.isFinite) else { return nil }
        let (x, y, w, h) = (rect[0], rect[1], rect[2], rect[3])
        guard w > 0, h > 0 else { return nil }
        let cx = x + w / 2.0
        let cy = y + h / 2.0
        guard cx >= 0, cx <= Double(frameW), cy >= 0, cy <= Double(frameH) else { return nil }
        let nx = max(0, min(1000, Int((cx * 1000.0 / Double(frameW)).rounded(.toNearestOrEven))))
        let ny = max(0, min(1000, Int((cy * 1000.0 / Double(frameH)).rounded(.toNearestOrEven))))
        return (nx, ny)
    }

    public static func prune(
        _ root: AXTreeNode,
        frameWidth: Int,
        frameHeight: Int,
        maxNodes: Int = defaultMaxNodes
    ) -> [PrunedAXNode] {
        guard frameWidth > 0, frameHeight > 0, maxNodes > 0 else { return [] }
        var collected: [(Int, Int, Int, Int, Int, PrunedAXNode)] = []
        var order = 0

        @discardableResult
        func walk(_ node: AXTreeNode, inheritedLayer: String, pendingLabel: String) -> String {
            if isSecure(node) { return "" }
            if node.visible == false { return pendingLabel }

            let layer = layerOf(node).isEmpty ? inheritedLayer : layerOf(node)
            let children = node.children ?? []

            if containerRoles.contains(node.role) || layerRoles[node.role] != nil {
                var carry = ""
                for child in children {
                    carry = walk(child, inheritedLayer: layer, pendingLabel: carry)
                }
                return ""
            }

            if staticTextRoles.contains(node.role) {
                guard rectCenterNorm(node.rect, frameW: frameWidth, frameH: frameHeight) != nil else {
                    return pendingLabel
                }
                let text = ownName(node)
                return text.isEmpty ? cleanText(node.value) : text
            }

            guard let (nx, ny) = rectCenterNorm(node.rect, frameW: frameWidth, frameH: frameHeight) else {
                return ""
            }
            let role = canonicalRole(node.role)
            var name = ownName(node)
            if name.isEmpty, labelTargetRoles.contains(role), !pendingLabel.isEmpty {
                name = pendingLabel
            }
            if name.isEmpty {
                for child in children where !isSecure(child) && child.visible != false && staticTextRoles.contains(child.role) {
                    guard rectCenterNorm(child.rect, frameW: frameWidth, frameH: frameHeight) != nil else {
                        continue
                    }
                    let t = ownName(child).isEmpty ? cleanText(child.value) : ownName(child)
                    if !t.isEmpty {
                        name = t
                        break
                    }
                }
            }
            let rawName = name
            var val = cleanText(node.value)
            if role == "link" {
                let cleanLabel = stripLinkURL(name)
                name = cleanLabel.isEmpty ? "" : "[\(cleanLabel)](link)"
                val = ""
            }
            if !val.isEmpty, val == name { val = "" }
            if !interactiveRoles.contains(role), name.isEmpty, val.isEmpty {
                return ""
            }
            let enabled = node.enabled != false
            let pruned = PrunedAXNode(role: role, name: name, value: val, enabled: enabled, layer: layer, x: nx, y: ny)
            collected.append((layer.isEmpty ? 1 : 0, enabled ? 0 : 1, ny / 8, nx, order, pruned))
            order += 1

            var carry = ""
            for child in children where !isSecure(child) {
                let cText = ownName(child).isEmpty ? cleanText(child.value) : ownName(child)
                if staticTextRoles.contains(child.role), !cText.isEmpty, cText == rawName {
                    continue
                }
                carry = walk(child, inheritedLayer: layer, pendingLabel: carry)
            }
            return ""
        }

        walk(root, inheritedLayer: "", pendingLabel: "")
        collected.sort { lhs, rhs in
            (lhs.0, lhs.1, lhs.2, lhs.3, lhs.4) < (rhs.0, rhs.1, rhs.2, rhs.3, rhs.4)
        }
        return Array(collected.prefix(maxNodes).map(\.5))
    }
}

/// Session-scoped incremental diff tracker over `PrunedAXNode` snapshots.
public struct AXDiffTracker: Sendable {
    public let moveThresholdNorm: Int
    private var nextID: Int = 1
    private var previousOrder: [String] = []
    private var previous: [String: (id: String, node: PrunedAXNode)] = [:]

    public init(moveThresholdNorm: Int = AXDiff.defaultMoveThresholdNorm) {
        self.moveThresholdNorm = max(0, moveThresholdNorm)
    }

    public mutating func reset() {
        nextID = 1
        previousOrder.removeAll()
        previous.removeAll()
    }

    private func changed(_ old: PrunedAXNode, _ new: PrunedAXNode) -> Bool {
        if old.name != new.name || old.value != new.value || old.enabled != new.enabled || old.layer != new.layer {
            return true
        }
        return abs(old.x - new.x) > moveThresholdNorm || abs(old.y - new.y) > moveThresholdNorm
    }

    public mutating func update(_ nodes: [PrunedAXNode]) -> [String] {
        var counts: [String: Int] = [:]
        var nextOrder: [String] = []
        var nextState: [String: (id: String, node: PrunedAXNode)] = [:]
        var lines: [String] = []

        for node in nodes {
            let fp = node.fingerprint
            let idx = counts[fp, default: 0]
            counts[fp] = idx + 1
            let key = "\(fp)#\(idx)"
            nextOrder.append(key)
            if let prior = previous[key] {
                if changed(prior.node, node) {
                    nextState[key] = (prior.id, node)
                    lines.append(node.formatLine(prefix: "~", id: prior.id))
                } else {
                    // Retain last emitted coordinates so cumulative drift triggers an update.
                    nextState[key] = prior
                }
            } else {
                let cid = "c\(nextID)"
                nextID += 1
                nextState[key] = (cid, node)
                lines.append(node.formatLine(prefix: "+", id: cid))
            }
        }
        for key in previousOrder where nextState[key] == nil {
            if let removed = previous[key] {
                lines.append("-\(removed.id)")
            }
        }
        previousOrder = nextOrder
        previous = nextState
        return lines
    }
}
