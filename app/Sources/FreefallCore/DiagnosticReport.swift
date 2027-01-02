import Foundation

/// "Copy a report": what a person can paste into an issue so a "does not
/// work" report arrives with evidence. It never holds a key, the text of a
/// request, or anything seen on screen:
///
/// - facts are settings and states the app already shows (versions, mode,
///   provider and model name, which grants are on, whether a key is saved);
/// - the last task is its state, mode, step count and duration, never its
///   title (the title is the request);
/// - from the brain logs only an allowlist of line shapes is kept (startup,
///   task status, provider and push-to-talk errors, Python tracebacks), each
///   with keys redacted, quoted text blanked and the home folder shortened.
///   A finished task's summary (model text about the screen) is dropped.
///   Every other line is counted, not copied.
public enum DiagnosticReport {
    public struct MediaStats: Equatable, Sendable {
        public var sentFrames: Int
        public var droppedFrames: Int
        public var sentEvents: Int

        public init(sentFrames: Int, droppedFrames: Int, sentEvents: Int = 0) {
            self.sentFrames = sentFrames
            self.droppedFrames = droppedFrames
            self.sentEvents = sentEvents
        }
    }

    public struct Facts: Equatable, Sendable {
        public var appVersion: String
        public var macOS: String
        public var macModel: String
        public var mode: String
        public var captureMode: String
        public var provider: String
        public var model: String
        /// "saved", "missing" or "not-needed".
        public var modelKey: String
        public var brain: String
        public var permissions: InputReadiness.Permissions
        public var lastTask: LastTask?
        /// The problem the app showed last (its own words), if any.
        public var lastProblem: String?
        /// Transport frame/drop counters for the current session, if any.
        public var mediaStats: MediaStats?
        /// Pure-memory FinalReviewGate veto statistics for the current session, if any.
        public var finalReviewStats: FinalReviewStats?
        /// Whether local high-risk confirmation prompts (`confirmRisky`) are enabled.
        public var confirmations: Bool?

        public init(appVersion: String, macOS: String, macModel: String, mode: String, captureMode: String,
                    provider: String, model: String, modelKey: String, brain: String,
                    permissions: InputReadiness.Permissions, lastTask: LastTask? = nil, lastProblem: String? = nil,
                    mediaStats: MediaStats? = nil, finalReviewStats: FinalReviewStats? = nil,
                    confirmations: Bool? = nil) {
            self.appVersion = appVersion
            self.macOS = macOS
            self.macModel = macModel
            self.mode = mode
            self.captureMode = captureMode
            self.provider = provider
            self.model = model
            self.modelKey = modelKey
            self.brain = brain
            self.permissions = permissions
            self.lastTask = lastTask
            self.lastProblem = lastProblem
            self.mediaStats = mediaStats
            self.finalReviewStats = finalReviewStats
            self.confirmations = confirmations
        }
    }

    private static let defaultConfirmationsLock = NSLock()
    nonisolated(unsafe) private static var _defaultConfirmations: Bool?
    /// Host-app default for `Confirmations: on/off` when `Facts.confirmations` is omitted.
    public static var defaultConfirmations: Bool? {
        get { defaultConfirmationsLock.withLock { _defaultConfirmations } }
        set { defaultConfirmationsLock.withLock { _defaultConfirmations = newValue } }
    }

    public struct LastTask: Equatable, Sendable {
        public var state: String
        public var mode: String
        public var steps: Int
        public var seconds: Double?

        public init(state: String, mode: String, steps: Int, seconds: Double?) {
            self.state = state
            self.mode = mode
            self.steps = steps
            self.seconds = seconds
        }
    }

    /// What the user is told before copying.
    public static let contents = "Copies the app and macOS versions, mode, model name, which permissions are on, "
        + "whether a key is saved, the last task's state, redacted per-step agent call traces, and error lines from the brain logs, for a GitHub issue. "
        + "No keys, no request text and nothing seen on screen."

    /// Total character budget for the full report so pasting into chat tools
    /// (e.g. Feishu ~20,000 char single-message limit) never clips the newest
    /// log tail from the bottom.
    public static let maxReportChars = 16_000
    /// Lines kept from each log, newest last.
    public static let logLines = 300
    static let lineLimit = 400
    private static let clientEarlyErrorMaxChars = 1_000
    private static let earlierInfoOmittedMarker = "…(earlier info lines omitted)…"

    private enum LogPool {
        case brain
        case client
    }

