import CoreGraphics
import Foundation
@testable import FreefallClient
import FreefallCore
import Testing

/// The live agent either stops at the refusal or submits the same action once
/// with its original token and a fresh command ID after a verified answer.
@MainActor
func sendReviewCommand(_ command: [String: JSONValue], to session: ClientSession,
                       token: String? = nil, afterSubmit: ((Envelope) -> Void)? = nil) async throws -> ExecOutcome {
    var item = command
    if let token {
        item["cmd_id"] = .string(UUID().uuidString)
        item["confirm_token"] = .string(token)
        item.removeValue(forKey: "confirm_handoff")
    }
    var result: ExecOutcome?
    session.events.commandDone = { _, out in result = out }
    let message = Envelope(type: EventType.commands, ts: 1, data: ["cmds": [.object(item)]])
    session.handle(message)
    afterSubmit?(message)
    let deadline = ContinuousClock.now + .seconds(5)
    while session.inputUnfinished && ContinuousClock.now < deadline { await Task.yield() }
    #expect(!session.inputUnfinished)
    return try #require(result)
}

@Suite("LocalAXGuard ClickPacing & QwenDirect LiveProvider")
struct LocalAXGuardTests {
    @Test func combinedButtonLabelsKeepTheirAction() {
        for name in ["删除并关闭", "Delete closed tabs", "Disclose & Pay", "立即支付", "发红包",
                     "发送", "立即发送", "发送并关闭", "Send", "Send & Close",
                     "Resend email", "傳送訊息", "传送文件", "发送文件", "发送位置",
                     "发送联系人", "发送人名片", "Send status update", "Send logs to support",
                     "发送给朋友", "Send to Alex"] {
            let button = AXTargetSnapshot(role: "AXButton", title: name)
            #expect(LocalAXGuard.matchRiskKeyword(in: button) != nil, "expected risk match for \(name)")
        }
        // Generic labels, navigation/history views, safe compounds, and cancel/draft actions never prompt on their own.
        for name in ["已发送", "发送记录", "发送消息记录", "发送历史", "发送设置", "发送状态",
                     "发送方式", "Send history", "Send settings",
                     "确认", "Confirm", "取消", "关闭", "Close", "Cancel", "Save draft", "Pay schedule",
                     "支付设置", "支付宝", "清空搜索", "Payment details"] {
            #expect(LocalAXGuard.matchRiskKeyword(in: AXTargetSnapshot(role: "AXButton", title: name)) == nil,
                    "unexpected risk match for \(name)")
        }
        // Clicking an editable chat input box only focuses it (even inside a send dialog), while Return in a chat composer prompts.
        let chatInput = AXTargetSnapshot(role: "AXTextArea", title: "发送消息给张三")
        #expect(LocalAXGuard.matchRiskKeyword(in: chatInput, forReturnSubmit: false) == nil)
        #expect(LocalAXGuard.matchRiskKeyword(in: chatInput, forReturnSubmit: true) == "发送")
        let chatFocusInsideDialog = AXTargetSnapshot(role: "AXTextArea", title: "消息", dialog: "发送消息")
        #expect(LocalAXGuard.matchRiskKeyword(in: chatFocusInsideDialog, forReturnSubmit: false) == nil)
        let baiduSupportChat = AXTargetSnapshot(role: "AXTextArea", title: "输入消息给百度客服")
        #expect(LocalAXGuard.matchRiskKeyword(in: baiduSupportChat, forReturnSubmit: true) == "发送")
        // Electron/web chat composers exposing placeholder text via help/AXPlaceholderValue must confirm on Return,
        // while search fields whose placeholder mentions chat ("搜索聊天记录") stay safe and document editors stay excluded.
        let placeholderChat = AXTargetSnapshot(role: "AXTextArea", title: "", label: "", help: "发给 林清河")
        #expect(LocalAXGuard.isChatOrMailComposer(placeholderChat))
        #expect(LocalAXGuard.matchRiskKeyword(in: placeholderChat, forReturnSubmit: false) == nil)
        #expect(LocalAXGuard.matchRiskKeyword(in: placeholderChat, forReturnSubmit: true) == "发送")
        let placeholderSearch = AXTargetSnapshot(role: "AXTextField", title: "", label: "", help: "搜索聊天记录")
        #expect(LocalAXGuard.isSearchOrAddressField(placeholderSearch))
        #expect(!LocalAXGuard.isChatOrMailComposer(placeholderSearch))
        #expect(LocalAXGuard.matchRiskKeyword(in: placeholderSearch, forReturnSubmit: true) == nil)
        let docWithHelp = AXTargetSnapshot(role: "AXTextArea", title: "chat_notes.md", help: "按 Enter 发送")
        #expect(!LocalAXGuard.isChatOrMailComposer(docWithHelp))
        #expect(LocalAXGuard.matchRiskKeyword(in: docWithHelp, forReturnSubmit: true) == nil)
        // Search boxes and ordinary/document editors must never prompt on Return, even if surrounding dialog mentions send.
        let searchBox = AXTargetSnapshot(role: "AXSearchField", title: "百度搜索")
        #expect(LocalAXGuard.matchRiskKeyword(in: searchBox, forReturnSubmit: true) == nil)
        let searchInsideSendDialog = AXTargetSnapshot(role: "AXSearchField", title: "搜索", dialog: "发送消息")
        #expect(LocalAXGuard.matchRiskKeyword(in: searchInsideSendDialog, forReturnSubmit: true) == nil)
        for docTitle in ["备忘录", "README.md", "邮件模板.md"] {
            let docEditor = AXTargetSnapshot(role: "AXTextArea", title: docTitle, value: "发送给张三")
            #expect(LocalAXGuard.matchRiskKeyword(in: docEditor, forReturnSubmit: true) == nil,
                    "unexpected Return prompt in document editor \(docTitle)")
        }
        // A dialog mentioning payment or deletion still guards generic buttons, while Cancel backs out.
        let deleteConfirm = AXTargetSnapshot(role: "AXButton", title: "确定", dialog: "确认删除这个文件？")
        #expect(LocalAXGuard.matchRiskKeyword(in: deleteConfirm) == "删除")
        let deleteCancel = AXTargetSnapshot(role: "AXButton", title: "取消", dialog: "确认删除这个文件？")
        #expect(LocalAXGuard.matchRiskKeyword(in: deleteCancel) == nil)
    }

    @Test("Financial trading and funds transfer targets confirm while read-only market views pass")
    func financialTradingAndFundsTransferKeywords() {
        for name in [
            "立即买入", "一键卖出", "全部清仓", "确认平仓", "全部撤单", "确认委托", "確認委託", "提交委託",
            "立即申购", "全部赎回", "确认提现", "转出", "立即还款", "确认交易签名",
            "Sell Now", "Sell 100 Shares", "Withdraw Funds", "Confirm Swap",
            "Sign Transaction", "Place Buy Order", "Cancel Order", "Confirm Order",
        ] {
            let button = AXTargetSnapshot(role: "AXButton", title: name)
            #expect(LocalAXGuard.matchRiskKeyword(in: button) != nil, "expected match for \(name)")
        }
        for name in [
            "买入价", "卖出评级", "当日委托", "我的持仓", "补仓记录", "補倉記錄", "提现记录", "申购费率",
            "还款计划", "转入人工", "转入客服", "兑换码", "兑换中心", "兑换商城", "修改邮件签名",
            "Sell price", "sell-price", "Best sellers", "Withdrawal History", "withdrawal-history",
            "Redeem code", "Swap columns", "Sign in",
        ] {
            let button = AXTargetSnapshot(role: "AXButton", title: name)
            #expect(LocalAXGuard.matchRiskKeyword(in: button) == nil, "unexpected match for \(name)")
        }
        let tradeConfirm = AXTargetSnapshot(role: "AXButton", title: "确定", dialog: "确认委托买入 100 股？")
        #expect(LocalAXGuard.matchRiskKeyword(in: tradeConfirm) != nil)
        let tradeCancel = AXTargetSnapshot(role: "AXButton", title: "取消", dialog: "确认委托买入 100 股？")
        #expect(LocalAXGuard.matchRiskKeyword(in: tradeCancel) == nil)
    }

    @Test("Chinese clear, reset and dissolve labels confirm while benign bare clear/reset/remove stay safe")
    func chineseClearResetAndDissolveKeywords() {
        for name in [
            "清除全部数据", "清除缓存和数据", "清除浏览数据", "清除数据", "清除历史记录", "清除聊天记录", "清除网站数据",
            "恢复出厂重置", "重置此电脑", "重置所有内容和设置", "重設此電腦", "重設密碼",
            "重置所有设置", "重置设置", "重置密码",
            "移除账号", "移除成员", "移除密钥", "移除银行卡", "Remove Account", "Remove payment method", "Permanently Remove",
            "解散群聊", "作废发票", "注销账户", "註銷帳號", "永久清除搜索记录",
            "退出登录", "退出登入", "登出", "Sign Out", "Logout",
            "关机", "關機", "重启", "重啟", "重新启动", "Shut Down", "Reboot", "Reset this PC",
        ] {
            let button = AXTargetSnapshot(role: "AXButton", title: name)
            #expect(LocalAXGuard.matchRiskKeyword(in: button) != nil, "expected match for \(name)")
        }
        for name in [
            "清除", "全部清除", "重置", "移除", "Remove", "Clear", "Reset",
            "清空搜索", "清除搜索", "清除搜索记录", "清除筛选", "清除缓存", "清除搜尋", "清除篩選", "清除過濾", "清除快取",
            "清除输入框内容", "清除单元格内容", "清除当前内容", "清除后继续浏览", "点击清除按钮不会影响你的数据",
            "重置筛选", "重置过滤", "重置搜索", "重置缩放", "重置视图", "重置排序", "重置篩選", "重置搜尋", "重置縮放", "重置視圖",
            "重置字体设置", "重置页面设置", "Clear Contents", "Clear selected content",
            "重启应用", "自动重启", "定时关机", "重置密码说明", "Auto-reboot", "Shutdown timer", "Sign out settings",
            "SendGrid", "打开设置",
        ] {
            let button = AXTargetSnapshot(role: "AXButton", title: name)
            #expect(LocalAXGuard.matchRiskKeyword(in: button) == nil, "unexpected match for \(name)")
        }
        for (dialog, expectedLabel) in [
            ("要清除所有内容吗？", "清除所有内容"),
            ("确定要移除此设备吗？", "移除设备"),
            ("确定要重置所有内容和设置吗？", "重置所有内容和设置"),
            ("Are you sure you want to remove this account?", "remove account"),
            ("Are you sure you want to reset your password?", "reset password"),
            ("Remove this payment method", "remove payment method"),
        ] {
            let confirm = AXTargetSnapshot(role: "AXButton", title: "确定", dialog: dialog)
            #expect(LocalAXGuard.matchRiskKeyword(in: confirm) == expectedLabel, "expected \(expectedLabel) for \(dialog)")
        }
        // Custom/empty riskKeywords must NOT bypass caller configuration via structured fallback.
        #expect(LocalAXGuard.matchRiskKeyword(in: AXTargetSnapshot(role: "AXButton", title: "重置此电脑"), riskKeywords: []) == nil)
        #expect(LocalAXGuard.matchRiskKeyword(in: AXTargetSnapshot(role: "AXButton", title: "Remove this account"), riskKeywords: []) == nil)
        #expect(LocalAXGuard.matchRiskKeyword(in: AXTargetSnapshot(role: "AXButton", title: "Remove this account"), riskKeywords: ["支付"]) == nil)
        let deferReboot = AXTargetSnapshot(role: "AXButton", title: "稍后重启", dialog: "更新已完成，是否立即重新启动？")
        #expect(LocalAXGuard.matchRiskKeyword(in: deferReboot) == nil)
        let exitFullscreen = AXTargetSnapshot(role: "AXButton", title: "退出全屏", dialog: "确认删除该文件？")
        #expect(LocalAXGuard.matchRiskKeyword(in: exitFullscreen) == nil)
        for id in ["factoryReset", "resetPassword", "removeAccount", "btn-remove-account", "signOutButton"] {
            let btn = AXTargetSnapshot(role: "AXButton", identifier: id)
            #expect(LocalAXGuard.matchRiskKeyword(in: btn) != nil, "expected identifier match for \(id)")
        }
    }

    @Test("Only an exact filter button title is routine, without masking other fields")
    func exactFilterButtonTitles() {
        let guardCheck = LocalAXGuard(reader: { _ in nil }, prompt: { _ in .cancelled("review") })
        func review(_ target: AXTargetSnapshot, verb: String = "click",
                    submitting: Bool = false, sensitive: Bool = false, dialog: Bool = false) -> ClickPacingDecision {
            guardCheck.reviewOutcome(.resolved(target), point: .zero, verb: verb, forReturnSubmit: submitting,
                                     sensitiveIntent: sensitive, hasHighRiskDialog: dialog)
        }
        for verb in ["清除", "重置"] {
            for quantity in ["全部", "所有"] {
                for field in ["筛选条件", "篩選條件", "过滤条件", "過濾條件"] {
                    let title = verb + quantity + field
                    let button = AXTargetSnapshot(role: "AXButton", title: title)
                    #expect(review(button) == .proceed)
                    let described = AXTargetSnapshot(role: "AXButton", title: title, label: "当前列表")
                    #expect(review(described) == .proceed)
                    let neutral = AXTargetSnapshot(role: "AXButton", title: title, help: "当前列表", identifier: "filter_list")
                    #expect(review(neutral) == .proceed)
                    #expect(review(button, submitting: true) == .cancelled("review"))
                    #expect(review(button, sensitive: true) == .cancelled("review"))
                    #expect(review(button, dialog: true) == .cancelled("review"))
                    #expect(LocalAXGuard.matchRiskKeyword(in: button) != nil)
                    let custom = LocalAXGuard(riskKeywords: [verb], reader: { _ in button },
                                              prompt: { _ in .cancelled("custom") })
                    #expect(custom.review(point: .zero, verb: "click") == .cancelled("custom"))
                    for action in ["press", "hold", "drag", "double"] {
                        #expect(review(button, verb: action) == .cancelled("review"))
                    }
                    for snapshot in [
                        AXTargetSnapshot(role: "AXMenuItem", title: title),
                        AXTargetSnapshot(role: "AXTextField", title: title),
                        AXTargetSnapshot(role: "AXButton", title: " " + title),
                        AXTargetSnapshot(role: "AXButton", title: title + " "),
                        AXTargetSnapshot(role: "AXButton", title: title + "和排序"),
                        AXTargetSnapshot(role: "AXButton", title: "请" + title),
                        AXTargetSnapshot(role: "AXButton", title: title + "并清空列表"),
                        AXTargetSnapshot(role: "AXButton", label: title),
                        AXTargetSnapshot(role: "AXButton", value: title),
                        AXTargetSnapshot(role: "AXButton", title: title, defaultButton: "删除"),
                        AXTargetSnapshot(role: "AXButton", title: title, label: "重置密码"),
                        AXTargetSnapshot(role: "AXButton", title: title, value: "清除全部数据"),
                        AXTargetSnapshot(role: "AXButton", title: title, help: "永久删除此项目"),
                        AXTargetSnapshot(role: "AXButton", title: title, help: "Pay"),
                        AXTargetSnapshot(role: "AXButton", title: title, identifier: "btn_confirm_payment"),
                        AXTargetSnapshot(role: "AXButton", title: title, dialog: "确定删除文件吗？"),
                    ] {
                        #expect(review(snapshot) == .cancelled("review"))
                    }
                }
            }
        }
    }

    @Test("safe controls pass immediately without ClickPacing prompt")
    func safeControlsProceed() {
        var prompted = false
        let guardCheck = LocalAXGuard(
            reader: { _ in AXTargetSnapshot(role: "AXButton", title: "保存草稿", label: "Save draft") },
            prompt: { _ in
                prompted = true
                return .cancelled("should_not_prompt")
            }
        )
        #expect(guardCheck.review(point: CGPoint(x: 400, y: 300), verb: "click") == .proceed)
        #expect(!prompted)
    }

    @Test("destructive Chinese and English targets trigger ClickPacing prompt and honor cancel/proceed")
    func highRiskControlsPrompt() {
        var captured: ClickPacingRequest?
        let cancelGuard = LocalAXGuard(
            countdownSeconds: 2.5,
            reader: { _ in AXTargetSnapshot(role: "AXButton", title: "立即支付 ¥4280", label: "Confirm Payment") },
            prompt: { req in
                captured = req
                return .cancelled("user_rejected")
            }
        )
        let decision = cancelGuard.review(point: CGPoint(x: 620, y: 510), verb: "click")
        #expect(decision == .cancelled("user_rejected"))
        #expect(captured?.matchedKeyword == "支付")
        #expect(captured?.countdownSeconds == 2.5)

        let allowGuard = LocalAXGuard(
            reader: { _ in AXTargetSnapshot(role: "AXButton", title: "Delete file") },
            prompt: { _ in .proceed }
        )
        #expect(allowGuard.review(point: CGPoint(x: 100, y: 100), verb: "click") == .proceed)
    }

    @Test("word boundary protects safe English substrings like display")
    func englishWordBoundary() {
        let g = LocalAXGuard(
            reader: { _ in AXTargetSnapshot(role: "AXButton", title: "Display settings") },
            prompt: { _ in .cancelled("false_positive") }
        )
        #expect(g.review(point: CGPoint(x: 20, y: 20), verb: "click") == .proceed)
    }

    @Test("Review standalone pay buttons without matching non-destructive text")
    func standaloneButtons() {
        for name in [" PAY ", "付款", "删除"] {
            let button = AXTargetSnapshot(role: "AXButton", title: name, label: "Dialog action")
            let named = AXTargetSnapshot(role: "AXButton", label: name)
            #expect(LocalAXGuard.matchRiskKeyword(in: button) != nil)
            #expect(LocalAXGuard.matchRiskKeyword(in: named) != nil)
            #expect(LocalAXGuard.matchRiskKeyword(in: button, riskKeywords: []) == nil)
        }
        for name in ["确认", "Confirm", "确认时间", "Confirm email settings", "Payment details", "Pay schedule", "保存草稿"] {
            #expect(LocalAXGuard.matchRiskKeyword(in: AXTargetSnapshot(role: "AXButton", title: name)) == nil)
        }
        #expect(LocalAXGuard.matchRiskKeyword(in: AXTargetSnapshot(role: "AXTextField", value: "删除")) == nil)
    }

    @Test("Generic or icon-only targets trigger semantic fallback only when intent is sensitive")
    func genericOrEmptyTargetDetection() {
        #expect(LocalAXGuard.isGenericOrEmpty(nil))
        #expect(LocalAXGuard.isGenericOrEmpty(AXTargetSnapshot(role: "AXButton", title: "")))
        #expect(LocalAXGuard.isGenericOrEmpty(AXTargetSnapshot(role: "AXButton", title: "确定")))
        #expect(LocalAXGuard.isGenericOrEmpty(AXTargetSnapshot(role: "AXButton", title: "OK")))
        #expect(!LocalAXGuard.isGenericOrEmpty(AXTargetSnapshot(role: "AXButton", title: "取消")))
        #expect(!LocalAXGuard.isGenericOrEmpty(AXTargetSnapshot(role: "AXButton", title: "搜索")))
        #expect(!LocalAXGuard.isGenericOrEmpty(AXTargetSnapshot(role: "AXButton", title: "发送")))
    }

    @Test("Destructive key chords and focus-activating keys are detected accurately")
    func keyRiskDetection() {
        #expect(LocalAXGuard.matchRiskKeyChord(keys: ["cmd", "delete"]) != nil)
        #expect(LocalAXGuard.matchRiskKeyChord(keys: ["cmd", "shift", "delete"]) != nil)
        #expect(LocalAXGuard.matchRiskKeyChord(keys: ["delete"], held: ["cmd"]) != nil)
        #expect(LocalAXGuard.matchRiskKeyChord(keys: ["shift", "forwarddelete"]) != nil)
        #expect(LocalAXGuard.matchRiskKeyChord(keys: ["delete"]) == nil)
        #expect(LocalAXGuard.matchRiskKeyChord(keys: ["cmd", "return"]) == nil)
        #expect(LocalAXGuard.needsFocusReview(.press(keys: ["return"])))
        #expect(LocalAXGuard.needsFocusReview(.press(keys: ["space"])))
        #expect(LocalAXGuard.needsFocusReview(.type(text: "ok\n")))
        #expect(!LocalAXGuard.needsFocusReview(.press(keys: ["cmd", "space"])))
        #expect(LocalAXGuard.needsFocusReview(.press(keys: ["cmd", "return"])))
        #expect(!LocalAXGuard.needsFocusReview(.press(keys: ["option", "return"])))
        #expect(!LocalAXGuard.needsFocusReview(.type(text: "hello")))
    }

    @Test("LiveProviders accepts qwen-direct while rejecting legacy qwen stub")
    func qwenDirectLiveProviderAllowed() {
        #expect(LiveProviders.forApp(LiveProviders.qwenDirect) == LiveProviders.qwenDirect)
        #expect(LiveProviders.forApp("qwen:qwen3.8-omni-flash-realtime") == LiveProviders.appDefault)
    }
}

