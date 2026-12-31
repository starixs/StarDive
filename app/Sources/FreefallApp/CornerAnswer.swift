import AppKit
import FreefallClient
import FreefallCore
import SwiftUI

/// A second view of the same live session, not a replayable history entry.
/// Permission questions are read-only. The active conversation owns the reply.
struct CornerAnswer: View {
    @ObservedObject var session: IslandSession
    @ObservedObject var state: AppState
    @Environment(\.onboardingStatic) private var still
    @ViewState private var copiedReply = false

    init(session: IslandSession) {
        self.session = session
        self.state = session.state
    }

    private var phase: IslandPhase { session.corner?.phase ?? .hidden }
    private var message: String {
        if case .text(let body) = session.corner?.content { return body }
        if case .approval(let decision) = session.corner?.content { return decision.question }
        return ""
    }

    var body: some View {
        let shape = RoundedRectangle(cornerRadius: 12, style: .continuous)
        Group {
            if phase == .reply || phase == .problem || phase == .approval {
                VStack(alignment: .leading, spacing: 8) {
                    header
                    Rectangle().fill(P.hairline).frame(height: 1)
                    if phase == .reply, let surface = session.cornerSurface {
                        ScrollView {
                            SurfaceView(entry: surface, store: state.surfaceStore)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .padding(.top, 2)
                                .padding(.bottom, 6)
                        }
                        .scrollBounceBehavior(.basedOnSize)
                    } else {
                        reading
                    }
                    if phase == .reply && session.cornerSurface == nil && !state.questionOptions.isEmpty {
                        questionOptionRow
                    }
                    if phase == .problem {
                        problemActions
                    }
                }
            }
        }
        .padding(.horizontal, 16).padding(.vertical, 12)
        .frame(width: session.cornerSize.width, height: session.cornerSize.height)
        .background(P.surface, in: shape)
        .overlay(shape.strokeBorder(P.hairlineStrong, lineWidth: 1))
        .clipShape(shape)
        .foregroundStyle(P.ink).tint(P.accent)
        .onHover { session.hover($0) }
        .onExitCommand {
            if case .approval(let decision) = session.corner?.content { state.decline(decision) }
            else { session.closeCorner() }
        }
    }

    private var header: some View {
        HStack(spacing: 8) {
            if phase == .problem {
                Label(state.needsRaixisSignIn ? tr("登录锐识账号", "Sign in to Raixis") : tr("需要你处理", "Needs attention"),
                      systemImage: "exclamationmark.circle")
                    .foregroundStyle(P.danger)
            } else {
                SeedWordmark(size: 13)
                if phase == .approval || (state.turnProgress == .question && session.cornerSurface == nil) {
                    Text(tr("等你回答", "Waiting for your answer")).font(T.caption).foregroundStyle(P.ink2)
                }
            }
            Spacer(minLength: 0)
            if phase == .reply && session.cornerSurface == nil {
                if let note = state.answerNote ?? state.liveConfirmationNote {
                    Text(note).font(T.caption).foregroundStyle(P.ink2).lineLimit(1)
                }
                Button {
                    copiedReply = state.copyAnswer()
                    DispatchQueue.main.asyncAfter(deadline: .now() + 1.8) { copiedReply = false }
                } label: {
                    Label(copiedReply ? tr("已复制", "Copied") : tr("复制", "Copy"),
                          systemImage: copiedReply ? "checkmark" : "doc.on.doc")
                        .font(T.label)
                        .foregroundStyle(copiedReply ? P.success : P.ink2)
                }
                .buttonStyle(.plain)
                .accessibilityLabel(copiedReply ? tr("已复制", "Copied") : tr("复制", "Copy"))
                .help(copiedReply ? tr("已复制", "Copied") : tr("复制", "Copy"))
            }
            if phase != .approval {
                Button { [revision = session.corner?.revision, instance = session.cornerSurface?.instanceID] in
                    guard revision == session.corner?.revision, instance == session.cornerSurface?.instanceID else { return }
                    session.closeCorner()
                } label: {
                    Image(systemName: "xmark").font(.system(size: 14, weight: .medium))
                }
                .buttonStyle(SeedIconButton(size: 28))
                .accessibilityLabel(tr("收起", "Dismiss"))
            }
        }
        .font(T.headline)
    }