    private struct PreparedSection {
        let index: Int
        let name: String
        let lines: [String]
        let left: Int
        let pool: LogPool
        let isRotated: Bool
        let fullHeader: String
        let fullCost: Int
    }

    private struct RenderedSection {
        let header: String
        let lines: [String]
        let trimmed: Bool
        let cost: Int
    }

    /// The report as plain text. `logs` are (file name, contents), current
    /// first. `secrets` are the saved keys, removed wherever they appear.
    public static func text(_ f: Facts, logs: [(name: String, text: String)], secrets: [String],
                            home: String = NSHomeDirectory(),
                            maxChars: Int = maxReportChars) -> String {
        func clean(_ s: String) -> String { scrub(s, secrets: secrets, home: home) }
        var out = ["StarDive report (no keys, no request text, no screen content)", ""]
        out.append("App: \(f.appVersion)")
        out.append("macOS: \(f.macOS)")
        out.append("Mac: \(f.macModel)")
        out.append("Mode: \(f.mode), capture: \(f.captureMode)")
        if let confirmations = f.confirmations ?? Self.defaultConfirmations {
            out.append("Confirmations: \(onOff(confirmations))")
        }
        out.append("Model: \(clean(f.provider)) / \(clean(f.model)), key: \(f.modelKey)")
        out.append("Brain: \(clean(f.brain))")
        let p = f.permissions
        out.append("Screen Recording: preflight \(onOff(p.screenRecording)), frames seen \(yesNo(p.screenFramesSeen))")
        out.append("Accessibility: \(onOff(p.accessibility))")
        out.append("Microphone: \(p.microphone.rawValue)")
        if let t = f.lastTask {
            let elapsed = t.seconds.map { String(format: "%.1f s", $0) } ?? "duration unavailable"
            out.append("Last task: \(t.state), \(t.mode) mode, \(t.steps) steps, \(elapsed)")
        }
        if let media = f.mediaStats {
            out.append("Media: sentFrames=\(media.sentFrames), droppedFrames=\(media.droppedFrames), sentEvents=\(media.sentEvents)")
        }
        if let review = f.finalReviewStats {
            out.append("FinalReview: evaluated=\(review.totalActionsEvaluated), allowed=\(review.actionsAllowed), g1=\(review.vetoedGate1TemporalEpoch), g2=\(review.vetoedGate2ReadOnlyOrTarget), g3=\(review.vetoedGate3SurfaceMutation), g4=\(review.vetoedGate4HighRisk), ann=\(review.annotationsEvaluated)/\(review.annotationsVetoed), waitCredits=\(review.waitCreditsApplied), interrupts=\(review.interruptsRecorded)")
        }
        if let problem = f.lastProblem { out.append("Last problem: \(clean(problem))") }
        let headerChars = out.joined(separator: "\n").count + 1
        out.append(contentsOf: formatLogSections(logs, headerChars: headerChars, maxChars: maxChars,
                                                 secrets: secrets, home: home))
        return out.joined(separator: "\n") + "\n"
    }

