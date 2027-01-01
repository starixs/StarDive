import AppKit
import FreefallCore

/// A single visible surface (`ax.controls` v2), bounded and dialog/sheet-inclusive,
/// never an unbounded application-wide enumeration on the wire.
struct VisibleControls {
    typealias Entry = ElementEntry<AXNode>
    static let maxControls = 40
    static let defaultBudgetSeconds: TimeInterval = 0.12
    static let allowedLayers: Set<String> = ["dialog", "sheet", "popover", "menu"]
    static let allowedRoles: Set<String> = [
        "AXButton", "AXLink", "AXTab", "AXDisclosureTriangle", "AXSearchField", "AXTextField", "AXTextArea",
        "AXMenuButton", "AXPopUpButton", "AXSwitch", "AXCheckBox", "AXRadioButton", "AXComboBox", "AXMenuItem",
    ]

    let entries: [Entry]
    let token = "ui_" + UUID().uuidString
    let created = ProcessInfo.processInfo.systemUptime

    static func question(_ text: String, _ rows: [AXElementInfo]) -> String? {
        guard text.hasPrefix("请选择目标 ") else { return nil }
        let parts = text.split(separator: " ").dropFirst()
        let items = parts.compactMap { part -> AXElementInfo? in
            guard part.first == "#", let index = Int(part.dropFirst()) else { return nil }
            return rows.first { $0.n == index }
        }
        guard items.count == parts.count, (1...3).contains(items.count) else { return nil }
        if items.count == 1 { return "你指的是「\(items[0].title ?? "")」吗？" }
        let horizontal = Set(items.map(\.x)).count == items.count
        let order = items.map { horizontal ? $0.x : $0.y }.sorted()
        let names = items.enumerated().map { i, item -> String in
            let v = horizontal ? item.x : item.y
            let position = v == order.first ? (horizontal ? "左" : "上") : v == order.last ? (horizontal ? "右" : "下") : "中"
            return "\(i + 1). \(position)「\(item.title ?? "")」"
        }
        return "你指的是哪个？" + names.joined(separator: "  ")
    }

    static func sanitizeDialog(_ raw: String?) -> String? {
        guard let raw else { return nil }
        let collapsed = raw.split(whereSeparator: \.isWhitespace).joined(separator: " ")
        guard !collapsed.isEmpty else { return nil }
        return String(collapsed.prefix(ElementContext.dialogLimit))
    }

    static func label(_ item: AXElementInfo) -> AXElementInfo? {
        guard allowedRoles.contains(item.role), item.enabled != false, item.w > 0, item.h > 0 else { return nil }
        if let layer = item.layer, !allowedLayers.contains(layer) { return nil }
        guard let name = [item.title, item.label, item.placeholder, item.help].compactMap({ $0 })
            .first(where: { !$0.trimmingCharacters(in: .whitespaces).isEmpty && $0.count <= 100 && !$0.contains(where: \.isNewline) })
        else { return nil }
        var info = AXElementInfo(role: item.role, title: name, label: item.label, placeholder: item.placeholder,
                                 x: item.x, y: item.y, w: item.w, h: item.h, n: item.n, help: item.help,
                                 dialog: sanitizeDialog(item.dialog), layer: item.layer)
        info.can_type = item.can_type
        return info
    }

    static func visible(_ ref: AXNode, _ snapshot: ElementSnapshot) -> Bool {
        guard let c = snapshot.center else { return false }
        let pt = CGPoint(x: c.x, y: c.y)
        guard !Executor.defaultHitsOwnFloatingWindow(pt) else { return false }
        let ownPID = ProcessInfo.processInfo.processIdentifier
        guard Apps.pidAt(pt, excluding: [ownPID]) == snapshot.pid else { return false }
        guard !ref.withMessagingTimeout(0.05, { ref.isSecure }) else { return false }
        let appNode = AXNode.application(pid: snapshot.pid)
        guard var hit = appNode.withMessagingTimeout(0.05, { appNode.element(at: pt) }) else { return false }
        for _ in 0..<4 {
            let step: (pid: pid_t, matched: Bool, next: AXNode?) = hit.withMessagingTimeout(0.05) {
                let p = hit.pid
                guard p == snapshot.pid else { return (p, false, nil) }
                if CFEqual(hit.element, ref.element) { return (p, true, nil) }
                guard !hit.isPressable, !hit.isText else { return (p, false, nil) }
                return (p, false, hit.parent)
            }
            guard step.pid == snapshot.pid else { return false }
            if step.matched { return true }
            guard let parent = step.next else { return false }
            hit = parent
        }
        return false
    }

