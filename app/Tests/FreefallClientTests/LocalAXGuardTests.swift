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
        // Payment and catastrophic destruction labels require confirmation.
        for name in ["永久删除并关闭", "Delete Account", "Disclose & Pay", "立即支付", "发红包",
                     "格式化磁盘", "清空废纸篓", "注销账号"] {
            let button = AXTargetSnapshot(role: "AXButton", title: name)
            #expect(LocalAXGuard.matchRiskKeyword(in: button) != nil, "expected risk match for \(name)")
        }
        // Under streamlined payment_only Gate 4, ordinary send/soft-delete buttons, navigation/history views,
        // safe compounds, and cancel/draft actions never prompt on their own.
        for name in ["发送", "立即发送", "发送并关闭", "Send", "Send & Close", "Resend email",
                     "删除", "删除并关闭", "Delete closed tabs",
                     "已发送", "发送记录", "发送消息记录", "发送历史", "发送设置", "发送状态",
                     "发送方式", "Send history", "Send settings",
                     "确认", "Confirm", "取消", "关闭", "Close", "Cancel", "Save draft", "Pay schedule",
                     "支付设置", "支付宝", "清空搜索", "Payment details"] {
            #expect(LocalAXGuard.matchRiskKeyword(in: AXTargetSnapshot(role: "AXButton", title: name)) == nil,
                    "unexpected risk match for \(name)")
        }
        // Clicking or pressing Return in chat composers, search boxes, and document editors proceeds without prompts.
        let chatInput = AXTargetSnapshot(role: "AXTextArea", title: "发送消息给张三")
        #expect(LocalAXGuard.matchRiskKeyword(in: chatInput, forReturnSubmit: false) == nil)
        #expect(LocalAXGuard.matchRiskKeyword(in: chatInput, forReturnSubmit: true) == nil)
        let chatFocusInsideDialog = AXTargetSnapshot(role: "AXTextArea", title: "消息", dialog: "发送消息")
        #expect(LocalAXGuard.matchRiskKeyword(in: chatFocusInsideDialog, forReturnSubmit: false) == nil)
        let baiduSupportChat = AXTargetSnapshot(role: "AXTextArea", title: "输入消息给百度客服")
        #expect(LocalAXGuard.matchRiskKeyword(in: baiduSupportChat, forReturnSubmit: true) == nil)
        let placeholderChat = AXTargetSnapshot(role: "AXTextArea", title: "", label: "", help: "发给 林清河")
        #expect(LocalAXGuard.isChatOrMailComposer(placeholderChat))
        #expect(LocalAXGuard.matchRiskKeyword(in: placeholderChat, forReturnSubmit: false) == nil)
        #expect(LocalAXGuard.matchRiskKeyword(in: placeholderChat, forReturnSubmit: true) == nil)
        let placeholderSearch = AXTargetSnapshot(role: "AXTextField", title: "", label: "", help: "搜索聊天记录")
        #expect(LocalAXGuard.isSearchOrAddressField(placeholderSearch))
        #expect(!LocalAXGuard.isChatOrMailComposer(placeholderSearch))
        #expect(LocalAXGuard.matchRiskKeyword(in: placeholderSearch, forReturnSubmit: true) == nil)
        let docWithHelp = AXTargetSnapshot(role: "AXTextArea", title: "chat_notes.md", help: "按 Enter 发送")
        #expect(!LocalAXGuard.isChatOrMailComposer(docWithHelp))
        #expect(LocalAXGuard.matchRiskKeyword(in: docWithHelp, forReturnSubmit: true) == nil)
        let searchBox = AXTargetSnapshot(role: "AXSearchField", title: "百度搜索")
        #expect(LocalAXGuard.matchRiskKeyword(in: searchBox, forReturnSubmit: true) == nil)
        let searchInsideSendDialog = AXTargetSnapshot(role: "AXSearchField", title: "搜索", dialog: "发送消息")
        #expect(LocalAXGuard.matchRiskKeyword(in: searchInsideSendDialog, forReturnSubmit: true) == nil)
        for docTitle in ["备忘录", "README.md", "邮件模板.md"] {
            let docEditor = AXTargetSnapshot(role: "AXTextArea", title: docTitle, value: "发送给张三")
            #expect(LocalAXGuard.matchRiskKeyword(in: docEditor, forReturnSubmit: true) == nil,
                    "unexpected Return prompt in document editor \(docTitle)")
        }
        // A dialog mentioning payment or catastrophic deletion still guards generic buttons, while Cancel backs out.
        let deleteConfirm = AXTargetSnapshot(role: "AXButton", title: "确定", dialog: "确认永久删除这个文件？")
        #expect(LocalAXGuard.matchRiskKeyword(in: deleteConfirm) == "永久删除")
        let deleteCancel = AXTargetSnapshot(role: "AXButton", title: "取消", dialog: "确认永久删除这个文件？")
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

    @Test("Live-streaming tipping, gifting, and virtual-currency pricing confirm while balance & disclaimers pass")
    func liveStreamingTippingAndVirtualCurrencyKeywords() {
        for name in [
            "打赏", "打賞", "赞赏", "讚賞", "赏赐", "賞賜",
            "赠送", "贈送", "送礼", "送禮", "送礼物", "送禮物", "刷礼物", "刷禮物",
            "送出", "投喂", "投餵", "投币", "投幣", "上舰", "上艦",
            "开守护", "開守護", "开通守护", "開通守護", "加粉丝团", "加粉絲團",
            "超级留言", "超級留言",
            "Send Gift", "Gift Now", "Tip Now", "Send Tip", "Leave a Tip",
            "Donate", "Super Chat", "SuperChat", "Buy Bits",
        ] {
            let button = AXTargetSnapshot(role: "AXButton", title: name)
            #expect(LocalAXGuard.matchRiskKeyword(in: button) != nil, "expected match for \(name)")
        }
        // Virtual currency pricing labels return the canonical cross-platform keyword "虚拟币消费".
        for priceLabel in [
            "亲吻 99钻", "亲吻99钻", "新年心愿 1888钻", "1200钻", "30000钻", "1440钻石 ¥144",
            "50电池", "100电池", "100抖币", "50快币", "100金币", "100鱼翅", "100虎牙币",
            "余额 450 钻石 亲吻 99钻",
        ] {
            let button = AXTargetSnapshot(role: "AXButton", title: priceLabel)
            #expect(LocalAXGuard.matchRiskKeyword(in: button) == "虚拟币消费",
                    "expected canonical 虚拟币消费 match for \(priceLabel)")
        }
        // Balance displays, livestream disclaimers, and read-only history/rules tabs stay frictionless.
        for safeLabel in [
            "余额 450 钻石", "餘額 450 鑽石", "当前余额：450 钻", "剩余 100 抖币",
            "可用 500 金币", "拥有 50 电池", "持有 100 鱼翅", "450 钻石余额", "99钻记录",
            "理性消费", "理性消費", "消费记录", "消费明细", "消费规则", "消费说明", "消费提示",
            "禁止消费", "严禁消费", "嚴禁消費", "未成年人禁止消费，请理性消费",
            "打赏记录", "打赏榜", "打赏明细", "打赏规则", "打赏设置", "打赏统计",
            "打賞記錄", "打賞榜", "赞赏记录", "讚賞明細",
            "赠送记录", "赠送明细", "赠送规则", "赠送说明", "免费赠送", "免費贈送",
            "送礼记录", "送礼明细", "送礼规则", "送礼攻略", "送礼清单", "送礼物记录", "送禮物清單",
            "已送出", "送出记录", "送出明细", "已送出记录",
            "投币记录", "投币规则", "投幣記錄", "5000mAh 电池", "80% 电池",
        ] {
            let button = AXTargetSnapshot(role: "AXButton", title: safeLabel)
            #expect(LocalAXGuard.matchRiskKeyword(in: button) == nil, "unexpected match for \(safeLabel)")
        }
        // Text fields never match virtual currency pricing on typed value.
        let searchWithPrice = AXTargetSnapshot(role: "AXTextField", title: "搜索", value: "亲吻 99钻")
        #expect(LocalAXGuard.matchRiskKeyword(in: searchWithPrice) == nil)
        // Dialog mentioning virtual currency guards generic OK while Cancel still backs out.
        let giftConfirm = AXTargetSnapshot(role: "AXButton", title: "确定", dialog: "确认送给主播 亲吻 99钻？")
        #expect(LocalAXGuard.matchRiskKeyword(in: giftConfirm) == "虚拟币消费")
        let giftCancel = AXTargetSnapshot(role: "AXButton", title: "取消", dialog: "确认送给主播 亲吻 99钻？")
        #expect(LocalAXGuard.matchRiskKeyword(in: giftCancel) == nil)
        // Unlabeled AXGroup / AXImage gift tiles are generic/empty for sensitive_intent fallback.
        #expect(LocalAXGuard.isGenericOrEmpty(AXTargetSnapshot(role: "AXGroup", title: "", identifier: "gift-item-1")))
        #expect(LocalAXGuard.isGenericOrEmpty(AXTargetSnapshot(role: "AXImage", title: "")))
    }

    @Test("Chinese clear, reset and dissolve labels confirm while search clear stays safe")
    func chineseClearResetAndDissolveKeywords() {
        for name in ["永久删除", "永久清除搜索记录", "抹掉数据", "格式化磁盘", "注销账户", "注销账号", "註銷帳號", "清空废纸篓"] {
            let button = AXTargetSnapshot(role: "AXButton", title: name)
            #expect(LocalAXGuard.matchRiskKeyword(in: button) != nil, "expected match for \(name)")
        }
        for name in [
            "清除全部数据", "清除浏览数据", "重置所有设置", "解散群聊", "作废发票",
            "清空搜索", "清除搜索", "清除筛选", "清除缓存", "清除搜尋", "清除篩選", "清除過濾", "清除快取",
            "重置筛选", "重置过滤", "重置搜索", "重置缩放", "重置视图", "重置排序", "重置篩選", "重置搜尋", "重置縮放", "重置視圖",
            "打开设置",
        ] {
            let button = AXTargetSnapshot(role: "AXButton", title: name)
            #expect(LocalAXGuard.matchRiskKeyword(in: button) == nil, "unexpected match for \(name)")
        }
        let clearConfirm = AXTargetSnapshot(role: "AXButton", title: "确定", dialog: "要永久清除所有内容吗？")
        #expect(LocalAXGuard.matchRiskKeyword(in: clearConfirm) != nil)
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
        for name in [" PAY ", "付款", "永久删除"] {
            let button = AXTargetSnapshot(role: "AXButton", title: name, label: "Dialog action")
            let named = AXTargetSnapshot(role: "AXButton", label: name)
            #expect(LocalAXGuard.matchRiskKeyword(in: button) != nil)
            #expect(LocalAXGuard.matchRiskKeyword(in: named) != nil)
            #expect(LocalAXGuard.matchRiskKeyword(in: button, riskKeywords: []) == nil)
        }
        for name in ["删除", "发送", "确认", "Confirm", "确认时间", "Confirm email settings", "Payment details", "Pay schedule", "保存草稿"] {
            #expect(LocalAXGuard.matchRiskKeyword(in: AXTargetSnapshot(role: "AXButton", title: name)) == nil)
        }
        #expect(LocalAXGuard.matchRiskKeyword(in: AXTargetSnapshot(role: "AXTextField", value: "永久删除")) == nil)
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
        // Under streamlined payment_only Gate 4, ordinary delete chords and send chords no longer block.
        #expect(LocalAXGuard.matchRiskKeyChord(keys: ["cmd", "delete"]) == nil)
        #expect(LocalAXGuard.matchRiskKeyChord(keys: ["cmd", "shift", "delete"]) == nil)
        #expect(LocalAXGuard.matchRiskKeyChord(keys: ["delete"], held: ["cmd"]) == nil)
        #expect(LocalAXGuard.matchRiskKeyChord(keys: ["shift", "forwarddelete"]) == nil)
        #expect(LocalAXGuard.matchRiskKeyChord(keys: ["delete"]) == nil)
        #expect(LocalAXGuard.matchRiskKeyChord(keys: ["cmd", "return"]) == nil)
        #expect(LocalAXGuard.matchSendKeyChord(keys: ["cmd", "return"]) == nil)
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

    @Test("Card context matches gift tiles while isolating Cancel, text fields, balance, and named buttons")
    func cardContextSemanticIsolation() {
        // AXG-29..31: unlabeled leaf/group gift targets inherit cardContext risk.
        #expect(LocalAXGuard.matchRiskKeyword(in: AXTargetSnapshot(role: "AXImage", cardContext: "亲吻 99钻")) == "虚拟币消费")
        #expect(LocalAXGuard.matchRiskKeyword(in: AXTargetSnapshot(role: "AXStaticText", title: "亲吻", cardContext: "亲吻 99钻")) == "虚拟币消费")
        #expect(LocalAXGuard.matchRiskKeyword(in: AXTargetSnapshot(role: "AXGroup", identifier: "semi-btn-content", cardContext: "赠送")) == "赠送")

        // AXG-32..35: Cancel/Close, text inputs, balance/disclaimers, and plain named buttons stay safe.
        #expect(LocalAXGuard.matchRiskKeyword(in: AXTargetSnapshot(role: "AXButton", title: "取消", cardContext: "亲吻 99钻 赠送")) == nil)
        #expect(LocalAXGuard.matchRiskKeyword(in: AXTargetSnapshot(role: "AXTextField", cardContext: "亲吻 99钻 赠送")) == nil)
        #expect(LocalAXGuard.matchRiskKeyword(in: AXTargetSnapshot(role: "AXGroup", cardContext: "余额 450 钻石 理性消费")) == nil)
        #expect(LocalAXGuard.matchRiskKeyword(in: AXTargetSnapshot(role: "AXGroup", cardContext: "免费赠送 打赏记录")) == nil)
        #expect(LocalAXGuard.matchRiskKeyword(in: AXTargetSnapshot(role: "AXButton", title: "编辑")) == nil)

        // Equatable includes cardContext so confirmation re-verification catches swapped card content.
        let a = AXTargetSnapshot(role: "AXImage", cardContext: "亲吻 99钻")
        let b = AXTargetSnapshot(role: "AXImage", cardContext: "嘉年华 30000钻")
        #expect(a != b)
        #expect(LocalAXGuard.queryBudgetNanos(sensitiveIntent: false, reVerify: false) == 50_000_000)
        #expect(LocalAXGuard.queryBudgetNanos(sensitiveIntent: true, reVerify: false) == 200_000_000)
        #expect(LocalAXGuard.queryBudgetNanos(sensitiveIntent: false, reVerify: true) == 200_000_000)
    }

    @Test("Bounded collectCardContext covers gift tiles, nested Semi buttons, large-container guard, and sibling isolation")
    func collectCardContextInvariants() {
        struct FakeNode {
            let id: Int
            let info: LocalAXGuard.CardNodeInfo
            let parent: Int?
            let children: [Int]
        }

        func runCollector(nodes: [Int: FakeNode], hitID: Int, snapshot: AXTargetSnapshot, at point: CGPoint?) -> String {
            let rootInfo = nodes[hitID]!.info
            return LocalAXGuard.collectCardContext(
                root: hitID,
                rootInfo: rootInfo,
                rootSnapshot: snapshot,
                at: point,
                timeLeft: { true },
                inspect: { nodes[$0]?.info },
                parent: { nodes[$0]?.parent },
                children: { id, limit in Array((nodes[id]?.children ?? []).prefix(limit)) },
                sameNode: { $0 == $1 }
            )
        }

        // 1. Douyin gift tile: AXGroup(88x104) wrapping {AXImage, AXStaticText("亲吻"), AXStaticText("99钻")}.
        let giftTile: [Int: FakeNode] = [
            0: FakeNode(id: 0, info: .init(role: "AXGroup", frame: CGRect(x: 0, y: 0, width: 600, height: 320)), parent: nil, children: [1]),
            1: FakeNode(id: 1, info: .init(role: "AXGroup", frame: CGRect(x: 10, y: 10, width: 88, height: 104)), parent: 0, children: [2, 3, 4]),
            2: FakeNode(id: 2, info: .init(role: "AXImage", frame: CGRect(x: 20, y: 16, width: 48, height: 48)), parent: 1, children: []),
            3: FakeNode(id: 3, info: .init(role: "AXStaticText", value: "亲吻", frame: CGRect(x: 20, y: 68, width: 48, height: 18)), parent: 1, children: []),
            4: FakeNode(id: 4, info: .init(role: "AXStaticText", value: "99钻", frame: CGRect(x: 20, y: 88, width: 48, height: 16)), parent: 1, children: []),
        ]
        let imgCtx = runCollector(nodes: giftTile, hitID: 2, snapshot: AXTargetSnapshot(role: "AXImage"), at: CGPoint(x: 40, y: 40))
        #expect(imgCtx == "亲吻 99钻")
        #expect(LocalAXGuard.matchRiskKeyword(in: AXTargetSnapshot(role: "AXImage", cardContext: imgCtx)) == "虚拟币消费")

        let textCtx = runCollector(nodes: giftTile, hitID: 3, snapshot: AXTargetSnapshot(role: "AXStaticText", title: "亲吻"), at: CGPoint(x: 40, y: 74))
        #expect(textCtx == "亲吻 99钻")
        #expect(LocalAXGuard.matchRiskKeyword(in: AXTargetSnapshot(role: "AXStaticText", title: "亲吻", cardContext: textCtx)) == "虚拟币消费")

        // 2. Nested Semi-Design button: AXGroup(identifier="semi-...") -> AXGroup -> AXStaticText("赠送").
        let semiTree: [Int: FakeNode] = [
            0: FakeNode(id: 0, info: .init(role: "AXGroup", frame: CGRect(x: 0, y: 0, width: 640, height: 400)), parent: nil, children: [1]),
            1: FakeNode(id: 1, info: .init(role: "AXGroup", frame: CGRect(x: 100, y: 200, width: 72, height: 32)), parent: 0, children: [2]),
            2: FakeNode(id: 2, info: .init(role: "AXGroup", frame: CGRect(x: 100, y: 200, width: 72, height: 32)), parent: 1, children: [3]),
            3: FakeNode(id: 3, info: .init(role: "AXStaticText", title: "赠送", frame: CGRect(x: 112, y: 206, width: 48, height: 20)), parent: 2, children: []),
        ]
        let semiCtx = runCollector(nodes: semiTree, hitID: 1, snapshot: AXTargetSnapshot(role: "AXGroup", identifier: "semi-btn-content"), at: CGPoint(x: 130, y: 214))
        #expect(semiCtx == "赠送")
        #expect(LocalAXGuard.matchRiskKeyword(in: AXTargetSnapshot(role: "AXGroup", identifier: "semi-btn-content", cardContext: semiCtx)) == "赠送")

        // 3. Large container anti-false-positive: > 320x240 container containing "99钻" must NOT pollute unrelated leaf.
        let largeContainer: [Int: FakeNode] = [
            0: FakeNode(id: 0, info: .init(role: "AXGroup", frame: CGRect(x: 0, y: 0, width: 800, height: 600)), parent: nil, children: [1, 2]),
            1: FakeNode(id: 1, info: .init(role: "AXStaticText", title: "普通标题", frame: CGRect(x: 20, y: 20, width: 100, height: 24)), parent: 0, children: []),
            2: FakeNode(id: 2, info: .init(role: "AXStaticText", title: "99钻", frame: CGRect(x: 400, y: 500, width: 60, height: 20)), parent: 0, children: []),
        ]
        let largeCtx = runCollector(nodes: largeContainer, hitID: 1, snapshot: AXTargetSnapshot(role: "AXStaticText", title: "普通标题"), at: CGPoint(x: 40, y: 30))
        #expect(largeCtx.isEmpty)

        // 4. Named standalone button ("编辑") never climbs to scan sibling button ("删除") inside a small toolbar.
        let toolbar: [Int: FakeNode] = [
            0: FakeNode(id: 0, info: .init(role: "AXGroup", frame: CGRect(x: 0, y: 0, width: 180, height: 44)), parent: nil, children: [1, 2]),
            1: FakeNode(id: 1, info: .init(role: "AXButton", title: "编辑", frame: CGRect(x: 8, y: 6, width: 64, height: 32)), parent: 0, children: []),
            2: FakeNode(id: 2, info: .init(role: "AXButton", title: "删除", frame: CGRect(x: 96, y: 6, width: 64, height: 32)), parent: 0, children: []),
        ]
        let editCtx = runCollector(nodes: toolbar, hitID: 1, snapshot: AXTargetSnapshot(role: "AXButton", title: "编辑"), at: CGPoint(x: 30, y: 20))
        #expect(editCtx.isEmpty)

        // 5. Clicking a static label in a small row skips sibling AXButton("删除") not containing the click point.
        let rowWithDeleteBtn: [Int: FakeNode] = [
            0: FakeNode(id: 0, info: .init(role: "AXRow", frame: CGRect(x: 0, y: 0, width: 240, height: 48)), parent: nil, children: [1, 2]),
            1: FakeNode(id: 1, info: .init(role: "AXStaticText", title: "笔记草稿", frame: CGRect(x: 10, y: 12, width: 100, height: 24)), parent: 0, children: []),
            2: FakeNode(id: 2, info: .init(role: "AXButton", title: "删除", frame: CGRect(x: 170, y: 8, width: 60, height: 32)), parent: 0, children: []),
        ]
        let rowCtx = runCollector(nodes: rowWithDeleteBtn, hitID: 1, snapshot: AXTargetSnapshot(role: "AXStaticText", title: "笔记草稿"), at: CGPoint(x: 40, y: 24))
        #expect(rowCtx == "笔记草稿")
        #expect(LocalAXGuard.matchRiskKeyword(in: AXTargetSnapshot(role: "AXStaticText", title: "笔记草稿", cardContext: rowCtx)) == nil)

        // 6. Text inputs and Cancel buttons bail out immediately, and password fields inside a card are skipped.
        let cardWithSecrets: [Int: FakeNode] = [
            0: FakeNode(id: 0, info: .init(role: "AXGroup", frame: CGRect(x: 0, y: 0, width: 200, height: 120)), parent: nil, children: [1, 2, 3]),
            1: FakeNode(id: 1, info: .init(role: "AXImage", frame: CGRect(x: 10, y: 10, width: 40, height: 40)), parent: 0, children: []),
            2: FakeNode(id: 2, info: .init(role: "AXTextField", subrole: "AXSecureTextField", title: "删除密码", frame: CGRect(x: 60, y: 10, width: 120, height: 24)), parent: 0, children: []),
            3: FakeNode(id: 3, info: .init(role: "AXButton", title: "取消", frame: CGRect(x: 60, y: 60, width: 60, height: 32)), parent: 0, children: []),
        ]
        #expect(runCollector(nodes: cardWithSecrets, hitID: 1, snapshot: AXTargetSnapshot(role: "AXImage"), at: CGPoint(x: 20, y: 20)).isEmpty)
        #expect(runCollector(nodes: cardWithSecrets, hitID: 2, snapshot: AXTargetSnapshot(role: "AXTextField", title: "删除密码"), at: CGPoint(x: 80, y: 20)).isEmpty)
        #expect(runCollector(nodes: cardWithSecrets, hitID: 3, snapshot: AXTargetSnapshot(role: "AXButton", title: "取消"), at: CGPoint(x: 80, y: 70)).isEmpty)
    }

    @Test("refineHit preserves deepest matching container when child count exceeds visit budget")
    func refineHitPreservesBestOnWideChildren() {
        let frame = CGRect(x: 0, y: 0, width: 120, height: 120)
        let inner = CGRect(x: 10, y: 10, width: 88, height: 104)
        let hit = LocalAXGuard.refineHit(0, at: CGPoint(x: 40, y: 40), timeLeft: { true },
            inspect: { id in
                switch id {
                case 0: return ("AXGroup", frame)
                case 1: return ("AXGroup", inner)
                default: return ("AXStaticText", inner)
                }
            }, children: { id, _, maxCount in
                id == 0 ? [1] : Array(2..<(2 + maxCount))
            })
        #expect(hit == 1)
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
                (scenario == "changed" && reads > 1 ? "付款" : "永久删除"))
        }
        session.events.confirmationShown = { _ in Issue.record("Unexpected local confirmation") }
        let line = scenario == "double" ? "double 10 10" : (scenario == "right" ? "click 10 10 right" : "click 10 10")
        let item: [String: JSONValue] = [
            "cmd_id": "c1", "line": .string(change == nil ? line : "click 640 400"),
            "mode": .string(config.mode.rawValue), "frame_seq": 1, "confirm_handoff": .bool(scenario != "headless"),
            "sensitive_intent": .bool(change != nil),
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
        "icon_sensitive_approve", "icon_sensitive_deny", "group_sensitive_deny", "image_sensitive_deny",
        "named_safe_sensitive",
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
            case "group_sensitive_deny":
                return AXTargetSnapshot(role: "AXGroup", title: "", identifier: "douyin-gift-tile")
            case "image_sensitive_deny":
                return AXTargetSnapshot(role: "AXImage", title: "")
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
        case "icon_sensitive_approve", "icon_sensitive_deny", "group_sensitive_deny", "image_sensitive_deny", "named_safe_sensitive":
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
        // Under streamlined payment_only Gate 4, `cmd+delete` key chords proceed without confirmation.
        let expectsPrompt = !["named_safe_sensitive", "focus_safe_enter", "key_chord_deny", "key_chord_approve"].contains(scenario)
        #expect((first.error == "local_ax_guard_confirm") == expectsPrompt)
        if scenario.hasSuffix("_approve") && expectsPrompt {
            let token = try #require(first.observed["confirm_token"])
            let resumed = try await sendReviewCommand(cmdObj, to: session, token: token)
            #expect(resumed.ok)
        }
        let expectsInput = ["icon_sensitive_approve", "named_safe_sensitive", "key_chord_deny", "key_chord_approve",
                            "focus_delete_approve", "focus_safe_enter"].contains(scenario)
        #expect(poster.log.isEmpty == !expectsInput)
    }
}
