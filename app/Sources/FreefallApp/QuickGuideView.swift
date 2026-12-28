import AppKit
import FreefallClient
import FreefallCore
import SwiftUI

extension AppState {
    var quickGuideInput: QuickGuide.Input {
        let supportsLive = !voiceKeptLocal && !voiceStaysLocal
            && (edition == .official || usesUnifiedIsland || usesDoubaoLive || usesStarDive || realtimeOnWake != nil)
        return QuickGuide.Input(
            usesPushToTalk: usesPushToTalkShortcut,
            voiceToggle: companion.voiceToggle,
            taskToggle: companion.taskToggle,
            talk: companion.talk,
            open: companion.open,
            idlePauseMinutes: idlePauseMinutes,
            voiceShortcutNote: voiceShortcutNote,
            taskShortcutNote: taskShortcutNote,
            openShortcutNote: openShortcutNote,
            talkShortcutNote: shortcutNote,
            confirmRisky: confirmRisky,
            directRealtimeActions: directRealtimeActions,
            supportsLiveVoice: supportsLive
        )
    }
}

/// Core quick-start guide content shared by Onboarding Step 3 and the standalone
/// "Quick Guide" window reopened from the menu bar, island menu, or Settings.
struct QuickGuideContent: View {
    let snapshot: QuickGuide.Snapshot

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            habitsGrid
            shortcutsCard
            tipsCard
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private var habitsGrid: some View {
        HStack(alignment: .top, spacing: 12) {
            ForEach(snapshot.habits) { habit in
                habitCard(habit)
            }
        }
        .fixedSize(horizontal: false, vertical: true)
    }

