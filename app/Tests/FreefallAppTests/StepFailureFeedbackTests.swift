import AppKit
import Foundation
import Testing
@testable import FreefallApp
@testable import FreefallClient
import FreefallCore

@MainActor
struct StepFailureFeedbackTests {
    @Test func nonStoppingFailedStepStaysInHistoryWithoutFlashingIslandOrCorner() {
        _ = NSApplication.shared
        let suite = "StepFailureFeedbackTests.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let state = AppState(store: store, edition: .official)
        state.onboarded = true
        state.quietSessions = true
        state.status = .connected
        state.brainSession = "s1"
        state.raixisStatus = .signedIn(RaixisAccount.Profile(
            email: "u@example.com", displayName: "User", credits: 100,
            realtimeAvailable: true, stardiveAvailable: true
        ))
        state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
        state.live = true
        state.liveReady = true

        let island = IslandSession(state: state)
        state.taskUpdated(TaskUpdated(taskID: "t1", state: "active", title: "整理文档", notes: nil, origin: "user"))
        state.progress(.working)
        island.refresh()

        // Step 1 succeeds: working caption can show normal completed action.
        state.commandDone(
            WireCommand(cmdID: "c1", line: "click 200 180"),
            ExecOutcome(ok: true, via: "hid-events")
        )
        island.refresh()
        #expect(island.signal != .error)
        #expect(island.corner == nil)

        // Step 2 fails in-flight while the task is still active (brain retries on next turn):
        // must NOT flash "这一步未成功" / "Step failed" or "失败 · 输入文字" on the island or corner,
        // while still recording the failed step in History / logs.
        state.progress(.working)
        state.commandDone(
            WireCommand(cmdID: "c2", line: "type \"draft\""),
            ExecOutcome(ok: false, error: "stale_target", via: "ax")
        )
        island.refresh()

        #expect(island.signal != .error)
        #expect(island.corner == nil)
        if case .text(let caption) = island.content {
            #expect(!caption.contains("失败"))
            #expect(!caption.contains("Failed"))
        }

        // Log/History record is preserved accurately.
        let recorded = state.tasks.first?.steps ?? []
        #expect(recorded.count == 2)
        #expect(recorded.last?.status == .failed)
        #expect(recorded.last?.displayText == tr("失败 · 输入文字", "Failed · Enter text"))

        // When an error actually stops the task, the top-right corner card DOES report it.
        let client = ClientSession(config: SessionConfig(), overlay: state.overlay)
        state.session = client
        state.wire(client)
        client.handle(Envelope(type: EventType.error, ts: 5, data: [
            "code": "task",
            "message": "无法核实当前输入焦点，为防误输入已停止。",
        ]))
        state.taskUpdated(TaskUpdated(taskID: "t1", state: "stopped", title: "整理文档",
                                      notes: ["无法核实当前输入焦点，为防误输入已停止。"], origin: "user"))
        island.refresh()
        #expect(island.corner?.phase == .problem)
        #expect(state.answer?.contains("已停止") == true || state.problemDescription != nil)
    }

    @Test func workingCaptionKeepsActiveStepWhileSkippingInFlightFailedStep() {
        _ = NSApplication.shared
        let suite = "StepFailureFeedbackTests.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let state = AppState(store: store, edition: .official)
        state.onboarded = true
        state.quietSessions = true
        state.status = .connected
        state.brainSession = "s-active"
        state.raixisStatus = .signedIn(RaixisAccount.Profile(
            email: "u@example.com", displayName: "User", credits: 100,
            realtimeAvailable: true, stardiveAvailable: true
        ))
        state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
        state.live = true
        state.liveReady = true

        let island = IslandSession(state: state)
        state.taskUpdated(TaskUpdated(taskID: "t2", state: "active", title: "整理表格", notes: nil, origin: "user"))
        state.tasks[0].steps = [
            Step(id: "c-active", line: "click 120 140", text: tr("点击按钮", "Click button"), status: .active, ok: true),
            Step(id: "c-failed", line: "type \"draft\"", text: tr("输入文字", "Enter text"), status: .failed, ok: false),
        ]
        state.progress(.working)
        island.refresh()

        #expect(island.phase == .working)
        #expect(island.content == .text(tr("点击按钮", "Click button")))
    }
}
