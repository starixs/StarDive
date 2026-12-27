import Foundation
@testable import FreefallClient
import FreefallCore
import Testing

private final class FakePeriodStore: PeriodSubstitutionStore, @unchecked Sendable {
    var globalValue: Bool?
    var recovery: PeriodSubstitutionRecoveryState?
    var writeHistory: [Bool?] = []
    var globalSyncSucceeds = true
    var recoverySyncSucceeds = true

    init(globalValue: Bool? = nil, recovery: PeriodSubstitutionRecoveryState? = nil) {
        self.globalValue = globalValue
        self.recovery = recovery
    }

    func readGlobalPeriodSubstitution() -> Bool? { globalValue }

    @discardableResult
    func writeGlobalPeriodSubstitution(_ value: Bool?) -> Bool {
        writeHistory.append(value)
        guard globalSyncSucceeds else { return false }
        globalValue = value
        return true
    }

    func readRecoveryState() -> PeriodSubstitutionRecoveryState? { recovery }

    @discardableResult
    func writeRecoveryState(_ state: PeriodSubstitutionRecoveryState?) -> Bool {
        guard recoverySyncSucceeds else { return false }
        recovery = state
        return true
    }
}

@Suite struct MacInputBoundaryHardeningTests {
    @Test func executorRefusesKeyboardEventsWhenSecureInputIsActiveIncludingAfterBlockingPreCheck() {
        let poster = RecordingPoster()
        let exec = Executor(mode: .drive, poster: poster)
        var secure = false
        exec.isSecureInputEnabled = { secure }

        let holdOut = exec.execute(.hold(key: "shift"), mapping: nil)
        #expect(holdOut.ok)
        #expect(exec.held.keys == ["shift"])

        // Turn on macOS Secure Event Input: typing and key press fail closed and release held keys.
        secure = true
        let typeOut = exec.execute(.type(text: "hello"), mapping: nil)
        #expect(!typeOut.ok)
        #expect(typeOut.error == "stale_target")
        #expect(typeOut.observed["reason"] == "secure_input_active")
        #expect(exec.held.isEmpty)
        #expect(poster.log.contains { $0.0.kind == .keyUp && $0.0.key == "shift" })
        #expect(!poster.log.contains { $0.0.kind == .unicode })

        let keyOut = exec.execute(.press(keys: ["a"]), mapping: nil)
        #expect(!keyOut.ok)
        #expect(keyOut.error == "stale_target")
        #expect(keyOut.observed["reason"] == "secure_input_active")

        // F1: Secure Event Input activating DURING a blocking pre-dispatch check must still refuse before poster.post.
        let store = FakePeriodStore(globalValue: true)
        let racePoster = RecordingPoster()
        let raceExec = Executor(mode: .drive, poster: racePoster)
        var raceSecure = false
        raceExec.isSecureInputEnabled = { raceSecure }
        raceExec.periodSubstitutionGuard = PeriodSubstitutionGuard(store: store)
        let raceOut = raceExec.execute(.type(text: "    secret"), mapping: nil, preDispatchCheck: {
            raceSecure = true
            return nil
        })
        #expect(!raceOut.ok)
        #expect(raceOut.error == "stale_target")
        #expect(raceOut.observed["reason"] == "secure_input_active")
        #expect(racePoster.log.isEmpty)
        // Zero-posted refusal must never mutate host NSGlobalDomain preferences.
        #expect(store.writeHistory.isEmpty)
        #expect(store.globalValue == true)
        #expect(store.recovery == nil)
    }