    private static func isRotatedLogName(_ name: String) -> Bool {
        name.lowercased().firstMatch(of: #/\.\d+\.log$/#) != nil
    }

    private static func logPool(for name: String) -> LogPool {
        let lower = name.lowercased()
        return (lower.contains("client") || lower.contains("bridge")) ? .client : .brain
    }

    private static func isHighPriorityClientLine(_ line: String) -> Bool {
        line.firstMatch(
            of: #/\[(?:ERROR|WARNING)\]|(?:^|\s)(?:ERROR|WARNING)(?:\b|:)|(?:^|\s)(?:error|warning):|\bTraceback\b|^[A-Za-z_][\w.]*(?:Error|Exception|Warning)\b/#
        ) != nil
    }

    private static func sectionCost(header: String, lines: [String]) -> Int {
        var total = 2 + header.count
        for line in lines {
            total += 1 + line.count
        }
        return total
    }

    private static func formatLogSections(_ logs: [(name: String, text: String)], headerChars: Int,
                                          maxChars: Int, secrets: [String], home: String) -> [String] {
        guard !logs.isEmpty else { return [] }
        let totalLogBudget = max(0, maxChars - headerChars)

        var sections: [PreparedSection] = []
        sections.reserveCapacity(logs.count)
        var fullTotalCost = 0
        for (idx, log) in logs.enumerated() {
            let kept = safeLines(log.text, secrets: secrets, home: home)
            let fullHeader = "--- \(log.name): \(kept.lines.count) lines kept, \(kept.left) left out ---"
            let cost = sectionCost(header: fullHeader, lines: kept.lines)
            fullTotalCost += cost
            sections.append(PreparedSection(
                index: idx,
                name: log.name,
                lines: kept.lines,
                left: kept.left,
                pool: logPool(for: log.name),
                isRotated: isRotatedLogName(log.name),
                fullHeader: fullHeader,
                fullCost: cost
            ))
        }

        // Small-log fast path: keep exact legacy format untouched.
        if fullTotalCost <= totalLogBudget {
            var out: [String] = []
            for section in sections {
                out.append("")
                out.append(section.fullHeader)
                out.append(contentsOf: section.lines)
            }
            return out
        }

        guard totalLogBudget > 0 else { return [] }

        let activeClientIndices = sections.filter { $0.pool == .client && !$0.isRotated }.map(\.index)
        let activeBrainIndices = sections.filter { $0.pool == .brain && !$0.isRotated }.map(\.index)
        let rotatedBrainIndices = sections.filter { $0.pool == .brain && $0.isRotated }.map(\.index)
        let rotatedClientIndices = sections.filter { $0.pool == .client && $0.isRotated }.map(\.index)

        // Hold back just enough budget for the omitted-logs footer when rotated logs exist
        // and the overall budget is large enough that reserving it does not starve content.
        let rotatedNames = sections.filter(\.isRotated).map(\.name)
        let footerReserve: Int
        if !rotatedNames.isEmpty {
            let worstFooter = "--- omitted older logs (size cap): \(rotatedNames.joined(separator: ", ")) ---"
            let worstCost = 2 + worstFooter.count
            footerReserve = totalLogBudget >= worstCost * 4 ? worstCost : 0
        } else {
            footerReserve = 0
        }
        let workBudget = totalLogBudget - footerReserve
        let clientInitial = workBudget / 4
        let brainInitial = workBudget - clientInitial

        var rendered: [Int: RenderedSection] = [:]

        // Stage 1: Active Client (up to 25%); surplus flows to Active Brain.
        var activeClientUsed = allocateFair(activeClientIndices, in: sections, pool: .client,
                                            budget: clientInitial, into: &rendered)
        var activeClientHasTruncated = activeClientIndices.contains { idx in
            guard let r = rendered[idx] else { return true }
            return r.trimmed
        }
        let clientSurplus = clientInitial - activeClientUsed

        // Stage 2: Active Brain (75% + Client surplus).
        let stage2Budget = brainInitial + clientSurplus
        let activeBrainUsed = allocateFair(activeBrainIndices, in: sections, pool: .brain,
                                           budget: stage2Budget, into: &rendered)
        let allActiveBrainComplete = activeBrainIndices.allSatisfy { idx in
            guard let r = rendered[idx] else { return false }
            return !r.trimmed
        }
        var brainRemaining = stage2Budget - activeBrainUsed

        // Stage 3: If Active Brain fit completely, keep Brain surplus in the Brain pool for
        // rotated Brain logs (e.g. crash traceback in brain.1.log right after restart).
        var allRotatedBrainComplete = allActiveBrainComplete
        if allActiveBrainComplete && brainRemaining > 0 {
            for idx in rotatedBrainIndices {
                guard !sections[idx].lines.isEmpty else { continue }
                guard let res = trimSection(sections[idx], pool: .brain, budget: brainRemaining) else {
                    allRotatedBrainComplete = false
                    break
                }
                rendered[idx] = res
                brainRemaining -= res.cost
                if res.trimmed {
                    allRotatedBrainComplete = false
                    break
                }
            }
        }

        // Stage 4a: Return any remaining Brain surplus to truncated Active Client logs.
        var remaining = brainRemaining
        if remaining > 0 && activeClientHasTruncated {
            let expandedClientBudget = activeClientUsed + remaining
            for idx in activeClientIndices { rendered.removeValue(forKey: idx) }
            activeClientUsed = allocateFair(activeClientIndices, in: sections, pool: .client,
                                            budget: expandedClientBudget, into: &rendered)
            activeClientHasTruncated = activeClientIndices.contains { idx in
                guard let r = rendered[idx] else { return true }
                return r.trimmed
            }
            remaining = expandedClientBudget - activeClientUsed
        }

        // Stage 4b: If both Active pools and Rotated Brain fit completely, give remaining
        // budget to Rotated Client logs (newest first).
        if allActiveBrainComplete && allRotatedBrainComplete && !activeClientHasTruncated && remaining > 0 {
            for idx in rotatedClientIndices {
                guard !sections[idx].lines.isEmpty else { continue }
                guard let res = trimSection(sections[idx], pool: .client, budget: remaining) else { break }
                rendered[idx] = res
                remaining -= res.cost
                if res.trimmed { break }
            }
        }

        // Emit rendered sections in original input order so brain.log stays first.
        var out: [String] = []
        var totalUsed = 0
        var omittedNames: [String] = []
        for section in sections {
            if let r = rendered[section.index] {
                out.append("")
                out.append(r.header)
                out.append(contentsOf: r.lines)
                totalUsed += r.cost
            } else {
                omittedNames.append(section.name)
            }
        }

        if !omittedNames.isEmpty {
            let footer = "--- omitted older logs (size cap): \(omittedNames.joined(separator: ", ")) ---"
            if 2 + footer.count <= totalLogBudget - totalUsed {
                out.append("")
                out.append(footer)
            }
        }
        return out
    }

    private static func allocateFair(_ indices: [Int], in sections: [PreparedSection], pool: LogPool,
                                     budget: Int, into rendered: inout [Int: RenderedSection]) -> Int {
        guard !indices.isEmpty, budget > 0 else { return 0 }
        let ordered = indices.sorted { a, b in
            if sections[a].fullCost != sections[b].fullCost {
                return sections[a].fullCost < sections[b].fullCost
            }
            return a < b
        }
        var remaining = budget
        var leftCount = ordered.count
        var used = 0
        for idx in ordered {
            let share = remaining / leftCount
            if let res = trimSection(sections[idx], pool: pool, budget: share) {
                rendered[idx] = res
                remaining -= res.cost
                used += res.cost
            }
            leftCount -= 1
        }
        return used
    }

    private static func trimSection(_ section: PreparedSection, pool: LogPool, budget: Int) -> RenderedSection? {
        guard budget > 0 else { return nil }
        if section.fullCost <= budget {
            return RenderedSection(header: section.fullHeader, lines: section.lines, trimmed: false, cost: section.fullCost)
        }
        guard !section.lines.isEmpty else { return nil }

        let totalLines = section.lines.count
        let worstHeader = "--- \(section.name): \(totalLines) lines kept, \(section.left + totalLines) left out (newest tail) ---"
        let bodyBudget = budget - (2 + worstHeader.count)
        guard bodyBudget > 0 else { return nil }

        let selectedLines: [String]
        let keptCount: Int
        switch pool {
        case .brain:
            let startIdx = continuousTailStart(section.lines, bodyBudget: bodyBudget)
            guard startIdx < totalLines else { return nil }
            selectedLines = Array(section.lines[startIdx..<totalLines])
            keptCount = totalLines - startIdx
        case .client:
            guard let clientResult = trimClientLines(section.lines, bodyBudget: bodyBudget) else { return nil }
            selectedLines = clientResult.outputLines
            keptCount = clientResult.keptCount
        }

        let newLeft = section.left + (totalLines - keptCount)
        let header = "--- \(section.name): \(keptCount) lines kept, \(newLeft) left out (newest tail) ---"
        let cost = sectionCost(header: header, lines: selectedLines)
        return RenderedSection(header: header, lines: selectedLines, trimmed: true, cost: cost)
    }

    private static func continuousTailStart(_ lines: [String], bodyBudget: Int) -> Int {
        var used = 0
        var startIdx = lines.count
        for i in stride(from: lines.count - 1, through: 0, by: -1) {
            let lineCost = 1 + lines[i].count
            guard used + lineCost <= bodyBudget else { break }
            used += lineCost
            startIdx = i
        }
        return startIdx
    }

    private static func trimClientLines(_ lines: [String], bodyBudget: Int) -> (outputLines: [String], keptCount: Int)? {
        let total = lines.count
        let fullTailStart = continuousTailStart(lines, bodyBudget: bodyBudget)
        guard fullTailStart < total else { return nil }

        let hasEarlyHighPriority = (0..<fullTailStart).contains { isHighPriorityClientLine(lines[$0]) }
        guard hasEarlyHighPriority else {
            return (Array(lines[fullTailStart..<total]), total - fullTailStart)
        }

        let ellipsisCost = 1 + earlierInfoOmittedMarker.count
        let earlyBudgetCap = min(bodyBudget / 4, clientEarlyErrorMaxChars)
        let tailBudgetBase = bodyBudget - earlyBudgetCap
        let tailStart0 = continuousTailStart(lines, bodyBudget: tailBudgetBase)
        guard tailStart0 < total else {
            return (Array(lines[fullTailStart..<total]), total - fullTailStart)
        }

        var earlyIndices: [Int] = []
        var earlyUsed = 0
        var nextKeptIdx = tailStart0
        for i in stride(from: tailStart0 - 1, through: 0, by: -1) {
            guard isHighPriorityClientLine(lines[i]) else { continue }
            let gapCost = (i + 1 < nextKeptIdx) ? ellipsisCost : 0
            let marginal = 1 + lines[i].count + gapCost
            guard earlyUsed + marginal <= earlyBudgetCap else { break }
            earlyIndices.append(i)
            earlyUsed += marginal
            nextKeptIdx = i
        }

        guard !earlyIndices.isEmpty else {
            return (Array(lines[fullTailStart..<total]), total - fullTailStart)
        }

        let earlySet = Set(earlyIndices)
        func mergedCost(tailStart: Int) -> Int {
            var indices = earlyIndices.filter { $0 < tailStart }
            indices.sort()
            var cost = 0
            var prev: Int?
            for idx in indices {
                if let p = prev, idx > p + 1 { cost += ellipsisCost }
                cost += 1 + lines[idx].count
                prev = idx
            }
            for idx in tailStart..<total {
                if let p = prev, idx > p + 1 { cost += ellipsisCost }
                cost += 1 + lines[idx].count
                prev = idx
            }
            return cost
        }

        var tailStart = tailStart0
        if tailStart0 > 0 {
            for idx in stride(from: tailStart0 - 1, through: 0, by: -1) {
                if earlySet.contains(idx) {
                    tailStart = idx
                    continue
                }
                guard mergedCost(tailStart: idx) <= bodyBudget else { break }
                tailStart = idx
            }
        }

        var keptIndices = earlyIndices.filter { $0 < tailStart }
        keptIndices.sort()
        keptIndices.append(contentsOf: tailStart..<total)

        var outputLines: [String] = []
        outputLines.reserveCapacity(keptIndices.count + earlyIndices.count)
        var prev: Int?
        for idx in keptIndices {
            if let p = prev, idx > p + 1 {
                outputLines.append(earlierInfoOmittedMarker)
            }
            outputLines.append(lines[idx])
            prev = idx
        }
        return (outputLines, keptIndices.count)
    }

    /// The allowlisted lines of one log (the last `logLines`), and how many
    /// other lines were left out.
    public static func safeLines(_ text: String, secrets: [String], home: String = NSHomeDirectory(),
                                 limit: Int = logLines) -> (lines: [String], left: Int) {
        var kept: [String] = []
        var left = 0
        var inTraceback = false
        // CRLF is one Character. Separate warnings from any preceding allowed line.
        for raw in text.split(whereSeparator: { $0 == "\n" || $0 == "\r\n" }) {
            let line = raw.trimmingCharacters(in: CharacterSet(charactersIn: "\r"))
            // Discard the path and OS error before traceback handling can copy them.
            if isRunLogWarning(line, inTraceback: inTraceback) {
                inTraceback = false
                kept.append("Run log may be incomplete. Check free disk space and write permissions for the log folder.")
                continue
            }
            if line.hasPrefix("Traceback (most recent call last)") {
                inTraceback = true
                kept.append(line)
                continue
            }
            if inTraceback {
                if line.hasPrefix(" ") || line.hasPrefix("\t") {
                    kept.append(scrub(line, secrets: secrets, home: home))  // frames and source lines
                    continue
                }
                inTraceback = false
                kept.append(scrub(line, secrets: secrets, home: home))  // the exception itself
                continue
            }
            if let safe = allowed(line) {
                kept.append(scrub(safe, secrets: secrets, home: home))
            } else {
                left += 1
            }
        }
        if kept.count > limit {
            left += kept.count - limit
            kept = Array(kept.suffix(limit))
        }
        return (kept, left)
    }

    private static func isRunLogWarning(_ line: String, inTraceback: Bool) -> Bool {
        // A progress update can leave a carriage return before the warning.
        // Check each part without treating arbitrary fragments as new log lines.
        line.split(separator: "\r").contains { part in
            let canIndent = inTraceback || part.startIndex != line.startIndex
            let message = canIndent ? part.drop(while: { $0 == " " || $0 == "\t" }) : part
            return message.hasPrefix("run log stopped: cannot write ")
                || message.hasPrefix("run log may be incomplete: cannot close ")
        }
    }

    /// The line to keep (maybe shortened), or nil to leave it out.
    static func allowed(_ line: String) -> String? {
        if let trace = allowedAgentTrace(line) { return trace }
        // "task 3 done: <summary>": the summary is the model's words about
        // the screen. Keep the status only. Other statuses keep their message
        // up to its first ": " ("task 3 stopped: Task stopped"): what follows
        // ("Task stopped: <summary>", an error's echoed body) can carry model
        // or instruction text. A colon inside a word (a model spec such as
        // openai:gpt-6-luna) is not a separator.
        if let m = line.firstMatch(of: #/^task (\S+) (\w+)(?:: (.*))?$/#) {
            let head = "task \(m.1) \(m.2)"
            guard m.2 != "done", let message = m.3.map(String.init) else { return head }
            let first = message.range(of: ": ").map { String(message[..<$0.lowerBound]) } ?? message
            let kept = first.trimmingCharacters(in: .whitespaces)
            return kept.isEmpty ? head : "\(head): \(kept)"
        }
        let prefixes = ["brain listening", "stardive ", "stardive.client ", "freefall ", "provider ", "push to talk:", "refused ", "Could not ",
                        "WARNING", "ERROR", "error:", "warning:"]
        if prefixes.contains(where: { line.hasPrefix($0) }) { return line }
        if line.firstMatch(of: #/^[A-Za-z_][\w.]*(Error|Exception|Warning|Exit|Interrupt)\b/#) != nil { return line }
        return nil
    }

    private static let agentTraceEnumValues: [String: Set<String>] = [
        "agent": ["stardive", "planner", "seed"],
        "ev": ["session_start", "step", "timing", "connection", "tool", "turn_end", "session_end", "speaker_rejected", "voice_context"],
        "in": ["voice", "text", "wake", "routine", "other"],
        "mode": ["drive", "background", "other"],
        "capture": ["screen", "app", "other"],
        "tier": ["cruise", "inspect", "recalled", "other"],
        "inspect_src": [
            "none", "model", "wait_loop", "scroll_loop", "click_loop", "prev_turn",
            "pre_click_roi", "sticky_roi", "roi_coord_echo", "done_hires_verify", "watchdog", "other",
        ],
        "cancel_why": ["voice_barge_in", "user_takeover", "superseded", "cancel_tools", "frame_held", "other"],
        "hires": ["none", "ok", "same_res", "timeout", "no_cap", "blocked", "cancelled", "other"],
        "ctrl": ["continue", "observe", "inspect", "recall", "done", "asked", "failed", "blocked", "cancelled", "other"],
        "step_cause": ["initial", "post_input", "no_visual_change", "verified_input", "verify_done", "inspect",
                       "recall", "wait", "empty_retry", "transport_retry", "unknown"],
        "effect": ["observed", "unknown", "not_checked"],
        "outcome": ["done", "asked", "failed", "cancelled", "blocked", "max_steps", "max_turns",
                    "error", "incomplete", "stopped", "stuck", "timeout", "unverified", "ok", "other"],
        "tool": ["cua_run_code", "act", "draw", "task", "inspect", "find", "say", "check", "submit_task", "other"],
        "speaker_reason": [
            "too_short", "mismatch", "insufficient_speech", "model_error", "profile_revoked",
            "invalid_embedding", "borderline_deferred", "local_stop", "cancelled",
            "buffer_limit", "invalid_pcm", "other",
        ],
        "context": ["independent", "continuation", "reference"],
        "asr": ["final", "partial", "absent"],
        "intent": ["missing_object", "target_conflict", "weak_audio", "extra_action"],
    ]

    private static let agentTraceIntKeys: Set<String> = [
        "turn", "step", "idx", "tiles", "roi", "downgraded", "wire_b", "zooms", "steps", "turns",
        "cruise", "inspect", "model_inspect", "auto_inspect", "hires_ok", "hires_miss",
        "cmds", "roi_blk", "barge", "barge_abs", "barge_abt", "barge_coa", "ws_roll", "compactions", "idle_ff",
        "fseq", "cap_send_ms", "frame_age_ms", "prep_ms", "submit_tok_ms", "ttft_ms",
        "tok_ready_ms", "disp_ack_ms", "send_inj_ms", "cap_inj_ms", "dur_ms",
        "in_tok", "out_tok", "img_tok", "cache_tok", "jpeg_q", "jpeg_sub",
        "code", "voiced_ms", "utterance_id",
    ]

    private static let agentTraceVerbs: Set<String> = [
        "click", "double", "double_click", "right_click", "move", "drag", "scroll",
        "type", "key", "press", "combo", "timed_keys", "hold_key", "release_key", "hold", "release",
        "open", "wait", "inspect", "ask", "note", "task",
        "say", "load_history", "draw_box", "draw_circle", "draw_arrow", "draw_line",
        "draw_label", "draw_ink", "highlight", "copy", "clear", "done", "none", "other",
    ]

    private static let agentTraceReceipts: Set<String> = [
        "ok", "dispatched", "dispatched_no_visual_change", "verified", "waited", "scheduled_inspect", "recalled",
        "history_unavailable", "note_saved", "done", "asked", "answer", "no_command",
        "no_command_retry", "loop_blocked_same_zone", "focus_in_recipient_field", "focus_in_subject_field",
        "no_change_done_retry", "pre_click_not_executed", "done_needs_hires_verify", "hollow_done_retry",
        "roi_coord_frame_mismatch",
        "own_floating_window", "overlay_draw_in_canvas_task", "ai_meta_text_in_type", "user_utterance_echo_in_type",
        "calc_word_func_in_type", "skipped_roi_mutated",
        "skipped_stale_context", "stale_target", "stale_view", "not_dispatched", "no_ack", "effect_unknown",
        "local_ax_guard_confirm", "local_ax_guard_cancelled", "local_ax_guard_timeout", "confirm_target_changed",
        "combo_dispatched", "combo_aborted", "combo_aborted_unknown", "empty_combo", "timed_keys_unsupported",
        "mode_unavailable", "combo_rejected",
        "rejected", "blocked_readonly", "open_not_found",
        "open_unavailable", "open_needs_location", "draw_failed", "frame_held",
        "no_frame", "cancelled", "authority_blocked", "post_permission_denied", "denied", "error", "none", "other",
    ]

    private static let agentTraceCaps: Set<String> = [
        "frame_inspect", "tile_grid", "ax", "timed_keys", "direct", "jev", "none",
    ]

    private static let agentTraceErrors: Set<String> = [
        "realtime_timeout", "response_cancelled", "response_incomplete", "response_failed",
        "provider_error", "frame_held", "no_frame", "cancelled", "stale_target", "stale_view",
        "not_dispatched", "no_ack", "effect_unknown", "local_ax_guard_confirm",
        "local_ax_guard_cancelled", "local_ax_guard_timeout", "confirm_target_changed", "loop_blocked_same_zone", "skipped_roi_mutated",
        "open_not_found", "open_unavailable", "open_needs_location", "draw_failed",
        "authority_blocked", "start_failed", "scope_changed", "sharing_disabled",
        "window_lost", "app_not_in_front", "off_target_app", "off_target_window",
        "post_permission_denied", "timeout", "stuck", "stopped", "unverified", "other",
    ]

    private static let connectionDurations: Set<String> = [
        "transport_ms", "session_created_ms", "config_wait_ms", "config_ack_ms",
    ]

    private static let agentTraceAllKeys: Set<String> = Set(agentTraceEnumValues.keys)
        .union(connectionDurations)
        .union(agentTraceIntKeys)
        .union(["ts", "sid", "task", "model", "src", "sent", "verbs", "rcpt", "caps", "err", "speaker_similarity"])

    /// Strictly validates a content-free `agent.trace key=value ...` line so tampered
    /// or malformed log lines can never smuggle user text, paths, URLs, or secrets.
    static func allowedAgentTrace(_ line: String) -> String? {
        guard line.hasPrefix("agent.trace ") else { return nil }
        let parts = line.split(separator: " ", omittingEmptySubsequences: false)
        guard parts.count >= 3, parts[0] == "agent.trace" else { return nil }
        var seen: Set<String> = []
        for rawToken in parts.dropFirst() {
            let token = String(rawToken)
            guard let eq = token.firstIndex(of: "=") else { return nil }
            let key = String(token[..<eq])
            let val = String(token[token.index(after: eq)...])
            guard agentTraceAllKeys.contains(key), !seen.contains(key), !val.isEmpty else { return nil }
            guard val.firstMatch(of: #/^[A-Za-z0-9_.:/+,-]{1,80}$/#) != nil else { return nil }
            if val.contains("://") || val.contains("..") || val.contains("@") || val.contains("\\")
                || val.hasPrefix("/") || val.hasPrefix("~") {
                return nil
            }
            if val.firstMatch(of: #/(?i)(?:^sk-[a-z0-9_-]{8,}|bearer|api[_-]?key|token|secret|password)/#) != nil {
                return nil
            }
            if let allowedEnums = agentTraceEnumValues[key] {
                guard allowedEnums.contains(val) else { return nil }
            } else if connectionDurations.contains(key) {
                guard val.wholeMatch(of: #/0|[1-9][0-9]{0,8}/#) != nil else { return nil }
            } else if agentTraceIntKeys.contains(key) {
                guard val.allSatisfy(\.isASCII) && val.allSatisfy(\.isNumber) else { return nil }
            } else if key == "src" || key == "sent" {
                guard val.firstMatch(of: #/^[1-9][0-9]{0,4}x[1-9][0-9]{0,4}$/#) != nil else { return nil }
            } else if key == "ts" {
                guard val.firstMatch(of: #/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/#) != nil else { return nil }
            } else if key == "sid" {
                guard val.firstMatch(of: #/^[0-9a-f]{4,16}$/#) != nil else { return nil }
            } else if key == "task" {
                guard val.firstMatch(of: #/^[A-Za-z0-9_-]{1,24}$/#) != nil else { return nil }
            } else if key == "model" {
                guard val.firstMatch(of: #/^[A-Za-z0-9][A-Za-z0-9_.:/+-]{0,63}$/#) != nil else { return nil }
            } else if key == "verbs" {
                guard val.split(separator: ",", omittingEmptySubsequences: false).allSatisfy({ agentTraceVerbs.contains(String($0)) }) else { return nil }
            } else if key == "rcpt" {
                guard val.split(separator: ",", omittingEmptySubsequences: false).allSatisfy({ agentTraceReceipts.contains(String($0)) }) else { return nil }
            } else if key == "caps" {
                guard val.split(separator: ",", omittingEmptySubsequences: false).allSatisfy({ agentTraceCaps.contains(String($0)) }) else { return nil }
            } else if key == "err" {
                guard agentTraceErrors.contains(val)
                    || val.firstMatch(of: #/^[A-Z][A-Za-z0-9]{1,39}(?:Error|Exception|Warning|Timeout|Cancelled)$/#) != nil
                else { return nil }
            } else if key == "speaker_similarity" {
                guard val.firstMatch(of: #/^-?(?:0(?:\.\d{1,3})?|1(?:\.0{1,3})?)$/#) != nil else { return nil }
            }
            seen.insert(key)
        }
        guard seen.contains("agent"), seen.contains("ev") else { return nil }
        if parts.contains("ev=connection") {
            guard parts.contains("agent=stardive"),
                  seen.subtracting(["ts", "agent", "ev"]) == connectionDurations else { return nil }
        } else if !seen.isDisjoint(with: connectionDurations) {
            return nil
        }
        return line
    }

    /// Keys out, quoted text blanked (a typed line or a title in quotes),
    /// the home folder shortened, one line at most `lineLimit` characters.
    /// Traceback `File "..."` paths keep their path.
    public static func scrub(_ line: String, secrets: [String], home: String = NSHomeDirectory()) -> String {
        var t = BrainLaunch.redact(line, secrets: secrets)
        if !home.isEmpty, home != "/" { t = t.replacingOccurrences(of: home, with: "~") }
        let isFrame = t.trimmingCharacters(in: .whitespaces).hasPrefix("File \"")
        if !isFrame { t = blankQuotes(t) }
        return t.count > lineLimit ? String(t.prefix(lineLimit - 1)) + "…" : t
    }

    /// Quoted text blanked, escaped quotes included (`"a \"b\" c"` is one
    /// string), and an unclosed quote blanks to the end of the line, so a
    /// cut-off typed line never leaks its tail.
    static func blankQuotes(_ line: String) -> String {
        var t = line
        t = t.replacingOccurrences(of: #""(?:[^"\\]|\\.?)*(?:"|$)"#, with: "\"…\"", options: .regularExpression)
        t = t.replacingOccurrences(of: #"“[^”]*(?:”|$)"#, with: "“…”", options: .regularExpression)
        t = t.replacingOccurrences(of: #"(^|[\s(\[=:])'(?:[^'\\]|\\.?)*(?:'|$)"#, with: "$1'…'",
                                   options: .regularExpression)
        return t
    }

    static func onOff(_ b: Bool) -> String { b ? "on" : "off" }
    static func yesNo(_ b: Bool) -> String { b ? "yes" : "no" }
}
