import AppKit
import Combine
import FreefallClient
import FreefallCore

/// The renderer can receive information or a request from the local approval
/// controller. Neither captions nor text from the model can turn into controls.
enum IslandContent: Equatable {
    case text(String)
    case outline(title: String, items: [String], revision: UInt64)
    case annotations([DrawItem.ID])
    case approval(BuddyModel.Confirm)

    var canDecide: Bool {
        if case .approval = self { return true }
        return false
    }
}

/// Extension points for input adapters and continuously updated readers.
/// Nothing registers these providers in the client yet.
protocol IslandInputSource {
    func start(deliver: @escaping (IslandInput) -> Void)
    func stop()
}

enum IslandInput: Equatable {
    case invoke, beginSpeech, tapSpeech, endSpeech, edit, stop, dismiss
}

protocol IslandReadingSource {
    associatedtype Document
    func updates(for taskID: String) -> AsyncStream<IslandRevision<Document>>
}

struct IslandRevision<Document> {
    let taskID: String
    let revision: UInt64
    let document: Document

    func supersedes(_ prior: Self?, for currentTask: String) -> Bool {
        guard taskID == currentTask else { return false }
        guard let prior, prior.taskID == taskID else { return true }
        return revision > prior.revision
    }
}

enum IslandPhase: String {
    case hidden, invitation, ready, typing, listening, processing, working, approval, reply, finished, problem

    var size: CGSize {
        switch self {
        case .hidden: return .zero
        case .invitation: return .init(width: 316, height: 56)
        case .ready: return .init(width: 368, height: 58)
        case .typing: return .init(width: 456, height: 64)
        case .listening: return .init(width: 348, height: 58)
        case .processing, .working: return .init(width: 416, height: 64)
        case .approval: return .init(width: 380, height: 268)
        case .reply: return .init(width: 486, height: 268)
        case .problem: return .init(width: 456, height: 198)
        case .finished: return .init(width: 356, height: 58)
        }
    }

    var timeout: TimeInterval? {
        switch self {
        case .invitation: return 9
        case .ready: return 12
        case .finished: return 2.4
        case .reply: return 14
        case .problem: return nil
        default: return nil
        }
    }
}

/// One lifetime for the menu item, hotkeys, microphone and session callbacks.
/// Listening, queued work and approvals stay visible even without keyboard focus.
final class IslandSession: ObservableObject {
    let state: AppState
    @Published private(set) var phase: IslandPhase = .hidden
    @Published private(set) var content: IslandContent?
    @Published private(set) var completion = ""
    private(set) var completionSignal: IslandSignal = .idle
    @Published private(set) var heldToTalk = false
    @Published private(set) var hasCustomPosition = false
    @Published private(set) var isPanelDragging = false
    var dragBegin: (() -> Void)?
    var dragMove: ((CGPoint) -> Void)?
    var dragEnd: (() -> Void)?
    var resetPosition: (() -> Void)?
    var overIsland: (CGPoint) -> Bool = { _ in false }
    var pointer: () -> CGPoint = { Displays.pointer }

    func setPanelDragging(_ active: Bool) {
        guard isPanelDragging != active else { return }
        isPanelDragging = active
        armTimeout()
    }

    func updateCustomPosition(_ custom: Bool) {
        if hasCustomPosition != custom { hasCustomPosition = custom }
    }

    private var observations = Set<AnyCancellable>()
    private var timeoutSuppressed = false
    var isTimeoutSuppressed: Bool { timeoutSuppressed }
    private(set) var armedTimeout: TimeInterval?
    /// Quiet delay before a paused listening island automatically tucks away.
    var pausedDismissDelay: TimeInterval = 6
    var isMenuOpen: () -> Bool = { MainActor.assumeIsolated { SeedDropdownCoordinator.shared.isOpen } }
    private var panelSize: CGSize = .zero
    private var adapter: IslandInputSource?
    private var generation = UUID()

    /// Show Day-1 clickable starter tasks beneath the idle/typing pill until
    /// the user has completed 3 tasks or dismissed the row.
    var showsStarterRow: Bool {
        stopEditor == nil && state.showsStarterCards
            && !state.needsRaixisSignIn
            && !state.live
            && !state.listeningPaused
            && (phase == .ready || phase == .typing || isPausedListeningPhase)
    }