    static func select<Ref>(
        rows: [ElementEntry<Ref>],
        previous: [ElementEntry<Ref>]?,
        maxControls: Int = maxControls,
        budgetSeconds: TimeInterval = defaultBudgetSeconds,
        now: () -> TimeInterval = { ProcessInfo.processInfo.systemUptime },
        isSame: (Ref, Ref) -> Bool,
        isVisible: (Ref, ElementSnapshot) -> Bool
    ) -> [ElementEntry<Ref>] {
        guard maxControls > 0 else { return [] }
        let start = now()
        var prioritized: [ElementEntry<Ref>] = []
        prioritized.reserveCapacity(rows.count)
        for row in rows where row.info.layer != nil || row.info.dialog != nil {
            prioritized.append(row)
        }
        for row in rows where row.info.layer == nil && row.info.dialog == nil {
            prioritized.append(row)
        }
        var entries: [ElementEntry<Ref>] = []
        entries.reserveCapacity(min(maxControls, prioritized.count))
        var usedUUIDs: Set<String> = []
        for var row in prioritized {
            if entries.count >= maxControls || now() - start >= budgetSeconds { break }
            let identifier = row.info.id ?? ""
            guard identifier.utf8.count <= 140 else { continue }
            guard let labeled = label(row.info), isVisible(row.ref, row.snapshot) else { continue }
            let priorUUID: String? = previous?.first { entry in
                guard isSame(entry.ref, row.ref),
                      entry.snapshot.rowID == row.snapshot.rowID,
                      entry.snapshot.name == row.snapshot.name,
                      entry.snapshot.role == row.snapshot.role,
                      entry.snapshot.dialog == row.snapshot.dialog,
                      entry.info.layer == labeled.layer,
                      let id = entry.info.id,
                      let sep = id.firstIndex(of: "|"),
                      sep > id.startIndex
                else { return false }
                let uuid = String(id[..<sep])
                return !usedUUIDs.contains(uuid)
            }.flatMap { entry in
                guard let id = entry.info.id, let sep = id.firstIndex(of: "|"), sep > id.startIndex else { return nil }
                return String(id[..<sep])
            }
            let refUUID = priorUUID ?? UUID().uuidString
            usedUUIDs.insert(refUUID)
            row.info = labeled
            row.info.id = refUUID + "|" + identifier
            row.info.n = entries.count + 1
            entries.append(row)
        }
        return entries
    }

    static func read(_ app: NSRunningApplication?, mapping: Mapping, previous: VisibleControls?,
                     maxControls: Int = maxControls,
                     budgetSeconds: TimeInterval = defaultBudgetSeconds) -> VisibleControls? {
        guard let app, app.processIdentifier != ProcessInfo.processInfo.processIdentifier else { return nil }
        let start = ProcessInfo.processInfo.systemUptime
        let collectDeadline = start + budgetSeconds * 0.45
        let snapshotDeadline = start + budgetSeconds * 0.72
        let totalDeadline = start + budgetSeconds
        // Split budget across tree walk, snapshotting, and hit-test verification so
        // hitting the tree-walk budget on large Electron/browser apps never starves
        // snapshotting or drops collected controls.
        let (rows, _) = ElementReader.table(
            of: app,
            mapping: mapping,
            limit: max(maxControls * 3, 120),
            collectDeadline: collectDeadline,
            snapshotDeadline: snapshotDeadline,
            allowedRoles: allowedRoles
        )
        let remainingBudget = max(0.015, totalDeadline - ProcessInfo.processInfo.systemUptime)
        let entries = select(
            rows: rows,
            previous: previous?.entries,
            maxControls: maxControls,
            budgetSeconds: remainingBudget,
            isSame: { CFEqual($0.element, $1.element) },
            isVisible: visible
        )
        return entries.isEmpty ? nil : VisibleControls(entries: entries)
    }
}
