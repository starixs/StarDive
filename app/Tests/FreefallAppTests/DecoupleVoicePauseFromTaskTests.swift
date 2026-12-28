import AppKit
import Foundation
import SwiftUI
import Testing
@testable import FreefallApp
@testable import FreefallClient
import FreefallCore

private final class ShortcutDecoupleTestMic: MicrophoneStreaming {
    var deviceID: UInt32?
    var onChunk: ((Data) -> Void)?
    var onLevel: ((Double) -> Void)?
    var hasInputDevice = true
    var starts = 0
    var stops = 0
    func start() throws { starts += 1 }
    func stop() { stops += 1 }
}

@MainActor
struct DecoupleVoicePauseFromTaskTests {
    private func makeOfficialIsland(
        suite: String,
        mic: ShortcutDecoupleTestMic = ShortcutDecoupleTestMic(),
        mode: InputMode = .drive
    ) -> (IslandSession, AppState, ClientSession, ShortcutDecoupleTestMic, UserDefaults) {
        _ = NSApplication.shared
        let store = UserDefaults(suiteName: suite)!
        store.removePersistentDomain(forName: suite)
        let state = AppState(store: store, mic: mic, edition: .official)
        state.quietSessions = true
        state.onboarded = true
        state.raixisStatus = .signedIn(RaixisAccount.Profile(
            email: "u@example.com", displayName: "User", credits: 100,
            realtimeAvailable: true, stardiveAvailable: true
        ))
        state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
        state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
        state.recordReadiness = { _ in }
        state.startAudioWatch = { _ in {} }
        state.tasks = []

        var cfg = SessionConfig()
        cfg.mode = mode
        cfg.inputTap = false
        cfg.captureEnabled = false
        let client = ClientSession(config: cfg, overlay: state.overlay)
        state.session = client
        state.wire(client)
        state.status = .connected
        state.arkFrameReady = true
        client.handle(Envelope(type: EventType.sessionCreated, ts: 0, data: [
            "session": "s1",
            "discard_audio": true,
        ]))
        let island = IslandSession(state: state)
        return (island, state, client, mic, store)
    }

