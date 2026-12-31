import AppKit
import FreefallClient
import FreefallCore
import SwiftUI

/// Compact input and status, shared with the offscreen renderer.
struct AgentIsland: View {
    @ObservedObject var session: IslandSession
    @ObservedObject var state: AppState
    @FocusState private var typing: Bool
    @Environment(\.onboardingStatic) private var still
    @ViewState private var panelDragActive = false
    init(session: IslandSession) {
        self.session = session
        self.state = session.state
    }

    init(state: AppState, preview: IslandPhase = .ready) {
        self.init(session: IslandSession(state: state, preview: preview))
    }

    var statusText: (String, Color) {
        switch state.status {
        case .off: return ("Not connected", P.ink3)
        case .connecting: return ("Connecting", P.hold)
        case .unreachable: return ("Not reachable", P.danger)
        case .connected:
            if let warning = state.menuBarMicWarning { return (warning, P.danger) }
            if state.usesSeedModel && !state.arkFrameReady { return ("Waiting for screen", P.hold) }
            let s = state.menuBarActivity.displayLabel
            return s == .idle ? ("Ready", P.success) : (s.word, s.dot)
        }
    }

    private var phase: IslandPhase { session.pillPhase }
    var body: some View {
        let shape = RoundedRectangle(cornerRadius: !session.showsStarterRow ? 28 : 22, style: .continuous)
        ZStack {
            if phase == .invitation || phase == .finished {
                HStack(spacing: 10) {
                    markSlot
                    if phase == .invitation {
                        if state.usesUnifiedIsland {
                            wakeHint
                        } else if state.shortcutNote == nil {
                            shortcut
                        } else {
                            Button(tr("检查说话快捷键", "Check talk shortcut")) { state.showSettings(.shortcuts) }
                                .buttonStyle(SeedActionLink())
                        }
                    } else { Text(message).font(T.headline).lineLimit(1) }
                    Spacer(minLength: 0)
                    if phase == .invitation { typeButton }
                    dismiss
                }
            } else if phase != .hidden {
                VStack(alignment: .leading, spacing: 8) {
                    headline
                    if session.showsStarterRow {
                        starterRow
                    }
                }
            }
        }
        .padding(.horizontal, 16).padding(.vertical, 10)
        .frame(width: session.size.width, height: session.size.height)
        .background {
            shape
                .fill(P.midnight)
                .contentShape(shape)
                .onTapGesture(count: 2) {
                    guard session.hasCustomPosition, phase != .typing else { return }
                    session.resetPosition?()
                }
        }
        .gesture(panelDragGesture, including: (phase == .typing || phase == .hidden) ? .subviews : .all)
        .overlay(shape.strokeBorder(phase == .invitation ? P.signal.opacity(0.66) : Color.white.opacity(0.19),
                                    lineWidth: phase == .invitation ? 1.1 : 0.75)
            .allowsHitTesting(false))
        .overlay(alignment: .topLeading) {
            if phase != .hidden && !inPlaceTyping {
                IslandMark(signal: session.signal, level: state.micBars,
                           background: P.midnight,
                           ink: .white,
                           still: still)
                    .offset(x: 16, y: session.showsStarterRow ? 15 : session.size.height / 2 - 13)
                    .allowsHitTesting(false)
            }
        }
        .clipShape(shape)
        .foregroundStyle(Color.white).tint(P.signal)
        .environment(\.colorScheme, .dark)
        .onHover { inside in
            session.hover(inside)
        }
        .onExitCommand {
            if case .approval(let c) = session.content { state.decline(c) }
            else if let editor = session.stopEditor { session.cancelStop(editor) }
            else if inPlaceTyping { session.toggleEditing() }
            else { session.send(state.canStop ? .stop : .dismiss) }
        }
        .onChange(of: phase, initial: true) { _, new in
            if new == .typing { DispatchQueue.main.async { typing = true } }
            if (new == .typing || new == .hidden) && panelDragActive {
                panelDragActive = false
                if new == .typing { session.dragEnd?() }
            }
        }
        .onChange(of: session.isPanelDragging) { _, active in
            if !active && panelDragActive { panelDragActive = false }
        }
        .accessibilityElement(children: .contain)
        .accessibilityLabel("StarDive Agent Island")
        .accessibilityValue(signalDescription)
        .onChange(of: session.signal) { _, _ in
            guard !still, phase != .approval, !signalDescription.isEmpty else { return }
            Announcer.shared.announce(signalDescription)
        }
    }