extension LocalAXGuardTests {
    @MainActor @Test(arguments: ["ordinary", "approve", "deny", "timeout", "takeover", "changed", "headless",
                                "late", "queued", "surface", "frame", "lost", "double", "right",
                                "stopping", "starting", "restarted"])
    func sessionClick(_ scenario: String) async throws {
        try await checkClick(scenario, provider: LiveProviders.qwenDirect)
    }

    @MainActor @Test(arguments: ["approve", "deny", "takeover", "starting", "stopping", "restarted"])
    func raixisStarDiveClick(_ scenario: String) async throws {
        try await checkClick(scenario, provider: LiveProviders.raixisStarDive)
    }

    @MainActor @Test(arguments: ["distant", "target", "transient", "missing", "resized", "unknown", "drift"],
                     [LiveProviders.qwenDirect, LiveProviders.raixisStarDive])
    func clickChecksThePatchAcrossEveryFrame(_ change: String, provider: String) async throws {
        try await checkClick("ordinary", provider: provider, change: change)
    }

    @MainActor private func checkClick(_ scenario: String, provider: String, change: String? = nil) async throws {
        var config = SessionConfig()
        config.mode = .drive
        config.captureEnabled = false
        config.autoConfirm = true
        let poster = RecordingPoster()
        let overlay = OverlayController()
        let model = overlay.model
        let session = ClientSession(config: config, overlay: scenario == "headless" ? nil : overlay, poster: poster)
        session.executor.stubReviewRecipient()
        session.bindOverlay()
        let on = Envelope(type: EventType.liveState, ts: 0, data: ["on": true, "provider": .string(provider)])
        session.startLive(provider: provider)
        if scenario == "starting" {
            session.stopLive()
        }
        session.handle(on)
        let map = Mapping(shotW: change == nil ? 100 : 1280, shotH: change == nil ? 100 : 800,
                          display: PointerDispatchTests.display)
        session.latest = map
        session.frames[1] = map
        if let change {
            // Two distant updates put an unchanged button inside their bounding box.
            let cells = FrameGate.cols * FrameGate.rows
            func grid(_ delta: UInt8, distant: Bool = false) -> FrameLumaGrid {
                var samples = [UInt8](repeating: 0, count: cells * 3)
                samples[cells + cells / 2 + FrameGate.cols / 2] = delta
                if distant { samples[0] = 255; samples[cells - 1] = 255 }
                let width = distant && change == "resized" ? 640 : map.shotW
                return FrameLumaGrid(cols: FrameGate.cols, rows: FrameGate.rows, width: width,
                                     height: map.shotH, samples: samples)
            }
            let first = grid(0)
            let next = grid(change == "drift" ? 5 : ["target", "transient"].contains(change) ? 200 : 0, distant: true)
            var gate = FrameGate()
            _ = gate.feed(first.samples, width: map.shotW, height: map.shotH)
            let box = gate.feed(next.samples, width: map.shotW, height: map.shotH)
            #expect(box == [0, 0, map.shotW, map.shotH])
            session.history.record(seq: 1, ts: session.clock.now(), changedRect: nil, grid: first)
            session.history.record(seq: 2, ts: session.clock.now(), changedRect: change == "unknown" ? nil : box,
                                   grid: change == "missing" ? nil : next)
            if ["transient", "drift"].contains(change) {
                session.history.record(seq: 3, ts: session.clock.now(), changedRect: box,
                                       grid: change == "drift" ? grid(10) : first)
            }
        } else {
            session.history.record(seq: 1, ts: session.clock.now(), changedRect: nil)
        }
        if scenario == "stopping" || scenario == "restarted" {
            session.stopLive()
            if scenario == "restarted" {
                session.startLive(provider: provider)
                session.handle(Envelope(type: EventType.liveState, ts: 1, data: ["on": false, "provider": .string(provider)]))
                session.handle(on)
            }
        }
        let ordinary = ["ordinary", "stopping", "starting", "restarted"].contains(scenario)
        var reads = 0
        session.readClickTarget = { _ in
            #expect(!Thread.isMainThread)
            reads += 1
            if scenario == "lost" && reads > 1 { return nil }
            return AXTargetSnapshot(role: "AXButton", title: ordinary ? "保存草稿" :
                (scenario == "changed" && reads > 1 ? "付款" : "删除"))
        }
        session.events.confirmationShown = { _ in Issue.record("Unexpected local confirmation") }
        let line = scenario == "double" ? "double 10 10" : (scenario == "right" ? "click 10 10 right" : "click 10 10")
        let item: [String: JSONValue] = [
            "cmd_id": "c1", "line": .string(change == nil ? line : "click 640 400"),
            "mode": .string(config.mode.rawValue), "frame_seq": 1, "confirm_handoff": .bool(scenario != "headless")
        ]
        if scenario == "starting" || scenario == "stopping" {
            // A blocked live session drops the command before dispatch and never issues a receipt.
            session.events.commandDone = { _, _ in Issue.record("Unexpected dispatch during live transition") }
            let message = Envelope(type: EventType.commands, ts: 1, data: ["cmds": [.object(item)]])
            session.handle(message)
            session.handle(message)
            #expect(!session.inputUnfinished && model.confirm == nil)
            #expect(poster.log.isEmpty && reads == 0)
            return
        }
        let first = try await sendReviewCommand(item, to: session) { message in
            session.handle(message)
            if scenario == "queued" {
                session.handle(Envelope(type: EventType.commands, ts: 2, data: [
                    "cmds": [["cmd_id": "c2", "line": "press enter", "mode": "drive"]]
                ]))
            }
        }
        session.handle(Envelope(type: EventType.commands, ts: 1, data: ["cmds": [.object(item)]]))
        #expect(!session.inputUnfinished)
        #expect(model.confirm == nil)
        if !ordinary && scenario != "headless" {
            #expect(first.error == "local_ax_guard_confirm" && first.observed["posted"] == "0")
            #expect(poster.log.isEmpty)
            let token = try #require(first.observed["confirm_token"])
            switch scenario {
            case "surface": session.latest = nil
            case "frame": session.history.record(seq: 2, ts: session.clock.now(), changedRect: [5, 5, 20, 20])
            case "takeover": session.userInput(.interrupt)
            case "late": session.halt(nack: nil)
            default: break
            }
            if !["deny", "queued", "double", "right", "timeout"].contains(scenario) {
                let resumed = try await sendReviewCommand(item, to: session, token: token)
                #expect(resumed.ok == (scenario == "approve"))
                #expect(resumed.observed["confirm_token"] == nil)
            }
        } else {
            #expect(first.observed["confirm_token"] == nil)
        }
        let downs = poster.log.filter { $0.0.kind == .mouseDown }.count
        if ["ordinary", "approve", "restarted"].contains(scenario) && (change == nil || change == "distant") {
            #expect(downs == 1)
            #expect(poster.log.filter { $0.0.kind == .mouseUp }.count == 1)
        } else {
            #expect(poster.log.isEmpty)
        }
    }
}

