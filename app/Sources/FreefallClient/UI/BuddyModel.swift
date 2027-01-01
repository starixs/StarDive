import AppKit
import Combine
import FreefallCore
import QuartzCore
import SwiftUI

/// State of the companion and everything around it (label pill, bubble,
/// confirmation pill, ink). Positions are Quartz global points. Advanced at
/// 60 Hz by `OverlayController`; views read `pose` and the published fields.
public final class BuddyModel: ObservableObject {
    public struct Pose: Equatable {
        public var tip: CGPoint = .zero
        public var breath: Double = 0  // 0...1
        public var shake: CGFloat = 0
        public var time: Double = 0
    }

    public struct Bubble: Equatable {
        public enum Style: Equatable { case say }
        public var text: String
        public var style: Style
        public var start: Double
        /// Characters visible at `time` (type-on 22 ms per char, capped 0.9 s).
        public func visible(at time: Double) -> Int {
            let per = min(0.022, 0.9 / Double(max(1, text.count)))
            return min(text.count, max(0, Int((time - start) / per)))
        }
        /// Reading duration (seconds) tailored for both space-delimited languages and CJK scripts.
        public static func readingSeconds(for text: String) -> Double {
            var cjkCount = 0
            var nonCJK = ""
            for scalar in text.unicodeScalars {
                let v = scalar.value
                let isCJK = (0x2E80...0x9FFF).contains(v)
                    || (0xF900...0xFAFF).contains(v)
                    || (0x3040...0x30FF).contains(v)
                    || (0xAC00...0xD7AF).contains(v)
                if isCJK {
                    cjkCount += 1
                    nonCJK.append(" ")
                } else {
                    nonCJK.unicodeScalars.append(scalar)
                }
            }
            let words = Double(nonCJK.split(whereSeparator: \.isWhitespace).count)
            let hold = 3.0 + Double(cjkCount) * 0.16 + words * 0.04
            return min(12.0, hold)
        }
        public func expired(at time: Double) -> Bool {
            let typed = min(0.9, 0.022 * Double(text.count))
            return time > start + typed + Self.readingSeconds(for: text) + Theme.Duration.slow
        }
        public func opacity(at time: Double) -> Double {
            let typed = min(0.9, 0.022 * Double(text.count))
            let fadeStart = start + typed + Self.readingSeconds(for: text)
            return time < fadeStart ? 1 : max(0, 1 - (time - fadeStart) / Theme.Duration.slow)
        }
    }

    public struct Confirm: Equatable {
        public var id: String
        public var summary: String
        public var question: String {
            let action = summary.trimmingCharacters(in: .whitespacesAndNewlines)
            if action.hasSuffix("？") || action.hasSuffix("?") { return action }
            let separator = action.last.map { ".!。！".contains($0) } == true ? "" : tr("。", ".")
            return action + separator + tr("确定要继续吗？", " Should I continue?")
        }

        public var voice: Bool = false
        public var total: Double
        public var start: Double
        /// The request keeps its own deadline even while the pointer pauses the local timer.
        var requestWindow: Double?
        public var pausedFor: Double = 0
        public var hoverStart: Double?
        /// Keep the spoken deadline in step with both visible timers, including a hover pause.
        public static func spokenCountdown(remaining: Double, paused: Bool) -> String {
            guard remaining > 0 else { return tr("StarDive 确认已超时。", "StarDive confirmation timed out.") }
            let seconds = Int(remaining.rounded(.up))
            let time = seconds == 1 ? "1 second" : "\(seconds) seconds"
            return paused
                ? tr("倒计时已暂停，恢复后 \(seconds) 秒将自动拒绝。", "Timer paused with \(time) until automatic decline.")
                : tr("\(seconds) 秒后自动拒绝。", "Automatically declines in \(time).")
        }

