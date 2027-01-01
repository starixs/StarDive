import AppKit
import Combine
import FreefallClient
import FreefallCore
import SwiftUI

/// Non-activating, screen-capture-excluded floating panel hosting pinned micro-surfaces
/// (such as locally ticking countdowns) stacked in the top-right corner of the active screen.
/// Users may drag it anywhere on screen; closing all pinned surfaces resets the custom anchor.
class PinnedSurfacePanel: NSPanel {
    override var canBecomeMain: Bool { false }
    override var canBecomeKey: Bool { false }

    var onFrameChanged: ((NSRect) -> Void)?
    private var agentPassThroughDepth = 0

    func applyMouseEventsPolicy() {
        ignoresMouseEvents = agentPassThroughDepth > 0
    }

    func setAgentPassThrough(_ active: Bool, probePoint: CGPoint?) -> Bool {
        if active {
            agentPassThroughDepth += 1
            applyMouseEventsPolicy()
            CATransaction.flush()
            return true
        } else {
            agentPassThroughDepth = max(0, agentPassThroughDepth - 1)
            applyMouseEventsPolicy()
            return true
        }
    }

    func isAgentPassThroughCommitted(probePoint: CGPoint?) -> Bool {
        guard isVisible, windowNumber > 0 else { return true }
        let candidate = probePoint.map(Displays.toAppKit)
        let appKitPoint = candidate.flatMap { frame.contains($0) ? $0 : nil } ?? NSPoint(x: frame.midX, y: frame.midY)
        return NSWindow.windowNumber(at: appKitPoint, belowWindowWithWindowNumber: 0) != windowNumber
    }

    init(rootView: AnyView, sharingType: NSWindow.SharingType = .none) {
        let host = FirstMouseHostingView(rootView: rootView)
        host.sizingOptions = [.intrinsicContentSize]
        super.init(
            contentRect: NSRect(origin: .zero, size: CGSize(width: 300, height: 64)),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        title = "StarDive Pinned Widgets"
        level = .floating
        isOpaque = false
        backgroundColor = .clear
        hasShadow = true
        isReleasedWhenClosed = false
        hidesOnDeactivate = false
        isMovableByWindowBackground = true
        if sharingType != .readOnly {
            self.sharingType = sharingType
        }
        collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .ignoresCycle]
        animationBehavior = .none
        contentView = host
    }

    override func sendEvent(_ event: NSEvent) {
        switch event.type {
        case .keyDown, .keyUp, .flagsChanged, .leftMouseDown, .leftMouseUp, .rightMouseDown, .rightMouseUp:
            if InjectedInput.isOurs(event.cgEvent) { return }
        default: break
        }
        super.sendEvent(event)
    }

    override func setFrame(_ frameRect: NSRect, display flag: Bool) {
        super.setFrame(frameRect, display: flag)
        guard let cls = object_getClass(self) as? NSWindow.Type,
              cls.isSubclass(of: PinnedSurfacePanel.self) else { return }
        if isVisible {
            onFrameChanged?(frameRect)
        }
    }
}

/// Hosts up to 3 pinned micro-surfaces stacked vertically in the top-right corner.
final class PinnedSurfaceController {
    private let store: SurfaceStore
    private var panel: PinnedSurfacePanel?
    private var cancellable: AnyCancellable?
    private var screenObserver: NSObjectProtocol?
    private var userDraggedOrigin: NSPoint?
    private var isProgrammaticMove = false

    static let panelWidth: CGFloat = 304
    static let marginRight: CGFloat = 16
    static let marginTop: CGFloat = 14

    init(store: SurfaceStore) {
        self.store = store
        self.cancellable = store.$pinnedSurfaces
            .combineLatest(store.$answerFrame.removeDuplicates())
            .receive(on: DispatchQueue.main)
            .sink { [weak self] entries, _ in
                self?.sync(entries: entries)
            }
        self.screenObserver = NotificationCenter.default.addObserver(
            forName: NSApplication.didChangeScreenParametersNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            guard let self, !self.store.pinnedSurfaces.isEmpty else { return }
            self.sync(entries: self.store.pinnedSurfaces)
        }
    }

    private var ownerToken: UInt { UInt(bitPattern: ObjectIdentifier(self)) }

    deinit {
        if let screenObserver { NotificationCenter.default.removeObserver(screenObserver) }
        OwnWindows.setTakingClicks([], source: "pinned_surfaces")
        OwnWindows.unregisterPassThrough(key: "pinned_surfaces", owner: UInt(bitPattern: ObjectIdentifier(self)))
    }

    static func topRightFrame(size: CGSize, visible: NSRect) -> NSRect {
        let x = (visible.maxX - marginRight - size.width).rounded()
        let y = (visible.maxY - marginTop - size.height).rounded()
        return CommandBox.clamped(NSRect(x: x, y: y, width: size.width, height: size.height), to: visible)
    }