    // A conversation can keep accepting input while its last question is visible.
    // Only a live local decision can supply the approval payload.
    struct Corner: Equatable {
        let phase: IslandPhase
        let content: IslandContent?
        let revision: UInt64
    }
    @Published private(set) var corner: Corner?
    private var dismissedCorner: Corner?
    private var lastCornerSize: CGSize = .zero

    var pillPhase: IslandPhase {
        switch phase {
        case .approval:
            if editing { return .typing }
            return state.live || state.usesUnifiedIsland ? .listening : .ready
        case .reply, .problem:
            return state.live || state.usesUnifiedIsland ? .listening : .ready
        default: return phase
        }
    }

    func closeCorner() {
        guard let corner, corner.phase != .approval else { return }
        self.corner = nil
        if corner.phase == .reply { state.surfaceStore.dismissEphemeral() }
        var dismissedContent = corner.content
        if corner.phase == .problem && state.answerRevision == corner.revision {
            state.dismissProblemNotice()
            // After clearing a detailed notice, refresh can fall back to the
            // shorter cause of the same failure. Dismiss that version too.
            if case .unreachable(let reason) = state.status {
                dismissedContent = .text(reason)
            } else if state.arkCaptureIssue == nil, state.overlay.model.state == .error {
                dismissedContent = .text(state.overlay.model.labelText)
            }
        }
        dismissedCorner = Corner(phase: corner.phase, content: dismissedContent, revision: state.answerRevision)
        hover(false)
        didChange(phase)
    }

    private func updateCorner(_ next: IslandPhase, _ payload: IslandContent?) {
        let card: Corner
        switch next {
        case .approval, .problem, .reply:
            card = Corner(phase: next, content: payload, revision: state.answerRevision)
        case .typing where state.answer != nil:
            // Do not tear down the editor to receive a reply or a capture error.
            let text = state.answerIsProblem ? state.problemDescription : state.answer
            card = Corner(phase: state.answerIsProblem ? .problem : .reply,
                          content: text.map(IslandContent.text), revision: state.answerRevision)
        default:
            if next == .hidden { dismissedCorner = nil }
            if corner != nil { corner = nil }
            return
        }
        // Dismissing a surface removes it from the store. A later card can reuse the same fallback text.
        let hasSurface = card.phase == .reply && state.surfaceStore.ephemeralSurface != nil
        guard hasSurface || card != dismissedCorner else { return }
        dismissedCorner = nil
        if corner != card { corner = card }
    }

    var size: CGSize {
        let phase = pillPhase
        var result = phase.size
        if phase == .ready && !state.automaticIslandVoice {
            // Account for longer mode names and custom shortcuts in the same row.
            let key = (state.companion.talk.display as NSString).size(withAttributes: [.font: NSFont.monospacedSystemFont(ofSize: 11.5, weight: .medium)]).width
            let mode = (state.mode.title as NSString).size(withAttributes: [.font: NSFont.systemFont(ofSize: 12, weight: .medium)]).width
            let hint = (tr("按住说话", "Hold") as NSString).size(withAttributes: [.font: NSFont.systemFont(ofSize: 14, weight: .medium)]).width
            result.width = min(500, max(result.width, ceil(237 + key + mode + hint)))
        } else if (phase == .listening || phase == .typing)
            && (state.live || state.usesUnifiedIsland) {
            result = CGSize(width: max(IslandPhase.listening.size.width, 412), height: IslandPhase.listening.size.height)
        }
        if showsStarterRow {
            result.width = max(result.width, SeedLanguage.chinese ? 468 : 524)
            result.height += 40
        }
        return result
    }