    private var reading: some View {
        ScrollView {
            Group {
                if case .outline(let title, let items, _) = session.corner?.content {
                    VStack(alignment: .leading, spacing: 6) {
                        if !title.isEmpty {
                            Text(title).font(T.headline).foregroundStyle(P.ink)
                        }
                        ForEach(Array(items.enumerated()), id: \.offset) { idx, line in
                            HStack(alignment: .firstTextBaseline, spacing: 8) {
                                Circle().fill(P.accent).frame(width: 5, height: 5)
                                Text(line).font(.system(size: 13.5)).lineSpacing(3).foregroundStyle(P.ink)
                            }
                            .transition(Theme.Motion.reduce ? .identity : .opacity.combined(with: .move(edge: .bottom)))
                            .id("\(idx)-\(line)")
                        }
                    }
                    .animation(Theme.Motion.reduce ? nil : .spring(response: 0.30, dampingFraction: 0.82), value: items.count)
                } else if phase == .reply {
                    AnswerBody(message)
                } else {
                    Text(message).font(.system(size: 14)).lineSpacing(4)
                }
            }
            .textSelection(.enabled)
            .fixedSize(horizontal: false, vertical: true).frame(maxWidth: .infinity, alignment: .leading)
            .padding(.top, 2)
            .padding(.bottom, phase == .reply && state.questionOptions.isEmpty ? 16 : 2)
        }
        .scrollBounceBehavior(.basedOnSize)
        .overlay(alignment: .bottom) {
            if phase == .reply && state.questionOptions.isEmpty && session.cornerSize.height >= IslandPhase.reply.size.height - 2 {
                LinearGradient(colors: [P.surface.opacity(0), P.surface], startPoint: .top, endPoint: .bottom)
                    .frame(height: 18)
                    .allowsHitTesting(false)
            }
        }
    }

    private var questionOptionRow: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 8) {
                ForEach(state.questionOptions, id: \.self) { option in
                    Button { [revision = session.corner?.revision] in
                        guard let revision, session.canChooseQuestion(revision) else { return }
                        state.chooseQuestionOption(option)
                    } label: {
                        Text(option)
                            .font(T.headline)
                            .lineLimit(1)
                            .foregroundStyle(P.ink)
                            .padding(.horizontal, 12)
                            .frame(height: 30)
                            .background(P.surfaceSunken, in: Capsule())
                            .overlay(Capsule().strokeBorder(P.accent.opacity(0.45), lineWidth: 1))
                            .contentShape(Capsule())
                    }
                    .buttonStyle(.plain)
                    .help(option)
                }
            }
        }
        .frame(height: 32)
        .accessibilityElement(children: .contain)
    }

    private var problemActions: some View {
        HStack(spacing: 10) {
            if state.needsRaixisSignIn {
                switch state.raixisStatus {
                case .signingIn:
                    if !still { ProgressView().controlSize(.small) }
                    Button(tr("取消", "Cancel")) { state.cancelRaixisSignIn() }
                        .buttonStyle(SeedActionLink())
                    Button(tr("账号设置", "Account settings")) { state.showSettings(.models) }
                        .buttonStyle(SeedActionLink())
                case .failed:
                    Button(tr("重试登录锐识账号", "Retry Raixis sign-in")) { state.signInRaixis() }
                        .buttonStyle(SeedPrimaryButton())
                    Button(tr("刷新", "Refresh")) { state.refreshRaixisAccount(showError: true) }
                        .buttonStyle(SeedActionLink())
                    Button(tr("账号设置", "Account settings")) { state.showSettings(.models) }
                        .buttonStyle(SeedActionLink())
                case .signedOut, .unchecked, .signedIn:
                    Button(tr("登录锐识账号", "Sign in with Raixis")) { state.signInRaixis() }
                        .buttonStyle(SeedPrimaryButton())
                    Button(tr("账号设置", "Account settings")) { state.showSettings(.models) }
                        .buttonStyle(SeedActionLink())
                }
                Spacer(minLength: 0)
            } else if state.needsScreenPermissionHelp {
                Button(tr("重新检测", "Check again")) { state.recheckScreenAccess() }
                    .buttonStyle(SeedPrimaryButton())
                    .disabled(state.resettingPermission || state.canStop)
                Button(tr("检查录屏权限", "Check Screen Recording")) { state.showSettings(.privacy) }
                    .buttonStyle(SeedActionLink())
                Spacer(minLength: 0)
            } else {
                if state.offersReconnect {
                    Button(tr("重新连接", "Reconnect")) { state.retryArkAccess() }
                        .buttonStyle(SeedPrimaryButton())
                } else if state.canRetryLastRequest {
                    Button(tr("重试上次指令", "Retry request")) { state.retryLastFailedRequest() }
                        .buttonStyle(SeedPrimaryButton())
                }
                Button(tr("查看设置", "Settings")) {
                    state.showSettings(state.problemSettingsPane)
                }
                .buttonStyle(SeedActionLink())
                Spacer(minLength: 0)
                if state.status == .connecting {
                    Text(tr("正在连接", "Connecting")).font(T.caption).foregroundStyle(P.hold).fixedSize()
                } else {
                    Button(tr("反馈此问题", "Report issue")) {
                        state.showFeedback(UserFeedback.Context(
                            source: .problem,
                            prefilledTitle: tr("桌面任务遇到问题", "Desktop task issue"),
                            prefilledProblem: state.answerIsProblem ? state.answer : nil,
                            prefilledMode: state.mode.rawValue
                        ))
                    }
                    .buttonStyle(SeedActionLink())
                }
            }
        }
    }
}
