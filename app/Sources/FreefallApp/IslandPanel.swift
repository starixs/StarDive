import AppKit
import Combine
import FreefallClient
import FreefallCore
import OSLog
import SwiftUI

extension InputMode {
    var arkTitle: String {
        switch self {
        case .drive: return tr("前台", "Drive")
        case .background: return tr("后台", "Background")
        }
    }

    var arkHint: String {
        switch self {
        case .drive: return tr("实际操作你的键鼠，移动鼠标可接管。", "Uses real input. Move the pointer to take over.")
        case .background: return tr("在共享屏幕后台操作应用，鼠标保持原位。", "Acts on apps on the shared screen while your pointer stays put.")
        }
    }
}

struct StopControl: View {
    var action: () -> Void
    var body: some View {
        Button(action: action) {
            HStack(spacing: 5) {
                RoundedRectangle(cornerRadius: 2).frame(width: 8, height: 8)
                Text(tr("停止", "Stop")).font(T.label)
            }
            .padding(.horizontal, 10).frame(height: 28).foregroundStyle(P.danger)
            .background(P.negative, in: RoundedRectangle(cornerRadius: 6))
        }
        .buttonStyle(.plain).help(tr("停止当前任务。连按两次 Esc 可同时暂停聆听", "Stop this task. Press Esc twice to also pause listening."))
        .accessibilityLabel(tr("停止任务", "Stop task"))
    }
}

/// The input pill and its non-activating answer card follow one session and display.
final class CornerAnswerPanel: PinnedSurfacePanel {
    let session: IslandSession

    init(session: IslandSession) {
        self.session = session
        super.init(rootView: AnyView(CornerAnswer(session: session)))
        title = "StarDive Answer"
        isMovableByWindowBackground = false
        (contentView as? FirstMouseHostingView<AnyView>)?.sizingOptions = []
    }

    static func position(size: CGSize, visible: NSRect, pill: NSRect) -> NSRect {
        var rect = PinnedSurfaceController.topRightFrame(size: size, visible: visible)
        if rect.intersects(pill.insetBy(dx: -12, dy: -12)) {
            rect.origin.y = pill.minY - 12 - rect.height
        }
        return CommandBox.clamped(rect, to: visible)
    }

    func sync(visible: NSRect, pill: NSRect) {
        guard session.corner != nil else { orderOut(nil); return }
        session.state.overlay.drawing.store.setReadingCovered(true)
        let target = Self.position(size: session.cornerSize, visible: visible, pill: pill)
        session.state.surfaceStore.answerFrame = target
        setFrame(target, display: true)
        if !isVisible { orderFrontRegardless() }
        OwnWindows.setTakingClicks([Displays.toQuartz(target)], source: "corner_answer")
    }

    override func orderOut(_ sender: Any?) {
        session.state.surfaceStore.answerFrame = nil
        session.state.overlay.drawing.store.setReadingCovered(false)
        OwnWindows.setTakingClicks([], source: "corner_answer")
        super.orderOut(sender)
    }
}

/// Persists per-display island drag offsets (anchored to top edge and horizontal center)
/// and always clamps frames inside the current display's visible bounds.
final class IslandPlacement {
    struct Offset: Equatable {
        var centerX: CGFloat
        var topInset: CGFloat
    }

    static let defaultTopInset: CGFloat = 10
    static let snapThreshold: CGFloat = 8
    private static let storageKey = "islandDisplayOffsets"

    private let store: UserDefaults
    private var offsets: [String: Offset] = [:]

    init(store: UserDefaults) {
        self.store = store
        load()
    }

    static func displayKey(for screen: NSScreen) -> String {
        if let num = screen.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber {
            let id = CGDirectDisplayID(num.uint32Value)
            if let uuidRef = CGDisplayCreateUUIDFromDisplayID(id)?.takeRetainedValue(),
               let uuidStr = CFUUIDCreateString(nil, uuidRef) as String?, !uuidStr.isEmpty {
                return "uuid:\(uuidStr)"
            }
            let vendor = CGDisplayVendorNumber(id)
            let model = CGDisplayModelNumber(id)
            let serial = CGDisplaySerialNumber(id)
            if serial != 0 {
                return "edid:\(vendor):\(model):\(serial)"
            }
            if CGDisplayIsBuiltin(id) != 0 {
                return "builtin:\(vendor):\(model)"
            }
            return "unit:\(vendor):\(model):\(CGDisplayUnitNumber(id))"
        }
        return "name:\(screen.localizedName)"
    }

    func offset(for displayKey: String) -> Offset? {
        offsets[displayKey]
    }

    func hasCustomOffset(for displayKey: String) -> Bool {
        offsets[displayKey] != nil
    }