    @Test func periodSubstitutionGuardIsIdempotentCrashRecoverableAndPreservesMarkerOnSyncFailure() {
        let store = FakePeriodStore(globalValue: nil)
        let guardObj = PeriodSubstitutionGuard(store: store)

        #expect(!PeriodSubstitutionGuard.needsGuard(for: "hello world"))
        #expect(PeriodSubstitutionGuard.needsGuard(for: "func  main()"))

        // Ref-counted begin/end disables substitution and restores unset (nil) on exit.
        guardObj.begin()
        #expect(store.globalValue == false)
        #expect(store.recovery == PeriodSubstitutionRecoveryState(hadExplicitValue: false, originalValue: true))
        guardObj.begin()
        guardObj.end()
        #expect(store.globalValue == false)
        guardObj.end()
        #expect(store.globalValue == nil)
        #expect(store.recovery == nil)
        #expect(store.writeHistory == [false, nil])

        // F4: If recovery marker fails to sync in begin(), global pref must not be touched.
        let failingMarkerStore = FakePeriodStore(globalValue: true)
        failingMarkerStore.recoverySyncSucceeds = false
        let failingGuard = PeriodSubstitutionGuard(store: failingMarkerStore)
        failingGuard.begin()
        failingGuard.end()
        #expect(failingMarkerStore.writeHistory.isEmpty)
        #expect(failingMarkerStore.globalValue == true)

        // F4: If restoring global pref fails in end() or recoverIfNeeded(), marker stays intact for retry.
        let syncFailStore = FakePeriodStore(globalValue: true)
        let syncGuard = PeriodSubstitutionGuard(store: syncFailStore)
        syncGuard.begin()
        #expect(syncFailStore.globalValue == false)
        syncFailStore.globalSyncSucceeds = false
        syncGuard.end()
        #expect(syncFailStore.recovery != nil)
        #expect(!syncGuard.recoverIfNeeded())
        #expect(syncFailStore.recovery != nil)

        // Once sync succeeds, recoverIfNeeded() restores true and clears marker.
        syncFailStore.globalSyncSucceeds = true
        #expect(syncGuard.recoverIfNeeded())
        #expect(syncFailStore.globalValue == true)
        #expect(syncFailStore.recovery == nil)
    }

    @Test func executorAppliesPeriodSubstitutionGuardForConsecutiveSpaceTyping() {
        let store = FakePeriodStore(globalValue: true)
        let poster = RecordingPoster()
        let exec = Executor(mode: .drive, poster: poster)
        exec.periodSubstitutionGuard = PeriodSubstitutionGuard(store: store)

        let out = exec.execute(.type(text: "    indented"), mapping: nil)
        #expect(out.ok)
        #expect(store.writeHistory == [false, true])
        #expect(store.globalValue == true)
        #expect(store.recovery == nil)
    }

    @Test func waitFrontmostAbortsOnSecurityPromptAndExtendsOnlyForBenignHelperWithinBound() {
        let poster = RecordingPoster()
        let exec = Executor(mode: .drive, poster: poster)
        var now = Date(timeIntervalSinceReferenceDate: 1_000.0)
        var sleeps = 0
        exec.waitNow = { now }
        exec.waitSleep = { us in
            sleeps += 1
            now = now.addingTimeInterval(Double(us) / 1_000_000.0)
        }
        exec.frontmostWait = 0.05

        // 1. Security prompt aborts immediately on poll 1 without sleeping.
        exec.frontmostPID = { 999 }
        exec.frontmostBundleID = { "com.apple.SecurityAgent" }
        #expect(!exec.waitFrontmost(42))
        #expect(sleeps == 0)

        // 2. Ordinary app never gets helper grace: recovery at t=0.08s (> 0.05s) times out.
        now = Date(timeIntervalSinceReferenceDate: 1_000.0)
        sleeps = 0
        var polls = 0
        exec.frontmostPID = {
            polls += 1
            return polls >= 5 ? 42 : 777
        }
        exec.frontmostBundleID = {
            polls < 5 ? "com.example.OtherApp" : "com.apple.Safari"
        }
        #expect(!exec.waitFrontmost(42))

        // 3. Benign helper present from poll 1 gets bounded grace (+min(0.05, 0.25) = +0.05s -> 0.10s total):
        //    recovery on poll 5 (t=0.08s) succeeds.
        now = Date(timeIntervalSinceReferenceDate: 1_000.0)
        sleeps = 0
        polls = 0
        exec.frontmostPID = {
            polls += 1
            return polls >= 5 ? 42 : 777
        }
        exec.frontmostBundleID = {
            polls < 5 ? "com.apple.ViewBridgeAuxiliary" : "com.apple.Safari"
        }
        #expect(exec.waitFrontmost(42))
        #expect(polls == 5)

        // 4. Benign helper still times out past the bounded grace (0.10s = 5 * 20ms sleeps).
        now = Date(timeIntervalSinceReferenceDate: 1_000.0)
        sleeps = 0
        exec.frontmostPID = { 777 }
        exec.frontmostBundleID = { "com.apple.ViewBridgeAuxiliary" }
        #expect(!exec.waitFrontmost(42))
        #expect(sleeps == 5)
        #expect(now.timeIntervalSinceReferenceDate >= 1_000.099)
        #expect(now.timeIntervalSinceReferenceDate < 1_000.15)
    }
}