    @Test func ownIslandClickDoesNotInterruptRunningDriveTaskWhileOutsideClickDoes() {
        let suite = "DecoupleVoicePauseFromTaskTests.islandClick.\(UUID().uuidString)"
        let (island, state, client, _, store) = makeOfficialIsland(suite: suite, mode: .drive)
        defer { store.removePersistentDomain(forName: suite); client.close() }
        var sent: [Envelope] = []
        client.connection.sentTap = { sent.append($0) }
        client.ownWindowCheck = { x, y in x >= 400 && x <= 820 && y >= 10 && y <= 70 }

        island.send(.invoke)
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisStarDive)]))
        client.handle(Envelope(type: EventType.labelUpdated, ts: 2, data: ["label": "Working"]))
        island.refresh()
        sent.removeAll()

        // Clicking inside our own StarDive island must NOT interrupt the running drive task.
        let insideClick = ObservedInput(kind: .mouseDown, keyCode: nil, userData: 0, time: 1.0, x: 780, y: 40)
        client.handleTakeoverDecision(.interrupt, insideClick)
        #expect(!sent.contains { $0.type == EventType.inputNack })
        #expect(state.label == .working)

        // Clicking outside our island still immediately interrupts (safety preserved).
        let outsideClick = ObservedInput(kind: .mouseDown, keyCode: nil, userData: 0, time: 1.1, x: 200, y: 400)
        client.handleTakeoverDecision(.interrupt, outsideClick)
        #expect(sent.contains { $0.type == EventType.inputNack })
    }

    @Test func leftShiftVoiceAndTaskShortcutsExemptFromDriveTakeoverWhileRightShiftInterrupts() async throws {
        let suite = "DecoupleVoicePauseFromTaskTests.leftShiftExempt.\(UUID().uuidString)"
        let (island, state, client, mic, store) = makeOfficialIsland(suite: suite, mode: .drive)
        defer { store.removePersistentDomain(forName: suite); client.close() }
        var sent: [Envelope] = []
        client.connection.sentTap = { sent.append($0) }
        client.exemptShortcuts = [.defaultVoiceToggle, .defaultTaskToggle]
        client.muteModifierGrace = 0.08

        island.send(.invoke)
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisStarDive)]))
        client.handle(Envelope(type: EventType.labelUpdated, ts: 2, data: ["label": "Working"]))
        island.refresh()
        sent.removeAll()

        let shiftBit = Shortcut.defaultVoiceToggle.cgModifierFlags
        let leftShiftRaw = shiftBit | Shortcut.deviceLeftShiftMask
        let rightShiftRaw = shiftBit | Shortcut.deviceRightShiftMask

        // 1. Pressing Left Shift (prefix of Left Shift + Z / X) -> deferred, no immediate NACK.
        client.handleTakeoverDecision(.interrupt, ObservedInput(
            kind: .flagsChanged, keyCode: nil, userData: 0, time: 1.0, flags: shiftBit, rawFlags: leftShiftRaw))
        #expect(!sent.contains { $0.type == EventType.inputNack })

        // 2. Left Shift + Z fires -> exempted, sends live.stop(keep_task: true) and keeps task running!
        client.handleTakeoverDecision(.interrupt, ObservedInput(
            kind: .keyDown, keyCode: 6, userData: 0, time: 1.02, flags: nil, rawFlags: leftShiftRaw))
        island.wakeOrToggleVoice()
        #expect(state.listeningPaused && !state.live && mic.stops == 1)
        #expect(!sent.contains { $0.type == EventType.inputNack })
        #expect(sent.contains { $0.type == EventType.liveStop && $0.data["keep_task"]?.bool == true })

        // 3. Releasing Left Shift right after Left Shift + Z must NOT interrupt either.
        client.handleTakeoverDecision(.interrupt, ObservedInput(
            kind: .flagsChanged, keyCode: nil, userData: 0, time: 1.05, flags: 0, rawFlags: 0))
        try await Task.sleep(for: .milliseconds(120))
        #expect(!sent.contains { $0.type == EventType.inputNack })
        #expect(state.label == .working && island.phase == .working)

        // 4. Left Shift + X fires -> exempted from takeover so task stops cleanly without touching mute state!
        client.handleTakeoverDecision(.interrupt, ObservedInput(
            kind: .flagsChanged, keyCode: nil, userData: 0, time: 1.5, flags: shiftBit, rawFlags: leftShiftRaw))
        client.handleTakeoverDecision(.interrupt, ObservedInput(
            kind: .keyDown, keyCode: 7, userData: 0, time: 1.52, flags: nil, rawFlags: leftShiftRaw))
        #expect(!sent.contains { $0.type == EventType.inputNack })

        // 5. Right Shift alone (for typing capital letters) interrupts IMMEDIATELY.
        client.handleTakeoverDecision(.interrupt, ObservedInput(
            kind: .flagsChanged, keyCode: nil, userData: 0, time: 2.0, flags: shiftBit, rawFlags: rightShiftRaw))
        #expect(sent.contains { $0.type == EventType.inputNack })
    }

    @Test func holdingLeftShiftAloneWithoutZOrXStillInterruptsAfterGraceWindow() async throws {
        let suite = "DecoupleVoicePauseFromTaskTests.leftShiftExpire.\(UUID().uuidString)"
        let (island, _, client, _, store) = makeOfficialIsland(suite: suite, mode: .drive)
        defer { store.removePersistentDomain(forName: suite); client.close() }
        var sent: [Envelope] = []
        client.connection.sentTap = { sent.append($0) }
        client.exemptShortcuts = [.defaultVoiceToggle, .defaultTaskToggle]
        client.muteModifierGrace = 0.05

        island.send(.invoke)
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisStarDive)]))
        client.handle(Envelope(type: EventType.labelUpdated, ts: 2, data: ["label": "Working"]))
        island.refresh()
        sent.removeAll()

        let shiftBit = Shortcut.defaultVoiceToggle.cgModifierFlags
        let leftShiftRaw = shiftBit | Shortcut.deviceLeftShiftMask
        client.handleTakeoverDecision(.interrupt, ObservedInput(
            kind: .flagsChanged, keyCode: nil, userData: 0, time: 1.0, flags: shiftBit, rawFlags: leftShiftRaw))
        #expect(!sent.contains { $0.type == EventType.inputNack })

        try await Task.sleep(for: .milliseconds(110))
        #expect(sent.contains { $0.type == EventType.inputNack })
    }

    @Test func globalShortcutTapSwallowsLeftShiftZAndXOverridesOtherAppsButPassesRightShiftAndOwnEvents() {
        let tap = GlobalShortcutTap()
        var voiceHits = 0
        var taskHits = 0
        tap.setBindings([
            .init(shortcut: .defaultVoiceToggle) { voiceHits += 1 },
            .init(shortcut: .defaultTaskToggle) { taskHits += 1 },
        ])

        let leftShift = UInt64(0x0002_0000) | Shortcut.deviceLeftShiftMask
        let rightShift = UInt64(0x0002_0000) | Shortcut.deviceRightShiftMask

        // Left Shift + Z keyDown -> swallowed & triggers once; autorepeat swallowed without re-firing; keyUp swallowed.
        #expect(tap.handleEvent(isKeyDown: true, keyCode: 6, rawFlags: leftShift, userData: 0, isAutorepeat: false) == .swallow)
        #expect(voiceHits == 1)
        #expect(tap.handleEvent(isKeyDown: true, keyCode: 6, rawFlags: leftShift, userData: 0, isAutorepeat: true) == .swallow)
        #expect(voiceHits == 1)
        #expect(tap.handleEvent(isKeyDown: false, keyCode: 6, rawFlags: 0, userData: 0, isAutorepeat: false) == .swallow)

        // Left Shift + X keyDown -> swallowed & triggers task toggle once.
        #expect(tap.handleEvent(isKeyDown: true, keyCode: 7, rawFlags: leftShift, userData: 0, isAutorepeat: false) == .swallow)
        #expect(taskHits == 1)
        #expect(tap.handleEvent(isKeyDown: false, keyCode: 7, rawFlags: 0, userData: 0, isAutorepeat: false) == .swallow)

        // Right Shift + Z / X -> passes through so uppercase typing works!
        #expect(tap.handleEvent(isKeyDown: true, keyCode: 6, rawFlags: rightShift, userData: 0, isAutorepeat: false) == .passThrough)
        #expect(tap.handleEvent(isKeyDown: true, keyCode: 7, rawFlags: rightShift, userData: 0, isAutorepeat: false) == .passThrough)
        #expect(voiceHits == 1 && taskHits == 1)

        // StarDive's own synthesized keystrokes -> pass through!
        #expect(tap.handleEvent(isKeyDown: true, keyCode: 6, rawFlags: leftShift, userData: StarDive.eventTag, isAutorepeat: false) == .passThrough)
        #expect(voiceHits == 1)

        // While recording a shortcut in Settings -> pass through, with multi-recorder token safety!
        let tokenA = GlobalShortcutTap.beginRecordingSuspension()
        let tokenB = GlobalShortcutTap.beginRecordingSuspension()
        #expect(tap.handleEvent(isKeyDown: true, keyCode: 6, rawFlags: leftShift, userData: 0, isAutorepeat: false) == .passThrough)
        GlobalShortcutTap.endRecordingSuspension(tokenA)
        // Row B is still recording, so shortcuts must stay suspended until tokenB ends too.
        #expect(tap.handleEvent(isKeyDown: true, keyCode: 6, rawFlags: leftShift, userData: 0, isAutorepeat: false) == .passThrough)
        GlobalShortcutTap.endRecordingSuspension(tokenB)
        #expect(voiceHits == 1)

        // Synchronous preAction fires before async action returns; unmatched keyDown clears stale swallowedKeyCodes.
        var order: [String] = []
        tap.setBindings([
            .init(shortcut: .defaultVoiceToggle, preAction: { order.append("pre") }, action: { order.append("act") }),
        ])
        #expect(tap.handleEvent(isKeyDown: true, keyCode: 6, rawFlags: leftShift, userData: 0, isAutorepeat: false) == .swallow)
        #expect(order == ["pre", "act"])
        // Suppose keyUp was lost to Secure Input; a later normal keyDown(6) without Left Shift clears stale swallow.
        #expect(tap.handleEvent(isKeyDown: true, keyCode: 6, rawFlags: 0, userData: 0, isAutorepeat: false) == .passThrough)
        #expect(tap.handleEvent(isKeyDown: false, keyCode: 6, rawFlags: 0, userData: 0, isAutorepeat: false) == .passThrough)
    }

    @Test func driveModeCapsLockExemptsLeftShiftHoldsPumpUntilReleaseAndIgnoresPostTaskGraceExpiry() async throws {
        let suite = "DecoupleVoicePauseFromTaskTests.capsLockPump.\(UUID().uuidString)"
        let (island, state, client, _, store) = makeOfficialIsland(suite: suite, mode: .drive)
        defer { store.removePersistentDomain(forName: suite); client.close() }
        var sent: [Envelope] = []
        client.connection.sentTap = { sent.append($0) }
        client.exemptShortcuts = [.defaultVoiceToggle, .defaultTaskToggle]
        client.muteModifierGrace = 0.06

        island.send(.invoke)
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisStarDive)]))
        client.handle(Envelope(type: EventType.labelUpdated, ts: 2, data: ["label": "Working"]))
        island.refresh()
        sent.removeAll()

        let shiftBit = Shortcut.defaultVoiceToggle.cgModifierFlags
        let capsBit: UInt64 = 0x0001_0000
        let leftShiftCapsRaw = shiftBit | capsBit | Shortcut.deviceLeftShiftMask

        // 1. With Caps Lock ON, Left Shift prefix + Z must NOT trigger takeover!
        client.handleTakeoverDecision(.interrupt, ObservedInput(
            kind: .flagsChanged, keyCode: nil, userData: 0, time: 1.0, flags: shiftBit | capsBit, rawFlags: leftShiftCapsRaw))
        #expect(!sent.contains { $0.type == EventType.inputNack })

        client.noteExemptShortcutTriggered(modifiersStillHeld: true)
        #expect(client.isExemptModifierHoldActive)

        // 2. Releasing Left Shift while Caps Lock remains ON must release the pump hold without interrupting!
        client.handleTakeoverDecision(.interrupt, ObservedInput(
            kind: .flagsChanged, keyCode: nil, userData: 0, time: 1.05, flags: capsBit, rawFlags: capsBit))
        #expect(!client.isExemptModifierHoldActive)
        #expect(!sent.contains { $0.type == EventType.inputNack })

        // 3. If a task finishes cleanly while a grace timer is pending, timer expiry must NOT send a spurious NACK!
        client.handleTakeoverDecision(.interrupt, ObservedInput(
            kind: .flagsChanged, keyCode: nil, userData: 0, time: 2.0, flags: shiftBit, rawFlags: shiftBit | Shortcut.deviceLeftShiftMask))
        client.handle(Envelope(type: EventType.labelUpdated, ts: 2.01, data: ["label": "Listening"]))
        client.handle(Envelope(type: EventType.liveState, ts: 2.02, data: [
            "on": false, "audio_on": false, "task_active": false, "provider": .string(LiveProviders.raixisStarDive)]))
        try await Task.sleep(for: .milliseconds(100))
        #expect(!sent.contains { $0.type == EventType.inputNack })
        #expect(!state.hasActiveTask)
    }

    @Test func silentIdleManualMuteClearsDraftCaptureWhenPendingAudioPauseSettles() {
        let suite = "DecoupleVoicePauseFromTaskTests.silentMuteReset.\(UUID().uuidString)"
        let (island, state, client, _, store) = makeOfficialIsland(suite: suite)
        defer { store.removePersistentDomain(forName: suite); client.close() }

        island.wakeOrToggleVoice()
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisStarDive)]))
        island.refresh()

        // User was silent and manually mutes -> server emits live.state(on=false, task_active=false)
        // with NO draft transcript, which ClientSession consumes via pendingAudioPauses.
        island.wakeOrToggleVoice()
        client.handle(Envelope(type: EventType.liveState, ts: 2, data: [
            "on": false, "audio_on": false, "task_active": false, "provider": .string(LiveProviders.raixisStarDive)]))
        island.refresh()
        #expect(state.draft.isEmpty)

        // A later non-final user transcript must NOT hijack state.draft or force .typing!
        client.handle(Envelope(type: EventType.liveTranscript, ts: 3, data: [
            "role": "user", "text": "迟到的旧字幕", "final": false]))
        island.refresh()
        #expect(state.draft.isEmpty)
        #expect(island.phase != .typing)
    }

    @Test func idleManualMuteStarDiveFlushesWithoutDiscardAndTransitionsToDrainingTask() throws {
        let suite = "DecoupleVoicePauseFromTaskTests.idleMuteFlush.\(UUID().uuidString)"
        let (island, state, client, _, store) = makeOfficialIsland(suite: suite)
        defer { store.removePersistentDomain(forName: suite); client.close() }
        var sent: [Envelope] = []
        client.connection.sentTap = { sent.append($0) }

        #expect(island.phase == .hidden)
        island.wakeOrToggleVoice()
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisStarDive)]))
        island.refresh()
        #expect(state.live && island.phase == .listening)
        sent.removeAll()

        // Manual idle mute in StarDive must NOT send discard, so the brain can flush and run just-spoken speech.
        island.wakeOrToggleVoice()
        #expect(state.listeningPaused && !state.live)
        #expect(!sent.contains { $0.type == EventType.inputAudioEnd && $0.data["discard"]?.bool == true })
        let stopPayload = try sent.last(where: { $0.type == EventType.liveStop })?.payload(LiveStop.self)
        #expect(stopPayload?.keep_task == true)

        // Brain accepts the flushed utterance and keeps draining with task_active=true.
        client.handle(Envelope(type: EventType.liveState, ts: 2, data: [
            "on": false, "audio_on": false, "task_active": true, "provider": .string(LiveProviders.raixisStarDive)]))
        island.refresh()
        #expect(client.hasExplicitDrainingTask)
        #expect(state.drainingLiveTask)
        #expect(state.hasActiveTask)
        #expect(state.canStop)
        #expect(island.isTimeoutSuppressed)

        // Late user transcript still never hijacks draft (ADR 0002 pure-audio boundary preserved).
        client.handle(Envelope(type: EventType.liveTranscript, ts: 2.1, data: [
            "role": "user", "text": "不应转成草稿", "final": false]))
        #expect(state.draft.isEmpty)
        #expect(!sent.contains { $0.type == EventType.inputTextAppend })

        // Flushed task transitions into Thinking -> Working -> final reply -> clean retirement while muted.
        client.handle(Envelope(type: EventType.labelUpdated, ts: 2.2, data: ["label": "Working"]))
        island.refresh()
        #expect(island.phase == .working)

        client.handle(Envelope(type: EventType.liveTranscript, ts: 3.0, data: [
            "role": "agent", "text": "闭麦前说的需求已完成", "final": true]))
        client.handle(Envelope(type: EventType.liveState, ts: 3.1, data: [
            "on": false, "audio_on": false, "task_active": false, "provider": .string(LiveProviders.raixisStarDive)]))
        island.refresh()

        #expect(!client.hasDrainingLive)
        #expect(!state.drainingLiveTask)
        #expect(state.answer == "闭麦前说的需求已完成")
        #expect(island.phase == .reply)
    }

    @Test func idleManualMuteRejectedByGateOrVoiceprintRetiresCleanlyWhileStayingPaused() {
        let suite = "DecoupleVoicePauseFromTaskTests.idleMuteReject.\(UUID().uuidString)"
        let (island, state, client, _, store) = makeOfficialIsland(suite: suite)
        defer { store.removePersistentDomain(forName: suite); client.close() }

        island.wakeOrToggleVoice()
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisStarDive)]))
        island.refresh()

        // Brain enters draining briefly to verify flushed audio, then rejects it (voiceprint mismatch / noise).
        island.wakeOrToggleVoice()
        client.handle(Envelope(type: EventType.liveState, ts: 2, data: [
            "on": false, "audio_on": false, "task_active": true, "provider": .string(LiveProviders.raixisStarDive)]))
        island.refresh()
        #expect(state.drainingLiveTask && state.canStop)

        client.handle(Envelope(type: EventType.liveState, ts: 2.1, data: [
            "on": false, "audio_on": false, "task_active": false, "provider": .string(LiveProviders.raixisStarDive)]))
        island.refresh()
        #expect(!client.hasDrainingLive)
        #expect(!state.drainingLiveTask)
        #expect(state.listeningPaused && !state.live)
        #expect(island.phase == .listening)
    }

    @Test func idleManualMuteNonStarDiveProviderStillDiscardsBeforeStopping() throws {
        let suite = "DecoupleVoicePauseFromTaskTests.nonStarDiveDiscard.\(UUID().uuidString)"
        let (island, state, client, _, store) = makeOfficialIsland(suite: suite)
        defer { store.removePersistentDomain(forName: suite); client.close() }
        var sent: [Envelope] = []
        client.connection.sentTap = { sent.append($0) }

        // Force a non-StarDive live provider (hosted Doubao / Seed-Realtime).
        state.raixisStatus = .signedIn(RaixisAccount.Profile(
            email: "u@example.com", displayName: "User", credits: 100,
            realtimeAvailable: true, stardiveAvailable: false
        ))
        state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
        island.wakeOrToggleVoice()
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisRealtime)]))
        island.refresh()
        #expect(state.live && !state.usesStarDive)
        sent.removeAll()

        // Non-StarDive idle manual mute must keep discarding buffered audio before stopping live.
        island.wakeOrToggleVoice()
        #expect(sent.contains { $0.type == EventType.inputAudioEnd && $0.data["discard"]?.bool == true })
        let stopPayload = try sent.last(where: { $0.type == EventType.liveStop })?.payload(LiveStop.self)
        #expect(stopPayload?.keep_task == true)
    }

    @Test func sleepAndSilenceTimeoutDiscardAudioWithoutCapturingDraft() {
        let suite = "DecoupleVoicePauseFromTaskTests.nonManualDiscard.\(UUID().uuidString)"
        let (island, state, client, _, store) = makeOfficialIsland(suite: suite)
        defer { store.removePersistentDomain(forName: suite); client.close() }
        var sent: [Envelope] = []
        client.connection.sentTap = { sent.append($0) }

        island.wakeOrToggleVoice()
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisStarDive)]))
        island.refresh()
        sent.removeAll()

        // Idle silence timeout must discard buffered audio and ignore any late non-final transcript.
        state.pauseListening(byIdleSilence: true)
        #expect(sent.contains { $0.type == EventType.inputAudioEnd && $0.data["discard"]?.bool == true })
        #expect(sent.contains { $0.type == EventType.liveStop })
        client.handle(Envelope(type: EventType.liveTranscript, ts: 2, data: [
            "role": "user", "text": "不应保留", "final": false]))
        #expect(state.draft.isEmpty)

        // System sleep must also discard buffered audio before hard-stopping live.
        client.handle(Envelope(type: EventType.liveState, ts: 2.5, data: [
            "on": false, "audio_on": false, "task_active": false, "provider": .string(LiveProviders.raixisStarDive)]))
        island.wakeOrToggleVoice()
        client.handle(Envelope(type: EventType.liveState, ts: 3, data: [
            "on": true, "provider": .string(LiveProviders.raixisStarDive)]))
        sent.removeAll()
        state.handleSystemSleep()
        #expect(sent.contains { $0.type == EventType.inputAudioEnd && $0.data["discard"]?.bool == true })
        #expect(sent.contains { $0.type == EventType.liveStop && $0.data["keep_task"] == nil })
    }

    @Test func soloLeftShiftPassesThroughUntouchedWhileLeftShiftZAndXStillSwallow() throws {
        // Event tap mask must only subscribe to keyDown/keyUp — never flagsChanged or mouse/scroll —
        // so solo Shift taps (e.g. Doubao IME 中/英 toggle) are never intercepted or locked.
        let mask = GlobalShortcutTap.eventMask
        #expect(mask & (CGEventMask(1) << CGEventType.keyDown.rawValue) != 0)
        #expect(mask & (CGEventMask(1) << CGEventType.keyUp.rawValue) != 0)
        #expect(mask & (CGEventMask(1) << CGEventType.flagsChanged.rawValue) == 0)
        #expect(mask & (CGEventMask(1) << CGEventType.leftMouseDown.rawValue) == 0)
        #expect(mask & (CGEventMask(1) << CGEventType.scrollWheel.rawValue) == 0)
        #expect(mask & (CGEventMask(1) << 14) == 0)

        let tap = GlobalShortcutTap()
        var voiceHits = 0
        var taskHits = 0
        tap.setBindings([
            .init(shortcut: .defaultVoiceToggle) { voiceHits += 1 },
            .init(shortcut: .defaultTaskToggle) { taskHits += 1 },
        ])

        let shiftBit = UInt64(0x0002_0000)
        let capsBit = UInt64(0x0001_0000)
        let leftShift = shiftBit | Shortcut.deviceLeftShiftMask
        let rightShift = shiftBit | Shortcut.deviceRightShiftMask

        let makeFlags = { (code: CGKeyCode, flags: UInt64, ts: CGEventTimestamp) throws -> CGEvent in
            let ev = try #require(CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: true))
            ev.type = .flagsChanged
            ev.flags = CGEventFlags(rawValue: flags)
            ev.timestamp = ts
            return ev
        }
        let makeKey = { (code: CGKeyCode, down: Bool, flags: UInt64) throws -> CGEvent in
            let ev = try #require(CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: down))
            ev.flags = CGEventFlags(rawValue: flags)
            return ev
        }

        // 1. Solo Left Shift tap (short or long): BOTH down and up pass through untouched immediately.
        #expect(tap.handleCGEvent(type: .flagsChanged, event: try makeFlags(56, leftShift, 1000), dispatchAsync: false) != nil)
        #expect(tap.handleCGEvent(type: .flagsChanged, event: try makeFlags(56, 0, 1120), dispatchAsync: false) != nil)
        #expect(tap.handleCGEvent(type: .flagsChanged, event: try makeFlags(56, leftShift, 2000), dispatchAsync: false) != nil)
        #expect(tap.handleCGEvent(type: .flagsChanged, event: try makeFlags(56, 0, 3500), dispatchAsync: false) != nil)

        // 2. Left Shift + X: Left Shift flagsChanged passes through, while X keyDown/keyUp are swallowed and fire once.
        #expect(tap.handleCGEvent(type: .flagsChanged, event: try makeFlags(56, leftShift, 4000), dispatchAsync: false) != nil)
        #expect(tap.handleCGEvent(type: .keyDown, event: try makeKey(7, true, leftShift), dispatchAsync: false) == nil)
        #expect(tap.handleCGEvent(type: .keyUp, event: try makeKey(7, false, leftShift), dispatchAsync: false) == nil)
        #expect(tap.handleCGEvent(type: .flagsChanged, event: try makeFlags(56, 0, 4150), dispatchAsync: false) != nil)
        #expect(taskHits == 1)

        // 3. Left Shift + Z (Caps Lock ON, release Shift before Z): Z down/up swallowed, flagsChanged untouched.
        let leftShiftCaps = leftShift | capsBit
        #expect(tap.handleCGEvent(type: .flagsChanged, event: try makeFlags(56, leftShiftCaps, 5000), dispatchAsync: false) != nil)
        #expect(tap.handleCGEvent(type: .keyDown, event: try makeKey(6, true, leftShiftCaps), dispatchAsync: false) == nil)
        #expect(tap.handleCGEvent(type: .flagsChanged, event: try makeFlags(56, capsBit, 5100), dispatchAsync: false) != nil)
        #expect(tap.handleCGEvent(type: .keyUp, event: try makeKey(6, false, capsBit), dispatchAsync: false) == nil)
        #expect(voiceHits == 1)

        // 4. Left Shift + A (unbound uppercase) and Right Shift + Z / X pass through untouched.
        #expect(tap.handleCGEvent(type: .flagsChanged, event: try makeFlags(56, leftShift, 6000), dispatchAsync: false) != nil)
        #expect(tap.handleCGEvent(type: .keyDown, event: try makeKey(0, true, leftShift), dispatchAsync: false) != nil)
        #expect(tap.handleCGEvent(type: .keyUp, event: try makeKey(0, false, leftShift), dispatchAsync: false) != nil)
        #expect(tap.handleCGEvent(type: .flagsChanged, event: try makeFlags(56, 0, 6100), dispatchAsync: false) != nil)
        #expect(tap.handleCGEvent(type: .flagsChanged, event: try makeFlags(60, rightShift, 7000), dispatchAsync: false) != nil)
        #expect(tap.handleCGEvent(type: .keyDown, event: try makeKey(6, true, rightShift), dispatchAsync: false) != nil)
        #expect(tap.handleCGEvent(type: .keyDown, event: try makeKey(7, true, rightShift), dispatchAsync: false) != nil)
        #expect(voiceHits == 1 && taskHits == 1)

        // 5. Starting ShortcutRecorder suspension mid-chord still swallows matching orphan keyUp while passing new keyDown.
        #expect(tap.handleCGEvent(type: .keyDown, event: try makeKey(6, true, leftShift), dispatchAsync: false) == nil)
        let recToken = GlobalShortcutTap.beginRecordingSuspension()
        #expect(tap.handleCGEvent(type: .keyUp, event: try makeKey(6, false, leftShift), dispatchAsync: false) == nil)
        #expect(tap.handleCGEvent(type: .keyDown, event: try makeKey(6, true, leftShift), dispatchAsync: false) != nil)
        #expect(tap.handleCGEvent(type: .keyUp, event: try makeKey(6, false, leftShift), dispatchAsync: false) != nil)
        GlobalShortcutTap.endRecordingSuspension(recToken)
        #expect(voiceHits == 2)
    }

    @Test func clientSessionExemptPrefixArmsGraceNeverDeadlocksPumpOnLostShiftUpAndIgnoresBackground() async throws {
        // A) Drive mode: queued command stays held during exempt prefix/chord, resumes on cap expiry
        //    even if Left Shift UP is lost to Secure Input, and resumes immediately on release.
        let driveSuite = "DecoupleVoicePauseFromTaskTests.pumpCap.\(UUID().uuidString)"
        let (island, _, client, _, store) = makeOfficialIsland(suite: driveSuite, mode: .drive)
        defer { store.removePersistentDomain(forName: driveSuite); client.close() }
        var sent: [Envelope] = []
        var completed: [String] = []
        client.connection.sentTap = { sent.append($0) }
        client.events.commandDone = { cmd, _ in completed.append(cmd.cmd_id) }
        client.exemptShortcuts = [.defaultVoiceToggle, .defaultTaskToggle]
        client.muteModifierGrace = 0.05
        client.exemptReleaseCap = 0.08

        island.send(.invoke)
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisStarDive)]))
        client.handle(Envelope(type: EventType.labelUpdated, ts: 2, data: ["label": "Working"]))
        sent.removeAll()

        let shiftBit = Shortcut.defaultVoiceToggle.cgModifierFlags
        let leftShiftRaw = shiftBit | Shortcut.deviceLeftShiftMask

        // UserInputTap observes Left Shift DOWN natively -> arms muteModifierGrace and holds pump().
        client.handleTakeoverDecision(.interrupt, ObservedInput(
            kind: .flagsChanged, keyCode: 56, userData: 0, time: 1.0, flags: shiftBit, rawFlags: leftShiftRaw))
        #expect(client.isExemptModifierHoldActive)

        // Enqueue a real read-only command while Left Shift is held -> pump() must hold it!
        client.handle(Envelope(type: EventType.commands, ts: 3, data: [
            "cmds": [["cmd_id": "hold-cap", "line": "answer \"HoldCap\"", "mode": "drive"]]]))
        #expect(completed.isEmpty)

        // Exempt chord fires (Left Shift + Z) -> arms bounded exemptReleaseCap (0.08s).
        client.noteExemptShortcutTriggered(modifiersStillHeld: true)
        #expect(client.isExemptModifierHoldActive)
        #expect(completed.isEmpty)

        // Simulate Left Shift UP lost to Secure Input: after 0.08s cap expires, pump() MUST dispatch "hold-cap"!
        for _ in 0..<80 where !completed.contains("hold-cap") {
            try await Task.sleep(for: .milliseconds(20))
        }
        #expect(!client.isExemptModifierHoldActive)
        #expect(completed.contains("hold-cap"))

        // Native Left Shift UP resumes pump() immediately without waiting for cap.
        client.exemptReleaseCap = 5.0
        client.handleTakeoverDecision(.interrupt, ObservedInput(
            kind: .flagsChanged, keyCode: 56, userData: 0, time: 2.0, flags: shiftBit, rawFlags: leftShiftRaw))
        client.noteExemptShortcutTriggered(modifiersStillHeld: true)
        client.handle(Envelope(type: EventType.commands, ts: 4, data: [
            "cmds": [["cmd_id": "hold-release", "line": "answer \"HoldRelease\"", "mode": "drive"]]]))
        try await Task.sleep(for: .milliseconds(40))
        #expect(!completed.contains("hold-release"))
        client.handleTakeoverDecision(.interrupt, ObservedInput(
            kind: .flagsChanged, keyCode: 56, userData: 0, time: 2.05, flags: 0, rawFlags: 0))
        for _ in 0..<80 where !completed.contains("hold-release") {
            try await Task.sleep(for: .milliseconds(20))
        }
        #expect(!client.isExemptModifierHoldActive)
        #expect(completed.contains("hold-release"))

        // Holding Left Shift alone past muteModifierGrace (0.05s) sends input.nack (human takeover).
        sent.removeAll()
        client.handleTakeoverDecision(.interrupt, ObservedInput(
            kind: .flagsChanged, keyCode: 56, userData: 0, time: 3.0, flags: shiftBit, rawFlags: leftShiftRaw))
        for _ in 0..<80 where !sent.contains(where: { $0.type == EventType.inputNack }) {
            try await Task.sleep(for: .milliseconds(20))
        }
        #expect(sent.contains { $0.type == EventType.inputNack })

        // B) Background mode: exempt shortcut trigger must never hold pump()!
        let bgSuite = "DecoupleVoicePauseFromTaskTests.bgNoBlock.\(UUID().uuidString)"
        let (_, _, bgClient, _, bgStore) = makeOfficialIsland(suite: bgSuite, mode: .background)
        defer { bgStore.removePersistentDomain(forName: bgSuite); bgClient.close() }
        var bgCompleted: [String] = []
        bgClient.events.commandDone = { cmd, _ in bgCompleted.append(cmd.cmd_id) }
        bgClient.exemptShortcuts = [.defaultVoiceToggle, .defaultTaskToggle]
        bgClient.exemptReleaseCap = 5.0
        bgClient.noteExemptShortcutTriggered(modifiersStillHeld: true)
        #expect(!bgClient.isExemptModifierHoldActive)
        bgClient.handle(Envelope(type: EventType.commands, ts: 1, data: [
            "cmds": [["cmd_id": "bg-1", "line": "answer \"BgOK\"", "mode": "background"]]]))
        for _ in 0..<80 where bgCompleted.isEmpty {
            try await Task.sleep(for: .milliseconds(20))
        }
        #expect(bgCompleted == ["bg-1"])
    }
}