    func frame(size: CGSize, visible: NSRect, displayKey: String) -> NSRect {
        let offset = offsets[displayKey] ?? Offset(centerX: 0, topInset: Self.defaultTopInset)
        let raw = NSRect(
            x: (visible.midX + offset.centerX - size.width / 2).rounded(),
            y: (visible.maxY - offset.topInset - size.height).rounded(),
            width: size.width,
            height: size.height
        )
        return CommandBox.clamped(raw, to: visible)
    }

    func save(frame: NSRect, visible: NSRect, displayKey: String) {
        let clamped = CommandBox.clamped(frame, to: visible)
        let centerX = (clamped.midX - visible.midX).rounded()
        let topInset = (visible.maxY - clamped.maxY).rounded()
        if abs(centerX) <= Self.snapThreshold && abs(topInset - Self.defaultTopInset) <= Self.snapThreshold {
            offsets.removeValue(forKey: displayKey)
        } else {
            offsets[displayKey] = Offset(centerX: centerX, topInset: topInset)
        }
        persist()
    }

    func reset(for displayKey: String) {
        guard offsets.removeValue(forKey: displayKey) != nil else { return }
        persist()
    }

    private func load() {
        guard let raw = store.dictionary(forKey: Self.storageKey) as? [String: [String: Double]] else { return }
        for (key, pair) in raw {
            guard let cx = pair["cx"], let top = pair["top"], cx.isFinite, top.isFinite else { continue }
            offsets[key] = Offset(centerX: CGFloat(cx), topInset: CGFloat(top))
        }
    }

    private func persist() {
        if offsets.isEmpty {
            store.removeObject(forKey: Self.storageKey)
            return
        }
        var raw: [String: [String: Double]] = [:]
        for (key, value) in offsets {
            raw[key] = ["cx": Double(value.centerX), "top": Double(value.topInset)]
        }
        store.set(raw, forKey: Self.storageKey)
    }
}

final class IslandPanel: NSPanel {
    private static let log = Logger(subsystem: "com.starixs.StarDive", category: "Island")
    let session: IslandSession
    let placement: IslandPlacement
    private let answerPanel: CornerAnswerPanel
    private var transitionID = 0
    private var screenObserver: NSObjectProtocol?
    private var resignActiveObserver: NSObjectProtocol?
    private var activeSpaceObserver: NSObjectProtocol?
    private var dragEventMonitor: Any?
    private var dragStartMouse: CGPoint?
    private var dragStartOrigin: CGPoint?

    override var canBecomeMain: Bool { false }
    override var canBecomeKey: Bool { session.pillPhase == .typing }