    private func habitCard(_ habit: QuickGuide.Habit) -> some View {
        SeedCard(padding: 12, fill: P.surfaceSunken, border: P.hold.opacity(0.32)) {
            VStack(alignment: .leading, spacing: 6) {
                HStack(spacing: 8) {
                    Image(systemName: habit.symbol)
                        .font(.system(size: 13, weight: .semibold))
                        .foregroundStyle(P.hold)
                        .frame(width: 26, height: 26)
                        .background(P.warning, in: RoundedRectangle(cornerRadius: Theme.Radius.control, style: .continuous))
                        .accessibilityHidden(true)
                    StatusTag(text: habit.badge, color: P.hold, pillFill: P.warning)
                        .accessibilityHidden(true)
                    Spacer(minLength: 0)
                }
                Text(habit.title)
                    .font(T.headline)
                    .foregroundStyle(P.ink)
                    .fixedSize(horizontal: false, vertical: true)
                Text(habit.detail)
                    .font(T.callout)
                    .lineSpacing(Theme.Leading.compact)
                    .foregroundStyle(P.ink2)
                    .fixedSize(horizontal: false, vertical: true)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        }
        .accessibilityElement(children: .ignore)
        .obLabel(tr("\(habit.badge)，\(habit.title)。\(habit.spokenDetail)", "\(habit.badge): \(habit.title). \(habit.spokenDetail)"))
    }

    private var shortcutsCard: some View {
        let heading = tr("常用快捷键", "Essential shortcuts")
        return VStack(alignment: .leading, spacing: 7) {
            Text(heading)
                .font(T.label)
                .foregroundStyle(P.ink2)
                .padding(.horizontal, 4)
                .obLabel(heading)
                .accessibilityAddTraits(.isHeader)

            SeedCard(padding: 0) {
                VStack(spacing: 0) {
                    ForEach(Array(snapshot.shortcuts.enumerated()), id: \.element.id) { index, row in
                        if index > 0 { SeedInsetDivider(leading: 16) }
                        shortcutRow(row)
                    }
                    if let warning = snapshot.shortcutsWarning {
                        SeedInsetDivider(leading: 16)
                        HStack(spacing: 8) {
                            Image(systemName: "exclamationmark.triangle.fill")
                                .font(.system(size: 11.5, weight: .semibold))
                                .foregroundStyle(P.hold)
                                .accessibilityHidden(true)
                            Text(warning)
                                .font(T.caption)
                                .foregroundStyle(P.hold)
                                .fixedSize(horizontal: false, vertical: true)
                            Spacer(minLength: 0)
                        }
                        .padding(.horizontal, 16)
                        .padding(.vertical, 8)
                        .accessibilityElement(children: .ignore)
                        .obLabel(warning)
                    }
                }
            }
        }
    }

    private func shortcutRow(_ row: QuickGuide.ShortcutRow) -> some View {
        let warningSpoken = row.warning.map { " \($0)" } ?? ""
        let keySpoken: String = {
            if row.keycaps == [tr("未设置", "Not set")] {
                return tr("未设置快捷键", "no shortcut set")
            }
            return tr("快捷键 \(row.spokenShortcut)", "shortcut \(row.spokenShortcut)")
        }()
        return HStack(alignment: .center, spacing: 12) {
            VStack(alignment: .leading, spacing: 2) {
                Text(row.title)
                    .font(T.headline)
                    .foregroundStyle(P.ink)
                Text(row.detail)
                    .font(T.callout)
                    .lineSpacing(Theme.Leading.compact)
                    .foregroundStyle(P.ink2)
                    .fixedSize(horizontal: false, vertical: true)
                if let warning = row.warning {
                    Text(warning)
                        .font(T.caption)
                        .foregroundStyle(P.hold)
                        .fixedSize(horizontal: false, vertical: true)
                        .padding(.top, 1)
                }
            }
            Spacer(minLength: 8)
            HStack(spacing: 4) {
                ForEach(Array(row.keycaps.enumerated()), id: \.offset) { _, cap in
                    SeedKeycap(text: cap, lit: row.emphasized)
                }
            }
            .accessibilityHidden(true)
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 8)
        .accessibilityElement(children: .ignore)
        .obLabel(tr("\(row.title)，\(keySpoken)。\(row.detail)\(warningSpoken)",
                    "\(row.title), \(keySpoken). \(row.detail)\(warningSpoken)"))
    }

    private var tipsCard: some View {
        SeedCard(padding: 10, fill: P.elevated) {
            VStack(alignment: .leading, spacing: 6) {
                ForEach(snapshot.tips) { tip in
                    HStack(alignment: .top, spacing: 9) {
                        Image(systemName: tip.symbol)
                            .font(.system(size: 12.5, weight: .medium))
                            .foregroundStyle(P.accent)
                            .frame(width: 18, height: 18, alignment: .center)
                            .padding(.top, 1)
                            .accessibilityHidden(true)
                        Text(tip.text)
                            .font(T.callout)
                            .lineSpacing(Theme.Leading.compact)
                            .foregroundStyle(P.ink2)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .accessibilityElement(children: .ignore)
                    .obLabel(tip.spokenText)
                }
            }
        }
    }
}

/// Standalone "Quick Guide" window accessible anytime from the menu bar,
/// Agent Island menu, app menu, or Settings.
struct QuickGuideWindowView: View {
    @ObservedObject var state: AppState
    @Environment(\.onboardingStatic) private var isStatic
    var dismiss: () -> Void
    var openShortcuts: () -> Void

    static let size = CGSize(width: 720, height: 624)

    var body: some View {
        let heading = tr("使用指南", "Quick guide")
        let subtitle = tr("核心习惯、快捷键与日常使用提醒", "Key habits, shortcuts, and everyday tips")
        ZStack {
            VStack(spacing: 0) {
                HStack(alignment: .center, spacing: 10) {
                    SeedMark(size: 24)
                        .accessibilityHidden(true)
                    VStack(alignment: .leading, spacing: 2) {
                        Text(heading)
                            .font(.system(size: 20, weight: .semibold))
                            .tracking(-0.3)
                            .foregroundStyle(P.ink)
                            .obLabel(heading)
                            .accessibilityAddTraits(.isHeader)
                        Text(subtitle)
                            .font(T.callout)
                            .foregroundStyle(P.ink2)
                    }
                    Spacer()
                }
                .padding(.horizontal, 40)
                .padding(.top, 36)
                .padding(.bottom, 14)

                SeedInsetDivider()

                scrolling {
                    QuickGuideContent(snapshot: QuickGuide.build(state.quickGuideInput))
                        .padding(.horizontal, 40)
                        .padding(.top, 12)
                        .padding(.bottom, 10)
                }

                SeedInsetDivider()

                HStack(spacing: 12) {
                    Button {
                        openShortcuts()
                    } label: {
                        Label(tr("自定义快捷键…", "Customize shortcuts…"), systemImage: "command")
                            .labelStyle(.titleAndIcon)
                    }
                    .buttonStyle(SetupTextButton(accent: true))
                    .obControl(
                        tr("自定义快捷键", "Customize shortcuts"),
                        hint: tr("在设置中自定义快捷键。", "Open Settings to customize shortcuts.")
                    )

                    Spacer()

                    Button {
                        dismiss()
                    } label: {
                        Text(tr("我知道了", "Got it"))
                            .frame(minWidth: 72)
                    }
                    .buttonStyle(SetupPrimaryButton(large: true))
                    .keyboardShortcut(.defaultAction)
                    .obControl(
                        tr("我知道了", "Got it"),
                        hint: tr("关闭使用指南窗口，也可按回车或 Esc。", "Closes the quick guide window. Return or Esc also closes it.")
                    )
                }
                .padding(.horizontal, 40)
                .padding(.vertical, 14)
            }

            // Guarantees Esc closes the window via performKeyEquivalent even when
            // no SwiftUI control holds keyboard focus.
            Button("") { dismiss() }
                .keyboardShortcut(.cancelAction)
                .buttonStyle(.plain)
                .frame(width: 0, height: 0)
                .opacity(0)
                .accessibilityHidden(true)
        }
        .frame(width: Self.size.width)
        .frame(minHeight: Self.size.height, maxHeight: isStatic ? nil : Self.size.height)
        .background(P.surface)
        .ignoresSafeArea()
        .tint(P.accent)
        .onExitCommand { dismiss() }
    }

    @ViewBuilder private func scrolling<C: View>(@ViewBuilder _ content: () -> C) -> some View {
        if isStatic {
            content().fixedSize(horizontal: false, vertical: true).frame(maxHeight: .infinity, alignment: .top)
        } else {
            ScrollView { content() }.frame(maxHeight: .infinity).scrollBounceBehavior(.basedOnSize)
        }
    }
}