    private var signalDescription: String {
        switch session.signal {
        case .idle:
            return (phase == .listening && isPausedListening && !state.listening && !state.awaitingLiveStart)
                ? ListeningGuidance.pausedHeadline : ""
        case .listening, .waking: return listeningPrompt
        case .thinking: return tr("正在理解", "Thinking")
        case .working: return tr("正在执行", "Working")
        case .waiting:
            if state.waitingForDecision { return tr("等待确认", "Waiting for approval") }
            if state.turnProgress == .question { return tr("等你回答", "Waiting for your answer") }
            return phase == .listening ? listeningPrompt : tr("等待就绪", "Waiting")
        case .done: return tr("已完成", "Done")
        case .error: return tr("需要你处理", "Needs attention")
        }
    }

    private var markSlot: some View {
        Color.clear.frame(width: 28, height: 28).accessibilityHidden(true)
    }

    private var isPausedListening: Bool {
        !state.live && state.usesUnifiedIsland
    }

    private var isListeningBarContext: Bool {
        state.live || (isPausedListening && !state.listening && !state.awaitingLiveStart)
    }

    private var inPlaceTyping: Bool {
        phase == .typing && isListeningBarContext
    }

    @MainActor static func showsTaskStop(phase: IslandPhase, state: AppState) -> Bool {
        phase == .processing || phase == .working
            || state.current != nil
            || state.pendingDecision != nil
            || state.listening
            || state.awaitingLiveStart
            || !state.pendingText.isEmpty
    }

    @ViewBuilder private var wakeHint: some View {
        VStack(alignment: .leading, spacing: 2) {
            HStack(spacing: 8) {
                Text(ListeningGuidance.pausedHeadline)
                    .font(phase == .invitation ? T.headline : T.title)
                    .lineLimit(1).minimumScaleFactor(0.82)
                VoiceprintWave(active: false, level: nil, onDark: true, still: still)
            }
            if phase != .invitation {
                Text(pausedCaption)
                    .font(T.caption).foregroundStyle(P.ink2)
                    .lineLimit(1).minimumScaleFactor(0.85)
            }
        }
        .allowsHitTesting(false)
    }

    private var placeholder: String {
        tr("输入指令", "Type a command")
    }

    private var listeningPrompt: String {
        if state.awaitingLiveStart { return tr("正在连接，麦克风未开", "Connecting · Mic off") }
        if state.menuBarMicWarning != nil { return tr("未收到声音", "No microphone audio") }
        if state.live {
            if state.reconnectingVoice { return tr("语音重连中，请稍候", "Reconnecting voice") }
            if !state.liveReady { return tr("正在连接语音", "Starting voice") }
            if state.micBars == nil { return tr("等待收音", "Waiting for audio") }
            return tr("正在聆听", "Listening")
        }
        if session.heldToTalk && state.listening {
            return tr("松开发送", "Release to send")
        }
        return tr("正在听", "Listening")
    }

    private var message: String {
        switch session.content {
        case .text(let line): return line
        case .annotations(let ids): return tr("已标出 \(ids.count) 处", "\(ids.count) places marked")
        default: return state.barDetail
        }
    }

    private var shortcut: some View {
        HStack(spacing: 6) {
            if phase == .invitation || !SeedLanguage.chinese {
                Text(tr("按住", "Hold")).fixedSize()
            }
            SeedKeycap(text: state.companion.talk.display, lit: phase == .invitation)
            if phase == .invitation {
                Text(tr("说话", "to talk")).fixedSize()
            } else if SeedLanguage.chinese {
                Text("按住说话").fixedSize()
            }
        }.font(.system(size: 14, weight: .medium))
         .fixedSize().layoutPriority(1)
         .help(state.mode.note)
         .accessibilityElement(children: .ignore)
         .accessibilityLabel(tr("按住 \(state.companion.talk.words) 说话", "Hold \(state.companion.talk.words) to talk"))
    }