    /// Keep controls in view. Long replies and decisions scroll within the card.
    var cornerSize: CGSize {
        guard let corner else { return .zero }
        let phase = corner.phase
        var result = phase.size
        if phase == .reply && state.surfaceStore.ephemeralSurface == nil {
            result.width = 380
        }
        let text: String
        switch corner.content {
        case .approval(let decision): text = decision.question
        case .text(let body) where phase == .reply || phase == .problem: text = body
        case .outline(let title, let items, _) where phase == .reply:
            text = ([title] + items).joined(separator: "\n")
        default: return result
        }
        let style = NSMutableParagraphStyle()
        style.lineSpacing = 4
        let font = NSFont.systemFont(ofSize: 14)
        let measured = (text as NSString).boundingRect(
            with: NSSize(width: result.width - 46, height: result.height),
            options: [.usesLineFragmentOrigin, .usesFontLeading],
            attributes: [.font: font, .paragraphStyle: style])
        let optionRow: CGFloat = phase == .reply && !state.questionOptions.isEmpty ? 40 : 0
        if phase == .reply && state.surfaceStore.ephemeralSurface != nil {
            result.height = min(340, max(172, ceil(measured.height) + 124))
            return result
        }
        let chrome: CGFloat = phase == .problem ? 130 : 84 + optionRow
        result.height += optionRow
        result.height = min(result.height, max(116 + optionRow, ceil(measured.height) + chrome))
        return result
    }

    /// An adapter has no route to grant permission. Discard late callbacks
    /// after replacing or stopping a device.
    func attach(_ input: IslandInputSource?) {
        generation = UUID()
        adapter?.stop()
        adapter = input
        let token = generation
        input?.start { [weak self] intent in
            DispatchQueue.main.async {
                guard let self, self.generation == token else { return }
                self.send(intent)
            }
        }
    }
    private var timer: DispatchWorkItem?
    private var settle: DispatchWorkItem?
    private var refreshQueued = false
    private var hovering = false
    private var editing = false
    private var confirmEditing = false
    private var editingBeforeConfirm = false

    /// Separate from the normal draft. Neither closing nor submitting a
    /// stale editor can turn its text into a request for the next task.
    struct StopEditor: Equatable {
        let task: UUID
        let id = UUID()

        static func matches(_ raw: String) -> Bool {
            raw.utf8.allSatisfy { $0 < 128 }
                && raw.trimmingCharacters(in: CharacterSet(charactersIn: " \t")).lowercased() == "stop"
        }
    }

    @Published private(set) var stopEditor: StopEditor?

    // Rendering the island must not rediscover recipients or read configuration.
    // Check the full disclosure on opening and again on Return.
    var typedStopTask: UUID? {
        guard state.status == .connected, state.mode == .background, state.onboarded, !state.firstLook,
              !state.needsRaixisSignIn, !state.raixisSigningOut, !state.needsDisclosure, state.consent.accepted != nil,
              state.pendingText.isEmpty, !state.waitingForDecision, !state.listening, !state.awaitingLiveStart,
              state.questionOptions.isEmpty, state.turnProgress != .question, !state.reviewingReplay,
              !state.recordingOrSaving, !state.usesRaixis || state.raixisStatus.isSignedIn,
              let client = state.session, let session = state.brainSession, !session.isEmpty, client.sessionID == session,
              let target = client.typedStopTarget,
              state.current?.run == TaskBook.run(session: session, task: target.id) else { return nil }
        return target.activation
    }

    func openStopEditor(for task: UUID) {
        guard stopEditor == nil, typedStopTask == task, state.disclosureAccepted else { return }
        editing = false
        stopEditor = StopEditor(task: task)
        refresh()
    }

    func submitStop(_ raw: String, in editor: StopEditor) {
        guard phase == .typing, stopEditor == editor, StopEditor.matches(raw) else { return }
        guard typedStopTask == editor.task, state.disclosureAccepted else { cancelStop(editor); return }
        state.requestTypedStop(editor.task)
        cancelStop(editor)
    }

    func cancelStop(_ editor: StopEditor) {
        guard stopEditor == editor else { return }
        stopEditor = nil
        finishEditing()
        refresh()
    }

    private var presented = false
    private var invitation = false
    private var awaitingSpeech = false
    private var latestAnswerRevision: UInt64?
    private var latestSurfaceID: String?
    private var latestTask: String?
    private var lastProblem: String?
    struct DecisionID: Hashable {
        let id: String
        let start: Double

        init(_ decision: BuddyModel.Confirm) {
            id = decision.id
            start = decision.start
        }
    }

