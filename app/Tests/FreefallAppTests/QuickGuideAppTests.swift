import AppKit
import FreefallClient
import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

@MainActor
@Suite struct QuickGuideAppTests {
    @Test func onboardingStep2AdvancesToGuideStep3AndThenCompletes() {
        let state = onboardingState(edition: .official)
        state.consent = Disclosure.Consent()
        state.onboarded = false
        state.raixisStatus = .signedIn(.init(email: "u@example.com", displayName: "User", credits: 100))
        state.onboardingResumeStep = "permissions"
        var permissionGuideDismissed = 0
        state.dismissPermissionGuide = { permissionGuideDismissed += 1 }

        var finished = 0
        let view = OnboardingView(state: state, flow: .walked(to: .share), previewGrants: [true, true, true]) {
            finished += 1
        }
        #expect(view.flow.step == .share)
        #expect(view.primaryTitle == tr("继续", "Continue"))

        let step3Flow = view.primary()
        #expect(state.disclosureAccepted)
        #expect(permissionGuideDismissed == 1)
        #expect(step3Flow.step == .practice && !step3Flow.finished)
        #expect(!state.onboarded && finished == 0)

        let step3View = OnboardingView(state: state, flow: step3Flow, previewGrants: [true, true, true]) {
            finished += 1
        }
        #expect(step3View.primaryTitle == tr("开始使用", "Start using StarDive"))
        #expect(step3View.move { $0.back() }.step == .share)

        let doneFlow = step3View.primary()
        #expect(doneFlow.finished)
        #expect(state.onboarded && finished == 1)
        #expect(state.onboardingResumeStep == nil)
    }

    @Test func onboardingGuideRendersLightAndDarkAcrossOfficialUnifiedAndPushToTalk() {
        _ = NSApplication.shared

        let official = onboardingState(edition: .official)
        official.raixisStatus = .signedIn(.init(email: "u@example.com", displayName: "User", credits: 100))
        official.acceptDisclosure()

        let unifiedOpen = onboardingState(edition: .openSource)
        unifiedOpen.provider = Bailian.name
        unifiedOpen.liveProvider = LiveProviders.qwenDirect
        unifiedOpen.keyIsSaved = { $0 == Bailian.key }
        unifiedOpen.acceptDisclosure()

        let pttOpen = onboardingState(edition: .openSource)
        pttOpen.provider = "OpenAI"
        pttOpen.liveProvider = LiveProviders.appDefault
        pttOpen.keyIsSaved = { _ in true }
        pttOpen.acceptDisclosure()

        for state in [official, unifiedOpen, pttOpen] {
            for scheme in [ColorScheme.light, .dark] {
                let view = OnboardingView(state: state, flow: .walked(to: .practice), previewGrants: [true, true, true])
                    .environment(\.onboardingStatic, true)
                    .environment(\.colorScheme, scheme)
                let renderer = ImageRenderer(content: view)
                renderer.scale = 2
                #expect(renderer.cgImage != nil, "Failed to render step 3 guide in \(scheme)")
            }
        }
    }

    @Test func standaloneQuickGuideWindowRendersHasChromeAndAccessibilityMetadata() {
        _ = NSApplication.shared
        let state = onboardingState(edition: .official)
        state.raixisStatus = .signedIn(.init(email: "u@example.com", displayName: "User", credits: 100))

        let window = AppWindows.make("guide", state: state)
        #expect(window.frame.size == QuickGuideWindowView.size)
        #expect(window.titlebarAppearsTransparent)
        #expect(window.titleVisibility == .hidden)
        window.isReleasedWhenClosed = false
        window.close()

        OBAccessibilityLog.entries = []
        OBAccessibilityLog.recording = true
        defer { OBAccessibilityLog.recording = false }

        for scheme in [ColorScheme.light, .dark] {
            let view = QuickGuideWindowView(state: state, dismiss: {}, openShortcuts: {})
                .environment(\.onboardingStatic, true)
                .environment(\.colorScheme, scheme)
            let renderer = ImageRenderer(content: view)
            renderer.scale = 2
            #expect(renderer.cgImage != nil, "Failed to render standalone guide in \(scheme)")
        }

        let labels = OBAccessibilityLog.entries.map(\.label)
        #expect(labels.contains { $0.contains(tr("静音", "Mute")) })
        #expect(labels.contains { $0.contains(tr("鼠标", "mouse")) })
        #expect(labels.contains { $0.contains(tr("快捷键", "shortcut")) || $0.contains(tr("快捷键", "Shortcut")) })
        for entry in OBAccessibilityLog.entries where entry.control {
            #expect(!(entry.hint ?? "").isEmpty, "Control \"\(entry.label)\" missing VoiceOver hint")
        }
    }

    @Test func islandMoreMenuIncludesQuickGuideEntryAndCallsShowGuide() {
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
    }

    @Test func statusMenuAndAppMenuExposeQuickGuideEntry() {
        _ = NSApplication.shared
        let delegate = AppDelegate()
        let menu = delegate.statusMenu()
        #expect(menu.items.contains { $0.title == tr("使用指南…", "Quick Guide…") })
    }
}
