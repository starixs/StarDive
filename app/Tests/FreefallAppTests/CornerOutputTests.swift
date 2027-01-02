import AppKit
@testable import FreefallClient
import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

@MainActor @Test func cornerOutputNeverExpandsTheBlackIsland() {
    _ = NSApplication.shared
    let state = onboardingState()
    state.onboarded = true
    state.status = .connected
    state.tasks = []
    state.live = true
    state.liveReady = true
    let island = IslandSession(state: state)
    island.refresh()
    let pill = island.size
    func check(_ phase: IslandPhase) {
        island.refresh()
        #expect(island.phase == phase)
        #expect(island.size == pill)
        #expect(NSHostingView(rootView: AgentIsland(session: island)).fittingSize == pill)
    }
    state.showAnswer("Which file?", question: true, options: ["one", "two"])
    check(.reply)
    state.showProblem(AppState.screenStoppedMessage, pane: .privacy)
    check(.problem)
    state.overlay.model.requestConfirm(id: "one", summary: "Send the draft?", countdown: 10)
    check(.approval)
    state.overlay.model.answerConfirm(false)
}

@MainActor @Test func cornerOutputRefusalKeepsSettingsClosedUntilExplicitAction() {
    let state = onboardingState()
    state.onboarded = true
    state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
    var opened = false
    state.showSettings = { _ in opened = true }
    let client = ClientSession(config: SessionConfig())
    state.session = client
    state.wire(client)
    state.status = .connected
    let island = IslandSession(state: state)
    island.send(.invoke)
    client.events.captureInterrupted(.permission)
    island.refresh()
    #expect(!opened)
    #expect(state.needsScreenPermissionHelp)
    #expect(island.phase == .problem)
    #expect(island.size.height <= 64)
}

@MainActor @Test func cornerOutputCloseIsIndependentAndFreshFailuresReappear() {
    let state = onboardingState()
    state.onboarded = true
    state.status = .connected
    state.tasks = []
    state.live = true
    let island = IslandSession(state: state)
    island.refresh()
    state.showProblem("Unavailable")
    island.refresh()
    #expect(island.corner?.phase == .problem)
    island.closeCorner()
    island.refresh()
    #expect(island.corner == nil && state.live && island.pillPhase == .listening)
    state.showProblem("Unavailable")
    island.refresh()
    #expect(island.corner?.phase == .problem)
    state.showAnswer("Which one?", question: true)
    island.refresh()
    island.send(.edit)
    #expect(island.pillPhase == .typing && island.corner?.content == .text("Which one?"))
    island.closeCorner()
    #expect(island.pillPhase == .typing && island.corner == nil)
}

@MainActor @Test(arguments: ["card_1", "card_2"])
func cornerOutputAcceptsAnotherSurfaceWithTheSameFallback(_ nextID: String) {
    let state = onboardingState()
    state.onboarded = true
    state.status = .connected
    state.live = true
    state.liveReady = true
    let island = IslandSession(state: state)
    state.surfaceStore.apply(SurfaceAppTests.ephemeralCardWire(id: "card_1"))
    island.refresh()
    #expect(island.corner?.phase == .reply)
    island.closeCorner()
    island.refresh()
    #expect(island.corner == nil && state.surfaceStore.ephemeralSurface == nil)

    state.surfaceStore.apply(SurfaceAppTests.ephemeralCardWire(id: nextID))
    island.refresh()
    #expect(state.surfaceStore.ephemeralSurface?.id == nextID)
    #expect(island.corner?.phase == .reply)
    #expect(island.isTimeoutSuppressed)
}

@MainActor @Test(arguments: [false, true])
func cornerOutputCanMoveAnOrdinaryReplyToAnEmptyDraft(_ live: Bool) throws {
    let state = onboardingState()
    state.onboarded = true
    state.status = .connected
    state.live = live
    let island = IslandSession(state: state)
    let view = AgentIsland(session: island)
    state.showAnswer("First line\nSecond line")
    island.refresh()
    let items = view.moreMenuSections.flatMap(\.items)
    let draft = try #require(items.first { $0.id == "draft" })
    #expect(!draft.isDisabled)
    #expect(!items.contains { $0.id == "insert" })
    draft.action()
    #expect(island.phase == .typing && state.draft == "First line\nSecond line")
    #expect(state.pendingText.isEmpty && state.live == live)
}

