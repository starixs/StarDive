import CoreGraphics
import Foundation
import FreefallCore
import os

/// Active CGEventTap (`.headInsertEventTap`, `.defaultTap`) that intercepts
/// device-side global shortcuts (such as Left Shift + Z / Left Shift + X) while
/// StarDive is open, swallowing only matched `keyDown`/`keyUp` keystrokes before
/// other apps see them while leaving modifier-only events (such as solo Left
/// Shift for IME toggling), Right Shift typing, and StarDive's own synthesized
/// events completely untouched.
final class GlobalShortcutTap {
    struct Binding {
        let shortcut: Shortcut
        /// Runs synchronously inside the tap callback before swallowing the event
        /// (must be pure-memory/non-blocking, e.g. noting Drive-mode exemption).
        let preAction: (() -> Void)?
        let action: () -> Void

        init(shortcut: Shortcut, preAction: (() -> Void)? = nil, action: @escaping () -> Void) {
            self.shortcut = shortcut
            self.preAction = preAction
            self.action = action
        }
    }

    enum Action: Equatable { case passThrough, swallow }

    /// Only subscribe to `keyDown` and `keyUp` so solo modifier taps (such as
    /// single-tap Left Shift for Chinese/English IME switching) and pointer
    /// events are never intercepted, delayed, or locked by StarDive.
    static let eventMask: CGEventMask =
        (CGEventMask(1) << CGEventType.keyDown.rawValue)
        | (CGEventMask(1) << CGEventType.keyUp.rawValue)

    private static let recordingTokens = OSAllocatedUnfairLock(initialState: Set<UUID>())

    /// Begin suspending shortcut interception while a `ShortcutRecorder` captures
    /// keys. Returns a unique token so multiple recorders never clobber each other.
    @discardableResult
    static func beginRecordingSuspension() -> UUID {
        let token = UUID()
        recordingTokens.withLock { _ = $0.insert(token) }
        return token
    }

    static func endRecordingSuspension(_ token: UUID) {
        recordingTokens.withLock { _ = $0.remove(token) }
    }

    static var isSuspendedForRecording: Bool {
        recordingTokens.withLock { !$0.isEmpty }
    }

    private struct DisableStats {
        var timeoutCount = 0
        var userInputCount = 0
        var reenableFailureCount = 0
    }

    private let disableStats = OSAllocatedUnfairLock(initialState: DisableStats())
    var timeoutDisableCount: Int { disableStats.withLock { $0.timeoutCount } }
    var userInputDisableCount: Int { disableStats.withLock { $0.userInputCount } }
    var reenableFailureCount: Int { disableStats.withLock { $0.reenableFailureCount } }
    var logger: ClientLogStore = .shared

    private var bindings: [Binding] = []
    private var swallowedKeyCodes: Set<UInt16> = []
    private var tap: CFMachPort?
    private var source: CFRunLoopSource?

    var isActive: Bool { tap != nil }
    var isEnabled: Bool { tap.map { CGEvent.tapIsEnabled(tap: $0) } ?? false }
    var hasBindings: Bool { !bindings.isEmpty }

    func setBindings(_ next: [Binding]) {
        bindings = next
        swallowedKeyCodes.removeAll()
    }

    /// Pure event decision & dispatch helper for `keyDown`/`keyUp` events.
    @discardableResult
    func handleEvent(
        isKeyDown: Bool,
        keyCode: UInt16,
        rawFlags: UInt64,
        userData: Int64,
        isAutorepeat: Bool,
        dispatchAsync: Bool = false
    ) -> Action {
        guard userData != StarDive.eventTag else { return .passThrough }
        if !isKeyDown {
            return swallowedKeyCodes.remove(keyCode) != nil ? .swallow : .passThrough
        }
        guard !Self.isSuspendedForRecording else { return .passThrough }
        guard let matched = bindings.first(where: { $0.shortcut.matchesEventTap(keyCode: keyCode, rawFlags: rawFlags) }) else {
            // Clear any stale keyCode whose matching keyUp was lost (e.g. Secure Input).
            swallowedKeyCodes.remove(keyCode)
            return .passThrough
        }
        swallowedKeyCodes.insert(keyCode)
        if !isAutorepeat {
            matched.preAction?()
            let fn = matched.action
            if dispatchAsync {
                DispatchQueue.main.async { fn() }
            } else {
                fn()
            }
        }
        return .swallow
    }

