import Foundation
import Testing
@testable import FreefallCore

@Suite struct CompanionNoticeTests {
    @Test func shortLinesFitTheOverlayAndNeverCutAWord() {
        let long = "Task failed: ProviderError: HTTP 429 from generativelanguage.googleapis.com: RESOURCE_EXHAUSTED"
        let fit = CompanionNotice.fit(long)
        #expect(fit.count <= 40)
        #expect(fit == "Task failed: ProviderError: HTTP 429…")
        #expect(CompanionNotice.fit("Blocked for safety") == "Blocked for safety")  // short text is kept
        #expect(CompanionNotice.fit("two\nlines   and  spaces") == "two lines and spaces")
        #expect(CompanionNotice.fit(String(repeating: "x", count: 60)).count == 40)  // one long word
        #expect(CompanionNotice.fit("Stopped because the window closed, and then something else") == "Stopped because the window closed, and…")
        #expect(CompanionNotice.fit("Stopped because the window had closed, then more") == "Stopped because the window had closed…")  // no dangling comma
    }

    @Test func everyErrorSaysWhatHappenedInFortyCharacters() {
        let long = String(repeating: "detail ", count: 30)
        for code in ["timeout", "stuck", "max_turns", "unverified", "instant", "insert", "agent_acting", "acting_lock", "audio", "audio_busy",
                     "audio_empty", "capture_start", "task", "error", "something_new"] {
            let n = CompanionNotice.error(code: code, message: long)
            #expect(n.short.count <= CompanionNotice.limit, "\(code): \(n.short)")
            #expect(!n.short.isEmpty && n.full == long.trimmingCharacters(in: .whitespaces))
        }
    }

    @Test func nonEmptyBrainErrorsPassThroughVerbatimWithoutSubstringRewriting() {
        let cases: [(String, String, String?)] = [
            ("task", "Task failed: ProviderError: HTTP 429 from api.example.com: rate limit reached for requests", "network"),
            ("task", "Task failed: ProviderError: HTTP 401 from api.example.com: invalid api key provided [redacted]", "auth"),
            ("task", "Task failed: ConnectError: could not connect to api.example.com", "network"),
            ("timeout", "Task exceeded its time limit", "network"),
            ("task", "Blocked for safety", "safety"),
            ("stopped", "Task stopped: command failed or denied", "task"),
            ("unverified", "Task ended without verification: Could not verify the folder transition after the gesture.", "task"),
            ("error", "Model call failed (ollama:chat-20240401): HTTP 429 from localhost: too many requests", "network"),
        ]
        for (code, message, category) in cases {
            let n = CompanionNotice.error(code: code, message: message, category: category)
            #expect(n.short.count <= CompanionNotice.limit)
            #expect(n.full == message, "client must never rewrite non-empty brain copy for \(code)")
        }
        // Structured category selects concise short title when the full message exceeds 40 chars.
        let longCredits = CompanionNotice.error(
            code: "task",
            message: String(repeating: "credit detail ", count: 6),
            category: "credits"
        )
        #expect(longCredits.short == tr("锐识积分不足", "Insufficient Raixis credits"))
        #expect(longCredits.full == String(repeating: "credit detail ", count: 6).trimmingCharacters(in: .whitespaces))
    }

    @Test func structuredClassificationIgnoresMessageWordingAndLanguage() {
        let en = CompanionNotice.classify(
            ErrorEvent(code: "stopped", message: "Task stopped: command failed or denied", terminal: true, category: "task"),
            taskActive: true
        )
        let zh = CompanionNotice.classify(
            ErrorEvent(code: "stopped", message: "当前任务已停止", terminal: true, category: "task"),
            taskActive: true
        )
        let folder = CompanionNotice.classify(
            ErrorEvent(code: "unverified", message: "folder transition after the gesture", terminal: true, category: "task"),
            taskActive: false
        )
        let widget = CompanionNotice.classify(
            ErrorEvent(code: "unverified", message: "widget check unconfirmed", terminal: true, category: "task"),
            taskActive: false
        )
        #expect(en.showNow == zh.showNow && en.paneClass == zh.paneClass)
        #expect(folder.showNow == widget.showNow && folder.paneClass == widget.paneClass)
        #expect(en.showNow && folder.showNow)

        // Explicit terminal=false stays silent even for codes that would otherwise surface.
        let suppressed = CompanionNotice.classify(
            ErrorEvent(code: "auth_expired", message: "transient refresh", terminal: false, category: "auth"),
            taskActive: true
        )
        #expect(!suppressed.showNow && !suppressed.shouldBuffer)
    }