    private var headline: some View {
        HStack(spacing: 9) {
            if !inPlaceTyping { markSlot }
            switch phase {
            case .typing:
                let decision = session.decisionID
                let confirming = decision != nil
                let activeBinding = Binding(
                    get: { confirming ? state.confirmDraft : state.draft },
                    set: { session.updateDraft($0, for: decision) }
                )
                let activePlaceholder = confirming
                    ? (state.confirmInputHint ?? tr("输入「同意」确认，或「取消」拒绝", "Type \"yes\" to confirm or \"cancel\""))
                    : placeholder
                let empty = (confirming ? state.confirmDraft : state.draft)
                    .trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                if !confirming, let editor = session.stopEditor {
                    Text(tr("输入 stop ↵", "Type stop ↵")).font(T.callout).fixedSize()
                    StopTaskField(
                        submit: { session.submitStop($0, in: editor) },
                        cancel: { session.cancelStop(editor) }
                    )
                    .id(editor.id)
                    .frame(maxWidth: .infinity, maxHeight: 22)
                    icon("xmark", tr("返回任务", "Back to task")) { session.cancelStop(editor) }
                } else if inPlaceTyping {
                    HStack(spacing: 6) {
                        TextField(activePlaceholder, text: activeBinding)
                            .textFieldStyle(.plain)
                            .font(.system(size: 14))
                            .focused($typing)
                            .onSubmit { session.submit(for: decision) }
                            .id(decision)
                            .onAppear { typing = true }
                        Button { session.submit(for: decision) } label: {
                            Image(systemName: "arrow.up.circle.fill")
                                .font(.system(size: 20))
                                .foregroundStyle(empty ? P.ink3 : P.signal)
                        }
                        .buttonStyle(.plain)
                        .disabled(empty)
                        .accessibilityLabel(confirming ? tr("发送确认回复", "Send confirmation reply") : tr("发送指令", "Send command"))
                    }
                    .padding(.leading, 12).padding(.trailing, 7)
                    .frame(maxWidth: .infinity, minHeight: 36, maxHeight: 36)
                    .background(Color.white.opacity(0.08), in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                    .overlay(
                        RoundedRectangle(cornerRadius: 12, style: .continuous)
                            .strokeBorder(Color.white.opacity(0.16), lineWidth: 0.75)
                    )
                    if !confirming || state.pendingDecision?.voice == true { typeButton }
                    more
                } else {
                    TextField(activePlaceholder, text: activeBinding, axis: .vertical)
                        .textFieldStyle(.plain).lineLimit(1...2).font(.system(size: 15))
                        .focused($typing).onSubmit { session.submit(for: decision) }
                        .id(decision)
                        .onAppear { typing = true }
                    Button { session.submit(for: decision) } label: {
                        Image(systemName: "arrow.up.circle.fill").font(.system(size: 24))
                            .foregroundStyle(empty ? P.ink3 : P.accent)
                    }.buttonStyle(.plain).disabled(empty)
                        .accessibilityLabel(confirming ? tr("发送确认回复", "Send confirmation reply") : tr("发送指令", "Send command"))
                    more
                }
            case .ready:
                if state.usesUnifiedIsland {
                    wakeHint
                    Spacer(minLength: 0)
                } else {
                    if state.startingLocalService {
                        Text(tr("正在连接", "Connecting")).font(T.headline)
                    } else if state.shortcutNote == nil { shortcut }
                    else { Button(tr("更改快捷键", "Change shortcut")) { state.showSettings(.shortcuts) }.buttonStyle(SeedActionLink()) }
                    Spacer(minLength: 0)
                    icon("mic", tr("说一句话", "Talk")) { session.send(.tapSpeech) }
                }
                typeButton
                more
            case .listening:
                let paused = isPausedListening && !state.listening && !state.awaitingLiveStart
                VStack(alignment: .leading, spacing: 2) {
                    HStack(spacing: 8) {
                        Text(paused ? ListeningGuidance.pausedHeadline : listeningPrompt)
                            .font(T.title).lineLimit(1).minimumScaleFactor(0.82)
                        if state.live || paused {
                            VoiceprintWave(active: state.live && state.liveReady && state.menuBarMicWarning == nil,
                                           level: state.micBars, onDark: true, still: still)
                        }
                    }
                    if session.corner?.phase == .approval {
                        Text(state.decisionHint)
                            .font(T.caption).foregroundStyle(P.ink2).lineLimit(1).minimumScaleFactor(0.85)
                    } else if paused {
                        Text(pausedCaption)
                            .font(T.caption).foregroundStyle(P.ink2).lineLimit(1).minimumScaleFactor(0.85)
                    } else if state.live && state.liveReady && (state.micBars != nil || state.hostedVoice) && state.menuBarMicWarning == nil {
                        Text(state.turnProgress == .done || state.turnProgress == .question
                             ? signalDescription
                             : state.liveConfirmationNote ?? ListeningGuidance.listeningCaption)
                            .font(T.caption).foregroundStyle(P.ink2).lineLimit(1).minimumScaleFactor(0.85)
                    }
                }
                .allowsHitTesting(false)
                Spacer(minLength: 0)
                if state.live || paused {
                    typeButton
                    more
                } else if state.listening && !session.heldToTalk {
                    icon("stop.circle.fill", tr("说完直接执行", "Finish speaking and run")) { session.send(.endSpeech) }
                }
            default:
                VStack(alignment: .leading, spacing: 3) {
                    HStack(spacing: 8) {
                        Text(state.waitingForDecision ? tr("等待确认", "Waiting for confirmation")
                            : session.signal == .error || session.signal == .done ? signalDescription
                            : session.signal == .waiting ? tr("等待就绪", "Waiting")
                            : session.signal == .thinking ? tr("正在理解", "Processing")
                            : tr("正在执行", "Working")).font(T.title)
                        if state.live && state.liveReady && state.menuBarMicWarning == nil {
                            VoiceprintWave(active: true, level: state.micBars, onDark: true, still: still)
                        } else if isPausedListening {
                            VoiceprintWave(active: false, level: nil, onDark: true, still: still)
                        }
                    }
                    if !message.isEmpty {
                        Text(message)
                            .font(T.callout).foregroundStyle(P.ink2).lineLimit(1).truncationMode(.middle)
                    }
                }
                .allowsHitTesting(false)
                Spacer(minLength: 0)
            }
            let taskStop = Self.showsTaskStop(phase: phase, state: state)
            let pausedInPlace = (phase == .listening || inPlaceTyping) && isPausedListening && !state.listening && !state.awaitingLiveStart
            let showResume = !state.live && state.usesUnifiedIsland && !state.listening && !state.awaitingLiveStart
                && !state.needsRaixisSignIn && (phase == .listening || inPlaceTyping || phase == .ready)
            if taskStop {
                if (phase == .working || phase == .processing), let task = session.typedStopTask {
                    icon("keyboard", tr("键入 stop 停止当前任务", "Type stop to stop this task")) {
                        session.openStopEditor(for: task)
                    }
                }
                if state.live {
                    pauseListeningButton
                } else if state.usesUnifiedIsland && !state.listening && !state.awaitingLiveStart && !state.needsRaixisSignIn {
                    resumeListeningButton
                }
                stopTaskButton
            } else if state.live {
                pauseListeningButton
            } else if pausedInPlace {
                resumeListeningButton
            } else {
                dismiss
                if showResume { resumeListeningButton }
            }
        }.frame(maxWidth: .infinity, minHeight: 32, alignment: .leading)
    }

    private var pauseListeningButton: some View {
        let savingReplay = state.testRun != nil
        let runningTask = state.hasActiveTask
        let keyHint = state.workingVoiceToggleShortcut.map { "（\($0.display)）" } ?? ""
        let keyHintEn = state.workingVoiceToggleShortcut.map { " (\($0.display))" } ?? ""
        let taskKeyHint = state.workingTaskToggleShortcut.map { "（\($0.display)）" } ?? ""
        let taskKeyHintEn = state.workingTaskToggleShortcut.map { " (\($0.display))" } ?? ""
        let help = savingReplay
            ? tr("仅静音麦克风。本机继续录制，点菜单栏红色计时器停止录制。", "Mute microphone only. To stop local recording, click the red menu bar timer.")
            : runningTask
            ? tr("暂停收音\(keyHint)，不影响正在执行的任务（点右侧停止按钮\(taskKeyHint)可终止任务）",
                 "Mute microphone\(keyHintEn); the running task keeps going (click Stop\(taskKeyHintEn) to end the task)")
            : tr("暂停收音\(keyHint)，不说话时静音可省 Token",
                 "Mute microphone\(keyHintEn) while silent")
        return Button {
            if state.live { session.toggleLive() }
        } label: {
            Image(systemName: "mic.fill")
                .font(.system(size: 12.5, weight: .semibold))
                .foregroundStyle(P.signal)
                .frame(width: 28, height: 28)
                .background(P.signal.opacity(0.16), in: Circle())
                .overlay(
                    Circle().strokeBorder(
                        P.signal.opacity(0.42),
                        lineWidth: 0.75
                    )
                )
                .overlay(alignment: .topTrailing) {
                    if savingReplay {
                        Circle().fill(P.danger).frame(width: 7, height: 7).offset(x: 1, y: -1)
                    }
                }
                .contentShape(Circle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(savingReplay ? tr("静音麦克风，本机继续录制", "Mute microphone and keep recording locally")
                            : tr("静音麦克风", "Mute microphone"))
        .accessibilityHint(help)
        .help(help)
    }

    private var pausedCaption: String {
        let muteHint = state.workingVoiceToggleShortcut.map(\.display)
        if state.testRun != nil {
            return tr("本机仍在录制 · 点麦克风取消静音", "Recording locally · Click mic to unmute")
        }
        if state.pausedByIdleSilence {
            if let key = muteHint ?? (state.automaticIslandVoice ? state.workingPrimaryVoiceShortcut?.display : nil) {
                return tr("静默超时已静音 · \(key) 或点麦恢复", "Muted after silence · \(key) or click mic")
            }
            return tr("静默超时已静音 · 点麦克风恢复", "Muted after silence · Click mic to unmute")
        }
        if let key = muteHint ?? (state.automaticIslandVoice ? state.workingPrimaryVoiceShortcut?.display : nil) {
            return tr("已静音省 Token · \(key) 或点麦恢复", "Muted · \(key) or click mic")
        }
        return ListeningGuidance.pausedCaption
    }

    private var resumeHelp: String {
        let keyHint = state.workingVoiceToggleShortcut.map { "（也可按 \($0.display)）" } ?? ""
        let keyHintEn = state.workingVoiceToggleShortcut.map { " (or press \($0.display))" } ?? ""
        if state.testRun != nil {
            return tr("取消静音并恢复传输。本机仍在录制。", "Unmute microphone and resume streaming. Local recording is still on.")
        }
        if state.hasActiveTask {
            return tr("恢复收音\(keyHint)，不影响正在执行的任务",
                      "Unmute microphone to resume voice input\(keyHintEn); the running task keeps going")
        }
        if state.automaticIslandVoice, let key = state.workingVoiceToggleShortcut ?? state.workingPrimaryVoiceShortcut {
            return tr("恢复收音，开启麦克风（也可按 \(key.display) 恢复）", "Unmute microphone (or press \(key.display))")
        }
        return ListeningGuidance.resumeHelp
    }

    private var resumeListeningButton: some View {
        Button {
            session.toggleLive()
        } label: {
            Image(systemName: "mic.slash.fill")
                .font(.system(size: 12.5, weight: .semibold))
                .foregroundStyle(P.danger.opacity(0.92))
                .frame(width: 28, height: 28)
                .background(P.danger.opacity(0.16), in: Circle())
                .overlay(
                    Circle().strokeBorder(
                        P.danger.opacity(0.42),
                        lineWidth: 0.75
                    )
                )
                .contentShape(Circle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(tr("取消静音", "Unmute microphone"))
        .accessibilityHint(resumeHelp)
        .help(resumeHelp)
    }

    private var stopTaskButton: some View {
        let taskKeyHint = state.workingTaskToggleShortcut.map { "（\($0.display)）" } ?? ""
        let taskKeyHintEn = state.workingTaskToggleShortcut.map { " (\($0.display))" } ?? ""
        return Button {
            session.send(.stop)
        } label: {
            RoundedRectangle(cornerRadius: 2.5, style: .continuous)
                .fill(P.danger.opacity(0.92))
                .frame(width: 10, height: 10)
                .frame(width: 28, height: 28)
                .background(P.danger.opacity(0.14), in: Circle())
                .overlay(
                    Circle().strokeBorder(
                        P.danger.opacity(0.38),
                        lineWidth: 0.75
                    )
                )
                .contentShape(Circle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(tr("停止任务", "Stop task"))
        .help(tr("仅停止当前任务\(taskKeyHint)，不影响静音状态（连按两次 Esc 可结束本轮）",
                 "Stop current task only\(taskKeyHintEn) without changing mic mute (press Esc twice to end turn)"))
    }

    private var starterRow: some View {
        HStack(spacing: 6) {
            Text(state.mode.title)
                .font(T.caption.weight(.medium))
                .foregroundStyle(Color.white.opacity(0.82))
                .help(state.mode.note)
                .fixedSize()
            ForEach(AppState.starterTasks) { item in
                Button {
                    guard session.stopEditor == nil else { return }
                    session.runStarter(item.prompt)
                } label: {
                    Text(item.title)
                        .font(.system(size: 12, weight: .medium))
                        .lineLimit(1)
                        .foregroundStyle(Color.white.opacity(0.92))
                        .padding(.horizontal, 10)
                        .frame(height: 26)
                        .background(Color.white.opacity(0.10), in: Capsule())
                        .overlay(Capsule().strokeBorder(Color.white.opacity(0.20), lineWidth: 0.75))
                        .contentShape(Capsule())
                }
                .buttonStyle(.plain)
                .accessibilityHint(state.mode.note)
                .help(item.prompt + "\n" + state.mode.note)
            }
            Spacer(minLength: 0)
            Button {
                state.dismissStarterCards()
            } label: {
                Image(systemName: "xmark")
                    .font(.system(size: 10, weight: .semibold))
                    .foregroundStyle(Color.white.opacity(0.56))
                    .frame(width: 22, height: 22)
                    .contentShape(Circle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel(tr("收起新手建议", "Dismiss starter suggestions"))
            .help(tr("不再显示新手建议", "Don't show starter suggestions"))
        }
        .frame(height: 28)
        .accessibilityElement(children: .contain)
    }

    private var panelDragGesture: some Gesture {
        DragGesture(minimumDistance: 5)
            .onChanged { _ in
                guard phase != .typing, phase != .hidden else { return }
                if !panelDragActive {
                    session.dragBegin?()
                    guard session.isPanelDragging else { return }
                    panelDragActive = true
                }
                session.dragMove?(NSEvent.mouseLocation)
            }
            .onEnded { _ in
                guard panelDragActive else { return }
                panelDragActive = false
                session.dragEnd?()
            }
    }

    private var more: some View {
        SeedMenu(alignment: .trailing, minWidth: 236, maxWidth: 312,
                 verticalGap: 21, sections: { moreMenuSections }) {
            if phase == .ready || (phase == .typing && !inPlaceTyping) {
                HStack(spacing: 3) {
                    Text(state.mode.title).font(.system(size: 12, weight: .medium))
                    Image(systemName: "chevron.down").font(.system(size: 8, weight: .bold))
                }.foregroundStyle(state.mode == .drive ? P.hold : P.ink2)
                    .frame(minHeight: 28)
            } else {
                Image(systemName: "ellipsis").font(.system(size: 14, weight: .semibold))
                    .foregroundStyle(P.ink2).frame(width: 28, height: 28)
            }
        }
        .fixedSize()
        .accessibilityLabel(tr("\(state.mode.title) · 更多操作", "\(state.mode.title) · More actions"))
        .help(state.mode.note)
    }

    var moreMenuSections: [SeedMenuSection] {
        let modeItems = InputMode.allCases.map { item -> SeedMenuItem in
            SeedMenuItem(
                id: "mode-\(item.rawValue)",
                title: item.title,
                detail: item.note,
                symbol: item.icon,
                isSelected: item == state.mode
            ) {
                if state.mode != item { state.mode = item }
            }
        }
        let target = state.shortSharingScope
        let scopeSection = SeedMenuSection([
            SeedMenuItem(
                id: "scope",
                title: tr("共享范围：\(target)", "Scope: \(target)"),
                symbol: "display"
            ) {
                state.showSettings(.privacy)
            }
        ])

        var actionItems: [SeedMenuItem] = []
        if state.live {
            actionItems.append(SeedMenuItem(id: "stop-live", title: tr("暂停聆听", "Pause listening"), symbol: "mic.slash") {
                if state.live { session.toggleLive() }
            })
        }
        if phase == .reply && !state.answerIsProblem {
            actionItems.append(SeedMenuItem(id: "draft", title: tr("放入草稿", "Edit as a draft"), symbol: "square.and.pencil",
                                            isDisabled: !state.draft.isEmpty) {
                state.useReplyAsDraft()
                session.send(.edit)
            })
            actionItems.append(SeedMenuItem(id: "insert", title: tr("插入到先前的输入框", "Insert into previous field"),
                                            symbol: "text.insert", isDisabled: state.canStop) {
                session.finishEditing()
                state.insertAnswer()
            })
        }
        if phase == .problem && state.answerIsProblem {
            actionItems.append(SeedMenuItem(id: "feedback", title: tr("反馈此问题", "Report issue"), symbol: "exclamationmark.bubble") {
                state.showFeedback(UserFeedback.Context(
                    source: .problem,
                    prefilledTitle: tr("桌面任务遇到问题", "Desktop task issue"),
                    prefilledProblem: state.answer,
                    prefilledMode: state.mode.rawValue
                ))
            })
            actionItems.append(SeedMenuItem(id: "report", title: tr("复制诊断报告", "Copy diagnostic report"), symbol: "doc.on.doc") {
                state.copyReport()
            })
        }
        let official = RaixisAccount.isRaixisOnly(edition: state.edition)
        actionItems.append(SeedMenuItem(
            id: "models",
            title: official ? tr("账号与语音…", "Account & voice…") : tr("模型与语音…", "Model & voice…"),
            symbol: official ? "person.crop.circle" : "waveform"
        ) {
            state.showSettings(.models)
        })
        if state.updateNote != nil {
            actionItems.append(SeedMenuItem(id: "update", title: tr("查看更新", "View update"), symbol: "arrow.down.circle") {
                state.openUpdate()
            })
        }

        var navItems = [
            SeedMenuItem(id: "history", title: tr("任务记录", "History"), symbol: "clock", action: state.showHistory),
            SeedMenuItem(id: "guide", title: tr("使用指南…", "Quick Guide…"), symbol: "book", action: state.showGuide),
            SeedMenuItem(id: "settings", title: tr("设置…", "Settings…"), symbol: "slider.horizontal.3") {
                state.showSettings(.general)
            },
        ]
        if session.hasCustomPosition {
            navItems.append(SeedMenuItem(
                id: "reset-position",
                title: tr("恢复默认位置", "Reset position"),
                symbol: "arrow.counterclockwise"
            ) {
                session.resetPosition?()
            })
        }
        if !state.live && !state.canStop && phase != .hidden {
            navItems.append(SeedMenuItem(id: "dismiss", title: tr("收起小岛", "Dismiss island"), symbol: "xmark") {
                session.send(.dismiss)
            })
        }
        let navSection = SeedMenuSection(navItems)
        let quitSection = SeedMenuSection([
            SeedMenuItem(id: "quit", title: tr("退出 StarDive", "Quit StarDive"), symbol: "power",
                         isDestructive: true, action: state.quitApp),
        ])
        return [SeedMenuSection(modeItems), scopeSection, SeedMenuSection(actionItems), navSection, quitSection]
    }

    @ViewBuilder private var typeButton: some View {
        if inPlaceTyping {
            Button { session.toggleEditing() } label: {
                Image(systemName: "keyboard")
                    .font(.system(size: 14, weight: .medium))
                    .foregroundStyle(P.signal)
                    .frame(width: 28, height: 28)
                    .background(P.signal.opacity(0.16), in: RoundedRectangle(cornerRadius: 8, style: .continuous))
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel(tr("返回聆听状态", "Back to listening"))
            .help(tr("返回聆听状态（Esc）", "Return to listening (Esc)"))
        } else {
            icon("keyboard", tr("打字", "Type instead")) { session.toggleEditing() }
        }
    }

    private var dismiss: some View {
        icon("xmark", tr("收起", "Dismiss")) { session.send(.dismiss) }
    }

    private func icon(_ symbol: String, _ name: String, action: @escaping () -> Void) -> some View {
        Button(action: action) { Image(systemName: symbol).font(.system(size: 15, weight: .medium)) }
            .buttonStyle(SeedIconButton(size: 28)).accessibilityLabel(name).help(name)
    }

}

/// A local one-line command, never bound to the user's draft. Keep the
/// complete backing string so pasted line breaks cannot turn into "stop".
private struct StopTaskField: NSViewRepresentable {
    let submit: (String) -> Void
    let cancel: () -> Void

    final class Field: NSTextView {
        var submit: ((String) -> Void)?
        var cancel: (() -> Void)?

        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            guard let window else { return }
            DispatchQueue.main.async { [weak self, weak window] in
                guard let self, let window, self.window === window, window.canBecomeKey else { return }
                window.makeFirstResponder(self)
            }
        }

        override func keyDown(with event: NSEvent) {
            // The input method gets its own Return and Escape first.
            guard !hasMarkedText() else { super.keyDown(with: event); return }
            switch event.keyCode {
            case 36, 76:  // Return / keypad Enter
                guard !event.isARepeat, event.modifierFlags.intersection([.command, .option, .control, .shift]).isEmpty
                else { return }
                submit?(string)
            case 53: cancel?()
            default: super.keyDown(with: event)
            }
        }
    }

    func makeNSView(context: Context) -> Field {
        let field = Field()
        field.isRichText = false
        field.isAutomaticTextReplacementEnabled = false
        field.isAutomaticSpellingCorrectionEnabled = false
        field.drawsBackground = false
        field.textColor = .white
        field.insertionPointColor = .white
        field.font = .systemFont(ofSize: 14)
        field.textContainer?.maximumNumberOfLines = 1
        field.textContainer?.lineBreakMode = .byTruncatingTail
        field.setAccessibilityLabel(tr("键入 stop 并按回车", "Type stop and press Return"))
        return field
    }

    func updateNSView(_ field: Field, context: Context) {
        field.submit = submit
        field.cancel = cancel
    }
}

private final class VoiceprintLiveState {
    var lastHeights: [Double] = VoiceprintWaveMath.pausedHeights
}

/// 5-bar voiceprint next to the island status title: ripples smoothly with mic
/// level while listening, and freezes at its exact pause-moment heights while
/// fading cleanly to gray when paused.
private struct VoiceprintWave: View {
    let active: Bool
    let level: Int?
    let onDark: Bool
    var still = false
    @Environment(\.accessibilityReduceMotion) private var reduced
    @ViewState private var liveState = VoiceprintLiveState()
    @ViewState private var frozenHeights: [Double]? = nil

    private var barColor: Color {
        if active {
            return onDark ? P.signal : P.accent
        }
        return onDark ? Color.white.opacity(0.34) : P.ink3.opacity(0.55)
    }

    var body: some View {
        let quiet = still || reduced || Theme.Motion.reduce
        Group {
            if active && !quiet {
                TimelineView(.animation(minimumInterval: 1 / 30)) { tick in
                    let heights = VoiceprintWaveMath.barHeights(
                        active: true, level: level, time: tick.date.timeIntervalSinceReferenceDate, still: false
                    )
                    renderBars(heights, record: true)
                }
            } else if active {
                renderBars(VoiceprintWaveMath.barHeights(active: true, level: level, time: 0, still: true), record: true)
            } else {
                renderBars(frozenHeights ?? VoiceprintWaveMath.pausedHeights, record: false)
            }
        }
        .frame(height: 16)
        .fixedSize()
        .animation(quiet ? nil : .easeOut(duration: 0.24), value: active)
        .onChange(of: active) { _, nowActive in
            if nowActive {
                frozenHeights = nil
            } else {
                frozenHeights = VoiceprintWaveMath.freeze(lastHeights: liveState.lastHeights)
            }
        }
        .accessibilityHidden(true)
    }

    private func renderBars(_ heights: [Double], record: Bool) -> some View {
        if record { liveState.lastHeights = heights }
        return HStack(spacing: 2.5) {
            ForEach(0..<heights.count, id: \.self) { index in
                Capsule()
                    .fill(barColor)
                    .frame(width: 2.5, height: max(3, CGFloat(heights[index]) * 14))
            }
        }
    }
}