    /// Processes a live `CGEvent`, returning `nil` only when a matched shortcut's
    /// `keyDown` or `keyUp` should be swallowed. All other event types (including
    /// `.flagsChanged`) pass through untouched.
    func handleCGEvent(
        type: CGEventType,
        event: CGEvent,
        dispatchAsync: Bool = true
    ) -> CGEvent? {
        guard type == .keyDown || type == .keyUp else { return event }
        let code = UInt16(event.getIntegerValueField(.keyboardEventKeycode))
        let rawFlags = event.flags.rawValue
        let userData = event.getIntegerValueField(.eventSourceUserData)
        let isRepeat = type == .keyDown && event.getIntegerValueField(.keyboardEventAutorepeat) != 0
        let result = handleEvent(
            isKeyDown: type == .keyDown,
            keyCode: code,
            rawFlags: rawFlags,
            userData: userData,
            isAutorepeat: isRepeat,
            dispatchAsync: dispatchAsync
        )
        return result == .swallow ? nil : event
    }

    /// Records a system tap-disable event (`.tapDisabledByTimeout` or
    /// `.tapDisabledByUserInput`), clears swallowed key state, attempts
    /// re-enabling, and logs the outcome + cumulative counters to `logger`.
    @discardableResult
    func handleTapDisabled(type: CGEventType, reenable: () -> Bool) -> Bool {
        swallowedKeyCodes.removeAll()
        let reenabled = reenable()
        let reason = type == .tapDisabledByTimeout ? "timeout" : "user_input"
        let counts = disableStats.withLock { stats -> (Int, Int, Int) in
            if type == .tapDisabledByTimeout {
                stats.timeoutCount += 1
            } else {
                stats.userInputCount += 1
            }
            if !reenabled {
                stats.reenableFailureCount += 1
            }
            return (stats.timeoutCount, stats.userInputCount, stats.reenableFailureCount)
        }
        logger.log(
            .input,
            level: reenabled ? .warning : .error,
            "global_shortcut_tap disabled reason=\(reason) reenabled=\(reenabled) timeout_count=\(counts.0) user_input_count=\(counts.1) reenable_failures=\(counts.2)"
        )
        return reenabled
    }

    /// Install on the main run loop. Needs Accessibility permission; returns
    /// false when the system refuses (the caller retries when permission arrives).
    @discardableResult
    func start() -> Bool {
        if let t = tap {
            CGEvent.tapEnable(tap: t, enable: true)
            if CGEvent.tapIsEnabled(tap: t) { return true }
            stop()
        }
        let ref = Unmanaged.passUnretained(self).toOpaque()
        let cb: CGEventTapCallBack = { _, type, event, refcon in
            guard let refcon else { return Unmanaged.passUnretained(event) }
            let me = Unmanaged<GlobalShortcutTap>.fromOpaque(refcon).takeUnretainedValue()
            if type == .tapDisabledByTimeout || type == .tapDisabledByUserInput {
                me.handleTapDisabled(type: type) {
                    guard let t = me.tap else { return false }
                    CGEvent.tapEnable(tap: t, enable: true)
                    return CGEvent.tapIsEnabled(tap: t)
                }
                return Unmanaged.passUnretained(event)
            }
            let forwarded = me.handleCGEvent(type: type, event: event, dispatchAsync: true)
            return forwarded.map { Unmanaged.passUnretained($0) }
        }
        guard let t = CGEvent.tapCreate(
            tap: .cgSessionEventTap,
            place: .headInsertEventTap,
            options: .defaultTap,
            eventsOfInterest: Self.eventMask,
            callback: cb,
            userInfo: ref
        ) else {
            logger.log(.input, level: .warning, "global_shortcut_tap start failed: tapCreate returned nil")
            return false
        }
        tap = t
        source = CFMachPortCreateRunLoopSource(nil, t, 0)
        CFRunLoopAddSource(CFRunLoopGetMain(), source, .commonModes)
        CGEvent.tapEnable(tap: t, enable: true)
        let enabled = CGEvent.tapIsEnabled(tap: t)
        if !enabled {
            logger.log(.input, level: .error, "global_shortcut_tap start failed: tap not enabled")
            stop()
        }
        return enabled
    }

    func stop() {
        swallowedKeyCodes.removeAll()
        if let t = tap {
            CGEvent.tapEnable(tap: t, enable: false)
            CFMachPortInvalidate(t)
        }
        if let s = source {
            CFRunLoopRemoveSource(CFRunLoopGetMain(), s, .commonModes)
        }
        source = nil
        tap = nil
    }

    deinit { stop() }
}
