import AppKit
import Foundation
import FreefallClient
import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

@MainActor @Suite(.serialized) struct SingleScreenSettingsTests {
    @Test func legacyPrivateModeDefaultsAutoMigrateToSingleScreenAndRequireReconsent() {
        let suite = "stardive.single-screen.migration.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defaults.set("app", forKey: "captureMode")
        defaults.set("Safari", forKey: "privateApp")
        defaults.set(["StarDive"], forKey: "disclosureRecipients")
        defaults.set(true, forKey: "disclosureAccepted")

        let state = AppState(store: defaults)
        state.quietSessions = true
        #expect(state.sharedDisplayID == nil)
        #expect(defaults.string(forKey: "captureMode") == nil)
        #expect(defaults.string(forKey: "privateApp") == nil)
        #expect(defaults.stringArray(forKey: "disclosureRecipients") == nil)
        #expect(!state.disclosureAccepted)
        defaults.removePersistentDomain(forName: suite)
    }

    @Test func sharingScopeReflectsSingleScreenSelection() {
        let state = onboardingState()
        state.quietSessions = true
        #expect(state.sharedDisplayID == nil)
        #expect(state.sharingScope.contains(tr("共享一个屏幕", "Share one screen")))

        state.sharedDisplayID = 42
        #expect(state.sharingScope.contains("42"))
    }

    @Test func sharingEndedDisplayChangedRestoresUnsentDraftAndIgnoresStaleSession() {
        let state = onboardingState()
        state.quietSessions = true
        let active = ClientSession(config: SessionConfig())
        let stale = ClientSession(config: SessionConfig())
        defer { active.close(); stale.close() }
        state.wire(active)
        state.wire(stale)
        state.session = active
        state.status = .connected
        state.draft = ""
        state.pendingText = [PendingText(text: "hold as draft", replay: false)]

        // Stale session sharingEnded must be ignored.
        stale.events.sharingEnded("display_changed")
        #expect(state.session === active)
        #expect(state.draft.isEmpty)
        #expect(state.pendingText.count == 1)

        // Active session sharingEnded restores unsent non-replay text into draft and clears session.
        active.events.sharingEnded("display_changed")
        #expect(state.session == nil)
        #expect(state.status == .off)
        #expect(state.draft == "hold as draft")
        #expect(state.pendingText.isEmpty)
        #expect(state.answerIsProblem)
        #expect(state.answer?.contains(tr("屏幕", "screen")) == true)

        // Existing non-empty draft is never overwritten, and replay items are not restored.
        let next = ClientSession(config: SessionConfig())
        defer { next.close() }
        state.wire(next)
        state.session = next
        state.draft = "keep my edit"
        state.pendingText = [PendingText(text: "older unsent", replay: false)]
        next.events.sharingEnded("display_changed")
        #expect(state.draft == "keep my edit")
        #expect(state.pendingText.isEmpty)

        let third = ClientSession(config: SessionConfig())
        defer { third.close() }
        state.wire(third)
        state.session = third
        state.draft = ""
        state.pendingText = [PendingText(text: "replay item", replay: true)]
        third.events.sharingEnded("display_changed")
        #expect(state.draft.isEmpty)
        #expect(state.pendingText.isEmpty)
    }
}
