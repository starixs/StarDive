import AppKit
import FreefallClient
import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

@MainActor
@Suite struct QuickGuideAppTests {
    @Test func guideOffersPermissionRecoveryAndTypingWithoutMicrophone() {
        let state = onboardingState(edition: .official)
        state.raixisStatus = .signedIn(.init(email: "u@example.com", displayName: "User", credits: 100))
        state.acceptDisclosure(connectIfNeeded: false)
        let step = OnboardingFlow.walked(to: .practice)
        let missing = OnboardingView(state: state, flow: step, previewGrants: [false, false, true])
        #expect(missing.primaryTitle == tr("稍后授权", "Set up later"))
        #expect(missing.footerNote?.contains(ControlPermission.displayName()) == true)
        #expect(missing.footerNote?.contains(tr("屏幕录制", "Screen Recording")) == true)
        #expect(missing.backTitle == tr("返回检查权限", "Back to permissions"))
        #expect(missing.move { $0.back() }.step == .share)
        let typed = OnboardingView(state: state, flow: step, previewGrants: [true, true, false])
        #expect(typed.primaryEnabled && typed.missingDesktopPermissions.isEmpty)
        #expect(typed.footerNote?.contains(tr("打字", "type")) == true)
        #expect(typed.primaryTitle == tr("开始使用", "Start using StarDive"))
    }

    @Test func disclosureDoesNotPromiseAutomaticSubmissionOrPassiveWake() {
        let state = onboardingState()
        state.needsDisclosure = true
        let view = DisclosureView(state: state)
        #expect(view.nextStep?.contains(tr("开麦", "unmute")) == true)
        state.draft = "fixture"
        #expect(view.nextStep?.contains(tr("草稿", "draft")) == true)
        state.wantsLive = true
        #expect(view.nextStep == nil)
        state.wantsLive = false
        state.pendingText = ["fixture"]
        #expect(view.nextStep == nil)
        #expect(AppState.starterTasks.first { $0.id == "organize-todos" }?.title == tr("整理待办", "Extract to-dos"))
    }

    @Test func disclosureUsesPushToTalkOrTypingForLocalSpeech() {
        let state = onboardingState(edition: .openSource)
        state.needsDisclosure = true
        state.voiceLocal = true
        let view = DisclosureView(state: state)
        #expect(view.nextStep?.contains(tr("按住", "push to talk")) == true)
        state.shortcutNote = "Unavailable"
        #expect(view.nextStep == tr("确认后请打字发送指令。", "After confirming, type your request."))
        state.voiceLocal = false
        state.brainReportsVoiceLocal = true
        #expect(view.nextStep == tr("确认后请打字发送指令。", "After confirming, type your request."))
        state.draft = "fixture"
        #expect(view.nextStep?.contains(tr("草稿", "draft")) == true)
    }

    @Test func onboardingStep2AdvancesWithoutPrematureConnectAndCompletesOnStep3() {
        let state = onboardingState(edition: .official)
        state.consent = Disclosure.Consent()
        state.onboarded = false
        state.needsDisclosure = true
        state.raixisStatus = .signedIn(.init(email: "u@example.com", displayName: "User", credits: 100))
        state.onboardingResumeStep = "permissions"
        var permissionGuideDismissed = 0
        state.dismissPermissionGuide = { permissionGuideDismissed += 1 }

        var finished = 0
        let step2View = OnboardingView(state: state, flow: .walked(to: .share), previewGrants: [true, true, true]) {
            finished += 1
        }
        #expect(step2View.flow.step == .share)
        #expect(step2View.primaryTitle == tr("继续", "Continue"))

        let step3Flow = step2View.primary()
        #expect(state.disclosureAccepted)
        #expect(permissionGuideDismissed == 1)
        #expect(step3Flow.step == .practice && !step3Flow.finished)
        #expect(!state.onboarded && finished == 0)
        // Step 2 must not connect or launch the brain while Step 3 is being read.
        #expect(state.session == nil && !state.brain.running)

        let step3View = OnboardingView(state: state, flow: step3Flow, previewGrants: [true, true, true]) {
            finished += 1
        }
        #expect(step3View.primaryTitle == tr("开始使用", "Start using StarDive"))
        #expect(step3View.primaryEnabled)

        // Going back returns to Step 2 without finishing.
        let backFlow = step3View.move { $0.back() }
        #expect(backFlow.step == .share && !backFlow.finished)

        // Finishing from Step 3 completes setup and clears resume state.
        let finishView = OnboardingView(state: state, flow: step3Flow, previewGrants: [true, true, true]) {
            finished += 1
        }
        let doneFlow = finishView.primary()
        #expect(doneFlow.finished)
        #expect(state.onboarded && finished == 1)
        #expect(state.onboardingResumeStep == nil)
    }

