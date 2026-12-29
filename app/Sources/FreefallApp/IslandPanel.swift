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

final class IslandPanel: NSPanel {
    private static let log = Logger(subsystem: "com.starixs.StarDive", category: "Island")
    let session: IslandSession
    private let answerPanel: CornerAnswerPanel
    private var transitionID = 0
    private var screenObserver: NSObjectProtocol?

    override var canBecomeMain: Bool { false }
    override var canBecomeKey: Bool { session.phase == .typing }

    init(session: IslandSession) {
        self.session = session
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
        screenObserver = NotificationCenter.default.addObserver(
            forName: NSApplication.didChangeScreenParametersNotification, object: nil, queue: .main
        ) { [weak self] _ in
            MainActor.assumeIsolated {
                guard let self, self.isVisible else { return }
                self.transition(to: self.session.phase)
            }
        }
    }

    deinit {
        if let screenObserver { NotificationCenter.default.removeObserver(screenObserver) }
        OwnWindows.setIslandFrame(nil)
    }

    override func setFrame(_ frameRect: NSRect, display flag: Bool) {
        super.setFrame(frameRect, display: flag)
        if isVisible && !ignoresMouseEvents {
            OwnWindows.setIslandFrame(Displays.toQuartz(frameRect))
        }
    }

    override func orderOut(_ sender: Any?) {
        answerPanel.orderOut(nil)
        OwnWindows.setIslandFrame(nil)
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
                                 y: visible.maxY - 10 - size.height,
                                 width: size.width, height: size.height), to: visible)
    }

    private func transition(to next: IslandPhase) {
        Self.log.debug("transition phase=\(next.rawValue, privacy: .public)")
        transitionID += 1
        let request = transitionID
        let reduce = Theme.Motion.reduce
        if next == .hidden {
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
        let target = Self.position(size: session.size, visible: display.visibleFrame)
        answerPanel.sync(visible: display.visibleFrame, pill: target)
        let entering = !isVisible
        ignoresMouseEvents = false
        if entering {
            alphaValue = reduce ? 1 : 0
            let startWidth: CGFloat = next == .invitation ? 118 : 104
            let start = CommandBox.clamped(
                NSRect(x: (display.visibleFrame.midX - startWidth / 2).rounded(),
                       y: display.visibleFrame.maxY - 2 - 28,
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
        if next == .typing { makeKey() }
        else if isKeyWindow { finishEditing() }
    }
}