    var decisionID: DecisionID? { state.pendingDecision.map(DecisionID.init) }
    private var lastDecision: DecisionID?
    private var annotations: [String] = []
    private var wasBusy = false
    var finishEditing: () -> Void = {}
    var didChange: (IslandPhase) -> Void = { _ in }

    init(state: AppState, preview: IslandPhase? = nil) {
        self.state = state
        if let preview {
            phase = preview
            if preview == .approval, let c = state.pendingDecision { content = .approval(c) }
            else if let text = state.answer { content = .text(text) }
            updateCorner(preview, content)
            return
        }
        state.fallbackToTypingForMissingMicrophone = { [weak self] in
            guard let self else { return }
            self.presented = true
            self.invitation = false
            self.editing = true
            self.refresh()
        }
        state.onEscapePause = { [weak self] in
            guard let self else { return }
            if self.editing {
                self.editing = false
                self.finishEditing()
            }
            self.invitation = false
            self.cancelWait()
            self.schedule()
        }
        state.objectWillChange.sink { [weak self] _ in self?.schedule() }.store(in: &observations)
        state.surfaceStore.$ephemeralSurface.sink { [weak self] _ in self?.schedule() }.store(in: &observations)
        let model = state.overlay.model
        model.$state.removeDuplicates().sink { [weak self] _ in self?.schedule() }.store(in: &observations)
        // DrawingStore also publishes a 60 Hz clock. Only real board changes
        // are relevant to the island. Placement and erasure stay in the store.
        state.overlay.drawing.store.$board.sink { [weak self] board in
            let marks = board.items.filter { $0.spec.shape != .answer }.map(\.id)
            if self?.annotations != marks { self?.annotations = marks; self?.schedule() }
        }.store(in: &observations)
    }

    deinit { timer?.cancel(); settle?.cancel(); adapter?.stop() }

    func invite() {
        guard state.onboarded, phase == .hidden else { return }
        if !state.usesUnifiedIsland { invitation = true }
        presented = true
        refresh()
    }

    func send(_ input: IslandInput) {
        if input == .endSpeech && (!state.onboarded || state.pendingDecision != nil) {
            state.discardListening()
            refresh()
            return
        }
        guard state.onboarded else { return }
        if state.pendingDecision != nil && input != .stop {
            if input == .edit {
                presented = true
                invitation = false
                editing = true
                confirmEditing = true
            }
            refresh()
            return
        }
        if state.needsRaixisSignIn, [.invoke, .edit, .beginSpeech, .tapSpeech].contains(input) {
            dismissedCorner = nil
            invitation = false
            presented = true
            editing = false
            finishEditing()
            refresh()
            return
        }
        switch input {
        case .invoke:
            invitation = false
            presented = true
            if phase == .hidden || phase == .invitation {
                if !state.answerIsProblem { state.answer = nil }
                editing = !state.automaticIslandVoice && !state.draft.isEmpty && state.answer == nil
                completion = ""
                latestAnswerRevision = state.answerRevision
            }
            if !editing, !awaitingSpeech {
                if state.listeningPaused && state.canResumeFromInvoke {
                    state.clearListeningPause()
                }
                if state.canInvokeLive {
                    if !state.hasAvailableMicrophone() {
                        editing = state.answer == nil
                    } else {
                        prepareRequest()
                        if !state.invokeLive(fallbackWhenNoMicrophone: true) {
                            editing = true
                        }
                    }
                }
            }
        case .edit:
            if let task = typedStopTask {
                openStopEditor(for: task)
                return
            }
            state.cancelLiveStart()
            presented = true
            invitation = false
            editing = true
        case .tapSpeech where state.usesUnifiedIsland:
            toggleLive()
            return
        case .beginSpeech, .tapSpeech:
            state.cancelLiveStart()
            if state.live {
                if input == .beginSpeech { state.session?.stopSpeaking() }
                return
            }
            guard state.usesPushToTalkShortcut, !state.listening else { return }
            heldToTalk = input == .beginSpeech
            prepareRequest()
            state.startListening()
            if !state.listening && !state.live && !state.barDetail.isEmpty && state.answer == nil {
                state.showProblem(state.barDetail)
            }
        case .endSpeech:
            guard state.listening else { return }
            state.stopListening()
            if !state.answerIsProblem { waitForSpeech() }
        case .stop:
            stopEditor = nil
            state.stop()
            cancelWait()
            editing = false
            confirmEditing = false
            editingBeforeConfirm = false
            finishEditing()
            invitation = false
            let keepVisible = state.live || (state.listeningPaused && state.usesUnifiedIsland)
            presented = keepVisible
            wasBusy = false
            latestTask = nil
            completion = ""
            set(keepVisible ? .listening : .hidden)
            return
        case .dismiss:
            state.cancelLiveStart()
            guard !state.canStop, !state.waitingForDecision else { return }
            state.surfaceStore.dismissEphemeral()
            editing = false
            finishEditing()
            cancelWait()
            presented = false
            invitation = false
            set(.hidden)
            return
        }
        refresh()
    }