    @Test func onboardingStep3DisablesPrimaryAndExplainsWhenConsentOrModelBecomesInvalid() {
        let state = onboardingState(edition: .openSource)
        state.provider = "OpenAI"
        state.keyIsSaved = { _ in true }
        state.acceptDisclosure(connectIfNeeded: false)
        let view = OnboardingView(state: state, flow: .walked(to: .practice), previewGrants: [true, true, true])
        #expect(view.primaryEnabled)

        // Invalidating consent while on Step 3 disables Finish and surfaces an actionable note.
        state.consent = Disclosure.Consent()
        #expect(!view.primaryEnabled)
        #expect(view.footerNote == tr("共享范围或模型已变化，请返回上一步重新确认", "Sharing scope or model changed—go back to review and confirm"))

        // Missing key takes priority in footerNote rather than showing the generic Step 3 tip.
        state.keyIsSaved = { _ in false }
        #expect(!view.primaryEnabled)
        #expect(view.footerNote == tr("请返回检查模型和密钥", "Go back to check your model and key"))
    }

    @Test func onboardingGuideFitsSingleScreenInLightDarkAndWarningStates() {
        _ = NSApplication.shared

        let official = onboardingState(edition: .official)
        official.raixisStatus = .signedIn(.init(email: "u@example.com", displayName: "User", credits: 100))
        official.acceptDisclosure(connectIfNeeded: false)

        let officialWithWarning = onboardingState(edition: .official)
        officialWithWarning.raixisStatus = .signedIn(.init(email: "u@example.com", displayName: "User", credits: 100))
        let permNote = tr("需要开启「辅助功能」权限，左 Shift 全局快捷键才能生效。",
                          "Grant Accessibility permission to enable Left Shift global shortcuts.")
        officialWithWarning.voiceShortcutNote = permNote
        officialWithWarning.taskShortcutNote = permNote
        officialWithWarning.acceptDisclosure(connectIfNeeded: false)

        let pttOpen = onboardingState(edition: .openSource)
        pttOpen.provider = "OpenAI"
        pttOpen.liveProvider = LiveProviders.appDefault
        pttOpen.keyIsSaved = { _ in true }
        pttOpen.acceptDisclosure(connectIfNeeded: false)

        for state in [official, officialWithWarning, pttOpen] {
            for scheme in [ColorScheme.light, .dark] {
                let view = OnboardingView(state: state, flow: .walked(to: .practice), previewGrants: [true, true, true])
                    .environment(\.onboardingStatic, true)
                    .environment(\.colorScheme, scheme)
                let renderer = ImageRenderer(content: view)
                renderer.scale = 2
                let img = renderer.cgImage
                #expect(img != nil, "Failed to render step 3 guide in \(scheme)")
                #expect(img?.height == Int(OnboardingView.size.height * 2),
                        "Step 3 overflowed \(OnboardingView.size.height)pt: got \(img?.height ?? 0)px")
            }
        }
    }

    @Test func standaloneQuickGuideWindowFitsSingleScreenHandlesActionsAndVoiceOver() {
        _ = NSApplication.shared
        let state = onboardingState(edition: .official)
        state.raixisStatus = .signedIn(.init(email: "u@example.com", displayName: "User", credits: 100))
        let permNote = tr("需要开启「辅助功能」权限，左 Shift 全局快捷键才能生效。",
                          "Grant Accessibility permission to enable Left Shift global shortcuts.")

        let window = AppWindows.make("guide", state: state)
        #expect(window.frame.size == QuickGuideWindowView.size)
        #expect(window.titlebarAppearsTransparent)
        #expect(window.titleVisibility == .hidden)
        window.isReleasedWhenClosed = false
        window.close()

        OBAccessibilityLog.entries = []
        OBAccessibilityLog.recording = true
        defer { OBAccessibilityLog.recording = false }

        for withWarning in [false, true] {
            state.voiceShortcutNote = withWarning ? permNote : nil
            state.taskShortcutNote = withWarning ? permNote : nil
            for scheme in [ColorScheme.light, .dark] {
                let view = QuickGuideWindowView(state: state, dismiss: {}, openShortcuts: {})
                    .environment(\.onboardingStatic, true)
                    .environment(\.colorScheme, scheme)
                let renderer = ImageRenderer(content: view)
                renderer.scale = 2
                let img = renderer.cgImage
                #expect(img != nil, "Failed to render standalone guide in \(scheme)")
                #expect(img?.height == Int(QuickGuideWindowView.size.height * 2),
                        "Standalone guide overflowed \(QuickGuideWindowView.size.height)pt (warning=\(withWarning)): got \(img?.height ?? 0)px")
            }
        }

        let labels = OBAccessibilityLog.entries.map(\.label)
        #expect(labels.contains { $0.contains(tr("静音", "Mute")) })
        #expect(labels.contains { $0.contains(tr("鼠标", "mouse")) })
        #expect(labels.contains { $0.contains(tr("左 Shift", "Left Shift")) })
        #expect(!labels.contains { $0.contains("⇧") })
        for entry in OBAccessibilityLog.entries where entry.control {
            #expect(!(entry.hint ?? "").isEmpty, "Control \"\(entry.label)\" missing VoiceOver hint")
        }
    }

    @Test func islandMoreMenuStatusMenuAppMenuAndSettingsExposeQuickGuide() {
        _ = NSApplication.shared
        let state = onboardingState(edition: .official)
        var opened = 0
        state.showGuide = { opened += 1 }

        let island = AgentIsland(state: state, preview: .listening)
        let items = island.moreMenuSections.flatMap(\.items)
        let guideItem = items.first { $0.id == "guide" }
        #expect(guideItem != nil)
        #expect(guideItem?.title == tr("使用指南…", "Quick Guide…"))
        guideItem?.action()
        #expect(opened == 1)

        let delegate = AppDelegate()
        let savedMainMenu = NSApp.mainMenu
        defer { NSApp.mainMenu = savedMainMenu }
        delegate.installMenu()
        let appSubmenuItems = NSApp.mainMenu?.items.first?.submenu?.items ?? []
        #expect(appSubmenuItems.contains { $0.title == tr("使用指南…", "Quick Guide…") })
        #expect(delegate.statusMenu().items.contains { $0.title == tr("使用指南…", "Quick Guide…") })

        // Verify Settings About (setup) and Shortcuts sections render cleanly with the guide entries.
        let settings = SettingsView(state: state)
        let setupImg = ImageRenderer(content: settings.setup.frame(width: 600).environment(\.onboardingStatic, true)).cgImage
        let shortcutsImg = ImageRenderer(content: settings.shortcuts.frame(width: 600).environment(\.onboardingStatic, true)).cgImage
        #expect(setupImg != nil)
        #expect(shortcutsImg != nil)
    }
}