        static func spokenPrompt(_ summary: String, remaining: Double, paused: Bool = false) -> String {
            let note = spokenCountdown(remaining: remaining, paused: paused)
            guard remaining > 0 else { return note }
            let action = summary.trimmingCharacters(in: .whitespacesAndNewlines)
            let stop = action.last.map { ".?!。？！".contains($0) } == true ? "" : tr("。", ".")
            return tr("StarDive 请求确认。\(action)\(stop) \(note)", "StarDive asks permission. \(action)\(stop) \(note)")
        }

        public func countdown(at time: Double) -> (remaining: Double, paused: Bool) {
            let elapsed = max(0, time - start)
            let hover = hoverStart.map { max(0, time - $0) } ?? 0
            let local = max(0, total - max(0, elapsed - pausedFor - hover))
            let limit = requestWindow.map { max(0, $0 - elapsed) } ?? .infinity
            return (min(local, limit), hoverStart != nil && local > 0 && local < limit)
        }

        public func remaining(at time: Double) -> Double {
            countdown(at: time).remaining
        }

        /// Parse a whole-message confirmation dialogue reply (`true` = approve, `false` = decline, `nil` = unrecognized).
        /// Strips at most one trailing sentence mark (`.`, `!`, `。`, `！`); never strips question marks or negations.
        public static func parseDialogueReply(_ text: String, summary: String) -> Bool? {
            var phrase = text.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            if let last = phrase.last, ".!。！".contains(last) {
                phrase.removeLast()
                phrase = phrase.trimmingCharacters(in: .whitespacesAndNewlines)
            }
            guard !phrase.isEmpty else { return nil }
            switch phrase {
            case "允许", "允许本次", "同意", "确认", "确定", "可以", "好的", "继续", "继续吧",
                 "确定执行", "确认执行", "allow", "allow once", "approve", "yes", "confirm", "ok", "go ahead":
                return true
            case "删掉吧", "删除吧", "确认删除", "确定删除", "确定，删掉吧", "确定,删掉吧", "确定删掉吧", "delete it":
                return summary.range(of: "删除|删掉|废纸篓|回收站|delete|trash", options: [.regularExpression, .caseInsensitive]) != nil ? true : nil
            case "确认支付", "确定支付", "支付吧", "付款吧", "pay now":
                return summary.range(of: "支付|付款|pay", options: [.regularExpression, .caseInsensitive]) != nil ? true : nil
            case "取消", "拒绝", "不同意", "不允许", "不要", "不用", "不用了", "算了", "停止", "拒绝执行",
                 "别删", "别删了", "不要删", "不要删了", "别付", "别付了", "不支付",
                 "no", "cancel", "reject", "deny", "decline", "stop":
                return false
            default:
                return nil
            }
        }
    }

    /// A drawing on the overlay. Shapes: circle, rect (inspect), highlight,
    /// arrow (from `rect.origin` to `end`), label (a bubble next to `rect`),
    /// text. Fades out over its last `fade` seconds.
    public struct Ink: Identifiable, Equatable {
        public var id = UUID()
        public var shape: String
        public var rect: CGRect  // global points
        public var color: Color
        public var until: Double
        public var text: String?
        /// Arrow or stroke endpoint, in global points.
        public var end: CGPoint?
        var intermediatePoints: [CGPoint] = []
        public enum CalloutTone: String, Equatable, Sendable, CaseIterable {
            case info, warn, error, ok, note

            /// Recognize only the five fixed StarDive tone colors (`CALLOUT_TONE_COLORS`);
            /// unknown or absent values fall back to `.info` (brand accent).
            public init(wireColor: String?) {
                switch wireColor?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
                case "#d97706": self = .warn
                case "#dc2626": self = .error
                case "#16a34a": self = .ok
                case "#475569": self = .note
                default: self = .info
                }
            }

            public var color: Color {
                switch self {
                case .info: Theme.Palette.brand
                case .warn: Theme.Palette.hold
                case .error: Theme.Palette.danger
                case .ok: Theme.Palette.success
                case .note: Theme.Palette.ink2
                }
            }
        }

