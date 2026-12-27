import FreefallCore
import Testing

@Suite struct TransientFocusPolicyTests {
    @Test func securityAndAuthPromptsAreClassifiedDistinctlyFromHelpersAndApps() {
        #expect(TransientFocusPolicy.classify(bundleID: "com.apple.SecurityAgent") == .securityPrompt)
        #expect(TransientFocusPolicy.classify(bundleID: "com.apple.TCC.UserNotificationCenter") == .securityPrompt)
        #expect(TransientFocusPolicy.classify(bundleID: "com.apple.LocalAuthentication.UIAgent") == .securityPrompt)
        #expect(TransientFocusPolicy.classify(bundleID: "com.apple.universalaccessAuthWarn") == .securityPrompt)
        #expect(TransientFocusPolicy.classify(bundleID: "com.apple.TextInputMenuAgent") == .benignHelper)
        #expect(TransientFocusPolicy.classify(bundleID: "com.apple.ViewBridgeAuxiliary") == .benignHelper)
        #expect(TransientFocusPolicy.classify(bundleID: "com.apple.inputmethod.SCIM") == .benignHelper)
        #expect(TransientFocusPolicy.classify(bundleID: "com.apple.Safari") == .application)
        #expect(TransientFocusPolicy.classify(bundleID: nil) == .application)
        #expect(TransientFocusPolicy.classify(bundleID: "   ") == .application)
    }

    @Test func finalReviewGateEnforcesPhysicalTakeoverCooldownWithoutBypassingEpochFloor() {
        let gate = FinalReviewGate(takeoverCooldownSeconds: 0.45)

        // F3: Server-side voice interruption must NOT arm the physical takeover cooldown.
        gate.recordInterrupt(at: 5.0, advanceEpoch: false, physicalTakeover: false)
        #expect(gate.inTakeoverCooldown(at: 5.10) == false)
        let afterVoiceInterrupt = gate.evaluateAction(ActionReviewContext(
            frameTs: 5.05,
            capturedTs: 5.05,
            epoch: 3,
            nowTs: 5.10,
            isMutating: true
        ))
        #expect(afterVoiceInterrupt == .allow(remainingWaitMs: nil))

        // Physical takeover arms cooldown.
        gate.recordInterrupt(at: 10.0, advanceEpoch: false, physicalTakeover: true)

        // F2: Within cooldown, a fresh higher-epoch command is vetoed for cooldown,
        // AND still raises minAcceptedEpoch so an older epoch cannot execute later.
        let duringCooldown = gate.evaluateAction(ActionReviewContext(
            frameTs: 10.10,
            capturedTs: 10.10,
            epoch: 7,
            nowTs: 10.20,
            isMutating: true
        ))
        #expect(duringCooldown == .veto(gate: .gate1TemporalEpoch, error: "stale_context", detail: "takeover_cooldown"))
        #expect(gate.minAcceptedEpoch == 7)
        #expect(gate.inTakeoverCooldown(at: 10.20) == true)

        // Read-only action during cooldown is still allowed when frame & epoch are valid.
        let readOnlyDuringCooldown = gate.evaluateAction(ActionReviewContext(
            frameTs: 10.10,
            capturedTs: 10.10,
            epoch: 7,
            nowTs: 10.20,
            isMutating: false
        ))
        #expect(readOnlyDuringCooldown == .allow(remainingWaitMs: nil))

        // F3: Continued physical typing extends the quiescent cooldown window.
        gate.recordPhysicalActivity(at: 10.30)
        #expect(gate.inTakeoverCooldown(at: 10.60) == true)
        #expect(gate.inTakeoverCooldown(at: 10.80) == false)

        // F2: After cooldown elapses, superseded epoch 6 is STILL rejected while epoch 7 proceeds.
        let staleEpochAfterCooldown = gate.evaluateAction(ActionReviewContext(
            frameTs: 10.40,
            capturedTs: 10.40,
            epoch: 6,
            nowTs: 10.80,
            isMutating: true
        ))
        #expect(staleEpochAfterCooldown == .veto(gate: .gate1TemporalEpoch, error: "stale_context", detail: "epoch_superseded"))

        let freshAfterCooldown = gate.evaluateAction(ActionReviewContext(
            frameTs: 10.40,
            capturedTs: 10.40,
            epoch: 7,
            nowTs: 10.80,
            isMutating: true
        ))
        #expect(freshAfterCooldown == .allow(remainingWaitMs: nil))
    }

    @Test func eventPlannerAvoidsSplittingMultiSpaceRunsAcrossUnicodeChunkBoundary() throws {
        var held = HeldState()
        for text in [
            "1234567890123456789  end",    // 19 chars + 2 spaces
            "123456789012345678    end",   // 18 chars + 4 spaces
            "12345678901234567    end",    // 17 chars + 4 spaces
        ] {
            let events = try EventPlanner.plan(.type(text: text), mapping: nil, held: &held)
            let chunks = events.compactMap(\.text)
            #expect(chunks.joined() == text)
            #expect(chunks.count == 2)
            #expect(!chunks[0].hasSuffix(" "))
            #expect(chunks[1].hasPrefix("  "))
        }
    }
}