    @Test func screenHoldNoticesFitAndDoNotClaimThatAnUnknownFieldIsAPassword() {
        let focus = "frame held: the focused element may be a password field and could not be checked"
        let page = "frame held: the focused field in a web page could not be checked"
        let prefix = "Task failed: the app stopped sending the screen: "
        let n = CompanionNotice.error(code: "error", message: prefix + focus)
        #expect(n.short == tr("焦点无法核实，已暂停共享", "Sharing paused. Can't verify focus."))
        #expect(n.full.contains(tr("无法判断", "couldn't check whether")))
        let cases = [focus, page, "frame held: focused password field has no bounds",
                     "frame held: Accessibility is off, so password fields cannot be hidden",
                     "frame held: the web page is too large to check for password fields",
                     "frame held: the web page shows no content to Accessibility",
                     "waiting for a fresh frame after capture resumed"]
        let labels = cases.map { CompanionNotice.error(code: "error", message: prefix + $0).short }
        #expect(Set(labels).count == cases.count)
        #expect(labels.allSatisfy { !$0.isEmpty && $0.count <= CompanionNotice.limit && !$0.contains("…") })
        #expect(labels.last == tr("暂停已解除，尚未收到新画面", "No fresh frame after sharing resumed."))
    }

    @Test func screenHoldEnvelopesDoNotEchoOrClassifyUntrustedFocusText() {
        let unknown = "frame held: sensitive-marker HTTP 401"
        let cases = [
            ("error", "Task failed: the app stopped sending the screen: \(unknown)"),
            ("stopped", "Task stopped: the app stopped sending the screen: \(unknown)"),
            ("instant", "Nothing was done: the app stopped sending the screen (\(unknown))."),
            ("unverified", "Task ended without verification: model said done but the app held the screen until the deadline (\(unknown)), so it was not checked")
        ]
        for (code, message) in cases {
            let n = CompanionNotice.error(code: code, message: message)
            #expect(n.short == tr("屏幕共享已暂停", "Screen sharing paused."))
            #expect(!n.full.contains("sensitive-marker") && !n.full.contains("401"))
        }
        // Quoted prefix inside a normal provider error is not treated as a screen-hold envelope.
        let quoted = "Model call failed (fixture): HTTP 401. " + cases[0].1
        #expect(CompanionNotice.error(code: "error", message: quoted, category: "auth").short
                == tr("锐识登录已过期", "Raixis session expired"))
        #expect(CompanionNotice.error(code: "audio", message: cases[0].1).short
                == tr("未能识别语音", "I could not hear that"))
    }

    @Test func aShortErrorIsShownAsItIs() {
        let n = CompanionNotice.error(code: "audio_empty", message: "No audio: hold the talk keys")
        #expect(n.short == "No audio: hold the talk keys" && n.full == "No audio: hold the talk keys")
    }

    @Test func theConnectionNoticesFitAndExplain() {
        let r = CompanionNotice.reconnecting(reason: "The network connection was lost.", attempt: 2, of: 5)
        #expect(r.short == tr("连接已断开，正在重连", "Lost the brain. Reconnecting") && r.short.count <= 40)
        #expect(r.full.contains(tr("第 2/5 次", "try 2 of 5")))
        let g = CompanionNotice.gaveUp(reason: "Could not connect to the server.", tries: 5)
        #expect(g.short == tr("无法连接运行服务", "Can't reach the desktop service") && g.short.count <= 40)
        #expect(g.full.contains(tr("尝试 5 次后", "after 5 tries")))
        #expect(g.full.contains(tr("设置 → 高级与关于 → 运行服务", "Settings > Advanced & About > Desktop service")))
        #expect(CompanionNotice.reconnected.short == tr("已重新连接", "Back online"))
    }

    /// #1237: the label says which setting keeps Live off, whole, for every model.
    @Test func liveRefusedFitsTheLabelForEveryCause() {
        for model in LocalSpeechModel.all.map(Optional.some) + [nil] {
            for whisperServer in [true, false] {
                let n = CompanionNotice.liveRefused(model: model, whisperServer: whisperServer)
                #expect(n.short.hasSuffix(tr("连续语音关闭", ": Live is off")), "\(n.short)")  // not cut
                #expect(n.short.count <= CompanionNotice.limit)
                // The bubble shows 4 lines and the card 6: what to do comes first, and it stays short.
                #expect(n.full.hasPrefix(tr("如需开启连续语音，", "To use Live, ")) && n.full.count <= 200, "\(n.full.count): \(n.full)")
                if let model { #expect(n.short.contains(model.name) && n.full.contains(tr("云端", "choose Cloud"))) }
            }
        }
    }

    @Test func retriesBackOffThenStop() {
        let p = ReconnectPolicy()
        #expect((1...5).compactMap { p.delay(before: $0) } == [0.5, 1, 2, 4, 8])
        #expect(p.delay(before: 6) == nil && p.delay(before: 0) == nil && p.tries == 5)
    }

    @Test func maxTurnsNoticePreservesActualTurnCountAndExtensions() throws {
        let plain = CompanionNotice.error(code: "max_turns", message: "Stopped after 10 turns without finishing")
        #expect(plain.short.count <= CompanionNotice.limit)
        #expect(plain.full == "Stopped after 10 turns without finishing")

        let extended = CompanionNotice.error(code: "max_turns", message: "Stopped after 16 turns (extended 6) without finishing")
        #expect(extended.short.count <= CompanionNotice.limit)
        #expect(extended.full == "Stopped after 16 turns (extended 6) without finishing")

        let fallback = CompanionNotice.error(code: "max_turns", message: "")
        #expect(fallback.short == tr("已达最大步数，任务停止", "Ran out of steps before finishing"))

        // ErrorEvent.task_id accepts string/int/null and rejects schema-invalid nested objects.
        let intEvent = try JSONDecoder().decode(ErrorEvent.self, from: Data(#"{"code":"task","message":"x","task_id":7}"#.utf8))
        #expect(intEvent.task_id == "7")
        let strEvent = try JSONDecoder().decode(ErrorEvent.self, from: Data(#"{"code":"task","message":"x","task_id":"7"}"#.utf8))
        #expect(strEvent.task_id == "7")
        let nullEvent = try JSONDecoder().decode(ErrorEvent.self, from: Data(#"{"code":"task","message":"x","task_id":null}"#.utf8))
        #expect(nullEvent.task_id == nil)
        #expect(throws: DecodingError.self) {
            _ = try JSONDecoder().decode(ErrorEvent.self, from: Data(#"{"code":"task","message":"x","task_id":{"nested":1}}"#.utf8))
        }
    }

    @Test func listeningGuidanceStaysConciseWithoutTokenOrCreditNagging() {
        #expect(ListeningGuidance.pauseAccessibility == tr("暂停聆听", "Pause listening"))
        #expect(ListeningGuidance.resumeAccessibility == tr("继续聆听", "Resume listening"))
        #expect(!ListeningGuidance.listeningCaption.isEmpty)
        #expect(ListeningGuidance.pauseHelp.contains(tr("暂停聆听", "Pause listening")))
        #expect(ListeningGuidance.pausedHeadline == tr("暂停聆听", "Listening paused"))
        #expect(ListeningGuidance.pausedCaption.contains(tr("麦克风", "mic")))
        #expect(ListeningGuidance.settingsHint.contains(tr("暂停聆听", "pause listening")))
        for text in [ListeningGuidance.listeningCaption, ListeningGuidance.pausedHeadline,
                     ListeningGuidance.pausedCaption, ListeningGuidance.pauseHelp,
                     ListeningGuidance.settingsHint, ListeningGuidance.menuBarLiveHint] {
            #expect(!text.contains("冻结"))
            #expect(!text.localizedCaseInsensitiveContains("token"))
            #expect(!text.contains("积分"))
            #expect(!text.localizedCaseInsensitiveContains("credit"))
        }
    }

    @Test func voiceprintWaveMovesWhenListeningAndStaysStillWhenPaused() {
        let pausedA = VoiceprintWaveMath.barHeights(active: false, level: nil, time: 0.0)
        let pausedB = VoiceprintWaveMath.barHeights(active: false, level: 4, time: 1.7)
        #expect(pausedA.count == 5)
        #expect(pausedA == pausedB)
        #expect(pausedA == VoiceprintWaveMath.pausedHeights)

        let liveT0 = VoiceprintWaveMath.barHeights(active: true, level: 0, time: 0.0)
        let liveT1 = VoiceprintWaveMath.barHeights(active: true, level: 0, time: 0.45)
        #expect(liveT0.count == 5 && liveT0 != liveT1)
        #expect(liveT0.allSatisfy { $0 >= 0.18 && $0 <= 1.0 })

        let quietPeak = VoiceprintWaveMath.barHeights(active: true, level: 0, time: 0.2).max() ?? 0
        let loudPeak = VoiceprintWaveMath.barHeights(active: true, level: 5, time: 0.2).max() ?? 0
        #expect(loudPeak > quietPeak)

        let captured = [0.35, 0.82, 0.61, 0.94, 0.29]
        #expect(VoiceprintWaveMath.freeze(lastHeights: captured) == captured)
        #expect(VoiceprintWaveMath.freeze(lastHeights: []) == VoiceprintWaveMath.pausedHeights)
    }

    @Test func insufficientCreditsGetsDedicatedFallbackByCodeAndCategoryWithoutRewritingProse() {
        let byCode = CompanionNotice.error(code: "insufficient_credits", message: "insufficient_credits", category: "credits")
        #expect(byCode.short == tr("锐识积分不足", "Insufficient Raixis credits"))
        #expect(byCode.full.contains(tr("充值", "Top up")))

        let byCategory = CompanionNotice.error(
            code: "task",
            message: "Model call failed (raixis:doubao-seed-2-2-turbo): Raixis HTTP 402 payment required",
            category: "credits"
        )
        #expect(byCategory.short == tr("锐识积分不足", "Insufficient Raixis credits"))
        #expect(byCategory.full == "Model call failed (raixis:doubao-seed-2-2-turbo): Raixis HTTP 402 payment required")

        let zhAlready = CompanionNotice.error(code: "insufficient_credits", message: "锐识积分不足，请充值后恢复监听。", category: "credits")
        #expect(zhAlready.full == "锐识积分不足，请充值后恢复监听。")
    }

    @Test func accountCodesWithoutAMessageUseTheLocalizedTitleAndStep() {
        let credits = tr("锐识积分不足", "Insufficient Raixis credits")
        let expired = tr("锐识登录已过期", "Raixis session expired")
        for (code, title, step) in [
            ("insufficient_credits", credits, tr("充值", "Top up")),
            ("auth_expired", expired, tr("重新登录", "Sign in"))
        ] {
            for message in ["", " ", code, "  \(code)\n"] {
                let notice = CompanionNotice.error(code: code, message: message)
                #expect(notice.short == title)
                #expect(notice.full.contains(title) && notice.full.contains(step))
                #expect(!notice.full.contains(code))
            }
        }
    }

    @Test func accountCodesKeepSpecificProviderMessages() {
        let creditDetail = tr("方舟余额不足，请充值。", "Top up your Ark balance.")
        let loginDetail = tr("请重新登录工作区。", "Sign in to your workspace.")
        for (code, text) in [("insufficient_credits", creditDetail), ("auth_expired", loginDetail)] {
            let notice = CompanionNotice.error(code: code, message: text)
            #expect(notice.short == text)
            #expect(notice.full == text)
        }
    }
}