@MainActor @Test(arguments: ["dismiss", "replace", "repeat", "draft", "question", "surface", "error"])
func cornerOutputDraftItemCannotOutliveItsReply(_ change: String) throws {
    let state = onboardingState()
    state.onboarded = true
    state.status = .connected
    let island = IslandSession(state: state)
    let view = AgentIsland(session: island)
    state.showAnswer("Original")
    island.refresh()
    let draft = try #require(view.moreMenuSections.flatMap(\.items).first { $0.id == "draft" })
    switch change {
    case "dismiss": island.closeCorner()
    case "replace": state.showAnswer("New")
    case "repeat": state.showAnswer("Original")
    case "draft": state.draft = "Unsent"
    case "question": state.showAnswer("Which one?", question: true)
    case "surface": state.surfaceStore.apply(SurfaceAppTests.ephemeralCardWire())
    default: state.showProblem("Unavailable")
    }
    draft.action()
    island.refresh()
    #expect(state.draft == (change == "draft" ? "Unsent" : ""))
    #expect(island.phase != .typing && state.pendingText.isEmpty)
    let current = view.moreMenuSections.flatMap(\.items).first { $0.id == "draft" }
    if change == "draft" { #expect(current?.isDisabled == true) }
    if ["dismiss", "question", "surface", "error"].contains(change) { #expect(current == nil) }
}

@MainActor @Test func cornerOutputNeverOverlapsPillEvenOnSmallDisplay() {
    for width: CGFloat in [720, 1280, 1920] {
        let display = NSRect(x: -width, y: 20, width: width, height: 560)
        let pill = IslandPanel.position(size: CGSize(width: 412, height: 58), visible: display)
        let card = CornerAnswerPanel.position(size: CGSize(width: 486, height: 268), visible: display, pill: pill)
        #expect(!card.intersects(pill))
        #expect(display.contains(card))
        #expect(card.maxX == display.maxX - PinnedSurfaceController.marginRight)
    }
}

@MainActor @Test func cornerOutputScreenFailureOffersRecoveryWithoutReplay() {
    let state = onboardingState()
    state.onboarded = true
    state.status = .connected
    state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
    let client = ClientSession(config: SessionConfig())
    state.session = client
    state.wire(client)
    let island = IslandSession(state: state)
    island.send(.invoke)
    client.events.error(ErrorEvent(code: "stopped", message: "Task stopped: the app stopped sending the screen: screen capture failed"))
    island.refresh()
    #expect(island.corner?.phase == .problem && state.offersReconnect)
    var starts = 0
    state.ensureBrain = { _, _ in starts += 1 }
    state.retryArkAccess()
    island.refresh()
    #expect(starts == 1 && state.pendingText.isEmpty && state.answer == nil && island.corner == nil)
}

@MainActor @Test func cornerOutputApprovalPausesTheOldAnswerWithoutDeletingIt() throws {
    let state = onboardingState()
    state.onboarded = true
    state.status = .connected
    let store = state.overlay.drawing.store
    let card = DrawItem(spec: DrawSpec(shape: .answer, text: "Previous answer"),
                        place: DrawPlacement(rect: .zero), start: BuddyModel.now)
    try store.add(card)
    let island = IslandSession(state: state)
    let panel = CornerAnswerPanel(session: island)
    defer { panel.orderOut(nil); panel.close() }
    let display = NSRect(x: -20000, y: -20000, width: 1400, height: 900)
    state.overlay.model.requestConfirm(id: "one", summary: "Approve?", countdown: 10)
    island.refresh()
    panel.sync(visible: display, pill: .zero)
    #expect(panel.isVisible && !panel.canBecomeKey && !panel.isKeyWindow)
    #expect(store.readingCovered && store.items.last?.id == card.id)
    #expect(store.visibleItems.isEmpty)
    let pinned = PinnedSurfaceController.topRightFrame(size: CGSize(width: 304, height: 80), visible: display)
    let adjusted = try #require(PinnedSurfaceController.avoidingAnswer(pinned, answer: state.surfaceStore.answerFrame, visible: display))
    #expect(adjusted.maxY < panel.frame.minY)
    island.closeCorner()
    #expect(island.corner?.phase == .approval)
    state.overlay.model.answerConfirm(false)
    island.refresh()
    panel.sync(visible: display, pill: .zero)
    #expect(!panel.isVisible && !store.readingCovered && store.visibleItems.last?.id == card.id)
    #expect(state.surfaceStore.answerFrame == nil)
}

@MainActor @Test func cornerOutputPermissionRecheckRequiresRealGrantsAndNeverReplays() {
    let state = onboardingState()
    state.onboarded = true
    state.status = .connected
    var granted = false
    state.readPermissions = { .init(screenRecording: granted, accessibility: true, microphone: .allowed) }
    let client = ClientSession(config: SessionConfig())
    state.session = client
    state.wire(client)
    state.pendingText = ["unsent"]
    var starts = 0
    state.ensureBrain = { _, _ in starts += 1 }
    client.events.captureInterrupted(.permission)
    state.recheckScreenAccess()
    #expect(starts == 0 && state.needsScreenPermissionHelp)
    granted = true
    state.recheckScreenAccess()
    #expect(starts == 1 && !state.needsScreenPermissionHelp)
    #expect(state.pendingText.isEmpty && state.draft == "unsent")
}

@MainActor @Test func cornerOutputDuringTypingPreservesDraftAndReportsFailure() {
    let state = onboardingState()
    state.onboarded = true
    state.status = .connected
    let island = IslandSession(state: state)
    island.send(.edit)
    state.draft = "continue"
    state.showProblem("Screen sharing stopped", pane: .privacy)
    island.refresh()
    #expect(island.corner?.content == .text("Screen sharing stopped"))
    #expect(island.pillPhase == .typing && state.draft == "continue")
    island.closeCorner()
    island.refresh()
    #expect(island.corner == nil && !state.answerIsProblem && state.draft == "continue")
}

@MainActor @Test func cornerOutputShortErrorFitsWithoutScrolling() throws {
    _ = NSApplication.shared
    let state = onboardingState()
    state.status = .off
    state.showProblem(AppState.screenStoppedMessage, pane: .privacy)
    let session = IslandSession(state: state, preview: .problem)
    let view = NSHostingView(rootView: CornerAnswer(session: session))
    let window = NSWindow(contentRect: NSRect(origin: NSPoint(x: -20000, y: -20000), size: session.cornerSize),
                          styleMask: [.borderless], backing: .buffered, defer: false)
    window.isReleasedWhenClosed = false
    defer { window.close() }
    window.contentView = view
    view.layoutSubtreeIfNeeded()
    func scroll(in node: NSView) -> NSScrollView? {
        if let scroll = node as? NSScrollView { return scroll }
        return node.subviews.compactMap { scroll(in: $0) }.first
    }
    let body = try #require(scroll(in: view))
    let text = try #require(body.documentView)
    #expect(body.contentSize.height >= 20)
    #expect(text.frame.height <= body.contentSize.height + 1)
}

@MainActor @Test func cornerOutputDismissesTheUnderlyingReasonUntilAnotherFailure() {
    let state = onboardingState()
    state.onboarded = true
    state.status = .unreachable("Transport unavailable")
    state.scheduleReconnect = { _, _ in }
    state.recover(after: "Transport unavailable")
    let island = IslandSession(state: state)
    island.send(.invoke)
    #expect(island.corner?.phase == .problem)
    island.closeCorner()
    island.refresh()
    #expect(island.corner == nil)
    state.status = .unreachable("Different failure")
    island.refresh()
    #expect(island.corner?.content == .text("Different failure"))
}
