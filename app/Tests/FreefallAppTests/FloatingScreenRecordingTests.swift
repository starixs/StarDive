import AppKit
import FreefallClient
import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

@Suite(.serialized)
struct FloatingScreenRecordingTests {
    @MainActor
    private func makeState(edition: AppEdition, defaults: UserDefaults? = nil) -> AppState {
        let store = defaults ?? UserDefaults(suiteName: "stardive.screenrec.\(UUID().uuidString)")!
        let state = AppState(store: store, edition: edition)
        state.onboarded = true
        state.overlay.islandMode = true
        return state
    }

    @MainActor
    @Test("Dynamic Island and Corner Answer default to screen-recording visible (.readOnly) while StarDive itself never sees them")
    func defaultsAllowScreenRecordingButExcludeFromStarDiveCapture() {
        _ = NSApplication.shared
        for edition in [AppEdition.official, AppEdition.openSource] {
            let state = makeState(edition: edition)
            #expect(state.floatingUIScreenRecordingVisible == true)
            #expect(state.letModelSeeFreefall == false)

            let island = IslandSession(state: state, preview: .reply)
            let islandPanel = IslandPanel(session: island)
            defer {
                islandPanel.orderOut(nil); islandPanel.close()
            }

            #expect(islandPanel.sharingType == .readOnly)
            #expect(islandPanel.answerPanel.sharingType == .readOnly)

            // StarDive's own ScreenCaptureKit filter excludes our entire app by default
            // regardless of NSWindow.sharingType.
            let filter = OwnWindowFilter.choose(
                includeOwn: state.letModelSeeFreefall,
                drawVisible: state.drawingsVisible,
                drawWindows: []
            )
            #expect(!filter.shows(UInt32(max(1, islandPanel.windowNumber)), isOurs: true))
            #expect(!filter.shows(UInt32(max(2, islandPanel.answerPanel.windowNumber)), isOurs: true))
        }
    }

    @MainActor
    @Test("Toggling screen-recording switch live-updates both IslandPanel and CornerAnswerPanel (including OFF->ON rebuild) and persists")
    func togglingSwitchUpdatesBothPanelsAndPersists() {
        _ = NSApplication.shared
        let suite = "stardive.screenrec.persist.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defer { defaults.removePersistentDomain(forName: suite) }

        final class PanelHost {
            var panel: IslandPanel
            init(_ panel: IslandPanel) {
                self.panel = panel
                self.panel.onNeedsSharingRebuild = { [weak self] in
                    guard let self else { return }
                    self.panel = IslandPanel.rebuildForSharingType(replacing: self.panel)
                }
            }
            func close() {
                panel.onNeedsSharingRebuild = nil
                panel.orderOut(nil)
                panel.close()
            }
        }

        let state = makeState(edition: .official, defaults: defaults)
        let island = IslandSession(state: state, preview: .reply)
        let host = PanelHost(IslandPanel(session: island))
        defer { host.close() }

        #expect(host.panel.sharingType == .readOnly)
        #expect(host.panel.answerPanel.sharingType == .readOnly)

        state.floatingUIScreenRecordingVisible = false
        #expect(host.panel.sharingType == .none)
        #expect(host.panel.answerPanel.sharingType == .none)

        // Fresh AppState instance restores persisted OFF choice.
        let reloaded = makeState(edition: .official, defaults: defaults)
        #expect(reloaded.floatingUIScreenRecordingVisible == false)
        let reloadedIsland = IslandSession(state: reloaded, preview: .reply)
        let reloadedHost = PanelHost(IslandPanel(session: reloadedIsland))
        defer { reloadedHost.close() }
        #expect(reloadedHost.panel.sharingType == .none)
        #expect(reloadedHost.panel.answerPanel.sharingType == .none)

        // Toggling back ON restores .readOnly on BOTH panels (via live rebuild on macOS 15+/26+)
        // while StarDive's own vision capture stays blind.
        reloaded.floatingUIScreenRecordingVisible = true
        #expect(reloadedHost.panel.sharingType == .readOnly)
        #expect(reloadedHost.panel.answerPanel.sharingType == .readOnly)
        #expect(reloaded.letModelSeeFreefall == false)
    }

    @MainActor
    @Test("IslandPanel and CornerAnswerPanel pass-through toggles ignoresMouseEvents without losing frames or fighting transitions")
    func panelAgentPassThroughIsRefcountedAndPreservesUserGeometry() throws {
        _ = NSApplication.shared
        let state = makeState(edition: .official)
        let island = IslandSession(state: state)
        let islandPanel = IslandPanel(session: island)
        defer {
            islandPanel.orderOut(nil); islandPanel.close()
        }

        // Show IslandPanel and CornerAnswerPanel offscreen.
        let visible = NSRect(x: -20000, y: -20000, width: 1400, height: 900)
        island.send(.invoke)
        #expect(island.phase != .hidden)
        let islandFrame = IslandPanel.position(size: island.size, visible: visible)
        islandPanel.setFrame(islandFrame, display: false)
        islandPanel.orderFrontRegardless()
        state.overlay.model.requestConfirm(id: "pt1", summary: "Confirm?", countdown: 10)
        island.refresh()
        islandPanel.answerPanel.sync(visible: visible, pill: islandFrame)

        #expect(!islandPanel.ignoresMouseEvents)
        #expect(!islandPanel.answerPanel.ignoresMouseEvents)
        #expect(OwnWindows.islandFrameSnapshot != nil)

        let islandEntry = try #require(OwnWindows.passThroughSnapshot().first { $0.key == "island" })
        let answerEntry = try #require(OwnWindows.passThroughSnapshot().first { $0.key == "corner_answer" })

        // Nested acquire keeps ignoresMouseEvents == true until balanced release.
        #expect(islandEntry.setPassThrough(true, nil))
        #expect(islandPanel.ignoresMouseEvents)
        #expect(OwnWindows.islandFrameSnapshot != nil)
        #expect(islandEntry.setPassThrough(true, nil))
        #expect(islandPanel.ignoresMouseEvents)

        // Updating frame while pass-through is active must NOT clear OwnWindows.islandFrameSnapshot
        // or turn ignoresMouseEvents back to false.
        islandPanel.setFrame(islandFrame.offsetBy(dx: 2, dy: 0), display: false)
        #expect(islandPanel.ignoresMouseEvents)
        #expect(OwnWindows.islandFrameSnapshot != nil)

        #expect(islandEntry.setPassThrough(false, nil))
        #expect(islandPanel.ignoresMouseEvents)
        #expect(islandEntry.setPassThrough(false, nil))
        #expect(!islandPanel.ignoresMouseEvents)

        // CornerAnswerPanel pass-through stays transparent even if sync() runs mid-click.
        #expect(answerEntry.setPassThrough(true, nil))
        #expect(islandPanel.answerPanel.ignoresMouseEvents)
        islandPanel.answerPanel.sync(visible: visible, pill: islandFrame)
        #expect(islandPanel.answerPanel.ignoresMouseEvents)
        #expect(answerEntry.setPassThrough(false, nil))
        #expect(!islandPanel.answerPanel.ignoresMouseEvents)
    }
}