    // Leave room for a decision or reply. The widget keeps running even if
    // a very short display cannot fit both panels.
    static func avoidingAnswer(_ frame: NSRect, answer: NSRect?, visible: NSRect) -> NSRect? {
        guard let answer, frame.intersects(answer) else { return frame }
        let below = frame.offsetBy(dx: 0, dy: answer.minY - 10 - frame.maxY)
        return visible.contains(below) ? below : nil
    }

    private func publishPinnedGeometry(_ panel: PinnedSurfacePanel, rect: NSRect) {
        let quartz = Displays.toQuartz(rect)
        OwnWindows.setTakingClicks([quartz], source: "pinned_surfaces")
        OwnWindows.registerPassThrough(
            key: "pinned_surfaces",
            owner: ownerToken,
            windowNumber: panel.windowNumber,
            frame: quartz,
            isCommitted: { [weak panel] probe in
                MainActor.assumeIsolated {
                    panel?.isAgentPassThroughCommitted(probePoint: probe) ?? true
                }
            }
        ) { [weak panel] active, probe in
            MainActor.assumeIsolated {
                panel?.setAgentPassThrough(active, probePoint: probe) ?? true
            }
        }
    }

    private func clearPinnedGeometry() {
        OwnWindows.setTakingClicks([], source: "pinned_surfaces")
        OwnWindows.unregisterPassThrough(key: "pinned_surfaces", owner: ownerToken)
    }

    private func sync(entries: [SurfaceStore.Entry]) {
        if entries.isEmpty {
            panel?.orderOut(nil)
            userDraggedOrigin = nil
            clearPinnedGeometry()
            return
        }
        let panel = ensurePanel()
        guard reposition(panel: panel) else {
            panel.orderOut(nil)
            clearPinnedGeometry()
            return
        }
        panel.applyMouseEventsPolicy()
        if !panel.isVisible {
            panel.orderFrontRegardless()
        }
        publishPinnedGeometry(panel, rect: panel.frame)
    }

    private func ensurePanel() -> PinnedSurfacePanel {
        if let panel { return panel }
        let view = PinnedSurfaceStackView(store: store)
        let created = PinnedSurfacePanel(rootView: AnyView(view))
        created.onFrameChanged = { [weak self, weak created] rect in
            guard let self else { return }
            if !self.isProgrammaticMove {
                self.userDraggedOrigin = rect.origin
            }
            if let created {
                self.publishPinnedGeometry(created, rect: rect)
            } else {
                OwnWindows.setTakingClicks([Displays.toQuartz(rect)], source: "pinned_surfaces")
            }
        }
        panel = created
        return created
    }

    private func reposition(panel: PinnedSurfacePanel) -> Bool {
        let atPointer = NSScreen.screens.first { $0.frame.contains(NSEvent.mouseLocation) }
        guard let display = (panel.isVisible ? panel.screen : atPointer) ?? NSScreen.main else { return false }
        panel.contentView?.layoutSubtreeIfNeeded()
        let fitting = panel.contentView?.fittingSize ?? CGSize(width: Self.panelWidth, height: 68)
        let size = CGSize(width: Self.panelWidth, height: max(56, min(420, ceil(fitting.height))))
        let frame: NSRect
        if let customOrigin = userDraggedOrigin {
            // Preserve the user's dragged top edge as cards stack or unstack.
            let oldTop = panel.frame.maxY > 0 ? panel.frame.maxY : (customOrigin.y + size.height)
            frame = CommandBox.clamped(
                NSRect(x: customOrigin.x, y: (oldTop - size.height).rounded(), width: size.width, height: size.height),
                to: display.visibleFrame
            )
        } else {
            frame = Self.topRightFrame(size: size, visible: display.visibleFrame)
        }
        guard let adjusted = Self.avoidingAnswer(frame, answer: store.answerFrame, visible: display.visibleFrame) else {
            return false
        }
        isProgrammaticMove = true
        panel.setFrame(adjusted, display: true)
        isProgrammaticMove = false
        return true
    }
}

struct PinnedSurfaceStackView: View {
    @ObservedObject var store: SurfaceStore

    var body: some View {
        VStack(alignment: .trailing, spacing: 10) {
            ForEach(store.pinnedSurfaces) { entry in
                let finished = entry.countdowns.values.contains { $0.isFinished }
                SurfaceView(entry: entry, store: store, compact: true)
                    .padding(.horizontal, 14)
                    .padding(.vertical, 11)
                    .frame(width: PinnedSurfaceController.panelWidth)
                    .background(finished ? P.warning : P.surface, in: RoundedRectangle(cornerRadius: 16, style: .continuous))
                    .overlay(
                        RoundedRectangle(cornerRadius: 16, style: .continuous)
                            .strokeBorder(finished ? P.hold.opacity(0.85) : P.hairlineStrong, lineWidth: finished ? 1.25 : 0.75)
                            .allowsHitTesting(false)
                    )
                    .shadow(color: P.shadowFloat, radius: 12, y: 4)
            }
        }
        .padding(4)
        .fixedSize(horizontal: true, vertical: true)
    }
}
