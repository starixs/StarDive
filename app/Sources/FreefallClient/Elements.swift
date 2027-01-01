import AppKit
import FreefallCore

/// Reads accessibility element snapshots for single-screen local guards and
/// folder-row inspection, re-reading one element before acting.
///
/// Privacy: password fields and what is under them are never exposed; elements
/// whose top-left is not on the shared display are skipped.
public enum ElementReader {
    /// Roles the model acts on directly (listed first).
    static let actionable: Set<String> = AXNode.textRoles.union(AXNode.pressRoles).union(["AXCell", "AXRow"])

    public static func snapshot(_ n: AXNode) -> ElementSnapshot? {
        snapshot(pid: n.pid, read: n.attributes)
    }

    /// Both table construction and execution call this afresh. Geometry,
    /// identity and enabled state travel together; no value or child is read.
    static func snapshot(pid: pid_t, read: ([String]) -> AXAttributes) -> ElementSnapshot? {
        let a = read([kAXRoleAttribute, kAXPositionAttribute, kAXSizeAttribute, kAXTitleAttribute,
                      kAXDescriptionAttribute, "AXPlaceholderValue", kAXIdentifierAttribute, kAXEnabledAttribute])
        let role = a.string(kAXRoleAttribute) ?? ""
        guard !role.isEmpty, let f = a.frame else { return nil }  // gone, or not on screen
        let name = [kAXTitleAttribute, kAXDescriptionAttribute, "AXPlaceholderValue", kAXIdentifierAttribute]
            .map { a.string($0) ?? "" }.joined(separator: "\u{1F}")
        return ElementSnapshot(role: role, name: name, frame: [Double(f.minX), Double(f.minY), Double(f.width), Double(f.height)],
                               enabled: a.enabled, pid: pid)
    }

    /// The numbered table for one frame: actionable and enabled first, at most `limit`.
    /// When `collectDeadline` and `snapshotDeadline` are provided, the tree walk and
    /// per-node snapshot phases receive separate bounded slices so hitting `collectDeadline`
    /// never starves snapshotting of already-collected controls.
    public static func table(of app: NSRunningApplication?, mapping: Mapping?, limit: Int = ElementOrdering.defaultLimit,
                             collectDeadline: TimeInterval? = nil, snapshotDeadline: TimeInterval? = nil,
                             allowedRoles: Set<String>? = nil,
                             now: () -> TimeInterval = { ProcessInfo.processInfo.systemUptime })
        -> (entries: [ElementEntry<AXNode>], truncated: Bool)
    {
        let (_, found) = AXSearch.collect(of: app, mapping: mapping, limit: limit * 3, maxNodes: 4000,
                                          trackRows: true, deadline: collectDeadline, allowedRoles: allowedRoles,
                                          now: now)
        let effectiveSnapshotDeadline = snapshotDeadline.map { max($0, now() + 0.015) } ?? collectDeadline
        return buildTable(
            from: found,
            limit: limit,
            snapshotDeadline: effectiveSnapshotDeadline,
            now: now,
            snapshot: { node in
                if let d = effectiveSnapshotDeadline {
                    let timeout = Float(min(0.05, max(0.005, d - now())))
                    return node.withMessagingTimeout(timeout) { snapshot(node) }
                }
                return snapshot(node)
            }
        )
    }

    static func buildTable<Ref>(
        from found: [(Ref, AXElementInfo, String?)],
        limit: Int = ElementOrdering.defaultLimit,
        snapshotDeadline: TimeInterval? = nil,
        now: () -> TimeInterval = { ProcessInfo.processInfo.systemUptime },
        snapshot: (Ref) -> ElementSnapshot?
    ) -> (entries: [ElementEntry<Ref>], truncated: Bool) {
        // Snapshot modal/dialog/layer controls first so a tight deadline never drops
        // foreground dialogs behind background page elements.
        var prioritized: [(Ref, AXElementInfo, String?)] = []
        prioritized.reserveCapacity(found.count)
        for item in found where item.1.layer != nil || item.1.dialog != nil {
            prioritized.append(item)
        }
        for item in found where item.1.layer == nil && item.1.dialog == nil {
            prioritized.append(item)
        }
        var entries: [ElementEntry<Ref>] = []
        entries.reserveCapacity(prioritized.count)
        var timedOut = false
        for (node, info, rowID) in prioritized {
            if let snapshotDeadline, now() >= snapshotDeadline {
                timedOut = true
                break
            }
            guard var snap = snapshot(node) else { continue }
            snap.rowID = rowID
            entries.append(ElementEntry(info: info, actionable: actionable.contains(info.role), snapshot: snap, ref: node))
        }
        let (numbered, cut) = ElementOrdering.numbered(entries, limit: limit)
        return (numbered, cut || timedOut || found.count >= limit * 3)
    }
}