    func toggleEditing() {
        if let stopEditor {
            cancelStop(stopEditor)
        } else if editing {
            editing = false
            confirmEditing = false
            finishEditing()
            refresh()
        } else {
            send(.edit)
        }
    }

    func toggleLive() {
        wakeOrToggleVoice()
    }

    /// Unified voice toggle (Left Shift + Z or mic button):
    /// - idle/hidden -> summon island & open mic
    /// - active voice -> mute mic only (keeps running task; flushes just-spoken idle StarDive speech via server gates)
    /// - muted -> unmute mic only (never interrupts or restarts a running task)
    func wakeOrToggleVoice() {
        if state.live || state.awaitingLiveStart {
            state.pauseListening(keepTask: true)
        } else if state.needsRaixisSignIn {
            invitation = false
            presented = true
            editing = false
            finishEditing()
        } else {
            guard state.onboarded, !state.listening, !state.waitingForDecision, !state.wantsLive else { return }
            heldToTalk = false
            if !state.hasActiveTask { prepareRequest() }
            state.setLive(true)
        }
        refresh()
    }

    // A delayed edit or Return belongs only to the field that displayed this decision.
    private func acceptsInput(for displayed: DecisionID?) -> Bool {
        guard stopEditor == nil, displayed == decisionID,
              displayed == state.overlay.model.confirm.map(DecisionID.init) else { return false }
        if let displayed { return phase == .approval && confirmEditing && lastDecision == displayed }
        // A task may activate before the old ordinary field delivers Return.
        return phase != .approval && !confirmEditing && typedStopTask == nil
    }

    func updateDraft(_ text: String, for displayed: DecisionID?) {
        guard acceptsInput(for: displayed) else { return }
        if displayed != nil { state.confirmDraft = text }
        else { state.draft = text }
    }

    func submit() { submit(for: decisionID) }

