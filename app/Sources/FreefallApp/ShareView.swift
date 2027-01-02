import AppKit
import FreefallClient
import FreefallCore
import SwiftUI

extension AppState {
    var sharingScope: String {
        if let id = sharedDisplayID {
            if let title = Displays.screen(for: id)?.localizedName, !title.isEmpty {
                return tr("共享一个屏幕（\(title) · \(id)）", "Share one screen (\(title) · \(id))")
            }
            return tr("共享一个屏幕（显示器 \(id)）", "Share one screen (Display \(id))")
        }
        return tr("共享一个屏幕（开始共享时鼠标所在屏幕）", "Share one screen (pointer screen at start)")
    }

    var shortSharingScope: String {
        if let id = sharedDisplayID {
            if let title = Displays.screen(for: id)?.localizedName, !title.isEmpty {
                return "\(title) · \(id)"
            }
            return tr("显示器 \(id)", "Display \(id)")
        }
        return tr("共享一个屏幕", "Share one screen")
    }
}

struct SharingControls: View {
    @ObservedObject var state: AppState
    @ViewState private var layout: DisplayTopology?
    private var screens: [UInt32] { layout?.sources ?? [] }
    @Environment(\.onboardingStatic) private var isStatic

    private func name(_ id: UInt32?) -> String {
        guard let id else { return tr("开始共享时鼠标所在屏幕", "Pointer screen at start") }
        let title = Displays.screen(for: id)?.localizedName ?? tr("未连接", "Disconnected")
        return "\(title) · \(id)"
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            PreferenceRow(tr("共享一个屏幕", "Share one screen")) {
                let displayOptions: [SeedSelectOption<UInt32?>] = {
                    var list: [SeedSelectOption<UInt32?>] = [SeedSelectOption(nil, title: name(nil))]
                    list += screens.map { SeedSelectOption(Optional($0), title: name($0)) }
                    if let id = state.sharedDisplayID, !screens.contains(id) {
                        list.append(SeedSelectOption(Optional(id), title: name(id), isDisabled: true))
                    }
                    return list
                }()
                SeedSelect(tr("共享一个屏幕", "Share one screen"), selection: $state.sharedDisplayID, options: displayOptions)
                    .frame(width: 260)
                    .obControl(tr("共享: 共享一个屏幕", "Share: Share one screen"),
                               hint: tr("选择只查看和操作哪一块屏幕。", "Choose which single screen to watch and act on."))
            }
            Text(screens.count > 1
                 ? tr("只查看和操作所选的这一块屏幕，其他屏幕完全忽略。",
                      "Only watches and acts on the selected screen; all other screens are ignored.")
                 : tr("共享当前所选的一块屏幕。连接多块屏幕时可在此指定只看哪一块。",
                      "Shares one selected screen. When multiple displays are connected, pick which one to watch here."))
                .font(T.callout)
                .foregroundStyle(P.ink2)
                .fixedSize(horizontal: false, vertical: true)
        }
        .onAppear { if !isStatic { layout = Displays.inventory() } }
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.didChangeScreenParametersNotification)) { _ in
            if !isStatic { layout = Displays.inventory() }
        }
    }
}

struct DisclosureView: View {
    @ObservedObject var state: AppState
    var done: () -> Void = {}

    var nextStep: String? {
        guard state.needsDisclosure, !state.wantsLive, !state.live, state.pendingText.isEmpty,
              !state.reviewingReplay, !state.firstLook, state.demo != .running else { return nil }
        if !state.draft.isEmpty {
            return tr("草稿已保留。确认后请再点发送。", "Your draft is saved. Send it after confirming.")
        }
        if state.voiceKeptLocal || state.voiceStaysLocal {
            if state.usesPushToTalkShortcut && state.shortcutNote == nil {
                return tr("确认后请再次按住快捷键说话，或打字发送指令。", "After confirming, use push to talk again or type your request.")
            }
            return tr("确认后请打字发送指令。", "After confirming, type your request.")
        }
        return tr("确认后请再次开麦或发送指令。", "After confirming, unmute or send a request.")
    }
    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            ScrollView {
                VStack(alignment: .leading, spacing: 24) {
                    Text(tr("确认共享范围", "Review sharing"))
                        .font(T.display).accessibilityAddTraits(.isHeader)
                    PreferenceGroup(tr("共享范围", "Sharing scope"), icon: "display") {
                        SharingControls(state: state)
                    }
                    PreferenceGroup(tr("数据接收方", "Recipients"), icon: "lock.shield") {
                        VStack(alignment: .leading, spacing: 6) {
                            Text(state.shownRecipients.isEmpty ? tr("仅这台 Mac", "Only this Mac") : state.recipientNames)
                                .font(T.label)
                                .foregroundStyle(state.shownRecipients.isEmpty ? P.success : P.accent)
                            if let new = state.disclosureNewLine {
                                Label(new, systemImage: "plus.circle")
                                    .font(T.callout).foregroundStyle(P.hold)
                            }
                        }
                        .fixedSize(horizontal: false, vertical: true)
                        Text(state.disclosureText).font(T.callout).lineSpacing(Theme.Leading.callout).foregroundStyle(P.ink2)
                            .fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
                    }
                }.padding(24)
            }.scrollBounceBehavior(.basedOnSize)
            SeedInsetDivider()
            HStack(spacing: 16) {
                VStack(alignment: .leading, spacing: 4) {
                    Text(state.sharingScope).font(T.callout).lineLimit(2).truncationMode(.middle)
                        .foregroundStyle(P.ink2)
                        .fixedSize(horizontal: false, vertical: true)
                    if let nextStep {
                        Text(nextStep).font(T.callout).foregroundStyle(P.ink)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
                Spacer(minLength: 0)
                Button(state.wantsLive ? tr("确认共享并开麦", "Confirm and unmute") : tr("确认共享", "Confirm sharing")) {
                    state.acceptDisclosure()
                    done()
                }.buttonStyle(SeedPrimaryButton(large: true))
                    .fixedSize()
            }
            .padding(.horizontal, 24).padding(.vertical, 16)
        }
        .frame(width: 510, height: 508, alignment: .topLeading)
        .font(T.body).foregroundStyle(P.ink).tint(P.accent).background(P.surface)
    }
}
