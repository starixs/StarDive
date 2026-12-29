import CoreFoundation
import Foundation

/// Backing preference store for `PeriodSubstitutionGuard`, injectable so unit tests
/// remain strictly offline and never mutate the host macOS user's global preferences.
public protocol PeriodSubstitutionStore: AnyObject, Sendable {
    /// Current explicit value of `NSAutomaticPeriodSubstitutionEnabled` in `NSGlobalDomain`,
    /// or `nil` when unset (macOS defaults unset to enabled).
    func readGlobalPeriodSubstitution() -> Bool?
    /// Write `Bool` or pass `nil` to remove the key from `NSGlobalDomain`. Returns true when synced.
    @discardableResult
    func writeGlobalPeriodSubstitution(_ value: Bool?) -> Bool
    /// Crash-recovery marker persisted in StarDive's own defaults domain.
    func readRecoveryState() -> PeriodSubstitutionRecoveryState?
    @discardableResult
    func writeRecoveryState(_ state: PeriodSubstitutionRecoveryState?) -> Bool
}

public struct PeriodSubstitutionRecoveryState: Equatable, Sendable {
    public let hadExplicitValue: Bool
    public let originalValue: Bool

    public init(hadExplicitValue: Bool, originalValue: Bool) {
        self.hadExplicitValue = hadExplicitValue
        self.originalValue = originalValue
    }
}

public final class LivePeriodSubstitutionStore: PeriodSubstitutionStore, @unchecked Sendable {
    private static let globalKey = "NSAutomaticPeriodSubstitutionEnabled" as CFString
    private static let pendingKey = "stardive.periodSubstitutionRestorePending"
    private static let hadValueKey = "stardive.periodSubstitutionHadValue"
    private static let originalValueKey = "stardive.periodSubstitutionOriginalValue"

    private let defaults: UserDefaults

    public init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
    }

    public func readGlobalPeriodSubstitution() -> Bool? {
        guard let raw = CFPreferencesCopyValue(
            Self.globalKey,
            kCFPreferencesAnyApplication,
            kCFPreferencesCurrentUser,
            kCFPreferencesAnyHost
        ) else {
            return nil
        }
        if let num = raw as? NSNumber {
            return num.boolValue
        }
        return nil
    }

    @discardableResult
    public func writeGlobalPeriodSubstitution(_ value: Bool?) -> Bool {
        let cfValue: CFPropertyList? = value.map { $0 ? kCFBooleanTrue : kCFBooleanFalse }
        CFPreferencesSetValue(
            Self.globalKey,
            cfValue,
            kCFPreferencesAnyApplication,
            kCFPreferencesCurrentUser,
            kCFPreferencesAnyHost
        )
        return CFPreferencesSynchronize(
            kCFPreferencesAnyApplication,
            kCFPreferencesCurrentUser,
            kCFPreferencesAnyHost
        )
    }

    public func readRecoveryState() -> PeriodSubstitutionRecoveryState? {
        guard defaults.bool(forKey: Self.pendingKey) else { return nil }
        return PeriodSubstitutionRecoveryState(
            hadExplicitValue: defaults.bool(forKey: Self.hadValueKey),
            originalValue: defaults.bool(forKey: Self.originalValueKey)
        )
    }

    @discardableResult
    public func writeRecoveryState(_ state: PeriodSubstitutionRecoveryState?) -> Bool {
        if let state {
            defaults.set(state.hadExplicitValue, forKey: Self.hadValueKey)
            defaults.set(state.originalValue, forKey: Self.originalValueKey)
            defaults.set(true, forKey: Self.pendingKey)
        } else {
            defaults.removeObject(forKey: Self.pendingKey)
            defaults.removeObject(forKey: Self.hadValueKey)
            defaults.removeObject(forKey: Self.originalValueKey)
        }
        return CFPreferencesSynchronize(
            kCFPreferencesCurrentApplication,
            kCFPreferencesCurrentUser,
            kCFPreferencesAnyHost
        )
    }
}

/// Temporarily suppresses macOS double-space-to-period substitution while synthetic
/// keyboard typing emits consecutive spaces (e.g. code indentation, Markdown, CLI args).
///
/// Reference-counted, idempotent, and crash-recoverable: persists a recovery marker before
/// changing the global preference so a prior abrupt termination restores the exact setting
/// on next launch.
public final class PeriodSubstitutionGuard: @unchecked Sendable {
    public static let shared = PeriodSubstitutionGuard(store: LivePeriodSubstitutionStore())

    private let lock = NSLock()
    private let store: PeriodSubstitutionStore
    private var activeDepth = 0
    private var savedState: PeriodSubstitutionRecoveryState?

    public init(store: PeriodSubstitutionStore) {
        self.store = store
    }

    /// Only texts containing consecutive ASCII spaces can trigger double-space-to-period.
    public static func needsGuard(for text: String) -> Bool {
        text.contains("  ")
    }

    /// Restore any preference left disabled by a previous crashed run.
    @discardableResult
    public func recoverIfNeeded() -> Bool {
        lock.withLock {
            guard activeDepth == 0, let pending = store.readRecoveryState() else {
                return false
            }
            guard store.writeGlobalPeriodSubstitution(pending.hadExplicitValue ? pending.originalValue : nil) else {
                return false
            }
            store.writeRecoveryState(nil)
            return true
        }
    }

    public func begin() {
        lock.withLock {
            activeDepth += 1
            guard activeDepth == 1 else { return }
            if let priorCrash = store.readRecoveryState() {
                savedState = priorCrash
                store.writeGlobalPeriodSubstitution(false)
                return
            }
            let existing = store.readGlobalPeriodSubstitution()
            // macOS enables double-space period substitution by default when unset.
            guard existing != false else {
                savedState = nil
                return
            }
            let state = PeriodSubstitutionRecoveryState(
                hadExplicitValue: existing != nil,
                originalValue: existing ?? true
            )
            // Fail closed: never alter host preferences unless the crash-recovery marker synced.
            guard store.writeRecoveryState(state) else {
                savedState = nil
                return
            }
            savedState = state
            store.writeGlobalPeriodSubstitution(false)
        }
    }

    public func end() {
        lock.withLock {
            guard activeDepth > 0 else { return }
            activeDepth -= 1
            guard activeDepth == 0 else { return }
            guard let state = savedState else { return }
            savedState = nil
            // Keep recovery marker intact when global sync fails so next launch retries restoration.
            if store.writeGlobalPeriodSubstitution(state.hadExplicitValue ? state.originalValue : nil) {
                store.writeRecoveryState(nil)
            }
        }
    }
}