        /// Draw only inside these rects (the target app's windows, global
        /// points); nil draws anywhere.
        public var clip: [CGRect]?
        public var fade: Double = 0.8
        /// Non-nil for StarDive callouts (`shape == "text"`), keeping `ink.clip` active.
        public var calloutTone: CalloutTone? = nil

        public func opacity(at t: Double) -> Double {
            guard fade > 0 else { return t < until ? 1 : 0 }
            return max(0, min(1, (until - t) / fade))
        }
    }

    /// How long Guide ink and points stay up (seconds), fading at the end.
    public static let guideInkSeconds = 6.0

    /// Symmetric 7-state main-screen visual aura overlaid around the user's real OS cursor
    /// (`CAP-UX-07` / `R-PROD-21`). Drawn strictly on `OverlayPanel` (`sharingType = .none`,
    /// `ignoresMouseEvents = true`), never modifying the OS cursor icon or entering AI captures.
    public enum MainCursorAuraState: String, Codable, Equatable, Sendable, CaseIterable {
        case acting
        case moving
        case clicking
        case dragging
        case yielding
        case resuming
        case asking
    }

    public struct MainCursorAura: Equatable, Sendable {
        public var state: MainCursorAuraState
        public var label: String
        public var point: CGPoint
        public var countdownProgress: Double
        public var trail: [CGPoint]
        public var dragPath: [CGPoint]
        public var rippleStart: Double?
        public var expiresAt: Double?

        public init(
            state: MainCursorAuraState,
            label: String = "",
            point: CGPoint = .zero,
            countdownProgress: Double = 0,
            trail: [CGPoint] = [],
            dragPath: [CGPoint] = [],
            rippleStart: Double? = nil,
            expiresAt: Double? = nil
        ) {
            self.state = state
            self.label = label
            self.point = point
            self.countdownProgress = min(1, max(0, countdownProgress))
            self.trail = trail
            self.dragPath = dragPath
            self.rippleStart = rippleStart
            self.expiresAt = expiresAt
        }
    }

    public enum MainCursorAuraLayout {
        /// Compute a screen-safe center for the floating cursor aura pill so it flips
        /// cleanly near right/top edges and never clips outside `safeRect`.
        public static func labelCenter(
            for localPoint: CGPoint,
            in safeRect: CGRect,
            labelSize: CGSize = CGSize(width: 140, height: 24)
        ) -> CGPoint {
            let halfW = labelSize.width / 2
            let halfH = labelSize.height / 2
            let margin: CGFloat = 12
            var x = localPoint.x + halfW + 18
            if x + halfW > safeRect.maxX - margin {
                x = localPoint.x - halfW - 18
            }
            var y = localPoint.y - halfH - 12
            if y - halfH < safeRect.minY + margin {
                y = localPoint.y + halfH + 18
            }
            let minX = safeRect.minX + halfW + margin
            let maxX = max(minX, safeRect.maxX - halfW - margin)
            let minY = safeRect.minY + halfH + margin
            let maxY = max(minY, safeRect.maxY - halfH - margin)
            return CGPoint(
                x: min(max(x, minX), maxX),
                y: min(max(y, minY), maxY)
            )
        }
    }

    @Published public var state: BuddyState = .idle
    @Published public var mainCursorAura: MainCursorAura? = nil
    @Published public var labelText: String = ""
    @Published public private(set) var pose = Pose()
    @Published public var bubble: Bubble?
    @Published public var confirm: Confirm?
    @Published public var micLevel: Double = 0
    @Published public var ink: [Ink] = []
    @Published public var visible = true
    @Published var islandMode = false

    var showsPointer: Bool { visible && (!islandMode || previewing || holdUntil != nil) }
    @Published public private(set) var burstStart: Double?

    public var followPointer = true
    /// Global frame of the visible pill (for click routing), set by the view.
    public var pillRect: CGRect?
    public var onStop: (() -> Void)?
    public var onConfirm: ((String, Bool) -> Void)?
    /// Notifies the overlay controller when animation must wake from low-power idle polling.
    public var onNeedsDisplay: (() -> Void)?

    /// True when no animation, countdown, bubble, ink or pointer motion requires 60 Hz redraws.
    public var isIdleStatic: Bool {
        if holdUntil != nil { return false }
        if mainCursorAura != nil { return false }
        if confirm != nil || bubble != nil || !ink.isEmpty || burstStart != nil { return false }
        if errorStart != nil || stateReset != nil || rawLevel > 0.002 || micLevel > 0.002 { return false }
        if state != .idle { return false }
        if showsPointer && !islandMode && !Theme.Motion.reduce {
            // When the companion pointer is shown and idle with motion enabled, its spring must be settled.
            return abs(velocity.x) < 0.5 && abs(velocity.y) < 0.5
        }
        return true
    }

    var velocity = CGPoint.zero
    var lastAdvance: Double = 0
    var lastStateChange: Double = 0
    var errorStart: Double?
    var stateReset: Double?
    var rawLevel: Double = 0

    public init(initialPointer: CGPoint? = nil) {
        let p = initialPointer ?? Displays.pointer
        pose.tip = CGPoint(x: p.x + Theme.Buddy.restOffset.width, y: p.y + Theme.Buddy.restOffset.height)
    }

    public static var now: Double { CACurrentMediaTime() }

    // MARK: - Commands from the session

    public func setMainCursorAura(_ aura: MainCursorAura?) {
        onNeedsDisplay?()
        mainCursorAura = aura
    }

    public func expireMainCursorAura(after seconds: Double, now: Double? = nil) {
        guard var aura = mainCursorAura else { return }
        let deadline = (now ?? Self.now) + max(0, seconds)
        if let existing = aura.expiresAt {
            aura.expiresAt = min(existing, deadline)
        } else {
            aura.expiresAt = deadline
        }
        onNeedsDisplay?()
        mainCursorAura = aura
    }

    public func clearMainCursorAura(preservingYield: Bool = false) {
        guard let aura = mainCursorAura else { return }
        if preservingYield && (aura.state == .yielding || aura.state == .resuming) {
            return
        }
        onNeedsDisplay?()
        mainCursorAura = nil
    }

    public func setLabel(_ label: String, detail: String? = nil) {
        let s = BuddyState(label: label)
        set(state: s, text: s == .working ? String((detail ?? label).prefix(28)) : (s == .idle ? "" : label))
    }

    var announceStatus: (String, Bool) -> Void = { Announcer.shared.announce($0, high: $1) }

    public func set(state s: BuddyState, text: String? = nil) {
        update(state: s, text: text, announceChange: true)
    }

    func showStoppedHint(announce: Bool) {
        let hint = tr("已停止。请说出或输入新请求。", "Stopped. Talk or type a new request.")
        update(state: .paused, text: hint, announceChange: false)
        if announce { announceStatus(hint, true) }
    }

    private func update(state s: BuddyState, text: String?, announceChange: Bool) {
        onNeedsDisplay?()
        let changed = s != state
        state = s
        labelText = text ?? s.word
        if changed { lastStateChange = Self.now }
        if changed && announceChange {
            let status = labelText.isEmpty || labelText == s.word ? s.localizedWord : labelText
            announceStatus(tr("StarDive，\(status)", "StarDive is \(status)"), false)
        }
        errorStart = s == .error ? Self.now : nil
        if s == .done { burstStart = Self.now }
        stateReset = (s == .error || s == .done) ? Self.now + 4 : nil
        switch s {
        case .paused, .error:
            clearMainCursorAura(preservingYield: false)
        case .idle, .listening, .done:
            clearMainCursorAura(preservingYield: true)
        default:
            break
        }
        if s != .waiting, let c = confirm {
            // Never drop a pending confirmation silently: the brain is blocked
            // on the reply. Leaving the waiting state answers no.
            confirm = nil
            cancelPreview()  // the previewed line will not run
            onConfirm?(c.id, false)
        }
    }

    /// A few plain words on the pill: 40 characters at most, never cut mid-word.
    public func showError(_ text: String) { set(state: .error, text: CompanionNotice.fit(text)) }

    public func say(_ text: String) { onNeedsDisplay?(); bubble = Bubble(text: text, style: .say, start: Self.now) }

    /// Who answered the confirmation pill; logged with every approval.
    public enum ConfirmSource: String, Sendable {
        case click, key, voice, text
        case accessibility = "accessibility action"
        case program  // StarDive itself: a time-out, a state change, a demo
    }

    public enum ConfirmTextOutcome: Equatable, Sendable {
        case approved, declined, unrecognized, settling
    }

    /// No approval counts in the first `approveSettle` seconds of a pill: an
    /// input already on its way (a Return from the agent's typed line, a
    /// click near where the pill appears) cannot press it.
    public static let approveSettle = 0.5
    var clock: () -> Double = { BuddyModel.now }
    /// Why the input being handled now cannot be the user's (it was posted
    /// by StarDive, or the executor is acting), or nil.
    var injectedReason: () -> String? = { BuddyModel.liveInjectedReason() }
    /// Local log lines (approvals and ignored approvals, with their source).
    public var onLog: ((String) -> Void)?

    static func liveInjectedReason() -> String? {
        if let e = (NSApp as NSApplication?)?.currentEvent, InjectedInput.isOurs(e.cgEvent) {
            return "the event was posted by StarDive"
        }
        return InjectedInput.shared.posting ? "StarDive was posting input" : nil
    }

    /// Why this approval does not count, or nil.
    static func approvalRefusal(sinceShown: Double, injected: String?) -> String? {
        if sinceShown < approveSettle { return "it came less than \(approveSettle) s after the pill appeared" }
        return injected
    }

    public func requestConfirm(id: String, summary: String, countdown: Double, voice: Bool = false,
                               requestWindow: Double? = nil) {
        onNeedsDisplay?()
        let window = requestWindow.map { $0.isFinite && $0 > 0 ? $0 : max(1, countdown) }
        let total = min(max(1, countdown), window ?? .infinity)
        confirm = Confirm(id: id, summary: summary, voice: voice, total: total, start: clock(), requestWindow: window)
        set(state: .waiting, text: "Waiting for you")
        let prompt = islandMode ? confirm?.question ?? summary : Confirm.spokenPrompt(summary, remaining: total)
        Announcer.shared.announce(prompt, high: true)
    }

    /// A "no" always counts. A "yes" counts only from the user: never in the
    /// first `approveSettle` seconds, never from input StarDive posted.
    public func answerConfirm(_ approved: Bool, source: ConfirmSource = .program) {
        guard let c = confirm else { return }
        let now = clock()
        // An answer can arrive before the next animation frame checks the deadline.
        let allow = approved && c.remaining(at: now) > 0
        // Island questions have no click, key, accessibility or automation approval path;
        // only live voice (when authorized on the request) or explicit dialogue text may approve.
        if allow && islandMode {
            let allowedSource = (source == .voice && c.voice) || source == .text
            if !allowedSource { return }
        }
        if allow {
            if let why = Self.approvalRefusal(sinceShown: now - c.start, injected: injectedReason()) {
                onLog?("confirmation \(c.id): approval by \(source.rawValue) ignored: \(why)")
                return
            }
            onLog?("confirmation \(c.id) approved (\(source.rawValue))")
        }
        confirm = nil
        if mainCursorAura?.state == .asking {
            mainCursorAura = nil
        }
        if !allow { cancelPreview() }  // declined or timed out: the previewed line will not run
        onConfirm?(c.id, allow)
        set(state: allow ? .working : .idle)
    }

    /// Resolve a user-typed dialogue confirmation reply without any click button path.
    @discardableResult
    public func answerConfirmText(_ text: String) -> ConfirmTextOutcome {
        guard let c = confirm else { return .unrecognized }
        guard let decision = Confirm.parseDialogueReply(text, summary: c.summary) else {
            return .unrecognized
        }
        if !decision {
            answerConfirm(false, source: .text)
            return .declined
        }
        let now = clock()
        if c.remaining(at: now) <= 0 {
            answerConfirm(false, source: .text)
            return .declined
        }
        if let why = Self.approvalRefusal(sinceShown: now - c.start, injected: injectedReason()) {
            onLog?("confirmation \(c.id): approval by text ignored: \(why)")
            return .settling
        }
        answerConfirm(true, source: .text)
        return .approved
    }

    public func hoverConfirm(_ inside: Bool) {
        guard var c = confirm else { return }
        let t = clock()
        if inside, c.hoverStart == nil { c.hoverStart = t }
        if !inside, let h = c.hoverStart { c.pausedFor += t - h; c.hoverStart = nil }
        confirm = c
    }

    public func setMicLevel(_ level: Double) {
        let next = min(1, max(0, level))
        if abs(next - rawLevel) > 0.002 { onNeedsDisplay?() }
        rawLevel = next
    }

    public func draw(_ i: Ink, streaming: Bool = false) {
        onNeedsDisplay?()
        // A growing caption or stroke should not evict earlier marks per token.
        if streaming, var last = ink.last, last.shape == i.shape, last.clip == i.clip,
           last.until > Self.now {
            let sameStyle = (i.calloutTone != nil || last.calloutTone != nil)
                ? last.calloutTone == i.calloutTone
                : last.color == i.color
            if i.shape == "text", last.rect == i.rect {
                // With a trailing tone= the stream has already shown this caption as info.
                let finishesPreview = last.calloutTone == .info && i.calloutTone != nil
                    && last.text.map { body in
                        !body.isEmpty && ["", "⚠ ", "✕ ", "✓ "].contains { i.text?.hasPrefix($0 + body) == true }
                    } == true
                if sameStyle || finishesPreview {
                    ink[ink.count - 1] = i
                    return
                }
            }
            if sameStyle, i.shape == "line", last.end == i.rect.origin, last.intermediatePoints.count < 63 {
                last.intermediatePoints.append(i.rect.origin)
                last.end = i.end
                last.until = i.until
                ink[ink.count - 1] = last
                return
            }
        }
        ink.append(i)
        if ink.count > 24 { ink.removeFirst(ink.count - 24) }
    }

    /// `clear`, and Esc: every drawing goes at once.
    public func clearInk() {
        if !ink.isEmpty { ink.removeAll() }
        holdUntil = nil
    }

    @Published public private(set) var holdUntil: Double?
    @Published private var previewID: String?
    public var previewing: Bool { previewID != nil }

    /// Guide and safety markers stay fixed without moving the system pointer.
    public func point(to target: CGPoint, hold: Double = BuddyModel.guideInkSeconds) {
        previewID = nil
        holdUntil = Self.now + hold
        placeMarker(at: target)
    }

    func preview(to target: CGPoint, commandID: String) {
        holdUntil = nil
        previewID = commandID
        placeMarker(at: target)
    }

    private func placeMarker(at target: CGPoint) {
        velocity = .zero
        pose.tip = target
        onNeedsDisplay?()
    }

    func cancelPreview(commandID: String? = nil) {
        guard let previewID, commandID == nil || commandID == previewID else { return }
        let pointer = Displays.pointer
        self.previewID = nil
        placeMarker(at: CGPoint(x: pointer.x + Theme.Buddy.restOffset.width, y: pointer.y + Theme.Buddy.restOffset.height))
    }

    // MARK: - Frame step

    public func advance(pointer: CGPoint, now t: Double = BuddyModel.now) {
        let wasShowingPointer = showsPointer
        let dt = lastAdvance == 0 ? 1.0 / 60 : min(0.05, t - lastAdvance)
        lastAdvance = t
        var p = pose
        p.time = t
        // mic level: 40 ms attack, 180 ms release
        let tau = rawLevel > micLevel ? 0.04 : 0.18
        let lv = micLevel + (rawLevel - micLevel) * (1 - exp(-dt / tau))
        // During release a single step can be tiny while the meter is still
        // above the idle threshold. Follow the curve until it reaches that threshold.
        if rawLevel == 0 && micLevel > 0 {
            micLevel = lv <= 0.002 ? 0 : lv
        } else if abs(lv - micLevel) > 0.002 {
            micLevel = lv
        }

        if let h = holdUntil, t >= h {
            holdUntil = nil
            if followPointer { p.tip = CGPoint(x: pointer.x + Theme.Buddy.restOffset.width, y: pointer.y + Theme.Buddy.restOffset.height) }
        } else if showsPointer && !islandMode && followPointer && !previewing && holdUntil == nil && state != .working && state != .waiting {
            // Critically-damped-ish spring toward pointer + rest offset.
            let target = CGPoint(x: pointer.x + Theme.Buddy.restOffset.width, y: pointer.y + Theme.Buddy.restOffset.height)
            let k = 120.0, damp = 2 * sqrt(k) * 0.72
            let ax = k * (target.x - p.tip.x) - damp * velocity.x
            let ay = k * (target.y - p.tip.y) - damp * velocity.y
            velocity = CGPoint(x: velocity.x + ax * dt, y: velocity.y + ay * dt)
            p.tip = CGPoint(x: p.tip.x + velocity.x * dt, y: p.tip.y + velocity.y * dt)
        }
        // idle breathing 2 s after the last state change (only when the classic guide pointer is visible)
        if showsPointer && !islandMode && !Theme.Motion.reduce, t - lastStateChange > 2 {
            p.breath = (1 - cos(2 * .pi * (t - lastStateChange - 2) / Theme.Buddy.breathPeriod)) / 2
        } else {
            p.breath = 0
        }
        // error shake: 3 cycles, 6 pt, 0.4 s
        if let e = errorStart, t - e < 0.4, !Theme.Motion.reduce {
            p.shake = 6 * sin((t - e) / 0.4 * 3 * 2 * .pi) * (1 - (t - e) / 0.4)
        } else {
            p.shake = 0
        }
        if let r = stateReset, t > r { stateReset = nil; set(state: .idle, text: "") }
        if let b = bubble, b.expired(at: t) { bubble = nil }
        if ink.contains(where: { $0.until < t }) { ink.removeAll { $0.until < t } }
        if let b = burstStart, t - b > 0.7 { burstStart = nil }
        if let aura = mainCursorAura, let exp = aura.expiresAt, t >= exp {
            mainCursorAura = nil
        }
        let timeDriven = confirm != nil || bubble != nil
            || !ink.isEmpty || burstStart != nil || errorStart != nil
            || mainCursorAura != nil
            || stateReset != nil || micLevel > 0.002 || rawLevel > 0.002
            || (showsPointer && !islandMode && state != .idle)
        let moved = abs(p.tip.x - pose.tip.x) > 0.05 || abs(p.tip.y - pose.tip.y) > 0.05
            || abs(p.shake - pose.shake) > 0.05
        let breathChanged = showsPointer && !islandMode && abs(p.breath - pose.breath) > 0.01
        if timeDriven || moved || breathChanged || wasShowingPointer != showsPointer || pose.time == 0 {
            pose = p
        }
        // A timeout can dismiss a preview and update the pose.
        if let c = confirm, c.remaining(at: t) <= 0 { answerConfirm(false) }
    }
}

/// VoiceOver announcements, throttled to one per 1.5 s (high priority skips the throttle).
public final class Announcer {
    public static let shared = Announcer()
    var last: Double = 0
    public func announce(_ text: String, high: Bool = false) {
        let t = CACurrentMediaTime()
        guard high || t - last > 1.5 else { return }
        last = t
        let priority: NSAccessibilityPriorityLevel = high ? .high : .medium
        NSAccessibility.post(element: NSApp as Any, notification: .announcementRequested,
                             userInfo: [.announcement: text, .priority: priority.rawValue])
    }
}