    func submit(for displayed: DecisionID?) {
        guard acceptsInput(for: displayed) else { return }
        if displayed != nil {
            let reply = state.confirmDraft
            guard !reply.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return }
            let outcome = state.submitConfirmReply(reply)
            if outcome == .approved || outcome == .declined {
                editing = false
                confirmEditing = false
                finishEditing()
            } else {
                editing = true
                confirmEditing = true
            }
            refresh()
            return
        }
        let request = state.draft
        guard !request.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return }
        prepareRequest()
        state.ask(request)
        if state.draft.isEmpty { waitForSpeech() }
        else if state.answer == nil { editing = true }
        refresh()
    }

    func runStarter(_ prompt: String) {
        guard acceptsInput(for: nil) else { return }
        state.draft = prompt
        submit()
    }

    private func prepareRequest() {
        state.progress(.idle)
        presented = true
        editing = false
        invitation = false
        finishEditing()
        cancelWait()
        completion = ""
        latestAnswerRevision = nil
        latestSurfaceID = nil
        lastProblem = nil
        state.surfaceStore.dismissEphemeral()
        state.answer = nil
        state.answerIsProblem = false
        state.barDetail = ""
    }

    private func waitForSpeech() {
        cancelWait()
        awaitingSpeech = true
        let end = DispatchWorkItem { [weak self] in
            guard let self, awaitingSpeech else { return }
            awaitingSpeech = false
            if !state.canStop && state.answer == nil && state.arkCaptureIssue == nil {
                state.showProblem(tr("还没收到回音，请先检查连接。", "No response yet. Check your connection."))
            }
            refresh()
        }
        settle = end
        DispatchQueue.main.asyncAfter(deadline: .now() + 8, execute: end)
    }

    private func cancelWait() {
        awaitingSpeech = false
        settle?.cancel()
        settle = nil
    }

    func hover(_ inside: Bool) {
        hovering = inside
        if inside { timer?.cancel() } else { armTimeout() }
    }

    private var shouldSuppressTimeout: Bool {
        if isPanelDragging { return true }
        if phase == .reply {
            return state.turnProgress == .question || state.surfaceStore.ephemeralSurface != nil
        }
        return state.canStop
    }

    private var isPausedListeningPhase: Bool {
        phase == .listening && state.usesUnifiedIsland
            && !state.live && !state.listening && !state.awaitingLiveStart
    }

    private var currentTimeout: TimeInterval? {
        if phase == .reply && corner == nil {
            return state.listeningPaused && state.usesUnifiedIsland && !state.canStop ? pausedDismissDelay : nil
        }
        if isPausedListeningPhase { return pausedDismissDelay }
        return phase.timeout
    }

    func handleTimeout() {
        guard let expired = timer, !expired.isCancelled else { return }
        if isMenuOpen() { armTimeout(); return }
        // A new answer, card or error may have arrived before the scheduled refresh.
        refresh()
        guard timer === expired else { return }
        if phase == .reply && corner != nil { closeCorner() }
        else { send(.dismiss) }
    }

    private func armTimeout() {
        timer?.cancel()
        timer = nil
        timeoutSuppressed = shouldSuppressTimeout
        let delay = currentTimeout
        armedTimeout = delay
        guard !hovering, let delay, !timeoutSuppressed else { return }
        let timeout = DispatchWorkItem { [weak self] in self?.handleTimeout() }
        timer = timeout
        DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: timeout)
    }

    private func schedule() {
        guard !refreshQueued else { return }
        refreshQueued = true
        DispatchQueue.main.async { [weak self] in
            self?.refreshQueued = false
            self?.refresh()
        }
    }

    private func set(_ next: IslandPhase, _ payload: IslandContent? = nil) {
        let changed = phase != next
        let replaced = content != payload
        let priorCorner = corner
        let priorPill = pillPhase
        updateCorner(next, payload)
        if replaced { content = payload }
        if changed {
            phase = next
            if next == .hidden { hovering = false }
        }
        let nextPill = pillPhase
        if changed || priorPill != nextPill {
            state.setIslandTyping(nextPill == .typing)
        }
        let outputSize = cornerSize
        let pillSize = size
        if changed || priorPill != nextPill || panelSize != pillSize || lastCornerSize != outputSize || priorCorner?.phase != corner?.phase {
            panelSize = pillSize
            lastCornerSize = outputSize
            didChange(next)
        }
        if changed || replaced || priorCorner != corner || timeoutSuppressed != shouldSuppressTimeout || armedTimeout != currentTimeout {
            armTimeout()
        }
    }

    /// Resolve the real session after a batch of Published changes. No elapsed
    /// timer, transcript, prior task or view model can manufacture a success.
    func refresh() {
        if let editor = stopEditor {
            if typedStopTask == editor.task { set(.typing); return }
            stopEditor = nil
            finishEditing()
        }
        guard state.onboarded, !state.firstLook else { set(.hidden); return }
        if let decision = state.pendingDecision {
            let identity = DecisionID(decision)
            if lastDecision != identity {
                if !confirmEditing { editingBeforeConfirm = editing }
                lastDecision = identity
                if !decision.voice {
                    editing = true
                    confirmEditing = true
                } else {
                    editing = false
                    confirmEditing = false
                    finishEditing()
                }
            }
            presented = true
            invitation = false
            cancelWait()
            set(.approval, .approval(decision))
            return
        }
        lastDecision = nil
        if confirmEditing {
            confirmEditing = false
            editing = editingBeforeConfirm
            editingBeforeConfirm = false
            if !editing { finishEditing() }
        }
        let activity = state.menuBarActivity.displayLabel
        let current = state.current
        if let current {
            latestTask = current.id
            cancelWait()
        }
        let running = current != nil || activity == .working || state.waitingForDecision
        let thinking = activity == .thinking || !state.pendingText.isEmpty
        let speech = state.live || state.listening || state.awaitingLiveStart
        let busy = running || thinking || speech
        // A new turn can repeat the last reply verbatim after the island hides.
        let freshAnswer = state.answer != nil && state.answerRevision != latestAnswerRevision
        let activeSurface = state.surfaceStore.ephemeralSurface
        let freshSurface = activeSurface != nil && activeSurface?.id != latestSurfaceID
        let model = state.overlay.model
        let error = model.state == .error ? model.labelText : nil
        let newError = error != nil && error != lastProblem
        lastProblem = error
        let result = (freshAnswer && !state.answerIsProblem) || freshSurface
        let failureDuringUse = (freshAnswer || newError) && (wasBusy || (presented && !invitation))
        if result || failureDuringUse || busy {
            presented = true
            invitation = false
        }
        if freshAnswer || freshSurface || newError || running || activity == .thinking || state.arkCaptureIssue != nil { cancelWait() }
        if running || thinking { completion = "" }
        latestAnswerRevision = state.answerRevision
        if activeSurface == nil { latestSurfaceID = nil }
        if freshSurface { latestSurfaceID = activeSurface?.id }
        // A continuous microphone can outlive many turns. Consume each
        // result now, so muting later cannot replay the previous task.
        if wasBusy && !running && !thinking, let id = latestTask,
           let task = state.tasks.first(where: { $0.id == id }), task.state != "active" {
            completionSignal = task.historySignal
            completion = speech ? "" : task.statusTitle
            latestTask = nil
        }
        wasBusy = busy
        guard presented else { set(.hidden); return }
        if state.needsRaixisSignIn && !running && !thinking {
            let prompt: String
            switch state.raixisStatus {
            case .signingIn:
                prompt = tr("请在浏览器中完成锐识账号登录授权…", "Finish signing in to Raixis in your browser…")
            case .failed(let why):
                prompt = why
            case .signedOut, .unchecked, .signedIn:
                prompt = tr("请先登录锐识账号后再使用 StarDive。", "Sign in with your Raixis account to use StarDive.")
            }
            set(.problem, .text(prompt))
            return
        }
        if invitation { set(.invitation); return }
        if state.listening || state.awaitingLiveStart { set(.listening); return }
        if editing && !running && !thinking { set(.typing); return }
        if case .unreachable(let reason) = state.status, !running && !thinking {
            set(.problem, .text(state.answerIsProblem ? state.answer ?? reason : reason))
            return
        }
        if let issue = state.arkCaptureIssue, !issue.isEmpty, !running && !thinking {
            let text: String = switch issue {
            case ScreenCapturer.needsScreenRecording: AppState.screenPermissionMessage
            case ScreenCapturer.sharingStopped: AppState.screenStoppedMessage
            default: issue
            }
            set(.problem, .text(text))
            return
        }
        if state.answerIsProblem, let message = state.problemDescription { set(.problem, .text(message)); return }
        if let error, !error.isEmpty { set(.problem, .text(error)); return }
        if running || thinking {
            if state.turnProgress == .thinking && !state.waitingForDecision {
                set(.processing)
            } else if let step = current?.steps.last(where: { $0.status != .todo && $0.status != .failed }) {
                set(.working, .text(step.displayText))
            } else if !annotations.isEmpty {
                set(.working, .annotations(annotations))
            } else {
                set(running ? .working : .processing)
            }
            return
        }
        if let surface = state.surfaceStore.ephemeralSurface {
            set(.reply, .text(surface.surface.fallbackText))
        } else if let answer = state.answer, !answer.isEmpty {
            set(.reply, .text(answer))
        } else if state.live {
            set(.listening)
        } else if awaitingSpeech {
            set(.processing)
        } else if state.usesUnifiedIsland {
            set(.listening)
        } else if !completion.isEmpty {
            set(.finished, .text(completion))
        } else {
            set(.ready)
        }
    }
}