extension LocalAXGuardTests {
    @MainActor @Test(arguments: [
        "icon_sensitive_approve", "icon_sensitive_deny", "named_safe_sensitive",
        "key_chord_deny", "key_chord_approve",
        "focus_delete_deny", "focus_delete_approve", "focus_safe_enter", "focus_icon_sensitive_deny",
    ])
    func stardiveKeyboardAndSemanticFallback(_ scenario: String) async throws {
        var config = SessionConfig()
        config.mode = .drive
        config.captureEnabled = false
        let poster = RecordingPoster()
        let overlay = OverlayController()
        let session = ClientSession(config: config, overlay: overlay, poster: poster)
        session.executor.stubReviewRecipient()
        session.bindOverlay()
        session.startLive(provider: LiveProviders.raixisStarDive)
        session.handle(Envelope(type: EventType.liveState, ts: 0,
                                data: ["on": true, "provider": .string(LiveProviders.raixisStarDive)]))
        session.recordFrame(CapturedFrame(jpeg: Data(), seq: 1, ts: session.clock.now(), width: 100, height: 100,
                                   display: PointerDispatchTests.display, changedRect: nil))
        session.readClickTarget = { _ in
            switch scenario {
            case "icon_sensitive_approve", "icon_sensitive_deny":
                return AXTargetSnapshot(role: "AXButton", title: "")
            case "named_safe_sensitive":
                return AXTargetSnapshot(role: "AXButton", title: "搜索")
            default:
                return nil
            }
        }
        session.readFocusedTarget = {
            switch scenario {
            case "focus_delete_deny", "focus_delete_approve":
                return AXTargetSnapshot(role: "AXButton", title: "立即支付")
            case "focus_safe_enter":
                return AXTargetSnapshot(role: "AXTextField", title: "搜索")
            case "focus_icon_sensitive_deny":
                return nil
            default:
                return nil
            }
        }
        let line: String
        let sensitive: Bool
        switch scenario {
        case "icon_sensitive_approve", "icon_sensitive_deny", "named_safe_sensitive":
            line = "click 10 10"
            sensitive = true
        case "key_chord_deny", "key_chord_approve":
            line = "press cmd+delete"
            sensitive = false
        case "focus_icon_sensitive_deny":
            line = "press return"
            sensitive = true
        default:
            line = "press return"
            sensitive = false
        }
        var cmdObj: [String: JSONValue] = [
            "cmd_id": "k1",
            "line": .string(line),
            "mode": "drive",
            "frame_seq": 1,
        ]
        if sensitive { cmdObj["sensitive_intent"] = true }
        cmdObj["confirm_handoff"] = true
        let first = try await sendReviewCommand(cmdObj, to: session)
        #expect(overlay.model.confirm == nil)
        let expectsPrompt = !["named_safe_sensitive", "focus_safe_enter"].contains(scenario)
        #expect((first.error == "local_ax_guard_confirm") == expectsPrompt)
        if scenario.hasSuffix("_approve") {
            let token = try #require(first.observed["confirm_token"])
            let resumed = try await sendReviewCommand(cmdObj, to: session, token: token)
            #expect(resumed.ok)
        }
        let expectsInput = ["icon_sensitive_approve", "named_safe_sensitive", "key_chord_approve",
                            "focus_delete_approve", "focus_safe_enter"].contains(scenario)
        #expect(poster.log.isEmpty == !expectsInput)
    }
}