    init(session: IslandSession) {
        self.session = session
        self.placement = IslandPlacement(store: session.state.defaults)
        answerPanel = CornerAnswerPanel(session: session)
        let host = FirstMouseHostingView(rootView: AgentIsland(session: session))
        host.sizingOptions = []
        super.init(contentRect: .init(origin: .zero, size: IslandPhase.invitation.size),
                   styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        title = "StarDive"
        level = .floating
        isOpaque = false
        backgroundColor = .clear
        contentView = host
        hasShadow = true
        isReleasedWhenClosed = false
        hidesOnDeactivate = false
        Self.log.debug("created phase=\(session.phase.rawValue, privacy: .public) readOnly=\(self.sharingType == .readOnly, privacy: .public)")
        collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .ignoresCycle]
        animationBehavior = .none
        session.overIsland = { [weak self] location in
            guard let self, isVisible else { return false }
            let point = Displays.toAppKit(location)
            return frame.contains(point) || (answerPanel.isVisible && answerPanel.frame.contains(point))
        }
        session.didChange = { [weak self] next in self?.transition(to: next) }
        session.finishEditing = { [weak self] in self?.finishEditing() }
        session.dragBegin = { [weak self] in self?.beginPanelDrag() }
        session.dragMove = { [weak self] mouse in self?.movePanelDrag(to: mouse) }
        session.dragEnd = { [weak self] in self?.endPanelDrag() }
        session.resetPosition = { [weak self] in self?.resetPanelPosition() }
        screenObserver = NotificationCenter.default.addObserver(
            forName: NSApplication.didChangeScreenParametersNotification, object: nil, queue: .main
        ) { [weak self] _ in
            MainActor.assumeIsolated {
                guard let self, self.isVisible, !self.session.isPanelDragging else { return }
                self.transition(to: self.session.phase)
            }
        }
        resignActiveObserver = NotificationCenter.default.addObserver(
            forName: NSApplication.didResignActiveNotification, object: nil, queue: .main
        ) { [weak self] _ in
            MainActor.assumeIsolated {
                guard let self, self.session.isPanelDragging else { return }
                self.endPanelDrag()
            }
        }
        activeSpaceObserver = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.activeSpaceDidChangeNotification, object: nil, queue: .main
        ) { [weak self] _ in
            MainActor.assumeIsolated {
                guard let self, self.session.isPanelDragging else { return }
                self.endPanelDrag()
            }
        }
    }

    deinit {
        if let screenObserver { NotificationCenter.default.removeObserver(screenObserver) }
        if let resignActiveObserver { NotificationCenter.default.removeObserver(resignActiveObserver) }
        if let activeSpaceObserver { NSWorkspace.shared.notificationCenter.removeObserver(activeSpaceObserver) }
        if let dragEventMonitor { NSEvent.removeMonitor(dragEventMonitor) }
        OwnWindows.setIslandFrame(nil)
        OwnWindows.setIslandKey(false)
    }

    override func becomeKey() {
        super.becomeKey()
        OwnWindows.setIslandKey(true)
    }

    override func resignKey() {
        super.resignKey()
        OwnWindows.setIslandKey(false)
    }

    override func setFrame(_ frameRect: NSRect, display flag: Bool) {
        super.setFrame(frameRect, display: flag)
        if isVisible && !ignoresMouseEvents {
            OwnWindows.setIslandFrame(Displays.toQuartz(frameRect))
        }
    }

    override func orderOut(_ sender: Any?) {
        stopDragEventMonitor()
        dragStartMouse = nil
        dragStartOrigin = nil
        session.setPanelDragging(false)
        answerPanel.orderOut(nil)
        OwnWindows.setIslandFrame(nil)
        OwnWindows.setIslandKey(false)
        super.orderOut(sender)
    }

    override func sendEvent(_ event: NSEvent) {
        switch event.type {
        case .keyDown, .keyUp, .flagsChanged, .leftMouseDown, .leftMouseUp, .rightMouseDown, .rightMouseUp:
            if InjectedInput.isOurs(event.cgEvent) { return }
        default: break
        }
        super.sendEvent(event)
    }

    func finishEditing() {
        endEditing(for: nil)
        makeFirstResponder(nil)
        if isKeyWindow { resignKey() }
    }

    static func position(size: CGSize, visible: NSRect) -> NSRect {
        CommandBox.clamped(NSRect(x: (visible.midX - size.width / 2).rounded(),
                                 y: visible.maxY - IslandPlacement.defaultTopInset - size.height,
                                 width: size.width, height: size.height), to: visible)
    }

    private func displayForPoint(_ point: CGPoint) -> NSScreen? {
        NSScreen.screens.first { $0.frame.contains(point) }
            ?? NSScreen.screens.first { s in
                let f = s.frame
                return point.x >= f.minX && point.x <= f.maxX && point.y >= f.minY && point.y <= f.maxY
            }
            ?? screen
            ?? NSScreen.main
    }

    private func startDragEventMonitor() {
        stopDragEventMonitor()
        dragEventMonitor = NSEvent.addLocalMonitorForEvents(matching: [.leftMouseUp, .keyDown]) { [weak self] event in
            if InjectedInput.isOurs(event.cgEvent) { return event }
            let shouldEnd = event.type == .leftMouseUp || (event.type == .keyDown && event.keyCode == 53)
            if shouldEnd {
                // Defer to next main runloop tick so SwiftUI's normal DragGesture.onEnded runs first;
                // if SwiftUI dropped the gesture end (e.g. Esc or interrupted drag), finalize cleanly here.
                DispatchQueue.main.async { [weak self] in
                    guard let self, self.session.isPanelDragging else { return }
                    self.endPanelDrag()
                }
            }
            return event
        }
    }

    private func stopDragEventMonitor() {
        if let monitor = dragEventMonitor {
            NSEvent.removeMonitor(monitor)
            dragEventMonitor = nil
        }
    }

    private func beginPanelDrag() {
        guard isVisible, !ignoresMouseEvents, session.phase != .hidden, session.phase != .typing else { return }
        let current = frame
        NSAnimationContext.runAnimationGroup { context in
            context.duration = 0
            animator().setFrame(current, display: false)
        }
        dragStartMouse = NSEvent.mouseLocation
        dragStartOrigin = current.origin
        session.setPanelDragging(true)
        startDragEventMonitor()
    }

    private func movePanelDrag(to mouse: CGPoint) {
        guard session.phase != .hidden, !ignoresMouseEvents,
              let startMouse = dragStartMouse, let startOrigin = dragStartOrigin else { return }
        let raw = NSRect(
            x: (startOrigin.x + mouse.x - startMouse.x).rounded(),
            y: (startOrigin.y + mouse.y - startMouse.y).rounded(),
            width: frame.width,
            height: frame.height
        )
        guard let display = displayForPoint(mouse) else { return }
        let clamped = CommandBox.clamped(raw, to: display.visibleFrame)
        setFrame(clamped, display: true)
        answerPanel.sync(visible: display.visibleFrame, pill: clamped)
    }

    private func endPanelDrag(animate: Bool = true) {
        stopDragEventMonitor()
        guard dragStartMouse != nil || session.isPanelDragging else { return }
        dragStartMouse = nil
        dragStartOrigin = nil
        session.setPanelDragging(false)
        guard isVisible, !ignoresMouseEvents, session.phase != .hidden else { return }
        let center = CGPoint(x: frame.midX, y: frame.midY)
        guard let display = displayForPoint(center) else { return }
        let key = IslandPlacement.displayKey(for: display)
        placement.save(frame: frame, visible: display.visibleFrame, displayKey: key)
        let target = placement.frame(size: session.size, visible: display.visibleFrame, displayKey: key)
        session.updateCustomPosition(placement.hasCustomOffset(for: key))
        answerPanel.sync(visible: display.visibleFrame, pill: target)
        OwnWindows.setIslandFrame(Displays.toQuartz(target))
        if animate, target != frame {
            let reduce = Theme.Motion.reduce
            NSAnimationContext.runAnimationGroup { context in
                context.duration = reduce ? 0 : 0.18
                context.timingFunction = CAMediaTimingFunction(controlPoints: 0.19, 0.94, 0.28, 1.0)
                animator().setFrame(target, display: true)
            }
        }
    }

    private func resetPanelPosition() {
        guard let display = screen ?? NSScreen.main else { return }
        let key = IslandPlacement.displayKey(for: display)
        placement.reset(for: key)
        session.updateCustomPosition(false)
        let target = placement.frame(size: session.size, visible: display.visibleFrame, displayKey: key)
        answerPanel.sync(visible: display.visibleFrame, pill: target)
        OwnWindows.setIslandFrame(Displays.toQuartz(target))
        let reduce = Theme.Motion.reduce
        NSAnimationContext.runAnimationGroup { context in
            context.duration = reduce ? 0 : 0.22
            context.timingFunction = CAMediaTimingFunction(controlPoints: 0.19, 0.94, 0.28, 1.0)
            animator().setFrame(target, display: true)
        }
    }

    private func transition(to next: IslandPhase) {
        Self.log.debug("transition phase=\(next.rawValue, privacy: .public)")
        if session.isPanelDragging {
            if next == .typing {
                endPanelDrag(animate: false)
            } else if next != .hidden {
                if let display = displayForPoint(CGPoint(x: frame.midX, y: frame.midY)) {
                    answerPanel.sync(visible: display.visibleFrame, pill: frame)
                }
                return
            }
        }
        transitionID += 1
        let request = transitionID
        let reduce = Theme.Motion.reduce
        if next == .hidden {
            stopDragEventMonitor()
            dragStartMouse = nil
            dragStartOrigin = nil
            session.setPanelDragging(false)
            answerPanel.orderOut(nil)
            finishEditing()
            ignoresMouseEvents = true
            OwnWindows.setIslandFrame(nil)
            NSAnimationContext.runAnimationGroup { context in
                context.duration = reduce ? 0 : 0.14
                animator().alphaValue = 0
            } completionHandler: { [weak self] in
                guard let self, transitionID == request, session.phase == .hidden else { return }
                orderOut(nil)
            }
            return
        }
        let atPointer = NSScreen.screens.first { $0.frame.contains(NSEvent.mouseLocation) }
        guard let display = (isVisible ? screen : atPointer) ?? NSScreen.main else { return }
        let key = IslandPlacement.displayKey(for: display)
        let target = placement.frame(size: session.size, visible: display.visibleFrame, displayKey: key)
        session.updateCustomPosition(placement.hasCustomOffset(for: key))
        answerPanel.sync(visible: display.visibleFrame, pill: target)
        let entering = !isVisible
        ignoresMouseEvents = false
        if entering {
            alphaValue = reduce ? 1 : 0
            let startWidth: CGFloat = next == .invitation ? 118 : 104
            let start = CommandBox.clamped(
                NSRect(x: (target.midX - startWidth / 2).rounded(),
                       y: target.maxY - 28,
                       width: startWidth, height: 28),
                to: display.visibleFrame)
            setFrame(reduce ? target : start, display: false)
            orderFrontRegardless()
        }
        OwnWindows.setIslandFrame(Displays.toQuartz(target))
        NSAnimationContext.runAnimationGroup { context in
            let firstReveal = entering && next == .invitation
            context.duration = reduce ? 0 : firstReveal ? 0.42 : (entering ? 0.30 : 0.22)
            context.timingFunction = firstReveal
                ? CAMediaTimingFunction(controlPoints: 0.16, 1.06, 0.28, 1.0)
                : CAMediaTimingFunction(controlPoints: 0.19, 0.94, 0.28, 1.0)
            animator().setFrame(target, display: true)
            animator().alphaValue = 1
        }
        if session.pillPhase == .typing {
            if session.shouldAutoFocusTyping { makeKey() }
        } else if isKeyWindow {
            finishEditing()
        }
    }
}
